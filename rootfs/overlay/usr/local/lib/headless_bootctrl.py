#!/usr/bin/env python3
"""Shared Android A/B boot control module for headless-phone.

Supports inspecting, marking boot-successful, and switching the active A/B slot
across three hardware-verified/AOSP-standard backends:
  - `devinfo`: Google Tensor Pixel (gs101/gs201/zuma/lga, including Pixel 10
    Pro Fold `rango` 8 KiB `devinfo` v3.19) `devinfo` partition
    (`DEVINFO_MAGIC="DEVI"`, major version 3, minor >= 3, `devinfo_ab_slot_data_t`
    at offset 0x30/0x34; only the 128-byte fixed header at 0x00..0x7F is read
    and written, leaving trailing `DIFR`/`DIUS` TLV records at `>= 0x80` untouched).
  - `gpt-ab`: Qualcomm AOSP GPT partition-attribute A/B backend (`boot_a`/`boot_b`
    entries on the UFS/eMMC LUN GPT: bits 48..49 PRIORITY, bit 50 ACTIVE,
    bits 51..53 TRIES_REMAINING, bit 54 BOOT_SUCCESSFUL, bit 55 UNBOOTABLE).
  - `bcb`: Standard AOSP `misc` partition BCB (`struct bootloader_control` at
    offset 2048, magic `0x42414342` + CRC32).
  - `none`: Read-only / disabled.

All mutating operations enforce bootloader allowlist gating, `flock(LOCK_EX)`,
`O_DSYNC`, `os.fsync()`, and exact read-back verification.

License: AGPL-3.0-only
"""

from __future__ import annotations

import os
import pathlib
import re
import stat
import struct
import sys
import zlib
from collections.abc import Callable
from typing import Any

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running cross-platform unit tests
    fcntl = None  # type: ignore[assignment]

# AOSP misc BCB constants
BCB_OFFSET = 2048
BCB_SIZE = 32
BOOT_CTRL_MAGIC = 0x42414342
BOOT_CTRL_VERSION = 1
BCB_MAX_PRIORITY = 15

# Google Tensor GS101+ / Tensor G5 (lga/rango 8 KiB v3.19) devinfo constants
# (AOSP hardware/google/pixel DevInfo.h). Only the 128-byte fixed header at
# 0x00..0x7F is read/written so trailing DIFR/DIUS TLV records (>= 0x80) are untouched.
DEVINFO_SIZE = 128
DEVINFO_MAGIC = 0x49564544  # "DEVI" little-endian
DEVINFO_EXPECTED_MAJOR = 3
DEVINFO_MIN_MINOR = 3
DEVINFO_AB_OFFSET = 48  # 0x30: slots[0] = 48..51, slots[1] = 52..55
DEVINFO_FLAG_UNBOOTABLE = 1 << 0
DEVINFO_FLAG_SUCCESSFUL = 1 << 1
DEVINFO_FLAG_ACTIVE = 1 << 2
DEVINFO_FLAG_FASTBOOT_OK = 1 << 3

# Qualcomm AOSP GPT A/B attribute constants (hardware/qcom/bootctrl / gpt-utils)
GPT_HEADER_SIGNATURE = b"EFI PART"
GPT_MIN_HEADER_SIZE = 92
GPT_MIN_ENTRY_SIZE = 128
GPT_MAX_ENTRY_SIZE = 1024
GPT_MAX_ENTRIES = 4096
GPT_ATTR_OFFSET = 48
GPT_AB_FLAG_OFFSET = GPT_ATTR_OFFSET + 6  # Byte 54 of GPT entry (bits 48..55)
GPT_AB_PRIORITY_MASK = 0x03               # bits 48..49
GPT_AB_MAX_PRIORITY = 3
GPT_AB_FLAG_ACTIVE = 1 << 2               # bit 50 (0x04)
GPT_AB_TRIES_SHIFT = 3                    # bits 51..53
GPT_AB_TRIES_MASK = 0x07
GPT_AB_FLAG_SUCCESSFUL = 1 << 6           # bit 54 (0x40)
GPT_AB_FLAG_UNBOOTABLE = 1 << 7           # bit 55 (0x80)
BLKSSZGET = 0x1268                        # Linux ioctl: logical block (sector) size
BLKGETSIZE64 = 0x80081272                 # Linux ioctl: block device size in bytes

SUPPORTED_BACKENDS = ("devinfo", "gpt-ab", "bcb")

SLOT_SUFFIX_RE = re.compile(r'(?:^|\s)androidboot\.slot_suffix\s*=\s*"?([^"\s]+)"?(?=$|\s)')
BOOTLOADER_RE = re.compile(r'(?:^|\s)androidboot\.bootloader\s*=\s*"?([^"\s]+)"?(?=$|\s)')


def normalize_slot(slot: int | str) -> int:
    """Normalize slot identifier (0/1, 'a'/'b', '_a'/'_b') into integer 0 or 1."""
    if isinstance(slot, bool):
        raise ValueError(f"invalid slot identifier: {slot!r}")
    if isinstance(slot, int):
        if slot in (0, 1):
            return slot
        raise ValueError(f"invalid slot index: {slot!r} (expected 0 or 1)")
    s = str(slot).strip().lower()
    if s in ("0", "a", "_a"):
        return 0
    if s in ("1", "b", "_b"):
        return 1
    raise ValueError(f"invalid slot identifier: {slot!r} (expected a/b/_a/_b/0/1)")


def slot_to_name(slot: int) -> str:
    return "a" if normalize_slot(slot) == 0 else "b"


def slot_to_suffix(slot: int) -> str:
    return "_a" if normalize_slot(slot) == 0 else "_b"


def other_slot(slot: int) -> int:
    return 1 - normalize_slot(slot)


def _open_flags(*, writable: bool) -> int:
    base = (os.O_RDWR | getattr(os, "O_DSYNC", 0)) if writable else os.O_RDONLY
    return base | getattr(os, "O_BINARY", 0)


def _lock_fd(fd: int, *, shared: bool) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


