#!/usr/bin/env python3
"""Standalone, toggleable low-battery and weak-charger brownout protection guard.

Prevents battery depletion and voltage collapse under heavy workloads (for example,
running camera/TPU pipelines while plugged into a 5V/500mA USB-SDP port where Pixel
`max1720x`/`google_battery` reports `status=Not charging` and negative `current_now`)
from triggering hardware brownouts that can latch accelerators (e.g. Mali-G78 OpenCL).

Disable or re-enable cleanly anytime via systemd:
  sudo systemctl disable --now headless-brownout-guard.service
  sudo systemctl enable --now headless-brownout-guard.service

Optional configuration (KEY=VALUE, parsed safely without shell execution):
  /etc/headless-phone/brownout-guard.conf

Precedence (highest wins):
  CLI flags > environment variables > config file > built-in defaults

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import pathlib
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Protocol

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

DEFAULT_CONFIG_PATH = pathlib.Path("/etc/headless-phone/brownout-guard.conf")
DEFAULT_SYSFS_ROOT = pathlib.Path("/sys")
DEFAULT_STATE_FILE = pathlib.Path("/run/headless-phone/brownout-guard-state.json")

WEAK_CHARGER_CURRENT_LIMIT_UA = 500_000
WEAK_CHARGER_WARN_INTERVAL_SECONDS = 900  # ~15 minutes
STATE_SCHEMA_VERSION = 1

LOG_PREFIX = "[headless-brownout-guard]"

# Strict systemd unit name allowlist:
# - starts with ASCII alphanumeric (blocks leading '-', '.', '/', etc.)
# - only safe systemd unit characters (no whitespace, slashes, backslashes, shell chars)
# - must end with a standard systemd unit type suffix
# - rejects path traversal ('..') and uninstantiated templates ('@.<type>')
_UNIT_TYPE_SUFFIXES = (
    "service",
    "socket",
    "target",
    "timer",
    "mount",
    "automount",
    "swap",
    "path",
    "slice",
    "scope",
)
_UNIT_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9:_@.-]*\.(" + "|".join(_UNIT_TYPE_SUFFIXES) + r")$"
)
_BRACKETED_TOKEN_RE = re.compile(r"\[([^\]]+)\]")

_SKIP_RESUME_ENABLED_STATES = frozenset({"disabled", "masked", "masked-runtime", "not-found"})
_USB_SUPPLY_TYPES = frozenset({"USB", "USB_PD", "USB_DCP", "USB_CDP", "USB_ACA", "USB_C"})
_EXTERNAL_SUPPLY_TYPES = _USB_SUPPLY_TYPES | frozenset({"Mains", "Wireless"})

CONFIG_KEYS = frozenset(
    {
        "SHED_SOC",
        "RECOVER_SOC",
        "CRITICAL_VOLTAGE_MV",
        "RECOVER_VOLTAGE_MV",
        "SUSTAINED_SECONDS",
        "VOLTAGE_SUSTAINED_SECONDS",
        "RECOVER_SECONDS",
        "POLL_INTERVAL_SECONDS",
        "SHED_UNITS",
        "RESUME_ON_RECOVER",
        "WARN_WEAK_CHARGER",
        "DISCHARGE_CURRENT_UA",
    }
)


class ConfigError(ValueError):
    """Raised when configuration syntax or values fail strict validation."""


@dataclass(frozen=True)
class GuardConfig:
    """Validated runtime configuration for headless-brownout-guard."""

    shed_soc: int = 15
    recover_soc: int = 25
    critical_voltage_mv: int = 3450
    recover_voltage_mv: int = 3650
    sustained_seconds: int = 60
    voltage_sustained_seconds: int = 15
    recover_seconds: int = 30
    poll_interval_seconds: int = 15
    shed_units: tuple[str, ...] = ("headless-frigate-camera.service",)
    resume_on_recover: bool = True
    warn_weak_charger: bool = True
    discharge_current_ua: int = 50000
    config_path: pathlib.Path = DEFAULT_CONFIG_PATH
    config_loaded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_path": str(self.config_path),
            "config_loaded": self.config_loaded,
            "shed_soc": self.shed_soc,
            "recover_soc": self.recover_soc,
            "critical_voltage_mv": self.critical_voltage_mv,
            "recover_voltage_mv": self.recover_voltage_mv,
            "sustained_seconds": self.sustained_seconds,
            "voltage_sustained_seconds": self.voltage_sustained_seconds,
            "recover_seconds": self.recover_seconds,
            "poll_interval_seconds": self.poll_interval_seconds,
            "shed_units": list(self.shed_units),
            "resume_on_recover": self.resume_on_recover,
            "warn_weak_charger": self.warn_weak_charger,
            "discharge_current_ua": self.discharge_current_ua,
        }


@dataclass
class PowerTelemetry:
    """Snapshot of battery, USB charger, and Type-C PD sysfs telemetry."""

    battery_present: bool = False
    battery_supply: str | None = None
    present_raw: int | None = None
    capacity: int | None = None
    status: str | None = None
    voltage_uv: int | None = None
    current_ua: int | None = None
    temp_decidegc: int | None = None
    usb_online: bool = False
    external_power_online: bool = False
    usb_supply: str | None = None
    usb_type_raw: str | None = None
    usb_type: str | None = None
    input_current_limit_ua: int | None = None
    pd_partner: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def voltage_mv(self) -> int | None:
        if self.voltage_uv is None:
            return None
        return self.voltage_uv // 1000

    @property
    def current_ma(self) -> float | None:
        if self.current_ua is None:
            return None
        return round(self.current_ua / 1000.0, 2)

    @property
    def temp_c(self) -> float | None:
        if self.temp_decidegc is None:
            return None
        return round(self.temp_decidegc / 10.0, 1)

    @property
    def input_current_limit_ma(self) -> float | None:
        if self.input_current_limit_ua is None:
            return None
        return round(self.input_current_limit_ua / 1000.0, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "battery_supply": self.battery_supply,
            "present": self.battery_present,
            "capacity_percent": self.capacity,
            "status": self.status,
            "voltage_uv": self.voltage_uv,
            "voltage_mv": self.voltage_mv,
            "current_ua": self.current_ua,
            "current_ma": self.current_ma,
            "temp_c": self.temp_c,
            "usb_online": self.usb_online,
            "external_power_online": self.external_power_online,
            "usb_supply": self.usb_supply,
            "usb_type_raw": self.usb_type_raw,
            "usb_type": self.usb_type,
            "input_current_limit_ua": self.input_current_limit_ua,
            "input_current_limit_ma": self.input_current_limit_ma,
            "pd_partner": self.pd_partner,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class PowerAssessment:
    """Derived drain, stability, weak-charger, and threshold booleans."""

    is_draining: bool
    is_charging_or_stable: bool
    is_weak_charger: bool
    weak_charger_reasons: tuple[str, ...]
    low_soc_condition: bool
    critical_voltage_condition: bool
    recovery_condition: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_draining": self.is_draining,
            "is_charging_or_stable": self.is_charging_or_stable,
            "is_weak_charger": self.is_weak_charger,
            "weak_charger_reasons": list(self.weak_charger_reasons),
            "low_soc_condition": self.low_soc_condition,
            "critical_voltage_condition": self.critical_voltage_condition,
            "recovery_condition": self.recovery_condition,
        }


@dataclass
class GuardState:
    """Persistent runtime state stored atomically under /run/headless-phone."""

    shed_active: bool = False
    awaiting_manual_resume: bool = False
    shed_units: list[str] = field(default_factory=list)
    shed_reason: str | None = None
    shed_at: str | None = None
    resumed_at: str | None = None
    manual_resume_id: str | None = None
    low_soc_since_mono: float | None = None
    voltage_since_mono: float | None = None
    recover_since_mono: float | None = None
    last_weak_charger_warn_mono: float | None = None
    updated_mono: float | None = None
    updated_at: str | None = None

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_SCHEMA_VERSION,
            "shed_active": self.shed_active,
            "awaiting_manual_resume": self.awaiting_manual_resume,
            "shed_units": list(self.shed_units),
            "shed_reason": self.shed_reason,
            "shed_at": self.shed_at,
            "resumed_at": self.resumed_at,
            "manual_resume_id": self.manual_resume_id,
            "low_soc_since_mono": self.low_soc_since_mono,
            "voltage_since_mono": self.voltage_since_mono,
            "recover_since_mono": self.recover_since_mono,
            "last_weak_charger_warn_mono": self.last_weak_charger_warn_mono,
            "updated_mono": self.updated_mono,
            "updated_at": self.updated_at,
        }

    def snapshot_tuple(self) -> tuple[Any, ...]:
        """Comparable snapshot of persisted fields (excluding timestamps updated on write)."""
        return (
            self.shed_active,
            self.awaiting_manual_resume,
            tuple(self.shed_units),
            self.shed_reason,
            self.shed_at,
            self.resumed_at,
            self.manual_resume_id,
            self.low_soc_since_mono,
            self.voltage_since_mono,
            self.recover_since_mono,
            self.last_weak_charger_warn_mono,
        )


class UnitController(Protocol):
    """Abstract interface for querying, stopping, and starting systemd units."""

    def is_active(self, unit: str) -> bool: ...

    def is_enabled_state(self, unit: str) -> str: ...

    def stop(self, unit: str) -> tuple[bool, str]: ...

    def start(self, unit: str) -> tuple[bool, str]: ...


class SystemdController:
    """Safe subprocess wrapper around `systemctl` (no shell execution)."""

    def __init__(self, systemctl_bin: str = "systemctl") -> None:
        self._bin = systemctl_bin

    def _run(self, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self._bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def is_active(self, unit: str) -> bool:
        validate_unit_name(unit)
        try:
            proc = self._run(["is-active", "--quiet", "--", unit], timeout=10.0)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0

    def is_enabled_state(self, unit: str) -> str:
        validate_unit_name(unit)
        try:
            proc = self._run(["is-enabled", "--", unit], timeout=10.0)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"error:{exc}"
        stdout = (proc.stdout or "").strip()
        if stdout:
            return stdout.splitlines()[0].strip().lower()
        stderr = (proc.stderr or "").strip().lower()
        if proc.returncode == 4 or "no such file" in stderr or "not-found" in stderr:
            return "not-found"
        return "enabled" if proc.returncode == 0 else "unknown"

    def stop(self, unit: str) -> tuple[bool, str]:
        validate_unit_name(unit)
        try:
            proc = self._run(["stop", "--", unit], timeout=30.0)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)
        if proc.returncode == 0:
            return True, ""
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return False, detail

    def start(self, unit: str) -> tuple[bool, str]:
        validate_unit_name(unit)
        try:
            proc = self._run(["start", "--", unit], timeout=30.0)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)
        if proc.returncode == 0:
            return True, ""
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return False, detail


def _setup_logger(name: str = "headless_brownout_guard") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(f"{LOG_PREFIX} %(levelname)s: %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_unit_name(unit: str) -> str:
    """Strictly validate a single systemd unit name."""
    if not isinstance(unit, str):
        raise ConfigError(f"invalid systemd unit name: {unit!r}")
    s = unit.strip()
    if not s:
        raise ConfigError("empty systemd unit name")
    if len(s) > 256:
        raise ConfigError(f"systemd unit name exceeds 256 characters: {s!r}")
    if ".." in s or "/" in s or "\\" in s or "@." in s:
        raise ConfigError(f"unsafe systemd unit name: {s!r}")
    if not _UNIT_NAME_RE.match(s):
        raise ConfigError(f"invalid systemd unit name: {s!r}")
    return s


def parse_shed_units(raw: str) -> tuple[str, ...]:
    """Parse and strictly validate space/comma-separated systemd unit names."""
    if not isinstance(raw, str):
        raise ConfigError(f"SHED_UNITS must be a string, got {type(raw).__name__}")
    stripped = raw.strip()
    if not stripped:
        raise ConfigError("SHED_UNITS must specify at least one valid systemd unit")
    tokens = [tok for tok in re.split(r"[\s,]+", stripped) if tok]
    if not tokens:
        raise ConfigError("SHED_UNITS must specify at least one valid systemd unit")
    seen: set[str] = set()
    units: list[str] = []
    for tok in tokens:
        valid = validate_unit_name(tok)
        if valid not in seen:
            seen.add(valid)
            units.append(valid)
    return tuple(units)


def _parse_int(key: str, raw: str | int, *, min_val: int, max_val: int) -> int:
    if isinstance(raw, bool):
        raise ConfigError(f"{key} must be an integer, got boolean {raw!r}")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        s = raw.strip()
        if not re.fullmatch(r"[+-]?[0-9]+", s):
            raise ConfigError(f"{key} must be an integer, got {raw!r}")
        val = int(s, 10)
    else:
        raise ConfigError(f"{key} must be an integer, got {raw!r}")
    if val < min_val or val > max_val:
        raise ConfigError(f"{key}={val} out of allowed range [{min_val}..{max_val}]")
    return val


def _parse_flag01(key: str, raw: str | int | bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        if raw in (0, 1):
            return bool(raw)
        raise ConfigError(f"{key} must be 0 or 1, got {raw!r}")
    if isinstance(raw, str):
        s = raw.strip()
        if s == "1":
            return True
        if s == "0":
            return False
    raise ConfigError(f"{key} must be 0 or 1, got {raw!r}")


def _unquote_value(raw_val: str, line_no: int) -> str:
    """Safely parse a KEY=VALUE right-hand side without any shell evaluation."""
    s = raw_val.strip()
    if not s:
        return ""
    if s[0] in ('"', "'"):
        quote = s[0]
        end_idx = s.find(quote, 1)
        if end_idx == -1:
            raise ConfigError(f"config line {line_no}: unterminated {quote} quote")
        inner = s[1:end_idx]
        trailing = s[end_idx + 1 :].strip()
        if trailing and not trailing.startswith("#"):
            raise ConfigError(f"config line {line_no}: unexpected trailing content after closing quote: {trailing!r}")
        return inner.strip()
    # Unquoted value: allow optional trailing `# comment`
    hash_idx = s.find("#")
    if hash_idx != -1:
        s = s[:hash_idx]
    return s.strip()


def parse_config_text(text: str) -> dict[str, str]:
    """Safely parse KEY=VALUE config file text with strict syntax and key validation."""
    parsed: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"config line {line_no}: expected KEY=VALUE, got {raw_line!r}")
        key_part, val_part = line.split("=", 1)
        key = key_part.strip()
        if not key or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ConfigError(f"config line {line_no}: invalid configuration key {key!r}")
        if key not in CONFIG_KEYS:
            raise ConfigError(f"config line {line_no}: unknown configuration key {key!r}")
        parsed[key] = _unquote_value(val_part, line_no)
    return parsed


def load_config(
    config_path: pathlib.Path | None = None,
    *,
    require_config_file: bool = False,
    env: Mapping[str, str] | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
) -> GuardConfig:
    """Load and strictly validate config from defaults -> file -> env -> CLI flags."""
    path = DEFAULT_CONFIG_PATH if config_path is None else config_path
    merged: dict[str, Any] = {
        "SHED_SOC": 15,
        "RECOVER_SOC": 25,
        "CRITICAL_VOLTAGE_MV": 3450,
        "RECOVER_VOLTAGE_MV": 3650,
        "SUSTAINED_SECONDS": 60,
        "VOLTAGE_SUSTAINED_SECONDS": 15,
        "RECOVER_SECONDS": 30,
        "POLL_INTERVAL_SECONDS": 15,
        "SHED_UNITS": "headless-frigate-camera.service",
        "RESUME_ON_RECOVER": 1,
        "WARN_WEAK_CHARGER": 1,
        "DISCHARGE_CURRENT_UA": 50000,
    }

    config_loaded = False
    if path.exists():
        if not path.is_file():
            raise ConfigError(f"config path is not a regular file: {path}")
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"failed to read config file {path}: {exc}") from exc
        merged.update(parse_config_text(text))
        config_loaded = True
    elif require_config_file:
        raise ConfigError(f"config file not found: {path}")

    env_map = os.environ if env is None else env
    for key in CONFIG_KEYS:
        if key in env_map:
            merged[key] = env_map[key]

    if cli_overrides:
        for key, val in cli_overrides.items():
            if val is not None:
                if key not in CONFIG_KEYS:
                    raise ConfigError(f"unknown override key {key!r}")
                merged[key] = val

    shed_soc = _parse_int("SHED_SOC", merged["SHED_SOC"], min_val=5, max_val=95)
    recover_soc = _parse_int("RECOVER_SOC", merged["RECOVER_SOC"], min_val=6, max_val=100)
    if recover_soc <= shed_soc:
        raise ConfigError(f"RECOVER_SOC ({recover_soc}) must be strictly greater than SHED_SOC ({shed_soc})")

    critical_voltage_mv = _parse_int("CRITICAL_VOLTAGE_MV", merged["CRITICAL_VOLTAGE_MV"], min_val=3000, max_val=4200)
    recover_voltage_mv = _parse_int("RECOVER_VOLTAGE_MV", merged["RECOVER_VOLTAGE_MV"], min_val=3001, max_val=4500)
    if recover_voltage_mv <= critical_voltage_mv:
        raise ConfigError(
            f"RECOVER_VOLTAGE_MV ({recover_voltage_mv}) must be strictly greater than "
            f"CRITICAL_VOLTAGE_MV ({critical_voltage_mv})"
        )

    sustained_seconds = _parse_int("SUSTAINED_SECONDS", merged["SUSTAINED_SECONDS"], min_val=0, max_val=86400)
    voltage_sustained_seconds = _parse_int(
        "VOLTAGE_SUSTAINED_SECONDS", merged["VOLTAGE_SUSTAINED_SECONDS"], min_val=0, max_val=86400
    )
    recover_seconds = _parse_int("RECOVER_SECONDS", merged["RECOVER_SECONDS"], min_val=0, max_val=86400)
    poll_interval_seconds = _parse_int(
        "POLL_INTERVAL_SECONDS", merged["POLL_INTERVAL_SECONDS"], min_val=1, max_val=3600
    )
    discharge_current_ua = _parse_int(
        "DISCHARGE_CURRENT_UA", merged["DISCHARGE_CURRENT_UA"], min_val=1, max_val=10_000_000
    )

    shed_units_raw = merged["SHED_UNITS"]
    if isinstance(shed_units_raw, (list, tuple)):
        if not shed_units_raw:
            raise ConfigError("SHED_UNITS must specify at least one valid systemd unit")
        shed_units = parse_shed_units(" ".join(str(u) for u in shed_units_raw))
    else:
        shed_units = parse_shed_units(str(shed_units_raw))

    resume_on_recover = _parse_flag01("RESUME_ON_RECOVER", merged["RESUME_ON_RECOVER"])
    warn_weak_charger = _parse_flag01("WARN_WEAK_CHARGER", merged["WARN_WEAK_CHARGER"])

    return GuardConfig(
        shed_soc=shed_soc,
        recover_soc=recover_soc,
        critical_voltage_mv=critical_voltage_mv,
        recover_voltage_mv=recover_voltage_mv,
        sustained_seconds=sustained_seconds,
        voltage_sustained_seconds=voltage_sustained_seconds,
        recover_seconds=recover_seconds,
        poll_interval_seconds=poll_interval_seconds,
        shed_units=shed_units,
        resume_on_recover=resume_on_recover,
        warn_weak_charger=warn_weak_charger,
        discharge_current_ua=discharge_current_ua,
        config_path=path,
        config_loaded=config_loaded,
    )


def _read_sysfs_text(path: pathlib.Path, errors: list[str] | None = None, *, label: str | None = None) -> str | None:
    if not path.exists():
        return None
    try:
        val = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        if errors is not None:
            errors.append(f"failed to read {label or path.name}: {exc}")
        return None
    if val == "":
        if errors is not None:
            errors.append(f"empty value in {label or path.name}")
        return None
    return val


def _read_sysfs_int(path: pathlib.Path, errors: list[str] | None = None, *, label: str | None = None) -> int | None:
    raw = _read_sysfs_text(path, errors=errors, label=label)
    if raw is None:
        return None
    try:
        return int(raw, 10)
    except ValueError:
        if errors is not None:
            errors.append(f"non-integer value in {label or path.name}: {raw!r}")
        return None


def parse_active_usb_type(raw: str | None) -> str | None:
    """Extract the active bracketed token from Linux power_supply `usb_type`."""
    if not raw:
        return None
    m = _BRACKETED_TOKEN_RE.search(raw)
    if m:
        token = m.group(1).strip()
        return token if token else None
    tokens = raw.strip().split()
    if len(tokens) == 1:
        return tokens[0]
    return None


def _normalize_pd_partner(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in ("yes", "1", "true"):
        return "yes"
    if val in ("no", "0", "false"):
        return "no"
    return None


def _find_battery_dir(ps_root: pathlib.Path) -> pathlib.Path | None:
    if not ps_root.is_dir():
        return None
    direct = ps_root / "battery"
    if direct.is_dir():
        return direct
    for entry in sorted(ps_root.iterdir()):
        if not entry.is_dir():
            continue
        ptype = _read_sysfs_text(entry / "type")
        if ptype and ptype.lower() == "battery":
            return entry
    return None


def _read_typec_pd_partner(sysfs_root: pathlib.Path, usb_dirs: list[pathlib.Path]) -> str | None:
    typec_root = sysfs_root / "class" / "typec"
    found: list[str] = []
    if typec_root.is_dir():
        for partner_dir in sorted(typec_root.glob("port*-partner")):
            if not partner_dir.is_dir():
                continue
            val = _normalize_pd_partner(_read_sysfs_text(partner_dir / "supports_usb_power_delivery"))
            if val is not None:
                found.append(val)
        if not found:
            for port_dir in sorted(typec_root.glob("port*")):
                if not port_dir.is_dir():
                    continue
                val = _normalize_pd_partner(_read_sysfs_text(port_dir / "pd_partner"))
                if val is not None:
                    found.append(val)
    if "yes" in found:
        return "yes"
    if "no" in found:
        return "no"

    for udir in usb_dirs:
        val = _normalize_pd_partner(_read_sysfs_text(udir / "pd_partner"))
        if val is not None:
            return val
    return None


def read_power_telemetry(sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT) -> PowerTelemetry:
    """Read battery, USB charger, and Type-C PD telemetry from Linux sysfs."""
    ps_root = sysfs_root / "class" / "power_supply"
    bat_dir = _find_battery_dir(ps_root)
    if bat_dir is None:
        return PowerTelemetry(battery_present=False)

    errors: list[str] = []
    present_val = _read_sysfs_int(bat_dir / "present", errors=errors, label=f"{bat_dir.name}/present")
    if present_val == 0:
        return PowerTelemetry(
            battery_present=False,
            battery_supply=bat_dir.name,
            present_raw=0,
            errors=errors,
        )
    if present_val is not None and present_val not in (0, 1):
        errors.append(f"unexpected {bat_dir.name}/present value: {present_val}")

    capacity = _read_sysfs_int(bat_dir / "capacity", errors=errors, label=f"{bat_dir.name}/capacity")
    if capacity is not None and (capacity < 0 or capacity > 100):
        errors.append(f"out-of-range {bat_dir.name}/capacity value: {capacity}")
        capacity = None

    status = _read_sysfs_text(bat_dir / "status", errors=errors, label=f"{bat_dir.name}/status")
    voltage_uv = _read_sysfs_int(bat_dir / "voltage_now", errors=errors, label=f"{bat_dir.name}/voltage_now")
    if voltage_uv is not None and voltage_uv <= 0:
        errors.append(f"non-positive {bat_dir.name}/voltage_now value: {voltage_uv}")
        voltage_uv = None

    current_ua = _read_sysfs_int(bat_dir / "current_now", errors=errors, label=f"{bat_dir.name}/current_now")
    temp_decidegc = _read_sysfs_int(bat_dir / "temp", errors=errors, label=f"{bat_dir.name}/temp")

    # Discover USB and external charger power_supply nodes
    usb_dirs: list[pathlib.Path] = []
    other_ext_dirs: list[pathlib.Path] = []
    if ps_root.is_dir():
        direct_usb = ps_root / "usb"
        if direct_usb.is_dir():
            usb_dirs.append(direct_usb)
        for entry in sorted(ps_root.iterdir()):
            if not entry.is_dir() or entry == bat_dir or entry == direct_usb:
                continue
            name_l = entry.name.lower()
            ptype = _read_sysfs_text(entry / "type")
            if ptype in _USB_SUPPLY_TYPES or name_l.startswith(("usb", "tcpm-source-psy")):
                usb_dirs.append(entry)
            elif ptype in _EXTERNAL_SUPPLY_TYPES or name_l in ("wireless", "ac", "dc", "mains", "main-charger"):
                other_ext_dirs.append(entry)

    usb_online = False
    usb_supply: str | None = None
    for udir in usb_dirs:
        online = _read_sysfs_int(udir / "online")
        if online == 1:
            usb_online = True
            if usb_supply is None:
                usb_supply = udir.name

    external_power_online = usb_online
    if not external_power_online:
        for edir in other_ext_dirs:
            if _read_sysfs_int(edir / "online") == 1:
                external_power_online = True
                break

    # Prioritize online USB supply, then `usb`, then remaining USB supplies
    ordered_usb_dirs = sorted(
        usb_dirs,
        key=lambda d: (0 if d.name == usb_supply else (1 if d.name == "usb" else 2)),
    )

    usb_type_raw: str | None = None
    usb_type: str | None = None
    for udir in ordered_usb_dirs:
        raw = _read_sysfs_text(udir / "usb_type")
        if raw is None:
            continue
        parsed_type = parse_active_usb_type(raw)
        if usb_type_raw is None:
            usb_type_raw = raw
            usb_type = parsed_type
        if parsed_type and parsed_type.lower() != "unknown":
            usb_type_raw = raw
            usb_type = parsed_type
            break

    input_current_limit_ua: int | None = None
    limit_candidates = [*ordered_usb_dirs]
    main_chg = ps_root / "main-charger"
    if main_chg.is_dir() and main_chg not in limit_candidates:
        limit_candidates.append(main_chg)
    for cdir in limit_candidates:
        for attr in ("input_current_limit", "current_max"):
            val = _read_sysfs_int(cdir / attr)
            if val is not None and val >= 0:
                input_current_limit_ua = val
                break
        if input_current_limit_ua is not None:
            break

    pd_partner = _read_typec_pd_partner(sysfs_root, ordered_usb_dirs)

    return PowerTelemetry(
        battery_present=True,
        battery_supply=bat_dir.name,
        present_raw=present_val,
        capacity=capacity,
        status=status,
        voltage_uv=voltage_uv,
        current_ua=current_ua,
        temp_decidegc=temp_decidegc,
        usb_online=usb_online,
        external_power_online=external_power_online,
        usb_supply=usb_supply or (ordered_usb_dirs[0].name if ordered_usb_dirs else None),
        usb_type_raw=usb_type_raw,
        usb_type=usb_type,
        input_current_limit_ua=input_current_limit_ua,
        pd_partner=pd_partner,
        errors=errors,
    )


def assess_power(telemetry: PowerTelemetry, cfg: GuardConfig) -> PowerAssessment:
    """Classify drain, charging/stability, weak-charger state, and threshold triggers.

    Hardware sign convention (fail-safe across signed and unsigned-magnitude gauges):
      - Pixel `max1720x` / `google_battery` reports negative `current_now` on net
        drain even when `status` reads `"Not charging"` (5V/500mA USB-SDP under load)
        or `"Charging"`.
      - Unsigned-magnitude Linux fuel gauges report positive `current_now` while
        `status == "Discharging"`, including when genuinely discharging on a weak
        charger with USB/external power online. Therefore `status == "Discharging"`
        is ALWAYS treated as draining and is NEVER overridden to stable/recovering
        by a positive `current_now` reading.
    """
    curr = telemetry.current_ua
    status = telemetry.status

    if curr is not None and curr <= -cfg.discharge_current_ua:
        is_draining = True
    elif status == "Discharging":
        is_draining = True
    else:
        is_draining = False

    external_online = telemetry.usb_online or telemetry.external_power_online
    is_charging_or_stable = (not is_draining) and (
        status in ("Charging", "Full")
        or (
            status == "Not charging"
            and external_online
            and (curr is None or curr >= 0)
        )
    )

    weak_reasons: list[str] = []
    if is_draining and telemetry.usb_online:
        if telemetry.usb_type is not None and telemetry.usb_type.upper() == "SDP":
            weak_reasons.append("usb_type=SDP")
        if (
            telemetry.input_current_limit_ua is not None
            and telemetry.input_current_limit_ua <= WEAK_CHARGER_CURRENT_LIMIT_UA
        ):
            weak_reasons.append(f"input_current_limit={telemetry.input_current_limit_ua // 1000}mA<=500mA")
        if telemetry.pd_partner == "no":
            weak_reasons.append("pd_partner=no")
    is_weak_charger = bool(weak_reasons)

    low_soc_condition = (
        is_draining
        and telemetry.capacity is not None
        and telemetry.capacity <= cfg.shed_soc
    )

    critical_voltage_condition = (
        telemetry.voltage_uv is not None
        and telemetry.voltage_uv <= cfg.critical_voltage_mv * 1000
    )

    voltage_read_error = any("voltage_now" in err for err in telemetry.errors)
    voltage_ok = (not voltage_read_error) and (
        telemetry.voltage_uv is None
        or telemetry.voltage_uv >= cfg.recover_voltage_mv * 1000
    )
    recovery_condition = (
        is_charging_or_stable
        and telemetry.capacity is not None
        and telemetry.capacity >= cfg.recover_soc
        and voltage_ok
    )

    return PowerAssessment(
        is_draining=is_draining,
        is_charging_or_stable=is_charging_or_stable,
        is_weak_charger=is_weak_charger,
        weak_charger_reasons=tuple(weak_reasons),
        low_soc_condition=low_soc_condition,
        critical_voltage_condition=critical_voltage_condition,
        recovery_condition=recovery_condition,
    )


def atomic_write_json(dest: pathlib.Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON via temp file + flush + fsync + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dest)
        if os.name == "posix":
            try:
                dir_fd = os.open(str(dest.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _state_lock_path(state_file: pathlib.Path) -> pathlib.Path:
    return state_file.parent / f"{state_file.name}.lock"


@contextlib.contextmanager
def state_file_lock(
    state_file: pathlib.Path,
    *,
    logger: logging.Logger | None = None,
) -> Iterator[None]:
    """Acquire an exclusive POSIX advisory lock on `<state_file>.lock` (no-op on Windows)."""
    if os.name != "posix" or fcntl is None:
        yield
        return

    lock_path = _state_lock_path(state_file)
    fd: int | None = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(str(lock_path), flags, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        if logger:
            logger.warning("unable to acquire state lock %s: %s; proceeding unlocked", lock_path, exc)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None
        yield
        return

    try:
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _opt_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def _opt_str(val: Any) -> str | None:
    return val if isinstance(val, str) else None


_DISK_READ_ERROR = object()


def _parse_state_bytes(
    raw_bytes: bytes,
    state_file: pathlib.Path,
    logger: logging.Logger | None = None,
) -> GuardState:
    """Parse raw UTF-8 JSON state bytes into a sanitized GuardState."""
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        if logger:
            logger.warning("ignoring unreadable/corrupt state file %s: %s", state_file, exc)
        return GuardState()
    if not isinstance(raw, dict):
        if logger:
            logger.warning("ignoring malformed state file %s (expected JSON object)", state_file)
        return GuardState()

    shed_units: list[str] = []
    raw_units = raw.get("shed_units")
    if isinstance(raw_units, list):
        for item in raw_units:
            if not isinstance(item, str):
                continue
            try:
                valid = validate_unit_name(item)
            except ConfigError:
                if logger:
                    logger.warning("dropping invalid unit %r from state file %s", item, state_file)
                continue
            if valid not in shed_units:
                shed_units.append(valid)

    raw_shed_active = bool(raw.get("shed_active", False))
    if raw_shed_active:
        shed_active = True
        awaiting_manual_resume = False
    else:
        shed_active = False
        if "awaiting_manual_resume" in raw and isinstance(raw["awaiting_manual_resume"], bool):
            awaiting_manual_resume = raw["awaiting_manual_resume"] and bool(shed_units)
        else:
            awaiting_manual_resume = bool(shed_units)

    return GuardState(
        shed_active=shed_active,
        awaiting_manual_resume=awaiting_manual_resume,
        shed_units=shed_units,
        shed_reason=_opt_str(raw.get("shed_reason")),
        shed_at=_opt_str(raw.get("shed_at")),
        resumed_at=_opt_str(raw.get("resumed_at")),
        manual_resume_id=_opt_str(raw.get("manual_resume_id")),
        low_soc_since_mono=_opt_float(raw.get("low_soc_since_mono")),
        voltage_since_mono=_opt_float(raw.get("voltage_since_mono")),
        recover_since_mono=_opt_float(raw.get("recover_since_mono")),
        last_weak_charger_warn_mono=_opt_float(raw.get("last_weak_charger_warn_mono")),
        updated_mono=_opt_float(raw.get("updated_mono")),
        updated_at=_opt_str(raw.get("updated_at")),
    )


def load_state(state_file: pathlib.Path, logger: logging.Logger | None = None) -> GuardState:
    """Load persisted runtime state; tolerate missing or corrupt files safely."""
    try:
        raw_bytes = state_file.read_bytes()
    except FileNotFoundError:
        return GuardState()
    except OSError as exc:
        if logger:
            logger.warning("ignoring unreadable/corrupt state file %s: %s", state_file, exc)
        return GuardState()
    return _parse_state_bytes(raw_bytes, state_file, logger=logger)


def save_state(state_file: pathlib.Path, state: GuardState, now_mono: float) -> None:
    state.updated_mono = now_mono
    state.updated_at = _utc_now_iso()
    atomic_write_json(state_file, state.to_json_dict())


def _format_telemetry_summary(t: PowerTelemetry) -> str:
    parts: list[str] = []
    parts.append(f"soc={t.capacity}%" if t.capacity is not None else "soc=n/a")
    parts.append(f"v={t.voltage_mv}mV" if t.voltage_mv is not None else "v=n/a")
    parts.append(f"i={t.current_ma:+.1f}mA" if t.current_ma is not None else "i=n/a")
    parts.append(f"status={t.status or 'unknown'}")
    parts.append(f"usb_online={int(t.usb_online)}")
    if t.usb_type:
        parts.append(f"usb_type={t.usb_type}")
    if t.input_current_limit_ma is not None:
        parts.append(f"icl={t.input_current_limit_ma:.0f}mA")
    if t.pd_partner is not None:
        parts.append(f"pd_partner={t.pd_partner}")
    return " ".join(parts)


def _merge_shed_units(existing: list[str], newly_stopped: list[str]) -> list[str]:
    """Merge newly stopped unit names into existing shed_units (deduplicated, preserving order)."""
    merged = list(existing)
    seen = set(merged)
    for unit in newly_stopped:
        if unit not in seen:
            seen.add(unit)
            merged.append(unit)
    return merged


class BrownoutGuard:
    """Stateful brownout-protection evaluator, unit shedder, and recovery manager."""

    def __init__(
        self,
        cfg: GuardConfig,
        *,
        sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
        state_file: pathlib.Path = DEFAULT_STATE_FILE,
        controller: UnitController | None = None,
        clock: Callable[[], float] = time.monotonic,
        dry_run: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        self.cfg = cfg
        self.sysfs_root = sysfs_root
        self.state_file = state_file
        self.controller: UnitController = SystemdController() if controller is None else controller
        self.clock = clock
        self.dry_run = dry_run
        self.logger = _setup_logger() if logger is None else logger
        self._lock_local = threading.local()
        read_ok, initial_bytes = self._read_raw_state_bytes()
        if read_ok and initial_bytes is not None:
            self.state = _parse_state_bytes(initial_bytes, state_file, logger=self.logger)
        else:
            self.state = GuardState()
        self._last_disk_snapshot: bytes | None | object = initial_bytes if read_ok else _DISK_READ_ERROR
        self._last_persisted_shed_units: list[str] = list(self.state.shed_units)
        self._last_persisted_snapshot: tuple[Any, ...] = self.state.snapshot_tuple()
        self._state_dirty: bool = False
        self._logged_batteryless = False
        self._logged_manual_resume_notice = False
        self._last_error_sig: tuple[str, ...] | None = None

    def _get_lock_depth(self) -> int:
        return int(getattr(self._lock_local, "depth", 0))

    @contextlib.contextmanager
    def _state_lock(self) -> Iterator[None]:
        depth = self._get_lock_depth()
        if self.dry_run or depth > 0:
            self._lock_local.depth = depth + 1
            try:
                yield
            finally:
                self._lock_local.depth = depth
            return

        with state_file_lock(self.state_file, logger=self.logger):
            self._lock_local.depth = 1
            try:
                yield
            finally:
                self._lock_local.depth = 0

    def _read_raw_state_bytes(self) -> tuple[bool, bytes | None]:
        """Read raw bytes of state_file.

        Returns:
            (True, bytes)  when state_file exists and was read cleanly
            (True, None)   when state_file does not exist
            (False, None)  when reading failed with another OSError
        """
        try:
            return True, self.state_file.read_bytes()
        except FileNotFoundError:
            return True, None
        except OSError as exc:
            self.logger.warning("unable to read state file %s: %s", self.state_file, exc)
            return False, None

    def _sync_state_from_disk(self) -> None:
        """Reload persisted state only when disk contents genuinely changed externally.

        Comparing raw bytes against `_last_disk_snapshot` retains unsaved in-memory
        state after transient persistence errors (such as ENOSPC) while still
        synchronizing genuine external changes (such as CLI `--resume` or file removal).
        """
        read_ok, cur_bytes = self._read_raw_state_bytes()
        if not read_ok:
            return
        if cur_bytes == self._last_disk_snapshot:
            return

        prev_shed_active = self.state.shed_active
        prev_awaiting = self.state.awaiting_manual_resume
        prev_units = list(self.state.shed_units)
        prev_manual_resume_id = self.state.manual_resume_id
        was_dirty = self._state_dirty
        prev_persisted_units = list(self._last_persisted_shed_units)

        if cur_bytes is None:
            disk_state = GuardState()
        else:
            disk_state = _parse_state_bytes(cur_bytes, self.state_file, logger=self.logger)

        disk_units_before_merge = list(disk_state.shed_units)
        unsaved_units = (
            [u for u in prev_units if u not in prev_persisted_units and u not in disk_units_before_merge]
            if was_dirty
            else []
        )
        manual_resume_requested = (
            disk_state.manual_resume_id is not None
            and disk_state.manual_resume_id != prev_manual_resume_id
        )
        external_cleared = (
            (
                prev_shed_active
                or prev_awaiting
                or bool(prev_persisted_units)
                or bool(unsaved_units)
                or manual_resume_requested
            )
            and not disk_state.shed_active
            and not disk_state.awaiting_manual_resume
            and not disk_units_before_merge
        )

        if cur_bytes is None and not unsaved_units:
            self.state = GuardState()
            self._last_disk_snapshot = None
            self._last_persisted_shed_units = []
            self._last_persisted_snapshot = self.state.snapshot_tuple()
            self._state_dirty = False
            if prev_shed_active or prev_awaiting or prev_units:
                self.logger.info(
                    "state file %s was cleared externally; synchronizing guard state to inactive",
                    self.state_file,
                )
                self._logged_manual_resume_notice = False
            return

        if prev_shed_active and not disk_state.shed_active:
            disk_state.low_soc_since_mono = None
            disk_state.voltage_since_mono = None
            disk_state.recover_since_mono = None
            self._logged_manual_resume_notice = False
            self.logger.info(
                "external state change cleared active shed (awaiting_manual_resume=%s, shed_units=%s); "
                "synchronizing daemon state",
                disk_state.awaiting_manual_resume,
                ",".join(disk_state.shed_units) if disk_state.shed_units else "(none)",
            )
        elif prev_awaiting and not disk_state.awaiting_manual_resume and not disk_state.shed_active:
            disk_state.low_soc_since_mono = None
            disk_state.voltage_since_mono = None
            disk_state.recover_since_mono = None
            self._logged_manual_resume_notice = False
            self.logger.info("external --resume cleared pending manual-resume state; synchronizing daemon state")

        self.state = disk_state
        self._last_disk_snapshot = cur_bytes
        self._last_persisted_shed_units = list(disk_units_before_merge)
        self._last_persisted_snapshot = self.state.snapshot_tuple()
        self._state_dirty = False

        if unsaved_units:
            # Units stopped by this daemon after the last successful disk write were invisible
            # to any external CLI command; reconcile them instead of forgetting them.
            self.state.shed_units = _merge_shed_units(self.state.shed_units, unsaved_units)
            self._state_dirty = True
            if external_cleared:
                if self.dry_run:
                    self.logger.info(
                        "[dry-run] external resume detected; would also resume unsaved shed units [%s]",
                        ", ".join(unsaved_units),
                    )
                else:
                    self.logger.info(
                        "external resume detected; reconciling unsaved shed units [%s] stopped during earlier persistence failure",
                        ", ".join(unsaved_units),
                    )
                    self._resume_shed_units_locked(manual=True)
            else:
                self.logger.info(
                    "preserved unsaved shed units [%s] across external state update; will retry persistence",
                    ", ".join(unsaved_units),
                )

    def _stale_timer_gap(self) -> float:
        return float(
            max(
                self.cfg.poll_interval_seconds * 4,
                self.cfg.sustained_seconds * 2,
                self.cfg.voltage_sustained_seconds * 2,
                self.cfg.recover_seconds * 2,
                300,
            )
        )

    def _normalize_timers_for_clock(self, now: float) -> None:
        """Reset transient condition timers if monotonic clock jumped or state is stale."""
        prev = self.state.updated_mono
        if prev is not None and (now < prev or (now - prev) > self._stale_timer_gap()):
            self.state.low_soc_since_mono = None
            self.state.voltage_since_mono = None
            self.state.recover_since_mono = None
            if self.state.last_weak_charger_warn_mono is not None and now < self.state.last_weak_charger_warn_mono:
                self.state.last_weak_charger_warn_mono = None

    def _persist_state(self, now: float, *, failure_context: str | None = None) -> bool:
        """Persist self.state atomically; retain unsaved in-memory state on OSError for retry."""
        if self.dry_run:
            return True
        self.state.updated_mono = now
        try:
            save_state(self.state_file, self.state, now)
        except OSError as exc:
            self._state_dirty = True
            if failure_context:
                self.logger.error(
                    "failed to persist state file %s %s: %s; retaining in-memory state and will retry on next poll",
                    self.state_file,
                    failure_context,
                    exc,
                )
            else:
                self.logger.warning(
                    "failed to persist state file %s: %s; retaining in-memory state and will retry on next poll",
                    self.state_file,
                    exc,
                )
            return False

        read_ok, written_bytes = self._read_raw_state_bytes()
        if read_ok:
            self._last_disk_snapshot = written_bytes
        else:
            self._last_disk_snapshot = (
                json.dumps(self.state.to_json_dict(), indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
        self._last_persisted_shed_units = list(self.state.shed_units)
        self._last_persisted_snapshot = self.state.snapshot_tuple()
        self._state_dirty = False
        return True

    def _persist_if_changed(self, before_snapshot: tuple[Any, ...], now: float) -> None:
        if self.dry_run:
            return
        cur_snapshot = self.state.snapshot_tuple()
        if self._state_dirty or cur_snapshot != before_snapshot or cur_snapshot != self._last_persisted_snapshot:
            self._persist_state(now)

    def _maybe_warn_weak_charger(self, telemetry: PowerTelemetry, assessment: PowerAssessment, now: float) -> None:
        if not self.cfg.warn_weak_charger:
            return
        if assessment.is_weak_charger:
            last = self.state.last_weak_charger_warn_mono
            if last is None or now < last or (now - last) >= WEAK_CHARGER_WARN_INTERVAL_SECONDS:
                reasons = ", ".join(assessment.weak_charger_reasons)
                self.logger.warning(
                    "weak charger detected (%s): net battery drain while plugged in (%s); "
                    "switch to a USB-PD charger or reduce load — guard will shed [%s] at <=%d%% SOC "
                    "or <=%d mV",
                    reasons,
                    _format_telemetry_summary(telemetry),
                    ", ".join(self.cfg.shed_units),
                    self.cfg.shed_soc,
                    self.cfg.critical_voltage_mv,
                )
                self.state.last_weak_charger_warn_mono = now
        elif assessment.is_charging_or_stable and self.state.last_weak_charger_warn_mono is not None:
            self.state.last_weak_charger_warn_mono = None

    def _shed_reason_for_assessment(self, assessment: PowerAssessment) -> str:
        if assessment.critical_voltage_condition and assessment.low_soc_condition:
            return "critical_voltage+low_soc_drain"
        if assessment.critical_voltage_condition:
            return "critical_voltage"
        if assessment.low_soc_condition:
            return "low_soc_drain"
        return self.state.shed_reason or "shed_active"

    def _perform_shed(
        self,
        reason: str,
        telemetry: PowerTelemetry,
        now: float,
        *,
        already_engaged: bool = False,
        preserve_recover_timer: bool = False,
    ) -> None:
        active_targets: list[str] = []
        for unit in self.cfg.shed_units:
            if self.controller.is_active(unit):
                active_targets.append(unit)

        if already_engaged and not active_targets:
            return

        if self.dry_run:
            if already_engaged:
                self.logger.warning(
                    "[dry-run] brownout protection active (%s; %s); would stop active units: %s",
                    reason,
                    _format_telemetry_summary(telemetry),
                    ", ".join(active_targets),
                )
            else:
                self.logger.warning(
                    "[dry-run] brownout protection triggered (%s; %s); would stop active units: %s",
                    reason,
                    _format_telemetry_summary(telemetry),
                    ", ".join(active_targets) if active_targets else "(none active)",
                )
            return

        stopped_units: list[str] = []
        failed_units: list[str] = []
        for unit in active_targets:
            ok, detail = self.controller.stop(unit)
            if ok:
                stopped_units.append(unit)
                self.logger.warning("shed active unit %s (%s; %s)", unit, reason, _format_telemetry_summary(telemetry))
            else:
                failed_units.append(f"{unit} ({detail})")
                self.logger.error("failed to stop unit %s during brownout shed: %s", unit, detail)

        if not active_targets:
            self.logger.warning(
                "brownout protection triggered (%s; %s), but none of configured SHED_UNITS [%s] were active; "
                "protection engaged and will recheck active units on subsequent polls",
                reason,
                _format_telemetry_summary(telemetry),
                ", ".join(self.cfg.shed_units),
            )
            self.state.shed_active = True
            self.state.awaiting_manual_resume = False
            self.state.shed_units = _merge_shed_units(self.state.shed_units, [])
            self.state.shed_reason = reason
            self.state.shed_at = _utc_now_iso()
            self.state.low_soc_since_mono = None
            self.state.voltage_since_mono = None
            if not preserve_recover_timer:
                self.state.recover_since_mono = None
            self._logged_manual_resume_notice = False
            return

        if not stopped_units:
            self.logger.error(
                "all brownout shed stop attempts failed (%s); will retry on next poll",
                ", ".join(failed_units),
            )
            return

        if failed_units:
            self.logger.error(
                "some units failed to stop during shed (%s); will retry on next poll",
                ", ".join(failed_units),
            )

        self.state.shed_units = _merge_shed_units(self.state.shed_units, stopped_units)
        self.state.shed_active = True
        self.state.awaiting_manual_resume = False
        if not already_engaged or self.state.shed_reason is None:
            self.state.shed_reason = reason
        if not already_engaged or self.state.shed_at is None:
            self.state.shed_at = _utc_now_iso()
        self.state.low_soc_since_mono = None
        self.state.voltage_since_mono = None
        if not preserve_recover_timer:
            self.state.recover_since_mono = None
        self._logged_manual_resume_notice = False

    def resume_shed_units(self, *, manual: bool = False) -> tuple[bool, list[str], list[str], list[str]]:
        """Resume ONLY units recorded in state.shed_units (skipping disabled/masked units).

        Returns (all_ok, resumed_units, skipped_units, failed_units).
        """
        is_outermost = self._get_lock_depth() == 0
        with self._state_lock():
            if is_outermost:
                self._sync_state_from_disk()
            return self._resume_shed_units_locked(manual=manual)

    def _resume_shed_units_locked(self, *, manual: bool = False) -> tuple[bool, list[str], list[str], list[str]]:
        now = self.clock()
        recorded = list(self.state.shed_units)
        resumed: list[str] = []
        skipped: list[str] = []
        failed: list[str] = []

        if not recorded:
            if self.state.shed_active or self.state.awaiting_manual_resume:
                self.logger.info(
                    "%sclearing brownout shed state (no units were stopped)",
                    "[dry-run] " if self.dry_run else "",
                )
                if not self.dry_run:
                    self.state.shed_active = False
                    self.state.awaiting_manual_resume = False
                    self.state.shed_reason = None
                    self.state.low_soc_since_mono = None
                    self.state.voltage_since_mono = None
                    self.state.recover_since_mono = None
                    self.state.resumed_at = _utc_now_iso()
                    if manual:
                        self.state.manual_resume_id = secrets.token_hex(8)
                    self._logged_manual_resume_notice = False
                    if not self._persist_state(now, failure_context="after clearing shed state"):
                        return False, resumed, skipped, failed
            elif manual:
                if self.dry_run:
                    self.logger.info("[dry-run] no shed units recorded on disk; would record manual resume request")
                else:
                    # Persist an explicit manual resume marker even when persisted shed_units is
                    # empty so a running daemon with unsaved in-memory shed state (e.g. after ENOSPC)
                    # observes the external --resume request on its next poll.
                    self.state.shed_active = False
                    self.state.awaiting_manual_resume = False
                    self.state.shed_reason = None
                    self.state.low_soc_since_mono = None
                    self.state.voltage_since_mono = None
                    self.state.recover_since_mono = None
                    self.state.resumed_at = _utc_now_iso()
                    self.state.manual_resume_id = secrets.token_hex(8)
                    self._logged_manual_resume_notice = False
                    if not self._persist_state(now, failure_context="after recording manual resume request"):
                        return False, resumed, skipped, failed
                    self.logger.info("no persisted shed units; recorded manual resume request")
            elif self._state_dirty and not self.dry_run:
                if not self._persist_state(now, failure_context="after resume"):
                    return False, resumed, skipped, failed
            return True, resumed, skipped, failed

        for unit in recorded:
            try:
                validate_unit_name(unit)
            except ConfigError:
                self.logger.warning("skipping invalid unit name in shed state: %r", unit)
                skipped.append(unit)
                continue

            enabled_state = self.controller.is_enabled_state(unit)
            if enabled_state in _SKIP_RESUME_ENABLED_STATES:
                self.logger.info(
                    "skipping resume of %s (unit is %s; respecting administrator change)",
                    unit,
                    enabled_state,
                )
                skipped.append(unit)
                continue

            if self.dry_run:
                self.logger.info("[dry-run] would resume shed unit %s (enabled_state=%s)", unit, enabled_state)
                resumed.append(unit)
                continue

            ok, detail = self.controller.start(unit)
            if ok:
                resumed.append(unit)
                self.logger.info(
                    "resumed shed unit %s (%s)",
                    unit,
                    "manual --resume" if manual else "power recovered",
                )
            else:
                failed.append(unit)
                self.logger.error("failed to resume shed unit %s: %s", unit, detail)

        if self.dry_run:
            return True, resumed, skipped, failed

        if failed:
            # Retain only units that failed to start so automatic recovery retries on
            # subsequent healthy polls (when manual=False) and manual --resume can always
            # recover them, while exiting active shedding so already-resumed units stay up.
            self.state.shed_units = list(failed)
            self.state.shed_active = False
            self.state.awaiting_manual_resume = bool(manual)
            self.state.low_soc_since_mono = None
            self.state.voltage_since_mono = None
            self.state.recover_since_mono = None
            self._logged_manual_resume_notice = False
        else:
            self.state.shed_units = []
            self.state.shed_active = False
            self.state.awaiting_manual_resume = False
            self.state.shed_reason = None
            self.state.low_soc_since_mono = None
            self.state.voltage_since_mono = None
            self.state.recover_since_mono = None
            self.state.resumed_at = _utc_now_iso()
            if manual:
                self.state.manual_resume_id = secrets.token_hex(8)
            self._logged_manual_resume_notice = False

        if not self._persist_state(now, failure_context="after resume"):
            return False, resumed, skipped, failed

        return (len(failed) == 0), resumed, skipped, failed

    def step(self) -> tuple[PowerTelemetry, PowerAssessment | None]:
        """Execute a single telemetry read + state-machine evaluation cycle."""
        with self._state_lock():
            self._sync_state_from_disk()
            now = self.clock()
            self._normalize_timers_for_clock(now)
            before_snapshot = self.state.snapshot_tuple()

            telemetry = read_power_telemetry(self.sysfs_root)
            if not telemetry.battery_present:
                if not self._logged_batteryless:
                    self.logger.info(
                        "no battery present under %s/class/power_supply; brownout guard idling cleanly",
                        self.sysfs_root,
                    )
                    self._logged_batteryless = True
                if self._state_dirty:
                    self._persist_if_changed(before_snapshot, now)
                return telemetry, None

            self._logged_batteryless = False

            if telemetry.errors:
                err_sig = tuple(telemetry.errors)
                if err_sig != self._last_error_sig:
                    self.logger.warning("battery telemetry warning: %s", "; ".join(telemetry.errors))
                    self._last_error_sig = err_sig
            else:
                self._last_error_sig = None

            if telemetry.capacity is None and telemetry.voltage_uv is None:
                self.logger.warning(
                    "battery telemetry unusable (both capacity and voltage_now unavailable); skipping cycle"
                )
                if self._state_dirty:
                    self._persist_if_changed(before_snapshot, now)
                return telemetry, None

            assessment = assess_power(telemetry, self.cfg)
            self._maybe_warn_weak_charger(telemetry, assessment, now)

            if not self.state.shed_active:
                # Track sustained low-SOC drain
                if assessment.low_soc_condition:
                    if self.state.low_soc_since_mono is None:
                        self.state.low_soc_since_mono = now
                else:
                    self.state.low_soc_since_mono = None

                # Track sustained critical voltage sag
                if assessment.critical_voltage_condition:
                    if self.state.voltage_since_mono is None:
                        self.state.voltage_since_mono = now
                else:
                    self.state.voltage_since_mono = None

                low_soc_triggered = (
                    self.state.low_soc_since_mono is not None
                    and (now - self.state.low_soc_since_mono) >= self.cfg.sustained_seconds
                )
                voltage_triggered = (
                    self.state.voltage_since_mono is not None
                    and (now - self.state.voltage_since_mono) >= self.cfg.voltage_sustained_seconds
                )

                if voltage_triggered and low_soc_triggered:
                    self._perform_shed("critical_voltage+low_soc_drain", telemetry, now)
                elif voltage_triggered:
                    self._perform_shed("critical_voltage", telemetry, now)
                elif low_soc_triggered:
                    self._perform_shed("low_soc_drain", telemetry, now)
                elif (
                    self.state.shed_units
                    and not self.state.awaiting_manual_resume
                    and self.cfg.resume_on_recover
                    and assessment.recovery_condition
                ):
                    self.logger.info(
                        "retrying automatic resume of previously failed shed units [%s] (%s)",
                        ", ".join(self.state.shed_units),
                        _format_telemetry_summary(telemetry),
                    )
                    self._resume_shed_units_locked(manual=False)
                    return telemetry, assessment

                self._persist_if_changed(before_snapshot, now)
            else:
                # Already in shed state: reset shed timers and monitor recovery
                self.state.low_soc_since_mono = None
                self.state.voltage_since_mono = None

                if assessment.recovery_condition:
                    if self.state.recover_since_mono is None:
                        self.state.recover_since_mono = now
                    elapsed = now - self.state.recover_since_mono
                    if elapsed >= self.cfg.recover_seconds:
                        if self.cfg.resume_on_recover:
                            self.logger.info(
                                "power recovered for %.0fs (%s); resuming shed units",
                                elapsed,
                                _format_telemetry_summary(telemetry),
                            )
                            self._resume_shed_units_locked(manual=False)
                            return telemetry, assessment
                        if self.dry_run:
                            if not self._logged_manual_resume_notice:
                                self.logger.info(
                                    "[dry-run] power recovered for %.0fs (%s), but RESUME_ON_RECOVER=0; "
                                    "would exit active shed and keep [%s] stopped until manual --resume or reboot",
                                    elapsed,
                                    _format_telemetry_summary(telemetry),
                                    ", ".join(self.state.shed_units),
                                )
                                self._logged_manual_resume_notice = True
                        else:
                            if self.state.shed_units:
                                self.logger.info(
                                    "power recovered for %.0fs (%s), but RESUME_ON_RECOVER=0; "
                                    "exiting active shed and keeping [%s] stopped until manual --resume or reboot",
                                    elapsed,
                                    _format_telemetry_summary(telemetry),
                                    ", ".join(self.state.shed_units),
                                )
                                self.state.shed_active = False
                                self.state.awaiting_manual_resume = True
                                self.state.recover_since_mono = None
                                self.state.low_soc_since_mono = None
                                self.state.voltage_since_mono = None
                            else:
                                self.logger.info(
                                    "power recovered for %.0fs (%s); clearing brownout shed state (no units were stopped)",
                                    elapsed,
                                    _format_telemetry_summary(telemetry),
                                )
                                self.state.shed_active = False
                                self.state.awaiting_manual_resume = False
                                self.state.shed_reason = None
                                self.state.recover_since_mono = None
                                self.state.low_soc_since_mono = None
                                self.state.voltage_since_mono = None
                            self._logged_manual_resume_notice = True
                    else:
                        # Recovery hold still in progress: continue enforcing shed on every poll
                        # without resetting recover_since_mono.
                        self._perform_shed(
                            self._shed_reason_for_assessment(assessment),
                            telemetry,
                            now,
                            already_engaged=True,
                            preserve_recover_timer=True,
                        )
                else:
                    self.state.recover_since_mono = None
                    self._logged_manual_resume_notice = False
                    self._perform_shed(
                        self._shed_reason_for_assessment(assessment),
                        telemetry,
                        now,
                        already_engaged=True,
                    )

                self._persist_if_changed(before_snapshot, now)

            return telemetry, assessment


def build_status_report(
    cfg: GuardConfig,
    *,
    sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
    state_file: pathlib.Path = DEFAULT_STATE_FILE,
    clock: Callable[[], float] = time.monotonic,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Collect a read-only status snapshot (telemetry, assessment, shed state, config)."""
    now = clock()
    telemetry = read_power_telemetry(sysfs_root)
    assessment = assess_power(telemetry, cfg) if telemetry.battery_present else None
    state = load_state(state_file, logger=logger)

    stale_gap = float(
        max(
            cfg.poll_interval_seconds * 4,
            cfg.sustained_seconds * 2,
            cfg.voltage_sustained_seconds * 2,
            cfg.recover_seconds * 2,
            300,
        )
    )
    timers_stale = state.updated_mono is not None and (
        now < state.updated_mono or (now - state.updated_mono) > stale_gap
    )

    def _elapsed(since: float | None) -> float:
        if timers_stale or since is None or now < since:
            return 0.0
        return round(now - since, 1)

    return {
        "battery_present": telemetry.battery_present,
        "telemetry": telemetry.to_dict(),
        "assessment": assessment.to_dict() if assessment is not None else None,
        "state": {
            "state_file": str(state_file),
            "shed_active": state.shed_active,
            "awaiting_manual_resume": state.awaiting_manual_resume,
            "shed_units": list(state.shed_units),
            "shed_reason": state.shed_reason,
            "shed_at": state.shed_at,
            "resumed_at": state.resumed_at,
            "low_soc_elapsed_seconds": _elapsed(state.low_soc_since_mono),
            "voltage_elapsed_seconds": _elapsed(state.voltage_since_mono),
            "recover_elapsed_seconds": _elapsed(state.recover_since_mono),
        },
        "config": cfg.to_dict(),
    }


