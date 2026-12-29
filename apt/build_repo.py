#!/usr/bin/env python3
"""Build, carry forward, fetch-verify, and GPG-sign a static Debian APT repository for headless-phone.

Produces a standard DEB822-compatible repository layout suitable for static
hosting (e.g. Cloudflare R2 at https://repo.headless-phone.funnyhat.club/apt/):

    <output_dir>/
      headless-phone.asc
      index.html
      pool/main/<prefix>/<source>/<pkg>_<ver>_<arch>.deb
      dists/<suite>/
        Release
        Release.gpg
        InRelease
        main/binary-<arch>/
          Packages
          Packages.gz
          Packages.xz
          Release
          by-hash-generations.json
          by-hash/SHA256/<sha256>
          by-hash/SHA512/<sha512>

Zero third-party Python dependencies (Python 3.11+ stdlib + gpg/dpkg-deb).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import datetime
import email.utils
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_CONTROL_FIELD_RE = re.compile(r"^([A-Za-z0-9-]+):[ \t]*(.*)$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9.+~:-]+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA512_HEX_RE = re.compile(r"^[0-9a-f]{128}$")
_SECRET_KEY_MARKER_RE = re.compile(r"BEGIN\s+PGP\s+(PRIVATE|SECRET)\s+KEY", re.IGNORECASE)
_MAX_INDEX_BLOB_BYTES = 16 * 1024 * 1024
_MAX_DEB_BYTES = 128 * 1024 * 1024


def format_rfc2822_utc(dt: datetime.datetime | None = None) -> str:
    """Format a UTC datetime in locale-independent Debian Release RFC 2822 form."""
    now = datetime.datetime.now(datetime.timezone.utc) if dt is None else dt.astimezone(datetime.timezone.utc)
    return (
        f"{_DAYS[now.weekday()]}, {now.day:02d} {_MONTHS[now.month - 1]} {now.year:04d} "
        f"{now.hour:02d}:{now.minute:02d}:{now.second:02d} UTC"
    )


def _extract_deb_control_pure_python(deb_path: pathlib.Path) -> str:
    """Fallback pure-Python ar/tar reader for DEBIAN/control when dpkg-deb is unavailable."""
    data = deb_path.read_bytes()
    if len(data) < 8 or data[:8] != b"!<arch>\n":
        raise ValueError(f"{deb_path} is not a valid Debian ar archive")
    pos = 8
    while pos + 60 <= len(data):
        hdr = data[pos : pos + 60]
        if hdr[58:60] != b"`\n":
            raise ValueError(f"corrupt ar member header in {deb_path} at offset {pos}")
        name = hdr[0:16].decode("ascii", errors="replace").strip().rstrip("/")
        size = int(hdr[48:58].decode("ascii").strip())
        pos += 60
        member_bytes = data[pos : pos + size]
        pos += size + (size % 2)
        if name.startswith("control.tar"):
            if name.endswith(".gz"):
                mode = "r:gz"
            elif name.endswith(".xz"):
                mode = "r:xz"
            elif name == "control.tar":
                mode = "r:"
            else:
                raise RuntimeError(f"unsupported control archive compression '{name}' without dpkg-deb")
            with tarfile.open(fileobj=io.BytesIO(member_bytes), mode=mode) as tf:
                for m in tf.getmembers():
                    clean = m.name.lstrip("./")
                    if clean == "control":
                        f = tf.extractfile(m)
                        if f is not None:
                            return f.read().decode("utf-8", errors="replace")
            raise ValueError(f"control file missing inside {name} of {deb_path}")
    raise ValueError(f"control.tar* member missing in {deb_path}")


def read_deb_control(deb_path: pathlib.Path) -> str:
    """Read raw DEBIAN/control text from a .deb package."""
    dpkg_deb = shutil.which("dpkg-deb")
    if dpkg_deb:
        proc = subprocess.run(
            [dpkg_deb, "-f", str(deb_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"dpkg-deb -f {deb_path} failed: {proc.stderr.strip()}")
        return proc.stdout
    return _extract_deb_control_pure_python(deb_path)


def parse_control_fields(control_text: str) -> dict[str, str]:
    """Parse top-level RFC822 control fields."""
    fields: dict[str, str] = {}
    last_key: str | None = None
    for raw in control_text.splitlines():
        if not raw.strip():
            break
        if raw[0] in (" ", "\t"):
            if last_key is not None:
                fields[last_key] = fields[last_key] + "\n" + raw
            continue
        m = _CONTROL_FIELD_RE.match(raw)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        fields[key] = val
        last_key = key
    return fields


def parse_packages_entries(packages_text: str) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Strictly parse an APT Packages index into {(Package, Version, Architecture): metadata}.

    Fails closed (raises ValueError) on empty input, malformed stanzas, missing
    mandatory fields, invalid SHA256/Size, or unsafe Filename paths.
    """
    stripped = packages_text.strip()
    if not stripped:
        raise ValueError("Packages index is empty")

    entries: dict[tuple[str, str, str], dict[str, Any]] = {}
    blocks = [b for b in re.split(r"\n[ \t]*\n", stripped) if b.strip()]
    if not blocks:
        raise ValueError("Packages index contains no package stanzas")

    for idx, block in enumerate(blocks):
        fields = parse_control_fields(block)
        pkg = fields.get("Package", "").strip()
        ver = fields.get("Version", "").strip()
        arch = fields.get("Architecture", "").strip()
        filename = fields.get("Filename", "").strip()
        sha256 = fields.get("SHA256", "").strip().lower()
        size_raw = fields.get("Size", "").strip()
        if not (pkg and ver and arch and filename and sha256):
            raise ValueError(f"malformed Packages stanza #{idx + 1}: missing mandatory fields")
        for field_name, val in (("Package", pkg), ("Version", ver), ("Architecture", arch)):
            if not _SAFE_TOKEN_RE.match(val):
                raise ValueError(f"unsafe {field_name} value {val!r} in Packages stanza #{idx + 1}")
        if not _SHA256_HEX_RE.match(sha256):
            raise ValueError(f"invalid SHA256 {sha256!r} in Packages stanza #{idx + 1}")
        if filename.startswith("/") or ".." in pathlib.PurePosixPath(filename).parts or not filename.startswith("pool/"):
            raise ValueError(f"unsafe Filename {filename!r} in Packages stanza #{idx + 1}")
        size: int | None = None
        if size_raw:
            if not size_raw.isdigit():
                raise ValueError(f"invalid Size {size_raw!r} in Packages stanza #{idx + 1}")
            size = int(size_raw)
        coord = (pkg, ver, arch)
        if coord in entries:
            raise ValueError(f"duplicate package coordinates in Packages index: {coord}")
        entries[coord] = {"filename": filename, "sha256": sha256, "size": size}

    return entries


def parse_packages_index(packages_text: str) -> dict[tuple[str, str, str], str]:
    """Strictly parse an existing APT Packages file into {(Package, Version, Architecture): sha256}."""
    entries = parse_packages_entries(packages_text)
    return {coord: meta["sha256"] for coord, meta in entries.items()}


def parse_release_checksums(release_text: str) -> dict[str, dict[str, tuple[str, int]]]:
    """Parse SHA256 and SHA512 sections from a verified Release file into {algo: {relpath: (hex, size)}}."""
    out: dict[str, dict[str, tuple[str, int]]] = {}
    for header, algo, hex_re in (
        ("SHA256", "sha256", _SHA256_HEX_RE),
        ("SHA512", "sha512", _SHA512_HEX_RE),
    ):
        m = re.search(rf"^{header}:\s*\n((?:[ \t]+[^\n]+(?:\n|\Z))+)", release_text, re.MULTILINE)
        if not m:
            raise ValueError(f"Release file missing {header} checksum section")
        section: dict[str, tuple[str, int]] = {}
        for line in m.group(1).splitlines():
            cols = line.strip().split()
            if len(cols) != 3:
                raise ValueError(f"malformed {header} entry in Release: {line!r}")
            digest, sz_raw, rel = cols[0].lower(), cols[1], cols[2]
            if not hex_re.match(digest) or not sz_raw.isdigit():
                raise ValueError(f"invalid {header} entry in Release: {line!r}")
            section[rel] = (digest, int(sz_raw))
        out[algo] = section
    return out


