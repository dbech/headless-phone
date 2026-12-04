#!/usr/bin/env python3
"""Pixel 6 / 6 Pro (GS101) Always-On Compute (AoC) Context Hub Sensors CLI.

Streams all 38 hardware & fused sensors from the AoC DSP (`/dev/acd-com.google.usf`
via `aoc_channel_dev`) directly on vanilla Debian arm64 Linux — Accelerometer
(LSM6DSR), Gyroscope, Magnetometer (dual MMC56X3X), Barometer (ICP-10101),
Ambient Light & Proximity (TMD3719), Rear Spectral Light (VD6282), Gravity,
Rotation Vector, Step Counter, IMU/Baro Temperatures, and more — with zero
Android init, zero servicemanager, and zero proprietary binary redistribution.

Subcommands:
  setup    Prepare ephemeral /run/headless-bionic runtime from super (idempotent).
  teardown Remove /run/headless-bionic runtime artifacts.
  status   Check aoc_channel_dev binding, /dev/acd-com.google.usf, and worker readiness.
  list     List all AoC USF sensors reported by sensors.usf.so.
  read     Sample one or more sensors and print latest readings (human or JSON).
  stream   Continuously stream sensor samples (plain text or NDJSON).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import shlex
import subprocess
import sys
from typing import Any

DEFAULT_LIB_DIR = pathlib.Path("/usr/local/lib/headless-sensors")
DEFAULT_RUNTIME_DIR = pathlib.Path("/run/headless-bionic")
DEFAULT_USF_SYSFS = pathlib.Path("/sys/devices/platform/19000000.aoc/com.google.usf")
DEFAULT_PERSIST_DEV = pathlib.Path("/dev/disk/by-partlabel/persist")

# Friendly sensor aliases -> Android sensor type IDs
SENSOR_ALIASES: dict[str, int] = {
    "accel": 1,
    "mag": 2,
    "orientation": 3,
    "gyro": 4,
    "light": 5,
    "als": 5,
    "baro": 6,
    "pressure": 6,
    "prox": 8,
    "proximity": 8,
    "gravity": 9,
    "linear_accel": 10,
    "rotation": 11,
    "game_rotation": 15,
    "step_detector": 18,
    "step_counter": 19,
    "tilt": 22,
    "imu_temp": 65538,
    "baro_temp": 65539,
    "rear_light": 65545,
}

TYPE_UNITS: dict[int, tuple[str, int]] = {
    1: ("m/s^2", 3),
    2: ("uT", 3),
    3: ("deg", 3),
    4: ("rad/s", 3),
    5: ("lux", 1),
    6: ("hPa", 1),
    8: ("cm", 1),
    9: ("m/s^2", 3),
    10: ("m/s^2", 3),
    11: ("quat", 4),
    14: ("uT", 6),
    15: ("quat", 4),
    16: ("rad/s", 6),
    19: ("steps", 1),
    65538: ("C", 1),
    65539: ("C", 1),
    65545: ("lux", 1),
}

DEFAULT_READ_GROUP = ("accel", "gyro", "mag", "baro", "light", "prox")


def _load_bionic_helper() -> Any:
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent / "lib" / "headless_bionic.py",
        pathlib.Path("/usr/local/lib/headless_bionic.py"),
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("headless_bionic", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate headless_bionic.py")


def get_usf_driver(usf_sysfs: pathlib.Path = DEFAULT_USF_SYSFS) -> str | None:
    drv = usf_sysfs / "driver"
    if drv.is_symlink():
        return drv.resolve().name
    return None


DEFAULT_AOC_BUS_DRIVERS = pathlib.Path("/sys/bus/aoc/drivers")
USF_AOC_DEVICES = ("com.google.usf", "com.google.usf.non_wake_up", "usf_sh_mem_doorbell")


def ensure_aoc_channel_driver(
    usf_sysfs: pathlib.Path = DEFAULT_USF_SYSFS,
    drivers_dir: pathlib.Path = DEFAULT_AOC_BUS_DRIVERS,
) -> str | None:
    """Ensure com.google.usf is bound to `aoc_chan` (aoc_channel_dev), not `aoc_char`.

    Uses scoped per-device sysfs unbind/bind rather than unloading `aoc_char_dev`
    so unrelated AoC char clients remain undisturbed.
    """
    cur = get_usf_driver(usf_sysfs)
    if cur == "aoc_chan":
        return cur
    mp = subprocess.run(["modprobe", "aoc_channel_dev"], capture_output=True, text=True, check=False)
    if mp.returncode != 0:
        raise RuntimeError(f"modprobe aoc_channel_dev failed: {mp.stderr.strip()}")

    char_unbind = drivers_dir / "aoc_char" / "unbind"
    chan_bind = drivers_dir / "aoc_chan" / "bind"
    if not chan_bind.exists():
        raise RuntimeError(f"aoc_chan driver sysfs bind node missing at {chan_bind}")

    for dev_name in USF_AOC_DEVICES:
        dev_sysfs = usf_sysfs.parent / dev_name
        if not dev_sysfs.exists():
            continue
        drv_link = dev_sysfs / "driver"
        cur_drv = drv_link.resolve().name if drv_link.is_symlink() else None
        if cur_drv == "aoc_chan":
            continue
        if cur_drv == "aoc_char" and char_unbind.exists():
            with open(char_unbind, "w", encoding="utf-8") as f:
                f.write(dev_name)
        with open(chan_bind, "w", encoding="utf-8") as f:
            f.write(dev_name)
    return get_usf_driver(usf_sysfs)


def select_sensor_handles(
    sensors: list[dict[str, Any]],
    spec: str,
) -> list[dict[str, Any]]:
    """Resolve comma-separated aliases, type IDs, or handles against `list` output."""
    tokens = [t.strip().lower() for t in spec.split(",") if t.strip()]
    if not tokens:
        tokens = list(DEFAULT_READ_GROUP)
    if "all" in tokens:
        return [s for s in sensors if s.get("type") in (1, 2, 4, 5, 6, 8, 9, 10, 11, 19, 65538, 65539, 65545)]

    chosen: list[dict[str, Any]] = []
    seen_handles: set[int] = set()
    by_handle = {int(s["handle"]): s for s in sensors}
    for tok in tokens:
        if tok in SENSOR_ALIASES:
            want_type = SENSOR_ALIASES[tok]
            match = next((s for s in sensors if int(s["type"]) == want_type), None)
            if match and int(match["handle"]) not in seen_handles:
                seen_handles.add(int(match["handle"]))
                chosen.append(match)
            continue
        if tok.isdigit():
            val = int(tok)
            if val in by_handle and val not in seen_handles:
                seen_handles.add(val)
                chosen.append(by_handle[val])
                continue
            match = next((s for s in sensors if int(s["type"]) == val), None)
            if match and int(match["handle"]) not in seen_handles:
                seen_handles.add(int(match["handle"]))
                chosen.append(match)
            continue
        match = next((s for s in sensors if tok in str(s.get("name", "")).lower()), None)
        if match and int(match["handle"]) not in seen_handles:
            seen_handles.add(int(match["handle"]))
            chosen.append(match)
    return chosen


def format_sample_line(sample: dict[str, Any], sensor_by_handle: dict[int, dict[str, Any]]) -> str:
    handle = int(sample["handle"])
    stype = int(sample["type"])
    info = sensor_by_handle.get(handle, {})
    name = info.get("name", f"handle_{handle}")
    unit, arity = TYPE_UNITS.get(stype, ("", 3))
    vals = sample.get("values", [])[:arity]
    vals_str = ", ".join(f"{v:.4f}" for v in vals)
    return f"{name:32s} [{vals_str}] {unit}".rstrip()


def _build_ns_worker_cmd(
    worker_args: list[str],
    *,
    bio: Any,
    paths: dict[str, pathlib.Path],
    runtime_dir: pathlib.Path,
    lib_dir: pathlib.Path,
) -> list[str]:
    lib_dir = bio.verify_trusted_path(lib_dir, expect_dir=True, allow_missing_leaf=False)
    worker = bio.verify_trusted_path(lib_dir / "headless-sensors-worker", expect_dir=False, strict_ancestors=False)
    shim = bio.verify_trusted_path(lib_dir / "shim" / "libheadless_nobinder.so", expect_dir=False, strict_ancestors=False)

    ld_path = bio.build_ld_library_path(runtime_dir, paths=paths)
    q_cmd = " ".join(shlex.quote(a) for a in [str(paths["linker"]), str(worker), *worker_args])
    persist_dev = str(DEFAULT_PERSIST_DEV)

    # Build a private /dev tmpfs inside unshare -m so host /dev is NEVER mutated,
    # and mount `persist` strictly read-only (`ro,noload`) inside the namespace.
    ns_script = "\n".join(
        [
            "set -eu",
            "mount --make-rprivate /",
            "mkdir -p /data/vendor/sensors/registry /data/vendor/sensors/debug /mnt/vendor/persist",
            f"if [ -b {shlex.quote(persist_dev)} ]; then",
            f"  mount -o ro,noload {shlex.quote(persist_dev)} /mnt/vendor/persist",
            "fi",
            "PRIV_DEV=/run/headless-sensors-dev",
            "mkdir -p \"$PRIV_DEV\"",
            "mount -t tmpfs -o mode=0755,nosuid,noexec tmpfs \"$PRIV_DEV\"",
            "mkdir -p \"$PRIV_DEV/binderfs\"",
            "mount -t binder binder \"$PRIV_DEV/binderfs\"",
            "ln -s binderfs/binder \"$PRIV_DEV/binder\"",
            "ln -s binderfs/vndbinder \"$PRIV_DEV/vndbinder\"",
            "ln -s binderfs/hwbinder \"$PRIV_DEV/hwbinder\"",
            "for node in null zero full urandom random aoc acd-com.google.usf acd-com.google.usf.non_wake_up acd-usf_sh_mem_doorbell acd-control acd-logging; do",
            "  if [ -e \"/dev/$node\" ]; then",
            "    : > \"$PRIV_DEV/$node\"",
            "    mount --bind \"/dev/$node\" \"$PRIV_DEV/$node\"",
            "  fi",
            "done",
            "mount --move \"$PRIV_DEV\" /dev",
            f"export LD_PRELOAD={shlex.quote(str(shim))}",
            f"export LD_LIBRARY_PATH={shlex.quote(ld_path)}",
            f"exec {q_cmd}",
        ]
    )
    return ["unshare", "-m", "--", "/bin/sh", "-c", ns_script]


def _ensure_ready(args: argparse.Namespace) -> None:
    bio = _load_bionic_helper()
    bio.require_root(args.command)
    drv = ensure_aoc_channel_driver()
    if drv != "aoc_chan":
        raise RuntimeError(
            f"com.google.usf bound to '{drv}' instead of 'aoc_chan' (load aoc_channel_dev before aoc_char_dev)"
        )


def _fetch_sensor_list(args: argparse.Namespace, bio: Any, paths: dict[str, pathlib.Path]) -> list[dict[str, Any]]:
    cmd = _build_ns_worker_cmd(
        ["list"],
        bio=bio,
        paths=paths,
        runtime_dir=pathlib.Path(args.runtime_dir),
        lib_dir=pathlib.Path(args.lib_dir),
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"sensor worker list failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def cmd_setup(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    res = bio.setup_runtime(pathlib.Path(args.runtime_dir), force=args.force)
    drv = ensure_aoc_channel_driver()
    res["usf_driver"] = drv
    print(json.dumps(res, indent=2))
    return 0


def cmd_teardown(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    bio.teardown_runtime(pathlib.Path(args.runtime_dir))
    print(json.dumps({"status": "ok"}))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    bio = _load_bionic_helper()
    runtime_dir = pathlib.Path(args.runtime_dir)
    lib_dir = pathlib.Path(args.lib_dir)
    usf_dev = pathlib.Path("/dev/acd-com.google.usf")
    drv = get_usf_driver()
    data = {
        "usf_device": str(usf_dev),
        "usf_present": usf_dev.exists(),
        "usf_driver": drv,
        "aoc_channel_ok": drv == "aoc_chan",
        "vendor_hal_present": pathlib.Path("/vendor/lib64/sensors.usf.so").is_file(),
        "worker_present": (lib_dir / "headless-sensors-worker").is_file(),
        "bionic_ready": bio.is_runtime_ready(runtime_dir),
        "persist_partition_present": DEFAULT_PERSIST_DEV.exists(),
    }
    data["ready"] = bool(
        data["usf_present"] and data["aoc_channel_ok"] and data["vendor_hal_present"] and data["worker_present"]
    )
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"AoC Context Hub Sensors: {'READY' if data['ready'] else 'NOT READY'}")
        print(f"  USF device:     {data['usf_device']} (driver={drv or 'none'})")
        print(f"  Worker binary:  {'present' if data['worker_present'] else 'missing'}")
        print(f"  Bionic runtime: {'ready' if data['bionic_ready'] else 'not staged (auto-stages on run)'}")
    return 0 if data["ready"] else 1


def cmd_list(args: argparse.Namespace) -> int:
    _ensure_ready(args)
    bio = _load_bionic_helper()
    with bio.use_runtime(pathlib.Path(args.runtime_dir), auto_setup=True) as paths:
        sensors = _fetch_sensor_list(args, bio, paths)
    if args.json:
        print(json.dumps(sensors, indent=2))
    else:
        print(f"AoC Context Hub Sensors ({len(sensors)} total):")
        for s in sensors:
            print(
                f"  handle={s['handle']:6d} type={s['type']:6d} minDelay={s['min_delay_us']:7d}us "
                f"name={s['name']}"
            )
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    _ensure_ready(args)
    bio = _load_bionic_helper()
    runtime_dir = pathlib.Path(args.runtime_dir)
    with bio.use_runtime(runtime_dir, auto_setup=True) as paths:
        sensors = _fetch_sensor_list(args, bio, paths)
        chosen = select_sensor_handles(sensors, args.sensors)
        if not chosen:
            raise ValueError(f"no sensors matched '{args.sensors}'")
        by_handle = {int(s["handle"]): s for s in chosen}
        handle_csv = ",".join(str(s["handle"]) for s in chosen)
        period_ns = max(1_000_000, int(1_000_000_000 / max(args.rate, 0.5)))
        target_samples = max(len(chosen) * args.samples, args.samples)
        timeout_ms = int(args.timeout * 1000)

        cmd = _build_ns_worker_cmd(
            ["read", handle_csv, str(period_ns), str(target_samples), str(timeout_ms)],
            bio=bio,
            paths=paths,
            runtime_dir=runtime_dir,
            lib_dir=pathlib.Path(args.lib_dir),
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"sensor read failed (rc={proc.returncode}): {proc.stderr.strip()}")

    latest: dict[int, dict[str, Any]] = {}
    samples: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        ev = json.loads(line)
        info = by_handle.get(int(ev["handle"]), {})
        ev["name"] = info.get("name", "")
        samples.append(ev)
        latest[int(ev["handle"])] = ev

    if args.json:
        print(json.dumps({"sensors": list(latest.values()), "total_samples": len(samples)}, indent=2))
    else:
        for s in chosen:
            h = int(s["handle"])
            if h in latest:
                print(format_sample_line(latest[h], by_handle))
            else:
                print(f"{s['name']:32s} (no sample within {args.timeout}s)")
    return 0 if latest else 1


def cmd_stream(args: argparse.Namespace) -> int:
    _ensure_ready(args)
    bio = _load_bionic_helper()
    runtime_dir = pathlib.Path(args.runtime_dir)
    interrupted = False
    with bio.use_runtime(runtime_dir, auto_setup=True) as paths:
        sensors = _fetch_sensor_list(args, bio, paths)
        chosen = select_sensor_handles(sensors, args.sensors)
        if not chosen:
            raise ValueError(f"no sensors matched '{args.sensors}'")
        by_handle = {int(s["handle"]): s for s in chosen}
        handle_csv = ",".join(str(s["handle"]) for s in chosen)
        period_ns = max(1_000_000, int(1_000_000_000 / max(args.rate, 0.5)))
        timeout_ms = int(args.duration * 1000) if args.duration > 0 else 0

        cmd = _build_ns_worker_cmd(
            ["read", handle_csv, str(period_ns), str(args.count), str(timeout_ms)],
            bio=bio,
            paths=paths,
            runtime_dir=runtime_dir,
            lib_dir=pathlib.Path(args.lib_dir),
        )
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                ev = json.loads(line)
                info = by_handle.get(int(ev["handle"]), {})
                ev["name"] = info.get("name", "")
                if args.json:
                    print(json.dumps(ev), flush=True)
                else:
                    print(format_sample_line(ev, by_handle), flush=True)
        except KeyboardInterrupt:
            interrupted = True
            proc.terminate()
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            else:
                proc.wait()
    if interrupted:
        return 0
    return 0 if proc.returncode == 0 else int(proc.returncode or 1)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pixel 6 / 6 Pro AoC Context Hub Always-On Sensors CLI")
    p.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="Bionic runtime staging dir")
    p.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR), help="Worker + shim install dir")
    p.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = p.add_subparsers(dest="command", required=True)
    p_setup = sub.add_parser("setup", help="Extract bionic runtime from super and ensure aoc_channel_dev")
    p_setup.add_argument("--force", action="store_true", help="Force re-extraction")
    p_setup.set_defaults(func=cmd_setup)

    sub.add_parser("teardown", help="Remove ephemeral bionic runtime").set_defaults(func=cmd_teardown)
    sub.add_parser("status", help="Check AoC USF sensor readiness").set_defaults(func=cmd_status)
    sub.add_parser("list", help="List all AoC USF sensors").set_defaults(func=cmd_list)

    p_read = sub.add_parser("read", help="Sample one or more sensors")
    p_read.add_argument(
        "--sensors",
        default=",".join(DEFAULT_READ_GROUP),
        help="Comma-separated aliases (accel,gyro,mag,baro,light,prox,imu_temp,baro_temp,rear_light,all), type IDs, or handles",
    )
    p_read.add_argument("--samples", type=int, default=3, help="Target samples per sensor (default: 3)")
    p_read.add_argument("--rate", type=float, default=20.0, help="Sampling rate in Hz (default: 20)")
    p_read.add_argument("--timeout", type=float, default=3.0, help="Timeout in seconds (default: 3.0)")
    p_read.set_defaults(func=cmd_read)

    p_stream = sub.add_parser("stream", help="Stream live sensor samples")
    p_stream.add_argument("--sensors", default="accel,gyro,baro", help="Comma-separated sensors to stream")
    p_stream.add_argument("--rate", type=float, default=10.0, help="Sampling rate in Hz (default: 10)")
    p_stream.add_argument("--duration", type=float, default=0.0, help="Stop after N seconds (0 = infinite)")
    p_stream.add_argument("--count", type=int, default=0, help="Stop after N samples (0 = infinite)")
    p_stream.set_defaults(func=cmd_stream)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"headless-sensors: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
