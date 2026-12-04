#!/usr/bin/env python3
"""Zero-copy DMA-BUF hardware video encoder CLI for Samsung Exynos MFC (/dev/video7).

Uses the Linux V4L2 M2M multi-planar API with V4L2_MEMORY_DMABUF buffers allocated
from /dev/dma_heap/system (verified on Pixel 6 Pro / GS101 Linux 6.1 exynos_mfc).

Supports two operating modes:
  1. Raw NV12 pipe mode (`--raw-nv12`): reads packed NV12 frames from stdin or a
     file and emits raw encoded elementary bitstream to stdout or a file.
  2. Auto-ffmpeg transcode mode (default): decodes any media file, stream, or
     synthetic `testsrc2` pattern via ffmpeg into NV12, encodes on MFC hardware,
     and writes raw bitstream (.h264/.hevc/.264/.265/.ivf) or muxes directly into
     a container (.mp4/.mkv/.ts/.mov/.webm) with optional audio stream copy.
"""

from __future__ import annotations

import argparse
from collections import deque
import ctypes
import errno
from fractions import Fraction
import json
import mmap
import os
import pathlib
import re
import select
import shutil
import struct
import subprocess
import sys
import time
from typing import BinaryIO, Sequence

try:
    import fcntl
except ImportError:  # Non-POSIX hosts (e.g. Windows running unit tests)
    fcntl = None  # type: ignore[assignment]


DEFAULT_DEVICE = "/dev/video7"
DEFAULT_DMA_HEAP = "/dev/dma_heap/system"
DEFAULT_BITRATE = 4_000_000
DEFAULT_GOP = 60
DEFAULT_FPS = 30.0
DEFAULT_TEST_WIDTH = 1920
DEFAULT_TEST_HEIGHT = 1080
DEFAULT_TEST_DURATION = 5.0
DEFAULT_OUT_BUFFERS = 4
DEFAULT_CAP_BUFFERS = 4

MIN_DIMENSION = 32
PAGE_SIZE = 4096
MFC_DMA_TRAILING_PAD = 256
VIDEO_MAX_PLANES = 8


def fourcc(code: str) -> int:
    """Pack a 4-character ASCII FourCC string into a little-endian uint32."""
    if len(code) != 4 or not code.isascii():
        raise ValueError(f"fourcc must be 4 ASCII characters, got {code!r}")
    raw = code.encode("ascii")
    return raw[0] | (raw[1] << 8) | (raw[2] << 16) | (raw[3] << 24)


def fourcc_to_str(value: int) -> str:
    """Decode a little-endian uint32 FourCC back into a 4-character string."""
    return bytes(
        (
            value & 0xFF,
            (value >> 8) & 0xFF,
            (value >> 16) & 0xFF,
            (value >> 24) & 0xFF,
        )
    ).decode("ascii", errors="replace")


PIX_FMT_NV12M = fourcc("NM12")

CODEC_FOURCC: dict[str, int] = {
    "h264": fourcc("H264"),
    "hevc": fourcc("HEVC"),
    "vp8": fourcc("VP80"),
    "vp9": fourcc("VP90"),
}

CODEC_FFMPEG_DEMUXER: dict[str, str] = {
    "h264": "h264",
    "hevc": "hevc",
    "vp8": "ivf",
    "vp9": "ivf",
}

CONTAINER_EXTENSIONS = frozenset({".mp4", ".mkv", ".ts", ".m2ts", ".mov", ".webm"})
RAW_BITSTREAM_EXTENSIONS = frozenset({".h264", ".264", ".hevc", ".h265", ".265", ".ivf", ".vp8", ".vp9"})

# Linux DMA-BUF heap & sync ioctls (uapi/linux/dma-heap.h, uapi/linux/dma-buf.h)
DMA_HEAP_IOCTL_ALLOC = 0xC0184800  # _IOWR('H', 0x0, struct dma_heap_allocation_data [24])
DMA_BUF_IOCTL_SYNC = 0x40086200    # _IOW('b', 0x0, struct dma_buf_sync [8])

DMA_BUF_SYNC_READ = 1 << 0
DMA_BUF_SYNC_WRITE = 2 << 0
DMA_BUF_SYNC_START = 0 << 2
DMA_BUF_SYNC_END = 1 << 2

# Linux 64-bit V4L2 ioctl numbers (uapi/linux/videodev2.h)
VIDIOC_QUERYCAP = 0x80685600     # _IOR('V',  0, struct v4l2_capability [104])
VIDIOC_G_FMT = 0xC0D05604        # _IOWR('V', 4, struct v4l2_format [208])
VIDIOC_S_FMT = 0xC0D05605        # _IOWR('V', 5, struct v4l2_format [208])
VIDIOC_REQBUFS = 0xC0145608      # _IOWR('V', 8, struct v4l2_requestbuffers [20])
VIDIOC_QBUF = 0xC058560F         # _IOWR('V', 15, struct v4l2_buffer [88])
VIDIOC_DQBUF = 0xC0585611        # _IOWR('V', 17, struct v4l2_buffer [88])
VIDIOC_STREAMON = 0x40045612     # _IOW('V', 18, int [4])
VIDIOC_STREAMOFF = 0x40045613    # _IOW('V', 19, int [4])
VIDIOC_S_PARM = 0xC0CC5616       # _IOWR('V', 22, struct v4l2_streamparm [204])
VIDIOC_S_CTRL = 0xC008561C       # _IOWR('V', 28, struct v4l2_control [8])
VIDIOC_ENCODER_CMD = 0xC028564D  # _IOWR('V', 77, struct v4l2_encoder_cmd [40])

# V4L2 enums & flags
V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE = 9
V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE = 10
V4L2_MEMORY_DMABUF = 4
V4L2_FIELD_NONE = 1

V4L2_BUF_FLAG_KEYFRAME = 0x00000008
V4L2_BUF_FLAG_ERROR = 0x00000040
V4L2_BUF_FLAG_LAST = 0x00100000

V4L2_ENC_CMD_START = 0
V4L2_ENC_CMD_STOP = 1

# V4L2 MPEG/codec encoder controls (uapi/linux/v4l2-controls.h)
V4L2_CID_MPEG_VIDEO_GOP_SIZE = 0x009909CB
V4L2_CID_MPEG_VIDEO_BITRATE = 0x009909CF
V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE = 0x009909D7
V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR = 0x00990A84

POLLIN = getattr(select, "POLLIN", 0x0001)
POLLOUT = getattr(select, "POLLOUT", 0x0004)
POLLERR = getattr(select, "POLLERR", 0x0008)

O_CLOEXEC = getattr(os, "O_CLOEXEC", 0x80000)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0x800)


# ---------------------------------------------------------------------------
# 64-bit Linux (ARM64 / x86_64 LP64) UAPI ctypes definitions
# Fixed-width c_int64/c_uint64 are used for LP64 `long`/`time_t` fields so
# struct layouts stay identical and unit-testable on Windows LLP64 hosts too.
# ---------------------------------------------------------------------------


class DmaHeapAllocationData(ctypes.Structure):
    _fields_ = [
        ("len", ctypes.c_uint64),
        ("fd", ctypes.c_uint32),
        ("fd_flags", ctypes.c_uint32),
        ("heap_flags", ctypes.c_uint64),
    ]


class DmaBufSync(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_uint64),
    ]


