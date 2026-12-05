#!/usr/bin/env python3
"""On-device OTA updater for headless-phone (kernel/boot + system overlay).

Safely updates an already-flashed headless-phone device over SSH or offline
without wiping `/home`, `/root`, Docker volumes, network configs, SSH host
keys, or user-customized configuration files.

Subcommands:
  status    Show device, running kernel, A/B slot states, inactive-slot
            classification, vbmeta AVB status, battery telemetry, installed
            system manifest version, and backups.
  check     Query GitHub Releases API for the latest release matching this
            device and compare against installed state.
  apply     Apply a boot bundle, system bundle, or both (online via --release
            or offline via --boot-bundle / --system-bundle / --bundle-dir)
            with pre-flight safety gates, A/B or same-slot backup+verify, and
            3-way conffile protection.
  rollback  Switch active slot back (inactive-ab) or restore backed-up boot
            partitions + modules (same-slot).
  cleanup   Prune old backups and unused /lib/modules/<kver> trees while never
            deleting the running kernel's or the other slot's modules.

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import importlib.util
import json
import os
import pathlib
import platform
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running cross-platform unit tests
    fcntl = None  # type: ignore[assignment]


def _load_shared_lib(name: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "lib" / f"{name}.py",
        pathlib.Path("/usr/local/lib") / f"{name}.py",
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location(name, path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[name] = mod
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError(f"unable to locate {name}.py")


bootctrl = _load_shared_lib("headless_bootctrl")
bootimg = _load_shared_lib("headless_bootimg")

LOG_PREFIX = "[headless-update]"
DEFAULT_REPO = "dbech/headless-phone"
DEFAULT_MIN_BATTERY = 15
DEFAULT_MIN_VOLTAGE_UV = 3_550_000
DEFAULT_KEEP_BACKUPS = 2
DEFAULT_TRIES = 3
BLKFLSBUF = 0x1261

ALLOWED_BOOT_PARTITIONS = ("boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo")
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_EXTRACT_BYTES = 512 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
TAIL_SCRUB_ALIGN = 4096

SYSTEM_ALLOWLIST_PREFIXES: tuple[str, ...] = (
    "/usr/local/bin/",
    "/usr/local/sbin/",
    "/usr/local/lib/",
    "/etc/headless-phone/",
    "/etc/systemd/system/",
    "/etc/systemd/system.conf.d/",
    "/etc/systemd/network/",
    "/etc/udev/rules.d/",
    "/etc/sysctl.d/",
    "/etc/tmpfiles.d/",
    "/etc/modules-load.d/",
    "/etc/modprobe.d/",
    "/etc/ssh/sshd_config.d/",
    "/etc/cloud/cloud.cfg.d/",
)

SYSTEM_DENYLIST_EXACT: frozenset[str] = frozenset(
    {
        "/etc/hostname",
        "/etc/hosts",
        "/etc/machine-id",
        "/etc/resolv.conf",
        "/etc/fstab",
        "/etc/passwd",
        "/etc/shadow",
        "/etc/group",
        "/etc/gshadow",
        "/etc/sudoers",
        "/etc/headless-phone/charge-limit.conf",
        "/etc/headless-phone/brownout-guard.conf",
        "/etc/headless-phone/update.conf",
    }
)

SYSTEM_DENYLIST_PREFIXES: tuple[str, ...] = (
    "/home/",
    "/root/",
    "/var/lib/docker/",
    "/var/lib/cloud/",
    "/var/lib/headless-phone/",
    "/etc/netplan/",
    "/etc/ssh/ssh_host_",
    "/etc/systemd/system/headless-frigate-",
    "/etc/sudoers.d/",
)

NEVER_RESTART_SERVICES: frozenset[str] = frozenset(
    {
        "ssh.service",
        "sshd.service",
        "ssh.socket",
        "systemd-networkd.service",
        "systemd-networkd.socket",
        "systemd-resolved.service",
        "wpa_supplicant.service",
        "wpa_supplicant@.service",
        "NetworkManager.service",
        "headless-usb-role.service",
        "headless-mount-vendor.service",
        "headless-firstboot.service",
        "headless-mark-boot-ok.service",
        "docker.service",
        "containerd.service",
    }
)

UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]*\.(service|timer|socket|path|target)$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
RELEASE_RE = re.compile(r"^[A-Za-z0-9._+-]+$")
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
KVER_RE = re.compile(r"^[A-Za-z0-9._+-]+$")
BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MODULES_TAR_RE = re.compile(r"^modules-([A-Za-z0-9._+-]+)\.tar\.zst$")


class UpdateError(RuntimeError):
    """Fail-closed error raised during update preflight or execution."""


class PartitionWriteError(UpdateError):
    """Error raised when writing or verifying a raw boot partition."""


@dataclasses.dataclass
class UpdateContext:
    """System path & execution context (overridable for isolated testing)."""

    root_dir: pathlib.Path = pathlib.Path("/")
    sysfs_dir: pathlib.Path = pathlib.Path("/sys")
    proc_dir: pathlib.Path = pathlib.Path("/proc")
    dev_dir: pathlib.Path = pathlib.Path("/dev")
    state_dir: pathlib.Path = pathlib.Path("/var/lib/headless-phone")
    modules_dir: pathlib.Path = pathlib.Path("/lib/modules")
    require_root: bool = True
    require_blkdev: bool = True
    running_kver: str | None = None
    zstd_cmd: list[str] | None = None
    part_map: dict[str, pathlib.Path] | None = None
    bootctrl_device_path: pathlib.Path | None = None
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run


_LOG_TO_STDERR = False


def _log(msg: str) -> None:
    stream = sys.stderr if _LOG_TO_STDERR else sys.stdout
    print(f"{LOG_PREFIX} {msg}", file=stream)


def _warn(msg: str) -> None:
    print(f"{LOG_PREFIX} WARN: {msg}", file=sys.stderr)


def _err(msg: str) -> None:
    print(f"{LOG_PREFIX} ERROR: {msg}", file=sys.stderr)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _read_text(path: pathlib.Path) -> str | None:
    try:
        val = path.read_text(encoding="utf-8", errors="replace").strip()
        return val if val else None
    except OSError:
        return None


def _read_kv_file(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def read_device_info(ctx: UpdateContext) -> dict[str, str]:
    conf = _read_kv_file(ctx.root_dir / "etc" / "headless-phone" / "device.conf")
    dev_file = _read_text(ctx.root_dir / "etc" / "headless-phone" / "device")
    codename = dev_file or conf.get("DEVICE_CODENAME", "")
    return {
        "codename": codename,
        "name": conf.get("DEVICE_NAME", codename or "unknown"),
        "soc": conf.get("DEVICE_SOC", "unknown"),
        "kernel_backend": conf.get("KERNEL_BACKEND", "unknown"),
    }


def read_bootctrl_conf(ctx: UpdateContext) -> dict[str, str]:
    return bootctrl.read_config(ctx.root_dir / "etc" / "headless-phone" / "bootctrl.conf")


def read_update_conf(ctx: UpdateContext) -> dict[str, str]:
    return _read_kv_file(ctx.root_dir / "etc" / "headless-phone" / "update.conf")


def get_running_kver(ctx: UpdateContext) -> str:
    if ctx.running_kver:
        return ctx.running_kver
    if hasattr(os, "uname"):
        return os.uname().release
    return platform.release()


def read_cmdline_sources(ctx: UpdateContext) -> tuple[str, str]:
    return (str(ctx.proc_dir / "cmdline"), str(ctx.proc_dir / "bootconfig"))


def read_active_slot_suffix(ctx: UpdateContext) -> str | None:
    return bootctrl.read_slot_suffix(sources=read_cmdline_sources(ctx), log_prefix=LOG_PREFIX)


def read_running_bootloader(ctx: UpdateContext) -> str | None:
    return bootctrl.read_bootloader_version(sources=read_cmdline_sources(ctx), log_prefix=LOG_PREFIX)


def resolve_partition(ctx: UpdateContext, partname: str, boot_device: str = "") -> pathlib.Path | None:
    if ctx.part_map is not None:
        p = ctx.part_map.get(partname)
        return p if (p is not None and p.exists()) else None
    return bootctrl.find_unique_part_block_device(
        partname,
        boot_device=boot_device,
        sys_block=ctx.sysfs_dir / "class" / "block",
        dev_root=ctx.dev_dir,
        log_prefix=LOG_PREFIX,
        quiet=True,
    )


def _fsync_dir(dir_path: pathlib.Path, *, strict: bool = False) -> None:
    if os.name != "posix":
        return
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as exc:
        if strict:
            raise UpdateError(f"failed to fsync directory {dir_path}: {exc}") from exc


def _fsync_file(file_path: pathlib.Path, *, strict: bool = True) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(str(file_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if strict:
            raise UpdateError(f"failed to fsync file {file_path}: {exc}") from exc


def _sync_tree(tree_root: pathlib.Path) -> None:
    """Durably fsync every regular file and directory in tree_root (bottom-up) plus its parent dir."""
    if os.name != "posix":
        return
    dirs_to_sync: list[pathlib.Path] = []
    for dirpath, _dirnames, filenames in os.walk(tree_root, followlinks=False):
        dp = pathlib.Path(dirpath)
        for fname in filenames:
            fp = dp / fname
            if not fp.is_symlink() and fp.is_file():
                _fsync_file(fp, strict=True)
        dirs_to_sync.append(dp)
    for dp in reversed(dirs_to_sync):
        _fsync_dir(dp, strict=True)
    _fsync_dir(tree_root.parent, strict=True)


def _is_posix_root() -> bool:
    if os.name != "posix":
        return False
    geteuid = getattr(os, "geteuid", None)
    return callable(geteuid) and geteuid() == 0


def require_root_if_needed(ctx: UpdateContext, *, dry_run: bool) -> None:
    if dry_run or not ctx.require_root:
        return
    if os.name == "posix" and not _is_posix_root():
        raise UpdateError("this operation requires root privileges (re-run with sudo)")


@contextlib.contextmanager
def update_lock(ctx: UpdateContext, *, dry_run: bool) -> Iterator[None]:
    if dry_run:
        yield
        return
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = ctx.state_dir / "update.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateError(f"another headless-update process holds {lock_path}") from exc
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


class _TerminationSignal(BaseException):
    """Raised on SIGTERM inside recoverable update transactions so rollback/restore runs."""


@contextlib.contextmanager
def _raise_on_sigterm() -> Iterator[None]:
    """Convert SIGTERM into a BaseException on the main thread so except BaseException restores state."""
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "SIGTERM"):
        yield
        return
    prev: Any = None
    installed = False

    def _term_handler(signum: int, _frame: Any) -> None:
        raise _TerminationSignal(f"received termination signal {signum}")

    try:
        prev = signal.getsignal(signal.SIGTERM)
        if prev != signal.SIG_IGN:
            signal.signal(signal.SIGTERM, _term_handler)
            installed = True
    except (ValueError, OSError):
        pass
    try:
        yield
    finally:
        if installed:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, prev)


@contextlib.contextmanager
def _defer_termination_signals() -> Iterator[None]:
    """Defer SIGINT/SIGTERM on the main thread while a critical recovery restore finishes."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    shielded: list[int] = [signal.SIGINT]
    if hasattr(signal, "SIGTERM"):
        shielded.append(signal.SIGTERM)
    prev_handlers: list[tuple[int, Any]] = []

    def _defer_handler(signum: int, _frame: Any) -> None:
        _warn(f"deferring signal {signum} until critical recovery restore finishes...")

    for sig in shielded:
        try:
            prev = signal.getsignal(sig)
            if prev == signal.SIG_IGN:
                continue
            signal.signal(sig, _defer_handler)
            prev_handlers.append((sig, prev))
        except (ValueError, OSError):
            pass
    try:
        yield
    finally:
        for sig, prev in prev_handlers:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, prev)


# ---------------------------------------------------------------------------
# Battery & Voltage Pre-flight Gate
# ---------------------------------------------------------------------------


def _find_battery_sysfs(ctx: UpdateContext) -> pathlib.Path | None:
    ps_root = ctx.sysfs_dir / "class" / "power_supply"
    if not ps_root.is_dir():
        return None
    direct = ps_root / "battery"
    if direct.is_dir():
        return direct
    for entry in sorted(ps_root.iterdir()):
        if not entry.is_dir():
            continue
        ptype = _read_text(entry / "type")
        if ptype and ptype.lower() == "battery":
            return entry
    return None


def check_battery_gate(
    ctx: UpdateContext,
    *,
    min_battery: int = DEFAULT_MIN_BATTERY,
    min_voltage_uv: int = DEFAULT_MIN_VOLTAGE_UV,
) -> dict[str, Any]:
    """Evaluate battery SOC & voltage safety gate before raw boot-partition writes."""
    bat_dir = _find_battery_sysfs(ctx)
    if bat_dir is None:
        return {
            "detected": False,
            "path": None,
            "present": None,
            "capacity_percent": None,
            "voltage_uv": None,
            "voltage_v": None,
            "status": None,
            "ok": True,
            "reason": "no battery power_supply detected (batteryless)",
        }

    status_txt = _read_text(bat_dir / "status")
    present_path = bat_dir / "present"
    present_val: int | None = None
    if present_path.exists():
        raw_pres = _read_text(present_path)
        if raw_pres is None:
            return {
                "detected": True,
                "path": str(bat_dir),
                "present": None,
                "capacity_percent": None,
                "voltage_uv": None,
                "voltage_v": None,
                "status": status_txt,
                "ok": False,
                "reason": f"battery present attribute unreadable ({present_path})",
            }
        try:
            present_val = int(raw_pres)
        except ValueError:
            return {
                "detected": True,
                "path": str(bat_dir),
                "present": None,
                "capacity_percent": None,
                "voltage_uv": None,
                "voltage_v": None,
                "status": status_txt,
                "ok": False,
                "reason": f"battery present attribute invalid ({raw_pres!r})",
            }
        if present_val == 0:
            return {
                "detected": True,
                "path": str(bat_dir),
                "present": 0,
                "capacity_percent": None,
                "voltage_uv": None,
                "voltage_v": None,
                "status": status_txt,
                "ok": True,
                "reason": "battery present=0 (batteryless/bypassed)",
            }

    cap_path = bat_dir / "capacity"
    cap_val: int | None = None
    cap_raw = _read_text(cap_path) if cap_path.exists() else None
    if cap_raw is not None:
        try:
            cap_val = int(cap_raw)
        except ValueError:
            cap_val = None

    volt_path = bat_dir / "voltage_now"
    volt_exists = volt_path.exists()
    volt_val: int | None = None
    if volt_exists:
        volt_raw = _read_text(volt_path)
        if volt_raw is not None:
            try:
                volt_val = int(volt_raw)
            except ValueError:
                volt_val = None

    base = {
        "detected": True,
        "path": str(bat_dir),
        "present": present_val if present_val is not None else 1,
        "capacity_percent": cap_val,
        "voltage_uv": volt_val,
        "voltage_v": round(volt_val / 1_000_000.0, 3) if (volt_val is not None and volt_val > 0) else None,
        "status": status_txt,
    }

    if cap_val is None or cap_val < 0 or cap_val > 100:
        return {**base, "ok": False, "reason": f"battery capacity unreadable or out of range ({cap_raw!r})"}

    if cap_val < min_battery:
        return {
            **base,
            "ok": False,
            "reason": f"battery capacity {cap_val}% is below minimum {min_battery}%",
        }

    if not volt_exists or volt_val is None or volt_val <= 0:
        return {
            **base,
            "ok": False,
            "reason": f"battery voltage_now unreadable/missing ({volt_path})",
        }
    if volt_val < min_voltage_uv:
        return {
            **base,
            "ok": False,
            "reason": (
                f"battery voltage {volt_val / 1_000_000.0:.3f}V ({volt_val} uV) "
                f"is below minimum {min_voltage_uv / 1_000_000.0:.3f}V ({min_voltage_uv} uV)"
            ),
        }

    volt_note = f", {volt_val / 1_000_000.0:.3f}V" if volt_val is not None else ""
    return {**base, "ok": True, "reason": f"battery OK ({cap_val}%{volt_note}, status={status_txt or 'unknown'})"}


def _enforce_battery_gate(
    ctx: UpdateContext,
    *,
    min_battery: int,
    min_voltage_uv: int,
    force_low_battery: bool,
    stage: str = "preflight",
    action: str = "update",
) -> dict[str, Any]:
    """Enforce battery/voltage gate; raise UpdateError unless --force-low-battery is set."""
    bat = check_battery_gate(
        ctx,
        min_battery=min_battery,
        min_voltage_uv=min_voltage_uv,
    )
    if not bat["ok"]:
        if force_low_battery:
            _warn(f"bypassing battery gate ({stage}, --force-low-battery): {bat['reason']}")
        else:
            raise UpdateError(
                f"battery/voltage safety gate ({stage}) blocked {action}: {bat['reason']} "
                f"(charge device or pass --force-low-battery to override)"
            )
    else:
        _log(f"battery gate OK ({stage}): {bat['reason']}")
    return bat


# ---------------------------------------------------------------------------
# Checksums, Safe Archive Extraction, and HTTPS Release Downloads
# ---------------------------------------------------------------------------


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard sha256sum output into {relpath: lowercase_hex}."""
    entries: dict[str, str] = {}
    for line_no, raw in enumerate(text.splitlines(), start=1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m = SHA256_LINE_RE.match(s)
        if not m:
            raise UpdateError(f"malformed SHA256SUMS.txt line {line_no}: {raw!r}")
        digest = m.group(1).lower()
        fname = m.group(2).strip()
        if fname.startswith("./"):
            fname = fname[2:]
        if not fname or fname.startswith("/") or "\\" in fname or ".." in pathlib.PurePosixPath(fname).parts:
            raise UpdateError(f"unsafe filename in SHA256SUMS.txt: {fname!r}")
        if fname in entries and entries[fname] != digest:
            raise UpdateError(f"conflicting duplicate checksum entry in SHA256SUMS.txt: {fname!r}")
        entries[fname] = digest
    if not entries:
        raise UpdateError("SHA256SUMS.txt contains no checksum entries")
    return entries


def verify_sha256sums_file(
    base_dir: pathlib.Path,
    sums_path: pathlib.Path,
    *,
    required_files: list[str] | None = None,
    verify_all_listed: bool = True,
) -> dict[str, str]:
    if not sums_path.is_file():
        raise UpdateError(f"checksum file missing: {sums_path}")
    sums = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="replace"))
    targets = list(sums.keys()) if verify_all_listed else []
    for req in required_files or []:
        norm = req[2:] if req.startswith("./") else req
        if norm not in sums:
            raise UpdateError(f"{sums_path.name} does not list required file {norm!r}")
        if norm not in targets:
            targets.append(norm)
    for rel in targets:
        fpath = base_dir / pathlib.PurePosixPath(rel)
        if not fpath.is_file():
            raise UpdateError(f"file listed in {sums_path.name} is missing: {rel}")
        got = sha256_file(fpath)
        want = sums[rel]
        if got != want:
            raise UpdateError(f"SHA-256 mismatch for {rel}: got {got}, want {want}")
    return sums


def resolve_zstd_cmd(ctx: UpdateContext) -> list[str]:
    if ctx.zstd_cmd is not None:
        return list(ctx.zstd_cmd)
    exe = shutil.which("zstd")
    if not exe:
        raise UpdateError(
            "'zstd' binary is required to unpack .tar.zst bundles but was not found on PATH.\n"
            "Install it with: sudo apt-get install -y zstd"
        )
    return [exe, "-dc"]


def _normalize_tar_member_name(name: str) -> str:
    s = name
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    if not s or s == ".":
        return ""
    if s.startswith("/") or "\\" in s or "\x00" in s:
        raise UpdateError(f"unsafe tar archive path: {name!r}")
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise UpdateError(f"path traversal in tar archive member: {name!r}")
    return "/".join(parts)


def extract_tar_zst(
    archive_path: pathlib.Path,
    dest_dir: pathlib.Path,
    ctx: UpdateContext,
    *,
    required_prefix: str | None = None,
    allow_symlinks: bool = False,
    skip_symlinks: bool = False,
    max_total_bytes: int = MAX_ARCHIVE_EXTRACT_BYTES,
) -> list[str]:
    """Safely stream-extract a .tar.zst archive into dest_dir with strict member validation."""
    if not archive_path.is_file():
        raise UpdateError(f"archive not found: {archive_path}")
    zcmd = resolve_zstd_cmd(ctx) + [str(archive_path)]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()

    extracted: list[str] = []
    total_bytes = 0
    proc = subprocess.Popen(zcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    assert proc.stderr is not None
    err_exc: Exception | None = None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            for member in tf:
                rel = _normalize_tar_member_name(member.name)
                if not rel:
                    continue
                if required_prefix is not None:
                    is_ancestor_dir = member.isdir() and required_prefix.startswith(rel + "/")
                    if not is_ancestor_dir and rel != required_prefix and not rel.startswith(required_prefix + "/"):
                        raise UpdateError(
                            f"tar member {rel!r} in {archive_path.name} falls outside required prefix {required_prefix!r}"
                        )
                if member.ischr() or member.isblk() or member.isfifo() or member.islnk():
                    raise UpdateError(f"unsupported special tar member {rel!r} in {archive_path.name}")

                target = dest_dir / pathlib.PurePosixPath(rel)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if member.issym():
                    if skip_symlinks:
                        continue
                    if not allow_symlinks:
                        raise UpdateError(f"unexpected symlink member {rel!r} in {archive_path.name}")
                    link_target = member.linkname
                    if not link_target or "\x00" in link_target:
                        raise UpdateError(f"invalid symlink target for {rel!r}")
                    if link_target.startswith("/"):
                        raise UpdateError(f"absolute symlink target {link_target!r} rejected in {archive_path.name}")
                    resolved_link = (target.parent / link_target).resolve()
                    try:
                        resolved_link.relative_to(dest_resolved)
                    except ValueError as exc:
                        raise UpdateError(f"symlink escape {rel!r} -> {link_target!r} in {archive_path.name}") from exc
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.symlink(link_target, target)
                    extracted.append(rel)
                    continue
                if not member.isreg():
                    raise UpdateError(f"unsupported tar member type for {rel!r} in {archive_path.name}")
                if member.size < 0 or total_bytes + member.size > max_total_bytes:
                    raise UpdateError(f"archive {archive_path.name} exceeds extraction size limit ({max_total_bytes} bytes)")

                target.parent.mkdir(parents=True, exist_ok=True)
                # Ensure no intermediate symlink in staging directory.
                cur = dest_dir
                for part in pathlib.PurePosixPath(rel).parts[:-1]:
                    cur = cur / part
                    if cur.is_symlink():
                        raise UpdateError(f"symlink component in staging path: {rel!r}")

                src_fp = tf.extractfile(member)
                if src_fp is None:
                    raise UpdateError(f"failed to extract {rel!r} from {archive_path.name}")
                written = 0
                with target.open("wb") as out_fp:
                    while True:
                        buf = src_fp.read(CHUNK_SIZE)
                        if not buf:
                            break
                        written += len(buf)
                        total_bytes += len(buf)
                        if total_bytes > max_total_bytes:
                            raise UpdateError(
                                f"archive {archive_path.name} exceeded extraction size limit ({max_total_bytes} bytes)"
                            )
                        out_fp.write(buf)
                if written != member.size:
                    raise UpdateError(f"truncated tar member {rel!r} ({written}/{member.size})")
                if os.name == "posix":
                    os.chmod(target, member.mode & 0o777)
                extracted.append(rel)
    except Exception as exc:
        err_exc = exc
        with contextlib.suppress(OSError):
            proc.kill()
    finally:
        with contextlib.suppress(OSError):
            proc.stdout.close()
        stderr_data = b""
        with contextlib.suppress(OSError):
            stderr_data = proc.stderr.read()
        with contextlib.suppress(OSError):
            proc.stderr.close()
        rc = proc.wait()

    if err_exc is not None:
        if isinstance(err_exc, UpdateError):
            raise err_exc
        stderr_txt = stderr_data.decode("utf-8", errors="replace").strip()
        raise UpdateError(f"failed to unpack {archive_path.name}: {err_exc}{f' ({stderr_txt})' if stderr_txt else ''}") from err_exc
    if rc != 0:
        stderr_txt = stderr_data.decode("utf-8", errors="replace").strip()
        raise UpdateError(f"zstd decompression failed for {archive_path.name} (rc={rc}): {stderr_txt}")
    return extracted


_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie"}
)


def _url_origin(url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
    return (scheme, host, port)


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: str) -> Any:
        resolved_newurl = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(resolved_newurl)
        if parsed.scheme.lower() != "https":
            raise UpdateError(f"refusing non-HTTPS redirect to {newurl!r}")
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved_newurl)
        if new_req is not None and _url_origin(req.full_url) != _url_origin(resolved_newurl):
            for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_dict.keys()):
                    if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                        del hdr_dict[key]
        return new_req


def _https_open(url: str, *, accept: str = "application/octet-stream", timeout: int = 30) -> Any:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise UpdateError(f"refusing non-HTTPS URL: {url!r}")
    headers = {
        "User-Agent": "headless-update/1 (+https://github.com/dbech/headless-phone)",
        "Accept": accept,
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token and parsed.netloc.lower() == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    return opener.open(req, timeout=timeout)


def fetch_github_release(repo: str, release: str = "latest", *, prerelease: bool = False) -> dict[str, Any]:
    if not REPO_RE.fullmatch(repo):
        raise UpdateError(f"invalid GitHub repository {repo!r} (expected owner/repo)")
    if release != "latest" and not RELEASE_RE.fullmatch(release):
        raise UpdateError(f"invalid release tag {release!r}")

    if release == "latest" and prerelease:
        url = f"https://api.github.com/repos/{repo}/releases?per_page=20"
    elif release == "latest":
        url = f"https://api.github.com/repos/{repo}/releases/latest"
    else:
        url = f"https://api.github.com/repos/{repo}/releases/tags/{urllib.parse.quote(release, safe='')}"

    try:
        with _https_open(url, accept="application/vnd.github+json", timeout=30) as resp:
            payload = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub Releases API returned HTTP {exc.code} for {url}") from exc
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        raise UpdateError(f"failed to query GitHub Releases API ({url}): {exc}") from exc

    if isinstance(payload, list):
        for rel in payload:
            if isinstance(rel, dict) and not rel.get("draft"):
                return rel
        raise UpdateError(f"no published release found in {repo}")
    if not isinstance(payload, dict) or "tag_name" not in payload:
        raise UpdateError(f"unexpected GitHub Releases API response from {url}")
    return payload


def download_https_verified(
    url: str,
    dest_path: pathlib.Path,
    expected_sha256: str | None = None,
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> str:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f".{dest_path.name}.{os.getpid()}.{secrets.token_hex(4)}.dl"
    h = hashlib.sha256()
    total = 0
    try:
        with _https_open(url, timeout=60) as resp, tmp_path.open("wb") as out_fp:
            while True:
                buf = resp.read(CHUNK_SIZE)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    raise UpdateError(f"download {url} exceeded maximum size ({max_bytes} bytes)")
                h.update(buf)
                out_fp.write(buf)
            out_fp.flush()
            os.fsync(out_fp.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise

    got_sha = h.hexdigest()
    if expected_sha256 is not None and got_sha != expected_sha256.lower():
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise UpdateError(
            f"SHA-256 verification failed for downloaded asset {dest_path.name}: "
            f"got {got_sha}, want {expected_sha256.lower()}"
        )
    os.replace(tmp_path, dest_path)
    return got_sha


# ---------------------------------------------------------------------------
# Hardened Raw Partition Backup, Write, Scrub & Read-Back Verification
# ---------------------------------------------------------------------------


def _flush_block_device(fd: int) -> None:
    st = os.fstat(fd)
    flushed = False
    if fcntl is not None and stat.S_ISBLK(st.st_mode):
        try:
            fcntl.ioctl(fd, BLKFLSBUF)
            flushed = True
        except OSError:
            flushed = False
    if not flushed and hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
        with contextlib.suppress(OSError):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


def backup_partition_to_file(
    part_path: pathlib.Path,
    dest_path: pathlib.Path,
    *,
    require_blkdev: bool = True,
) -> dict[str, Any]:
    """Read an entire raw partition into dest_path with fsync and SHA-256 verification."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f".{dest_path.name}.{os.getpid()}.{secrets.token_hex(4)}.bak"
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(str(part_path), flags)
    try:
        st = os.fstat(fd)
        if require_blkdev and not stat.S_ISBLK(st.st_mode):
            raise PartitionWriteError(f"{part_path} is not a block device")
        bootctrl._lock_fd(fd, shared=True)
        part_size = bootctrl.get_block_device_size(fd)
        if part_size <= 0:
            raise PartitionWriteError(f"invalid partition size ({part_size}) for {part_path}")

        os.lseek(fd, 0, os.SEEK_SET)
        h = hashlib.sha256()
        copied = 0
        with tmp_path.open("wb") as out_fp:
            while copied < part_size:
                to_read = min(CHUNK_SIZE, part_size - copied)
                buf = os.read(fd, to_read)
                if not buf:
                    break
                h.update(buf)
                out_fp.write(buf)
                copied += len(buf)
            out_fp.flush()
            os.fsync(out_fp.fileno())
        if copied != part_size:
            raise PartitionWriteError(f"short read backing up {part_path} ({copied}/{part_size})")
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    finally:
        bootctrl._unlock_fd(fd)
        os.close(fd)

    digest = h.hexdigest()
    os.replace(tmp_path, dest_path)
    _fsync_dir(dest_path.parent, strict=True)
    # Re-verify written backup file SHA-256 before trusting it as our rollback safety net.
    if sha256_file(dest_path) != digest:
        raise PartitionWriteError(f"backup verification mismatch for {dest_path}")
    return {"file": dest_path.name, "size": part_size, "sha256": digest}


