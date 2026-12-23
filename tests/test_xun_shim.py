#!/usr/bin/env python3
"""The xun boot shim: what it copies from the bootloader's DTB into ours."""

import ctypes
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

HANDOFF = Path(__file__).resolve().parents[1] / "devices" / "xun" / "shim" / "handoff.c"
GB = 1 << 30
LOW = (0x40000000, 0x3BB00000)
FALLBACK = [LOW, (0x80000000, GB)] + [(0, 0)] * 6
# The 8 GB map is what the bootloader reports on a real tablet; the others
# follow the same layout.
MODELS = {
    4: [LOW, (0x80000000, 3 * GB)],
    6: [LOW, (0x140000000, 2 * GB), (0x80000000, 3 * GB)],
    8: [LOW, (0x140000000, 4 * GB), (0x80000000, 3 * GB)],
}


def fdt(nodes: dict[str, dict[str, bytes]]) -> bytes:
    strings, body = b"", struct.pack(">I", 1) + bytes(4)
    for name, props in nodes.items():
        raw = name.encode() + b"\0"
        body += struct.pack(">I", 1) + raw + bytes(-len(raw) % 4)
        for key, val in props.items():
            body += struct.pack(">III", 3, len(val), len(strings)) + val + bytes(-len(val) % 4)
            strings += key.encode() + b"\0"
        body += struct.pack(">I", 2)
    body += struct.pack(">II", 2, 9)
    off = 40 + 16
    return struct.pack(">10I", 0xD00DFEED, off + len(body) + len(strings), off, off + len(body),
                       40, 17, 16, 0, len(strings), len(body)) + bytes(16) + body + strings


def reg(banks: list[tuple[int, int]]) -> bytes:
    return b"".join(struct.pack(">QQ", *b) for b in banks)


@unittest.skipUnless(shutil.which("gcc"), "needs a host C compiler")
class XunShimTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        so = Path(cls.tmp.name) / "handoff.so"
        subprocess.run(["gcc", "-Wall", "-Werror", "-shared", "-fPIC", "-o", so, HANDOFF], check=True)
        cls.lib = ctypes.CDLL(str(so))
        cls.lib.copy_memory.argtypes = [ctypes.c_void_p] * 2
        cls.lib.copy_bootconfig.argtypes = [ctypes.c_void_p] * 3
        cls.lib.copy_bootconfig.restype = ctypes.c_void_p

    def copy_memory(self, abl: bytes) -> tuple[int, bytes]:
        a = ctypes.create_string_buffer(abl, len(abl))
        dtb = fdt({"memory@40000000": {"device_type": b"memory\0", "reg": reg(FALLBACK)}})
        o = ctypes.create_string_buffer(dtb, len(dtb))
        rc = self.lib.copy_memory(a, o)
        i = dtb.index(reg(FALLBACK))
        self.assertEqual((o.raw[:i], o.raw[i + 128 :]), (dtb[:i], dtb[i + 128 :]))
        return rc, o.raw[i : i + 128]

    def test_ram_map_of_every_model(self) -> None:
        for size, banks in MODELS.items():
            with self.subTest(gb=size):
                rc, got = self.copy_memory(fdt({"chosen": {}, "memory": {"reg": reg(banks)}}))
                self.assertEqual(rc, 0)
                self.assertEqual(got, reg(banks).ljust(128, b"\0"))

    def test_unusable_map_keeps_the_fallback(self) -> None:
        for name, abl in {
            "no node": fdt({"chosen": {}}),
            "never filled in": fdt({"memory": {"reg": bytes(16)}}),
            "too many banks": fdt({"memory": {"reg": reg([(GB, GB)] * 9)}}),
            "no DTB": bytes(64),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.copy_memory(abl), (1, reg(FALLBACK)))

    def test_bootconfig_is_appended(self) -> None:
        for suffix, pad, good in ((b"_a", 0, True), (b"_b1", 3, True), (b"_a", 4, False)):
            with self.subTest(suffix=suffix, pad=pad):
                text = b"androidboot.slot_suffix=" + suffix + b"\n"
                tail = text + struct.pack("<II", len(text), sum(text)) + b"#BOOTCONFIG\n"
                ramdisk = b"ramdisk." + tail + bytes(pad)
                src = ctypes.create_string_buffer(ramdisk, len(ramdisk))
                dst = ctypes.create_string_buffer(256)
                start = ctypes.addressof(dst)
                abl = fdt({"chosen": {"linux,initrd-end": struct.pack(">Q", ctypes.addressof(src) + len(ramdisk))}})
                ours = fdt({"chosen": {"linux,initrd-end": struct.pack(">Q", start)}})
                a = ctypes.create_string_buffer(abl, len(abl))
                o = ctypes.create_string_buffer(ours, len(ours))
                end = self.lib.copy_bootconfig(a, o, start)
                want = tail if good else b""
                self.assertEqual(end, start + len(want))
                self.assertEqual(dst.raw, want.ljust(256, b"\0"))
                self.assertIn(struct.pack(">Q", end), o.raw)


if __name__ == "__main__":
    unittest.main()
