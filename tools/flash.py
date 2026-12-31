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
import zlib
from pathlib import Path
from typing import Any

from avb_footer import verify_hash_footer
from mkconfig import DEFAULT_DISTRO, DISTROS, LEGACY_FACTORY_USER, USERNAME_RE, build_seed, load_yaml_config, write_seed_dir
from triage import (
    _parse_int_size,
    classify_fastboot_layout,
    list_fastboot_devices,
    parse_boot_image_stream,
    parse_fastboot_getvar,
    verify_dtb_and_overlays,
)
from verify_device_profiles import parse_env_file

SEED_EXT4_DIR = "/var/lib/cloud/seed/nocloud"
ALLOWED_BOOT_PARTITIONS = ("boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo")
DEVICE_REQUIRED_BOOT_PARTITIONS: dict[str, tuple[str, ...]] = {
    "rango": ("boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"),
}
SPARSE_HEADER_MAGIC = 0xED26FF3A
MAX_INITRAMFS_DECOMPRESSED = 64 * 1024 * 1024
LZ4_LEGACY_MAGIC = 0x184C2102
LZ4_LEGACY_BLOCK_MAX = 8 * 1024 * 1024
LZ4_LEGACY_COMPRESS_BOUND = LZ4_LEGACY_BLOCK_MAX + (LZ4_LEGACY_BLOCK_MAX // 255) + 16
REPO_RECOVERY_INIT_PATH = Path(__file__).resolve().parent.parent / "initramfs" / "init"


def find_fastboot() -> str:
    exe = "fastboot.exe" if platform.system() == "Windows" else "fastboot"
    hit = shutil.which(exe) or shutil.which("fastboot")
    if hit:
        return hit
    candidates: list[Path] = []
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / exe)
        candidates.append(Path("C:/platform-tools") / exe)
    else:
        candidates.extend(
            [
                Path.home() / "Android" / "Sdk" / "platform-tools" / exe,
                Path("/usr/lib/android-sdk/platform-tools") / exe,
            ]
        )
    for p in candidates:
        if p.is_file():
            return str(p)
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
    res = subprocess.run(["wsl", "wslpath", "-a", p.resolve().as_posix()], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def run_debugfs(is_win: bool, args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = (["wsl", "debugfs"] if is_win else ["debugfs"]) + args
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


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
            _validate_ext4_superblock_geometry(sb_bytes, logical_size, path)
            dev_raw = _read_ext4_small_file_from_reader(read_sparse_at, logical_size, "/etc/headless-phone/device")
            device_marker = dev_raw.decode("utf-8", errors="replace").strip().lower() if dev_raw is not None else None
            factory_user = _resolve_ext4_factory_user_from_reader(read_sparse_at, logical_size, path)
            distro = _resolve_ext4_distro_from_reader(read_sparse_at, logical_size, path)
            return {
                "format": "sparse",
                "payload_size": logical_size,
                "device_marker": device_marker or None,
                "factory_user": factory_user,
                "distro": distro,
            }

        if path.suffix.lower() == ".simg":
            raise SystemExit(f"ERROR: {path} has a .simg extension but does not start with Android sparse magic")
        if raw_size < 2048:
            raise SystemExit(
                f"ERROR: userdata image {path} ({raw_size} bytes) is too small to be a valid ext4 filesystem"
            )
        fp.seek(1024)
        sb_bytes = fp.read(1024)
        _validate_ext4_superblock_geometry(sb_bytes, raw_size, path)

        def read_raw_at(off: int, length: int) -> bytes | None:
            if off < 0 or off + length > raw_size:
                return None
            fp.seek(off)
            data = fp.read(length)
            return data if len(data) == length else None

        dev_raw = _read_ext4_small_file_from_reader(read_raw_at, raw_size, "/etc/headless-phone/device")
        device_marker = dev_raw.decode("utf-8", errors="replace").strip().lower() if dev_raw is not None else None
        factory_user = _resolve_ext4_factory_user_from_reader(read_raw_at, raw_size, path)
        distro = _resolve_ext4_distro_from_reader(read_raw_at, raw_size, path)
        return {
            "format": "ext4",
            "payload_size": raw_size,
            "device_marker": device_marker or None,
            "factory_user": factory_user,
            "distro": distro,
        }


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
    avb_info = verify_hash_footer(
        image_path=image_path,
        expected_partition=expected_partition,
        expected_partition_size=expected_partition_size,
    )
    orig_sz = int(avb_info["original_image_size"])
    with image_path.open("rb") as fp:
        bounded = parse_boot_image_stream(fp, name=image_path.name, max_size=orig_sz)
    if expected_partition in ("vendor_boot", "vendor_kernel_boot") and require_dtb:
        if int(bounded.get("dtb_size") or 0) <= 0 or not bounded.get("dtb_valid"):
            raise ValueError(
                f"{image_path.name}: {expected_partition} has missing or invalid base FDT DTB within original_image_size"
            )
    elif expected_partition == "boot" and bounded.get("header_version") == 2:
        if int(bounded.get("dtb_size") or 0) <= 0 or not bounded.get("dtb_valid"):
            raise ValueError(
                f"{image_path.name}: boot Header v2 image has missing or invalid base FDT DTB within original_image_size"
            )
    elif expected_partition == "dtbo":
        if int(bounded.get("entry_count") or 0) <= 0 or not bounded.get("all_entries_valid_fdt"):
            raise ValueError(f"{image_path.name}: dtbo has 0 entries or invalid FDT overlay payload within original_image_size")
    return avb_info


def _validate_boot_plan_binaries(
    plan: list[tuple[str, Path]],
    expected_hdr_ver: int | None,
    keep_stock_partitions: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Validate actual binary headers and cross-partition completeness of a boot image set."""
    by_part = dict(plan)
    if "boot" not in by_part:
        raise SystemExit("ERROR: boot set must include a 'boot' partition image")

    parsed: dict[str, dict[str, Any]] = {}
    for part, fpath in plan:
        info = _parse_image_file(fpath)
        parsed[part] = info
        if part == "boot":
            if info.get("format") != "boot":
                raise SystemExit(f"ERROR: {fpath} is not an ANDROID! boot image")
            if info.get("kernel_size", 0) <= 0:
                raise SystemExit(f"ERROR: {fpath} has kernel_size=0")
        elif part == "init_boot":
            if info.get("format") != "boot":
                raise SystemExit(f"ERROR: {fpath} is not an ANDROID! init_boot image")
            if info.get("header_version", 0) != 4:
                raise SystemExit(
                    f"ERROR: {fpath} has header_version={info.get('header_version')} (init_boot requires header_version=4)"
                )
            if info.get("kernel_size", 0) != 0 or info.get("ramdisk_size", 0) <= 0:
                raise SystemExit(f"ERROR: {fpath} must be ramdisk-only (kernel_size=0, ramdisk_size>0)")
        elif part in ("vendor_boot", "vendor_kernel_boot"):
            if info.get("format") != "vendor_boot":
                raise SystemExit(f"ERROR: {fpath} is not a VNDRBOOT image")
        elif part == "dtbo":
            if info.get("format") != "dtbo":
                raise SystemExit(f"ERROR: {fpath} is not a valid DTBO image")
            if int(info.get("entry_count") or 0) <= 0:
                raise SystemExit(f"ERROR: {fpath} contains 0 DTBO overlay entries")
            if not info.get("all_entries_valid_fdt"):
                raise SystemExit(f"ERROR: {fpath} contains an invalid FDT overlay entry (expected 0xd00dfeed)")

    boot_hdr = parsed["boot"]["header_version"]
    if expected_hdr_ver is not None and boot_hdr != expected_hdr_ver:
        raise SystemExit(
            f"ERROR: boot-manifest.json declares boot_header_version={expected_hdr_ver}, "
            f"but {by_part['boot']} is actually header_version={boot_hdr}"
        )

    if "init_boot" in parsed and boot_hdr != 4:
        raise SystemExit(
            f"ERROR: init_boot requires boot header_version=4 (boot.img is header_version={boot_hdr})"
        )
    if "vendor_kernel_boot" in parsed and boot_hdr != 4:
        raise SystemExit(
            f"ERROR: vendor_kernel_boot requires boot header_version=4 (boot.img is header_version={boot_hdr})"
        )

    for vpart in ("vendor_boot", "vendor_kernel_boot"):
        if vpart in parsed and parsed[vpart]["header_version"] != boot_hdr:
            raise SystemExit(
                f"ERROR: {vpart} header_version={parsed[vpart]['header_version']} "
                f"does not match boot header_version={boot_hdr}"
            )

    boot_rd_size = parsed["boot"].get("ramdisk_size", 0)
    if boot_hdr < 3:
        if boot_rd_size <= 0:
            raise SystemExit(f"ERROR: Header v{boot_hdr} boot image {by_part['boot']} has ramdisk_size=0")
        if boot_hdr == 2 and parsed["boot"].get("dtb_size", 0) <= 0:
            raise SystemExit(f"ERROR: Header v2 boot image {by_part['boot']} has dtb_size=0")
        forbidden = [p for p in ("init_boot", "vendor_boot", "vendor_kernel_boot") if p in parsed]
        if forbidden:
            raise SystemExit(f"ERROR: Header v{boot_hdr} boot set cannot include split partitions {forbidden}")
    else:
        keeps_stock_vendor_boot = "vendor_boot" in (keep_stock_partitions or set()) and "init_boot" in parsed
        if "vendor_boot" not in parsed and "vendor_kernel_boot" not in parsed and not keeps_stock_vendor_boot:
            raise SystemExit(
                f"ERROR: Header v{boot_hdr} boot set is incomplete (missing vendor_boot or vendor_kernel_boot; "
                "pass --keep-stock-partition vendor_boot only for a device that boots with the stock one)"
            )
        dtb_part = (
            "vendor_kernel_boot"
            if "vendor_kernel_boot" in parsed
            else ("vendor_boot" if "vendor_boot" in parsed else None)
        )
        if dtb_part is not None:
            if int(parsed[dtb_part].get("dtb_size") or 0) <= 0 or not parsed[dtb_part].get("dtb_valid"):
                raise SystemExit(
                    f"ERROR: {by_part[dtb_part]} is missing a valid base FDT DTB (dtb_size={parsed[dtb_part].get('dtb_size', 0)})"
                )
        if boot_rd_size == 0 and "init_boot" not in parsed:
            raise SystemExit(
                f"ERROR: kernel-only Header v{boot_hdr} boot.img (ramdisk_size=0) requires init_boot.img"
            )
        if boot_rd_size > 0 and "init_boot" in parsed:
            raise SystemExit(
                f"ERROR: boot.img already carries a ramdisk (ramdisk_size={boot_rd_size}) alongside init_boot.img"
            )

    return parsed


def _required_partitions_for_device(device: str) -> tuple[str, ...]:
    """Return device-specific mandatory boot partitions when defined."""
    dev = device.strip()
    if not dev:
        return ()
    if dev in DEVICE_REQUIRED_BOOT_PARTITIONS:
        return DEVICE_REQUIRED_BOOT_PARTITIONS[dev]
    env_path = Path(__file__).resolve().parent.parent / "devices" / dev / "device.env"
    if env_path.is_file():
        try:
            vals = parse_env_file(env_path.read_text(encoding="utf-8"), source_label=str(env_path), strict=True)
        except OSError:
            return ()
        except ValueError as exc:
            raise SystemExit(f"ERROR: invalid device profile {env_path}: {exc}") from exc
        if vals.get("HAS_VENDOR_KERNEL_BOOT") == "1":
            req = ["boot"]
            if vals.get("HAS_INIT_BOOT") == "1":
                req.append("init_boot")
            if vals.get("HAS_VENDOR_BOOT", "1") == "1":
                req.append("vendor_boot")
            req.append("vendor_kernel_boot")
            if vals.get("HAS_DTBO", "1") == "1":
                req.append("dtbo")
            return tuple(req)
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

        parsed = _validate_boot_plan_binaries(plan, hdr_ver, keep_stock_partitions)
        shell_mode = manifest.get("shell_mode")
        device_raw = manifest.get("device")
        if device_raw is not None and not isinstance(device_raw, str):
            raise SystemExit(f"ERROR: invalid device in boot-manifest.json: {device_raw!r}")
        device_name = (device_raw or "").strip()
        effective_device = (expected_device or device_name or "").strip()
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
        if not (has_vboot or has_vkboot):
            raise SystemExit(f"ERROR: missing required vendor boot image: {boot_dir / 'vendor_boot.img'}")
        if has_init:
            plan.append(("init_boot", boot_dir / "init_boot.img"))
        if has_vboot:
            plan.append(("vendor_boot", boot_dir / "vendor_boot.img"))
        if has_vkboot:
            plan.append(("vendor_kernel_boot", boot_dir / "vendor_kernel_boot.img"))
        if has_dtbo:
            plan.append(("dtbo", boot_dir / "dtbo.img"))

    parsed = _validate_boot_plan_binaries(plan, expected_hdr_ver=hdr_ver)
    if enforce_device_requirements and expected_device:
        _enforce_device_required_boot_partitions(plan, expected_device, keep_stock_partitions)
    return plan, {
        "device": "",
        "fastboot_products": [],
        "header_version": hdr_ver,
        "shell_mode": None,
        "parsed": parsed,
    }


def _parse_linux_cmdline(cmdline: str) -> tuple[list[tuple[str, str | None, str]], bool]:
    """Parse a Linux kernel command line following lib/cmdline.c next_arg().

    Returns (args, has_unclosed_quote) where each entry is (param, val, raw_token).
    """
    out: list[tuple[str, str | None, str]] = []
    n = len(cmdline)
    pos = 0
    unclosed = False

    while pos < n:
        while pos < n and cmdline[pos] in " \t\n\r\v\f":
            pos += 1
        if pos >= n:
            break

        raw_start = pos
        quoted = False
        in_quote = False
        if cmdline[pos] == '"':
            pos += 1
            quoted = True
            in_quote = True

        arg_start = pos
        equals = -1
        while pos < n:
            ch = cmdline[pos]
            if ch in " \t\n\r\v\f" and not in_quote:
                break
            if equals < 0 and ch == "=":
                equals = pos - arg_start
            if ch == '"':
                in_quote = not in_quote
            pos += 1

        if in_quote:
            unclosed = True

        raw_token = cmdline[raw_start:pos]
        arg = cmdline[arg_start:pos]
        if equals < 0:
            if quoted and arg.endswith('"'):
                arg = arg[:-1]
            out.append((arg, None, raw_token))
        else:
            param = arg[:equals]
            val = arg[equals + 1 :]
            if val.startswith('"'):
                val = val[1:]
                if val.endswith('"'):
                    val = val[:-1]
            elif quoted and val.endswith('"'):
                val = val[:-1]
            out.append((param, val, raw_token))

    return out, unclosed


def _parse_cpio_stream(cpio_bytes: bytes, start_pos: int, state: dict[str, Any]) -> int | None:
    """Parse one complete SVR4 newc CPIO archive through TRAILER!!! with strict canonical path rules.

    Rejects ambiguous paths (leading/trailing slashes, empty segments, `.` or `..` components such
    as `init/.`) and duplicate `/init` entries so verification can never diverge from Linux
    init/initramfs.c extraction semantics.
    """
    pos = start_pos
    total = len(cpio_bytes)
    while pos + 110 <= total:
        magic = cpio_bytes[pos : pos + 6]
        if magic not in (b"070701", b"070702"):
            return None
        try:
            mode = int(cpio_bytes[pos + 14 : pos + 22], 16)
            nlink = int(cpio_bytes[pos + 38 : pos + 46], 16)
            filesize = int(cpio_bytes[pos + 54 : pos + 62], 16)
            namesize = int(cpio_bytes[pos + 94 : pos + 102], 16)
            c_check = int(cpio_bytes[pos + 102 : pos + 110], 16)
        except ValueError:
            return None
        if namesize <= 0 or pos + 110 + namesize > total:
            return None
        if cpio_bytes[pos + 110 + namesize - 1] != 0:
            return None
        raw_name = cpio_bytes[pos + 110 : pos + 110 + namesize - 1]
        if b"\x00" in raw_name:
            return None
        name = raw_name.decode("utf-8", errors="surrogateescape")
        data_start = pos + ((110 + namesize + 3) & ~3)
        data_end = data_start + filesize
        if data_end > total:
            return None
        next_pos = data_start + ((filesize + 3) & ~3)
        if next_pos > total:
            if filesize != 0:
                return None
            next_pos = total

        # Validate SVR4 CRC (`070702`) 32-bit unsigned byte-sum checksum on regular files
        # matching Linux init/initramfs.c do_header()/do_copy().
        if magic == b"070702" and (mode & 0o170000) == 0o100000:
            if (sum(cpio_bytes[data_start:data_end]) & 0xFFFFFFFF) != c_check:
                return None

        if name == "TRAILER!!!":
            if filesize != 0:
                return None
            return next_pos

        if name == ".":
            if (mode & 0o170000) != 0o040000:
                return None
            pos = next_pos
            continue

        # Allow at most one optional leading "./", then require strictly canonical segments
        # (no leading/trailing "/", no "//", no "." or ".." components like "init/.").
        clean = name[2:] if name.startswith("./") else name
        if not clean or clean.startswith("/") or clean.endswith("/"):
            return None
        parts = clean.split("/")
        if any(p in ("", ".", "..") for p in parts):
            return None

        # Reject any entry traversing a previously extracted archive symlink (including across
        # concatenated members), since Linux init/initramfs.c follows parent symlinks and could
        # redirect a differently named entry onto /init.
        symlinks: set[str] = state["symlinks"]
        for depth in range(1, len(parts)):
            if "/".join(parts[:depth]) in symlinks:
                return None

        entry_path = "/".join(parts)
        is_symlink = (mode & 0o170000) == 0o120000
        if is_symlink:
            symlinks.add(entry_path)

        if parts[0] == "init":
            if len(parts) > 1:
                return None
            state["init_count"] += 1
            if state["init_count"] > 1:
                return None
            is_regular = (mode & 0o170000) == 0o100000
            is_exec = (mode & 0o111) != 0
            if is_regular and is_exec and nlink == 1:
                state["init_bytes"] = cpio_bytes[data_start:data_end]
                state["init_valid"] = True
            else:
                state["init_bytes"] = None
                state["init_valid"] = False

        pos = next_pos
    return None


def _consume_cpio_buffer(buf: bytes, state: dict[str, Any]) -> bool:
    """Parse one or more concatenated SVR4 newc/crc CPIO archives from a decompressed member.

    Matches Linux init/initramfs.c: decompressed streams begin in Start state (byte 0 must be
    a valid CPIO header with no leading NULs), and any subsequent archive after TRAILER!!!
    must start on a 4-byte boundary (do_reset checks `this_header & 3`).
    """
    pos = 0
    total = len(buf)
    if total < 6 or buf[:6] not in (b"070701", b"070702"):
        return False
    found_any = False
    while pos < total:
        if found_any:
            while pos < total and buf[pos] == 0:
                pos += 1
            if pos >= total:
                break
            if (pos & 3) != 0:
                return False
        if buf[pos : pos + 6] not in (b"070701", b"070702"):
            return False
        nxt = _parse_cpio_stream(buf, pos, state)
        if nxt is None or nxt <= pos:
            return False
        found_any = True
        pos = nxt
    return found_any


def _lz4_decompress_block(src: bytes, max_output: int) -> bytes | None:
    """Pure-Python LZ4_decompress_safe enforcing max_output DURING decompression
    and Linux lib/lz4/lz4_decompress.c block-end constraints (LASTLITERALS=5, MFLIMIT=12)."""
    out = bytearray()
    i = 0
    n = len(src)
    if n == 0:
        return None
    has_match = False
    while i < n:
        token = src[i]
        i += 1

        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if i >= n:
                    return None
                b = src[i]
                i += 1
                lit_len += b
                if len(out) + lit_len > max_output:
                    return None
                if b != 255:
                    break
        if i + lit_len > n or len(out) + lit_len > max_output:
            return None
        out.extend(src[i : i + lit_len])
        i += lit_len

        # Per LZ4 block format & Linux lib/lz4/lz4_decompress.c:
        # - The last sequence contains only literals (low token nibble == 0).
        # - Whenever a block contains any match, the final sequence must contain >= 5 literals (LASTLITERALS).
        if i == n:
            if (token & 0x0F) != 0:
                return None
            if has_match and lit_len < 5:
                return None
            return bytes(out)

        # Before a match: Linux checks `ip + length > iend - (2 + 1 + LASTLITERALS)` and `cpy > oend - MFLIMIT`.
        if (n - i) < 8 or len(out) > LZ4_LEGACY_BLOCK_MAX - 12:
            return None

        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            return None

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if i >= n:
                    return None
                b = src[i]
                i += 1
                match_len += b
                if len(out) + match_len > max_output:
                    return None
                if b != 255:
                    break
        # After reading match length, at least 1 final token + 5 LASTLITERALS must remain in src,
        # and the match cannot extend into the last 5 bytes of the 8 MiB block buffer.
        if (n - i) < 6 or len(out) + match_len > min(max_output, LZ4_LEGACY_BLOCK_MAX - 5):
            return None

        start = len(out) - offset
        if offset >= match_len:
            out.extend(out[start : start + match_len])
        else:
            pattern = bytes(out[start:])
            reps, rem = divmod(match_len, offset)
            out.extend(pattern * reps)
            if rem:
                out.extend(pattern[:rem])
        has_match = True
    # A valid LZ4 block cannot end immediately after a match sequence without a final literal sequence.
    return None


def _decompress_lz4_legacy_stream(
    raw_rd: bytes,
    start_pos: int,
    max_output: int,
) -> tuple[bytes, int] | None:
    """Decompress a Linux legacy LZ4 (0x184c2102) initramfs member matching lib/decompress_unlz4.c.

    Enforces max_output during block-by-block decoding and stops cleanly at EOF, <4 trailing bytes
    (which the outer loop verifies are NUL padding), or a 4-byte zero sentinel (`0x00000000`).
    """
    total = len(raw_rd)
    if start_pos + 4 > total or struct.unpack_from("<I", raw_rd, start_pos)[0] != LZ4_LEGACY_MAGIC:
        return None
    p = start_pos + 4
    chunks: list[bytes] = []
    out_len = 0
    decoded_blocks = 0

    while p < total:
        if total - p < 4:
            # Matches Linux lib/decompress_unlz4.c (!fill && size < 4 -> goto exit_3):
            # outer loop accepts 1..3 trailing NUL padding bytes and rejects non-NUL garbage.
            break
        chunksize = struct.unpack_from("<I", raw_rd, p)[0]
        if chunksize == LZ4_LEGACY_MAGIC:
            p += 4
            continue
        p += 4
        if chunksize == 0:
            # Matches Linux lib/decompress_unlz4.c zero-padding sentinel.
            break
        if chunksize > LZ4_LEGACY_COMPRESS_BOUND or p + chunksize > total:
            return None
        rem_budget = max_output - out_len
        if rem_budget <= 0:
            return None
        blk_cap = min(LZ4_LEGACY_BLOCK_MAX, rem_budget)
        dec = _lz4_decompress_block(raw_rd[p : p + chunksize], blk_cap)
        if dec is None:
            return None
        out_len += len(dec)
        chunks.append(dec)
        decoded_blocks += 1
        p += chunksize

    if decoded_blocks == 0:
        return None
    return b"".join(chunks), p


def _decompress_gzip_member_bounded(
    raw_rd: bytes,
    start_pos: int,
    max_output: int,
) -> tuple[bytes, int] | None:
    """Decompress one gzip member with strict streaming output cap enforcement."""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    out_len = 0
    cur = start_pos
    total = len(raw_rd)

    try:
        while not decomp.eof:
            if decomp.unconsumed_tail:
                src = decomp.unconsumed_tail
            else:
                if cur >= total:
                    return None
                src = raw_rd[cur : cur + 65536]
                cur += len(src)
            budget = max_output - out_len
            if budget < 0:
                return None
            piece = decomp.decompress(src, budget + 1)
            out_len += len(piece)
            if out_len > max_output:
                return None
            if piece:
                chunks.append(piece)
            if decomp.unconsumed_tail and not decomp.eof:
                return None
    except zlib.error:
        return None

    end_pos = cur - len(decomp.unused_data)
    if end_pos <= start_pos:
        return None
    return b"".join(chunks), end_pos


def _extract_initramfs_init(raw_rd: bytes) -> bytes | None:
    """Validate an entire Linux initramfs buffer (raw CPIO, gzip, legacy LZ4 0x184c2102,
    and concatenated/NUL-padded streams) with strict cumulative memory bounds, returning
    the unique effective `/init` regular-file payload or None on any ambiguity or error."""
    state: dict[str, Any] = {"init_bytes": None, "init_valid": False, "init_count": 0, "symlinks": set()}
    pos = 0
    total = len(raw_rd)
    parsed_any = False
    total_decompressed = 0

    while pos < total:
        while pos < total and raw_rd[pos] == 0:
            pos += 1
        if pos >= total:
            break

        if raw_rd[pos : pos + 6] in (b"070701", b"070702"):
            # Matches Linux init/initramfs.c unpack_to_rootfs(): raw CPIO headers must be 4-byte aligned.
            if (pos & 3) != 0:
                return None
            nxt = _parse_cpio_stream(raw_rd, pos, state)
            if nxt is None or nxt <= pos:
                return None
            parsed_any = True
            pos = nxt
            continue

        if raw_rd[pos : pos + 2] == b"\x1f\x8b":
            rem_cap = MAX_INITRAMFS_DECOMPRESSED - total_decompressed
            res = _decompress_gzip_member_bounded(raw_rd, pos, rem_cap)
            if res is None:
                return None
            payload, end_pos = res
            total_decompressed += len(payload)
            if not _consume_cpio_buffer(payload, state):
                return None
            parsed_any = True
            pos = end_pos
            continue

        if raw_rd[pos : pos + 4] == b"\x02\x21\x4c\x18":
            rem_cap = MAX_INITRAMFS_DECOMPRESSED - total_decompressed
            res = _decompress_lz4_legacy_stream(raw_rd, pos, rem_cap)
            if res is None:
                return None
            payload, end_pos = res
            total_decompressed += len(payload)
            if not _consume_cpio_buffer(payload, state):
                return None
            parsed_any = True
            pos = end_pos
            continue

        # Unknown compressor (including modern LZ4 frame 0x184d2204 not supported by Linux
        # lib/decompress.c) or trailing garbage -> fail closed.
        return None

    if not parsed_any or state["init_count"] != 1 or not state["init_valid"]:
        return None
    return state["init_bytes"]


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
            ud_dev = ud_info.get("device_marker")
            target_codename = (
                connected_profile["codename"]
                if connected_profile is not None
                else (expected_device.strip().lower() if expected_device else None)
            )
            if target_codename:
                if not ud_dev:
                    raise SystemExit(
                        f"ERROR: userdata rootfs image {fpath} is missing readable /etc/headless-phone/device "
                        f"(expected {target_codename!r}); refusing to flash unverified rootfs image"
                    )
                if ud_dev != target_codename:
                    raise SystemExit(
                        f"ERROR: userdata rootfs image {fpath} targets device {ud_dev!r}, "
                        f"but connected target device is {target_codename!r} (refusing mismatched rootfs)"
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
    dtb_holder: str | None = None
    if has_vkb_all and "vendor_kernel_boot" in target_by_base:
        dtb_holder = "vendor_kernel_boot"
    elif not has_vkb_all and "vendor_boot" in target_by_base:
        dtb_holder = "vendor_boot"
    elif (
        not has_vkb_all
        and "vendor_boot" not in target_by_base
        and "boot" in target_by_base
        and connected_profile is not None
        and connected_profile.get("boot_header_version") == 2
    ):
        dtb_holder = "boot"
    if dtb_holder is not None and (req_dtb_syms or "dtbo" in target_by_base):
        try:
            verify_dtb_and_overlays(
                target_by_base[dtb_holder],
                target_by_base.get("dtbo"),
                vendor_boot_max_size=avb_orig_sizes.get(dtb_holder),
                dtbo_max_size=avb_orig_sizes.get("dtbo"),
                required_dtb_symbols=req_dtb_syms,
            )
        except (ValueError, struct.error, OSError) as exc:
            raise SystemExit(
                f"ERROR: DTB/DTBO validation failed for {actual_product or expected_device} on {serial}: {exc}"
            ) from exc

    return layout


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
        has_vkb_plan = "vendor_kernel_boot" in plan_by_part
        req_dtb_syms_plan = list(active_profile["required_dtb_symbols"]) if active_profile is not None else []
        dtb_holder = (
            "vendor_kernel_boot"
            if has_vkb_plan
            else (
                "vendor_boot"
                if "vendor_boot" in plan_by_part
                else ("boot" if int(boot_meta.get("header_version") or 0) == 2 else None)
            )
        )
        if dtb_holder is not None and (req_dtb_syms_plan or "dtbo" in plan_by_part):
            try:
                verify_dtb_and_overlays(
                    plan_by_part[dtb_holder],
                    plan_by_part.get("dtbo"),
                    vendor_boot_max_size=main_avb_orig_sizes.get(dtb_holder),
                    dtbo_max_size=main_avb_orig_sizes.get("dtbo"),
                    required_dtb_symbols=req_dtb_syms_plan,
                )
            except (ValueError, struct.error, OSError) as exc:
                raise SystemExit(
                    f"ERROR: DTB/DTBO validation failed for {expected_device or bundle_device or 'bundle'}: {exc}"
                ) from exc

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

    if args.userdata is not None and not args.userdata.is_file():
        raise SystemExit(f"ERROR: missing userdata image: {args.userdata}")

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
        ud_dev = ud_meta.get("device_marker")
        expected_codename = (
            active_profile["codename"]
            if active_profile is not None
            else (expected_device.strip().lower() if expected_device else None)
        )
        if expected_codename:
            if not ud_dev:
                raise SystemExit(
                    f"ERROR: userdata rootfs image {args.userdata} is missing readable /etc/headless-phone/device "
                    f"(expected {expected_codename!r}); refusing to flash unverified rootfs image"
                )
            if ud_dev != expected_codename:
                raise SystemExit(
                    f"ERROR: userdata rootfs image {args.userdata} targets device {ud_dev!r}, "
                    f"but flashing plan targets {expected_codename!r} (refusing mismatched rootfs)"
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
            if args.userdata.suffix == ".simg":
                raise SystemExit("ERROR: pass the raw .ext4 rootfs image (not .simg) when injecting pre-boot config")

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
