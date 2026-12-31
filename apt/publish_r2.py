#!/usr/bin/env python3
"""Atomic, zero-dependency Cloudflare R2 (S3-compatible SigV4) static repository publisher.

Publishes a staged APT (and/or Pacman) repository directory into a Cloudflare R2
bucket with strict 3-phase upload ordering so live clients never observe a signed
root index referencing an object that is not yet present in R2:

  Phase 1 (immutable payloads):   pool/**, **/by-hash/**, **/*.pkg.tar.*
                                  Cache-Control: public, max-age=31536000, immutable
  Phase 2 (indices & web assets): dists/**/Packages*, by-hash-generations.json,
                                  component Release, *.asc, *.html
                                  Cache-Control: public, max-age=300
  Phase 3 (signed root metadata): APT: Release, Release.gpg -> InRelease (last);
                                  Pacman: InRelease (WAL commit) -> repo-manifest.json*
                                  -> *.db*, *.files* (client-visible)
                                  Cache-Control: no-cache, no-store, must-revalidate
  Phase 4 (optional --prune):     Delete obsolete objects under --prefix ONLY
                                  after Phases 1–3 succeed.

Skips uploading objects whose remote ETag already matches the local MD5 digest,
making weekly GPG signature renewals fast and minimizing Class A write ops.

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import http.client
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

LOG_PREFIX = "[publish-r2]"
_REGION = "auto"
_SERVICE = "s3"
_MAX_RETRIES = 3

_PHASE1_CACHE = "public, max-age=31536000, immutable"
_PHASE2_CACHE = "public, max-age=300"
_PHASE3_CACHE = "no-cache, no-store, must-revalidate"

_PHASE3_APT_RE = re.compile(r"(?:^|/)dists/[^/]+/(?:InRelease|Release(?:\.gpg)?)$")
_PHASE3_PACMAN_RE = re.compile(
    r"(?:^|/)(?:InRelease|[^/]+\.(?:db|files)(?:\.tar(?:\.[a-z0-9]+)?)?(?:\.sig)?|repo-manifest\.json(?:\.sig)?)$"
)
_PHASE1_RE = re.compile(
    r"(?:^|/)(?:pool/.+|(?:.+/)?by-hash/.+|[^/]+\.pkg\.tar(?:\.[a-z0-9]+)?(?:\.sig)?)$"
)


def _phase3_suborder(rel_posix: str) -> int:
    """Order Phase 3 writes to preserve crash-recovery invariants for both APT and Pacman."""
    clean = rel_posix.lstrip("/")
    # APT: InRelease is the client-visible single-object root -> upload strictly LAST in Phase 3.
    if _PHASE3_APT_RE.search(clean):
        return 2 if (clean == "InRelease" or clean.endswith("/InRelease")) else 0
    # Pacman: commit WAL InRelease (0), then repo-manifest.json* (1), then client-visible .db/.files* (2)
    # so any client-visible .db/.db.sig (and any interrupted bootstrap after Phase 1) already has an
    # authenticated InRelease commit, while a crash before InRelease leaves the prior repo untouched.
    if clean == "InRelease" or clean.endswith("/InRelease"):
        return 0
    if re.search(r"(?:^|/)repo-manifest\.json(?:\.sig)?$", clean):
        return 1
    return 2


def classify_upload_phase(rel_posix: str) -> tuple[int, str]:
    """Return (phase_number, Cache-Control header) for a relative POSIX path."""
    clean = rel_posix.lstrip("/")
    if _PHASE3_APT_RE.search(clean) or _PHASE3_PACMAN_RE.search(clean):
        return 3, _PHASE3_CACHE
    if _PHASE1_RE.search(clean):
        return 1, _PHASE1_CACHE
    return 2, _PHASE2_CACHE


def guess_content_type(rel_posix: str) -> str:
    low = rel_posix.lower()
    if low.endswith(".html"):
        return "text/html; charset=utf-8"
    if low.endswith(".json"):
        return "application/json; charset=utf-8"
    if low.endswith(".asc") or low.endswith(".txt") or low.endswith("/inrelease") or low.endswith("/release") or low.endswith("/packages"):
        return "text/plain; charset=utf-8"
    if low.endswith(".deb"):
        return "application/vnd.debian.binary-package"
    if low.endswith(".gz"):
        return "application/gzip"
    if low.endswith(".xz"):
        return "application/x-xz"
    if low.endswith(".zst"):
        return "application/zstd"
    if low.endswith(".sig") or low.endswith(".gpg"):
        return "application/pgp-signature"
    return "application/octet-stream"


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str = _REGION, service: str = _SERVICE) -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _encode_s3_path(path: str) -> str:
    return "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in path.split("/"))


def _canonical_query(query_params: dict[str, str]) -> str:
    pairs = sorted(
        (urllib.parse.quote(k, safe="-_.~"), urllib.parse.quote(v, safe="-_.~"))
        for k, v in query_params.items()
    )
    return "&".join(f"{k}={v}" for k, v in pairs)


def build_sigv4_headers(
    *,
    method: str,
    endpoint_url: str,
    path: str,
    query_params: dict[str, str],
    payload_sha256: str,
    access_key: str,
    secret_key: str,
    extra_headers: dict[str, str] | None = None,
    now: datetime.datetime | None = None,
    region: str = _REGION,
) -> tuple[str, dict[str, str]]:
    """Sign an S3/R2 HTTP request with AWS Signature Version 4."""
    dt = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    parsed = urllib.parse.urlsplit(endpoint_url)
    host = parsed.netloc
    encoded_path = _encode_s3_path(path)
    if not encoded_path.startswith("/"):
        encoded_path = "/" + encoded_path
    canon_query = _canonical_query(query_params)

    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": amz_date,
    }
    for k, v in (extra_headers or {}).items():
        headers[k.lower().strip()] = " ".join(v.strip().split())

    signed_keys = sorted(headers.keys())
    canon_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)

    canonical_request = "\n".join(
        [
            method.upper(),
            encoded_path,
            canon_query,
            canon_headers,
            signed_headers,
            payload_sha256,
        ]
    )
    cred_scope = f"{date_stamp}/{region}/{_SERVICE}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            cred_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signing_key = _sigv4_signing_key(secret_key, date_stamp, region=region)
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out_headers = dict(headers)
    out_headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{cred_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    out_headers["user-agent"] = "headless-phone-r2-publisher/1"

    base = f"{parsed.scheme}://{parsed.netloc}{encoded_path}"
    full_url = f"{base}?{canon_query}" if canon_query else base
    return full_url, out_headers


class R2Client:
    """Minimal SigV4 S3/R2 client over urllib.request."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        timeout: float = 60.0,
    ) -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.bucket = bucket.strip("/")
        self.access_key = access_key
        self.secret_key = secret_key
        self.timeout = timeout

    def _request(
        self,
        method: str,
        key: str = "",
        *,
        query_params: dict[str, str] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
        allowed_error_statuses: tuple[int, ...] = (),
    ) -> tuple[int, dict[str, str], bytes]:
        path = f"/{self.bucket}" + (f"/{key.lstrip('/')}" if key else "")
        payload_sha = hashlib.sha256(body).hexdigest()
        for attempt in range(1, _MAX_RETRIES + 1):
            url, headers = build_sigv4_headers(
                method=method,
                endpoint_url=self.endpoint_url,
                path=path,
                query_params=query_params or {},
                payload_sha256=payload_sha,
                access_key=self.access_key,
                secret_key=self.secret_key,
                extra_headers=extra_headers,
            )
            req = urllib.request.Request(url, data=body if method in ("PUT", "POST") else None, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = getattr(resp, "status", 200)
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return status, resp_headers, resp.read()
            except urllib.error.HTTPError as exc:
                err_body = exc.read()
                if exc.code in allowed_error_statuses:
                    resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                    return exc.code, resp_headers, err_body
                if exc.code in (429, 500, 502, 503, 504) and attempt < _MAX_RETRIES:
                    time.sleep(attempt)
                    continue
                raise RuntimeError(f"HTTP {exc.code} {method} {path}: {err_body[:300]!r}") from exc
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError) as exc:
                if attempt < _MAX_RETRIES:
                    time.sleep(attempt)
                    continue
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                raise RuntimeError(f"network error {method} {path}: {reason}") from exc

    def list_objects(self, prefix: str = "") -> dict[str, str]:
        """Return {object_key: etag_hex_without_quotes} for all keys under prefix."""
        out: dict[str, str] = {}
        token: str | None = None
        while True:
            qp: dict[str, str] = {"list-type": "2", "max-keys": "1000"}
            if prefix:
                qp["prefix"] = prefix
            if token:
                qp["continuation-token"] = token
            status, _headers, body = self._request("GET", "", query_params=qp)
            if status != 200:
                raise RuntimeError(f"ListObjectsV2 returned HTTP {status}")
            root = ET.fromstring(body)
            # Strip XML namespace if present
            ns = ""
            if root.tag.startswith("{"):
                ns = root.tag.split("}", 1)[0] + "}"
            for item in root.findall(f"{ns}Contents"):
                k_el = item.find(f"{ns}Key")
                e_el = item.find(f"{ns}ETag")
                if k_el is not None and k_el.text:
                    etag = (e_el.text or "").strip().strip('"').lower() if e_el is not None else ""
                    out[k_el.text] = etag
            trunc_el = root.find(f"{ns}IsTruncated")
            if trunc_el is not None and (trunc_el.text or "").strip().lower() == "true":
                tok_el = root.find(f"{ns}NextContinuationToken")
                if tok_el is None or not tok_el.text:
                    raise RuntimeError("ListObjectsV2 IsTruncated=true without NextContinuationToken")
                token = tok_el.text
            else:
                break
        return out

    def put_object(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str,
        cache_control: str,
    ) -> None:
        status, _headers, _resp = self._request(
            "PUT",
            key,
            body=body,
            extra_headers={
                "content-type": content_type,
                "cache-control": cache_control,
                "content-length": str(len(body)),
            },
        )
        if status not in (200, 201, 204):
            raise RuntimeError(f"PUT {key} returned unexpected HTTP {status}")

    def delete_object(self, key: str) -> None:
        status, _headers, _resp = self._request("DELETE", key, allowed_error_statuses=(404,))
        if status not in (200, 204, 404):
            raise RuntimeError(f"DELETE {key} returned unexpected HTTP {status}")


