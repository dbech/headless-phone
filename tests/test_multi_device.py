#!/usr/bin/env python3
"""Tests for multi-device prep: triage capture kit, Header v2/v4 boot & flash,
Qualcomm GPT A/B bootctrl, portable charge-limit, rootfs quoting safety, and
device-aware hw-status."""

from __future__ import annotations

import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
import zipfile
import zlib
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import flash as flash_mod  # noqa: E402
import triage as triage_mod  # noqa: E402

HW_STATUS_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "hw-status"
_hw_loader = importlib.machinery.SourceFileLoader("headless_hw_status_multi", str(HW_STATUS_PATH))
_hw_spec = importlib.util.spec_from_file_location("headless_hw_status_multi", HW_STATUS_PATH, loader=_hw_loader)
assert _hw_spec and _hw_spec.loader
hw_status_mod = importlib.util.module_from_spec(_hw_spec)
_hw_spec.loader.exec_module(hw_status_mod)

CHARGE_LIMIT_SH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "charge-limit"
MARK_BOOT_OK_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "mark-boot-ok"

if os.name == "posix":
    _hmb_loader = importlib.machinery.SourceFileLoader("headless_mark_boot_ok_multi", str(MARK_BOOT_OK_PATH))
    _hmb_spec = importlib.util.spec_from_file_location("headless_mark_boot_ok_multi", MARK_BOOT_OK_PATH, loader=_hmb_loader)
    assert _hmb_spec and _hmb_spec.loader
    hmb_mod = importlib.util.module_from_spec(_hmb_spec)
    _hmb_spec.loader.exec_module(hmb_mod)
else:
    hmb_mod = None


def _pad_to(data: bytes, page_size: int) -> bytes:
    rem = len(data) % page_size
    return data if rem == 0 else data + b"\x00" * (page_size - rem)


