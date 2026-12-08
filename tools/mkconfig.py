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
FACTORY_USER = "pixel"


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

    runcmd: list[str] = [
        # Grant optional container/hardware groups only when present in the image
        # (consistent across INSTALL_DOCKER=0/1 and devices with varying hardware groups).
        f'for g in docker kvm audio video render; do if getent group "$g" >/dev/null; then usermod -aG "$g" {username}; fi; done',
    ]
    # If the operator creates a different admin username, lock the factory default account
    # so the default password does not remain active alongside the new account.
    if username != FACTORY_USER:
        runcmd.append(f"passwd -l {FACTORY_USER}")
    runcmd.extend(str(c) for c in (cfg.get("runcmd") or []))

    if runcmd:
        ud.append("runcmd:")
        for cmd in runcmd:
            ud.append(f"  - {yaml_scalar(cmd)}")

    files = {"meta-data": meta_data, "user-data": "\n".join(ud) + "\n"}

    # Optional network-config (Netplan v2 syntax rendered by netplan.io -> systemd-networkd + wpa_supplicant).
    # Use separate en* and eth* stanzas because Netplan match.name takes a single glob, not "|".
    wifi_ssid = cfg.get("wifi_ssid")
    wifi_psk = cfg.get("wifi_psk")
    static_ip = cfg.get("static_ip")
    gateway = cfg.get("gateway")
    dns = list(cfg.get("dns") or [])

    if wifi_ssid or static_ip:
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

        if wifi_ssid:
            nc.extend(
                [
                    "wifis:",
                    "  wlan0:",
                    "    dhcp4: true",
                    "    optional: true",
                    "    access-points:",
                    f"      {yaml_scalar(str(wifi_ssid))}:",
                ]
            )
            if wifi_psk:
                nc.append(f"        password: {yaml_scalar(str(wifi_psk))}")
            else:
                nc.append("        {}")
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
    parser.add_argument("--wifi-ssid", default=None, help="Wi-Fi SSID")
    parser.add_argument("--wifi-psk", default=None, help="Wi-Fi WPA2/WPA3 passphrase")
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
    if args.wifi_ssid:
        cfg["wifi_ssid"] = args.wifi_ssid
    if args.wifi_psk is not None:
        cfg["wifi_psk"] = args.wifi_psk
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
