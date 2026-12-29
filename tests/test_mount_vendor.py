#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/mount-vendor."""

from __future__ import annotations

import errno
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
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

            # Case 2: slot _b lacks vendor_b -> Pixel (allow_slot_fallback=True) falls back to slot 0 vendor_a,
            # while Xperia/Qualcomm (allow_slot_fallback=False) refuses cross-slot fallback!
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
                self.assertFalse(hmv.mount_vendor(sup_a_only, mp, "_b", noexec=True, allow_slot_fallback=False))
                # Missing/conflicting slot metadata (preferred_suffix=None) MUST fail closed when allow_slot_fallback=False!
                self.assertFalse(hmv.mount_vendor(sup_a_only, mp, None, noexec=True, allow_slot_fallback=False))
            self.assertEqual(tables_seen, ["0 1000 linear 259:10 2048\n"])

    def test_other_partition_gets_its_own_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sup = pathlib.Path(td) / "super.bin"
            slot = make_slot([("vendor_a", [(1000, 0, 2048, 0)]), ("odm_a", [(500, 0, 4096, 0)])])
            build_super_img(sup, [slot, slot, b""])
            created: list[tuple[str, str]] = []

            def fake_run(cmd, input=None, **kwargs):
                if cmd[:2] == ["dmsetup", "create"]:
                    created.append((cmd[-1], input))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=fake_run),
            ):
                self.assertTrue(hmv.mount_vendor(sup, pathlib.Path(td) / "odm", "_a", partition="odm"))
            self.assertEqual(created, [("headless-odm", "0 500 linear 259:10 4096\n")])

    def test_populated_but_unmountable_active_vendor_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sup = self._make_two_slot_super(td, populate_b=True)
            mp = pathlib.Path(td) / "vendor"
            cmds: list[list[str]] = []
            tables: list[str] = []
            mount_attempts = 0

            def fake_run(cmd, input=None, **kwargs):
                nonlocal mount_attempts
                cmds.append(cmd)
                if cmd[:3] == ["dmsetup", "create", "--readonly"]:
                    tables.append(input or "")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[0] == "mount":
                    mount_attempts += 1
                    if mount_attempts == 1:
                        return subprocess.CompletedProcess(cmd, 32, stdout="", stderr="wrong fs type, bad superblock")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=fake_run),
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
            ):
                self.assertTrue(hmv.mount_vendor(sup, mp, "_b"))

            self.assertEqual(tables, ["0 2000 linear 259:10 4096\n", "0 1000 linear 259:10 2048\n"])
            self.assertEqual([c[:2] for c in cmds], [
                ["dmsetup", "create"],
                ["mount", "-o"],
                ["dmsetup", "remove"],
                ["dmsetup", "create"],
                ["mount", "-o"],
            ])

            # Strict active-slot-only mode (Qualcomm firmware staging) must not try the fallback.
            strict_tables: list[str] = []

            def strict_run(cmd, input=None, **kwargs):
                if cmd[:2] == ["dmsetup", "create"]:
                    strict_tables.append(input or "")
                return subprocess.CompletedProcess(
                    cmd,
                    32 if cmd[0] == "mount" else 0,
                    stdout="",
                    stderr="wrong fs type" if cmd[0] == "mount" else "",
                )

            with (
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=strict_run),
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_b", noexec=True, allow_slot_fallback=False))
            self.assertEqual(strict_tables, ["0 2000 linear 259:10 4096\n"])

    def test_reuses_existing_unmounted_fallback_dm_and_refuses_in_strict_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sup = self._make_two_slot_super(td, populate_b=True)
            mp = pathlib.Path(td) / "vendor"
            fallback_table = "0 1000 linear 259:10 2048\n"
            cmds: list[list[str]] = []

            def ok_run(cmd, **kwargs):
                cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(pathlib.Path, "exists", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", side_effect=lambda _n, tbl: tbl == fallback_table),
                mock.patch.object(hmv.subprocess, "run", side_effect=ok_run),
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
            ):
                self.assertTrue(hmv.mount_vendor(sup, mp, "_b"))
            self.assertEqual([c[0] for c in cmds], ["mount"])

            # Strict mode must refuse an existing DM matching the inactive fallback slot.
            cmds.clear()
            with (
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(pathlib.Path, "exists", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", side_effect=lambda _n, tbl: tbl == fallback_table),
                mock.patch.object(hmv.subprocess, "run", side_effect=ok_run),
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_b", noexec=True, allow_slot_fallback=False))
            self.assertEqual(cmds, [])

            # Already-mounted fallback DM is accepted when fallback is allowed and refused in strict mode.
            with (
                mock.patch.object(hmv, "get_mount_entry", return_value=("/dev/dm-0", ["ro", "nosuid", "nodev", "noexec"])),
                mock.patch.object(hmv, "same_block_device", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", side_effect=lambda _n, tbl: tbl == fallback_table),
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
            ):
                self.assertTrue(hmv.mount_vendor(sup, mp, "_b"))
                self.assertFalse(hmv.mount_vendor(sup, mp, "_b", noexec=True, allow_slot_fallback=False))

            # If removing the failed active-slot DM fails, abort cleanly without attempting a second create.
            rm_fail_cmds: list[list[str]] = []

            def rm_fail_run(cmd, input=None, **kwargs):
                rm_fail_cmds.append(cmd)
                if cmd[0] == "mount":
                    return subprocess.CompletedProcess(cmd, 32, stdout="", stderr="wrong fs type")
                if cmd[:2] == ["dmsetup", "remove"]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="device busy")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with (
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=rm_fail_run),
                mock.patch.object(hmv, "build_dm_table", side_effect=lambda dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"),
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_b"))
            self.assertEqual([c[:2] for c in rm_fail_cmds], [["dmsetup", "create"], ["mount", "-o"], ["dmsetup", "remove"]])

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
                # Xperia firmware-staging path (noexec=True) MUST reject ro-only existing mounts!
                self.assertFalse(hmv.mount_vendor(sup, mp, "_a", noexec=True))

            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(
                    hmv,
                    "get_mount_entry",
                    return_value=("/dev/dm-0", ["ro", "nosuid", "nodev", "noexec", "relatime"]),
                ),
                mock.patch.object(hmv, "same_block_device", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
            ):
                self.assertTrue(hmv.mount_vendor(sup, mp, "_a", noexec=True))

    def test_noexec_mount_enforces_and_verifies_ro_nosuid_nodev_noexec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sup = self._make_two_slot_super(td, populate_b=False)
            mp = pathlib.Path(td) / "vendor"
            cmds: list[list[str]] = []

            def ok_run(cmd, **kwargs):
                cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            # Happy path: fresh mount passes -o ro,nosuid,nodev,noexec and post-mount verifies all 4 flags.
            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(
                    hmv,
                    "get_mount_entry",
                    side_effect=[None, ("/dev/dm-0", ["ro", "nosuid", "nodev", "noexec", "relatime"])],
                ),
                mock.patch.object(hmv, "same_block_device", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=ok_run),
            ):
                self.assertTrue(hmv.mount_vendor(sup, mp, "_a", noexec=True))
            mount_cmds = [c for c in cmds if c[0] == "mount"]
            self.assertEqual(mount_cmds, [["mount", "-o", "ro,nosuid,nodev,noexec", f"/dev/mapper/{hmv.DM_NAME}", str(mp)]])

            # Post-mount missing noexec fails closed, unmounts, and removes newly created DM device.
            cmds.clear()
            with (
                mock.patch.object(hmv, "build_dm_table", return_value="0 1000 linear 259:10 2048\n"),
                mock.patch.object(
                    hmv,
                    "get_mount_entry",
                    side_effect=[None, ("/dev/dm-0", ["ro", "relatime"])],
                ),
                mock.patch.object(hmv, "same_block_device", return_value=True),
                mock.patch.object(hmv, "verify_readonly_dm", return_value=True),
                mock.patch.object(pathlib.Path, "exists", return_value=False),
                mock.patch.object(hmv.subprocess, "run", side_effect=ok_run),
            ):
                self.assertFalse(hmv.mount_vendor(sup, mp, "_a", noexec=True))
            self.assertEqual([c[0] for c in cmds], ["dmsetup", "mount", "umount", "dmsetup"])

            # main() enables noexec + active-slot-only when QCOM_FIRMWARE_SUBDIR is set, and keeps Pixel ro + fallback when empty.
            for qcom_subdir, expect_qcom in (("qcom/sm8450/Sony/pdx223", True), ("", False)):
                with (
                    mock.patch.object(
                        hmv,
                        "read_config",
                        return_value={
                            "BOOT_DEVICE": "1d84000.ufshc",
                            "WIFI_MODULE": "",
                            "VENDOR_MODULES": "",
                            "QCOM_FIRMWARE_SUBDIR": qcom_subdir,
                            "QCOM_AUDIOREACH_TPLG": "",
                        },
                    ),
                    mock.patch.object(hmv, "wait_for_super_device", return_value=sup),
                    mock.patch.object(hmv, "read_slot_suffix", return_value="_a"),
                    mock.patch.object(hmv, "mount_vendor", return_value=True) as mock_mv,
                    mock.patch.object(hmv, "stage_qcom_firmware"),
                ):
                    self.assertEqual(hmv.main(["--mountpoint", str(mp), "--no-modprobe"]), 0)
                    mock_mv.assert_called_once_with(
                        sup,
                        mp,
                        "_a",
                        noexec=expect_qcom,
                        allow_slot_fallback=not expect_qcom,
                    )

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

    def test_pil_squash_elf32_and_elf64_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Build a minimal valid ELF32 .mdt with 2 program headers (b00 @ 0, b01 @ 0x100)
            hdr32 = bytearray(52 + 2 * 32)
            hdr32[0:4] = b"\x7fELF"
            hdr32[4] = 1  # ELFCLASS32
            struct.pack_into("<I", hdr32, 28, 52)  # e_phoff
            struct.pack_into("<HH", hdr32, 42, 32, 2)  # e_phentsize, e_phnum
            seg0 = bytes(hdr32)
            seg1 = b"ADSP_PAYLOAD_DATA"
            struct.pack_into("<8I", hdr32, 52, 0, 0, 0, 0, len(seg0), len(seg0), 0, 0)
            struct.pack_into("<8I", hdr32, 52 + 32, 1, 0x100, 0, 0, len(seg1), len(seg1), 5, 0)
            seg0 = bytes(hdr32)
            (root / "adsp.mdt").write_bytes(seg0)
            (root / "adsp.b00").write_bytes(seg0)
            (root / "adsp.b01").write_bytes(seg1)

            out_mbn = root / "out" / "adsp.mbn"
            sz = hmv.pil_squash(root / "adsp.mdt", out_mbn)
            self.assertEqual(sz, 0x100 + len(seg1))
            got = out_mbn.read_bytes()
            self.assertEqual(got[: len(seg0)], seg0)
            self.assertEqual(got[0x100 : 0x100 + len(seg1)], seg1)

            # ELF64 test
            hdr64 = bytearray(64 + 2 * 56)
            hdr64[0:4] = b"\x7fELF"
            hdr64[4] = 2  # ELFCLASS64
            struct.pack_into("<Q", hdr64, 32, 64)
            struct.pack_into("<HH", hdr64, 54, 56, 2)
            seg64_1 = b"ZAP64!"
            struct.pack_into("<II6Q", hdr64, 64, 0, 0, 0, 0, 0, len(hdr64), len(hdr64), 0)
            struct.pack_into("<II6Q", hdr64, 64 + 56, 1, 5, 0x200, 0, 0, len(seg64_1), len(seg64_1), 0)
            seg64_0 = bytes(hdr64)
            (root / "zap.mdt").write_bytes(seg64_0)
            (root / "zap.b00").write_bytes(seg64_0)
            (root / "zap.b01").write_bytes(seg64_1)
            out_zap = root / "out" / "zap.mbn"
            self.assertEqual(hmv.pil_squash(root / "zap.mdt", out_zap), 0x200 + len(seg64_1))
            self.assertEqual(out_zap.read_bytes()[0x200:], seg64_1)

            # Segment length mismatch fails closed
            (root / "adsp.b01").write_bytes(b"SHORT")
            with self.assertRaisesRegex(ValueError, "length"):
                hmv.pil_squash(root / "adsp.mdt", out_mbn)

            # Invalid magic fails closed
            (root / "bad.mdt").write_bytes(b"NOPE" * 20)
            with self.assertRaisesRegex(ValueError, "not a valid ELF"):
                hmv.pil_squash(root / "bad.mdt", root / "out" / "bad.mbn")

            # Hostile 64-bit offsets (both > MAX_PIL_MBN_SIZE and 2**63) fail closed without sparse blowup
            for hostile_off in (1 << 40, 1 << 63):
                h64 = bytearray(64 + 56)
                h64[0:4] = b"\x7fELF"
                h64[4] = 2
                struct.pack_into("<Q", h64, 32, 64)
                struct.pack_into("<HH", h64, 54, 56, 1)
                struct.pack_into("<II6Q", h64, 64, 1, 5, hostile_off, 0, 0, 16, 16, 0)
                (root / "hostile.mdt").write_bytes(bytes(h64))
                with self.assertRaisesRegex(ValueError, "exceeds max PIL size"):
                    hmv.pil_squash(root / "hostile.mdt", root / "out" / "hostile.mbn")

            # Overlapping segments fail closed
            ov32 = bytearray(52 + 2 * 32)
            ov32[0:4] = b"\x7fELF"
            ov32[4] = 1
            struct.pack_into("<I", ov32, 28, 52)
            struct.pack_into("<HH", ov32, 42, 32, 2)
            struct.pack_into("<8I", ov32, 52, 1, 0x100, 0, 0, 64, 64, 5, 0)
            struct.pack_into("<8I", ov32, 52 + 32, 1, 0x120, 0, 0, 64, 64, 5, 0)
            (root / "ov.mdt").write_bytes(bytes(ov32))
            with self.assertRaisesRegex(ValueError, "overlapping ELF segments"):
                hmv.pil_squash(root / "ov.mdt", root / "out" / "ov.mbn")

            # Missing .bNN segment raises FileNotFoundError and leaves no partial .tmp
            miss32 = bytearray(52 + 32)
            miss32[0:4] = b"\x7fELF"
            miss32[4] = 1
            struct.pack_into("<I", miss32, 28, 52)
            struct.pack_into("<HH", miss32, 42, 32, 1)
            struct.pack_into("<8I", miss32, 52, 1, 0, 0, 0, 16, 16, 5, 0)
            (root / "miss.mdt").write_bytes(bytes(miss32))
            with self.assertRaises(FileNotFoundError):
                hmv.pil_squash(root / "miss.mdt", root / "out" / "miss.mbn")
            self.assertFalse((root / "out" / "miss.mbn.tmp").exists())

            # Inline hash segment ((p_flags >> 24) & 7 == 2) embedded in .mdt with NO .b00/.b01
            # AND preserved ELF headers even when phdr[0].p_filesz == 0!
            hash_flags = 2 << 24
            hash_data = b"HASH_SEG_PAYLOAD_INLINE!"
            code_data = b"CODE_SEG_DATA"
            inl = bytearray(52 + 3 * 32)
            inl[0:4] = b"\x7fELF"
            inl[4] = 1
            struct.pack_into("<I", inl, 28, 52)
            struct.pack_into("<HH", inl, 42, 32, 3)
            # phdr[0]: p_filesz=0 (header only in .mdt); phdr[1]: inline hash segment @ 0x100; phdr[2]: .b02 @ 0x200
            struct.pack_into("<8I", inl, 52, 0, 0, 0, 0, 0, 0, 0, 0)
            struct.pack_into("<8I", inl, 52 + 32, 0, 0x100, 0, 0, len(hash_data), len(hash_data), hash_flags, 0)
            struct.pack_into("<8I", inl, 52 + 64, 1, 0x200, 0, 0, len(code_data), len(code_data), 5, 0)
            (root / "inline.mdt").write_bytes(bytes(inl) + hash_data)
            (root / "inline.b02").write_bytes(code_data)
            out_inl = root / "out" / "inline.mbn"
            sz_inl = hmv.pil_squash(root / "inline.mdt", out_inl)
            self.assertEqual(sz_inl, 0x200 + len(code_data))
            got_inl = out_inl.read_bytes()
            self.assertEqual(got_inl[: len(inl)], bytes(inl))
            self.assertEqual(got_inl[0x100 : 0x100 + len(hash_data)], hash_data)
            self.assertEqual(got_inl[0x200 : 0x200 + len(code_data)], code_data)

            # Separate .b01 fallback when hash segment is NOT embedded in .mdt
            (root / "sep.mdt").write_bytes(bytes(inl))
            (root / "sep.b01").write_bytes(hash_data)
            (root / "sep.b02").write_bytes(code_data)
            out_sep = root / "out" / "sep.mbn"
            self.assertEqual(hmv.pil_squash(root / "sep.mdt", out_sep), 0x200 + len(code_data))
            self.assertEqual(out_sep.read_bytes(), got_inl)

            # Same-length corrupt .b00 overlapping .mdt ELF/program headers MUST be rejected!
            corrupt_b00_hdr = bytearray(52 + 32)
            corrupt_b00_hdr[0:4] = b"\x7fELF"
            corrupt_b00_hdr[4] = 1
            struct.pack_into("<I", corrupt_b00_hdr, 28, 52)
            struct.pack_into("<HH", corrupt_b00_hdr, 42, 32, 1)
            struct.pack_into("<8I", corrupt_b00_hdr, 52, 0, 0, 0, 0, len(corrupt_b00_hdr), len(corrupt_b00_hdr), 0, 0)
            (root / "conflict.mdt").write_bytes(bytes(corrupt_b00_hdr))
            (root / "conflict.b00").write_bytes(b"X" * len(corrupt_b00_hdr))
            with self.assertRaisesRegex(ValueError, "conflicts with ELF/program headers"):
                hmv.pil_squash(root / "conflict.mdt", root / "out" / "conflict.mbn")

    def test_stage_qcom_firmware_links_and_squashes_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_mnt = root / "vendor"
            modem_mnt = root / "mnt" / "modem"
            bt_mnt = root / "mnt" / "bluetooth"
            updates = root / "updates"
            (vendor_mnt / "firmware").mkdir(parents=True)
            (vendor_mnt / "etc" / "wifi").mkdir(parents=True)
            (modem_mnt / "image").mkdir(parents=True)
            (bt_mnt / "image").mkdir(parents=True)

            # Create minimal adsp.mdt + b00
            hdr32 = bytearray(52 + 32)
            hdr32[0:4] = b"\x7fELF"
            hdr32[4] = 1
            struct.pack_into("<I", hdr32, 28, 52)
            struct.pack_into("<HH", hdr32, 42, 32, 1)
            struct.pack_into("<8I", hdr32, 52, 0, 0, 0, 0, len(hdr32), len(hdr32), 0, 0)
            (modem_mnt / "image" / "adsp.mdt").write_bytes(bytes(hdr32))
            (modem_mnt / "image" / "adsp.b00").write_bytes(bytes(hdr32))
            (modem_mnt / "image" / "modem.mdt").write_bytes(bytes(hdr32))
            (modem_mnt / "image" / "modem.b00").write_bytes(bytes(hdr32))
            (modem_mnt / "image" / "adspr.jsn").write_text('{"pd":"adsp"}', encoding="utf-8")

            # Build a minimal valid board-2.bin container with the WCN6855 hw2.1 reference BDF
            def _tlv(ie_id: int, val: bytes) -> bytes:
                pad = (-len(val)) & 3
                return struct.pack("<II", ie_id, len(val)) + val + (b"\x00" * pad)

            fw_root = root / "lib_firmware"
            (fw_root / "ath11k" / "WCN6855" / "hw2.1").mkdir(parents=True)
            name_bytes = hmv.ATH11K_WCN6855_FALLBACK_BDF_NAME.encode("ascii") + b"\x00"
            bdf_payload = b"\x7fELF_TEST_WCN6855_BDF"
            board_ie = _tlv(hmv.ATH11K_BD_IE_BOARD_NAME, name_bytes) + _tlv(hmv.ATH11K_BD_IE_BOARD_DATA, bdf_payload)
            magic = hmv.ATH11K_BOARD_MAGIC
            magic_padded = magic + b"\x00" * ((-len(magic)) & 3)
            (fw_root / "ath11k" / "WCN6855" / "hw2.1" / "board-2.bin").write_bytes(
                magic_padded + _tlv(hmv.ATH11K_BD_IE_BOARD, board_ie)
            )

            # Vendor GPU + Wi-Fi board_id marker (use bdwlan.ee1 to ensure ".e" prefix is stripped, not lstrip!)
            (vendor_mnt / "firmware" / "a730_zap.mbn").write_bytes(b"ZAP")
            (vendor_mnt / "firmware" / "a730_sqe.fw").write_bytes(b"SQE")
            (vendor_mnt / "firmware" / "gmu_gen70000.bin").write_bytes(b"GMU")
            (vendor_mnt / "firmware" / "L-cs35l41-dsp1-spk-prot.wmfw").write_bytes(b"CS35L")
            (vendor_mnt / "firmware" / "bdwlan.ee1").write_bytes(b"BDFE1")
            (bt_mnt / "image" / "hpbtfw21.tlv").write_bytes(b"BTTLV")
            (bt_mnt / "image" / "hpnv21.be1").write_bytes(b"BTNVE1")
            (bt_mnt / "image" / "hpnv21.bin").write_bytes(b"BTNV")

            # Seed stale symlinks (from older builds) to verify replacement/cleanup
            stale_dir = updates / "ath11k" / "WCN6855" / "hw2.1"
            stale_dir.mkdir(parents=True)
            (stale_dir / "board.bin").symlink_to(vendor_mnt / "firmware" / "bdwlan.ee1")
            (stale_dir / "regdb.bin").symlink_to(vendor_mnt / "etc" / "wifi" / "regdb.bin")

            def fake_mount_part(part_base: str, _bdev: str, _sfx, _mp: pathlib.Path) -> pathlib.Path | None:
                return modem_mnt if part_base == "modem" else bt_mnt

            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=fake_mount_part):
                # Unsafe traversal subdir must be ignored cleanly
                bad_updates = root / "bad_updates"
                hmv.stage_qcom_firmware(
                    subdir="../etc",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=bad_updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
                self.assertFalse(bad_updates.exists())

                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            nagara = updates / "qcom/sm8450/Sony/nagara"
            self.assertTrue((nagara / "adsp.mbn").is_file())
            self.assertTrue((nagara / "modem.mbn").is_file())
            self.assertEqual((nagara / "adspr.jsn").read_text(encoding="utf-8"), '{"pd":"adsp"}')
            self.assertEqual((nagara / "adspr.jsn").stat().st_mode & 0o777, 0o644)

            # Same-slot factory update that preserves exact file length AND mtime_ns MUST invalidate SHA-256 cache!
            jsn_src = modem_mnt / "image" / "adspr.jsn"
            orig_st = jsn_src.stat()
            updated_jsn = '{"pd":"ADSP"}'  # Exact same byte length (13 bytes)
            self.assertEqual(len(updated_jsn), len('{"pd":"adsp"}'))
            jsn_src.write_text(updated_jsn, encoding="utf-8")
            os.utime(jsn_src, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=fake_mount_part):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual((nagara / "adspr.jsn").read_text(encoding="utf-8"), updated_jsn)
            self.assertEqual((nagara / "a730_zap.mbn").resolve(), (vendor_mnt / "firmware" / "a730_zap.mbn").resolve())
            self.assertEqual((updates / "qcom/a730_sqe.fw").resolve(), (vendor_mnt / "firmware" / "a730_sqe.fw").resolve())
            self.assertEqual(
                (updates / "cirrus/L-cs35l41-dsp1-spk-prot.wmfw").resolve(),
                (vendor_mnt / "firmware" / "L-cs35l41-dsp1-spk-prot.wmfw").resolve(),
            )
            extracted_bdf = updates / "ath11k/WCN6855/hw2.1/board.bin"
            self.assertFalse(extracted_bdf.is_symlink())
            self.assertEqual(extracted_bdf.read_bytes(), bdf_payload)
            self.assertFalse((updates / "ath11k/WCN6855/hw2.1/regdb.bin").exists())
            self.assertEqual(
                (updates / "qca/wcnhpnv21.be1").resolve(),
                (bt_mnt / "image" / "hpnv21.be1").resolve(),
            )

            # Best-effort symlink guard: existing real directory at symlink target must not crash staging
            dir_clash = updates / "qcom" / "a730_sqe.fw"
            dir_clash.unlink()
            dir_clash.mkdir()
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=fake_mount_part):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertTrue(dir_clash.is_dir())

    def test_extract_ath11k_bdf_rejects_bad_magic_and_missing_entry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bad = root / "bad.bin"
            bad.write_bytes(b"NOT-A-BOARD-FILE")
            with self.assertRaisesRegex(ValueError, "invalid ath11k board-2.bin magic"):
                hmv.extract_ath11k_bdf(bad, "bus=pci", root / "out.bin")

            magic = hmv.ATH11K_BOARD_MAGIC
            empty = root / "empty.bin"
            empty.write_bytes(magic + b"\x00" * ((-len(magic)) & 3))
            with self.assertRaisesRegex(ValueError, "has no BDF entry"):
                hmv.extract_ath11k_bdf(empty, "bus=pci,missing", root / "out.bin")

    def test_mount_readonly_part_active_slot_only_and_strict_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mp = pathlib.Path(td) / "modem"
            cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            # Missing active slot modem_a must NOT fall back to modem_b
            with mock.patch.object(hmv, "find_unique_part_block_device", return_value=None) as find_mock:
                self.assertIsNone(hmv._mount_readonly_part("modem", "1d84000.ufshc", "_a", mp))
            find_mock.assert_called_once_with("modem_a", boot_device="1d84000.ufshc")

            # Existing mount with mismatched backing device must be refused
            with (
                mock.patch.object(hmv, "find_unique_part_block_device", return_value=pathlib.Path("/dev/sda65")),
                mock.patch.object(hmv, "get_mount_entry", return_value=("/dev/sda99", ["ro", "nosuid", "nodev", "noexec"])),
                mock.patch.object(hmv, "same_block_device", return_value=False),
                mock.patch.object(hmv, "_is_block_device_ro", return_value=True),
            ):
                self.assertIsNone(hmv._mount_readonly_part("modem", "1d84000.ufshc", "_a", mp))

            # Existing mount missing nosuid/nodev/noexec OR block-level ro=1 must be refused
            with (
                mock.patch.object(hmv, "find_unique_part_block_device", return_value=pathlib.Path("/dev/sda65")),
                mock.patch.object(hmv, "get_mount_entry", return_value=("/dev/sda65", ["ro"])),
                mock.patch.object(hmv, "same_block_device", return_value=True),
                mock.patch.object(hmv, "_is_block_device_ro", return_value=True),
            ):
                self.assertIsNone(hmv._mount_readonly_part("modem", "1d84000.ufshc", "_a", mp))
            with (
                mock.patch.object(hmv, "find_unique_part_block_device", return_value=pathlib.Path("/dev/sda65")),
                mock.patch.object(hmv, "get_mount_entry", return_value=("/dev/sda65", ["ro", "nosuid", "nodev", "noexec"])),
                mock.patch.object(hmv, "same_block_device", return_value=True),
                mock.patch.object(hmv, "_is_block_device_ro", return_value=False),
            ):
                self.assertIsNone(hmv._mount_readonly_part("modem", "1d84000.ufshc", "_a", mp))

            # Fresh mount fails closed if blockdev --setro fails or sysfs ro stays 0
            with (
                mock.patch.object(hmv, "find_unique_part_block_device", return_value=pathlib.Path("/dev/sda65")),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "_is_block_device_ro", return_value=False),
                mock.patch.object(hmv.shutil, "which", return_value="/sbin/blockdev"),
                mock.patch.object(hmv.subprocess, "run", return_value=subprocess.CompletedProcess(["blockdev"], 1, "", "denied")),
            ):
                self.assertIsNone(hmv._mount_readonly_part("modem", "1d84000.ufshc", "_a", mp))

            # Clean mount uses blockdev --setro + verified sysfs ro=1 + strict ro,nosuid,nodev,noexec,fmask=0333,dmask=0222
            ro_states = iter([False, True])
            with (
                mock.patch.object(hmv, "find_unique_part_block_device", return_value=pathlib.Path("/dev/sda65")),
                mock.patch.object(hmv, "get_mount_entry", return_value=None),
                mock.patch.object(hmv, "_is_block_device_ro", side_effect=lambda _d: next(ro_states)),
                mock.patch.object(hmv.shutil, "which", return_value="/sbin/blockdev"),
                mock.patch.object(hmv.subprocess, "run", side_effect=fake_run),
            ):
                self.assertEqual(hmv._mount_readonly_part("modem", "1d84000.ufshc", "_a", mp), mp)
            self.assertEqual(cmds[0], ["/sbin/blockdev", "--setro", "/dev/sda65"])
            self.assertEqual(cmds[1][:5], ["mount", "-t", "vfat", "-o", "ro,nosuid,nodev,noexec,fmask=0333,dmask=0222"])

    def test_configure_qcom_bt_addr_uses_unique_seed_and_skips_when_missing(self) -> None:
        calls: list[tuple[int, int, bytes]] = []
        fake_sock = mock.MagicMock()

        def fake_cmd(_sock, opcode: int, index: int, payload: bytes = b"") -> tuple[int, bytes]:
            calls.append((opcode, index, payload))
            if opcode == hmv.MGMT_OP_READ_INDEX_LIST:
                return 0, struct.pack("<H", 0)
            if opcode == hmv.MGMT_OP_READ_UNCONF_INDEX_LIST:
                return 0, struct.pack("<HH", 1, 0)
            if opcode == hmv.MGMT_OP_SET_PUBLIC_ADDRESS:
                return 0, b""
            raise AssertionError(f"unexpected opcode 0x{opcode:04x}")

        with (
            mock.patch.object(pathlib.Path, "exists", return_value=True),
            mock.patch.object(hmv, "_open_bt_mgmt_socket", return_value=fake_sock),
            mock.patch.object(hmv, "_bt_mgmt_cmd", side_effect=fake_cmd),
            mock.patch.object(hmv, "_read_bt_addr_seed", return_value="PDX223TEST01"),
        ):
            hmv.configure_qcom_bt_addr()
        self.assertEqual([c[0] for c in calls], [
            hmv.MGMT_OP_READ_INDEX_LIST,
            hmv.MGMT_OP_READ_UNCONF_INDEX_LIST,
            hmv.MGMT_OP_SET_PUBLIC_ADDRESS,
        ])
        bdaddr_le = calls[2][2]
        self.assertEqual(len(bdaddr_le), 6)
        # Most-significant octet (last byte in LE bdaddr_t) must be locally administered, unicast.
        self.assertEqual(bdaddr_le[-1] & 0x03, 0x02)
        fake_sock.close.assert_called()

        # Already-configured hci0 -> skips SET_PUBLIC_ADDRESS
        calls.clear()

        def fake_configured(_sock, opcode: int, index: int, payload: bytes = b"") -> tuple[int, bytes]:
            calls.append((opcode, index, payload))
            return 0, struct.pack("<HH", 1, 0)

        with (
            mock.patch.object(pathlib.Path, "exists", return_value=True),
            mock.patch.object(hmv, "_open_bt_mgmt_socket", return_value=fake_sock),
            mock.patch.object(hmv, "_bt_mgmt_cmd", side_effect=fake_configured),
        ):
            hmv.configure_qcom_bt_addr()
        self.assertEqual([c[0] for c in calls], [hmv.MGMT_OP_READ_INDEX_LIST])

        # Timeout on MGMT socket must not crash mount-vendor
        with (
            mock.patch.object(pathlib.Path, "exists", return_value=True),
            mock.patch.object(hmv, "_open_bt_mgmt_socket", return_value=fake_sock),
            mock.patch.object(hmv, "_bt_mgmt_cmd", side_effect=TimeoutError("timed out")),
        ):
            hmv.configure_qcom_bt_addr()

        # No unique seed -> refuses to assign a shared default MAC
        calls.clear()
        with (
            mock.patch.object(pathlib.Path, "exists", return_value=True),
            mock.patch.object(hmv, "_open_bt_mgmt_socket", return_value=fake_sock),
            mock.patch.object(hmv, "_bt_mgmt_cmd", side_effect=fake_cmd),
            mock.patch.object(hmv, "_read_bt_addr_seed", return_value=None),
        ):
            hmv.configure_qcom_bt_addr()
        self.assertEqual([c[0] for c in calls], [hmv.MGMT_OP_READ_INDEX_LIST, hmv.MGMT_OP_READ_UNCONF_INDEX_LIST])

    def test_configure_qcom_wifi_mac_writes_deterministic_laa_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            link_dir = pathlib.Path(td) / "network"
            out1 = hmv.configure_qcom_wifi_mac(link_dir=link_dir, seed="test-machine-id-1234", reload_udev=False)
            self.assertIsNotNone(out1)
            assert out1 is not None
            self.assertEqual(out1.name, "05-qcom-wifi-wlan0.link")
            text1 = out1.read_text(encoding="utf-8")
            self.assertIn("Driver=ath10k_snoc", text1)
            self.assertIn("Name=wlan0", text1)
            mac_line = [ln for ln in text1.splitlines() if ln.startswith("MACAddress=")][0]
            mac = mac_line.split("=", 1)[1]
            octets = [int(x, 16) for x in mac.split(":")]
            self.assertEqual(len(octets), 6)
            # Locally administered, unicast (bit 1 = 1, bit 0 = 0)
            self.assertEqual(octets[0] & 0x03, 0x02)

            # Idempotent on same seed, different on different seed
            out2 = hmv.configure_qcom_wifi_mac(link_dir=link_dir, seed="test-machine-id-1234", reload_udev=False)
            self.assertEqual(out2.read_text(encoding="utf-8"), text1)
            out3 = hmv.configure_qcom_wifi_mac(link_dir=link_dir, seed="different-machine-id", reload_udev=False)
            self.assertNotEqual(out3.read_text(encoding="utf-8"), text1)

            # Missing seed skips without writing
            empty_dir = pathlib.Path(td) / "empty"
            with mock.patch.object(hmv, "_read_bt_addr_seed", return_value=None):
                self.assertIsNone(hmv.configure_qcom_wifi_mac(link_dir=empty_dir, reload_udev=False))
            self.assertFalse((empty_dir / "05-qcom-wifi-wlan0.link").exists())

    def test_stage_qcom_firmware_audioreach_tplg_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_mnt = root / "vendor"
            vendor_mnt.mkdir()
            fw_root = root / "lib_firmware"
            fallback = fw_root / "qcom/sm8550/SM8550-HDK-tplg.bin"
            fallback.parent.mkdir(parents=True)
            fallback.write_bytes(b"TPLG-HDK")
            updates = root / "updates"

            with mock.patch.object(hmv, "_mount_readonly_part", return_value=None):
                # Traversal and malformed specs must be ignored safely
                for bad in ("../evil.bin=qcom/sm8550/SM8550-HDK-tplg.bin", "no-equals-sign", "qcom/./a.bin=qcom/b.bin"):
                    hmv.stage_qcom_firmware(
                        subdir="qcom/sm8450/Sony/nagara",
                        vendor_mount=vendor_mnt,
                        boot_device="1d84000.ufshc",
                        preferred_suffix="_a",
                        audioreach_tplg=bad,
                        updates_root=updates,
                        mount_base=root / "mnt",
                        firmware_root=fw_root,
                    )
                self.assertFalse((updates / "evil.bin").exists())

                # Fallback link created when native topology is absent
                spec = "qcom/sm8450/Sony-Xperia-1-IV-tplg.bin=qcom/sm8550/SM8550-HDK-tplg.bin"
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    audioreach_tplg=spec,
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
                linked = updates / "qcom/sm8450/Sony-Xperia-1-IV-tplg.bin"
                self.assertTrue(linked.is_symlink())
                self.assertEqual(linked.resolve(), fallback.resolve())

                # Compressed native topology (.xz or .zst) also removes managed fallback symlink in the SAME updates dir!
                for ext in (".xz", ".zst"):
                    native_comp = fw_root / f"qcom/sm8450/Sony-Xperia-1-IV-tplg.bin{ext}"
                    native_comp.parent.mkdir(parents=True, exist_ok=True)
                    native_comp.write_bytes(b"TPLG-NATIVE-COMP")
                    hmv.stage_qcom_firmware(
                        subdir="qcom/sm8450/Sony/nagara",
                        vendor_mount=vendor_mnt,
                        boot_device="1d84000.ufshc",
                        preferred_suffix="_a",
                        audioreach_tplg=spec,
                        updates_root=updates,
                        mount_base=root / "mnt",
                        firmware_root=fw_root,
                    )
                    self.assertFalse(linked.exists() or linked.is_symlink())
                    native_comp.unlink()
                    # Re-stage fallback for next check
                    hmv.stage_qcom_firmware(
                        subdir="qcom/sm8450/Sony/nagara",
                        vendor_mount=vendor_mnt,
                        boot_device="1d84000.ufshc",
                        preferred_suffix="_a",
                        audioreach_tplg=spec,
                        updates_root=updates,
                        mount_base=root / "mnt",
                        firmware_root=fw_root,
                    )
                    self.assertTrue(linked.is_symlink())

                # Existing user regular file under /lib/firmware/updates MUST be preserved (not overwritten by fallback)!
                updates_user = root / "updates_user"
                user_tplg = updates_user / "qcom/sm8450/Sony-Xperia-1-IV-tplg.bin"
                user_tplg.parent.mkdir(parents=True)
                user_tplg.write_bytes(b"USER-CUSTOM-TPLG")
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    audioreach_tplg=spec,
                    updates_root=updates_user,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
                self.assertFalse(user_tplg.is_symlink())
                self.assertEqual(user_tplg.read_bytes(), b"USER-CUSTOM-TPLG")

                # Adding a compressed user override (.xz / .zst) AFTER fallback symlink was staged MUST
                # remove the uncompressed managed fallback symlink so Linux loads the user's compressed override!
                for ext in (".xz", ".zst"):
                    self.assertTrue(linked.is_symlink())
                    user_comp = updates / f"qcom/sm8450/Sony-Xperia-1-IV-tplg.bin{ext}"
                    user_comp.write_bytes(b"USER-COMPRESSED-TPLG")
                    hmv.stage_qcom_firmware(
                        subdir="qcom/sm8450/Sony/nagara",
                        vendor_mount=vendor_mnt,
                        boot_device="1d84000.ufshc",
                        preferred_suffix="_a",
                        audioreach_tplg=spec,
                        updates_root=updates,
                        mount_base=root / "mnt",
                        firmware_root=fw_root,
                    )
                    self.assertFalse(linked.exists() or linked.is_symlink())
                    self.assertEqual(user_comp.read_bytes(), b"USER-COMPRESSED-TPLG")
                    user_comp.unlink()
                    # Re-stage fallback for subsequent check
                    hmv.stage_qcom_firmware(
                        subdir="qcom/sm8450/Sony/nagara",
                        vendor_mount=vendor_mnt,
                        boot_device="1d84000.ufshc",
                        preferred_suffix="_a",
                        audioreach_tplg=spec,
                        updates_root=updates,
                        mount_base=root / "mnt",
                        firmware_root=fw_root,
                    )
                    self.assertTrue(linked.is_symlink())

                # Native topology takes precedence AND removes previously staged fallback symlink in the SAME updates dir,
                # while leaving the user's custom regular file in updates_user untouched!
                native = fw_root / "qcom/sm8450/Sony-Xperia-1-IV-tplg.bin"
                native.parent.mkdir(parents=True, exist_ok=True)
                native.write_bytes(b"TPLG-NATIVE")
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    audioreach_tplg=spec,
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
                self.assertFalse(linked.exists() or linked.is_symlink())
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    audioreach_tplg=spec,
                    updates_root=updates_user,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
                self.assertEqual(user_tplg.read_bytes(), b"USER-CUSTOM-TPLG")

                # Also stays absent on a fresh updates directory when native already exists
                updates2 = root / "updates2"
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    audioreach_tplg=spec,
                    updates_root=updates2,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
                self.assertFalse((updates2 / "qcom/sm8450/Sony-Xperia-1-IV-tplg.bin").exists())

    def test_stage_qcom_firmware_invalidates_slot_switch_and_rejects_escaping_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            outside = root / "outside_secret.bin"
            outside.write_bytes(b"SECRET")
            vendor_mnt = root / "vendor"
            (vendor_mnt / "firmware").mkdir(parents=True)
            # Symlink escaping /vendor must be ignored
            (vendor_mnt / "firmware" / "a730_sqe.fw").symlink_to(outside)

            modem_a = root / "modem_a"
            modem_b = root / "modem_b"
            (modem_a / "image").mkdir(parents=True)
            (modem_b / "image").mkdir(parents=True)

            def _write_elf(d: pathlib.Path, name: str, tag: bytes) -> None:
                hdr = bytearray(84)
                hdr[0:4] = b"\x7fELF"
                hdr[4] = 1
                struct.pack_into("<I", hdr, 28, 52)
                struct.pack_into("<HH", hdr, 42, 32, 1)
                struct.pack_into("<8I", hdr, 52, 0, 0, 0, 0, len(hdr), len(hdr), 0, 0)
                hdr[80:84] = tag
                (d / f"{name}.mdt").write_bytes(bytes(hdr))
                (d / f"{name}.b00").write_bytes(bytes(hdr))

            _write_elf(modem_a / "image", "adsp", b"SLTA")
            _write_elf(modem_a / "image", "slpi", b"SLTA")
            (modem_a / "image" / "adspr.jsn").write_text('{"s":"A"}', encoding="utf-8")

            # Slot B has older mtime, different same-size JSON, and no slpi.mdt
            _write_elf(modem_b / "image", "adsp", b"SLTB")
            (modem_b / "image" / "adspr.jsn").write_text('{"s":"B"}', encoding="utf-8")
            os.utime(modem_b / "image" / "adsp.mdt", (1000000, 1000000))

            updates = root / "updates"
            fw_root = root / "fw"
            fw_root.mkdir()

            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_a if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            nagara = updates / "qcom/sm8450/Sony/nagara"
            self.assertFalse((updates / "qcom/a730_sqe.fw").exists())
            self.assertEqual((nagara / "adsp.mbn").read_bytes()[80:84], b"SLTA")
            self.assertTrue((nagara / "slpi.mbn").is_file())
            self.assertEqual((nagara / "adspr.jsn").read_text(encoding="utf-8"), '{"s":"A"}')

            # Switch to slot _b -> stale slot _a slpi.mbn removed, adsp.mbn + same-size adspr.jsn replaced!
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            self.assertEqual((nagara / "adsp.mbn").read_bytes()[80:84], b"SLTB")
            self.assertFalse((nagara / "slpi.mbn").exists())
            self.assertEqual((nagara / "adspr.jsn").read_text(encoding="utf-8"), '{"s":"B"}')

            # A -> B (partial failure on modem.mbn after staging B's adsp.mbn) -> A:
            # old A stamp MUST be invalidated before mutating files so switching back to A
            # never reuses B's partially-staged adsp.mbn!
            _write_elf(modem_a / "image", "modem", b"SLTA")
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_a if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual((nagara / "adsp.mbn").read_bytes()[80:84], b"SLTA")
            self.assertTrue((nagara / ".headless-stage-stamp.json").is_file())

            # Corrupt modem.mdt on slot B so slot B stages adsp.mbn (SLTB) then fails on modem.mbn!
            (modem_b / "image" / "modem.mdt").write_bytes(b"CORRUPT_ELF")
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual((nagara / "adsp.mbn").read_bytes()[80:84], b"SLTB")
            self.assertFalse((nagara / ".headless-stage-stamp.json").exists())

            # Switch back to slot A -> MUST re-stage A's adsp.mbn (NOT reuse B's adsp.mbn via stale A stamp!)
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_a if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual((nagara / "adsp.mbn").read_bytes()[80:84], b"SLTA")
            self.assertEqual((nagara / "modem.mbn").read_bytes()[80:84], b"SLTA")
            self.assertTrue((nagara / ".headless-stage-stamp.json").is_file())

    def test_reprobe_deferred_usb_phy_binds_unbound_only_and_never_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sysfs = pathlib.Path(td) / "sys"
            plat = sysfs / "bus" / "platform"
            devs = plat / "devices"
            devs.mkdir(parents=True)
            drivers_probe = plat / "drivers_probe"
            drivers_probe.write_text("", encoding="utf-8")

            # Unbound Tensor G5 usb_phy device (no `driver` symlink) -> must be probed.
            unbound_phy = devs / "c450000.usb_phy"
            unbound_phy.mkdir()

            # Already-bound usb_phy device (`driver` present) -> must be skipped.
            bound_phy = devs / "11110000.usb_phy"
            bound_phy.mkdir()
            (bound_phy / "driver").mkdir()

            # Unrelated unbound platform device -> must be skipped.
            other_dev = devs / "3c400000.ufs"
            other_dev.mkdir()

            probed = hmv.reprobe_deferred_usb_phy(sysfs_root=sysfs)
            self.assertEqual(probed, ["c450000.usb_phy"])
            self.assertEqual(drivers_probe.read_text(encoding="utf-8").strip(), "c450000.usb_phy")

            # Write failure (e.g. ENODEV) must be non-fatal and return [].
            with mock.patch.object(pathlib.Path, "open", side_effect=OSError(errno.ENODEV, "no driver")):
                self.assertEqual(hmv.reprobe_deferred_usb_phy(sysfs_root=sysfs), [])

            # Missing drivers_probe or missing sysfs tree must silently no-op without creating files.
            drivers_probe.unlink()
            self.assertEqual(hmv.reprobe_deferred_usb_phy(sysfs_root=sysfs), [])
            self.assertFalse(drivers_probe.exists())
            self.assertEqual(hmv.reprobe_deferred_usb_phy(sysfs_root=pathlib.Path(td) / "missing"), [])

        # main() invokes reprobe_deferred_usb_phy() after mounting /vendor and loading VENDOR_MODULES.
        order: list[str] = []
        with (
            mock.patch.object(hmv, "read_config", return_value={"BOOT_DEVICE": "3c400000.ufs", "WIFI_MODULE": "", "VENDOR_MODULES": "bcmdhd4390"}),
            mock.patch.object(hmv, "wait_for_super_device", return_value=pathlib.Path("/dev/sda1")),
            mock.patch.object(hmv, "read_slot_suffix", return_value="_b"),
            mock.patch.object(hmv, "mount_vendor", side_effect=lambda *_a, **_kw: (order.append("mount"), True)[1]),
            mock.patch.object(
                hmv.subprocess,
                "run",
                side_effect=lambda cmd, **_kw: (order.append(f"modprobe:{cmd[1]}"), subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""))[1],
            ),
            mock.patch.object(hmv, "reprobe_deferred_usb_phy", side_effect=lambda: (order.append("reprobe"), ["c450000.usb_phy"])[1]),
        ):
            self.assertEqual(hmv.main(["--wait-seconds", "0"]), 0)
        self.assertEqual(order, ["mount", "modprobe:bcmdhd4390", "reprobe"])

    def test_reprobe_deferred_stmvl53l1_verifies_driver_link_and_retries_delayed_bind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sysfs = pathlib.Path(td) / "sys"
            i2c_devs = sysfs / "bus" / "i2c" / "devices"
            i2c_devs.mkdir(parents=True)
            drv_dir = sysfs / "bus" / "i2c" / "drivers" / "stmvl53l1"
            drv_dir.mkdir(parents=True)
            bind_path = drv_dir / "bind"
            bind_path.write_text("", encoding="utf-8")

            # Unbound stmvl53l1 device (1-0029) -> must be rebound.
            dev_unbound = i2c_devs / "1-0029"
            dev_unbound.mkdir()
            (dev_unbound / "name").write_text("stmvl53l1\n", encoding="utf-8")

            # Already-bound stmvl53l1 device (2-0029) -> must be skipped.
            dev_bound = i2c_devs / "2-0029"
            dev_bound.mkdir()
            (dev_bound / "name").write_text("stmvl53l1\n", encoding="utf-8")
            (dev_bound / "driver").symlink_to(drv_dir)

            # Unrelated unbound I2C device -> must be ignored.
            dev_other = i2c_devs / "7-0075"
            dev_other.mkdir()
            (dev_other / "name").write_text("slg51000\n", encoding="utf-8")

            # 1. A bind write that does NOT create dev/driver must NOT falsely report success.
            self.assertEqual(
                hmv.reprobe_deferred_stmvl53l1(sysfs_root=sysfs, wait_seconds=0.0, poll_interval=0.01),
                [],
            )

            # 1b. A bind write that leaves a dangling symlink, wrong-driver symlink, or regular file
            #     at dev/driver must NOT be treated as a successful stmvl53l1 rebind!
            other_drv = sysfs / "bus" / "i2c" / "drivers" / "other_driver"
            other_drv.mkdir(parents=True)
            orig_open = pathlib.Path.open
            for mode in ("dangling", "wrong_drv", "regular_file"):
                drv_entry = dev_unbound / "driver"
                if drv_entry.is_symlink() or drv_entry.exists():
                    drv_entry.unlink()

                class _BadBindWriter:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_exc):
                        return False

                    def write(self, data: str) -> int:
                        target = i2c_devs / data.strip() / "driver"
                        if not target.is_symlink() and not target.exists():
                            if mode == "dangling":
                                target.symlink_to(sysfs / "bus" / "i2c" / "drivers" / "nonexistent")
                            elif mode == "wrong_drv":
                                target.symlink_to(other_drv)
                            else:
                                target.write_text("not a symlink", encoding="utf-8")
                        return len(data)

                def _bad_open(self_path: pathlib.Path, *args, **kwargs):
                    if self_path == bind_path:
                        return _BadBindWriter()
                    return orig_open(self_path, *args, **kwargs)

                with mock.patch.object(pathlib.Path, "open", _bad_open):
                    self.assertEqual(
                        hmv.reprobe_deferred_stmvl53l1(sysfs_root=sysfs, wait_seconds=0.0, poll_interval=0.01),
                        [],
                        f"expected negative result for mode={mode}",
                    )
                if drv_entry.is_symlink() or drv_entry.exists():
                    drv_entry.unlink()

            # 2. Delayed-bind test: attempts 1 & 2 fail with ENXIO (regulator not yet ready),
            #    attempt 3 binds and creates the driver symlink -> succeeds within deadline!
            attempts = {"count": 0, "written": []}

            class _FakeBindWriter:
                def __enter__(self):
                    return self

                def __exit__(self, *_exc):
                    return False

                def write(self, data: str) -> int:
                    dev_id = data.strip()
                    attempts["count"] += 1
                    attempts["written"].append(dev_id)
                    if attempts["count"] < 3:
                        raise OSError(errno.ENXIO, "vio regulator not ready")
                    (i2c_devs / dev_id / "driver").symlink_to(drv_dir)
                    return len(data)

            def _patched_open(self_path: pathlib.Path, *args, **kwargs):
                if self_path == bind_path:
                    return _FakeBindWriter()
                return orig_open(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "open", _patched_open):
                rebound = hmv.reprobe_deferred_stmvl53l1(sysfs_root=sysfs, wait_seconds=0.5, poll_interval=0.01)
            self.assertEqual(rebound, ["1-0029"])
            self.assertEqual(attempts["written"], ["1-0029", "1-0029", "1-0029"])
            self.assertTrue((dev_unbound / "driver").is_symlink())

            # 3. Calling again once 1-0029 is bound must be an immediate no-op.
            self.assertEqual(
                hmv.reprobe_deferred_stmvl53l1(sysfs_root=sysfs, wait_seconds=0.5, poll_interval=0.01),
                [],
            )

            # 4. Persistent ENXIO on an unbound device must be non-fatal and return [].
            (dev_unbound / "driver").unlink()
            with mock.patch.object(pathlib.Path, "open", side_effect=OSError(errno.ENXIO, "no ack")):
                self.assertEqual(
                    hmv.reprobe_deferred_stmvl53l1(sysfs_root=sysfs, wait_seconds=0.0, poll_interval=0.01),
                    [],
                )

            # 5. Missing bind file silently no-ops.
            bind_path.unlink()
            self.assertEqual(
                hmv.reprobe_deferred_stmvl53l1(sysfs_root=sysfs, wait_seconds=0.0, poll_interval=0.01),
                [],
            )

    def test_ttygs0_getty_does_not_reset_tty_under_console_lock(self) -> None:
        dropin = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system"
            / "serial-getty@ttyGS0.service.d" / "10-no-tty-reset.conf"
        )
        raw = dropin.read_bytes()
        self.assertNotIn(b"\r", raw, "CRLF detected in 10-no-tty-reset.conf")
        self.assertIn("[Service]\nTTYReset=no\n", raw.decode("utf-8"))

    def test_usb_role_service_orders_after_mount_vendor(self) -> None:
        unit_path = REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system" / "usb-role.service"
        raw = unit_path.read_bytes()
        self.assertNotIn(b"\r", raw, "CRLF detected in usb-role.service")
        text = raw.decode("utf-8")
        self.assertIn("After=sys-kernel-config.mount mount-vendor.service", text)
        self.assertLess(text.index("After=sys-kernel-config.mount mount-vendor.service"), text.index("[Service]"))

    def test_stage_qcom_firmware_squashes_ipa_fws_and_mirrors_tqftpserv_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_mnt = root / "vendor"
            (vendor_mnt / "firmware").mkdir(parents=True)

            modem_a = root / "modem_a"
            modem_b = root / "modem_b"
            (modem_a / "image" / "modem_pr" / "mcfg").mkdir(parents=True)
            (modem_a / "image" / "nvconfig").mkdir(parents=True)
            (modem_a / "image" / "waipio").mkdir(parents=True)
            (modem_a / "image" / "modem_pr" / "mcfg" / "mcfg_sw.mbn").write_bytes(b"MCFG-A")
            (modem_a / "image" / "Data.msc").write_bytes(b"DATA-A")
            (modem_a / "image" / "modemr.jsn").write_text('{"sr_domain":{"domain":"modem"}}', encoding="utf-8")

            # Slot B has an escaping symlink for nvconfig (must be rejected) and no Data.msc
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()
            (modem_b / "image" / "modem_pr").mkdir(parents=True)
            (modem_b / "image" / "nvconfig").symlink_to(outside_dir)
            (modem_b / "image" / "modemr.jsn").write_text('{"sr_domain":{"domain":"modem_b"}}', encoding="utf-8")

            def _write_elf(d: pathlib.Path, name: str, tag: bytes) -> None:
                hdr = bytearray(84)
                hdr[0:4] = b"\x7fELF"
                hdr[4] = 1
                struct.pack_into("<I", hdr, 28, 52)
                struct.pack_into("<HH", hdr, 42, 32, 1)
                struct.pack_into("<8I", hdr, 52, 0, 0, 0, 0, len(hdr), len(hdr), 0, 0)
                hdr[80:84] = tag
                (d / f"{name}.mdt").write_bytes(bytes(hdr))
                (d / f"{name}.b00").write_bytes(bytes(hdr))

            _write_elf(modem_a / "image", "ipa_fws", b"IPAA")
            _write_elf(modem_b / "image", "ipa_fws", b"IPAB")

            updates = root / "updates"
            fw_root = root / "fw"
            fw_root.mkdir()

            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_a if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            nagara_upd = updates / "qcom/sm8450/Sony/nagara"
            nagara_fw = fw_root / "qcom/sm8450/Sony/nagara"
            self.assertEqual((nagara_upd / "ipa_fws.mbn").read_bytes()[80:84], b"IPAA")
            self.assertTrue((nagara_fw / "modemr.jsn").is_symlink())
            self.assertEqual((nagara_fw / "modemr.jsn").read_text(encoding="utf-8"), '{"sr_domain":{"domain":"modem"}}')
            self.assertTrue((nagara_fw / "modem_pr").is_symlink())
            self.assertEqual((nagara_fw / "modem_pr" / "mcfg" / "mcfg_sw.mbn").read_bytes(), b"MCFG-A")
            self.assertTrue((nagara_fw / "nvconfig").is_symlink())
            self.assertTrue((nagara_fw / "waipio").is_symlink())
            self.assertTrue((nagara_fw / "Data.msc").is_symlink())

            # Switch to slot B -> ipa_fws.mbn updates, escaping nvconfig symlink & absent Data.msc/waipio cleaned up
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            self.assertEqual((nagara_upd / "ipa_fws.mbn").read_bytes()[80:84], b"IPAB")
            self.assertTrue((nagara_fw / "modem_pr").is_symlink())
            self.assertFalse((nagara_fw / "nvconfig").exists() or (nagara_fw / "nvconfig").is_symlink())
            self.assertFalse((nagara_fw / "waipio").exists() or (nagara_fw / "waipio").is_symlink())
            self.assertFalse((nagara_fw / "Data.msc").exists() or (nagara_fw / "Data.msc").is_symlink())

            # Package-owned regular files and package-internal symlinks under /lib/firmware/<subdir>/
            # MUST be preserved (never unlinked/replaced), while mount-vendor-owned mirrors ARE cleaned up
            # even when a subsequent boot fails to mount the active modem partition (modem_mnt=None).
            pkg_file = nagara_fw / "adspr.jsn"
            pkg_file.write_text('{"pkg":"debian"}', encoding="utf-8")
            pkg_target = fw_root / "qcom" / "pkg-shared.jsn"
            pkg_target.parent.mkdir(parents=True, exist_ok=True)
            pkg_target.write_text('{"pkg":"symlink"}', encoding="utf-8")
            pkg_link = nagara_fw / "slpir.jsn"
            pkg_link.symlink_to(pkg_target)
            (modem_a / "image" / "adspr.jsn").write_text('{"modem":"A"}', encoding="utf-8")
            (modem_a / "image" / "slpir.jsn").write_text('{"modem":"A"}', encoding="utf-8")

            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_a if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertFalse(pkg_file.is_symlink())
            self.assertEqual(pkg_file.read_text(encoding="utf-8"), '{"pkg":"debian"}')
            self.assertEqual(pkg_link.readlink(), pkg_target)
            self.assertTrue((nagara_fw / "modemr.jsn").is_symlink())
            self.assertTrue((nagara_fw / "modem_pr").is_symlink())
            self.assertTrue((nagara_upd / ".headless-fw-mirror.json").is_file())

            # Simulate a Debian package upgrade replacing a previously mount-vendor-mirrored file
            # (modemr.jsn) with a RELATIVE symlink to another packaged firmware file. On a subsequent
            # boot where active modem mount fails (returns None), mount-vendor MUST preserve that
            # package-replaced relative symlink while still cleaning up its own untouched mirrors!
            (nagara_fw / "modemr.jsn").unlink()
            (nagara_fw / "modemr.jsn").symlink_to(pathlib.Path("../pkg-relative-modemr.jsn"))

            with mock.patch.object(hmv, "_mount_readonly_part", return_value=None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertTrue((nagara_fw / "modemr.jsn").is_symlink())
            self.assertEqual((nagara_fw / "modemr.jsn").readlink(), pathlib.Path("../pkg-relative-modemr.jsn"))
            self.assertFalse((nagara_fw / "modem_pr").exists() or (nagara_fw / "modem_pr").is_symlink())
            self.assertFalse((nagara_fw / "Data.msc").exists() or (nagara_fw / "Data.msc").is_symlink())
            self.assertEqual(pkg_file.read_text(encoding="utf-8"), '{"pkg":"debian"}')
            self.assertEqual(pkg_link.readlink(), pkg_target)

    def test_pack_ath10k_board_2_and_flame_sm8150_staging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_mnt = root / "vendor"
            modem_b = root / "modem_b"
            updates = root / "lib" / "firmware" / "updates"
            fw_root = root / "lib" / "firmware"
            (vendor_mnt / "firmware").mkdir(parents=True)
            (modem_b / "image").mkdir(parents=True)
            updates.mkdir(parents=True, exist_ok=True)
            fw_root.mkdir(parents=True, exist_ok=True)

            # Raw Pixel 4 WCN3998 BDF + GPU zap/SQE/GMU + BT firmware
            bdf_payload = b"FLAME-WCN3998-BDF-PAYLOAD" + (b"\x5a" * 33)  # non-4B-aligned length
            (vendor_mnt / "firmware" / "bdwlan-flame.bin").write_bytes(bdf_payload)
            (vendor_mnt / "firmware" / "a630_sqe.fw").write_bytes(b"SQE630")
            (vendor_mnt / "firmware" / "a640_gmu.bin").write_bytes(b"GMU640")
            (vendor_mnt / "firmware" / "crbtfw21.tlv").write_bytes(b"BTFW21")
            (vendor_mnt / "firmware" / "crnv21.bin").write_bytes(b"BTNV21")

            def _write_elf(d: pathlib.Path, name: str, tag: bytes) -> None:
                hdr = bytearray(84)
                hdr[0:4] = b"\x7fELF"
                hdr[4] = 1
                struct.pack_into("<I", hdr, 28, 52)
                struct.pack_into("<HH", hdr, 42, 32, 1)
                struct.pack_into("<8I", hdr, 52, 0, 0, 0, 0, len(hdr), len(hdr), 0, 0)
                hdr[80:84] = tag[:4].ljust(4, b"0")
                (d / f"{name}.mdt").write_bytes(bytes(hdr))
                (d / f"{name}.b00").write_bytes(bytes(hdr))

            (vendor_mnt / "firmware" / "a640_zap.elf").write_bytes(b"\x7fELF_ZAP640")
            # Synthetic split ELF for venus + modem + adsp + cdsp + ipa_fws
            for base_dir, stem, tag in (
                (modem_b / "image", "venus", b"VEN5"),
                (modem_b / "image", "modem", b"MPSS"),
                (modem_b / "image", "adsp", b"ADSP"),
                (modem_b / "image", "cdsp", b"CDSP"),
                (modem_b / "image", "ipa_fws", b"IPAF"),
            ):
                _write_elf(base_dir, stem, tag)
            (vendor_mnt / "firmware" / "wlanmdsp.mbn").write_bytes(b"WLANMDSP")
            (modem_b / "image" / "modemr.jsn").write_text('{"sr_version":1}', encoding="utf-8")

            def _parse_ath10k_board2(path: pathlib.Path) -> dict[str, bytes]:
                raw = path.read_bytes()
                self.assertTrue(raw.startswith(hmv.ATH10K_BOARD_MAGIC))
                pos = (len(hmv.ATH10K_BOARD_MAGIC) + 3) & ~3
                entries: dict[str, bytes] = {}
                while pos + 8 <= len(raw):
                    ie_id, ie_len = struct.unpack_from("<II", raw, pos)
                    pos += 8
                    payload = raw[pos : pos + ie_len]
                    pos += (ie_len + 3) & ~3
                    if ie_id != hmv.ATH11K_BD_IE_BOARD:
                        continue
                    sub_pos = 0
                    bname: str | None = None
                    bdata: bytes | None = None
                    while sub_pos + 8 <= len(payload):
                        sid, slen = struct.unpack_from("<II", payload, sub_pos)
                        sub_pos += 8
                        sp = payload[sub_pos : sub_pos + slen]
                        sub_pos += (slen + 3) & ~3
                        if sid == hmv.ATH11K_BD_IE_BOARD_NAME:
                            bname = sp.rstrip(b"\x00").decode("ascii")
                        elif sid == hmv.ATH11K_BD_IE_BOARD_DATA:
                            bdata = sp
                    if bname is not None and bdata is not None:
                        entries[bname] = bdata
                return entries

            # Direct pack_ath10k_board_2 round-trip check
            b2_out = root / "board-2.bin"
            written = hmv.pack_ath10k_board_2(
                vendor_mnt / "firmware" / "bdwlan-flame.bin",
                ("bus=snoc,qmi-board-id=ff", "bus=snoc,qmi-board-id=00"),
                b2_out,
            )
            self.assertEqual(written, b2_out.stat().st_size)
            parsed_b2 = _parse_ath10k_board2(b2_out)
            self.assertEqual(parsed_b2["bus=snoc,qmi-board-id=ff"], bdf_payload)
            self.assertEqual(parsed_b2["bus=snoc,qmi-board-id=00"], bdf_payload)

            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            flame_upd = updates / "qcom" / "sm8150" / "google" / "flame"
            flame_fw = fw_root / "qcom" / "sm8150" / "google" / "flame"
            for name in ("a640_zap.mbn", "venus.mbn", "modem.mbn", "adsp.mbn", "cdsp.mbn", "ipa_fws.mbn"):
                self.assertTrue((flame_upd / name).is_file(), f"missing {name}")
            self.assertTrue((updates / "qcom" / "a630_sqe.fw").is_symlink())
            self.assertTrue((updates / "qcom" / "a640_gmu.bin").is_symlink())
            self.assertTrue((updates / "qca" / "crbtfw21.tlv").is_symlink())
            self.assertTrue((updates / "qca" / "crnv21.bin").is_symlink())
            self.assertTrue((flame_fw / "wlanmdsp.mbn").is_symlink())
            self.assertTrue((flame_fw / "modemr.jsn").is_symlink())
            staged_b2 = updates / "ath10k" / "WCN3990" / "hw1.0" / "board-2.bin"
            self.assertTrue(staged_b2.is_file())
            self.assertEqual(_parse_ath10k_board2(staged_b2)["bus=snoc,qmi-board-id=ff"], bdf_payload)
            stamp_file = flame_upd / ".headless-stage-stamp.json"
            self.assertTrue(stamp_file.is_file())
            self.assertIn("bdwlan-flame.bin", stamp_file.read_text(encoding="utf-8"))

            # Same-slot firmware update changing ONLY bdwlan-flame.bin (same byte length) MUST invalidate stamp & repack
            bdf_payload_v2 = b"FLAME-WCN3998-BDF-UPDATED" + (b"\xa5" * 33)
            self.assertEqual(len(bdf_payload_v2), len(bdf_payload))
            (vendor_mnt / "firmware" / "bdwlan-flame.bin").write_bytes(bdf_payload_v2)
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual(_parse_ath10k_board2(staged_b2)["bus=snoc,qmi-board-id=ff"], bdf_payload_v2)

            # A failed repack MUST NOT commit the stamp and MUST NOT leave stale board-2.bin behind
            bdf_payload_v3 = b"FLAME-WCN3998-BDF-REPACK3" + (b"\x3c" * 33)
            (vendor_mnt / "firmware" / "bdwlan-flame.bin").write_bytes(bdf_payload_v3)
            with (
                mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None),
                mock.patch.object(hmv, "pack_ath10k_board_2", side_effect=OSError("disk full")),
            ):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertFalse(stamp_file.exists())
            self.assertFalse(staged_b2.exists())

            # Next boot retries cleanly once repack succeeds and commits the stamp
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertTrue(stamp_file.is_file())
            self.assertEqual(_parse_ath10k_board2(staged_b2)["bus=snoc,qmi-board-id=ff"], bdf_payload_v3)

            # If bdwlan-flame.bin disappears on a later boot, ONLY mount-vendor-owned artifacts are removed
            (vendor_mnt / "firmware" / "bdwlan-flame.bin").unlink()
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertFalse(staged_b2.exists() or staged_b2.is_symlink())
            self.assertFalse((updates / "ath10k" / "WCN3990" / "hw1.0" / "board.bin").is_symlink())

            # Unowned operator files under ath10k/WCN3990/hw1.0/ MUST NEVER be deleted (including on pdx223 or when BDF is absent)
            op_b2 = updates / "ath10k" / "WCN3990" / "hw1.0" / "board-2.bin"
            op_b2.parent.mkdir(parents=True, exist_ok=True)
            op_b2.write_bytes(b"OPERATOR-CUSTOM-BOARD2")
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual(op_b2.read_bytes(), b"OPERATOR-CUSTOM-BOARD2")
            op_b2.unlink()

            # If an operator replaces a previously mount-vendor-owned board-2.bin:
            # (a) a subsequent cache-hit boot MUST NOT adopt the operator file into the manifest
            # (b) a subsequent slot/BDF update MUST NOT overwrite the operator file
            # (c) removing the factory BDF MUST preserve the operator file
            (vendor_mnt / "firmware" / "bdwlan-flame.bin").write_bytes(bdf_payload_v3)
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual(_parse_ath10k_board2(staged_b2)["bus=snoc,qmi-board-id=ff"], bdf_payload_v3)
            staged_b2.write_bytes(b"OPERATOR-REPLACED-BOARD2")
            # (a) cache hit boot
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual(staged_b2.read_bytes(), b"OPERATOR-REPLACED-BOARD2")
            # (b) slot switch / BDF update boot while BDF is still present
            (vendor_mnt / "firmware" / "bdwlan-flame.bin").write_bytes(bdf_payload_v2)
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual(staged_b2.read_bytes(), b"OPERATOR-REPLACED-BOARD2")
            # (c) factory BDF disappears
            (vendor_mnt / "firmware" / "bdwlan-flame.bin").unlink()
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_b if p == "modem" else None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8150/google/flame",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual(staged_b2.read_bytes(), b"OPERATOR-REPLACED-BOARD2")

    def test_stage_qcom_firmware_reconciles_stale_external_links_on_pdx223(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_mnt = root / "vendor"
            bt_a = root / "mnt" / "bluetooth_a"
            updates = root / "updates"
            fw_root = root / "lib_firmware"
            (vendor_mnt / "firmware").mkdir(parents=True)
            (bt_a / "image").mkdir(parents=True)
            fw_root.mkdir(parents=True)

            (vendor_mnt / "firmware" / "a730_sqe.fw").write_bytes(b"SQE")
            (vendor_mnt / "firmware" / "L-cs35l41-spk.wmfw").write_bytes(b"AMP")
            (vendor_mnt / "firmware" / "bdwlan.e8d").write_bytes(b"BDF")
            (bt_a / "image" / "hpbtfw21.tlv").write_bytes(b"BTA")
            (bt_a / "image" / "hpnv21.b8d").write_bytes(b"NVA8D")
            (bt_a / "image" / "hpnv21.bin").write_bytes(b"NVAGEN")

            # User custom regular file under updates/qca must never be removed by reconciliation
            user_custom = updates / "qca" / "wcnhpnv21.b99"
            user_custom.parent.mkdir(parents=True, exist_ok=True)
            user_custom.write_bytes(b"USER_OWNED")

            with mock.patch.object(
                hmv, "_mount_readonly_part", side_effect=lambda p, *_: bt_a if p == "bluetooth" else None
            ):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            self.assertTrue((updates / "qca/wcnhpbtfw21.tlv").is_symlink())
            self.assertTrue((updates / "qca/wcnhpnv21.b8d").is_symlink())
            self.assertTrue((updates / "qcom/a730_sqe.fw").is_symlink())
            self.assertTrue((updates / "cirrus/L-cs35l41-spk.wmfw").is_symlink())

            # Slot B rejects bluetooth mount (bt_mnt=None) and /vendor/firmware disappears ->
            # every managed symlink from slot A MUST be removed, while user_custom stays untouched!
            for child in (vendor_mnt / "firmware").iterdir():
                child.unlink()
            (vendor_mnt / "firmware").rmdir()

            with mock.patch.object(hmv, "_mount_readonly_part", return_value=None):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm8450/Sony/nagara",
                    vendor_mount=vendor_mnt,
                    boot_device="1d84000.ufshc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            self.assertFalse((updates / "qca/wcnhpbtfw21.tlv").is_symlink())
            self.assertFalse((updates / "qca/wcnhpnv21.b8d").is_symlink())
            self.assertFalse((updates / "qca/wcnhpnv21.bin").is_symlink())
            self.assertFalse((updates / "qcom/a730_sqe.fw").is_symlink())
            self.assertFalse((updates / "cirrus/L-cs35l41-spk.wmfw").is_symlink())
            self.assertEqual(user_custom.read_bytes(), b"USER_OWNED")

    def test_find_unique_part_block_device_matches_mainline_emmc_4744000_mmc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sys_block = root / "sys_block"
            dev_dir = root / "dev"
            sys_block.mkdir()
            dev_dir.mkdir()

            # Real mainline sysfs device layout: internal eMMC at 4744000.mmc vs microSD at 4784000.mmc
            emmc_part_dir = root / "devices/platform/soc@0/4744000.mmc/mmc_host/mmc0/mmc0:0001/block/mmcblk0/mmcblk0p60"
            sd_part_dir = root / "devices/platform/soc@0/4784000.mmc/mmc_host/mmc1/mmc1:aaaa/block/mmcblk1/mmcblk1p1"
            emmc_part_dir.mkdir(parents=True)
            sd_part_dir.mkdir(parents=True)
            (emmc_part_dir / "uevent").write_text("DEVNAME=mmcblk0p60\nPARTNAME=super\n", encoding="utf-8")
            (sd_part_dir / "uevent").write_text("DEVNAME=mmcblk1p1\nPARTNAME=super\n", encoding="utf-8")
            (sys_block / "mmcblk0p60").symlink_to(emmc_part_dir)
            (sys_block / "mmcblk1p1").symlink_to(sd_part_dir)
            (dev_dir / "mmcblk0p60").write_bytes(b"")
            (dev_dir / "mmcblk1p1").write_bytes(b"")

            real_path = pathlib.Path

            def fake_path(*args):
                p = real_path(*args)
                if p == real_path("/sys/class/block"):
                    return sys_block
                if p == real_path("/dev"):
                    return dev_dir
                return p

            with mock.patch.object(hmv.pathlib, "Path", side_effect=fake_path):
                # 4744000.mmc matches ONLY internal eMMC (ignoring duplicate PARTNAME on microSD 4784000.mmc)
                self.assertEqual(
                    hmv.find_unique_part_block_device("super", boot_device="4744000.mmc"),
                    dev_dir / "mmcblk0p60",
                )
                # Legacy downstream Android name 4744000.sdhci does NOT match mainline sysfs
                self.assertIsNone(hmv.find_unique_part_block_device("super", boot_device="4744000.sdhci"))

    def test_stage_qcom_firmware_xun_sm6225_pil_venus6_wcn3950_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_mnt = root / "vendor"
            modem_mnt = root / "mnt" / "modem"
            bt_mnt = root / "mnt" / "bluetooth"
            updates = root / "updates"
            fw_root = root / "lib_firmware"
            (vendor_mnt / "firmware").mkdir(parents=True)
            (vendor_mnt / "etc" / "firmware").mkdir(parents=True)
            (modem_mnt / "image").mkdir(parents=True)
            (bt_mnt / "image").mkdir(parents=True)
            fw_root.mkdir(parents=True)

            def _write_elf(d: pathlib.Path, name: str, tag: bytes) -> None:
                hdr = bytearray(84)
                hdr[0:4] = b"\x7fELF"
                hdr[4] = 1
                struct.pack_into("<I", hdr, 28, 52)
                struct.pack_into("<HH", hdr, 42, 32, 1)
                struct.pack_into("<8I", hdr, 52, 0, 0, 0, 0, len(hdr), len(hdr), 0, 0)
                hdr[80:84] = tag
                (d / f"{name}.mdt").write_bytes(bytes(hdr))
                (d / f"{name}.b00").write_bytes(bytes(hdr))

            # Modem DSPs + WCN3990 SNOC wlanmdsp.mbn + bdwlan board file
            _write_elf(modem_mnt / "image", "adsp", b"ADSP")
            _write_elf(modem_mnt / "image", "cdsp", b"CDSP")
            _write_elf(modem_mnt / "image", "modem", b"MPSS")
            (modem_mnt / "image" / "adspr.jsn").write_text('{"pd":"adsp"}', encoding="utf-8")
            (modem_mnt / "image" / "wlanmdsp.mbn").write_bytes(b"WLANMDSP_V1")
            (modem_mnt / "image" / "bdwlan.b01").write_bytes(b"BDWLAN_XUN")

            # Vendor split PIL via intra-root symlink (a610_zap in /vendor/etc/firmware) + Venus 6.0
            _write_elf(vendor_mnt / "etc" / "firmware", "a610_zap", b"ZAP1")
            (vendor_mnt / "firmware" / "a610_zap.mdt").symlink_to(vendor_mnt / "etc" / "firmware" / "a610_zap.mdt")
            _write_elf(vendor_mnt / "firmware", "venus", b"VEN1")

            # WCN3950 (cm*) + WCN3990 (cr*) Bluetooth firmware in bluetooth partition
            (bt_mnt / "image" / "cmbtfw13.tlv").write_bytes(b"CMBT13")
            (bt_mnt / "image" / "cmnv13.bin").write_bytes(b"CMNV13")
            (bt_mnt / "image" / "crbtfw21.tlv").write_bytes(b"CRBT21")
            (bt_mnt / "image" / "crnv21u.bin").write_bytes(b"CRNV21U")

            def fake_mount_part(part_base: str, _bdev: str, _sfx, _mp: pathlib.Path) -> pathlib.Path | None:
                return modem_mnt if part_base == "modem" else bt_mnt

            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=fake_mount_part):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm6225/xiaomi/xun",
                    vendor_mount=vendor_mnt,
                    boot_device="4744000.mmc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            xun_dir = updates / "qcom/sm6225/xiaomi/xun"
            self.assertEqual((xun_dir / "adsp.mbn").read_bytes()[80:84], b"ADSP")
            self.assertEqual((xun_dir / "cdsp.mbn").read_bytes()[80:84], b"CDSP")
            self.assertEqual((xun_dir / "modem.mbn").read_bytes()[80:84], b"MPSS")
            self.assertEqual((xun_dir / "wlanmdsp.mbn").read_bytes(), b"WLANMDSP_V1")
            self.assertEqual((xun_dir / "bdwlan.b01").read_bytes(), b"BDWLAN_XUN")
            self.assertEqual((xun_dir / "a610_zap.mbn").read_bytes()[80:84], b"ZAP1")
            self.assertFalse((xun_dir / "a610_zap.mbn").is_symlink())
            venus6_link = updates / "qcom/venus-6.0/venus.mbn"
            self.assertTrue(venus6_link.is_symlink())
            self.assertEqual(venus6_link.resolve(), (xun_dir / "venus.mbn").resolve())
            self.assertEqual(venus6_link.read_bytes()[80:84], b"VEN1")

            self.assertEqual((updates / "qca/cmbtfw13.tlv").resolve(), (bt_mnt / "image/cmbtfw13.tlv").resolve())
            self.assertEqual((updates / "qca/cmnv13.bin").resolve(), (bt_mnt / "image/cmnv13.bin").resolve())
            self.assertEqual((updates / "qca/crbtfw21.tlv").resolve(), (bt_mnt / "image/crbtfw21.tlv").resolve())
            self.assertEqual((updates / "qca/crnv21u.bin").resolve(), (bt_mnt / "image/crnv21u.bin").resolve())

            stamp = json.loads((xun_dir / ".headless-stage-stamp.json").read_text(encoding="utf-8"))
            self.assertEqual(stamp["slot"], "_b")
            self.assertTrue(any("a610_zap.b00" in e[0] for e in stamp["vendor_pil_files"]))
            self.assertTrue(any("venus.mdt" in e[0] for e in stamp["vendor_pil_files"]))

            # Modifying the symlink-resolved a610_zap.b00 segment (exact same size & mtime) MUST invalidate cache!
            zap_mdt = vendor_mnt / "etc" / "firmware" / "a610_zap.mdt"
            zap_b00 = vendor_mnt / "etc" / "firmware" / "a610_zap.b00"
            orig_mdt_st = zap_mdt.stat()
            orig_b00_st = zap_b00.stat()
            _write_elf(vendor_mnt / "etc" / "firmware", "a610_zap", b"ZAP2")
            os.utime(zap_mdt, ns=(orig_mdt_st.st_atime_ns, orig_mdt_st.st_mtime_ns))
            os.utime(zap_b00, ns=(orig_b00_st.st_atime_ns, orig_b00_st.st_mtime_ns))
            with mock.patch.object(hmv, "_mount_readonly_part", side_effect=fake_mount_part):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm6225/xiaomi/xun",
                    vendor_mount=vendor_mnt,
                    boot_device="4744000.mmc",
                    preferred_suffix="_b",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertEqual((xun_dir / "a610_zap.mbn").read_bytes()[80:84], b"ZAP2")

            # Rejected bluetooth mount on slot _a AND disappearing /vendor/firmware MUST remove stale
            # cmbtfw13.tlv / cmnv13.bin and venus-6.0/venus.mbn overrides!
            for child in (vendor_mnt / "firmware").iterdir():
                child.unlink()
            (vendor_mnt / "firmware").rmdir()
            with mock.patch.object(
                hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem_mnt if p == "modem" else None
            ):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm6225/xiaomi/xun",
                    vendor_mount=vendor_mnt,
                    boot_device="4744000.mmc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )
            self.assertFalse(venus6_link.exists() or venus6_link.is_symlink())
            self.assertFalse((updates / "qca/cmbtfw13.tlv").exists() or (updates / "qca/cmbtfw13.tlv").is_symlink())
            self.assertFalse((updates / "qca/cmnv13.bin").exists() or (updates / "qca/cmnv13.bin").is_symlink())
            self.assertFalse((updates / "qca/crbtfw21.tlv").exists() or (updates / "qca/crbtfw21.tlv").is_symlink())
            self.assertFalse((updates / "qca/crnv21u.bin").exists() or (updates / "qca/crnv21u.bin").is_symlink())

    def test_stage_qcom_firmware_preserves_local_overrides_and_purges_on_vendor_mount_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor_mnt = root / "vendor"
            bt_mnt = root / "mnt" / "bluetooth"
            updates = root / "updates"
            fw_root = root / "lib_firmware"
            custom_dir = root / "custom_fw"
            (vendor_mnt / "firmware").mkdir(parents=True)
            (bt_mnt / "image").mkdir(parents=True)
            fw_root.mkdir(parents=True)
            custom_dir.mkdir(parents=True)

            # Factory firmware exists in /vendor/firmware AND bluetooth
            (vendor_mnt / "firmware" / "venus.mbn").write_bytes(b"FACTORY_VENUS")
            (vendor_mnt / "firmware" / "a730_sqe.fw").write_bytes(b"FACTORY_SQE")
            (vendor_mnt / "firmware" / "gmu_gen70000.bin").write_bytes(b"FACTORY_GMU")
            (bt_mnt / "image" / "cmbtfw13.tlv").write_bytes(b"FACTORY_BT")

            # Local admin overrides: regular Venus file + custom external GPU symlink
            user_venus = updates / "qcom" / "venus-6.0" / "venus.mbn"
            user_venus.parent.mkdir(parents=True, exist_ok=True)
            user_venus.write_bytes(b"USER_REGULAR_VENUS")

            custom_sqe_target = custom_dir / "my_a730_sqe.fw"
            custom_sqe_target.write_bytes(b"USER_CUSTOM_SQE")
            user_sqe_link = updates / "qcom" / "a730_sqe.fw"
            user_sqe_link.parent.mkdir(parents=True, exist_ok=True)
            user_sqe_link.symlink_to(custom_sqe_target)

            with mock.patch.object(
                hmv, "_mount_readonly_part", side_effect=lambda p, *_: bt_mnt if p == "bluetooth" else None
            ):
                hmv.stage_qcom_firmware(
                    subdir="qcom/sm6225/xiaomi/xun",
                    vendor_mount=vendor_mnt,
                    boot_device="4744000.mmc",
                    preferred_suffix="_a",
                    updates_root=updates,
                    mount_base=root / "mnt",
                    firmware_root=fw_root,
                )

            # Both user overrides MUST be preserved untouched, while unmanaged paths are linked normally!
            self.assertFalse(user_venus.is_symlink())
            self.assertEqual(user_venus.read_bytes(), b"USER_REGULAR_VENUS")
            self.assertTrue(user_sqe_link.is_symlink())
            self.assertEqual(user_sqe_link.readlink(), custom_sqe_target)
            self.assertEqual((updates / "qcom/gmu_gen70000.bin").resolve(), (vendor_mnt / "firmware/gmu_gen70000.bin").resolve())
            self.assertEqual((updates / "qca/cmbtfw13.tlv").resolve(), (bt_mnt / "image/cmbtfw13.tlv").resolve())

            # Seed a cached file + stamp inside target_dir, then simulate main() failing mount_vendor() on slot _b:
            xun_dir = updates / "qcom/sm6225/xiaomi/xun"
            (xun_dir / "adsp.mbn").write_bytes(b"PRIOR_SLOT_ADSP")
            (xun_dir / ".headless-stage-stamp.json").write_text('{"slot":"_a"}', encoding="utf-8")

            with (
                mock.patch.object(
                    hmv,
                    "read_config",
                    return_value={
                        "BOOT_DEVICE": "4744000.mmc",
                        "WIFI_MODULE": "ath10k_snoc",
                        "VENDOR_MODULES": "ath10k_snoc",
                        "QCOM_FIRMWARE_SUBDIR": "qcom/sm6225/xiaomi/xun",
                        "QCOM_AUDIOREACH_TPLG": "",
                    },
                ),
                mock.patch.object(hmv, "wait_for_super_device", return_value=pathlib.Path("/dev/mmcblk0p60")),
                mock.patch.object(hmv, "read_slot_suffix", return_value="_b"),
                mock.patch.object(hmv, "mount_vendor", return_value=False),
                mock.patch.object(hmv, "QCOM_FW_UPDATES_DIR", updates),
                mock.patch.object(hmv, "QCOM_FW_MOUNT_BASE", root / "mnt"),
                mock.patch.object(hmv, "QCOM_FW_BASE_DIR", fw_root),
            ):
                rc = hmv.main(["--mountpoint", str(vendor_mnt), "--no-modprobe"])

            self.assertEqual(rc, 1)
            # Prior-slot staged files & managed symlinks MUST be purged on mount failure!
            self.assertFalse((xun_dir / "adsp.mbn").exists())
            self.assertFalse((xun_dir / ".headless-stage-stamp.json").exists())
            self.assertFalse((updates / "qcom/gmu_gen70000.bin").is_symlink())
            self.assertFalse((updates / "qca/cmbtfw13.tlv").is_symlink())
            # User overrides MUST still remain intact!
            self.assertEqual(user_venus.read_bytes(), b"USER_REGULAR_VENUS")
            self.assertEqual(user_sqe_link.readlink(), custom_sqe_target)

    def _wifi_board(self, root: pathlib.Path, subdir: str, bdf: str | None) -> dict:
        """A board that has wlanmdsp.mbn in both /vendor and the modem partition."""
        vendor, modem = root / "vendor", root / "mnt" / "modem"
        (vendor / "firmware").mkdir(parents=True)
        (modem / "image").mkdir(parents=True)
        (root / "fw").mkdir()
        (vendor / "firmware" / "wlanmdsp.mbn").write_bytes(b"FROM_VENDOR")
        (modem / "image" / "wlanmdsp.mbn").write_bytes(b"FROM_MODEM")
        (modem / "image" / "adspr.jsn").write_text("{}", encoding="utf-8")
        if bdf:
            (vendor / "firmware" / bdf).write_bytes(b"BDF" * 20)
        with mock.patch.object(hmv, "_mount_readonly_part", side_effect=lambda p, *_: modem if p == "modem" else None):
            hmv.stage_qcom_firmware(
                subdir=subdir,
                vendor_mount=vendor,
                boot_device="4744000.mmc",
                preferred_suffix="_a",
                updates_root=root / "updates",
                mount_base=root / "mnt",
                firmware_root=root / "fw",
            )
        return {"subdir": subdir, "vendor_mount": vendor, "updates_root": root / "updates",
                "mount_base": root / "mnt", "firmware_root": root / "fw"}

    def test_wlanmdsp_comes_from_vendor_only_with_the_boards_own_bdf(self) -> None:
        for subdir, bdf, want in (
            ("qcom/sm6225/xiaomi/xun", None, b"FROM_MODEM"),
            ("qcom/sm8150/google/flame", "bdwlan-flame.bin", b"FROM_VENDOR"),
        ):
            with self.subTest(subdir=subdir), tempfile.TemporaryDirectory() as td:
                self._wifi_board(pathlib.Path(td), subdir, bdf)
                self.assertEqual((pathlib.Path(td) / "updates" / subdir / "wlanmdsp.mbn").read_bytes(), want)

    def test_purge_clears_mirror_links_and_keeps_the_board_file_manifest(self) -> None:
        subdir = "qcom/sm8150/google/flame"
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            args = self._wifi_board(root, subdir, "bdwlan-flame.bin")
            staged, mirror = root / "updates" / subdir, root / "fw" / subdir
            board = root / "updates/ath10k/WCN3990/hw1.0/board-2.bin"
            packaged = mirror / "packaged.jsn"
            packaged.write_text("{}", encoding="utf-8")
            self.assertTrue((mirror / "adspr.jsn").is_symlink() and (mirror / "wlanmdsp.mbn").is_symlink())

            hmv.purge_qcom_staged_firmware(**args)
            self.assertEqual([p.name for p in mirror.iterdir()], ["packaged.jsn"])
            self.assertEqual([p.name for p in staged.iterdir()], [".headless-ath10k-manifest.json"])
            self.assertTrue(board.is_file())

            # The kept manifest lets the next boot replace its own board file: a new BDF gets packed.
            (args["vendor_mount"] / "firmware/bdwlan-flame.bin").write_bytes(b"NEW" * 20)
            with mock.patch.object(hmv, "_mount_readonly_part", return_value=None):
                hmv.stage_qcom_firmware(boot_device="4744000.mmc", preferred_suffix="_b", **args)
            self.assertIn(b"NEW" * 20, board.read_bytes())


if __name__ == "__main__":
    unittest.main()