def compute_hashes(data: bytes) -> dict[str, str]:
    return {
        "md5": hashlib.md5(data).hexdigest(),
        "sha1": hashlib.sha1(data).hexdigest(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "sha512": hashlib.sha512(data).hexdigest(),
    }


def pool_prefix(source_pkg: str) -> str:
    low = source_pkg.lower()
    if low.startswith("lib") and len(low) >= 4:
        return low[:4]
    return low[:1]


def build_package_stanza(control_text: str, rel_filename: str, deb_bytes: bytes) -> str:
    """Build a canonical APT Packages stanza from DEBIAN/control + pool metadata."""
    hashes = compute_hashes(deb_bytes)
    lines: list[str] = []
    skip_fields = {"filename", "size", "md5sum", "sha1", "sha256", "sha512"}
    skipping_continuation = False

    for raw in control_text.splitlines():
        if not raw.strip():
            break
        if raw[0] in (" ", "\t"):
            if not skipping_continuation:
                lines.append(raw)
            continue
        m = _CONTROL_FIELD_RE.match(raw)
        if m and m.group(1).lower() in skip_fields:
            skipping_continuation = True
            continue
        skipping_continuation = False
        lines.append(raw)

    lines.extend(
        [
            f"Filename: {rel_filename}",
            f"Size: {len(deb_bytes)}",
            f"MD5sum: {hashes['md5']}",
            f"SHA1: {hashes['sha1']}",
            f"SHA256: {hashes['sha256']}",
            f"SHA512: {hashes['sha512']}",
        ]
    )
    return "\n".join(lines) + "\n"


def compress_gzip_deterministic(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()


def build_release_file(
    *,
    origin: str,
    label: str,
    suite: str,
    codename: str,
    architectures: list[str],
    components: list[str],
    description: str,
    index_files: dict[str, bytes],
    date_str: str | None = None,
    valid_until_str: str | None = None,
    valid_days: int = 90,
) -> str:
    """Build a Debian top-level dists/<suite>/Release file with Valid-Until and Acquire-By-Hash."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ts = date_str or format_rfc2822_utc(now)
    if valid_until_str is not None:
        valid_until = valid_until_str
    elif valid_days > 0:
        valid_until = format_rfc2822_utc(now + datetime.timedelta(days=valid_days))
    else:
        valid_until = ""

    sorted_paths = sorted(index_files.keys())
    hashed = {rel: (len(index_files[rel]), compute_hashes(index_files[rel])) for rel in sorted_paths}

    lines = [
        f"Origin: {origin}",
        f"Label: {label}",
        f"Suite: {suite}",
        f"Codename: {codename}",
        f"Date: {ts}",
    ]
    if valid_until:
        lines.append(f"Valid-Until: {valid_until}")
    lines.extend(
        [
            f"Architectures: {' '.join(architectures)}",
            f"Components: {' '.join(components)}",
            f"Description: {description}",
            "Acquire-By-Hash: yes",
        ]
    )
    for header, algo in (("MD5Sum", "md5"), ("SHA1", "sha1"), ("SHA256", "sha256"), ("SHA512", "sha512")):
        lines.append(f"{header}:")
        for rel in sorted_paths:
            size, h = hashed[rel]
            lines.append(f" {h[algo]} {size:16d} {rel}")
    return "\n".join(lines) + "\n"


def _deb_char_order(ch: str) -> int:
    if ch == "~":
        return -1
    if not ch:
        return 0
    if ch.isalpha():
        return ord(ch)
    return ord(ch) + 256


def _deb_verrevcmp(a: str, b: str) -> int:
    """Exact Debian Policy §5.6.12 version segment comparator."""
    ia = ib = 0
    na, nb = len(a), len(b)
    while ia < na or ib < nb:
        while (ia < na and not a[ia].isdigit()) or (ib < nb and not b[ib].isdigit()):
            ca = a[ia] if (ia < na and not a[ia].isdigit()) else ""
            cb = b[ib] if (ib < nb and not b[ib].isdigit()) else ""
            oa, ob = _deb_char_order(ca), _deb_char_order(cb)
            if oa != ob:
                return -1 if oa < ob else 1
            if ca:
                ia += 1
            if cb:
                ib += 1
        ja = ia
        while ja < na and a[ja].isdigit():
            ja += 1
        jb = ib
        while jb < nb and b[jb].isdigit():
            jb += 1
        va = int(a[ia:ja]) if ja > ia else 0
        vb = int(b[ib:jb]) if jb > ib else 0
        if va != vb:
            return -1 if va < vb else 1
        ia, ib = ja, jb
    return 0


def compare_deb_versions(a: str, b: str) -> int:
    """Compare two Debian version strings per Debian Policy §5.6.12 (-1, 0, +1)."""
    def _split(v: str) -> tuple[int, str, str]:
        epoch = 0
        if ":" in v:
            ep_s, v = v.split(":", 1)
            epoch = int(ep_s) if ep_s.isdigit() else 0
        if "-" in v:
            up, rev = v.rsplit("-", 1)
        else:
            up, rev = v, ""
        return epoch, up, rev

    ea, ua, ra = _split(a)
    eb, ub, rb = _split(b)
    if ea != eb:
        return -1 if ea < eb else 1
    c = _deb_verrevcmp(ua, ub)
    if c != 0:
        return c
    return _deb_verrevcmp(ra, rb)


def _prune_old_kernel_versions(
    by_coord: dict[tuple[str, str, str], tuple[dict[str, Any], bytes]],
    *,
    input_coords: set[tuple[str, str, str]],
    max_kernel_versions: int,
) -> list[tuple[str, str, str]]:
    """Keep at most max_kernel_versions newest versions per headless-phone-kernel-* package family."""
    if max_kernel_versions <= 0:
        return []
    import functools

    # Group kernel packages by source/family (e.g. headless-phone-kernel-raven) and architecture.
    families: dict[tuple[str, str], dict[str, list[tuple[str, str, str]]]] = {}
    for coord, (rec, _data) in by_coord.items():
        pkg, ver, arch = coord
        src = rec.get("source", pkg)
        if not (pkg.startswith("headless-phone-kernel-") or src.startswith("headless-phone-kernel-")):
            continue
        fam_key = (src if src.startswith("headless-phone-kernel-") else pkg, arch)
        families.setdefault(fam_key, {}).setdefault(ver, []).append(coord)

    pruned: list[tuple[str, str, str]] = []
    for _fam, by_ver in families.items():
        ordered_vers = sorted(by_ver.keys(), key=functools.cmp_to_key(compare_deb_versions), reverse=True)
        keep_vers = set(ordered_vers[:max_kernel_versions])
        # Always preserve any version explicitly supplied in the current build inputs.
        for ver, coords in by_ver.items():
            if any(c in input_coords for c in coords):
                keep_vers.add(ver)
        for ver in ordered_vers:
            if ver in keep_vers:
                continue
            for coord in by_ver[ver]:
                by_coord.pop(coord, None)
                pruned.append(coord)
    return sorted(pruned)


def render_index_html(
    *,
    repo_url: str,
    suite: str,
    component: str,
    origin: str,
    packages: list[dict[str, Any]],
    key_filename: str | None,
) -> str:
    clean_url = repo_url.rstrip("/")
    rows = []
    for p in packages:
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(p['package'])}</code></td>"
            f"<td><code>{html.escape(p['version'])}</code></td>"
            f"<td><code>{html.escape(p['arch'])}</code></td>"
            f"<td>{p['size']:,} B</td>"
            f"<td><a href=\"{html.escape(p['rel_filename'])}\"><code>{html.escape(pathlib.Path(p['rel_filename']).name)}</code></a></td>"
            f"<td><code>{html.escape(p['sha256'][:16])}…</code></td>"
            "</tr>"
        )
    table_body = "\n".join(rows) if rows else "<tr><td colspan=\"6\">(no packages)</td></tr>"
    key_file = key_filename or "headless-phone.asc"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(origin)} APT Repository</title>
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
<h1>{html.escape(origin)} APT Repository</h1>
<p>Signed Debian <code>{html.escape(suite)}</code> (<code>arm64</code>) packages for <a href="https://github.com/dbech/headless-phone">dbech/headless-phone</a>.</p>

<h2>Quick Setup (Debian 13 arm64 devices)</h2>
<p>Freshly flashed <code>headless-phone</code> images preinstall <code>headless-phone-system</code>, <code>headless-phone-device-&lt;codename&gt;</code>, <code>headless-phone-kernel-&lt;codename&gt;</code>, and Pixel/Qualcomm-aware <code>btop</code>. Keep everything — Debian, Docker, hardware CLIs, and the kernel — updated with <code>sudo apt update &amp;&amp; sudo apt upgrade</code>.</p>
<pre><code>sudo install -d -m 0755 /usr/share/keyrings
sudo curl -fsSL {html.escape(clean_url)}/{html.escape(key_file)} -o /usr/share/keyrings/headless-phone.asc
sudo tee /etc/apt/sources.list.d/headless-phone.sources &gt;/dev/null &lt;&lt;'EOF'
Types: deb
URIs: {html.escape(clean_url)}
Suites: {html.escape(suite)}
Components: {html.escape(component)}
Architectures: arm64
Signed-By: /usr/share/keyrings/headless-phone.asc
EOF
sudo tee /etc/apt/preferences.d/90-headless-phone &gt;/dev/null &lt;&lt;'EOF'
Package: btop
Pin: release o={html.escape(origin)}
Pin-Priority: 900
EOF
sudo apt update &amp;&amp; sudo apt install headless-phone-system btop</code></pre>

<h2>Packages</h2>
<table>
<thead>
<tr><th>Package</th><th>Version</th><th>Arch</th><th>Size</th><th>Download</th><th>SHA-256</th></tr>
</thead>
<tbody>
{table_body}
</tbody>
</table>
</body>
</html>
"""


def validate_and_export_public_key(
    public_key_path: pathlib.Path,
    *,
    expected_fpr: str | None = None,
) -> tuple[str, bytes]:
    """Validate that public_key_path contains ONLY a single public PGP key (no secret packets)
    and return (primary_fingerprint, fresh_armored_public_key_bytes)."""
    if not public_key_path.is_file():
        raise FileNotFoundError(f"public key not found: {public_key_path}")
    raw_bytes = public_key_path.read_bytes()
    raw_text = raw_bytes.decode("utf-8", errors="ignore")
    if _SECRET_KEY_MARKER_RE.search(raw_text):
        raise ValueError(f"refusing to publish secret/private key material passed as --public-key: {public_key_path}")

    gpg = shutil.which("gpg")
    if not gpg:
        raise RuntimeError("gpg not found on PATH for public key validation")

    with tempfile.TemporaryDirectory(prefix="apt-pubkey-check-") as tmp:
        os.chmod(tmp, 0o700)
        pkt = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--list-packets", str(public_key_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if pkt.returncode != 0:
            raise ValueError(f"invalid OpenPGP key file {public_key_path}: {pkt.stderr.strip()}")
        pkt_out = pkt.stdout + "\n" + pkt.stderr
        if ":secret key packet:" in pkt_out.lower() or ":secret sub key packet:" in pkt_out.lower():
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
            if not cols:
                continue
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
        if _SECRET_KEY_MARKER_RE.search(exp.stdout.decode("utf-8", errors="ignore")):
            raise RuntimeError("internal error: exported public key unexpectedly contained secret key header")
        return fpr, exp.stdout


def sign_release(
    release_path: pathlib.Path,
    *,
    gpg_key_id: str | None,
    gpg_homedir: pathlib.Path | None,
    gpg_passphrase_file: pathlib.Path | None,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Sign Release -> Release.gpg (detached) and InRelease (clearsigned)."""
    gpg = shutil.which("gpg")
    if not gpg:
        raise RuntimeError("gpg not found on PATH")

    base_cmd = [gpg, "--batch", "--yes", "--no-tty", "--digest-algo", "SHA256"]
    if gpg_homedir is not None:
        base_cmd.extend(["--homedir", str(gpg_homedir)])
    if gpg_key_id:
        base_cmd.extend(["--local-user", gpg_key_id])
    if gpg_passphrase_file is not None:
        base_cmd.extend(["--pinentry-mode", "loopback", "--passphrase-file", str(gpg_passphrase_file)])

    release_gpg = release_path.with_name("Release.gpg")
    inrelease = release_path.with_name("InRelease")

    for cmd in (
        base_cmd + ["--armor", "--detach-sign", "--output", str(release_gpg), str(release_path)],
        base_cmd + ["--clearsign", "--output", str(inrelease), str(release_path)],
    ):
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"gpg signing failed: {proc.stderr.strip() or proc.stdout.strip()}")

    return release_gpg, inrelease


def verify_signatures(
    release_path: pathlib.Path,
    release_gpg: pathlib.Path,
    inrelease: pathlib.Path,
    public_key_bytes: bytes,
    *,
    expected_fpr: str | None = None,
) -> None:
    """Verify Release.gpg and InRelease against public_key_bytes in an isolated GNUPGHOME,
    checking both exit code and VALIDSIG primary fingerprint."""
    gpg = shutil.which("gpg")
    if not gpg:
        raise RuntimeError("gpg not found on PATH for signature verification")
    with tempfile.TemporaryDirectory(prefix="apt-verify-gpg-") as tmp:
        os.chmod(tmp, 0o700)
        key_file = pathlib.Path(tmp) / "pub.asc"
        key_file.write_bytes(public_key_bytes)
        imp = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--import", str(key_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if imp.returncode != 0:
            raise RuntimeError(f"failed to import public key for verification: {imp.stderr.strip()}")
        for args in (
            ["--status-fd", "1", "--verify", str(release_gpg), str(release_path)],
            ["--status-fd", "1", "--verify", str(inrelease)],
        ):
            v = subprocess.run(
                [gpg, "--batch", "--no-tty", "--homedir", tmp] + args,
                capture_output=True,
                text=True,
                check=False,
            )
            if v.returncode != 0:
                raise RuntimeError(f"GPG signature verification failed for {args}: {v.stderr.strip()}")
            validsig_lines = [ln for ln in v.stdout.splitlines() if ln.startswith("[GNUPG:] VALIDSIG ")]
            if not validsig_lines:
                raise RuntimeError(f"GPG verification missing VALIDSIG status for {args}")
            if expected_fpr:
                parts = validsig_lines[0].split()
                want = expected_fpr.strip().upper()
                sig_fpr = parts[2].upper() if len(parts) > 2 else ""
                primary_fpr = parts[11].upper() if len(parts) > 11 else sig_fpr
                if want not in (sig_fpr, primary_fpr):
                    raise RuntimeError(
                        f"GPG signature fingerprint mismatch: signed by {primary_fpr} (sig {sig_fpr}), expected {want}"
                    )


def verify_and_extract_inrelease(
    inrelease_bytes: bytes,
    public_key_bytes: bytes,
    *,
    expected_fpr: str,
    require_unexpired: bool = False,
) -> str:
    """Verify clearsigned InRelease against public_key_bytes and return the signed Release text."""
    gpg = shutil.which("gpg")
    if not gpg:
        raise RuntimeError("gpg not found on PATH for InRelease verification")
    with tempfile.TemporaryDirectory(prefix="apt-verify-inrel-") as tmp:
        os.chmod(tmp, 0o700)
        key_file = pathlib.Path(tmp) / "pub.asc"
        inrel_file = pathlib.Path(tmp) / "InRelease"
        rel_out = pathlib.Path(tmp) / "Release.verified"
        key_file.write_bytes(public_key_bytes)
        inrel_file.write_bytes(inrelease_bytes)

        imp = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", tmp, "--import", str(key_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if imp.returncode != 0:
            raise RuntimeError(f"failed to import public key: {imp.stderr.strip()}")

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
                str(rel_out),
                "--decrypt",
                str(inrel_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if dec.returncode != 0 or not rel_out.is_file():
            raise RuntimeError(f"InRelease signature verification failed: {dec.stderr.strip()}")
        validsig_lines = [ln for ln in dec.stdout.splitlines() if ln.startswith("[GNUPG:] VALIDSIG ")]
        if not validsig_lines:
            raise RuntimeError("InRelease verification missing VALIDSIG status")
        parts = validsig_lines[0].split()
        want = expected_fpr.strip().upper()
        sig_fpr = parts[2].upper() if len(parts) > 2 else ""
        primary_fpr = parts[11].upper() if len(parts) > 11 else sig_fpr
        if want not in (sig_fpr, primary_fpr):
            raise RuntimeError(f"InRelease signed by {primary_fpr} (sig {sig_fpr}), expected {want}")

        rel_text = rel_out.read_text(encoding="utf-8")
        if require_unexpired:
            vu_match = re.search(r"^Valid-Until:\s*(.+)$", rel_text, re.MULTILINE)
            if not vu_match:
                raise RuntimeError("signed Release is missing Valid-Until header")
            vu_dt = email.utils.parsedate_to_datetime(vu_match.group(1).strip())
            if vu_dt.tzinfo is None:
                vu_dt = vu_dt.replace(tzinfo=datetime.timezone.utc)
            if vu_dt <= datetime.datetime.now(datetime.timezone.utc):
                raise RuntimeError(f"signed Release Valid-Until has expired: {vu_match.group(1).strip()}")
        return rel_text


def _http_get_bytes(url: str, *, max_bytes: int, timeout: float = 30.0, cache_bust: str | None = None) -> bytes:
    fetch_url = url
    if cache_bust and url.startswith(("http://", "https://")):
        sep = "&" if "?" in url else "?"
        fetch_url = f"{url}{sep}cb={urllib.parse.quote(cache_bust, safe='')}"
    req = urllib.request.Request(
        fetch_url,
        headers={
            "User-Agent": "headless-phone-apt-sync/1",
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
        raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error fetching {url}: {exc.reason}") from exc


def _parse_recipe_digest_args(raw_items: list[str]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for item in raw_items:
        raw = item.strip()
        if not raw or "=" not in raw:
            raise ValueError(f"invalid recipe digest specifier {item!r}: expected pkg=sha256")
        pkg, sha = raw.split("=", 1)
        pkg = pkg.strip()
        sha = sha.strip().lower()
        if not pkg or not _SAFE_TOKEN_RE.match(pkg) or not _SHA256_HEX_RE.match(sha):
            raise ValueError(f"invalid recipe digest specifier {item!r}: expected pkg=64-hex-sha256")
        if pkg in digests and digests[pkg] != sha:
            raise ValueError(f"conflicting recipe digests for package {pkg!r}")
        digests[pkg] = sha
    return digests


def _matches_package_selector(selectors: set[str], pkg: str, ver: str) -> bool:
    return pkg in selectors or f"{pkg}={ver}" in selectors


def _parse_recipe_manifest_bytes(raw: bytes, *, source_label: str) -> dict[tuple[str, str, str], tuple[str, str]]:
    """Strictly parse recipe-manifest.json into {(pkg, ver, arch): (deb_sha256, recipe_sha256)}."""
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict) or doc.get("schema_version") != 1:
        raise RuntimeError(f"malformed {source_label}: expected schema_version=1 JSON object")
    entries = doc.get("packages")
    if not isinstance(entries, list):
        raise RuntimeError(f"malformed {source_label}: packages must be a list")
    out: dict[tuple[str, str, str], tuple[str, str]] = {}
    for item in entries:
        if not isinstance(item, dict):
            raise RuntimeError(f"malformed {source_label}: package entry must be an object")
        pkg = str(item.get("package", "")).strip()
        ver = str(item.get("version", "")).strip()
        arch = str(item.get("arch", "")).strip()
        deb_sha = str(item.get("sha256", "")).strip().lower()
        if not (pkg and ver and arch and _SHA256_HEX_RE.match(deb_sha)):
            raise RuntimeError(f"invalid entry in {source_label}: {item!r}")
        r_raw = item.get("recipe_sha256")
        if r_raw is not None:
            r_sha = str(r_raw).strip().lower()
            if not _SHA256_HEX_RE.match(r_sha):
                raise RuntimeError(f"invalid recipe_sha256 in {source_label}: {item!r}")
            coord = (pkg, ver, arch)
            if coord in out and out[coord] != (deb_sha, r_sha):
                raise RuntimeError(f"conflicting recipe-manifest entries for {coord} in {source_label}")
            out[coord] = (deb_sha, r_sha)
    return out


def fetch_verified_live_repo(
    *,
    repo_url: str,
    public_key: pathlib.Path,
    dest_dir: pathlib.Path,
    suite: str = "trixie",
    component: str = "main",
    arch: str = "arm64",
    retain_by_hash_generations: int = 2,
    require_unexpired: bool = False,
    allow_by_hash_recovery: bool = False,
    only_packages: set[str] | None = None,
    require_recipe_digests: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Fail-closed fetch and cryptographic authentication of a live published APT repo.

    Authenticates:
      1. dists/<suite>/InRelease against committed public_key (VALIDSIG fingerprint match)
      2. dists/<suite>/<component>/binary-<arch>/{Packages,Packages.gz,Packages.xz,Release}
         (and recipe-manifest.json when listed in signed Release)
         against the signed Release SHA256 and SHA512 checksums
      3. Published .deb files listed in Packages against signed SHA256 and Size
         (filtered to only_packages / require_recipe_digests when provided)
      4. Up to retain_by_hash_generations prior by-hash generations on full snapshots
         (self-authenticated by SHA256 + SHA512 content hash)

    Populates dest_dir so it can be passed directly to build_repo(--carry-forward-dir,
    --existing-packages, and for signature renewal --deb-dir <dest_dir>/debs).
    """
    base_url = repo_url.rstrip("/")
    if require_recipe_digests:
        for req_pkg, req_sha in require_recipe_digests.items():
            if not req_pkg or not _SAFE_TOKEN_RE.match(req_pkg) or not _SHA256_HEX_RE.match(req_sha):
                raise ValueError(f"invalid require_recipe_digests entry {req_pkg!r}={req_sha!r}")
    expected_fpr, pub_bytes = validate_and_export_public_key(public_key)
    cb = uuid.uuid4().hex

    inrel_url = f"{base_url}/dists/{suite}/InRelease"
    inrel_bytes = _http_get_bytes(inrel_url, max_bytes=_MAX_INDEX_BLOB_BYTES, timeout=timeout, cache_bust=cb)
    rel_text = verify_and_extract_inrelease(
        inrel_bytes,
        pub_bytes,
        expected_fpr=expected_fpr,
        require_unexpired=require_unexpired,
    )
    checksums = parse_release_checksums(rel_text)

    bin_rel = f"{component}/binary-{arch}"
    dest_bin = dest_dir / "dists" / suite / bin_rel
    dest_sha256 = dest_bin / "by-hash" / "SHA256"
    dest_sha512 = dest_bin / "by-hash" / "SHA512"
    dest_debs = dest_dir / "debs"
    for managed_dir in (dest_bin, dest_debs):
        if managed_dir.exists():
            shutil.rmtree(managed_dir)
    dest_sha256.mkdir(parents=True, exist_ok=True)
    dest_sha512.mkdir(parents=True, exist_ok=True)
    dest_debs.mkdir(parents=True, exist_ok=True)

    (dest_dir / "dists" / suite / "Release.verified").write_text(rel_text, encoding="utf-8", newline="\n")

    live_gen: list[dict[str, Any]] = []
    packages_bytes: bytes | None = None
    recipe_manifest_bytes: bytes | None = None
    index_names = ["Packages", "Packages.gz", "Packages.xz", "Release"]
    recipe_rel_key = f"{bin_rel}/recipe-manifest.json"
    if recipe_rel_key in checksums["sha256"] or recipe_rel_key in checksums["sha512"]:
        index_names.append("recipe-manifest.json")

    for fname in index_names:
        rel_key = f"{bin_rel}/{fname}"
        if rel_key not in checksums["sha256"] or rel_key not in checksums["sha512"]:
            raise RuntimeError(f"signed Release missing required index entry {rel_key}")
        want_sha256, want_sz256 = checksums["sha256"][rel_key]
        want_sha512, want_sz512 = checksums["sha512"][rel_key]
        if want_sz256 != want_sz512:
            raise RuntimeError(f"inconsistent signed Release sizes for {rel_key}")

        blob: bytes | None = None
        try:
            cand = _http_get_bytes(f"{base_url}/dists/{suite}/{rel_key}", max_bytes=_MAX_INDEX_BLOB_BYTES, timeout=timeout, cache_bust=cb)
            h = compute_hashes(cand)
            if len(cand) != want_sz256 or h["sha256"] != want_sha256 or h["sha512"] != want_sha512:
                raise RuntimeError(f"signed index checksum mismatch for {rel_key}")
            blob = cand
        except RuntimeError as direct_exc:
            if not allow_by_hash_recovery:
                raise
            # Interrupted Phase-2 publish can leave a mutable index ahead of signed InRelease;
            # recover the exact cryptographically verified blob from immutable by-hash/SHA256.
            by_hash_url = f"{base_url}/dists/{suite}/{bin_rel}/by-hash/SHA256/{want_sha256}"
            cand = _http_get_bytes(by_hash_url, max_bytes=_MAX_INDEX_BLOB_BYTES, timeout=timeout, cache_bust=cb)
            h = compute_hashes(cand)
            if len(cand) != want_sz256 or h["sha256"] != want_sha256 or h["sha512"] != want_sha512:
                raise RuntimeError(f"by-hash recovery checksum mismatch for {rel_key} ({direct_exc})") from direct_exc
            print(
                f"[apt-fetch-live] WARN: live {rel_key} inconsistent with signed InRelease ({direct_exc}); "
                f"recovered verified blob from by-hash/SHA256/{want_sha256}"
            )
            blob = cand

        (dest_bin / fname).write_bytes(blob)
        (dest_sha256 / want_sha256).write_bytes(blob)
        (dest_sha512 / want_sha512).write_bytes(blob)
        live_gen.append({"name": fname, "sha256": want_sha256, "sha512": want_sha512, "size": len(blob)})
        if fname == "Packages":
            packages_bytes = blob
        elif fname == "recipe-manifest.json":
            recipe_manifest_bytes = blob

    assert packages_bytes is not None
    pkg_entries = parse_packages_entries(packages_bytes.decode("utf-8", errors="strict"))
    recipe_by_coord: dict[tuple[str, str, str], tuple[str, str]] = {}
    if recipe_manifest_bytes is not None:
        recipe_by_coord = _parse_recipe_manifest_bytes(
            recipe_manifest_bytes,
            source_label=f"signed {recipe_rel_key}",
        )

    fetched_debs: list[dict[str, Any]] = []
    for (pkg, ver, pkg_arch), meta in sorted(pkg_entries.items()):
        if only_packages is not None and not _matches_package_selector(only_packages, pkg, ver):
            continue
        if require_recipe_digests and pkg in require_recipe_digests:
            rec_info = recipe_by_coord.get((pkg, ver, pkg_arch))
            if rec_info is None or rec_info[0] != meta["sha256"] or rec_info[1] != require_recipe_digests[pkg]:
                continue
        rel_fn = meta["filename"]
        want_sha256 = meta["sha256"]
        want_size = meta["size"]
        deb_bytes = _http_get_bytes(f"{base_url}/{rel_fn}", max_bytes=_MAX_DEB_BYTES, timeout=timeout, cache_bust=cb)
        got_sha256 = hashlib.sha256(deb_bytes).hexdigest()
        if got_sha256 != want_sha256:
            raise RuntimeError(
                f"live .deb SHA-256 mismatch for {pkg}={ver} ({pkg_arch}): got {got_sha256}, want {want_sha256}"
            )
        if want_size is not None and len(deb_bytes) != want_size:
            raise RuntimeError(
                f"live .deb size mismatch for {pkg}={ver} ({pkg_arch}): got {len(deb_bytes)}, want {want_size}"
            )
        deb_name = pathlib.PurePosixPath(rel_fn).name
        deb_dest = dest_debs / deb_name
        deb_dest.write_bytes(deb_bytes)
        fetched_debs.append(
            {
                "package": pkg,
                "version": ver,
                "arch": pkg_arch,
                "filename": rel_fn,
                "local_path": str(deb_dest),
                "sha256": got_sha256,
                "size": len(deb_bytes),
            }
        )

    # Carry forward prior by-hash generations from by-hash-generations.json on full snapshots.
    # Selective single-package lookups (`only_packages`) skip prior by-hash history.
    generations: list[list[dict[str, Any]]] = [live_gen]
    max_fetch_gens = 1 + max(retain_by_hash_generations, 0)
    if only_packages is None and max_fetch_gens > 1:
        hist_url = f"{base_url}/dists/{suite}/{bin_rel}/by-hash-generations.json"
        hist_fetch_url = f"{hist_url}?cb={urllib.parse.quote(cb, safe='')}" if hist_url.startswith(("http://", "https://")) else hist_url
        req = urllib.request.Request(
            hist_fetch_url,
            headers={
                "User-Agent": "headless-phone-apt-sync/1",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            },
        )
        hist_raw: bytes | None = None
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) != 200:
                    raise RuntimeError(f"unexpected HTTP {resp.status} fetching {hist_url}")
                hist_raw = resp.read(_MAX_INDEX_BLOB_BYTES + 1)
                if len(hist_raw) > _MAX_INDEX_BLOB_BYTES:
                    raise RuntimeError("by-hash-generations.json exceeds size limit")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise RuntimeError(f"HTTP {exc.code} fetching {hist_url}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"network error fetching {hist_url}: {exc.reason}") from exc

        if hist_raw is not None:
            hist_doc = json.loads(hist_raw.decode("utf-8"))
            raw_gens = hist_doc.get("generations", [])
            if not isinstance(raw_gens, list):
                raise RuntimeError("malformed by-hash-generations.json: generations must be a list")
            seen_gen_keys = {_generation_key(live_gen)}
            for gen in raw_gens:
                if len(generations) >= max_fetch_gens:
                    break
                if not isinstance(gen, list) or not gen:
                    continue
                cleaned_gen: list[dict[str, Any]] = []
                for item in gen:
                    if not isinstance(item, dict):
                        raise RuntimeError("malformed by-hash-generations.json entry")
                    s256 = str(item.get("sha256", "")).lower()
                    s512 = str(item.get("sha512", "")).lower()
                    sz = item.get("size")
                    nm = str(item.get("name", ""))
                    if not (_SHA256_HEX_RE.match(s256) and _SHA512_HEX_RE.match(s512) and isinstance(sz, int) and 0 <= sz <= _MAX_INDEX_BLOB_BYTES):
                        raise RuntimeError(f"invalid by-hash history item: {item!r}")
                    p256 = dest_sha256 / s256
                    p512 = dest_sha512 / s512
                    if not p256.is_file() or not p512.is_file():
                        blob = _http_get_bytes(
                            f"{base_url}/dists/{suite}/{bin_rel}/by-hash/SHA256/{s256}",
                            max_bytes=_MAX_INDEX_BLOB_BYTES,
                            timeout=timeout,
                            cache_bust=cb,
                        )
                        h = compute_hashes(blob)
                        if len(blob) != sz or h["sha256"] != s256 or h["sha512"] != s512:
                            raise RuntimeError(f"prior by-hash blob hash mismatch for {s256}")
                        p256.write_bytes(blob)
                        p512.write_bytes(blob)
                    cleaned_gen.append({"name": nm, "sha256": s256, "sha512": s512, "size": sz})
                gkey = _generation_key(cleaned_gen)
                if gkey not in seen_gen_keys:
                    seen_gen_keys.add(gkey)
                    generations.append(cleaned_gen)

    (dest_bin / "by-hash-generations.json").write_text(
        json.dumps({"schema_version": 1, "generations": generations}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    return {
        "repo_url": base_url,
        "suite": suite,
        "component": component,
        "arch": arch,
        "key_fingerprint": expected_fpr,
        "packages_file": str(dest_bin / "Packages"),
        "recipe_manifest_file": str(dest_bin / "recipe-manifest.json") if recipe_manifest_bytes is not None else None,
        "debs": fetched_debs,
        "retained_by_hash_generations": len(generations),
    }


def _load_prior_recipe_manifest(
    carry_forward_dir: pathlib.Path,
    *,
    suite: str,
    bin_rel: str,
) -> dict[tuple[str, str, str, str], str]:
    """Load previously signed {(pkg, ver, arch, deb_sha256): recipe_sha256} entries if present."""
    src_path = carry_forward_dir / "dists" / suite / bin_rel / "recipe-manifest.json"
    if not src_path.is_file():
        return {}
    by_coord = _parse_recipe_manifest_bytes(src_path.read_bytes(), source_label=str(src_path))
    return {(pkg, ver, arch, deb_sha): r_sha for (pkg, ver, arch), (deb_sha, r_sha) in by_coord.items()}


def _generation_key(gen: list[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((str(item.get("name", "")), str(item.get("sha256", ""))) for item in gen))


def _load_prior_by_hash_generations(
    carry_forward_dir: pathlib.Path,
    *,
    suite: str,
    bin_rel: str,
    max_prior: int,
) -> tuple[list[list[dict[str, Any]]], dict[str, bytes]]:
    """Load and cryptographically self-verify up to max_prior previous by-hash generations."""
    if max_prior <= 0:
        return [], {}
    src_bin = carry_forward_dir / "dists" / suite / bin_rel
    src_sha256 = src_bin / "by-hash" / "SHA256"
    src_sha512 = src_bin / "by-hash" / "SHA512"
    if not src_sha256.is_dir():
        return [], {}

    blobs_by_sha256: dict[str, bytes] = {}
    generations: list[list[dict[str, Any]]] = []

    manifest_path = src_bin / "by-hash-generations.json"
    if manifest_path.is_file():
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw_gens = doc.get("generations", [])
        if not isinstance(raw_gens, list):
            raise ValueError(f"malformed {manifest_path}: generations must be a list")
        for gen in raw_gens[:max_prior]:
            if not isinstance(gen, list) or not gen:
                continue
            verified_gen: list[dict[str, Any]] = []
            for item in gen:
                s256 = str(item.get("sha256", "")).lower()
                s512 = str(item.get("sha512", "")).lower()
                nm = str(item.get("name", ""))
                if not (_SHA256_HEX_RE.match(s256) and _SHA512_HEX_RE.match(s512)):
                    raise ValueError(f"invalid hash in {manifest_path}: {item!r}")
                p256 = src_sha256 / s256
                if not p256.is_file():
                    raise FileNotFoundError(f"missing carried-forward by-hash blob {p256}")
                blob = p256.read_bytes()
                h = compute_hashes(blob)
                if h["sha256"] != s256 or h["sha512"] != s512:
                    raise RuntimeError(f"carried-forward by-hash blob corrupted: {p256}")
                p512 = src_sha512 / s512
                if p512.is_file() and p512.read_bytes() != blob:
                    raise RuntimeError(f"carried-forward by-hash SHA512 mismatch: {p512}")
                blobs_by_sha256[s256] = blob
                verified_gen.append({"name": nm, "sha256": s256, "sha512": s512, "size": len(blob)})
            if verified_gen:
                generations.append(verified_gen)
    else:
        # Fallback: capture the single prior generation directly from by-hash/SHA256
        fallback_gen: list[dict[str, Any]] = []
        for p256 in sorted(src_sha256.iterdir()):
            if not p256.is_file() or not _SHA256_HEX_RE.match(p256.name):
                continue
            blob = p256.read_bytes()
            h = compute_hashes(blob)
            if h["sha256"] != p256.name:
                raise RuntimeError(f"carried-forward by-hash blob corrupted: {p256}")
            blobs_by_sha256[h["sha256"]] = blob
            fallback_gen.append({"name": "", "sha256": h["sha256"], "sha512": h["sha512"], "size": len(blob)})
        if fallback_gen:
            generations.append(fallback_gen)

    return generations, blobs_by_sha256


def _discover_carry_forward_debs(carry_forward_dir: pathlib.Path) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    for sub in ("debs", "pool"):
        d = carry_forward_dir / sub
        if d.is_dir():
            found.extend(sorted(d.rglob("*.deb")))
    return found


def build_repo(
    *,
    deb_paths: list[pathlib.Path],
    output_dir: pathlib.Path,
    suite: str = "trixie",
    component: str = "main",
    origin: str = "headless-phone",
    label: str = "headless-phone",
    repo_url: str = "https://repo.headless-phone.funnyhat.club/apt",
    public_key: pathlib.Path | None = None,
    gpg_key_id: str | None = None,
    gpg_homedir: pathlib.Path | None = None,
    gpg_passphrase_file: pathlib.Path | None = None,
    existing_packages_files: list[pathlib.Path] | None = None,
    carry_forward_dir: pathlib.Path | None = None,
    recipe_digests: dict[str, str] | None = None,
    retain_by_hash_generations: int = 2,
    max_kernel_versions: int = 0,
    sign: bool = True,
    date_str: str | None = None,
    valid_until_str: str | None = None,
    valid_days: int = 90,
) -> dict[str, Any]:
    if not deb_paths:
        raise ValueError("at least one .deb file is required")
    if sign and public_key is None:
        raise ValueError("--public-key is required when signing the APT repository")

    # Load previously published package checksums to enforce pool URL immutability (strict fail-closed).
    existing_checksums: dict[tuple[str, str, str], str] = {}
    for ep in existing_packages_files or []:
        if not ep.is_file():
            raise FileNotFoundError(f"existing Packages file not found: {ep}")
        existing_checksums.update(parse_packages_index(ep.read_text(encoding="utf-8")))

    output_dir.mkdir(parents=True, exist_ok=True)

    # Validate & re-export public-only key BEFORE staging or signing.
    pub_fpr: str | None = None
    pub_bytes: bytes | None = None
    if public_key is not None:
        pub_fpr, pub_bytes = validate_and_export_public_key(public_key, expected_fpr=gpg_key_id)

    def _parse_deb_record(deb: pathlib.Path) -> tuple[tuple[str, str, str], dict[str, Any], bytes]:
        if not deb.is_file():
            raise FileNotFoundError(f"package not found: {deb}")
        control_text = read_deb_control(deb)
        fields = parse_control_fields(control_text)
        pkg = fields.get("Package", "").strip()
        ver = fields.get("Version", "").strip()
        arch = fields.get("Architecture", "").strip()
        src_raw = fields.get("Source", pkg).strip()
        src_pkg = src_raw.split()[0] if src_raw else pkg
        for field_name, val in (("Package", pkg), ("Version", ver), ("Architecture", arch), ("Source", src_pkg)):
            if not val or not _SAFE_TOKEN_RE.match(val):
                raise ValueError(f"invalid {field_name} metadata {val!r} in {deb}")
        deb_bytes = deb.read_bytes()
        deb_sha256 = hashlib.sha256(deb_bytes).hexdigest()
        rel_filename = f"pool/{component}/{pool_prefix(src_pkg)}/{src_pkg}/{pkg}_{ver}_{arch}.deb"
        rec = {
            "package": pkg,
            "version": ver,
            "arch": arch,
            "source": src_pkg,
            "modules_sha256": fields.get("X-Headless-Modules-Sha256", "").strip().lower(),
            "rel_filename": rel_filename,
            "size": len(deb_bytes),
            "sha256": deb_sha256,
            "stanza": build_package_stanza(control_text, rel_filename, deb_bytes),
        }
        return (pkg, ver, arch), rec, deb_bytes

    # Parse primary input .deb packages and enforce strict uniqueness + pool URL immutability.
    by_coord: dict[tuple[str, str, str], tuple[dict[str, Any], bytes]] = {}
    input_coords: set[tuple[str, str, str]] = set()
    for deb in sorted(deb_paths):
        coord, rec, deb_bytes = _parse_deb_record(deb)
        if coord in by_coord:
            raise ValueError(f"duplicate package coordinates in repository input: {coord}")
        if coord in existing_checksums and existing_checksums[coord] != rec["sha256"]:
            raise RuntimeError(
                f"refusing to overwrite existing published package {coord[0]}={coord[1]} ({coord[2]}) with different bytes: "
                f"published SHA-256={existing_checksums[coord]}, built SHA-256={rec['sha256']}. "
                f"Bump the package Debian version (e.g. +headless2) before publishing."
            )
        by_coord[coord] = (rec, deb_bytes)
        input_coords.add(coord)

    # Carry forward previously published pool .deb files so clients with cached
    # Packages never get 404s after a version bump.
    if carry_forward_dir is not None:
        for cf_deb in _discover_carry_forward_debs(carry_forward_dir):
            coord, rec, deb_bytes = _parse_deb_record(cf_deb)
            if coord in existing_checksums and existing_checksums[coord] != rec["sha256"]:
                raise RuntimeError(
                    f"carried-forward package {coord[0]}={coord[1]} ({coord[2]}) SHA-256 mismatch against existing Packages"
                )
            if coord in by_coord:
                existing_rec, _ = by_coord[coord]
                if existing_rec["sha256"] != rec["sha256"]:
                    raise RuntimeError(
                        f"refusing to overwrite carried-forward published package {coord[0]}={coord[1]} ({coord[2]}) with different bytes: "
                        f"published SHA-256={rec['sha256']}, built SHA-256={existing_rec['sha256']}. "
                        f"Bump the package Debian version (e.g. +headless2) before publishing."
                    )
                continue
            by_coord[coord] = (rec, deb_bytes)

    # Enforce module-tree identity across same-release versioned kernel packages:
    # changing kernel modules without bumping kernel_release would break rollback compatibility.
    kernel_mod_hashes: dict[tuple[str, str], tuple[str, str]] = {}
    for (pkg, ver, arch), (rec, _data) in sorted(by_coord.items()):
        msha = rec.get("modules_sha256") or ""
        if not msha or not pkg.startswith("headless-phone-kernel-"):
            continue
        kkey = (pkg, arch)
        prev = kernel_mod_hashes.get(kkey)
        if prev is not None and prev[0] != msha:
            raise RuntimeError(
                f"refusing to publish same-release kernel package {pkg} ({arch}) with modified module tree "
                f"({prev[1]}={prev[0][:16]}... vs {ver}={msha[:16]}...); changed kernel modules require a distinct kernel_release"
            )
        kernel_mod_hashes[kkey] = (msha, ver)

    pruned_kernels = _prune_old_kernel_versions(
        by_coord,
        input_coords=input_coords,
        max_kernel_versions=max_kernel_versions,
    )

    # Stage all pool .deb files onto disk.
    parsed_pkgs: list[dict[str, Any]] = []
    for coord in sorted(by_coord):
        rec, deb_bytes = by_coord[coord]
        dest_deb = output_dir / rec["rel_filename"]
        dest_deb.parent.mkdir(parents=True, exist_ok=True)
        dest_deb.write_bytes(deb_bytes)
        parsed_pkgs.append(rec)

    archs = sorted({p["arch"] for p in parsed_pkgs if p["arch"] != "all"})
    if not archs:
        archs = ["arm64"]

    dist_dir = output_dir / "dists" / suite
    index_files: dict[str, bytes] = {}

    for arch in archs:
        arch_pkgs = [p for p in parsed_pkgs if p["arch"] in (arch, "all")]
        packages_text = "\n".join(p["stanza"] for p in arch_pkgs)
        packages_bytes = packages_text.encode("utf-8")
        packages_gz = compress_gzip_deterministic(packages_bytes)
        packages_xz = lzma.compress(packages_bytes, format=lzma.FORMAT_XZ)
        comp_release = (
            f"Archive: {suite}\n"
            f"Component: {component}\n"
            f"Origin: {origin}\n"
            f"Label: {label}\n"
            f"Architecture: {arch}\n"
        ).encode("utf-8")

        bin_rel = f"{component}/binary-{arch}"
        bin_dir = dist_dir / bin_rel
        by_hash_sha256 = bin_dir / "by-hash" / "SHA256"
        by_hash_sha512 = bin_dir / "by-hash" / "SHA512"
        by_hash_sha256.mkdir(parents=True, exist_ok=True)
        by_hash_sha512.mkdir(parents=True, exist_ok=True)

        # Preserve immutable previously signed (package, version, arch, sha256) -> recipe_sha256
        # mappings across renewals and subsequent publishes; only attach caller-supplied
        # recipe_digests to newly published (or not-yet-attested) input coordinates.
        prior_recipes: dict[tuple[str, str, str, str], str] = {}
        if carry_forward_dir is not None:
            prior_recipes = _load_prior_recipe_manifest(
                carry_forward_dir,
                suite=suite,
                bin_rel=bin_rel,
            )
        recipe_entries: list[dict[str, Any]] = []
        for p in arch_pkgs:
            r_entry: dict[str, Any] = {
                "package": p["package"],
                "version": p["version"],
                "arch": p["arch"],
                "filename": p["rel_filename"],
                "sha256": p["sha256"],
                "size": p["size"],
            }
            prior_rsha = prior_recipes.get((p["package"], p["version"], p["arch"], p["sha256"]))
            if prior_rsha is not None:
                r_entry["recipe_sha256"] = prior_rsha
            elif (
                recipe_digests
                and (p["package"], p["version"], p["arch"]) in input_coords
                and p["package"] in recipe_digests
            ):
                r_entry["recipe_sha256"] = recipe_digests[p["package"]]
            recipe_entries.append(r_entry)

        recipe_manifest_bytes = (
            json.dumps(
                {
                    "schema_version": 1,
                    "suite": suite,
                    "component": component,
                    "arch": arch,
                    "packages": recipe_entries,
                },
                indent=2,
            )
            + "\n"
        ).encode("utf-8")

        current_gen: list[dict[str, Any]] = []
        for fname, content in (
            ("Packages", packages_bytes),
            ("Packages.gz", packages_gz),
            ("Packages.xz", packages_xz),
            ("Release", comp_release),
            ("recipe-manifest.json", recipe_manifest_bytes),
        ):
            (bin_dir / fname).write_bytes(content)
            h = compute_hashes(content)
            (by_hash_sha256 / h["sha256"]).write_bytes(content)
            (by_hash_sha512 / h["sha512"]).write_bytes(content)
            index_files[f"{bin_rel}/{fname}"] = content
            current_gen.append({"name": fname, "sha256": h["sha256"], "sha512": h["sha512"], "size": len(content)})

        # Carry forward up to retain_by_hash_generations previous index generations
        # so clients holding a previous InRelease never get 404s during apt update.
        generations: list[list[dict[str, Any]]] = [current_gen]
        seen_keys = {_generation_key(current_gen)}
        if carry_forward_dir is not None and retain_by_hash_generations > 0:
            prior_gens, prior_blobs = _load_prior_by_hash_generations(
                carry_forward_dir,
                suite=suite,
                bin_rel=bin_rel,
                max_prior=retain_by_hash_generations + 1,
            )
            for pgen in prior_gens:
                if len(generations) >= 1 + retain_by_hash_generations:
                    break
                gkey = _generation_key(pgen)
                if gkey in seen_keys:
                    continue
                seen_keys.add(gkey)
                generations.append(pgen)
                for item in pgen:
                    blob = prior_blobs[item["sha256"]]
                    (by_hash_sha256 / item["sha256"]).write_bytes(blob)
                    (by_hash_sha512 / item["sha512"]).write_bytes(blob)

        (bin_dir / "by-hash-generations.json").write_text(
            json.dumps({"schema_version": 1, "generations": generations}, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    release_text = build_release_file(
        origin=origin,
        label=label,
        suite=suite,
        codename=suite,
        architectures=archs,
        components=[component],
        description=f"{origin} Debian {suite} APT repository",
        index_files=index_files,
        date_str=date_str,
        valid_until_str=valid_until_str,
        valid_days=valid_days,
    )
    release_path = dist_dir / "Release"
    release_path.write_text(release_text, encoding="utf-8", newline="\n")

    copied_key_name: str | None = None
    if pub_bytes is not None:
        copied_key_name = "headless-phone.asc"
        (output_dir / copied_key_name).write_bytes(pub_bytes)

    if sign:
        assert pub_bytes is not None and pub_fpr is not None
        release_gpg, inrelease = sign_release(
            release_path,
            gpg_key_id=gpg_key_id or pub_fpr,
            gpg_homedir=gpg_homedir,
            gpg_passphrase_file=gpg_passphrase_file,
        )
        verify_signatures(release_path, release_gpg, inrelease, pub_bytes, expected_fpr=pub_fpr)

    html_doc = render_index_html(
        repo_url=repo_url,
        suite=suite,
        component=component,
        origin=origin,
        packages=parsed_pkgs,
        key_filename=copied_key_name,
    )
    (output_dir / "index.html").write_text(html_doc, encoding="utf-8", newline="\n")

    return {
        "output_dir": str(output_dir),
        "suite": suite,
        "component": component,
        "architectures": archs,
        "package_count": len(parsed_pkgs),
        "signed": sign,
        "key_fingerprint": pub_fpr,
        "pruned_kernels": [list(c) for c in pruned_kernels],
        "packages": [
            {k: p[k] for k in ("package", "version", "arch", "rel_filename", "size", "sha256")}
            for p in parsed_pkgs
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build, fetch-verify, and GPG-sign the headless-phone static APT repository.")
    parser.add_argument("--fetch-live-url", default=None, help="Fail-closed authenticated fetch of a live published APT repo URL into --output-dir")
    parser.add_argument("--arch", default="arm64", help="Architecture for --fetch-live-url (default: arm64)")
    parser.add_argument("--require-unexpired", action="store_true", help="With --fetch-live-url, require live Release Valid-Until to be in the future")
    parser.add_argument(
        "--recover-from-by-hash",
        action="store_true",
        help="With --fetch-live-url, recover mutable Phase-2 index skew from signed InRelease by-hash blobs (for publisher jobs)",
    )
    parser.add_argument(
        "--package",
        action="append",
        default=[],
        help="With --fetch-live-url, selectively fetch only the named package (pkg or pkg=version; repeatable) and skip prior by-hash history",
    )
    parser.add_argument(
        "--require-recipe-digest",
        action="append",
        default=[],
        help="With --fetch-live-url, only download a package if InRelease-signed recipe-manifest.json matches pkg=sha256 (repeatable)",
    )
    parser.add_argument(
        "--recipe-digest",
        action="append",
        default=[],
        help="Record canonical pkg=sha256 recipe digest for input packages in InRelease-signed recipe-manifest.json (repeatable)",
    )
    parser.add_argument("--deb", action="append", default=[], help="Path to a .deb package (repeatable)")
    parser.add_argument("--deb-dir", type=pathlib.Path, default=None, help="Directory to scan recursively for *.deb")
    parser.add_argument("--output-dir", type=pathlib.Path, required=True, help="Output directory (built APT repo, or snapshot dir for --fetch-live-url)")
    parser.add_argument("--suite", default="trixie", help="Debian suite/codename (default: trixie)")
    parser.add_argument("--component", default="main", help="APT component (default: main)")
    parser.add_argument("--origin", default="headless-phone", help="APT Release Origin (default: headless-phone)")
    parser.add_argument("--label", default="headless-phone", help="APT Release Label (default: headless-phone)")
    parser.add_argument(
        "--repo-url",
        default="https://repo.headless-phone.funnyhat.club/apt",
        help="Public repository base URL rendered in index.html",
    )
    parser.add_argument("--public-key", type=pathlib.Path, default=None, help="Public-only GPG key (.asc) to validate, publish, and verify against")
    parser.add_argument("--gpg-key-id", default=None, help="Expected GPG key ID / fingerprint to sign with")
    parser.add_argument("--gpg-homedir", type=pathlib.Path, default=None, help="Optional GNUPGHOME directory")
    parser.add_argument("--gpg-passphrase-file", type=pathlib.Path, default=None, help="Optional passphrase file for GPG signing")
    parser.add_argument("--existing-packages", action="append", default=[], help="Existing published Packages file to enforce version/hash immutability")
    parser.add_argument("--carry-forward-dir", type=pathlib.Path, default=None, help="Verified previous repo snapshot to carry forward pool .debs and prior by-hash generations")
    parser.add_argument("--retain-by-hash-generations", type=int, default=2, help="Number of prior by-hash index generations to retain (default: 2)")
    parser.add_argument("--max-kernel-versions", type=int, default=0, help="Keep at most N newest versions per headless-phone-kernel-* family (0 = unlimited)")
    parser.add_argument("--valid-days", type=int, default=90, help="Valid-Until lifetime in days (default: 90; 0 disables)")
    parser.add_argument("--unsigned", action="store_true", help="Skip GPG signing (for dry-run/local tests)")
    args = parser.parse_args(argv)

    if args.fetch_live_url:
        if args.public_key is None:
            parser.error("--public-key is required with --fetch-live-url")
        only_pkgs = {p.strip() for p in args.package if p.strip()} or None
        req_recipes = _parse_recipe_digest_args(args.require_recipe_digest) if args.require_recipe_digest else None
        res = fetch_verified_live_repo(
            repo_url=args.fetch_live_url,
            public_key=args.public_key,
            dest_dir=args.output_dir,
            suite=args.suite,
            component=args.component,
            arch=args.arch,
            retain_by_hash_generations=args.retain_by_hash_generations,
            require_unexpired=args.require_unexpired,
            allow_by_hash_recovery=args.recover_from_by_hash,
            only_packages=only_pkgs,
            require_recipe_digests=req_recipes,
        )
        print(
            f"[apt-fetch-live] verified {res['repo_url']} "
            f"(suite={res['suite']}, arch={res['arch']}, debs={len(res['debs'])}, "
            f"by_hash_gens={res['retained_by_hash_generations']}, key={res['key_fingerprint']})"
        )
        return 0

    debs = [pathlib.Path(p) for p in args.deb]
    if args.deb_dir is not None:
        debs.extend(sorted(args.deb_dir.rglob("*.deb")))
    if not debs:
        parser.error("provide at least one --deb or --deb-dir containing .deb files")

    recipe_digests = _parse_recipe_digest_args(args.recipe_digest) if args.recipe_digest else None
    res = build_repo(
        deb_paths=debs,
        output_dir=args.output_dir,
        suite=args.suite,
        component=args.component,
        origin=args.origin,
        label=args.label,
        repo_url=args.repo_url,
        public_key=args.public_key,
        gpg_key_id=args.gpg_key_id,
        gpg_homedir=args.gpg_homedir,
        gpg_passphrase_file=args.gpg_passphrase_file,
        existing_packages_files=[pathlib.Path(p) for p in args.existing_packages],
        carry_forward_dir=args.carry_forward_dir,
        recipe_digests=recipe_digests,
        retain_by_hash_generations=args.retain_by_hash_generations,
        max_kernel_versions=args.max_kernel_versions,
        sign=not args.unsigned,
        valid_days=args.valid_days,
    )
    print(
        f"[apt-build-repo] built {res['output_dir']} "
        f"(suite={res['suite']}, archs={','.join(res['architectures'])}, "
        f"packages={res['package_count']}, signed={res['signed']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
