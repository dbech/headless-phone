#!/usr/bin/env python3
"""Bare-metal Pixel 6 / 6 Pro (GS101) internal camera capture CLI.

Drives the phone's internal camera ISP (/dev/lwis-*) directly on vanilla
Debian arm64 Linux using the phone's own read-only Google Camera HAL
(/vendor/apex/com.google.pixel.camera.hal.apex) and read-only bionic/system
libraries extracted from the phone's own `super` partition — with zero Android
init, zero servicemanager, and zero proprietary binary redistribution.

Subcommands:
  setup         Prepare ephemeral /run/headless-camera runtime + in-place APEX loop mount.
  teardown      Unmount APEX and remove verified /run/headless-camera artifacts.
  status        Report LWIS devices, binderfs, APEX mount, and runtime readiness.
  list-cameras  Query available camera IDs and supported YUV_420_888 resolutions.
  stream        Stream packed NV12 frames to stdout (pipe into headless-mfc-encode.py or ffmpeg).
  snapshot      Capture a single frame as .nv12 or .jpg/.png (via ffmpeg).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import contextlib
from decimal import Decimal, InvalidOperation
import importlib.util
import json
import math
import os
import pathlib
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]

DEFAULT_RUNTIME_DIR = pathlib.Path("/run/headless-camera")
DEFAULT_ISP_LOCK_PATH = pathlib.Path("/run/headless-camera-isp.lock")
DEFAULT_LIB_DIR = pathlib.Path("/usr/local/lib/headless-camera")
DEFAULT_VENDOR_APEX = pathlib.Path("/vendor/apex/com.google.pixel.camera.hal.apex")
DEFAULT_VENDOR_BUILD_PROP = pathlib.Path("/vendor/build.prop")
DEFAULT_BOOTCONFIG = pathlib.Path("/proc/bootconfig")
DEFAULT_BINDERFS_DIR = pathlib.Path("/dev/binderfs")

APEX_MOUNTPOINT_IN_NS = pathlib.Path("/apex/com.google.pixel.camera.hal")
SYSLIB_MOUNTPOINT_IN_NS = pathlib.Path("/system/lib64")

BIONIC_FILES: tuple[tuple[str, str, int], ...] = (
    ("bin/linker64", "linker64", 0o755),
    ("lib64/bionic/libc.so", "libc.so", 0o644),
    ("lib64/bionic/libm.so", "libm.so", 0o644),
    ("lib64/bionic/libdl.so", "libdl.so", 0o644),
)

# Exact minimal set (~1.18 MiB) of read-only /system/lib64 shared libraries
# required by Google Camera HAL + Mali EGL + Gralloc5 on GS101.
SYSTEM_LIB64_FILES: tuple[str, ...] = (
    "bootstrap/libdl_android.so",
    "libEGL.so",
    "libGLESv1_CM.so",
    "libGLESv2.so",
    "libGLESv3.so",
    "libSurfaceFlingerProp.so",
    "libapexsupport.so",
    "libbinder_ndk.so",
    "libcamera_metadata.so",
    "libegl_flags.so",
    "libgraphicsenv.so",
    "liblog.so",
    "libnativebridge_lazy.so",
    "libnativeloader_lazy.so",
    "libnativewindow.so",
    "libnetd_client.so",
    "libsync.so",
    "libvndksupport.so",
)

BIONIC_FILE_NAMES: frozenset[str] = frozenset(dst for _, dst, _ in BIONIC_FILES)
SYSTEM_LIB64_NAMES: frozenset[str] = frozenset(SYSTEM_LIB64_FILES)

RUNTIME_MARKER_FILE = ".headless-camera-runtime"
RUNTIME_MARKER_CONTENT = "headless-camera-runtime-v1\n"
HW_LOCK_FILE = ".hw.lock"
MAX_CONCURRENT_STREAMS = 2
_CAM_SPEC_RE = re.compile(r"^(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?$")
STAGE_MARKER_FILE = ".headless-camera-stage"
STAGE_MARKER_CONTENT = "headless-camera-stage-v1\n"
GEN_MARKER_FILE = ".headless-camera-gen"
GEN_MARKER_CONTENT = "headless-camera-gen-v1\n"
STAGE_DM_NAME_FILE = ".dm-name"
DM_NAME_PREFIX = "headless-cam-sys-"

_GEN_DIR_RE = re.compile(r"^\.runtime\.[0-9]+\.[0-9]+$")
_GEN_LINK_RE = re.compile(r"^\.runtime-link\.[0-9]+\.[0-9]+$")
_LOOP_DEV_RE = re.compile(r"^/dev/loop([0-9]+)$")
_PROC_MOUNT_OCTAL_RE = re.compile(r"\\([0-7]{3})")
_BOOTCONFIG_LINE_RE = re.compile(r'^\s*([A-Za-z0-9_.-]+)\s*=\s*"([^"]*)"\s*$')


# ---------------------------------------------------------------------------
# Import verified LP metadata parser from headless-mount-vendor.py
# ---------------------------------------------------------------------------


def _load_vendor_lp_module() -> Any:
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "sbin" / "headless-mount-vendor.py",
        pathlib.Path("/usr/local/sbin/headless-mount-vendor.py"),
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("headless_mount_vendor", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate headless-mount-vendor.py for LP super metadata parsing")


def _require_root(action: str) -> None:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise PermissionError(
            f"'{action}' requires root privileges (for unshare -m / mount / /dev/lwis-*); "
            f"re-run with sudo"
        )


def _trusted_uid_for_current_process() -> int:
    return int(os.geteuid()) if hasattr(os, "geteuid") else 0


def _check_trusted_stat(
    st: os.stat_result,
    path: pathlib.Path,
    *,
    expected_uid: int,
    allow_sticky_dir: bool = False,
) -> None:
    if os.name != "posix":
        return
    if st.st_uid != expected_uid:
        raise PermissionError(
            f"untrusted owner uid={st.st_uid} on {path} (expected uid={expected_uid})"
        )
    if (st.st_mode & 0o022) != 0:
        if allow_sticky_dir and stat.S_ISDIR(st.st_mode) and bool(st.st_mode & stat.S_ISVTX):
            return
        raise PermissionError(
            f"untrusted group/world-writable permissions {stat.S_IMODE(st.st_mode):#o} on {path}"
        )


def _resolve_strict_absolute_path(path: pathlib.Path) -> pathlib.Path:
    """Resolve `path` to an absolute path while rejecting any '..' parent traversal."""
    raw = str(path)
    parts = pathlib.PurePath(raw).parts
    if ".." in parts:
        raise PermissionError(f"refusing parent traversal ('..') in trusted path {path}")
    if path.is_absolute():
        return pathlib.Path(os.path.normpath(raw))
    return pathlib.Path(os.path.normpath(os.path.join(os.getcwd(), raw)))


def verify_trusted_path(
    path: pathlib.Path,
    *,
    expect_dir: bool = True,
    allow_missing_leaf: bool = False,
    expected_uid: int | None = None,
    strict_ancestors: bool | None = None,
) -> pathlib.Path:
    """Verify a path (and its ancestors when running as root) is owned and not group/world-writable."""
    abs_path = _resolve_strict_absolute_path(path)
    if os.name != "posix":
        return abs_path
    uid = _trusted_uid_for_current_process() if expected_uid is None else expected_uid
    check_anc = (uid == 0) if strict_ancestors is None else strict_ancestors

    if check_anc:
        # Walk every ancestor from / down to abs_path.parent; reject symlinks & untrusted dirs.
        # Sticky owned ancestors (e.g. /tmp or pre-fix 01777 /run) prevent non-owners from
        # renaming or unlinking owned child entries; the leaf itself is never allowed to be
        # group/world-writable.
        ancestors = list(reversed(abs_path.parents))
        for anc in ancestors:
            st = os.lstat(anc)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise PermissionError(f"untrusted non-directory or symlink ancestor {anc} for {abs_path}")
            _check_trusted_stat(st, anc, expected_uid=uid, allow_sticky_dir=True)

    try:
        st_leaf = os.lstat(abs_path)
    except FileNotFoundError:
        if allow_missing_leaf:
            return abs_path
        raise
    if stat.S_ISLNK(st_leaf.st_mode):
        raise PermissionError(f"refusing symlinked trusted path {abs_path}")
    if expect_dir and not stat.S_ISDIR(st_leaf.st_mode):
        raise RuntimeError(f"expected directory at {abs_path}")
    if not expect_dir and not stat.S_ISREG(st_leaf.st_mode):
        raise RuntimeError(f"expected regular file at {abs_path}")
    _check_trusted_stat(st_leaf, abs_path, expected_uid=uid)
    return abs_path


@contextlib.contextmanager
def _runtime_lock(runtime_dir: pathlib.Path) -> Iterator[None]:
    """Serialize setup/teardown mutations under a trusted, non-symlink exclusive flock."""
    verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=True)
    if not runtime_dir.exists():
        runtime_dir.mkdir(mode=0o755, parents=False, exist_ok=True)
    verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)

    lock_path = runtime_dir / ".lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"refusing non-regular lock file {lock_path}")
        _check_trusted_stat(st, lock_path, expected_uid=_trusted_uid_for_current_process())
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _release_lock_fds(fds: tuple[int, ...] | list[int]) -> None:
    for fd in reversed(fds):
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _acquire_file_lock_nb(
    lock_path: pathlib.Path,
    *,
    label: str,
    inheritable: bool = False,
) -> int:
    """Open and acquire a non-blocking exclusive flock on a trusted lock file."""
    lock_path = verify_trusted_path(lock_path, expect_dir=False, allow_missing_leaf=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"refusing non-regular lock file {lock_path}")
        _check_trusted_stat(st, lock_path, expected_uid=_trusted_uid_for_current_process())
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(
                    f"{label} is busy ({lock_path} is held by another headless-camera process); "
                    f"stop the active camera process or use 'stream-multi' inside a single process"
                ) from exc
        if inheritable:
            os.set_inheritable(fd, True)
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _acquire_camera_locks(
    runtime_dir: pathlib.Path,
    *,
    isp_lock_path: pathlib.Path | None = None,
    inheritable: bool = False,
) -> tuple[int, int]:
    """Acquire both host-wide ISP lock and per-runtime usage lock (non-blocking).

    Held from before `_verify_runtime_and_assets()` through worker exit so:
      1. Two processes using different `--runtime-dir`s never contend on `/dev/lwis-*`.
      2. `teardown_runtime()` never races a first capture during verification or startup.
    """
    runtime_dir = verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)
    if not _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
        raise RuntimeError(
            f"unverified camera runtime directory {runtime_dir}; run 'sudo headless-camera.py setup' first"
        )
    host_isp_lock = DEFAULT_ISP_LOCK_PATH if isp_lock_path is None else isp_lock_path
    isp_fd = _acquire_file_lock_nb(
        host_isp_lock, label="camera ISP hardware", inheritable=inheritable
    )
    try:
        rt_hw_fd = _acquire_file_lock_nb(
            runtime_dir / HW_LOCK_FILE, label="camera runtime", inheritable=inheritable
        )
    except BaseException:
        _release_lock_fds((isp_fd,))
        raise
    return isp_fd, rt_hw_fd


@contextlib.contextmanager
def _camera_hw_lock(
    runtime_dir: pathlib.Path,
    *,
    isp_lock_path: pathlib.Path | None = None,
) -> Iterator[None]:
    """Context manager holding host-wide ISP lock and per-runtime usage lock."""
    fds = _acquire_camera_locks(runtime_dir, isp_lock_path=isp_lock_path, inheritable=False)
    try:
        yield
    finally:
        _release_lock_fds(fds)


def parse_camera_spec(raw: str) -> tuple[int, int | None, str]:
    """Parse camera spec '<logical>' or '<logical>.<physical>' (e.g. '0', '1', '0.3', '0.4')."""
    text = str(raw).strip()
    m = _CAM_SPEC_RE.match(text)
    if not m:
        raise ValueError(f"invalid camera spec {raw!r} (expected N or N.P, e.g. '0', '1', '0.3', '0.4')")
    logical = int(m.group(1))
    phys = int(m.group(2)) if m.group(2) is not None else None
    if logical > 0xFFFFFFFF or (phys is not None and phys > 0xFFFFFFFF):
        raise ValueError(f"camera ID out of range in {raw!r}")
    canon = f"{logical}.{phys}" if phys is not None else str(logical)
    return logical, phys, canon


def validate_camera_specs(specs: list[str]) -> list[str]:
    """Validate 1..2 concurrent camera specs against GS101 ISP/HAL topology rules."""
    if not specs:
        raise ValueError("at least one camera spec is required")
    if len(specs) > MAX_CONCURRENT_STREAMS:
        raise ValueError(
            f"at most {MAX_CONCURRENT_STREAMS} concurrent cameras are supported on GS101 ISP "
            f"(requested {len(specs)}: {', '.join(specs)})"
        )
    parsed = [parse_camera_spec(s) for s in specs]
    canons = [p[2] for p in parsed]
    if len(set(canons)) != len(canons):
        raise ValueError(f"duplicate camera spec in {canons}")
    if len(parsed) == 2:
        (l0, p0, c0), (l1, p1, c1) = parsed
        if l0 == l1:
            if p0 is None or p1 is None:
                raise ValueError(
                    f"concurrent streams from the same logical camera {l0} must use explicit physical IDs "
                    f"(e.g. '{l0}.3' and '{l0}.4'), got {c0!r} and {c1!r}"
                )
        elif p0 is not None or p1 is not None:
            raise ValueError(
                f"concurrent streams across different logical cameras ({l0} and {l1}) cannot use "
                f"physical sub-IDs on GS101 HAL (use '{l0}' and '{l1}'), got {c0!r} and {c1!r}"
            )
    return canons


def parse_stream_fd_spec(raw: str) -> tuple[str, int]:
    """Parse '<camera_spec>:<fd>' for stream-multi (fd >= 3)."""
    text = str(raw).strip()
    if ":" not in text:
        raise ValueError(f"invalid --stream value {raw!r} (expected '<spec>:<fd>', e.g. '0.3:3')")
    spec_part, fd_part = text.rsplit(":", 1)
    _, _, canon = parse_camera_spec(spec_part)
    if not fd_part.isdigit():
        raise ValueError(f"invalid fd in --stream {raw!r}")
    fd = int(fd_part)
    if fd < 3 or fd > 1048576:
        raise ValueError(f"stream fd must be >= 3 in --stream {raw!r}")
    return canon, fd


# ---------------------------------------------------------------------------
# Device property parsing (/proc/bootconfig + /vendor/build.prop)
# ---------------------------------------------------------------------------


def parse_bootconfig(path: pathlib.Path = DEFAULT_BOOTCONFIG) -> dict[str, str]:
    """Parse key = "value" pairs from /proc/bootconfig."""
    props: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return props
    for line in text.splitlines():
        m = _BOOTCONFIG_LINE_RE.match(line)
        if m:
            props[m.group(1)] = m.group(2)
    return props


def parse_build_prop(path: pathlib.Path = DEFAULT_VENDOR_BUILD_PROP) -> dict[str, str]:
    """Parse key=value pairs from Android /vendor/build.prop."""
    props: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return props
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def build_worker_prop_env(
    *,
    bootconfig_path: pathlib.Path = DEFAULT_BOOTCONFIG,
    vendor_prop_path: pathlib.Path = DEFAULT_VENDOR_BUILD_PROP,
) -> dict[str, str]:
    """Build HEADLESS_CAMERA_* property overrides from live device metadata."""
    bc = parse_bootconfig(bootconfig_path)
    vp = parse_build_prop(vendor_prop_path)

    mapping = {
        "HEADLESS_CAMERA_PLATFORM": vp.get("ro.board.platform", "gs101"),
        "HEADLESS_CAMERA_DEVICE": vp.get("ro.product.vendor.device", "raven"),
        "HEADLESS_CAMERA_MODEL": vp.get("ro.product.vendor.model", "Pixel 6 Pro"),
        "HEADLESS_CAMERA_SOC_REV": bc.get("androidboot.hw.soc.rev", "3"),
        "HEADLESS_CAMERA_REVISION": bc.get("androidboot.revision", "MP1.0"),
        "HEADLESS_CAMERA_SKU": bc.get("androidboot.hardware.sku", "G8V0U"),
        "HEADLESS_CAMERA_SDK": vp.get("ro.vendor.build.version.sdk", "37"),
        "HEADLESS_CAMERA_FIRST_API": vp.get("ro.product.first_api_level", "31"),
        "HEADLESS_CAMERA_BOARD_API": vp.get("ro.board.api_level", "202604"),
        "HEADLESS_CAMERA_EGL": vp.get("ro.hardware.egl", "mali"),
        "HEADLESS_CAMERA_VULKAN": vp.get("ro.hardware.vulkan", "mali"),
    }
    return {k: v for k, v in mapping.items() if v}


# ---------------------------------------------------------------------------
# In-place APEX payload offset inspection
# ---------------------------------------------------------------------------


def find_apex_payload_span(apex_path: pathlib.Path) -> tuple[int, int]:
    """Return (byte_offset, byte_size) of uncompressed apex_payload.img inside an .apex ZIP."""
    with zipfile.ZipFile(apex_path, "r") as zf:
        info = zf.getinfo("apex_payload.img")
        if info.compress_type != zipfile.ZIP_STORED:
            raise RuntimeError(
                f"{apex_path}: apex_payload.img is compressed (method={info.compress_type}), "
                f"expected ZIP_STORED for in-place loop mounting"
            )
        with apex_path.open("rb") as f:
            f.seek(info.header_offset)
            hdr = f.read(30)
            if len(hdr) < 30:
                raise RuntimeError(f"{apex_path}: truncated local ZIP header")
            sig, _, _, _, _, _, _, _, _, nlen, elen = struct.unpack("<IHHHHHIIIHH", hdr)
            if sig != 0x04034B50:
                raise RuntimeError(f"{apex_path}: invalid ZIP local file header signature")
            data_offset = info.header_offset + 30 + nlen + elen
    if info.file_size <= 0:
        raise RuntimeError(f"{apex_path}: empty apex_payload.img")
    return data_offset, info.file_size


# ---------------------------------------------------------------------------
# Mount & ownership safety helpers (matching hardened headless-tpu.py design)
# ---------------------------------------------------------------------------


def _decode_proc_mount_path(raw_field: str) -> str:
    return _PROC_MOUNT_OCTAL_RE.sub(lambda m: chr(int(m.group(1), 8)), raw_field)


def _norm_mount_path(path: str) -> str:
    norm = os.path.normpath(path)
    if norm in ("/", os.sep):
        return norm
    return norm.rstrip("/\\")


def is_mountpoint_active(
    target: pathlib.Path,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
) -> bool:
    """Return True if any active mount is at or beneath `target`. Raises OSError if unreadable."""
    mounts_text = proc_mounts.read_text(encoding="utf-8", errors="surrogateescape")
    candidates = {
        _norm_mount_path(os.path.abspath(str(target))),
        _norm_mount_path(os.path.realpath(str(target))),
    }
    sep = os.sep
    prefixes = tuple((c if c.endswith(sep) else c + sep) for c in candidates)
    for line in mounts_text.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        mnt = _norm_mount_path(_decode_proc_mount_path(fields[1]))
        if mnt in candidates or any(mnt.startswith(pfx) for pfx in prefixes):
            return True
    return False


def get_exact_mount_entry(
    target: pathlib.Path,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
) -> tuple[str, str, str, str] | None:
    """Return the last exact (src, mnt, fstype, opts) entry mounted at `target`, or None."""
    mounts_text = proc_mounts.read_text(encoding="utf-8", errors="surrogateescape")
    candidates = {
        _norm_mount_path(os.path.abspath(str(target))),
        _norm_mount_path(os.path.realpath(str(target))),
    }
    matched: tuple[str, str, str, str] | None = None
    for line in mounts_text.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        mnt = _norm_mount_path(_decode_proc_mount_path(fields[1]))
        if mnt in candidates:
            matched = (_decode_proc_mount_path(fields[0]), mnt, fields[2], fields[3])
    return matched


def verify_apex_loop_mount(
    apex_dir: pathlib.Path,
    vendor_apex: pathlib.Path,
    expected_offset: int,
    expected_size: int,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
    sys_block_dir: pathlib.Path = pathlib.Path("/sys/block"),
) -> tuple[bool, str]:
    """Verify `apex_dir` is a read-only loop mount of `vendor_apex` at (expected_offset, expected_size)."""
    try:
        entry = get_exact_mount_entry(apex_dir, proc_mounts=proc_mounts)
    except OSError as exc:
        return False, f"cannot read {proc_mounts}: {exc}"
    if entry is None:
        return False, f"no mount entry found at {apex_dir}"
    src_dev, _mnt, _fstype, opts_str = entry
    opts = opts_str.split(",")
    if "ro" not in opts:
        return False, f"APEX mount at {apex_dir} is not read-only (opts={opts_str!r})"
    m = _LOOP_DEV_RE.match(src_dev)
    if not m:
        return False, f"APEX mount source {src_dev!r} at {apex_dir} is not a loop device"
    loop_sys = sys_block_dir / f"loop{m.group(1)}" / "loop"
    try:
        backing = (loop_sys / "backing_file").read_text(encoding="utf-8", errors="replace").strip()
        got_off = int((loop_sys / "offset").read_text(encoding="utf-8").strip())
        got_sz = int((loop_sys / "sizelimit").read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as exc:
        return False, f"cannot verify loop metadata in {loop_sys}: {exc}"
    want_backing = _norm_mount_path(os.path.realpath(str(vendor_apex)))
    got_backing = _norm_mount_path(os.path.realpath(backing))
    if got_backing != want_backing:
        return False, f"APEX loop backing_file mismatch: got {got_backing!r}, expected {want_backing!r}"
    if got_off != expected_offset or got_sz != expected_size:
        return (
            False,
            f"APEX loop span mismatch: got offset={got_off} sizelimit={got_sz}, "
            f"expected offset={expected_offset} sizelimit={expected_size}",
        )
    return True, "ok"


def _mount_readonly(
    src: pathlib.Path,
    target: pathlib.Path,
    *,
    loop: bool = False,
    offset: int | None = None,
    sizelimit: int | None = None,
) -> None:
    base_opts = ["ro"]
    if loop:
        base_opts.append("loop")
    if offset is not None:
        base_opts.append(f"offset={offset}")
    if sizelimit is not None:
        base_opts.append(f"sizelimit={sizelimit}")
    attempts = [
        base_opts + ["norecovery"],
        base_opts + ["noload"],
        base_opts,
    ]
    last_err = ""
    for opts in attempts:
        res = subprocess.run(
            ["mount", "-o", ",".join(opts), str(src), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
        last_err = (res.stderr or res.stdout).strip()
    raise RuntimeError(f"failed to mount {src} read-only at {target}: {last_err}")


def _umount_checked(target: pathlib.Path) -> str | None:
    if not target.exists():
        return None
    res = subprocess.run(["umount", str(target)], capture_output=True, text=True, check=False)
    try:
        still_mounted = is_mountpoint_active(target)
    except OSError as exc:
        return f"umount {target} verification failed (rc={res.returncode}): {exc}"
    if res.returncode != 0 or still_mounted:
        detail = (res.stderr or res.stdout).strip() or "mount entry still active"
        return f"umount {target} failed (rc={res.returncode}): {detail}"
    return None


def _is_valid_marker(path: pathlib.Path, expected: str) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.read_text(encoding="utf-8") == expected
    except (OSError, UnicodeDecodeError):
        return False


def _is_valid_dm_name(name: str) -> bool:
    if not name.startswith(DM_NAME_PREFIX):
        return False
    suffix = name[len(DM_NAME_PREFIX) :]
    return bool(suffix) and all(ch.isalnum() or ch in "-_" for ch in suffix)


def _is_owned_generation_dir(path: pathlib.Path) -> bool:
    if path.is_symlink() or not path.is_dir() or not _GEN_DIR_RE.match(path.name):
        return False
    if not _is_valid_marker(path / GEN_MARKER_FILE, GEN_MARKER_CONTENT):
        return False
    try:
        top_names = {e.name for e in path.iterdir()}
    except OSError:
        return False
    if not top_names.issubset({GEN_MARKER_FILE, "bionic", "syslib64"}):
        return False
    return True


def _validate_generation_tree_trusted(
    gen_dir: pathlib.Path,
    *,
    expected_uid: int | None = None,
) -> None:
    """Strictly verify a published generation tree's ownership, permissions, and file set before exec."""
    uid = _trusted_uid_for_current_process() if expected_uid is None else expected_uid
    if not _is_owned_generation_dir(gen_dir):
        raise RuntimeError(f"invalid camera runtime generation directory {gen_dir}")
    verify_trusted_path(gen_dir, expect_dir=True, expected_uid=uid, strict_ancestors=False)

    bionic_dir = gen_dir / "bionic"
    syslib_dir = gen_dir / "syslib64"
    verify_trusted_path(bionic_dir, expect_dir=True, expected_uid=uid, strict_ancestors=False)
    verify_trusted_path(syslib_dir, expect_dir=True, expected_uid=uid, strict_ancestors=False)

    got_bionic = {e.name for e in bionic_dir.iterdir()}
    if got_bionic != BIONIC_FILE_NAMES:
        raise RuntimeError(f"unexpected files in {bionic_dir}: {sorted(got_bionic)}")
    for _, dst_name, _ in BIONIC_FILES:
        f = bionic_dir / dst_name
        verify_trusted_path(f, expect_dir=False, expected_uid=uid, strict_ancestors=False)
        if f.stat().st_size <= 0:
            raise RuntimeError(f"empty bionic runtime file {f}")

    # Verify syslib64 contains only expected library files and bootstrap subdir.
    boot_dir = syslib_dir / "bootstrap"
    verify_trusted_path(boot_dir, expect_dir=True, expected_uid=uid, strict_ancestors=False)
    for rel in SYSTEM_LIB64_FILES:
        f = syslib_dir / rel
        verify_trusted_path(f, expect_dir=False, expected_uid=uid, strict_ancestors=False)
        if f.stat().st_size <= 0:
            raise RuntimeError(f"empty system library file {f}")
    actual_rel: set[str] = set()
    for e in syslib_dir.iterdir():
        if e.name == "bootstrap":
            for be in boot_dir.iterdir():
                actual_rel.add(f"bootstrap/{be.name}")
        else:
            actual_rel.add(e.name)
    if actual_rel != SYSTEM_LIB64_NAMES:
        raise RuntimeError(f"unexpected files in {syslib_dir}: {sorted(actual_rel - SYSTEM_LIB64_NAMES)}")


