#!/usr/bin/env python3
"""Hardware companion for upstream Kismet on headless-phone.

Bridges upstream Kismet's local status (read-only `.kismet` SQLite log by
default, or optional local REST API) to native headless-phone peripherals across
Sony Xperia 1 IV (`pdx223`) and Pixel 6 Pro (`raven`):

  - Top-bezel RGB notification LED (`flashlight rgb`, e.g. `pdx223` `rgb:status`)
  - Physical hardware buttons (`hw-buttons --json watch`, all 5 Sony buttons or
    3 Pixel buttons)
  - Attachable retro terminal TUI (`--tui`) over SSH or USB serial (`/dev/ttyACM0`)
  - Auto-detected direct display renderer (`/dev/fb0` or DRM KMS `/dev/dri/card*`),
    gracefully skipping headless render-only nodes (`/dev/dri/renderD128`)

Strictly read-only against Kismet — never transmits frames, modifies capture
sources, or writes to Kismet databases.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import ctypes
import dataclasses
import errno
import glob
import json
import mmap
import os
import pathlib
import select
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
from typing import Any

try:
    import fcntl
    import grp
    import pwd
except ImportError:  # Non-POSIX hosts running unit tests
    fcntl = None  # type: ignore[assignment]
    grp = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

DEFAULT_KISMET_URL = "http://127.0.0.1:2501"
DEFAULT_LOG_DIR = pathlib.Path("/var/lib/headless-kismet/logs")
DEFAULT_API_KEY_FILE = pathlib.Path("/etc/headless-kismet/api.key")
DEFAULT_DEVICE_CONF = pathlib.Path("/etc/headless-phone/device.conf")
DEFAULT_POWER_SUPPLY_ROOT = pathlib.Path("/sys/class/power_supply")
DEFAULT_THERMAL_ROOT = pathlib.Path("/sys/class/thermal")
DEFAULT_LEDS_SYSFS = pathlib.Path("/sys/class/leds")

MAX_HTTP_BYTES = 8 * 1024 * 1024  # 8 MiB response cap
DEFAULT_STALE_AFTER_S = 120.0

# Standard Linux fbdev ioctls & visual constants
FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602
FB_VISUAL_TRUECOLOR = 2

# Standard Linux DRM KMS ioctls (identical on arm64 and x86_64)
DRM_IOCTL_MODE_GETRESOURCES = 0xC04064A0
DRM_IOCTL_MODE_SETCRTC = 0xC06864A2
DRM_IOCTL_MODE_GETENCODER = 0xC01464A6
DRM_IOCTL_MODE_GETCONNECTOR = 0xC05064A7
DRM_IOCTL_MODE_ADDFB = 0xC01C64AE
DRM_IOCTL_MODE_RMFB = 0xC00464AF
DRM_IOCTL_MODE_CREATE_DUMB = 0xC02064B2
DRM_IOCTL_MODE_MAP_DUMB = 0xC01064B3
DRM_IOCTL_MODE_DESTROY_DUMB = 0xC00464B4
DRM_MODE_CONNECTED = 1
DRM_MODE_MODEINFO_SIZE = 68
DRM_ENUM_MAX_RETRIES = 4


@dataclasses.dataclass
class KismetSnapshot:
    online: bool = False
    stale: bool = False
    source_backend: str = "none"  # "api", "sqlite", or "none"
    total_devices: int = 0
    wifi_devices: int = 0
    ble_devices: int = 0
    sdr_devices: int = 0
    other_devices: int = 0
    alert_count: int = 0
    active_sources: list[str] = dataclasses.field(default_factory=list)
    recent_devices: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    last_alert: str = ""
    last_alert_key: str = ""
    updated_at: float = 0.0
    error: str = ""


@dataclasses.dataclass
class DeviceTelemetry:
    codename: str = "generic"
    name: str = "headless-phone"
    battery_pct: int | None = None
    battery_status: str = ""
    temp_c: float | None = None


@dataclasses.dataclass
class PetMood:
    state: str
    face: str
    quip: str
    led_rgb: tuple[int, int, int]
    led_brightness: int


def _read_sysfs_text(path: pathlib.Path) -> str | None:
    """Read sysfs via read_bytes() to avoid Python 3.13 -ENODATA TextIOWrapper TypeError."""
    try:
        val = path.read_bytes().decode("utf-8", errors="replace").strip()
    except (OSError, TypeError, ValueError):
        return None
    return val if val else None


def _read_sysfs_int(path: pathlib.Path) -> int | None:
    raw = _read_sysfs_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def read_device_telemetry(
    *,
    device_conf: pathlib.Path = DEFAULT_DEVICE_CONF,
    power_root: pathlib.Path = DEFAULT_POWER_SUPPLY_ROOT,
    thermal_root: pathlib.Path = DEFAULT_THERMAL_ROOT,
) -> DeviceTelemetry:
    """Read portable device metadata, battery capacity, and peak SoC temperature."""
    tel = DeviceTelemetry(name=socket.gethostname() or "headless-phone")
    if device_conf.is_file():
        text = _read_sysfs_text(device_conf) or ""
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k == "DEVICE_CODENAME" and v:
                tel.codename = v
            elif k == "DEVICE_NAME" and v:
                tel.name = v

    if power_root.is_dir():
        for entry in sorted(power_root.iterdir()):
            ptype = (_read_sysfs_text(entry / "type") or "").lower()
            if ptype != "battery":
                continue
            cap = _read_sysfs_int(entry / "capacity")
            if cap is not None and 0 <= cap <= 100:
                tel.battery_pct = cap
                tel.battery_status = _read_sysfs_text(entry / "status") or ""
                break

    if thermal_root.is_dir():
        peak: float | None = None
        for tz in sorted(thermal_root.glob("thermal_zone*")):
            raw_t = _read_sysfs_int(tz / "temp")
            if raw_t is None:
                continue
            c = raw_t / 1000.0 if abs(raw_t) > 200 else float(raw_t)
            if -40.0 <= c <= 150.0:
                if peak is None or c > peak:
                    peak = c
        if peak is not None:
            tel.temp_c = round(peak, 1)

    return tel


def classify_phy(phyname: str) -> str:
    """Bucket Kismet phyname into wifi / ble / sdr / other."""
    p = (phyname or "").strip().lower()
    if "802.11" in p or "wifi" in p or "dot11" in p:
        return "wifi"
    if "blue" in p or "btle" in p or "ble" in p:
        return "ble"
    if "rtl" in p or "adsb" in p or "uav" in p or "zwave" in p or "802.15.4" in p or "sdr" in p:
        return "sdr"
    return "other"


def sanitize_display_text(text: str, max_len: int = 48) -> str:
    """Strip control characters/ANSI escapes before printing to TUI or pixel displays."""
    cleaned = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in str(text))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 1)] + "~"
    return cleaned


def load_api_key(api_key: str | None, api_key_file: pathlib.Path | None) -> str | None:
    """Read an optional Kismet API key without following symlinks."""
    if api_key and api_key.strip():
        return api_key.strip()
    if not api_key_file:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(api_key_file), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
            return None
        # When running as root, refuse to load credentials owned by non-root accounts.
        if hasattr(os, "geteuid") and os.geteuid() == 0 and st.st_uid != 0:
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            fd = -1
            key = fh.read(4096).strip()
            return key if key else None
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects so API credentials are never forwarded cross-origin."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused ({msg})", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _http_get_json(
    url: str,
    *,
    api_key: str | None = None,
    timeout: float = 2.0,
    max_bytes: int = MAX_HTTP_BYTES,
) -> Any:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Cookie"] = f"KISMET={api_key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"HTTP response exceeded {max_bytes} byte limit")
        return json.loads(data.decode("utf-8", errors="replace"))


def _alert_sort_key(alert: dict[str, Any]) -> tuple[int, int, str]:
    ts = alert.get("kismet.alert.timestamp")
    ts_sec = _safe_int(alert.get("kismet.alert.timestamp_sec"), 0)
    ts_usec = _safe_int(alert.get("kismet.alert.timestamp_usec"), 0)
    if ts_sec == 0 and isinstance(ts, (int, float)):
        ts_sec = int(ts)
        ts_usec = int(round((float(ts) - ts_sec) * 1_000_000))
    hdr = sanitize_display_text(str(alert.get("kismet.alert.header") or ""), 32)
    return (ts_sec, ts_usec, hdr)


def poll_kismet_api(
    base_url: str = DEFAULT_KISMET_URL,
    *,
    api_key: str | None = None,
    timeout: float = 2.0,
) -> KismetSnapshot | None:
    """Poll Kismet's local REST API. Returns None if unreachable or unauthorized."""
    base = base_url.rstrip("/")
    try:
        status = _http_get_json(f"{base}/system/status.json", api_key=api_key, timeout=timeout)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return None
    if not isinstance(status, dict):
        return None

    snap = KismetSnapshot(online=True, source_backend="api", updated_at=time.time())
    snap.total_devices = _safe_int(status.get("kismet.system.devices.count"), 0)

    try:
        sources = _http_get_json(f"{base}/datasource/all_sources.json", api_key=api_key, timeout=timeout)
        if isinstance(sources, list):
            for src in sources:
                if not isinstance(src, dict):
                    continue
                if src.get("kismet.datasource.running", True):
                    drv = src.get("kismet.datasource.type_driver")
                    drv_type = drv.get("kismet.datasource.driver.type") if isinstance(drv, dict) else None
                    label = (
                        src.get("kismet.datasource.name")
                        or src.get("kismet.datasource.interface")
                        or drv_type
                        or "source"
                    )
                    snap.active_sources.append(sanitize_display_text(str(label), 24))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        pass

    try:
        devices = _http_get_json(f"{base}/devices/last-time/-3600/devices.json", api_key=api_key, timeout=timeout)
        if isinstance(devices, list):
            counts = {"wifi": 0, "ble": 0, "sdr": 0, "other": 0}
            recent: list[dict[str, Any]] = []
            for dev in devices:
                if not isinstance(dev, dict):
                    continue
                phy = str(dev.get("kismet.device.base.phyname", ""))
                bucket = classify_phy(phy)
                counts[bucket] += 1
                sig_obj = dev.get("kismet.device.base.signal")
                sig = None
                if isinstance(sig_obj, dict):
                    raw_sig = sig_obj.get("kismet.common.signal.last_signal")
                    if isinstance(raw_sig, (int, float)) and not isinstance(raw_sig, bool):
                        sig = int(raw_sig)
                recent.append(
                    {
                        "mac": sanitize_display_text(str(dev.get("kismet.device.base.macaddr", "")), 20),
                        "phy": bucket,
                        "manuf": sanitize_display_text(str(dev.get("kismet.device.base.manuf", "")), 20),
                        "name": sanitize_display_text(
                            str(dev.get("kismet.device.base.commonname") or dev.get("kismet.device.base.name") or ""),
                            24,
                        ),
                        "signal": sig,
                        "last_time": _safe_int(dev.get("kismet.device.base.last_time"), 0),
                    }
                )
            snap.wifi_devices = counts["wifi"]
            snap.ble_devices = counts["ble"]
            snap.sdr_devices = counts["sdr"]
            snap.other_devices = counts["other"]
            if snap.total_devices == 0:
                snap.total_devices = sum(counts.values())
            recent.sort(key=lambda d: _safe_int(d.get("last_time"), 0), reverse=True)
            snap.recent_devices = recent[:8]
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        pass

    try:
        alerts = _http_get_json(f"{base}/alerts/all_alerts.json", api_key=api_key, timeout=timeout)
        if isinstance(alerts, list):
            valid_alerts = [a for a in alerts if isinstance(a, dict)]
            snap.alert_count = len(valid_alerts)
            if valid_alerts:
                latest = max(valid_alerts, key=_alert_sort_key)
                ts_sec, ts_usec, hdr = _alert_sort_key(latest)
                devmac = sanitize_display_text(str(latest.get("kismet.alert.transmitter_mac") or ""), 20)
                snap.last_alert = hdr
                snap.last_alert_key = f"{ts_sec}:{ts_usec}:{hdr}:{devmac}"
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        pass

    return snap


