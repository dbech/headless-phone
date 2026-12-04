#!/usr/bin/env python3
"""Precision LRA haptics CLI for Pixel 6 / 6 Pro Cirrus Logic CS40L25A (`haptics_cs40l2x`).

Controls `/sys/class/leds/vibrator` and the underlying `cs40l2x` I2C device sysfs
interface once `/vendor/firmware/cs40l25a_clab.wmfw` + `cs40l20.bin` are loaded.

Subcommands:
  - info:    print firmware revision, loaded wavetable, resonant f0, and state
  - buzz:    timed vibration pulse (`--duration` ms, `--gain` 1..100%)
  - effect:  trigger one of the preloaded Cirrus crisp haptic waveforms (index 0..N-1)
  - pattern: play a preset (`click`, `double`, `alert`, `heartbeat`) or custom
             `on_ms,off_ms,on_ms,...` sequence
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import pathlib
import signal
import stat
import sys
import time
from typing import Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

DEFAULT_LOCK_PATH = pathlib.Path("/run/headless-haptics.lock")


DEFAULT_LED_DIR = pathlib.Path("/sys/class/leds/vibrator")
MAX_DURATION_MS = 10000
MAX_DIG_SCALE = 100  # CS40L25A dig_scale attenuation percentage (0 = full, 100 = silent)

PRESET_PATTERNS: dict[str, list[int]] = {
    "click": [25],
    "double": [25, 70, 25],
    "triple": [25, 65, 25, 65, 25],
    "alert": [150, 100, 150, 100, 250],
    "heartbeat": [35, 90, 55, 400, 35, 90, 55],
}


def gain_percent_to_dig_scale(gain_percent: int) -> int:
    """Convert user-facing strength (1..100%) to CS40L25A `dig_scale` attenuation (0=max, 100=muted)."""
    if not (1 <= gain_percent <= 100):
        raise ValueError(f"gain must be 1..100%, got {gain_percent}")
    return max(0, min(MAX_DIG_SCALE, 100 - gain_percent))


def parse_pattern(spec: str) -> list[int]:
    """Parse preset name or comma-separated `on_ms[,off_ms,on_ms,...]` sequence."""
    key = spec.strip().lower()
    if key in PRESET_PATTERNS:
        return list(PRESET_PATTERNS[key])
    parts = [tok.strip() for tok in spec.split(",") if tok.strip()]
    if not parts:
        raise ValueError("pattern cannot be empty")
    if len(parts) > 32:
        raise ValueError("pattern cannot exceed 32 segments")
    vals: list[int] = []
    for tok in parts:
        ms = int(tok)
        if not (1 <= ms <= MAX_DURATION_MS):
            raise ValueError(f"pattern segment must be 1..{MAX_DURATION_MS} ms, got {ms}")
        vals.append(ms)
    return vals


def resolve_cs40l2x_dev_dir(led_dir: pathlib.Path = DEFAULT_LED_DIR) -> pathlib.Path:
    if not led_dir.exists():
        raise RuntimeError(
            f"{led_dir} not found — ensure /vendor is mounted and haptics_cs40l2x loaded cs40l25a firmware"
        )
    dev_link = led_dir / "device"
    if not dev_link.exists():
        raise RuntimeError(f"{dev_link} missing under {led_dir}")
    return dev_link.resolve()


def _read_attr(path: pathlib.Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _write_attr(path: pathlib.Path, value: str) -> None:
    path.write_text(f"{value}\n", encoding="utf-8")


def read_haptics_info(led_dir: pathlib.Path = DEFAULT_LED_DIR) -> dict[str, object]:
    dev_dir = resolve_cs40l2x_dev_dir(led_dir)
    keys = (
        "fw_rev",
        "fw_id",
        "wt_file",
        "wt_date",
        "num_waves",
        "f0_measured",
        "f0_stored",
        "q_measured",
        "redc_measured",
        "dig_scale",
        "cp_dig_scale",
        "vibe_state",
        "hw_err_count",
    )
    info: dict[str, object] = {
        "led_path": str(led_dir),
        "device_path": str(dev_dir),
        "state": _read_attr(led_dir / "state"),
    }
    for k in keys:
        val = _read_attr(dev_dir / k)
        if val is not None:
            info[k] = val
    return info


def ensure_transient_trigger(led_dir: pathlib.Path = DEFAULT_LED_DIR) -> None:
    """Ensure the Linux `transient` LED trigger is active so `state`/`duration`/`activate` exist."""
    if (led_dir / "activate").exists() and (led_dir / "duration").exists() and (led_dir / "state").exists():
        return
    trig = led_dir / "trigger"
    if trig.exists():
        _write_attr(trig, "transient")
    for name in ("state", "duration", "activate"):
        if not (led_dir / name).exists():
            raise RuntimeError(f"{led_dir / name} missing after enabling transient trigger")


def _is_sysfs_path(path: pathlib.Path) -> bool:
    return os.name == "posix" and len(path.parts) >= 2 and path.parts[0] == "/" and path.parts[1] == "sys"


def _canonical_device_identity(led_dir: pathlib.Path) -> pathlib.Path:
    """Resolve the underlying hardware device directory behind an LED path or alias."""
    try:
        dev_link = led_dir / "device"
        if dev_link.exists():
            return dev_link.resolve()
    except OSError:
        pass
    for attr in ("activate", "state"):
        try:
            p = led_dir / attr
            if p.exists():
                parent = p.resolve().parent
                parent_dev = parent / "device"
                if parent_dev.exists():
                    return parent_dev.resolve()
                return parent
        except OSError:
            pass
    try:
        return led_dir.resolve()
    except OSError:
        return led_dir


def _resolve_lock_path(led_dir: pathlib.Path, lock_path: pathlib.Path | None = None) -> pathlib.Path:
    """Resolve a canonical lock file keyed by underlying hardware identity."""
    if lock_path is not None:
        return lock_path
    identity = _canonical_device_identity(led_dir)
    default_identity = _canonical_device_identity(DEFAULT_LED_DIR)
    try:
        led_resolved = led_dir.resolve()
        default_resolved = DEFAULT_LED_DIR.resolve()
    except OSError:
        led_resolved = led_dir
        default_resolved = DEFAULT_LED_DIR
    if identity == default_identity or led_resolved == default_resolved:
        return DEFAULT_LOCK_PATH
    if _is_sysfs_path(identity) or _is_sysfs_path(led_resolved):
        digest = hashlib.sha256(identity.as_posix().encode("utf-8")).hexdigest()[:16]
        return DEFAULT_LOCK_PATH.parent / f"headless-haptics-{digest}.lock"
    return identity / ".headless-haptics.lock"


@contextlib.contextmanager
def _haptics_lock(led_dir: pathlib.Path = DEFAULT_LED_DIR, lock_path: pathlib.Path | None = None) -> Iterator[None]:
    """Serialize haptics sysfs transitions so `stop` cannot race `buzz` state=1 -> activate=1."""
    if fcntl is None:
        yield
        return
    chosen = _resolve_lock_path(led_dir, lock_path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(chosen), flags, 0o600)
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"refusing non-regular lock file {chosen}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        locked = True
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


@contextlib.contextmanager
def _sigterm_as_interrupt() -> Iterator[None]:
    def _on_term(_signum: int, _frame) -> None:
        raise KeyboardInterrupt()

    prev = signal.signal(signal.SIGTERM, _on_term)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev)


def _stop_haptics_unlocked(led_dir: pathlib.Path = DEFAULT_LED_DIR) -> None:
    """Stop active haptic playback without detaching the transient trigger (caller holds lock)."""
    act = led_dir / "activate"
    if act.exists():
        try:
            _write_attr(act, "0")
        except OSError:
            pass
    st = led_dir / "state"
    if st.exists():
        try:
            _write_attr(st, "0")
        except OSError:
            pass


def stop_haptics(led_dir: pathlib.Path = DEFAULT_LED_DIR) -> None:
    """Unconditionally stop any active haptic playback without detaching the transient trigger."""
    with _haptics_lock(led_dir):
        _stop_haptics_unlocked(led_dir)


def trigger_buzz(
    duration_ms: int,
    *,
    gain_percent: int = 80,
    led_dir: pathlib.Path = DEFAULT_LED_DIR,
    wait: bool = True,
) -> None:
    if not (1 <= duration_ms <= MAX_DURATION_MS):
        raise ValueError(f"duration must be 1..{MAX_DURATION_MS} ms, got {duration_ms}")
    dev_dir = resolve_cs40l2x_dev_dir(led_dir)
    with _sigterm_as_interrupt():
        armed = False
        try:
            with _haptics_lock(led_dir):
                ensure_transient_trigger(led_dir)
                dig_scale_path = dev_dir / "dig_scale"
                if dig_scale_path.exists():
                    _write_attr(dig_scale_path, str(gain_percent_to_dig_scale(gain_percent)))
                # state=1 selects timed duration mode on cs40l2x (state=0 with index 0 latches continuously!)
                _write_attr(led_dir / "state", "1")
                _write_attr(led_dir / "duration", str(duration_ms))
                armed = True
                _write_attr(led_dir / "activate", "1")
            if wait:
                time.sleep((duration_ms / 1000.0) + 0.03)
        finally:
            if armed and wait:
                stop_haptics(led_dir)


def trigger_effect(
    index: int,
    *,
    gain_percent: int = 80,
    led_dir: pathlib.Path = DEFAULT_LED_DIR,
) -> None:
    dev_dir = resolve_cs40l2x_dev_dir(led_dir)
    with _sigterm_as_interrupt():
        armed = False
        try:
            with _haptics_lock(led_dir):
                ensure_transient_trigger(led_dir)
                raw_num = _read_attr(dev_dir / "num_waves")
                max_idx = int(raw_num) - 1 if (raw_num and raw_num.isdigit() and int(raw_num) > 0) else 32
                if not (1 <= index <= max_idx):
                    raise ValueError(f"effect index must be 1..{max_idx} (index 0 is continuous/reserved), got {index}")
                cp_scale = dev_dir / "cp_dig_scale"
                if cp_scale.exists():
                    _write_attr(cp_scale, str(gain_percent_to_dig_scale(gain_percent)))
                idx_path = dev_dir / "cp_trigger_index"
                if not idx_path.exists():
                    raise RuntimeError(f"{idx_path} not exposed by cs40l2x driver")
                _write_attr(idx_path, str(index))
                dur_str = _read_attr(dev_dir / "cp_trigger_duration")
                if not dur_str or not dur_str.isdigit() or int(dur_str) <= 0:
                    raise ValueError(f"waveform index {index} has no finite duration in loaded wavetable")
                # cs40l2x reports cp_trigger_duration in 24 kHz ticks (1 ms = 24 ticks)
                dur_ms = max(20, min(2000, int(dur_str) // 24 + 10))
                _write_attr(led_dir / "state", "0")
                armed = True
                _write_attr(led_dir / "activate", "1")
            time.sleep((dur_ms / 1000.0) + 0.03)
        finally:
            if armed:
                stop_haptics(led_dir)


def play_pattern(
    spec: str,
    *,
    gain_percent: int = 80,
    led_dir: pathlib.Path = DEFAULT_LED_DIR,
) -> list[int]:
    segs = parse_pattern(spec)
    for i, ms in enumerate(segs):
        if i % 2 == 0:
            trigger_buzz(ms, gain_percent=gain_percent, led_dir=led_dir, wait=True)
        else:
            time.sleep(ms / 1000.0)
    return segs


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-haptics.py",
        description="Cirrus Logic CS40L25A LRA haptics CLI for Pixel 6 / 6 Pro.",
    )
    p.add_argument("--led-dir", type=pathlib.Path, default=DEFAULT_LED_DIR)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_i = sub.add_parser("info", help="Show CS40L25A firmware, wavetable, and calibration info")
    sp_i.add_argument("--json", action="store_true")

    sp_b = sub.add_parser("buzz", help="Trigger a timed vibration pulse")
    sp_b.add_argument("--duration", type=int, default=50, help="Duration in ms (1..10000, default: 50)")
    sp_b.add_argument("--gain", type=int, default=80, help="Strength 1..100% (default: 80)")

    sp_e = sub.add_parser("effect", help="Trigger a preloaded Cirrus crisp waveform by index")
    sp_e.add_argument("index", type=int, help="Waveform index (0..num_waves-1)")
    sp_e.add_argument("--gain", type=int, default=80, help="Strength 1..100% (default: 80)")

    sp_p = sub.add_parser("pattern", help="Play a preset (click/double/triple/alert/heartbeat) or ms list")
    sp_p.add_argument("spec", help="Preset name or comma-separated on_ms,off_ms,on_ms,...")
    sp_p.add_argument("--gain", type=int, default=80, help="Strength 1..100% (default: 80)")

    sub.add_parser("stop", help="Immediately stop any active vibration")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "info":
            info = read_haptics_info(args.led_dir)
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                print(
                    f"[headless-haptics] fw={info.get('fw_rev', '?')} id={info.get('fw_id', '?')} "
                    f"wavetable={info.get('wt_file', '?')} ({info.get('num_waves', '?')} waves) "
                    f"f0={info.get('f0_measured', '?')} state={info.get('vibe_state', info.get('state'))}"
                )
            return 0
        if args.cmd == "buzz":
            trigger_buzz(args.duration, gain_percent=args.gain, led_dir=args.led_dir)
            return 0
        if args.cmd == "effect":
            trigger_effect(args.index, gain_percent=args.gain, led_dir=args.led_dir)
            return 0
        if args.cmd == "pattern":
            play_pattern(args.spec, gain_percent=args.gain, led_dir=args.led_dir)
            return 0
        if args.cmd == "stop":
            stop_haptics(args.led_dir)
            return 0
    except Exception as exc:
        print(f"[headless-haptics] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
