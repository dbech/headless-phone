#!/usr/bin/env python3
"""Pixel 6 / 6 Pro (GS101) Qi Wireless Charging & Reverse Battery Share CLI.

Reads Qi wireless receiver telemetry and controls Renesas/IDT P9412 (`p9221`)
reverse wireless power transmission (Battery Share / RTX) directly via sysfs.

Subcommands:
  status   Show Qi RX telemetry, Battery Share TX state, and battery SOC.
  rtx      Enable, disable, or query Reverse Wireless Power Share (TX).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from typing import Any

DEFAULT_WIRELESS_PSY = pathlib.Path("/sys/class/power_supply/wireless")
DEFAULT_BATTERY_PSY = pathlib.Path("/sys/class/power_supply/battery")
DEFAULT_P9221_FALLBACK = pathlib.Path("/sys/bus/i2c/devices/8-003c")


def _read_text(path: pathlib.Path) -> str | None:
    try:
        val = path.read_text(encoding="utf-8", errors="replace").strip()
        return val if val != "" else None
    except OSError:
        return None


def _read_int(path: pathlib.Path, *, reject_negative: bool = False) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        val = int(raw, 0)
    except ValueError:
        return None
    if reject_negative and val < 0:
        return None
    return val


def discover_p9221_dir(
    wireless_psy: pathlib.Path = DEFAULT_WIRELESS_PSY,
    fallback: pathlib.Path = DEFAULT_P9221_FALLBACK,
) -> pathlib.Path | None:
    """Resolve the p9221/p9412 I2C sysfs directory."""
    dev_link = wireless_psy / "device"
    if dev_link.exists():
        resolved = dev_link.resolve()
        if (resolved / "rtx").exists():
            return resolved
    if (fallback / "rtx").exists():
        return fallback
    return None


def collect_status(
    wireless_psy: pathlib.Path = DEFAULT_WIRELESS_PSY,
    battery_psy: pathlib.Path = DEFAULT_BATTERY_PSY,
    p9221_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Read Qi RX and Reverse Wireless TX telemetry."""
    if p9221_dir is None:
        p9221_dir = discover_p9221_dir(wireless_psy)

    rx_online = bool(_read_int(wireless_psy / "online") or 0)
    rx_present = bool(_read_int(wireless_psy / "present") or 0)
    rx_voltage_uv = _read_int(wireless_psy / "voltage_now", reject_negative=True)
    rx_current_ua = _read_int(wireless_psy / "current_now", reject_negative=True)
    rx_temp_decidegc = _read_int(wireless_psy / "temp")
    battery_soc = _read_int(battery_psy / "capacity", reject_negative=True)

    rtx_enabled = bool(_read_int(p9221_dir / "rtx") or 0) if p9221_dir else False
    rtx_status = _read_text(p9221_dir / "rtx_status") if p9221_dir else None
    rtx_err = _read_int(p9221_dir / "rtx_err") if p9221_dir else None
    rtx_connected = bool(_read_int(p9221_dir / "is_rtx_connected") or 0) if p9221_dir else False

    return {
        "driver_present": p9221_dir is not None,
        "p9221_sysfs": str(p9221_dir) if p9221_dir else None,
        "battery_soc_pct": battery_soc,
        "rx": {
            "online": rx_online,
            "present": rx_present,
            "voltage_v": round(rx_voltage_uv / 1e6, 3) if rx_voltage_uv is not None else None,
            "current_ma": round(rx_current_ua / 1e3, 1) if rx_current_ua is not None else None,
            "temp_c": round(rx_temp_decidegc / 10.0, 1) if rx_temp_decidegc is not None else None,
            "qispec": _read_text(p9221_dir / "qispec") if p9221_dir else None,
            "alignment": _read_int(p9221_dir / "alignment") if p9221_dir else None,
            "operating_freq_khz": _read_int(p9221_dir / "operating_freq", reject_negative=True)
            if p9221_dir
            else None,
            "negotiated_power": _read_text(p9221_dir / "negopower") if p9221_dir else None,
            "max_power": _read_text(p9221_dir / "maxpower") if p9221_dir else None,
            "fw_rev": _read_text(p9221_dir / "fw_rev") if p9221_dir else None,
        },
        "rtx": {
            "enabled": rtx_enabled,
            "status": rtx_status,
            "err": rtx_err,
            "connected": rtx_connected,
        },
    }


