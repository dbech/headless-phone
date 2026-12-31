#!/usr/bin/env python3
"""Host flasher for headless-phone (Windows + Linux).

Flashes a matched boot image set across Android Boot Header v2/v3/v4 layouts
(boot.img, optional init_boot.img, optional vendor_boot.img, optional
vendor_kernel_boot.img, optional dtbo.img) to an A/B slot (`a`/`b`) or a
non-A/B device (`none`), supports non-destructive shell-only RAM boot
(`--ram-boot` via `fastboot boot`), and optionally flashes a Debian rootfs image
to `userdata` with verified flash-time cloud-init NoCloud provisioning seed
injection.

Before executing any mutating fastboot command, preflights one pinned serial
against live `fastboot getvar all` (verifying unlock state, product match,
A/B vs non-A/B slot scheme, partition existence, and image payload sizes).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

_OVERLAY_LIB_DIR = str(Path(__file__).resolve().parent.parent / "rootfs" / "overlay" / "usr" / "local" / "lib")
if _OVERLAY_LIB_DIR not in sys.path:
    sys.path.insert(0, _OVERLAY_LIB_DIR)

import headless_bootimg as _bootimg  # noqa: E402
from mkconfig import DEFAULT_DISTRO, DISTROS, LEGACY_FACTORY_USER, USERNAME_RE, build_seed, load_yaml_config, write_seed_dir  # noqa: E402
from triage import (
    _parse_int_size,
    classify_fastboot_layout,
    find_platform_tool,
    list_fastboot_devices,
    parse_boot_image_stream,
    parse_fastboot_getvar,
    verify_dtb_and_overlays,
)
from verify_device_profiles import parse_env_file

SEED_EXT4_DIR = "/var/lib/cloud/seed/nocloud"
ALLOWED_BOOT_PARTITIONS = ("boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo")
SPARSE_HEADER_MAGIC = 0xED26FF3A
MAX_INITRAMFS_DECOMPRESSED = _bootimg.MAX_INITRAMFS_DECOMPRESSED
REPO_RECOVERY_INIT_PATH = Path(__file__).resolve().parent.parent / "initramfs" / "init"


def find_fastboot() -> str:
    hit = find_platform_tool("fastboot")
    if hit:
        return hit
    raise SystemExit("ERROR: fastboot not found on PATH or Android SDK platform-tools")


def run_cmd(cmd: list[str], dry_run: bool = False) -> None:
    print("+", " ".join(cmd))
    if dry_run:
        return
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise SystemExit(f"ERROR: command failed with exit code {res.returncode}")


def run_fb(fastboot: str, serial: str | None, args: list[str], dry_run: bool) -> None:
    cmd = [fastboot]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    run_cmd(cmd, dry_run=dry_run)


def to_wsl_path(p: Path) -> str:
    res = subprocess.run(
        ["wsl", "wslpath", "-a", p.resolve().as_posix()],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return res.stdout.strip()


def run_debugfs(is_win: bool, args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = (["wsl", "debugfs"] if is_win else ["debugfs"]) + args
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)


EXT4_SUPER_MAGIC = 0xEF53
EXT4_EXTENTS_FL = 0x80000
EXT4_EXT_MAGIC = 0xF30A
S_IFMT = 0xF000
S_IFDIR = 0x4000
S_IFREG = 0x8000
SPARSE_CHUNK_RAW = 0xCAC1
SPARSE_CHUNK_FILL = 0xCAC2
SPARSE_CHUNK_DONT_CARE = 0xCAC3
SPARSE_CHUNK_CRC32 = 0xCAC4

_COMPRESSED_MAGICS: tuple[tuple[bytes, str], ...] = (
    (b"\x28\xb5\x2f\xfd", "Zstandard (.zst)"),
    (b"\x1f\x8b", "gzip (.gz)"),
    (b"\xfd7zXZ\x00", "XZ (.xz)"),
    (b"BZh", "bzip2 (.bz2)"),
    (b"PK\x03\x04", "ZIP (.zip)"),
    (b"PK\x05\x06", "ZIP (.zip)"),
    (b"\x04\x22\x4d\x18", "LZ4 (.lz4)"),
)
_COMPRESSED_SUFFIXES = frozenset({".zst", ".gz", ".xz", ".bz2", ".zip", ".lz4", ".tar", ".tgz"})


def _lookup_ext4_path_from_reader(
    read_at: Any,
    logical_size: int,
    abs_path: str,
    *,
    max_bytes: int = 256,
) -> tuple[str, bytes | None]:
    """Read a small regular file from an ext4 image, distinguishing absent vs invalid/oversized/unreadable."""
    parts = [p for p in abs_path.split("/") if p]
    if not parts or logical_size < 2048:
        return ("unreadable", None)
    sb = read_at(1024, 1024)
    if not sb or len(sb) < 1024:
        return ("unreadable", None)
    if struct.unpack_from("<H", sb, 0x38)[0] != EXT4_SUPER_MAGIC:
        return ("unreadable", None)
    log_blk = struct.unpack_from("<I", sb, 0x18)[0]
    if log_blk > 6:
        return ("unreadable", None)
    blk_size = 1024 << log_blk
    inodes_per_group = struct.unpack_from("<I", sb, 0x28)[0]
    if inodes_per_group == 0:
        return ("unreadable", None)
    rev_level = struct.unpack_from("<I", sb, 0x4C)[0]
    inode_size = struct.unpack_from("<H", sb, 0x58)[0] if rev_level >= 1 else 128
    if inode_size < 128 or inode_size > blk_size:
        return ("unreadable", None)
    feature_incompat = struct.unpack_from("<I", sb, 0x60)[0]
    raw_desc_size = struct.unpack_from("<H", sb, 0xFE)[0] if (feature_incompat & 0x80) else 32
    desc_size = raw_desc_size if raw_desc_size >= 32 else 32
    gdt_off = 2048 if blk_size == 1024 else blk_size

    def read_inode(ino: int) -> tuple[int, int, int, bytes] | None:
        if ino < 1:
            return None
        group = (ino - 1) // inodes_per_group
        idx = (ino - 1) % inodes_per_group
        gd = read_at(gdt_off + group * desc_size, desc_size)
        if not gd or len(gd) < 32:
            return None
        it_lo = struct.unpack_from("<I", gd, 0x08)[0]
        it_hi = struct.unpack_from("<I", gd, 0x28)[0] if desc_size >= 64 else 0
        it_blk = it_lo | (it_hi << 32)
        raw = read_at(it_blk * blk_size + idx * inode_size, inode_size)
        if not raw or len(raw) < 0x64:
            return None
        mode = struct.unpack_from("<H", raw, 0x00)[0]
        size_lo = struct.unpack_from("<I", raw, 0x04)[0]
        size_hi = struct.unpack_from("<I", raw, 0x6C)[0] if len(raw) >= 0x70 and (mode & S_IFMT) == S_IFREG else 0
        flags = struct.unpack_from("<I", raw, 0x20)[0]
        return mode, size_lo | (size_hi << 32), flags, raw[0x28:0x64]

    def collect_extents(node: bytes, out: list[int], depth_guard: int) -> bool:
        if depth_guard > 6 or len(node) < 12:
            return False
        if struct.unpack_from("<H", node, 0)[0] != EXT4_EXT_MAGIC:
            return False
        entries = struct.unpack_from("<H", node, 2)[0]
        depth = struct.unpack_from("<H", node, 6)[0]
        for i in range(entries):
            off = 12 + i * 12
            if off + 12 > len(node):
                return False
            if depth == 0:
                raw_len = struct.unpack_from("<H", node, off + 4)[0]
                ext_len = raw_len - 32768 if raw_len > 32768 else raw_len
                start_hi = struct.unpack_from("<H", node, off + 6)[0]
                start_lo = struct.unpack_from("<I", node, off + 8)[0]
                start_blk = start_lo | (start_hi << 32)
                for b in range(ext_len):
                    if len(out) >= 256:
                        return False
                    out.append(start_blk + b)
            else:
                leaf_lo = struct.unpack_from("<I", node, off + 4)[0]
                leaf_hi = struct.unpack_from("<H", node, off + 8)[0]
                child = read_at((leaf_lo | (leaf_hi << 32)) * blk_size, blk_size)
                if not child or len(child) != blk_size:
                    return False
                if not collect_extents(child, out, depth_guard + 1):
                    return False
        return True

    def collect_blocks(flags: int, iblock: bytes) -> list[int] | None:
        out: list[int] = []
        if flags & EXT4_EXTENTS_FL:
            if not collect_extents(iblock, out, 0):
                return None
        else:
            for i in range(12):
                blk = struct.unpack_from("<I", iblock, i * 4)[0]
                if blk:
                    out.append(blk)
            # Fail closed if indirect/double-indirect/triple-indirect blocks exist
            if any(struct.unpack_from("<I", iblock, i * 4)[0] for i in range(12, 15)):
                return None
        return out

    cur_ino = 2
    for target_name in parts:
        inode = read_inode(cur_ino)
        if inode is None:
            return ("unreadable", None)
        if (inode[0] & S_IFMT) != S_IFDIR:
            return ("invalid", None)
        blocks = collect_blocks(inode[2], inode[3])
        if blocks is None or (inode[1] > 0 and len(blocks) * blk_size < inode[1]):
            return ("unreadable", None)
        next_ino = 0
        for blk in blocks:
            data = read_at(blk * blk_size, blk_size)
            if not data or len(data) < blk_size:
                return ("unreadable", None)
            pos = 0
            while pos < blk_size:
                if pos + 8 > blk_size:
                    return ("unreadable", None)
                child_ino = struct.unpack_from("<I", data, pos)[0]
                rec_len = struct.unpack_from("<H", data, pos + 4)[0]
                name_len = data[pos + 6]
                if rec_len < 8 or (rec_len & 3) != 0 or pos + rec_len > blk_size:
                    return ("unreadable", None)
                if child_ino != 0:
                    if name_len == 0 or 8 + name_len > rec_len:
                        return ("unreadable", None)
                    name = data[pos + 8 : pos + 8 + name_len].decode("utf-8", errors="replace")
                    if name == target_name:
                        next_ino = child_ino
                        break
                pos += rec_len
            if next_ino != 0:
                break
        if next_ino == 0:
            return ("absent", None)
        cur_ino = next_ino

    leaf = read_inode(cur_ino)
    if leaf is None:
        return ("unreadable", None)
    if (leaf[0] & S_IFMT) != S_IFREG:
        return ("invalid", None)
    fsize = leaf[1]
    if fsize > max_bytes:
        return ("oversized", None)
    if fsize == 0:
        return ("ok", b"")
    leaf_blocks = collect_blocks(leaf[2], leaf[3])
    if leaf_blocks is None:
        return ("unreadable", None)
    chunks: list[bytes] = []
    remaining = fsize
    for blk in leaf_blocks:
        if remaining <= 0:
            break
        take = min(blk_size, remaining)
        block_bytes = read_at(blk * blk_size, take)
        if not block_bytes or len(block_bytes) < take:
            return ("unreadable", None)
        chunks.append(block_bytes)
        remaining -= take
    if remaining != 0:
        return ("unreadable", None)
    return ("ok", b"".join(chunks))


def _read_ext4_small_file_from_reader(
    read_at: Any,
    logical_size: int,
    abs_path: str,
    *,
    max_bytes: int = 256,
) -> bytes | None:
    """Read a small regular file from an ext4 image via a read_at(offset, length) callback."""
    status, data = _lookup_ext4_path_from_reader(read_at, logical_size, abs_path, max_bytes=max_bytes)
    return data if status == "ok" else None


def _resolve_ext4_factory_user_from_reader(
    read_at: Any,
    logical_size: int,
    path: Path,
) -> str:
    """Read /etc/headless-phone/factory-user, falling back to legacy pixel ONLY when genuinely absent."""
    status, fuser_raw = _lookup_ext4_path_from_reader(
        read_at, logical_size, "/etc/headless-phone/factory-user", max_bytes=64
    )
    if status == "absent":
        return LEGACY_FACTORY_USER
    if status != "ok" or fuser_raw is None:
        raise SystemExit(
            f"ERROR: invalid or unreadable /etc/headless-phone/factory-user in {path} ({status})"
        )
    try:
        factory_user = fuser_raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise SystemExit(
            f"ERROR: non-UTF-8 /etc/headless-phone/factory-user in {path}: {exc}"
        ) from exc
    if not factory_user or factory_user == "root" or not USERNAME_RE.match(factory_user):
        raise SystemExit(
            f"ERROR: invalid /etc/headless-phone/factory-user in {path}: {factory_user!r}"
        )
    return factory_user


def _resolve_ext4_distro_from_reader(read_at: Any, logical_size: int, path: Path) -> str:
    """Read /etc/headless-phone/distro; only images without the file default to the default distro."""
    status, raw = _lookup_ext4_path_from_reader(read_at, logical_size, "/etc/headless-phone/distro", max_bytes=64)
    if status == "absent":
        return DEFAULT_DISTRO
    if status != "ok" or raw is None:
        raise SystemExit(f"ERROR: invalid or unreadable /etc/headless-phone/distro in {path} ({status})")
    distro = raw.decode("utf-8", errors="replace").strip()
    if distro not in DISTROS:
        expected = ", ".join(repr(d) for d in DISTROS)
        raise SystemExit(
            f"ERROR: invalid /etc/headless-phone/distro in {path}: {distro!r} (expected one of: {expected})"
        )
    return distro


def _validate_ext4_superblock_geometry(sb: bytes, logical_size: int, path: Path) -> None:
    """Validate ext4 superblock magic and filesystem geometry against the image's logical size."""
    if len(sb) < 1024 or struct.unpack_from("<H", sb, 0x38)[0] != EXT4_SUPER_MAGIC:
        raise SystemExit(
            f"ERROR: userdata image {path} is not a valid ext4 filesystem "
            "(missing ext4 superblock magic 0xEF53)"
        )
    log_blk = struct.unpack_from("<I", sb, 0x18)[0]
    if log_blk > 6:
        raise SystemExit(f"ERROR: userdata image {path} has invalid ext4 log_block_size ({log_blk})")
    blk_size = 1024 << log_blk
    blocks_per_group = struct.unpack_from("<I", sb, 0x20)[0]
    inodes_per_group = struct.unpack_from("<I", sb, 0x28)[0]
    if blocks_per_group == 0 or inodes_per_group == 0:
        raise SystemExit(f"ERROR: userdata image {path} has corrupt ext4 superblock group counts")
    rev_level = struct.unpack_from("<I", sb, 0x4C)[0]
    inode_size = struct.unpack_from("<H", sb, 0x58)[0] if rev_level >= 1 else 128
    if inode_size < 128 or inode_size > blk_size or (inode_size & (inode_size - 1)) != 0:
        raise SystemExit(f"ERROR: userdata image {path} has invalid ext4 inode size ({inode_size})")
    feature_incompat = struct.unpack_from("<I", sb, 0x60)[0]
    blocks_lo = struct.unpack_from("<I", sb, 0x04)[0]
    blocks_hi = struct.unpack_from("<I", sb, 0x150)[0] if (feature_incompat & 0x80) else 0
    total_blocks = blocks_lo | (blocks_hi << 32)
    fs_bytes = total_blocks * blk_size
    gdt_end = (2048 if blk_size == 1024 else blk_size) + 32
    if total_blocks == 0 or fs_bytes > logical_size or logical_size < gdt_end:
        raise SystemExit(
            f"ERROR: userdata image {path} ext4 filesystem geometry ({fs_bytes} bytes, "
            f"{total_blocks} x {blk_size} B blocks) is truncated or inconsistent with image size ({logical_size} bytes)"
        )


