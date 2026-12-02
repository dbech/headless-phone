#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/headless-mount-vendor.py."""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import struct
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "headless-mount-vendor.py"

spec = importlib.util.spec_from_file_location("headless_mount_vendor", SCRIPT_PATH)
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


def build_super_img(
    tmp_path: pathlib.Path,
    slots_primary: list[bytes],
    slots_backup: list[bytes] | None = None,
    max_meta: int = 65536,
    slot_cnt: int = 3,
    corrupt_pri_geom: bool = False,
    corrupt_bak_geom: bool = False,
    size: int = 4 * 1024 * 1024,
) -> None:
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
    tmp_path.write_bytes(buf)


class TestHeadlessMountVendor(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
