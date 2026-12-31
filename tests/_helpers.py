"""Shared test harness and synthetic fixture library for headless-phone Python tests.

Provides:
- `load_script_module` for loading extensionless CLIs and Python modules safely.
- Synthetic Android boot image (v2/v3/v4), vendor_boot, DTBO, VBMeta,
  SVR4 CPIO, legacy LZ4, and FDT fixtures.
- Synthetic GPT disk (primary+backup) and Pixel `devinfo` fixtures.
- Cached ephemeral GPG key generator, quiet HTTP request handler, and legacy
  migration tree seeder for APT/pacman repo & package tests.
- Shared Bionic system-slot fallback mocks, V4L2/WAVE6 video mock trees,
  Linux 6.18 serial-base BT UART sysfs builder, power_supply sysfs fixtures
  (including `xun` bq27421-0 / bq25890-charger-0), and Buenos Edge TPU mock tree.
- Shared source hygiene assertions (LF endings, zero ELF blobs, no RFC1918 leaks).
"""

from __future__ import annotations

import atexit
import gzip
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
import zipfile
import zlib
from typing import Any, Callable, Iterable, Mapping, Sequence
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# 1. Script / module loader (F0764)
# ---------------------------------------------------------------------------


def load_script_module(
    path_or_rel: pathlib.Path | str,
    module_name: str | None = None,
) -> types.ModuleType:
    """Load an extensionless script or `.py` file with `sys.modules` registration."""
    path = pathlib.Path(path_or_rel)
    if not path.is_absolute():
        path = REPO_ROOT / path
    if module_name is None:
        try:
            rel = path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
        except ValueError:
            rel = path.name
        module_name = "headless_test_" + re.sub(r"[^A-Za-z0-9_]+", "_", rel).strip("_")
    loader = importlib.machinery.SourceFileLoader(module_name, str(path))
    spec = importlib.util.spec_from_file_location(module_name, path, loader=loader)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    old_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = old_dont_write
    return mod


# ---------------------------------------------------------------------------
# 2. Android bootimg, CPIO newc, LZ4-legacy, FDT, DTBO, VBMeta, AVBf (F0765)
# ---------------------------------------------------------------------------

LZ4_LEGACY_MAGIC = 0x184C2102
DTBO_MAGIC = 0xD7B7AB1E
AVB_VBMETA_FLAGS_OFFSET = 120

# Real 72-byte FDT compiled by `dtc -I dts -O dtb` from `/dts-v1/; / {};`
DTC_MINIMAL_FDT = bytes.fromhex(
    "d00dfeed00000048000000380000004800000028000000110000001000000000"
    "0000000000000010000000000000000000000000000000000000000100000000"
    "0000000200000009"
)

HEADLESS_INIT_SCRIPT = (
    b"#!/bin/busybox sh\n"
    b"# headless-phone minimal init\n"
    b"echo '[headless-init] booting'\n"
    b"ROOT_PART=userdata # headless.root_part=userdata\n"
    b"exec /bin/busybox switch_root /mnt/root /sbin/init\n"
)

ANDROID_ELF_INIT = b"\x7fELF\x02\x01\x01\x00" + (b"\x00" * 56)


def pad_to(data: bytes, page_size: int) -> bytes:
    rem = len(data) % page_size
    return data if rem == 0 else data + (b"\x00" * (page_size - rem))


def build_cpio_newc(
    entries: Sequence[tuple[str, int, bytes, int]],
    *,
    magic: str = "070701",
    bad_crc_index: int | None = None,
) -> bytes:
    """Build an uncompressed SVR4 newc (`070701`) or crc (`070702`) CPIO archive."""
    parts: list[bytes] = []
    for idx, (name, mode, data, nlink) in enumerate(entries, start=1):
        nb = name.encode("ascii") + b"\x00"
        csum = (sum(data) & 0xFFFFFFFF) if (magic == "070702" and (mode & 0o170000) == 0o100000) else 0
        if bad_crc_index == idx - 1:
            csum ^= 1
        hdr = (
            f"{magic}{idx:08x}{mode:08x}{0:08x}{0:08x}{nlink:08x}{0:08x}{len(data):08x}"
            f"{0:08x}{0:08x}{0:08x}{0:08x}{len(nb):08x}{csum:08x}"
        ).encode("ascii")
        raw = hdr + nb
        raw += b"\x00" * ((4 - len(raw) % 4) % 4)
        body = data + b"\x00" * ((4 - len(data) % 4) % 4)
        parts.append(raw + body)
    tnb = b"TRAILER!!!\x00"
    thdr = (
        f"{magic}{len(entries) + 1:08x}{0:08x}{0:08x}{0:08x}{1:08x}{0:08x}{0:08x}"
        f"{0:08x}{0:08x}{0:08x}{0:08x}{len(tnb):08x}{0:08x}"
    ).encode("ascii")
    t_raw = thdr + tnb
    t_raw += b"\x00" * ((4 - len(t_raw) % 4) % 4)
    parts.append(t_raw)
    return b"".join(parts)


def build_cpio_newc_gz(files: Mapping[str, bytes]) -> bytes:
    """Build a gzip-compressed SVR4 newc CPIO archive from a `{path: bytes}` mapping."""
    entries = [(name, 0o100755, data, 1) for name, data in files.items()]
    return gzip.compress(build_cpio_newc(entries), mtime=0)


