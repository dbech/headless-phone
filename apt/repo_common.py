"""Shared stdlib repository helpers for apt/build_repo.py and pacman/build_repo.py.

Consolidates GPG public-key validation & signing/verification, bounded HTTP fetches,
deterministic gzip compression, kernel version pruning, kernel module-tree identity
verification, strict recipe-digest parsing, and HTML index page rendering.

Zero third-party dependencies (Python 3.11+ stdlib + gpg).

License: AGPL-3.0-only
"""

from __future__ import annotations

import functools
import gzip
import hashlib
import html
import io
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SECRET_KEY_MARKER_RE = re.compile(r"BEGIN\s+PGP\s+(PRIVATE|SECRET)\s+KEY", re.IGNORECASE)
KERNEL_FAMILY_RE = re.compile(r"^(headless-phone-kernel-[a-z0-9]+)(?:-.+)?$")
KERNEL_META_PKG_RE = re.compile(r"^headless-phone-kernel-[a-z0-9]+$")
KERNEL_VERSIONED_PKG_RE = re.compile(r"^(headless-phone-kernel-[a-z0-9]+)-(.+)$")
KVER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
SAFE_ARCH_RE = re.compile(r"^[A-Za-z0-9_]+$")


def compress_gzip_deterministic(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()


def _require_gpg(context: str = "") -> str:
    gpg = shutil.which("gpg")
    if not gpg:
        suffix = f" for {context}" if context else ""
        raise RuntimeError(f"gpg not found on PATH{suffix}")
    return gpg


def build_gpg_sign_cmd(
    *,
    gpg_key_id: str | None,
    gpg_homedir: pathlib.Path | None,
) -> list[str]:
    """Return base batch GPG signing command with SHA256 digest."""
    cmd = [_require_gpg(), "--batch", "--yes", "--no-tty", "--digest-algo", "SHA256"]
    if gpg_homedir is not None:
        cmd.extend(["--homedir", str(gpg_homedir)])
    if gpg_key_id:
        cmd.extend(["--local-user", gpg_key_id])
    return cmd


def validate_and_export_public_key(
    public_key_path: pathlib.Path,
    *,
    expected_fpr: str | None = None,
    temp_prefix: str = "repo-pubkey-check-",
) -> tuple[str, bytes]:
    """Validate that public_key_path contains ONLY a single public PGP key (no secret packets)
    and return (primary_fingerprint, fresh_armored_public_key_bytes)."""
    if not public_key_path.is_file():
        raise FileNotFoundError(f"public key not found: {public_key_path}")
    raw_bytes = public_key_path.read_bytes()
    raw_text = raw_bytes.decode("utf-8", errors="ignore")
    if SECRET_KEY_MARKER_RE.search(raw_text):
        raise ValueError(f"refusing to publish secret/private key material passed as --public-key: {public_key_path}")

    gpg = _require_gpg("public key validation")

    with tempfile.TemporaryDirectory(prefix=temp_prefix) as tmp:
        os.chmod(tmp, 0o700)
        pkt = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--list-packets", str(public_key_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if pkt.returncode != 0:
            raise ValueError(f"invalid OpenPGP key file {public_key_path}: {pkt.stderr.strip()}")
        pkt_out = (pkt.stdout + "\n" + pkt.stderr).lower()
        if ":secret key packet:" in pkt_out or ":secret sub key packet:" in pkt_out:
            raise ValueError(f"refusing secret key packet in --public-key file: {public_key_path}")

        imp = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--import", str(public_key_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if imp.returncode != 0:
            raise ValueError(f"failed to import public key {public_key_path}: {imp.stderr.strip()}")

        sec = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--list-secret-keys", "--with-colons"],
            capture_output=True,
            text=True,
            check=False,
        )
        if any(line.startswith(("sec:", "ssb:")) for line in sec.stdout.splitlines()):
            raise ValueError(f"refusing secret key imported from --public-key file: {public_key_path}")

        pub = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--list-keys", "--with-colons"],
            capture_output=True,
            text=True,
            check=False,
        )
        primary_fprs: list[str] = []
        in_primary = False
        for line in pub.stdout.splitlines():
            cols = line.split(":")
            if cols[0] == "pub":
                in_primary = True
            elif cols[0] == "sub":
                in_primary = False
            elif cols[0] == "fpr" and in_primary and len(cols) > 9:
                primary_fprs.append(cols[9].upper())
                in_primary = False

        if len(primary_fprs) != 1:
            raise ValueError(f"expected exactly 1 public key in {public_key_path}, found {len(primary_fprs)}")
        fpr = primary_fprs[0]
        if expected_fpr and fpr != expected_fpr.strip().upper():
            raise ValueError(
                f"public key fingerprint mismatch: {public_key_path} has {fpr}, expected {expected_fpr.strip().upper()}"
            )

        exp = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--armor", "--export", fpr],
            capture_output=True,
            check=False,
        )
        if exp.returncode != 0 or not exp.stdout:
            raise RuntimeError(f"failed to re-export public-only key {fpr}")
        if SECRET_KEY_MARKER_RE.search(exp.stdout.decode("utf-8", errors="ignore")):
            raise RuntimeError("internal error: exported public key unexpectedly contained secret key header")
        return fpr, exp.stdout