def format_status_human(report: Mapping[str, Any]) -> str:
    """Format a status report for human-readable terminal display."""
    lines: list[str] = ["Headless-Phone Brownout Guard Status"]
    tel = report["telemetry"]
    st = report["state"]
    cfg = report["config"]
    assess = report["assessment"]

    if not report["battery_present"]:
        lines.append("  Battery      : not present (batteryless device or present=0)")
    else:
        soc = f"{tel['capacity_percent']}%" if tel["capacity_percent"] is not None else "n/a"
        volt = f"{tel['voltage_mv']} mV" if tel["voltage_mv"] is not None else "n/a"
        curr = f"{tel['current_ma']:+.1f} mA" if tel["current_ma"] is not None else "n/a"
        temp = f"{tel['temp_c']:.1f} C" if tel["temp_c"] is not None else "n/a"
        lines.append(
            f"  Battery      : soc={soc} status={tel['status'] or 'unknown'} "
            f"voltage={volt} current={curr} temp={temp}"
        )
        icl = f"{tel['input_current_limit_ma']:.0f} mA" if tel["input_current_limit_ma"] is not None else "n/a"
        lines.append(
            f"  Charger      : usb_online={tel['usb_online']} usb_type={tel['usb_type'] or 'n/a'} "
            f"input_limit={icl} pd_partner={tel['pd_partner'] or 'n/a'}"
        )
        if tel["errors"]:
            lines.append(f"  Warnings     : {'; '.join(tel['errors'])}")
        if assess is not None:
            weak_str = (
                f"YES ({', '.join(assess['weak_charger_reasons'])})"
                if assess["is_weak_charger"]
                else "no"
            )
            lines.append(
                f"  Assessment   : draining={assess['is_draining']} "
                f"charging_or_stable={assess['is_charging_or_stable']} "
                f"weak_charger={weak_str}"
            )

    shed_units_str = ", ".join(st["shed_units"]) if st["shed_units"] else "(none)"
    if st["shed_active"]:
        shed_label = f"ACTIVE ({st['shed_reason']})"
    elif st.get("awaiting_manual_resume"):
        shed_label = "recovered (awaiting manual --resume)"
    elif st["shed_units"]:
        shed_label = "recovered (retrying failed unit resume)"
    else:
        shed_label = "normal"
    lines.append(f"  Guard State  : {shed_label} | shed_units={shed_units_str}")
    if st["shed_at"]:
        lines.append(f"  Last Shed    : {st['shed_at']}")
    if st["resumed_at"]:
        lines.append(f"  Last Resume  : {st['resumed_at']}")

    cfg_src = cfg["config_path"] if cfg["config_loaded"] else f"{cfg['config_path']} (not present; using defaults)"
    lines.append(
        f"  Thresholds   : shed<={cfg['shed_soc']}% ({cfg['sustained_seconds']}s) | "
        f"critical<={cfg['critical_voltage_mv']}mV ({cfg['voltage_sustained_seconds']}s) | "
        f"recover>={cfg['recover_soc']}% & >={cfg['recover_voltage_mv']}mV ({cfg['recover_seconds']}s)"
    )
    lines.append(
        f"  Policy       : poll={cfg['poll_interval_seconds']}s "
        f"discharge_thresh={cfg['discharge_current_ua']}uA "
        f"resume_on_recover={int(cfg['resume_on_recover'])} "
        f"warn_weak_charger={int(cfg['warn_weak_charger'])}"
    )
    lines.append(f"  Shed Targets : {', '.join(cfg['shed_units'])}")
    lines.append(f"  Config File  : {cfg_src}")
    return "\n".join(lines) + "\n"


