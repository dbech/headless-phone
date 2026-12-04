#!/usr/bin/env python3
"""Pixel 6 / 6 Pro (GS101) ST VL53L3 Laser Time-of-Flight (LDAF) ranging CLI.

Drives the rear STMicroelectronics VL53L3 multi-object Time-of-Flight laser
rangefinder directly via the kernel `stmvl53l1` misc ioctl interface
(`/dev/ispolin_ranging1`) and Linux input `EV_ABS` event stream
(`STM VL53L1 proximity sensor`).

Subcommands:
  info     Show ToF I2C binding, misc device, and input event device status.
  bind     Load `stmvl53l1` and bind `1-0029` if unbound after boot.
  read     Take N laser distance measurements and print a summary (or JSON).
  stream   Continuously stream real-time millimeter ranging frames.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import select
import signal
import struct
import subprocess
import sys
import time
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]

DEFAULT_RANGING_DEV = pathlib.Path("/dev/ispolin_ranging1")
DEFAULT_I2C_DEV = "1-0029"
DEFAULT_INPUT_SYSFS = pathlib.Path("/sys/class/input")
DEFAULT_I2C_DRIVER_DIR = pathlib.Path("/sys/bus/i2c/drivers/stmvl53l1")

# stmvl53l1_if.h ioctls (_IO('p', nr))
VL53L1_IOCTL_START = 0x7001
VL53L1_IOCTL_STOP = 0x7005
VL53L1_IOCTL_POWER_UP = 0x7006
VL53L1_IOCTL_POWER_DOWN = 0x7007

# Linux input event constants (64-bit struct input_event: sec, usec, type, code, value)
INPUT_EVENT_FMT = "<qqHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)
EV_SYN = 0x00
SYN_REPORT = 0x00
EV_ABS = 0x03

ABS_WHEEL = 8
ABS_BRAKE = 10
ABS_HAT0X = 16
ABS_HAT0Y = 17
ABS_HAT1X = 18
ABS_HAT1Y = 19
ABS_HAT2X = 20
ABS_HAT2Y = 21
ABS_HAT3X = 22
ABS_HAT3Y = 23
ABS_TILT_X = 26
ABS_TILT_Y = 27
ABS_TOOL_WIDTH = 28

RANGE_STATUS_NAMES: dict[int, str] = {
    0: "valid",
    1: "sigma_fail",
    2: "signal_fail",
    3: "min_range_clipped",
    4: "out_of_bounds",
    5: "hardware_fail",
    6: "valid_no_wrap_check",
    7: "wrap_target_fail",
    8: "processing_fail",
    9: "xtalk_signal_fail",
    10: "sync_int",
    11: "merged_pulse",
    12: "lack_of_signal",
    13: "min_range_fail",
    14: "range_invalid",
    255: "none",
}


def _s16(v: int) -> int:
    v &= 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


def decode_multiobject_frame(abs_values: dict[int, int]) -> dict[str, Any]:
    """Decode one EV_SYN-delimited batch of stmvl53l1 EV_ABS reports."""
    tilt_x = abs_values.get(ABS_TILT_X, 0)
    brake = abs_values.get(ABS_BRAKE, 0)
    hat1x = abs_values.get(ABS_HAT1X, 0)
    hat1y = abs_values.get(ABS_HAT1Y, 0)
    hat2x = abs_values.get(ABS_HAT2X, 0)
    hat2y = abs_values.get(ABS_HAT2Y, 0)

    num_objects = (tilt_x >> 6) & 0x3
    stream_count = (tilt_x >> 8) & 0xFF
    roi_number = (tilt_x >> 2) & 0xF
    roi_status = tilt_x & 0x3
    xtalk_changed = bool((tilt_x >> 16) & 0xFF)

    effective_spads = round(((brake >> 16) & 0xFFFF) / 256.0, 2)
    obj0_status = brake & 0xFF
    obj1_status = (brake >> 8) & 0xFF

    ambient_mcps = round(abs_values.get(ABS_WHEEL, 0) / 65536.0, 4)
    dmax_mm = abs_values.get(ABS_TILT_Y, 0)

    objects: list[dict[str, Any]] = []
    if num_objects >= 1 and ABS_HAT1X in abs_values:
        objects.append(
            {
                "index": 0,
                "distance_mm": _s16(hat1x >> 16),
                "sigma_mm": hat1x & 0xFFFF,
                "min_mm": _s16(hat1y >> 16),
                "max_mm": _s16(hat1y & 0xFFFF),
                "signal_mcps": round(abs_values.get(ABS_HAT3X, 0) / 65536.0, 4),
                "status": obj0_status,
                "status_name": RANGE_STATUS_NAMES.get(obj0_status, f"code_{obj0_status}"),
            }
        )
    if num_objects >= 2 and ABS_HAT2X in abs_values:
        objects.append(
            {
                "index": 1,
                "distance_mm": _s16(hat2x >> 16),
                "sigma_mm": hat2x & 0xFFFF,
                "min_mm": _s16(hat2y >> 16),
                "max_mm": _s16(hat2y & 0xFFFF),
                "signal_mcps": round(abs_values.get(ABS_HAT3Y, 0) / 65536.0, 4),
                "status": obj1_status,
                "status_name": RANGE_STATUS_NAMES.get(obj1_status, f"code_{obj1_status}"),
            }
        )

    primary_mm = objects[0]["distance_mm"] if objects else None
    primary_status = objects[0]["status_name"] if objects else "no_target"

    return {
        "timestamp_s": abs_values.get(ABS_HAT0X),
        "timestamp_ns": abs_values.get(ABS_HAT0Y),
        "stream_count": stream_count,
        "num_objects": num_objects,
        "distance_mm": primary_mm,
        "status": primary_status,
        "dmax_mm": dmax_mm,
        "ambient_mcps": ambient_mcps,
        "effective_spads": effective_spads,
        "roi_number": roi_number,
        "roi_status": roi_status,
        "xtalk_changed": xtalk_changed,
        "objects": objects,
    }


def find_tof_input_device(input_sysfs: pathlib.Path = DEFAULT_INPUT_SYSFS) -> pathlib.Path | None:
    """Locate the /dev/input/eventN device belonging to the VL53L1/VL53L3 driver."""
    if not input_sysfs.is_dir():
        return None
    for entry in sorted(input_sysfs.glob("event*")):
        name_file = entry / "device" / "name"
        try:
            name = name_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if "VL53L1" in name.upper() or "VL53L3" in name.upper():
            dev = pathlib.Path("/dev/input") / entry.name
            if dev.exists():
                return dev
    return None


def ensure_bound(
    i2c_dev: str = DEFAULT_I2C_DEV,
    ranging_dev: pathlib.Path = DEFAULT_RANGING_DEV,
    driver_dir: pathlib.Path = DEFAULT_I2C_DRIVER_DIR,
) -> bool:
    """Load stmvl53l1 and bind i2c_dev if the ranging misc node is not present."""
    if ranging_dev.exists():
        return True
    subprocess.run(["modprobe", "stmvl53l1"], check=False, capture_output=True)
    if ranging_dev.exists():
        return True
    bind_path = driver_dir / "bind"
    if bind_path.exists():
        try:
            with open(bind_path, "w", encoding="utf-8") as f:
                f.write(i2c_dev)
        except OSError:
            pass
    for _ in range(10):
        if ranging_dev.exists():
            return True
        time.sleep(0.05)
    return ranging_dev.exists()


class ToFSession:
    """Context manager powering up and starting continuous VL53L3 ranging."""

    def __init__(self, ranging_dev: pathlib.Path, input_dev: pathlib.Path) -> None:
        self.ranging_dev = ranging_dev
        self.input_dev = input_dev
        self._rfd: int | None = None
        self._efd: int | None = None
        self._powered = False
        self._started = False

    def __enter__(self) -> "ToFSession":
        if fcntl is None:
            raise RuntimeError("fcntl is unavailable on this platform")
        try:
            self._rfd = os.open(str(self.ranging_dev), os.O_RDWR)
            self._efd = os.open(str(self.input_dev), os.O_RDONLY | os.O_NONBLOCK)
            fcntl.ioctl(self._rfd, VL53L1_IOCTL_POWER_UP)
            self._powered = True
            fcntl.ioctl(self._rfd, VL53L1_IOCTL_START)
            self._started = True
        except BaseException:
            self._cleanup()
            raise
        return self

    def _cleanup(self) -> None:
        if self._rfd is not None and fcntl is not None:
            if self._started:
                try:
                    fcntl.ioctl(self._rfd, VL53L1_IOCTL_STOP)
                except OSError:
                    pass
                self._started = False
            if self._powered:
                try:
                    fcntl.ioctl(self._rfd, VL53L1_IOCTL_POWER_DOWN)
                except OSError:
                    pass
                self._powered = False
        if self._efd is not None:
            try:
                os.close(self._efd)
            except OSError:
                pass
            self._efd = None
        if self._rfd is not None:
            try:
                os.close(self._rfd)
            except OSError:
                pass
            self._rfd = None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cleanup()

    def read_frame(
        self,
        timeout_s: float = 2.0,
        *,
        stop_fn: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Read one complete EV_SYN-terminated ranging frame."""
        assert self._efd is not None
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError(f"timeout must be a finite number > 0, got {timeout_s}")
        deadline = time.monotonic() + timeout_s
        buf = bytearray()
        abs_values: dict[int, int] = {}

        while True:
            if stop_fn is not None and stop_fn():
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            rlist, _, _ = select.select([self._efd], [], [], min(rem, 0.2))
            if not rlist:
                continue
            try:
                chunk = os.read(self._efd, INPUT_EVENT_SIZE * 64)
            except BlockingIOError:
                continue
            if not chunk:
                return None
            buf.extend(chunk)
            while len(buf) >= INPUT_EVENT_SIZE:
                raw = bytes(buf[:INPUT_EVENT_SIZE])
                del buf[:INPUT_EVENT_SIZE]
                _sec, _usec, ev_type, ev_code, ev_val = struct.unpack(INPUT_EVENT_FMT, raw)
                if ev_type == EV_ABS:
                    abs_values[ev_code] = ev_val
                elif ev_type == EV_SYN and ev_code == SYN_REPORT:
                    if abs_values:
                        return decode_multiobject_frame(abs_values)
                    abs_values.clear()


