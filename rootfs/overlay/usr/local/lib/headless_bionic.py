"""Shared zero-blob read-only bionic runtime extractor for headless-phone CLIs.

Extracts Android's read-only `linker64`, `libc.so`, `libm.so`, `libdl.so` (from
`com.android.runtime.apex`) plus the minimal ~490 KiB set of read-only
`/system/lib64/*.so` libraries from the device's own `super` partition
(`system_<slot>`) into an atomically published generation directory under
`/run/headless-bionic`, then immediately tears down all temporary device-mapper
and loop mounts.

Security & mount-safety guarantees (matching camera-ctl):
  - Rejects symlinked or group/world-writable runtime directories and ancestors.
  - Refuses to claim an existing non-empty directory that lacks our exact
    ownership marker (created via `O_CREAT | O_EXCL | O_NOFOLLOW`).
  - Validates the relative `runtime` symlink target, generation marker, and
    every regular file inside the generation tree (no extra/symlink/writable
    entries) before executing `linker64`.
  - Uses reader/writer flock (`LOCK_SH` via `use_runtime()`, `LOCK_EX` in
    `setup_runtime()` / `teardown_runtime()`) so active workers cannot have
    their generation deleted underneath them.
  - Verifies `/proc/mounts` and `umount` return codes before calling
    `dmsetup remove` or `shutil.rmtree` on owned stage directories.

Zero proprietary binaries are redistributed in this repository.

License: AGPL-3.0-only
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from typing import Any, Iterator, TextIO

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]

DEFAULT_RUNTIME_DIR = pathlib.Path("/run/headless-bionic")
DEFAULT_PROC_SYS_ROOT = pathlib.Path("/proc/sys")
DEFAULT_MALI_PATHS: tuple[pathlib.Path, ...] = (
    pathlib.Path("/dev/mali0"),
    pathlib.Path("/vendor/lib64/egl/libGLES_mali.so"),
)

# ARM libGLES_mali.so formats sync timeline names with
# snprintf(buf, 32, "malitl_%d_%p", getpid(), ctx) and fails with
# CL_OUT_OF_HOST_MEMORY (-6) when length > 31. With ARM64 TBI-tagged heap
# pointers ("0xb400...", 18 chars) + "malitl_" + "_" (8 chars), at most a
# 5-digit PID (<= 99999) fits; Android caps kernel.pid_max = 32768.
MALI_MAX_SAFE_PID = 99_999
RECOMMENDED_PID_MAX = 32_768

# GrapheneOS Bionic integrates hardened_malloc, which wraps slabs in PROT_NONE
# guard VMAs (~20k+ VMAs per long-lived worker) and exhausts Linux's default
# 65530 limit (standard AOSP uses Scudo); 1048576 matches GrapheneOS headroom.
MIN_SAFE_MAX_MAP_COUNT = 262_144
RECOMMENDED_MAX_MAP_COUNT = 1_048_576

BIONIC_FILES: tuple[tuple[str, str, int], ...] = (
    ("bin/linker64", "linker64", 0o755),
    ("lib64/bionic/libc.so", "libc.so", 0o644),
    ("lib64/bionic/libm.so", "libm.so", 0o644),
    ("lib64/bionic/libdl.so", "libdl.so", 0o644),
)

# Minimal read-only /system/lib64 libraries (~490 KiB total) covering
# Mali-G78 OpenCL, AoC USF sensors, and Broadcom BCM47765 GNSS (lhd + gpsd).
SYSTEM_LIB64_FILES: tuple[str, ...] = (
    "bootstrap/libdl_android.so",
    "libandroid_net.so",
    "libapexsupport.so",
    "libbinder_ndk.so",
    "liblog.so",
    "libnativewindow.so",
    "libnetd_client.so",
    "libsync.so",
    "libvndksupport.so",
)

BIONIC_FILE_NAMES: frozenset[str] = frozenset(dst for _, dst, _ in BIONIC_FILES)
SYSTEM_LIB64_BASENAMES: frozenset[str] = frozenset(pathlib.Path(rel).name for rel in SYSTEM_LIB64_FILES)

RUNTIME_MARKER_FILE = ".headless-bionic-runtime"
RUNTIME_MARKER_CONTENT = "headless-bionic-runtime-v1\n"
GEN_MARKER_FILE = ".headless-bionic-gen"
GEN_MARKER_CONTENT = "headless-bionic-gen-v1\n"
STAGE_MARKER_FILE = ".headless-bionic-stage"
STAGE_MARKER_CONTENT = "headless-bionic-stage-v1\n"
STAGE_DM_NAME_FILE = ".dm-name"
STAGE_META_FILE = ".stage-meta.json"
DM_NAME_PREFIX = "headless-bio-sys-"

_GEN_DIR_RE = re.compile(r"^\.runtime\.[0-9]+\.[0-9]+$")
_GEN_LINK_RE = re.compile(r"^\.runtime-link\.[0-9]+\.[0-9]+$")
_DM_NAME_RE = re.compile(r"^headless-bio-sys-[0-9]+-[0-9]+$")
_LOOP_DEV_RE = re.compile(r"^/dev/loop([0-9]+)$")
_MAJOR_MINOR_RE = re.compile(r"^[0-9]+:[0-9]+$")
_PROC_MOUNT_OCTAL_RE = re.compile(r"\\([0-7]{3})")


def _load_vendor_lp_module() -> Any:
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "sbin" / "mount-vendor",
        pathlib.Path(__file__).resolve().parent.parent / "bin" / "mount-vendor",
        pathlib.Path("/usr/sbin/mount-vendor"),
        pathlib.Path("/usr/bin/mount-vendor"),
        pathlib.Path("/usr/local/sbin/mount-vendor"),
    ]
    for path in candidates:
        if path.is_file():
            loader = importlib.machinery.SourceFileLoader("headless_mount_vendor", str(path))
            spec = importlib.util.spec_from_file_location("headless_mount_vendor", path, loader=loader)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate mount-vendor for LP super metadata parsing")


def _read_proc_sys_int(path: pathlib.Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        return int(raw.split()[0], 10)
    except ValueError:
        return None


def is_mali_present(
    mali_paths: tuple[pathlib.Path, ...] | list[pathlib.Path] | None = None,
) -> bool:
    """Return True if an ARM Mali GPU device node or vendor libGLES_mali.so is present."""
    paths = DEFAULT_MALI_PATHS if mali_paths is None else mali_paths
    for path in paths:
        try:
            if path.exists():
                return True
        except OSError:
            continue
    return False


def check_android_compat_sysctls(
    *,
    proc_sys_root: pathlib.Path | None = None,
    current_pid: int | None = None,
    mali_present: bool | None = None,
    mali_paths: tuple[pathlib.Path, ...] | list[pathlib.Path] | None = None,
) -> list[str]:
    """Return non-fatal warnings if host sysctls conflict with Android Bionic/Mali blobs."""
    root = DEFAULT_PROC_SYS_ROOT if proc_sys_root is None else proc_sys_root
    if not sys.platform.startswith("linux") and current_pid is None and not root.is_dir():
        return []

    warnings: list[str] = []
    has_mali = is_mali_present(mali_paths) if mali_present is None else bool(mali_present)
    if has_mali:
        pid_max = _read_proc_sys_int(root / "kernel" / "pid_max")
        pid = (
            current_pid
            if current_pid is not None
            else (os.getpid() if (sys.platform.startswith("linux") or root.is_dir()) else None)
        )
        pid_max_too_high = pid_max is not None and pid_max > MALI_MAX_SAFE_PID
        cur_pid_too_high = pid is not None and pid > MALI_MAX_SAFE_PID
        if pid_max_too_high:
            lead = (
                f"kernel.pid_max={pid_max} and current PID={pid} exceed {MALI_MAX_SAFE_PID}"
                if cur_pid_too_high
                else f"kernel.pid_max={pid_max} exceeds {MALI_MAX_SAFE_PID}"
            )
            warnings.append(
                f"{lead}: ARM libGLES_mali.so formats sync timeline names into a 32-byte buffer "
                f"('malitl_%d_%p', 31-char limit with ARM64 TBI pointers) and fails with "
                f"CL_OUT_OF_HOST_MEMORY (-6) once PIDs exceed 5 digits. "
                f"Set 'kernel.pid_max = {RECOMMENDED_PID_MAX}' in /etc/sysctl.d/90-headless-phone.conf "
                f"and run 'sudo /usr/sbin/sysctl --system'."
            )
        elif cur_pid_too_high:
            pid_max_note = f" (kernel.pid_max={pid_max})" if pid_max is not None else ""
            warnings.append(
                f"current PID={pid} exceeds {MALI_MAX_SAFE_PID}{pid_max_note}: ARM libGLES_mali.so "
                f"formats sync timeline names into a 32-byte buffer ('malitl_%d_%p', 31-char limit "
                f"with ARM64 TBI pointers) and fails with CL_OUT_OF_HOST_MEMORY (-6) for 6-digit PIDs. "
                f"Ensure 'kernel.pid_max = {RECOMMENDED_PID_MAX}' is active and re-launch in a fresh process."
            )

    max_map_count = _read_proc_sys_int(root / "vm" / "max_map_count")
    if max_map_count is not None and max_map_count < MIN_SAFE_MAX_MAP_COUNT:
        warnings.append(
            f"vm.max_map_count={max_map_count} is below {MIN_SAFE_MAX_MAP_COUNT}: Bionic "
            f"runtimes using GrapheneOS hardened_malloc wrap slabs in PROT_NONE guard VMAs "
            f"and may hit VMA exhaustion (malloc() -> NULL / SIGABRT) on long-lived workers. "
            f"Set 'vm.max_map_count = {RECOMMENDED_MAX_MAP_COUNT}' in "
            f"/etc/sysctl.d/90-headless-phone.conf and run 'sudo /usr/sbin/sysctl --system'."
        )

    return warnings


def _write_warning_line_unbuffered(target: TextIO, line: str) -> bool:
    """Write one warning line without leaving unflushed bytes in Python's stderr buffer.

    Avoids BrokenPipeError during interpreter shutdown (exit code 120) if stderr
    is connected to a closed pipe.
    """
    fd: int | None = None
    try:
        raw_fd = target.fileno()
        if isinstance(raw_fd, int) and raw_fd >= 0:
            fd = raw_fd
    except (AttributeError, OSError, ValueError):
        fd = None

    if fd is not None:
        try:
            target.flush()
            payload = line.encode("utf-8", errors="replace")
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    return False
                written += n
            return True
        except (OSError, ValueError):
            return False

    try:
        target.write(line)
        target.flush()
        return True
    except (OSError, ValueError):
        return False


def warn_android_compat_sysctls(
    tool_name: str,
    *,
    proc_sys_root: pathlib.Path | None = None,
    current_pid: int | None = None,
    mali_present: bool | None = None,
    mali_paths: tuple[pathlib.Path, ...] | list[pathlib.Path] | None = None,
    stream: TextIO | None = None,
) -> list[str]:
    """Check Android/Mali sysctls and print any warnings to stderr (never stdout)."""
    warnings = check_android_compat_sysctls(
        proc_sys_root=proc_sys_root,
        current_pid=current_pid,
        mali_present=mali_present,
        mali_paths=mali_paths,
    )
    target = sys.stderr if stream is None else stream
    if target is None or not warnings:
        return warnings
    for msg in warnings:
        if not _write_warning_line_unbuffered(target, f"[{tool_name}] WARNING: {msg}\n"):
            break
    return warnings


def require_root(action: str) -> None:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise PermissionError(f"'{action}' requires root privileges; re-run with sudo")


def _trusted_uid() -> int:
    return int(os.geteuid()) if hasattr(os, "geteuid") else 0


def _resolve_strict_absolute_path(path: pathlib.Path) -> pathlib.Path:
    raw = str(path)
    if ".." in pathlib.PurePath(raw).parts:
        raise PermissionError(f"refusing parent traversal ('..') in trusted path {path}")
    if path.is_absolute():
        return pathlib.Path(os.path.normpath(raw))
    return pathlib.Path(os.path.normpath(os.path.join(os.getcwd(), raw)))


def _is_trusted_uid(uid: int, expected_uid: int) -> bool:
    if expected_uid == 0:
        return uid == 0
    return uid in (0, expected_uid)


def _check_stat_trusted(
    st: os.stat_result,
    path: pathlib.Path,
    *,
    expected_uid: int,
    allow_sticky_dir: bool = False,
) -> None:
    if os.name != "posix":
        return
    if not _is_trusted_uid(st.st_uid, expected_uid):
        raise PermissionError(f"untrusted owner uid={st.st_uid} on {path} (expected uid={expected_uid})")
    if (st.st_mode & 0o022) != 0:
        if allow_sticky_dir and stat.S_ISDIR(st.st_mode) and bool(st.st_mode & stat.S_ISVTX):
            return
        raise PermissionError(
            f"untrusted group/world-writable permissions {stat.S_IMODE(st.st_mode):#o} on {path}"
        )


def verify_trusted_path(
    path: pathlib.Path,
    *,
    expect_dir: bool = True,
    allow_missing_leaf: bool = False,
    expected_uid: int | None = None,
    strict_ancestors: bool | None = None,
) -> pathlib.Path:
    abs_path = _resolve_strict_absolute_path(path)
    if os.name != "posix":
        return abs_path
    uid = _trusted_uid() if expected_uid is None else expected_uid
    check_anc = (uid == 0) if strict_ancestors is None else strict_ancestors

    if check_anc:
        for anc in reversed(abs_path.parents):
            st = os.lstat(anc)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise PermissionError(f"untrusted non-directory or symlink ancestor {anc} for {abs_path}")
            _check_stat_trusted(st, anc, expected_uid=uid, allow_sticky_dir=True)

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
    _check_stat_trusted(st_leaf, abs_path, expected_uid=uid)
    return abs_path


def _is_valid_marker(path: pathlib.Path, expected_content: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    if os.name == "posix":
        if not _is_trusted_uid(st.st_uid, _trusted_uid()) or (st.st_mode & 0o022) != 0:
            return False
    try:
        return path.read_text(encoding="utf-8", errors="replace") == expected_content
    except OSError:
        return False


def _write_marker_exclusive(path: pathlib.Path, content: str) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(path), flags, 0o644)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)


def _unescape_mount_path(raw: str) -> str:
    return _PROC_MOUNT_OCTAL_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def is_mountpoint_active(
    target: pathlib.PurePath, proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts")
) -> bool:
    """Return True if `target` or any descendant under `target` is actively mounted."""
    norm = posixpath.normpath(target.as_posix())
    prefix = "/" if norm == "/" else norm + "/"
    text = proc_mounts.read_text(encoding="utf-8", errors="surrogateescape")
    for line in text.split("\n"):
        if not line:
            continue
        parts = line.split(" ")
        if len(parts) < 2:
            continue
        mp = posixpath.normpath(_unescape_mount_path(parts[1]))
        if mp == norm or mp.startswith(prefix):
            return True
    return False


def _write_stage_meta(stage_dir: pathlib.Path, data: dict[str, Any]) -> None:
    meta_path = stage_dir / STAGE_META_FILE
    tmp_path = stage_dir / f".stage-meta.{os.getpid()}.{time.time_ns()}.tmp"
    payload = (json.dumps(data, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        try:
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to stage metadata")
                written += n
        finally:
            os.close(fd)
        os.replace(tmp_path, meta_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_stage_meta(stage_dir: pathlib.Path) -> dict[str, Any]:
    meta_path = stage_dir / STAGE_META_FILE
    try:
        st = os.lstat(meta_path)
    except OSError:
        return {}
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return {}
    if os.name == "posix":
        if not _is_trusted_uid(st.st_uid, _trusted_uid()) or (st.st_mode & 0o022) != 0:
            return {}
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _parse_mountinfo_line(line: str) -> dict[str, Any] | None:
    left, sep, right = line.partition(" - ")
    if not sep:
        return None
    lf = [tok for tok in left.split(" ") if tok]
    rf = [tok for tok in right.split(" ") if tok]
    if len(lf) < 6 or len(rf) < 2:
        return None
    try:
        mount_id = int(lf[0])
    except ValueError:
        return None
    return {
        "mount_id": mount_id,
        "major_minor": lf[2],
        "root": _unescape_mount_path(lf[3]),
        "mount_point": posixpath.normpath(_unescape_mount_path(lf[4])),
        "mount_options": lf[5].split(","),
        "fstype": rf[0],
        "mount_source": _unescape_mount_path(rf[1]),
        "super_options": rf[2].split(",") if len(rf) >= 3 else [],
    }


def get_exact_mountinfo_entries(
    target: pathlib.PurePath,
    *,
    proc_mountinfo: pathlib.Path = pathlib.Path("/proc/self/mountinfo"),
) -> list[dict[str, Any]]:
    """Return all `/proc/self/mountinfo` entries mounted exactly at `target`."""
    norm = posixpath.normpath(target.as_posix())
    text = proc_mountinfo.read_text(encoding="utf-8", errors="surrogateescape")
    entries: list[dict[str, Any]] = []
    for line in text.split("\n"):
        if not line:
            continue
        parsed = _parse_mountinfo_line(line)
        if parsed is not None and parsed["mount_point"] == norm:
            entries.append(parsed)
    return entries


def _read_sysfs_block_attr(sys_dev_block: pathlib.Path, major_minor: str, rel: str) -> str:
    return (sys_dev_block / major_minor / rel).read_text(encoding="utf-8", errors="replace").strip()


def verify_stage_sys_mount(
    sys_mnt: pathlib.Path,
    dm_name: str | None,
    *,
    expected_mount_id: int | None = None,
    proc_mountinfo: pathlib.Path = pathlib.Path("/proc/self/mountinfo"),
    sys_dev_block: pathlib.Path = pathlib.Path("/sys/dev/block"),
) -> tuple[bool, str]:
    """Verify `sys_mnt` is exclusively our read-only DM mount of `dm_name`."""
    if not dm_name or not _DM_NAME_RE.match(dm_name):
        return False, f"missing valid dm_name metadata for {sys_mnt}"
    if not isinstance(expected_mount_id, int) or isinstance(expected_mount_id, bool):
        return False, f"missing recorded mount_id metadata for {sys_mnt}"
    try:
        entries = get_exact_mountinfo_entries(sys_mnt, proc_mountinfo=proc_mountinfo)
    except OSError as exc:
        return False, f"cannot read {proc_mountinfo}: {exc}"
    if not entries:
        return False, f"no mount entry at {sys_mnt}"
    if len(entries) != 1:
        return False, f"multiple stacked mounts ({len(entries)}) at {sys_mnt}"
    ent = entries[0]
    if "ro" not in ent["mount_options"]:
        return False, f"mount at {sys_mnt} is not read-only (opts={ent['mount_options']})"
    if ent["root"] != "/":
        return False, f"mount at {sys_mnt} has non-root subtree {ent['root']!r} (possible bind mount)"
    if ent["mount_id"] != expected_mount_id:
        return False, f"mount_id mismatch at {sys_mnt}: got {ent['mount_id']}, expected {expected_mount_id}"
    maj_min = ent["major_minor"]
    if not _MAJOR_MINOR_RE.match(maj_min):
        return False, f"invalid major:minor {maj_min!r} at {sys_mnt}"
    try:
        actual_dm = _read_sysfs_block_attr(sys_dev_block, maj_min, "dm/name")
    except OSError as exc:
        return False, f"mount at {sys_mnt} ({ent['mount_source']}, {maj_min}) is not a verifiable DM device: {exc}"
    if actual_dm != dm_name:
        return False, f"DM device mismatch at {sys_mnt}: got {actual_dm!r}, expected {dm_name!r}"
    return True, "ok"


def verify_stage_apex_mount(
    apex_mnt: pathlib.Path,
    stage_dir: pathlib.Path,
    meta: dict[str, Any],
    *,
    proc_mountinfo: pathlib.Path = pathlib.Path("/proc/self/mountinfo"),
    sys_dev_block: pathlib.Path = pathlib.Path("/sys/dev/block"),
) -> tuple[bool, str]:
    """Verify `apex_mnt` is exclusively our read-only loop mount of `com.android.runtime.apex`."""
    expected_backing = meta.get("apex_backing")
    expected_offset = meta.get("apex_offset")
    expected_size = meta.get("apex_sizelimit")
    expected_mount_id = meta.get("apex_mount_id")
    if (
        not isinstance(expected_backing, str)
        or not isinstance(expected_offset, int)
        or isinstance(expected_offset, bool)
        or not isinstance(expected_size, int)
        or isinstance(expected_size, bool)
    ):
        return False, f"missing expected APEX loop metadata for {apex_mnt}"
    if not isinstance(expected_mount_id, int) or isinstance(expected_mount_id, bool):
        return False, f"missing recorded mount_id metadata for {apex_mnt}"
    sys_prefix = posixpath.normpath((stage_dir / "sys").as_posix()) + "/"
    norm_expected = posixpath.normpath(expected_backing)
    if not norm_expected.startswith(sys_prefix) or posixpath.basename(norm_expected) != "com.android.runtime.apex":
        return False, f"untrusted APEX backing path {expected_backing!r} for {apex_mnt}"

    try:
        entries = get_exact_mountinfo_entries(apex_mnt, proc_mountinfo=proc_mountinfo)
    except OSError as exc:
        return False, f"cannot read {proc_mountinfo}: {exc}"
    if not entries:
        return False, f"no mount entry at {apex_mnt}"
    if len(entries) != 1:
        return False, f"multiple stacked mounts ({len(entries)}) at {apex_mnt}"
    ent = entries[0]
    if "ro" not in ent["mount_options"]:
        return False, f"mount at {apex_mnt} is not read-only (opts={ent['mount_options']})"
    if ent["root"] != "/":
        return False, f"mount at {apex_mnt} has non-root subtree {ent['root']!r} (possible bind mount)"
    if ent["mount_id"] != expected_mount_id:
        return False, f"mount_id mismatch at {apex_mnt}: got {ent['mount_id']}, expected {expected_mount_id}"
    if not _LOOP_DEV_RE.match(ent["mount_source"]):
        return False, f"mount source {ent['mount_source']!r} at {apex_mnt} is not a loop device"
    maj_min = ent["major_minor"]
    if not _MAJOR_MINOR_RE.match(maj_min):
        return False, f"invalid major:minor {maj_min!r} at {apex_mnt}"
    try:
        got_backing = posixpath.normpath(_read_sysfs_block_attr(sys_dev_block, maj_min, "loop/backing_file"))
        got_off = int(_read_sysfs_block_attr(sys_dev_block, maj_min, "loop/offset"))
        got_sz = int(_read_sysfs_block_attr(sys_dev_block, maj_min, "loop/sizelimit"))
    except (OSError, ValueError) as exc:
        return False, f"cannot verify loop metadata for {maj_min}: {exc}"
    if got_backing != norm_expected:
        return False, f"APEX loop backing_file mismatch: got {got_backing!r}, expected {norm_expected!r}"
    if got_off != expected_offset or got_sz != expected_size:
        return (
            False,
            f"APEX loop span mismatch: got offset={got_off} sizelimit={got_sz}, "
            f"expected offset={expected_offset} sizelimit={expected_size}",
        )
    return True, "ok"


def _umount_checked(
    target: pathlib.Path,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
) -> str | None:
    res = subprocess.run(["umount", str(target)], capture_output=True, text=True, check=False)
    try:
        still_mounted = is_mountpoint_active(target, proc_mounts=proc_mounts)
    except OSError as exc:
        return f"umount {target} verification failed (rc={res.returncode}): {exc}"
    if res.returncode != 0 or still_mounted:
        detail = res.stderr.strip() or (f"rc={res.returncode}" if res.returncode != 0 else "mount still active")
        return f"umount {target} failed: {detail}"
    return None


def _is_owned_generation_dir(entry: pathlib.Path) -> bool:
    if not _GEN_DIR_RE.match(entry.name):
        return False
    try:
        st = os.lstat(entry)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    return _is_valid_marker(entry / GEN_MARKER_FILE, GEN_MARKER_CONTENT)


def _is_owned_stage_dir(entry: pathlib.Path) -> bool:
    if not entry.name.startswith(".stage-"):
        return False
    try:
        st = os.lstat(entry)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    return _is_valid_marker(entry / STAGE_MARKER_FILE, STAGE_MARKER_CONTENT)


def _is_owned_runtime_link(link_path: pathlib.Path) -> bool:
    if link_path.name != "runtime" and not _GEN_LINK_RE.match(link_path.name):
        return False
    try:
        st = os.lstat(link_path)
    except OSError:
        return False
    if not stat.S_ISLNK(st.st_mode):
        return False
    if os.name == "posix" and not _is_trusted_uid(st.st_uid, _trusted_uid()):
        return False
    try:
        target = os.readlink(link_path)
    except OSError:
        return False
    if "/" in target or "\\" in target or not _GEN_DIR_RE.match(target):
        return False
    return True


def _validate_generation_tree_trusted(gen_dir: pathlib.Path) -> None:
    """Strictly verify a published generation directory contains ONLY trusted expected files."""
    verify_trusted_path(gen_dir, expect_dir=True, strict_ancestors=False)
    if not _is_valid_marker(gen_dir / GEN_MARKER_FILE, GEN_MARKER_CONTENT):
        raise RuntimeError(f"missing or invalid generation marker in {gen_dir}")

    top_entries = {e.name for e in gen_dir.iterdir()}
    expected_top = {GEN_MARKER_FILE, "bionic", "syslib64"}
    if top_entries != expected_top:
        raise RuntimeError(f"unexpected entries in generation dir {gen_dir}: {sorted(top_entries)}")

    bionic_dir = verify_trusted_path(gen_dir / "bionic", expect_dir=True, strict_ancestors=False)
    bionic_entries = {e.name for e in bionic_dir.iterdir()}
    if bionic_entries != BIONIC_FILE_NAMES:
        raise RuntimeError(f"unexpected bionic files in {bionic_dir}: {sorted(bionic_entries)}")
    for fname in BIONIC_FILE_NAMES:
        verify_trusted_path(bionic_dir / fname, expect_dir=False, strict_ancestors=False)

    syslib_dir = verify_trusted_path(gen_dir / "syslib64", expect_dir=True, strict_ancestors=False)
    syslib_entries = {e.name for e in syslib_dir.iterdir()}
    if syslib_entries != SYSTEM_LIB64_BASENAMES:
        raise RuntimeError(f"unexpected syslib64 files in {syslib_dir}: {sorted(syslib_entries)}")
    for fname in SYSTEM_LIB64_BASENAMES:
        verify_trusted_path(syslib_dir / fname, expect_dir=False, strict_ancestors=False)


def _validate_claimable_runtime_dir(runtime_dir: pathlib.Path) -> None:
    """Ensure `runtime_dir` is either already owned by us or completely empty (except .lock)."""
    marker = runtime_dir / RUNTIME_MARKER_FILE
    if marker.exists() or marker.is_symlink():
        if not _is_valid_marker(marker, RUNTIME_MARKER_CONTENT):
            raise RuntimeError(f"refusing to claim directory {runtime_dir} with invalid/symlinked marker")
        return
    unexpected = [e.name for e in runtime_dir.iterdir() if e.name != ".lock"]
    if unexpected:
        raise RuntimeError(
            f"refusing to claim non-empty unowned directory {runtime_dir} (found: {', '.join(sorted(unexpected)[:5])})"
        )
    _write_marker_exclusive(marker, RUNTIME_MARKER_CONTENT)


def _dm_exists(dm_name: str) -> bool:
    return (pathlib.Path("/dev/mapper") / dm_name).exists()


def _cleanup_stage_dir(
    stage_dir: pathlib.Path,
    *,
    known_dm_name: str | None = None,
    assume_mounted_apex: bool = False,
    assume_mounted_sys: bool = False,
    stage_meta: dict[str, Any] | None = None,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
    proc_mountinfo: pathlib.Path = pathlib.Path("/proc/self/mountinfo"),
    sys_dev_block: pathlib.Path = pathlib.Path("/sys/dev/block"),
) -> list[str]:
    """Mount-aware cleanup for an owned stage dir; verifies mount identity before unmounting."""
    errors: list[str] = []
    if stage_dir.is_symlink() or not stage_dir.is_dir():
        return errors

    meta = dict(stage_meta) if stage_meta is not None else _read_stage_meta(stage_dir)
    dm_name = known_dm_name
    if dm_name is None:
        meta_dm = meta.get("dm_name")
        if isinstance(meta_dm, str) and _DM_NAME_RE.match(meta_dm):
            dm_name = meta_dm
    dm_meta = stage_dir / STAGE_DM_NAME_FILE
    if dm_name is None and dm_meta.is_file() and not dm_meta.is_symlink():
        try:
            cand = dm_meta.read_text(encoding="utf-8", errors="replace").strip()
            if _DM_NAME_RE.match(cand):
                dm_name = cand
        except OSError:
            pass

    apex_mnt = stage_dir / "apex"
    sys_mnt = stage_dir / "sys"
    mount_state_verified = True

    def _check_mounted(p: pathlib.Path, assumed: bool) -> bool:
        nonlocal mount_state_verified
        if assumed:
            return True
        if not p.exists():
            return False
        try:
            return is_mountpoint_active(p, proc_mounts=proc_mounts)
        except OSError as exc:
            errors.append(f"cannot verify mount state for {p}: {exc}")
            mount_state_verified = False
            return True

    apex_mounted = _check_mounted(apex_mnt, assume_mounted_apex)
    if apex_mounted and mount_state_verified:
        ok, reason = verify_stage_apex_mount(
            apex_mnt,
            stage_dir,
            meta,
            proc_mountinfo=proc_mountinfo,
            sys_dev_block=sys_dev_block,
        )
        if not ok:
            errors.append(f"refusing to unmount unverified mount at {apex_mnt}: {reason}")
        else:
            err = _umount_checked(apex_mnt, proc_mounts=proc_mounts)
            if err:
                errors.append(err)
            else:
                apex_mounted = False

    sys_mounted = _check_mounted(sys_mnt, assume_mounted_sys)
    if sys_mounted and mount_state_verified:
        expected_sys_id = meta.get("sys_mount_id") if isinstance(meta.get("sys_mount_id"), int) else None
        ok, reason = verify_stage_sys_mount(
            sys_mnt,
            dm_name,
            expected_mount_id=expected_sys_id,
            proc_mountinfo=proc_mountinfo,
            sys_dev_block=sys_dev_block,
        )
        if not ok:
            errors.append(f"refusing to unmount unverified mount at {sys_mnt}: {reason}")
        else:
            err = _umount_checked(sys_mnt, proc_mounts=proc_mounts)
            if err:
                errors.append(err)
            else:
                sys_mounted = False

    stage_has_mounts = apex_mounted or sys_mounted or not mount_state_verified
    if not stage_has_mounts:
        try:
            if is_mountpoint_active(stage_dir, proc_mounts=proc_mounts):
                stage_has_mounts = True
        except OSError as exc:
            errors.append(f"cannot verify mount state under {stage_dir}: {exc}")
            stage_has_mounts = True
            mount_state_verified = False

    dm_removed = True
    if dm_name and _DM_NAME_RE.match(dm_name):
        if stage_has_mounts:
            errors.append(f"skipping dmsetup remove {dm_name}: {stage_dir} still has active/unverifiable mounts")
            dm_removed = False
        elif known_dm_name is not None or _dm_exists(dm_name):
            rm = subprocess.run(["dmsetup", "remove", dm_name], capture_output=True, text=True, check=False)
            if rm.returncode != 0:
                errors.append(f"dmsetup remove {dm_name} failed: {rm.stderr.strip()}")
                dm_removed = False

    if not stage_has_mounts and dm_removed and mount_state_verified:
        try:
            if is_mountpoint_active(stage_dir, proc_mounts=proc_mounts):
                errors.append(f"preserving {stage_dir}: active mount detected before rmtree")
            else:
                shutil.rmtree(stage_dir, ignore_errors=False)
        except OSError as exc:
            errors.append(f"failed removing {stage_dir}: {exc}")
    else:
        errors.append(f"preserving {stage_dir} while mounts or DM mapping remain active")
    return errors


def _cleanup_stale_stages(runtime_dir: pathlib.Path) -> list[str]:
    errors: list[str] = []
    for entry in sorted(runtime_dir.iterdir()):
        if _is_owned_stage_dir(entry):
            errors.extend(_cleanup_stage_dir(entry))
    return errors


@contextlib.contextmanager
def _runtime_lock(runtime_dir: pathlib.Path, *, exclusive: bool = True, create: bool = True) -> Iterator[None]:
    runtime_dir = verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=create)
    if create:
        if not runtime_dir.exists():
            runtime_dir.mkdir(mode=0o755, parents=False, exist_ok=True)
            if os.name == "posix":
                os.chmod(runtime_dir, 0o755)
        else:
            # Refuse even creating .lock inside a non-empty unowned directory
            marker = runtime_dir / RUNTIME_MARKER_FILE
            if not _is_valid_marker(marker, RUNTIME_MARKER_CONTENT):
                unexpected = [e.name for e in runtime_dir.iterdir() if e.name != ".lock"]
                if unexpected:
                    raise RuntimeError(
                        f"refusing to claim non-empty unowned directory {runtime_dir} "
                        f"(found: {', '.join(sorted(unexpected)[:5])})"
                    )
    verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)

    lock_path = runtime_dir / ".lock"
    base_flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if create and exclusive:
        flags = os.O_CREAT | os.O_RDWR | base_flags
        fd = os.open(str(lock_path), flags, 0o644)
    elif exclusive:
        if not _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
            raise RuntimeError(f"refusing to lock unowned directory {runtime_dir}")
        flags = os.O_RDWR | base_flags
        fd = os.open(str(lock_path), flags)
    else:
        flags = os.O_RDONLY | base_flags
        fd = os.open(str(lock_path), flags)
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"refusing non-regular lock file {lock_path}")
        _check_stat_trusted(st, lock_path, expected_uid=_trusted_uid())
        if create and exclusive and os.name == "posix" and stat.S_IMODE(st.st_mode) != 0o644:
            os.fchmod(fd, 0o644)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            locked = True
        yield
    finally:
        if fcntl is not None and locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def find_apex_payload_span(apex_path: pathlib.Path) -> tuple[int, int]:
    """Return (data_offset, data_size) of uncompressed apex_payload.img inside an APEX ZIP."""
    with zipfile.ZipFile(apex_path, "r") as zf:
        info = zf.getinfo("apex_payload.img")
        if info.compress_type != zipfile.ZIP_STORED:
            raise RuntimeError(f"{apex_path} apex_payload.img is compressed (expected ZIP_STORED)")
        with apex_path.open("rb") as f:
            f.seek(info.header_offset)
            hdr = f.read(30)
            if len(hdr) != 30 or hdr[:4] != b"PK\x03\x04":
                raise RuntimeError(f"{apex_path} invalid local ZIP header for apex_payload.img")
            fname_len = int.from_bytes(hdr[26:28], "little")
            extra_len = int.from_bytes(hdr[28:30], "little")
            data_offset = info.header_offset + 30 + fname_len + extra_len
            return data_offset, info.file_size


def resolve_system_candidates(
    vendor_mod: Any, super_dev: pathlib.Path, preferred_suffix: str | None
) -> list[tuple[int, str, list[tuple[int, int, int]]]]:
    """Find populated `system_<slot>` LP candidates in `super` in slot-preference order."""
    primary_slot = 1 if preferred_suffix == "_b" else 0
    candidates: list[tuple[int, str, list[tuple[int, int, int]]]] = []
    for slot_idx in (primary_slot, 1 - primary_slot):
        sfx = "_b" if slot_idx == 1 else "_a"
        try:
            parts = vendor_mod.parse_lp_slot_with_backup(super_dev, slot_idx)
        except (ValueError, OSError):
            continue
        for cand in (f"system{sfx}", "system"):
            exts = parts.get(cand)
            if exts:
                candidates.append((slot_idx, cand, exts))
                break
    if not candidates:
        raise RuntimeError("no populated system_a/system_b logical partition found in super")
    return candidates


def resolve_system_extents(
    vendor_mod: Any, super_dev: pathlib.Path, preferred_suffix: str | None
) -> tuple[str, list[tuple[int, int, int]]]:
    """Find populated `system_<slot>` LP extents in `super`, falling back across A/B slots."""
    _, part_name, exts = resolve_system_candidates(vendor_mod, super_dev, preferred_suffix)[0]
    return part_name, exts


def _mount_ro(src: pathlib.Path, dst: pathlib.Path, *, loop: bool = False, offset: int = 0, sizelimit: int = 0) -> None:
    opts = ["ro", "noload"] if not loop else ["ro", "loop", f"offset={offset}", f"sizelimit={sizelimit}"]
    res = subprocess.run(["mount", "-o", ",".join(opts), str(src), str(dst)], capture_output=True, text=True, check=False)
    if res.returncode != 0 and not loop:
        res = subprocess.run(["mount", "-o", "ro", str(src), str(dst)], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"mount {src} -> {dst} failed: {res.stderr.strip()}")


def _verify_ready_unlocked(runtime_dir: pathlib.Path) -> pathlib.Path:
    """Validate runtime_dir, ownership marker, relative runtime link, and generation files."""
    runtime_dir = verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)
    if not _is_valid_marker(runtime_dir / RUNTIME_MARKER_FILE, RUNTIME_MARKER_CONTENT):
        raise RuntimeError(f"unverified bionic runtime directory {runtime_dir}")
    rt_link = runtime_dir / "runtime"
    if not _is_owned_runtime_link(rt_link):
        raise RuntimeError(f"missing or unowned runtime link {rt_link}")
    gen_dir = runtime_dir / os.readlink(rt_link)
    _validate_generation_tree_trusted(gen_dir)
    return gen_dir


def is_runtime_ready(runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR) -> bool:
    """Return True only if `runtime_dir` and its active generation pass strict trust checks."""
    try:
        _verify_ready_unlocked(runtime_dir)
        return True
    except (OSError, RuntimeError, PermissionError):
        return False


def runtime_paths(runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR) -> dict[str, pathlib.Path]:
    rt = _resolve_strict_absolute_path(runtime_dir) / "runtime"
    return {
        "runtime_dir": _resolve_strict_absolute_path(runtime_dir),
        "bionic_dir": rt / "bionic",
        "syslib_dir": rt / "syslib64",
        "linker": rt / "bionic" / "linker64",
    }


def _paths_for_generation(runtime_dir: pathlib.Path, gen_dir: pathlib.Path) -> dict[str, pathlib.Path]:
    return {
        "runtime_dir": runtime_dir,
        "generation_dir": gen_dir,
        "bionic_dir": gen_dir / "bionic",
        "syslib_dir": gen_dir / "syslib64",
        "linker": gen_dir / "bionic" / "linker64",
    }


def build_ld_library_path(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    extra_prepend: list[str] | None = None,
    extra_append: list[str] | None = None,
    *,
    paths: dict[str, pathlib.Path] | None = None,
) -> str:
    p = paths if paths is not None else runtime_paths(runtime_dir)
    entries: list[str] = []
    if extra_prepend:
        entries.extend(extra_prepend)
    entries.extend(
        [
            str(p["bionic_dir"]),
            str(p["syslib_dir"]),
            "/vendor/lib64",
            "/vendor/lib64/hw",
            "/vendor/lib64/egl",
        ]
    )
    if extra_append:
        entries.extend(extra_append)
    return ":".join(entries)


@contextlib.contextmanager
def use_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    auto_setup: bool = True,
) -> Iterator[dict[str, pathlib.Path]]:
    """Hold a shared reader lock on a verified bionic generation for the duration of worker execution.

    Prevents concurrent `setup --force` or `teardown` from deleting the generation
    while a worker is launching or lazily loading shared libraries from it.
    """
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    if auto_setup and not is_runtime_ready(runtime_dir):
        setup_runtime(runtime_dir)
    with _runtime_lock(runtime_dir, exclusive=False, create=False):
        gen_dir = _verify_ready_unlocked(runtime_dir)
        yield _paths_for_generation(runtime_dir, gen_dir)


def _prune_old_generations(
    runtime_dir: pathlib.Path,
    *,
    keep_gen_dir: pathlib.Path,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
) -> None:
    """Best-effort pruning of verified older generations; never raises or touches `keep_gen_dir`."""
    try:
        entries = list(runtime_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry == keep_gen_dir or not _is_owned_generation_dir(entry):
            continue
        try:
            if not is_mountpoint_active(entry, proc_mounts=proc_mounts):
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def setup_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    force: bool = False,
    boot_device: str = "",
) -> dict[str, str]:
    """Extract read-only bionic + minimal /system/lib64 files from `super` into `runtime_dir`."""
    require_root("setup")
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    with _runtime_lock(runtime_dir, exclusive=True, create=True):
        _validate_claimable_runtime_dir(runtime_dir)
        stale_errors = _cleanup_stale_stages(runtime_dir)
        if stale_errors:
            raise RuntimeError(f"failed cleaning stale stages: {'; '.join(stale_errors)}")

        if not force and is_runtime_ready(runtime_dir):
            gen_dir = _verify_ready_unlocked(runtime_dir)
            p = _paths_for_generation(runtime_dir, gen_dir)
            return {
                "status": "ok",
                "cached": "true",
                "runtime_dir": str(runtime_dir),
                "linker": str(p["linker"]),
                "syslib_dir": str(p["syslib_dir"]),
            }

        vendor_mod = _load_vendor_lp_module()
        super_dev = vendor_mod.find_unique_part_block_device("super", boot_device=boot_device)
        if super_dev is None:
            raise RuntimeError("could not locate unique 'super' block device")
        preferred_suffix = vendor_mod.read_slot_suffix()
        primary_slot = 1 if preferred_suffix == "_b" else 0
        candidates = resolve_system_candidates(vendor_mod, super_dev, preferred_suffix)

        dm_name = f"{DM_NAME_PREFIX}{os.getpid()}-{time.time_ns()}"
        stage_dir = pathlib.Path(tempfile.mkdtemp(prefix=".stage-", dir=str(runtime_dir)))
        _write_marker_exclusive(stage_dir / STAGE_MARKER_FILE, STAGE_MARKER_CONTENT)
        sys_mnt = stage_dir / "sys"
        apex_mnt = stage_dir / "apex"
        sys_mnt.mkdir(mode=0o755)
        apex_mnt.mkdir(mode=0o755)

        dm_created = False
        sys_mounted = False
        apex_mounted = False
        published = False
        stage_meta: dict[str, Any] = {}
        gen_dir: pathlib.Path | None = None
        primary_exc: BaseException | None = None
        cleanup_errors: list[str] = []

        try:
            part_name = ""
            for pos, (chosen_slot, cand_name, exts) in enumerate(candidates):
                if pos > 0:
                    dm_name = f"{DM_NAME_PREFIX}{os.getpid()}-{time.time_ns()}"
                dm_dev = pathlib.Path("/dev/mapper") / dm_name
                expected_table = vendor_mod.build_dm_table(super_dev, exts)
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
                stage_meta["dm_name"] = dm_name
                (stage_dir / STAGE_DM_NAME_FILE).write_text(dm_name + "\n", encoding="utf-8")
                _write_stage_meta(stage_dir, stage_meta)
                if not vendor_mod.verify_readonly_dm(dm_name, expected_table):
                    raise RuntimeError(f"read-only DM verification failed for {dm_dev}")

                try:
                    _mount_ro(dm_dev, sys_mnt, loop=False)
                except RuntimeError as exc:
                    if pos + 1 < len(candidates):
                        rm = subprocess.run(
                            ["dmsetup", "remove", dm_name],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if rm.returncode != 0:
                            raise RuntimeError(
                                f"{exc}; failed to remove DM {dm_name} before trying next system candidate: "
                                f"{rm.stderr.strip() or f'rc={rm.returncode}'}"
                            ) from exc
                        dm_created = False
                        stage_meta.pop("dm_name", None)
                        (stage_dir / STAGE_DM_NAME_FILE).unlink(missing_ok=True)
                        _write_stage_meta(stage_dir, stage_meta)
                        print(
                            f"[headless-bionic] WARN: slot {chosen_slot} {cand_name} mount failed ({exc}); "
                            "trying next system candidate",
                            file=sys.stderr,
                        )
                        continue
                    raise

                sys_mounted = True
                part_name = cand_name
                if chosen_slot != primary_slot:
                    print(
                        f"[headless-bionic] note: active slot {primary_slot} has no usable system "
                        f"partition; falling back to metadata slot {chosen_slot} ({cand_name})",
                        file=sys.stderr,
                    )
                break
            sys_entries = get_exact_mountinfo_entries(sys_mnt)
            if len(sys_entries) != 1:
                raise RuntimeError(f"expected single mount at {sys_mnt}, found {len(sys_entries)}")
            stage_meta["sys_mount_id"] = sys_entries[0]["mount_id"]
            _write_stage_meta(stage_dir, stage_meta)
            ok_sys, reason_sys = verify_stage_sys_mount(
                sys_mnt, dm_name, expected_mount_id=stage_meta["sys_mount_id"]
            )
            if not ok_sys:
                raise RuntimeError(f"system mount verification failed: {reason_sys}")

            rt_apex = next(
                (
                    cand
                    for cand in (
                        sys_mnt / "system" / "apex" / "com.android.runtime.apex",
                        sys_mnt / "apex" / "com.android.runtime.apex",
                    )
                    if cand.is_file()
                ),
                None,
            )
            if rt_apex is None:
                raise RuntimeError(f"{part_name} missing com.android.runtime.apex")

            rt_off, rt_sz = find_apex_payload_span(rt_apex)
            stage_meta["apex_backing"] = posixpath.normpath(rt_apex.as_posix())
            stage_meta["apex_offset"] = rt_off
            stage_meta["apex_sizelimit"] = rt_sz
            _write_stage_meta(stage_dir, stage_meta)
            _mount_ro(rt_apex, apex_mnt, loop=True, offset=rt_off, sizelimit=rt_sz)
            apex_mounted = True
            apex_entries = get_exact_mountinfo_entries(apex_mnt)
            if len(apex_entries) != 1:
                raise RuntimeError(f"expected single mount at {apex_mnt}, found {len(apex_entries)}")
            stage_meta["apex_mount_id"] = apex_entries[0]["mount_id"]
            _write_stage_meta(stage_dir, stage_meta)
            ok_apex, reason_apex = verify_stage_apex_mount(apex_mnt, stage_dir, stage_meta)
            if not ok_apex:
                raise RuntimeError(f"APEX loop mount verification failed: {reason_apex}")

            gen_dir = runtime_dir / f".runtime.{os.getpid()}.{time.time_ns()}"
            bionic_dir = gen_dir / "bionic"
            syslib_dir = gen_dir / "syslib64"
            gen_dir.mkdir(mode=0o755)
            os.chmod(gen_dir, 0o755)
            bionic_dir.mkdir(mode=0o755)
            os.chmod(bionic_dir, 0o755)
            syslib_dir.mkdir(mode=0o755)
            os.chmod(syslib_dir, 0o755)
            _write_marker_exclusive(gen_dir / GEN_MARKER_FILE, GEN_MARKER_CONTENT)

            for rel_src, dst_name, mode in BIONIC_FILES:
                src = apex_mnt / rel_src
                if not src.is_file():
                    raise RuntimeError(f"com.android.runtime.apex missing {rel_src}")
                dst = bionic_dir / dst_name
                shutil.copyfile(src, dst)
                os.chmod(dst, mode)

            sys_lib64_src = sys_mnt / "system" / "lib64"
            for rel in SYSTEM_LIB64_FILES:
                src = sys_lib64_src / rel
                if not src.is_file():
                    raise RuntimeError(f"{part_name} missing system/lib64/{rel}")
                dst = syslib_dir / pathlib.Path(rel).name
                shutil.copyfile(src, dst)
                os.chmod(dst, 0o644)

            _validate_generation_tree_trusted(gen_dir)

            # Refuse overwriting a non-owned live or dangling runtime symlink
            rt_link = runtime_dir / "runtime"
            if (rt_link.exists() or rt_link.is_symlink()) and not _is_owned_runtime_link(rt_link):
                raise RuntimeError(f"refusing to overwrite unowned runtime entry {rt_link}")

            tmp_link = runtime_dir / f".runtime-link.{os.getpid()}.{time.time_ns()}"
            os.symlink(gen_dir.name, tmp_link)
            try:
                os.replace(tmp_link, rt_link)
                published = True
            except BaseException:
                tmp_link.unlink(missing_ok=True)
                raise

            # Best-effort pruning of verified, marked older generations after publication commit.
            # Never roll back `gen_dir` if pruning fails.
            _prune_old_generations(runtime_dir, keep_gen_dir=gen_dir)
        except BaseException as exc:
            primary_exc = exc
            if not published and gen_dir is not None and gen_dir.exists() and _is_owned_generation_dir(gen_dir):
                shutil.rmtree(gen_dir, ignore_errors=True)
            raise
        finally:
            cleanup_errors = _cleanup_stage_dir(
                stage_dir,
                known_dm_name=dm_name if dm_created else None,
                assume_mounted_apex=apex_mounted,
                assume_mounted_sys=sys_mounted,
                stage_meta=stage_meta,
            )
            if cleanup_errors and primary_exc is None:
                raise RuntimeError(f"stage cleanup failed: {'; '.join(cleanup_errors)}")

        p = _paths_for_generation(runtime_dir, gen_dir)
        return {
            "status": "ok",
            "cached": "false",
            "source_partition": part_name,
            "runtime_dir": str(runtime_dir),
            "linker": str(p["linker"]),
            "syslib_dir": str(p["syslib_dir"]),
        }


def teardown_runtime(runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR) -> None:
    """Remove only owned ephemeral bionic runtime artifacts under `runtime_dir`."""
    require_root("teardown")
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    if not runtime_dir.exists() and not runtime_dir.is_symlink():
        return
    with _runtime_lock(runtime_dir, exclusive=True, create=False):
        marker = runtime_dir / RUNTIME_MARKER_FILE
        if not _is_valid_marker(marker, RUNTIME_MARKER_CONTENT):
            raise RuntimeError(f"refusing to tear down unowned directory {runtime_dir}")

        errors: list[str] = []
        errors.extend(_cleanup_stale_stages(runtime_dir))

        for entry in sorted(runtime_dir.iterdir()):
            if entry.name in (".lock", RUNTIME_MARKER_FILE):
                continue
            if _is_owned_runtime_link(entry):
                try:
                    entry.unlink()
                except OSError as exc:
                    errors.append(f"failed removing link {entry}: {exc}")
            elif _is_owned_generation_dir(entry):
                try:
                    if is_mountpoint_active(entry):
                        errors.append(f"refusing to delete mounted generation {entry}")
                    else:
                        shutil.rmtree(entry)
                except OSError as exc:
                    errors.append(f"failed removing generation {entry}: {exc}")

        if not errors:
            try:
                marker.unlink()
            except OSError as exc:
                errors.append(f"failed removing marker {marker}: {exc}")

        if errors:
            raise RuntimeError(f"teardown encountered errors: {'; '.join(errors)}")
