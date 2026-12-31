#!/usr/bin/env python3
"""Build, carry forward, fetch-verify, and GPG-sign a static Arch Linux Pacman repository.

Produces a standard static Pacman repository layout suitable for Cloudflare R2
(https://repo.headless-phone.funnyhat.club/pacman/) without symlinks or host
`repo-add` dependencies:

    <output_dir>/
      headless-phone.asc
      index.html
      <arch>/
        <repo>.db                  (regular copy of <repo>.db.tar.gz)
        <repo>.db.sig              (binary detached GPG signature)
        <repo>.db.tar.gz
        <repo>.db.tar.gz.sig
        <repo>.files               (regular copy of <repo>.files.tar.gz)
        <repo>.files.sig           (binary detached GPG signature)
        <repo>.files.tar.gz
        <repo>.files.tar.gz.sig
        repo-manifest.json         (active + archived inventory & recipe digests)
        repo-manifest.json.sig     (binary detached GPG signature)
        <pkgname>-<pkgver>-<arch>.pkg.tar.zst
        <pkgname>-<pkgver>-<arch>.pkg.tar.zst.sig

Zero third-party Python dependencies (Python 3.11+ stdlib + gpg + zstd).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import base64
import functools
import gzip
import hashlib
import html
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import importlib.util
import tarfile
import tempfile
import uuid
from typing import Any


def _load_repo_common():
    mod = sys.modules.get("_headless_repo_common")
    if mod is not None:
        return mod
    path = pathlib.Path(__file__).resolve().parents[1] / "apt" / "repo_common.py"
    spec = importlib.util.spec_from_file_location("_headless_repo_common", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_headless_repo_common"] = mod
    spec.loader.exec_module(mod)
    return mod


repo_common = _load_repo_common()

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9@._+:-]+$")
_SAFE_ARCH_RE = repo_common.SAFE_ARCH_RE
_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9@._+:-]+\.pkg\.tar(?:\.(?:zst|gz|xz))?$")
_SHA256_HEX_RE = repo_common.SHA256_HEX_RE
_MD5_HEX_RE = re.compile(r"^[0-9a-f]{32}$")

_MAX_META_BYTES = 16 * 1024 * 1024
_MAX_PKG_BYTES = 128 * 1024 * 1024
# Mainline kernel module packages unpack to ~285+ MiB of .ko files + tar headers.
_MAX_UNCOMPRESSED_PKG_BYTES = 512 * 1024 * 1024

_PKG_META_FILES = frozenset({".PKGINFO", ".BUILDINFO", ".MTREE", ".INSTALL", ".CHANGELOG"})
_PKGINFO_MULTI_KEYS = frozenset(
    {
        "group",
        "license",
        "replaces",
        "conflict",
        "provides",
        "depend",
        "optdepend",
        "makedepend",
        "checkdepend",
    }
)

compress_gzip_deterministic = repo_common.compress_gzip_deterministic


def compute_hashes(data: bytes) -> dict[str, str]:
    return {
        "md5": hashlib.md5(data).hexdigest(),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def compute_recipe_digest(paths: list[pathlib.Path]) -> str:
    """Compute a deterministic LF-normalized SHA-256 digest over package recipe files."""
    if not paths:
        raise ValueError("at least one recipe file is required")
    by_name: dict[str, bytes] = {}
    for p in paths:
        if not p.is_file():
            raise FileNotFoundError(f"recipe file not found: {p}")
        if p.name in by_name:
            raise ValueError(f"duplicate recipe filename: {p.name}")
        raw = p.read_bytes().replace(b"\r\n", b"\n")
        by_name[p.name] = raw

    h = hashlib.sha256()
    for name in sorted(by_name):
        h.update(name.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(by_name[name]).hexdigest().encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def _rpmvercmp(a: str, b: str) -> int:
    """Compare two Arch/RPM version segments (matching libalpm's rpmvercmp)."""
    if a == b:
        return 0
    la = len(a)
    lb = len(b)
    p1 = 0
    p2 = 0
    while p1 < la and p2 < lb:
        s1 = p1
        s2 = p2
        while p1 < la and not a[p1].isalnum():
            p1 += 1
        while p2 < lb and not b[p2].isalnum():
            p2 += 1
        if p1 == la or p2 == lb:
            break
        if (p1 - s1) != (p2 - s2):
            return -1 if (p1 - s1) < (p2 - s2) else 1

        isnum = a[p1].isdigit()
        seg1_start = p1
        seg2_start = p2
        if isnum:
            while p1 < la and a[p1].isdigit():
                p1 += 1
            while p2 < lb and b[p2].isdigit():
                p2 += 1
        else:
            while p1 < la and a[p1].isalpha():
                p1 += 1
            while p2 < lb and b[p2].isalpha():
                p2 += 1

        seg1 = a[seg1_start:p1]
        seg2 = b[seg2_start:p2]

        # A numeric segment is always newer than an alpha segment (when seg2 had no digits).
        if not seg2:
            return 1 if isnum else -1

        if isnum:
            t1 = seg1.lstrip("0")
            t2 = seg2.lstrip("0")
            if len(t1) != len(t2):
                return 1 if len(t1) > len(t2) else -1
            if t1 != t2:
                return 1 if t1 > t2 else -1
        else:
            if seg1 != seg2:
                return 1 if seg1 > seg2 else -1

    if p1 == la and p2 == lb:
        return 0
    if (p1 == la and not b[p2].isalpha()) or (p2 == lb and a[p1].isalpha()):
        return -1
    return 1


def _split_evr(ver: str) -> tuple[str, str, str | None]:
    epoch = "0"
    rest = ver
    if ":" in rest:
        ep, after = rest.split(":", 1)
        if ep.isdigit():
            epoch = ep
            rest = after
    if "-" in rest:
        pkgver, pkgrel = rest.rsplit("-", 1)
    else:
        pkgver, pkgrel = rest, None
    return epoch, pkgver, pkgrel


def alpm_vercmp(a: str, b: str) -> int:
    """Compare two Arch package version strings ([epoch:]pkgver[-pkgrel]).

    Returns -1 if a < b, 0 if a == b, 1 if a > b.
    """
    if a == b:
        return 0
    ea, va, ra = _split_evr(a)
    eb, vb, rb = _split_evr(b)

    rc = _rpmvercmp(ea, eb)
    if rc != 0:
        return rc
    rc = _rpmvercmp(va, vb)
    if rc != 0:
        return rc
    if ra is None or rb is None:
        return 0
    return _rpmvercmp(ra, rb)


def parse_pkginfo(text: str) -> dict[str, Any]:
    """Parse an Arch .PKGINFO file into a structured metadata dictionary."""
    single: dict[str, str] = {}
    multi: dict[str, list[str]] = {k: [] for k in _PKGINFO_MULTI_KEYS}

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if key in _PKGINFO_MULTI_KEYS:
            multi[key].append(val)
        else:
            single[key] = val

    pkgname = single.get("pkgname", "")
    pkgver = single.get("pkgver", "")
    arch = single.get("arch", "")
    if not (pkgname and pkgver and arch):
        raise ValueError(".PKGINFO missing required pkgname, pkgver, or arch")
    for field_name, val in (("pkgname", pkgname), ("pkgver", pkgver)):
        if not _SAFE_TOKEN_RE.match(val):
            raise ValueError(f"unsafe {field_name} value in .PKGINFO: {val!r}")
    if not _SAFE_ARCH_RE.match(arch):
        raise ValueError(f"unsafe arch value in .PKGINFO: {arch!r}")

    pkgbase = single.get("pkgbase", "") or pkgname
    if not _SAFE_TOKEN_RE.match(pkgbase):
        raise ValueError(f"unsafe pkgbase value in .PKGINFO: {pkgbase!r}")

    size_raw = single.get("size", "0")
    if not size_raw.isdigit():
        raise ValueError(f"invalid size in .PKGINFO: {size_raw!r}")
    builddate_raw = single.get("builddate", "0")
    if not builddate_raw.isdigit():
        raise ValueError(f"invalid builddate in .PKGINFO: {builddate_raw!r}")

    return {
        "pkgname": pkgname,
        "pkgbase": pkgbase,
        "pkgver": pkgver,
        "pkgdesc": single.get("pkgdesc", ""),
        "url": single.get("url", ""),
        "builddate": builddate_raw,
        "packager": single.get("packager", "Unknown Packager"),
        "isize": int(size_raw),
        "arch": arch,
        "groups": multi["group"],
        "license": multi["license"],
        "replaces": multi["replaces"],
        "conflicts": multi["conflict"],
        "provides": multi["provides"],
        "depends": multi["depend"],
        "optdepends": multi["optdepend"],
        "makedepends": multi["makedepend"],
        "checkdepends": multi["checkdepend"],
    }


def _open_pkg_tar_bytes(pkg_path: pathlib.Path, pkg_bytes: bytes) -> bytes:
    """Decompress a .pkg.tar[.zst|.gz|.xz] archive into raw tar bytes (bounded)."""
    name = pkg_path.name
    if name.endswith(".pkg.tar.zst"):
        zstd = shutil.which("zstd")
        if not zstd:
            raise RuntimeError("zstd binary is required to inspect .pkg.tar.zst packages")
        proc = subprocess.Popen(
            [zstd, "-dc", "--"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            out_buf = bytearray()
            stderr_chunks: list[bytes] = []

            import threading

            def _writer() -> None:
                try:
                    proc.stdin.write(pkg_bytes)
                except BrokenPipeError:
                    pass
                finally:
                    proc.stdin.close()

            def _err_reader() -> None:
                stderr_chunks.append(proc.stderr.read())
                proc.stderr.close()

            tw = threading.Thread(target=_writer, daemon=True)
            te = threading.Thread(target=_err_reader, daemon=True)
            tw.start()
            te.start()
            while True:
                chunk = proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                out_buf.extend(chunk)
                if len(out_buf) > _MAX_UNCOMPRESSED_PKG_BYTES:
                    proc.kill()
                    proc.wait()
                    raise RuntimeError(
                        f"decompressed package {pkg_path.name} exceeded {_MAX_UNCOMPRESSED_PKG_BYTES} byte safety limit"
                    )
            proc.stdout.close()
            tw.join(timeout=10)
            te.join(timeout=10)
            rc = proc.wait()
            if rc != 0:
                err_txt = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"zstd decompression failed for {pkg_path.name} (rc={rc}): {err_txt}")
            return bytes(out_buf)
        except Exception:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            raise
    if name.endswith(".pkg.tar.gz"):
        with gzip.GzipFile(fileobj=io.BytesIO(pkg_bytes), mode="rb") as gz:
            data = gz.read(_MAX_UNCOMPRESSED_PKG_BYTES + 1)
            if len(data) > _MAX_UNCOMPRESSED_PKG_BYTES:
                raise RuntimeError(f"decompressed package {pkg_path.name} exceeded safety limit")
            return data
    if name.endswith(".pkg.tar.xz"):
        import lzma

        with lzma.LZMAFile(io.BytesIO(pkg_bytes), mode="rb") as xz:
            data = xz.read(_MAX_UNCOMPRESSED_PKG_BYTES + 1)
            if len(data) > _MAX_UNCOMPRESSED_PKG_BYTES:
                raise RuntimeError(f"decompressed package {pkg_path.name} exceeded safety limit")
            return data
    if name.endswith(".pkg.tar"):
        return pkg_bytes
    raise ValueError(f"unsupported Arch package filename extension: {pkg_path.name}")


def read_arch_package(pkg_path: pathlib.Path) -> tuple[dict[str, Any], bytes]:
    """Read and validate an Arch .pkg.tar.* archive, returning (metadata_dict, raw_bytes)."""
    if not pkg_path.is_file():
        raise FileNotFoundError(f"package not found: {pkg_path}")
    if not _SAFE_FILENAME_RE.match(pkg_path.name):
        raise ValueError(f"unsafe or unsupported package filename: {pkg_path.name!r}")

    pkg_bytes = pkg_path.read_bytes()
    if not pkg_bytes:
        raise ValueError(f"empty package file: {pkg_path}")
    if len(pkg_bytes) > _MAX_PKG_BYTES:
        raise ValueError(f"package {pkg_path.name} exceeds {_MAX_PKG_BYTES} byte safety limit")

    tar_bytes = _open_pkg_tar_bytes(pkg_path, pkg_bytes)
    pkginfo_text: str | None = None
    files: list[str] = []
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    module_entries_by_kver: dict[str, dict[str, bytes]] = {}
    stamp_raw_by_kver: dict[str, str] = {}
    ko_stamp_raw_by_kver: dict[str, str] = {}

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            if "\x00" in member.name:
                raise ValueError(f"unsafe NUL byte in archive member path in {pkg_path.name}: {member.name!r}")
            raw_parts = member.name.split("/")
            if ".." in raw_parts:
                raise ValueError(f"unsafe path traversal member in {pkg_path.name}: {member.name!r}")
            parts = [seg for seg in raw_parts if seg and seg != "."]
            if not parts:
                continue
            norm_name = "/".join(parts)
            if norm_name == ".PKGINFO":
                if not member.isfile():
                    raise ValueError(f".PKGINFO inside {pkg_path.name} must be a regular file")
                if pkginfo_text is not None:
                    raise ValueError(f"duplicate .PKGINFO inside {pkg_path.name}")
                f = tf.extractfile(member)
                if f is not None:
                    pkginfo_text = f.read().decode("utf-8", errors="strict")
                continue
            if norm_name in _PKG_META_FILES and len(parts) == 1:
                continue
            if member.isdir():
                if norm_name in seen_files or norm_name in seen_dirs:
                    raise ValueError(
                        f"duplicate or colliding archive directory in {pkg_path.name}: {norm_name!r}"
                    )
                seen_dirs.add(norm_name)
                files.append(norm_name + "/")
                if parts[:3] == ["usr", "lib", "modules"] and len(parts) >= 4:
                    module_entries_by_kver.setdefault(parts[3], {})
                continue
            if norm_name in seen_files or norm_name in seen_dirs:
                raise ValueError(f"duplicate or colliding archive entry in {pkg_path.name}: {norm_name!r}")
            seen_files.add(norm_name)
            files.append(norm_name)
            if parts[:3] == ["usr", "lib", "modules"]:
                if len(parts) < 5:
                    raise ValueError(
                        f"unexpected top-level entry under usr/lib/modules/ in {pkg_path.name}: {norm_name!r}"
                    )
                kver = parts[3]
                rel = "/".join(parts[4:])
                kver_map = module_entries_by_kver.setdefault(kver, {})
                if member.issym():
                    kver_map[rel] = b"L\0" + rel.encode("utf-8") + b"\0" + member.linkname.encode("utf-8") + b"\0"
                elif member.isfile():
                    mf = tf.extractfile(member)
                    data = mf.read() if mf is not None else b""
                    kver_map[rel] = (
                        b"F\0"
                        + rel.encode("utf-8")
                        + b"\0"
                        + hashlib.sha256(data).hexdigest().encode("ascii")
                        + b"\0"
                    )
                else:
                    raise ValueError(
                        f"unsupported non-file/non-symlink module entry in {pkg_path.name}: {norm_name!r}"
                    )
            elif (
                len(parts) == 6
                and parts[:4] == ["usr", "lib", "headless-phone", "boot"]
                and parts[5] in ("modules.sha256", "modules-ko.sha256")
            ):
                stamp_name = parts[5]
                if not member.isfile():
                    raise ValueError(f"{stamp_name} inside {pkg_path.name} must be a regular file")
                if member.size > 128:
                    raise ValueError(
                        f"{stamp_name} inside {pkg_path.name} exceeds maximum size ({member.size} bytes)"
                    )
                kver = parts[4]
                target_map = stamp_raw_by_kver if stamp_name == "modules.sha256" else ko_stamp_raw_by_kver
                mf = tf.extractfile(member)
                raw_stamp_bytes = mf.read() if mf is not None else b""
                try:
                    target_map[kver] = raw_stamp_bytes.decode("utf-8", errors="strict")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"{stamp_name} inside {pkg_path.name} is not valid UTF-8") from exc

    if seen_files:
        all_parent_prefixes: set[str] = set()
        for p in seen_files | seen_dirs:
            cur = p
            while "/" in cur:
                cur = cur.rsplit("/", 1)[0]
                if cur in all_parent_prefixes:
                    break
                all_parent_prefixes.add(cur)
        colliding_parents = seen_files & all_parent_prefixes
        if colliding_parents:
            raise ValueError(
                f"archive path collides between non-directory and parent directory in {pkg_path.name}: "
                f"{sorted(colliding_parents)[0]!r}"
            )

    if pkginfo_text is None:
        raise ValueError(f".PKGINFO missing inside {pkg_path.name}")

    info = parse_pkginfo(pkginfo_text)
    expected_prefix = f"{info['pkgname']}-{info['pkgver']}-{info['arch']}.pkg.tar"
    allowed_names = {
        expected_prefix,
        f"{expected_prefix}.zst",
        f"{expected_prefix}.gz",
        f"{expected_prefix}.xz",
    }
    if pkg_path.name not in allowed_names:
        raise ValueError(
            f"package filename {pkg_path.name!r} does not match .PKGINFO metadata ({expected_prefix}[.zst|.gz|.xz])"
        )

    is_versioned_kernel, modules_sha256 = repo_common.verify_kernel_module_stamps(
        pkgname=info["pkgname"],
        pkg_arch=info["arch"],
        pkg_label=pkg_path.name,
        files=files,
        module_entries_by_kver=module_entries_by_kver,
        stamp_raw_by_kver=stamp_raw_by_kver,
        ko_stamp_raw_by_kver=ko_stamp_raw_by_kver,
        arch_independent_label="any",
    )

    hashes = compute_hashes(pkg_bytes)
    info["filename"] = pkg_path.name
    info["csize"] = len(pkg_bytes)
    info["md5sum"] = hashes["md5"]
    info["sha256sum"] = hashes["sha256"]
    info["files"] = sorted(set(files))
    if is_versioned_kernel:
        info["is_versioned_kernel"] = True
        info["modules_sha256"] = modules_sha256
    return info, pkg_bytes


def build_desc_text(info: dict[str, Any], *, pgpsig_b64: str | None = None) -> str:
    """Format a canonical Pacman database `desc` file (matching repo-add)."""
    blocks: list[tuple[str, list[str]]] = [
        ("FILENAME", [info["filename"]]),
        ("NAME", [info["pkgname"]]),
        ("BASE", [info["pkgbase"]]),
        ("VERSION", [info["pkgver"]]),
    ]
    if info.get("pkgdesc"):
        blocks.append(("DESC", [info["pkgdesc"]]))
    if info.get("groups"):
        blocks.append(("GROUPS", list(info["groups"])))
    blocks.extend(
        [
            ("CSIZE", [str(info["csize"])]),
            ("ISIZE", [str(info["isize"])]),
            ("MD5SUM", [info["md5sum"]]),
            ("SHA256SUM", [info["sha256sum"]]),
        ]
    )
    if pgpsig_b64:
        blocks.append(("PGPSIG", [pgpsig_b64]))
    if info.get("url"):
        blocks.append(("URL", [info["url"]]))
    if info.get("license"):
        blocks.append(("LICENSE", list(info["license"])))
    blocks.extend(
        [
            ("ARCH", [info["arch"]]),
            ("BUILDDATE", [str(info["builddate"])]),
            ("PACKAGER", [info["packager"]]),
        ]
    )
    for key, field in (
        ("REPLACES", "replaces"),
        ("CONFLICTS", "conflicts"),
        ("PROVIDES", "provides"),
        ("DEPENDS", "depends"),
        ("OPTDEPENDS", "optdepends"),
        ("MAKEDEPENDS", "makedepends"),
        ("CHECKDEPENDS", "checkdepends"),
    ):
        vals = info.get(field) or []
        if vals:
            blocks.append((key, list(vals)))

    out: list[str] = []
    for key, vals in blocks:
        out.append(f"%{key}%")
        out.extend(vals)
        out.append("")
    return "\n".join(out) + "\n"


def parse_desc_text(desc_text: str) -> dict[str, list[str]]:
    """Parse a Pacman database `desc` file into {SECTION: [lines...]}."""
    sections: dict[str, list[str]] = {}
    cur_key: str | None = None
    for raw in desc_text.splitlines():
        line = raw.strip()
        if not line:
            cur_key = None
            continue
        if line.startswith("%") and line.endswith("%") and len(line) > 2:
            cur_key = line[1:-1]
            sections.setdefault(cur_key, [])
        elif cur_key is not None:
            sections[cur_key].append(line)
    return sections


def parse_db_archive(db_bytes: bytes) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Parse a Pacman .db / .db.tar.gz archive into {(pkgname, pkgver, arch): entry}."""
    entries: dict[tuple[str, str, str], dict[str, Any]] = {}
    with tarfile.open(fileobj=io.BytesIO(db_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            clean = member.name.lstrip("./")
            if not member.isfile() or not clean.endswith("/desc"):
                continue
            f = tf.extractfile(member)
            if f is None:
                continue
            sections = parse_desc_text(f.read().decode("utf-8", errors="strict"))
            name = (sections.get("NAME") or [""])[0]
            ver = (sections.get("VERSION") or [""])[0]
            arch = (sections.get("ARCH") or [""])[0]
            filename = (sections.get("FILENAME") or [""])[0]
            csize_raw = (sections.get("CSIZE") or [""])[0]
            md5 = (sections.get("MD5SUM") or [""])[0].lower()
            sha256 = (sections.get("SHA256SUM") or [""])[0].lower()
            pgpsig = (sections.get("PGPSIG") or [""])[0]
            if not (name and ver and arch and filename and csize_raw.isdigit() and _SHA256_HEX_RE.match(sha256)):
                raise ValueError(f"malformed desc entry {clean!r} in pacman db")
            if md5 and not _MD5_HEX_RE.match(md5):
                raise ValueError(f"invalid MD5SUM in desc entry {clean!r}")
            if "/" in filename or ".." in filename or not _SAFE_FILENAME_RE.match(filename):
                raise ValueError(f"unsafe FILENAME {filename!r} in desc entry {clean!r}")
            coord = (name, ver, arch)
            if coord in entries:
                raise ValueError(f"duplicate package entry in pacman db: {coord}")
            entries[coord] = {
                "pkgname": name,
                "pkgver": ver,
                "arch": arch,
                "filename": filename,
                "csize": int(csize_raw),
                "md5sum": md5,
                "sha256sum": sha256,
                "pgpsig": pgpsig,
            }
    if not entries:
        raise ValueError("pacman database archive contains no package entries")
    return entries


def build_files_text(files: list[str]) -> str:
    lines = ["%FILES%", *sorted(files), ""]
    return "\n".join(lines) + "\n"


def build_db_tar_gz(entries: list[tuple[dict[str, Any], str | None]], *, include_files: bool) -> bytes:
    """Build a deterministic .db.tar.gz or .files.tar.gz archive."""
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
        for info, pgpsig_b64 in sorted(entries, key=lambda item: (item[0]["pkgname"], item[0]["pkgver"])):
            pkg_dir = f"{info['pkgname']}-{info['pkgver']}"

            di = tarfile.TarInfo(name=pkg_dir)
            di.type = tarfile.DIRTYPE
            di.mode = 0o755
            di.uid = 0
            di.gid = 0
            di.uname = ""
            di.gname = ""
            di.mtime = 0
            tf.addfile(di)

            desc_bytes = build_desc_text(info, pgpsig_b64=pgpsig_b64).encode("utf-8")
            ti = tarfile.TarInfo(name=f"{pkg_dir}/desc")
            ti.size = len(desc_bytes)
            ti.mode = 0o644
            ti.uid = 0
            ti.gid = 0
            ti.uname = ""
            ti.gname = ""
            ti.mtime = 0
            tf.addfile(ti, io.BytesIO(desc_bytes))

            if include_files:
                files_bytes = build_files_text(info.get("files") or []).encode("utf-8")
                fi = tarfile.TarInfo(name=f"{pkg_dir}/files")
                fi.size = len(files_bytes)
                fi.mode = 0o644
                fi.uid = 0
                fi.gid = 0
                fi.uname = ""
                fi.gname = ""
                fi.mtime = 0
                tf.addfile(fi, io.BytesIO(files_bytes))

    return compress_gzip_deterministic(tar_buf.getvalue())


def validate_and_export_public_key(
    public_key_path: pathlib.Path,
    *,
    expected_fpr: str | None = None,
) -> tuple[str, bytes]:
    return repo_common.validate_and_export_public_key(
        public_key_path,
        expected_fpr=expected_fpr,
        temp_prefix="pacman-pubkey-check-",
    )


def sign_detached_binary(
    data_path: pathlib.Path,
    *,
    gpg_key_id: str | None,
    gpg_homedir: pathlib.Path | None,
) -> bytes:
    """Create a binary detached OpenPGP signature (.sig) for Pacman/libalpm."""
    sig_path = data_path.with_name(data_path.name + ".sig")
    cmd = repo_common.build_gpg_sign_cmd(gpg_key_id=gpg_key_id, gpg_homedir=gpg_homedir) + [
        "--detach-sign",
        "--output",
        str(sig_path),
        str(data_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gpg signing failed for {data_path.name}: {proc.stderr.strip() or proc.stdout.strip()}")
    return sig_path.read_bytes()


def verify_detached_signature(
    data_bytes: bytes,
    sig_bytes: bytes,
    public_key_bytes: bytes,
    *,
    expected_fpr: str,
    label: str = "artifact",
) -> None:
    """Verify a binary detached signature against public_key_bytes in an isolated GNUPGHOME."""
    repo_common.verify_gpg_detached(
        data_bytes,
        sig_bytes,
        public_key_bytes,
        expected_fpr=expected_fpr,
        label=label,
        temp_prefix="pacman-verify-gpg-",
    )


def sign_clearsigned_text(
    payload_text: str,
    *,
    gpg_key_id: str | None,
    gpg_homedir: pathlib.Path | None,
    label: str = "InRelease",
) -> bytes:
    """Create a GPG clearsigned document (single atomic commit marker)."""
    base_cmd = repo_common.build_gpg_sign_cmd(gpg_key_id=gpg_key_id, gpg_homedir=gpg_homedir)
    with tempfile.TemporaryDirectory(prefix="pacman-clearsign-gpg-") as tmp:
        os.chmod(tmp, 0o700)
        tmp_dir = pathlib.Path(tmp)
        in_path = tmp_dir / "payload.txt"
        out_path = tmp_dir / "InRelease"
        in_path.write_text(payload_text, encoding="utf-8", newline="\n")

        cmd = base_cmd + ["--clearsign", "--output", str(out_path), str(in_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not out_path.is_file():
            raise RuntimeError(f"gpg clearsign failed for {label}: {proc.stderr.strip() or proc.stdout.strip()}")
        return out_path.read_bytes()


def verify_and_extract_inrelease(
    inrelease_bytes: bytes,
    public_key_bytes: bytes,
    *,
    expected_fpr: str,
    repo_name: str,
    arch: str,
) -> dict[str, Any]:
    """Verify a clearsigned Pacman InRelease commit marker and return its validated JSON body."""
    plain = repo_common.verify_gpg_clearsigned(
        inrelease_bytes,
        public_key_bytes,
        expected_fpr=expected_fpr,
        label="InRelease",
        temp_prefix="pacman-verify-inrel-",
    )
    try:
        doc = json.loads(plain)
    except ValueError as exc:
        raise RuntimeError(f"signed InRelease payload is not valid JSON: {exc}") from exc
    if (
        not isinstance(doc, dict)
        or type(doc.get("schema_version")) is not int
        or doc["schema_version"] != 1
        or doc.get("repo_name") != repo_name
        or doc.get("arch") != arch
    ):
        raise RuntimeError("signed InRelease metadata mismatch")
    for key in ("db", "db_sig", "manifest", "manifest_sig"):
        sha = doc.get(f"{key}_sha256")
        sz = doc.get(f"{key}_size")
        if (
            not isinstance(sha, str)
            or not _SHA256_HEX_RE.match(sha)
            or type(sz) is not int
            or not (0 < sz <= _MAX_META_BYTES)
        ):
            raise RuntimeError(f"signed InRelease has invalid {key} entry")
    return doc


def _http_get_bytes(url: str, *, max_bytes: int, timeout: float = 30.0, cache_bust: str | None = None) -> bytes:
    data = repo_common.http_get_bytes(
        url,
        max_bytes=max_bytes,
        user_agent="headless-phone-pacman-sync/1",
        timeout=timeout,
        cache_bust=cache_bust,
    )
    assert data is not None
    return data


def _validate_manifest_against_db(
    manifest_bytes: bytes,
    db_entries: dict[tuple[str, str, str], dict[str, Any]],
    *,
    repo_name: str,
    arch: str,
    context: str,
) -> tuple[dict[str, Any], dict[tuple[str, str, str], dict[str, Any]]]:
    try:
        parsed_manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"{context} repo-manifest.json is not valid JSON: {exc}") from exc
    if (
        not isinstance(parsed_manifest, dict)
        or parsed_manifest.get("schema_version") != 1
        or parsed_manifest.get("repo_name") != repo_name
        or parsed_manifest.get("arch") != arch
    ):
        raise RuntimeError(f"{context} repo-manifest.json metadata mismatch")
    _parse_kernel_module_history(parsed_manifest, expected_arch=arch)
    active_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in parsed_manifest.get("active", []):
        coord = (str(item["pkgname"]), str(item["pkgver"]), str(item["arch"]))
        active_map[coord] = item
    if set(active_map.keys()) != set(db_entries.keys()):
        raise RuntimeError(f"{context} repo-manifest.json active set disagrees with verified .db archive")
    for coord, entry in db_entries.items():
        m_item = active_map[coord]
        if (
            m_item.get("filename") != entry["filename"]
            or m_item.get("sha256") != entry["sha256sum"]
            or m_item.get("size") != entry["csize"]
        ):
            raise RuntimeError(f"{context} repo-manifest.json disagrees with .db for {coord}")
    return parsed_manifest, active_map


def _verify_active_package_bytes(
    pkg_bytes: bytes,
    sig_bytes: bytes,
    entry: dict[str, Any],
    pub_bytes: bytes,
    *,
    expected_fpr: str,
    context: str,
) -> dict[str, str]:
    fn = entry["filename"]
    h = compute_hashes(pkg_bytes)
    if len(pkg_bytes) != entry["csize"] or h["sha256"] != entry["sha256sum"]:
        raise RuntimeError(f"{context} package checksum/size mismatch for {fn}")
    if entry["md5sum"] and h["md5"] != entry["md5sum"]:
        raise RuntimeError(f"{context} package MD5 mismatch for {fn}")
    if not entry["pgpsig"]:
        raise RuntimeError(f"{context} .db entry missing %PGPSIG% for {fn}")
    if base64.b64encode(sig_bytes).decode("ascii") != entry["pgpsig"]:
        raise RuntimeError(f"{context} .sig does not match signed .db %PGPSIG% for {fn}")
    verify_detached_signature(pkg_bytes, sig_bytes, pub_bytes, expected_fpr=expected_fpr, label=fn)
    return h


def fetch_verified_live_repo(
    *,
    repo_url: str,
    public_key: pathlib.Path,
    dest_dir: pathlib.Path,
    repo_name: str = "headless-phone",
    arch: str = "aarch64",
    allow_inrelease_recovery: bool = False,
    only_packages: set[str] | None = None,
    require_recipe_digests: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Fail-closed fetch and cryptographic authentication of a live published Pacman repo."""
    if require_recipe_digests:
        for req_pkg, req_sha in require_recipe_digests.items():
            norm_sha = req_sha.strip().lower() if isinstance(req_sha, str) else ""
            if not req_pkg or not _SAFE_TOKEN_RE.match(req_pkg) or not _SHA256_HEX_RE.match(norm_sha):
                raise ValueError(f"invalid require_recipe_digests entry {req_pkg!r}={req_sha!r}")
    base_url = repo_url.rstrip("/")
    arch_url = f"{base_url}/{arch}"
    expected_fpr, pub_bytes = validate_and_export_public_key(public_key)
    cb = uuid.uuid4().hex

    def _validate_metadata_pair(
        cand_db: bytes,
        cand_db_sig: bytes,
        cand_manifest: bytes,
        cand_manifest_sig: bytes,
    ) -> tuple[dict[tuple[str, str, str], dict[str, Any]], dict[str, Any], dict[tuple[str, str, str], dict[str, Any]]]:
        verify_detached_signature(cand_db, cand_db_sig, pub_bytes, expected_fpr=expected_fpr, label=f"{repo_name}.db")
        parsed_db = parse_db_archive(cand_db)
        verify_detached_signature(
            cand_manifest,
            cand_manifest_sig,
            pub_bytes,
            expected_fpr=expected_fpr,
            label="repo-manifest.json",
        )
        parsed_manifest, active_map = _validate_manifest_against_db(
            cand_manifest, parsed_db, repo_name=repo_name, arch=arch, context="signed"
        )
        return parsed_db, parsed_manifest, active_map

    inrel_bytes = _http_get_bytes(f"{arch_url}/InRelease", max_bytes=_MAX_META_BYTES, timeout=timeout, cache_bust=cb)
    snap_doc = verify_and_extract_inrelease(
        inrel_bytes,
        pub_bytes,
        expected_fpr=expected_fpr,
        repo_name=repo_name,
        arch=arch,
    )

    if allow_inrelease_recovery:
        def _fetch_by_hash(key: str) -> bytes:
            want_sha = str(snap_doc[f"{key}_sha256"]).lower()
            want_sz = int(snap_doc[f"{key}_size"])
            blob = _http_get_bytes(
                f"{arch_url}/by-hash/SHA256/{want_sha}",
                max_bytes=_MAX_META_BYTES,
                timeout=timeout,
                cache_bust=cb,
            )
            if len(blob) != want_sz or hashlib.sha256(blob).hexdigest() != want_sha:
                raise RuntimeError(f"by-hash blob mismatch for {key} ({want_sha})")
            return blob

        db_bytes = _fetch_by_hash("db")
        db_sig = _fetch_by_hash("db_sig")
        manifest_bytes = _fetch_by_hash("manifest")
        manifest_sig = _fetch_by_hash("manifest_sig")
        db_entries, manifest_doc, manifest_active = _validate_metadata_pair(
            db_bytes, db_sig, manifest_bytes, manifest_sig
        )
    else:
        db_bytes = _http_get_bytes(f"{arch_url}/{repo_name}.db", max_bytes=_MAX_META_BYTES, timeout=timeout, cache_bust=cb)
        db_sig = _http_get_bytes(f"{arch_url}/{repo_name}.db.sig", max_bytes=_MAX_META_BYTES, timeout=timeout, cache_bust=cb)
        manifest_bytes = _http_get_bytes(f"{arch_url}/repo-manifest.json", max_bytes=_MAX_META_BYTES, timeout=timeout, cache_bust=cb)
        manifest_sig = _http_get_bytes(f"{arch_url}/repo-manifest.json.sig", max_bytes=_MAX_META_BYTES, timeout=timeout, cache_bust=cb)
        db_entries, manifest_doc, manifest_active = _validate_metadata_pair(
            db_bytes, db_sig, manifest_bytes, manifest_sig
        )
        for key, live_blob in (
            ("db", db_bytes),
            ("db_sig", db_sig),
            ("manifest", manifest_bytes),
            ("manifest_sig", manifest_sig),
        ):
            if (
                snap_doc[f"{key}_sha256"] != hashlib.sha256(live_blob).hexdigest()
                or snap_doc[f"{key}_size"] != len(live_blob)
            ):
                raise RuntimeError(
                    f"live Pacman mutable {key} disagrees with committed InRelease "
                    f"(interrupted publication in progress; re-run Package Repositories publish job to heal)"
                )

    dest_pkgs = dest_dir / "pkgs"
    dest_archived = dest_dir / "archived"
    for sub in (dest_pkgs, dest_archived):
        if sub.exists():
            shutil.rmtree(sub)
        sub.mkdir(parents=True, exist_ok=True)
    (dest_dir / f"{repo_name}.db").write_bytes(db_bytes)
    (dest_dir / f"{repo_name}.db.sig").write_bytes(db_sig)
    (dest_dir / "repo-manifest.json").write_bytes(manifest_bytes)
    (dest_dir / "repo-manifest.json.sig").write_bytes(manifest_sig)

    fetched_active: list[dict[str, Any]] = []
    for coord, entry in sorted(db_entries.items()):
        m_item = manifest_active[coord]
        if only_packages is not None and not (
            entry["pkgname"] in only_packages
            or f"{entry['pkgname']}={entry['pkgver']}" in only_packages
        ):
            continue
        if require_recipe_digests and entry["pkgname"] in require_recipe_digests:
            want_rsha = require_recipe_digests[entry["pkgname"]].strip().lower()
            live_rsha = str(m_item.get("recipe_sha256") or "").strip().lower()
            if not _SHA256_HEX_RE.match(live_rsha) or live_rsha != want_rsha:
                continue

        fn = entry["filename"]
        pkg_bytes = _http_get_bytes(f"{arch_url}/{fn}", max_bytes=_MAX_PKG_BYTES, timeout=timeout, cache_bust=cb)
        sig_bytes = _http_get_bytes(f"{arch_url}/{fn}.sig", max_bytes=_MAX_META_BYTES, timeout=timeout, cache_bust=cb)
        h = _verify_active_package_bytes(
            pkg_bytes, sig_bytes, entry, pub_bytes, expected_fpr=expected_fpr, context="live"
        )

        (dest_pkgs / fn).write_bytes(pkg_bytes)
        (dest_pkgs / f"{fn}.sig").write_bytes(sig_bytes)
        fetched_active.append(
            {
                "pkgname": entry["pkgname"],
                "pkgver": entry["pkgver"],
                "arch": entry["arch"],
                "filename": fn,
                "sha256": h["sha256"],
                "size": len(pkg_bytes),
                "recipe_sha256": m_item.get("recipe_sha256"),
            }
        )

    # Fetch every archived entry declared in the signed manifest for full snapshots;
    # skip archived history on selective single-package lookups (`only_packages`).
    fetched_archived: list[dict[str, Any]] = []
    if only_packages is None:
        for item in manifest_doc.get("archived", []):
            name = str(item.get("pkgname", ""))
            ver = str(item.get("pkgver", ""))
            pkg_arch = str(item.get("arch", ""))
            fn = str(item.get("filename", ""))
            want_sha = str(item.get("sha256", "")).lower()
            want_size = item.get("size")
            if not (
                name
                and ver
                and pkg_arch in (arch, "any")
                and _SAFE_FILENAME_RE.match(fn)
                and _SHA256_HEX_RE.match(want_sha)
                and isinstance(want_size, int)
            ):
                raise RuntimeError(f"malformed archived entry in repo-manifest.json: {item!r}")
            pkg_bytes = _http_get_bytes(f"{arch_url}/{fn}", max_bytes=_MAX_PKG_BYTES, timeout=timeout, cache_bust=cb)
            sig_bytes = _http_get_bytes(f"{arch_url}/{fn}.sig", max_bytes=_MAX_META_BYTES, timeout=timeout, cache_bust=cb)
            got_sha = hashlib.sha256(pkg_bytes).hexdigest()
            if len(pkg_bytes) != want_size or got_sha != want_sha:
                raise RuntimeError(f"live archived package checksum/size mismatch for {fn}")
            verify_detached_signature(pkg_bytes, sig_bytes, pub_bytes, expected_fpr=expected_fpr, label=fn)
            (dest_archived / fn).write_bytes(pkg_bytes)
            (dest_archived / f"{fn}.sig").write_bytes(sig_bytes)
            fetched_archived.append(item)

    return {
        "repo_url": base_url,
        "repo_name": repo_name,
        "arch": arch,
        "key_fingerprint": expected_fpr,
        "active": fetched_active,
        "archived": fetched_archived,
    }


def verify_local_repo(
    *,
    repo_dir: pathlib.Path,
    public_key: pathlib.Path,
    repo_name: str = "headless-phone",
    arch: str = "aarch64",
) -> dict[str, Any]:
    """Fail-closed offline verification of a staged Pacman repository directory."""
    expected_fpr, pub_bytes = validate_and_export_public_key(public_key)
    arch_dir = repo_dir / arch
    if not arch_dir.is_dir():
        raise FileNotFoundError(f"architecture directory missing: {arch_dir}")

    pub_file = repo_dir / "headless-phone.asc"
    if not pub_file.is_file():
        raise FileNotFoundError(f"published public key missing: {pub_file}")
    validate_and_export_public_key(pub_file, expected_fpr=expected_fpr)

    for stem in (f"{repo_name}.db", f"{repo_name}.files"):
        short_path = arch_dir / stem
        gz_path = arch_dir / f"{stem}.tar.gz"
        short_sig = arch_dir / f"{stem}.sig"
        gz_sig = arch_dir / f"{stem}.tar.gz.sig"
        for p in (short_path, gz_path, short_sig, gz_sig):
            if p.is_symlink() or not p.is_file():
                raise RuntimeError(f"expected regular non-symlink file: {p}")
        if short_path.read_bytes() != gz_path.read_bytes():
            raise RuntimeError(f"{short_path.name} and {gz_path.name} bytes diverge")
        if short_sig.read_bytes() != gz_sig.read_bytes():
            raise RuntimeError(f"{short_sig.name} and {gz_sig.name} bytes diverge")
        verify_detached_signature(
            gz_path.read_bytes(),
            gz_sig.read_bytes(),
            pub_bytes,
            expected_fpr=expected_fpr,
            label=gz_path.name,
        )

    db_entries = parse_db_archive((arch_dir / f"{repo_name}.db").read_bytes())
    files_entries = parse_db_archive((arch_dir / f"{repo_name}.files").read_bytes())
    if files_entries != db_entries:
        raise RuntimeError(f"staged {repo_name}.files desc metadata disagrees with {repo_name}.db")

    manifest_path = arch_dir / "repo-manifest.json"
    manifest_sig_path = arch_dir / "repo-manifest.json.sig"
    for p in (manifest_path, manifest_sig_path):
        if p.is_symlink() or not p.is_file():
            raise RuntimeError(f"expected regular non-symlink file: {p}")
    manifest_bytes = manifest_path.read_bytes()
    manifest_sig = manifest_sig_path.read_bytes()
    verify_detached_signature(manifest_bytes, manifest_sig, pub_bytes, expected_fpr=expected_fpr, label="repo-manifest.json")

    inrel_path = arch_dir / "InRelease"
    if inrel_path.is_symlink() or not inrel_path.is_file():
        raise RuntimeError(f"expected regular non-symlink file: {inrel_path}")
    snap_doc = verify_and_extract_inrelease(
        inrel_path.read_bytes(),
        pub_bytes,
        expected_fpr=expected_fpr,
        repo_name=repo_name,
        arch=arch,
    )
    db_bytes_staged = (arch_dir / f"{repo_name}.db").read_bytes()
    db_sig_staged = (arch_dir / f"{repo_name}.db.sig").read_bytes()
    by_hash_dir = arch_dir / "by-hash" / "SHA256"
    for key, expected_bytes in (
        ("db", db_bytes_staged),
        ("db_sig", db_sig_staged),
        ("manifest", manifest_bytes),
        ("manifest_sig", manifest_sig),
    ):
        want_sha = hashlib.sha256(expected_bytes).hexdigest()
        if snap_doc[f"{key}_sha256"] != want_sha or snap_doc[f"{key}_size"] != len(expected_bytes):
            raise RuntimeError(f"staged InRelease disagrees with {key} bytes")
        bh_path = by_hash_dir / want_sha
        if bh_path.is_symlink() or not bh_path.is_file() or bh_path.read_bytes() != expected_bytes:
            raise RuntimeError(f"staged by-hash/SHA256/{want_sha} missing or mismatched for {key}")

    manifest_doc, _manifest_active = _validate_manifest_against_db(
        manifest_bytes, db_entries, repo_name=repo_name, arch=arch, context="staged"
    )

    for _coord, entry in sorted(db_entries.items()):
        fn = entry["filename"]
        if not _SAFE_FILENAME_RE.match(fn):
            raise RuntimeError(f"unsafe staged filename {fn!r}")
        pkg_path = arch_dir / fn
        sig_path = arch_dir / f"{fn}.sig"
        for p in (pkg_path, sig_path):
            if p.is_symlink() or not p.is_file():
                raise RuntimeError(f"expected regular non-symlink file: {p}")
        _verify_active_package_bytes(
            pkg_path.read_bytes(), sig_path.read_bytes(), entry, pub_bytes, expected_fpr=expected_fpr, context="staged"
        )

    for item in manifest_doc.get("archived", []):
        fn = str(item.get("filename", ""))
        if not _SAFE_FILENAME_RE.match(fn):
            raise RuntimeError(f"unsafe staged archived filename {fn!r}")
        pkg_path = arch_dir / fn
        sig_path = arch_dir / f"{fn}.sig"
        for p in (pkg_path, sig_path):
            if p.is_symlink() or not p.is_file():
                raise RuntimeError(f"expected regular non-symlink file: {p}")
        pkg_bytes = pkg_path.read_bytes()
        sig_bytes = sig_path.read_bytes()
        if len(pkg_bytes) != item["size"] or hashlib.sha256(pkg_bytes).hexdigest() != item["sha256"]:
            raise RuntimeError(f"staged archived package mismatch for {fn}")
        verify_detached_signature(pkg_bytes, sig_bytes, pub_bytes, expected_fpr=expected_fpr, label=fn)

    return {
        "repo_dir": str(repo_dir),
        "repo_name": repo_name,
        "arch": arch,
        "key_fingerprint": expected_fpr,
        "active_count": len(db_entries),
        "archived_count": len(manifest_doc.get("archived", [])),
    }


def render_index_html(
    *,
    repo_url: str,
    repo_name: str,
    arch: str,
    active_packages: list[dict[str, Any]],
    archived_packages: list[dict[str, Any]],
    key_filename: str | None,
    key_fingerprint: str | None,
) -> str:
    clean_url = repo_url.rstrip("/")
    key_file = key_filename or "headless-phone.asc"
    fpr_display = key_fingerprint or "CE9A4C14318D039274287F5F8D7FA9A62ED518E0"

    def _table(pkgs: list[dict[str, Any]]) -> str:
        return repo_common.render_package_table(
            [
                (p["pkgname"], p["pkgver"], p["arch"], p["csize"], f"{arch}/{p['filename']}", p["filename"], p["sha256sum"])
                for p in pkgs
            ]
        )

    sections_html = f"<h2>Active Packages</h2>\n{_table(active_packages)}"
    if archived_packages:
        sections_html += f"\n<h2>Retained Previous Versions</h2>\n{_table(archived_packages)}"

    setup_pre = (
        "(\n"
        "  set -euo pipefail\n"
        '  key_file="$(mktemp /tmp/headless-phone.XXXXXX.asc)"\n'
        "  trap 'rm -f \"$key_file\"' EXIT\n"
        f'  curl -fsSL {html.escape(clean_url)}/{html.escape(key_file)} -o "$key_file"\n'
        '  fprs="$(gpg --show-keys --with-colons "$key_file" | awk -F: \'$1 == "pub" {p=1} $1 == "fpr" && p {print $10; p=0}\')"\n'
        f'  test "$fprs" = "{html.escape(fpr_display)}"\n'
        '  sudo pacman-key --add "$key_file"\n'
        f"  sudo pacman-key --lsign-key {html.escape(fpr_display)}\n"
        f"  sudo tee /etc/pacman.d/{html.escape(repo_name)}.conf &gt;/dev/null &lt;&lt;'EOF'\n"
        f"[{html.escape(repo_name)}]\n"
        "SigLevel = Required DatabaseRequired\n"
        f"Server = {html.escape(clean_url)}/$arch\n"
        "EOF\n"
        f"  grep -Fq 'Include = /etc/pacman.d/{html.escape(repo_name)}.conf' /etc/pacman.conf || \\\n"
        f"    printf '\\nInclude = /etc/pacman.d/{html.escape(repo_name)}.conf\\n' | sudo tee -a /etc/pacman.conf &gt;/dev/null\n"
        "  sudo pacman -Syu headless-phone-system headless-btop\n"
        ")"
    )
    return repo_common.render_repo_index_html(
        title=f"{repo_name} Pacman Repository",
        intro_html=(
            f'Signed Arch Linux ARM (<code>{html.escape(arch)}</code>) packages for '
            f'<a href="https://github.com/dbech/headless-phone">dbech/headless-phone</a>.'
        ),
        setup_heading="Quick Setup (Arch Linux ARM aarch64 devices)",
        setup_intro_html=(
            "Freshly flashed Arch <code>headless-phone</code> images preinstall <code>headless-phone-system</code>, "
            "<code>headless-phone-device-&lt;codename&gt;</code>, <code>headless-phone-kernel-&lt;codename&gt;</code>, "
            "and Pixel/Qualcomm-aware <code>headless-btop</code>. Keep everything — Arch userspace, Docker, hardware CLIs, "
            "and the Linux kernel — updated with <code>sudo pacman -Syu</code>. Existing <code>&lt;= v0.6.0</code> Arch "
            "phones can migrate in place with <code>headless-migrate-pacman</code>."
        ),
        setup_pre_html=setup_pre,
        sections_html=sections_html,
    )


def _parse_kernel_module_history(
    doc: dict[str, Any],
    *,
    expected_arch: str | None = None,
) -> dict[tuple[str, str], tuple[str, str]]:
    return repo_common.parse_kernel_module_history(
        doc,
        version_key="pkgver",
        arch_independent_label="any",
        expected_arch=expected_arch,
        source_label="repo-manifest.json",
    )


def _load_carry_forward_state(
    carry_forward_dir: pathlib.Path,
    *,
    repo_name: str,
    arch: str,
    pub_bytes: bytes | None,
    pub_fpr: str | None,
    require_signed: bool,
) -> tuple[
    dict[tuple[str, str, str], dict[str, Any]],
    dict[tuple[str, str, str], tuple[dict[str, Any], bytes, bytes | None]],
    dict[tuple[str, str], tuple[str, str]],
]:
    """Fail-closed load of a verified carry-forward snapshot directory."""
    manifest_path = carry_forward_dir / "repo-manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise FileNotFoundError(f"carry-forward directory missing regular repo-manifest.json: {manifest_path}")
    manifest_bytes = manifest_path.read_bytes()

    if require_signed:
        assert pub_bytes is not None and pub_fpr is not None
        manifest_sig_path = carry_forward_dir / "repo-manifest.json.sig"
        if manifest_sig_path.is_symlink() or not manifest_sig_path.is_file():
            raise FileNotFoundError(f"carry-forward directory missing regular repo-manifest.json.sig: {manifest_sig_path}")
        verify_detached_signature(
            manifest_bytes,
            manifest_sig_path.read_bytes(),
            pub_bytes,
            expected_fpr=pub_fpr,
            label="carry-forward repo-manifest.json",
        )

    doc = json.loads(manifest_bytes.decode("utf-8"))
    if doc.get("schema_version") != 1 or doc.get("repo_name") != repo_name or doc.get("arch") != arch:
        raise RuntimeError(f"carry-forward repo-manifest.json metadata mismatch in {carry_forward_dir}")
    kernel_history = _parse_kernel_module_history(doc, expected_arch=arch)

    manifest_meta: dict[tuple[str, str, str], dict[str, Any]] = {}
    expected_by_sub: dict[str, dict[str, tuple[tuple[str, str, str], dict[str, Any]]]] = {"pkgs": {}, "archived": {}}
    for bucket, sub in (("active", "pkgs"), ("archived", "archived")):
        for item in doc.get(bucket, []):
            coord = (str(item["pkgname"]), str(item["pkgver"]), str(item["arch"]))
            fn = str(item.get("filename", ""))
            if not _SAFE_FILENAME_RE.match(fn):
                raise RuntimeError(f"unsafe filename {fn!r} in carry-forward repo-manifest.json")
            manifest_meta[coord] = item
            expected_by_sub[sub][fn] = (coord, item)

    carried_pkgs: dict[tuple[str, str, str], tuple[dict[str, Any], bytes, bytes | None]] = {}
    for sub in ("pkgs", "archived"):
        d = carry_forward_dir / sub
        if not d.exists():
            if expected_by_sub[sub]:
                raise FileNotFoundError(f"carry-forward directory missing {d}")
            continue
        if d.is_symlink() or not d.is_dir():
            raise RuntimeError(f"expected regular directory for carry-forward {sub}: {d}")

        expected_files = set(expected_by_sub[sub].keys())
        allowed_entries = set(expected_files) | {f"{fn}.sig" for fn in expected_files}
        for p in sorted(d.iterdir()):
            if p.is_symlink() or not p.is_file():
                raise RuntimeError(f"unexpected symlink or non-regular entry in carry-forward {sub}: {p}")
            if p.name not in allowed_entries:
                raise RuntimeError(f"unexpected unmanifested file in carry-forward {sub}: {p.name}")

        for fn, (coord, m_item) in sorted(expected_by_sub[sub].items()):
            pkg_path = d / fn
            if not pkg_path.is_file():
                raise FileNotFoundError(f"carry-forward package missing from {sub}: {pkg_path}")
            info, raw_bytes = read_arch_package(pkg_path)
            if (info["pkgname"], info["pkgver"], info["arch"]) != coord:
                raise RuntimeError(f"carry-forward package {fn} metadata does not match manifest {coord}")
            want_sha = str(m_item.get("sha256", "")).lower()
            want_size = m_item.get("size")
            if info["sha256sum"] != want_sha or (isinstance(want_size, int) and len(raw_bytes) != want_size):
                raise RuntimeError(f"carried-forward package {coord} SHA-256/size mismatch against repo-manifest.json")

            sig_path = d / f"{fn}.sig"
            sig_bytes: bytes | None = None
            if require_signed:
                assert pub_bytes is not None and pub_fpr is not None
                if sig_path.is_symlink() or not sig_path.is_file():
                    raise FileNotFoundError(f"carry-forward package missing signature: {sig_path}")
                sig_bytes = sig_path.read_bytes()
                verify_detached_signature(raw_bytes, sig_bytes, pub_bytes, expected_fpr=pub_fpr, label=f"carry-forward {fn}")
            elif sig_path.is_file():
                sig_bytes = sig_path.read_bytes()

            carried_pkgs[coord] = (info, raw_bytes, sig_bytes)

    return manifest_meta, carried_pkgs, kernel_history


def _prune_old_kernel_versions(
    by_coord: dict[tuple[str, str, str], tuple[dict[str, Any], bytes, bytes | None, str | None, bool]],
    *,
    max_kernel_versions: int,
) -> list[tuple[str, str, str]]:
    """Keep at most max_kernel_versions newest versions per headless-phone-kernel-<device> family."""
    def _family(
        coord: tuple[str, str, str],
        entry: tuple[dict[str, Any], bytes, bytes | None, str | None, bool],
    ) -> str | None:
        pkgname = coord[0]
        pkgbase = str(entry[0].get("pkgbase") or pkgname)
        target = pkgbase if pkgbase.startswith("headless-phone-kernel-") else (
            pkgname if pkgname.startswith("headless-phone-kernel-") else None
        )
        if target is None:
            return None
        m = repo_common.KERNEL_FAMILY_RE.match(target)
        return m.group(1) if m else target

    return repo_common.prune_old_kernel_versions(
        by_coord,
        max_kernel_versions=max_kernel_versions,
        version_cmp=alpm_vercmp,
        family_for_entry=_family,
        is_primary_entry=lambda _c, e: e[4],
    )


def build_repo(
    *,
    pkg_paths: list[pathlib.Path],
    output_dir: pathlib.Path,
    repo_name: str = "headless-phone",
    arch: str = "aarch64",
    repo_url: str = "https://repo.headless-phone.funnyhat.club/pacman",
    public_key: pathlib.Path | None = None,
    gpg_key_id: str | None = None,
    gpg_homedir: pathlib.Path | None = None,
    carry_forward_dir: pathlib.Path | None = None,
    recipe_digests: dict[str, str] | None = None,
    reuse_live_on_matching_recipe: bool = False,
    retain_prior_versions: int = 4,
    max_kernel_versions: int = 0,
    sign: bool = True,
) -> dict[str, Any]:
    if not pkg_paths:
        raise ValueError("at least one Arch package file is required")
    if not _SAFE_REPO_RE.match(repo_name):
        raise ValueError(f"invalid repo_name: {repo_name!r}")
    if not _SAFE_ARCH_RE.match(arch):
        raise ValueError(f"invalid arch: {arch!r}")
    if sign and public_key is None:
        raise ValueError("--public-key is required when signing the Pacman repository")

    recipe_map = {k: v.strip().lower() for k, v in (recipe_digests or {}).items()}
    for k, v in recipe_map.items():
        if not _SHA256_HEX_RE.match(v):
            raise ValueError(f"invalid recipe SHA-256 for {k!r}: {v!r}")

    output_dir.mkdir(parents=True, exist_ok=True)
    arch_dir = output_dir / arch
    arch_dir.mkdir(parents=True, exist_ok=True)

    pub_fpr: str | None = None
    pub_bytes: bytes | None = None
    if public_key is not None:
        pub_fpr, pub_bytes = validate_and_export_public_key(public_key, expected_fpr=gpg_key_id)

    cf_meta: dict[tuple[str, str, str], dict[str, Any]] = {}
    cf_pkgs: dict[tuple[str, str, str], tuple[dict[str, Any], bytes, bytes | None]] = {}
    cf_kernel_history: dict[tuple[str, str], tuple[str, str]] = {}
    if carry_forward_dir is not None:
        cf_meta, cf_pkgs, cf_kernel_history = _load_carry_forward_state(
            carry_forward_dir,
            repo_name=repo_name,
            arch=arch,
            pub_bytes=pub_bytes,
            pub_fpr=pub_fpr,
            require_signed=(sign or pub_bytes is not None),
        )

    # Parse primary input packages and enforce uniqueness + strict immutability.
    by_coord: dict[tuple[str, str, str], tuple[dict[str, Any], bytes, bytes | None, str | None, bool]] = {}
    primary_names: set[str] = set()
    for pkg_path in sorted(pkg_paths):
        info, pkg_bytes = read_arch_package(pkg_path)
        if info["arch"] not in (arch, "any"):
            raise ValueError(f"package {pkg_path.name} targets arch {info['arch']!r}, expected {arch!r} or 'any'")
        coord = (info["pkgname"], info["pkgver"], info["arch"])
        if coord in by_coord:
            raise ValueError(f"duplicate package coordinates in input: {coord}")
        primary_names.add(info["pkgname"])

        cur_recipe = recipe_map.get(info["pkgname"])
        live_meta = cf_meta.get(coord)
        live_pkg = cf_pkgs.get(coord)
        live_sha = str(live_meta["sha256"]).lower() if live_meta and "sha256" in live_meta else (live_pkg[0]["sha256sum"] if live_pkg else None)
        live_recipe = str(live_meta.get("recipe_sha256")).lower() if live_meta and live_meta.get("recipe_sha256") else None

        if live_sha is not None and live_sha != info["sha256sum"]:
            if (
                reuse_live_on_matching_recipe
                and live_pkg is not None
                and cur_recipe is not None
                and live_recipe is not None
                and cur_recipe == live_recipe
            ):
                # Rolling Arch toolchain produced different binary bytes even though
                # our PKGBUILD/sources/patches did not change: keep exact live bytes.
                print(
                    f"[pacman-build-repo] reusing published {coord[0]}={coord[1]} ({coord[2]}) "
                    f"because recipe digest {cur_recipe[:16]}… is unchanged (preserving pool immutability)",
                    file=sys.stderr,
                )
                l_info, l_bytes, l_sig = live_pkg
                by_coord[coord] = (l_info, l_bytes, l_sig, live_recipe, True)
                continue
            raise RuntimeError(
                f"refusing to overwrite existing published package {coord[0]}={coord[1]} ({coord[2]}) with different bytes: "
                f"published SHA-256={live_sha}, built SHA-256={info['sha256sum']}. "
                f"Bump the package version/pkgrel (e.g. BTOP_ARCH_PKGREL in packages/btop/VERSIONS.env and pkgrel in rootfs/arch/packages/btop/PKGBUILD) before publishing."
            )

        # Preserve existing verified signature when bytes are identical (e.g. renewal).
        existing_sig = live_pkg[2] if (live_pkg is not None and live_pkg[0]["sha256sum"] == info["sha256sum"]) else None
        by_coord[coord] = (info, pkg_bytes, existing_sig, cur_recipe or live_recipe, True)

    # Merge carried-forward packages (older published versions or packages not rebuilt in this run).
    for coord, (l_info, l_bytes, l_sig) in cf_pkgs.items():
        if coord in by_coord:
            continue
        live_recipe = str(cf_meta[coord].get("recipe_sha256")).lower() if coord in cf_meta and cf_meta[coord].get("recipe_sha256") else None
        by_coord[coord] = (l_info, l_bytes, l_sig, live_recipe, False)

    # Enforce module-tree identity across same-release versioned kernel packages, including
    # previously pruned releases retained in signed kernel_module_history: changing kernel
    # modules without bumping kernel_release would break rollback compatibility.
    kernel_mod_hashes: dict[tuple[str, str], tuple[str, str]] = dict(cf_kernel_history)
    for (pkgname, pkgver, pkg_arch), (info, _raw, _sig, _rec, _is_primary) in sorted(by_coord.items()):
        if not info.get("is_versioned_kernel"):
            continue
        if pkg_arch != arch:
            raise RuntimeError(
                f"refusing to publish versioned kernel package {pkgname}={pkgver} with arch {pkg_arch!r} "
                f"(expected repository arch {arch!r})"
            )
        msha = str(info.get("modules_sha256") or "")
        if not _SHA256_HEX_RE.match(msha):
            raise RuntimeError(
                f"refusing to publish versioned kernel package {pkgname}={pkgver} ({pkg_arch}) "
                f"without a verified module-tree SHA-256"
            )
        kkey = (pkgname, pkg_arch)
        prev = kernel_mod_hashes.get(kkey)
        if prev is not None and prev[0] != msha:
            raise RuntimeError(
                f"refusing to publish same-release kernel package {pkgname} ({pkg_arch}) with modified module tree "
                f"({prev[1]}={prev[0][:16]}... vs {pkgver}={msha[:16]}...); changed kernel modules require a distinct kernel_release"
            )
        if prev is None:
            kernel_mod_hashes[kkey] = (msha, pkgver)

    # Prune superseded versioned kernel packages across each headless-phone-kernel-<device> family.
    pruned_kernels = _prune_old_kernel_versions(by_coord, max_kernel_versions=max_kernel_versions)

    # Group by pkgname and pick highest alpm_vercmp version as active; keep up to retain_prior_versions archived.
    by_name: dict[str, list[tuple[tuple[str, str, str], dict[str, Any], bytes, bytes | None, str | None, bool]]] = {}
    for coord, (info, raw_bytes, sig_bytes, rec_sha, is_primary) in by_coord.items():
        by_name.setdefault(info["pkgname"], []).append((coord, info, raw_bytes, sig_bytes, rec_sha, is_primary))

    active_entries: list[tuple[dict[str, Any], str | None]] = []
    active_manifest: list[dict[str, Any]] = []
    archived_infos: list[dict[str, Any]] = []
    archived_manifest: list[dict[str, Any]] = []

    def _cmp_items(
        x: tuple[tuple[str, str, str], dict[str, Any], bytes, bytes | None, str | None, bool],
        y: tuple[tuple[str, str, str], dict[str, Any], bytes, bytes | None, str | None, bool],
    ) -> int:
        return alpm_vercmp(x[1]["pkgver"], y[1]["pkgver"])

    for pkgname in sorted(by_name):
        versions = sorted(by_name[pkgname], key=functools.cmp_to_key(_cmp_items), reverse=True)
        # Fail closed if a primary build input is older than the already-published active version.
        if pkgname in primary_names and not versions[0][5]:
            raise RuntimeError(
                f"refusing to publish downgraded package {pkgname}: live active version {versions[0][1]['pkgver']} "
                f"is newer than primary build input"
            )
        selected = versions[: 1 + max(retain_prior_versions, 0)]
        for idx, (_coord, info, raw_bytes, existing_sig, rec_sha, is_primary) in enumerate(selected):
            dest_pkg = arch_dir / info["filename"]
            dest_pkg.write_bytes(raw_bytes)
            pgpsig_b64: str | None = None
            if sign:
                assert pub_bytes is not None and pub_fpr is not None
                if existing_sig is not None:
                    sig_bytes = existing_sig
                    dest_pkg.with_name(dest_pkg.name + ".sig").write_bytes(sig_bytes)
                else:
                    sig_bytes = sign_detached_binary(
                        dest_pkg,
                        gpg_key_id=gpg_key_id or pub_fpr,
                        gpg_homedir=gpg_homedir,
                    )
                    verify_detached_signature(raw_bytes, sig_bytes, pub_bytes, expected_fpr=pub_fpr, label=info["filename"])
                pgpsig_b64 = base64.b64encode(sig_bytes).decode("ascii")

            manifest_entry: dict[str, Any] = {
                "pkgname": info["pkgname"],
                "pkgver": info["pkgver"],
                "arch": info["arch"],
                "filename": info["filename"],
                "size": info["csize"],
                "sha256": info["sha256sum"],
            }
            if rec_sha:
                manifest_entry["recipe_sha256"] = rec_sha

            if idx == 0:
                active_entries.append((info, pgpsig_b64))
                active_manifest.append(manifest_entry)
            else:
                archived_infos.append(info)
                archived_manifest.append(manifest_entry)

    # Write deterministic .db.tar.gz + .db (symlink-free regular copy) and .files.tar.gz + .files.
    db_bytes = build_db_tar_gz(active_entries, include_files=False)
    files_bytes = build_db_tar_gz(active_entries, include_files=True)

    db_gz_path = arch_dir / f"{repo_name}.db.tar.gz"
    db_short_path = arch_dir / f"{repo_name}.db"
    files_gz_path = arch_dir / f"{repo_name}.files.tar.gz"
    files_short_path = arch_dir / f"{repo_name}.files"
    db_gz_path.write_bytes(db_bytes)
    db_short_path.write_bytes(db_bytes)
    files_gz_path.write_bytes(files_bytes)
    files_short_path.write_bytes(files_bytes)

    manifest_doc = {
        "schema_version": 1,
        "repo_name": repo_name,
        "arch": arch,
        "active": active_manifest,
        "archived": archived_manifest,
        "kernel_module_history": {
            f"{pkgname}|{pkg_arch}": {"modules_sha256": msha, "pkgver": pver}
            for (pkgname, pkg_arch), (msha, pver) in sorted(kernel_mod_hashes.items())
        },
    }
    manifest_path = arch_dir / "repo-manifest.json"
    manifest_bytes = (json.dumps(manifest_doc, indent=2, sort_keys=False) + "\n").encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)

    copied_key_name: str | None = None
    if pub_bytes is not None:
        copied_key_name = "headless-phone.asc"
        (output_dir / copied_key_name).write_bytes(pub_bytes)

    by_hash_dir = arch_dir / "by-hash" / "SHA256"
    by_hash_dir.mkdir(parents=True, exist_ok=True)
    (by_hash_dir / hashlib.sha256(db_bytes).hexdigest()).write_bytes(db_bytes)
    (by_hash_dir / hashlib.sha256(manifest_bytes).hexdigest()).write_bytes(manifest_bytes)

    if sign:
        assert pub_bytes is not None and pub_fpr is not None
        db_sig_bytes: bytes | None = None
        for gz_path, short_path in ((db_gz_path, db_short_path), (files_gz_path, files_short_path)):
            sig_bytes = sign_detached_binary(
                gz_path,
                gpg_key_id=gpg_key_id or pub_fpr,
                gpg_homedir=gpg_homedir,
            )
            verify_detached_signature(gz_path.read_bytes(), sig_bytes, pub_bytes, expected_fpr=pub_fpr, label=gz_path.name)
            short_path.with_name(short_path.name + ".sig").write_bytes(sig_bytes)
            if short_path == db_short_path:
                db_sig_bytes = sig_bytes

        m_sig = sign_detached_binary(
            manifest_path,
            gpg_key_id=gpg_key_id or pub_fpr,
            gpg_homedir=gpg_homedir,
        )
        verify_detached_signature(manifest_bytes, m_sig, pub_bytes, expected_fpr=pub_fpr, label="repo-manifest.json")

        assert db_sig_bytes is not None
        (by_hash_dir / hashlib.sha256(db_sig_bytes).hexdigest()).write_bytes(db_sig_bytes)
        (by_hash_dir / hashlib.sha256(m_sig).hexdigest()).write_bytes(m_sig)

        snapshot_doc = {
            "schema_version": 1,
            "repo_name": repo_name,
            "arch": arch,
            "db_sha256": hashlib.sha256(db_bytes).hexdigest(),
            "db_size": len(db_bytes),
            "db_sig_sha256": hashlib.sha256(db_sig_bytes).hexdigest(),
            "db_sig_size": len(db_sig_bytes),
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "manifest_size": len(manifest_bytes),
            "manifest_sig_sha256": hashlib.sha256(m_sig).hexdigest(),
            "manifest_sig_size": len(m_sig),
        }
        inrel_bytes = sign_clearsigned_text(
            json.dumps(snapshot_doc, indent=2, sort_keys=True) + "\n",
            gpg_key_id=gpg_key_id or pub_fpr,
            gpg_homedir=gpg_homedir,
            label="InRelease",
        )
        verify_and_extract_inrelease(
            inrel_bytes,
            pub_bytes,
            expected_fpr=pub_fpr,
            repo_name=repo_name,
            arch=arch,
        )
        (arch_dir / "InRelease").write_bytes(inrel_bytes)

    html_doc = render_index_html(
        repo_url=repo_url,
        repo_name=repo_name,
        arch=arch,
        active_packages=[info for info, _ in active_entries],
        archived_packages=archived_infos,
        key_filename=copied_key_name,
        key_fingerprint=pub_fpr,
    )
    (output_dir / "index.html").write_text(html_doc, encoding="utf-8", newline="\n")

    return {
        "output_dir": str(output_dir),
        "repo_name": repo_name,
        "arch": arch,
        "active_count": len(active_entries),
        "archived_count": len(archived_infos),
        "signed": sign,
        "key_fingerprint": pub_fpr,
        "active": active_manifest,
        "archived": archived_manifest,
        "pruned_kernel_packages": pruned_kernels,
        "db_sha256": hashlib.sha256(db_bytes).hexdigest(),
    }