def cmd_info(args: argparse.Namespace) -> int:
    ranging_dev = pathlib.Path(args.device)
    input_dev = find_tof_input_device()
    i2c_path = pathlib.Path("/sys/bus/i2c/devices") / args.i2c_dev
    driver_link = i2c_path / "driver"
    bound_driver = driver_link.resolve().name if driver_link.is_symlink() else None
    data = {
        "i2c_device": args.i2c_dev,
        "i2c_present": i2c_path.exists(),
        "bound_driver": bound_driver,
        "ranging_device": str(ranging_dev),
        "ranging_present": ranging_dev.exists(),
        "input_device": str(input_dev) if input_dev else None,
        "ready": ranging_dev.exists() and input_dev is not None,
    }
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"VL53L3 Laser ToF: {'READY' if data['ready'] else 'UNBOUND'}")
        print(f"  I2C device:     {data['i2c_device']} (driver={data['bound_driver'] or 'none'})")
        print(f"  Ranging node:   {data['ranging_device']} ({'present' if data['ranging_present'] else 'missing'})")
        print(f"  Input stream:   {data['input_device'] or 'missing'}")
    return 0 if data["ready"] else 1


def cmd_bind(args: argparse.Namespace) -> int:
    ok = ensure_bound(args.i2c_dev, pathlib.Path(args.device))
    input_dev = find_tof_input_device()
    if args.json:
        print(json.dumps({"bound": ok, "device": args.device, "input_device": str(input_dev) if input_dev else None}))
    else:
        print(f"stmvl53l1 bind ({args.i2c_dev}): {'OK' if ok else 'FAILED'} -> {args.device}, {input_dev}")
    return 0 if (ok and input_dev is not None) else 1


