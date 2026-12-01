#!/usr/bin/env python3
"""Host flasher for headless-phone (Windows + Linux).

Flashes a matched boot image set (boot.img, vendor_boot.img, optional init_boot.img,
dtbo.img) to a chosen A/B slot, and optionally flashes a Debian rootfs image
to userdata. Uses Android SDK platform-tools fastboot automatically if not on PATH.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


def find_fastboot() -> str:
    exe = "fastboot.exe" if platform.system() == "Windows" else "fastboot"
    hit = shutil.which(exe) or shutil.which("fastboot")
    if hit:
        return hit
    candidates: list[Path] = []
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / exe)
        candidates.append(Path("C:/platform-tools") / exe)
    else:
        candidates.extend(
            [
                Path.home() / "Android" / "Sdk" / "platform-tools" / exe,
                Path("/usr/lib/android-sdk/platform-tools") / exe,
            ]
        )
    for p in candidates:
        if p.is_file():
            return str(p)
    raise SystemExit("ERROR: fastboot not found on PATH or Android SDK platform-tools")


def run_fb(fastboot: str, serial: str | None, args: list[str], dry_run: bool) -> None:
    cmd = [fastboot]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    print("+", " ".join(cmd))
    if dry_run:
        return
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise SystemExit(f"ERROR: command failed with exit code {res.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Flash headless-phone boot set and/or rootfs via fastboot.")
    parser.add_argument("--boot-dir", type=Path, required=True, help="Directory containing boot.img, vendor_boot.img, dtbo.img")
    parser.add_argument("--slot", choices=["a", "b"], required=True, help="Target A/B slot to flash and activate")
    parser.add_argument("--serial", default=None, help="Fastboot device serial (optional if only one device connected)")
    parser.add_argument("--userdata", type=Path, default=None, help="Optional sparse Debian rootfs image to flash to userdata")
    parser.add_argument(
        "--vbmeta",
        type=Path,
        default=None,
        help="Optional vbmeta.img to flash with --disable-verity --disable-verification on the target slot",
    )
    parser.add_argument("--reboot", action="store_true", help="Reboot device after flashing")
    parser.add_argument("--dry-run", action="store_true", help="Print fastboot commands without executing them")
    args = parser.parse_args()

    fastboot = find_fastboot()
    boot_dir = args.boot_dir
    slot = args.slot

    required = ["boot.img", "vendor_boot.img", "dtbo.img"]
    for name in required:
        if not (boot_dir / name).is_file():
            raise SystemExit(f"ERROR: missing required boot image: {boot_dir / name}")

    if args.vbmeta is not None:
        if not args.vbmeta.is_file():
            raise SystemExit(f"ERROR: missing vbmeta image: {args.vbmeta}")
        run_fb(
            fastboot,
            args.serial,
            ["--disable-verity", "--disable-verification", "flash", f"vbmeta_{slot}", str(args.vbmeta)],
            args.dry_run,
        )

    run_fb(fastboot, args.serial, ["flash", f"boot_{slot}", str(boot_dir / "boot.img")], args.dry_run)
    if (boot_dir / "init_boot.img").is_file():
        run_fb(fastboot, args.serial, ["flash", f"init_boot_{slot}", str(boot_dir / "init_boot.img")], args.dry_run)
    run_fb(fastboot, args.serial, ["flash", f"vendor_boot_{slot}", str(boot_dir / "vendor_boot.img")], args.dry_run)
    run_fb(fastboot, args.serial, ["flash", f"dtbo_{slot}", str(boot_dir / "dtbo.img")], args.dry_run)

    if args.userdata is not None:
        if not args.userdata.is_file():
            raise SystemExit(f"ERROR: missing userdata image: {args.userdata}")
        run_fb(fastboot, args.serial, ["flash", "userdata", str(args.userdata)], args.dry_run)

    run_fb(fastboot, args.serial, [f"--set-active={slot}"], args.dry_run)
    if args.reboot:
        run_fb(fastboot, args.serial, ["reboot"], args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
