#!/usr/bin/env python3
"""Pixel 6 / 6 Pro (GS101) rear dual-LED flash/torch CLI (TI LM3644 / LM3644TT).

Controls the rear dual-tone camera LED flash driver directly over Google's
LWIS kernel ioctl interface (`/dev/lwis-flash-lm3644`) with zero Android HAL
dependencies. Closing `/dev/lwis-flash-lm3644` automatically drops the LWIS
power vote, guaranteeing fail-safe hardware shutoff even on crash.

Subcommands:
  info     Query LWIS device info, LM3644 chip ID, and fault flag registers.
  on       Enable torch mode with configurable brightness and dual-LED mix.
  off      Stop any held torch process and force LM3644 LEDs off.
  blink    Blink the rear LEDs a fixed number of times.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import math
import os
import pathlib
import signal
import stat
import struct
import sys
import time
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]

DEFAULT_DEVICE = pathlib.Path("/dev/lwis-flash-lm3644")
DEFAULT_PIDFILE = pathlib.Path("/run/headless-torch.pid")

# Google LWIS ioctl ABI (#pragma pack(4) in lwis_commands.h)
LWIS_CMD_PACKET = 0xC0104C64
LWIS_CMD_ID_GET_DEVICE_INFO = 0x10000
LWIS_CMD_ID_DEVICE_ENABLE = 0x10100
LWIS_CMD_ID_DEVICE_DISABLE = 0x10200
LWIS_CMD_ID_REG_IO = 0x30000

LWIS_IO_ENTRY_READ = 0
LWIS_IO_ENTRY_WRITE = 2
LWIS_IO_ENTRY_SIZE = 40  # int32 type + int32 bid + uint64 offset + uint64 val + 16B union pad

# TI LM3644 / LM3644TT I2C registers
LM3644_REG_ENABLE = 0x01
LM3644_REG_LED1_TORCH = 0x05
LM3644_REG_LED2_TORCH = 0x06
LM3644_REG_FLAGS1 = 0x0A
LM3644_REG_FLAGS2 = 0x0B
LM3644_REG_DEVICE_ID = 0x0C

LM3644_MODE_STANDBY = 0x00
LM3644_MODE_TORCH = 0x08
LM3644_LED1_EN = 0x01
LM3644_LED2_EN = 0x02
LM3644_LED1_OVERRIDE = 0x80

CHIP_ID_NAMES: dict[int, str] = {
    0x02: "LM3644",
    0x04: "LM3644TT",
}


def pct_to_torch_code(percent: int) -> int:
    """Convert 0..100% torch brightness into LM3644 7-bit register code (0..127)."""
    if percent < 0 or percent > 100:
        raise ValueError(f"brightness percent must be in 0..100, got {percent}")
    if percent == 0:
        return 0
    return max(0, min(0x7F, round((percent / 100.0) * 0x7F)))


def torch_code_to_ma(code: int, chip_id: int = 0x04) -> float:
    """Convert 7-bit LM3644/LM3644TT torch brightness code to approximate mA."""
    code &= 0x7F
    if chip_id == 0x02:
        return round(code * 1.4 + 0.977, 2)
    return round(code * 2.8 + 1.954, 2)


def build_enable_reg(led1_pct: int, led2_pct: int) -> int:
    """Build LM3644 REG_ENABLE (0x01) value for torch mode."""
    mask = 0
    if led1_pct > 0:
        mask |= LM3644_LED1_EN
    if led2_pct > 0:
        mask |= LM3644_LED2_EN
    if mask == 0:
        return LM3644_MODE_STANDBY
    return LM3644_MODE_TORCH | mask


class LWISFlash:
    """Minimal safe wrapper around /dev/lwis-flash-lm3644."""

    def __init__(self, device: pathlib.Path = DEFAULT_DEVICE) -> None:
        self.device = device
        self._fd: int | None = None
        self._enabled = False
        self.chip_id = 0x04

    def __enter__(self) -> "LWISFlash":
        if fcntl is None:
            raise RuntimeError("fcntl is unavailable on this platform")
        self._fd = os.open(str(self.device), os.O_RDWR)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        teardown_err: OSError | None = None
        try:
            if self._enabled:
                try:
                    self.set_off()
                except OSError as exc_off:
                    teardown_err = exc_off
                try:
                    self.device_disable()
                except OSError as exc_dis:
                    if teardown_err is None:
                        teardown_err = exc_dis
        finally:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
        if exc_type is None and teardown_err is not None:
            raise OSError(f"torch hardware shutoff failed: {teardown_err}") from teardown_err

    def _ioctl_pkt(self, buf: bytearray) -> int:
        assert self._fd is not None and fcntl is not None
        fcntl.ioctl(self._fd, LWIS_CMD_PACKET, buf, True)
        _cmd_id, ret_code, _next = struct.unpack_from("<IiQ", buf, 0)
        if ret_code != 0:
            raise OSError(f"LWIS command failed with ret_code={ret_code}")
        return ret_code

    def get_device_info(self) -> dict[str, Any]:
        buf = bytearray(4096)
        struct.pack_into("<IiQ", buf, 0, LWIS_CMD_ID_GET_DEVICE_INFO, 0, 0)
        self._ioctl_pkt(buf)
        dev_id, dev_type = struct.unpack_from("<ii", buf, 16)
        name = buf[24:56].split(b"\0", 1)[0].decode("ascii", "replace")
        return {"device_id": dev_id, "device_type": dev_type, "name": name}

    def device_enable(self) -> None:
        buf = bytearray(struct.pack("<IiQ", LWIS_CMD_ID_DEVICE_ENABLE, 0, 0))
        self._ioctl_pkt(buf)
        self._enabled = True

    def device_disable(self) -> None:
        if not self._enabled:
            return
        buf = bytearray(struct.pack("<IiQ", LWIS_CMD_ID_DEVICE_DISABLE, 0, 0))
        try:
            self._ioctl_pkt(buf)
        finally:
            self._enabled = False

    def reg_io(self, ops: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
        """Execute batched (op_type, reg_offset, val) I2C register ops."""
        arr = bytearray()
        for op_type, offset, val in ops:
            arr += struct.pack("<iiQQ16x", op_type, 0, offset, val)
        c_arr = (ctypes.c_ubyte * len(arr)).from_buffer(arr)
        cmd = bytearray(
            struct.pack("<IiQIQ", LWIS_CMD_ID_REG_IO, 0, 0, len(ops), ctypes.addressof(c_arr))
        )
        self._ioctl_pkt(cmd)
        results: list[tuple[int, int]] = []
        for idx in range(len(ops)):
            _t, _bid, offset, val = struct.unpack_from("<iiQQ", arr, idx * LWIS_IO_ENTRY_SIZE)
            results.append((offset, val))
        return results

    def read_regs(self, regs: list[int]) -> dict[int, int]:
        pairs = self.reg_io([(LWIS_IO_ENTRY_READ, r, 0) for r in regs])
        return dict(pairs)

    def write_regs(self, pairs: list[tuple[int, int]]) -> None:
        self.reg_io([(LWIS_IO_ENTRY_WRITE, r, v) for r, v in pairs])

    def set_torch(self, led1_pct: int, led2_pct: int) -> dict[str, Any]:
        c1 = pct_to_torch_code(led1_pct)
        c2 = pct_to_torch_code(led2_pct)
        en = build_enable_reg(led1_pct, led2_pct)
        self.write_regs(
            [
                (LM3644_REG_LED1_TORCH, LM3644_LED1_OVERRIDE | c1),
                (LM3644_REG_LED2_TORCH, c2),
                (LM3644_REG_ENABLE, en),
            ]
        )
        return {
            "enable_reg": en,
            "led1_pct": led1_pct,
            "led2_pct": led2_pct,
            "led1_code": c1,
            "led2_code": c2,
            "led1_ma": torch_code_to_ma(c1, self.chip_id) if led1_pct > 0 else 0.0,
            "led2_ma": torch_code_to_ma(c2, self.chip_id) if led2_pct > 0 else 0.0,
        }

    def set_off(self) -> None:
        self.write_regs([(LM3644_REG_ENABLE, LM3644_MODE_STANDBY)])


def _validate_duration(duration: float) -> float:
    if not math.isfinite(duration) or duration < 0.0:
        raise ValueError(f"duration must be a finite number >= 0, got {duration}")
    return duration


def _read_proc_starttime(pid: int) -> str | None:
    """Return kernel process starttime ticks (field 22 of /proc/<pid>/stat)."""
    try:
        stat_txt = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = stat_txt.rfind(")")
    if rparen < 0:
        return None
    rest = stat_txt[rparen + 2 :].split()
    if len(rest) < 20:
        return None
    return rest[19]


def _is_torch_holder_process(pid: int, expected_start: str | None) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if expected_start is not None:
        actual_start = _read_proc_starttime(pid)
        if actual_start is None or actual_start != expected_start:
            return False
    try:
        cmdline = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"headless-torch" in cmdline


@contextlib.contextmanager
def _pidfile_lock(pidfile: pathlib.Path, *, nonblocking: bool = False) -> Iterator[bool]:
    """Serialize pidfile reads/writes with an exclusive flock on a sibling lockfile."""
    lock_path = pidfile.parent / f".{pidfile.name}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"refusing non-regular lock file {lock_path}")
        if fcntl is not None:
            mode = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
            try:
                fcntl.flock(fd, mode)
                locked = True
            except BlockingIOError:
                yield False
                return
        else:
            locked = True
        yield True
    finally:
        if fcntl is not None and locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _read_pidfile_entry(pidfile: pathlib.Path) -> tuple[int, str | None] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(pidfile), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        raw = os.read(fd, 128).decode("utf-8", errors="replace").strip()
    finally:
        os.close(fd)
    parts = raw.split()
    if not parts:
        return None
    try:
        pid = int(parts[0])
    except ValueError:
        return None
    start = parts[1] if len(parts) >= 2 else None
    return (pid, start)


def _write_pidfile_entry(pidfile: pathlib.Path, pid: int) -> None:
    start = _read_proc_starttime(pid) or ""
    payload = f"{pid} {start}\n".encode("utf-8")
    tmp = pidfile.parent / f".{pidfile.name}.{pid}.{time.monotonic_ns()}.tmp"
    flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        try:
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to torch pidfile")
                written += n
        finally:
            os.close(fd)
        os.replace(tmp, pidfile)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _remove_own_pidfile(pidfile: pathlib.Path, pid: int) -> None:
    try:
        with _pidfile_lock(pidfile, nonblocking=True) as acquired:
            if not acquired:
                return
            entry = _read_pidfile_entry(pidfile)
            if entry is not None and entry[0] == pid:
                pidfile.unlink(missing_ok=True)
    except OSError:
        pass


def _stop_existing_holder_unlocked(pidfile: pathlib.Path, *, timeout_s: float = 2.0) -> bool:
    """Stop any verified running torch holder (caller must hold _pidfile_lock)."""
    entry = _read_pidfile_entry(pidfile)
    if entry is None:
        try:
            if pidfile.exists() and not pidfile.is_symlink():
                pidfile.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    pid, start = entry
    if not _is_torch_holder_process(pid, start):
        pidfile.unlink(missing_ok=True)
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pidfile.unlink(missing_ok=True)
        return False
    deadline = time.monotonic() + max(0.0, timeout_s)
    while time.monotonic() < deadline:
        if not _is_torch_holder_process(pid, start):
            pidfile.unlink(missing_ok=True)
            return True
        time.sleep(0.05)
    if not _is_torch_holder_process(pid, start):
        pidfile.unlink(missing_ok=True)
        return True
    raise TimeoutError(
        f"timed out waiting for existing torch holder (pid={pid}) to exit; preserving {pidfile}"
    )


def _stop_existing_holder(pidfile: pathlib.Path) -> bool:
    with _pidfile_lock(pidfile):
        return _stop_existing_holder_unlocked(pidfile)


def _resolve_led_levels(args: argparse.Namespace) -> tuple[int, int]:
    if args.led1 is not None or args.led2 is not None:
        return (args.led1 or 0, args.led2 or 0)
    if args.led == "led1":
        return (args.brightness, 0)
    if args.led == "led2":
        return (0, args.brightness)
    return (args.brightness, args.brightness)


def cmd_info(args: argparse.Namespace) -> int:
    with LWISFlash(pathlib.Path(args.device)) as flash:
        info = flash.get_device_info()
        flash.device_enable()
        regs = flash.read_regs(
            [
                LM3644_REG_DEVICE_ID,
                LM3644_REG_ENABLE,
                LM3644_REG_LED1_TORCH,
                LM3644_REG_LED2_TORCH,
                LM3644_REG_FLAGS1,
                LM3644_REG_FLAGS2,
            ]
        )
        chip_id = regs[LM3644_REG_DEVICE_ID] & 0x07
        chip_name = CHIP_ID_NAMES.get(chip_id, f"unknown(0x{chip_id:02x})")
        data = {
            "device": str(args.device),
            "lwis": info,
            "chip_id": chip_id,
            "chip_name": chip_name,
            "flags1": regs[LM3644_REG_FLAGS1],
            "flags2": regs[LM3644_REG_FLAGS2],
            "pidfile_active": pathlib.Path(args.pidfile).is_file(),
        }
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"Rear Dual-LED Torch: {data['chip_name']} ({info['name']} id={info['device_id']})")
        print(f"  Device:   {data['device']}")
        print(f"  Faults:   flags1=0x{data['flags1']:02x} flags2=0x{data['flags2']:02x}")
    return 0


def cmd_on(args: argparse.Namespace) -> int:
    _validate_duration(args.duration)
    led1_pct, led2_pct = _resolve_led_levels(args)
    if led1_pct == 0 and led2_pct == 0:
        raise ValueError("at least one LED brightness must be > 0")
    pidfile = pathlib.Path(args.pidfile)

    ready_r = -1
    ready_w = -1
    if args.daemon:
        ready_r, ready_w = os.pipe()
        pid = os.fork()
        if pid > 0:
            os.close(ready_w)
            chunks = bytearray()
            try:
                while True:
                    chunk = os.read(ready_r, 4096)
                    if not chunk:
                        break
                    chunks.extend(chunk)
            finally:
                os.close(ready_r)
            msg = chunks.decode("utf-8", errors="replace").strip()
            if not msg.startswith("OK:"):
                raise RuntimeError(f"background torch failed to start: {msg or 'child exited prematurely'}")
            if args.json:
                print(json.dumps({"status": "started", "pid": pid, "led1_pct": led1_pct, "led2_pct": led2_pct}))
            else:
                print(
                    f"Torch ON in background (pid={pid}, led1={led1_pct}%, led2={led2_pct}%). "
                    "Run 'headless-torch.py off' to extinguish."
                )
            return 0
        os.close(ready_r)
        os.setsid()

    stop = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    my_pid = os.getpid()
    registered = False
    try:
        with LWISFlash(pathlib.Path(args.device)) as flash:
            with _pidfile_lock(pidfile):
                _stop_existing_holder_unlocked(pidfile)
                flash.device_enable()
                regs = flash.read_regs([LM3644_REG_DEVICE_ID])
                flash.chip_id = regs[LM3644_REG_DEVICE_ID] & 0x07
                state = flash.set_torch(led1_pct, led2_pct)
                _write_pidfile_entry(pidfile, my_pid)
                registered = True
            if ready_w >= 0:
                os.write(ready_w, f"OK:{my_pid}\n".encode("utf-8"))
                os.close(ready_w)
                ready_w = -1
            if not args.daemon:
                if args.json:
                    print(json.dumps({"status": "on", **state}), flush=True)
                else:
                    print(
                        f"Torch ON: led1={led1_pct}% ({state['led1_ma']} mA), "
                        f"led2={led2_pct}% ({state['led2_ma']} mA)",
                        flush=True,
                    )
            deadline = time.monotonic() + args.duration if args.duration > 0 else None
            while not stop:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
    except BaseException as exc:
        if ready_w >= 0:
            try:
                os.write(ready_w, f"ERR:{exc}\n".encode("utf-8"))
            except OSError:
                pass
            try:
                os.close(ready_w)
            except OSError:
                pass
            ready_w = -1
        if args.daemon:
            os._exit(1)
        raise
    finally:
        if registered:
            _remove_own_pidfile(pidfile, my_pid)
    return 0


def cmd_off(args: argparse.Namespace) -> int:
    pidfile = pathlib.Path(args.pidfile)
    with _pidfile_lock(pidfile):
        stopped = _stop_existing_holder_unlocked(pidfile)
        with LWISFlash(pathlib.Path(args.device)) as flash:
            flash.device_enable()
            flash.set_off()
            flash.device_disable()
    if args.json:
        print(json.dumps({"status": "off", "stopped_holder": stopped}))
    else:
        print(f"Torch OFF (stopped_holder={stopped})")
    return 0


def cmd_blink(args: argparse.Namespace) -> int:
    if args.count < 1:
        raise ValueError(f"count must be >= 1, got {args.count}")
    if args.on_ms <= 0 or args.off_ms < 0:
        raise ValueError("on-ms must be > 0 and off-ms must be >= 0")
    led1_pct, led2_pct = _resolve_led_levels(args)
    if led1_pct == 0 and led2_pct == 0:
        raise ValueError("at least one LED brightness must be > 0")
    pidfile = pathlib.Path(args.pidfile)

    stop = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    def _sleep_interruptible(sec: float) -> None:
        end = time.monotonic() + sec
        while not stop and time.monotonic() < end:
            time.sleep(min(0.05, max(0.0, end - time.monotonic())))

    my_pid = os.getpid()
    registered = False
    completed = 0
    try:
        with LWISFlash(pathlib.Path(args.device)) as flash:
            with _pidfile_lock(pidfile):
                _stop_existing_holder_unlocked(pidfile)
                flash.device_enable()
                regs = flash.read_regs([LM3644_REG_DEVICE_ID])
                flash.chip_id = regs[LM3644_REG_DEVICE_ID] & 0x07
                _write_pidfile_entry(pidfile, my_pid)
                registered = True
            for i in range(args.count):
                if stop:
                    break
                flash.set_torch(led1_pct, led2_pct)
                _sleep_interruptible(args.on_ms / 1000.0)
                flash.set_off()
                completed += 1
                if i + 1 < args.count and not stop:
                    _sleep_interruptible(args.off_ms / 1000.0)
    finally:
        if registered:
            _remove_own_pidfile(pidfile, my_pid)
    if args.json:
        print(json.dumps({"status": "done", "count": completed, "led1_pct": led1_pct, "led2_pct": led2_pct}))
    else:
        print(f"Blinked {completed}x (led1={led1_pct}%, led2={led2_pct}%)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pixel 6 / 6 Pro TI LM3644TT rear dual-LED torch CLI")
    p.add_argument("--device", default=str(DEFAULT_DEVICE), help="LWIS flash device path")
    p.add_argument("--pidfile", default=str(DEFAULT_PIDFILE), help="PID file for background torch holder")
    p.add_argument("--json", action="store_true", help="Emit JSON output")

    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("info", help="Read LM3644 device info and fault flags").set_defaults(func=cmd_info)
    sub.add_parser("off", help="Turn torch off and stop any background holder").set_defaults(func=cmd_off)

    p_on = sub.add_parser("on", help="Turn torch on (auto-off when duration expires or on SIGTERM/SIGINT)")
    p_on.add_argument("--brightness", type=int, default=20, help="Brightness percent 1..100 (default: 20)")
    p_on.add_argument("--led", choices=("both", "led1", "led2"), default="both", help="Which LED(s) to drive")
    p_on.add_argument("--led1", type=int, default=None, help="Independent LED1 brightness 0..100")
    p_on.add_argument("--led2", type=int, default=None, help="Independent LED2 brightness 0..100")
    p_on.add_argument("--duration", type=float, default=5.0, help="Auto-off seconds (0 = hold until signal/off)")
    p_on.add_argument("--daemon", action="store_true", help="Fork to background so torch stays on until 'off'")
    p_on.set_defaults(func=cmd_on)

    p_blink = sub.add_parser("blink", help="Blink the rear torch LEDs")
    p_blink.add_argument("--count", type=int, default=3, help="Number of blinks (default: 3)")
    p_blink.add_argument("--on-ms", type=int, default=150, help="On duration in ms (default: 150)")
    p_blink.add_argument("--off-ms", type=int, default=150, help="Off duration in ms (default: 150)")
    p_blink.add_argument("--brightness", type=int, default=20, help="Brightness percent 1..100")
    p_blink.add_argument("--led", choices=("both", "led1", "led2"), default="both")
    p_blink.add_argument("--led1", type=int, default=None)
    p_blink.add_argument("--led2", type=int, default=None)
    p_blink.set_defaults(func=cmd_blink)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"headless-torch: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
