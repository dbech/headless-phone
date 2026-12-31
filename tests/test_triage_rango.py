#!/usr/bin/env python3
"""Unit tests for Pixel 10 Pro Fold (rango / Tensor G5 lga) triage support."""

from __future__ import annotations

import os
import pathlib
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import triage as triage_mod  # noqa: E402


def _pad_to(data: bytes, page_size: int) -> bytes:
    rem = len(data) % page_size
    return data if rem == 0 else data + b"\x00" * (page_size - rem)


def _make_boot_v4(*, kernel_payload: bytes, ramdisk_payload: bytes = b"") -> bytes:
    page_size = 4096
    os_val = (((16 << 14) | (0 << 7) | 0) << 11) | (((2026 - 2000) << 4) | 12)
    hdr = bytearray(page_size)
    struct.pack_into(
        "<8s4I4II",
        hdr,
        0,
        b"ANDROID!",
        len(kernel_payload),
        len(ramdisk_payload),
        os_val,
        1584,
        0,
        0,
        0,
        0,
        4,
    )
    out = bytes(hdr)
    if kernel_payload:
        out += _pad_to(kernel_payload, page_size)
    if ramdisk_payload:
        out += _pad_to(ramdisk_payload, page_size)
    return out


def _make_vendor_boot_v4(
    *,
    page_size: int = 2048,
    product_name: str = "rango",
    cmdline: str = "",
    bootconfig: str = "",
    ramdisk_payload: bytes = b"\x02\x21\x4c\x18FAKE_RD",
    dtb_payload: bytes = b"",
    ramdisk_type: int = 1,
    ramdisk_name: bytes = b"",
) -> bytes:
    header_size = 2128
    entry_size = 108
    table_size = entry_size
    bc_bytes = bootconfig.encode("utf-8")

    hdr = bytearray(_pad_to(b"\x00" * header_size, page_size))
    struct.pack_into(
        "<8s5I",
        hdr,
        0,
        b"VNDRBOOT",
        4,
        page_size,
        0x10008000,
        0x11000000,
        len(ramdisk_payload),
    )
    hdr[28:2076] = cmdline.encode("ascii").ljust(2048, b"\x00")
    struct.pack_into("<I", hdr, 2076, 0x10000100)
    hdr[2080:2096] = product_name.encode("ascii").ljust(16, b"\x00")[:16]
    struct.pack_into(
        "<IIQ4I",
        hdr,
        2096,
        header_size,
        len(dtb_payload),
        0x11F00000,
        table_size,
        1,
        entry_size,
        len(bc_bytes),
    )

    table = bytearray(entry_size)
    struct.pack_into("<3I", table, 0, len(ramdisk_payload), 0, ramdisk_type)
    table[12:44] = ramdisk_name.ljust(32, b"\x00")[:32]

    return (
        bytes(hdr)
        + _pad_to(ramdisk_payload, page_size)
        + _pad_to(dtb_payload, page_size)
        + _pad_to(bytes(table), page_size)
        + _pad_to(bc_bytes, page_size)
    )


def _make_dtbo(entry_count: int = 4) -> bytes:
    entries_off = 32
    entry_sz = 32
    payload_start = entries_off + entry_count * entry_sz
    blob = b"\xd0\x0d\xfe\xed" + b"\x00" * 12
    dtbo_total = payload_start + entry_count * len(blob)
    hdr = struct.pack(">8I", 0xD7B7AB1E, dtbo_total, 32, entry_sz, entry_count, entries_off, 4096, 0)
    entries = bytearray()
    payloads = bytearray()
    for i in range(entry_count):
        off = payload_start + i * len(blob)
        entries += struct.pack(">8I", len(blob), off, i, 0, 0, 0, 0, 0)
        payloads += blob
    return hdr + bytes(entries) + bytes(payloads)


