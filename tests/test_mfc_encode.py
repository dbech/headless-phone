#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/bin/mfc-encode."""

from __future__ import annotations

from collections import deque
import contextlib
import ctypes
import errno
import importlib.machinery
import importlib.util
import io
import json
import mmap
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "mfc-encode"

_loader = importlib.machinery.SourceFileLoader("headless_mfc_encode", str(SCRIPT_PATH))
_spec = importlib.util.spec_from_file_location("headless_mfc_encode", SCRIPT_PATH, loader=_loader)
assert _spec and _spec.loader
mfc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mfc
_spec.loader.exec_module(mfc)

V4L2_CID_MPEG_VIDEO_B_FRAMES = 0x009909CA


class _FakeMmap:
    """In-memory stand-in for a DMA-BUF mmap with explicit close tracking."""

    def __init__(self, size: int) -> None:
        self.buf = bytearray(size)
        self.closed = False

    def __getitem__(self, key: slice) -> bytes:
        if self.closed:
            raise ValueError("mmap closed")
        return bytes(self.buf[key])

    def __setitem__(self, key: slice, value: bytes | bytearray | memoryview) -> None:
        if self.closed:
            raise ValueError("mmap closed")
        self.buf[key] = value

    def close(self) -> None:
        self.closed = True


class _FakeMfcDriver:
    """Simulates Samsung Exynos MFC v14 (/dev/video7) + /dev/dma_heap/system."""

    def __init__(
        self,
        *,
        driver_name: bytes = b"exynos-mfc",
        card_name: bytes = b"s5p-mfc-enc",
        stride_pad: int = 32,
        pipeline_delay: int = 2,
        reject_ctrl_ids: set[int] | None = None,
        s_parm_errno: int | None = None,
        stop_errno: int | None = None,
        eos_mode: str = "flag_last",  # "flag_last" | "empty_last" | "zero_bytes_no_last" | "epipe" | "no_eos"
        fail_alloc_on_call: int | None = None,
        fail_qbuf_out_on_frame: int | None = None,
        flag_error_on_out_frame: int | None = None,
        flag_error_on_cap_packet: int | None = None,
        pollerr_on_drain: bool = False,
    ) -> None:
        self.driver_name = driver_name
        self.card_name = card_name
        self.stride_pad = stride_pad
        self.pipeline_delay = pipeline_delay
        self.reject_ctrl_ids = set(reject_ctrl_ids or ())
        self.s_parm_errno = s_parm_errno
        self.stop_errno = stop_errno
        self.eos_mode = eos_mode
        self.fail_alloc_on_call = fail_alloc_on_call
        self.fail_qbuf_out_on_frame = fail_qbuf_out_on_frame
        self.flag_error_on_out_frame = flag_error_on_out_frame
        self.flag_error_on_cap_packet = flag_error_on_cap_packet
        self.pollerr_on_drain = pollerr_on_drain
        self._out_dq_count = 0
        self._cap_dq_count = 0

        self.video_fd = 100
        self.heap_fd = 101
        self._next_dmabuf_fd = 200
        self._alloc_calls = 0

        self.open_fds: set[int] = set()
        self.closed_fds: list[int] = []
        self.mmaps_by_fd: dict[int, _FakeMmap] = {}
        self.dmabuf_sizes: dict[int, int] = {}

        self.events: list[tuple[str, object]] = []
        self.ctrls_set: dict[int, int] = {}
        self.ctrl_attempts: list[tuple[int, int]] = []
        self.out_fmt_set = False
        self.cap_fmt_set = False
        self.width = 0
        self.height = 0
        self.y_stride = 0
        self.uv_stride = 0
        self.out_streaming = False
        self.cap_streaming = False
        self.stop_cmd_received = False

        self.out_q_count = 0
        self.cap_q_count = 0
        self.queued_cap_slots: deque[tuple[int, int]] = deque()  # (index, fd)
        self.ready_out_indices: deque[int] = deque()
        self.pending_frames: deque[bytes] = deque()
        self.ready_cap_packets: deque[tuple[bytes, bool]] = deque()
        self.captured_input_y_rows: list[bytes] = []
        self.frames_queued = 0
        self._epipe_armed = False

    def open(self, path: str, flags: int) -> int:
        if path == mfc.DEFAULT_DEVICE or path.startswith("/dev/video"):
            fd = self.video_fd
        elif path == mfc.DEFAULT_DMA_HEAP or "dma_heap" in path:
            fd = self.heap_fd
        else:
            raise OSError(errno.ENOENT, f"unexpected device {path}")
        self.open_fds.add(fd)
        self.events.append(("open", path))
        return fd

    def close(self, fd: int) -> None:
        self.open_fds.discard(fd)
        self.closed_fds.append(fd)
        self.events.append(("close", fd))

    def mmap(self, fd: int, size: int) -> _FakeMmap:
        if fd not in self.open_fds:
            raise OSError(errno.EBADF, "bad dmabuf fd")
        if size > self.dmabuf_sizes[fd]:
            raise OSError(errno.EINVAL, "mmap larger than dmabuf")
        mm = _FakeMmap(size)
        self.mmaps_by_fd[fd] = mm
        return mm

    def poll(self, fd: int, events: int, timeout_ms: int) -> int:
        revents = 0
        if self.ready_out_indices:
            revents |= mfc.POLLOUT
        if self.ready_cap_packets or self._epipe_armed:
            revents |= mfc.POLLIN
        if self.pollerr_on_drain and self.stop_cmd_received and not self.ready_cap_packets:
            revents |= mfc.POLLERR
        return revents

    def _emit_packet_for(self, token: bytes, is_last: bool) -> None:
        self.ready_cap_packets.append((token, is_last))

    def ioctl(self, fd: int, req: int, arg: object) -> int:
        if req == mfc.DMA_BUF_IOCTL_SYNC:
            return 0

        if fd == self.heap_fd:
            if req != mfc.DMA_HEAP_IOCTL_ALLOC:
                raise OSError(errno.ENOTTY, "unexpected heap ioctl")
            assert isinstance(arg, mfc.DmaHeapAllocationData)
            self._alloc_calls += 1
            if self.fail_alloc_on_call == self._alloc_calls:
                raise OSError(errno.ENOMEM, "simulated heap exhaustion")
            if arg.len == 0 or (arg.len % mfc.PAGE_SIZE) != 0:
                raise OSError(errno.EINVAL, "dma-buf size must be page-aligned")
            dmabuf_fd = self._next_dmabuf_fd
            self._next_dmabuf_fd += 1
            arg.fd = dmabuf_fd
            self.open_fds.add(dmabuf_fd)
            self.dmabuf_sizes[dmabuf_fd] = int(arg.len)
            self.events.append(("DMA_HEAP_ALLOC", int(arg.len)))
            return 0

        if fd != self.video_fd:
            raise OSError(errno.EBADF, f"unknown fd {fd}")

        if req == mfc.VIDIOC_QUERYCAP:
            assert isinstance(arg, mfc.V4L2Capability)
            arg.driver = self.driver_name
            arg.card = self.card_name
            self.events.append(("QUERYCAP", None))
            return 0

        if req == mfc.VIDIOC_S_FMT:
            assert isinstance(arg, mfc.V4L2Format)
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                if arg.fmt.pix_mp.pixelformat != mfc.PIX_FMT_NV12M:
                    raise OSError(errno.EINVAL, "expected NM12 on OUT_MPLANE")
                self.width = int(arg.fmt.pix_mp.width)
                self.height = int(arg.fmt.pix_mp.height)
                self.y_stride = self.width + self.stride_pad
                self.uv_stride = self.width + self.stride_pad
                self.out_fmt_set = True
                self.events.append(("S_FMT", "OUT"))
                return 0
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                # Strict MFC v14 ordering check!
                if not self.out_fmt_set:
                    raise OSError(errno.EINVAL, "MFC requires OUT_MPLANE S_FMT before CAP_MPLANE S_FMT")
                self.cap_fmt_set = True
                self.events.append(("S_FMT", "CAP"))
                return 0
            raise OSError(errno.EINVAL, f"unexpected S_FMT type {arg.type}")

        if req == mfc.VIDIOC_G_FMT:
            assert isinstance(arg, mfc.V4L2Format)
            if arg.type != mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE or not self.out_fmt_set:
                raise OSError(errno.EINVAL, "G_FMT requires configured OUT_MPLANE")
            arg.fmt.pix_mp.width = self.width
            arg.fmt.pix_mp.height = self.height
            arg.fmt.pix_mp.pixelformat = mfc.PIX_FMT_NV12M
            arg.fmt.pix_mp.num_planes = 2
            arg.fmt.pix_mp.plane_fmt[0].bytesperline = self.y_stride
            arg.fmt.pix_mp.plane_fmt[0].sizeimage = self.y_stride * self.height
            arg.fmt.pix_mp.plane_fmt[1].bytesperline = self.uv_stride
            arg.fmt.pix_mp.plane_fmt[1].sizeimage = self.uv_stride * (self.height // 2)
            self.events.append(("G_FMT", "OUT"))
            return 0

        if req == mfc.VIDIOC_S_PARM:
            assert isinstance(arg, mfc.V4L2StreamParm)
            self.events.append(
                (
                    "S_PARM",
                    (arg.parm.output.timeperframe.numerator, arg.parm.output.timeperframe.denominator),
                )
            )
            if self.s_parm_errno is not None:
                raise OSError(self.s_parm_errno, "S_PARM unsupported")
            return 0

        if req == mfc.VIDIOC_S_CTRL:
            assert isinstance(arg, mfc.V4L2Control)
            self.ctrl_attempts.append((int(arg.id), int(arg.value)))
            if arg.id in self.reject_ctrl_ids:
                raise OSError(errno.EINVAL, f"unsupported control {arg.id:#x}")
            self.ctrls_set[int(arg.id)] = int(arg.value)
            self.events.append(("S_CTRL", (int(arg.id), int(arg.value))))
            return 0

        if req == mfc.VIDIOC_REQBUFS:
            assert isinstance(arg, mfc.V4L2RequestBuffers)
            if arg.memory != mfc.V4L2_MEMORY_DMABUF:
                raise OSError(errno.EINVAL, "MFC rejects non-DMABUF memory type")
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                self.out_q_count = int(arg.count)
                self.events.append(("REQBUFS", ("OUT", int(arg.memory), int(arg.count))))
                return 0
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                self.cap_q_count = int(arg.count)
                self.events.append(("REQBUFS", ("CAP", int(arg.memory), int(arg.count))))
                return 0
            raise OSError(errno.EINVAL, "bad REQBUFS type")

        if req == mfc.VIDIOC_STREAMON:
            assert isinstance(arg, ctypes.c_int32)
            if arg.value == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                self.cap_streaming = True
                self.events.append(("STREAMON", "CAP"))
                return 0
            if arg.value == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                self.out_streaming = True
                self.events.append(("STREAMON", "OUT"))
                return 0
            raise OSError(errno.EINVAL, "bad STREAMON type")

        if req == mfc.VIDIOC_STREAMOFF:
            assert isinstance(arg, ctypes.c_int32)
            if arg.value == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                self.cap_streaming = False
                self.events.append(("STREAMOFF", "CAP"))
                return 0
            if arg.value == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                self.out_streaming = False
                self.events.append(("STREAMOFF", "OUT"))
                return 0
            raise OSError(errno.EINVAL, "bad STREAMOFF type")

        if req == mfc.VIDIOC_QBUF:
            assert isinstance(arg, mfc.V4L2Buffer)
            if arg.memory != mfc.V4L2_MEMORY_DMABUF:
                raise OSError(errno.EINVAL, "QBUF requires V4L2_MEMORY_DMABUF")
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                cap_fd = int(arg.m.planes[0].m.fd)
                self.queued_cap_slots.append((int(arg.index), cap_fd))
                return 0
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                self.frames_queued += 1
                if self.fail_qbuf_out_on_frame == self.frames_queued:
                    raise OSError(errno.EIO, "simulated hardware hang on QBUF")
                y_fd = int(arg.m.planes[0].m.fd)
                y_mm = self.mmaps_by_fd[y_fd]
                # Verify first row of Y plane from strided DMA-BUF
                first_row = y_mm[0 : self.width]
                self.captured_input_y_rows.append(first_row)
                frame_id = self.frames_queued - 1
                self.pending_frames.append(f"PKT[{frame_id:03d}:{first_row[0]:02x}]".encode("ascii"))
                self.ready_out_indices.append(int(arg.index))
                if len(self.pending_frames) > self.pipeline_delay:
                    self._emit_packet_for(self.pending_frames.popleft(), is_last=False)
                return 0
            raise OSError(errno.EINVAL, "bad QBUF type")

        if req == mfc.VIDIOC_DQBUF:
            assert isinstance(arg, mfc.V4L2Buffer)
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                if not self.ready_out_indices:
                    raise OSError(errno.EAGAIN, "no OUT buffer ready")
                arg.index = self.ready_out_indices.popleft()
                self._out_dq_count += 1
                arg.flags = (
                    mfc.V4L2_BUF_FLAG_ERROR
                    if self.flag_error_on_out_frame == self._out_dq_count
                    else 0
                )
                return 0
            if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                if not self.ready_cap_packets:
                    if self._epipe_armed:
                        raise OSError(errno.EPIPE, "EOS reached")
                    raise OSError(errno.EAGAIN, "no CAP buffer ready")
                if not self.queued_cap_slots:
                    raise OSError(errno.EAGAIN, "no CAP buffer queued")
                payload, is_last = self.ready_cap_packets.popleft()
                cap_idx, cap_fd = self.queued_cap_slots.popleft()
                cap_mm = self.mmaps_by_fd[cap_fd]
                if payload:
                    cap_mm[0 : len(payload)] = payload
                arg.index = cap_idx
                self._cap_dq_count += 1
                arg.flags = mfc.V4L2_BUF_FLAG_LAST if is_last else 0
                if self.flag_error_on_cap_packet == self._cap_dq_count:
                    arg.flags |= mfc.V4L2_BUF_FLAG_ERROR
                arg.m.planes[0].bytesused = len(payload)
                arg.m.planes[0].data_offset = 0
                if not self.ready_cap_packets and self.stop_cmd_received and self.eos_mode == "epipe":
                    self._epipe_armed = True
                return 0
            raise OSError(errno.EINVAL, "bad DQBUF type")

        if req == mfc.VIDIOC_ENCODER_CMD:
            assert isinstance(arg, mfc.V4L2EncoderCmd)
            self.events.append(("ENCODER_CMD", int(arg.cmd)))
            if self.stop_errno is not None:
                # Even if ENCODER_CMD is rejected, flush pending packets so timeout-drain gets them
                while self.pending_frames:
                    self._emit_packet_for(self.pending_frames.popleft(), is_last=False)
                raise OSError(self.stop_errno, "ENCODER_CMD unsupported")
            if arg.cmd != mfc.V4L2_ENC_CMD_STOP:
                raise OSError(errno.EINVAL, f"unexpected encoder cmd {arg.cmd}")
            self.stop_cmd_received = True
            pending = list(self.pending_frames)
            self.pending_frames.clear()
            if self.eos_mode == "flag_last":
                for i, pkt in enumerate(pending):
                    self._emit_packet_for(pkt, is_last=(i == len(pending) - 1))
                if not pending:
                    self._emit_packet_for(b"", is_last=True)
            elif self.eos_mode == "empty_last":
                for pkt in pending:
                    self._emit_packet_for(pkt, is_last=False)
                self._emit_packet_for(b"", is_last=True)
            elif self.eos_mode == "zero_bytes_no_last":
                for pkt in pending:
                    self._emit_packet_for(pkt, is_last=False)
                self._emit_packet_for(b"", is_last=False)
            elif self.eos_mode == "no_eos":
                for pkt in pending:
                    self._emit_packet_for(pkt, is_last=False)
            elif self.eos_mode == "epipe":
                for pkt in pending:
                    self._emit_packet_for(pkt, is_last=False)
                if not pending:
                    self._epipe_armed = True
            return 0

        raise OSError(errno.ENOTTY, f"unhandled ioctl {req:#x}")


class TestAbiAndHelpers(unittest.TestCase):
    @unittest.skipIf(ctypes.sizeof(ctypes.c_void_p) != 8, "64-bit V4L2 ABI test requires 64-bit pointers")
    def test_v4l2_and_dmabuf_struct_sizes_and_offsets(self) -> None:
        mfc.verify_v4l2_abi_sizes()
        self.assertEqual(ctypes.sizeof(mfc.DmaHeapAllocationData), 24)
        self.assertEqual(ctypes.sizeof(mfc.V4L2Capability), 104)
        self.assertEqual(ctypes.sizeof(mfc.V4L2PlanePixFormat), 20)
        self.assertEqual(ctypes.sizeof(mfc.V4L2PixFormatMplane), 192)
        self.assertEqual(ctypes.sizeof(mfc.V4L2Format), 208)
        self.assertEqual(ctypes.sizeof(mfc.V4L2RequestBuffers), 20)
        self.assertEqual(ctypes.sizeof(mfc.V4L2Plane), 64)
        self.assertEqual(ctypes.sizeof(mfc.V4L2Buffer), 88)
        self.assertEqual(ctypes.sizeof(mfc.V4L2Control), 8)
        self.assertEqual(ctypes.sizeof(mfc.V4L2StreamParm), 204)
        self.assertEqual(ctypes.sizeof(mfc.V4L2EncoderCmd), 40)
        self.assertEqual(ctypes.sizeof(mfc.V4L2Selection), 64)
        self.assertEqual(mfc.V4L2Selection.width.offset, 20)

        # Verify ioctl numbers match _IOC(dir, type, nr, sizeof(struct))
        def _ioc(direction: int, typ: str, nr: int, size: int) -> int:
            return (direction << 30) | (size << 16) | (ord(typ) << 8) | nr

        self.assertEqual(mfc.DMA_HEAP_IOCTL_ALLOC, _ioc(3, "H", 0, ctypes.sizeof(mfc.DmaHeapAllocationData)))
        self.assertEqual(mfc.VIDIOC_QUERYCAP, _ioc(2, "V", 0, ctypes.sizeof(mfc.V4L2Capability)))
        self.assertEqual(mfc.VIDIOC_G_FMT, _ioc(3, "V", 4, ctypes.sizeof(mfc.V4L2Format)))
        self.assertEqual(mfc.VIDIOC_S_SELECTION, _ioc(3, "V", 95, ctypes.sizeof(mfc.V4L2Selection)))
        self.assertEqual(mfc.VIDIOC_S_FMT, _ioc(3, "V", 5, ctypes.sizeof(mfc.V4L2Format)))
        self.assertEqual(mfc.VIDIOC_REQBUFS, _ioc(3, "V", 8, ctypes.sizeof(mfc.V4L2RequestBuffers)))
        self.assertEqual(mfc.VIDIOC_QBUF, _ioc(3, "V", 15, ctypes.sizeof(mfc.V4L2Buffer)))
        self.assertEqual(mfc.VIDIOC_DQBUF, _ioc(3, "V", 17, ctypes.sizeof(mfc.V4L2Buffer)))
        self.assertEqual(mfc.VIDIOC_STREAMON, _ioc(1, "V", 18, 4))
        self.assertEqual(mfc.VIDIOC_STREAMOFF, _ioc(1, "V", 19, 4))
        self.assertEqual(mfc.VIDIOC_S_PARM, _ioc(3, "V", 22, ctypes.sizeof(mfc.V4L2StreamParm)))
        self.assertEqual(mfc.VIDIOC_S_CTRL, _ioc(3, "V", 28, ctypes.sizeof(mfc.V4L2Control)))
        self.assertEqual(mfc.VIDIOC_ENCODER_CMD, _ioc(3, "V", 77, ctypes.sizeof(mfc.V4L2EncoderCmd)))

        # Verify standard V4L2 and GS101 Exynos MFC encoder CID constants
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_GOP_SIZE, 0x009909CB)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE, 0x009909CC)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_BITRATE, 0x009909CF)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE, 0x009909D7)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_HEADER_MODE, 0x009909D8)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM, 0x00990A63)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE, 0x00990A65)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE, 0x00990A6B)
        self.assertEqual(mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CAVLC, 0)
        self.assertEqual(mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CABAC, 1)
        self.assertEqual(mfc.V4L2_MPEG_VIDEO_H264_PROFILE_BASELINE, 0)
        self.assertEqual(mfc.V4L2_MPEG_VIDEO_H264_PROFILE_MAIN, 2)
        self.assertEqual(mfc.V4L2_MPEG_VIDEO_H264_PROFILE_HIGH, 4)
        self.assertEqual(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, 0x00990900 + 644)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_H264_FPS, 0x00992015)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_H264_PREPEND_SPSPPS_TO_IDR, 0x0099202E)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_VP8_FPS, 0x0099203D)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_HEVC_FPS, 0x0099207A)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_HEVC_REFRESH_TYPE, 0x00992082)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_HEVC_REFRESH_PERIOD, 0x00992083)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_HEVC_PREPEND_SPSPPS_TO_IDR, 0x00992099)
        self.assertEqual(mfc.V4L2_CID_MPEG_MFC_VP9_FPS, 0x009920A4)

    def test_fourcc_helpers(self) -> None:
        self.assertEqual(mfc.fourcc("NM12"), 0x32314D4E)
        self.assertEqual(mfc.fourcc_to_str(mfc.PIX_FMT_NV12M), "NM12")
        self.assertEqual(mfc.fourcc_to_str(mfc.CODEC_FOURCC["h264"]), "H264")
        self.assertEqual(mfc.fourcc_to_str(mfc.CODEC_FOURCC["hevc"]), "HEVC")
        self.assertEqual(mfc.fourcc_to_str(mfc.CODEC_FOURCC["vp8"]), "VP80")
        self.assertEqual(mfc.fourcc_to_str(mfc.CODEC_FOURCC["vp9"]), "VP90")
        with self.assertRaises(ValueError):
            mfc.fourcc("H26")
        with self.assertRaises(ValueError):
            mfc.fourcc("H2645")
        with self.assertRaises(ValueError):
            mfc.fourcc("H26\u00e9")

    def test_mfc_256_byte_padding_and_capture_sizing(self) -> None:
        # Driver reports raw w*h without trailing 256B pad -> must enforce +256 and >= +4096 page-aligned alloc.
        y_sz, uv_sz, y_alloc, uv_alloc = mfc.compute_mfc_plane_sizes(
            width=1920,
            height=1080,
            y_stride=1920,
            uv_stride=1920,
            driver_y_sizeimage=1920 * 1080,
            driver_uv_sizeimage=1920 * 540,
        )
        self.assertEqual(y_sz, 1920 * 1080 + 256)
        self.assertEqual(uv_sz, 1920 * 540 + 256)
        self.assertEqual(y_alloc % 4096, 0)
        self.assertEqual(uv_alloc % 4096, 0)
        self.assertGreaterEqual(y_alloc, y_sz + 4096)
        self.assertGreaterEqual(uv_alloc, uv_sz + 4096)

        # Driver reports larger MB-aligned sizeimage (e.g. 1920*1088+256) -> honor larger driver sizeimage.
        y_sz2, uv_sz2, y_alloc2, uv_alloc2 = mfc.compute_mfc_plane_sizes(
            width=1920,
            height=1080,
            y_stride=1920,
            uv_stride=1920,
            driver_y_sizeimage=1920 * 1088 + 256,
            driver_uv_sizeimage=1920 * 544 + 256,
        )
        self.assertEqual(y_sz2, 1920 * 1088 + 256)
        self.assertEqual(uv_sz2, 1920 * 544 + 256)
        self.assertGreaterEqual(y_alloc2, y_sz2 + 4096)
        self.assertGreaterEqual(uv_alloc2, uv_sz2 + 4096)

        # Capture buffer sizing: >= 2 MiB for 1080p, >= 8 MiB for 4K.
        cap_1080p = mfc.compute_capture_buf_size(1920, 1080)
        self.assertGreaterEqual(cap_1080p, 2 * 1024 * 1024)
        self.assertEqual(cap_1080p % 4096, 0)

        cap_4k = mfc.compute_capture_buf_size(3840, 2160)
        self.assertGreaterEqual(cap_4k, 8 * 1024 * 1024)
        self.assertGreaterEqual(cap_4k, 3840 * 2160)
        self.assertEqual(cap_4k % 4096, 0)

    def test_pack_nv12_fast_path_and_strided_path(self) -> None:
        w, h = 32, 32
        y_src = bytes(bytearray((row * 7 + col) & 0xFF for row in range(h) for col in range(w)))
        uv_src = bytes(bytearray((0x80 + row * 3 + col) & 0xFF for row in range(h // 2) for col in range(w)))
        frame = y_src + uv_src

        # Fast path (stride == width) with anonymous mmap objects
        with mmap.mmap(-1, w * h + 512) as y_mm, mmap.mmap(-1, w * (h // 2) + 512) as uv_mm:
            mfc.pack_nv12_planes(frame, w, h, y_mm, w, uv_mm, w)
            self.assertEqual(y_mm[0 : w * h], y_src)
            self.assertEqual(uv_mm[0 : w * (h // 2)], uv_src)

        # Padded strided path (y_stride=48, uv_stride=40)
        y_stride, uv_stride = 48, 40
        y_dst = bytearray(b"\xEE" * (y_stride * h + 256))
        uv_dst = bytearray(b"\xDD" * (uv_stride * (h // 2) + 256))
        mfc.pack_nv12_planes(frame, w, h, y_dst, y_stride, uv_dst, uv_stride)

        for row in range(h):
            off = row * y_stride
            self.assertEqual(bytes(y_dst[off : off + w]), y_src[row * w : (row + 1) * w])
            self.assertEqual(bytes(y_dst[off + w : off + y_stride]), b"\xEE" * (y_stride - w))

        for row in range(h // 2):
            off = row * uv_stride
            self.assertEqual(bytes(uv_dst[off : off + w]), uv_src[row * w : (row + 1) * w])
            self.assertEqual(bytes(uv_dst[off + w : off + uv_stride]), b"\xDD" * (uv_stride - w))

        with self.assertRaises(ValueError):
            mfc.pack_nv12_planes(frame[:-1], w, h, y_dst, y_stride, uv_dst, uv_stride)
        with self.assertRaises(ValueError):
            mfc.pack_nv12_planes(frame, w, h, y_dst, w - 2, uv_dst, uv_stride)


class TestCliValidationAndFfmpegBuilders(unittest.TestCase):
    def test_cli_validation_rejects_invalid_inputs(self) -> None:
        parser = mfc.build_arg_parser()

        # Odd width or height
        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--raw-nv12", "-i", "-", "-o", "-", "--width", "641", "--height", "480"]))
        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--raw-nv12", "-i", "-", "-o", "-", "--width", "640", "--height", "481"]))

        # Dimensions < 32
        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--raw-nv12", "-i", "-", "-o", "-", "--width", "30", "--height", "32"]))
        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--raw-nv12", "-i", "-", "-o", "-", "--width", "64", "--height", "16"]))

        # Invalid codec rejected by argparse and validate_args; av1 is accepted (WAVE6 / V4L2 AV01)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["--test-pattern", "-o", "out.mp4", "--codec", "mpeg2"])
        ok_av1 = parser.parse_args(["--test-pattern", "-o", "out.ivf", "--codec", "av1"])
        self.assertEqual(mfc.validate_args(ok_av1), 4_000_000)
        bad_ns = parser.parse_args(["--test-pattern", "-o", "out.mp4"])
        bad_ns.codec = "mpeg2"
        with self.assertRaises(ValueError):
            mfc.validate_args(bad_ns)

        # --h264-profile validation: accepts baseline/main/high for h264, rejects invalid names and non-h264 codecs
        for prof in ("baseline", "main", "high"):
            ok_prof = parser.parse_args(["--test-pattern", "-o", "out.mp4", "--h264-profile", prof])
            self.assertEqual(mfc.validate_args(ok_prof), 4_000_000)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["--test-pattern", "-o", "out.mp4", "--h264-profile", "high10"])
        bad_prof_ns = parser.parse_args(["--test-pattern", "-o", "out.mp4"])
        bad_prof_ns.h264_profile = "extended"
        with self.assertRaises(ValueError):
            mfc.validate_args(bad_prof_ns)
        with self.assertRaises(ValueError):
            mfc.ExynosMfcEncoder(64, 32, "h264", h264_profile="extended")
        for non_h264 in ("hevc", "vp8", "vp9", "av1"):
            # Omitting --h264-profile is valid for non-H.264 codecs
            self.assertEqual(
                mfc.validate_args(parser.parse_args(["--test-pattern", "-o", "out.mkv", "--codec", non_h264])),
                4_000_000,
            )
            # Explicitly passing --h264-profile with a non-H.264 codec is rejected (rc=2 via main)
            with self.assertRaises(ValueError):
                mfc.validate_args(
                    parser.parse_args(
                        ["--test-pattern", "-o", "out.mkv", "--codec", non_h264, "--h264-profile", "high"]
                    )
                )
        err_prof = io.StringIO()
        with contextlib.redirect_stderr(err_prof):
            rc_prof = mfc.main(["--test-pattern", "-o", "out.mkv", "--codec", "hevc", "--h264-profile", "main"])
        self.assertEqual(rc_prof, 2)
        self.assertIn("--h264-profile", err_prof.getvalue())

        # --raw-nv12 requires --width, --height, and --input
        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--raw-nv12", "-i", "in.nv12", "-o", "out.h264"]))
        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--raw-nv12", "-o", "out.h264", "--width", "64", "--height", "64"]))
        with self.assertRaises(ValueError):
            mfc.validate_args(
                parser.parse_args(["--raw-nv12", "--test-pattern", "-o", "out.h264", "--width", "64", "--height", "64"])
            )

        # --test-pattern valid with --duration; invalid with --duration <= 0 or --input
        ok_tp = parser.parse_args(["--test-pattern", "--duration", "4", "--width", "1280", "--height", "720", "-o", "t.mp4"])
        self.assertEqual(mfc.validate_args(ok_tp), 4_000_000)

        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--test-pattern", "--duration", "0", "-o", "t.mp4"]))
        with self.assertRaises(ValueError):
            mfc.validate_args(parser.parse_args(["--test-pattern", "-i", "in.mp4", "-o", "t.mp4"]))

        # Bitrate suffixes & invalid values
        self.assertEqual(mfc.parse_bitrate("4M"), 4_000_000)
        self.assertEqual(mfc.parse_bitrate("2.5m"), 2_500_000)
        self.assertEqual(mfc.parse_bitrate("512k"), 512_000)
        with self.assertRaises(ValueError):
            mfc.parse_bitrate("0")
        with self.assertRaises(ValueError):
            mfc.parse_bitrate("-1M")

        # main() returns exit code 2 on validation errors
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            rc = mfc.main(["--raw-nv12", "-i", "-", "-o", "-", "--width", "63", "--height", "64"])
        self.assertEqual(rc, 2)
        self.assertIn("even integer", stderr_buf.getvalue())

    def test_ffmpeg_decode_and_mux_command_builders(self) -> None:
        # Test pattern decode command
        tp_cmd = mfc.build_ffmpeg_decode_cmd(
            input_path=None,
            width=1280,
            height=720,
            fps=60.0,
            test_pattern=True,
            duration=4.0,
        )
        self.assertIn("lavfi", tp_cmd)
        self.assertIn("testsrc2=size=1280x720:rate=60:duration=4", tp_cmd)
        self.assertEqual(tp_cmd[-5:], ["-pix_fmt", "nv12", "-f", "rawvideo", "pipe:1"])

        # RTSP decode command with explicit -map 0:v:0, scale & duration
        rtsp_cmd = mfc.build_ffmpeg_decode_cmd(
            input_path="rtsp://192.0.2.5/live",
            width=640,
            height=360,
            fps=15.0,
            duration=10.0,
            scale=True,
            force_fps=True,
        )
        self.assertIn("-rtsp_transport", rtsp_cmd)
        self.assertIn("tcp", rtsp_cmd)
        self.assertIn("-map", rtsp_cmd)
        self.assertEqual(rtsp_cmd[rtsp_cmd.index("-map") + 1], "0:v:0")
        self.assertIn("-vf", rtsp_cmd)
        self.assertIn("scale=640:360,fps=15", rtsp_cmd)
        self.assertIn("-t", rtsp_cmd)

        # Container mux with audio copy from local file (.mp4 -> +faststart)
        mux_mp4 = mfc.build_ffmpeg_mux_cmd(
            codec="h264",
            fps=30.0,
            output_path="out.mp4",
            copy_audio_from="clip.mp4",
        )
        self.assertIn("-f", mux_mp4)
        self.assertEqual(mux_mp4[mux_mp4.index("-f") + 1], "h264")
        self.assertIn("-i", mux_mp4)
        self.assertIn("clip.mp4", mux_mp4)
        self.assertIn("1:a?", mux_mp4)
        self.assertIn("-c:a", mux_mp4)
        self.assertIn("-movflags", mux_mp4)
        self.assertIn("+faststart", mux_mp4)
        self.assertEqual(mux_mp4[-1], "out.mp4")

        # Container mux without audio copy (.mkv -> no +faststart, no 1:a?)
        mux_mkv = mfc.build_ffmpeg_mux_cmd(
            codec="hevc",
            fps=24.0,
            output_path="out.mkv",
            copy_audio_from=None,
        )
        self.assertEqual(mux_mkv[mux_mkv.index("-f") + 1], "hevc")
        self.assertNotIn("1:a?", mux_mkv)
        self.assertNotIn("-movflags", mux_mkv)
        self.assertEqual(mux_mkv[-1], "out.mkv")

        # Container vs raw bitstream detection
        for p in ("a.mp4", "a.mkv", "a.ts"):
            self.assertTrue(mfc.is_container_output(p))
        for p in ("a.h264", "a.hevc", "a.264", "a.265", "a.ivf", "-"):
            self.assertFalse(mfc.is_container_output(p))

        # Local file vs URL detection
        self.assertTrue(mfc.is_local_file_input("video.mp4"))
        self.assertFalse(mfc.is_local_file_input("rtsp://host/stream"))
        self.assertFalse(mfc.is_local_file_input("-"))
        self.assertFalse(mfc.is_local_file_input(None))

    def test_probe_media_parses_rational_fps_and_fallbacks(self) -> None:
        fake_stdout = json.dumps(
            {
                "streams": [
                    {
                        "width": 1920,
                        "height": 1080,
                        "avg_frame_rate": "0/0",
                        "r_frame_rate": "30000/1001",
                    }
                ]
            }
        )
        fake_res = mock.Mock(returncode=0, stdout=fake_stdout, stderr="")
        with mock.patch.object(mfc.subprocess, "run", return_value=fake_res):
            w, h, fps = mfc.probe_media("sample.mp4")
        self.assertEqual((w, h), (1920, 1080))
        self.assertAlmostEqual(fps, 30000 / 1001, places=4)


class TestMockedMfcEncodeLifecycle(unittest.TestCase):
    def _run_with_driver(self, drv: _FakeMfcDriver):
        stack = contextlib.ExitStack()
        # Model a different board for the generic V4L2 paths, independent of the host.
        stack.enter_context(mock.patch.object(mfc, "_xun_board", return_value=False))
        stack.enter_context(mock.patch.object(mfc.os, "open", side_effect=drv.open))
        stack.enter_context(mock.patch.object(mfc.os, "close", side_effect=drv.close))
        stack.enter_context(mock.patch.object(mfc, "_ioctl", side_effect=drv.ioctl))
        stack.enter_context(mock.patch.object(mfc, "_mmap_dmabuf", side_effect=drv.mmap))
        stack.enter_context(mock.patch.object(mfc, "_poll_fd", side_effect=drv.poll))
        return stack

    def test_full_lifecycle_strict_ordering_eos_drain_and_cleanup(self) -> None:
        drv = _FakeMfcDriver(
            stride_pad=32,
            pipeline_delay=3,
            reject_ctrl_ids={mfc.V4L2_CID_MPEG_VIDEO_GOP_SIZE},  # best-effort warning, never fatal
            eos_mode="flag_last",
        )
        w, h = 64, 32
        frame_count = 12
        y_len = w * h
        uv_len = w * (h // 2)
        frames = [bytes([i & 0xFF]) * y_len + bytes([0x80]) * uv_len for i in range(frame_count)]
        out_buf = io.BytesIO()
        stderr_buf = io.StringIO()

        with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_buf):
            with mfc.ExynosMfcEncoder(w, h, "h264", bitrate=2_000_000, gop=30, fps=30.0) as enc:
                self.assertEqual(enc.y_stride, w + 32)
                self.assertEqual(enc.uv_stride, w + 32)
                for fr in frames:
                    enc.encode_frame(fr, out_buf)
                enc.flush(out_buf)
                self.assertEqual(enc.frames_submitted, frame_count)
                self.assertEqual(enc.packets_emitted, frame_count)

        # Strict MFC v14 ordering: OUT S_FMT -> OUT G_FMT -> CAP S_FMT
        sfmt_out_idx = drv.events.index(("S_FMT", "OUT"))
        gfmt_out_idx = drv.events.index(("G_FMT", "OUT"))
        sfmt_cap_idx = drv.events.index(("S_FMT", "CAP"))
        self.assertLess(sfmt_out_idx, gfmt_out_idx)
        self.assertLess(gfmt_out_idx, sfmt_cap_idx)

        # V4L2_MEMORY_DMABUF requested for both queues
        self.assertIn(("REQBUFS", ("OUT", mfc.V4L2_MEMORY_DMABUF, 4)), drv.events)
        self.assertIn(("REQBUFS", ("CAP", mfc.V4L2_MEMORY_DMABUF, 4)), drv.events)

        # Controls: bitrate, closed GOP, High+CABAC+8x8, joined headers & Exynos H.264 prepend SPS/PPS set;
        # rejected GOP logged warning and continued; B-frames remain unset (0 B-frames for low latency)
        self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_BITRATE], 2_000_000)
        self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE], 1)
        self.assertEqual(
            drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE],
            mfc.V4L2_MPEG_VIDEO_H264_PROFILE_HIGH,
        )
        self.assertEqual(
            drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE],
            mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CABAC,
        )
        self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM], 1)
        self.assertNotIn(V4L2_CID_MPEG_VIDEO_B_FRAMES, drv.ctrls_set)
        self.assertEqual(
            drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_HEADER_MODE],
            mfc.V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME,
        )
        self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_MFC_H264_PREPEND_SPSPPS_TO_IDR], 1)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, drv.ctrls_set)
        self.assertIn("gop_size", stderr_buf.getvalue())

        # EOS stop issued and all 12/12 frames emitted (not 9/12 or 11/12!)
        self.assertIn(("ENCODER_CMD", mfc.V4L2_ENC_CMD_STOP), drv.events)
        expected_stream = b"".join(f"PKT[{i:03d}:{i:02x}]".encode("ascii") for i in range(frame_count))
        self.assertEqual(out_buf.getvalue(), expected_stream)

        # Both queues stopped, every mmap closed, and every fd (dmabufs + heap + video) closed
        self.assertIn(("STREAMOFF", "OUT"), drv.events)
        self.assertIn(("STREAMOFF", "CAP"), drv.events)
        self.assertFalse(drv.out_streaming)
        self.assertFalse(drv.cap_streaming)
        self.assertEqual(drv.open_fds, set())
        self.assertTrue(all(mm.closed for mm in drv.mmaps_by_fd.values()))
        self.assertIn(drv.video_fd, drv.closed_fds)
        self.assertIn(drv.heap_fd, drv.closed_fds)
        # 4 OUT * 2 planes + 4 CAP = 12 DMA-BUFs + heap_fd + video_fd = 14 fds closed
        self.assertEqual(len(drv.closed_fds), 14)

    def test_eos_variants_empty_last_epipe_enotty_and_error_enforcement(self) -> None:
        w, h = 32, 32
        frame = b"\x11" * (w * h) + b"\x80" * (w * (h // 2))

        for label, kwargs in (
            ("empty_last", {"eos_mode": "empty_last"}),
            ("epipe", {"eos_mode": "epipe"}),
            ("enotty_fallback", {"stop_errno": errno.ENOTTY}),
        ):
            with self.subTest(eos=label):
                drv = _FakeMfcDriver(pipeline_delay=2, **kwargs)
                out_buf = io.BytesIO()
                with self._run_with_driver(drv), contextlib.redirect_stderr(io.StringIO()):
                    with mfc.ExynosMfcEncoder(w, h, "hevc") as enc:
                        for _ in range(5):
                            enc.encode_frame(frame, out_buf)
                        enc.flush(out_buf, idle_timeout_s=0.02)
                        self.assertEqual(enc.packets_emitted, 5)
                self.assertEqual(drv.open_fds, set())
                self.assertTrue(all(mm.closed for mm in drv.mmaps_by_fd.values()))

        # Strict EOS failure cases: empty buffer without LAST, missing EOS timeout, POLLERR, BUF_FLAG_ERROR
        for label, kwargs in (
            ("zero_bytes_no_last", {"eos_mode": "zero_bytes_no_last"}),
            ("no_eos_timeout", {"eos_mode": "no_eos"}),
            ("pollerr_before_eos", {"eos_mode": "no_eos", "pollerr_on_drain": True}),
            ("cap_buf_error", {"eos_mode": "flag_last", "flag_error_on_cap_packet": 1}),
            ("out_buf_error", {"eos_mode": "flag_last", "flag_error_on_out_frame": 1}),
        ):
            with self.subTest(fail_case=label):
                drv = _FakeMfcDriver(pipeline_delay=1, **kwargs)
                out_buf = io.BytesIO()
                with self._run_with_driver(drv), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(RuntimeError):
                        with mfc.ExynosMfcEncoder(w, h, "h264", poll_timeout_s=0.02) as enc:
                            for _ in range(3):
                                enc.encode_frame(frame, out_buf)
                            enc.flush(out_buf, idle_timeout_s=0.02)
                self.assertEqual(drv.open_fds, set())

    def test_vp8_and_vp9_emit_ivf_file_and_frame_headers(self) -> None:
        w, h = 64, 32
        frames = [bytes([i + 1]) * (w * h) + b"\x80" * (w * (h // 2)) for i in range(3)]
        for codec, want_fourcc in (("vp8", b"VP80"), ("vp9", b"VP90")):
            with self.subTest(codec=codec):
                drv = _FakeMfcDriver(stride_pad=0, pipeline_delay=1)
                out_buf = io.BytesIO()
                with self._run_with_driver(drv):
                    with mfc.ExynosMfcEncoder(w, h, codec, fps=30.0) as enc:
                        for fr in frames:
                            enc.encode_frame(fr, out_buf)
                        enc.flush(out_buf)
                        raw = out_buf.getvalue()
                        self.assertEqual(enc.bytes_written, len(raw))
                # Verify 32-byte DKIF IVF file header
                self.assertGreaterEqual(len(raw), 32)
                self.assertEqual(raw[0:4], b"DKIF")
                self.assertEqual(raw[8:12], want_fourcc)
                # Walk 3 IVF frames (12-byte header + payload each)
                pos = 32
                parsed_pkts = []
                for idx in range(3):
                    sz = int.from_bytes(raw[pos : pos + 4], "little")
                    pts = int.from_bytes(raw[pos + 4 : pos + 12], "little")
                    self.assertEqual(pts, idx)
                    pos += 12
                    parsed_pkts.append(raw[pos : pos + sz])
                    pos += sz
                self.assertEqual(pos, len(raw))
                self.assertEqual(
                    parsed_pkts,
                    [f"PKT[{i:03d}:{i + 1:02x}]".encode("ascii") for i in range(3)],
                )

    def test_rejects_same_input_and_output_and_preserves_input_on_open_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = pathlib.Path(td) / "clip.nv12"
            original = b"\xAB" * (32 * 32 * 3 // 2)
            f.write_bytes(original)

            # Direct identical path rejected before opening/truncating
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                rc = mfc.main(["--raw-nv12", "-i", str(f), "-o", str(f), "--width", "32", "--height", "32"])
            self.assertEqual(rc, 1)
            self.assertIn("same file", stderr_buf.getvalue())
            self.assertEqual(f.read_bytes(), original)

            # Hardware open failure must not truncate an existing separate output file
            out_existing = pathlib.Path(td) / "existing.h264"
            out_existing.write_bytes(b"KEEPME")
            drv = _FakeMfcDriver(fail_alloc_on_call=1)
            with self._run_with_driver(drv), contextlib.redirect_stderr(io.StringIO()):
                rc2 = mfc.main(
                    ["--raw-nv12", "-i", str(f), "-o", str(out_existing), "--width", "32", "--height", "32"]
                )
            self.assertEqual(rc2, 1)
            self.assertEqual(out_existing.read_bytes(), b"KEEPME")

    def test_enables_frame_rc_before_bitrate_and_flushes_non_seekable_stream(self) -> None:
        w, h = 64, 32
        frame = b"\x40" * (w * h) + b"\x80" * (w * (h // 2))
        drv = _FakeMfcDriver(stride_pad=0, pipeline_delay=0)

        class _PipeOut(io.BytesIO):
            def __init__(self) -> None:
                super().__init__()
                self.flush_calls = 0

            def seekable(self) -> bool:
                return False

            def flush(self) -> None:
                self.flush_calls += 1
                super().flush()

        pipe_out = _PipeOut()
        with self._run_with_driver(drv):
            with mfc.ExynosMfcEncoder(w, h, "h264", bitrate=2_000_000) as enc:
                enc.encode_frame(frame, pipe_out)
                enc.encode_frame(frame, pipe_out)
                enc.flush(pipe_out)

        self.assertEqual(drv.ctrls_set.get(mfc.V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE), 1)
        self.assertEqual(drv.ctrls_set.get(mfc.V4L2_CID_MPEG_VIDEO_BITRATE), 2_000_000)
        ctrl_events = [ev[1][0] for ev in drv.events if ev[0] == "S_CTRL"]
        self.assertLess(
            ctrl_events.index(mfc.V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE),
            ctrl_events.index(mfc.V4L2_CID_MPEG_VIDEO_BITRATE),
        )
        self.assertGreaterEqual(pipe_out.flush_calls, 2)

    def test_cleanup_on_exception_during_encode_and_partial_open(self) -> None:
        # Case 1: Hardware error mid-encode -> STREAMOFF + close all mmaps & fds
        drv1 = _FakeMfcDriver(fail_qbuf_out_on_frame=3)
        w, h = 32, 32
        frame = b"\x42" * (w * h * 3 // 2)
        with self._run_with_driver(drv1):
            with self.assertRaises(OSError):
                with mfc.ExynosMfcEncoder(w, h, "vp8") as enc:
                    for _ in range(5):
                        enc.encode_frame(frame, io.BytesIO())

        self.assertIn(("STREAMOFF", "OUT"), drv1.events)
        self.assertIn(("STREAMOFF", "CAP"), drv1.events)
        self.assertEqual(drv1.open_fds, set())
        self.assertTrue(all(mm.closed for mm in drv1.mmaps_by_fd.values()))
        # VP8 must not request H.264/HEVC GOP_CLOSURE, H.264 profile/CABAC/8x8, header mode, or SPS/PPS prepend controls
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE, drv1.ctrls_set)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE, drv1.ctrls_set)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE, drv1.ctrls_set)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM, drv1.ctrls_set)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_HEADER_MODE, drv1.ctrls_set)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, drv1.ctrls_set)
        self.assertNotIn(mfc.V4L2_CID_MPEG_MFC_H264_PREPEND_SPSPPS_TO_IDR, drv1.ctrls_set)
        self.assertNotIn(mfc.V4L2_CID_MPEG_MFC_HEVC_PREPEND_SPSPPS_TO_IDR, drv1.ctrls_set)

        # Case 2: Heap allocation fails partway through open() -> all prior fds & mmaps closed
        drv2 = _FakeMfcDriver(fail_alloc_on_call=4)
        with self._run_with_driver(drv2):
            with self.assertRaises(OSError):
                with mfc.ExynosMfcEncoder(w, h, "h264"):
                    pass  # pragma: no cover

        self.assertEqual(drv2.open_fds, set())
        self.assertEqual(len(drv2.mmaps_by_fd), 3)
        self.assertTrue(all(mm.closed for mm in drv2.mmaps_by_fd.values()))
        self.assertIn(drv2.video_fd, drv2.closed_fds)
        self.assertIn(drv2.heap_fd, drv2.closed_fds)

    def test_cli_raw_nv12_end_to_end_and_summary_stderr(self) -> None:
        drv = _FakeMfcDriver(stride_pad=16, pipeline_delay=1)
        w, h = 32, 32
        n_frames = 4
        raw_data = b"".join(bytes([i + 1]) * (w * h) + b"\x80" * (w * (h // 2)) for i in range(n_frames))

        with tempfile.TemporaryDirectory() as td:
            in_file = pathlib.Path(td) / "in.nv12"
            out_file = pathlib.Path(td) / "out.h264"
            in_file.write_bytes(raw_data)

            stderr_buf = io.StringIO()
            with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_buf):
                rc = mfc.main(
                    [
                        "--raw-nv12",
                        "--input",
                        str(in_file),
                        "--output",
                        str(out_file),
                        "--width",
                        str(w),
                        "--height",
                        str(h),
                        "--codec",
                        "h264",
                        "--bitrate",
                        "2M",
                    ]
                )

            self.assertEqual(rc, 0)
            out_bytes = out_file.read_bytes()
            expected = b"".join(f"PKT[{i:03d}:{i + 1:02x}]".encode("ascii") for i in range(n_frames))
            self.assertEqual(out_bytes, expected)

            summary = stderr_buf.getvalue()
            self.assertIn("codec=h264", summary)
            self.assertIn("32x32", summary)
            self.assertIn(f"frames={n_frames}", summary)
            self.assertIn(f"bytes={len(expected)}", summary)
            self.assertIn("elapsed=", summary)
            self.assertIn("avg_fps=", summary)
            self.assertEqual(drv.open_fds, set())

    def test_cli_ffmpeg_container_transcode_pipes_decode_mfc_and_mux(self) -> None:
        drv = _FakeMfcDriver(stride_pad=0, pipeline_delay=2)
        w, h = 64, 32
        n_frames = 3
        raw_nv12 = b"".join(bytes([0x20 + i]) * (w * h) + b"\x80" * (w * (h // 2)) for i in range(n_frames))
        mux_captured = io.BytesIO()
        spawned_cmds: list[list[str]] = []

        class _FakeProc:
            def __init__(self, *, stdout: io.BytesIO | None = None, stdin: io.BytesIO | None = None) -> None:
                self.stdout = stdout
                self.stdin = stdin
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = -15

            def kill(self) -> None:
                self.returncode = -9

        def fake_popen(cmd: list[str], **kwargs: object) -> _FakeProc:
            spawned_cmds.append(list(cmd))
            if kwargs.get("stdout") == mfc.subprocess.PIPE:
                return _FakeProc(stdout=io.BytesIO(raw_nv12))
            if kwargs.get("stdin") == mfc.subprocess.PIPE:
                # Keep captured bytes readable even after close()
                class _KeepBytesIO(io.BytesIO):
                    def close(self) -> None:
                        mux_captured.write(self.getvalue())
                        super().close()

                return _FakeProc(stdin=_KeepBytesIO())
            raise AssertionError(f"unexpected Popen kwargs: {kwargs}")

        stderr_buf = io.StringIO()
        with (
            self._run_with_driver(drv),
            mock.patch.object(mfc.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch.object(mfc, "probe_media", return_value=(w, h, 30.0)),
            mock.patch.object(mfc.subprocess, "Popen", side_effect=fake_popen),
            contextlib.redirect_stderr(stderr_buf),
        ):
            rc = mfc.main(["--input", "clip.mp4", "--output", "encoded.mp4", "--codec", "hevc"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(spawned_cmds), 2)
        self.assertIn("clip.mp4", spawned_cmds[0])
        self.assertIn("nv12", spawned_cmds[0])
        self.assertIn("hevc", spawned_cmds[1])
        self.assertIn("1:a?", spawned_cmds[1])
        expected = b"".join(f"PKT[{i:03d}:{0x20 + i:02x}]".encode("ascii") for i in range(n_frames))
        self.assertEqual(mux_captured.getvalue(), expected)
        self.assertIn("codec=hevc", stderr_buf.getvalue())
        self.assertIn("frames=3", stderr_buf.getvalue())
        self.assertEqual(drv.open_fds, set())

    def test_redact_url_credentials_in_probe_and_verbose_logs(self) -> None:
        self.assertEqual(
            mfc.redact_url_credentials("rtsp://admin:s3cr3t@192.0.2.5:554/live"),
            "rtsp://***@192.0.2.5:554/live",
        )
        self.assertEqual(
            mfc.redact_url_credentials("rtsp://admin:p@ss!@192.0.2.5/stream?a=b@c"),
            "rtsp://***@192.0.2.5/stream?a=b@c",
        )
        self.assertEqual(
            mfc.redact_url_credentials("rtsp://user@[2001:db8::1]:554/live"),
            "rtsp://***@[2001:db8::1]:554/live",
        )
        self.assertEqual(
            mfc.redact_url_credentials("rtsp://192.0.2.5:554/live@2"),
            "rtsp://192.0.2.5:554/live@2",
        )
        self.assertEqual(
            mfc.redact_url_credentials("/tmp/foo@bar/clip.mp4"),
            "/tmp/foo@bar/clip.mp4",
        )

        # probe_media must redact credentials from both URL and ffprobe stderr
        bad_res = mock.Mock(
            returncode=1,
            stdout="",
            stderr="rtsp://camuser:topsecret@192.0.2.5/live: 401 Unauthorized",
        )
        with mock.patch.object(mfc.subprocess, "run", return_value=bad_res):
            with self.assertRaises(RuntimeError) as ctx:
                mfc.probe_media("rtsp://camuser:topsecret@192.0.2.5/live")
        msg = str(ctx.exception)
        self.assertNotIn("camuser", msg)
        self.assertNotIn("topsecret", msg)
        self.assertIn("rtsp://***@192.0.2.5/live", msg)

        # Verbose decode command logging must not leak URL credentials
        drv = _FakeMfcDriver(stride_pad=0, pipeline_delay=1)
        w, h = 64, 32
        raw_nv12 = b"\x20" * (w * h) + b"\x80" * (w * (h // 2))

        class _SimpleProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(raw_nv12)
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

        with tempfile.TemporaryDirectory() as td:
            out_h264 = pathlib.Path(td) / "out.h264"
            stderr_buf = io.StringIO()
            with (
                self._run_with_driver(drv),
                mock.patch.object(mfc.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch.object(mfc.subprocess, "Popen", return_value=_SimpleProc()),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc = mfc.main(
                    [
                        "-v",
                        "-i",
                        "rtsp://camuser:topsecret@192.0.2.5:554/live",
                        "-o",
                        str(out_h264),
                        "--width",
                        str(w),
                        "--height",
                        str(h),
                        "--fps",
                        "30",
                    ]
                )
            self.assertEqual(rc, 0)
            err_text = stderr_buf.getvalue()
            self.assertNotIn("camuser", err_text)
            self.assertNotIn("topsecret", err_text)
            self.assertIn("rtsp://***@192.0.2.5:554/live", err_text)

    def test_elementary_output_close_error_fails_before_reporting_success(self) -> None:
        w, h = 64, 32
        raw_nv12 = b"\x20" * (w * h) + b"\x80" * (w * (h // 2))

        class _FailCloseBuf(io.BytesIO):
            def close(self) -> None:
                super().close()
                raise OSError(errno.ENOSPC, "No space left on device")

        class _SimpleProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(raw_nv12)
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

        real_open = open

        with tempfile.TemporaryDirectory() as td:
            out_h264 = pathlib.Path(td) / "full.h264"

            def fake_open(path: object, mode: str = "r", *args: object, **kwargs: object) -> object:
                if str(path) == str(out_h264) and "w" in mode:
                    return _FailCloseBuf()
                return real_open(path, mode, *args, **kwargs)  # type: ignore[arg-type]

            # Case 1: FFmpeg-input mode writing elementary .h264
            drv1 = _FakeMfcDriver(stride_pad=0, pipeline_delay=1)
            stderr1 = io.StringIO()
            with (
                self._run_with_driver(drv1),
                mock.patch.object(mfc.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch.object(mfc.subprocess, "Popen", return_value=_SimpleProc()),
                mock.patch("builtins.open", side_effect=fake_open),
                contextlib.redirect_stderr(stderr1),
            ):
                rc1 = mfc.main(
                    ["-i", "in.mp4", "-o", str(out_h264), "--width", str(w), "--height", str(h), "--fps", "30"]
                )
            self.assertEqual(rc1, 1)
            self.assertIn("No space left on device", stderr1.getvalue())
            self.assertNotIn("done:", stderr1.getvalue())

            # Case 2: Raw NV12 mode writing elementary .h264
            in_nv12 = pathlib.Path(td) / "in.nv12"
            in_nv12.write_bytes(raw_nv12)
            drv2 = _FakeMfcDriver(stride_pad=0, pipeline_delay=1)
            stderr2 = io.StringIO()
            with (
                self._run_with_driver(drv2),
                mock.patch("builtins.open", side_effect=fake_open),
                contextlib.redirect_stderr(stderr2),
            ):
                rc2 = mfc.main(
                    ["--raw-nv12", "-i", str(in_nv12), "-o", str(out_h264), "--width", str(w), "--height", str(h)]
                )
            self.assertEqual(rc2, 1)
            self.assertIn("No space left on device", stderr2.getvalue())
            self.assertNotIn("done:", stderr2.getvalue())

    def test_is_exynos_mfc_driver_detection(self) -> None:
        self.assertTrue(mfc.is_exynos_mfc_driver("MFC", "encoder"))
        self.assertTrue(mfc.is_exynos_mfc_driver("mfc", ""))
        self.assertTrue(mfc.is_exynos_mfc_driver("exynos-mfc", "s5p-mfc-enc"))
        self.assertTrue(mfc.is_exynos_mfc_driver("s5p-mfc", "s5p-mfc-enc"))
        self.assertTrue(mfc.is_exynos_mfc_driver("exynos_mfc", "encoder"))
        self.assertFalse(mfc.is_exynos_mfc_driver("vicodec", "vicodec"))
        self.assertFalse(mfc.is_exynos_mfc_driver("bcm2835-codec", "bcm2835-codec-encode"))
        self.assertFalse(mfc.is_exynos_mfc_driver("qcom-venus", "Qualcomm Venus"))
        self.assertFalse(mfc.is_exynos_mfc_driver("custom-mfc-like", "generic"))
        self.assertFalse(mfc.is_exynos_mfc_driver("", ""))

    def test_exynos_mfc_h264_controls_order_and_s_parm_fps_fallback(self) -> None:
        drv = _FakeMfcDriver(
            driver_name=b"MFC",
            card_name=b"encoder",
            stride_pad=0,
            pipeline_delay=0,
            s_parm_errno=errno.ENOTTY,
            reject_ctrl_ids={mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR},
        )
        stderr_buf = io.StringIO()
        with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_buf):
            with mfc.ExynosMfcEncoder(64, 32, "h264", bitrate=2_000_000, gop=30, fps=15.0):
                pass

        self.assertEqual(stderr_buf.getvalue(), "")
        self.assertEqual(
            drv.ctrl_attempts,
            [
                (mfc.V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE, 1),
                (mfc.V4L2_CID_MPEG_VIDEO_BITRATE, 2_000_000),
                (mfc.V4L2_CID_MPEG_MFC_H264_FPS, 15),
                (mfc.V4L2_CID_MPEG_VIDEO_GOP_SIZE, 30),
                (mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE, 1),
                (mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE, mfc.V4L2_MPEG_VIDEO_H264_PROFILE_HIGH),
                (mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE, mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CABAC),
                (mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM, 1),
                (mfc.V4L2_CID_MPEG_VIDEO_HEADER_MODE, mfc.V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME),
                (mfc.V4L2_CID_MPEG_MFC_H264_PREPEND_SPSPPS_TO_IDR, 1),
            ],
        )
        # Mainline prepend CID, B-frames, and QoS operating_framerate (0x0099202D) must not be attempted
        attempted_ids = [cid for cid, _ in drv.ctrl_attempts]
        self.assertNotIn(V4L2_CID_MPEG_VIDEO_B_FRAMES, attempted_ids)
        self.assertNotIn(0x0099202D, attempted_ids)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, attempted_ids)
        self.assertNotIn(mfc.V4L2_CID_MPEG_MFC_HEVC_REFRESH_TYPE, attempted_ids)
        # All S_CTRL calls must precede REQBUFS
        last_ctrl_idx = max(i for i, ev in enumerate(drv.events) if ev[0] == "S_CTRL")
        first_reqbufs_idx = min(i for i, ev in enumerate(drv.events) if ev[0] == "REQBUFS")
        self.assertLess(last_ctrl_idx, first_reqbufs_idx)

    def test_exynos_mfc_hevc_controls_periodic_idr_prepend_and_fps(self) -> None:
        drv = _FakeMfcDriver(
            driver_name=b"MFC",
            card_name=b"encoder",
            stride_pad=0,
            pipeline_delay=0,
            s_parm_errno=errno.ENOTTY,
            reject_ctrl_ids={mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR},
        )
        stderr_buf = io.StringIO()
        with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_buf):
            with mfc.ExynosMfcEncoder(64, 32, "hevc", bitrate=4_000_000, gop=15, fps=29.97):
                pass

        self.assertEqual(stderr_buf.getvalue(), "")
        # GOP_CLOSURE must NOT be written for HEVC (on GS101 MFC it aliases codec.hevc.rc_b_frame_qp_max)
        self.assertEqual(
            drv.ctrl_attempts,
            [
                (mfc.V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE, 1),
                (mfc.V4L2_CID_MPEG_VIDEO_BITRATE, 4_000_000),
                (mfc.V4L2_CID_MPEG_MFC_HEVC_FPS, 30),
                (mfc.V4L2_CID_MPEG_VIDEO_GOP_SIZE, 15),
                (mfc.V4L2_CID_MPEG_MFC_HEVC_REFRESH_TYPE, mfc.MFC_HEVC_REFRESH_TYPE_IDR),
                (mfc.V4L2_CID_MPEG_MFC_HEVC_REFRESH_PERIOD, 0),
                (mfc.V4L2_CID_MPEG_VIDEO_HEADER_MODE, mfc.V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME),
                (mfc.V4L2_CID_MPEG_MFC_HEVC_PREPEND_SPSPPS_TO_IDR, 1),
            ],
        )
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE, [cid for cid, _ in drv.ctrl_attempts])

    def test_exynos_mfc_vp8_and_vp9_codec_gating_and_fps_fallback(self) -> None:
        for codec, expected_fps_cid in (
            ("vp8", mfc.V4L2_CID_MPEG_MFC_VP8_FPS),
            ("vp9", mfc.V4L2_CID_MPEG_MFC_VP9_FPS),
        ):
            with self.subTest(codec=codec):
                drv = _FakeMfcDriver(
                    driver_name=b"MFC",
                    card_name=b"encoder",
                    stride_pad=0,
                    pipeline_delay=0,
                    s_parm_errno=errno.ENOTTY,
                )
                stderr_buf = io.StringIO()
                with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_buf):
                    with mfc.ExynosMfcEncoder(64, 32, codec, bitrate=1_500_000, gop=20, fps=24.0):
                        pass

                self.assertEqual(stderr_buf.getvalue(), "")
                # GOP_CLOSURE must NOT be written for VP8/VP9 (on GS101 MFC it aliases filter_level / golden_frame_refresh_period)
                self.assertEqual(
                    drv.ctrl_attempts,
                    [
                        (mfc.V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE, 1),
                        (mfc.V4L2_CID_MPEG_VIDEO_BITRATE, 1_500_000),
                        (expected_fps_cid, 24),
                        (mfc.V4L2_CID_MPEG_VIDEO_GOP_SIZE, 20),
                    ],
                )

    def test_prepend_fallback_to_mainline_and_non_mfc_driver_isolation(self) -> None:
        # Case 1: Mainline s5p-mfc accepts S_PARM and rejects downstream custom CIDs ->
        # best-effort fallback to mainline PREPEND_SPSPPS_TO_IDR (which mainline s5p-mfc
        # wires for HEVC, and other V4L2 drivers may support for H.264) and skips custom FPS CIDs.
        for codec, custom_prepend_cid in (
            ("h264", mfc.V4L2_CID_MPEG_MFC_H264_PREPEND_SPSPPS_TO_IDR),
            ("hevc", mfc.V4L2_CID_MPEG_MFC_HEVC_PREPEND_SPSPPS_TO_IDR),
        ):
            with self.subTest(case="mainline_mfc_fallback", codec=codec):
                drv = _FakeMfcDriver(
                    driver_name=b"s5p-mfc",
                    card_name=b"s5p-mfc-enc",
                    stride_pad=0,
                    pipeline_delay=0,
                    s_parm_errno=None,
                    reject_ctrl_ids={
                        custom_prepend_cid,
                        mfc.V4L2_CID_MPEG_MFC_HEVC_REFRESH_TYPE,
                        mfc.V4L2_CID_MPEG_MFC_HEVC_REFRESH_PERIOD,
                    },
                )
                stderr_buf = io.StringIO()
                with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_buf):
                    with mfc.ExynosMfcEncoder(64, 32, codec, bitrate=2_000_000, gop=30, fps=30.0):
                        pass

                self.assertEqual(stderr_buf.getvalue(), "")
                attempted_ids = [cid for cid, _ in drv.ctrl_attempts]
                self.assertNotIn(mfc.V4L2_CID_MPEG_MFC_H264_FPS, attempted_ids)
                self.assertNotIn(mfc.V4L2_CID_MPEG_MFC_HEVC_FPS, attempted_ids)
                self.assertLess(
                    attempted_ids.index(custom_prepend_cid),
                    attempted_ids.index(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR),
                )
                self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR], 1)

        # Case 2: Both custom and mainline prepend CIDs rejected -> non-fatal, no stderr warning,
        # verbose mode logs each rejected CID in its own entry.
        for codec, custom_prepend_cid, custom_prepend_name in (
            ("h264", mfc.V4L2_CID_MPEG_MFC_H264_PREPEND_SPSPPS_TO_IDR, "mfc_h264_prepend_spspps_to_idr"),
            ("hevc", mfc.V4L2_CID_MPEG_MFC_HEVC_PREPEND_SPSPPS_TO_IDR, "mfc_hevc_prepend_spspps_to_idr"),
        ):
            with self.subTest(case="both_prepend_rejected", codec=codec):
                drv = _FakeMfcDriver(
                    driver_name=b"MFC",
                    card_name=b"encoder",
                    stride_pad=0,
                    pipeline_delay=0,
                    s_parm_errno=errno.ENOTTY,
                    reject_ctrl_ids={
                        custom_prepend_cid,
                        mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR,
                    },
                )
                stderr_quiet = io.StringIO()
                with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_quiet):
                    with mfc.ExynosMfcEncoder(64, 32, codec, bitrate=2_000_000, gop=30, fps=15.0):
                        pass
                self.assertEqual(stderr_quiet.getvalue(), "")
                attempted_ids = [cid for cid, _ in drv.ctrl_attempts]
                self.assertIn(custom_prepend_cid, attempted_ids)
                self.assertIn(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, attempted_ids)
                self.assertNotIn(custom_prepend_cid, drv.ctrls_set)
                self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, drv.ctrls_set)

                drv_v = _FakeMfcDriver(
                    driver_name=b"MFC",
                    card_name=b"encoder",
                    stride_pad=0,
                    pipeline_delay=0,
                    s_parm_errno=errno.ENOTTY,
                    reject_ctrl_ids={
                        custom_prepend_cid,
                        mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR,
                    },
                )
                stderr_verbose = io.StringIO()
                with self._run_with_driver(drv_v), contextlib.redirect_stderr(stderr_verbose):
                    with mfc.ExynosMfcEncoder(64, 32, codec, bitrate=2_000_000, gop=30, fps=15.0, verbose=True):
                        pass
                verbose_lines = stderr_verbose.getvalue().splitlines()
                self.assertTrue(
                    any(
                        ln.startswith(f"[mfc-encode] optional control {custom_prepend_name} ({custom_prepend_cid:#x}=1)")
                        for ln in verbose_lines
                    ),
                    verbose_lines,
                )
                self.assertTrue(
                    any(
                        ln.startswith(
                            f"[mfc-encode] optional control prepend_spspps_to_idr "
                            f"({mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR:#x}=1)"
                        )
                        for ln in verbose_lines
                    ),
                    verbose_lines,
                )

        # Case 3: Non-Exynos V4L2 encoder (even when S_PARM fails) must NEVER touch Exynos 0x009920xx CIDs.
        for codec in ("h264", "hevc", "vp8", "vp9"):
            with self.subTest(case="non_mfc_driver", codec=codec):
                drv = _FakeMfcDriver(
                    driver_name=b"vicodec",
                    card_name=b"vicodec",
                    stride_pad=0,
                    pipeline_delay=0,
                    s_parm_errno=errno.ENOTTY,
                )
                stderr_buf = io.StringIO()
                with self._run_with_driver(drv), contextlib.redirect_stderr(stderr_buf):
                    with mfc.ExynosMfcEncoder(64, 32, codec, bitrate=2_000_000, gop=30, fps=15.0):
                        pass

                self.assertEqual(stderr_buf.getvalue(), "")
                attempted_ids = [cid for cid, _ in drv.ctrl_attempts]
                exynos_attempts = [cid for cid in attempted_ids if 0x00992000 <= cid < 0x00993000]
                self.assertEqual(exynos_attempts, [])
                if codec == "h264":
                    self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE], 1)
                    self.assertEqual(
                        drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE],
                        mfc.V4L2_MPEG_VIDEO_H264_PROFILE_HIGH,
                    )
                    self.assertEqual(
                        drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE],
                        mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CABAC,
                    )
                    self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM], 1)
                else:
                    self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE, attempted_ids)
                    self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE, attempted_ids)
                    self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE, attempted_ids)
                    self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM, attempted_ids)
                if codec in ("h264", "hevc"):
                    self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_HEADER_MODE], 1)
                    self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR], 1)
                else:
                    self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_HEADER_MODE, attempted_ids)
                    self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, attempted_ids)

    def test_fps_clamping_timeperframe_bounds_and_nonfinite_rejection(self) -> None:
        # Low sub-1 fps: S_PARM must never produce a 0 denominator (e.g. 0.00004 -> 25000/1)
        self.assertEqual(mfc.fps_to_timeperframe(0.00004), (25_000, 1))
        self.assertEqual(mfc.fps_to_timeperframe(0.5), (2, 1))
        self.assertEqual(mfc.fps_to_timeperframe(30000 / 1001), (1001, 30000))
        self.assertEqual(mfc.fps_to_timeperframe(float(mfc.UINT32_MAX)), (1, mfc.UINT32_MAX))
        self.assertEqual(mfc.fps_to_timeperframe(mfc.UINT32_MAX - 0.5), (1, mfc.UINT32_MAX - 1))
        self.assertEqual(mfc.fps_to_timeperframe(1.0 / mfc.UINT32_MAX), (mfc.UINT32_MAX, 1))

        drv_tiny = _FakeMfcDriver(driver_name=b"MFC", card_name=b"encoder", s_parm_errno=errno.ENOTTY)
        with self._run_with_driver(drv_tiny):
            with mfc.ExynosMfcEncoder(64, 32, "h264", fps=0.00004):
                pass
        s_parm_ev = [ev[1] for ev in drv_tiny.events if ev[0] == "S_PARM"][0]
        self.assertEqual(s_parm_ev, (25_000, 1))
        self.assertEqual(drv_tiny.ctrls_set[mfc.V4L2_CID_MPEG_MFC_H264_FPS], 1)

        # Sub-1 fps clamps integer codec fps to >= 1 without setting QoS operating_framerate
        drv_low = _FakeMfcDriver(driver_name=b"MFC", card_name=b"encoder", s_parm_errno=errno.ENOTTY)
        with self._run_with_driver(drv_low):
            with mfc.ExynosMfcEncoder(64, 32, "h264", fps=0.5):
                pass
        self.assertEqual(drv_low.ctrls_set[mfc.V4L2_CID_MPEG_MFC_H264_FPS], 1)
        self.assertNotIn(0x0099202D, drv_low.ctrls_set)

        # High fps clamps all Exynos codec FPS CIDs to <= 10000 so `10000 / rc_framerate >= 1`
        for codec, fps_cid in (
            ("h264", mfc.V4L2_CID_MPEG_MFC_H264_FPS),
            ("hevc", mfc.V4L2_CID_MPEG_MFC_HEVC_FPS),
            ("vp8", mfc.V4L2_CID_MPEG_MFC_VP8_FPS),
            ("vp9", mfc.V4L2_CID_MPEG_MFC_VP9_FPS),
        ):
            with self.subTest(high_fps_codec=codec):
                drv_hi = _FakeMfcDriver(driver_name=b"MFC", card_name=b"encoder", s_parm_errno=errno.ENOTTY)
                with self._run_with_driver(drv_hi):
                    with mfc.ExynosMfcEncoder(64, 32, codec, fps=100_000_000.0):
                        pass
                self.assertEqual(drv_hi.ctrls_set[fps_cid], mfc.MFC_MAX_RC_FPS)
                self.assertNotIn(0x0099202D, drv_hi.ctrls_set)

        # Out-of-uint32-range and non-finite fps rejected everywhere (no uint32 wrap or OverflowError)
        parser = mfc.build_arg_parser()
        for bad_fps in (
            float("nan"),
            float("inf"),
            float("-inf"),
            0.0,
            -1.0,
            1e-12,
            float(mfc.UINT32_MAX + 1),
            1e308,
        ):
            with self.subTest(bad_fps=bad_fps):
                with self.assertRaises(ValueError):
                    mfc.fps_to_timeperframe(bad_fps)
                with self.assertRaises(ValueError):
                    mfc.ExynosMfcEncoder(64, 32, "h264", fps=bad_fps)
                ns = parser.parse_args(["--test-pattern", "-o", "out.mp4"])
                ns.fps = bad_fps
                with self.assertRaises(ValueError):
                    mfc.validate_args(ns)

    def test_h264_profile_presets_cli_forwarding_and_best_effort_rejection(self) -> None:
        # 1. Verify all three H.264 profile presets configure exact V4L2 profile/entropy/8x8 values (0 B-frames)
        expected_presets = {
            "high": (mfc.V4L2_MPEG_VIDEO_H264_PROFILE_HIGH, mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CABAC, 1),
            "main": (mfc.V4L2_MPEG_VIDEO_H264_PROFILE_MAIN, mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CABAC, 0),
            "baseline": (mfc.V4L2_MPEG_VIDEO_H264_PROFILE_BASELINE, mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CAVLC, 0),
        }
        w, h = 32, 32
        frame = b"\x33" * (w * h) + b"\x80" * (w * (h // 2))
        for prof_name, (want_prof, want_ent, want_8x8) in expected_presets.items():
            with self.subTest(profile=prof_name), tempfile.TemporaryDirectory() as td:
                in_file = pathlib.Path(td) / "in.nv12"
                out_file = pathlib.Path(td) / "out.h264"
                in_file.write_bytes(frame)
                drv = _FakeMfcDriver(driver_name=b"MFC", card_name=b"encoder", stride_pad=0, pipeline_delay=0)
                with self._run_with_driver(drv), contextlib.redirect_stderr(io.StringIO()):
                    rc = mfc.main(
                        [
                            "--raw-nv12",
                            "-i",
                            str(in_file),
                            "-o",
                            str(out_file),
                            "--width",
                            str(w),
                            "--height",
                            str(h),
                            "--codec",
                            "h264",
                            "--h264-profile",
                            prof_name,
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE], want_prof)
                self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE], want_ent)
                self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM], want_8x8)
                self.assertNotIn(V4L2_CID_MPEG_VIDEO_B_FRAMES, [cid for cid, _ in drv.ctrl_attempts])

        # 2. Verify CLI --h264-profile forwarding in ffmpeg mode
        drv_ff = _FakeMfcDriver(driver_name=b"MFC", card_name=b"encoder", stride_pad=0, pipeline_delay=0)

        class _SimpleProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(frame)
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

        with tempfile.TemporaryDirectory() as td:
            out_h264 = pathlib.Path(td) / "out.h264"
            with (
                self._run_with_driver(drv_ff),
                mock.patch.object(mfc.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch.object(mfc.subprocess, "Popen", return_value=_SimpleProc()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                rc_ff = mfc.main(
                    [
                        "-i",
                        "in.mp4",
                        "-o",
                        str(out_h264),
                        "--width",
                        str(w),
                        "--height",
                        str(h),
                        "--fps",
                        "10",
                        "--h264-profile",
                        "main",
                    ]
                )
            self.assertEqual(rc_ff, 0)
            self.assertEqual(drv_ff.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE], mfc.V4L2_MPEG_VIDEO_H264_PROFILE_MAIN)
            self.assertEqual(drv_ff.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE], mfc.V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CABAC)
            self.assertEqual(drv_ff.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM], 0)

        # 3. Driver rejecting H264_PROFILE: non-fatal, quiet unless verbose, skips CABAC/8x8 to avoid mismatched state
        drv_rej_prof = _FakeMfcDriver(
            driver_name=b"vicodec",
            card_name=b"vicodec",
            reject_ctrl_ids={mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE},
        )
        stderr_quiet = io.StringIO()
        with self._run_with_driver(drv_rej_prof), contextlib.redirect_stderr(stderr_quiet):
            with mfc.ExynosMfcEncoder(64, 32, "h264"):
                pass
        self.assertEqual(stderr_quiet.getvalue(), "")
        attempted_rej = [cid for cid, _ in drv_rej_prof.ctrl_attempts]
        self.assertIn(mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE, attempted_rej)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE, attempted_rej)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM, attempted_rej)

        # 4. Driver accepting H264_PROFILE but rejecting H264_ENTROPY_MODE still sets 8x8 transform quietly
        drv_rej_ent = _FakeMfcDriver(
            driver_name=b"MFC",
            card_name=b"encoder",
            reject_ctrl_ids={mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE},
        )
        stderr_verbose = io.StringIO()
        with self._run_with_driver(drv_rej_ent), contextlib.redirect_stderr(stderr_verbose):
            with mfc.ExynosMfcEncoder(64, 32, "h264", verbose=True):
                pass
        self.assertEqual(drv_rej_ent.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE], mfc.V4L2_MPEG_VIDEO_H264_PROFILE_HIGH)
        self.assertNotIn(mfc.V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE, drv_rej_ent.ctrls_set)
        self.assertEqual(drv_rej_ent.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM], 1)
        self.assertIn("h264_entropy_mode", stderr_verbose.getvalue())
        self.assertIn("0x990a65=1", stderr_verbose.getvalue())

        # 5. Explicit CLI --h264-profile warns when the driver rejects the profile control,
        # while omitting --h264-profile stays silent on rejection.
        with tempfile.TemporaryDirectory() as td:
            in_file = pathlib.Path(td) / "in.nv12"
            out_file = pathlib.Path(td) / "out.h264"
            in_file.write_bytes(frame)

            drv_explicit_rej = _FakeMfcDriver(
                driver_name=b"vicodec",
                card_name=b"vicodec",
                stride_pad=0,
                pipeline_delay=0,
                reject_ctrl_ids={mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE},
            )
            err_explicit = io.StringIO()
            with self._run_with_driver(drv_explicit_rej), contextlib.redirect_stderr(err_explicit):
                rc_exp = mfc.main(
                    [
                        "--raw-nv12",
                        "-i",
                        str(in_file),
                        "-o",
                        str(out_file),
                        "--width",
                        str(w),
                        "--height",
                        str(h),
                        "--h264-profile",
                        "high",
                    ]
                )
            self.assertEqual(rc_exp, 0)
            self.assertIn("WARNING: control h264_profile", err_explicit.getvalue())

            drv_default_rej = _FakeMfcDriver(
                driver_name=b"vicodec",
                card_name=b"vicodec",
                stride_pad=0,
                pipeline_delay=0,
                reject_ctrl_ids={mfc.V4L2_CID_MPEG_VIDEO_H264_PROFILE},
            )
            err_default = io.StringIO()
            with self._run_with_driver(drv_default_rej), contextlib.redirect_stderr(err_default):
                rc_def = mfc.main(
                    [
                        "--raw-nv12",
                        "-i",
                        str(in_file),
                        "-o",
                        str(out_file),
                        "--width",
                        str(w),
                        "--height",
                        str(h),
                    ]
                )
            self.assertEqual(rc_def, 0)
            self.assertNotIn("WARNING:", err_default.getvalue())

    @staticmethod
    def _iris_driver(*, stride_pad=0, fail=None, zero_queue=None):
        class IrisDriver(_FakeMfcDriver):
            def ioctl(self, fd, req, arg):
                queue = arg.value if req in (mfc.VIDIOC_STREAMON, mfc.VIDIOC_STREAMOFF) else getattr(arg, "type", None)
                self.calls.append((req, queue))
                if (req, queue) == fail:
                    raise OSError(errno.EIO, "simulated Iris failure")
                if req == mfc.VIDIOC_REQBUFS and queue == zero_queue:
                    arg.count = 0
                    return 0
                if req == mfc.VIDIOC_S_FMT and arg.type == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                    mp = arg.fmt.pix_mp
                    self.events.append(("RAW", (mp.pixelformat, mp.num_planes, mp.width, mp.height)))
                    self.out_fmt_set = True
                    self.width, self.height = mp.width, mp.height
                    return 0
                if req == mfc.VIDIOC_G_FMT:
                    mp = arg.fmt.pix_mp
                    mp.pixelformat, mp.num_planes = mfc.PIX_FMT_NV12, 1
                    mp.width, mp.height = 640, 384
                    mp.plane_fmt[0].bytesperline = 640 + self.stride_pad
                    mp.plane_fmt[0].sizeimage = 640 * 384 * 3 // 2
                    return 0
                if req == mfc.VIDIOC_S_SELECTION:
                    self.events.append(("CROP", (arg.type, arg.target, arg.width, arg.height)))
                    return 0
                if req == mfc.VIDIOC_S_PARM:
                    tpf = arg.parm.output.timeperframe
                    self.events.append(("RATE", (arg.type, tpf.numerator, tpf.denominator)))
                if req == mfc.VIDIOC_QBUF and arg.type == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                    plane = arg.m.planes[0]
                    mm = self.mmaps_by_fd[plane.m.fd]
                    self.events.append(("NV12", (arg.length, plane.bytesused, mm[640 * 384 : 640 * 384 + 2])))
                return super().ioctl(fd, req, arg)

        drv = IrisDriver(driver_name=b"iris_driver", card_name=b"Iris Encoder", stride_pad=stride_pad)
        drv.calls = []
        return drv

    def test_iris_nv12_negotiation_padded_geometry_and_drain(self) -> None:
        width, height = 624, 360
        drv = self._iris_driver()
        out = io.BytesIO()
        with self._run_with_driver(drv):
            with mfc.ExynosMfcEncoder(width, height, "h264", fps=25, device="/dev/video1") as enc:
                enc.encode_frame(b"\x20" * (width * height) + b"\x89\x78" * (width * height // 4), out)
                enc.flush(out)
                self.assertEqual(enc.packets_emitted, 1)
        self.assertEqual([v for k, v in drv.events if k == "RAW"], [(mfc.PIX_FMT_NV12, 1, width, height)])
        self.assertIn(("CROP", (2, 0, width, height)), drv.events)
        self.assertEqual(drv.ctrls_set[mfc.V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR], 1)
        self.assertNotIn(0x00990900 + 388, drv.ctrls_set)  # H264_P_FRAME_MAX_QP
        self.assertEqual([v for k, v in drv.events if k == "RATE"], [(10, 1, 25), (9, 1, 25)])
        self.assertIn(("NV12", (1, 640 * 384 * 3 // 2, b"\x89\x78")), drv.events)
        self.assertEqual(drv.open_fds, set())

        bad = self._iris_driver(stride_pad=-32)
        with self._run_with_driver(bad), self.assertRaisesRegex(RuntimeError, "Invalid Iris NV12 layout"):
            mfc.ExynosMfcEncoder(width, height, "h264", device="/dev/video1").open()
        self.assertEqual(bad.open_fds, set())

    _iris_args = [
        "--raw-nv12", "--device", "/dev/video1", "--width", "640", "--height", "384",
        "--out-buffers", "2", "--cap-buffers", "3",
    ]

    def test_xun_old_iris_module_is_decoder_only_in_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev = root / "dev"
            dev.mkdir()
            compat = root / "firmware/devicetree/base/compatible"
            compat.parent.mkdir(parents=True)
            for i, role in enumerate(("decoder", "encoder")):
                node = "video" + str(i)
                (dev / node).touch()
                folder = root / "class/video4linux" / node
                folder.mkdir(parents=True)
                (folder / "name").write_text(f"qcom-iris-{role}\n")
            for data, expected in (
                (None, None), (b"", None), (b"xiaomi,xun", None),
                (b"qcom,sm6225\0xiaomi,xun\0", True),
                (b"xiaomi,xun-other\0qcom,sm6225\0", False),
            ):
                with self.subTest(data=data), mock.patch.object(mfc.os, "open") as op:
                    if data is not None:
                        compat.write_bytes(data)
                    self.assertIs(mfc._xun_board(root), expected)
                    info = mfc.discover_video_backends(
                        sysfs_root=root, dev_dir=dev, proc_modules=root / "modules", probe_ioctl=True,
                    )["v4l2_m2m"]
                    self.assertEqual([d["name"] for d in info["decoders"]], ["qcom-iris-decoder"])
                    self.assertEqual(len(info["encoders"]), int(expected is False))
                    op.assert_not_called()

    def test_xun_refuses_encoding_and_all_probes_before_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "in.nv12"
            src.write_bytes(b"\0" * (640 * 384 * 3 // 2))
            dst = pathlib.Path(td) / "out.h264"
            dst.write_bytes(b"existing")
            paths = ["-i", str(src), "-o", str(dst)]
            cases = [
                [*self._iris_args, *paths],
                [*self._iris_args, "--trace-ioctls", *paths],
                ["--raw-nv12", "--width", "640", "--height", "384", *paths],
                ["--test-pattern", "-o", str(dst)],
                *[[*self._iris_args, "--stop-after", stage,
                   *(["-i", str(src)] if stage == "qbuf-output" else [])] for stage in mfc.PROBE_STAGES],
            ]
            with (
                mock.patch.object(mfc, "_xun_board", return_value=True),
                mock.patch.object(mfc.os, "open") as op,
                mock.patch.object(mfc.subprocess, "Popen") as popen,
            ):
                for argv in cases:
                    with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(mfc.main(argv), 1, err.getvalue())
                        self.assertIn("disabled on xun", err.getvalue())
                with self.assertRaisesRegex(RuntimeError, "disabled on xun"):
                    mfc.ExynosMfcEncoder(640, 384, "h264", device="/dev/video1").open()
                op.assert_not_called()
                popen.assert_not_called()
            self.assertEqual(dst.read_bytes(), b"existing")

    def test_iris_explicit_path_without_device_tree_stops_at_querycap(self) -> None:
        drv = self._iris_driver()
        with self._run_with_driver(drv), mock.patch.object(mfc, "_xun_board", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Cannot identify the board"):
                mfc.ExynosMfcEncoder(640, 384, "h264", device="/dev/video1").open()
        self.assertEqual([req for req, _ in drv.calls], [mfc.VIDIOC_QUERYCAP])
        self.assertFalse(drv.open_fds)

    def _run_iris_cli(self, drv, argv, *, name="qcom-iris-encoder", char=True, stderr=None):
        stderr = stderr or io.StringIO()
        with (
            self._run_with_driver(drv),
            mock.patch.object(pathlib.Path, "is_char_device", return_value=char),
            mock.patch.object(pathlib.Path, "read_text", return_value=name + "\n"),
            mock.patch.object(mfc, "discover_video_backends", side_effect=AssertionError("unexpected discovery")),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(stderr),
        ):
            rc = mfc.main(argv)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(drv.open_fds, set())
        self.assertTrue(all(mm.closed for mm in drv.mmaps_by_fd.values()))
        return rc, stderr.getvalue()

    def test_iris_probe_stops_at_each_requested_ioctl_then_only_cleans_up(self) -> None:
        out, cap = mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
        alloc = (mfc.DMA_HEAP_IOCTL_ALLOC, None)
        # Each step adds to the preceding prefix. qbuf-capture stops at the first slot.
        steps = {
            "formats": [(mfc.VIDIOC_QUERYCAP, None), (mfc.VIDIOC_S_FMT, out),
                        (mfc.VIDIOC_G_FMT, out), (mfc.VIDIOC_S_FMT, cap)],
            "controls": [(mfc.VIDIOC_S_PARM, out), (mfc.VIDIOC_S_PARM, cap)] + [(mfc.VIDIOC_S_CTRL, None)] * 9,
            "reqbufs-output": [(mfc.VIDIOC_REQBUFS, out)],
            "reqbufs": [(mfc.VIDIOC_REQBUFS, cap)],
            "qbuf-capture": [alloc] * 3 + [(mfc.VIDIOC_QBUF, cap)],
            "streamon-capture": [alloc, (mfc.VIDIOC_QBUF, cap)] * 2 + [(mfc.VIDIOC_STREAMON, cap)],
            "streamon-output": [(mfc.VIDIOC_STREAMON, out)],
            "qbuf-output": [(mfc.DMA_BUF_IOCTL_SYNC, None)] * 2 + [(mfc.VIDIOC_QBUF, out)],
        }
        self.assertEqual((*steps, "streamon-empty"), mfc.PROBE_STAGES)
        expected = []
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "input.nv12"
            src.write_bytes(b"\x23" * (640 * 384 * 3))  # Two frames, only the first may be submitted.
            for stage, operations in steps.items():
                expected.extend(operations)
                cleanup = [(mfc.VIDIOC_STREAMOFF, q) for q in (out, cap) if (mfc.VIDIOC_STREAMON, q) in expected]
                with self.subTest(stage=stage):
                    drv = self._iris_driver()
                    # Both optional controls returned EINVAL on the xun Iris driver.
                    drv.reject_ctrl_ids.update({
                        mfc.V4L2_CID_MPEG_VIDEO_GOP_CLOSURE,
                        mfc.V4L2_CID_MPEG_VIDEO_H264_8X8_TRANSFORM,
                    })
                    args = self._iris_args + ["--stop-after", stage]
                    if stage == "qbuf-output":
                        rc, log = self._run_iris_cli(drv, args + ["-i", str(src)])
                    else:
                        with mock.patch.object(mfc, "open", create=True, side_effect=AssertionError("media open")):
                            rc, log = self._run_iris_cli(drv, args)
                    self.assertEqual(rc, 0, log)
                    self.assertEqual(drv.calls, expected + cleanup)
                    self.assertEqual(drv.events.count(("open", "/dev/video1")), 1)
                    self.assertLess(log.index(f"reached {stage}"), log.index("ok video close"))
                    self.assertTrue(log.rstrip().endswith(f"probe complete {stage}"))
                    self.assertNotIn("frames=", log)
                    if stage == "reqbufs":
                        self.assertIn(f"error VIDIOC_S_CTRL id=0x9909cc value=1 errno={errno.EINVAL}", log)
                        self.assertIn(f"error VIDIOC_S_CTRL id=0x990a63 value=1 errno={errno.EINVAL}", log)
                        self.assertIn("ok VIDIOC_REQBUFS OUTPUT count=2", log)
                        self.assertIn("ok VIDIOC_REQBUFS CAPTURE count=3", log)
                        self.assertEqual(drv.mmaps_by_fd, {})

    def test_iris_empty_probe_starts_both_ports_without_user_buffers(self) -> None:
        out, cap = mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
        on, off = mfc.VIDIOC_STREAMON, mfc.VIDIOC_STREAMOFF
        args = self._iris_args + ["--stop-after", "streamon-empty"]
        both = [(on, cap), (on, out), (off, out), (off, cap)]
        for failure, expected in (
            (None, both),
            ((on, cap), [(on, cap)]),
            ((on, out), [(on, cap), (on, out), (off, cap)]),
            ((off, out), both),
            ((off, cap), both),
        ):
            with self.subTest(failure=failure):
                drv = self._iris_driver(fail=failure)
                with mock.patch.object(mfc, "open", create=True, side_effect=AssertionError("media open")):
                    rc, log = self._run_iris_cli(drv, args)
                self.assertEqual(rc, 0 if failure is None else 1, log)
                self.assertEqual([v for k, v in drv.events if k == "open"], ["/dev/video1"])
                self.assertEqual(drv.mmaps_by_fd, {})
                self.assertTrue(all(req not in (mfc.DMA_HEAP_IOCTL_ALLOC, mfc.VIDIOC_QBUF) for req, _ in drv.calls))
                start = drv.calls.index((mfc.VIDIOC_REQBUFS, out))
                self.assertEqual(drv.calls[start:], [(mfc.VIDIOC_REQBUFS, out), (mfc.VIDIOC_REQBUFS, cap)] + expected)
                self.assertIn("ok video close", log)
                self.assertEqual("probe complete streamon-empty" in log, failure is None)

    def test_iris_capture_probe_stops_on_allocation_queue_or_stream_failure(self) -> None:
        cap = mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
        args = self._iris_args + ["--stop-after", "streamon-capture"]
        for failure in (
            (mfc.DMA_HEAP_IOCTL_ALLOC, None), (mfc.VIDIOC_QBUF, cap),
            (mfc.VIDIOC_STREAMON, cap), (mfc.VIDIOC_STREAMOFF, cap),
        ):
            with self.subTest(failure=failure):
                drv = self._iris_driver(fail=failure)
                rc, log = self._run_iris_cli(drv, args)
                self.assertEqual(rc, 1, log)
                self.assertEqual(drv.calls[-1], failure)
                self.assertIn("ok video close", log)
                self.assertNotIn("probe complete", log)
                self.assertNotIn("begin VIDIOC_STREAMON OUTPUT", log)

    def test_iris_probe_failure_and_lost_trace_still_release_resources(self) -> None:
        out, cap = mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
        args = self._iris_args + ["--stop-after", "streamon-output"]
        for queue in (out, cap):
            drv = self._iris_driver(zero_queue=queue)
            rc, log = self._run_iris_cli(drv, args)
            self.assertEqual(rc, 1, log)
            self.assertNotIn("probe complete", log)
            self.assertEqual(drv.calls[-1], (mfc.VIDIOC_REQBUFS, queue))
        for req, label, queues in (
            (mfc.VIDIOC_REQBUFS, "VIDIOC_REQBUFS", []),
            (mfc.VIDIOC_STREAMON, "VIDIOC_STREAMON", [cap]),
            (mfc.VIDIOC_STREAMOFF, "VIDIOC_STREAMOFF", [out, cap]),
        ):
            with self.subTest(req=label):
                drv = self._iris_driver(fail=(req, out))
                rc, log = self._run_iris_cli(drv, args)
                self.assertEqual(rc, 1, log)
                self.assertIn(f"error {label} OUTPUT errno={errno.EIO}", log)
                self.assertNotIn(f"ok {label} OUTPUT", log)
                self.assertNotIn("probe complete", log)
                self.assertEqual([q for op, q in drv.calls if op == mfc.VIDIOC_STREAMOFF], queues)
                self.assertIn("ok video close", log)

        class BrokenTrace(io.StringIO):
            def write(self, text):
                if "ok VIDIOC_STREAMON CAPTURE" in text:
                    raise BrokenPipeError()
                return super().write(text)

        drv = self._iris_driver()
        rc, log = self._run_iris_cli(drv, args, stderr=BrokenTrace())
        self.assertEqual(rc, 1, log)
        self.assertIn("trace output lost", log)
        self.assertEqual(drv.calls[-2:], [(mfc.VIDIOC_STREAMON, cap), (mfc.VIDIOC_STREAMOFF, cap)])

    def test_iris_qbuf_probe_checks_frame_before_open_and_never_retries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "input.nv12"
            args = self._iris_args + ["--stop-after", "qbuf-output", "-i", str(src)]
            src.write_bytes(b"short")
            drv = self._iris_driver()
            self.assertEqual(self._run_iris_cli(drv, args)[0], 1)
            self.assertEqual(drv.events, [])
            src.write_bytes(b"\x20" * (640 * 384 * 3))
            out, cap = mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
            drv = self._iris_driver(fail=(mfc.VIDIOC_QBUF, out))
            rc, log = self._run_iris_cli(drv, args)
            self.assertEqual(rc, 1, log)
            self.assertNotIn("reached qbuf-output", log)
            self.assertEqual(drv.calls.count((mfc.VIDIOC_QBUF, out)), 1)
            self.assertEqual(drv.calls[-2:], [(mfc.VIDIOC_STREAMOFF, out), (mfc.VIDIOC_STREAMOFF, cap)])

    def test_iris_probe_rejects_wrong_arguments_and_nodes_before_setup(self) -> None:
        probe = ["--stop-after", "reqbufs"]
        args = self._iris_args + probe
        for argv in (
            probe, ["--raw-nv12", *probe], [*args, "--info"], [*args, "-i", "-"], [*args, "-o", "-"],
            [*args, "--dma-heap", "/dev/video2"],
            [*args, "--device", "/dev/vpu"], [*self._iris_args, "--stop-after", "qbuf-output", "-i", "-"],
            ["--trace-ioctls", "--info"], [*self._iris_args, "--trace-ioctls", "--test-pattern"],
            ["--raw-nv12", "--trace-ioctls", "--width", "640", "--height", "384", "-i", "-", "-o", "-"],
        ):
            with self.subTest(argv=argv):
                drv = self._iris_driver()
                self.assertEqual(self._run_iris_cli(drv, argv)[0], 2)
                self.assertEqual(drv.events, [])
        for node in ({"name": "qcom-iris-decoder"}, {"char": False}):
            drv = self._iris_driver()
            self.assertEqual(self._run_iris_cli(drv, args, **node)[0], 1)
            self.assertEqual(drv.events, [])
        wrong = _FakeMfcDriver(driver_name=b"iris_driver", card_name=b"Iris Decoder")
        self.assertEqual(self._run_iris_cli(wrong, args)[0], 1)
        self.assertEqual(wrong.events, [("open", "/dev/video1"), ("QUERYCAP", None), ("close", wrong.video_fd)])

    def test_trace_ioctls_keeps_raw_encode_and_drain_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "input.nv12"
            src.write_bytes(b"\x37" * (640 * 384 * 3))
            for trace in (False, True):
                drv = self._iris_driver()
                dst = pathlib.Path(td) / f"out-{trace}.h264"
                argv = self._iris_args + ["-i", str(src), "-o", str(dst)]
                rc, log = self._run_iris_cli(drv, argv + (["--trace-ioctls"] if trace else []))
                self.assertEqual(rc, 0, log)
                self.assertEqual(dst.read_bytes(), b"PKT[000:37]PKT[001:37]")
                self.assertTrue(drv.stop_cmd_received)
                self.assertIn("frames=2", log)
                self.assertEqual("begin VIDIOC_ENCODER_CMD" in log, trace)
                self.assertEqual("ok VIDIOC_DQBUF CAPTURE" in log, trace)
                self.assertNotIn("probe complete", log)

    def test_single_plane_nv12_encoder_and_dynamic_v4l2_and_tensor_g5_discovery(self) -> None:
        self.assertNotIn(b"\r", SCRIPT_PATH.read_bytes(), "CRLF detected in mfc-encode")
        self.assertEqual(ctypes.sizeof(mfc.V4L2FmtDesc), 64)
        self.assertEqual(mfc.VIDIOC_ENUM_FMT, 0xC0405602)

        # 1. Pure single-plane NV12 packer (fast path + strided/coded_height path)
        w, h = 32, 32
        y_src = bytes((row * 5 + col) & 0xFF for row in range(h) for col in range(w))
        uv_src = bytes((0x80 + row * 3 + col) & 0xFF for row in range(h // 2) for col in range(w))
        frame = y_src + uv_src
        dst_fast = bytearray(len(frame))
        mfc.pack_nv12_single_plane(frame, w, h, dst_fast, w)
        self.assertEqual(bytes(dst_fast), frame)

        stride, coded_h = 48, 36
        dst_strided = bytearray(b"\xEE" * (stride * coded_h * 3 // 2))
        mfc.pack_nv12_single_plane(frame, w, h, dst_strided, stride, coded_h)
        for row in range(h):
            off = row * stride
            self.assertEqual(bytes(dst_strided[off : off + w]), y_src[row * w : (row + 1) * w])
        uv_base = stride * coded_h
        for row in range(h // 2):
            off = uv_base + row * stride
            self.assertEqual(bytes(dst_strided[off : off + w]), uv_src[row * w : (row + 1) * w])

        # 2. Non-Exynos V4L2 M2M encoder rejecting NM12 -> falls back to 1-plane NV12 + VIDIOC_ENCODER_CMD(STOP)
        class _FakeSinglePlaneVenusDriver(_FakeMfcDriver):
            def ioctl(self, fd: int, req: int, arg: object) -> int:
                if fd == self.video_fd and req == mfc.VIDIOC_S_FMT:
                    assert isinstance(arg, mfc.V4L2Format)
                    if arg.type == mfc.V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE:
                        if arg.fmt.pix_mp.pixelformat == mfc.PIX_FMT_NV12M:
                            raise OSError(errno.EINVAL, "NM12 unsupported, use NV12")
                        if arg.fmt.pix_mp.pixelformat != mfc.PIX_FMT_NV12:
                            raise OSError(errno.EINVAL, "expected NV12")
                        self.width = int(arg.fmt.pix_mp.width)
                        self.height = int(arg.fmt.pix_mp.height)
                        self.y_stride = self.width + self.stride_pad
                        self.out_fmt_set = True
                        self.events.append(("S_FMT", "OUT_NV12"))
                        return 0
                if fd == self.video_fd and req == mfc.VIDIOC_G_FMT:
                    assert isinstance(arg, mfc.V4L2Format)
                    arg.fmt.pix_mp.width = self.width
                    arg.fmt.pix_mp.height = self.height
                    arg.fmt.pix_mp.pixelformat = mfc.PIX_FMT_NV12
                    arg.fmt.pix_mp.num_planes = 1
                    arg.fmt.pix_mp.plane_fmt[0].bytesperline = self.y_stride
                    arg.fmt.pix_mp.plane_fmt[0].sizeimage = self.y_stride * self.height * 3 // 2
                    self.events.append(("G_FMT", "OUT_NV12"))
                    return 0
                return super().ioctl(fd, req, arg)

        venus_drv = _FakeSinglePlaneVenusDriver(
            driver_name=b"qcom-venus",
            card_name=b"Qualcomm Venus",
            stride_pad=16,
            pipeline_delay=1,
            eos_mode="flag_last",
        )
        out_buf = io.BytesIO()
        with self._run_with_driver(venus_drv):
            with mfc.ExynosMfcEncoder(w, h, "h264", device="/dev/video33", out_buffers=2, cap_buffers=2) as enc:
                self.assertEqual(enc._out_num_planes, 1)
                self.assertEqual(enc._out_pixfmt, mfc.PIX_FMT_NV12)
                for idx in range(3):
                    fr = bytes([0x10 + idx]) * (w * h) + b"\x80" * (w * (h // 2))
                    enc.encode_frame(fr, out_buf)
                enc.flush(out_buf)
                self.assertEqual(enc.packets_emitted, 3)

        self.assertIn(("S_FMT", "OUT_NV12"), venus_drv.events)
        self.assertIn(("ENCODER_CMD", mfc.V4L2_ENC_CMD_STOP), venus_drv.events)
        self.assertEqual(venus_drv.open_fds, set())
        # 2 single-plane OUT + 2 CAP = 4 DMA-BUFs + heap + video = 6 fds closed
        self.assertEqual(len(venus_drv.closed_fds), 6)
        self.assertEqual([cid for cid, _ in venus_drv.ctrl_attempts if 0x00992000 <= cid < 0x00993000], [])

        # 3. Dynamic V4L2 M2M encoder discovery (GS101 skipping -secure, Qualcomm Venus) + Tensor G5 VPU diagnostic
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            dev_dir = root / "dev"
            dev_dir.mkdir()

            def _add_v4l2(vid: str, name: str, drv: str) -> None:
                (dev_dir / vid).write_text("", encoding="utf-8")
                vdir = sysfs / "class" / "video4linux" / vid
                (vdir / "device").mkdir(parents=True)
                (vdir / "name").write_text(f"{name}\n", encoding="utf-8")
                ddir = sysfs / "drivers" / drv
                ddir.mkdir(parents=True, exist_ok=True)
                (vdir / "device" / "driver").symlink_to(ddir)

            # Secure nodes must be ignored; non-secure encoder discovered dynamically
            _add_v4l2("video6", "s5p-mfc-dec", "s5p-mfc")
            _add_v4l2("video8", "s5p-mfc-enc-secure", "s5p-mfc")
            _add_v4l2("video33", "qcom-venus-encoder", "qcom-venus")
            self.assertEqual(
                mfc.resolve_encoder_device(None, sysfs_root=sysfs, dev_dir=dev_dir, proc_modules=root / "no_mods", vendor_root=root / "no_v", probe_ioctl=False),
                str(dev_dir / "video33"),
            )

            # Tensor G5 (rango): no V4L2 M2M, vpu_codec + video_codec + jpu_codec present -> clear diagnostic
            g5_sys = root / "g5_sys"
            g5_dev = root / "g5_dev"
            g5_dev.mkdir()
            (g5_sys / "class" / "vpu_codec" / "vpu0").mkdir(parents=True)
            (g5_dev / "vpu0").write_text("", encoding="utf-8")
            (g5_sys / "class" / "video_codec" / "bigo").mkdir(parents=True)
            (g5_dev / "bigo").write_text("", encoding="utf-8")
            g5_mods = root / "g5_mods"
            g5_mods.write_text("vpu 122880 0 - Live 0x0\nbigo 65536 0 - Live 0x0\n", encoding="utf-8")
            g5_vendor = root / "g5_vendor"
            (g5_vendor / "lib64").mkdir(parents=True)
            (g5_vendor / "bin" / "hw").mkdir(parents=True)
            (g5_vendor / "lib64" / "libgc2_vdi_vpu.so").write_bytes(b"\x7fELF")
            (g5_vendor / "bin" / "hw" / "google.hardware.media.c2@3.0-service").write_bytes(b"\x7fELF")

            no_worker_dir = root / "no_vpu_worker"
            info = mfc.discover_video_backends(
                sysfs_root=g5_sys,
                dev_dir=g5_dev,
                proc_modules=g5_mods,
                vendor_root=g5_vendor,
                vpu_lib_dir=no_worker_dir,
                probe_ioctl=False,
            )
            self.assertEqual(info["backend"], "tensor-g5-custom")
            self.assertTrue(info["tensor_g5"]["vpu"]["present"])
            self.assertFalse(info["tensor_g5"]["vpu"]["worker_present"])
            self.assertTrue(info["tensor_g5"]["vpu"]["codec2_lib_present"])
            self.assertTrue(info["tensor_g5"]["vpu"]["codec2_service_present"])
            self.assertTrue(info["tensor_g5"]["bigocean"]["present"])

            with self.assertRaises(RuntimeError) as ctx:
                mfc.resolve_encoder_device(
                    None,
                    sysfs_root=g5_sys,
                    dev_dir=g5_dev,
                    proc_modules=g5_mods,
                    vendor_root=g5_vendor,
                    vpu_lib_dir=no_worker_dir,
                    probe_ioctl=False,
                )
            msg = str(ctx.exception)
            self.assertIn("vpu0", msg)
            self.assertIn("bigo", msg)
            self.assertIn("libgc2_vdi_vpu.so", msg)
            self.assertIn("google.hardware.media.c2@3.0-service", msg)

            # With headless-vpu-worker installed: backend becomes wave6-vpu and resolves /dev/vpu0
            vpu_lib = root / "vpu_lib"
            vpu_lib.mkdir()
            (vpu_lib / "headless-vpu-worker").write_bytes(b"\x7fELF")
            w6_info = mfc.discover_video_backends(
                sysfs_root=g5_sys,
                dev_dir=g5_dev,
                proc_modules=g5_mods,
                vendor_root=g5_vendor,
                vpu_lib_dir=vpu_lib,
                probe_ioctl=False,
            )
            self.assertEqual(w6_info["backend"], "wave6-vpu")
            self.assertTrue(w6_info["wave6_vpu"]["ready"])
            self.assertEqual(
                mfc.resolve_encoder_device(
                    None,
                    sysfs_root=g5_sys,
                    dev_dir=g5_dev,
                    proc_modules=g5_mods,
                    vendor_root=g5_vendor,
                    vpu_lib_dir=vpu_lib,
                    probe_ioctl=False,
                ),
                str(g5_dev / "vpu0"),
            )

            # `--info --json` CLI works without `-o/--output`
            info_out = io.StringIO()
            with (
                mock.patch.object(mfc, "discover_video_backends", return_value=info),
                contextlib.redirect_stdout(info_out),
            ):
                rc_info = mfc.main(["--info", "--json"])
            self.assertEqual(rc_info, 0)
            self.assertEqual(json.loads(info_out.getvalue())["backend"], "tensor-g5-custom")

    def test_rejects_clamped_unsupported_capture_codec_fourcc(self) -> None:
        drv = _FakeMfcDriver(driver_name=b"qcom-venus", card_name=b"qcom-venus-encoder")
        orig_ioctl = drv.ioctl

        def clamped_ioctl(fd: int, req: int, arg: object) -> int:
            if req == mfc.VIDIOC_S_FMT and getattr(arg, "type", None) == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                rc = orig_ioctl(fd, req, arg)
                arg.fmt.pix_mp.pixelformat = mfc.CODEC_FOURCC["vp8"]  # type: ignore[attr-defined]
                return rc
            if req == mfc.VIDIOC_ENUM_FMT and getattr(arg, "type", None) == mfc.V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE:
                if getattr(arg, "index", 0) == 0:
                    arg.pixelformat = mfc.CODEC_FOURCC["vp8"]  # type: ignore[attr-defined]
                    return 0
                raise OSError(errno.EINVAL, "end of formats")
            return orig_ioctl(fd, req, arg)

        drv.ioctl = clamped_ioctl  # type: ignore[method-assign]
        with self._run_with_driver(drv):
            with self.assertRaises(RuntimeError) as ctx:
                with mfc.ExynosMfcEncoder(64, 32, "h264"):
                    pass
        self.assertIn("does not support codec 'h264'", str(ctx.exception))
        self.assertIn("VP80", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
