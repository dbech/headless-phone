#!/usr/bin/env python3
"""Bluetooth 5.2 / BLE bring-up and scanner CLI for Pixel 6 / 6 Pro (Broadcom BCM4389).

Powers the BCM4389 radio via `nitrous_bluetooth` rfkill (`rfkill0`), wakes UART
LPM (`/proc/bluetooth/sleep/*`), downloads `/vendor/firmware/brcm/BCM.hcd` at
3 Mbps (FastDownload, ~1.7s), sets a deterministic locally-administered BD_ADDR,
and either:
  - `attach`: attaches Linux `N_HCI` / `HCI_UART_H4` to create native `hci0` for
              BlueZ / `bluetoothctl` / `bleak` / standard Linux Bluetooth tools.
  - `scan`:   runs a standalone passive BLE scan (works even without BlueZ).
  - `status`: reports rfkill, `hci0`, and BD_ADDR state.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import pathlib
import select
import signal
import socket
import struct
import subprocess
import sys
import time
from typing import Iterator


try:
    import fcntl
    import termios
except ImportError:  # Non-POSIX hosts (unit tests on Windows)
    fcntl = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]


DEFAULT_UART = "/dev/ttySAC16"
DEFAULT_FIRMWARE = pathlib.Path("/vendor/firmware/brcm/BCM.hcd")
DEFAULT_BAUD = 3_000_000

TIOCSETD = 0x5423
N_HCI = 15
HCIUARTSETPROTO = 0x400455C8
HCI_UART_H4 = 0
AF_BLUETOOTH = 31
BTPROTO_HCI = 1
HCIDEVUP = 0x400448C9
HCIDEVDOWN = 0x400448CA


def derive_bd_addr(machine_id: str) -> bytes:
    """Derive a stable 6-byte big-endian locally-administered unicast BD_ADDR."""
    cleaned = machine_id.strip()
    if not cleaned:
        raise ValueError("machine_id cannot be empty")
    digest = bytearray(hashlib.sha256(b"headless-phone-bt:" + cleaned.encode("utf-8")).digest()[:6])
    digest[0] = (digest[0] | 0x02) & 0xFE  # locally administered, unicast
    return bytes(digest)


def parse_bd_addr(text: str) -> bytes:
    """Parse 'AA:BB:CC:DD:EE:FF' into 6 big-endian bytes."""
    parts = text.strip().split(":")
    if len(parts) != 6 or any(len(p) != 2 for p in parts):
        raise ValueError(f"invalid BD_ADDR {text!r} (expected AA:BB:CC:DD:EE:FF)")
    try:
        raw = bytes(int(p, 16) for p in parts)
    except ValueError as exc:
        raise ValueError(f"invalid hex in BD_ADDR {text!r}") from exc
    if raw in (b"\x00" * 6, b"\xff" * 6):
        raise ValueError(f"reserved BD_ADDR {text!r}")
    return raw


def format_bd_addr(raw_be: bytes) -> str:
    if len(raw_be) != 6:
        raise ValueError(f"expected 6 bytes, got {len(raw_be)}")
    return ":".join(f"{b:02X}" for b in raw_be)


def iter_hcd_commands(hcd_bytes: bytes) -> Iterator[tuple[int, bytes]]:
    """Yield `(opcode, params)` tuples from a Broadcom `.hcd` firmware patchram file."""
    pos = 0
    n = len(hcd_bytes)
    while pos + 3 <= n:
        opcode, plen = struct.unpack_from("<HB", hcd_bytes, pos)
        pos += 3
        if pos + plen > n:
            raise ValueError(f"truncated HCD command 0x{opcode:04x} at offset {pos - 3}")
        yield opcode, hcd_bytes[pos : pos + plen]
        pos += plen
    if pos != n:
        raise ValueError(f"trailing {n - pos} byte(s) in HCD firmware")


def parse_ble_ad_structures(ad_data: bytes) -> dict[str, object]:
    """Decode BLE Advertising Data (AD) structures into name, flags, and manufacturer ID."""
    info: dict[str, object] = {}
    pos = 0
    n = len(ad_data)
    while pos < n:
        length = ad_data[pos]
        pos += 1
        if length == 0:
            break
        if pos + length > n:
            break
        ad_type = ad_data[pos]
        payload = ad_data[pos + 1 : pos + length]
        pos += length
        if ad_type in (0x08, 0x09) and payload:  # Shortened / Complete Local Name
            info["name"] = payload.decode("utf-8", errors="replace").strip("\x00")
        elif ad_type == 0x01 and payload:
            info["flags"] = payload[0]
        elif ad_type == 0xFF and len(payload) >= 2:
            info["company_id"] = f"0x{struct.unpack_from('<H', payload, 0)[0]:04X}"
            info["mfg_hex"] = payload[2:].hex()
    return info


def parse_le_adv_report(event: bytes) -> list[dict[str, object]]:
    """Parse an HCI LE Meta Event (0x3E, subevent 0x02 Advertising Report)."""
    if len(event) < 5 or event[0] != 0x04 or event[1] != 0x3E or event[3] != 0x02:
        return []
    num_reports = event[4]
    pos = 5
    out: list[dict[str, object]] = []
    for _ in range(num_reports):
        if pos + 10 > len(event):
            break
        evt_type = event[pos]
        addr_type = event[pos + 1]
        addr_be = bytes(reversed(event[pos + 2 : pos + 8]))
        data_len = event[pos + 8]
        pos += 9
        if pos + data_len + 1 > len(event):
            break
        ad_raw = event[pos : pos + data_len]
        rssi = struct.unpack("b", event[pos + data_len : pos + data_len + 1])[0]
        pos += data_len + 1
        entry: dict[str, object] = {
            "address": format_bd_addr(addr_be),
            "addr_type": "random" if addr_type == 1 else "public",
            "event_type": evt_type,
            "rssi_dbm": rssi,
        }
        entry.update(parse_ble_ad_structures(ad_raw))
        out.append(entry)
    return out


def find_bt_rfkill() -> pathlib.Path | None:
    base = pathlib.Path("/sys/class/rfkill")
    if not base.is_dir():
        return None
    for entry in sorted(base.iterdir()):
        try:
            rtype = (entry / "type").read_text(encoding="utf-8").strip()
            rname = (entry / "name").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if rtype == "bluetooth" or "btbcm" in rname or "nitrous" in rname:
            return entry
    return None


def set_bt_power(on: bool) -> None:
    rfk = find_bt_rfkill()
    if rfk is None:
        raise RuntimeError("no bluetooth rfkill node found (is nitrous module loaded?)")
    (rfk / "state").write_text("1\n" if on else "0\n", encoding="utf-8")
    if on:
        time.sleep(0.25)
        for p in ("/proc/bluetooth/sleep/lpm", "/proc/bluetooth/sleep/btwrite"):
            pp = pathlib.Path(p)
            if pp.exists():
                pp.write_text("1\n", encoding="utf-8")
        time.sleep(0.1)


def _set_uart_baud(fd: int, baud: int) -> None:
    assert termios is not None
    bmap = {
        115200: termios.B115200,
        921600: termios.B921600,
        3000000: termios.B3000000,
    }
    if baud not in bmap:
        raise ValueError(f"unsupported UART baud {baud}")
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL | termios.CRTSCTS
    attrs[3] = 0
    attrs[4] = bmap[baud]
    attrs[5] = bmap[baud]
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)


def _write_all(fd: int, data: bytes, timeout: float = 2.0) -> None:
    mv = memoryview(data)
    sent = 0
    deadline = time.monotonic() + timeout
    while sent < len(data):
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("UART write timed out")
        _, w, _ = select.select([], [fd], [], rem)
        if not w:
            raise TimeoutError("UART write timed out")
        sent += os.write(fd, mv[sent:])


def _read_hci_event(fd: int, timeout: float = 1.5) -> bytes:
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rem = max(0.01, deadline - time.monotonic())
        r, _, _ = select.select([fd], [], [], rem)
        if not r:
            break
        chunk = os.read(fd, 512)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) >= 3 and buf[0] == 0x04 and len(buf) >= 3 + buf[2]:
            return bytes(buf[: 3 + buf[2]])
    return bytes(buf)


def _hci_cmd(fd: int, opcode: int, params: bytes = b"", timeout: float = 1.5) -> bytes:
    _write_all(fd, struct.pack("<BHB", 0x01, opcode, len(params)) + params, timeout=timeout)
    evt = _read_hci_event(fd, timeout=timeout)
    if len(evt) < 7 or evt[0] != 0x04 or evt[1] != 0x0E:
        raise RuntimeError(f"unexpected HCI event for 0x{opcode:04x}: {evt.hex()}")
    op_rx = struct.unpack_from("<H", evt, 4)[0]
    status = evt[6]
    if op_rx != opcode or status != 0:
        raise RuntimeError(f"HCI cmd 0x{opcode:04x} failed (rx_op=0x{op_rx:04x}, status=0x{status:02x})")
    return evt[7:]


def boot_bcm4389(
    uart_path: str = DEFAULT_UART,
    firmware_path: pathlib.Path = DEFAULT_FIRMWARE,
    *,
    baud: int = DEFAULT_BAUD,
    bd_addr: bytes | None = None,
) -> tuple[int, dict[str, object]]:
    """Power-cycle BCM4389, download `.hcd` firmware, configure BD_ADDR, return open UART fd + info."""
    if fcntl is None or termios is None:
        raise RuntimeError("Bluetooth UART control requires Linux")
    if not firmware_path.is_file():
        raise FileNotFoundError(f"Broadcom BT firmware not found: {firmware_path} (is /vendor mounted?)")

    fd = -1
    powered_on = False
    try:
        set_bt_power(False)
        time.sleep(0.15)
        powered_on = True
        set_bt_power(True)

        fd = os.open(uart_path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        _set_uart_baud(fd, 115200)
        _hci_cmd(fd, 0x0C03)  # HCI_Reset
        rom_name = _hci_cmd(fd, 0x0C14).split(b"\x00", 1)[0].decode("ascii", errors="replace")

        # Speed up UART for patchram download
        if baud != 115200:
            _hci_cmd(fd, 0xFC18, struct.pack("<HI", 0, baud))
            time.sleep(0.05)
            _set_uart_baud(fd, baud)

        # Enter Broadcom Minidriver download mode
        _hci_cmd(fd, 0xFC2E)
        time.sleep(0.05)

        hcd = firmware_path.read_bytes()
        cmds = list(iter_hcd_commands(hcd))
        if not cmds:
            raise ValueError(f"empty HCD firmware: {firmware_path}")

        t0 = time.monotonic()
        # Probe first WRITE_RAM to detect Broadcom FastDownload mode
        op0, p0 = cmds[0]
        _write_all(fd, struct.pack("<BHB", 0x01, op0, len(p0)) + p0)
        ev0 = _read_hci_event(fd, timeout=0.25)
        fast_dl = len(ev0) == 0
        if not fast_dl and (len(ev0) < 7 or ev0[6] != 0):
            raise RuntimeError(f"HCD first command 0x{op0:04x} failed: {ev0.hex()}")

        for idx, (op, params) in enumerate(cmds[1:], start=1):
            _write_all(fd, struct.pack("<BHB", 0x01, op, len(params)) + params)
            if op == 0xFC4E or not fast_dl:
                ev = _read_hci_event(fd, timeout=2.0)
                if len(ev) < 7 or ev[6] != 0:
                    raise RuntimeError(f"HCD command #{idx} (0x{op:04x}) failed: {ev.hex()}")
        upload_s = time.monotonic() - t0

        # Chip reboots into patched firmware at 115200
        time.sleep(0.3)
        _set_uart_baud(fd, 115200)
        _hci_cmd(fd, 0x0C03)
        ver = _hci_cmd(fd, 0x1001)
        hci_ver, hci_rev, lmp_ver, mfr, lmp_sub = struct.unpack("<BHBHH", ver[:8])
        fw_name = _hci_cmd(fd, 0x0C14).split(b"\x00", 1)[0].decode("ascii", errors="replace")

        if bd_addr is None:
            mid = pathlib.Path("/etc/machine-id").read_text(encoding="utf-8").strip()
            bd_addr = derive_bd_addr(mid)
        _hci_cmd(fd, 0xFC01, bytes(reversed(bd_addr)))  # Broadcom Write BD_ADDR (LSB first)

        if baud != 115200:
            _hci_cmd(fd, 0xFC18, struct.pack("<HI", 0, baud))
            time.sleep(0.05)
            _set_uart_baud(fd, baud)

        info: dict[str, object] = {
            "uart": uart_path,
            "rom_name": rom_name,
            "fw_name": fw_name,
            "firmware_file": str(firmware_path),
            "firmware_cmds": len(cmds),
            "upload_s": round(upload_s, 3),
            "baud": baud,
            "hci_version": hci_ver,
            "hci_revision": f"0x{hci_rev:04x}",
            "lmp_version": lmp_ver,
            "manufacturer": f"0x{mfr:04x}",
            "lmp_subversion": f"0x{lmp_sub:04x}",
            "bd_addr": format_bd_addr(bd_addr),
        }
        return fd, info
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if powered_on:
            try:
                set_bt_power(False)
            except Exception:
                pass
        raise


def cmd_attach(args: argparse.Namespace) -> int:
    stop = False

    def _handle(_sig, _frame) -> None:
        nonlocal stop
        stop = True
        raise KeyboardInterrupt()

    prev_term = signal.signal(signal.SIGTERM, _handle)
    prev_int = signal.signal(signal.SIGINT, _handle)

    fd = -1
    try:
        for mod in ("bluetooth", "btbcm", "hci_uart"):
            subprocess.run(["/sbin/modprobe", mod], check=False, capture_output=True)
        bd = parse_bd_addr(args.bdaddr) if args.bdaddr else None
        fd, info = boot_bcm4389(args.uart, args.firmware, baud=args.baud, bd_addr=bd)

        assert fcntl is not None
        fcntl.ioctl(fd, TIOCSETD, ctypes.c_int(N_HCI))
        fcntl.ioctl(fd, HCIUARTSETPROTO, HCI_UART_H4)
        time.sleep(0.4)
        bt_devs = sorted(os.listdir("/sys/class/bluetooth")) if os.path.isdir("/sys/class/bluetooth") else []
        print(
            f"[headless-bt] attached {bt_devs or ['hci0']} ({info['fw_name']}, "
            f"BD_ADDR={info['bd_addr']}, upload={info['upload_s']}s)",
            flush=True,
        )
        while not stop:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                set_bt_power(False)
            except Exception:
                pass
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    if os.path.isdir("/sys/class/bluetooth/hci0"):
        raise RuntimeError(
            "hci0 is already attached; use `bluetoothctl scan on` / `hcitool lescan` or stop headless-bt.service first"
        )
    bd = parse_bd_addr(args.bdaddr) if args.bdaddr else None
    fd, info = boot_bcm4389(args.uart, args.firmware, baud=args.baud, bd_addr=bd)
    devices: dict[str, dict[str, object]] = {}
    try:
        # LE Set Scan Parameters (passive, 60ms interval, 30ms window)
        _hci_cmd(fd, 0x200B, struct.pack("<BHHBB", 0, 0x0060, 0x0030, 0, 0))
        _hci_cmd(fd, 0x200C, struct.pack("<BB", 1, 0))
        buf = bytearray()
        end_t = time.monotonic() + max(0.5, args.duration)
        while time.monotonic() < end_t:
            r, _, _ = select.select([fd], [], [], 0.25)
            if not r:
                continue
            chunk = os.read(fd, 1024)
            if not chunk:
                continue
            buf.extend(chunk)
            while len(buf) >= 3:
                if buf[0] != 0x04:
                    del buf[0]
                    continue
                if len(buf) < 3 + buf[2]:
                    break
                ev = bytes(buf[: 3 + buf[2]])
                del buf[: 3 + buf[2]]
                for rep in parse_le_adv_report(ev):
                    addr = str(rep["address"])
                    prev = devices.get(addr, {})
                    merged = dict(prev)
                    merged.update({k: v for k, v in rep.items() if v is not None})
                    merged["seen_count"] = int(prev.get("seen_count", 0)) + 1
                    devices[addr] = merged
        _hci_cmd(fd, 0x200C, struct.pack("<BB", 0, 0))
    finally:
        os.close(fd)
        try:
            set_bt_power(False)
        except Exception:
            pass

    ordered = sorted(devices.values(), key=lambda d: int(d.get("rssi_dbm", -127)), reverse=True)
    if args.json:
        print(json.dumps({"controller": info, "devices": ordered}, indent=2))
    else:
        print(f"[headless-bt] {info['fw_name']} ({info['bd_addr']}) — {len(ordered)} BLE device(s) in {args.duration}s:")
        for d in ordered:
            nm = d.get("name") or d.get("company_id") or ""
            print(f"  {d['address']}  {int(d['rssi_dbm']):>4d} dBm  ({d['addr_type']:<6})  {nm}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    rfk = find_bt_rfkill()
    hci_devs = sorted(os.listdir("/sys/class/bluetooth")) if os.path.isdir("/sys/class/bluetooth") else []
    hci_info: dict[str, str] = {}
    for h in hci_devs:
        addr_p = pathlib.Path("/sys/class/bluetooth") / h / "address"
        hci_info[h] = addr_p.read_text(encoding="utf-8").strip() if addr_p.exists() else "?"
    status = {
        "uart": args.uart,
        "firmware_present": args.firmware.is_file(),
        "rfkill": str(rfk) if rfk else None,
        "rfkill_soft_blocked": (rfk / "soft").read_text(encoding="utf-8").strip() if rfk else None,
        "hci_devices": hci_info,
    }
    if args.json:
        print(json.dumps(status, indent=2))
    else:
        print(
            f"[headless-bt] uart={status['uart']} fw={status['firmware_present']} "
            f"rfkill_soft={status['rfkill_soft_blocked']} hci={status['hci_devices']}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-bt.py",
        description="Broadcom BCM4389 Bluetooth 5.2 / BLE bring-up and scanner for Pixel 6 / 6 Pro.",
    )
    p.add_argument("--uart", default=DEFAULT_UART)
    p.add_argument("--firmware", type=pathlib.Path, default=DEFAULT_FIRMWARE)
    p.add_argument("--baud", type=int, default=DEFAULT_BAUD, choices=(115200, 921600, 3000000))
    p.add_argument("--bdaddr", default="", help="Optional custom BD_ADDR (AA:BB:CC:DD:EE:FF)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_st = sub.add_parser("status", help="Show Bluetooth rfkill and hci0 status")
    sp_st.add_argument("--json", action="store_true")

    sub.add_parser("attach", help="Boot BCM4389 firmware and attach native Linux hci0 (stays running)")

    sp_sc = sub.add_parser("scan", help="Run standalone passive BLE scan without BlueZ")
    sp_sc.add_argument("--duration", type=float, default=5.0, help="Scan duration in seconds (default: 5)")
    sp_sc.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "status":
            return cmd_status(args)
        if args.cmd == "attach":
            return cmd_attach(args)
        if args.cmd == "scan":
            return cmd_scan(args)
    except Exception as exc:
        print(f"[headless-bt] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