class V4L2Capability(ctypes.Structure):
    _fields_ = [
        ("driver", ctypes.c_char * 16),
        ("card", ctypes.c_char * 32),
        ("bus_info", ctypes.c_char * 32),
        ("version", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("device_caps", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


class V4L2PlanePixFormat(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("sizeimage", ctypes.c_uint32),
        ("bytesperline", ctypes.c_uint32),
        ("reserved", ctypes.c_uint16 * 6),
    ]


class V4L2PixFormatMplane(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("pixelformat", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("plane_fmt", V4L2PlanePixFormat * VIDEO_MAX_PLANES),
        ("num_planes", ctypes.c_uint8),
        ("flags", ctypes.c_uint8),
        ("ycbcr_enc", ctypes.c_uint8),
        ("quantization", ctypes.c_uint8),
        ("xfer_func", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8 * 7),
    ]


class V4L2FormatUnion(ctypes.Union):
    _fields_ = [
        ("pix_mp", V4L2PixFormatMplane),
        ("raw_data", ctypes.c_uint8 * 200),
    ]


class V4L2Format(ctypes.Structure):
    # On 64-bit Linux, union fmt contains pointers (v4l2_window) and is 8-byte
    # aligned, requiring an explicit 4-byte pad after `type`.
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("_pad", ctypes.c_uint32),
        ("fmt", V4L2FormatUnion),
    ]


class V4L2RequestBuffers(ctypes.Structure):
    _fields_ = [
        ("count", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("flags", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8 * 3),
    ]


class V4L2PlaneM(ctypes.Union):
    _fields_ = [
        ("mem_offset", ctypes.c_uint32),
        ("userptr", ctypes.c_uint64),
        ("fd", ctypes.c_int32),
    ]


class V4L2Plane(ctypes.Structure):
    _fields_ = [
        ("bytesused", ctypes.c_uint32),
        ("length", ctypes.c_uint32),
        ("m", V4L2PlaneM),
        ("data_offset", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 11),
    ]


class V4L2Timeval(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_int64),
        ("tv_usec", ctypes.c_int64),
    ]


class V4L2Timecode(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("frames", ctypes.c_uint8),
        ("seconds", ctypes.c_uint8),
        ("minutes", ctypes.c_uint8),
        ("hours", ctypes.c_uint8),
        ("userbits", ctypes.c_uint8 * 4),
    ]


class V4L2BufferM(ctypes.Union):
    _fields_ = [
        ("offset", ctypes.c_uint32),
        ("userptr", ctypes.c_uint64),
        ("planes", ctypes.POINTER(V4L2Plane)),
        ("fd", ctypes.c_int32),
    ]


class V4L2Buffer(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("bytesused", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("timestamp", V4L2Timeval),
        ("timecode", V4L2Timecode),
        ("sequence", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("m", V4L2BufferM),
        ("length", ctypes.c_uint32),
        ("reserved2", ctypes.c_uint32),
        ("request_fd", ctypes.c_int32),
    ]


class V4L2Control(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("value", ctypes.c_int32),
    ]


class V4L2Fract(ctypes.Structure):
    _fields_ = [
        ("numerator", ctypes.c_uint32),
        ("denominator", ctypes.c_uint32),
    ]


class V4L2OutputParm(ctypes.Structure):
    _fields_ = [
        ("capability", ctypes.c_uint32),
        ("outputmode", ctypes.c_uint32),
        ("timeperframe", V4L2Fract),
        ("extendedmode", ctypes.c_uint32),
        ("writebuffers", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 4),
    ]


class V4L2StreamParmUnion(ctypes.Union):
    _fields_ = [
        ("output", V4L2OutputParm),
        ("raw_data", ctypes.c_uint8 * 200),
    ]


class V4L2StreamParm(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("parm", V4L2StreamParmUnion),
    ]


class V4L2EncoderCmd(ctypes.Structure):
    _fields_ = [
        ("cmd", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("raw", ctypes.c_uint32 * 8),
    ]


EXPECTED_ABI_SIZES: dict[type[ctypes.Structure], int] = {
    DmaHeapAllocationData: 24,
    DmaBufSync: 8,
    V4L2Capability: 104,
    V4L2PlanePixFormat: 20,
    V4L2PixFormatMplane: 192,
    V4L2Format: 208,
    V4L2RequestBuffers: 20,
    V4L2Plane: 64,
    V4L2Timeval: 16,
    V4L2Timecode: 16,
    V4L2Buffer: 88,
    V4L2Control: 8,
    V4L2Fract: 8,
    V4L2OutputParm: 40,
    V4L2StreamParm: 204,
    V4L2EncoderCmd: 40,
}


def verify_v4l2_abi_sizes() -> None:
    """Assert exact 64-bit Linux UAPI struct sizes and critical LP64 field offsets."""
    for cls, expected in EXPECTED_ABI_SIZES.items():
        actual = ctypes.sizeof(cls)
        if actual != expected:
            raise AssertionError(
                f"ABI size mismatch for {cls.__name__}: expected {expected} bytes, got {actual}"
            )
    expected_offsets = (
        ("V4L2Format.fmt", V4L2Format.fmt.offset, 8),
        ("V4L2Plane.m", V4L2Plane.m.offset, 8),
        ("V4L2Plane.data_offset", V4L2Plane.data_offset.offset, 16),
        ("V4L2Buffer.timestamp", V4L2Buffer.timestamp.offset, 24),
        ("V4L2Buffer.timecode", V4L2Buffer.timecode.offset, 40),
        ("V4L2Buffer.m", V4L2Buffer.m.offset, 64),
        ("V4L2Buffer.length", V4L2Buffer.length.offset, 72),
        ("V4L2StreamParm.parm", V4L2StreamParm.parm.offset, 4),
    )
    for name, actual, expected in expected_offsets:
        if actual != expected:
            raise AssertionError(f"ABI offset mismatch for {name}: expected {expected}, got {actual}")


if sys.platform.startswith("linux") and ctypes.sizeof(ctypes.c_void_p) == 8:
    verify_v4l2_abi_sizes()


# ---------------------------------------------------------------------------
# Pure geometry, packing, and CLI helpers
# ---------------------------------------------------------------------------


def align_up(value: int, alignment: int) -> int:
    """Round `value` up to the next multiple of `alignment`."""
    if value < 0:
        raise ValueError(f"value must be non-negative, got {value}")
    if alignment <= 0:
        raise ValueError(f"alignment must be positive, got {alignment}")
    return ((value + alignment - 1) // alignment) * alignment


def validate_dimensions(width: int, height: int) -> None:
    """Ensure NV12 video dimensions are even integers >= 32."""
    for label, val in (("width", width), ("height", height)):
        if val < MIN_DIMENSION:
            raise ValueError(f"{label} must be >= {MIN_DIMENSION}, got {val}")
        if val % 2 != 0:
            raise ValueError(f"{label} must be an even integer for NV12, got {val}")


def compute_mfc_plane_sizes(
    width: int,
    height: int,
    y_stride: int,
    uv_stride: int,
    driver_y_sizeimage: int = 0,
    driver_uv_sizeimage: int = 0,
) -> tuple[int, int, int, int]:
    """Compute NV12M plane payload sizes and page-aligned DMA-BUF allocation sizes.

    Enforces Samsung Exynos MFC's 256-byte trailing DMA padding and allocates
    page-aligned DMA-BUFs with at least 4096 bytes of headroom over `sizeimage`.
    Returns `(y_size, uv_size, y_alloc, uv_alloc)`.
    """
    validate_dimensions(width, height)
    if y_stride < width:
        raise ValueError(f"y_stride ({y_stride}) must be >= width ({width})")
    if uv_stride < width:
        raise ValueError(f"uv_stride ({uv_stride}) must be >= width ({width})")
    y_size = max(driver_y_sizeimage, y_stride * height + MFC_DMA_TRAILING_PAD)
    uv_size = max(driver_uv_sizeimage, uv_stride * (height // 2) + MFC_DMA_TRAILING_PAD)
    y_alloc = align_up(y_size + PAGE_SIZE, PAGE_SIZE)
    uv_alloc = align_up(uv_size + PAGE_SIZE, PAGE_SIZE)
    return y_size, uv_size, y_alloc, uv_alloc


def compute_capture_buf_size(width: int, height: int, driver_sizeimage: int = 0) -> int:
    """Compute page-aligned capture bitstream buffer size (>=2 MiB, >=8 MiB for 4K)."""
    validate_dimensions(width, height)
    min_bytes = 8 * 1024 * 1024 if (width * height) >= (3840 * 2160) else 2 * 1024 * 1024
    return align_up(max(min_bytes, width * height, driver_sizeimage), PAGE_SIZE)


def pack_nv12_planes(
    frame: bytes | bytearray | memoryview,
    width: int,
    height: int,
    y_dst: mmap.mmap | bytearray | memoryview,
    y_stride: int,
    uv_dst: mmap.mmap | bytearray | memoryview,
    uv_stride: int,
) -> None:
    """Copy a tightly packed NV12 frame into strided 2-plane NV12M DMA-BUF views."""
    validate_dimensions(width, height)
    if y_stride < width:
        raise ValueError(f"y_stride ({y_stride}) must be >= width ({width})")
    if uv_stride < width:
        raise ValueError(f"uv_stride ({uv_stride}) must be >= width ({width})")

    y_bytes = width * height
    uv_rows = height // 2
    uv_bytes = width * uv_rows
    expected_len = y_bytes + uv_bytes
    if len(frame) != expected_len:
        raise ValueError(f"expected packed NV12 frame of {expected_len} bytes, got {len(frame)}")

    mv = memoryview(frame)

    if y_stride == width:
        y_dst[0:y_bytes] = mv[0:y_bytes]
    else:
        src_off = 0
        dst_off = 0
        for _ in range(height):
            y_dst[dst_off : dst_off + width] = mv[src_off : src_off + width]
            src_off += width
            dst_off += y_stride

    if uv_stride == width:
        uv_dst[0:uv_bytes] = mv[y_bytes : y_bytes + uv_bytes]
    else:
        src_off = y_bytes
        dst_off = 0
        for _ in range(uv_rows):
            uv_dst[dst_off : dst_off + width] = mv[src_off : src_off + width]
            src_off += width
            dst_off += uv_stride


def parse_bitrate(value: str | int) -> int:
    """Parse bitrate in bps (accepts integers or suffixes like '4M', '2.5M', '500k')."""
    if isinstance(value, int):
        if value <= 0:
            raise ValueError(f"bitrate must be positive, got {value}")
        return value
    s = value.strip().lower()
    if not s:
        raise ValueError("bitrate must not be empty")
    mult = 1
    if s.endswith("m"):
        mult = 1_000_000
        s = s[:-1]
    elif s.endswith("k"):
        mult = 1_000
        s = s[:-1]
    try:
        num = float(s) if "." in s else int(s)
    except ValueError as exc:
        raise ValueError(f"invalid bitrate {value!r}") from exc
    bps = int(round(num * mult))
    if bps <= 0:
        raise ValueError(f"bitrate must be positive, got {value!r}")
    return bps


def parse_frame_rate(raw: str | None) -> float | None:
    """Parse an ffprobe frame-rate string such as '30000/1001' or '30'."""
    if not raw:
        return None
    s = raw.strip()
    if not s or s in ("0/0", "N/A"):
        return None
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
        except ValueError:
            return None
        if num <= 0 or den <= 0:
            return None
        return num / den
    try:
        val = float(s)
    except ValueError:
        return None
    return val if val > 0 else None


def fps_to_timeperframe(fps: float) -> tuple[int, int]:
    """Convert fps to V4L2 timeperframe (numerator, denominator) = 1 / fps."""
    if fps <= 0:
        raise ValueError(f"fps must be positive, got {fps}")
    frac = Fraction(fps).limit_denominator(10000)
    return frac.denominator, frac.numerator


def is_container_output(output_path: str) -> bool:
    """Return True if `output_path` requires container muxing via ffmpeg."""
    if output_path == "-":
        return False
    return pathlib.Path(output_path).suffix.lower() in CONTAINER_EXTENSIONS


def is_local_file_input(input_path: str | None) -> bool:
    """Return True if `input_path` refers to a local file (eligible for audio copy)."""
    if not input_path or input_path == "-":
        return False
    return "://" not in input_path


def ensure_distinct_io_paths(input_path: str | None, output_path: str) -> None:
    """Reject identical input and output files (including symlinks/hardlinks) before writing."""
    if not input_path or input_path == "-" or output_path == "-" or "://" in input_path:
        return
    in_p = pathlib.Path(input_path)
    out_p = pathlib.Path(output_path)
    try:
        if in_p.exists() and out_p.exists() and os.path.samefile(in_p, out_p):
            raise ValueError(
                f"input and output refer to the same file ({input_path!r}); refusing to overwrite input in place"
            )
    except OSError:
        pass
    try:
        if in_p.resolve(strict=False) == out_p.resolve(strict=False):
            raise ValueError(
                f"input and output resolve to the same path ({input_path!r}); refusing to overwrite input in place"
            )
    except OSError:
        pass


def build_ivf_file_header(width: int, height: int, codec: str, fps: float) -> bytes:
    """Build a 32-byte IVF container header for VP8/VP9 elementary frames."""
    if codec not in ("vp8", "vp9"):
        raise ValueError(f"IVF framing is only defined for vp8/vp9, got {codec!r}")
    validate_dimensions(width, height)
    tpf_num, tpf_den = fps_to_timeperframe(fps)  # fps = tpf_den / tpf_num
    fourcc_bytes = b"VP80" if codec == "vp8" else b"VP90"
    return struct.pack(
        "<4sHH4sHHIIII",
        b"DKIF",
        0,
        32,
        fourcc_bytes,
        width,
        height,
        tpf_den,
        tpf_num,
        0,
        0,
    )


def build_ivf_frame_header(payload_len: int, pts: int) -> bytes:
    """Build a 12-byte per-frame IVF header (uint32 size + uint64 pts)."""
    if payload_len < 0 or pts < 0:
        raise ValueError(f"invalid IVF frame header values: payload_len={payload_len}, pts={pts}")
    return struct.pack("<IQ", payload_len, pts)


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    """Read up to `size` bytes from a potentially chunked pipe until full or EOF."""
    first = stream.read(size)
    if not first or len(first) == size:
        return first
    chunks = [first]
    got = len(first)
    while got < size:
        chunk = stream.read(size - got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# OS / ioctl / mmap / poll wrappers (centralized for clean unit testing)
# ---------------------------------------------------------------------------


def _ioctl(fd: int, req: int, arg: object) -> int:
    if fcntl is None:
        raise OSError(errno.ENOSYS, "fcntl.ioctl is only supported on Linux/POSIX")
    return fcntl.ioctl(fd, req, arg, True)


def _mmap_dmabuf(fd: int, size: int) -> mmap.mmap:
    prot = getattr(mmap, "PROT_READ", 1) | getattr(mmap, "PROT_WRITE", 2)
    flags = getattr(mmap, "MAP_SHARED", 1)
    return mmap.mmap(fd, size, flags=flags, prot=prot)


def _poll_fd(fd: int, events: int, timeout_ms: int) -> int:
    if hasattr(select, "poll"):
        poller = select.poll()
        poller.register(fd, events)
        ready = poller.poll(timeout_ms)
        return ready[0][1] if ready else 0
    rlist = [fd] if (events & POLLIN) else []
    wlist = [fd] if (events & POLLOUT) else []
    xlist = [fd] if (events & POLLERR) else []
    r, w, x = select.select(rlist, wlist, xlist, max(0.0, timeout_ms / 1000.0))
    revents = 0
    if r:
        revents |= POLLIN
    if w:
        revents |= POLLOUT
    if x:
        revents |= POLLERR
    return revents


def _sync_dmabuf(fd: int, flags: int) -> None:
    """Best-effort DMA_BUF_IOCTL_SYNC for CPU cache coherency on ARM64."""
    sync = DmaBufSync(flags=flags)
    try:
        _ioctl(fd, DMA_BUF_IOCTL_SYNC, sync)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTTY, errno.EOPNOTSUPP, errno.ENOSYS):
            raise


# ---------------------------------------------------------------------------
# Samsung Exynos MFC Zero-Copy DMA-BUF V4L2 M2M Encoder
# ---------------------------------------------------------------------------


class _OutputSlot:
    __slots__ = ("index", "y_fd", "y_mm", "uv_fd", "uv_mm")

    def __init__(
        self,
        index: int,
        y_fd: int,
        y_mm: mmap.mmap,
        uv_fd: int,
        uv_mm: mmap.mmap,
    ) -> None:
        self.index = index
        self.y_fd = y_fd
        self.y_mm = y_mm
        self.uv_fd = uv_fd
        self.uv_mm = uv_mm


class _CaptureSlot:
    __slots__ = ("index", "fd", "mm", "alloc_size")

    def __init__(self, index: int, fd: int, mm: mmap.mmap, alloc_size: int) -> None:
        self.index = index
        self.fd = fd
        self.mm = mm
        self.alloc_size = alloc_size


class ExynosMfcEncoder:
    """Stateful V4L2 M2M zero-copy DMA-BUF video encoder for Samsung Exynos MFC."""

    def __init__(
        self,
        width: int,
        height: int,
        codec: str = "h264",
        *,
        device: str = DEFAULT_DEVICE,
        dma_heap: str = DEFAULT_DMA_HEAP,
        bitrate: int = DEFAULT_BITRATE,
        gop: int = DEFAULT_GOP,
        fps: float = DEFAULT_FPS,
        out_buffers: int = DEFAULT_OUT_BUFFERS,
        cap_buffers: int = DEFAULT_CAP_BUFFERS,
        poll_timeout_s: float = 5.0,
        verbose: bool = False,
    ) -> None:
        validate_dimensions(width, height)
        if codec not in CODEC_FOURCC:
            raise ValueError(f"unsupported codec {codec!r}; expected one of {', '.join(CODEC_FOURCC)}")
        if bitrate <= 0:
            raise ValueError(f"bitrate must be positive, got {bitrate}")
        if gop < 1:
            raise ValueError(f"gop must be >= 1, got {gop}")
        if fps <= 0:
            raise ValueError(f"fps must be positive, got {fps}")
        if out_buffers < 1 or cap_buffers < 1:
            raise ValueError("out_buffers and cap_buffers must be >= 1")

        self.width = width
        self.height = height
        self.codec = codec
        self.device = device
        self.dma_heap = dma_heap
        self.bitrate = bitrate
        self.gop = gop
        self.fps = fps
        self.requested_out_buffers = out_buffers
        self.requested_cap_buffers = cap_buffers
        self.poll_timeout_s = poll_timeout_s
        self.verbose = verbose

        self._video_fd: int | None = None
        self._heap_fd: int | None = None
        self._dmabuf_fds: list[int] = []
        self._mmaps: list[mmap.mmap] = []
        self._out_slots: list[_OutputSlot] = []
        self._cap_slots: list[_CaptureSlot] = []
        self._free_out: deque[int] = deque()

        self._out_streaming = False
        self._cap_streaming = False
        self._queued_out_count = 0
        self._queued_cap_count = 0
        self._stopping = False
        self._eos_reached = False
        self._ivf_framing = codec in ("vp8", "vp9")
        self._ivf_header_written = False

        self.driver_name = ""
        self.card_name = ""
        self.y_stride = width
        self.uv_stride = width
        self.y_size = 0
        self.uv_size = 0
        self.y_alloc = 0
        self.uv_alloc = 0
        self.cap_size = 0
        self.cap_alloc = 0

        self.frames_submitted = 0
        self.packets_emitted = 0
        self.bytes_written = 0

    def __enter__(self) -> ExynosMfcEncoder:
        self.open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[headless-mfc-encode] {msg}", file=sys.stderr)

    def _set_ctrl_best_effort(self, ctrl_id: int, value: int, name: str) -> None:
        assert self._video_fd is not None
        ctrl = V4L2Control(id=ctrl_id, value=value)
        try:
            _ioctl(self._video_fd, VIDIOC_S_CTRL, ctrl)
        except OSError as exc:
            if exc.errno in (errno.EINVAL, errno.ENOTTY, errno.ERANGE, errno.EOPNOTSUPP):
                print(
                    f"[headless-mfc-encode] WARNING: control {name} ({ctrl_id:#x}={value}) "
                    f"ignored by driver: {exc}",
                    file=sys.stderr,
                )
            else:
                raise

    def _alloc_dmabuf(self, size: int) -> tuple[int, mmap.mmap]:
        assert self._heap_fd is not None
        alloc_size = align_up(size, PAGE_SIZE)
        req = DmaHeapAllocationData(
            len=alloc_size,
            fd=0,
            fd_flags=os.O_RDWR | O_CLOEXEC,
            heap_flags=0,
        )
        _ioctl(self._heap_fd, DMA_HEAP_IOCTL_ALLOC, req)
        dmabuf_fd = int(req.fd)
        self._dmabuf_fds.append(dmabuf_fd)
        mm = _mmap_dmabuf(dmabuf_fd, alloc_size)
        self._mmaps.append(mm)
        return dmabuf_fd, mm

    def _qbuf_cap(self, slot: _CaptureSlot) -> None:
        assert self._video_fd is not None
        planes = (V4L2Plane * 1)()
        planes[0].m.fd = slot.fd
        planes[0].length = slot.alloc_size
        planes[0].bytesused = 0
        planes[0].data_offset = 0

        buf = V4L2Buffer()
        buf.index = slot.index
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
        buf.memory = V4L2_MEMORY_DMABUF
        buf.length = 1
        buf.m.planes = planes

        _ioctl(self._video_fd, VIDIOC_QBUF, buf)
        self._queued_cap_count += 1

    def open(self) -> None:
        """Open V4L2 encoder and DMA-BUF heap, negotiate MFC v14 formats, and start streaming."""
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            verify_v4l2_abi_sizes()
        try:
            self._video_fd = os.open(self.device, os.O_RDWR | O_NONBLOCK | O_CLOEXEC)

            cap = V4L2Capability()
            _ioctl(self._video_fd, VIDIOC_QUERYCAP, cap)
            self.driver_name = cap.driver.decode("utf-8", errors="replace").rstrip("\x00")
            self.card_name = cap.card.decode("utf-8", errors="replace").rstrip("\x00")
            self._log(f"opened {self.device}: driver={self.driver_name!r} card={self.card_name!r}")

            self._heap_fd = os.open(self.dma_heap, os.O_RDWR | O_CLOEXEC)

            # Strict MFC v14 rule #1: OUT_MPLANE S_FMT MUST precede CAP_MPLANE S_FMT.
            out_fmt = V4L2Format()
            out_fmt.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE
            out_fmt.fmt.pix_mp.width = self.width
            out_fmt.fmt.pix_mp.height = self.height
            out_fmt.fmt.pix_mp.pixelformat = PIX_FMT_NV12M
            out_fmt.fmt.pix_mp.field = V4L2_FIELD_NONE
            out_fmt.fmt.pix_mp.num_planes = 2
            out_fmt.fmt.pix_mp.plane_fmt[0].bytesperline = self.width
            out_fmt.fmt.pix_mp.plane_fmt[0].sizeimage = self.width * self.height + MFC_DMA_TRAILING_PAD
            out_fmt.fmt.pix_mp.plane_fmt[1].bytesperline = self.width
            out_fmt.fmt.pix_mp.plane_fmt[1].sizeimage = self.width * (self.height // 2) + MFC_DMA_TRAILING_PAD
            _ioctl(self._video_fd, VIDIOC_S_FMT, out_fmt)

            # Read back actual driver strides and plane sizes via VIDIOC_G_FMT.
            gfmt = V4L2Format()
            gfmt.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE
            _ioctl(self._video_fd, VIDIOC_G_FMT, gfmt)

            num_planes = gfmt.fmt.pix_mp.num_planes
            if num_planes != 2:
                raise RuntimeError(f"expected 2 NV12M planes from OUT_MPLANE G_FMT, got {num_planes}")

            self.y_stride = gfmt.fmt.pix_mp.plane_fmt[0].bytesperline or self.width
            self.uv_stride = gfmt.fmt.pix_mp.plane_fmt[1].bytesperline or self.width
            self.y_size, self.uv_size, self.y_alloc, self.uv_alloc = compute_mfc_plane_sizes(
                self.width,
                self.height,
                self.y_stride,
                self.uv_stride,
                gfmt.fmt.pix_mp.plane_fmt[0].sizeimage,
                gfmt.fmt.pix_mp.plane_fmt[1].sizeimage,
            )
            self._log(
                f"OUT_MPLANE NM12 {self.width}x{self.height} "
                f"strides=({self.y_stride},{self.uv_stride}) "
                f"sizes=({self.y_size},{self.uv_size}) alloc=({self.y_alloc},{self.uv_alloc})"
            )

            # Strict MFC v14 rule #2: CAP_MPLANE S_FMT after OUT_MPLANE S_FMT.
            cap_hint = compute_capture_buf_size(self.width, self.height)
            cap_fmt = V4L2Format()
            cap_fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
            cap_fmt.fmt.pix_mp.width = self.width
            cap_fmt.fmt.pix_mp.height = self.height
            cap_fmt.fmt.pix_mp.pixelformat = CODEC_FOURCC[self.codec]
            cap_fmt.fmt.pix_mp.field = V4L2_FIELD_NONE
            cap_fmt.fmt.pix_mp.num_planes = 1
            cap_fmt.fmt.pix_mp.plane_fmt[0].sizeimage = cap_hint
            _ioctl(self._video_fd, VIDIOC_S_FMT, cap_fmt)

            self.cap_size = compute_capture_buf_size(
                self.width,
                self.height,
                cap_fmt.fmt.pix_mp.plane_fmt[0].sizeimage,
            )
            self.cap_alloc = align_up(self.cap_size + PAGE_SIZE, PAGE_SIZE)
            self._log(
                f"CAP_MPLANE {fourcc_to_str(CODEC_FOURCC[self.codec])} "
                f"size={self.cap_size} alloc={self.cap_alloc}"
            )

            # Best-effort framerate (S_PARM) and encoder controls (S_CTRL) before REQBUFS.
            parm = V4L2StreamParm()
            parm.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE
            num, den = fps_to_timeperframe(self.fps)
            parm.parm.output.timeperframe.numerator = num
            parm.parm.output.timeperframe.denominator = den
            try:
                _ioctl(self._video_fd, VIDIOC_S_PARM, parm)
            except OSError as exc:
                if exc.errno in (errno.EINVAL, errno.ENOTTY, errno.EOPNOTSUPP):
                    self._log(f"VIDIOC_S_PARM ({self.fps:g} fps) unsupported by driver: {exc}")
                else:
                    raise

            self._set_ctrl_best_effort(V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE, 1, "frame_rc_enable")
            self._set_ctrl_best_effort(V4L2_CID_MPEG_VIDEO_BITRATE, self.bitrate, "bitrate")
            self._set_ctrl_best_effort(V4L2_CID_MPEG_VIDEO_GOP_SIZE, self.gop, "gop_size")
            if self.codec in ("h264", "hevc"):
                ctrl = V4L2Control(id=V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, value=1)
                try:
                    _ioctl(self._video_fd, VIDIOC_S_CTRL, ctrl)
                except OSError as exc:
                    if exc.errno in (errno.EINVAL, errno.ENOTTY, errno.ERANGE, errno.EOPNOTSUPP):
                        self._log(f"optional control prepend_spspps_to_idr unsupported by driver: {exc}")
                    else:
                        raise

            # Request DMABUF queues (Exynos MFC rejects MMAP).
            req_out = V4L2RequestBuffers(
                count=self.requested_out_buffers,
                type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
                memory=V4L2_MEMORY_DMABUF,
            )
            _ioctl(self._video_fd, VIDIOC_REQBUFS, req_out)
            if req_out.count < 1:
                raise RuntimeError("driver allocated 0 OUTPUT buffers")

            req_cap = V4L2RequestBuffers(
                count=self.requested_cap_buffers,
                type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                memory=V4L2_MEMORY_DMABUF,
            )
            _ioctl(self._video_fd, VIDIOC_REQBUFS, req_cap)
            if req_cap.count < 1:
                raise RuntimeError("driver allocated 0 CAPTURE buffers")

            for idx in range(req_out.count):
                y_fd, y_mm = self._alloc_dmabuf(self.y_alloc)
                uv_fd, uv_mm = self._alloc_dmabuf(self.uv_alloc)
                self._out_slots.append(_OutputSlot(index=idx, y_fd=y_fd, y_mm=y_mm, uv_fd=uv_fd, uv_mm=uv_mm))
                self._free_out.append(idx)

            for idx in range(req_cap.count):
                cap_fd, cap_mm = self._alloc_dmabuf(self.cap_alloc)
                slot = _CaptureSlot(index=idx, fd=cap_fd, mm=cap_mm, alloc_size=self.cap_alloc)
                self._cap_slots.append(slot)
                self._qbuf_cap(slot)

            cap_type = ctypes.c_int32(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
            _ioctl(self._video_fd, VIDIOC_STREAMON, cap_type)
            self._cap_streaming = True

            out_type = ctypes.c_int32(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE)
            _ioctl(self._video_fd, VIDIOC_STREAMON, out_type)
            self._out_streaming = True
        except BaseException:
            self.close()
            raise

    def _try_dqbuf_out(self) -> int | None:
        assert self._video_fd is not None
        planes = (V4L2Plane * 2)()
        buf = V4L2Buffer()
        buf.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE
        buf.memory = V4L2_MEMORY_DMABUF
        buf.length = 2
        buf.m.planes = planes

        try:
            _ioctl(self._video_fd, VIDIOC_DQBUF, buf)
        except OSError as exc:
            if exc.errno == errno.EAGAIN:
                return None
            raise

        idx = int(buf.index)
        if idx < 0 or idx >= len(self._out_slots):
            raise RuntimeError(f"driver returned out-of-range OUTPUT buffer index {idx}")
        self._queued_out_count = max(0, self._queued_out_count - 1)
        self._free_out.append(idx)
        if buf.flags & V4L2_BUF_FLAG_ERROR:
            raise RuntimeError(f"MFC driver flagged OUTPUT buffer {idx} with V4L2_BUF_FLAG_ERROR")
        return idx

    def _try_dqbuf_cap(self, out_stream: BinaryIO) -> tuple[bool, bool]:
        assert self._video_fd is not None
        planes = (V4L2Plane * 1)()
        buf = V4L2Buffer()
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
        buf.memory = V4L2_MEMORY_DMABUF
        buf.length = 1
        buf.m.planes = planes

        try:
            _ioctl(self._video_fd, VIDIOC_DQBUF, buf)
        except OSError as exc:
            if exc.errno == errno.EAGAIN:
                return False, False
            if exc.errno == errno.EPIPE:
                self._eos_reached = True
                return False, True
            raise

        idx = int(buf.index)
        if idx < 0 or idx >= len(self._cap_slots):
            raise RuntimeError(f"driver returned out-of-range CAPTURE buffer index {idx}")

        self._queued_cap_count = max(0, self._queued_cap_count - 1)
        slot = self._cap_slots[idx]
        data_offset = int(planes[0].data_offset)
        bytesused = int(planes[0].bytesused)
        if bytesused > slot.alloc_size or data_offset > bytesused:
            raise RuntimeError(
                f"invalid CAPTURE buffer bounds: data_offset={data_offset}, "
                f"bytesused={bytesused}, alloc={slot.alloc_size}"
            )
        payload_len = bytesused - data_offset
        is_last = bool(buf.flags & V4L2_BUF_FLAG_LAST)
        if buf.flags & V4L2_BUF_FLAG_ERROR:
            raise RuntimeError(f"MFC driver flagged CAPTURE buffer {idx} with V4L2_BUF_FLAG_ERROR")

        if payload_len > 0:
            if self._ivf_framing and not self._ivf_header_written:
                hdr = build_ivf_file_header(self.width, self.height, self.codec, self.fps)
                out_stream.write(hdr)
                self.bytes_written += len(hdr)
                self._ivf_header_written = True
            if self._ivf_framing:
                fhdr = build_ivf_frame_header(payload_len, self.packets_emitted)
                out_stream.write(fhdr)
                self.bytes_written += len(fhdr)
            _sync_dmabuf(slot.fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ)
            try:
                out_stream.write(slot.mm[data_offset : data_offset + payload_len])
            finally:
                _sync_dmabuf(slot.fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ)
            if not out_stream.seekable():
                out_stream.flush()
            self.bytes_written += payload_len
            self.packets_emitted += 1

        if is_last:
            self._eos_reached = True
            return True, True

        self._qbuf_cap(slot)
        return True, False

    def _drain_available(self, out_stream: BinaryIO) -> bool:
        """Non-blockingly drain all ready OUTPUT and CAPTURE buffers."""
        while True:
            progressed = False
            while self._queued_out_count > 0:
                if self._try_dqbuf_out() is None:
                    break
                progressed = True
            while not self._eos_reached and self._queued_cap_count > 0:
                got_cap, is_last = self._try_dqbuf_cap(out_stream)
                if got_cap:
                    progressed = True
                if is_last or not got_cap:
                    break
            if self._eos_reached or not progressed:
                break
        return self._eos_reached

    def encode_frame(self, frame: bytes | bytearray | memoryview, out_stream: BinaryIO) -> None:
        """Pack one NV12 frame into a DMA-BUF, queue it to MFC, and drain ready output."""
        if self._video_fd is None or not self._out_streaming:
            raise RuntimeError("encoder is not open")

        deadline = time.monotonic() + self.poll_timeout_s
        while not self._free_out:
            self._drain_available(out_stream)
            if self._free_out:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for a free MFC OUTPUT buffer")
            wait_ms = max(1, min(int(remaining * 1000), 250))
            _poll_fd(self._video_fd, POLLIN | POLLOUT | POLLERR, wait_ms)

        idx = self._free_out.popleft()
        slot = self._out_slots[idx]

        _sync_dmabuf(slot.y_fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE)
        _sync_dmabuf(slot.uv_fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE)
        try:
            pack_nv12_planes(
                frame,
                self.width,
                self.height,
                slot.y_mm,
                self.y_stride,
                slot.uv_mm,
                self.uv_stride,
            )
        finally:
            _sync_dmabuf(slot.y_fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE)
            _sync_dmabuf(slot.uv_fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE)

        planes = (V4L2Plane * 2)()
        planes[0].m.fd = slot.y_fd
        planes[0].length = self.y_alloc
        planes[0].bytesused = self.y_size
        planes[0].data_offset = 0
        planes[1].m.fd = slot.uv_fd
        planes[1].length = self.uv_alloc
        planes[1].bytesused = self.uv_size
        planes[1].data_offset = 0

        ts_us = int(round(self.frames_submitted * 1_000_000.0 / self.fps))
        buf = V4L2Buffer()
        buf.index = slot.index
        buf.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE
        buf.memory = V4L2_MEMORY_DMABUF
        buf.length = 2
        buf.m.planes = planes
        buf.timestamp.tv_sec = ts_us // 1_000_000
        buf.timestamp.tv_usec = ts_us % 1_000_000

        try:
            _ioctl(self._video_fd, VIDIOC_QBUF, buf)
        except BaseException:
            self._free_out.appendleft(idx)
            raise

        self._queued_out_count += 1
        self.frames_submitted += 1
        self._drain_available(out_stream)

    def flush(self, out_stream: BinaryIO, idle_timeout_s: float = 0.5) -> None:
        """Issue V4L2_ENC_CMD_STOP and drain every remaining encoded buffer until EOS."""
        if self._video_fd is None or self.frames_submitted == 0 or self._eos_reached:
            return

        self._stopping = True
        stop_supported = True
        cmd = V4L2EncoderCmd(cmd=V4L2_ENC_CMD_STOP, flags=0)
        try:
            _ioctl(self._video_fd, VIDIOC_ENCODER_CMD, cmd)
        except OSError as exc:
            if exc.errno in (errno.ENOTTY, errno.EINVAL, errno.EOPNOTSUPP):
                stop_supported = False
                self._log(f"VIDIOC_ENCODER_CMD(STOP) unsupported ({exc}); draining until idle")
            else:
                raise

        last_progress = time.monotonic()
        saw_pollerr = False
        while not self._eos_reached and self._queued_cap_count > 0:
            prev_bytes = self.bytes_written
            prev_pkts = self.packets_emitted
            prev_out = self._queued_out_count
            self._drain_available(out_stream)
            if self._eos_reached or self._queued_cap_count == 0:
                break
            if (
                self.bytes_written != prev_bytes
                or self.packets_emitted != prev_pkts
                or self._queued_out_count != prev_out
            ):
                last_progress = time.monotonic()
                continue

            budget = (
                idle_timeout_s
                if not stop_supported
                else max(idle_timeout_s, self.poll_timeout_s)
            )
            remaining = budget - (time.monotonic() - last_progress)
            if remaining <= 0:
                break
            wait_ms = max(1, min(int(remaining * 1000), 250))
            revents = _poll_fd(self._video_fd, POLLIN | POLLOUT | POLLERR, wait_ms)
            if revents & POLLERR:
                self._drain_available(out_stream)
                if self._eos_reached:
                    break
                saw_pollerr = True
                break

        if saw_pollerr and not self._eos_reached:
            raise RuntimeError("MFC encoder reported POLLERR before reaching EOS")
        if stop_supported and not self._eos_reached:
            raise RuntimeError(
                f"MFC encoder drain did not reach EOS (V4L2_BUF_FLAG_LAST/EPIPE) "
                f"(submitted={self.frames_submitted}, packets={self.packets_emitted}, "
                f"queued_out={self._queued_out_count})"
            )
        if not stop_supported and (self._queued_out_count > 0 or self.packets_emitted == 0):
            raise RuntimeError(
                f"MFC encoder fallback drain incomplete "
                f"(submitted={self.frames_submitted}, packets={self.packets_emitted}, "
                f"queued_out={self._queued_out_count})"
            )

    def close(self) -> None:
        """Stop both V4L2 queues and release all mmaps, DMA-BUF fds, heap fd, and video fd."""
        if self._video_fd is not None:
            if self._out_streaming:
                try:
                    _ioctl(
                        self._video_fd,
                        VIDIOC_STREAMOFF,
                        ctypes.c_int32(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE),
                    )
                except OSError:
                    pass
                self._out_streaming = False
            if self._cap_streaming:
                try:
                    _ioctl(
                        self._video_fd,
                        VIDIOC_STREAMOFF,
                        ctypes.c_int32(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE),
                    )
                except OSError:
                    pass
                self._cap_streaming = False

        for mm in self._mmaps:
            try:
                mm.close()
            except Exception:
                pass
        self._mmaps.clear()

        for fd in self._dmabuf_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._dmabuf_fds.clear()

        self._out_slots.clear()
        self._cap_slots.clear()
        self._free_out.clear()

        if self._heap_fd is not None:
            try:
                os.close(self._heap_fd)
            except OSError:
                pass
            self._heap_fd = None

        if self._video_fd is not None:
            try:
                os.close(self._video_fd)
            except OSError:
                pass
            self._video_fd = None


# ---------------------------------------------------------------------------
# ffmpeg / ffprobe integration (Mode 2)
# ---------------------------------------------------------------------------


_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/?#]+)@")


def redact_url_credentials(text: str) -> str:
    """Redact userinfo (`user[:pass]@`) in URLs before writing diagnostics or logs."""
    return _URL_USERINFO_RE.sub(r"\1***@", text)


def format_cmd_for_log(cmd: Sequence[str]) -> str:
    """Format a subprocess command for verbose stderr logging with URL credentials redacted."""
    return " ".join(redact_url_credentials(arg) for arg in cmd)


def probe_media(input_path: str, ffprobe_bin: str = "ffprobe") -> tuple[int, int, float]:
    """Probe (width, height, fps) of the first video stream using ffprobe."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,avg_frame_rate,r_frame_rate",
        "-of",
        "json",
        input_path,
    ]
    safe_input = redact_url_credentials(input_path)
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        detail = redact_url_credentials((res.stderr or res.stdout).strip())
        raise RuntimeError(f"ffprobe failed for {safe_input!r} (rc={res.returncode}): {detail}")
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned invalid JSON for {safe_input!r}: {exc}") from exc
    streams = payload.get("streams") or []
    if not streams:
        raise RuntimeError(f"ffprobe found no video streams in {safe_input!r}")
    st = streams[0]
    if "width" not in st or "height" not in st:
        raise RuntimeError(f"ffprobe stream missing width/height for {safe_input!r}")
    width = int(st["width"])
    height = int(st["height"])
    fps = (
        parse_frame_rate(st.get("avg_frame_rate"))
        or parse_frame_rate(st.get("r_frame_rate"))
        or DEFAULT_FPS
    )
    return width, height, fps


def build_ffmpeg_decode_cmd(
    *,
    input_path: str | None,
    width: int,
    height: int,
    fps: float,
    test_pattern: bool = False,
    duration: float | None = None,
    scale: bool = False,
    force_fps: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build an ffmpeg command that emits packed NV12 rawvideo frames on stdout."""
    validate_dimensions(width, height)
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error"]
    if test_pattern:
        dur = DEFAULT_TEST_DURATION if duration is None else duration
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={width}x{height}:rate={fps:g}:duration={dur:g}",
            ]
        )
    else:
        if not input_path:
            raise ValueError("input_path is required when test_pattern is False")
        if input_path.startswith("rtsp://"):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.extend(["-i", input_path, "-map", "0:v:0"])
        if duration is not None:
            cmd.extend(["-t", f"{duration:g}"])
        vf_filters: list[str] = []
        if scale:
            vf_filters.append(f"scale={width}:{height}")
        if force_fps:
            vf_filters.append(f"fps={fps:g}")
        if vf_filters:
            cmd.extend(["-vf", ",".join(vf_filters)])

    cmd.extend(["-an", "-sn", "-dn", "-pix_fmt", "nv12", "-f", "rawvideo", "pipe:1"])
    return cmd


def build_ffmpeg_mux_cmd(
    *,
    codec: str,
    fps: float,
    output_path: str,
    copy_audio_from: str | None = None,
    duration: float | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build an ffmpeg muxer command accepting elementary bitstream on stdin."""
    if codec not in CODEC_FFMPEG_DEMUXER:
        raise ValueError(f"unsupported codec {codec!r}")
    demux_fmt = CODEC_FFMPEG_DEMUXER[codec]
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-fflags",
        "+genpts",
        "-r",
        f"{fps:g}",
        "-f",
        demux_fmt,
        "-i",
        "pipe:0",
    ]
    if copy_audio_from is not None:
        if duration is not None:
            cmd.extend(["-t", f"{duration:g}"])
        cmd.extend(["-i", copy_audio_from])
        cmd.extend(["-map", "0:v:0", "-map", "1:a?", "-c:v", "copy", "-c:a", "copy", "-shortest"])
    else:
        cmd.extend(["-map", "0:v:0", "-c:v", "copy"])

    if pathlib.Path(output_path).suffix.lower() == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)
    return cmd


def encode_nv12_stream(
    encoder: ExynosMfcEncoder,
    in_stream: BinaryIO,
    out_stream: BinaryIO,
) -> int:
    """Read packed NV12 frames from `in_stream`, encode via MFC, and flush EOS."""
    frame_size = encoder.width * encoder.height * 3 // 2
    while True:
        frame = _read_exact(in_stream, frame_size)
        if not frame:
            break
        if len(frame) < frame_size:
            print(
                f"[headless-mfc-encode] WARNING: ignoring trailing partial NV12 frame "
                f"({len(frame)}/{frame_size} bytes)",
                file=sys.stderr,
            )
            break
        encoder.encode_frame(frame, out_stream)
    encoder.flush(out_stream)
    out_stream.flush()
    return encoder.frames_submitted


def format_summary(
    *,
    codec: str,
    width: int,
    height: int,
    frames: int,
    bytes_written: int,
    elapsed_s: float,
) -> str:
    """Format the concise stderr encode summary line."""
    avg_fps = (frames / elapsed_s) if elapsed_s > 0 else 0.0
    return (
        f"[headless-mfc-encode] done: codec={codec} {width}x{height} "
        f"frames={frames} bytes={bytes_written} "
        f"elapsed={elapsed_s:.2f}s avg_fps={avg_fps:.1f}"
    )


# ---------------------------------------------------------------------------
# CLI parsing, validation, and execution
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-copy DMA-BUF hardware video encoder for Samsung Exynos MFC (/dev/video7)."
    )
    parser.add_argument(
        "-i",
        "--input",
        default=None,
        help="Input file, stream URL, or '-' for stdin (raw NV12 mode). Omit when using --test-pattern.",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        help="Output path (.mp4/.mkv/.ts container or .h264/.hevc/.264/.265/.ivf raw bitstream) or '-' for stdout.",
    )
    parser.add_argument(
        "--raw-nv12",
        action="store_true",
        help="Raw NV12 pipe mode (reads packed NV12 frames directly, writes raw bitstream).",
    )
    parser.add_argument(
        "--test-pattern",
        action="store_true",
        help="Generate synthetic testsrc2 video via ffmpeg instead of reading --input.",
    )
    parser.add_argument(
        "--codec",
        default="h264",
        choices=tuple(CODEC_FOURCC.keys()),
        help="Target hardware video codec (default: h264).",
    )
    parser.add_argument("--width", type=int, default=None, help="Video width (even integer >= 32).")
    parser.add_argument("--height", type=int, default=None, help="Video height (even integer >= 32).")
    parser.add_argument("--fps", type=float, default=None, help="Framerate in frames/sec (default: probed or 30).")
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Duration in seconds (default 5.0 for --test-pattern; optional limit for ffmpeg input).",
    )
    parser.add_argument(
        "--bitrate",
        default=str(DEFAULT_BITRATE),
        help="Target bitrate in bps or with k/M suffix (default: 4000000).",
    )
    parser.add_argument("--gop", type=int, default=DEFAULT_GOP, help=f"GOP / keyframe interval (default: {DEFAULT_GOP}).")
    parser.add_argument(
        "--device",
        default=DEFAULT_DEVICE,
        help=f"V4L2 M2M encoder device node (default: {DEFAULT_DEVICE}).",
    )
    parser.add_argument(
        "--dma-heap",
        default=DEFAULT_DMA_HEAP,
        help=f"DMA-BUF heap device node (default: {DEFAULT_DMA_HEAP}).",
    )
    parser.add_argument(
        "--no-audio",
        action="store_true",
        help="Do not copy audio streams when muxing a local input file into a container.",
    )
    parser.add_argument(
        "--out-buffers",
        type=int,
        default=DEFAULT_OUT_BUFFERS,
        help=f"Number of V4L2 OUTPUT DMA-BUF buffers (default: {DEFAULT_OUT_BUFFERS}).",
    )
    parser.add_argument(
        "--cap-buffers",
        type=int,
        default=DEFAULT_CAP_BUFFERS,
        help=f"Number of V4L2 CAPTURE DMA-BUF buffers (default: {DEFAULT_CAP_BUFFERS}).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log V4L2/MFC negotiation details to stderr.")
    return parser


def validate_args(args: argparse.Namespace) -> int:
    """Validate parsed CLI arguments and return normalized bitrate in bps."""
    if args.codec not in CODEC_FOURCC:
        raise ValueError(f"unsupported codec {args.codec!r}")

    bitrate = parse_bitrate(args.bitrate)

    if args.gop < 1:
        raise ValueError(f"--gop must be >= 1, got {args.gop}")
    if args.out_buffers < 1 or args.cap_buffers < 1:
        raise ValueError("--out-buffers and --cap-buffers must be >= 1")
    if args.fps is not None and args.fps <= 0:
        raise ValueError(f"--fps must be positive, got {args.fps}")
    if args.duration is not None and args.duration <= 0:
        raise ValueError(f"--duration must be positive, got {args.duration}")

    if (args.width is None) != (args.height is None):
        raise ValueError("--width and --height must be specified together")
    if args.width is not None and args.height is not None:
        validate_dimensions(args.width, args.height)

    if args.raw_nv12:
        if args.test_pattern:
            raise ValueError("--raw-nv12 cannot be combined with --test-pattern")
        if args.input is None:
            raise ValueError("--raw-nv12 requires --input (file path or '-')")
        if args.width is None or args.height is None:
            raise ValueError("--raw-nv12 requires --width and --height")
    elif args.test_pattern:
        if args.input is not None:
            raise ValueError("--test-pattern cannot be combined with --input")
    else:
        if args.input is None:
            raise ValueError("either --input or --test-pattern is required")
        if args.input == "-" and (args.width is None or args.height is None):
            raise ValueError("--input '-' without --raw-nv12 requires explicit --width and --height")

    return bitrate


def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=3.0)
        except Exception:
            pass


def _run_raw_nv12(args: argparse.Namespace, bitrate: int) -> int:
    ensure_distinct_io_paths(args.input, args.output)
    width = int(args.width)
    height = int(args.height)
    fps = DEFAULT_FPS if args.fps is None else float(args.fps)

    in_fh: BinaryIO | None = None
    out_fh: BinaryIO | None = None
    close_in = False
    close_out = False
    t0 = time.monotonic()

    try:
        if args.input == "-":
            in_fh = sys.stdin.buffer
        else:
            in_fh = open(args.input, "rb")
            close_in = True

        with ExynosMfcEncoder(
            width,
            height,
            args.codec,
            device=args.device,
            dma_heap=args.dma_heap,
            bitrate=bitrate,
            gop=args.gop,
            fps=fps,
            out_buffers=args.out_buffers,
            cap_buffers=args.cap_buffers,
            verbose=args.verbose,
        ) as enc:
            if args.output == "-":
                out_fh = sys.stdout.buffer
            else:
                out_fh = open(args.output, "wb")
                close_out = True
            encode_nv12_stream(enc, in_fh, out_fh)
            frames = enc.frames_submitted
            written = enc.bytes_written

        if close_out and out_fh is not None:
            fh = out_fh
            out_fh = None
            fh.close()
        elif out_fh is not None:
            out_fh.flush()

        elapsed = time.monotonic() - t0
        print(
            format_summary(
                codec=args.codec,
                width=width,
                height=height,
                frames=frames,
                bytes_written=written,
                elapsed_s=elapsed,
            ),
            file=sys.stderr,
        )
    finally:
        if close_in and in_fh is not None:
            in_fh.close()
        if close_out and out_fh is not None:
            try:
                out_fh.close()
            except OSError:
                pass
    return 0


def _run_ffmpeg_mode(args: argparse.Namespace, bitrate: int) -> int:
    ensure_distinct_io_paths(args.input, args.output)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found in PATH (install ffmpeg or use --raw-nv12)")

    explicit_dims = args.width is not None and args.height is not None
    explicit_fps = args.fps is not None

    if args.test_pattern:
        width = DEFAULT_TEST_WIDTH if args.width is None else int(args.width)
        height = DEFAULT_TEST_HEIGHT if args.height is None else int(args.height)
        fps = DEFAULT_FPS if args.fps is None else float(args.fps)
        duration = DEFAULT_TEST_DURATION if args.duration is None else float(args.duration)
        scale = False
        force_fps = False
    else:
        duration = args.duration
        if explicit_dims and (explicit_fps or args.input == "-"):
            width = int(args.width)
            height = int(args.height)
            fps = DEFAULT_FPS if args.fps is None else float(args.fps)
            scale = True
            force_fps = explicit_fps
        else:
            ffprobe_bin = shutil.which("ffprobe")
            if not ffprobe_bin:
                raise RuntimeError(
                    "ffprobe not found in PATH (install ffmpeg or pass --width, --height, and --fps)"
                )
            probed_w, probed_h, probed_fps = probe_media(args.input, ffprobe_bin=ffprobe_bin)
            width = int(args.width) if explicit_dims else probed_w
            height = int(args.height) if explicit_dims else probed_h
            fps = float(args.fps) if explicit_fps else probed_fps
            scale = explicit_dims and (width != probed_w or height != probed_h)
            force_fps = explicit_fps

    validate_dimensions(width, height)

    dec_cmd = build_ffmpeg_decode_cmd(
        input_path=args.input,
        width=width,
        height=height,
        fps=fps,
        test_pattern=args.test_pattern,
        duration=duration,
        scale=scale,
        force_fps=force_fps,
        ffmpeg_bin=ffmpeg_bin,
    )

    container_mode = is_container_output(args.output)
    mux_cmd: list[str] | None = None
    if container_mode:
        audio_src = (
            args.input
            if (not args.test_pattern and not args.no_audio and is_local_file_input(args.input))
            else None
        )
        mux_cmd = build_ffmpeg_mux_cmd(
            codec=args.codec,
            fps=fps,
            output_path=args.output,
            copy_audio_from=audio_src,
            duration=duration,
            ffmpeg_bin=ffmpeg_bin,
        )

    if args.verbose:
        print(f"[headless-mfc-encode] decode cmd: {format_cmd_for_log(dec_cmd)}", file=sys.stderr)
        if mux_cmd is not None:
            print(f"[headless-mfc-encode] mux cmd: {format_cmd_for_log(mux_cmd)}", file=sys.stderr)

    dec_proc: subprocess.Popen[bytes] | None = None
    mux_proc: subprocess.Popen[bytes] | None = None
    raw_out_fh: BinaryIO | None = None
    close_raw_out = False
    failed = False
    t0 = time.monotonic()

    try:
        with ExynosMfcEncoder(
            width,
            height,
            args.codec,
            device=args.device,
            dma_heap=args.dma_heap,
            bitrate=bitrate,
            gop=args.gop,
            fps=fps,
            out_buffers=args.out_buffers,
            cap_buffers=args.cap_buffers,
            verbose=args.verbose,
        ) as enc:
            dec_proc = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE)
            assert dec_proc.stdout is not None

            if mux_cmd is not None:
                mux_proc = subprocess.Popen(mux_cmd, stdin=subprocess.PIPE)
                assert mux_proc.stdin is not None
                out_stream: BinaryIO = mux_proc.stdin
            elif args.output == "-":
                out_stream = sys.stdout.buffer
            else:
                raw_out_fh = open(args.output, "wb")
                close_raw_out = True
                out_stream = raw_out_fh

            encode_nv12_stream(enc, dec_proc.stdout, out_stream)
            frames = enc.frames_submitted
            written = enc.bytes_written

        if close_raw_out and raw_out_fh is not None:
            fh = raw_out_fh
            raw_out_fh = None
            fh.close()
        elif mux_proc is None:
            sys.stdout.buffer.flush()
        if mux_proc is not None and mux_proc.stdin is not None:
            mux_proc.stdin.close()
        dec_proc.stdout.close()

        dec_rc = dec_proc.wait()
        mux_rc = mux_proc.wait() if mux_proc is not None else 0
        if dec_rc != 0:
            raise RuntimeError(f"ffmpeg decoder exited with code {dec_rc}")
        if mux_rc != 0:
            raise RuntimeError(f"ffmpeg muxer exited with code {mux_rc}")

        elapsed = time.monotonic() - t0
        print(
            format_summary(
                codec=args.codec,
                width=width,
                height=height,
                frames=frames,
                bytes_written=written,
                elapsed_s=elapsed,
            ),
            file=sys.stderr,
        )
        return 0
    except BaseException:
        failed = True
        raise
    finally:
        if close_raw_out and raw_out_fh is not None:
            try:
                raw_out_fh.close()
            except OSError:
                pass
        if mux_proc is not None and mux_proc.stdin is not None and not mux_proc.stdin.closed:
            try:
                mux_proc.stdin.close()
            except OSError:
                pass
        if dec_proc is not None and dec_proc.stdout is not None and not dec_proc.stdout.closed:
            try:
                dec_proc.stdout.close()
            except OSError:
                pass
        if failed:
            _terminate_proc(dec_proc)
            _terminate_proc(mux_proc)


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        bitrate = validate_args(args)
    except ValueError as exc:
        print(f"[headless-mfc-encode] ERROR: {exc}", file=sys.stderr)
        return 2

    try:
        if args.raw_nv12:
            return _run_raw_nv12(args, bitrate)
        return _run_ffmpeg_mode(args, bitrate)
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        print(f"[headless-mfc-encode] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
