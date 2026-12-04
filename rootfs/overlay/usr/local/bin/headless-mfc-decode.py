#!/usr/bin/env python3
"""Zero-copy DMA-BUF hardware video decoder CLI for Samsung Exynos MFC (/dev/video6).

Uses the Linux V4L2 M2M multi-planar API with V4L2_MEMORY_DMABUF buffers allocated
from /dev/dma_heap/system (verified on Pixel 6 Pro / GS101 Linux 6.1 exynos_mfc).

Supports hardware decoding of:
  - H.264 / AVC (Annex-B elementary stream or container via ffmpeg bitstream demux)
  - HEVC / H.265 (Annex-B elementary stream or container via ffmpeg bitstream demux)
  - VP8 / VP9 / AV1 (IVF elementary stream or container via ffmpeg IVF demux)

Outputs tightly packed NV12 (cropped to the visible COMPOSE rectangle, removing
MFC macroblock height padding such as 1280x736 -> 1280x720), null/benchmark sink,
or ffmpeg-muxed video/images.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import mmap
import os
import pathlib
import select
import shutil
import struct
import subprocess
import sys
import time
from typing import BinaryIO, Iterator


try:
    import fcntl
except ImportError:  # Non-POSIX hosts (e.g. Windows running unit tests)
    fcntl = None  # type: ignore[assignment]


DEFAULT_DEVICE = "/dev/video6"
DEFAULT_DMA_HEAP = "/dev/dma_heap/system"
DEFAULT_OUT_BUFFERS = 4
DEFAULT_SRC_BUF_BYTES = 4 * 1024 * 1024
PAGE_SIZE = 4096
VIDEO_MAX_PLANES = 8


def fourcc(code: str) -> int:
    if len(code) != 4 or not code.isascii():
        raise ValueError(f"fourcc must be 4 ASCII characters, got {code!r}")
    raw = code.encode("ascii")
    return raw[0] | (raw[1] << 8) | (raw[2] << 16) | (raw[3] << 24)


def fourcc_to_str(value: int) -> str:
    return bytes(
        (
            value & 0xFF,
            (value >> 8) & 0xFF,
            (value >> 16) & 0xFF,
            (value >> 24) & 0xFF,
        )
    ).decode("ascii", errors="replace")


PIX_FMT_NV12_SINGLE = fourcc("NN12")  # Exynos MFC single-plane contiguous NV12

CODEC_FOURCC: dict[str, int] = {
    "h264": fourcc("H264"),
    "hevc": fourcc("HEVC"),
    "vp8": fourcc("VP80"),
    "vp9": fourcc("VP90"),
    "av1": fourcc("AV01"),
}

EXT_TO_CODEC: dict[str, str] = {
    ".h264": "h264",
    ".264": "h264",
    ".hevc": "hevc",
    ".h265": "hevc",
    ".265": "hevc",
    ".vp8": "vp8",
    ".vp9": "vp9",
    ".av1": "av1",
}

IVF_FOURCC_TO_CODEC: dict[bytes, str] = {
    b"VP80": "vp8",
    b"VP90": "vp9",
    b"AV01": "av1",
}

CONTAINER_EXTENSIONS = frozenset({".mp4", ".mkv", ".ts", ".m2ts", ".mov", ".webm", ".avi"})

# Linux DMA-BUF heap & sync ioctls
DMA_HEAP_IOCTL_ALLOC = 0xC0184800
DMA_BUF_IOCTL_SYNC = 0x40086200
DMA_BUF_SYNC_READ = 1 << 0
DMA_BUF_SYNC_WRITE = 2 << 0
DMA_BUF_SYNC_START = 0 << 2
DMA_BUF_SYNC_END = 1 << 2

# Linux 64-bit V4L2 ioctl numbers
VIDIOC_QUERYCAP = 0x80685600
VIDIOC_G_FMT = 0xC0D05604
VIDIOC_S_FMT = 0xC0D05605
VIDIOC_REQBUFS = 0xC0145608
VIDIOC_QBUF = 0xC058560F
VIDIOC_DQBUF = 0xC0585611
VIDIOC_STREAMON = 0x40045612
VIDIOC_STREAMOFF = 0x40045613
VIDIOC_G_CTRL = 0xC008561B
VIDIOC_S_CTRL = 0xC008561C
VIDIOC_G_SELECTION = 0xC040565E

V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE = 9
V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE = 10
V4L2_MEMORY_DMABUF = 4
V4L2_SEL_TGT_COMPOSE = 0x0100
V4L2_BUF_FLAG_LAST = 0x00100000

V4L2_CID_MIN_BUFFERS_FOR_CAPTURE = 0x00980927
# Samsung Exynos MFC private per-buffer flag control (drivers/media/platform/exynos/mfc/mfc_media.h)
V4L2_CID_MPEG_VIDEO_SRC_BUF_FLAG = 0x0099201E
MFC_FLAG_EMPTY_DATA = 1 << 30
MFC_FLAG_LAST_FRAME = 1 << 31

O_CLOEXEC = getattr(os, "O_CLOEXEC", 0x80000)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0x800)


class DmaHeapAllocationData(ctypes.Structure):
    _fields_ = [
        ("len", ctypes.c_uint64),
        ("fd", ctypes.c_uint32),
        ("fd_flags", ctypes.c_uint32),
        ("heap_flags", ctypes.c_uint64),
    ]


class DmaBufSync(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64)]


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
    _fields_ = [("tv_sec", ctypes.c_int64), ("tv_usec", ctypes.c_int64)]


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
    _fields_ = [("id", ctypes.c_uint32), ("value", ctypes.c_int32)]


class V4L2Rect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
    ]


class V4L2Selection(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("target", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("r", V4L2Rect),
        ("reserved", ctypes.c_uint32 * 9),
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
    V4L2Buffer: 88,
    V4L2Control: 8,
    V4L2Selection: 64,
}


def verify_v4l2_abi_sizes() -> None:
    for cls, expected in EXPECTED_ABI_SIZES.items():
        actual = ctypes.sizeof(cls)
        if actual != expected:
            raise AssertionError(
                f"ABI size mismatch for {cls.__name__}: expected {expected} bytes, got {actual}"
            )
    if V4L2Format.fmt.offset != 8 or V4L2Buffer.m.offset != 64:
        raise AssertionError("ABI field offset mismatch in V4L2Format/V4L2Buffer")


if sys.platform.startswith("linux") and ctypes.sizeof(ctypes.c_void_p) == 8:
    verify_v4l2_abi_sizes()


def align_up(value: int, alignment: int) -> int:
    if value < 0 or alignment <= 0:
        raise ValueError(f"invalid align_up({value}, {alignment})")
    return ((value + alignment - 1) // alignment) * alignment


def _find_annexb_start_codes(data: bytes) -> list[tuple[int, int]]:
    """Return list of (start_offset, start_code_len) for 3- and 4-byte Annex-B start codes."""
    hits: list[tuple[int, int]] = []
    n = len(data)
    i = 0
    while i < n - 2:
        j = data.find(b"\x00\x00", i)
        if j < 0 or j >= n - 2:
            break
        if j + 3 < n and data[j + 2] == 0x00 and data[j + 3] == 0x01:
            hits.append((j, 4))
            i = j + 4
        elif data[j + 2] == 0x01:
            hits.append((j, 3))
            i = j + 3
        else:
            i = j + 1
    return hits


def split_annexb_access_units(data: bytes, codec: str) -> list[bytes]:
    """Split an H.264 or HEVC Annex-B elementary bitstream into single-frame access units.

    Groups parameter sets (VPS/SPS/PPS/SEI/AUD) with the VCL NAL slice(s) that follow.
    Handles multi-slice frames by detecting `first_mb_in_slice == 0` (H.264) or
    `first_slice_segment_in_pic_flag == 1` (HEVC) on subsequent VCL NALs.
    """
    if codec not in ("h264", "hevc"):
        raise ValueError(f"Annex-B splitter only supports h264/hevc, got {codec!r}")
    hits = _find_annexb_start_codes(data)
    if not hits:
        raise ValueError(f"no Annex-B start codes found in {codec} bitstream ({len(data)} bytes)")

    nals: list[tuple[bytes, int, bytes]] = []
    for idx, (off, sclen) in enumerate(hits):
        end = hits[idx + 1][0] if idx + 1 < len(hits) else len(data)
        nal = data[off:end]
        if len(nal) <= sclen:
            continue
        hdr_off = sclen
        if codec == "h264":
            nal_type = nal[hdr_off] & 0x1F
            payload = nal[hdr_off + 1 :]
        else:
            if len(nal) <= sclen + 1:
                continue
            nal_type = (nal[hdr_off] >> 1) & 0x3F
            payload = nal[hdr_off + 2 :]
        nals.append((nal, nal_type, payload))

    aus: list[bytes] = []
    cur = bytearray()
    have_vcl = False
    for nal, nal_type, payload in nals:
        if codec == "h264":
            is_vcl = nal_type in (1, 2, 3, 4, 5)
            # first_mb_in_slice is exp-golomb coded: bit 7 == 1 means value 0 (new picture)
            starts_new_pic = is_vcl and bool(payload) and bool(payload[0] & 0x80)
            is_delim = nal_type in (6, 7, 8, 9)
        else:
            is_vcl = nal_type <= 31
            # first_slice_segment_in_pic_flag is MSB of first slice header byte
            starts_new_pic = is_vcl and bool(payload) and bool(payload[0] & 0x80)
            is_delim = nal_type in (32, 33, 34, 35, 39)

        if have_vcl and (is_delim or starts_new_pic):
            aus.append(bytes(cur))
            cur.clear()
            have_vcl = False

        cur.extend(nal)
        if is_vcl:
            have_vcl = True

    if cur:
        if have_vcl or not aus:
            aus.append(bytes(cur))
        else:
            # Trailing non-VCL (e.g. EOS/filler NAL) attaches to the last AU
            aus[-1] = aus[-1] + bytes(cur)
    return aus


def parse_ivf_stream(data: bytes) -> tuple[str, int, int, list[bytes]]:
    """Parse an IVF container (VP8/VP9/AV1) and return (codec, width, height, frames)."""
    if len(data) < 32 or data[:4] != b"DKIF":
        raise ValueError("invalid IVF header (missing 'DKIF' magic)")
    hdr_len = struct.unpack_from("<H", data, 6)[0]
    fcc = data[8:12]
    codec = IVF_FOURCC_TO_CODEC.get(fcc)
    if codec is None:
        raise ValueError(f"unsupported IVF codec FourCC {fcc!r}")
    width, height = struct.unpack_from("<HH", data, 12)
    pos = max(32, hdr_len)
    frames: list[bytes] = []
    while pos + 12 <= len(data):
        frame_sz = struct.unpack_from("<I", data, pos)[0]
        pos += 12
        if pos + frame_sz > len(data):
            raise ValueError(
                f"truncated IVF frame at offset {pos}: need {frame_sz} bytes, have {len(data) - pos}"
            )
        if frame_sz > 0:
            frames.append(data[pos : pos + frame_sz])
        pos += frame_sz
    if not frames:
        raise ValueError("IVF stream contains zero frames")
    return codec, width, height, frames


def extract_nv12_from_nn12(
    buf: memoryview | bytes | bytearray,
    coded_w: int,
    coded_h: int,
    stride: int,
    crop_left: int,
    crop_top: int,
    crop_w: int,
    crop_h: int,
) -> bytes:
    """Extract tightly packed NV12 (`crop_w * crop_h * 3 // 2` bytes) from MFC NN12 single-plane output.

    MFC outputs NN12 with Y plane of `stride * coded_h` bytes immediately followed by
    interleaved UV plane of `stride * (coded_h // 2)` bytes.
    """
    if crop_w <= 0 or crop_h <= 0 or (crop_w % 2) or (crop_h % 2):
        raise ValueError(f"crop dimensions must be positive even integers, got {crop_w}x{crop_h}")
    if crop_left < 0 or crop_top < 0 or (crop_left % 2) or (crop_top % 2):
        raise ValueError(f"crop origin must be non-negative even integers, got ({crop_left}, {crop_top})")
    if stride < crop_left + crop_w or coded_h < crop_top + crop_h:
        raise ValueError(
            f"crop ({crop_left},{crop_top} {crop_w}x{crop_h}) exceeds coded {stride}x{coded_h}"
        )

    uv_base = stride * coded_h
    needed = uv_base + stride * (coded_h // 2)
    if len(buf) < needed:
        raise ValueError(f"NN12 buffer too small: need {needed} bytes, got {len(buf)}")

    mv = memoryview(buf)
    if crop_left == 0 and crop_top == 0 and stride == crop_w and coded_h == crop_h:
        return bytes(mv[: crop_w * crop_h * 3 // 2])

    out = bytearray(crop_w * crop_h * 3 // 2)
    dst = 0
    for row in range(crop_top, crop_top + crop_h):
        src = row * stride + crop_left
        out[dst : dst + crop_w] = mv[src : src + crop_w]
        dst += crop_w

    uv_top = crop_top // 2
    uv_rows = crop_h // 2
    for row in range(uv_top, uv_top + uv_rows):
        src = uv_base + row * stride + crop_left
        out[dst : dst + crop_w] = mv[src : src + crop_w]
        dst += crop_w
    return bytes(out)


def detect_input_codec(input_path: pathlib.Path, explicit_codec: str) -> tuple[str, bool]:
    """Return (codec, needs_ffmpeg_demux) for `input_path`."""
    ext = input_path.suffix.lower()
    if ext == ".ivf":
        with input_path.open("rb") as fh:
            hdr = fh.read(32)
        if len(hdr) >= 12 and hdr[:4] == b"DKIF" and hdr[8:12] in IVF_FOURCC_TO_CODEC:
            detected = IVF_FOURCC_TO_CODEC[hdr[8:12]]
            if explicit_codec != "auto" and explicit_codec != detected:
                raise ValueError(f"--codec {explicit_codec} mismatches IVF header codec {detected}")
            return detected, False
        raise ValueError(f"{input_path} is not a valid VP8/VP9/AV1 IVF file")

    if ext in EXT_TO_CODEC:
        detected = EXT_TO_CODEC[ext]
        if explicit_codec != "auto" and explicit_codec != detected:
            raise ValueError(f"--codec {explicit_codec} mismatches file extension {ext}")
        return detected, False

    if ext in CONTAINER_EXTENSIONS or explicit_codec == "auto":
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            if explicit_codec == "auto":
                raise RuntimeError("ffprobe is required to auto-detect codec from container files")
            return explicit_codec, ext in CONTAINER_EXTENSIONS
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "json",
                str(input_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"ffprobe failed on {input_path}: {proc.stderr.strip()}")
        info = json.loads(proc.stdout or "{}")
        streams = info.get("streams") or []
        if not streams:
            raise ValueError(f"no video stream found in {input_path}")
        cname = str(streams[0].get("codec_name", "")).lower()
        alias = {"h264": "h264", "hevc": "hevc", "h265": "hevc", "vp8": "vp8", "vp9": "vp9", "av1": "av1"}
        detected = alias.get(cname)
        if detected is None:
            raise ValueError(f"unsupported video codec {cname!r} in {input_path} (supported: h264, hevc, vp8, vp9, av1)")
        if explicit_codec != "auto" and explicit_codec != detected:
            raise ValueError(f"--codec {explicit_codec} mismatches container video codec {detected}")
        return detected, True

    return explicit_codec, False


def demux_container_to_elementary(input_path: pathlib.Path, codec: str) -> bytes:
    """Use ffmpeg stream-copy (zero CPU decode) to extract raw Annex-B or IVF elementary packets."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to demux container inputs")
    cmd = [ffmpeg, "-v", "error", "-i", str(input_path), "-map", "0:v:0", "-c:v", "copy"]
    if codec == "h264":
        cmd.extend(["-bsf:v", "h264_mp4toannexb", "-f", "h264", "pipe:1"])
    elif codec == "hevc":
        cmd.extend(["-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "pipe:1"])
    elif codec in ("vp8", "vp9", "av1"):
        cmd.extend(["-f", "ivf", "pipe:1"])
    else:
        raise ValueError(f"unsupported codec {codec!r}")
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"ffmpeg demux failed for {input_path}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def load_access_units(input_path: pathlib.Path, explicit_codec: str) -> tuple[str, list[bytes]]:
    codec, needs_demux = detect_input_codec(input_path, explicit_codec)
    raw = demux_container_to_elementary(input_path, codec) if needs_demux else input_path.read_bytes()
    if codec in ("h264", "hevc"):
        return codec, split_annexb_access_units(raw, codec)
    ivf_codec, _w, _h, frames = parse_ivf_stream(raw)
    if ivf_codec != codec:
        raise ValueError(f"IVF stream codec {ivf_codec} does not match expected {codec}")
    return codec, frames


class DmaBuf:
    def __init__(self, heap_fd: int, size: int) -> None:
        if fcntl is None:
            raise RuntimeError("DMA-BUF allocation requires Linux")
        self.size = align_up(max(PAGE_SIZE, size), PAGE_SIZE)
        alloc = DmaHeapAllocationData(len=self.size, fd_flags=os.O_RDWR | O_CLOEXEC)
        fcntl.ioctl(heap_fd, DMA_HEAP_IOCTL_ALLOC, alloc)
        self.fd = int(alloc.fd)
        try:
            self.mm = mmap.mmap(self.fd, self.size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        except Exception:
            os.close(self.fd)
            raise

    def sync_start(self, write: bool) -> None:
        flags = DMA_BUF_SYNC_START | (DMA_BUF_SYNC_WRITE if write else DMA_BUF_SYNC_READ)
        fcntl.ioctl(self.fd, DMA_BUF_IOCTL_SYNC, DmaBufSync(flags=flags))

    def sync_end(self, write: bool) -> None:
        flags = DMA_BUF_SYNC_END | (DMA_BUF_SYNC_WRITE if write else DMA_BUF_SYNC_READ)
        fcntl.ioctl(self.fd, DMA_BUF_IOCTL_SYNC, DmaBufSync(flags=flags))

    def close(self) -> None:
        try:
            self.mm.close()
        finally:
            if self.fd >= 0:
                os.close(self.fd)
                self.fd = -1


def decode_access_units(
    aus: list[bytes],
    codec: str,
    *,
    device: str = DEFAULT_DEVICE,
    dma_heap: str = DEFAULT_DMA_HEAP,
    out_stream: BinaryIO | None = None,
    max_frames: int = 0,
    timeout_s: float = 5.0,
) -> dict[str, object]:
    """Decode compressed access units on Exynos MFC hardware (/dev/video6)."""
    if fcntl is None:
        raise RuntimeError("Exynos MFC hardware decoding requires Linux")
    if not aus:
        raise ValueError("access unit list is empty")
    if codec not in CODEC_FOURCC:
        raise ValueError(f"unsupported codec {codec!r}")

    max_au_bytes = max(len(a) for a in aus)
    src_buf_bytes = align_up(max(DEFAULT_SRC_BUF_BYTES, max_au_bytes + PAGE_SIZE), PAGE_SIZE)

    heap_fd = os.open(dma_heap, os.O_RDWR | O_CLOEXEC)
    dev_fd = -1
    out_bufs: list[DmaBuf] = []
    cap_bufs: list[DmaBuf] = []
    out_streaming = False
    cap_streaming = False

    try:
        dev_fd = os.open(device, os.O_RDWR | O_NONBLOCK | O_CLOEXEC)
        cap = V4L2Capability()
        fcntl.ioctl(dev_fd, VIDIOC_QUERYCAP, cap)

        # 1. Configure OUTPUT (compressed bitstream) and CAPTURE (NN12 contiguous NV12)
        fmt_out = V4L2Format(type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE)
        fmt_out.fmt.pix_mp.pixelformat = CODEC_FOURCC[codec]
        fmt_out.fmt.pix_mp.num_planes = 1
        fmt_out.fmt.pix_mp.plane_fmt[0].sizeimage = src_buf_bytes
        fcntl.ioctl(dev_fd, VIDIOC_S_FMT, fmt_out)
        actual_src_sz = max(src_buf_bytes, fmt_out.fmt.pix_mp.plane_fmt[0].sizeimage)

        fmt_cap_req = V4L2Format(type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
        fmt_cap_req.fmt.pix_mp.pixelformat = PIX_FMT_NV12_SINGLE
        fmt_cap_req.fmt.pix_mp.num_planes = 1
        fcntl.ioctl(dev_fd, VIDIOC_S_FMT, fmt_cap_req)

        # 2. Allocate OUTPUT DMA-BUFs
        rb_out = V4L2RequestBuffers(
            count=DEFAULT_OUT_BUFFERS,
            type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
            memory=V4L2_MEMORY_DMABUF,
        )
        fcntl.ioctl(dev_fd, VIDIOC_REQBUFS, rb_out)
        if rb_out.count < 1:
            raise RuntimeError("MFC refused OUTPUT buffer allocation")
        for _ in range(rb_out.count):
            out_bufs.append(DmaBuf(heap_fd, actual_src_sz))

        def _qbuf_out(idx: int, payload: bytes, *, eos: bool = False) -> None:
            buf_obj = out_bufs[idx]
            if eos:
                flag_val = ctypes.c_int32(MFC_FLAG_LAST_FRAME | MFC_FLAG_EMPTY_DATA).value
                fcntl.ioctl(
                    dev_fd,
                    VIDIOC_S_CTRL,
                    V4L2Control(id=V4L2_CID_MPEG_VIDEO_SRC_BUF_FLAG, value=flag_val),
                )
            else:
                if len(payload) > buf_obj.size:
                    raise ValueError(f"access unit ({len(payload)}B) exceeds OUTPUT buffer ({buf_obj.size}B)")
                buf_obj.sync_start(write=True)
                buf_obj.mm[0 : len(payload)] = payload
                buf_obj.sync_end(write=True)
            pl = (V4L2Plane * 1)()
            pl[0].bytesused = 0 if eos else len(payload)
            pl[0].length = buf_obj.size
            pl[0].m.fd = buf_obj.fd
            vb = V4L2Buffer(
                index=idx,
                type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
                memory=V4L2_MEMORY_DMABUF,
                length=1,
            )
            vb.m.planes = pl
            fcntl.ioctl(dev_fd, VIDIOC_QBUF, vb)

        def _qbuf_cap(idx: int) -> None:
            buf_obj = cap_bufs[idx]
            pl = (V4L2Plane * 1)()
            pl[0].length = buf_obj.size
            pl[0].m.fd = buf_obj.fd
            vb = V4L2Buffer(
                index=idx,
                type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                memory=V4L2_MEMORY_DMABUF,
                length=1,
            )
            vb.m.planes = pl
            fcntl.ioctl(dev_fd, VIDIOC_QBUF, vb)

        # 3. Queue first AU and STREAMON OUTPUT so MFC parses sequence header
        _qbuf_out(0, aus[0])
        fcntl.ioctl(dev_fd, VIDIOC_STREAMON, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE))
        out_streaming = True

        # Wait for header parse (G_FMT succeeds once sequence header is parsed)
        deadline = time.monotonic() + timeout_s
        fmt_cap = V4L2Format(type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
        while True:
            try:
                fcntl.ioctl(dev_fd, VIDIOC_G_FMT, fmt_cap)
                if fmt_cap.fmt.pix_mp.width > 0 and fmt_cap.fmt.pix_mp.height > 0:
                    break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EINVAL):
                    raise
            if time.monotonic() >= deadline:
                raise TimeoutError(f"MFC timed out parsing {codec} sequence header")
            select.select([dev_fd], [], [], 0.05)

        mp = fmt_cap.fmt.pix_mp
        coded_w = int(mp.width)
        coded_h = int(mp.height)
        stride = int(mp.plane_fmt[0].bytesperline) or coded_w
        cap_sizeimage = int(mp.plane_fmt[0].sizeimage)

        sel = V4L2Selection(type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, target=V4L2_SEL_TGT_COMPOSE)
        try:
            fcntl.ioctl(dev_fd, VIDIOC_G_SELECTION, sel)
            crop_left, crop_top = int(sel.r.left), int(sel.r.top)
            crop_w, crop_h = int(sel.r.width) or coded_w, int(sel.r.height) or coded_h
        except OSError:
            crop_left, crop_top, crop_w, crop_h = 0, 0, coded_w, coded_h

        min_cap = V4L2Control(id=V4L2_CID_MIN_BUFFERS_FOR_CAPTURE)
        try:
            fcntl.ioctl(dev_fd, VIDIOC_G_CTRL, min_cap)
            cap_count_req = max(4, int(min_cap.value) + 2)
        except OSError:
            cap_count_req = 6

        # 4. Allocate & queue CAPTURE DMA-BUFs and STREAMON CAPTURE
        rb_cap = V4L2RequestBuffers(
            count=cap_count_req,
            type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
            memory=V4L2_MEMORY_DMABUF,
        )
        fcntl.ioctl(dev_fd, VIDIOC_REQBUFS, rb_cap)
        if rb_cap.count < 1:
            raise RuntimeError("MFC refused CAPTURE buffer allocation")
        cap_alloc_sz = max(cap_sizeimage + PAGE_SIZE, stride * coded_h * 3 // 2 + PAGE_SIZE)
        for _ in range(rb_cap.count):
            cap_bufs.append(DmaBuf(heap_fd, cap_alloc_sz))
        for idx in range(rb_cap.count):
            _qbuf_cap(idx)
        fcntl.ioctl(dev_fd, VIDIOC_STREAMON, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE))
        cap_streaming = True

        # 5. Main decode + clean EOS drain loop
        t0 = time.monotonic()
        out_free = list(range(1, rb_out.count))
        next_au = 1
        decoded_frames = 0
        total_out_bytes = 0
        eos_sent = False
        eos_done = False

        while not eos_done:
            # Reclaim completed OUTPUT buffers
            while True:
                pl = (V4L2Plane * 1)()
                vb_o = V4L2Buffer(
                    type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
                    memory=V4L2_MEMORY_DMABUF,
                    length=1,
                )
                vb_o.m.planes = pl
                try:
                    fcntl.ioctl(dev_fd, VIDIOC_DQBUF, vb_o)
                    out_free.append(int(vb_o.index))
                except BlockingIOError:
                    break
                except OSError as exc:
                    if exc.errno == errno.EAGAIN:
                        break
                    raise

            # Feed pending access units
            while out_free and next_au < len(aus) and (max_frames <= 0 or next_au < max_frames):
                idx = out_free.pop(0)
                _qbuf_out(idx, aus[next_au])
                next_au += 1

            # Signal instant clean EOS once all requested AUs have been submitted
            all_submitted = next_au >= len(aus) or (max_frames > 0 and next_au >= max_frames)
            if all_submitted and not eos_sent and out_free:
                idx = out_free.pop(0)
                _qbuf_out(idx, b"", eos=True)
                eos_sent = True

            rlist, _, _ = select.select([dev_fd], [], [], timeout_s)
            if not rlist:
                raise TimeoutError(
                    f"MFC decode stalled after {decoded_frames}/{len(aus)} frames (eos_sent={eos_sent})"
                )

            # Drain decoded CAPTURE frames
            while True:
                pl = (V4L2Plane * 1)()
                vb_c = V4L2Buffer(
                    type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                    memory=V4L2_MEMORY_DMABUF,
                    length=1,
                )
                vb_c.m.planes = pl
                try:
                    fcntl.ioctl(dev_fd, VIDIOC_DQBUF, vb_c)
                except BlockingIOError:
                    break
                except OSError as exc:
                    if exc.errno == errno.EAGAIN:
                        break
                    if exc.errno == errno.EPIPE and eos_sent:
                        eos_done = True
                        break
                    raise

                bytesused = int(pl[0].bytesused)
                c_idx = int(vb_c.index)
                if bytesused > 0 and (max_frames <= 0 or decoded_frames < max_frames):
                    decoded_frames += 1
                    if out_stream is not None:
                        cbuf = cap_bufs[c_idx]
                        cbuf.sync_start(write=False)
                        try:
                            nv12 = extract_nv12_from_nn12(
                                memoryview(cbuf.mm),
                                coded_w,
                                coded_h,
                                stride,
                                crop_left,
                                crop_top,
                                crop_w,
                                crop_h,
                            )
                        finally:
                            cbuf.sync_end(write=False)
                        out_stream.write(nv12)
                        total_out_bytes += len(nv12)
                    else:
                        total_out_bytes += crop_w * crop_h * 3 // 2

                if bytesused == 0 or (vb_c.flags & V4L2_BUF_FLAG_LAST):
                    eos_done = True
                    break

                _qbuf_cap(c_idx)

        elapsed = max(time.monotonic() - t0, 1e-6)
        return {
            "driver": cap.driver.decode("ascii", errors="replace"),
            "card": cap.card.decode("ascii", errors="replace"),
            "codec": codec,
            "coded_width": coded_w,
            "coded_height": coded_h,
            "width": crop_w,
            "height": crop_h,
            "stride": stride,
            "input_access_units": len(aus),
            "decoded_frames": decoded_frames,
            "output_bytes": total_out_bytes,
            "elapsed_s": round(elapsed, 6),
            "avg_fps": round(decoded_frames / elapsed, 2),
        }
    finally:
        if dev_fd >= 0:
            if cap_streaming:
                try:
                    fcntl.ioctl(dev_fd, VIDIOC_STREAMOFF, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE))
                except OSError:
                    pass
            if out_streaming:
                try:
                    fcntl.ioctl(dev_fd, VIDIOC_STREAMOFF, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE))
                except OSError:
                    pass
            os.close(dev_fd)
        for b in cap_bufs:
            b.close()
        for b in out_bufs:
            b.close()
        os.close(heap_fd)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-mfc-decode.py",
        description="Zero-copy DMA-BUF hardware video decoder for Samsung Exynos MFC (/dev/video6).",
    )
    p.add_argument("input", type=pathlib.Path, help="Input bitstream (.h264/.hevc/.ivf) or container (.mp4/.mkv/.webm)")
    p.add_argument(
        "-o",
        "--output",
        default="",
        help="Output raw NV12 path, '-' for stdout, or omit / '--null' for benchmark-only decode",
    )
    p.add_argument("--null", action="store_true", help="Decode on hardware without writing pixel data (benchmark)")
    p.add_argument(
        "--codec",
        choices=("auto", "h264", "hevc", "vp8", "vp9", "av1"),
        default="auto",
        help="Input video codec (default: auto-detect)",
    )
    p.add_argument("--max-frames", type=int, default=0, help="Stop after decoding at most N frames (0 = all)")
    p.add_argument("--device", default=DEFAULT_DEVICE, help=f"V4L2 decoder node (default: {DEFAULT_DEVICE})")
    p.add_argument("--dma-heap", default=DEFAULT_DMA_HEAP, help=f"DMA-BUF heap (default: {DEFAULT_DMA_HEAP})")
    p.add_argument("--json", action="store_true", help="Print decode statistics as JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.max_frames < 0:
        print("[headless-mfc-decode] ERROR: --max-frames must be >= 0", file=sys.stderr)
        return 2
    if not args.input.is_file():
        print(f"[headless-mfc-decode] ERROR: input file not found: {args.input}", file=sys.stderr)
        return 2

    try:
        codec, aus = load_access_units(args.input, args.codec)
        out_fh: BinaryIO | None = None
        close_out = False
        if not args.null and args.output:
            if args.output == "-":
                out_fh = sys.stdout.buffer
            else:
                out_p = pathlib.Path(args.output)
                if out_p.exists() and os.path.samefile(args.input, out_p):
                    raise ValueError("input and output refer to the same file")
                out_fh = out_p.open("wb")
                close_out = True
        try:
            stats = decode_access_units(
                aus,
                codec,
                device=args.device,
                dma_heap=args.dma_heap,
                out_stream=out_fh,
                max_frames=args.max_frames,
            )
            if out_fh is not None:
                out_fh.flush()
        finally:
            if close_out and out_fh is not None:
                out_fh.close()
    except Exception as exc:
        print(f"[headless-mfc-decode] ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(stats, indent=2), file=sys.stderr if args.output == "-" else sys.stdout)
    else:
        print(
            f"[headless-mfc-decode] done: codec={stats['codec']} "
            f"{stats['width']}x{stats['height']} (coded {stats['coded_width']}x{stats['coded_height']}) "
            f"frames={stats['decoded_frames']} elapsed={stats['elapsed_s']:.4f}s "
            f"avg_fps={stats['avg_fps']:.1f}",
            file=sys.stderr if args.output == "-" else sys.stdout,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