def run_daemon(
    guard: BrownoutGuard,
    *,
    stop_event: threading.Event | None = None,
    max_iterations: int | None = None,
    install_signals: bool = True,
) -> int:
    """Run the brownout guard polling loop until SIGTERM/SIGINT or max_iterations."""
    ev = threading.Event() if stop_event is None else stop_event
    prev_handlers: dict[int, Any] = {}
    in_sleep = False
    received_sig: int | None = None

    class _WakeSleep(BaseException):
        pass

    if install_signals:
        def _handle_stop(signum: int, _frame: Any) -> None:
            nonlocal received_sig
            received_sig = signum
            if in_sleep:
                raise _WakeSleep()

        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _handle_stop)
                except ValueError:
                    # signal() can only be called from the main thread
                    pass

    guard.logger.info(
        "starting brownout guard daemon (shed<=%d%%/%ds, critical<=%dmV/%ds, recover>=%d%%/%dmV/%ds, "
        "poll=%ds, units=%s%s)",
        guard.cfg.shed_soc,
        guard.cfg.sustained_seconds,
        guard.cfg.critical_voltage_mv,
        guard.cfg.voltage_sustained_seconds,
        guard.cfg.recover_soc,
        guard.cfg.recover_voltage_mv,
        guard.cfg.recover_seconds,
        guard.cfg.poll_interval_seconds,
        ",".join(guard.cfg.shed_units),
        ", dry-run" if guard.dry_run else "",
    )

    iterations = 0
    try:
        while not ev.is_set() and received_sig is None:
            try:
                guard.step()
            except Exception as exc:
                guard.logger.error("unexpected error during evaluation cycle: %s", exc)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if ev.is_set() or received_sig is not None:
                break
            try:
                in_sleep = True
                if received_sig is not None:
                    break
                if ev.wait(timeout=guard.cfg.poll_interval_seconds):
                    break
            except _WakeSleep:
                break
            finally:
                in_sleep = False
    finally:
        for sig, handler in prev_handlers.items():
            try:
                signal.signal(sig, handler)
            except ValueError:
                pass
    if received_sig is not None:
        guard.logger.info("received signal %d; shutting down cleanly", received_sig)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Low-battery and weak-charger brownout protection guard for headless-phone. "
            "Precedence: CLI flags > environment variables > config file > built-in defaults."
        )
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit 0")
    mode.add_argument("--status", action="store_true", help="Show current telemetry, weak-charger state, shed state, and config")
    mode.add_argument("--resume", action="store_true", help="Manually resume recorded shed units and clear shed state")

    parser.add_argument("--json", action="store_true", help="Emit JSON output (use with --status)")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate and log actions without calling systemctl stop/start or modifying state")

    parser.add_argument(
        "--config",
        type=pathlib.Path,
        default=None,
        help=f"Path to KEY=VALUE config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--sysfs-root",
        type=pathlib.Path,
        default=None,
        help=f"Sysfs root directory (default: HEADLESS_SYSFS_ROOT or {DEFAULT_SYSFS_ROOT})",
    )
    parser.add_argument(
        "--state-file",
        type=pathlib.Path,
        default=None,
        help=f"Runtime shed state JSON path (default: {DEFAULT_STATE_FILE})",
    )

    # Config overrides
    parser.add_argument("--shed-soc", type=int, default=None, help="Low-SOC shed threshold percentage (5..95, default: 15)")
    parser.add_argument("--recover-soc", type=int, default=None, help="SOC recovery threshold percentage (>SHED_SOC..100, default: 25)")
    parser.add_argument("--critical-voltage-mv", type=int, default=None, help="Critical battery voltage shed threshold in mV (3000..4200, default: 3450)")
    parser.add_argument("--recover-voltage-mv", type=int, default=None, help="Battery voltage recovery threshold in mV (>CRITICAL_VOLTAGE_MV, default: 3650)")
    parser.add_argument("--sustained-seconds", type=int, default=None, help="Sustained low-SOC drain duration before shedding (default: 60)")
    parser.add_argument("--voltage-sustained-seconds", type=int, default=None, help="Sustained critical voltage sag duration before shedding (default: 15)")
    parser.add_argument("--recover-seconds", type=int, default=None, help="Sustained recovery duration before resuming shed units (default: 30)")
    parser.add_argument("--poll-interval-seconds", type=int, default=None, help="Daemon poll loop interval in seconds (default: 15)")
    parser.add_argument("--shed-units", type=str, default=None, help="Space/comma-separated systemd unit names to shed when active")
    parser.add_argument("--resume-on-recover", type=str, default=None, help="Auto-resume shed units on power recovery (0 or 1, default: 1)")
    parser.add_argument("--warn-weak-charger", type=str, default=None, help="Rate-limited journal warning on weak charger drain (0 or 1, default: 1)")
    parser.add_argument("--discharge-current-ua", type=int, default=None, help="Net discharge current threshold in uA (default: 50000)")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    controller: UnitController | None = None,
    clock: Callable[[], float] = time.monotonic,
    logger: logging.Logger | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.json and not args.status:
        parser.error("--json requires --status")

    log = _setup_logger() if logger is None else logger
    env_map = os.environ if env is None else env

    sysfs_root = args.sysfs_root
    if sysfs_root is None:
        env_sysfs = env_map.get("HEADLESS_SYSFS_ROOT")
        sysfs_root = pathlib.Path(env_sysfs) if env_sysfs else DEFAULT_SYSFS_ROOT

    state_file = DEFAULT_STATE_FILE if args.state_file is None else args.state_file

    cli_overrides: dict[str, Any] = {
        "SHED_SOC": args.shed_soc,
        "RECOVER_SOC": args.recover_soc,
        "CRITICAL_VOLTAGE_MV": args.critical_voltage_mv,
        "RECOVER_VOLTAGE_MV": args.recover_voltage_mv,
        "SUSTAINED_SECONDS": args.sustained_seconds,
        "VOLTAGE_SUSTAINED_SECONDS": args.voltage_sustained_seconds,
        "RECOVER_SECONDS": args.recover_seconds,
        "POLL_INTERVAL_SECONDS": args.poll_interval_seconds,
        "SHED_UNITS": args.shed_units,
        "RESUME_ON_RECOVER": args.resume_on_recover,
        "WARN_WEAK_CHARGER": args.warn_weak_charger,
        "DISCHARGE_CURRENT_UA": args.discharge_current_ua,
    }

    try:
        cfg = load_config(
            args.config,
            require_config_file=args.config is not None,
            env=env_map,
            cli_overrides=cli_overrides,
        )
    except ConfigError as exc:
        log.error("invalid configuration: %s", exc)
        return 2

    if args.status:
        report = build_status_report(
            cfg,
            sysfs_root=sysfs_root,
            state_file=state_file,
            clock=clock,
            logger=log,
        )
        if args.json:
            sys.stdout.write(json.dumps(report, indent=2) + "\n")
        else:
            sys.stdout.write(format_status_human(report))
        return 0

    guard = BrownoutGuard(
        cfg,
        sysfs_root=sysfs_root,
        state_file=state_file,
        controller=controller,
        clock=clock,
        dry_run=args.dry_run,
        logger=log,
    )

    if args.resume:
        ok, _resumed, _skipped, _failed = guard.resume_shed_units(manual=True)
        return 0 if ok else 1

    if args.once:
        guard.step()
        return 0

    return run_daemon(guard)


if __name__ == "__main__":
    raise SystemExit(main())
