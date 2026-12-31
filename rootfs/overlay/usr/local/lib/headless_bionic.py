"""Shared zero-blob read-only bionic runtime extractor for headless-phone CLIs.

Extracts Android's read-only `linker64`, `libc.so`, `libm.so`, `libdl.so` (from
`com.android.runtime.apex`) plus an optional profile-configured set of read-only
`/system/lib64/*.so` libraries from the device's own `super` partition
(`system_<slot>`) into an atomically published generation directory under
`/run/headless-bionic` (or a CLI-specific runtime profile such as `tpu-ctl` or
`camera-ctl`), then immediately tears down all temporary device-mapper and loop
mounts.

Security & mount-safety guarantees:
  - Rejects symlinked or group/world-writable runtime directories and ancestors,
    and uses `O_DIRECTORY | O_NOFOLLOW` + `fstat`/`fchmod` to prevent chmod symlink races.
  - Refuses to claim an existing non-empty directory that lacks our exact
    ownership marker (created via `O_CREAT | O_EXCL | O_NOFOLLOW`).
  - Validates the relative runtime symlink target, generation marker, and every
    regular file inside the generation tree (no extra/symlink/writable entries)
    before executing `linker64`.
  - Uses reader/writer flock (`LOCK_SH` via `use_runtime()`, `LOCK_EX` in
    `setup_runtime()` / `teardown_runtime()`) so active workers cannot have
    their generation deleted underneath them, with TOCTOU-safe retry on
    `auto_setup=True`.
  - Verifies `/proc/self/mountinfo` (`mount_id`, `ro`, `root == "/"`, DM name /
    loop backing file + offset + sizelimit) and `umount` return codes before
    calling `dmsetup remove` or `shutil.rmtree` on owned stage directories.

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
from typing import Any, Iterator, Sequence, TextIO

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
STAGE_META_FILE = ".stage-meta.json"
DM_NAME_PREFIX = "headless-bio-sys-"

_LOOP_DEV_RE = re.compile(r"^/dev/loop([0-9]+)$")
_MAJOR_MINOR_RE = re.compile(r"^[0-9]+:[0-9]+$")
_PROC_MOUNT_OCTAL_RE = re.compile(r"\\([0-7]{3})")


class RuntimeProfile:
    """Immutable profile describing markers, layout, DM prefix, and `/system/lib64` files."""

    __slots__ = (
        "name",
        "runtime_marker_file",
        "runtime_marker_content",
        "gen_marker_file",
        "gen_marker_content",
        "stage_marker_file",
        "stage_marker_content",
        "dm_name_prefix",
        "link_name",
        "gen_dir_prefix",
        "gen_link_prefix",
        "bionic_subdir",
        "system_lib64_files",
        "optional_system_lib64_files",
        "preserve_syslib_subdirs",
        "allowed_extra_entries",
        "allow_legacy_unmarked_gens",
        "gen_dir_re",
        "gen_link_re",
        "dm_name_re",
    )

    def __init__(
        self,
        *,
        name: str = "headless-bionic",
        runtime_marker_file: str = RUNTIME_MARKER_FILE,
        runtime_marker_content: str = RUNTIME_MARKER_CONTENT,
        gen_marker_file: str = GEN_MARKER_FILE,
        gen_marker_content: str = GEN_MARKER_CONTENT,
        stage_marker_file: str = STAGE_MARKER_FILE,
        stage_marker_content: str = STAGE_MARKER_CONTENT,
        dm_name_prefix: str = DM_NAME_PREFIX,
        link_name: str = "runtime",
        gen_dir_prefix: str = ".runtime.",
        gen_link_prefix: str = ".runtime-link.",
        bionic_subdir: str | None = "bionic",
        system_lib64_files: tuple[str, ...] = SYSTEM_LIB64_FILES,
        optional_system_lib64_files: tuple[str, ...] = (),
        preserve_syslib_subdirs: bool = False,
        allowed_extra_entries: frozenset[str] = frozenset(),
        allow_legacy_unmarked_gens: bool = False,
    ) -> None:
        self.name = name
        self.runtime_marker_file = runtime_marker_file
        self.runtime_marker_content = runtime_marker_content
        self.gen_marker_file = gen_marker_file
        self.gen_marker_content = gen_marker_content
        self.stage_marker_file = stage_marker_file
        self.stage_marker_content = stage_marker_content
        self.dm_name_prefix = dm_name_prefix
        self.link_name = link_name
        self.gen_dir_prefix = gen_dir_prefix
        self.gen_link_prefix = gen_link_prefix
        self.bionic_subdir = bionic_subdir
        self.system_lib64_files = system_lib64_files
        self.optional_system_lib64_files = optional_system_lib64_files
        self.preserve_syslib_subdirs = preserve_syslib_subdirs
        self.allowed_extra_entries = allowed_extra_entries
        self.allow_legacy_unmarked_gens = allow_legacy_unmarked_gens
        self.gen_dir_re = re.compile(rf"^{re.escape(gen_dir_prefix)}[0-9]+\.[0-9]+$")
        self.gen_link_re = re.compile(rf"^{re.escape(gen_link_prefix)}[0-9]+\.[0-9]+$")
        self.dm_name_re = re.compile(rf"^{re.escape(dm_name_prefix)}[0-9]+(?:-[0-9]+)?$")

    @property
    def has_syslib(self) -> bool:
        return bool(self.system_lib64_files or self.optional_system_lib64_files)


DEFAULT_PROFILE = RuntimeProfile()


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
        pid = os.getpid() if current_pid is None else current_pid
        pid_max_too_high = pid_max is not None and pid_max > MALI_MAX_SAFE_PID
        cur_pid_too_high = pid > MALI_MAX_SAFE_PID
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
    """Write one warning line without leaving unflushed bytes in Python's stderr buffer."""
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


