#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/headless-mark-boot-ok.py."""

from __future__ import annotations

import importlib.util
import os
import pathlib
import struct
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "headless-mark-boot-ok.py"

if os.name == "posix":
    _spec = importlib.util.spec_from_file_location("headless_mark_boot_ok", SCRIPT_PATH)
    assert _spec and _spec.loader
    hmb = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(hmb)
else:
    hmb = None


def make_devinfo(
    magic: int = 0x49564544,
    major: int = 3,
    minor: int = 15,
    slot0: tuple[int, int] = (3, 0),
    slot1: tuple[int, int] = (2, 1 << 2),
) -> bytes:
    buf = bytearray(128)
    struct.pack_into("<IHH", buf, 0, magic, major, minor)
    buf[48], buf[49] = slot0
    buf[52], buf[53] = slot1
    return bytes(buf)


@unittest.skipIf(os.name != "posix", "headless-mark-boot-ok.py requires POSIX fcntl")
class TestHeadlessMarkBootOk(unittest.TestCase):
    def test_slot_suffix_requires_exact_match_and_agreement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cmd = pathlib.Path(td) / "cmdline"
            bc = pathlib.Path(td) / "bootconfig"

            cmd.write_text("console=tty0 androidboot.slot_suffix=_b quiet\n", encoding="utf-8")
            bc.write_text('androidboot.slot_suffix = "_b"\n', encoding="utf-8")
            self.assertEqual(hmb.read_slot_suffix((str(cmd), str(bc))), "_b")

            # Reject malformed value like _bad
            cmd.write_text("androidboot.slot_suffix=_bad\n", encoding="utf-8")
            bc.write_text("", encoding="utf-8")
            self.assertIsNone(hmb.read_slot_suffix((str(cmd), str(bc))))

            # Reject disagreement between cmdline and bootconfig
            cmd.write_text("androidboot.slot_suffix=_a\n", encoding="utf-8")
            bc.write_text('androidboot.slot_suffix = "_b"\n', encoding="utf-8")
            self.assertIsNone(hmb.read_slot_suffix((str(cmd), str(bc))))

    def test_validate_devinfo_bytes_guards(self) -> None:
        ok, detail = hmb.validate_devinfo_bytes(make_devinfo(), slot=1)
        self.assertTrue(ok)
        self.assertEqual(detail, "v3.15")

        # Wrong active slot
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(), slot=0)
        self.assertFalse(ok)

        # Dual active slots rejected
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(slot0=(3, 1 << 2), slot1=(2, 1 << 2)), slot=1)
        self.assertFalse(ok)

        # Unbootable flag rejected
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(slot1=(2, (1 << 2) | (1 << 0))), slot=1)
        self.assertFalse(ok)

        # Future major version or old minor version rejected
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(major=4, minor=0), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(major=3, minor=2), slot=1)
        self.assertFalse(ok)

        # Bad magic rejected
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(magic=0x12345678), slot=1)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
