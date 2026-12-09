#!/usr/bin/env python3
"""Internal Wi-Fi AP scan bridge (`iw scan`) -> Kismet Wi-Fi Scanning Mode API.

Allows devices whose onboard Wi-Fi firmware does not expose raw monitor mode
(such as Sony Xperia 1 IV `pdx223` Qualcomm WCN6855 `ath11k_pci`) to feed
observed Wi-Fi Access Points (BSSID, SSID, channel/frequency, signal dBm,
security capability flags) directly into Kismet's built-in Wi-Fi Scanning Mode
REST API (`POST /phy/phy80211/scan/scan_report.cmd`) without an external USB
Wi-Fi adapter.

Note: Standard `iw scan` uses active/normal Wi-Fi scanning and observes
advertising Access Points only (not Wi-Fi client stations or raw frames).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Sequence

DEFAULT_IFACE = "wlan0"
DEFAULT_KISMET_URL = "http://127.0.0.1:2501"
DEFAULT_TOKEN_FILE = pathlib.Path("/etc/headless-kismet/scanreport.key")
DEFAULT_INTERVAL_S = 15.0
DEFAULT_SCAN_TIMEOUT_S = 20.0
DEFAULT_GPS_MAX_AGE_S = 15.0
MAX_HTTP_BYTES = 1024 * 1024

VALID_IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,15}$")
BSS_LINE_RE = re.compile(r"^BSS\s+([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\b")
FREQ_RE = re.compile(r"^\s*freq:\s*([0-9]+(?:\.[0-9]+)?)\b")
SIGNAL_RE = re.compile(r"^\s*signal:\s*(-?[0-9]+(?:\.[0-9]+)?)\s*dBm\b")
LAST_SEEN_RE = re.compile(r"^\s*last seen:\s*([0-9]+)\s*ms ago\b")
SSID_RE = re.compile(r"^\s*SSID:\s*(.*)$")
CAP_RE = re.compile(r"^\s*capability:\s*(.*)$")
MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")


def _find_tool(name: str, override: str | None = None) -> str | None:
    if override is not None:
        return override if override else None
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/usr/sbin", "/sbin", "/usr/bin", "/usr/local/bin"):
        cand = pathlib.Path(prefix) / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def validate_iface(name: str) -> str:
    cleaned = name.strip()
    if not VALID_IFACE_RE.match(cleaned) or "/" in cleaned or "," in cleaned:
        raise ValueError(f"invalid wireless interface name: {name!r}")
    return cleaned


def freq_mhz_to_channel(freq_mhz: float) -> str:
    """Convert IEEE 802.11 center frequency in MHz to Kismet channel string."""
    f = int(round(freq_mhz))
    if f == 2484:
        return "14"
    if 2412 <= f <= 2472 and (f - 2407) % 5 == 0:
        return str((f - 2407) // 5)
    if 5180 <= f <= 5885 and (f - 5000) % 5 == 0:
        return str((f - 5000) // 5)
    if f == 5935:
        return "2"
    if 5955 <= f <= 7115 and (f - 5950) % 5 == 0:
        return str((f - 5950) // 5)
    return ""


def _sanitize_ssid(raw: str) -> str:
    """Strip null-escaped hidden SSIDs and control characters."""
    s = raw.strip()
    if not s:
        return ""
    # iw prints hidden null-filled SSIDs as \x00\x00...
    if re.fullmatch(r"(?:\\x00)+", s):
        return ""
    cleaned = "".join(ch for ch in s if 32 <= ord(ch) <= 126)
    return cleaned[:64]


def _build_capabilities(
    *,
    has_ess: bool,
    has_ibss: bool,
    has_privacy: bool,
    has_rsn: bool,
    rsn_akms: Sequence[str],
    rsn_ciphers: Sequence[str],
    has_wpa: bool,
    wpa_akms: Sequence[str],
    wpa_ciphers: Sequence[str],
    wep_widths: Sequence[str],
    has_wps: bool,
) -> str:
    """Format Android/WiGLE-style capability tags parsed by Kismet dot11_android_capability_crypt().

    Kismet 2026-10-R1 (phy_80211.cc) parses `[RSN-<akms>-<ciphers>]` / `[WPA2-...]` for WPA2/WPA3
    (with ciphers CCMP, CCMP-256, TKIP, GCMP-128, GCMP-256 and AKMs PSK, EAP, SAE, OWE, etc.),
    `[WPA-<akms>-<ciphers>]` for legacy WPA1, and `[WEP40]` / `[WEP104]` / `[WEP]` for WEP.
    """
    tags: list[str] = []
    if has_rsn:
        akms = "+".join(rsn_akms) if rsn_akms else "PSK"
        ciphers = "+".join(rsn_ciphers) if rsn_ciphers else "CCMP"
        tags.append(f"[RSN-{akms}-{ciphers}]")
    if has_wpa:
        akms = "+".join(wpa_akms) if wpa_akms else "PSK"
        ciphers = "+".join(wpa_ciphers) if wpa_ciphers else "TKIP"
        tags.append(f"[WPA-{akms}-{ciphers}]")
    if wep_widths:
        for w in wep_widths:
            tags.append(f"[{w}]")
    elif has_privacy and not (has_rsn or has_wpa):
        # 802.11 Privacy bit alone does not advertise WEP key length; emit WEP40 alongside WEP
        # only when explicit WEP-40/WEP-104 cipher suites are present, else [WEP].
        tags.append("[WEP]")
    if has_wps:
        tags.append("[WPS]")
    if has_ess:
        tags.append("[ESS]")
    elif has_ibss:
        tags.append("[IBSS]")
    return "".join(tags)


def _append_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def parse_iw_scan_output(
    text: str,
    *,
    timestamp: int | None = None,
    ignore_bssids: Sequence[str] = (),
    max_age_s: float | None = None,
) -> list[dict[str, Any]]:
    """Parse `iw dev <iface> scan` output into Kismet `scan_report.cmd` report dicts."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    ignored = {b.strip().lower() for b in ignore_bssids if b.strip()}
    reports: list[dict[str, Any]] = []
    seen_bssids: set[str] = set()

    cur: dict[str, Any] | None = None
    in_section = ""

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        bssid = cur["bssid"]
        age_ms = cur["last_seen_ms"]
        if max_age_s is not None and age_ms is not None and (age_ms / 1000.0) > max_age_s:
            cur = None
            return
        if bssid not in ignored and bssid not in seen_bssids:
            seen_bssids.add(bssid)
            entry_ts = ts
            if age_ms is not None and age_ms > 0:
                entry_ts = max(1, ts - int(round(age_ms / 1000.0)))
            rec: dict[str, Any] = {
                "timestamp": entry_ts,
                "bssid": bssid,
            }
            if cur["ssid"]:
                rec["ssid"] = cur["ssid"]
            if cur["signal"] is not None:
                rec["signal"] = cur["signal"]
            if cur["freqkhz"] is not None:
                rec["freqkhz"] = cur["freqkhz"]
            if cur["channel"]:
                rec["channel"] = cur["channel"]
            caps = _build_capabilities(
                has_ess=cur["has_ess"],
                has_ibss=cur["has_ibss"],
                has_privacy=cur["has_privacy"],
                has_rsn=cur["has_rsn"],
                rsn_akms=cur["rsn_akms"],
                rsn_ciphers=cur["rsn_ciphers"],
                has_wpa=cur["has_wpa"],
                wpa_akms=cur["wpa_akms"],
                wpa_ciphers=cur["wpa_ciphers"],
                wep_widths=cur["wep_widths"],
                has_wps=cur["has_wps"],
            )
            if caps:
                rec["capabilities"] = caps
            reports.append(rec)
        cur = None

    for raw_line in text.splitlines():
        m_bss = BSS_LINE_RE.match(raw_line)
        if m_bss:
            flush()
            cur = {
                "bssid": m_bss.group(1).lower(),
                "ssid": "",
                "signal": None,
                "freqkhz": None,
                "channel": "",
                "last_seen_ms": None,
                "has_ess": False,
                "has_ibss": False,
                "has_privacy": False,
                "has_rsn": False,
                "rsn_akms": [],
                "rsn_ciphers": [],
                "has_wpa": False,
                "wpa_akms": [],
                "wpa_ciphers": [],
                "wep_widths": [],
                "has_wps": False,
            }
            in_section = ""
            continue
        if cur is None:
            continue

        stripped = raw_line.strip()
        if not raw_line.startswith(("\t\t", "        ")):
            if stripped.startswith("RSN:"):
                cur["has_rsn"] = True
                in_section = "rsn"
                continue
            if stripped.startswith("WPA:"):
                cur["has_wpa"] = True
                in_section = "wpa"
                continue
            if stripped.startswith("WPS:"):
                cur["has_wps"] = True
                in_section = "wps"
                continue
            in_section = ""

        m_freq = FREQ_RE.match(raw_line)
        if m_freq:
            freq_mhz = float(m_freq.group(1))
            cur["freqkhz"] = int(round(freq_mhz * 1000.0))
            cur["channel"] = freq_mhz_to_channel(freq_mhz)
            continue

        m_sig = SIGNAL_RE.match(raw_line)
        if m_sig:
            cur["signal"] = int(round(float(m_sig.group(1))))
            continue

        m_seen = LAST_SEEN_RE.match(raw_line)
        if m_seen:
            cur["last_seen_ms"] = int(m_seen.group(1))
            continue

        m_ssid = SSID_RE.match(raw_line)
        if m_ssid:
            cur["ssid"] = _sanitize_ssid(m_ssid.group(1))
            continue

        m_cap = CAP_RE.match(raw_line)
        if m_cap:
            tokens = set(m_cap.group(1).split())
            if "ESS" in tokens:
                cur["has_ess"] = True
            if "IBSS" in tokens:
                cur["has_ibss"] = True
            if "Privacy" in tokens:
                cur["has_privacy"] = True
            continue

        if in_section in ("rsn", "wpa"):
            akm_list = cur["rsn_akms"] if in_section == "rsn" else cur["wpa_akms"]
            cipher_list = cur["rsn_ciphers"] if in_section == "rsn" else cur["wpa_ciphers"]
            upper = stripped.upper()
            if "AUTHENTICATION SUITES:" in upper:
                rhs = upper.split("AUTHENTICATION SUITES:", 1)[1]
                # Debian/upstream `iw` prints space-containing AKMs like "IEEE 802.1X",
                # "FT/IEEE 802.1X", "IEEE 802.1X/SUITE-B-192", "PSK/SHA-256", "FILS/SHA-256".
                rhs = rhs.replace("IEEE 802.1X", "802.1X")
                for tok in rhs.replace(",", " ").split():
                    if tok in ("FT/SAE", "FT/SAE-EXT-KEY", "00-0F-AC:9", "00-0F-AC:25"):
                        _append_unique(akm_list, "FT/SAE")
                    elif tok in ("SAE", "SAE-EXT-KEY", "00-0F-AC:8", "00-0F-AC:24"):
                        _append_unique(akm_list, "SAE")
                    elif tok in ("OWE", "00-0F-AC:18"):
                        _append_unique(akm_list, "OWE")
                    elif tok in ("FT/PSK", "FT/PSK/SHA-384", "00-0F-AC:4", "00-0F-AC:19"):
                        _append_unique(akm_list, "FT/PSK")
                    elif tok in ("PSK/SHA-256", "PSK-SHA256", "PSK/SHA-384", "00-0F-AC:6", "00-0F-AC:20"):
                        _append_unique(akm_list, "PSK-SHA256")
                    elif tok in ("PSK", "00-0F-AC:2"):
                        _append_unique(akm_list, "PSK")
                    elif tok in ("802.1X/SUITE-B-192", "EAP_SUITE_B_192", "00-0F-AC:12"):
                        _append_unique(akm_list, "EAP_SUITE_B_192")
                    elif tok in ("FT/802.1X", "FT/802.1X/SHA-384", "FT/EAP", "00-0F-AC:3", "00-0F-AC:13"):
                        _append_unique(akm_list, "FT/EAP")
                    elif tok in ("802.1X/SHA-256", "802.1X/SUITE-B", "EAP-SHA256", "802.1X-SHA256", "00-0F-AC:5", "00-0F-AC:11"):
                        _append_unique(akm_list, "EAP-SHA256")
                    elif tok in ("802.1X", "EAP", "00-0F-AC:1"):
                        _append_unique(akm_list, "EAP")
                    elif tok in ("FILS/SHA-256", "FILS-SHA256", "FT/FILS/SHA-256", "00-0F-AC:14", "00-0F-AC:16"):
                        _append_unique(akm_list, "FILS-SHA256")
                    elif tok in ("FILS/SHA-384", "FILS-SHA384", "FT/FILS/SHA-384", "00-0F-AC:15", "00-0F-AC:17"):
                        _append_unique(akm_list, "FILS-SHA384")
            elif "CIPHER:" in upper or "CIPHERS:" in upper:
                rhs = upper.split(":", 1)[1]
                for tok in rhs.replace(",", " ").split():
                    if tok in ("CCMP-256", "00-0F-AC:10"):
                        _append_unique(cipher_list, "CCMP-256")
                    elif tok in ("CCMP", "CCMP-128", "00-0F-AC:4", "00-50-F2:4"):
                        _append_unique(cipher_list, "CCMP")
                    elif tok in ("GCMP-256", "00-0F-AC:9"):
                        _append_unique(cipher_list, "GCMP-256")
                    elif tok in ("GCMP-128", "GCMP", "00-0F-AC:8"):
                        _append_unique(cipher_list, "GCMP-128")
                    elif tok in ("TKIP", "00-0F-AC:2", "00-50-F2:2"):
                        _append_unique(cipher_list, "TKIP")
                    elif tok in ("WEP-104", "WEP104", "00-0F-AC:5", "00-50-F2:5"):
                        _append_unique(cur["wep_widths"], "WEP104")
                    elif tok in ("WEP-40", "WEP40", "00-0F-AC:1", "00-50-F2:1"):
                        _append_unique(cur["wep_widths"], "WEP40")

    flush()
    return reports