def validate_userdata_image(
    path: Path,
    *,
    require_raw_ext4: bool = False,
) -> dict[str, Any]:
    """Validate that a userdata image is a well-formed raw ext4 or Android sparse ext4 image."""
    if not path.is_file():
        raise SystemExit(f"ERROR: missing userdata image: {path}")
    raw_size = path.stat().st_size
    if raw_size <= 0:
        raise SystemExit(f"ERROR: userdata image {path} is empty (0 bytes)")

    suffixes = {s.lower() for s in path.suffixes}
    with path.open("rb") as fp:
        head = fp.read(512)
        for magic_bytes, label in _COMPRESSED_MAGICS:
            if head.startswith(magic_bytes):
                hint = (
                    f"decompress it first (e.g. `zstd -d {path.name}`)"
                    if label.startswith("Zstandard")
                    else "decompress/extract it first"
                )
                raise SystemExit(
                    f"ERROR: userdata image {path} is a compressed {label} file, not a flashable ext4/sparse image; {hint}"
                )
        if len(head) >= 262 and head[257:262] == b"ustar":
            raise SystemExit(
                f"ERROR: userdata image {path} is a tar archive, not a flashable ext4/sparse image"
            )
        if suffixes & _COMPRESSED_SUFFIXES:
            raise SystemExit(
                f"ERROR: userdata image {path} has a compressed/archive extension ({''.join(path.suffixes)}); "
                "decompress it to a raw .ext4 or Android sparse .simg before flashing"
            )

        def _finalize_ext4_metadata(
            fmt: str,
            payload_size: int,
            reader: Callable[[int, int], bytes | None],
            sb_bytes: bytes,
        ) -> dict[str, Any]:
            _validate_ext4_superblock_geometry(sb_bytes, payload_size, path)
            dev_raw = _read_ext4_small_file_from_reader(reader, payload_size, "/etc/headless-phone/device")
            device_marker = dev_raw.decode("utf-8", errors="replace").strip().lower() if dev_raw is not None else None
            return {
                "format": fmt,
                "payload_size": payload_size,
                "device_marker": device_marker or None,
                "factory_user": _resolve_ext4_factory_user_from_reader(reader, payload_size, path),
                "distro": _resolve_ext4_distro_from_reader(reader, payload_size, path),
            }

        if len(head) >= 28 and struct.unpack_from("<I", head, 0)[0] == SPARSE_HEADER_MAGIC:
            if require_raw_ext4:
                raise SystemExit(
                    f"ERROR: {path} is an Android sparse image; pass the raw .ext4 rootfs image when injecting pre-boot config"
                )
            magic, maj, _min, file_hdr_sz, chunk_hdr_sz, blk_sz, total_blks, total_chunks, _crc = (
                struct.unpack_from("<IHHHHIIII", head, 0)
            )
            if (
                magic != SPARSE_HEADER_MAGIC
                or maj != 1
                or file_hdr_sz < 28
                or chunk_hdr_sz < 12
                or blk_sz == 0
                or (blk_sz % 4) != 0
                or total_blks == 0
                or total_chunks == 0
                or file_hdr_sz > raw_size
            ):
                raise SystemExit(f"ERROR: malformed Android sparse header in userdata image {path}")

            logical_size = blk_sz * total_blks
            cursor = file_hdr_sz
            out_blks = 0
            # Map of (logical_start, logical_end, ctype, data_off, fill_word)
            chunk_map: list[tuple[int, int, int, int, bytes]] = []
            for idx in range(total_chunks):
                if cursor + chunk_hdr_sz > raw_size:
                    raise SystemExit(
                        f"ERROR: truncated Android sparse userdata image {path} at chunk {idx}/{total_chunks}"
                    )
                fp.seek(cursor)
                chdr = fp.read(12)
                if len(chdr) < 12:
                    raise SystemExit(f"ERROR: truncated Android sparse chunk header in {path}")
                ctype, _res, chunk_sz, total_sz = struct.unpack("<HHII", chdr)
                if total_sz < chunk_hdr_sz or cursor + total_sz > raw_size:
                    raise SystemExit(
                        f"ERROR: truncated or invalid Android sparse chunk {idx} size ({total_sz}) in {path}"
                    )
                data_off = cursor + chunk_hdr_sz
                data_len = total_sz - chunk_hdr_sz
                log_start = out_blks * blk_sz
                log_len = chunk_sz * blk_sz
                if ctype == SPARSE_CHUNK_RAW:
                    if data_len != log_len:
                        raise SystemExit(
                            f"ERROR: malformed RAW chunk {idx} in sparse userdata image {path} "
                            f"(payload={data_len}, expected={log_len})"
                        )
                    chunk_map.append((log_start, log_start + log_len, ctype, data_off, b""))
                    out_blks += chunk_sz
                elif ctype == SPARSE_CHUNK_FILL:
                    if data_len != 4:
                        raise SystemExit(f"ERROR: malformed FILL chunk {idx} in sparse userdata image {path}")
                    fp.seek(data_off)
                    fill_word = fp.read(4)
                    chunk_map.append((log_start, log_start + log_len, ctype, data_off, fill_word))
                    out_blks += chunk_sz
                elif ctype == SPARSE_CHUNK_DONT_CARE:
                    if data_len != 0:
                        raise SystemExit(f"ERROR: malformed DONT_CARE chunk {idx} in sparse userdata image {path}")
                    chunk_map.append((log_start, log_start + log_len, ctype, 0, b""))
                    out_blks += chunk_sz
                elif ctype == SPARSE_CHUNK_CRC32:
                    if chunk_sz != 0 or data_len != 4:
                        raise SystemExit(f"ERROR: malformed CRC32 chunk {idx} in sparse userdata image {path}")
                else:
                    raise SystemExit(
                        f"ERROR: unknown Android sparse chunk type 0x{ctype:04x} in userdata image {path}"
                    )
                cursor += total_sz

            if out_blks != total_blks or cursor != raw_size:
                raise SystemExit(
                    f"ERROR: malformed Android sparse userdata image {path} "
                    f"(blocks={out_blks}/{total_blks}, bytes={cursor}/{raw_size})"
                )

            def read_sparse_at(off: int, length: int) -> bytes | None:
                if off < 0 or off + length > logical_size:
                    return None
                out = bytearray(length)
                pos = 0
                cur = off
                for c_start, c_end, ctype, data_off, fill_word in chunk_map:
                    if c_end <= cur:
                        continue
                    if c_start >= off + length:
                        break
                    seg_start = max(cur, c_start)
                    seg_end = min(off + length, c_end)
                    seg_len = seg_end - seg_start
                    if seg_len <= 0:
                        continue
                    if ctype == SPARSE_CHUNK_RAW:
                        fp.seek(data_off + (seg_start - c_start))
                        data = fp.read(seg_len)
                        if len(data) != seg_len:
                            return None
                        out[pos : pos + seg_len] = data
                    elif ctype == SPARSE_CHUNK_FILL:
                        rel = seg_start - c_start
                        for i in range(seg_len):
                            out[pos + i] = fill_word[(rel + i) & 3]
                    # DONT_CARE remains zero-filled.
                    pos += seg_len
                    cur = seg_end
                return bytes(out)

            sb_bytes = read_sparse_at(1024, 1024)
            if not sb_bytes:
                raise SystemExit(
                    f"ERROR: sparse userdata image {path} is too small to contain an ext4 superblock"
                )
            return _finalize_ext4_metadata("sparse", logical_size, read_sparse_at, sb_bytes)

        if path.suffix.lower() == ".simg":
            raise SystemExit(f"ERROR: {path} has a .simg extension but does not start with Android sparse magic")
        if raw_size < 2048:
            raise SystemExit(
                f"ERROR: userdata image {path} ({raw_size} bytes) is too small to be a valid ext4 filesystem"
            )

        def read_raw_at(off: int, length: int) -> bytes | None:
            if off < 0 or off + length > raw_size:
                return None
            fp.seek(off)
            data = fp.read(length)
            return data if len(data) == length else None

        sb_bytes = read_raw_at(1024, 1024)
        if not sb_bytes:
            raise SystemExit(
                f"ERROR: userdata image {path} ({raw_size} bytes) is too small to be a valid ext4 filesystem"
            )
        return _finalize_ext4_metadata("ext4", raw_size, read_raw_at, sb_bytes)


