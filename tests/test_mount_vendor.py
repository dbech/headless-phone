#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/mount-vendor."""

from __future__ import annotations

import errno
import hashlib
import importlib.machinery
import importlib.util
import io
import pathlib
import struct
import subprocess
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "mount-vendor"

_loader = importlib.machinery.SourceFileLoader("headless_mount_vendor", str(SCRIPT_PATH))
spec = importlib.util.spec_from_file_location("headless_mount_vendor", SCRIPT_PATH, loader=_loader)
assert spec and spec.loader
hmv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hmv)


def make_geom(max_meta: int = 65536, slot_cnt: int = 3, lba_sz: int = 4096, corrupt_sha: bool = False) -> bytes:
    raw = bytearray(struct.pack("<II32sIII", hmv.LP_GEOMETRY_MAGIC, 52, b"\x00" * 32, max_meta, slot_cnt, lba_sz))
    sha = hashlib.sha256(raw).digest()
    if corrupt_sha:
        sha = bytes([sha[0] ^ 0xFF]) + sha[1:]
    raw[8:40] = sha
    return bytes(raw)


def make_slot(
    parts_spec: list[tuple[str, list[tuple[int, int, int, int]]]],
    dev_name: str = "super",
    first_sec: int = 2048,
    dev_size: int = 4 * 1024 * 1024,
    maj: int = 10,
    mino: int = 2,
    corrupt_hdr_sha: bool = False,
    corrupt_tab_sha: bool = False,
    bad_tab_sz: int | None = None,
) -> bytes:
    p_buf = bytearray()
    e_buf = bytearray()
    ext_idx = 0
    for name, exts in parts_spec:
        nm = name.encode("ascii")[:36].ljust(36, b"\x00")
        p_buf += nm + struct.pack("<IIII", 0, ext_idx, len(exts), 0)
        for num_sec, ttype, tdata, tsrc in exts:
            e_buf += struct.pack("<QIQI", num_sec, ttype, tdata, tsrc)
        ext_idx += len(exts)
    b_buf = (
        struct.pack("<QIIQ", first_sec, 4096, 0, dev_size)
        + dev_name.encode("ascii")[:36].ljust(36, b"\x00")
        + struct.pack("<I", 0)
    )

    p_off = 0
    e_off = len(p_buf)
    g_off = e_off + len(e_buf)
    b_off = g_off
    tabs = bytes(p_buf + e_buf + b_buf)
    tab_sha = hashlib.sha256(tabs).digest()
    if corrupt_tab_sha:
        tab_sha = bytes([tab_sha[0] ^ 0xFF]) + tab_sha[1:]

    hdr_sz = 256 if mino >= 2 else 128
    hdr = bytearray(hdr_sz)
    struct.pack_into(
        "<IHHI32sI32s",
        hdr,
        0,
        hmv.LP_HEADER_MAGIC,
        maj,
        mino,
        hdr_sz,
        b"\x00" * 32,
        bad_tab_sz if bad_tab_sz is not None else len(tabs),
        tab_sha,
    )
    struct.pack_into("<III", hdr, 80, p_off, len(parts_spec), 52)
    struct.pack_into("<III", hdr, 92, e_off, ext_idx, 24)
    struct.pack_into("<III", hdr, 104, g_off, 0, 48)
    struct.pack_into("<III", hdr, 116, b_off, 1, 64)
    hsha = hashlib.sha256(hdr).digest()
    if corrupt_hdr_sha:
        hsha = bytes([hsha[0] ^ 0xFF]) + hsha[1:]
    hdr[12:44] = hsha
    return bytes(hdr) + tabs


def build_super_bytes(
    slots_primary: list[bytes],
    slots_backup: list[bytes] | None = None,
    max_meta: int = 65536,
    slot_cnt: int = 3,
    corrupt_pri_geom: bool = False,
    corrupt_bak_geom: bool = False,
    size: int = 4 * 1024 * 1024,
) -> bytes:
    buf = bytearray(size)
    g_pri = make_geom(max_meta, slot_cnt, 4096, corrupt_sha=corrupt_pri_geom)
    g_bak = make_geom(max_meta, slot_cnt, 4096, corrupt_sha=corrupt_bak_geom)
    buf[4096 : 4096 + len(g_pri)] = g_pri
    buf[8192 : 8192 + len(g_bak)] = g_bak
    for i, blob in enumerate(slots_primary):
        if blob:
            off = 12288 + i * max_meta
            buf[off : off + len(blob)] = blob
    if slots_backup:
        for i, blob in enumerate(slots_backup):
            if blob:
                off = 12288 + (slot_cnt + i) * max_meta
                buf[off : off + len(blob)] = blob
    return bytes(buf)


def build_super_img(tmp_path: pathlib.Path, *args, **kwargs) -> None:
    tmp_path.write_bytes(build_super_bytes(*args, **kwargs))


class FaultyBytesIO(io.BytesIO):
    """BytesIO that raises EIO when reading at specific byte offsets."""

    def __init__(self, data: bytes, fault_offsets: set[int]) -> None:
        super().__init__(data)
        self._fault_offsets = fault_offsets

    def read(self, size: int = -1) -> bytes:
        if self.tell() in self._fault_offsets:
            raise OSError(errno.EIO, "simulated I/O error")
        return super().read(size)