def ensure_trusted_dir(
    path: pathlib.Path,
    *,
    mode: int = 0o755,
    parents: bool = False,
    expected_uid: int | None = None,
    strict_ancestors: bool | None = None,
) -> pathlib.Path:
    """Create (if absent) and verify a trusted directory using O_DIRECTORY|O_NOFOLLOW + fchmod."""
    abs_path = _resolve_strict_absolute_path(path)
    uid = _trusted_uid() if expected_uid is None else expected_uid
    check_anc = (uid == 0) if strict_ancestors is None else strict_ancestors

    if parents:
        cur = pathlib.Path(abs_path.anchor) if abs_path.anchor else pathlib.Path(".")
        parts = abs_path.parts[1 if abs_path.anchor else 0 :]
        for idx, part in enumerate(parts):
            cur = cur / part
            is_leaf = idx == len(parts) - 1
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                cur.mkdir(mode=mode)
                st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode):
                raise PermissionError(f"refusing symlinked trusted path component {cur}")
            if not stat.S_ISDIR(st.st_mode):
                raise PermissionError(f"refusing non-directory trusted path component {cur}")
            if check_anc:
                _check_stat_trusted(st, cur, expected_uid=uid, allow_sticky_dir=not is_leaf)
    else:
        verify_trusted_path(
            abs_path,
            expect_dir=True,
            allow_missing_leaf=True,
            expected_uid=uid,
            strict_ancestors=check_anc,
        )
        if not abs_path.exists() and not abs_path.is_symlink():
            abs_path.mkdir(mode=mode, parents=False, exist_ok=True)

    if os.name == "posix":
        flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            dfd = os.open(str(abs_path), flags)
        except OSError as exc:
            raise PermissionError(f"refusing symlinked or non-directory path {abs_path}: {exc}") from exc
        try:
            st = os.fstat(dfd)
            if not stat.S_ISDIR(st.st_mode):
                raise PermissionError(f"trusted path is not a directory: {abs_path}")
            _check_stat_trusted(st, abs_path, expected_uid=uid, allow_sticky_dir=False)
            os.fchmod(dfd, mode)
        finally:
            os.close(dfd)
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


def _norm_mount_path(path: str) -> str:
    norm = os.path.normpath(path)
    if norm in ("/", os.sep):
        return norm
    return norm.rstrip("/\\")


def is_mountpoint_active(
    target: pathlib.PurePath, proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts")
) -> bool:
    """Return True if `target` or any descendant under `target` is actively mounted."""
    candidates = {posixpath.normpath(target.as_posix())}
    if isinstance(target, pathlib.Path):
        candidates.add(_norm_mount_path(os.path.abspath(str(target))))
        candidates.add(_norm_mount_path(os.path.realpath(str(target))))
    prefixes = tuple("/" if c == "/" else c + "/" for c in candidates)
    text = proc_mounts.read_text(encoding="utf-8", errors="surrogateescape")
    for line in text.split("\n"):
        if not line:
            continue
        parts = line.split(" ")
        if len(parts) < 2:
            continue
        mp = posixpath.normpath(_unescape_mount_path(parts[1]))
        if mp in candidates or any(mp.startswith(pfx) for pfx in prefixes):
            return True
    return False


def get_exact_mount_entry(
    target: pathlib.Path,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
) -> tuple[str, str, str, str] | None:
    """Return the last exact `(src, mnt, fstype, opts)` entry mounted at `target`, or None."""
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
        mnt = _norm_mount_path(_unescape_mount_path(fields[1]))
        if mnt in candidates:
            matched = (_unescape_mount_path(fields[0]), mnt, fields[2], fields[3])
    return matched


def verify_apex_loop_mount(
    apex_dir: pathlib.Path,
    vendor_apex: pathlib.Path | None,
    expected_offset: int | None = None,
    expected_size: int | None = None,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
    sys_block_dir: pathlib.Path = pathlib.Path("/sys/block"),
) -> tuple[bool, str]:
    """Verify `apex_dir` is a read-only loop mount of `vendor_apex` at `(expected_offset, expected_size)`."""
    if vendor_apex is None or not vendor_apex.is_file():
        return False, f"vendor APEX source missing or non-file ({vendor_apex}); refusing unverified loop mount"
    try:
        entry = get_exact_mount_entry(apex_dir, proc_mounts=proc_mounts)
    except OSError as exc:
        return False, f"cannot read {proc_mounts}: {exc}"
    if entry is None:
        return False, f"no mount entry found at {apex_dir}"
    src_dev, _mnt, _fstype, opts_str = entry
    if "ro" not in opts_str.split(","):
        return False, f"APEX mount at {apex_dir} is not read-only (opts={opts_str!r})"
    m = _LOOP_DEV_RE.match(src_dev)
    if not m:
        return False, f"APEX mount source {src_dev!r} at {apex_dir} is not a loop device"
    if expected_offset is None or expected_size is None:
        try:
            expected_offset, expected_size = find_apex_payload_span(vendor_apex)
        except (OSError, RuntimeError, zipfile.BadZipFile, KeyError) as exc:
            return False, f"cannot inspect {vendor_apex}: {exc}"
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


