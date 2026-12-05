#!/usr/bin/env python3
"""Inspect or mark the active Android A/B slot as boot-successful.

Supported backends (configured via /etc/headless-phone/bootctrl.conf and
implemented in /usr/local/lib/headless_bootctrl.py):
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
import importlib.util
import json
import pathlib
import re
import subprocess
import sys
import time
from typing import Any

EXIT_DEFERRED = 75  # sysexits.h EX_TEMPFAIL: retryable offline deferral
LOG_PREFIX = "[headless-boot-ok]"


def _load_bootctrl() -> Any:
    if "headless_bootctrl" in sys.modules:
        return sys.modules["headless_bootctrl"]
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "lib" / "headless_bootctrl.py",
        pathlib.Path("/usr/local/lib/headless_bootctrl.py"),
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("headless_bootctrl", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["headless_bootctrl"] = mod
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate headless_bootctrl.py")


_bc = _load_bootctrl()

# Re-export bootctrl constants for full backwards compatibility.
BCB_OFFSET = _bc.BCB_OFFSET
BCB_SIZE = _bc.BCB_SIZE
BOOT_CTRL_MAGIC = _bc.BOOT_CTRL_MAGIC
BOOT_CTRL_VERSION = _bc.BOOT_CTRL_VERSION

DEVINFO_SIZE = _bc.DEVINFO_SIZE
DEVINFO_MAGIC = _bc.DEVINFO_MAGIC
DEVINFO_EXPECTED_MAJOR = _bc.DEVINFO_EXPECTED_MAJOR
DEVINFO_MIN_MINOR = _bc.DEVINFO_MIN_MINOR
DEVINFO_AB_OFFSET = _bc.DEVINFO_AB_OFFSET
DEVINFO_FLAG_UNBOOTABLE = _bc.DEVINFO_FLAG_UNBOOTABLE
DEVINFO_FLAG_SUCCESSFUL = _bc.DEVINFO_FLAG_SUCCESSFUL
DEVINFO_FLAG_ACTIVE = _bc.DEVINFO_FLAG_ACTIVE
DEVINFO_FLAG_FASTBOOT_OK = _bc.DEVINFO_FLAG_FASTBOOT_OK

GPT_HEADER_SIGNATURE = _bc.GPT_HEADER_SIGNATURE
GPT_MIN_HEADER_SIZE = _bc.GPT_MIN_HEADER_SIZE
GPT_MIN_ENTRY_SIZE = _bc.GPT_MIN_ENTRY_SIZE
GPT_MAX_ENTRY_SIZE = _bc.GPT_MAX_ENTRY_SIZE
GPT_MAX_ENTRIES = _bc.GPT_MAX_ENTRIES
GPT_ATTR_OFFSET = _bc.GPT_ATTR_OFFSET
GPT_AB_FLAG_OFFSET = _bc.GPT_AB_FLAG_OFFSET
GPT_AB_PRIORITY_MASK = _bc.GPT_AB_PRIORITY_MASK
GPT_AB_FLAG_ACTIVE = _bc.GPT_AB_FLAG_ACTIVE
GPT_AB_TRIES_SHIFT = _bc.GPT_AB_TRIES_SHIFT
GPT_AB_TRIES_MASK = _bc.GPT_AB_TRIES_MASK
GPT_AB_FLAG_SUCCESSFUL = _bc.GPT_AB_FLAG_SUCCESSFUL
GPT_AB_FLAG_UNBOOTABLE = _bc.GPT_AB_FLAG_UNBOOTABLE
BLKSSZGET = _bc.BLKSSZGET

SLOT_SUFFIX_RE = _bc.SLOT_SUFFIX_RE
BOOTLOADER_RE = _bc.BOOTLOADER_RE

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
    return _bc.parse_slot_suffix_text(text)


def parse_bootloader_text(text: str) -> set[str]:
    return _bc.parse_bootloader_text(text)


def read_slot_suffix(sources: tuple[str, ...] = ("/proc/cmdline", "/proc/bootconfig")) -> str | None:
    return _bc.read_slot_suffix(sources=sources, log_prefix=LOG_PREFIX)


def read_bootloader_version(sources: tuple[str, ...] = ("/proc/cmdline", "/proc/bootconfig")) -> str | None:
    return _bc.read_bootloader_version(sources=sources, log_prefix=LOG_PREFIX)


def read_config() -> dict[str, str]:
    return _bc.read_config()


def find_unique_part_block_device(partname: str, boot_device: str = "") -> pathlib.Path | None:
    return _bc.find_unique_part_block_device(partname, boot_device=boot_device, log_prefix=LOG_PREFIX)


def validate_devinfo_bytes(raw: bytes, slot: int) -> tuple[bool, str]:
    return _bc.validate_devinfo_bytes(raw, slot)


def check_bootloader_allowlist(
    allowlist_csv: str,
    bootloader: str | None,
    allow_unverified: bool = False,
) -> tuple[bool, str]:
    return _bc.check_bootloader_allowlist(allowlist_csv, bootloader, allow_unverified=allow_unverified)


def parse_gpt_header(raw: bytes, sector_size: int, expected_lba: int | None = None) -> tuple[dict | None, str]:
    return _bc.parse_gpt_header(raw, sector_size=sector_size, expected_lba=expected_lba)


def detect_gpt_sector_size(fd: int, disk_path: pathlib.Path | None = None) -> int | None:
    return _bc.detect_gpt_sector_size(fd, disk_path=disk_path)


def find_parent_disk_for_part(part_dev: pathlib.Path) -> pathlib.Path | None:
    return _bc.find_parent_disk_for_part(part_dev)


def mark_devinfo(slot: int, boot_device: str, inspect_only: bool) -> int:
    return _bc.mark_devinfo(slot, boot_device=boot_device, inspect_only=inspect_only, log_prefix=LOG_PREFIX)


def mark_bcb(slot: int, boot_device: str, inspect_only: bool) -> int:
    return _bc.mark_bcb(slot, boot_device=boot_device, inspect_only=inspect_only, log_prefix=LOG_PREFIX)


def mark_gpt_ab_fd(
    fd: int,
    slot: int,
    inspect_only: bool,
    sector_size: int,
    label: str = "<disk>",
) -> int:
    return _bc.mark_gpt_ab_fd(
        fd,
        slot=slot,
        inspect_only=inspect_only,
        sector_size=sector_size,
        label=label,
        log_prefix=LOG_PREFIX,
    )


def mark_gpt_ab(slot: int, boot_device: str, inspect_only: bool) -> int:
    return _bc.mark_gpt_ab(slot, boot_device=boot_device, inspect_only=inspect_only, log_prefix=LOG_PREFIX)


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
    print(f"{LOG_PREFIX} slot_suffix={suffix or '<unknown>'} backend={backend} boot_device={boot_device or '<any>'}")

    if backend == "none":
        print(f"{LOG_PREFIX} backend=none (disabled or non-A/B device); no write performed")
        return 0

    if backend not in ("devinfo", "gpt-ab", "bcb"):
        print(f"{LOG_PREFIX} ERROR: unsupported backend '{backend}'", file=sys.stderr)
        return 1

    if suffix is None:
        print(f"{LOG_PREFIX} ERROR: valid unambiguous androidboot.slot_suffix not found", file=sys.stderr)
        return 1

    slot = 0 if suffix == "_a" else 1

    if backend in ("devinfo", "gpt-ab") and not args.inspect:
        bl_ok, bl_reason = check_bootloader_allowlist(
            allow_bootloaders,
            read_bootloader_version(),
            allow_unverified=args.allow_unverified_bootloader,
        )
        if not bl_ok:
            print(f"{LOG_PREFIX} ERROR: {bl_reason}", file=sys.stderr)
            return 1
        print(f"{LOG_PREFIX} {bl_reason}")

    if not args.inspect and not args.force_offline:
        ready, reason = wait_for_network_and_ssh_ready(args.wait_seconds)
        if not ready:
            print(f"{LOG_PREFIX} deferring slot-success mark: {reason}", file=sys.stderr)
            return EXIT_DEFERRED
        print(f"{LOG_PREFIX} readiness verified: {reason}")

    if backend == "devinfo":
        return mark_devinfo(slot, boot_device=boot_device, inspect_only=args.inspect)
    if backend == "gpt-ab":
        return mark_gpt_ab(slot, boot_device=boot_device, inspect_only=args.inspect)
    if backend == "bcb":
        return mark_bcb(slot, boot_device=boot_device, inspect_only=args.inspect)

    print(f"{LOG_PREFIX} ERROR: unsupported backend '{backend}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