def derive_source_uuid(iface: str, machine_id_path: pathlib.Path = pathlib.Path("/etc/machine-id")) -> str:
    """Derive a stable RFC-4122 UUID for Kismet's dynamic Wi-Fi scanning datasource."""
    seed = "headless-phone-kismet-wifi-scan"
    try:
        mid = machine_id_path.read_text(encoding="utf-8", errors="replace").strip()
        if mid:
            seed = f"{seed}:{mid}"
    except OSError:
        pass
    digest = hashlib.sha256(f"{seed}:{iface}".encode("utf-8")).digest()[:16]
    return str(uuid.UUID(bytes=digest, version=5))


def read_iface_mac(iface: str, net_sysfs: pathlib.Path = pathlib.Path("/sys/class/net")) -> str | None:
    try:
        addr = (net_sysfs / iface / "address").read_bytes().decode("utf-8", errors="replace").strip().lower()
    except OSError:
        return None
    return addr if MAC_RE.match(addr) else None


def load_trusted_token(token_file: pathlib.Path) -> str | None:
    """Read Kismet scanreport API token without following symlinks (and requiring root owner if root)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(token_file), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
            return None
        if hasattr(os, "geteuid") and os.geteuid() == 0 and st.st_uid != 0:
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            fd = -1
            tok = fh.read(4096).strip()
            return tok if tok else None
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so API credentials are never forwarded cross-origin."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused ({msg})", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _verify_nmea_checksum(line: str) -> str | None:
    s = line.strip()
    if not s.startswith("$") or "*" not in s:
        return None
    body, csum = s[1:].rsplit("*", 1)
    if len(csum) != 2 or not body:
        return None
    try:
        expected = int(csum, 16)
    except ValueError:
        return None
    calc = 0
    for b in body.encode("ascii", errors="ignore"):
        calc ^= b
    return body if calc == expected else None


def _parse_nmea_coord(raw: str, hemi: str, *, is_lat: bool) -> float | None:
    if not raw or hemi not in (("N", "S") if is_lat else ("E", "W")):
        return None
    deg_len = 2 if is_lat else 3
    dot = raw.find(".")
    int_part = raw if dot < 0 else raw[:dot]
    if len(int_part) < deg_len + 2:
        return None
    try:
        deg = int(raw[:deg_len])
        mins = float(raw[deg_len:])
    except ValueError:
        return None
    if not math.isfinite(mins) or mins < 0.0 or mins >= 60.0:
        return None
    val = deg + mins / 60.0
    if hemi in ("S", "W"):
        val = -val
    limit = 90.0 if is_lat else 180.0
    if not (-limit <= val <= limit):
        return None
    return val


def parse_nmea_fix(line: str) -> dict[str, float] | None:
    """Parse a valid GGA or RMC NMEA 0183 position fix for Kismet scan reports."""
    body = _verify_nmea_checksum(line)
    if body is None:
        return None
    fields = body.split(",")
    tag = fields[0].upper()
    if tag.endswith("GGA") and len(fields) >= 10:
        try:
            fix_q = int(fields[6])
        except ValueError:
            return None
        if fix_q <= 0:
            return None
        lat = _parse_nmea_coord(fields[2], fields[3].upper(), is_lat=True)
        lon = _parse_nmea_coord(fields[4], fields[5].upper(), is_lat=False)
        if lat is None or lon is None or (lat == 0.0 and lon == 0.0):
            return None
        out: dict[str, float] = {"lat": round(lat, 7), "lon": round(lon, 7)}
        if fields[9]:
            try:
                alt = float(fields[9])
            except ValueError:
                alt = float("nan")
            if math.isfinite(alt) and -100000.0 <= alt <= 1000000.0:
                out["alt"] = round(alt, 2)
        return out
    if tag.endswith("RMC") and len(fields) >= 8:
        if fields[2].upper() != "A":
            return None
        lat = _parse_nmea_coord(fields[3], fields[4].upper(), is_lat=True)
        lon = _parse_nmea_coord(fields[5], fields[6].upper(), is_lat=False)
        if lat is None or lon is None or (lat == 0.0 and lon == 0.0):
            return None
        out = {"lat": round(lat, 7), "lon": round(lon, 7)}
        if fields[7]:
            try:
                speed_kmh = float(fields[7]) * 1.852
            except ValueError:
                speed_kmh = float("nan")
            if math.isfinite(speed_kmh) and 0.0 <= speed_kmh <= 1000000.0:
                out["speed"] = round(speed_kmh, 2)
        return out
    return None


def parse_nmea_tcp_endpoint(spec: str) -> tuple[str, int]:
    """Parse `HOST:PORT` (or `[::1]:PORT`) for the local NMEA TCP bridge."""
    text = spec.strip()
    if not text:
        raise ValueError("empty NMEA TCP endpoint")
    if text.startswith("["):
        end = text.find("]:")
        if end < 0:
            raise ValueError(f"invalid IPv6 NMEA TCP endpoint: {spec!r}")
        host = text[1:end].strip()
        port_str = text[end + 2 :].strip()
    else:
        if ":" not in text:
            raise ValueError(f"NMEA TCP endpoint must be HOST:PORT: {spec!r}")
        host, port_str = text.rsplit(":", 1)
        host = host.strip()
        port_str = port_str.strip()
    if not host or any(ch.isspace() for ch in host):
        raise ValueError(f"invalid NMEA TCP host: {spec!r}")
    try:
        port = int(port_str)
    except ValueError as exc:
        raise ValueError(f"invalid NMEA TCP port: {spec!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"NMEA TCP port out of range (1..65535): {port}")
    return host, port


def attach_gps_fix(reports: Sequence[dict[str, Any]], fix: dict[str, float] | None) -> list[dict[str, Any]]:
    """Return scan reports enriched with Kismet `lat`/`lon`/`alt`/`speed` when a fix exists."""
    if not fix or "lat" not in fix or "lon" not in fix:
        return list(reports)
    gps_fields = {k: fix[k] for k in ("lat", "lon", "alt", "speed") if k in fix}
    return [{**rep, **gps_fields} for rep in reports]


class NmeaTcpFixReader:
    """Best-effort background reader for fresh fixes from a local NMEA 0183 TCP bridge."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        max_age_s: float = DEFAULT_GPS_MAX_AGE_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host
        self.port = port
        self.max_age_s = max(1.0, float(max_age_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._fix: dict[str, float] | None = None
        self._updated_at: float = 0.0
        self._alt_updated_at: float = 0.0
        self._speed_updated_at: float = 0.0

    def ingest_line(self, line: str, *, now: float | None = None) -> bool:
        parsed = parse_nmea_fix(line)
        if parsed is None:
            return False
        ts = self._clock() if now is None else now
        with self._lock:
            merged: dict[str, float] = {"lat": parsed["lat"], "lon": parsed["lon"]}
            if "alt" in parsed:
                merged["alt"] = parsed["alt"]
                self._alt_updated_at = ts
            elif self._fix and "alt" in self._fix and (ts - self._alt_updated_at) <= self.max_age_s:
                merged["alt"] = self._fix["alt"]
            if "speed" in parsed:
                merged["speed"] = parsed["speed"]
                self._speed_updated_at = ts
            elif self._fix and "speed" in self._fix and (ts - self._speed_updated_at) <= self.max_age_s:
                merged["speed"] = self._fix["speed"]
            self._fix = merged
            self._updated_at = ts
        return True

    def get_fix(self, *, now: float | None = None) -> dict[str, float] | None:
        ts = self._clock() if now is None else now
        with self._lock:
            if self._fix is None or (ts - self._updated_at) > self.max_age_s:
                return None
            out = {"lat": self._fix["lat"], "lon": self._fix["lon"]}
            if "alt" in self._fix and (ts - self._alt_updated_at) <= self.max_age_s:
                out["alt"] = self._fix["alt"]
            if "speed" in self._fix and (ts - self._speed_updated_at) <= self.max_age_s:
                out["speed"] = self._fix["speed"]
            return out

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="nmea-tcp-fix", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            sock: socket.socket | None = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=2.0)
                sock.settimeout(1.0)
                with self._lock:
                    if self._stop.is_set():
                        sock.close()
                        return
                    self._sock = sock
                buf = bytearray()
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > 65536:
                        del buf[:-4096]
                    while b"\n" in buf:
                        idx = buf.index(b"\n")
                        line = bytes(buf[:idx]).decode("ascii", errors="ignore").strip()
                        del buf[: idx + 1]
                        if line.startswith("$"):
                            self.ingest_line(line)
            except OSError:
                pass
            finally:
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if not self._stop.is_set():
                self._stop.wait(2.0)


def submit_scan_reports(
    reports: Sequence[dict[str, Any]],
    *,
    kismet_url: str = DEFAULT_KISMET_URL,
    source_uuid: str,
    source_name: str = "internal-wifi-scan",
    api_token: str,
    timeout: float = 5.0,
) -> tuple[bool, str]:
    """POST parsed Wi-Fi AP reports to Kismet `/phy/phy80211/scan/scan_report.cmd`."""
    if not reports:
        return True, "empty"
    endpoint = f"{kismet_url.rstrip('/')}/phy/phy80211/scan/scan_report.cmd"
    payload = {
        "source_uuid": source_uuid,
        "source_name": source_name,
        "reports": list(reports),
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Cookie": f"KISMET={api_token}",
        },
        method="POST",
    )
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            raw_body = resp.read(MAX_HTTP_BYTES)
            if not (200 <= resp.status < 300):
                return False, f"HTTP {resp.status}"
            try:
                parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict) and parsed.get("success") is False:
                    return False, str(parsed.get("status") or "rejected")
            except ValueError:
                pass
            return True, f"HTTP {resp.status}"
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)