def _verify_ro_mountinfo_entry(
    target: pathlib.Path,
    expected_mount_id: Any,
    *,
    proc_mountinfo: pathlib.Path = pathlib.Path("/proc/self/mountinfo"),
) -> tuple[dict[str, Any] | None, str]:
    """Validate single exact RO root mountinfo entry with matching mount_id and major:minor."""
    if not isinstance(expected_mount_id, int) or isinstance(expected_mount_id, bool):
        return None, f"missing recorded mount_id metadata for {target}"
    try:
        entries = get_exact_mountinfo_entries(target, proc_mountinfo=proc_mountinfo)
    except OSError as exc:
        return None, f"cannot read {proc_mountinfo}: {exc}"
    if not entries:
        return None, f"no mount entry at {target}"
    if len(entries) != 1:
        return None, f"multiple stacked mounts ({len(entries)}) at {target}"
    ent = entries[0]
    if "ro" not in ent["mount_options"]:
        return None, f"mount at {target} is not read-only (opts={ent['mount_options']})"
    if ent["root"] != "/":
        return None, f"mount at {target} has non-root subtree {ent['root']!r} (possible bind mount)"
    if ent["mount_id"] != expected_mount_id:
        return None, f"mount_id mismatch at {target}: got {ent['mount_id']}, expected {expected_mount_id}"
    if not _MAJOR_MINOR_RE.match(ent["major_minor"]):
        return None, f"invalid major:minor {ent['major_minor']!r} at {target}"
    return ent, "ok"


