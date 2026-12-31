"""Shared lightweight sysfs, procfs, device-identity, locking, and protocol helpers.

Used across headless-phone hardware CLIs to avoid duplicating Python 3.13
`-ENODATA`-safe sysfs readers, devfreq/thermal helpers, device identity parsers,
POSIX flock / SIGTERM guards, Edge TPU / BT UART / ST54J / MPSS discovery,
Google LWIS ioctl marshaling, and Linux Generic Netlink framing.

Packaged into `/usr/lib/headless-phone/headless_sysfs.py` on both Debian and
Arch Linux ARM. Pure stdlib; fast import with zero subprocess side effects.

License: AGPL-3.0-only
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import contextlib
import ctypes
import os
import pathlib
import re
import signal
import socket
import stat
import struct
import threading
import time
from typing import Any

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]

BITS_PER_LONG = (struct.calcsize("L") * 8) if os.name == "posix" else 64

DEFAULT_DEVICE_CONF = pathlib.Path("/etc/headless-phone/device.conf")
DEFAULT_BOOTCONFIG = pathlib.Path("/proc/bootconfig")
DEFAULT_VENDOR_BUILD_PROP = pathlib.Path("/vendor/build.prop")
DEFAULT_SYSFS_ROOT = pathlib.Path("/sys")
DEFAULT_DEV_ROOT = pathlib.Path("/dev")
DEFAULT_ROOT = pathlib.Path("/")
DEFAULT_TTY_SYSFS = pathlib.Path("/sys/class/tty")
DEFAULT_CMDLINE_PATH = pathlib.Path("/proc/cmdline")
DEFAULT_LWIS_SYSFS = pathlib.Path("/sys/module/lwis")

_TRAILING_NUM_RE = re.compile(r"(\d+)$")
_BOOTCONFIG_LINE_RE = re.compile(r'^\s*([A-Za-z0-9_.-]+)\s*=\s*"?([^"\n]*)"?\s*$')

# ---------------------------------------------------------------------------
# FHS vs legacy /usr/local/lib helper directory resolution
# ---------------------------------------------------------------------------


def resolve_lib_dir(subsys: str) -> pathlib.Path:
    """Resolve `/usr/lib/headless-phone/<subsys>` with legacy `/usr/local/lib/headless-<subsys>` fallback."""
    fhs = pathlib.Path("/usr/lib/headless-phone") / subsys
    legacy = pathlib.Path("/usr/local/lib") / f"headless-{subsys}"
    return fhs if fhs.is_dir() or not legacy.is_dir() else legacy


# ---------------------------------------------------------------------------
# Sysfs / procfs readers (Python 3.13 -ENODATA raw-bytes safe)
# ---------------------------------------------------------------------------


def read_sysfs_text(path: pathlib.Path, *, replace_nul: bool = False) -> str | None:
    """Read a sysfs/procfs text attribute via raw bytes, guarding Python 3.13 -ENODATA."""
    try:
        raw_bytes = path.read_bytes()
        if not raw_bytes:
            return None
        if replace_nul:
            raw_bytes = raw_bytes.replace(b"\x00", b" ")
        val = raw_bytes.decode("utf-8", errors="replace").strip()
        return val if val else None
    except (OSError, TypeError, AttributeError):
        return None


def read_sysfs_int(path: pathlib.Path, *, reject_negative: bool = False) -> int | None:
    """Read the first whitespace-delimited integer (auto-base) from a sysfs/procfs file."""
    raw = read_sysfs_text(path)
    if raw is None:
        return None
    try:
        val = int(raw.split()[0], 0)
    except ValueError:
        return None
    if reject_negative and val < 0:
        return None
    return val


def read_sysfs_int_list(path: pathlib.Path, *, strict: bool = False) -> list[int] | None:
    """Read whitespace-separated integers from a sysfs file."""
    raw = read_sysfs_text(path)
    if raw is None:
        return None
    vals: list[int] = []
    for tok in raw.split():
        try:
            vals.append(int(tok, 0))
        except ValueError:
            if strict:
                return None
            continue
    return vals if (vals or strict) else None


def read_sysfs_max_int(path: pathlib.Path) -> int | None:
    vals = read_sysfs_int_list(path)
    return max(vals) if vals else None


def read_sysfs_sum_int(path: pathlib.Path) -> int | None:
    vals = read_sysfs_int_list(path)
    return sum(vals) if vals else None


def parse_uevent(path: pathlib.Path) -> dict[str, str]:
    """Parse KEY=VALUE lines from a Linux sysfs `uevent` file."""
    out: dict[str, str] = {}
    raw = read_sysfs_text(path)
    if not raw:
        return out
    for line in raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def read_driver_name(
    sysfs_dir: pathlib.Path | None,
    *,
    check_uevent: bool = True,
) -> str | None:
    """Return kernel driver name from `<sysfs_dir>/driver` symlink (or `uevent` DRIVER=)."""
    if sysfs_dir is None:
        return None
    drv_link = sysfs_dir / "driver"
    try:
        if drv_link.is_symlink():
            if drv_link.exists():
                name = drv_link.resolve().name
                if name:
                    return name
            target = os.readlink(drv_link)
            base = os.path.basename(target.rstrip("/\\"))
            if base:
                return base
        elif check_uevent and drv_link.is_dir():
            name = drv_link.resolve().name
            if name:
                return name
    except OSError:
        pass
    if not check_uevent:
        return None
    drv = parse_uevent(sysfs_dir / "uevent").get("DRIVER")
    return drv if drv else None


def read_of_compatible(sysfs_dir: pathlib.Path | None) -> list[str]:
    """Read Device Tree compatible strings from `of_node/compatible` and `uevent`."""
    if sysfs_dir is None:
        return []
    out: list[str] = []
    comp_file = sysfs_dir / "of_node" / "compatible"
    try:
        raw_bytes = comp_file.read_bytes()
        if raw_bytes:
            for chunk in raw_bytes.split(b"\x00"):
                s = chunk.decode("utf-8", errors="replace").strip()
                if s and s not in out:
                    out.append(s)
    except (OSError, TypeError, AttributeError):
        pass
    uevent = parse_uevent(sysfs_dir / "uevent")
    for k, v in sorted(uevent.items()):
        if k.startswith("OF_COMPATIBLE_") and k != "OF_COMPATIBLE_N" and v and v not in out:
            out.append(v)
    return out


def read_dt_compatibles(root: pathlib.Path = DEFAULT_ROOT) -> list[str]:
    """Read lowercase top-level Device Tree compatibles under `root`."""
    for rel in (
        pathlib.Path("proc") / "device-tree" / "compatible",
        pathlib.Path("sys") / "firmware" / "devicetree" / "base" / "compatible",
    ):
        p = root / rel
        try:
            if p.is_file():
                raw = p.read_bytes()
                if raw:
                    return [s.decode("ascii", errors="ignore").strip().lower() for s in raw.split(b"\x00") if s]
        except (OSError, TypeError, AttributeError):
            continue
    return []


def read_loaded_modules(
    proc_modules: pathlib.Path = pathlib.Path("/proc/modules"),
    *,
    normalize: bool = False,
) -> set[str]:
    """Return loaded kernel module names from `/proc/modules`."""
    raw = read_sysfs_text(proc_modules)
    if not raw:
        return set()
    mods: set[str] = set()
    for line in raw.splitlines():
        parts = line.split()
        if parts:
            name = parts[0].strip()
            if normalize:
                name = name.lower().replace("-", "_")
            if name:
                mods.add(name)
    return mods


def freq_hz_to_mhz(v: int | None, *, hz_threshold: int = 1_000_000) -> float | None:
    """Normalize Linux devfreq frequency (Hz, with kHz fallback) to MHz."""
    if v is None:
        return None
    if v == 0:
        return 0.0
    if v >= hz_threshold:
        return round(v / 1_000_000.0, 1)
    if v > 10_000:
        return round(v / 1_000.0, 1)
    return float(v)


def normalize_freq_mhz_int(raw: str | None) -> int | None:
    """Normalize a devfreq frequency string (Hz or kHz) into a rounded integer MHz value."""
    if not raw:
        return None
    try:
        val = int(raw.split()[0], 10)
    except ValueError:
        return None
    if val < 0:
        return None
    if val >= 10_000_000:
        return (val + 500_000) // 1_000_000
    if val > 10_000:
        return (val + 500) // 1_000
    return val


def find_thermal_zone(
    zone_types: Sequence[str],
    *,
    sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
    round_digits: int = 1,
    include_path: bool = True,
) -> dict[str, Any] | None:
    """Locate the first thermal zone matching `zone_types` in priority order (case-insensitive)."""
    thermal_root = sysfs_root / "class" / "thermal"
    if not thermal_root.is_dir():
        return None
    try:
        zones = sorted(thermal_root.glob("thermal_zone*"), key=lambda p: p.name)
    except OSError:
        return None
    entries: list[tuple[pathlib.Path, str]] = []
    for zdir in zones:
        ztype = read_sysfs_text(zdir / "type")
        if ztype:
            entries.append((zdir, ztype))
    for target in zone_types:
        target_lc = target.lower()
        for zdir, ztype in entries:
            if ztype.lower() == target_lc:
                temp_mc = read_sysfs_int(zdir / "temp")
                temp_c = round(temp_mc / 1000.0, round_digits) if temp_mc is not None else None
                res: dict[str, Any] = {
                    "zone": zdir.name,
                    "type": ztype,
                    "temp_c": temp_c,
                }
                if include_path:
                    res["path"] = str(zdir)
                    res["temp_mc"] = temp_mc
                return res
    return None


def parse_capability_bitmap(text: str | None, *, word_bits: int = BITS_PER_LONG) -> int | None:
    """Parse a Linux sysfs input capability hex bitmap into an integer bitmask."""
    if text is None:
        return None
    tokens = text.strip().split()
    if not tokens:
        return 0
    mask = 0
    for tok in tokens:
        try:
            word = int(tok, 16)
        except ValueError:
            return None
        mask = (mask << word_bits) | word
    return mask


def trailing_int_sort_key(path: pathlib.Path) -> tuple[int, str]:
    """Sort sysfs/dev paths numerically by trailing integer suffix (e.g. event2 < event10)."""
    m = _TRAILING_NUM_RE.search(path.name)
    return (int(m.group(1)) if m else 1_000_000, path.name)


# ---------------------------------------------------------------------------
# Device identity & config file parsers
# ---------------------------------------------------------------------------


def parse_device_conf(path: pathlib.Path = DEFAULT_DEVICE_CONF) -> dict[str, str]:
    """Parse KEY=VALUE pairs from `/etc/headless-phone/device.conf` (+ `device` fallback)."""
    info: dict[str, str] = {}
    text = read_sysfs_text(path)
    if text:
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip().strip('"').strip("'")
    if "DEVICE_CODENAME" not in info and "DEVICE" not in info:
        dev_name = read_sysfs_text(path.parent / "device")
        if dev_name:
            info["DEVICE_CODENAME"] = dev_name
    return info


def parse_bootconfig(path: pathlib.Path = DEFAULT_BOOTCONFIG) -> dict[str, str]:
    """Parse `key = "value"` pairs from `/proc/bootconfig`."""
    props: dict[str, str] = {}
    text = read_sysfs_text(path)
    if not text:
        return props
    for line in text.splitlines():
        m = _BOOTCONFIG_LINE_RE.match(line)
        if m:
            props[m.group(1)] = m.group(2).strip()
    return props


def parse_build_prop(path: pathlib.Path = DEFAULT_VENDOR_BUILD_PROP) -> dict[str, str]:
    """Parse `key=value` pairs from Android `/vendor/build.prop`."""
    props: dict[str, str] = {}
    text = read_sysfs_text(path)
    if not text:
        return props
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def _first_known(*values: str | None) -> str | None:
    for val in values:
        if val is not None:
            s = val.strip()
            if s and s.lower() != "unknown":
                return s
    return None


def detect_device_identity(
    *,
    backend: str | None = None,
    device_conf_path: pathlib.Path = DEFAULT_DEVICE_CONF,
    bootconfig_path: pathlib.Path = DEFAULT_BOOTCONFIG,
    vendor_prop_path: pathlib.Path = DEFAULT_VENDOR_BUILD_PROP,
) -> dict[str, str | None]:
    """Detect platform/device/SoC from `device.conf`, `/proc/bootconfig`, and `/vendor/build.prop`."""
    dc = parse_device_conf(device_conf_path)
    bc = parse_bootconfig(bootconfig_path)
    vp = parse_build_prop(vendor_prop_path)

    platform = _first_known(
        dc.get("DEVICE_SOC"),
        bc.get("androidboot.hardware.platform"),
        vp.get("ro.board.platform"),
    )
    device = _first_known(
        dc.get("DEVICE_CODENAME"),
        dc.get("DEVICE"),
        bc.get("androidboot.hardware"),
        bc.get("androidboot.product.vendor.device"),
        vp.get("ro.product.vendor.device"),
        vp.get("ro.product.device"),
        vp.get("ro.hardware"),
    )
    soc = _first_known(
        dc.get("DEVICE_SOC"),
        vp.get("ro.board.platform"),
        bc.get("androidboot.hardware.platform"),
    )

    if backend == "abrolhos":
        platform = platform or "gs101"
        device = device or "raven"
        soc = soc or "gs101"

    return {
        "platform": platform,
        "device": device,
        "soc": soc,
    }


# ---------------------------------------------------------------------------
# POSIX file locking, SIGTERM guard, /proc starttime, atomic file writes
# ---------------------------------------------------------------------------


def release_file_lock(fd: int | None) -> None:
    """Release an advisory flock and close its file descriptor."""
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


def release_file_locks(fds: Sequence[int]) -> None:
    for fd in reversed(fds):
        release_file_lock(fd)


def acquire_file_lock(
    lock_path: pathlib.Path,
    *,
    blocking: bool = True,
    inheritable: bool = False,
    mode: int = 0o600,
    busy_msg: str | None = None,
    verify_trusted: Callable[..., pathlib.Path] | None = None,
    check_stat: Callable[..., None] | None = None,
) -> int:
    """Open and lock a non-symlink regular lock file using O_NOFOLLOW|O_CLOEXEC + fstat + flock."""
    if verify_trusted is not None:
        lock_path = verify_trusted(lock_path, expect_dir=False, allow_missing_leaf=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(lock_path), flags, mode)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"refusing non-regular lock file {lock_path}")
        if check_stat is not None:
            check_stat(st, lock_path)
        if fcntl is not None:
            lock_op = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, lock_op)
            except BlockingIOError as exc:
                if busy_msg is not None:
                    raise RuntimeError(busy_msg) from exc
                raise
        if inheritable:
            os.set_inheritable(fd, True)
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def file_lock(
    lock_path: pathlib.Path,
    *,
    blocking: bool = True,
    mode: int = 0o600,
    busy_msg: str | None = None,
    raise_on_busy: bool = True,
    verify_trusted: Callable[..., pathlib.Path] | None = None,
    check_stat: Callable[..., None] | None = None,
) -> Iterator[bool]:
    """Context manager acquiring an exclusive flock on a verified non-symlink regular file."""
    if fcntl is None and raise_on_busy and blocking:
        yield True
        return
    try:
        fd = acquire_file_lock(
            lock_path,
            blocking=blocking,
            inheritable=False,
            mode=mode,
            busy_msg=busy_msg if raise_on_busy else None,
            verify_trusted=verify_trusted,
            check_stat=check_stat,
        )
    except BlockingIOError:
        if raise_on_busy:
            raise
        yield False
        return
    try:
        yield True
    finally:
        release_file_lock(fd)


@contextlib.contextmanager
def sigterm_as_interrupt() -> Iterator[None]:
    """Convert SIGTERM to KeyboardInterrupt so finally-block hardware teardown runs cleanly."""
    if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    prev = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev)


def read_proc_starttime(pid: int, proc_root: pathlib.Path = pathlib.Path("/proc")) -> int | None:
    """Return kernel process starttime ticks (field 22 of `/proc/<pid>/stat`) for PID-reuse checks."""
    if pid <= 0:
        return None
    try:
        stat_txt = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = stat_txt.rfind(")")
    if rparen < 0:
        return None
    fields = stat_txt[rparen + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def atomic_write_bytes(
    path: pathlib.Path,
    data: bytes,
    *,
    mode: int = 0o600,
    tmp_prefix: str | None = None,
) -> None:
    """Atomically write bytes via O_CREAT|O_EXCL|O_NOFOLLOW temp file + short-write loop + os.replace."""
    prefix = tmp_prefix if tmp_prefix is not None else f".{path.name}"
    tmp_path = path.parent / f"{prefix}.{os.getpid()}.{time.time_ns()}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(tmp_path), flags, mode)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(data):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError(f"short write to {path}")
                written += n
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Edge TPU device discovery (shared by tpu-ctl and lm-ctl)
# ---------------------------------------------------------------------------


def classify_tpu_backend(
    *,
    driver: str | None = None,
    sysfs_path: pathlib.Path | None = None,
    iface_name: str | None = None,
    dev_path: pathlib.Path | None = None,
) -> str:
    tokens: list[str] = []
    if driver:
        tokens.append(driver.lower())
    if sysfs_path is not None:
        tokens.append(sysfs_path.name.lower())
        uevent = parse_uevent(sysfs_path / "uevent")
        for key in ("DRIVER", "OF_COMPATIBLE_0", "OF_COMPATIBLE_1", "MODALIAS"):
            if key in uevent:
                tokens.append(uevent[key].lower())
    if iface_name:
        tokens.append(iface_name.lower())
    if dev_path is not None:
        tokens.append(dev_path.name.lower())

    for tok in tokens:
        if "buenos" in tok:
            return "buenos"
    for tok in tokens:
        if "abrolhos" in tok:
            return "abrolhos"
    for tok in tokens:
        if "janeiro" in tok:
            return "janeiro"
    for tok in tokens:
        if "rio" in tok:
            return "rio"
    for tok in (iface_name or "", dev_path.name if dev_path is not None else ""):
        if tok.lower() == "edgetpu-soc":
            return "buenos"
    return driver.lower() if driver else "none"


def discover_tpu_device(
    *,
    sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
    dev_root: pathlib.Path = DEFAULT_DEV_ROOT,
    sysfs_dir: pathlib.Path | None = None,
    dev_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Dynamically discover Edge TPU backend, sysfs path, class path, and char device node."""
    if sysfs_dir is not None or dev_path is not None:
        sysfs_present = bool(sysfs_dir is not None and sysfs_dir.is_dir())
        dev_present = bool(dev_path is not None and dev_path.exists())
        driver = read_driver_name(sysfs_dir) if sysfs_present else None
        if sysfs_present or dev_present:
            backend = classify_tpu_backend(driver=driver, sysfs_path=sysfs_dir, dev_path=dev_path)
            if backend == "none":
                backend = "abrolhos"
            driver = driver or backend
        else:
            backend = "none"
            driver = None
        return {
            "backend": backend,
            "driver": driver,
            "sysfs_path": sysfs_dir if sysfs_present else None,
            "class_path": None,
            "devnode": dev_path,
            "device_present": dev_present,
        }

    # 1. /sys/class/edgetpu/*
    class_root = sysfs_root / "class" / "edgetpu"
    if class_root.is_dir():
        class_candidates: list[dict[str, Any]] = []
        try:
            entries = sorted(class_root.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if not (entry.is_dir() or entry.is_symlink()):
                continue
            iface_name = entry.name
            uevent = parse_uevent(entry / "uevent")
            devname = uevent.get("DEVNAME") or iface_name
            cand_dev = dev_root / devname
            dev_link = entry / "device"
            resolved_sysfs: pathlib.Path | None = None
            try:
                if dev_link.exists():
                    resolved_sysfs = dev_link.resolve()
                elif entry.is_dir():
                    resolved_sysfs = entry.resolve()
            except OSError:
                resolved_sysfs = dev_link if dev_link.is_dir() else (entry if entry.is_dir() else None)
            driver = read_driver_name(resolved_sysfs)
            backend = classify_tpu_backend(
                driver=driver,
                sysfs_path=resolved_sysfs,
                iface_name=iface_name,
                dev_path=cand_dev,
            )
            class_candidates.append(
                {
                    "backend": backend,
                    "driver": driver or (backend if backend != "none" else None),
                    "sysfs_path": resolved_sysfs,
                    "class_path": entry,
                    "devnode": cand_dev,
                    "device_present": cand_dev.exists(),
                }
            )
        if class_candidates:
            def _class_priority(cand: dict[str, Any]) -> tuple[int, int, str]:
                present_rank = 0 if cand["device_present"] else 1
                dev_name = cand["devnode"].name.lower() if cand["devnode"] is not None else ""
                if dev_name == "edgetpu-soc":
                    name_rank = 0
                elif dev_name in ("abrolhos", "buenos", "janeiro", "rio"):
                    name_rank = 1
                elif "limited" in dev_name:
                    name_rank = 3
                else:
                    name_rank = 2
                return (present_rank, name_rank, dev_name)

            class_candidates.sort(key=_class_priority)
            return class_candidates[0]

    plat_root = sysfs_root / "devices" / "platform"

    # 2. Tensor G5 Buenos / Rio / Janeiro
    buenos_plat: pathlib.Path | None = None
    if plat_root.is_dir():
        for suffix in (".buenos", ".rio", ".janeiro"):
            for cand in sorted(plat_root.glob(f"*{suffix}"), key=lambda p: p.name):
                if cand.is_dir():
                    buenos_plat = cand
                    break
            if buenos_plat is not None:
                break
    edgetpu_soc_dev = dev_root / "edgetpu-soc"
    buenos_dev = dev_root / "buenos"
    if buenos_plat is not None or edgetpu_soc_dev.exists() or buenos_dev.exists():
        chosen_dev = edgetpu_soc_dev if edgetpu_soc_dev.exists() else (buenos_dev if buenos_dev.exists() else edgetpu_soc_dev)
        driver = read_driver_name(buenos_plat) or "buenos"
        backend = classify_tpu_backend(driver=driver, sysfs_path=buenos_plat, dev_path=chosen_dev)
        return {
            "backend": backend if backend != "none" else "buenos",
            "driver": driver,
            "sysfs_path": buenos_plat,
            "class_path": None,
            "devnode": chosen_dev,
            "device_present": chosen_dev.exists(),
        }

    # 3. GS101 Abrolhos
    abrolhos_plat: pathlib.Path | None = None
    default_abrolhos = plat_root / "1ce00000.abrolhos"
    if default_abrolhos.is_dir():
        abrolhos_plat = default_abrolhos
    elif plat_root.is_dir():
        for cand in sorted(plat_root.glob("*.abrolhos"), key=lambda p: p.name):
            if cand.is_dir():
                abrolhos_plat = cand
                break
    abrolhos_dev = dev_root / "abrolhos"
    if abrolhos_plat is not None or abrolhos_dev.exists():
        driver = read_driver_name(abrolhos_plat) or "abrolhos"
        return {
            "backend": "abrolhos",
            "driver": driver,
            "sysfs_path": abrolhos_plat,
            "class_path": None,
            "devnode": abrolhos_dev,
            "device_present": abrolhos_dev.exists(),
        }

    return {
        "backend": "none",
        "driver": None,
        "sysfs_path": None,
        "class_path": None,
        "devnode": None,
        "device_present": False,
    }


# ---------------------------------------------------------------------------
# Google LWIS kernel ioctl protocol (shared by flashlight and tof-range)
# ---------------------------------------------------------------------------

LWIS_CMD_PACKET = 0xC0104C64
LWIS_CMD_ID_GET_DEVICE_INFO = 0x10000
LWIS_CMD_ID_DEVICE_ENABLE = 0x10100
LWIS_CMD_ID_DEVICE_DISABLE = 0x10200
LWIS_CMD_ID_REG_IO = 0x30000

LWIS_IO_ENTRY_READ = 0
LWIS_IO_ENTRY_WRITE = 2
LWIS_IO_ENTRY_SIZE = 40


def is_lwis_loaded(lwis_sysfs: pathlib.Path | None = None) -> bool:
    """Return True if the Google LWIS driver sysfs entry (`/sys/module/lwis`) is present."""
    sysfs = DEFAULT_LWIS_SYSFS if lwis_sysfs is None else lwis_sysfs
    return sysfs.is_dir()


def lwis_ioctl_packet(fd: int, buf: bytearray, *, ioctl_fn: Any = None) -> int:
    """Submit a packed Google LWIS command packet and check `ret_code == 0`."""
    if ioctl_fn is None:
        if fcntl is None:
            raise RuntimeError("fcntl is unavailable on this platform")
        ioctl_fn = fcntl.ioctl
    ioctl_fn(fd, LWIS_CMD_PACKET, buf, True)
    _cmd_id, ret_code, _next = struct.unpack_from("<IiQ", buf, 0)
    if ret_code != 0:
        raise OSError(f"LWIS command failed with ret_code={ret_code}")
    return ret_code


def lwis_reg_io(
    fd: int,
    ops: list[tuple[int, int, int]],
    *,
    bid: int = 0,
    ioctl_fn: Any = None,
) -> list[tuple[int, int]]:
    """Execute batched `(op_type, offset, val)` LWIS register I/O operations."""
    arr = bytearray()
    for op_type, offset, val in ops:
        arr += struct.pack("<iiQQ16x", op_type, bid, offset, val)
    c_arr = (ctypes.c_ubyte * len(arr)).from_buffer(arr)
    cmd = bytearray(
        struct.pack("<IiQIQ", LWIS_CMD_ID_REG_IO, 0, 0, len(ops), ctypes.addressof(c_arr))
    )
    lwis_ioctl_packet(fd, cmd, ioctl_fn=ioctl_fn)
    results: list[tuple[int, int]] = []
    for idx in range(len(ops)):
        _t, _b, offset, val = struct.unpack_from("<iiQQ", arr, idx * LWIS_IO_ENTRY_SIZE)
        results.append((offset, val))
    return results


# ---------------------------------------------------------------------------
# Linux Generic Netlink framing (shared by nfc-ctl and uwb-ctl)
# ---------------------------------------------------------------------------

NETLINK_GENERIC = 16
GENL_ID_CTRL = 16
NLMSG_ERROR = 2
NLM_F_REQUEST = 0x0001
CTRL_CMD_GETFAMILY = 3
CTRL_ATTR_FAMILY_ID = 1
CTRL_ATTR_FAMILY_NAME = 2
CTRL_ATTR_MCAST_GROUPS = 7
CTRL_ATTR_MCAST_GRP_NAME = 1
CTRL_ATTR_MCAST_GRP_ID = 2


def nla_pack(attr_type: int, payload: bytes) -> bytes:
    """Pack a single 4-byte-aligned Netlink attribute (`struct nlattr`)."""
    nla_len = 4 + len(payload)
    pad = (4 - (nla_len % 4)) % 4
    return struct.pack("=HH", nla_len, attr_type) + payload + (b"\x00" * pad)


def nla_pack_u32(attr_type: int, value: int) -> bytes:
    return nla_pack(attr_type, struct.pack("=I", value))


def nla_pack_str(attr_type: int, text: str) -> bytes:
    return nla_pack(attr_type, text.encode("utf-8") + b"\x00")


def nla_parse_list(data: bytes) -> list[tuple[int, bytes]]:
    """Decode sequential Netlink attributes into `(attr_type, payload)` pairs."""
    out: list[tuple[int, bytes]] = []
    off = 0
    n = len(data)
    while off + 4 <= n:
        nla_len, nla_type = struct.unpack_from("=HH", data, off)
        if nla_len < 4 or off + nla_len > n:
            break
        out.append((nla_type & 0x3FFF, data[off + 4 : off + nla_len]))
        off += (nla_len + 3) & ~3
    return out


def nla_parse(data: bytes) -> dict[int, bytes]:
    return dict(nla_parse_list(data))


def build_genl_msg(
    msg_type: int,
    flags: int,
    seq: int,
    cmd: int,
    *,
    version: int = 1,
    attrs: bytes = b"",
    pid: int = 0,
) -> bytes:
    """Build a complete `nlmsghdr + genlmsghdr + nlattrs` packet."""
    genl_hdr = struct.pack("=BBH", cmd, version, 0)
    total_len = 16 + len(genl_hdr) + len(attrs)
    nl_hdr = struct.pack("=IHHII", total_len, msg_type, flags, seq, pid)
    return nl_hdr + genl_hdr + attrs


def iter_nlmsgs(buf: bytes) -> Iterator[tuple[int, int, int, int, bytes]]:
    """Yield `(nlmsg_type, flags, seq, pid, payload)` for each netlink message in `buf`."""
    off = 0
    n = len(buf)
    while off + 16 <= n:
        nlmsg_len, nlmsg_type, flags, seq, pid = struct.unpack_from("=IHHII", buf, off)
        if nlmsg_len < 16 or off + nlmsg_len > n:
            break
        yield nlmsg_type, flags, seq, pid, buf[off + 16 : off + nlmsg_len]
        off += (nlmsg_len + 3) & ~3


def parse_genl_family_reply(attrs: dict[int, bytes]) -> tuple[int, dict[str, int]]:
    """Extract `(family_id, {mcast_group_name: group_id})` from `CTRL_CMD_GETFAMILY` attrs."""
    if CTRL_ATTR_FAMILY_ID not in attrs or len(attrs[CTRL_ATTR_FAMILY_ID]) < 2:
        raise RuntimeError("CTRL_CMD_GETFAMILY response missing CTRL_ATTR_FAMILY_ID")
    family_id = struct.unpack_from("=H", attrs[CTRL_ATTR_FAMILY_ID], 0)[0]
    mcast_groups: dict[str, int] = {}
    if CTRL_ATTR_MCAST_GROUPS in attrs:
        for _idx, grp_blob in nla_parse_list(attrs[CTRL_ATTR_MCAST_GROUPS]):
            grp = nla_parse(grp_blob)
            if (
                CTRL_ATTR_MCAST_GRP_NAME in grp
                and CTRL_ATTR_MCAST_GRP_ID in grp
                and len(grp[CTRL_ATTR_MCAST_GRP_ID]) >= 4
            ):
                gname = grp[CTRL_ATTR_MCAST_GRP_NAME].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                gid = struct.unpack_from("=I", grp[CTRL_ATTR_MCAST_GRP_ID], 0)[0]
                mcast_groups[gname] = gid
    return family_id, mcast_groups


def resolve_genl_family_id(family_name: str, *, timeout_s: float = 1.0) -> int | None:
    """Resolve a Linux Generic Netlink family ID by name, returning None on error/absence."""
    if not hasattr(socket, "AF_NETLINK"):
        return None
    try:
        with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_GENERIC) as sock:
            sock.settimeout(timeout_s)
            sock.bind((0, 0))
            msg = build_genl_msg(
                GENL_ID_CTRL,
                NLM_F_REQUEST,
                1,
                CTRL_CMD_GETFAMILY,
                attrs=nla_pack_str(CTRL_ATTR_FAMILY_NAME, family_name),
            )
            sock.send(msg)
            resp = sock.recv(4096)
            for nlmsg_type, _flags, _seq, _pid, payload in iter_nlmsgs(resp):
                if nlmsg_type == NLMSG_ERROR or len(payload) < 4:
                    return None
                attrs = nla_parse(payload[4:])
                if CTRL_ATTR_FAMILY_ID in attrs and len(attrs[CTRL_ATTR_FAMILY_ID]) >= 2:
                    return int(struct.unpack_from("=H", attrs[CTRL_ATTR_FAMILY_ID], 0)[0])
            return None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Shared radio/bus discovery (used by hw-status + bt-ctl / nfc-ctl / gnss-ctl)