def write_partition_verified(
    part_path: pathlib.Path,
    image_path: pathlib.Path,
    expected_sha256: str,
    *,
    require_blkdev: bool = True,
    scrub_tail: bool = True,
    write_hook: Callable[[pathlib.Path, int, int], None] | None = None,
    post_write_hook: Callable[[pathlib.Path, int], None] | None = None,
) -> dict[str, Any]:
    """Write image_path to raw partition part_path with O_DSYNC, AVBf tail scrub, BLKFLSBUF, and SHA-256 read-back."""
    if not image_path.is_file():
        raise PartitionWriteError(f"image file missing: {image_path}")
    img_size = image_path.stat().st_size
    if img_size <= 0:
        raise PartitionWriteError(f"image file is empty: {image_path}")

    flags = os.O_RDWR | getattr(os, "O_DSYNC", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(part_path), flags)
    try:
        st = os.fstat(fd)
        if require_blkdev and not stat.S_ISBLK(st.st_mode):
            raise PartitionWriteError(f"{part_path} is not a block device")
        bootctrl._lock_fd(fd, shared=False)
        part_size = bootctrl.get_block_device_size(fd)
        if img_size > part_size:
            raise PartitionWriteError(
                f"{image_path.name} ({img_size} bytes) exceeds partition {part_path} ({part_size} bytes)"
            )

        # 1. Stream image payload to offset 0.
        os.lseek(fd, 0, os.SEEK_SET)
        written_total = 0
        with image_path.open("rb") as src_fp:
            while True:
                buf = src_fp.read(CHUNK_SIZE)
                if not buf:
                    break
                if write_hook is not None:
                    write_hook(part_path, written_total, len(buf))
                n = bootctrl._write_all_at(fd, written_total, buf)
                if n != len(buf):
                    raise PartitionWriteError(f"short write to {part_path} at offset {written_total} ({n}/{len(buf)})")
                written_total += n
        if written_total != img_size:
            raise PartitionWriteError(f"incomplete write to {part_path} ({written_total}/{img_size})")

        # 2. Zero trailing aligned tail AND partition-end AVBf footer region.
        if scrub_tail and img_size < part_size:
            aligned_end = min(part_size, ((img_size + TAIL_SCRUB_ALIGN - 1) // TAIL_SCRUB_ALIGN) * TAIL_SCRUB_ALIGN + TAIL_SCRUB_ALIGN)
            tail_ranges: list[tuple[int, int]] = [(img_size, aligned_end)]
            end_start = max(img_size, part_size - TAIL_SCRUB_ALIGN)
            if end_start < part_size:
                if end_start <= aligned_end:
                    tail_ranges = [(img_size, part_size)]
                else:
                    tail_ranges.append((end_start, part_size))
            zero_chunk = b"\x00" * 65536
            for r_start, r_end in tail_ranges:
                off = r_start
                while off < r_end:
                    zlen = min(len(zero_chunk), r_end - off)
                    n = bootctrl._write_all_at(fd, off, zero_chunk[:zlen])
                    if n != zlen:
                        raise PartitionWriteError(f"short tail-scrub write on {part_path} at offset {off}")
                    off += n

        # 3. Sync media + drop kernel block buffer cache before read-back verification.
        os.fsync(fd)
        if post_write_hook is not None:
            post_write_hook(part_path, fd)
        _flush_block_device(fd)

        # 4. Read back exact image bytes and verify SHA-256.
        os.lseek(fd, 0, os.SEEK_SET)
        h = hashlib.sha256()
        read_total = 0
        while read_total < img_size:
            to_read = min(CHUNK_SIZE, img_size - read_total)
            chunk = os.read(fd, to_read)
            if not chunk:
                break
            h.update(chunk)
            read_total += len(chunk)
        if read_total != img_size:
            raise PartitionWriteError(f"short read-back from {part_path} ({read_total}/{img_size})")
        got_sha = h.hexdigest()
        if got_sha != expected_sha256.lower():
            raise PartitionWriteError(
                f"read-back SHA-256 mismatch on {part_path}: got {got_sha}, want {expected_sha256.lower()}"
            )

        # 5. Confirm trailing regions do not start with stale AVBf footer magic.
        if scrub_tail and img_size < part_size:
            immediate_tail = bootctrl._read_exact_at(fd, img_size, min(64, part_size - img_size))
            if immediate_tail.startswith(bootimg.AVB_FOOTER_MAGIC):
                raise PartitionWriteError(f"stale AVBf magic detected at offset {img_size} on {part_path}")
            if part_size >= bootimg.AVB_FOOTER_SIZE and img_size <= part_size - bootimg.AVB_FOOTER_SIZE:
                end_footer = bootctrl._read_exact_at(fd, part_size - bootimg.AVB_FOOTER_SIZE, bootimg.AVB_FOOTER_SIZE)
                if end_footer.startswith(bootimg.AVB_FOOTER_MAGIC):
                    raise PartitionWriteError(f"stale AVBf footer detected at end of {part_path}")

        return {"partition_size": part_size, "image_size": img_size, "sha256": got_sha}
    finally:
        bootctrl._unlock_fd(fd)
        os.close(fd)


# ---------------------------------------------------------------------------
# Slot Inspection & Slot Policy Decision Engine
# ---------------------------------------------------------------------------


def inspect_slot_state(ctx: UpdateContext, slot_name: str, boot_device: str = "") -> dict[str, Any]:
    suffix = f"_{slot_name}"
    return bootimg.classify_slot(
        boot_path=resolve_partition(ctx, f"boot{suffix}", boot_device),
        init_boot_path=resolve_partition(ctx, f"init_boot{suffix}", boot_device),
        vendor_boot_path=resolve_partition(ctx, f"vendor_boot{suffix}", boot_device),
        vendor_kernel_boot_path=resolve_partition(ctx, f"vendor_kernel_boot{suffix}", boot_device),
    )


def inspect_vbmeta_slot(ctx: UpdateContext, slot_name: str, boot_device: str = "") -> dict[str, Any]:
    vb_path = resolve_partition(ctx, f"vbmeta_{slot_name}", boot_device)
    if vb_path is None:
        return {
            "valid": False,
            "path": None,
            "flags": None,
            "hashtree_disabled": False,
            "verification_disabled": False,
            "error": f"vbmeta_{slot_name} partition not found",
        }
    return bootimg.inspect_vbmeta(vb_path)


def inspect_bootctrl_state(ctx: UpdateContext, bc_cfg: dict[str, str]) -> dict[str, Any]:
    return bootctrl.inspect(
        bc_cfg.get("BOOTCTRL_BACKEND", "none"),
        boot_device=bc_cfg.get("BOOT_DEVICE", ""),
        device_path=ctx.bootctrl_device_path,
        require_blkdev=ctx.require_blkdev,
        sys_block=ctx.sysfs_dir / "class" / "block",
        dev_root=ctx.dev_dir,
    )


def _pending_ab_slot_switch(
    active_slot: str | None,
    bootctrl_state: dict[str, Any] | None,
) -> str | None:
    """Return pending target slot name ('a'/'b') if bootctrl active_slot disagrees with running slot."""
    if active_slot not in ("a", "b") or not bootctrl_state:
        return None
    bc_active = bootctrl_state.get("active_slot")
    if bc_active not in (0, 1):
        return None
    running_idx = 0 if active_slot == "a" else 1
    if bc_active != running_idx:
        return bootctrl.slot_to_name(bc_active)
    return None


def _bootctrl_unresolved_error(
    bootctrl_cfg: dict[str, str],
    bootctrl_state: dict[str, Any] | None,
) -> str | None:
    """Return a hard-block error when a configured bootctrl backend (!= 'none') is invalid or unresolved."""
    backend = (bootctrl_cfg.get("BOOTCTRL_BACKEND") or "none").strip()
    if backend == "none":
        return None
    if not bootctrl_state or not bootctrl_state.get("valid") or bootctrl_state.get("active_slot") not in (0, 1):
        detail = (bootctrl_state or {}).get("error") or f"active_slot={(bootctrl_state or {}).get('active_slot')!r}"
        return (
            f"configured bootctrl backend '{backend}' is invalid or unresolved ({detail}); "
            f"refusing boot partition writes until A/B metadata is healthy or recovered"
        )
    return None


def decide_slot_policy(
    *,
    requested_policy: str,
    active_slot: str | None,
    bootctrl_cfg: dict[str, str],
    bootctrl_state: dict[str, Any],
    bootloader: str | None,
    inactive_slot_info: dict[str, Any] | None,
    vbmeta_inactive: dict[str, Any] | None,
    running_kver: str,
    new_kver: str | None,
    allow_overwrite_android: bool = False,
    allow_same_kver: bool = False,
    allow_unconfirmed_current_slot: bool = False,
) -> dict[str, Any]:
    """Evaluate slot policy (auto | same-slot | inactive-ab) with fail-closed safety gates."""
    if requested_policy not in ("auto", "same-slot", "inactive-ab"):
        raise UpdateError(f"unsupported --slot-policy {requested_policy!r}")

    is_ab = active_slot in ("a", "b")
    other_slot_name = ("b" if active_slot == "a" else "a") if is_ab else None
    backend = bootctrl_cfg.get("BOOTCTRL_BACKEND", "none")
    allow_bl = bootctrl_cfg.get("BOOTCTRL_ALLOW_BOOTLOADERS", "")

    pending_slot = _pending_ab_slot_switch(active_slot, bootctrl_state)
    bc_unresolved_err = _bootctrl_unresolved_error(bootctrl_cfg, bootctrl_state)
    backend_enabled = backend in bootctrl.SUPPORTED_BACKENDS and bool(bootctrl_state.get("valid"))
    bl_ok, bl_reason = bootctrl.check_bootloader_allowlist(allow_bl, bootloader, allow_unverified=False)

    cur_slot_state = (bootctrl_state.get("slots") or {}).get(active_slot or "", {}) if is_ab else {}
    current_successful = bool(cur_slot_state.get("successful"))

    inactive_class = (inactive_slot_info or {}).get("classification", "unknown") if is_ab else "none"
    inactive_is_headless = inactive_class == "headless-phone"

    vb_valid = bool((vbmeta_inactive or {}).get("valid"))
    vb_avb_disabled = bool(vb_valid and (vbmeta_inactive or {}).get("verification_disabled"))

    distinct_kver = None if new_kver is None else (new_kver != running_kver)

    checks = {
        "is_ab": is_ab,
        "pending_slot_switch": pending_slot,
        "bootctrl_unresolved": bc_unresolved_err is not None,
        "backend_enabled": backend_enabled,
        "bootloader_allowed": bl_ok,
        "current_successful": current_successful,
        "inactive_is_headless": inactive_is_headless,
        "inactive_classification": inactive_class,
        "vbmeta_avb_disabled": vb_avb_disabled,
        "distinct_kver": distinct_kver,
    }

    if pending_slot is not None:
        pending_err = (
            f"pending A/B slot switch detected: running slot is '{active_slot}', "
            f"but bootctrl active slot is already '{pending_slot}'; "
            f"reboot into slot '{pending_slot}' or run `headless-update rollback` first"
        )
        return {
            "requested_policy": requested_policy,
            "selected_policy": "blocked",
            "target_slot": None,
            "target_suffix": "",
            "allowed": False,
            "error": pending_err,
            "reasons": [pending_err],
            "checks": checks,
        }

    if bc_unresolved_err is not None:
        return {
            "requested_policy": requested_policy,
            "selected_policy": "blocked",
            "target_slot": None,
            "target_suffix": "",
            "allowed": False,
            "error": bc_unresolved_err,
            "reasons": [bc_unresolved_err],
            "checks": checks,
        }

    if requested_policy == "same-slot":
        return {
            "requested_policy": "same-slot",
            "selected_policy": "same-slot",
            "target_slot": active_slot,
            "target_suffix": f"_{active_slot}" if is_ab else "",
            "allowed": True,
            "error": None,
            "reasons": ["explicitly requested --slot-policy same-slot (inactive slot preserved untouched)"],
            "checks": checks,
        }

    # Build human-readable blockers for inactive-ab.
    auto_blockers: list[str] = []
    if not is_ab:
        auto_blockers.append("device is non-A/B (no active _a/_b slot)")
    if not backend_enabled:
        bc_err = bootctrl_state.get("error") or f"BOOTCTRL_BACKEND={backend}"
        auto_blockers.append(f"bootctrl unavailable ({bc_err})")
    if not bl_ok:
        auto_blockers.append(f"bootloader not allowlisted ({bl_reason})")
    if is_ab and not current_successful:
        auto_blockers.append(f"current slot '{active_slot}' is not marked successful=1")
    if is_ab and not inactive_is_headless:
        auto_blockers.append(f"inactive slot '{other_slot_name}' classified as '{inactive_class}' (preserving it untouched)")
    if is_ab and not vb_avb_disabled:
        vb_err = (vbmeta_inactive or {}).get("error")
        if vb_err:
            auto_blockers.append(f"vbmeta_{other_slot_name} AVB check failed ({vb_err})")
        else:
            flags = (vbmeta_inactive or {}).get("flags")
            auto_blockers.append(f"vbmeta_{other_slot_name} has AVB verification enabled (flags={flags})")
    if distinct_kver is False:
        auto_blockers.append(f"new kernel release ({new_kver}) matches running kernel ({running_kver})")

    if requested_policy == "auto":
        if not auto_blockers and other_slot_name is not None:
            return {
                "requested_policy": "auto",
                "selected_policy": "inactive-ab",
                "target_slot": other_slot_name,
                "target_suffix": f"_{other_slot_name}",
                "allowed": True,
                "error": None,
                "reasons": [
                    f"all A/B criteria satisfied: inactive slot '{other_slot_name}' is headless-phone, "
                    f"vbmeta_{other_slot_name} AVB disabled, current slot '{active_slot}' successful=1, "
                    f"bootloader allowlisted, distinct kver"
                ],
                "checks": checks,
            }
        return {
            "requested_policy": "auto",
            "selected_policy": "same-slot",
            "target_slot": active_slot,
            "target_suffix": f"_{active_slot}" if is_ab else "",
            "allowed": True,
            "error": None,
            "reasons": auto_blockers,
            "checks": checks,
        }

    # Explicit --slot-policy inactive-ab: enforce hard gates + explicit-override gates.
    hard_errors: list[str] = []
    if not is_ab or other_slot_name is None:
        hard_errors.append("cannot use inactive-ab on a non-A/B device")
    if not backend_enabled:
        bc_err = bootctrl_state.get("error") or f"BOOTCTRL_BACKEND={backend}"
        hard_errors.append(f"cannot use inactive-ab when bootctrl is disabled/invalid ({bc_err})")
    if not bl_ok:
        hard_errors.append(f"cannot use inactive-ab without allowlisted bootloader ({bl_reason})")
    if is_ab and not vb_avb_disabled:
        vb_err = (vbmeta_inactive or {}).get("error")
        if vb_err:
            hard_errors.append(f"cannot use inactive-ab: vbmeta_{other_slot_name} invalid/unreadable ({vb_err})")
        else:
            hard_errors.append(
                f"cannot use inactive-ab: vbmeta_{other_slot_name} has AVB verification enabled "
                f"(disable AVB on slot '{other_slot_name}' via fastboot first)"
            )

    if is_ab and inactive_class in ("android", "unknown") and not allow_overwrite_android:
        hard_errors.append(
            f"refusing to overwrite inactive slot '{other_slot_name}' classified as '{inactive_class}' "
            f"(pass --allow-overwrite-android to confirm overwriting it)"
        )
    if is_ab and not current_successful and not allow_unconfirmed_current_slot:
        hard_errors.append(
            f"current slot '{active_slot}' is not marked successful=1 "
            f"(wait for headless-mark-boot-ok.service or pass --allow-unconfirmed-current-slot)"
        )
    if distinct_kver is False and not allow_same_kver:
        hard_errors.append(
            f"new kernel release '{new_kver}' matches running kernel '{running_kver}' "
            f"(sharing /lib/modules across A/B slots breaks rollback; use --slot-policy same-slot or pass --allow-same-kver)"
        )

    if hard_errors:
        return {
            "requested_policy": "inactive-ab",
            "selected_policy": "inactive-ab",
            "target_slot": other_slot_name,
            "target_suffix": f"_{other_slot_name}" if other_slot_name else "",
            "allowed": False,
            "error": "; ".join(hard_errors),
            "reasons": hard_errors,
            "checks": checks,
        }

    return {
        "requested_policy": "inactive-ab",
        "selected_policy": "inactive-ab",
        "target_slot": other_slot_name,
        "target_suffix": f"_{other_slot_name}",
        "allowed": True,
        "error": None,
        "reasons": [f"flashing inactive slot '{other_slot_name}' (slot_policy=inactive-ab)"],
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# Boot Bundle Validation & Pre-flight
# ---------------------------------------------------------------------------


def _validate_boot_images(
    plan: list[tuple[str, pathlib.Path]],
    expected_hdr_ver: int | None,
) -> dict[str, dict[str, Any]]:
    by_part = dict(plan)
    if "boot" not in by_part:
        raise UpdateError("boot bundle must include a 'boot' partition image")

    parsed: dict[str, dict[str, Any]] = {}
    for part, fpath in plan:
        try:
            info = bootimg.parse_boot_image_file(fpath)
        except (ValueError, OSError) as exc:
            raise UpdateError(f"invalid boot image {fpath.name}: {exc}") from exc
        parsed[part] = info
        if part == "boot":
            if info.get("format") != "boot":
                raise UpdateError(f"{fpath.name} is not an ANDROID! boot image")
            if int(info.get("kernel_size") or 0) <= 0:
                raise UpdateError(f"{fpath.name} has kernel_size=0")
        elif part == "init_boot":
            if info.get("format") != "boot" or info.get("header_version") != 4:
                raise UpdateError(f"{fpath.name} must be an ANDROID! Header v4 init_boot image")
            if int(info.get("kernel_size") or 0) != 0 or int(info.get("ramdisk_size") or 0) <= 0:
                raise UpdateError(f"{fpath.name} must be ramdisk-only (kernel_size=0, ramdisk_size>0)")
        elif part in ("vendor_boot", "vendor_kernel_boot"):
            if info.get("format") != "vendor_boot":
                raise UpdateError(f"{fpath.name} is not a valid VNDRBOOT image")
        elif part == "dtbo":
            if info.get("format") != "dtbo":
                raise UpdateError(f"{fpath.name} is not a valid DTBO image")

    boot_hdr = int(parsed["boot"]["header_version"])
    if expected_hdr_ver is not None and boot_hdr != expected_hdr_ver:
        raise UpdateError(
            f"boot-manifest.json declares boot_header_version={expected_hdr_ver}, "
            f"but boot.img is header_version={boot_hdr}"
        )
    if "init_boot" in parsed and boot_hdr != 4:
        raise UpdateError(f"init_boot requires boot header_version=4 (got {boot_hdr})")
    if "vendor_kernel_boot" in parsed and boot_hdr != 4:
        raise UpdateError(f"vendor_kernel_boot requires boot header_version=4 (got {boot_hdr})")
    for vpart in ("vendor_boot", "vendor_kernel_boot"):
        if vpart in parsed and int(parsed[vpart]["header_version"]) != boot_hdr:
            raise UpdateError(f"{vpart} header_version does not match boot header_version={boot_hdr}")

    boot_rd_size = int(parsed["boot"].get("ramdisk_size") or 0)
    if boot_hdr < 3:
        if boot_rd_size <= 0:
            raise UpdateError(f"Header v{boot_hdr} boot.img has ramdisk_size=0")
        if boot_hdr == 2 and int(parsed["boot"].get("dtb_size") or 0) <= 0:
            raise UpdateError("Header v2 boot.img has dtb_size=0")
    else:
        if "vendor_boot" not in parsed and "vendor_kernel_boot" not in parsed:
            raise UpdateError(f"Header v{boot_hdr} boot bundle missing vendor_boot/vendor_kernel_boot")
        if boot_rd_size == 0 and "init_boot" not in parsed:
            raise UpdateError(f"kernel-only Header v{boot_hdr} boot.img requires init_boot.img")
        if boot_rd_size > 0 and "init_boot" in parsed:
            raise UpdateError("boot.img carries a ramdisk alongside init_boot.img")
    return parsed


def inspect_boot_bundle_dir(
    bundle_dir: pathlib.Path,
    *,
    installed_device: str,
    allow_shell_mode: bool,
    ctx: UpdateContext,
) -> dict[str, Any]:
    """Strictly validate an unpacked boot bundle before touching any partition or module dir."""
    inner_sums_path = bundle_dir / "SHA256SUMS.txt"
    if not inner_sums_path.is_file():
        raise UpdateError("boot bundle is missing inner SHA256SUMS.txt")
    inner_sums = verify_sha256sums_file(bundle_dir, inner_sums_path, verify_all_listed=True)

    # Check device match across build-info.txt and boot-manifest.json.
    build_info = _read_kv_file(bundle_dir / "build-info.txt")
    device_sources: list[tuple[str, str]] = []
    if build_info.get("DEVICE"):
        device_sources.append(("build-info.txt", build_info["DEVICE"]))

    manifest_path = bundle_dir / "boot-manifest.json"
    plan: list[tuple[str, pathlib.Path]] = []
    expected_hdr_ver: int | None = None
    manifest_shell_mode: int | None = None
    manifest_kver: str | None = None

    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise UpdateError(f"invalid boot-manifest.json: {exc}") from exc
        if not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
            raise UpdateError("unsupported or invalid boot-manifest.json schema_version (expected 1)")
        if manifest.get("device"):
            device_sources.append(("boot-manifest.json", str(manifest["device"]).strip()))
        hdr_ver = manifest.get("boot_header_version")
        if type(hdr_ver) is not int or not (0 <= hdr_ver <= 4):
            raise UpdateError(f"invalid boot_header_version={hdr_ver!r} in boot-manifest.json")
        expected_hdr_ver = hdr_ver
        if type(manifest.get("shell_mode")) is int:
            manifest_shell_mode = manifest["shell_mode"]
        if isinstance(manifest.get("kernel_release"), str) and manifest["kernel_release"].strip():
            manifest_kver = manifest["kernel_release"].strip()

        entries = manifest.get("images")
        if not isinstance(entries, list) or not entries:
            raise UpdateError("boot-manifest.json has no images list")
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise UpdateError("malformed entry in boot-manifest.json")
            part = str(entry.get("partition", ""))
            fname = str(entry.get("file", ""))
            expected_sz = entry.get("size")
            if part not in ALLOWED_BOOT_PARTITIONS:
                raise UpdateError(f"unsupported partition {part!r} in boot-manifest.json")
            if part in seen:
                raise UpdateError(f"duplicate partition {part!r} in boot-manifest.json")
            if not fname or "/" in fname or "\\" in fname or fname in (".", ".."):
                raise UpdateError(f"unsafe filename {fname!r} in boot-manifest.json")
            if type(expected_sz) is not int or expected_sz <= 0:
                raise UpdateError(f"invalid size {expected_sz!r} for {part!r} in boot-manifest.json")
            fpath = bundle_dir / fname
            if not fpath.is_file():
                raise UpdateError(f"manifest image missing: {fname}")
            if fpath.stat().st_size != expected_sz:
                raise UpdateError(f"size mismatch for {fname} (manifest={expected_sz}, actual={fpath.stat().st_size})")
            if fname not in inner_sums:
                raise UpdateError(f"boot image {fname} is not covered by inner SHA256SUMS.txt")
            seen.add(part)
            plan.append((part, fpath))
    else:
        boot_img = bundle_dir / "boot.img"
        if not boot_img.is_file():
            raise UpdateError("boot bundle missing boot.img")
        for part, fname in (
            ("boot", "boot.img"),
            ("init_boot", "init_boot.img"),
            ("vendor_boot", "vendor_boot.img"),
            ("vendor_kernel_boot", "vendor_kernel_boot.img"),
            ("dtbo", "dtbo.img"),
        ):
            fp = bundle_dir / fname
            if fp.is_file():
                if fname not in inner_sums:
                    raise UpdateError(f"boot image {fname} is not covered by inner SHA256SUMS.txt")
                plan.append((part, fp))

    if not device_sources:
        raise UpdateError("boot bundle contains no device codename (missing build-info.txt DEVICE= and boot-manifest.json device)")
    for src_name, dev_val in device_sources:
        if dev_val != installed_device:
            raise UpdateError(
                f"device mismatch: bundle {src_name} is for {dev_val!r}, "
                f"but this device is {installed_device!r}"
            )

    parsed_images = _validate_boot_images(plan, expected_hdr_ver=expected_hdr_ver)

    # Check shell mode (refuse flashing a USB-ACM recovery shell image unless explicitly allowed).
    combined_cmdline = " ".join(
        str(parsed_images[p].get("cmdline") or "")
        for p in ("boot", "vendor_boot", "vendor_kernel_boot")
        if p in parsed_images
    ).strip()
    is_shell_mode = (manifest_shell_mode == 1) or bootimg.has_shell_mode_flag(combined_cmdline)
    if is_shell_mode and not allow_shell_mode:
        raise UpdateError(
            "boot bundle is built in USB-ACM recovery shell mode (headless.shell=1 / shell_mode=1); "
            "refusing to flash over headless server (pass --allow-shell-mode to override)"
        )

    # Locate & validate modules-<kver>.tar.zst and confirm modules.dep is inside.
    mod_candidates = sorted(p for p in bundle_dir.iterdir() if p.is_file() and MODULES_TAR_RE.fullmatch(p.name))
    if len(mod_candidates) != 1:
        raise UpdateError(
            f"boot bundle must contain exactly one modules-<kver>.tar.zst (found {[p.name for p in mod_candidates]})"
        )
    mod_tar = mod_candidates[0]
    if mod_tar.name not in inner_sums:
        raise UpdateError(f"{mod_tar.name} is not covered by inner SHA256SUMS.txt")
    m_kver = MODULES_TAR_RE.fullmatch(mod_tar.name)
    assert m_kver is not None
    new_kver = m_kver.group(1)
    if not KVER_RE.fullmatch(new_kver):
        raise UpdateError(f"invalid kernel release string: {new_kver!r}")
    if manifest_kver and manifest_kver != new_kver:
        raise UpdateError(f"kernel release mismatch: boot-manifest.json has {manifest_kver!r}, modules tar has {new_kver!r}")
    if build_info.get("KERNEL_RELEASE") and build_info["KERNEL_RELEASE"] != new_kver:
        raise UpdateError(
            f"kernel release mismatch: build-info.txt has {build_info['KERNEL_RELEASE']!r}, modules tar has {new_kver!r}"
        )

    # Extract modules archive into staging subdir inside bundle_dir to verify integrity & modules.dep upfront.
    mod_stage = bundle_dir / ".staged-modules"
    mod_prefix = f"lib/modules/{new_kver}"
    extracted_mods = extract_tar_zst(
        mod_tar,
        mod_stage,
        ctx,
        required_prefix="lib/modules",
        allow_symlinks=False,
    )
    dep_rel = f"{mod_prefix}/modules.dep"
    if dep_rel not in extracted_mods or not (mod_stage / pathlib.PurePosixPath(dep_rel)).is_file():
        raise UpdateError(f"{mod_tar.name} is missing required {dep_rel}")
    # Ensure modules tar does not contain unexpected sibling kver trees.
    mod_tree_root = mod_stage / "lib" / "modules"
    subdirs = [p.name for p in mod_tree_root.iterdir() if p.is_dir()] if mod_tree_root.is_dir() else []
    if subdirs != [new_kver]:
        raise UpdateError(f"{mod_tar.name} contains unexpected module directories {subdirs} (expected [{new_kver!r}])")

    images_meta = [
        {
            "partition": part,
            "file": fpath.name,
            "path": fpath,
            "size": fpath.stat().st_size,
            "sha256": inner_sums[fpath.name],
        }
        for part, fpath in plan
    ]

    return {
        "device": installed_device,
        "new_kver": new_kver,
        "shell_mode": is_shell_mode,
        "images": images_meta,
        "parsed_images": parsed_images,
        "modules_tar": mod_tar,
        "staged_modules_kver_dir": mod_tree_root / new_kver,
        "build_info": build_info,
    }


def _dirs_identical(dir_a: pathlib.Path, dir_b: pathlib.Path) -> bool:
    """Return True iff two real directory trees have identical paths, types, and file contents."""
    if not (dir_a.is_dir() and not dir_a.is_symlink() and dir_b.is_dir() and not dir_b.is_symlink()):
        return False

    def _snapshot(root: pathlib.Path) -> dict[str, tuple[str, Any]]:
        snap: dict[str, tuple[str, Any]] = {}
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                snap[rel] = ("symlink", os.readlink(p))
            elif p.is_dir():
                snap[rel] = ("dir", None)
            elif p.is_file():
                snap[rel] = ("file", (p.stat().st_size, sha256_file(p)))
            else:
                snap[rel] = ("other", None)
        return snap

    try:
        return _snapshot(dir_a) == _snapshot(dir_b)
    except OSError:
        return False


def _replace_dir_atomic(
    staged_kver_dir: pathlib.Path,
    modules_root: pathlib.Path,
    kver: str,
) -> None:
    """Install or atomically swap /lib/modules/<kver> from staged_kver_dir with cleanup on copy error."""
    modules_root.mkdir(parents=True, exist_ok=True)
    target = modules_root / kver
    # Stage onto same filesystem as modules_root so os.replace is atomic!
    local_stage = modules_root / f".headless-update-{kver}.{os.getpid()}.{secrets.token_hex(4)}.new"
    old_tmp = modules_root / f".headless-update-{kver}.{os.getpid()}.{secrets.token_hex(4)}.old"
    if local_stage.exists():
        shutil.rmtree(local_stage)
    try:
        shutil.copytree(staged_kver_dir, local_stage, symlinks=False)
        _sync_tree(local_stage)
    except BaseException:
        with contextlib.suppress(OSError):
            if local_stage.exists():
                shutil.rmtree(local_stage)
        raise

    moved_old = False
    try:
        if target.exists():
            os.replace(target, old_tmp)
            moved_old = True
        os.replace(local_stage, target)
        _fsync_dir(modules_root, strict=True)
    except BaseException:
        if moved_old and old_tmp.exists() and not target.exists():
            with contextlib.suppress(OSError):
                os.replace(old_tmp, target)
                _fsync_dir(modules_root)
        with contextlib.suppress(OSError):
            if local_stage.exists():
                shutil.rmtree(local_stage)
        raise
    else:
        if moved_old and old_tmp.exists():
            shutil.rmtree(old_tmp, ignore_errors=True)


def _swap_modules_dir(
    staged_kver_dir: pathlib.Path,
    modules_root: pathlib.Path,
    kver: str,
) -> None:
    """Install or atomically swap /lib/modules/<kver> from staged_kver_dir."""
    _replace_dir_atomic(staged_kver_dir, modules_root, kver)


# ---------------------------------------------------------------------------
# System Overlay Validation, Atomic Replace, 3-Way Conffiles & Services
# ---------------------------------------------------------------------------


def validate_managed_path(path_str: str) -> tuple[bool, str]:
    """Validate an absolute POSIX target path against strict allowlist, denylist, and traversal rules."""
    if not isinstance(path_str, str) or not path_str.startswith("/"):
        return False, f"path must be an absolute POSIX path: {path_str!r}"
    if "\x00" in path_str or "\\" in path_str or "//" in path_str or path_str.endswith("/"):
        return False, f"non-canonical or unsafe path: {path_str!r}"
    parts = path_str.lstrip("/").split("/")
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False, f"path traversal component in {path_str!r}"

    if path_str in SYSTEM_DENYLIST_EXACT:
        return False, f"path {path_str!r} is protected by denylist"
    for deny_pref in SYSTEM_DENYLIST_PREFIXES:
        if path_str.startswith(deny_pref) or path_str == deny_pref.rstrip("/"):
            return False, f"path {path_str!r} is protected by denylist prefix {deny_pref!r}"

    if not any(path_str.startswith(allow_pref) for allow_pref in SYSTEM_ALLOWLIST_PREFIXES):
        return False, f"path {path_str!r} is outside managed system allowlist"

    return True, "ok"


def _resolve_under_root(root_dir: pathlib.Path, abs_posix_path: str) -> pathlib.Path:
    rel = abs_posix_path.lstrip("/")
    return root_dir / pathlib.PurePosixPath(rel)


def check_no_symlink_escape(root_dir: pathlib.Path, abs_posix_path: str) -> tuple[bool, str]:
    """Verify no existing intermediate directory component under root_dir is a symlink."""
    parts = pathlib.PurePosixPath(abs_posix_path.lstrip("/")).parts
    cur = root_dir
    for comp in parts[:-1]:
        cur = cur / comp
        if cur.is_symlink():
            return False, f"refusing symlink parent directory {cur} while targeting {abs_posix_path}"
    return True, "ok"


def _enforce_managed_write_target(
    root_dir: pathlib.Path,
    mpath: str,
    *,
    create_parent: bool = True,
) -> pathlib.Path:
    """Enforce managed-path allowlist & anti-symlink containment immediately before disk mutation."""
    ok_p, reason_p = validate_managed_path(mpath)
    if not ok_p:
        raise UpdateError(f"write-time managed path check failed for {mpath!r}: {reason_p}")
    ok_sym, reason_sym = check_no_symlink_escape(root_dir, mpath)
    if not ok_sym:
        raise UpdateError(reason_sym)

    dst = _resolve_under_root(root_dir, mpath)
    if create_parent:
        cur = root_dir
        for comp in pathlib.PurePosixPath(mpath.lstrip("/")).parts[:-1]:
            cur = cur / comp
            if cur.is_symlink():
                raise UpdateError(f"refusing symlink parent directory {cur} while targeting {mpath}")
            if not cur.exists():
                cur.mkdir(exist_ok=True)
            elif not cur.is_dir():
                raise UpdateError(f"non-directory parent component {cur} while targeting {mpath}")
        ok_sym2, reason_sym2 = check_no_symlink_escape(root_dir, mpath)
        if not ok_sym2:
            raise UpdateError(reason_sym2)

    root_resolved = root_dir.resolve()
    parent_resolved = dst.parent.resolve()
    try:
        rel_parent = parent_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise UpdateError(
            f"write-time containment escape: resolved parent {parent_resolved} lies outside {root_resolved} for {mpath!r}"
        ) from exc

    rel_parent_posix = rel_parent.as_posix()
    resolved_mpath = f"/{dst.name}" if rel_parent_posix in ("", ".") else f"/{rel_parent_posix}/{dst.name}"
    ok_res, reason_res = validate_managed_path(resolved_mpath)
    if not ok_res:
        raise UpdateError(
            f"write-time resolved path {resolved_mpath!r} (from {mpath!r}) rejected: {reason_res}"
        )
    return dst


DISABLED_OR_MASKED_UNIT_STATES: frozenset[str] = frozenset(
    {"disabled", "masked", "masked-runtime", "not-found", "bad"}
)
RESTARTABLE_UNIT_STATES: frozenset[str] = frozenset(
    {
        "enabled",
        "enabled-runtime",
        "static",
        "indirect",
        "generated",
        "transient",
        "alias",
        "linked",
        "linked-runtime",
    }
)


def _is_systemd_mask(dst: pathlib.Path) -> bool:
    if not dst.is_symlink():
        return False
    try:
        return os.readlink(dst) == "/dev/null"
    except OSError:
        return False


def _systemd_template_name(unit: str) -> str | None:
    if "@" not in unit:
        return None
    prefix, rest = unit.split("@", 1)
    dot = rest.rfind(".")
    if dot < 0:
        return None
    return f"{prefix}@{rest[dot:]}"


def _is_unit_masked_on_disk(ctx: UpdateContext, unit: str) -> bool:
    candidates = [unit]
    tmpl = _systemd_template_name(unit)
    if tmpl:
        candidates.append(tmpl)
    for name in candidates:
        if _is_systemd_mask(_resolve_under_root(ctx.root_dir, f"/etc/systemd/system/{name}")):
            return True
    return False


def _is_never_restart_unit(ctx: UpdateContext, unit: str, *, query_systemctl: bool = True) -> tuple[bool, str]:
    candidates: set[str] = {unit}
    tmpl = _systemd_template_name(unit)
    if tmpl:
        candidates.add(tmpl)

    # Follow on-disk symlink aliases under /etc/systemd/system/ (bounded against symlink cycles).
    cur_name = unit
    visited: set[str] = set()
    for _ in range(8):
        if cur_name in visited:
            break
        visited.add(cur_name)
        upath = _resolve_under_root(ctx.root_dir, f"/etc/systemd/system/{cur_name}")
        if not upath.is_symlink():
            break
        try:
            raw_tgt = os.readlink(upath)
        except OSError:
            break
        if raw_tgt == "/dev/null":
            break
        base = os.path.basename(raw_tgt.replace("\\", "/"))
        if not base:
            break
        candidates.add(base)
        base_tmpl = _systemd_template_name(base)
        if base_tmpl:
            candidates.add(base_tmpl)
        if base == cur_name:
            break
        cur_name = base

    hit = sorted(candidates & NEVER_RESTART_SERVICES)
    if hit:
        return True, f"matches protected unit {hit}"

    if query_systemctl:
        show = ctx.run_cmd(
            ["systemctl", "show", "-p", "Id,Names", "--value", unit],
            capture_output=True,
            text=True,
            check=False,
        )
        if show.returncode == 0 and show.stdout:
            for tok in show.stdout.split():
                tok = tok.strip()
                if not tok:
                    continue
                candidates.add(tok)
                tok_tmpl = _systemd_template_name(tok)
                if tok_tmpl:
                    candidates.add(tok_tmpl)
            hit = sorted(candidates & NEVER_RESTART_SERVICES)
            if hit:
                return True, f"matches protected unit alias {hit}"

    return False, ""


def _parse_file_mode(raw_mode: Any) -> int:
    if isinstance(raw_mode, int) and not isinstance(raw_mode, bool):
        mode = raw_mode
    elif isinstance(raw_mode, str) and re.fullmatch(r"0?[0-7]{3,4}", raw_mode.strip()):
        mode = int(raw_mode.strip(), 8)
    else:
        raise UpdateError(f"invalid file mode {raw_mode!r} in system-manifest.json")
    if mode & 0o6000:
        raise UpdateError(f"setuid/setgid mode bits forbidden in system-manifest.json: 0o{mode:04o}")
    if not (0 <= mode <= 0o1777):
        raise UpdateError(f"out-of-range file mode 0o{mode:04o} in system-manifest.json")
    return mode


def _validate_unit_list(raw_list: Any, field_name: str) -> list[str]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise UpdateError(f"{field_name} in system-manifest.json must be a list")
    out: list[str] = []
    for item in raw_list:
        if not isinstance(item, str) or not UNIT_NAME_RE.fullmatch(item):
            raise UpdateError(f"invalid systemd unit name {item!r} in {field_name}")
        if item not in out:
            out.append(item)
    return out


def validate_system_bundle_dir(
    bundle_dir: pathlib.Path,
    *,
    installed_device: str,
    ctx: UpdateContext,
) -> dict[str, Any]:
    """Strictly validate an unpacked system bundle (system-manifest.json schema v1 + payload files)."""
    inner_sums_path = bundle_dir / "SHA256SUMS.txt"
    if inner_sums_path.is_file():
        verify_sha256sums_file(bundle_dir, inner_sums_path, verify_all_listed=True)

    manifest_path = bundle_dir / "system-manifest.json"
    if not manifest_path.is_file():
        raise UpdateError("system bundle is missing system-manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UpdateError(f"invalid system-manifest.json: {exc}") from exc

    if not isinstance(manifest, dict):
        raise UpdateError("system-manifest.json must be a JSON object")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
        raise UpdateError(f"unsupported system-manifest.json schema_version={manifest.get('schema_version')!r} (expected 1)")

    dev = str(manifest.get("device") or "").strip()
    if not dev:
        raise UpdateError("system-manifest.json missing device codename")
    if dev != installed_device:
        raise UpdateError(f"device mismatch: system bundle is for {dev!r}, but this device is {installed_device!r}")

    version = str(manifest.get("version") or "").strip()
    if not version:
        raise UpdateError("system-manifest.json missing version")

    payload_prefix = str(manifest.get("payload_prefix", "payload")).strip()
    if payload_prefix in ("", "."):
        payload_root = bundle_dir
    else:
        if payload_prefix.startswith("/") or "\\" in payload_prefix or ".." in pathlib.PurePosixPath(payload_prefix).parts:
            raise UpdateError(f"unsafe payload_prefix in system-manifest.json: {payload_prefix!r}")
        payload_root = bundle_dir / pathlib.PurePosixPath(payload_prefix)

    raw_files = manifest.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise UpdateError("system-manifest.json has empty or missing files list")

    validated_entries: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for entry in raw_files:
        if not isinstance(entry, dict):
            raise UpdateError("malformed file entry in system-manifest.json")
        mpath = entry.get("path")
        if not isinstance(mpath, str):
            raise UpdateError("file entry missing string 'path' in system-manifest.json")
        ok_p, reason_p = validate_managed_path(mpath)
        if not ok_p:
            raise UpdateError(f"rejected managed path in system-manifest.json: {reason_p}")
        if mpath in seen_paths:
            raise UpdateError(f"duplicate path {mpath!r} in system-manifest.json")
        ok_sym, reason_sym = check_no_symlink_escape(ctx.root_dir, mpath)
        if not ok_sym:
            raise UpdateError(reason_sym)

        etype = str(entry.get("type", "file"))
        if etype == "file":
            mode = _parse_file_mode(entry.get("mode", "0644"))
            want_sha = str(entry.get("sha256") or "").lower()
            if not re.fullmatch(r"[0-9a-f]{64}", want_sha):
                raise UpdateError(f"invalid sha256 for {mpath!r} in system-manifest.json")
            want_size = entry.get("size")
            if type(want_size) is not int or want_size < 0:
                raise UpdateError(f"invalid size for {mpath!r} in system-manifest.json")
            src_path = payload_root / pathlib.PurePosixPath(mpath.lstrip("/"))
            if not src_path.is_file() or src_path.is_symlink():
                raise UpdateError(f"staged payload file missing or symlink: {mpath}")
            actual_size = src_path.stat().st_size
            if actual_size != want_size:
                raise UpdateError(f"payload size mismatch for {mpath}: manifest={want_size}, actual={actual_size}")
            actual_sha = sha256_file(src_path)
            if actual_sha != want_sha:
                raise UpdateError(f"payload SHA-256 mismatch for {mpath}: got {actual_sha}, want {want_sha}")
            validated_entries.append(
                {
                    "path": mpath,
                    "type": "file",
                    "mode": f"{mode:04o}",
                    "mode_int": mode,
                    "sha256": want_sha,
                    "size": want_size,
                    "conffile": bool(entry.get("conffile")) or mpath.startswith("/etc/"),
                    "src_path": src_path,
                }
            )
        elif etype == "symlink":
            target = entry.get("target")
            if not isinstance(target, str) or not target or "\x00" in target or "\\" in target:
                raise UpdateError(f"invalid symlink target for {mpath!r} in system-manifest.json")
            # Resolve absolute or relative symlink target and verify it doesn't point to a denylisted path.
            if target.startswith("/"):
                resolved_target = os.path.normpath(target).replace("\\", "/")
            else:
                parent_posix = os.path.dirname(mpath)
                resolved_target = os.path.normpath(os.path.join(parent_posix, target)).replace("\\", "/")
            ok_t, reason_t = validate_managed_path(resolved_target)
            if not ok_t:
                raise UpdateError(f"symlink {mpath!r} -> {target!r} resolves outside allowlist ({reason_t})")
            dst_on_disk = _resolve_under_root(ctx.root_dir, mpath)
            if dst_on_disk.is_dir() and not dst_on_disk.is_symlink():
                raise UpdateError(
                    f"symlink entry {mpath!r} conflicts with existing directory on disk: {dst_on_disk}"
                )
            validated_entries.append(
                {
                    "path": mpath,
                    "type": "symlink",
                    "target": target,
                }
            )
        else:
            raise UpdateError(f"unsupported file type {etype!r} for {mpath!r} in system-manifest.json")
        seen_paths.add(mpath)

    # Static manifest path-prefix conflict validation: reject any entry that is an ancestor directory
    # of another entry (e.g. symlink /usr/local/lib/escape + file /usr/local/lib/escape/pwned).
    for mpath in sorted(seen_paths):
        parts = mpath.lstrip("/").split("/")
        for depth in range(1, len(parts)):
            anc = "/" + "/".join(parts[:depth])
            if anc in seen_paths:
                raise UpdateError(
                    f"conflicting manifest paths in system-manifest.json: "
                    f"{anc!r} is an ancestor directory of {mpath!r}"
                )

    default_enabled = _validate_unit_list(manifest.get("default_enabled_services"), "default_enabled_services")
    live_restart = _validate_unit_list(manifest.get("live_restart_services"), "live_restart_services")

    return {
        "schema_version": 1,
        "device": dev,
        "version": version,
        "git_sha": str(manifest.get("git_sha") or ""),
        "built_at": str(manifest.get("built_at") or ""),
        "files": validated_entries,
        "default_enabled_services": default_enabled,
        "live_restart_services": live_restart,
    }


def atomic_write_bytes(
    dst: pathlib.Path,
    data: bytes,
    mode: int,
    *,
    strict_dir_fsync: bool = False,
) -> None:
    """ETXTBSY-safe atomic file write: same-dir temp -> chmod/chown -> fsync -> os.replace."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_dir() and not dst.is_symlink():
        raise UpdateError(f"cannot replace directory {dst} with a regular file")
    tmp = dst.parent / f".headless-update.{dst.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        written = bootctrl._write_all_at(fd, 0, data)
        if written != len(data):
            raise UpdateError(f"short write staging {dst} ({written}/{len(data)})")
        if os.name == "posix":
            os.fchmod(fd, mode)
            if _is_posix_root():
                os.fchown(fd, 0, 0)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.close(fd)
    os.replace(tmp, dst)
    _fsync_dir(dst.parent, strict=strict_dir_fsync)


def atomic_write_symlink(dst: pathlib.Path, target: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_dir() and not dst.is_symlink():
        raise UpdateError(f"cannot replace directory {dst} with a symlink")
    tmp = dst.parent / f".headless-update.{dst.name}.{os.getpid()}.{secrets.token_hex(4)}.lnk"
    try:
        os.symlink(target, tmp)
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
    except Exception:
        with contextlib.suppress(OSError):
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
        raise


def load_installed_system_manifest(ctx: UpdateContext) -> dict[str, Any] | None:
    p = ctx.state_dir / "installed-system-manifest.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _load_pending_enable_journal(ctx: UpdateContext) -> tuple[bool, int, set[str]]:
    """Return (file_exists, txn_seq, units) from pending-enable-services.json."""
    p = ctx.state_dir / "pending-enable-services.json"
    if not p.is_file():
        return False, 0, set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True, 0, set()
    if not isinstance(data, dict):
        return True, 0, set()
    raw_seq = data.get("txn_seq", 0)
    txn_seq = raw_seq if (isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0) else 0
    units: set[str] = set()
    if isinstance(data.get("units"), list):
        units = {str(u) for u in data["units"] if isinstance(u, str) and u}
    return True, txn_seq, units


def _save_pending_enable_services(ctx: UpdateContext, units: list[str], *, txn_seq: int) -> None:
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": 1,
        "txn_seq": int(txn_seq),
        "updated_at": _utc_now_iso(),
        "units": list(units),
    }
    try:
        atomic_write_bytes(
            ctx.state_dir / "pending-enable-services.json",
            (json.dumps(doc, indent=2) + "\n").encode("utf-8"),
            0o644,
            strict_dir_fsync=True,
        )
    except OSError as exc:
        raise UpdateError(f"failed to write pending-enable-services.json: {exc}") from exc


def _clear_pending_enable_services(ctx: UpdateContext, *, strict: bool = True) -> None:
    p = ctx.state_dir / "pending-enable-services.json"
    try:
        p.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        if strict:
            raise UpdateError(f"failed to clear {p}: {exc}") from exc
        return
    _fsync_dir(ctx.state_dir, strict=strict)


def _persist_installed_system_manifest(
    ctx: UpdateContext,
    sys_bundle: dict[str, Any],
    *,
    pending_enable_services: list[str] | None = None,
    enable_txn_seq: int = 0,
) -> None:
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    record_files: list[dict[str, Any]] = []
    for entry in sys_bundle["files"]:
        if entry["type"] == "file":
            record_files.append(
                {
                    "path": entry["path"],
                    "type": "file",
                    "mode": entry["mode"],
                    "sha256": entry["sha256"],
                    "size": entry["size"],
                    "conffile": entry["conffile"],
                }
            )
        else:
            record_files.append(
                {
                    "path": entry["path"],
                    "type": "symlink",
                    "target": entry["target"],
                }
            )
    doc = {
        "schema_version": 1,
        "device": sys_bundle["device"],
        "version": sys_bundle["version"],
        "git_sha": sys_bundle["git_sha"],
        "built_at": sys_bundle["built_at"],
        "installed_at": _utc_now_iso(),
        "files": record_files,
        "default_enabled_services": sys_bundle["default_enabled_services"],
        "pending_enable_services": list(pending_enable_services or []),
        "enable_txn_seq": int(enable_txn_seq),
        "live_restart_services": sys_bundle["live_restart_services"],
    }
    try:
        atomic_write_bytes(
            ctx.state_dir / "installed-system-manifest.json",
            (json.dumps(doc, indent=2) + "\n").encode("utf-8"),
            0o644,
            strict_dir_fsync=True,
        )
    except OSError as exc:
        raise UpdateError(f"failed to write installed-system-manifest.json: {exc}") from exc


def apply_system_bundle(
    ctx: UpdateContext,
    sys_bundle: dict[str, Any],
    *,
    overwrite_configs: bool = False,
    no_restart: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply validated system overlay with atomic replace, 3-way conffiles, orphan cleanup, and service mgmt."""
    prev_manifest = load_installed_system_manifest(ctx)
    prev_files_by_path: dict[str, dict[str, Any]] = {}
    if prev_manifest and isinstance(prev_manifest.get("files"), list):
        for item in prev_manifest["files"]:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                prev_files_by_path[item["path"]] = item

    prev_enabled_units: set[str] | None = None
    if prev_manifest and isinstance(prev_manifest.get("default_enabled_services"), list):
        prev_enabled_units = {str(u) for u in prev_manifest["default_enabled_services"] if isinstance(u, str)}

    prev_manifest_seq = 0
    if prev_manifest:
        raw_mseq = prev_manifest.get("enable_txn_seq", 0)
        if isinstance(raw_mseq, int) and not isinstance(raw_mseq, bool) and raw_mseq >= 0:
            prev_manifest_seq = raw_mseq

    prev_pending_journal_exists, prev_journal_seq, prev_pending_journal_units = _load_pending_enable_journal(ctx)
    prev_pending_enables: set[str] = set()
    if prev_manifest and isinstance(prev_manifest.get("pending_enable_services"), list):
        prev_pending_enables.update(str(u) for u in prev_manifest["pending_enable_services"] if isinstance(u, str))
    # Durable manifest completion is authoritative over any journal from the same or older
    # transaction (journal_seq <= prev_manifest_seq). Only fold in journal intent when the
    # journal belongs to a newer transaction whose manifest write did not complete.
    if prev_pending_journal_units and (prev_manifest is None or prev_journal_seq > prev_manifest_seq):
        prev_pending_enables.update(prev_pending_journal_units)

    # Track which unit files existed BEFORE we install new files (for first-time upgrade without prev manifest).
    preexisting_units: set[str] = set()
    for unit in sys_bundle["default_enabled_services"]:
        upath = _resolve_under_root(ctx.root_dir, f"/etc/systemd/system/{unit}")
        if upath.exists() or upath.is_symlink():
            preexisting_units.add(unit)

    # Compute services pending initial enable BEFORE installing any unit files, and persist
    # write-ahead intent durably with a monotonically increasing txn_seq so an early failure
    # never skips enabling new services while durable completion remains authoritative.
    if prev_enabled_units is not None:
        raw_units_to_enable = [
            u
            for u in sys_bundle["default_enabled_services"]
            if (u not in prev_enabled_units or u in prev_pending_enables)
        ]
    else:
        raw_units_to_enable = [
            u
            for u in sys_bundle["default_enabled_services"]
            if (u not in preexisting_units or u in prev_pending_enables)
        ]
    units_to_enable = [u for u in raw_units_to_enable if not _is_unit_masked_on_disk(ctx, u)]
    remaining_pending_enables = list(units_to_enable)
    cur_enable_txn_seq = max(prev_manifest_seq, prev_journal_seq) + (1 if units_to_enable else 0)

    if not dry_run and units_to_enable:
        _save_pending_enable_services(ctx, remaining_pending_enables, txn_seq=cur_enable_txn_seq)

    updated_files: list[str] = []
    unchanged_files: list[str] = []
    conffile_new_files: list[str] = []
    preserved_masks: list[str] = []
    removed_orphans: list[str] = []
    kept_modified_orphans: list[str] = []
    touched_udev = False
    touched_sysctl = False
    touched_tmpfiles = False
    touched_systemd = False

    new_paths = {e["path"] for e in sys_bundle["files"]}

    # 1. Install / update managed files and symlinks.
    for entry in sys_bundle["files"]:
        mpath = entry["path"]
        dst = _enforce_managed_write_target(ctx.root_dir, mpath, create_parent=False)
        if mpath.startswith("/etc/systemd/system/") and _is_systemd_mask(dst):
            preserved_masks.append(mpath)
            _warn(f"preserved systemd mask {mpath}")
            continue

        if entry["type"] == "symlink":
            cur_target: str | None = None
            if dst.is_symlink():
                with contextlib.suppress(OSError):
                    cur_target = os.readlink(dst)
            if cur_target == entry["target"]:
                unchanged_files.append(mpath)
                continue
            if not dry_run:
                dst = _enforce_managed_write_target(ctx.root_dir, mpath, create_parent=True)
                atomic_write_symlink(dst, entry["target"])
            updated_files.append(mpath)
            if mpath.startswith("/etc/systemd/"):
                touched_systemd = True
            continue

        # Regular file with 3-way conffile protection for /etc/ files.
        new_sha = entry["sha256"]
        mode_int = entry["mode_int"]
        is_conffile = bool(entry.get("conffile")) or mpath.startswith("/etc/")
        prev_entry = prev_files_by_path.get(mpath)
        old_sha = prev_entry.get("sha256") if (prev_entry and prev_entry.get("type", "file") == "file") else None

        exists = dst.exists() and not dst.is_symlink()
        cur_sha = sha256_file(dst) if (exists and dst.is_file()) else None

        if cur_sha == new_sha:
            if not dry_run and os.name == "posix":
                with contextlib.suppress(OSError):
                    os.chmod(dst, mode_int)
            unchanged_files.append(mpath)
            continue

        write_sidecar = False
        if is_conffile and cur_sha is not None and not overwrite_configs:
            # 3-way merge check: if user modified the file (or no previous manifest hash matches),
            # preserve user's config and write <path>.headless-new!
            if old_sha is None or cur_sha != old_sha:
                write_sidecar = True

        data = entry["src_path"].read_bytes()
        if write_sidecar:
            sidecar_path = mpath + ".headless-new"
            if not dry_run:
                sidecar_dst = _enforce_managed_write_target(ctx.root_dir, sidecar_path, create_parent=True)
                atomic_write_bytes(sidecar_dst, data, mode_int)
            else:
                _enforce_managed_write_target(ctx.root_dir, sidecar_path, create_parent=False)
            conffile_new_files.append(sidecar_path)
            _warn(f"preserved user-modified config {mpath}; wrote new default to {sidecar_path}")
        else:
            if not dry_run:
                dst = _enforce_managed_write_target(ctx.root_dir, mpath, create_parent=True)
                atomic_write_bytes(dst, data, mode_int)
            updated_files.append(mpath)
            if mpath.startswith("/etc/udev/rules.d/"):
                touched_udev = True
            elif mpath.startswith("/etc/sysctl.d/"):
                touched_sysctl = True
            elif mpath.startswith("/etc/tmpfiles.d/"):
                touched_tmpfiles = True
            elif mpath.startswith("/etc/systemd/"):
                touched_systemd = True

    # 2. Safe orphan cleanup (files present in previous manifest, absent from new manifest).
    for old_path, old_entry in sorted(prev_files_by_path.items()):
        if old_path in new_paths:
            continue
        ok_p, _ = validate_managed_path(old_path)
        if not ok_p:
            continue
        ok_sym, _ = check_no_symlink_escape(ctx.root_dir, old_path)
        if not ok_sym:
            continue
        dst = _resolve_under_root(ctx.root_dir, old_path)
        if not dst.exists() and not dst.is_symlink():
            continue
        if dst.is_dir() and not dst.is_symlink():
            continue
        if old_path.startswith("/etc/systemd/system/") and _is_systemd_mask(dst):
            kept_modified_orphans.append(old_path)
            preserved_masks.append(old_path)
            _warn(f"preserved systemd mask {old_path}")
            continue

        old_type = old_entry.get("type", "file")
        if old_path.startswith("/etc/"):
            if old_type == "file":
                if dst.is_symlink() or not dst.is_file():
                    kept_modified_orphans.append(old_path)
                    continue
                if sha256_file(dst) != old_entry.get("sha256"):
                    kept_modified_orphans.append(old_path)
                    _warn(f"keeping user-modified removed config {old_path}")
                    continue
            elif old_type == "symlink":
                if not dst.is_symlink() or os.readlink(dst) != old_entry.get("target"):
                    kept_modified_orphans.append(old_path)
                    continue

        if not dry_run:
            dst = _enforce_managed_write_target(ctx.root_dir, old_path, create_parent=False)
            dst.unlink()
            _fsync_dir(dst.parent)
            if old_path.startswith("/etc/systemd/"):
                touched_systemd = True
        removed_orphans.append(old_path)

    # 3. Persist updated manifest BEFORE running systemctl so retries recover cleanly after
    #    transient enable failures or crashes while still honoring prior administrator disables.
    newly_enabled: list[str] = []
    failed_enable: list[str] = []
    restarted: list[str] = []
    skipped_restart: list[str] = []

    if not dry_run:
        _persist_installed_system_manifest(
            ctx,
            sys_bundle,
            pending_enable_services=remaining_pending_enables,
            enable_txn_seq=cur_enable_txn_seq,
        )

    # 4. Systemd / udev / sysctl / tmpfiles management.
    if not dry_run:
        try:
            if touched_systemd or units_to_enable:
                res = ctx.run_cmd(["systemctl", "daemon-reload"], capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    _warn(f"systemctl daemon-reload returned rc={res.returncode}: {res.stderr.strip()}")
            for unit in units_to_enable:
                res = ctx.run_cmd(["systemctl", "enable", unit], capture_output=True, text=True, check=False)
                if res.returncode == 0:
                    newly_enabled.append(unit)
                    if unit in remaining_pending_enables:
                        remaining_pending_enables.remove(unit)
                else:
                    failed_enable.append(unit)
                    _warn(f"systemctl enable {unit} failed (rc={res.returncode}): {res.stderr.strip()}")
        except BaseException:
            if remaining_pending_enables != units_to_enable:
                with contextlib.suppress(OSError, UpdateError):
                    _persist_installed_system_manifest(
                        ctx,
                        sys_bundle,
                        pending_enable_services=remaining_pending_enables,
                        enable_txn_seq=cur_enable_txn_seq,
                    )
                with contextlib.suppress(OSError, UpdateError):
                    if remaining_pending_enables:
                        _save_pending_enable_services(ctx, remaining_pending_enables, txn_seq=cur_enable_txn_seq)
                    else:
                        _clear_pending_enable_services(ctx, strict=True)
            raise

        # Surface any completion-write failure instead of silently returning success with stale pending state.
        if remaining_pending_enables != units_to_enable:
            try:
                _persist_installed_system_manifest(
                    ctx,
                    sys_bundle,
                    pending_enable_services=remaining_pending_enables,
                    enable_txn_seq=cur_enable_txn_seq,
                )
            except (OSError, UpdateError) as exc:
                raise UpdateError(
                    f"failed to persist service enable completion state to installed-system-manifest.json: {exc}"
                ) from exc
        if remaining_pending_enables:
            if remaining_pending_enables != units_to_enable:
                try:
                    _save_pending_enable_services(ctx, remaining_pending_enables, txn_seq=cur_enable_txn_seq)
                except (OSError, UpdateError) as exc:
                    raise UpdateError(
                        f"failed to update pending-enable-services.json: {exc}"
                    ) from exc
        elif units_to_enable or prev_pending_journal_exists:
            try:
                _clear_pending_enable_services(ctx, strict=True)
            except (OSError, UpdateError) as exc:
                raise UpdateError(f"failed to clear pending-enable-services.json: {exc}") from exc
        if touched_udev:
            ctx.run_cmd(["udevadm", "control", "--reload-rules"], capture_output=True, text=True, check=False)
        if touched_sysctl:
            ctx.run_cmd(["sysctl", "--system"], capture_output=True, text=True, check=False)
        if touched_tmpfiles:
            ctx.run_cmd(["systemd-tmpfiles", "--create"], capture_output=True, text=True, check=False)

        if not no_restart:
            for unit in sys_bundle["live_restart_services"]:
                if _is_unit_masked_on_disk(ctx, unit):
                    skipped_restart.append(unit)
                    continue
                is_protected, _ = _is_never_restart_unit(ctx, unit, query_systemctl=True)
                if is_protected:
                    skipped_restart.append(unit)
                    continue
                if unit not in newly_enabled:
                    act = ctx.run_cmd(["systemctl", "is-active", "--quiet", unit], capture_output=True, text=True, check=False)
                    if act.returncode != 0:
                        skipped_restart.append(unit)
                        continue
                    en = ctx.run_cmd(["systemctl", "is-enabled", unit], capture_output=True, text=True, check=False)
                    en_lines = [ln.strip().lower() for ln in (en.stdout or "").splitlines() if ln.strip()]
                    en_state = en_lines[0] if en_lines else ""
                    if en_state in DISABLED_OR_MASKED_UNIT_STATES:
                        skipped_restart.append(unit)
                        continue
                    if en.returncode != 0 and en_state not in RESTARTABLE_UNIT_STATES:
                        skipped_restart.append(unit)
                        continue
                rst = ctx.run_cmd(["systemctl", "restart", unit], capture_output=True, text=True, check=False)
                if rst.returncode == 0:
                    restarted.append(unit)
                else:
                    _warn(f"systemctl restart {unit} failed (rc={rst.returncode}): {rst.stderr.strip()}")
    else:
        newly_enabled = list(units_to_enable)
        if not no_restart:
            for unit in sys_bundle["live_restart_services"]:
                if _is_unit_masked_on_disk(ctx, unit):
                    skipped_restart.append(unit)
                    continue
                is_protected, _ = _is_never_restart_unit(ctx, unit, query_systemctl=False)
                if is_protected:
                    skipped_restart.append(unit)
                else:
                    restarted.append(unit)

    return {
        "version": sys_bundle["version"],
        "updated_files": updated_files,
        "unchanged_files": unchanged_files,
        "conffile_new_files": conffile_new_files,
        "preserved_masks": preserved_masks,
        "removed_orphans": removed_orphans,
        "kept_modified_orphans": kept_modified_orphans,
        "newly_enabled_services": newly_enabled,
        "failed_enable_services": failed_enable,
        "restarted_services": restarted,
        "skipped_restart_services": skipped_restart,
    }


# ---------------------------------------------------------------------------
# Backups & Metadata Helpers
# ---------------------------------------------------------------------------


def _backup_sort_key(meta: Mapping[str, Any]) -> tuple[int, str, str, int]:
    raw_seq = meta.get("backup_seq", 0)
    bseq = raw_seq if (isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0) else 0
    created = str(meta.get("created_at") or "")
    bid = str(meta.get("backup_id") or "")
    m = re.fullmatch(r"(.+)-(\d+)", bid)
    if m:
        return (bseq, created, m.group(1), int(m.group(2)))
    return (bseq, created, bid, 1)


def _next_backup_seq(ctx: UpdateContext) -> int:
    max_seq = 0
    for rec in list_backups(ctx):
        val = rec.get("backup_seq", 0)
        if isinstance(val, int) and not isinstance(val, bool) and val > max_seq:
            max_seq = val
    for rec in (_load_last_update_record(ctx), _load_pending_update_record(ctx)):
        if isinstance(rec, dict):
            val = rec.get("backup_seq", 0)
            if isinstance(val, int) and not isinstance(val, bool) and val > max_seq:
                max_seq = val
    return max_seq + 1


def list_backups(ctx: UpdateContext) -> list[dict[str, Any]]:
    backups_root = ctx.state_dir / "backups"
    if not backups_root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for entry in sorted(backups_root.iterdir()):
        if not entry.is_dir():
            continue
        meta_path = entry / "backup-meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(meta, dict):
            meta.setdefault("backup_id", entry.name)
            meta["path"] = str(entry)
            out.append(meta)
    out.sort(key=_backup_sort_key, reverse=True)
    return out


def _allocate_backup_dir(ctx: UpdateContext, tag: str) -> tuple[str, pathlib.Path]:
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    backups_root = ctx.state_dir / "backups"
    backups_root.mkdir(parents=True, exist_ok=True)
    _fsync_dir(ctx.state_dir, strict=True)
    base_id = f"{_utc_stamp()}-{tag}"
    cand_id = base_id
    seq = 2
    while (backups_root / cand_id).exists():
        cand_id = f"{base_id}-{seq}"
        seq += 1
    bdir = backups_root / cand_id
    bdir.mkdir(mode=0o700)
    _fsync_dir(bdir, strict=True)
    _fsync_dir(backups_root, strict=True)
    return cand_id, bdir


def _write_backup_meta(backup_dir: pathlib.Path, meta: dict[str, Any]) -> None:
    clean = {k: v for k, v in meta.items() if k != "path"}
    atomic_write_bytes(
        backup_dir / "backup-meta.json",
        (json.dumps(clean, indent=2) + "\n").encode("utf-8"),
        0o644,
        strict_dir_fsync=True,
    )
    _fsync_dir(backup_dir.parent, strict=True)


def _save_last_update_record(ctx: UpdateContext, record: dict[str, Any]) -> None:
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in record.items() if k != "path"}
    atomic_write_bytes(
        ctx.state_dir / "last-update.json",
        (json.dumps(clean, indent=2) + "\n").encode("utf-8"),
        0o644,
        strict_dir_fsync=True,
    )


def _load_last_update_record(ctx: UpdateContext) -> dict[str, Any] | None:
    p = ctx.state_dir / "last-update.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _save_pending_update_record(ctx: UpdateContext, record: dict[str, Any]) -> None:
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in record.items() if k != "path"}
    atomic_write_bytes(
        ctx.state_dir / "pending-update.json",
        (json.dumps(clean, indent=2) + "\n").encode("utf-8"),
        0o644,
        strict_dir_fsync=True,
    )


def _load_pending_update_record(ctx: UpdateContext) -> dict[str, Any] | None:
    p = ctx.state_dir / "pending-update.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _clear_pending_update_record(ctx: UpdateContext, *, strict: bool = False) -> None:
    p = ctx.state_dir / "pending-update.json"
    try:
        p.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        if strict:
            raise UpdateError(f"failed to clear {p}: {exc}") from exc
        return
    _fsync_dir(ctx.state_dir, strict=strict)


def _save_pending_rollback_record(ctx: UpdateContext, record: dict[str, Any]) -> None:
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(
        ctx.state_dir / "pending-rollback.json",
        (json.dumps(record, indent=2) + "\n").encode("utf-8"),
        0o644,
        strict_dir_fsync=True,
    )


def _load_pending_rollback_record(ctx: UpdateContext) -> dict[str, Any] | None:
    p = ctx.state_dir / "pending-rollback.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _clear_pending_rollback_record(ctx: UpdateContext, *, strict: bool = False) -> None:
    p = ctx.state_dir / "pending-rollback.json"
    try:
        p.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        if strict:
            raise UpdateError(f"failed to clear {p}: {exc}") from exc
        return
    _fsync_dir(ctx.state_dir, strict=strict)


def _reconcile_pending_rollback(
    ctx: UpdateContext,
    bc_cfg: dict[str, str],
    *,
    dry_run: bool,
) -> bool:
    """Reconcile /lib/modules/<kver> against live bootctrl if an earlier same-kver A/B rollback exited abruptly."""
    rec = _load_pending_rollback_record(ctx)
    if rec is None:
        return False

    kver = str(rec.get("kver") or "")
    from_slot = str(rec.get("from_slot") or "")
    to_slot = str(rec.get("to_slot") or "")
    snap_name = rec.get("snapshot_dir_name")
    backup_id = rec.get("backup_id")
    mod_backup_name = rec.get("modules_backup_dir")
    had_existing = bool(rec.get("had_existing_mod_dir", True))

    if (
        not KVER_RE.fullmatch(kver)
        or from_slot not in ("a", "b")
        or to_slot not in ("a", "b")
        or from_slot == to_slot
    ):
        raise UpdateError(f"corrupt pending-rollback.json record in {ctx.state_dir}: {rec!r}")

    snap_path: pathlib.Path | None = None
    if snap_name is not None:
        if (
            not isinstance(snap_name, str)
            or "/" in snap_name
            or "\\" in snap_name
            or snap_name in ("", ".", "..")
        ):
            raise UpdateError(f"unsafe snapshot_dir_name {snap_name!r} in pending-rollback.json")
        snap_path = ctx.modules_dir / snap_name

    restore_src: pathlib.Path | None = None
    if (
        isinstance(backup_id, str)
        and BACKUP_ID_RE.fullmatch(backup_id)
        and isinstance(mod_backup_name, str)
        and "/" not in mod_backup_name
        and "\\" not in mod_backup_name
        and mod_backup_name not in ("", ".", "..")
    ):
        cand_src = ctx.state_dir / "backups" / backup_id / mod_backup_name
        if cand_src.is_dir():
            restore_src = cand_src

    bc_state = inspect_bootctrl_state(ctx, bc_cfg)
    live_idx = bc_state.get("active_slot") if isinstance(bc_state, dict) else None
    live_slot = bootctrl.slot_to_name(int(live_idx)) if live_idx in (0, 1) else None
    if live_slot not in (from_slot, to_slot):
        raise UpdateError(
            f"cannot reconcile interrupted same-kver A/B rollback ({from_slot} -> {to_slot}) "
            f"while bootctrl active slot is unresolved ({bc_state.get('error') or live_idx!r}); "
            f"preserving snapshot {snap_path}"
        )

    cur_mod_dst = ctx.modules_dir / kver
    if live_slot == from_slot:
        _warn(
            f"reconciling interrupted same-kver A/B rollback: bootctrl is still on slot '{from_slot}'; "
            f"restoring /lib/modules/{kver} from snapshot"
        )
        if not dry_run:
            with _defer_termination_signals():
                if snap_path is not None and snap_path.is_dir():
                    if not _dirs_identical(cur_mod_dst, snap_path):
                        _replace_dir_atomic(snap_path, ctx.modules_dir, kver)
                    else:
                        _sync_tree(cur_mod_dst)
                elif not had_existing:
                    if cur_mod_dst.exists() and not cur_mod_dst.is_symlink():
                        shutil.rmtree(cur_mod_dst)
                    _fsync_dir(ctx.modules_dir, strict=True)
                else:
                    raise UpdateError(
                        f"cannot reconcile interrupted A/B rollback for slot '{from_slot}': "
                        f"module snapshot missing ({snap_path})"
                    )
                # Clear journal durably BEFORE deleting the snapshot so an interruption mid-delete
                # can never re-run reconciliation against a partially deleted or missing snapshot.
                _clear_pending_rollback_record(ctx, strict=True)
                if snap_path is not None and snap_path.exists():
                    with contextlib.suppress(OSError):
                        shutil.rmtree(snap_path)
        return True

    # live_slot == to_slot: rollback slot switch already committed!
    _warn(
        f"reconciling interrupted same-kver A/B rollback: bootctrl already switched to slot '{to_slot}'; "
        f"ensuring /lib/modules/{kver} matches slot '{to_slot}'"
    )
    if not dry_run:
        with _defer_termination_signals():
            if restore_src is not None and restore_src.is_dir():
                if not _dirs_identical(cur_mod_dst, restore_src):
                    _replace_dir_atomic(restore_src, ctx.modules_dir, kver)
                else:
                    _sync_tree(cur_mod_dst)
            elif cur_mod_dst.is_dir() and not cur_mod_dst.is_symlink():
                _sync_tree(cur_mod_dst)
            elif ctx.modules_dir.is_dir():
                _fsync_dir(ctx.modules_dir, strict=True)
            # Clear journal durably BEFORE deleting the snapshot.
            _clear_pending_rollback_record(ctx, strict=True)
            if snap_path is not None and snap_path.exists():
                with contextlib.suppress(OSError):
                    shutil.rmtree(snap_path)
    return True


def _reconcile_uncommitted_pending_update(
    ctx: UpdateContext,
    pending_rec: dict[str, Any] | None,
    *,
    active_slot: str | None,
    live_active_slot: str | None,
    dry_run: bool,
) -> str | None:
    """Restore modules and discard a stale uncommitted inactive-ab pending-update.json.

    Returns the discarded backup_id (if any) when pending_rec represented an uncommitted
    inactive-ab transition whose bootctrl switch never happened; returns None otherwise.
    """
    if not isinstance(pending_rec, dict) or pending_rec.get("status") == "aborted":
        return None
    if active_slot not in ("a", "b") or live_active_slot != active_slot:
        return None
    rec_from = str(pending_rec.get("from_slot") or pending_rec.get("previous_active_slot") or "")
    rec_to = str(pending_rec.get("to_slot") or pending_rec.get("target_slot") or "")
    if rec_to == active_slot:
        return None

    _warn(
        f"reconciling stale uncommitted pending-update.json "
        f"({rec_from or '?'} -> {rec_to or '?'}; running and active slot is '{active_slot}')"
    )
    disc_bid = pending_rec.get("backup_id")
    disc_bid_str = disc_bid if isinstance(disc_bid, str) and disc_bid else None
    disc_dir: pathlib.Path | None = None
    if disc_bid_str and BACKUP_ID_RE.fullmatch(disc_bid_str):
        cand_dir = ctx.state_dir / "backups" / disc_bid_str
        if cand_dir.is_dir():
            disc_dir = cand_dir

    running_kver = str(pending_rec.get("running_kver") or "")
    new_kver = str(pending_rec.get("new_kver") or "")
    mod_backup_name = pending_rec.get("modules_backup_dir")
    pre_mod_backup_name = pending_rec.get("preexisting_modules_backup_dir")
    new_kver_existed_before = pending_rec.get("new_kver_existed_before")

    def _safe_child(parent: pathlib.Path | None, name: Any, field: str) -> pathlib.Path | None:
        if not name:
            return None
        if not isinstance(name, str) or "/" in name or "\\" in name or name in (".", ".."):
            raise UpdateError(f"unsafe {field} {name!r} in pending-update.json")
        if parent is None:
            raise UpdateError(f"backup directory missing for {field}={name!r} in pending-update.json")
        return parent / name

    mod_backup_src = _safe_child(disc_dir, mod_backup_name, "modules_backup_dir")
    pre_mod_backup_src = _safe_child(disc_dir, pre_mod_backup_name, "preexisting_modules_backup_dir")

    if mod_backup_src is not None:
        if not KVER_RE.fullmatch(running_kver):
            raise UpdateError(f"invalid running_kver {running_kver!r} in pending-update.json")
        if not mod_backup_src.is_dir():
            raise UpdateError(
                f"cannot reconcile uncommitted same-kver A/B update: backed-up modules missing ({mod_backup_src})"
            )
    if pre_mod_backup_src is not None:
        if not KVER_RE.fullmatch(new_kver):
            raise UpdateError(f"invalid new_kver {new_kver!r} in pending-update.json")
        if not pre_mod_backup_src.is_dir():
            raise UpdateError(
                f"cannot reconcile uncommitted A/B update: pre-existing modules backup missing ({pre_mod_backup_src})"
            )

    if not dry_run:
        with _defer_termination_signals():
            if mod_backup_src is not None:
                cur_mod_dst = ctx.modules_dir / running_kver
                if not _dirs_identical(cur_mod_dst, mod_backup_src):
                    _log(f"restoring /lib/modules/{running_kver} from uncommitted update backup {disc_bid_str}...")
                    _replace_dir_atomic(mod_backup_src, ctx.modules_dir, running_kver)
                else:
                    _sync_tree(cur_mod_dst)
            elif new_kver and new_kver != running_kver and KVER_RE.fullmatch(new_kver):
                new_mod_dst = ctx.modules_dir / new_kver
                if pre_mod_backup_src is not None:
                    if not _dirs_identical(new_mod_dst, pre_mod_backup_src):
                        _log(f"restoring pre-existing /lib/modules/{new_kver} from uncommitted update backup...")
                        _replace_dir_atomic(pre_mod_backup_src, ctx.modules_dir, new_kver)
                    else:
                        _sync_tree(new_mod_dst)
                elif new_kver_existed_before is False:
                    if new_mod_dst.exists() and not new_mod_dst.is_symlink():
                        shutil.rmtree(new_mod_dst)
                    _fsync_dir(ctx.modules_dir, strict=True)

            # Only mark aborted and clear pending-update.json AFTER modules are durably restored
            # and the aborted backup status is durably persisted.
            if disc_dir is not None:
                disc_meta_p = disc_dir / "backup-meta.json"
                if disc_meta_p.is_file():
                    try:
                        dmeta = json.loads(disc_meta_p.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        raise UpdateError(
                            f"failed to read {disc_meta_p} while marking uncommitted backup {disc_bid_str} aborted: {exc}"
                        ) from exc
                    if isinstance(dmeta, dict) and dmeta.get("status") == "switching":
                        dmeta["status"] = "aborted"
                        dmeta["aborted_at"] = _utc_now_iso()
                        try:
                            _write_backup_meta(disc_dir, dmeta)
                        except (OSError, UpdateError) as exc:
                            raise UpdateError(
                                f"failed to mark uncommitted backup {disc_bid_str} aborted in {disc_meta_p}: {exc}"
                            ) from exc
            _clear_pending_update_record(ctx, strict=True)

    return disc_bid_str


def _matches_ab_transition(rec: dict[str, Any] | None, *, from_slot: str, to_slot: str) -> bool:
    if not isinstance(rec, dict) or rec.get("slot_policy") != "inactive-ab":
        return False
    rec_from = str(rec.get("from_slot") or rec.get("previous_active_slot") or "")
    rec_to = str(rec.get("to_slot") or rec.get("target_slot") or "")
    return rec_from == from_slot and rec_to == to_slot


def _load_record_with_backup_dir(
    ctx: UpdateContext,
    rec: dict[str, Any],
) -> tuple[dict[str, Any], pathlib.Path | None]:
    bid = rec.get("backup_id")
    if isinstance(bid, str) and BACKUP_ID_RE.fullmatch(bid):
        cand_dir = ctx.state_dir / "backups" / bid
        meta_path = cand_dir / "backup-meta.json"
        if meta_path.is_file():
            try:
                disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(disk_meta, dict):
                    return disk_meta, cand_dir
            except (OSError, json.JSONDecodeError):
                pass
        if cand_dir.is_dir():
            return rec, cand_dir
    return rec, None


def schedule_delayed_reboot(ctx: UpdateContext, *, dry_run: bool) -> None:
    cmd = [
        "systemd-run",
        "--no-block",
        "--unit=headless-update-reboot",
        "--on-active=2s",
        "systemctl",
        "reboot",
    ]
    if dry_run:
        _log(f"[dry-run] would schedule reboot via: {' '.join(cmd)}")
        return
    res = ctx.run_cmd(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise UpdateError(f"failed to schedule delayed reboot via systemd-run (rc={res.returncode}): {res.stderr.strip()}")
    _log("scheduled clean reboot in 2s (SSH session can exit cleanly)")


# ---------------------------------------------------------------------------
# Subcommand: status
# ---------------------------------------------------------------------------


def collect_status(ctx: UpdateContext) -> dict[str, Any]:
    dev_info = read_device_info(ctx)
    bc_cfg = read_bootctrl_conf(ctx)
    running_kver = get_running_kver(ctx)
    suffix = read_active_slot_suffix(ctx)
    active_slot = ("a" if suffix == "_a" else "b") if suffix in ("_a", "_b") else None
    inactive_slot = ("b" if active_slot == "a" else "a") if active_slot else None
    bootloader = read_running_bootloader(ctx)
    bl_ok, bl_reason = bootctrl.check_bootloader_allowlist(
        bc_cfg.get("BOOTCTRL_ALLOW_BOOTLOADERS", ""),
        bootloader,
        allow_unverified=False,
    )
    bc_state = inspect_bootctrl_state(ctx, bc_cfg)
    boot_device = bc_cfg.get("BOOT_DEVICE", "")

    inactive_info = inspect_slot_state(ctx, inactive_slot, boot_device) if inactive_slot else None
    vbmeta_inactive = inspect_vbmeta_slot(ctx, inactive_slot, boot_device) if inactive_slot else None
    battery = check_battery_gate(ctx)
    installed_sys = load_installed_system_manifest(ctx)
    backups = list_backups(ctx)

    policy_preview = decide_slot_policy(
        requested_policy="auto",
        active_slot=active_slot,
        bootctrl_cfg=bc_cfg,
        bootctrl_state=bc_state,
        bootloader=bootloader,
        inactive_slot_info=inactive_info,
        vbmeta_inactive=vbmeta_inactive,
        running_kver=running_kver,
        new_kver=None,
    )

    return {
        "device": dev_info,
        "running_kver": running_kver,
        "active_slot": active_slot or "none",
        "inactive_slot": inactive_slot,
        "bootloader": {
            "version": bootloader,
            "allowlisted": bl_ok,
            "detail": bl_reason,
        },
        "bootctrl": bc_state,
        "inactive_slot_status": (
            {
                "classification": inactive_info["classification"],
                "reason": inactive_info["reason"],
                "init_kind": inactive_info["init_kind"],
                "has_avb_footer": inactive_info["has_avb_footer"],
                "module_kvers": inactive_info["module_kvers"],
            }
            if inactive_info is not None
            else None
        ),
        "vbmeta_inactive": vbmeta_inactive,
        "battery": battery,
        "installed_system": (
            {
                "version": installed_sys.get("version"),
                "git_sha": installed_sys.get("git_sha"),
                "built_at": installed_sys.get("built_at"),
                "installed_at": installed_sys.get("installed_at"),
                "file_count": len(installed_sys.get("files") or []),
            }
            if installed_sys is not None
            else None
        ),
        "backups": [
            {
                "backup_id": b.get("backup_id"),
                "backup_seq": b.get("backup_seq"),
                "created_at": b.get("created_at"),
                "status": b.get("status"),
                "slot_policy": b.get("slot_policy"),
                "slot": b.get("slot"),
                "running_kver": b.get("running_kver"),
                "new_kver": b.get("new_kver"),
            }
            for b in backups
        ],
        "auto_slot_policy_preview": {
            "selected_policy": policy_preview["selected_policy"],
            "target_slot": policy_preview["target_slot"],
            "reasons": policy_preview["reasons"],
        },
        "pending_rollback": _load_pending_rollback_record(ctx),
    }


def cmd_status(ctx: UpdateContext, args: argparse.Namespace) -> int:
    report = collect_status(ctx)
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    dev = report["device"]
    print(f"Device            : {dev['codename'] or '<unknown>'} ({dev['name']}, soc={dev['soc']})")
    print(f"Running kernel    : {report['running_kver']}")
    print(f"Active slot       : {report['active_slot']} (inactive: {report['inactive_slot'] or 'none'})")
    bl = report["bootloader"]
    print(f"Bootloader        : {bl['version'] or '<unknown>'} (allowlisted={'yes' if bl['allowlisted'] else 'no'})")
    bc = report["bootctrl"]
    print(f"Bootctrl backend  : {bc['backend']} (valid={'yes' if bc['valid'] else 'no'})")
    if bc.get("slots"):
        for sname in ("a", "b"):
            st = bc["slots"].get(sname)
            if st:
                print(
                    f"  slot {sname}          : active={int(st['active'])} successful={int(st['successful'])} "
                    f"unbootable={int(st['unbootable'])} tries={st['tries_remaining']}"
                )
    if bc.get("error"):
        print(f"  bootctrl detail : {bc['error']}")

    inact = report["inactive_slot_status"]
    if inact is not None:
        print(f"Inactive slot     : {inact['classification']} ({inact['reason']})")
    vb = report["vbmeta_inactive"]
    if vb is not None:
        if vb["valid"]:
            avb_str = "disabled" if vb["verification_disabled"] else "ENABLED"
            print(f"vbmeta_{report['inactive_slot']}          : AVB {avb_str} (flags=0x{vb['flags']:x})")
        else:
            print(f"vbmeta_{report['inactive_slot']}          : invalid/unreadable ({vb['error']})")

    bat = report["battery"]
    if bat["detected"] and bat["present"] != 0:
        cap_s = f"{bat['capacity_percent']}%" if bat["capacity_percent"] is not None else "unreadable"
        v_s = f"{bat['voltage_v']:.3f}V" if bat["voltage_v"] is not None else "n/a"
        print(f"Battery           : {cap_s}, {v_s}, status={bat['status'] or 'unknown'} (gate={'OK' if bat['ok'] else 'BLOCKED'})")
    else:
        print(f"Battery           : {bat['reason']}")

    isys = report["installed_system"]
    if isys is not None:
        print(f"System manifest   : {isys['version']} ({isys['file_count']} managed files)")
    else:
        print("System manifest   : not yet recorded")

    print(f"Backups           : {len(report['backups'])} available")
    for b in report["backups"][:5]:
        b_status = b.get("status") or "unknown"
        print(
            f"  - {b['backup_id']} ({b['slot_policy']}, status={b_status}, "
            f"slot={b['slot']}, kver={b['running_kver']} -> {b['new_kver']})"
        )

    prev = report["auto_slot_policy_preview"]
    print(f"Auto slot policy  : {prev['selected_policy']} (target={prev['target_slot'] or 'none'})")
    for r in prev["reasons"]:
        print(f"  - {r}")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: check
# ---------------------------------------------------------------------------


def cmd_check(ctx: UpdateContext, args: argparse.Namespace) -> int:
    dev = read_device_info(ctx)["codename"]
    if not dev:
        raise UpdateError("cannot determine device codename from /etc/headless-phone/device")
    uconf = read_update_conf(ctx)
    repo = args.repo or uconf.get("UPDATE_REPO") or DEFAULT_REPO
    rel = fetch_github_release(repo, release="latest", prerelease=args.prerelease)

    tag = str(rel.get("tag_name") or "")
    assets_by_name = {
        str(a.get("name")): str(a.get("browser_download_url") or "")
        for a in (rel.get("assets") or [])
        if isinstance(a, dict) and a.get("name")
    }
    boot_asset = f"headless-phone-boot-{dev}.tar.zst"
    sys_asset = f"headless-phone-system-{dev}.tar.zst"
    installed_sys = load_installed_system_manifest(ctx)
    installed_ver = installed_sys.get("version") if installed_sys else None

    report = {
        "device": dev,
        "repo": repo,
        "running_kver": get_running_kver(ctx),
        "installed_version": installed_ver,
        "latest_tag": tag,
        "prerelease": bool(rel.get("prerelease")),
        "published_at": rel.get("published_at"),
        "html_url": rel.get("html_url"),
        "update_available": (installed_ver != tag) if installed_ver else True,
        "assets": {
            "boot_bundle": boot_asset if boot_asset in assets_by_name else None,
            "system_bundle": sys_asset if sys_asset in assets_by_name else None,
            "checksums": "SHA256SUMS.txt" if "SHA256SUMS.txt" in assets_by_name else None,
        },
    }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Device            : {dev}")
    print(f"Repository        : {repo}")
    print(f"Installed version : {installed_ver or '<unrecorded>'} (kernel {report['running_kver']})")
    print(f"Latest release    : {tag}{' (prerelease)' if report['prerelease'] else ''}")
    print(f"Boot bundle       : {report['assets']['boot_bundle'] or 'MISSING'}")
    print(f"System bundle     : {report['assets']['system_bundle'] or 'MISSING'}")
    print(f"Checksums         : {report['assets']['checksums'] or 'MISSING'}")
    print(f"Update available  : {'yes' if report['update_available'] else 'no (up to date)'}")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: apply
# ---------------------------------------------------------------------------


def _resolve_apply_sources(
    ctx: UpdateContext,
    args: argparse.Namespace,
    *,
    device: str,
    stage_dir: pathlib.Path,
) -> tuple[pathlib.Path | None, pathlib.Path | None, str]:
    """Resolve and verify boot and/or system bundle paths from --release or local options."""
    if args.kernel_only and args.system_only:
        raise UpdateError("--kernel-only and --system-only are mutually exclusive")

    want_boot = not args.system_only
    want_system = not args.kernel_only

    has_online = bool(args.release)
    has_local = bool(args.boot_bundle or args.system_bundle or args.bundle_dir)
    if has_online and has_local:
        raise UpdateError("cannot combine --release with local --boot-bundle/--system-bundle/--bundle-dir")
    if not has_online and not has_local:
        raise UpdateError("specify --release <latest|vX.Y.Z> or local --boot-bundle/--system-bundle/--bundle-dir")

    boot_name = f"headless-phone-boot-{device}.tar.zst"
    sys_name = f"headless-phone-system-{device}.tar.zst"

    if has_online:
        uconf = read_update_conf(ctx)
        repo = args.repo or uconf.get("UPDATE_REPO") or DEFAULT_REPO
        rel = fetch_github_release(repo, release=args.release, prerelease=args.prerelease)
        tag = str(rel.get("tag_name") or args.release)
        assets = {
            str(a["name"]): str(a["browser_download_url"])
            for a in (rel.get("assets") or [])
            if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
        }
        if "SHA256SUMS.txt" not in assets:
            raise UpdateError(f"release {tag} is missing required SHA256SUMS.txt")
        dl_dir = stage_dir / "downloads"
        sums_path = dl_dir / "SHA256SUMS.txt"
        download_https_verified(assets["SHA256SUMS.txt"], sums_path)
        sums = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="replace"))

        boot_path: pathlib.Path | None = None
        sys_path: pathlib.Path | None = None
        if want_boot:
            if boot_name not in assets or boot_name not in sums:
                raise UpdateError(f"release {tag} is missing {boot_name} or its SHA256SUMS.txt entry")
            boot_path = dl_dir / boot_name
            _log(f"downloading {boot_name} from {repo}@{tag}...")
            download_https_verified(assets[boot_name], boot_path, expected_sha256=sums[boot_name])
        if want_system:
            if sys_name not in assets or sys_name not in sums:
                raise UpdateError(f"release {tag} is missing {sys_name} or its SHA256SUMS.txt entry")
            sys_path = dl_dir / sys_name
            _log(f"downloading {sys_name} from {repo}@{tag}...")
            download_https_verified(assets[sys_name], sys_path, expected_sha256=sums[sys_name])
        return boot_path, sys_path, tag

    # Local / offline bundles.
    boot_path = pathlib.Path(args.boot_bundle) if args.boot_bundle else None
    sys_path = pathlib.Path(args.system_bundle) if args.system_bundle else None
    if args.bundle_dir:
        bdir = pathlib.Path(args.bundle_dir)
        if not bdir.is_dir():
            raise UpdateError(f"--bundle-dir does not exist: {bdir}")
        if want_boot and boot_path is None:
            cand = bdir / boot_name
            if cand.is_file():
                boot_path = cand
        if want_system and sys_path is None:
            cand = bdir / sys_name
            if cand.is_file():
                sys_path = cand

    if args.system_only:
        boot_path = None
    if args.kernel_only:
        sys_path = None

    if boot_path is None and sys_path is None:
        raise UpdateError(f"no matching bundle found for device {device!r} ({boot_name} / {sys_name})")
    if boot_path is not None and not boot_path.is_file():
        raise UpdateError(f"boot bundle not found: {boot_path}")
    if sys_path is not None and not sys_path.is_file():
        raise UpdateError(f"system bundle not found: {sys_path}")

    # Verify outer SHA256SUMS.txt if present in --bundle-dir, passed via --checksums, or required.
    sums_path: pathlib.Path | None = pathlib.Path(args.checksums) if args.checksums else None
    if sums_path is None and args.bundle_dir:
        cand_sums = pathlib.Path(args.bundle_dir) / "SHA256SUMS.txt"
        if cand_sums.is_file():
            sums_path = cand_sums
    if sums_path is None and args.require_checksums:
        parent = (boot_path or sys_path).parent  # type: ignore[union-attr]
        cand_sums = parent / "SHA256SUMS.txt"
        if cand_sums.is_file():
            sums_path = cand_sums

    if args.require_checksums and (sums_path is None or not sums_path.is_file()):
        raise UpdateError("--require-checksums set, but SHA256SUMS.txt was not found")

    if sums_path is not None:
        sums = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="replace"))
        for bundle_p in (p for p in (boot_path, sys_path) if p is not None):
            if bundle_p.name not in sums:
                raise UpdateError(f"{sums_path} does not list {bundle_p.name}")
            got = sha256_file(bundle_p)
            want = sums[bundle_p.name]
            if got != want:
                raise UpdateError(f"outer SHA-256 mismatch for {bundle_p.name}: got {got}, want {want}")

    return boot_path, sys_path, "local"


def _apply_boot_same_slot(
    ctx: UpdateContext,
    *,
    boot_plan: dict[str, Any],
    part_targets: list[dict[str, Any]],
    active_slot: str | None,
    running_kver: str,
    release_label: str,
    dry_run: bool,
    min_battery: int = DEFAULT_MIN_BATTERY,
    min_voltage_uv: int = DEFAULT_MIN_VOLTAGE_UV,
    force_low_battery: bool = False,
    write_hook: Callable[[pathlib.Path, int, int], None] | None = None,
    post_write_hook: Callable[[pathlib.Path, int], None] | None = None,
) -> dict[str, Any]:
    """Backup current slot, flash verified images with AVBf tail scrub, auto-restore on failure."""
    new_kver = boot_plan["new_kver"]
    slot_label = active_slot or "none"

    if dry_run:
        _log(
            f"[dry-run] same-slot: would back up {len(part_targets)} partition(s), "
            f"flash slot '{slot_label}', and install /lib/modules/{new_kver}"
        )
        return {"backup_id": None, "slot": slot_label, "flashed": [t["partname"] for t in part_targets]}

    # Check free space before starting backup.
    total_part_bytes = sum(int(t["part_size"]) for t in part_targets)
    usage = shutil.disk_usage(ctx.state_dir if ctx.state_dir.exists() else ctx.state_dir.parent)
    margin = min(32 * 1024 * 1024, max(4096, total_part_bytes // 4))
    if usage.free < total_part_bytes + margin:
        raise UpdateError(
            f"insufficient free space in {ctx.state_dir} for same-slot backup "
            f"(need ~{total_part_bytes + margin} bytes, free={usage.free} bytes)"
        )

    # 1. Backup ALL target partitions + running/pre-existing modules BEFORE writing a single byte.
    backup_id, backup_dir = _allocate_backup_dir(ctx, slot_label)
    _log(f"backing up current slot '{slot_label}' -> {backup_dir}")
    backed_parts: list[dict[str, Any]] = []
    for t in part_targets:
        bfile = backup_dir / f"{t['partname']}.img"
        binfo = backup_partition_to_file(t["dev_path"], bfile, require_blkdev=ctx.require_blkdev)
        backed_parts.append(
            {
                "partition": t["partition"],
                "partname": t["partname"],
                "file": binfo["file"],
                "size": binfo["size"],
                "sha256": binfo["sha256"],
            }
        )

    target_mod_dir = ctx.modules_dir / new_kver
    new_kver_existed_before = target_mod_dir.exists() or target_mod_dir.is_symlink()

    modules_backup_dir_name: str | None = None
    cur_mod_dir = ctx.modules_dir / running_kver
    if new_kver == running_kver and cur_mod_dir.is_dir() and not cur_mod_dir.is_symlink():
        modules_backup_dir_name = f"modules-{running_kver}"
        try:
            shutil.copytree(cur_mod_dir, backup_dir / modules_backup_dir_name, symlinks=False)
            _sync_tree(backup_dir / modules_backup_dir_name)
        except (OSError, UpdateError) as exc:
            raise UpdateError(f"failed to back up {cur_mod_dir} before flashing: {exc}") from exc

    preexisting_new_mod_backup_name: str | None = None
    if new_kver != running_kver and target_mod_dir.is_dir() and not target_mod_dir.is_symlink():
        preexisting_new_mod_backup_name = f"modules-preexisting-{new_kver}"
        try:
            shutil.copytree(target_mod_dir, backup_dir / preexisting_new_mod_backup_name, symlinks=False)
            _sync_tree(backup_dir / preexisting_new_mod_backup_name)
        except (OSError, UpdateError) as exc:
            raise UpdateError(f"failed to back up pre-existing {target_mod_dir} before flashing: {exc}") from exc

    # Re-check battery/voltage gate BEFORE publishing status='staging' or touching any partition,
    # so a 'staging' backup on disk strictly implies flashing was permitted to begin.
    _enforce_battery_gate(
        ctx,
        min_battery=min_battery,
        min_voltage_uv=min_voltage_uv,
        force_low_battery=force_low_battery,
        stage="pre-flash",
    )

    backup_meta = {
        "schema_version": 1,
        "backup_id": backup_id,
        "backup_seq": _next_backup_seq(ctx),
        "created_at": _utc_now_iso(),
        "device": boot_plan["device"],
        "slot_policy": "same-slot",
        "status": "staging",
        "slot": slot_label,
        "target_slot": slot_label,
        "previous_active_slot": slot_label,
        "running_kver": running_kver,
        "new_kver": new_kver,
        "release": release_label,
        "partitions": backed_parts,
        "modules_backup_dir": modules_backup_dir_name,
        "preexisting_modules_backup_dir": preexisting_new_mod_backup_name,
    }
    _write_backup_meta(backup_dir, backup_meta)

    # 2. Flash partitions with verified read-back AND install modules inside one recovery transaction;
    #    auto-restore ALL touched partitions + backed-up modules on ANY error or interrupt (BaseException).
    flashed_records: list[tuple[dict[str, Any], dict[str, Any]]] = []
    modules_touched = False
    try:
        with _raise_on_sigterm():
            for t, bmeta in zip(part_targets, backed_parts):
                flashed_records.append((t, bmeta))
                _log(f"flashing {t['partname']} ({t['size']} bytes)...")
                write_partition_verified(
                    t["dev_path"],
                    t["image_path"],
                    t["sha256"],
                    require_blkdev=ctx.require_blkdev,
                    scrub_tail=True,
                    write_hook=write_hook,
                    post_write_hook=post_write_hook,
                )

            # 3. Install or atomically swap /lib/modules/<new_kver>.
            _log(f"installing kernel modules -> {ctx.modules_dir / new_kver}")
            modules_touched = True
            _swap_modules_dir(boot_plan["staged_modules_kver_dir"], ctx.modules_dir, new_kver)
    except BaseException as exc:
        _err(
            f"same-slot update failed/interrupted ({type(exc).__name__}: {exc}); "
            f"auto-restoring slot '{slot_label}' from backup {backup_id}!"
        )
        restore_errors: list[str] = []
        with _defer_termination_signals():
            for t, bmeta in flashed_records:
                bpath = backup_dir / bmeta["file"]
                try:
                    write_partition_verified(
                        t["dev_path"],
                        bpath,
                        bmeta["sha256"],
                        require_blkdev=ctx.require_blkdev,
                        scrub_tail=False,
                    )
                    _log(f"auto-restored {t['partname']} from {backup_id} (verified)")
                except Exception as rexc:
                    restore_errors.append(f"{t['partname']}: {rexc}")
            if modules_touched:
                if modules_backup_dir_name is not None:
                    mod_backup_src = backup_dir / modules_backup_dir_name
                    cur_mod_dst = ctx.modules_dir / running_kver
                    try:
                        if not _dirs_identical(cur_mod_dst, mod_backup_src):
                            _replace_dir_atomic(mod_backup_src, ctx.modules_dir, running_kver)
                        _log(f"auto-restored /lib/modules/{running_kver} from {backup_id}")
                    except Exception as mrexc:
                        restore_errors.append(f"/lib/modules/{running_kver}: {mrexc}")
                elif new_kver != running_kver:
                    new_mod_dst = ctx.modules_dir / new_kver
                    if new_kver_existed_before:
                        if preexisting_new_mod_backup_name is not None:
                            pre_backup_src = backup_dir / preexisting_new_mod_backup_name
                            try:
                                if not _dirs_identical(new_mod_dst, pre_backup_src):
                                    _replace_dir_atomic(pre_backup_src, ctx.modules_dir, new_kver)
                                    _log(f"auto-restored pre-existing /lib/modules/{new_kver} from {backup_id}")
                                else:
                                    _log(f"preserved untouched pre-existing /lib/modules/{new_kver}")
                            except Exception as mrexc:
                                restore_errors.append(f"/lib/modules/{new_kver}: {mrexc}")
                    else:
                        if new_mod_dst.exists() and not new_mod_dst.is_symlink():
                            try:
                                shutil.rmtree(new_mod_dst)
                                _fsync_dir(ctx.modules_dir, strict=True)
                            except (OSError, UpdateError) as mrexc:
                                restore_errors.append(f"/lib/modules/{new_kver}: {mrexc}")
                elif not new_kver_existed_before:
                    new_mod_dst = ctx.modules_dir / new_kver
                    if new_mod_dst.exists() and not new_mod_dst.is_symlink():
                        try:
                            shutil.rmtree(new_mod_dst)
                            _fsync_dir(ctx.modules_dir, strict=True)
                        except (OSError, UpdateError) as mrexc:
                            restore_errors.append(f"/lib/modules/{new_kver}: {mrexc}")
            if not restore_errors:
                aborted_meta = dict(backup_meta)
                aborted_meta["status"] = "aborted"
                aborted_meta["aborted_at"] = _utc_now_iso()
                with contextlib.suppress(OSError, UpdateError):
                    _write_backup_meta(backup_dir, aborted_meta)
        if not isinstance(exc, Exception):
            if restore_errors:
                _err(
                    f"same-slot auto-restore after {type(exc).__name__} encountered errors: "
                    f"{'; '.join(restore_errors)}"
                )
            else:
                _log(f"slot '{slot_label}' was auto-restored and verified from backup {backup_id}")
            raise
        if restore_errors:
            raise UpdateError(
                f"same-slot flash failed ({exc}) AND auto-restore encountered errors: {'; '.join(restore_errors)}"
            ) from exc
        raise UpdateError(
            f"same-slot flash failed ({exc}); slot '{slot_label}' was auto-restored and verified from backup {backup_id}"
        ) from exc

    backup_meta["status"] = "committed"
    backup_meta["committed_at"] = _utc_now_iso()
    try:
        _write_backup_meta(backup_dir, backup_meta)
    except (OSError, UpdateError) as exc:
        raise UpdateError(
            f"same-slot boot flash committed to slot '{slot_label}', "
            f"but failed to update {backup_dir / 'backup-meta.json'}: {exc}"
        ) from exc
    return {
        "backup_id": backup_id,
        "backup_dir": backup_dir,
        "slot": slot_label,
        "flashed": [t["partname"] for t in part_targets],
        "backup_meta": backup_meta,
    }


def _apply_boot_inactive_ab(
    ctx: UpdateContext,
    *,
    boot_plan: dict[str, Any],
    part_targets: list[dict[str, Any]],
    active_slot: str,
    target_slot: str,
    running_kver: str,
    release_label: str,
    bc_cfg: dict[str, str],
    bootloader: str | None,
    allow_unconfirmed_current_slot: bool,
    dry_run: bool,
    min_battery: int = DEFAULT_MIN_BATTERY,
    min_voltage_uv: int = DEFAULT_MIN_VOLTAGE_UV,
    force_low_battery: bool = False,
    write_hook: Callable[[pathlib.Path, int, int], None] | None = None,
    post_write_hook: Callable[[pathlib.Path, int], None] | None = None,
) -> dict[str, Any]:
    """Install modules alongside old, flash inactive slot partitions, then switch active slot LAST."""
    new_kver = boot_plan["new_kver"]
    if dry_run:
        ok_sw, msg_sw = bootctrl.set_active_slot(
            target_slot,
            tries=DEFAULT_TRIES,
            backend=bc_cfg["BOOTCTRL_BACKEND"],
            boot_device=bc_cfg["BOOT_DEVICE"],
            allow_bootloaders=bc_cfg["BOOTCTRL_ALLOW_BOOTLOADERS"],
            bootloader=bootloader,
            current_slot=active_slot,
            allow_unconfirmed_current=allow_unconfirmed_current_slot,
            dry_run=True,
            device_path=ctx.bootctrl_device_path,
            require_blkdev=ctx.require_blkdev,
            sys_block=ctx.sysfs_dir / "class" / "block",
            dev_root=ctx.dev_dir,
        )
        if not ok_sw:
            raise UpdateError(f"bootctrl dry-run failed: {msg_sw}")
        _log(
            f"[dry-run] inactive-ab: would install /lib/modules/{new_kver}, "
            f"flash {len(part_targets)} partition(s) to slot '{target_slot}', and run: {msg_sw}"
        )
        return {"backup_id": None, "slot": target_slot, "flashed": [t["partname"] for t in part_targets]}

    backup_id, backup_dir = _allocate_backup_dir(ctx, f"ab-{active_slot}")
    target_mod_dir = ctx.modules_dir / new_kver
    new_kver_existed_before = target_mod_dir.exists() or target_mod_dir.is_symlink()

    modules_backup_dir_name: str | None = None
    cur_mod_dir = ctx.modules_dir / running_kver
    if new_kver == running_kver and cur_mod_dir.is_dir() and not cur_mod_dir.is_symlink():
        modules_backup_dir_name = f"modules-{running_kver}"
        try:
            shutil.copytree(cur_mod_dir, backup_dir / modules_backup_dir_name, symlinks=False)
            _sync_tree(backup_dir / modules_backup_dir_name)
        except (OSError, UpdateError) as exc:
            raise UpdateError(f"failed to back up {cur_mod_dir} before flashing: {exc}") from exc

    preexisting_new_mod_backup_name: str | None = None
    if new_kver != running_kver and target_mod_dir.is_dir() and not target_mod_dir.is_symlink():
        preexisting_new_mod_backup_name = f"modules-preexisting-{new_kver}"
        try:
            shutil.copytree(target_mod_dir, backup_dir / preexisting_new_mod_backup_name, symlinks=False)
            _sync_tree(backup_dir / preexisting_new_mod_backup_name)
        except (OSError, UpdateError) as exc:
            raise UpdateError(f"failed to back up pre-existing {target_mod_dir} before flashing: {exc}") from exc

    # Re-check battery gate immediately before persisting recovery journal or touching modules.
    _enforce_battery_gate(
        ctx,
        min_battery=min_battery,
        min_voltage_uv=min_voltage_uv,
        force_low_battery=force_low_battery,
        stage="pre-flash",
    )

    # 1. Persist write-ahead recovery metadata (backup-meta.json + pending-update.json)
    #    BEFORE replacing /lib/modules/<new_kver> so even SIGKILL/power loss mid-apply
    #    leaves enough journal state to restore the running slot's modules.
    backup_meta = {
        "schema_version": 1,
        "backup_id": backup_id,
        "backup_seq": _next_backup_seq(ctx),
        "created_at": _utc_now_iso(),
        "device": boot_plan["device"],
        "slot_policy": "inactive-ab",
        "status": "switching",
        "slot": active_slot,
        "from_slot": active_slot,
        "to_slot": target_slot,
        "target_slot": target_slot,
        "previous_active_slot": active_slot,
        "running_kver": running_kver,
        "new_kver": new_kver,
        "release": release_label,
        "partitions": [],
        "modules_backup_dir": modules_backup_dir_name,
        "preexisting_modules_backup_dir": preexisting_new_mod_backup_name,
        "new_kver_existed_before": new_kver_existed_before,
    }
    _write_backup_meta(backup_dir, backup_meta)
    _save_pending_update_record(ctx, backup_meta)

    # 2. Install /lib/modules/<new_kver> and flash inactive slot partitions.
    modules_swapped = False
    try:
        with _raise_on_sigterm():
            _log(f"installing kernel modules -> {ctx.modules_dir / new_kver}")
            modules_swapped = True
            _swap_modules_dir(boot_plan["staged_modules_kver_dir"], ctx.modules_dir, new_kver)

            # Re-check battery gate immediately before the first raw partition write.
            _enforce_battery_gate(
                ctx,
                min_battery=min_battery,
                min_voltage_uv=min_voltage_uv,
                force_low_battery=force_low_battery,
                stage="pre-flash",
            )

            # 3. Flash every boot-set partition on inactive slot with verified read-back.
            for t in part_targets:
                _log(f"flashing {t['partname']} ({t['size']} bytes)...")
                write_partition_verified(
                    t["dev_path"],
                    t["image_path"],
                    t["sha256"],
                    require_blkdev=ctx.require_blkdev,
                    scrub_tail=True,
                    write_hook=write_hook,
                    post_write_hook=post_write_hook,
                )
    except BaseException as exc:
        restore_ok = True
        with _defer_termination_signals():
            if modules_swapped:
                if modules_backup_dir_name is not None:
                    mod_backup_src = backup_dir / modules_backup_dir_name
                    cur_mod_dst = ctx.modules_dir / running_kver
                    try:
                        if not _dirs_identical(cur_mod_dst, mod_backup_src):
                            _replace_dir_atomic(mod_backup_src, ctx.modules_dir, running_kver)
                        else:
                            _sync_tree(cur_mod_dst)
                    except Exception:
                        restore_ok = False
                elif new_kver != running_kver:
                    new_mod_dst = ctx.modules_dir / new_kver
                    if new_kver_existed_before:
                        if preexisting_new_mod_backup_name is not None:
                            pre_src = backup_dir / preexisting_new_mod_backup_name
                            try:
                                if not _dirs_identical(new_mod_dst, pre_src):
                                    _replace_dir_atomic(pre_src, ctx.modules_dir, new_kver)
                                else:
                                    _sync_tree(new_mod_dst)
                            except Exception:
                                restore_ok = False
                    else:
                        try:
                            if new_mod_dst.exists() and not new_mod_dst.is_symlink():
                                shutil.rmtree(new_mod_dst)
                            _fsync_dir(ctx.modules_dir, strict=True)
                        except (OSError, UpdateError):
                            restore_ok = False
            if restore_ok:
                aborted_meta = dict(backup_meta)
                aborted_meta["status"] = "aborted"
                aborted_meta["aborted_at"] = _utc_now_iso()
                abort_written = True
                try:
                    _write_backup_meta(backup_dir, aborted_meta)
                except (OSError, UpdateError):
                    abort_written = False
                if abort_written:
                    with contextlib.suppress(OSError, UpdateError):
                        _clear_pending_update_record(ctx, strict=True)
        if isinstance(exc, Exception) and not isinstance(exc, UpdateError):
            raise UpdateError(f"inactive-ab staging failed: {exc}") from exc
        raise

    return {
        "backup_id": backup_id,
        "backup_dir": backup_dir,
        "slot": target_slot,
        "flashed": [t["partname"] for t in part_targets],
        "backup_meta": backup_meta,
        "modules_backup_dir_name": modules_backup_dir_name,
        "preexisting_new_mod_backup_name": preexisting_new_mod_backup_name,
        "new_kver_existed_before": new_kver_existed_before,
    }


def _recover_inactive_ab_post_stage_failure(
    ctx: UpdateContext,
    *,
    boot_result: dict[str, Any],
    active_slot: str,
    target_slot: str,
    running_kver: str,
    new_kver: str,
    bc_cfg: dict[str, str],
) -> list[str]:
    """Re-inspect live bootctrl after an inactive-ab failure; restore modules iff slot switch did NOT commit."""
    restore_errors: list[str] = []
    running_idx = 0 if active_slot == "a" else 1
    target_idx = 0 if target_slot == "a" else 1

    live_active_idx: int | None = None
    try:
        bc_after = inspect_bootctrl_state(ctx, bc_cfg)
        if isinstance(bc_after, dict) and bc_after.get("active_slot") in (0, 1):
            live_active_idx = int(bc_after["active_slot"])
    except Exception as iexc:
        _warn(f"could not re-inspect bootctrl after inactive-ab failure: {iexc}")

    backup_dir = boot_result.get("backup_dir")
    mod_backup_name = boot_result.get("modules_backup_dir_name")
    pre_new_backup_name = boot_result.get("preexisting_new_mod_backup_name")
    new_kver_existed_before = bool(boot_result.get("new_kver_existed_before"))

    if live_active_idx == target_idx:
        _warn(
            f"bootctrl active slot is already '{target_slot}' (committed); "
            f"keeping updated /lib/modules/{new_kver} to match next boot "
            f"(run `headless-update rollback` to revert)"
        )
        return restore_errors

    if live_active_idx == running_idx:
        with _defer_termination_signals():
            if mod_backup_name and isinstance(backup_dir, pathlib.Path):
                mod_backup_src = backup_dir / mod_backup_name
                cur_mod_dst = ctx.modules_dir / running_kver
                try:
                    if not _dirs_identical(cur_mod_dst, mod_backup_src):
                        _replace_dir_atomic(mod_backup_src, ctx.modules_dir, running_kver)
                    else:
                        _sync_tree(cur_mod_dst)
                    _log(
                        f"slot switch to '{target_slot}' did not commit (running slot '{active_slot}' still active); "
                        f"restored original /lib/modules/{running_kver}"
                    )
                except Exception as mrexc:
                    restore_errors.append(f"/lib/modules/{running_kver}: {mrexc}")
            elif new_kver != running_kver:
                new_mod_dst = ctx.modules_dir / new_kver
                if new_kver_existed_before:
                    if pre_new_backup_name and isinstance(backup_dir, pathlib.Path):
                        pre_src = backup_dir / pre_new_backup_name
                        try:
                            if not _dirs_identical(new_mod_dst, pre_src):
                                _replace_dir_atomic(pre_src, ctx.modules_dir, new_kver)
                            else:
                                _sync_tree(new_mod_dst)
                        except Exception as mrexc:
                            restore_errors.append(f"/lib/modules/{new_kver}: {mrexc}")
                else:
                    try:
                        if new_mod_dst.exists() and not new_mod_dst.is_symlink():
                            shutil.rmtree(new_mod_dst)
                        _fsync_dir(ctx.modules_dir, strict=True)
                    except (OSError, UpdateError) as mrexc:
                        restore_errors.append(f"/lib/modules/{new_kver}: {mrexc}")
            if not restore_errors:
                if isinstance(backup_dir, pathlib.Path) and isinstance(boot_result.get("backup_meta"), dict):
                    aborted_meta = dict(boot_result["backup_meta"])
                    aborted_meta["status"] = "aborted"
                    aborted_meta["aborted_at"] = _utc_now_iso()
                    try:
                        _write_backup_meta(backup_dir, aborted_meta)
                    except (OSError, UpdateError) as aexc:
                        restore_errors.append(f"backup-meta.json abort update: {aexc}")
            if not restore_errors:
                try:
                    _clear_pending_update_record(ctx, strict=True)
                except (OSError, UpdateError) as cexc:
                    restore_errors.append(f"pending-update.json clear: {cexc}")
        return restore_errors

    _warn(
        f"bootctrl active slot is indeterminate after inactive-ab failure; "
        f"leaving backup in {backup_dir} intact for manual inspection"
    )
    return restore_errors


def cmd_apply(
    ctx: UpdateContext,
    args: argparse.Namespace,
    *,
    write_hook: Callable[[pathlib.Path, int, int], None] | None = None,
    post_write_hook: Callable[[pathlib.Path, int], None] | None = None,
) -> int:
    require_root_if_needed(ctx, dry_run=args.dry_run)

    dev_info = read_device_info(ctx)
    installed_device = dev_info["codename"]
    if not installed_device:
        raise UpdateError("cannot determine device codename from /etc/headless-phone/device")

    with update_lock(ctx, dry_run=args.dry_run):
        # 1. Fail-fast upfront checks BEFORE downloading or unpacking boot bundles:
        #    (a) battery/voltage gate and (b) pending A/B slot switch gate.
        bc_cfg = read_bootctrl_conf(ctx)
        suffix = read_active_slot_suffix(ctx)
        active_slot = ("a" if suffix == "_a" else "b") if suffix in ("_a", "_b") else None

        upfront_bat_checked = False
        will_fetch_boot = False
        if not args.system_only:
            if args.release or args.boot_bundle:
                will_fetch_boot = True
            elif args.bundle_dir:
                cand_boot = pathlib.Path(args.bundle_dir) / f"headless-phone-boot-{installed_device}.tar.zst"
                if cand_boot.is_file():
                    will_fetch_boot = True
        if will_fetch_boot:
            _reconcile_pending_rollback(ctx, bc_cfg, dry_run=args.dry_run)
            _enforce_battery_gate(
                ctx,
                min_battery=args.min_battery,
                min_voltage_uv=args.min_voltage_uv,
                force_low_battery=args.force_low_battery,
                stage="preflight",
            )
            upfront_bat_checked = True
            upfront_bc_state = inspect_bootctrl_state(ctx, bc_cfg)
            upfront_pending = _pending_ab_slot_switch(active_slot, upfront_bc_state)
            if upfront_pending is not None:
                raise UpdateError(
                    f"pending A/B slot switch detected: running slot is '{active_slot}', "
                    f"but bootctrl active slot is already '{upfront_pending}'; "
                    f"reboot into slot '{upfront_pending}' or run `headless-update rollback` first"
                )
            upfront_bc_unres = _bootctrl_unresolved_error(bc_cfg, upfront_bc_state)
            if upfront_bc_unres is not None:
                raise UpdateError(upfront_bc_unres)
            upfront_live_idx = upfront_bc_state.get("active_slot") if isinstance(upfront_bc_state, dict) else None
            upfront_live_slot = (
                bootctrl.slot_to_name(int(upfront_live_idx)) if upfront_live_idx in (0, 1) else None
            )
            _reconcile_uncommitted_pending_update(
                ctx,
                _load_pending_update_record(ctx),
                active_slot=active_slot,
                live_active_slot=upfront_live_slot,
                dry_run=args.dry_run,
            )

        with tempfile.TemporaryDirectory(prefix="headless-update-") as td:
            stage_dir = pathlib.Path(td)
            boot_bundle_path, sys_bundle_path, release_label = _resolve_apply_sources(
                ctx,
                args,
                device=installed_device,
                stage_dir=stage_dir,
            )

            # ---- PRE-FLIGHT PHASE (ZERO MUTATIONS) ----
            running_kver = get_running_kver(ctx)
            inactive_slot = ("b" if active_slot == "a" else "a") if active_slot else None
            bootloader = read_running_bootloader(ctx)
            boot_device = bc_cfg.get("BOOT_DEVICE", "")

            if boot_bundle_path is not None and not upfront_bat_checked:
                _enforce_battery_gate(
                    ctx,
                    min_battery=args.min_battery,
                    min_voltage_uv=args.min_voltage_uv,
                    force_low_battery=args.force_low_battery,
                    stage="preflight",
                )

            # 2. Unpack & validate boot bundle (if present).
            boot_plan: dict[str, Any] | None = None
            policy_decision: dict[str, Any] | None = None
            part_targets: list[dict[str, Any]] = []
            if boot_bundle_path is not None:
                bc_state = inspect_bootctrl_state(ctx, bc_cfg)
                pending_slot = _pending_ab_slot_switch(active_slot, bc_state)
                if pending_slot is not None:
                    raise UpdateError(
                        f"pending A/B slot switch detected: running slot is '{active_slot}', "
                        f"but bootctrl active slot is already '{pending_slot}'; "
                        f"reboot into slot '{pending_slot}' or run `headless-update rollback` first"
                    )
                bc_unres = _bootctrl_unresolved_error(bc_cfg, bc_state)
                if bc_unres is not None:
                    raise UpdateError(bc_unres)

                boot_stage = stage_dir / "boot"
                extract_tar_zst(boot_bundle_path, boot_stage, ctx, allow_symlinks=False)
                boot_plan = inspect_boot_bundle_dir(
                    boot_stage,
                    installed_device=installed_device,
                    allow_shell_mode=args.allow_shell_mode,
                    ctx=ctx,
                )

                inactive_info = inspect_slot_state(ctx, inactive_slot, boot_device) if inactive_slot else None
                vbmeta_inactive = inspect_vbmeta_slot(ctx, inactive_slot, boot_device) if inactive_slot else None

                policy_decision = decide_slot_policy(
                    requested_policy=args.slot_policy,
                    active_slot=active_slot,
                    bootctrl_cfg=bc_cfg,
                    bootctrl_state=bc_state,
                    bootloader=bootloader,
                    inactive_slot_info=inactive_info,
                    vbmeta_inactive=vbmeta_inactive,
                    running_kver=running_kver,
                    new_kver=boot_plan["new_kver"],
                    allow_overwrite_android=args.allow_overwrite_android,
                    allow_same_kver=args.allow_same_kver,
                    allow_unconfirmed_current_slot=args.allow_unconfirmed_current_slot,
                )
                if not policy_decision["allowed"]:
                    raise UpdateError(policy_decision["error"] or "slot policy gate rejected update")

                selected = policy_decision["selected_policy"]
                target_suffix = policy_decision["target_suffix"]
                # Protect fallback slot's shared /lib/modules/<new_kver> tree on same-slot updates:
                # if the untouched inactive slot is headless-phone using the same kernel release
                # (or has an unreadable kernel release, matching cleanup's fail-closed rule) with
                # a differing existing module tree, replacing it would break the fallback slot!
                if (
                    selected == "same-slot"
                    and inactive_slot is not None
                    and inactive_info is not None
                    and inactive_info.get("classification") == "headless-phone"
                ):
                    inact_kvers = inactive_info.get("module_kvers") or []
                    if (not inact_kvers) or (boot_plan["new_kver"] in inact_kvers):
                        existing_mod_dir = ctx.modules_dir / boot_plan["new_kver"]
                        if (
                            existing_mod_dir.is_dir()
                            and not existing_mod_dir.is_symlink()
                            and not _dirs_identical(existing_mod_dir, boot_plan["staged_modules_kver_dir"])
                            and not args.allow_same_kver
                        ):
                            reason_kver = (
                                f"uses kernel release '{boot_plan['new_kver']}'"
                                if inact_kvers
                                else "has no readable kernel release (fail-closed)"
                            )
                            raise UpdateError(
                                f"refusing same-slot update: fallback slot '{inactive_slot}' {reason_kver} "
                                f"with a different /lib/modules/{boot_plan['new_kver']} tree; "
                                f"replacing it would leave fallback slot '{inactive_slot}' with incompatible modules "
                                f"(pass --allow-same-kver to override)"
                            )
                if args.slot_policy == "auto" and selected == "same-slot":
                    _log("================================================================")
                    _log(f"SLOT POLICY: selected 'same-slot' (preserving inactive slot '{inactive_slot or 'none'}' untouched)")
                    for reason in policy_decision["reasons"]:
                        _log(f"  reason: {reason}")
                    _log("================================================================")
                else:
                    _log(
                        f"slot policy: {selected} (target slot={policy_decision['target_slot'] or 'none'}, "
                        f"kver {running_kver} -> {boot_plan['new_kver']})"
                    )

                # Resolve & verify size fit for EVERY target partition BEFORE writing anything.
                for img in boot_plan["images"]:
                    partname = f"{img['partition']}{target_suffix}"
                    dev_path = resolve_partition(ctx, partname, boot_device)
                    if dev_path is None:
                        raise UpdateError(f"target partition PARTNAME={partname} not found")
                    fd = os.open(str(dev_path), os.O_RDONLY | getattr(os, "O_BINARY", 0))
                    try:
                        st = os.fstat(fd)
                        if ctx.require_blkdev and not stat.S_ISBLK(st.st_mode):
                            raise UpdateError(f"{dev_path} is not a block device")
                        part_size = bootctrl.get_block_device_size(fd)
                    finally:
                        os.close(fd)
                    if img["size"] > part_size:
                        raise UpdateError(
                            f"{img['file']} ({img['size']} bytes) exceeds target partition {partname} ({part_size} bytes)"
                        )
                    part_targets.append(
                        {
                            "partition": img["partition"],
                            "partname": partname,
                            "dev_path": dev_path,
                            "part_size": part_size,
                            "image_path": img["path"],
                            "size": img["size"],
                            "sha256": img["sha256"],
                        }
                    )

            # 3. Unpack & validate system bundle (if present) BEFORE mutating boot partitions!
            sys_bundle: dict[str, Any] | None = None
            if sys_bundle_path is not None:
                sys_stage = stage_dir / "system"
                extract_tar_zst(sys_bundle_path, sys_stage, ctx, allow_symlinks=False, skip_symlinks=True)
                sys_bundle = validate_system_bundle_dir(
                    sys_stage,
                    installed_device=installed_device,
                    ctx=ctx,
                )

            # ---- EXECUTION PHASE ----
            boot_result: dict[str, Any] | None = None
            sys_result: dict[str, Any] | None = None

            if boot_plan is not None and policy_decision is not None:
                if policy_decision["selected_policy"] == "same-slot":
                    boot_result = _apply_boot_same_slot(
                        ctx,
                        boot_plan=boot_plan,
                        part_targets=part_targets,
                        active_slot=active_slot,
                        running_kver=running_kver,
                        release_label=release_label,
                        dry_run=args.dry_run,
                        min_battery=args.min_battery,
                        min_voltage_uv=args.min_voltage_uv,
                        force_low_battery=args.force_low_battery,
                        write_hook=write_hook,
                        post_write_hook=post_write_hook,
                    )
                    # Persist last-update.json immediately after a live same-slot flash commits
                    # (BEFORE applying any system overlay) so a system-overlay failure or Ctrl-C
                    # never leaves last-update.json pointing at an older backup!
                    if not args.dry_run and "backup_meta" in boot_result:
                        try:
                            _save_last_update_record(ctx, boot_result["backup_meta"])
                        except OSError as exc:
                            raise UpdateError(f"failed to persist last-update.json: {exc}") from exc
                else:
                    assert active_slot is not None
                    assert policy_decision["target_slot"] is not None
                    boot_result = _apply_boot_inactive_ab(
                        ctx,
                        boot_plan=boot_plan,
                        part_targets=part_targets,
                        active_slot=active_slot,
                        target_slot=policy_decision["target_slot"],
                        running_kver=running_kver,
                        release_label=release_label,
                        bc_cfg=bc_cfg,
                        bootloader=bootloader,
                        allow_unconfirmed_current_slot=args.allow_unconfirmed_current_slot,
                        dry_run=args.dry_run,
                        min_battery=args.min_battery,
                        min_voltage_uv=args.min_voltage_uv,
                        force_low_battery=args.force_low_battery,
                        write_hook=write_hook,
                        post_write_hook=post_write_hook,
                    )

            is_live_inactive_ab = bool(
                boot_plan is not None
                and policy_decision is not None
                and policy_decision["selected_policy"] == "inactive-ab"
                and not args.dry_run
            )

            slot_switch_msg: str | None = None
            try:
                with (_raise_on_sigterm() if is_live_inactive_ab else contextlib.nullcontext()):
                    if sys_bundle is not None:
                        _log(f"applying system overlay ({sys_bundle['version']}, {len(sys_bundle['files'])} entries)...")
                        sys_result = apply_system_bundle(
                            ctx,
                            sys_bundle,
                            overwrite_configs=args.overwrite_configs,
                            no_restart=args.no_restart,
                            dry_run=args.dry_run,
                        )

                    # Commit point for inactive-ab: persist write-ahead pending metadata, then switch active slot LAST.
                    if is_live_inactive_ab:
                        assert active_slot is not None
                        assert policy_decision is not None
                        assert policy_decision["target_slot"] is not None
                        assert boot_result is not None
                        assert "backup_meta" in boot_result

                        _save_pending_update_record(ctx, boot_result["backup_meta"])

                        ok_sw, slot_switch_msg = bootctrl.set_active_slot(
                            policy_decision["target_slot"],
                            tries=DEFAULT_TRIES,
                            backend=bc_cfg["BOOTCTRL_BACKEND"],
                            boot_device=bc_cfg["BOOT_DEVICE"],
                            allow_bootloaders=bc_cfg["BOOTCTRL_ALLOW_BOOTLOADERS"],
                            bootloader=bootloader,
                            current_slot=active_slot,
                            allow_unconfirmed_current=args.allow_unconfirmed_current_slot,
                            dry_run=False,
                            device_path=ctx.bootctrl_device_path,
                            require_blkdev=ctx.require_blkdev,
                            sys_block=ctx.sysfs_dir / "class" / "block",
                            dev_root=ctx.dev_dir,
                        )
                        if not ok_sw:
                            raise UpdateError(f"failed to switch active A/B slot: {slot_switch_msg}")
                        _log(slot_switch_msg)

                        committed_meta = dict(boot_result["backup_meta"])
                        committed_meta["status"] = "committed"
                        committed_meta["committed_at"] = _utc_now_iso()
                        boot_result["backup_meta"] = committed_meta
                        bdir_obj = boot_result.get("backup_dir")
                        if isinstance(bdir_obj, pathlib.Path):
                            try:
                                _write_backup_meta(bdir_obj, committed_meta)
                            except OSError as exc:
                                raise UpdateError(
                                    f"slot switch committed to '{policy_decision['target_slot']}', "
                                    f"but failed to update {bdir_obj / 'backup-meta.json'}: {exc}"
                                ) from exc

                    if is_live_inactive_ab and boot_result is not None and "backup_meta" in boot_result:
                        try:
                            _save_last_update_record(ctx, boot_result["backup_meta"])
                        except OSError as exc:
                            raise UpdateError(f"failed to persist last-update.json: {exc}") from exc
                        _clear_pending_update_record(ctx)
            except BaseException as exc:
                if is_live_inactive_ab and boot_result is not None:
                    assert active_slot is not None
                    assert policy_decision is not None
                    assert policy_decision["target_slot"] is not None
                    assert boot_plan is not None
                    restore_errs = _recover_inactive_ab_post_stage_failure(
                        ctx,
                        boot_result=boot_result,
                        active_slot=active_slot,
                        target_slot=policy_decision["target_slot"],
                        running_kver=running_kver,
                        new_kver=boot_plan["new_kver"],
                        bc_cfg=bc_cfg,
                    )
                    if not isinstance(exc, Exception):
                        if restore_errs:
                            _err(
                                f"inactive-ab recovery after {type(exc).__name__} encountered errors: "
                                f"{'; '.join(restore_errs)}"
                            )
                        raise
                    if restore_errs:
                        raise UpdateError(
                            f"{exc} (AND module recovery encountered errors: {'; '.join(restore_errs)})"
                        ) from exc
                    if not isinstance(exc, UpdateError):
                        raise UpdateError(f"inactive-ab update failed: {exc}") from exc
                raise

            summary = {
                "dry_run": args.dry_run,
                "device": installed_device,
                "release": release_label,
                "slot_policy": policy_decision["selected_policy"] if policy_decision else None,
                "target_slot": policy_decision["target_slot"] if policy_decision else None,
                "boot": (
                    {
                        "backup_id": boot_result["backup_id"],
                        "flashed": boot_result["flashed"],
                        "new_kver": boot_plan["new_kver"],
                        "slot_switch": slot_switch_msg,
                    }
                    if (boot_result is not None and boot_plan is not None)
                    else None
                ),
                "system": sys_result,
            }

            if args.reboot:
                schedule_delayed_reboot(ctx, dry_run=args.dry_run)

            if getattr(args, "json", False):
                print(json.dumps(summary, indent=2))
            else:
                _log("update completed successfully" + (" (dry-run)" if args.dry_run else ""))
                if boot_plan is not None and not args.reboot and not args.dry_run:
                    _log("reboot to boot into the updated kernel (e.g. `sudo systemctl reboot`)")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: rollback
# ---------------------------------------------------------------------------


def cmd_rollback(ctx: UpdateContext, args: argparse.Namespace) -> int:
    require_root_if_needed(ctx, dry_run=args.dry_run)
    bc_cfg = read_bootctrl_conf(ctx)
    boot_device = bc_cfg.get("BOOT_DEVICE", "")
    bootloader = read_running_bootloader(ctx)
    suffix = read_active_slot_suffix(ctx)
    active_slot = ("a" if suffix == "_a" else "b") if suffix in ("_a", "_b") else None

    with update_lock(ctx, dry_run=args.dry_run):
        _reconcile_pending_rollback(ctx, bc_cfg, dry_run=args.dry_run)
        bc_state = inspect_bootctrl_state(ctx, bc_cfg)
        live_pending_slot = _pending_ab_slot_switch(active_slot, bc_state)
        live_active_idx = bc_state.get("active_slot") if isinstance(bc_state, dict) else None
        live_active_slot = (
            bootctrl.slot_to_name(int(live_active_idx)) if live_active_idx in (0, 1) else None
        )
        discarded_backup_ids: set[str] = set()

        # Reconcile any stale uncommitted pending-update.json BEFORE selecting either an
        # explicit --backup or default rollback target so an interrupted same-kver apply's
        # original modules are always restored first.
        if live_pending_slot is None:
            early_pending = _load_pending_update_record(ctx)
            if isinstance(early_pending, dict) and early_pending.get("status") != "aborted":
                early_disc = _reconcile_uncommitted_pending_update(
                    ctx,
                    early_pending,
                    active_slot=active_slot,
                    live_active_slot=live_active_slot,
                    dry_run=args.dry_run,
                )
                if early_disc:
                    discarded_backup_ids.add(early_disc)
            elif isinstance(early_pending, dict) and early_pending.get("status") == "aborted":
                disc_bid = early_pending.get("backup_id")
                if isinstance(disc_bid, str) and disc_bid:
                    discarded_backup_ids.add(disc_bid)
                if active_slot in ("a", "b") and live_active_slot == active_slot and not args.dry_run:
                    _clear_pending_update_record(ctx)

        meta: dict[str, Any] | None = None
        backup_dir: pathlib.Path | None = None

        if args.backup:
            if not BACKUP_ID_RE.fullmatch(args.backup):
                raise UpdateError(f"invalid backup id: {args.backup!r}")
            cand_dir = ctx.state_dir / "backups" / args.backup
            meta_path = cand_dir / "backup-meta.json"
            if not meta_path.is_file():
                raise UpdateError(f"backup {args.backup!r} not found under {ctx.state_dir / 'backups'}")
            try:
                parsed_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise UpdateError(f"corrupt or unreadable backup metadata in {meta_path}: {exc}") from exc
            if not isinstance(parsed_meta, dict):
                raise UpdateError(f"corrupt backup metadata in {meta_path}: expected JSON object")
            meta = parsed_meta
            backup_dir = cand_dir
            if live_pending_slot is None and (
                args.backup in discarded_backup_ids or meta.get("status") == "aborted"
            ):
                raise UpdateError(
                    f"backup {args.backup!r} is from an aborted/uncommitted update and cannot be rolled back"
                )
            if meta.get("status") == "switching":
                meta_from = str(meta.get("from_slot") or meta.get("previous_active_slot") or "")
                meta_to = str(meta.get("to_slot") or meta.get("target_slot") or "")
                pending_for_switch = _load_pending_update_record(ctx)
                matches_pre_reboot = (
                    live_pending_slot is not None
                    and active_slot in ("a", "b")
                    and _matches_ab_transition(meta, from_slot=active_slot, to_slot=live_pending_slot)
                )
                matches_post_reboot = (
                    live_pending_slot is None
                    and meta.get("slot_policy") == "inactive-ab"
                    and active_slot in ("a", "b")
                    and live_active_slot == active_slot
                    and meta_to == active_slot
                    and meta_from in ("a", "b")
                    and meta_from != active_slot
                    and isinstance(pending_for_switch, dict)
                    and pending_for_switch.get("backup_id") == args.backup
                )
                if not (matches_pre_reboot or matches_post_reboot):
                    raise UpdateError(
                        f"backup {args.backup!r} has status 'switching' without a matching live A/B transition "
                        f"(running={active_slot!r}, active={live_active_slot!r}, transition={meta_from!r}->{meta_to!r})"
                    )
            if live_pending_slot is not None:
                rec_prev = str(meta.get("from_slot") or meta.get("previous_active_slot") or "")
                if meta.get("slot_policy") != "inactive-ab" or rec_prev != active_slot:
                    raise UpdateError(
                        f"pending A/B slot switch to '{live_pending_slot}' is currently active on bootctrl "
                        f"(running slot '{active_slot}'); refusing --backup {args.backup!r} "
                        f"({meta.get('slot_policy')!r}) while pending slot remains selected — "
                        f"run `headless-update rollback` without --backup first"
                    )
        elif live_pending_slot is not None:
            assert active_slot is not None
            pending_rec = _load_pending_update_record(ctx)
            last_rec = _load_last_update_record(ctx)
            if _matches_ab_transition(pending_rec, from_slot=active_slot, to_slot=live_pending_slot):
                assert pending_rec is not None
                meta, backup_dir = _load_record_with_backup_dir(ctx, pending_rec)
            elif _matches_ab_transition(last_rec, from_slot=active_slot, to_slot=live_pending_slot):
                assert last_rec is not None
                meta, backup_dir = _load_record_with_backup_dir(ctx, last_rec)
            else:
                for b in list_backups(ctx):
                    if b.get("status") == "aborted":
                        continue
                    if _matches_ab_transition(b, from_slot=active_slot, to_slot=live_pending_slot):
                        meta = b
                        backup_dir = pathlib.Path(b["path"])
                        break
            if meta is None:
                _warn(
                    f"live pending A/B slot switch ({active_slot} -> {live_pending_slot}) detected on bootctrl "
                    f"without matching rollback metadata; rolling active slot back to running slot '{active_slot}'"
                )
                meta = {
                    "schema_version": 1,
                    "backup_id": None,
                    "backup_seq": _next_backup_seq(ctx),
                    "created_at": _utc_now_iso(),
                    "slot_policy": "inactive-ab",
                    "status": "switching",
                    "slot": active_slot,
                    "from_slot": active_slot,
                    "to_slot": live_pending_slot,
                    "target_slot": live_pending_slot,
                    "previous_active_slot": active_slot,
                    "modules_backup_dir": None,
                }
        else:
            pending_rec = _load_pending_update_record(ctx)
            if isinstance(pending_rec, dict) and pending_rec.get("status") != "aborted":
                rec_policy = pending_rec.get("slot_policy")
                rec_from = str(pending_rec.get("from_slot") or pending_rec.get("previous_active_slot") or "")
                rec_to = str(pending_rec.get("to_slot") or pending_rec.get("target_slot") or "")
                if (
                    rec_policy == "inactive-ab"
                    and active_slot in ("a", "b")
                    and rec_to == active_slot
                    and rec_from in ("a", "b")
                    and rec_from != active_slot
                ):
                    _log(
                        f"reconciling committed pending A/B update ({rec_from} -> {active_slot}) "
                        f"from pending-update.json over last-update.json"
                    )
                    cand_meta, cand_dir = _load_record_with_backup_dir(ctx, pending_rec)
                    if (
                        cand_meta.get("status") != "aborted"
                        and _matches_ab_transition(cand_meta, from_slot=rec_from, to_slot=active_slot)
                    ):
                        meta, backup_dir = cand_meta, cand_dir
                    else:
                        meta, backup_dir = pending_rec, cand_dir

            if meta is None:
                last = _load_last_update_record(ctx)
                running_slot_label = active_slot or "none"
                eligible_backups = [
                    b
                    for b in list_backups(ctx)
                    if b.get("status") not in ("aborted", "switching")
                    and b.get("backup_id") not in discarded_backup_ids
                    and (
                        b.get("status") != "staging"
                        or (
                            b.get("slot_policy") == "same-slot"
                            and str(b.get("slot") or "") == running_slot_label
                        )
                    )
                ]
                newest_same_slot = next(
                    (
                        b
                        for b in eligible_backups
                        if b.get("slot_policy") == "same-slot"
                        and str(b.get("slot") or "") == running_slot_label
                        and b.get("status") in ("committed", "staging")
                    ),
                    None,
                )
                if (
                    last
                    and last.get("status") not in ("aborted", "switching")
                    and last.get("backup_id") not in discarded_backup_ids
                ):
                    if (
                        newest_same_slot is not None
                        and newest_same_slot.get("backup_id") != last.get("backup_id")
                        and _backup_sort_key(newest_same_slot) > _backup_sort_key(last)
                    ):
                        _warn(
                            f"preferring newer {newest_same_slot.get('status')} same-slot backup "
                            f"{newest_same_slot.get('backup_id')} for slot '{running_slot_label}' "
                            f"over older last-update.json ({last.get('backup_id')})"
                        )
                        meta = newest_same_slot
                        backup_dir = pathlib.Path(newest_same_slot["path"])
                    else:
                        meta, backup_dir = _load_record_with_backup_dir(ctx, last)
                elif eligible_backups:
                    meta = eligible_backups[0]
                    backup_dir = pathlib.Path(meta["path"])

        if meta is None:
            raise UpdateError("no rollback backup or previous A/B update metadata found")

        policy = meta.get("slot_policy")
        if policy == "inactive-ab":
            prev_slot = str(meta.get("from_slot") or meta.get("previous_active_slot") or "")
            if prev_slot not in ("a", "b"):
                raise UpdateError(f"invalid previous_active_slot={prev_slot!r} in rollback metadata")
            target_info = inspect_slot_state(ctx, prev_slot, boot_device)
            if target_info["classification"] != "headless-phone":
                raise UpdateError(
                    f"refusing A/B rollback to slot '{prev_slot}': classified as '{target_info['classification']}'"
                )
            vb_tgt = inspect_vbmeta_slot(ctx, prev_slot, boot_device)
            if not (vb_tgt.get("valid") and vb_tgt.get("verification_disabled")):
                raise UpdateError(f"refusing A/B rollback to slot '{prev_slot}': vbmeta_{prev_slot} AVB not disabled")

            mod_backup_name = meta.get("modules_backup_dir")
            mod_backup_src: pathlib.Path | None = None
            if mod_backup_name:
                if (
                    not isinstance(mod_backup_name, str)
                    or "/" in mod_backup_name
                    or "\\" in mod_backup_name
                    or mod_backup_name in (".", "..")
                ):
                    raise UpdateError(f"unsafe modules_backup_dir {mod_backup_name!r} in rollback metadata")
                if backup_dir is None:
                    raise UpdateError(f"rollback backup directory missing for backed-up modules {mod_backup_name!r}")
                mod_backup_src = backup_dir / mod_backup_name
                if not mod_backup_src.is_dir():
                    raise UpdateError(f"backed-up modules directory missing: {mod_backup_src}")
                if not meta.get("running_kver"):
                    raise UpdateError("rollback metadata has modules_backup_dir but missing running_kver")

            mod_kver: str | None = (
                str(meta["running_kver"]) if (mod_backup_src is not None and meta.get("running_kver")) else None
            )
            cur_mod_snapshot: pathlib.Path | None = None
            had_existing_mod_dir = False
            keep_snapshot_on_disk = False
            want_idx = bootctrl.normalize_slot(prev_slot)
            other_idx = bootctrl.other_slot(want_idx)
            other_slot_name = bootctrl.slot_to_name(other_idx)

            if mod_backup_src is not None and not args.dry_run:
                assert mod_kver is not None
                # Verify bootctrl slot switch pre-checks before mutating /lib/modules.
                ok_pre, msg_pre = bootctrl.set_active_slot(
                    prev_slot,
                    tries=DEFAULT_TRIES,
                    backend=bc_cfg["BOOTCTRL_BACKEND"],
                    boot_device=boot_device,
                    allow_bootloaders=bc_cfg["BOOTCTRL_ALLOW_BOOTLOADERS"],
                    bootloader=bootloader,
                    current_slot=active_slot,
                    allow_unconfirmed_current=True,
                    preserve_target_successful=True,
                    dry_run=True,
                    device_path=ctx.bootctrl_device_path,
                    require_blkdev=ctx.require_blkdev,
                    sys_block=ctx.sysfs_dir / "class" / "block",
                    dev_root=ctx.dev_dir,
                )
                if not ok_pre:
                    raise UpdateError(f"A/B rollback slot switch pre-check failed: {msg_pre}")

                # Snapshot current (slot B's) /lib/modules/<kver> on the same filesystem BEFORE mutating it,
                # so if set_active_slot() fails or is interrupted before committing, we can atomically restore it!
                cur_mod_dir = ctx.modules_dir / mod_kver
                if cur_mod_dir.is_dir() and not cur_mod_dir.is_symlink():
                    had_existing_mod_dir = True
                    cur_mod_snapshot = (
                        ctx.modules_dir
                        / f".headless-rollback-{mod_kver}.{os.getpid()}.{secrets.token_hex(4)}.bak"
                    )
                    try:
                        shutil.copytree(cur_mod_dir, cur_mod_snapshot, symlinks=False)
                        _sync_tree(cur_mod_snapshot)
                    except BaseException as exc:
                        with contextlib.suppress(OSError):
                            if cur_mod_snapshot.exists():
                                shutil.rmtree(cur_mod_snapshot)
                        if not isinstance(exc, Exception):
                            raise
                        raise UpdateError(
                            f"failed to snapshot current /lib/modules/{mod_kver} before A/B rollback: {exc}"
                        ) from exc

            pending_rb_written = False
            if mod_backup_src is not None and not args.dry_run:
                assert mod_kver is not None
                _save_pending_rollback_record(
                    ctx,
                    {
                        "schema_version": 1,
                        "kver": mod_kver,
                        "from_slot": other_slot_name,
                        "to_slot": prev_slot,
                        "snapshot_dir_name": cur_mod_snapshot.name if cur_mod_snapshot is not None else None,
                        "had_existing_mod_dir": had_existing_mod_dir,
                        "backup_id": meta.get("backup_id"),
                        "modules_backup_dir": mod_backup_name,
                        "created_at": _utc_now_iso(),
                    },
                )
                pending_rb_written = True

            modules_mutated = False
            try:
                shield_cm = (
                    _defer_termination_signals()
                    if (mod_backup_src is not None and not args.dry_run)
                    else contextlib.nullcontext()
                )
                with shield_cm:
                    if mod_backup_src is not None and not args.dry_run:
                        assert mod_kver is not None
                        _log(f"restoring /lib/modules/{mod_kver} from {mod_backup_src.name}...")
                        modules_mutated = True
                        _swap_modules_dir(mod_backup_src, ctx.modules_dir, mod_kver)

                    ok_sw, msg_sw = bootctrl.set_active_slot(
                        prev_slot,
                        tries=DEFAULT_TRIES,
                        backend=bc_cfg["BOOTCTRL_BACKEND"],
                        boot_device=boot_device,
                        allow_bootloaders=bc_cfg["BOOTCTRL_ALLOW_BOOTLOADERS"],
                        bootloader=bootloader,
                        current_slot=active_slot,
                        allow_unconfirmed_current=True,
                        preserve_target_successful=True,
                        dry_run=args.dry_run,
                        device_path=ctx.bootctrl_device_path,
                        require_blkdev=ctx.require_blkdev,
                        sys_block=ctx.sysfs_dir / "class" / "block",
                        dev_root=ctx.dev_dir,
                    )
                    if not ok_sw:
                        raise UpdateError(f"A/B rollback slot switch failed: {msg_sw}")
                    if mod_backup_src is not None and args.dry_run:
                        _log(f"[dry-run] would restore /lib/modules/{meta['running_kver']} from {mod_backup_src.name}")
                    if not args.dry_run:
                        post_bc = inspect_bootctrl_state(ctx, bc_cfg)
                        if not post_bc.get("valid") or post_bc.get("active_slot") != want_idx:
                            raise UpdateError(
                                f"A/B rollback post-switch verification failed: expected valid active slot '{prev_slot}' ({want_idx}), "
                                f"got valid={post_bc.get('valid')}, active_slot={post_bc.get('active_slot')!r} "
                                f"({post_bc.get('error') or 'mismatch'})"
                            )
                        if live_pending_slot is not None and post_bc.get("active_slot") == bootctrl.normalize_slot(live_pending_slot):
                            raise UpdateError(
                                f"A/B rollback failed to switch bootctrl away from pending slot '{live_pending_slot}'"
                            )
            except BaseException as exc:
                if modules_mutated and not args.dry_run:
                    assert mod_kver is not None
                    restore_err: str | None = None
                    live_active_idx: int | None = None
                    try:
                        bc_after = inspect_bootctrl_state(ctx, bc_cfg)
                        if isinstance(bc_after, dict) and bc_after.get("active_slot") in (0, 1):
                            live_active_idx = int(bc_after["active_slot"])
                    except Exception as iexc:
                        _warn(f"could not re-inspect bootctrl after A/B rollback failure: {iexc}")

                    if live_active_idx == want_idx:
                        _warn(
                            f"bootctrl active slot already switched to '{prev_slot}'; "
                            f"keeping restored /lib/modules/{mod_kver}"
                        )
                    elif live_active_idx == other_idx:
                        with _defer_termination_signals():
                            cur_mod_dst = ctx.modules_dir / mod_kver
                            try:
                                if cur_mod_snapshot is not None and cur_mod_snapshot.is_dir():
                                    if not _dirs_identical(cur_mod_dst, cur_mod_snapshot):
                                        _replace_dir_atomic(cur_mod_snapshot, ctx.modules_dir, mod_kver)
                                    else:
                                        _sync_tree(cur_mod_dst)
                                    _log(
                                        f"A/B rollback did not commit (slot '{other_slot_name}' still active); "
                                        f"restored previous /lib/modules/{mod_kver}"
                                    )
                                elif not had_existing_mod_dir:
                                    if cur_mod_dst.exists() and not cur_mod_dst.is_symlink():
                                        shutil.rmtree(cur_mod_dst)
                                    _fsync_dir(ctx.modules_dir, strict=True)
                            except Exception as mrexc:
                                keep_snapshot_on_disk = True
                                restore_err = f"/lib/modules/{mod_kver}: {mrexc}"
                    else:
                        keep_snapshot_on_disk = True
                        _warn(
                            f"bootctrl active slot is indeterminate after A/B rollback failure; "
                            f"preserving module snapshot at {cur_mod_snapshot} and pending-rollback.json for recovery"
                        )

                    if not isinstance(exc, Exception):
                        if restore_err:
                            _err(
                                f"A/B rollback module recovery after {type(exc).__name__} failed: {restore_err}"
                            )
                        raise
                    if restore_err:
                        raise UpdateError(
                            f"{exc} (AND module rollback recovery failed: {restore_err})"
                        ) from exc
                    if not isinstance(exc, UpdateError):
                        raise UpdateError(f"A/B rollback failed: {exc}") from exc
                raise
            finally:
                if not keep_snapshot_on_disk:
                    journal_cleared = True
                    if pending_rb_written:
                        try:
                            _clear_pending_rollback_record(ctx, strict=True)
                        except UpdateError as cexc:
                            journal_cleared = False
                            _warn(
                                f"failed to durably clear pending-rollback.json ({cexc}); "
                                f"preserving snapshot {cur_mod_snapshot} for recovery"
                            )
                    if journal_cleared and cur_mod_snapshot is not None:
                        with contextlib.suppress(OSError):
                            if cur_mod_snapshot.exists():
                                shutil.rmtree(cur_mod_snapshot)

            if not args.dry_run:
                rolled_meta = {k: v for k, v in meta.items() if k != "path"}
                rolled_meta["status"] = "rolled-back"
                rolled_meta["rolled_back_at"] = _utc_now_iso()
                _clear_pending_update_record(ctx)
                if backup_dir is not None and backup_dir.is_dir():
                    try:
                        _write_backup_meta(backup_dir, rolled_meta)
                    except (OSError, UpdateError) as mexc:
                        _warn(f"rollback succeeded, but failed to update {backup_dir / 'backup-meta.json'}: {mexc}")
                try:
                    _save_last_update_record(ctx, rolled_meta)
                except (OSError, UpdateError) as lexc:
                    _warn(f"rollback succeeded, but failed to update last-update.json: {lexc}")
            _log(msg_sw)
            if args.reboot:
                schedule_delayed_reboot(ctx, dry_run=args.dry_run)
            return 0

        if policy == "same-slot":
            bc_unres = _bootctrl_unresolved_error(bc_cfg, bc_state)
            if bc_unres is not None:
                raise UpdateError(bc_unres)
            if backup_dir is None or not backup_dir.is_dir():
                raise UpdateError("same-slot backup directory is missing")
            bat = check_battery_gate(ctx, min_battery=args.min_battery, min_voltage_uv=args.min_voltage_uv)
            if not bat["ok"] and not args.force_low_battery:
                raise UpdateError(
                    f"battery/voltage safety gate blocked rollback: {bat['reason']} "
                    f"(pass --force-low-battery to override)"
                )

            parts = meta.get("partitions") or []
            if not parts:
                raise UpdateError(f"backup {meta.get('backup_id')} contains no partition images to restore")

            # Verify ALL backup images & target partitions BEFORE writing a single byte.
            plan: list[tuple[pathlib.Path, pathlib.Path, str, str]] = []
            for pentry in parts:
                partname = str(pentry["partname"])
                fname = str(pentry["file"])
                want_sha = str(pentry["sha256"]).lower()
                want_sz = int(pentry["size"])
                if "/" in fname or "\\" in fname or fname in (".", ".."):
                    raise UpdateError(f"unsafe backup filename {fname!r}")
                bpath = backup_dir / fname
                if not bpath.is_file():
                    raise UpdateError(f"backup file missing: {bpath}")
                if bpath.stat().st_size != want_sz:
                    raise UpdateError(f"backup file size mismatch for {fname}")
                if sha256_file(bpath) != want_sha:
                    raise UpdateError(f"backup file SHA-256 mismatch for {fname}")
                dev_path = resolve_partition(ctx, partname, boot_device)
                if dev_path is None:
                    raise UpdateError(f"target partition PARTNAME={partname} not found for rollback")
                plan.append((dev_path, bpath, want_sha, partname))

            mod_backup_name = meta.get("modules_backup_dir")
            mod_backup_src: pathlib.Path | None = None
            if mod_backup_name:
                if (
                    not isinstance(mod_backup_name, str)
                    or "/" in mod_backup_name
                    or "\\" in mod_backup_name
                    or mod_backup_name in (".", "..")
                ):
                    raise UpdateError(f"unsafe modules_backup_dir {mod_backup_name!r} in rollback metadata")
                mod_backup_src = backup_dir / mod_backup_name
                if not mod_backup_src.is_dir():
                    raise UpdateError(f"backed-up modules directory missing: {mod_backup_src}")

            pre_mod_backup_name = meta.get("preexisting_modules_backup_dir")
            pre_mod_backup_src: pathlib.Path | None = None
            if pre_mod_backup_name:
                if (
                    not isinstance(pre_mod_backup_name, str)
                    or "/" in pre_mod_backup_name
                    or "\\" in pre_mod_backup_name
                    or pre_mod_backup_name in (".", "..")
                ):
                    raise UpdateError(f"unsafe preexisting_modules_backup_dir {pre_mod_backup_name!r} in rollback metadata")
                if not meta.get("new_kver") or not KVER_RE.fullmatch(str(meta["new_kver"])):
                    raise UpdateError("rollback metadata has preexisting_modules_backup_dir but invalid new_kver")
                pre_mod_backup_src = backup_dir / pre_mod_backup_name
                if not pre_mod_backup_src.is_dir():
                    raise UpdateError(f"backed-up pre-existing modules directory missing: {pre_mod_backup_src}")

            if args.dry_run:
                _log(
                    f"[dry-run] would restore {len(plan)} partition(s) from backup {meta.get('backup_id')}"
                    + (f" and /lib/modules/{meta.get('running_kver')}" if mod_backup_src else "")
                    + (f" and pre-existing /lib/modules/{meta.get('new_kver')}" if pre_mod_backup_src else "")
                )
            else:
                with _defer_termination_signals():
                    for dev_path, bpath, want_sha, partname in plan:
                        _log(f"restoring {partname} from {bpath.name}...")
                        write_partition_verified(
                            dev_path,
                            bpath,
                            want_sha,
                            require_blkdev=ctx.require_blkdev,
                            scrub_tail=False,
                        )
                    if mod_backup_src is not None and meta.get("running_kver"):
                        _log(f"restoring /lib/modules/{meta['running_kver']}...")
                        _swap_modules_dir(mod_backup_src, ctx.modules_dir, str(meta["running_kver"]))
                    if pre_mod_backup_src is not None and meta.get("new_kver"):
                        _log(f"restoring pre-existing /lib/modules/{meta['new_kver']}...")
                        _swap_modules_dir(pre_mod_backup_src, ctx.modules_dir, str(meta["new_kver"]))
                rolled_meta = {k: v for k, v in meta.items() if k != "path"}
                rolled_meta["status"] = "rolled-back"
                rolled_meta["rolled_back_at"] = _utc_now_iso()
                try:
                    _write_backup_meta(backup_dir, rolled_meta)
                except (OSError, UpdateError) as mexc:
                    _warn(f"rollback succeeded, but failed to update {backup_dir / 'backup-meta.json'}: {mexc}")
                try:
                    _save_last_update_record(ctx, rolled_meta)
                except (OSError, UpdateError) as lexc:
                    _warn(f"rollback succeeded, but failed to update last-update.json: {lexc}")
                _log(f"rollback from backup {meta.get('backup_id')} completed and verified")

            if args.reboot:
                schedule_delayed_reboot(ctx, dry_run=args.dry_run)
            return 0

        raise UpdateError(f"unsupported backup slot_policy {policy!r}")


# ---------------------------------------------------------------------------
# Subcommand: cleanup
# ---------------------------------------------------------------------------


def cmd_cleanup(ctx: UpdateContext, args: argparse.Namespace) -> int:
    require_root_if_needed(ctx, dry_run=args.dry_run)
    if args.keep_backups < 0:
        raise UpdateError("--keep-backups must be >= 0")

    bc_cfg = read_bootctrl_conf(ctx)
    boot_device = bc_cfg.get("BOOT_DEVICE", "")
    running_kver = get_running_kver(ctx)
    suffix = read_active_slot_suffix(ctx)
    active_slot = ("a" if suffix == "_a" else "b") if suffix in ("_a", "_b") else None
    inactive_slot = ("b" if active_slot == "a" else "a") if active_slot else None

    with update_lock(ctx, dry_run=args.dry_run):
        backups = list_backups(ctx)
        pending = _load_pending_update_record(ctx)
        pending_rb = _load_pending_rollback_record(ctx)
        pending_bid = str(pending.get("backup_id") or "") if pending else ""
        pending_rb_bid = str(pending_rb.get("backup_id") or "") if pending_rb else ""
        keep_list = backups[: args.keep_backups]
        keep_ids = {str(b.get("backup_id") or "") for b in keep_list}
        if pending_bid:
            keep_ids.add(pending_bid)
        if pending_rb_bid:
            keep_ids.add(pending_rb_bid)
        prune_list = [b for b in backups[args.keep_backups :] if str(b.get("backup_id") or "") not in keep_ids]

        pruned_backups: list[str] = []
        for b in prune_list:
            bpath = pathlib.Path(b["path"])
            bid = str(b.get("backup_id") or bpath.name)
            if not args.dry_run:
                shutil.rmtree(bpath)
            pruned_backups.append(bid)
            _log(f"{'[dry-run] would remove' if args.dry_run else 'removed'} old backup {bid}")

        # Determine protected /lib/modules/<kver> directories (NEVER delete running or other slot!).
        protected_kvers: set[str] = {running_kver}
        for b in keep_list:
            for key in ("running_kver", "new_kver"):
                val = b.get(key)
                if isinstance(val, str) and val:
                    protected_kvers.add(val)
        for rec in (_load_last_update_record(ctx), pending, pending_rb):
            if rec:
                for key in ("running_kver", "new_kver", "kver"):
                    val = rec.get(key)
                    if isinstance(val, str) and val:
                        protected_kvers.add(val)

        can_prune_modules = True
        if inactive_slot is not None:
            try:
                inact_info = inspect_slot_state(ctx, inactive_slot, boot_device)
            except Exception as exc:
                inact_info = {"classification": "unknown", "reason": str(exc), "module_kvers": []}

            inact_class = str(inact_info.get("classification") or "unknown")
            if inact_class in ("android", "empty"):
                pass  # Positively non-headless inactive slot; safe to prune unreferenced modules.
            elif inact_class == "headless-phone":
                other_kvers = {str(k) for k in (inact_info.get("module_kvers") or []) if isinstance(k, str) and k}
                if other_kvers:
                    protected_kvers.update(other_kvers)
                else:
                    can_prune_modules = False
                    _warn(
                        f"inactive slot '{inactive_slot}' is headless-phone with no readable kernel release; "
                        f"skipping /lib/modules pruning to stay safe"
                    )
            else:
                can_prune_modules = False
                _warn(
                    f"inactive slot '{inactive_slot}' classified as '{inact_class}' "
                    f"({inact_info.get('reason') or 'unclassified'}); "
                    f"skipping /lib/modules pruning to preserve fallback slot modules"
                )

        pruned_kvers: list[str] = []
        if can_prune_modules and ctx.modules_dir.is_dir():
            for entry in sorted(ctx.modules_dir.iterdir()):
                if not entry.is_dir() or entry.is_symlink():
                    continue
                if entry.name.startswith(".") or entry.name in protected_kvers:
                    continue
                if not args.dry_run:
                    shutil.rmtree(entry)
                pruned_kvers.append(entry.name)
                _log(f"{'[dry-run] would remove' if args.dry_run else 'removed'} unused module tree /lib/modules/{entry.name}")

        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "dry_run": args.dry_run,
                        "pruned_backups": pruned_backups,
                        "kept_backups": [b.get("backup_id") for b in keep_list],
                        "pruned_modules": pruned_kvers,
                        "protected_modules": sorted(protected_kvers),
                    },
                    indent=2,
                )
            )
    return 0