def image_payload_size(path: Path) -> int:
    """Return uncompressed payload bytes for Android sparse images, else file size on disk."""
    raw_size = path.stat().st_size
    try:
        with path.open("rb") as fp:
            hdr = fp.read(28)
        if len(hdr) == 28:
            magic, _maj, _min, file_hdr_sz, _chunk_hdr_sz, blk_sz, total_blks, _chunks, _crc = struct.unpack(
                "<IHHHHIIII", hdr
            )
            if magic == SPARSE_HEADER_MAGIC and file_hdr_sz >= 28 and blk_sz > 0 and total_blks > 0:
                return blk_sz * total_blks
    except OSError:
        pass
    return raw_size


def _parse_image_file(path: Path, *, max_size: int | None = None) -> dict[str, Any]:
    try:
        with path.open("rb") as fp:
            return parse_boot_image_stream(fp, name=path.name, max_size=max_size)
    except (ValueError, struct.error, OSError) as exc:
        raise SystemExit(f"ERROR: invalid image {path}: {exc}") from exc


def _verify_avb_bounded_image(
    *,
    image_path: Path,
    expected_partition: str,
    expected_partition_size: int | None = None,
    require_dtb: bool = False,
) -> dict[str, int | str]:
    """Verify AVB v1.0 hash footer AND ensure all declared Android image sections lie within original_image_size."""
    return _bootimg.verify_avb_bounded_image(
        image_path,
        expected_partition=expected_partition,
        expected_partition_size=expected_partition_size,
        require_dtb=require_dtb,
    )


def _validate_boot_plan_binaries(
    plan: list[tuple[str, Path]],
    expected_hdr_ver: int | None,
    keep_stock_partitions: set[str] | None = None,
    *,
    require_boot_shim: bool = False,
) -> dict[str, dict[str, Any]]:
    """Validate actual binary headers and cross-partition completeness of a boot image set."""
    try:
        return _bootimg.validate_boot_image_set(
            plan,
            expected_hdr_ver=expected_hdr_ver,
            keeps_stock_vendor_boot="vendor_boot" in (keep_stock_partitions or set()),
            require_boot_shim=require_boot_shim,
        )
    except (ValueError, struct.error, OSError) as exc:
        raise SystemExit(f"ERROR: {exc}") from exc


def _required_partitions_for_device(device: str) -> tuple[str, ...]:
    """Return device-specific mandatory boot partitions when defined."""
    dev = device.strip()
    if not dev:
        return ()
    env_path = Path(__file__).resolve().parent.parent / "devices" / dev / "device.env"
    if not env_path.is_file():
        return ()
    try:
        prof = _parse_profile_env(env_path)
    except OSError:
        return ()
    if "vendor_kernel_boot" in prof["required_partitions"]:
        return tuple(p for p in ALLOWED_BOOT_PARTITIONS if p in prof["allowed_partitions"])
    return ()


def _enforce_device_required_boot_partitions(
    plan: list[tuple[str, Path]],
    device: str,
    keep_stock_partitions: set[str] | None = None,
) -> None:
    """Fail closed when a boot set omits mandatory partitions for a known device layout."""
    required = _required_partitions_for_device(device)
    if not required:
        return
    planned = {p for p, _ in plan}
    allowed_omissions = keep_stock_partitions or set()
    missing = [p for p in required if p not in planned and p not in allowed_omissions]
    if missing:
        raise SystemExit(
            f"ERROR: incomplete boot set for device {device!r}: missing required partition(s) "
            f"{', '.join(missing)} (planned: {', '.join(sorted(planned))}; pass --keep-stock-partition "
            "explicitly only if retaining stock partitions is intended)"
        )