def encode_lz4_legacy(payload: bytes) -> bytes:
    """Encode raw bytes as a single literal-only block in an LZ4 legacy frame."""
    lit_len = len(payload)
    if lit_len < 15:
        blk = bytes([lit_len << 4]) + payload
    else:
        rem = lit_len - 15
        blk = bytes([0xF0]) + (b"\xff" * (rem // 255)) + bytes([rem % 255]) + payload
    return struct.pack("<II", LZ4_LEGACY_MAGIC, len(blk)) + blk


def make_headless_ramdisk(
    *,
    comp: str = "lz4",
    kver: str | None = None,
    init_bytes: bytes | None = None,
) -> bytes:
    """Build a synthetic Stage 1 headless-phone initramfs archive."""
    if init_bytes is not None:
        entries: list[tuple[str, int, bytes, int]] = [("init", 0o100755, init_bytes, 1)]
    else:
        entries = [
            ("init", 0o100755, HEADLESS_INIT_SCRIPT, 1),
            ("bin", 0o040755, b"", 2),
            ("bin/busybox", 0o100755, b"\x7fELFBB", 1),
            ("bin/sh", 0o120777, b"/bin/busybox", 1),
        ]
    if kver:
        entries.append((f"lib/modules/{kver}/modules.dep", 0o100644, b"foo.ko:\n", 1))
    cpio = build_cpio_newc(entries)
    if comp == "lz4":
        return encode_lz4_legacy(cpio)
    if comp == "gzip":
        return gzip.compress(cpio, mtime=0)
    return cpio


def make_vendor_dlkm_ramdisk(kver: str, *, comp: str = "lz4") -> bytes:
    cpio = build_cpio_newc(
        [
            ("lib", 0o040755, b"", 2),
            ("lib/modules", 0o040755, b"", 2),
            (f"lib/modules/{kver}", 0o040755, b"", 2),
            (f"lib/modules/{kver}/modules.dep", 0o100644, b"ufs.ko:\n", 1),
            ("lib/modules/modules.boot", 0o100644, b"ufs.ko\n", 1),
        ]
    )
    raw = encode_lz4_legacy(cpio) if comp == "lz4" else gzip.compress(cpio, mtime=0)
    pad = (16 - (len(raw) % 16)) % 16
    if pad < 4:
        pad += 16
    return raw + (b"\x00" * pad)


def build_boot_v2(
    *,
    page_size: int = 4096,
    cmdline: str = "console=ttyMSM0,115200n8 headless.root_part=userdata",
    extra_cmdline: str = "",
    product_name: str = "flame",
    os_val: int | None = None,
    kernel_payload: bytes = b"\x1f\x8b\x08\x00KERNEL_V2",
    ramdisk_payload: bytes | None = None,
    dtb_payload: bytes | None = None,
) -> bytes:
    """Build a synthetic Android Boot Header v2 image (defaulting to a valid FDT)."""
    rd = ramdisk_payload if ramdisk_payload is not None else make_headless_ramdisk(comp="gzip")
    dtb = DTC_MINIMAL_FDT if dtb_payload is None else dtb_payload
    if os_val is None:
        os_val = (((13 << 14) | (0 << 7) | 0) << 11) | (((2026 - 2000) << 4) | 11)
    hdr = bytearray(page_size)
    struct.pack_into(
        "<8s10I",
        hdr,
        0,
        b"ANDROID!",
        len(kernel_payload),
        0x00008000,
        len(rd),
        0x01000000,
        0,
        0x00F00000,
        0x00000100,
        page_size,
        2,
        os_val,
    )
    hdr[48:64] = product_name.encode("ascii").ljust(16, b"\x00")[:16]
    hdr[64:576] = cmdline.encode("ascii").ljust(512, b"\x00")
    if extra_cmdline:
        hdr[608:1632] = extra_cmdline.encode("ascii").ljust(1024, b"\x00")
    struct.pack_into("<IQIIQ", hdr, 1632, 0, 0, 1660, len(dtb), 0x01F00000)
    return bytes(hdr) + pad_to(kernel_payload, page_size) + pad_to(rd, page_size) + pad_to(dtb, page_size)


def build_boot_v3_v4(
    *,
    header_version: int = 4,
    kernel_payload: bytes = b"\x02\x21\x4c\x18KERNEL_V4",
    ramdisk_payload: bytes | None = None,
    cmdline: str = "",
    os_val: int | None = None,
    kver: str | None = None,
) -> bytes:
    """Build a synthetic Android Boot Header v3/v4 image."""
    if ramdisk_payload is None:
        rd = make_headless_ramdisk(comp="lz4", kver=kver)
    else:
        rd = ramdisk_payload
    page_size = 4096
    if os_val is None:
        os_val = (((17 << 14) | (0 << 7) | 0) << 11) | (((2026 - 2000) << 4) | 11)
    hdr_size = 1580 if header_version == 3 else 1584
    hdr = bytearray(page_size)
    struct.pack_into(
        "<8s4I4II",
        hdr,
        0,
        b"ANDROID!",
        len(kernel_payload),
        len(rd),
        os_val,
        hdr_size,
        0,
        0,
        0,
        0,
        header_version,
    )
    hdr[44:1580] = cmdline.encode("ascii").ljust(1536, b"\x00")[:1536]
    if header_version >= 4:
        struct.pack_into("<I", hdr, 1580, 0)
    out = bytes(hdr)
    if kernel_payload:
        out += pad_to(kernel_payload, page_size)
    if rd:
        out += pad_to(rd, page_size)
    return out


def build_vendor_boot(
    *,
    header_version: int = 4,
    page_size: int = 2048,
    product_name: str = "raven",
    cmdline: str = "bootconfig headless.root_part=userdata",
    bootconfig: str = "androidboot.boot_devices=14700000.ufs\n",
    dlkm_payload: bytes | None = None,
    dtb_payload: bytes | None = None,
    kver: str = "6.1.99-headless-v1",
) -> bytes:
    """Build a synthetic Android vendor_boot Header v3/v4 image."""
    dtb = DTC_MINIMAL_FDT if dtb_payload is None else dtb_payload
    rd = make_vendor_dlkm_ramdisk(kver) if dlkm_payload is None else dlkm_payload
    header_size = 2112 if header_version == 3 else 2128
    hdr = bytearray(pad_to(b"\x00" * header_size, page_size))
    struct.pack_into("<8s5I", hdr, 0, b"VNDRBOOT", header_version, page_size, 0x10008000, 0x11000000, len(rd))
    hdr[28:2076] = cmdline.encode("ascii").ljust(2048, b"\x00")[:2048]
    struct.pack_into("<I", hdr, 2076, 0x10000100)
    hdr[2080:2096] = product_name.encode("ascii").ljust(16, b"\x00")[:16]
    if header_version == 3:
        struct.pack_into("<IIQ", hdr, 2096, header_size, len(dtb), 0x11F00000)
        return bytes(hdr) + (pad_to(rd, page_size) if rd else b"") + pad_to(dtb, page_size)

    entry_size = 108
    table_size = entry_size if rd else 0
    table_num = 1 if rd else 0
    bc_bytes = bootconfig.encode("utf-8") if bootconfig else b""
    struct.pack_into(
        "<IIQ4I", hdr, 2096, header_size, len(dtb), 0x11F00000, table_size, table_num, entry_size, len(bc_bytes)
    )
    out = bytes(hdr)
    if rd:
        out += pad_to(rd, page_size)
    out += pad_to(dtb, page_size)
    if rd:
        table = bytearray(entry_size)
        struct.pack_into("<3I", table, 0, len(rd), 0, 3)  # type=3 (dlkm)
        table[12:44] = b"dlkm".ljust(32, b"\x00")
        out += pad_to(bytes(table), page_size)
    if bc_bytes:
        out += pad_to(bc_bytes, page_size)
    return out


def build_dtbo(entry_count: int = 2, payload: bytes | None = None) -> bytes:
    """Build a synthetic Android DTBO table with `entry_count` FDT entries."""
    entries_off = 32
    entry_sz = 32
    payload_start = entries_off + entry_count * entry_sz
    blob = DTC_MINIMAL_FDT if payload is None else payload
    total = payload_start + entry_count * len(blob)
    hdr = struct.pack(">8I", DTBO_MAGIC, total, 32, entry_sz, entry_count, entries_off, 4096, 0)
    entries = bytearray()
    payloads = bytearray()
    for i in range(entry_count):
        off = payload_start + i * len(blob)
        entries += struct.pack(">8I", len(blob), off, i, 0, 0, 0, 0, 0)
        payloads += blob
    return hdr + bytes(entries) + bytes(payloads)


def build_vbmeta(*, flags: int = 0x2, release_string: str = "avbtool 1.2.0") -> bytes:
    """Build a 256-byte big-endian AvbVBMetaImageHeader."""
    hdr = bytearray(256)
    struct.pack_into(">4sIIQQI", hdr, 0, b"AVB0", 1, 0, 0, 0, 0)
    struct.pack_into(">I", hdr, AVB_VBMETA_FLAGS_OFFSET, flags)
    rs = release_string.encode("ascii")[:47]
    hdr[128 : 128 + len(rs)] = rs
    return bytes(hdr)


def write_synthetic_boot_dir(
    dest: pathlib.Path,
    *,
    device: str = "raven",
    kver: str = "6.1.145-headless",
    kernel_payload: bytes = b"NEWKERNEL-V2",
    cmdline: str = "console=tty0",
    shell_mode: int = 0,
    include_modules_tar: bool = False,
) -> pathlib.Path:
    """Write a complete synthetic `/boot` payload directory (with valid headers + SHA256SUMS)."""
    dest.mkdir(parents=True, exist_ok=True)
    rd_files = {
        "init": (
            b"#!/bin/sh\n# headless-phone Stage 1 initramfs\n"
            b"# headless.root_part=userdata\nexec switch_root /mnt /sbin/init\n"
        ),
    }
    if kver:
        rd_files["etc/headless-kver"] = (kver + "\n").encode("ascii")
    boot_bytes = build_boot_v3_v4(
        kernel_payload=kernel_payload,
        ramdisk_payload=build_cpio_newc_gz(rd_files),
        cmdline="headless.root_part=userdata" + (" headless.shell=1" if shell_mode else ""),
    )
    vb_rd = (
        build_cpio_newc_gz(
            {
                "lib/modules/modules.boot": b"ufs-exynos-gs.ko\n",
                f"lib/modules/{kver}/modules.dep": b"ufs-exynos-gs.ko:\n",
                f"lib/modules/{kver}/ufs-exynos-gs.ko": b"SYNTHETIC-KO",
            }
        )
        if device in ("raven", "oriole", "rango")
        else b""
    )
    vb_bytes = build_vendor_boot(page_size=4096, cmdline=cmdline, bootconfig="", dlkm_payload=vb_rd)
    dtbo_bytes = build_dtbo(entry_count=1)

    (dest / "boot.img").write_bytes(boot_bytes)
    (dest / "vendor_boot.img").write_bytes(vb_bytes)
    (dest / "dtbo.img").write_bytes(dtbo_bytes)
    manifest = {
        "schema_version": 1,
        "device": device,
        "kernel_release": kver,
        "boot_header_version": 4,
        "ramdisk_compression": "gzip",
        "shell_mode": shell_mode,
        "images": [
            {"partition": "boot", "file": "boot.img", "size": len(boot_bytes), "sha256": hashlib.sha256(boot_bytes).hexdigest()},
            {"partition": "vendor_boot", "file": "vendor_boot.img", "size": len(vb_bytes), "sha256": hashlib.sha256(vb_bytes).hexdigest()},
            {"partition": "dtbo", "file": "dtbo.img", "size": len(dtbo_bytes), "sha256": hashlib.sha256(dtbo_bytes).hexdigest()},
        ],
    }
    (dest / "boot-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    files_to_hash = ["boot.img", "vendor_boot.img", "dtbo.img", "boot-manifest.json"]
    if include_modules_tar:
        mod_tar = dest / f"modules-{kver}.tar.zst"
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            dep_data = b"# synthetic\n"
            ti = tarfile.TarInfo(name=f"lib/modules/{kver}/modules.dep")
            ti.size = len(dep_data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(dep_data))
        subprocess.run([shutil.which("zstd") or "zstd", "-q", "-o", str(mod_tar)], input=tar_buf.getvalue(), check=True)
        files_to_hash.append(mod_tar.name)

    sums = [f"{hashlib.sha256((dest / fn).read_bytes()).hexdigest()}  {fn}\n" for fn in files_to_hash]
    (dest / "SHA256SUMS.txt").write_text("".join(sums), encoding="utf-8")
    return dest


# ---------------------------------------------------------------------------
# 3. GPT Disk and Pixel devinfo Fixtures (F0766, F0639)
# ---------------------------------------------------------------------------


def make_devinfo_bytes(
    *,
    slot0: tuple[int, int] = (3, (1 << 2) | (1 << 1)),
    slot1: tuple[int, int] = (3, 1 << 1),
    magic: int = 0x49564544,
    major: int = 3,
    minor: int = 15,
    size: int = 128,
) -> bytes:
    """Build a Pixel `devinfo` A/B slot metadata buffer."""
    buf = bytearray(size)
    struct.pack_into("<IHH", buf, 0, magic, major, minor)
    buf[48], buf[49] = slot0
    buf[52], buf[53] = slot1
    return bytes(buf)


def assemble_gpt_disk(
    *,
    sector_size: int,
    total_sectors: int,
    entries: bytes,
    num_entries: int,
    entry_size: int = 128,
    disk_guid: bytes = bytes(range(1, 17)),
    pri_arr_lba: int = 2,
    bak_hdr_lba: int | None = None,
    payloads: Sequence[tuple[int, bytes]] = (),
) -> tuple[bytearray, dict[str, int]]:
    """Assemble a Primary + Backup GPT disk image with valid EFI PART CRC32 headers."""
    arr_size = num_entries * entry_size
    arr_sectors = (arr_size + sector_size - 1) // sector_size
    pri_hdr_lba = 1
    eff_bak_hdr_lba = (total_sectors - 1) if bak_hdr_lba is None else bak_hdr_lba
    bak_arr_lba = eff_bak_hdr_lba - arr_sectors
    first_usable = 2 + arr_sectors
    last_usable = bak_arr_lba - 1
    entries_crc = zlib.crc32(entries) & 0xFFFFFFFF

    def _hdr(my_lba: int, alt_lba: int, part_lba: int) -> bytes:
        h = bytearray(sector_size)
        struct.pack_into("<8sIIII", h, 0, b"EFI PART", 0x00010000, 92, 0, 0)
        struct.pack_into("<QQQQ", h, 24, my_lba, alt_lba, first_usable, last_usable)
        h[56:72] = disk_guid
        struct.pack_into("<QIII", h, 72, part_lba, num_entries, entry_size, entries_crc)
        struct.pack_into("<I", h, 16, zlib.crc32(h[:92]) & 0xFFFFFFFF)
        return bytes(h)

    disk = bytearray(total_sectors * sector_size)
    disk[pri_hdr_lba * sector_size : (pri_hdr_lba + 1) * sector_size] = _hdr(pri_hdr_lba, eff_bak_hdr_lba, pri_arr_lba)
    disk[pri_arr_lba * sector_size : pri_arr_lba * sector_size + arr_size] = entries
    disk[bak_arr_lba * sector_size : bak_arr_lba * sector_size + arr_size] = entries
    disk[eff_bak_hdr_lba * sector_size : (eff_bak_hdr_lba + 1) * sector_size] = _hdr(
        eff_bak_hdr_lba, pri_hdr_lba, bak_arr_lba
    )
    for start_lba, blob in payloads:
        if blob:
            off = start_lba * sector_size
            disk[off : off + len(blob)] = blob

    meta = {
        "pri_hdr_off": pri_hdr_lba * sector_size,
        "pri_arr_off": pri_arr_lba * sector_size,
        "bak_arr_off": bak_arr_lba * sector_size,
        "bak_hdr_off": eff_bak_hdr_lba * sector_size,
        "arr_size": arr_size,
        "first_usable": first_usable,
    }
    return disk, meta


def build_gpt_ab_disk(
    *,
    sector_size: int = 4096,
    total_sectors: int = 128,
    num_entries: int = 32,
    entry_size: int = 128,
    boot_a_flags: int = 0x03 | (1 << 2) | (3 << 3),
    boot_b_flags: int = 0x02 | (2 << 3),
    include_boot_b: bool = True,
    pri_arr_lba_override: int | None = None,
    bak_hdr_lba_override: int | None = None,
    boot_a_first_lba_override: int | None = None,
    type_guid: bytes = b"\x11" * 16,
) -> tuple[bytearray, dict[str, int]]:
    """Build a synthetic Primary + Backup GPT disk with `boot_a` and optional `boot_b`."""
    arr_size = num_entries * entry_size
    arr_sectors = (arr_size + sector_size - 1) // sector_size
    first_usable = 2 + arr_sectors
    entries = bytearray(arr_size)

    def _write_entry(idx: int, name: str, first_lba: int, last_lba: int, ab_byte: int) -> None:
        off = idx * entry_size
        entries[off : off + 16] = type_guid
        entries[off + 16 : off + 32] = bytes([idx + 1]) * 16
        struct.pack_into("<QQ", entries, off + 32, first_lba, last_lba)
        entries[off + 54] = ab_byte & 0xFF
        enc = name.encode("utf-16-le")[:70]
        entries[off + 56 : off + 56 + len(enc)] = enc

    ba_first = boot_a_first_lba_override if boot_a_first_lba_override is not None else first_usable
    _write_entry(0, "boot_a", ba_first, max(ba_first, first_usable + 3), boot_a_flags)
    if include_boot_b:
        _write_entry(1, "boot_b", first_usable + 4, first_usable + 7, boot_b_flags)

    return assemble_gpt_disk(
        sector_size=sector_size,
        total_sectors=total_sectors,
        entries=bytes(entries),
        num_entries=num_entries,
        entry_size=entry_size,
        pri_arr_lba=2 if pri_arr_lba_override is None else pri_arr_lba_override,
        bak_hdr_lba=bak_hdr_lba_override,
    )


# ---------------------------------------------------------------------------
# 4. Ephemeral GPG Key Cache, HTTP Handler, Legacy Migration Seeder (F0767, F0773)
# ---------------------------------------------------------------------------

_CACHED_GPG_KEYS: dict[tuple[str, str], tuple[str, pathlib.Path, bytes]] = {}
_GPG_CACHE_DIR: pathlib.Path | None = None


def kill_gpg_agent(homedir: pathlib.Path) -> None:
    gpgconf = shutil.which("gpgconf")
    if gpgconf and homedir.is_dir():
        subprocess.run([gpgconf, "--homedir", str(homedir), "--kill", "all"], capture_output=True, check=False)


def _cleanup_gpg_cache() -> None:
    global _GPG_CACHE_DIR
    for _fpr, seed_home, _pub in list(_CACHED_GPG_KEYS.values()):
        kill_gpg_agent(seed_home)
    _CACHED_GPG_KEYS.clear()
    if _GPG_CACHE_DIR is not None:
        shutil.rmtree(_GPG_CACHE_DIR, ignore_errors=True)
        _GPG_CACHE_DIR = None


def gen_ephemeral_gpg_key(
    gpg: str,
    gnupg_home: pathlib.Path,
    email: str,
    *,
    slot: str | None = None,
) -> tuple[str, pathlib.Path]:
    """Generate (or clone from process-local cache) an unprotected ephemeral RSA-2048 signing key."""
    global _GPG_CACHE_DIR
    cache_slot = slot if slot is not None else email
    cache_key = (gpg, cache_slot)
    if cache_key not in _CACHED_GPG_KEYS:
        if _GPG_CACHE_DIR is None:
            _GPG_CACHE_DIR = pathlib.Path(tempfile.mkdtemp(prefix="headless-test-gpg-cache-"))
            os.chmod(_GPG_CACHE_DIR, 0o700)
            atexit.register(_cleanup_gpg_cache)
        seed_dir_name = hashlib.sha256(cache_slot.encode("utf-8")).hexdigest()[:16]
        seed_home = _GPG_CACHE_DIR / seed_dir_name
        seed_home.mkdir(mode=0o700, exist_ok=True)
        os.chmod(seed_home, 0o700)
        batch = (
            "%no-protection\n"
            "Key-Type: RSA\n"
            "Key-Length: 2048\n"
            "Key-Usage: sign\n"
            "Name-Real: headless-phone Test Key\n"
            f"Name-Email: {email}\n"
            "Expire-Date: 0\n"
            "%commit\n"
        )
        gen = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", str(seed_home), "--gen-key"],
            input=batch,
            text=True,
            capture_output=True,
            check=False,
        )
        if gen.returncode != 0:
            raise RuntimeError(f"gpg --gen-key failed: {gen.stderr}")

        lst = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", str(seed_home), "--list-secret-keys", "--with-colons"],
            text=True,
            capture_output=True,
            check=True,
        )
        fpr = ""
        for line in lst.stdout.splitlines():
            cols = line.split(":")
            if cols and cols[0] == "fpr" and len(cols) > 9:
                fpr = cols[9].upper()
                break
        if not fpr:
            raise RuntimeError("failed to extract generated GPG key fingerprint")

        exp = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", str(seed_home), "--armor", "--export", fpr],
            capture_output=True,
            check=True,
        )
        kill_gpg_agent(seed_home)
        _CACHED_GPG_KEYS[cache_key] = (fpr, seed_home, exp.stdout)

    fpr, seed_home, pub_bytes = _CACHED_GPG_KEYS[cache_key]
    if gnupg_home.exists():
        shutil.rmtree(gnupg_home)
    shutil.copytree(seed_home, gnupg_home, ignore=shutil.ignore_patterns("S.*"))
    os.chmod(gnupg_home, 0o700)
    pub_key = gnupg_home.parent / f"{email.split('@')[0]}.asc"
    pub_key.write_bytes(pub_bytes)
    return fpr, pub_key


class QuietHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    """SimpleHTTPRequestHandler subclass that suppresses stderr request logs in tests."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def seed_legacy_migration_tree(
    root: pathlib.Path,
    *,
    schema_version: int,
    distro: str | None,
    legacy_files: Mapping[str, bytes],
    recorded_overrides: Mapping[str, bytes],
    exclude_from_manifest: Callable[[str], bool] | None = None,
    wants_unit: str,
    run_logind_content: bytes | None = None,
    extra_state_files: Mapping[str, str] | None = None,
) -> dict[str, pathlib.Path]:
    """Seed a synthetic <= v0.6.0 unmanaged root tree + manifest for APT/pacman migration tests."""
    manifest_entries: list[dict[str, str]] = []
    for abs_p, content in legacy_files.items():
        fp = root / abs_p.lstrip("/")
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(content)
        rec_bytes = recorded_overrides.get(abs_p, content)
        if exclude_from_manifest is None or not exclude_from_manifest(abs_p):
            manifest_entries.append(
                {"path": abs_p, "type": "file", "sha256": hashlib.sha256(rec_bytes).hexdigest()}
            )

    # User-created custom script in /usr/local/bin/hw-status NOT in manifest
    (root / "usr/local/bin/hw-status").write_bytes(b"custom-user-script")

    wants = root / "etc/systemd/system/multi-user.target.wants" / wants_unit
    wants.parent.mkdir(parents=True, exist_ok=True)
    wants.symlink_to(f"/etc/systemd/system/{wants_unit}")
    (root / "usr/local/bin/cloud-init").symlink_to("/usr/local/sbin/cloud-init-lite")

    run_j = root / "run/systemd/journald.conf.d/90-headless-phone.conf"
    run_j.parent.mkdir(parents=True, exist_ok=True)
    run_j.symlink_to("/etc/headless-phone/journald/90-headless-phone.conf")

    run_l = root / "run/systemd/logind.conf.d/90-headless-phone.conf"
    run_l.parent.mkdir(parents=True, exist_ok=True)
    if run_logind_content is not None:
        run_l.write_bytes(run_logind_content)
    else:
        run_l.symlink_to("/etc/headless-phone/logind/90-headless-phone.conf")

    state = root / "var/lib/headless-phone"
    state.mkdir(parents=True, exist_ok=True)
    manifest_obj: dict[str, Any] = {"schema_version": schema_version, "files": manifest_entries}
    if distro is not None:
        manifest_obj["distro"] = distro
    (state / "installed-system-manifest.json").write_text(json.dumps(manifest_obj), encoding="utf-8")
    for fname, body in (extra_state_files or {}).items():
        (state / fname).write_text(body, encoding="utf-8")

    return {"wants": wants, "run_j": run_j, "run_l": run_l, "state": state}


# ---------------------------------------------------------------------------
# 5. Bionic System-Slot Fallback Harness (F0768)
# ---------------------------------------------------------------------------


def make_bionic_slot_fallback_harness(
    *,
    bionic_files: Sequence[tuple[str, str, int]],
    syslib_files: Sequence[str] = (),
    apex_only_in_stage: bool = False,
) -> dict[str, Any]:
    """Create shared fake_vendor/fake_run/fake_mount/fail_rm_run mocks for system-slot fallback tests."""
    fake_vendor = mock.Mock()
    fake_vendor.find_unique_part_block_device.return_value = pathlib.Path("/dev/sda99")
    fake_vendor.read_slot_suffix.return_value = "_b"
    fake_vendor.build_dm_table.side_effect = lambda _dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"
    fake_vendor.verify_readonly_dm.return_value = True

    def reset_slots() -> None:
        fake_vendor.parse_lp_slot_with_backup.side_effect = [
            {"system_b": [(2000, 0, 4096)]},
            {"system_a": [(1000, 0, 2048)]},
        ]

    reset_slots()

    cmds: list[list[str]] = []
    tables: list[str] = []
    fail_cmds: list[list[str]] = []
    sys_mount_attempts = 0

    def fake_run(cmd: list[str], input: str | None = None, **_kwargs: object) -> mock.Mock:  # noqa: A002
        cmds.append(cmd)
        if cmd[:3] == ["dmsetup", "create", "--readonly"]:
            tables.append(input or "")
        return mock.Mock(returncode=0, stdout="", stderr="")

    def fake_mount(src: pathlib.Path, dst: pathlib.Path, *, loop: bool = False, **_kw: object) -> None:
        nonlocal sys_mount_attempts
        if not loop:
            sys_mount_attempts += 1
            if sys_mount_attempts == 1:
                raise RuntimeError("bad geometry: block count exceeds size of device")
            rt_apex = dst / "system" / "apex" / "com.android.runtime.apex"
            rt_apex.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(rt_apex, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("apex_payload.img", b"FAKE_RT_APEX")
            for rel in syslib_files:
                f = dst / "system" / "lib64" / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"ELF_SYSLIB")
        elif not apex_only_in_stage or (dst.name == "apex" and dst.parent.name.startswith(".stage-")):
            for rel_src, _, _ in bionic_files:
                f = dst / rel_src
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"ELF_BIONIC")

    def fail_rm_run(cmd: list[str], **_kwargs: object) -> mock.Mock:
        fail_cmds.append(cmd)
        if cmd[:2] == ["dmsetup", "remove"]:
            return mock.Mock(returncode=1, stdout="", stderr="device busy")
        return mock.Mock(returncode=0, stdout="", stderr="")

    return {
        "fake_vendor": fake_vendor,
        "fake_run": fake_run,
        "fake_mount": fake_mount,
        "fail_rm_run": fail_rm_run,
        "cmds": cmds,
        "tables": tables,
        "fail_cmds": fail_cmds,
        "reset_slots": reset_slots,
    }


# ---------------------------------------------------------------------------
# 6. Video V4L2 M2M + Tensor G5 WAVE6 / BigOcean / JPU Mock Tree (F0769)
# ---------------------------------------------------------------------------


def add_v4l2_node(sysfs_root: pathlib.Path, dev_dir: pathlib.Path, vid: str, name: str, drv: str) -> None:
    """Create a synthetic `/dev/video*` + `/sys/class/video4linux/video*` node."""
    dev_dir.mkdir(parents=True, exist_ok=True)
    (dev_dir / vid).write_text("", encoding="utf-8")
    vdir = sysfs_root / "class" / "video4linux" / vid
    (vdir / "device").mkdir(parents=True, exist_ok=True)
    (vdir / "name").write_text(f"{name}\n", encoding="utf-8")
    ddir = sysfs_root / "drivers" / drv
    ddir.mkdir(parents=True, exist_ok=True)
    drv_link = vdir / "device" / "driver"
    if not drv_link.exists():
        drv_link.symlink_to(ddir)


def make_rango_video_tree(
    root: pathlib.Path,
    *,
    with_worker: bool = True,
    with_v4l2: bool = False,
    vpu_node: str = "vpu",
    with_bigo: bool = False,
    with_jpu: bool = False,
) -> dict[str, pathlib.Path]:
    """Create a mock sysfs/dev/vendor/vpu_lib tree matching Tensor G5 (`rango` / `lga`)."""
    sysfs = root / "sys"
    dev_dir = root / "dev"
    dev_dir.mkdir(parents=True, exist_ok=True)

    (sysfs / "class" / "vpu_codec" / vpu_node).mkdir(parents=True, exist_ok=True)
    (dev_dir / vpu_node).write_text("", encoding="utf-8")
    mod_lines = ["vpu 204800 0 - Live 0x0"]

    if with_bigo:
        (sysfs / "class" / "video_codec" / "bigo").mkdir(parents=True, exist_ok=True)
        (dev_dir / "bigo").write_text("", encoding="utf-8")
        mod_lines.append("bigo 65536 0 - Live 0x0")
    if with_jpu:
        (sysfs / "class" / "jpu_codec" / "jpu").mkdir(parents=True, exist_ok=True)
        (dev_dir / "jpu").write_text("", encoding="utf-8")
        mod_lines.append("jpu 32768 0 - Live 0x0")

    proc_mods = root / "modules"
    proc_mods.write_text("\n".join(mod_lines) + "\n", encoding="utf-8")

    vendor = root / "vendor"
    (vendor / "lib64").mkdir(parents=True, exist_ok=True)
    (vendor / "bin" / "hw").mkdir(parents=True, exist_ok=True)
    (vendor / "lib64" / "libgc2_vdi_vpu.so").write_bytes(b"\x7fELF")
    (vendor / "bin" / "hw" / "google.hardware.media.c2@3.0-service").write_bytes(b"\x7fELF")
    if with_jpu:
        (vendor / "lib64" / "libhwjpeg.so").write_bytes(b"\x7fELF")

    vpu_lib = root / "vpu_lib"
    vpu_lib.mkdir(parents=True, exist_ok=True)
    if with_worker:
        (vpu_lib / "headless-vpu-worker").write_bytes(b"\x7fELF")

    if with_v4l2:
        for vid, vname, drv in (
            ("video32", "qcom-venus-decoder", "qcom-venus"),
            ("video33", "qcom-venus-encoder", "qcom-venus"),
            ("video12", "1c700000.smfc", "exynos-jpeg"),
        ):
            add_v4l2_node(sysfs, dev_dir, vid, vname, drv)

    return {
        "sysfs_root": sysfs,
        "dev_dir": dev_dir,
        "proc_modules": proc_mods,
        "vendor_root": vendor,
        "vpu_lib_dir": vpu_lib,
    }


# ---------------------------------------------------------------------------
# 7. Sysfs Fixtures: Serial-Base BT UART, Power Supply, Buenos TPU (F0770-F0772)
# ---------------------------------------------------------------------------


def make_serial_base_tty_builder(
    sysfs: pathlib.Path,
    *,
    dev_dir: pathlib.Path | None = None,
) -> Callable[..., tuple[pathlib.Path, pathlib.Path | None]]:
    """Return a builder creating Linux 6.18 `serial-base` sysfs entries (POSIX)."""
    tty_sysfs = sysfs / "class" / "tty"
    tty_sysfs.mkdir(parents=True, exist_ok=True)
    if dev_dir is not None:
        dev_dir.mkdir(parents=True, exist_ok=True)
    drivers_root = sysfs / "bus" / "platform" / "drivers"
    serial_base_drivers = sysfs / "bus" / "serial-base" / "drivers"
    for drv in ("goog-dw-apb-uart", "serial8250"):
        (drivers_root / drv).mkdir(parents=True, exist_ok=True)
    for drv in ("port", "ctrl"):
        (serial_base_drivers / drv).mkdir(parents=True, exist_ok=True)

    def _add(
        tty_name: str,
        plat_name: str,
        port_idx: int,
        *,
        plat_driver: str | None,
        of_compat: str | None = None,
        port_type: str = "4",
    ) -> tuple[pathlib.Path, pathlib.Path | None]:
        dev_node: pathlib.Path | None = None
        if dev_dir is not None:
            dev_node = dev_dir / tty_name
            dev_node.write_text("", encoding="utf-8")
        plat_dir = sysfs / "devices" / "platform" / plat_name
        ctrl_dir = plat_dir / f"{plat_name}:0"
        port_dir = ctrl_dir / f"{plat_name}:0.{port_idx}"
        port_dir.mkdir(parents=True, exist_ok=True)
        if plat_driver and not (plat_dir / "driver").exists():
            (plat_dir / "driver").symlink_to(drivers_root / plat_driver)
        if of_compat is not None:
            (plat_dir / "of_node").mkdir(exist_ok=True)
            (plat_dir / "of_node" / "compatible").write_bytes(of_compat.encode("utf-8") + b"\x00")
        if not (ctrl_dir / "driver").exists():
            (ctrl_dir / "driver").symlink_to(serial_base_drivers / "ctrl")
        if not (port_dir / "driver").exists():
            (port_dir / "driver").symlink_to(serial_base_drivers / "port")
        entry = tty_sysfs / tty_name
        entry.mkdir(parents=True, exist_ok=True)
        (entry / "type").write_text(f"{port_type}\n", encoding="utf-8")
        (entry / "device").symlink_to(port_dir)
        return plat_dir, dev_node

    return _add


def write_power_supply_sysfs(
    root: pathlib.Path,
    *,
    battery: Mapping[str, str | None] | None = None,
    battery_name: str = "battery",
    usb: Mapping[str, str | None] | None = None,
    extra_ps: Mapping[str, Mapping[str, str | None]] | None = None,
    typec_partner_pd: str | None = None,
) -> pathlib.Path:
    """Populate synthetic `/sys/class/power_supply/*` (and optional Type-C partner) attributes."""
    ps = root / "class" / "power_supply"
    ps.mkdir(parents=True, exist_ok=True)
    supplies: list[tuple[str, Mapping[str, str | None]]] = []
    if battery is not None:
        supplies.append((battery_name, battery))
    if usb is not None:
        supplies.append(("usb", usb))
    if extra_ps:
        supplies.extend(extra_ps.items())
    for ps_name, attrs in supplies:
        sdir = ps / ps_name
        sdir.mkdir(parents=True, exist_ok=True)
        for k, v in attrs.items():
            target = sdir / k
            if v is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(f"{v}\n", encoding="utf-8")
    if typec_partner_pd is not None:
        pdir = root / "class" / "typec" / "port0-partner"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "supports_usb_power_delivery").write_text(f"{typec_partner_pd}\n", encoding="utf-8")
    return root


def write_xun_power_supply_sysfs(sysfs_root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Populate Redmi Pad SE (`xun`) `bq27421-0` Battery + `bq25890-charger-0` USB sysfs."""
    write_power_supply_sysfs(
        sysfs_root,
        battery={"type": "Battery", "capacity": "62", "voltage_now": "3950000", "status": "Charging"},
        battery_name="bq27421-0",
        extra_ps={
            "bq25890-charger-0": {"type": "USB", "status": "Charging", "voltage_now": "3944000", "online": "1"},
        },
    )
    ps = sysfs_root / "class" / "power_supply"
    return ps / "bq27421-0", ps / "bq25890-charger-0"


