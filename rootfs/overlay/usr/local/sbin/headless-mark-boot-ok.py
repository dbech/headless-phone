#!/usr/bin/env python3
"""Inspect or mark the active Android A/B slot as boot-successful.

Supported backends (configured via /etc/headless-phone/bootctrl.conf):
  - `devinfo`: Google Tensor Pixel (gs101/gs201/zuma+) `devinfo` partition
    (`DEVINFO_MAGIC="DEVI"`, major version 3, minor >= 3, `devinfo_ab_slot_data_t`
    at offset 0x30/0x34). Verified live on `raven` (`slider-17.0-15681480`):
    while this tool does not write to `/sys/kernel/boot_control/blow_ar`, setting
    `DEVINFO_FLAG_SUCCESSFUL` causes ABL on the next boot to advance the
    device-wide, one-way anti-rollback counters to the booted bootloader's level
    (observed `ap-ar-ns` 5->6, `ap-ar-s` 2->3), reaching the same end state as
    stock Android/GrapheneOS BootControl. Once committed, bootloaders or factory
    images below that level will no longer boot on either slot. Keep both A/B
    slots on the same pinned bootloader and gate writes with
    `BOOTCTRL_ALLOW_BOOTLOADERS`.
  - `gpt-ab`: Qualcomm AOSP GPT partition-attribute A/B backend (`boot_a`/`boot_b`
    entries on the UFS/eMMC LUN GPT: bit 50 ACTIVE, bit 54 BOOT_SUCCESSFUL,
    bit 55 UNBOOTABLE, bits 48..49 PRIORITY, bits 51..53 TRIES_REMAINING).
    Validates both primary and backup GPT headers + partition entry arrays
    (CRC32 + exact equality), updates backup then primary atomically with
    read-back verification, and gates writes with `BOOTCTRL_ALLOW_BOOTLOADERS`.
  - `bcb`: Standard AOSP `misc` partition BCB (`struct bootloader_control` at
    offset 2048, magic `0x42414342` + CRC32).
  - `none`: Read-only / disabled (safe default until verified on hardware).

Exit codes:
  - 0: Slot inspected or marked successful (or backend=none).
  - 75 (EX_TEMPFAIL): Network/SSH not yet ready; systemd unit retries.
  - 1: Permanent configuration, guard, bootloader-allowlist, or I/O error.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pathlib
import re
import stat
import struct
import subprocess
import sys
import time
import zlib

EXIT_DEFERRED = 75  # sysexits.h EX_TEMPFAIL: retryable offline deferral

# AOSP misc BCB constants
BCB_OFFSET = 2048
BCB_SIZE = 32
BOOT_CTRL_MAGIC = 0x42414342
BOOT_CTRL_VERSION = 1

# Google Tensor GS101+ devinfo constants (AOSP hardware/google/pixel DevInfo.h)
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
GPT_AB_FLAG_ACTIVE = 1 << 2               # bit 50 (0x04)
GPT_AB_TRIES_SHIFT = 3                    # bits 51..53
GPT_AB_TRIES_MASK = 0x07
GPT_AB_FLAG_SUCCESSFUL = 1 << 6           # bit 54 (0x40)
GPT_AB_FLAG_UNBOOTABLE = 1 << 7           # bit 55 (0x80)
BLKSSZGET = 0x1268                        # Linux ioctl: logical block (sector) size

SLOT_SUFFIX_RE = re.compile(r'(?:^|\s)androidboot\.slot_suffix\s*=\s*"?([^"\s]+)"?(?=$|\s)')
BOOTLOADER_RE = re.compile(r'(?:^|\s)androidboot\.bootloader\s*=\s*"?([^"\s]+)"?(?=$|\s)')

# Virtual/container/overlay interfaces ignored during the routerless fallback check
# (when no default route exists). Docker default bridges are `docker*` and `br-<12 hex>`.
DOCKER_BRIDGE_RE = re.compile(r"^br-[0-9a-f]{12}$")
VIRTUAL_IFACE_PREFIXES = (
    "docker",
    "veth",
    "cni",
    "flannel",
    "lxcbr",
    "virbr",
    "podman",
    "nerdctl",
    "wg",
    "tailscale",
    "zt",
    "dummy",
    "kube",
)


def parse_slot_suffix_text(text: str) -> set[str]:
    """Extract all androidboot.slot_suffix values from cmdline/bootconfig text."""
    return {m.group(1) for m in SLOT_SUFFIX_RE.finditer(text)}


def parse_bootloader_text(text: str) -> set[str]:
    """Extract all androidboot.bootloader values from cmdline/bootconfig text."""
    return {m.group(1) for m in BOOTLOADER_RE.finditer(text)}


def read_slot_suffix(sources: tuple[str, ...] = ("/proc/cmdline", "/proc/bootconfig")) -> str | None:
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
        print(f"[headless-boot-ok] ERROR: conflicting slot_suffix values across sources: {sorted(found)}", file=sys.stderr)
        return None
    val = next(iter(found))
    if val not in ("_a", "_b"):
        print(f"[headless-boot-ok] ERROR: invalid slot_suffix value: {val!r}", file=sys.stderr)
        return None
    return val


def read_bootloader_version(sources: tuple[str, ...] = ("/proc/cmdline", "/proc/bootconfig")) -> str | None:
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
        print(f"[headless-boot-ok] ERROR: conflicting bootloader values across sources: {sorted(found)}", file=sys.stderr)
        return None
    return next(iter(found))


def read_config() -> dict[str, str]:
    cfg: dict[str, str] = {
        "BOOTCTRL_BACKEND": "none",
        "BOOT_DEVICE": "",
        "BOOTCTRL_ALLOW_BOOTLOADERS": "",
    }
    path = pathlib.Path("/etc/headless-phone/bootctrl.conf")
    if not path.is_file():
        return cfg
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def find_unique_part_block_device(partname: str, boot_device: str = "") -> pathlib.Path | None:
    """Locate the unique internal block partition with GPT PARTNAME == partname."""
    matches: list[pathlib.Path] = []
    sys_block = pathlib.Path("/sys/class/block")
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
        cand = pathlib.Path("/dev") / kv["DEVNAME"]
        if cand.exists():
            matches.append(cand)

    if len(matches) == 0:
        print(
            f"[headless-boot-ok] ERROR: partition PARTNAME={partname}"
            f"{f' on {boot_device}' if boot_device else ''} not found",
            file=sys.stderr,
        )
        return None
    if len(matches) > 1:
        print(
            f"[headless-boot-ok] ERROR: ambiguous PARTNAME={partname} matches: {[str(m) for m in matches]}",
            file=sys.stderr,
        )
        return None
    return matches[0]


def _is_virtual_non_uplink(ifname: str) -> bool:
    base = ifname.split("@", 1)[0]
    if base == "lo" or DOCKER_BRIDGE_RE.match(base):
        return True
    return base.startswith(VIRTUAL_IFACE_PREFIXES)


def _extract_ready_interfaces(
    addr_json: list[dict],
    default_route_devs: set[str],
) -> tuple[list[tuple[str, str]], str]:
    """Return ([(ifname, addr), ...], mode_label) for interfaces with carrier + usable global IP.

    Primary mode: interfaces owning a main-table IPv4/IPv6 default route with LOWER_UP.
    Fallback mode (only when no default route exists, e.g. isolated static-IP LAN):
    non-virtual interfaces with LOWER_UP and a usable global IP.
    """
    use_default = bool(default_route_devs)
    ready: list[tuple[str, str]] = []
    for entry in addr_json:
        ifname = str(entry.get("ifname") or "")
        if not ifname or ifname == "lo":
            continue
        flags = set(entry.get("flags") or [])
        if "LOWER_UP" not in flags:
            continue
        if use_default:
            if ifname not in default_route_devs:
                continue
        else:
            if _is_virtual_non_uplink(ifname):
                continue

        for ai in entry.get("addr_info") or []:
            if not isinstance(ai, dict):
                continue
            local = ai.get("local")
            if not local or ai.get("scope") != "global":
                continue
            if ai.get("tentative") or ai.get("dadfailed"):
                continue
            ready.append((ifname, str(local)))
    return ready, ("default-route uplink" if use_default else "carrier-up non-virtual link")


def check_network_and_ssh_ready() -> tuple[bool, str]:
    """Require ssh.service active AND a usable global IP on a carrier-up uplink."""
    ssh = subprocess.run(["systemctl", "is-active", "--quiet", "ssh.service"], check=False)
    if ssh.returncode != 0:
        return False, "ssh.service is not active"

    default_devs: set[str] = set()
    for family_flag in ("-4", "-6"):
        r_res = subprocess.run(
            ["ip", family_flag, "-j", "route", "show", "default"],
            capture_output=True,
            text=True,
            check=False,
        )
        if r_res.returncode != 0:
            continue
        try:
            routes = json.loads(r_res.stdout or "[]")
        except json.JSONDecodeError:
            continue
        for route in routes:
            if isinstance(route, dict) and route.get("dev"):
                default_devs.add(str(route["dev"]))

    ip_res = subprocess.run(
        ["ip", "-j", "addr", "show", "scope", "global"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ip_res.returncode != 0:
        return False, f"ip addr probe failed (rc={ip_res.returncode})"
    try:
        addr_json = json.loads(ip_res.stdout or "[]")
    except json.JSONDecodeError as exc:
        return False, f"ip addr JSON parse failed: {exc}"

    ready, mode = _extract_ready_interfaces(addr_json, default_devs)
    if not ready:
        return False, f"no usable global IP on a {mode} (refusing to mark offline boot successful)"
    ifaces = sorted({iface for iface, _ in ready})
    return True, f"{len(ready)} global address(es) active on {','.join(ifaces)} ({mode})"


def wait_for_network_and_ssh_ready(wait_seconds: int) -> tuple[bool, str]:
    """Poll ssh.service + uplink IP up to `wait_seconds` (handles optional Wi-Fi/DHCP settle)."""
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        ready, reason = check_network_and_ssh_ready()
        if ready or time.monotonic() >= deadline:
            return ready, reason
        time.sleep(1.0)


def validate_devinfo_bytes(raw: bytes, slot: int) -> tuple[bool, str]:
    """Validate 128-byte GS101 devinfo record and enforce strict slot invariants."""
    if len(raw) != DEVINFO_SIZE:
        return False, f"short devinfo buffer ({len(raw)}/{DEVINFO_SIZE})"
    magic, ver_major, ver_minor = struct.unpack_from("<IHH", raw, 0)
    if magic != DEVINFO_MAGIC:
        return False, f"devinfo magic mismatch (0x{magic:08x} != 0x{DEVINFO_MAGIC:08x})"
    if ver_major != DEVINFO_EXPECTED_MAJOR or ver_minor < DEVINFO_MIN_MINOR:
        return False, (
            f"unsupported devinfo version {ver_major}.{ver_minor} "
            f"(require {DEVINFO_EXPECTED_MAJOR}.{DEVINFO_MIN_MINOR}+)"
        )

    active_slots = []
    for idx in (0, 1):
        off = DEVINFO_AB_OFFSET + (idx * 4)
        if raw[off + 1] & DEVINFO_FLAG_ACTIVE:
            active_slots.append(idx)

    if active_slots != [slot]:
        return False, f"devinfo active slots {active_slots} do not uniquely match booted slot {slot}"

    slot_flags = raw[DEVINFO_AB_OFFSET + (slot * 4) + 1]
    if slot_flags & DEVINFO_FLAG_UNBOOTABLE:
        return False, f"devinfo slot {slot} is marked unbootable"
    return True, f"v{ver_major}.{ver_minor}"


def check_bootloader_allowlist(
    allowlist_csv: str,
    bootloader: str | None,
    allow_unverified: bool = False,
) -> tuple[bool, str]:
    """Verify running androidboot.bootloader against configured allowlist before devinfo write."""
    allowed = [item.strip() for item in allowlist_csv.split(",") if item.strip()]
    if allow_unverified:
        return True, f"bootloader allowlist bypassed (--allow-unverified-bootloader; running={bootloader or '<unknown>'})"
    if not allowed:
        return False, "BOOTCTRL_ALLOW_BOOTLOADERS is empty; refusing devinfo write without verified bootloader allowlist"
    if not bootloader:
        return False, "androidboot.bootloader not found unambiguously in /proc/cmdline or /proc/bootconfig"
    if bootloader not in allowed:
        return False, f"running bootloader {bootloader!r} not in verified allowlist {allowed}"
    return True, f"bootloader {bootloader} verified against allowlist"


def mark_devinfo(slot: int, boot_device: str, inspect_only: bool) -> int:
    devinfo = find_unique_part_block_device("devinfo", boot_device=boot_device)
    if devinfo is None:
        return 1

    flags = os.O_RDONLY if inspect_only else (os.O_RDWR | os.O_DSYNC)
    fd = os.open(str(devinfo), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISBLK(st.st_mode):
            print(f"[headless-boot-ok] ERROR: {devinfo} is not a block device", file=sys.stderr)
            return 1

        fcntl.flock(fd, fcntl.LOCK_SH if inspect_only else fcntl.LOCK_EX)
        os.lseek(fd, 0, os.SEEK_SET)
        raw = bytearray(os.read(fd, DEVINFO_SIZE))
        if len(raw) != DEVINFO_SIZE:
            print(f"[headless-boot-ok] ERROR: short read from devinfo ({len(raw)}/{DEVINFO_SIZE})", file=sys.stderr)
            return 1

        magic, ver_major, ver_minor = struct.unpack_from("<IHH", raw, 0)
        print(f"[headless-boot-ok] devinfo ({devinfo}): magic=0x{magic:08x} version={ver_major}.{ver_minor}")
        for idx in (0, 1):
            off = DEVINFO_AB_OFFSET + (idx * 4)
            retries = raw[off]
            sflags = raw[off + 1]
            print(
                f"[headless-boot-ok] devinfo slot {idx}: retry_count={retries} "
                f"unbootable={int(bool(sflags & DEVINFO_FLAG_UNBOOTABLE))} "
                f"successful={int(bool(sflags & DEVINFO_FLAG_SUCCESSFUL))} "
                f"active={int(bool(sflags & DEVINFO_FLAG_ACTIVE))} "
                f"fastboot_ok={int(bool(sflags & DEVINFO_FLAG_FASTBOOT_OK))}"
            )

        ok, detail = validate_devinfo_bytes(bytes(raw), slot)
        if not ok:
            print(f"[headless-boot-ok] ERROR: {detail}", file=sys.stderr)
            return 1

        slot_off = DEVINFO_AB_OFFSET + (slot * 4)
        if inspect_only or (raw[slot_off + 1] & DEVINFO_FLAG_SUCCESSFUL):
            return 0

        raw[slot_off + 1] |= DEVINFO_FLAG_SUCCESSFUL
        os.lseek(fd, 0, os.SEEK_SET)
        written = os.write(fd, raw)
        if written != DEVINFO_SIZE:
            print(f"[headless-boot-ok] ERROR: short write ({written}/{DEVINFO_SIZE})", file=sys.stderr)
            return 1
        os.fsync(fd)

        os.lseek(fd, 0, os.SEEK_SET)
        verify = os.read(fd, DEVINFO_SIZE)
        if verify != bytes(raw):
            print("[headless-boot-ok] ERROR: read-back verification mismatch after devinfo write", file=sys.stderr)
            return 1
        print(f"[headless-boot-ok] marked devinfo slot {slot} successful=1 (verified)")
        return 0
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def mark_bcb(slot: int, boot_device: str, inspect_only: bool) -> int:
    misc = find_unique_part_block_device("misc", boot_device=boot_device)
    if misc is None:
        return 1

    flags = os.O_RDONLY if inspect_only else (os.O_RDWR | os.O_DSYNC)
    fd = os.open(str(misc), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISBLK(st.st_mode):
            print(f"[headless-boot-ok] ERROR: {misc} is not a block device", file=sys.stderr)
            return 1

        fcntl.flock(fd, fcntl.LOCK_SH if inspect_only else fcntl.LOCK_EX)
        os.lseek(fd, BCB_OFFSET, os.SEEK_SET)
        raw = bytearray(os.read(fd, BCB_SIZE))
        if len(raw) != BCB_SIZE:
            print("[headless-boot-ok] ERROR: short read from misc", file=sys.stderr)
            return 1

        magic = struct.unpack_from("<I", raw, 4)[0]
        version = raw[8]
        nb_slot = raw[9] & 0x07
        stored_crc = struct.unpack_from("<I", raw, 28)[0]
        calc_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF

        print(
            f"[headless-boot-ok] misc BCB ({misc}): magic=0x{magic:08x} version={version} "
            f"nb_slot={nb_slot} crc_ok={stored_crc == calc_crc}"
        )

        if magic != BOOT_CTRL_MAGIC or version != BOOT_CTRL_VERSION:
            print("[headless-boot-ok] ERROR: misc BCB magic/version mismatch", file=sys.stderr)
            return 1
        if stored_crc != calc_crc:
            print("[headless-boot-ok] ERROR: misc BCB CRC mismatch", file=sys.stderr)
            return 1
        if nb_slot < 2 or slot >= nb_slot:
            print(f"[headless-boot-ok] ERROR: invalid slot {slot} for nb_slot={nb_slot}", file=sys.stderr)
            return 1

        slot_off = 12 + (slot * 2)
        b0 = raw[slot_off]
        prio = b0 & 0x0F
        tries = (b0 >> 4) & 0x07
        ok = bool(b0 & 0x80)
        print(f"[headless-boot-ok] slot {slot}: priority={prio} tries_remaining={tries} successful_boot={int(ok)}")

        if inspect_only or ok:
            return 0

        raw[slot_off] = (b0 & 0x0F) | (1 << 4) | 0x80
        new_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF
        struct.pack_into("<I", raw, 28, new_crc)

        os.lseek(fd, BCB_OFFSET, os.SEEK_SET)
        written = os.write(fd, raw)
        if written != BCB_SIZE:
            print(f"[headless-boot-ok] ERROR: short write ({written}/{BCB_SIZE})", file=sys.stderr)
            return 1
        os.fsync(fd)

        os.lseek(fd, BCB_OFFSET, os.SEEK_SET)
        verify = os.read(fd, BCB_SIZE)
        if verify != bytes(raw):
            print("[headless-boot-ok] ERROR: read-back verification mismatch after misc write", file=sys.stderr)
            return 1
        print(f"[headless-boot-ok] marked slot {slot} successful_boot=1 (crc=0x{new_crc:08x}, verified)")
        return 0
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _parse_gpt_header_crc_only(raw: bytes, sector_size: int) -> tuple[dict | None, str]:
    """Verify ONLY GPT signature, header_size sector bounds, and CRC32.

    Separates cryptographic/checksum validity from geometry/format validation so
    recovery paths never misclassify a CRC-valid conflicting header (e.g. wrong
    my_lba, unsupported num_entries/entry_size, or non-zero reserved field) as
    a torn sector write.
    """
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


def parse_gpt_header(raw: bytes, sector_size: int, expected_lba: int | None = None) -> tuple[dict | None, str]:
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

    # Fallback (and regular disk image files in tests): probe primary LBA 1, then backup last LBA.
    disk_size = os.lseek(fd, 0, os.SEEK_END)
    for cand in (4096, 512):
        if disk_size < cand * 6 or (disk_size % cand) != 0:
            continue
        os.lseek(fd, cand, os.SEEK_SET)
        sec = os.read(fd, cand)
        hdr, _ = parse_gpt_header(sec, sector_size=cand, expected_lba=1)
        if hdr is not None:
            return cand
        last_lba = (disk_size // cand) - 1
        os.lseek(fd, last_lba * cand, os.SEEK_SET)
        bsec = os.read(fd, cand)
        bhdr, _ = parse_gpt_header(bsec, sector_size=cand, expected_lba=last_lba)
        if bhdr is not None:
            return cand
    return None


def find_parent_disk_for_part(part_dev: pathlib.Path) -> pathlib.Path | None:
    """Resolve a partition device (e.g. /dev/sde14) to its whole-disk parent (/dev/sde)."""
    sys_part = pathlib.Path("/sys/class/block") / part_dev.name
    if not (sys_part / "partition").is_file():
        return None
    try:
        parent_name = sys_part.resolve().parent.name
    except OSError:
        return None
    parent_dev = pathlib.Path("/dev") / parent_name
    if not parent_dev.exists():
        return None
    return parent_dev


def _decode_gpt_entry_name(entry_bytes: bytes) -> str:
    raw_name = entry_bytes[56:128]
    text = raw_name.decode("utf-16-le", errors="replace")
    return text.split("\x00", 1)[0]


def _build_gpt_header_sector(
    template: dict,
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
) -> tuple[dict | None, str]:
    """Read and strictly validate one GPT copy (header CRC, end-of-disk LBA, usable bounds, entry CRC)."""
    last_disk_lba = total_sectors - 1
    expected_lba = 1 if is_primary else last_disk_lba
    expected_alt = last_disk_lba if is_primary else 1
    side = "primary" if is_primary else "backup"

    os.lseek(fd, expected_lba * sector_size, os.SEEK_SET)
    hdr_raw = bytearray(os.read(fd, sector_size))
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
            return (
                None,
                f"backup GPT entry array [{arr_lba}..{arr_lba + arr_sectors - 1}] falls outside metadata region [{last_usable + 1}..{last_disk_lba - 1}]",
            )

    arr_off = arr_lba * sector_size
    os.lseek(fd, arr_off, os.SEEK_SET)
    entries = bytearray(os.read(fd, array_size))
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


def _check_gpt_slot_invariants(copy: dict, slot: int, label: str) -> tuple[bool, int]:
    """Print slot states and verify booted slot is uniquely active and bootable."""
    hdr = copy["hdr"]
    entries = copy["entries"]
    entry_size = hdr["entry_size"]
    slot_indices = copy["slot_indices"]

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
        print(
            f"[headless-boot-ok] gpt-ab slot {s_idx} (boot_{'a' if s_idx == 0 else 'b'}): "
            f"priority={prio} tries_remaining={tries} active={int(active)} "
            f"successful={int(ok)} unbootable={int(unbootable)}"
        )

    if active_slots != [slot]:
        print(
            f"[headless-boot-ok] ERROR: GPT active slots {active_slots} do not uniquely match booted slot {slot} on {label}",
            file=sys.stderr,
        )
        return False, -1

    target_off = slot_indices[slot][0] * entry_size + GPT_AB_FLAG_OFFSET
    if entries[target_off] & GPT_AB_FLAG_UNBOOTABLE:
        print(f"[headless-boot-ok] ERROR: GPT slot {slot} is marked unbootable on {label}", file=sys.stderr)
        return False, -1

    return True, target_off


def _write_and_verify_gpt_region(fd: int, offset: int, payload: bytes, what: str, label: str) -> bool:
    os.lseek(fd, offset, os.SEEK_SET)
    written = os.write(fd, payload)
    if written != len(payload):
        print(f"[headless-boot-ok] ERROR: short write for {what} on {label} ({written}/{len(payload)})", file=sys.stderr)
        return False
    os.fsync(fd)
    os.lseek(fd, offset, os.SEEK_SET)
    got = os.read(fd, len(payload))
    if got != payload:
        print(f"[headless-boot-ok] ERROR: read-back mismatch for {what} on {label}", file=sys.stderr)
        return False
    return True


def mark_gpt_ab_fd(
    fd: int,
    slot: int,
    inspect_only: bool,
    sector_size: int,
    label: str = "<disk>",
) -> int:
    """Validate and optionally mark Qualcomm GPT A/B boot_a/boot_b slot successful on an open fd.

    Enforces strict UEFI placement bounds (entry arrays outside usable LBAs, backup header
    at last disk LBA), verifies backup before touching primary, and safely recovers from an
    interrupted previous update across any write boundary.
    """
    disk_size = os.lseek(fd, 0, os.SEEK_END)
    if disk_size < sector_size * 6 or (disk_size % sector_size) != 0:
        print(
            f"[headless-boot-ok] ERROR: invalid disk size {disk_size} for sector_size={sector_size} on {label}",
            file=sys.stderr,
        )
        return 1
    total_sectors = disk_size // sector_size
    last_disk_lba = total_sectors - 1

    pri, pri_err = _validate_gpt_copy(fd, is_primary=True, sector_size=sector_size, total_sectors=total_sectors)
    bak, bak_err = _validate_gpt_copy(fd, is_primary=False, sector_size=sector_size, total_sectors=total_sectors)

    if pri is None and bak is None:
        print(f"[headless-boot-ok] ERROR: both GPT copies invalid on {label}: {pri_err}; {bak_err}", file=sys.stderr)
        return 1

    # Read-only inspect requires both copies to be valid and identical.
    if inspect_only:
        if pri is None:
            print(f"[headless-boot-ok] ERROR: {pri_err} on {label}", file=sys.stderr)
            return 1
        if bak is None:
            print(f"[headless-boot-ok] ERROR: {bak_err} on {label}", file=sys.stderr)
            return 1

    base_copy = pri if pri is not None else bak
    assert base_copy is not None
    base_hdr = base_copy["hdr"]
    print(
        f"[headless-boot-ok] gpt-ab ({label}): sector_size={sector_size} entries={base_hdr['num_entries']}x{base_hdr['entry_size']} "
        f"pri_lba=1 bak_lba={last_disk_lba}"
    )

    write_backup = False
    write_primary = False
    new_entries: bytearray
    pri_arr_lba = 2
    bak_arr_lba = last_disk_lba - base_copy["arr_sectors"]

    if pri is not None and bak is not None:
        for k in ("revision", "disk_guid", "first_usable_lba", "last_usable_lba", "num_entries", "entry_size", "header_size"):
            if pri["hdr"][k] != bak["hdr"][k]:
                print(f"[headless-boot-ok] ERROR: primary and backup GPT {k} disagree on {label}", file=sys.stderr)
                return 1
        pri_arr_lba = pri["arr_lba"]
        bak_arr_lba = bak["arr_lba"]

        if pri["entries"] == bak["entries"]:
            ok, target_off = _check_gpt_slot_invariants(pri, slot, label)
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
                print(f"[headless-boot-ok] ERROR: primary and backup GPT entry arrays differ on {label}", file=sys.stderr)
                return 1
            # Recover ONLY when backup differs from primary solely by setting SUCCESSFUL on booted slot
            # (interrupted between backup header commit and primary commit).
            ok, target_off = _check_gpt_slot_invariants(pri, slot, label)
            if not ok:
                return 1
            expected_bak = bytearray(pri["entries"])
            expected_bak[target_off] |= GPT_AB_FLAG_SUCCESSFUL
            if bytes(expected_bak) != bytes(bak["entries"]):
                print(
                    f"[headless-boot-ok] ERROR: primary and backup GPT entry arrays diverge beyond booted slot successful bit on {label}",
                    file=sys.stderr,
                )
                return 1
            print(f"[headless-boot-ok] recovering interrupted GPT update on {label} (backup committed; syncing primary)")
            new_entries = expected_bak
            write_backup = False
            write_primary = True
    elif pri is not None and bak is None:
        # Backup invalid while primary is valid: recover ONLY when on-disk backup bytes
        # prove an interrupted backup commit from this updater (never overwrite unrelated
        # backup metadata or a CRC-valid conflicting backup header).
        pri_hdr = pri["hdr"]
        pri_entries = pri["entries"]
        pri_arr_lba = pri["arr_lba"]
        ok, target_off = _check_gpt_slot_invariants(pri, slot, label)
        if not ok:
            return 1
        if pri_entries[target_off] & GPT_AB_FLAG_SUCCESSFUL:
            print(
                f"[headless-boot-ok] ERROR: backup GPT invalid ({bak_err}) while primary already shows successful=1 for slot {slot} on {label}; refusing overwrite of unrelated corruption",
                file=sys.stderr,
            )
            return 1

        post_entries = bytearray(pri_entries)
        post_entries[target_off] |= GPT_AB_FLAG_SUCCESSFUL
        post_crc = zlib.crc32(post_entries) & 0xFFFFFFFF
        arr_size = len(pri_entries)
        arr_sectors = pri["arr_sectors"]

        os.lseek(fd, last_disk_lba * sector_size, os.SEEK_SET)
        raw_bak_hdr = os.read(fd, sector_size)
        # Verify checksum independently of geometry so ANY CRC-valid header with conflicting
        # geometry (my_lba, num_entries, entry_size, reserved, revision, etc.) stops recovery.
        parsed_bak_hdr, _ = _parse_gpt_header_crc_only(raw_bak_hdr, sector_size=sector_size)

        if parsed_bak_hdr is not None:
            # A CRC-valid backup header exists: static geometry MUST match primary.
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
                and parsed_bak_hdr["partition_entry_lba"] > pri_hdr["last_usable_lba"]
                and parsed_bak_hdr["partition_entry_lba"] + arr_sectors <= last_disk_lba
            )
            if not bak_hdr_matches_static:
                print(
                    f"[headless-boot-ok] ERROR: CRC-valid backup GPT header static geometry disagrees with primary on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1
            if parsed_bak_hdr["entries_crc32"] not in (pri_hdr["entries_crc32"], post_crc):
                print(
                    f"[headless-boot-ok] ERROR: backup GPT entries_crc32 does not match pre- or post-update transaction on {label}",
                    file=sys.stderr,
                )
                return 1
            bak_arr_lba = parsed_bak_hdr["partition_entry_lba"]
            os.lseek(fd, bak_arr_lba * sector_size, os.SEEK_SET)
            raw_bak_entries = os.read(fd, arr_size)
            if len(raw_bak_entries) != arr_size:
                print(f"[headless-boot-ok] ERROR: short read of backup GPT entry array on {label}", file=sys.stderr)
                return 1
            if (
                raw_bak_entries[:target_off] != bytes(pri_entries[:target_off])
                or raw_bak_entries[target_off + 1 :] != bytes(pri_entries[target_off + 1 :])
                or raw_bak_entries[target_off] not in (pri_entries[target_off], post_entries[target_off])
            ):
                print(
                    f"[headless-boot-ok] ERROR: backup GPT entry array differs from primary outside booted slot successful bit on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1
        else:
            # Backup header itself was torn mid-sector write: require on-disk backup entry array
            # at standard end-of-disk location to match post-update entries 100% byte-for-byte.
            bak_arr_lba = last_disk_lba - arr_sectors
            if bak_arr_lba <= pri_hdr["last_usable_lba"]:
                print(f"[headless-boot-ok] ERROR: cannot safely locate backup GPT entry array on {label}", file=sys.stderr)
                return 1
            os.lseek(fd, bak_arr_lba * sector_size, os.SEEK_SET)
            raw_bak_entries = os.read(fd, arr_size)
            if raw_bak_entries != bytes(post_entries):
                print(
                    f"[headless-boot-ok] ERROR: backup GPT header is corrupt and backup entry array does not match interrupted update on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1

        print(f"[headless-boot-ok] recovering interrupted backup GPT on {label} ({bak_err})")
        new_entries = post_entries
        write_backup = True
        write_primary = True
    else:
        # Primary invalid while backup is valid: recover ONLY when on-disk primary bytes
        # prove an interrupted primary commit from this updater (never overwrite an unrelated
        # primary partition difference or a CRC-valid conflicting primary header).
        assert bak is not None
        bak_hdr = bak["hdr"]
        bak_entries = bak["entries"]
        bak_arr_lba = bak["arr_lba"]
        ok, target_off = _check_gpt_slot_invariants(bak, slot, label)
        if not ok:
            return 1
        if not (bak_entries[target_off] & GPT_AB_FLAG_SUCCESSFUL):
            print(
                f"[headless-boot-ok] ERROR: primary GPT invalid ({pri_err}) and backup does not show a committed update for slot {slot} on {label}",
                file=sys.stderr,
            )
            return 1

        # Verify on-disk primary matches our exact transaction before allowing recovery.
        pre_update_entries = bytearray(bak_entries)
        pre_update_entries[target_off] &= ~GPT_AB_FLAG_SUCCESSFUL
        pre_update_crc = zlib.crc32(pre_update_entries) & 0xFFFFFFFF

        os.lseek(fd, sector_size, os.SEEK_SET)
        raw_pri_hdr = os.read(fd, sector_size)
        # Verify checksum independently of geometry so ANY CRC-valid header with conflicting
        # geometry (my_lba, num_entries, entry_size, reserved, revision, etc.) stops recovery.
        parsed_pri_hdr, _ = _parse_gpt_header_crc_only(raw_pri_hdr, sector_size=sector_size)
        arr_size = len(bak_entries)
        arr_sectors = bak["arr_sectors"]

        if parsed_pri_hdr is not None:
            # A CRC-valid primary header exists: static geometry MUST match backup.
            pri_hdr_matches_static = (
                parsed_pri_hdr["reserved"] == 0
                and parsed_pri_hdr["my_lba"] == 1
                and parsed_pri_hdr["alternate_lba"] == last_disk_lba
                and all(
                    parsed_pri_hdr[k] == bak_hdr[k]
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
                and parsed_pri_hdr["partition_entry_lba"] >= 2
                and parsed_pri_hdr["partition_entry_lba"] + arr_sectors <= bak_hdr["first_usable_lba"]
            )
            if not pri_hdr_matches_static:
                print(
                    f"[headless-boot-ok] ERROR: CRC-valid primary GPT header static geometry disagrees with backup on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1
            pri_arr_lba = parsed_pri_hdr["partition_entry_lba"]
            if parsed_pri_hdr["entries_crc32"] not in (pre_update_crc, bak_hdr["entries_crc32"]):
                print(
                    f"[headless-boot-ok] ERROR: primary GPT entries_crc32 does not match pre- or post-update transaction on {label}",
                    file=sys.stderr,
                )
                return 1
            os.lseek(fd, pri_arr_lba * sector_size, os.SEEK_SET)
            raw_pri_entries = os.read(fd, arr_size)
            if len(raw_pri_entries) != arr_size:
                print(f"[headless-boot-ok] ERROR: short read of primary GPT entry array on {label}", file=sys.stderr)
                return 1
            if (
                raw_pri_entries[:target_off] != bytes(bak_entries[:target_off])
                or raw_pri_entries[target_off + 1 :] != bytes(bak_entries[target_off + 1 :])
                or raw_pri_entries[target_off] not in (bak_entries[target_off], pre_update_entries[target_off])
            ):
                print(
                    f"[headless-boot-ok] ERROR: primary GPT entry array differs from backup outside booted slot successful bit on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1
        else:
            # Primary header itself was torn mid-sector write: require on-disk primary entry array
            # at standard LBA 2 to match backup 100% byte-for-byte before rewriting primary header.
            pri_arr_lba = 2
            if pri_arr_lba + arr_sectors > bak_hdr["first_usable_lba"]:
                print(f"[headless-boot-ok] ERROR: cannot safely locate primary GPT entry array on {label}", file=sys.stderr)
                return 1
            os.lseek(fd, pri_arr_lba * sector_size, os.SEEK_SET)
            raw_pri_entries = os.read(fd, arr_size)
            if raw_pri_entries != bytes(bak_entries):
                print(
                    f"[headless-boot-ok] ERROR: primary GPT header is corrupt and primary entry array does not match committed backup on {label}; refusing recovery",
                    file=sys.stderr,
                )
                return 1

        print(f"[headless-boot-ok] recovering interrupted primary GPT on {label} from committed backup ({pri_err})")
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

    # Crash-safe write order: commit & read-back verify backup completely BEFORE touching primary.
    if write_backup:
        if not _write_and_verify_gpt_region(fd, bak_arr_lba * sector_size, bytes(new_entries), "backup GPT entry array", label):
            return 1
        if not _write_and_verify_gpt_region(fd, last_disk_lba * sector_size, bytes(bak_hdr_raw), "backup GPT header", label):
            return 1

    if write_primary:
        if not _write_and_verify_gpt_region(fd, pri_arr_lba * sector_size, bytes(new_entries), "primary GPT entry array", label):
            return 1
        if not _write_and_verify_gpt_region(fd, sector_size, bytes(pri_hdr_raw), "primary GPT header", label):
            return 1

    # Final end-to-end validation of both primary and backup copies on disk.
    post_pri, post_pri_err = _validate_gpt_copy(fd, is_primary=True, sector_size=sector_size, total_sectors=total_sectors)
    post_bak, post_bak_err = _validate_gpt_copy(fd, is_primary=False, sector_size=sector_size, total_sectors=total_sectors)
    if post_pri is None or post_bak is None or post_pri["entries"] != post_bak["entries"]:
        print(
            f"[headless-boot-ok] ERROR: post-write GPT verification failed on {label} ({post_pri_err}; {post_bak_err})",
            file=sys.stderr,
        )
        return 1

    print(f"[headless-boot-ok] marked gpt-ab slot {slot} successful=1 (entries_crc=0x{new_entries_crc:08x}, verified)")
    return 0


def mark_gpt_ab(slot: int, boot_device: str, inspect_only: bool) -> int:
    boot_a = find_unique_part_block_device("boot_a", boot_device=boot_device)
    boot_b = find_unique_part_block_device("boot_b", boot_device=boot_device)
    if boot_a is None or boot_b is None:
        return 1

    disk_a = find_parent_disk_for_part(boot_a)
    disk_b = find_parent_disk_for_part(boot_b)
    if disk_a is None or disk_b is None:
        print(f"[headless-boot-ok] ERROR: could not resolve parent disk for {boot_a}/{boot_b}", file=sys.stderr)
        return 1
    if disk_a != disk_b:
        print(
            f"[headless-boot-ok] ERROR: boot_a ({disk_a}) and boot_b ({disk_b}) reside on different disks",
            file=sys.stderr,
        )
        return 1

    flags = os.O_RDONLY if inspect_only else (os.O_RDWR | os.O_DSYNC)
    fd = os.open(str(disk_a), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISBLK(st.st_mode):
            print(f"[headless-boot-ok] ERROR: {disk_a} is not a block device", file=sys.stderr)
            return 1

        fcntl.flock(fd, fcntl.LOCK_SH if inspect_only else fcntl.LOCK_EX)
        sector_size = detect_gpt_sector_size(fd, disk_path=disk_a)
        if sector_size is None:
            print(f"[headless-boot-ok] ERROR: could not determine GPT sector size on {disk_a}", file=sys.stderr)
            return 1
        return mark_gpt_ab_fd(fd, slot=slot, inspect_only=inspect_only, sector_size=sector_size, label=str(disk_a))
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or mark Android A/B slot boot-successful.")
    parser.add_argument("--inspect", action="store_true", help="Read-only inspection of slot and metadata")
    parser.add_argument("--backend", default=None, help="Override BOOTCTRL_BACKEND (none | devinfo | gpt-ab | bcb)")
    parser.add_argument("--boot-device", default=None, help="Override expected internal storage device (e.g. 14700000.ufs)")
    parser.add_argument("--allow-bootloaders", default=None, help="Override comma-separated verified bootloader allowlist")
    parser.add_argument(
        "--allow-unverified-bootloader",
        action="store_true",
        help="Explicitly bypass BOOTCTRL_ALLOW_BOOTLOADERS gate for manual testing",
    )
    parser.add_argument("--force-offline", action="store_true", help="Allow marking successful without global IP address")
    parser.add_argument(
        "--wait-seconds",
        type=int,
        default=30,
        help="Bounded wait for ssh.service + uplink IP readiness before deferring with exit 75 (default: 30)",
    )
    args = parser.parse_args(argv)

    cfg = read_config()
    suffix = read_slot_suffix()
    backend = args.backend or cfg["BOOTCTRL_BACKEND"]
    boot_device = args.boot_device if args.boot_device is not None else cfg["BOOT_DEVICE"]
    allow_bootloaders = (
        args.allow_bootloaders if args.allow_bootloaders is not None else cfg["BOOTCTRL_ALLOW_BOOTLOADERS"]
    )
    print(f"[headless-boot-ok] slot_suffix={suffix or '<unknown>'} backend={backend} boot_device={boot_device or '<any>'}")

    if backend == "none":
        print("[headless-boot-ok] backend=none (disabled or non-A/B device); no write performed")
        return 0

    if backend not in ("devinfo", "gpt-ab", "bcb"):
        print(f"[headless-boot-ok] ERROR: unsupported backend '{backend}'", file=sys.stderr)
        return 1

    if suffix is None:
        print("[headless-boot-ok] ERROR: valid unambiguous androidboot.slot_suffix not found", file=sys.stderr)
        return 1

    slot = 0 if suffix == "_a" else 1

    if backend in ("devinfo", "gpt-ab") and not args.inspect:
        bl_ok, bl_reason = check_bootloader_allowlist(
            allow_bootloaders,
            read_bootloader_version(),
            allow_unverified=args.allow_unverified_bootloader,
        )
        if not bl_ok:
            print(f"[headless-boot-ok] ERROR: {bl_reason}", file=sys.stderr)
            return 1
        print(f"[headless-boot-ok] {bl_reason}")

    if not args.inspect and not args.force_offline:
        ready, reason = wait_for_network_and_ssh_ready(args.wait_seconds)
        if not ready:
            print(f"[headless-boot-ok] deferring slot-success mark: {reason}", file=sys.stderr)
            return EXIT_DEFERRED
        print(f"[headless-boot-ok] readiness verified: {reason}")

    if backend == "devinfo":
        return mark_devinfo(slot, boot_device=boot_device, inspect_only=args.inspect)
    if backend == "gpt-ab":
        return mark_gpt_ab(slot, boot_device=boot_device, inspect_only=args.inspect)
    if backend == "bcb":
        return mark_bcb(slot, boot_device=boot_device, inspect_only=args.inspect)

    print(f"[headless-boot-ok] ERROR: unsupported backend '{backend}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
