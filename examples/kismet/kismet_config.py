#!/usr/bin/env python3
"""Hardware auto-detection and kismet_site.conf generator for headless-phone.

Auto-detects available capture radios on Sony Xperia 1 IV (pdx223),
Google Pixel 6 Pro (raven), and other Linux devices:

  - Strictly passive (zero-transmit) sources enabled by default when attached:
      * External USB-C OTG monitor-capable Wi-Fi adapters (`wlx*`, `type=linuxwifi`)
        while protecting onboard management `wlan0`
      * External USB-C RTL-SDR dongles (`type=rtl433` when `rtl_433` +
        `kismet_cap_sdr_rtl433` are available, or `type=rtladsb` when
        `kismet_cap_sdr_rtladsb` is available)
  - Opt-in active discovery source (`--enable-bluetooth` / `--bt-iface hci0`):
      * Onboard Bluetooth 5.2 / BLE (`hci0` via `type=linuxbluetooth`). Note that
        Kismet's `linuxbluetooth` datasource initiates standard Linux HCI
        discovery scans (active Bluetooth inquiry/LE scan), so it is opt-in to
        keep default operation strictly zero-transmit.
  - Onboard GNSS (`gnss-ctl` NMEA TCP bridge — Pixel GS101 BCM47765 & Qualcomm QMI LOC)

Renders `/etc/kismet/kismet_site.conf` bound to `127.0.0.1` by default (safe
first-boot admin enrollment via SSH tunnel) and strictly in metadata + defensive
WIDS mode (`log_types=kismet`, `kis_log_packets=false`, `dot11_keep_eapol=false`
— no raw packet capture or EAPOL handshake caching).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import fnmatch
import hashlib
import http.client
import json
import os
import pathlib
import re
import secrets
import select
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Sequence

DEFAULT_DEVICE_CONF = pathlib.Path("/etc/headless-phone/device.conf")
DEFAULT_NET_SYSFS = pathlib.Path("/sys/class/net")
DEFAULT_BT_SYSFS = pathlib.Path("/sys/class/bluetooth")
DEFAULT_USB_SYSFS = pathlib.Path("/sys/bus/usb/devices")
DEFAULT_STATE_DIR = pathlib.Path("/var/lib/headless-kismet")
DEFAULT_GNSS_TTY = pathlib.Path("/dev/ttyBCM")
DEFAULT_SYSFS_ROOT = pathlib.Path("/sys")
DEFAULT_ROOT = pathlib.Path("/")

DEFAULT_HTTPD_BIND = "127.0.0.1"
DEFAULT_HTTPD_PORT = 2501
DEFAULT_GNSS_PORT = 10110
MAX_OVERRIDE_DIR_FILES = 256

# Drivers for onboard phone Wi-Fi chips used for management SSH/Web UI
# (never auto-claimed for monitor mode).
ONBOARD_WIFI_DRIVERS = frozenset(
    {
        "ath11k_pci",
        "bcmdhd",
        "dhd",
        "exynos-wifi",
        "wlan",
    }
)

# Well-known RTL2832U RTL-SDR USB VID:PID pairs (lowercase hex).
RTLSDR_USB_IDS = frozenset(
    {
        ("0bda", "2832"),
        ("0bda", "2838"),
        ("0ccd", "00a9"),
        ("0ccd", "00b3"),
        ("0ccd", "00d3"),
        ("0ccd", "00d7"),
        ("0ccd", "00e0"),
        ("185b", "0620"),
        ("1b80", "d393"),
        ("1b80", "d3a4"),
        ("1d19", "1101"),
        ("1d19", "1102"),
        ("1d19", "1103"),
        ("1f4d", "b803"),
        ("1f4d", "c803"),
        ("1f4d", "d286"),
        ("1f4d", "d803"),
    }
)

VALID_IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")
VALID_HCI_RE = re.compile(r"^hci[0-9]+$")
VALID_LOG_DIR_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
VALID_SDR_MODES = ("off", "auto", "rtl433", "rtladsb")
VALID_GPS_MODES = ("auto", "off", "gnss", "pixel-gnss", "gpsd")


@dataclasses.dataclass(frozen=True)
class WifiInterfaceInfo:
    name: str
    phy: str | None
    driver: str | None
    is_usb: bool
    is_onboard_mgmt: bool
    supports_monitor: bool | None


@dataclasses.dataclass(frozen=True)
class RtlSdrInfo:
    usb_path: str
    vid: str
    pid: str
    product: str


def _read_text(path: pathlib.Path) -> str | None:
    try:
        raw = path.read_bytes().decode("utf-8", errors="replace").strip()
    except OSError:
        return None
    return raw if raw else None


def _which_tool(name: str, override: str | None = None) -> str | None:
    if override is not None:
        return override if override else None
    return shutil.which(name) or shutil.which(name, path="/usr/sbin:/sbin:/usr/bin:/usr/local/bin")


def sanitize_conf_value(value: str, field_name: str) -> str:
    """Reject control characters, newlines, or empty strings in kismet conf values."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name} contains invalid control characters")
    return cleaned


def validate_iface_name(name: str, *, kind: str = "interface", max_len: int = 32) -> str:
    cleaned = sanitize_conf_value(name, kind)
    if (
        len(cleaned) > max_len
        or cleaned in (".", "..")
        or cleaned.startswith("-")
        or not VALID_IFACE_RE.match(cleaned)
    ):
        raise ValueError(f"invalid {kind} name: {name!r}")
    return cleaned


_NMEA_HEX2_RE = re.compile(r"^[0-9A-Fa-f]{2}$")


def verify_nmea_checksum(line: str) -> str | None:
    """Validate strict ASCII NMEA 0183 `$...*HH` checksum and return sentence body or None."""
    s = line.strip()
    if not s.startswith("$") or "*" not in s:
        return None
    body, csum = s[1:].rsplit("*", 1)
    if not body or not _NMEA_HEX2_RE.match(csum):
        return None
    try:
        body_bytes = body.encode("ascii")
    except UnicodeEncodeError:
        return None
    calc = 0
    for b in body_bytes:
        calc ^= b
    return body if calc == int(csum, 16) else None


class SignalSafeWake:
    """Self-pipe wake primitive safe to trigger from both signal handlers and worker threads."""

    def __init__(self) -> None:
        self._r, self._w = os.pipe()
        try:
            os.set_blocking(self._r, False)
            os.set_blocking(self._w, False)
        except BaseException:
            self.close()
            raise

    @property
    def read_fd(self) -> int:
        return self._r

    def set(self) -> None:
        try:
            os.write(self._w, b"\x01")
        except OSError:
            pass

    def wait(self, timeout: float) -> bool:
        try:
            ready, _, _ = select.select([self._r], [], [], max(0.0, timeout))
        except (InterruptedError, OSError, ValueError):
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
        for attr in ("_r", "_w"):
            fd = getattr(self, attr, -1)
            if fd >= 0:
                setattr(self, attr, -1)
                try:
                    os.close(fd)
                except OSError:
                    pass


def wait_interruptible(seconds: float, wake_fd: int, is_stopped: Callable[[], bool]) -> None:
    """Sleep up to `seconds` while waking immediately on wake_fd or is_stopped()."""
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


def validate_bind_address(addr: str) -> str:
    cleaned = sanitize_conf_value(addr, "bind_address")
    if cleaned in ("0.0.0.0", "::", "localhost"):
        return cleaned
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, cleaned)
            return cleaned
        except OSError:
            continue
    raise ValueError(f"invalid bind address: {addr!r}")


def validate_port(port: int, field_name: str = "port") -> int:
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        raise ValueError(f"{field_name} must be an integer in 1..65535, got {port!r}")
    return port


def validate_log_dir(path_str: str) -> str:
    """Validate that log_prefix is a safe absolute path with no shell/systemd metacharacters."""
    cleaned = sanitize_conf_value(path_str, "log_dir")
    if not VALID_LOG_DIR_RE.match(cleaned):
        raise ValueError(f"invalid log_dir path (must be absolute safe path): {path_str!r}")
    if ".." in pathlib.PurePosixPath(cleaned).parts:
        raise ValueError(f"log_dir cannot contain '..' segments: {path_str!r}")
    return cleaned


def detect_device_info(
    device_conf: pathlib.Path = DEFAULT_DEVICE_CONF,
    dt_model: pathlib.Path = pathlib.Path("/proc/device-tree/model"),
) -> dict[str, str]:
    """Read device metadata from /etc/headless-phone/device.conf or DT fallback."""
    info = {
        "codename": "generic",
        "name": socket.gethostname() or "headless-phone",
        "soc": "unknown",
    }
    if device_conf.is_file():
        text = _read_text(device_conf) or ""
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key == "DEVICE_CODENAME" and val:
                info["codename"] = val
            elif key == "DEVICE_NAME" and val:
                info["name"] = val
            elif key == "DEVICE_SOC" and val:
                info["soc"] = val
    elif dt_model.is_file():
        model = (_read_text(dt_model) or "").replace("\x00", "").strip()
        if model:
            info["name"] = model
    return info


def discover_bluetooth_sources(bt_sysfs: pathlib.Path = DEFAULT_BT_SYSFS) -> list[str]:
    """Return sorted Linux HCI interface names (e.g. ['hci0'])."""
    if not bt_sysfs.is_dir():
        return []
    found: list[str] = []
    for entry in sorted(bt_sysfs.iterdir()):
        if VALID_HCI_RE.match(entry.name):
            found.append(entry.name)
    return found


def parse_iw_phy_supports_monitor(iw_output: str) -> bool:
    """Parse `iw phy <phy> info` output and return True if monitor mode is supported."""
    in_modes = False
    for raw_line in iw_output.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("Supported interface modes:"):
            in_modes = True
            continue
        if in_modes:
            if stripped.startswith("* "):
                mode = stripped[2:].strip().lower()
                if mode == "monitor":
                    return True
            elif stripped and not raw_line.startswith(("\t\t", "        ")):
                in_modes = False
    return False