# ---------------------------------------------------------------------------
# CLI Argument Parser & Entry Point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="headless-update",
        description="On-device OTA updater for headless-phone (boot/kernel + system overlay).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show device, slot, AVB, battery, and update status")
    p_status.add_argument("--json", action="store_true", help="Output structured JSON")

    p_check = sub.add_parser("check", help="Check GitHub Releases for available updates")
    p_check.add_argument("--repo", default=None, help=f"GitHub repo owner/name (default: {DEFAULT_REPO})")
    p_check.add_argument("--prerelease", action="store_true", help="Include prereleases when checking latest")
    p_check.add_argument("--json", action="store_true", help="Output structured JSON")

    p_apply = sub.add_parser("apply", help="Apply an online or offline boot and/or system update")
    p_apply.add_argument("--release", default=None, help="GitHub release tag or 'latest'")
    p_apply.add_argument("--repo", default=None, help=f"GitHub repo owner/name (default: {DEFAULT_REPO})")
    p_apply.add_argument("--prerelease", action="store_true", help="Allow prereleases with --release latest")
    p_apply.add_argument("--boot-bundle", default=None, help="Local headless-phone-boot-<device>.tar.zst path")
    p_apply.add_argument("--system-bundle", default=None, help="Local headless-phone-system-<device>.tar.zst path")
    p_apply.add_argument("--bundle-dir", default=None, help="Local directory containing bundle(s) and optional SHA256SUMS.txt")
    p_apply.add_argument("--checksums", default=None, help="Explicit outer SHA256SUMS.txt path")
    p_apply.add_argument("--require-checksums", action="store_true", help="Require outer SHA256SUMS.txt verification")
    p_apply.add_argument("--kernel-only", action="store_true", help="Only apply boot/kernel bundle")
    p_apply.add_argument("--system-only", action="store_true", help="Only apply system overlay bundle")
    p_apply.add_argument(
        "--slot-policy",
        choices=("auto", "same-slot", "inactive-ab"),
        default="auto",
        help="Target slot policy (default: auto)",
    )
    p_apply.add_argument("--min-battery", type=int, default=DEFAULT_MIN_BATTERY, help="Minimum battery %% (default: 15)")
    p_apply.add_argument(
        "--min-voltage-uv",
        type=int,
        default=DEFAULT_MIN_VOLTAGE_UV,
        help="Minimum battery voltage_now in uV (default: 3550000)",
    )
    p_apply.add_argument("--force-low-battery", action="store_true", help="Override battery/voltage safety gate")
    p_apply.add_argument(
        "--allow-overwrite-android",
        action="store_true",
        help="Allow --slot-policy inactive-ab to overwrite an android/unknown inactive slot",
    )
    p_apply.add_argument(
        "--allow-same-kver",
        action="store_true",
        help="Allow replacing a shared /lib/modules/<kver> tree (same kver on inactive-ab or fallback slot overlap on same-slot)",
    )
    p_apply.add_argument(
        "--allow-unconfirmed-current-slot",
        action="store_true",
        help="Allow --slot-policy inactive-ab when current slot is not yet marked successful=1",
    )
    p_apply.add_argument("--allow-shell-mode", action="store_true", help="Allow flashing a headless.shell=1 boot image")
    p_apply.add_argument("--overwrite-configs", action="store_true", help="Overwrite user-modified /etc/ conffiles")
    p_apply.add_argument("--no-restart", action="store_true", help="Do not live-restart services after system overlay apply")
    p_apply.add_argument("--dry-run", action="store_true", help="Run all pre-flight checks and planning with zero mutations")
    p_apply.add_argument("--reboot", action="store_true", help="Schedule a clean 2s delayed reboot after apply")
    p_apply.add_argument("--json", action="store_true", help="Output structured JSON summary")

    p_rb = sub.add_parser("rollback", help="Roll back the previous boot/kernel update")
    p_rb.add_argument("--backup", default=None, help="Specific backup ID under /var/lib/headless-phone/backups/")
    p_rb.add_argument("--min-battery", type=int, default=DEFAULT_MIN_BATTERY, help="Minimum battery %% (default: 15)")
    p_rb.add_argument("--min-voltage-uv", type=int, default=DEFAULT_MIN_VOLTAGE_UV, help="Minimum voltage_now uV")
    p_rb.add_argument("--force-low-battery", action="store_true", help="Override battery/voltage safety gate")
    p_rb.add_argument("--dry-run", action="store_true", help="Validate rollback plan with zero mutations")
    p_rb.add_argument("--reboot", action="store_true", help="Schedule a clean 2s delayed reboot after rollback")

    p_clean = sub.add_parser("cleanup", help="Prune old backups and unused /lib/modules/<kver> directories")
    p_clean.add_argument("--keep-backups", type=int, default=DEFAULT_KEEP_BACKUPS, help="Number of newest backups to keep")
    p_clean.add_argument("--dry-run", action="store_true", help="Show what would be pruned without deleting anything")
    p_clean.add_argument("--json", action="store_true", help="Output structured JSON summary")

    return parser


def main(argv: list[str] | None = None, *, ctx: UpdateContext | None = None) -> int:
    global _LOG_TO_STDERR
    parser = build_parser()
    args = parser.parse_args(argv)
    eff_ctx = ctx if ctx is not None else UpdateContext()
    prev_log_stderr = _LOG_TO_STDERR
    _LOG_TO_STDERR = bool(getattr(args, "json", False))
    try:
        if args.command == "status":
            return cmd_status(eff_ctx, args)
        if args.command == "check":
            return cmd_check(eff_ctx, args)
        if args.command == "apply":
            return cmd_apply(eff_ctx, args)
        if args.command == "rollback":
            return cmd_rollback(eff_ctx, args)
        if args.command == "cleanup":
            return cmd_cleanup(eff_ctx, args)
        raise UpdateError(f"unknown subcommand: {args.command!r}")
    except _TerminationSignal as exc:
        _err(str(exc))
        return 128 + getattr(signal, "SIGTERM", 15)
    except UpdateError as exc:
        _err(str(exc))
        return 1
    finally:
        _LOG_TO_STDERR = prev_log_stderr


if __name__ == "__main__":
    sys.exit(main())
