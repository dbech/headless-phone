#!/usr/bin/env python3
"""Mark the active Android A/B slot as boot-successful.

IMPORTANT: Different Pixel / Android platforms store A/B slot metadata in different
places:
  - Standard AOSP BCB (`backend=bcb`): struct bootloader_control at offset 2048 of `misc`
  - Google Tensor GS101 (`raven` / Pixel 6 Pro): GPT partition attributes (AB_ATTR_SUCCESSFUL
    bit 58 on slot-bearing partitions), NOT `misc` BCB!

Until a device's backend is verified on hardware against `fastboot getvar slot-successful:*`
and `slot-retry-count:*`, `/etc/headless-phone/bootctrl.conf` defaults to `BOOTCTRL_BACKEND=none`
and this tool stays read-only (use `--inspect` during Phase 2 bring-up to audit both
cmdline/bootconfig slot detection and on-disk metadata safely).
"""

from __future__ import annotations

import argparse
import os
import pathlib
import struct
import sys
import zlib

BCB_OFFSET = 2048
BCB_SIZE = 32
BOOT_CTRL_MAGIC = 0x42414342
BOOT_CTRL_VERSION = 1


def read_slot_suffix() -> str | None:
    """Read androidboot.slot_suffix from /proc/cmdline or /proc/bootconfig."""
    for path_str in ("/proc/cmdline", "/proc/bootconfig"):
        p = pathlib.Path(path_str)
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for raw in text.replace("\n", " ").split():
            tok = raw.strip().strip('"')
            if tok.startswith("androidboot.slot_suffix="):
                val = tok.split("=", 1)[1].strip().strip('"')
                if val in ("_a", "_b"):
                    return val
    return None


def find_part_block_device(partname: str) -> pathlib.Path | None:
    by_name = pathlib.Path("/dev/disk/by-partlabel") / partname
    if by_name.exists():
        return by_name
    for uev in pathlib.Path("/sys/class/block").glob("*/uevent"):
        try:
            text = uev.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        if lines.get("PARTNAME") == partname and "DEVNAME" in lines:
            cand = pathlib.Path("/dev") / lines["DEVNAME"]
            if cand.exists():
                return cand
    return None


def read_backend_config() -> str:
    cfg = pathlib.Path("/etc/headless-phone/bootctrl.conf")
    if not cfg.is_file():
        return "none"
    for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if s.startswith("BOOTCTRL_BACKEND="):
            return s.split("=", 1)[1].strip().strip('"').strip("'")
    return "none"


def mark_bcb(slot: int, inspect_only: bool) -> int:
    misc = find_part_block_device("misc")
    if misc is None:
        print("[headless-boot-ok] ERROR: misc partition not found", file=sys.stderr)
        return 1

    mode = "rb" if inspect_only else "r+b"
    with misc.open(mode, buffering=0) as f:
        f.seek(BCB_OFFSET)
        raw = bytearray(f.read(BCB_SIZE))
        if len(raw) != BCB_SIZE:
            print("[headless-boot-ok] ERROR: short read from misc", file=sys.stderr)
            return 1

        magic = struct.unpack_from("<I", raw, 4)[0]
        version = raw[8]
        nb_slot = raw[9] & 0x07
        stored_crc = struct.unpack_from("<I", raw, 28)[0]
        calc_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF

        print(
            f"[headless-boot-ok] misc BCB: magic=0x{magic:08x} version={version} "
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

        # Match AOSP libboot_control: set successful_boot=1 and tries_remaining=1 (preserve priority).
        raw[slot_off] = (b0 & 0x0F) | (1 << 4) | 0x80
        new_crc = zlib.crc32(raw[:28]) & 0xFFFFFFFF
        struct.pack_into("<I", raw, 28, new_crc)

        f.seek(BCB_OFFSET)
        written = f.write(raw)
        if written != BCB_SIZE:
            print(f"[headless-boot-ok] ERROR: short write ({written}/{BCB_SIZE})", file=sys.stderr)
            return 1
        os.fsync(f.fileno())

        # Re-read and verify durable write.
        f.seek(BCB_OFFSET)
        verify = f.read(BCB_SIZE)
        if verify != bytes(raw):
            print("[headless-boot-ok] ERROR: read-back verification mismatch after misc write", file=sys.stderr)
            return 1
        print(f"[headless-boot-ok] marked slot {slot} successful_boot=1 (crc=0x{new_crc:08x}, verified)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect or mark Android A/B slot boot-successful.")
    parser.add_argument("--inspect", action="store_true", help="Read-only inspection of slot and metadata")
    parser.add_argument("--backend", default=None, help="Override BOOTCTRL_BACKEND (none | bcb)")
    args = parser.parse_args()

    suffix = read_slot_suffix()
    backend = args.backend or read_backend_config()
    print(f"[headless-boot-ok] slot_suffix={suffix or '<unknown>'} backend={backend}")

    if suffix is None:
        print("[headless-boot-ok] ERROR: androidboot.slot_suffix missing from /proc/cmdline and /proc/bootconfig", file=sys.stderr)
        return 1

    slot = 0 if suffix == "_a" else 1
    if backend == "none":
        print("[headless-boot-ok] backend=none (disabled until hardware GPT/BCB verification); no write performed")
        return 0
    if backend == "bcb":
        return mark_bcb(slot, inspect_only=args.inspect)

    print(f"[headless-boot-ok] ERROR: unsupported backend '{backend}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