def collect_staged_files(source_dir: pathlib.Path, prefix: str = "") -> list[dict[str, Any]]:
    """Collect all regular files in source_dir sorted by (upload_phase, rel_path)."""
    if not source_dir.is_dir():
        raise FileNotFoundError(f"source directory does not exist: {source_dir}")
    clean_prefix = prefix.strip("/")
    items: list[dict[str, Any]] = []
    for fpath in sorted(source_dir.rglob("*")):
        if fpath.is_symlink():
            raise ValueError(f"refusing non-regular file in staged repo: {fpath}")
        if fpath.is_dir():
            continue
        if not fpath.is_file():
            raise ValueError(f"refusing non-regular file in staged repo: {fpath}")
        rel_posix = fpath.relative_to(source_dir).as_posix()
        key = f"{clean_prefix}/{rel_posix}" if clean_prefix else rel_posix
        phase, cache_ctrl = classify_upload_phase(rel_posix)
        data = fpath.read_bytes()
        items.append(
            {
                "path": fpath,
                "rel_posix": rel_posix,
                "key": key,
                "phase": phase,
                "cache_control": cache_ctrl,
                "content_type": guess_content_type(rel_posix),
                "size": len(data),
                "md5": hashlib.md5(data).hexdigest(),
            }
        )
    items.sort(
        key=lambda x: (
            x["phase"],
            _phase3_suborder(x["rel_posix"]) if x["phase"] == 3 else 0,
            x["key"],
        )
    )
    return items


