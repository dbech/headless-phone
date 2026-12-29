#!/usr/bin/env python3
"""Comprehensive unit tests for Phase 1 on-device OTA updater:
  - rootfs/overlay/usr/local/lib/headless_bootimg.py
  - rootfs/overlay/usr/local/lib/headless_bootctrl.py
  - rootfs/overlay/usr/local/sbin/os-upgrade

Designed to pass 100% (with zero skips) on both Windows and Linux/WSL.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.parse
import urllib.request
import zlib
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LIB_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib"
SBIN_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin"


def _load_mod(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bootctrl = _load_mod("headless_bootctrl", LIB_DIR / "headless_bootctrl.py")
bootimg = _load_mod("headless_bootimg", LIB_DIR / "headless_bootimg.py")
hupd = _load_mod("headless_update", SBIN_DIR / "os-upgrade")

HAS_REAL_ZSTD = shutil.which("zstd") is not None
_FAKE_ZSTD_DC_CODE = "import sys, zlib; sys.stdout.buffer.write(zlib.decompress(open(sys.argv[1], 'rb').read()))"


def _test_zstd_cmd() -> list[str] | None:
    if HAS_REAL_ZSTD:
        return None  # Exercise the real system zstd binary on Linux/WSL!
    return [sys.executable, "-c", _FAKE_ZSTD_DC_CODE]


def _pack_tar_zst(src_dir: pathlib.Path, out_path: pathlib.Path) -> pathlib.Path:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for p in sorted(src_dir.rglob("*")):
            rel = p.relative_to(src_dir).as_posix()
            if p.is_symlink():
                ti = tarfile.TarInfo(name=rel)
                ti.type = tarfile.SYMTYPE
                ti.linkname = os.readlink(p)
                tf.addfile(ti)
            elif p.is_dir():
                ti = tarfile.TarInfo(name=rel)
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755
                tf.addfile(ti)
            else:
                raw = p.read_bytes()
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(raw)
                ti.mode = 0o755 if p.suffix in (".py", ".sh") else 0o644
                tf.addfile(ti, io.BytesIO(raw))
    raw_tar = buf.getvalue()
    if HAS_REAL_ZSTD:
        res = subprocess.run(
            ["zstd", "-q", "-f", "-o", str(out_path)],
            input=raw_tar,
            capture_output=True,
            check=True,
        )
        assert res.returncode == 0
    else:
        out_path.write_bytes(zlib.compress(raw_tar))
    return out_path


def _pad_to(data: bytes, page_size: int) -> bytes:
    rem = len(data) % page_size
    return data if rem == 0 else data + (b"\x00" * (page_size - rem))


def build_cpio_newc(entries: list[tuple[str, int, bytes, int]], *, magic: str = "070701") -> bytes:
    parts: list[bytes] = []
    for idx, (name, mode, data, nlink) in enumerate(entries, start=1):
        nb = name.encode("ascii") + b"\x00"
        csum = (sum(data) & 0xFFFFFFFF) if (magic == "070702" and (mode & 0o170000) == 0o100000) else 0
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


def encode_lz4_legacy(payload: bytes) -> bytes:
    lit_len = len(payload)
    if lit_len < 15:
        blk = bytes([lit_len << 4]) + payload
    else:
        rem = lit_len - 15
        blk = bytes([0xF0]) + (b"\xff" * (rem // 255)) + bytes([rem % 255]) + payload
    return struct.pack("<II", bootimg.LZ4_LEGACY_MAGIC, len(blk)) + blk


HEADLESS_INIT_SCRIPT = (
    b"#!/bin/busybox sh\n"
    b"# headless-phone minimal init\n"
    b"echo '[headless-init] booting'\n"
    b"ROOT_PART=userdata # headless.root_part=userdata\n"
    b"exec /bin/busybox switch_root /mnt/root /sbin/init\n"
)

ANDROID_ELF_INIT = b"\x7fELF\x02\x01\x01\x00" + (b"\x00" * 56)


def make_headless_ramdisk(*, comp: str = "lz4", kver: str | None = None) -> bytes:
    entries: list[tuple[str, int, bytes, int]] = [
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


def make_android_ramdisk(*, symlink_init: bool = False, comp: str = "gzip") -> bytes:
    if symlink_init:
        entries = [
            ("init", 0o120777, b"/system/bin/init", 1),
            ("system/bin/init", 0o100755, ANDROID_ELF_INIT, 1),
            ("first_stage_ramdisk/fstab.raven", 0o100644, b"# fstab\n", 1),
        ]
    else:
        entries = [
            ("init", 0o100755, ANDROID_ELF_INIT, 1),
            ("init.rc", 0o100644, b"on early-init\n", 1),
        ]
    cpio = build_cpio_newc(entries)
    return encode_lz4_legacy(cpio) if comp == "lz4" else gzip.compress(cpio, mtime=0)


def build_boot_v2(
    *,
    page_size: int = 4096,
    cmdline: str = "console=ttyMSM0,115200n8 headless.root_part=userdata",
    kernel_payload: bytes = b"\x1f\x8b\x08\x00KERNEL_V2",
    ramdisk_payload: bytes | None = None,
    dtb_payload: bytes = b"\xd0\x0d\xfe\xedDTB_V2",
) -> bytes:
    rd = ramdisk_payload if ramdisk_payload is not None else make_headless_ramdisk(comp="gzip")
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
    hdr[48:64] = b"flame".ljust(16, b"\x00")
    hdr[64:576] = cmdline.encode("ascii").ljust(512, b"\x00")
    struct.pack_into("<IQIIQ", hdr, 1632, 0, 0, 1660, len(dtb_payload), 0x01F00000)
    return bytes(hdr) + _pad_to(kernel_payload, page_size) + _pad_to(rd, page_size) + _pad_to(dtb_payload, page_size)


def build_boot_v3_v4(
    *,
    header_version: int = 4,
    kernel_payload: bytes = b"\x02\x21\x4c\x18KERNEL_V4",
    ramdisk_payload: bytes | None = None,
    cmdline: str = "",
) -> bytes:
    rd = ramdisk_payload if ramdisk_payload is not None else make_headless_ramdisk(comp="lz4")
    page_size = 4096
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
    hdr[44:1580] = cmdline.encode("ascii").ljust(1536, b"\x00")
    if header_version >= 4:
        struct.pack_into("<I", hdr, 1580, 0)
    out = bytes(hdr)
    if kernel_payload:
        out += _pad_to(kernel_payload, page_size)
    if rd:
        out += _pad_to(rd, page_size)
    return out


# Real 72-byte FDT compiled by `dtc -I dts -O dtb` from `/dts-v1/; / {};`
DTC_MINIMAL_FDT = bytes.fromhex(
    "d00dfeed00000048000000380000004800000028000000110000001000000000"
    "0000000000000010000000000000000000000000000000000000000100000000"
    "0000000200000009"
)

# Real 376-byte pdx223 base FDT compiled by `dtc -@` with /__symbols__/{firmware,arch_timer,tlmm}.
DTC_PDX223_BASE_FDT = bytes.fromhex(
    "d00dfeed00000178000000380000014c00000028000000110000001000000000"
    "0000002c00000114000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d776172650000000000000003000000040000000b"
    "00000001000000020000000174696d657200000000000003000000040000000b"
    "000000020000000200000001736f6340300000000000000170696e6374726c40"
    "663130303030300000000003000000040000000b000000030000000200000002"
    "000000015f5f73796d626f6c735f5f00000000030000000a000000132f666972"
    "6d7761726500000000000003000000070000001c2f74696d6572000000000003"
    "00000017000000272f736f6340302f70696e6374726c40663130303030300000"
    "000000020000000200000009636f6d70617469626c65007068616e646c650066"
    "69726d7761726500617263685f74696d657200746c6d6d00"
)

# Real 279-byte pdx223 overlay FDT compiled by `dtc -@` targeting &tlmm via /__fixups__.
DTC_PDX223_OVERLAY_FDT = bytes.fromhex(
    "d00dfeed0000011700000038000000ec00000028000000110000001000000000"
    "0000002b000000b4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000300000012"
    "6f6b00000000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000"
    "000000020000000200000009636f6d70617469626c6500746172676574006865"
    "61646c6573732d70686f6e652d6474626f00746c6d6d00"
)

# Real 327-byte pdx223 base FDT with /__symbols__/firmware removed (ABL-unbootable).
DTC_PDX223_NO_FIRMWARE_FDT = bytes.fromhex(
    "d00dfeed00000147000000380000012400000028000000110000001000000000"
    "00000023000000ec000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d7761726500000000000000020000000174696d65"
    "7200000000000003000000040000000b000000010000000200000001736f6340"
    "300000000000000170696e6374726c4066313030303030000000000300000004"
    "0000000b000000020000000200000002000000015f5f73796d626f6c735f5f00"
    "0000000300000007000000132f74696d6572000000000003000000170000001e"
    "2f736f6340302f70696e6374726c406631303030303000000000000200000002"
    "00000009636f6d70617469626c65007068616e646c6500617263685f74696d65"
    "7200746c6d6d00"
)

# Real 287-byte overlay FDT referencing nonexistent symbol &missing_node.
DTC_PDX223_BAD_OVERLAY_FDT = bytes.fromhex(
    "d00dfeed0000011f00000038000000ec00000028000000110000001000000000"
    "00000033000000b4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000400000012"
    "626164000000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000"
    "000000020000000200000009636f6d70617469626c6500746172676574006865"
    "61646c6573732d70686f6e652d6474626f006d697373696e675f6e6f646500"
)

# Real 360-byte pdx223 base FDT with phandle deleted from /soc@0/pinctrl@f100000 (fdtoverlay FDT_ERR_NOTFOUND).
DTC_PDX223_TLMM_NO_PHANDLE_FDT = bytes.fromhex(
    "d00dfeed00000168000000380000013c00000028000000110000001000000000"
    "0000002c00000104000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d776172650000000000000003000000040000000b"
    "00000001000000020000000174696d657200000000000003000000040000000b"
    "000000020000000200000001736f6340300000000000000170696e6374726c40"
    "66313030303030000000000200000002000000015f5f73796d626f6c735f5f00"
    "000000030000000a000000132f6669726d776172650000000000000300000007"
    "0000001c2f74696d657200000000000300000017000000272f736f6340302f70"
    "696e6374726c40663130303030300000000000020000000200000009636f6d70"
    "617469626c65007068616e646c65006669726d7761726500617263685f74696d"
    "657200746c6d6d00"
)

# Real 356-byte overlay FDT with /__symbols__/dangling = "/fragment@999/__overlay__/absent" (fdtoverlay FDT_ERR_BADOVERLAY).
DTC_PDX223_BAD_OVL_SYM_FDT = bytes.fromhex(
    "d00dfeed00000164000000380000013000000028000000110000001000000000"
    "00000034000000f8000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000300000012"
    "6f6b00000000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000262f667261676d656e7440303a7461726765743a3000000000"
    "00000002000000015f5f73796d626f6c735f5f0000000003000000210000002b"
    "2f667261676d656e74403939392f5f5f6f7665726c61795f5f2f616273656e74"
    "00000000000000020000000200000009636f6d70617469626c65007461726765"
    "7400686561646c6573732d70686f6e652d6474626f00746c6d6d0064616e676c"
    "696e6700"
)

# Real 406-byte base FDT where tlmm has phandle=<0> + linux,phandle=<5> (fdt_get_phandle returns 0 -> FDT_ERR_NOTFOUND).
DTC_PDX223_TLMM_PHANDLE_ZERO_FDT = bytes.fromhex(
    "d00dfeed00000196000000380000015c00000028000000110000001000000000"
    "0000003a00000124000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "34353000000000016669726d776172650000000000000003000000040000000b"
    "00000001000000020000000174696d657200000000000003000000040000000b"
    "000000020000000200000001736f6340300000000000000170696e6374726c40"
    "663130303030300000000003000000040000000b000000000000000300000004"
    "00000013000000050000000200000002000000015f5f73796d626f6c735f5f00"
    "000000030000000a000000212f6669726d776172650000000000000300000007"
    "0000002a2f74696d657200000000000300000017000000352f736f6340302f70"
    "696e6374726c40663130303030300000000000020000000200000009636f6d70"
    "617469626c65007068616e646c65006c696e75782c7068616e646c6500666972"
    "6d7761726500617263685f74696d657200746c6d6d00"
)

# Real 349-byte overlay FDT overwriting tlmm's phandle during merge while exporting /__symbols__/s (FDT_ERR_NOTFOUND).
DTC_PDX223_OVL_OVERWRITE_PHANDLE_SYM_FDT = bytes.fromhex(
    "d00dfeed0000015d000000380000013c00000028000000110000001000000000"
    "0000002100000104000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000030000000400000012"
    "00000002000000016368696c6400000000000002000000020000000200000001"
    "5f5f6669787570735f5f000000000003000000150000001a2f667261676d656e"
    "7440303a7461726765743a300000000000000002000000015f5f73796d626f6c"
    "735f5f00000000030000001e0000001f2f667261676d656e7440302f5f5f6f76"
    "65726c61795f5f2f6368696c64000000000000020000000200000009636f6d70"
    "617469626c6500746172676574007068616e646c6500746c6d6d007300"
)

# Real 331-byte overlay FDT with /__symbols__/phandle string property (fdtoverlay FDT_ERR_BADPHANDLE).
DTC_PDX223_OVL_SYM_NAMED_PHANDLE_FDT = bytes.fromhex(
    "d00dfeed0000014b000000380000012c00000028000000110000001000000000"
    "0000001f000000f4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000040000000b"
    "ffffffff000000015f5f6f7665726c61795f5f00000000016368696c64000000"
    "000000020000000200000002000000015f5f6669787570735f5f000000000003"
    "00000015000000122f667261676d656e7440303a7461726765743a3000000000"
    "00000002000000015f5f73796d626f6c735f5f00000000030000001e00000017"
    "2f667261676d656e7440302f5f5f6f7665726c61795f5f2f6368696c64000000"
    "000000020000000200000009636f6d70617469626c650074617267657400746c"
    "6d6d007068616e646c6500"
)

# Real 330-byte overlay FDT whose /__fixups__ mutates /__symbols__/s into invalid non-path bytes (fdtoverlay FDT_ERR_BADVALUE).
DTC_PDX223_OVL_FIXUP_CORRUPTS_SYM_FDT = bytes.fromhex(
    "d00dfeed0000014a000000380000012c00000028000000110000001000000000"
    "0000001e000000f4000000000000000000000000000000000000000100000000"
    "000000030000001800000000736f6e792c7064783232330071636f6d2c736d38"
    "3435300000000001667261676d656e744030000000000003000000070000000b"
    "2f736f6340300000000000015f5f6f7665726c61795f5f00000000016368696c"
    "64000000000000020000000200000002000000015f5f6669787570735f5f0000"
    "0000000300000011000000172f5f5f73796d626f6c735f5f3a733a3000000000"
    "00000002000000015f5f73796d626f6c735f5f00000000030000001e0000001c"
    "2f667261676d656e7440302f5f5f6f7665726c61795f5f2f6368696c64000000"
    "000000020000000200000009636f6d70617469626c65007461726765742d7061"
    "746800746c6d6d007300"
)


def _make_valid_fdt() -> bytes:
    return DTC_MINIMAL_FDT


def build_vendor_boot(
    *,
    header_version: int = 4,
    page_size: int = 2048,
    cmdline: str = "bootconfig headless.root_part=userdata",
    bootconfig: str = "androidboot.boot_devices=14700000.ufs\n",
    dlkm_payload: bytes | None = None,
    dtb_payload: bytes | None = None,
    kver: str = "6.1.99-headless-v1",
) -> bytes:
    if dtb_payload is None:
        dtb_payload = _make_valid_fdt()
    rd = dlkm_payload if dlkm_payload is not None else make_vendor_dlkm_ramdisk(kver)
    header_size = 2112 if header_version == 3 else 2128
    hdr = bytearray(_pad_to(b"\x00" * header_size, page_size))
    struct.pack_into("<8s5I", hdr, 0, b"VNDRBOOT", header_version, page_size, 0x10008000, 0x11000000, len(rd))
    hdr[28:2076] = cmdline.encode("ascii").ljust(2048, b"\x00")
    struct.pack_into("<I", hdr, 2076, 0x10000100)
    hdr[2080:2096] = b"raven".ljust(16, b"\x00")
    if header_version == 3:
        struct.pack_into("<IIQ", hdr, 2096, header_size, len(dtb_payload), 0x11F00000)
        return bytes(hdr) + _pad_to(rd, page_size) + _pad_to(dtb_payload, page_size)

    entry_size = 108
    bc_bytes = bootconfig.encode("utf-8")
    struct.pack_into("<IIQ4I", hdr, 2096, header_size, len(dtb_payload), 0x11F00000, entry_size, 1, entry_size, len(bc_bytes))
    table = bytearray(entry_size)
    struct.pack_into("<3I", table, 0, len(rd), 0, 3)
    table[12:44] = b"dlkm".ljust(32, b"\x00")
    return bytes(hdr) + _pad_to(rd, page_size) + _pad_to(dtb_payload, page_size) + _pad_to(bytes(table), page_size) + _pad_to(bc_bytes, page_size)


def build_dtbo(entry_count: int = 2, payload: bytes | None = None) -> bytes:
    entries_off = 32
    entry_sz = 32
    payload_start = entries_off + entry_count * entry_sz
    blob = _make_valid_fdt() if payload is None else payload
    total = payload_start + entry_count * len(blob)
    hdr = struct.pack(">8I", bootimg.DTBO_MAGIC, total, 32, entry_sz, entry_count, entries_off, 4096, 0)
    entries = bytearray()
    payloads = bytearray()
    for i in range(entry_count):
        off = payload_start + i * len(blob)
        entries += struct.pack(">8I", len(blob), off, i, 0, 0, 0, 0, 0)
        payloads += blob
    return hdr + bytes(entries) + bytes(payloads)


def build_vbmeta(*, flags: int = 0x2, release_string: str = "avbtool 1.2.0") -> bytes:
    hdr = bytearray(256)
    struct.pack_into(">4sIIQQI", hdr, 0, b"AVB0", 1, 0, 0, 0, 0)
    struct.pack_into(">I", hdr, bootimg.AVB_VBMETA_FLAGS_OFFSET, flags)
    rs = release_string.encode("ascii")[:47]
    hdr[128 : 128 + len(rs)] = rs
    return bytes(hdr)


def build_avb_footer(*, orig_size: int = 40960, vbmeta_offset: int = 40960, vbmeta_size: int = 256) -> bytes:
    ftr = bytearray(64)
    struct.pack_into(">4sIIQQQ", ftr, 0, b"AVBf", 1, 0, orig_size, vbmeta_offset, vbmeta_size)
    return bytes(ftr)


def make_devinfo_bytes(
    *,
    slot0: tuple[int, int] = (3, bootctrl.DEVINFO_FLAG_ACTIVE | bootctrl.DEVINFO_FLAG_SUCCESSFUL),
    slot1: tuple[int, int] = (3, bootctrl.DEVINFO_FLAG_SUCCESSFUL),
    major: int = 3,
    minor: int = 15,
) -> bytes:
    buf = bytearray(bootctrl.DEVINFO_SIZE)
    struct.pack_into("<IHH", buf, 0, bootctrl.DEVINFO_MAGIC, major, minor)
    buf[48], buf[49] = slot0
    buf[52], buf[53] = slot1
    return bytes(buf)


def make_bcb_disk(
    *,
    slot_suffix: str = "_a",
    slot0: tuple[int, int, int] = (15, 3, 1),  # prio, tries, successful
    slot1: tuple[int, int, int] = (14, 3, 1),
    nb_slot: int = 2,
) -> bytes:
    disk = bytearray(4096)
    raw = bytearray(bootctrl.BCB_SIZE)
    raw[0:4] = slot_suffix.encode("ascii").ljust(4, b"\x00")
    struct.pack_into("<I", raw, 4, bootctrl.BOOT_CTRL_MAGIC)
    raw[8] = bootctrl.BOOT_CTRL_VERSION
    raw[9] = nb_slot & 0x07
    for idx, (prio, tries, ok) in enumerate((slot0, slot1)):
        raw[12 + idx * 2] = (prio & 0x0F) | ((tries & 0x07) << 4) | (0x80 if ok else 0)
    crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF
    struct.pack_into("<I", raw, 28, crc)
    disk[bootctrl.BCB_OFFSET : bootctrl.BCB_OFFSET + bootctrl.BCB_SIZE] = raw
    return bytes(disk)


def make_gpt_disk(
    *,
    sector_size: int = 4096,
    total_sectors: int = 128,
    boot_a_flags: int = 3 | bootctrl.GPT_AB_FLAG_ACTIVE | (3 << bootctrl.GPT_AB_TRIES_SHIFT) | bootctrl.GPT_AB_FLAG_SUCCESSFUL,
    boot_b_flags: int = 2 | (3 << bootctrl.GPT_AB_TRIES_SHIFT) | bootctrl.GPT_AB_FLAG_SUCCESSFUL,
) -> bytes:
    num_entries = 32
    entry_size = 128
    disk = bytearray(total_sectors * sector_size)
    arr_size = num_entries * entry_size
    arr_sectors = (arr_size + sector_size - 1) // sector_size
    pri_arr_lba = 2
    bak_hdr_lba = total_sectors - 1
    bak_arr_lba = bak_hdr_lba - arr_sectors
    first_usable = 2 + arr_sectors
    last_usable = bak_arr_lba - 1
    disk_guid = bytes(range(1, 17))
    entries = bytearray(arr_size)

    def _entry(idx: int, name: str, start: int, end: int, fb: int) -> None:
        off = idx * entry_size
        entries[off : off + 16] = b"\x22" * 16
        entries[off + 16 : off + 32] = bytes([idx + 1]) * 16
        struct.pack_into("<QQ", entries, off + 32, start, end)
        entries[off + 54] = fb & 0xFF
        enc = name.encode("utf-16-le")[:70]
        entries[off + 56 : off + 56 + len(enc)] = enc

    _entry(0, "boot_a", first_usable, first_usable + 3, boot_a_flags)
    _entry(1, "boot_b", first_usable + 4, first_usable + 7, boot_b_flags)
    ecrc = zlib.crc32(entries) & 0xFFFFFFFF

    def _hdr(my_lba: int, alt_lba: int, part_lba: int) -> bytes:
        h = bytearray(sector_size)
        struct.pack_into("<8sIIII", h, 0, b"EFI PART", 0x00010000, 92, 0, 0)
        struct.pack_into("<QQQQ", h, 24, my_lba, alt_lba, first_usable, last_usable)
        h[56:72] = disk_guid
        struct.pack_into("<QIII", h, 72, part_lba, num_entries, entry_size, ecrc)
        struct.pack_into("<I", h, 16, zlib.crc32(h[:92]) & 0xFFFFFFFF)
        return bytes(h)

    disk[sector_size : 2 * sector_size] = _hdr(1, bak_hdr_lba, pri_arr_lba)
    disk[pri_arr_lba * sector_size : pri_arr_lba * sector_size + arr_size] = entries
    disk[bak_arr_lba * sector_size : bak_arr_lba * sector_size + arr_size] = entries
    disk[bak_hdr_lba * sector_size : (bak_hdr_lba + 1) * sector_size] = _hdr(bak_hdr_lba, 1, bak_arr_lba)
    return bytes(disk)


def make_boot_bundle_tar(
    work_dir: pathlib.Path,
    *,
    device: str = "raven",
    kver: str = "6.1.99-headless-v2",
    shell_mode: int = 0,
    include_modules_dep: bool = True,
    corrupt_inner_sha: bool = False,
    kernel_tag: bytes = b"V2",
) -> pathlib.Path:
    stage = work_dir / f"boot-stage-{device}-{kver}"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    cmdline = "bootconfig headless.root_part=userdata" + (" headless.shell=1" if shell_mode else "")
    boot_bytes = build_boot_v3_v4(kernel_payload=b"\x02\x21\x4c\x18KERNEL_" + kernel_tag)
    vboot_bytes = build_vendor_boot(cmdline=cmdline, kver=kver)
    dtbo_bytes = build_dtbo(entry_count=2)

    (stage / "boot.img").write_bytes(boot_bytes)
    (stage / "vendor_boot.img").write_bytes(vboot_bytes)
    (stage / "dtbo.img").write_bytes(dtbo_bytes)
    (stage / "build-info.txt").write_text(
        f"DEVICE={device}\nKERNEL_RELEASE={kver}\nBUILD_MODE=custom\n",
        encoding="utf-8",
        newline="\n",
    )
    manifest = {
        "schema_version": 1,
        "device": device,
        "kernel_release": kver,
        "boot_header_version": 4,
        "ramdisk_compression": "lz4",
        "shell_mode": shell_mode,
        "images": [
            {"partition": "boot", "file": "boot.img", "size": len(boot_bytes)},
            {"partition": "vendor_boot", "file": "vendor_boot.img", "size": len(vboot_bytes)},
            {"partition": "dtbo", "file": "dtbo.img", "size": len(dtbo_bytes)},
        ],
    }
    (stage / "boot-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")

    mod_src = work_dir / f"mod-src-{kver}"
    if mod_src.exists():
        shutil.rmtree(mod_src)
    mod_dir = mod_src / "lib" / "modules" / kver
    mod_dir.mkdir(parents=True)
    (mod_dir / "bcmdhd4389.ko").write_bytes(b"\x7fELFMOD_" + kernel_tag)
    if include_modules_dep:
        (mod_dir / "modules.dep").write_text("bcmdhd4389.ko:\n", encoding="utf-8", newline="\n")
    mod_tar = stage / f"modules-{kver}.tar.zst"
    _pack_tar_zst(mod_src, mod_tar)

    sums_lines = []
    for p in sorted(stage.iterdir()):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            if corrupt_inner_sha and p.name == "boot.img":
                digest = "0" * 64
            sums_lines.append(f"{digest}  {p.name}")
    (stage / "SHA256SUMS.txt").write_text("\n".join(sums_lines) + "\n", encoding="utf-8", newline="\n")

    out_tar = work_dir / f"headless-phone-boot-{device}.tar.zst"
    return _pack_tar_zst(stage, out_tar)


def make_system_bundle_tar(
    work_dir: pathlib.Path,
    *,
    device: str = "raven",
    version: str = "v0.2.0",
    files: dict[str, tuple[bytes, str]] | None = None,
    symlinks: dict[str, str] | None = None,
    default_enabled_services: list[str] | None = None,
    live_restart_services: list[str] | None = None,
    name_suffix: str = "",
) -> pathlib.Path:
    stage = work_dir / f"sys-stage-{version}{name_suffix}"
    if stage.exists():
        shutil.rmtree(stage)
    payload_root = stage / "payload"
    payload_root.mkdir(parents=True)

    manifest_files: list[dict] = []
    for abs_path, (content, mode_str) in (files or {}).items():
        rel = abs_path.lstrip("/")
        dst = payload_root / pathlib.PurePosixPath(rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(content)
        manifest_files.append(
            {
                "path": abs_path,
                "type": "file",
                "mode": mode_str,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
                "conffile": abs_path.startswith("/etc/"),
            }
        )
    for abs_path, target in (symlinks or {}).items():
        manifest_files.append({"path": abs_path, "type": "symlink", "target": target})

    manifest = {
        "schema_version": 1,
        "device": device,
        "version": version,
        "git_sha": "abcdef123456",
        "built_at": "2026-12-05T04:00:00Z",
        "payload_prefix": "payload",
        "files": manifest_files,
        "default_enabled_services": default_enabled_services or [],
        "live_restart_services": live_restart_services or [],
    }
    (stage / "system-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")

    out_tar = work_dir / f"headless-phone-system-{device}{name_suffix}.tar.zst"
    return _pack_tar_zst(stage, out_tar)


class FakeDeviceHarness:
    """Synthetic on-device environment in a temporary directory for end-to-end updater tests."""

    def __init__(
        self,
        td: pathlib.Path,
        *,
        device: str = "raven",
        active_slot: str | None = "a",
        running_kver: str = "6.1.99-headless-v1",
        bootloader: str = "slider-17.0-15681480",
        allow_bootloaders: str = "slider-17.0-15681480",
        backend: str = "devinfo",
        current_successful: bool = True,
        inactive_kind: str = "headless-phone",
        inactive_kver: str = "6.1.99-headless-v0",
        vbmeta_inactive_flags: int = 0x2,
        battery_capacity: int | None = 65,
        battery_voltage_uv: int | None = 3_850_000,
        battery_present: int | None = 1,
        part_size: int = 128 * 1024,
        seed_avb_footer_on_active: bool = False,
    ) -> None:
        self.root = td / "root"
        self.sysfs = td / "sys"
        self.proc = td / "proc"
        self.dev = td / "dev"
        self.state = self.root / "var" / "lib" / "headless-phone"
        self.modules = self.root / "lib" / "modules"
        self.parts_dir = td / "parts"
        for d in (
            self.root / "etc" / "headless-phone",
            self.sysfs / "class" / "power_supply",
            self.proc,
            self.dev,
            self.state,
            self.modules / running_kver,
            self.parts_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        (self.root / "etc" / "headless-phone" / "device").write_text(f"{device}\n", encoding="utf-8")
        (self.root / "etc" / "headless-phone" / "device.conf").write_text(
            f"DEVICE_CODENAME={device}\nDEVICE_NAME=Test {device}\nDEVICE_SOC=gs101\nKERNEL_BACKEND=grapheneos-6.1\n",
            encoding="utf-8",
        )
        (self.root / "etc" / "headless-phone" / "bootctrl.conf").write_text(
            f"BOOTCTRL_BACKEND={backend}\nBOOT_DEVICE=14700000.ufs\nBOOTCTRL_ALLOW_BOOTLOADERS={allow_bootloaders}\n",
            encoding="utf-8",
        )
        (self.modules / running_kver / "modules.dep").write_text("orig.ko:\n", encoding="utf-8")
        (self.modules / running_kver / "orig.ko").write_bytes(b"ORIG_KO_V1")

        cmdline_tokens = ["quiet"]
        if active_slot in ("a", "b"):
            cmdline_tokens.append(f"androidboot.slot_suffix=_{active_slot}")
        if bootloader:
            cmdline_tokens.append(f"androidboot.bootloader={bootloader}")
        (self.proc / "cmdline").write_text(" ".join(cmdline_tokens) + "\n", encoding="utf-8")

        if battery_capacity is not None or battery_voltage_uv is not None or battery_present is not None:
            bdir = self.sysfs / "class" / "power_supply" / "battery"
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / "type").write_text("Battery\n", encoding="utf-8")
            (bdir / "status").write_text("Charging\n", encoding="utf-8")
            if battery_present is not None:
                (bdir / "present").write_text(f"{battery_present}\n", encoding="utf-8")
            if battery_capacity is not None:
                (bdir / "capacity").write_text(f"{battery_capacity}\n", encoding="utf-8")
            if battery_voltage_uv is not None:
                (bdir / "voltage_now").write_text(f"{battery_voltage_uv}\n", encoding="utf-8")

        self.part_map: dict[str, pathlib.Path] = {}

        def _write_part(name: str, payload: bytes, *, append_avbf: bool = False) -> None:
            buf = bytearray(part_size)
            buf[: len(payload)] = payload
            if append_avbf:
                ftr = build_avb_footer(orig_size=len(payload))
                buf[part_size - 64 : part_size] = ftr
            p = self.parts_dir / f"{name}.img"
            p.write_bytes(bytes(buf))
            self.part_map[name] = p

        if active_slot in ("a", "b"):
            other = "b" if active_slot == "a" else "a"
            _write_part(f"boot_{active_slot}", build_boot_v3_v4(kernel_payload=b"\x02\x21\x4c\x18ORIG_A"), append_avbf=seed_avb_footer_on_active)
            _write_part(f"vendor_boot_{active_slot}", build_vendor_boot(kver=running_kver), append_avbf=seed_avb_footer_on_active)
            _write_part(f"dtbo_{active_slot}", build_dtbo(entry_count=2), append_avbf=seed_avb_footer_on_active)
            _write_part(f"vbmeta_{active_slot}", build_vbmeta(flags=0x2))

            if inactive_kind == "headless-phone":
                _write_part(f"boot_{other}", build_boot_v3_v4(kernel_payload=b"\x02\x21\x4c\x18OTHER_HP"))
                _write_part(f"vendor_boot_{other}", build_vendor_boot(kver=inactive_kver))
                _write_part(f"dtbo_{other}", build_dtbo(entry_count=2))
            elif inactive_kind == "android":
                _write_part(
                    f"boot_{other}",
                    build_boot_v3_v4(kernel_payload=b"\x02\x21\x4c\x18ANDROID_K", ramdisk_payload=make_android_ramdisk()),
                    append_avbf=True,
                )
                _write_part(
                    f"vendor_boot_{other}",
                    build_vendor_boot(cmdline="androidboot.hardware=raven", dlkm_payload=make_android_ramdisk()),
                )
                _write_part(f"dtbo_{other}", build_dtbo(entry_count=2))
            elif inactive_kind == "empty":
                _write_part(f"boot_{other}", b"")
                _write_part(f"vendor_boot_{other}", b"")
                _write_part(f"dtbo_{other}", b"")
            else:
                _write_part(f"boot_{other}", b"CORRUPT_GARBAGE" * 8)
                _write_part(f"vendor_boot_{other}", b"CORRUPT_GARBAGE" * 8)
                _write_part(f"dtbo_{other}", build_dtbo(entry_count=2))

            _write_part(f"vbmeta_{other}", build_vbmeta(flags=vbmeta_inactive_flags))
        else:
            _write_part("boot", build_boot_v3_v4(kernel_payload=b"\x02\x21\x4c\x18ORIG_SINGLE"))
            _write_part("vendor_boot", build_vendor_boot(kver=running_kver))
            _write_part("dtbo", build_dtbo(entry_count=2))

        self.bootctrl_file = td / "bootctrl.img"
        if backend == "devinfo":
            s_cur_flags = bootctrl.DEVINFO_FLAG_ACTIVE | (bootctrl.DEVINFO_FLAG_SUCCESSFUL if current_successful else 0)
            s_oth_flags = bootctrl.DEVINFO_FLAG_SUCCESSFUL
            slot0 = (3, s_cur_flags) if active_slot == "a" else (3, s_oth_flags)
            slot1 = (3, s_oth_flags) if active_slot == "a" else (3, s_cur_flags)
            self.bootctrl_file.write_bytes(make_devinfo_bytes(slot0=slot0, slot1=slot1))
        elif backend == "bcb":
            s_cur = (15, 3, 1 if current_successful else 0)
            s_oth = (14, 3, 1)
            self.bootctrl_file.write_bytes(
                make_bcb_disk(
                    slot_suffix=f"_{active_slot or 'a'}",
                    slot0=s_cur if active_slot == "a" else s_oth,
                    slot1=s_oth if active_slot == "a" else s_cur,
                )
            )
        elif backend == "gpt-ab":
            f_cur = 3 | bootctrl.GPT_AB_FLAG_ACTIVE | (3 << bootctrl.GPT_AB_TRIES_SHIFT) | (
                bootctrl.GPT_AB_FLAG_SUCCESSFUL if current_successful else 0
            )
            f_oth = 2 | (3 << bootctrl.GPT_AB_TRIES_SHIFT) | bootctrl.GPT_AB_FLAG_SUCCESSFUL
            self.bootctrl_file.write_bytes(
                make_gpt_disk(
                    boot_a_flags=f_cur if active_slot == "a" else f_oth,
                    boot_b_flags=f_oth if active_slot == "a" else f_cur,
                )
            )
        else:
            self.bootctrl_file.write_bytes(b"\x00" * 128)

        self.commands: list[list[str]] = []
        self.active_services: set[str] = {"charge-limit.service", "ssh.service"}
        self.unit_enabled_states: dict[str, tuple[int, str]] = {}
        self.unit_show_outputs: dict[str, str] = {}

        def fake_run(cmd: list[str], **_kwargs):
            self.commands.append(list(cmd))
            if cmd[:3] == ["systemctl", "is-active", "--quiet"]:
                rc = 0 if cmd[3] in self.active_services else 3
                return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")
            if cmd[:2] == ["systemctl", "is-enabled"] and len(cmd) >= 3:
                unit = cmd[2]
                if unit in self.unit_enabled_states:
                    rc, out = self.unit_enabled_states[unit]
                    return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="enabled\n", stderr="")
            if cmd[:2] == ["systemctl", "show"] and len(cmd) >= 3:
                unit = cmd[-1]
                out = self.unit_show_outputs.get(unit, f"{unit}\n{unit}\n")
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        self.ctx = hupd.UpdateContext(
            root_dir=self.root,
            sysfs_dir=self.sysfs,
            proc_dir=self.proc,
            dev_dir=self.dev,
            state_dir=self.state,
            modules_dir=self.modules,
            require_root=False,
            require_blkdev=False,
            running_kver=running_kver,
            zstd_cmd=_test_zstd_cmd(),
            part_map=self.part_map,
            bootctrl_device_path=self.bootctrl_file,
            run_cmd=fake_run,
        )


# ---------------------------------------------------------------------------
# 1. headless_bootimg Tests
# ---------------------------------------------------------------------------


class TestHeadlessBootImg(unittest.TestCase):
    def test_parse_headers_v2_v3_v4_vendor_boot_dtbo_vbmeta_and_avbf(self) -> None:
        v2 = bootimg.parse_boot_image_bytes(build_boot_v2(), "boot-v2.img")
        self.assertEqual(v2["format"], "boot")
        self.assertEqual(v2["header_version"], 2)
        self.assertGreater(v2["dtb_size"], 0)
        self.assertEqual(v2["ramdisk_compression"], "gzip")

        v3 = bootimg.parse_boot_image_bytes(build_boot_v3_v4(header_version=3), "boot-v3.img")
        self.assertEqual(v3["header_version"], 3)
        self.assertEqual(v3["ramdisk_compression"], "lz4")

        v4 = bootimg.parse_boot_image_bytes(build_boot_v3_v4(header_version=4), "boot-v4.img")
        self.assertEqual(v4["header_version"], 4)

        vb3 = bootimg.parse_boot_image_bytes(build_vendor_boot(header_version=3), "vendor_boot-v3.img")
        self.assertEqual(vb3["format"], "vendor_boot")
        self.assertEqual(vb3["header_version"], 3)

        vb4 = bootimg.parse_boot_image_bytes(build_vendor_boot(header_version=4), "vendor_boot-v4.img")
        self.assertEqual(vb4["format"], "vendor_boot")
        self.assertEqual(vb4["header_version"], 4)
        self.assertEqual(vb4["ramdisk_table"][0]["type_name"], "dlkm")
        self.assertIn("14700000.ufs", vb4["bootconfig"])

        dtbo = bootimg.parse_boot_image_bytes(build_dtbo(entry_count=3), "dtbo.img")
        self.assertEqual(dtbo["format"], "dtbo")
        self.assertEqual(dtbo["entry_count"], 3)

        # AVB0 vbmeta flags at offset 120:
        for flags, expect_ht, expect_verif in (
            (0x0, False, False),
            (0x1, True, False),
            (0x2, False, True),
            (0x3, True, True),
        ):
            vbm = bootimg.parse_boot_image_bytes(build_vbmeta(flags=flags), "vbmeta.img")
            self.assertEqual(vbm["format"], "vbmeta")
            self.assertEqual(vbm["flags"], flags)
            self.assertEqual(vbm["hashtree_disabled"], expect_ht)
            self.assertEqual(vbm["verification_disabled"], expect_verif)

        # AVBf footer parsing
        ftr_bytes = build_avb_footer(orig_size=12345, vbmeta_offset=16384, vbmeta_size=256)
        ftr = bootimg.parse_avb_footer_bytes(b"\x00" * 128 + ftr_bytes)
        self.assertIsNotNone(ftr)
        assert ftr is not None
        self.assertEqual(ftr["magic"], "AVBf")
        self.assertEqual(ftr["original_image_size"], 12345)
        self.assertIsNone(bootimg.parse_avb_footer_bytes(b"\x00" * 128))

    def test_bounded_initramfs_lz4_gzip_raw_cpio_and_bomb_cap(self) -> None:
        for comp in ("lz4", "gzip", "raw"):
            rd = make_headless_ramdisk(comp=comp, kver="6.1.99-test")
            info = bootimg.inspect_initramfs(rd)
            self.assertTrue(info["parsed"], comp)
            self.assertTrue(info["is_headless_init"], comp)
            self.assertEqual(info["init_kind"], "headless-script")
            self.assertEqual(info["module_kvers"], ["6.1.99-test"])

        # Gzip decompression bomb rejected under small cap
        big_gz = gzip.compress(b"\x00" * (128 * 1024), mtime=0)
        res_gz = bootimg.inspect_initramfs(big_gz, max_decompressed=1024)
        self.assertFalse(res_gz["parsed"])
        self.assertFalse(res_gz["is_headless_init"])

        # Legacy LZ4 RLE bomb rejected under small cap
        rle_blk = bytes([0x1F, ord("A"), 1, 0]) + (b"\xff" * 16) + bytes([0])
        rle_stream = struct.pack("<II", bootimg.LZ4_LEGACY_MAGIC, len(rle_blk)) + rle_blk
        res_lz4 = bootimg.inspect_initramfs(rle_stream, max_decompressed=1024)
        self.assertFalse(res_lz4["parsed"])

    def test_headless_kver_stamp_populates_module_kvers_without_lib_modules(self) -> None:
        def _make_zero_mod_ramdisk(stamp: bytes, *, comp: str = "lz4") -> bytes:
            cpio = build_cpio_newc(
                [
                    ("init", 0o100755, HEADLESS_INIT_SCRIPT, 1),
                    ("etc", 0o040755, b"", 2),
                    ("etc/headless-kver", 0o100644, stamp, 1),
                ]
            )
            if comp == "lz4":
                return encode_lz4_legacy(cpio)
            if comp == "gzip":
                return gzip.compress(cpio, mtime=0)
            return cpio

        for comp in ("lz4", "gzip", "raw"):
            rd = _make_zero_mod_ramdisk(b"7.3.8-pdx223\n", comp=comp)
            info = bootimg.inspect_initramfs(rd)
            self.assertTrue(info["parsed"], comp)
            self.assertTrue(info["is_headless_init"], comp)
            self.assertEqual(info["module_kvers"], ["7.3.8-pdx223"], comp)

        # Malformed or unsafe etc/headless-kver payloads must never enter module_kvers.
        for bad_stamp in (b"../etc/passwd\n", b"7.3.8\nextra\n", b"7.3.8 bad\n", b"7.3..8\n", b""):
            info_bad = bootimg.inspect_initramfs(_make_zero_mod_ramdisk(bad_stamp, comp="raw"))
            self.assertTrue(info_bad["parsed"])
            self.assertEqual(info_bad["module_kvers"], [])

        # Zero-module Header v4 boot + single-platform vendor_boot (pdx223 layout) classifies cleanly
        # with module_kvers populated from etc/headless-kver.
        plat_only_rd = encode_lz4_legacy(build_cpio_newc([("first_stage_ramdisk", 0o040755, b"", 2)]))
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            b_pdx = base / "boot_pdx223.img"
            vb_pdx = base / "vendor_boot_pdx223.img"
            b_pdx.write_bytes(build_boot_v3_v4(ramdisk_payload=_make_zero_mod_ramdisk(b"7.3.8-pdx223\n", comp="lz4")))
            vb_pdx.write_bytes(build_vendor_boot(dlkm_payload=plat_only_rd))
            cls = bootimg.classify_slot(boot_path=b_pdx, vendor_boot_path=vb_pdx)
            self.assertEqual(cls["classification"], "headless-phone")
            self.assertEqual(cls["module_kvers"], ["7.3.8-pdx223"])

    def test_classify_slot_headless_android_empty_and_unknown_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 1. headless-phone Header v4 classic (boot + vendor_boot)
            b_hp = base / "boot_hp.img"
            vb_hp = base / "vboot_hp.img"
            b_hp.write_bytes(build_boot_v3_v4())
            vb_hp.write_bytes(build_vendor_boot(kver="6.1.99-hp"))
            c_hp = bootimg.classify_slot(boot_path=b_hp, vendor_boot_path=vb_hp)
            self.assertEqual(c_hp["classification"], "headless-phone")
            self.assertEqual(c_hp["module_kvers"], ["6.1.99-hp"])

            # 2. headless-phone Header v4 split (kernel-only boot + init_boot + vendor_kernel_boot)
            b_konly = base / "boot_konly.img"
            ib_hp = base / "init_boot_hp.img"
            vkb_hp = base / "vkboot_hp.img"
            b_konly.write_bytes(build_boot_v3_v4(ramdisk_payload=b""))
            ib_hp.write_bytes(build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=make_headless_ramdisk(comp="lz4")))
            vkb_hp.write_bytes(build_vendor_boot(kver="6.18.0-rango"))
            c_split = bootimg.classify_slot(boot_path=b_konly, init_boot_path=ib_hp, vendor_kernel_boot_path=vkb_hp)
            self.assertEqual(c_split["classification"], "headless-phone")
            self.assertEqual(c_split["module_kvers"], ["6.18.0-rango"])

            # 3. headless-phone Header v2 monolithic
            b_v2 = base / "boot_v2.img"
            b_v2.write_bytes(build_boot_v2())
            c_v2 = bootimg.classify_slot(boot_path=b_v2)
            self.assertEqual(c_v2["classification"], "headless-phone")

            # 4. Stock Android (ELF /init) & symlink /init -> /system/bin/init
            b_and = base / "boot_android.img"
            b_and.write_bytes(build_boot_v3_v4(ramdisk_payload=make_android_ramdisk(symlink_init=False)))
            self.assertEqual(bootimg.classify_slot(boot_path=b_and)["classification"], "android")

            b_and_sym = base / "boot_android_sym.img"
            b_and_sym.write_bytes(build_boot_v3_v4(ramdisk_payload=make_android_ramdisk(symlink_init=True)))
            self.assertEqual(bootimg.classify_slot(boot_path=b_and_sym)["classification"], "android")

            # 5. Empty slot (0x00 and 0xFF)
            b_zero = base / "boot_zero.img"
            vb_zero = base / "vboot_zero.img"
            b_zero.write_bytes(b"\x00" * 8192)
            vb_zero.write_bytes(b"\x00" * 8192)
            self.assertEqual(bootimg.classify_slot(boot_path=b_zero, vendor_boot_path=vb_zero)["classification"], "empty")

            b_ff = base / "boot_ff.img"
            b_ff.write_bytes(b"\xff" * 8192)
            self.assertEqual(bootimg.classify_slot(boot_path=b_ff)["classification"], "empty")

            # 6. Fail-closed unknown cases: corrupt magic, mixed headless boot + Android vendor_boot, partial empty
            b_corrupt = base / "boot_corrupt.img"
            b_corrupt.write_bytes(b"RANDOM_JUNK" * 100)
            self.assertEqual(bootimg.classify_slot(boot_path=b_corrupt)["classification"], "unknown")

            vb_and = base / "vboot_android.img"
            vb_and.write_bytes(build_vendor_boot(cmdline="androidboot.hardware=raven"))
            self.assertEqual(bootimg.classify_slot(boot_path=b_hp, vendor_boot_path=vb_and)["classification"], "unknown")

            self.assertEqual(bootimg.classify_slot(boot_path=b_zero, vendor_boot_path=vb_hp)["classification"], "unknown")

    def test_classify_slot_full_empty_probe_and_mixed_boot_init_boot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # (a) Erased header with non-zero bytes later (>1 MiB into partition) MUST be 'unknown', not 'empty'!
            b_late_nonzero = base / "boot_late_nonzero.img"
            buf = bytearray(2 * 1024 * 1024)
            buf[1_500_000] = 0x5A
            b_late_nonzero.write_bytes(buf)
            self.assertEqual(bootimg.classify_slot(boot_path=b_late_nonzero)["classification"], "unknown")

            # Genuinely all-zero 2 MiB partition IS 'empty'
            b_full_zero = base / "boot_full_zero.img"
            b_full_zero.write_bytes(b"\x00" * (2 * 1024 * 1024))
            self.assertEqual(bootimg.classify_slot(boot_path=b_full_zero)["classification"], "empty")

            # (b) Headless boot + Android init_boot MUST NOT classify as 'headless-phone'!
            b_hp = base / "boot_hp.img"
            vb_hp = base / "vboot_hp.img"
            ib_and = base / "init_boot_android.img"
            b_hp.write_bytes(build_boot_v3_v4())
            vb_hp.write_bytes(build_vendor_boot(kver="6.1.99-hp"))
            ib_and.write_bytes(
                build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=make_android_ramdisk(comp="lz4"))
            )
            c_mixed = bootimg.classify_slot(boot_path=b_hp, init_boot_path=ib_and, vendor_boot_path=vb_hp)
            self.assertNotEqual(c_mixed["classification"], "headless-phone")
            self.assertIn(c_mixed["classification"], ("unknown", "android"))

            # Headless boot + corrupt/unreadable init_boot ramdisk MUST NOT classify as 'headless-phone'!
            ib_bad = base / "init_boot_corrupt.img"
            ib_bad.write_bytes(build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=b"NOT_A_VALID_RAMDISK"))
            c_bad_ib = bootimg.classify_slot(boot_path=b_hp, init_boot_path=ib_bad, vendor_boot_path=vb_hp)
            self.assertEqual(c_bad_ib["classification"], "unknown")

            # Kernel-only boot + init_boot with /sepolicy Android marker -> 'android'
            b_konly = base / "boot_konly.img"
            b_konly.write_bytes(build_boot_v3_v4(ramdisk_payload=b""))
            sepolicy_cpio = build_cpio_newc(
                [
                    ("sepolicy", 0o100644, b"SEPOLICY_BINARY", 1),
                    ("init", 0o100755, b"#!/bin/sh\necho hi\n", 1),
                ]
            )
            ib_sepol = base / "init_boot_sepol.img"
            ib_sepol.write_bytes(
                build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=gzip.compress(sepolicy_cpio, mtime=0))
            )
            self.assertEqual(
                bootimg.classify_slot(boot_path=b_konly, init_boot_path=ib_sepol)["classification"],
                "android",
            )

            # Headless boot v4 lacking headless.root_part= in cmdline -> 'unknown'
            self.assertEqual(bootimg.classify_slot(boot_path=b_hp)["classification"], "unknown")


# ---------------------------------------------------------------------------
# 2. headless_bootctrl Tests
# ---------------------------------------------------------------------------


class TestHeadlessBootCtrl(unittest.TestCase):
    def test_set_active_slot_roundtrip_devinfo_gpt_ab_and_bcb(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 1. devinfo round-trip
            devinfo_p = base / "devinfo.img"
            devinfo_p.write_bytes(make_devinfo_bytes())
            st0 = bootctrl.inspect("devinfo", device_path=devinfo_p, require_blkdev=False)
            self.assertTrue(st0["valid"])
            self.assertEqual(st0["active_slot"], 0)

            ok, msg = bootctrl.set_active_slot(
                "b",
                tries=3,
                backend="devinfo",
                allow_bootloaders="slider-17.0-15681480",
                bootloader="slider-17.0-15681480",
                current_slot="a",
                device_path=devinfo_p,
                require_blkdev=False,
            )
            self.assertTrue(ok, msg)
            st1 = bootctrl.inspect("devinfo", device_path=devinfo_p, require_blkdev=False)
            self.assertTrue(st1["valid"])
            self.assertEqual(st1["active_slot"], 1)
            self.assertTrue(st1["slots"]["b"]["active"])
            self.assertFalse(st1["slots"]["b"]["successful"])
            self.assertFalse(st1["slots"]["b"]["unbootable"])
            self.assertEqual(st1["slots"]["b"]["tries_remaining"], 3)
            self.assertFalse(st1["slots"]["a"]["active"])
            self.assertTrue(st1["slots"]["a"]["successful"])

            # 2. gpt-ab round-trip (4096 and 512 sector sizes)
            for ssz in (4096, 512):
                gpt_p = base / f"gpt-{ssz}.img"
                gpt_p.write_bytes(make_gpt_disk(sector_size=ssz))
                gst0 = bootctrl.inspect("gpt-ab", device_path=gpt_p, require_blkdev=False)
                self.assertTrue(gst0["valid"])
                self.assertEqual(gst0["active_slot"], 0)

                ok, msg = bootctrl.set_active_slot(
                    1,
                    tries=3,
                    backend="gpt-ab",
                    allow_bootloaders="qcom-bl-1.0",
                    bootloader="qcom-bl-1.0",
                    current_slot=0,
                    device_path=gpt_p,
                    require_blkdev=False,
                )
                self.assertTrue(ok, msg)
                gst1 = bootctrl.inspect("gpt-ab", device_path=gpt_p, require_blkdev=False)
                self.assertTrue(gst1["valid"])
                self.assertEqual(gst1["active_slot"], 1)
                self.assertEqual(gst1["slots"]["b"]["priority"], 3)
                self.assertEqual(gst1["slots"]["b"]["tries_remaining"], 3)
                self.assertFalse(gst1["slots"]["b"]["successful"])
                self.assertEqual(gst1["slots"]["a"]["priority"], 2)
                self.assertFalse(gst1["slots"]["a"]["active"])
                self.assertTrue(gst1["slots"]["a"]["successful"])

            # 3. bcb round-trip
            bcb_p = base / "misc.img"
            bcb_p.write_bytes(make_bcb_disk())
            bst0 = bootctrl.inspect("bcb", device_path=bcb_p, require_blkdev=False)
            self.assertTrue(bst0["valid"])
            self.assertEqual(bst0["active_slot"], 0)

            ok, msg = bootctrl.set_active_slot(
                "b",
                tries=3,
                backend="bcb",
                allow_bootloaders="uboot-2026",
                bootloader="uboot-2026",
                current_slot="a",
                device_path=bcb_p,
                require_blkdev=False,
            )
            self.assertTrue(ok, msg)
            bst1 = bootctrl.inspect("bcb", device_path=bcb_p, require_blkdev=False)
            self.assertTrue(bst1["valid"])
            self.assertEqual(bst1["active_slot"], 1)
            self.assertEqual(bst1["slots"]["b"]["priority"], 15)
            self.assertEqual(bst1["slots"]["b"]["tries_remaining"], 3)
            self.assertFalse(bst1["slots"]["b"]["successful"])
            self.assertEqual(bst1["slots"]["a"]["priority"], 14)
            self.assertTrue(bst1["slots"]["a"]["successful"])

    def test_set_active_slot_bootloader_allowlist_and_unconfirmed_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # Bootloader allowlist blocks writes on ALL backends without mutating a single byte
            cases = [
                ("devinfo", make_devinfo_bytes()),
                ("gpt-ab", make_gpt_disk()),
                ("bcb", make_bcb_disk()),
            ]
            for backend, raw in cases:
                p = base / f"{backend}-bl.img"
                p.write_bytes(raw)
                ok, reason = bootctrl.set_active_slot(
                    "b",
                    tries=3,
                    backend=backend,
                    allow_bootloaders="allowed-bl-1",
                    bootloader="unknown-bl-2",
                    current_slot="a",
                    device_path=p,
                    require_blkdev=False,
                )
                self.assertFalse(ok)
                self.assertIn("allowlist", reason)
                self.assertEqual(p.read_bytes(), raw)

            # Unconfirmed current slot (successful=0) blocks slot switch unless allow_unconfirmed_current=True
            unconf_cases = [
                (
                    "devinfo",
                    make_devinfo_bytes(slot0=(2, bootctrl.DEVINFO_FLAG_ACTIVE), slot1=(3, bootctrl.DEVINFO_FLAG_SUCCESSFUL)),
                ),
                (
                    "gpt-ab",
                    make_gpt_disk(boot_a_flags=3 | bootctrl.GPT_AB_FLAG_ACTIVE | (2 << bootctrl.GPT_AB_TRIES_SHIFT)),
                ),
                (
                    "bcb",
                    make_bcb_disk(slot0=(15, 2, 0), slot1=(14, 3, 1)),
                ),
            ]
            for backend, raw in unconf_cases:
                p = base / f"{backend}-unconf.img"
                p.write_bytes(raw)
                ok, reason = bootctrl.set_active_slot(
                    "b",
                    tries=3,
                    backend=backend,
                    allow_bootloaders="bl-1",
                    bootloader="bl-1",
                    current_slot="a",
                    device_path=p,
                    require_blkdev=False,
                )
                self.assertFalse(ok, backend)
                self.assertIn("successful", reason)
                self.assertEqual(p.read_bytes(), raw)

                ok2, msg2 = bootctrl.set_active_slot(
                    "b",
                    tries=3,
                    backend=backend,
                    allow_bootloaders="bl-1",
                    bootloader="bl-1",
                    current_slot="a",
                    allow_unconfirmed_current=True,
                    device_path=p,
                    require_blkdev=False,
                )
                self.assertTrue(ok2, msg2)

    def test_devinfo_8kib_v3_19_rango_preserves_trailing_tlv_records(self) -> None:
        # Mirror live Pixel 10 Pro Fold (rango / Tensor G5 lga) 8 KiB devinfo v3.19 layout:
        #   - 0x00..0x7F: fixed 128-byte header ("DEVI", v3.19, 0x30=02 03 00 00, 0x34=02 04 00 00)
        #   - 0x80..0x1FFF: DIFR/DIUS TLV records that must never be touched or truncated.
        hdr = bytearray(
            make_devinfo_bytes(
                slot0=(2, bootctrl.DEVINFO_FLAG_UNBOOTABLE | bootctrl.DEVINFO_FLAG_SUCCESSFUL),
                slot1=(2, bootctrl.DEVINFO_FLAG_ACTIVE),
                major=3,
                minor=19,
            )
        )
        tail = bytearray(8192 - bootctrl.DEVINFO_SIZE)
        tail[0:16] = b"DIFR\x01\x00\x00\x00\x10\x00\x00\x00rango\x00\x00\x00"[:16]
        tail[128:144] = b"DIUS\x02\x00\x00\x00\x20\x00\x00\x00deepspac"[:16]
        tail[-16:] = b"\xDE\xAD\xBE\xEF" * 4
        orig_tail = bytes(tail)
        img_bytes = bytes(hdr) + orig_tail
        self.assertEqual(len(img_bytes), 8192)

        # Direct byte parsers accept both 128-byte header slices and full 8 KiB images.
        for buf in (bytes(hdr), img_bytes):
            parsed, detail = bootctrl.parse_devinfo_bytes(buf)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(detail, "v3.19")
            self.assertEqual(parsed["active_slot"], 1)
            self.assertEqual(parsed["slots"]["b"]["tries_remaining"], 2)
            self.assertFalse(parsed["slots"]["b"]["successful"])
            self.assertTrue(parsed["slots"]["a"]["unbootable"])
            ok_val, vdetail = bootctrl.validate_devinfo_bytes(buf, slot=1)
            self.assertTrue(ok_val)
            self.assertEqual(vdetail, "v3.19")

        with tempfile.TemporaryDirectory() as td:
            devinfo_p = pathlib.Path(td) / "devinfo_rango_8k.img"
            devinfo_p.write_bytes(img_bytes)

            st0 = bootctrl.inspect("devinfo", device_path=devinfo_p, require_blkdev=False)
            self.assertTrue(st0["valid"])
            self.assertEqual(st0["active_slot"], 1)
            self.assertEqual(st0["active_suffix"], "_b")
            self.assertEqual(st0["meta"]["version"], "v3.19")

            # mark_devinfo_fd marks slot 1 successful=1 and leaves bytes[128:8192] untouched.
            fd = os.open(str(devinfo_p), bootctrl._open_flags(writable=True))
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = bootctrl.mark_devinfo_fd(fd, slot=1, inspect_only=False, label=str(devinfo_p))
            finally:
                os.close(fd)
            self.assertEqual(rc, 0)
            after_mark = devinfo_p.read_bytes()
            self.assertEqual(len(after_mark), 8192)
            self.assertEqual(after_mark[bootctrl.DEVINFO_SIZE :], orig_tail)

            st1 = bootctrl.inspect("devinfo", device_path=devinfo_p, require_blkdev=False)
            self.assertTrue(st1["valid"])
            self.assertEqual(st1["active_slot"], 1)
            self.assertTrue(st1["slots"]["b"]["successful"])

            # set_active_slot switches to slot 'a' and leaves bytes[128:8192] untouched.
            ok, msg = bootctrl.set_active_slot(
                "a",
                tries=3,
                backend="devinfo",
                allow_bootloaders="deepspace-17.4-16075580",
                bootloader="deepspace-17.4-16075580",
                current_slot="b",
                device_path=devinfo_p,
                require_blkdev=False,
            )
            self.assertTrue(ok, msg)
            after_switch = devinfo_p.read_bytes()
            self.assertEqual(len(after_switch), 8192)
            self.assertEqual(after_switch[bootctrl.DEVINFO_SIZE :], orig_tail)

            st2 = bootctrl.inspect("devinfo", device_path=devinfo_p, require_blkdev=False)
            self.assertTrue(st2["valid"])
            self.assertEqual(st2["active_slot"], 0)
            self.assertTrue(st2["slots"]["a"]["active"])
            self.assertFalse(st2["slots"]["a"]["unbootable"])
            self.assertFalse(st2["slots"]["a"]["successful"])
            self.assertEqual(st2["slots"]["a"]["tries_remaining"], 3)
            self.assertFalse(st2["slots"]["b"]["active"])
            self.assertTrue(st2["slots"]["b"]["successful"])

    def test_devinfo_ufs_boot_lun_switch_verify_dry_run_and_rollback_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            devinfo_p = base / "devinfo.img"
            devinfo_p.write_bytes(
                make_devinfo_bytes(
                    slot0=(3, bootctrl.DEVINFO_FLAG_SUCCESSFUL),
                    slot1=(2, bootctrl.DEVINFO_FLAG_ACTIVE | bootctrl.DEVINFO_FLAG_SUCCESSFUL),
                )
            )

            sysfs = base / "sys"
            sys_block = sysfs / "class" / "block"
            sys_block.mkdir(parents=True)
            pixel_dir = sysfs / "devices" / "platform" / "14700000.ufs" / "pixel"
            pixel_dir.mkdir(parents=True)
            lun_p = pixel_dir / "boot_lun_enabled"
            lun_p.write_text("0x00000002\n", encoding="utf-8")

            # 1. inspect() reads boot_lun_enabled into meta when boot_device + sysfs exist.
            st0 = bootctrl.inspect(
                "devinfo",
                boot_device="14700000.ufs",
                device_path=devinfo_p,
                require_blkdev=False,
                sys_block=sys_block,
            )
            self.assertTrue(st0["valid"])
            self.assertEqual(st0["meta"].get("boot_lun_enabled"), 2)

            # 2. dry_run checks boot_lun_enabled without mutating devinfo or boot_lun_enabled.
            orig_devinfo = devinfo_p.read_bytes()
            ok_dry, msg_dry = bootctrl.set_active_slot(
                "a",
                tries=3,
                backend="devinfo",
                boot_device="14700000.ufs",
                allow_bootloaders="slider-17.0-15681480",
                bootloader="slider-17.0-15681480",
                current_slot="b",
                dry_run=True,
                device_path=devinfo_p,
                require_blkdev=False,
                sys_block=sys_block,
            )
            self.assertTrue(ok_dry, msg_dry)
            self.assertIn("boot_lun=1", msg_dry)
            self.assertEqual(devinfo_p.read_bytes(), orig_devinfo)
            self.assertEqual(lun_p.read_text(encoding="utf-8"), "0x00000002\n")

            # 3. Live switch b -> a writes devinfo AND switches boot_lun_enabled -> 1 (verified).
            ok_a, msg_a = bootctrl.set_active_slot(
                "a",
                tries=3,
                backend="devinfo",
                boot_device="14700000.ufs",
                allow_bootloaders="slider-17.0-15681480",
                bootloader="slider-17.0-15681480",
                current_slot="b",
                device_path=devinfo_p,
                require_blkdev=False,
                sys_block=sys_block,
            )
            self.assertTrue(ok_a, msg_a)
            self.assertIn("boot_lun=1", msg_a)
            self.assertEqual(int(lun_p.read_text(encoding="utf-8").strip(), 0), 1)
            st1 = bootctrl.inspect(
                "devinfo",
                boot_device="14700000.ufs",
                device_path=devinfo_p,
                require_blkdev=False,
                sys_block=sys_block,
            )
            self.assertEqual(st1["active_slot"], 0)
            self.assertEqual(st1["meta"].get("boot_lun_enabled"), 1)

            # 4. Rollback a -> b (preserving successful=1) switches boot_lun_enabled back -> 2.
            ok_b, msg_b = bootctrl.set_active_slot(
                "b",
                tries=3,
                backend="devinfo",
                boot_device="14700000.ufs",
                allow_bootloaders="slider-17.0-15681480",
                bootloader="slider-17.0-15681480",
                current_slot="a",
                allow_unconfirmed_current=True,
                preserve_target_successful=True,
                device_path=devinfo_p,
                require_blkdev=False,
                sys_block=sys_block,
            )
            self.assertTrue(ok_b, msg_b)
            self.assertIn("boot_lun=2", msg_b)
            self.assertEqual(int(lun_p.read_text(encoding="utf-8").strip(), 0), 2)

            # 5. Real write-then-read-back failure where compensating restore SUCCEEDS ->
            #    both boot_lun_enabled AND devinfo are confirmed restored to original slot b (LUN 2).
            before_fail = devinfo_p.read_bytes()
            real_read_lun = bootctrl._read_boot_lun_value
            read_seq_recover = {"calls": 0}

            def flaky_read_then_recover(path: pathlib.Path):
                read_seq_recover["calls"] += 1
                # Call 1: pre-switch read (must succeed -> 2)
                # Call 2: post-write verify read after real write changed file to 1 (inject failure!)
                # Call 3+: post-failure inspect & compensating restore verify (real reads -> 1, then 2)
                if read_seq_recover["calls"] == 2:
                    return None, "simulated transient EIO on read-back"
                return real_read_lun(path)

            with mock.patch.object(bootctrl, "_read_boot_lun_value", side_effect=flaky_read_then_recover):
                ok_fail, msg_fail = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="devinfo",
                    boot_device="14700000.ufs",
                    allow_bootloaders="slider-17.0-15681480",
                    bootloader="slider-17.0-15681480",
                    current_slot="b",
                    device_path=devinfo_p,
                    require_blkdev=False,
                    sys_block=sys_block,
                )
            self.assertFalse(ok_fail)
            self.assertIn("boot_lun restored to 2", msg_fail)
            self.assertIn("devinfo restored", msg_fail)
            self.assertEqual(devinfo_p.read_bytes(), before_fail)
            self.assertEqual(int(lun_p.read_text(encoding="utf-8").strip(), 0), 2)

            # 6. Real write changes LUN 2 -> 1, then read-back AND compensating LUN restore FAIL ->
            #    devinfo MUST NOT be reverted to slot b (no silent divergence from LUN 1).
            read_seq_stuck = {"calls": 0}

            def fail_after_first_read(path: pathlib.Path):
                read_seq_stuck["calls"] += 1
                if read_seq_stuck["calls"] == 1:
                    return real_read_lun(path)
                return None, "simulated persistent EIO on boot_lun_enabled read"

            with mock.patch.object(bootctrl, "_read_boot_lun_value", side_effect=fail_after_first_read):
                ok_stuck, msg_stuck = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="devinfo",
                    boot_device="14700000.ufs",
                    allow_bootloaders="slider-17.0-15681480",
                    bootloader="slider-17.0-15681480",
                    current_slot="b",
                    device_path=devinfo_p,
                    require_blkdev=False,
                    sys_block=sys_block,
                )
            self.assertFalse(ok_stuck)
            self.assertIn("boot_lun restore to 2 failed", msg_stuck)
            self.assertIn("left devinfo on a", msg_stuck)
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=devinfo_p, require_blkdev=False)["active_slot"],
                0,
            )
            # Restore fixture cleanly to slot b / LUN 2 for preflight validation tests.
            devinfo_p.write_bytes(before_fail)
            lun_p.write_text("0x00000002\n", encoding="utf-8")

            # 7. Preflight (dry_run AND live) + inspect() reject invalid, unreadable, mismatched, or missing LUN.
            for bad_val, expect_sub in (
                ("0\n", "expected 1 or 2"),
                ("3\n", "expected 1 or 2"),
                ("not-an-int\n", "failed to read"),
                ("0x00000001\n", "disagrees with devinfo"),
            ):
                lun_p.write_text(bad_val, encoding="utf-8")
                st_bad = bootctrl.inspect(
                    "devinfo",
                    boot_device="14700000.ufs",
                    device_path=devinfo_p,
                    require_blkdev=False,
                    sys_block=sys_block,
                )
                self.assertTrue(st_bad["valid"])
                self.assertIs(st_bad["meta"].get("boot_lun_consistent"), False)
                self.assertIn(expect_sub, st_bad["meta"].get("boot_lun_error", ""))
                for is_dry in (True, False):
                    ok_bad, msg_bad = bootctrl.set_active_slot(
                        "a",
                        tries=3,
                        backend="devinfo",
                        boot_device="14700000.ufs",
                        allow_bootloaders="slider-17.0-15681480",
                        bootloader="slider-17.0-15681480",
                        current_slot="b",
                        dry_run=is_dry,
                        device_path=devinfo_p,
                        require_blkdev=False,
                        sys_block=sys_block,
                    )
                    self.assertFalse(ok_bad, f"expected failure for {bad_val!r} dry_run={is_dry}: {msg_bad}")
                    self.assertIn(expect_sub, msg_bad)
                    self.assertEqual(devinfo_p.read_bytes(), before_fail)

            lun_p.write_text("0x00000002\n", encoding="utf-8")
            # Missing boot_lun_enabled when required (explicit boot_lun_path) fails closed in inspect & set_active_slot.
            missing_lun = base / "nonexistent" / "boot_lun_enabled"
            st_miss = bootctrl.inspect(
                "devinfo",
                boot_device="14700000.ufs",
                device_path=devinfo_p,
                boot_lun_path=missing_lun,
                require_blkdev=False,
                sys_block=sys_block,
            )
            self.assertIs(st_miss["meta"].get("boot_lun_consistent"), False)
            self.assertTrue(st_miss["meta"].get("boot_lun_error"))
            ok_miss, msg_miss = bootctrl.set_active_slot(
                "a",
                tries=3,
                backend="devinfo",
                boot_device="14700000.ufs",
                allow_bootloaders="slider-17.0-15681480",
                bootloader="slider-17.0-15681480",
                current_slot="b",
                device_path=devinfo_p,
                boot_lun_path=missing_lun,
                require_blkdev=False,
                sys_block=sys_block,
            )
            self.assertFalse(ok_miss)
            self.assertIn("boot_lun_enabled", msg_miss)
            self.assertEqual(devinfo_p.read_bytes(), before_fail)

            # 8. Post-write devinfo failure (os.fsync OSError or read-back mismatch after write hits disk):
            #    must confirm original LUN and restore orig_raw while holding the lock!
            real_fsync = os.fsync
            fsync_calls = {"n": 0}

            def fail_first_fsync(fd_arg: int) -> None:
                fsync_calls["n"] += 1
                if fsync_calls["n"] == 1:
                    raise OSError(errno.EIO, "simulated fsync EIO after devinfo write")
                real_fsync(fd_arg)

            with mock.patch.object(os, "fsync", side_effect=fail_first_fsync):
                ok_fs, msg_fs = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="devinfo",
                    boot_device="14700000.ufs",
                    allow_bootloaders="slider-17.0-15681480",
                    bootloader="slider-17.0-15681480",
                    current_slot="b",
                    device_path=devinfo_p,
                    require_blkdev=False,
                    sys_block=sys_block,
                )
            self.assertFalse(ok_fs)
            self.assertIn("boot_lun confirmed unchanged at 2", msg_fs)
            self.assertIn("devinfo restored", msg_fs)
            self.assertEqual(devinfo_p.read_bytes(), before_fail)
            self.assertEqual(int(lun_p.read_text(encoding="utf-8").strip(), 0), 2)

            # Same for read-back mismatch after devinfo write hits disk: restores orig_raw cleanly!
            real_read_at = bootctrl._read_exact_at
            rb_calls = {"n": 0}

            def corrupt_first_verify_read(fd_arg: int, offset: int, size: int) -> bytes:
                rb_calls["n"] += 1
                # Call 1: initial devinfo read; Call 2: post-write verify read (inject mismatch); Call 3: restore verify
                if rb_calls["n"] == 2:
                    return b"\x00" * size
                return real_read_at(fd_arg, offset, size)

            with mock.patch.object(bootctrl, "_read_exact_at", side_effect=corrupt_first_verify_read):
                ok_rbm, msg_rbm = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="devinfo",
                    boot_device="14700000.ufs",
                    allow_bootloaders="slider-17.0-15681480",
                    bootloader="slider-17.0-15681480",
                    current_slot="b",
                    device_path=devinfo_p,
                    require_blkdev=False,
                    sys_block=sys_block,
                )
            self.assertFalse(ok_rbm)
            self.assertIn("read-back verification mismatch", msg_rbm)
            self.assertIn("devinfo restored", msg_rbm)
            self.assertEqual(devinfo_p.read_bytes(), before_fail)

            # 9. LUN discovery OSError (e.g. Path.is_file() raising PermissionError on Python 3.13)
            #    must NOT escape inspect(): returns valid devinfo with boot_lun_consistent=False.
            orig_is_file = pathlib.Path.is_file

            def fail_lun_discovery(self_path: pathlib.Path) -> bool:
                if self_path.name == "boot_lun_enabled":
                    raise PermissionError("simulated sysfs stat EACCES during LUN discovery")
                return orig_is_file(self_path)

            with mock.patch.object(pathlib.Path, "is_file", fail_lun_discovery):
                st_disc = bootctrl.inspect(
                    "devinfo",
                    boot_device="14700000.ufs",
                    device_path=devinfo_p,
                    require_blkdev=False,
                    sys_block=sys_block,
                )
                ok_disc, msg_disc = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="devinfo",
                    boot_device="14700000.ufs",
                    allow_bootloaders="slider-17.0-15681480",
                    bootloader="slider-17.0-15681480",
                    current_slot="b",
                    dry_run=True,
                    device_path=devinfo_p,
                    require_blkdev=False,
                    sys_block=sys_block,
                )
            self.assertTrue(st_disc["valid"])
            self.assertEqual(st_disc["active_slot"], 1)
            self.assertIs(st_disc["meta"].get("boot_lun_consistent"), False)
            self.assertIn("discovery failed", st_disc["meta"].get("boot_lun_error", ""))
            self.assertFalse(ok_disc)
            self.assertIn("discovery failed", msg_disc)

    def test_os_upgrade_ufs_boot_lun_preflight_same_slot_independence_and_ambiguous_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"LUN_SAME_KVER")
            boot_new = make_boot_bundle_tar(base / "new", kver="6.1.100-headless-v2", kernel_tag=b"LUN_NEW_KVER")

            # 1. With inconsistent UFS boot_lun_enabled (LUN 2 while devinfo active is slot a / LUN 1):
            #    - inactive-ab (dry-run and live) fails closed
            #    - auto falls back to same-slot
            #    - explicit same-slot succeeds independently of UFS LUN state
            h_preflight = FakeDeviceHarness(base / "preflight", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            lun_pre = h_preflight.sysfs / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_pre.parent.mkdir(parents=True)
            lun_pre.write_text("0x00000002\n", encoding="utf-8")

            err_inact = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_inact):
                rc_inact = hupd.main(
                    ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "inactive-ab", "--dry-run"],
                    ctx=h_preflight.ctx,
                )
            self.assertEqual(rc_inact, 1)
            self.assertIn("boot LUN", err_inact.getvalue())

            # status reports the mismatch and auto falls back to same-slot.
            st_out = io.StringIO()
            with contextlib.redirect_stdout(st_out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["status", "--json"], ctx=h_preflight.ctx), 0)
            st_rep = json.loads(st_out.getvalue())
            self.assertIs(st_rep["bootctrl"]["meta"].get("boot_lun_consistent"), False)
            self.assertEqual(st_rep["auto_slot_policy_preview"]["selected_policy"], "same-slot")

            # same-slot apply succeeds even when boot_lun_enabled is unreadable/corrupt!
            lun_pre.write_text("corrupt\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_same = hupd.main(
                    ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "same-slot"],
                    ctx=h_preflight.ctx,
                )
            self.assertEqual(rc_same, 0)

            # 2. Live inactive-ab apply: LUN write changes 1 -> 2, then read-back & restore fail ->
            #    os-upgrade MUST preserve staged new modules & pending-update.json and block auto-cleanup!
            h_apply = FakeDeviceHarness(base / "apply-ambig", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            lun_apply = h_apply.sysfs / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_apply.parent.mkdir(parents=True)
            lun_apply.write_text("0x00000001\n", encoding="utf-8")

            real_read_lun = bootctrl._read_boot_lun_value
            fail_reads = {"armed": False}

            def _read_lun_after_write_fail(path: pathlib.Path):
                if fail_reads["armed"]:
                    return None, "simulated persistent UFS LUN read error"
                val, err = real_read_lun(path)
                # Once the live write changes LUN from 1 -> 2, arm persistent read failure
                # so read-back verification, restore verification, and post-failure inspect all fail!
                if val == 2:
                    fail_reads["armed"] = True
                    return None, "simulated persistent UFS LUN read error"
                return val, err

            with mock.patch.object(bootctrl, "_read_boot_lun_value", side_effect=_read_lun_after_write_fail):
                err_apply = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_apply):
                    rc_apply = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_apply.ctx,
                    )
            self.assertEqual(rc_apply, 1)
            self.assertIn("indeterminate", err_apply.getvalue())
            # Staged modules for slot B MUST be preserved (NOT reverted to orig.ko), and pending-update.json preserved!
            self.assertTrue((h_apply.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
            self.assertFalse((h_apply.modules / "6.1.99-headless-v1" / "orig.ko").exists())
            self.assertTrue((h_apply.state / "pending-update.json").is_file())

            # Same-boot retry is first blocked by pre-write pending-slot-switch.json.
            self.assertTrue((h_apply.state / "pending-slot-switch.json").is_file())
            h_apply.bootctrl_file.write_bytes(make_devinfo_bytes(slot0=(0, 0x05), slot1=(0, 0x04)))
            lun_apply.write_text("0x00000002\n", encoding="utf-8")
            err_pss = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_pss):
                self.assertEqual(hupd.main(["rollback"], ctx=h_apply.ctx), 1)
            self.assertIn("did not confirm on-disk durability", err_pss.getvalue())

            # Even after a reboot clears pending-slot-switch.json, devinfo (slot a) vs LUN (2=slot b)
            # disagreement MUST still block automatic cleanup of pending-update.json!
            (h_apply.state / "pending-slot-switch.json").unlink()
            err_reconcile = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_reconcile):
                rc_rec = hupd.main(["rollback"], ctx=h_apply.ctx)
            self.assertEqual(rc_rec, 1)
            self.assertIn("preserving staged modules and pending-update.json", err_reconcile.getvalue())
            self.assertTrue((h_apply.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
            self.assertTrue((h_apply.state / "pending-update.json").is_file())

            # 3. Live inactive-ab rollback: LUN write changes 2 -> 1, then read-back & restore fail ->
            #    os-upgrade rollback MUST preserve module snapshot & pending-rollback.json and block auto-cleanup!
            h_rb = FakeDeviceHarness(base / "rb-ambig", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            lun_rb = h_rb.sysfs / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_rb.parent.mkdir(parents=True)
            lun_rb.write_text("0x00000001\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_rb.ctx,
                    ),
                    0,
                )
            self.assertEqual(int(lun_rb.read_text(encoding="utf-8").strip(), 0), 2)

            rb_fail_armed = {"armed": False}

            def _read_lun_rb_fail(path: pathlib.Path):
                if rb_fail_armed["armed"]:
                    return None, "simulated persistent rollback LUN read error"
                val, err = real_read_lun(path)
                if val == 1:
                    rb_fail_armed["armed"] = True
                    return None, "simulated persistent rollback LUN read error"
                return val, err

            with mock.patch.object(bootctrl, "_read_boot_lun_value", side_effect=_read_lun_rb_fail):
                err_rb = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_rb):
                    rc_rb = hupd.main(["rollback"], ctx=h_rb.ctx)
            self.assertEqual(rc_rb, 1)
            self.assertIn("indeterminate", err_rb.getvalue())
            self.assertTrue((h_rb.state / "pending-rollback.json").is_file())
            snaps = [p for p in h_rb.modules.iterdir() if p.name.startswith(".headless-rollback-")]
            self.assertEqual(len(snaps), 1)
            self.assertTrue((h_rb.state / "pending-slot-switch.json").is_file())
            # After clearing pending-slot-switch.json (simulating post-reboot), devinfo (slot a) vs LUN (slot b)
            # disagreement MUST still keep snapshot & fail closed!
            (h_rb.state / "pending-slot-switch.json").unlink()
            lun_rb.write_text("0x00000002\n", encoding="utf-8")
            err_rb2 = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_rb2):
                rc_rb2 = hupd.main(["rollback"], ctx=h_rb.ctx)
            self.assertEqual(rc_rb2, 1)
            self.assertIn("preserving snapshot", err_rb2.getvalue())
            self.assertTrue((h_rb.state / "pending-rollback.json").is_file())
            self.assertTrue(snaps[0].is_dir())

            # 4. LUN discovery OSError during inspect() must preserve auto -> same-slot fallback
            #    and let same-slot OTA succeed cleanly.
            h_disc = FakeDeviceHarness(base / "disc-err", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            orig_is_file = pathlib.Path.is_file

            def _fail_lun_stat(self_path: pathlib.Path) -> bool:
                if self_path.name == "boot_lun_enabled":
                    raise PermissionError("simulated EACCES on pixel/boot_lun_enabled stat")
                return orig_is_file(self_path)

            with mock.patch.object(pathlib.Path, "is_file", _fail_lun_stat):
                st_disc_out = io.StringIO()
                with contextlib.redirect_stdout(st_disc_out), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(hupd.main(["status", "--json"], ctx=h_disc.ctx), 0)
                st_disc_rep = json.loads(st_disc_out.getvalue())
                self.assertTrue(st_disc_rep["bootctrl"]["valid"])
                self.assertIs(st_disc_rep["bootctrl"]["meta"].get("boot_lun_consistent"), False)
                self.assertEqual(st_disc_rep["auto_slot_policy_preview"]["selected_policy"], "same-slot")
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        hupd.main(
                            ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "auto"],
                            ctx=h_disc.ctx,
                        ),
                        0,
                    )

            # 5. Live inactive-ab apply where devinfo write hits disk, fsync raises EIO, AND
            #    compensating devinfo restore also fails -> devinfo (slot b) disagrees with LUN (1=slot a),
            #    so os-upgrade preserves staged modules & pending-update.json!
            h_dfail = FakeDeviceHarness(base / "devinfo-fsync-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            lun_df = h_dfail.sysfs / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_df.parent.mkdir(parents=True)
            lun_df.write_text("0x00000001\n", encoding="utf-8")

            real_fsync = os.fsync
            real_write_at = bootctrl._write_all_at
            devinfo_ino = h_dfail.bootctrl_file.stat().st_ino
            df_state = {"writes": 0}

            def _is_devinfo_fd(fd_arg: int) -> bool:
                try:
                    return os.fstat(fd_arg).st_ino == devinfo_ino
                except OSError:
                    return False

            def _fail_devinfo_restore_write(fd_arg: int, offset: int, data: bytes) -> int:
                if _is_devinfo_fd(fd_arg):
                    df_state["writes"] += 1
                    if df_state["writes"] == 2:
                        raise OSError(errno.EIO, "simulated EIO on devinfo compensating restore")
                return real_write_at(fd_arg, offset, data)

            def _fail_devinfo_fsync(fd_arg: int) -> None:
                if _is_devinfo_fd(fd_arg) and df_state["writes"] == 1:
                    raise OSError(errno.EIO, "simulated EIO on devinfo fsync")
                real_fsync(fd_arg)

            with (
                mock.patch.object(bootctrl, "_write_all_at", side_effect=_fail_devinfo_restore_write),
                mock.patch.object(os, "fsync", side_effect=_fail_devinfo_fsync),
            ):
                err_df = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_df):
                    rc_df = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_dfail.ctx,
                    )
            self.assertEqual(rc_df, 1)
            self.assertIn("indeterminate", err_df.getvalue())
            self.assertTrue((h_dfail.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
            self.assertTrue((h_dfail.state / "pending-update.json").is_file())

            # 6. Cached-read durability trap: compensating restore write succeeds (so cached devinfo
            #    agrees with UFS LUN), but its compensating os.fsync() fails with EIO!
            #    BOTH apply and rollback recovery MUST persist durability_unconfirmed into the journal
            #    so retries in the same boot NEVER clear the journal or discard staged modules/snapshots
            #    even when cached reads agree, until a fresh boot confirms on-disk state.
            boot_id_1 = "11111111-1111-4111-8111-111111111111"
            boot_id_2 = "22222222-2222-4222-8222-222222222222"
            h_cfs = FakeDeviceHarness(base / "comp-fsync-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            boot_id_cfs = h_cfs.proc / "sys" / "kernel" / "random" / "boot_id"
            boot_id_cfs.parent.mkdir(parents=True, exist_ok=True)
            boot_id_cfs.write_text(f"{boot_id_1}\n", encoding="utf-8")
            lun_cfs = h_cfs.sysfs / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_cfs.parent.mkdir(parents=True)
            lun_cfs.write_text("0x00000001\n", encoding="utf-8")
            cfs_ino = h_cfs.bootctrl_file.stat().st_ino

            def _fail_all_devinfo_fsync_apply(fd_arg: int) -> None:
                try:
                    if os.fstat(fd_arg).st_ino == cfs_ino:
                        raise OSError(errno.EIO, "simulated EIO on both devinfo fsync and restore fsync")
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        raise
                real_fsync(fd_arg)

            with mock.patch.object(os, "fsync", side_effect=_fail_all_devinfo_fsync_apply):
                err_cfs = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_cfs):
                    rc_cfs = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_cfs.ctx,
                    )
            self.assertEqual(rc_cfs, 1)
            # Cached inspect() sees orig_raw == slot a matching LUN 1, yet os-upgrade MUST persist
            # durability_unconfirmed and keep journal & staged modules across retries in the same boot!
            st_cfs = bootctrl.inspect(
                "devinfo",
                boot_device="14700000.ufs",
                device_path=h_cfs.bootctrl_file,
                require_blkdev=False,
                sys_block=h_cfs.sysfs / "class" / "block",
            )
            self.assertEqual(st_cfs["active_slot"], 0)
            self.assertIs(st_cfs["meta"].get("boot_lun_consistent"), True)
            self.assertIn("indeterminate", err_cfs.getvalue())
            self.assertTrue((h_cfs.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
            self.assertTrue((h_cfs.state / "pending-update.json").is_file())
            pss_cfs = json.loads((h_cfs.state / "pending-slot-switch.json").read_text(encoding="utf-8"))
            self.assertEqual(pss_cfs.get("operation"), "apply")
            self.assertEqual(pss_cfs.get("boot_id"), boot_id_1)

            # Retry BOTH apply and rollback in the SAME boot (no fsync mock, cached values agree!) ->
            # MUST still refuse cleanup because pre-write pending-slot-switch.json remains on disk!
            for retry_argv in (
                ["apply", "--boot-bundle", str(boot_same), "--kernel-only", "--slot-policy", "inactive-ab", "--allow-same-kver"],
                ["rollback"],
            ):
                err_retry = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_retry):
                    rc_retry = hupd.main(retry_argv, ctx=h_cfs.ctx)
                self.assertEqual(rc_retry, 1)
                self.assertIn("did not confirm on-disk durability", err_retry.getvalue())
                self.assertTrue((h_cfs.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
                self.assertTrue((h_cfs.state / "pending-update.json").is_file())
                self.assertTrue((h_cfs.state / "pending-slot-switch.json").is_file())

            # After a cold reboot (boot_id changes), on-disk state is durable and reconciliation proceeds!
            boot_id_cfs.write_text(f"{boot_id_2}\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_post_reboot = hupd.main(
                    [
                        "apply",
                        "--boot-bundle",
                        str(boot_same),
                        "--kernel-only",
                        "--slot-policy",
                        "inactive-ab",
                        "--allow-same-kver",
                        "--dry-run",
                    ],
                    ctx=h_cfs.ctx,
                )
            self.assertEqual(rc_post_reboot, 0)

            # Same cached-read compensating-fsync failure + retry during A/B rollback (WITH module backup):
            h_rb_cfs = FakeDeviceHarness(base / "rb-comp-fsync-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            boot_id_rb = h_rb_cfs.proc / "sys" / "kernel" / "random" / "boot_id"
            boot_id_rb.parent.mkdir(parents=True, exist_ok=True)
            boot_id_rb.write_text(f"{boot_id_1}\n", encoding="utf-8")
            lun_rb_cfs = h_rb_cfs.sysfs / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_rb_cfs.parent.mkdir(parents=True)
            lun_rb_cfs.write_text("0x00000001\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_rb_cfs.ctx,
                    ),
                    0,
                )
            self.assertFalse((h_rb_cfs.state / "pending-slot-switch.json").exists())
            rb_cfs_ino = h_rb_cfs.bootctrl_file.stat().st_ino

            def _fail_all_devinfo_fsync_rb(fd_arg: int) -> None:
                try:
                    if os.fstat(fd_arg).st_ino == rb_cfs_ino:
                        raise OSError(errno.EIO, "simulated EIO on rollback devinfo fsync and restore fsync")
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        raise
                real_fsync(fd_arg)

            with mock.patch.object(os, "fsync", side_effect=_fail_all_devinfo_fsync_rb):
                err_rb_cfs = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_rb_cfs):
                    rc_rb_cfs = hupd.main(["rollback"], ctx=h_rb_cfs.ctx)
            self.assertEqual(rc_rb_cfs, 1)
            self.assertIn("indeterminate", err_rb_cfs.getvalue())
            self.assertTrue((h_rb_cfs.state / "pending-rollback.json").is_file())
            pss_rb = json.loads((h_rb_cfs.state / "pending-slot-switch.json").read_text(encoding="utf-8"))
            self.assertEqual(pss_rb.get("operation"), "rollback")
            rb_cfs_snaps = [p for p in h_rb_cfs.modules.iterdir() if p.name.startswith(".headless-rollback-")]
            self.assertEqual(len(rb_cfs_snaps), 1)

            # Retry BOTH rollback and apply in the SAME boot (no fsync mock, cached values agree!) ->
            # MUST still refuse cleanup and preserve snapshot + pending-rollback.json!
            for rb_retry_argv in (
                ["rollback"],
                ["apply", "--boot-bundle", str(boot_same), "--kernel-only", "--slot-policy", "same-slot"],
            ):
                err_rb_retry = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_rb_retry):
                    rc_rb_retry = hupd.main(rb_retry_argv, ctx=h_rb_cfs.ctx)
                self.assertEqual(rc_rb_retry, 1)
                self.assertIn("did not confirm on-disk durability", err_rb_retry.getvalue())
                self.assertTrue((h_rb_cfs.state / "pending-rollback.json").is_file())
                self.assertTrue((h_rb_cfs.state / "pending-slot-switch.json").is_file())
                self.assertTrue(rb_cfs_snaps[0].is_dir())

            # After a cold reboot (boot_id changes), rollback reconciliation completes cleanly!
            boot_id_rb.write_text(f"{boot_id_2}\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb_post_reboot = hupd.main(["rollback"], ctx=h_rb_cfs.ctx)
            self.assertEqual(rc_rb_post_reboot, 0)
            self.assertFalse((h_rb_cfs.state / "pending-rollback.json").exists())
            self.assertFalse((h_rb_cfs.state / "pending-slot-switch.json").exists())

            # 7. Rollback WITHOUT module backup (distinct kver, no pending-rollback.json, no pending-update.json):
            #    pre-write pending-slot-switch.json MUST STILL guard same-boot retries when compensating fsync fails!
            h_rb_nomod = FakeDeviceHarness(base / "rb-nomod-fsync-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            boot_id_nm = h_rb_nomod.proc / "sys" / "kernel" / "random" / "boot_id"
            boot_id_nm.parent.mkdir(parents=True, exist_ok=True)
            boot_id_nm.write_text(f"{boot_id_1}\n", encoding="utf-8")
            lun_nm = h_rb_nomod.sysfs / "devices" / "platform" / "14700000.ufs" / "pixel" / "boot_lun_enabled"
            lun_nm.parent.mkdir(parents=True)
            lun_nm.write_text("0x00000001\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "inactive-ab"],
                        ctx=h_rb_nomod.ctx,
                    ),
                    0,
                )
            self.assertFalse((h_rb_nomod.state / "pending-update.json").exists())
            self.assertFalse((h_rb_nomod.state / "pending-rollback.json").exists())
            self.assertFalse((h_rb_nomod.state / "pending-slot-switch.json").exists())
            nm_ino = h_rb_nomod.bootctrl_file.stat().st_ino

            def _fail_all_devinfo_fsync_nm(fd_arg: int) -> None:
                try:
                    if os.fstat(fd_arg).st_ino == nm_ino:
                        raise OSError(errno.EIO, "simulated EIO on distinct-kver rollback fsync")
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        raise
                real_fsync(fd_arg)

            with mock.patch.object(os, "fsync", side_effect=_fail_all_devinfo_fsync_nm):
                err_nm = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_nm):
                    rc_nm = hupd.main(["rollback"], ctx=h_rb_nomod.ctx)
            self.assertEqual(rc_nm, 1)
            self.assertFalse((h_rb_nomod.state / "pending-rollback.json").exists())
            self.assertFalse((h_rb_nomod.state / "pending-update.json").exists())
            self.assertTrue((h_rb_nomod.state / "pending-slot-switch.json").is_file())

            # Same-boot retry of BOTH rollback and apply MUST fail closed (even with cached values matching)!
            for nm_retry_argv in (
                ["rollback"],
                ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "same-slot"],
            ):
                err_nm_r = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_nm_r):
                    rc_nm_r = hupd.main(nm_retry_argv, ctx=h_rb_nomod.ctx)
                self.assertEqual(rc_nm_r, 1)
                self.assertIn("did not confirm on-disk durability", err_nm_r.getvalue())
                self.assertTrue((h_rb_nomod.state / "pending-slot-switch.json").is_file())

            # After cold reboot (boot_id changes), rollback completes cleanly and clears pending-slot-switch.json!
            boot_id_nm.write_text(f"{boot_id_2}\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_nm_post = hupd.main(["rollback"], ctx=h_rb_nomod.ctx)
            self.assertEqual(rc_nm_post, 0)
            self.assertFalse((h_rb_nomod.state / "pending-slot-switch.json").exists())

            # 8. BCB and GPT-AB pre-commit / post-write failures MUST retain pending-slot-switch.json
            #    via explicit write_outcome (never relying on WARNING: markers)!
            h_bcb = FakeDeviceHarness(
                base / "bcb-unconfirmed",
                backend="bcb",
                bootloader="bcb-bl-1.0",
                allow_bootloaders="bcb-bl-1.0",
                inactive_kind="headless-phone",
                vbmeta_inactive_flags=0x2,
            )
            boot_id_bcb = h_bcb.proc / "sys" / "kernel" / "random" / "boot_id"
            boot_id_bcb.parent.mkdir(parents=True, exist_ok=True)
            boot_id_bcb.write_text(f"{boot_id_1}\n", encoding="utf-8")
            bcb_ino = h_bcb.bootctrl_file.stat().st_ino
            real_read_exact = bootctrl._read_exact_at
            bcb_reads = {"n": 0}

            def _bcb_bad_readback(fd_arg: int, offset: int, size: int) -> bytes:
                try:
                    if os.fstat(fd_arg).st_ino == bcb_ino and offset == bootctrl.BCB_OFFSET and size == bootctrl.BCB_SIZE:
                        bcb_reads["n"] += 1
                        # Calls 1-2: upfront inspect + preflight inspect; Call 3: pre-write read; Call 4: post-write verify!
                        if bcb_reads["n"] == 4:
                            return b"\x00" * size
                except OSError:
                    pass
                return real_read_exact(fd_arg, offset, size)

            with mock.patch.object(bootctrl, "_read_exact_at", side_effect=_bcb_bad_readback):
                err_bcb = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_bcb):
                    rc_bcb = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_bcb.ctx,
                    )
            self.assertEqual(rc_bcb, 1)
            self.assertTrue((h_bcb.state / "pending-slot-switch.json").is_file())
            self.assertTrue((h_bcb.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
            err_bcb_r = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_bcb_r):
                self.assertEqual(hupd.main(["rollback"], ctx=h_bcb.ctx), 1)
            self.assertIn("did not confirm on-disk durability", err_bcb_r.getvalue())
            self.assertTrue((h_bcb.state / "pending-slot-switch.json").is_file())

            # GPT-AB failure BEFORE backup GPT is durably committed (backup GPT header write fails) ->
            # MUST retain pending-slot-switch.json and block same-boot retry!
            h_gpt = FakeDeviceHarness(
                base / "gpt-unconfirmed",
                backend="gpt-ab",
                bootloader="qcom-bl-1.0",
                allow_bootloaders="qcom-bl-1.0",
                inactive_kind="headless-phone",
                vbmeta_inactive_flags=0x2,
            )
            boot_id_gpt = h_gpt.proc / "sys" / "kernel" / "random" / "boot_id"
            boot_id_gpt.parent.mkdir(parents=True, exist_ok=True)
            boot_id_gpt.write_text(f"{boot_id_1}\n", encoding="utf-8")
            real_gpt_w = bootctrl._write_and_verify_gpt_region

            def _fail_bak_hdr(fd_arg, offset, payload, what, label, **kwargs):
                if what == "backup GPT header":
                    return False, "simulated backup GPT header write failure"
                return real_gpt_w(fd_arg, offset, payload, what, label, **kwargs)

            with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=_fail_bak_hdr):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_gpt = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_gpt.ctx,
                    )
            self.assertEqual(rc_gpt, 1)
            self.assertTrue((h_gpt.state / "pending-slot-switch.json").is_file())
            err_gpt_r = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_gpt_r):
                self.assertEqual(hupd.main(["rollback"], ctx=h_gpt.ctx), 1)
            self.assertIn("did not confirm on-disk durability", err_gpt_r.getvalue())
            self.assertTrue((h_gpt.state / "pending-slot-switch.json").is_file())

            # GPT-AB OSError during primary GPT fsync() AFTER backup GPT was durably synced & verified ->
            # MUST still record gpt_backup_committed, clear pending-slot-switch.json, and allow same-boot rollback!
            h_gpt_pri = FakeDeviceHarness(
                base / "gpt-pri-fsync-eio",
                backend="gpt-ab",
                bootloader="qcom-bl-1.0",
                allow_bootloaders="qcom-bl-1.0",
                inactive_kind="headless-phone",
                vbmeta_inactive_flags=0x2,
            )
            boot_id_gpri = h_gpt_pri.proc / "sys" / "kernel" / "random" / "boot_id"
            boot_id_gpri.parent.mkdir(parents=True, exist_ok=True)
            boot_id_gpri.write_text(f"{boot_id_1}\n", encoding="utf-8")
            gpri_ino = h_gpt_pri.bootctrl_file.stat().st_ino
            gpri_fsyncs = {"n": 0}

            def _fail_third_gpt_fsync(fd_arg: int) -> None:
                try:
                    if os.fstat(fd_arg).st_ino == gpri_ino:
                        gpri_fsyncs["n"] += 1
                        # fsync 1: backup GPT entry array; fsync 2: backup GPT header; fsync 3: primary GPT entry array!
                        if gpri_fsyncs["n"] == 3:
                            raise OSError(errno.EIO, "simulated EIO on primary GPT fsync")
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        raise
                real_fsync(fd_arg)

            with mock.patch.object(os, "fsync", side_effect=_fail_third_gpt_fsync):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_gpri = hupd.main(
                        ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "inactive-ab"],
                        ctx=h_gpt_pri.ctx,
                    )
            self.assertEqual(rc_gpri, 1)
            self.assertEqual(gpri_fsyncs["n"], 3)
            self.assertFalse((h_gpt_pri.state / "pending-slot-switch.json").exists())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_gpri_rb = hupd.main(["rollback"], ctx=h_gpt_pri.ctx)
            self.assertEqual(rc_gpri_rb, 0)
            st_gpri = bootctrl.inspect("gpt-ab", device_path=h_gpt_pri.bootctrl_file, require_blkdev=False)
            self.assertTrue(st_gpri["valid"])
            self.assertEqual(st_gpri["active_slot"], 0)

            # 9. Malformed pending-slot-switch.json MUST fail closed and NEVER be deleted to authorize recovery!
            h_bad = FakeDeviceHarness(base / "malformed-pss", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            boot_id_bad = h_bad.proc / "sys" / "kernel" / "random" / "boot_id"
            boot_id_bad.parent.mkdir(parents=True, exist_ok=True)
            boot_id_bad.write_text(f"{boot_id_2}\n", encoding="utf-8")
            pss_bad_path = h_bad.state / "pending-slot-switch.json"
            for bad_payload in (
                '{"boot_id": "invalid"}\n',
                json.dumps(
                    {
                        "schema_version": 1.0,
                        "operation": "apply",
                        "from_slot": "a",
                        "to_slot": "b",
                        "created_at": "2026-12-10T00:00:00Z",
                        "boot_id": boot_id_1,
                    }
                ),
                json.dumps(
                    {
                        "schema_version": 1,
                        "operation": "apply",
                        "from_slot": "a",
                        "to_slot": "b",
                        "created_at": "2026-12-10T00:00:00Z",
                        "boot_id": "11111111-1111-4111-8111-11111111111A",
                    }
                ),
                json.dumps(
                    {
                        "schema_version": 1,
                        "operation": "apply",
                        "from_slot": "a",
                        "to_slot": "b",
                        "created_at": "2026-12-10T00:00:00Z",
                        "boot_id": f" {boot_id_1} ",
                    }
                ),
                json.dumps(
                    {
                        "schema_version": 1,
                        "operation": "apply",
                        "from_slot": "a",
                        "to_slot": "b",
                        "created_at": "2026-12-10T00:00:00Z",
                        "boot_id": "not-a-uuid",
                    }
                ),
                json.dumps(
                    {
                        "schema_version": 1,
                        "operation": "apply",
                        "from_slot": "a",
                        "to_slot": "a",
                        "created_at": "2026-12-10T00:00:00Z",
                        "boot_id": boot_id_1,
                    }
                ),
                json.dumps(
                    {
                        "schema_version": 1,
                        "operation": "bogus",
                        "from_slot": "a",
                        "to_slot": "b",
                        "created_at": "2026-12-10T00:00:00Z",
                        "boot_id": boot_id_1,
                    }
                ),
                "{corrupt-json",
            ):
                pss_bad_path.write_text(bad_payload, encoding="utf-8")
                err_bad = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_bad):
                    rc_bad = hupd.main(["rollback"], ctx=h_bad.ctx)
                self.assertEqual(rc_bad, 1, bad_payload)
                self.assertTrue(pss_bad_path.is_file(), f"malformed journal was deleted for {bad_payload!r}")

            # Raw invalid UTF-8 bytes (0xff), oversized-digit JSON, and non-finite JSON (1e9999 / NaN)
            # must NOT crash or emit invalid JSON tokens; journal must be preserved and reported corrupt!
            for raw_bad in (
                b"\xff",
                f'{{"schema_version": {"1" * 5000}}}\n'.encode("ascii"),
                (
                    f'{{"schema_version": 1, "operation": "apply", "from_slot": "a", "to_slot": "b", '
                    f'"created_at": "2026-12-10T00:00:00Z", "boot_id": "{boot_id_1}", "extra": 1e9999}}\n'
                ).encode("ascii"),
                (
                    f'{{"schema_version": 1, "operation": "apply", "from_slot": "a", "to_slot": "b", '
                    f'"created_at": "2026-12-10T00:00:00Z", "boot_id": "{boot_id_2}", "boot_id": "{boot_id_1}"}}\n'
                ).encode("ascii"),
            ):
                pss_bad_path.write_bytes(raw_bad)
                st_utf8_out = io.StringIO()
                with contextlib.redirect_stdout(st_utf8_out), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(hupd.main(["status", "--json"], ctx=h_bad.ctx), 0)
                st_utf8_raw = st_utf8_out.getvalue()
                # Strict JSON check: must not contain Infinity / NaN tokens!
                st_utf8_rep = json.loads(
                    st_utf8_raw,
                    parse_constant=lambda c: (_ for _ in ()).throw(AssertionError(f"invalid JSON token {c}")),
                )
                self.assertTrue(st_utf8_rep["pending_slot_switch"].get("corrupt"))
                for cmd_argv in (
                    ["rollback"],
                    ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "same-slot"],
                ):
                    err_utf8 = io.StringIO()
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_utf8):
                        rc_utf8 = hupd.main(cmd_argv, ctx=h_bad.ctx)
                    self.assertEqual(rc_utf8, 1)
                    self.assertIn("corrupt or unreadable pending-slot-switch.json", err_utf8.getvalue())
                    self.assertTrue(pss_bad_path.is_file())

    def test_interrupted_gpt_slot_switch_recovery_and_fail_closed(self) -> None:
        for ssz in (4096, 512):
            with tempfile.TemporaryDirectory() as td:
                base = pathlib.Path(td)

                # 1. Inject failure right after backup GPT header commits (write #2 ok, write #3 fails)
                gpt_p = base / f"gpt-int-{ssz}.img"
                gpt_p.write_bytes(make_gpt_disk(sector_size=ssz))

                real_write = bootctrl._write_and_verify_gpt_region
                write_calls: list[str] = []

                def fail_before_primary(fd, offset, payload, what, label, **kwargs):
                    write_calls.append(what)
                    if what == "primary GPT entry array":
                        return False, "simulated power loss after backup GPT commit"
                    return real_write(fd, offset, payload, what, label, **kwargs)

                with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_before_primary):
                    ok, msg = bootctrl.set_active_slot(
                        "b",
                        tries=3,
                        backend="gpt-ab",
                        allow_bootloaders="qcom-bl-1.0",
                        bootloader="qcom-bl-1.0",
                        current_slot="a",
                        device_path=gpt_p,
                        require_blkdev=False,
                    )
                self.assertFalse(ok)
                self.assertIn("simulated power loss", msg)
                self.assertEqual(write_calls, ["backup GPT entry array", "backup GPT header", "primary GPT entry array"])
                interrupted_bytes = gpt_p.read_bytes()

                # inspect reports interrupted transition cleanly with committed backup active_slot=1
                insp = bootctrl.inspect("gpt-ab", device_path=gpt_p, require_blkdev=False)
                self.assertFalse(insp["valid"])
                self.assertEqual(insp["active_slot"], 1)
                self.assertTrue(insp["meta"].get("needs_recovery"))
                self.assertEqual(insp["meta"].get("interrupted_transition"), "set_active_slot")

                # 1a. Retrying set_active_slot("b") recovers cleanly and syncs primary from backup!
                ok_retry, msg_retry = bootctrl.set_active_slot(
                    "b",
                    tries=3,
                    backend="gpt-ab",
                    allow_bootloaders="qcom-bl-1.0",
                    bootloader="qcom-bl-1.0",
                    current_slot="a",
                    device_path=gpt_p,
                    require_blkdev=False,
                )
                self.assertTrue(ok_retry, msg_retry)
                self.assertIn("recovered", msg_retry)
                st_rec = bootctrl.inspect("gpt-ab", device_path=gpt_p, require_blkdev=False)
                self.assertTrue(st_rec["valid"])
                self.assertEqual(st_rec["active_slot"], 1)
                self.assertEqual(st_rec["slots"]["b"]["tries_remaining"], 3)
                self.assertTrue(st_rec["slots"]["a"]["successful"])

                # 1b. Calling mark_gpt_ab_fd(slot=1) after reboot recovers interrupted switch + marks slot 1 successful!
                gpt_p.write_bytes(interrupted_bytes)
                with gpt_p.open("r+b") as fp, contextlib.redirect_stdout(io.StringIO()):
                    rc_mk = bootctrl.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=ssz, label="test")
                self.assertEqual(rc_mk, 0)
                st_mk = bootctrl.inspect("gpt-ab", device_path=gpt_p, require_blkdev=False)
                self.assertTrue(st_mk["valid"])
                self.assertEqual(st_mk["active_slot"], 1)
                self.assertTrue(st_mk["slots"]["b"]["successful"])

                # 1c. Rolling back before reboot from interrupted state restores slot 0 with successful=1!
                gpt_p.write_bytes(interrupted_bytes)
                ok_rb, msg_rb = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="gpt-ab",
                    allow_bootloaders="qcom-bl-1.0",
                    bootloader="qcom-bl-1.0",
                    current_slot="a",
                    allow_unconfirmed_current=True,
                    preserve_target_successful=True,
                    device_path=gpt_p,
                    require_blkdev=False,
                )
                self.assertTrue(ok_rb, msg_rb)
                st_rb = bootctrl.inspect("gpt-ab", device_path=gpt_p, require_blkdev=False)
                self.assertTrue(st_rb["valid"])
                self.assertEqual(st_rb["active_slot"], 0)
                self.assertTrue(st_rb["slots"]["a"]["successful"])

                # 2. Boundary C failure (primary array written, primary header not yet written) recovers cleanly!
                gpt_bc = base / f"gpt-bc-{ssz}.img"
                gpt_bc.write_bytes(make_gpt_disk(sector_size=ssz))

                def fail_before_pri_hdr(fd, offset, payload, what, label, **kwargs):
                    if what == "primary GPT header":
                        return False, "simulated failure before primary GPT header"
                    return real_write(fd, offset, payload, what, label, **kwargs)

                with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_before_pri_hdr):
                    ok_c, _ = bootctrl.set_active_slot(
                        "b",
                        tries=3,
                        backend="gpt-ab",
                        allow_bootloaders="qcom-bl-1.0",
                        bootloader="qcom-bl-1.0",
                        current_slot="a",
                        device_path=gpt_bc,
                        require_blkdev=False,
                    )
                self.assertFalse(ok_c)
                bc_bytes = gpt_bc.read_bytes()

                # Boundary C inspect MUST report committed backup active_slot=1 + needs_recovery=True!
                insp_bc = bootctrl.inspect("gpt-ab", device_path=gpt_bc, require_blkdev=False)
                self.assertFalse(insp_bc["valid"])
                self.assertEqual(insp_bc["active_slot"], 1)
                self.assertEqual(insp_bc["active_suffix"], "_b")
                self.assertTrue(insp_bc["meta"].get("needs_recovery"))
                self.assertEqual(insp_bc["meta"].get("interrupted_transition"), "set_active_slot")
                self.assertEqual(insp_bc["meta"].get("primary_active_slot"), 0)
                self.assertEqual(insp_bc["meta"].get("backup_active_slot"), 1)

                ok_c_retry, msg_c_retry = bootctrl.set_active_slot(
                    "b",
                    tries=3,
                    backend="gpt-ab",
                    allow_bootloaders="qcom-bl-1.0",
                    bootloader="qcom-bl-1.0",
                    current_slot="a",
                    device_path=gpt_bc,
                    require_blkdev=False,
                )
                self.assertTrue(ok_c_retry, msg_c_retry)
                self.assertTrue(bootctrl.inspect("gpt-ab", device_path=gpt_bc, require_blkdev=False)["valid"])

                gpt_bc.write_bytes(bc_bytes)
                with gpt_bc.open("r+b") as fp, contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        bootctrl.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=ssz, label="test"),
                        0,
                    )
                st_bc_mk = bootctrl.inspect("gpt-ab", device_path=gpt_bc, require_blkdev=False)
                self.assertTrue(st_bc_mk["valid"])
                self.assertTrue(st_bc_mk["slots"]["b"]["successful"])

                # 3. Fail-closed: ANY non-attribute byte difference (e.g. boot_b last_lba) MUST STILL BE REFUSED!
                gpt_bad = base / f"gpt-bad-{ssz}.img"
                raw_good = bytearray(interrupted_bytes)
                # Mutate boot_b last_lba in backup entry array and recompute valid backup CRCs!
                arr_size = 32 * 128
                arr_sectors = (arr_size + ssz - 1) // ssz
                bak_hdr_off = (128 - 1) * ssz
                bak_arr_off = (128 - 1 - arr_sectors) * ssz
                bak_arr = bytearray(raw_good[bak_arr_off : bak_arr_off + arr_size])
                orig_last = struct.unpack_from("<Q", bak_arr, 128 + 40)[0]
                struct.pack_into("<Q", bak_arr, 128 + 40, orig_last + 1)
                raw_good[bak_arr_off : bak_arr_off + arr_size] = bak_arr
                bak_hdr = bytearray(raw_good[bak_hdr_off : bak_hdr_off + ssz])
                struct.pack_into("<I", bak_hdr, 88, zlib.crc32(bak_arr) & 0xFFFFFFFF)
                bak_hdr[16:20] = b"\x00\x00\x00\x00"
                struct.pack_into("<I", bak_hdr, 16, zlib.crc32(bak_hdr[:92]) & 0xFFFFFFFF)
                raw_good[bak_hdr_off : bak_hdr_off + ssz] = bak_hdr
                gpt_bad.write_bytes(raw_good)

                ok_bad, _ = bootctrl.set_active_slot(
                    "b",
                    tries=3,
                    backend="gpt-ab",
                    allow_bootloaders="qcom-bl-1.0",
                    bootloader="qcom-bl-1.0",
                    current_slot="a",
                    device_path=gpt_bad,
                    require_blkdev=False,
                )
                self.assertFalse(ok_bad)
                self.assertEqual(gpt_bad.read_bytes(), bytes(raw_good))
                with gpt_bad.open("r+b") as fp, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        bootctrl.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=ssz, label="test"),
                        1,
                    )
                self.assertEqual(gpt_bad.read_bytes(), bytes(raw_good))

    def test_gpt_boundary_c_and_b_second_crash_during_rollback_preserves_valid_primary(self) -> None:
        real_write = bootctrl._write_and_verify_gpt_region
        for ssz in (4096, 512):
            with tempfile.TemporaryDirectory() as td:
                base = pathlib.Path(td)

                # (a) Put disk in GPT Boundary C (backup committed to B, primary entries updated, primary header stale).
                gpt_bc = base / f"gpt-bc-double-crash-{ssz}.img"
                gpt_bc.write_bytes(make_gpt_disk(sector_size=ssz))

                def fail_before_pri_hdr(fd, offset, payload, what, label, **kwargs):
                    if what == "primary GPT header":
                        return False, "simulated first crash right before primary GPT header write"
                    return real_write(fd, offset, payload, what, label, **kwargs)

                with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_before_pri_hdr):
                    ok_fwd, _ = bootctrl.set_active_slot(
                        "b",
                        tries=3,
                        backend="gpt-ab",
                        allow_bootloaders="qcom-bl-1.0",
                        bootloader="qcom-bl-1.0",
                        current_slot="a",
                        device_path=gpt_bc,
                        require_blkdev=False,
                    )
                self.assertFalse(ok_fwd)
                bc_state_bytes = gpt_bc.read_bytes()

                # Confirm disk is in Boundary C (primary invalid, backup valid & committed to B).
                with gpt_bc.open("rb") as fp:
                    total_sectors = gpt_bc.stat().st_size // ssz
                    pri_pre, _ = bootctrl._validate_gpt_copy(fp.fileno(), is_primary=True, sector_size=ssz, total_sectors=total_sectors)
                    bak_pre, _ = bootctrl._validate_gpt_copy(fp.fileno(), is_primary=False, sector_size=ssz, total_sectors=total_sectors)
                self.assertIsNone(pri_pre)
                self.assertIsNotNone(bak_pre)

                # Invoke rollback set_active_slot(target='a') while injecting a SECOND crash right after
                # backup GPT entry array write (before backup GPT header write)!
                rb_calls: list[str] = []

                def fail_before_bak_hdr(fd, offset, payload, what, label, **kwargs):
                    rb_calls.append(what)
                    if what == "backup GPT header":
                        return False, "simulated second crash right after backup GPT entry array write"
                    return real_write(fd, offset, payload, what, label, **kwargs)

                with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_before_bak_hdr):
                    ok_rb1, msg_rb1 = bootctrl.set_active_slot(
                        "a",
                        tries=3,
                        backend="gpt-ab",
                        allow_bootloaders="qcom-bl-1.0",
                        bootloader="qcom-bl-1.0",
                        current_slot="a",
                        allow_unconfirmed_current=True,
                        preserve_target_successful=True,
                        device_path=gpt_bc,
                        require_blkdev=False,
                    )
                self.assertFalse(ok_rb1)
                self.assertIn("second crash", msg_rb1)
                # Primary GPT MUST have been repaired & verified BEFORE touching backup GPT!
                self.assertEqual(
                    rb_calls,
                    ["primary GPT entry array", "primary GPT header", "backup GPT entry array", "backup GPT header"],
                )

                # Primary GPT MUST now be 100% valid on disk (even though backup header write was interrupted)!
                with gpt_bc.open("rb") as fp:
                    total_sectors = gpt_bc.stat().st_size // ssz
                    pri_mid, pri_mid_err = bootctrl._validate_gpt_copy(
                        fp.fileno(), is_primary=True, sector_size=ssz, total_sectors=total_sectors
                    )
                    bak_mid, _ = bootctrl._validate_gpt_copy(
                        fp.fileno(), is_primary=False, sector_size=ssz, total_sectors=total_sectors
                    )
                self.assertIsNotNone(pri_mid, f"primary GPT must remain valid after second crash: {pri_mid_err}")
                self.assertIsNone(bak_mid)
                insp_mid = bootctrl.inspect("gpt-ab", device_path=gpt_bc, require_blkdev=False)
                self.assertEqual(insp_mid["active_slot"], 1)
                self.assertTrue(insp_mid["meta"].get("needs_recovery"))

                # Retrying rollback set_active_slot(target='a') MUST succeed cleanly!
                ok_rb2, msg_rb2 = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="gpt-ab",
                    allow_bootloaders="qcom-bl-1.0",
                    bootloader="qcom-bl-1.0",
                    current_slot="a",
                    allow_unconfirmed_current=True,
                    preserve_target_successful=True,
                    device_path=gpt_bc,
                    require_blkdev=False,
                )
                self.assertTrue(ok_rb2, msg_rb2)
                st_final = bootctrl.inspect("gpt-ab", device_path=gpt_bc, require_blkdev=False)
                self.assertTrue(st_final["valid"])
                self.assertEqual(st_final["active_slot"], 0)
                self.assertTrue(st_final["slots"]["a"]["active"])
                self.assertTrue(st_final["slots"]["a"]["successful"])

                # (b) Same protection for Boundary B (backup committed to B, primary still valid A):
                #     second crash after backup entries write MUST keep primary valid (B) and retry succeeds!
                gpt_bb = base / f"gpt-bb-double-crash-{ssz}.img"
                gpt_bb.write_bytes(make_gpt_disk(sector_size=ssz))

                def fail_before_pri_arr(fd, offset, payload, what, label, **kwargs):
                    if what == "primary GPT entry array":
                        return False, "simulated Boundary B crash"
                    return real_write(fd, offset, payload, what, label, **kwargs)

                with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_before_pri_arr):
                    ok_bb, _ = bootctrl.set_active_slot(
                        "b",
                        tries=3,
                        backend="gpt-ab",
                        allow_bootloaders="qcom-bl-1.0",
                        bootloader="qcom-bl-1.0",
                        current_slot="a",
                        device_path=gpt_bb,
                        require_blkdev=False,
                    )
                self.assertFalse(ok_bb)

                with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_before_bak_hdr):
                    ok_bb_rb1, _ = bootctrl.set_active_slot(
                        "a",
                        tries=3,
                        backend="gpt-ab",
                        allow_bootloaders="qcom-bl-1.0",
                        bootloader="qcom-bl-1.0",
                        current_slot="a",
                        allow_unconfirmed_current=True,
                        preserve_target_successful=True,
                        device_path=gpt_bb,
                        require_blkdev=False,
                    )
                self.assertFalse(ok_bb_rb1)
                with gpt_bb.open("rb") as fp:
                    total_sectors = gpt_bb.stat().st_size // ssz
                    pri_bb_mid, _ = bootctrl._validate_gpt_copy(
                        fp.fileno(), is_primary=True, sector_size=ssz, total_sectors=total_sectors
                    )
                self.assertIsNotNone(pri_bb_mid)
                ok_bb_rb2, msg_bb_rb2 = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend="gpt-ab",
                    allow_bootloaders="qcom-bl-1.0",
                    bootloader="qcom-bl-1.0",
                    current_slot="a",
                    allow_unconfirmed_current=True,
                    preserve_target_successful=True,
                    device_path=gpt_bb,
                    require_blkdev=False,
                )
                self.assertTrue(ok_bb_rb2, msg_bb_rb2)
                st_bb_final = bootctrl.inspect("gpt-ab", device_path=gpt_bb, require_blkdev=False)
                self.assertTrue(st_bb_final["valid"])
                self.assertEqual(st_bb_final["active_slot"], 0)
                self.assertTrue(st_bb_final["slots"]["a"]["successful"])

                # (c) mark_gpt_ab_fd() from Boundary C with second crash before backup GPT header write
                #     MUST also repair primary first so primary stays valid and retrying mark_gpt_ab_fd succeeds!
                gpt_bc.write_bytes(bc_state_bytes)
                with (
                    mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_before_bak_hdr),
                    gpt_bc.open("r+b") as fp,
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    rc_mk1 = bootctrl.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=ssz, label="test")
                self.assertEqual(rc_mk1, 1)
                with gpt_bc.open("rb") as fp:
                    total_sectors = gpt_bc.stat().st_size // ssz
                    pri_mk_mid, _ = bootctrl._validate_gpt_copy(
                        fp.fileno(), is_primary=True, sector_size=ssz, total_sectors=total_sectors
                    )
                self.assertIsNotNone(pri_mk_mid)
                with gpt_bc.open("r+b") as fp, contextlib.redirect_stdout(io.StringIO()):
                    rc_mk2 = bootctrl.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=ssz, label="test")
                self.assertEqual(rc_mk2, 0)
                st_mk_final = bootctrl.inspect("gpt-ab", device_path=gpt_bc, require_blkdev=False)
                self.assertTrue(st_mk_final["valid"])
                self.assertEqual(st_mk_final["active_slot"], 1)
                self.assertTrue(st_mk_final["slots"]["b"]["successful"])


# ---------------------------------------------------------------------------
# 3. os-upgrade Pre-flight, Slot Policies, Flashing, Rollback & Cleanup
# ---------------------------------------------------------------------------


class TestHeadlessUpdateBootAndPolicies(unittest.TestCase):
    def test_battery_and_voltage_preflight_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_tar = make_boot_bundle_tar(base, kver="6.1.99-headless-v2")

            # <15% battery blocked
            h_low = FakeDeviceHarness(base / "low_cap", battery_capacity=14, battery_voltage_uv=3_800_000)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(boot_tar), "--kernel-only"], ctx=h_low.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("below minimum 15%", err.getvalue())

            # Unreadable / out-of-range battery capacity blocked
            h_bad = FakeDeviceHarness(base / "bad_cap", battery_capacity=50, battery_voltage_uv=3_800_000)
            (h_bad.sysfs / "class" / "power_supply" / "battery" / "capacity").write_text("notanint\n", encoding="utf-8")
            self.assertFalse(hupd.check_battery_gate(h_bad.ctx)["ok"])
            (h_bad.sysfs / "class" / "power_supply" / "battery" / "capacity").write_text("105\n", encoding="utf-8")
            self.assertFalse(hupd.check_battery_gate(h_bad.ctx)["ok"])

            # <3.55V voltage blocked even with 50% capacity!
            h_volt = FakeDeviceHarness(base / "low_volt", battery_capacity=50, battery_voltage_uv=3_500_000)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(boot_tar), "--kernel-only"], ctx=h_volt.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("3.500V", err.getvalue())

            # --force-low-battery bypasses low voltage/capacity
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_force = hupd.main(
                    ["apply", "--boot-bundle", str(boot_tar), "--kernel-only", "--force-low-battery", "--dry-run"],
                    ctx=h_volt.ctx,
                )
            self.assertEqual(rc_force, 0)

            # Batteryless (no power_supply dir AND present=0) both pass!
            h_nobat = FakeDeviceHarness(base / "nobat", battery_capacity=None, battery_voltage_uv=None, battery_present=None)
            self.assertTrue(hupd.check_battery_gate(h_nobat.ctx)["ok"])

            h_pres0 = FakeDeviceHarness(base / "pres0", battery_capacity=0, battery_voltage_uv=0, battery_present=0)
            self.assertTrue(hupd.check_battery_gate(h_pres0.ctx)["ok"])

            # --system-only bypasses battery gate even when battery is 5%
            sys_tar = make_system_bundle_tar(
                base,
                files={"/usr/local/bin/headless-demo.py": (b"#!/usr/bin/env python3\n", "0755")},
            )
            h_sys = FakeDeviceHarness(base / "sys_low_bat", battery_capacity=5, battery_voltage_uv=3_200_000)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_sys = hupd.main(["apply", "--system-bundle", str(sys_tar), "--system-only"], ctx=h_sys.ctx)
            self.assertEqual(rc_sys, 0)

    def test_xun_bq27421_battery_and_bq25890_charger_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(
                base / "xun",
                device="xun",
                battery_capacity=None,
                battery_voltage_uv=None,
                battery_present=None,
            )
            ps = h.sysfs / "class" / "power_supply"
            bat = ps / "bq27421-0"
            chg = ps / "bq25890-charger-0"
            bat.mkdir(parents=True)
            chg.mkdir(parents=True)
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "capacity").write_text("62\n", encoding="utf-8")
            (bat / "voltage_now").write_text("3950000\n", encoding="utf-8")
            (bat / "status").write_text("Charging\n", encoding="utf-8")
            (chg / "type").write_text("USB\n", encoding="utf-8")
            (chg / "status").write_text("Charging\n", encoding="utf-8")
            (chg / "voltage_now").write_text("3944000\n", encoding="utf-8")
            (chg / "online").write_text("1\n", encoding="utf-8")

            self.assertEqual(hupd._find_battery_sysfs_dirs(h.ctx), [bat])
            self.assertEqual(hupd._find_battery_sysfs(h.ctx), bat)
            gate = hupd.check_battery_gate(h.ctx)
            self.assertTrue(gate["ok"], gate)
            self.assertTrue(gate["detected"])
            self.assertEqual(gate["path"], str(bat))
            self.assertEqual(gate["capacity_percent"], 62)
            self.assertEqual(gate["voltage_uv"], 3_950_000)
            self.assertEqual(gate["status"], "Charging")

            # Charger-only (bq25890) must never be treated as a battery supply.
            h_chg = FakeDeviceHarness(
                base / "xun_charger_only",
                device="xun",
                battery_capacity=None,
                battery_voltage_uv=None,
                battery_present=None,
            )
            chg_only = h_chg.sysfs / "class" / "power_supply" / "bq25890-charger-0"
            chg_only.mkdir(parents=True)
            (chg_only / "type").write_text("USB\n", encoding="utf-8")
            (chg_only / "status").write_text("Charging\n", encoding="utf-8")
            (chg_only / "voltage_now").write_text("3944000\n", encoding="utf-8")
            (chg_only / "online").write_text("1\n", encoding="utf-8")
            self.assertEqual(hupd._find_battery_sysfs_dirs(h_chg.ctx), [])
            self.assertIsNone(hupd._find_battery_sysfs(h_chg.ctx))
            self.assertFalse(hupd.check_battery_gate(h_chg.ctx)["detected"])

    def test_enodata_typeerror_resilience_in_read_text_and_battery_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "pdx223_enodata", battery_capacity=None, battery_voltage_uv=None, battery_present=None)
            qbat = h.sysfs / "class" / "power_supply" / "qcom-battmgr-bat"
            qbat.mkdir(parents=True, exist_ok=True)
            (qbat / "type").write_text("Battery\n", encoding="utf-8")
            (qbat / "present").write_text("1\n", encoding="utf-8")
            (qbat / "capacity").write_text("78\n", encoding="utf-8")
            (qbat / "voltage_now").write_text("4050000\n", encoding="utf-8")
            (qbat / "status").write_text("Charging\n", encoding="utf-8")

            orig_read_bytes = pathlib.Path.read_bytes

            # Python 3.13 -ENODATA TypeError on optional status must not crash or fail the battery gate.
            def fail_status(self_path: pathlib.Path) -> bytes:
                if self_path == qbat / "status":
                    raise TypeError("simulated Python 3.13 -ENODATA")
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", fail_status):
                self.assertIsNone(hupd._read_text(qbat / "status"))
                gate_ok = hupd.check_battery_gate(h.ctx)
            self.assertTrue(gate_ok["ok"])
            self.assertEqual(gate_ok["capacity_percent"], 78)
            self.assertIsNone(gate_ok["status"])

            # Python 3.13 -ENODATA TypeError on required voltage_now must fail closed cleanly (no exception).
            def fail_voltage(self_path: pathlib.Path) -> bytes:
                if self_path == qbat / "voltage_now":
                    raise TypeError("simulated Python 3.13 -ENODATA")
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", fail_voltage):
                gate_fail = hupd.check_battery_gate(h.ctx)
            self.assertFalse(gate_fail["ok"])
            self.assertIn("voltage_now unreadable", gate_fail["reason"])

            # Python 3.13 sysfs read_bytes() returning None (observed early in boot on Pixel battery/present)
            # must never raise AttributeError on .decode().
            def none_present(self_path: pathlib.Path) -> bytes | None:
                if self_path == qbat / "present":
                    return None
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", none_present):
                self.assertIsNone(hupd._read_text(qbat / "present"))
                gate_none = hupd.check_battery_gate(h.ctx)
            self.assertFalse(gate_none["ok"])
            self.assertIn("present", gate_none["reason"])

    def test_battery_gate_dualbatt_and_maxfg_fallback_on_enodata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 1. Foldable with dualbatt only (no virtual `battery` node)
            h_db = FakeDeviceHarness(base / "dualbatt_only", battery_capacity=None, battery_voltage_uv=None, battery_present=None)
            db_dir = h_db.sysfs / "class" / "power_supply" / "dualbatt"
            db_dir.mkdir(parents=True)
            (db_dir / "type").write_text("Battery\n", encoding="utf-8")
            (db_dir / "present").write_text("1\n", encoding="utf-8")
            (db_dir / "status").write_text("Charging\n", encoding="utf-8")
            (db_dir / "capacity").write_text("72\n", encoding="utf-8")
            (db_dir / "voltage_now").write_text("3950000\n", encoding="utf-8")
            self.assertEqual(hupd._find_battery_sysfs(h_db.ctx), db_dir)
            res_db = hupd.check_battery_gate(h_db.ctx)
            self.assertTrue(res_db["ok"], res_db)
            self.assertEqual(res_db["capacity_percent"], 72)
            self.assertEqual(res_db["voltage_uv"], 3_950_000)

            # 2. Pixel 10 Pro Fold layout: battery + dualbatt + maxfg_base + maxfg_secondary
            #    When primary `battery` returns ENODATA on both capacity and voltage_now, fall back
            #    cleanly to `dualbatt`, then `maxfg_base`, then `maxfg_secondary`.
            h_rango = FakeDeviceHarness(base / "rango", battery_capacity=68, battery_voltage_uv=3_920_000)
            ps = h_rango.sysfs / "class" / "power_supply"
            for name, cap, volt, write_type in (
                ("dualbatt", 68, 3_920_000, True),
                ("maxfg_base", 67, 3_910_000, True),
                ("maxfg_secondary", 69, 3_930_000, False),
            ):
                d = ps / name
                d.mkdir()
                if write_type:
                    (d / "type").write_text("Battery\n", encoding="utf-8")
                (d / "present").write_text("1\n", encoding="utf-8")
                (d / "status").write_text("Discharging\n", encoding="utf-8")
                (d / "capacity").write_text(f"{cap}\n", encoding="utf-8")
                (d / "voltage_now").write_text(f"{volt}\n", encoding="utf-8")

            orig_read_text = pathlib.Path.read_text
            enodata = getattr(errno, "ENODATA", errno.EIO)
            enodata_paths: set[pathlib.Path] = {ps / "battery" / "capacity"}

            def fake_read_text(self_path: pathlib.Path, *args, **kwargs):
                if self_path in enodata_paths:
                    raise OSError(enodata, "No data available")
                return orig_read_text(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "read_text", fake_read_text):
                # When only battery/capacity returns ENODATA, keep primary battery (preserving its
                # valid voltage_now) and backfill only capacity from dualbatt.
                self.assertEqual(hupd._find_battery_sysfs(h_rango.ctx), ps / "battery")
                res_fb0 = hupd.check_battery_gate(h_rango.ctx)
                self.assertTrue(res_fb0["ok"], res_fb0)
                self.assertEqual(res_fb0["capacity_percent"], 68)
                self.assertEqual(res_fb0["voltage_uv"], 3_920_000)

                # When primary battery returns ENODATA on both capacity and voltage_now, fall back to dualbatt.
                enodata_paths.add(ps / "battery" / "voltage_now")
                self.assertEqual(hupd._find_battery_sysfs(h_rango.ctx), ps / "dualbatt")
                res_fb1 = hupd.check_battery_gate(h_rango.ctx)
                self.assertTrue(res_fb1["ok"], res_fb1)
                self.assertEqual(res_fb1["path"], str(ps / "dualbatt"))
                self.assertEqual(res_fb1["capacity_percent"], 68)

                # If both battery and dualbatt return ENODATA, fall back to maxfg_base
                enodata_paths.update({ps / "dualbatt" / "capacity", ps / "dualbatt" / "voltage_now"})
                self.assertEqual(hupd._find_battery_sysfs(h_rango.ctx), ps / "maxfg_base")
                res_fb2 = hupd.check_battery_gate(h_rango.ctx)
                self.assertTrue(res_fb2["ok"], res_fb2)
                self.assertEqual(res_fb2["capacity_percent"], 67)

                # If maxfg_base also returns ENODATA, fall back to maxfg_secondary even without `type`
                enodata_paths.update({ps / "maxfg_base" / "capacity", ps / "maxfg_base" / "voltage_now"})
                self.assertEqual(hupd._find_battery_sysfs(h_rango.ctx), ps / "maxfg_secondary")
                res_fb3 = hupd.check_battery_gate(h_rango.ctx)
                self.assertTrue(res_fb3["ok"], res_fb3)
                self.assertEqual(res_fb3["capacity_percent"], 69)

            # 3. Partial attribute backfill: primary has capacity only, maxfg_base has voltage_now only
            h_split = FakeDeviceHarness(base / "split", battery_capacity=60, battery_voltage_uv=None)
            fg = h_split.sysfs / "class" / "power_supply" / "maxfg_base"
            fg.mkdir()
            (fg / "type").write_text("Battery\n", encoding="utf-8")
            (fg / "present").write_text("1\n", encoding="utf-8")
            (fg / "voltage_now").write_text("3890000\n", encoding="utf-8")
            res_split = hupd.check_battery_gate(h_split.ctx)
            self.assertTrue(res_split["ok"], res_split)
            self.assertEqual(res_split["capacity_percent"], 60)
            self.assertEqual(res_split["voltage_uv"], 3_890_000)

            # 4. Safety invariant: legitimately low primary battery (10%) MUST NOT be bypassed by high dualbatt!
            h_low_primary = FakeDeviceHarness(base / "low_pri", battery_capacity=10, battery_voltage_uv=3_850_000)
            db2 = h_low_primary.sysfs / "class" / "power_supply" / "dualbatt"
            db2.mkdir()
            (db2 / "type").write_text("Battery\n", encoding="utf-8")
            (db2 / "present").write_text("1\n", encoding="utf-8")
            (db2 / "capacity").write_text("80\n", encoding="utf-8")
            (db2 / "voltage_now").write_text("4000000\n", encoding="utf-8")
            res_low = hupd.check_battery_gate(h_low_primary.ctx)
            self.assertFalse(res_low["ok"])
            self.assertIn("below minimum 15%", res_low["reason"])

            # 5. Safety invariant: low primary capacity (5%) with MISSING voltage MUST NOT be discarded
            #    in favor of a complete healthy secondary supply (dualbatt=80%, 3.98V)!
            h_low_partial = FakeDeviceHarness(base / "low_partial", battery_capacity=5, battery_voltage_uv=None)
            db3 = h_low_partial.sysfs / "class" / "power_supply" / "dualbatt"
            db3.mkdir()
            (db3 / "type").write_text("Battery\n", encoding="utf-8")
            (db3 / "present").write_text("1\n", encoding="utf-8")
            (db3 / "capacity").write_text("80\n", encoding="utf-8")
            (db3 / "voltage_now").write_text("3980000\n", encoding="utf-8")
            res_low_partial = hupd.check_battery_gate(h_low_partial.ctx)
            self.assertFalse(res_low_partial["ok"], res_low_partial)
            self.assertEqual(res_low_partial["capacity_percent"], 5)
            self.assertEqual(res_low_partial["voltage_uv"], 3_980_000)
            self.assertIn("below minimum 15%", res_low_partial["reason"])

            # 6. Safety invariant: low primary voltage (3.30V) with MISSING capacity MUST NOT be discarded!
            h_low_volt = FakeDeviceHarness(base / "low_volt", battery_capacity=None, battery_voltage_uv=3_300_000)
            db4 = h_low_volt.sysfs / "class" / "power_supply" / "dualbatt"
            db4.mkdir()
            (db4 / "type").write_text("Battery\n", encoding="utf-8")
            (db4 / "present").write_text("1\n", encoding="utf-8")
            (db4 / "capacity").write_text("80\n", encoding="utf-8")
            (db4 / "voltage_now").write_text("3980000\n", encoding="utf-8")
            res_low_volt = hupd.check_battery_gate(h_low_volt.ctx)
            self.assertFalse(res_low_volt["ok"], res_low_volt)
            self.assertEqual(res_low_volt["capacity_percent"], 80)
            self.assertEqual(res_low_volt["voltage_uv"], 3_300_000)
            self.assertIn("below minimum", res_low_volt["reason"])

    def test_missing_zstd_device_mismatch_shell_mode_and_checksum_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "dev")
            boot_ok = make_boot_bundle_tar(base, device="raven", kver="6.1.99-headless-v2")

            # Missing zstd binary produces clear apt-get remediation message
            h_noz = FakeDeviceHarness(base / "noz")
            h_noz.ctx.zstd_cmd = None
            with mock.patch.object(hupd.shutil, "which", return_value=None):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                    rc = hupd.main(["apply", "--boot-bundle", str(boot_ok), "--kernel-only"], ctx=h_noz.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("sudo apt-get install -y zstd", err.getvalue())

            # Wrong device bundle rejected before touching partitions
            boot_oriole = make_boot_bundle_tar(base, device="oriole", kver="6.1.99-headless-v2")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(boot_oriole), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("device mismatch", err.getvalue())

            # Shell-mode boot bundle rejected unless --allow-shell-mode
            boot_shell = make_boot_bundle_tar(base / "sh", device="raven", kver="6.1.99-headless-v2", shell_mode=1)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(boot_shell), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("shell mode", err.getvalue())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_allow = hupd.main(
                    ["apply", "--boot-bundle", str(boot_shell), "--kernel-only", "--allow-shell-mode", "--dry-run"],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_allow, 0)

            # Corrupted inner SHA256SUMS.txt rejected
            boot_bad_sha = make_boot_bundle_tar(base / "badsha", device="raven", kver="6.1.99-headless-v2", corrupt_inner_sha=True)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(boot_bad_sha), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("SHA-256 mismatch", err.getvalue())

            # Missing modules.dep rejected
            boot_nodep = make_boot_bundle_tar(base / "nodep", device="raven", kver="6.1.99-headless-v2", include_modules_dep=False)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(boot_nodep), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("modules.dep", err.getvalue())

            # Incomplete rango boot bundle (omitting init_boot / vendor_kernel_boot) MUST fail closed
            h_rango_dev = FakeDeviceHarness(base / "rango_inc", device="rango")
            boot_rango_inc = make_boot_bundle_tar(base / "rango_inc_tar", device="rango", kver="6.18.66-rango-4k")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(boot_rango_inc), "--kernel-only"], ctx=h_rango_dev.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("incomplete boot bundle for 'rango'", err.getvalue())
            self.assertIn("vendor_kernel_boot", err.getvalue())

            # S1: rango 5-part bundle whose vendor_kernel_boot lacks a valid base FDT DTB MUST fail closed,
            # while one with a valid DTB in vendor_kernel_boot (and empty DTB in vendor_boot) passes!
            rango_nodtb_dir = base / "rango_nodtb_imgs"
            rango_nodtb_dir.mkdir()
            (rango_nodtb_dir / "boot.img").write_bytes(build_boot_v3_v4(kernel_payload=b"K", ramdisk_payload=b""))
            (rango_nodtb_dir / "init_boot.img").write_bytes(build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=make_headless_ramdisk(comp="gzip")))
            (rango_nodtb_dir / "vendor_boot.img").write_bytes(build_vendor_boot(dtb_payload=b""))
            (rango_nodtb_dir / "vendor_kernel_boot.img").write_bytes(build_vendor_boot(dtb_payload=b""))
            (rango_nodtb_dir / "dtbo.img").write_bytes(build_dtbo())
            rango_imgs = [
                ("boot", rango_nodtb_dir / "boot.img"),
                ("init_boot", rango_nodtb_dir / "init_boot.img"),
                ("vendor_boot", rango_nodtb_dir / "vendor_boot.img"),
                ("vendor_kernel_boot", rango_nodtb_dir / "vendor_kernel_boot.img"),
                ("dtbo", rango_nodtb_dir / "dtbo.img"),
            ]
            with self.assertRaises(hupd.UpdateError) as cm_vkb_nodtb:
                hupd._validate_boot_images(rango_imgs, expected_hdr_ver=4)
            self.assertIn("missing a valid base FDT DTB", str(cm_vkb_nodtb.exception))

            # Putting a valid FDT DTB in vendor_kernel_boot makes the 5-part set pass cleanly!
            (rango_nodtb_dir / "vendor_kernel_boot.img").write_bytes(build_vendor_boot(dtb_payload=DTC_MINIMAL_FDT))
            parsed_vkb_ok = hupd._validate_boot_images(rango_imgs, expected_hdr_ver=4)
            self.assertTrue(parsed_vkb_ok["vendor_kernel_boot"]["dtb_valid"])
            self.assertEqual(parsed_vkb_ok["vendor_boot"]["dtb_size"], 0)

    def test_v4_bundle_without_vendor_boot_only_when_profile_keeps_the_stock_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            (base / "boot.img").write_bytes(build_boot_v3_v4(kernel_payload=b"K", ramdisk_payload=b""))
            (base / "init_boot.img").write_bytes(
                build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=make_headless_ramdisk(comp="gzip"))
            )
            both = [("boot", base / "boot.img"), ("init_boot", base / "init_boot.img")]
            with self.assertRaisesRegex(hupd.UpdateError, "missing vendor_boot"):
                hupd._validate_boot_images(both, expected_hdr_ver=4)
            parsed = hupd._validate_boot_images(both, expected_hdr_ver=4, keeps_stock_vendor_boot=True)
            self.assertEqual(set(parsed), {"boot", "init_boot"})
            with self.assertRaisesRegex(hupd.UpdateError, "missing vendor_boot"):
                hupd._validate_boot_images(both[:1], expected_hdr_ver=4, keeps_stock_vendor_boot=True)

    def test_auto_slot_policy_preserves_android_and_uses_inactive_ab_when_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_tar = make_boot_bundle_tar(base, device="raven", kver="6.1.99-headless-v2")

            # Case 1: Inactive slot is stock Android -> `auto` selects `same-slot` & leaves Android untouched!
            h_and = FakeDeviceHarness(base / "and", inactive_kind="android", vbmeta_inactive_flags=0x0)
            android_boot_before = h_and.part_map["boot_b"].read_bytes()
            android_vboot_before = h_and.part_map["vendor_boot_b"].read_bytes()
            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(io.StringIO()):
                rc = hupd.main(["apply", "--boot-bundle", str(boot_tar), "--kernel-only"], ctx=h_and.ctx)
            self.assertEqual(rc, 0)
            self.assertIn("same-slot", out_buf.getvalue())
            self.assertEqual(h_and.part_map["boot_b"].read_bytes(), android_boot_before)
            self.assertEqual(h_and.part_map["vendor_boot_b"].read_bytes(), android_vboot_before)
            # Active slot remained 'a' in devinfo
            self.assertEqual(bootctrl.inspect("devinfo", device_path=h_and.bootctrl_file, require_blkdev=False)["active_slot"], 0)

            # Case 2: Inactive slot is verified headless-phone + AVB disabled + distinct kver -> `auto` selects `inactive-ab`!
            h_ab = FakeDeviceHarness(base / "ab", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            slot_a_before = h_ab.part_map["boot_a"].read_bytes()
            out_ab = io.StringIO()
            with contextlib.redirect_stdout(out_ab), contextlib.redirect_stderr(io.StringIO()):
                rc = hupd.main(["apply", "--boot-bundle", str(boot_tar), "--kernel-only", "--reboot"], ctx=h_ab.ctx)
            self.assertEqual(rc, 0)
            # Slot A untouched, slot B updated, both module trees present, active slot switched to B (tries=3)
            self.assertEqual(h_ab.part_map["boot_a"].read_bytes(), slot_a_before)
            self.assertNotEqual(h_ab.part_map["boot_b"].read_bytes(), slot_a_before)
            self.assertTrue((h_ab.modules / "6.1.99-headless-v1" / "modules.dep").is_file())
            self.assertTrue((h_ab.modules / "6.1.99-headless-v2" / "modules.dep").is_file())
            bc_after = bootctrl.inspect("devinfo", device_path=h_ab.bootctrl_file, require_blkdev=False)
            self.assertEqual(bc_after["active_slot"], 1)
            self.assertEqual(bc_after["slots"]["b"]["tries_remaining"], 3)
            self.assertFalse(bc_after["slots"]["b"]["successful"])
            self.assertTrue(bc_after["slots"]["a"]["successful"])
            # Delayed reboot scheduled via systemd-run
            self.assertTrue(any(cmd[:1] == ["systemd-run"] and "--on-active=2s" in cmd for cmd in h_ab.commands))

            # Rollback switches active slot back to 'a' cleanly
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h_ab.ctx)
            self.assertEqual(rc_rb, 0)
            self.assertEqual(bootctrl.inspect("devinfo", device_path=h_ab.bootctrl_file, require_blkdev=False)["active_slot"], 0)

    def test_inactive_ab_refusals_avb_same_kver_android_and_unconfirmed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2")
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1")

            # 1. Refuses vbmeta_<other> with AVB enabled EVEN WITH --allow-overwrite-android
            h_avb = FakeDeviceHarness(base / "avb", inactive_kind="android", vbmeta_inactive_flags=0x0)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab", "--allow-overwrite-android"],
                    ctx=h_avb.ctx,
                )
            self.assertEqual(rc, 1)
            self.assertIn("AVB verification enabled", err.getvalue())

            # 2. Refuses android inactive slot without --allow-overwrite-android (even if AVB disabled)
            h_and_noavb = FakeDeviceHarness(base / "and_noavb", inactive_kind="android", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab"],
                    ctx=h_and_noavb.ctx,
                )
            self.assertEqual(rc, 1)
            self.assertIn("--allow-overwrite-android", err.getvalue())

            # 3. Refuses same-kver in inactive-ab unless --allow-same-kver
            h_sk = FakeDeviceHarness(base / "same_kver", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(
                    ["apply", "--boot-bundle", str(boot_same), "--kernel-only", "--slot-policy", "inactive-ab"],
                    ctx=h_sk.ctx,
                )
            self.assertEqual(rc, 1)
            self.assertIn("--allow-same-kver", err.getvalue())

            # 4. Refuses unconfirmed current slot unless --allow-unconfirmed-current-slot
            h_unc = FakeDeviceHarness(base / "unconf", current_successful=False, inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab"],
                    ctx=h_unc.ctx,
                )
            self.assertEqual(rc, 1)
            self.assertIn("--allow-unconfirmed-current-slot", err.getvalue())

            # 5. Refuses BOOTCTRL_BACKEND=none or non-allowlisted bootloader
            h_none = FakeDeviceHarness(base / "bc_none", backend="none", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab", "--allow-overwrite-android"],
                    ctx=h_none.ctx,
                )
            self.assertEqual(rc, 1)
            self.assertIn("bootctrl", err.getvalue().lower())

            h_badbl = FakeDeviceHarness(
                base / "badbl",
                bootloader="slider-99.0-evil",
                allow_bootloaders="slider-17.0-15681480",
                inactive_kind="headless-phone",
                vbmeta_inactive_flags=0x2,
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab", "--allow-overwrite-android"],
                    ctx=h_badbl.ctx,
                )
            self.assertEqual(rc, 1)
            self.assertIn("bootloader", err.getvalue().lower())

    def test_same_slot_backup_avbf_tail_scrub_auto_restore_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_same_kver = make_boot_bundle_tar(base / "samek", kver="6.1.99-headless-v1", kernel_tag=b"NEW_SAME")

            # 1. Success path: backup, AVBf tail scrubbed, modules swapped atomically, rollback restores exact bytes!
            h = FakeDeviceHarness(base / "ok", inactive_kind="android", seed_avb_footer_on_active=True)
            orig_boot = h.part_map["boot_a"].read_bytes()
            orig_vboot = h.part_map["vendor_boot_a"].read_bytes()
            self.assertTrue(bootimg.has_avb_footer(h.part_map["boot_a"]))

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = hupd.main(["apply", "--boot-bundle", str(boot_same_kver), "--kernel-only", "--slot-policy", "same-slot"], ctx=h.ctx)
            self.assertEqual(rc, 0)
            self.assertNotEqual(h.part_map["boot_a"].read_bytes(), orig_boot)
            self.assertFalse(bootimg.has_avb_footer(h.part_map["boot_a"]))
            self.assertTrue((h.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())

            # Rollback restores exact original boot_a, vendor_boot_a, AND original modules!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 0)
            self.assertEqual(h.part_map["boot_a"].read_bytes(), orig_boot)
            self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), orig_vboot)
            self.assertTrue((h.modules / "6.1.99-headless-v1" / "orig.ko").is_file())

            # 2. Mid-write failure on vendor_boot_a auto-restores BOTH boot_a and vendor_boot_a!
            h_fail_w = FakeDeviceHarness(base / "fail_w", inactive_kind="android")
            orig_bw = h_fail_w.part_map["boot_a"].read_bytes()
            orig_vbw = h_fail_w.part_map["vendor_boot_a"].read_bytes()

            def fail_on_vboot(part_path: pathlib.Path, _off: int, _n: int) -> None:
                if part_path == h_fail_w.part_map["vendor_boot_a"]:
                    raise OSError("simulated UFS I/O error")

            args = hupd.build_parser().parse_args(
                ["apply", "--boot-bundle", str(boot_same_kver), "--kernel-only", "--slot-policy", "same-slot"]
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(hupd.UpdateError) as cm:
                    hupd.cmd_apply(h_fail_w.ctx, args, write_hook=fail_on_vboot)
            self.assertIn("auto-restored", str(cm.exception))
            self.assertEqual(h_fail_w.part_map["boot_a"].read_bytes(), orig_bw)
            self.assertEqual(h_fail_w.part_map["vendor_boot_a"].read_bytes(), orig_vbw)

            # 3. Read-back SHA-256 verification mismatch auto-restores boot_a!
            h_fail_v = FakeDeviceHarness(base / "fail_v", inactive_kind="android")
            orig_bv = h_fail_v.part_map["boot_a"].read_bytes()

            def flip_bit_after_write(part_path: pathlib.Path, fd: int) -> None:
                if part_path == h_fail_v.part_map["boot_a"]:
                    b0 = bootctrl._read_exact_at(fd, 0, 1)
                    bootctrl._write_all_at(fd, 0, bytes([b0[0] ^ 0xFF]))

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(hupd.UpdateError) as cm2:
                    hupd.cmd_apply(h_fail_v.ctx, args, post_write_hook=flip_bit_after_write)
            self.assertIn("auto-restored", str(cm2.exception))
            self.assertEqual(h_fail_v.part_map["boot_a"].read_bytes(), orig_bv)

    def test_status_check_cleanup_and_https_download_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "ops", inactive_kind="headless-phone", inactive_kver="6.1.99-headless-v0")

            # status --json
            out_st = io.StringIO()
            with contextlib.redirect_stdout(out_st):
                self.assertEqual(hupd.main(["status", "--json"], ctx=h.ctx), 0)
            st = json.loads(out_st.getvalue())
            self.assertEqual(st["device"]["codename"], "raven")
            self.assertEqual(st["active_slot"], "a")
            self.assertEqual(st["inactive_slot_status"]["classification"], "headless-phone")
            self.assertTrue(st["vbmeta_inactive"]["verification_disabled"])

            # cleanup: never deletes running_kver (v1) or inactive slot's kver (v0), prunes stale v_old & old backups!
            (h.modules / "6.1.99-headless-v0").mkdir(parents=True)
            (h.modules / "6.1.99-headless-v0" / "modules.dep").write_text("", encoding="utf-8")
            (h.modules / "6.1.99-stale-old").mkdir(parents=True)
            (h.modules / "6.1.99-stale-old" / "modules.dep").write_text("", encoding="utf-8")
            for idx in range(1, 5):
                bdir = h.state / "backups" / f"2026120{idx}T000000Z-a"
                bdir.mkdir(parents=True)
                (bdir / "backup-meta.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "backup_id": bdir.name,
                            "created_at": f"2026-12-0{idx}T00:00:00Z",
                            "slot_policy": "same-slot",
                            "slot": "a",
                            "running_kver": "6.1.99-headless-v1",
                            "new_kver": "6.1.99-headless-v1",
                        }
                    ),
                    encoding="utf-8",
                )

            out_cl = io.StringIO()
            with contextlib.redirect_stdout(out_cl), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["cleanup", "--keep-backups", "2", "--json"], ctx=h.ctx), 0)
            cl = json.loads(out_cl.getvalue())
            self.assertEqual(len(cl["kept_backups"]), 2)
            self.assertEqual(len(cl["pruned_backups"]), 2)
            self.assertEqual(cl["pruned_modules"], ["6.1.99-stale-old"])
            self.assertTrue((h.modules / "6.1.99-headless-v1").is_dir())
            self.assertTrue((h.modules / "6.1.99-headless-v0").is_dir())
            self.assertFalse((h.modules / "6.1.99-stale-old").exists())

            # check --json + online --release latest with mocked HTTPS
            sys_tar = make_system_bundle_tar(
                base / "online",
                version="v1.2.3",
                files={"/usr/local/bin/headless-online.py": (b"#!/usr/bin/env python3\nprint('hi')\n", "0755")},
            )
            sys_bytes = sys_tar.read_bytes()
            sums_txt = f"{hashlib.sha256(sys_bytes).hexdigest()}  headless-phone-system-raven.tar.zst\n".encode("utf-8")
            rel_json = json.dumps(
                {
                    "tag_name": "v1.2.3",
                    "prerelease": False,
                    "published_at": "2026-12-05T00:00:00Z",
                    "html_url": "https://github.com/dbech/headless-phone/releases/tag/v1.2.3",
                    "assets": [
                        {
                            "name": "headless-phone-system-raven.tar.zst",
                            "browser_download_url": "https://objects.example.test/headless-phone-system-raven.tar.zst",
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": "https://objects.example.test/SHA256SUMS.txt",
                        },
                    ],
                }
            ).encode("utf-8")

            def fake_https(url: str, **_kwargs):
                if urllib.parse.urlparse(url).hostname == "api.github.com":
                    return io.BytesIO(rel_json)
                if url.endswith("SHA256SUMS.txt"):
                    return io.BytesIO(sums_txt)
                if url.endswith(".tar.zst"):
                    return io.BytesIO(sys_bytes)
                raise AssertionError(f"unexpected url {url}")

            with mock.patch.object(hupd, "_https_open", side_effect=fake_https):
                out_chk = io.StringIO()
                with contextlib.redirect_stdout(out_chk):
                    self.assertEqual(hupd.main(["check", "--json"], ctx=h.ctx), 0)
                chk = json.loads(out_chk.getvalue())
                self.assertEqual(chk["latest_tag"], "v1.2.3")
                self.assertTrue(chk["update_available"])

                with contextlib.redirect_stdout(io.StringIO()):
                    rc_onl = hupd.main(["apply", "--release", "latest", "--system-only"], ctx=h.ctx)
                self.assertEqual(rc_onl, 0)
                self.assertTrue((h.root / "usr" / "local" / "bin" / "headless-online.py").is_file())

            # Non-HTTPS URL rejected
            with self.assertRaises(hupd.UpdateError):
                hupd._https_open("http://insecure.example.test/file")

    def test_pending_ab_slot_switch_blocks_second_update_across_all_policies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"V2")
            boot_v3 = make_boot_bundle_tar(base / "v3", kver="6.1.99-headless-v3", kernel_tag=b"V3")

            h = FakeDeviceHarness(base / "dev", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc1 = hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc1, 0)
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )

            boot_a_snap = h.part_map["boot_a"].read_bytes()
            boot_b_snap = h.part_map["boot_b"].read_bytes()
            vboot_a_snap = h.part_map["vendor_boot_a"].read_bytes()
            vboot_b_snap = h.part_map["vendor_boot_b"].read_bytes()
            bc_snap = h.bootctrl_file.read_bytes()

            # Second boot update BEFORE reboot MUST hard-fail for auto, inactive-ab, AND same-slot!
            for policy in ("auto", "inactive-ab", "same-slot"):
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                    rc2 = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v3), "--kernel-only", "--slot-policy", policy],
                        ctx=h.ctx,
                    )
                self.assertEqual(rc2, 1, f"policy={policy} must fail when slot switch is pending")
                self.assertIn("pending A/B slot switch", err_buf.getvalue())
                self.assertIn("rollback", err_buf.getvalue())
                self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_snap)
                self.assertEqual(h.part_map["boot_b"].read_bytes(), boot_b_snap)
                self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), vboot_a_snap)
                self.assertEqual(h.part_map["vendor_boot_b"].read_bytes(), vboot_b_snap)
                self.assertEqual(h.bootctrl_file.read_bytes(), bc_snap)
                self.assertFalse((h.modules / "6.1.99-headless-v3").exists())

            # After rollback, running slot and bootctrl active slot agree again -> update succeeds!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h.ctx), 0)
                self.assertEqual(hupd.main(["apply", "--boot-bundle", str(boot_v3), "--kernel-only"], ctx=h.ctx), 0)
            self.assertTrue((h.modules / "6.1.99-headless-v3" / "modules.dep").is_file())

    def test_same_slot_module_swap_enospc_restores_boot_partitions_and_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"NEW_SAME")
            boot_new = make_boot_bundle_tar(base / "new", kver="6.1.99-headless-v2", kernel_tag=b"NEW_V2")

            # Case 1: Same-kver _swap_modules_dir fails with ENOSPC after mutating modules dir ->
            # restores ALL flashed boot partitions AND restores /lib/modules/<running_kver>!
            h1 = FakeDeviceHarness(base / "h1", inactive_kind="android")
            orig_boot1 = h1.part_map["boot_a"].read_bytes()
            orig_vboot1 = h1.part_map["vendor_boot_a"].read_bytes()
            orig_dtbo1 = h1.part_map["dtbo_a"].read_bytes()

            def corrupt_modules_then_enospc(_staged, mod_root, kver):
                shutil.rmtree(mod_root / kver)
                (mod_root / kver).mkdir()
                (mod_root / kver / "partial.ko").write_bytes(b"BROKEN")
                raise OSError(errno.ENOSPC, "No space left on device")

            with mock.patch.object(hupd, "_swap_modules_dir", side_effect=corrupt_modules_then_enospc):
                err1 = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err1):
                    rc1 = hupd.main(
                        ["apply", "--boot-bundle", str(boot_same), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h1.ctx,
                    )
            self.assertEqual(rc1, 1)
            self.assertIn("auto-restored", err1.getvalue())
            self.assertEqual(h1.part_map["boot_a"].read_bytes(), orig_boot1)
            self.assertEqual(h1.part_map["vendor_boot_a"].read_bytes(), orig_vboot1)
            self.assertEqual(h1.part_map["dtbo_a"].read_bytes(), orig_dtbo1)
            self.assertEqual((h1.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h1.modules / "6.1.99-headless-v1" / "partial.ko").exists())

            # Case 2: Distinct-kver ENOSPC during copytree inside _swap_modules_dir -> restores active slot partitions!
            h2 = FakeDeviceHarness(base / "h2", inactive_kind="android")
            orig_boot2 = h2.part_map["boot_a"].read_bytes()
            orig_vboot2 = h2.part_map["vendor_boot_a"].read_bytes()

            def raise_enospc(_staged, _mod_root, _kver):
                raise OSError(errno.ENOSPC, "No space left on device")

            with mock.patch.object(hupd, "_swap_modules_dir", side_effect=raise_enospc):
                err2 = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err2):
                    rc2 = hupd.main(
                        ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h2.ctx,
                    )
            self.assertEqual(rc2, 1)
            self.assertIn("auto-restored", err2.getvalue())
            self.assertEqual(h2.part_map["boot_a"].read_bytes(), orig_boot2)
            self.assertEqual(h2.part_map["vendor_boot_a"].read_bytes(), orig_vboot2)
            self.assertFalse((h2.modules / "6.1.99-headless-v2").exists())

    def test_ab_rollback_preserves_successful_across_backends_and_restores_same_kver_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"V2")
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"SAME_AB")

            # (a) Pre-reboot rollback preserves successful=1 on running slot across devinfo, gpt-ab, and bcb!
            for backend in ("devinfo", "gpt-ab", "bcb"):
                h = FakeDeviceHarness(
                    base / f"rb-{backend}",
                    backend=backend,
                    inactive_kind="headless-phone",
                    vbmeta_inactive_flags=0x2,
                )
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only"], ctx=h.ctx), 0)
                st_pend = bootctrl.inspect(backend, device_path=h.bootctrl_file, require_blkdev=False)
                self.assertEqual(st_pend["active_slot"], 1, backend)
                self.assertTrue(st_pend["slots"]["a"]["successful"], backend)

                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(hupd.main(["rollback"], ctx=h.ctx), 0)
                st_rb = bootctrl.inspect(backend, device_path=h.bootctrl_file, require_blkdev=False)
                self.assertTrue(st_rb["valid"], backend)
                self.assertEqual(st_rb["active_slot"], 0, backend)
                self.assertTrue(st_rb["slots"]["a"]["active"], backend)
                self.assertTrue(st_rb["slots"]["a"]["successful"], backend)
                self.assertFalse(st_rb["slots"]["b"]["active"], backend)
                if backend == "devinfo":
                    self.assertEqual(st_rb["slots"]["a"]["tries_remaining"], 0)
                    with h.bootctrl_file.open("r+b") as fp, contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(bootctrl.mark_devinfo_fd(fp.fileno(), slot=0, inspect_only=False), 0)
                elif backend == "gpt-ab":
                    self.assertEqual(st_rb["slots"]["a"]["priority"], 3)
                    self.assertEqual(st_rb["slots"]["b"]["priority"], 2)
                    with h.bootctrl_file.open("r+b") as fp, contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(
                            bootctrl.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=4096),
                            0,
                        )
                else:
                    self.assertEqual(st_rb["slots"]["a"]["priority"], 15)
                    self.assertEqual(st_rb["slots"]["a"]["tries_remaining"], 0)
                    self.assertEqual(st_rb["slots"]["b"]["priority"], 14)
                    with h.bootctrl_file.open("r+b") as fp, contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(bootctrl.mark_bcb_fd(fp.fileno(), slot=0, inspect_only=False), 0)

                # Fallback check: when target slot has successful=0, preserve_target_successful falls back to tries=3, successful=0
                p_unok = base / f"unok-{backend}.img"
                if backend == "devinfo":
                    p_unok.write_bytes(make_devinfo_bytes(slot0=(1, 0), slot1=(3, bootctrl.DEVINFO_FLAG_ACTIVE)))
                elif backend == "gpt-ab":
                    p_unok.write_bytes(
                        make_gpt_disk(
                            boot_a_flags=2 | (1 << bootctrl.GPT_AB_TRIES_SHIFT),
                            boot_b_flags=3 | bootctrl.GPT_AB_FLAG_ACTIVE | (3 << bootctrl.GPT_AB_TRIES_SHIFT),
                        )
                    )
                else:
                    p_unok.write_bytes(make_bcb_disk(slot_suffix="_b", slot0=(14, 1, 0), slot1=(15, 3, 0)))
                ok_fb, msg_fb = bootctrl.set_active_slot(
                    "a",
                    tries=3,
                    backend=backend,
                    allow_bootloaders="bl-1",
                    bootloader="bl-1",
                    current_slot="b",
                    allow_unconfirmed_current=True,
                    preserve_target_successful=True,
                    device_path=p_unok,
                    require_blkdev=False,
                )
                self.assertTrue(ok_fb, msg_fb)
                st_fb = bootctrl.inspect(backend, device_path=p_unok, require_blkdev=False)
                self.assertEqual(st_fb["active_slot"], 0, backend)
                self.assertFalse(st_fb["slots"]["a"]["successful"], backend)
                self.assertEqual(st_fb["slots"]["a"]["tries_remaining"], 3, backend)

            # (b) Rolling back an --allow-same-kver inactive-ab update restores backed-up modules too!
            h_sk = FakeDeviceHarness(base / "sk-ab", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_apply = hupd.main(
                    [
                        "apply",
                        "--boot-bundle",
                        str(boot_same),
                        "--kernel-only",
                        "--slot-policy",
                        "inactive-ab",
                        "--allow-same-kver",
                    ],
                    ctx=h_sk.ctx,
                )
            self.assertEqual(rc_apply, 0)
            self.assertTrue((h_sk.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
            self.assertFalse((h_sk.modules / "6.1.99-headless-v1" / "orig.ko").exists())
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h_sk.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h_sk.ctx)
            self.assertEqual(rc_rb, 0)
            st_sk_rb = bootctrl.inspect("devinfo", device_path=h_sk.bootctrl_file, require_blkdev=False)
            self.assertEqual(st_sk_rb["active_slot"], 0)
            self.assertTrue(st_sk_rb["slots"]["a"]["successful"])
            self.assertEqual((h_sk.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h_sk.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").exists())

    def test_cleanup_preserves_modules_when_inactive_slot_unknown_or_no_kver(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 1. Inactive slot is 'unknown' -> skip ALL /lib/modules pruning!
            h_unk = FakeDeviceHarness(base / "unk", inactive_kind="unknown")
            fallback_dir = h_unk.modules / "6.1.99-fallback-slot"
            fallback_dir.mkdir(parents=True)
            (fallback_dir / "modules.dep").write_text("fb.ko:\n", encoding="utf-8")

            out_unk = io.StringIO()
            err_unk = io.StringIO()
            with contextlib.redirect_stdout(out_unk), contextlib.redirect_stderr(err_unk):
                self.assertEqual(hupd.main(["cleanup", "--json"], ctx=h_unk.ctx), 0)
            cl_unk = json.loads(out_unk.getvalue())
            self.assertEqual(cl_unk["pruned_modules"], [])
            self.assertIn("skipping /lib/modules pruning", err_unk.getvalue())
            self.assertTrue(fallback_dir.is_dir())

            # 2. Inactive slot is headless-phone with NO readable module kver -> skip ALL /lib/modules pruning!
            h_nok = FakeDeviceHarness(base / "nokver", inactive_kind="headless-phone")
            # Overwrite vendor_boot_b with a valid headless vendor_boot whose ramdisk has no lib/modules/<kver>/
            empty_cpio = build_cpio_newc([("etc/placeholder", 0o100644, b"ok\n", 1)])
            h_nok.part_map["vendor_boot_b"].write_bytes(
                build_vendor_boot(dlkm_payload=encode_lz4_legacy(empty_cpio))
            )
            sib_dir = h_nok.modules / "6.1.99-other-slot"
            sib_dir.mkdir(parents=True)
            (sib_dir / "modules.dep").write_text("other.ko:\n", encoding="utf-8")

            out_nok = io.StringIO()
            err_nok = io.StringIO()
            with contextlib.redirect_stdout(out_nok), contextlib.redirect_stderr(err_nok):
                self.assertEqual(hupd.main(["cleanup", "--json"], ctx=h_nok.ctx), 0)
            self.assertEqual(json.loads(out_nok.getvalue())["pruned_modules"], [])
            self.assertIn("skipping /lib/modules pruning", err_nok.getvalue())
            self.assertTrue(sib_dir.is_dir())

            # 3. Slot inspection raises error -> skip ALL /lib/modules pruning!
            with mock.patch.object(hupd, "inspect_slot_state", side_effect=OSError("simulated read error")):
                out_exc = io.StringIO()
                err_exc = io.StringIO()
                with contextlib.redirect_stdout(out_exc), contextlib.redirect_stderr(err_exc):
                    self.assertEqual(hupd.main(["cleanup", "--json"], ctx=h_nok.ctx), 0)
            self.assertEqual(json.loads(out_exc.getvalue())["pruned_modules"], [])
            self.assertTrue(sib_dir.is_dir())

            # 4. Positively classified 'android' inactive slot DOES prune unreferenced stale modules.
            h_and = FakeDeviceHarness(base / "and", inactive_kind="android")
            stale = h_and.modules / "6.1.99-stale"
            stale.mkdir(parents=True)
            (stale / "modules.dep").write_text("", encoding="utf-8")
            out_and = io.StringIO()
            with contextlib.redirect_stdout(out_and), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["cleanup", "--json"], ctx=h_and.ctx), 0)
            self.assertEqual(json.loads(out_and.getvalue())["pruned_modules"], ["6.1.99-stale"])
            self.assertFalse(stale.exists())

    def test_battery_missing_voltage_now_and_mid_backup_battery_drop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_tar = make_boot_bundle_tar(base / "b", kver="6.1.99-headless-v2")

            # (a) Present battery with missing voltage_now MUST fail closed unless --force-low-battery!
            h_novolt = FakeDeviceHarness(base / "novolt", battery_capacity=80, battery_voltage_uv=None, battery_present=1)
            bat = hupd.check_battery_gate(h_novolt.ctx)
            self.assertFalse(bat["ok"])
            self.assertIn("voltage_now", bat["reason"])

            err_nv = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_nv):
                rc_nv = hupd.main(["apply", "--boot-bundle", str(boot_tar), "--kernel-only"], ctx=h_novolt.ctx)
            self.assertEqual(rc_nv, 1)
            self.assertIn("voltage_now", err_nv.getvalue())

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_nv_force = hupd.main(
                    ["apply", "--boot-bundle", str(boot_tar), "--kernel-only", "--force-low-battery", "--dry-run"],
                    ctx=h_novolt.ctx,
                )
            self.assertEqual(rc_nv_force, 0)

            # (b) Battery dropping below 15% AFTER upfront preflight (during same-slot backup)
            # MUST abort BEFORE writing a single byte to any raw partition!
            h_drop = FakeDeviceHarness(base / "drop", inactive_kind="android", battery_capacity=65, battery_voltage_uv=3_850_000)
            orig_boot = h_drop.part_map["boot_a"].read_bytes()
            orig_vboot = h_drop.part_map["vendor_boot_a"].read_bytes()
            orig_dtbo = h_drop.part_map["dtbo_a"].read_bytes()
            real_backup = hupd.backup_partition_to_file

            def backup_then_drain_battery(part_path, dest_path, **kwargs):
                res = real_backup(part_path, dest_path, **kwargs)
                # Drop battery below 15% right as backup finishes!
                (h_drop.sysfs / "class" / "power_supply" / "battery" / "capacity").write_text("10\n", encoding="utf-8")
                return res

            with (
                mock.patch.object(hupd, "backup_partition_to_file", side_effect=backup_then_drain_battery),
                mock.patch.object(hupd, "write_partition_verified", wraps=hupd.write_partition_verified) as spy_write,
            ):
                err_drop = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_drop):
                    rc_drop = hupd.main(
                        ["apply", "--boot-bundle", str(boot_tar), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_drop.ctx,
                    )
            self.assertEqual(rc_drop, 1)
            self.assertIn("pre-flash", err_drop.getvalue())
            self.assertIn("below minimum 15%", err_drop.getvalue())
            spy_write.assert_not_called()
            self.assertEqual(h_drop.part_map["boot_a"].read_bytes(), orig_boot)
            self.assertEqual(h_drop.part_map["vendor_boot_a"].read_bytes(), orig_vboot)
            self.assertEqual(h_drop.part_map["dtbo_a"].read_bytes(), orig_dtbo)

    def test_https_redirect_handler_same_origin_vs_cross_origin_headers(self) -> None:
        handler = hupd._HttpsOnlyRedirectHandler()

        def _make_req() -> urllib.request.Request:
            req = urllib.request.Request(
                "https://api.github.com/repos/dbech/headless-phone/releases/latest",
                headers={
                    "Authorization": "Bearer super-secret-token",
                    "Proxy-Authorization": "Basic c2VjcmV0",
                    "Cookie": "session=abc123",
                    "User-Agent": "os-upgrade/1",
                },
            )
            req.add_unredirected_header("Authorization", "Bearer unredir-secret")
            req.add_unredirected_header("Cookie", "unredir=1")
            return req

        # 1. Same-origin redirects (including explicit default :443 / case-insensitive host) preserve Authorization!
        for same_url in (
            "https://api.github.com/repositories/12345/releases/latest",
            "https://API.GITHUB.COM:443/repositories/12345/releases/latest",
        ):
            r_same = handler.redirect_request(_make_req(), None, 302, "Found", {}, same_url)
            self.assertIsNotNone(r_same)
            assert r_same is not None
            hdr_lower = {k.lower(): v for k, v in r_same.headers.items()}
            self.assertEqual(hdr_lower.get("authorization"), "Bearer super-secret-token")

        # 2. Cross-origin redirects (different host OR different port) strip Authorization, Proxy-Authorization, Cookie!
        for cross_url in (
            "https://objects.githubusercontent.com/github-production-release-asset/foo.tar.zst",
            "https://api.github.com:8443/repositories/12345/releases/latest",
        ):
            r_cross = handler.redirect_request(_make_req(), None, 302, "Found", {}, cross_url)
            self.assertIsNotNone(r_cross)
            assert r_cross is not None
            for d in (r_cross.headers, r_cross.unredirected_hdrs):
                keys_lower = {k.lower() for k in d.keys()}
                self.assertNotIn("authorization", keys_lower)
                self.assertNotIn("proxy-authorization", keys_lower)
                self.assertNotIn("cookie", keys_lower)
            self.assertIn("User-agent", r_cross.headers)

        # 3. Non-HTTPS downgrade redirect is still refused!
        with self.assertRaises(hupd.UpdateError):
            handler.redirect_request(_make_req(), None, 302, "Found", {}, "http://api.github.com/downgrade")

    def test_interrupted_gpt_boundary_c_and_unresolved_bootctrl_hard_block_all_policies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"V2")
            boot_v3 = make_boot_bundle_tar(base / "v3", kver="6.1.99-headless-v3", kernel_tag=b"V3")

            # 1. GPT Boundary C failure (backup GPT committed + primary entry array written,
            #    primary GPT header write fails): inspect() MUST report active_slot=1 + needs_recovery=True,
            #    AND a second apply across auto / same-slot / inactive-ab MUST NOT touch slot A!
            h_gpt = FakeDeviceHarness(
                base / "gpt-bc",
                backend="gpt-ab",
                bootloader="qcom-bl-1.0",
                allow_bootloaders="qcom-bl-1.0",
                inactive_kind="headless-phone",
                vbmeta_inactive_flags=0x2,
            )
            real_write = bootctrl._write_and_verify_gpt_region

            def fail_primary_hdr(fd, offset, payload, what, label, **kwargs):
                if what == "primary GPT header":
                    return False, "simulated failure right before primary GPT header write"
                return real_write(fd, offset, payload, what, label, **kwargs)

            with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_primary_hdr):
                err1 = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err1):
                    rc1 = hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only"], ctx=h_gpt.ctx)
            self.assertEqual(rc1, 1)
            self.assertIn("primary GPT header", err1.getvalue())

            insp = bootctrl.inspect("gpt-ab", device_path=h_gpt.bootctrl_file, require_blkdev=False)
            self.assertEqual(insp["active_slot"], 1)
            self.assertTrue(insp["meta"].get("needs_recovery"))
            self.assertEqual(insp["meta"].get("interrupted_transition"), "set_active_slot")

            slot_a_boot_before = h_gpt.part_map["boot_a"].read_bytes()
            slot_a_vboot_before = h_gpt.part_map["vendor_boot_a"].read_bytes()
            slot_a_dtbo_before = h_gpt.part_map["dtbo_a"].read_bytes()
            gpt_before = h_gpt.bootctrl_file.read_bytes()

            for policy in ("auto", "same-slot", "inactive-ab"):
                err2 = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err2):
                    rc2 = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v3), "--kernel-only", "--slot-policy", policy],
                        ctx=h_gpt.ctx,
                    )
                self.assertEqual(rc2, 1, f"policy={policy} must hard-block on GPT Boundary C pending switch")
                self.assertIn("pending A/B slot switch", err2.getvalue())
                self.assertEqual(h_gpt.part_map["boot_a"].read_bytes(), slot_a_boot_before)
                self.assertEqual(h_gpt.part_map["vendor_boot_a"].read_bytes(), slot_a_vboot_before)
                self.assertEqual(h_gpt.part_map["dtbo_a"].read_bytes(), slot_a_dtbo_before)
                self.assertEqual(h_gpt.bootctrl_file.read_bytes(), gpt_before)

            # Rollback from Boundary C recovers both GPT copies and restores active_slot=0 (successful=1)!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_gpt.ctx), 0)
            post_rb = bootctrl.inspect("gpt-ab", device_path=h_gpt.bootctrl_file, require_blkdev=False)
            self.assertTrue(post_rb["valid"])
            self.assertEqual(post_rb["active_slot"], 0)
            self.assertTrue(post_rb["slots"]["a"]["successful"])

            # 2. Genuinely corrupt/unreadable configured bootctrl backend (!= none) MUST hard-block
            #    boot writes across ALL slot policies (auto, same-slot, inactive-ab)!
            for backend in ("devinfo", "gpt-ab", "bcb"):
                h_corrupt = FakeDeviceHarness(
                    base / f"corrupt-{backend}",
                    backend=backend,
                    inactive_kind="android",
                    vbmeta_inactive_flags=0x0,
                )
                h_corrupt.bootctrl_file.write_bytes(b"\xde\xad\xbe\xef" * 64)
                boot_a_orig = h_corrupt.part_map["boot_a"].read_bytes()
                for policy in ("auto", "same-slot", "inactive-ab"):
                    err_c = io.StringIO()
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_c):
                        rc_c = hupd.main(
                            ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", policy],
                            ctx=h_corrupt.ctx,
                        )
                    self.assertEqual(rc_c, 1, f"corrupt {backend} must hard-block policy={policy}")
                    self.assertIn("invalid or unresolved", err_c.getvalue())
                    self.assertEqual(h_corrupt.part_map["boot_a"].read_bytes(), boot_a_orig)

            # 3. BOOTCTRL_BACKEND=none (non-A/B or unverified devices like oriole) MUST still allow
            #    auto (falls back to same-slot) and explicit same-slot updates!
            h_none = FakeDeviceHarness(base / "bc-none-ok", backend="none", inactive_kind="android")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_none_auto = hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only"], ctx=h_none.ctx)
            self.assertEqual(rc_none_auto, 0)
            self.assertTrue((h_none.modules / "6.1.99-headless-v2" / "modules.dep").is_file())

            h_none_ss = FakeDeviceHarness(base / "bc-none-ss", backend="none", inactive_kind="android")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_none_ss = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"],
                    ctx=h_none_ss.ctx,
                )
            self.assertEqual(rc_none_ss, 0)

    def test_same_slot_keyboard_interrupt_restores_all_partitions_and_shields_signals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v1 = make_boot_bundle_tar(base / "v1", kver="6.1.99-headless-v1", kernel_tag=b"NEW_INT_V1")

            # Case 1: KeyboardInterrupt injected right after the first partition (boot_a) is written
            #         (as vendor_boot_a write begins) -> KeyboardInterrupt MUST propagate AND every
            #         boot partition MUST be restored byte-for-byte under the signal shield!
            h = FakeDeviceHarness(base / "kbint", inactive_kind="android")
            orig_boot = h.part_map["boot_a"].read_bytes()
            orig_vboot = h.part_map["vendor_boot_a"].read_bytes()
            orig_dtbo = h.part_map["dtbo_a"].read_bytes()

            boot_a_written = False

            def interrupt_after_first_partition(part_path: pathlib.Path, _off: int, _n: int) -> None:
                nonlocal boot_a_written
                if part_path == h.part_map["boot_a"]:
                    boot_a_written = True
                elif part_path == h.part_map["vendor_boot_a"] and boot_a_written:
                    raise KeyboardInterrupt("simulated Ctrl+C after boot_a")

            restore_sigint_handlers: list[object] = []
            real_write_part = hupd.write_partition_verified

            def spy_write_part(part_path, image_path, expected_sha256, **kwargs):
                if kwargs.get("scrub_tail") is False:
                    restore_sigint_handlers.append(signal.getsignal(signal.SIGINT))
                return real_write_part(part_path, image_path, expected_sha256, **kwargs)

            orig_sigint = signal.getsignal(signal.SIGINT)
            args = hupd.build_parser().parse_args(
                ["apply", "--boot-bundle", str(boot_v1), "--kernel-only", "--slot-policy", "same-slot"]
            )
            with (
                mock.patch.object(hupd, "write_partition_verified", side_effect=spy_write_part),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    hupd.cmd_apply(h.ctx, args, write_hook=interrupt_after_first_partition)

            self.assertTrue(boot_a_written)
            self.assertEqual(h.part_map["boot_a"].read_bytes(), orig_boot)
            self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), orig_vboot)
            self.assertEqual(h.part_map["dtbo_a"].read_bytes(), orig_dtbo)
            self.assertEqual((h.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            # Signal shield was active during restore and restored cleanly afterward!
            self.assertTrue(restore_sigint_handlers, "expected restore writes to run")
            if orig_sigint != signal.SIG_IGN:
                for handler in restore_sigint_handlers:
                    self.assertNotEqual(handler, orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)

            # Case 2: KeyboardInterrupt during module swap after ALL partitions were flashed ->
            #         KeyboardInterrupt propagates AND all partitions + running modules are restored!
            h2 = FakeDeviceHarness(base / "kbint-mod", inactive_kind="android")
            orig_boot2 = h2.part_map["boot_a"].read_bytes()
            orig_vboot2 = h2.part_map["vendor_boot_a"].read_bytes()
            orig_dtbo2 = h2.part_map["dtbo_a"].read_bytes()

            def interrupt_during_mod_swap(_staged, mod_root, kver):
                shutil.rmtree(mod_root / kver)
                (mod_root / kver).mkdir()
                (mod_root / kver / "half.ko").write_bytes(b"HALF")
                raise KeyboardInterrupt("simulated Ctrl+C during module swap")

            with (
                mock.patch.object(hupd, "_swap_modules_dir", side_effect=interrupt_during_mod_swap),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    hupd.cmd_apply(h2.ctx, args)

            self.assertEqual(h2.part_map["boot_a"].read_bytes(), orig_boot2)
            self.assertEqual(h2.part_map["vendor_boot_a"].read_bytes(), orig_vboot2)
            self.assertEqual(h2.part_map["dtbo_a"].read_bytes(), orig_dtbo2)
            self.assertEqual((h2.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h2.modules / "6.1.99-headless-v1" / "half.ko").exists())

    def test_same_slot_enospc_preserves_preexisting_fallback_new_kver_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"NEW_V2")

            # Pre-populate /lib/modules/6.1.99-headless-v2 (existing fallback slot's modules!)
            h = FakeDeviceHarness(base / "preexist-enospc", inactive_kind="android")
            pre_dir = h.modules / "6.1.99-headless-v2"
            pre_dir.mkdir(parents=True)
            (pre_dir / "modules.dep").write_text("fallback.ko:\n", encoding="utf-8")
            (pre_dir / "fallback.ko").write_bytes(b"FALLBACK_SLOT_MODULE_BYTES")

            orig_boot = h.part_map["boot_a"].read_bytes()
            orig_vboot = h.part_map["vendor_boot_a"].read_bytes()
            orig_dtbo = h.part_map["dtbo_a"].read_bytes()

            real_copytree = shutil.copytree

            def enospc_on_modules_stage(src, dst, *args, **kwargs):
                dst_path = pathlib.Path(dst)
                if dst_path.parent == h.modules:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_copytree(src, dst, *args, **kwargs)

            with mock.patch.object(hupd.shutil, "copytree", side_effect=enospc_on_modules_stage):
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                    rc = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h.ctx,
                    )
            self.assertEqual(rc, 1)
            self.assertIn("auto-restored", err_buf.getvalue())
            # All boot partitions restored byte-for-byte
            self.assertEqual(h.part_map["boot_a"].read_bytes(), orig_boot)
            self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), orig_vboot)
            self.assertEqual(h.part_map["dtbo_a"].read_bytes(), orig_dtbo)
            # Pre-existing /lib/modules/<new_kver> tree MUST STILL BE COMPLETELY INTACT!
            self.assertTrue(pre_dir.is_dir())
            self.assertEqual((pre_dir / "fallback.ko").read_bytes(), b"FALLBACK_SLOT_MODULE_BYTES")
            self.assertEqual((pre_dir / "modules.dep").read_text(encoding="utf-8"), "fallback.ko:\n")

            # Also verify if a failure mutated pre-existing /lib/modules/<new_kver>, recovery restores it!
            def mutate_preexisting_then_fail(_staged, mod_root, kver):
                (mod_root / kver / "fallback.ko").write_bytes(b"CORRUPTED")
                raise OSError(errno.ENOSPC, "No space left on device")

            with mock.patch.object(hupd, "_swap_modules_dir", side_effect=mutate_preexisting_then_fail):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc2 = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h.ctx,
                    )
            self.assertEqual(rc2, 1)
            self.assertEqual((pre_dir / "fallback.ko").read_bytes(), b"FALLBACK_SLOT_MODULE_BYTES")

    def test_rollback_observes_live_pending_slot_when_saving_last_update_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_ss = make_boot_bundle_tar(base / "ss", kver="6.1.99-headless-v1", kernel_tag=b"SAME_SLOT_V1")
            boot_ab = make_boot_bundle_tar(base / "ab", kver="6.1.99-headless-v2", kernel_tag=b"AB_V2")

            h = FakeDeviceHarness(base / "stale-last", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            # 1. Perform a prior successful same-slot update so a stale same-slot last-update.json exists!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_ss = hupd.main(
                    ["apply", "--boot-bundle", str(boot_ss), "--kernel-only", "--slot-policy", "same-slot"],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_ss, 0)
            stale_last = json.loads((h.state / "last-update.json").read_text(encoding="utf-8"))
            self.assertEqual(stale_last["slot_policy"], "same-slot")
            stale_ss_backup_id = stale_last["backup_id"]
            slot_a_after_ss_boot = h.part_map["boot_a"].read_bytes()
            slot_a_after_ss_vboot = h.part_map["vendor_boot_a"].read_bytes()

            # 2. Run an inactive-ab update where saving last-update.json fails AFTER set_active_slot() commits!
            with mock.patch.object(hupd, "_save_last_update_record", side_effect=OSError("simulated last-update write failure")):
                err_ab = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_ab):
                    rc_ab = hupd.main(["apply", "--boot-bundle", str(boot_ab), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc_ab, 1)
            self.assertIn("last-update.json", err_ab.getvalue())
            # Live bootctrl is now on pending slot B, while last-update.json is STILL stale same-slot!
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )
            self.assertEqual(
                json.loads((h.state / "last-update.json").read_text(encoding="utf-8"))["slot_policy"],
                "same-slot",
            )
            self.assertTrue((h.state / "pending-update.json").is_file())

            # Explicitly passing --backup <old-same-slot-id> while pending slot B is active MUST be refused!
            err_bad_bak = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_bad_bak):
                rc_bad_bak = hupd.main(["rollback", "--backup", stale_ss_backup_id], ctx=h.ctx)
            self.assertEqual(rc_bad_bak, 1)
            self.assertIn("pending A/B slot switch", err_bad_bak.getvalue())
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )

            # 3. Default `rollback` MUST observe live pending slot B, switch bootctrl back to A
            #    (preserving successful=1), NOT clobber slot A with stale same-slot backup, and clean up state!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 0)
            bc_after_rb = bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)
            self.assertTrue(bc_after_rb["valid"])
            self.assertEqual(bc_after_rb["active_slot"], 0)
            self.assertTrue(bc_after_rb["slots"]["a"]["successful"])
            self.assertEqual(h.part_map["boot_a"].read_bytes(), slot_a_after_ss_boot)
            self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), slot_a_after_ss_vboot)
            self.assertFalse((h.state / "pending-update.json").exists())
            updated_last = json.loads((h.state / "last-update.json").read_text(encoding="utf-8"))
            self.assertEqual(updated_last["slot_policy"], "inactive-ab")
            self.assertEqual(updated_last["status"], "rolled-back")

            # 4. Also verify rollback succeeds even when pending-update.json AND backup metadata are missing
            #    while last-update.json is stale same-slot and live bootctrl has pending slot B!
            h_nometa = FakeDeviceHarness(base / "nometa-pending", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        ["apply", "--boot-bundle", str(boot_ss), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_nometa.ctx,
                    ),
                    0,
                )
            ok_sw, msg_sw = bootctrl.set_active_slot(
                "b",
                tries=3,
                backend="devinfo",
                allow_bootloaders="slider-17.0-15681480",
                bootloader="slider-17.0-15681480",
                current_slot="a",
                device_path=h_nometa.bootctrl_file,
                require_blkdev=False,
            )
            self.assertTrue(ok_sw, msg_sw)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_nometa.ctx), 0)
            bc_nm = bootctrl.inspect("devinfo", device_path=h_nometa.bootctrl_file, require_blkdev=False)
            self.assertTrue(bc_nm["valid"])
            self.assertEqual(bc_nm["active_slot"], 0)
            self.assertTrue(bc_nm["slots"]["a"]["successful"])

    def test_inactive_ab_same_kver_failure_before_vs_after_commit_module_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"AB_SAME_KVER")

            # (a) Failure inside bootctrl.set_active_slot() BEFORE commit -> running slot A stays selected
            #     AND /lib/modules/<running_kver> MUST be restored to original modules!
            h_pre = FakeDeviceHarness(base / "pre-commit", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with mock.patch.object(
                hupd.bootctrl,
                "set_active_slot",
                return_value=(False, "simulated pre-commit bootctrl write error"),
            ):
                err_pre = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_pre):
                    rc_pre = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_pre.ctx,
                    )
            self.assertEqual(rc_pre, 1)
            self.assertIn("simulated pre-commit", err_pre.getvalue())
            st_pre = bootctrl.inspect("devinfo", device_path=h_pre.bootctrl_file, require_blkdev=False)
            self.assertEqual(st_pre["active_slot"], 0)
            self.assertEqual((h_pre.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h_pre.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").exists())
            self.assertFalse((h_pre.state / "pending-update.json").exists())

            # (a2) KeyboardInterrupt inside bootctrl.set_active_slot() BEFORE commit -> propagates AND restores modules!
            h_kbi = FakeDeviceHarness(base / "pre-kbi", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=KeyboardInterrupt("ctrl-c")):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(KeyboardInterrupt):
                        hupd.main(
                            [
                                "apply",
                                "--boot-bundle",
                                str(boot_same),
                                "--kernel-only",
                                "--slot-policy",
                                "inactive-ab",
                                "--allow-same-kver",
                            ],
                            ctx=h_kbi.ctx,
                        )
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h_kbi.bootctrl_file, require_blkdev=False)["active_slot"],
                0,
            )
            self.assertEqual((h_kbi.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h_kbi.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").exists())

            # (b) Failure AFTER commit (slot B already selected, e.g. saving last-update.json fails) ->
            #     NEW modules MUST stay in place for committed slot B, and subsequent rollback restores A + orig.ko!
            h_post = FakeDeviceHarness(base / "post-commit", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with mock.patch.object(hupd, "_save_last_update_record", side_effect=OSError("disk full after commit")):
                err_post = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_post):
                    rc_post = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_post.ctx,
                    )
            self.assertEqual(rc_post, 1)
            self.assertIn("keeping updated /lib/modules/6.1.99-headless-v1", err_post.getvalue())
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h_post.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )
            self.assertTrue((h_post.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())
            self.assertFalse((h_post.modules / "6.1.99-headless-v1" / "orig.ko").exists())

            # Subsequent rollback reverts slot B -> A AND restores original orig.ko!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_post.ctx), 0)
            st_post_rb = bootctrl.inspect("devinfo", device_path=h_post.bootctrl_file, require_blkdev=False)
            self.assertEqual(st_post_rb["active_slot"], 0)
            self.assertTrue(st_post_rb["slots"]["a"]["successful"])
            self.assertEqual((h_post.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h_post.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").exists())

    def test_partially_unreadable_android_boot_and_corrupt_init_boot_classifies_unknown_and_preserves_modules(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 1. Valid Android boot ramdisk + corrupt/unreadable init_boot ramdisk -> MUST be 'unknown', NOT 'android'!
            b_and = base / "boot_android.img"
            ib_corrupt = base / "init_boot_corrupt.img"
            ib_bad_gz = base / "init_boot_bad_gz.img"
            b_and.write_bytes(build_boot_v3_v4(ramdisk_payload=make_android_ramdisk(comp="lz4")))
            ib_corrupt.write_bytes(build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=b"CORRUPT_INIT_BOOT_DATA"))
            ib_bad_gz.write_bytes(
                build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=b"\x1f\x8b\x08\x00BROKEN_GZIP_STREAM")
            )

            cls_corrupt = bootimg.classify_slot(boot_path=b_and, init_boot_path=ib_corrupt)
            self.assertEqual(cls_corrupt["classification"], "unknown")
            self.assertEqual(cls_corrupt["init_kind"], "unreadable")
            self.assertIn("init_boot", cls_corrupt["reason"])

            cls_bad_gz = bootimg.classify_slot(boot_path=b_and, init_boot_path=ib_bad_gz)
            self.assertEqual(cls_bad_gz["classification"], "unknown")
            self.assertEqual(cls_bad_gz["init_kind"], "unreadable")

            # Reverse: corrupt boot ramdisk + valid Android init_boot ramdisk -> ALSO 'unknown'!
            b_corrupt_rd = base / "boot_corrupt_rd.img"
            ib_and = base / "init_boot_android.img"
            b_corrupt_rd.write_bytes(build_boot_v3_v4(ramdisk_payload=b"CORRUPT_BOOT_RAMDISK"))
            ib_and.write_bytes(build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=make_android_ramdisk(comp="lz4")))
            cls_rev = bootimg.classify_slot(boot_path=b_corrupt_rd, init_boot_path=ib_and)
            self.assertEqual(cls_rev["classification"], "unknown")

            # 2. Cleanup MUST preserve sibling /lib/modules/* directories when inactive slot has
            #    valid Android boot_b + unreadable/corrupt init_boot_b!
            h = FakeDeviceHarness(base / "partial-unreadable", inactive_kind="android", vbmeta_inactive_flags=0x2)
            ib_part = h.parts_dir / "init_boot_b.img"
            ib_buf = bytearray(128 * 1024)
            ib_raw = build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=b"CORRUPT_INIT_BOOT_DATA")
            ib_buf[: len(ib_raw)] = ib_raw
            ib_part.write_bytes(bytes(ib_buf))
            h.part_map["init_boot_b"] = ib_part

            sib_dir = h.modules / "6.1.99-fallback-sibling"
            sib_dir.mkdir(parents=True)
            (sib_dir / "modules.dep").write_text("sib.ko:\n", encoding="utf-8")
            (sib_dir / "sib.ko").write_bytes(b"SIBLING_MODULE")

            out_cl = io.StringIO()
            err_cl = io.StringIO()
            with contextlib.redirect_stdout(out_cl), contextlib.redirect_stderr(err_cl):
                rc_cl = hupd.main(["cleanup", "--json"], ctx=h.ctx)
            self.assertEqual(rc_cl, 0)
            cl = json.loads(out_cl.getvalue())
            self.assertEqual(cl["pruned_modules"], [])
            self.assertIn("skipping /lib/modules pruning", err_cl.getvalue())
            self.assertTrue(sib_dir.is_dir())
            self.assertEqual((sib_dir / "sib.ko").read_bytes(), b"SIBLING_MODULE")

            # inactive-ab without --allow-overwrite-android MUST also refuse this 'unknown' slot!
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2")
            err_ab = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_ab):
                rc_ab = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab"],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_ab, 1)
            self.assertIn("unknown", err_ab.getvalue())

    def test_failed_same_kver_ab_rollback_restores_selected_slot_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"SLOT_B_SAME")

            # 1. Perform --slot-policy inactive-ab --allow-same-kver (A -> B).
            h = FakeDeviceHarness(base / "rb-fail-same-kver", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_apply = hupd.main(
                    [
                        "apply",
                        "--boot-bundle",
                        str(boot_same),
                        "--kernel-only",
                        "--slot-policy",
                        "inactive-ab",
                        "--allow-same-kver",
                    ],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_apply, 0)
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )
            mod_dir = h.modules / "6.1.99-headless-v1"
            self.assertEqual((mod_dir / "bcmdhd4389.ko").read_bytes(), b"\x7fELFMOD_SLOT_B_SAME")
            self.assertFalse((mod_dir / "orig.ko").exists())

            # (a) Inject failure in bootctrl.set_active_slot() AFTER precheck (dry_run=True passes, dry_run=False fails) ->
            #     rollback MUST exit non-zero, B MUST remain selected, AND /lib/modules/<kver> MUST still have B's modules!
            real_set_active = hupd.bootctrl.set_active_slot
            calls_dry_flags: list[bool] = []

            def fail_after_precheck(*args, **kwargs):
                is_dry = bool(kwargs.get("dry_run", False))
                calls_dry_flags.append(is_dry)
                if is_dry:
                    return real_set_active(*args, **kwargs)
                return False, "simulated post-precheck bootctrl write failure"

            with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=fail_after_precheck):
                err_fail = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_fail):
                    rc_fail = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_fail, 1)
            self.assertEqual(calls_dry_flags, [True, False])
            self.assertIn("simulated post-precheck", err_fail.getvalue())
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )
            self.assertEqual((mod_dir / "bcmdhd4389.ko").read_bytes(), b"\x7fELFMOD_SLOT_B_SAME")
            self.assertFalse((mod_dir / "orig.ko").exists())
            self.assertEqual([p.name for p in h.modules.iterdir() if p.name.startswith(".headless-rollback-")], [])

            # (b) KeyboardInterrupt in bootctrl.set_active_slot() AFTER precheck -> propagates AND restores B's modules!
            def kbi_after_precheck(*args, **kwargs):
                if kwargs.get("dry_run", False):
                    return real_set_active(*args, **kwargs)
                raise KeyboardInterrupt("simulated ctrl-c during rollback slot switch")

            with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=kbi_after_precheck):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(KeyboardInterrupt):
                        hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )
            self.assertEqual((mod_dir / "bcmdhd4389.ko").read_bytes(), b"\x7fELFMOD_SLOT_B_SAME")
            self.assertFalse((mod_dir / "orig.ko").exists())
            self.assertEqual([p.name for p in h.modules.iterdir() if p.name.startswith(".headless-rollback-")], [])

            # (c) When set_active_slot() succeeds normally -> A is selected AND A's modules are restored!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_ok = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_ok, 0)
            st_ok = bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)
            self.assertTrue(st_ok["valid"])
            self.assertEqual(st_ok["active_slot"], 0)
            self.assertTrue(st_ok["slots"]["a"]["successful"])
            self.assertEqual((mod_dir / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((mod_dir / "bcmdhd4389.ko").exists())
            self.assertEqual([p.name for p in h.modules.iterdir() if p.name.startswith(".headless-rollback-")], [])

            # (d) Failure AFTER set_active_slot() already committed to A -> keeps A's restored modules!
            h_commit_err = FakeDeviceHarness(
                base / "rb-commit-then-err", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h_commit_err.ctx,
                    ),
                    0,
                )

            def commit_then_fail(*args, **kwargs):
                res = real_set_active(*args, **kwargs)
                if kwargs.get("dry_run", False):
                    return res
                return False, "simulated error after slot A already committed"

            with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=commit_then_fail):
                err_ce = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_ce):
                    rc_ce = hupd.main(["rollback"], ctx=h_commit_err.ctx)
            self.assertEqual(rc_ce, 1)
            self.assertIn("keeping restored /lib/modules/6.1.99-headless-v1", err_ce.getvalue())
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h_commit_err.bootctrl_file, require_blkdev=False)["active_slot"],
                0,
            )
            self.assertEqual((h_commit_err.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h_commit_err.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").exists())
            self.assertEqual(
                [p.name for p in h_commit_err.modules.iterdir() if p.name.startswith(".headless-rollback-")],
                [],
            )

    def test_post_reboot_rollback_reconciles_pending_update_over_stale_same_slot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_ss = make_boot_bundle_tar(base / "ss", kver="6.1.99-headless-v1", kernel_tag=b"SS_V1")
            boot_ab = make_boot_bundle_tar(base / "ab", kver="6.1.99-headless-v2", kernel_tag=b"AB_V2")

            # (a) Prior same-slot update on slot A writes last-update.json; later inactive-ab A -> B commits
            #     set_active_slot(b) then fails saving last-update.json (leaving pending-update.json).
            #     Device reboots into slot B (running_slot=b AND bootctrl active_slot=b).
            #     Default `rollback` MUST reconcile pending-update.json, switch B -> A (preserving successful=1),
            #     NOT apply stale same-slot backup, and clear pending-update.json!
            h = FakeDeviceHarness(base / "post-reboot-pending", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_ss = hupd.main(
                    ["apply", "--boot-bundle", str(boot_ss), "--kernel-only", "--slot-policy", "same-slot"],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_ss, 0)
            self.assertEqual(
                json.loads((h.state / "last-update.json").read_text(encoding="utf-8"))["slot_policy"],
                "same-slot",
            )
            slot_a_boot_after_ss = h.part_map["boot_a"].read_bytes()
            slot_a_vboot_after_ss = h.part_map["vendor_boot_a"].read_bytes()
            slot_a_dtbo_after_ss = h.part_map["dtbo_a"].read_bytes()

            with mock.patch.object(hupd, "_save_last_update_record", side_effect=OSError("disk full saving last-update")):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_ab = hupd.main(["apply", "--boot-bundle", str(boot_ab), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc_ab, 1)
            self.assertTrue((h.state / "pending-update.json").is_file())
            self.assertEqual(
                json.loads((h.state / "last-update.json").read_text(encoding="utf-8"))["slot_policy"],
                "same-slot",
            )
            self.assertEqual(
                bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"],
                1,
            )

            # Simulate reboot into slot B: running_slot=b AND bootctrl active_slot=b (they agree!).
            (h.proc / "cmdline").write_text(
                "quiet androidboot.slot_suffix=_b androidboot.bootloader=slider-17.0-15681480\n",
                encoding="utf-8",
            )
            h.ctx.running_kver = "6.1.99-headless-v2"

            err_rb = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_rb):
                rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 0, err_rb.getvalue())

            bc_after = bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)
            self.assertTrue(bc_after["valid"])
            self.assertEqual(bc_after["active_slot"], 0)
            self.assertTrue(bc_after["slots"]["a"]["active"])
            self.assertTrue(bc_after["slots"]["a"]["successful"])
            # Stale same-slot backup MUST NOT have overwritten slot A!
            self.assertEqual(h.part_map["boot_a"].read_bytes(), slot_a_boot_after_ss)
            self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), slot_a_vboot_after_ss)
            self.assertEqual(h.part_map["dtbo_a"].read_bytes(), slot_a_dtbo_after_ss)
            # pending-update.json reconciled & cleared; last-update.json updated to rolled-back inactive-ab!
            self.assertFalse((h.state / "pending-update.json").exists())
            last_after = json.loads((h.state / "last-update.json").read_text(encoding="utf-8"))
            self.assertEqual(last_after["slot_policy"], "inactive-ab")
            self.assertEqual(last_after["status"], "rolled-back")
            self.assertEqual(last_after["from_slot"], "a")
            self.assertEqual(last_after["to_slot"], "b")

            # (b) Stale uncommitted pending-update.json (to_slot=b while running_slot=a AND live_active=a)
            #     MUST be safely ignored/cleared so default rollback still executes valid same-slot last-update.json!
            h_stale = FakeDeviceHarness(base / "stale-uncommitted-pending", inactive_kind="android")
            orig_boot_a = h_stale.part_map["boot_a"].read_bytes()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        ["apply", "--boot-bundle", str(boot_ss), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_stale.ctx,
                    ),
                    0,
                )
            self.assertNotEqual(h_stale.part_map["boot_a"].read_bytes(), orig_boot_a)
            hupd._save_pending_update_record(
                h_stale.ctx,
                {
                    "schema_version": 1,
                    "backup_id": "20261205-000000-ab-a",
                    "slot_policy": "inactive-ab",
                    "status": "switching",
                    "from_slot": "a",
                    "to_slot": "b",
                    "previous_active_slot": "a",
                    "target_slot": "b",
                },
            )
            err_st = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_st):
                rc_st = hupd.main(["rollback"], ctx=h_stale.ctx)
            self.assertEqual(rc_st, 0, err_st.getvalue())
            self.assertIn("stale uncommitted pending-update.json", err_st.getvalue())
            self.assertFalse((h_stale.state / "pending-update.json").exists())
            self.assertEqual(h_stale.part_map["boot_a"].read_bytes(), orig_boot_a)

    def test_same_slot_rollback_enforces_unresolved_bootctrl_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_ss = make_boot_bundle_tar(base / "ss", kver="6.1.99-headless-v1", kernel_tag=b"SS_GATE")
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"AB_BC")

            # (a) With a prior same-slot backup and corrupt configured devinfo / gpt-ab / bcb bootctrl partition,
            #     rollback MUST fail closed BEFORE modifying ANY boot partition or modules!
            for backend in ("devinfo", "gpt-ab", "bcb"):
                h = FakeDeviceHarness(base / f"corrupt-rb-{backend}", backend=backend, inactive_kind="android")
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_ss = hupd.main(
                        ["apply", "--boot-bundle", str(boot_ss), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h.ctx,
                    )
                self.assertEqual(rc_ss, 0, backend)
                ss_bid = json.loads((h.state / "last-update.json").read_text(encoding="utf-8"))["backup_id"]
                boot_a_post = h.part_map["boot_a"].read_bytes()
                vboot_a_post = h.part_map["vendor_boot_a"].read_bytes()
                dtbo_a_post = h.part_map["dtbo_a"].read_bytes()

                # Corrupt configured bootctrl partition!
                h.bootctrl_file.write_bytes(b"\xde\xad\xbe\xef" * 64)

                for argv in (["rollback"], ["rollback", "--backup", ss_bid]):
                    err_c = io.StringIO()
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_c):
                        rc_c = hupd.main(argv, ctx=h.ctx)
                    self.assertEqual(rc_c, 1, f"{backend} {argv} must fail closed on corrupt bootctrl")
                    self.assertIn("invalid or unresolved", err_c.getvalue())
                    self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_post)
                    self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), vboot_a_post)
                    self.assertEqual(h.part_map["dtbo_a"].read_bytes(), dtbo_a_post)
                    self.assertTrue((h.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").is_file())

            # (b) BOOTCTRL_BACKEND=none same-slot rollback MUST still work normally!
            h_none = FakeDeviceHarness(base / "none-rb", backend="none", inactive_kind="android")
            orig_boot_none = h_none.part_map["boot_a"].read_bytes()
            orig_vboot_none = h_none.part_map["vendor_boot_a"].read_bytes()
            orig_dtbo_none = h_none.part_map["dtbo_a"].read_bytes()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        ["apply", "--boot-bundle", str(boot_ss), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_none.ctx,
                    ),
                    0,
                )
            self.assertNotEqual(h_none.part_map["boot_a"].read_bytes(), orig_boot_none)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_none.ctx), 0)
            self.assertEqual(h_none.part_map["boot_a"].read_bytes(), orig_boot_none)
            self.assertEqual(h_none.part_map["vendor_boot_a"].read_bytes(), orig_vboot_none)
            self.assertEqual(h_none.part_map["dtbo_a"].read_bytes(), orig_dtbo_none)
            self.assertEqual((h_none.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")

            # (c) Recoverable GPT Boundary C rollback MUST still work cleanly!
            h_bc = FakeDeviceHarness(
                base / "gpt-bc-rb-ok",
                backend="gpt-ab",
                bootloader="qcom-bl-1.0",
                allow_bootloaders="qcom-bl-1.0",
                inactive_kind="headless-phone",
                vbmeta_inactive_flags=0x2,
            )
            real_write = bootctrl._write_and_verify_gpt_region

            def fail_pri_hdr(fd, offset, payload, what, label, **kwargs):
                if what == "primary GPT header":
                    return False, "simulated Boundary C failure"
                return real_write(fd, offset, payload, what, label, **kwargs)

            with mock.patch.object(bootctrl, "_write_and_verify_gpt_region", side_effect=fail_pri_hdr):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only"], ctx=h_bc.ctx), 1)
            insp_bc = bootctrl.inspect("gpt-ab", device_path=h_bc.bootctrl_file, require_blkdev=False)
            self.assertFalse(insp_bc["valid"])
            self.assertEqual(insp_bc["active_slot"], 1)
            self.assertTrue(insp_bc["meta"].get("needs_recovery"))

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_bc.ctx), 0)
            st_bc_after = bootctrl.inspect("gpt-ab", device_path=h_bc.bootctrl_file, require_blkdev=False)
            self.assertTrue(st_bc_after["valid"])
            self.assertEqual(st_bc_after["active_slot"], 0)
            self.assertTrue(st_bc_after["slots"]["a"]["successful"])


# ---------------------------------------------------------------------------
# 4. System Overlay Tests (Allowlist/Denylist, Atomic Replace, 3-Way Conffiles, Orphans, Services)
# ---------------------------------------------------------------------------


class TestHeadlessUpdateSystemOverlay(unittest.TestCase):
    def test_arch_connections_desktop_and_service_protection(self) -> None:
        for path in (
            "/etc/NetworkManager/system-connections/wlan0.nmconnection",
            "/etc/sddm.conf.d/autologin.conf",
            "/etc/systemd/system/kde-desktop-setup.service",
            "/etc/headless-phone/distro",
        ):
            allowed, reason = hupd.validate_managed_path(path)
            self.assertFalse(allowed)
            self.assertIn("denylist", reason)
        for unit in ("NetworkManager.service", "sshd.service"):
            self.assertIn(unit, hupd.NEVER_RESTART_SERVICES)

    def test_arch_release_discovery_status_and_cross_distro_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "node")
            marker = h.root / "etc/headless-phone/distro"
            names = ["headless-phone-system-raven.tar.zst", "headless-phone-system-raven-arch.tar.zst"]
            release = {"tag_name": "v2", "assets": [{"name": n} for n in names]}
            for distro, name in zip(("debian", "arch"), names):
                if distro == "arch":
                    marker.write_text("arch\n")
                self.assertEqual(hupd.collect_status(h.ctx)["distro"], distro)
                with mock.patch.object(hupd, "fetch_github_release", return_value=release), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(hupd.main(["check", "--json"], ctx=h.ctx), 0)
                self.assertEqual(json.loads(output.getvalue())["assets"]["system_bundle"], name)

            make_system_bundle_tar(base, files={"/usr/local/bin/probe": (b"ok", "0755")})
            tree = base / "sys-stage-v0.2.0"
            # Legacy schema-1 bundles without a distro marker are Debian.
            with self.assertRaisesRegex(hupd.UpdateError, "distro mismatch"):
                hupd.validate_system_bundle_dir(tree, installed_device="raven", ctx=h.ctx)
            manifest = tree / "system-manifest.json"
            doc = json.loads(manifest.read_text())
            # Arch requires schema_version=2 so legacy Debian updaters (schema 1 only) fail closed.
            doc["distro"] = "arch"
            manifest.write_text(json.dumps(doc))
            with self.assertRaisesRegex(hupd.UpdateError, "schema_version=1.*expected 2"):
                hupd.validate_system_bundle_dir(tree, installed_device="raven", ctx=h.ctx)
            doc["schema_version"] = 2
            manifest.write_text(json.dumps(doc))
            bundle = hupd.validate_system_bundle_dir(tree, installed_device="raven", ctx=h.ctx)
            self.assertEqual(bundle["distro"], "arch")
            self.assertEqual(bundle["schema_version"], 2)
            # Debian rejects Arch schema-2 bundles (distro mismatch) and Debian schema-2 bundles.
            marker.write_text("debian\n")
            with self.assertRaisesRegex(hupd.UpdateError, "distro mismatch"):
                hupd.validate_system_bundle_dir(tree, installed_device="raven", ctx=h.ctx)
            doc["distro"] = "debian"
            manifest.write_text(json.dumps(doc))
            with self.assertRaisesRegex(hupd.UpdateError, "schema_version=2.*expected 1"):
                hupd.validate_system_bundle_dir(tree, installed_device="raven", ctx=h.ctx)
            # Schema-2 manifest omitting distro also fails closed on both Debian and Arch.
            doc.pop("distro")
            manifest.write_text(json.dumps(doc))
            with self.assertRaisesRegex(hupd.UpdateError, "schema_version=2.*expected 1"):
                hupd.validate_system_bundle_dir(tree, installed_device="raven", ctx=h.ctx)
            marker.write_text("arch\n")
            with self.assertRaisesRegex(hupd.UpdateError, "distro mismatch"):
                hupd.validate_system_bundle_dir(tree, installed_device="raven", ctx=h.ctx)
            marker.write_text("unknown\n")
            with self.assertRaisesRegex(hupd.UpdateError, "unsupported distro"):
                hupd.read_distro(h.ctx)

    def test_allowlist_denylist_path_traversal_and_symlink_escape_rejection(self) -> None:
        denied_paths = [
            "/home/pixel/.bashrc",
            "/root/.ssh/authorized_keys",
            "/var/lib/docker/volumes/data",
            "/etc/netplan/50-cloud-init.yaml",
            "/etc/ssh/ssh_host_ed25519_key",
            "/etc/hostname",
            "/etc/hosts",
            "/etc/machine-id",
            "/etc/headless-phone/charge-limit.conf",
            "/etc/headless-phone/brownout-guard.conf",
            "/etc/headless-phone/display.conf",
            "/etc/headless-phone/update.conf",
            "/etc/systemd/system/frigate-camera.service",
            "/etc/systemd/system/headless-frigate-bridge.service",
            "/usr/bin/python3",
            "/usr/local/bin/../../etc/passwd",
            "relative/path.py",
        ]
        for bad in denied_paths:
            ok, _ = hupd.validate_managed_path(bad)
            self.assertFalse(ok, f"expected rejection for {bad!r}")

        allowed_paths = [
            "/usr/local/bin/tpu-ctl",
            "/usr/local/sbin/os-upgrade",
            "/usr/local/lib/headless_bootctrl.py",
            "/usr/local/lib/headless-tpu/headless-tpu-worker",
            "/etc/headless-phone/device.conf",
            "/etc/systemd/system/charge-limit.service",
            "/etc/sysctl.d/90-headless-phone.conf",
            "/etc/udev/rules.d/90-headless-usb-role.rules",
        ]
        for good in allowed_paths:
            ok, reason = hupd.validate_managed_path(good)
            self.assertTrue(ok, f"unexpectedly rejected {good!r}: {reason}")

        # Symlink parent escape on live filesystem MUST be rejected!
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "sym")
            evil_dir = h.root / "root_secret"
            evil_dir.mkdir(parents=True)
            target_dir = h.root / "etc" / "sysctl.d"
            os.symlink(evil_dir, target_dir)
            sys_tar = make_system_bundle_tar(
                base,
                files={"/etc/sysctl.d/90-headless-phone.conf": (b"net.ipv4.ip_forward = 1\n", "0644")},
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--system-bundle", str(sys_tar), "--system-only"], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("symlink parent directory", err.getvalue())
            self.assertFalse((evil_dir / "90-headless-phone.conf").exists())

    def test_atomic_replace_3way_conffile_orphan_cleanup_and_service_delta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "sys")

            # Apply v1
            tar_v1 = make_system_bundle_tar(
                base / "v1",
                version="v1.0.0",
                files={
                    "/usr/local/bin/headless-tool.py": (b"#!/usr/bin/env python3\n# v1\n", "0755"),
                    "/usr/local/bin/headless-old.py": (b"#!/usr/bin/env python3\n# deprecated\n", "0755"),
                    "/etc/sysctl.d/90-headless-phone.conf": (b"net.ipv4.ping_group_range = 0 1000\n", "0644"),
                    "/etc/headless-phone/vendor.conf": (b"WIFI_MODULE=bcmdhd4389\n", "0644"),
                    "/etc/udev/rules.d/90-old-unmodified.rules": (b"# old default\n", "0644"),
                    "/etc/udev/rules.d/90-old-edited.rules": (b"# old default\n", "0644"),
                    "/etc/systemd/system/charge-limit.service": (b"[Unit]\nDescription=v1\n", "0644"),
                },
                symlinks={"/usr/local/bin/cloud-init": "/usr/local/sbin/cloud-init-lite"},
                default_enabled_services=["charge-limit.service"],
                live_restart_services=["charge-limit.service"],
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_v1), "--system-only"], ctx=h.ctx), 0)

            tool_p = h.root / "usr" / "local" / "bin" / "headless-tool.py"
            sysctl_p = h.root / "etc" / "sysctl.d" / "90-headless-phone.conf"
            vendor_p = h.root / "etc" / "headless-phone" / "vendor.conf"
            old_edited_p = h.root / "etc" / "udev" / "rules.d" / "90-old-edited.rules"
            old_unmod_p = h.root / "etc" / "udev" / "rules.d" / "90-old-unmodified.rules"
            old_bin_p = h.root / "usr" / "local" / "bin" / "headless-old.py"

            self.assertEqual(tool_p.read_bytes(), b"#!/usr/bin/env python3\n# v1\n")
            self.assertTrue((h.root / "usr" / "local" / "bin" / "cloud-init").is_symlink())
            self.assertIn(["systemctl", "enable", "charge-limit.service"], h.commands)

            # Simulate user editing sysctl + 90-old-edited.rules, and disabling charge-limit.service!
            sysctl_p.write_bytes(b"# USER CUSTOM\nnet.ipv4.ping_group_range = 0 2147483647\n")
            old_edited_p.write_bytes(b"# USER CUSTOM RULE\n")
            h.commands.clear()

            # Verify ETXTBSY-safe atomic same-dir temp -> os.replace (and live open-inode safety on POSIX).
            orig_ino = tool_p.stat().st_ino
            open_fh = tool_p.open("rb") if os.name == "posix" else None
            replaced_pairs: list[tuple[pathlib.Path, pathlib.Path]] = []
            real_replace = os.replace

            def spy_replace(src, dst):
                replaced_pairs.append((pathlib.Path(src), pathlib.Path(dst)))
                return real_replace(src, dst)

            try:
                tar_v2 = make_system_bundle_tar(
                    base / "v2",
                    version="v2.0.0",
                    files={
                        "/usr/local/bin/headless-tool.py": (b"#!/usr/bin/env python3\n# v2\n", "0755"),
                        "/etc/sysctl.d/90-headless-phone.conf": (b"net.ipv4.ping_group_range = 0 999999\n", "0644"),
                        "/etc/headless-phone/vendor.conf": (b"WIFI_MODULE=bcmdhd4389\nVENDOR_MODULES=aoc_core\n", "0644"),
                        "/etc/systemd/system/charge-limit.service": (b"[Unit]\nDescription=v2\n", "0644"),
                        "/etc/systemd/system/headless-new.service": (b"[Unit]\nDescription=new\n", "0644"),
                    },
                    symlinks={"/usr/local/bin/cloud-init": "/usr/local/sbin/cloud-init-lite"},
                    default_enabled_services=["charge-limit.service", "headless-new.service"],
                    live_restart_services=[
                        "charge-limit.service",
                        "ssh.service",
                        "systemd-networkd.service",
                        "usb-role.service",
                        "mount-vendor.service",
                    ],
                )
                with (
                    mock.patch.object(hupd.os, "replace", side_effect=spy_replace),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_v2), "--system-only"], ctx=h.ctx), 0)
                if open_fh is not None:
                    # Old handle still sees v1 bytes while new path has v2 bytes on a new inode!
                    self.assertEqual(open_fh.read(), b"#!/usr/bin/env python3\n# v1\n")
            finally:
                if open_fh is not None:
                    open_fh.close()

            self.assertTrue(
                any(src.parent == tool_p.parent and src.name.startswith(".os-upgrade.") and dst == tool_p for src, dst in replaced_pairs),
                f"expected same-dir atomic os.replace for {tool_p}, saw {replaced_pairs}",
            )

            self.assertEqual(tool_p.read_bytes(), b"#!/usr/bin/env python3\n# v2\n")
            if os.name == "posix":
                self.assertNotEqual(tool_p.stat().st_ino, orig_ino)

            # 3-way conffile check:
            # - unmodified vendor.conf updated in-place
            self.assertIn(b"VENDOR_MODULES=aoc_core", vendor_p.read_bytes())
            # - user-modified sysctl preserved untouched, new default written to .headless-new
            self.assertIn(b"# USER CUSTOM", sysctl_p.read_bytes())
            sidecar_p = h.root / "etc" / "sysctl.d" / "90-headless-phone.conf.headless-new"
            self.assertTrue(sidecar_p.is_file())
            self.assertEqual(sidecar_p.read_bytes(), b"net.ipv4.ping_group_range = 0 999999\n")

            # Safe orphan cleanup check:
            self.assertFalse(old_bin_p.exists())
            self.assertFalse(old_unmod_p.exists())
            self.assertTrue(old_edited_p.is_file())
            self.assertEqual(old_edited_p.read_bytes(), b"# USER CUSTOM RULE\n")

            # Service management check:
            self.assertIn(["systemctl", "daemon-reload"], h.commands)
            # Only newly introduced unit enabled; existing unit NOT re-enabled!
            self.assertIn(["systemctl", "enable", "headless-new.service"], h.commands)
            self.assertNotIn(["systemctl", "enable", "charge-limit.service"], h.commands)
            # Safe active service restarted; dangerous services NEVER restarted!
            self.assertIn(["systemctl", "restart", "charge-limit.service"], h.commands)
            for forbidden in ("ssh.service", "systemd-networkd.service", "usb-role.service", "mount-vendor.service"):
                self.assertNotIn(["systemctl", "restart", forbidden], h.commands)

            # --overwrite-configs overrides user-modified conffile, and --no-restart suppresses restarts
            h.commands.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                rc_ov = hupd.main(
                    ["apply", "--system-bundle", str(tar_v2), "--system-only", "--overwrite-configs", "--no-restart"],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_ov, 0)
            self.assertEqual(sysctl_p.read_bytes(), b"net.ipv4.ping_group_range = 0 999999\n")
            self.assertFalse(any(cmd[:2] == ["systemctl", "restart"] for cmd in h.commands))

    def test_extract_reads_the_archive_to_its_end(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            ti = tarfile.TarInfo(name="file")
            ti.size = 4
            tf.addfile(ti, io.BytesIO(b"data"))
        # More padding than a pipe holds, so zstd is still writing when tarfile is done.
        raw = buf.getvalue() + bytes(1 << 20)
        ctx = mock.Mock(zstd_cmd=_test_zstd_cmd())
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            archive = base / "padded.tar.zst"
            if HAS_REAL_ZSTD:
                subprocess.run(["zstd", "-q", "--check", "-o", str(archive)], input=raw, check=True)
            else:
                archive.write_bytes(zlib.compress(raw))
            self.assertEqual(hupd.extract_tar_zst(archive, base / "ok", ctx), ["file"])
            self.assertEqual((base / "ok" / "file").read_bytes(), b"data")

            with self.assertRaisesRegex(hupd.UpdateError, "exceeded extraction size limit"):
                hupd.extract_tar_zst(archive, base / "limit", ctx, max_total_bytes=64 * 1024)

            # The checksum is the last thing in the file.
            damaged = bytearray(archive.read_bytes())
            damaged[-1] ^= 0xFF
            archive.write_bytes(damaged)
            # The zlib fallback checks the entire input before emitting any tar data.
            expected = r"zstd decompression failed .*rc=1" if HAS_REAL_ZSTD else r"failed to unpack padded\.tar\.zst:"
            with self.assertRaisesRegex(hupd.UpdateError, expected):
                hupd.extract_tar_zst(archive, base / "damaged", ctx)

    def test_bundle_dir_checksums_dry_run_oversize_and_tar_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            bdir = base / "bundles"
            bdir.mkdir()
            boot_tar = make_boot_bundle_tar(bdir, device="raven", kver="6.1.99-headless-v2")
            sys_tar = make_system_bundle_tar(
                bdir,
                device="raven",
                version="v0.3.0",
                files={"/usr/local/bin/headless-combo.py": (b"#!/usr/bin/env python3\n", "0755")},
            )

            # 1. --require-checksums fails when SHA256SUMS.txt is absent
            h = FakeDeviceHarness(base / "combo", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--bundle-dir", str(bdir), "--require-checksums"], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("SHA256SUMS.txt", err.getvalue())

            # 2. Bad outer SHA256SUMS.txt fails closed
            (bdir / "SHA256SUMS.txt").write_text(
                f"{'0' * 64}  {boot_tar.name}\n{hashlib.sha256(sys_tar.read_bytes()).hexdigest()}  {sys_tar.name}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc_bad = hupd.main(["apply", "--bundle-dir", str(bdir)], ctx=h.ctx)
            self.assertEqual(rc_bad, 1)
            self.assertIn("outer SHA-256 mismatch", err.getvalue())

            # 3. Valid outer SHA256SUMS.txt + --dry-run makes ZERO mutations!
            (bdir / "SHA256SUMS.txt").write_text(
                f"{hashlib.sha256(boot_tar.read_bytes()).hexdigest()}  {boot_tar.name}\n"
                f"{hashlib.sha256(sys_tar.read_bytes()).hexdigest()}  {sys_tar.name}\n",
                encoding="utf-8",
            )
            boot_b_before = h.part_map["boot_b"].read_bytes()
            devinfo_before = h.bootctrl_file.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()):
                rc_dry = hupd.main(["apply", "--bundle-dir", str(bdir), "--require-checksums", "--dry-run"], ctx=h.ctx)
            self.assertEqual(rc_dry, 0)
            self.assertEqual(h.part_map["boot_b"].read_bytes(), boot_b_before)
            self.assertEqual(h.bootctrl_file.read_bytes(), devinfo_before)
            self.assertFalse((h.root / "usr" / "local" / "bin" / "headless-combo.py").exists())
            self.assertFalse((h.modules / "6.1.99-headless-v2").exists())

            # 4. Live combined --bundle-dir apply updates both boot (inactive-ab) and system overlay!
            with contextlib.redirect_stdout(io.StringIO()):
                rc_ok = hupd.main(["apply", "--bundle-dir", str(bdir), "--require-checksums"], ctx=h.ctx)
            self.assertEqual(rc_ok, 0)
            self.assertTrue((h.root / "usr" / "local" / "bin" / "headless-combo.py").is_file())
            self.assertTrue((h.modules / "6.1.99-headless-v2" / "modules.dep").is_file())
            self.assertEqual(bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"], 1)

            # 5. Oversized boot image rejected before any write
            h_tiny = FakeDeviceHarness(base / "tiny", inactive_kind="android")
            h_tiny.part_map["boot_a"].write_bytes(b"\x00" * 4096)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc_tiny = hupd.main(["apply", "--boot-bundle", str(boot_tar), "--kernel-only"], ctx=h_tiny.ctx)
            self.assertEqual(rc_tiny, 1)
            self.assertIn("exceeds target partition", err.getvalue())

            # 6. Tar archive path traversal (`../escape.txt`) rejected during extraction
            evil_tar_buf = io.BytesIO()
            with tarfile.open(fileobj=evil_tar_buf, mode="w") as tf:
                ti = tarfile.TarInfo(name="../escape.txt")
                ti.size = 4
                tf.addfile(ti, io.BytesIO(b"EVIL"))
            evil_zst = base / "evil.tar.zst"
            if HAS_REAL_ZSTD:
                subprocess.run(["zstd", "-q", "-f", "-o", str(evil_zst)], input=evil_tar_buf.getvalue(), check=True)
            else:
                evil_zst.write_bytes(zlib.compress(evil_tar_buf.getvalue()))
            with self.assertRaises(hupd.UpdateError) as cm_ev:
                hupd.extract_tar_zst(evil_zst, base / "extract_out", h.ctx)
            self.assertIn("path traversal", str(cm_ev.exception))

    @unittest.skipUnless(HAS_REAL_ZSTD, "zstd CLI required for build_system_bundle end-to-end test")
    def test_build_system_bundle_end_to_end_apply_and_respect_user_disable(self) -> None:
        from rootfs import build_system_bundle as bsb

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            conf_stage = base / "conf"
            conf_stage.mkdir()
            (conf_stage / "device").write_text("raven\n", encoding="utf-8", newline="\n")
            (conf_stage / "device.conf").write_text("DEVICE_CODENAME=raven\n", encoding="utf-8", newline="\n")
            (conf_stage / "bootctrl.conf").write_text("BOOTCTRL_BACKEND=devinfo\n", encoding="utf-8", newline="\n")
            (conf_stage / "vendor.conf").write_text("WIFI_MODULE=bcmdhd4389\n", encoding="utf-8", newline="\n")
            (conf_stage / "90-headless-vendor-fw.conf").write_text("blacklist bcmdhd4389\n", encoding="utf-8", newline="\n")

            out_tar = base / "headless-phone-system-raven.tar.zst"
            out_manifest = base / "installed-system-manifest.json"
            manifest = bsb.build_system_bundle(
                device="raven",
                version="v0.9.0-test",
                git_sha="deadbeef1234",
                overlay_dir=REPO_ROOT / "rootfs" / "overlay",
                conf_stage=conf_stage,
                output_tar=out_tar,
                output_manifest=out_manifest,
            )
            self.assertEqual(manifest["schema_version"], 1)
            self.assertTrue(out_tar.is_file())
            self.assertTrue(out_manifest.is_file())

            # First apply on a legacy node without brownout-guard.service or apt-repo-sync.service:
            # enables AND starts both services immediately under unmodified SYSTEM_ALLOWLIST_PREFIXES!
            h = FakeDeviceHarness(base / "node", inactive_kind="android")
            h.active_services.discard("brownout-guard.service")
            h.active_services.discard("apt-repo-sync.service")
            with contextlib.redirect_stdout(io.StringIO()):
                rc1 = hupd.main(["apply", "--system-bundle", str(out_tar), "--system-only"], ctx=h.ctx)
            self.assertEqual(rc1, 0)
            self.assertIn(["systemctl", "enable", "brownout-guard.service"], h.commands)
            self.assertIn(["systemctl", "restart", "brownout-guard.service"], h.commands)
            self.assertIn(["systemctl", "enable", "apt-repo-sync.service"], h.commands)
            self.assertIn(["systemctl", "restart", "apt-repo-sync.service"], h.commands)
            self.assertTrue((h.root / "usr" / "local" / "sbin" / "os-upgrade").is_file())
            self.assertTrue((h.root / "usr" / "local" / "sbin" / "brownout-guard").is_file())
            self.assertTrue((h.root / "usr" / "local" / "sbin" / "apt-repo-sync").is_file())
            self.assertTrue((h.root / "etc" / "headless-phone" / "apt" / "headless-phone.asc").is_file())
            self.assertTrue((h.root / "etc" / "headless-phone" / "apt" / "headless-phone.sources").is_file())
            self.assertTrue((h.root / "etc" / "headless-phone" / "apt" / "90-headless-phone").is_file())

            # Second apply after user disables & stops both services:
            # must NOT re-enable or restart them!
            h.commands.clear()
            h.active_services.discard("brownout-guard.service")
            h.active_services.discard("apt-repo-sync.service")
            with contextlib.redirect_stdout(io.StringIO()):
                rc2 = hupd.main(["apply", "--system-bundle", str(out_tar), "--system-only"], ctx=h.ctx)
            self.assertEqual(rc2, 0)
            self.assertNotIn(["systemctl", "enable", "brownout-guard.service"], h.commands)
            self.assertNotIn(["systemctl", "restart", "brownout-guard.service"], h.commands)
            self.assertNotIn(["systemctl", "enable", "apt-repo-sync.service"], h.commands)
            self.assertNotIn(["systemctl", "restart", "apt-repo-sync.service"], h.commands)

    def test_overlay_tree_respects_deployed_ota_allowlist_and_apt_staging(self) -> None:
        from rootfs import build_system_bundle as bsb

        overlay_dir = REPO_ROOT / "rootfs" / "overlay"
        staged_paths = []
        for src in sorted(overlay_dir.rglob("*")):
            if src.is_dir() or "__pycache__" in src.parts or src.suffix == ".pyc":
                continue
            abs_path = "/" + "/".join(src.relative_to(overlay_dir).parts)
            staged_paths.append(abs_path)
            ok, reason = hupd.validate_managed_path(abs_path)
            self.assertTrue(ok, f"overlay path {abs_path} rejected by deployed OTA allowlist: {reason}")

        self.assertIn("/etc/headless-phone/apt/headless-phone.asc", staged_paths)
        self.assertIn("/etc/headless-phone/apt/headless-phone.sources", staged_paths)
        self.assertIn("/etc/headless-phone/apt/90-headless-phone", staged_paths)
        self.assertIn("/usr/local/sbin/apt-repo-sync", staged_paths)
        self.assertIn("/etc/systemd/system/apt-repo-sync.service", staged_paths)
        self.assertIn("apt-repo-sync.service", bsb.DEFAULT_ENABLED_SERVICES)
        self.assertIn("apt-repo-sync.service", bsb.DEFAULT_LIVE_RESTART_SERVICES)

    def test_systemd_mask_preservation_disabled_units_and_protected_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "masks")

            systemd_dir = h.root / "etc" / "systemd" / "system"
            systemd_dir.mkdir(parents=True, exist_ok=True)

            # 1. User-created systemd mask (/dev/null symlink)
            mask_path = systemd_dir / "headless-masked.service"
            os.symlink("/dev/null", mask_path)

            # 2. On-disk symlink alias pointing to ssh.service
            alias_path = systemd_dir / "remote-shell-alias.service"
            os.symlink("ssh.service", alias_path)

            # Configure systemctl stub states:
            h.active_services.update(
                {
                    "headless-masked.service",
                    "headless-disabled-active.service",
                    "headless-masked-runtime.service",
                    "headless-enabled-active.service",
                    "wpa_supplicant@wlan0.service",
                    "sshd.service",
                    "remote-shell-alias.service",
                    "custom-sshd-alias.service",
                }
            )
            h.unit_enabled_states = {
                "headless-disabled-active.service": (1, "disabled\n"),
                "headless-masked-runtime.service": (1, "masked-runtime\n"),
                "headless-enabled-active.service": (0, "enabled\n"),
                "wpa_supplicant@wlan0.service": (0, "enabled\n"),
                "sshd.service": (0, "enabled\n"),
                "remote-shell-alias.service": (0, "enabled\n"),
                "custom-sshd-alias.service": (0, "enabled\n"),
            }
            h.unit_show_outputs = {
                "custom-sshd-alias.service": "ssh.service\ncustom-sshd-alias.service ssh.service\n",
            }

            sys_tar = make_system_bundle_tar(
                base / "bundle",
                version="v3.0.0",
                files={
                    "/etc/systemd/system/headless-masked.service": (b"[Unit]\nDescription=should not overwrite\n", "0644"),
                    "/etc/systemd/system/headless-enabled-active.service": (b"[Unit]\nDescription=ok\n", "0644"),
                },
                default_enabled_services=["headless-masked.service"],
                live_restart_services=[
                    "headless-masked.service",
                    "headless-disabled-active.service",
                    "headless-masked-runtime.service",
                    "headless-enabled-active.service",
                    "wpa_supplicant@wlan0.service",
                    "sshd.service",
                    "remote-shell-alias.service",
                    "custom-sshd-alias.service",
                ],
            )

            # Apply even WITH --overwrite-configs: mask MUST still be preserved!
            err_buf = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                rc = hupd.main(
                    ["apply", "--system-bundle", str(sys_tar), "--system-only", "--overwrite-configs"],
                    ctx=h.ctx,
                )
            self.assertEqual(rc, 0)

            # Mask preserved untouched, not enabled, not restarted
            self.assertTrue(mask_path.is_symlink())
            self.assertEqual(os.readlink(mask_path), "/dev/null")
            self.assertIn("preserved systemd mask /etc/systemd/system/headless-masked.service", err_buf.getvalue())
            self.assertNotIn(["systemctl", "enable", "headless-masked.service"], h.commands)
            self.assertNotIn(["systemctl", "restart", "headless-masked.service"], h.commands)

            # Disabled / masked-runtime units NOT restarted even though active!
            self.assertNotIn(["systemctl", "restart", "headless-disabled-active.service"], h.commands)
            self.assertNotIn(["systemctl", "restart", "headless-masked-runtime.service"], h.commands)

            # Template instance and aliases matching NEVER_RESTART_SERVICES blocked!
            for blocked in (
                "wpa_supplicant@wlan0.service",
                "sshd.service",
                "remote-shell-alias.service",
                "custom-sshd-alias.service",
            ):
                self.assertNotIn(["systemctl", "restart", blocked], h.commands, f"{blocked} must never be restarted")

            # Wi-Fi AP provisioned files and service stay protected across OTA upgrades.
            for protected in (
                "/etc/headless-phone/wifi-ap-wpa.conf",
                "/etc/systemd/network/05-headless-wifi-ap.network",
                "/etc/systemd/system/headless-wifi-ap.service",
            ):
                self.assertIn(protected, hupd.SYSTEM_DENYLIST_EXACT)
            self.assertIn("headless-wifi-ap.service", hupd.NEVER_RESTART_SERVICES)
            self.assertIn("wpa_supplicant-nl80211@.service", hupd.NEVER_RESTART_SERVICES)

            # Enabled + active safe unit WAS restarted!
            self.assertIn(["systemctl", "restart", "headless-enabled-active.service"], h.commands)

    def test_manifest_prefix_conflict_and_write_time_symlink_containment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 1. Static manifest conflict: symlink parent /usr/local/lib/evil -> /etc/headless-phone/sub
            #    + child file /usr/local/lib/evil/pwned (both symlink-first and file-first orders) MUST be rejected!
            for order in ("symlink_first", "file_first"):
                h = FakeDeviceHarness(base / f"conflict-{order}")
                stage = base / f"stage-{order}"
                payload = stage / "payload" / "usr" / "local" / "lib" / "evil"
                payload.mkdir(parents=True)
                pwn_bytes = b"PWNED"
                (payload / "pwned").write_bytes(pwn_bytes)
                sym_entry = {"path": "/usr/local/lib/evil", "type": "symlink", "target": "/etc/headless-phone/sub"}
                file_entry = {
                    "path": "/usr/local/lib/evil/pwned",
                    "type": "file",
                    "mode": "0644",
                    "sha256": hashlib.sha256(pwn_bytes).hexdigest(),
                    "size": len(pwn_bytes),
                    "conffile": False,
                }
                manifest = {
                    "schema_version": 1,
                    "device": "raven",
                    "version": "v9.9.9",
                    "payload_prefix": "payload",
                    "files": [sym_entry, file_entry] if order == "symlink_first" else [file_entry, sym_entry],
                    "default_enabled_services": [],
                    "live_restart_services": [],
                }
                (stage / "system-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                bad_tar = _pack_tar_zst(stage, base / f"bad-{order}.tar.zst")

                err_buf = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                    rc = hupd.main(["apply", "--system-bundle", str(bad_tar), "--system-only"], ctx=h.ctx)
                self.assertEqual(rc, 1, order)
                self.assertIn("ancestor directory", err_buf.getvalue())
                self.assertFalse((h.root / "usr" / "local" / "lib" / "evil").is_symlink())
                self.assertFalse((h.root / "etc" / "headless-phone" / "sub").exists())

            # 2. Symlink entry conflicting with existing real directory on disk MUST be rejected!
            h_dir = FakeDeviceHarness(base / "sym-dir")
            existing = h_dir.root / "usr" / "local" / "lib" / "existing_dir"
            existing.mkdir(parents=True)
            (existing / "keep.txt").write_text("keep", encoding="utf-8")
            tar_symdir = make_system_bundle_tar(
                base / "symdir-bundle",
                symlinks={"/usr/local/lib/existing_dir": "/usr/local/lib/other"},
            )
            err_dir = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_dir):
                rc_dir = hupd.main(["apply", "--system-bundle", str(tar_symdir), "--system-only"], ctx=h_dir.ctx)
            self.assertEqual(rc_dir, 1)
            self.assertIn("existing directory", err_dir.getvalue())
            self.assertTrue(existing.is_dir() and not existing.is_symlink())

            # 3. Runtime / write-time symlink containment catches symlink appearing before write!
            h_rt = FakeDeviceHarness(base / "rt-sym")
            outside = base / "outside_root"
            outside.mkdir()
            (h_rt.root / "usr" / "local" / "lib").mkdir(parents=True, exist_ok=True)
            os.symlink(outside, h_rt.root / "usr" / "local" / "lib" / "dyn_escape")

            src_file = base / "payload_rt.txt"
            src_file.write_bytes(b"SECRET_WRITE")
            crafted_bundle = {
                "schema_version": 1,
                "device": "raven",
                "version": "v9.9.9",
                "git_sha": "abc",
                "built_at": "2026-12-05T00:00:00Z",
                "files": [
                    {
                        "path": "/usr/local/lib/dyn_escape/pwned.txt",
                        "type": "file",
                        "mode": "0644",
                        "mode_int": 0o644,
                        "sha256": hashlib.sha256(b"SECRET_WRITE").hexdigest(),
                        "size": 12,
                        "conffile": False,
                        "src_path": src_file,
                    }
                ],
                "default_enabled_services": [],
                "live_restart_services": [],
            }
            with self.assertRaises(hupd.UpdateError):
                hupd.apply_system_bundle(h_rt.ctx, crafted_bundle)
            self.assertFalse((outside / "pwned.txt").exists())

    def test_rollback_excludes_discarded_uncommitted_switching_backup_from_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"NEW_V2")
            h = FakeDeviceHarness(base / "uncommitted", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            # First A/B update writes pending-update.json + backup-meta.json (status="switching"),
            # then fails BEFORE bootctrl switches (last-update.json does NOT exist).
            with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=RuntimeError("crash before switch")):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_fail = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab"],
                        ctx=h.ctx,
                    )
            self.assertEqual(rc_fail, 1)
            self.assertFalse((h.state / "last-update.json").exists())
            # Simulate an abrupt crash that left pending-update.json & switching backup-meta.json on disk.
            backups = hupd.list_backups(h.ctx)
            self.assertTrue(backups)
            bdir = pathlib.Path(backups[0]["path"])
            bmeta = dict(backups[0])
            bmeta.pop("path", None)
            bmeta["status"] = "switching"
            hupd._write_backup_meta(bdir, bmeta)
            hupd._save_pending_update_record(h.ctx, bmeta)

            # Default rollback MUST discard pending-update.json AND exclude its switching backup from fallback!
            err_buf = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 1)
            self.assertIn("no rollback backup", err_buf.getvalue())
            self.assertFalse((h.state / "pending-update.json").exists())
            self.assertFalse((h.state / "last-update.json").exists())
            self.assertEqual(json.loads((bdir / "backup-meta.json").read_text("utf-8"))["status"], "aborted")

    def test_same_kver_ab_rollback_sigterm_protection_and_abrupt_exit_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v1", kernel_tag=b"NEW_SAME_KVER")
            h = FakeDeviceHarness(base / "sigterm-rb", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            # 1. Perform same-kver A -> B update so slot B is active with replacement modules.
            with contextlib.redirect_stdout(io.StringIO()):
                rc_up = hupd.main(
                    [
                        "apply",
                        "--boot-bundle",
                        str(boot_v2),
                        "--kernel-only",
                        "--slot-policy",
                        "inactive-ab",
                        "--allow-same-kver",
                    ],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_up, 0)
            self.assertEqual(bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"], 1)
            self.assertEqual(
                (h.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").read_bytes(),
                b"\x7fELFMOD_NEW_SAME_KVER",
            )

            # 2. On POSIX, deliver a real SIGTERM right between _swap_modules_dir and bootctrl.set_active_slot!
            #    _defer_termination_signals() must shield the transaction so slot A AND A's modules commit cleanly.
            if os.name == "posix" and hasattr(signal, "SIGTERM"):
                real_set_active = hupd.bootctrl.set_active_slot
                sigterm_sent = False

                def send_sigterm_before_switch(*args, **kwargs):
                    nonlocal sigterm_sent
                    if not kwargs.get("dry_run") and not sigterm_sent:
                        sigterm_sent = True
                        os.kill(os.getpid(), signal.SIGTERM)
                    return real_set_active(*args, **kwargs)

                with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=send_sigterm_before_switch):
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        rc_rb = hupd.main(["rollback"], ctx=h.ctx)
                self.assertTrue(sigterm_sent)
                self.assertEqual(rc_rb, 0)
                self.assertEqual(bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)["active_slot"], 0)
                self.assertEqual((h.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
                self.assertFalse((h.state / "pending-rollback.json").exists())

            # 3. Also test abrupt SIGKILL recovery: simulate crash leaving pending-rollback.json + B's snapshot on disk
            #    while A's modules occupy /lib/modules/<kver> and bootctrl is STILL on slot B.
            h2 = FakeDeviceHarness(base / "sigkill-rb", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_v2),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h2.ctx,
                    ),
                    0,
                )
            # Simulate stranded state right after _swap_modules_dir before set_active_slot:
            snap_dir = h2.modules / ".headless-rollback-6.1.99-headless-v1.99999.deadbeef.bak"
            shutil.copytree(h2.modules / "6.1.99-headless-v1", snap_dir)
            last_rec = hupd._load_last_update_record(h2.ctx)
            assert last_rec is not None
            bdir2 = h2.state / "backups" / last_rec["backup_id"]
            # Put slot A's modules into live /lib/modules while bootctrl is still on slot B!
            hupd._swap_modules_dir(bdir2 / last_rec["modules_backup_dir"], h2.modules, "6.1.99-headless-v1")
            self.assertEqual((h2.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            hupd._save_pending_rollback_record(
                h2.ctx,
                {
                    "schema_version": 1,
                    "kver": "6.1.99-headless-v1",
                    "from_slot": "b",
                    "to_slot": "a",
                    "snapshot_dir_name": snap_dir.name,
                    "had_existing_mod_dir": True,
                    "backup_id": last_rec["backup_id"],
                    "modules_backup_dir": last_rec["modules_backup_dir"],
                    "created_at": "2026-12-05T00:00:00Z",
                },
            )

            # Reconcile directly: bootctrl is still on slot B -> restores B's snapshot cleanly!
            reconciled = hupd._reconcile_pending_rollback(h2.ctx, hupd.read_bootctrl_conf(h2.ctx), dry_run=False)
            self.assertTrue(reconciled)
            self.assertEqual(
                (h2.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").read_bytes(),
                b"\x7fELFMOD_NEW_SAME_KVER",
            )
            self.assertFalse((h2.modules / "6.1.99-headless-v1" / "orig.ko").exists())
            self.assertFalse(snap_dir.exists())
            self.assertFalse((h2.state / "pending-rollback.json").exists())

            # 4. Verify cleanup --keep-backups 0 preserves pending-rollback backup_id until reconciled.
            hupd._save_pending_rollback_record(
                h2.ctx,
                {
                    "schema_version": 1,
                    "kver": "6.1.99-headless-v1",
                    "from_slot": "b",
                    "to_slot": "a",
                    "snapshot_dir_name": None,
                    "had_existing_mod_dir": True,
                    "backup_id": last_rec["backup_id"],
                    "modules_backup_dir": last_rec["modules_backup_dir"],
                    "created_at": "2026-12-05T00:00:00Z",
                },
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["cleanup", "--keep-backups", "0"], ctx=h2.ctx), 0)
            self.assertTrue(bdir2.is_dir())
            hupd._clear_pending_rollback_record(h2.ctx)

    def test_interrupted_same_kver_ab_apply_writes_journal_before_swap_and_restores_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v1", kernel_tag=b"NEW_SAME_KVER")
            h = FakeDeviceHarness(base / "ab-kill-rb", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            # 1. Verify pending-update.json is persisted BEFORE _swap_modules_dir mutates /lib/modules,
            #    then simulate an abrupt SIGKILL right after the module swap (bypassing except blocks).
            real_swap = hupd._swap_modules_dir
            journal_seen_before_swap = False

            def check_journal_then_swap(src_dir, modules_root, kver):
                nonlocal journal_seen_before_swap
                rec = hupd._load_pending_update_record(h.ctx)
                if isinstance(rec, dict) and rec.get("modules_backup_dir") and rec.get("status") == "switching":
                    journal_seen_before_swap = True
                real_swap(src_dir, modules_root, kver)

            with mock.patch.object(hupd, "_swap_modules_dir", side_effect=check_journal_then_swap):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_ok = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_v2),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h.ctx,
                    )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(journal_seen_before_swap)

            # 2. Construct exact crash-before-slot-switch state: slot A active on bootctrl,
            #    slot B's modules sitting in /lib/modules/<kver>, pending-update.json on disk,
            #    and NO last-update.json (abrupt kill before set_active_slot).
            h_crash = FakeDeviceHarness(base / "ab-killed", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            # Capture the exact write-ahead state by intercepting bootctrl.set_active_slot to copy state
            # before in-process recovery runs, then restore that pre-recovery state to simulate SIGKILL!
            saved_pending: bytes | None = None
            saved_backup_meta: tuple[pathlib.Path, bytes] | None = None
            saved_live_modules: pathlib.Path = base / "killed-live-mods"
            real_set_active = hupd.bootctrl.set_active_slot

            def intercept_set_active(*args, **kwargs):
                nonlocal saved_pending, saved_backup_meta
                if not kwargs.get("dry_run"):
                    saved_pending = (h_crash.state / "pending-update.json").read_bytes()
                    rec = json.loads(saved_pending.decode("utf-8"))
                    bm_p = h_crash.state / "backups" / rec["backup_id"] / "backup-meta.json"
                    saved_backup_meta = (bm_p, bm_p.read_bytes())
                    shutil.copytree(h_crash.modules / "6.1.99-headless-v1", saved_live_modules)
                    raise RuntimeError("simulated abrupt kill")
                return real_set_active(*args, **kwargs)

            with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=intercept_set_active):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        hupd.main(
                            [
                                "apply",
                                "--boot-bundle",
                                str(boot_v2),
                                "--kernel-only",
                                "--slot-policy",
                                "inactive-ab",
                                "--allow-same-kver",
                            ],
                            ctx=h_crash.ctx,
                        ),
                        1,
                    )

            assert saved_pending is not None and saved_backup_meta is not None
            # Re-install the exact SIGKILL disk state (slot A active, slot B's modules live, pending-update.json present)
            (h_crash.state / "pending-update.json").write_bytes(saved_pending)
            saved_backup_meta[0].write_bytes(saved_backup_meta[1])
            shutil.rmtree(h_crash.modules / "6.1.99-headless-v1")
            shutil.copytree(saved_live_modules, h_crash.modules / "6.1.99-headless-v1")
            self.assertEqual(
                (h_crash.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").read_bytes(),
                b"\x7fELFMOD_NEW_SAME_KVER",
            )
            self.assertFalse((h_crash.modules / "6.1.99-headless-v1" / "orig.ko").exists())

            # Running `rollback` MUST restore slot A's orig.ko BEFORE marking aborted and clearing journal,
            # while still excluding the uncommitted backup from fallback selection!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h_crash.ctx)
            self.assertEqual(rc_rb, 1)
            self.assertEqual((h_crash.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h_crash.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").exists())
            self.assertFalse((h_crash.state / "pending-update.json").exists())
            self.assertFalse((h_crash.state / "last-update.json").exists())
            self.assertEqual(json.loads(saved_backup_meta[0].read_text("utf-8"))["status"], "aborted")

            # 3. Also verify that running `apply` directly after the exact same SIGKILL reconciles
            #    slot A's original modules BEFORE creating the new backup!
            (h_crash.state / "pending-update.json").write_bytes(saved_pending)
            saved_backup_meta[0].write_bytes(saved_backup_meta[1])
            shutil.rmtree(h_crash.modules / "6.1.99-headless-v1")
            shutil.copytree(saved_live_modules, h_crash.modules / "6.1.99-headless-v1")

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_retry = hupd.main(
                    [
                        "apply",
                        "--boot-bundle",
                        str(boot_v2),
                        "--kernel-only",
                        "--slot-policy",
                        "inactive-ab",
                        "--allow-same-kver",
                    ],
                    ctx=h_crash.ctx,
                )
            self.assertEqual(rc_retry, 0)
            # The NEW backup must contain slot A's genuine orig.ko (NOT the crashed slot B modules!).
            last_after = hupd._load_last_update_record(h_crash.ctx)
            assert last_after is not None
            new_bdir = h_crash.state / "backups" / last_after["backup_id"]
            self.assertEqual(
                (new_bdir / last_after["modules_backup_dir"] / "orig.ko").read_bytes(),
                b"ORIG_KO_V1",
            )

    def test_reconcile_pending_rollback_clears_journal_durably_before_deleting_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "rb-rec-order", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            # Switch bootctrl to slot B so from_slot='b' matches live bootctrl.
            ok_sw, _ = bootctrl.set_active_slot(
                "b",
                backend="devinfo",
                device_path=h.bootctrl_file,
                require_blkdev=False,
                allow_bootloaders="slider-17.0-15681480",
                bootloader="slider-17.0-15681480",
            )
            self.assertTrue(ok_sw)

            snap_dir = h.modules / ".headless-rollback-6.1.99-headless-v1.1234.cafebabe.bak"
            snap_dir.mkdir(parents=True)
            (snap_dir / "mod1.ko").write_bytes(b"MOD_B_1")
            (snap_dir / "mod2.ko").write_bytes(b"MOD_B_2")

            # Put slot A's modules in live tree while bootctrl is on B.
            self.assertEqual((h.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            pending_doc = {
                "schema_version": 1,
                "kver": "6.1.99-headless-v1",
                "from_slot": "b",
                "to_slot": "a",
                "snapshot_dir_name": snap_dir.name,
                "had_existing_mod_dir": True,
                "backup_id": None,
                "modules_backup_dir": None,
                "created_at": "2026-12-05T00:00:00Z",
            }
            hupd._save_pending_rollback_record(h.ctx, pending_doc)

            # 1. Fail shutil.rmtree midway after deleting mod1.ko from snap_dir.
            #    pending-rollback.json MUST already be cleared before rmtree begins!
            journal_gone_when_rmtree_called = False
            real_rmtree = hupd.shutil.rmtree

            def partial_rmtree(path, *args, **kwargs):
                nonlocal journal_gone_when_rmtree_called
                if pathlib.Path(path) == snap_dir:
                    journal_gone_when_rmtree_called = not (h.state / "pending-rollback.json").exists()
                    (snap_dir / "mod1.ko").unlink()
                    raise OSError("simulated crash mid-rmtree")
                return real_rmtree(path, *args, **kwargs)

            with mock.patch.object(hupd.shutil, "rmtree", side_effect=partial_rmtree):
                self.assertTrue(hupd._reconcile_pending_rollback(h.ctx, hupd.read_bootctrl_conf(h.ctx), dry_run=False))

            self.assertTrue(journal_gone_when_rmtree_called)
            self.assertFalse((h.state / "pending-rollback.json").exists())
            # Live tree has BOTH mod1.ko and mod2.ko intact!
            self.assertEqual((h.modules / "6.1.99-headless-v1" / "mod1.ko").read_bytes(), b"MOD_B_1")
            self.assertEqual((h.modules / "6.1.99-headless-v1" / "mod2.ko").read_bytes(), b"MOD_B_2")

            # A second reconciliation call must be a no-op and MUST NOT copy the partial snapshot over live!
            self.assertFalse(hupd._reconcile_pending_rollback(h.ctx, hupd.read_bootctrl_conf(h.ctx), dry_run=False))
            self.assertEqual((h.modules / "6.1.99-headless-v1" / "mod1.ko").read_bytes(), b"MOD_B_1")
            self.assertEqual((h.modules / "6.1.99-headless-v1" / "mod2.ko").read_bytes(), b"MOD_B_2")

            # 2. Verify that if clearing pending-rollback.json fails, snap_dir is NOT deleted!
            (snap_dir / "mod1.ko").write_bytes(b"MOD_B_1")
            hupd._save_pending_rollback_record(h.ctx, pending_doc)
            with mock.patch.object(hupd, "_clear_pending_rollback_record", side_effect=hupd.UpdateError("unlink failed")):
                with self.assertRaises(hupd.UpdateError):
                    hupd._reconcile_pending_rollback(h.ctx, hupd.read_bootctrl_conf(h.ctx), dry_run=False)
            self.assertTrue(snap_dir.is_dir())
            self.assertTrue((h.state / "pending-rollback.json").is_file())

    def test_transient_systemctl_enable_failure_retries_on_reapply_while_respecting_admin_disable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "retry-enable")
            # Seed a v1 manifest without brownout-guard.service.
            v1_bundle = make_system_bundle_tar(
                base / "sys-v1",
                version="v0.1.0",
                files={"/etc/systemd/system/existing.service": (b"[Unit]\nDescription=Existing\n", "0644")},
                default_enabled_services=["existing.service"],
            )
            with tempfile.TemporaryDirectory() as s1:
                hupd.extract_tar_zst(v1_bundle, pathlib.Path(s1), ctx=h.ctx)
                b1 = hupd.validate_system_bundle_dir(pathlib.Path(s1), installed_device="raven", ctx=h.ctx)
                hupd.apply_system_bundle(h.ctx, b1)

            # v2 introduces brownout-guard.service.
            v2_bundle = make_system_bundle_tar(
                base / "sys-v2",
                version="v0.2.0",
                files={
                    "/etc/systemd/system/existing.service": (b"[Unit]\nDescription=Existing\n", "0644"),
                    "/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=Guard\n", "0644"),
                },
                default_enabled_services=["existing.service", "brownout-guard.service"],
                live_restart_services=["brownout-guard.service"],
            )

            # Run 1: systemctl enable brownout-guard.service transiently fails (rc=1)!
            enable_calls_r1: list[str] = []

            def run_cmd_r1(cmd, **kwargs):
                if cmd[:2] == ["systemctl", "enable"]:
                    enable_calls_r1.append(cmd[2])
                    return subprocess.CompletedProcess(cmd, 1, "", "transient D-Bus error")
                if cmd[:2] == ["systemctl", "is-active"]:
                    return subprocess.CompletedProcess(cmd, 3, "inactive\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            h.ctx.run_cmd = run_cmd_r1
            with tempfile.TemporaryDirectory() as s2:
                hupd.extract_tar_zst(v2_bundle, pathlib.Path(s2), ctx=h.ctx)
                b2 = hupd.validate_system_bundle_dir(pathlib.Path(s2), installed_device="raven", ctx=h.ctx)
                res1 = hupd.apply_system_bundle(h.ctx, b2)
            self.assertEqual(enable_calls_r1, ["brownout-guard.service"])
            self.assertEqual(res1["newly_enabled_services"], [])
            self.assertEqual(res1["failed_enable_services"], ["brownout-guard.service"])
            manifest_r1 = hupd.load_installed_system_manifest(h.ctx)
            assert manifest_r1 is not None
            self.assertEqual(manifest_r1.get("pending_enable_services"), ["brownout-guard.service"])

            # Run 2: retry exact same v2 bundle with systemctl enable succeeding -> MUST enable & start guard!
            enable_calls_r2: list[str] = []
            restart_calls_r2: list[str] = []

            def run_cmd_r2(cmd, **kwargs):
                if cmd[:2] == ["systemctl", "enable"]:
                    enable_calls_r2.append(cmd[2])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[:2] == ["systemctl", "restart"]:
                    restart_calls_r2.append(cmd[2])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "enabled\n", "")

            h.ctx.run_cmd = run_cmd_r2
            with tempfile.TemporaryDirectory() as s3:
                hupd.extract_tar_zst(v2_bundle, pathlib.Path(s3), ctx=h.ctx)
                b2_retry = hupd.validate_system_bundle_dir(pathlib.Path(s3), installed_device="raven", ctx=h.ctx)
                res2 = hupd.apply_system_bundle(h.ctx, b2_retry)
            self.assertEqual(enable_calls_r2, ["brownout-guard.service"])
            self.assertEqual(res2["newly_enabled_services"], ["brownout-guard.service"])
            self.assertEqual(res2["failed_enable_services"], [])
            self.assertEqual(restart_calls_r2, ["brownout-guard.service"])
            manifest_r2 = hupd.load_installed_system_manifest(h.ctx)
            assert manifest_r2 is not None
            self.assertEqual(manifest_r2.get("pending_enable_services"), [])

            # Run 3: administrator later disables the guard; re-applying v2 MUST NOT re-enable it!
            enable_calls_r3: list[str] = []

            def run_cmd_r3(cmd, **kwargs):
                if cmd[:2] == ["systemctl", "enable"]:
                    enable_calls_r3.append(cmd[2])
                if cmd[:2] == ["systemctl", "is-active"]:
                    return subprocess.CompletedProcess(cmd, 3, "inactive\n", "")
                if cmd[:2] == ["systemctl", "is-enabled"]:
                    return subprocess.CompletedProcess(cmd, 1, "disabled\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            h.ctx.run_cmd = run_cmd_r3
            with tempfile.TemporaryDirectory() as s4:
                hupd.extract_tar_zst(v2_bundle, pathlib.Path(s4), ctx=h.ctx)
                b2_again = hupd.validate_system_bundle_dir(pathlib.Path(s4), installed_device="raven", ctx=h.ctx)
                res3 = hupd.apply_system_bundle(h.ctx, b2_again)
            self.assertEqual(enable_calls_r3, [])
            self.assertEqual(res3["newly_enabled_services"], [])
            self.assertIn("brownout-guard.service", res3["skipped_restart_services"])

    def test_rollback_explicit_backup_reconciles_uncommitted_pending_update_first(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_diff = make_boot_bundle_tar(base / "diff", kver="6.1.99-headless-v2", kernel_tag=b"DIFF_V2")
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"SAME_B")
            h = FakeDeviceHarness(base / "rb-explicit", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            # 1. Create an older committed same-slot backup (different kver -> modules_backup_dir is None).
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        ["apply", "--boot-bundle", str(boot_diff), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h.ctx,
                    ),
                    0,
                )
            old_rec = hupd._load_last_update_record(h.ctx)
            assert old_rec is not None
            old_bid = old_rec["backup_id"]
            self.assertIsNone(old_rec.get("modules_backup_dir"))

            # 2. Simulate an interrupted same-kver A->B apply right before bootctrl.set_active_slot:
            #    slot A remains active, slot B's modules are live, pending-update.json points to B_ab.
            saved_pending: bytes | None = None
            saved_bmeta_path: pathlib.Path | None = None
            saved_bmeta_bytes: bytes | None = None
            saved_live = base / "killed-live"
            real_set_active = hupd.bootctrl.set_active_slot

            def intercept_switch(*args, **kwargs):
                nonlocal saved_pending, saved_bmeta_path, saved_bmeta_bytes
                if not kwargs.get("dry_run"):
                    saved_pending = (h.state / "pending-update.json").read_bytes()
                    rec = json.loads(saved_pending.decode("utf-8"))
                    saved_bmeta_path = h.state / "backups" / rec["backup_id"] / "backup-meta.json"
                    saved_bmeta_bytes = saved_bmeta_path.read_bytes()
                    shutil.copytree(h.modules / "6.1.99-headless-v1", saved_live)
                    raise RuntimeError("simulated SIGKILL before switch")
                return real_set_active(*args, **kwargs)

            with mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=intercept_switch):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        hupd.main(
                            [
                                "apply",
                                "--boot-bundle",
                                str(boot_same),
                                "--kernel-only",
                                "--slot-policy",
                                "inactive-ab",
                                "--allow-same-kver",
                            ],
                            ctx=h.ctx,
                        ),
                        1,
                    )

            assert saved_pending is not None and saved_bmeta_path is not None and saved_bmeta_bytes is not None
            ab_bid = json.loads(saved_pending.decode("utf-8"))["backup_id"]
            (h.state / "pending-update.json").write_bytes(saved_pending)
            saved_bmeta_path.write_bytes(saved_bmeta_bytes)
            shutil.rmtree(h.modules / "6.1.99-headless-v1")
            shutil.copytree(saved_live, h.modules / "6.1.99-headless-v1")
            self.assertFalse((h.modules / "6.1.99-headless-v1" / "orig.ko").exists())

            # 3. `rollback --backup <old_bid>` MUST reconcile pending-update.json FIRST so slot A's orig.ko
            #    is restored before executing the older backup rollback!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback", "--backup", old_bid], ctx=h.ctx)
            self.assertEqual(rc_rb, 0)
            self.assertEqual((h.modules / "6.1.99-headless-v1" / "orig.ko").read_bytes(), b"ORIG_KO_V1")
            self.assertFalse((h.modules / "6.1.99-headless-v1" / "bcmdhd4389.ko").exists())
            self.assertFalse((h.state / "pending-update.json").exists())
            self.assertEqual(json.loads(saved_bmeta_path.read_text("utf-8"))["status"], "aborted")

            # 4. Passing `--backup <ab_bid>` for an aborted backup must be rejected.
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback", "--backup", ab_bid], ctx=h.ctx), 1)

    def test_rollback_and_reconcile_preserve_snapshot_when_unlink_or_dir_fsync_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"SAME_B")
            h = FakeDeviceHarness(base / "rb-unlink-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            # 1. Ordinary rollback where clearing pending-rollback.json fails (unlink error) MUST preserve snapshot!
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_same),
                            "--kernel-only",
                            "--slot-policy",
                            "inactive-ab",
                            "--allow-same-kver",
                        ],
                        ctx=h.ctx,
                    ),
                    0,
                )
            with mock.patch.object(
                hupd,
                "_clear_pending_rollback_record",
                side_effect=hupd.UpdateError("simulated unlink failure"),
            ):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 0)
            # pending-rollback.json is still on disk AND its snapshot directory MUST still exist!
            prb = hupd._load_pending_rollback_record(h.ctx)
            assert prb is not None
            snap_p = h.modules / prb["snapshot_dir_name"]
            self.assertTrue(snap_p.is_dir())
            # Next reconciliation succeeds cleanly and removes both journal and snapshot!
            self.assertTrue(hupd._reconcile_pending_rollback(h.ctx, hupd.read_bootctrl_conf(h.ctx), dry_run=False))
            self.assertFalse((h.state / "pending-rollback.json").exists())
            self.assertFalse(snap_p.exists())

            # 2. On POSIX, reconciliation MUST NOT delete snapshot if directory fsync fails after unlink!
            if os.name == "posix":
                h2 = FakeDeviceHarness(base / "rb-fsync-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
                ok_sw, _ = bootctrl.set_active_slot(
                    "b",
                    backend="devinfo",
                    device_path=h2.bootctrl_file,
                    require_blkdev=False,
                    allow_bootloaders="slider-17.0-15681480",
                    bootloader="slider-17.0-15681480",
                )
                self.assertTrue(ok_sw)
                snap2 = h2.modules / ".headless-rollback-6.1.99-headless-v1.5678.feedface.bak"
                snap2.mkdir(parents=True)
                (snap2 / "mod.ko").write_bytes(b"MOD_SNAP")
                hupd._save_pending_rollback_record(
                    h2.ctx,
                    {
                        "schema_version": 1,
                        "kver": "6.1.99-headless-v1",
                        "from_slot": "b",
                        "to_slot": "a",
                        "snapshot_dir_name": snap2.name,
                        "had_existing_mod_dir": True,
                        "backup_id": None,
                        "modules_backup_dir": None,
                        "created_at": "2026-12-05T00:00:00Z",
                    },
                )
                real_fsync_dir = hupd._fsync_dir

                def fail_state_dir_fsync(dir_path, *, strict=False):
                    if pathlib.Path(dir_path) == h2.state and strict:
                        raise hupd.UpdateError("simulated state_dir fsync EIO")
                    return real_fsync_dir(dir_path, strict=strict)

                with mock.patch.object(hupd, "_fsync_dir", side_effect=fail_state_dir_fsync):
                    with self.assertRaises(hupd.UpdateError):
                        hupd._reconcile_pending_rollback(h2.ctx, hupd.read_bootctrl_conf(h2.ctx), dry_run=False)
                # Snapshot MUST still exist on disk because state_dir fsync failed!
                self.assertTrue(snap2.is_dir())

    def test_module_backup_and_replacement_fsync_files_and_dirs_before_publishing(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX fsync ordering check requires Linux/POSIX")
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_same = make_boot_bundle_tar(base / "same", kver="6.1.99-headless-v1", kernel_tag=b"SYNC_CHECK")
            h = FakeDeviceHarness(base / "sync-order", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            events: list[tuple[str, str]] = []
            real_fsync_file = hupd._fsync_file
            real_sync_tree = hupd._sync_tree
            real_save_pending = hupd._save_pending_update_record
            real_save_rb = hupd._save_pending_rollback_record
            real_set_active = hupd.bootctrl.set_active_slot

            def rec_fsync_file(fp, *, strict=True):
                events.append(("fsync_file", str(fp)))
                return real_fsync_file(fp, strict=strict)

            def rec_sync_tree(root):
                events.append(("sync_tree", str(root)))
                return real_sync_tree(root)

            def rec_save_pending(ctx, rec):
                events.append(("save_pending_update", str(rec.get("backup_id"))))
                return real_save_pending(ctx, rec)

            def rec_save_rb(ctx, rec):
                events.append(("save_pending_rollback", str(rec.get("snapshot_dir_name"))))
                return real_save_rb(ctx, rec)

            def rec_set_active(*args, **kwargs):
                if not kwargs.get("dry_run"):
                    events.append(("set_active_slot", str(args[0])))
                return real_set_active(*args, **kwargs)

            with (
                mock.patch.object(hupd, "_fsync_file", side_effect=rec_fsync_file),
                mock.patch.object(hupd, "_sync_tree", side_effect=rec_sync_tree),
                mock.patch.object(hupd, "_save_pending_update_record", side_effect=rec_save_pending),
                mock.patch.object(hupd, "_save_pending_rollback_record", side_effect=rec_save_rb),
                mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=rec_set_active),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        hupd.main(
                            [
                                "apply",
                                "--boot-bundle",
                                str(boot_same),
                                "--kernel-only",
                                "--slot-policy",
                                "inactive-ab",
                                "--allow-same-kver",
                            ],
                            ctx=h.ctx,
                        ),
                        0,
                    )
                    self.assertEqual(hupd.main(["rollback"], ctx=h.ctx), 0)

            # 1. Module backup tree MUST be synced before pending-update.json is published.
            idx_bak_sync = next(i for i, (k, v) in enumerate(events) if k == "sync_tree" and "modules-6.1.99-headless-v1" in v)
            idx_pending = next(i for i, (k, _) in enumerate(events) if k == "save_pending_update")
            self.assertLess(idx_bak_sync, idx_pending)
            # 2. Replacement staged module tree MUST be synced before bootctrl.set_active_slot("b").
            idx_stage_sync = next(i for i, (k, v) in enumerate(events) if k == "sync_tree" and ".os-upgrade-" in v)
            idx_sw_b = next(i for i, (k, v) in enumerate(events) if k == "set_active_slot" and v == "b")
            self.assertLess(idx_stage_sync, idx_sw_b)
            # 3. Rollback snapshot MUST be synced before pending-rollback.json is published.
            idx_snap_sync = next(i for i, (k, v) in enumerate(events) if k == "sync_tree" and ".headless-rollback-" in v)
            idx_rb_journal = next(i for i, (k, _) in enumerate(events) if k == "save_pending_rollback")
            self.assertLess(idx_snap_sync, idx_rb_journal)
            # 4. Regular files inside synced trees were individually fsynced.
            self.assertTrue(any(k == "fsync_file" and v.endswith("orig.ko") for k, v in events))
            self.assertTrue(any(k == "fsync_file" and v.endswith("bcmdhd4389.ko") for k, v in events))

    def test_failed_post_stage_new_kver_cleanup_preserves_pending_update_journal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"NEW_V2")
            h = FakeDeviceHarness(base / "post-clean-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            real_set_active = hupd.bootctrl.set_active_slot
            real_rmtree = hupd.shutil.rmtree
            new_mod_dir = h.modules / "6.1.99-headless-v2"

            def fail_live_switch(*args, **kwargs):
                if not kwargs.get("dry_run"):
                    return (False, "simulated slot switch failure")
                return real_set_active(*args, **kwargs)

            def fail_new_mod_rmtree(path, *args, **kwargs):
                if pathlib.Path(path) == new_mod_dir:
                    raise OSError("simulated I/O error removing new modules")
                return real_rmtree(path, *args, **kwargs)

            with (
                mock.patch.object(hupd.bootctrl, "set_active_slot", side_effect=fail_live_switch),
                mock.patch.object(hupd.shutil, "rmtree", side_effect=fail_new_mod_rmtree),
            ):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_fail = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "inactive-ab"],
                        ctx=h.ctx,
                    )
            self.assertEqual(rc_fail, 1)
            # Failed cleanup MUST preserve pending-update.json and leave backup-meta status='switching' for retry!
            self.assertTrue(new_mod_dir.is_dir())
            pending = hupd._load_pending_update_record(h.ctx)
            assert pending is not None
            bmeta_p = h.state / "backups" / pending["backup_id"] / "backup-meta.json"
            self.assertEqual(json.loads(bmeta_p.read_text("utf-8"))["status"], "switching")

            # Once I/O recovers, running `rollback` reconciles pending-update.json, deletes the orphan tree,
            # marks backup aborted, and clears the journal!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 1)  # no prior committed update
            self.assertFalse(new_mod_dir.exists())
            self.assertFalse((h.state / "pending-update.json").exists())
            self.assertEqual(json.loads(bmeta_p.read_text("utf-8"))["status"], "aborted")

    def test_manifest_write_failure_before_and_after_enable_never_skips_or_hides_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            # Subtest A: NO prior manifest; first manifest write fails AFTER unit file is installed.
            h_a = FakeDeviceHarness(base / "no-manifest-fail")
            v1_bundle = make_system_bundle_tar(
                base / "sys-v1",
                version="v0.1.0",
                files={"/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=Guard\n", "0644")},
                default_enabled_services=["brownout-guard.service"],
            )
            with tempfile.TemporaryDirectory() as s1:
                hupd.extract_tar_zst(v1_bundle, pathlib.Path(s1), ctx=h_a.ctx)
                b1 = hupd.validate_system_bundle_dir(pathlib.Path(s1), installed_device="raven", ctx=h_a.ctx)
                with mock.patch.object(
                    hupd,
                    "_persist_installed_system_manifest",
                    side_effect=hupd.UpdateError("simulated ENOSPC on first manifest write"),
                ):
                    with self.assertRaises(hupd.UpdateError):
                        hupd.apply_system_bundle(h_a.ctx, b1)

            # Unit file is already on disk, manifest is still absent, but pending-enable-services.json recorded intent!
            self.assertTrue((h_a.root / "etc" / "systemd" / "system" / "brownout-guard.service").is_file())
            self.assertIsNone(hupd.load_installed_system_manifest(h_a.ctx))
            self.assertTrue((h_a.state / "pending-enable-services.json").is_file())

            # Retry exact same bundle -> MUST STILL enable brownout-guard.service!
            enables_a: list[str] = []

            def run_cmd_a(cmd, **kwargs):
                if cmd[:2] == ["systemctl", "enable"]:
                    enables_a.append(cmd[2])
                return subprocess.CompletedProcess(cmd, 0, "", "")

            h_a.ctx.run_cmd = run_cmd_a
            with tempfile.TemporaryDirectory() as s2:
                hupd.extract_tar_zst(v1_bundle, pathlib.Path(s2), ctx=h_a.ctx)
                b1_retry = hupd.validate_system_bundle_dir(pathlib.Path(s2), installed_device="raven", ctx=h_a.ctx)
                res_a = hupd.apply_system_bundle(h_a.ctx, b1_retry)
            self.assertEqual(enables_a, ["brownout-guard.service"])
            self.assertEqual(res_a["newly_enabled_services"], ["brownout-guard.service"])
            self.assertFalse((h_a.state / "pending-enable-services.json").exists())

            # Subtest B: Completion manifest write fails AFTER systemctl enable succeeds -> MUST raise UpdateError!
            h_b = FakeDeviceHarness(base / "completion-write-fail")
            real_persist = hupd._persist_installed_system_manifest
            persist_calls = 0

            def fail_second_persist(*args, **kwargs):
                nonlocal persist_calls
                persist_calls += 1
                if persist_calls == 2:
                    raise hupd.UpdateError("simulated completion manifest write EIO")
                return real_persist(*args, **kwargs)

            enables_b: list[str] = []

            def run_cmd_b(cmd, **kwargs):
                if cmd[:2] == ["systemctl", "enable"]:
                    enables_b.append(cmd[2])
                return subprocess.CompletedProcess(cmd, 0, "", "")

            h_b.ctx.run_cmd = run_cmd_b
            with tempfile.TemporaryDirectory() as s3:
                hupd.extract_tar_zst(v1_bundle, pathlib.Path(s3), ctx=h_b.ctx)
                b_b = hupd.validate_system_bundle_dir(pathlib.Path(s3), installed_device="raven", ctx=h_b.ctx)
                with mock.patch.object(hupd, "_persist_installed_system_manifest", side_effect=fail_second_persist):
                    with self.assertRaises(hupd.UpdateError):
                        hupd.apply_system_bundle(h_b.ctx, b_b)
            self.assertEqual(enables_b, ["brownout-guard.service"])
            self.assertEqual(persist_calls, 2)

    def test_same_slot_protects_fallback_slot_modules_and_restores_preexisting_tree_on_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"NEW_V2")
            h = FakeDeviceHarness(
                base / "ss-fallback",
                inactive_kind="headless-phone",
                inactive_kver="6.1.99-headless-v2",
                vbmeta_inactive_flags=0x2,
            )
            fb_dir = h.modules / "6.1.99-headless-v2"
            fb_dir.mkdir(parents=True)
            (fb_dir / "modules.dep").write_text("fallback_b.ko:\n", encoding="utf-8")
            (fb_dir / "fallback_b.ko").write_bytes(b"SLOT_B_ORIGINAL_MODULES")
            orig_boot_a = h.part_map["boot_a"].read_bytes()

            # 1. Same-slot apply with conflicting modules for slot B's kernel release MUST be rejected!
            err_buf = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                rc_rej = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_rej, 1)
            self.assertIn("fallback slot 'b'", err_buf.getvalue())
            self.assertEqual((fb_dir / "fallback_b.ko").read_bytes(), b"SLOT_B_ORIGINAL_MODULES")
            self.assertEqual(h.part_map["boot_a"].read_bytes(), orig_boot_a)

            # 2. With --allow-same-kver, same-slot apply succeeds, records preexisting_modules_backup_dir,
            #    and rollback restores BOTH slot A's boot image AND slot B's original module tree!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_ok = hupd.main(
                    [
                        "apply",
                        "--boot-bundle",
                        str(boot_v2),
                        "--kernel-only",
                        "--slot-policy",
                        "same-slot",
                        "--allow-same-kver",
                    ],
                    ctx=h.ctx,
                )
            self.assertEqual(rc_ok, 0)
            last_rec = hupd._load_last_update_record(h.ctx)
            assert last_rec is not None
            self.assertEqual(last_rec.get("preexisting_modules_backup_dir"), "modules-preexisting-6.1.99-headless-v2")
            self.assertFalse((fb_dir / "fallback_b.ko").exists())
            self.assertTrue((fb_dir / "bcmdhd4389.ko").is_file())

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 0)
            self.assertEqual(h.part_map["boot_a"].read_bytes(), orig_boot_a)
            self.assertEqual((fb_dir / "fallback_b.ko").read_bytes(), b"SLOT_B_ORIGINAL_MODULES")
            self.assertFalse((fb_dir / "bcmdhd4389.ko").exists())

    def test_reconciliation_still_syncs_modules_dir_on_retry_when_state_already_visible(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX directory fsync retry test requires Linux/POSIX")
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "retry-sync", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)

            # Case A: new_kver tree deleted, then modules_dir fsync fails -> retry sees dir already absent,
            # MUST still fsync modules_dir strictly before clearing pending-update.json!
            new_mod = h.modules / "6.1.99-headless-v2"
            new_mod.mkdir(parents=True)
            (new_mod / "tmp.ko").write_bytes(b"TMP")
            pending_del = {
                "schema_version": 1,
                "backup_id": None,
                "slot_policy": "inactive-ab",
                "status": "switching",
                "from_slot": "a",
                "to_slot": "b",
                "running_kver": "6.1.99-headless-v1",
                "new_kver": "6.1.99-headless-v2",
                "modules_backup_dir": None,
                "preexisting_modules_backup_dir": None,
                "new_kver_existed_before": False,
            }
            hupd._save_pending_update_record(h.ctx, pending_del)
            real_fsync_dir = hupd._fsync_dir
            mod_dir_sync_attempts = 0

            def fail_mod_dir_fsync(dir_path, *, strict=False):
                nonlocal mod_dir_sync_attempts
                if pathlib.Path(dir_path) == h.modules and strict:
                    mod_dir_sync_attempts += 1
                    raise hupd.UpdateError("simulated modules_dir fsync failure")
                return real_fsync_dir(dir_path, strict=strict)

            with mock.patch.object(hupd, "_fsync_dir", side_effect=fail_mod_dir_fsync):
                # Attempt 1: deletes new_mod, then fails fsync -> keeps journal!
                with self.assertRaises(hupd.UpdateError):
                    hupd._reconcile_uncommitted_pending_update(
                        h.ctx, pending_del, active_slot="a", live_active_slot="a", dry_run=False
                    )
                self.assertFalse(new_mod.exists())
                self.assertTrue((h.state / "pending-update.json").is_file())
                # Attempt 2: new_mod is ALREADY absent, MUST STILL fail fsync and keep journal!
                with self.assertRaises(hupd.UpdateError):
                    hupd._reconcile_uncommitted_pending_update(
                        h.ctx, pending_del, active_slot="a", live_active_slot="a", dry_run=False
                    )
                self.assertTrue((h.state / "pending-update.json").is_file())
            self.assertEqual(mod_dir_sync_attempts, 2)

            # Once fsync succeeds, retry clears pending-update.json cleanly.
            hupd._reconcile_uncommitted_pending_update(
                h.ctx, pending_del, active_slot="a", live_active_slot="a", dry_run=False
            )
            self.assertFalse((h.state / "pending-update.json").exists())

            # Case B: restored tree ALREADY matches backup -> retry MUST still sync tree before clearing journal!
            bid, bdir = hupd._allocate_backup_dir(h.ctx, "ab-a")
            shutil.copytree(h.modules / "6.1.99-headless-v1", bdir / "modules-6.1.99-headless-v1")
            pending_same = {
                "schema_version": 1,
                "backup_id": bid,
                "slot_policy": "inactive-ab",
                "status": "switching",
                "from_slot": "a",
                "to_slot": "b",
                "running_kver": "6.1.99-headless-v1",
                "new_kver": "6.1.99-headless-v1",
                "modules_backup_dir": "modules-6.1.99-headless-v1",
                "preexisting_modules_backup_dir": None,
                "new_kver_existed_before": True,
            }
            hupd._write_backup_meta(bdir, pending_same)
            hupd._save_pending_update_record(h.ctx, pending_same)
            with mock.patch.object(hupd, "_fsync_dir", side_effect=fail_mod_dir_fsync):
                with self.assertRaises(hupd.UpdateError):
                    hupd._reconcile_uncommitted_pending_update(
                        h.ctx, pending_same, active_slot="a", live_active_slot="a", dry_run=False
                    )
            self.assertTrue((h.state / "pending-update.json").is_file())

            # Case C: _reconcile_pending_rollback when live tree already matches snapshot -> MUST still sync!
            snap_rb = h.modules / ".headless-rollback-6.1.99-headless-v1.42.abcd1234.bak"
            shutil.copytree(h.modules / "6.1.99-headless-v1", snap_rb)
            hupd._save_pending_rollback_record(
                h.ctx,
                {
                    "schema_version": 1,
                    "kver": "6.1.99-headless-v1",
                    "from_slot": "a",
                    "to_slot": "b",
                    "snapshot_dir_name": snap_rb.name,
                    "had_existing_mod_dir": True,
                    "backup_id": bid,
                    "modules_backup_dir": "modules-6.1.99-headless-v1",
                    "created_at": "2026-12-05T00:00:00Z",
                },
            )
            with mock.patch.object(hupd, "_fsync_dir", side_effect=fail_mod_dir_fsync):
                with self.assertRaises(hupd.UpdateError):
                    hupd._reconcile_pending_rollback(h.ctx, hupd.read_bootctrl_conf(h.ctx), dry_run=False)
            self.assertTrue((h.state / "pending-rollback.json").is_file())
            self.assertTrue(snap_rb.is_dir())

    def test_allocate_backup_dir_and_write_backup_meta_sync_parent_directories(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX parent dir fsync test requires Linux/POSIX")
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "bak-parent-sync")
            synced_dirs: list[tuple[pathlib.Path, bool]] = []
            real_fsync_dir = hupd._fsync_dir

            def trace_fsync_dir(dir_path, *, strict=False):
                synced_dirs.append((pathlib.Path(dir_path), strict))
                return real_fsync_dir(dir_path, strict=strict)

            with mock.patch.object(hupd, "_fsync_dir", side_effect=trace_fsync_dir):
                _bid, bdir = hupd._allocate_backup_dir(h.ctx, "a")

            self.assertIn((h.state, True), synced_dirs)
            self.assertIn((h.state / "backups", True), synced_dirs)
            self.assertIn((bdir, True), synced_dirs)

            # Also verify _write_backup_meta strictly syncs both backup_dir and backups/ parent!
            synced_dirs.clear()
            with mock.patch.object(hupd, "_fsync_dir", side_effect=trace_fsync_dir):
                hupd._write_backup_meta(bdir, {"schema_version": 1, "backup_id": _bid})
            self.assertIn((bdir, True), synced_dirs)
            self.assertIn((h.state / "backups", True), synced_dirs)

    def test_failed_abort_metadata_write_preserves_journal_and_rejects_stale_switching_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "abort-write-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            bid, bdir = hupd._allocate_backup_dir(h.ctx, "ab-a")
            shutil.copytree(h.modules / "6.1.99-headless-v1", bdir / "modules-6.1.99-headless-v1")
            switching_meta = {
                "schema_version": 1,
                "backup_id": bid,
                "created_at": "2026-12-05T00:00:00Z",
                "device": "raven",
                "slot_policy": "inactive-ab",
                "status": "switching",
                "slot": "a",
                "from_slot": "a",
                "to_slot": "b",
                "target_slot": "b",
                "previous_active_slot": "a",
                "running_kver": "6.1.99-headless-v1",
                "new_kver": "6.1.99-headless-v1",
                "release": "local",
                "partitions": [],
                "modules_backup_dir": "modules-6.1.99-headless-v1",
            }
            hupd._write_backup_meta(bdir, switching_meta)
            hupd._save_pending_update_record(h.ctx, switching_meta)

            # 1. Inject failure writing 'aborted' to backup-meta.json -> rollback fails AND keeps pending-update.json!
            with mock.patch.object(hupd, "_write_backup_meta", side_effect=OSError("simulated abort meta EIO")):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc1 = hupd.main(["rollback", "--backup", bid], ctx=h.ctx)
            self.assertEqual(rc1, 1)
            self.assertTrue((h.state / "pending-update.json").is_file())
            self.assertEqual(json.loads((bdir / "backup-meta.json").read_text("utf-8"))["status"], "switching")

            # 2. Even if pending-update.json were absent while backup-meta.json still says 'switching' (a -> b)
            #    and live bootctrl is on slot 'a', explicit `rollback --backup <bid>` MUST reject it!
            hupd._clear_pending_update_record(h.ctx, strict=True)
            err_buf = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf):
                rc2 = hupd.main(["rollback", "--backup", bid], ctx=h.ctx)
            self.assertEqual(rc2, 1)
            self.assertIn("without a matching live A/B transition", err_buf.getvalue())

    def test_stale_enable_journal_cannot_override_completed_manifest_or_admin_disable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "stale-enable-journal")
            v1_bundle = make_system_bundle_tar(
                base / "sys-v1",
                version="v0.1.0",
                files={"/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=Guard\n", "0644")},
                default_enabled_services=["brownout-guard.service"],
            )
            enables_r1: list[str] = []

            def run_cmd_r1(cmd, **kwargs):
                if cmd[:2] == ["systemctl", "enable"]:
                    enables_r1.append(cmd[2])
                return subprocess.CompletedProcess(cmd, 0, "", "")

            h.ctx.run_cmd = run_cmd_r1

            # 1. Run 1 enables guard and durably writes completion manifest (enable_txn_seq=1, pending=[]),
            #    then fails clearing pending-enable-services.json -> stale journal stays on disk!
            with tempfile.TemporaryDirectory() as s1:
                hupd.extract_tar_zst(v1_bundle, pathlib.Path(s1), ctx=h.ctx)
                b1 = hupd.validate_system_bundle_dir(pathlib.Path(s1), installed_device="raven", ctx=h.ctx)
                with mock.patch.object(
                    hupd,
                    "_clear_pending_enable_services",
                    side_effect=hupd.UpdateError("simulated unlink EIO on stale journal"),
                ):
                    with self.assertRaises(hupd.UpdateError):
                        hupd.apply_system_bundle(h.ctx, b1)

            self.assertEqual(enables_r1, ["brownout-guard.service"])
            self.assertTrue((h.state / "pending-enable-services.json").is_file())
            m1 = hupd.load_installed_system_manifest(h.ctx)
            assert m1 is not None
            self.assertEqual(m1.get("pending_enable_services"), [])
            self.assertEqual(m1.get("enable_txn_seq"), 1)

            # 2. Simulate admin disabling the guard, then retry Run 2 -> durable completion manifest MUST
            #    override the stale txn_seq=1 journal, NOT re-enable the guard, and clear the stale journal!
            enables_r2: list[str] = []

            def run_cmd_r2(cmd, **kwargs):
                if cmd[:2] == ["systemctl", "enable"]:
                    enables_r2.append(cmd[2])
                if cmd[:2] == ["systemctl", "is-active"]:
                    return subprocess.CompletedProcess(cmd, 3, "inactive\n", "")
                if cmd[:2] == ["systemctl", "is-enabled"]:
                    return subprocess.CompletedProcess(cmd, 1, "disabled\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            h.ctx.run_cmd = run_cmd_r2
            with tempfile.TemporaryDirectory() as s2:
                hupd.extract_tar_zst(v1_bundle, pathlib.Path(s2), ctx=h.ctx)
                b2 = hupd.validate_system_bundle_dir(pathlib.Path(s2), installed_device="raven", ctx=h.ctx)
                res2 = hupd.apply_system_bundle(h.ctx, b2)

            self.assertEqual(enables_r2, [])
            self.assertEqual(res2["newly_enabled_services"], [])
            self.assertFalse((h.state / "pending-enable-services.json").exists())

    def test_same_slot_boot_ok_system_fail_rolls_back_to_v2_not_v1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"BOOT_V2")
            boot_v3 = make_boot_bundle_tar(base / "v3", kver="6.1.99-headless-v3", kernel_tag=b"BOOT_V3")
            sys_v3 = make_system_bundle_tar(
                base / "sys-v3",
                version="v0.3.0",
                files={"/usr/local/sbin/demo-v3.py": (b"#!/usr/bin/env python3\n", "0755")},
            )
            h = FakeDeviceHarness(base / "ss-sys-fail", inactive_kind="android")

            # 1. Update 1 (v1 -> v2, same-slot) succeeds.
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(
                        ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h.ctx,
                    ),
                    0,
                )
            boot_a_after_v2 = h.part_map["boot_a"].read_bytes()
            self.assertIn(b"BOOT_V2", boot_a_after_v2)

            # 2. Update 2 (v2 -> v3 + system bundle) flashes v3, then system phase fails!
            with mock.patch.object(
                hupd,
                "apply_system_bundle",
                side_effect=hupd.UpdateError("simulated system overlay failure"),
            ):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_u2 = hupd.main(
                        [
                            "apply",
                            "--boot-bundle",
                            str(boot_v3),
                            "--system-bundle",
                            str(sys_v3),
                            "--slot-policy",
                            "same-slot",
                        ],
                        ctx=h.ctx,
                    )
            self.assertEqual(rc_u2, 1)
            self.assertIn(b"BOOT_V3", h.part_map["boot_a"].read_bytes())

            # Default rollback MUST restore v2 (NOT v1)!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb, 0)
            self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_after_v2)

            # 3. Also test when _save_last_update_record fails right after Update 2 commits:
            #    default rollback must STILL prefer newer committed Update 2 backup over stale last-update.json!
            with mock.patch.object(
                hupd,
                "_save_last_update_record",
                side_effect=OSError("simulated last-update.json EIO"),
            ):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_u2b = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v3), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h.ctx,
                    )
            self.assertEqual(rc_u2b, 1)
            self.assertIn(b"BOOT_V3", h.part_map["boot_a"].read_bytes())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_rb2 = hupd.main(["rollback"], ctx=h.ctx)
            self.assertEqual(rc_rb2, 0)
            self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_after_v2)

            # 4. Corrupt / non-object backup-meta.json on explicit `--backup` returns clean rc=1 (not JSONDecodeError).
            bad_bdir = h.state / "backups" / "20261205T000000Z-bad"
            bad_bdir.mkdir(parents=True, exist_ok=True)
            (bad_bdir / "backup-meta.json").write_text("{corrupt", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback", "--backup", "20261205T000000Z-bad"], ctx=h.ctx), 1)
            (bad_bdir / "backup-meta.json").write_text("[]", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback", "--backup", "20261205T000000Z-bad"], ctx=h.ctx), 1)

    def test_same_slot_staging_backup_recovery_scenarios_a_b_c_d_and_slot_scoping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2", kernel_tag=b"STAGE_V2")
            boot_v3 = make_boot_bundle_tar(base / "v3", kver="6.1.99-headless-v3", kernel_tag=b"STAGE_V3")

            # Scenario A: v1->v2 committed, v2->v3 commit meta write raises OSError (backup left 'staging').
            h_a = FakeDeviceHarness(base / "scen-a", inactive_kind="android")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"], ctx=h_a.ctx),
                    0,
                )
            boot_v2_bytes = h_a.part_map["boot_a"].read_bytes()
            real_write_bmeta = hupd._write_backup_meta

            def fail_committed_meta(bdir, meta):
                if meta.get("status") == "committed":
                    raise OSError("simulated commit backup-meta write EIO")
                return real_write_bmeta(bdir, meta)

            with mock.patch.object(hupd, "_write_backup_meta", side_effect=fail_committed_meta):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_a = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v3), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_a.ctx,
                    )
            self.assertEqual(rc_a, 1)
            self.assertIn(b"STAGE_V3", h_a.part_map["boot_a"].read_bytes())
            # `status` exposes backup status ('staging') in both JSON and text output.
            st_rep = hupd.collect_status(h_a.ctx)
            self.assertEqual(st_rep["backups"][0]["status"], "staging")
            # Default rollback MUST select the staging v2->v3 backup and restore v2 (NOT v1)!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_a.ctx), 0)
            self.assertEqual(h_a.part_map["boot_a"].read_bytes(), boot_v2_bytes)
            self.assertEqual(hupd.collect_status(h_a.ctx)["backups"][0]["status"], "rolled-back")

            # Scenario B: v1->v2 committed, v2->v3 second partition write fails AND auto-restore fails (backup left 'staging').
            h_b = FakeDeviceHarness(base / "scen-b", inactive_kind="android")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"], ctx=h_b.ctx),
                    0,
                )
            boot_b_v2_bytes = h_b.part_map["boot_a"].read_bytes()
            real_write_part = hupd.write_partition_verified
            write_calls = 0

            def fail_second_and_restore(dev_path, image_path, expected_sha256, **kwargs):
                nonlocal write_calls
                write_calls += 1
                if write_calls == 1:
                    return real_write_part(dev_path, image_path, expected_sha256, **kwargs)
                raise hupd.PartitionWriteError("simulated write and auto-restore failure")

            with mock.patch.object(hupd, "write_partition_verified", side_effect=fail_second_and_restore):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_b = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v3), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_b.ctx,
                    )
            self.assertEqual(rc_b, 1)
            self.assertIn(b"STAGE_V3", h_b.part_map["boot_a"].read_bytes())
            # Default rollback MUST restore v2 (NOT v1)!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_b.ctx), 0)
            self.assertEqual(h_b.part_map["boot_a"].read_bytes(), boot_b_v2_bytes)

            # Scenario C: first-ever update (no last-update.json) fails commit write (backup left 'staging').
            h_c = FakeDeviceHarness(base / "scen-c", inactive_kind="android")
            orig_c_boot = h_c.part_map["boot_a"].read_bytes()
            with mock.patch.object(hupd, "_write_backup_meta", side_effect=fail_committed_meta):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_c = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_c.ctx,
                    )
            self.assertEqual(rc_c, 1)
            self.assertFalse((h_c.state / "last-update.json").exists())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_c.ctx), 0)
            self.assertEqual(h_c.part_map["boot_a"].read_bytes(), orig_c_boot)

            # Scenario D: pre-flash battery gate failure MUST NOT leave a 'staging' backup-meta.json on disk!
            h_d = FakeDeviceHarness(base / "scen-d", inactive_kind="android")
            gate_calls = 0
            real_gate = hupd._enforce_battery_gate

            def fail_preflash_gate(*args, **kwargs):
                nonlocal gate_calls
                gate_calls += 1
                if kwargs.get("stage") == "pre-flash":
                    raise hupd.UpdateError("simulated battery drop before flash")
                return real_gate(*args, **kwargs)

            with mock.patch.object(hupd, "_enforce_battery_gate", side_effect=fail_preflash_gate):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_d = hupd.main(
                        ["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"],
                        ctx=h_d.ctx,
                    )
            self.assertEqual(rc_d, 1)
            self.assertEqual(hupd.list_backups(h_d.ctx), [])

            # Cross-slot scoping & monotonic backup_seq: a newer same-slot backup for slot 'b' MUST NOT be
            # auto-selected when running on slot 'a' with a valid last-update.json for slot 'a'!
            h_s = FakeDeviceHarness(base / "scen-scope", inactive_kind="android")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"], ctx=h_s.ctx),
                    0,
                )
            other_bid, other_bdir = hupd._allocate_backup_dir(h_s.ctx, "b")
            hupd._write_backup_meta(
                other_bdir,
                {
                    "schema_version": 1,
                    "backup_id": other_bid,
                    "backup_seq": 999,
                    "created_at": "2099-01-01T00:00:00Z",
                    "device": "raven",
                    "slot_policy": "same-slot",
                    "status": "committed",
                    "slot": "b",
                    "target_slot": "b",
                    "previous_active_slot": "b",
                    "running_kver": "6.1.99-headless-v1",
                    "new_kver": "6.1.99-headless-v2",
                    "release": "local",
                    "partitions": [],
                },
            )
            # Default rollback on slot 'a' MUST stay on slot 'a' backup (ignoring slot 'b' backup_seq=999)!
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["rollback"], ctx=h_s.ctx), 0)
            self.assertNotIn(b"STAGE_V2", h_s.part_map["boot_a"].read_bytes())

    def test_renamed_services_migration_preserves_admin_choices_masks_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # A. Admin explicitly disabled headless-brownout-guard.service before rename:
            #    brownout-guard.service MUST stay disabled and NOT be started, while old unit & links are retired!
            h_dis = FakeDeviceHarness(base / "disabled-rename")
            old_guard_bytes = b"[Unit]\nDescription=Old Guard\n"
            old_charge_bytes = b"[Unit]\nDescription=Old Charge\n"
            old_usb_bytes = b"[Unit]\nDescription=Old USB\n"
            tar_old = make_system_bundle_tar(
                base / "old-a",
                version="v-old",
                files={
                    "/etc/systemd/system/headless-brownout-guard.service": (old_guard_bytes, "0644"),
                    "/etc/systemd/system/headless-charge-limit.service": (old_charge_bytes, "0644"),
                    "/etc/systemd/system/headless-usb-role.service": (old_usb_bytes, "0644"),
                },
                default_enabled_services=[
                    "headless-brownout-guard.service",
                    "headless-charge-limit.service",
                    "headless-usb-role.service",
                ],
                live_restart_services=["headless-brownout-guard.service", "headless-charge-limit.service"],
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_dis.ctx), 0)

            # Simulate admin disabling headless-brownout-guard.service while leaving charge-limit & usb-role enabled.
            h_dis.active_services = {"headless-charge-limit.service", "headless-usb-role.service", "ssh.service"}
            h_dis.unit_enabled_states["headless-brownout-guard.service"] = (1, "disabled\n")
            h_dis.unit_enabled_states["headless-charge-limit.service"] = (0, "enabled\n")
            h_dis.unit_enabled_states["headless-usb-role.service"] = (0, "enabled\n")
            wants_dir = h_dis.root / "etc" / "systemd" / "system" / "multi-user.target.wants"
            wants_dir.mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/systemd/system/headless-charge-limit.service", wants_dir / "headless-charge-limit.service")
            os.symlink("/etc/systemd/system/headless-usb-role.service", wants_dir / "headless-usb-role.service")
            h_dis.commands.clear()

            tar_new = make_system_bundle_tar(
                base / "new-a",
                version="v-new",
                files={
                    "/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=New Guard\n", "0644"),
                    "/etc/systemd/system/charge-limit.service": (b"[Unit]\nDescription=New Charge\n", "0644"),
                    "/etc/systemd/system/usb-role.service": (b"[Unit]\nDescription=New USB\n", "0644"),
                },
                default_enabled_services=[
                    "brownout-guard.service",
                    "charge-limit.service",
                    "usb-role.service",
                ],
                live_restart_services=["brownout-guard.service", "charge-limit.service", "headless-usb-role.service"],
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_dis.ctx), 0)

            # Admin-disabled brownout-guard MUST NOT be enabled or restarted!
            self.assertNotIn(["systemctl", "enable", "brownout-guard.service"], h_dis.commands)
            self.assertNotIn(["systemctl", "restart", "brownout-guard.service"], h_dis.commands)
            # Enabled units carry over cleanly!
            self.assertIn(["systemctl", "enable", "charge-limit.service"], h_dis.commands)
            self.assertIn(["systemctl", "enable", "usb-role.service"], h_dis.commands)
            # Legacy retired units disabled and dangling .wants symlinks pruned!
            self.assertIn(["systemctl", "disable", "headless-brownout-guard.service"], h_dis.commands)
            self.assertIn(["systemctl", "disable", "headless-charge-limit.service"], h_dis.commands)
            self.assertIn(["systemctl", "disable", "headless-usb-role.service"], h_dis.commands)
            self.assertFalse((wants_dir / "headless-charge-limit.service").is_symlink())
            self.assertFalse((wants_dir / "headless-usb-role.service").is_symlink())
            # Legacy protected unit MUST NEVER be stopped or restarted!
            self.assertNotIn(["systemctl", "stop", "headless-usb-role.service"], h_dis.commands)
            self.assertNotIn(["systemctl", "restart", "headless-usb-role.service"], h_dis.commands)

            # B. Active & enabled headless-brownout-guard.service -> stopped BEFORE brownout-guard.service starts!
            h_act = FakeDeviceHarness(base / "active-handoff")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_act.ctx), 0)
            h_act.active_services = {"headless-brownout-guard.service", "ssh.service"}
            h_act.unit_enabled_states["headless-brownout-guard.service"] = (0, "enabled\n")
            wants_act = h_act.root / "etc" / "systemd" / "system" / "multi-user.target.wants"
            wants_act.mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/systemd/system/headless-brownout-guard.service", wants_act / "headless-brownout-guard.service")
            h_act.commands.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_act.ctx), 0)
            idx_en_new = h_act.commands.index(["systemctl", "enable", "brownout-guard.service"])
            idx_stop_old = h_act.commands.index(["systemctl", "stop", "headless-brownout-guard.service"])
            idx_dis_old = h_act.commands.index(["systemctl", "disable", "headless-brownout-guard.service"])
            idx_rst_new = h_act.commands.index(["systemctl", "restart", "brownout-guard.service"])
            reload_indices = [i for i, c in enumerate(h_act.commands) if c == ["systemctl", "daemon-reload"]]
            self.assertGreaterEqual(len(reload_indices), 2)
            # Successor is enabled BEFORE predecessor is disabled, while old daemon is stopped BEFORE new daemon starts!
            self.assertLess(reload_indices[0], idx_en_new)
            self.assertLess(idx_en_new, idx_dis_old)
            self.assertLess(idx_stop_old, reload_indices[-1])
            self.assertLess(idx_dis_old, reload_indices[-1])
            self.assertLess(reload_indices[-1], idx_rst_new)
            self.assertFalse((wants_act / "headless-brownout-guard.service").is_symlink())
            self.assertFalse((h_act.root / "etc" / "systemd" / "system" / "headless-brownout-guard.service").exists())

            # C. Masked headless-brownout-guard.service -> /dev/null carries mask over to brownout-guard.service!
            h_msk = FakeDeviceHarness(base / "masked-rename")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_msk.ctx), 0)
            old_guard_p = h_msk.root / "etc" / "systemd" / "system" / "headless-brownout-guard.service"
            old_guard_p.unlink()
            os.symlink("/dev/null", old_guard_p)
            h_msk.commands.clear()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_msk.ctx), 0)
            new_guard_p = h_msk.root / "etc" / "systemd" / "system" / "brownout-guard.service"
            self.assertTrue(new_guard_p.is_symlink())
            self.assertEqual(os.readlink(new_guard_p), "/dev/null")
            self.assertFalse(old_guard_p.is_symlink())
            self.assertNotIn(["systemctl", "enable", "brownout-guard.service"], h_msk.commands)
            self.assertNotIn(["systemctl", "restart", "brownout-guard.service"], h_msk.commands)

            # D. v0.2.0-style upgrade without prev_manifest:
            #    headless-charge-limit.service exists on disk (retired), headless-brownout-guard.service absent (enabled & started),
            #    and legacy headless-frigate-camera.service triggers migration warning!
            h_v2 = FakeDeviceHarness(base / "v020-upgrade")
            sys_dir_v2 = h_v2.root / "etc" / "systemd" / "system"
            sys_dir_v2.mkdir(parents=True, exist_ok=True)
            (sys_dir_v2 / "headless-charge-limit.service").write_text("[Unit]\nDescription=v0.2.0\n", encoding="utf-8")
            (sys_dir_v2 / "headless-frigate-camera.service").write_text("[Unit]\nDescription=Legacy Frigate\n", encoding="utf-8")
            wants_v2 = sys_dir_v2 / "multi-user.target.wants"
            wants_v2.mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/systemd/system/headless-charge-limit.service", wants_v2 / "headless-charge-limit.service")
            h_v2.unit_enabled_states["headless-charge-limit.service"] = (0, "enabled\n")
            tar_v3 = make_system_bundle_tar(
                base / "v3-d",
                version="v0.3.0",
                files={
                    "/usr/local/bin/camera-ctl": (b"#!/usr/bin/env python3\n", "0755"),
                    "/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=Guard\n", "0644"),
                    "/etc/systemd/system/charge-limit.service": (b"[Unit]\nDescription=Charge\n", "0644"),
                },
                default_enabled_services=["brownout-guard.service", "charge-limit.service"],
                live_restart_services=["brownout-guard.service", "charge-limit.service"],
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err_v2:
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_v3), "--system-only"], ctx=h_v2.ctx), 0)
            self.assertIn(["systemctl", "disable", "headless-charge-limit.service"], h_v2.commands)
            self.assertFalse((wants_v2 / "headless-charge-limit.service").is_symlink())
            self.assertIn(["systemctl", "enable", "charge-limit.service"], h_v2.commands)
            self.assertIn(["systemctl", "enable", "brownout-guard.service"], h_v2.commands)
            self.assertIn(["systemctl", "restart", "brownout-guard.service"], h_v2.commands)
            self.assertIn("legacy Frigate systemd unit(s)", err_v2.getvalue())

    def test_renamed_optional_service_carries_over_enable_and_active_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            tar_old = make_system_bundle_tar(
                base / "bt-old",
                version="v-old",
                files={
                    "/etc/systemd/system/headless-bt.service": (b"[Unit]\nDescription=Old BT\n", "0644"),
                    "/etc/systemd/system/headless-charge-limit.service": (b"[Unit]\nDescription=Old Charge\n", "0644"),
                },
                default_enabled_services=["headless-charge-limit.service"],
                live_restart_services=["headless-charge-limit.service"],
            )
            tar_new = make_system_bundle_tar(
                base / "bt-new",
                version="v-new",
                files={
                    "/etc/systemd/system/bt-init.service": (b"[Unit]\nDescription=New BT\n", "0644"),
                    "/etc/systemd/system/charge-limit.service": (b"[Unit]\nDescription=New Charge\n", "0644"),
                },
                default_enabled_services=["charge-limit.service"],
                live_restart_services=["charge-limit.service"],
            )

            # A. Enabled + active optional headless-bt.service -> bt-init.service MUST be enabled AND started!
            h_on = FakeDeviceHarness(base / "bt-on")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_on.ctx), 0)
            h_on.active_services = {"headless-bt.service", "headless-charge-limit.service", "ssh.service"}
            h_on.unit_enabled_states["headless-bt.service"] = (0, "enabled\n")
            h_on.unit_enabled_states["headless-charge-limit.service"] = (0, "enabled\n")
            wants_on = h_on.root / "etc" / "systemd" / "system" / "multi-user.target.wants"
            wants_on.mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/systemd/system/headless-bt.service", wants_on / "headless-bt.service")
            h_on.commands.clear()

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_on.ctx), 0)
            idx_en = h_on.commands.index(["systemctl", "enable", "bt-init.service"])
            idx_stop = h_on.commands.index(["systemctl", "stop", "headless-bt.service"])
            idx_dis = h_on.commands.index(["systemctl", "disable", "headless-bt.service"])
            idx_rst = h_on.commands.index(["systemctl", "restart", "bt-init.service"])
            reload_indices = [i for i, c in enumerate(h_on.commands) if c == ["systemctl", "daemon-reload"]]
            self.assertGreaterEqual(len(reload_indices), 2)
            # bt-init.service is enabled BEFORE headless-bt.service is disabled; old daemon stops BEFORE new starts!
            self.assertLess(reload_indices[0], idx_en)
            self.assertLess(idx_en, idx_dis)
            self.assertLess(idx_stop, reload_indices[-1])
            self.assertLess(reload_indices[-1], idx_rst)
            self.assertFalse((wants_on / "headless-bt.service").is_symlink())
            self.assertFalse((h_on.root / "etc" / "systemd" / "system" / "headless-bt.service").exists())
            self.assertFalse((h_on.state / "pending-enable-services.json").exists())

            # B. Disabled + inactive optional headless-bt.service -> bt-init.service stays disabled & inactive.
            h_off = FakeDeviceHarness(base / "bt-off")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_off.ctx), 0)
            h_off.active_services = {"ssh.service"}
            h_off.unit_enabled_states["headless-bt.service"] = (1, "disabled\n")
            h_off.commands.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_off.ctx), 0)
            self.assertNotIn(["systemctl", "enable", "bt-init.service"], h_off.commands)
            self.assertNotIn(["systemctl", "restart", "bt-init.service"], h_off.commands)
            self.assertFalse((h_off.state / "pending-enable-services.json").exists())

            # C. Disabled + manually active headless-bt.service -> NOT enabled, DOES start bt-init.service!
            h_man = FakeDeviceHarness(base / "bt-manual")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_man.ctx), 0)
            h_man.active_services = {"headless-bt.service", "ssh.service"}
            h_man.unit_enabled_states["headless-bt.service"] = (1, "disabled\n")
            h_man.commands.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_man.ctx), 0)
            self.assertIn(["systemctl", "stop", "headless-bt.service"], h_man.commands)
            self.assertNotIn(["systemctl", "enable", "bt-init.service"], h_man.commands)
            self.assertIn(["systemctl", "restart", "bt-init.service"], h_man.commands)

    def test_interrupted_rename_upgrade_preserves_admin_disable_and_bt_handoff_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            tar_old = make_system_bundle_tar(
                base / "int-old",
                version="v-old",
                files={
                    "/etc/systemd/system/headless-mount-vendor.service": (b"[Unit]\nDescription=Old Mount\n", "0644"),
                    "/etc/systemd/system/headless-brownout-guard.service": (b"[Unit]\nDescription=Old Guard\n", "0644"),
                    "/etc/systemd/system/headless-bt.service": (b"[Unit]\nDescription=Old BT\n", "0644"),
                },
                default_enabled_services=["headless-mount-vendor.service", "headless-brownout-guard.service"],
                live_restart_services=["headless-brownout-guard.service"],
            )
            tar_new = make_system_bundle_tar(
                base / "int-new",
                version="v-new",
                files={
                    "/etc/systemd/system/mount-vendor.service": (b"[Unit]\nDescription=New Mount\n", "0644"),
                    "/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=New Guard\n", "0644"),
                    "/etc/systemd/system/bt-init.service": (b"[Unit]\nDescription=New BT\n", "0644"),
                },
                default_enabled_services=["mount-vendor.service", "brownout-guard.service"],
                live_restart_services=["brownout-guard.service"],
            )

            # A. Crash AFTER replacement units landed and legacy units were retired, BEFORE manifest commit!
            #    Use a symlink-creating fake systemctl so we assert real on-disk .wants/ state AT the crash point!
            h_a = FakeDeviceHarness(base / "crash-before-manifest")
            wants_a = h_a.root / "etc" / "systemd" / "system" / "multi-user.target.wants"
            wants_a.mkdir(parents=True, exist_ok=True)
            base_run_a = h_a.ctx.run_cmd

            def stateful_systemctl_a(cmd: list[str], **kwargs):
                res = base_run_a(cmd, **kwargs)
                if cmd[:2] == ["systemctl", "enable"] and len(cmd) >= 3 and res.returncode == 0:
                    u = cmd[2]
                    link = wants_a / u
                    if not link.is_symlink():
                        os.symlink(f"/etc/systemd/system/{u}", link)
                elif cmd[:2] == ["systemctl", "disable"] and len(cmd) >= 3:
                    u = cmd[2]
                    link = wants_a / u
                    if link.is_symlink():
                        link.unlink()
                return res

            h_a.ctx.run_cmd = stateful_systemctl_a
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_a.ctx), 0)
            os.symlink("/etc/systemd/system/headless-bt.service", wants_a / "headless-bt.service")
            (wants_a / "headless-brownout-guard.service").unlink()
            h_a.active_services = {"headless-mount-vendor.service", "headless-bt.service", "ssh.service"}
            h_a.unit_enabled_states["headless-mount-vendor.service"] = (0, "enabled\n")
            h_a.unit_enabled_states["headless-brownout-guard.service"] = (1, "disabled\n")
            h_a.unit_enabled_states["headless-bt.service"] = (0, "enabled\n")
            h_a.commands.clear()

            with tempfile.TemporaryDirectory() as s1:
                hupd.extract_tar_zst(tar_new, pathlib.Path(s1), ctx=h_a.ctx)
                b1 = hupd.validate_system_bundle_dir(pathlib.Path(s1), installed_device="raven", ctx=h_a.ctx)
                with mock.patch.object(
                    hupd,
                    "_persist_installed_system_manifest",
                    side_effect=hupd.UpdateError("simulated crash before manifest commit"),
                ):
                    with self.assertRaises(hupd.UpdateError):
                        hupd.apply_system_bundle(h_a.ctx, b1)

            # AT THE CRASH POINT: boot-critical mount-vendor.service and optional bt-init.service are
            # ALREADY enabled on disk (reboot-safe!), while admin-disabled brownout-guard.service is NOT!
            self.assertTrue((h_a.root / "etc" / "systemd" / "system" / "mount-vendor.service").is_file())
            self.assertTrue((h_a.root / "etc" / "systemd" / "system" / "brownout-guard.service").is_file())
            self.assertTrue((wants_a / "mount-vendor.service").is_symlink())
            self.assertTrue((wants_a / "bt-init.service").is_symlink())
            self.assertFalse((wants_a / "brownout-guard.service").is_symlink())
            self.assertFalse((h_a.root / "etc" / "systemd" / "system" / "headless-mount-vendor.service").exists())
            self.assertFalse((h_a.root / "etc" / "systemd" / "system" / "headless-brownout-guard.service").exists())
            self.assertFalse((h_a.root / "etc" / "systemd" / "system" / "headless-bt.service").exists())
            self.assertTrue((h_a.state / "pending-enable-services.json").is_file())

            # Simulate headless-bt already stopped on retry -> retry MUST still honor admin disable on
            # brownout-guard AND complete active start handoff to bt-init!
            h_a.active_services = {"ssh.service"}
            h_a.unit_enabled_states["brownout-guard.service"] = (1, "disabled\n")
            h_a.commands.clear()
            with tempfile.TemporaryDirectory() as s2:
                hupd.extract_tar_zst(tar_new, pathlib.Path(s2), ctx=h_a.ctx)
                b2 = hupd.validate_system_bundle_dir(pathlib.Path(s2), installed_device="raven", ctx=h_a.ctx)
                hupd.apply_system_bundle(h_a.ctx, b2)

            self.assertNotIn(["systemctl", "enable", "brownout-guard.service"], h_a.commands)
            self.assertNotIn(["systemctl", "restart", "brownout-guard.service"], h_a.commands)
            self.assertFalse((wants_a / "brownout-guard.service").is_symlink())
            self.assertTrue((wants_a / "mount-vendor.service").is_symlink())
            self.assertTrue((wants_a / "bt-init.service").is_symlink())
            self.assertIn(["systemctl", "restart", "bt-init.service"], h_a.commands)
            self.assertFalse((h_a.state / "pending-enable-services.json").exists())

            # B. No prior manifest (v0.2.0-style) crash mid-Step 1 right after writing brownout-guard.service
            #    while headless-brownout-guard.service is still on disk -> retry MUST NOT enable/start it!
            h_b = FakeDeviceHarness(base / "crash-mid-step1")
            sys_b = h_b.root / "etc" / "systemd" / "system"
            sys_b.mkdir(parents=True, exist_ok=True)
            (sys_b / "headless-brownout-guard.service").write_text("[Unit]\nDescription=Old Guard\n", encoding="utf-8")
            h_b.active_services = {"ssh.service"}
            h_b.unit_enabled_states["headless-brownout-guard.service"] = (1, "disabled\n")

            real_atomic = hupd.atomic_write_bytes
            wrote_guard = False

            def fail_after_guard(dst: pathlib.Path, data: bytes, mode: int, **kwargs):
                nonlocal wrote_guard
                real_atomic(dst, data, mode, **kwargs)
                if dst.name == "brownout-guard.service":
                    wrote_guard = True
                    raise hupd.UpdateError("simulated mid-Step-1 crash after brownout-guard.service")

            with tempfile.TemporaryDirectory() as s3:
                hupd.extract_tar_zst(tar_new, pathlib.Path(s3), ctx=h_b.ctx)
                b3 = hupd.validate_system_bundle_dir(pathlib.Path(s3), installed_device="raven", ctx=h_b.ctx)
                with mock.patch.object(hupd, "atomic_write_bytes", side_effect=fail_after_guard):
                    with self.assertRaises(hupd.UpdateError):
                        hupd.apply_system_bundle(h_b.ctx, b3)
            self.assertTrue(wrote_guard)
            self.assertTrue((sys_b / "brownout-guard.service").is_file())
            self.assertTrue((sys_b / "headless-brownout-guard.service").is_file())

            h_b.unit_enabled_states["brownout-guard.service"] = (1, "disabled\n")
            h_b.commands.clear()
            with tempfile.TemporaryDirectory() as s4:
                hupd.extract_tar_zst(tar_new, pathlib.Path(s4), ctx=h_b.ctx)
                b4 = hupd.validate_system_bundle_dir(pathlib.Path(s4), installed_device="raven", ctx=h_b.ctx)
                hupd.apply_system_bundle(h_b.ctx, b4)
            self.assertNotIn(["systemctl", "enable", "brownout-guard.service"], h_b.commands)
            self.assertNotIn(["systemctl", "restart", "brownout-guard.service"], h_b.commands)
            self.assertIn(["systemctl", "disable", "headless-brownout-guard.service"], h_b.commands)
            self.assertFalse((h_b.state / "pending-enable-services.json").exists())

    def test_legacy_frigate_executables_preserved_until_migration_and_deleted_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            tar_old = make_system_bundle_tar(
                base / "frig-old",
                version="v-old",
                files={
                    "/usr/local/bin/headless-tpu.py": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/bin/headless-camera.py": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/bin/headless-mfc-encode.py": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/sbin/headless-mount-vendor.py": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/bin/headless-status.py": (b"#!/usr/bin/env python3\n", "0755"),
                },
            )
            tar_new = make_system_bundle_tar(
                base / "frig-new",
                version="v-new",
                files={
                    "/usr/local/bin/tpu-ctl": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/bin/camera-ctl": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/bin/mfc-encode": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/sbin/mount-vendor": (b"#!/usr/bin/env python3\n", "0755"),
                    "/usr/local/bin/hw-status": (b"#!/usr/bin/env python3\n", "0755"),
                },
            )

            # A. Legacy Frigate unit present -> preserve the 4 Frigate dependency CLIs, delete unrelated orphans!
            h_frig = FakeDeviceHarness(base / "with-frigate")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_frig.ctx), 0)
            sys_f = h_frig.root / "etc" / "systemd" / "system"
            sys_f.mkdir(parents=True, exist_ok=True)
            (sys_f / "headless-frigate-camera.service").write_text("[Unit]\nDescription=Legacy Frigate\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err_f:
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_frig.ctx), 0)
            for kept in (
                "usr/local/bin/headless-tpu.py",
                "usr/local/bin/headless-camera.py",
                "usr/local/bin/headless-mfc-encode.py",
                "usr/local/sbin/headless-mount-vendor.py",
            ):
                self.assertTrue((h_frig.root / kept).is_file(), f"expected {kept} to be preserved")
            self.assertFalse((h_frig.root / "usr/local/bin/headless-status.py").exists())
            self.assertIn("preserving legacy Frigate dependency", err_f.getvalue())

            # B. No legacy Frigate units (only completed bootstrap unit with done stamp) -> all 4 deleted cleanly!
            h_clean = FakeDeviceHarness(base / "without-frigate")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h_clean.ctx), 0)
            sys_c = h_clean.root / "etc" / "systemd" / "system"
            sys_c.mkdir(parents=True, exist_ok=True)
            (sys_c / "headless-frigate-bootstrap.service").write_text("[Unit]\nDescription=Done\n", encoding="utf-8")
            (h_clean.state / "frigate-bootstrap-done").write_text("", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_new), "--system-only"], ctx=h_clean.ctx), 0)
            for gone in (
                "usr/local/bin/headless-tpu.py",
                "usr/local/bin/headless-camera.py",
                "usr/local/bin/headless-mfc-encode.py",
                "usr/local/sbin/headless-mount-vendor.py",
                "usr/local/bin/headless-status.py",
            ):
                self.assertFalse((h_clean.root / gone).exists(), f"expected {gone} to be deleted")

    def test_v020_stock_and_customized_udev_rule_usb_role_migration(self) -> None:
        stock_usb_rule = (
            b"# Serialize typec and udc role events through systemd (never block udev workers).\n"
            b'ACTION=="change|add", SUBSYSTEM=="typec", RUN+="/usr/bin/systemctl start --no-block headless-usb-role.service"\n'
            b'ACTION=="change|add", SUBSYSTEM=="udc",   RUN+="/usr/bin/systemctl start --no-block headless-usb-role.service"\n'
            b"\n"
            b"# Tie serial-getty@ttyGS0 lifecycle directly to the USB ACM gadget tty device.\n"
            b'SUBSYSTEM=="tty", KERNEL=="ttyGS0", TAG+="systemd", ENV{SYSTEMD_WANTS}+="serial-getty@ttyGS0.service"\n'
        )
        stock_disp_rule = (
            b"# Trigger a dedicated per-card systemd unit for every DRM card char device\n"
            b'# (ENV{DEVTYPE}=="drm_minor" excludes connector sysfs nodes like card0-DSI-1).\n'
            b'# Match add|change so systemd keeps TAG+="systemd" across DRM hotplug change events.\n'
            b'ACTION=="add|change", SUBSYSTEM=="drm", ENV{DEVTYPE}=="drm_minor", KERNEL=="card[0-9]*", '
            b'TAG+="systemd", ENV{SYSTEMD_WANTS}+="headless-display-off@%k.service"\n'
        )
        stock_ci_dropin = (
            b"[Service]\n"
            b"# Work around cloud-init <= 25.1.4 crashing with IsADirectoryError (EISDIR)\n"
            b"# when reading /sys/class/net/<iface>/device/device on stacked netdevs (e.g. wpan0).\n"
            b"ExecStart=\n"
            b"ExecStart=/usr/bin/python3 /usr/local/sbin/headless-cloud-init.py --all-stages\n"
        )
        stock_usb_unit = (
            b"[Unit]\n"
            b"Description=Reconcile USB-C Dual-Role gadget state (host vs laptop recovery console)\n"
            b"After=sys-kernel-config.mount\n"
            b"# USB-C PD docks emit bursts of >5 typec change uevents within 2 seconds during\n"
            b"# plug-in and DR_Swap; never throttle reconciliation with systemd's default burst limit.\n"
            b"StartLimitIntervalSec=0\n"
            b"\n"
            b"[Service]\n"
            b"Type=oneshot\n"
            b"ExecStart=/usr/local/sbin/headless-usb-role.sh\n"
            b"\n"
            b"[Install]\n"
            b"WantedBy=multi-user.target\n"
        )
        stock_disp_unit = (
            b"[Unit]\n"
            b"Description=Power off bootloader splash display panel on /dev/dri/%i via DRM KMS\n"
            b"After=dev-dri-%i.device\n"
            b"\n"
            b"[Service]\n"
            b"Type=oneshot\n"
            b"TimeoutStartSec=30\n"
            b"ExecStart=/usr/bin/python3 /usr/local/sbin/headless-display-off.py --card /dev/dri/%i\n"
        )
        new_usb_rule = stock_usb_rule.replace(b"headless-usb-role.service", b"usb-role.service")
        new_disp_rule = stock_disp_rule.replace(b"headless-display-off@%k.service", b"display-off@%k.service")
        new_ci_dropin = stock_ci_dropin.replace(b"/usr/local/sbin/headless-cloud-init.py", b"/usr/local/sbin/cloud-init-lite")
        new_usb_unit = stock_usb_unit.replace(b"/usr/local/sbin/headless-usb-role.sh", b"/usr/local/sbin/usb-role")
        new_disp_unit = stock_disp_unit.replace(b"/usr/local/sbin/headless-display-off.py", b"/usr/local/sbin/display-off")

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            tar_new = make_system_bundle_tar(
                base / "v030",
                version="v0.3.0",
                files={
                    "/etc/udev/rules.d/90-headless-usb-role.rules": (new_usb_rule, "0644"),
                    "/etc/udev/rules.d/90-headless-display-off.rules": (new_disp_rule, "0644"),
                    "/etc/systemd/system/cloud-init-main.service.d/10-headless-eisdir.conf": (new_ci_dropin, "0644"),
                    "/etc/systemd/system/usb-role.service": (new_usb_unit, "0644"),
                    "/etc/systemd/system/display-off@.service": (new_disp_unit, "0644"),
                },
                default_enabled_services=["usb-role.service"],
                live_restart_services=[],
            )

            # A. Stock v0.2.0 (no prior manifest) -> upgrades stock rules/drop-ins in-place & removes legacy units!
            h_stock = FakeDeviceHarness(base / "stock-v020")
            udev_s = h_stock.root / "etc" / "udev" / "rules.d"
            sys_s = h_stock.root / "etc" / "systemd" / "system"
            ci_s = sys_s / "cloud-init-main.service.d"
            udev_s.mkdir(parents=True, exist_ok=True)
            ci_s.mkdir(parents=True, exist_ok=True)
            (udev_s / "90-headless-usb-role.rules").write_bytes(stock_usb_rule)
            (udev_s / "90-headless-display-off.rules").write_bytes(stock_disp_rule)
            (ci_s / "10-headless-eisdir.conf").write_bytes(stock_ci_dropin)
            (sys_s / "headless-usb-role.service").write_bytes(stock_usb_unit)
            (sys_s / "headless-display-off@.service").write_bytes(stock_disp_unit)

            with tempfile.TemporaryDirectory() as s1:
                hupd.extract_tar_zst(tar_new, pathlib.Path(s1), ctx=h_stock.ctx)
                b_stock = hupd.validate_system_bundle_dir(pathlib.Path(s1), installed_device="raven", ctx=h_stock.ctx)
                res_stock = hupd.apply_system_bundle(h_stock.ctx, b_stock)

            self.assertEqual(res_stock["conffile_new_files"], [])
            self.assertEqual((udev_s / "90-headless-usb-role.rules").read_bytes(), new_usb_rule)
            self.assertEqual((udev_s / "90-headless-display-off.rules").read_bytes(), new_disp_rule)
            self.assertEqual((ci_s / "10-headless-eisdir.conf").read_bytes(), new_ci_dropin)
            self.assertFalse((sys_s / "headless-usb-role.service").exists())
            self.assertFalse((sys_s / "headless-display-off@.service").exists())
            self.assertIn(["udevadm", "control", "--reload-rules"], h_stock.commands)
            self.assertIn(["systemctl", "enable", "usb-role.service"], h_stock.commands)

            # B. Customized v0.2.0 udev rule -> preserves user's rule, writes .headless-new, AND replaces
            #    stock headless-usb-role.service with alias symlink -> usb-role.service to serialize!
            h_cust = FakeDeviceHarness(base / "custom-v020")
            udev_c = h_cust.root / "etc" / "udev" / "rules.d"
            sys_c = h_cust.root / "etc" / "systemd" / "system"
            udev_c.mkdir(parents=True, exist_ok=True)
            sys_c.mkdir(parents=True, exist_ok=True)
            custom_usb_rule = stock_usb_rule + b"# user custom rule\n"
            (udev_c / "90-headless-usb-role.rules").write_bytes(custom_usb_rule)
            (sys_c / "headless-usb-role.service").write_bytes(stock_usb_unit)

            with tempfile.TemporaryDirectory() as s2:
                hupd.extract_tar_zst(tar_new, pathlib.Path(s2), ctx=h_cust.ctx)
                b_cust = hupd.validate_system_bundle_dir(pathlib.Path(s2), installed_device="raven", ctx=h_cust.ctx)
                with contextlib.redirect_stderr(io.StringIO()):
                    res_cust = hupd.apply_system_bundle(h_cust.ctx, b_cust)

            self.assertEqual((udev_c / "90-headless-usb-role.rules").read_bytes(), custom_usb_rule)
            self.assertIn("/etc/udev/rules.d/90-headless-usb-role.rules.headless-new", res_cust["conffile_new_files"])
            self.assertTrue((sys_c / "headless-usb-role.service").is_symlink())
            self.assertEqual(os.readlink(sys_c / "headless-usb-role.service"), "usb-role.service")
            self.assertEqual(res_cust["aliased_legacy_services"], ["headless-usb-role.service->usb-role.service"])

            # Once the operator merges the udev rule and re-applies, the alias symlink is removed cleanly
            # WITHOUT calling `systemctl disable headless-usb-role.service` (which would disable usb-role.service)!
            (udev_c / "90-headless-usb-role.rules").write_bytes(new_usb_rule)
            h_cust.commands.clear()
            with tempfile.TemporaryDirectory() as s3:
                hupd.extract_tar_zst(tar_new, pathlib.Path(s3), ctx=h_cust.ctx)
                b_cust2 = hupd.validate_system_bundle_dir(pathlib.Path(s3), installed_device="raven", ctx=h_cust.ctx)
                res_cust2 = hupd.apply_system_bundle(h_cust.ctx, b_cust2)
            self.assertFalse((sys_c / "headless-usb-role.service").exists())
            self.assertFalse((sys_c / "headless-usb-role.service").is_symlink())
            self.assertIn("/etc/systemd/system/headless-usb-role.service", res_cust2["removed_orphans"])
            self.assertNotIn(["systemctl", "disable", "headless-usb-role.service"], h_cust.commands)
            self.assertNotIn(["systemctl", "stop", "headless-usb-role.service"], h_cust.commands)

    def test_critical_service_enable_failure_aborts_before_retiring_or_switching_slot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            # A. Renamed boot-critical mount-vendor.service fails `systemctl enable` during inactive-ab apply ->
            #    MUST abort with non-zero rc, leave headless-mount-vendor.service enabled & intact,
            #    keep legacy executable on disk, and NEVER switch A/B slot!
            boot_v2 = make_boot_bundle_tar(base / "boot-v2", kver="6.1.99-headless-v2", kernel_tag=b"CRIT_V2")
            tar_old = make_system_bundle_tar(
                base / "crit-old",
                version="v-old",
                files={
                    "/usr/local/sbin/headless-mount-vendor.py": (b"#!/usr/bin/env python3\n", "0755"),
                    "/etc/systemd/system/headless-mount-vendor.service": (b"[Unit]\nDescription=Old Mount\n", "0644"),
                },
                default_enabled_services=["headless-mount-vendor.service"],
            )
            tar_new = make_system_bundle_tar(
                base / "crit-new",
                version="v-new",
                files={
                    "/usr/local/sbin/mount-vendor": (b"#!/usr/bin/env python3\n", "0755"),
                    "/etc/systemd/system/mount-vendor.service": (b"[Unit]\nDescription=New Mount\n", "0644"),
                },
                default_enabled_services=["mount-vendor.service"],
            )

            h = FakeDeviceHarness(base / "crit-fail", inactive_kind="headless-phone", vbmeta_inactive_flags=0x2)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_old), "--system-only"], ctx=h.ctx), 0)
            wants_c = h.root / "etc" / "systemd" / "system" / "sysinit.target.wants"
            wants_c.mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/systemd/system/headless-mount-vendor.service", wants_c / "headless-mount-vendor.service")
            h.unit_enabled_states["headless-mount-vendor.service"] = (0, "enabled\n")
            base_run = h.ctx.run_cmd

            def fail_mount_vendor_enable(cmd: list[str], **kwargs):
                if cmd[:3] == ["systemctl", "enable", "mount-vendor.service"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "simulated enable failure")
                return base_run(cmd, **kwargs)

            h.ctx.run_cmd = fail_mount_vendor_enable
            h.commands.clear()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err_c:
                rc = hupd.main(
                    ["apply", "--boot-bundle", str(boot_v2), "--system-bundle", str(tar_new)],
                    ctx=h.ctx,
                )
            self.assertNotEqual(rc, 0)
            self.assertIn("failed to enable boot-critical service(s)", err_c.getvalue())
            # Legacy unit, its enable symlink, and its executable remain intact!
            self.assertTrue((h.root / "etc" / "systemd" / "system" / "headless-mount-vendor.service").is_file())
            self.assertTrue((wants_c / "headless-mount-vendor.service").is_symlink())
            self.assertTrue((h.root / "usr" / "local" / "sbin" / "headless-mount-vendor.py").is_file())
            self.assertNotIn(["systemctl", "disable", "headless-mount-vendor.service"], h.commands)
            # Active A/B slot MUST NOT have switched to 'b' (slot 1)!
            ab_state = bootctrl.inspect("devinfo", device_path=h.bootctrl_file, require_blkdev=False)
            self.assertEqual(ab_state["active_slot"], 0)

    def test_stock_hash_table_validity_stale_legacy_mask_and_edited_legacy_unit(self) -> None:
        # 1. Every digest in KNOWN_STOCK_PRE_MANIFEST_SHA256 must be a valid 64-char lowercase hex SHA-256!
        for path, hashes in hupd.KNOWN_STOCK_PRE_MANIFEST_SHA256.items():
            self.assertTrue(hashes, f"empty hash set for {path}")
            for digest in hashes:
                self.assertRegex(digest, r"^[0-9a-f]{64}$", f"invalid SHA-256 digest for {path}: {digest!r}")

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 2. Stale legacy mask left behind next to an already-installed unmasked successor
            #    (e.g. first hop ran old headless-update) must be dropped cleanly instead of freezing successor!
            h_stale = FakeDeviceHarness(base / "stale-mask")
            tar_v1 = make_system_bundle_tar(
                base / "stale-v1",
                version="v1",
                files={"/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=Guard v1\n", "0644")},
                default_enabled_services=["brownout-guard.service"],
            )
            tar_v2 = make_system_bundle_tar(
                base / "stale-v2",
                version="v2",
                files={"/etc/systemd/system/brownout-guard.service": (b"[Unit]\nDescription=Guard v2\n", "0644")},
                default_enabled_services=["brownout-guard.service"],
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_v1), "--system-only"], ctx=h_stale.ctx), 0)
            old_mask = h_stale.root / "etc" / "systemd" / "system" / "headless-brownout-guard.service"
            os.symlink("/dev/null", old_mask)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err_s:
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_v2), "--system-only"], ctx=h_stale.ctx), 0)
            self.assertFalse(old_mask.is_symlink())
            self.assertEqual(
                (h_stale.root / "etc" / "systemd" / "system" / "brownout-guard.service").read_bytes(),
                b"[Unit]\nDescription=Guard v2\n",
            )
            self.assertIn("removing stale legacy systemd mask", err_s.getvalue())

            # 3. User-edited legacy renamed unit on manifest-backed upgrade MUST be retired on Run 1
            #    (disabled + .wants/ pruned) while still preserving the edited unit file on disk!
            h_ed = FakeDeviceHarness(base / "edited-legacy")
            tar_ed_old = make_system_bundle_tar(
                base / "ed-old",
                version="v-old",
                files={"/etc/systemd/system/headless-charge-limit.service": (b"[Unit]\nDescription=Old\n", "0644")},
                default_enabled_services=["headless-charge-limit.service"],
            )
            tar_ed_new = make_system_bundle_tar(
                base / "ed-new",
                version="v-new",
                files={"/etc/systemd/system/charge-limit.service": (b"[Unit]\nDescription=New\n", "0644")},
                default_enabled_services=["charge-limit.service"],
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_ed_old), "--system-only"], ctx=h_ed.ctx), 0)
            old_u_file = h_ed.root / "etc" / "systemd" / "system" / "headless-charge-limit.service"
            old_u_file.write_bytes(b"[Unit]\nDescription=User Edited\n")
            wants_ed = h_ed.root / "etc" / "systemd" / "system" / "multi-user.target.wants"
            wants_ed.mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/systemd/system/headless-charge-limit.service", wants_ed / "headless-charge-limit.service")
            h_ed.commands.clear()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.main(["apply", "--system-bundle", str(tar_ed_new), "--system-only"], ctx=h_ed.ctx), 0)
            self.assertTrue(old_u_file.is_file())
            self.assertEqual(old_u_file.read_bytes(), b"[Unit]\nDescription=User Edited\n")
            self.assertIn(["systemctl", "disable", "headless-charge-limit.service"], h_ed.commands)
            self.assertFalse((wants_ed / "headless-charge-limit.service").is_symlink())

    def test_android_compat_sysctl_overlay_ci_and_pre_manifest_upgrade(self) -> None:
        sysctl_file = REPO_ROOT / "rootfs" / "overlay" / "etc" / "sysctl.d" / "90-headless-phone.conf"
        raw = sysctl_file.read_bytes()
        self.assertNotIn(b"\r\n", raw, "CRLF detected in 90-headless-phone.conf")
        lines = raw.decode("utf-8").splitlines()
        self.assertIn("net.ipv4.ping_group_range = 0 2147483647", lines)
        self.assertIn("kernel.pid_max = 32768", lines)
        self.assertIn("vm.max_map_count = 1048576", lines)

        ci_txt = (REPO_ROOT / ".github" / "actions" / "build-rootfs-debian" / "action.yml").read_text(encoding="utf-8")
        self.assertIn("/usr/lib/sysctl.d/90-headless-phone.conf", ci_txt)
        self.assertIn("net.ipv4.ping_group_range = 0 2147483647", ci_txt)
        self.assertIn("kernel.pid_max = 32768", ci_txt)
        self.assertIn("vm.max_map_count = 1048576", ci_txt)

        old_stock_sysctl = (
            b"# Allow unprivileged users (e.g. pixel) and rootless containers to open ICMP\n"
            b"# echo sockets via ping without needing SUID root or CAP_NET_RAW file xattrs.\n"
            b"net.ipv4.ping_group_range = 0 2147483647\n"
        )
        self.assertIn(
            hashlib.sha256(old_stock_sysctl).hexdigest(),
            hupd.KNOWN_STOCK_PRE_MANIFEST_SHA256["/etc/sysctl.d/90-headless-phone.conf"],
        )

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            tar_new = make_system_bundle_tar(
                base / "sysctl-bundle",
                version="v0.4.0",
                files={"/etc/sysctl.d/90-headless-phone.conf": (raw, "0644")},
            )

            # Pre-manifest stock file upgrades in-place without writing .headless-new
            h_stock = FakeDeviceHarness(base / "stock")
            dst_stock = h_stock.root / "etc" / "sysctl.d" / "90-headless-phone.conf"
            dst_stock.parent.mkdir(parents=True, exist_ok=True)
            dst_stock.write_bytes(old_stock_sysctl)
            with tempfile.TemporaryDirectory() as s1, contextlib.redirect_stdout(io.StringIO()):
                hupd.extract_tar_zst(tar_new, pathlib.Path(s1), ctx=h_stock.ctx)
                b1 = hupd.validate_system_bundle_dir(pathlib.Path(s1), installed_device="raven", ctx=h_stock.ctx)
                res_stock = hupd.apply_system_bundle(h_stock.ctx, b1)
            self.assertEqual(res_stock["conffile_new_files"], [])
            self.assertEqual(dst_stock.read_bytes(), raw)
            # Non-root staging harness MUST NOT execute host sysctl
            self.assertFalse(res_stock["sysctl_reloaded"])
            self.assertFalse(any("sysctl" in (c[0] if c else "") for c in h_stock.commands))

            # Pre-manifest user-edited file is preserved untouched and writes .headless-new
            h_cust = FakeDeviceHarness(base / "cust")
            dst_cust = h_cust.root / "etc" / "sysctl.d" / "90-headless-phone.conf"
            dst_cust.parent.mkdir(parents=True, exist_ok=True)
            custom_bytes = old_stock_sysctl + b"# local edit\n"
            dst_cust.write_bytes(custom_bytes)
            with tempfile.TemporaryDirectory() as s2, contextlib.redirect_stderr(io.StringIO()):
                hupd.extract_tar_zst(tar_new, pathlib.Path(s2), ctx=h_cust.ctx)
                b2 = hupd.validate_system_bundle_dir(pathlib.Path(s2), installed_device="raven", ctx=h_cust.ctx)
                res_cust = hupd.apply_system_bundle(h_cust.ctx, b2)
            self.assertEqual(dst_cust.read_bytes(), custom_bytes)
            self.assertEqual(res_cust["conffile_new_files"], ["/etc/sysctl.d/90-headless-phone.conf.headless-new"])
            self.assertFalse(res_cust["sysctl_reloaded"])

            # Manifest-backed device where an admin restored the legacy 3-line file beside a
            # staged .headless-new sidecar MUST keep the active file untouched (never clobbering
            # a deliberate local revert); --overwrite-configs explicitly adopts the staged defaults.
            h_rev = FakeDeviceHarness(base / "preserve-revert-with-sidecar")
            dst_rev = h_rev.root / "etc" / "sysctl.d" / "90-headless-phone.conf"
            sc_rev = h_rev.root / "etc" / "sysctl.d" / "90-headless-phone.conf.headless-new"
            dst_rev.parent.mkdir(parents=True, exist_ok=True)
            dst_rev.write_bytes(old_stock_sysctl)
            sc_rev.write_bytes(raw)
            (h_rev.state / "installed-system-manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "device": "raven",
                        "version": "v0.4.0",
                        "git_sha": "abcdef123456",
                        "built_at": "2026-12-05T04:00:00Z",
                        "installed_at": "2026-12-06T00:00:00Z",
                        "files": [
                            {
                                "path": "/etc/sysctl.d/90-headless-phone.conf",
                                "type": "file",
                                "mode": "0644",
                                "sha256": hashlib.sha256(raw).hexdigest(),
                                "size": len(raw),
                                "conffile": True,
                            }
                        ],
                        "default_enabled_services": [],
                        "pending_enable_services": [],
                        "pending_handoff_services": [],
                        "enable_txn_seq": 0,
                        "live_restart_services": [],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with (
                tempfile.TemporaryDirectory() as s_r1,
                mock.patch.object(hupd, "_is_live_root", return_value=True),
                mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                hupd.extract_tar_zst(tar_new, pathlib.Path(s_r1), ctx=h_rev.ctx)
                b_r1 = hupd.validate_system_bundle_dir(pathlib.Path(s_r1), installed_device="raven", ctx=h_rev.ctx)
                res_r1 = hupd.apply_system_bundle(h_rev.ctx, b_r1)
            self.assertEqual(dst_rev.read_bytes(), old_stock_sysctl)
            self.assertEqual(res_r1["conffile_new_files"], ["/etc/sysctl.d/90-headless-phone.conf.headless-new"])
            self.assertTrue(sc_rev.is_file())
            self.assertFalse(res_r1["sysctl_reloaded"])

            with (
                tempfile.TemporaryDirectory() as s_r2,
                mock.patch.object(hupd, "_is_live_root", return_value=True),
                mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                hupd.extract_tar_zst(tar_new, pathlib.Path(s_r2), ctx=h_rev.ctx)
                b_r2 = hupd.validate_system_bundle_dir(pathlib.Path(s_r2), installed_device="raven", ctx=h_rev.ctx)
                res_r2 = hupd.apply_system_bundle(h_rev.ctx, b_r2, overwrite_configs=True)
            self.assertEqual(dst_rev.read_bytes(), raw)
            self.assertTrue(res_r2["sysctl_reloaded"])
            self.assertIn(["/usr/sbin/sysctl", "--system"], h_rev.commands)

    def test_sysctl_live_reload_resolution_guards_and_error_handling(self) -> None:
        # 1. Binary lookup checks Debian /usr/sbin/sysctl, /sbin/sysctl, PATH, then systemd-sysctl
        self.assertEqual(
            hupd._find_sysctl_reload_cmd(which=lambda _n: None, is_exec=lambda p: p == "/usr/sbin/sysctl"),
            ["/usr/sbin/sysctl", "--system"],
        )
        self.assertEqual(
            hupd._find_sysctl_reload_cmd(which=lambda _n: None, is_exec=lambda p: p == "/sbin/sysctl"),
            ["/sbin/sysctl", "--system"],
        )
        self.assertEqual(
            hupd._find_sysctl_reload_cmd(
                which=lambda n: "/opt/bin/sysctl" if n == "sysctl" else None,
                is_exec=lambda _p: False,
            ),
            ["/opt/bin/sysctl", "--system"],
        )
        self.assertEqual(
            hupd._find_sysctl_reload_cmd(
                which=lambda _n: None,
                is_exec=lambda p: p == "/usr/lib/systemd/systemd-sysctl",
            ),
            ["/usr/lib/systemd/systemd-sysctl"],
        )
        self.assertIsNone(hupd._find_sysctl_reload_cmd(which=lambda _n: None, is_exec=lambda _p: False))

        # 1b. _is_live_root strictly rejects Windows and non-'/' paths (including symlink aliases)
        with mock.patch.object(hupd.os, "name", "nt"):
            self.assertFalse(hupd._is_live_root(pathlib.Path("/")))
        with mock.patch.object(hupd.os, "name", "posix"):
            self.assertTrue(hupd._is_live_root(pathlib.PurePosixPath("/")))  # type: ignore[arg-type]
            self.assertFalse(hupd._is_live_root(pathlib.PurePosixPath("/tmp/staging")))  # type: ignore[arg-type]
            self.assertFalse(hupd._is_live_root(pathlib.PurePosixPath("/tmp/link-to-root")))  # type: ignore[arg-type]

        # 2. Direct _reload_live_sysctls guards: non-root target, dry-run, unprivileged POSIX, rc!=0, OSError
        ran: list[list[str]] = []

        def ok_run(cmd: list[str], **_kwargs):
            ran.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as td:
            non_root_ctx = hupd.UpdateContext(root_dir=pathlib.Path(td), require_root=False, run_cmd=ok_run)
            with (
                mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertFalse(hupd._reload_live_sysctls(non_root_ctx, dry_run=False))
            self.assertEqual(ran, [])

        live_ctx = hupd.UpdateContext(root_dir=pathlib.Path("/"), require_root=False, run_cmd=ok_run)
        with (
            mock.patch.object(hupd, "_is_live_root", return_value=True),
            mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
        ):
            self.assertFalse(hupd._reload_live_sysctls(live_ctx, dry_run=True))
            self.assertEqual(ran, [])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(hupd._reload_live_sysctls(live_ctx, dry_run=False))
            self.assertEqual(ran, [["/usr/sbin/sysctl", "--system"]])

        # Unprivileged POSIX execution when require_root=True skips cleanly without running sysctl
        ran.clear()
        priv_ctx = hupd.UpdateContext(root_dir=pathlib.Path("/"), require_root=True, run_cmd=ok_run)
        with (
            mock.patch.object(hupd, "_is_live_root", return_value=True),
            mock.patch.object(hupd.os, "name", "posix"),
            mock.patch.object(hupd, "_is_posix_root", return_value=False),
            mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
            contextlib.redirect_stderr(io.StringIO()) as err_unpriv,
        ):
            self.assertFalse(hupd._reload_live_sysctls(priv_ctx, dry_run=False))
        self.assertEqual(ran, [])
        self.assertIn("root privileges required", err_unpriv.getvalue())

        # Non-zero exit code and OSError warn cleanly without raising
        fail_ctx = hupd.UpdateContext(
            root_dir=pathlib.Path("/"),
            require_root=False,
            run_cmd=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="permission denied"),
        )
        with (
            mock.patch.object(hupd, "_is_live_root", return_value=True),
            mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
            contextlib.redirect_stderr(io.StringIO()) as err_rc,
        ):
            self.assertFalse(hupd._reload_live_sysctls(fail_ctx, dry_run=False))
        self.assertIn("rc=1", err_rc.getvalue())

        def raise_enoent(_cmd, **_kw):
            raise FileNotFoundError("no sysctl")

        err_ctx = hupd.UpdateContext(root_dir=pathlib.Path("/"), require_root=False, run_cmd=raise_enoent)
        with (
            mock.patch.object(hupd, "_is_live_root", return_value=True),
            mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
            contextlib.redirect_stderr(io.StringIO()) as err_exc,
        ):
            self.assertFalse(hupd._reload_live_sysctls(err_ctx, dry_run=False))
        self.assertIn("failed to execute", err_exc.getvalue())

        # 3. End-to-end apply_system_bundle triggers sysctl reload ONLY when live root & sysctl file updated
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "live-sim")
            tar_v1 = make_system_bundle_tar(
                base / "v1",
                version="v1",
                files={"/etc/sysctl.d/90-headless-phone.conf": (b"kernel.pid_max = 32768\n", "0644")},
            )
            with (
                mock.patch.object(hupd, "_is_live_root", return_value=True),
                mock.patch.object(hupd, "_find_sysctl_reload_cmd", return_value=["/usr/sbin/sysctl", "--system"]),
            ):
                # Dry-run must NOT reload sysctls
                with tempfile.TemporaryDirectory() as s_dry, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_dry), ctx=h.ctx)
                    b_dry = hupd.validate_system_bundle_dir(pathlib.Path(s_dry), installed_device="raven", ctx=h.ctx)
                    res_dry = hupd.apply_system_bundle(h.ctx, b_dry, dry_run=True)
                self.assertFalse(res_dry["sysctl_reloaded"])
                self.assertNotIn(["/usr/sbin/sysctl", "--system"], h.commands)

                # Real apply reloads sysctls immediately
                with tempfile.TemporaryDirectory() as s_live, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_live), ctx=h.ctx)
                    b_live = hupd.validate_system_bundle_dir(pathlib.Path(s_live), installed_device="raven", ctx=h.ctx)
                    res_live = hupd.apply_system_bundle(h.ctx, b_live, dry_run=False)
                self.assertTrue(res_live["sysctl_reloaded"])
                self.assertIn(["/usr/sbin/sysctl", "--system"], h.commands)

                # Re-applying unchanged bundle does NOT reload sysctls again
                h.commands.clear()
                with tempfile.TemporaryDirectory() as s_same, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_same), ctx=h.ctx)
                    b_same = hupd.validate_system_bundle_dir(pathlib.Path(s_same), installed_device="raven", ctx=h.ctx)
                    res_same = hupd.apply_system_bundle(h.ctx, b_same, dry_run=False)
                self.assertFalse(res_same["sysctl_reloaded"])
                self.assertNotIn(["/usr/sbin/sysctl", "--system"], h.commands)

                # 4. Failed live sysctl reload records pending_sysctl_reload=True so retry reloads even when file is unchanged!
                h_retry = FakeDeviceHarness(base / "retry-sysctl")
                base_retry_run = h_retry.ctx.run_cmd
                fail_first = {"should_fail": True}

                def flaky_sysctl_run(cmd: list[str], **kwargs):
                    h_retry.commands.append(list(cmd))
                    if cmd == ["/usr/sbin/sysctl", "--system"]:
                        if fail_first["should_fail"]:
                            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="transient failure")
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                    return base_retry_run(cmd, **kwargs)

                h_retry.ctx.run_cmd = flaky_sysctl_run
                with tempfile.TemporaryDirectory() as s_r1, contextlib.redirect_stderr(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_r1), ctx=h_retry.ctx)
                    b_r1 = hupd.validate_system_bundle_dir(pathlib.Path(s_r1), installed_device="raven", ctx=h_retry.ctx)
                    res_r1 = hupd.apply_system_bundle(h_retry.ctx, b_r1, dry_run=False)
                self.assertFalse(res_r1["sysctl_reloaded"])
                manifest_r1 = hupd.load_installed_system_manifest(h_retry.ctx)
                assert manifest_r1 is not None
                self.assertTrue(manifest_r1.get("pending_sysctl_reload"))

                # Retry with working sysctl -> retries reload despite unchanged file and clears pending flag
                fail_first["should_fail"] = False
                h_retry.commands.clear()
                with tempfile.TemporaryDirectory() as s_r2, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_r2), ctx=h_retry.ctx)
                    b_r2 = hupd.validate_system_bundle_dir(pathlib.Path(s_r2), installed_device="raven", ctx=h_retry.ctx)
                    res_r2 = hupd.apply_system_bundle(h_retry.ctx, b_r2, dry_run=False)
                self.assertTrue(res_r2["sysctl_reloaded"])
                self.assertIn(["/usr/sbin/sysctl", "--system"], h_retry.commands)
                manifest_r2 = hupd.load_installed_system_manifest(h_retry.ctx)
                assert manifest_r2 is not None
                self.assertFalse(manifest_r2.get("pending_sysctl_reload"))

                # Third apply after successful retry does NOT reload again
                h_retry.commands.clear()
                with tempfile.TemporaryDirectory() as s_r3, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_r3), ctx=h_retry.ctx)
                    b_r3 = hupd.validate_system_bundle_dir(pathlib.Path(s_r3), installed_device="raven", ctx=h_retry.ctx)
                    res_r3 = hupd.apply_system_bundle(h_retry.ctx, b_r3, dry_run=False)
                self.assertFalse(res_r3["sysctl_reloaded"])
                self.assertNotIn(["/usr/sbin/sysctl", "--system"], h_retry.commands)
                self.assertFalse((h_retry.state / "pending-sysctl-reload.json").exists())

                # 5. Interruption / failure at manifest write AFTER writing /etc/sysctl.d/90-headless-phone.conf:
                #    write-ahead pending-sysctl-reload.json ensures retry reloads even though file is unchanged!
                h_crash = FakeDeviceHarness(base / "crash-before-manifest")
                with (
                    tempfile.TemporaryDirectory() as s_c1,
                    mock.patch.object(
                        hupd,
                        "_persist_installed_system_manifest",
                        side_effect=hupd.UpdateError("simulated crash during manifest write"),
                    ),
                ):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_c1), ctx=h_crash.ctx)
                    b_c1 = hupd.validate_system_bundle_dir(pathlib.Path(s_c1), installed_device="raven", ctx=h_crash.ctx)
                    with self.assertRaisesRegex(hupd.UpdateError, "simulated crash during manifest write"):
                        hupd.apply_system_bundle(h_crash.ctx, b_c1, dry_run=False)
                self.assertTrue((h_crash.root / "etc" / "sysctl.d" / "90-headless-phone.conf").is_file())
                self.assertTrue((h_crash.state / "pending-sysctl-reload.json").is_file())
                self.assertNotIn(["/usr/sbin/sysctl", "--system"], h_crash.commands)

                # Retry succeeds, reloads sysctls despite unchanged file, and removes write-ahead marker
                h_crash.commands.clear()
                with tempfile.TemporaryDirectory() as s_c2, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_c2), ctx=h_crash.ctx)
                    b_c2 = hupd.validate_system_bundle_dir(pathlib.Path(s_c2), installed_device="raven", ctx=h_crash.ctx)
                    res_c2 = hupd.apply_system_bundle(h_crash.ctx, b_c2, dry_run=False)
                self.assertTrue(res_c2["sysctl_reloaded"])
                self.assertIn(["/usr/sbin/sysctl", "--system"], h_crash.commands)
                self.assertFalse((h_crash.state / "pending-sysctl-reload.json").exists())

                # 6. Legacy pre-sysctl updater wrote the matching sysctl file + legacy manifest
                #    (lacking pending_sysctl_reload) and failed to reload sysctls: first live run
                #    of the new updater performs a one-time reload, then subsequent applies skip it.
                h_leg = FakeDeviceHarness(base / "legacy-missed-reload")
                leg_p = h_leg.root / "etc" / "sysctl.d" / "90-headless-phone.conf"
                leg_p.parent.mkdir(parents=True, exist_ok=True)
                leg_p.write_bytes(b"kernel.pid_max = 32768\n")
                (h_leg.state / "installed-system-manifest.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "device": "raven",
                            "version": "v1",
                            "git_sha": "abcdef123456",
                            "built_at": "2026-12-05T04:00:00Z",
                            "installed_at": "2026-12-06T00:00:00Z",
                            "files": [
                                {
                                    "path": "/etc/sysctl.d/90-headless-phone.conf",
                                    "type": "file",
                                    "mode": "0644",
                                    "sha256": hashlib.sha256(b"kernel.pid_max = 32768\n").hexdigest(),
                                    "size": len(b"kernel.pid_max = 32768\n"),
                                    "conffile": True,
                                }
                            ],
                            "default_enabled_services": [],
                            "pending_enable_services": [],
                            "pending_handoff_services": [],
                            "enable_txn_seq": 0,
                            "live_restart_services": [],
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                with tempfile.TemporaryDirectory() as s_l1, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_l1), ctx=h_leg.ctx)
                    b_l1 = hupd.validate_system_bundle_dir(pathlib.Path(s_l1), installed_device="raven", ctx=h_leg.ctx)
                    res_l1 = hupd.apply_system_bundle(h_leg.ctx, b_l1, dry_run=False)
                self.assertTrue(res_l1["sysctl_reloaded"])
                self.assertIn(["/usr/sbin/sysctl", "--system"], h_leg.commands)
                self.assertFalse((h_leg.state / "pending-sysctl-reload.json").exists())

                h_leg.commands.clear()
                with tempfile.TemporaryDirectory() as s_l2, contextlib.redirect_stdout(io.StringIO()):
                    hupd.extract_tar_zst(tar_v1, pathlib.Path(s_l2), ctx=h_leg.ctx)
                    b_l2 = hupd.validate_system_bundle_dir(pathlib.Path(s_l2), installed_device="raven", ctx=h_leg.ctx)
                    res_l2 = hupd.apply_system_bundle(h_leg.ctx, b_l2, dry_run=False)
                self.assertFalse(res_l2["sysctl_reloaded"])
                self.assertNotIn(["/usr/sbin/sysctl", "--system"], h_leg.commands)

    def test_verify_avb_hash_footer_and_ota_enforcement(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "tools"))
        import avb_footer  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            img = base / "boot.img"
            img.write_bytes(b"ANDROID!" + b"\x11" * 8184)
            part_size = 131072

            # Missing footer rejected (when size matches partition)
            with self.assertRaisesRegex(ValueError, "missing required AVB v1.0 AVBf hash footer"):
                bootimg.verify_avb_hash_footer(img, expected_partition="boot", expected_partition_size=8192)

            avb_footer.add_hash_footer(image_path=img, partition_name="boot", partition_size=part_size)
            verified = bootimg.verify_avb_hash_footer(img, expected_partition="boot", expected_partition_size=part_size)
            self.assertEqual(verified["partition_name"], "boot")
            self.assertEqual(verified["partition_size"], part_size)

            # Undersized image relative to live partition must fail closed (preventing tail-scrub of footer)
            with self.assertRaisesRegex(ValueError, "does not equal target partition size"):
                bootimg.verify_avb_hash_footer(img, expected_partition="boot", expected_partition_size=part_size * 2)

            # Wrong partition name and corrupted payload must fail closed
            with self.assertRaisesRegex(ValueError, "does not match expected partition"):
                bootimg.verify_avb_hash_footer(img, expected_partition="dtbo", expected_partition_size=part_size)
            corrupt = base / "corrupt.img"
            raw = bytearray(img.read_bytes())
            raw[32] ^= 0x55
            corrupt.write_bytes(bytes(raw))
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                bootimg.verify_avb_hash_footer(corrupt, expected_partition="boot", expected_partition_size=part_size)

            # Verify read_device_info reads trusted AVB_HASH_FOOTER flag from device.conf
            h = FakeDeviceHarness(base / "avb-dev")
            (h.root / "etc" / "headless-phone" / "device").write_text("pdx223\n", encoding="utf-8")
            (h.root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=pdx223\nDEVICE_SOC=sm8450\nAVB_HASH_FOOTER=1\n",
                encoding="utf-8",
            )
            self.assertEqual(hupd.read_device_info(h.ctx)["avb_hash_footer"], "1")

            # Forged AVB image whose digest covers only the 4096-byte header while declaring
            # kernel_size=4096 outside original_image_size must be rejected when bounded by original_image_size.
            forged = base / "forged-boot.img"
            hdr_only = bytearray(4096)
            hdr_only[0:8] = b"ANDROID!"
            struct.pack_into("<IIIII", hdr_only, 8, 4096, 4096, 0, 1584, 0)
            struct.pack_into("<I", hdr_only, 40, 4)
            forged.write_bytes(bytes(hdr_only))
            avb_footer.add_hash_footer(image_path=forged, partition_name="boot", partition_size=part_size)
            forged_avb = bootimg.verify_avb_hash_footer(forged, expected_partition="boot", expected_partition_size=part_size)
            self.assertEqual(forged_avb["original_image_size"], 4096)
            # Unbounded parse sees the 131072-byte padded file; bounded parse by original_image_size rejects it!
            self.assertEqual(bootimg.parse_boot_image_file(forged)["kernel_size"], 4096)
            with self.assertRaisesRegex(ValueError, "truncated ANDROID! v4 image"):
                bootimg.parse_boot_image_file(forged, max_size=int(forged_avb["original_image_size"]))

            # End-to-end os-upgrade apply MUST reject the forged header-only hashed boot.img BEFORE writing!
            part_sz = h.part_map["boot_a"].stat().st_size
            vb_sz = h.part_map["vendor_boot_a"].stat().st_size
            dt_sz = h.part_map["dtbo_a"].stat().st_size
            ota_stage = base / "pdx223-forged-stage"
            ota_stage.mkdir()
            forged_ota_boot = ota_stage / "boot.img"
            forged_ota_boot.write_bytes(bytes(hdr_only))
            avb_footer.add_hash_footer(image_path=forged_ota_boot, partition_name="boot", partition_size=part_sz)
            vboot_ota = ota_stage / "vendor_boot.img"
            vboot_ota.write_bytes(
                build_vendor_boot(
                    cmdline="bootconfig headless.root_part=userdata",
                    dtb_payload=DTC_PDX223_BASE_FDT,
                    kver="7.3.8-headless",
                )
            )
            avb_footer.add_hash_footer(image_path=vboot_ota, partition_name="vendor_boot", partition_size=vb_sz)
            dtbo_ota = ota_stage / "dtbo.img"
            dtbo_ota.write_bytes(build_dtbo(entry_count=1, payload=DTC_PDX223_OVERLAY_FDT))
            avb_footer.add_hash_footer(image_path=dtbo_ota, partition_name="dtbo", partition_size=dt_sz)
            (ota_stage / "build-info.txt").write_text(
                "DEVICE=pdx223\nKERNEL_RELEASE=7.3.8-headless\nBUILD_MODE=custom\n",
                encoding="utf-8",
            )
            mod_dir = base / "pdx223-mods" / "lib" / "modules" / "7.3.8-headless"
            mod_dir.mkdir(parents=True)
            (mod_dir / "modules.dep").write_text("", encoding="utf-8")
            mod_tar = ota_stage / "modules-7.3.8-headless.tar.zst"
            _pack_tar_zst(base / "pdx223-mods", mod_tar)
            manifest = {
                "schema_version": 1,
                "device": "pdx223",
                "kernel_release": "7.3.8-headless",
                "boot_header_version": 4,
                "ramdisk_compression": "lz4",
                "shell_mode": 0,
                "images": [
                    {"partition": "boot", "file": "boot.img", "size": forged_ota_boot.stat().st_size},
                    {"partition": "vendor_boot", "file": "vendor_boot.img", "size": vboot_ota.stat().st_size},
                    {"partition": "dtbo", "file": "dtbo.img", "size": dtbo_ota.stat().st_size},
                ],
            }
            (ota_stage / "boot-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            sums = []
            for fn in (
                "boot.img",
                "vendor_boot.img",
                "dtbo.img",
                "modules-7.3.8-headless.tar.zst",
                "boot-manifest.json",
                "build-info.txt",
            ):
                digest = hashlib.sha256((ota_stage / fn).read_bytes()).hexdigest()
                sums.append(f"{digest}  {fn}")
            (ota_stage / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
            forged_tar = base / "pdx223-forged-boot.tar.zst"
            _pack_tar_zst(ota_stage, forged_tar)
            boot_a_before = h.part_map["boot_a"].read_bytes()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                rc = hupd.main(["apply", "--boot-bundle", str(forged_tar), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("truncated ANDROID! v4 image", err.getvalue())
            self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_before)

            # End-to-end os-upgrade apply MUST also reject a pdx223 Header v3 bundle (even with valid AVB footers!)
            # and a bundle omitting required dtbo.img before writing any partition.
            v3_stage = base / "pdx223-v3-stage"
            v3_stage.mkdir()
            b3 = bytearray(4096 * 3)
            b3[0:8] = b"ANDROID!"
            struct.pack_into("<IIIII", b3, 8, 4096, 4096, 0, 1580, 0)
            struct.pack_into("<I", b3, 40, 3)
            v3_boot = v3_stage / "boot.img"
            v3_boot.write_bytes(bytes(b3))
            avb_footer.add_hash_footer(image_path=v3_boot, partition_name="boot", partition_size=part_sz)
            v3_vboot = v3_stage / "vendor_boot.img"
            v3_vboot.write_bytes(build_vendor_boot(header_version=3, page_size=4096, kver="7.3.8-headless"))
            avb_footer.add_hash_footer(image_path=v3_vboot, partition_name="vendor_boot", partition_size=vb_sz)
            v3_dtbo = v3_stage / "dtbo.img"
            v3_dtbo.write_bytes(build_dtbo(entry_count=1))
            avb_footer.add_hash_footer(image_path=v3_dtbo, partition_name="dtbo", partition_size=dt_sz)
            (v3_stage / "build-info.txt").write_text(
                "DEVICE=pdx223\nKERNEL_RELEASE=7.3.8-headless\nBUILD_MODE=custom\n",
                encoding="utf-8",
            )
            shutil.copy2(mod_tar, v3_stage / "modules-7.3.8-headless.tar.zst")
            v3_manifest = {
                "schema_version": 1,
                "device": "pdx223",
                "kernel_release": "7.3.8-headless",
                "boot_header_version": 3,
                "ramdisk_compression": "lz4",
                "shell_mode": 0,
                "images": [
                    {"partition": "boot", "file": "boot.img", "size": v3_boot.stat().st_size},
                    {"partition": "vendor_boot", "file": "vendor_boot.img", "size": v3_vboot.stat().st_size},
                    {"partition": "dtbo", "file": "dtbo.img", "size": v3_dtbo.stat().st_size},
                ],
            }
            (v3_stage / "boot-manifest.json").write_text(json.dumps(v3_manifest), encoding="utf-8")
            v3_sums = [
                f"{hashlib.sha256((v3_stage / fn).read_bytes()).hexdigest()}  {fn}"
                for fn in (
                    "boot.img",
                    "vendor_boot.img",
                    "dtbo.img",
                    "modules-7.3.8-headless.tar.zst",
                    "boot-manifest.json",
                    "build-info.txt",
                )
            ]
            (v3_stage / "SHA256SUMS.txt").write_text("\n".join(v3_sums) + "\n", encoding="utf-8")
            v3_tar = base / "pdx223-v3-boot.tar.zst"
            _pack_tar_zst(v3_stage, v3_tar)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err_v3:
                rc_v3 = hupd.main(["apply", "--boot-bundle", str(v3_tar), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc_v3, 1)
            self.assertIn("expected header_version=4", err_v3.getvalue())
            self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_before)

            # Missing required dtbo.img also rejected by OTA trusted device profile!
            v3_manifest["boot_header_version"] = 4
            v3_manifest["images"] = v3_manifest["images"][:2]
            (v3_stage / "dtbo.img").unlink()
            (v3_stage / "boot-manifest.json").write_text(json.dumps(v3_manifest), encoding="utf-8")
            nodtbo_sums = [
                f"{hashlib.sha256((v3_stage / fn).read_bytes()).hexdigest()}  {fn}"
                for fn in (
                    "boot.img",
                    "vendor_boot.img",
                    "modules-7.3.8-headless.tar.zst",
                    "boot-manifest.json",
                    "build-info.txt",
                )
            ]
            (v3_stage / "SHA256SUMS.txt").write_text("\n".join(nodtbo_sums) + "\n", encoding="utf-8")
            nodtbo_tar = base / "pdx223-nodtbo-boot.tar.zst"
            _pack_tar_zst(v3_stage, nodtbo_tar)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err_nd:
                rc_nd = hupd.main(["apply", "--boot-bundle", str(nodtbo_tar), "--kernel-only"], ctx=h.ctx)
            self.assertEqual(rc_nd, 1)
            self.assertIn("missing required partition(s): dtbo", err_nd.getvalue())
            self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_before)

            # Empty base DTB (dtb_size=0) in vendor_boot.img and 0-entry dtbo.img MUST also be rejected by OTA!
            good_boot_raw = build_boot_v3_v4(kernel_payload=b"\x02\x21\x4c\x18KERNEL_PDX")
            malformed_fdt = struct.pack(">10I", 0xD00DFEED, 64, 40, 56, 40, 17, 16, 0, 0, 16) + b"\x00" * 24
            pac_struct = struct.pack(">10I", 1, 0, 1, 0x63000000, 2, 3, 0, 0, 2, 9)
            pac_strings = b"p\x00"
            pac_fdt = (
                struct.pack(">10I", 0xD00DFEED, 56 + len(pac_struct) + len(pac_strings), 56, 56 + len(pac_struct), 40, 17, 16, 0, len(pac_strings), len(pac_struct))
                + (b"\x00" * 16)
                + pac_struct
                + pac_strings
            )
            for case_name, vb_bytes, dt_bytes, err_substr in (
                (
                    "empty-dtb",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=b"", kver="7.3.8-headless"),
                    build_dtbo(entry_count=1),
                    "missing a valid base FDT DTB",
                ),
                (
                    "malformed-dtb-structure",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=malformed_fdt, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1),
                    "missing a valid base FDT DTB",
                ),
                (
                    "prop-after-child-dtb",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=pac_fdt, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1),
                    "missing a valid base FDT DTB",
                ),
                (
                    "zero-dtbo",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", kver="7.3.8-headless"),
                    build_dtbo(entry_count=0),
                    "0 DTBO overlay entries",
                ),
                (
                    "bad-dtbo-fdt",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_BASE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=malformed_fdt),
                    "invalid FDT overlay entry",
                ),
                (
                    "missing-firmware-symbol",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_NO_FIRMWARE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_OVERLAY_FDT),
                    "missing required /__symbols__/firmware",
                ),
                (
                    "unmergeable-dtbo-fixup",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_BASE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_BAD_OVERLAY_FDT),
                    "unresolved /__fixups__ symbol 'missing_node'",
                ),
                (
                    "tlmm-missing-phandle",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_TLMM_NO_PHANDLE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_OVERLAY_FDT),
                    "has no phandle",
                ),
                (
                    "dangling-overlay-symbol",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_BASE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_BAD_OVL_SYM_FDT),
                    "points to missing fragment '/fragment@999'",
                ),
                (
                    "tlmm-phandle-zero-over-linux-phandle",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_TLMM_PHANDLE_ZERO_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_OVERLAY_FDT),
                    "has no phandle",
                ),
                (
                    "overlay-overwrites-target-phandle-with-sym",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_BASE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_OVL_OVERWRITE_PHANDLE_SYM_FDT),
                    "does not resolve in base DTB",
                ),
                (
                    "overlay-symbols-named-phandle",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_BASE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_OVL_SYM_NAMED_PHANDLE_FDT),
                    "invalid phandle length",
                ),
                (
                    "overlay-fixup-corrupts-symbols",
                    build_vendor_boot(cmdline="bootconfig headless.root_part=userdata", dtb_payload=DTC_PDX223_BASE_FDT, kver="7.3.8-headless"),
                    build_dtbo(entry_count=1, payload=DTC_PDX223_OVL_FIXUP_CORRUPTS_SYM_FDT),
                    "malformed /__symbols__ entry",
                ),
            ):
                c_stage = base / f"pdx223-{case_name}"
                c_stage.mkdir()
                c_boot = c_stage / "boot.img"
                c_boot.write_bytes(good_boot_raw)
                avb_footer.add_hash_footer(image_path=c_boot, partition_name="boot", partition_size=part_sz)
                c_vb = c_stage / "vendor_boot.img"
                c_vb.write_bytes(vb_bytes)
                avb_footer.add_hash_footer(image_path=c_vb, partition_name="vendor_boot", partition_size=vb_sz)
                c_dt = c_stage / "dtbo.img"
                c_dt.write_bytes(dt_bytes)
                avb_footer.add_hash_footer(image_path=c_dt, partition_name="dtbo", partition_size=dt_sz)
                (c_stage / "build-info.txt").write_text(
                    "DEVICE=pdx223\nKERNEL_RELEASE=7.3.8-headless\nBUILD_MODE=custom\n",
                    encoding="utf-8",
                )
                shutil.copy2(mod_tar, c_stage / "modules-7.3.8-headless.tar.zst")
                c_manifest = {
                    "schema_version": 1,
                    "device": "pdx223",
                    "kernel_release": "7.3.8-headless",
                    "boot_header_version": 4,
                    "ramdisk_compression": "lz4",
                    "shell_mode": 0,
                    "images": [
                        {"partition": "boot", "file": "boot.img", "size": c_boot.stat().st_size},
                        {"partition": "vendor_boot", "file": "vendor_boot.img", "size": c_vb.stat().st_size},
                        {"partition": "dtbo", "file": "dtbo.img", "size": c_dt.stat().st_size},
                    ],
                }
                (c_stage / "boot-manifest.json").write_text(json.dumps(c_manifest), encoding="utf-8")
                c_sums = [
                    f"{hashlib.sha256((c_stage / fn).read_bytes()).hexdigest()}  {fn}"
                    for fn in (
                        "boot.img",
                        "vendor_boot.img",
                        "dtbo.img",
                        "modules-7.3.8-headless.tar.zst",
                        "boot-manifest.json",
                        "build-info.txt",
                    )
                ]
                (c_stage / "SHA256SUMS.txt").write_text("\n".join(c_sums) + "\n", encoding="utf-8")
                c_tar = base / f"pdx223-{case_name}.tar.zst"
                _pack_tar_zst(c_stage, c_tar)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err_c:
                    rc_c = hupd.main(["apply", "--boot-bundle", str(c_tar), "--kernel-only"], ctx=h.ctx)
                self.assertEqual(rc_c, 1, case_name)
                self.assertIn(err_substr, err_c.getvalue(), case_name)
                self.assertEqual(h.part_map["boot_a"].read_bytes(), boot_a_before, case_name)

    def test_header_v2_avb_apply_verifies_dtb_dtbo_with_both_payload_bounds(self) -> None:
        import unittest.mock as mock

        sys.path.insert(0, str(REPO_ROOT / "tools"))
        import avb_footer  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "flame-v2")
            (h.root / "etc" / "headless-phone" / "device").write_text("flame\n", encoding="utf-8")
            (h.root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=flame\n"
                "DEVICE_SOC=sm8150\n"
                "BOOT_HEADER_VERSION=2\n"
                "HAS_INIT_BOOT=0\n"
                "HAS_VENDOR_BOOT=0\n"
                "HAS_VENDOR_KERNEL_BOOT=0\n"
                "HAS_DTBO=1\n"
                "AVB_HASH_FOOTER=1\n"
                "REQUIRED_DTB_SYMBOLS=\"tlmm\"\n",
                encoding="utf-8",
            )
            (h.root / "etc" / "headless-phone" / "bootctrl.conf").write_text(
                "BOOTCTRL_BACKEND=none\nBOOT_DEVICE=1d84000.ufshc\n",
                encoding="utf-8",
            )
            # Remove vendor_boot partitions from fake device (Header v2 has only boot + dtbo)
            for p in ("vendor_boot_a", "vendor_boot_b"):
                if p in h.part_map:
                    h.part_map[p].unlink(missing_ok=True)
                    del h.part_map[p]

            part_sz = h.part_map["boot_a"].stat().st_size
            dt_sz = h.part_map["dtbo_a"].stat().st_size

            # Build Header v2 boot.img with kernel + gzip ramdisk + valid FDT (containing /__symbols__/tlmm)
            page_sz = 4096
            kernel = b"\x5a" * 1024
            ramdisk = make_headless_ramdisk(comp="gzip", kver="7.3.8-headless")
            dtb = DTC_PDX223_BASE_FDT
            hdr = bytearray(page_sz)
            hdr[0:8] = b"ANDROID!"
            struct.pack_into("<I", hdr, 8, len(kernel))
            struct.pack_into("<I", hdr, 16, len(ramdisk))
            struct.pack_into("<I", hdr, 36, page_sz)
            struct.pack_into("<I", hdr, 40, 2)  # header_version = 2
            hdr[64:112] = b"console=ttyMSM0,115200n8".ljust(48, b"\x00")
            struct.pack_into("<I", hdr, 1644, 1660)  # header_size
            struct.pack_into("<I", hdr, 1648, len(dtb))
            struct.pack_into("<Q", hdr, 1652, 0x01F00000)
            raw_v2_boot = bytes(hdr) + _pad_to(kernel, page_sz) + _pad_to(ramdisk, page_sz) + _pad_to(dtb, page_sz)
            raw_dtbo = build_dtbo(entry_count=1, payload=DTC_PDX223_OVERLAY_FDT)

            stage = base / "flame-stage"
            stage.mkdir()
            boot_img = stage / "boot.img"
            boot_img.write_bytes(raw_v2_boot)
            avb_footer.add_hash_footer(image_path=boot_img, partition_name="boot", partition_size=part_sz)
            dtbo_img = stage / "dtbo.img"
            dtbo_img.write_bytes(raw_dtbo)
            avb_footer.add_hash_footer(image_path=dtbo_img, partition_name="dtbo", partition_size=dt_sz)

            (stage / "build-info.txt").write_text(
                "DEVICE=flame\nKERNEL_RELEASE=7.3.8-headless\nBUILD_MODE=custom\n",
                encoding="utf-8",
            )
            mod_dir = base / "flame-mods" / "lib" / "modules" / "7.3.8-headless"
            mod_dir.mkdir(parents=True)
            (mod_dir / "modules.dep").write_text("", encoding="utf-8")
            mod_tar = stage / "modules-7.3.8-headless.tar.zst"
            _pack_tar_zst(base / "flame-mods", mod_tar)

            manifest = {
                "schema_version": 1,
                "device": "flame",
                "kernel_release": "7.3.8-headless",
                "boot_header_version": 2,
                "ramdisk_compression": "gzip",
                "shell_mode": 0,
                "images": [
                    {"partition": "boot", "file": "boot.img", "size": boot_img.stat().st_size},
                    {"partition": "dtbo", "file": "dtbo.img", "size": dtbo_img.stat().st_size},
                ],
            }
            (stage / "boot-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            sums = [
                f"{hashlib.sha256((stage / fn).read_bytes()).hexdigest()}  {fn}"
                for fn in (
                    "boot.img",
                    "dtbo.img",
                    "modules-7.3.8-headless.tar.zst",
                    "boot-manifest.json",
                    "build-info.txt",
                )
            ]
            (stage / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
            bundle_tar = base / "headless-phone-boot-flame.tar.zst"
            _pack_tar_zst(stage, bundle_tar)

            calls: list[dict[str, object]] = []
            orig_verify = bootimg.verify_dtb_and_overlays

            def _spy_verify(base_path, dtbo_path, **kwargs):
                calls.append({"base": base_path.name, "dtbo": dtbo_path.name if dtbo_path else None, **kwargs})
                return orig_verify(base_path, dtbo_path, **kwargs)

            with (
                mock.patch.object(bootimg, "verify_dtb_and_overlays", side_effect=_spy_verify),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                rc = hupd.main(["apply", "--boot-bundle", str(bundle_tar), "--kernel-only", "--dry-run"], ctx=h.ctx)
            self.assertEqual(rc, 0, err.getvalue())
            # Must include the cmd_apply AVB-bounded pass with BOTH boot and dtbo original_image_size bounds!
            bounded_calls = [
                c
                for c in calls
                if c.get("vendor_boot_max_size") == len(raw_v2_boot)
                and c.get("dtbo_max_size") == len(raw_dtbo)
            ]
            self.assertEqual(len(bounded_calls), 1, f"expected 1 AVB-bounded Header v2 verify call, got {calls!r}")
            self.assertEqual(bounded_calls[0]["base"], "boot.img")
            self.assertEqual(bounded_calls[0]["dtbo"], "dtbo.img")
            self.assertEqual(list(bounded_calls[0]["required_dtb_symbols"]), ["tlmm"])

    def test_same_slot_rollback_target_validation_atomic_swap_and_cleanup_slot_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "rb-sec", active_slot="a", backend="none")
            boot_v2 = make_boot_bundle_tar(base / "v2", kver="6.1.99-headless-v2")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    hupd.main(["apply", "--boot-bundle", str(boot_v2), "--kernel-only", "--slot-policy", "same-slot"], ctx=h.ctx),
                    0,
                )
            backups = hupd.list_backups(h.ctx)
            self.assertEqual(len(backups), 1)
            bid = str(backups[0]["backup_id"])
            bdir = pathlib.Path(backups[0]["path"])
            orig_meta = json.loads((bdir / "backup-meta.json").read_text(encoding="utf-8"))

            # 1. Cross-slot explicit --backup (slot 'a' backup while running slot 'b') MUST be refused before writes
            (h.proc / "cmdline").write_text(
                "androidboot.slot_suffix=_b androidboot.bootloader=slider-16.4-14091529\n", encoding="utf-8"
            )
            before_a = h.part_map["boot_a"].read_bytes()
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = hupd.main(["rollback", "--backup", bid], ctx=h.ctx)
            self.assertEqual(rc, 1)
            self.assertIn("refusing cross-slot", err.getvalue())
            self.assertEqual(h.part_map["boot_a"].read_bytes(), before_a)

            # Restore running slot to 'a' for tampered-metadata checks
            (h.proc / "cmdline").write_text(
                "androidboot.slot_suffix=_a androidboot.bootloader=slider-16.4-14091529\n", encoding="utf-8"
            )
            # 2. Tampered device, disallowed partition/partname, duplicate entry, incomplete set, bad kver, wrong size
            super_part = h.parts_dir / "super.img"
            super_part.write_bytes(b"\xaa" * 4096)
            h.part_map["super"] = super_part
            bad_mod_dir = bdir / "modules-dotdot"
            bad_mod_dir.mkdir()
            for label, mutator, want_msg in (
                ("device-mismatch", lambda m: m.update({"device": "flame"}), "does not match installed device"),
                (
                    "disallowed-part",
                    lambda m: m["partitions"][0].update({"partition": "super", "partname": "super"}),
                    "disallowed partition",
                ),
                (
                    "partname-mismatch",
                    lambda m: m["partitions"][0].update({"partname": "super"}),
                    "target mismatch",
                ),
                (
                    "duplicate-part",
                    lambda m: m["partitions"].append(dict(m["partitions"][0])),
                    "duplicate partition",
                ),
                (
                    "incomplete-parts",
                    lambda m: m.update({"partitions": m["partitions"][:1]}),
                    "does not match required device boot partitions",
                ),
                (
                    "dotdot-kver",
                    lambda m: m.update({"running_kver": "..", "modules_backup_dir": "modules-dotdot"}),
                    "invalid running_kver",
                ),
            ):
                bad_meta = json.loads(json.dumps(orig_meta))
                mutator(bad_meta)
                hupd._write_backup_meta(bdir, bad_meta)
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    rc = hupd.main(["rollback", "--backup", bid], ctx=h.ctx)
                self.assertEqual(rc, 1, f"{label}: expected rc=1")
                self.assertIn(want_msg, err.getvalue(), f"{label}: unexpected stderr {err.getvalue()!r}")
            self.assertEqual(super_part.read_bytes(), b"\xaa" * 4096)

            # Truncated / mismatched-size backup file (smaller than live partition) MUST be refused
            short_img = bdir / "short_boot_a.img"
            short_img.write_bytes(b"\x11" * 4096)
            short_meta = json.loads(json.dumps(orig_meta))
            short_meta["partitions"][0].update(
                {"file": short_img.name, "size": 4096, "sha256": hupd.sha256_file(short_img)}
            )
            hupd._write_backup_meta(bdir, short_meta)
            err_sz = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_sz):
                self.assertEqual(hupd.main(["rollback", "--backup", bid], ctx=h.ctx), 1)
            self.assertIn("does not match live partition", err_sz.getvalue())
            hupd._write_backup_meta(bdir, orig_meta)

            # Symlinked backup directory & metadata MUST be ignored by discovery and refused by automatic/--backup rollback
            sym_bid = "20261216T000000Z-sym"
            sym_path = h.state / "backups" / sym_bid
            sym_path.symlink_to(bdir)
            self.assertNotIn(str(sym_path), [b["path"] for b in hupd.list_backups(h.ctx)])
            with self.assertRaises(hupd.UpdateError):
                hupd._load_record_with_backup_dir(h.ctx, {"backup_id": sym_bid})
            err_sym = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_sym):
                self.assertEqual(hupd.main(["rollback", "--backup", sym_bid], ctx=h.ctx), 1)
            self.assertIn("symlink", err_sym.getvalue().lower())
            sym_path.unlink()

            # Symlinked module backup in pending-rollback reconciliation MUST be refused before copying
            sym_mod = bdir / "modules-sym"
            sym_mod.symlink_to(bad_mod_dir)
            hupd._save_pending_rollback_record(
                h.ctx,
                {
                    "kver": "6.1.99-headless-v1",
                    "from_slot": "b",
                    "to_slot": "a",
                    "backup_id": bid,
                    "modules_backup_dir": sym_mod.name,
                    "boot_id": "test-boot-id",
                },
            )
            with self.assertRaises(hupd.UpdateError) as rec_exc:
                hupd._reconcile_pending_rollback(h.ctx, hupd.read_bootctrl_conf(h.ctx), dry_run=True)
            self.assertIn("symlink", str(rec_exc.exception).lower())
            hupd._clear_pending_rollback_record(h.ctx)
            sym_mod.unlink()

            # Nested dangling symlink inside backed-up module tree MUST fail BEFORE any partition write
            nested_mod_dir = bdir / "modules-nested-bad"
            (nested_mod_dir / "sub").mkdir(parents=True)
            (nested_mod_dir / "sub" / "dangling.ko").symlink_to("/nonexistent-target")
            nested_meta = json.loads(json.dumps(orig_meta))
            nested_meta["modules_backup_dir"] = nested_mod_dir.name
            hupd._write_backup_meta(bdir, nested_meta)
            before_nested = h.part_map["boot_a"].read_bytes()
            err_nested = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_nested):
                self.assertEqual(hupd.main(["rollback", "--backup", bid], ctx=h.ctx), 1)
            self.assertIn("symlink", err_nested.getvalue().lower())
            self.assertEqual(h.part_map["boot_a"].read_bytes(), before_nested)
            hupd._write_backup_meta(bdir, orig_meta)
            shutil.rmtree(nested_mod_dir)

            # 3. Atomic swap recovery on fallback non-RENAME_EXCHANGE filesystem (and forged journal rejection)
            mod_root = base / "mod-recover"
            mod_root.mkdir()
            (mod_root / ".os-upgrade-6.1.99-rec.1.deadbeef.new").mkdir()
            (mod_root / ".os-upgrade-6.1.99-rec.1.deadbeef.new" / "ok.ko").write_bytes(b"NEW")
            (mod_root / ".os-upgrade-swap-6.1.99-rec.1.deadbeef.json").write_text(
                json.dumps(
                    {
                        "kver": "6.1.99-rec",
                        "old_tmp": ".os-upgrade-6.1.99-rec.1.deadbeef.old",
                        "new_stage": ".os-upgrade-6.1.99-rec.1.deadbeef.new",
                    }
                ),
                encoding="utf-8",
            )
            victim = mod_root / "6.1.99-keep"
            victim.mkdir()
            (victim / "safe.ko").write_bytes(b"SAFE")
            (mod_root / ".os-upgrade-swap-forged.json").write_text(
                json.dumps({"kver": "6.1.99-rec", "old_tmp": "6.1.99-keep", "new_stage": "6.1.99-keep"}),
                encoding="utf-8",
            )
            hupd._recover_interrupted_module_swaps(mod_root)
            self.assertEqual((mod_root / "6.1.99-rec" / "ok.ko").read_bytes(), b"NEW")
            self.assertTrue((victim / "safe.ko").is_file())

            # 4. cmd_cleanup MUST skip /lib/modules pruning on A/B devices when slot suffix is missing/ambiguous
            h_noslot = FakeDeviceHarness(base / "cleanup-noslot", active_slot="a")
            (h_noslot.proc / "cmdline").write_text("console=ttyS0\n", encoding="utf-8")
            (h_noslot.proc / "bootconfig").write_text("", encoding="utf-8")
            orphan_mod = h_noslot.modules / "6.1.99-fallback-keep"
            orphan_mod.mkdir(parents=True)
            (orphan_mod / "keep.ko").write_bytes(b"KEEP")
            out_cl = io.StringIO()
            err_cl = io.StringIO()
            with contextlib.redirect_stdout(out_cl), contextlib.redirect_stderr(err_cl):
                self.assertEqual(hupd.main(["cleanup", "--json"], ctx=h_noslot.ctx), 0)
            self.assertEqual(json.loads(out_cl.getvalue())["pruned_modules"], [])
            self.assertTrue((orphan_mod / "keep.ko").is_file())

    @unittest.skipUnless(os.name == "posix", "POSIX flock OTA/brownout-guard coordination test")
    def test_same_slot_write_and_sigterm_rollback_defer_brownout_guard_poweroff(self) -> None:
        """During an active same-slot write and SIGTERM rollback, brownout-guard defers poweroff until rollback finishes."""
        bg_path = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "brownout-guard"
        bg_loader = importlib.machinery.SourceFileLoader("headless_brownout_guard_ota_test", str(bg_path))
        bg_spec = importlib.util.spec_from_file_location("headless_brownout_guard_ota_test", bg_path, loader=bg_loader)
        assert bg_spec and bg_spec.loader
        hbg = importlib.util.module_from_spec(bg_spec)
        sys.modules["headless_brownout_guard_ota_test"] = hbg
        bg_spec.loader.exec_module(hbg)

        class _Ctrl:
            def __init__(self) -> None:
                self.poweroff_calls = 0

            def is_active(self, _unit: str) -> bool:
                return False

            def is_enabled_state(self, _unit: str) -> str:
                return "disabled"

            def stop(self, _unit: str) -> tuple[bool, str]:
                return True, ""

            def start(self, _unit: str) -> tuple[bool, str]:
                return True, ""

            def poweroff(self) -> tuple[bool, str]:
                self.poweroff_calls += 1
                return True, ""

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            h = FakeDeviceHarness(base / "coord", inactive_kind="android")
            orig_boot = h.part_map["boot_a"].read_bytes()
            orig_vboot = h.part_map["vendor_boot_a"].read_bytes()
            orig_dtbo = h.part_map["dtbo_a"].read_bytes()

            boot_v1 = make_boot_bundle_tar(base, kver="6.1.99-headless-v1", kernel_tag=b"NEW_OTA_BOOT")

            # Prepare critical-battery sysfs for brownout-guard
            bg_sysfs = base / "bg_sys"
            bat = bg_sysfs / "class" / "power_supply" / "battery"
            bat.mkdir(parents=True)
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "present").write_text("1\n", encoding="utf-8")
            (bat / "capacity").write_text("3\n", encoding="utf-8")
            (bat / "status").write_text("Discharging\n", encoding="utf-8")
            (bat / "current_now").write_text("-500000\n", encoding="utf-8")
            (bat / "voltage_now").write_text("3180000\n", encoding="utf-8")

            t_now = [20000.0]
            ctrl = _Ctrl()
            cfg = hbg.GuardConfig(
                poweroff_enabled=True,
                poweroff_soc=5,
                poweroff_sustained_seconds=0,
                poweroff_voltage_sustained_seconds=0,
            )
            import logging as _logging

            quiet_logger = _logging.getLogger("test_ota_brownout_coord_quiet")
            quiet_logger.handlers.clear()
            quiet_logger.addHandler(_logging.NullHandler())
            quiet_logger.propagate = False
            guard = hbg.BrownoutGuard(
                cfg,
                sysfs_root=bg_sysfs,
                state_file=base / "bg_state.json",
                ota_lock_path=h.ctx.state_dir / "critical-write.lock",
                controller=ctrl,
                clock=lambda: t_now[0],
                logger=quiet_logger,
            )

            observed_mid_write = False
            observed_mid_rollback = False
            boot_a_written = False

            def write_hook(part_path: pathlib.Path, _off: int, _n: int) -> None:
                nonlocal boot_a_written, observed_mid_write
                if part_path == h.part_map["boot_a"]:
                    boot_a_written = True
                    # Evaluate brownout-guard right in the middle of flashing boot_a!
                    guard.step()
                    observed_mid_write = True
                    self.assertEqual(ctrl.poweroff_calls, 0, "poweroff must defer during same-slot boot write")
                elif part_path == h.part_map["vendor_boot_a"] and boot_a_written:
                    # Simulate SIGTERM arriving mid-flash to trigger os-upgrade auto-restore rollback!
                    os.kill(os.getpid(), signal.SIGTERM)

            real_write_part = hupd.write_partition_verified

            def spy_write_part(part_path, image_path, expected_sha256, **kwargs):
                nonlocal observed_mid_rollback
                if kwargs.get("scrub_tail") is False:
                    # Mid-rollback: critical-write.lock MUST still be held -> poweroff still defers!
                    t_now[0] += 15.0
                    guard.step()
                    observed_mid_rollback = True
                    self.assertEqual(ctrl.poweroff_calls, 0, "poweroff must defer while rollback restores partitions")
                return real_write_part(part_path, image_path, expected_sha256, **kwargs)

            args = hupd.build_parser().parse_args(
                ["apply", "--boot-bundle", str(boot_v1), "--kernel-only", "--slot-policy", "same-slot"]
            )
            with (
                mock.patch.object(hupd, "write_partition_verified", side_effect=spy_write_part),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(hupd._TerminationSignal):
                    hupd.cmd_apply(h.ctx, args, write_hook=write_hook)

            self.assertTrue(observed_mid_write)
            self.assertTrue(observed_mid_rollback)
            # Every partition was restored byte-for-byte before critical-write.lock was released!
            self.assertEqual(h.part_map["boot_a"].read_bytes(), orig_boot)
            self.assertEqual(h.part_map["vendor_boot_a"].read_bytes(), orig_vboot)
            self.assertEqual(h.part_map["dtbo_a"].read_bytes(), orig_dtbo)
            self.assertEqual(ctrl.poweroff_calls, 0)

            # Now that rollback completed and released critical-write.lock, next poll powers off cleanly!
            t_now[0] += 15.0
            guard.step()
            self.assertEqual(ctrl.poweroff_calls, 1)
            guard.close()

            # Verify a rejected same-slot apply (blocked by poweroff-pending) NEVER creates a
            # staging backup that could mask the real prior committed rollback!
            h_rb = FakeDeviceHarness(base / "rb_mask", inactive_kind="android")
            orig_rb_boot = h_rb.part_map["boot_a"].read_bytes()
            boot_new = make_boot_bundle_tar(base / "b_new", kver="6.1.99-headless-v2", kernel_tag=b"V2_COMMITTED")
            args_v2 = hupd.build_parser().parse_args(
                ["apply", "--boot-bundle", str(boot_new), "--kernel-only", "--slot-policy", "same-slot"]
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.cmd_apply(h_rb.ctx, args_v2), 0)
            flashed_v2_boot = h_rb.part_map["boot_a"].read_bytes()
            self.assertNotEqual(flashed_v2_boot, orig_rb_boot)

            # Simulate pending emergency poweroff -> second apply MUST fail WITHOUT writing backup-meta.json!
            sentinel = hupd._resolve_poweroff_sentinel_path(h_rb.ctx)
            sentinel.parent.mkdir(parents=True, exist_ok=True)
            sentinel.write_text('{"poweroff_pending": true}\n', encoding="utf-8")
            boot_v3 = make_boot_bundle_tar(base / "b_v3", kver="6.1.99-headless-v3", kernel_tag=b"V3_REJECTED")
            args_v3 = hupd.build_parser().parse_args(
                ["apply", "--boot-bundle", str(boot_v3), "--kernel-only", "--slot-policy", "same-slot"]
            )
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(hupd.UpdateError) as rej_cm:
                    hupd.cmd_apply(h_rb.ctx, args_v3)
            self.assertIn("poweroff is pending", str(rej_cm.exception))
            self.assertEqual(h_rb.part_map["boot_a"].read_bytes(), flashed_v2_boot)

            # Clear sentinel (next cold boot) and run default rollback -> MUST restore orig_rb_boot (not masked)!
            sentinel.unlink()
            args_rb = hupd.build_parser().parse_args(["rollback"])
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(hupd.cmd_rollback(h_rb.ctx, args_rb), 0)
            self.assertEqual(h_rb.part_map["boot_a"].read_bytes(), orig_rb_boot)

    def test_os_upgrade_abl_elf_sha256_fallback(self) -> None:
        def _build_abl_elf(payload: bytes) -> tuple[bytes, str]:
            phoff, phentsize, phnum, seg_off = 52, 32, 2, 0x1000
            elf_end = seg_off + len(payload)
            raw = bytearray(elf_end)
            raw[0:4] = b"\x7fELF"
            raw[4], raw[5], raw[6] = 1, 1, 1
            struct.pack_into("<I", raw, 28, phoff)
            struct.pack_into("<HH", raw, 42, phentsize, phnum)
            struct.pack_into("<IIIII", raw, phoff, 0, 0, 0, 0, phoff + phentsize * phnum)
            struct.pack_into("<IIIII", raw, phoff + phentsize, 1, seg_off, 0, 0, len(payload))
            raw[seg_off:elf_end] = payload
            sha = hashlib.sha256(bytes(raw)).hexdigest()
            return bytes(raw) + b"\x00" * 4096, sha

        def _build_xbl_mbn_v7(
            version_bytes: bytes,
            *,
            corrupt: bool = False,
            signature_flip: bool = False,
            bad_chain: bool = False,
        ) -> tuple[bytes, str]:
            phoff, phentsize, phnum = 64, 56, 3
            seg1_off, seg2_off = 0x1000, 0x2000
            seg1 = bytearray(0x1000)
            seg1[0x100 : 0x100 + len(version_bytes)] = version_bytes
            htbl_off, htbl_sz, sig_sz = 512, phnum * 48, 256
            hseg_sz = htbl_off + htbl_sz + sig_sz
            raw = bytearray(seg2_off + hseg_sz)
            raw[0:4] = b"\x7fELF"
            raw[4], raw[5], raw[6] = 2, 1, 1
            struct.pack_into("<Q", raw, 32, phoff)
            struct.pack_into("<HH", raw, 54, phentsize, phnum)
            ph0_sz = phoff + phentsize * phnum
            struct.pack_into("<IIQQQQQQ", raw, phoff + 0 * phentsize, 0, 0x07000000, 0, 0, 0, ph0_sz, ph0_sz, 0)
            struct.pack_into("<IIQQQQQQ", raw, phoff + 1 * phentsize, 1, 5, seg1_off, 0, 0, len(seg1), len(seg1), 0x1000)
            struct.pack_into("<IIQQQQQQ", raw, phoff + 2 * phentsize, 0, 0x02000000, seg2_off, 0, 0, hseg_sz, hseg_sz, 0x1000)
            raw[seg1_off : seg1_off + len(seg1)] = seg1
            hseg = bytearray(hseg_sz)
            struct.pack_into("<10I", hseg, 0, 0, 7, 24, 224, 224, htbl_sz, 0, 0, 128, 128)
            hseg[htbl_off : htbl_off + 48] = hashlib.sha384(bytes(raw[0:ph0_sz])).digest()
            hseg[htbl_off + 48 : htbl_off + 96] = hashlib.sha384(bytes(seg1)).digest()
            hseg[htbl_off + htbl_sz : hseg_sz] = b"\x55" * sig_sz
            if signature_flip:
                hseg[htbl_off + htbl_sz + 9] ^= 0x01
            raw[seg2_off : seg2_off + hseg_sz] = hseg
            if corrupt:
                raw[seg1_off + 4] ^= 0xFF
            sha = hashlib.sha256(bytes(raw)).hexdigest()
            tail = bytearray(4096)
            if bad_chain:
                tail[0:4] = b"\x00ELF"
            return bytes(raw) + bytes(tail), sha

        def _build_qcom_gpt(abl_a_bytes: bytes, abl_b_bytes: bytes) -> bytes:
            ssz, total_sec, n_ent, esz = 4096, 128, 16, 128
            arr_sec = (n_ent * esz + ssz - 1) // ssz
            first_u, last_lba = 2 + arr_sec, total_sec - 1
            bak_arr = last_lba - arr_sec
            last_u = bak_arr - 1
            abl_a_lba, abl_b_lba = first_u, first_u + 16
            entries = bytearray(n_ent * esz)
            rows = [
                (hupd.bootctrl.GPT_QCOM_ABL_ACTIVE_TYPE_GUID, 1, abl_a_lba, abl_a_lba + 15, 0xFF, "abl_a"),
                (hupd.bootctrl.GPT_QCOM_INACTIVE_TYPE_GUID, 2, abl_b_lba, abl_b_lba + 15, 0x7B, "abl_b"),
                (bytes.fromhex("867f112085e95743b9ee374bc1d8487d"), 3, first_u + 32, first_u + 35, 0x67, "boot_a"),
                (hupd.bootctrl.GPT_QCOM_INACTIVE_TYPE_GUID, 4, first_u + 36, first_u + 39, 0x7A, "boot_b"),
            ]
            for idx, (tg, seed, fl, ll, fb, nm) in enumerate(rows):
                ent = bytearray(esz)
                ent[0:16] = tg
                ent[16:32] = seed.to_bytes(16, "little")
                struct.pack_into("<QQ", ent, 32, fl, ll)
                ent[54] = fb
                enc = nm.encode("utf-16-le")
                ent[56 : 56 + len(enc)] = enc
                entries[idx * esz : (idx + 1) * esz] = ent
            ecrc = zlib.crc32(entries) & 0xFFFFFFFF
            dguid = b"\x11" * 16

            def _hdr(my_l: int, alt_l: int, part_l: int) -> bytes:
                hb = bytearray(ssz)
                struct.pack_into("<8sIIII", hb, 0, b"EFI PART", 0x00010000, 92, 0, 0)
                struct.pack_into("<QQQQ", hb, 24, my_l, alt_l, first_u, last_u)
                hb[56:72] = dguid
                struct.pack_into("<QIII", hb, 72, part_l, n_ent, esz, ecrc)
                struct.pack_into("<I", hb, 16, zlib.crc32(hb[:92]) & 0xFFFFFFFF)
                return bytes(hb)

            d = bytearray(total_sec * ssz)
            d[ssz : 2 * ssz] = _hdr(1, last_lba, 2)
            d[2 * ssz : 2 * ssz + len(entries)] = entries
            d[bak_arr * ssz : bak_arr * ssz + len(entries)] = entries
            d[last_lba * ssz : (last_lba + 1) * ssz] = _hdr(last_lba, 1, bak_arr)
            d[abl_a_lba * ssz : abl_a_lba * ssz + len(abl_a_bytes)] = abl_a_bytes
            d[abl_b_lba * ssz : abl_b_lba * ssz + len(abl_b_bytes)] = abl_b_bytes
            return bytes(d)

        abl_u205, sha_u205 = _build_abl_elf(b"PDX223-ABL-U205")
        abl_u206, sha_u206 = _build_abl_elf(b"PDX223-ABL-U206")
        self.assertNotEqual(sha_u205, sha_u206)
        xbl_u205_bytes, xbl_sha_u205 = _build_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3")

        with tempfile.TemporaryDirectory() as td:
            h = FakeDeviceHarness(
                pathlib.Path(td) / "pdx223_abl",
                device="pdx223",
                inactive_kind="android",
                allow_bootloaders="8450-0001_X_Boot_SM8450_LA2.0_U_205",
            )
            (h.root / "etc" / "headless-phone" / "bootctrl.conf").write_text(
                "BOOTCTRL_BACKEND=devinfo\n"
                "BOOT_DEVICE=1d84000.ufshc\n"
                "BOOTCTRL_ALLOW_BOOTLOADERS=8450-0001_X_Boot_SM8450_LA2.0_U_205\n"
                f"BOOTCTRL_ALLOW_ABL_SHA256={sha_u205}\n"
                f"BOOTCTRL_ALLOW_XBL_SHA256={xbl_sha_u205}\n"
                "BOOTCTRL_ALLOW_SLOT_SWITCH=0\n",
                encoding="utf-8",
            )
            # Simulate Sony SM8450 ABL omitting androidboot.bootloader + full Qualcomm boot-chain state.
            (h.ctx.proc_dir / "cmdline").write_text("console=ttyMSM0,115200n8 bootconfig\n", encoding="utf-8")
            (h.ctx.proc_dir / "bootconfig").write_text('androidboot.slot_suffix = "_a"\n', encoding="utf-8")

            lun_file = h.ctx.sysfs_dir / "bus" / "platform" / "devices" / "1d84000.ufshc" / "attributes" / "boot_lun_enabled"
            lun_file.parent.mkdir(parents=True, exist_ok=True)
            lun_file.write_text("0x00000001\n", encoding="utf-8")

            smem_file = h.ctx.sysfs_dir / "kernel" / "debug" / "qcom_socinfo" / "boot" / "name"
            smem_file.parent.mkdir(parents=True, exist_ok=True)
            smem_file.write_text("00:BOOT.MXF.2.0-01078-WAIPIO-1.90341.3\n", encoding="utf-8")

            gpt_disk = h.parts_dir / "gpt_disk.img"
            gpt_disk.write_bytes(_build_qcom_gpt(abl_u205, abl_u206))
            xbl_a = h.parts_dir / "xbl_a.img"
            xbl_a.write_bytes(xbl_u205_bytes)
            h.part_map["gpt_disk"] = gpt_disk
            h.part_map["xbl_a"] = xbl_a

            # Absent androidboot.bootloader + full paired ABL+XBL boot-chain match passes allowlist.
            st = hupd.collect_status(h.ctx)
            self.assertIsNone(st["bootloader"]["version"])
            self.assertEqual(st["bootloader"]["abl_sha256"], sha_u205)
            self.assertEqual(st["bootloader"]["xbl_sha256"], xbl_sha_u205)
            self.assertTrue(st["bootloader"]["allowlisted"])
            self.assertEqual(st["auto_slot_policy_preview"]["selected_policy"], "same-slot")

            # Wrong UFS Boot LUN (0x2 while booted on slot a) MUST fail closed.
            lun_file.write_text("0x00000002\n", encoding="utf-8")
            self.assertFalse(hupd.collect_status(h.ctx)["bootloader"]["allowlisted"])
            lun_file.write_text("0x00000001\n", encoding="utf-8")

            # Corrupted xbl_a segment, flipped MBN signature/cert byte, or corrupt 2nd chained ELF magic MUST fail closed.
            xbl_a.write_bytes(_build_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3", corrupt=True)[0])
            self.assertFalse(hupd.collect_status(h.ctx)["bootloader"]["allowlisted"])
            xbl_a.write_bytes(_build_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3", signature_flip=True)[0])
            self.assertFalse(hupd.collect_status(h.ctx)["bootloader"]["allowlisted"])
            xbl_a.write_bytes(_build_xbl_mbn_v7(b"BOOT.MXF.2.0-01078-WAIPIO-1.90341.3", bad_chain=True)[0])
            self.assertFalse(hupd.collect_status(h.ctx)["bootloader"]["allowlisted"])
            xbl_a.write_bytes(xbl_u205_bytes)

            # Silent PBL fallback (SMEM reports xbl_b's version, absent from xbl_a) MUST fail closed.
            smem_file.write_text("00:BOOT.MXF.2.0-01090-WAIPIO-1.110390.2\n", encoding="utf-8")
            self.assertFalse(hupd.collect_status(h.ctx)["bootloader"]["allowlisted"])
            smem_file.write_text("00:BOOT.MXF.2.0-01078-WAIPIO-1.90341.3\n", encoding="utf-8")

            # Unqualified abl_a inside validated GPT slice (e.g. U_206) MUST fail closed.
            gpt_disk.write_bytes(_build_qcom_gpt(abl_u206, abl_u206))
            st_bad = hupd.collect_status(h.ctx)
            self.assertEqual(st_bad["bootloader"]["abl_sha256"], sha_u206)
            self.assertFalse(st_bad["bootloader"]["allowlisted"])

            # Symlinked gpt_disk MUST fail closed (O_NOFOLLOW).
            gpt_disk.write_bytes(_build_qcom_gpt(abl_u205, abl_u206))
            gpt_sym = h.parts_dir / "gpt_disk_sym.img"
            gpt_sym.symlink_to(gpt_disk)
            h.part_map["gpt_disk"] = gpt_sym
            st_sym = hupd.collect_status(h.ctx)
            self.assertIsNone(st_sym["bootloader"]["abl_sha256"])
            self.assertIsNone(st_sym["bootloader"]["xbl_sha256"])
            self.assertFalse(st_sym["bootloader"]["allowlisted"])

            # Quoted whole arg `"androidboot.bootloader=evil"` and \v / \f separators MUST fail closed without fallback.
            h.part_map["gpt_disk"] = gpt_disk
            for bad_cmdline in ('"androidboot.bootloader=evil" bootconfig\n', "quiet\x0bandroidboot.bootloader=evil\n", "quiet\x0candroidboot.bootloader=evil\n"):
                (h.ctx.proc_dir / "cmdline").write_text(bad_cmdline, encoding="utf-8")
                st_mal = hupd.collect_status(h.ctx)
                self.assertIsNone(st_mal["bootloader"]["abl_sha256"])
                self.assertIsNone(st_mal["bootloader"]["xbl_sha256"])
                self.assertFalse(st_mal["bootloader"]["allowlisted"])


if __name__ == "__main__":
    unittest.main()