def _parse_recipe_digest_args(items: list[str], files: list[pathlib.Path], *, strict: bool = True) -> dict[str, str]:
    _ = strict
    return repo_common.parse_recipe_digest_args(items, files, safe_token_re=_SAFE_TOKEN_RE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build, fetch-verify, and GPG-sign the headless-phone static Pacman repository."
    )
    parser.add_argument(
        "--compute-recipe-digest",
        nargs="+",
        type=pathlib.Path,
        default=None,
        help="Compute canonical LF-normalized SHA-256 over the listed recipe files and print it",
    )
    parser.add_argument(
        "--fetch-live-url",
        default=None,
        help="Fail-closed authenticated fetch of a live published Pacman repo URL into --output-dir",
    )
    parser.add_argument(
        "--recover-from-inrelease",
        action="store_true",
        help="With --fetch-live-url, recover torn Phase-3 metadata from signed InRelease + immutable by-hash blobs (for publisher jobs)",
    )
    parser.add_argument(
        "--package",
        action="append",
        default=[],
        help="With --fetch-live-url, selectively fetch & verify only named active package(s) and skip archived history",
    )
    parser.add_argument(
        "--require-recipe-digest",
        action="append",
        default=[],
        help="With --fetch-live-url --package, only download a package if signed repo-manifest.json matches pkgname=sha256",
    )
    parser.add_argument(
        "--verify-local-dir",
        type=pathlib.Path,
        default=None,
        help="Fail-closed offline cryptographic audit of a staged Pacman repository directory",
    )
    parser.add_argument("--pkg", action="append", default=[], help="Path to an Arch .pkg.tar.* package (repeatable)")
    parser.add_argument("--pkg-dir", type=pathlib.Path, default=None, help="Directory to scan recursively for *.pkg.tar.*")
    parser.add_argument("--output-dir", type=pathlib.Path, default=None, help="Output directory")
    parser.add_argument("--repo-name", default="headless-phone", help="Pacman repository name (default: headless-phone)")
    parser.add_argument("--arch", default="aarch64", help="Target Arch architecture (default: aarch64)")
    parser.add_argument(
        "--repo-url",
        default="https://repo.headless-phone.funnyhat.club/pacman",
        help="Public repository base URL rendered in index.html",
    )
    parser.add_argument("--public-key", type=pathlib.Path, default=None, help="Public-only GPG key (.asc)")
    parser.add_argument("--gpg-key-id", default=None, help="Expected GPG key ID / fingerprint to sign with")
    parser.add_argument("--gpg-homedir", type=pathlib.Path, default=None, help="Optional GNUPGHOME directory")
    parser.add_argument("--carry-forward-dir", type=pathlib.Path, default=None, help="Verified previous repo snapshot")
    parser.add_argument("--recipe-digest", action="append", default=[], help="Recipe digest as pkgname=sha256 (repeatable)")
    parser.add_argument("--recipe-digest-file", action="append", type=pathlib.Path, default=[], help="File of pkgname=sha256 lines")
    parser.add_argument(
        "--reuse-live-on-matching-recipe",
        action="store_true",
        help="Reuse live signed package bytes when version+recipe_sha256 match despite rolling-toolchain diffs",
    )
    parser.add_argument(
        "--retain-prior-versions",
        type=int,
        default=4,
        help="Number of prior package versions per pkgname to keep on disk (default: 4)",
    )
    parser.add_argument(
        "--max-kernel-versions",
        type=int,
        default=0,
        help="Maximum versioned headless-phone-kernel-* versions to retain per device family (0 = unlimited)",
    )
    parser.add_argument("--unsigned", action="store_true", help="Skip GPG signing (for dry-run/local tests)")
    args = parser.parse_args(argv)

    if args.compute_recipe_digest:
        print(compute_recipe_digest(args.compute_recipe_digest))
        return 0

    if args.verify_local_dir:
        if args.public_key is None:
            parser.error("--public-key is required with --verify-local-dir")
        res = verify_local_repo(
            repo_dir=args.verify_local_dir,
            public_key=args.public_key,
            repo_name=args.repo_name,
            arch=args.arch,
        )
        print(
            f"[pacman-verify-local] verified {res['repo_dir']} "
            f"(repo={res['repo_name']}, arch={res['arch']}, active={res['active_count']}, "
            f"archived={res['archived_count']}, key={res['key_fingerprint']})"
        )
        return 0

    if args.fetch_live_url:
        if args.public_key is None or args.output_dir is None:
            parser.error("--public-key and --output-dir are required with --fetch-live-url")
        only_pkgs = {p.strip() for p in args.package if p.strip()} or None
        req_recipes = (
            _parse_recipe_digest_args(args.require_recipe_digest, [], strict=True)
            if args.require_recipe_digest
            else None
        )
        res = fetch_verified_live_repo(
            repo_url=args.fetch_live_url,
            public_key=args.public_key,
            dest_dir=args.output_dir,
            repo_name=args.repo_name,
            arch=args.arch,
            allow_inrelease_recovery=args.recover_from_inrelease,
            only_packages=only_pkgs,
            require_recipe_digests=req_recipes,
        )
        print(
            f"[pacman-fetch-live] verified {res['repo_url']} "
            f"(repo={res['repo_name']}, arch={res['arch']}, active={len(res['active'])}, "
            f"archived={len(res['archived'])}, key={res['key_fingerprint']})"
        )
        return 0

    if args.output_dir is None:
        parser.error("--output-dir is required")

    pkgs = [pathlib.Path(p) for p in args.pkg]
    if args.pkg_dir is not None:
        for p in sorted(args.pkg_dir.rglob("*.pkg.tar*")):
            if p.is_file() and not p.name.endswith(".sig"):
                pkgs.append(p)
    if not pkgs:
        parser.error("provide at least one --pkg or --pkg-dir containing .pkg.tar.* files")

    recipe_digests = _parse_recipe_digest_args(args.recipe_digest, args.recipe_digest_file)

    res = build_repo(
        pkg_paths=pkgs,
        output_dir=args.output_dir,
        repo_name=args.repo_name,
        arch=args.arch,
        repo_url=args.repo_url,
        public_key=args.public_key,
        gpg_key_id=args.gpg_key_id,
        gpg_homedir=args.gpg_homedir,
        carry_forward_dir=args.carry_forward_dir,
        recipe_digests=recipe_digests,
        reuse_live_on_matching_recipe=args.reuse_live_on_matching_recipe,
        retain_prior_versions=args.retain_prior_versions,
        max_kernel_versions=args.max_kernel_versions,
        sign=not args.unsigned,
    )
    print(
        f"[pacman-build-repo] built {res['output_dir']} "
        f"(repo={res['repo_name']}, arch={res['arch']}, active={res['active_count']}, "
        f"archived={res['archived_count']}, signed={res['signed']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