def verify_stage_sys_mount(
    sys_mnt: pathlib.Path,
    dm_name: str | None,
    *,
    expected_mount_id: Any = None,
    proc_mountinfo: pathlib.Path = pathlib.Path("/proc/self/mountinfo"),
    sys_dev_block: pathlib.Path = pathlib.Path("/sys/dev/block"),
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> tuple[bool, str]:
    """Verify `sys_mnt` is exclusively our read-only DM mount of `dm_name`."""
    if not dm_name or not profile.dm_name_re.match(dm_name):
        return False, f"missing valid dm_name metadata for {sys_mnt}"
    ent, reason = _verify_ro_mountinfo_entry(sys_mnt, expected_mount_id, proc_mountinfo=proc_mountinfo)
    if ent is None:
        return False, reason
    maj_min = ent["major_minor"]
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
    if (
        not isinstance(expected_backing, str)
        or not isinstance(expected_offset, int)
        or isinstance(expected_offset, bool)
        or not isinstance(expected_size, int)
        or isinstance(expected_size, bool)
    ):
        return False, f"missing expected APEX loop metadata for {apex_mnt}"
    sys_prefix = posixpath.normpath((stage_dir / "sys").as_posix()) + "/"
    norm_expected = posixpath.normpath(expected_backing)
    if not norm_expected.startswith(sys_prefix) or posixpath.basename(norm_expected) != "com.android.runtime.apex":
        return False, f"untrusted APEX backing path {expected_backing!r} for {apex_mnt}"

    ent, reason = _verify_ro_mountinfo_entry(apex_mnt, meta.get("apex_mount_id"), proc_mountinfo=proc_mountinfo)
    if ent is None:
        return False, reason
    if not _LOOP_DEV_RE.match(ent["mount_source"]):
        return False, f"mount source {ent['mount_source']!r} at {apex_mnt} is not a loop device"
    maj_min = ent["major_minor"]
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


def umount_checked(
    target: pathlib.Path,
    *,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
    retries: int = 1,
) -> str | None:
    """Unmount `target` and verify it is no longer mounted in `proc_mounts`."""
    if not target.exists():
        return None
    last_rc = 0
    last_detail = ""
    for attempt in range(max(1, retries)):
        res = subprocess.run(["umount", str(target)], capture_output=True, text=True, check=False)
        last_rc = res.returncode
        last_detail = (res.stderr or res.stdout).strip()
        try:
            still_mounted = is_mountpoint_active(target, proc_mounts=proc_mounts)
        except OSError as exc:
            return f"umount {target} verification failed (rc={last_rc}): {exc}"
        if last_rc == 0 and not still_mounted:
            return None
        if attempt + 1 < retries:
            time.sleep(0.05)
    detail = last_detail or (f"rc={last_rc}" if last_rc != 0 else "mount still active")
    return f"umount {target} failed: {detail}"


_umount_checked = umount_checked


def _is_owned_marked_dir(
    entry: pathlib.Path,
    *,
    name_ok: bool,
    marker_file: str,
    marker_content: str,
) -> bool:
    if not name_ok:
        return False
    try:
        st = os.lstat(entry)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    return _is_valid_marker(entry / marker_file, marker_content)


def _is_legacy_unmarked_generation_dir(
    entry: pathlib.Path, *, profile: RuntimeProfile = DEFAULT_PROFILE
) -> bool:
    """Recognize pre-upgrade unmarked flat bionic generations under an owned runtime dir."""
    if not profile.allow_legacy_unmarked_gens or profile.bionic_subdir is not None:
        return False
    if not profile.gen_dir_re.match(entry.name):
        return False
    if not _is_valid_marker(
        entry.parent / profile.runtime_marker_file, profile.runtime_marker_content
    ):
        return False
    try:
        st = os.lstat(entry)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    uid = _trusted_uid()
    if os.name == "posix":
        if not _is_trusted_uid(st.st_uid, uid) or (st.st_mode & 0o022) != 0:
            return False
    try:
        children = list(entry.iterdir())
    except OSError:
        return False
    for child in children:
        if child.name not in BIONIC_FILE_NAMES:
            return False
        try:
            cst = os.lstat(child)
        except OSError:
            return False
        if stat.S_ISLNK(cst.st_mode) or not stat.S_ISREG(cst.st_mode):
            return False
        if os.name == "posix":
            if not _is_trusted_uid(cst.st_uid, uid) or (cst.st_mode & 0o022) != 0:
                return False
    return True


def _is_owned_generation_dir(entry: pathlib.Path, *, profile: RuntimeProfile = DEFAULT_PROFILE) -> bool:
    if _is_owned_marked_dir(
        entry,
        name_ok=bool(profile.gen_dir_re.match(entry.name)),
        marker_file=profile.gen_marker_file,
        marker_content=profile.gen_marker_content,
    ):
        return True
    return _is_legacy_unmarked_generation_dir(entry, profile=profile)


def _is_owned_stage_dir(entry: pathlib.Path, *, profile: RuntimeProfile = DEFAULT_PROFILE) -> bool:
    return _is_owned_marked_dir(
        entry,
        name_ok=entry.name.startswith(".stage-"),
        marker_file=profile.stage_marker_file,
        marker_content=profile.stage_marker_content,
    )


def _is_owned_runtime_link(link_path: pathlib.Path, *, profile: RuntimeProfile = DEFAULT_PROFILE) -> bool:
    if link_path.name != profile.link_name and not profile.gen_link_re.match(link_path.name):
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
    if "/" in target or "\\" in target or not profile.gen_dir_re.match(target):
        return False
    return True


def _validate_generation_tree_trusted(
    gen_dir: pathlib.Path,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
    expected_uid: int | None = None,
) -> None:
    """Strictly verify a published generation directory contains ONLY trusted expected files."""
    verify_trusted_path(gen_dir, expect_dir=True, expected_uid=expected_uid, strict_ancestors=False)
    has_gen_marker = _is_valid_marker(gen_dir / profile.gen_marker_file, profile.gen_marker_content)
    is_legacy_gen = (
        not has_gen_marker
        and _is_legacy_unmarked_generation_dir(gen_dir, profile=profile)
    )
    if not has_gen_marker and not is_legacy_gen:
        raise RuntimeError(f"missing or invalid generation marker in {gen_dir}")

    top_entries = {e.name for e in gen_dir.iterdir()}
    if profile.bionic_subdir is None:
        expected_top = (
            BIONIC_FILE_NAMES
            if is_legacy_gen
            else ({profile.gen_marker_file} | BIONIC_FILE_NAMES)
        )
        if top_entries != expected_top:
            raise RuntimeError(f"unexpected entries in generation dir {gen_dir}: {sorted(top_entries)}")
        for fname in BIONIC_FILE_NAMES:
            f = verify_trusted_path(gen_dir / fname, expect_dir=False, expected_uid=expected_uid, strict_ancestors=False)
            if f.stat().st_size <= 0:
                raise RuntimeError(f"empty bionic file {f}")
        return

    expected_top = {profile.gen_marker_file, profile.bionic_subdir}
    if profile.has_syslib:
        expected_top.add("syslib64")
    if top_entries != expected_top:
        raise RuntimeError(f"unexpected entries in generation dir {gen_dir}: {sorted(top_entries)}")

    if not profile.preserve_syslib_subdirs:
        subdirs: list[tuple[str, frozenset[str]]] = [(profile.bionic_subdir, BIONIC_FILE_NAMES)]
        if profile.has_syslib:
            syslib_names = frozenset(pathlib.Path(rel).name for rel in profile.system_lib64_files)
            subdirs.append(("syslib64", syslib_names))
        for sub_name, want_files in subdirs:
            sub_dir = verify_trusted_path(
                gen_dir / sub_name, expect_dir=True, expected_uid=expected_uid, strict_ancestors=False
            )
            entries = {e.name for e in sub_dir.iterdir()}
            if entries != want_files:
                raise RuntimeError(f"unexpected {sub_name} files in {sub_dir}: {sorted(entries)}")
            for fname in want_files:
                f = verify_trusted_path(
                    sub_dir / fname, expect_dir=False, expected_uid=expected_uid, strict_ancestors=False
                )
                if f.stat().st_size <= 0:
                    raise RuntimeError(f"empty {sub_name} file {f}")
        return

    # Nested syslib64 layout preserving subdirectories (e.g. camera-ctl's `bootstrap/libdl_android.so`
    # plus optional Android 17+ libraries).
    bionic_dir = verify_trusted_path(
        gen_dir / profile.bionic_subdir, expect_dir=True, expected_uid=expected_uid, strict_ancestors=False
    )
    if {e.name for e in bionic_dir.iterdir()} != BIONIC_FILE_NAMES:
        raise RuntimeError(f"unexpected files in {bionic_dir}: {sorted(e.name for e in bionic_dir.iterdir())}")
    for fname in BIONIC_FILE_NAMES:
        f = verify_trusted_path(
            bionic_dir / fname, expect_dir=False, expected_uid=expected_uid, strict_ancestors=False
        )
        if f.stat().st_size <= 0:
            raise RuntimeError(f"empty bionic runtime file {f}")

    syslib_dir = verify_trusted_path(
        gen_dir / "syslib64", expect_dir=True, expected_uid=expected_uid, strict_ancestors=False
    )
    req_set = frozenset(profile.system_lib64_files)
    opt_set = frozenset(profile.optional_system_lib64_files)
    allowed_set = req_set | opt_set
    req_subdirs = sorted({pathlib.PurePosixPath(rel).parent.as_posix() for rel in req_set if "/" in rel})
    for rel_sub in req_subdirs:
        verify_trusted_path(
            syslib_dir / rel_sub, expect_dir=True, expected_uid=expected_uid, strict_ancestors=False
        )
    for rel in profile.system_lib64_files:
        f = verify_trusted_path(
            syslib_dir / rel, expect_dir=False, expected_uid=expected_uid, strict_ancestors=False
        )
        if f.stat().st_size <= 0:
            raise RuntimeError(f"empty system library file {f}")
    for rel in profile.optional_system_lib64_files:
        f = syslib_dir / rel
        if f.exists() or f.is_symlink():
            verify_trusted_path(f, expect_dir=False, expected_uid=expected_uid, strict_ancestors=False)
            if f.stat().st_size <= 0:
                raise RuntimeError(f"empty optional system library file {f}")

    actual_rel: set[str] = set()
    for e in syslib_dir.iterdir():
        if e.name in req_subdirs and e.is_dir() and not e.is_symlink():
            for child in e.iterdir():
                actual_rel.add(f"{e.name}/{child.name}")
        else:
            actual_rel.add(e.name)
    unexpected = actual_rel - allowed_set
    missing_req = req_set - actual_rel
    if unexpected or missing_req:
        raise RuntimeError(
            f"unexpected files in {syslib_dir}: unexpected={sorted(unexpected)} missing={sorted(missing_req)}"
        )


def _validate_claimable_runtime_dir(
    runtime_dir: pathlib.Path,
    *,
    write_marker: bool = True,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> None:
    """Ensure `runtime_dir` is either already owned by us or completely empty (except .lock/allowed)."""
    marker = runtime_dir / profile.runtime_marker_file
    if marker.exists() or marker.is_symlink():
        if not _is_valid_marker(marker, profile.runtime_marker_content):
            raise RuntimeError(f"refusing to claim directory {runtime_dir} with invalid/symlinked marker")
        return
    ignored = {".lock"} | set(profile.allowed_extra_entries)
    unexpected = [e.name for e in runtime_dir.iterdir() if e.name not in ignored]
    if unexpected:
        raise RuntimeError(
            f"refusing to claim non-empty unowned directory {runtime_dir} "
            f"(found: {', '.join(sorted(unexpected)[:5])})"
        )
    if write_marker:
        _write_marker_exclusive(marker, profile.runtime_marker_content)


def _dm_exists(dm_name: str) -> bool:
    if (pathlib.Path("/dev/mapper") / dm_name).exists():
        return True
    try:
        res = subprocess.run(["dmsetup", "info", dm_name], capture_output=True, text=True, check=False)
        return res.returncode == 0
    except OSError:
        return False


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
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> list[str]:
    """Mount-aware cleanup for an owned stage dir; verifies mount identity before unmounting."""
    errors: list[str] = []
    if stage_dir.is_symlink() or not stage_dir.is_dir():
        return errors

    meta = dict(stage_meta) if stage_meta is not None else _read_stage_meta(stage_dir)
    dm_name = known_dm_name
    if dm_name is None:
        meta_dm = meta.get("dm_name")
        if isinstance(meta_dm, str) and profile.dm_name_re.match(meta_dm):
            dm_name = meta_dm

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
        ok, reason = verify_stage_sys_mount(
            sys_mnt,
            dm_name,
            expected_mount_id=meta.get("sys_mount_id"),
            proc_mountinfo=proc_mountinfo,
            sys_dev_block=sys_dev_block,
            profile=profile,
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
    if dm_name and profile.dm_name_re.match(dm_name):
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


def _cleanup_stale_stages(
    runtime_dir: pathlib.Path,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> list[str]:
    errors: list[str] = []
    for entry in sorted(runtime_dir.iterdir()):
        if _is_owned_stage_dir(entry, profile=profile):
            errors.extend(_cleanup_stage_dir(entry, profile=profile))
    return errors


def _open_runtime_lock_fd(
    runtime_dir: pathlib.Path,
    *,
    exclusive: bool = True,
    create: bool = True,
    inheritable: bool = False,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> int:
    runtime_dir = verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=create)
    if create:
        if not runtime_dir.exists() and not runtime_dir.is_symlink():
            ensure_trusted_dir(runtime_dir, mode=0o755, parents=False)
        else:
            _validate_claimable_runtime_dir(runtime_dir, write_marker=False, profile=profile)
    verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)

    lock_path = runtime_dir / ".lock"
    base_flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if create and exclusive:
        flags = os.O_CREAT | os.O_RDWR | base_flags
        fd = os.open(str(lock_path), flags, 0o644)
    elif exclusive:
        if not _is_valid_marker(runtime_dir / profile.runtime_marker_file, profile.runtime_marker_content):
            raise RuntimeError(f"refusing to lock unowned directory {runtime_dir}")
        flags = os.O_CREAT | os.O_RDWR | base_flags
        fd = os.open(str(lock_path), flags, 0o644)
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
        if inheritable:
            os.set_inheritable(fd, True)
        return fd
    except BaseException:
        if fcntl is not None and locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def release_runtime_lock_fd(fd: int | None) -> None:
    if fd is None or fd < 0:
        return
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
    try:
        os.close(fd)
    except OSError:
        pass


@contextlib.contextmanager
def _runtime_lock(
    runtime_dir: pathlib.Path,
    *,
    exclusive: bool = True,
    create: bool = True,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> Iterator[None]:
    fd = _open_runtime_lock_fd(runtime_dir, exclusive=exclusive, create=create, profile=profile)
    try:
        yield
    finally:
        release_runtime_lock_fd(fd)


def acquire_runtime_read_lock(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    auto_setup: bool = True,
    inheritable: bool = False,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> tuple[int, dict[str, pathlib.Path]]:
    """Acquire a verified `LOCK_SH` fd (optionally inheritable across `os.execvpe`) and paths."""
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    for attempt in range(2):
        if auto_setup and not is_runtime_ready(runtime_dir, profile=profile):
            setup_runtime(runtime_dir, profile=profile)
        fd = -1
        try:
            fd = _open_runtime_lock_fd(
                runtime_dir,
                exclusive=False,
                create=False,
                inheritable=inheritable,
                profile=profile,
            )
            gen_dir = _verify_ready_unlocked(runtime_dir, profile=profile)
            return fd, _paths_for_generation(runtime_dir, gen_dir, profile=profile)
        except (FileNotFoundError, RuntimeError):
            if fd >= 0:
                release_runtime_lock_fd(fd)
            if not auto_setup or attempt > 0:
                raise
        except BaseException:
            if fd >= 0:
                release_runtime_lock_fd(fd)
            raise
    raise RuntimeError(f"failed acquiring verified bionic runtime lock at {runtime_dir}")


def find_apex_payload_span(apex_path: pathlib.Path) -> tuple[int, int]:
    """Return `(data_offset, data_size)` of uncompressed `apex_payload.img` inside an APEX ZIP."""
    try:
        with zipfile.ZipFile(apex_path, "r") as zf:
            try:
                info = zf.getinfo("apex_payload.img")
            except KeyError as exc:
                raise RuntimeError(f"{apex_path} missing apex_payload.img") from exc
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
            if info.file_size <= 0:
                raise RuntimeError(f"{apex_path} has empty apex_payload.img")
            return data_offset, info.file_size
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"{apex_path} is not a valid APEX ZIP archive: {exc}") from exc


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


def _mount_ro(
    src: pathlib.Path,
    dst: pathlib.Path,
    *,
    loop: bool = False,
    offset: int | None = None,
    sizelimit: int | None = None,
    noexec: bool = False,
) -> None:
    base_opts = ["ro"]
    if noexec:
        base_opts.extend(["nosuid", "nodev", "noexec"])
    if loop:
        base_opts.append("loop")
    if offset is not None:
        base_opts.append(f"offset={offset}")
    if sizelimit is not None:
        base_opts.append(f"sizelimit={sizelimit}")
    attempts = [base_opts + ["norecovery"], base_opts + ["noload"], base_opts] if (not loop or noexec) else [base_opts]
    last_err = ""
    for opts in attempts:
        res = subprocess.run(
            ["mount", "-o", ",".join(opts), str(src), str(dst)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
        last_err = (res.stderr or res.stdout).strip()
    raise RuntimeError(f"mount {src} -> {dst} failed: {last_err}")


mount_ro = _mount_ro


def _verify_ready_unlocked(
    runtime_dir: pathlib.Path,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> pathlib.Path:
    """Validate runtime_dir, ownership marker, relative runtime link, and generation files."""
    runtime_dir = verify_trusted_path(runtime_dir, expect_dir=True, allow_missing_leaf=False)
    if not _is_valid_marker(runtime_dir / profile.runtime_marker_file, profile.runtime_marker_content):
        raise RuntimeError(f"unverified {profile.name} runtime directory {runtime_dir}")
    rt_link = runtime_dir / profile.link_name
    if not _is_owned_runtime_link(rt_link, profile=profile):
        raise RuntimeError(f"missing or unowned runtime link {rt_link}")
    gen_dir = runtime_dir / os.readlink(rt_link)
    _validate_generation_tree_trusted(gen_dir, profile=profile)
    return gen_dir


def is_runtime_ready(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> bool:
    """Return True only if `runtime_dir` and its active generation pass strict trust checks."""
    try:
        _verify_ready_unlocked(runtime_dir, profile=profile)
        return True
    except (OSError, RuntimeError, PermissionError):
        return False


def runtime_paths(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> dict[str, pathlib.Path]:
    abs_rt = _resolve_strict_absolute_path(runtime_dir)
    rt = abs_rt / profile.link_name
    bionic_dir = rt if profile.bionic_subdir is None else (rt / profile.bionic_subdir)
    out = {
        "runtime_dir": abs_rt,
        "bionic_dir": bionic_dir,
        "linker": bionic_dir / "linker64",
    }
    if profile.has_syslib:
        out["syslib_dir"] = rt / "syslib64"
    return out


def _paths_for_generation(
    runtime_dir: pathlib.Path,
    gen_dir: pathlib.Path,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> dict[str, pathlib.Path]:
    bionic_dir = gen_dir if profile.bionic_subdir is None else (gen_dir / profile.bionic_subdir)
    out = {
        "runtime_dir": runtime_dir,
        "generation_dir": gen_dir,
        "bionic_dir": bionic_dir,
        "linker": bionic_dir / "linker64",
    }
    if profile.has_syslib:
        out["syslib_dir"] = gen_dir / "syslib64"
    return out


def build_ld_library_path(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    extra_prepend: list[str] | None = None,
    *,
    paths: dict[str, pathlib.Path] | None = None,
) -> str:
    p = paths if paths is not None else runtime_paths(runtime_dir)
    entries: list[str] = []
    if extra_prepend:
        entries.extend(extra_prepend)
    entries.append(str(p["bionic_dir"]))
    if "syslib_dir" in p:
        entries.append(str(p["syslib_dir"]))
    entries.extend(
        [
            "/vendor/lib64",
            "/vendor/lib64/hw",
            "/vendor/lib64/egl",
        ]
    )
    return ":".join(entries)


@contextlib.contextmanager
def use_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    auto_setup: bool = True,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> Iterator[dict[str, pathlib.Path]]:
    """Hold a shared reader lock on a verified bionic generation for the duration of worker execution.

    Retries setup once if a concurrent `teardown_runtime()` raced `is_runtime_ready()` when `auto_setup=True`.
    """
    fd, paths = acquire_runtime_read_lock(
        runtime_dir,
        auto_setup=auto_setup,
        inheritable=False,
        profile=profile,
    )
    try:
        yield paths
    finally:
        release_runtime_lock_fd(fd)


def _prune_old_generations(
    runtime_dir: pathlib.Path,
    *,
    keep_gen_dir: pathlib.Path,
    proc_mounts: pathlib.Path = pathlib.Path("/proc/mounts"),
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> None:
    """Best-effort pruning of verified older generations; never raises or touches `keep_gen_dir`."""
    try:
        entries = list(runtime_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry == keep_gen_dir or not _is_owned_generation_dir(entry, profile=profile):
            continue
        try:
            if not is_mountpoint_active(entry, proc_mounts=proc_mounts):
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _publish_generation_locked(
    runtime_dir: pathlib.Path,
    gen_dir: pathlib.Path,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> pathlib.Path:
    """Atomically swap `<runtime_dir>/<link_name>` to `gen_dir.name` and prune older generations."""
    rt_link = runtime_dir / profile.link_name
    if (rt_link.exists() or rt_link.is_symlink()) and not _is_owned_runtime_link(rt_link, profile=profile):
        raise RuntimeError(f"refusing to overwrite unowned runtime entry {rt_link}")
    tmp_link = runtime_dir / f"{profile.gen_link_prefix}{os.getpid()}.{time.time_ns()}"
    os.symlink(gen_dir.name, tmp_link)
    try:
        os.replace(tmp_link, rt_link)
    except BaseException:
        tmp_link.unlink(missing_ok=True)
        raise
    _prune_old_generations(runtime_dir, keep_gen_dir=gen_dir, profile=profile)
    return rt_link


def _setup_runtime_locked(
    runtime_dir: pathlib.Path,
    *,
    force: bool = False,
    boot_device: str = "",
    profile: RuntimeProfile = DEFAULT_PROFILE,
) -> dict[str, str]:
    _validate_claimable_runtime_dir(runtime_dir, write_marker=True, profile=profile)
    stale_errors = _cleanup_stale_stages(runtime_dir, profile=profile)
    if stale_errors:
        raise RuntimeError(f"failed cleaning stale stages: {'; '.join(stale_errors)}")

    if not force and is_runtime_ready(runtime_dir, profile=profile):
        gen_dir = _verify_ready_unlocked(runtime_dir, profile=profile)
        p = _paths_for_generation(runtime_dir, gen_dir, profile=profile)
        res = {
            "status": "ok",
            "cached": "true",
            "generation": gen_dir.name,
            "runtime_dir": str(runtime_dir),
            "linker": str(p["linker"]),
        }
        if "syslib_dir" in p:
            res["syslib_dir"] = str(p["syslib_dir"])
        return res

    vendor_mod = _load_vendor_lp_module()
    super_dev = vendor_mod.find_unique_part_block_device("super", boot_device=boot_device)
    if super_dev is None:
        raise RuntimeError("could not locate unique 'super' block device")
    preferred_suffix = vendor_mod.read_slot_suffix()
    primary_slot = 1 if preferred_suffix == "_b" else 0
    candidates = resolve_system_candidates(vendor_mod, super_dev, preferred_suffix)

    dm_name = f"{profile.dm_name_prefix}{os.getpid()}-{time.time_ns()}"
    stage_dir = pathlib.Path(tempfile.mkdtemp(prefix=".stage-", dir=str(runtime_dir)))
    _write_marker_exclusive(stage_dir / profile.stage_marker_file, profile.stage_marker_content)
    sys_mnt = stage_dir / "sys"
    apex_mnt = stage_dir / "apex"
    sys_mnt.mkdir(mode=0o755)
    apex_mnt.mkdir(mode=0o755)

    dm_created = False
    sys_mounted = False
    apex_mounted = False
    published = False
    gen_dir_created_by_us = False
    stage_meta: dict[str, Any] = {}
    gen_dir: pathlib.Path | None = None
    primary_exc: BaseException | None = None
    cleanup_errors: list[str] = []

    try:
        part_name = ""
        for pos, (chosen_slot, cand_name, exts) in enumerate(candidates):
            if pos > 0:
                dm_name = f"{profile.dm_name_prefix}{os.getpid()}-{time.time_ns()}"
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
                    _write_stage_meta(stage_dir, stage_meta)
                    print(
                        f"[{profile.name}] WARN: slot {chosen_slot} {cand_name} mount failed ({exc}); "
                        "trying next system candidate",
                        file=sys.stderr,
                    )
                    continue
                raise

            sys_mounted = True
            part_name = cand_name
            if chosen_slot != primary_slot:
                print(
                    f"[{profile.name}] note: active slot {primary_slot} has no usable system "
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
            sys_mnt, dm_name, expected_mount_id=stage_meta["sys_mount_id"], profile=profile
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

        gen_dir = runtime_dir / f"{profile.gen_dir_prefix}{os.getpid()}.{time.time_ns()}"
        gen_dir.mkdir(mode=0o755, exist_ok=False)
        gen_dir_created_by_us = True
        os.chmod(gen_dir, 0o755)
        bionic_dir = gen_dir if profile.bionic_subdir is None else (gen_dir / profile.bionic_subdir)
        if profile.bionic_subdir is not None:
            bionic_dir.mkdir(mode=0o755)
            os.chmod(bionic_dir, 0o755)
        syslib_dir = gen_dir / "syslib64"
        if profile.has_syslib:
            syslib_dir.mkdir(mode=0o755)
            os.chmod(syslib_dir, 0o755)
        _write_marker_exclusive(gen_dir / profile.gen_marker_file, profile.gen_marker_content)

        for rel_src, dst_name, mode in BIONIC_FILES:
            src = apex_mnt / rel_src
            if not src.is_file():
                raise RuntimeError(f"com.android.runtime.apex missing {rel_src}")
            dst = bionic_dir / dst_name
            shutil.copyfile(src, dst)
            os.chmod(dst, mode)

        if profile.has_syslib:
            sys_lib64_src = sys_mnt / "system" / "lib64"
            for rel in profile.system_lib64_files:
                src = sys_lib64_src / rel
                if not src.is_file():
                    raise RuntimeError(f"{part_name} missing system/lib64/{rel}")
                dst = (syslib_dir / rel) if profile.preserve_syslib_subdirs else (syslib_dir / pathlib.Path(rel).name)
                if profile.preserve_syslib_subdirs:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.chmod(dst.parent, 0o755)
                shutil.copyfile(src, dst)
                os.chmod(dst, 0o644)
            for rel in profile.optional_system_lib64_files:
                src = sys_lib64_src / rel
                if src.is_file():
                    dst = (syslib_dir / rel) if profile.preserve_syslib_subdirs else (syslib_dir / pathlib.Path(rel).name)
                    if profile.preserve_syslib_subdirs:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        os.chmod(dst.parent, 0o755)
                    shutil.copyfile(src, dst)
                    os.chmod(dst, 0o644)

        _validate_generation_tree_trusted(gen_dir, profile=profile)
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        cleanup_errors = _cleanup_stage_dir(
            stage_dir,
            known_dm_name=dm_name if dm_created else None,
            assume_mounted_apex=apex_mounted,
            assume_mounted_sys=sys_mounted,
            stage_meta=stage_meta,
            profile=profile,
        )
        if primary_exc is not None or cleanup_errors:
            if (
                not published
                and gen_dir is not None
                and gen_dir.exists()
                and (gen_dir_created_by_us or _is_owned_generation_dir(gen_dir, profile=profile))
            ):
                shutil.rmtree(gen_dir, ignore_errors=True)
        if cleanup_errors:
            if primary_exc is None:
                raise RuntimeError(f"stage cleanup failed: {'; '.join(cleanup_errors)}")
            print(
                f"[{profile.name}] WARNING: stage cleanup errors: {'; '.join(cleanup_errors)}",
                file=sys.stderr,
            )

    try:
        _publish_generation_locked(runtime_dir, gen_dir, profile=profile)
        published = True
    except BaseException:
        if (
            not published
            and gen_dir is not None
            and gen_dir.exists()
            and (gen_dir_created_by_us or _is_owned_generation_dir(gen_dir, profile=profile))
        ):
            shutil.rmtree(gen_dir, ignore_errors=True)
        raise

    p = _paths_for_generation(runtime_dir, gen_dir, profile=profile)
    res = {
        "status": "ok",
        "cached": "false",
        "generation": gen_dir.name,
        "source_partition": part_name,
        "runtime_dir": str(runtime_dir),
        "linker": str(p["linker"]),
    }
    if "syslib_dir" in p:
        res["syslib_dir"] = str(p["syslib_dir"])
    return res


def setup_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    force: bool = False,
    boot_device: str = "",
    profile: RuntimeProfile = DEFAULT_PROFILE,
    already_locked: bool = False,
) -> dict[str, str]:
    """Extract read-only bionic + profile `/system/lib64` files from `super` into `runtime_dir`."""
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    if already_locked:
        return _setup_runtime_locked(runtime_dir, force=force, boot_device=boot_device, profile=profile)
    require_root("setup")
    with _runtime_lock(runtime_dir, exclusive=True, create=True, profile=profile):
        return _setup_runtime_locked(runtime_dir, force=force, boot_device=boot_device, profile=profile)


def _teardown_runtime_locked(
    runtime_dir: pathlib.Path,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
    extra_errors: Sequence[str] = (),
) -> None:
    marker = runtime_dir / profile.runtime_marker_file
    if not _is_valid_marker(marker, profile.runtime_marker_content):
        raise RuntimeError(f"refusing to tear down unowned directory {runtime_dir}")

    errors: list[str] = list(extra_errors)
    errors.extend(_cleanup_stale_stages(runtime_dir, profile=profile))

    skip = {".lock", profile.runtime_marker_file} | set(profile.allowed_extra_entries)
    for entry in sorted(runtime_dir.iterdir()):
        if entry.name in skip:
            continue
        if _is_owned_runtime_link(entry, profile=profile):
            try:
                entry.unlink()
            except OSError as exc:
                errors.append(f"failed removing link {entry}: {exc}")
        elif _is_owned_generation_dir(entry, profile=profile):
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


def teardown_runtime(
    runtime_dir: pathlib.Path = DEFAULT_RUNTIME_DIR,
    *,
    profile: RuntimeProfile = DEFAULT_PROFILE,
    already_locked: bool = False,
    extra_errors: Sequence[str] = (),
) -> None:
    """Remove only owned ephemeral bionic runtime artifacts under `runtime_dir`."""
    runtime_dir = _resolve_strict_absolute_path(runtime_dir)
    if already_locked:
        if not runtime_dir.exists() and not runtime_dir.is_symlink():
            return
        _teardown_runtime_locked(runtime_dir, profile=profile, extra_errors=extra_errors)
        return
    require_root("teardown")
    if not runtime_dir.exists() and not runtime_dir.is_symlink():
        return
    with _runtime_lock(runtime_dir, exclusive=True, create=False, profile=profile):
        _teardown_runtime_locked(runtime_dir, profile=profile, extra_errors=extra_errors)
