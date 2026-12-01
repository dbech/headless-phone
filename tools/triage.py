#!/usr/bin/env python3
"""Phase 0 hardware triage & baseline capture tool for headless-phone.

Auto-discovers adb and fastboot (PATH or Android SDK), inspects any connected
device(s), prints unlock/slot/firmware status, and optionally saves a full
baseline snapshot (getvar all / getprop) under build/triage/<serial>/.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def find_platform_tool(name: str) -> str | None:
    exe = f"{name}.exe" if platform.system() == "Windows" else name
    hit = shutil.which(exe) or shutil.which(name)
    if hit:
        return hit

    candidates: list[Path] = []
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / exe)
        candidates.append(Path("C:/platform-tools") / exe)
    else:
        home = Path.home()
        candidates.extend(
            [
                home / "Android" / "Sdk" / "platform-tools" / exe,
                Path("/usr/lib/android-sdk/platform-tools") / exe,
            ]
        )

    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def run(cmd: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def list_adb_devices(adb: str) -> list[tuple[str, str]]:
    res = run([adb, "devices", "-l"])
    devices: list[tuple[str, str]] = []
    for line in res.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            devices.append((parts[0], parts[1]))
    return devices


def list_fastboot_devices(fastboot: str) -> list[tuple[str, str]]:
    res = run([fastboot, "devices", "-l"])
    devices: list[tuple[str, str]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            devices.append((parts[0], parts[1]))
    return devices


def parse_fastboot_getvar(output: str) -> dict[str, str]:
    # fastboot prints getvar output on stderr with "(bootloader) key: value"
    # Keys themselves may contain colons (e.g. "partition-size:boot_a: 0x4000000"),
    # so split on ": " (the key/value delimiter).
    parsed: dict[str, str] = {}
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("(bootloader)"):
            line = line[len("(bootloader)") :].strip()
        if not line or line.startswith("all:") or line.startswith("Finished"):
            continue
        if ": " in line:
            key, val = line.split(": ", 1)
            parsed[key.strip()] = val.strip()
        elif line.endswith(":"):
            parsed[line[:-1].strip()] = ""
    return parsed


def inspect_adb_device(adb: str, serial: str, out_dir: Path | None) -> None:
    print(f"\n=== ADB device: {serial} ===")
    props = [
        "ro.product.device",
        "ro.product.model",
        "ro.build.display.id",
        "ro.build.fingerprint",
        "ro.build.version.release",
        "ro.build.version.security_patch",
        "ro.boot.slot_suffix",
        "ro.boot.verifiedbootstate",
        "ro.boot.flash.locked",
        "sys.oem_unlock_allowed",
        "ro.oem_unlock_supported",
        "ro.bootloader",
        "gsm.version.baseband",
    ]
    for prop in props:
        res = run([adb, "-s", serial, "shell", "getprop", prop])
        val = res.stdout.strip() if res.returncode == 0 else f"<err: {res.stderr.strip()}>"
        print(f"  {prop:32s}: {val}")

    uname = run([adb, "-s", serial, "shell", "uname", "-a"])
    if uname.returncode == 0:
        print(f"  {'kernel':32s}: {uname.stdout.strip()}")

    if out_dir is not None:
        target = out_dir / serial
        target.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        full = run([adb, "-s", serial, "shell", "getprop"], timeout=20)
        if full.returncode == 0:
            p = target / f"adb-getprop-{ts}.txt"
            p.write_text(full.stdout, encoding="utf-8")
            print(f"  Saved full getprop -> {p}")


def inspect_fastboot_device(fastboot: str, serial: str, out_dir: Path | None) -> None:
    print(f"\n=== Fastboot device: {serial} ===")
    res = run([fastboot, "-s", serial, "getvar", "all"], timeout=20)
    combined = (res.stdout + "\n" + res.stderr).strip()
    if res.returncode != 0:
        print(f"  ERROR: fastboot getvar all exited with code {res.returncode}")
        if combined:
            print(combined)
        return
    kv = parse_fastboot_getvar(combined)

    summary_keys = [
        "product",
        "variant",
        "hw-revision",
        "version-bootloader",
        "version-baseband",
        "serialno",
        "secure",
        "unlocked",
        "current-slot",
        "slot-count",
        "slot-successful:a",
        "slot-successful:b",
        "slot-unbootable:a",
        "slot-unbootable:b",
        "slot-retry-count:a",
        "slot-retry-count:b",
        "is-userspace",
        "partition-size:boot_a",
        "partition-size:vendor_boot_a",
        "partition-size:init_boot_a",
        "partition-size:dtbo_a",
        "partition-size:super",
        "partition-size:userdata",
        "partition-size:metadata",
    ]
    for key in summary_keys:
        if key in kv:
            print(f"  {key:32s}: {kv[key]}")

    if out_dir is not None:
        target = out_dir / serial
        target.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        p = target / f"fastboot-getvar-all-{ts}.txt"
        p.write_text(combined + "\n", encoding="utf-8")
        print(f"  Saved full getvar all -> {p}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect connected Pixel/Android devices for headless-phone triage.")
    parser.add_argument(
        "--save",
        action="store_true",
        help="Save full getprop / fastboot getvar all snapshots under build/triage/<serial>/",
    )
    args = parser.parse_args()

    adb = find_platform_tool("adb")
    fastboot = find_platform_tool("fastboot")
    print(f"adb      : {adb or 'NOT FOUND'}")
    print(f"fastboot : {fastboot or 'NOT FOUND'}")

    repo_root = Path(__file__).resolve().parent.parent
    out_dir = (repo_root / "build" / "triage") if args.save else None

    found_any = False
    if adb:
        adb_devs = list_adb_devices(adb)
        for serial, info in adb_devs:
            found_any = True
            state = info.split()[0]
            if state == "device":
                inspect_adb_device(adb, serial, out_dir)
            else:
                print(f"\n=== ADB device: {serial} ({info}) ===")
                print("  Not authorized / not ready for shell inspection.")

    if fastboot:
        fb_devs = list_fastboot_devices(fastboot)
        for serial, info in fb_devs:
            found_any = True
            inspect_fastboot_device(fastboot, serial, out_dir)

    if not found_any:
        print("\nNo devices detected in adb or fastboot mode.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
