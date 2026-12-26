#!/usr/bin/env python3
"""Check for new upstream aristocratos/btop releases and update VERSIONS.env + Arch PKGBUILD.

Zero third-party Python dependencies (Python 3.11+ stdlib + patch).

Usage:
  packages/btop/update_upstream.py --check-only [--tag vX.Y.Z] [--github-output FILE]
  packages/btop/update_upstream.py [--tag vX.Y.Z] [--verify-patches] [--github-output FILE]

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from typing import Any

_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_ENV_ASSIGN_RE = re.compile(r'^([A-Z0-9_]+)="([^"\r\n]*)"\s*$')
_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_TARBALL_BYTES = 64 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
_MAX_ERROR_CHARS = 4000


def parse_semver(version_or_tag: str) -> tuple[int, int, int]:
    """Parse '1.4.8' or 'v1.4.8' into a strict 3-tuple of ints."""
    raw = version_or_tag.strip()
    if raw.startswith("v"):
        m = _TAG_RE.match(raw)
    else:
        m = _TAG_RE.match("v" + raw)
    if not m:
        raise ValueError(f"invalid stable btop version/tag: {version_or_tag!r} (expected vX.Y.Z)")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def parse_versions_env(path: pathlib.Path) -> dict[str, str]:
    """Parse double-quoted KEY="VALUE" assignments from packages/btop/VERSIONS.env."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _ENV_ASSIGN_RE.match(s)
        if m:
            values[m.group(1)] = m.group(2)
    return values


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "headless-phone-btop-updater/1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_json(url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=_github_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"unexpected HTTP {status} fetching {url}")
            raw = resp.read(_MAX_JSON_BYTES + 1)
            if len(raw) > _MAX_JSON_BYTES:
                raise RuntimeError(f"JSON response from {url} exceeded {_MAX_JSON_BYTES} byte limit")
            doc = json.loads(raw.decode("utf-8"))
            if not isinstance(doc, dict):
                raise RuntimeError(f"expected JSON object from {url}")
            return doc
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error fetching {url}: {exc.reason}") from exc