def _read_exact_at(fd: int, offset: int, size: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        piece = os.read(fd, remaining)
        if not piece:
            break
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def _write_all_at(fd: int, offset: int, data: bytes) -> int:
    os.lseek(fd, offset, os.SEEK_SET)
    view = memoryview(data)
    written_total = 0
    while written_total < len(data):
        n = os.write(fd, view[written_total:])
        if n <= 0:
            break
        written_total += n
    return written_total


def get_block_device_size(fd: int) -> int:
    """Return size in bytes of an open block device or regular file."""
    st = os.fstat(fd)
    if fcntl is not None and stat.S_ISBLK(st.st_mode):
        try:
            buf = fcntl.ioctl(fd, BLKGETSIZE64, b"\x00" * 8)
            sz = struct.unpack("<Q", buf)[0]
            if sz > 0:
                return sz
        except OSError:
            pass
    return os.lseek(fd, 0, os.SEEK_END)


def parse_slot_suffix_text(text: str) -> set[str]:
    """Extract all androidboot.slot_suffix values from cmdline/bootconfig text."""
    return {m.group(1) for m in SLOT_SUFFIX_RE.finditer(text)}


def parse_bootloader_text(text: str) -> set[str]:
    """Extract all androidboot.bootloader values from cmdline/bootconfig text."""
    return {m.group(1) for m in BOOTLOADER_RE.finditer(text)}


def read_slot_suffix(
    sources: tuple[str, ...] = ("/proc/cmdline", "/proc/bootconfig"),
    *,
    log_prefix: str = "[headless-bootctrl]",
) -> str | None:
    """Read androidboot.slot_suffix and require exact `_a`/`_b` agreement across sources."""
    found: set[str] = set()
    for path_str in sources:
        p = pathlib.Path(path_str)
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        found.update(parse_slot_suffix_text(text))

    if not found:
        return None
    if len(found) > 1:
        print(f"{log_prefix} ERROR: conflicting slot_suffix values across sources: {sorted(found)}", file=sys.stderr)
        return None
    val = next(iter(found))
    if val not in ("_a", "_b"):
        print(f"{log_prefix} ERROR: invalid slot_suffix value: {val!r}", file=sys.stderr)
        return None
    return val


def read_bootloader_version(
    sources: tuple[str, ...] = ("/proc/cmdline", "/proc/bootconfig"),
    *,
    log_prefix: str = "[headless-bootctrl]",
) -> str | None:
    """Read androidboot.bootloader and require unambiguous agreement across sources."""
    found: set[str] = set()
    for path_str in sources:
        p = pathlib.Path(path_str)
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        found.update(parse_bootloader_text(text))

    if not found:
        return None
    if len(found) > 1:
        print(f"{log_prefix} ERROR: conflicting bootloader values across sources: {sorted(found)}", file=sys.stderr)
        return None
    return next(iter(found))


def slot_switch_allowed(value: str | bool | None) -> bool:
    """Parse BOOTCTRL_ALLOW_SLOT_SWITCH (defaults to True when unset/empty; fail-closed on unknown values)."""
    if value is None or value is True:
        return True
    if value is False:
        return False
    norm = str(value).strip().lower()
    if norm in ("", "1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    return False


def read_config(path: pathlib.Path = pathlib.Path("/etc/headless-phone/bootctrl.conf")) -> dict[str, str]:
    cfg: dict[str, str] = {
        "BOOTCTRL_BACKEND": "none",
        "BOOT_DEVICE": "",
        "BOOTCTRL_ALLOW_BOOTLOADERS": "",
        "BOOTCTRL_ALLOW_SLOT_SWITCH": "1",
    }
    if not path.is_file():
        return cfg
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def find_unique_part_block_device(
    partname: str,
    boot_device: str = "",
    *,
    sys_block: pathlib.Path = pathlib.Path("/sys/class/block"),
    dev_root: pathlib.Path = pathlib.Path("/dev"),
    log_prefix: str = "[headless-bootctrl]",
    quiet: bool = False,
) -> pathlib.Path | None:
    """Locate the unique internal block partition with GPT PARTNAME == partname."""
    matches: list[pathlib.Path] = []
    if sys_block.is_dir():
        for uev in sorted(sys_block.glob("*/uevent")):
            try:
                text = uev.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            kv = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            if kv.get("PARTNAME") != partname or "DEVNAME" not in kv:
                continue
            if boot_device:
                # Verify partition belongs to the expected internal storage controller (e.g. 14700000.ufs).
                try:
                    sys_real = str(uev.parent.resolve())
                except OSError:
                    continue
                if boot_device not in sys_real:
                    continue
            cand = dev_root / kv["DEVNAME"]
            if cand.exists():
                matches.append(cand)

    if len(matches) == 0:
        if not quiet:
            print(
                f"{log_prefix} ERROR: partition PARTNAME={partname}"
                f"{f' on {boot_device}' if boot_device else ''} not found",
                file=sys.stderr,
            )
        return None
    if len(matches) > 1:
        if not quiet:
            print(
                f"{log_prefix} ERROR: ambiguous PARTNAME={partname} matches: {[str(m) for m in matches]}",
                file=sys.stderr,
            )
        return None
    return matches[0]


def find_parent_disk_for_part(
    part_dev: pathlib.Path,
    *,
    sys_block: pathlib.Path = pathlib.Path("/sys/class/block"),
    dev_root: pathlib.Path = pathlib.Path("/dev"),
) -> pathlib.Path | None:
    """Resolve a partition device (e.g. /dev/sde14) to its whole-disk parent (/dev/sde)."""
    sys_part = sys_block / part_dev.name
    if not (sys_part / "partition").is_file():
        return None
    try:
        parent_name = sys_part.resolve().parent.name
    except OSError:
        return None
    parent_dev = dev_root / parent_name
    if not parent_dev.exists():
        return None
    return parent_dev


def check_bootloader_allowlist(
    allowlist_csv: str,
    bootloader: str | None,
    allow_unverified: bool = False,
) -> tuple[bool, str]:
    """Verify running androidboot.bootloader against configured allowlist before bootctrl write."""
    allowed = [item.strip() for item in allowlist_csv.split(",") if item.strip()]
    if allow_unverified:
        return True, f"bootloader allowlist bypassed (--allow-unverified-bootloader; running={bootloader or '<unknown>'})"
    if not allowed:
        return False, "BOOTCTRL_ALLOW_BOOTLOADERS is empty; refusing bootctrl write without verified bootloader allowlist"
    if not bootloader:
        return False, "androidboot.bootloader not found unambiguously in /proc/cmdline or /proc/bootconfig"
    if bootloader not in allowed:
        return False, f"running bootloader {bootloader!r} not in verified allowlist {allowed}"
    return True, f"bootloader {bootloader} verified against allowlist"


# ---------------------------------------------------------------------------
# Backend 1: Google Tensor GS101+ / Tensor G5 (lga/rango 8 KiB v3.19) devinfo
# ---------------------------------------------------------------------------


def parse_devinfo_bytes(raw: bytes) -> tuple[dict[str, Any] | None, str]:
    """Parse 128-byte fixed header of a GS101+ / Tensor G5 (v3.19) devinfo record."""
    if len(raw) < DEVINFO_SIZE:
        return None, f"short devinfo buffer ({len(raw)}/{DEVINFO_SIZE})"
    magic, ver_major, ver_minor = struct.unpack_from("<IHH", raw, 0)
    if magic != DEVINFO_MAGIC:
        return None, f"devinfo magic mismatch (0x{magic:08x} != 0x{DEVINFO_MAGIC:08x})"
    if ver_major != DEVINFO_EXPECTED_MAJOR or ver_minor < DEVINFO_MIN_MINOR:
        return None, (
            f"unsupported devinfo version {ver_major}.{ver_minor} "
            f"(require {DEVINFO_EXPECTED_MAJOR}.{DEVINFO_MIN_MINOR}+)"
        )

    slots: dict[str, dict[str, Any]] = {}
    active_slots: list[int] = []
    for idx in (0, 1):
        off = DEVINFO_AB_OFFSET + (idx * 4)
        retries = raw[off]
        sflags = raw[off + 1]
        is_active = bool(sflags & DEVINFO_FLAG_ACTIVE)
        if is_active:
            active_slots.append(idx)
        name = slot_to_name(idx)
        slots[name] = {
            "slot": idx,
            "name": name,
            "suffix": slot_to_suffix(idx),
            "active": is_active,
            "successful": bool(sflags & DEVINFO_FLAG_SUCCESSFUL),
            "unbootable": bool(sflags & DEVINFO_FLAG_UNBOOTABLE),
            "tries_remaining": int(retries),
            "priority": None,
            "fastboot_ok": bool(sflags & DEVINFO_FLAG_FASTBOOT_OK),
        }

    return (
        {
            "magic": magic,
            "version_major": ver_major,
            "version_minor": ver_minor,
            "version": f"v{ver_major}.{ver_minor}",
            "active_slots": active_slots,
            "active_slot": active_slots[0] if len(active_slots) == 1 else None,
            "slots": slots,
        },
        f"v{ver_major}.{ver_minor}",
    )


def validate_devinfo_bytes(raw: bytes, slot: int) -> tuple[bool, str]:
    """Validate GS101+ / Tensor G5 (lga/rango 8 KiB v3.19) devinfo header and slot invariants."""
    parsed, detail = parse_devinfo_bytes(raw)
    if parsed is None:
        return False, detail

    active_slots = parsed["active_slots"]
    if active_slots != [slot]:
        return False, f"devinfo active slots {active_slots} do not uniquely match booted slot {slot}"

    slot_flags = raw[DEVINFO_AB_OFFSET + (slot * 4) + 1]
    if slot_flags & DEVINFO_FLAG_UNBOOTABLE:
        return False, f"devinfo slot {slot} is marked unbootable"
    return True, detail


def inspect_devinfo_fd(fd: int, *, label: str = "<devinfo>") -> dict[str, Any]:
    raw = _read_exact_at(fd, 0, DEVINFO_SIZE)
    parsed, detail = parse_devinfo_bytes(raw)
    if parsed is None:
        return {
            "backend": "devinfo",
            "device": label,
            "valid": False,
            "error": detail,
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }
    active_slots = parsed["active_slots"]
    if len(active_slots) != 1:
        return {
            "backend": "devinfo",
            "device": label,
            "valid": False,
            "error": f"devinfo active slots {active_slots} are ambiguous (expected exactly 1)",
            "active_slot": None,
            "active_suffix": None,
            "slots": parsed["slots"],
            "meta": {"version": parsed["version"], "magic": f"0x{parsed['magic']:08x}"},
        }
    active_idx = active_slots[0]
    return {
        "backend": "devinfo",
        "device": label,
        "valid": True,
        "error": None,
        "active_slot": active_idx,
        "active_suffix": slot_to_suffix(active_idx),
        "slots": parsed["slots"],
        "meta": {"version": parsed["version"], "magic": f"0x{parsed['magic']:08x}"},
    }


def mark_devinfo_fd(
    fd: int,
    slot: int,
    inspect_only: bool,
    *,
    label: str = "<devinfo>",
    log_prefix: str = "[headless-boot-ok]",
) -> int:
    raw = bytearray(_read_exact_at(fd, 0, DEVINFO_SIZE))
    if len(raw) != DEVINFO_SIZE:
        print(f"{log_prefix} ERROR: short read from devinfo ({len(raw)}/{DEVINFO_SIZE})", file=sys.stderr)
        return 1

    magic, ver_major, ver_minor = struct.unpack_from("<IHH", raw, 0)
    print(f"{log_prefix} devinfo ({label}): magic=0x{magic:08x} version={ver_major}.{ver_minor}")
    for idx in (0, 1):
        off = DEVINFO_AB_OFFSET + (idx * 4)
        retries = raw[off]
        sflags = raw[off + 1]
        print(
            f"{log_prefix} devinfo slot {idx}: retry_count={retries} "
            f"unbootable={int(bool(sflags & DEVINFO_FLAG_UNBOOTABLE))} "
            f"successful={int(bool(sflags & DEVINFO_FLAG_SUCCESSFUL))} "
            f"active={int(bool(sflags & DEVINFO_FLAG_ACTIVE))} "
            f"fastboot_ok={int(bool(sflags & DEVINFO_FLAG_FASTBOOT_OK))}"
        )

    ok, detail = validate_devinfo_bytes(bytes(raw), slot)
    if not ok:
        print(f"{log_prefix} ERROR: {detail}", file=sys.stderr)
        return 1

    slot_off = DEVINFO_AB_OFFSET + (slot * 4)
    if inspect_only or (raw[slot_off + 1] & DEVINFO_FLAG_SUCCESSFUL):
        return 0

    raw[slot_off + 1] |= DEVINFO_FLAG_SUCCESSFUL
    written = _write_all_at(fd, 0, bytes(raw))
    if written != DEVINFO_SIZE:
        print(f"{log_prefix} ERROR: short write ({written}/{DEVINFO_SIZE})", file=sys.stderr)
        return 1
    os.fsync(fd)

    verify = _read_exact_at(fd, 0, DEVINFO_SIZE)
    if verify != bytes(raw):
        print(f"{log_prefix} ERROR: read-back verification mismatch after devinfo write", file=sys.stderr)
        return 1
    print(f"{log_prefix} marked devinfo slot {slot} successful=1 (verified)")
    return 0


def mark_devinfo(
    slot: int,
    boot_device: str,
    inspect_only: bool,
    *,
    log_prefix: str = "[headless-boot-ok]",
) -> int:
    devinfo = find_unique_part_block_device("devinfo", boot_device=boot_device, log_prefix=log_prefix)
    if devinfo is None:
        return 1

    fd = os.open(str(devinfo), _open_flags(writable=not inspect_only))
    try:
        st = os.fstat(fd)
        if not stat.S_ISBLK(st.st_mode):
            print(f"{log_prefix} ERROR: {devinfo} is not a block device", file=sys.stderr)
            return 1

        _lock_fd(fd, shared=inspect_only)
        return mark_devinfo_fd(fd, slot=slot, inspect_only=inspect_only, label=str(devinfo), log_prefix=log_prefix)
    finally:
        _unlock_fd(fd)
        os.close(fd)


def _sysfs_root_from_sys_block(sys_block: pathlib.Path) -> pathlib.Path:
    """Infer sysfs root (e.g. /sys) from sys_block (e.g. /sys/class/block)."""
    if sys_block.name == "block" and sys_block.parent.name == "class":
        return sys_block.parent.parent
    return pathlib.Path("/sys")


def _resolve_devinfo_boot_lun_paths(
    boot_device: str,
    *,
    sys_block: pathlib.Path = pathlib.Path("/sys/class/block"),
    boot_lun_path: pathlib.Path | None = None,
) -> tuple[pathlib.Path | None, pathlib.Path | None]:
    """Return (write_path, verify_path) for Pixel UFS bBootLunEn (`pixel/boot_lun_enabled`).

    Mirrors AOSP `hardware/google/pixel/bootctrl/BootControl.cpp`:
      1. `<sysfs>/devices/platform/<boot_device>/pixel/boot_lun_enabled`
      2. `<sysfs>/devices/platform/<boot_device>/attributes/boot_lun_enabled`
    """
    if boot_lun_path is not None:
        return boot_lun_path, boot_lun_path
    dev_name = (boot_device or "").strip()
    if not dev_name or "/" in dev_name or "\\" in dev_name or dev_name in (".", ".."):
        return None, None
    plat_dir = _sysfs_root_from_sys_block(sys_block) / "devices" / "platform" / dev_name
    pixel_path = plat_dir / "pixel" / "boot_lun_enabled"
    attr_path = plat_dir / "attributes" / "boot_lun_enabled"
    if pixel_path.is_file():
        return pixel_path, pixel_path
    if attr_path.is_file():
        return attr_path, attr_path
    return None, None


def _read_boot_lun_value(path: pathlib.Path) -> tuple[int | None, str | None]:
    """Read an integer UFS bBootLunEn value (e.g. '0x00000001' or '1') from sysfs."""
    try:
        raw_bytes = path.read_bytes()
        if not raw_bytes:
            return None, f"empty read from {path}"
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not text:
            return None, f"empty value in {path}"
        return int(text, 0), None
    except (OSError, TypeError, AttributeError, ValueError) as exc:
        return None, f"failed to read {path}: {exc}"


SLOT_SWITCH_UNCONFIRMED_MARKER = "WARNING:"


def slot_switch_state_unconfirmed(msg: str | None) -> bool:
    """Return True when a failed slot switch left on-disk durability or LUN/devinfo consistency unconfirmed."""
    return bool(msg and SLOT_SWITCH_UNCONFIRMED_MARKER in msg)


def _write_boot_lun_value(
    write_path: pathlib.Path,
    want_lun: int,
    *,
    verify_path: pathlib.Path | None = None,
) -> tuple[bool, str]:
    """Write UFS bBootLunEn (1=slot a, 2=slot b) to sysfs and read-back verify."""
    if want_lun not in (1, 2):
        return False, f"invalid UFS boot LUN {want_lun!r} (expected 1 or 2)"
    try:
        is_lun_file = write_path.is_file()
    except OSError as exc:
        return False, f"UFS boot_lun_enabled check failed for {write_path}: {exc}"
    if not is_lun_file:
        return False, f"UFS boot_lun_enabled node missing: {write_path}"
    payload = f"{want_lun}\n".encode("ascii")
    try:
        flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        lfd = os.open(str(write_path), flags)
        try:
            written = os.write(lfd, payload)
            if written != len(payload):
                return False, f"short write to {write_path} ({written}/{len(payload)})"
        finally:
            os.close(lfd)
    except OSError as exc:
        return False, f"write to {write_path} failed: {exc}"

    read_target = verify_path if verify_path is not None else write_path
    got_lun, read_err = _read_boot_lun_value(read_target)
    if read_err is not None:
        return False, f"read-back verification of {read_target} failed: {read_err}"
    if got_lun != want_lun:
        return False, f"read-back mismatch on {read_target}: expected {want_lun}, got {got_lun}"
    return True, f"boot_lun={want_lun}"


def set_active_slot_devinfo_fd(
    fd: int,
    target_slot: int,
    *,
    current_slot: int | None = None,
    tries: int = 3,
    allow_unconfirmed_current: bool = False,
    preserve_target_successful: bool = False,
    dry_run: bool = False,
    label: str = "<devinfo>",
    boot_lun_write_path: pathlib.Path | None = None,
    boot_lun_verify_path: pathlib.Path | None = None,
    require_boot_lun: bool = False,
    on_before_write: Callable[[], None] | None = None,
    write_outcome: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Switch active A/B slot on an open GS101+ / Tensor G5 devinfo fd without touching bytes >= 128.

    On Google Tensor hardware, BL1/BL2/ABL select the boot slot from UFS bBootLunEn
    (`pixel/boot_lun_enabled`: 1=slot a, 2=slot b) in addition to `devinfo`. When a
    UFS boot_lun_enabled sysfs node is configured/required, this validates the current
    Boot LUN against `devinfo` before mutating anything, writes and verifies `devinfo`
    first, then writes and read-back verifies `boot_lun_enabled`. On LUN failure it
    inspects the LUN, attempts compensating restoration, and only restores `devinfo`
    once the original Boot LUN is confirmed intact; otherwise it leaves `devinfo`
    un-reverted so callers observe the unconfirmed/divergent state and preserve
    staged modules and recovery journals.
    """
    if write_outcome is not None:
        write_outcome["state"] = "not_written"
    try:
        tgt = normalize_slot(target_slot)
    except ValueError as exc:
        return False, str(exc)
    if not isinstance(tries, int) or isinstance(tries, bool) or not (1 <= tries <= 7):
        return False, f"invalid tries={tries!r} (expected integer 1..7)"

    want_lun = tgt + 1  # UFS bBootLunEn: 1 = Boot LUN A (slot 0), 2 = Boot LUN B (slot 1)
    if require_boot_lun and boot_lun_write_path is None:
        return False, (
            f"UFS boot_lun_enabled sysfs node not found for devinfo ({label}) slot switch "
            "(required on Google Tensor ABL so bootloader switches Boot LUN A/B)"
        )
    read_target: pathlib.Path | None = None
    if boot_lun_write_path is not None:
        try:
            is_lun_file = boot_lun_write_path.is_file()
        except OSError as exc:
            return False, f"UFS boot_lun_enabled sysfs node check failed for {boot_lun_write_path}: {exc}"
        if not is_lun_file:
            return False, f"UFS boot_lun_enabled sysfs node missing: {boot_lun_write_path}"
        read_target = boot_lun_verify_path if boot_lun_verify_path is not None else boot_lun_write_path

    raw = bytearray(_read_exact_at(fd, 0, DEVINFO_SIZE))
    orig_raw = bytes(raw)
    parsed, detail = parse_devinfo_bytes(orig_raw)
    if parsed is None:
        return False, f"devinfo ({label}) validation failed: {detail}"

    active_slots = parsed["active_slots"]
    if len(active_slots) != 1:
        return False, f"devinfo ({label}) has ambiguous active slots {active_slots}"
    on_disk_active = active_slots[0]

    cur = normalize_slot(current_slot) if current_slot is not None else on_disk_active
    if tgt != cur:
        if on_disk_active != cur:
            return False, (
                f"devinfo ({label}) on-disk active slot {on_disk_active} does not match "
                f"current slot {cur}"
            )
        cur_state = parsed["slots"][slot_to_name(cur)]
        if cur_state["unbootable"]:
            return False, f"devinfo ({label}) current slot {cur} is marked unbootable"
        if not cur_state["successful"] and not allow_unconfirmed_current:
            return False, (
                f"devinfo ({label}) current slot {slot_to_name(cur)} is not marked successful=1 "
                f"(refusing slot switch without confirmed rollback slot)"
            )
    else:
        cur_state = parsed["slots"][slot_to_name(cur)]
        if cur_state["unbootable"] and not allow_unconfirmed_current:
            return False, f"devinfo ({label}) target slot {slot_to_name(tgt)} is marked unbootable"

    orig_lun: int | None = None
    if boot_lun_write_path is not None:
        assert read_target is not None
        orig_lun, orig_lun_err = _read_boot_lun_value(read_target)
        if orig_lun_err is not None:
            return False, (
                f"failed to read UFS boot_lun_enabled before devinfo ({label}) slot switch: {orig_lun_err}"
            )
        if orig_lun not in (1, 2):
            return False, (
                f"invalid UFS boot_lun_enabled value {orig_lun!r} at {read_target} (expected 1 or 2)"
            )
        expected_orig_lun = on_disk_active + 1
        if orig_lun != expected_orig_lun:
            return False, (
                f"UFS boot_lun_enabled={orig_lun} (slot {slot_to_name(orig_lun - 1)}) disagrees with "
                f"devinfo ({label}) active slot {slot_to_name(on_disk_active)} "
                f"(expected boot_lun={expected_orig_lun}); refusing slot switch"
            )

    tgt_state = parsed["slots"][slot_to_name(tgt)]
    keep_successful = bool(
        preserve_target_successful and tgt_state["successful"] and not tgt_state["unbootable"]
    )

    other = other_slot(tgt)
    off_other = DEVINFO_AB_OFFSET + (other * 4)
    off_tgt = DEVINFO_AB_OFFSET + (tgt * 4)

    raw[off_other + 1] &= ~DEVINFO_FLAG_ACTIVE
    if keep_successful:
        raw[off_tgt] = 0
        raw[off_tgt + 1] = (
            (raw[off_tgt + 1] & ~DEVINFO_FLAG_UNBOOTABLE)
            | DEVINFO_FLAG_ACTIVE
            | DEVINFO_FLAG_SUCCESSFUL
        )
        mode_note = "preserved successful=1, retry_count=0"
    else:
        raw[off_tgt] = tries & 0xFF
        raw[off_tgt + 1] = (
            (raw[off_tgt + 1] & ~(DEVINFO_FLAG_UNBOOTABLE | DEVINFO_FLAG_SUCCESSFUL))
            | DEVINFO_FLAG_ACTIVE
        )
        mode_note = f"tries={tries}"

    lun_suffix = f", boot_lun={want_lun}" if boot_lun_write_path is not None else ""
    if dry_run:
        return True, f"[dry-run] would set devinfo ({label}) active slot -> {slot_to_name(tgt)} ({mode_note}{lun_suffix})"

    if on_before_write is not None:
        on_before_write()
    if write_outcome is not None:
        write_outcome["state"] = "unconfirmed"

    devinfo_err: str | None = None
    try:
        written = _write_all_at(fd, 0, bytes(raw))
        if written != DEVINFO_SIZE:
            devinfo_err = f"short write to devinfo ({label}): {written}/{DEVINFO_SIZE}"
        else:
            os.fsync(fd)
            verify = _read_exact_at(fd, 0, DEVINFO_SIZE)
            if verify != bytes(raw):
                devinfo_err = f"read-back verification mismatch after devinfo write on {label}"
    except OSError as exc:
        devinfo_err = f"devinfo write/sync/verify failed on {label}: {exc}"

    if devinfo_err is not None:
        # The write may have reached disk even if fsync() or read-back failed.
        # While holding the exclusive lock, confirm the original Boot LUN (if any) is still
        # selected, then restore and read-back verify orig_raw so devinfo and UFS stay aligned.
        lun_ok_for_restore = True
        lun_note = ""
        if boot_lun_write_path is not None:
            assert read_target is not None and orig_lun in (1, 2)
            cur_lun, cur_lun_err = _read_boot_lun_value(read_target)
            if cur_lun_err is None and cur_lun == orig_lun:
                lun_note = f"; boot_lun confirmed unchanged at {orig_lun}"
            else:
                lun_ok_for_restore = False
                lun_note = (
                    f"; WARNING: boot_lun check after devinfo failure was "
                    f"{cur_lun_err or f'unexpected value {cur_lun!r}'} (skipped devinfo restore)"
                )
        if lun_ok_for_restore:
            restore_note = "devinfo restored"
            restore_verified = False
            try:
                rw = _write_all_at(fd, 0, orig_raw)
                os.fsync(fd)
                rv = _read_exact_at(fd, 0, DEVINFO_SIZE)
                if rw != DEVINFO_SIZE or rv != orig_raw:
                    restore_note = "WARNING: devinfo rollback verification failed"
                else:
                    restore_verified = True
            except OSError as exc:
                restore_note = f"WARNING: devinfo rollback write/sync failed: {exc}"
            if restore_verified and write_outcome is not None:
                write_outcome["state"] = "restored"
            return False, f"{devinfo_err}{lun_note}; {restore_note}"
        return False, f"{devinfo_err}{lun_note}"

    if boot_lun_write_path is not None:
        assert read_target is not None and orig_lun in (1, 2)
        lun_ok, lun_msg = _write_boot_lun_value(
            boot_lun_write_path,
            want_lun,
            verify_path=read_target,
        )
        if not lun_ok:
            # Inspect actual UFS Boot LUN state before deciding whether devinfo can be restored.
            # Never revert devinfo while boot_lun_enabled is unconfirmed or pointing at want_lun.
            post_lun, post_err = _read_boot_lun_value(read_target)
            if post_err is None and post_lun == orig_lun:
                lun_restored = True
                lun_state_note = f"boot_lun confirmed unchanged at {orig_lun}"
            else:
                rb_ok, rb_msg = _write_boot_lun_value(
                    boot_lun_write_path,
                    orig_lun,
                    verify_path=read_target,
                )
                if rb_ok:
                    lun_restored = True
                    lun_state_note = f"boot_lun restored to {orig_lun}"
                else:
                    lun_restored = False
                    lun_state_note = f"WARNING: boot_lun restore to {orig_lun} failed ({rb_msg})"

            if lun_restored:
                restore_note = "devinfo restored"
                restore_verified = False
                try:
                    rw = _write_all_at(fd, 0, orig_raw)
                    os.fsync(fd)
                    rv = _read_exact_at(fd, 0, DEVINFO_SIZE)
                    if rw != DEVINFO_SIZE or rv != orig_raw:
                        restore_note = "WARNING: devinfo rollback verification failed"
                    else:
                        restore_verified = True
                except OSError as exc:
                    restore_note = f"WARNING: devinfo rollback write/sync failed: {exc}"
                if restore_verified and write_outcome is not None:
                    write_outcome["state"] = "restored"
            else:
                restore_note = (
                    f"left devinfo on {slot_to_name(tgt)} because boot_lun state is unconfirmed/divergent"
                )
            return False, (
                f"failed to switch UFS boot LUN -> {want_lun} ({lun_msg}; {lun_state_note}; {restore_note})"
            )

    if write_outcome is not None:
        write_outcome["state"] = "committed"
    return True, f"set devinfo ({label}) active slot -> {slot_to_name(tgt)} ({mode_note}{lun_suffix}, verified)"


# ---------------------------------------------------------------------------
# Backend 2: Standard AOSP misc BCB
# ---------------------------------------------------------------------------


def parse_bcb_bytes(raw: bytes) -> tuple[dict[str, Any] | None, str]:
    """Parse 32-byte AOSP `struct bootloader_control` at offset 2048 of misc."""
    if len(raw) != BCB_SIZE:
        return None, f"short BCB buffer ({len(raw)}/{BCB_SIZE})"

    slot_suffix_raw = raw[0:4].split(b"\x00", 1)[0].decode("ascii", errors="replace")
    magic = struct.unpack_from("<I", raw, 4)[0]
    version = raw[8]
    nb_slot = raw[9] & 0x07
    stored_crc = struct.unpack_from("<I", raw, 28)[0]
    calc_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF

    if magic != BOOT_CTRL_MAGIC or version != BOOT_CTRL_VERSION:
        return None, f"misc BCB magic/version mismatch (magic=0x{magic:08x}, version={version})"
    if stored_crc != calc_crc:
        return None, f"misc BCB CRC mismatch (stored=0x{stored_crc:08x}, calc=0x{calc_crc:08x})"
    if nb_slot < 2:
        return None, f"invalid BCB nb_slot={nb_slot} (require >= 2)"
    if slot_suffix_raw and slot_suffix_raw not in ("_a", "_b"):
        return None, f"invalid BCB slot_suffix={slot_suffix_raw!r}"

    slots: dict[str, dict[str, Any]] = {}
    for idx in (0, 1):
        slot_off = 12 + (idx * 2)
        b0 = raw[slot_off]
        b1 = raw[slot_off + 1]
        prio = b0 & 0x0F
        tries = (b0 >> 4) & 0x07
        ok = bool(b0 & 0x80)
        verity_corrupted = bool(b1 & 0x01)
        unbootable = (prio == 0) or (not ok and tries == 0)
        name = slot_to_name(idx)
        slots[name] = {
            "slot": idx,
            "name": name,
            "suffix": slot_to_suffix(idx),
            "active": False,
            "successful": ok,
            "unbootable": unbootable,
            "tries_remaining": tries,
            "priority": prio,
            "fastboot_ok": None,
            "verity_corrupted": verity_corrupted,
        }

    if slot_suffix_raw == "_a":
        active_idx: int | None = 0
    elif slot_suffix_raw == "_b":
        active_idx = 1
    else:
        bootable = [idx for idx in (0, 1) if not slots[slot_to_name(idx)]["unbootable"]]
        if len(bootable) == 1:
            active_idx = bootable[0]
        elif len(bootable) == 2:
            pa = slots["a"]["priority"]
            pb = slots["b"]["priority"]
            active_idx = 0 if pa > pb else (1 if pb > pa else None)
        else:
            active_idx = None

    if active_idx is not None:
        slots[slot_to_name(active_idx)]["active"] = True

    return (
        {
            "magic": magic,
            "version": version,
            "nb_slot": nb_slot,
            "crc": stored_crc,
            "crc_ok": True,
            "slot_suffix": slot_suffix_raw,
            "active_slot": active_idx,
            "slots": slots,
        },
        "ok",
    )


def inspect_bcb_fd(fd: int, *, label: str = "<misc>") -> dict[str, Any]:
    raw = _read_exact_at(fd, BCB_OFFSET, BCB_SIZE)
    parsed, err = parse_bcb_bytes(raw)
    if parsed is None:
        return {
            "backend": "bcb",
            "device": label,
            "valid": False,
            "error": err,
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }
    active_idx = parsed["active_slot"]
    if active_idx is None:
        return {
            "backend": "bcb",
            "device": label,
            "valid": False,
            "error": "could not determine unique active slot from misc BCB",
            "active_slot": None,
            "active_suffix": None,
            "slots": parsed["slots"],
            "meta": {"nb_slot": parsed["nb_slot"], "crc_ok": True},
        }
    return {
        "backend": "bcb",
        "device": label,
        "valid": True,
        "error": None,
        "active_slot": active_idx,
        "active_suffix": slot_to_suffix(active_idx),
        "slots": parsed["slots"],
        "meta": {"nb_slot": parsed["nb_slot"], "crc_ok": True},
    }


def mark_bcb_fd(
    fd: int,
    slot: int,
    inspect_only: bool,
    *,
    label: str = "<misc>",
    log_prefix: str = "[headless-boot-ok]",
) -> int:
    raw = bytearray(_read_exact_at(fd, BCB_OFFSET, BCB_SIZE))
    if len(raw) != BCB_SIZE:
        print(f"{log_prefix} ERROR: short read from misc", file=sys.stderr)
        return 1

    magic = struct.unpack_from("<I", raw, 4)[0]
    version = raw[8]
    nb_slot = raw[9] & 0x07
    stored_crc = struct.unpack_from("<I", raw, 28)[0]
    calc_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF

    print(
        f"{log_prefix} misc BCB ({label}): magic=0x{magic:08x} version={version} "
        f"nb_slot={nb_slot} crc_ok={stored_crc == calc_crc}"
    )

    if magic != BOOT_CTRL_MAGIC or version != BOOT_CTRL_VERSION:
        print(f"{log_prefix} ERROR: misc BCB magic/version mismatch", file=sys.stderr)
        return 1
    if stored_crc != calc_crc:
        print(f"{log_prefix} ERROR: misc BCB CRC mismatch", file=sys.stderr)
        return 1
    if nb_slot < 2 or slot >= nb_slot:
        print(f"{log_prefix} ERROR: invalid slot {slot} for nb_slot={nb_slot}", file=sys.stderr)
        return 1

    slot_off = 12 + (slot * 2)
    b0 = raw[slot_off]
    prio = b0 & 0x0F
    tries = (b0 >> 4) & 0x07
    ok = bool(b0 & 0x80)
    print(f"{log_prefix} slot {slot}: priority={prio} tries_remaining={tries} successful_boot={int(ok)}")

    if inspect_only or ok:
        return 0

    raw[slot_off] = (b0 & 0x0F) | (1 << 4) | 0x80
    new_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF
    struct.pack_into("<I", raw, 28, new_crc)

    written = _write_all_at(fd, BCB_OFFSET, bytes(raw))
    if written != BCB_SIZE:
        print(f"{log_prefix} ERROR: short write ({written}/{BCB_SIZE})", file=sys.stderr)
        return 1
    os.fsync(fd)

    verify = _read_exact_at(fd, BCB_OFFSET, BCB_SIZE)
    if verify != bytes(raw):
        print(f"{log_prefix} ERROR: read-back verification mismatch after misc write", file=sys.stderr)
        return 1
    print(f"{log_prefix} marked slot {slot} successful_boot=1 (crc=0x{new_crc:08x}, verified)")
    return 0


def mark_bcb(
    slot: int,
    boot_device: str,
    inspect_only: bool,
    *,
    log_prefix: str = "[headless-boot-ok]",
) -> int:
    misc = find_unique_part_block_device("misc", boot_device=boot_device, log_prefix=log_prefix)
    if misc is None:
        return 1

    fd = os.open(str(misc), _open_flags(writable=not inspect_only))
    try:
        st = os.fstat(fd)
        if not stat.S_ISBLK(st.st_mode):
            print(f"{log_prefix} ERROR: {misc} is not a block device", file=sys.stderr)
            return 1

        _lock_fd(fd, shared=inspect_only)
        return mark_bcb_fd(fd, slot=slot, inspect_only=inspect_only, label=str(misc), log_prefix=log_prefix)
    finally:
        _unlock_fd(fd)
        os.close(fd)


def set_active_slot_bcb_fd(
    fd: int,
    target_slot: int,
    *,
    current_slot: int | None = None,
    tries: int = 3,
    allow_unconfirmed_current: bool = False,
    preserve_target_successful: bool = False,
    dry_run: bool = False,
    label: str = "<misc>",
    on_before_write: Callable[[], None] | None = None,
    write_outcome: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Switch active A/B slot in AOSP misc BCB with CRC32 update, fsync, and read-back verification."""
    if write_outcome is not None:
        write_outcome["state"] = "not_written"
    try:
        tgt = normalize_slot(target_slot)
    except ValueError as exc:
        return False, str(exc)
    if not isinstance(tries, int) or isinstance(tries, bool) or not (1 <= tries <= 7):
        return False, f"invalid tries={tries!r} (expected integer 1..7)"

    raw = bytearray(_read_exact_at(fd, BCB_OFFSET, BCB_SIZE))
    parsed, err = parse_bcb_bytes(bytes(raw))
    if parsed is None:
        return False, f"misc BCB ({label}) validation failed: {err}"
    if tgt >= parsed["nb_slot"]:
        return False, f"misc BCB ({label}) invalid target slot {tgt} for nb_slot={parsed['nb_slot']}"

    on_disk_active = parsed["active_slot"]
    if on_disk_active is None:
        return False, f"misc BCB ({label}) has no unambiguous active slot"

    cur = normalize_slot(current_slot) if current_slot is not None else on_disk_active
    if tgt != cur:
        if on_disk_active != cur:
            return False, f"misc BCB ({label}) on-disk active slot {on_disk_active} != current slot {cur}"
        cur_state = parsed["slots"][slot_to_name(cur)]
        if cur_state["unbootable"]:
            return False, f"misc BCB ({label}) current slot {slot_to_name(cur)} is unbootable"
        if not cur_state["successful"] and not allow_unconfirmed_current:
            return False, (
                f"misc BCB ({label}) current slot {slot_to_name(cur)} is not marked successful_boot=1 "
                f"(refusing slot switch without confirmed rollback slot)"
            )

    tgt_state = parsed["slots"][slot_to_name(tgt)]
    keep_successful = bool(
        preserve_target_successful and tgt_state["successful"] and not tgt_state["unbootable"]
    )

    # Update slot_suffix[4], target slot priority=15 (preserving successful_boot=1/tries=0 on
    # known-good rollback when requested, otherwise tries=tries/successful=0), and cap other
    # slots' priority to 14 while preserving their successful/tries state.
    raw[0:4] = slot_to_suffix(tgt).encode("ascii").ljust(4, b"\x00")
    nb_slot = parsed["nb_slot"]
    for idx in range(min(nb_slot, 4)):
        slot_off = 12 + (idx * 2)
        if idx == tgt:
            if keep_successful:
                raw[slot_off] = (BCB_MAX_PRIORITY & 0x0F) | 0x80
            else:
                raw[slot_off] = (BCB_MAX_PRIORITY & 0x0F) | ((tries & 0x07) << 4)
            raw[slot_off + 1] &= ~0x01  # clear verity_corrupted
        else:
            b0 = raw[slot_off]
            prio = b0 & 0x0F
            if prio >= BCB_MAX_PRIORITY:
                prio = BCB_MAX_PRIORITY - 1
            raw[slot_off] = (b0 & 0xF0) | (prio & 0x0F)

    mode_note = "preserved successful_boot=1, tries=0" if keep_successful else f"tries={tries}"
    new_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF
    struct.pack_into("<I", raw, 28, new_crc)

    if dry_run:
        return True, f"[dry-run] would set misc BCB ({label}) active slot -> {slot_to_name(tgt)} ({mode_note})"

    if on_before_write is not None:
        on_before_write()
    if write_outcome is not None:
        write_outcome["state"] = "unconfirmed"

    try:
        written = _write_all_at(fd, BCB_OFFSET, bytes(raw))
        if written != BCB_SIZE:
            return False, f"short write to misc BCB ({label}): {written}/{BCB_SIZE}"
        os.fsync(fd)

        verify = _read_exact_at(fd, BCB_OFFSET, BCB_SIZE)
        if verify != bytes(raw):
            return False, f"read-back verification mismatch after misc BCB write on {label}"
    except OSError as exc:
        return False, f"misc BCB write/sync/verify failed on {label}: {exc}"

    if write_outcome is not None:
        write_outcome["state"] = "committed"
    return True, f"set misc BCB ({label}) active slot -> {slot_to_name(tgt)} ({mode_note}, crc=0x{new_crc:08x}, verified)"


# ---------------------------------------------------------------------------
# Backend 3: Qualcomm AOSP GPT A/B partition attributes
# ---------------------------------------------------------------------------


def _parse_gpt_header_crc_only(raw: bytes, sector_size: int) -> tuple[dict[str, Any] | None, str]:
    """Verify ONLY GPT signature, header_size sector bounds, and CRC32."""
    if len(raw) < GPT_MIN_HEADER_SIZE:
        return None, f"short GPT header ({len(raw)} bytes)"
    if raw[:8] != GPT_HEADER_SIGNATURE:
        return None, "missing EFI PART signature"
    rev, hdr_size, stored_crc, reserved = struct.unpack_from("<IIII", raw, 8)
    if hdr_size < GPT_MIN_HEADER_SIZE or hdr_size > min(len(raw), sector_size):
        return None, f"invalid GPT header_size={hdr_size} (sector_size={sector_size})"

    hdr_check = bytearray(raw[:hdr_size])
    hdr_check[16:20] = b"\x00\x00\x00\x00"
    calc_crc = zlib.crc32(hdr_check) & 0xFFFFFFFF
    if stored_crc != calc_crc:
        return None, f"GPT header CRC mismatch (stored=0x{stored_crc:08x}, calc=0x{calc_crc:08x})"

    my_lba, alt_lba, first_usable, last_usable = struct.unpack_from("<QQQQ", raw, 24)
    disk_guid = raw[56:72]
    part_lba, num_entries, entry_size, entries_crc = struct.unpack_from("<QIII", raw, 72)

    return (
        {
            "revision": rev,
            "header_size": hdr_size,
            "header_crc32": stored_crc,
            "reserved": reserved,
            "my_lba": my_lba,
            "alternate_lba": alt_lba,
            "first_usable_lba": first_usable,
            "last_usable_lba": last_usable,
            "disk_guid": disk_guid,
            "partition_entry_lba": part_lba,
            "num_entries": num_entries,
            "entry_size": entry_size,
            "entries_crc32": entries_crc,
        },
        "ok",
    )


def parse_gpt_header(raw: bytes, sector_size: int, expected_lba: int | None = None) -> tuple[dict[str, Any] | None, str]:
    """Validate and unpack a standard UEFI 1.0 (92-byte) GPT header sector."""
    hdr, err = _parse_gpt_header_crc_only(raw, sector_size=sector_size)
    if hdr is None:
        return None, err
    if hdr["revision"] != 0x00010000:
        return None, f"unsupported GPT revision=0x{hdr['revision']:08x} (expected 0x00010000)"
    if hdr["header_size"] != GPT_MIN_HEADER_SIZE:
        return None, f"unsupported GPT header_size={hdr['header_size']} (expected {GPT_MIN_HEADER_SIZE})"
    if hdr["reserved"] != 0:
        return None, f"non-zero GPT reserved field (0x{hdr['reserved']:08x})"
    if expected_lba is not None and hdr["my_lba"] != expected_lba:
        return None, f"GPT my_lba={hdr['my_lba']} != expected {expected_lba}"
    if hdr["num_entries"] < 2 or hdr["num_entries"] > GPT_MAX_ENTRIES:
        return None, f"unsupported GPT num_entries={hdr['num_entries']}"
    if hdr["entry_size"] < GPT_MIN_ENTRY_SIZE or hdr["entry_size"] > GPT_MAX_ENTRY_SIZE or (hdr["entry_size"] % 8) != 0:
        return None, f"unsupported GPT entry_size={hdr['entry_size']}"
    return hdr, "ok"


def detect_gpt_sector_size(fd: int, disk_path: pathlib.Path | None = None) -> int | None:
    """Detect logical sector size via BLKSSZGET, sysfs logical_block_size, or GPT header probe."""
    st = os.fstat(fd)
    if stat.S_ISBLK(st.st_mode):
        if fcntl is not None:
            try:
                buf = fcntl.ioctl(fd, BLKSSZGET, b"\x00\x00\x00\x00")
                ssz = struct.unpack("<I", buf)[0]
                if ssz in (512, 4096):
                    return ssz
            except OSError:
                pass
        if disk_path is not None:
            sys_lbs = pathlib.Path("/sys/class/block") / disk_path.name / "queue" / "logical_block_size"
            if sys_lbs.is_file():
                try:
                    ssz = int(sys_lbs.read_text(encoding="utf-8").strip())
                    if ssz in (512, 4096):
                        return ssz
                except (OSError, ValueError):
                    pass

    disk_size = get_block_device_size(fd)
    for cand in (4096, 512):
        if disk_size < cand * 6 or (disk_size % cand) != 0:
            continue
        sec = _read_exact_at(fd, cand, cand)
        hdr, _ = parse_gpt_header(sec, sector_size=cand, expected_lba=1)
        if hdr is not None:
            return cand
        last_lba = (disk_size // cand) - 1
        bsec = _read_exact_at(fd, last_lba * cand, cand)
        bhdr, _ = parse_gpt_header(bsec, sector_size=cand, expected_lba=last_lba)
        if bhdr is not None:
            return cand
    return None


def _decode_gpt_entry_name(entry_bytes: bytes) -> str:
    raw_name = entry_bytes[56:128]
    text = raw_name.decode("utf-16-le", errors="replace")
    return text.split("\x00", 1)[0]


def _build_gpt_header_sector(
    template: dict[str, Any],
    *,
    sector_size: int,
    my_lba: int,
    alternate_lba: int,
    partition_entry_lba: int,
    entries_crc32: int,
) -> bytearray:
    hdr = bytearray(sector_size)
    header_size = template["header_size"]
    struct.pack_into("<8sIIII", hdr, 0, GPT_HEADER_SIGNATURE, template["revision"], header_size, 0, 0)
    struct.pack_into(
        "<QQQQ",
        hdr,
        24,
        my_lba,
        alternate_lba,
        template["first_usable_lba"],
        template["last_usable_lba"],
    )
    hdr[56:72] = template["disk_guid"]
    struct.pack_into(
        "<QIII",
        hdr,
        72,
        partition_entry_lba,
        template["num_entries"],
        template["entry_size"],
        entries_crc32 & 0xFFFFFFFF,
    )
    hcrc = zlib.crc32(hdr[:header_size]) & 0xFFFFFFFF
    struct.pack_into("<I", hdr, 16, hcrc)
    return hdr


def _validate_gpt_copy(
    fd: int,
    *,
    is_primary: bool,
    sector_size: int,
    total_sectors: int,
) -> tuple[dict[str, Any] | None, str]:
    """Read and strictly validate one GPT copy (header CRC, end-of-disk LBA, usable bounds, entry CRC)."""
    last_disk_lba = total_sectors - 1
    expected_lba = 1 if is_primary else last_disk_lba
    expected_alt = last_disk_lba if is_primary else 1
    side = "primary" if is_primary else "backup"

    hdr_raw = bytearray(_read_exact_at(fd, expected_lba * sector_size, sector_size))
    hdr, err = parse_gpt_header(bytes(hdr_raw), sector_size=sector_size, expected_lba=expected_lba)
    if hdr is None:
        return None, f"{side} GPT header invalid: {err}"

    if hdr["alternate_lba"] != expected_alt:
        return (
            None,
            f"{side} GPT alternate_lba={hdr['alternate_lba']} != expected {expected_alt} (end-of-disk={last_disk_lba})",
        )

    num_entries = hdr["num_entries"]
    entry_size = hdr["entry_size"]
    array_size = num_entries * entry_size
    arr_sectors = (array_size + sector_size - 1) // sector_size
    first_usable = hdr["first_usable_lba"]
    last_usable = hdr["last_usable_lba"]

    if first_usable > last_usable:
        return None, f"{side} GPT invalid usable range ({first_usable}..{last_usable})"
    if first_usable < 2 + arr_sectors:
        return None, f"{side} GPT first_usable_lba={first_usable} overlaps primary GPT metadata (need >= {2 + arr_sectors})"
    if last_usable > last_disk_lba - 1 - arr_sectors:
        return (
            None,
            f"{side} GPT last_usable_lba={last_usable} overlaps backup GPT metadata (max {last_disk_lba - 1 - arr_sectors})",
        )

    arr_lba = hdr["partition_entry_lba"]
    if is_primary:
        if arr_lba < 2 or arr_lba + arr_sectors > first_usable:
            return (
                None,
                f"primary GPT entry array [{arr_lba}..{arr_lba + arr_sectors - 1}] falls outside metadata region [2..{first_usable - 1}]",
            )
    else:
        if arr_lba <= last_usable or arr_lba + arr_sectors > last_disk_lba:
            # Qualcomm SM8150 / Pixel 4 ABL (c2f2) writes the backup entry array to the
            # canonical end-of-disk slot (last_disk_lba - arr_sectors) while leaving
            # backup_hdr.partition_entry_lba == 2 (copied from primary). Accept this
            # exact quirk ONLY when arr_lba == 2 lies inside primary GPT metadata AND
            # the canonical backup array slot has the exact matching entries_crc32.
            canonical_bak_arr_lba = last_disk_lba - arr_sectors
            if (
                arr_lba == 2
                and arr_lba + arr_sectors <= first_usable
                and canonical_bak_arr_lba > last_usable
            ):
                cand_entries = _read_exact_at(fd, canonical_bak_arr_lba * sector_size, array_size)
                if len(cand_entries) == array_size and (zlib.crc32(cand_entries) & 0xFFFFFFFF) == hdr["entries_crc32"]:
                    arr_lba = canonical_bak_arr_lba
                else:
                    return (
                        None,
                        f"backup GPT entry array [{arr_lba}..{arr_lba + arr_sectors - 1}] falls outside metadata region [{last_usable + 1}..{last_disk_lba - 1}]",
                    )
            else:
                return (
                    None,
                    f"backup GPT entry array [{arr_lba}..{arr_lba + arr_sectors - 1}] falls outside metadata region [{last_usable + 1}..{last_disk_lba - 1}]",
                )

    arr_off = arr_lba * sector_size
    entries = bytearray(_read_exact_at(fd, arr_off, array_size))
    if len(entries) != array_size:
        return None, f"short read of {side} GPT entry array ({len(entries)}/{array_size})"
    if (zlib.crc32(entries) & 0xFFFFFFFF) != hdr["entries_crc32"]:
        return None, f"{side} GPT entry array CRC mismatch"

    slot_indices: dict[int, list[int]] = {0: [], 1: []}
    for idx in range(num_entries):
        off = idx * entry_size
        entry = entries[off : off + entry_size]
        if entry[:16] == b"\x00" * 16:
            continue
        p_first, p_last = struct.unpack_from("<QQ", entry, 32)
        if p_first < first_usable or p_last > last_usable or p_first > p_last:
            return (
                None,
                f"{side} GPT partition entry {idx} [{p_first}..{p_last}] lies outside usable LBAs [{first_usable}..{last_usable}]",
            )
        pname = _decode_gpt_entry_name(entry)
        if pname == "boot_a":
            slot_indices[0].append(idx)
        elif pname == "boot_b":
            slot_indices[1].append(idx)

    if len(slot_indices[0]) != 1 or len(slot_indices[1]) != 1:
        return (
            None,
            f"{side} GPT missing unique boot_a/boot_b entries (boot_a={slot_indices[0]}, boot_b={slot_indices[1]})",
        )

    return (
        {
            "hdr_raw": hdr_raw,
            "hdr": hdr,
            "entries": entries,
            "arr_lba": arr_lba,
            "arr_off": arr_off,
            "arr_sectors": arr_sectors,
            "slot_indices": slot_indices,
        },
        "ok",
    )


def _extract_gpt_slots(copy: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[int]]:
    hdr = copy["hdr"]
    entries = copy["entries"]
    entry_size = hdr["entry_size"]
    slot_indices = copy["slot_indices"]
    slots: dict[str, dict[str, Any]] = {}
    active_slots: list[int] = []
    for s_idx in (0, 1):
        e_off = slot_indices[s_idx][0] * entry_size
        fb = entries[e_off + GPT_AB_FLAG_OFFSET]
        prio = fb & GPT_AB_PRIORITY_MASK
        active = bool(fb & GPT_AB_FLAG_ACTIVE)
        tries = (fb >> GPT_AB_TRIES_SHIFT) & GPT_AB_TRIES_MASK
        ok = bool(fb & GPT_AB_FLAG_SUCCESSFUL)
        unbootable = bool(fb & GPT_AB_FLAG_UNBOOTABLE)
        if active:
            active_slots.append(s_idx)
        name = slot_to_name(s_idx)
        slots[name] = {
            "slot": s_idx,
            "name": name,
            "suffix": slot_to_suffix(s_idx),
            "active": active,
            "successful": ok,
            "unbootable": unbootable,
            "tries_remaining": tries,
            "priority": prio,
            "fastboot_ok": None,
        }
    return slots, active_slots


def _check_gpt_slot_invariants(
    copy: dict[str, Any],
    slot: int,
    label: str,
    *,
    log_prefix: str = "[headless-boot-ok]",
) -> tuple[bool, int]:
    """Print slot states and verify booted slot is uniquely active and bootable."""
    hdr = copy["hdr"]
    entries = copy["entries"]
    entry_size = hdr["entry_size"]
    slot_indices = copy["slot_indices"]

    slots, active_slots = _extract_gpt_slots(copy)
    for s_idx in (0, 1):
        st = slots[slot_to_name(s_idx)]
        print(
            f"{log_prefix} gpt-ab slot {s_idx} (boot_{st['name']}): "
            f"priority={st['priority']} tries_remaining={st['tries_remaining']} active={int(st['active'])} "
            f"successful={int(st['successful'])} unbootable={int(st['unbootable'])}"
        )

    if active_slots != [slot]:
        print(
            f"{log_prefix} ERROR: GPT active slots {active_slots} do not uniquely match booted slot {slot} on {label}",
            file=sys.stderr,
        )
        return False, -1

    target_off = slot_indices[slot][0] * entry_size + GPT_AB_FLAG_OFFSET
    if entries[target_off] & GPT_AB_FLAG_UNBOOTABLE:
        print(f"{log_prefix} ERROR: GPT slot {slot} is marked unbootable on {label}", file=sys.stderr)
        return False, -1

    return True, target_off


def _write_and_verify_gpt_region(
    fd: int,
    offset: int,
    payload: bytes,
    what: str,
    label: str,
    *,
    log_prefix: str = "[headless-boot-ok]",
    quiet: bool = False,
) -> tuple[bool, str]:
    written = _write_all_at(fd, offset, payload)
    if written != len(payload):
        msg = f"short write for {what} on {label} ({written}/{len(payload)})"
        if not quiet:
            print(f"{log_prefix} ERROR: {msg}", file=sys.stderr)
        return False, msg
    os.fsync(fd)
    got = _read_exact_at(fd, offset, len(payload))
    if got != payload:
        msg = f"read-back mismatch for {what} on {label}"
        if not quiet:
            print(f"{log_prefix} ERROR: {msg}", file=sys.stderr)
        return False, msg
    return True, "ok"


def _repair_primary_gpt_from_backup(
    fd: int,
    *,
    bak: dict[str, Any],
    pri_hdr_template: dict[str, Any],
    pri_arr_lba: int,
    sector_size: int,
    total_sectors: int,
    label: str,
    log_prefix: str = "[headless-boot-ok]",
    quiet: bool = False,
) -> tuple[bool, str]:
    """Repair, fsync, and read-back verify primary GPT (entries + header) from a valid committed backup GPT."""
    last_disk_lba = total_sectors - 1
    committed_entries = bytes(bak["entries"])
    committed_crc = zlib.crc32(committed_entries) & 0xFFFFFFFF
    pri_hdr_raw = _build_gpt_header_sector(
        pri_hdr_template,
        sector_size=sector_size,
        my_lba=1,
        alternate_lba=last_disk_lba,
        partition_entry_lba=pri_arr_lba,
        entries_crc32=committed_crc,
    )
    ok_w, err_w = _write_and_verify_gpt_region(
        fd,
        pri_arr_lba * sector_size,
        committed_entries,
        "primary GPT entry array",
        label,
        log_prefix=log_prefix,
        quiet=quiet,
    )
    if not ok_w:
        return False, err_w
    ok_w, err_w = _write_and_verify_gpt_region(
        fd,
        sector_size,
        bytes(pri_hdr_raw),
        "primary GPT header",
        label,
        log_prefix=log_prefix,
        quiet=quiet,
    )
    if not ok_w:
        return False, err_w
    repaired_pri, rep_err = _validate_gpt_copy(
        fd,
        is_primary=True,
        sector_size=sector_size,
        total_sectors=total_sectors,
    )
    if repaired_pri is None or bytes(repaired_pri["entries"]) != committed_entries:
        msg = f"primary GPT repair verification failed on {label}: {rep_err}"
        if not quiet:
            print(f"{log_prefix} ERROR: {msg}", file=sys.stderr)
        return False, msg
    return True, "ok"


_GPT_STATIC_HEADER_KEYS = (
    "revision",
    "disk_guid",
    "first_usable_lba",
    "last_usable_lba",
    "num_entries",
    "entry_size",
    "header_size",
)


def _expected_gpt_inactive_flag(pri_fb: int) -> int:
    """Compute the exact inactive-slot GPT A/B flag byte produced by set_active_slot."""
    fb = pri_fb & ~GPT_AB_FLAG_ACTIVE
    prio = fb & GPT_AB_PRIORITY_MASK
    if fb & GPT_AB_FLAG_UNBOOTABLE:
        prio = 0
    elif prio >= GPT_AB_MAX_PRIORITY:
        prio = GPT_AB_MAX_PRIORITY - 1
    return (fb & ~GPT_AB_PRIORITY_MASK) | prio


def _compute_gpt_ab_entries(
    base_entries: bytes | bytearray,
    *,
    entry_size: int,
    slot_indices: dict[int, list[int]],
    tgt: int,
    tries: int,
    preserve_target_successful: bool,
) -> tuple[bytearray, bool]:
    tgt_off = slot_indices[tgt][0] * entry_size + GPT_AB_FLAG_OFFSET
    other = other_slot(tgt)
    other_off = slot_indices[other][0] * entry_size + GPT_AB_FLAG_OFFSET

    new_entries = bytearray(base_entries)
    cur_tgt_fb = new_entries[tgt_off]
    tgt_ok = bool(cur_tgt_fb & GPT_AB_FLAG_SUCCESSFUL)
    tgt_unboot = bool(cur_tgt_fb & GPT_AB_FLAG_UNBOOTABLE)
    keep_successful = bool(preserve_target_successful and tgt_ok and not tgt_unboot)

    if keep_successful:
        tgt_tries = (cur_tgt_fb >> GPT_AB_TRIES_SHIFT) & GPT_AB_TRIES_MASK
        new_entries[tgt_off] = (
            GPT_AB_MAX_PRIORITY
            | GPT_AB_FLAG_ACTIVE
            | GPT_AB_FLAG_SUCCESSFUL
            | ((tgt_tries & GPT_AB_TRIES_MASK) << GPT_AB_TRIES_SHIFT)
        )
    else:
        new_entries[tgt_off] = (
            GPT_AB_MAX_PRIORITY
            | GPT_AB_FLAG_ACTIVE
            | ((tries & GPT_AB_TRIES_MASK) << GPT_AB_TRIES_SHIFT)
        )
    new_entries[other_off] = _expected_gpt_inactive_flag(new_entries[other_off])
    return new_entries, keep_successful


def _entries_differ_only_in_ab_flags(
    entries_a: bytes | bytearray,
    entries_b: bytes | bytearray,
    off_a: int,
    off_b: int,
) -> bool:
    if len(entries_a) != len(entries_b):
        return False
    masked_a = bytearray(entries_a)
    masked_b = bytearray(entries_b)
    masked_a[off_a] = 0
    masked_a[off_b] = 0
    masked_b[off_a] = 0
    masked_b[off_b] = 0
    return masked_a == masked_b


def _classify_gpt_ab_divergence(
    pri: dict[str, Any],
    bak: dict[str, Any],
) -> tuple[str | None, str]:
    """Verify whether primary vs backup GPT divergence is a provably-interrupted A/B write.

    Returns ("mark_successful", "ok") or ("set_active_slot", "ok") ONLY when BOTH
    copies are individually valid with matching static geometry, differ ONLY in
    the A/B attribute byte (offset 54) of boot_a/boot_b, and backup holds a valid
    committed A/B transition from primary. Fails closed on any other difference.
    """
    for k in _GPT_STATIC_HEADER_KEYS:
        if pri["hdr"][k] != bak["hdr"][k]:
            return None, f"primary and backup GPT {k} disagree"
    if pri["slot_indices"] != bak["slot_indices"]:
        return None, "primary and backup boot_a/boot_b entry indices differ"

    entry_size = pri["hdr"]["entry_size"]
    off_a = pri["slot_indices"][0][0] * entry_size + GPT_AB_FLAG_OFFSET
    off_b = pri["slot_indices"][1][0] * entry_size + GPT_AB_FLAG_OFFSET
    if not _entries_differ_only_in_ab_flags(pri["entries"], bak["entries"], off_a, off_b):
        return None, "entry arrays differ outside boot_a/boot_b A/B attribute bytes"

    pri_slots, pri_active = _extract_gpt_slots(pri)
    bak_slots, bak_active = _extract_gpt_slots(bak)
    if len(pri_active) != 1:
        return None, f"primary GPT has ambiguous active slots {pri_active}"
    if len(bak_active) != 1:
        return None, f"backup GPT has ambiguous active slots {bak_active}"

    p_act = pri_active[0]
    b_act = bak_active[0]
    bak_act_state = bak_slots[slot_to_name(b_act)]
    if bak_act_state["unbootable"]:
        return None, f"backup GPT active slot {slot_to_name(b_act)} is unbootable"
    if not bak_act_state["successful"] and bak_act_state["tries_remaining"] <= 0:
        return None, f"backup GPT active slot {slot_to_name(b_act)} has successful=0 and tries=0"

    # Case 1: Interrupted mark_successful (only booted slot's SUCCESSFUL bit set in backup).
    if b_act == p_act:
        off_act = off_a if b_act == 0 else off_b
        off_oth = off_b if b_act == 0 else off_a
        if (
            bak["entries"][off_oth] == pri["entries"][off_oth]
            and bak["entries"][off_act] == (pri["entries"][off_act] | GPT_AB_FLAG_SUCCESSFUL)
            and bak["entries"][off_act] != pri["entries"][off_act]
        ):
            return "mark_successful", "ok"

    # Case 2: Interrupted set_active_slot (backup committed active slot transition).
    off_new = off_a if b_act == 0 else off_b
    off_old = off_b if b_act == 0 else off_a
    if bak["entries"][off_old] != _expected_gpt_inactive_flag(pri["entries"][off_old]):
        return None, "backup inactive slot A/B attributes do not match a valid slot-switch transition"
    if bak["entries"][off_new] == pri["entries"][off_new]:
        return None, "backup active slot A/B attributes are unchanged from primary"

    pri_new_state = pri_slots[slot_to_name(b_act)]
    valid_normal_switch = (
        bak_act_state["priority"] == GPT_AB_MAX_PRIORITY
        and bak_act_state["active"]
        and not bak_act_state["unbootable"]
        and not bak_act_state["successful"]
        and 1 <= bak_act_state["tries_remaining"] <= 7
    )
    valid_preserved_rollback = (
        bak_act_state["priority"] == GPT_AB_MAX_PRIORITY
        and bak_act_state["active"]
        and not bak_act_state["unbootable"]
        and bak_act_state["successful"]
        and pri_new_state["successful"]
        and not pri_new_state["unbootable"]
        and bak_act_state["tries_remaining"] in (0, pri_new_state["tries_remaining"])
    )
    if valid_normal_switch or valid_preserved_rollback:
        return "set_active_slot", "ok"

    return None, "backup active slot A/B attributes do not match a valid slot-switch transition"


def _recover_pre_transition_from_crc(
    bak: dict[str, Any],
    expected_pri_crc: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Prove whether a CRC-valid primary header matches a valid pre-transition A/B state of committed backup."""
    bak_slots, bak_active = _extract_gpt_slots(bak)
    if len(bak_active) != 1:
        return None, None
    b_act = bak_active[0]
    bak_act_state = bak_slots[slot_to_name(b_act)]
    if bak_act_state["unbootable"] or (not bak_act_state["successful"] and bak_act_state["tries_remaining"] <= 0):
        return None, None

    entry_size = bak["hdr"]["entry_size"]
    off_a = bak["slot_indices"][0][0] * entry_size + GPT_AB_FLAG_OFFSET
    off_b = bak["slot_indices"][1][0] * entry_size + GPT_AB_FLAG_OFFSET
    off_new = off_a if b_act == 0 else off_b
    off_old = off_b if b_act == 0 else off_a

    # First check mark_successful (1 candidate).
    if bak["entries"][off_new] & GPT_AB_FLAG_SUCCESSFUL:
        cand_entries = bytearray(bak["entries"])
        cand_entries[off_new] &= ~GPT_AB_FLAG_SUCCESSFUL
        if (zlib.crc32(cand_entries) & 0xFFFFFFFF) == expected_pri_crc:
            cand_copy = {**bak, "entries": cand_entries}
            kind, _ = _classify_gpt_ab_divergence(cand_copy, bak)
            if kind is not None:
                return cand_copy, kind

    # Next check set_active_slot candidates (at most 4 pre-values for off_old x 256 for off_new).
    bak_old_fb = bak["entries"][off_old]
    old_candidates: set[int] = set()
    for base_prio in (bak_old_fb & GPT_AB_PRIORITY_MASK, GPT_AB_MAX_PRIORITY):
        for act_bit in (0, GPT_AB_FLAG_ACTIVE):
            c_fb = (bak_old_fb & ~(GPT_AB_PRIORITY_MASK | GPT_AB_FLAG_ACTIVE)) | base_prio | act_bit
            if _expected_gpt_inactive_flag(c_fb) == bak_old_fb:
                old_candidates.add(c_fb)

    cand_entries = bytearray(bak["entries"])
    for c_old in sorted(old_candidates):
        cand_entries[off_old] = c_old
        need_new_active = 0 if (c_old & GPT_AB_FLAG_ACTIVE) else GPT_AB_FLAG_ACTIVE
        for c_new in range(256):
            if (c_new & GPT_AB_FLAG_ACTIVE) != need_new_active:
                continue
            cand_entries[off_new] = c_new
            if (zlib.crc32(cand_entries) & 0xFFFFFFFF) == expected_pri_crc:
                cand_copy = {**bak, "entries": bytearray(cand_entries)}
                kind, _ = _classify_gpt_ab_divergence(cand_copy, bak)
                if kind is not None:
                    return cand_copy, kind
    return None, None


def _detect_gpt_boundary_a(
    fd: int,
    *,
    pri: dict[str, Any],
    sector_size: int,
    last_disk_lba: int,
) -> tuple[dict[str, Any] | None, str | None, int]:
    """Prove Boundary A: primary is valid, backup entry array written before backup header updated."""
    pri_hdr = pri["hdr"]
    arr_size = len(pri["entries"])
    arr_sectors = pri["arr_sectors"]
    raw_bak_hdr = _read_exact_at(fd, last_disk_lba * sector_size, sector_size)
    parsed_bak_hdr, _ = _parse_gpt_header_crc_only(raw_bak_hdr, sector_size=sector_size)
    if parsed_bak_hdr is None:
        return None, None, -1
    canonical_bak_arr_lba = last_disk_lba - arr_sectors
    bak_lba_field = parsed_bak_hdr["partition_entry_lba"]
    bak_lba_valid = (
        (bak_lba_field > pri_hdr["last_usable_lba"] and bak_lba_field + arr_sectors <= last_disk_lba)
        or (
            bak_lba_field == 2
            and bak_lba_field + arr_sectors <= pri_hdr["first_usable_lba"]
            and canonical_bak_arr_lba > pri_hdr["last_usable_lba"]
        )
    )
    bak_hdr_matches_static = (
        parsed_bak_hdr["reserved"] == 0
        and parsed_bak_hdr["my_lba"] == last_disk_lba
        and parsed_bak_hdr["alternate_lba"] == 1
        and all(parsed_bak_hdr[k] == pri_hdr[k] for k in _GPT_STATIC_HEADER_KEYS)
        and bak_lba_valid
        and parsed_bak_hdr["entries_crc32"] == pri_hdr["entries_crc32"]
    )
    if not bak_hdr_matches_static:
        return None, None, -1
    bak_arr_lba = canonical_bak_arr_lba if bak_lba_field == 2 else bak_lba_field
    raw_bak_entries = _read_exact_at(fd, bak_arr_lba * sector_size, arr_size)
    if len(raw_bak_entries) != arr_size:
        return None, None, -1
    bak_cand = {**pri, "entries": bytearray(raw_bak_entries), "arr_lba": bak_arr_lba}
    cand_kind, _ = _classify_gpt_ab_divergence(pri, bak_cand)
    if cand_kind is None:
        return None, None, -1
    return bak_cand, cand_kind, bak_arr_lba


def _detect_gpt_boundary_c(
    fd: int,
    *,
    bak: dict[str, Any],
    sector_size: int,
    last_disk_lba: int,
) -> tuple[dict[str, Any] | None, str | None, int]:
    """Prove Boundary C: backup is committed, primary entry array matches backup before primary header updated."""
    bak_hdr = bak["hdr"]
    arr_size = len(bak["entries"])
    arr_sectors = bak["arr_sectors"]
    raw_pri_hdr = _read_exact_at(fd, sector_size, sector_size)
    parsed_pri_hdr, _ = _parse_gpt_header_crc_only(raw_pri_hdr, sector_size=sector_size)
    if parsed_pri_hdr is None:
        return None, None, -1
    pri_hdr_matches_static = (
        parsed_pri_hdr["reserved"] == 0
        and parsed_pri_hdr["my_lba"] == 1
        and parsed_pri_hdr["alternate_lba"] == last_disk_lba
        and all(parsed_pri_hdr[k] == bak_hdr[k] for k in _GPT_STATIC_HEADER_KEYS)
        and parsed_pri_hdr["partition_entry_lba"] >= 2
        and parsed_pri_hdr["partition_entry_lba"] + arr_sectors <= bak_hdr["first_usable_lba"]
    )
    if not pri_hdr_matches_static:
        return None, None, -1
    pri_arr_lba = parsed_pri_hdr["partition_entry_lba"]
    raw_pri_entries = _read_exact_at(fd, pri_arr_lba * sector_size, arr_size)
    if raw_pri_entries != bytes(bak["entries"]):
        return None, None, -1
    pre_copy, div_kind = _recover_pre_transition_from_crc(bak, parsed_pri_hdr["entries_crc32"])
    if pre_copy is None or div_kind is None:
        return None, None, -1
    return pre_copy, div_kind, pri_arr_lba


def inspect_gpt_ab_fd(fd: int, *, sector_size: int, label: str = "<disk>") -> dict[str, Any]:
    disk_size = get_block_device_size(fd)
    if disk_size < sector_size * 6 or (disk_size % sector_size) != 0:
        return {
            "backend": "gpt-ab",
            "device": label,
            "valid": False,
            "error": f"invalid disk size {disk_size} for sector_size={sector_size}",
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }
    total_sectors = disk_size // sector_size
    last_disk_lba = total_sectors - 1
    pri, pri_err = _validate_gpt_copy(fd, is_primary=True, sector_size=sector_size, total_sectors=total_sectors)
    bak, bak_err = _validate_gpt_copy(fd, is_primary=False, sector_size=sector_size, total_sectors=total_sectors)
    if pri is None:
        if bak is not None:
            pre_copy, div_kind, _ = _detect_gpt_boundary_c(
                fd,
                bak=bak,
                sector_size=sector_size,
                last_disk_lba=last_disk_lba,
            )
            if pre_copy is not None and div_kind is not None:
                bak_slots, bak_active = _extract_gpt_slots(bak)
                _, pre_active = _extract_gpt_slots(pre_copy)
                active_idx = bak_active[0]
                return {
                    "backend": "gpt-ab",
                    "device": label,
                    "valid": False,
                    "error": (
                        f"interrupted GPT {div_kind} transition detected "
                        f"(backup committed active slot {slot_to_name(active_idx)}; primary GPT header needs sync)"
                    ),
                    "active_slot": active_idx,
                    "active_suffix": slot_to_suffix(active_idx),
                    "slots": bak_slots,
                    "meta": {
                        "sector_size": sector_size,
                        "num_entries": bak["hdr"]["num_entries"],
                        "entry_size": bak["hdr"]["entry_size"],
                        "needs_recovery": True,
                        "interrupted_transition": div_kind,
                        "primary_active_slot": pre_active[0],
                        "backup_active_slot": active_idx,
                    },
                }
        return {
            "backend": "gpt-ab",
            "device": label,
            "valid": False,
            "error": pri_err,
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }
    if bak is None:
        bak_cand, cand_kind, _ = _detect_gpt_boundary_a(
            fd,
            pri=pri,
            sector_size=sector_size,
            last_disk_lba=last_disk_lba,
        )
        if bak_cand is not None and cand_kind is not None:
            pri_slots, pri_active = _extract_gpt_slots(pri)
            _, bak_cand_active = _extract_gpt_slots(bak_cand)
            active_idx = pri_active[0]
            return {
                "backend": "gpt-ab",
                "device": label,
                "valid": False,
                "error": (
                    f"interrupted backup GPT {cand_kind} write detected "
                    f"(primary slot {slot_to_name(active_idx)} still active; backup GPT needs sync)"
                ),
                "active_slot": active_idx,
                "active_suffix": slot_to_suffix(active_idx),
                "slots": pri_slots,
                "meta": {
                    "sector_size": sector_size,
                    "num_entries": pri["hdr"]["num_entries"],
                    "entry_size": pri["hdr"]["entry_size"],
                    "needs_recovery": True,
                    "interrupted_transition": cand_kind,
                    "primary_active_slot": active_idx,
                    "backup_active_slot": bak_cand_active[0],
                },
            }
        return {
            "backend": "gpt-ab",
            "device": label,
            "valid": False,
            "error": bak_err,
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }
    for k in _GPT_STATIC_HEADER_KEYS:
        if pri["hdr"][k] != bak["hdr"][k]:
            return {
                "backend": "gpt-ab",
                "device": label,
                "valid": False,
                "error": f"primary and backup GPT {k} disagree",
                "active_slot": None,
                "active_suffix": None,
                "slots": {},
                "meta": {},
            }
    meta = {
        "sector_size": sector_size,
        "num_entries": pri["hdr"]["num_entries"],
        "entry_size": pri["hdr"]["entry_size"],
    }
    if pri["entries"] != bak["entries"]:
        div_kind, _ = _classify_gpt_ab_divergence(pri, bak)
        if div_kind is not None:
            bak_slots, bak_active = _extract_gpt_slots(bak)
            _, pri_active = _extract_gpt_slots(pri)
            active_idx = bak_active[0]
            return {
                "backend": "gpt-ab",
                "device": label,
                "valid": False,
                "error": (
                    f"interrupted GPT {div_kind} transition detected "
                    f"(backup committed active slot {slot_to_name(active_idx)}; primary GPT needs sync)"
                ),
                "active_slot": active_idx,
                "active_suffix": slot_to_suffix(active_idx),
                "slots": bak_slots,
                "meta": {
                    **meta,
                    "needs_recovery": True,
                    "interrupted_transition": div_kind,
                    "primary_active_slot": pri_active[0],
                    "backup_active_slot": active_idx,
                },
            }
        return {
            "backend": "gpt-ab",
            "device": label,
            "valid": False,
            "error": "primary and backup GPT entry arrays differ",
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }
    slots, active_slots = _extract_gpt_slots(pri)
    if len(active_slots) != 1:
        return {
            "backend": "gpt-ab",
            "device": label,
            "valid": False,
            "error": f"GPT active slots {active_slots} are ambiguous (expected exactly 1)",
            "active_slot": None,
            "active_suffix": None,
            "slots": slots,
            "meta": meta,
        }
    active_idx = active_slots[0]
    return {
        "backend": "gpt-ab",
        "device": label,
        "valid": True,
        "error": None,
        "active_slot": active_idx,
        "active_suffix": slot_to_suffix(active_idx),
        "slots": slots,
        "meta": meta,
    }


def mark_gpt_ab_fd(
    fd: int,
    slot: int,
    inspect_only: bool,
    sector_size: int,
    label: str = "<disk>",
    *,
    log_prefix: str = "[headless-boot-ok]",
) -> int:
    """Validate and optionally mark Qualcomm GPT A/B boot_a/boot_b slot successful on an open fd."""
    disk_size = get_block_device_size(fd)
    if disk_size < sector_size * 6 or (disk_size % sector_size) != 0:
        print(
            f"{log_prefix} ERROR: invalid disk size {disk_size} for sector_size={sector_size} on {label}",
            file=sys.stderr,
        )
        return 1
    total_sectors = disk_size // sector_size
    last_disk_lba = total_sectors - 1

    pri, pri_err = _validate_gpt_copy(fd, is_primary=True, sector_size=sector_size, total_sectors=total_sectors)
    bak, bak_err = _validate_gpt_copy(fd, is_primary=False, sector_size=sector_size, total_sectors=total_sectors)

    if pri is None and bak is None:
        print(f"{log_prefix} ERROR: both GPT copies invalid on {label}: {pri_err}; {bak_err}", file=sys.stderr)
        return 1

    if inspect_only:
        if pri is None:
            print(f"{log_prefix} ERROR: {pri_err} on {label}", file=sys.stderr)
            return 1
        if bak is None:
            print(f"{log_prefix} ERROR: {bak_err} on {label}", file=sys.stderr)
            return 1

    base_copy = pri if pri is not None else bak
    assert base_copy is not None
    base_hdr = base_copy["hdr"]
    print(
        f"{log_prefix} gpt-ab ({label}): sector_size={sector_size} entries={base_hdr['num_entries']}x{base_hdr['entry_size']} "
        f"pri_lba=1 bak_lba={last_disk_lba}"
    )

    write_backup = False
    write_primary = False
    primary_needs_repair = False
    new_entries: bytearray
    pri_arr_lba = 2
    bak_arr_lba = last_disk_lba - base_copy["arr_sectors"]

    if pri is not None and bak is not None:
        for k in ("revision", "disk_guid", "first_usable_lba", "last_usable_lba", "num_entries", "entry_size", "header_size"):
            if pri["hdr"][k] != bak["hdr"][k]:
                print(f"{log_prefix} ERROR: primary and backup GPT {k} disagree on {label}", file=sys.stderr)
                return 1
        pri_arr_lba = pri["arr_lba"]
        bak_arr_lba = bak["arr_lba"]

        if pri["entries"] == bak["entries"]:
            ok, target_off = _check_gpt_slot_invariants(pri, slot, label, log_prefix=log_prefix)
            if not ok:
                return 1
            if inspect_only or (pri["entries"][target_off] & GPT_AB_FLAG_SUCCESSFUL):
                return 0
            new_entries = bytearray(pri["entries"])
            new_entries[target_off] |= GPT_AB_FLAG_SUCCESSFUL
            write_backup = True
            write_primary = True
        else:
            if inspect_only:
                print(f"{log_prefix} ERROR: primary and backup GPT entry arrays differ on {label}", file=sys.stderr)
                return 1
            div_kind, div_err = _classify_gpt_ab_divergence(pri, bak)
            if div_kind is None:
                print(
                    f"{log_prefix} ERROR: primary and backup GPT entry arrays diverge on {label} ({div_err})",
                    file=sys.stderr,
                )
                return 1
            ok, target_off = _check_gpt_slot_invariants(bak, slot, label, log_prefix=log_prefix)
            if not ok:
                return 1
            print(
                f"{log_prefix} recovering interrupted GPT {div_kind} update on {label} "
                f"(backup committed; syncing primary)"
            )
            new_entries = bytearray(bak["entries"])
            if new_entries[target_off] & GPT_AB_FLAG_SUCCESSFUL:
                write_backup = False
                write_primary = True
            else:
                new_entries[target_off] |= GPT_AB_FLAG_SUCCESSFUL
                primary_needs_repair = True
                write_backup = True
                write_primary = True
    elif pri is not None and bak is None:
        pri_hdr = pri["hdr"]
        pri_entries = pri["entries"]
        pri_arr_lba = pri["arr_lba"]
        ok, target_off = _check_gpt_slot_invariants(pri, slot, label, log_prefix=log_prefix)
        if not ok:
            return 1
        if pri_entries[target_off] & GPT_AB_FLAG_SUCCESSFUL:
            print(
                f"{log_prefix} ERROR: backup GPT invalid ({bak_err}) while primary already shows successful=1 for slot {slot} on {label}; refusing overwrite of unrelated corruption",
                file=sys.stderr,
            )
            return 1

        post_entries = bytearray(pri_entries)
        post_entries[target_off] |= GPT_AB_FLAG_SUCCESSFUL
        post_crc = zlib.crc32(post_entries) & 0xFFFFFFFF
        arr_size = len(pri_entries)
        arr_sectors = pri["arr_sectors"]

        raw_bak_hdr = _read_exact_at(fd, last_disk_lba * sector_size, sector_size)
        parsed_bak_hdr, _ = _parse_gpt_header_crc_only(raw_bak_hdr, sector_size=sector_size)

        if parsed_bak_hdr is not None:
            canonical_bak_arr_lba = last_disk_lba - arr_sectors
            bak_lba_field = parsed_bak_hdr["partition_entry_lba"]
            bak_lba_valid = (
                (bak_lba_field > pri_hdr["last_usable_lba"] and bak_lba_field + arr_sectors <= last_disk_lba)
                or (
                    bak_lba_field == 2
                    and bak_lba_field + arr_sectors <= pri_hdr["first_usable_lba"]
                    and canonical_bak_arr_lba > pri_hdr["last_usable_lba"]
                )
            )
            bak_hdr_matches_static = (
                parsed_bak_hdr["reserved"] == 0
                and parsed_bak_hdr["my_lba"] == last_disk_lba
                and parsed_bak_hdr["alternate_lba"] == 1
                and all(
                    parsed_bak_hdr[k] == pri_hdr[k]
                    for k in (
                        "revision",
                        "disk_guid",
                        "first_usable_lba",
                        "last_usable_lba",
                        "num_entries",
                        "entry_size",
                        "header_size",
                    )
                )
                and bak_lba_valid
            )
            if not bak_hdr_matches_static:
                print(
                    f"{log_prefix} ERROR: CRC-valid backup GPT header static geometry disagrees with primary on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1
            if parsed_bak_hdr["entries_crc32"] not in (pri_hdr["entries_crc32"], post_crc):
                print(
                    f"{log_prefix} ERROR: backup GPT entries_crc32 does not match pre- or post-update transaction on {label}",
                    file=sys.stderr,
                )
                return 1
            bak_arr_lba = canonical_bak_arr_lba if bak_lba_field == 2 else bak_lba_field
            raw_bak_entries = _read_exact_at(fd, bak_arr_lba * sector_size, arr_size)
            if len(raw_bak_entries) != arr_size:
                print(f"{log_prefix} ERROR: short read of backup GPT entry array on {label}", file=sys.stderr)
                return 1
            if (
                raw_bak_entries[:target_off] != bytes(pri_entries[:target_off])
                or raw_bak_entries[target_off + 1 :] != bytes(pri_entries[target_off + 1 :])
                or raw_bak_entries[target_off] not in (pri_entries[target_off], post_entries[target_off])
            ):
                print(
                    f"{log_prefix} ERROR: backup GPT entry array differs from primary outside booted slot successful bit on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1
        else:
            bak_arr_lba = last_disk_lba - arr_sectors
            if bak_arr_lba <= pri_hdr["last_usable_lba"]:
                print(f"{log_prefix} ERROR: cannot safely locate backup GPT entry array on {label}", file=sys.stderr)
                return 1
            raw_bak_entries = _read_exact_at(fd, bak_arr_lba * sector_size, arr_size)
            if raw_bak_entries != bytes(post_entries):
                print(
                    f"{log_prefix} ERROR: backup GPT header is corrupt and backup entry array does not match interrupted update on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1

        print(f"{log_prefix} recovering interrupted backup GPT on {label} ({bak_err})")
        new_entries = post_entries
        write_backup = True
        write_primary = True
    else:
        assert bak is not None
        bak_hdr = bak["hdr"]
        bak_entries = bak["entries"]
        bak_arr_lba = bak["arr_lba"]
        ok, target_off = _check_gpt_slot_invariants(bak, slot, label, log_prefix=log_prefix)
        if not ok:
            return 1

        raw_pri_hdr = _read_exact_at(fd, sector_size, sector_size)
        parsed_pri_hdr, _ = _parse_gpt_header_crc_only(raw_pri_hdr, sector_size=sector_size)
        arr_size = len(bak_entries)
        arr_sectors = bak["arr_sectors"]

        if not (bak_entries[target_off] & GPT_AB_FLAG_SUCCESSFUL):
            # Also recover Boundary C of an interrupted set_active_slot (backup committed active=slot,
            # primary entry array already matches backup, primary header still holds CRC-valid pre-switch CRC).
            if parsed_pri_hdr is None:
                print(
                    f"{log_prefix} ERROR: primary GPT invalid ({pri_err}) and backup does not show a committed update for slot {slot} on {label}",
                    file=sys.stderr,
                )
                return 1
            pri_hdr_matches_static = (
                parsed_pri_hdr["reserved"] == 0
                and parsed_pri_hdr["my_lba"] == 1
                and parsed_pri_hdr["alternate_lba"] == last_disk_lba
                and all(parsed_pri_hdr[k] == bak_hdr[k] for k in _GPT_STATIC_HEADER_KEYS)
                and parsed_pri_hdr["partition_entry_lba"] >= 2
                and parsed_pri_hdr["partition_entry_lba"] + arr_sectors <= bak_hdr["first_usable_lba"]
            )
            if not pri_hdr_matches_static:
                print(
                    f"{log_prefix} ERROR: CRC-valid primary GPT header static geometry disagrees with backup on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1
            pri_arr_lba = parsed_pri_hdr["partition_entry_lba"]
            raw_pri_entries = _read_exact_at(fd, pri_arr_lba * sector_size, arr_size)
            if raw_pri_entries != bytes(bak_entries):
                print(
                    f"{log_prefix} ERROR: primary GPT invalid ({pri_err}) and backup does not show a committed update for slot {slot} on {label}",
                    file=sys.stderr,
                )
                return 1
            pre_copy, div_kind = _recover_pre_transition_from_crc(bak, parsed_pri_hdr["entries_crc32"])
            if pre_copy is None or div_kind != "set_active_slot":
                print(
                    f"{log_prefix} ERROR: primary GPT invalid ({pri_err}) and backup does not show a committed update for slot {slot} on {label}",
                    file=sys.stderr,
                )
                return 1
            print(
                f"{log_prefix} recovering interrupted primary GPT header from committed set_active_slot on {label} ({pri_err})"
            )
            new_entries = bytearray(bak_entries)
            new_entries[target_off] |= GPT_AB_FLAG_SUCCESSFUL
            primary_needs_repair = True
            write_backup = True
            write_primary = True
        else:
            pre_update_entries = bytearray(bak_entries)
            pre_update_entries[target_off] &= ~GPT_AB_FLAG_SUCCESSFUL
            pre_update_crc = zlib.crc32(pre_update_entries) & 0xFFFFFFFF

            if parsed_pri_hdr is not None:
                pri_hdr_matches_static = (
                    parsed_pri_hdr["reserved"] == 0
                    and parsed_pri_hdr["my_lba"] == 1
                    and parsed_pri_hdr["alternate_lba"] == last_disk_lba
                    and all(parsed_pri_hdr[k] == bak_hdr[k] for k in _GPT_STATIC_HEADER_KEYS)
                    and parsed_pri_hdr["partition_entry_lba"] >= 2
                    and parsed_pri_hdr["partition_entry_lba"] + arr_sectors <= bak_hdr["first_usable_lba"]
                )
                if not pri_hdr_matches_static:
                    print(
                        f"{log_prefix} ERROR: CRC-valid primary GPT header static geometry disagrees with backup on {label}; refusing recovery",
                        file=sys.stderr,
                    )
                    return 1
                pri_arr_lba = parsed_pri_hdr["partition_entry_lba"]
                if parsed_pri_hdr["entries_crc32"] not in (pre_update_crc, bak_hdr["entries_crc32"]):
                    print(
                        f"{log_prefix} ERROR: primary GPT entries_crc32 does not match pre- or post-update transaction on {label}",
                        file=sys.stderr,
                    )
                    return 1
                raw_pri_entries = _read_exact_at(fd, pri_arr_lba * sector_size, arr_size)
                if len(raw_pri_entries) != arr_size:
                    print(f"{log_prefix} ERROR: short read of primary GPT entry array on {label}", file=sys.stderr)
                    return 1
                if (
                    raw_pri_entries[:target_off] != bytes(bak_entries[:target_off])
                    or raw_pri_entries[target_off + 1 :] != bytes(bak_entries[target_off + 1 :])
                    or raw_pri_entries[target_off] not in (bak_entries[target_off], pre_update_entries[target_off])
                ):
                    print(
                        f"{log_prefix} ERROR: primary GPT entry array differs from backup outside booted slot successful bit on {label}; refusing recovery",
                        file=sys.stderr,
                    )
                    return 1
            else:
                pri_arr_lba = 2
                if pri_arr_lba + arr_sectors > bak_hdr["first_usable_lba"]:
                    print(f"{log_prefix} ERROR: cannot safely locate primary GPT entry array on {label}", file=sys.stderr)
                    return 1
                raw_pri_entries = _read_exact_at(fd, pri_arr_lba * sector_size, arr_size)
                if raw_pri_entries != bytes(bak_entries):
                    print(
                        f"{log_prefix} ERROR: primary GPT header is corrupt and primary entry array does not match committed backup on {label}; refusing recovery",
                        file=sys.stderr,
                    )
                    return 1

            print(f"{log_prefix} recovering interrupted primary GPT on {label} from committed backup ({pri_err})")
            new_entries = bytearray(bak_entries)
            write_backup = False
            write_primary = True

    new_entries_crc = zlib.crc32(new_entries) & 0xFFFFFFFF
    pri_hdr_raw = _build_gpt_header_sector(
        base_hdr,
        sector_size=sector_size,
        my_lba=1,
        alternate_lba=last_disk_lba,
        partition_entry_lba=pri_arr_lba,
        entries_crc32=new_entries_crc,
    )
    bak_hdr_raw = _build_gpt_header_sector(
        base_hdr,
        sector_size=sector_size,
        my_lba=last_disk_lba,
        alternate_lba=1,
        partition_entry_lba=bak_arr_lba,
        entries_crc32=new_entries_crc,
    )

    if primary_needs_repair:
        assert bak is not None
        ok_rep, _ = _repair_primary_gpt_from_backup(
            fd,
            bak=bak,
            pri_hdr_template=base_hdr,
            pri_arr_lba=pri_arr_lba,
            sector_size=sector_size,
            total_sectors=total_sectors,
            label=label,
            log_prefix=log_prefix,
            quiet=False,
        )
        if not ok_rep:
            return 1

    if write_backup:
        ok_w, _ = _write_and_verify_gpt_region(fd, bak_arr_lba * sector_size, bytes(new_entries), "backup GPT entry array", label, log_prefix=log_prefix)
        if not ok_w:
            return 1
        ok_w, _ = _write_and_verify_gpt_region(fd, last_disk_lba * sector_size, bytes(bak_hdr_raw), "backup GPT header", label, log_prefix=log_prefix)
        if not ok_w:
            return 1

    if write_primary:
        ok_w, _ = _write_and_verify_gpt_region(fd, pri_arr_lba * sector_size, bytes(new_entries), "primary GPT entry array", label, log_prefix=log_prefix)
        if not ok_w:
            return 1
        ok_w, _ = _write_and_verify_gpt_region(fd, sector_size, bytes(pri_hdr_raw), "primary GPT header", label, log_prefix=log_prefix)
        if not ok_w:
            return 1

    post_pri, post_pri_err = _validate_gpt_copy(fd, is_primary=True, sector_size=sector_size, total_sectors=total_sectors)
    post_bak, post_bak_err = _validate_gpt_copy(fd, is_primary=False, sector_size=sector_size, total_sectors=total_sectors)
    if post_pri is None or post_bak is None or post_pri["entries"] != post_bak["entries"]:
        print(
            f"{log_prefix} ERROR: post-write GPT verification failed on {label} ({post_pri_err}; {post_bak_err})",
            file=sys.stderr,
        )
        return 1

    print(f"{log_prefix} marked gpt-ab slot {slot} successful=1 (entries_crc=0x{new_entries_crc:08x}, verified)")
    return 0


def mark_gpt_ab(
    slot: int,
    boot_device: str,
    inspect_only: bool,
    *,
    log_prefix: str = "[headless-boot-ok]",
) -> int:
    boot_a = find_unique_part_block_device("boot_a", boot_device=boot_device, log_prefix=log_prefix)
    boot_b = find_unique_part_block_device("boot_b", boot_device=boot_device, log_prefix=log_prefix)
    if boot_a is None or boot_b is None:
        return 1

    disk_a = find_parent_disk_for_part(boot_a)
    disk_b = find_parent_disk_for_part(boot_b)
    if disk_a is None or disk_b is None:
        print(f"{log_prefix} ERROR: could not resolve parent disk for {boot_a}/{boot_b}", file=sys.stderr)
        return 1
    if disk_a != disk_b:
        print(
            f"{log_prefix} ERROR: boot_a ({disk_a}) and boot_b ({disk_b}) reside on different disks",
            file=sys.stderr,
        )
        return 1

    fd = os.open(str(disk_a), _open_flags(writable=not inspect_only))
    try:
        st = os.fstat(fd)
        if not stat.S_ISBLK(st.st_mode):
            print(f"{log_prefix} ERROR: {disk_a} is not a block device", file=sys.stderr)
            return 1

        _lock_fd(fd, shared=inspect_only)
        sector_size = detect_gpt_sector_size(fd, disk_path=disk_a)
        if sector_size is None:
            print(f"{log_prefix} ERROR: could not determine GPT sector size on {disk_a}", file=sys.stderr)
            return 1
        return mark_gpt_ab_fd(
            fd,
            slot=slot,
            inspect_only=inspect_only,
            sector_size=sector_size,
            label=str(disk_a),
            log_prefix=log_prefix,
        )
    finally:
        _unlock_fd(fd)
        os.close(fd)


def set_active_slot_gpt_ab_fd(
    fd: int,
    target_slot: int,
    *,
    sector_size: int,
    current_slot: int | None = None,
    tries: int = 3,
    allow_unconfirmed_current: bool = False,
    preserve_target_successful: bool = False,
    dry_run: bool = False,
    label: str = "<disk>",
    on_before_write: Callable[[], None] | None = None,
    write_outcome: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Switch active A/B slot on Qualcomm GPT `boot_a`/`boot_b` attributes (backup then primary)."""
    if write_outcome is not None:
        write_outcome["state"] = "not_written"
    try:
        tgt = normalize_slot(target_slot)
    except ValueError as exc:
        return False, str(exc)
    if not isinstance(tries, int) or isinstance(tries, bool) or not (1 <= tries <= 7):
        return False, f"invalid tries={tries!r} (expected integer 1..7)"

    disk_size = get_block_device_size(fd)
    if disk_size < sector_size * 6 or (disk_size % sector_size) != 0:
        return False, f"invalid disk size {disk_size} for sector_size={sector_size} on {label}"
    total_sectors = disk_size // sector_size
    last_disk_lba = total_sectors - 1

    pri, pri_err = _validate_gpt_copy(fd, is_primary=True, sector_size=sector_size, total_sectors=total_sectors)
    bak, bak_err = _validate_gpt_copy(fd, is_primary=False, sector_size=sector_size, total_sectors=total_sectors)

    if pri is None and bak is None:
        return False, f"both GPT copies invalid on {label}: {pri_err}; {bak_err}"

    recovery_note = ""
    div_kind: str | None = None
    pre_copy: dict[str, Any] | None = None
    committed_copy: dict[str, Any]
    primary_needs_repair = False
    pri_arr_lba: int
    bak_arr_lba: int
    pri_hdr_template: dict[str, Any]
    bak_hdr_template: dict[str, Any]

    if pri is not None and bak is not None:
        for k in _GPT_STATIC_HEADER_KEYS:
            if pri["hdr"][k] != bak["hdr"][k]:
                return False, f"primary and backup GPT {k} disagree on {label}"
        pri_arr_lba = pri["arr_lba"]
        bak_arr_lba = bak["arr_lba"]
        pri_hdr_template = pri["hdr"]
        bak_hdr_template = bak["hdr"]

        if pri["entries"] == bak["entries"]:
            committed_copy = pri
        else:
            div_kind, div_err = _classify_gpt_ab_divergence(pri, bak)
            if div_kind is None:
                return False, f"primary and backup GPT entry arrays differ on {label} ({div_err}); refusing slot switch"
            pre_copy = pri
            committed_copy = bak
            primary_needs_repair = True
            recovery_note = f", recovered interrupted GPT {div_kind} transition"
    elif pri is not None and bak is None:
        # Boundary A recovery: primary is valid, backup entry array was written before backup header updated.
        bak_cand, cand_kind, bak_arr_lba = _detect_gpt_boundary_a(
            fd,
            pri=pri,
            sector_size=sector_size,
            last_disk_lba=last_disk_lba,
        )
        if bak_cand is None or cand_kind is None:
            return False, f"backup GPT invalid on {label}: {bak_err}"
        pri_hdr = pri["hdr"]
        pri_arr_lba = pri["arr_lba"]
        pri_hdr_template = pri_hdr
        bak_hdr_template = pri_hdr
        committed_copy = pri
        recovery_note = f", recovered interrupted backup GPT {cand_kind} write"
    else:
        # Boundary C recovery: backup is committed, primary entry array already matches backup before primary header updated.
        assert bak is not None
        pre_copy, div_kind, pri_arr_lba = _detect_gpt_boundary_c(
            fd,
            bak=bak,
            sector_size=sector_size,
            last_disk_lba=last_disk_lba,
        )
        if pre_copy is None or div_kind is None:
            return False, f"primary GPT invalid on {label}: {pri_err}"
        bak_hdr = bak["hdr"]
        bak_arr_lba = bak["arr_lba"]
        pri_hdr_template = bak_hdr
        bak_hdr_template = bak_hdr
        committed_copy = bak
        primary_needs_repair = True
        recovery_note = f", recovered interrupted primary GPT {div_kind} header write"

    slots, active_slots = _extract_gpt_slots(committed_copy)
    if len(active_slots) != 1:
        return False, f"GPT ({label}) has ambiguous active slots {active_slots}"
    on_disk_active = active_slots[0]

    # Check if we are retrying the exact interrupted set_active_slot transition (pre_copy had cur active,
    # committed backup already switched active -> tgt).
    retrying_interrupted_switch = False
    base_for_compute = committed_copy
    if pre_copy is not None and div_kind == "set_active_slot" and current_slot is not None:
        pre_slots, pre_active = _extract_gpt_slots(pre_copy)
        req_cur = normalize_slot(current_slot)
        if pre_active == [req_cur] and on_disk_active == tgt and tgt != req_cur:
            cur_state = pre_slots[slot_to_name(req_cur)]
            if cur_state["unbootable"]:
                return False, f"GPT ({label}) current slot {slot_to_name(req_cur)} is unbootable"
            if not cur_state["successful"] and not allow_unconfirmed_current:
                return False, (
                    f"GPT ({label}) current slot {slot_to_name(req_cur)} is not marked successful=1 "
                    f"(refusing slot switch without confirmed rollback slot)"
                )
            retrying_interrupted_switch = True
            base_for_compute = pre_copy

    if not retrying_interrupted_switch:
        cur = normalize_slot(current_slot) if current_slot is not None else on_disk_active
        if tgt != cur:
            if on_disk_active != cur:
                return False, f"GPT ({label}) on-disk active slot {on_disk_active} != current slot {cur}"
            cur_state = slots[slot_to_name(cur)]
            if cur_state["unbootable"]:
                return False, f"GPT ({label}) current slot {slot_to_name(cur)} is unbootable"
            if not cur_state["successful"] and not allow_unconfirmed_current:
                return False, (
                    f"GPT ({label}) current slot {slot_to_name(cur)} is not marked successful=1 "
                    f"(refusing slot switch without confirmed rollback slot)"
                )

    entry_size = base_for_compute["hdr"]["entry_size"]
    slot_indices = base_for_compute["slot_indices"]
    new_entries, keep_successful = _compute_gpt_ab_entries(
        base_for_compute["entries"],
        entry_size=entry_size,
        slot_indices=slot_indices,
        tgt=tgt,
        tries=tries,
        preserve_target_successful=preserve_target_successful,
    )
    mode_note = "preserved successful=1" if keep_successful else f"tries={tries}"

    if dry_run:
        return True, f"[dry-run] would set gpt-ab ({label}) active slot -> {slot_to_name(tgt)} ({mode_note}{recovery_note})"

    if on_before_write is not None:
        on_before_write()
    if write_outcome is not None:
        write_outcome["state"] = "unconfirmed"

    new_entries_crc = zlib.crc32(new_entries) & 0xFFFFFFFF
    pri_hdr_raw = _build_gpt_header_sector(
        pri_hdr_template,
        sector_size=sector_size,
        my_lba=1,
        alternate_lba=last_disk_lba,
        partition_entry_lba=pri_arr_lba,
        entries_crc32=new_entries_crc,
    )
    bak_hdr_raw = _build_gpt_header_sector(
        bak_hdr_template,
        sector_size=sector_size,
        my_lba=last_disk_lba,
        alternate_lba=1,
        partition_entry_lba=bak_arr_lba,
        entries_crc32=new_entries_crc,
    )

    # If backup is already valid and byte-identical to desired new_entries, only sync primary!
    backup_already_committed = bak is not None and bytes(bak["entries"]) == bytes(new_entries)
    backup_durable = bool(backup_already_committed and not primary_needs_repair)

    # Whenever Boundary B or Boundary C is detected (backup valid & committed, primary stale/mismatched),
    # FIRST repair, fsync, and read-back verify the primary GPT from the committed backup GPT so BOTH
    # copies are 100% valid & identical on disk BEFORE touching the backup GPT for a new/reverse switch!
    if primary_needs_repair:
        assert bak is not None
        try:
            ok_rep, err_rep = _repair_primary_gpt_from_backup(
                fd,
                bak=bak,
                pri_hdr_template=pri_hdr_template,
                pri_arr_lba=pri_arr_lba,
                sector_size=sector_size,
                total_sectors=total_sectors,
                label=label,
                quiet=True,
            )
        except OSError as exc:
            ok_rep, err_rep = False, f"primary GPT repair failed on {label}: {exc}"
        if not ok_rep:
            return False, err_rep
        if backup_already_committed:
            backup_durable = True

    write_ops: list[tuple[int, bytes, str]] = []
    if not backup_already_committed:
        write_ops.append((bak_arr_lba * sector_size, bytes(new_entries), "backup GPT entry array"))
        write_ops.append((last_disk_lba * sector_size, bytes(bak_hdr_raw), "backup GPT header"))
        write_ops.append((pri_arr_lba * sector_size, bytes(new_entries), "primary GPT entry array"))
        write_ops.append((sector_size, bytes(pri_hdr_raw), "primary GPT header"))
    elif not primary_needs_repair:
        write_ops.append((pri_arr_lba * sector_size, bytes(new_entries), "primary GPT entry array"))
        write_ops.append((sector_size, bytes(pri_hdr_raw), "primary GPT header"))

    for offset, payload, what in write_ops:
        try:
            ok_w, err_w = _write_and_verify_gpt_region(fd, offset, payload, what, label, quiet=True)
        except OSError as exc:
            ok_w, err_w = False, f"{what} write/sync/verify failed on {label}: {exc}"
        if not ok_w:
            if backup_durable and write_outcome is not None:
                # Backup GPT (entry array + header) was already fsync'd & read-back verified
                # for target_slot; Boundary B/C recovery can safely repair primary from backup.
                write_outcome["state"] = "gpt_backup_committed"
            return False, err_w
        if what == "backup GPT header":
            backup_durable = True

    post_pri, post_pri_err = _validate_gpt_copy(fd, is_primary=True, sector_size=sector_size, total_sectors=total_sectors)
    post_bak, post_bak_err = _validate_gpt_copy(fd, is_primary=False, sector_size=sector_size, total_sectors=total_sectors)
    if post_pri is None or post_bak is None or post_pri["entries"] != post_bak["entries"]:
        return False, f"post-write GPT verification failed on {label} ({post_pri_err}; {post_bak_err})"

    if write_outcome is not None:
        write_outcome["state"] = "committed"
    return (
        True,
        f"set gpt-ab ({label}) active slot -> {slot_to_name(tgt)} "
        f"({mode_note}, entries_crc=0x{new_entries_crc:08x}, verified{recovery_note})",
    )


# ---------------------------------------------------------------------------
# Unified High-Level API (inspect, mark_successful, set_active_slot)
# ---------------------------------------------------------------------------


def _resolve_backend_device(
    backend: str,
    boot_device: str,
    *,
    sys_block: pathlib.Path = pathlib.Path("/sys/class/block"),
    dev_root: pathlib.Path = pathlib.Path("/dev"),
    quiet: bool = True,
) -> tuple[pathlib.Path | None, str]:
    if backend == "devinfo":
        dev = find_unique_part_block_device("devinfo", boot_device=boot_device, sys_block=sys_block, dev_root=dev_root, quiet=quiet)
        if dev is None:
            return None, f"partition PARTNAME=devinfo{f' on {boot_device}' if boot_device else ''} not found"
        return dev, "ok"
    if backend == "bcb":
        dev = find_unique_part_block_device("misc", boot_device=boot_device, sys_block=sys_block, dev_root=dev_root, quiet=quiet)
        if dev is None:
            return None, f"partition PARTNAME=misc{f' on {boot_device}' if boot_device else ''} not found"
        return dev, "ok"
    if backend == "gpt-ab":
        boot_a = find_unique_part_block_device("boot_a", boot_device=boot_device, sys_block=sys_block, dev_root=dev_root, quiet=quiet)
        boot_b = find_unique_part_block_device("boot_b", boot_device=boot_device, sys_block=sys_block, dev_root=dev_root, quiet=quiet)
        if boot_a is None or boot_b is None:
            return None, f"partitions boot_a/boot_b{f' on {boot_device}' if boot_device else ''} not found"
        disk_a = find_parent_disk_for_part(boot_a, sys_block=sys_block, dev_root=dev_root)
        disk_b = find_parent_disk_for_part(boot_b, sys_block=sys_block, dev_root=dev_root)
        if disk_a is None or disk_b is None:
            return None, f"could not resolve parent disk for {boot_a}/{boot_b}"
        if disk_a != disk_b:
            return None, f"boot_a ({disk_a}) and boot_b ({disk_b}) reside on different disks"
        return disk_a, "ok"
    return None, f"unsupported backend '{backend}'"


def inspect(
    backend: str,
    *,
    boot_device: str = "",
    device_path: pathlib.Path | None = None,
    boot_lun_path: pathlib.Path | None = None,
    require_blkdev: bool = True,
    sys_block: pathlib.Path = pathlib.Path("/sys/class/block"),
    dev_root: pathlib.Path = pathlib.Path("/dev"),
) -> dict[str, Any]:
    """Read-only inspection of A/B bootctrl metadata across devinfo, gpt-ab, or bcb."""
    if backend == "none":
        return {
            "backend": "none",
            "device": None,
            "valid": False,
            "error": "bootctrl backend is disabled (none)",
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }
    if backend not in SUPPORTED_BACKENDS:
        return {
            "backend": backend,
            "device": None,
            "valid": False,
            "error": f"unsupported backend '{backend}'",
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }

    dev = device_path
    if dev is None:
        dev, err = _resolve_backend_device(backend, boot_device, sys_block=sys_block, dev_root=dev_root, quiet=True)
        if dev is None:
            return {
                "backend": backend,
                "device": None,
                "valid": False,
                "error": err,
                "active_slot": None,
                "active_suffix": None,
                "slots": {},
                "meta": {},
            }

    try:
        fd = os.open(str(dev), _open_flags(writable=False))
    except OSError as exc:
        return {
            "backend": backend,
            "device": str(dev),
            "valid": False,
            "error": f"failed to open {dev}: {exc}",
            "active_slot": None,
            "active_suffix": None,
            "slots": {},
            "meta": {},
        }

    try:
        st = os.fstat(fd)
        if require_blkdev and not stat.S_ISBLK(st.st_mode):
            return {
                "backend": backend,
                "device": str(dev),
                "valid": False,
                "error": f"{dev} is not a block device",
                "active_slot": None,
                "active_suffix": None,
                "slots": {},
                "meta": {},
            }
        _lock_fd(fd, shared=True)
        if backend == "devinfo":
            res = inspect_devinfo_fd(fd, label=str(dev))
            if res.get("valid") and (boot_device or boot_lun_path is not None):
                meta = res.setdefault("meta", {})
                try:
                    _wpath, vpath = _resolve_devinfo_boot_lun_paths(
                        boot_device,
                        sys_block=sys_block,
                        boot_lun_path=boot_lun_path,
                    )
                except OSError as exc:
                    meta["boot_lun_consistent"] = False
                    meta["boot_lun_error"] = (
                        f"UFS boot_lun_enabled discovery failed for {boot_device or '<unset>'}: {exc}"
                    )
                    return res
                if vpath is None:
                    if require_blkdev or boot_lun_path is not None:
                        meta["boot_lun_consistent"] = False
                        meta["boot_lun_error"] = (
                            f"UFS boot_lun_enabled sysfs node not found for {boot_device or '<unset>'}"
                        )
                else:
                    meta["boot_lun_path"] = str(vpath)
                    lun_val, lun_err = _read_boot_lun_value(vpath)
                    if lun_err is not None:
                        meta["boot_lun_consistent"] = False
                        meta["boot_lun_error"] = lun_err
                    elif lun_val not in (1, 2):
                        meta["boot_lun_enabled"] = lun_val
                        meta["boot_lun_consistent"] = False
                        meta["boot_lun_error"] = (
                            f"invalid UFS boot_lun_enabled value {lun_val!r} at {vpath} (expected 1 or 2)"
                        )
                    else:
                        meta["boot_lun_enabled"] = lun_val
                        lun_slot = lun_val - 1
                        meta["boot_lun_slot"] = lun_slot
                        devinfo_active = res.get("active_slot")
                        if devinfo_active in (0, 1) and lun_slot != devinfo_active:
                            meta["boot_lun_consistent"] = False
                            meta["boot_lun_error"] = (
                                f"UFS boot_lun_enabled={lun_val} (slot {slot_to_name(lun_slot)}) "
                                f"disagrees with devinfo active slot {slot_to_name(devinfo_active)}"
                            )
                        else:
                            meta["boot_lun_consistent"] = True
            return res
        if backend == "bcb":
            return inspect_bcb_fd(fd, label=str(dev))
        sector_size = detect_gpt_sector_size(fd, disk_path=dev if require_blkdev else None)
        if sector_size is None:
            return {
                "backend": "gpt-ab",
                "device": str(dev),
                "valid": False,
                "error": f"could not determine GPT sector size on {dev}",
                "active_slot": None,
                "active_suffix": None,
                "slots": {},
                "meta": {},
            }
        return inspect_gpt_ab_fd(fd, sector_size=sector_size, label=str(dev))
    finally:
        _unlock_fd(fd)
        os.close(fd)


def mark_successful(
    slot: int | str,
    *,
    backend: str,
    boot_device: str = "",
    allow_bootloaders: str = "",
    bootloader: str | None = None,
    allow_unverified_bootloader: bool = False,
    inspect_only: bool = False,
    log_prefix: str = "[headless-bootctrl]",
) -> int:
    """Mark the booted slot successful on the configured backend."""
    if backend == "none":
        return 0
    if backend not in SUPPORTED_BACKENDS:
        print(f"{log_prefix} ERROR: unsupported backend '{backend}'", file=sys.stderr)
        return 1
    try:
        slot_idx = normalize_slot(slot)
    except ValueError as exc:
        print(f"{log_prefix} ERROR: {exc}", file=sys.stderr)
        return 1

    if backend in ("devinfo", "gpt-ab", "bcb") and not inspect_only:
        bl = bootloader if bootloader is not None else read_bootloader_version(log_prefix=log_prefix)
        bl_ok, bl_reason = check_bootloader_allowlist(
            allow_bootloaders,
            bl,
            allow_unverified=allow_unverified_bootloader,
        )
        if not bl_ok:
            print(f"{log_prefix} ERROR: {bl_reason}", file=sys.stderr)
            return 1

    if backend == "devinfo":
        return mark_devinfo(slot_idx, boot_device=boot_device, inspect_only=inspect_only, log_prefix=log_prefix)
    if backend == "gpt-ab":
        return mark_gpt_ab(slot_idx, boot_device=boot_device, inspect_only=inspect_only, log_prefix=log_prefix)
    return mark_bcb(slot_idx, boot_device=boot_device, inspect_only=inspect_only, log_prefix=log_prefix)


def set_active_slot(
    target_slot: int | str,
    tries: int = 3,
    *,
    backend: str | None = None,
    boot_device: str | None = None,
    allow_bootloaders: str | None = None,
    allow_slot_switch: bool | str | None = None,
    bootloader: str | None = None,
    current_slot: int | str | None = None,
    allow_unconfirmed_current: bool = False,
    preserve_target_successful: bool = False,
    allow_unverified_bootloader: bool = False,
    dry_run: bool = False,
    device_path: pathlib.Path | None = None,
    boot_lun_path: pathlib.Path | None = None,
    require_blkdev: bool = True,
    sys_block: pathlib.Path = pathlib.Path("/sys/class/block"),
    dev_root: pathlib.Path = pathlib.Path("/dev"),
    on_before_write: Callable[[], None] | None = None,
    write_outcome: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Atomically set the active A/B slot with allowlist gate, flock(LOCK_EX), O_DSYNC, fsync, and read-back verify."""
    if write_outcome is not None:
        write_outcome["state"] = "not_written"
    cfg = (
        read_config()
        if (backend is None or boot_device is None or allow_bootloaders is None or allow_slot_switch is None)
        else {}
    )
    eff_backend = backend if backend is not None else cfg.get("BOOTCTRL_BACKEND", "none")
    eff_boot_dev = boot_device if boot_device is not None else cfg.get("BOOT_DEVICE", "")
    eff_allow_bl = allow_bootloaders if allow_bootloaders is not None else cfg.get("BOOTCTRL_ALLOW_BOOTLOADERS", "")
    eff_allow_switch = (
        slot_switch_allowed(allow_slot_switch)
        if allow_slot_switch is not None
        else slot_switch_allowed(cfg.get("BOOTCTRL_ALLOW_SLOT_SWITCH", "1"))
    )

    if eff_backend == "none":
        return False, "bootctrl backend is 'none'; cannot switch active A/B slot"
    if eff_backend not in SUPPORTED_BACKENDS:
        return False, f"unsupported bootctrl backend '{eff_backend}'"
    if not eff_allow_switch:
        return False, "BOOTCTRL_ALLOW_SLOT_SWITCH is disabled; refusing A/B slot switch (mark-boot-ok only)"

    try:
        tgt = normalize_slot(target_slot)
    except ValueError as exc:
        return False, str(exc)

    cur_idx: int | None = None
    if current_slot is not None:
        try:
            cur_idx = normalize_slot(current_slot)
        except ValueError as exc:
            return False, str(exc)

    bl = bootloader if bootloader is not None else read_bootloader_version()
    bl_ok, bl_reason = check_bootloader_allowlist(
        eff_allow_bl,
        bl,
        allow_unverified=allow_unverified_bootloader,
    )
    if not bl_ok:
        return False, bl_reason

    dev = device_path
    if dev is None:
        dev, err = _resolve_backend_device(eff_backend, eff_boot_dev, sys_block=sys_block, dev_root=dev_root, quiet=True)
        if dev is None:
            return False, err

    try:
        fd = os.open(str(dev), _open_flags(writable=not dry_run))
    except OSError as exc:
        return False, f"failed to open {dev}: {exc}"

    try:
        st = os.fstat(fd)
        if require_blkdev and not stat.S_ISBLK(st.st_mode):
            return False, f"{dev} is not a block device"

        _lock_fd(fd, shared=dry_run)
        if eff_backend == "devinfo":
            try:
                lun_w, lun_v = _resolve_devinfo_boot_lun_paths(
                    eff_boot_dev,
                    sys_block=sys_block,
                    boot_lun_path=boot_lun_path,
                )
            except OSError as exc:
                return False, f"UFS boot_lun_enabled discovery failed for {eff_boot_dev or '<unset>'}: {exc}"
            return set_active_slot_devinfo_fd(
                fd,
                tgt,
                current_slot=cur_idx,
                tries=tries,
                allow_unconfirmed_current=allow_unconfirmed_current,
                preserve_target_successful=preserve_target_successful,
                dry_run=dry_run,
                label=str(dev),
                boot_lun_write_path=lun_w,
                boot_lun_verify_path=lun_v,
                require_boot_lun=bool(require_blkdev or boot_lun_path is not None),
                on_before_write=on_before_write,
                write_outcome=write_outcome,
            )
        if eff_backend == "bcb":
            return set_active_slot_bcb_fd(
                fd,
                tgt,
                current_slot=cur_idx,
                tries=tries,
                allow_unconfirmed_current=allow_unconfirmed_current,
                preserve_target_successful=preserve_target_successful,
                dry_run=dry_run,
                label=str(dev),
                on_before_write=on_before_write,
                write_outcome=write_outcome,
            )
        sector_size = detect_gpt_sector_size(fd, disk_path=dev if require_blkdev else None)
        if sector_size is None:
            return False, f"could not determine GPT sector size on {dev}"
        return set_active_slot_gpt_ab_fd(
            fd,
            tgt,
            sector_size=sector_size,
            current_slot=cur_idx,
            tries=tries,
            allow_unconfirmed_current=allow_unconfirmed_current,
            preserve_target_successful=preserve_target_successful,
            dry_run=dry_run,
            label=str(dev),
            on_before_write=on_before_write,
            write_outcome=write_outcome,
        )
    finally:
        _unlock_fd(fd)
        os.close(fd)
