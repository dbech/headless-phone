#!/usr/bin/env python3
"""Unit tests for shared boot/OTA libraries and managed-path policy:
  - rootfs/overlay/usr/local/lib/headless_bootimg.py
  - rootfs/overlay/usr/local/lib/headless_bootctrl.py
  - rootfs/build_system_bundle.py
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import io
import os
import pathlib
import shutil
import struct
import sys
import tempfile
import unittest
import zlib
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._helpers import (  # noqa: E402
    ANDROID_ELF_INIT,
    DTC_MINIMAL_FDT,
    HEADLESS_INIT_SCRIPT,
    build_boot_v2,
    build_boot_v3_v4,
    build_cpio_newc,
    build_dtbo,
    build_gpt_ab_disk,
    build_vbmeta,
    build_vendor_boot,
    encode_lz4_legacy,
    load_script_module,
    make_devinfo_bytes,
    make_headless_ramdisk,
    make_vendor_dlkm_ramdisk,
    pad_to as _pad_to,
)

LIB_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib"
bootctrl = load_script_module(LIB_DIR / "headless_bootctrl.py", "headless_bootctrl")
bootimg = load_script_module(LIB_DIR / "headless_bootimg.py", "headless_bootimg")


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


def build_avb_footer(*, orig_size: int = 40960, vbmeta_offset: int = 40960, vbmeta_size: int = 256) -> bytes:
    ftr = bytearray(64)
    struct.pack_into(">4sIIQQQ", ftr, 0, b"AVBf", 1, 0, orig_size, vbmeta_offset, vbmeta_size)
    return bytes(ftr)


def make_bcb_disk(
    *,
    slot_suffix: str = "_a",
    slot0: tuple[int, int, int] = (15, 3, 1),
    slot1: tuple[int, int, int] = (14, 3, 1),
    nb_slot: int = 2,
    bcb_offset: int = 2048,
    bcb_size: int = 32,
    boot_ctrl_magic: int = 0x42414342,
    boot_ctrl_version: int = 1,
) -> bytes:
    """Build a 4 KiB synthetic `misc` partition containing an AOSP BCB block."""
    disk = bytearray(4096)
    raw = bytearray(bcb_size)
    raw[0:4] = slot_suffix.encode("ascii").ljust(4, b"\x00")
    struct.pack_into("<I", raw, 4, boot_ctrl_magic)
    raw[8] = boot_ctrl_version
    raw[9] = nb_slot & 0x07
    for idx, (prio, tries, ok) in enumerate((slot0, slot1)):
        raw[12 + idx * 2] = (prio & 0x0F) | ((tries & 0x07) << 4) | (0x80 if ok else 0)
    crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF
    struct.pack_into("<I", raw, 28, crc)
    disk[bcb_offset : bcb_offset + bcb_size] = raw
    return bytes(disk)

HAS_REAL_ZSTD = shutil.which("zstd") is not None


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


def make_gpt_disk(
    *,
    sector_size: int = 4096,
    total_sectors: int = 128,
    boot_a_flags: int = 3 | bootctrl.GPT_AB_FLAG_ACTIVE | (3 << bootctrl.GPT_AB_TRIES_SHIFT) | bootctrl.GPT_AB_FLAG_SUCCESSFUL,
    boot_b_flags: int = 2 | (3 << bootctrl.GPT_AB_TRIES_SHIFT) | bootctrl.GPT_AB_FLAG_SUCCESSFUL,
) -> bytes:
    disk, _ = build_gpt_ab_disk(
        sector_size=sector_size,
        total_sectors=total_sectors,
        boot_a_flags=boot_a_flags,
        boot_b_flags=boot_b_flags,
        type_guid=b"\x22" * 16,
    )
    return bytes(disk)



# ---------------------------------------------------------------------------
# 1. headless_bootimg Tests
# ---------------------------------------------------------------------------


class TestHeadlessBootImg(unittest.TestCase):
    def test_parse_headers_v2_v3_v4_vendor_boot_dtbo_vbmeta_and_avbf(self) -> None:
        v2 = bootimg.parse_boot_image_bytes(build_boot_v2(), "boot-v2.img")
        self.assertEqual(v2["format"], "boot")
        self.assertEqual(v2["header_version"], 2)
        self.assertGreater(v2["dtb_size"], 0)
        self.assertTrue(v2["dtb_valid"])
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


    def test_partially_unreadable_android_boot_and_corrupt_init_boot_classifies_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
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

            b_corrupt_rd = base / "boot_corrupt_rd.img"
            ib_and = base / "init_boot_android.img"
            b_corrupt_rd.write_bytes(build_boot_v3_v4(ramdisk_payload=b"CORRUPT_BOOT_RAMDISK"))
            ib_and.write_bytes(build_boot_v3_v4(kernel_payload=b"", ramdisk_payload=make_android_ramdisk(comp="lz4")))
            cls_rev = bootimg.classify_slot(boot_path=b_corrupt_rd, init_boot_path=ib_and)
            self.assertEqual(cls_rev["classification"], "unknown")

    def test_classify_slot_kernelless_and_mixed_headless_avbf_returns_unknown(self) -> None:
        """BUG186: kernel-less or mixed-headless slots carrying an AVBf footer must return unknown, never android."""
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            # 1. Kernel-less boot image carrying headless-phone ramdisk + AVBf footer
            kless = base / "boot_kernelless_avb.img"
            raw_kless = build_boot_v3_v4(
                header_version=4,
                kernel_payload=b"",
                ramdisk_payload=make_headless_ramdisk(kver="6.1.99-headless", comp="lz4"),
                cmdline="headless.root_part=userdata",
            )
            kless.write_bytes(raw_kless + build_avb_footer(orig_size=len(raw_kless), vbmeta_offset=len(raw_kless)))
            cls_kless = bootimg.classify_slot(boot_path=kless)
            self.assertEqual(cls_kless["classification"], "unknown")
            self.assertIn("kernel_size=0", cls_kless["reason"])

            # 2. Mixed generic ramdisks: headless-phone in boot + non-headless script in init_boot + AVBf footer
            b_hl = base / "boot_hl_avb.img"
            raw_hl = build_boot_v3_v4(
                header_version=4,
                ramdisk_payload=make_headless_ramdisk(kver="6.1.99-headless", comp="lz4"),
                cmdline="headless.root_part=userdata",
            )
            b_hl.write_bytes(raw_hl + build_avb_footer(orig_size=len(raw_hl), vbmeta_offset=len(raw_hl)))
            other_script_rd = encode_lz4_legacy(
                build_cpio_newc([("init", 0o100755, b"#!/bin/sh\necho other\n", 1)])
            )
            ib_other = base / "init_boot_other.img"
            ib_other.write_bytes(build_boot_v3_v4(header_version=4, kernel_payload=b"", ramdisk_payload=other_script_rd))
            cls_mixed = bootimg.classify_slot(boot_path=b_hl, init_boot_path=ib_other)
            self.assertEqual(cls_mixed["classification"], "unknown")
            self.assertIn("mixed generic ramdisks", cls_mixed["reason"])

    def test_extract_boot_shim_cmdline_and_classify_slot(self) -> None:
        """BOOT_SHIM (`SHIM` descriptor at +0x2000) /chosen/bootargs feeds classify_slot & shell_mode (xun)."""
        def _build_fdt_bootargs(bootargs: str) -> bytes:
            val = bootargs.encode("utf-8") + b"\x00"
            val_pad = val + b"\x00" * ((4 - len(val) % 4) % 4)
            strings = b"bootargs\x00"
            struct_blk = (
                struct.pack(">I", 1) + b"\x00\x00\x00\x00"
                + struct.pack(">I", 1) + b"chosen\x00\x00"
                + struct.pack(">III", 3, len(val), 0) + val_pad
                + struct.pack(">III", 2, 2, 9)
            )
            off_struct = 56
            off_strings = off_struct + len(struct_blk)
            tot = off_strings + len(strings)
            hdr = struct.pack(">10I", 0xD00DFEED, tot, off_struct, off_strings, 40, 17, 16, 0, len(strings), len(struct_blk))
            return hdr + (b"\x00" * 16) + struct_blk + strings

        def _make_shim_kernel(bootargs: str) -> bytes:
            fdt = _build_fdt_bootargs(bootargs)
            stub = bytearray(bootimg.BOOT_SHIM_DESC_OFFSET + 64)
            dtb_off = bootimg.BOOT_SHIM_DESC_OFFSET + 64
            struct.pack_into("<8Q", stub, bootimg.BOOT_SHIM_DESC_OFFSET, bootimg.BOOT_SHIM_DESC_MAGIC, 0, 0, 0, dtb_off, len(fdt), 0, 0)
            return bytes(stub) + fdt

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            b_xun = base / "boot_xun.img"
            ib_xun = base / "init_boot_xun.img"
            b_xun.write_bytes(
                build_boot_v3_v4(
                    header_version=4,
                    kernel_payload=_make_shim_kernel("console=ttyMSM0 headless.root_part=userdata"),
                    ramdisk_payload=b"",
                    cmdline="",
                )
            )
            ib_xun.write_bytes(
                build_boot_v3_v4(
                    header_version=4,
                    kernel_payload=b"",
                    ramdisk_payload=make_headless_ramdisk(kver="7.3.8", comp="lz4"),
                )
            )
            self.assertEqual(
                bootimg.extract_boot_shim_cmdline(b_xun),
                "console=ttyMSM0 headless.root_part=userdata",
            )
            cls = bootimg.classify_slot(boot_path=b_xun, init_boot_path=ib_xun)
            self.assertEqual(cls["classification"], "headless-phone")
            self.assertFalse(cls["shell_mode"])
            self.assertIn("headless.root_part=userdata", cls["cmdline"])

            # SHIM DTB setting headless.shell=1 must propagate shell_mode=True
            b_shell = base / "boot_xun_shell.img"
            b_shell.write_bytes(
                build_boot_v3_v4(
                    header_version=4,
                    kernel_payload=_make_shim_kernel("headless.root_part=userdata headless.shell=1"),
                    ramdisk_payload=b"",
                    cmdline="",
                )
            )
            cls_shell = bootimg.classify_slot(boot_path=b_shell, init_boot_path=ib_xun)
            self.assertEqual(cls_shell["classification"], "headless-phone")
            self.assertTrue(cls_shell["shell_mode"])

    def test_verify_avb_hash_footer_and_bounded_image(self) -> None:
        if str(REPO_ROOT / "tools") not in sys.path:
            sys.path.insert(0, str(REPO_ROOT / "tools"))
        import avb_footer  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            img = base / "boot.img"
            img.write_bytes(b"ANDROID!" + b"\x11" * 8184)
            part_size = 131072

            with self.assertRaisesRegex(ValueError, "missing required AVB v1.0 AVBf hash footer"):
                bootimg.verify_avb_hash_footer(img, expected_partition="boot", expected_partition_size=8192)

            avb_footer.add_hash_footer(image_path=img, partition_name="boot", partition_size=part_size)
            verified = bootimg.verify_avb_hash_footer(img, expected_partition="boot", expected_partition_size=part_size)
            self.assertEqual(verified["partition_name"], "boot")
            self.assertEqual(verified["partition_size"], part_size)

            with self.assertRaisesRegex(ValueError, "does not equal target partition size"):
                bootimg.verify_avb_hash_footer(img, expected_partition="boot", expected_partition_size=part_size * 2)
            with self.assertRaisesRegex(ValueError, "does not match expected partition"):
                bootimg.verify_avb_hash_footer(img, expected_partition="dtbo", expected_partition_size=part_size)

            corrupt = base / "corrupt.img"
            raw = bytearray(img.read_bytes())
            raw[32] ^= 0x55
            corrupt.write_bytes(bytes(raw))
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                bootimg.verify_avb_hash_footer(corrupt, expected_partition="boot", expected_partition_size=part_size)

            # Forged header-only AVB image declaring kernel_size=4096 outside original_image_size
            forged = base / "forged-boot.img"
            hdr_only = bytearray(4096)
            hdr_only[0:8] = b"ANDROID!"
            struct.pack_into("<IIIII", hdr_only, 8, 4096, 4096, 0, 1584, 0)
            struct.pack_into("<I", hdr_only, 40, 4)
            forged.write_bytes(bytes(hdr_only))
            avb_footer.add_hash_footer(image_path=forged, partition_name="boot", partition_size=part_size)
            forged_avb = bootimg.verify_avb_hash_footer(forged, expected_partition="boot", expected_partition_size=part_size)
            self.assertEqual(forged_avb["original_image_size"], 4096)
            self.assertEqual(bootimg.parse_boot_image_file(forged)["kernel_size"], 4096)
            with self.assertRaisesRegex(ValueError, "truncated ANDROID! v4 image"):
                bootimg.verify_avb_bounded_image(forged, expected_partition="boot", expected_partition_size=part_size)

    def test_validate_boot_image_set_keeps_stock_vendor_boot(self) -> None:
        from tests._helpers import build_boot_shim_kernel

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            b_path = base / "boot.img"
            ib_path = base / "init_boot.img"
            rd = make_headless_ramdisk(kver="7.2.9-xun", comp="lz4")
            b_path.write_bytes(
                build_boot_v3_v4(
                    header_version=4,
                    kernel_payload=build_boot_shim_kernel("headless.root_part=userdata", embedded_initrd=rd),
                    ramdisk_payload=b"",
                )
            )
            ib_path.write_bytes(
                build_boot_v3_v4(
                    header_version=4,
                    kernel_payload=b"",
                    ramdisk_payload=rd,
                )
            )
            plan = [("boot", b_path), ("init_boot", ib_path)]
            with self.assertRaisesRegex(ValueError, "missing vendor_boot or vendor_kernel_boot"):
                bootimg.validate_boot_image_set(plan, expected_hdr_ver=4, keeps_stock_vendor_boot=False)
            parsed = bootimg.validate_boot_image_set(plan, expected_hdr_ver=4, keeps_stock_vendor_boot=True)
            self.assertEqual(set(parsed.keys()), {"boot", "init_boot"})
            self.assertTrue(parsed["boot"].get("boot_shim"))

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
# 3. Managed-Path Policy & build_system_bundle.py
# ---------------------------------------------------------------------------


class TestBuildSystemBundlePolicy(unittest.TestCase):
    def test_arch_connections_desktop_and_distro_protection(self) -> None:
        from rootfs import build_system_bundle as bsb

        for path in (
            "/etc/NetworkManager/system-connections/wlan0.nmconnection",
            "/etc/sddm.conf.d/autologin.conf",
            "/etc/systemd/system/kde-desktop-setup.service",
            "/etc/headless-phone/distro",
        ):
            allowed, reason = bsb.validate_managed_path(path)
            self.assertFalse(allowed)
            self.assertIn("denylist", reason)

    def test_allowlist_denylist_and_path_traversal_rejection(self) -> None:
        from rootfs import build_system_bundle as bsb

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
            "/usr/local/bin//double-slash",
            "/usr/local/bin/trailing/",
            "relative/path.py",
        ]
        for bad in denied_paths:
            ok, _ = bsb.validate_managed_path(bad)
            self.assertFalse(ok, f"expected rejection for {bad!r}")

        allowed_paths = [
            "/usr/local/bin/tpu-ctl",
            "/usr/local/sbin/boot-ctl",
            "/usr/local/lib/headless_bootctrl.py",
            "/usr/local/lib/headless-tpu/headless-tpu-worker",
            "/etc/headless-phone/device.conf",
            "/etc/systemd/system/charge-limit.service",
            "/etc/sysctl.d/90-headless-phone.conf",
            "/etc/udev/rules.d/90-headless-usb-role.rules",
        ]
        for good in allowed_paths:
            ok, reason = bsb.validate_managed_path(good)
            self.assertTrue(ok, f"unexpectedly rejected {good!r}: {reason}")

        # _validate_unit_list enforces strict systemd unit names and deduplicates
        self.assertEqual(
            bsb._validate_unit_list(["charge-limit.service", "charge-limit.service", "display-off@.service"], "units"),
            ["charge-limit.service", "display-off@.service"],
        )
        with self.assertRaises(bsb.UpdateError):
            bsb._validate_unit_list(["../evil.service"], "units")
        with self.assertRaises(bsb.UpdateError):
            bsb._validate_unit_list("not-a-list", "units")

    def test_overlay_tree_respects_managed_path_policy_and_excludes_retired_os_upgrade(self) -> None:
        from rootfs import build_system_bundle as bsb

        overlay_dir = REPO_ROOT / "rootfs" / "overlay"
        staged_paths = []
        for src in sorted(overlay_dir.rglob("*")):
            if src.is_dir() or "__pycache__" in src.parts or src.suffix == ".pyc":
                continue
            abs_path = "/" + "/".join(src.relative_to(overlay_dir).parts)
            staged_paths.append(abs_path)
            ok, reason = bsb.validate_managed_path(abs_path)
            self.assertTrue(ok, f"overlay path {abs_path} rejected by managed-path policy: {reason}")

        self.assertNotIn("/usr/local/sbin/os-upgrade", staged_paths)
        self.assertIn("/usr/local/sbin/boot-ctl", staged_paths)
        self.assertIn("/etc/headless-phone/apt/headless-phone.asc", staged_paths)
        self.assertIn("/etc/headless-phone/apt/headless-phone.sources", staged_paths)
        self.assertIn("/etc/headless-phone/apt/90-headless-phone", staged_paths)
        self.assertIn("/usr/local/sbin/apt-repo-sync", staged_paths)
        self.assertIn("/etc/systemd/system/apt-repo-sync.service", staged_paths)
        self.assertIn("apt-repo-sync.service", bsb.DEFAULT_ENABLED_SERVICES)
        self.assertIn("apt-repo-sync.service", bsb.DEFAULT_LIVE_RESTART_SERVICES)

    @unittest.skipUnless(HAS_REAL_ZSTD, "zstd CLI required for build_system_bundle test")
    def test_build_system_bundle_debian_and_arch_manifests(self) -> None:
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

            deb_tar = base / "headless-phone-system-raven.tar.zst"
            deb_manifest = base / "installed-system-manifest.json"
            m_deb = bsb.build_system_bundle(
                device="raven",
                distro="debian",
                version="v0.9.0-test",
                git_sha="deadbeef1234",
                overlay_dir=REPO_ROOT / "rootfs" / "overlay",
                conf_stage=conf_stage,
                output_tar=deb_tar,
                output_manifest=deb_manifest,
            )
            self.assertEqual(m_deb["schema_version"], 1)
            self.assertEqual(m_deb["distro"], "debian")
            self.assertTrue(deb_tar.is_file())
            self.assertTrue(deb_manifest.is_file())
            deb_paths = {e["path"] for e in m_deb["files"]}
            self.assertNotIn("/usr/local/sbin/os-upgrade", deb_paths)
            self.assertIn("/usr/local/sbin/boot-ctl", deb_paths)
            self.assertIn("/usr/local/sbin/brownout-guard", deb_paths)
            self.assertIn("/etc/headless-phone/apt/headless-phone.sources", deb_paths)

            arch_tar = base / "headless-phone-system-raven-arch.tar.zst"
            m_arch = bsb.build_system_bundle(
                device="raven",
                distro="arch",
                version="v0.9.0-test",
                git_sha="deadbeef1234",
                overlay_dir=REPO_ROOT / "rootfs" / "overlay",
                conf_stage=conf_stage,
                output_tar=arch_tar,
            )
            self.assertEqual(m_arch["schema_version"], 2)
            self.assertEqual(m_arch["distro"], "arch")
            self.assertTrue(arch_tar.is_file())
            arch_paths = {e["path"] for e in m_arch["files"]}
            self.assertNotIn("/usr/local/sbin/apt-repo-sync", arch_paths)
            self.assertIn("pacman-repo-sync.service", m_arch["default_enabled_services"])


if __name__ == "__main__":
    unittest.main()