def _is_owned_runtime_link(path: pathlib.Path) -> bool:
    if not path.is_symlink():
        return False
    if path.name != "runtime" and not _GEN_LINK_RE.match(path.name):
        return False
    try:
        target = os.readlink(path)
    except OSError:
        return False
    return bool(_GEN_DIR_RE.match(target))


def _is_owned_stage_dir(path: pathlib.Path) -> bool:
    if path.is_symlink() or not path.is_dir() or not path.name.startswith(".stage-"):
        return False
    if _is_valid_marker(path / STAGE_MARKER_FILE, STAGE_MARKER_CONTENT):
        return True
    dm_meta = path / STAGE_DM_NAME_FILE
    if dm_meta.is_file() and not dm_meta.is_symlink():
        try:
            return _is_valid_dm_name(dm_meta.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            return False
    return False


def _is_owned_apex_dir(path: pathlib.Path) -> bool:
    if path.is_symlink() or not path.is_dir() or path.name != "apex":
        return False
    try:
        if is_mountpoint_active(path):
            return True
        return not any(path.iterdir())
    except OSError:
        return False


def _dm_exists(dm_name: str) -> bool:
    res = subprocess.run(["dmsetup", "info", dm_name], capture_output=True, text=True, check=False)
    return res.returncode == 0


def _cleanup_stage_dir(
    stage_dir: pathlib.Path,
    *,
    known_dm_name: str | None = None,
    assume_mounted_apex: bool = False,
    assume_mounted_sys: bool = False,
) -> list[str]:
    errors: list[str] = []
    if stage_dir.is_symlink() or not stage_dir.is_dir():
        return errors

    apex_mnt = stage_dir / "apex"
    sys_mnt = stage_dir / "sys"
    mount_state_verified = True

    if assume_mounted_apex:
        apex_mounted = True
    elif apex_mnt.exists():
        try:
            apex_mounted = is_mountpoint_active(apex_mnt)
        except OSError as exc:
            errors.append(f"cannot verify mount state for {apex_mnt}: {exc}")
            apex_mounted = True
            mount_state_verified = False
    else:
        apex_mounted = False

    if apex_mounted and mount_state_verified:
        err = _umount_checked(apex_mnt)
        if err:
            errors.append(err)
        else:
            apex_mounted = False

    if assume_mounted_sys:
        sys_mounted = True
    elif sys_mnt.exists():
        try:
            sys_mounted = is_mountpoint_active(sys_mnt)
        except OSError as exc:
            errors.append(f"cannot verify mount state for {sys_mnt}: {exc}")
            sys_mounted = True
            mount_state_verified = False
    else:
        sys_mounted = False

    if sys_mounted and mount_state_verified:
        err = _umount_checked(sys_mnt)
        if err:
            errors.append(err)
        else:
            sys_mounted = False

    dm_name = known_dm_name
    dm_meta = stage_dir / STAGE_DM_NAME_FILE
    if dm_name is None and dm_meta.is_file() and not dm_meta.is_symlink():
        try:
            cand = dm_meta.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            cand = ""
        if _is_valid_dm_name(cand):
            dm_name = cand

    stage_has_mounts = apex_mounted or sys_mounted or not mount_state_verified
    if not stage_has_mounts:
        try:
            if is_mountpoint_active(stage_dir):
                stage_has_mounts = True
        except OSError as exc:
            errors.append(f"cannot verify mount state under {stage_dir}: {exc}")
            stage_has_mounts = True
            mount_state_verified = False

    dm_removed = True
    if dm_name and _is_valid_dm_name(dm_name):
        if stage_has_mounts:
            errors.append(f"skipping dmsetup remove {dm_name}: {stage_dir} has active or unverifiable mounts")
            dm_removed = False
        elif known_dm_name is not None or _dm_exists(dm_name):
            rm = subprocess.run(["dmsetup", "remove", dm_name], capture_output=True, text=True, check=False)
            if rm.returncode != 0:
                errors.append(f"dmsetup remove {dm_name} failed: {rm.stderr.strip()}")
                dm_removed = False

    if not stage_has_mounts and dm_removed and mount_state_verified:
        try:
            any_mount = is_mountpoint_active(stage_dir)
        except OSError as exc:
            errors.append(f"cannot verify mount state under {stage_dir}: {exc}")
            any_mount = True
        if any_mount:
            errors.append(f"preserving stage directory {stage_dir} while mount state remains active")
        else:
            shutil.rmtree(stage_dir, ignore_errors=True)
    elif stage_has_mounts or not mount_state_verified:
        errors.append(f"preserving stage directory {stage_dir} while mounts remain active or unverifiable")
    else:
        errors.append(f"preserving stage directory {stage_dir} until dmsetup remove succeeds")

    return errors


def _cleanup_stale_stages(runtime_dir: pathlib.Path) -> list[str]:
    errors: list[str] = []
    for entry in sorted(runtime_dir.iterdir()):
        if _is_owned_stage_dir(entry):
            errors.extend(_cleanup_stage_dir(entry))
    return errors


def _validate_claimable_runtime_dir(runtime_dir: pathlib.Path) -> None:
    verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=True)
    if not runtime_dir.exists():
        return
    if _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
        return
    foreign: list[str] = []
    for entry in runtime_dir.iterdir():
        if entry.name in (".lock", HW_LOCK_FILE) and not entry.is_symlink() and entry.is_file():
            continue
        if _is_owned_runtime_link(entry) or _is_owned_generation_dir(entry) or _is_owned_stage_dir(entry):
            continue
        if _is_owned_apex_dir(entry):
            continue
        foreign.append(entry.name)
    if foreign:
        sample = ", ".join(sorted(foreign)[:5])
        raise RuntimeError(
            f"refusing to claim non-empty non-runtime directory {runtime_dir} "
            f"(unexpected entries: {sample}); pass a dedicated --runtime-dir"
        )