def find_latest_kismet_db(log_dir: pathlib.Path) -> pathlib.Path | None:
    """Locate the newest non-symlink `.kismet` database inside `log_dir`."""
    try:
        if not log_dir.is_dir() or log_dir.is_symlink():
            return None
        resolved_root = log_dir.resolve()
    except OSError:
        return None

    newest_path: pathlib.Path | None = None
    newest_mtime = -1.0
    try:
        entries = list(log_dir.glob("*.kismet"))
    except OSError:
        return None

    for p in entries:
        try:
            if p.is_symlink():
                continue
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode):
                continue
            if p.resolve().parent != resolved_root:
                continue
            if st.st_mtime > newest_mtime:
                newest_mtime = st.st_mtime
                newest_path = p
        except OSError:
            continue
    return newest_path


def build_readonly_sqlite_uri(db_path: pathlib.Path) -> str:
    """Percent-encode a SQLite path via Path.as_uri() before appending `?mode=ro`."""
    return db_path.resolve().as_uri() + "?mode=ro"


def poll_kismet_sqlite(
    log_dir: pathlib.Path = DEFAULT_LOG_DIR,
    *,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
    now: float | None = None,
) -> KismetSnapshot | None:
    """Read live device & WIDS alert summaries from the latest `.kismet` DB (read-only)."""
    db_path = find_latest_kismet_db(log_dir)
    if db_path is None:
        return None
    try:
        st = os.lstat(db_path)
        if not stat.S_ISREG(st.st_mode):
            return None
        mtime = st.st_mtime
    except OSError:
        return None

    uri = build_readonly_sqlite_uri(db_path)
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
    except sqlite3.Error:
        return None

    cur_time = time.time() if now is None else now
    is_stale = stale_after_s > 0 and (cur_time - mtime) > stale_after_s
    snap = KismetSnapshot(
        online=not is_stale,
        stale=is_stale,
        source_backend="sqlite",
        updated_at=mtime,
    )
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA busy_timeout = 1000")
        tables = {
            row[0]
            for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "devices" in tables:
            counts = {"wifi": 0, "ble": 0, "sdr": 0, "other": 0}
            for phyname, cnt in cur.execute("SELECT phyname, COUNT(*) FROM devices GROUP BY phyname"):
                counts[classify_phy(str(phyname or ""))] += _safe_int(cnt, 0)
            snap.wifi_devices = counts["wifi"]
            snap.ble_devices = counts["ble"]
            snap.sdr_devices = counts["sdr"]
            snap.other_devices = counts["other"]
            snap.total_devices = sum(counts.values())

            rows = cur.execute(
                "SELECT devmac, phyname, type, strongest_signal, last_time, device "
                "FROM devices ORDER BY last_time DESC LIMIT 8"
            ).fetchall()
            for devmac, phyname, devtype, sig, last_time, blob in rows:
                manuf = ""
                common_name = ""
                if blob:
                    try:
                        decoded = json.loads(
                            blob.decode("utf-8", errors="replace") if isinstance(blob, bytes) else str(blob)
                        )
                        if isinstance(decoded, dict):
                            manuf = str(decoded.get("kismet.device.base.manuf", ""))
                            common_name = str(
                                decoded.get("kismet.device.base.commonname")
                                or decoded.get("kismet.device.base.name")
                                or ""
                            )
                    except (ValueError, TypeError):
                        pass
                snap.recent_devices.append(
                    {
                        "mac": sanitize_display_text(str(devmac or ""), 20),
                        "phy": classify_phy(str(phyname or "")),
                        "manuf": sanitize_display_text(manuf or str(devtype or ""), 20),
                        "name": sanitize_display_text(common_name, 24),
                        "signal": sig if isinstance(sig, int) else None,
                        "last_time": _safe_int(last_time, 0),
                    }
                )

        if "alerts" in tables:
            row = cur.execute("SELECT COUNT(*) FROM alerts").fetchone()
            snap.alert_count = _safe_int(row[0] if row else 0, 0)
            last_row = cur.execute(
                "SELECT ts_sec, ts_usec, header, devmac FROM alerts ORDER BY ts_sec DESC, ts_usec DESC LIMIT 1"
            ).fetchone()
            if last_row:
                ts_sec = _safe_int(last_row[0], 0)
                ts_usec = _safe_int(last_row[1], 0)
                hdr = sanitize_display_text(str(last_row[2] or ""), 32)
                dmac = sanitize_display_text(str(last_row[3] or ""), 20)
                snap.last_alert = hdr
                snap.last_alert_key = f"{ts_sec}:{ts_usec}:{hdr}:{dmac}"

        if "datasources" in tables:
            for name, iface, typestr in cur.execute(
                "SELECT name, interface, typestring FROM datasources"
            ).fetchall():
                label = name or iface or typestr or "source"
                snap.active_sources.append(sanitize_display_text(str(label), 24))
    except sqlite3.Error as exc:
        snap.error = str(exc)
        snap.online = False
        snap.stale = True
    finally:
        conn.close()
    return snap


def _resolve_unprivileged_credentials(sqlite_user: str) -> tuple[int, int, list[int]]:
    """Resolve (uid, gid, extra_groups) for an unprivileged SQLite reader child."""
    if pwd is None:
        raise RuntimeError("pwd module unavailable")
    pw = pwd.getpwnam(sqlite_user)
    if pw.pw_uid == 0 or pw.pw_gid == 0:
        raise ValueError("sqlite_user must not have UID 0 or primary GID 0")
    primary_gid = pw.pw_gid
    extra_gids: list[int] = []
    if grp is not None:
        try:
            kgrp = grp.getgrnam("kismet")
            if kgrp.gr_gid != 0 and (sqlite_user in kgrp.gr_mem or kgrp.gr_gid == primary_gid):
                if kgrp.gr_gid != primary_gid:
                    extra_gids.append(kgrp.gr_gid)
        except KeyError:
            pass
    return pw.pw_uid, primary_gid, extra_gids


def poll_kismet_sqlite_isolated(
    log_dir: pathlib.Path = DEFAULT_LOG_DIR,
    *,
    sqlite_user: str | None = None,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
) -> KismetSnapshot | None:
    """When running as root with `--sqlite-user`, parse SQLite in an unprivileged child."""
    if sqlite_user and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            uid, gid, extra_gids = _resolve_unprivileged_credentials(sqlite_user)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(pathlib.Path(__file__).resolve()),
                    "--sqlite-dump-json",
                    "--log-dir",
                    str(log_dir),
                    "--stale-after",
                    str(stale_after_s),
                ],
                user=uid,
                group=gid,
                extra_groups=extra_gids,
                capture_output=True,
                text=True,
                timeout=4.0,
                check=False,
            )
        except (KeyError, ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        return KismetSnapshot(
            online=bool(data.get("online", False)),
            stale=bool(data.get("stale", False)),
            source_backend=str(data.get("source_backend", "sqlite")),
            total_devices=_safe_int(data.get("total_devices"), 0),
            wifi_devices=_safe_int(data.get("wifi_devices"), 0),
            ble_devices=_safe_int(data.get("ble_devices"), 0),
            sdr_devices=_safe_int(data.get("sdr_devices"), 0),
            other_devices=_safe_int(data.get("other_devices"), 0),
            alert_count=_safe_int(data.get("alert_count"), 0),
            active_sources=list(data.get("active_sources") or []),
            recent_devices=list(data.get("recent_devices") or []),
            last_alert=str(data.get("last_alert") or ""),
            last_alert_key=str(data.get("last_alert_key") or ""),
            updated_at=float(data.get("updated_at") or 0.0),
            error=str(data.get("error") or ""),
        )
    return poll_kismet_sqlite(log_dir=log_dir, stale_after_s=stale_after_s)


def collect_snapshot(
    *,
    kismet_url: str = DEFAULT_KISMET_URL,
    api_key: str | None = None,
    log_dir: pathlib.Path = DEFAULT_LOG_DIR,
    sqlite_user: str | None = None,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
) -> KismetSnapshot:
    if api_key:
        snap = poll_kismet_api(kismet_url, api_key=api_key)
        if snap is not None:
            return snap
    snap = poll_kismet_sqlite_isolated(log_dir=log_dir, sqlite_user=sqlite_user, stale_after_s=stale_after_s)
    if snap is not None:
        return snap
    return KismetSnapshot(online=False, source_backend="none", updated_at=time.time())


def evaluate_mood(
    snap: KismetSnapshot,
    telemetry: DeviceTelemetry,
    *,
    new_devices: int = 0,
    new_alert: bool = False,
) -> PetMood:
    """Compute glanceable status face, quip, and RGB LED color from telemetry."""
    if not snap.online:
        if snap.stale:
            return PetMood(
                state="STALE",
                face="(-_-)",
                quip="Log stale (Kismet idle/stopped)",
                led_rgb=(50, 35, 0),
                led_brightness=10,
            )
        return PetMood(
            state="OFFLINE",
            face="(-_-)",
            quip="Waiting for Kismet...",
            led_rgb=(40, 30, 0),
            led_brightness=10,
        )
    if new_alert:
        detail = snap.last_alert or "WIDS event"
        return PetMood(
            state="ALERT",
            face="(!_!)",
            quip=f"WIDS alert: {detail}",
            led_rgb=(255, 24, 16),
            led_brightness=60,
        )
    if telemetry.temp_c is not None and telemetry.temp_c >= 65.0:
        return PetMood(
            state="WARM",
            face="(x_x;)",
            quip=f"Running warm ({telemetry.temp_c:.0f}C)",
            led_rgb=(255, 110, 0),
            led_brightness=30,
        )
    if (
        telemetry.battery_pct is not None
        and telemetry.battery_pct < 20
        and telemetry.battery_status.lower() == "discharging"
    ):
        return PetMood(
            state="SLEEPY",
            face="(u_u)zZ",
            quip=f"Low battery ({telemetry.battery_pct}%)",
            led_rgb=(180, 90, 0),
            led_brightness=15,
        )
    if new_devices > 0:
        plural = "device" if new_devices == 1 else "devices"
        return PetMood(
            state="SPOTTED",
            face="(^v^)!",
            quip=f"Spotted +{new_devices} new {plural}!",
            led_rgb=(0, 220, 255),
            led_brightness=45,
        )
    if snap.total_devices > 0:
        return PetMood(
            state="LIVELY",
            face="(o_o)",
            quip=f"Observing {snap.total_devices} MACs",
            led_rgb=(0, 140, 90),
            led_brightness=15,
        )
    return PetMood(
        state="LISTENING",
        face="(O_O)",
        quip="Listening...",
        led_rgb=(20, 40, 160),
        led_brightness=15,
    )


class RgbLedController:
    """Auto-detected multicolor RGB status LED controller (via `flashlight rgb`)."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        leds_sysfs: pathlib.Path = DEFAULT_LEDS_SYSFS,
        flashlight_bin: str | None = None,
    ) -> None:
        self.quiet = not enabled
        self._flashlight = flashlight_bin if flashlight_bin is not None else shutil.which("flashlight")
        self.led_dir = self._find_rgb_led(leds_sysfs) if enabled else None
        self.available = self.led_dir is not None and bool(self._flashlight)
        self._last_cmd: tuple[int, int, int, int] | None = None

    @staticmethod
    def _find_rgb_led(leds_sysfs: pathlib.Path) -> pathlib.Path | None:
        if not leds_sysfs.is_dir():
            return None
        preferred = leds_sysfs / "rgb:status"
        if preferred.is_dir() and (preferred / "multi_index").is_file():
            return preferred
        for entry in sorted(leds_sysfs.iterdir()):
            if entry.is_dir() and (entry / "multi_index").is_file():
                return entry
        return None

    def set_color(self, r: int, g: int, b: int, brightness: int = 20) -> bool:
        if not self.available or self.quiet or not self._flashlight:
            return False
        key = (r, g, b, brightness)
        if key == self._last_cmd:
            return True
        try:
            proc = subprocess.run(
                [
                    self._flashlight,
                    "rgb",
                    "set",
                    f"{r},{g},{b}",
                    "--brightness",
                    str(max(0, min(100, int(brightness)))),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                self._last_cmd = key
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        return False

    def off(self) -> None:
        if not self.available or not self._flashlight:
            return
        self._last_cmd = None
        try:
            subprocess.run(
                [self._flashlight, "rgb", "off"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def toggle_quiet(self) -> bool:
        self.quiet = not self.quiet
        if self.quiet:
            self.off()
        return self.quiet


# Compact 5x7 monochrome bitmap font for printable ASCII (zero external libs).
_FONT_5X7: dict[str, tuple[int, ...]] = {
    " ": (0, 0, 0, 0, 0, 0, 0),
    "!": (4, 4, 4, 4, 4, 0, 4),
    '"': (10, 10, 0, 0, 0, 0, 0),
    "#": (10, 31, 10, 10, 31, 10, 0),
    "%": (25, 26, 4, 4, 11, 19, 0),
    "&": (12, 18, 20, 8, 21, 18, 13),
    "'": (4, 4, 0, 0, 0, 0, 0),
    "(": (2, 4, 8, 8, 8, 4, 2),
    ")": (8, 4, 2, 2, 2, 4, 8),
    "*": (0, 4, 21, 14, 21, 4, 0),
    "+": (0, 4, 4, 31, 4, 4, 0),
    ",": (0, 0, 0, 0, 4, 4, 8),
    "-": (0, 0, 0, 31, 0, 0, 0),
    ".": (0, 0, 0, 0, 0, 12, 12),
    "/": (1, 2, 2, 4, 8, 8, 16),
    "0": (14, 17, 19, 21, 25, 17, 14),
    "1": (4, 12, 4, 4, 4, 4, 14),
    "2": (14, 17, 1, 2, 4, 8, 31),
    "3": (30, 1, 1, 14, 1, 1, 30),
    "4": (2, 6, 10, 18, 31, 2, 2),
    "5": (31, 16, 30, 1, 1, 17, 14),
    "6": (6, 8, 16, 30, 17, 17, 14),
    "7": (31, 1, 2, 4, 8, 8, 8),
    "8": (14, 17, 17, 14, 17, 17, 14),
    "9": (14, 17, 17, 15, 1, 2, 12),
    ":": (0, 12, 12, 0, 12, 12, 0),
    ";": (0, 4, 0, 0, 4, 4, 8),
    "<": (2, 4, 8, 16, 8, 4, 2),
    "=": (0, 0, 31, 0, 31, 0, 0),
    ">": (8, 4, 2, 1, 2, 4, 8),
    "?": (14, 17, 1, 2, 4, 0, 4),
    "@": (14, 17, 23, 21, 23, 16, 14),
    "A": (14, 17, 17, 31, 17, 17, 17),
    "B": (30, 17, 17, 30, 17, 17, 30),
    "C": (14, 17, 16, 16, 16, 17, 14),
    "D": (28, 18, 17, 17, 17, 18, 28),
    "E": (31, 16, 16, 30, 16, 16, 31),
    "F": (31, 16, 16, 30, 16, 16, 16),
    "G": (14, 17, 16, 23, 17, 17, 15),
    "H": (17, 17, 17, 31, 17, 17, 17),
    "I": (14, 4, 4, 4, 4, 4, 14),
    "J": (7, 2, 2, 2, 2, 18, 12),
    "K": (17, 18, 20, 24, 20, 18, 17),
    "L": (16, 16, 16, 16, 16, 16, 31),
    "M": (17, 27, 21, 21, 17, 17, 17),
    "N": (17, 25, 21, 19, 17, 17, 17),
    "O": (14, 17, 17, 17, 17, 17, 14),
    "P": (30, 17, 17, 30, 16, 16, 16),
    "Q": (14, 17, 17, 17, 21, 18, 13),
    "R": (30, 17, 17, 30, 20, 18, 17),
    "S": (15, 16, 16, 14, 1, 1, 30),
    "T": (31, 4, 4, 4, 4, 4, 4),
    "U": (17, 17, 17, 17, 17, 17, 14),
    "V": (17, 17, 17, 17, 17, 10, 4),
    "W": (17, 17, 17, 21, 21, 27, 17),
    "X": (17, 17, 10, 4, 10, 17, 17),
    "Y": (17, 17, 10, 4, 4, 4, 4),
    "Z": (31, 1, 2, 4, 8, 16, 31),
    "[": (14, 8, 8, 8, 8, 8, 14),
    "]": (14, 2, 2, 2, 2, 2, 14),
    "^": (4, 10, 17, 0, 0, 0, 0),
    "_": (0, 0, 0, 0, 0, 0, 31),
    "|": (4, 4, 4, 4, 4, 4, 4),
    "~": (0, 8, 21, 2, 0, 0, 0),
}


class PixelCanvas:
    """Minimal 1-bit monochrome pixel canvas (0 = background, 1 = ink)."""

    def __init__(self, width: int, height: int) -> None:
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.pixels = bytearray(self.width * self.height)

    def set_px(self, x: int, y: int, val: int = 1) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            self.pixels[y * self.width + x] = 1 if val else 0

    def fill_rect(self, x: int, y: int, w: int, h: int, val: int = 1) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        bit = 1 if val else 0
        for yy in range(y0, y1):
            row = yy * self.width
            for xx in range(x0, x1):
                self.pixels[row + xx] = bit

    def draw_rect(self, x: int, y: int, w: int, h: int, val: int = 1) -> None:
        self.fill_rect(x, y, w, 1, val)
        self.fill_rect(x, y + h - 1, w, 1, val)
        self.fill_rect(x, y, 1, h, val)
        self.fill_rect(x + w - 1, y, 1, h, val)

    def draw_text(self, x: int, y: int, text: str, *, scale: int = 1, val: int = 1) -> None:
        sc = max(1, int(scale))
        cx = x
        for ch in text.upper():
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for row_idx, bits in enumerate(glyph):
                for col_idx in range(5):
                    if bits & (1 << (4 - col_idx)):
                        self.fill_rect(cx + col_idx * sc, y + row_idx * sc, sc, sc, val)
            cx += 6 * sc

    def to_ppm_bytes(self, *, dark_theme: bool = True) -> bytes:
        bg = bytes((10, 12, 16)) if dark_theme else bytes((242, 240, 232))
        fg = bytes((232, 246, 255)) if dark_theme else bytes((18, 20, 24))
        out = bytearray(f"P6\n{self.width} {self.height}\n255\n".encode("ascii"))
        for p in self.pixels:
            out.extend(fg if p else bg)
        return bytes(out)

    def to_xrgb8888(self, *, stride: int | None = None, dark_theme: bool = True, bgr: bool = False) -> bytes:
        row_bytes = stride if stride is not None else self.width * 4
        if bgr:
            bg = struct.pack("<I", 0x00100C0A if dark_theme else 0x00E8F0F2)
            fg = struct.pack("<I", 0x00FFF6E8 if dark_theme else 0x00181412)
        else:
            bg = struct.pack("<I", 0x000A0C10 if dark_theme else 0x00F2F0E8)
            fg = struct.pack("<I", 0x00E8F6FF if dark_theme else 0x00121418)
        buf = bytearray(row_bytes * self.height)
        for y in range(self.height):
            src_off = y * self.width
            dst_off = y * row_bytes
            for x in range(self.width):
                px = fg if self.pixels[src_off + x] else bg
                buf[dst_off + x * 4 : dst_off + x * 4 + 4] = px
        return bytes(buf)

    def to_rgb565(self, *, stride: int | None = None, dark_theme: bool = True) -> bytes:
        row_bytes = stride if stride is not None else self.width * 2
        bg = struct.pack("<H", 0x0862 if dark_theme else 0xF79D)
        fg = struct.pack("<H", 0xE7BF if dark_theme else 0x10A3)
        buf = bytearray(row_bytes * self.height)
        for y in range(self.height):
            src_off = y * self.width
            dst_off = y * row_bytes
            for x in range(self.width):
                px = fg if self.pixels[src_off + x] else bg
                buf[dst_off + x * 2 : dst_off + x * 2 + 2] = px
        return bytes(buf)


def parse_drm_mode_geometry(mode_bytes: bytes) -> tuple[int, int]:
    """Extract (hdisplay, vdisplay) from struct drm_mode_modeinfo (matching display-off)."""
    if len(mode_bytes) < DRM_MODE_MODEINFO_SIZE:
        raise ValueError("mode_bytes shorter than struct drm_mode_modeinfo (68 bytes)")
    _, hdisp, _, _, _, _, vdisp = struct.unpack_from("<IHHHHHH", mode_bytes, 0)
    if hdisp == 0 or vdisp == 0:
        raise ValueError(f"invalid DRM mode geometry {hdisp}x{vdisp}")
    return hdisp, vdisp


def build_drm_setcrtc_payload(conn_arr_addr: int, crtc_id: int, fb_id: int, mode_bytes: bytes) -> bytearray:
    """Build struct drm_mode_crtc (104 bytes) matching display-off layout."""
    if len(mode_bytes) != DRM_MODE_MODEINFO_SIZE:
        raise ValueError("mode_bytes must be exactly 68 bytes")
    sc = bytearray(104)
    # set_connectors_ptr (u64), count_connectors, crtc_id, fb_id, x, y, gamma_size, mode_valid (7x u32) = 36 bytes
    struct.pack_into("<QIIIIIII", sc, 0, conn_arr_addr, 1, crtc_id, fb_id, 0, 0, 0, 1)
    sc[36:104] = mode_bytes
    return sc


def parse_fb_screeninfo(vinfo: bytes, finfo: bytes) -> dict[str, Any] | None:
    """Validate Linux fb_var_screeninfo + fb_fix_screeninfo before mmap.

    Returns dict(width, height, bpp, stride, map_size, pixfmt) or None if unsupported.
    """
    if len(vinfo) < 80 or len(finfo) < 56:
        return None
    xres, yres, _vxres, _vyres, xoff, yoff, bpp, grayscale = struct.unpack_from("<8I", vinfo, 0)
    r_off, r_len, _r_msb = struct.unpack_from("<3I", vinfo, 32)
    g_off, g_len, _g_msb = struct.unpack_from("<3I", vinfo, 44)
    b_off, b_len, _b_msb = struct.unpack_from("<3I", vinfo, 56)

    # struct fb_fix_screeninfo on 64-bit Linux: id[16], smem_start(u64@16), smem_len(u32@24),
    # type(u32@28), type_aux(u32@32), visual(u32@36), xpanstep(u16@40), ypanstep(u16@42),
    # ywrapstep(u16@44), pad(u16@46), line_length(u32@48)
    smem_len = struct.unpack_from("<I", finfo, 24)[0]
    visual = struct.unpack_from("<I", finfo, 36)[0]
    line_len = struct.unpack_from("<I", finfo, 48)[0]

    if xres == 0 or yres == 0 or xoff != 0 or yoff != 0 or grayscale != 0:
        return None
    if visual != FB_VISUAL_TRUECOLOR:
        return None
    if bpp not in (16, 32):
        return None
    min_stride = xres * (bpp // 8)
    if line_len < min_stride:
        return None
    map_size = line_len * yres
    if smem_len < map_size:
        return None

    layout = (r_off, r_len, g_off, g_len, b_off, b_len)
    if bpp == 32 and layout == (16, 8, 8, 8, 0, 8):
        pixfmt = "xrgb8888"
    elif bpp == 32 and layout == (0, 8, 8, 8, 16, 8):
        pixfmt = "xbgr8888"
    elif bpp == 16 and layout == (11, 5, 5, 6, 0, 5):
        pixfmt = "rgb565"
    else:
        return None

    return {
        "width": xres,
        "height": yres,
        "bpp": bpp,
        "stride": line_len,
        "map_size": map_size,
        "pixfmt": pixfmt,
    }


def render_status_canvas(
    snap: KismetSnapshot,
    telemetry: DeviceTelemetry,
    mood: PetMood,
    *,
    width: int = 320,
    height: int = 240,
    page: int = 0,
    kismet_port: int = 2501,
) -> PixelCanvas:
    """Render a crisp retro monochrome Kismet status card onto a PixelCanvas."""
    canvas = PixelCanvas(width, height)
    scale = max(1, min(width // 240, height // 160))
    pad = 6 * scale
    line_h = 10 * scale

    canvas.draw_rect(2, 2, width - 4, height - 4, 1)

    batt = f"{telemetry.battery_pct}%" if telemetry.battery_pct is not None else "--%"
    temp = f"{telemetry.temp_c:.0f}C" if telemetry.temp_c is not None else "--C"
    header = f"KISMET [{telemetry.codename.upper()}]  {batt} {temp}"
    canvas.draw_text(pad, pad, header[: max(10, (width - 2 * pad) // (6 * scale))], scale=scale)
    canvas.fill_rect(pad, pad + line_h, width - 2 * pad, max(1, scale), 1)

    y = pad + line_h + 6 * scale
    if page % 2 == 0:
        face_scale = max(2, scale * 2)
        canvas.draw_text(pad, y, mood.face, scale=face_scale)
        y += 8 * face_scale + 4 * scale
        canvas.draw_text(pad, y, mood.quip[: max(12, (width - 2 * pad) // (6 * scale))], scale=scale)
        y += line_h + 4 * scale
        canvas.fill_rect(pad, y, width - 2 * pad, 1, 1)
        y += 5 * scale
        canvas.draw_text(pad, y, f"TOTAL:{snap.total_devices}  WIFI:{snap.wifi_devices}  BLE:{snap.ble_devices}", scale=scale)
        y += line_h
        canvas.draw_text(pad, y, f"SDR:{snap.sdr_devices}  WIDS ALERTS:{snap.alert_count}", scale=scale)
        y += line_h
        srcs = ",".join(snap.active_sources[:3]) or "none"
        canvas.draw_text(pad, y, f"SRC: {srcs}"[: max(12, (width - 2 * pad) // (6 * scale))], scale=scale)
    else:
        canvas.draw_text(pad, y, "RECENT OBSERVATIONS", scale=scale)
        y += line_h + 2 * scale
        for dev in snap.recent_devices[:6]:
            if y + line_h >= height - pad - line_h:
                break
            sig = f"{dev['signal']}dBm" if dev.get("signal") is not None else ""
            row = f"{dev.get('phy', '?')[:4]} {dev.get('mac', '')[-8:]} {dev.get('manuf', '')[:10]} {sig}"
            canvas.draw_text(pad, y, row[: max(12, (width - 2 * pad) // (6 * scale))], scale=scale)
            y += line_h

    footer_y = height - pad - 8 * scale
    canvas.fill_rect(pad, footer_y - 3 * scale, width - 2 * pad, 1, 1)
    canvas.draw_text(pad, footer_y, f"WEB UI : {kismet_port}  [{snap.source_backend.upper()}]", scale=scale)
    return canvas


class DisplayBackend:
    """Auto-detected Linux display sink: `/dev/fb0`, DRM KMS `/dev/dri/card*`, or `none`."""

    def __init__(self, *, enabled: bool = True, fb_path: str = "/dev/fb0", drm_glob: str = "/dev/dri/card[0-9]*") -> None:
        self.kind = "none"
        self.width = 0
        self.height = 0
        self._fb_fd: int | None = None
        self._fb_mm: mmap.mmap | None = None
        self._fb_pixfmt = "xrgb8888"
        self._fb_stride = 0
        self._drm_fd: int | None = None
        self._drm_mm: mmap.mmap | None = None
        self._drm_handle = 0
        self._drm_fb_id = 0
        self._drm_crtc_id = 0
        self._drm_conn_id = 0
        self._drm_mode: bytes | None = None
        self._drm_pitch = 0
        self._drm_size = 0

        if not enabled or fcntl is None:
            return
        if self._try_open_fb(fb_path):
            return
        self._try_open_drm(drm_glob)

    def _try_open_fb(self, fb_path: str) -> bool:
        if not os.path.exists(fb_path):
            return False
        fd = -1
        try:
            fd = os.open(fb_path, os.O_RDWR)
            vinfo = bytearray(160)
            finfo = bytearray(68)
            fcntl.ioctl(fd, FBIOGET_VSCREENINFO, vinfo)
            fcntl.ioctl(fd, FBIOGET_FSCREENINFO, finfo)
            parsed = parse_fb_screeninfo(bytes(vinfo), bytes(finfo))
            if parsed is None:
                os.close(fd)
                return False
            mm = mmap.mmap(fd, parsed["map_size"], mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)
            self._fb_fd = fd
            self._fb_mm = mm
            self._fb_pixfmt = parsed["pixfmt"]
            self._fb_stride = parsed["stride"]
            self.width = parsed["width"]
            self.height = parsed["height"]
            self.kind = f"fbdev:{fb_path}"
            return True
        except OSError:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            return False

    def _try_open_drm(self, drm_glob: str) -> bool:
        for card in sorted(glob.glob(drm_glob)):
            fd = -1
            handle = 0
            fb_id = 0
            try:
                fd = os.open(card, os.O_RDWR | os.O_CLOEXEC)
                crtcs, conns = self._drm_get_resources(fd)
                if not crtcs or not conns:
                    os.close(fd)
                    continue
                chosen = None
                for conn_id in conns:
                    status, mode_bytes, enc_ids = self._drm_get_connector(fd, conn_id)
                    if status != DRM_MODE_CONNECTED or mode_bytes is None:
                        continue
                    crtc_id = self._drm_pick_crtc(fd, crtcs, enc_ids)
                    if crtc_id:
                        chosen = (conn_id, crtc_id, mode_bytes)
                        break
                if chosen is None:
                    os.close(fd)
                    continue

                conn_id, crtc_id, mode_bytes = chosen
                w, h = parse_drm_mode_geometry(mode_bytes)

                create = bytearray(struct.pack("<IIIIIIQ", h, w, 32, 0, 0, 0, 0))
                fcntl.ioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, create)
                _, _, _, _, handle, pitch, size = struct.unpack("<IIIIIIQ", create)

                fb_cmd = bytearray(struct.pack("<IIIIIII", 0, w, h, pitch, 32, 24, handle))
                fcntl.ioctl(fd, DRM_IOCTL_MODE_ADDFB, fb_cmd)
                fb_id = struct.unpack("<IIIIIII", fb_cmd)[0]

                map_req = bytearray(struct.pack("<IIQ", handle, 0, 0))
                fcntl.ioctl(fd, DRM_IOCTL_MODE_MAP_DUMB, map_req)
                _, _, offset = struct.unpack("<IIQ", map_req)
                mm = mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ, offset=offset)

                self._drm_fd = fd
                self._drm_mm = mm
                self._drm_handle = handle
                self._drm_fb_id = fb_id
                self._drm_crtc_id = crtc_id
                self._drm_conn_id = conn_id
                self._drm_mode = mode_bytes
                self._drm_pitch = pitch
                self._drm_size = size
                self.width = w
                self.height = h
                self.kind = f"drm:{card}"
                return True
            except (OSError, ValueError) as exc:
                if fd >= 0:
                    if fb_id and fcntl is not None:
                        try:
                            fcntl.ioctl(fd, DRM_IOCTL_MODE_RMFB, bytearray(struct.pack("<I", fb_id)))
                        except OSError:
                            pass
                    if handle and fcntl is not None:
                        try:
                            fcntl.ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, bytearray(struct.pack("<I", handle)))
                        except OSError:
                            pass
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if isinstance(exc, OSError) and exc.errno in (
                    errno.EOPNOTSUPP,
                    errno.ENOTSUP,
                    errno.EINVAL,
                    errno.EACCES,
                    errno.EPERM,
                ):
                    continue
        return False

    @staticmethod
    def _drm_get_resources(fd: int) -> tuple[list[int], list[int]]:
        assert fcntl is not None
        cap_crtc = 0
        cap_conn = 0
        for _ in range(DRM_ENUM_MAX_RETRIES):
            crtcs = (ctypes.c_uint32 * max(1, cap_crtc))()
            conns = (ctypes.c_uint32 * max(1, cap_conn))()
            buf = bytearray(
                struct.pack(
                    "<QQQQIIIIIIII",
                    0,
                    ctypes.addressof(crtcs) if cap_crtc else 0,
                    ctypes.addressof(conns) if cap_conn else 0,
                    0,
                    0,
                    cap_crtc,
                    cap_conn,
                    0,
                    0,
                    0,
                    0,
                    0,
                )
            )
            fcntl.ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, buf)
            _, _, _, _, _, out_crtc, out_conn, _, _, _, _, _ = struct.unpack("<QQQQIIIIIIII", buf)
            if out_crtc == 0:
                return [], []
            if out_crtc <= cap_crtc and out_conn <= cap_conn:
                return list(crtcs)[:out_crtc], list(conns)[:out_conn]
            cap_crtc = max(cap_crtc, out_crtc)
            cap_conn = max(cap_conn, out_conn)
        return [], []

    @staticmethod
    def _drm_get_connector(fd: int, conn_id: int) -> tuple[int, bytes | None, list[int]]:
        assert fcntl is not None
        cap_modes = 0
        cap_encs = 0
        for _ in range(DRM_ENUM_MAX_RETRIES):
            modes_buf = (ctypes.c_ubyte * (DRM_MODE_MODEINFO_SIZE * max(1, cap_modes)))()
            encs_buf = (ctypes.c_uint32 * max(1, cap_encs))()
            cb = bytearray(80)
            struct.pack_into(
                "<QQQQIIIIIIIIIII",
                cb,
                0,
                ctypes.addressof(encs_buf) if cap_encs else 0,
                ctypes.addressof(modes_buf) if cap_modes else 0,
                0,
                0,
                cap_modes,
                0,
                cap_encs,
                0,
                conn_id,
                0,
                0,
                0,
                0,
                0,
                0,
            )
            fcntl.ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, cb)
            _, _, _, _, out_modes, _, out_encs, _, _, _, _, out_status, _, _, _ = struct.unpack_from(
                "<QQQQIIIIIIIIIII", cb, 0
            )
            if out_status != DRM_MODE_CONNECTED or out_modes == 0:
                return out_status, None, []
            if out_modes <= cap_modes and out_encs <= cap_encs:
                return out_status, bytes(modes_buf[:DRM_MODE_MODEINFO_SIZE]), list(encs_buf)[:out_encs]
            cap_modes = max(cap_modes, out_modes)
            cap_encs = max(cap_encs, out_encs)
        return 0, None, []

    @staticmethod
    def _drm_pick_crtc(fd: int, crtcs: list[int], enc_ids: list[int]) -> int:
        assert fcntl is not None
        for enc_id in enc_ids:
            eb = bytearray(struct.pack("<IIIII", enc_id, 0, 0, 0, 0))
            try:
                fcntl.ioctl(fd, DRM_IOCTL_MODE_GETENCODER, eb)
            except OSError:
                continue
            _, _, _, possible_crtcs, _ = struct.unpack("<IIIII", eb)
            for idx, crtc_id in enumerate(crtcs):
                if possible_crtcs & (1 << idx):
                    return crtc_id
        return crtcs[0] if crtcs else 0

    def draw(self, canvas: PixelCanvas) -> bool:
        if self._fb_mm is not None:
            if self._fb_pixfmt == "rgb565":
                raw = canvas.to_rgb565(stride=self._fb_stride)
            elif self._fb_pixfmt == "xbgr8888":
                raw = canvas.to_xrgb8888(stride=self._fb_stride, bgr=True)
            else:
                raw = canvas.to_xrgb8888(stride=self._fb_stride, bgr=False)
            self._fb_mm.seek(0)
            self._fb_mm.write(raw[: len(self._fb_mm)])
            return True
        if self._drm_mm is not None and self._drm_fd is not None and self._drm_mode is not None and fcntl is not None:
            raw = canvas.to_xrgb8888(stride=self._drm_pitch)
            self._drm_mm.seek(0)
            self._drm_mm.write(raw[: self._drm_size])
            conn_arr = (ctypes.c_uint32 * 1)(self._drm_conn_id)
            set_crtc = build_drm_setcrtc_payload(
                ctypes.addressof(conn_arr),
                self._drm_crtc_id,
                self._drm_fb_id,
                self._drm_mode,
            )
            try:
                fcntl.ioctl(self._drm_fd, DRM_IOCTL_MODE_SETCRTC, set_crtc)
                return True
            except OSError:
                return False
        return False

    def close(self) -> None:
        if self._fb_mm is not None:
            try:
                self._fb_mm.close()
            except OSError:
                pass
            self._fb_mm = None
        if self._fb_fd is not None:
            try:
                os.close(self._fb_fd)
            except OSError:
                pass
            self._fb_fd = None
        if self._drm_mm is not None:
            try:
                self._drm_mm.close()
            except OSError:
                pass
            self._drm_mm = None
        if self._drm_fd is not None and fcntl is not None:
            if self._drm_fb_id:
                try:
                    fcntl.ioctl(self._drm_fd, DRM_IOCTL_MODE_RMFB, bytearray(struct.pack("<I", self._drm_fb_id)))
                except OSError:
                    pass
            if self._drm_handle:
                try:
                    fcntl.ioctl(
                        self._drm_fd, DRM_IOCTL_MODE_DESTROY_DUMB, bytearray(struct.pack("<I", self._drm_handle))
                    )
                except OSError:
                    pass
            try:
                os.close(self._drm_fd)
            except OSError:
                pass
            self._drm_fd = None


def format_tui_frame(
    snap: KismetSnapshot,
    telemetry: DeviceTelemetry,
    mood: PetMood,
    *,
    kismet_port: int = 2501,
    led_quiet: bool = False,
) -> str:
    """Format a clean retro ANSI status frame for SSH/serial terminal TUI."""
    batt = f"{telemetry.battery_pct}%" if telemetry.battery_pct is not None else "n/a"
    temp = f"{telemetry.temp_c:.1f}C" if telemetry.temp_c is not None else "n/a"
    srcs = ", ".join(snap.active_sources) if snap.active_sources else "none"
    led_str = "quiet" if led_quiet else "active"
    w = 64
    sep = "+" + "-" * (w - 2) + "+"

    def row(text: str) -> str:
        t = sanitize_display_text(text, w - 4)
        return f"| {t:<{w - 4}} |"

    lines = [
        sep,
        row(f"KISMET RF OBSERVER [{telemetry.codename}]      BAT:{batt}  TEMP:{temp}"),
        sep,
        row(f"  {mood.face}   {mood.quip}"),
        row(f"  State: {mood.state:<10}  Backend: {snap.source_backend:<6}  LED: {led_str}"),
        sep,
        row(
            f"TOTAL: {snap.total_devices:<5} WIFI: {snap.wifi_devices:<5} "
            f"BLE: {snap.ble_devices:<5} SDR: {snap.sdr_devices:<4} ALERTS: {snap.alert_count}"
        ),
        row(f"Sources: {srcs}"),
        sep,
        row("Recent observations:"),
    ]
    if snap.recent_devices:
        for d in snap.recent_devices[:6]:
            sig = f"{d['signal']}dBm" if d.get("signal") is not None else "--"
            label = d.get("name") or d.get("manuf") or ""
            lines.append(
                row(f"  [{d.get('phy', '?'):<4}] {d.get('mac', ''):<17} {sig:>7}  {label}")
            )
    else:
        lines.append(row("  (no devices logged yet)"))
    lines.extend(
        [
            sep,
            row(f"Web UI: http://127.0.0.1:{kismet_port}  Keys: [r]efresh [l]ed [q]uit"),
            sep,
        ]
    )
    return "\n".join(lines)


class ButtonListener:
    """Background supervisor around `hw-buttons --json watch` (auto-disabled if unavailable)."""

    def __init__(self, on_event: Any, *, enabled: bool = True, hw_buttons_bin: str | None = None) -> None:
        self._on_event = on_event
        self._bin = hw_buttons_bin if hw_buttons_bin is not None else shutil.which("hw-buttons")
        self._enabled = enabled and bool(self._bin)
        self._stop = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if not self._enabled or not self._bin:
            return False
        self._thread = threading.Thread(target=self._run, name="kismet-buttons", daemon=True)
        self._thread.start()
        return True

    def _run(self) -> None:
        assert self._bin is not None
        while not self._stop.is_set():
            try:
                proc = subprocess.Popen(
                    [self._bin, "--json", "watch"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
            except OSError:
                return
            self._proc = proc
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop.is_set():
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        self._on_event(ev)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                self._proc = None
            if not self._stop.is_set():
                self._stop.wait(10.0)

    def stop(self) -> None:
        self._stop.set()
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)


def handle_button_event(
    event: dict[str, Any],
    *,
    led: RgbLedController,
    wake_event: threading.Event,
    page_holder: list[int],
) -> str | None:
    """Dispatch `hw-buttons --json watch` release events (`short_press` / `long_press`)."""
    if event.get("action") != "release":
        return None
    key = str(event.get("key", ""))
    press = str(event.get("press_type") or "short_press")
    if key in ("camera_shutter", "vol_up"):
        wake_event.set()
        return "refresh"
    if key in ("camera_focus", "vol_down"):
        if press in ("long_press", "long"):
            led.toggle_quiet()
            wake_event.set()
            return "toggle_led"
        page_holder[0] = (page_holder[0] + 1) % 2
        wake_event.set()
        return "next_page"
    return None


class AlertTracker:
    """Detect newly arrived Kismet alerts even when Kismet's alert backlog is full."""

    def __init__(self) -> None:
        self._initialized = False
        self._last_key = ""
        self._last_count = 0

    def observe(self, snap: KismetSnapshot) -> bool:
        if not snap.online:
            return False
        if not self._initialized:
            self._initialized = True
            self._last_key = snap.last_alert_key
            self._last_count = snap.alert_count
            return False
        is_new = False
        if snap.last_alert_key and snap.last_alert_key != self._last_key:
            is_new = True
        elif not snap.last_alert_key and snap.alert_count > self._last_count:
            is_new = True
        self._last_key = snap.last_alert_key
        self._last_count = snap.alert_count
        return is_new


class _SignalSafeWake:
    """Self-pipe wake primitive safe to trigger from both signal handlers and worker threads."""

    def __init__(self) -> None:
        self._r, self._w = os.pipe()
        os.set_blocking(self._r, False)
        os.set_blocking(self._w, False)

    def set(self) -> None:
        try:
            os.write(self._w, b"\x01")
        except OSError:
            pass

    def wait(self, timeout: float) -> bool:
        try:
            ready, _, _ = select.select([self._r], [], [], max(0.0, timeout))
        except (InterruptedError, OSError):
            return True
        return bool(ready)

    def clear(self) -> None:
        while True:
            try:
                if not os.read(self._r, 256):
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def close(self) -> None:
        for fd in (self._r, self._w):
            try:
                os.close(fd)
            except OSError:
                pass


def run_daemon(args: argparse.Namespace) -> int:
    stop_flag = [False]
    wake = _SignalSafeWake()
    page_holder = [0]

    def _on_signal(_s: int, _f: object) -> None:
        # Strictly lock-free signal handler (avoids threading.Event self-deadlock).
        stop_flag[0] = True
        wake.set()

    prev_int = signal.signal(signal.SIGINT, _on_signal)
    prev_term = signal.signal(signal.SIGTERM, _on_signal)

    api_key = load_api_key(args.api_key, pathlib.Path(args.api_key_file) if args.api_key_file else None)
    log_dir = pathlib.Path(args.log_dir)
    led = RgbLedController(enabled=not args.no_led)
    display = DisplayBackend(enabled=not args.no_display)
    buttons = ButtonListener(
        lambda ev: handle_button_event(ev, led=led, wake_event=wake, page_holder=page_holder),  # type: ignore[arg-type]
        enabled=not args.no_buttons,
    )
    buttons_started = buttons.start()

    print(
        f"[kismet-companion] started (url={args.kismet_url}, log_dir={log_dir}, "
        f"sqlite_user={args.sqlite_user or 'current'}, led={led.available}, "
        f"display={display.kind}, buttons={buttons_started})",
        flush=True,
    )

    prev_devices = 0
    initialized = False
    alert_tracker = AlertTracker()
    try:
        while not stop_flag[0]:
            snap = collect_snapshot(
                kismet_url=args.kismet_url,
                api_key=api_key,
                log_dir=log_dir,
                sqlite_user=args.sqlite_user,
                stale_after_s=args.stale_after,
            )
            tel = read_device_telemetry()
            new_dev = max(0, snap.total_devices - prev_devices) if initialized and snap.online else 0
            new_alert = alert_tracker.observe(snap)
            if snap.online:
                prev_devices = snap.total_devices
                initialized = True

            mood = evaluate_mood(snap, tel, new_devices=new_dev, new_alert=new_alert)
            led.set_color(*mood.led_rgb, brightness=mood.led_brightness)

            if display.kind != "none":
                canvas = render_status_canvas(
                    snap,
                    tel,
                    mood,
                    width=display.width,
                    height=display.height,
                    page=page_holder[0],
                    kismet_port=args.kismet_port,
                )
                display.draw(canvas)

            wake.wait(max(1.0, float(args.interval)))
            wake.clear()
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        buttons.stop()
        led.off()
        display.close()
        wake.close()
    return 0


def run_tui(args: argparse.Namespace) -> int:
    api_key = load_api_key(args.api_key, pathlib.Path(args.api_key_file) if args.api_key_file else None)
    log_dir = pathlib.Path(args.log_dir)
    led = RgbLedController(enabled=False)

    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    old_term = termios.tcgetattr(sys.stdin.fileno()) if is_tty else None
    stop = False
    prev_devices = 0
    initialized = False
    alert_tracker = AlertTracker()

    def _on_sig(_s: int, _f: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    try:
        if is_tty:
            tty.setcbreak(sys.stdin.fileno())
        while not stop:
            snap = collect_snapshot(
                kismet_url=args.kismet_url,
                api_key=api_key,
                log_dir=log_dir,
                sqlite_user=args.sqlite_user,
                stale_after_s=args.stale_after,
            )
            tel = read_device_telemetry()
            new_dev = max(0, snap.total_devices - prev_devices) if initialized and snap.online else 0
            new_alert = alert_tracker.observe(snap)
            if snap.online:
                prev_devices = snap.total_devices
                initialized = True
            mood = evaluate_mood(snap, tel, new_devices=new_dev, new_alert=new_alert)
            frame = format_tui_frame(snap, tel, mood, kismet_port=args.kismet_port, led_quiet=led.quiet)
            if is_tty:
                sys.stdout.write("\x1b[2J\x1b[H" + frame + "\n")
            else:
                sys.stdout.write(frame + "\n")
                break
            sys.stdout.flush()

            deadline = time.monotonic() + max(1.0, float(args.interval))
            while not stop and time.monotonic() < deadline:
                rem = max(0.05, deadline - time.monotonic())
                rlist, _, _ = select.select([sys.stdin], [], [], min(0.25, rem))
                if not rlist:
                    continue
                ch = sys.stdin.read(1).lower()
                if ch == "q":
                    stop = True
                    break
                if ch == "r":
                    break
                if ch == "l":
                    led.toggle_quiet()
                    break
    finally:
        if old_term is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_term)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kismet-hw-companion.py",
        description="headless-phone hardware companion (RGB LED, buttons, TUI, optional display) for Kismet",
    )
    p.add_argument("--kismet-url", default=DEFAULT_KISMET_URL, help="Local Kismet base URL")
    p.add_argument("--kismet-port", type=int, default=2501, help="Displayed Kismet Web UI port")
    p.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR), help="Kismet log directory for read-only SQLite polling")
    p.add_argument("--sqlite-user", default=None, help="Drop to this unprivileged user when reading SQLite as root")
    p.add_argument("--stale-after", type=float, default=DEFAULT_STALE_AFTER_S, help="Seconds before unchanged SQLite log is marked stale")
    p.add_argument("--api-key", default=None, help="Optional Kismet API key")
    p.add_argument("--api-key-file", default=str(DEFAULT_API_KEY_FILE), help="Path to Kismet API key file")
    p.add_argument("--interval", type=float, default=3.0, help="Poll interval in seconds (default: 3.0)")
    p.add_argument("--no-led", action="store_true", help="Disable RGB notification LED output")
    p.add_argument("--no-buttons", action="store_true", help="Disable physical button listener")
    p.add_argument("--no-display", action="store_true", help="Disable /dev/fb0 and DRM KMS display output")
    p.add_argument("--tui", action="store_true", help="Run interactive terminal status TUI instead of daemon")
    p.add_argument("--status-json", action="store_true", help="Print a single JSON status snapshot and exit")
    p.add_argument("--sqlite-dump-json", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--render-preview", default=None, help="Render a 320x240 PPM preview image to PATH and exit")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.sqlite_dump_json:
        snap = poll_kismet_sqlite(log_dir=pathlib.Path(args.log_dir), stale_after_s=args.stale_after)
        if snap is None:
            return 1
        print(json.dumps(dataclasses.asdict(snap)))
        return 0
    if args.status_json or args.render_preview:
        api_key = load_api_key(args.api_key, pathlib.Path(args.api_key_file) if args.api_key_file else None)
        snap = collect_snapshot(
            kismet_url=args.kismet_url,
            api_key=api_key,
            log_dir=pathlib.Path(args.log_dir),
            sqlite_user=args.sqlite_user,
            stale_after_s=args.stale_after,
        )
        tel = read_device_telemetry()
        mood = evaluate_mood(snap, tel)
        if args.render_preview:
            canvas = render_status_canvas(snap, tel, mood, kismet_port=args.kismet_port)
            out_path = pathlib.Path(args.render_preview)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(canvas.to_ppm_bytes())
            return 0
        print(
            json.dumps(
                {
                    "snapshot": dataclasses.asdict(snap),
                    "telemetry": dataclasses.asdict(tel),
                    "mood": dataclasses.asdict(mood),
                },
                indent=2,
            )
        )
        return 0
    if args.tui:
        return run_tui(args)
    return run_daemon(args)


if __name__ == "__main__":
    raise SystemExit(main())