class TestHeadlessMountVendorParser(unittest.TestCase):
    def test_valid_two_slots_selects_requested_slot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "super.bin"
            s0 = make_slot([("vendor_a", [(1000, 0, 2048, 0)])])
            s1 = make_slot([("vendor_b", [(2000, 0, 4096, 0)])])
            build_super_img(p, [s0, s1, b""])
            self.assertEqual(hmv.parse_lp_slot_with_backup(p, 0)["vendor_a"], [(1000, 0, 2048)])
            self.assertEqual(hmv.parse_lp_slot_with_backup(p, 1)["vendor_b"], [(2000, 0, 4096)])

    def test_backup_geometry_and_backup_slot_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "super.bin"
            s0_bad = make_slot([("vendor_a", [(1000, 0, 2048, 0)])], corrupt_hdr_sha=True)
            s0_bak = make_slot([("vendor_a", [(1000, 0, 2048, 0)])])
            build_super_img(p, [s0_bad, b"", b""], slots_backup=[s0_bak, b"", b""], corrupt_pri_geom=True)
            self.assertEqual(hmv.parse_lp_slot_with_backup(p, 0)["vendor_a"], [(1000, 0, 2048)])

    def test_primary_eio_falls_back_to_backup_geometry_and_slot(self) -> None:
        s0 = make_slot([("vendor_a", [(1000, 0, 2048, 0)])])
        raw = build_super_bytes([s0, b"", b""], slots_backup=[s0, b"", b""])

        # EIO on primary geometry (4096) AND primary slot 0 (12288) -> both fall back cleanly to backup copies.
        fake_path = mock.MagicMock(spec=pathlib.Path)
        fake_path.open.return_value = FaultyBytesIO(raw, {4096, 12288})
        parts = hmv.parse_lp_slot_with_backup(fake_path, 0)
        self.assertEqual(parts["vendor_a"], [(1000, 0, 2048)])

    def test_corrupt_both_primary_and_backup_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "super.bin"
            s0_bad1 = make_slot([("vendor_a", [(1000, 0, 2048, 0)])], corrupt_hdr_sha=True)
            s0_bad2 = make_slot([("vendor_a", [(1000, 0, 2048, 0)])], corrupt_tab_sha=True)
            build_super_img(p, [s0_bad1], slots_backup=[s0_bad2])
            with self.assertRaises(ValueError):
                hmv.parse_lp_slot_with_backup(p, 0)

    def test_rejects_oversized_tab_sz_and_bad_minor_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "super.bin"
            s_big = make_slot([("vendor_a", [(1000, 0, 2048, 0)])], bad_tab_sz=0xFFFFFF00)
            build_super_img(p, [s_big])
            with self.assertRaises(ValueError):
                hmv.parse_lp_slot_with_backup(p, 0)

            s_v109 = make_slot([("vendor_a", [(1000, 0, 2048, 0)])], mino=9)
            build_super_img(p, [s_v109])
            with self.assertRaises(ValueError):
                hmv.parse_lp_slot_with_backup(p, 0)

    def test_rejects_extent_overlapping_lp_metadata_region(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "super.bin"
            # Forged first_logical_sector=8 places extent inside geometry/metadata (< 792 sectors).
            s_overlap = make_slot([("vendor_a", [(100, 0, 8, 0)])], first_sec=8)
            build_super_img(p, [s_overlap])
            with self.assertRaisesRegex(ValueError, "overlaps LP metadata region"):
                hmv.parse_lp_slot_with_backup(p, 0)

    def test_rejects_zero_oob_and_non_super_extents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "super.bin"
            s_z = make_slot([("vendor_a", [(0, 0, 2048, 0)])])
            build_super_img(p, [s_z])
            with self.assertRaises(ValueError):
                hmv.parse_lp_slot_with_backup(p, 0)

            s_oob = make_slot([("vendor_a", [(9000, 0, 2048, 0)])])
            build_super_img(p, [s_oob])
            with self.assertRaises(ValueError):
                hmv.parse_lp_slot_with_backup(p, 0)

            s_ns = make_slot([("vendor_a", [(1000, 0, 2048, 0)])], dev_name="system_a")
            build_super_img(p, [s_ns])
            with self.assertRaises(ValueError):
                hmv.parse_lp_slot_with_backup(p, 0)

    def test_v10_0_header_and_zero_target_extent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "super.bin"
            s_v0 = make_slot([("vendor_a", [(1000, 0, 2048, 0), (16, 1, 0, 0)])], mino=0)
            build_super_img(p, [s_v0])
            self.assertEqual(hmv.parse_lp_slot_with_backup(p, 0)["vendor_a"], [(1000, 0, 2048), (16, 1, 0)])


class TestHeadlessMountVendorLifecycle(unittest.TestCase):
    def _make_two_slot_super(self, td: str, populate_b: bool = True) -> pathlib.Path:
        p = pathlib.Path(td) / "super.bin"
        s0 = make_slot([("vendor_a", [(1000, 0, 2048, 0)])])
        s1 = make_slot([("vendor_b", [(2000, 0, 4096, 0)])]) if populate_b else make_slot([("vendor_a", [(1000, 0, 2048, 0)])])
        build_super_img(p, [s0, s1, b""])
        return p

    def test_active_slot_preference_and_empty_active_slot_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mp = pathlib.Path(td) / "vendor"
            # Case 1: slot _b has vendor_b -> prefers slot 1 (sector 4096, 2000 sectors).
            sup_both = self._make_two_slot_super(td, populate_b=True)
            tables_seen: list[str] = []

            def fake_run(cmd, input=None, **kwargs):
                if cmd[:2] == ["dmsetup", "create"]:
                    tables_seen.append(input)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=fake_run),
            ):
                self.assertTrue(hmv.mount_vendor(sup_both, mp, "_b"))
            self.assertEqual(tables_seen, ["0 2000 linear 259:10 4096\n"])

            # Case 2: slot _b lacks vendor_b -> falls back to slot 0 vendor_a (sector 2048, 1000 sectors).
            sup_a_only = self._make_two_slot_super(td, populate_b=False)
            tables_seen.clear()
            with (
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=fake_run),
            ):
                self.assertTrue(hmv.mount_vendor(sup_a_only, mp, "_b"))
            self.assertEqual(tables_seen, ["0 1000 linear 259:10 2048\n"])

    def test_existing_mount_requires_verified_readonly_dm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sup = self._make_two_slot_super(td, populate_b=False)
            mp = pathlib.Path(td) / "vendor"
            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=("/dev/sda99", ["rw", "relatime"])),
                mock.patch.object(hmv, "same_block_device", return_value=False),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=False),
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_a"))

            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=("/dev/dm-0", ["ro", "relatime"])),
                mock.patch.object(hmv, "same_block_device", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
            ):
                self.assertTrue(hmv.mount_vendor(sup, mp, "_a"))

    def test_refuses_writable_or_mismatched_existing_dm_without_removing_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sup = self._make_two_slot_super(td, populate_b=False)
            mp = pathlib.Path(td) / "vendor"
            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(pathlib.Path, "exists", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=False),
                mock.patch.object(hmv.subprocess, "run") as mock_run,
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_a"))
                mock_run.assert_not_called()

    def test_cleanup_removes_new_dm_on_mount_failure_and_mkdir_exception(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sup = self._make_two_slot_super(td, populate_b=False)
            mp = pathlib.Path(td) / "vendor"
            cmds: list[list[str]] = []

            def fail_mount(cmd, **kwargs):
                cmds.append(cmd)
                if cmd[0] == "mount":
                    return subprocess.CompletedProcess(cmd, 32, stdout="", stderr="wrong fs type")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(hmv.subprocess, "run", side_effect=fail_mount),
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_a"))
            self.assertEqual([c[:2] for c in cmds], [["dmsetup", "create"], ["mount", "-o"], ["dmsetup", "remove"]])

            # Also verify cleanup on raised exception during mkdir().
            cmds.clear()

            def ok_run(cmd, **kwargs):
                cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "mkdir", side_effect=PermissionError("ro rootfs")),
                mock.patch.object(hmv.subprocess, "run", side_effect=ok_run),
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_a"))
            self.assertEqual([c[:2] for c in cmds], [["dmsetup", "create"], ["dmsetup", "remove"]])

    def test_resolve_vendor_modules_deduplicates_and_falls_back(self) -> None:
        self.assertEqual(
            hmv.resolve_vendor_modules(
                {"WIFI_MODULE": "bcmdhd4389", "VENDOR_MODULES": "bcmdhd4389 aoc_core, aoc_usb_driver aoc_core"}
            ),
            ["bcmdhd4389", "aoc_core", "aoc_usb_driver"],
        )
        self.assertEqual(
            hmv.resolve_vendor_modules({"WIFI_MODULE": "bcmdhd4389", "VENDOR_MODULES": ""}),
            ["bcmdhd4389"],
        )
        self.assertEqual(hmv.resolve_vendor_modules({}), [])

    def test_missing_super_fails_when_vendor_modules_configured_and_skips_when_empty(self) -> None:
        with (
            mock.patch.object(hmv, "read_config", return_value={"BOOT_DEVICE": "14700000.ufs", "WIFI_MODULE": "bcmdhd4389", "VENDOR_MODULES": "bcmdhd4389 aoc_core"}),
            mock.patch.object(hmv, "wait_for_super_device", return_value=None),
        ):
            self.assertEqual(hmv.main(["--wait-seconds", "0"]), 1)

        with (
            mock.patch.object(hmv, "read_config", return_value={"BOOT_DEVICE": "", "WIFI_MODULE": "", "VENDOR_MODULES": ""}),
            mock.patch.object(hmv, "wait_for_super_device", return_value=None),
        ):
            self.assertEqual(hmv.main(["--wait-seconds", "0"]), 0)


if __name__ == "__main__":
    unittest.main()