def _has_runtime_artifacts(runtime_dir: pathlib.Path) -> bool:
    if _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
        return True
    try:
        entries = list(runtime_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        if _is_owned_runtime_link(entry) or _is_owned_generation_dir(entry) or _is_owned_stage_dir(entry):
            return True
        if entry.name == "apex" and _is_owned_apex_dir(entry):
            return True
    return False


# ---------------------------------------------------------------------------
# Runtime readiness, setup, and teardown
# ---------------------------------------------------------------------------


def is_runtime_ready(runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR) -> bool:
    rt = runtime_dir / "runtime"
    if not rt.is_dir():
        return False
    bionic = rt / "bionic"
    syslib = rt / "syslib64"
    for _, dst_name, _ in BIONIC_FILES:
        f = bionic / dst_name
        try:
            st = f.stat()
        except OSError:
            return False
        if not f.is_file() or st.st_size <= 0:
            return False
    for rel in SYSTEM_LIB64_FILES:
        f = syslib / rel
        try:
            st = f.stat()
        except OSError:
            return False
        if not f.is_file() or st.st_size <= 0:
            return False
    apex_dir = runtime_dir / "apex"
    if not (apex_dir / "lib64" / "libgooglecamerahal.so").is_file():
        return False
    return True


def is_binder_ready(binderfs_dir: pathlib.Path = DEFAULT_BINDERFS_DIR) -> bool:
    return (
        pathlib.Path("/dev/binder").exists()
        and pathlib.Path("/dev/hwbinder").exists()
        and pathlib.Path("/dev/vndbinder").exists()
        and (binderfs_dir / "binder").exists()
    )


def ensure_binderfs(binderfs_dir: pathlib.Path = DEFAULT_BINDERFS_DIR) -> None:
    """Mount kernel binderfs and symlink /dev/{binder,hwbinder,vndbinder} if absent."""
    binderfs_dir.mkdir(parents=True, exist_ok=True)
    if not is_mountpoint_active(binderfs_dir):
        res = subprocess.run(
            ["mount", "-t", "binder", "binder", str(binderfs_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"failed to mount binderfs at {binderfs_dir}: {res.stderr.strip()}")
    for node in ("binder", "hwbinder", "vndbinder"):
        dst = pathlib.Path("/dev") / node
        src = binderfs_dir / node
        if dst.exists() and not dst.is_symlink():
            continue
        if dst.is_symlink():
            try:
                if pathlib.Path(os.readlink(dst)) == src:
                    continue
            except OSError:
                pass
            dst.unlink()
        os.symlink(str(src), str(dst))


def resolve_system_extents(
    vendor_mod: Any,
    super_dev: pathlib.Path,
    preferred_suffix: str | None,
) -> tuple[str, list[tuple[int, int, int]]]:
    primary_slot = 1 if preferred_suffix == "_b" else 0
    slot_order = [
        (primary_slot, "_b" if primary_slot == 1 else "_a"),
        (1 - primary_slot, "_b" if (1 - primary_slot) == 1 else "_a"),
    ]
    errors: list[str] = []
    for slot_idx, slot_sfx in slot_order:
        try:
            parts = vendor_mod.parse_lp_slot_with_backup(super_dev, slot_idx)
        except (ValueError, OSError) as exc:
            errors.append(f"slot {slot_idx}: {exc}")
            continue
        for cand in (f"system{slot_sfx}", "system"):
            if cand in parts and parts[cand]:
                return cand, parts[cand]
    detail = f" ({'; '.join(errors)})" if errors else ""
    raise RuntimeError(f"no valid populated system logical partition in {super_dev}{detail}")


def _publish_runtime_generation(runtime_dir: pathlib.Path, gen_dir: pathlib.Path) -> pathlib.Path:
    rt_link = runtime_dir / "runtime"
    tmp_link = runtime_dir / f".runtime-link.{os.getpid()}.{time.time_ns()}"
    if rt_link.is_symlink() or rt_link.exists():
        if not _is_owned_runtime_link(rt_link):
            raise RuntimeError(
                f"refusing to replace non-runtime path {rt_link}; check --runtime-dir"
            )
    os.symlink(gen_dir.name, tmp_link)
    try:
        os.replace(tmp_link, rt_link)
    except BaseException:
        try:
            tmp_link.unlink()
        except OSError:
            pass
        raise
    for entry in runtime_dir.iterdir():
        if entry.name != gen_dir.name and _is_owned_generation_dir(entry):
            shutil.rmtree(entry, ignore_errors=True)
    return rt_link


def setup_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    vendor_apex: pathlib.Path = DEFAULT_VENDOR_APEX,
    force: bool = False,
    boot_device: str = "",
) -> pathlib.Path:
    """Prepare /run/headless-camera runtime, binderfs, and in-place RO camera HAL APEX mount."""
    _require_root("setup")
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    _validate_claimable_runtime_dir(runtime_dir)

    if not vendor_apex.is_file():
        raise FileNotFoundError(
            f"camera HAL APEX not found at {vendor_apex}; ensure /vendor is mounted"
        )

    with _runtime_lock(runtime_dir):
        _validate_claimable_runtime_dir(runtime_dir)
        marker = runtime_dir / RUNTIME_MARKER_FILE
        if marker.is_symlink():
            raise RuntimeError(f"refusing to use symlinked runtime marker {marker}")
        if not marker.exists():
            marker.write_text(RUNTIME_MARKER_CONTENT, encoding="utf-8")

        stale_errors = _cleanup_stale_stages(runtime_dir)
        if stale_errors:
            raise RuntimeError(
                f"stale camera runtime stage cleanup failed: {'; '.join(stale_errors)}"
            )

        ensure_binderfs()
        APEX_MOUNTPOINT_IN_NS.mkdir(parents=True, exist_ok=True)
        SYSLIB_MOUNTPOINT_IN_NS.mkdir(parents=True, exist_ok=True)

        apex_dir = runtime_dir / "apex"
        if apex_dir.is_symlink():
            raise RuntimeError(f"refusing to use symlinked APEX path {apex_dir}")
        apex_dir.mkdir(mode=0o755, exist_ok=True)
        data_off, data_sz = find_apex_payload_span(vendor_apex)
        if is_mountpoint_active(apex_dir):
            ok_mnt, reason = verify_apex_loop_mount(apex_dir, vendor_apex, data_off, data_sz)
            if not ok_mnt:
                raise RuntimeError(
                    f"refusing to reuse or unmount unverified mount at {apex_dir}: {reason}"
                )
            if force:
                err = _umount_checked(apex_dir)
                if err:
                    raise RuntimeError(err)
        if not is_mountpoint_active(apex_dir):
            verify_trusted_path(apex_dir, expect_dir=True, strict_ancestors=False)
            _mount_readonly(
                vendor_apex, apex_dir, loop=True, offset=data_off, sizelimit=data_sz
            )
            ok_mnt, reason = verify_apex_loop_mount(apex_dir, vendor_apex, data_off, data_sz)
            if not ok_mnt:
                _umount_checked(apex_dir)
                raise RuntimeError(f"mounted APEX failed provenance verification: {reason}")

        if not force and is_runtime_ready(runtime_dir):
            rt_link = runtime_dir / "runtime"
            if not _is_owned_runtime_link(rt_link):
                raise RuntimeError(f"refusing to reuse unowned runtime link {rt_link}")
            _validate_generation_tree_trusted(runtime_dir / os.readlink(rt_link))
            return runtime_dir

        vendor_mod = _load_vendor_lp_module()
        super_dev = vendor_mod.find_unique_part_block_device("super", boot_device=boot_device)
        if super_dev is None:
            raise RuntimeError("could not find unique 'super' GPT block device")
        preferred_suffix = vendor_mod.read_slot_suffix()
        part_name, extents = resolve_system_extents(vendor_mod, super_dev, preferred_suffix)
        expected_table = vendor_mod.build_dm_table(super_dev, extents)

        dm_name = f"{DM_NAME_PREFIX}{os.getpid()}-{time.time_ns()}"
        dm_dev = pathlib.Path("/dev/mapper") / dm_name
        stage_dir = pathlib.Path(tempfile.mkdtemp(prefix=".stage-", dir=str(runtime_dir)))
        (stage_dir / STAGE_MARKER_FILE).write_text(STAGE_MARKER_CONTENT, encoding="utf-8")
        sys_mnt = stage_dir / "sys"
        apex_mnt = stage_dir / "apex"
        sys_mnt.mkdir(mode=0o755)
        apex_mnt.mkdir(mode=0o755)
        dm_created = False
        sys_mounted = False
        apex_mounted = False
        gen_dir: pathlib.Path | None = None
        primary_exc: BaseException | None = None
        cleanup_errors: list[str] = []

        try:
            dm = subprocess.run(
                ["dmsetup", "create", "--readonly", dm_name],
                input=expected_table,
                text=True,
                capture_output=True,
                check=False,
            )
            if dm.returncode != 0:
                raise RuntimeError(f"dmsetup create --readonly {dm_name} failed: {dm.stderr.strip()}")
            dm_created = True
            (stage_dir / STAGE_DM_NAME_FILE).write_text(dm_name + "\n", encoding="utf-8")

            if not vendor_mod.verify_readonly_dm(dm_name, expected_table):
                raise RuntimeError(f"verification failed for read-only DM mapping {dm_dev}")

            _mount_readonly(dm_dev, sys_mnt, loop=False)
            sys_mounted = True

            rt_apex_candidates = [
                sys_mnt / "system" / "apex" / "com.android.runtime.apex",
                sys_mnt / "apex" / "com.android.runtime.apex",
            ]
            rt_apex = next((p for p in rt_apex_candidates if p.is_file()), None)
            if rt_apex is None:
                raise RuntimeError(f"{part_name} missing com.android.runtime.apex")
            rt_off, rt_sz = find_apex_payload_span(rt_apex)
            _mount_readonly(rt_apex, apex_mnt, loop=True, offset=rt_off, sizelimit=rt_sz)
            apex_mounted = True

            gen_dir = runtime_dir / f".runtime.{os.getpid()}.{time.time_ns()}"
            bionic_dir = gen_dir / "bionic"
            syslib_dir = gen_dir / "syslib64"
            (syslib_dir / "bootstrap").mkdir(parents=True, mode=0o755)
            bionic_dir.mkdir(parents=True, mode=0o755)
            (gen_dir / GEN_MARKER_FILE).write_text(GEN_MARKER_CONTENT, encoding="utf-8")

            for rel_src, dst_name, mode in BIONIC_FILES:
                src = apex_mnt / rel_src
                if not src.is_file():
                    raise RuntimeError(f"runtime APEX missing {rel_src}")
                dst = bionic_dir / dst_name
                shutil.copyfile(src, dst)
                os.chmod(dst, mode)

            sys_lib64_src = sys_mnt / "system" / "lib64"
            for rel in SYSTEM_LIB64_FILES:
                src = sys_lib64_src / rel
                if not src.is_file():
                    raise RuntimeError(f"{part_name} missing system/lib64/{rel}")
                dst = syslib_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
                os.chmod(dst, 0o644)

            _publish_runtime_generation(runtime_dir, gen_dir)
            gen_dir = None
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            if gen_dir is not None and gen_dir.exists():
                shutil.rmtree(gen_dir, ignore_errors=True)
            cleanup_errors = _cleanup_stage_dir(
                stage_dir,
                known_dm_name=dm_name if dm_created else None,
                assume_mounted_apex=apex_mounted,
                assume_mounted_sys=sys_mounted,
            )
            if cleanup_errors and primary_exc is None:
                raise RuntimeError(
                    f"camera runtime stage cleanup failed: {'; '.join(cleanup_errors)}"
                )
            elif cleanup_errors:
                print(
                    f"[headless-camera] warning: stage cleanup errors: {'; '.join(cleanup_errors)}",
                    file=sys.stderr,
                )

    return runtime_dir


def teardown_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    vendor_apex: pathlib.Path = DEFAULT_VENDOR_APEX,
) -> None:
    """Unmount verified APEX and remove verified headless-camera artifacts while preserving .lock."""
    _require_root("teardown")
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    if not runtime_dir.exists():
        return
    verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)
    if not _has_runtime_artifacts(runtime_dir):
        raise RuntimeError(
            f"refusing to tear down non-runtime directory {runtime_dir}; "
            f"no headless-camera marker or verified artifacts found"
        )

    errors: list[str] = []
    with _runtime_lock(runtime_dir):
        # Always acquire the per-runtime usage lock (creating .hw.lock if absent) so
        # teardown can never race a first capture passing runtime verification.
        hw_lock_fd = _acquire_file_lock_nb(
            runtime_dir / HW_LOCK_FILE, label="camera runtime", inheritable=False
        )
        try:
            apex_dir = runtime_dir / "apex"
            if apex_dir.exists() and not apex_dir.is_symlink():
                try:
                    if is_mountpoint_active(apex_dir):
                        if not vendor_apex.is_file():
                            errors.append(
                                f"refusing to unmount {apex_dir}: cannot verify provenance without {vendor_apex}"
                            )
                        else:
                            data_off, data_sz = find_apex_payload_span(vendor_apex)
                            ok_mnt, reason = verify_apex_loop_mount(apex_dir, vendor_apex, data_off, data_sz)
                            if not ok_mnt:
                                errors.append(f"refusing to unmount unverified mount at {apex_dir}: {reason}")
                            else:
                                err = _umount_checked(apex_dir)
                                if err:
                                    errors.append(err)
                    if not errors and not is_mountpoint_active(apex_dir):
                        try:
                            apex_dir.rmdir()
                        except OSError:
                            pass
                except (OSError, RuntimeError) as exc:
                    errors.append(f"cannot verify APEX mount state for {apex_dir}: {exc}")

            errors.extend(_cleanup_stale_stages(runtime_dir))

            marker_entry: pathlib.Path | None = None
            for entry in sorted(runtime_dir.iterdir()):
                if entry.name in (".lock", HW_LOCK_FILE):
                    continue
                if entry.name == RUNTIME_MARKER_FILE and _is_valid_marker(entry, RUNTIME_MARKER_CONTENT):
                    marker_entry = entry
                elif _is_owned_runtime_link(entry):
                    try:
                        entry.unlink()
                    except OSError as exc:
                        errors.append(f"failed to remove link {entry}: {exc}")
                elif _is_owned_generation_dir(entry):
                    try:
                        shutil.rmtree(entry)
                    except OSError as exc:
                        errors.append(f"failed to remove generation {entry}: {exc}")

            # Only drop the ownership marker once all mounts, stages, and generations cleaned up cleanly.
            if marker_entry is not None and not errors:
                try:
                    marker_entry.unlink()
                except OSError as exc:
                    errors.append(f"failed to remove marker {marker_entry}: {exc}")
        finally:
            _release_lock_fds((hw_lock_fd,))

    if errors:
        raise RuntimeError(f"teardown encountered errors: {'; '.join(errors)}")


