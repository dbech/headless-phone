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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or mark Android A/B slot boot-successful.")
    parser.add_argument("--inspect", action="store_true", help="Read-only inspection of slot and metadata")
    parser.add_argument("--backend", default=None, help="Override BOOTCTRL_BACKEND (none | devinfo | bcb)")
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

    if suffix is None:
        print("[headless-boot-ok] ERROR: valid unambiguous androidboot.slot_suffix not found", file=sys.stderr)
        return 1

    slot = 0 if suffix == "_a" else 1
    if backend == "none":
        print("[headless-boot-ok] backend=none (disabled until hardware verification); no write performed")
        return 0

    if backend == "devinfo" and not args.inspect:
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
    if backend == "bcb":
        return mark_bcb(slot, boot_device=boot_device, inspect_only=args.inspect)

    print(f"[headless-boot-ok] ERROR: unsupported backend '{backend}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