def set_rtx(
    enable: bool,
    *,
    min_soc: int = 20,
    force: bool = False,
    wireless_psy: pathlib.Path = DEFAULT_WIRELESS_PSY,
    battery_psy: pathlib.Path = DEFAULT_BATTERY_PSY,
    p9221_dir: pathlib.Path | None = None,
    settle_s: float = 0.25,
) -> dict[str, Any]:
    """Turn Reverse Wireless Power Share (Battery Share TX) on or off safely."""
    if p9221_dir is None:
        p9221_dir = discover_p9221_dir(wireless_psy)
    if p9221_dir is None:
        raise FileNotFoundError("p9221/p9412 wireless charger controller not found in sysfs")

    if not (0 <= min_soc <= 100):
        raise ValueError(f"--min-soc must be in 0..100, got {min_soc}")

    if enable and not force:
        soc = _read_int(battery_psy / "capacity", reject_negative=True)
        if soc is None or soc > 100:
            raise RuntimeError(
                "battery SOC is unavailable or out of range; refusing to enable Battery Share TX without --force"
            )
        if soc < min_soc:
            raise RuntimeError(
                f"refusing to enable Battery Share TX at {soc}% SOC (< --min-soc {min_soc}%; use --force to override)"
            )

    with open(p9221_dir / "rtx", "w", encoding="utf-8") as f:
        f.write("1\n" if enable else "0\n")
    if settle_s > 0:
        time.sleep(settle_s)
    return collect_status(wireless_psy, battery_psy, p9221_dir)


def _print_status(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
        return
    rx = data["rx"]
    rtx = data["rtx"]
    print(f"Qi Wireless Controller: {data['p9221_sysfs'] or 'NOT FOUND'}")
    print(f"  Battery SOC: {data['battery_soc_pct']}%")
    print(
        f"  Wireless RX: {'ONLINE' if rx['online'] else 'idle'} "
        f"(present={rx['present']}, V={rx['voltage_v']}V, I={rx['current_ma']}mA, "
        f"temp={rx['temp_c']}C, fw={rx['fw_rev']})"
    )
    print(
        f"  Battery Share TX (RTX): {'ACTIVE' if rtx['enabled'] else 'off'} "
        f"(status={rtx['status']}, connected={rtx['connected']}, err={rtx['err']})"
    )


def cmd_status(args: argparse.Namespace) -> int:
    data = collect_status()
    _print_status(data, args.json)
    return 0 if data["driver_present"] else 1


def cmd_rtx(args: argparse.Namespace) -> int:
    if args.action == "status":
        data = collect_status()
        _print_status(data, args.json)
        return 0 if data["driver_present"] else 1
    data = set_rtx(args.action == "on", min_soc=args.min_soc, force=args.force)
    _print_status(data, args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pixel 6 / 6 Pro Qi Wireless RX & Reverse Battery Share CLI")
    p.add_argument("--json", action="store_true", help="Emit JSON output")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show Qi RX and Reverse TX status").set_defaults(func=cmd_status)

    p_rtx = sub.add_parser("rtx", help="Control Reverse Wireless Power Share (Battery Share)")
    p_rtx.add_argument("action", choices=("on", "off", "status"), help="Action to perform")
    p_rtx.add_argument("--min-soc", type=int, default=20, help="Refuse enabling TX below this battery %% (default: 20)")
    p_rtx.add_argument("--force", action="store_true", help="Ignore --min-soc guard")
    p_rtx.set_defaults(func=cmd_rtx)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"headless-wireless-power: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