def create_fake_buenos_tree(
    root: pathlib.Path,
    *,
    firmware_version: str = "1.1 vii=3 kci=3 cl=962493364",
    extra_plat_attrs: Mapping[str, str] | None = None,
    vendor_libs: Sequence[str] = (),
    worker_bin_name: str | None = None,
    shim_files: Sequence[str] = (),
    assets_files: Sequence[str] = (),
    thermal_temp_mc: int | None = None,
    firmware_relpath: str | None = None,
    create_runtime_linker: bool = False,
) -> dict[str, pathlib.Path]:
    """Create a mock Tensor G5 Buenos Edge TPU sysfs/dev/vendor tree."""
    sysfs = root / "sys"
    dev = root / "dev"
    vendor_lib = root / "vendor" / "lib64"
    vendor_fw = root / "vendor" / "firmware"
    lib_dir = root / "lib"
    assets_dir = root / "assets"
    rt_dir = root / "rt"
    dconf = root / "device.conf"

    plat = sysfs / "devices" / "platform" / "38000000.buenos"
    (plat / "power").mkdir(parents=True, exist_ok=True)
    plat_attrs: dict[str, str] = {
        "firmware_type": "prod",
        "firmware_version": firmware_version,
        "inference_count": "0 0 818",
        "tpu_utilization": "0 40 0",
        "tpu_usage": "uid: 226000 500000 1113600\n0: 1000 2000 5000000",
        "firmware_crash_count": "0",
        "watchdog_timeout_count": "0",
    }
    if extra_plat_attrs:
        plat_attrs.update(extra_plat_attrs)
    for fname, val in plat_attrs.items():
        (plat / fname).write_text(f"{val}\n", encoding="utf-8")
    (plat / "power" / "runtime_status").write_text("suspended\n", encoding="utf-8")

    cls = sysfs / "class" / "edgetpu" / "edgetpu-soc"
    cls.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.symlink(plat, cls / "device")
        os.symlink("/sys/bus/platform/drivers/buenos", plat / "driver")
    else:
        (cls / "power").mkdir(parents=True, exist_ok=True)
        for fname, val in plat_attrs.items():
            (cls / fname).write_text(f"{val}\n", encoding="utf-8")
        (cls / "power" / "runtime_status").write_text("suspended\n", encoding="utf-8")
        (cls / "uevent").write_text("DRIVER=buenos\n", encoding="utf-8")
        plat = cls

    if thermal_temp_mc is not None:
        tz = sysfs / "class" / "thermal" / "thermal_zone7"
        tz.mkdir(parents=True, exist_ok=True)
        (tz / "type").write_text("TPU\n", encoding="utf-8")
        (tz / "temp").write_text(f"{thermal_temp_mc}\n", encoding="utf-8")

    (dev / "dma_heap").mkdir(parents=True, exist_ok=True)
    (dev / "edgetpu-soc").write_text("", encoding="utf-8")
    (dev / "dma_heap" / "system").write_text("", encoding="utf-8")

    if firmware_relpath:
        fw_file = vendor_fw / firmware_relpath
        fw_file.parent.mkdir(parents=True, exist_ok=True)
        fw_file.write_bytes(b"FW")

    if vendor_libs:
        vendor_lib.mkdir(parents=True, exist_ok=True)
        for vname in vendor_libs:
            (vendor_lib / vname).write_bytes(b"\x7fELF")

    if worker_bin_name or shim_files:
        (lib_dir / "shim").mkdir(parents=True, exist_ok=True)
        if worker_bin_name:
            (lib_dir / worker_bin_name).write_bytes(b"\x7fELF")
        for sname in shim_files:
            (lib_dir / "shim" / sname).write_bytes(b"\x7fELF")

    if assets_files:
        for rel in assets_files:
            ap = assets_dir / rel
            ap.parent.mkdir(parents=True, exist_ok=True)
            ap.write_bytes(b"\x7fELF-asset")

    if create_runtime_linker:
        (rt_dir / "bionic").mkdir(parents=True, exist_ok=True)
        (rt_dir / "bionic" / "linker64").write_bytes(b"\x7fELF")

    dconf.write_text("DEVICE_CODENAME=rango\nDEVICE_SOC=lga\n", encoding="utf-8")
    return {
        "sysfs": sysfs,
        "plat": plat,
        "cls": cls,
        "dev": dev,
        "vendor_lib": vendor_lib,
        "vendor_fw": vendor_fw,
        "lib_dir": lib_dir,
        "assets_dir": assets_dir,
        "rt_dir": rt_dir,
        "dconf": dconf,
    }