def _check_validsig_stdout(stdout: str, *, expected_fpr: str | None, label: str) -> None:
    validsig_lines = [ln for ln in stdout.splitlines() if ln.startswith("[GNUPG:] VALIDSIG ")]
    if not validsig_lines:
        raise RuntimeError(f"GPG verification missing VALIDSIG status for {label}")
    if expected_fpr:
        parts = validsig_lines[0].split()
        want = expected_fpr.strip().upper()
        sig_fpr = parts[2].upper() if len(parts) > 2 else ""
        primary_fpr = parts[11].upper() if len(parts) > 11 else sig_fpr
        if want not in (sig_fpr, primary_fpr):
            raise RuntimeError(
                f"GPG signature fingerprint mismatch for {label}: signed by {primary_fpr} (sig {sig_fpr}), expected {want}"
            )


def _import_pubkey_into_homedir(gpg: str, tmp: str, public_key_bytes: bytes, *, label: str) -> None:
    key_file = pathlib.Path(tmp) / "pub.asc"
    key_file.write_bytes(public_key_bytes)
    imp = subprocess.run(
        [gpg, "--batch", "--no-tty", "--homedir", tmp, "--import", str(key_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    if imp.returncode != 0:
        raise RuntimeError(f"failed to import public key for {label}: {imp.stderr.strip()}")


def verify_gpg_detached(
    data_bytes: bytes,
    sig_bytes: bytes,
    public_key_bytes: bytes,
    *,
    expected_fpr: str | None,
    label: str = "artifact",
    temp_prefix: str = "repo-verify-gpg-",
) -> None:
    """Verify a detached GPG signature in an isolated GNUPGHOME with VALIDSIG fingerprint check."""
    gpg = _require_gpg("signature verification")
    with tempfile.TemporaryDirectory(prefix=temp_prefix) as tmp:
        os.chmod(tmp, 0o700)
        tmp_dir = pathlib.Path(tmp)
        _import_pubkey_into_homedir(gpg, tmp, public_key_bytes, label=label)
        data_file = tmp_dir / "payload"
        sig_file = tmp_dir / "payload.sig"
        data_file.write_bytes(data_bytes)
        sig_file.write_bytes(sig_bytes)

        v = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--status-fd", "1", "--verify", str(sig_file), str(data_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if v.returncode != 0:
            raise RuntimeError(f"GPG signature verification failed for {label}: {v.stderr.strip()}")
        _check_validsig_stdout(v.stdout, expected_fpr=expected_fpr, label=label)


def verify_gpg_clearsigned(
    inrelease_bytes: bytes,
    public_key_bytes: bytes,
    *,
    expected_fpr: str | None,
    label: str = "InRelease",
    temp_prefix: str = "repo-verify-inrel-",
) -> str:
    """Verify a single-block clearsigned OpenPGP document (no unsigned wrapper text)
    against public_key_bytes in an isolated GNUPGHOME and return the authenticated plaintext."""
    stripped = inrelease_bytes.strip()
    if (
        not stripped.startswith(b"-----BEGIN PGP SIGNED MESSAGE-----")
        or not stripped.endswith(b"-----END PGP SIGNATURE-----")
        or inrelease_bytes.count(b"-----BEGIN PGP SIGNED MESSAGE-----") != 1
        or inrelease_bytes.count(b"-----END PGP SIGNATURE-----") != 1
    ):
        raise RuntimeError(f"{label} must contain a single PGP clearsigned block with no unsigned wrapper text")

    gpg = _require_gpg(f"{label} verification")
    with tempfile.TemporaryDirectory(prefix=temp_prefix) as tmp:
        os.chmod(tmp, 0o700)
        tmp_dir = pathlib.Path(tmp)
        _import_pubkey_into_homedir(gpg, tmp, public_key_bytes, label=label)
        inrel_file = tmp_dir / "InRelease"
        out_file = tmp_dir / "payload.verified"
        inrel_file.write_bytes(inrelease_bytes)

        dec = subprocess.run(
            [
                gpg,
                "--batch",
                "--no-tty",
                "--homedir",
                tmp,
                "--status-fd",
                "1",
                "--output",
                str(out_file),
                "--decrypt",
                str(inrel_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if dec.returncode != 0 or not out_file.is_file():
            raise RuntimeError(f"{label} signature verification failed: {dec.stderr.strip()}")
        _check_validsig_stdout(dec.stdout, expected_fpr=expected_fpr, label=label)
        return out_file.read_text(encoding="utf-8")


def http_get_bytes(
    url: str,
    *,
    max_bytes: int,
    user_agent: str,
    timeout: float = 30.0,
    cache_bust: str | None = None,
    allow_404: bool = False,
) -> bytes | None:
    """Bounded HTTP GET returning raw bytes (or None on 404 when allow_404=True)."""
    fetch_url = url
    if cache_bust and url.startswith(("http://", "https://")):
        sep = "&" if "?" in url else "?"
        fetch_url = f"{url}{sep}cb={urllib.parse.quote(cache_bust, safe='')}"
    req = urllib.request.Request(
        fetch_url,
        headers={
            "User-Agent": user_agent,
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"unexpected HTTP {status} fetching {url}")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise RuntimeError(f"response from {url} exceeded {max_bytes} byte safety limit")
            if not data:
                raise RuntimeError(f"empty response fetching {url}")
            return data
    except urllib.error.HTTPError as exc:
        if allow_404 and exc.code == 404:
            return None
        raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error fetching {url}: {exc.reason}") from exc


def parse_recipe_digest_args(
    raw_items: list[str],
    files: list[pathlib.Path] | None = None,
    *,
    safe_token_re: re.Pattern[str],
) -> dict[str, str]:
    """Strictly parse pkg=64-hex-sha256 specifiers from CLI items and optional files."""
    digests: dict[str, str] = {}

    def _add(raw_spec: str, *, source: str) -> None:
        raw = raw_spec.strip()
        if not raw or "=" not in raw:
            raise ValueError(f"invalid recipe digest specifier {raw_spec!r} ({source}): expected pkg=64-hex-sha256")
        pkg, sha = raw.split("=", 1)
        pkg = pkg.strip()
        sha = sha.strip().lower()
        if not pkg or not safe_token_re.match(pkg) or not SHA256_HEX_RE.match(sha):
            raise ValueError(f"invalid recipe digest specifier {raw_spec!r} ({source}): expected pkg=64-hex-sha256")
        if pkg in digests and digests[pkg] != sha:
            raise ValueError(f"conflicting recipe digests for package {pkg!r}")
        digests[pkg] = sha

    for item in raw_items:
        _add(item, source="cli")
    for fpath in files or []:
        if not fpath.is_file():
            raise FileNotFoundError(f"recipe digest file not found: {fpath}")
        for line in fpath.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            _add(stripped, source=str(fpath))
    return digests


def prune_old_kernel_versions(
    by_coord: dict[tuple[str, str, str], Any],
    *,
    max_kernel_versions: int,
    version_cmp: Callable[[str, str], int],
    family_for_entry: Callable[[tuple[str, str, str], Any], str | None],
    is_primary_entry: Callable[[tuple[str, str, str], Any], bool],
) -> list[tuple[str, str, str]]:
    """Keep at most max_kernel_versions newest versions per headless-phone-kernel-* family."""
    if max_kernel_versions <= 0:
        return []

    families: dict[tuple[str, str], dict[str, list[tuple[str, str, str]]]] = {}
    for coord, entry in by_coord.items():
        _pkg, ver, arch = coord
        family = family_for_entry(coord, entry)
        if family is None:
            continue
        families.setdefault((family, arch), {}).setdefault(ver, []).append(coord)

    pruned: list[tuple[str, str, str]] = []
    for _fam, by_ver in families.items():
        ordered_vers = sorted(by_ver.keys(), key=functools.cmp_to_key(version_cmp), reverse=True)
        keep_vers = set(ordered_vers[:max_kernel_versions])
        for ver, coords in by_ver.items():
            if any(is_primary_entry(c, by_coord[c]) for c in coords):
                keep_vers.add(ver)
        for ver in ordered_vers:
            if ver in keep_vers:
                continue
            for coord in by_ver[ver]:
                by_coord.pop(coord, None)
                pruned.append(coord)
    return sorted(pruned)


def verify_kernel_module_stamps(
    *,
    pkgname: str,
    pkg_arch: str,
    pkg_label: str,
    files: list[str],
    module_entries_by_kver: dict[str, dict[str, bytes]],
    stamp_raw_by_kver: dict[str, str],
    ko_stamp_raw_by_kver: dict[str, str],
    arch_independent_label: str,
) -> tuple[bool, str]:
    """Validate kernel package usrmerge layout and modules.sha256 / modules-ko.sha256 stamps.

    Returns `(is_versioned_kernel, verified_modules_sha256)`.
    """
    if not pkgname.startswith("headless-phone-kernel-"):
        return False, ""
    if any(
        p.startswith("lib/modules/")
        or p.startswith("lib/headless-phone/boot/")
        or p in ("lib/modules", "lib/headless-phone/boot")
        for p in files
    ):
        raise ValueError(f"kernel package {pkg_label} must install under usr/lib/, not unmerged lib/")

    has_boot_or_mod_files = any(
        p.startswith("usr/lib/modules/")
        or p.startswith("usr/lib/headless-phone/boot/")
        or p in ("usr/lib/modules", "usr/lib/headless-phone/boot")
        for p in files
    )
    if KERNEL_META_PKG_RE.match(pkgname) and not has_boot_or_mod_files:
        return False, ""

    if pkg_arch == arch_independent_label:
        raise ValueError(
            f"versioned kernel package {pkg_label} must target a concrete architecture, not {arch_independent_label!r}"
        )
    if len(module_entries_by_kver) != 1:
        raise ValueError(
            f"versioned kernel package {pkg_label} must contain exactly one usr/lib/modules/<kver>/ tree "
            f"(found {sorted(module_entries_by_kver.keys())})"
        )
    kver, kver_entries = next(iter(module_entries_by_kver.items()))
    if not kver_entries:
        raise ValueError(f"versioned kernel package {pkg_label} has empty usr/lib/modules/{kver}/ tree")
    if not KVER_RE.fullmatch(kver):
        raise ValueError(f"versioned kernel package {pkg_label} has invalid kernel release {kver!r}")
    expected_kver_suffix = re.sub(r"[^a-z0-9.+-]+", "-", kver.lower()).strip("-")
    km = KERNEL_VERSIONED_PKG_RE.match(pkgname)
    if km is None or km.group(2) != expected_kver_suffix:
        raise ValueError(
            f"versioned kernel package {pkg_label} pkgname {pkgname!r} does not match "
            f"archived kernel release {kver!r} (expected suffix {expected_kver_suffix!r})"
        )

    h_all = hashlib.sha256()
    h_ko = hashlib.sha256()
    for rel in sorted(kver_entries.keys()):
        entry_bytes = kver_entries[rel]
        h_all.update(entry_bytes)
        if rel.endswith((".ko", ".ko.gz", ".ko.xz", ".ko.zst")):
            h_ko.update(entry_bytes)
    computed_sha = h_all.hexdigest()
    computed_ko_sha = h_ko.hexdigest()

    for stamp_name, stamp_map, expected_sha in (
        ("modules.sha256", stamp_raw_by_kver, computed_sha),
        ("modules-ko.sha256", ko_stamp_raw_by_kver, computed_ko_sha),
    ):
        if set(stamp_map.keys()) != {kver}:
            raise ValueError(
                f"versioned kernel package {pkg_label} is missing usr/lib/headless-phone/boot/{kver}/{stamp_name} "
                f"(found stamps for {sorted(stamp_map.keys())})"
            )
        raw_stamp = stamp_map[kver]
        if not re.fullmatch(r"[0-9a-fA-F]{64}\r?\n?", raw_stamp):
            raise ValueError(f"versioned kernel package {pkg_label} has malformed {stamp_name}: {raw_stamp!r}")
        stamp_sha = raw_stamp.strip().lower()
        if stamp_sha != expected_sha:
            raise ValueError(
                f"versioned kernel package {pkg_label} {stamp_name} ({stamp_sha}) "
                f"does not match archived usr/lib/modules/{kver}/ tree ({expected_sha})"
            )

    return True, computed_sha


def parse_kernel_module_history(
    doc: dict[str, Any],
    *,
    version_key: str,
    arch_independent_label: str,
    expected_arch: str | None = None,
    source_label: str = "manifest",
) -> dict[tuple[str, str], tuple[str, str]]:
    """Parse durable kernel release -> module-tree SHA-256 history from signed manifest JSON."""
    if "kernel_module_history" not in doc:
        return {}
    raw = doc["kernel_module_history"]
    if not isinstance(raw, dict):
        raise RuntimeError(f"malformed kernel_module_history in {source_label} (expected object)")
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or "|" not in key:
            raise RuntimeError(f"malformed kernel_module_history key in {source_label}: {key!r}")
        pkgname, pkg_arch = key.split("|", 1)
        if not KERNEL_VERSIONED_PKG_RE.match(pkgname) or not SAFE_ARCH_RE.match(pkg_arch) or pkg_arch == arch_independent_label:
            raise RuntimeError(f"invalid kernel_module_history coordinate in {source_label}: {key!r}")
        if expected_arch is not None and pkg_arch != expected_arch:
            raise RuntimeError(
                f"kernel_module_history arch mismatch in {source_label}: {key!r} (expected {expected_arch!r})"
            )
        if not isinstance(val, dict):
            raise RuntimeError(f"malformed kernel_module_history value for {key!r} in {source_label}")
        msha = val.get("modules_sha256")
        pver = val.get(version_key)
        if not isinstance(msha, str) or not SHA256_HEX_RE.match(msha.lower()):
            raise RuntimeError(f"invalid modules_sha256 in kernel_module_history for {key!r}: {msha!r}")
        if not isinstance(pver, str) or not pver.strip():
            raise RuntimeError(f"invalid {version_key} in kernel_module_history for {key!r}: {pver!r}")
        out[(pkgname, pkg_arch)] = (msha.lower(), pver.strip())
    return out


def render_package_table(rows: list[tuple[str, str, str, int, str, str, str]]) -> str:
    """Render an HTML package table from `(name, ver, arch, size, href, label, sha256)` tuples."""
    if not rows:
        body = '<tr><td colspan="6">(no packages)</td></tr>'
    else:
        body = "\n".join(
            "<tr>"
            f"<td><code>{html.escape(name)}</code></td>"
            f"<td><code>{html.escape(ver)}</code></td>"
            f"<td><code>{html.escape(arch)}</code></td>"
            f"<td>{size:,} B</td>"
            f'<td><a href="{html.escape(href)}"><code>{html.escape(label)}</code></a></td>'
            f"<td><code>{html.escape(sha256[:16])}…</code></td>"
            "</tr>"
            for name, ver, arch, size, href, label, sha256 in rows
        )
    return (
        "<table>\n"
        "<thead>\n"
        "<tr><th>Package</th><th>Version</th><th>Arch</th><th>Size</th><th>Download</th><th>SHA-256</th></tr>\n"
        "</thead>\n"
        "<tbody>\n"
        f"{body}\n"
        "</tbody>\n"
        "</table>"
    )


def render_repo_index_html(
    *,
    title: str,
    intro_html: str,
    setup_heading: str,
    setup_intro_html: str,
    setup_pre_html: str,
    sections_html: str,
) -> str:
    """Render the shared static repository index.html layout for APT and Pacman."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 920px; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; color: #1f2328; }}
  pre, code {{ background: #f6f8fa; border-radius: 6px; }}
  code {{ padding: 0.15em 0.35em; font-size: 0.9em; }}
  pre {{ padding: 1rem; overflow-x: auto; }}
  table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; }}
  th, td {{ border: 1px solid #d0d7de; padding: 0.5rem 0.75rem; text-align: left; }}
  th {{ background: #f6f8fa; }}
</style>
</head>
<body>
<h1>{html.escape(title)}</h1>
<p>{intro_html}</p>

<h2>{html.escape(setup_heading)}</h2>
<p>{setup_intro_html}</p>
<pre><code>{setup_pre_html}</code></pre>

{sections_html}
</body>
</html>
"""
