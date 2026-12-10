#!/usr/bin/env python3
"""Generate an optional cloud-init NoCloud seed directory for headless-phone.

Works on Windows and Linux with zero privileges. Users can pass CLI flags
(--hostname, --password, --ssh-key, --wifi-ssid, --wifi-psk, --static-ip, etc.)
and/or a simple YAML config file (--config node.yaml).

Outputs (0700 dir, 0600 credential-bearing files on POSIX):
  <out-dir>/meta-data
  <out-dir>/user-data
  <out-dir>/network-config   (only when network overrides/Wi-Fi are specified)
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import sys
import uuid
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]

SSH_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)\s+[A-Za-z0-9+/=]{20,}(\s+.*)?$"
)
COUNTRY_RE = re.compile(r"^[A-Z]{2}\Z")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
PRINTABLE_ASCII_RE = re.compile(r"^[\x20-\x7e]+\Z")
SAFE_WPA_SSID_RE = re.compile(r"^[A-Za-z0-9 ._:@+-]+\Z")
CANONICAL_PREFIX_RE = re.compile(r"^(?:0|[1-9]|[12]\d|3[0-2])\Z")
FACTORY_USER = "pixel"
DEFAULT_WIFI_AP_IP = "10.42.0.1/24"
WIFI_AP_BAND_FREQ = {"2.4ghz": 2437, "5ghz": 5180}


def load_yaml_config(path: Path) -> dict:
    if yaml is None:
        raise SystemExit("ERROR: PyYAML is required for --config YAML files (pip install pyyaml)")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"ERROR: {path} must contain a YAML mapping at top level")
    return data


def validate_ssh_keys(keys: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in keys:
        k = raw.strip()
        if not k or "\n" in k or "\r" in k or not SSH_KEY_RE.match(k):
            raise SystemExit(f"ERROR: invalid SSH public key entry: {raw!r}")
        cleaned.append(k)
    return cleaned


def yaml_scalar(val: str) -> str:
    return json.dumps(val)


def _indent_block(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(f"{pad}{line}" if line else "" for line in text.replace("\r\n", "\n").split("\n"))


def _parse_ap_ipv4_cidr(raw: str | None) -> tuple[str, int | None, int | None]:
    cidr = (str(raw).strip() if raw else "") or DEFAULT_WIFI_AP_IP
    if "/" not in cidr:
        raise SystemExit(f"ERROR: wifi_ap_ip must be an IPv4 CIDR (for example: {DEFAULT_WIFI_AP_IP}): {cidr!r}")
    _ip_part, prefix_part = cidr.split("/", 1)
    if not CANONICAL_PREFIX_RE.match(prefix_part):
        raise SystemExit(
            f"ERROR: wifi_ap_ip must use a canonical numeric prefix length without leading zeros (for example: {DEFAULT_WIFI_AP_IP}): {cidr!r}"
        )
    try:
        iface = ipaddress.IPv4Interface(cidr)
    except ValueError as exc:
        raise SystemExit(f"ERROR: invalid wifi_ap_ip {cidr!r}: {exc}") from exc
    prefix = iface.network.prefixlen
    if prefix < 8 or prefix > 29:
        raise SystemExit(
            f"ERROR: wifi_ap_ip prefix length must be between /8 and /29 for DHCP clients (got /{prefix})"
        )
    ip = iface.ip
    first = ip.packed[0]
    second = ip.packed[1]
    if first == 0 or first == 127 or first >= 224 or (first == 169 and second == 254):
        raise SystemExit(f"ERROR: wifi_ap_ip {str(ip)!r} cannot use loopback, link-local, multicast, or reserved ranges")
    if ip == iface.network.network_address or ip == iface.network.broadcast_address:
        raise SystemExit(f"ERROR: wifi_ap_ip {cidr!r} must be a usable host address (not network or broadcast)")
    canonical = iface.with_prefixlen
    if prefix <= 24:
        return canonical, 10, 100
    return canonical, None, None


def _format_wpa_ssid(ssid: str) -> str:
    if SAFE_WPA_SSID_RE.match(ssid):
        return f'"{ssid}"'
    return ssid.encode("utf-8").hex()


def _build_wifi_ap_files(
    ssid: str,
    security: str,
    psk: str,
    country: str,
    band: str,
    ap_cidr: str,
    pool_offset: int | None,
    pool_size: int | None,
) -> list[tuple[str, str, str, str]]:
    wpa_lines = [
        "# Managed by headless-phone first-boot cloud-init seed (Wi-Fi Access Point mode).",
        "ctrl_interface=DIR=/run/wpa_supplicant GROUP=netdev",
        "ap_scan=2",
        "p2p_disabled=1",
    ]
    if country:
        wpa_lines.append(f"country={country}")
    if security != "open":
        wpa_lines.append("sae_pwe=2")
    wpa_lines.extend(
        [
            "network={",
            f"    ssid={_format_wpa_ssid(ssid)}",
            "    mode=2",
            f"    frequency={WIFI_AP_BAND_FREQ[band]}",
        ]
    )
    if security == "open":
        wpa_lines.append("    key_mgmt=NONE")
    elif security == "wpa3":
        wpa_lines.extend(
            [
                "    proto=RSN",
                "    key_mgmt=SAE",
                "    pairwise=CCMP",
                "    ieee80211w=2",
                f'    psk="{psk}"',
            ]
        )
    else:
        wpa_lines.extend(
            [
                "    proto=RSN",
                "    key_mgmt=WPA-PSK SAE",
                "    pairwise=CCMP",
                "    ieee80211w=1",
                f'    psk="{psk}"',
            ]
        )
    wpa_lines.append("}")
    wpa_conf = "\n".join(wpa_lines) + "\n"

    net_lines = [
        "# Managed by headless-phone first-boot cloud-init seed (Wi-Fi Access Point mode).",
        "[Match]",
        "Name=wlan0",
        "",
        "[Link]",
        "RequiredForOnline=no",
        "",
        "[Network]",
        f"Address={ap_cidr}",
        "DHCPServer=yes",
        "ConfigureWithoutCarrier=yes",
        "KeepConfiguration=static",
        "MulticastDNS=no",
        "",
        "[DHCPServer]",
    ]
    if pool_offset is not None and pool_size is not None:
        net_lines.append(f"PoolOffset={pool_offset}")
        net_lines.append(f"PoolSize={pool_size}")
    net_lines.extend(["EmitDNS=no", "EmitRouter=no", "DefaultLeaseTimeSec=12h"])
    net_conf = "\n".join(net_lines) + "\n"

    svc_lines = [
        "[Unit]",
        "Description=Headless-phone Wi-Fi Access Point (wlan0)",
        "After=mount-vendor.service headless-mount-vendor.service sys-subsystem-net-devices-wlan0.device systemd-networkd.service",
        "Wants=sys-subsystem-net-devices-wlan0.device systemd-networkd.service",
        "Conflicts=wpa_supplicant@wlan0.service wpa_supplicant-nl80211@wlan0.service",
        "Before=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        "ExecStartPre=-/usr/sbin/rfkill unblock wifi",
    ]
    if country:
        svc_lines.append(f"ExecStartPre=-/usr/sbin/iw reg set {country}")
    svc_lines.extend(
        [
            "ExecStartPre=/bin/sh -c 'for _ in $(seq 1 30); do [ -d /sys/class/net/wlan0 ] && exit 0; sleep 0.5; done; echo \"[headless-wifi-ap] wlan0 not found\" >&2; exit 1'",
            "ExecStartPre=-/bin/rm -f /run/wpa_supplicant/wlan0",
            "ExecStart=/usr/sbin/wpa_supplicant -c /etc/headless-phone/wifi-ap-wpa.conf -D nl80211 -i wlan0",
            "ExecReload=/bin/kill -HUP $MAINPID",
            "Restart=on-failure",
            "RestartSec=3",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
        ]
    )
    svc_conf = "\n".join(svc_lines) + "\n"
    return [
        ("/etc/headless-phone/wifi-ap-wpa.conf", "0600", "root:root", wpa_conf),
        ("/etc/systemd/network/05-headless-wifi-ap.network", "0644", "root:root", net_conf),
        ("/etc/systemd/system/headless-wifi-ap.service", "0644", "root:root", svc_conf),
    ]


def build_seed(cfg: dict) -> dict[str, str]:
    hostname = cfg.get("hostname")
    username = str(cfg.get("user") or FACTORY_USER).strip()
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", username):
        raise SystemExit(f"ERROR: invalid Linux username: {username!r}")

    password = cfg.get("password")
    ssh_keys = validate_ssh_keys(list(cfg.get("ssh_authorized_keys") or []))
    disable_pwauth = bool(cfg.get("disable_password_auth", False))
    if disable_pwauth and not ssh_keys:
        raise SystemExit("ERROR: disable_password_auth requires at least one valid SSH public key")

    instance_id = cfg.get("instance_id") or f"headless-{uuid.uuid4().hex[:12]}"

    # meta-data
    meta_lines = [f"instance-id: {yaml_scalar(str(instance_id))}"]
    if hostname:
        meta_lines.append(f"local-hostname: {yaml_scalar(str(hostname))}")
    meta_data = "\n".join(meta_lines) + "\n"

    # user-data (cloud-config)
    ud: list[str] = ["#cloud-config"]
    if hostname:
        ud.append(f"hostname: {yaml_scalar(str(hostname))}")
        ud.append("manage_etc_hosts: true")

    ud.append(f"ssh_pwauth: {'false' if disable_pwauth else 'true'}")
    ud.append("users:")
    ud.append(f"  - name: {yaml_scalar(username)}")
    ud.append("    groups: [sudo, dialout, plugdev]")
    ud.append("    shell: /bin/bash")
    ud.append("    sudo: ALL=(ALL) NOPASSWD:ALL")
    ud.append("    lock_passwd: false")
    if ssh_keys:
        ud.append("    ssh_authorized_keys:")
        for key in ssh_keys:
            ud.append(f"      - {yaml_scalar(key)}")

    if password is not None:
        ud.append("chpasswd:")
        ud.append("  expire: false")
        ud.append("  users:")
        ud.append(f"    - name: {yaml_scalar(username)}")
        ud.append(f"      password: {yaml_scalar(str(password))}")
        ud.append("      type: text")

    wifi_mode = str(cfg.get("wifi_mode") or "client").strip().lower()
    if wifi_mode not in ("client", "ap"):
        raise SystemExit(f"ERROR: invalid wifi_mode {wifi_mode!r} (expected 'client' or 'ap')")

    wifi_ssid_raw = cfg.get("wifi_ssid")
    wifi_ssid = str(wifi_ssid_raw) if wifi_ssid_raw is not None else ""
    wifi_psk = str(cfg.get("wifi_psk")) if cfg.get("wifi_psk") is not None else ""
    raw_wifi_sec = cfg.get("wifi_security")
    has_raw_wifi_sec = raw_wifi_sec is not None and str(raw_wifi_sec).strip() != ""
    if not has_raw_wifi_sec:
        # Fail closed in AP mode: require explicit wifi_security="open" for an unencrypted hotspot.
        wifi_security = "wpa2" if (wifi_mode == "ap" or wifi_psk) else "open"
    else:
        wifi_security = str(raw_wifi_sec).strip().lower()
    if wifi_security not in ("wpa2", "wpa3", "open"):
        raise SystemExit(f"ERROR: invalid wifi_security {wifi_security!r} (expected 'wpa2', 'wpa3', or 'open')")

    wifi_country = str(cfg.get("wifi_country") or "").strip().upper()
    if wifi_country and not COUNTRY_RE.match(wifi_country):
        raise SystemExit(f"ERROR: invalid wifi_country {wifi_country!r} (expected 2-letter ISO-3166-1 alpha-2 code)")

    raw_wifi_ap_band = cfg.get("wifi_ap_band")
    raw_wifi_ap_ip = cfg.get("wifi_ap_ip")
    if wifi_mode != "ap" and (
        (raw_wifi_ap_band is not None and str(raw_wifi_ap_band).strip() != "")
        or (raw_wifi_ap_ip is not None and str(raw_wifi_ap_ip).strip() != "")
    ):
        raise SystemExit("ERROR: wifi_ap_band and wifi_ap_ip require wifi_mode: 'ap'")

    if wifi_mode == "ap":
        wifi_ssid = wifi_ssid.strip()

    if not wifi_ssid and (
        wifi_mode == "ap" or wifi_psk != "" or has_raw_wifi_sec or wifi_country != ""
    ):
        raise SystemExit("ERROR: wifi_ssid is required when Wi-Fi options are configured")

    wifi_ap_band = str(raw_wifi_ap_band or "2.4ghz").strip().lower()

    has_wifi = bool(wifi_ssid)
    has_wifi_ap = has_wifi and wifi_mode == "ap"
    has_wifi_client = has_wifi and wifi_mode == "client"

    ap_cidr = DEFAULT_WIFI_AP_IP
    ap_pool_offset: int | None = 10
    ap_pool_size: int | None = 100
    if has_wifi:
        if CONTROL_CHAR_RE.search(wifi_ssid):
            raise SystemExit("ERROR: wifi_ssid cannot contain control characters or newlines")
        if len(wifi_ssid.encode("utf-8")) > 32:
            raise SystemExit("ERROR: wifi_ssid cannot exceed 32 UTF-8 bytes")
        if wifi_security != "open" and not wifi_psk:
            raise SystemExit("ERROR: wifi_psk is required for wpa2/wpa3 security")
        if has_wifi_ap:
            if wifi_security != "open":
                if len(wifi_psk) < 8 or len(wifi_psk) > 63:
                    raise SystemExit("ERROR: wifi_psk in AP mode must be 8–63 characters")
                if CONTROL_CHAR_RE.search(wifi_psk) or not PRINTABLE_ASCII_RE.match(wifi_psk):
                    raise SystemExit("ERROR: wifi_psk in AP mode must contain printable ASCII characters only")
                if '"' in wifi_psk:
                    raise SystemExit('ERROR: wifi_psk in AP mode cannot contain double quotes (")')
            if wifi_ap_band not in WIFI_AP_BAND_FREQ:
                raise SystemExit(f"ERROR: invalid wifi_ap_band {wifi_ap_band!r} (expected '2.4ghz' or '5ghz')")
            if wifi_ap_band == "5ghz" and not wifi_country:
                raise SystemExit("ERROR: wifi_country (2-letter code, e.g. US) is required for a 5 GHz Access Point")
            ap_cidr, ap_pool_offset, ap_pool_size = _parse_ap_ipv4_cidr(raw_wifi_ap_ip)

    write_files: list[tuple[str, str, str, str]] = []
    if has_wifi_ap:
        write_files.extend(
            _build_wifi_ap_files(
                ssid=wifi_ssid,
                security=wifi_security,
                psk=wifi_psk,
                country=wifi_country,
                band=wifi_ap_band,
                ap_cidr=ap_cidr,
                pool_offset=ap_pool_offset,
                pool_size=ap_pool_size,
            )
        )

    if write_files:
        ud.append("write_files:")
        for wf_path, wf_perms, wf_owner, wf_content in write_files:
            ud.append(f"  - path: {yaml_scalar(wf_path)}")
            ud.append(f"    permissions: {yaml_scalar(wf_perms)}")
            ud.append(f"    owner: {yaml_scalar(wf_owner)}")
            ud.append("    defer: false")
            ud.append("    content: |")
            ud.append(_indent_block(wf_content.rstrip("\n"), 6))

    runcmd: list[str] = [
        # Grant optional container/hardware groups only when present in the image
        # (consistent across INSTALL_DOCKER=0/1 and devices with varying hardware groups).
        f'for g in docker kvm audio video render; do if getent group "$g" >/dev/null; then usermod -aG "$g" {username}; fi; done',
    ]
    # If the operator creates a different admin username, lock the factory default account
    # so the default password does not remain active alongside the new account.
    if username != FACTORY_USER:
        runcmd.append(f"passwd -l {FACTORY_USER}")
    if has_wifi_ap:
        runcmd.append(
            "systemctl daemon-reload && (networkctl reload 2>/dev/null || true) && (networkctl reconfigure wlan0 2>/dev/null || true) && systemctl enable --now --no-block headless-wifi-ap.service"
        )
    runcmd.extend(str(c) for c in (cfg.get("runcmd") or []))

    if runcmd:
        ud.append("runcmd:")
        for cmd in runcmd:
            ud.append(f"  - {yaml_scalar(cmd)}")

    files = {"meta-data": meta_data, "user-data": "\n".join(ud) + "\n"}

    # Optional network-config (Netplan v2 syntax rendered by netplan.io -> systemd-networkd + wpa_supplicant).
    # Use separate en* and eth* stanzas because Netplan match.name takes a single glob, not "|".
    # In Wi-Fi AP mode, keep explicit ethernets: stanzas (without wifis: wlan0:) so cloud-init never
    # generates an auto-DHCP fallback on wlan0/dummy0 while 05-headless-wifi-ap.network owns wlan0.
    static_ip = cfg.get("static_ip")
    gateway = cfg.get("gateway")
    dns = list(cfg.get("dns") or [])

    if has_wifi or static_ip:
        nc: list[str] = ["version: 2", "renderer: networkd", "ethernets:"]
        for stanza, pattern in (("wired-en", "en*"), ("wired-eth", "eth*")):
            nc.append(f"  {stanza}:")
            nc.append("    match:")
            nc.append(f"      name: {yaml_scalar(pattern)}")
            nc.append("    optional: true")
            if static_ip:
                nc.append("    dhcp4: false")
                nc.append(f"    addresses: [{yaml_scalar(str(static_ip))}]")
                if gateway:
                    nc.append("    routes:")
                    nc.append("      - to: default")
                    nc.append(f"        via: {yaml_scalar(str(gateway))}")
                if dns:
                    nc.append("    nameservers:")
                    nc.append("      addresses: [" + ", ".join(yaml_scalar(str(d)) for d in dns) + "]")
            else:
                nc.append("    dhcp4: true")

        if has_wifi_client:
            nc.append("wifis:")
            nc.append("  wlan0:")
            if wifi_country:
                nc.append(f"    regulatory-domain: {yaml_scalar(wifi_country)}")
            nc.extend(
                [
                    "    dhcp4: true",
                    "    optional: true",
                    "    access-points:",
                    f"      {yaml_scalar(wifi_ssid)}:",
                ]
            )
            if wifi_security == "open":
                nc.append("        {}")
            elif wifi_security == "wpa3":
                nc.append("        auth:")
                nc.append('          key-management: "sae"')
                nc.append(f"          password: {yaml_scalar(wifi_psk)}")
            else:
                nc.append(f"        password: {yaml_scalar(wifi_psk)}")
        files["network-config"] = "\n".join(nc) + "\n"

    return files


def write_seed_dir(out_dir: Path, files: dict[str, str]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(out_dir, 0o700)
    for name, content in files.items():
        p = out_dir / name
        p.write_text(content, encoding="utf-8", newline="\n")
        if os.name == "posix":
            os.chmod(p, 0o600 if name in ("user-data", "network-config") else 0o644)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an optional cloud-init NoCloud seed directory.")
    parser.add_argument("-o", "--out", type=Path, required=True, help="Output directory for NoCloud seed files")
    parser.add_argument("--config", type=Path, default=None, help="Optional YAML config file")
    parser.add_argument("--hostname", default=None, help="Device hostname")
    parser.add_argument("--user", default=None, help="Admin username (default: pixel; non-default locks pixel)")
    parser.add_argument("--password", default=None, help="Admin password override")
    parser.add_argument("--ssh-key", action="append", default=[], help="SSH public key string or path to .pub file (repeatable)")
    parser.add_argument("--disable-password-auth", action="store_true", help="Opt-in: disable SSH password auth (requires --ssh-key)")
    parser.add_argument("--wifi-mode", choices=["client", "ap"], default=None, help="Wi-Fi mode: client (default) or ap (hotspot)")
    parser.add_argument("--wifi-ssid", default=None, help="Wi-Fi SSID")
    parser.add_argument("--wifi-security", choices=["wpa2", "wpa3", "open"], default=None, help="Wi-Fi security mode (wpa2, wpa3, open)")
    parser.add_argument("--wifi-psk", default=None, help="Wi-Fi WPA2/WPA3 passphrase")
    parser.add_argument("--wifi-country", default=None, help="Optional 2-letter Wi-Fi regulatory country code (e.g. US, AU, DE)")
    parser.add_argument("--wifi-ap-band", choices=["2.4ghz", "5ghz"], default=None, help="AP band when --wifi-mode ap (2.4ghz or 5ghz)")
    parser.add_argument("--wifi-ap-ip", default=None, help="AP IPv4 CIDR when --wifi-mode ap (default: 10.42.0.1/24)")
    parser.add_argument("--static-ip", default=None, help="Optional wired CIDR (e.g. 192.168.88.50/24)")
    parser.add_argument("--gateway", default=None, help="Default gateway for --static-ip")
    parser.add_argument("--dns", action="append", default=[], help="DNS server IP (repeatable)")
    parser.add_argument("--instance-id", default=None, help="Explicit cloud-init instance-id (auto-generated if omitted)")
    args = parser.parse_args()

    cfg: dict = load_yaml_config(args.config) if args.config else {}

    if args.hostname:
        cfg["hostname"] = args.hostname
    if args.user:
        cfg["user"] = args.user
    if args.password is not None:
        cfg["password"] = args.password
    if args.disable_password_auth:
        cfg["disable_password_auth"] = True
    if args.wifi_mode:
        cfg["wifi_mode"] = args.wifi_mode
    if args.wifi_ssid:
        cfg["wifi_ssid"] = args.wifi_ssid
    if args.wifi_security:
        cfg["wifi_security"] = args.wifi_security
    if args.wifi_psk is not None:
        cfg["wifi_psk"] = args.wifi_psk
    if args.wifi_country:
        cfg["wifi_country"] = args.wifi_country
    if args.wifi_ap_band:
        cfg["wifi_ap_band"] = args.wifi_ap_band
    if args.wifi_ap_ip:
        cfg["wifi_ap_ip"] = args.wifi_ap_ip
    if args.static_ip:
        cfg["static_ip"] = args.static_ip
    if args.gateway:
        cfg["gateway"] = args.gateway
    if args.dns:
        cfg["dns"] = list(cfg.get("dns") or []) + list(args.dns)
    if args.instance_id:
        cfg["instance_id"] = args.instance_id

    keys = list(cfg.get("ssh_authorized_keys") or [])
    for item in args.ssh_key:
        p = Path(item)
        keys.append(p.read_text(encoding="utf-8").strip() if p.is_file() else item.strip())
    if keys:
        cfg["ssh_authorized_keys"] = keys

    if not cfg.get("instance_id"):
        h = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:8]
        cfg["instance_id"] = f"headless-{h}-{uuid.uuid4().hex[:6]}"

    files = build_seed(cfg)
    write_seed_dir(args.out, files)
    for name, content in files.items():
        print(f"Wrote {args.out / name} ({len(content)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
