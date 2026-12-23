#!/usr/bin/env python3
"""Unit tests for mfc-decode and hw-jpeg (cross-platform, no hardware required)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import importlib.machinery
import importlib.util
import io
import json
import mmap
import pathlib
import struct
import tempfile
import unittest
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEC_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "mfc-decode"
JPG_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "hw-jpeg"
UDEV_HW_RULES_PATH = REPO_ROOT / "rootfs" / "overlay" / "etc" / "udev" / "rules.d" / "90-headless-hw-access.rules"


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
        self.assertEqual(dec_mod.V4L2Event.u.offset, 8)
        self.assertEqual(dec_mod.V4L2Event.timestamp.offset, 80)
        self.assertEqual(dec_mod.VIDIOC_DQEVENT, 0x80885659)
        self.assertEqual(dec_mod.VIDIOC_SUBSCRIBE_EVENT, 0x4020565A)
        self.assertEqual(dec_mod.fourcc_to_str(dec_mod.CODEC_FOURCC["av1"]), "AV01")
        self.assertEqual(dec_mod.fourcc_to_str(dec_mod.PIX_FMT_NV12_SINGLE), "NN12")

    def test_iris_requires_resolution_event_before_allocating_capture(self) -> None:
        def unrelated_event(fd, req, event):
            self.assertEqual(req, dec_mod.VIDIOC_DQEVENT)
            event.type = dec_mod.V4L2_EVENT_SOURCE_CHANGE
            event.u.changes = 0

        with (
            mock.patch.object(dec_mod.select, "select", side_effect=[([], [], [11]), ([], [], [])]) as wait,
            mock.patch.object(dec_mod, "_ioctl", side_effect=unrelated_event),
            self.assertRaisesRegex(TimeoutError, "initial resolution"),
        ):
            dec_mod._wait_iris_resolution(11, dec_mod.time.monotonic() + 1)
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(wait.call_args.args[:3], ([], [], [11]))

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

    def test_mfc_decode_nm12_extraction_abi_and_non_exynos_decoder_cmd_lifecycle(self) -> None:
        self.assertNotIn(b"\r", DEC_PATH.read_bytes(), "CRLF detected in mfc-decode")
        self.assertEqual(ctypes.sizeof(dec_mod.V4L2DecoderCmd), 72)
        self.assertEqual(ctypes.sizeof(dec_mod.V4L2FmtDesc), 64)
        self.assertEqual(dec_mod.VIDIOC_DECODER_CMD, 0xC0485660)
        self.assertEqual(dec_mod.VIDIOC_ENUM_FMT, 0xC0405602)

        # 2-plane NM12 extraction with coded padding + crop
        y_rows = [bytes([r * 10 + c for c in range(8)]) for r in range(6)]
        uv_rows = [bytes([100 + r * 10 + c for c in range(8)]) for r in range(3)]
        nv12 = dec_mod.extract_nv12_from_nm12(b"".join(y_rows), b"".join(uv_rows), 8, 6, 8, 8, 0, 0, 6, 4)
        expected = b"".join(r[:6] for r in y_rows[:4]) + b"".join(r[:6] for r in uv_rows[:2])
        self.assertEqual(nv12, expected)

        for driver, cap_fmt_name, cap_fcc, cap_planes, failure in (
            ("qcom-venus", "NV12", dec_mod.PIX_FMT_NV12, 1, None),
            ("qcom-venus", "NM12", dec_mod.PIX_FMT_NV12M, 2, None),
            ("iris_driver", "NV12", dec_mod.PIX_FMT_NV12, 1, None),
            ("iris_driver", "NV12", dec_mod.PIX_FMT_NV12, 1, "Iris Encoder"),
            ("iris_driver", "NV12", dec_mod.PIX_FMT_NV12, 1, "P010"),
            ("iris_driver", "NV12", dec_mod.PIX_FMT_NV12, 1, "V4L2_BUF_FLAG_ERROR"),
        ):
            with self.subTest(driver=driver, cap_fmt=cap_fmt_name, failure=failure):
                iris = driver == "iris_driver"
                next_fd = [200]
                mmaps: dict[int, mmap.mmap] = {}
                open_fds: set[int] = set()
                events: list[tuple[str, object]] = []
                queued_out: list[int] = []
                queued_cap: list[tuple[int, list[int]]] = []
                pending_frames = 0
                eos_received = False
                cap_fmt_selected = [0]

                def fake_open(path: str, _flags: int) -> int:
                    if failure == "Iris Encoder":
                        self.assertEqual(path, "/dev/video32")
                    fd = 100 if "video" in path else 101
                    open_fds.add(fd)
                    return fd

                def fake_close(fd: int) -> None:
                    open_fds.discard(fd)

                def fake_mmap(fd: int, size: int) -> mmap.mmap:
                    mm = mmap.mmap(-1, size)
                    mmaps[fd] = mm
                    return mm

                def fake_select(readers, writers, exceptional, timeout):
                    self.assertTrue(iris)
                    self.assertEqual(exceptional, [100])
                    if not readers:
                        self.assertEqual(writers, [])
                        self.assertIn(("STREAMON", dec_mod.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE), events)
                        return [], [], [100]
                    if not eos_received:
                        self.assertEqual(writers, [100])
                        self.assertEqual(pending_frames, 2)
                        # Iris returns an input slot before any CAPTURE frame.
                        return [], [100], []
                    self.assertEqual(writers, [])
                    return [100], [], []

                def fake_ioctl(fd: int, req: int, arg: object) -> int:
                    nonlocal pending_frames, eos_received
                    if req == dec_mod.DMA_BUF_IOCTL_SYNC:
                        return 0
                    if fd == 101 and req == dec_mod.DMA_HEAP_IOCTL_ALLOC:
                        assert isinstance(arg, dec_mod.DmaHeapAllocationData)
                        dfd = next_fd[0]
                        next_fd[0] += 1
                        arg.fd = dfd
                        open_fds.add(dfd)
                        return 0
                    if req == dec_mod.VIDIOC_QUERYCAP:
                        assert isinstance(arg, dec_mod.V4L2Capability)
                        arg.driver = driver.encode()
                        arg.card = b"Iris Decoder" if iris else b"Qualcomm Venus"
                        if failure == "Iris Encoder":
                            arg.card = b"Iris Encoder"
                        return 0
                    if req == dec_mod.VIDIOC_SUBSCRIBE_EVENT:
                        self.assertTrue(iris)
                        self.assertEqual(arg.type, dec_mod.V4L2_EVENT_SOURCE_CHANGE)
                        self.assertFalse(queued_out)
                        events.append(("SUBSCRIBE", arg.type))
                        return 0
                    if req == dec_mod.VIDIOC_DQEVENT:
                        self.assertIn(("SUBSCRIBE", dec_mod.V4L2_EVENT_SOURCE_CHANGE), events)
                        arg.type = dec_mod.V4L2_EVENT_SOURCE_CHANGE
                        arg.u.changes = dec_mod.V4L2_EVENT_SRC_CH_RESOLUTION
                        events.append(("DQEVENT", arg.type))
                        return 0
                    if req == dec_mod.VIDIOC_S_FMT:
                        assert isinstance(arg, dec_mod.V4L2Format)
                        if arg.type == dec_mod.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                            if arg.fmt.pix_mp.pixelformat != cap_fcc:
                                raise OSError(errno.EINVAL, "unsupported capture fourcc")
                            cap_fmt_selected[0] = int(arg.fmt.pix_mp.pixelformat)
                        return 0
                    if req == dec_mod.VIDIOC_G_FMT:
                        assert isinstance(arg, dec_mod.V4L2Format)
                        if iris:
                            self.assertIn(("DQEVENT", dec_mod.V4L2_EVENT_SOURCE_CHANGE), events)
                        arg.fmt.pix_mp.width = 8
                        arg.fmt.pix_mp.height = 6
                        arg.fmt.pix_mp.pixelformat = dec_mod.fourcc("P010") if failure == "P010" else cap_fcc
                        arg.fmt.pix_mp.num_planes = cap_planes
                        arg.fmt.pix_mp.plane_fmt[0].bytesperline = 8
                        arg.fmt.pix_mp.plane_fmt[0].sizeimage = 8 * 6 * (3 // 2 if cap_planes == 1 else 1) if cap_planes == 2 else 8 * 6 * 3 // 2
                        if cap_planes == 2:
                            arg.fmt.pix_mp.plane_fmt[0].sizeimage = 8 * 6
                            arg.fmt.pix_mp.plane_fmt[1].bytesperline = 8
                            arg.fmt.pix_mp.plane_fmt[1].sizeimage = 8 * 3
                        return 0
                    if req == dec_mod.VIDIOC_G_SELECTION:
                        assert isinstance(arg, dec_mod.V4L2Selection)
                        arg.r.left, arg.r.top, arg.r.width, arg.r.height = 0, 0, 6, 4
                        return 0
                    if req == dec_mod.VIDIOC_G_CTRL:
                        assert isinstance(arg, dec_mod.V4L2Control)
                        arg.value = 2
                        return 0
                    if req == dec_mod.VIDIOC_S_CTRL:
                        assert isinstance(arg, dec_mod.V4L2Control)
                        events.append(("S_CTRL", int(arg.id)))
                        return 0
                    if req == dec_mod.VIDIOC_REQBUFS:
                        assert isinstance(arg, dec_mod.V4L2RequestBuffers)
                        arg.count = 2
                        return 0
                    if req in (dec_mod.VIDIOC_STREAMON, dec_mod.VIDIOC_STREAMOFF):
                        if req == dec_mod.VIDIOC_STREAMON:
                            events.append(("STREAMON", arg.value))
                        return 0
                    if req == dec_mod.VIDIOC_QBUF:
                        assert isinstance(arg, dec_mod.V4L2Buffer)
                        if arg.type == dec_mod.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                            queued_out.append(int(arg.index))
                            pending_frames += 1
                        else:
                            pfds = [int(arg.m.planes[i].m.fd) for i in range(int(arg.length))]
                            queued_cap.append((int(arg.index), pfds))
                        return 0
                    if req == dec_mod.VIDIOC_DECODER_CMD:
                        assert isinstance(arg, dec_mod.V4L2DecoderCmd)
                        events.append(("DECODER_CMD", int(arg.cmd)))
                        eos_received = True
                        return 0
                    if req == dec_mod.VIDIOC_DQBUF:
                        assert isinstance(arg, dec_mod.V4L2Buffer)
                        if arg.type == dec_mod.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                            if not queued_out or (iris and pending_frames < 2):
                                raise OSError(errno.EAGAIN, "empty out")
                            arg.index = queued_out.pop(0)
                            return 0
                        if pending_frames > 0 and queued_cap:
                            c_idx, pfds = queued_cap.pop(0)
                            arg.index = c_idx
                            if failure == "V4L2_BUF_FLAG_ERROR":
                                arg.flags = dec_mod.V4L2_BUF_FLAG_ERROR
                                return 0
                            if iris and ("EMPTY", None) not in events:
                                events.append(("EMPTY", None))
                                return 0
                            pending_frames -= 1
                            y_bytes = b"".join(y_rows)
                            uv_bytes = b"".join(uv_rows)
                            if cap_planes == 1:
                                mmaps[pfds[0]][0 : len(y_bytes) + len(uv_bytes)] = y_bytes + uv_bytes
                                arg.m.planes[0].bytesused = len(y_bytes) + len(uv_bytes)
                            else:
                                mmaps[pfds[0]][0 : len(y_bytes)] = y_bytes
                                mmaps[pfds[1]][0 : len(uv_bytes)] = uv_bytes
                                arg.m.planes[0].bytesused = len(y_bytes)
                                arg.m.planes[1].bytesused = len(uv_bytes)
                            arg.flags = dec_mod.V4L2_BUF_FLAG_LAST if (eos_received and pending_frames == 0) else 0
                            return 0
                        if eos_received:
                            raise OSError(errno.EPIPE, "eos")
                        raise OSError(errno.EAGAIN, "empty cap")
                    raise OSError(errno.ENOTTY, f"unexpected ioctl {req:#x}")

                out_stream = io.BytesIO()
                with (
                    mock.patch.object(dec_mod.os, "open", side_effect=fake_open),
                    mock.patch.object(dec_mod.os, "close", side_effect=fake_close),
                    mock.patch.object(dec_mod, "_ioctl", side_effect=fake_ioctl),
                    mock.patch.object(dec_mod, "_mmap_dmabuf", side_effect=fake_mmap),
                    mock.patch.object(dec_mod, "_select_readable", return_value=True),
                    mock.patch.object(dec_mod.select, "select", side_effect=fake_select),
                ):
                    aus = [b"\x00\x00\x00\x01\x65\x88", b"\x00\x00\x00\x01\x41\x9a"]
                    if iris:
                        aus.append(aus[-1])
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, failure):
                            dec_mod.decode_access_units(aus, "h264", device="/dev/video32", out_stream=out_stream)
                        self.assertEqual(open_fds, set())
                        self.assertEqual(out_stream.getvalue(), b"")
                        continue
                    stats = dec_mod.decode_access_units(
                        aus,
                        "h264",
                        device="/dev/video32",
                        out_stream=out_stream,
                    )

                self.assertEqual(stats["driver"], driver)
                self.assertEqual(stats["capture_format"], cap_fmt_name)
                self.assertEqual(stats["decoded_frames"], len(aus))
                self.assertEqual(out_stream.getvalue(), expected * len(aus))
                self.assertIn(("DECODER_CMD", dec_mod.V4L2_DEC_CMD_STOP), events)
                # Exynos private SRC_BUF_FLAG must never be sent to Qualcomm.
                self.assertNotIn(("S_CTRL", dec_mod.V4L2_CID_MPEG_VIDEO_SRC_BUF_FLAG), events)
                self.assertEqual(open_fds, set())

    def test_dynamic_v4l2_discovery_and_tensor_g5_vpu_bigo_jpu_diagnostics(self) -> None:
        self.assertNotIn(b"\r", JPG_PATH.read_bytes(), "CRLF detected in hw-jpeg")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. GS101 layout: skips -secure nodes, finds video6 (dec), video7 (enc), video12 (smfc jpeg)
            gs_sys = root / "gs_sys"
            gs_dev = root / "gs_dev"
            gs_dev.mkdir()

            def _add_v4l2(sys_r: pathlib.Path, dev_r: pathlib.Path, vid: str, name: str, drv: str) -> None:
                (dev_r / vid).write_text("", encoding="utf-8")
                vdir = sys_r / "class" / "video4linux" / vid
                (vdir / "device").mkdir(parents=True)
                (vdir / "name").write_text(f"{name}\n", encoding="utf-8")
                ddir = sys_r / "drivers" / drv
                ddir.mkdir(parents=True, exist_ok=True)
                (vdir / "device" / "driver").symlink_to(ddir)

            _add_v4l2(gs_sys, gs_dev, "video8", "s5p-mfc-dec-secure", "s5p-mfc")
            _add_v4l2(gs_sys, gs_dev, "video6", "s5p-mfc-dec", "s5p-mfc")
            _add_v4l2(gs_sys, gs_dev, "video7", "s5p-mfc-enc", "s5p-mfc")
            _add_v4l2(gs_sys, gs_dev, "video12", "1c700000.smfc", "exynos-jpeg")

            self.assertEqual(
                dec_mod.resolve_decoder_device(
                    None, sysfs_root=gs_sys, dev_dir=gs_dev, proc_modules=root / "no_m", vendor_root=root / "no_v", probe_ioctl=False
                ),
                str(gs_dev / "video6"),
            )
            self.assertEqual(
                jpg_mod.resolve_jpeg_device(
                    None, sysfs_root=gs_sys, dev_dir=gs_dev, proc_modules=root / "no_m", vendor_root=root / "no_v", probe_ioctl=False
                ),
                str(gs_dev / "video12"),
            )

            # 2. Pixel 10 Pro Fold (rango / Tensor G5): custom ioctl drivers (vpu_codec, video_codec, jpu_codec)
            g5_sys = root / "g5_sys"
            g5_dev = root / "g5_dev"
            g5_dev.mkdir()
            (g5_sys / "class" / "vpu_codec" / "vpu_codec").mkdir(parents=True)
            (g5_dev / "vpu_codec").write_text("", encoding="utf-8")
            (g5_sys / "class" / "video_codec" / "bigo").mkdir(parents=True)
            (g5_dev / "bigo").write_text("", encoding="utf-8")
            (g5_sys / "class" / "jpu_codec" / "jpu").mkdir(parents=True)
            (g5_dev / "jpu").write_text("", encoding="utf-8")
            g5_mods = root / "g5_mods"
            g5_mods.write_text(
                "vpu 122880 0 - Live 0x0\nbigo 65536 0 - Live 0x0\njpu 32768 0 - Live 0x0\n",
                encoding="utf-8",
            )
            g5_vendor = root / "g5_vendor"
            (g5_vendor / "lib64").mkdir(parents=True)
            (g5_vendor / "bin" / "hw").mkdir(parents=True)
            (g5_vendor / "lib64" / "libgc2_vdi_vpu.so").write_bytes(b"\x7fELF")
            (g5_vendor / "bin" / "hw" / "google.hardware.media.c2@3.0-service").write_bytes(b"\x7fELF")
            (g5_vendor / "lib64" / "libhwjpeg.so").write_bytes(b"\x7fELF")

            no_worker_dir = root / "no_vpu_worker"
            dec_info = dec_mod.discover_video_backends(
                sysfs_root=g5_sys,
                dev_dir=g5_dev,
                proc_modules=g5_mods,
                vendor_root=g5_vendor,
                vpu_lib_dir=no_worker_dir,
                probe_ioctl=False,
            )
            self.assertEqual(dec_info["backend"], "tensor-g5-custom")
            self.assertTrue(dec_info["tensor_g5"]["vpu"]["present"])
            self.assertTrue(dec_info["tensor_g5"]["bigocean"]["present"])
            self.assertTrue(dec_info["tensor_g5"]["jpu"]["present"])
            self.assertTrue(dec_info["tensor_g5"]["jpu"]["libhwjpeg_present"])

            with self.assertRaises(RuntimeError) as dec_ctx:
                dec_mod.resolve_decoder_device(
                    None,
                    sysfs_root=g5_sys,
                    dev_dir=g5_dev,
                    proc_modules=g5_mods,
                    vendor_root=g5_vendor,
                    vpu_lib_dir=no_worker_dir,
                    probe_ioctl=False,
                )
            self.assertIn("vpu_codec", str(dec_ctx.exception))
            self.assertIn("bigo", str(dec_ctx.exception))
            self.assertIn("libgc2_vdi_vpu.so", str(dec_ctx.exception))

            # With headless-vpu-worker present, mfc-decode selects wave6-vpu automatically
            vpu_lib = root / "vpu_lib"
            vpu_lib.mkdir()
            (vpu_lib / "headless-vpu-worker").write_bytes(b"\x7fELF")
            w6_dec_info = dec_mod.discover_video_backends(
                sysfs_root=g5_sys,
                dev_dir=g5_dev,
                proc_modules=g5_mods,
                vendor_root=g5_vendor,
                vpu_lib_dir=vpu_lib,
                probe_ioctl=False,
            )
            self.assertEqual(w6_dec_info["backend"], "wave6-vpu")
            self.assertTrue(w6_dec_info["wave6_vpu"]["ready"])
            self.assertEqual(
                dec_mod.resolve_decoder_device(
                    None,
                    sysfs_root=g5_sys,
                    dev_dir=g5_dev,
                    proc_modules=g5_mods,
                    vendor_root=g5_vendor,
                    vpu_lib_dir=vpu_lib,
                    probe_ioctl=False,
                ),
                str(g5_dev / "vpu_codec"),
            )

            with self.assertRaises(RuntimeError) as jpg_ctx:
                jpg_mod.resolve_jpeg_device(
                    None,
                    sysfs_root=g5_sys,
                    dev_dir=g5_dev,
                    proc_modules=g5_mods,
                    vendor_root=g5_vendor,
                    vpu_lib_dir=no_worker_dir,
                    probe_ioctl=False,
                )
            self.assertIn("jpu_codec", str(jpg_ctx.exception))
            self.assertIn("libhwjpeg.so", str(jpg_ctx.exception))

            # CLI `--info --json` (mfc-decode) and `info --json` (hw-jpeg)
            dec_out = io.StringIO()
            with (
                mock.patch.object(dec_mod, "discover_video_backends", return_value=dec_info),
                contextlib.redirect_stdout(dec_out),
            ):
                self.assertEqual(dec_mod.main(["--info", "--json"]), 0)
            self.assertEqual(json.loads(dec_out.getvalue())["backend"], "tensor-g5-custom")

            jpg_out = io.StringIO()
            with (
                mock.patch.object(jpg_mod, "discover_video_backends", return_value=dec_info),
                contextlib.redirect_stdout(jpg_out),
            ):
                self.assertEqual(jpg_mod.main(["info", "--json"]), 0)
            self.assertEqual(json.loads(jpg_out.getvalue())["backend"], "tensor-g5-custom")


class TestUdevHwAccessRules(unittest.TestCase):
    def test_preserves_kvm_and_exynos_mfc_rules_and_adds_tensor_g5_subsystems(self) -> None:
        raw = UDEV_HW_RULES_PATH.read_bytes()
        self.assertNotIn(b"\r", raw, "CRLF detected in 90-headless-hw-access.rules")
        lines = [ln.strip() for ln in raw.decode("utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]

        # Existing Pixel 6 / 6 Pro rules preserved verbatim
        self.assertIn('KERNEL=="kvm", SUBSYSTEM=="misc", GROUP="kvm", MODE="0660"', lines)
        self.assertIn(
            'SUBSYSTEM=="video4linux", DRIVERS=="s5p-mfc", ATTR{name}=="*-secure*", OWNER="root", GROUP="root", MODE="0600"',
            lines,
        )

        # Tensor G5 accelerator & custom ioctl codec class rules
        for subsys in ("edgetpu", "gxp", "vpu_codec", "video_codec", "jpu_codec"):
            self.assertIn(f'SUBSYSTEM=="{subsys}", GROUP="video", MODE="0660"', lines)


if __name__ == "__main__":
    unittest.main()