def resolve_boot_plan(
    boot_dir: Path,
    *,
    expected_device: str | None = None,
    keep_stock_partitions: set[str] | None = None,
    enforce_device_requirements: bool = True,
) -> tuple[list[tuple[str, Path]], dict[str, Any]]:
    """Resolve and strictly validate the exact (partition, path) list and binary metadata."""
    manifest_path = boot_dir / "boot-manifest.json"
    if manifest_path.is_file():
        try:
            manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"ERROR: invalid boot-manifest.json in {boot_dir}: {exc}") from exc

        if not isinstance(manifest, dict):
            raise SystemExit(f"ERROR: boot-manifest.json in {boot_dir} must be a JSON object")
        schema_ver = manifest.get("schema_version")
        if type(schema_ver) is not int or schema_ver != 1:
            raise SystemExit(f"ERROR: unsupported boot-manifest.json schema_version={schema_ver!r} (expected 1)")

        hdr_ver = manifest.get("boot_header_version")
        if type(hdr_ver) is not int or not (0 <= hdr_ver <= 4):
            raise SystemExit(f"ERROR: invalid boot_header_version={hdr_ver!r} in boot-manifest.json")

        entries = manifest.get("images")
        if not isinstance(entries, list) or not entries:
            raise SystemExit(f"ERROR: boot-manifest.json in {boot_dir} has no images list")

        plan: list[tuple[str, Path]] = []
        seen_parts: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise SystemExit("ERROR: malformed image entry in boot-manifest.json")
            part = str(entry.get("partition", ""))
            fname = str(entry.get("file", ""))
            expected_size = entry.get("size")
            if part not in ALLOWED_BOOT_PARTITIONS:
                raise SystemExit(f"ERROR: unsupported partition {part!r} in boot-manifest.json")
            if part in seen_parts:
                raise SystemExit(f"ERROR: duplicate partition {part!r} in boot-manifest.json")
            if not fname or "/" in fname or "\\" in fname or ":" in fname or fname in (".", ".."):
                raise SystemExit(f"ERROR: unsafe image filename {fname!r} in boot-manifest.json")
            if type(expected_size) is not int or expected_size <= 0:
                raise SystemExit(f"ERROR: manifest entry for {part!r} has invalid size={expected_size!r}")
            fpath = boot_dir / fname
            if fpath.is_symlink():
                raise SystemExit(f"ERROR: refusing symlinked manifest image: {fpath}")
            if not fpath.is_file():
                raise SystemExit(f"ERROR: manifest image missing: {fpath}")
            if not fpath.resolve().is_relative_to(boot_dir.resolve()):
                raise SystemExit(f"ERROR: manifest image escapes boot-dir: {fpath}")
            actual_size = fpath.stat().st_size
            if actual_size != expected_size:
                raise SystemExit(
                    f"ERROR: manifest size mismatch for {fpath} (manifest={expected_size}, actual={actual_size})"
                )
            seen_parts.add(part)
            plan.append((part, fpath))

        shell_mode = manifest.get("shell_mode")
        device_raw = manifest.get("device")
        if device_raw is not None and not isinstance(device_raw, str):
            raise SystemExit(f"ERROR: invalid device in boot-manifest.json: {device_raw!r}")
        device_name = (device_raw or "").strip()
        effective_device = (expected_device or device_name or "").strip()
        trusted_prof = _load_trusted_profile(effective_device) if effective_device else None
        parsed = _validate_boot_plan_binaries(
            plan,
            hdr_ver,
            keep_stock_partitions,
            require_boot_shim=bool(trusted_prof and trusted_prof.get("boot_shim")),
        )
        if enforce_device_requirements:
            _enforce_device_required_boot_partitions(plan, effective_device, keep_stock_partitions)
        fastboot_products: list[str] = []
        if "fastboot_products" in manifest:
            raw_products = manifest.get("fastboot_products")
            if (
                not isinstance(raw_products, list)
                or not raw_products
                or any(
                    not isinstance(p, str)
                    or not p.strip()
                    or any(ch.isspace() or ch == "," for ch in p.strip())
                    for p in raw_products
                )
            ):
                raise SystemExit(f"ERROR: invalid fastboot_products in boot-manifest.json: {raw_products!r}")
            fastboot_products = list(dict.fromkeys(p.strip() for p in raw_products))
        return plan, {
            "device": device_name,
            "fastboot_products": fastboot_products,
            "header_version": hdr_ver,
            "shell_mode": int(shell_mode) if type(shell_mode) is int else None,
            "parsed": parsed,
        }

    # Legacy bundle fallback (no boot-manifest.json)
    boot_img = boot_dir / "boot.img"
    if not boot_img.is_file():
        raise SystemExit(f"ERROR: missing required boot image: {boot_img}")

    boot_info = _parse_image_file(boot_img)
    if boot_info.get("format") != "boot":
        raise SystemExit(f"ERROR: {boot_img} is not a valid ANDROID! boot image")
    hdr_ver = boot_info["header_version"]

    plan = [("boot", boot_img)]
    if hdr_ver < 3:
        if (boot_dir / "dtbo.img").is_file():
            plan.append(("dtbo", boot_dir / "dtbo.img"))
    else:
        has_init = (boot_dir / "init_boot.img").is_file()
        has_vboot = (boot_dir / "vendor_boot.img").is_file()
        has_vkboot = (boot_dir / "vendor_kernel_boot.img").is_file()
        has_dtbo = (boot_dir / "dtbo.img").is_file()
        keeps_stock_vboot = "vendor_boot" in (keep_stock_partitions or set()) and has_init
        if not (has_vboot or has_vkboot or keeps_stock_vboot):
            raise SystemExit(f"ERROR: missing required vendor boot image: {boot_dir / 'vendor_boot.img'}")
        if has_init:
            plan.append(("init_boot", boot_dir / "init_boot.img"))
        if has_vboot:
            plan.append(("vendor_boot", boot_dir / "vendor_boot.img"))
        if has_vkboot:
            plan.append(("vendor_kernel_boot", boot_dir / "vendor_kernel_boot.img"))
        if has_dtbo:
            plan.append(("dtbo", boot_dir / "dtbo.img"))

    trusted_prof = _load_trusted_profile(expected_device) if expected_device else None
    parsed = _validate_boot_plan_binaries(
        plan,
        expected_hdr_ver=hdr_ver,
        keep_stock_partitions=keep_stock_partitions,
        require_boot_shim=bool(trusted_prof and trusted_prof.get("boot_shim")),
    )
    if enforce_device_requirements and expected_device:
        _enforce_device_required_boot_partitions(plan, expected_device, keep_stock_partitions)
    return plan, {
        "device": "",
        "fastboot_products": [],
        "header_version": hdr_ver,
        "shell_mode": None,
        "parsed": parsed,
    }


_parse_linux_cmdline = _bootimg.parse_linux_cmdline
_lz4_decompress_block = _bootimg.lz4_decompress_block
_decompress_lz4_legacy_stream = _bootimg.decompress_lz4_legacy_stream
_decompress_gzip_member_bounded = _bootimg.decompress_gzip_member_bounded


def _extract_initramfs_init(raw_rd: bytes) -> bytes | None:
    info = _bootimg.inspect_initramfs(raw_rd, max_decompressed=MAX_INITRAMFS_DECOMPRESSED)
    if not info["init_valid"]:
        return None
    return info["init_bytes"]


def _known_recovery_init_bytes() -> bytes | None:
    if not REPO_RECOVERY_INIT_PATH.is_file():
        return None
    try:
        return REPO_RECOVERY_INIT_PATH.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return None


def _is_ram_boot_shell_only(boot_meta: dict[str, Any], boot_img_path: Path) -> bool:
    """Verify boot.img carries unquoted headless.shell=1 (without any Linux rdinit= override)
    AND its complete initramfs uniquely resolves `/init` to this repository's `initramfs/init`."""
    parsed = boot_meta.get("parsed") or {}
    boot_info = parsed.get("boot") or {}
    ramdisk_size = int(boot_info.get("ramdisk_size") or 0)
    if ramdisk_size <= 0:
        return False

    cmdline = str(boot_info["raw_cmdline"] if "raw_cmdline" in boot_info else (boot_info.get("cmdline") or ""))
    cmdline_args, has_unclosed = _parse_linux_cmdline(cmdline)
    if has_unclosed:
        return False
    # initramfs/init splits /proc/cmdline using default POSIX sh IFS (" \t\n").
    ifs_tokens = set(cmdline.replace("\t", " ").replace("\n", " ").split(" "))
    has_shell_flag = False
    for param, val, raw_token in cmdline_args:
        if raw_token == "headless.shell=1" and "headless.shell=1" in ifs_tokens:
            has_shell_flag = True
        if param == "rdinit" and val is not None and raw_token != "rdinit=/init":
            return False
    if not has_shell_flag:
        return False

    expected_init = _known_recovery_init_bytes()
    if not expected_init:
        return False

    page_size = int(boot_info.get("page_size") or 4096)
    kernel_size = int(boot_info.get("kernel_size") or 0)
    k_pages = (kernel_size + page_size - 1) // page_size if kernel_size > 0 else 0
    r_off = page_size * (1 + k_pages)
    try:
        with boot_img_path.open("rb") as fp:
            fp.seek(r_off)
            raw_rd = fp.read(ramdisk_size)
    except OSError:
        return False
    if len(raw_rd) != ramdisk_size:
        return False

    init_bytes = _extract_initramfs_init(raw_rd)
    if not init_bytes:
        return False
    return init_bytes.replace(b"\r\n", b"\n") == expected_init


def resolve_pinned_fastboot_serial(fastboot: str, requested_serial: str | None) -> str:
    """Resolve and pin exactly one connected fastboot device serial before any write."""
    devs = [serial for serial, _ in list_fastboot_devices(fastboot)]
    if requested_serial:
        if requested_serial not in devs:
            raise SystemExit(
                f"ERROR: fastboot device {requested_serial!r} not found (connected: {devs or 'none'})"
            )
        return requested_serial
    if not devs:
        raise SystemExit("ERROR: no fastboot device connected")
    if len(devs) > 1:
        raise SystemExit(
            f"ERROR: multiple fastboot devices connected ({', '.join(devs)}); pass --serial to pin one target"
        )
    return devs[0]