# ---------------------------------------------------------------------------
# Worker invocation inside private mount namespace (unshare -m)
# ---------------------------------------------------------------------------


def build_worker_command(
    worker_args: list[str],
    *,
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    lib_dir: pathlib.Path = DEFAULT_LIB_DIR,
    skip_cat_types: str = "11",
    prop_env: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Build the `unshare -m` command and environment to run headless-camera-worker."""
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    lib_dir = _resolve_strict_absolute_path(lib_dir)
    rt_dir = runtime_dir / "runtime"
    apex_src = runtime_dir / "apex"
    bionic_dir = rt_dir / "bionic"
    syslib_dir = rt_dir / "syslib64"
    linker = bionic_dir / "linker64"
    worker = lib_dir / "headless-camera-worker"
    usf_shim = lib_dir / "shim" / "usf_spectral_api.so"
    cat_shim = lib_dir / "shim" / "libheadless_catpipe_shim.so"

    ld_path = ":".join(
        [
            str(bionic_dir),
            f"{APEX_MOUNTPOINT_IN_NS}/lib64",
            "/vendor/lib64",
            "/vendor/lib64/hw",
            "/vendor/lib64/egl",
            str(SYSLIB_MOUNTPOINT_IN_NS),
            f"{SYSLIB_MOUNTPOINT_IN_NS}/bootstrap",
        ]
    )

    quoted_worker_cmd = " ".join(shlex.quote(a) for a in [str(linker), str(worker), *worker_args])
    ns_script = "\n".join(
        [
            "set -e",
            "mount --make-rprivate /",
            f"mount --bind {shlex.quote(str(apex_src))} {shlex.quote(str(APEX_MOUNTPOINT_IN_NS))}",
            (
                f"mount --bind {shlex.quote(str(usf_shim))} "
                f"{shlex.quote(str(APEX_MOUNTPOINT_IN_NS / 'lib64' / 'usf_spectral_api.so'))}"
            ),
            f"mount --bind {shlex.quote(str(syslib_dir))} {shlex.quote(str(SYSLIB_MOUNTPOINT_IN_NS))}",
            "cd /",
            (
                f"exec env LD_LIBRARY_PATH={shlex.quote(ld_path)} "
                f"LD_PRELOAD={shlex.quote(str(cat_shim))} "
                f"HEADLESS_CAMERA_SKIP_CAT_TYPES={shlex.quote(skip_cat_types)} "
                f"{quoted_worker_cmd}"
            ),
        ]
    )
    cmd = ["unshare", "-m", "sh", "-c", ns_script]
    env = dict(os.environ)
    env.update(prop_env if prop_env is not None else build_worker_prop_env())
    return cmd, env


def _verify_runtime_and_assets(
    runtime_dir: pathlib.Path,
    lib_dir: pathlib.Path,
    *,
    vendor_apex: pathlib.Path = DEFAULT_VENDOR_APEX,
) -> tuple[pathlib.Path, pathlib.Path]:
    runtime_dir = verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)
    if not _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
        raise RuntimeError(
            f"unverified camera runtime directory {runtime_dir}; run 'sudo headless-camera.py setup' first"
        )

    rt_link = runtime_dir / "runtime"
    if not _is_owned_runtime_link(rt_link):
        raise RuntimeError(
            f"camera runtime link missing or unowned at {rt_link}; run 'sudo headless-camera.py setup' first"
        )
    gen_dir = runtime_dir / os.readlink(rt_link)
    _validate_generation_tree_trusted(gen_dir)

    apex_dir = runtime_dir / "apex"
    if apex_dir.is_symlink() or not apex_dir.is_dir():
        raise RuntimeError(f"invalid APEX mount directory {apex_dir}")
    if not vendor_apex.is_file():
        raise FileNotFoundError(f"camera HAL APEX not found at {vendor_apex}")
    data_off, data_sz = find_apex_payload_span(vendor_apex)
    ok_mnt, reason = verify_apex_loop_mount(apex_dir, vendor_apex, data_off, data_sz)
    if not ok_mnt:
        raise RuntimeError(
            f"camera HAL APEX mount at {apex_dir} failed verification ({reason}); "
            f"run 'sudo headless-camera.py setup' first"
        )

    if not is_binder_ready():
        raise RuntimeError(
            "binderfs not ready (/dev/binder missing); run 'sudo headless-camera.py setup' first"
        )

    lib_dir = verify_trusted_path(lib_dir, expect_dir=True, allow_missing_leaf=False)
    verify_trusted_path(lib_dir / "shim", expect_dir=True, strict_ancestors=False)
    for asset in (
        lib_dir / "headless-camera-worker",
        lib_dir / "shim" / "usf_spectral_api.so",
        lib_dir / "shim" / "libheadless_catpipe_shim.so",
    ):
        if not asset.exists():
            raise FileNotFoundError(f"missing camera runtime asset: {asset}")
        verify_trusted_path(asset, expect_dir=False, strict_ancestors=False)
    return runtime_dir, lib_dir


# ---------------------------------------------------------------------------
# Subcommand implementations
# ---------------------------------------------------------------------------


def collect_status(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    lib_dir: pathlib.Path = DEFAULT_LIB_DIR,
    vendor_apex: pathlib.Path = DEFAULT_VENDOR_APEX,
) -> dict[str, Any]:
    lwis_devs = sorted(p.name for p in pathlib.Path("/dev").glob("lwis-*")) if pathlib.Path("/dev").exists() else []
    try:
        apex_mounted = (runtime_dir / "apex").exists() and is_mountpoint_active(runtime_dir / "apex")
    except OSError:
        apex_mounted = False
    return {
        "runtime_dir": str(runtime_dir),
        "runtime_ready": is_runtime_ready(runtime_dir),
        "apex_mounted": apex_mounted,
        "binder_ready": is_binder_ready(),
        "vendor_apex": str(vendor_apex),
        "vendor_apex_present": vendor_apex.is_file(),
        "lwis_device_count": len(lwis_devs),
        "worker_binary_present": (lib_dir / "headless-camera-worker").is_file(),
        "usf_shim_present": (lib_dir / "shim" / "usf_spectral_api.so").is_file(),
        "catpipe_shim_present": (lib_dir / "shim" / "libheadless_catpipe_shim.so").is_file(),
        "properties": build_worker_prop_env(),
    }


def cmd_setup(args: argparse.Namespace) -> int:
    rt = setup_runtime(args.runtime_dir, force=args.force, boot_device=args.boot_device)
    print(f"headless-camera runtime ready at {rt}")
    return 0


def cmd_teardown(args: argparse.Namespace) -> int:
    teardown_runtime(args.runtime_dir)
    print(f"headless-camera runtime removed from {args.runtime_dir}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    print(json.dumps(collect_status(args.runtime_dir, args.lib_dir), indent=2))
    return 0


def cmd_list_cameras(args: argparse.Namespace) -> int:
    _require_root("list-cameras")
    worker_args = ["--list-cameras"]
    if args.verbose:
        worker_args.append("--verbose")
    lock_fds = _acquire_camera_locks(args.runtime_dir, inheritable=True)
    try:
        runtime_dir, lib_dir = _verify_runtime_and_assets(args.runtime_dir, args.lib_dir)
        cmd, env = build_worker_command(worker_args, runtime_dir=runtime_dir, lib_dir=lib_dir)
        os.execvpe(cmd[0], cmd, env)
    except BaseException:
        _release_lock_fds(lock_fds)
        raise
    return 0


def parse_focus_distance(raw: str) -> float:
    """Parse CLI --focus-distance via Decimal before float conversion to prevent underflow to 0."""
    text = raw.strip()
    if not text or "_" in text:
        raise argparse.ArgumentTypeError(f"invalid focus_distance: {raw!r}")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError(f"invalid focus_distance: {raw!r}") from exc
    if not dec.is_finite() or dec < 0 or dec > Decimal("15"):
        raise argparse.ArgumentTypeError(
            f"focus_distance must be 0 or 0.000001..15.0 diopters, got {raw!r}"
        )
    if dec.is_zero():
        return 0.0
    if dec < Decimal("1e-6"):
        raise argparse.ArgumentTypeError(
            f"positive focus_distance must be >= 0.000001 diopters (use 0 for infinity), got {raw!r}"
        )
    return float(dec)


def validate_exposure_focus_args(
    *,
    night_mode: str = "off",
    max_exposure_ms: int = 200,
    max_iso: int = 4800,
    night_target_luma: int = 75,
    ev_comp: int = 0,
    focus_distance: float | None = None,
) -> list[str]:
    """Validate optional low-light AE and manual focus controls and build worker argv."""
    if night_mode not in ("off", "auto", "on"):
        raise ValueError(f"night_mode must be off, auto, or on, got {night_mode!r}")
    if not (33 <= max_exposure_ms <= 500):
        raise ValueError(f"max_exposure_ms must be 33..500, got {max_exposure_ms}")
    if not (400 <= max_iso <= 10000):
        raise ValueError(f"max_iso must be 400..10000, got {max_iso}")
    if not (20 <= night_target_luma <= 180):
        raise ValueError(f"night_target_luma must be 20..180, got {night_target_luma}")
    if not (-24 <= ev_comp <= 24):
        raise ValueError(f"ev_comp must be -24..24 (1/6 EV steps), got {ev_comp}")
    if focus_distance is not None:
        if not math.isfinite(focus_distance) or not (0.0 <= focus_distance <= 15.0):
            raise ValueError(f"focus_distance must be finite 0.0..15.0 diopters, got {focus_distance}")
        if 0.0 < focus_distance < 1e-6:
            raise ValueError(
                f"positive focus_distance must be >= 0.000001 diopters (use 0 for infinity), got {focus_distance}"
            )

    extra: list[str] = []
    if night_mode != "off":
        extra.extend(["--night-mode", night_mode])
        if max_exposure_ms != 200:
            extra.extend(["--max-exposure-ms", str(max_exposure_ms)])
        if max_iso != 4800:
            extra.extend(["--max-iso", str(max_iso)])
        if night_target_luma != 75:
            extra.extend(["--night-target-luma", str(night_target_luma)])
    if ev_comp != 0:
        extra.extend(["--ev-comp", str(ev_comp)])
    if focus_distance is not None:
        if focus_distance == 0.0:
            fd_str = "0"
        else:
            fd_str = f"{focus_distance:.6f}".rstrip("0").rstrip(".")
        extra.extend(["--focus-distance", fd_str])
    return extra


def _add_exposure_focus_cli_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        "--night-mode",
        choices=("off", "auto", "on"),
        default="off",
        help="Color night-vision slow-shutter AE: off (HAL AE), auto (day/night switch), on (always slow-shutter).",
    )
    sp.add_argument(
        "--max-exposure-ms",
        type=int,
        default=200,
        help="Max shutter duration in ms for night mode 33..500 (default: 200).",
    )
    sp.add_argument(
        "--max-iso",
        type=int,
        default=4800,
        help="Max sensor ISO for night mode 400..10000 (default: 4800).",
    )
    sp.add_argument(
        "--night-target-luma",
        type=int,
        default=75,
        help="Target frame mean luma (0..255) in night mode 20..180 (default: 75).",
    )
    sp.add_argument(
        "--ev-comp",
        type=int,
        default=0,
        help="HAL auto-exposure bias in 1/6 EV steps -24..24 (e.g. 6=+1 EV, default: 0).",
    )
    sp.add_argument(
        "--focus-distance",
        type=parse_focus_distance,
        default=None,
        help="Lock manual focus in diopters 0 or 0.000001..15.0 (0=infinity, 0.2=5m, omits AF hunting on fixed mounts).",
    )


def cmd_stream(args: argparse.Namespace) -> int:
    _require_root("stream")
    _, _, cam_spec = parse_camera_spec(args.camera)
    extra_args = validate_exposure_focus_args(
        night_mode=args.night_mode,
        max_exposure_ms=args.max_exposure_ms,
        max_iso=args.max_iso,
        night_target_luma=args.night_target_luma,
        ev_comp=args.ev_comp,
        focus_distance=args.focus_distance,
    )
    worker_args = [
        "--camera", cam_spec,
        "--width", str(args.width),
        "--height", str(args.height),
        "--fps", str(args.fps),
        "--warmup", str(args.warmup),
        "--frames", str(args.frames),
        *extra_args,
    ]
    if args.verbose:
        worker_args.append("--verbose")
    lock_fds = _acquire_camera_locks(args.runtime_dir, inheritable=True)
    try:
        runtime_dir, lib_dir = _verify_runtime_and_assets(args.runtime_dir, args.lib_dir)
        cmd, env = build_worker_command(
            worker_args,
            runtime_dir=runtime_dir,
            lib_dir=lib_dir,
            skip_cat_types=args.skip_cat_types,
        )
        os.execvpe(cmd[0], cmd, env)
    except BaseException:
        _release_lock_fds(lock_fds)
        raise
    return 0


def cmd_stream_multi(args: argparse.Namespace) -> int:
    _require_root("stream-multi")
    parsed_pairs = [parse_stream_fd_spec(raw) for raw in (args.stream or [])]
    specs = validate_camera_specs([p[0] for p in parsed_pairs])
    fds = [p[1] for p in parsed_pairs]
    if len(set(fds)) != len(fds):
        raise ValueError(f"duplicate output fd in --stream arguments: {fds}")
    # Verify every inherited stream fd is already open before acquiring locks so
    # lock fds can never collide with any caller-specified stream fd.
    if fcntl is not None:
        for fd in fds:
            try:
                fcntl.fcntl(fd, fcntl.F_GETFL)
            except OSError as exc:
                raise RuntimeError(f"stream output fd {fd} is not open: {exc}") from exc

    worker_args: list[str] = []
    for spec, fd in zip(specs, fds):
        worker_args.extend(["--stream", f"{spec}:{fd}"])
    extra_args = validate_exposure_focus_args(
        night_mode=args.night_mode,
        max_exposure_ms=args.max_exposure_ms,
        max_iso=args.max_iso,
        night_target_luma=args.night_target_luma,
        ev_comp=args.ev_comp,
        focus_distance=args.focus_distance,
    )
    worker_args.extend(
        [
            "--width", str(args.width),
            "--height", str(args.height),
            "--fps", str(args.fps),
            "--warmup", str(args.warmup),
            "--frames", str(args.frames),
            *extra_args,
        ]
    )
    if args.verbose:
        worker_args.append("--verbose")
    lock_fds = _acquire_camera_locks(args.runtime_dir, inheritable=True)
    try:
        runtime_dir, lib_dir = _verify_runtime_and_assets(args.runtime_dir, args.lib_dir)
        cmd, env = build_worker_command(
            worker_args,
            runtime_dir=runtime_dir,
            lib_dir=lib_dir,
            skip_cat_types=args.skip_cat_types,
        )
        os.execvpe(cmd[0], cmd, env)
    except BaseException:
        _release_lock_fds(lock_fds)
        raise
    return 0


def build_snapshot_warmup_args(warmup: int | None, night_mode: str) -> list[str]:
    """Build worker warmup argv for snapshot, waiting for night-AE convergence by default."""
    if warmup is not None:
        if not (0 <= warmup <= 240):
            raise ValueError(f"warmup must be 0..240, got {warmup}")
        return ["--warmup", str(warmup)]
    if night_mode != "off":
        return ["--warmup", "20", "--wait-night-converge"]
    return ["--warmup", "20"]


def cmd_snapshot(args: argparse.Namespace) -> int:
    _require_root("snapshot")
    _, _, cam_spec = parse_camera_spec(args.camera)
    out_path = pathlib.Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    extra_args = validate_exposure_focus_args(
        night_mode=args.night_mode,
        max_exposure_ms=args.max_exposure_ms,
        max_iso=args.max_iso,
        night_target_luma=args.night_target_luma,
        ev_comp=args.ev_comp,
        focus_distance=args.focus_distance,
    )
    warmup_args = build_snapshot_warmup_args(args.warmup, args.night_mode)
    worker_args = [
        "--camera", cam_spec,
        "--width", str(args.width),
        "--height", str(args.height),
        "--fps", "15",
        *warmup_args,
        "--frames", "1",
        *extra_args,
    ]
    if args.verbose:
        worker_args.append("--verbose")
    expected_bytes = args.width * args.height * 3 // 2
    with _camera_hw_lock(args.runtime_dir):
        runtime_dir, lib_dir = _verify_runtime_and_assets(args.runtime_dir, args.lib_dir)
        cmd, env = build_worker_command(
            worker_args,
            runtime_dir=runtime_dir,
            lib_dir=lib_dir,
            skip_cat_types=args.skip_cat_types,
        )
        res = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"camera capture failed with exit code {res.returncode}")
    if len(res.stdout) < expected_bytes:
        raise RuntimeError(
            f"short NV12 frame from worker: got {len(res.stdout)} bytes, expected {expected_bytes}"
        )
    frame = res.stdout[:expected_bytes]

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".snap-", suffix=out_path.suffix, dir=str(out_path.parent))
    os.close(tmp_fd)
    tmp_path = pathlib.Path(tmp_name)
    try:
        if out_path.suffix.lower() == ".nv12":
            tmp_path.write_bytes(frame)
        else:
            ffmpeg_bin = shutil.which("ffmpeg")
            if not ffmpeg_bin:
                raise RuntimeError(
                    "ffmpeg is required to encode non-.nv12 snapshots (install ffmpeg or use .nv12)"
                )
            ff = subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-loglevel", "error",
                    "-f", "rawvideo",
                    "-pix_fmt", "nv12",
                    "-s", f"{args.width}x{args.height}",
                    "-i", "pipe:0",
                    "-frames:v", "1",
                    "-q:v", str(args.quality),
                    str(tmp_path),
                ],
                input=frame,
                capture_output=True,
                check=False,
            )
            if ff.returncode != 0:
                raise RuntimeError(f"ffmpeg snapshot encode failed: {ff.stderr.decode(errors='replace').strip()}")
        os.replace(tmp_path, out_path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise

    print(f"Saved {args.width}x{args.height} snapshot from camera {args.camera} -> {out_path}")
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-camera.py",
        description="Pixel 6 / 6 Pro (GS101) bare-metal internal camera capture CLI.",
    )
    p.add_argument(
        "--runtime-dir",
        type=pathlib.Path,
        default=DEFAULT_RUNTIME_DIR,
        help=f"Ephemeral runtime directory (default: {DEFAULT_RUNTIME_DIR})",
    )
    p.add_argument(
        "--lib-dir",
        type=pathlib.Path,
        default=DEFAULT_LIB_DIR,
        help=f"Installed camera worker/shim directory (default: {DEFAULT_LIB_DIR})",
    )

    sub = p.add_subparsers(dest="command", required=True)

    sp_setup = sub.add_parser("setup", help="Extract bionic/system libs and mount camera HAL APEX.")
    sp_setup.add_argument("--force", action="store_true", help="Re-extract runtime and remount APEX.")
    sp_setup.add_argument("--boot-device", default="", help="Override UFS boot device for super discovery.")
    sp_setup.set_defaults(func=cmd_setup)

    sp_td = sub.add_parser("teardown", help="Unmount APEX and clean up runtime directory.")
    sp_td.set_defaults(func=cmd_teardown)

    sp_st = sub.add_parser("status", help="Show camera hardware and runtime readiness JSON.")
    sp_st.set_defaults(func=cmd_status)

    sp_ls = sub.add_parser("list-cameras", help="List available camera IDs and YUV resolutions.")
    sp_ls.add_argument("--verbose", action="store_true", help="Enable HAL stderr logs.")
    sp_ls.set_defaults(func=cmd_list_cameras)

    sp_stream = sub.add_parser("stream", help="Stream packed NV12 frames from one camera to stdout.")
    sp_stream.add_argument("--camera", default="0", help="Camera spec N or N.P (e.g. 0=rear, 1=front, 0.2=wide, 0.3=ultrawide, 0.4=telephoto).")
    sp_stream.add_argument("--width", type=int, default=1280, help="Frame width (default: 1280).")
    sp_stream.add_argument("--height", type=int, default=720, help="Frame height (default: 720).")
    sp_stream.add_argument("--fps", type=int, default=15, help="Target frame rate 1..60 (default: 15).")
    sp_stream.add_argument("--warmup", type=int, default=15, help="Warmup frames before emitting (default: 15).")
    sp_stream.add_argument("--frames", type=int, default=0, help="Frames to emit (0=continuous).")
    sp_stream.add_argument("--skip-cat-types", default="11", help="Comma-separated CatNode IDs to bypass (default: 11=Segmenter).")
    _add_exposure_focus_cli_args(sp_stream)
    sp_stream.add_argument("--verbose", action="store_true", help="Enable HAL stderr logs.")
    sp_stream.set_defaults(func=cmd_stream)

    sp_multi = sub.add_parser(
        "stream-multi",
        help="Stream up to 2 cameras concurrently to inherited pipe fds inside one CameraProvider.",
    )
    sp_multi.add_argument(
        "--stream",
        action="append",
        required=True,
        help="Repeatable '<spec>:<fd>' (e.g. --stream 0.3:3 --stream 0.4:4 or --stream 0:3 --stream 1:4).",
    )
    sp_multi.add_argument("--width", type=int, default=1280, help="Frame width (default: 1280).")
    sp_multi.add_argument("--height", type=int, default=720, help="Frame height (default: 720).")
    sp_multi.add_argument("--fps", type=int, default=15, help="Target frame rate 1..60 (default: 15).")
    sp_multi.add_argument("--warmup", type=int, default=15, help="Warmup frames before emitting (default: 15).")
    sp_multi.add_argument("--frames", type=int, default=0, help="Frames to emit per stream (0=continuous).")
    sp_multi.add_argument("--skip-cat-types", default="11", help="Comma-separated CatNode IDs to bypass (default: 11=Segmenter).")
    _add_exposure_focus_cli_args(sp_multi)
    sp_multi.add_argument("--verbose", action="store_true", help="Enable HAL stderr logs.")
    sp_multi.set_defaults(func=cmd_stream_multi)

    sp_snap = sub.add_parser("snapshot", help="Capture a single frame to .jpg/.png/.nv12.")
    sp_snap.add_argument("-o", "--output", required=True, help="Output file path (.jpg, .png, or .nv12).")
    sp_snap.add_argument("--camera", default="0", help="Camera spec N or N.P (e.g. 0=rear, 1=front, 0.2=wide, 0.3=ultrawide, 0.4=telephoto).")
    sp_snap.add_argument("--width", type=int, default=1280, help="Frame width (default: 1280).")
    sp_snap.add_argument("--height", type=int, default=720, help="Frame height (default: 720).")
    sp_snap.add_argument(
        "--warmup",
        type=int,
        default=None,
        help="Warmup frames before emitting (default: 20, plus night-AE convergence wait when --night-mode is auto/on).",
    )
    sp_snap.add_argument("--quality", type=int, default=3, help="JPEG quality 2..31 for ffmpeg (default: 3).")
    sp_snap.add_argument("--skip-cat-types", default="11", help="Comma-separated CatNode IDs to bypass (default: 11=Segmenter).")
    _add_exposure_focus_cli_args(sp_snap)
    sp_snap.add_argument("--verbose", action="store_true", help="Enable HAL stderr logs.")
    sp_snap.set_defaults(func=cmd_snapshot)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"headless-camera: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