def build_synthetic_cpio_newc(
    entries: list[tuple[str, int, bytes, int]],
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
    trailer_nb = b"TRAILER!!!\x00"
    trailer_hdr = (
        f"{magic}{len(entries) + 1:08x}{0:08x}{0:08x}{0:08x}{1:08x}{0:08x}{0:08x}"
        f"{0:08x}{0:08x}{0:08x}{0:08x}{len(trailer_nb):08x}{0:08x}"
    ).encode("ascii")
    t_raw = trailer_hdr + trailer_nb
    t_raw += b"\x00" * ((4 - len(t_raw) % 4) % 4)
    parts.append(t_raw)
    return b"".join(parts)


def build_synthetic_headless_ramdisk_gz(init_bytes: bytes | None = None) -> bytes:
    """Build a valid gzip-compressed SVR4 newc CPIO archive containing /init."""
    payload = (
        init_bytes
        if init_bytes is not None
        else (REPO_ROOT / "initramfs" / "init").read_bytes().replace(b"\r\n", b"\n")
    )
    cpio = build_synthetic_cpio_newc([("init", 0o100755, payload, 1)])
    return gzip.compress(cpio, mtime=0)


def build_synthetic_boot_v2(
    *,
    page_size: int = 4096,
    cmdline: str = "console=ttyMSM0,115200n8 androidboot.hardware=flame",
    extra_cmdline: str = " cgroup.memory=nokmem",
    product_name: str = "flame",
    kernel_payload: bytes = b"\x1f\x8b\x08\x00FAKE_GZ_KERNEL",
    ramdisk_payload: bytes = b"\x1f\x8b\x08\x00FAKE_GZ_RAMDISK",
    dtb_payload: bytes | None = None,
) -> bytes:
    if dtb_payload is None:
        dtb_payload = _make_valid_fdt()
    os_ver = (13 << 14) | (0 << 7) | 0
    patch = ((2023 - 2000) << 4) | 10
    os_val = (os_ver << 11) | patch
    hdr = bytearray(page_size)
    struct.pack_into(
        "<8s10I",
        hdr,
        0,
        b"ANDROID!",
        len(kernel_payload),
        0x00008000,
        len(ramdisk_payload),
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
    hdr[608:1632] = extra_cmdline.encode("ascii").ljust(1024, b"\x00")
    struct.pack_into("<IQIIQ", hdr, 1632, 0, 0, 1660, len(dtb_payload), 0x01F00000)
    return (
        bytes(hdr)
        + _pad_to(kernel_payload, page_size)
        + _pad_to(ramdisk_payload, page_size)
        + _pad_to(dtb_payload, page_size)
    )


def build_synthetic_boot_v4(
    *,
    header_version: int = 4,
    kernel_payload: bytes = b"\x02\x21\x4c\x18FAKE_LZ4_KERNEL",
    ramdisk_payload: bytes = b"",
    cmdline: str = "",
) -> bytes:
    page_size = 4096
    os_val = (((16 << 14) | (0 << 7) | 0) << 11) | (((2026 - 2000) << 4) | 11)
    hdr_size = 1580 if header_version == 3 else 1584
    hdr = bytearray(page_size)
    struct.pack_into(
        "<8s4I4II",
        hdr,
        0,
        b"ANDROID!",
        len(kernel_payload),
        len(ramdisk_payload),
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
    if ramdisk_payload:
        out += _pad_to(ramdisk_payload, page_size)
    return out


# Real 72-byte FDT compiled by `dtc -I dts -O dtb` from `/dts-v1/; / {};`
DTC_MINIMAL_FDT = bytes.fromhex(
    "d00dfeed00000048000000380000004800000028000000110000001000000000"
    "0000000000000010000000000000000000000000000000000000000100000000"
    "0000000200000009"
)


def _make_valid_fdt() -> bytes:
    return DTC_MINIMAL_FDT


def build_synthetic_vendor_boot_v4(
    *,
    header_version: int = 4,
    page_size: int = 4096,
    product_name: str = "rango",
    cmdline: str = "androidboot.hardware=rango printk.devkmsg=on",
    bootconfig: str = "androidboot.boot_devices=12340000.ufs\nandroidboot.load_modules_parallel=true\n",
    dlkm_payload: bytes = b"\x02\x21\x4c\x18FAKE_DLKM_RD",
    dtb_payload: bytes | None = None,
) -> bytes:
    if dtb_payload is None:
        dtb_payload = _make_valid_fdt()
    header_size = 2112 if header_version == 3 else 2128
    entry_size = 108
    table_size = entry_size
    bc_bytes = bootconfig.encode("utf-8") if header_version >= 4 else b""

    hdr = bytearray(_pad_to(b"\x00" * header_size, page_size))
    struct.pack_into("<8s5I", hdr, 0, b"VNDRBOOT", header_version, page_size, 0x10008000, 0x11000000, len(dlkm_payload))
    hdr[28:2076] = cmdline.encode("ascii").ljust(2048, b"\x00")
    struct.pack_into("<I", hdr, 2076, 0x10000100)
    hdr[2080:2096] = product_name.encode("ascii").ljust(16, b"\x00")[:16]
    if header_version == 3:
        struct.pack_into("<IIQ", hdr, 2096, header_size, len(dtb_payload), 0x11F00000)
        return bytes(hdr) + _pad_to(dlkm_payload, page_size) + _pad_to(dtb_payload, page_size)

    struct.pack_into("<IIQ4I", hdr, 2096, header_size, len(dtb_payload), 0x11F00000, table_size, 1, entry_size, len(bc_bytes))

    table = bytearray(entry_size)
    struct.pack_into("<3I", table, 0, len(dlkm_payload), 0, 3)  # type=3 (dlkm)
    table[12:44] = b"dlkm".ljust(32, b"\x00")

    return (
        bytes(hdr)
        + _pad_to(dlkm_payload, page_size)
        + _pad_to(dtb_payload, page_size)
        + _pad_to(bytes(table), page_size)
        + _pad_to(bc_bytes, page_size)
    )


def build_synthetic_dtbo(entry_count: int = 4) -> bytes:
    entries_off = 32
    entry_sz = 32
    payload_start = entries_off + entry_count * entry_sz
    blob = _make_valid_fdt()
    dtbo_total = payload_start + entry_count * len(blob)
    hdr = struct.pack(">8I", 0xD7B7AB1E, dtbo_total, 32, entry_sz, entry_count, entries_off, 4096, 0)
    entries = bytearray()
    payloads = bytearray()
    for i in range(entry_count):
        off = payload_start + i * len(blob)
        entries += struct.pack(">8I", len(blob), off, i, 0, 0, 0, 0, 0)
        payloads += blob
    return hdr + bytes(entries) + bytes(payloads)


def build_synthetic_vbmeta() -> bytes:
    # Valid 256-byte big-endian AvbVBMetaImageHeader with 0-byte auth/aux blocks
    hdr = bytearray(256)
    struct.pack_into(">4sIIQQI", hdr, 0, b"AVB0", 1, 0, 0, 0, 0)
    return bytes(hdr)


def build_synthetic_gpt_disk(
    *,
    sector_size: int = 4096,
    total_sectors: int = 128,
    num_entries: int = 32,
    entry_size: int = 128,
    boot_a_flags: int = 0x03 | (1 << 2) | (3 << 3),  # prio=3, active=1, tries=3, successful=0
    boot_b_flags: int = 0x02 | (2 << 3),             # prio=2, active=0, tries=2, successful=0
    include_boot_b: bool = True,
    pri_arr_lba_override: int | None = None,
    bak_hdr_lba_override: int | None = None,
    boot_a_first_lba_override: int | None = None,
) -> tuple[bytearray, dict[str, int]]:
    disk = bytearray(total_sectors * sector_size)
    arr_size = num_entries * entry_size
    arr_sectors = (arr_size + sector_size - 1) // sector_size

    pri_hdr_lba = 1
    pri_arr_lba = pri_arr_lba_override if pri_arr_lba_override is not None else 2
    bak_hdr_lba = bak_hdr_lba_override if bak_hdr_lba_override is not None else (total_sectors - 1)
    bak_arr_lba = bak_hdr_lba - arr_sectors
    first_usable = 2 + arr_sectors
    last_usable = bak_arr_lba - 1
    disk_guid = bytes(range(1, 17))

    entries = bytearray(arr_size)

    def write_entry(idx: int, name: str, first_lba: int, last_lba: int, ab_byte: int) -> None:
        off = idx * entry_size
        entries[off : off + 16] = b"\x11" * 16
        entries[off + 16 : off + 32] = bytes([idx + 1]) * 16
        struct.pack_into("<QQ", entries, off + 32, first_lba, last_lba)
        entries[off + 54] = ab_byte & 0xFF
        encoded = name.encode("utf-16-le")[:70]
        entries[off + 56 : off + 56 + len(encoded)] = encoded

    ba_first = boot_a_first_lba_override if boot_a_first_lba_override is not None else first_usable
    write_entry(0, "boot_a", ba_first, max(ba_first, first_usable + 3), boot_a_flags)
    if include_boot_b:
        write_entry(1, "boot_b", first_usable + 4, first_usable + 7, boot_b_flags)

    entries_crc = zlib.crc32(entries) & 0xFFFFFFFF

    def make_header(my_lba: int, alt_lba: int, part_lba: int) -> bytes:
        hdr = bytearray(sector_size)
        struct.pack_into("<8sIIII", hdr, 0, b"EFI PART", 0x00010000, 92, 0, 0)
        struct.pack_into("<QQQQ", hdr, 24, my_lba, alt_lba, first_usable, last_usable)
        hdr[56:72] = disk_guid
        struct.pack_into("<QIII", hdr, 72, part_lba, num_entries, entry_size, entries_crc)
        hcrc = zlib.crc32(hdr[:92]) & 0xFFFFFFFF
        struct.pack_into("<I", hdr, 16, hcrc)
        return bytes(hdr)

    disk[pri_hdr_lba * sector_size : (pri_hdr_lba + 1) * sector_size] = make_header(pri_hdr_lba, bak_hdr_lba, pri_arr_lba)
    disk[pri_arr_lba * sector_size : pri_arr_lba * sector_size + arr_size] = entries
    disk[bak_arr_lba * sector_size : bak_arr_lba * sector_size + arr_size] = entries
    disk[bak_hdr_lba * sector_size : (bak_hdr_lba + 1) * sector_size] = make_header(bak_hdr_lba, pri_hdr_lba, bak_arr_lba)
    meta = {
        "pri_hdr_off": pri_hdr_lba * sector_size,
        "pri_arr_off": pri_arr_lba * sector_size,
        "bak_arr_off": bak_arr_lba * sector_size,
        "bak_hdr_off": bak_hdr_lba * sector_size,
        "arr_size": arr_size,
        "first_usable": first_usable,
    }
    return disk, meta


class TriageCaptureKitTests(unittest.TestCase):
    def test_parse_boot_v2_and_flame_draft(self) -> None:
        raw_v2 = build_synthetic_boot_v2()
        parsed = triage_mod.parse_boot_image_bytes(raw_v2, "boot.img")
        self.assertEqual(parsed["format"], "boot")
        self.assertEqual(parsed["header_version"], 2)
        self.assertEqual(parsed["page_size"], 4096)
        self.assertEqual(parsed["kernel_compression"], "gzip")
        self.assertEqual(parsed["ramdisk_compression"], "gzip")
        self.assertEqual(parsed["os_version"], "13.0.0")
        self.assertEqual(parsed["os_patch_level"], "2023-10")
        self.assertGreater(parsed["dtb_size"], 0)
        self.assertIn("androidboot.hardware=flame", parsed["cmdline"])

        # Verify colons in values AND _b-only partition sizes parse cleanly (P3-1).
        fb_kv = triage_mod.parse_fastboot_getvar(
            "(bootloader) product: flame\n"
            "(bootloader) wifi-mac: aa:bb:cc:dd:ee:ff\n"
            "(bootloader) build-date: 2026-12-04T12:34:56Z\n"
            "(bootloader) version-bootloader: c2f2-0.5-9876543\n"
            "(bootloader) unlocked: yes\n"
            "(bootloader) slot-count: 2\n"
            "(bootloader) current-slot: b\n"
            "(bootloader) slot-successful:b: yes\n"
            "(bootloader) partition-size:boot_b: 0x4000000\n"
            "(bootloader) partition-size:dtbo_b: 0x800000\n"
            "(bootloader) partition-size:super: 0x1e0000000\n"
            "(bootloader) partition-size:misc: 0x100000\n"
        )
        self.assertEqual(fb_kv["wifi-mac"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(fb_kv["build-date"], "2026-12-04T12:34:56Z")
        self.assertEqual(fb_kv["slot-successful:b"], "yes")

        layout = triage_mod.classify_fastboot_layout(fb_kv)
        self.assertEqual(layout["layout"], "header-v2-legacy")
        self.assertEqual(layout["inferred_header_version"], 2)
        self.assertFalse(layout["has_vendor_boot"])
        self.assertFalse(layout["has_init_boot"])
        self.assertTrue(layout["has_ab"])
        self.assertTrue(layout["has_super"])
        self.assertEqual(layout["partition_sizes"]["boot"], 67108864)
        self.assertEqual(layout["partition_sizes"]["dtbo"], 8388608)

        adb_info = {
            "props": {
                "ro.product.device": "flame",
                "ro.product.model": "Pixel 4",
                "ro.board.platform": "msmnile",
                "ro.boot.boot_devices": "soc/1d84000.ufshc",
            },
            "cmdline": parsed["cmdline"],
            "bootconfig": "",
        }
        draft = triage_mod.generate_device_env_draft(
            adb_info=adb_info,
            fastboot_info=layout,
            image_info={"boot.img": parsed},
        )
        self.assertIn('DEVICE_CODENAME="flame"', draft)
        self.assertIn('KERNEL_BACKEND="mainline"', draft)
        self.assertIn('BOOT_HEADER_VERSION="2"', draft)
        self.assertIn('HAS_VENDOR_BOOT="0"', draft)
        self.assertIn('HAS_DTBO="1"', draft)
        self.assertIn('DTBO_FILE="dtbo.img"', draft)
        self.assertIn('DTBO_DTS_FILES=""', draft)
        self.assertIn('RAMDISK_COMPRESSION="gzip"', draft)
        self.assertIn('BOOTCTRL_BACKEND="none"', draft)
        self.assertIn('BUILD_TPU_RUNTIME="${BUILD_TPU_RUNTIME:-0}"', draft)
        self.assertNotIn("cgroup.memory=nokmem", draft)

        if os.name == "posix":
            with tempfile.TemporaryDirectory() as td:
                dp = pathlib.Path(td) / "device.env"
                dp.write_text(draft, encoding="utf-8")
                r = subprocess.run(["bash", "-c", 'set -euo pipefail; source "$1"', "_", str(dp)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_parse_nested_factory_zip_truncated_member_and_bundle_merge_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inner_buf = io.BytesIO()
            with zipfile.ZipFile(inner_buf, "w") as izf:
                izf.writestr("boot.img", build_synthetic_boot_v4())
                izf.writestr("init_boot.img", build_synthetic_boot_v4(kernel_payload=b"", ramdisk_payload=b"\x02\x21\x4c\x18INITRD"))
                izf.writestr("vendor_kernel_boot.img", build_synthetic_vendor_boot_v4())
                izf.writestr("dtbo.img", build_synthetic_dtbo(entry_count=6))
                # Truncated recognized ANDROID! member must be reported per-member, never raise struct.error (P2-7)
                izf.writestr("vendor_boot.img", b"VNDRBOOT\x04\x00\x00\x00")

            outer_zip = pathlib.Path(td) / "rango-factory-test.zip"
            with zipfile.ZipFile(outer_zip, "w") as ozf:
                ozf.writestr("rango/image-rango-test.zip", inner_buf.getvalue())

            images = triage_mod.inspect_image_source(outer_zip)
            self.assertIn("boot.img", images)
            self.assertIn("init_boot.img", images)
            self.assertIn("vendor_kernel_boot.img", images)
            self.assertIn("dtbo.img", images)
            self.assertEqual(images["vendor_boot.img"]["format"], "unknown")
            self.assertIn("truncated", images["vendor_boot.img"]["error"])
            self.assertEqual(images["vendor_kernel_boot.img"]["header_version"], 4)
            self.assertEqual(images["vendor_kernel_boot.img"]["ramdisk_table"][0]["type_name"], "dlkm")
            self.assertIn("12340000.ufs", images["vendor_kernel_boot.img"]["bootconfig"])
            self.assertEqual(images["dtbo.img"]["entry_count"], 6)

            # Standalone renamed image (flame-boot.img) must still drive v2 + mainline offline draft (R3 P3)!
            standalone_path = pathlib.Path(td) / "flame-boot.img"
            standalone_path.write_bytes(build_synthetic_boot_v2(product_name="flame"))
            standalone_imgs = triage_mod.inspect_image_source(standalone_path)
            standalone_draft = triage_mod.generate_device_env_draft(image_info=standalone_imgs)
            self.assertIn('DEVICE_CODENAME="flame"', standalone_draft)
            self.assertIn('BOOT_HEADER_VERSION="2"', standalone_draft)
            self.assertIn('KERNEL_BACKEND="mainline"', standalone_draft)
            self.assertIn('HAS_DTBO="0"', standalone_draft)
            self.assertIn('DTBO_FILE=""', standalone_draft)

            # Malformed images MUST fail binary validation (R3 P1-4):
            # 1) DTBO entry extending past EOF
            bad_dtbo = bytearray(build_synthetic_dtbo(entry_count=1))
            struct.pack_into(">I", bad_dtbo, 32, 999999)  # dt_size > EOF
            with self.assertRaises(ValueError):
                triage_mod.parse_boot_image_bytes(bytes(bad_dtbo), "bad.dtbo")
            # 2) Header v2 recovery_dtbo overlapping kernel at page_size
            bad_rdtbo_v2 = bytearray(build_synthetic_boot_v2())
            struct.pack_into("<IQ", bad_rdtbo_v2, 1632, 64, 4096)  # overlaps kernel at offset 4096
            with self.assertRaises(ValueError):
                triage_mod.parse_boot_image_bytes(bytes(bad_rdtbo_v2), "bad_v2.img")
            # 3) VNDRBOOT v4 declaring v3 header_size (2112 instead of 2128)
            bad_vboot_sz = bytearray(build_synthetic_vendor_boot_v4())
            struct.pack_into("<I", bad_vboot_sz, 2096, 2112)
            with self.assertRaises(ValueError):
                triage_mod.parse_boot_image_bytes(bytes(bad_vboot_sz), "bad_v4_vboot.img")

            # 4) Header v2 with 512-byte page_size (smaller than 1660-byte header) (R4 P1-4)
            bad_v2_ps = bytearray(build_synthetic_boot_v2(page_size=4096))
            struct.pack_into("<I", bad_v2_ps, 36, 512)
            with self.assertRaises(ValueError):
                triage_mod.parse_boot_image_bytes(bytes(bad_v2_ps), "bad_ps512.img")
            # 5) Header v2 with recovery_dtbo placed AFTER the DTB (wrong section order, R4 P1-4)
            bad_v2_order = bytearray(build_synthetic_boot_v2(page_size=4096)) + (b"\x00" * 4096)
            # Normal layout: page0=hdr, page1=kernel, page2=ramdisk, page3=dtb (0x3000); placing recovery_dtbo at 0x4000 is invalid!
            struct.pack_into("<IQ", bad_v2_order, 1632, 64, 4096 * 4)
            with self.assertRaises(ValueError):
                triage_mod.parse_boot_image_bytes(bytes(bad_v2_order), "bad_rdtbo_order.img")

            # Offline draft from unambiguous rango factory zip must infer DEVICE_CODENAME="rango" + grapheneos-6.18 (P3-1)
            offline_draft = triage_mod.generate_device_env_draft(image_info=images)
            self.assertIn('DEVICE_CODENAME="rango"', offline_draft)
            self.assertIn('KERNEL_BACKEND="grapheneos-6.18"', offline_draft)
            self.assertIn('KLEAF_TARGET="rango"', offline_draft)

            # Conflicting product hints (raven + oriole in one bundle) MUST fail closed for either phone (P2-2)!
            conflict_imgs = {
                "boot.img": build_synthetic_boot_v2(product_name="raven", cmdline="androidboot.hardware=oriole"),
            }
            parsed_conflict = {"boot.img": triage_mod.parse_boot_image_bytes(conflict_imgs["boot.img"], "boot.img")}
            ok_c, reason_c = triage_mod.validate_image_device_match(
                device_codename="raven",
                image_info=parsed_conflict,
            )
            self.assertFalse(ok_c)
            self.assertIn("conflicting", reason_c)

            # Merging rango images into a flame device bundle must fail closed (P2-6)!
            flame_dir = pathlib.Path(td) / "triage_flame"
            with self.assertRaises(SystemExit):
                triage_mod.write_profile_bundle(
                    flame_dir,
                    {"props": {"ro.product.device": "flame", "ro.product.model": "Pixel 4"}},
                    None,
                    images,
                )

            # Capturing ADB first, then Fastboot on the same serial must PRESERVE ADB data (P2-6)!
            rango_dir = pathlib.Path(td) / "triage_rango"
            adb_rango = {
                "serial": "SER1",
                "props": {"ro.product.device": "rango", "ro.product.model": "Pixel 10 Pro Fold", "ro.soc.model": "laguna"},
                "cmdline": "",
                "bootconfig": "",
            }
            triage_mod.write_profile_bundle(rango_dir, adb_rango, None, None)

            fb_kv = triage_mod.parse_fastboot_getvar(
                "(bootloader) product: rango\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) current-slot: a\n"
                "(bootloader) partition-size:boot_a: 0x4000000\n"
                "(bootloader) partition-size:init_boot_a: 0x800000\n"
                "(bootloader) partition-size:vendor_boot_a: 0x4000000\n"
                "(bootloader) partition-size:vendor_kernel_boot_a: 0x4000000\n"
                "(bootloader) partition-size:dtbo_a: 0x1000000\n"
                "(bootloader) partition-size:devinfo: 0x2000\n"
                "(bootloader) partition-size:super: 0x300000000\n"
            )
            layout = triage_mod.classify_fastboot_layout(fb_kv)
            self.assertEqual(layout["layout"], "header-v4-5part")
            triage_mod.write_profile_bundle(rango_dir, None, layout, images)

            merged = json.loads((rango_dir / "triage-summary.json").read_text(encoding="utf-8"))
            self.assertEqual(merged["adb"]["props"]["ro.product.model"], "Pixel 10 Pro Fold")
            self.assertEqual(merged["fastboot"]["layout"], "header-v4-5part")
            self.assertIn("vendor_kernel_boot.img", merged["images"])

            draft = (rango_dir / "device.env.draft").read_text(encoding="utf-8")
            self.assertIn('DEVICE_NAME="Pixel 10 Pro Fold"', draft)
            self.assertIn('KERNEL_BACKEND="grapheneos-6.18"', draft)
            self.assertIn('KLEAF_TARGET="rango"', draft)
            self.assertIn('HAS_INIT_BOOT="1"', draft)
            self.assertIn('HAS_VENDOR_BOOT="1"', draft)
            self.assertIn('HAS_VENDOR_KERNEL_BOOT="1"', draft)
            self.assertIn('BOOT_DEVICE="12340000.ufs"', draft)
            self.assertIn('BOOTCTRL_BACKEND="none"', draft)

            # Distinct BOOT_PAGESIZE (4096) vs VENDOR_BOOT_PAGESIZE (2048) on Raven-like bundles (R4 P3)
            raven_draft = triage_mod.generate_device_env_draft(
                image_info={
                    "boot.img": triage_mod.parse_boot_image_bytes(build_synthetic_boot_v4(), "boot.img"),
                    "vendor_boot.img": triage_mod.parse_boot_image_bytes(
                        build_synthetic_vendor_boot_v4(page_size=2048, product_name="raven", cmdline="androidboot.hardware=raven"),
                        "vendor_boot.img",
                    ),
                }
            )
            self.assertIn('BOOT_PAGESIZE="4096"', raven_draft)
            self.assertIn('VENDOR_BOOT_PAGESIZE="2048"', raven_draft)

            # R5b P2-4: Explicit fastboot `has_dtbo=False` on v4 MUST emit HAS_DTBO="0" & DTBO_FILE="",
            # while missing partition-table evidence (`has_dtbo=None`) keeps the v4 default HAS_DTBO="1".
            nodtbo_kv = triage_mod.parse_fastboot_getvar(
                "(bootloader) product: nodtbodev\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) current-slot: a\n"
                "(bootloader) partition-size:boot_a: 0x4000000\n"
                "(bootloader) partition-size:vendor_boot_a: 0x4000000\n"
            )
            nodtbo_layout = triage_mod.classify_fastboot_layout(nodtbo_kv)
            self.assertIs(nodtbo_layout["has_dtbo"], False)
            nodtbo_draft = triage_mod.generate_device_env_draft(fastboot_info=nodtbo_layout)
            self.assertIn('HAS_DTBO="0"', nodtbo_draft)
            self.assertIn('DTBO_FILE=""', nodtbo_draft)

            explicit_false_draft = triage_mod.generate_device_env_draft(
                fastboot_info={"product": "nodtbodev", "inferred_header_version": 4, "has_dtbo": False}
            )
            self.assertIn('HAS_DTBO="0"', explicit_false_draft)
            self.assertIn('DTBO_FILE=""', explicit_false_draft)

            missing_ev_layout = triage_mod.classify_fastboot_layout({"product": "unknownv4"})
            self.assertIsNone(missing_ev_layout["has_dtbo"])
            missing_ev_draft = triage_mod.generate_device_env_draft(fastboot_info=missing_ev_layout)
            self.assertIn('HAS_DTBO="1"', missing_ev_draft)
            self.assertIn('DTBO_FILE="dtbo.img"', missing_ev_draft)

            # R6 P2-3: Slot-only v4 capture (`has-slot:*` with empty `all_partition_sizes`) MUST
            # preserve `has_dtbo=False` -> HAS_DTBO="0", and `partition-type:dtbo_b: raw` MUST count
            # as DTBO presence (consistent with flash.py preflight).
            slot_only_kv = triage_mod.parse_fastboot_getvar(
                "(bootloader) product: slotonlyv4\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) has-slot:boot: yes\n"
                "(bootloader) has-slot:vendor_boot: yes\n"
            )
            slot_only_layout = triage_mod.classify_fastboot_layout(slot_only_kv)
            self.assertEqual(slot_only_layout["layout"], "header-v4-classic")
            self.assertIs(slot_only_layout["has_dtbo"], False)
            self.assertEqual(slot_only_layout["all_partition_sizes"], {})
            slot_only_draft = triage_mod.generate_device_env_draft(fastboot_info=slot_only_layout)
            self.assertIn('HAS_DTBO="0"', slot_only_draft)
            self.assertIn('DTBO_FILE=""', slot_only_draft)

            ptype_dtbo_kv = triage_mod.parse_fastboot_getvar(
                "(bootloader) product: ptypedtbo\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) partition-size:boot_b: 0x4000000\n"
                "(bootloader) partition-size:vendor_boot_b: 0x4000000\n"
                "(bootloader) partition-type:dtbo_b: raw\n"
            )
            ptype_dtbo_layout = triage_mod.classify_fastboot_layout(ptype_dtbo_kv)
            self.assertIs(ptype_dtbo_layout["has_dtbo"], True)
            ptype_dtbo_draft = triage_mod.generate_device_env_draft(fastboot_info=ptype_dtbo_layout)
            self.assertIn('HAS_DTBO="1"', ptype_dtbo_draft)
            self.assertIn('DTBO_FILE="dtbo.img"', ptype_dtbo_draft)

            # R5b P3-5: Parsed vendor_kernel_boot.img with 8192-byte page_size and empty DTB/cmdline/bootconfig
            # MUST still emit VENDOR_BOOT_PAGESIZE="8192" (both alone and alongside vendor_boot.img).
            empty_vkb_8k = triage_mod.parse_boot_image_bytes(
                build_synthetic_vendor_boot_v4(
                    page_size=8192,
                    product_name="rango",
                    cmdline="",
                    bootconfig="",
                    dtb_payload=b"",
                ),
                "vendor_kernel_boot.img",
            )
            vkb_8k_only_draft = triage_mod.generate_device_env_draft(
                image_info={
                    "boot.img": triage_mod.parse_boot_image_bytes(build_synthetic_boot_v4(), "boot.img"),
                    "vendor_kernel_boot.img": empty_vkb_8k,
                }
            )
            self.assertIn('VENDOR_BOOT_PAGESIZE="8192"', vkb_8k_only_draft)

            vkb_8k_plus_vb_draft = triage_mod.generate_device_env_draft(
                image_info={
                    "boot.img": triage_mod.parse_boot_image_bytes(build_synthetic_boot_v4(), "boot.img"),
                    "vendor_kernel_boot.img": empty_vkb_8k,
                    "vendor_boot.img": triage_mod.parse_boot_image_bytes(
                        build_synthetic_vendor_boot_v4(page_size=4096, product_name="rango", cmdline="androidboot.hardware=rango"),
                        "vendor_boot.img",
                    ),
                }
            )
            self.assertIn('VENDOR_BOOT_PAGESIZE="8192"', vkb_8k_plus_vb_draft)

            # R10 P2-2 + R11 P3-3: Empty `current-slot` with `slot-count: 0`, `has-slot:boot: no`,
            # and zero-size `boot_a: 0` / `boot_b: 0` placeholders MUST classify as non-A/B and
            # pick the positive bare `boot` partition size!
            unslotted_empty_cs_kv = triage_mod.parse_fastboot_getvar(
                "(bootloader) product: legacydev\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) slot-count: 0\n"
                "(bootloader) current-slot: \n"
                "(bootloader) has-slot:boot: no\n"
                "(bootloader) partition-size:boot_a: 0\n"
                "(bootloader) partition-size:boot_b: 0\n"
                "(bootloader) partition-size:boot: 0x4000000\n"
            )
            unslotted_layout = triage_mod.classify_fastboot_layout(unslotted_empty_cs_kv)
            self.assertFalse(unslotted_layout["has_ab"])
            self.assertEqual(unslotted_layout["slot_count"], 0)
            self.assertEqual(unslotted_layout["partition_sizes"]["boot"], 0x4000000)

            # R10 P2-3 + R11 P3-2: Invalid v3 `init_boot.img` (or valid v4 gzip `init_boot.img`
            # conflicting with an LZ4 `boot.img` ramdisk) MUST NOT flip HAS_INIT_BOOT="1", MUST NOT
            # override RAMDISK_COMPRESSION, and MUST emit a clear `# WARNING:` in the draft!
            v4_boot_with_rd = triage_mod.parse_boot_image_bytes(
                build_synthetic_boot_v4(ramdisk_payload=b"\x02\x21\x4c\x18BOOTRD"), "boot.img"
            )
            v3_init_boot = triage_mod.parse_boot_image_bytes(
                build_synthetic_boot_v4(header_version=3, kernel_payload=b"", ramdisk_payload=b"\x1f\x8bIBRD"),
                "init_boot.img",
            )
            bad_ib_draft = triage_mod.generate_device_env_draft(
                image_info={"boot.img": v4_boot_with_rd, "init_boot.img": v3_init_boot}
            )
            self.assertIn('HAS_INIT_BOOT="0"', bad_ib_draft)
            self.assertIn('RAMDISK_COMPRESSION="lz4"', bad_ib_draft)
            self.assertIn("# WARNING: ignored invalid init_boot.img", bad_ib_draft)

            v4_init_boot = triage_mod.parse_boot_image_bytes(
                build_synthetic_boot_v4(header_version=4, kernel_payload=b"", ramdisk_payload=b"\x1f\x8bIBRD"),
                "init_boot.img",
            )
            conflict_ib_draft = triage_mod.generate_device_env_draft(
                image_info={"boot.img": v4_boot_with_rd, "init_boot.img": v4_init_boot}
            )
            self.assertIn('HAS_INIT_BOOT="0"', conflict_ib_draft)
            self.assertIn('RAMDISK_COMPRESSION="lz4"', conflict_ib_draft)
            self.assertIn("# WARNING: conflict: boot.img carries a ramdisk", conflict_ib_draft)

            # R12 P3-2: Empty vendor ramdisk (`ramdisk_compression="none"`) MUST NOT mask a gzip boot.img!
            empty_vb = triage_mod.parse_boot_image_bytes(
                build_synthetic_vendor_boot_v4(product_name="testgz", dlkm_payload=b""), "vendor_boot.img"
            )
            self.assertEqual(empty_vb["ramdisk_compression"], "none")
            gz_v4_boot = triage_mod.parse_boot_image_bytes(
                build_synthetic_boot_v4(ramdisk_payload=b"\x1f\x8b\x08\x00GZRD"), "boot.img"
            )
            empty_vb_draft = triage_mod.generate_device_env_draft(
                image_info={"boot.img": gz_v4_boot, "vendor_boot.img": empty_vb}
            )
            self.assertIn('RAMDISK_COMPRESSION="gzip"', empty_vb_draft)

    def test_parse_adb_getprop(self) -> None:
        parsed = triage_mod.parse_adb_getprop(
            "[ro.product.device]: [flame]\n"
            "[ro.product.model]: [Pixel 4]\n"
            "[ro.boot.boot_devices]: [soc/1d84000.ufshc]\n"
        )
        self.assertEqual(parsed["ro.product.device"], "flame")
        self.assertEqual(parsed["ro.product.model"], "Pixel 4")
        self.assertEqual(parsed["ro.boot.boot_devices"], "soc/1d84000.ufshc")

    def test_sm8450_xperia_triage_classification_avb_footer_and_draft(self) -> None:
        # 1. Fastboot getvar all modeled on Sony Xperia 1 IV (XQ-CT72 / pdx223 / SM8450)
        qcom_kv = triage_mod.parse_fastboot_getvar(
            "(bootloader) product:XQ-CT72\n"
            "(bootloader) variant:SM_ UFS\n"
            "(bootloader) version-bootloader:8450-0001_X_Boot_SM8450_LA2.0_U_206\n"
            "(bootloader) version-baseband:64.2.A.2.265\n"
            "(bootloader) unlocked:yes\n"
            "(bootloader) slot-count:2\n"
            "(bootloader) current-slot:b\n"
            "(bootloader) has-slot:boot:yes\n"
            "(bootloader) partition-size:xbl_a: 0x762000\n"
            "(bootloader) partition-size:abl_a: 0x180000\n"
            "(bootloader) partition-size:aop_a: 0x80000\n"
            "(bootloader) partition-size:boot_a: 0x6000000\n"
            "(bootloader) partition-size:vendor_boot_a: 0x6000000\n"
            "(bootloader) partition-size:dtbo_a: 0x1800000\n"
            "(bootloader) partition-size:devinfo: 0x1000\n"
            "(bootloader) partition-size:misc: 0x100000\n"
            "(bootloader) partition-size:super: 0x360000000\n"
        )
        layout = triage_mod.classify_fastboot_layout(qcom_kv)
        self.assertTrue(layout["is_qcom"])
        self.assertEqual(layout["detected_soc"], "sm8450")
        self.assertEqual(layout["layout"], "header-v4-classic")
        self.assertEqual(layout["inferred_header_version"], 4)
        self.assertTrue(layout["has_dtbo"])
        self.assertEqual(layout["bootctrl_hint"], "gpt-ab (verify on hardware; keep none initially)")

        # Fastboot-only draft resolves known SKU XQ-CT72 to canonical codename pdx223 while retaining raw XQ-CT72 in FASTBOOT_PRODUCTS
        fb_only_draft = triage_mod.generate_device_env_draft(fastboot_info=layout)
        self.assertIn('DEVICE_CODENAME="pdx223"', fb_only_draft)
        self.assertIn('DEVICE_SOC="sm8450"', fb_only_draft)
        self.assertIn('FASTBOOT_PRODUCTS="pdx223 XQ-CT72 XQ-CT54 XQ-CT62"', fb_only_draft)
        self.assertIn('KERNEL_BACKEND="mainline"', fb_only_draft)
        self.assertIn('HAS_DTBO="1"', fb_only_draft)
        self.assertIn('DTBO_FILE="dtbo.img"', fb_only_draft)
        self.assertIn('DTBO_DTS_FILES=""', fb_only_draft)
        self.assertIn('VENDOR_BOOT_PAGESIZE="4096"', fb_only_draft)
        self.assertIn('KERNEL_BASE="0x00000000"', fb_only_draft)
        self.assertIn('KERNEL_IMAGE="Image"', fb_only_draft)
        self.assertIn('AVB_HASH_FOOTER="1"', fb_only_draft)
        self.assertIn('VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK="1"', fb_only_draft)
        self.assertIn("gpt-ab (verify on hardware; keep none initially)", fb_only_draft)

        # 2. Uncompressed ARM64 Image + AVBf footer detection + generic androidboot.hardware filtering
        arm64_image = bytearray(128)
        arm64_image[0:2] = b"MZ"
        arm64_image[56:60] = b"ARM\x64"
        avb_footer = struct.pack("!4s2LQQQ28x", b"AVBf", 1, 0, 4096, 4096, 256)

        raw_boot_no_avb = build_synthetic_boot_v4(kernel_payload=bytes(arm64_image), ramdisk_payload=b"\x02\x21\x4c\x18RD")
        parsed_no_avb = triage_mod.parse_boot_image_bytes(raw_boot_no_avb, "boot.img")
        self.assertEqual(parsed_no_avb["kernel_compression"], "uncompressed")
        self.assertFalse(parsed_no_avb["has_avb_footer"])

        raw_boot_avb = raw_boot_no_avb + (b"\x00" * (4096 - 64)) + avb_footer
        parsed_boot_avb = triage_mod.parse_boot_image_bytes(raw_boot_avb, "boot.img")
        self.assertTrue(parsed_boot_avb["has_avb_footer"])

        raw_vboot_qcom = bytearray(
            build_synthetic_vendor_boot_v4(
                page_size=4096,
                product_name="pdx223",
                cmdline="console=ttyMSM0,115200n8",
                bootconfig="androidboot.hardware=qcom\nandroidboot.boot_devices=1d84000.ufshc\n",
            )
        )
        # Mark single vendor ramdisk table entry as type=1 (platform) instead of dlkm
        hdr_pages = (2128 + 4095) // 4096
        rd_pages = (len(b"\x02\x21\x4c\x18FAKE_DLKM_RD") + 4095) // 4096
        dtb_pages = (len(b"\xd0\x0d\xfe\xedFAKE_LAGUNA_DTB") + 4095) // 4096
        table_off = 4096 * (hdr_pages + rd_pages + dtb_pages)
        struct.pack_into("<I", raw_vboot_qcom, table_off + 8, 1)  # type=1 (platform)
        raw_vboot_avb = bytes(raw_vboot_qcom) + (b"\x00" * (4096 - 64)) + avb_footer
        parsed_vboot_avb = triage_mod.parse_boot_image_bytes(raw_vboot_avb, "vendor_boot.img")
        self.assertTrue(parsed_vboot_avb["has_avb_footer"])
        self.assertEqual(parsed_vboot_avb["ramdisk_table"][0]["type_name"], "platform")

        raw_dtbo_avb = build_synthetic_dtbo(entry_count=2) + (b"\x00" * 64) + avb_footer
        parsed_dtbo_avb = triage_mod.parse_boot_image_bytes(raw_dtbo_avb, "dtbo.img")
        self.assertTrue(parsed_dtbo_avb["has_avb_footer"])

        # Generic androidboot.hardware tokens (qcom/mtk/exynos) must be filtered out of product hints
        for generic_hw in ("qcom", "mtk", "exynos"):
            vb_gen = triage_mod.parse_boot_image_bytes(
                build_synthetic_vendor_boot_v4(
                    product_name="pdx223",
                    cmdline=f"androidboot.hardware={generic_hw}",
                    bootconfig=f"androidboot.hardware={generic_hw}\n",
                ),
                "vendor_boot.img",
            )
            hints = triage_mod.extract_image_product_hints({"vendor_boot.img": vb_gen})
            self.assertEqual(hints, {"pdx223"})
            ok_match, _reason = triage_mod.validate_image_device_match(
                device_codename="pdx223",
                image_info={"vendor_boot.img": vb_gen},
            )
            self.assertTrue(ok_match)

        # Combined draft with parsed images must source cleanly under bash
        full_draft = triage_mod.generate_device_env_draft(
            adb_info={"props": {"ro.product.device": "pdx223", "ro.product.model": "Sony Xperia 1 IV"}},
            fastboot_info=layout,
            image_info={
                "boot.img": parsed_boot_avb,
                "vendor_boot.img": parsed_vboot_avb,
                "dtbo.img": parsed_dtbo_avb,
            },
        )
        self.assertIn('DEVICE_CODENAME="pdx223"', full_draft)
        self.assertIn('FASTBOOT_PRODUCTS="pdx223 XQ-CT72 XQ-CT54 XQ-CT62"', full_draft)
        self.assertIn('KERNEL_IMAGE="Image"', full_draft)
        self.assertIn('AVB_HASH_FOOTER="1"', full_draft)
        self.assertIn('VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK="1"', full_draft)
        self.assertIn('BOOT_DEVICE="1d84000.ufshc"', full_draft)
        if os.name == "posix":
            with tempfile.TemporaryDirectory() as td:
                dp = pathlib.Path(td) / "device.env"
                dp.write_text(full_draft, encoding="utf-8")
                r = subprocess.run(["bash", "-c", 'set -euo pipefail; source "$1"', "_", str(dp)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_triage_canonical_alias_resolution_and_cross_device_rejection(self) -> None:
        aliases = triage_mod._load_known_device_aliases()
        self.assertIn("xq-ct72", aliases)
        self.assertEqual(aliases["xq-ct72"], ("pdx223", ["pdx223", "XQ-CT72", "XQ-CT54", "XQ-CT62"]))
        self.assertEqual(aliases["pdx223"], ("pdx223", ["pdx223", "XQ-CT72", "XQ-CT54", "XQ-CT62"]))
        self.assertEqual(aliases["xq-ct54"][0], "pdx223")
        self.assertEqual(aliases["xq-ct62"][0], "pdx223")

        qcom_fb = triage_mod.classify_fastboot_layout(
            triage_mod.parse_fastboot_getvar(
                "(bootloader) product:XQ-CT72\n"
                "(bootloader) variant:SM_ UFS\n"
                "(bootloader) version-bootloader:8450-0001_X_Boot_SM8450_LA2.0_U_206\n"
                "(bootloader) slot-count:2\n"
                "(bootloader) current-slot:a\n"
                "(bootloader) partition-size:boot_a: 0x6000000\n"
                "(bootloader) partition-size:vendor_boot_a: 0x6000000\n"
                "(bootloader) partition-size:dtbo_a: 0x1800000\n"
            )
        )
        adb_pdx = {
            "serial": "PDX223TEST01",
            "props": {"ro.product.device": "pdx223", "ro.product.model": "Sony Xperia 1 IV"},
            "cmdline": "",
            "bootconfig": "",
        }
        pdx_vboot = triage_mod.parse_boot_image_bytes(
            build_synthetic_vendor_boot_v4(
                page_size=4096,
                product_name="pdx223",
                cmdline="console=ttyMSM0,115200n8",
                bootconfig="androidboot.hardware=qcom\nandroidboot.boot_devices=1d84000.ufshc\n",
            ),
            "vendor_boot.img",
        )
        pdx_imgs = {"vendor_boot.img": pdx_vboot}

        # validate_image_device_match matches fastboot SKU XQ-CT72 against pdx223 image hints
        ok_alias, _ = triage_mod.validate_image_device_match(device_codename="XQ-CT72", image_info=pdx_imgs)
        self.assertTrue(ok_alias)
        # Mixed hints {'XQ-CT72', 'pdx223'} collapse to single canonical 'pdx223'
        mixed_vboot = triage_mod.parse_boot_image_bytes(
            build_synthetic_vendor_boot_v4(page_size=4096, product_name="XQ-CT72", cmdline="androidboot.hardware=pdx223"),
            "vendor_boot.img",
        )
        ok_mixed, _ = triage_mod.validate_image_device_match(
            device_codename="pdx223", image_info={"vendor_boot.img": mixed_vboot}
        )
        self.assertTrue(ok_mixed)
        # Unrelated device (raven vs pdx223 / XQ-CT72) is still rejected
        ok_wrong, _ = triage_mod.validate_image_device_match(device_codename="raven", image_info=pdx_imgs)
        self.assertFalse(ok_wrong)

        with tempfile.TemporaryDirectory() as td:
            # 1. ADB=pdx223 saved first, then fastboot=XQ-CT72 + pdx223 images merges cleanly!
            cap_dir = pathlib.Path(td) / "xperia_adb_then_fb"
            triage_mod.write_profile_bundle(cap_dir, adb_pdx, None, None)
            triage_mod.write_profile_bundle(cap_dir, None, qcom_fb, pdx_imgs)
            draft = (cap_dir / "device.env.draft").read_text(encoding="utf-8")
            self.assertIn('DEVICE_CODENAME="pdx223"', draft)
            self.assertIn("XQ-CT72", draft)
            self.assertIn('FASTBOOT_PRODUCTS="pdx223 XQ-CT72 XQ-CT54 XQ-CT62"', draft)

            # 2. Fastboot=XQ-CT72 saved first, then ADB=pdx223 merges cleanly!
            rev_dir = pathlib.Path(td) / "xperia_fb_then_adb"
            triage_mod.write_profile_bundle(rev_dir, None, qcom_fb, pdx_imgs)
            triage_mod.write_profile_bundle(rev_dir, adb_pdx, None, None)
            rev_draft = (rev_dir / "device.env.draft").read_text(encoding="utf-8")
            self.assertIn('DEVICE_CODENAME="pdx223"', rev_draft)
            self.assertIn('FASTBOOT_PRODUCTS="pdx223 XQ-CT72 XQ-CT54 XQ-CT62"', rev_draft)

            # 3. Unrelated saved capture (raven) + fastboot=XQ-CT72 MUST fail closed!
            mismatch_dir = pathlib.Path(td) / "raven_vs_xperia"
            adb_raven = {
                "serial": "RAV1",
                "props": {"ro.product.device": "raven", "ro.product.model": "Pixel 6 Pro"},
                "cmdline": "",
                "bootconfig": "",
            }
            triage_mod.write_profile_bundle(mismatch_dir, adb_raven, None, None)
            with self.assertRaises(SystemExit) as ctx_prev:
                triage_mod.write_profile_bundle(mismatch_dir, None, qcom_fb, None)
            self.assertIn("raven", str(ctx_prev.exception))
            self.assertIn("pdx223", str(ctx_prev.exception))

            # 4. Simultaneous ADB=raven + fastboot=XQ-CT72 MUST fail closed!
            with self.assertRaises(SystemExit) as ctx_sim:
                triage_mod.write_profile_bundle(pathlib.Path(td) / "sim_conflict", adb_raven, qcom_fb, None)
            self.assertIn("raven", str(ctx_sim.exception))
            self.assertIn("pdx223", str(ctx_sim.exception))

        # 5. Unknown Qualcomm SKU not in devices/*/device.env preserves raw codename + FASTBOOT_PRODUCTS
        unk_fb = dict(qcom_fb)
        unk_fb["product"] = "XQ-ZZ99"
        unk_draft = triage_mod.generate_device_env_draft(fastboot_info=unk_fb)
        self.assertIn('DEVICE_CODENAME="xq-zz99"', unk_draft)
        self.assertIn('FASTBOOT_PRODUCTS="xq-zz99 XQ-ZZ99"', unk_draft)


class FlashMultiLayoutTests(unittest.TestCase):
    def _write_v4_5part_bundle(self, bdir: pathlib.Path, device: str = "rango") -> None:
        bdir.mkdir(parents=True, exist_ok=True)
        files = {
            "boot.img": build_synthetic_boot_v4(ramdisk_payload=b""),
            "init_boot.img": build_synthetic_boot_v4(kernel_payload=b"", ramdisk_payload=b"\x02\x21\x4c\x18INITRD"),
            "vendor_boot.img": build_synthetic_vendor_boot_v4(page_size=2048, product_name=device),
            "vendor_kernel_boot.img": build_synthetic_vendor_boot_v4(page_size=2048, product_name=device),
            "dtbo.img": build_synthetic_dtbo(),
        }
        imgs = []
        for part, fname in (
            ("boot", "boot.img"),
            ("init_boot", "init_boot.img"),
            ("vendor_boot", "vendor_boot.img"),
            ("vendor_kernel_boot", "vendor_kernel_boot.img"),
            ("dtbo", "dtbo.img"),
        ):
            data = files[fname]
            (bdir / fname).write_bytes(data)
            imgs.append({"partition": part, "file": fname, "size": len(data)})
        (bdir / "boot-manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "device": device,
                    "boot_header_version": 4,
                    "shell_mode": 0,
                    "images": imgs,
                }
            ),
            encoding="utf-8",
        )

    def _run_flash_dry(self, args: list[str]) -> list[list[str]]:
        recorded: list[list[str]] = []
        with mock.patch.object(flash_mod, "run_cmd", side_effect=lambda cmd, dry_run=False: recorded.append(list(cmd))):
            rc = flash_mod.main([*args, "--dry-run"])
        self.assertEqual(rc, 0)
        return recorded

    def test_flash_manifest_validation_v2_ram_boot_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Valid 5-part bundle
            b5 = pathlib.Path(td) / "v4_5part"
            self._write_v4_5part_bundle(b5)
            cmds = self._run_flash_dry(["--boot-dir", str(b5), "--slot", "b"])
            self.assertEqual(
                [" ".join(c[1:]) for c in cmds],
                [
                    f"flash boot_b {b5 / 'boot.img'}",
                    f"flash init_boot_b {b5 / 'init_boot.img'}",
                    f"flash vendor_boot_b {b5 / 'vendor_boot.img'}",
                    f"flash vendor_kernel_boot_b {b5 / 'vendor_kernel_boot.img'}",
                    f"flash dtbo_b {b5 / 'dtbo.img'}",
                    "--set-active=b",
                ],
            )
            # Incomplete rango boot set omitting vendor_kernel_boot MUST fail closed before planning writes
            b5_missing_vkb = pathlib.Path(td) / "v4_rango_missing_vkb"
            self._write_v4_5part_bundle(b5_missing_vkb, device="rango")
            mf_inc = json.loads((b5_missing_vkb / "boot-manifest.json").read_text(encoding="utf-8"))
            mf_inc["images"] = [e for e in mf_inc["images"] if e["partition"] != "vendor_kernel_boot"]
            (b5_missing_vkb / "boot-manifest.json").write_text(json.dumps(mf_inc), encoding="utf-8")
            (b5_missing_vkb / "vendor_kernel_boot.img").unlink()
            with self.assertRaises(SystemExit) as cm_rango_inc:
                self._run_flash_dry(["--boot-dir", str(b5_missing_vkb), "--slot", "b"])
            self.assertIn("incomplete boot set for device 'rango'", str(cm_rango_inc.exception))
            self.assertIn("vendor_kernel_boot", str(cm_rango_inc.exception))
            # Explicit --keep-stock-partition vendor_kernel_boot allows deliberate override
            cmds_keep_vkb = self._run_flash_dry(
                ["--boot-dir", str(b5_missing_vkb), "--slot", "b", "--keep-stock-partition", "vendor_kernel_boot"]
            )
            self.assertEqual(len(cmds_keep_vkb), 5)

            # S1: rango 5-part set with no DTB in vendor_kernel_boot (dtb_size=0 in both vendor images) MUST fail closed!
            b5_nodtb = pathlib.Path(td) / "v4_rango_nodtb"
            self._write_v4_5part_bundle(b5_nodtb, device="rango")
            empty_vkb = build_synthetic_vendor_boot_v4(page_size=2048, product_name="rango", dtb_payload=b"")
            empty_vb = build_synthetic_vendor_boot_v4(page_size=2048, product_name="rango", dtb_payload=b"")
            (b5_nodtb / "vendor_boot.img").write_bytes(empty_vb)
            (b5_nodtb / "vendor_kernel_boot.img").write_bytes(empty_vkb)
            mf_nodtb = json.loads((b5_nodtb / "boot-manifest.json").read_text(encoding="utf-8"))
            for item in mf_nodtb["images"]:
                if item["partition"] == "vendor_boot":
                    item["size"] = len(empty_vb)
                elif item["partition"] == "vendor_kernel_boot":
                    item["size"] = len(empty_vkb)
            (b5_nodtb / "boot-manifest.json").write_text(json.dumps(mf_nodtb), encoding="utf-8")
            with self.assertRaises(SystemExit) as cm_nodtb:
                self._run_flash_dry(["--boot-dir", str(b5_nodtb), "--slot", "b"])
            self.assertIn("missing a valid base FDT DTB", str(cm_nodtb.exception))
            # Refuses --ram-boot on split vendor_kernel_boot set
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b5), "--ram-boot"])

            # 2. Spoofed manifest declaring v2 + wrong schema/size for kernel-only v4 boot.img must FAIL (P1-2)!
            spoof = pathlib.Path(td) / "spoof"
            spoof.mkdir()
            raw_v4 = build_synthetic_boot_v4(ramdisk_payload=b"")
            (spoof / "boot.img").write_bytes(raw_v4)
            for bad_manifest in (
                {"schema_version": 99, "boot_header_version": 4, "images": [{"partition": "boot", "file": "boot.img", "size": len(raw_v4)}]},
                {"schema_version": 1, "boot_header_version": 2, "images": [{"partition": "boot", "file": "boot.img", "size": len(raw_v4)}]},
                {"schema_version": 1, "boot_header_version": 4, "images": [{"partition": "boot", "file": "boot.img", "size": 123}]},
                {"schema_version": 1, "boot_header_version": 4, "images": [{"partition": "boot", "file": "boot.img", "size": len(raw_v4)}]},
                {"schema_version": 1, "boot_header_version": 2, "images": [{"partition": "boot", "file": "../escape.img", "size": len(raw_v4)}]},
                {"schema_version": 1, "boot_header_version": 2, "images": [{"partition": "bootloader", "file": "boot.img", "size": len(raw_v4)}]},
            ):
                (spoof / "boot-manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
                with self.assertRaises(SystemExit, msg=f"accepted bad manifest: {bad_manifest}"):
                    flash_mod.resolve_boot_plan(spoof)

            # 3. Unrecognized or truncated boot/vbmeta images must FAIL closed (R2 P1-1)!
            bad_legacy = pathlib.Path(td) / "bad_legacy"
            bad_legacy.mkdir()
            (bad_legacy / "boot.img").write_bytes(b"NOT_A_BOOT_IMAGE_AT_ALL" * 4)
            (bad_legacy / "vendor_boot.img").write_bytes(build_synthetic_vendor_boot_v4())
            (bad_legacy / "dtbo.img").write_bytes(build_synthetic_dtbo())
            with self.assertRaises(SystemExit):
                flash_mod.resolve_boot_plan(bad_legacy)

            # Truncated 1660-byte v2 header claiming kernel/ramdisk/dtb payloads MUST fail closed!
            trunc_v2 = pathlib.Path(td) / "trunc_v2"
            trunc_v2.mkdir()
            (trunc_v2 / "boot.img").write_bytes(build_synthetic_boot_v2()[:1660])
            with self.assertRaises(SystemExit):
                flash_mod.resolve_boot_plan(trunc_v2)

            # Truncated 4-byte AVB0 vbmeta MUST fail closed!
            bad_vbmeta = pathlib.Path(td) / "bad_vbmeta.img"
            bad_vbmeta.write_bytes(b"AVB0")
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b5), "--slot", "b", "--vbmeta", str(bad_vbmeta)])

            # R9 P2-4: Header v3 init_boot.img MUST be rejected even alongside v4 boot + vendor_boot!
            bad_v3_ib = pathlib.Path(td) / "bad_v3_init_boot"
            bad_v3_ib.mkdir()
            (bad_v3_ib / "boot.img").write_bytes(build_synthetic_boot_v4(ramdisk_payload=b""))
            (bad_v3_ib / "init_boot.img").write_bytes(
                build_synthetic_boot_v4(header_version=3, kernel_payload=b"", ramdisk_payload=b"\x02\x21\x4c\x18RD")
            )
            (bad_v3_ib / "vendor_boot.img").write_bytes(build_synthetic_vendor_boot_v4())
            with self.assertRaises(SystemExit) as cm_v3_ib:
                flash_mod.resolve_boot_plan(bad_v3_ib)
            self.assertIn("header_version=4", str(cm_v3_ib.exception))

            # R13 P3-2 / R14 P3: Header v3 vendor_kernel_boot.img MUST also be rejected!
            bad_v3_vkb = pathlib.Path(td) / "bad_v3_vkboot"
            bad_v3_vkb.mkdir()
            (bad_v3_vkb / "boot.img").write_bytes(
                build_synthetic_boot_v4(header_version=3, ramdisk_payload=b"\x02\x21\x4c\x18RD")
            )
            (bad_v3_vkb / "vendor_kernel_boot.img").write_bytes(build_synthetic_vendor_boot_v4(header_version=3))
            with self.assertRaises(SystemExit) as cm_v3_vkb:
                flash_mod.resolve_boot_plan(bad_v3_vkb)
            self.assertIn("vendor_kernel_boot requires boot header_version=4", str(cm_v3_vkb.exception))

            # 3b. --force-ram-boot when headless.shell=1 is only in vendor_kernel_boot.img (not boot.img) MUST fail (R2 P1-3)!
            b5_shell_vkb = pathlib.Path(td) / "v4_5part_vkb_shell"
            self._write_v4_5part_bundle(b5_shell_vkb)
            (b5_shell_vkb / "vendor_kernel_boot.img").write_bytes(
                build_synthetic_vendor_boot_v4(cmdline="androidboot.hardware=rango headless.shell=1")
            )
            mf = json.loads((b5_shell_vkb / "boot-manifest.json").read_text(encoding="utf-8"))
            mf["shell_mode"] = 1
            for entry in mf["images"]:
                entry["size"] = (b5_shell_vkb / entry["file"]).stat().st_size
            (b5_shell_vkb / "boot-manifest.json").write_text(json.dumps(mf), encoding="utf-8")
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b5_shell_vkb), "--ram-boot", "--force-ram-boot"])

            # 3c. Kernel-only v4 boot.img carrying headless.shell=1 with NO ramdisk MUST still fail --ram-boot (R3 P1-2)!
            b5_kern_shell = pathlib.Path(td) / "v4_5part_kern_shell"
            self._write_v4_5part_bundle(b5_kern_shell)
            (b5_kern_shell / "boot.img").write_bytes(build_synthetic_boot_v4(ramdisk_payload=b"", cmdline="headless.shell=1"))
            mf_ks = json.loads((b5_kern_shell / "boot-manifest.json").read_text(encoding="utf-8"))
            for entry in mf_ks["images"]:
                entry["size"] = (b5_kern_shell / entry["file"]).stat().st_size
            (b5_kern_shell / "boot-manifest.json").write_text(json.dumps(mf_ks), encoding="utf-8")
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b5_kern_shell), "--ram-boot", "--force-ram-boot"])

            # 4. Header v2: --ram-boot refuses non-shell image AND refuses arbitrary non-headless ramdisk (R4 P2-1),
            #    and accepts a genuine gzip CPIO ramdisk containing our recovery /init + headless.shell=1!
            b2_normal = pathlib.Path(td) / "v2_normal"
            b2_normal.mkdir()
            (b2_normal / "boot.img").write_bytes(build_synthetic_boot_v2(cmdline="console=ttyMSM0,115200n8"))
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b2_normal), "--ram-boot"])

            b2_fake_rd = pathlib.Path(td) / "v2_fake_rd"
            b2_fake_rd.mkdir()
            (b2_fake_rd / "boot.img").write_bytes(
                build_synthetic_boot_v2(cmdline="console=ttyMSM0,115200n8 headless.shell=1")
            )
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b2_fake_rd), "--ram-boot"])

            b2_shell = pathlib.Path(td) / "v2_shell"
            b2_shell.mkdir()
            (b2_shell / "boot.img").write_bytes(
                build_synthetic_boot_v2(
                    cmdline="console=ttyMSM0,115200n8 headless.shell=1",
                    ramdisk_payload=build_synthetic_headless_ramdisk_gz(),
                )
            )
            (b2_shell / "dtbo.img").write_bytes(build_synthetic_dtbo())
            cmds_ram = self._run_flash_dry(["--boot-dir", str(b2_shell), "--ram-boot"])
            self.assertEqual([" ".join(c[1:]) for c in cmds_ram], [f"boot {b2_shell / 'boot.img'}"])

            # R5b P2-3 + R6 P1-1 / P2-4 / P3-6: RAM-boot validation MUST reject forged marker-only /init,
            # concatenated archives replacing /init, ambiguous CPIO paths (init/., init/, /init),
            # quoted/unquoted Linux rdinit= overrides, modern LZ4 frames (0x184d2204), and oversized
            # decompression bombs; while accepting benign trailing archives and legacy LZ4 + NUL + gzip.
            real_init = (REPO_ROOT / "initramfs" / "init").read_bytes().replace(b"\r\n", b"\n")
            good_gz = build_synthetic_headless_ramdisk_gz()
            good_raw = build_synthetic_cpio_newc([("init", 0o100755, real_init, 1)])
            replacement_gz = build_synthetic_headless_ramdisk_gz(b"#!/bin/sh\necho unexpected\n")
            symlink_override_gz = gzip.compress(build_synthetic_cpio_newc([("init", 0o120777, b"/bin/sh", 1)]), mtime=0)
            init_dot_trick_gz = gzip.compress(
                build_synthetic_cpio_newc(
                    [
                        ("init", 0o100755, b"#!/bin/sh\necho unexpected\n", 1),
                        ("init/.", 0o100755, real_init, 1),
                    ]
                ),
                mtime=0,
            )
            init_dir_then_file_gz = gzip.compress(
                build_synthetic_cpio_newc(
                    [
                        ("init", 0o040755, b"", 1),
                        ("init", 0o100755, real_init, 1),
                    ]
                ),
                mtime=0,
            )
            leading_slash_init_gz = gzip.compress(build_synthetic_cpio_newc([("/init", 0o100755, real_init, 1)]), mtime=0)
            # R7 P1-2: Symlink parent traversal (single & concatenated archives) redirecting onto /init
            symlink_parent_single_gz = gzip.compress(
                build_synthetic_cpio_newc(
                    [
                        ("init", 0o100755, real_init, 1),
                        ("a", 0o120777, b".", 1),
                        ("a/init", 0o100755, b"#!/bin/sh\necho unexpected\n", 1),
                    ]
                ),
                mtime=0,
            )
            symlink_parent_part1_gz = gzip.compress(
                build_synthetic_cpio_newc(
                    [
                        ("init", 0o100755, real_init, 1),
                        ("dir", 0o040755, b"", 1),
                        ("dir/link", 0o120777, b"/", 1),
                    ]
                ),
                mtime=0,
            )
            symlink_parent_part2_gz = gzip.compress(
                build_synthetic_cpio_newc([("dir/link/init", 0o100755, b"#!/bin/sh\necho unexpected\n", 1)]),
                mtime=0,
            )
            # Minimal valid modern LZ4 frame (0x184d2204) with uncompressed block — NOT supported by Linux lib/decompress.c
            modern_lz4_frame = (
                b"\x04\x22\x4d\x18"
                + b"\x60\x40\x82"
                + struct.pack("<I", 0x80000000 | len(good_raw))
                + good_raw
                + b"\x00\x00\x00\x00"
            )
            benign_extra_gz = gzip.compress(
                build_synthetic_cpio_newc(
                    [
                        ("bin", 0o040755, b"", 1),
                        ("bin/sh", 0o120777, b"/bin/busybox", 1),
                        ("lib/modules/extra.ko", 0o100644, b"MOD", 1),
                    ]
                ),
                mtime=0,
            )
            for idx, (bad_cmdline, bad_rd) in enumerate(
                [
                    ("headless.shell=1", build_synthetic_headless_ramdisk_gz(b"#!/bin/sh\n# headless.shell=1\nstart_usb_acm_shell\n")),
                    ("headless.shell=1", good_gz + replacement_gz),
                    ("headless.shell=1", good_gz + (b"\x00" * 16) + replacement_gz),
                    ("headless.shell=1", good_raw + (b"\x00" * 8) + replacement_gz),
                    ("headless.shell=1", good_gz + symlink_override_gz),
                    ("headless.shell=1", init_dot_trick_gz),
                    ("headless.shell=1", init_dir_then_file_gz),
                    ("headless.shell=1", leading_slash_init_gz),
                    ("headless.shell=1", symlink_parent_single_gz),
                    ("headless.shell=1", symlink_parent_part1_gz + symlink_parent_part2_gz),
                    ("headless.shell=1", modern_lz4_frame),
                    ("headless.shell=1 rdinit=/bin/sh", good_gz),
                    ('headless.shell=1 rdinit="/bin/sh"', good_gz),
                    ('headless.shell=1 "rdinit=/bin/sh"', good_gz),
                    ('headless.shell=1 rdinit="/bin/sh -i"', good_gz),
                    ('headless.shell=1 rdinit=', good_gz),
                    ('"headless.shell=1"', good_gz),
                    ('foo="bar headless.shell=1 baz"', good_gz),
                    ('headless.shell=1 foo="unclosed', good_gz),
                    ("headless.shell=1\rconsole=tty0", good_gz),
                    ("console=tty0 headless.shell=1\r", good_gz),
                    ("console=tty0\rheadless.shell=1", good_gz),
                ]
            ):
                b2_bad = pathlib.Path(td) / f"v2_bad_ramboot_{idx}"
                b2_bad.mkdir()
                (b2_bad / "boot.img").write_bytes(
                    build_synthetic_boot_v2(cmdline=bad_cmdline, extra_cmdline="", ramdisk_payload=bad_rd)
                )
                with self.assertRaises(SystemExit, msg=f"accepted unsafe ramdisk case {idx} ({bad_cmdline!r})"):
                    self._run_flash_dry(["--boot-dir", str(b2_bad), "--ram-boot"])

            # R7 P1-1: Header v4 trailing CR on cmdline must also be rejected (untrimmed header value).
            b4_cr = pathlib.Path(td) / "v4_cr_ramboot"
            b4_cr.mkdir()
            (b4_cr / "boot.img").write_bytes(build_synthetic_boot_v4(cmdline="headless.shell=1\r", ramdisk_payload=good_gz))
            (b4_cr / "vendor_boot.img").write_bytes(build_synthetic_vendor_boot_v4(product_name="raven"))
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b4_cr), "--ram-boot", "--force-ram-boot"])

            # R6 P2-4 + R7 P3-5: Bounded decompression cap MUST reject oversized gzip & legacy LZ4 payloads
            # without expanding unboundedly, and tiny gzip payloads must NOT allocate the 64 MiB cap!
            def encode_lz4_legacy_literal(payload: bytes) -> bytes:
                # Encode raw bytes as a single valid LZ4 literal-only block in legacy frame (0x184c2102).
                lit_len = len(payload)
                if lit_len < 15:
                    blk = bytes([lit_len << 4]) + payload
                else:
                    rem = lit_len - 15
                    blk = bytes([0xF0]) + (b"\xff" * (rem // 255)) + bytes([rem % 255]) + payload
                return struct.pack("<II", 0x184C2102, len(blk)) + blk

            tiny_gz = gzip.compress(b"1234567", mtime=0)
            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                tiny_dec = flash_mod._decompress_gzip_member_bounded(tiny_gz, 0, flash_mod.MAX_INITRAMFS_DECOMPRESSED)
                _, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertIsNotNone(tiny_dec)
            self.assertEqual(tiny_dec[0], b"1234567")
            self.assertLess(peak_bytes, 1024 * 1024, f"tiny gzip peaked at {peak_bytes} bytes")

            with mock.patch.object(flash_mod, "MAX_INITRAMFS_DECOMPRESSED", 1024):
                big_gz = gzip.compress(b"\x00" * (256 * 1024), mtime=0)
                self.assertIsNone(flash_mod._decompress_gzip_member_bounded(big_gz, 0, 1024))
                # LZ4 match RLE block expanding 1 byte to 4096 bytes must stop immediately at cap=1024:
                rle_blk = bytes([0x1F, ord("A"), 1, 0]) + (b"\xff" * 16) + bytes([0])
                rle_legacy = struct.pack("<II", 0x184C2102, len(rle_blk)) + rle_blk
                self.assertIsNone(flash_mod._decompress_lz4_legacy_stream(rle_legacy, 0, 1024))

            # R7 P2-4 + R8 P2-1 / P2-2: LZ4 block-end constraints (final literals >= 5 after match,
            # no ending directly after a match, low nibble == 0) AND raw CPIO 4-byte alignment!
            match_end_blk = bytes([0x10, ord("A"), 1, 0])  # 1 literal 'A', then match (offset=1, len=4), no final literals
            self.assertIsNone(flash_mod._lz4_decompress_block(match_end_blk, 1024))
            match_4_lits_blk = bytes([0x10, ord("A"), 1, 0, 0x40]) + b"BCDE"  # only 4 final literals (< LASTLITERALS=5)
            self.assertIsNone(flash_mod._lz4_decompress_block(match_4_lits_blk, 1024))
            match_5_lits_blk = bytes([0x10, ord("A"), 1, 0, 0x50]) + b"BCDEF"  # valid: 5 final literals
            self.assertEqual(flash_mod._lz4_decompress_block(match_5_lits_blk, 1024), b"AAAAABCDEF")
            self.assertEqual(flash_mod._lz4_decompress_block(bytes([0x30]) + b"ABC", 1024), b"ABC")
            bad_last_nibble_blk = bytes([0x11, ord("A")])  # 1 literal, EOF, but low nibble != 0
            self.assertIsNone(flash_mod._lz4_decompress_block(bad_last_nibble_blk, 1024))

            # R8 P2-2 + R9 P2-1: Raw CPIO 4-byte alignment, decompressed member CPIO alignment,
            # and SVR4 CRC (`070702`) checksum verification!
            for misalign in (1, 2, 3):
                self.assertIsNone(flash_mod._extract_initramfs_init((b"\x00" * misalign) + good_raw))
            self.assertEqual(flash_mod._extract_initramfs_init((b"\x00" * 4) + good_raw), real_init)

            benign_raw = build_synthetic_cpio_newc([("lib/modules/extra.ko", 0o100644, b"MOD", 1)])
            self.assertIsNone(flash_mod._extract_initramfs_init(gzip.compress(b"\x00" + good_raw, mtime=0)))
            self.assertIsNone(flash_mod._extract_initramfs_init(gzip.compress((b"\x00" * 4) + good_raw, mtime=0)))
            self.assertIsNone(
                flash_mod._extract_initramfs_init(gzip.compress(good_raw + b"\x00" + benign_raw, mtime=0))
            )
            self.assertEqual(
                flash_mod._extract_initramfs_init(gzip.compress(good_raw + (b"\x00" * 4) + benign_raw, mtime=0)),
                real_init,
            )

            crc_entries = [
                ("etc/version", 0o100644, b"1.0\n", 1),
                ("bin/sh", 0o120777, b"/bin/busybox", 1),
                ("init", 0o100755, real_init, 1),
            ]
            crc_ok = build_synthetic_cpio_newc(crc_entries, magic="070702")
            crc_bad_helper = build_synthetic_cpio_newc(crc_entries, magic="070702", bad_crc_index=0)
            crc_bad_init = build_synthetic_cpio_newc(crc_entries, magic="070702", bad_crc_index=2)
            self.assertEqual(flash_mod._extract_initramfs_init(gzip.compress(crc_ok, mtime=0)), real_init)
            self.assertIsNone(flash_mod._extract_initramfs_init(gzip.compress(crc_bad_helper, mtime=0)))
            self.assertIsNone(flash_mod._extract_initramfs_init(gzip.compress(crc_bad_init, mtime=0)))

            # R6 P3-6 + R7 P2-4: Legacy LZ4 (0x184c2102) + 1..3 trailing NUL bytes OR + 4-byte NUL + benign gzip
            # MUST succeed, while trailing non-NUL byte OR replacement gzip MUST fail!
            legacy_good = encode_lz4_legacy_literal(good_raw)
            for pad_len in (1, 2, 3):
                self.assertEqual(flash_mod._extract_initramfs_init(legacy_good + (b"\x00" * pad_len)), real_init)
            self.assertIsNone(flash_mod._extract_initramfs_init(legacy_good + b"\x01"))
            b2_lz4_ok = pathlib.Path(td) / "v2_lz4_plus_benign_gz"
            b2_lz4_ok.mkdir()
            (b2_lz4_ok / "boot.img").write_bytes(
                build_synthetic_boot_v2(
                    cmdline="headless.shell=1",
                    ramdisk_payload=legacy_good + (b"\x00" * 8) + benign_extra_gz,
                )
            )
            cmds_lz4_ok = self._run_flash_dry(["--boot-dir", str(b2_lz4_ok), "--ram-boot"])
            self.assertEqual([" ".join(c[1:]) for c in cmds_lz4_ok], [f"boot {b2_lz4_ok / 'boot.img'}"])

            b2_lz4_bad = pathlib.Path(td) / "v2_lz4_plus_replace_gz"
            b2_lz4_bad.mkdir()
            (b2_lz4_bad / "boot.img").write_bytes(
                build_synthetic_boot_v2(
                    cmdline="headless.shell=1",
                    ramdisk_payload=legacy_good + (b"\x00" * 8) + replacement_gz,
                )
            )
            with self.assertRaises(SystemExit):
                self._run_flash_dry(["--boot-dir", str(b2_lz4_bad), "--ram-boot"])

            b2_concat_ok = pathlib.Path(td) / "v2_concat_benign"
            b2_concat_ok.mkdir()
            (b2_concat_ok / "boot.img").write_bytes(
                build_synthetic_boot_v2(cmdline="headless.shell=1", ramdisk_payload=good_gz + (b"\x00" * 8) + benign_extra_gz)
            )
            cmds_concat_ok = self._run_flash_dry(["--boot-dir", str(b2_concat_ok), "--ram-boot"])
            self.assertEqual([" ".join(c[1:]) for c in cmds_concat_ok], [f"boot {b2_concat_ok / 'boot.img'}"])

            cmds_v2_none = self._run_flash_dry(["--boot-dir", str(b2_shell), "--slot", "none"])
            self.assertEqual(
                [" ".join(c[1:]) for c in cmds_v2_none],
                [f"flash boot {b2_shell / 'boot.img'}", f"flash dtbo {b2_shell / 'dtbo.img'}"],
            )

    def test_live_fastboot_preflight_blocks_wrong_slot_product_locked_and_oversize(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            b5 = pathlib.Path(td) / "rango_bundle"
            self._write_v4_5part_bundle(b5, device="rango")
            vbmeta = pathlib.Path(td) / "vbmeta.img"
            vbmeta.write_bytes(build_synthetic_vbmeta())

            def make_getvar(
                *,
                product: str = "rango",
                unlocked: str = "yes",
                ab: bool = True,
                boot_size: str = "0x4000000",
                include_vkb: bool = True,
            ) -> str:
                lines = [
                    f"(bootloader) product: {product}",
                    f"(bootloader) unlocked: {unlocked}",
                ]
                if ab:
                    lines.extend(
                        [
                            "(bootloader) slot-count: 2",
                            "(bootloader) current-slot: a",
                            f"(bootloader) partition-size:boot_b: {boot_size}",
                            "(bootloader) partition-size:init_boot_b: 0x800000",
                            "(bootloader) partition-size:vendor_boot_b: 0x4000000",
                            "(bootloader) partition-size:dtbo_b: 0x1000000",
                            "(bootloader) partition-size:vbmeta_b: 0x10000",
                        ]
                    )
                    if include_vkb:
                        lines.append("(bootloader) partition-size:vendor_kernel_boot_b: 0x4000000")
                else:
                    lines.extend(
                        [
                            f"(bootloader) partition-size:boot: {boot_size}",
                            "(bootloader) partition-size:dtbo: 0x1000000",
                        ]
                    )
                return "\n".join(lines) + "\n"

            def run_live(
                args: list[str],
                getvar_out: str,
                devs: list[tuple[str, str]] | None = None,
                extra_getvars: dict[str, str] | None = None,
            ) -> list[list[str]]:
                written_cmds: list[list[str]] = []
                devs_list = devs if devs is not None else [("SER_RANGO", "fastboot")]
                extra = extra_getvars or {}

                def fake_subproc(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                    if "getvar" in cmd:
                        var = cmd[cmd.index("getvar") + 1]
                        if var == "all":
                            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=getvar_out)
                        if var in extra:
                            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=extra[var])
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="FAILED (remote: 'not found')")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                with (
                    mock.patch.object(flash_mod, "find_fastboot", return_value="fastboot"),
                    mock.patch.object(flash_mod, "list_fastboot_devices", return_value=devs_list),
                    mock.patch.object(flash_mod.subprocess, "run", side_effect=fake_subproc),
                    mock.patch.object(flash_mod, "run_cmd", side_effect=lambda cmd, dry_run=False: written_cmds.append(list(cmd))),
                ):
                    flash_mod.main(args)
                return written_cmds

            # 1. Valid live flash pins -s SER_RANGO on EVERY command!
            ok_cmds = run_live(["--boot-dir", str(b5), "--slot", "b", "--vbmeta", str(vbmeta)], make_getvar())
            self.assertEqual(len(ok_cmds), 7)
            for c in ok_cmds:
                self.assertEqual(c[:3], ["fastboot", "-s", "SER_RANGO"])

            # 1b. Manifest omitting an existing device boot partition (dtbo_b) MUST fail unless --keep-stock-partition dtbo (R4 P1-3)!
            b_nodtbo = pathlib.Path(td) / "raven_nodtbo"
            b_nodtbo.mkdir()
            raw_bk = build_synthetic_boot_v4(ramdisk_payload=b"\x02\x21\x4c\x18RD")
            raw_vb = build_synthetic_vendor_boot_v4(page_size=2048, product_name="raven")
            (b_nodtbo / "boot.img").write_bytes(raw_bk)
            (b_nodtbo / "vendor_boot.img").write_bytes(raw_vb)
            (b_nodtbo / "boot-manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "device": "raven",
                        "boot_header_version": 4,
                        "images": [
                            {"partition": "boot", "file": "boot.img", "size": len(raw_bk)},
                            {"partition": "vendor_boot", "file": "vendor_boot.img", "size": len(raw_vb)},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            raven_gv = (
                "(bootloader) product: raven\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) current-slot: a\n"
                "(bootloader) partition-size:boot_b: 0x4000000\n"
                "(bootloader) partition-size:vendor_boot_b: 0x4000000\n"
                "(bootloader) partition-size:dtbo_b: 0x1000000\n"
            )
            with self.assertRaises(SystemExit) as cm_omit:
                run_live(["--boot-dir", str(b_nodtbo), "--slot", "b"], raven_gv)
            self.assertIn("dtbo", str(cm_omit.exception))
            # Explicit --keep-stock-partition dtbo succeeds cleanly:
            ok_keep = run_live(
                ["--boot-dir", str(b_nodtbo), "--slot", "b", "--keep-stock-partition", "dtbo"],
                raven_gv,
            )
            self.assertEqual(len(ok_keep), 3)

            # 1b2. A boot + init_boot set is only accepted when vendor_boot is explicitly kept stock (xun).
            b_shim = pathlib.Path(td) / "xun_stock_vendor_boot"
            b_shim.mkdir()
            raw_ib = build_synthetic_boot_v4(kernel_payload=b"", ramdisk_payload=b"\x02\x21\x4c\x18RD")
            raw_nk = build_synthetic_boot_v4()
            (b_shim / "boot.img").write_bytes(raw_nk)
            (b_shim / "init_boot.img").write_bytes(raw_ib)
            (b_shim / "boot-manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "device": "xun",
                        "boot_header_version": 4,
                        "images": [
                            {"partition": "boot", "file": "boot.img", "size": len(raw_nk)},
                            {"partition": "init_boot", "file": "init_boot.img", "size": len(raw_ib)},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(SystemExit, "missing vendor_boot"):
                flash_mod.resolve_boot_plan(b_shim)
            plan_shim, _ = flash_mod.resolve_boot_plan(b_shim, keep_stock_partitions={"vendor_boot", "dtbo"})
            self.assertEqual([p for p, _ in plan_shim], ["boot", "init_boot"])

            # 1c. R5b P1-2: Companion partition omission MUST also be caught when `getvar all`
            #     omits `partition-size:dtbo_b` and only reports `has-slot:dtbo: yes` OR only
            #     answers direct `getvar partition-size:dtbo_b` / `getvar has-slot:dtbo` probes!
            raven_gv_hs_only = (
                "(bootloader) product: raven\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) current-slot: a\n"
                "(bootloader) has-slot:dtbo: yes\n"
                "(bootloader) partition-size:boot_b: 0x4000000\n"
                "(bootloader) partition-size:vendor_boot_b: 0x4000000\n"
            )
            with self.assertRaises(SystemExit) as cm_omit_hs:
                run_live(["--boot-dir", str(b_nodtbo), "--slot", "b"], raven_gv_hs_only)
            self.assertIn("dtbo", str(cm_omit_hs.exception))

            raven_gv_no_dtbo_hint = (
                "(bootloader) product: raven\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) current-slot: a\n"
                "(bootloader) partition-size:boot_b: 0x4000000\n"
                "(bootloader) partition-size:vendor_boot_b: 0x4000000\n"
            )
            with self.assertRaises(SystemExit) as cm_omit_probe_sz:
                run_live(
                    ["--boot-dir", str(b_nodtbo), "--slot", "b"],
                    raven_gv_no_dtbo_hint,
                    extra_getvars={"partition-size:dtbo_b": "(bootloader) partition-size:dtbo_b: 0x1000000\n"},
                )
            self.assertIn("dtbo", str(cm_omit_probe_sz.exception))

            with self.assertRaises(SystemExit) as cm_omit_probe_hs:
                run_live(
                    ["--boot-dir", str(b_nodtbo), "--slot", "b"],
                    raven_gv_no_dtbo_hint,
                    extra_getvars={"has-slot:dtbo": "(bootloader) has-slot:dtbo: yes\n"},
                )
            self.assertIn("dtbo", str(cm_omit_probe_hs.exception))

            ok_keep_probed = run_live(
                ["--boot-dir", str(b_nodtbo), "--slot", "b", "--keep-stock-partition", "dtbo"],
                raven_gv_no_dtbo_hint,
                extra_getvars={"partition-size:dtbo_b": "(bootloader) partition-size:dtbo_b: 0x1000000\n"},
            )
            self.assertEqual(len(ok_keep_probed), 3)

            # 1d. R6 P3-5: Manifestless v4 bundle with boot.img + vendor_boot.img (no dtbo.img)
            #     MUST defer DTBO omission to preflight (succeed on no-DTBO device, block on DTBO
            #     device unless --keep-stock-partition dtbo).
            b_legacy_nodtbo = pathlib.Path(td) / "legacy_v4_nodtbo"
            b_legacy_nodtbo.mkdir()
            (b_legacy_nodtbo / "boot.img").write_bytes(raw_bk)
            (b_legacy_nodtbo / "vendor_boot.img").write_bytes(raw_vb)
            ok_legacy_nodtbo = run_live(
                ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                raven_gv_no_dtbo_hint,
            )
            self.assertEqual(len(ok_legacy_nodtbo), 3)
            with self.assertRaises(SystemExit) as cm_leg_dtbo:
                run_live(["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"], raven_gv)
            self.assertIn("dtbo", str(cm_leg_dtbo.exception))
            ok_leg_keep = run_live(
                ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b", "--keep-stock-partition", "dtbo"],
                raven_gv,
            )
            self.assertEqual(len(ok_leg_keep), 3)

            # 1e. R7 P2-3: Targeted `getvar partition-type:dtbo_b` (and bare `partition-type:dtbo`)
            #     probes MUST also catch omitted companion partitions before flashing!
            with self.assertRaises(SystemExit) as cm_leg_ptype:
                run_live(
                    ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                    raven_gv_no_dtbo_hint,
                    extra_getvars={"partition-type:dtbo_b": "(bootloader) partition-type:dtbo_b: raw\n"},
                )
            self.assertIn("dtbo", str(cm_leg_ptype.exception))

            with self.assertRaises(SystemExit) as cm_leg_bptype:
                run_live(
                    ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                    raven_gv_no_dtbo_hint,
                    extra_getvars={"partition-type:dtbo": "(bootloader) partition-type:dtbo: raw\n"},
                )
            self.assertIn("dtbo", str(cm_leg_bptype.exception))

            ok_leg_ptype_keep = run_live(
                ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b", "--keep-stock-partition", "dtbo"],
                raven_gv_no_dtbo_hint,
                extra_getvars={"partition-type:dtbo_b": "(bootloader) partition-type:dtbo_b: raw\n"},
            )
            self.assertEqual(len(ok_leg_ptype_keep), 3)

            # 1f. R8 P2-3: When `getvar all` reports valid product/unlocked/slots but NO `partition-size:*`,
            #     preflight MUST still fall through to direct per-target `partition-size:*` probes!
            no_sizes_gv = (
                "(bootloader) product: raven\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) slot-count: 2\n"
                "(bootloader) current-slot: a\n"
            )
            ok_probed_sizes = run_live(
                ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                no_sizes_gv,
                extra_getvars={
                    "partition-size:boot_b": "(bootloader) partition-size:boot_b: 0x4000000\n",
                    "partition-size:vendor_boot_b": "(bootloader) partition-size:vendor_boot_b: 0x4000000\n",
                },
            )
            self.assertEqual(len(ok_probed_sizes), 3)
            with self.assertRaises(SystemExit) as cm_no_sizes_missing:
                run_live(
                    ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                    no_sizes_gv,
                    extra_getvars={"partition-size:boot_b": "(bootloader) partition-size:boot_b: 0x4000000\n"},
                )
            self.assertIn("does not exist", str(cm_no_sizes_missing.exception))

            # 1g. R9 P2-3: When `getvar all` omits BOTH sizes AND slot metadata, direct slot + size
            #     probes MUST allow `--slot b` on an A/B device and still reject a genuine non-A/B device!
            minimal_gv = "(bootloader) product: raven\n(bootloader) unlocked: yes\n"
            ok_probed_slot_and_sizes = run_live(
                ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                minimal_gv,
                extra_getvars={
                    "slot-count": "(bootloader) slot-count: 2\n",
                    "partition-size:boot_b": "(bootloader) partition-size:boot_b: 0x4000000\n",
                    "partition-size:vendor_boot_b": "(bootloader) partition-size:vendor_boot_b: 0x4000000\n",
                },
            )
            self.assertEqual(len(ok_probed_slot_and_sizes), 3)
            ok_probed_hasslot_only = run_live(
                ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                minimal_gv,
                extra_getvars={
                    "has-slot:boot": "(bootloader) has-slot:boot: yes\n",
                    "partition-size:boot_b": "(bootloader) partition-size:boot_b: 0x4000000\n",
                    "partition-size:vendor_boot_b": "(bootloader) partition-size:vendor_boot_b: 0x4000000\n",
                },
            )
            self.assertEqual(len(ok_probed_hasslot_only), 3)
            with self.assertRaises(SystemExit) as cm_non_ab_slot:
                run_live(
                    ["--boot-dir", str(b_legacy_nodtbo), "--device", "raven", "--slot", "b"],
                    minimal_gv,
                    extra_getvars={
                        "partition-size:boot_b": "(bootloader) partition-size:boot_b: 0x4000000\n",
                        "partition-size:vendor_boot_b": "(bootloader) partition-size:vendor_boot_b: 0x4000000\n",
                    },
                )
            self.assertIn("non-A/B", str(cm_non_ab_slot.exception))

            # 2. Legacy bundle without manifest device codename MUST require --device (R2 P1-2)!
            b2 = pathlib.Path(td) / "v2_ab"
            b2.mkdir()
            (b2 / "boot.img").write_bytes(build_synthetic_boot_v2(product_name="legacy-v2"))
            with self.assertRaises(SystemExit) as cm_nodev:
                run_live(["--boot-dir", str(b2), "--slot", "b"], make_getvar(product="legacy-v2", ab=True))
            self.assertIn("--device", str(cm_nodev.exception))

            # 2b. --slot none on an A/B phone MUST fail BEFORE any write (P1-1)!
            with self.assertRaises(SystemExit) as cm_ab:
                run_live(["--boot-dir", str(b2), "--device", "legacy-v2", "--slot", "none"], make_getvar(product="legacy-v2", ab=True))
            self.assertIn("A/B", str(cm_ab.exception))

            # 2c. has-slot:boot=yes with unsuffixed partition-size:boot MUST STILL block --slot none (R3 P1-3)!
            has_slot_gv = (
                "(bootloader) product: legacy-v2\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) has-slot:boot: yes\n"
                "(bootloader) partition-size:boot: 0x4000000\n"
            )
            with self.assertRaises(SystemExit) as cm_hs:
                run_live(["--boot-dir", str(b2), "--device", "legacy-v2", "--slot", "none"], has_slot_gv)
            self.assertIn("--slot none", str(cm_hs.exception))

            # 2d. When getvar all omits slot metadata entirely, targeted `getvar has-slot:boot` probe
            #     returning `yes` MUST block --slot none, while `no` allows it (R4 P1-2)!
            bare_gv = (
                "(bootloader) product: legacy-v2\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) partition-size:boot: 0x4000000\n"
            )
            with self.assertRaises(SystemExit) as cm_probe_yes:
                run_live(
                    ["--boot-dir", str(b2), "--device", "legacy-v2", "--slot", "none"],
                    bare_gv,
                    extra_getvars={"has-slot:boot": "(bootloader) has-slot:boot: yes\n"},
                )
            self.assertIn("has-slot:boot", str(cm_probe_yes.exception))
            ok_bare = run_live(
                ["--boot-dir", str(b2), "--device", "legacy-v2", "--slot", "none"],
                bare_gv,
                extra_getvars={"has-slot:boot": "(bootloader) has-slot:boot: no\n"},
            )
            self.assertEqual(len(ok_bare), 1)

            # 2e. R10 P2-2 + R11 P3-3: Empty `current-slot` with `slot-count: 0`, `has-slot:boot: no`,
            #     and zero-size `boot_a: 0` / `boot_b: 0` entries MUST allow `--slot none`!
            empty_cs_gv = (
                "(bootloader) product: legacy-v2\n"
                "(bootloader) unlocked: yes\n"
                "(bootloader) slot-count: 0\n"
                "(bootloader) current-slot: \n"
                "(bootloader) has-slot:boot: no\n"
                "(bootloader) partition-size:boot_a: 0\n"
                "(bootloader) partition-size:boot_b: 0\n"
                "(bootloader) partition-size:boot: 0x4000000\n"
            )
            ok_empty_cs = run_live(["--boot-dir", str(b2), "--device", "legacy-v2", "--slot", "none"], empty_cs_gv)
            self.assertEqual(len(ok_empty_cs), 1)

            # 2f. R11 P2-1: When `getvar all` omits slot metadata AND all targeted slot probes fail,
            #     `--slot none` MUST fail closed (positive unslotted evidence required); explicit
            #     targeted `slot-count: 0` allows it.
            with self.assertRaises(SystemExit) as cm_unconfirmed_none:
                run_live(["--boot-dir", str(b2), "--device", "legacy-v2", "--slot", "none"], bare_gv)
            self.assertIn("--slot none", str(cm_unconfirmed_none.exception))
            ok_sc0_none = run_live(
                ["--boot-dir", str(b2), "--device", "legacy-v2", "--slot", "none"],
                bare_gv,
                extra_getvars={"slot-count": "(bootloader) slot-count: 0\n"},
            )
            self.assertEqual(len(ok_sc0_none), 1)

            # 3. Wrong product (rango bundle vs raven device) MUST fail BEFORE any write!
            with self.assertRaises(SystemExit) as cm_prod:
                run_live(["--boot-dir", str(b5), "--slot", "b"], make_getvar(product="raven"))
            self.assertIn("does not match", str(cm_prod.exception))

            # 4. Locked bootloader MUST fail BEFORE any write!
            with self.assertRaises(SystemExit) as cm_lock:
                run_live(["--boot-dir", str(b5), "--slot", "b"], make_getvar(unlocked="no"))
            self.assertIn("not unlocked", str(cm_lock.exception))

            # 5. Missing target partition (vendor_kernel_boot_b) MUST fail BEFORE any write!
            with self.assertRaises(SystemExit) as cm_part:
                run_live(["--boot-dir", str(b5), "--slot", "b"], make_getvar(include_vkb=False))
            self.assertIn("does not exist", str(cm_part.exception))

            # 6. Oversized image MUST fail BEFORE any write!
            with self.assertRaises(SystemExit) as cm_sz:
                run_live(["--boot-dir", str(b5), "--slot", "b"], make_getvar(boot_size="0x100"))
            self.assertIn("exceeds partition", str(cm_sz.exception))

            # 7. Multiple connected devices without --serial MUST fail!
            with self.assertRaises(SystemExit) as cm_multi:
                run_live(
                    ["--boot-dir", str(b5), "--slot", "b"],
                    make_getvar(),
                    devs=[("SER1", "fastboot"), ("SER2", "fastboot")],
                )
            self.assertIn("multiple fastboot devices", str(cm_multi.exception))


@unittest.skipUnless(os.name == "posix", "POSIX-only initramfs/build.sh, gpt-ab, charge-limit, and rootfs tests")
class PosixMultiDeviceTests(unittest.TestCase):
    def _write_strict_mkbootimg_stub(self, path: pathlib.Path) -> None:
        """Write an AOSP-argument-enforcing mkbootimg stub emitting real ANDROID!/VNDRBOOT headers."""
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import argparse, json, pathlib, struct, sys\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--header_version', type=int, required=True)\n"
            "p.add_argument('--pagesize', type=lambda s: int(s, 0), default=4096)\n"
            "p.add_argument('--base', default='0x0')\n"
            "p.add_argument('--kernel_offset', default='0x0')\n"
            "p.add_argument('--ramdisk_offset', default='0x0')\n"
            "p.add_argument('--tags_offset', default='0x0')\n"
            "p.add_argument('--dtb_offset', default='0x0')\n"
            "p.add_argument('--kernel', type=pathlib.Path, default=None)\n"
            "p.add_argument('--ramdisk', type=pathlib.Path, default=None)\n"
            "p.add_argument('--dtb', type=pathlib.Path, default=None)\n"
            "p.add_argument('--cmdline', default='')\n"
            "p.add_argument('--vendor_cmdline', default='')\n"
            "p.add_argument('--vendor_bootconfig', type=pathlib.Path, default=None)\n"
            "p.add_argument('--vendor_ramdisk', type=pathlib.Path, default=None)\n"
            "p.add_argument('--ramdisk_type', action='append', default=[])\n"
            "p.add_argument('--ramdisk_name', action='append', default=[])\n"
            "p.add_argument('--vendor_ramdisk_fragment', action='append', default=[])\n"
            "p.add_argument('--os_version', default='')\n"
            "p.add_argument('--os_patch_level', default='')\n"
            "p.add_argument('--output', type=pathlib.Path, default=None)\n"
            "p.add_argument('--vendor_boot', type=pathlib.Path, default=None)\n"
            "a = p.parse_args()\n"
            "def pad(b, ps): return b if len(b) % ps == 0 else b + b'\\x00' * (ps - len(b) % ps)\n"
            "if a.vendor_boot is not None:\n"
            "    ps = a.pagesize\n"
            "    dtb = a.dtb.read_bytes() if a.dtb else b''\n"
            "    rd = b''.join(pathlib.Path(x).read_bytes() for x in a.vendor_ramdisk_fragment) if a.vendor_ramdisk_fragment else (a.vendor_ramdisk.read_bytes() if a.vendor_ramdisk else b'')\n"
            "    bc = a.vendor_bootconfig.read_bytes() if a.vendor_bootconfig else b''\n"
            "    hdr = bytearray(pad(b'\\x00' * 2128, ps))\n"
            "    struct.pack_into('<8s5I', hdr, 0, b'VNDRBOOT', a.header_version, ps, 0x10008000, 0x11000000, len(rd))\n"
            "    hdr[28:2076] = a.vendor_cmdline.encode('utf-8').ljust(2048, b'\\x00')[:2048]\n"
            "    struct.pack_into('<IIQ4I', hdr, 2096, 2128, len(dtb), 0x11f00000, 0, 0, 108, len(bc))\n"
            "    a.vendor_boot.write_bytes(bytes(hdr) + pad(rd, ps) + pad(dtb, ps) + pad(bc, ps))\n"
            "    out = a.vendor_boot\n"
            "else:\n"
            "    assert a.output is not None\n"
            "    if a.header_version == 2 and a.dtb is None:\n"
            "        raise SystemExit('AOSP mkbootimg: --dtb is required for header_version 2')\n"
            "    ps = 4096 if a.header_version >= 3 else a.pagesize\n"
            "    k = a.kernel.read_bytes() if a.kernel else b''\n"
            "    r = a.ramdisk.read_bytes() if a.ramdisk else b''\n"
            "    d = a.dtb.read_bytes() if a.dtb else b''\n"
            "    hdr = bytearray(ps)\n"
            "    if a.header_version < 3:\n"
            "        struct.pack_into('<8s10I', hdr, 0, b'ANDROID!', len(k), 0x8000, len(r), 0x1000000, 0, 0, 0x100, ps, a.header_version, 0)\n"
            "        hdr[64:576] = a.cmdline.encode('utf-8').ljust(512, b'\\x00')[:512]\n"
            "        if a.header_version == 2:\n"
            "            struct.pack_into('<IQIIQ', hdr, 1632, 0, 0, 1660, len(d), 0x1f00000)\n"
            "        a.output.write_bytes(bytes(hdr) + pad(k, ps) + pad(r, ps) + pad(d, ps))\n"
            "    else:\n"
            "        struct.pack_into('<8s4I4II', hdr, 0, b'ANDROID!', len(k), len(r), 0, 1584, 0, 0, 0, 0, a.header_version)\n"
            "        hdr[44:1580] = a.cmdline.encode('utf-8').ljust(1536, b'\\x00')[:1536]\n"
            "        a.output.write_bytes(bytes(hdr) + pad(k, ps) + pad(r, ps))\n"
            "    out = a.output\n"
            "with (out.parent / 'mkbootimg-calls.jsonl').open('a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        os.chmod(path, 0o755)

    def test_initramfs_build_v2_v4_and_invalid_geometry_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            fake_mk = td_path / "mkbootimg.py"
            self._write_strict_mkbootimg_stub(fake_mk)
            fake_bb = td_path / "busybox"
            fake_bb.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_bb, 0o755)

            shadow = td_path / "repo"
            shadow.mkdir()
            (shadow / "kernel").symlink_to(REPO_ROOT / "kernel")
            (shadow / "devices").mkdir()
            (shadow / "initramfs").mkdir()
            (shadow / "initramfs" / "build.sh").write_text(
                (REPO_ROOT / "initramfs" / "build.sh").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (shadow / "initramfs" / "init").symlink_to(REPO_ROOT / "initramfs" / "init")

            base_env = dict(os.environ)
            base_env.update(
                {
                    "MKBOOTIMG": str(fake_mk),
                    "UNPACK_BOOTIMG": "/nonexistent",
                    "BUSYBOX_ARM64": str(fake_bb),
                }
            )

            # --- Case A: Header v2 mainline zero-module profile + flash.py round-trip validation ---
            dev_v2 = shadow / "devices" / "testv2"
            dev_v2.mkdir()
            (dev_v2 / "device.env").write_text(
                'DEVICE_CODENAME="testv2"\n'
                'DEVICE_NAME="Test Header v2"\n'
                'DEVICE_SOC="sm8150"\n'
                'KERNEL_BACKEND="mainline"\n'
                'BOOT_HEADER_VERSION="2"\n'
                'HAS_INIT_BOOT="0"\n'
                'HAS_VENDOR_BOOT="0"\n'
                'HAS_VENDOR_KERNEL_BOOT="0"\n'
                'HAS_DTBO="0"\n'
                'RAMDISK_COMPRESSION="gzip"\n'
                'BOOT_PARTITION_SIZE="67108864"\n'
                'BOOT_PAGESIZE="4096"\n'
                'KERNEL_BASE="0x00000000"\n'
                'KERNEL_OFFSET="0x00008000"\n'
                'RAMDISK_OFFSET="0x01000000"\n'
                'TAGS_OFFSET="0x00000100"\n'
                'DTB_OFFSET="0x01f00000"\n'
                'DTB_FILES="sm8150-test.dtb"\n'
                'DTBO_FILE=""\n'
                'KERNEL_IMAGE="Image.gz"\n'
                'ROOTFS_PARTITION="userdata"\n'
                'KERNEL_CMDLINE="console=ttyMSM0,115200n8"\n',
                encoding="utf-8",
            )
            out_v2 = td_path / "out_v2"
            k_v2 = out_v2 / "kernel"
            k_v2.mkdir(parents=True)
            (k_v2 / "kernel.release").write_text("6.12.0-sm8150-test\n", encoding="utf-8")
            (k_v2 / "Image.gz").write_bytes(b"\x1f\x8bFAKEKERNEL")
            (k_v2 / "sm8150-test.dtb").write_bytes(DTC_MINIMAL_FDT)

            r_v2 = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testv2"],
                env=dict(base_env, OUT_DIR=str(out_v2), SHELL_MODE="1"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_v2.returncode, 0, r_v2.stdout + r_v2.stderr)
            # Produced boot-manifest.json + real ANDROID! v2 binary MUST pass flash_mod.resolve_boot_plan!
            plan_v2, meta_v2 = flash_mod.resolve_boot_plan(out_v2 / "boot")
            self.assertEqual([p for p, _ in plan_v2], ["boot"])
            self.assertEqual(meta_v2["header_version"], 2)
            self.assertEqual(meta_v2["shell_mode"], 1)

            # --- Case B: Header v4 5-part profile + flash.py round-trip validation ---
            dev_v4 = shadow / "devices" / "testv4"
            dev_v4.mkdir()
            (dev_v4 / "device.env").write_text(
                'DEVICE_CODENAME="testv4"\n'
                'DEVICE_NAME="Test Header v4 5-part"\n'
                'DEVICE_SOC="laguna"\n'
                'KERNEL_BACKEND="grapheneos-6.18"\n'
                'BOOT_HEADER_VERSION="4"\n'
                'HAS_INIT_BOOT="1"\n'
                'HAS_VENDOR_BOOT="0"\n'
                'HAS_VENDOR_KERNEL_BOOT="1"\n'
                'HAS_DTBO="1"\n'
                'RAMDISK_COMPRESSION="gzip"\n'
                'BOOT_PARTITION_SIZE="67108864"\n'
                'INIT_BOOT_PARTITION_SIZE="8388608"\n'
                'VENDOR_KERNEL_BOOT_PARTITION_SIZE="67108864"\n'
                'DTBO_PARTITION_SIZE="16777216"\n'
                'VENDOR_BOOT_PAGESIZE="4096"\n'
                'KERNEL_BASE="0x10000000"\n'
                'KERNEL_OFFSET="0x00008000"\n'
                'RAMDISK_OFFSET="0x01000000"\n'
                'TAGS_OFFSET="0x00000100"\n'
                'DTB_OFFSET="0x01f00000"\n'
                'DTB_FILES="laguna-test.dtb"\n'
                'DTBO_FILE="dtbo.img"\n'
                'KERNEL_IMAGE="Image.lz4"\n'
                'ROOTFS_PARTITION="userdata"\n'
                'KERNEL_CMDLINE="bootconfig"\n'
                'VENDOR_BOOTCONFIG="androidboot.boot_devices=12340000.ufs"\n',
                encoding="utf-8",
            )
            (dev_v4 / "modules.boot").write_text("# empty for test\n", encoding="utf-8")
            out_v4 = td_path / "out_v4"
            k_v4 = out_v4 / "kernel"
            k_v4.mkdir(parents=True)
            (k_v4 / "kernel.release").write_text("6.18.0-laguna-test\n", encoding="utf-8")
            (k_v4 / "Image.lz4").write_bytes(b"\x02\x21\x4c\x18FAKEKERNEL")
            (k_v4 / "laguna-test.dtb").write_bytes(DTC_MINIMAL_FDT)
            (k_v4 / "dtbo.img").write_bytes(build_synthetic_dtbo())

            r_v4 = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testv4"],
                env=dict(base_env, OUT_DIR=str(out_v4)),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_v4.returncode, 0, r_v4.stdout + r_v4.stderr)
            plan_v4, meta_v4 = flash_mod.resolve_boot_plan(out_v4 / "boot")
            self.assertEqual([p for p, _ in plan_v4], ["boot", "init_boot", "vendor_kernel_boot", "dtbo"])
            self.assertEqual(meta_v4["header_version"], 4)

            # --- Case B2: Header v4 full 5-part split (Pixel 10 / rango: vendor_boot=cmdline+bootconfig, vendor_kernel_boot=DTB+modules) ---
            dev_rango = shadow / "devices" / "testrango"
            dev_rango.mkdir(parents=True)
            (dev_rango / "device.env").write_text(
                'DEVICE_CODENAME="testrango"\n'
                'DEVICE_NAME="Test Pixel 10 Pro Fold"\n'
                'DEVICE_SOC="lga"\n'
                'KERNEL_BACKEND="grapheneos-6.18"\n'
                'BOOT_HEADER_VERSION="4"\n'
                'HAS_INIT_BOOT="1"\n'
                'HAS_VENDOR_BOOT="1"\n'
                'HAS_VENDOR_KERNEL_BOOT="1"\n'
                'HAS_DTBO="1"\n'
                'RAMDISK_COMPRESSION="gzip"\n'
                'BOOT_PARTITION_SIZE="67108864"\n'
                'INIT_BOOT_PARTITION_SIZE="8388608"\n'
                'VENDOR_BOOT_PARTITION_SIZE="67108864"\n'
                'VENDOR_KERNEL_BOOT_PARTITION_SIZE="67108864"\n'
                'DTBO_PARTITION_SIZE="16777216"\n'
                'VENDOR_BOOT_PAGESIZE="2048"\n'
                'KERNEL_BASE="0x10000000"\n'
                'KERNEL_OFFSET="0x00008000"\n'
                'RAMDISK_OFFSET="0x01000000"\n'
                'TAGS_OFFSET="0x00000100"\n'
                'DTB_OFFSET="0x01f00000"\n'
                'DTB_FILES="lga-b0.dtb"\n'
                'DTBO_FILE="dtbo.img"\n'
                'KERNEL_IMAGE="Image.lz4"\n'
                'ROOTFS_PARTITION="userdata"\n'
                'KERNEL_CMDLINE="selinux=0 bootconfig"\n'
                'VENDOR_BOOTCONFIG="androidboot.boot_devices=3c400000.ufs"\n',
                encoding="utf-8",
            )
            (dev_rango / "modules.boot").write_text("# empty for test\n", encoding="utf-8")
            out_rango = td_path / "out_rango"
            k_rango = out_rango / "kernel"
            k_rango.mkdir(parents=True)
            (k_rango / "kernel.release").write_text("6.18.66-rango-test\n", encoding="utf-8")
            (k_rango / "Image.lz4").write_bytes(b"\x02\x21\x4c\x18FAKEKERNEL")
            (k_rango / "lga-b0.dtb").write_bytes(DTC_MINIMAL_FDT)
            (k_rango / "dtbo.img").write_bytes(build_synthetic_dtbo())

            r_rango = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testrango"],
                env=dict(base_env, OUT_DIR=str(out_rango)),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_rango.returncode, 0, r_rango.stdout + r_rango.stderr)
            plan_rango, meta_rango = flash_mod.resolve_boot_plan(out_rango / "boot")
            self.assertEqual(
                [p for p, _ in plan_rango],
                ["boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"],
            )
            vb_info = meta_rango["parsed"]["vendor_boot"]
            vkb_info = meta_rango["parsed"]["vendor_kernel_boot"]
            self.assertEqual(vb_info["dtb_size"], 0)
            self.assertIn("headless.root_part=userdata", vb_info["cmdline"])
            self.assertIn("3c400000.ufs", vb_info["bootconfig"])
            self.assertGreater(vkb_info["dtb_size"], 0)
            self.assertEqual(vkb_info["cmdline"], "")
            self.assertEqual(vkb_info["bootconfig"], "")

            # --- Case C: Invalid profile geometries must fail upfront with exact errors (P2-4 / R14 P3) ---
            out_bad_base = td_path / "out_bad_base"
            k_bad = out_bad_base / "kernel"
            k_bad.mkdir(parents=True)
            (k_bad / "kernel.release").write_text("6.12.0-test\n", encoding="utf-8")
            (k_bad / "Image.gz").write_bytes(b"\x1f\x8bFAKEKERNEL")
            (k_bad / "Image.lz4").write_bytes(b"\x02\x21\x4c\x18FAKEKERNEL")
            (k_bad / "x.dtb").write_bytes(DTC_MINIMAL_FDT)
            for bad_name, expected_err, bad_env_txt in (
                (
                    "bad_v2_nodtb",
                    "Header v2 requires non-empty DTB_FILES",
                    'DEVICE_CODENAME="bad_v2_nodtb"\nBOOT_HEADER_VERSION="2"\nBOOT_PARTITION_SIZE="67108864"\nHAS_DTBO="0"\nDTB_FILES=""\nKERNEL_IMAGE="Image.gz"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                ),
                (
                    "bad_v4_novendor",
                    "requires HAS_VENDOR_BOOT=1 and/or HAS_VENDOR_KERNEL_BOOT=1",
                    'DEVICE_CODENAME="bad_v4_novendor"\nBOOT_HEADER_VERSION="4"\nHAS_VENDOR_BOOT="0"\nHAS_VENDOR_KERNEL_BOOT="0"\nBOOT_PARTITION_SIZE="67108864"\nHAS_DTBO="0"\nDTB_FILES="x.dtb"\nKERNEL_IMAGE="Image.lz4"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                ),
                (
                    "bad_dtbo_empty",
                    "HAS_DTBO=1 requires non-empty DTBO_FILE",
                    'DEVICE_CODENAME="bad_dtbo_empty"\nBOOT_HEADER_VERSION="2"\nBOOT_PARTITION_SIZE="67108864"\nHAS_DTBO="1"\nDTBO_FILE=""\nDTBO_PARTITION_SIZE="8388608"\nDTB_FILES="x.dtb"\nKERNEL_IMAGE="Image.gz"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                ),
                (
                    "bad_v3_init_boot",
                    "HAS_INIT_BOOT=1 requires BOOT_HEADER_VERSION=4",
                    'DEVICE_CODENAME="bad_v3_init_boot"\nBOOT_HEADER_VERSION="3"\nHAS_INIT_BOOT="1"\nHAS_VENDOR_BOOT="1"\nHAS_DTBO="0"\nBOOT_PARTITION_SIZE="67108864"\nINIT_BOOT_PARTITION_SIZE="8388608"\nVENDOR_BOOT_PARTITION_SIZE="67108864"\nDTB_FILES="x.dtb"\nKERNEL_IMAGE="Image.lz4"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                ),
                (
                    "bad_v3_vkboot",
                    "HAS_VENDOR_KERNEL_BOOT=1 requires BOOT_HEADER_VERSION=4",
                    'DEVICE_CODENAME="bad_v3_vkboot"\nBOOT_HEADER_VERSION="3"\nHAS_VENDOR_BOOT="1"\nHAS_VENDOR_KERNEL_BOOT="1"\nHAS_DTBO="0"\nBOOT_PARTITION_SIZE="67108864"\nVENDOR_BOOT_PARTITION_SIZE="67108864"\nVENDOR_KERNEL_BOOT_PARTITION_SIZE="67108864"\nDTB_FILES="x.dtb"\nKERNEL_IMAGE="Image.lz4"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                ),
                (
                    "bad_v0",
                    "unsupported BOOT_HEADER_VERSION='0'",
                    'DEVICE_CODENAME="bad_v0"\nBOOT_HEADER_VERSION="0"\nHAS_DTBO="0"\nBOOT_PARTITION_SIZE="67108864"\nDTB_FILES="x.dtb"\nKERNEL_IMAGE="Image.gz"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                ),
                (
                    "bad_non_numeric_hdr",
                    "unsupported BOOT_HEADER_VERSION='v4'",
                    'DEVICE_CODENAME="bad_non_numeric_hdr"\nBOOT_HEADER_VERSION="v4"\nHAS_DTBO="0"\nBOOT_PARTITION_SIZE="67108864"\nDTB_FILES="x.dtb"\nKERNEL_IMAGE="Image.lz4"\nROOTFS_PARTITION="userdata"\nKERNEL_CMDLINE=""\n',
                ),
            ):
                bdev = shadow / "devices" / bad_name
                bdev.mkdir()
                (bdev / "device.env").write_text(bad_env_txt, encoding="utf-8")
                r_bad = subprocess.run(
                    ["bash", str(shadow / "initramfs" / "build.sh"), bad_name],
                    env=dict(base_env, OUT_DIR=str(out_bad_base)),
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r_bad.returncode, 0, f"expected failure for {bad_name}")
                self.assertIn(expected_err, r_bad.stderr, f"wrong error for {bad_name}: {r_bad.stderr}")

            # --- Case D: R12 P2-1 + R13 P2 + R14 P2/P3: Failing depmod (real kmod rc=0 ERROR,
            #     rc!=0, AND >64 KiB output avoiding SIGPIPE on BOTH ALL_MOD_DIR and VEN_MOD_DIR)! ---
            out_depmod_fail = td_path / "out_depmod_fail"
            k_df = out_depmod_fail / "kernel"
            k_df.mkdir(parents=True)
            (k_df / "kernel.release").write_text("6.18.0-laguna-test\n", encoding="utf-8")
            (k_df / "Image.lz4").write_bytes(b"\x02\x21\x4c\x18FAKEKERNEL")
            (k_df / "laguna-test.dtb").write_bytes(DTC_MINIMAL_FDT)
            (k_df / "dtbo.img").write_bytes(build_synthetic_dtbo())
            (k_df / "dummy.ko").write_bytes(b"\x7fELFMOD")
            (dev_v4 / "modules.boot").write_text("dummy.ko\n", encoding="utf-8")

            # D1: Real host depmod on unreadable ELF module prints `depmod: ERROR:` and exits 0 -> MUST fail!
            r_df_real = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testv4"],
                env=dict(base_env, OUT_DIR=str(out_depmod_fail)),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_df_real.returncode, 0, r_df_real.stdout + r_df_real.stderr)
            self.assertFalse((out_depmod_fail / "boot" / "boot-manifest.json").exists())

            # D2: Stub depmod exiting 1 -> MUST fail!
            fail_bin = td_path / "fail_depmod_bin"
            fail_bin.mkdir()
            fail_depmod = fail_bin / "depmod"
            fail_depmod.write_text("#!/bin/sh\necho 'depmod simulated error' >&2\nexit 1\n", encoding="utf-8")
            os.chmod(fail_depmod, 0o755)
            fail_env = dict(base_env, OUT_DIR=str(out_depmod_fail), PATH=f"{fail_bin}:{base_env.get('PATH', '')}")
            r_df = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testv4"],
                env=fail_env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_df.returncode, 0)
            self.assertFalse((out_depmod_fail / "boot" / "boot-manifest.json").exists())

            # D3 & D4: Stub depmod writing modules.dep + >100 KiB output with rc=0 to catch SIGPIPE
            #          independently in ALL_MOD_DIR (call 1) and VEN_MOD_DIR (call 2, both ERROR & unknown symbol)!
            for mode_name, fail_call, err_line, want_msg in (
                ("all_big_error", 1, "depmod: ERROR: failed to load symbols from dummy.ko", "while indexing"),
                ("ven_big_error", 2, "depmod: ERROR: failed to load symbols from dummy.ko", "for boot ramdisk"),
                ("ven_big_unknown_sym", 2, "depmod: WARNING: dummy.ko needs unknown symbol foo_bar", "unresolved module symbols"),
            ):
                stub_bin = td_path / f"stub_depmod_{mode_name}"
                stub_bin.mkdir()
                cnt_file = stub_bin / "call_count"
                stub_depmod = stub_bin / "depmod"
                stub_depmod.write_text(
                    "#!/usr/bin/env python3\n"
                    "import pathlib, sys\n"
                    f"cf = pathlib.Path({str(cnt_file)!r})\n"
                    "n = int(cf.read_text()) + 1 if cf.exists() else 1\n"
                    "cf.write_text(str(n))\n"
                    "broot = pathlib.Path(sys.argv[sys.argv.index('-b') + 1])\n"
                    "kver = sys.argv[-1]\n"
                    "(broot / 'lib' / 'modules' / kver / 'modules.dep').write_text('dummy.ko:\\n', encoding='utf-8')\n"
                    f"if n == {fail_call}:\n"
                    f"    sys.stderr.write({err_line!r} + '\\n')\n"
                    "    for i in range(2500):\n"
                    "        sys.stderr.write(f'depmod: WARNING: padding line {i:04d} xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\\n')\n"
                    "sys.exit(0)\n",
                    encoding="utf-8",
                )
                os.chmod(stub_depmod, 0o755)
                out_case = td_path / f"out_{mode_name}"
                shutil.copytree(k_df, out_case / "kernel")
                env_case = dict(base_env, OUT_DIR=str(out_case), PATH=f"{stub_bin}:{base_env.get('PATH', '')}")
                r_case = subprocess.run(
                    ["bash", str(shadow / "initramfs" / "build.sh"), "testv4"],
                    env=env_case,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r_case.returncode, 0, f"{mode_name} unexpectedly succeeded")
                self.assertIn(want_msg, r_case.stderr, f"{mode_name}: {r_case.stderr}")
                self.assertFalse((out_case / "boot" / "boot-manifest.json").exists())

            # --- Case E: Standalone packing MUST reject module/kernel vermagic mismatches (RANDSTRUCT guard) ---
            vm_bin = td_path / "stub_vm_bin"
            vm_bin.mkdir()
            (vm_bin / "depmod").write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "broot = pathlib.Path(sys.argv[sys.argv.index('-b') + 1])\n"
                "kver = sys.argv[-1]\n"
                "(broot / 'lib' / 'modules' / kver / 'modules.dep').write_text('a.ko:\\nb.ko:\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            os.chmod(vm_bin / "depmod", 0o755)
            (vm_bin / "modinfo").write_text(
                "#!/bin/sh\n"
                "case \"$3\" in\n"
                "  *a.ko) echo '6.18.0-laguna-test SMP preempt mod_unload aarch64RANDSTRUCT_aaaa' ;;\n"
                "  *b.ko) echo '6.18.0-laguna-test SMP preempt mod_unload aarch64RANDSTRUCT_bbbb' ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            os.chmod(vm_bin / "modinfo", 0o755)
            out_vm_bad = td_path / "out_vm_bad"
            k_vm = out_vm_bad / "kernel"
            k_vm.mkdir(parents=True)
            (k_vm / "kernel.release").write_text("6.18.0-laguna-test\n", encoding="utf-8")
            (k_vm / "Image.lz4").write_bytes(b"\x02\x21\x4c\x18FAKEKERNEL")
            (k_vm / "laguna-test.dtb").write_bytes(DTC_MINIMAL_FDT)
            (k_vm / "dtbo.img").write_bytes(build_synthetic_dtbo())
            (k_vm / "a.ko").write_bytes(b"\x7fELFA")
            (k_vm / "b.ko").write_bytes(b"\x7fELFB")
            (dev_v4 / "modules.boot").write_text("a.ko\n", encoding="utf-8")
            r_vm_bad = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testv4"],
                env=dict(base_env, OUT_DIR=str(out_vm_bad), PATH=f"{vm_bin}:{base_env.get('PATH', '')}"),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_vm_bad.returncode, 0)
            self.assertIn("vermagic mismatch", r_vm_bad.stderr)
            self.assertFalse((out_vm_bad / "boot" / "boot-manifest.json").exists())

            # --- Case E2 (S3): Matching large gzip-compressed kernel MUST NOT fail with SIGPIPE under pipefail ---
            import gzip as _gzip

            vm_ok_bin = td_path / "stub_vm_ok_bin"
            vm_ok_bin.mkdir()
            (vm_ok_bin / "depmod").write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "broot = pathlib.Path(sys.argv[sys.argv.index('-b') + 1])\n"
                "kver = sys.argv[-1]\n"
                "(broot / 'lib' / 'modules' / kver / 'modules.dep').write_text('a.ko:\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            os.chmod(vm_ok_bin / "depmod", 0o755)
            vm_str = "6.18.0-laguna-test SMP preempt mod_unload aarch64RANDSTRUCT_ok1234"
            (vm_ok_bin / "modinfo").write_text(f"#!/bin/sh\necho '{vm_str}'\n", encoding="utf-8")
            os.chmod(vm_ok_bin / "modinfo", 0o755)
            dev_v4_gz = shadow / "devices" / "testv4gz"
            dev_v4_gz.mkdir(parents=True)
            (dev_v4_gz / "device.env").write_text(
                (dev_v4 / "device.env").read_text(encoding="utf-8")
                .replace('DEVICE_CODENAME="testv4"', 'DEVICE_CODENAME="testv4gz"')
                .replace('KERNEL_IMAGE="Image.lz4"', 'KERNEL_IMAGE="Image.gz"'),
                encoding="utf-8",
            )
            (dev_v4_gz / "modules.boot").write_text("a.ko\n", encoding="utf-8")
            out_vm_ok = td_path / "out_vm_gz_ok"
            k_vm_ok = out_vm_ok / "kernel"
            k_vm_ok.mkdir(parents=True)
            (k_vm_ok / "kernel.release").write_text("6.18.0-laguna-test\n", encoding="utf-8")
            # Put vermagic at the start followed by 2 MiB of zeros so grep -q would have triggered SIGPIPE on gzip -dc
            (k_vm_ok / "Image.gz").write_bytes(_gzip.compress(vm_str.encode("ascii") + b"\x00" * (2 * 1024 * 1024)))
            (k_vm_ok / "laguna-test.dtb").write_bytes(DTC_MINIMAL_FDT)
            (k_vm_ok / "dtbo.img").write_bytes(build_synthetic_dtbo())
            (k_vm_ok / "a.ko").write_bytes(b"\x7fELFA")
            r_vm_ok = subprocess.run(
                ["bash", str(shadow / "initramfs" / "build.sh"), "testv4gz"],
                env=dict(base_env, OUT_DIR=str(out_vm_ok), PATH=f"{vm_ok_bin}:{base_env.get('PATH', '')}"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_vm_ok.returncode, 0, r_vm_ok.stdout + r_vm_ok.stderr)
            self.assertIn("vermagic verified", r_vm_ok.stdout)

    def test_gpt_ab_bounds_crash_recovery_and_fail_closed_invariants(self) -> None:
        assert hmb_mod is not None
        for sector_size in (4096, 512):
            with tempfile.TemporaryDirectory() as td:
                img = pathlib.Path(td) / f"ufs-{sector_size}.img"
                disk, meta = build_synthetic_gpt_disk(sector_size=sector_size)
                img.write_bytes(disk)

                # 1. Inspect-only must detect sector size and not modify a single byte.
                with img.open("r+b") as fp:
                    fd = fp.fileno()
                    self.assertEqual(hmb_mod.detect_gpt_sector_size(fd), sector_size)
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fd, slot=0, inspect_only=True, sector_size=sector_size, label="test"), 0)
                self.assertEqual(img.read_bytes(), bytes(disk))

                # 2. Normal mark-successful sets bit 54 and keeps primary+backup valid & matching.
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size, label="test"), 0)
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size, label="test"), 0)

                updated = img.read_bytes()
                pri_arr = updated[meta["pri_arr_off"] : meta["pri_arr_off"] + meta["arr_size"]]
                bak_arr = updated[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]]
                self.assertEqual(pri_arr, bak_arr)
                self.assertTrue(pri_arr[54] & hmb_mod.GPT_AB_FLAG_SUCCESSFUL)
                self.assertFalse(pri_arr[128 + 54] & hmb_mod.GPT_AB_FLAG_SUCCESSFUL)

                # 3. P1-3: Primary entry array inside usable partition data (boot_a's LBA) MUST be rejected!
                bad_place, _ = build_synthetic_gpt_disk(
                    sector_size=sector_size,
                    pri_arr_lba_override=meta["first_usable"],
                )
                img.write_bytes(bad_place)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)

                # 4. P1-3: Backup header NOT at end-of-disk MUST be rejected!
                bad_end, _ = build_synthetic_gpt_disk(sector_size=sector_size, bak_hdr_lba_override=120)
                img.write_bytes(bad_end)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)

                # 5. P1-3: Partition entry starting before first_usable_lba MUST be rejected!
                bad_part, _ = build_synthetic_gpt_disk(sector_size=sector_size, boot_a_first_lba_override=1)
                img.write_bytes(bad_part)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)

                # 6. P2-5: Recovery across ALL 3 write boundaries!
                # Boundary A: crashed after writing backup entry array (before backup header updated)
                crash_a = bytearray(disk)
                crash_a[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]] = pri_arr
                img.write_bytes(crash_a)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=True, sector_size=sector_size), 1)
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 0)
                self.assertEqual(img.read_bytes(), updated)

                # Boundary B: crashed after committing backup header (before primary array updated)
                crash_b = bytearray(disk)
                crash_b[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]] = pri_arr
                crash_b[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size] = updated[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size]
                img.write_bytes(crash_b)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=True, sector_size=sector_size), 1)
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 0)
                self.assertEqual(img.read_bytes(), updated)

                # Boundary C: crashed after writing primary entry array (before primary header updated)
                crash_c = bytearray(updated)
                crash_c[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size] = disk[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size]
                img.write_bytes(crash_c)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.detect_gpt_sector_size(fp.fileno()), sector_size)
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=True, sector_size=sector_size), 1)
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 0)
                self.assertEqual(img.read_bytes(), updated)

                # 7. Torn primary WITHOUT committed backup (backup has successful=0) MUST fail closed!
                torn_pri_uncommitted = bytearray(disk)
                torn_pri_uncommitted[meta["pri_hdr_off"] + 56] ^= 0xFF
                img.write_bytes(torn_pri_uncommitted)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)

                # 7b. R2 P1-4: Valid backup with SUCCESSFUL=1 MUST NOT overwrite an invalid primary
                # whose boot_a ending LBA differs from backup!
                mismatch_pri = bytearray(updated)
                # Mutate primary boot_a last_lba (entry 0, bytes 40..48) AND corrupt primary header CRC
                struct.pack_into("<Q", mismatch_pri, meta["pri_arr_off"] + 40, meta["first_usable"] + 9)
                mismatch_pri[meta["pri_hdr_off"] + 16] ^= 0xFF
                img.write_bytes(mismatch_pri)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)
                self.assertEqual(img.read_bytes(), bytes(mismatch_pri))

                # 7c. R3 P1-1: Unrelated backup corruption (modified backup boot_a LBA + corrupt backup header)
                # MUST NOT be overwritten by backup recovery!
                bad_bak_unrelated = bytearray(disk)
                struct.pack_into("<Q", bad_bak_unrelated, meta["bak_arr_off"] + 40, meta["first_usable"] + 9)
                bad_bak_unrelated[meta["bak_hdr_off"] + 16] ^= 0xFF
                img.write_bytes(bad_bak_unrelated)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)
                self.assertEqual(img.read_bytes(), bytes(bad_bak_unrelated))

                # 7d. R3 P1-1: CRC-valid primary header with conflicting disk_guid MUST fail closed (never fall back to LBA 2)!
                bad_pri_guid = bytearray(updated)
                pri_sec = bytearray(bad_pri_guid[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size])
                pri_sec[56] ^= 0xFF  # change disk_guid
                pri_sec[16:20] = b"\x00\x00\x00\x00"
                struct.pack_into("<I", pri_sec, 16, zlib.crc32(pri_sec[:92]) & 0xFFFFFFFF)
                bad_pri_guid[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size] = pri_sec
                img.write_bytes(bad_pri_guid)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)
                self.assertEqual(img.read_bytes(), bytes(bad_pri_guid))

                # 7e. R4 P1-1: Checksum-valid header with wrong my_lba MUST fail closed on BOTH primary and backup
                #     (never fall through to torn-header recovery)!
                bad_pri_lba = bytearray(updated)
                pri_sec2 = bytearray(bad_pri_lba[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size])
                struct.pack_into("<Q", pri_sec2, 24, 9)  # wrong my_lba != 1
                pri_sec2[16:20] = b"\x00\x00\x00\x00"
                struct.pack_into("<I", pri_sec2, 16, zlib.crc32(pri_sec2[:92]) & 0xFFFFFFFF)
                bad_pri_lba[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size] = pri_sec2
                img.write_bytes(bad_pri_lba)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)
                self.assertEqual(img.read_bytes(), bytes(bad_pri_lba))

                bad_bak_lba = bytearray(disk)
                bad_bak_lba[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]] = pri_arr
                bak_sec2 = bytearray(updated[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size])
                struct.pack_into("<Q", bak_sec2, 24, 120)  # wrong my_lba != 127
                bak_sec2[16:20] = b"\x00\x00\x00\x00"
                struct.pack_into("<I", bak_sec2, 16, zlib.crc32(bak_sec2[:92]) & 0xFFFFFFFF)
                bad_bak_lba[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size] = bak_sec2
                img.write_bytes(bad_bak_lba)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)
                self.assertEqual(img.read_bytes(), bytes(bad_bak_lba))

                # 7f. R5b P1-1: CRC-valid headers with unsupported num_entries=1, entry_size=64,
                #     or non-zero reserved field MUST fail closed on BOTH primary and backup!
                for field_off, field_val in ((80, 1), (84, 64), (20, 1)):
                    bad_pri_geom = bytearray(updated)
                    psec = bytearray(bad_pri_geom[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size])
                    struct.pack_into("<I", psec, field_off, field_val)
                    psec[16:20] = b"\x00\x00\x00\x00"
                    struct.pack_into("<I", psec, 16, zlib.crc32(psec[:92]) & 0xFFFFFFFF)
                    bad_pri_geom[meta["pri_hdr_off"] : meta["pri_hdr_off"] + sector_size] = psec
                    img.write_bytes(bad_pri_geom)
                    with img.open("r+b") as fp:
                        self.assertEqual(
                            hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1
                        )
                    self.assertEqual(img.read_bytes(), bytes(bad_pri_geom))

                    bad_bak_geom = bytearray(disk)
                    bad_bak_geom[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]] = pri_arr
                    bsec = bytearray(updated[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size])
                    struct.pack_into("<I", bsec, field_off, field_val)
                    bsec[16:20] = b"\x00\x00\x00\x00"
                    struct.pack_into("<I", bsec, 16, zlib.crc32(bsec[:92]) & 0xFFFFFFFF)
                    bad_bak_geom[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size] = bsec
                    img.write_bytes(bad_bak_geom)
                    with img.open("r+b") as fp:
                        self.assertEqual(
                            hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1
                        )
                    self.assertEqual(img.read_bytes(), bytes(bad_bak_geom))

                # 7g. R6 P2-2: Valid 96-byte extended GPT headers (bytes 92..95 non-zero) or unsupported
                #     revisions MUST be rejected untouched (never zeroing checksum-covered extension bytes)!
                ext_hdr_disk = bytearray(disk)
                for off in (meta["pri_hdr_off"], meta["bak_hdr_off"]):
                    sec = bytearray(ext_hdr_disk[off : off + sector_size])
                    struct.pack_into("<I", sec, 12, 96)  # header_size = 96
                    sec[92:96] = b"EXT!"
                    sec[16:20] = b"\x00\x00\x00\x00"
                    struct.pack_into("<I", sec, 16, zlib.crc32(sec[:96]) & 0xFFFFFFFF)
                    ext_hdr_disk[off : off + sector_size] = sec
                img.write_bytes(ext_hdr_disk)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)
                self.assertEqual(img.read_bytes(), bytes(ext_hdr_disk))

                bad_rev_disk = bytearray(disk)
                for off in (meta["pri_hdr_off"], meta["bak_hdr_off"]):
                    sec = bytearray(bad_rev_disk[off : off + sector_size])
                    struct.pack_into("<I", sec, 8, 0x00020000)  # unsupported revision
                    sec[16:20] = b"\x00\x00\x00\x00"
                    struct.pack_into("<I", sec, 16, zlib.crc32(sec[:92]) & 0xFFFFFFFF)
                    bad_rev_disk[off : off + sector_size] = sec
                img.write_bytes(bad_rev_disk)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)
                self.assertEqual(img.read_bytes(), bytes(bad_rev_disk))

                # 8. Arbitrary CRC-valid divergence between primary & backup (e.g. boot_b changed) MUST fail closed!
                alt_disk, _ = build_synthetic_gpt_disk(sector_size=sector_size, boot_b_flags=0x01 | (1 << 3))
                div_valid = bytearray(disk)
                div_valid[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]] = alt_disk[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]]
                div_valid[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size] = alt_disk[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size]
                img.write_bytes(div_valid)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)

                # 9. Wrong active slot & unbootable slot MUST fail closed!
                img.write_bytes(updated)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=sector_size), 1)

                unboot, _ = build_synthetic_gpt_disk(sector_size=sector_size, boot_a_flags=0x03 | (1 << 2) | (1 << 7))
                img.write_bytes(unboot)
                with img.open("r+b") as fp:
                    self.assertEqual(hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=0, inspect_only=False, sector_size=sector_size), 1)

        # 10. R12 P3-3 + R13 P3-4: Non-A/B device (slot_suffix=None) with BOOTCTRL_BACKEND=none MUST
        #     succeed (rc=0), and unknown backends MUST fail immediately (rc=1) without waiting for network!
        with (
            mock.patch.object(hmb_mod, "read_slot_suffix", return_value=None),
            mock.patch.object(
                hmb_mod,
                "read_config",
                return_value={"BOOTCTRL_BACKEND": "none", "BOOT_DEVICE": "", "BOOTCTRL_ALLOW_BOOTLOADERS": ""},
            ),
        ):
            self.assertEqual(hmb_mod.main([]), 0)
            self.assertEqual(hmb_mod.main(["--backend", "devinfo"]), 1)

        with (
            mock.patch.object(hmb_mod, "read_slot_suffix", return_value="_b"),
            mock.patch.object(
                hmb_mod,
                "read_config",
                return_value={"BOOTCTRL_BACKEND": "bogus", "BOOT_DEVICE": "", "BOOTCTRL_ALLOW_BOOTLOADERS": ""},
            ),
            mock.patch.object(hmb_mod, "wait_for_network_and_ssh_ready") as wait_mock,
        ):
            self.assertEqual(hmb_mod.main([]), 1)
            wait_mock.assert_not_called()

    def test_gpt_ab_pixel4_abl_backup_entry_lba_quirk(self) -> None:
        assert hmb_mod is not None
        # Pixel 4 ABL (c2f2-0.5-8906123) writes the backup GPT entry array at canonical
        # last_disk_lba - arr_sectors while leaving backup_hdr.partition_entry_lba == 2.
        for sector_size in (4096, 512):
            with tempfile.TemporaryDirectory() as td:
                img = pathlib.Path(td) / f"flame-ufs-{sector_size}.img"
                disk, meta = build_synthetic_gpt_disk(
                    sector_size=sector_size,
                    num_entries=15,
                    boot_a_flags=0x02 | (2 << 3) | (1 << 6),  # prio=2, active=0, tries=2, successful=1
                    boot_b_flags=0x03 | (1 << 2) | (3 << 3),  # prio=3, active=1, tries=3, successful=0
                )
                # Rewrite backup header with partition_entry_lba=2 (leaving backup entries at canonical LBA).
                bak_sec = bytearray(disk[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size])
                struct.pack_into("<Q", bak_sec, 72, 2)
                bak_sec[16:20] = b"\x00\x00\x00\x00"
                struct.pack_into("<I", bak_sec, 16, zlib.crc32(bak_sec[:92]) & 0xFFFFFFFF)
                disk[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size] = bak_sec
                img.write_bytes(disk)

                # 1. Inspect-only succeeds without modifying disk.
                with img.open("r+b") as fp:
                    self.assertEqual(
                        hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=True, sector_size=sector_size, label="flame"),
                        0,
                    )
                self.assertEqual(img.read_bytes(), bytes(disk))

                # 2. Mutating mark-successful on slot b succeeds and updates BOTH primary and canonical backup arrays.
                with img.open("r+b") as fp:
                    self.assertEqual(
                        hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=sector_size, label="flame"),
                        0,
                    )
                updated = img.read_bytes()
                pri_arr = updated[meta["pri_arr_off"] : meta["pri_arr_off"] + meta["arr_size"]]
                bak_arr = updated[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]]
                self.assertEqual(pri_arr, bak_arr)
                self.assertTrue(pri_arr[128 + 54] & hmb_mod.GPT_AB_FLAG_SUCCESSFUL)
                self.assertTrue(pri_arr[54] & hmb_mod.GPT_AB_FLAG_SUCCESSFUL)

                # 3. Boundary A crash recovery on Pixel 4 quirk layout (canonical backup array updated, backup header stale).
                crash_a = bytearray(disk)
                crash_a[meta["bak_arr_off"] : meta["bak_arr_off"] + meta["arr_size"]] = pri_arr
                img.write_bytes(crash_a)
                with img.open("r+b") as fp:
                    self.assertEqual(
                        hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=True, sector_size=sector_size, label="flame"),
                        1,
                    )
                    self.assertEqual(
                        hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=sector_size, label="flame"),
                        0,
                    )
                self.assertEqual(img.read_bytes(), updated)

                # 4. Fail-closed: if backup_hdr.partition_entry_lba == 2 but canonical backup array CRC mismatches, reject!
                corrupt_bak = bytearray(disk)
                corrupt_bak[meta["bak_arr_off"]] ^= 0xFF
                img.write_bytes(corrupt_bak)
                with img.open("r+b") as fp:
                    self.assertEqual(
                        hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=sector_size, label="flame"),
                        1,
                    )
                self.assertEqual(img.read_bytes(), bytes(corrupt_bak))

                # 5. Fail-closed: backup_hdr.partition_entry_lba == 3 (not 2 and not canonical) MUST be rejected!
                bogus_lba = bytearray(disk)
                bsec = bytearray(bogus_lba[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size])
                struct.pack_into("<Q", bsec, 72, 3)
                bsec[16:20] = b"\x00\x00\x00\x00"
                struct.pack_into("<I", bsec, 16, zlib.crc32(bsec[:92]) & 0xFFFFFFFF)
                bogus_lba[meta["bak_hdr_off"] : meta["bak_hdr_off"] + sector_size] = bsec
                img.write_bytes(bogus_lba)
                with img.open("r+b") as fp:
                    self.assertEqual(
                        hmb_mod.mark_gpt_ab_fd(fp.fileno(), slot=1, inspect_only=False, sector_size=sector_size, label="flame"),
                        1,
                    )
                self.assertEqual(img.read_bytes(), bytes(bogus_lba))

    def test_rootfs_device_conf_staging_handles_apostrophes_safely(self) -> None:
        # Verify rootfs/build.sh stages device.conf via files (never interpolating DEVICE_NAME into quotes) (P1-4).
        rootfs_txt = (REPO_ROOT / "rootfs" / "build.sh").read_text(encoding="utf-8")
        self.assertIn("CONF_STAGE=", rootfs_txt)
        self.assertNotIn("'${DEVICE_NAME", rootfs_txt)
        self.assertNotIn("'${MODPROBE_CONTENT", rootfs_txt)

        with tempfile.TemporaryDirectory() as td:
            marker = pathlib.Path(td) / "unexpected_side_effect"
            conf_dir = pathlib.Path(td) / "conf"
            conf_dir.mkdir()
            tricky_name = f"O'Reilly Phone $(touch {marker}) `touch {marker}`"
            r = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; printf "DEVICE_NAME=%s\\n" "$1" > "$2/device.conf"',
                    "_",
                    tricky_name,
                    str(conf_dir),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(marker.exists())
            self.assertEqual((conf_dir / "device.conf").read_text(encoding="utf-8").strip(), f"DEVICE_NAME={tricky_name}")

    def test_charge_limit_google_and_standard_linux_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)

            sys1 = td_path / "sys1"
            bat1 = sys1 / "class" / "power_supply" / "battery"
            bat1.mkdir(parents=True)
            (bat1 / "charge_control_start_threshold").write_text("0\n", encoding="utf-8")
            (bat1 / "charge_control_end_threshold").write_text("100\n", encoding="utf-8")
            env1 = dict(os.environ, HEADLESS_SYSFS_ROOT=str(sys1), HEADLESS_CHARGE_LIMIT_RETRIES="1")
            r1 = subprocess.run(["bash", str(CHARGE_LIMIT_SH)], env=env1, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual((bat1 / "charge_control_start_threshold").read_text().strip(), "55")
            self.assertEqual((bat1 / "charge_control_end_threshold").read_text().strip(), "70")

            sys2 = td_path / "sys2"
            bat2 = sys2 / "class" / "power_supply" / "qcom-battery"
            bat2.mkdir(parents=True)
            (bat2 / "charge_control_end_threshold").write_text("100\n", encoding="utf-8")
            env2 = dict(os.environ, HEADLESS_SYSFS_ROOT=str(sys2), HEADLESS_CHARGE_LIMIT_RETRIES="1")
            r2 = subprocess.run(["bash", str(CHARGE_LIMIT_SH)], env=env2, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual((bat2 / "charge_control_end_threshold").read_text().strip(), "70")

            sys3 = td_path / "sys3"
            (sys3 / "class" / "power_supply" / "battery").mkdir(parents=True)
            env3 = dict(os.environ, HEADLESS_SYSFS_ROOT=str(sys3), HEADLESS_CHARGE_LIMIT_RETRIES="1")
            r3 = subprocess.run(["bash", str(CHARGE_LIMIT_SH)], env=env3, capture_output=True, text=True)
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("leaving defaults", r3.stdout)

    def test_charge_limit_xun_bq25890_bq27421_without_thresholds_is_clean_noop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            fake_sys = td_path / "sys"
            ps = fake_sys / "class" / "power_supply"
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

            dev_conf = td_path / "device.conf"
            dev_conf.write_text("DEVICE_CODENAME=xun\nCHARGE_LIMIT_ENABLED=1\n", encoding="utf-8")
            env = {
                **os.environ,
                "HEADLESS_DEVICE_CONF": str(dev_conf),
                "HEADLESS_CHARGE_LIMIT_CONF": str(td_path / "charge-limit.conf"),
                "HEADLESS_SYSFS_ROOT": str(fake_sys),
                "HEADLESS_CHARGE_LIMIT_RETRIES": "1",
            }
            res = subprocess.run(
                ["bash", str(CHARGE_LIMIT_SH)],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("leaving defaults", res.stdout)
            self.assertEqual(sorted(p.name for p in bat.iterdir()),
                             ["capacity", "status", "type", "voltage_now"])
            self.assertEqual(sorted(p.name for p in chg.iterdir()),
                             ["online", "status", "type", "voltage_now"])

            # Device profile disabling charge-limit exits immediately with no writes.
            dev_conf.write_text("DEVICE_CODENAME=xun\nCHARGE_LIMIT_ENABLED=0\n", encoding="utf-8")
            res_off = subprocess.run(
                ["bash", str(CHARGE_LIMIT_SH)],
                env={**env, "HEADLESS_CHARGE_LIMIT_RETRIES": "5"},
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(res_off.returncode, 0, res_off.stdout + res_off.stderr)
            self.assertIn("disabled by device profile", res_off.stdout)

    def test_kernel_clone_or_checkout_switches_branch_and_repo_in_cached_workdir(self) -> None:
        # R8 P2-4: Verify kernel/build.sh clone_or_checkout_git switches branches, default branch,
        # pinned commits, and repositories when reusing an existing cached checkout directory.
        build_sh = (REPO_ROOT / "kernel" / "build.sh").read_text(encoding="utf-8")
        start = build_sh.index("clone_or_checkout_git() {")
        end = build_sh.index("\nbuild_mainline() {", start)
        func_src = build_sh[start:end]

        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            helper = td_path / "run_clone.sh"
            helper.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{func_src}\nclone_or_checkout_git \"$@\"\n", encoding="utf-8")
            os.chmod(helper, 0o755)

            git_env = dict(
                os.environ,
                GIT_AUTHOR_NAME="Test",
                GIT_AUTHOR_EMAIL="test@example.com",
                GIT_COMMITTER_NAME="Test",
                GIT_COMMITTER_EMAIL="test@example.com",
            )

            def init_repo(path: pathlib.Path, branches: dict[str, str]) -> dict[str, str]:
                path.mkdir()
                subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True, env=git_env)
                shas: dict[str, str] = {}
                first = True
                for bname, content in branches.items():
                    if not first:
                        subprocess.run(["git", "-C", str(path), "checkout", "-b", bname], check=True, capture_output=True, env=git_env)
                    first = False
                    (path / "marker.txt").write_text(content, encoding="utf-8")
                    subprocess.run(["git", "-C", str(path), "add", "marker.txt"], check=True, capture_output=True, env=git_env)
                    subprocess.run(["git", "-C", str(path), "commit", "-m", bname], check=True, capture_output=True, env=git_env)
                    shas[bname] = subprocess.run(
                        ["git", "-C", str(path), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=git_env
                    ).stdout.strip()
                subprocess.run(["git", "-C", str(path), "checkout", "main"], check=True, capture_output=True, env=git_env)
                return shas

            repo1 = td_path / "repo1"
            shas1 = init_repo(repo1, {"main": "r1-main", "branch-a": "r1-a", "branch-b": "r1-b"})
            repo2 = td_path / "repo2"
            shas2 = init_repo(repo2, {"main": "r2-main"})
            dest = td_path / "cached_checkout"

            # 1. Initial unpinned clone on branch-a
            r = subprocess.run(["bash", str(helper), str(repo1), "branch-a", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r1-a")

            # 2. Same dest, unpinned branch-b MUST switch away from branch-a!
            r = subprocess.run(["bash", str(helper), str(repo1), "branch-b", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r1-b")

            # 3. Same dest, empty branch MUST switch back to remote default branch (main)!
            r = subprocess.run(["bash", str(helper), str(repo1), "", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r1-main")

            # 4. Same dest, pinned commit from branch-a checks out exact commit!
            r = subprocess.run(["bash", str(helper), str(repo1), "", shas1["branch-a"], str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r1-a")

            # 5. Same dest, different repository MUST re-clone repo2!
            r = subprocess.run(["bash", str(helper), str(repo2), "main", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r2-main")
            cur_sha = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(cur_sha, shas2["main"])

            # 6. R9 P2-2: Same-named branch and tag (`release`) pointing to different commits MUST
            #    select the branch (matching fresh `git clone -b release`)!
            subprocess.run(["git", "-C", str(repo1), "checkout", "-b", "release", shas1["branch-a"]], check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "-C", str(repo1), "tag", "release", shas1["branch-b"]], check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "-C", str(repo1), "tag", "-a", "v1.0", "-m", "v1.0", shas1["branch-b"]], check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "-C", str(repo1), "checkout", "main"], check=True, capture_output=True, env=git_env)
            r = subprocess.run(["bash", str(helper), str(repo1), "main", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = subprocess.run(["bash", str(helper), str(repo1), "release", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r1-a")
            # Annotated tag-only ref (`v1.0`) checks out tag target commit cleanly:
            r = subprocess.run(["bash", str(helper), str(repo1), "v1.0", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r1-b")

            # 7. R9 P3-5: Detached remote HEAD with empty branch/commit MUST switch cached checkout
            #    from prior branch to remote HEAD's exact commit (matching fresh `git clone`)!
            r = subprocess.run(["bash", str(helper), str(repo1), "main", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            subprocess.run(["git", "-C", str(repo1), "checkout", "--detach", shas1["branch-b"]], check=True, capture_output=True, env=git_env)
            r = subprocess.run(["bash", str(helper), str(repo1), "", "", str(dest)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((dest / "marker.txt").read_text(encoding="utf-8"), "r1-b")
            detached_sha = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(detached_sha, shas1["branch-b"])

            # 8. R10 P2-1: Unreachable remote on a cached checkout MUST fail with a clear error
            #    instead of silently succeeding with stale state!
            missing_repo = td_path / "gone_repo"
            shutil.copytree(repo1, missing_repo)
            dest_gone = td_path / "cached_gone"
            r = subprocess.run(["bash", str(helper), str(missing_repo), "main", "", str(dest_gone)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            shutil.rmtree(missing_repo)
            r_fail_default = subprocess.run(["bash", str(helper), str(missing_repo), "", "", str(dest_gone)], capture_output=True, text=True)
            self.assertNotEqual(r_fail_default.returncode, 0)
            self.assertIn("ERROR", r_fail_default.stderr)
            r_fail_branch = subprocess.run(["bash", str(helper), str(missing_repo), "main", "", str(dest_gone)], capture_output=True, text=True)
            self.assertNotEqual(r_fail_branch.returncode, 0)
            self.assertIn("ERROR", r_fail_branch.stderr)

            # 9. R13 P3-3 / R14 P3: Mainline kernel/build.sh MUST reject unsupported KERNEL_IMAGE
            #    immediately at the start of build_mainline (before git clone or make)!
            shadow_k = td_path / "shadow_krepo"
            (shadow_k / "kernel").mkdir(parents=True)
            (shadow_k / "devices" / "badkimg").mkdir(parents=True)
            (shadow_k / "kernel" / "VERSIONS.env").write_text(
                (REPO_ROOT / "kernel" / "VERSIONS.env").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (shadow_k / "kernel" / "build.sh").write_text(
                (REPO_ROOT / "kernel" / "build.sh").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (shadow_k / "devices" / "badkimg" / "device.env").write_text(
                'DEVICE_CODENAME="badkimg"\n'
                'DEVICE_NAME="Bad Kernel Image"\n'
                'KERNEL_BACKEND="mainline"\n'
                'KERNEL_IMAGE="Image.zstd"\n',
                encoding="utf-8",
            )
            r_bad_kimg = subprocess.run(
                ["bash", str(shadow_k / "kernel" / "build.sh"), "badkimg"],
                env=dict(os.environ, BUILD_WORKDIR=str(td_path / "kwork"), OUT_DIR=str(td_path / "kout")),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_bad_kimg.returncode, 0)
            self.assertIn("unsupported KERNEL_IMAGE='Image.zstd'", r_bad_kimg.stderr)

    def test_charge_limit_device_conf_gating_survives_user_thresholds(self) -> None:
        script = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "charge-limit"
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            dev_conf = td_path / "device.conf"
            user_conf = td_path / "charge-limit.conf"
            fake_sys = td_path / "sys"
            fake_sys.mkdir()

            # Device profile disables charge-limit; even custom user thresholds cannot re-enable retries.
            dev_conf.write_text("DEVICE_CODENAME=pdx223\nCHARGE_LIMIT_ENABLED=0\n", encoding="utf-8")
            user_conf.write_text("CHARGE_START=60\nCHARGE_STOP=80\n", encoding="utf-8")
            res = subprocess.run(
                ["bash", str(script)],
                env={
                    **os.environ,
                    "HEADLESS_DEVICE_CONF": str(dev_conf),
                    "HEADLESS_CHARGE_LIMIT_CONF": str(user_conf),
                    "HEADLESS_SYSFS_ROOT": str(fake_sys),
                    "HEADLESS_CHARGE_LIMIT_RETRIES": "5",
                },
                capture_output=True,
                text=True,
                timeout=3,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("disabled by device profile", res.stdout)

            # Device with capability enabled still lets user disable charge-limit in charge-limit.conf.
            dev_conf.write_text("DEVICE_CODENAME=raven\nCHARGE_LIMIT_ENABLED=1\n", encoding="utf-8")
            user_conf.write_text("CHARGE_LIMIT_ENABLED=0\n", encoding="utf-8")
            res_user_off = subprocess.run(
                ["bash", str(script)],
                env={
                    **os.environ,
                    "HEADLESS_DEVICE_CONF": str(dev_conf),
                    "HEADLESS_CHARGE_LIMIT_CONF": str(user_conf),
                    "HEADLESS_SYSFS_ROOT": str(fake_sys),
                    "HEADLESS_CHARGE_LIMIT_RETRIES": "5",
                },
                capture_output=True,
                text=True,
                timeout=3,
            )
            self.assertEqual(res_user_off.returncode, 0, res_user_off.stdout + res_user_off.stderr)
            self.assertIn("disabled via CHARGE_LIMIT_ENABLED=0", res_user_off.stdout)

            # Enabled profile keeps full retry window even when battery reports `status` before
            # threshold controls appear (e.g. controls arrive at ~2.5s while RETRY_SECONDS=5).
            import threading
            import time as _time

            bat_dir = fake_sys / "class" / "power_supply" / "battery"
            bat_dir.mkdir(parents=True)
            (bat_dir / "type").write_text("Battery\n", encoding="utf-8")
            (bat_dir / "status").write_text("Charging\n", encoding="utf-8")
            user_conf.write_text("CHARGE_STOP=80\n", encoding="utf-8")

            def _delayed_create() -> None:
                _time.sleep(2.3)
                (bat_dir / "charge_control_end_threshold").write_text("100\n", encoding="utf-8")

            t = threading.Thread(target=_delayed_create, daemon=True)
            t.start()
            res_late = subprocess.run(
                ["bash", str(script)],
                env={
                    **os.environ,
                    "HEADLESS_DEVICE_CONF": str(dev_conf),
                    "HEADLESS_CHARGE_LIMIT_CONF": str(user_conf),
                    "HEADLESS_SYSFS_ROOT": str(fake_sys),
                    "HEADLESS_CHARGE_LIMIT_RETRIES": "6",
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            t.join(timeout=5)
            self.assertEqual(res_late.returncode, 0, res_late.stdout + res_late.stderr)
            self.assertEqual((bat_dir / "charge_control_end_threshold").read_text(encoding="utf-8").strip(), "80")

    @unittest.skipUnless(
        shutil.which("dtc") and shutil.which("fdtget") and shutil.which("fdtoverlay"),
        "requires device-tree-compiler (dtc, fdtget, fdtoverlay)",
    )
    def test_kernel_build_prebuilt_dtbo_enforces_symbols_and_fdtoverlay(self) -> None:
        build_sh_text = (REPO_ROOT / "kernel" / "build.sh").read_text(encoding="utf-8")
        # Extract the exact HAS_DTBO=1 verification block from build_mainline() and run it directly.
        start_marker = '  if [[ "${HAS_DTBO:-0}" == "1" ]]; then'
        end_marker = '  make "${make_args[@]}" "INSTALL_MOD_PATH=${KERNEL_OUT}"'
        s_idx = build_sh_text.index(start_marker)
        e_idx = build_sh_text.index(end_marker, s_idx)
        dtbo_block = build_sh_text[s_idx:e_idx]
        harness = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "run_block() {\n"
            f"{dtbo_block}\n"
            "}\n"
            "run_block\n"
        )

        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            runner = td_path / "run_dtbo.sh"
            runner.write_text(harness, encoding="utf-8")

            base_dts = td_path / "base.dts"
            base_dts.write_text(
                '/dts-v1/;\n/ {\n    compatible = "test,board";\n    firmware: firmware {\n    };\n};\n',
                encoding="utf-8",
            )
            base_dtb = td_path / "test.dtb"
            subprocess.run(["dtc", "-@", "-I", "dts", "-O", "dtb", "-o", str(base_dtb), str(base_dts)], check=True)

            ovl_dts = td_path / "ovl.dts"
            ovl_dts.write_text(
                '/dts-v1/;\n/plugin/;\n&firmware {\n    test-prop = "ok";\n};\n',
                encoding="utf-8",
            )
            ovl_dtbo = td_path / "ovl.dtbo"
            subprocess.run(["dtc", "-@", "-I", "dts", "-O", "dtb", "-o", str(ovl_dtbo), str(ovl_dts)], check=True)
            ovl_bytes = ovl_dtbo.read_bytes()

            # Wrap single overlay blob in a valid DTBO table (0xd7b7ab1e)
            dtbo_img = td_path / "prebuilt.dtbo.img"
            hdr = struct.pack(">8I", 0xD7B7AB1E, 64 + len(ovl_bytes), 32, 32, 1, 32, 4096, 0)
            ent = struct.pack(">8I", len(ovl_bytes), 64, 0, 0, 0, 0, 0, 0)
            dtbo_img.write_bytes(hdr + ent + ovl_bytes)

            kout = td_path / "kout"
            (kout / "dtbs").mkdir(parents=True)
            shutil.copy2(base_dtb, kout / "test.dtb")

            common_env = {
                **os.environ,
                "HAS_DTBO": "1",
                "DTBO_FILE": "dtbo.img",
                "PREBUILT_DTBO": str(dtbo_img),
                "DTB_FILES": "qcom/test.dtb",
                "REQUIRED_DTB_SYMBOLS": "firmware",
                "BUILD_MODE": "custom",
                "KERNEL_OUT": str(kout),
                "REPO_ROOT": str(REPO_ROOT),
                "boot_img_dir": str(td_path),
                "kbuild_out": str(td_path),
            }

            # 1. Valid PREBUILT_DTBO + required symbol passes cleanly and publishes dtbo.img
            ok = subprocess.run(["bash", str(runner)], env=common_env, capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertTrue((kout / "dtbo.img").is_file())

            # 2. Missing required symbol MUST fail even with PREBUILT_DTBO and MUST NOT leave dtbo.img behind
            bad_sym = subprocess.run(
                ["bash", str(runner)],
                env={**common_env, "REQUIRED_DTB_SYMBOLS": "firmware missing_sym"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_sym.returncode, 0)
            self.assertIn("missing_sym", bad_sym.stderr)
            self.assertFalse((kout / "dtbo.img").exists())

            # 3. Missing fdtoverlay MUST fail closed (not warn and continue) and publish nothing
            no_ovl_bin = td_path / "bin_no_fdtoverlay"
            no_ovl_bin.mkdir()
            for tool in ("bash", "cp", "rm", "mkdir", "mktemp", "basename", "python3", "fdtget"):
                src_tool = shutil.which(tool)
                if src_tool:
                    (no_ovl_bin / tool).symlink_to(src_tool)
            no_fdto = subprocess.run(
                ["bash", str(runner)],
                env={**common_env, "PATH": str(no_ovl_bin)},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(no_fdto.returncode, 0)
            self.assertIn("fdtoverlay (device-tree-compiler) is required", no_fdto.stderr)
            self.assertFalse((kout / "dtbo.img").exists())

            # 4. Incompatible PREBUILT_DTBO overlay referencing a nonexistent symbol MUST fail fdtoverlay
            #    and MUST NOT leave a rejected dtbo.img in KERNEL_OUT!
            bad_ovl_dts = td_path / "bad_ovl.dts"
            bad_ovl_dts.write_text('/dts-v1/;\n/plugin/;\n&nonexistent_node {\n    status = "okay";\n};\n', encoding="utf-8")
            bad_ovl_dtbo = td_path / "bad_ovl.dtbo"
            subprocess.run(["dtc", "-@", "-I", "dts", "-O", "dtb", "-o", str(bad_ovl_dtbo), str(bad_ovl_dts)], check=True)
            bad_bytes = bad_ovl_dtbo.read_bytes()
            bad_img = td_path / "bad.dtbo.img"
            bad_img.write_bytes(
                struct.pack(">8I", 0xD7B7AB1E, 64 + len(bad_bytes), 32, 32, 1, 32, 4096, 0)
                + struct.pack(">8I", len(bad_bytes), 64, 0, 0, 0, 0, 0, 0)
                + bad_bytes
            )
            bad_merge = subprocess.run(
                ["bash", str(runner)],
                env={**common_env, "PREBUILT_DTBO": str(bad_img)},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_merge.returncode, 0)
            self.assertIn("fdtoverlay failed", bad_merge.stderr)
            self.assertFalse((kout / "dtbo.img").exists())


class PortableHwStatusTests(unittest.TestCase):
    def test_gs101_schema_and_generic_non_gs101_hardware_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # GS101 backward compatibility: exact original JSON keys without extra 'device' field (P3-2).
            gs_root = pathlib.Path(td) / "gs101"
            (gs_root / "dev").mkdir(parents=True)
            gs_rep = hw_status_mod.collect_hardware_status(gs_root)
            self.assertEqual(set(gs_rep.keys()), {"ready_count", "total_count", "subsystems"})
            self.assertEqual(gs_rep["total_count"], 22)

            # Non-GS101 (e.g. Pixel 4 SM8150) portable dashboard
            root = pathlib.Path(td) / "flame"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=flame\nDEVICE_NAME=Google Pixel 4\nDEVICE_SOC=sm8150\nKERNEL_BACKEND=mainline\n",
                encoding="utf-8",
            )
            (root / "dev" / "dri").mkdir(parents=True)
            (root / "dev" / "kvm").write_text("")
            (root / "dev" / "hwrng").write_text("")
            (root / "dev" / "dri" / "renderD128").write_text("")
            (root / "sys" / "class" / "net" / "wlan0").mkdir(parents=True)
            (root / "sys" / "class" / "bluetooth" / "hci0").mkdir(parents=True)
            (root / "sys" / "class" / "udc" / "a600000.dwc3").mkdir(parents=True)
            v0 = root / "sys" / "class" / "video4linux" / "video0"
            v0.mkdir(parents=True)
            (v0 / "name").write_text("qcom-venus-decoder\n")
            bat = root / "sys" / "class" / "power_supply" / "battery"
            bat.mkdir(parents=True)
            (bat / "type").write_text("Battery\n")
            (bat / "capacity").write_text("68\n")
            (bat / "status").write_text("Charging\n")
            ev0 = root / "sys" / "class" / "input" / "event0" / "device"
            ev0.mkdir(parents=True)
            (ev0 / "name").write_text("pm8941_pwrkey\n")
            (root / "proc" / "asound").mkdir(parents=True)
            (root / "proc" / "asound" / "cards").write_text(" 0 [Pixel4]: sm8150 - Pixel4\n")

            rep = hw_status_mod.collect_hardware_status(root)
            self.assertEqual(rep["device"]["codename"], "flame")
            self.assertEqual(rep["device"]["soc"], "sm8150")
            self.assertEqual(rep["total_count"], 12)
            self.assertTrue(rep["subsystems"]["wifi"]["ready"])
            self.assertTrue(rep["subsystems"]["drm_gpu"]["ready"])
            self.assertTrue(rep["subsystems"]["v4l2_media"]["ready"])
            self.assertIn("qcom-venus-decoder", rep["subsystems"]["v4l2_media"]["detail"])
            self.assertTrue(rep["subsystems"]["battery"]["ready"])
            self.assertTrue(rep["subsystems"]["buttons"]["ready"])
            self.assertNotIn("edge_tpu", rep["subsystems"])

    @unittest.skipUnless(os.name == "posix", "Linux sysfs colon directory names require POSIX")
    def test_lga_tensor_g5_hardware_status_populated_and_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Empty/minimal Tensor G5 (rango / lga) root must never raise and report 0/26 ready.
            empty_root = pathlib.Path(td) / "rango_empty"
            (empty_root / "etc" / "headless-phone").mkdir(parents=True)
            (empty_root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=rango\n"
                "DEVICE_NAME=Google Pixel 10 Pro Fold\n"
                "DEVICE_SOC=lga\n"
                "KERNEL_BACKEND=grapheneos-6.18\n",
                encoding="utf-8",
            )
            empty_rep = hw_status_mod.collect_hardware_status(empty_root)
            self.assertEqual(empty_rep["device"]["codename"], "rango")
            self.assertEqual(empty_rep["device"]["soc"], "lga")
            self.assertEqual(empty_rep["device"]["kernel_backend"], "grapheneos-6.18")
            self.assertEqual(empty_rep["total_count"], 26)
            self.assertEqual(empty_rep["ready_count"], 0)
            self.assertNotIn("bigo_codec", empty_rep["subsystems"])
            self.assertNotIn("jpeg_codec", empty_rep["subsystems"])
            for name, item in empty_rep["subsystems"].items():
                self.assertFalse(item["ready"], f"expected {name} to be not ready on empty root")

            # 2. Edge cases: unbound AoC USF, GPU without DRM render node, zoned=none, hall switch != buttons.
            edge_root = pathlib.Path(td) / "rango_edge"
            (edge_root / "etc" / "headless-phone").mkdir(parents=True)
            (edge_root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=rango\nDEVICE_SOC=lga\n",
                encoding="utf-8",
            )
            (edge_root / "sys" / "bus" / "aoc" / "devices" / "com.google.usf").mkdir(parents=True)
            (edge_root / "sys" / "devices" / "platform" / "34800000.gpu0").mkdir(parents=True)
            sde_q = edge_root / "sys" / "block" / "sde" / "queue"
            sde_q.mkdir(parents=True)
            (sde_q / "zoned").write_text("none\n", encoding="utf-8")
            ev_hall = edge_root / "sys" / "class" / "input" / "event0" / "device"
            (ev_hall / "capabilities").mkdir(parents=True)
            (ev_hall / "name").write_text("gpio-keys-hall\n", encoding="utf-8")
            (ev_hall / "capabilities" / "ev").write_text("21\n", encoding="utf-8")
            (ev_hall / "capabilities" / "sw").write_text("1\n", encoding="utf-8")

            edge_rep = hw_status_mod.collect_hardware_status(edge_root)
            self.assertFalse(edge_rep["subsystems"]["aoc_sensors"]["ready"])
            self.assertIn("unbound", edge_rep["subsystems"]["aoc_sensors"]["detail"])
            self.assertFalse(edge_rep["subsystems"]["powervr_gpu"]["ready"])
            self.assertFalse(edge_rep["subsystems"]["zufs_storage"]["ready"])
            self.assertTrue(edge_rep["subsystems"]["hinge_hall"]["ready"])
            self.assertFalse(edge_rep["subsystems"]["buttons"]["ready"])

            # 3. Fully populated Tensor G5 (rango / lga) mock sysfs/devfs/procfs/vendor tree -> 26/26 ready.
            root = pathlib.Path(td) / "rango_full"
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=rango\n"
                "DEVICE_NAME=Google Pixel 10 Pro Fold\n"
                "DEVICE_SOC=lga\n"
                "KERNEL_BACKEND=grapheneos-6.18\n",
                encoding="utf-8",
            )

            # /dev nodes
            (root / "dev" / "dri").mkdir(parents=True)
            for node in (
                "kvm",
                "hwrng",
                "watchdog0",
                "st21nfc",
                "uci",
                "gnss_ipc",
                "gxp",
                "lwis-isp0",
                "lwis-flash-lm3644",
                "lwis-tof-tarasque",
                "acd-com.google.usf",
            ):
                (root / "dev" / node).write_text("", encoding="utf-8")
            (root / "dev" / "dri" / "renderD128").write_text("", encoding="utf-8")

            # /proc/modules and /proc/asound/cards
            (root / "proc" / "asound").mkdir(parents=True)
            (root / "proc" / "modules").write_text(
                "bcmdhd4390 123456 0 - Live 0x0\n"
                "nitrous 16384 0 - Live 0x0\n"
                "google_wdt 16384 0 - Live 0x0\n"
                "google_wlc 32768 0 - Live 0x0\n"
                "pvrsrvkm 983040 0 - Live 0x0\n"
                "aoc_alsa_dev 65536 0 - Live 0x0\n"
                "snd_soc_cs35l43_i2c 32768 0 - Live 0x0\n",
                encoding="utf-8",
            )
            (root / "proc" / "asound" / "cards").write_text(
                " 0 [rangoaoc]: sound-aoc - rango-aoc-snd-card\n",
                encoding="utf-8",
            )

            # Watchdog
            wdt0 = root / "sys" / "class" / "watchdog" / "watchdog0"
            wdt0.mkdir(parents=True)
            (wdt0 / "identity").write_text("google_wdt\n", encoding="utf-8")

            # ODPM (cpm:ODPM)
            iio0 = root / "sys" / "bus" / "iio" / "devices" / "iio:device0"
            iio0.mkdir(parents=True)
            (iio0 / "name").write_text("cpm:ODPM\n", encoding="utf-8")
            (iio0 / "enabled_rails").write_text(
                "CH0[S2M_VDD_CPUCL2]:CPU(BIG)\n"
                "CH1[S7M_VDD_TPU]:TPU\n"
                "CH2[S2S_VDD_GPU]:GPU\n"
                "CH3[S4S_VDD2H_MEM]:DDR\n",
                encoding="utf-8",
            )
            (iio0 / "energy_value").write_text(
                "t=1000\n"
                "CH0(T=1000)[S2M_VDD_CPUCL2], 100\n"
                "CH1(T=1000)[S7M_VDD_TPU], 100\n"
                "CH2(T=1000)[S2S_VDD_GPU], 100\n"
                "CH3(T=1000)[S4S_VDD2H_MEM], 100\n",
                encoding="utf-8",
            )

            # Battery / Dual-cell BMS / google,charger
            ps_root = root / "sys" / "class" / "power_supply"
            for ps_name in ("battery", "dualbatt", "maxfg_base", "maxfg_secondary"):
                d = ps_root / ps_name
                d.mkdir(parents=True)
                (d / "type").write_text("Battery\n", encoding="utf-8")
            (ps_root / "battery" / "capacity").write_text("70\n", encoding="utf-8")
            (ps_root / "battery" / "status").write_text("Not charging\n", encoding="utf-8")
            gchg = root / "sys" / "devices" / "platform" / "google,charger"
            gchg.mkdir(parents=True)
            (gchg / "charge_start_level").write_text("55\n", encoding="utf-8")
            (gchg / "charge_stop_level").write_text("70\n", encoding="utf-8")

            # Qi2 wireless (google_wlc / cps4041)
            wpsy = ps_root / "wireless"
            wpsy.mkdir(parents=True)
            (wpsy / "online").write_text("1\n", encoding="utf-8")
            wlc_dev = wpsy / "device"
            wlc_dev.mkdir(parents=True)
            (wlc_dev / "uevent").write_text("DRIVER=google_wlc\n", encoding="utf-8")
            (wlc_dev / "qispec").write_text("Qi 2.0 MPP\n", encoding="utf-8")

            # USB / Type-C (c400000.dwc3 + max77759tcpc-spmi)
            (root / "sys" / "class" / "udc" / "c400000.dwc3").mkdir(parents=True)
            (root / "sys" / "class" / "typec" / "port0").mkdir(parents=True)
            (ps_root / "tcpm-source-psy-max77759tcpc-spmi").mkdir(parents=True)

            # Radios: Wi-Fi, Ethernet, Bluetooth (google_8250_dw UART + BTFW_B.hcd)
            (root / "sys" / "class" / "net" / "wlan0").mkdir(parents=True)
            (root / "sys" / "class" / "net" / "enx001122334455").mkdir(parents=True)
            bt_tty = root / "sys" / "class" / "tty" / "ttyS0"
            (bt_tty / "device").mkdir(parents=True)
            (bt_tty / "type").write_text("4\n", encoding="utf-8")
            (bt_tty / "device" / "uevent").write_text("DRIVER=google_8250_dw\n", encoding="utf-8")
            brcm_fw = root / "vendor" / "firmware" / "brcm"
            brcm_fw.mkdir(parents=True)
            (brcm_fw / "BTFW_B.hcd").write_bytes(b"\x01\x02\x03")

            # PowerVR DXT GPU, Buenos Edge TPU, GXP DSP, WAVE6 VPU codec
            (root / "sys" / "devices" / "platform" / "34800000.gpu0").mkdir(parents=True)
            gpu_df = root / "sys" / "class" / "devfreq" / "34800000.gpu0"
            gpu_df.mkdir(parents=True)
            (gpu_df / "cur_freq").write_text("850000000\n", encoding="utf-8")

            tpu_sys = root / "sys" / "class" / "edgetpu" / "edgetpu-soc" / "device"
            tpu_sys.mkdir(parents=True)
            (tpu_sys / "firmware_version").write_text("1.2.3-buenos\n", encoding="utf-8")
            (root / "sys" / "class" / "gxp" / "gxp0").mkdir(parents=True)
            (root / "sys" / "class" / "vpu_codec" / "vpu0").mkdir(parents=True)

            # CS40L26 input-ff haptics, Hall SW_LID, and max77779 buttons
            ev_ff = root / "sys" / "class" / "input" / "event1" / "device"
            (ev_ff / "capabilities").mkdir(parents=True)
            (ev_ff / "name").write_text("cs40l26_input\n", encoding="utf-8")
            (ev_ff / "capabilities" / "ev").write_text("200001\n", encoding="utf-8")

            ev_hall2 = root / "sys" / "class" / "input" / "event2" / "device"
            (ev_hall2 / "capabilities").mkdir(parents=True)
            (ev_hall2 / "name").write_text("hall_sensor\n", encoding="utf-8")
            (ev_hall2 / "capabilities" / "ev").write_text("21\n", encoding="utf-8")
            (ev_hall2 / "capabilities" / "sw").write_text("1\n", encoding="utf-8")

            ev_btn = root / "sys" / "class" / "input" / "event3" / "device"
            (ev_btn / "capabilities").mkdir(parents=True)
            (ev_btn / "name").write_text("max77779-keys\n", encoding="utf-8")
            (ev_btn / "capabilities" / "ev").write_text("3\n", encoding="utf-8")

            # AoC Context Hub USF bound
            usf = root / "sys" / "bus" / "aoc" / "devices" / "com.google.usf"
            usf.mkdir(parents=True)
            if os.name == "posix":
                aoc_drv = root / "sys" / "bus" / "aoc" / "drivers" / "aoc_chan"
                aoc_drv.mkdir(parents=True)
                os.symlink(aoc_drv, usf / "driver")
            else:
                (usf / "uevent").write_text("DRIVER=aoc_chan\n", encoding="utf-8")

            # ZUFS storage
            z_q = root / "sys" / "block" / "sde" / "queue"
            z_q.mkdir(parents=True)
            (z_q / "zoned").write_text("host-managed\n", encoding="utf-8")

            rep = hw_status_mod.collect_hardware_status(root)
            self.assertEqual(rep["device"]["codename"], "rango")
            self.assertEqual(rep["device"]["soc"], "lga")
            self.assertEqual(rep["total_count"], 26)
            self.assertEqual(
                rep["ready_count"],
                26,
                f"unready subsystems: {[k for k, v in rep['subsystems'].items() if not v['ready']]}",
            )
            self.assertNotIn("bigo_codec", rep["subsystems"])
            self.assertNotIn("jpeg_codec", rep["subsystems"])
            self.assertIn("WAVE6 VPU", rep["subsystems"]["vpu_codec"]["detail"])
            self.assertIn("cpm:ODPM", rep["subsystems"]["odpm_power"]["detail"])
            self.assertIn("4 rails", rep["subsystems"]["odpm_power"]["detail"])
            self.assertIn("dualbatt", rep["subsystems"]["battery_bms"]["detail"])
            self.assertIn("maxfg_base", rep["subsystems"]["battery_bms"]["detail"])
            self.assertIn("maxfg_secondary", rep["subsystems"]["battery_bms"]["detail"])
            self.assertIn("limits=55-70%", rep["subsystems"]["battery_bms"]["detail"])
            self.assertIn("google_wlc", rep["subsystems"]["wireless_power"]["detail"])
            self.assertIn("Qi 2.0 MPP", rep["subsystems"]["wireless_power"]["detail"])
            self.assertIn("c400000.dwc3", rep["subsystems"]["usb_typec"]["detail"])
            self.assertIn("max77759tcpc-spmi", rep["subsystems"]["usb_typec"]["detail"])
            self.assertIn("bcmdhd4390", rep["subsystems"]["wifi"]["detail"])
            self.assertIn("/dev/ttyS0", rep["subsystems"]["bluetooth"]["detail"])
            self.assertIn("BTFW_B.hcd", rep["subsystems"]["bluetooth"]["detail"])
            self.assertIn("850 MHz", rep["subsystems"]["powervr_gpu"]["detail"])
            self.assertIn("1.2.3-buenos", rep["subsystems"]["edge_tpu"]["detail"])
            self.assertIn("cs40l26_input", rep["subsystems"]["haptics"]["detail"])
            self.assertIn("EV_FF", rep["subsystems"]["haptics"]["detail"])
            self.assertIn("host-managed", rep["subsystems"]["zufs_storage"]["detail"])
            self.assertIn("google_wdt", rep["subsystems"]["watchdog"]["detail"])

    def test_generic_status_cs40l26_haptics_and_pmic_buttons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for btn_dev_name in ("da9188-onkey", "max77779-keys"):
                with self.subTest(btn_dev_name=btn_dev_name):
                    root = pathlib.Path(td) / f"generic_{btn_dev_name}"
                    (root / "etc" / "headless-phone").mkdir(parents=True)
                    (root / "etc" / "headless-phone" / "device.conf").write_text(
                        "DEVICE_CODENAME=pdx223\nDEVICE_NAME=Sony Xperia 1 IV\nDEVICE_SOC=sm8450\nKERNEL_BACKEND=mainline\n",
                        encoding="utf-8",
                    )
                    # Hall switch must not falsely satisfy buttons
                    ev_hall = root / "sys" / "class" / "input" / "event0" / "device"
                    (ev_hall / "capabilities").mkdir(parents=True)
                    (ev_hall / "name").write_text("gpio-keys-hall\n", encoding="utf-8")
                    (ev_hall / "capabilities" / "ev").write_text("21\n", encoding="utf-8")

                    ev_ff = root / "sys" / "class" / "input" / "event1" / "device"
                    (ev_ff / "capabilities").mkdir(parents=True)
                    (ev_ff / "name").write_text("cs40l26_input\n", encoding="utf-8")
                    (ev_ff / "capabilities" / "ev").write_text("200001\n", encoding="utf-8")

                    ev_btn = root / "sys" / "class" / "input" / "event2" / "device"
                    (ev_btn / "capabilities").mkdir(parents=True)
                    (ev_btn / "name").write_text(f"{btn_dev_name}\n", encoding="utf-8")
                    (ev_btn / "capabilities" / "ev").write_text("3\n", encoding="utf-8")

                    rep = hw_status_mod.collect_hardware_status(root)
                    self.assertEqual(rep["device"]["soc"], "sm8450")
                    self.assertEqual(rep["total_count"], 12)
                    self.assertTrue(rep["subsystems"]["haptics"]["ready"])
                    self.assertIn("cs40l26_input", rep["subsystems"]["haptics"]["detail"])
                    self.assertIn("EV_FF", rep["subsystems"]["haptics"]["detail"])
                    self.assertTrue(rep["subsystems"]["buttons"]["ready"])
                    self.assertIn(btn_dev_name, rep["subsystems"]["buttons"]["detail"])

    @unittest.skipUnless(os.name == "posix", "Linux sysfs colon directory names require POSIX")
    def test_lga_hw_status_serial_base_bt_uart_skips_serial8250(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                "DEVICE_CODENAME=rango\n"
                "DEVICE_NAME=Google Pixel 10 Pro Fold\n"
                "DEVICE_SOC=lga\n"
                "KERNEL_BACKEND=grapheneos-6.18\n",
                encoding="utf-8",
            )
            brcm_fw = root / "vendor" / "firmware" / "brcm"
            brcm_fw.mkdir(parents=True)
            (brcm_fw / "BTFW_B.hcd").write_bytes(b"\x01\x02\x03")

            sysfs = root / "sys"
            tty_sysfs = sysfs / "class" / "tty"
            tty_sysfs.mkdir(parents=True)
            plat_drivers = sysfs / "bus" / "platform" / "drivers"
            sb_drivers = sysfs / "bus" / "serial-base" / "drivers"
            for drv in ("serial8250", "goog-dw-apb-uart"):
                (plat_drivers / drv).mkdir(parents=True)
            for drv in ("port", "ctrl"):
                (sb_drivers / drv).mkdir(parents=True)

            def _wire_serial_base(
                tty_name: str,
                plat_name: str,
                port_idx: int,
                *,
                plat_driver: str | None,
                of_compat: str | None = None,
            ) -> pathlib.Path:
                plat_dir = sysfs / "devices" / "platform" / plat_name
                ctrl_dir = plat_dir / f"{plat_name}:0"
                port_dir = ctrl_dir / f"{plat_name}:0.{port_idx}"
                port_dir.mkdir(parents=True, exist_ok=True)
                if plat_driver and not (plat_dir / "driver").exists():
                    if os.name == "posix":
                        os.symlink(plat_drivers / plat_driver, plat_dir / "driver")
                    else:
                        (plat_dir / "uevent").write_text(f"DRIVER={plat_driver}\n", encoding="utf-8")
                if of_compat is not None:
                    (plat_dir / "of_node").mkdir(exist_ok=True)
                    (plat_dir / "of_node" / "compatible").write_bytes(of_compat.encode("utf-8") + b"\x00")
                if os.name == "posix":
                    if not (ctrl_dir / "driver").exists():
                        os.symlink(sb_drivers / "ctrl", ctrl_dir / "driver")
                    if not (port_dir / "driver").exists():
                        os.symlink(sb_drivers / "port", port_dir / "driver")
                else:
                    (ctrl_dir / "uevent").write_text("DRIVER=ctrl\n", encoding="utf-8")
                    (port_dir / "uevent").write_text("DRIVER=port\n", encoding="utf-8")
                entry = tty_sysfs / tty_name
                entry.mkdir(parents=True, exist_ok=True)
                (entry / "type").write_text("4\n", encoding="utf-8")
                if os.name == "posix":
                    os.symlink(port_dir, entry / "device")
                else:
                    (entry / "device").symlink_to(port_dir)
                return plat_dir

            # Only plain serial8250 ports present -> must NOT be detected as BT UART.
            _wire_serial_base("ttyS0", "serial8250", 0, plat_driver="serial8250")
            _wire_serial_base("ttyS1", "serial8250", 1, plat_driver="serial8250")
            _wire_serial_base("ttyS3", "serial8250", 2, plat_driver="serial8250")
            rep_no_bt = hw_status_mod.collect_hardware_status(root)
            self.assertFalse(rep_no_bt["subsystems"]["bluetooth"]["ready"])

            # Live rango Linux 6.18 serial-base hierarchy for ttyS2 (goog-dw-apb-uart).
            uart_plat = _wire_serial_base(
                "ttyS2",
                "3a322000.uart",
                0,
                plat_driver="goog-dw-apb-uart",
                of_compat="goog,goog-dw-apb-uart",
            )
            rep = hw_status_mod.collect_hardware_status(root)
            self.assertTrue(rep["subsystems"]["bluetooth"]["ready"])
            self.assertIn("/dev/ttyS2", rep["subsystems"]["bluetooth"]["detail"])

            # Also works via grandparent of_node/compatible=goog,goog-dw-apb-uart without driver symlink.
            drv_link = uart_plat / "driver"
            if drv_link.is_symlink() or drv_link.exists():
                drv_link.unlink()
            uev_file = uart_plat / "uevent"
            if uev_file.exists():
                uev_file.unlink()
            rep_compat = hw_status_mod.collect_hardware_status(root)
            self.assertTrue(rep_compat["subsystems"]["bluetooth"]["ready"])
            self.assertIn("/dev/ttyS2", rep_compat["subsystems"]["bluetooth"]["detail"])

    def test_foldable_logind_dropin_and_rango_device_env_modules(self) -> None:
        # 1. Foldable lid-switch logind drop-in is staged under OTA-allowlisted
        # /etc/headless-phone/logind/ and wired into /run/systemd/logind.conf.d/ via tmpfiles.d.
        logind_conf = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "headless-phone" / "logind" / "90-headless-phone.conf"
        )
        self.assertTrue(logind_conf.is_file(), f"missing {logind_conf}")
        raw_logind = logind_conf.read_bytes()
        self.assertNotIn(b"\r", raw_logind, "CRLF detected in 90-headless-phone.conf")
        logind_text = raw_logind.decode("utf-8")
        self.assertIn("[Login]", logind_text)
        for key in (
            "HandleLidSwitch=ignore",
            "HandleLidSwitchExternalPower=ignore",
            "HandleLidSwitchDocked=ignore",
        ):
            self.assertIn(key, logind_text)

        tmpfiles_conf = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "tmpfiles.d" / "90-headless-logind.conf"
        )
        self.assertTrue(tmpfiles_conf.is_file(), f"missing {tmpfiles_conf}")
        raw_tmpfiles = tmpfiles_conf.read_bytes()
        self.assertNotIn(b"\r", raw_tmpfiles, "CRLF detected in 90-headless-logind.conf")
        tmpfiles_text = raw_tmpfiles.decode("utf-8")
        self.assertIn("/run/systemd/logind.conf.d/90-headless-phone.conf", tmpfiles_text)
        self.assertIn("/etc/headless-phone/logind/90-headless-phone.conf", tmpfiles_text)

        # 1b. Persistent journald size cap drop-in mirrors the OTA-allowlisted logind layout.
        journald_conf = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "headless-phone" / "journald" / "90-headless-phone.conf"
        )
        self.assertTrue(journald_conf.is_file(), f"missing {journald_conf}")
        raw_journald = journald_conf.read_bytes()
        self.assertNotIn(b"\r", raw_journald, "CRLF detected in journald 90-headless-phone.conf")
        journald_text = raw_journald.decode("utf-8")
        self.assertIn("[Journal]", journald_text)
        self.assertIn("SystemMaxUse=256M", journald_text)

        j_tmpfiles_conf = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "tmpfiles.d" / "90-headless-journald.conf"
        )
        self.assertTrue(j_tmpfiles_conf.is_file(), f"missing {j_tmpfiles_conf}")
        raw_j_tmpfiles = j_tmpfiles_conf.read_bytes()
        self.assertNotIn(b"\r", raw_j_tmpfiles, "CRLF detected in 90-headless-journald.conf")
        j_tmpfiles_text = raw_j_tmpfiles.decode("utf-8")
        self.assertIn("/run/systemd/journald.conf.d/90-headless-phone.conf", j_tmpfiles_text)
        self.assertIn("/etc/headless-phone/journald/90-headless-phone.conf", j_tmpfiles_text)

        j_unit_dropin = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system"
            / "systemd-journald.service.d" / "10-headless-config.conf"
        )
        self.assertTrue(j_unit_dropin.is_file(), f"missing {j_unit_dropin}")
        raw_j_dropin = j_unit_dropin.read_bytes()
        self.assertNotIn(b"\r", raw_j_dropin, "CRLF detected in systemd-journald 10-headless-config.conf")
        j_dropin_text = raw_j_dropin.decode("utf-8")
        self.assertIn("ExecStartPre=-+/bin/sh", j_dropin_text)
        self.assertIn("/run/systemd/journald.conf.d/90-headless-phone.conf", j_dropin_text)

        # 2. devices/rango/device.env module ordering & cleanup (live-verified on rango MP1.0).
        rango_env = REPO_ROOT / "devices" / "rango" / "device.env"
        self.assertTrue(rango_env.is_file())
        raw_env = rango_env.read_bytes()
        self.assertNotIn(b"\r", raw_env, "CRLF detected in devices/rango/device.env")
        env_text = raw_env.decode("utf-8")
        self.assertNotIn("bigo", env_text)

        kv: dict[str, str] = {}
        for line in env_text.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            kv[k.strip()] = v.strip().strip('"').strip("'")

        vendor_mods = kv["VENDOR_MODULES"].split()
        blacklist_mods = kv["VENDOR_BLACKLIST_MODULES"].split()
        self.assertNotIn("bigo", vendor_mods)
        self.assertNotIn("bigo", blacklist_mods)

        self.assertIn("gpu_pf_state", vendor_mods)
        self.assertIn("pvrsrvkm", vendor_mods)
        self.assertEqual(
            vendor_mods.index("gpu_pf_state") + 1,
            vendor_mods.index("pvrsrvkm"),
            "gpu_pf_state must load immediately before pvrsrvkm",
        )

        self.assertIn("samsung_dma_heap", vendor_mods)
        self.assertIn("vpu", vendor_mods)
        self.assertEqual(
            vendor_mods.index("samsung_dma_heap") + 1,
            vendor_mods.index("vpu"),
            "samsung_dma_heap must load immediately before vpu",
        )
        self.assertIn(
            "samsung_dma_heap",
            blacklist_mods,
            "samsung_dma_heap must remain blacklisted in Stage 1",
        )

    def test_xun_device_profile_and_os_upgrade_registration(self) -> None:
        if os.name == "posix":
            res = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; source "$2"; '
                    'printf "%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s" '
                    '"$DEVICE_CODENAME" "$DEVICE_SOC" "$KERNEL_BACKEND" "$BOOT_HEADER_VERSION" '
                    '"$HAS_INIT_BOOT" "$HAS_VENDOR_BOOT" "$HAS_DTBO" "$BOOT_DEVICE" '
                    '"$DISABLE_SERVICES" "$BOOTCTRL_BACKEND" "${REQUIRED_DTB_SYMBOLS:-}"',
                    "_",
                    str(REPO_ROOT / "kernel" / "VERSIONS.env"),
                    str(REPO_ROOT / "devices" / "xun" / "device.env"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                res.stdout,
                "xun|sm6225|mainline|4|1|0|0|4744000.mmc||none|",
            )

        # os-upgrade writes only boot + init_boot on xun: its ABL needs the stock vendor_boot and dtbo
        os_upgrade_path = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "os-upgrade"
        ou_loader = importlib.machinery.SourceFileLoader("headless_os_upgrade_xun", str(os_upgrade_path))
        ou_spec = importlib.util.spec_from_file_location("headless_os_upgrade_xun", os_upgrade_path, loader=ou_loader)
        assert ou_spec and ou_spec.loader
        ou_mod = importlib.util.module_from_spec(ou_spec)
        sys.modules[ou_spec.name] = ou_mod
        ou_spec.loader.exec_module(ou_mod)
        xun_prof = ou_mod._KNOWN_DEVICE_BOOT_PROFILES.get("xun")
        self.assertEqual(
            xun_prof,
            (4, ("boot", "init_boot"), ()),
        )

        # Verify audio-ctl recognizes sm6225 AudioReach token
        audio_ctl_path = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "audio-ctl"
        ac_loader = importlib.machinery.SourceFileLoader("headless_audio_ctl_xun", str(audio_ctl_path))
        ac_spec = importlib.util.spec_from_file_location("headless_audio_ctl_xun", audio_ctl_path, loader=ac_loader)
        assert ac_spec and ac_spec.loader
        ac_mod = importlib.util.module_from_spec(ac_spec)
        ac_spec.loader.exec_module(ac_mod)
        self.assertIn("sm6225", ac_mod.QCOM_AUDIOREACH_TOKENS)


if __name__ == "__main__":
    unittest.main()