class TestTriageRangoSupport(unittest.TestCase):
    def test_lga_soc_aliases_classify_as_grapheneos_6_18(self) -> None:
        for soc_val in ("lga", "LGA", "laguna", "g5", "Tensor G5"):
            with self.subTest(soc_val=soc_val):
                draft = triage_mod.generate_device_env_draft(
                    adb_info={
                        "props": {
                            "ro.product.device": "rango",
                            "ro.product.model": "Pixel 10 Pro Fold",
                            "ro.soc.model": soc_val,
                        }
                    }
                )
                self.assertIn('DEVICE_CODENAME="rango"', draft)
                self.assertIn('DEVICE_SOC="lga"', draft)
                self.assertIn('KERNEL_BACKEND="grapheneos-6.18"', draft)
                self.assertIn('KLEAF_TARGET="rango"', draft)
                self.assertIn('KLEAF_BUILD_SCRIPT="build_rango.sh"', draft)
                self.assertIn('HAS_INIT_BOOT="1"', draft)
                self.assertIn('HAS_VENDOR_BOOT="1"', draft)
                self.assertIn('HAS_VENDOR_KERNEL_BOOT="1"', draft)
                self.assertIn('HAS_DTBO="1"', draft)
                self.assertIn('BUILD_TPU_RUNTIME="${BUILD_TPU_RUNTIME:-0}"', draft)

        # Standalone unknown Tensor G5 board identified solely via ro.board.platform=lga
        lga_only = triage_mod.generate_device_env_draft(
            adb_info={
                "props": {
                    "ro.product.device": "proto10",
                    "ro.board.platform": "lga",
                }
            }
        )
        self.assertIn('DEVICE_SOC="lga"', lga_only)
        self.assertIn('KERNEL_BACKEND="grapheneos-6.18"', lga_only)
        self.assertIn('KLEAF_TARGET="proto10"', lga_only)
        self.assertIn('KLEAF_BUILD_SCRIPT="build_proto10.sh"', lga_only)

    def test_rango_split_vendor_boot_and_vendor_kernel_boot_images(self) -> None:
        # Mirror real Pixel 10 Pro Fold (rango-install-2026120600) split layout:
        # vendor_boot carries cmdline+bootconfig (no DTB), vendor_kernel_boot carries DTB+modules (no cmdline/bootconfig).
        images = {
            "boot.img": triage_mod.parse_boot_image_bytes(
                _make_boot_v4(kernel_payload=b"\x02\x21\x4c\x18KERNEL"), "boot.img"
            ),
            "init_boot.img": triage_mod.parse_boot_image_bytes(
                _make_boot_v4(kernel_payload=b"", ramdisk_payload=b"\x02\x21\x4c\x18INITRD"), "init_boot.img"
            ),
            "vendor_boot.img": triage_mod.parse_boot_image_bytes(
                _make_vendor_boot_v4(
                    page_size=2048,
                    product_name="rango",
                    cmdline="androidboot.hardware=rango cgroup.memory=nokmem log_buf_len=1024K",
                    bootconfig="androidboot.boot_devices=3c400000.ufs\nandroidboot.load_modules_parallel=true\n",
                    dtb_payload=b"",
                ),
                "vendor_boot.img",
            ),
            "vendor_kernel_boot.img": triage_mod.parse_boot_image_bytes(
                _make_vendor_boot_v4(
                    page_size=2048,
                    product_name="rango",
                    cmdline="",
                    bootconfig="",
                    dtb_payload=b"\xd0\x0d\xfe\xedLGA_DTB",
                ),
                "vendor_kernel_boot.img",
            ),
            "dtbo.img": triage_mod.parse_boot_image_bytes(_make_dtbo(), "dtbo.img"),
        }

        fb_kv = triage_mod.parse_fastboot_getvar(
            "(bootloader) product: rango\n"
            "(bootloader) version-bootloader: deepspace-17.4-16075580\n"
            "(bootloader) version-baseband: g5400i-150000-261201-B-16075580\n"
            "(bootloader) unlocked: yes\n"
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
        fb_layout = triage_mod.classify_fastboot_layout(fb_kv)
        self.assertEqual(fb_layout["layout"], "header-v4-5part")

        draft = triage_mod.generate_device_env_draft(
            fastboot_info=fb_layout,
            image_info=images,
        )
        self.assertIn('DEVICE_CODENAME="rango"', draft)
        self.assertIn('DEVICE_SOC="lga"', draft)
        self.assertIn('KERNEL_BACKEND="grapheneos-6.18"', draft)
        self.assertIn('KLEAF_TARGET="rango"', draft)
        self.assertIn('KLEAF_BUILD_SCRIPT="build_rango.sh"', draft)
        self.assertIn('HAS_INIT_BOOT="1"', draft)
        self.assertIn('HAS_VENDOR_BOOT="1"', draft)
        self.assertIn('HAS_VENDOR_KERNEL_BOOT="1"', draft)
        self.assertIn('HAS_DTBO="1"', draft)
        self.assertIn('VENDOR_BOOT_PAGESIZE="2048"', draft)
        self.assertIn('BOOT_DEVICE="3c400000.ufs"', draft)
        self.assertIn("log_buf_len=1024K", draft)
        self.assertNotIn("cgroup.memory=nokmem", draft)
        self.assertIn('BOOTCTRL_BACKEND="none"', draft)

        if os.name == "posix":
            with tempfile.TemporaryDirectory() as td:
                dp = pathlib.Path(td) / "device.env"
                dp.write_text(draft, encoding="utf-8")
                res = subprocess.run(
                    ["bash", "-c", 'set -euo pipefail; source "$1"', "_", str(dp)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_inspect_adb_device_ignores_proc_bootconfig_errors_bug219(self) -> None:
        """BUG219: missing /proc/bootconfig error output must not pollute info['bootconfig'] or VENDOR_BOOTCONFIG."""
        for bc_rc, bc_stdout, bc_stderr in (
            (1, "", "cat: /proc/bootconfig: No such file or directory\n"),
            (0, "cat: /proc/bootconfig: No such file or directory\n", ""),
        ):
            with self.subTest(bc_rc=bc_rc, bc_stdout=bc_stdout):
                def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                    if "getprop" in cmd:
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            "[ro.product.device]: [flame]\n[ro.board.platform]: [msmnile]\n",
                            "",
                        )
                    sh_arg = cmd[-1]
                    if "proc/cmdline" in sh_arg:
                        return subprocess.CompletedProcess(cmd, 0, "console=ttyMSM0,115200n8\n", "")
                    if "proc/bootconfig" in sh_arg:
                        return subprocess.CompletedProcess(cmd, bc_rc, bc_stdout, bc_stderr)
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with tempfile.TemporaryDirectory() as td:
                    with mock.patch.object(triage_mod, "run", side_effect=_fake_run):
                        info = triage_mod.inspect_adb_device("adb", "TESTSER", pathlib.Path(td), capture_profile=True)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["cmdline"], "console=ttyMSM0,115200n8")
                self.assertEqual(info["bootconfig"], "")
                draft = triage_mod.generate_device_env_draft(adb_info=info)
                self.assertNotIn("No such file or directory", draft)

    def test_list_fastboot_devices_filters_no_permissions_and_non_fastboot_bug264(self) -> None:
        """BUG264: list_fastboot_devices filters 'no permissions', '????????????', and non-fastboot entries."""
        fake_out = "\n".join(
            [
                "????????????\tno permissions (missing udev rules?)",
                "SERIAL01\tfastboot usb:1-2",
                "SERIAL02\tbootloader",
                "SERIAL03\tfastboot",
                "BADLINE\tno permissions",
            ]
        )
        with mock.patch.object(
            triage_mod,
            "run",
            return_value=subprocess.CompletedProcess(["fastboot", "devices", "-l"], 0, fake_out, ""),
        ):
            devs = triage_mod.list_fastboot_devices("fastboot")
        self.assertEqual([d[0] for d in devs], ["SERIAL01", "SERIAL03"])


if __name__ == "__main__":
    unittest.main()
