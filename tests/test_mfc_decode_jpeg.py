#!/usr/bin/env python3
"""Unit tests for mfc-decode and hw-jpeg (cross-platform, no hardware required)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import struct
import tempfile
import unittest


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEC_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "mfc-decode"
JPG_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "hw-jpeg"


def _load(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dec_mod = _load("headless_mfc_decode", DEC_PATH)
jpg_mod = _load("headless_jpeg", JPG_PATH)


class TestMfcDecodeHelpers(unittest.TestCase):
    def test_abi_struct_sizes(self) -> None:
        dec_mod.verify_v4l2_abi_sizes()
        self.assertEqual(dec_mod.fourcc_to_str(dec_mod.CODEC_FOURCC["av1"]), "AV01")
        self.assertEqual(dec_mod.fourcc_to_str(dec_mod.PIX_FMT_NV12_SINGLE), "NN12")

    def test_split_annexb_h264_groups_sps_pps_and_handles_multi_slice(self) -> None:
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
        pps = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        # IDR slice 1: first_mb_in_slice=0 -> MSB 1 (0x88)
        idr_s1 = b"\x00\x00\x00\x01\x65\x88\x84\x01"
        # IDR slice 2 (same picture): first_mb_in_slice>0 -> MSB 0 (0x20)
        idr_s2 = b"\x00\x00\x01\x65\x20\x11\x22"
        # P-frame (new picture): first_mb_in_slice=0 -> MSB 1 (0x9a)
        p_frm = b"\x00\x00\x00\x01\x41\x9a\x02\x03"
        aus = dec_mod.split_annexb_access_units(sps + pps + idr_s1 + idr_s2 + p_frm, "h264")
        self.assertEqual(len(aus), 2)
        self.assertEqual(aus[0], sps + pps + idr_s1 + idr_s2)
        self.assertEqual(aus[1], p_frm)

    def test_split_annexb_hevc(self) -> None:
        vps = b"\x00\x00\x00\x01\x40\x01\xaa"
        sps = b"\x00\x00\x00\x01\x42\x01\xbb"
        pps = b"\x00\x00\x00\x01\x44\x01\xcc"
        idr = b"\x00\x00\x00\x01\x26\x01\x80\x11"
        trail = b"\x00\x00\x00\x01\x02\x01\x80\x22"
        aus = dec_mod.split_annexb_access_units(vps + sps + pps + idr + trail, "hevc")
        self.assertEqual(len(aus), 2)
        self.assertEqual(aus[0], vps + sps + pps + idr)
        self.assertEqual(aus[1], trail)

    def test_parse_ivf_stream_vp9_and_av1(self) -> None:
        hdr = struct.pack("<4sHH4sHHIIII", b"DKIF", 0, 32, b"AV01", 640, 360, 30, 1, 2, 0)
        f1 = struct.pack("<IQ", 4, 0) + b"\x12\x00\x0a\x0b"
        f2 = struct.pack("<IQ", 3, 1) + b"\x12\x01\x0c"
        codec, w, h, frames = dec_mod.parse_ivf_stream(hdr + f1 + f2)
        self.assertEqual((codec, w, h), ("av1", 640, 360))
        self.assertEqual(frames, [b"\x12\x00\x0a\x0b", b"\x12\x01\x0c"])

        with self.assertRaises(ValueError):
            dec_mod.parse_ivf_stream(b"BAD!" + b"\x00" * 32)
        with self.assertRaises(ValueError):
            dec_mod.parse_ivf_stream(hdr + struct.pack("<IQ", 99, 0) + b"\x00")

    def test_extract_nv12_from_nn12_crops_coded_padding(self) -> None:
        # Simulate coded 8x6 (stride 8, coded_h 6) cropped to 6x4 (left=0, top=0)
        y_rows = [bytes([r * 10 + c for c in range(8)]) for r in range(6)]
        uv_rows = [bytes([100 + r * 10 + c for c in range(8)]) for r in range(3)]
        nn12 = b"".join(y_rows) + b"".join(uv_rows)
        nv12 = dec_mod.extract_nv12_from_nn12(nn12, 8, 6, 8, 0, 0, 6, 4)
        self.assertEqual(len(nv12), 6 * 4 * 3 // 2)
        expected_y = b"".join(r[:6] for r in y_rows[:4])
        expected_uv = b"".join(r[:6] for r in uv_rows[:2])
        self.assertEqual(nv12, expected_y + expected_uv)

        with self.assertRaises(ValueError):
            dec_mod.extract_nv12_from_nn12(nn12, 8, 6, 8, 0, 0, 5, 4)

    def test_detect_input_codec_ivf_and_ext(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ivf = pathlib.Path(td) / "clip.ivf"
            ivf.write_bytes(struct.pack("<4sHH4sHHIIII", b"DKIF", 0, 32, b"VP90", 320, 240, 30, 1, 1, 0))
            self.assertEqual(dec_mod.detect_input_codec(ivf, "auto"), ("vp9", False))
            with self.assertRaises(ValueError):
                dec_mod.detect_input_codec(ivf, "av1")
            h264 = pathlib.Path(td) / "clip.h264"
            h264.write_bytes(b"\x00\x00\x00\x01\x67")
            self.assertEqual(dec_mod.detect_input_codec(h264, "auto"), ("h264", False))


class TestSmfcJpegHelpers(unittest.TestCase):
    def test_parse_jpeg_sof_baseline_and_reject_progressive(self) -> None:
        # SOI + APP0 (len 6) + SOF0 (len 11, precision 8, h=720, w=1280) + EOI
        app0 = b"\xff\xe0\x00\x06JFIF"
        sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 720, 1280, 1) + b"\x01\x11\x00"
        jpg = b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"
        self.assertEqual(jpg_mod.parse_jpeg_sof(jpg), (1280, 720, 0xC0))

        # Progressive SOF2 must be rejected cleanly
        sof2 = b"\xff\xc2" + struct.pack(">HBHHB", 11, 8, 720, 1280, 1) + b"\x01\x11\x00"
        with self.assertRaises(ValueError):
            jpg_mod.parse_jpeg_sof(b"\xff\xd8" + sof2 + b"\xff\xd9")

        with self.assertRaises(ValueError):
            jpg_mod.parse_jpeg_sof(b"not a jpeg")

    def test_ppm_roundtrip_and_raw_sizes(self) -> None:
        raw = bytes((i % 251) for i in range(16 * 16 * 3))
        ppm = jpg_mod.write_ppm(16, 16, raw)
        w, h, parsed = jpg_mod.read_ppm(ppm)
        self.assertEqual((w, h, parsed), (16, 16, raw))
        self.assertEqual(jpg_mod.expected_raw_size(1280, 720, "nv12"), 1280 * 720 * 3 // 2)
        self.assertEqual(jpg_mod.expected_raw_size(1280, 720, "yuyv"), 1280 * 720 * 2)
        with self.assertRaises(ValueError):
            jpg_mod.expected_raw_size(1281, 720, "nv12")


if __name__ == "__main__":
    unittest.main()