# ---------------------------------------------------------------------------
# 8. Shared Source Hygiene Helper (F0775)
# ---------------------------------------------------------------------------

PRIVATE_LAN_IP_RE = re.compile(rb"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b")


def assert_clean_source_files(
    tc: unittest.TestCase,
    paths: Iterable[pathlib.Path],
    *,
    check_elf: bool = True,
    check_lan_ip: bool = False,
) -> None:
    """Assert every source file exists, uses LF line endings, and has no ELF blobs or LAN IP leaks."""
    for path in paths:
        tc.assertTrue(path.is_file(), f"missing source file: {path}")
        raw = path.read_bytes()
        if check_elf:
            tc.assertFalse(raw.startswith(b"\x7fELF"), f"compiled ELF committed in repo: {path}")
        tc.assertNotIn(b"\r", raw, f"CRLF detected in {path}")
        if check_lan_ip:
            tc.assertIsNone(PRIVATE_LAN_IP_RE.search(raw), f"private LAN IP leaked in {path}")


def build_boot_shim_kernel(
    bootargs: str,
    *,
    embedded_kernel: bytes | None = None,
    embedded_initrd: bytes | None = None,
    overlap_initrd: bool = False,
    valid_outer_magic: bool = True,
    outer_size_delta: int = 0,
    include_initrd_props: bool = True,
    initrd_end_delta: int = 0,
    initrd_end_4byte: bool = False,
    rd_off_delta: int = 0,
    pad_initrd_16: bool = True,
) -> bytes:
    """Build a synthetic xun BOOT_SHIM kernel payload matching devices/xun/shim/pack-shim.py."""
    if embedded_kernel is None:
        kern_buf = bytearray(128)
        struct.pack_into("<Q", kern_buf, 16, 128)
        kern_buf[0x38:0x3C] = b"ARM\x64"
        kern = bytes(kern_buf)
    else:
        kern = embedded_kernel

    if embedded_initrd is None:
        rd = b""
    elif pad_initrd_16:
        rd = embedded_initrd + bytes(-len(embedded_initrd) % 16)
    else:
        rd = embedded_initrd

    # Build a minimal valid FDT with /chosen/bootargs and (optionally) linux,initrd-{start,end}.
    props: list[tuple[bytes, bytes]] = [(b"bootargs", bootargs.encode("utf-8") + b"\x00")]
    if include_initrd_props:
        initrd_start = 0x90000000
        initrd_end = initrd_start + len(rd) + initrd_end_delta
        props.append((b"linux,initrd-start", struct.pack(">Q", initrd_start)))
        props.append((b"linux,initrd-end", struct.pack(">I" if initrd_end_4byte else ">Q", initrd_end)))

    strings = bytearray()
    prop_chunks: list[bytes] = []
    for pname, pval in props:
        name_off = len(strings)
        strings.extend(pname + b"\x00")
        pad = b"\x00" * ((4 - len(pval) % 4) % 4)
        prop_chunks.append(struct.pack(">III", 3, len(pval), name_off) + pval + pad)
    struct_blk = (
        struct.pack(">I", 1) + b"\x00\x00\x00\x00"
        + struct.pack(">I", 1) + b"chosen\x00\x00"
        + b"".join(prop_chunks)
        + struct.pack(">III", 2, 2, 9)
    )
    off_struct = 56
    off_strings = off_struct + len(struct_blk)
    tot = off_strings + len(strings)
    fdt = (
        struct.pack(">10I", 0xD00DFEED, tot, off_struct, off_strings, 40, 17, 16, 0, len(strings), len(struct_blk))
        + (b"\x00" * 16)
        + struct_blk
        + bytes(strings)
    )

    desc_off = 0x2000
    dtb_off = desc_off + 64
    k_off = ((dtb_off + len(fdt) + 63) & ~63) if kern else 0
    k_mem = len(kern)
    if overlap_initrd and kern and rd:
        rd_off = k_off + 64
    else:
        rd_off = (((max(dtb_off + len(fdt), k_off + len(kern)) + 63) & ~63) + rd_off_delta) if rd else 0
    total = max(dtb_off + len(fdt), k_off + len(kern), rd_off + len(rd))
    out = bytearray(total)
    if valid_outer_magic:
        out[0x38:0x3C] = b"ARM\x64"
    struct.pack_into("<Q", out, 16, max(0, total + outer_size_delta))
    struct.pack_into(
        "<8Q",
        out,
        desc_off,
        0x4D494853,  # "SHIM"
        k_off,
        len(kern),
        k_mem,
        dtb_off,
        len(fdt),
        rd_off,
        len(rd),
    )
    out[dtb_off : dtb_off + len(fdt)] = fdt
    if kern:
        out[k_off : k_off + len(kern)] = kern
    if rd:
        out[rd_off : rd_off + len(rd)] = rd
    return bytes(out)