def _http_download_file(url: str, dest: pathlib.Path, *, timeout: float = 60.0) -> str:
    """Download url to dest (bounded) and return its SHA-256 hex digest."""
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS download URL: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": "headless-phone-btop-updater/1"})
    h = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"unexpected HTTP {status} downloading {url}")
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_TARBALL_BYTES:
                        raise RuntimeError(f"tarball from {url} exceeded {_MAX_TARBALL_BYTES} byte limit")
                    h.update(chunk)
                    out.write(chunk)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} downloading {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error downloading {url}: {exc.reason}") from exc
    if total == 0:
        raise RuntimeError(f"empty tarball downloaded from {url}")
    return h.hexdigest()


def fetch_upstream_release(
    *,
    upstream_repo: str = "aristocratos/btop",
    tag: str | None = None,
    api_base: str = "https://api.github.com",
) -> dict[str, Any]:
    """Fetch metadata for the latest (or specified) stable upstream btop release."""
    base = api_base.rstrip("/")
    if tag is not None:
        tag = tag.strip()
    if tag:
        parse_semver(tag)
        if not tag.startswith("v"):
            tag = f"v{tag}"
        url = f"{base}/repos/{upstream_repo}/releases/tags/{tag}"
    else:
        url = f"{base}/repos/{upstream_repo}/releases/latest"

    rel = _http_get_json(url)
    if rel.get("draft"):
        raise RuntimeError(f"release {rel.get('tag_name')!r} is a draft")
    if rel.get("prerelease"):
        raise RuntimeError(f"release {rel.get('tag_name')!r} is a prerelease")

    tag_name = str(rel.get("tag_name", "")).strip()
    m = _TAG_RE.match(tag_name)
    if not m:
        raise RuntimeError(f"upstream tag {tag_name!r} does not match stable pattern vX.Y.Z")
    version = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    published_at = str(rel.get("published_at") or rel.get("created_at") or "").strip()
    html_url = str(rel.get("html_url") or f"https://github.com/{upstream_repo}/releases/tag/{tag_name}").strip()

    epoch: int | None = None
    if published_at:
        dt = datetime.datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        epoch = int(dt.timestamp())

    return {
        "tag": tag_name,
        "version": version,
        "published_at": published_at,
        "published_epoch": epoch,
        "html_url": html_url,
    }


def resolve_tag_commit(
    *,
    upstream_repo: str = "aristocratos/btop",
    tag: str,
    api_base: str = "https://api.github.com",
) -> str:
    """Resolve a git tag (lightweight or annotated) to its 40-char commit SHA."""
    base = api_base.rstrip("/")
    ref_doc = _http_get_json(f"{base}/repos/{upstream_repo}/git/ref/tags/{tag}")
    obj = ref_doc.get("object")
    if not isinstance(obj, dict):
        raise RuntimeError(f"malformed git ref response for tag {tag}")

    obj_type = str(obj.get("type", ""))
    obj_sha = str(obj.get("sha", "")).lower()

    hops = 0
    while obj_type == "tag":
        hops += 1
        if hops > 5:
            raise RuntimeError(f"too many nested tag objects resolving {tag}")
        if not _COMMIT_RE.match(obj_sha):
            raise RuntimeError(f"invalid tag object SHA {obj_sha!r} for {tag}")
        tag_doc = _http_get_json(f"{base}/repos/{upstream_repo}/git/tags/{obj_sha}")
        inner = tag_doc.get("object")
        if not isinstance(inner, dict):
            raise RuntimeError(f"malformed annotated tag object {obj_sha}")
        obj_type = str(inner.get("type", ""))
        obj_sha = str(inner.get("sha", "")).lower()

    if obj_type != "commit" or not _COMMIT_RE.match(obj_sha):
        raise RuntimeError(f"tag {tag} did not resolve to a valid commit SHA (type={obj_type!r}, sha={obj_sha!r})")
    return obj_sha


def update_versions_env_text(
    text: str,
    *,
    version: str,
    tag: str,
    commit: str,
    tarball_url: str,
    tarball_sha256: str,
    deb_version: str,
    arch_pkgrel: str,
    source_date_epoch: int,
) -> str:
    """Update pinned btop fields in packages/btop/VERSIONS.env while preserving structure/comments."""
    updates = {
        "BTOP_UPSTREAM_VERSION": version,
        "BTOP_UPSTREAM_TAG": tag,
        "BTOP_UPSTREAM_COMMIT": commit,
        "BTOP_UPSTREAM_TARBALL_URL": tarball_url,
        "BTOP_UPSTREAM_TARBALL_SHA256": tarball_sha256,
        "BTOP_DEB_VERSION": deb_version,
        "BTOP_ARCH_PKGREL": arch_pkgrel,
        "BTOP_SOURCE_DATE_EPOCH": str(source_date_epoch),
    }
    seen: set[str] = set()
    out_lines: list[str] = []
    for raw in text.splitlines():
        m = _ENV_ASSIGN_RE.match(raw.strip())
        if m and m.group(1) in updates:
            key = m.group(1)
            out_lines.append(f'{key}="{updates[key]}"')
            seen.add(key)
        else:
            out_lines.append(raw)

    missing = sorted(set(updates) - seen)
    if missing:
        raise ValueError(f"VERSIONS.env missing expected keys: {', '.join(missing)}")
    return "\n".join(out_lines) + "\n"


def lf_sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def update_pkgbuild_text(
    text: str,
    *,
    version: str,
    pkgrel: str,
    tarball_sha256: str,
    local_file_hashes: list[str],
) -> str:
    """Update pkgver, pkgrel, and sha256sums in rootfs/arch/packages/btop/PKGBUILD."""
    if not _SHA256_RE.match(tarball_sha256):
        raise ValueError(f"invalid tarball SHA-256: {tarball_sha256!r}")
    for h in local_file_hashes:
        if not _SHA256_RE.match(h):
            raise ValueError(f"invalid local file SHA-256: {h!r}")

    new_text, n_ver = re.subn(r"^pkgver=.*$", f"pkgver={version}", text, count=1, flags=re.MULTILINE)
    if n_ver != 1:
        raise ValueError("PKGBUILD missing pkgver= line")
    new_text, n_rel = re.subn(r"^pkgrel=.*$", f"pkgrel={pkgrel}", new_text, count=1, flags=re.MULTILINE)
    if n_rel != 1:
        raise ValueError("PKGBUILD missing pkgrel= line")

    all_hashes = [tarball_sha256, *local_file_hashes]
    indent = " " * len("sha256sums=(")
    if len(all_hashes) == 1:
        sums_block = f"sha256sums=({all_hashes[0]})"
    else:
        sums_block = (
            f"sha256sums=({all_hashes[0]}\n"
            + "\n".join(f"{indent}{h}" for h in all_hashes[1:])
            + ")"
        )

    new_text, n_sums = re.subn(
        r"^sha256sums=\([^)]*\)",
        sums_block,
        new_text,
        count=1,
        flags=re.MULTILINE | re.DOTALL,
    )
    if n_sums != 1:
        raise ValueError("PKGBUILD missing sha256sums=(...) block")
    return new_text


def verify_tarball_commit(tarball_path: pathlib.Path, expected_commit: str, *, require_header: bool = True) -> None:
    """Verify the git-archive PAX global header commit SHA matches expected_commit."""
    want = expected_commit.strip().lower()
    if not _COMMIT_RE.match(want):
        raise ValueError(f"invalid expected commit SHA: {expected_commit!r}")
    with tarfile.open(tarball_path, mode="r:gz") as tf:
        comment = str(tf.pax_headers.get("comment", "")).strip().lower()
    if not comment:
        if require_header:
            raise RuntimeError(f"tarball {tarball_path.name} missing git-archive PAX commit comment header")
        return
    if comment != want:
        raise RuntimeError(
            f"tarball {tarball_path.name} commit header {comment!r} does not match resolved tag commit {want!r}"
        )


def _safe_extract_tar_gz(tarball_path: pathlib.Path, dest_dir: pathlib.Path) -> None:
    """Safely extract a .tar.gz archive into dest_dir with size bounds and no path traversal."""
    dest_resolved = dest_dir.resolve()
    total_size = 0
    with tarfile.open(tarball_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            total_size += max(member.size, 0)
            if total_size > _MAX_EXTRACTED_BYTES:
                raise RuntimeError(f"extracted tarball size exceeded {_MAX_EXTRACTED_BYTES} byte limit")
            p = pathlib.PurePosixPath(member.name)
            if p.is_absolute() or ".." in p.parts:
                raise RuntimeError(f"unsafe path in tarball: {member.name!r}")
            target = (dest_dir / member.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise RuntimeError(f"tarball member escapes extraction dir: {member.name!r}")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest_dir, filter="data")
        else:
            for member in tf.getmembers():
                if member.issym():
                    link_target = (dest_dir / pathlib.PurePosixPath(member.name).parent / member.linkname).resolve()
                    if link_target != dest_resolved and dest_resolved not in link_target.parents:
                        raise RuntimeError(f"unsafe symlink target in tarball: {member.name!r} -> {member.linkname!r}")
                elif member.islnk():
                    link_target = (dest_dir / member.linkname).resolve()
                    if link_target != dest_resolved and dest_resolved not in link_target.parents:
                        raise RuntimeError(f"unsafe hardlink target in tarball: {member.name!r} -> {member.linkname!r}")
            tf.extractall(dest_dir)


def verify_patches_apply(
    *,
    tarball_path: pathlib.Path,
    version: str,
    btop_dir: pathlib.Path,
) -> tuple[bool, str]:
    """Verify packages/btop/src/btop_pixel.hpp + patches/*.patch apply cleanly with --fuzz=0."""
    patch_bin = shutil.which("patch")
    if not patch_bin:
        return False, "patch binary not found on PATH"

    patches = sorted((btop_dir / "patches").glob("*.patch"))
    if not patches:
        return False, f"no patch files found under {btop_dir / 'patches'}"
    header = btop_dir / "src" / "btop_pixel.hpp"
    if not header.is_file():
        return False, f"missing telemetry header {header}"

    with tempfile.TemporaryDirectory(prefix="btop-patch-check-") as td:
        tmp = pathlib.Path(td)
        _safe_extract_tar_gz(tarball_path, tmp)
        src_dir = tmp / f"btop-{version}"
        if not src_dir.is_dir():
            return False, f"expected extracted directory btop-{version} missing from tarball"
        linux_dir = src_dir / "src" / "linux"
        if not linux_dir.is_dir():
            return False, f"expected src/linux directory missing inside btop-{version}"
        shutil.copyfile(header, linux_dir / "btop_pixel.hpp")

        for p in patches:
            proc = subprocess.run(
                [patch_bin, "-d", str(src_dir), "-p1", "--fuzz=0", "--batch", "--forward"],
                input=p.read_bytes().replace(b"\r\n", b"\n"),
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                combined = (
                    proc.stdout.decode("utf-8", errors="replace")
                    + "\n"
                    + proc.stderr.decode("utf-8", errors="replace")
                ).strip()
                if len(combined) > _MAX_ERROR_CHARS:
                    combined = combined[-_MAX_ERROR_CHARS:]
                return False, f"patch {p.name} failed (rc={proc.returncode}):\n{combined}"

    return True, ""


def _write_github_outputs(path: pathlib.Path, outputs: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for key, val in outputs.items():
            if val is None:
                sval = ""
            elif isinstance(val, bool):
                sval = "true" if val else "false"
            else:
                sval = str(val)
            if "\n" in sval or "\r" in sval:
                delim = f"EOF_{hashlib.sha256(sval.encode('utf-8')).hexdigest()[:16]}"
                fh.write(f"{key}<<{delim}\n{sval}\n{delim}\n")
            else:
                fh.write(f"{key}={sval}\n")


def _extract_pkgbuild_local_sources(pkgbuild_text: str, btop_dir: pathlib.Path) -> list[pathlib.Path]:
    """Return local source files referenced in PKGBUILD source=(...) after source[0] (the tarball)."""
    m = re.search(r"^source=\(([^)]*)\)", pkgbuild_text, re.MULTILINE | re.DOTALL)
    if not m:
        raise ValueError("PKGBUILD missing source=(...) array")
    tokens = [tok.strip().strip("'\"") for tok in m.group(1).split() if tok.strip()]
    if len(tokens) < 2:
        raise ValueError("PKGBUILD source=(...) must include upstream tarball and local telemetry files")
    local_paths: list[pathlib.Path] = []
    for name in tokens[1:]:
        if "://" in name:
            raise ValueError(f"unexpected remote source entry in PKGBUILD: {name!r}")
        matches = list(btop_dir.glob(f"*/{name}"))
        if len(matches) != 1:
            raise FileNotFoundError(f"expected exactly 1 local file for PKGBUILD source {name!r} under {btop_dir}")
        local_paths.append(matches[0])
    return local_paths


def main(argv: list[str] | None = None) -> int:
    default_root = pathlib.Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Check and apply upstream aristocratos/btop version updates.")
    parser.add_argument("--repo-root", type=pathlib.Path, default=default_root)
    parser.add_argument("--upstream-repo", default="aristocratos/btop")
    parser.add_argument("--api-base", default="https://api.github.com")
    parser.add_argument("--tag", default=None, help="Explicit release tag (e.g. v1.4.9); default checks latest")
    parser.add_argument("--check-only", action="store_true", help="Only check whether a newer release exists")
    parser.add_argument("--verify-patches", action="store_true", help="Verify patches apply cleanly with --fuzz=0")
    parser.add_argument("--fail-on-patch-error", action="store_true", help="Exit non-zero if --verify-patches fails")
    parser.add_argument("--force", action="store_true", help="Apply even if target version is not newer than current")
    parser.add_argument("--github-output", type=pathlib.Path, default=None, help="Append key=value outputs to this file")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    btop_dir = repo_root / "packages" / "btop"
    versions_path = btop_dir / "VERSIONS.env"
    pkgbuild_path = repo_root / "rootfs" / "arch" / "packages" / "btop" / "PKGBUILD"

    cur_env = parse_versions_env(versions_path)
    cur_ver = cur_env["BTOP_UPSTREAM_VERSION"]
    cur_tuple = parse_semver(cur_ver)

    rel = fetch_upstream_release(
        upstream_repo=args.upstream_repo,
        tag=args.tag.strip() if args.tag and args.tag.strip() else None,
        api_base=args.api_base,
    )
    new_ver = rel["version"]
    new_tag = rel["tag"]
    new_tuple = parse_semver(new_ver)
    update_available = (new_tuple > cur_tuple) or bool(args.force)

    deb_version = f"{new_ver}-1+headless1"
    arch_pkgrel = "1"
    if new_tuple == cur_tuple and args.force:
        deb_version = cur_env.get("BTOP_DEB_VERSION", deb_version)
        arch_pkgrel = cur_env.get("BTOP_ARCH_PKGREL", arch_pkgrel)

    result: dict[str, Any] = {
        "update_available": update_available,
        "old_version": cur_ver,
        "new_version": new_ver,
        "new_tag": new_tag,
        "release_url": rel["html_url"],
        "new_commit": "",
        "tarball_sha256": "",
        "deb_version": deb_version,
        "arch_pkgrel": arch_pkgrel,
        "patch_ok": False,
        "patch_error": "",
    }

    if args.check_only or not update_available:
        if args.github_output is not None:
            _write_github_outputs(args.github_output, result)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            status = "update available" if update_available else "up to date"
            print(f"[btop-upstream] {status}: current={cur_ver}, upstream={new_ver} ({new_tag})")
        return 0

    commit_sha = resolve_tag_commit(upstream_repo=args.upstream_repo, tag=new_tag, api_base=args.api_base)
    tarball_url = f"https://github.com/{args.upstream_repo}/archive/refs/tags/{new_tag}.tar.gz"

    prev_epoch = int(cur_env.get("BTOP_SOURCE_DATE_EPOCH", "0") or "0")
    rel_epoch = rel["published_epoch"] or int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    new_epoch = max(prev_epoch, rel_epoch)

    with tempfile.TemporaryDirectory(prefix="btop-upstream-") as td:
        tarball_path = pathlib.Path(td) / f"btop-{new_ver}.tar.gz"
        tarball_sha256 = _http_download_file(tarball_url, tarball_path)
        verify_tarball_commit(tarball_path, commit_sha, require_header=True)

        result["new_commit"] = commit_sha
        result["tarball_sha256"] = tarball_sha256

        if args.verify_patches:
            ok, err = verify_patches_apply(tarball_path=tarball_path, version=new_ver, btop_dir=btop_dir)
            result["patch_ok"] = ok
            result["patch_error"] = err
        else:
            result["patch_ok"] = True

    if result["patch_ok"]:
        new_versions_text = update_versions_env_text(
            versions_path.read_text(encoding="utf-8"),
            version=new_ver,
            tag=new_tag,
            commit=commit_sha,
            tarball_url=tarball_url,
            tarball_sha256=tarball_sha256,
            deb_version=result["deb_version"],
            arch_pkgrel=result["arch_pkgrel"],
            source_date_epoch=new_epoch,
        )
        pkgbuild_text = pkgbuild_path.read_text(encoding="utf-8")
        local_sources = _extract_pkgbuild_local_sources(pkgbuild_text, btop_dir)
        new_pkgbuild_text = update_pkgbuild_text(
            pkgbuild_text,
            version=new_ver,
            pkgrel=result["arch_pkgrel"],
            tarball_sha256=tarball_sha256,
            local_file_hashes=[lf_sha256(p) for p in local_sources],
        )
        versions_path.write_text(new_versions_text, encoding="utf-8", newline="\n")
        pkgbuild_path.write_text(new_pkgbuild_text, encoding="utf-8", newline="\n")

    if args.github_output is not None:
        _write_github_outputs(args.github_output, result)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if result["patch_ok"]:
            print(
                f"[btop-upstream] updated {cur_ver} -> {new_ver} "
                f"(commit={commit_sha[:12]}, deb={result['deb_version']}, arch_pkgrel={result['arch_pkgrel']})"
            )
        else:
            print(f"[btop-upstream] patches failed on {new_tag}:\n{result['patch_error']}", file=sys.stderr)

    if args.fail_on_patch_error and not result["patch_ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
