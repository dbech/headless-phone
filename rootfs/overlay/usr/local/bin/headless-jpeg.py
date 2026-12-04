#!/usr/bin/env python3
"""Hardware JPEG encoder and decoder CLI for Samsung Exynos SMFC (/dev/video12).

Uses the Linux V4L2 M2M multi-planar API with V4L2_MEMORY_USERPTR buffers on
`/dev/video12` (`exynos-jpeg`, `1c700000.smfc` on Pixel 6 / 6 Pro Tensor GS101).
USERPTR is used for both encode and decode because `smfc_parse_jpeg_header()`
reads the JPEG header from userspace memory on decompression and supports
arbitrary image sizes without MMAP's 4096-byte default compressed buffer cap.

Subcommands:
  - encode:    raw NV12/RGB24/BGR24/YUYV or PPM -> JFIF JPEG
  - decode:    baseline JFIF JPEG -> raw NV12/RGB24/BGR24/YUYV or PPM
  - benchmark: in-memory hardware encode + decode round-trip latency test
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import pathlib
import select
import struct
import sys
import time


try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


DEFAULT_DEVICE = "/dev/video12"
PAGE_SIZE = 4096
VIDEO_MAX_PLANES = 8
MIN_DIM = 16
MAX_DIM = 16384


def fourcc(code: str) -> int:
    if len(code) != 4 or not code.isascii():
        raise ValueError(f"fourcc must be 4 ASCII characters, got {code!r}")
    raw = code.encode("ascii")
    return raw[0] | (raw[1] << 8) | (raw[2] << 16) | (raw[3] << 24)


PIX_FORMATS: dict[str, tuple[int, str]] = {
    "nv12": (fourcc("NV12"), "1.5 bytes/px (4:2:0 Y + interleaved UV)"),
    "rgb24": (fourcc("RGB3"), "3 bytes/px packed RGB888"),
    "bgr24": (fourcc("BGR3"), "3 bytes/px packed BGR888"),
    "yuyv": (fourcc("YUYV"), "2 bytes/px packed YUYV 4:2:2"),
}
PIX_FMT_JPEG = fourcc("JPEG")

VIDIOC_QUERYCAP = 0x80685600
VIDIOC_S_FMT = 0xC0D05605
VIDIOC_REQBUFS = 0xC0145608
VIDIOC_QBUF = 0xC058560F
VIDIOC_DQBUF = 0xC0585611
VIDIOC_STREAMON = 0x40045612
VIDIOC_STREAMOFF = 0x40045613
VIDIOC_S_CTRL = 0xC008561C

V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE = 9
V4L2_BUF_FLAG_ERROR = 0x00000040
DEFAULT_M2M_TIMEOUT_S = 5.0
V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE = 10
V4L2_MEMORY_USERPTR = 2
V4L2_CID_JPEG_COMPRESSION_QUALITY = 0x009D0903
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0x80000)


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


def align_up(value: int, alignment: int) -> int:
    return ((value + alignment - 1) // alignment) * alignment


def expected_raw_size(width: int, height: int, pix_fmt: str) -> int:
    if width < MIN_DIM or height < MIN_DIM or width > MAX_DIM or height > MAX_DIM:
        raise ValueError(f"dimensions out of range ({MIN_DIM}..{MAX_DIM}): {width}x{height}")
    if pix_fmt in ("nv12", "yuyv") and (width % 2 != 0):
        raise ValueError(f"{pix_fmt} requires even width, got {width}")
    if pix_fmt == "nv12" and (height % 2 != 0):
        raise ValueError(f"nv12 requires even height, got {height}")
    if pix_fmt == "nv12":
        return width * height * 3 // 2
    if pix_fmt in ("rgb24", "bgr24"):
        return width * height * 3
    if pix_fmt == "yuyv":
        return width * height * 2
    raise ValueError(f"unsupported pixel format {pix_fmt!r}")


def parse_jpeg_sof(data: bytes) -> tuple[int, int, int]:
    """Parse JPEG SOF marker and return (width, height, sof_marker_byte).

    Raises ValueError if SOI/SOF is missing, malformed, or progressive (SOF2).
    """
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        raise ValueError("not a valid JPEG (missing SOI 0xFFD8)")
    pos = 2
    n = len(data)
    while pos + 2 <= n:
        if data[pos] != 0xFF:
            raise ValueError(f"malformed JPEG marker stream at offset {pos}")
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            if marker == 0xD9:
                break
            continue
        if pos + 2 > n:
            raise ValueError("truncated JPEG segment length")
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > n:
            raise ValueError(f"invalid JPEG segment length {seg_len} for marker 0xFF{marker:02X}")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            if seg_len < 8:
                raise ValueError("truncated JPEG SOF segment")
            height, width = struct.unpack_from(">HH", data, pos + 3)
            if marker == 0xC2:
                raise ValueError("progressive JPEG (SOF2) is not supported by SMFC hardware decoder")
            if marker != 0xC0:
                raise ValueError(f"JPEG SOF marker 0xFF{marker:02X} is not baseline SOF0")
            if width < MIN_DIM or height < MIN_DIM:
                raise ValueError(f"JPEG dimensions too small: {width}x{height}")
            return width, height, marker
        if marker == 0xDA:  # SOS before SOF
            raise ValueError("JPEG reached SOS before SOF0")
        pos += seg_len
    raise ValueError("JPEG SOF0 header not found")


def read_ppm(data: bytes) -> tuple[int, int, bytes]:
    """Parse binary P6 PPM image into (width, height, rgb24_bytes)."""
    if not data.startswith(b"P6"):
        raise ValueError("only binary P6 PPM format is supported")
    tokens: list[bytes] = []
    pos = 2
    n = len(data)
    while len(tokens) < 3 and pos < n:
        ch = data[pos : pos + 1]
        if ch in b" \t\r\n":
            pos += 1
            continue
        if ch == b"#":
            nl = data.find(b"\n", pos)
            pos = n if nl < 0 else nl + 1
            continue
        start = pos
        while pos < n and data[pos : pos + 1] not in b" \t\r\n#":
            pos += 1
        tokens.append(data[start:pos])
    if len(tokens) != 3 or pos >= n or data[pos : pos + 1] not in b" \t\r\n":
        raise ValueError("malformed PPM header")
    width, height, maxval = int(tokens[0]), int(tokens[1]), int(tokens[2])
    if maxval != 255:
        raise ValueError(f"only 8-bit PPM (maxval=255) is supported, got {maxval}")
    pixels = data[pos + 1 :]
    need = width * height * 3
    if len(pixels) < need:
        raise ValueError(f"truncated PPM payload: need {need} bytes, got {len(pixels)}")
    return width, height, pixels[:need]


def write_ppm(width: int, height: int, rgb24: bytes) -> bytes:
    need = width * height * 3
    if len(rgb24) != need:
        raise ValueError(f"expected {need} RGB24 bytes for {width}x{height} PPM, got {len(rgb24)}")
    return f"P6\n{width} {height}\n255\n".encode("ascii") + rgb24


def _dqbuf_with_timeout(fd: int, buf: V4L2Buffer, *, label: str, timeout_s: float = DEFAULT_M2M_TIMEOUT_S) -> None:
    """Dequeue a V4L2 buffer nonblockingly with a bounded deadline."""
    assert fcntl is not None
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.ioctl(fd, VIDIOC_DQBUF, buf)
            return
        except BlockingIOError:
            pass
        except OSError as exc:
            if exc.errno != errno.EAGAIN:
                raise
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Exynos SMFC timed out waiting for {label} DQBUF after {timeout_s:.1f}s")
        select.select([fd], [fd], [fd], min(rem, 0.2))


def _run_smfc_m2m(
    device: str,
    *,
    width: int,
    height: int,
    out_fourcc: int,
    cap_fourcc: int,
    in_payload: bytes,
    cap_buf_bytes: int,
    quality: int | None = None,
    timeout_s: float = DEFAULT_M2M_TIMEOUT_S,
) -> tuple[bytes, float]:
    if fcntl is None:
        raise RuntimeError("Exynos SMFC hardware JPEG requires Linux")
    fd = os.open(device, os.O_RDWR | os.O_NONBLOCK | O_CLOEXEC)
    out_on = False
    cap_on = False
    try:
        fo = V4L2Format(type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE)
        fo.fmt.pix_mp.width = width
        fo.fmt.pix_mp.height = height
        fo.fmt.pix_mp.pixelformat = out_fourcc
        fo.fmt.pix_mp.num_planes = 1
        fcntl.ioctl(fd, VIDIOC_S_FMT, fo)

        fc = V4L2Format(type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
        fc.fmt.pix_mp.width = width
        fc.fmt.pix_mp.height = height
        fc.fmt.pix_mp.pixelformat = cap_fourcc
        fc.fmt.pix_mp.num_planes = 1
        fcntl.ioctl(fd, VIDIOC_S_FMT, fc)

        if quality is not None:
            if not (1 <= quality <= 100):
                raise ValueError(f"quality must be 1..100, got {quality}")
            fcntl.ioctl(fd, VIDIOC_S_CTRL, V4L2Control(id=V4L2_CID_JPEG_COMPRESSION_QUALITY, value=quality))

        drv_cap_sz = int(fc.fmt.pix_mp.plane_fmt[0].sizeimage)
        out_alloc = align_up(max(len(in_payload), PAGE_SIZE), PAGE_SIZE)
        cap_alloc = align_up(max(cap_buf_bytes, drv_cap_sz, PAGE_SIZE), PAGE_SIZE)

        fcntl.ioctl(
            fd,
            VIDIOC_REQBUFS,
            V4L2RequestBuffers(count=1, type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, memory=V4L2_MEMORY_USERPTR),
        )
        fcntl.ioctl(
            fd,
            VIDIOC_REQBUFS,
            V4L2RequestBuffers(count=1, type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, memory=V4L2_MEMORY_USERPTR),
        )

        in_buf = (ctypes.c_ubyte * out_alloc)()
        ctypes.memmove(in_buf, in_payload, len(in_payload))
        out_buf = (ctypes.c_ubyte * cap_alloc)()

        po = (V4L2Plane * 1)()
        po[0].bytesused = len(in_payload)
        po[0].length = out_alloc
        po[0].m.userptr = ctypes.addressof(in_buf)
        pc = (V4L2Plane * 1)()
        pc[0].length = cap_alloc
        pc[0].m.userptr = ctypes.addressof(out_buf)

        bo = V4L2Buffer(index=0, type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, memory=V4L2_MEMORY_USERPTR, length=1)
        bo.m.planes = po
        bc = V4L2Buffer(index=0, type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, memory=V4L2_MEMORY_USERPTR, length=1)
        bc.m.planes = pc

        t0 = time.monotonic()
        fcntl.ioctl(fd, VIDIOC_QBUF, bo)
        fcntl.ioctl(fd, VIDIOC_QBUF, bc)
        fcntl.ioctl(fd, VIDIOC_STREAMON, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE))
        out_on = True
        fcntl.ioctl(fd, VIDIOC_STREAMON, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE))
        cap_on = True
        _dqbuf_with_timeout(fd, bc, label="CAPTURE", timeout_s=timeout_s)
        _dqbuf_with_timeout(fd, bo, label="OUTPUT", timeout_s=timeout_s)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if (bc.flags & V4L2_BUF_FLAG_ERROR) or (bo.flags & V4L2_BUF_FLAG_ERROR):
            raise RuntimeError(
                f"Exynos SMFC hardware error flag set (capture_flags=0x{bc.flags:x}, output_flags=0x{bo.flags:x})"
            )
        bytesused = int(pc[0].bytesused)
        if bytesused <= 0 or bytesused > cap_alloc:
            raise RuntimeError(f"Exynos SMFC returned invalid capture payload length {bytesused} (cap={cap_alloc})")
        result = bytes(out_buf[:bytesused])
        return result, elapsed_ms
    finally:
        if cap_on:
            try:
                fcntl.ioctl(fd, VIDIOC_STREAMOFF, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE))
            except OSError:
                pass
        if out_on:
            try:
                fcntl.ioctl(fd, VIDIOC_STREAMOFF, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE))
            except OSError:
                pass
        os.close(fd)


def encode_jpeg_hw(
    raw_pixels: bytes,
    width: int,
    height: int,
    pix_fmt: str = "nv12",
    *,
    quality: int = 90,
    device: str = DEFAULT_DEVICE,
) -> tuple[bytes, float]:
    need = expected_raw_size(width, height, pix_fmt)
    if len(raw_pixels) != need:
        raise ValueError(f"expected {need} bytes of {pix_fmt} ({width}x{height}), got {len(raw_pixels)}")
    out_fcc, _ = PIX_FORMATS[pix_fmt]
    cap_sz = max(65536, width * height * 2)
    return _run_smfc_m2m(
        device,
        width=width,
        height=height,
        out_fourcc=out_fcc,
        cap_fourcc=PIX_FMT_JPEG,
        in_payload=raw_pixels,
        cap_buf_bytes=cap_sz,
        quality=quality,
    )


def decode_jpeg_hw(
    jpeg_bytes: bytes,
    pix_fmt: str = "rgb24",
    *,
    device: str = DEFAULT_DEVICE,
) -> tuple[bytes, int, int, float]:
    width, height, _marker = parse_jpeg_sof(jpeg_bytes)
    cap_fcc, _ = PIX_FORMATS[pix_fmt]
    out_sz = expected_raw_size(width, height, pix_fmt)
    raw, ms = _run_smfc_m2m(
        device,
        width=width,
        height=height,
        out_fourcc=PIX_FMT_JPEG,
        cap_fourcc=cap_fcc,
        in_payload=jpeg_bytes,
        cap_buf_bytes=out_sz + PAGE_SIZE,
    )
    return raw, width, height, ms


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-jpeg.py",
        description="Hardware JPEG encoder & decoder for Samsung Exynos SMFC (/dev/video12).",
    )
    p.add_argument("--device", default=DEFAULT_DEVICE, help=f"SMFC V4L2 device (default: {DEFAULT_DEVICE})")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_e = sub.add_parser("encode", help="Encode raw NV12/RGB24/BGR24/YUYV or P6 PPM to JPEG on SMFC hardware")
    sp_e.add_argument("input", type=pathlib.Path)
    sp_e.add_argument("-o", "--output", type=pathlib.Path, required=True)
    sp_e.add_argument("--pix-fmt", choices=tuple(PIX_FORMATS.keys()), default="rgb24")
    sp_e.add_argument("--width", type=int, default=0, help="Required for raw inputs (auto for .ppm)")
    sp_e.add_argument("--height", type=int, default=0, help="Required for raw inputs (auto for .ppm)")
    sp_e.add_argument("-q", "--quality", type=int, default=90, help="JPEG quality 1..100 (default: 90)")

    sp_d = sub.add_parser("decode", help="Decode baseline JFIF JPEG to raw pixels or P6 PPM on SMFC hardware")
    sp_d.add_argument("input", type=pathlib.Path)
    sp_d.add_argument("-o", "--output", type=pathlib.Path, required=True)
    sp_d.add_argument("--pix-fmt", choices=tuple(PIX_FORMATS.keys()), default="rgb24")

    sp_b = sub.add_parser("benchmark", help="Run in-memory SMFC hardware encode + decode benchmark")
    sp_b.add_argument("--width", type=int, default=1280)
    sp_b.add_argument("--height", type=int, default=720)
    sp_b.add_argument("--pix-fmt", choices=tuple(PIX_FORMATS.keys()), default="nv12")
    sp_b.add_argument("-q", "--quality", type=int, default=90)
    sp_b.add_argument("--iters", type=int, default=10)
    sp_b.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "encode":
            data = args.input.read_bytes()
            if args.input.suffix.lower() == ".ppm":
                w, h, raw = read_ppm(data)
                pix = "rgb24"
            else:
                w, h, raw, pix = args.width, args.height, data, args.pix_fmt
                if w <= 0 or h <= 0:
                    raise ValueError("--width and --height are required for raw pixel inputs")
            jpg, ms = encode_jpeg_hw(raw, w, h, pix, quality=args.quality, device=args.device)
            args.output.write_bytes(jpg)
            print(f"[headless-jpeg] encoded {w}x{h} {pix} -> {args.output} ({len(jpg)} B) in {ms:.2f} ms")
            return 0

        if args.cmd == "decode":
            jpg = args.input.read_bytes()
            as_ppm = args.output.suffix.lower() == ".ppm"
            pix = "rgb24" if as_ppm else args.pix_fmt
            raw, w, h, ms = decode_jpeg_hw(jpg, pix, device=args.device)
            args.output.write_bytes(write_ppm(w, h, raw) if as_ppm else raw)
            print(f"[headless-jpeg] decoded {args.input} -> {w}x{h} {'ppm' if as_ppm else pix} ({len(raw)} B) in {ms:.2f} ms")
            return 0

        if args.cmd == "benchmark":
            if args.iters < 1:
                raise ValueError("--iters must be >= 1")
            w, h, pix = args.width, args.height, args.pix_fmt
            sz = expected_raw_size(w, h, pix)
            pattern = bytes(((i * 17 + (i >> 7)) & 0xFF) for i in range(sz))
            enc_times: list[float] = []
            dec_times: list[float] = []
            jpg_len = 0
            for _ in range(args.iters):
                jpg, ems = encode_jpeg_hw(pattern, w, h, pix, quality=args.quality, device=args.device)
                jpg_len = len(jpg)
                _raw, dw, dh, dms = decode_jpeg_hw(jpg, pix, device=args.device)
                if (dw, dh) != (w, h):
                    raise RuntimeError(f"decoded dimensions mismatch: {dw}x{dh} vs {w}x{h}")
                enc_times.append(ems)
                dec_times.append(dms)
            res = {
                "device": args.device,
                "width": w,
                "height": h,
                "pix_fmt": pix,
                "quality": args.quality,
                "iters": args.iters,
                "jpeg_bytes": jpg_len,
                "encode_avg_ms": round(sum(enc_times) / len(enc_times), 3),
                "decode_avg_ms": round(sum(dec_times) / len(dec_times), 3),
            }
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"[headless-jpeg] {w}x{h} {pix} q={args.quality} ({args.iters} iters): "
                    f"encode={res['encode_avg_ms']:.2f} ms, decode={res['decode_avg_ms']:.2f} ms, "
                    f"size={jpg_len} B"
                )
            return 0
    except Exception as exc:
        print(f"[headless-jpeg] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