def _open_ready_devices(args: argparse.Namespace) -> tuple[pathlib.Path, pathlib.Path]:
    ranging_dev = pathlib.Path(args.device)
    if not ranging_dev.exists() and args.auto_bind:
        ensure_bound(args.i2c_dev, ranging_dev)
    if not ranging_dev.exists():
        raise FileNotFoundError(f"{ranging_dev} not found (try running with sudo or 'bind')")
    input_dev = find_tof_input_device()
    if input_dev is None:
        raise FileNotFoundError("VL53L1/VL53L3 input event device not found under /sys/class/input")
    return ranging_dev, input_dev


def cmd_read(args: argparse.Namespace) -> int:
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise ValueError(f"--timeout must be finite and > 0, got {args.timeout}")
    if args.samples < 1:
        raise ValueError(f"--samples must be >= 1, got {args.samples}")
    ranging_dev, input_dev = _open_ready_devices(args)
    stop = False

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    prev_int = signal.signal(signal.SIGINT, _handle_sig)
    prev_term = signal.signal(signal.SIGTERM, _handle_sig)
    frames: list[dict[str, Any]] = []
    try:
        with ToFSession(ranging_dev, input_dev) as sess:
            for _ in range(args.samples):
                if stop:
                    break
                frame = sess.read_frame(timeout_s=args.timeout, stop_fn=lambda: stop)
                if frame is None:
                    break
                frames.append(frame)
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)

    valid_dists = [
        f["distance_mm"]
        for f in frames
        if f["distance_mm"] is not None and f["status"] == "valid"
    ]
    summary = {
        "samples": len(frames),
        "valid_samples": len(valid_dists),
        "median_mm": sorted(valid_dists)[len(valid_dists) // 2] if valid_dists else None,
        "mean_mm": round(sum(valid_dists) / len(valid_dists), 2) if valid_dists else None,
        "min_mm": min(valid_dists) if valid_dists else None,
        "max_mm": max(valid_dists) if valid_dists else None,
        "frames": frames,
    }
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        if valid_dists:
            print(
                f"Distance: {summary['median_mm']} mm (mean {summary['mean_mm']} mm, "
                f"range {summary['min_mm']}..{summary['max_mm']} mm, "
                f"{summary['valid_samples']}/{summary['samples']} valid)"
            )
            last = frames[-1]
            if last["objects"]:
                obj = last["objects"][0]
                print(
                    f"  Signal: {obj['signal_mcps']:.2f} MCPS | Ambient: {last['ambient_mcps']:.2f} MCPS | "
                    f"Sigma: {obj['sigma_mm']} mm | SPADs: {last['effective_spads']}"
                )
        else:
            print(f"No valid target detected ({len(frames)} frames read).")
    return 0 if frames else 1


def cmd_stream(args: argparse.Namespace) -> int:
    if not math.isfinite(args.duration) or args.duration < 0:
        raise ValueError(f"--duration must be finite and >= 0, got {args.duration}")
    ranging_dev, input_dev = _open_ready_devices(args)
    stop = False

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    deadline = time.monotonic() + args.duration if args.duration > 0 else None
    count = 0
    with ToFSession(ranging_dev, input_dev) as sess:
        while not stop:
            if deadline is not None and time.monotonic() >= deadline:
                break
            if args.count > 0 and count >= args.count:
                break
            frame = sess.read_frame(timeout_s=1.0, stop_fn=lambda: stop)
            if frame is None:
                continue
            count += 1
            if args.json:
                print(json.dumps(frame), flush=True)
            else:
                if frame["objects"]:
                    parts = [
                        f"obj{o['index']}={o['distance_mm']}mm(±{o['sigma_mm']}mm,{o['signal_mcps']:.1f}MCPS,{o['status_name']})"
                        for o in frame["objects"]
                    ]
                    print(f"[{count:04d}] {' | '.join(parts)} amb={frame['ambient_mcps']:.2f}MCPS", flush=True)
                else:
                    print(f"[{count:04d}] no_target amb={frame['ambient_mcps']:.2f}MCPS", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pixel 6 / 6 Pro ST VL53L3 Laser Time-of-Flight ranging CLI")
    p.add_argument("--device", default=str(DEFAULT_RANGING_DEV), help="Ranging misc device path")
    p.add_argument("--i2c-dev", default=DEFAULT_I2C_DEV, help="I2C device name (default: 1-0029)")
    p.add_argument("--no-auto-bind", dest="auto_bind", action="store_false", help="Do not auto-bind stmvl53l1")
    p.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("info", help="Show ToF driver and device status").set_defaults(func=cmd_info)
    sub.add_parser("bind", help="Load and bind stmvl53l1 driver").set_defaults(func=cmd_bind)

    p_read = sub.add_parser("read", help="Read N laser distance samples")
    p_read.add_argument("--samples", type=int, default=5, help="Number of frames to read (default: 5)")
    p_read.add_argument("--timeout", type=float, default=2.0, help="Per-frame timeout in seconds")
    p_read.set_defaults(func=cmd_read)

    p_stream = sub.add_parser("stream", help="Stream continuous laser distance readings")
    p_stream.add_argument("--duration", type=float, default=0.0, help="Stop after N seconds (0 = infinite)")
    p_stream.add_argument("--count", type=int, default=0, help="Stop after N frames (0 = infinite)")
    p_stream.set_defaults(func=cmd_stream)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError) as exc:
        print(f"headless-tof: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