def publish_directory(
    *,
    client: R2Client,
    source_dir: pathlib.Path,
    prefix: str = "",
    prune: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Upload source_dir into R2 in strict 3-phase order, skipping unchanged objects."""
    staged = collect_staged_files(source_dir, prefix=prefix)
    if not staged:
        raise ValueError(f"staged directory is empty: {source_dir}")

    list_prefix = (prefix.strip("/") + "/") if prefix.strip("/") else ""
    remote_etags = client.list_objects(prefix=list_prefix)

    uploaded: list[dict[str, Any]] = []
    skipped: list[str] = []
    for item in staged:
        key = item["key"]
        # Always re-upload Phase 3 root metadata if its content differs; skip unchanged blobs across all phases.
        if remote_etags.get(key) == item["md5"]:
            skipped.append(key)
            continue
        if not dry_run:
            client.put_object(
                key,
                item["path"].read_bytes(),
                content_type=item["content_type"],
                cache_control=item["cache_control"],
            )
        uploaded.append({"key": key, "phase": item["phase"], "size": item["size"], "cache_control": item["cache_control"]})
        print(
            f"{LOG_PREFIX} [phase {item['phase']}] {'DRY-RUN put' if dry_run else 'put'} "
            f"{key} ({item['size']:,} B, {item['cache_control']})"
        )

    pruned: list[str] = []
    if prune:
        staged_keys = {item["key"] for item in staged}
        for remote_key in sorted(remote_etags):
            if remote_key in staged_keys:
                continue
            if not dry_run:
                client.delete_object(remote_key)
            pruned.append(remote_key)
            print(f"{LOG_PREFIX} [phase 4] {'DRY-RUN delete' if dry_run else 'delete'} {remote_key}")

    return {
        "dry_run": dry_run,
        "prefix": prefix.strip("/"),
        "total_staged": len(staged),
        "uploaded": uploaded,
        "skipped": skipped,
        "pruned": pruned,
    }


def verify_live_sha256(
    url: str,
    expected_sha256: str,
    *,
    max_attempts: int = 12,
    sleep_seconds: float = 5.0,
    timeout: float = 15.0,
) -> str:
    """Poll a live public URL with cache-busting until its SHA-256 matches expected_sha256."""
    want = expected_sha256.strip().lower()
    sep = "&" if "?" in url else "?"
    for attempt in range(1, max_attempts + 1):
        probe_url = f"{url}{sep}cb={int(time.time())}-{attempt}"
        req = urllib.request.Request(
            probe_url,
            headers={"Cache-Control": "no-cache", "User-Agent": "headless-phone-r2-verify/1"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                got = hashlib.sha256(data).hexdigest()
                if got == want:
                    print(f"{LOG_PREFIX} verified live {url} SHA-256={got} (attempt {attempt}/{max_attempts})")
                    return got
                print(
                    f"{LOG_PREFIX} attempt {attempt}/{max_attempts}: live {url} SHA-256={got} != expected {want}",
                    file=sys.stderr,
                )
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            ConnectionError,
        ) as exc:
            print(f"{LOG_PREFIX} attempt {attempt}/{max_attempts}: failed fetching {url}: {exc}", file=sys.stderr)
        if attempt < max_attempts:
            time.sleep(sleep_seconds)
    raise RuntimeError(f"live {url} did not match expected SHA-256 {want} within {max_attempts} attempts")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish staged APT/Pacman repository to Cloudflare R2.")
    parser.add_argument("--source-dir", type=pathlib.Path, required=True, help="Local staged repository directory")
    parser.add_argument("--bucket", default=os.environ.get("R2_BUCKET", "headless-phone-repo"), help="R2 bucket name")
    parser.add_argument("--prefix", default="", help="Object key prefix inside bucket (e.g. 'apt' or 'pacman')")
    parser.add_argument(
        "--endpoint-url",
        default=os.environ.get("R2_ENDPOINT_URL", ""),
        help="S3-compatible endpoint URL (default: https://$R2_ACCOUNT_ID.r2.cloudflarestorage.com)",
    )
    parser.add_argument("--account-id", default=os.environ.get("R2_ACCOUNT_ID", ""), help="Cloudflare account ID")
    parser.add_argument("--prune", action="store_true", help="Delete obsolete remote keys under --prefix after Phase 3")
    parser.add_argument("--dry-run", action="store_true", help="Plan uploads/deletes without mutating R2")
    parser.add_argument("--verify-live-url", default=None, help="Optional live public URL to verify after publish")
    parser.add_argument("--verify-sha256", default=None, help="Expected SHA-256 for --verify-live-url")
    args = parser.parse_args(argv)

    endpoint = args.endpoint_url.strip()
    if not endpoint:
        if not args.account_id.strip():
            parser.error("set --endpoint-url or --account-id / R2_ACCOUNT_ID")
        endpoint = f"https://{args.account_id.strip()}.r2.cloudflarestorage.com"

    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    if not access_key or not secret_key:
        parser.error("R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY environment variables are required")

    if args.verify_live_url and not args.dry_run and not args.verify_sha256:
        parser.error("--verify-sha256 is required with --verify-live-url")

    client = R2Client(
        endpoint_url=endpoint,
        bucket=args.bucket,
        access_key=access_key,
        secret_key=secret_key,
    )
    summary = publish_directory(
        client=client,
        source_dir=args.source_dir,
        prefix=args.prefix,
        prune=args.prune,
        dry_run=args.dry_run,
    )
    print(
        f"{LOG_PREFIX} complete: staged={summary['total_staged']} "
        f"uploaded={len(summary['uploaded'])} skipped={len(summary['skipped'])} pruned={len(summary['pruned'])}"
    )
    if args.verify_live_url and not args.dry_run:
        verify_live_sha256(args.verify_live_url, args.verify_sha256)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
