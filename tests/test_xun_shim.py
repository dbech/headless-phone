#!/usr/bin/env python3
"""The xun boot shim: what it copies from the bootloader's DTB into ours."""

import ctypes
import shutil
import struct
import subprocess
import sys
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


class PackShimTest(unittest.TestCase):
    def pack(self, **override: bytes) -> tuple[subprocess.CompletedProcess, bytes]:
        kernel = bytearray(b"K" * 5000)
        struct.pack_into("<Q", kernel, 16, 9000)
        kernel[0x38:0x3C] = b"ARM\x64"
        parts = {"shim": b"S" * 0x1000, "dtb": b"\xd0\x0d\xfe\xed" + b"D" * 100, "kernel": bytes(kernel), "initrd": b"R" * 33}
        parts.update(override)
        with tempfile.TemporaryDirectory() as td:
            for name, data in parts.items():
                (Path(td) / name).write_bytes(data)
            cmd = [sys.executable, HANDOFF.with_name("pack-shim.py"), *parts, "out"]
            proc = subprocess.run(cmd, cwd=td, capture_output=True, text=True, check=False)
            out = Path(td) / "out"
            return proc, out.read_bytes() if out.exists() else b""

    def test_descriptor_points_at_every_part(self) -> None:
        proc, out = self.pack()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        magic, k_off, k_size, k_mem, d_off, d_size, r_off, r_size = struct.unpack_from("<8Q", out, 0x2000)
        self.assertEqual((magic, k_size, k_mem), (0x4D494853, 5000, 9000))
        self.assertEqual(out[k_off + 0x38 : k_off + 0x3C], b"ARM\x64")
        self.assertEqual(out[d_off : d_off + d_size], b"\xd0\x0d\xfe\xed" + b"D" * 100)
        self.assertEqual(out[r_off : r_off + r_size], (b"R" * 33).ljust(48, b"\0"))
        self.assertEqual(struct.unpack_from("<Q", out, 16)[0], len(out))
        self.assertEqual(len(out) % 4096, 0)

    def test_bad_input_is_refused(self) -> None:
        for name, bad in {"shim": bytes(0x2001), "dtb": b"no", "kernel": b"\x1f\x8b" + bytes(100)}.items():
            with self.subTest(name):
                proc, out = self.pack(**{name: bad})
                self.assertEqual((proc.returncode, out), (1, b""))

    def test_start_s_remasks_daif_before_branching_to_kernel(self) -> None:
        start_s = HANDOFF.with_name("start.S").read_text(encoding="utf-8")
        branch_idx = start_s.index("br\tx27")
        clr_idx = start_s.index("msr\tdaifclr, #4")
        tail = start_s[clr_idx:branch_idx]
        self.assertIn("msr\tdaifset, #0xf", tail)

        cc = shutil.which("aarch64-linux-gnu-gcc")
        ld = shutil.which("aarch64-linux-gnu-ld")
        objcopy = shutil.which("aarch64-linux-gnu-objcopy")
        if cc and ld and objcopy:
            with tempfile.TemporaryDirectory() as td:
                tp = Path(td)
                subprocess.run([cc, "-c", "-o", tp / "start.o", HANDOFF.with_name("start.S")], check=True)
                subprocess.run(
                    [
                        cc, "-Os", "-Wall", "-Werror", "-ffreestanding", "-fno-builtin",
                        "-fno-stack-protector", "-fno-pic", "-mcmodel=tiny", "-mgeneral-regs-only",
                        "-mstrict-align", "-fno-tree-loop-distribute-patterns",
                        "-fno-asynchronous-unwind-tables", "-c", "-o", tp / "handoff.o", HANDOFF,
                    ],
                    check=True,
                )
                subprocess.run([ld, "-T", HANDOFF.with_name("shim.ld"), "-o", tp / "shim.elf", tp / "start.o", tp / "handoff.o"], check=True)
                subprocess.run([objcopy, "-O", "binary", tp / "shim.elf", tp / "shim.bin"], check=True)
                self.assertLessEqual((tp / "shim.bin").stat().st_size, 0x2000)


if __name__ == "__main__":
    unittest.main()