def _run_cmd_interruptible(
    cmd: Sequence[str],
    *,
    timeout: float,
    is_stopped: Callable[[], bool] | None = None,
    max_stdout_bytes: int = 8 * 1024 * 1024,
    max_stderr_bytes: int = 256 * 1024,
) -> tuple[int, str, str]:
    """Run a command while draining stdout/stderr incrementally so large outputs never deadlock."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    out_fd = proc.stdout.fileno()
    err_fd = proc.stderr.fileno()
    os.set_blocking(out_fd, False)
    os.set_blocking(err_fd, False)

    open_fds: set[int] = {out_fd, err_fd}
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_len = 0
    err_len = 0
    deadline = time.monotonic() + max(0.5, timeout)

    try:
        while open_fds or proc.poll() is None:
            if is_stopped is not None and is_stopped():
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
                return -1, "", "interrupted"

            rem = deadline - time.monotonic()
            if rem <= 0:
                proc.kill()
                proc.wait(timeout=1.0)
                raise subprocess.TimeoutExpired(list(cmd), timeout)

            if open_fds:
                try:
                    rlist, _, _ = select.select(list(open_fds), [], [], min(0.2, rem))
                except (OSError, ValueError):
                    rlist = []
                for fd in rlist:
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        open_fds.discard(fd)
                        continue
                    if not chunk:
                        open_fds.discard(fd)
                        continue
                    if fd == out_fd:
                        if out_len < max_stdout_bytes:
                            keep = chunk[: max_stdout_bytes - out_len]
                            out_chunks.append(keep)
                            out_len += len(keep)
                    else:
                        if err_len < max_stderr_bytes:
                            keep = chunk[: max_stderr_bytes - err_len]
                            err_chunks.append(keep)
                            err_len += len(keep)
            else:
                try:
                    proc.wait(timeout=min(0.2, rem))
                except subprocess.TimeoutExpired:
                    pass

        rc = proc.wait(timeout=1.0)
        return (
            rc,
            b"".join(out_chunks).decode("utf-8", errors="replace"),
            b"".join(err_chunks).decode("utf-8", errors="replace"),
        )
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass


def run_iw_scan(
    iface: str,
    *,
    iw_bin: str | None = None,
    ip_bin: str | None = None,
    timeout: float = DEFAULT_SCAN_TIMEOUT_S,
    is_stopped: Callable[[], bool] | None = None,
) -> tuple[str, bool]:
    """Ensure `iface` is UP and run `iw dev <iface> scan` (with ap-force / dump fallbacks).

    Returns `(stdout, is_cached_dump)`. Returns `("", False)` immediately if `is_stopped()` is set.
    """
    if is_stopped is not None and is_stopped():
        return "", False
    iw = _find_tool("iw", iw_bin)
    if not iw:
        raise FileNotFoundError("iw binary not found")
    ip = _find_tool("ip", ip_bin)
    if ip:
        _run_cmd_interruptible([ip, "link", "set", iface, "up"], timeout=5.0, is_stopped=is_stopped)

    last_err = ""
    for args, is_dump in (
        ([iw, "dev", iface, "scan"], False),
        ([iw, "dev", iface, "scan", "ap-force"], False),
        ([iw, "dev", iface, "scan", "dump"], True),
    ):
        if is_stopped is not None and is_stopped():
            return "", False
        try:
            rc, stdout, stderr = _run_cmd_interruptible(args, timeout=timeout, is_stopped=is_stopped)
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = str(exc)
            continue
        if is_stopped is not None and is_stopped():
            return "", False
        if rc == 0 and (stdout or not is_dump):
            return stdout, is_dump
        if is_dump and rc == 0 and not stdout:
            last_err = f"{last_err}; cached scan dump was empty" if last_err else "cached scan dump was empty"
        else:
            last_err = stderr.strip() or f"rc={rc}"
    raise RuntimeError(f"iw scan failed on {iface}: {last_err}")


def _wait_interruptible(seconds: float, wake_fd: int, is_stopped: Callable[[], bool]) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while not is_stopped():
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            rlist, _, _ = select.select([wake_fd], [], [], min(0.25, rem))
        except (OSError, ValueError):
            break
        if rlist:
            break


def run_daemon(
    *,
    iface: str = DEFAULT_IFACE,
    ap_iface: str | None = None,
    kismet_url: str = DEFAULT_KISMET_URL,
    source_name: str = "internal-wifi-scan",
    token_file: pathlib.Path = DEFAULT_TOKEN_FILE,
    interval_s: float = DEFAULT_INTERVAL_S,
    once: bool = False,
    require_submit: bool = False,
    nmea_tcp: str | None = None,
    gps_max_age_s: float = DEFAULT_GPS_MAX_AGE_S,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
) -> int:
    iface = validate_iface(iface)
    ap_clean = validate_iface(ap_iface) if ap_iface else None
    src_uuid = derive_source_uuid(iface)
    nmea_reader: NmeaTcpFixReader | None = None
    if nmea_tcp:
        nmea_host, nmea_port = parse_nmea_tcp_endpoint(nmea_tcp)
        nmea_reader = NmeaTcpFixReader(nmea_host, nmea_port, max_age_s=gps_max_age_s)

    sig_stop = [False]
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def is_stopped() -> bool:
        return sig_stop[0] or (stop_event is not None and stop_event.is_set())

    def _on_signal(_signum: int, _frame: object) -> None:
        sig_stop[0] = True
        try:
            os.write(wake_w, b"\x01")
        except OSError:
            pass

    prev_int = None
    prev_term = None
    if install_signals:
        prev_int = signal.signal(signal.SIGINT, _on_signal)
        prev_term = signal.signal(signal.SIGTERM, _on_signal)

    print(
        f"[kismet-wifi-scan] started (iface={iface}, ap_ignore={ap_clean or 'none'}, "
        f"url={kismet_url}, uuid={src_uuid}, interval={interval_s:.1f}s"
        + (f", nmea_tcp={nmea_tcp}" if nmea_tcp else "")
        + ")",
        flush=True,
    )

    if nmea_reader is not None:
        nmea_reader.start()

    submitted = False
    completed_once = False
    try:
        while not is_stopped():
            token = load_trusted_token(token_file)
            if not token:
                print(
                    f"[kismet-wifi-scan] waiting for scanreport token at {token_file}",
                    file=sys.stderr,
                    flush=True,
                )
                if once:
                    return 1
                _wait_interruptible(min(5.0, max(1.0, interval_s)), wake_r, is_stopped)
                continue

            ignore: list[str] = []
            if ap_clean:
                ap_mac = read_iface_mac(ap_clean)
                if ap_mac:
                    ignore.append(ap_mac)

            try:
                raw, is_dump = run_iw_scan(iface, is_stopped=is_stopped)
                if is_stopped():
                    break
                # On cached `scan dump` fallback, drop entries older than 3 scan intervals (min 60s)
                # and adjust timestamps by each BSS's kernel-reported `last seen: N ms ago`.
                max_age = max(60.0, interval_s * 3.0) if is_dump else None
                reports = parse_iw_scan_output(raw, ignore_bssids=ignore, max_age_s=max_age)
                if nmea_reader is not None and reports and not is_dump:
                    reports = attach_gps_fix(reports, nmea_reader.get_fix())
                if not reports and (require_submit or (once and is_dump)):
                    print(
                        f"[kismet-wifi-scan] WARN: no fresh AP reports from {iface} to submit to Kismet",
                        file=sys.stderr,
                        flush=True,
                    )
                    if once:
                        return 1
                    _wait_interruptible(max(2.0, interval_s), wake_r, is_stopped)
                    continue
                ok, detail = submit_scan_reports(
                    reports,
                    kismet_url=kismet_url,
                    source_uuid=src_uuid,
                    source_name=source_name,
                    api_token=token,
                )
                if ok:
                    if reports:
                        submitted = True
                    print(
                        f"[kismet-wifi-scan] reported {len(reports)} AP(s) from {iface} ({detail})",
                        flush=True,
                    )
                else:
                    print(
                        f"[kismet-wifi-scan] WARN: submit failed ({detail})",
                        file=sys.stderr,
                        flush=True,
                    )
                if once:
                    completed_once = bool(ok and (not require_submit or submitted))
                    return 0 if completed_once else 1
            except Exception as exc:
                print(f"[kismet-wifi-scan] WARN: {exc}", file=sys.stderr, flush=True)
                if once:
                    return 1

            _wait_interruptible(max(2.0, interval_s), wake_r, is_stopped)
    finally:
        if nmea_reader is not None:
            nmea_reader.stop()
        if install_signals and prev_int is not None and prev_term is not None:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
        for fd in (wake_r, wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
    if once and not completed_once:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wifi-scan-bridge.py",
        description="Feed internal `iw dev <iface> scan` AP results into Kismet Wi-Fi Scanning Mode API",
    )
    p.add_argument("--iface", default=DEFAULT_IFACE, help="Managed Wi-Fi interface to scan (default: wlan0)")
    p.add_argument("--ap-iface", default=None, help="Optional local hotspot AP interface whose BSSID is ignored")
    p.add_argument("--kismet-url", default=DEFAULT_KISMET_URL, help="Local Kismet base URL (default: http://127.0.0.1:2501)")
    p.add_argument("--source-name", default="internal-wifi-scan", help="Kismet scanning datasource name")
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN_FILE), help="Path to Kismet scanreport API token file")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="Scan interval in seconds (default: 15)")
    p.add_argument(
        "--nmea-tcp",
        default=None,
        help="Optional local NMEA 0183 TCP bridge (HOST:PORT, e.g. 127.0.0.1:10110) for geotagging reports",
    )
    p.add_argument(
        "--gps-max-age",
        type=float,
        default=DEFAULT_GPS_MAX_AGE_S,
        help="Max age in seconds for attaching a cached NMEA fix (default: 15)",
    )
    p.add_argument("--once", action="store_true", help="Run a single scan + report and exit")
    p.add_argument(
        "--require-submit",
        action="store_true",
        help="Fail if zero fresh AP reports were submitted to Kismet (useful with --once for health checks)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_daemon(
        iface=args.iface,
        ap_iface=args.ap_iface,
        kismet_url=args.kismet_url,
        source_name=args.source_name,
        token_file=pathlib.Path(args.token_file),
        interval_s=args.interval,
        once=args.once,
        require_submit=args.require_submit,
        nmea_tcp=args.nmea_tcp,
        gps_max_age_s=args.gps_max_age,
    )


if __name__ == "__main__":
    raise SystemExit(main())