def _probe_fastboot_getvar(fastboot: str, serial: str, var_name: str) -> tuple[bool, dict[str, str]]:
    res = subprocess.run(
        [fastboot, "-s", serial, "getvar", var_name],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    combined = (res.stdout + "\n" + res.stderr).strip()
    if res.returncode != 0:
        return False, {}
    return True, parse_fastboot_getvar(combined)


def preflight_fastboot_device(
    *,
    fastboot: str,
    serial: str,
    expected_device: str,
    allowed_products: list[str] | None = None,
    slot: str | None,
    ram_boot: bool,
    flash_targets: list[tuple[str, Path]],
    planned_boot_parts: set[str] | None = None,
    keep_stock_partitions: set[str] | None = None,
    require_avb_footer: bool = False,
) -> dict[str, Any]:
    """Validate unlock state, product, A/B slot scheme, partition completeness, and sizes BEFORE any write."""
    res = subprocess.run(
        [fastboot, "-s", serial, "getvar", "all"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    combined = (res.stdout + "\n" + res.stderr).strip()
    if res.returncode != 0:
        raise SystemExit(f"ERROR: fastboot -s {serial} getvar all failed (rc={res.returncode}): {combined}")

    kv = parse_fastboot_getvar(combined)
    layout = classify_fastboot_layout(kv)

    unlocked = str(layout.get("unlocked") or "").strip().lower()
    if unlocked != "yes":
        raise SystemExit(
            f"ERROR: device {serial} bootloader is not unlocked (unlocked={unlocked or '<unknown>'}); refusing operation"
        )

    actual_product = str(layout.get("product") or "").strip()
    if not expected_device:
        raise SystemExit(
            "ERROR: boot bundle has no device codename in boot-manifest.json; "
            f"pass --device <codename> to verify against connected device {serial} (product={actual_product or '<unknown>'})"
        )
    accepted_products = list(dict.fromkeys([expected_device, *(p.strip() for p in (allowed_products or []) if p.strip())]))
    if actual_product not in accepted_products:
        if len(accepted_products) == 1:
            raise SystemExit(
                f"ERROR: connected device product {actual_product!r} does not match bundle device {expected_device!r}"
            )
        raise SystemExit(
            f"ERROR: connected device product {actual_product!r} does not match bundle device {expected_device!r} "
            f"(allowed products: {', '.join(accepted_products)})"
        )

    # Resolve the connected product against trusted in-repo device profiles so an untrusted
    # bundle cannot alias a known product (e.g. XQ-CT72) and bypass its compatibility, layout, or AVB footer checks.
    connected_profile = _load_trusted_profile(actual_product) if actual_product else None
    if connected_profile is not None:
        if expected_device not in connected_profile["products"]:
            raise SystemExit(
                f"ERROR: connected device product {actual_product!r} belongs to trusted profile "
                f"{connected_profile['codename']!r} (allowed: {', '.join(connected_profile['products'])}), "
                f"which is incompatible with bundle device {expected_device!r}"
            )
        if connected_profile["avb_hash_footer"]:
            require_avb_footer = True
        if not ram_boot:
            boot_targets = [
                (tp[:-2] if tp.endswith(("_a", "_b")) else tp, fp)
                for tp, fp in flash_targets
                if (tp[:-2] if tp.endswith(("_a", "_b")) else tp) in ALLOWED_BOOT_PARTITIONS
            ]
            boot_by_part = dict(boot_targets)
            boot_fp = boot_by_part.get("boot")
            if boot_fp is None:
                raise SystemExit(
                    f"ERROR: trusted profile {connected_profile['codename']!r} requires a 'boot' partition image"
                )
            boot_hdr_ver = int(_parse_image_file(boot_fp)["header_version"])
            actual_boot_parts = (
                set(planned_boot_parts) if planned_boot_parts is not None else set(boot_by_part.keys())
            )
            _enforce_trusted_profile_layout(
                connected_profile,
                header_version=boot_hdr_ver,
                planned_parts=actual_boot_parts,
                keep_stock_partitions=keep_stock_partitions,
            )
            if connected_profile.get("boot_shim"):
                _validate_boot_plan_binaries(
                    boot_targets,
                    expected_hdr_ver=boot_hdr_ver,
                    keep_stock_partitions=keep_stock_partitions,
                    require_boot_shim=True,
                )

    if ram_boot:
        return layout

    assert slot is not None
    has_ab = bool(layout.get("has_ab"))
    has_slot_map: dict[str, bool] = layout.get("has_slot") or {}
    if has_ab and slot == "none":
        raise SystemExit(
            f"ERROR: device {serial} ({actual_product or 'unknown'}) uses A/B slots (slot-count={layout.get('slot_count')}); "
            "--slot none would pass bare partition names and overwrite the active slot — pass --slot a or --slot b"
        )
    if slot == "none":
        # Even when `getvar all` omits slot metadata, AOSP fastboot queries `has-slot:<part>` directly
        # and resolves bare names to the active slot. Confirm unslotted status before permitting bare names.
        for target_part, _ in flash_targets:
            if target_part == "userdata":
                continue
            known = has_slot_map.get(target_part)
            if known is True:
                raise SystemExit(
                    f"ERROR: target partition {target_part!r} reports has-slot:{target_part}=yes on {serial}; "
                    "--slot none would overwrite the active slot — pass --slot a or --slot b"
                )
            if known is None:
                ok_hs, hs_kv = _probe_fastboot_getvar(fastboot, serial, f"has-slot:{target_part}")
                hs_val = str(hs_kv.get(f"has-slot:{target_part}", "")).strip().lower()
                if hs_val in ("yes", "true", "1"):
                    raise SystemExit(
                        f"ERROR: targeted probe reports has-slot:{target_part}={hs_val} on {serial}; "
                        "--slot none would overwrite the active slot — pass --slot a or --slot b"
                    )
                if hs_val not in ("no", "false", "0"):
                    # Require positive unslotted evidence (`has-slot:<part>=no` or `slot-count=0`)
                    # before allowing bare partition names via `--slot none`.
                    kv_sc_num = _parse_int_size(kv.get("slot-count"))
                    ok_sc, sc_kv = _probe_fastboot_getvar(fastboot, serial, "slot-count")
                    _, cs_kv = _probe_fastboot_getvar(fastboot, serial, "current-slot")
                    sc_val = str(sc_kv.get("slot-count", "")).strip()
                    sc_num = _parse_int_size(sc_val) if ok_sc else None
                    cs_val = str(cs_kv.get("current-slot", "")).strip().lstrip("_").lower()
                    if (sc_num is not None and sc_num >= 1) or cs_val in ("a", "b"):
                        raise SystemExit(
                            f"ERROR: device {serial} reports A/B slot state (slot-count={sc_val or '-'}, current-slot={cs_val or '-'}); "
                            "refusing --slot none — pass --slot a or --slot b"
                        )
                    if sc_num != 0 and kv_sc_num != 0:
                        raise SystemExit(
                            f"ERROR: could not positively confirm {target_part!r} is unslotted on {serial} "
                            "(neither has-slot=no nor slot-count=0 observed); refusing --slot none"
                        )
    if not has_ab and slot in ("a", "b"):
        # `getvar all` may omit slot metadata; probe slot-count, current-slot, and has-slot:<base>
        # directly before rejecting an explicit A/B slot.
        _, sc_kv = _probe_fastboot_getvar(fastboot, serial, "slot-count")
        sc_val = _parse_int_size(sc_kv.get("slot-count"))
        if sc_val is not None and sc_val >= 2:
            has_ab = True
        if not has_ab:
            _, cs_kv = _probe_fastboot_getvar(fastboot, serial, "current-slot")
            cs_val = str(cs_kv.get("current-slot", "")).strip().lstrip("_").lower()
            if cs_val in ("a", "b"):
                has_ab = True
        if not has_ab:
            suffix = f"_{slot}"
            for target_part, _ in flash_targets:
                if target_part == "userdata" or not target_part.endswith(suffix):
                    continue
                base_part = target_part[: -len(suffix)]
                ok_hs, hs_kv = _probe_fastboot_getvar(fastboot, serial, f"has-slot:{base_part}")
                hs_val = str(hs_kv.get(f"has-slot:{base_part}", "")).strip().lower()
                if ok_hs and hs_val in ("yes", "true", "1"):
                    has_slot_map[base_part] = True
                    has_ab = True
                    break
        if not has_ab:
            raise SystemExit(
                f"ERROR: device {serial} ({actual_product or 'unknown'}) is non-A/B; pass --slot none"
            )

    part_sizes: dict[str, int] = layout.get("all_partition_sizes") or {}

    # Verify the flash plan does not silently omit an existing device boot partition (leaving stale dtbo/vendor_boot).
    if planned_boot_parts is not None:
        keep_set = keep_stock_partitions or set()
        omitted: list[str] = []
        for comp in ("init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"):
            if comp in planned_boot_parts or comp in keep_set:
                continue
            target_comp = comp if slot == "none" else f"{comp}_{slot}"
            present_as: str | None = None
            if part_sizes.get(target_comp, 0) > 0 or bool(kv.get(f"partition-type:{target_comp}", "").strip()):
                present_as = target_comp
            elif slot != "none" and (part_sizes.get(comp, 0) > 0 or bool(kv.get(f"partition-type:{comp}", "").strip())):
                present_as = comp
            elif slot != "none" and has_slot_map.get(comp) is True:
                present_as = target_comp
            else:
                # Probe fastboot directly before treating a companion partition as absent
                # (bootloaders sometimes omit entries from `getvar all` or only answer direct queries).
                ok_sz, sz_kv = _probe_fastboot_getvar(fastboot, serial, f"partition-size:{target_comp}")
                if ok_sz:
                    sz_val = _parse_int_size(sz_kv.get(f"partition-size:{target_comp}"))
                    if sz_val is not None and sz_val > 0:
                        present_as = target_comp
                if present_as is None:
                    ok_pt, pt_kv = _probe_fastboot_getvar(fastboot, serial, f"partition-type:{target_comp}")
                    if ok_pt and pt_kv.get(f"partition-type:{target_comp}", "").strip():
                        present_as = target_comp
                if present_as is None and slot != "none":
                    if comp not in has_slot_map:
                        ok_hs, hs_kv = _probe_fastboot_getvar(fastboot, serial, f"has-slot:{comp}")
                        if ok_hs and str(hs_kv.get(f"has-slot:{comp}", "")).strip().lower() in ("yes", "true", "1"):
                            present_as = target_comp
                    if present_as is None:
                        ok_bsz, bsz_kv = _probe_fastboot_getvar(fastboot, serial, f"partition-size:{comp}")
                        if ok_bsz:
                            bsz_val = _parse_int_size(bsz_kv.get(f"partition-size:{comp}"))
                            if bsz_val is not None and bsz_val > 0:
                                present_as = comp
                    if present_as is None:
                        ok_bpt, bpt_kv = _probe_fastboot_getvar(fastboot, serial, f"partition-type:{comp}")
                        if ok_bpt and bpt_kv.get(f"partition-type:{comp}", "").strip():
                            present_as = comp
            if present_as is not None:
                omitted.append(f"{comp} ({present_as})")
        if omitted:
            raise SystemExit(
                f"ERROR: device {serial} ({actual_product or 'unknown'}) has boot partition(s) omitted from the flash plan: "
                f"{', '.join(omitted)} — include them in the bundle or explicitly pass --keep-stock-partition <name>"
            )

    avb_orig_sizes: dict[str, int] = {}
    for target_part, fpath in flash_targets:
        limit = part_sizes.get(target_part)
        if limit is None or limit <= 0:
            limit = None
            ok_sz, sz_kv = _probe_fastboot_getvar(fastboot, serial, f"partition-size:{target_part}")
            if ok_sz:
                probed = _parse_int_size(sz_kv.get(f"partition-size:{target_part}"))
                if probed is not None and probed > 0:
                    limit = probed
        if limit is None:
            raise SystemExit(
                f"ERROR: target partition {target_part!r} does not exist on device {serial} ({actual_product or 'unknown'})"
            )
        need = image_payload_size(fpath)
        if target_part == "userdata":
            ud_info = validate_userdata_image(fpath)
            need = int(ud_info["payload_size"])
            target_codename = (
                connected_profile["codename"]
                if connected_profile is not None
                else (expected_device.strip().lower() if expected_device else None)
            )
            _verify_userdata_device_marker(
                fpath,
                ud_info.get("device_marker"),
                target_codename,
                target_desc="connected target device",
            )
        if need > limit:
            raise SystemExit(
                f"ERROR: image {fpath} ({need} bytes) exceeds partition {target_part!r} size ({limit} bytes) on {serial}"
            )
        if require_avb_footer:
            base_part = target_part[:-2] if target_part.endswith(("_a", "_b")) else target_part
            if base_part in ALLOWED_BOOT_PARTITIONS:
                has_vkb = (
                    "vendor_kernel_boot" in planned_boot_parts
                    if planned_boot_parts is not None
                    else any(
                        (tp[:-2] if tp.endswith(("_a", "_b")) else tp) == "vendor_kernel_boot"
                        for tp, _ in flash_targets
                    )
                )
                try:
                    avb_info = _verify_avb_bounded_image(
                        image_path=fpath,
                        expected_partition=base_part,
                        expected_partition_size=limit,
                        require_dtb=(base_part == "vendor_kernel_boot") if has_vkb else (base_part == "vendor_boot"),
                    )
                    avb_orig_sizes[base_part] = int(avb_info["original_image_size"])
                except (ValueError, struct.error, OSError) as exc:
                    raise SystemExit(
                        f"ERROR: AVB hash footer check failed for {target_part!r} on {serial}: {exc}"
                    ) from exc

    target_by_base = {
        (tp[:-2] if tp.endswith(("_a", "_b")) else tp): fp
        for tp, fp in flash_targets
        if (tp[:-2] if tp.endswith(("_a", "_b")) else tp) in ALLOWED_BOOT_PARTITIONS
    }
    has_vkb_all = (
        "vendor_kernel_boot" in planned_boot_parts
        if planned_boot_parts is not None
        else "vendor_kernel_boot" in target_by_base
    )
    req_dtb_syms = list(connected_profile["required_dtb_symbols"]) if connected_profile is not None else []
    boot_hdr_ver = int(connected_profile.get("boot_header_version") or 0) if connected_profile is not None else 0
    _validate_dtb_and_overlays_for_targets(
        target_by_base,
        has_vkb=has_vkb_all,
        boot_header_version=boot_hdr_ver,
        avb_orig_sizes=avb_orig_sizes,
        required_dtb_symbols=req_dtb_syms,
        context_label=f"{actual_product or expected_device} on {serial}",
    )

    return layout


def _verify_userdata_device_marker(
    userdata_path: Path,
    ud_dev: str | None,
    expected_codename: str | None,
    *,
    target_desc: str,
) -> None:
    if not expected_codename:
        return
    if not ud_dev:
        raise SystemExit(
            f"ERROR: userdata rootfs image {userdata_path} is missing readable /etc/headless-phone/device "
            f"(expected {expected_codename!r}); refusing to flash unverified rootfs image"
        )
    if ud_dev != expected_codename:
        raise SystemExit(
            f"ERROR: userdata rootfs image {userdata_path} targets device {ud_dev!r}, "
            f"but {target_desc} is {expected_codename!r} (refusing mismatched rootfs)"
        )


def _validate_dtb_and_overlays_for_targets(
    parts_map: dict[str, Path],
    *,
    has_vkb: bool,
    boot_header_version: int,
    avb_orig_sizes: dict[str, int],
    required_dtb_symbols: list[str],
    context_label: str,
) -> None:
    if has_vkb:
        dtb_holder = "vendor_kernel_boot" if "vendor_kernel_boot" in parts_map else None
    else:
        dtb_holder = _bootimg.select_dtb_holder(parts_map, boot_header_version=boot_header_version)
    if dtb_holder is not None and (required_dtb_symbols or "dtbo" in parts_map):
        try:
            verify_dtb_and_overlays(
                parts_map[dtb_holder],
                parts_map.get("dtbo"),
                vendor_boot_max_size=avb_orig_sizes.get(dtb_holder),
                dtbo_max_size=avb_orig_sizes.get("dtbo"),
                required_dtb_symbols=required_dtb_symbols,
            )
        except (ValueError, struct.error, OSError) as exc:
            raise SystemExit(f"ERROR: DTB/DTBO validation failed for {context_label}: {exc}") from exc


def inject_seed_into_ext4(raw_ext4: Path, seed_dir: Path, files: dict[str, str]) -> Path:
    """Inject cloud-init NoCloud seed files into a copy of raw_ext4 via debugfs -w,
    set root-only ownership/mode, verify byte-for-byte read-back, and convert to sparse
    when img2simg is available."""
    work_ext4 = seed_dir / "userdata-provisioned.ext4"
    shutil.copy2(raw_ext4, work_ext4)

    is_win = platform.system() == "Windows"
    if not is_win and not shutil.which("debugfs"):
        raise SystemExit("ERROR: debugfs (e2fsprogs) is required to inject pre-boot config into userdata")
    if is_win and not shutil.which("wsl"):
        raise SystemExit("ERROR: WSL with e2fsprogs (debugfs) is required on Windows to inject pre-boot config")

    img_arg = to_wsl_path(work_ext4) if is_win else str(work_ext4)

    prep_cmds = [
        'mkdir "/var/lib/cloud"',
        'mkdir "/var/lib/cloud/seed"',
        f'mkdir "{SEED_EXT4_DIR}"',
        f'sif "{SEED_EXT4_DIR}" mode 040700',
        f'sif "{SEED_EXT4_DIR}" uid 0',
        f'sif "{SEED_EXT4_DIR}" gid 0',
    ]
    prep_file = seed_dir / "debugfs-prep.cmds"
    prep_file.write_text("\n".join(prep_cmds) + "\n", encoding="utf-8", newline="\n")
    prep_arg = to_wsl_path(prep_file) if is_win else str(prep_file)
    run_debugfs(is_win, ["-w", "-f", prep_arg, img_arg])

    for fname, expected_text in files.items():
        fpath = seed_dir / fname
        src_arg = to_wsl_path(fpath) if is_win else str(fpath)
        dst_path = f"{SEED_EXT4_DIR}/{fname}"
        mode_oct = "0100600" if fname in ("user-data", "network-config") else "0100644"

        run_debugfs(is_win, ["-w", "-R", f'rm "{dst_path}"', img_arg])

        wres = run_debugfs(is_win, ["-w", "-R", f'write "{src_arg}" "{dst_path}"', img_arg])
        if wres.returncode != 0 or "EXT2" in wres.stderr or "not found" in wres.stderr.lower():
            raise SystemExit(f"ERROR: debugfs write failed for {dst_path}: {wres.stderr.strip()}")

        for attr_cmd in (
            f'sif "{dst_path}" mode {mode_oct}',
            f'sif "{dst_path}" uid 0',
            f'sif "{dst_path}" gid 0',
        ):
            sres = run_debugfs(is_win, ["-w", "-R", attr_cmd, img_arg])
            if sres.returncode != 0 or "not found" in sres.stderr.lower():
                raise SystemExit(f"ERROR: debugfs '{attr_cmd}' failed: {sres.stderr.strip()}")

        rres = run_debugfs(is_win, ["-R", f'cat "{dst_path}"', img_arg])
        if rres.returncode != 0 or rres.stdout != expected_text:
            raise SystemExit(
                f"ERROR: read-back verification failed for {dst_path} "
                f"(rc={rres.returncode}, len_got={len(rres.stdout)}, len_want={len(expected_text)})"
            )

        st = run_debugfs(is_win, ["-R", f'stat "{dst_path}"', img_arg])
        want_tail = "0600" if mode_oct == "0100600" else "0644"
        if f"Mode:  {mode_oct}" not in st.stdout and f"Mode: {mode_oct}" not in st.stdout and want_tail not in st.stdout:
            raise SystemExit(f"ERROR: mode verification failed for {dst_path}:\n{st.stdout}")

    # Remove obsolete optional seed files (such as stale Wi-Fi credentials in network-config)
    # when re-seeding an already provisioned rootfs image without network overrides.
    for obsolete in ("network-config",):
        if obsolete not in files:
            obs_path = f"{SEED_EXT4_DIR}/{obsolete}"
            run_debugfs(is_win, ["-w", "-R", f'rm "{obs_path}"', img_arg])
            chk = run_debugfs(is_win, ["-R", f'stat "{obs_path}"', img_arg])
            combined = f"{chk.stdout}\n{chk.stderr}".lower()
            if chk.returncode != 0 or "inode:" in combined or "file not found" not in combined:
                raise SystemExit(
                    f"ERROR: failed to confirm removal of stale seed file {obs_path} from {work_ext4} "
                    f"(rc={chk.returncode}): {chk.stderr.strip() or chk.stdout.strip()}"
                )

    print(f"Verified NoCloud seed injection ({', '.join(files)}) -> {SEED_EXT4_DIR}")

    sparse_out = seed_dir / "userdata-provisioned.simg"
    if not is_win and shutil.which("img2simg"):
        run_cmd(["img2simg", str(work_ext4), str(sparse_out)])
        return sparse_out
    if is_win:
        chk = subprocess.run(["wsl", "sh", "-c", "command -v img2simg"], capture_output=True, check=False)
        if chk.returncode == 0:
            run_cmd(["wsl", "img2simg", img_arg, to_wsl_path(sparse_out)])
            return sparse_out

    return work_ext4


def _parse_profile_env(env_path: Path) -> dict[str, Any]:
    codename = env_path.parent.name
    try:
        vals = parse_env_file(env_path.read_text(encoding="utf-8"), source_label=str(env_path), strict=True)
    except ValueError as exc:
        raise SystemExit(f"ERROR: invalid device profile {env_path}: {exc}") from exc

    products = [tok for tok in re.split(r"[\s,]+", vals.get("FASTBOOT_PRODUCTS", "")) if tok]
    avb_hash_footer = vals.get("AVB_HASH_FOOTER", "0") == "1"
    boot_hdr_raw = vals.get("BOOT_HEADER_VERSION", "4")
    boot_header_version = int(boot_hdr_raw) if boot_hdr_raw.isdigit() else 4
    has_init_boot = vals.get("HAS_INIT_BOOT", "0") == "1"
    has_vendor_boot: bool | None = (vals["HAS_VENDOR_BOOT"] == "1") if "HAS_VENDOR_BOOT" in vals else None
    has_vendor_kernel_boot = vals.get("HAS_VENDOR_KERNEL_BOOT", "0") == "1"
    has_dtbo: bool | None = (vals["HAS_DTBO"] == "1") if "HAS_DTBO" in vals else None
    req_dtb_raw = vals.get("REQUIRED_DTB_SYMBOLS", "").strip(" \t\n")
    required_dtb_symbols = re.split(r"[ \t\n]+", req_dtb_raw) if req_dtb_raw else []

    if not products:
        products = [codename]
    if has_vendor_boot is None:
        has_vendor_boot = boot_header_version >= 3
    required_partitions: set[str] = {"boot"}
    allowed_partitions: set[str] = {"boot"}
    if has_init_boot:
        required_partitions.add("init_boot")
        allowed_partitions.add("init_boot")
    if has_vendor_boot:
        required_partitions.add("vendor_boot")
        allowed_partitions.add("vendor_boot")
    if has_vendor_kernel_boot:
        required_partitions.add("vendor_kernel_boot")
        allowed_partitions.add("vendor_kernel_boot")
    if has_dtbo is True:
        required_partitions.add("dtbo")
        allowed_partitions.add("dtbo")
    elif has_dtbo is None:
        # When HAS_DTBO is omitted in device.env, allow dtbo and defer omission check to live fastboot preflight.
        allowed_partitions.add("dtbo")
    return {
        "codename": codename,
        "products": list(dict.fromkeys([codename, *products])),
        "avb_hash_footer": avb_hash_footer,
        "boot_header_version": boot_header_version,
        "boot_shim": vals.get("BOOT_SHIM", "").strip(),
        "required_partitions": required_partitions,
        "allowed_partitions": allowed_partitions,
        "required_dtb_symbols": required_dtb_symbols,
    }


def _enforce_trusted_profile_layout(
    profile: dict[str, Any],
    *,
    header_version: int,
    planned_parts: set[str],
    keep_stock_partitions: set[str] | None = None,
) -> None:
    """Enforce a trusted device profile's boot header version and required/allowed partitions."""
    expected_hdr = int(profile["boot_header_version"])
    if header_version != expected_hdr:
        raise SystemExit(
            f"ERROR: trusted profile {profile['codename']!r} requires Android boot header_version={expected_hdr}, "
            f"but bundle is header_version={header_version}"
        )
    req_parts: set[str] = set(profile["required_partitions"])
    allowed_parts: set[str] = set(profile.get("allowed_partitions", req_parts))
    keep = keep_stock_partitions or set()
    missing = sorted(req_parts - planned_parts - keep)
    if missing:
        raise SystemExit(
            f"ERROR: trusted profile {profile['codename']!r} requires boot partition(s) missing from bundle: "
            f"{', '.join(missing)} (include them or explicitly pass --keep-stock-partition <name>)"
        )
    extra = sorted(planned_parts - allowed_parts)
    if extra:
        raise SystemExit(
            f"ERROR: trusted profile {profile['codename']!r} does not use boot partition(s): {', '.join(extra)}"
        )


def _load_trusted_profile(device: str) -> dict[str, Any] | None:
    """Return trusted metadata (products allowlist, avb_hash_footer) from devices/*/device.env, if present."""
    if not device or not re.fullmatch(r"[A-Za-z0-9._-]+", device):
        return None
    devices_dir = Path(__file__).resolve().parent.parent / "devices"
    direct = devices_dir / device / "device.env"
    if direct.is_file():
        return _parse_profile_env(direct)
    if devices_dir.is_dir():
        for env_path in sorted(devices_dir.glob("*/device.env")):
            prof = _parse_profile_env(env_path)
            if device in prof["products"]:
                return prof
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Flash headless-phone boot set and/or rootfs via fastboot.")
    parser.add_argument(
        "--boot-dir",
        type=Path,
        required=True,
        help="Directory containing boot images (and optional boot-manifest.json)",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Expected device codename to verify against fastboot product (defaults to boot-manifest.json device)",
    )
    parser.add_argument(
        "--slot",
        choices=["a", "b", "none"],
        default=None,
        help="Target A/B slot (`a`/`b`), or `none` for non-A/B devices (omit with --ram-boot)",
    )
    parser.add_argument(
        "--ram-boot",
        action="store_true",
        help="Non-destructive RAM-only shell boot (`fastboot boot boot.img`, requires SHELL_MODE=1 image)",
    )
    parser.add_argument(
        "--force-ram-boot",
        action="store_true",
        help="Allow --ram-boot even when vendor_boot/vendor_kernel_boot images exist in --boot-dir",
    )
    parser.add_argument(
        "--allow-storage-boot",
        action="store_true",
        help="Allow --ram-boot with a non-shell image that may mount userdata",
    )
    parser.add_argument(
        "--keep-stock-partition",
        action="append",
        choices=["init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"],
        default=[],
        help="Explicitly allow retaining an existing device boot partition omitted from the bundle (repeatable)",
    )
    parser.add_argument("--serial", default=None, help="Fastboot device serial (optional if only one device connected)")
    parser.add_argument("--userdata", type=Path, default=None, help="Optional rootfs image (.ext4 or .simg) to flash to userdata")
    parser.add_argument(
        "--distro",
        choices=["auto", *DISTROS],
        default="auto",
        help="Expected OS of --userdata (default: auto, read from the image); a different image is refused",
    )
    parser.add_argument(
        "--vbmeta",
        type=Path,
        default=None,
        help="Optional vbmeta.img to flash with --disable-verity --disable-verification on the target slot",
    )
    parser.add_argument("--config", type=Path, default=None, help="Optional YAML node config for pre-first-boot cloud-init seed")
    parser.add_argument("--hostname", default=None, help="Optional pre-first-boot hostname")
    parser.add_argument("--user", default=None, help="Optional admin username (default: admin; non-default locks factory user)")
    parser.add_argument("--password", default=None, help="Optional admin password override")
    parser.add_argument("--ssh-key", action="append", default=[], help="Optional SSH public key or .pub file (repeatable)")
    parser.add_argument("--disable-password-auth", action="store_true", help="Opt-in: disable SSH password auth (requires --ssh-key)")
    parser.add_argument("--wifi-mode", choices=["client", "ap"], default=None, help="Optional Wi-Fi mode: client (default) or ap (hotspot)")
    parser.add_argument("--wifi-ssid", default=None, help="Optional Wi-Fi SSID")
    parser.add_argument("--wifi-security", choices=["wpa2", "wpa3", "open"], default=None, help="Optional Wi-Fi security (wpa2, wpa3, open)")
    parser.add_argument("--wifi-psk", default=None, help="Optional Wi-Fi passphrase")
    parser.add_argument("--wifi-country", default=None, help="Optional 2-letter Wi-Fi regulatory country code")
    parser.add_argument("--wifi-ap-band", choices=["2.4ghz", "5ghz"], default=None, help="Optional AP band when --wifi-mode ap (2.4ghz or 5ghz)")
    parser.add_argument("--wifi-ap-ip", default=None, help="Optional AP IPv4 CIDR when --wifi-mode ap (default: 10.42.0.1/24)")
    parser.add_argument("--static-ip", default=None, help="Optional wired CIDR (e.g. 192.168.88.50/24)")
    parser.add_argument("--gateway", default=None, help="Optional default gateway for --static-ip")
    parser.add_argument("--dns", action="append", default=[], help="Optional DNS server IP (repeatable)")
    parser.add_argument("--reboot", action="store_true", help="Reboot device after flashing")
    parser.add_argument("--dry-run", action="store_true", help="Print fastboot commands without executing them")
    args = parser.parse_args(argv)

    # 1. Validate ALL local files and binary headers before touching fastboot.
    boot_dir = args.boot_dir
    plan, boot_meta = resolve_boot_plan(
        boot_dir,
        expected_device=args.device,
        keep_stock_partitions=set(args.keep_stock_partition),
        enforce_device_requirements=not args.ram_boot,
    )

    bundle_device = str(boot_meta.get("device") or "").strip()
    bundle_products: list[str] = list(boot_meta.get("fastboot_products") or [])
    trusted_profile = _load_trusted_profile(bundle_device) if bundle_device else None
    trusted_products = list(trusted_profile["products"]) if trusted_profile is not None else None
    require_avb_footer = bool(trusted_profile["avb_hash_footer"]) if trusted_profile is not None else False
    if trusted_products is not None:
        if bundle_products:
            untrusted = [p for p in bundle_products if p not in trusted_products]
            if untrusted:
                raise SystemExit(
                    f"ERROR: boot-manifest.json fastboot_products {bundle_products!r} widens trusted "
                    f"profile allowlist for {bundle_device!r} ({trusted_products!r}; unexpected: {untrusted!r})"
                )
            effective_products = list(dict.fromkeys([bundle_device, *bundle_products]))
        else:
            effective_products = trusted_products
    else:
        for alias in bundle_products:
            alias_profile = _load_trusted_profile(alias)
            if alias_profile is not None:
                raise SystemExit(
                    f"ERROR: boot-manifest.json device {bundle_device or '<unset>'!r} is not a trusted profile "
                    f"but lists fastboot_products alias {alias!r} belonging to trusted profile "
                    f"{alias_profile['codename']!r}"
                )
        effective_products = list(dict.fromkeys(([bundle_device] if bundle_device else []) + bundle_products))

    expected_device = (args.device or bundle_device or "").strip()
    override_profile = _load_trusted_profile(expected_device) if (not trusted_profile and expected_device) else None
    if override_profile is not None:
        if bundle_device and bundle_device not in override_profile["products"]:
            raise SystemExit(
                f"ERROR: --device {args.device!r} resolves to trusted profile {override_profile['codename']!r} "
                f"and conflicts with boot-manifest.json device {bundle_device!r}"
            )
        require_avb_footer = bool(override_profile["avb_hash_footer"])
    if args.device and bundle_device:
        if args.device not in effective_products:
            raise SystemExit(
                f"ERROR: --device {args.device!r} conflicts with boot-manifest.json device {bundle_device!r}"
            )
    if override_profile is not None and not bundle_device:
        allowed_products = list(override_profile["products"])
    else:
        allowed_products = effective_products if (not args.device or args.device == bundle_device) else []

    active_profile = trusted_profile or override_profile
    if active_profile is not None and not args.ram_boot:
        _enforce_trusted_profile_layout(
            active_profile,
            header_version=int(boot_meta["header_version"]),
            planned_parts={p for p, _ in plan},
            keep_stock_partitions=set(args.keep_stock_partition),
        )

    main_avb_orig_sizes: dict[str, int] = {}
    if require_avb_footer and not args.ram_boot:
        has_vkb = any(p == "vendor_kernel_boot" for p, _ in plan)
        for part, fpath in plan:
            try:
                avb_info = _verify_avb_bounded_image(
                    image_path=fpath,
                    expected_partition=part,
                    require_dtb=(part == "vendor_kernel_boot") if has_vkb else (part == "vendor_boot"),
                )
                main_avb_orig_sizes[part] = int(avb_info["original_image_size"])
            except (ValueError, struct.error, OSError) as exc:
                raise SystemExit(
                    f"ERROR: {expected_device or bundle_device} requires valid AVB v1.0 hash footers: {exc}"
                ) from exc

    if not args.ram_boot:
        plan_by_part = dict(plan)
        _validate_dtb_and_overlays_for_targets(
            plan_by_part,
            has_vkb="vendor_kernel_boot" in plan_by_part,
            boot_header_version=int(boot_meta.get("header_version") or 0),
            avb_orig_sizes=main_avb_orig_sizes,
            required_dtb_symbols=list(active_profile["required_dtb_symbols"]) if active_profile is not None else [],
            context_label=expected_device or bundle_device or "bundle",
        )

    if args.ram_boot:
        if args.userdata is not None or args.vbmeta is not None:
            raise SystemExit("ERROR: --ram-boot is non-destructive and cannot be combined with --userdata or --vbmeta")
        if args.slot is not None:
            raise SystemExit("ERROR: --ram-boot does not flash a slot; omit --slot")
        multi_vendor = any(p in ("vendor_boot", "vendor_kernel_boot", "init_boot") for p, _ in plan)
        if multi_vendor and not args.force_ram_boot:
            raise SystemExit(
                "ERROR: boot set includes split vendor/init_boot partitions; `fastboot boot boot.img` alone "
                "will not swap them (pass --force-ram-boot only if you intentionally want stock vendor/init_boot)"
            )
        boot_img_path = dict(plan)["boot"]
        if not _is_ram_boot_shell_only(boot_meta, boot_img_path) and not args.allow_storage_boot:
            raise SystemExit(
                "ERROR: --ram-boot requires boot.img itself to carry headless.shell=1 AND headless-phone's "
                "recovery /init ramdisk so internal userdata is never mounted; rebuild Header v2 with SHELL_MODE=1 "
                "or pass --allow-storage-boot explicitly"
            )
    else:
        if args.slot is None:
            raise SystemExit("ERROR: --slot {a,b,none} is required unless --ram-boot is specified")

    if args.vbmeta is not None and not args.vbmeta.is_file():
        raise SystemExit(f"ERROR: missing vbmeta image: {args.vbmeta}")
    if args.vbmeta is not None:
        vinfo = _parse_image_file(args.vbmeta)
        if vinfo.get("format") != "vbmeta":
            raise SystemExit(f"ERROR: {args.vbmeta} is not a valid AVB0 vbmeta image")

    has_seed_opts = any(
        [
            args.config,
            args.hostname,
            args.user,
            args.password is not None,
            args.ssh_key,
            args.disable_password_auth,
            args.wifi_mode,
            args.wifi_ssid,
            args.wifi_security,
            args.wifi_psk is not None,
            args.wifi_country,
            args.wifi_ap_band,
            args.wifi_ap_ip,
            args.static_ip,
            args.gateway,
            args.dns,
        ]
    )
    if has_seed_opts and args.userdata is None:
        raise SystemExit("ERROR: pre-boot provisioning flags require --userdata <rootfs.ext4>")
    if args.distro != "auto" and args.userdata is None:
        raise SystemExit("ERROR: --distro requires --userdata <rootfs.ext4>")
    if args.userdata is not None:
        ud_meta = validate_userdata_image(args.userdata, require_raw_ext4=has_seed_opts)
        if args.distro not in ("auto", ud_meta["distro"]):
            raise SystemExit(
                f"ERROR: --distro {args.distro} does not match userdata rootfs image {args.userdata}, "
                f"which is {ud_meta['distro']!r} (/etc/headless-phone/distro)"
            )
        expected_codename = (
            active_profile["codename"]
            if active_profile is not None
            else (expected_device.strip().lower() if expected_device else None)
        )
        _verify_userdata_device_marker(
            args.userdata,
            ud_meta.get("device_marker"),
            expected_codename,
            target_desc="flashing plan target",
        )

    fastboot = find_fastboot() if not args.dry_run else (shutil.which("fastboot") or "fastboot")
    pinned_serial = args.serial

    if args.ram_boot:
        if not args.dry_run:
            pinned_serial = resolve_pinned_fastboot_serial(fastboot, args.serial)
            preflight_fastboot_device(
                fastboot=fastboot,
                serial=pinned_serial,
                expected_device=expected_device,
                allowed_products=allowed_products,
                slot=None,
                ram_boot=True,
                flash_targets=[],
            )
        boot_img = dict(plan)["boot"]
        run_fb(fastboot, pinned_serial, ["boot", str(boot_img)], args.dry_run)
        return 0

    slot = args.slot
    assert slot is not None

    def part_name(base: str) -> str:
        return base if slot == "none" else f"{base}_{slot}"

    with tempfile.TemporaryDirectory(prefix="headless-flash-") as tmp:
        tmp_dir = Path(tmp)
        userdata_to_flash = args.userdata

        if has_seed_opts and args.userdata is not None:
            cfg = load_yaml_config(args.config) if args.config else {}
            if args.hostname:
                cfg["hostname"] = args.hostname
            if args.user:
                cfg["user"] = args.user
            if args.password is not None:
                cfg["password"] = args.password
            if args.disable_password_auth:
                cfg["disable_password_auth"] = True
            if args.wifi_mode:
                cfg["wifi_mode"] = args.wifi_mode
            if args.wifi_ssid:
                cfg["wifi_ssid"] = args.wifi_ssid
            if args.wifi_security:
                cfg["wifi_security"] = args.wifi_security
            if args.wifi_psk is not None:
                cfg["wifi_psk"] = args.wifi_psk
            if args.wifi_country:
                cfg["wifi_country"] = args.wifi_country
            if args.wifi_ap_band:
                cfg["wifi_ap_band"] = args.wifi_ap_band
            if args.wifi_ap_ip:
                cfg["wifi_ap_ip"] = args.wifi_ap_ip
            if args.static_ip:
                cfg["static_ip"] = args.static_ip
            if args.gateway:
                cfg["gateway"] = args.gateway
            if args.dns:
                cfg["dns"] = list(cfg.get("dns") or []) + list(args.dns)
            keys = list(cfg.get("ssh_authorized_keys") or [])
            for item in args.ssh_key:
                p = Path(item)
                keys.append(p.read_text(encoding="utf-8").strip() if p.is_file() else item.strip())
            if keys:
                cfg["ssh_authorized_keys"] = keys

            files = build_seed(cfg, image_factory_user=ud_meta.get("factory_user"), distro=ud_meta["distro"])
            write_seed_dir(tmp_dir, files)

            if not args.dry_run:
                userdata_to_flash = inject_seed_into_ext4(args.userdata, tmp_dir, files)
            else:
                print(f"[dry-run] would inject NoCloud seed ({', '.join(files)}) into {args.userdata}")

        flash_targets: list[tuple[str, Path]] = []
        if args.vbmeta is not None:
            flash_targets.append((part_name("vbmeta"), args.vbmeta))
        for part, fpath in plan:
            flash_targets.append((part_name(part), fpath))
        if userdata_to_flash is not None:
            flash_targets.append(("userdata", userdata_to_flash))

        # 2. Preflight the complete plan against ONE pinned fastboot device BEFORE the first write.
        if not args.dry_run:
            pinned_serial = resolve_pinned_fastboot_serial(fastboot, args.serial)
            preflight_fastboot_device(
                fastboot=fastboot,
                serial=pinned_serial,
                expected_device=expected_device,
                allowed_products=allowed_products,
                slot=slot,
                ram_boot=False,
                flash_targets=flash_targets,
                planned_boot_parts={p for p, _ in plan},
                keep_stock_partitions=set(args.keep_stock_partition),
                require_avb_footer=require_avb_footer,
            )

        if args.vbmeta is not None:
            run_fb(
                fastboot,
                pinned_serial,
                ["--disable-verity", "--disable-verification", "flash", part_name("vbmeta"), str(args.vbmeta)],
                args.dry_run,
            )

        for part, fpath in plan:
            run_fb(fastboot, pinned_serial, ["flash", part_name(part), str(fpath)], args.dry_run)

        if userdata_to_flash is not None:
            run_fb(fastboot, pinned_serial, ["flash", "userdata", str(userdata_to_flash)], args.dry_run)

        if slot != "none":
            run_fb(fastboot, pinned_serial, [f"--set-active={slot}"], args.dry_run)
        if args.reboot:
            run_fb(fastboot, pinned_serial, ["reboot"], args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
