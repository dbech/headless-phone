"""Shared 64-bit Linux V4L2/DMA-BUF UAPI structs, ioctl helpers, and video backend discovery.

Shared by `mfc-encode`, `mfc-decode`, and `hw-jpeg`. Packaged automatically into
`/usr/lib/headless-phone/headless_v4l2.py` on both Debian and Arch Linux ARM.

License: AGPL-3.0-only
"""

from __future__ import annotations

import ctypes
import errno
import mmap
import os
import pathlib
import re
import sys
from typing import Any

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]

import headless_sysfs

DEFAULT_DMA_HEAP = "/dev/dma_heap/system"
DEFAULT_VPU_LIB_DIR = headless_sysfs.resolve_lib_dir("vpu")
DEFAULT_BIONIC_RUNTIME_DIR = pathlib.Path("/run/headless-bionic")

WAVE6_ENCODERS: tuple[str, ...] = ("h264", "hevc", "av1")
WAVE6_DECODERS: tuple[str, ...] = ("h264", "hevc", "vp9", "av1")

PAGE_SIZE = 4096
VIDEO_MAX_PLANES = 8
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0x80000)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0x800)

_VIDEO_NUM_RE = re.compile(r"^video(\d+)$")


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
PIX_FMT_NV12 = fourcc("NV12")
PIX_FMT_NV12_SINGLE = fourcc("NN12")
PIX_FMT_JPEG = fourcc("JPEG")

CODEC_FOURCC: dict[str, int] = {
    "h264": fourcc("H264"),
    "hevc": fourcc("HEVC"),
    "vp8": fourcc("VP80"),
    "vp9": fourcc("VP90"),
    "av1": fourcc("AV01"),
}

COMPRESSED_VIDEO_FOURCCS = frozenset(CODEC_FOURCC.values())
RAW_YUV_FOURCCS = frozenset({PIX_FMT_NV12M, PIX_FMT_NV12, PIX_FMT_NV12_SINGLE, fourcc("YU12")})

# Linux DMA-BUF heap & sync ioctls (uapi/linux/dma-heap.h, uapi/linux/dma-buf.h)
DMA_HEAP_IOCTL_ALLOC = 0xC0184800  # _IOWR('H', 0x0, struct dma_heap_allocation_data [24])
DMA_BUF_IOCTL_SYNC = 0x40086200    # _IOW('b', 0x0, struct dma_buf_sync [8])

DMA_BUF_SYNC_READ = 1 << 0
DMA_BUF_SYNC_WRITE = 2 << 0
DMA_BUF_SYNC_START = 0 << 2
DMA_BUF_SYNC_END = 1 << 2

# Linux 64-bit V4L2 ioctl numbers (uapi/linux/videodev2.h)
VIDIOC_QUERYCAP = 0x80685600     # _IOR('V',  0, struct v4l2_capability [104])
VIDIOC_ENUM_FMT = 0xC0405602     # _IOWR('V', 2, struct v4l2_fmtdesc [64])
VIDIOC_G_FMT = 0xC0D05604        # _IOWR('V', 4, struct v4l2_format [208])
VIDIOC_S_FMT = 0xC0D05605        # _IOWR('V', 5, struct v4l2_format [208])
VIDIOC_REQBUFS = 0xC0145608      # _IOWR('V', 8, struct v4l2_requestbuffers [20])
VIDIOC_QBUF = 0xC058560F         # _IOWR('V', 15, struct v4l2_buffer [88])
VIDIOC_DQBUF = 0xC0585611        # _IOWR('V', 17, struct v4l2_buffer [88])
VIDIOC_STREAMON = 0x40045612     # _IOW('V', 18, int [4])
VIDIOC_STREAMOFF = 0x40045613    # _IOW('V', 19, int [4])
VIDIOC_S_PARM = 0xC0CC5616       # _IOWR('V', 22, struct v4l2_streamparm [204])
VIDIOC_G_CTRL = 0xC008561B       # _IOWR('V', 27, struct v4l2_control [8])
VIDIOC_S_CTRL = 0xC008561C       # _IOWR('V', 28, struct v4l2_control [8])
VIDIOC_ENCODER_CMD = 0xC028564D  # _IOWR('V', 77, struct v4l2_encoder_cmd [40])
VIDIOC_G_SELECTION = 0xC040565E  # _IOWR('V', 94, struct v4l2_selection [64])
VIDIOC_DECODER_CMD = 0xC0485660  # _IOWR('V', 96, struct v4l2_decoder_cmd [72])