# ---------------------------------------------------------------------------

_TTY_NAME_RE = re.compile(r"^(tty(?:SAC|HS|AMA|S))(\d+)$")
_CMDLINE_CONSOLE_RE = re.compile(r"(?:^|\s)console=([A-Za-z0-9_-]+)")
_BT_HINT_RE = re.compile(
    r"(?:^|[^a-z0-9])(bluetooth|btbcm|nitrous|hci_uart|brcm|bcm43\d*|bt[-_]?uart)(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
_BT_DRIVER_NAMES = frozenset({"btbcm", "nitrous", "hci_uart"})
_GOOGLE_8250_DRIVERS = frozenset(
    {
        "goog-dw-apb-uart",
        "goog_dw_apb_uart",
        "google_8250_dw",
        "google-8250-dw",
        "google-8250",
        "google_8250",
        "dw-apb-uart",
    }
)
_GOOGLE_8250_COMPAT_TOKENS = (
    "goog,goog-dw-apb-uart",
    "goog-dw-apb-uart",
    "google_8250_dw",
    "google-8250",
    "google,8250",
)
_IGNORED_UART_DRIVERS = frozenset({"serial8250"})
_SYSFS_WALK_STOP_NAMES = frozenset({"platform", "devices", "sys", "bus", "class", ""})


def iter_tty_device_ancestors(tty_entry: pathlib.Path, max_parents: int = 3) -> list[pathlib.Path]:
    """Return `tty_entry/device` (resolved) and up to `max_parents` sysfs parent dirs."""
    dev = tty_entry / "device"
    try:
        if not dev.exists():
            return []
        tty_resolved = tty_entry.resolve()
        cur = dev.resolve()
    except OSError:
        return [dev]

    nodes: list[pathlib.Path] = []
    for step in range(max_parents + 1):
        nodes.append(cur)
        drv = (read_driver_name(cur) or "").lower()
        if drv in _IGNORED_UART_DRIVERS or drv in _GOOGLE_8250_DRIVERS or drv in _BT_DRIVER_NAMES:
            break
        if step >= max_parents:
            break
        parent = cur.parent
        if parent == cur or parent == tty_resolved or parent.name in _SYSFS_WALK_STOP_NAMES:
            break
        cur = parent
    return nodes


def _is_plain_serial8250(nodes: Sequence[pathlib.Path]) -> bool:
    return any((read_driver_name(node) or "").lower() in _IGNORED_UART_DRIVERS for node in nodes)


def active_console_ttys(
    tty_sysfs: pathlib.Path = DEFAULT_TTY_SYSFS,
    cmdline_path: pathlib.Path = DEFAULT_CMDLINE_PATH,
) -> set[str]:
    consoles: set[str] = set()
    active = read_sysfs_text(tty_sysfs / "console" / "active", replace_nul=True)
    if active:
        consoles.update(tok.strip() for tok in active.split() if tok.strip())
    cmdline = read_sysfs_text(cmdline_path, replace_nul=True)
    if cmdline:
        for m in _CMDLINE_CONSOLE_RE.finditer(cmdline):
            consoles.add(m.group(1))
    return consoles


def _text_matches_bt_hint(text: str | None) -> bool:
    return bool(text and _BT_HINT_RE.search(text))


def tty_has_bt_binding(tty_entry: pathlib.Path) -> bool:
    """Return True if `tty_entry` (or its Linux 6.18 serial-base ancestors/children) binds BT."""
    nodes = iter_tty_device_ancestors(tty_entry, max_parents=3)
    if not nodes or _is_plain_serial8250(nodes):
        return False

    skip_children = {"tty", "power", "subsystem", "driver", "of_node", "wakeup"}
    for dev in nodes:
        if (read_driver_name(dev) or "").lower() in _BT_DRIVER_NAMES:
            return True

        uevent = read_sysfs_text(dev / "uevent", replace_nul=True)
        if uevent:
            for line in uevent.splitlines():
                if line.startswith(("OF_NAME=", "OF_COMPATIBLE", "OF_FULLNAME=", "DRIVER=")):
                    if _text_matches_bt_hint(line.split("=", 1)[1]):
                        return True

        of_node = dev / "of_node"
        if of_node.is_dir():
            for attr in ("name", "label", "compatible"):
                if _text_matches_bt_hint(read_sysfs_text(of_node / attr, replace_nul=True)):
                    return True
            try:
                for sub in of_node.iterdir():
                    if not sub.is_dir():
                        continue
                    if _text_matches_bt_hint(sub.name) or _text_matches_bt_hint(
                        read_sysfs_text(sub / "compatible", replace_nul=True)
                    ):
                        return True
            except OSError:
                pass

        has_sysfs_identity = (
            (dev / "driver").is_symlink()
            or (dev / "driver").exists()
            or (dev / "uevent").is_file()
            or of_node.is_dir()
            or (dev / "subsystem").exists()
        )
        if not has_sysfs_identity:
            continue

        try:
            for child in dev.iterdir():
                cname = child.name
                if cname in skip_children or not child.is_dir():
                    continue
                if cname.startswith(("consumer:", "supplier:")):
                    for link_name in ("consumer", "supplier"):
                        peer = child / link_name
                        try:
                            if peer.exists() and (
                                (read_driver_name(peer) or "").lower() in _BT_DRIVER_NAMES
                                or _text_matches_bt_hint(peer.resolve().name)
                            ):
                                return True
                        except OSError:
                            continue
                    continue
                if (read_driver_name(child) or "").lower() in _BT_DRIVER_NAMES:
                    return True
                if _text_matches_bt_hint(cname):
                    return True
                if _text_matches_bt_hint(read_sysfs_text(child / "uevent", replace_nul=True)):
                    return True
                if _text_matches_bt_hint(read_sysfs_text(child / "of_node" / "compatible", replace_nul=True)):
                    return True
        except OSError:
            pass

    return False


def tty_is_google_8250_dw(tty_entry: pathlib.Path) -> bool:
    port_type = read_sysfs_text(tty_entry / "type", replace_nul=True)
    if port_type == "0":
        return False
    nodes = iter_tty_device_ancestors(tty_entry, max_parents=3)
    if not nodes or _is_plain_serial8250(nodes):
        return False
    for dev in nodes:
        if (read_driver_name(dev) or "").lower() in _GOOGLE_8250_DRIVERS:
            return True
        compat = read_sysfs_text(dev / "of_node" / "compatible", replace_nul=True) or ""
        uevent = read_sysfs_text(dev / "uevent", replace_nul=True) or ""
        combined = f"{compat} {uevent}".lower()
        if any(tok in combined for tok in _GOOGLE_8250_COMPAT_TOKENS):
            return True
    return False


def discover_bt_uart(
    tty_sysfs: pathlib.Path = DEFAULT_TTY_SYSFS,
    *,
    dev_dir: pathlib.Path = DEFAULT_DEV_ROOT,
    cmdline_path: pathlib.Path = DEFAULT_CMDLINE_PATH,
    require_dev_node: bool = True,
    prefer_gs101_first: bool = True,
) -> str | None:
    """Discover the Broadcom Bluetooth UART device path across Pixel 6-10."""
    gs101_uart = dev_dir / "ttySAC16"
    if prefer_gs101_first:
        try:
            if gs101_uart.exists():
                return str(gs101_uart)
        except OSError:
            pass

    chosen: pathlib.Path | None = None
    if tty_sysfs.is_dir():
        candidates: list[tuple[str, int, pathlib.Path]] = []
        try:
            for entry in tty_sysfs.iterdir():
                m = _TTY_NAME_RE.match(entry.name)
                if not m:
                    continue
                if require_dev_node:
                    dev_node = dev_dir / entry.name
                    try:
                        if not dev_node.exists():
                            continue
                    except OSError:
                        continue
                candidates.append((m.group(1), int(m.group(2)), entry))
        except OSError:
            candidates = []

        candidates.sort(key=lambda item: (item[0], item[1]))
        consoles = active_console_ttys(tty_sysfs=tty_sysfs, cmdline_path=cmdline_path)

        tier1: list[pathlib.Path] = []
        tier2: list[pathlib.Path] = []
        for _prefix, _num, entry in candidates:
            if tty_has_bt_binding(entry):
                tier1.append(entry)
            elif entry.name not in consoles and tty_is_google_8250_dw(entry):
                tier2.append(entry)
        chosen = tier1[0] if tier1 else (tier2[0] if tier2 else None)

    if chosen is not None:
        return str(dev_dir / chosen.name)
    if not prefer_gs101_first:
        try:
            if gs101_uart.exists():
                return str(gs101_uart)
        except OSError:
            pass
    return None


PIXEL4_ST54J_COMPATS = ("google,flame", "google,coral")
PIXEL4_ST54J_I2C_PARENT = "a84000.i2c"
PIXEL4_ST54J_PINCTRL = "3100000.pinctrl"
PIXEL4_ST54J_I2C_ADDR = 0x08
PIXEL4_ST54J_RESET_GPIO = 21
PIXEL4_ST54J_IRQ_GPIO = 47


def find_bus_dev_for_controller(
    bus_name: str,
    glob_pattern: str,
    controller_name: str,
    root: pathlib.Path = DEFAULT_ROOT,
) -> str | None:
    """Locate a `/dev/<entry>` device whose sysfs bus entry resolves under `controller_name`."""
    bus_sysfs = root / "sys" / "bus" / bus_name / "devices"
    if not bus_sysfs.is_dir():
        return None
    for entry in sorted(bus_sysfs.glob(glob_pattern), key=trailing_int_sort_key):
        try:
            resolved = str(entry.resolve())
        except OSError:
            resolved = str(entry)
        if controller_name in resolved:
            dev_node = root / "dev" / entry.name
            if dev_node.exists():
                return f"/dev/{entry.name}" if root == DEFAULT_ROOT else str(dev_node)
    return None


def find_st54j_i2c_device(
    root: pathlib.Path = DEFAULT_ROOT,
    *,
    codename: str | None = None,
) -> dict[str, Any] | None:
    """Detect Pixel 4 (`flame` / `coral`) ST54J NFC on mainline Linux `/dev/i2c-*` + GPIO cdev v2."""
    compats = read_dt_compatibles(root)
    codename_lc = (codename or "").strip().lower()
    if codename_lc not in ("flame", "coral") and not any(c in compats for c in PIXEL4_ST54J_COMPATS):
        return None
    i2c_dev = find_bus_dev_for_controller("i2c", "i2c-*", PIXEL4_ST54J_I2C_PARENT, root=root)
    gpiochip = find_bus_dev_for_controller("gpio", "gpiochip*", PIXEL4_ST54J_PINCTRL, root=root)
    if not i2c_dev or not gpiochip:
        return None
    return {
        "i2c_device": i2c_dev,
        "i2c_addr": PIXEL4_ST54J_I2C_ADDR,
        "gpiochip": gpiochip,
        "reset_gpio": PIXEL4_ST54J_RESET_GPIO,
        "irq_gpio": PIXEL4_ST54J_IRQ_GPIO,
    }


def find_mpss_remoteproc(sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT) -> pathlib.Path | None:
    """Locate a Qualcomm MPSS/modem remoteproc node under `/sys/class/remoteproc`."""
    rproc_dir = sysfs_root / "class" / "remoteproc"
    if not rproc_dir.is_dir():
        return None
    for rp in sorted(rproc_dir.glob("remoteproc*"), key=trailing_int_sort_key):
        name = (read_sysfs_text(rp / "name") or "").lower()
        if "mpss" in name or "modem" in name:
            return rp
        fw = (read_sysfs_text(rp / "firmware") or "").lower()
        if "modem" in fw or "mpss" in fw:
            return rp
        compat_path = rp / "device" / "of_node" / "compatible"
        try:
            if compat_path.is_file():
                raw_compat = compat_path.read_bytes()
                if raw_compat:
                    compat_raw = raw_compat.decode("ascii", errors="ignore").lower()
                    if "mpss" in compat_raw or "modem" in compat_raw:
                        return rp
        except (OSError, TypeError, AttributeError):
            pass
        label = (read_sysfs_text(rp / "device" / "of_node" / "label") or "").lower()
        if "mpss" in label or "modem" in label:
            return rp
    return None


def find_mpss_firmware_path(
    mpss_rp: pathlib.Path | None,
    root: pathlib.Path = DEFAULT_ROOT,
) -> pathlib.Path | None:
    """Resolve the staged firmware file referenced by `remoteproc/firmware` under `root`."""
    if mpss_rp is None:
        return None
    fw = read_sysfs_text(mpss_rp / "firmware")
    if not fw:
        return None
    rel = pathlib.PurePosixPath(fw)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        return None
    for cand in (
        root / "lib" / "firmware" / "updates" / rel,
        root / "lib" / "firmware" / rel,
        root / "usr" / "lib" / "firmware" / "updates" / rel,
        root / "usr" / "lib" / "firmware" / rel,
    ):
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def is_qcom_ipa_bound(sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT) -> bool:
    """Return True when the Linux `qcom_ipa` driver is bound to an IPA device."""
    drv_dir = sysfs_root / "bus" / "platform" / "drivers" / "ipa"
    if not drv_dir.is_dir():
        return False
    skip = {"bind", "unbind", "uevent", "module"}
    try:
        for entry in drv_dir.iterdir():
            if entry.name in skip:
                continue
            if entry.is_dir() or entry.is_symlink():
                return True
    except OSError:
        return False
    return False
