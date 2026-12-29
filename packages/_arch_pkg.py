#!/usr/bin/env python3
"""Zero-dependency Arch Linux `.pkg.tar.zst` package builder & version sanitizer.

Produces bit-for-bit reproducible, `makepkg`-compatible `.pkg.tar.zst` archives
with valid `.PKGINFO`, gzipped `#mtree` `.MTREE`, and optional `.INSTALL` on any
Linux x86_64 or arm64 host (requiring only Python 3.11+ stdlib and `zstd`).

Enforces strict Arch Linux ARM FHS invariants (fail-closed):
  - Zero `/usr/sbin/` or `/usr/local/` paths (Arch links `/usr/sbin -> bin`)
  - Zero top-level `/bin/`, `/sbin/`, `/lib/`, `/lib64/`, `/var/run/`, `/var/lock/`
  - Valid Arch `pkgver` (no hyphens/colons/tildes) and `pkgrel`

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tarfile

_SAFE_PKGNAME_RE = re.compile(r"^[a-z0-9][a-z0-9@._+-]*$")
_SAFE_ARCH_RE = re.compile(r"^(?:any|aarch64)$")
_SAFE_PKGVER_RE = re.compile(r"^[0-9][A-Za-z0-9._]*$")
_SAFE_PKGREL_RE = re.compile(r"^[1-9][0-9]*(?:\.[0-9]+)?$")
_SPLIT_PKGREL_RE = re.compile(r"^([^-]+)-([1-9][0-9]*(?:\.[0-9]+)?)$")

_FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "usr/sbin",
    "usr/local",
    "bin",
    "sbin",
    "lib",
    "lib64",
    "var/run",
    "var/lock",
)


def sanitize_arch_version(raw_version: str, pkgrel_override: str | None = None) -> tuple[str, str]:
    """Convert a version string (including Debian `~git` dev tags) into `(pkgver, pkgrel)`.

    Examples:
      - `0.7.0` -> `("0.7.0", "1")`
      - `0.7.0~git202612261855.5777635` -> `("0.7.0git202612261855.5777635", "1")` (< `0.7.0-1`)
      - `0.7.0-2` -> `("0.7.0", "2")`
      - `0.7.0-rc1` -> `("0.7.0rc1", "1")` (< `0.7.0-1`)
    """
    ver = raw_version.strip()
    if not ver:
        raise ValueError("version must not be empty")
    if ":" in ver:
        raise ValueError(f"epoch colons are not supported in --version: {raw_version!r}")

    pkgrel = "1"
    if pkgrel_override is not None and pkgrel_override.strip() != "":
        pkgrel = pkgrel_override.strip()
        if not _SAFE_PKGREL_RE.fullmatch(pkgrel):
            raise ValueError(f"invalid --pkgrel {pkgrel!r}")
    else:
        m = _SPLIT_PKGREL_RE.fullmatch(ver)
        if m:
            ver, pkgrel = m.group(1), m.group(2)

    # Remove Debian pre-release tilde so `0.7.0~git...` -> `0.7.0git...` (which sorts
    # strictly below `0.7.0` under libalpm's vercmp alpha-after-digit rule).
    ver = ver.replace("~", "")
    # Pre-release hyphen before alpha (`0.7.0-rc1`) collapses to `0.7.0rc1` (< `0.7.0`);
    # any other hyphen or `+` converts to `.` so Arch pkgver stays hyphen-free.
    ver = re.sub(r"-([A-Za-z])", r"\1", ver)
    ver = re.sub(r"[-+]+", ".", ver)
    ver = re.sub(r"\.{2,}", ".", ver).strip(".")

    if not _SAFE_PKGVER_RE.fullmatch(ver):
        raise ValueError(f"invalid sanitized Arch pkgver {ver!r} (from {raw_version!r})")
    return ver, pkgrel


def _mtree_escape(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in ("\\", "#", " ") or code < 0x20 or code >= 0x7F:
            out.append(f"\\{code:03o}")
        else:
            out.append(ch)
    return "".join(out)


def _check_arch_fhs_path(rel_posix: str) -> None:
    if not rel_posix or rel_posix.startswith("/") or rel_posix.startswith("./"):
        raise ValueError(f"invalid relative package path: {rel_posix!r}")
    if "/" not in rel_posix and rel_posix.startswith("."):
        raise ValueError(f"unexpected root dotfile inside payload: {rel_posix!r}")
    for forbidden in _FORBIDDEN_PREFIXES:
        if rel_posix == forbidden or rel_posix.startswith(forbidden + "/"):
            raise ValueError(
                f"Arch FHS violation: forbidden path '{rel_posix}' inside package payload "
                f"(must not contain /{forbidden})"
            )


def _compress_gzip_deterministic(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()


def build_arch_package(
    *,
    pkg_root: pathlib.Path,
    out_dir: pathlib.Path,
    pkgname: str,
    pkgbase: str,
    pkgver: str,
    pkgrel: str,
    arch: str,
    pkgdesc: str,
    url: str,
    packager: str,
    builddate: int,
    licenses: list[str],
    depends: list[str],
    optdepends: list[str],
    provides: list[str],
    conflicts: list[str],
    replaces: list[str],
    backups: list[str],
    install_script: pathlib.Path | None = None,
) -> pathlib.Path:
    if not _SAFE_PKGNAME_RE.fullmatch(pkgname):
        raise ValueError(f"invalid pkgname: {pkgname!r}")
    if not _SAFE_PKGNAME_RE.fullmatch(pkgbase):
        raise ValueError(f"invalid pkgbase: {pkgbase!r}")
    if not _SAFE_PKGVER_RE.fullmatch(pkgver):
        raise ValueError(f"invalid pkgver: {pkgver!r}")
    if not _SAFE_PKGREL_RE.fullmatch(pkgrel):
        raise ValueError(f"invalid pkgrel: {pkgrel!r}")
    if not _SAFE_ARCH_RE.fullmatch(arch):
        raise ValueError(f"invalid arch: {arch!r}")
    if not pkg_root.is_dir():
        raise FileNotFoundError(f"package root directory not found: {pkg_root}")

    zstd = shutil.which("zstd")
    if not zstd:
        raise RuntimeError("zstd binary is required to build .pkg.tar.zst packages")

    zstd_level_raw = os.environ.get("HEADLESS_ZSTD_LEVEL", "19").strip() or "19"
    if not (zstd_level_raw.isascii() and zstd_level_raw.isdigit()) or not (1 <= int(zstd_level_raw) <= 19):
        raise ValueError(f"invalid HEADLESS_ZSTD_LEVEL: {zstd_level_raw!r} (expected integer 1..19)")
    zstd_level = str(int(zstd_level_raw))
    zstd_threads_raw = os.environ.get("HEADLESS_ZSTD_THREADS", "0").strip() or "0"
    if not (zstd_threads_raw.isascii() and zstd_threads_raw.isdigit()):
        raise ValueError(f"invalid HEADLESS_ZSTD_THREADS: {zstd_threads_raw!r} (expected non-negative integer)")
    zstd_threads = str(int(zstd_threads_raw))

    # Collect & validate all payload entries in deterministic POSIX lexicographic order.
    entries: list[tuple[str, pathlib.Path, os.stat_result]] = []
    for root, dirs, files in os.walk(pkg_root, topdown=True, followlinks=False):
        dirs.sort()
        files.sort()
        root_p = pathlib.Path(root)
        for d in dirs:
            dp = root_p / d
            rel = dp.relative_to(pkg_root).as_posix()
            _check_arch_fhs_path(rel)
            entries.append((rel, dp, os.lstat(dp)))
        for f in files:
            fp = root_p / f
            rel = fp.relative_to(pkg_root).as_posix()
            _check_arch_fhs_path(rel)
            entries.append((rel, fp, os.lstat(fp)))
    entries.sort(key=lambda item: item[0])

    clean_backups: list[str] = []
    payload_file_set = {rel for rel, _p, st in entries if stat.S_ISREG(st.st_mode)}
    for b in backups:
        nb = b.lstrip("/")
        _check_arch_fhs_path(nb)
        if nb not in payload_file_set:
            raise ValueError(f"backup entry '{nb}' does not match any regular file in package payload")
        if nb not in clean_backups:
            clean_backups.append(nb)

    total_isize = 0
    for _rel, path, st in entries:
        if stat.S_ISREG(st.st_mode):
            total_isize += st.st_size
        elif stat.S_ISLNK(st.st_mode):
            total_isize += len(os.readlink(path).encode("utf-8"))

    full_ver = f"{pkgver}-{pkgrel}"
    pkginfo_lines: list[str] = [
        "# Generated by headless-phone packages/_arch_pkg.py",
        f"pkgname = {pkgname}",
        f"pkgbase = {pkgbase}",
        f"pkgver = {full_ver}",
        f"pkgdesc = {pkgdesc}",
        f"url = {url}",
        f"builddate = {builddate}",
        f"packager = {packager}",
        f"size = {total_isize}",
        f"arch = {arch}",
    ]
    for lic in licenses:
        pkginfo_lines.append(f"license = {lic}")
    for rep in replaces:
        pkginfo_lines.append(f"replaces = {rep}")
    for conf in conflicts:
        pkginfo_lines.append(f"conflict = {conf}")
    for prov in provides:
        pkginfo_lines.append(f"provides = {prov}")
    for b in sorted(clean_backups):
        pkginfo_lines.append(f"backup = {b}")
    for dep in depends:
        pkginfo_lines.append(f"depend = {dep}")
    for opt in optdepends:
        pkginfo_lines.append(f"optdepend = {opt}")
    pkginfo_bytes = ("\n".join(pkginfo_lines) + "\n").encode("utf-8")

    install_bytes: bytes | None = None
    if install_script is not None:
        if not install_script.is_file():
            raise FileNotFoundError(f"install script not found: {install_script}")
        install_bytes = install_script.read_bytes().replace(b"\r\n", b"\n")

    # Build makepkg-compatible gzipped .MTREE covering metadata + all payload entries.
    mtree_lines: list[str] = [
        "#mtree",
        "/set type=file uid=0 gid=0 mode=644",
    ]

    def _mtree_file_line(rel_name: str, data: bytes, mode_int: int) -> str:
        md5 = hashlib.md5(data).hexdigest()
        sha256 = hashlib.sha256(data).hexdigest()
        mode_part = f" mode={mode_int:o}" if mode_int != 0o644 else ""
        return (
            f"./{_mtree_escape(rel_name)} time={builddate}.0{mode_part} "
            f"size={len(data)} md5digest={md5} sha256digest={sha256}"
        )

    mtree_lines.append(_mtree_file_line(".PKGINFO", pkginfo_bytes, 0o644))
    if install_bytes is not None:
        mtree_lines.append(_mtree_file_line(".INSTALL", install_bytes, 0o644))

    file_data_cache: dict[str, bytes] = {}
    for rel, path, st in entries:
        mode_bits = stat.S_IMODE(st.st_mode)
        if stat.S_ISDIR(st.st_mode):
            mtree_lines.append(f"./{_mtree_escape(rel)} time={builddate}.0 mode={mode_bits:o} type=dir")
        elif stat.S_ISLNK(st.st_mode):
            target = os.readlink(path)
            mtree_lines.append(
                f"./{_mtree_escape(rel)} time={builddate}.0 mode=777 type=link link={_mtree_escape(target)}"
            )
        elif stat.S_ISREG(st.st_mode):
            data = path.read_bytes()
            file_data_cache[rel] = data
            mtree_lines.append(_mtree_file_line(rel, data, mode_bits))
        else:
            raise ValueError(f"unsupported special file in package payload: {rel}")

    mtree_bytes = _compress_gzip_deterministic(("\n".join(mtree_lines) + "\n").encode("utf-8"))

    # Pack PAX tar with metadata dotfiles first (required by libalpm), then sorted payload.
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        def _add_meta(name: str, data: bytes) -> None:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = 0o644
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mtime = builddate
            tf.addfile(ti, io.BytesIO(data))

        _add_meta(".PKGINFO", pkginfo_bytes)
        _add_meta(".MTREE", mtree_bytes)
        if install_bytes is not None:
            _add_meta(".INSTALL", install_bytes)

        for rel, path, st in entries:
            ti = tarfile.TarInfo(name=rel)
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mtime = builddate
            if stat.S_ISDIR(st.st_mode):
                ti.type = tarfile.DIRTYPE
                ti.mode = stat.S_IMODE(st.st_mode)
                tf.addfile(ti)
            elif stat.S_ISLNK(st.st_mode):
                ti.type = tarfile.SYMTYPE
                ti.mode = 0o777
                ti.linkname = os.readlink(path)
                tf.addfile(ti)
            elif stat.S_ISREG(st.st_mode):
                data = file_data_cache[rel]
                ti.type = tarfile.REGTYPE
                ti.mode = stat.S_IMODE(st.st_mode)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))

    out_dir.mkdir(parents=True, exist_ok=True)
    pkg_filename = f"{pkgname}-{full_ver}-{arch}.pkg.tar.zst"
    out_path = out_dir / pkg_filename
    tmp_path = out_dir / f".{pkg_filename}.{os.getpid()}.tmp"
    try:
        proc = subprocess.run(
            [zstd, "-q", f"-{zstd_level}", f"-T{zstd_threads}", "-f", "-o", str(tmp_path)],
            input=tar_buf.getvalue(),
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"zstd compression failed (rc={proc.returncode}): {err}")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or sanitize versions for Arch .pkg.tar.zst packages.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("sanitize-version", help="Print sanitized '<pkgver> <pkgrel>' for Arch")
    p_ver.add_argument("version")
    p_ver.add_argument("--pkgrel", default=None)

    p_pack = sub.add_parser("pack", help="Pack a staged Arch FHS tree into .pkg.tar.zst")
    p_pack.add_argument("--pkg-root", type=pathlib.Path, required=True)
    p_pack.add_argument("--out-dir", type=pathlib.Path, required=True)
    p_pack.add_argument("--pkgname", required=True)
    p_pack.add_argument("--pkgbase", default="")
    p_pack.add_argument("--pkgver", required=True)
    p_pack.add_argument("--pkgrel", default="1")
    p_pack.add_argument("--arch", required=True, choices=("any", "aarch64"))
    p_pack.add_argument("--pkgdesc", required=True)
    p_pack.add_argument("--url", default="https://github.com/dbech/headless-phone")
    p_pack.add_argument("--packager", default="headless-phone <apt@headless-phone.funnyhat.club>")
    p_pack.add_argument("--builddate", type=int, required=True)
    p_pack.add_argument("--license", action="append", default=[])
    p_pack.add_argument("--depend", action="append", default=[])
    p_pack.add_argument("--optdepend", action="append", default=[])
    p_pack.add_argument("--provides", action="append", default=[])
    p_pack.add_argument("--conflict", action="append", default=[])
    p_pack.add_argument("--replaces", action="append", default=[])
    p_pack.add_argument("--backup", action="append", default=[])
    p_pack.add_argument("--install-script", type=pathlib.Path, default=None)

    args = parser.parse_args(argv)
    if args.cmd == "sanitize-version":
        pv, pr = sanitize_arch_version(args.version, args.pkgrel)
        print(f"{pv} {pr}")
        return 0

    out_path = build_arch_package(
        pkg_root=args.pkg_root,
        out_dir=args.out_dir,
        pkgname=args.pkgname,
        pkgbase=args.pkgbase or args.pkgname,
        pkgver=args.pkgver,
        pkgrel=args.pkgrel,
        arch=args.arch,
        pkgdesc=args.pkgdesc,
        url=args.url,
        packager=args.packager,
        builddate=args.builddate,
        licenses=args.license or ["AGPL-3.0-only"],
        depends=args.depend,
        optdepends=args.optdepend,
        provides=args.provides,
        conflicts=args.conflict,
        replaces=args.replaces,
        backups=args.backup,
        install_script=args.install_script,
    )
    print(str(out_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