# V4L2 capability bits
V4L2_CAP_VIDEO_M2M_MPLANE = 0x00004000
V4L2_CAP_VIDEO_M2M = 0x00008000
V4L2_CAP_DEVICE_CAPS = 0x80000000

# V4L2 enums & flags
V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE = 9
V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE = 10
V4L2_MEMORY_USERPTR = 2
V4L2_MEMORY_DMABUF = 4
V4L2_FIELD_NONE = 1

V4L2_BUF_FLAG_KEYFRAME = 0x00000008
V4L2_BUF_FLAG_ERROR = 0x00000040
V4L2_BUF_FLAG_LAST = 0x00100000


# ---------------------------------------------------------------------------
# 64-bit Linux (ARM64 / x86_64 LP64) UAPI ctypes structures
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


class V4L2FmtDesc(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("description", ctypes.c_uint8 * 32),
        ("pixelformat", ctypes.c_uint32),
        ("mbus_code", ctypes.c_uint32),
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


CORE_ABI_SIZES: dict[type[ctypes.Structure], int] = {
    DmaHeapAllocationData: 24,
    DmaBufSync: 8,
    V4L2Capability: 104,
    V4L2FmtDesc: 64,
    V4L2PlanePixFormat: 20,
    V4L2PixFormatMplane: 192,
    V4L2Format: 208,
    V4L2RequestBuffers: 20,
    V4L2Plane: 64,
    V4L2Timeval: 16,
    V4L2Timecode: 16,
    V4L2Buffer: 88,
    V4L2Control: 8,
}


def verify_v4l2_abi_sizes(
    extra_sizes: dict[type[ctypes.Structure], int] | None = None,
    extra_offsets: tuple[tuple[str, int, int], ...] = (),
) -> None:
    """Assert exact 64-bit Linux UAPI struct sizes and critical LP64 field offsets."""
    sizes = dict(CORE_ABI_SIZES)
    if extra_sizes:
        sizes.update(extra_sizes)
    for cls, expected in sizes.items():
        actual = ctypes.sizeof(cls)
        if actual != expected:
            raise AssertionError(
                f"ABI size mismatch for {cls.__name__}: expected {expected} bytes, got {actual}"
            )
    expected_offsets: tuple[tuple[str, int, int], ...] = (
        ("V4L2Format.fmt", V4L2Format.fmt.offset, 8),
        ("V4L2Plane.m", V4L2Plane.m.offset, 8),
        ("V4L2Plane.data_offset", V4L2Plane.data_offset.offset, 16),
        ("V4L2Buffer.timestamp", V4L2Buffer.timestamp.offset, 24),
        ("V4L2Buffer.timecode", V4L2Buffer.timecode.offset, 40),
        ("V4L2Buffer.m", V4L2Buffer.m.offset, 64),
        ("V4L2Buffer.length", V4L2Buffer.length.offset, 72),
    ) + extra_offsets
    for name, actual, expected in expected_offsets:
        if actual != expected:
            raise AssertionError(f"ABI offset mismatch for {name}: expected {expected}, got {actual}")


if sys.platform.startswith("linux") and ctypes.sizeof(ctypes.c_void_p) == 8:
    verify_v4l2_abi_sizes()


# ---------------------------------------------------------------------------
# Helpers & ioctl/mmap wrappers
# ---------------------------------------------------------------------------


def align_up(value: int, alignment: int) -> int:
    """Round `value` up to the next multiple of `alignment`."""
    if value < 0:
        raise ValueError(f"value must be non-negative, got {value}")
    if alignment <= 0:
        raise ValueError(f"alignment must be positive, got {alignment}")
    return ((value + alignment - 1) // alignment) * alignment


def is_exynos_mfc_driver(driver_name: str, card_name: str = "") -> bool:
    """Return True when V4L2 QUERYCAP identifies a Samsung Exynos MFC driver."""
    d = driver_name.strip().lower()
    c = card_name.strip().lower()
    if d == "mfc" or c in ("s5p-mfc-dec", "s5p-mfc-enc"):
        return True
    return any(tok in d or tok in c for tok in ("exynos-mfc", "exynos_mfc", "s5p-mfc"))


def ioctl(fd: int, req: int, arg: object) -> int:
    if fcntl is None:
        raise OSError(errno.ENOSYS, "fcntl.ioctl is only supported on Linux/POSIX")
    return fcntl.ioctl(fd, req, arg, True)


def mmap_dmabuf(fd: int, size: int) -> mmap.mmap:
    prot = getattr(mmap, "PROT_READ", 1) | getattr(mmap, "PROT_WRITE", 2)
    flags = getattr(mmap, "MAP_SHARED", 1)
    return mmap.mmap(fd, size, flags=flags, prot=prot)


# ---------------------------------------------------------------------------
# V4L2 M2M & Tensor G5 WAVE6/BigOcean/JPU backend discovery
# ---------------------------------------------------------------------------


def _discover_class_devices(
    class_dir: pathlib.Path,
    dev_dir: pathlib.Path,
    dev_globs: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    entries: list[str] = []
    devs: set[str] = set()
    if class_dir.is_dir():
        for entry in sorted(class_dir.iterdir(), key=lambda p: p.name):
            entries.append(entry.name)
            devname = headless_sysfs.parse_uevent(entry / "uevent").get("DEVNAME")
            if devname:
                cand = dev_dir / devname
                if cand.exists():
                    devs.add(str(cand))
            direct = dev_dir / entry.name
            if direct.exists():
                devs.add(str(direct))
    if dev_dir.is_dir():
        for pat in dev_globs:
            for match in dev_dir.glob(pat):
                devs.add(str(match))
    return entries, sorted(devs)


def probe_v4l2_m2m_role(dev_path: str, *, ioctl_fn: Any = None) -> str | None:
    """Inspect a live V4L2 device via QUERYCAP + ENUM_FMT to classify M2M role."""
    if fcntl is None and ioctl_fn is None:
        return None
    call_ioctl = ioctl if ioctl_fn is None else ioctl_fn
    fd = -1
    try:
        fd = os.open(dev_path, os.O_RDWR | O_NONBLOCK | O_CLOEXEC)
        cap = V4L2Capability()
        call_ioctl(fd, VIDIOC_QUERYCAP, cap)
        caps = cap.device_caps if (cap.capabilities & V4L2_CAP_DEVICE_CAPS) else cap.capabilities
        if not (caps & (V4L2_CAP_VIDEO_M2M_MPLANE | V4L2_CAP_VIDEO_M2M)):
            return None

        def _enum_fmts(buf_type: int) -> set[int]:
            fmts: set[int] = set()
            for idx in range(64):
                fdsc = V4L2FmtDesc(index=idx, type=buf_type)
                try:
                    call_ioctl(fd, VIDIOC_ENUM_FMT, fdsc)
                except OSError:
                    break
                fmts.add(int(fdsc.pixelformat))
            return fmts

        out_fmts = _enum_fmts(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE)
        cap_fmts = _enum_fmts(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
        if (PIX_FMT_JPEG in out_fmts or PIX_FMT_JPEG in cap_fmts) and not (
            (out_fmts | cap_fmts) & COMPRESSED_VIDEO_FOURCCS
        ):
            return "jpeg"
        if (out_fmts & COMPRESSED_VIDEO_FOURCCS) and (cap_fmts & RAW_YUV_FOURCCS):
            return "decoder"
        if (cap_fmts & COMPRESSED_VIDEO_FOURCCS) and (out_fmts & RAW_YUV_FOURCCS):
            return "encoder"
        return None
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def classify_v4l2_sysfs_node(
    name: str,
    driver: str,
    dev_path: str,
    *,
    probe_ioctl: bool,
    ioctl_fn: Any = None,
) -> str | None:
    nl = name.lower()
    dl = driver.lower()
    if "secure" in nl:
        return None
    if any(tok in nl or tok in dl for tok in ("smfc", "jpeg", "mjpeg", "jpu")):
        return "jpeg"
    has_dec = any(tok in nl for tok in ("-dec", "_dec", "decode", "decoder"))
    has_enc = any(tok in nl for tok in ("-enc", "_enc", "encode", "encoder"))
    if has_dec and not has_enc:
        return "decoder"
    if has_enc and not has_dec:
        return "encoder"
    if probe_ioctl and any(tok in dl or tok in nl for tok in ("mfc", "venus", "codec", "vpu", "vicodec", "wave")):
        return probe_v4l2_m2m_role(dev_path, ioctl_fn=ioctl_fn)
    return None


def is_wave6_device(device: str | None) -> bool:
    """Return True if an explicit `--device` selects the Chips&Media WAVE6 VPU backend."""
    if not device:
        return False
    low = device.strip().lower()
    if low in ("wave6", "wave6-vpu"):
        return True
    base = pathlib.Path(device).name.lower()
    return base == "vpu" or base.startswith("vpu")


def discover_video_backends(
    *,
    sysfs_root: pathlib.Path = pathlib.Path("/sys"),
    dev_dir: pathlib.Path = pathlib.Path("/dev"),
    proc_modules: pathlib.Path = pathlib.Path("/proc/modules"),
    vendor_root: pathlib.Path = pathlib.Path("/vendor"),
    vpu_lib_dir: pathlib.Path | None = None,
    probe_ioctl: bool = False,
    jpeg_mode: bool = False,
    ioctl_fn: Any = None,
) -> dict[str, Any]:
    """Discover Linux V4L2 M2M codec nodes and Tensor G5 Chips&Media WAVE6 VPU / JPU backends."""
    eff_vpu_lib = DEFAULT_VPU_LIB_DIR if vpu_lib_dir is None else vpu_lib_dir
    v4l2_dec: list[dict[str, str]] = []
    v4l2_enc: list[dict[str, str]] = []
    v4l2_jpeg: list[dict[str, str]] = []

    v4l2_sysfs = sysfs_root / "class" / "video4linux"
    if v4l2_sysfs.is_dir():
        video_entries: list[tuple[int, pathlib.Path]] = []
        for entry in v4l2_sysfs.iterdir():
            m = _VIDEO_NUM_RE.match(entry.name)
            if m:
                video_entries.append((int(m.group(1)), entry))
        video_entries.sort(key=lambda item: item[0])
        for _num, entry in video_entries:
            dev_node = dev_dir / entry.name
            if not dev_node.exists():
                continue
            vname = headless_sysfs.read_sysfs_text(entry / "name") or ""
            driver = headless_sysfs.read_driver_name(entry / "device", check_uevent=False) or ""
            role = classify_v4l2_sysfs_node(
                vname, driver, str(dev_node), probe_ioctl=probe_ioctl, ioctl_fn=ioctl_fn
            )
            rec = {"device": str(dev_node), "name": vname, "driver": driver}
            if role == "decoder":
                v4l2_dec.append(rec)
            elif role == "encoder":
                v4l2_enc.append(rec)
            elif role == "jpeg":
                v4l2_jpeg.append(rec)

    mods = headless_sysfs.read_loaded_modules(proc_modules)
    vpu_entries, vpu_devs = _discover_class_devices(sysfs_root / "class" / "vpu_codec", dev_dir, ("vpu*",))
    bigo_entries, bigo_devs = _discover_class_devices(sysfs_root / "class" / "video_codec", dev_dir, ("bigo*",))
    jpu_entries, jpu_devs = _discover_class_devices(sysfs_root / "class" / "jpu_codec", dev_dir, ("jpu*",))

    c2_lib = vendor_root / "lib64" / "libgc2_vdi_vpu.so"
    c2_svc = vendor_root / "bin" / "hw" / "google.hardware.media.c2@3.0-service"
    hwjpeg_lib = vendor_root / "lib64" / "libhwjpeg.so"
    worker_path = eff_vpu_lib / "headless-vpu-worker"
    worker_present = worker_path.is_file()

    vpu_present = bool(vpu_entries or vpu_devs or "vpu" in mods)
    bigo_present = bool(bigo_entries or bigo_devs or "bigo" in mods)
    jpu_present = bool(jpu_entries or jpu_devs or "jpu" in mods)
    tg5_present = vpu_present or bigo_present or jpu_present
    wave6_ready = bool(vpu_present and vpu_devs and c2_lib.is_file() and worker_present)

    has_v4l2 = bool(v4l2_dec or v4l2_enc or v4l2_jpeg)
    if has_v4l2:
        backend = "v4l2-m2m"
    elif jpeg_mode and jpu_present:
        backend = "tensor-g5-custom"
    elif wave6_ready:
        backend = "wave6-vpu"
    elif tg5_present:
        backend = "tensor-g5-custom"
    else:
        backend = "none"

    result: dict[str, Any] = {
        "backend": backend,
        "v4l2_m2m": {
            "decoders": v4l2_dec,
            "encoders": v4l2_enc,
            "jpeg": v4l2_jpeg,
        },
        "wave6_vpu": {
            "ready": wave6_ready,
            "device": vpu_devs[0] if vpu_devs else None,
            "devices": vpu_devs,
            "vdi_lib": str(c2_lib),
            "vdi_lib_present": c2_lib.is_file(),
            "worker": str(worker_path),
            "worker_present": worker_present,
            "encoders": list(WAVE6_ENCODERS),
            "decoders": list(WAVE6_DECODERS),
        },
        "tensor_g5": {
            "present": tg5_present,
            "vpu": {
                "present": vpu_present,
                "ready": wave6_ready,
                "sysfs_class": str(sysfs_root / "class" / "vpu_codec"),
                "sysfs_entries": vpu_entries,
                "devices": vpu_devs,
                "module_loaded": "vpu" in mods,
                "codec2_lib": str(c2_lib),
                "codec2_lib_present": c2_lib.is_file(),
                "codec2_service": str(c2_svc),
                "codec2_service_present": c2_svc.is_file(),
                "worker": str(worker_path),
                "worker_present": worker_present,
                "encoders": list(WAVE6_ENCODERS),
                "decoders": list(WAVE6_DECODERS),
            },
            "bigocean": {
                "present": bigo_present,
                "sysfs_class": str(sysfs_root / "class" / "video_codec"),
                "sysfs_entries": bigo_entries,
                "devices": bigo_devs,
                "module_loaded": "bigo" in mods,
            },
            "jpu": {
                "present": jpu_present,
                "sysfs_class": str(sysfs_root / "class" / "jpu_codec"),
                "sysfs_entries": jpu_entries,
                "devices": jpu_devs,
                "module_loaded": "jpu" in mods,
                "libhwjpeg": str(hwjpeg_lib),
                "libhwjpeg_present": hwjpeg_lib.is_file(),
            },
        },
    }
    if jpeg_mode:
        note: str | None = None
        if not has_v4l2 and vpu_present and not jpu_present:
            note = (
                "Tensor G5 (lga) has no dedicated hardware JPEG (JPU) block; "
                "/dev/vpu provides Chips&Media WAVE6 video encode/decode (H.264/HEVC/VP9/AV1) "
                "via mfc-encode/mfc-decode only."
            )
        result["jpeg_hardware_available"] = bool(v4l2_jpeg)
        result["note"] = note
    return result


def format_tensor_g5_diagnostic(
    info: dict[str, Any],
    *,
    role: str = "encoder",
    default_device: str = "/dev/video7",
    cli_name: str = "mfc-encode",
) -> str:
    """Format an actionable error message when Tensor G5 non-V4L2 codecs are present without WAVE6 worker."""
    tg5 = info["tensor_g5"]
    parts: list[str] = []
    if tg5["vpu"]["present"]:
        devs = ", ".join(tg5["vpu"]["devices"]) or "/dev/vpu*"
        parts.append(f"Chips&Media WAVE VPU (vpu.ko, {tg5['vpu']['sysfs_class']}, {devs})")
    if tg5["bigocean"]["present"]:
        devs = ", ".join(tg5["bigocean"]["devices"]) or "/dev/bigo*"
        parts.append(f"Google BigOcean AV1 (bigo.ko, {tg5['bigocean']['sysfs_class']}, {devs})")
    if tg5["jpu"]["present"]:
        devs = ", ".join(tg5["jpu"]["devices"]) or "/dev/jpu*"
        parts.append(f"Chips&Media JPU (jpu.ko, {tg5['jpu']['sysfs_class']}, {devs})")
    detected = "; ".join(parts) if parts else "Tensor G5 custom ioctl codecs"
    worker_hint = ""
    if tg5["vpu"]["present"] and not tg5["vpu"].get("worker_present"):
        worker_hint = f" Missing WAVE6 worker binary: {tg5['vpu'].get('worker', DEFAULT_VPU_LIB_DIR / 'headless-vpu-worker')}."
    direction = "encode/decode" if role == "encoder" else "decode/encode"
    return (
        f"no Linux V4L2 M2M video {role} found. Detected Tensor G5 custom ioctl codec hardware: "
        f"{detected}.{worker_hint} Tensor G5 (Pixel 10 Pro Fold) does not expose a V4L2 M2M interface "
        f"(such as Exynos MFC {default_device}); hardware video {direction} uses the vendor "
        f"Codec2 HAL ({tg5['vpu']['codec2_lib']} / {tg5['vpu']['codec2_service']}). "
        f"Run `{cli_name} --info --json` to inspect discovered codec devices."
    )


def select_video_backend(
    role: str,
    explicit_device: str | None = None,
    *,
    default_device: str,
    cli_name: str,
    sysfs_root: pathlib.Path = pathlib.Path("/sys"),
    dev_dir: pathlib.Path = pathlib.Path("/dev"),
    proc_modules: pathlib.Path = pathlib.Path("/proc/modules"),
    vendor_root: pathlib.Path = pathlib.Path("/vendor"),
    vpu_lib_dir: pathlib.Path | None = None,
    probe_ioctl: bool = True,
    ioctl_fn: Any = None,
) -> tuple[str, str]:
    """Return `(backend, device_path)` for `role` (`'encoder'` or `'decoder'`).

    Priority: explicit `--device` > V4L2 M2M matching role > ready WAVE6 VPU > GS101 fallback.
    Checks `info['wave6_vpu']['ready']` directly so unrelated V4L2 nodes (e.g. a USB webcam
    or decoder-only device) never mask a ready WAVE6 VPU (BUG166).
    """
    if explicit_device:
        if is_wave6_device(explicit_device):
            dev = "/dev/vpu" if explicit_device.strip().lower() in ("wave6", "wave6-vpu") else explicit_device
            return "wave6-vpu", dev
        return "v4l2-m2m", explicit_device
    info = discover_video_backends(
        sysfs_root=sysfs_root,
        dev_dir=dev_dir,
        proc_modules=proc_modules,
        vendor_root=vendor_root,
        vpu_lib_dir=vpu_lib_dir,
        probe_ioctl=probe_ioctl,
        ioctl_fn=ioctl_fn,
    )
    v4l2_key = "encoders" if role == "encoder" else "decoders"
    nodes = info["v4l2_m2m"][v4l2_key]
    if nodes:
        return "v4l2-m2m", str(nodes[0]["device"])
    if info["wave6_vpu"]["ready"] and info["wave6_vpu"]["device"]:
        return "wave6-vpu", str(info["wave6_vpu"]["device"])
    if info["tensor_g5"]["vpu"]["present"] or info["tensor_g5"]["bigocean"]["present"]:
        raise RuntimeError(
            format_tensor_g5_diagnostic(info, role=role, default_device=default_device, cli_name=cli_name)
        )
    return "v4l2-m2m", default_device


def print_backends_human(
    info: dict[str, Any],
    *,
    cli_name: str = "mfc-encode",
    primary_role: str = "encoder",
) -> None:
    """Print discovered V4L2 M2M and Tensor G5 video codec backends for human readers."""
    print(f"[{cli_name}] backend={info['backend']}")
    decs = info["v4l2_m2m"]["decoders"]
    encs = info["v4l2_m2m"]["encoders"]
    jpegs = info["v4l2_m2m"]["jpeg"]
    if primary_role == "decoder":
        print(
            f"  V4L2 M2M:  decoders={[d['device'] for d in decs]} "
            f"encoders={[e['device'] for e in encs]} jpeg={[j['device'] for j in jpegs]}"
        )
    else:
        print(
            f"  V4L2 M2M:  encoders={[e['device'] for e in encs]} "
            f"decoders={[d['device'] for d in decs]} jpeg={[j['device'] for j in jpegs]}"
        )
    tg5 = info["tensor_g5"]
    if tg5["present"]:
        vpu = tg5["vpu"]
        if vpu["present"]:
            caps_key = "decoders" if primary_role == "decoder" else "encoders"
            print(
                f"  WAVE6 VPU: devices={vpu['devices'] or vpu['sysfs_entries']} "
                f"(ready={'yes' if vpu.get('ready') else 'no'}, "
                f"worker={'ok' if vpu.get('worker_present') else 'missing'}, "
                f"vdi_lib={'ok' if vpu['codec2_lib_present'] else 'missing'}, "
                f"{caps_key}={','.join(vpu.get(caps_key, ()))})"
            )
        if tg5["bigocean"]["present"]:
            print(f"  BigOcean:  {tg5['bigocean']['devices'] or tg5['bigocean']['sysfs_entries']}")
        if tg5["jpu"]["present"]:
            print(
                f"  JPU:       {tg5['jpu']['devices'] or tg5['jpu']['sysfs_entries']} "
                f"(libhwjpeg={'ok' if tg5['jpu']['libhwjpeg_present'] else 'missing'})"
            )
