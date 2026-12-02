#!/usr/bin/env python3
"""Read Google Tensor Pixel ODPM power-rail counters (s2mpg10/s2mpg11) and battery telemetry.

Supports both a human-readable live milliwatt breakdown and Prometheus textfile
collector output (e.g. for node_exporter `--collector.textfile.directory`).

Units (verified against Google GS101 odpm-whi / s2mpg10-powermeter):
  - `energy_value` timestamps `T` are in milliseconds (ms).
  - `energy_value` cumulative energy counters are in micro-watt-seconds (uJ).
  - Therefore `delta_energy_uJ / delta_time_ms` yields average power in milliwatts (mW).
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import sys
import tempfile
import time

IIO_ROOT = pathlib.Path("/sys/bus/iio/devices")
BATTERY_ROOT = pathlib.Path("/sys/class/power_supply/battery")

RAIL_META_RE = re.compile(r"^CH\d+\[([^\]]+)\]:(.+)$")
ENERGY_HEADER_RE = re.compile(r"^t=\d+$")
ENERGY_LINE_RE = re.compile(r"^CH\d+\(T=(\d+)\)\[([^\]]+)\],\s*(\d+)$")


def parse_enabled_rails(text: str, errors: list[str] | None = None) -> dict[str, str]:
    """Parse `enabled_rails` into {rail_name: subsystem_label}."""
    mapping: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = RAIL_META_RE.match(s)
        if m:
            mapping[m.group(1).strip()] = m.group(2).strip()
        elif errors is not None:
            errors.append(f"malformed enabled_rails line: {s!r}")
    return mapping


def parse_energy_value(text: str, errors: list[str] | None = None) -> dict[str, tuple[int, int]]:
    """Parse `energy_value` into {rail_name: (timestamp_ms, energy_uj)}."""
    readings: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or ENERGY_HEADER_RE.match(s):
            continue
        m = ENERGY_LINE_RE.match(s)
        if m:
            readings[m.group(2).strip()] = (int(m.group(1)), int(m.group(3)))
        elif errors is not None:
            errors.append(f"malformed energy_value line: {s!r}")
    return readings


def discover_odpm_devices(iio_root: pathlib.Path | None = None) -> list[tuple[str, pathlib.Path]]:
    """Return sorted list of (chip_name, device_path) for all *-odpm IIO devices."""
    root = IIO_ROOT if iio_root is None else iio_root
    devices: list[tuple[str, pathlib.Path]] = []
    if not root.is_dir():
        return devices
    for dev in sorted(root.glob("iio:device*")):
        name_file = dev / "name"
        energy_file = dev / "energy_value"
        if not name_file.is_file() or not energy_file.is_file():
            continue
        try:
            name = name_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if "odpm" in name.lower():
            devices.append((name, dev))
    return devices


def sample_odpm(
    iio_root: pathlib.Path | None = None,
    errors: list[str] | None = None,
) -> dict[tuple[str, str], tuple[str, int, int]]:
    """Snapshot all ODPM rails -> {(chip, rail): (subsystem, timestamp_ms, energy_uj)}.

    When `errors` is provided, any read or parse failure on a discovered ODPM device
    is appended instead of being silently dropped.
    """
    snap: dict[tuple[str, str], tuple[str, int, int]] = {}
    for chip, dev in discover_odpm_devices(iio_root):
        subsystems: dict[str, str] = {}
        enabled_file = dev / "enabled_rails"
        if enabled_file.is_file():
            try:
                rail_errors: list[str] = []
                subsystems = parse_enabled_rails(
                    enabled_file.read_text(encoding="utf-8", errors="replace"),
                    errors=rail_errors,
                )
                if errors is not None:
                    errors.extend(f"{chip}: {e}" for e in rail_errors)
            except OSError as exc:
                if errors is not None:
                    errors.append(f"{chip}: failed to read enabled_rails: {exc}")
        try:
            raw = (dev / "energy_value").read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            if errors is not None:
                errors.append(f"{chip}: failed to read energy_value: {exc}")
            continue
        parse_errors: list[str] = []
        parsed = parse_energy_value(raw, errors=parse_errors)
        if parse_errors and errors is not None:
            errors.extend(f"{chip}: {e}" for e in parse_errors)
        if not parsed:
            if errors is not None:
                errors.append(f"{chip}: no rails parsed from energy_value")
            continue
        if subsystems:
            missing_enabled = sorted(set(subsystems) - set(parsed))
            if missing_enabled and errors is not None:
                errors.append(f"{chip}: missing enabled rails in energy_value: {', '.join(missing_enabled)}")
        for rail, (ts_ms, energy_uj) in parsed.items():
            snap[(chip, rail)] = (subsystems.get(rail, "unknown"), ts_ms, energy_uj)
    return snap


def compute_rail_power_mw(
    snap1: dict[tuple[str, str], tuple[str, int, int]],
    snap2: dict[tuple[str, str], tuple[str, int, int]],
) -> list[dict[str, object]]:
    """Compute per-rail average power in mW between two ODPM energy snapshots."""
    rows: list[dict[str, object]] = []
    for key in sorted(snap2):
        sub2, t2, e2 = snap2[key]
        chip, rail = key
        power_mw: float | None = None
        if key in snap1:
            _, t1, e1 = snap1[key]
            dt = t2 - t1
            de = e2 - e1
            if dt > 0 and de >= 0:
                power_mw = de / dt  # uJ / ms == mW
        rows.append(
            {
                "chip": chip,
                "rail": rail,
                "subsystem": sub2,
                "timestamp_ms": t2,
                "energy_uj": e2,
                "power_mw": power_mw,
            }
        )
    return rows


def read_battery_telemetry(battery_root: pathlib.Path | None = None) -> dict[str, object]:
    """Read Linux power_supply battery telemetry when present."""
    root = BATTERY_ROOT if battery_root is None else battery_root
    info: dict[str, object] = {}
    if not root.is_dir():
        return info

    def _read_int(fname: str) -> int | None:
        p = root / fname
        if not p.is_file():
            return None
        try:
            return int(p.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    cap = _read_int("capacity")
    volt_uv = _read_int("voltage_now")
    curr_ua = _read_int("current_now")
    temp_d = _read_int("temp")
    status_p = root / "status"
    if status_p.is_file():
        try:
            info["status"] = status_p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
    if cap is not None:
        info["capacity_percent"] = cap
    if volt_uv is not None:
        info["voltage_v"] = volt_uv / 1_000_000.0
    if curr_ua is not None:
        info["current_ma"] = curr_ua / 1_000.0
    if volt_uv is not None and curr_ua is not None:
        info["power_mw"] = (volt_uv * curr_ua) / 1_000_000_000.0
    if temp_d is not None:
        info["temp_c"] = temp_d / 10.0
    return info


def _prom_escape(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def format_prometheus(rows: list[dict[str, object]], battery: dict[str, object]) -> str:
    lines: list[str] = []
    if rows:
        lines.append("# HELP headless_phone_rail_energy_microjoules Cumulative ODPM rail energy counter in microjoules.")
        lines.append("# TYPE headless_phone_rail_energy_microjoules counter")
        for r in rows:
            labels = (
                f'chip="{_prom_escape(str(r["chip"]))}",'
                f'rail="{_prom_escape(str(r["rail"]))}",'
                f'subsystem="{_prom_escape(str(r["subsystem"]))}"'
            )
            lines.append(f"headless_phone_rail_energy_microjoules{{{labels}}} {r['energy_uj']}")

        pw_rows = [r for r in rows if r["power_mw"] is not None]
        if pw_rows:
            lines.append("# HELP headless_phone_rail_power_milliwatts Instantaneous sampled ODPM rail power in milliwatts.")
            lines.append("# TYPE headless_phone_rail_power_milliwatts gauge")
            for r in pw_rows:
                labels = (
                    f'chip="{_prom_escape(str(r["chip"]))}",'
                    f'rail="{_prom_escape(str(r["rail"]))}",'
                    f'subsystem="{_prom_escape(str(r["subsystem"]))}"'
                )
                lines.append(f"headless_phone_rail_power_milliwatts{{{labels}}} {float(r['power_mw']):.3f}")

    if "capacity_percent" in battery:
        lines.append("# HELP headless_phone_battery_capacity_percent Battery state of charge percentage.")
        lines.append("# TYPE headless_phone_battery_capacity_percent gauge")
        lines.append(f"headless_phone_battery_capacity_percent {battery['capacity_percent']}")
    if "voltage_v" in battery:
        lines.append("# HELP headless_phone_battery_voltage_volts Battery terminal voltage in volts.")
        lines.append("# TYPE headless_phone_battery_voltage_volts gauge")
        lines.append(f"headless_phone_battery_voltage_volts {float(battery['voltage_v']):.4f}")
    if "power_mw" in battery:
        lines.append("# HELP headless_phone_battery_power_milliwatts Net battery power in milliwatts (negative = discharging).")
        lines.append("# TYPE headless_phone_battery_power_milliwatts gauge")
        lines.append(f"headless_phone_battery_power_milliwatts {float(battery['power_mw']):.3f}")
    if "temp_c" in battery:
        lines.append("# HELP headless_phone_battery_temperature_celsius Battery temperature in degrees Celsius.")
        lines.append("# TYPE headless_phone_battery_temperature_celsius gauge")
        lines.append(f"headless_phone_battery_temperature_celsius {float(battery['temp_c']):.1f}")
    return "\n".join(lines) + ("\n" if lines else "")


def format_table(rows: list[dict[str, object]], battery: dict[str, object]) -> str:
    lines: list[str] = []
    if rows:
        lines.append(f"{'CHIP':<14} {'RAIL':<20} {'SUBSYSTEM':<12} {'POWER (mW)':>10} {'ENERGY (uJ)':>15}")
        valid_mw: list[float] = []
        for r in rows:
            pw = r["power_mw"]
            pw_str = f"{float(pw):10.2f}" if pw is not None else f"{'n/a':>10}"
            if pw is not None:
                valid_mw.append(float(pw))
            lines.append(f"{str(r['chip']):<14} {str(r['rail']):<20} {str(r['subsystem']):<12} {pw_str} {int(r['energy_uj']):15d}")
        if len(valid_mw) == len(rows):
            lines.append(f"{'TOTAL (ODPM)':<48} {sum(valid_mw):10.2f} mW")
        elif valid_mw:
            lines.append(
                f"{'TOTAL (ODPM)':<48} {'n/a':>10} (partial: {sum(valid_mw):.2f} mW across {len(valid_mw)}/{len(rows)} rails)"
            )
        else:
            lines.append(f"{'TOTAL (ODPM)':<48} {'n/a':>10}")
    else:
        lines.append("No ODPM IIO power-meter devices found.")

    if battery:
        parts = []
        if "capacity_percent" in battery:
            parts.append(f"soc={battery['capacity_percent']}%")
        if "status" in battery:
            parts.append(f"status={battery['status']}")
        if "voltage_v" in battery:
            parts.append(f"v={float(battery['voltage_v']):.3f}V")
        if "current_ma" in battery:
            parts.append(f"i={float(battery['current_ma']):.1f}mA")
        if "power_mw" in battery:
            parts.append(f"p={float(battery['power_mw']):.1f}mW")
        if "temp_c" in battery:
            parts.append(f"temp={float(battery['temp_c']):.1f}C")
        lines.append("Battery: " + " ".join(parts))
    return "\n".join(lines) + "\n"


def atomic_write_text(dest: pathlib.Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sample Pixel ODPM power rails and battery telemetry.")
    parser.add_argument("--interval", type=float, default=1.0, help="Sampling window in seconds for mW calculation (default: 1.0)")
    parser.add_argument("--prometheus", action="store_true", help="Output Prometheus textfile collector format")
    parser.add_argument("--prom-file", type=pathlib.Path, default=None, help="Atomically write Prometheus metrics to this path")
    args = parser.parse_args(argv)

    errors: list[str] = []
    snap1 = sample_odpm(errors=errors)
    if snap1 and not errors and args.interval > 0:
        time.sleep(args.interval)
        snap2 = sample_odpm(errors=errors)
    else:
        snap2 = snap1

    missing_rails = sorted(set(snap1) - set(snap2))
    if missing_rails:
        missing_str = ", ".join(f"{chip}:{rail}" for chip, rail in missing_rails)
        errors.append(f"rails missing in second snapshot: {missing_str}")

    if errors:
        for err in errors:
            print(f"[headless-power-metrics] ERROR: {err}", file=sys.stderr)
        return 1

    rows = compute_rail_power_mw(snap1, snap2)
    battery = read_battery_telemetry()

    if args.prom_file is not None:
        payload = format_prometheus(rows, battery)
        if not payload:
            print("[headless-power-metrics] ERROR: no ODPM or battery metrics collected; refusing to write empty prom file", file=sys.stderr)
            return 1
        atomic_write_text(args.prom_file, payload)
        return 0
    if args.prometheus:
        sys.stdout.write(format_prometheus(rows, battery))
    else:
        sys.stdout.write(format_table(rows, battery))
    return 0


if __name__ == "__main__":
    sys.exit(main())