def _default_iw_phy_info(phy: str) -> str | None:
    iw_bin = _which_tool("iw")
    if not iw_bin:
        return None
    try:
        proc = subprocess.run(
            [iw_bin, "phy", phy, "info"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def discover_wifi_interfaces(
    net_sysfs: pathlib.Path = DEFAULT_NET_SYSFS,
    iw_phy_runner: Callable[[str], str | None] | None = _default_iw_phy_info,
) -> list[WifiInterfaceInfo]:
    """Inspect all Linux wireless network interfaces and classify USB vs onboard."""
    if not net_sysfs.is_dir():
        return []
    results: list[WifiInterfaceInfo] = []
    for entry in sorted(net_sysfs.iterdir()):
        name = entry.name
        if not VALID_IFACE_RE.match(name):
            continue
        is_wireless = (entry / "wireless").is_dir() or (entry / "phy80211").exists()
        if not is_wireless:
            continue

        phy: str | None = None
        phy_link = entry / "phy80211"
        if phy_link.exists():
            phy_name = _read_text(phy_link / "name")
            if phy_name:
                phy = phy_name
            else:
                try:
                    phy = phy_link.resolve().name
                except OSError:
                    phy = None

        driver: str | None = None
        driver_link = entry / "device" / "driver"
        if driver_link.exists():
            try:
                driver = driver_link.resolve().name
            except OSError:
                driver = None

        is_usb = name.startswith("wlx")
        if not is_usb:
            dev_path = entry / "device"
            subsys_link = dev_path / "subsystem"
            try:
                if subsys_link.exists() and subsys_link.resolve().name == "usb":
                    is_usb = True
            except OSError:
                pass
            if not is_usb and dev_path.exists():
                try:
                    resolved = str(dev_path.resolve())
                    if "/usb" in resolved:
                        is_usb = True
                except OSError:
                    pass

        is_onboard_mgmt = (
            name == "wlan0"
            or (driver is not None and driver in ONBOARD_WIFI_DRIVERS)
            or not is_usb
        )

        supports_monitor: bool | None = None
        if phy and iw_phy_runner is not None:
            iw_out = iw_phy_runner(phy)
            if iw_out is not None:
                supports_monitor = parse_iw_phy_supports_monitor(iw_out)

        results.append(
            WifiInterfaceInfo(
                name=name,
                phy=phy,
                driver=driver,
                is_usb=is_usb,
                is_onboard_mgmt=is_onboard_mgmt,
                supports_monitor=supports_monitor,
            )
        )
    return results


def discover_rtlsdr_devices(usb_sysfs: pathlib.Path = DEFAULT_USB_SYSFS) -> list[RtlSdrInfo]:
    """Detect attached RTL2832U RTL-SDR USB dongles via sysfs VID/PID."""
    if not usb_sysfs.is_dir():
        return []
    found: list[RtlSdrInfo] = []
    for entry in sorted(usb_sysfs.iterdir()):
        vid = _read_text(entry / "idVendor")
        pid = _read_text(entry / "idProduct")
        if not vid or not pid:
            continue
        pair = (vid.lower(), pid.lower())
        if pair in RTLSDR_USB_IDS:
            product = _read_text(entry / "product") or f"RTL-SDR ({pair[0]}:{pair[1]})"
            found.append(RtlSdrInfo(usb_path=entry.name, vid=pair[0], pid=pair[1], product=product))
    return found


def _find_qcom_mpss_remoteproc(sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT) -> pathlib.Path | None:
    rproc_dir = sysfs_root / "class" / "remoteproc"
    if not rproc_dir.is_dir():
        return None
    for rp in sorted(rproc_dir.glob("remoteproc*"), key=lambda p: _natural_sort_key(p.name)):
        name = (_read_text(rp / "name") or "").lower()
        fw = (_read_text(rp / "firmware") or "").lower()
        compat = (_read_text(rp / "device" / "of_node" / "compatible") or "").lower()
        label = (_read_text(rp / "device" / "of_node" / "label") or "").lower()
        if any(tok in field for tok in ("mpss", "modem") for field in (name, fw, compat, label)):
            return rp
    return None


def _qcom_mpss_gnss_ready(
    mpss_rp: pathlib.Path,
    *,
    sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
    root: pathlib.Path = DEFAULT_ROOT,
    rmtfs_bin: str | None = None,
    tqftpserv_bin: str | None = None,
) -> bool:
    compat = (_read_text(mpss_rp / "device" / "of_node" / "compatible") or "").lower()
    requires_ipa = "sm8450" in compat

    def _ipa_is_bound() -> bool:
        ipa_drv = sysfs_root / "bus" / "platform" / "drivers" / "ipa"
        if not ipa_drv.is_dir():
            return False
        try:
            return any(
                e.name not in ("bind", "unbind", "uevent", "module") and (e.is_dir() or e.is_symlink())
                for e in ipa_drv.iterdir()
            )
        except OSError:
            return False

    state = (_read_text(mpss_rp / "state") or "").lower()
    if state == "running":
        # Running MPSS is ready for QMI LOC; SM8450 additionally requires AP IPA to keep MPSS alive.
        if requires_ipa and not _ipa_is_bound():
            return False
        return True
    fw = _read_text(mpss_rp / "firmware") or ""
    fw_rel = pathlib.PurePosixPath(fw) if fw else None
    fw_ok = False
    if fw_rel is not None and not fw_rel.is_absolute() and ".." not in fw_rel.parts and fw_rel.parts:
        fw_ok = any(
            cand.is_file()
            for cand in (
                root / "lib" / "firmware" / "updates" / fw_rel,
                root / "lib" / "firmware" / fw_rel,
                root / "usr" / "lib" / "firmware" / "updates" / fw_rel,
                root / "usr" / "lib" / "firmware" / fw_rel,
            )
        )
    if not fw_ok:
        return False
    if requires_ipa and not _ipa_is_bound():
        return False
    return bool(_which_tool("rmtfs", rmtfs_bin)) and bool(_which_tool("tqftpserv", tqftpserv_bin))


def _slsi_gnss_ready(
    *,
    sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
    root: pathlib.Path = DEFAULT_ROOT,
) -> bool:
    if not (root / "dev" / "gnss_ipc").exists():
        return False
    if not (
        (root / "vendor" / "bin" / "hw" / "gnssd").is_file()
        and (root / "vendor" / "etc" / "gnss" / "gps.cfg").is_file()
    ):
        return False
    modem_state = (_read_text(sysfs_root / "devices" / "platform" / "cpif" / "modem_state") or "").upper()
    return modem_state == "ONLINE"


def detect_onboard_gnss(
    *,
    gnss_tty: pathlib.Path = DEFAULT_GNSS_TTY,
    sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
    root: pathlib.Path = DEFAULT_ROOT,
    gnss_ctl_bin: str | None = None,
    rmtfs_bin: str | None = None,
    tqftpserv_bin: str | None = None,
) -> tuple[bool, str | None]:
    """Detect onboard GNSS support across Pixel GS101 (BCM47765), Tensor G5 (SLSI), and Qualcomm (QMI LOC)."""
    ctl = _which_tool("gnss-ctl", gnss_ctl_bin)
    if not ctl:
        return False, None
    if gnss_tty.exists():
        return True, "bcm47765"
    if _slsi_gnss_ready(sysfs_root=sysfs_root, root=root):
        return True, "slsi-gnssif"
    mpss_rp = _find_qcom_mpss_remoteproc(sysfs_root)
    if mpss_rp is not None and _qcom_mpss_gnss_ready(
        mpss_rp,
        sysfs_root=sysfs_root,
        root=root,
        rmtfs_bin=rmtfs_bin,
        tqftpserv_bin=tqftpserv_bin,
    ):
        return True, "qmi-loc"
    return False, None


def detect_hardware_summary(
    *,
    device_conf: pathlib.Path = DEFAULT_DEVICE_CONF,
    net_sysfs: pathlib.Path = DEFAULT_NET_SYSFS,
    bt_sysfs: pathlib.Path = DEFAULT_BT_SYSFS,
    usb_sysfs: pathlib.Path = DEFAULT_USB_SYSFS,
    gnss_tty: pathlib.Path = DEFAULT_GNSS_TTY,
    sysfs_root: pathlib.Path = DEFAULT_SYSFS_ROOT,
    root: pathlib.Path = DEFAULT_ROOT,
    iw_phy_runner: Callable[[str], str | None] | None = _default_iw_phy_info,
    gnss_ctl_bin: str | None = None,
    rmtfs_bin: str | None = None,
    tqftpserv_bin: str | None = None,
    rtl433_bin: str | None = None,
    cap_rtl433_bin: str | None = None,
    cap_rtladsb_bin: str | None = None,
) -> dict[str, Any]:
    """Build a complete JSON-serializable hardware capability summary."""
    dev = detect_device_info(device_conf=device_conf)
    bt_ifaces = discover_bluetooth_sources(bt_sysfs=bt_sysfs)
    wifi_ifaces = discover_wifi_interfaces(net_sysfs=net_sysfs, iw_phy_runner=iw_phy_runner)
    usb_monitor_wifi = [
        w.name
        for w in wifi_ifaces
        if w.is_usb and not w.is_onboard_mgmt and (w.supports_monitor is not False)
    ]
    rtlsdr = discover_rtlsdr_devices(usb_sysfs=usb_sysfs)
    gnss_avail, gnss_backend = detect_onboard_gnss(
        gnss_tty=gnss_tty,
        sysfs_root=sysfs_root,
        root=root,
        gnss_ctl_bin=gnss_ctl_bin,
        rmtfs_bin=rmtfs_bin,
        tqftpserv_bin=tqftpserv_bin,
    )
    has_rtl433 = bool(_which_tool("rtl_433", rtl433_bin))
    has_cap_rtl433 = bool(_which_tool("kismet_cap_sdr_rtl433", cap_rtl433_bin))
    has_cap_rtladsb = bool(_which_tool("kismet_cap_sdr_rtladsb", cap_rtladsb_bin))
    return {
        "device": dev,
        "bluetooth_interfaces": bt_ifaces,
        "wifi_interfaces": [dataclasses.asdict(w) for w in wifi_ifaces],
        "auto_wifi_sources": usb_monitor_wifi,
        "rtlsdr_devices": [dataclasses.asdict(r) for r in rtlsdr],
        "has_rtl_433": has_rtl433,
        "has_cap_rtl433": has_cap_rtl433,
        "has_cap_rtladsb": has_cap_rtladsb,
        "gnss_available": gnss_avail,
        "gnss_backend": gnss_backend,
        "pixel_gnss_available": gnss_backend == "bcm47765",
    }


def render_kismet_site_conf(
    *,
    device_codename: str = "generic",
    device_name: str = "headless-phone",
    bind_address: str = DEFAULT_HTTPD_BIND,
    port: int = DEFAULT_HTTPD_PORT,
    log_dir: pathlib.Path = DEFAULT_STATE_DIR / "logs",
    bluetooth_ifaces: Sequence[str] = (),
    wifi_ifaces: Sequence[str] = (),
    sdr_mode: str = "off",
    sdr_count: int = 0,
    gps_mode: str = "off",
    gnss_port: int = DEFAULT_GNSS_PORT,
    admin_user: str | None = None,
    admin_password: str | None = None,
) -> str:
    """Render a metadata/WIDS-only /etc/kismet/kismet_site.conf."""
    codename = re.sub(r"[^A-Za-z0-9._-]+", "-", sanitize_conf_value(device_codename, "device_codename"))
    dev_desc = sanitize_conf_value(device_name, "device_name")
    bind = validate_bind_address(bind_address)
    httpd_port = validate_port(port, "port")
    gps_tcp_port = validate_port(gnss_port, "gnss_port")
    log_prefix = validate_log_dir(str(log_dir))

    if sdr_mode not in VALID_SDR_MODES:
        raise ValueError(f"unsupported sdr_mode: {sdr_mode!r}")
    if gps_mode not in VALID_GPS_MODES:
        raise ValueError(f"unsupported gps_mode: {gps_mode!r}")
    if (admin_user is None) != (admin_password is None):
        raise ValueError("admin_user and admin_password must either both be set or both omitted")

    bt_list: list[str] = []
    for hci in bluetooth_ifaces:
        cleaned = validate_iface_name(hci, kind="bluetooth interface")
        if not VALID_HCI_RE.match(cleaned):
            raise ValueError(f"invalid Bluetooth HCI interface: {hci!r}")
        if cleaned not in bt_list:
            bt_list.append(cleaned)

    wifi_list: list[str] = []
    for w in wifi_ifaces:
        cleaned = validate_iface_name(w, kind="wifi interface")
        if cleaned not in wifi_list:
            wifi_list.append(cleaned)

    lines: list[str] = [
        "# Generated by headless-phone examples/kismet/setup.sh",
        "# Mode: Passive RF device inventory & defensive WIDS (metadata only)",
        "#",
        "# Edit safely or regenerate with:",
        "#   sudo bash examples/kismet/setup.sh --force-config ...",
        "",
        f"server_name=headless-phone-{codename}",
        f"server_description=headless-phone RF observer & WIDS ({dev_desc})",
        "",
        "# Kismet Web UI & REST API (loopback by default for safe first-boot enrollment)",
        f"httpd_bind_address={bind}",
        f"httpd_port={httpd_port}",
    ]

    if admin_user is not None and admin_password is not None:
        lines.extend(
            [
                f"httpd_username={sanitize_conf_value(admin_user, 'admin_user')}",
                f"httpd_password={sanitize_conf_value(admin_password, 'admin_password')}",
            ]
        )

    lines.extend(
        [
            "",
            "# Metadata & WIDS logging only:",
            "# - Stores device metadata, MACs/OUI vendors, signal stats, and WIDS alerts",
            "# - Disables raw packet payload logging and EAPOL handshake caching",
            f"log_prefix={log_prefix}",
            "log_types=kismet",
            "kis_log_packets=false",
            "kis_log_devices=true",
            "kis_log_alerts=true",
            "kis_log_datasources=true",
            "dot11_keep_eapol=false",
            "",
            "# Capture sources",
        ]
    )

    source_count = 0
    for idx, wiface in enumerate(wifi_list):
        lines.append(
            f"source={wiface}:name=usb-wifi-{idx},type=linuxwifi,ht_channels=true,vht_channels=true"
        )
        source_count += 1

    if sdr_mode in ("rtl433", "rtladsb"):
        count = max(1, int(sdr_count))
        for idx in range(count):
            lines.append(f"source={sdr_mode}-{idx}:name={sdr_mode}-{idx},type={sdr_mode}")
            source_count += 1

    if bt_list:
        lines.append("# Opt-in active Linux HCI Bluetooth/BLE discovery")
        for idx, hci in enumerate(bt_list):
            name = "onboard-bt" if idx == 0 else f"bt-{idx}"
            lines.append(f"source={hci}:name={name},type=linuxbluetooth")
            source_count += 1

    if source_count == 0:
        lines.extend(
            [
                "# No zero-transmit capture sources were auto-detected at setup time.",
                "# Plug in a supported USB-C OTG Wi-Fi / RTL-SDR adapter, or opt in to active",
                "# onboard Bluetooth HCI discovery (--enable-bluetooth), then re-run setup.sh",
                "# with --skip-apt --force-config (or add sources in the Kismet Web UI).",
            ]
        )

    lines.append("")
    if gps_mode == "gnss":
        lines.extend(
            [
                "# Onboard GNSS via kismet-gnss.service (gnss-ctl NMEA 0183 TCP bridge)",
                f"gps=tcp:host=127.0.0.1,port={gps_tcp_port},name=onboard-gnss",
            ]
        )
    elif gps_mode == "pixel-gnss":
        lines.extend(
            [
                "# Pixel GS101 dual-frequency L1+L5 GNSS via kismet-gnss.service",
                f"gps=tcp:host=127.0.0.1,port={gps_tcp_port},name=pixel-gnss",
            ]
        )
    elif gps_mode == "gpsd":
        lines.extend(
            [
                "# Local gpsd daemon",
                "gps=gpsd:host=127.0.0.1,port=2947,name=gpsd",
            ]
        )
    else:
        lines.append("# GPS disabled (not detected or --gps-mode off)")

    lines.append("")
    return "\n".join(lines)


def _parse_source_target(spec: str) -> tuple[str, dict[str, str]]:
    """Split a Kismet `source=iface:k=v,k2=v2` value into (target, opts)."""
    if ":" in spec:
        target, rest = spec.split(":", 1)
    else:
        target, rest = spec, ""
    opts: dict[str, str] = {}
    for item in rest.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
            opts[k.strip().lower()] = v.strip()
    return target.strip(), opts


def _parse_gps_entry(spec: str) -> tuple[str, int | None]:
    """Parse Kismet `gps=type:k=v,...` into (gps_mode, tcp_port_or_None)."""
    gtype, opts = _parse_source_target(spec)
    gtype = gtype.lower()
    if gtype == "tcp":
        port_val: int | None = None
        if "port" in opts:
            try:
                port_val = validate_port(int(opts["port"]), "gps port")
            except ValueError:
                port_val = None
        host = opts.get("host", "")
        name = opts.get("name", "")
        if host in ("127.0.0.1", "localhost"):
            if name == "pixel-gnss":
                return "pixel-gnss", port_val or DEFAULT_GNSS_PORT
            if name == "onboard-gnss" or port_val is not None:
                return "gnss", port_val or DEFAULT_GNSS_PORT
        return "off", None
    if gtype == "gpsd":
        return "gpsd", None
    return "off", None


def _natural_sort_key(name: str) -> list[tuple[int, int | str]]:
    """Natural (numeric-aware) sort key matching Kismet's drop-in ordering."""
    parts = re.split(r"(\d+)", name)
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts if p]


def _read_trusted_conf_file(path: pathlib.Path, *, require_root_owner: bool = True) -> tuple[pathlib.Path, str]:
    """Open a Kismet config file with O_NOFOLLOW|O_NONBLOCK and verify regular file (+ root owner if root)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise OSError(
            exc.errno, f"cannot safely open config {path}: {exc.strerror or exc}", str(path)
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"config path is not a regular file: {path}")
        if require_root_owner and hasattr(os, "geteuid") and os.geteuid() == 0 and st.st_uid != 0:
            raise PermissionError(f"refusing non-root-owned config file while running as root: {path}")
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            fd = -1
            return path.resolve(), fh.read()
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def read_trusted_token(
    path: pathlib.Path,
    *,
    require_root_owner: bool = True,
    max_bytes: int = 4096,
) -> str | None:
    """Read a short Kismet API token safely with O_NOFOLLOW|O_NONBLOCK (returns None on error)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        if require_root_owner and hasattr(os, "geteuid") and os.geteuid() == 0 and st.st_uid != 0:
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            fd = -1
            tok = fh.read(max_bytes).strip()
            return tok if tok else None
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _iter_conf_assignments(
    text: str, *, label: str = "", errors: list[str] | None = None
) -> Any:
    """Yield (lineno, directive, is_append, val) matching Kismet configfile.cc line parsing."""
    for lineno, raw in enumerate(text.splitlines(keepends=True), start=1):
        # Match Kismet 2026-10-R1 configfile.cc (fgets(...) == NULL || feof(configf)):
        # an unterminated final line lacking '\n' is ignored by Kismet.
        if not raw.endswith("\n"):
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        raw_key, val = stripped.split("=", 1)
        is_append = raw_key.endswith("+")
        directive = raw_key[:-1].strip() if is_append else raw_key.strip()
        val = val.strip()
        if not directive:
            if errors is not None:
                errors.append(f"{label}:{lineno}: empty key")
            continue
        if not val:
            continue
        yield lineno, directive, is_append, val


def parse_httpd_auth_credentials(text: str) -> tuple[str, str] | None:
    """Parse non-empty `httpd_username` and `httpd_password` from a Kismet httpd conf.

    Matches Kismet 2026-10-R1 `configfile.cc`:
      - ignores an unterminated final line lacking a trailing newline (`fgets`/`feof`),
      - lowercases directive names (`str_lower`),
      - returns the first assigned value per key (`fetch_opt` reads `cmitr->second[0]`).
    """
    user: str | None = None
    pw: str | None = None
    for _lineno, directive, _is_append, val in _iter_conf_assignments(text):
        k = directive.lower()
        if k == "httpd_username" and user is None:
            user = val
        elif k == "httpd_password" and pw is None:
            pw = val
    if user and pw:
        return user, pw
    return None


def _list_override_dir_files(
    dropin_dir: pathlib.Path,
    *,
    errors: list[str] | None = None,
) -> list[pathlib.Path]:
    """List up to `MAX_OVERRIDE_DIR_FILES` regular `.conf` files in natural sort order.

    Matches Kismet 2026-10-R1 `configfile.cc#L236-L283`: skips hidden dotfiles and
    subdirectories named `*.conf` BEFORE applying the 256-file cap, while rejecting
    untrusted symlinks/FIFOs and invalid directory types/ownership.
    """
    try:
        st_dir = os.lstat(dropin_dir)
    except FileNotFoundError:
        return []
    except OSError as exc:
        msg = f"failed inspecting Kismet drop-in directory {dropin_dir}: {exc}"
        if errors is not None:
            errors.append(msg)
            return []
        raise

    if not stat.S_ISDIR(st_dir.st_mode):
        msg = f"Kismet drop-in path is not a real directory: {dropin_dir}"
        if errors is not None:
            errors.append(msg)
            return []
        raise ValueError(msg)

    if hasattr(os, "geteuid") and os.geteuid() == 0 and st_dir.st_uid != 0:
        msg = f"refusing non-root-owned Kismet drop-in directory: {dropin_dir}"
        if errors is not None:
            errors.append(msg)
            return []
        raise PermissionError(msg)

    try:
        names = [n for n in os.listdir(dropin_dir) if not n.startswith(".") and n.endswith(".conf")]
    except OSError as exc:
        msg = f"failed listing Kismet drop-in directory {dropin_dir}: {exc}"
        if errors is not None:
            errors.append(msg)
            return []
        raise

    regular_files: list[pathlib.Path] = []
    for name in sorted(names, key=_natural_sort_key):
        cand = dropin_dir / name
        try:
            st = os.lstat(cand)
        except OSError as exc:
            msg = f"failed inspecting Kismet drop-in {cand}: {exc}"
            if errors is not None:
                errors.append(msg)
                continue
            raise
        if stat.S_ISDIR(st.st_mode):
            # Kismet's stat()/S_ISREG filter skips directories named *.conf before the 256-file cap.
            continue
        if not stat.S_ISREG(st.st_mode):
            msg = f"refusing untrusted non-regular Kismet drop-in: {cand}"
            if errors is not None:
                errors.append(msg)
                continue
            raise ValueError(msg)
        regular_files.append(cand)
    return regular_files[:MAX_OVERRIDE_DIR_FILES]


def _collect_override_files(
    main_path: pathlib.Path,
    *,
    site_d_dir: pathlib.Path | None = None,
    include_site_d: bool = True,
    extra_overrides: Sequence[pathlib.Path] = (),
    errors: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Collect trusted Kismet drop-in override files in natural sort order.

    Rejects invalid directory types (symlinks, regular files, FIFOs), propagates
    directory read errors, and rejects untrusted drop-in files.
    """
    collected: list[tuple[str, str]] = []
    seen: set[pathlib.Path] = {main_path.resolve()} if main_path.exists() else set()
    candidates: list[pathlib.Path] = []
    if include_site_d:
        dropin_dir = site_d_dir if site_d_dir is not None else (main_path.parent / "kismet_site.d")
        candidates.extend(_list_override_dir_files(dropin_dir, errors=errors))
    candidates.extend(extra_overrides)

    for cand in candidates:
        try:
            resolved, text = _read_trusted_conf_file(cand)
        except (OSError, ValueError, PermissionError) as exc:
            msg = f"untrusted or unreadable Kismet override {cand}: {exc}"
            if errors is not None:
                errors.append(msg)
                continue
            raise
        if resolved in seen:
            continue
        seen.add(resolved)
        collected.append((str(cand), text))
    return collected


def _resolve_include_matches(
    target_str: str,
    conf_dir: pathlib.Path,
    *,
    errors: list[str] | None = None,
) -> list[pathlib.Path]:
    expanded = target_str.replace("%E", str(conf_dir))
    inc_path = pathlib.Path(expanded)
    if not inc_path.is_absolute():
        inc_path = conf_dir / inc_path
    if any(ch in expanded for ch in "*?["):
        parent = inc_path.parent
        pattern = inc_path.name
        try:
            st_parent = os.lstat(parent)
        except FileNotFoundError:
            return []
        except OSError as exc:
            if errors is not None:
                errors.append(f"failed inspecting include directory {parent}: {exc}")
            return []
        if not stat.S_ISDIR(st_parent.st_mode):
            if errors is not None:
                errors.append(f"include directory is not a real directory: {parent}")
            return []
        try:
            allow_dot = pattern.startswith(".")
            names = [
                n
                for n in os.listdir(parent)
                if (allow_dot or not n.startswith(".")) and fnmatch.fnmatchcase(n, pattern)
            ]
        except OSError as exc:
            if errors is not None:
                errors.append(f"failed listing include directory {parent}: {exc}")
            return []
        return [parent / n for n in sorted(names, key=_natural_sort_key)]
    try:
        os.lstat(inc_path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if errors is not None:
            errors.append(f"failed inspecting include {inc_path}: {exc}")
        return []
    return [inc_path]


def _parse_single_conf_layer(
    label: str,
    text: str,
    *,
    conf_dir: pathlib.Path | None,
    active_stack: frozenset[pathlib.Path],
    override_queue: list[list[tuple[str, str, pathlib.Path | None]]],
    depth: int = 0,
    errors: list[str],
) -> list[tuple[str, int, str, bool, str]]:
    """Parse one config file (expanding inline includes; queueing opt_override groups FIFO)."""
    if depth > 8:
        errors.append(f"{label}: include recursion limit exceeded")
        return []
    entries: list[tuple[str, int, str, bool, str]] = []

    for lineno, directive, is_append, val in _iter_conf_assignments(text, label=label, errors=errors):
        # Match Kismet 2026-10-R1 configfile.cc (L156-L179): include/override directives are
        # matched case-sensitively BEFORE lowercasing regular setting keys.
        # Do NOT skip an opt_override target merely because an earlier include= parsed it:
        # Kismet re-loads override targets in override order so later opt_override wins.
        if directive == "opt_override" and conf_dir is not None:
            # Queue all files matched by this opt_override directive as a single override
            # layer in FIFO order (matching Kismet configfile.cc L268-L300).
            group: list[tuple[str, str, pathlib.Path | None]] = []
            group_seen: set[pathlib.Path] = set()
            for mp in _resolve_include_matches(val, conf_dir, errors=errors):
                try:
                    resolved, sub_text = _read_trusted_conf_file(mp)
                except (OSError, ValueError, PermissionError) as exc:
                    errors.append(f"{label}:{lineno}: {exc}")
                    continue
                if resolved in group_seen:
                    continue
                group_seen.add(resolved)
                group.append((str(mp), sub_text, resolved))
            if group:
                override_queue.append(group)
            continue

        if directive == "opt_override_dir" and conf_dir is not None:
            expanded = val.replace("%E", str(conf_dir))
            dir_path = pathlib.Path(expanded)
            if not dir_path.is_absolute():
                dir_path = conf_dir / dir_path
            for mp in _list_override_dir_files(dir_path, errors=errors):
                try:
                    resolved, sub_text = _read_trusted_conf_file(mp)
                except (OSError, ValueError, PermissionError) as exc:
                    errors.append(f"{label}:{lineno}: {exc}")
                    continue
                override_queue.append([(str(mp), sub_text, resolved)])
            continue

        if directive in ("include", "opt_include") and conf_dir is not None:
            matches = _resolve_include_matches(val, conf_dir, errors=errors)
            if directive == "include" and not matches:
                errors.append(f"{label}:{lineno}: required include not found: {val}")
            for mp in matches:
                try:
                    resolved, sub_text = _read_trusted_conf_file(mp)
                except (OSError, ValueError, PermissionError) as exc:
                    errors.append(f"{label}:{lineno}: {exc}")
                    continue
                if resolved in active_stack:
                    errors.append(f"{label}:{lineno}: cyclic include of {mp}")
                    continue
                entries.extend(
                    _parse_single_conf_layer(
                        str(mp),
                        sub_text,
                        conf_dir=conf_dir,
                        active_stack=active_stack | {resolved},
                        override_queue=override_queue,
                        depth=depth + 1,
                        errors=errors,
                    )
                )
            continue

        entries.append((label, lineno, directive.lower(), is_append, val))
    return entries


def validate_site_conf_text(
    text: str,
    *,
    extra_texts: Sequence[tuple[str, str]] = (),
    conf_dir: pathlib.Path | None = None,
    main_label: str = "kismet_site.conf",
    initial_seen: Sequence[pathlib.Path] = (),
    mgmt_wifi_ifaces: Sequence[str] = ("wlan0",),
    allow_mgmt_wifi: bool = False,
    strict_passive: bool = False,
    initial_errors: Sequence[str] = (),
) -> dict[str, Any]:
    """Parse and validate kismet.conf or kismet_site.conf (plus FIFO overrides & drop-ins)."""
    # Match Kismet 2026-10-R1 configfile.cc uniformly: every key maps to a vector of
    # values keyed by lowercase directive name; override layers replace earlier layers
    # whenever ANY non-append '=' assignment appears for that key within the layer;
    # scalar `fetch_opt(k)` returns `config_map[k][0]` (the FIRST element).
    config_map: dict[str, list[str]] = {}
    errors: list[str] = list(initial_errors)
    warnings: list[str] = []
    root_stack = frozenset(initial_seen)

    # Kismet's kismet.conf loads kismet_site.conf followed by kismet_site.d via
    # opt_override_dir (each drop-in file is its own override layer); explicit
    # wildcard opt_override=*.conf directives append one grouped layer to the FIFO queue.
    # When validating root `kismet.conf`, `extra_texts` (--extra-override) apply AFTER
    # kismet.conf's own opt_override/opt_override_dir layers; when validating standalone
    # `kismet_site.conf`, `extra_texts` represents pre-queued kismet_site.d drop-ins.
    is_root_kismet_conf = pathlib.Path(main_label).name == "kismet.conf"
    extra_layers: list[list[tuple[str, str, pathlib.Path | None]]] = [
        [(lbl, body, None)] for lbl, body in extra_texts
    ]
    override_queue: list[list[tuple[str, str, pathlib.Path | None]]] = (
        [] if is_root_kismet_conf else extra_layers
    )
    pending_extras: list[list[tuple[str, str, pathlib.Path | None]]] = (
        extra_layers if is_root_kismet_conf else []
    )

    def _apply_layer(
        group: list[tuple[str, str, pathlib.Path | None]], *, is_override: bool
    ) -> None:
        layer_vals: dict[str, list[str]] = {}
        layer_replace: dict[str, bool] = {}

        for label, body, resolved_path in group:
            layer_stack = (
                frozenset({resolved_path})
                if is_override and resolved_path is not None
                else (root_stack | ({resolved_path} if resolved_path is not None else set()))
            )
            parsed = _parse_single_conf_layer(
                label,
                body,
                conf_dir=conf_dir,
                active_stack=layer_stack,
                override_queue=override_queue,
                errors=errors,
            )
            for _src_label, _lineno, key, is_append, val in parsed:
                layer_vals.setdefault(key, []).append(val)
                if is_override and not is_append:
                    layer_replace[key] = True

        for key, vals in layer_vals.items():
            if layer_replace.get(key, False):
                config_map[key] = vals
            else:
                config_map.setdefault(key, []).extend(vals)

    _apply_layer([(main_label, text, next(iter(initial_seen), None))], is_override=False)

    override_steps = 0
    max_override_steps = 512
    for phase in (override_queue, pending_extras):
        while phase:
            if phase is pending_extras:
                override_queue.append(phase.pop(0))
            while override_queue:
                override_steps += 1
                if override_steps > max_override_steps:
                    errors.append("Kismet opt_override recursion/layer limit exceeded")
                    override_queue.clear()
                    pending_extras.clear()
                    break
                _apply_layer(override_queue.pop(0), is_override=True)

    def fetch_opt(key: str, default: str = "") -> str:
        vals = config_map.get(key.lower())
        if not vals or not vals[0]:
            return default
        return vals[0]

    sources = list(config_map.get("source", []))
    gps_entries = list(config_map.get("gps", []))
    log_types_joined = ",".join(config_map.get("log_types", []))

    httpd_port = DEFAULT_HTTPD_PORT
    raw_port = fetch_opt("httpd_port")
    if raw_port:
        try:
            httpd_port = validate_port(int(raw_port), "httpd_port")
        except ValueError as exc:
            errors.append(str(exc))

    # Kismet 2026-10-R1 (kis_net_beast_httpd.cc) defaults httpd_bind_address to 0.0.0.0 when omitted.
    bind_address = fetch_opt("httpd_bind_address", "0.0.0.0")
    try:
        bind_address = validate_bind_address(bind_address)
    except ValueError as exc:
        errors.append(str(exc))

    log_dir = fetch_opt("log_prefix", str(DEFAULT_STATE_DIR / "logs"))
    try:
        log_dir = validate_log_dir(log_dir)
    except ValueError as exc:
        errors.append(str(exc))

    mgmt_set = {m.strip() for m in mgmt_wifi_ifaces if m.strip()}
    wifi_sources: list[str] = []
    bt_sources: list[str] = []
    sdr_sources: list[str] = []
    claimed_mgmt: list[str] = []

    for spec in sources:
        target, opts = _parse_source_target(spec)
        stype = opts.get("type", "").lower()
        if stype == "linuxbluetooth" or VALID_HCI_RE.match(target):
            bt_sources.append(target)
        elif stype in ("rtl433", "rtladsb", "rtlamr") or target.startswith(("rtl433", "rtladsb", "rtlamr")):
            sdr_sources.append(stype or target.split("-", 1)[0])
        else:
            wifi_sources.append(target)
            if target in mgmt_set:
                claimed_mgmt.append(target)

    if claimed_mgmt and not allow_mgmt_wifi:
        errors.append(
            f"config claims onboard management Wi-Fi interface(s) {claimed_mgmt} "
            f"(pass --allow-mgmt-wifi to permit)"
        )

    passive_violations: list[str] = []
    # Match upstream Kismet 2026-10-R1 fetch_opt_bool(..., true) + string_to_bool() defaults:
    # both kis_log_packets and dot11_keep_eapol default to true unless explicitly "false"/"f".
    kis_log_packets_val = fetch_opt("kis_log_packets").strip().lower()
    if kis_log_packets_val not in ("false", "f"):
        if kis_log_packets_val:
            passive_violations.append(f"kis_log_packets={kis_log_packets_val} enables raw packet storage")
        else:
            passive_violations.append("kis_log_packets is unset (Kismet defaults to true, enabling raw packet storage)")
    dot11_keep_eapol_val = fetch_opt("dot11_keep_eapol").strip().lower()
    if dot11_keep_eapol_val not in ("false", "f"):
        if dot11_keep_eapol_val:
            passive_violations.append(f"dot11_keep_eapol={dot11_keep_eapol_val} caches EAPOL handshakes in RAM")
        else:
            passive_violations.append("dot11_keep_eapol is unset (Kismet defaults to true, caching EAPOL handshakes in RAM)")
    if "pcapng" in log_types_joined.lower():
        passive_violations.append("log_types includes pcapng raw packet capture")

    if strict_passive:
        errors.extend(passive_violations)
    else:
        warnings.extend(passive_violations)

    if not sources:
        warnings.append("no static source= lines configured")

    gps_mode = "off"
    gnss_port = DEFAULT_GNSS_PORT
    for entry in gps_entries:
        gm, gp = _parse_gps_entry(entry)
        if gm != "off":
            gps_mode = gm
            if gp is not None:
                gnss_port = gp

    global_user = fetch_opt("httpd_username").strip()
    global_pass = fetch_opt("httpd_password").strip()
    has_global_auth = bool(global_user and global_pass)
    if bool(global_user) != bool(global_pass):
        errors.append("partial global httpd_username/httpd_password causes Kismet to abort on startup")
    httpd_auth_file = fetch_opt("httpd_auth_file", "%h/.kismet/kismet_httpd.conf").strip() or "%h/.kismet/kismet_httpd.conf"

    sensitive_keys = {"httpd_password", "httpd_jwt_key", "httpd_auth"}
    redacted_settings: dict[str, str] = {}
    for k, vals in config_map.items():
        if k in ("source", "gps"):
            continue
        if k in sensitive_keys:
            redacted_settings[k] = "<redacted>"
        elif k == "log_types":
            redacted_settings[k] = ",".join(vals)
        elif vals:
            redacted_settings[k] = vals[0]

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "sources": sources,
        "wifi_sources": wifi_sources,
        "bluetooth_sources": bt_sources,
        "sdr_sources": sdr_sources,
        "claimed_mgmt_wifi": claimed_mgmt,
        "gps": gps_entries,
        "effective": {
            "bind_address": bind_address,
            "port": httpd_port,
            "log_dir": log_dir,
            "gps_mode": gps_mode,
            "gnss_port": gnss_port,
            "has_global_auth": has_global_auth,
            "httpd_auth_file": httpd_auth_file,
        },
        "settings": redacted_settings,
    }


def atomic_write_text(path: pathlib.Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def derive_ap_mac(machine_id_path: pathlib.Path = pathlib.Path("/etc/machine-id")) -> str:
    """Derive a stable locally-administered unicast MAC address for virtual `ap0`."""
    seed = "headless-phone-kismet-ap0"
    try:
        mid = machine_id_path.read_text(encoding="utf-8", errors="replace").strip()
        if mid:
            seed = f"{seed}:{mid}"
    except OSError:
        pass
    digest = bytearray(hashlib.sha256(seed.encode("utf-8")).digest()[:6])
    digest[0] = (digest[0] | 0x02) & 0xFE  # locally administered, unicast
    return ":".join(f"{b:02x}" for b in digest)


def generate_secret_passphrase(length: int = 16) -> str:
    """Generate a URL-safe printable ASCII secret suitable for WPA2-PSK or Kismet admin."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(max(12, length)))


def render_hostapd_conf(
    *,
    ap_iface: str = "ap0",
    ssid: str = "headless-kismet",
    passphrase: str,
    channel: int = 6,
    country_code: str = "US",
) -> str:
    """Render an isolated WPA2-PSK CCMP hostapd.conf for local Web UI access."""
    iface = validate_iface_name(ap_iface, kind="AP interface", max_len=15)
    clean_ssid = sanitize_conf_value(ssid, "ap_ssid")
    if len(clean_ssid.encode("utf-8")) > 32:
        raise ValueError("ap_ssid must be 1..32 bytes")
    if (
        not isinstance(passphrase, str)
        or not (8 <= len(passphrase) <= 63)
        or any(not (0x20 <= ord(ch) <= 0x7E) for ch in passphrase)
    ):
        raise ValueError("ap_passphrase must be 8..63 printable ASCII characters")
    if not isinstance(channel, int) or isinstance(channel, bool) or not (1 <= channel <= 11):
        raise ValueError(f"ap_channel must be in 1..11 (2.4 GHz), got {channel!r}")
    cc = sanitize_conf_value(country_code, "ap_country").upper()
    if not re.fullmatch(r"[A-Z]{2}", cc):
        raise ValueError(f"ap_country must be a 2-letter ISO code (e.g. US, AU), got {country_code!r}")

    return "\n".join(
        [
            "# Generated by headless-phone examples/kismet/setup.sh",
            f"interface={iface}",
            "driver=nl80211",
            f"country_code={cc}",
            "ieee80211d=1",
            f"ssid={clean_ssid}",
            "hw_mode=g",
            f"channel={channel}",
            "ieee80211n=1",
            "wmm_enabled=1",
            "auth_algs=1",
            "ignore_broadcast_ssid=0",
            "wpa=2",
            f"wpa_passphrase={passphrase}",
            "wpa_key_mgmt=WPA-PSK",
            "rsn_pairwise=CCMP",
            "",
        ]
    )


def render_dnsmasq_conf(
    *,
    ap_iface: str = "ap0",
    ap_ip: str = "10.42.0.1",
) -> str:
    """Render an isolated dnsmasq.conf bound strictly to ap_iface (never conflicts with systemd-resolved)."""
    iface = validate_iface_name(ap_iface, kind="AP interface", max_len=15)
    try:
        packed = socket.inet_pton(socket.AF_INET, ap_ip)
    except OSError as exc:
        raise ValueError(f"invalid IPv4 address for ap_ip: {ap_ip!r}") from exc
    octets = list(packed)
    if octets[3] in (0, 255):
        raise ValueError(f"ap_ip cannot be a /24 network or broadcast address: {ap_ip!r}")
    prefix = f"{octets[0]}.{octets[1]}.{octets[2]}"
    dhcp_start = f"{prefix}.10" if octets[3] < 10 or octets[3] > 100 else f"{prefix}.110"
    dhcp_end = f"{prefix}.100" if octets[3] < 10 or octets[3] > 100 else f"{prefix}.200"

    return "\n".join(
        [
            "# Generated by headless-phone examples/kismet/setup.sh",
            f"interface={iface}",
            f"listen-address={ap_ip}",
            "bind-interfaces",
            "except-interface=lo",
            f"dhcp-range={dhcp_start},{dhcp_end},255.255.255.0,12h",
            f"dhcp-option=option:router,{ap_ip}",
            f"dhcp-option=option:dns-server,{ap_ip}",
            f"address=/kismet.local/{ap_ip}",
            "dhcp-leasefile=/run/headless-kismet/dnsmasq.leases",
            "",
        ]
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so API credentials are never forwarded cross-origin."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused ({msg})", headers, fp)


NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _encode_proc_ipv4(ip: str) -> str:
    val = struct.unpack("=I", socket.inet_pton(socket.AF_INET, ip))[0]
    return f"{val:08X}"


def _encode_proc_ipv6(ip: str) -> str:
    words = struct.unpack("=4I", socket.inet_pton(socket.AF_INET6, ip))
    return "".join(f"{w:08X}" for w in words)


def _pid_socket_inodes(pid: int, proc_root: pathlib.Path = pathlib.Path("/proc")) -> set[str]:
    inodes: set[str] = set()
    fd_dir = proc_root / str(pid) / "fd"
    try:
        entries = os.listdir(fd_dir)
    except OSError:
        return inodes
    for entry in entries:
        try:
            target = os.readlink(fd_dir / entry)
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[8:-1])
    return inodes


def verify_local_listener_pid(
    host: str,
    port: int,
    expected_pid: int,
    *,
    exact_bind: bool = False,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> bool:
    """Verify `expected_pid` is the sole local TCP LISTEN socket owner for `(host, port)`.

    Inspects `/proc/<expected_pid>/fd/*` and `/proc/net/tcp{,6}` so Basic credentials
    are never sent to an unrelated process squatting on Kismet's port.

    When `exact_bind=True`, wildcard listeners (`0.0.0.0` / `::`) do NOT satisfy a
    loopback (`127.0.0.1` / `localhost` / `::1`) check and any non-loopback listener on
    `port` causes the loopback check to fail.
    """
    if expected_pid <= 0 or not (1 <= port <= 65535):
        return False
    inodes = _pid_socket_inodes(expected_pid, proc_root=proc_root)
    if not inodes:
        return False

    clean_host = host.strip().strip("[]")
    target_v4: set[str] = set()
    target_v6: set[str] = set()
    loopback_exact = False
    if clean_host in ("localhost", "127.0.0.1", "::1"):
        if exact_bind:
            loopback_exact = True
            target_v4.add(_encode_proc_ipv4("127.0.0.1"))
            target_v6.add(_encode_proc_ipv6("::1"))
            target_v6.add(_encode_proc_ipv6("::ffff:127.0.0.1"))
        else:
            target_v4.add(_encode_proc_ipv4("127.0.0.1"))
            target_v4.add("00000000")
            target_v6.add(_encode_proc_ipv6("::1"))
            target_v6.add(_encode_proc_ipv6("::ffff:127.0.0.1"))
            target_v6.add("0" * 32)
    elif clean_host in ("0.0.0.0", "::"):
        target_v4.add("00000000")
        target_v6.add("0" * 32)
    else:
        try:
            target_v4.add(_encode_proc_ipv4(clean_host))
            target_v6.add(_encode_proc_ipv6(f"::ffff:{clean_host}"))
            if not exact_bind:
                target_v4.add("00000000")
                target_v6.add("0" * 32)
        except OSError:
            try:
                target_v6.add(_encode_proc_ipv6(clean_host))
                if not exact_bind:
                    target_v6.add("0" * 32)
            except OSError:
                return False

    want_port_hex = f"{port:04X}"
    matched_expected = False
    matched_other = False
    matched_non_loopback = False

    def scan_table(table_path: pathlib.Path, valid_addrs: set[str]) -> None:
        nonlocal matched_expected, matched_other, matched_non_loopback
        if not valid_addrs and not loopback_exact:
            return
        try:
            lines = table_path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]
        except OSError:
            return
        for line in lines:
            cols = line.split()
            if len(cols) < 10 or cols[3] != "0A":
                continue
            if ":" not in cols[1]:
                continue
            addr_hex, port_hex = cols[1].split(":", 1)
            if port_hex.upper() != want_port_hex:
                continue
            if addr_hex.upper() not in valid_addrs:
                if loopback_exact:
                    matched_non_loopback = True
                continue
            inode = cols[9]
            if inode in inodes:
                matched_expected = True
            else:
                matched_other = True

    scan_table(proc_root / "net" / "tcp", target_v4)
    scan_table(proc_root / "net" / "tcp6", target_v6)
    return matched_expected and not matched_other and not matched_non_loopback


def _parse_local_url_host_port(kismet_url: str) -> tuple[str, int]:
    parsed = urllib.parse.urlparse(kismet_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, port


def wait_for_listener_pid(
    kismet_url: str,
    expected_pid: int,
    *,
    timeout_s: float = 20.0,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> bool:
    """Wait until `expected_pid` exclusively owns the TCP listener for `kismet_url`."""
    host, port = _parse_local_url_host_port(kismet_url)
    deadline = time.monotonic() + max(0.5, timeout_s)
    while time.monotonic() < deadline:
        if verify_local_listener_pid(host, port, expected_pid, proc_root=proc_root):
            return True
        if not (proc_root / str(expected_pid)).exists():
            return False
        time.sleep(0.25)
    return verify_local_listener_pid(host, port, expected_pid, proc_root=proc_root)


def verify_connected_peer_pid(
    sock: socket.socket,
    expected_pid: int,
    *,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
    wait_s: float = 0.4,
) -> bool:
    """Verify the already-connected TCP peer socket belongs to `expected_pid` before sending credentials.

    Matches the exact ESTABLISHED (`01`) server-side 4-tuple `(raddr:rport -> laddr:lport)`
    in `/proc/net/tcp{,6}` against `/proc/<expected_pid>/fd/*`, eliminating connect-time TOCTOU.
    """
    if expected_pid <= 0:
        return False
    try:
        laddr, lport = sock.getsockname()[:2]
        raddr, rport = sock.getpeername()[:2]
    except OSError:
        return False

    is_v6 = sock.family == socket.AF_INET6
    want_v4_pair: tuple[str, str] | None = None
    want_v6_pair: tuple[str, str] | None = None
    if is_v6:
        want_v6_pair = (f"{_encode_proc_ipv6(raddr)}:{rport:04X}", f"{_encode_proc_ipv6(laddr)}:{lport:04X}")
    else:
        want_v4_pair = (f"{_encode_proc_ipv4(raddr)}:{rport:04X}", f"{_encode_proc_ipv4(laddr)}:{lport:04X}")
        want_v6_pair = (
            f"{_encode_proc_ipv6(f'::ffff:{raddr}')}:{rport:04X}",
            f"{_encode_proc_ipv6(f'::ffff:{laddr}')}:{lport:04X}",
        )

    def find_peer_inode() -> str | None:
        tables = (
            (proc_root / "net" / "tcp", want_v4_pair),
            (proc_root / "net" / "tcp6", want_v6_pair),
        )
        for table_path, pair in tables:
            if pair is None:
                continue
            want_local, want_remote = pair
            try:
                lines = table_path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]
            except OSError:
                continue
            for line in lines:
                cols = line.split()
                if len(cols) < 10 or cols[3] != "01":
                    continue
                if cols[1].upper() == want_local and cols[2].upper() == want_remote:
                    return cols[9]
        return None

    deadline = time.monotonic() + max(0.05, wait_s)
    while True:
        inode = find_peer_inode()
        if inode and inode != "0":
            if inode in _pid_socket_inodes(expected_pid, proc_root=proc_root):
                return True
        if not (proc_root / str(expected_pid)).exists():
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def _local_http_request(
    kismet_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout_s: float = 3.0,
    expected_pid: int | None = None,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> tuple[int, bytes]:
    """Send a direct local HTTP request (no proxy, no redirects) verifying peer PID before writing bytes."""
    parsed = urllib.parse.urlparse(kismet_url)
    if parsed.scheme != "http":
        raise ValueError(f"unsupported local Kismet URL scheme: {parsed.scheme!r}")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        conn.connect()
        if expected_pid is not None:
            assert conn.sock is not None
            if not verify_connected_peer_pid(conn.sock, expected_pid, proc_root=proc_root):
                raise PermissionError(f"connected TCP peer on {host}:{port} does not belong to PID {expected_pid}")
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read(8192)
        if 300 <= resp.status < 400:
            raise urllib.error.HTTPError(f"{kismet_url.rstrip('/')}{path}", resp.status, "redirect refused", resp.headers, None)
        return resp.status, data
    finally:
        conn.close()


def check_kismet_api_token(
    *,
    kismet_url: str = "http://127.0.0.1:2501",
    api_token: str,
    role: str = "any",
    timeout_s: float = 3.0,
    expected_pid: int | None = None,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> tuple[bool, bool]:
    """Check whether an existing Kismet API token is accepted for `role`.

    For `role == "scanreport"`, probes `POST /phy/phy80211/scan/scan_report.cmd`
    (requires `scanreport` or `admin`) AND rejects tokens accepted by
    `GET /session/check_login` (which accepts ONLY `admin`), ensuring least privilege.

    Returns `(valid, reachable)`.
    """
    def _probe(
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        body: bytes | None = None,
    ) -> tuple[int | None, bytes, bool]:
        try:
            st, raw = _local_http_request(
                kismet_url,
                method,
                path,
                headers=headers,
                body=body,
                timeout_s=timeout_s,
                expected_pid=expected_pid,
                proc_root=proc_root,
            )
            return st, raw, True
        except PermissionError:
            raise
        except urllib.error.HTTPError:
            return None, b"", True
        except (http.client.HTTPException, TimeoutError, OSError):
            return None, b"", False

    if role == "scanreport":
        body = json.dumps({"source_uuid": "invalid", "source_name": "role-check", "reports": []}).encode("utf-8")
        status, raw, reachable = _probe(
            "POST",
            "/phy/phy80211/scan/scan_report.cmd",
            headers={
                "Content-Type": "application/json",
                "Cookie": f"KISMET={api_token}",
            },
            body=body,
        )
        if status is None:
            return False, reachable

        err_text = raw.decode("utf-8", errors="replace").lower()
        scan_ok = (200 <= status < 300) or (status == 500 and "invalid source uuid" in err_text)
        if not scan_ok:
            return False, True

        # Reject over-privileged admin tokens: /session/check_login accepts ONLY LOGON_ROLE (admin).
        login_status, _, reachable = _probe(
            "GET",
            "/session/check_login",
            headers={"Cookie": f"KISMET={api_token}"},
        )
        if login_status is None:
            return False, reachable
        return (login_status in (401, 403)), True

    status, _, reachable = _probe(
        "GET",
        "/session/check_session",
        headers={"Cookie": f"KISMET={api_token}"},
    )
    if status is None:
        return False, reachable
    return (200 <= status < 300), True


def _revoke_kismet_api_token(
    *,
    kismet_url: str,
    basic_auth: str,
    token_name: str,
    timeout_s: float = 3.0,
    expected_pid: int | None = None,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> bool:
    body = json.dumps({"name": token_name}, separators=(",", ":")).encode("utf-8")
    try:
        status, _ = _local_http_request(
            kismet_url,
            "POST",
            "/auth/apikey/revoke.cmd",
            headers={
                "Authorization": f"Basic {basic_auth}",
                "Content-Type": "application/json",
            },
            body=body,
            timeout_s=timeout_s,
            expected_pid=expected_pid,
            proc_root=proc_root,
        )
        return 200 <= status < 300
    except PermissionError:
        raise
    except (urllib.error.HTTPError, http.client.HTTPException, TimeoutError, OSError):
        return False


def mint_kismet_api_token(
    *,
    kismet_url: str = "http://127.0.0.1:2501",
    admin_user: str,
    admin_password: str,
    token_name: str = "headless-wifi-scan",
    role: str = "scanreport",
    timeout_s: float = 20.0,
    expected_pid: int | None = None,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> str:
    """Mint a dedicated Kismet API token (default role=scanreport) via local REST API.

    When `expected_pid` is given, verifies the connected TCP peer socket belongs to
    `expected_pid` BEFORE writing Basic credentials on every connection (both generate
    and revoke). If an existing token with `token_name` already exists in Kismet
    (`cannot create duplicate auth`), revokes the stale named token and mints a fresh one.
    """
    basic = base64.b64encode(f"{admin_user}:{admin_password}".encode("utf-8")).decode("ascii")
    body = json.dumps({"name": token_name, "role": role, "duration": 0}, separators=(",", ":")).encode("utf-8")
    host, port = _parse_local_url_host_port(kismet_url)

    deadline = time.monotonic() + max(1.0, timeout_s)
    last_err = "timed out waiting for Kismet REST API"
    revoked_once = False
    while time.monotonic() < deadline:
        if expected_pid is not None:
            if not verify_local_listener_pid(host, port, expected_pid, proc_root=proc_root):
                if not (proc_root / str(expected_pid)).exists():
                    raise RuntimeError(f"expected Kismet PID {expected_pid} exited before listening on {host}:{port}")
                last_err = f"waiting for Kismet PID {expected_pid} to own {host}:{port}"
                time.sleep(0.3)
                continue
        try:
            status, raw_bytes = _local_http_request(
                kismet_url,
                "POST",
                "/auth/apikey/generate.cmd",
                headers={
                    "Authorization": f"Basic {basic}",
                    "Content-Type": "application/json",
                },
                body=body,
                timeout_s=3.0,
                expected_pid=expected_pid,
                proc_root=proc_root,
            )
            raw = raw_bytes.decode("utf-8", errors="replace").strip()
            if 200 <= status < 300:
                if raw.startswith('"') and raw.endswith('"'):
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, str) and parsed.strip():
                            return parsed.strip()
                    except ValueError:
                        pass
                if raw and not raw.startswith("<"):
                    return raw
                last_err = f"unexpected response: {raw[:80]!r}"
            else:
                last_err = f"HTTP {status}" + (f": {raw[:120]}" if raw else "")
                if status in (401, 403):
                    break
                if status == 500 and "duplicate" in raw.lower() and not revoked_once:
                    revoked_once = True
                    if _revoke_kismet_api_token(
                        kismet_url=kismet_url,
                        basic_auth=basic,
                        token_name=token_name,
                        expected_pid=expected_pid,
                        proc_root=proc_root,
                    ):
                        continue
        except PermissionError as exc:
            raise RuntimeError(str(exc)) from exc
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}: {exc.reason}"
            break
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            last_err = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"failed to mint Kismet {role} API token: {last_err}")


def _resolve_plan(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    summary = detect_hardware_summary()
    dev = summary["device"]

    bt_ifaces: list[str]
    if args.no_bluetooth:
        bt_ifaces = []
    elif args.bt_iface:
        bt_ifaces = [validate_iface_name(x, kind="bluetooth interface") for x in args.bt_iface]
    elif args.enable_bluetooth:
        bt_ifaces = list(summary["bluetooth_interfaces"])
    else:
        # Strictly zero-transmit by default: Bluetooth HCI discovery is opt-in.
        bt_ifaces = []

    wifi_map = {w["name"]: w for w in summary["wifi_interfaces"]}
    wifi_ifaces: list[str]
    if args.no_wifi:
        wifi_ifaces = []
    elif args.wifi_iface:
        wifi_ifaces = []
        for raw_iface in args.wifi_iface:
            iface = validate_iface_name(raw_iface, kind="wifi interface")
            info = wifi_map.get(iface)
            is_mgmt = (iface == "wlan0") or (bool(info) and bool(info.get("is_onboard_mgmt")))
            if is_mgmt and not args.allow_mgmt_wifi:
                raise ValueError(
                    f"refusing to claim onboard management Wi-Fi interface {iface!r} "
                    f"(pass --allow-mgmt-wifi if you have wired Ethernet/USB recovery access)"
                )
            wifi_ifaces.append(iface)
    else:
        wifi_ifaces = list(summary["auto_wifi_sources"])

    sdr_mode = args.sdr_mode
    sdr_count = len(summary["rtlsdr_devices"])
    if sdr_mode == "auto":
        if sdr_count > 0 and summary["has_rtl_433"] and summary["has_cap_rtl433"]:
            sdr_mode = "rtl433"
        elif sdr_count > 0 and summary["has_cap_rtladsb"]:
            sdr_mode = "rtladsb"
        else:
            sdr_mode = "off"
    elif sdr_mode == "rtl433":
        if not summary["has_rtl_433"] or not summary["has_cap_rtl433"]:
            raise ValueError(
                "sdr_mode=rtl433 requires both 'rtl_433' and 'kismet_cap_sdr_rtl433' installed"
            )
    elif sdr_mode == "rtladsb":
        if not summary["has_cap_rtladsb"]:
            raise ValueError("sdr_mode=rtladsb requires 'kismet_cap_sdr_rtladsb' installed")

    gps_mode = args.gps_mode
    if gps_mode == "auto":
        gps_mode = "gnss" if summary.get("gnss_available") else "off"

    plan = {
        "device_codename": dev["codename"],
        "device_name": dev["name"],
        "bind_address": args.bind_address,
        "port": args.port,
        "log_dir": str(pathlib.Path(args.log_dir)),
        "bluetooth_ifaces": bt_ifaces,
        "wifi_ifaces": wifi_ifaces,
        "sdr_mode": sdr_mode,
        "sdr_count": sdr_count if sdr_mode != "off" else 0,
        "gps_mode": gps_mode,
        "gnss_port": args.gnss_port,
    }
    return summary, plan


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kismet_config.py",
        description="Auto-detect headless-phone passive radios and render kismet_site.conf",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_det = sub.add_parser("detect", help="Inspect onboard and USB capture radio capabilities")
    p_det.add_argument("--json", action="store_true", help="Emit JSON summary")

    p_ren = sub.add_parser("render", help="Render /etc/kismet/kismet_site.conf")
    p_ren.add_argument("--output", default="-", help="Output path (or '-' for stdout)")
    p_ren.add_argument("--bind-address", default=DEFAULT_HTTPD_BIND)
    p_ren.add_argument("--port", type=int, default=DEFAULT_HTTPD_PORT)
    p_ren.add_argument("--log-dir", default=str(DEFAULT_STATE_DIR / "logs"))
    p_ren.add_argument("--wifi-iface", action="append", default=[], help="Explicit Wi-Fi capture iface (repeatable)")
    p_ren.add_argument("--no-wifi", action="store_true", help="Do not configure Wi-Fi capture sources")
    p_ren.add_argument("--allow-mgmt-wifi", action="store_true", help="Allow claiming onboard wlan0")
    p_ren.add_argument("--enable-bluetooth", action="store_true", help="Opt in to active Linux HCI Bluetooth discovery")
    p_ren.add_argument("--bt-iface", action="append", default=[], help="Explicit Bluetooth HCI iface (opt-in active scan)")
    p_ren.add_argument("--no-bluetooth", action="store_true", help="Explicitly disable Bluetooth capture sources")
    p_ren.add_argument("--sdr-mode", choices=VALID_SDR_MODES, default="auto")
    p_ren.add_argument("--gps-mode", choices=VALID_GPS_MODES, default="auto")
    p_ren.add_argument("--gnss-port", type=int, default=DEFAULT_GNSS_PORT)

    p_val = sub.add_parser("validate", help="Validate and inspect an existing kismet_site.conf file")
    p_val.add_argument("path", help="Path to kismet_site.conf")
    p_val.add_argument("--extra-override", action="append", default=[], help="Additional local override conf path(s)")
    p_val.add_argument("--allow-mgmt-wifi", action="store_true", help="Permit onboard management wlan0 in config")
    p_val.add_argument("--strict-passive", action="store_true", help="Fail if raw packet or EAPOL logging is enabled")
    p_val.add_argument("--json", action="store_true")

    p_ap = sub.add_parser("render-ap", help="Render hostapd.conf and dnsmasq.conf for local WPA2 hotspot mode")
    p_ap.add_argument("--ap-iface", default="ap0")
    p_ap.add_argument("--ssid", required=True)
    p_ap.add_argument(
        "--passphrase-file",
        required=True,
        help="Read WPA2 passphrase from a trusted file (raw line or passphrase=...)",
    )
    p_ap.add_argument("--channel", type=int, default=6)
    p_ap.add_argument("--country", default="US")
    p_ap.add_argument("--ap-ip", default="10.42.0.1")
    p_ap.add_argument("--hostapd-out", required=True)
    p_ap.add_argument("--dnsmasq-out", required=True)

    p_tok = sub.add_parser("mint-token", help="Mint a Kismet API token from local admin credentials file")
    p_tok.add_argument("--kismet-url", default="http://127.0.0.1:2501")
    p_tok.add_argument("--httpd-conf", required=True, help="Path to kismet_httpd.conf with httpd_username/httpd_password")
    p_tok.add_argument("--token-out", required=True, help="Output path for minted API token (mode 0600)")
    p_tok.add_argument("--token-name", default="headless-wifi-scan")
    p_tok.add_argument("--role", default="scanreport")
    p_tok.add_argument("--expect-pid", type=int, default=None, help="Verify listener belongs to this PID before sending credentials")
    p_tok.add_argument("--timeout", type=float, default=20.0)
    p_tok.add_argument(
        "--reuse-valid",
        action="store_true",
        help="If --token-out already exists and passes role validation, keep it without minting a duplicate",
    )

    p_ctok = sub.add_parser("check-token", help="Verify an existing Kismet API token has the required role")
    p_ctok.add_argument("--kismet-url", default="http://127.0.0.1:2501")
    p_ctok.add_argument("--token-file", required=True)
    p_ctok.add_argument("--role", default="scanreport")
    p_ctok.add_argument("--expect-pid", type=int, default=None)
    p_ctok.add_argument("--timeout", type=float, default=20.0)

    p_cauth = sub.add_parser("check-auth", help="Verify a kismet_httpd.conf file has non-empty httpd_username and httpd_password")
    p_cauth.add_argument("path", help="Path to kismet_httpd.conf")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "detect":
            summary = detect_hardware_summary()
            if args.json:
                print(json.dumps(summary, indent=2))
            else:
                dev = summary["device"]
                print(f"Device:        {dev['name']} ({dev['codename']} / {dev['soc']})")
                print(f"USB Wi-Fi:     {', '.join(summary['auto_wifi_sources']) or 'none'}")
                print(
                    "RTL-SDR:       "
                    + (
                        ", ".join(f"{r['product']} [{r['vid']}:{r['pid']}]" for r in summary["rtlsdr_devices"])
                        or "none"
                    )
                )
                print(
                    f"Bluetooth HCI: {', '.join(summary['bluetooth_interfaces']) or 'none'} "
                    "(opt-in active scan via --enable-bluetooth)"
                )
                gnss_desc = (
                    f"available ({summary['gnss_backend']})"
                    if summary.get("gnss_available")
                    else "unavailable"
                )
                print(f"Onboard GNSS:  {gnss_desc}")
            return 0

        if args.command == "render":
            _, plan = _resolve_plan(args)
            rendered = render_kismet_site_conf(
                device_codename=plan["device_codename"],
                device_name=plan["device_name"],
                bind_address=plan["bind_address"],
                port=plan["port"],
                log_dir=pathlib.Path(plan["log_dir"]),
                bluetooth_ifaces=plan["bluetooth_ifaces"],
                wifi_ifaces=plan["wifi_ifaces"],
                sdr_mode=plan["sdr_mode"],
                sdr_count=plan["sdr_count"],
                gps_mode=plan["gps_mode"],
                gnss_port=plan["gnss_port"],
            )
            if args.output == "-":
                sys.stdout.write(rendered)
            else:
                atomic_write_text(pathlib.Path(args.output), rendered, mode=0o644)
            return 0

        if args.command == "validate":
            main_path = pathlib.Path(args.path)
            resolved_main, content = _read_trusted_conf_file(main_path)
            dropin_errors: list[str] = []
            extras = _collect_override_files(
                main_path,
                include_site_d=(main_path.name != "kismet.conf"),
                extra_overrides=[pathlib.Path(e) for e in args.extra_override],
                errors=dropin_errors,
            )
            mgmt_ifaces = ["wlan0"]
            for w in discover_wifi_interfaces(iw_phy_runner=None):
                if w.is_onboard_mgmt and w.name not in mgmt_ifaces:
                    mgmt_ifaces.append(w.name)
            result = validate_site_conf_text(
                content,
                extra_texts=extras,
                conf_dir=main_path.parent,
                main_label=main_path.name,
                initial_seen=(resolved_main,),
                mgmt_wifi_ifaces=mgmt_ifaces,
                allow_mgmt_wifi=args.allow_mgmt_wifi,
                strict_passive=args.strict_passive,
                initial_errors=dropin_errors,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                eff = result["effective"]
                print(
                    f"valid={result['valid']} sources={len(result['sources'])} "
                    f"bind={eff['bind_address']}:{eff['port']} gps={eff['gps_mode']}"
                )
                for w in result["warnings"]:
                    print(f"  WARN: {w}", file=sys.stderr)
                for e in result["errors"]:
                    print(f"  ERROR: {e}", file=sys.stderr)
            return 0 if result["valid"] else 1

        if args.command == "render-ap":
            _resolved_pf, pf_text = _read_trusted_conf_file(pathlib.Path(args.passphrase_file))
            passphrase = ""
            nonempty_lines = [
                ln.rstrip("\r\n")
                for ln in pf_text.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            for ln in nonempty_lines:
                if ln.startswith("passphrase="):
                    passphrase = ln.split("=", 1)[1]
                    break
            if not passphrase and len(nonempty_lines) == 1 and not nonempty_lines[0].startswith(("ssid=", "ap_ip=", "ap_iface=")):
                passphrase = nonempty_lines[0]
            if not passphrase:
                raise ValueError(f"empty passphrase in {args.passphrase_file}")
            hostapd_text = render_hostapd_conf(
                ap_iface=args.ap_iface,
                ssid=args.ssid,
                passphrase=passphrase,
                channel=args.channel,
                country_code=args.country,
            )
            dnsmasq_text = render_dnsmasq_conf(
                ap_iface=args.ap_iface,
                ap_ip=args.ap_ip,
            )
            atomic_write_text(pathlib.Path(args.hostapd_out), hostapd_text, mode=0o600)
            atomic_write_text(pathlib.Path(args.dnsmasq_out), dnsmasq_text, mode=0o600)
            print(derive_ap_mac())
            return 0

        if args.command == "check-auth":
            _resolved_a, auth_text = _read_trusted_conf_file(pathlib.Path(args.path), require_root_owner=False)
            return 0 if parse_httpd_auth_credentials(auth_text) is not None else 1

        def _poll_trusted_token_file(
            token_path: pathlib.Path, *, timeout_s: float, raise_on_pid_loss: bool
        ) -> bool:
            _rt, tok_text = _read_trusted_conf_file(token_path)
            tok = tok_text.strip()
            if not tok:
                return False
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if args.expect_pid is not None:
                    host, port = _parse_local_url_host_port(args.kismet_url)
                    if not verify_local_listener_pid(host, port, args.expect_pid):
                        if raise_on_pid_loss:
                            raise RuntimeError(
                                f"Kismet PID {args.expect_pid} no longer owns {args.kismet_url}"
                            )
                        return False
                ok, reachable = check_kismet_api_token(
                    kismet_url=args.kismet_url,
                    api_token=tok,
                    role=args.role,
                    expected_pid=args.expect_pid,
                )
                if ok:
                    return True
                if reachable:
                    return False
                time.sleep(0.5)
            return False

        if args.command == "check-token":
            if args.expect_pid is not None:
                if not wait_for_listener_pid(args.kismet_url, args.expect_pid, timeout_s=args.timeout):
                    return 1
            return (
                0
                if _poll_trusted_token_file(
                    pathlib.Path(args.token_file),
                    timeout_s=max(1.0, args.timeout),
                    raise_on_pid_loss=False,
                )
                else 1
            )

        if args.command == "mint-token":
            token_out = pathlib.Path(args.token_out)
            if args.expect_pid is not None:
                if not wait_for_listener_pid(args.kismet_url, args.expect_pid, timeout_s=args.timeout):
                    raise RuntimeError(f"Kismet PID {args.expect_pid} is not exclusively listening on {args.kismet_url}")
            if args.reuse_valid:
                try:
                    if _poll_trusted_token_file(
                        token_out,
                        timeout_s=min(10.0, max(2.0, args.timeout)),
                        raise_on_pid_loss=True,
                    ):
                        return 0
                except FileNotFoundError:
                    pass
            _resolved, httpd_text = _read_trusted_conf_file(pathlib.Path(args.httpd_conf))
            creds = parse_httpd_auth_credentials(httpd_text)
            if creds is None:
                raise ValueError(f"missing httpd_username/httpd_password in {args.httpd_conf}")
            user, pw = creds
            token = mint_kismet_api_token(
                kismet_url=args.kismet_url,
                admin_user=user,
                admin_password=pw,
                token_name=args.token_name,
                role=args.role,
                timeout_s=args.timeout,
                expected_pid=args.expect_pid,
            )
            atomic_write_text(token_out, token + "\n", mode=0o600)
            return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"kismet_config: ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
