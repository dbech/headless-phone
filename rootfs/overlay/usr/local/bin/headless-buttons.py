#!/usr/bin/env python3
"""Pixel 6 / 6 Pro (GS101) physical hardware buttons CLI (`gpio_keys`).

Monitors the physical Power, Volume Up, and Volume Down buttons via Linux
evdev (`/dev/input/event*` matching `gpio_keys`), reporting press, release,
and short/long-press duration for headless automation triggers.

Subcommands:
  info     Show gpio_keys input device path and supported key mappings.
  watch    Stream button press/release events (plain text or NDJSON).
  wait     Wait for a single matching button press/release (exit 124 on timeout).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import select
import signal
import struct
import sys
import time
from typing import Any

DEFAULT_INPUT_SYSFS = pathlib.Path("/sys/class/input")

INPUT_EVENT_FMT = "<qqHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)
EV_KEY = 0x01

KEY_CODE_NAMES: dict[int, str] = {
    114: "vol_down",
    115: "vol_up",
    116: "power",
}
NAME_TO_KEY_CODE: dict[str, int] = {v: k for k, v in KEY_CODE_NAMES.items()}


def find_gpio_keys_device(input_sysfs: pathlib.Path = DEFAULT_INPUT_SYSFS) -> pathlib.Path | None:
    """Locate the /dev/input/eventN device belonging to gpio_keys."""
    if not input_sysfs.is_dir():
        return None
    for entry in sorted(input_sysfs.glob("event*")):
        name_file = entry / "device" / "name"
        try:
            name = name_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if name == "gpio_keys":
            dev = pathlib.Path("/dev/input") / entry.name
            if dev.exists():
                return dev
    return None


class ButtonTracker:
    """Track press timestamps to classify short vs long button presses."""

    def __init__(self, long_press_ms: int = 1000) -> None:
        self.long_press_ms = long_press_ms
        self._pressed_at: dict[int, float] = {}

    def feed_raw_event(self, sec: int, usec: int, ev_type: int, ev_code: int, ev_val: int) -> dict[str, Any] | None:
        if ev_type != EV_KEY:
            return None
        if ev_val not in (0, 1):  # ignore autorepeat (2)
            return None
        ts = sec + usec / 1_000_000.0
        key_name = KEY_CODE_NAMES.get(ev_code, f"key_{ev_code}")
        if ev_val == 1:
            self._pressed_at[ev_code] = ts
            return {
                "timestamp": round(ts, 6),
                "code": ev_code,
                "key": key_name,
                "action": "press",
                "duration_ms": None,
                "press_type": None,
            }
        started = self._pressed_at.pop(ev_code, None)
        dur_ms = round((ts - started) * 1000.0, 1) if started is not None and ts >= started else None
        press_type = None
        if dur_ms is not None:
            press_type = "long_press" if dur_ms >= self.long_press_ms else "short_press"
        return {
            "timestamp": round(ts, 6),
            "code": ev_code,
            "key": key_name,
            "action": "release",
            "duration_ms": dur_ms,
            "press_type": press_type,
        }


def _resolve_device(args: argparse.Namespace) -> pathlib.Path:
    if args.device:
        dev = pathlib.Path(args.device)
        if not dev.exists():
            raise FileNotFoundError(f"input device {dev} does not exist")
        return dev
    dev = find_gpio_keys_device()
    if dev is None:
        raise FileNotFoundError("gpio_keys input device not found under /sys/class/input")
    return dev


def cmd_info(args: argparse.Namespace) -> int:
    dev = find_gpio_keys_device() if not args.device else pathlib.Path(args.device)
    exists = dev is not None and dev.exists()
    data = {
        "device": str(dev) if dev else None,
        "present": exists,
        "keys": KEY_CODE_NAMES,
    }
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"Physical Buttons (gpio_keys): {'READY' if exists else 'MISSING'}")
        print(f"  Device: {data['device'] or 'none'}")
        print("  Keys:   " + ", ".join(f"{name}({code})" for code, name in sorted(KEY_CODE_NAMES.items())))
    return 0 if exists else 1


def _stream_events(
    dev: pathlib.Path,
    *,
    long_press_ms: int,
    duration_s: float = 0.0,
    max_events: int = 0,
    wait_key: str | None = None,
    as_json: bool = False,
) -> int:
    stop = False

    def _on_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    tracker = ButtonTracker(long_press_ms=long_press_ms)
    deadline = time.monotonic() + duration_s if duration_s > 0 else None
    seen = 0

    fd = os.open(str(dev), os.O_RDONLY | os.O_NONBLOCK)
    try:
        buf = bytearray()
        while not stop:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return 124 if wait_key is not None else 0
                poll_timeout = min(rem, 0.25)
            else:
                poll_timeout = 0.25

            rlist, _, _ = select.select([fd], [], [], poll_timeout)
            if not rlist:
                continue
            try:
                chunk = os.read(fd, INPUT_EVENT_SIZE * 32)
            except BlockingIOError:
                continue
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= INPUT_EVENT_SIZE:
                raw = bytes(buf[:INPUT_EVENT_SIZE])
                del buf[:INPUT_EVENT_SIZE]
                sec, usec, ev_type, ev_code, ev_val = struct.unpack(INPUT_EVENT_FMT, raw)
                ev = tracker.feed_raw_event(sec, usec, ev_type, ev_code, ev_val)
                if ev is None:
                    continue
                if wait_key is not None:
                    if ev["action"] != "release":
                        continue
                    if wait_key != "any" and ev["key"] != wait_key:
                        continue
                    if as_json:
                        print(json.dumps(ev), flush=True)
                    else:
                        print(f"{ev['key']} {ev['press_type'] or 'release'} ({ev['duration_ms']} ms)", flush=True)
                    return 0
                seen += 1
                if as_json:
                    print(json.dumps(ev), flush=True)
                else:
                    extra = f" ({ev['press_type']}, {ev['duration_ms']} ms)" if ev["duration_ms"] is not None else ""
                    print(f"[{ev['timestamp']:.3f}] {ev['key']:8s} {ev['action']}{extra}", flush=True)
                if max_events > 0 and seen >= max_events:
                    return 0
    finally:
        os.close(fd)
    return 1 if wait_key is not None else 0


def cmd_watch(args: argparse.Namespace) -> int:
    dev = _resolve_device(args)
    return _stream_events(
        dev,
        long_press_ms=args.long_press_ms,
        duration_s=args.duration,
        max_events=args.count,
        as_json=args.json,
    )


def cmd_wait(args: argparse.Namespace) -> int:
    dev = _resolve_device(args)
    return _stream_events(
        dev,
        long_press_ms=args.long_press_ms,
        duration_s=args.timeout,
        wait_key=args.key,
        as_json=args.json,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pixel 6 / 6 Pro physical hardware buttons CLI (gpio_keys)")
    p.add_argument("--device", default=None, help="Explicit /dev/input/eventN path")
    p.add_argument("--long-press-ms", type=int, default=1000, help="Long-press threshold in ms (default: 1000)")
    p.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("info", help="Show gpio_keys device status").set_defaults(func=cmd_info)

    p_watch = sub.add_parser("watch", help="Stream physical button events")
    p_watch.add_argument("--duration", type=float, default=0.0, help="Stop after N seconds (0 = infinite)")
    p_watch.add_argument("--count", type=int, default=0, help="Stop after N events (0 = infinite)")
    p_watch.set_defaults(func=cmd_watch)

    p_wait = sub.add_parser("wait", help="Wait for a single matching button press/release")
    p_wait.add_argument("--key", choices=("any", "power", "vol_up", "vol_down"), default="any")
    p_wait.add_argument("--timeout", type=float, default=30.0, help="Timeout in seconds (0 = infinite)")
    p_wait.set_defaults(func=cmd_wait)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"headless-buttons: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
