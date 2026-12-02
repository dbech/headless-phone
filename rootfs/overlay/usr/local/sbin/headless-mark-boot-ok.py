#!/usr/bin/env python3
"""Inspect or mark the active Android A/B slot as boot-successful.

Supported backends (configured via /etc/headless-phone/bootctrl.conf):
  - `devinfo`: Google Tensor Pixel (gs101/gs201/zuma+) `devinfo` partition
    (`DEVINFO_MAGIC="DEVI"`, major version 3, minor >= 3, `devinfo_ab_slot_data_t`
    at offset 0x30/0x34). Note: while this tool does not write to kernel
    `/sys/kernel/boot_control/blow_ar`, setting the A/B `successful` flag lets
    ABL consider the slot verified and may gate ABL-managed anti-rollback index
    updates on subsequent boots. Keep `BOOTCTRL_BACKEND=none` until verified for
    each target bootloader version.
  - `bcb`: Standard AOSP `misc` partition BCB (`struct bootloader_control` at
    offset 2048, magic `0x42414342` + CRC32).
  - `none`: Read-only / disabled (safe default until verified on hardware).
"""

from __future__ import annotations

import argparse
import fcntl
import os
import pathlib
import re
import stat
import struct
import subprocess
import sys
import zlib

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


def parse_slot_suffix_text(text: str) -> set[str]:
    """Extract all androidboot.slot_suffix values from cmdline/bootconfig text."""
    return {m.group(1) for m in SLOT_SUFFIX_RE.finditer(text)}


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


def read_config() -> dict[str, str]:
    cfg: dict[str, str] = {"BOOTCTRL_BACKEND": "none", "BOOT_DEVICE": ""}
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


def check_network_and_ssh_ready() -> tuple[bool, str]:
    """Require ssh.service active AND at least one global non-loopback IP address."""
    ssh = subprocess.run(["systemctl", "is-active", "--quiet", "ssh.service"], check=False)
    if ssh.returncode != 0:
        return False, "ssh.service is not active"

    ip_res = subprocess.run(
        ["ip", "-o", "addr", "show", "scope", "global"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ip_res.returncode != 0:
        return False, f"ip addr probe failed (rc={ip_res.returncode})"
    addrs = [ln.strip() for ln in ip_res.stdout.splitlines() if ln.strip() and " lo " not in ln]
    if not addrs:
        return False, "no non-loopback global IP address configured (refusing to mark offline boot successful)"
    return True, f"{len(addrs)} global address(es) active"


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


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect or mark Android A/B slot boot-successful.")
    parser.add_argument("--inspect", action="store_true", help="Read-only inspection of slot and metadata")
    parser.add_argument("--backend", default=None, help="Override BOOTCTRL_BACKEND (none | devinfo | bcb)")
    parser.add_argument("--boot-device", default=None, help="Override expected internal storage device (e.g. 14700000.ufs)")
    parser.add_argument("--force-offline", action="store_true", help="Allow marking successful without global IP address")
    args = parser.parse_args()

    cfg = read_config()
    suffix = read_slot_suffix()
    backend = args.backend or cfg["BOOTCTRL_BACKEND"]
    boot_device = args.boot_device if args.boot_device is not None else cfg["BOOT_DEVICE"]
    print(f"[headless-boot-ok] slot_suffix={suffix or '<unknown>'} backend={backend} boot_device={boot_device or '<any>'}")

    if suffix is None:
        print("[headless-boot-ok] ERROR: valid unambiguous androidboot.slot_suffix not found", file=sys.stderr)
        return 1

    slot = 0 if suffix == "_a" else 1
    if backend == "none":
        print("[headless-boot-ok] backend=none (disabled until hardware verification); no write performed")
        return 0

    if not args.inspect and not args.force_offline:
        ready, reason = check_network_and_ssh_ready()
        if not ready:
            print(f"[headless-boot-ok] deferring slot-success mark: {reason}", file=sys.stderr)
            return 1
        print(f"[headless-boot-ok] readiness verified: {reason}")

    if backend == "devinfo":
        return mark_devinfo(slot, boot_device=boot_device, inspect_only=args.inspect)
    if backend == "bcb":
        return mark_bcb(slot, boot_device=boot_device, inspect_only=args.inspect)

    print(f"[headless-boot-ok] ERROR: unsupported backend '{backend}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
