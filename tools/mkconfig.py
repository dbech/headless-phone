#!/usr/bin/env python3
"""Generate an optional cloud-init NoCloud seed directory for headless-phone.

Works on Windows and Linux with zero privileges. Users can pass CLI flags
(--hostname, --password, --ssh-key, --wifi-ssid, --wifi-psk, --static-ip, etc.)
and/or a simple YAML config file (--config node.yaml).

Outputs (0700 dir, 0600 credential-bearing files on POSIX):
  <out-dir>/meta-data
  <out-dir>/user-data
  <out-dir>/network-config   (only when network overrides/Wi-Fi are specified)

Seed format is selected from distro capabilities in rootfs/distros.json:
  - network_backend == "netplan": renders Netplan v2 network-config (plus wpa_supplicant AP unit).
  - network_backend == "networkmanager": renders NetworkManager keyfiles via user-data and disables
    cloud-init network generation so NetworkManager owns the profiles cleanly.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import struct
import sys
import uuid
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR.parent))

from tools import distros as distro_registry  # noqa: E402

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]

SSH_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)\s+([A-Za-z0-9+/=]{20,})(?:\s+(.*))?\Z"
)
HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\Z")
USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
COUNTRY_RE = re.compile(r"^[A-Z]{2}\Z")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
PRINTABLE_ASCII_RE = re.compile(r"^[\x20-\x7e]+\Z")
SAFE_WPA_SSID_RE = re.compile(r"^[A-Za-z0-9 ._:@+-]+\Z")
CANONICAL_PREFIX_RE = re.compile(r"^(?:0|[1-9]|[12]\d|3[0-2])\Z")
BASE64_STRICT_RE = re.compile(r"^[A-Za-z0-9+/]*={0,2}\Z")
FACTORY_USER = "admin"
LEGACY_FACTORY_USER = "pixel"
DEFAULT_WIFI_AP_IP = "10.42.0.1/24"
WIFI_AP_BAND_FREQ = {"2.4ghz": 2437, "5ghz": 5180}
DEFAULT_DISTRO = distro_registry.DEFAULT_DISTRO
DISTROS = distro_registry.DISTROS
NM_WIFI_AP_BAND = {"2.4ghz": "bg", "5ghz": "a"}
NM_CONNECTIONS_DIR = "/etc/NetworkManager/system-connections"
# SSIDs NetworkManager reads back unchanged as plain text; anything else is written as a byte list.
NM_PLAIN_SSID_RE = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9._:@+-](?:[A-Za-z0-9 ._:@+-]*[A-Za-z0-9._:@+-])?\Z")
WPA_RAW_PSK_RE = re.compile(r"^[0-9A-Fa-f]{64}\Z")


def load_yaml_config(path: Path) -> dict:
    if yaml is None:
        raise SystemExit("ERROR: PyYAML is required for --config YAML files (pip install pyyaml)")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"ERROR: {path} must contain a YAML mapping at top level")
    return data


def _read_ssh_wire_string(blob: bytes, offset: int) -> tuple[bytes, int] | None:
    if offset + 4 > len(blob):
        return None
    (slen,) = struct.unpack_from(">I", blob, offset)
    start = offset + 4
    if slen == 0 or start + slen > len(blob):
        return None
    return blob[start : start + slen], start + slen


def _validate_ssh_key_wire_format(declared_type: str, b64_payload: str, raw: str) -> None:
    if len(b64_payload) % 4 != 0 or not BASE64_STRICT_RE.match(b64_payload):
        raise SystemExit(f"ERROR: invalid SSH public key Base64 payload: {raw!r}")
    try:
        blob = base64.b64decode(b64_payload.encode("ascii"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SystemExit(f"ERROR: invalid SSH public key Base64 payload: {raw!r}") from exc
    if len(blob) < 16:
        raise SystemExit(f"ERROR: truncated SSH public key blob: {raw!r}")

    first = _read_ssh_wire_string(blob, 0)
    if first is None:
        raise SystemExit(f"ERROR: malformed SSH public key wire header: {raw!r}")
    wire_type_bytes, cursor = first
    try:
        wire_type = wire_type_bytes.decode("ascii")
    except UnicodeDecodeError as exc:
        raise SystemExit(f"ERROR: non-ASCII SSH key type in wire blob: {raw!r}") from exc
    if wire_type != declared_type:
        raise SystemExit(
            f"ERROR: SSH key type mismatch (line declares {declared_type!r}, wire blob encodes {wire_type!r})"
        )

    if declared_type == "ssh-ed25519":
        pub = _read_ssh_wire_string(blob, cursor)
        if pub is None or len(pub[0]) != 32 or pub[1] != len(blob):
            raise SystemExit(f"ERROR: invalid ssh-ed25519 public key length (expected 32-byte key): {raw!r}")
    elif declared_type == "ssh-rsa":
        exp = _read_ssh_wire_string(blob, cursor)
        if exp is None:
            raise SystemExit(f"ERROR: truncated ssh-rsa exponent: {raw!r}")
        mod = _read_ssh_wire_string(blob, exp[1])
        if mod is None or len(mod[0]) < 128 or mod[1] != len(blob):
            raise SystemExit(f"ERROR: invalid ssh-rsa modulus (must be >= 1024-bit RSA key): {raw!r}")
    elif declared_type.startswith("ecdsa-sha2-nistp"):
        expected_curves = {
            "ecdsa-sha2-nistp256": ("nistp256", 65),
            "ecdsa-sha2-nistp384": ("nistp384", 97),
            "ecdsa-sha2-nistp521": ("nistp521", 133),
        }
        want_curve, want_point_len = expected_curves[declared_type]
        curve = _read_ssh_wire_string(blob, cursor)
        if curve is None:
            raise SystemExit(f"ERROR: truncated ECDSA curve identifier: {raw!r}")
        if curve[0].decode("ascii", errors="replace") != want_curve:
            raise SystemExit(f"ERROR: ECDSA curve mismatch for {declared_type}: {raw!r}")
        point = _read_ssh_wire_string(blob, curve[1])
        if point is None or len(point[0]) != want_point_len or point[0][0] != 0x04 or point[1] != len(blob):
            raise SystemExit(f"ERROR: invalid uncompressed SEC1 ECDSA public point for {want_curve}: {raw!r}")
    elif declared_type == "sk-ssh-ed25519@openssh.com":
        pub = _read_ssh_wire_string(blob, cursor)
        if pub is None or len(pub[0]) != 32:
            raise SystemExit(f"ERROR: invalid sk-ssh-ed25519 key payload: {raw!r}")
        app = _read_ssh_wire_string(blob, pub[1])
        if app is None or app[1] != len(blob):
            raise SystemExit(f"ERROR: missing or trailing data in sk-ssh-ed25519 application string: {raw!r}")
    elif declared_type == "sk-ecdsa-sha2-nistp256@openssh.com":
        curve = _read_ssh_wire_string(blob, cursor)
        if curve is None or curve[0].decode("ascii", errors="replace") != "nistp256":
            raise SystemExit(f"ERROR: invalid sk-ecdsa curve (expected nistp256): {raw!r}")
        point = _read_ssh_wire_string(blob, curve[1])
        if point is None or len(point[0]) != 65 or point[0][0] != 0x04:
            raise SystemExit(f"ERROR: invalid uncompressed SEC1 nistp256 public point in sk-ecdsa key: {raw!r}")
        app = _read_ssh_wire_string(blob, point[1])
        if app is None or app[1] != len(blob):
            raise SystemExit(f"ERROR: missing or trailing data in sk-ecdsa application string: {raw!r}")


def validate_ssh_keys(keys: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in keys:
        k = raw.strip()
        if not k or "\n" in k or "\r" in k or "\x00" in k:
            raise SystemExit(f"ERROR: invalid SSH public key entry: {raw!r}")
        m = SSH_KEY_RE.match(k)
        if not m:
            raise SystemExit(f"ERROR: invalid SSH public key entry: {raw!r}")
        _validate_ssh_key_wire_format(m.group(1), m.group(2), raw)
        cleaned.append(k)
    return cleaned


def yaml_scalar(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _build_early_factory_lock_cmd(username: str, instance_id: str) -> str:
    """Build an instance-scoped cloud-init bootcmd that locks the factory user before sshd starts."""
    inst_token = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:32]
    lock_clause = (
        f'if [ "$fuser" != "{username}" ]; then '
        'if id "$fuser" >/dev/null 2>&1; then passwd -l "$fuser" || { fail_closed; exit 1; }; fi; '
        "fi"
    )
    return (
        "set -euf; "
        "STAMP=/var/lib/headless-phone/factory-lock-instance; "
        f'[ "$(cat "$STAMP" 2>/dev/null || true)" = "{inst_token}" ] && exit 0; '
        "fail_closed() { "
        "install -d -m 0755 /etc/ssh/sshd_config.d; "
        'printf "%s\\n" "# Fail-closed: factory account lock failed" "PasswordAuthentication no" '
        "> /etc/ssh/sshd_config.d/00-headless-factory-lock-fail.conf; "
        "chmod 0644 /etc/ssh/sshd_config.d/00-headless-factory-lock-fail.conf; "
        "}; "
        f'fusers="{FACTORY_USER} {LEGACY_FACTORY_USER}"; '
        'if [ -r /etc/headless-phone/factory-user ]; then '
        'cand=$(tr -d "[:space:]" < /etc/headless-phone/factory-user); '
        '[ -n "$cand" ] && fusers="$cand"; '
        "fi; "
        "for fuser in $fusers; do "
        'if ! printf "%s" "$fuser" | grep -Eq "^[a-z_][a-z0-9_-]{0,31}$"; then fail_closed; exit 1; fi; '
        f"{lock_clause}; "
        "done; "
        "rm -f /etc/ssh/sshd_config.d/00-headless-factory-lock-fail.conf; "
        "install -d -m 0755 /var/lib/headless-phone; "
        f'printf "%s\\n" "{inst_token}" > "$STAMP"'
    )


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


def _validate_wired_network(
    static_ip: str,
    gateway: str,
    dns: list[str],
) -> tuple[str, str, list[ipaddress.IPv4Address | ipaddress.IPv6Address]]:
    """Validate wired static_ip (IPv4 CIDR), optional IPv4 gateway, and optional IPv4/IPv6 DNS servers."""
    if "/" not in static_ip:
        raise SystemExit(f"ERROR: static_ip must be an IPv4 CIDR (for example: 192.0.2.50/24): {static_ip!r}")
    try:
        cidr = ipaddress.IPv4Interface(static_ip).with_prefixlen
        gw = str(ipaddress.IPv4Address(gateway)) if gateway else ""
        servers = [ipaddress.ip_address(item) for item in dns]
    except ValueError as exc:
        raise SystemExit(f"ERROR: invalid static_ip, gateway or dns: {exc}") from exc
    return cidr, gw, servers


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
    else:
        key_mgmt, pmf = ("SAE", "2") if security == "wpa3" else ("WPA-PSK SAE", "1")
        wpa_lines.extend(
            [
                "    proto=RSN",
                f"    key_mgmt={key_mgmt}",
                "    pairwise=CCMP",
                f"    ieee80211w={pmf}",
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


def resolve_distro(
    cfg: dict,
    distro: str | None = None,
    *,
    registry: distro_registry.DistroRegistry | None = None,
) -> str:
    """Pick the target distro from the caller and the config file; they must agree when both are set."""
    reg = registry or distro_registry.REGISTRY
    raw_cfg = cfg.get("distro")
    from_cfg = str(raw_cfg).strip().lower() if raw_cfg is not None else ""
    allowed = reg.order
    for value in (distro, from_cfg):
        if value and value not in allowed:
            expected = ", ".join(repr(d) for d in allowed)
            raise SystemExit(f"ERROR: invalid distro {value!r} (expected one of: {expected})")
    if distro and from_cfg and distro != from_cfg:
        raise SystemExit(f"ERROR: config sets distro {from_cfg!r}, but the target image is {distro!r}")
    return distro or from_cfg or reg.default_distro


def _nm_ssid(ssid: str) -> str:
    if NM_PLAIN_SSID_RE.match(ssid):
        return ssid
    return "".join(f"{byte};" for byte in ssid.encode("utf-8"))


def _nm_value(val: str) -> str:
    """Escape a string for a NetworkManager keyfile (GKeyFile rules)."""
    if CONTROL_CHAR_RE.search(val):
        raise SystemExit("ERROR: network settings cannot contain control characters or newlines")
    out = val.replace("\\", "\\\\")
    if out.startswith(" "):
        out = "\\s" + out[1:]
    if out.endswith(" "):
        out = out[:-1] + "\\s"
    return out


def _nm_file(name: str, sections: list[tuple[str, list[str]]]) -> tuple[str, str, str, str]:
    lines = ["# Managed by headless-phone first-boot cloud-init seed."]
    for section, entries in sections:
        lines += ["", f"[{section}]", *entries]
    return (f"{NM_CONNECTIONS_DIR}/{name}.nmconnection", "0600", "root:root", "\n".join(lines) + "\n")


def _nm_wifi_security(security: str, psk: str, *, ap: bool) -> list[tuple[str, list[str]]]:
    if security == "open":
        return []
    if security == "wpa3":
        entries = ["key-mgmt=sae", "pmf=3"]
    else:
        # A client leaves pmf unset, so that a device's own NetworkManager default applies.
        entries = ["key-mgmt=wpa-psk"]
        if ap:
            entries += ["proto=rsn;", "pairwise=ccmp;", "group=ccmp;"]
    return [("wifi-security", [*entries, f"psk={_nm_value(psk)}"])]


def _build_nm_wifi_client_file(ssid: str, security: str, psk: str) -> tuple[str, str, str, str]:
    return _nm_file(
        "headless-wifi",
        [
            (
                "connection",
                [
                    "id=headless-wifi",
                    "type=wifi",
                    "interface-name=wlan0",
                    "autoconnect=true",
                    "autoconnect-priority=10",
                ],
            ),
            ("wifi", ["mode=infrastructure", f"ssid={_nm_ssid(ssid)}"]),
            *_nm_wifi_security(security, psk, ap=False),
            ("ipv4", ["method=auto"]),
            ("ipv6", ["method=auto"]),
        ],
    )


def _build_nm_wifi_ap_file(ssid: str, security: str, psk: str, band: str, ap_cidr: str) -> tuple[str, str, str, str]:
    return _nm_file(
        "headless-wifi-ap",
        [
            (
                "connection",
                [
                    "id=headless-wifi-ap",
                    "type=wifi",
                    "interface-name=wlan0",
                    "autoconnect=true",
                    "autoconnect-priority=20",
                ],
            ),
            ("wifi", ["mode=ap", f"band={NM_WIFI_AP_BAND[band]}", f"ssid={_nm_ssid(ssid)}"]),
            *_nm_wifi_security(security, psk, ap=True),
            ("ipv4", ["method=shared", f"address1={ap_cidr}"]),
            ("ipv6", ["method=disabled"]),
        ],
    )


def _build_nm_wired_file(static_ip: str, gateway: str, dns: list[str]) -> tuple[str, str, str, str]:
    cidr, gw, servers = _validate_wired_network(static_ip, gateway, dns)
    address = f"{cidr},{gw}" if gw else cidr
    dns4 = "".join(f"{ip};" for ip in servers if ip.version == 4)
    dns6 = "".join(f"{ip};" for ip in servers if ip.version == 6)
    return _nm_file(
        "headless-wired",
        [
            ("connection", ["id=headless-wired", "type=ethernet", "autoconnect=true", "autoconnect-priority=100"]),
            # The same interfaces as the Debian seed: not the USB gadget link or container interfaces.
            ("match", ["interface-name=en*;eth*;"]),
            ("ipv4", ["method=manual", f"address1={address}", *([f"dns={dns4}"] if dns4 else [])]),
            ("ipv6", ["method=auto", *([f"dns={dns6}"] if dns6 else [])]),
        ],
    )


def build_seed(
    cfg: dict,
    *,
    image_factory_user: str | None = None,
    distro: str | None = None,
    registry: distro_registry.DistroRegistry | None = None,
) -> dict[str, str]:
    """Render the NoCloud files. `distro` defaults to cfg["distro"], then the registry default."""
    reg = registry or distro_registry.REGISTRY
    target_distro = resolve_distro(cfg, distro, registry=reg)
    distro_spec = reg.get(target_distro)
    uses_nm = distro_spec.network_backend == "networkmanager"
    raw_hostname = cfg.get("hostname")
    hostname = str(raw_hostname).strip() if raw_hostname is not None else ""
    if hostname and not HOSTNAME_RE.match(hostname):
        raise SystemExit(
            f"ERROR: invalid hostname {hostname!r} "
            "(must be 1-63 ASCII letters, digits, or hyphens and cannot start or end with a hyphen)"
        )

    username = str(cfg.get("user") or FACTORY_USER).strip()
    if username == "root":
        raise SystemExit(
            "ERROR: username 'root' is not allowed because sshd ships with PermitRootLogin no and root is locked; "
            "choose a non-root sudo user (e.g. 'admin' or 'ops')"
        )
    if not USERNAME_RE.match(username):
        raise SystemExit(f"ERROR: invalid Linux username: {username!r}")

    effective_factory_user = FACTORY_USER
    if image_factory_user is not None:
        cand_factory = str(image_factory_user).strip()
        if cand_factory:
            effective_factory_user = cand_factory

    raw_password = cfg.get("password")
    password: str | None = None
    if raw_password is not None:
        password = str(raw_password)
        if password == "":
            raise SystemExit("ERROR: password cannot be empty (omit --password/password to keep existing password)")
    ssh_keys = validate_ssh_keys(list(cfg.get("ssh_authorized_keys") or []))
    disable_pwauth = bool(cfg.get("disable_password_auth", False))
    if disable_pwauth and not ssh_keys:
        raise SystemExit("ERROR: disable_password_auth requires at least one valid SSH public key")
    if username != effective_factory_user and password is None and not ssh_keys:
        alt_hint = (
            f" (or pass --user {effective_factory_user} to keep the legacy account)"
            if effective_factory_user != FACTORY_USER
            else ""
        )
        raise SystemExit(
            f"ERROR: creating admin user {username!r} locks the image's default {effective_factory_user!r} account — "
            f"provide a non-empty password or at least one valid SSH public key so you are not locked out{alt_hint}"
        )

    instance_id = cfg.get("instance_id") or f"headless-{uuid.uuid4().hex[:12]}"

    # meta-data
    meta_lines = [f"instance-id: {yaml_scalar(str(instance_id))}"]
    if hostname:
        meta_lines.append(f"local-hostname: {yaml_scalar(hostname)}")
    meta_data = "\n".join(meta_lines) + "\n"

    # user-data (cloud-config)
    ud: list[str] = ["#cloud-config"]
    if hostname:
        ud.append(f"hostname: {yaml_scalar(hostname)}")
        ud.append("manage_etc_hosts: true")

    ud.append(f"ssh_pwauth: {'false' if disable_pwauth else 'true'}")
    ud.append("users:")
    ud.append(f"  - name: {yaml_scalar(username)}")
    ud.append(f"    groups: [{', '.join(distro_spec.user_groups)}]")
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
        ud.append(f"      password: {yaml_scalar(password)}")
        ud.append("      type: text")

    # Lock the image's actual factory account early in cloud-init bootcmd (before ssh.service starts)
    # whenever switching users or providing explicit login credentials on a potentially custom DEFAULT_USER build.
    if username != effective_factory_user or password is not None or ssh_keys:
        ud.append("bootcmd:")
        ud.append(f"  - {yaml_scalar(_build_early_factory_lock_cmd(username, str(instance_id)))}")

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
        if wifi_security != "open":
            if CONTROL_CHAR_RE.search(wifi_psk):
                raise SystemExit("ERROR: wifi_psk cannot contain control characters or newlines")
            allow_raw_hex = has_wifi_client and wifi_security == "wpa2"
            is_valid_ascii = 8 <= len(wifi_psk) <= 63 and bool(PRINTABLE_ASCII_RE.match(wifi_psk))
            is_valid_raw = allow_raw_hex and bool(WPA_RAW_PSK_RE.match(wifi_psk))
            if not (is_valid_ascii or is_valid_raw):
                suffix = " or 64 hex digits" if allow_raw_hex else ""
                raise SystemExit(f"ERROR: wifi_psk must be 8-63 printable ASCII characters{suffix}")
            if has_wifi_ap and not uses_nm and ('"' in wifi_psk or "\\" in wifi_psk):
                raise SystemExit('ERROR: wifi_psk in Debian AP mode cannot contain double quotes (") or backslashes (\\)')
        if has_wifi_ap:
            if wifi_ap_band not in WIFI_AP_BAND_FREQ:
                raise SystemExit(f"ERROR: invalid wifi_ap_band {wifi_ap_band!r} (expected '2.4ghz' or '5ghz')")
            if wifi_ap_band == "5ghz" and not wifi_country:
                raise SystemExit("ERROR: wifi_country (2-letter code, e.g. US) is required for a 5 GHz Access Point")
            ap_cidr, ap_pool_offset, ap_pool_size = _parse_ap_ipv4_cidr(raw_wifi_ap_ip)

    static_ip = cfg.get("static_ip")
    gateway = cfg.get("gateway")
    dns = list(cfg.get("dns") or [])
    if static_ip:
        static_ip_norm, gateway_norm, dns_addrs = _validate_wired_network(
            str(static_ip).strip(),
            str(gateway or "").strip(),
            [str(d).strip() for d in dns],
        )
        static_ip = static_ip_norm
        gateway = gateway_norm or None
        dns = [str(ip) for ip in dns_addrs]

    write_files: list[tuple[str, str, str, str]] = []
    nm_profiles: list[str] = []
    if uses_nm:
        # As with Netplan, static_ip is for wired Ethernet; Wi-Fi clients use DHCP.
        if static_ip:
            nm_profiles.append("headless-wired")
            write_files.append(
                _build_nm_wired_file(str(static_ip).strip(), str(gateway or "").strip(), [str(d).strip() for d in dns])
            )
        if has_wifi_client:
            nm_profiles.append("headless-wifi")
            write_files.append(_build_nm_wifi_client_file(wifi_ssid, wifi_security, wifi_psk))
        elif has_wifi_ap:
            nm_profiles.append("headless-wifi-ap")
            write_files.append(_build_nm_wifi_ap_file(wifi_ssid, wifi_security, wifi_psk, wifi_ap_band, ap_cidr))
        if wifi_country:
            write_files.append(
                (
                    "/etc/modprobe.d/90-headless-regdom.conf",
                    "0644",
                    "root:root",
                    f"options cfg80211 ieee80211_regdom={wifi_country}\n",
                )
            )
    elif has_wifi_ap:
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

    # cloud-init applies `groups:` only to users it creates, so pre-existing users receive optional groups here.
    optional_groups = " ".join(distro_spec.optional_groups)
    runcmd: list[str] = []
    if optional_groups:
        runcmd.append(
            # Grant optional container/hardware groups only when present in the image
            # (consistent across INSTALL_DOCKER=0/1 and devices with varying hardware groups).
            f'for g in {optional_groups}; do if getent group "$g" >/dev/null; then usermod -aG "$g" {username}; fi; done'
        )
    if uses_nm:
        if has_wifi:
            runcmd.append("rfkill unblock wifi 2>/dev/null || true")
        if wifi_country:
            runcmd.append(f"iw reg set {wifi_country} 2>/dev/null || true")
        if nm_profiles:
            runcmd.append("nmcli connection reload 2>/dev/null || true")
            # Replaces a default DHCP profile that is already up. Without a link this fails,
            # and NetworkManager connects by itself later.
            runcmd.extend(f"nmcli --wait 0 connection up id {name} 2>/dev/null || true" for name in nm_profiles)
    elif has_wifi_ap:
        runcmd.append(
            "systemctl daemon-reload && (networkctl reload 2>/dev/null || true) && (networkctl reconfigure wlan0 2>/dev/null || true) && systemctl enable --now --no-block headless-wifi-ap.service"
        )
    if distro_spec.ssh_service != "ssh.service":
        # Pick up ssh_pwauth when the distro's SSH unit is not Debian's ssh.service.
        runcmd.append(
            f"systemctl try-reload-or-restart {distro_spec.ssh_service} 2>/dev/null || "
            "systemctl try-reload-or-restart ssh.service 2>/dev/null || true"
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
    if uses_nm:
        if nm_profiles:
            # Otherwise cloud-init writes its own DHCP profile, with a higher priority than ours.
            files["network-config"] = "config: disabled\n"
    elif has_wifi or static_ip:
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
    # Remove obsolete optional seed files (such as stale Wi-Fi credentials in network-config)
    # when regenerating into an existing seed directory.
    if "network-config" not in files:
        stale = out_dir / "network-config"
        if stale.exists() or stale.is_symlink():
            stale.unlink()
    for name, content in files.items():
        p = out_dir / name
        p.write_text(content, encoding="utf-8", newline="\n")
        if os.name == "posix":
            os.chmod(p, 0o600 if name in ("user-data", "network-config") else 0o644)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an optional cloud-init NoCloud seed directory.")
    parser.add_argument("-o", "--out", type=Path, required=True, help="Output directory for NoCloud seed files")
    parser.add_argument("--config", type=Path, default=None, help="Optional YAML config file")
    parser.add_argument("--distro", choices=DISTROS, default=None, help="OS of the target image (default: debian)")
    parser.add_argument("--hostname", default=None, help="Device hostname")
    parser.add_argument("--user", default=None, help="Admin username (default: admin; non-default locks factory user)")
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

    if args.distro:
        cfg["distro"] = args.distro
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

    files = build_seed(cfg)
    write_seed_dir(args.out, files)
    for name, content in files.items():
        print(f"Wrote {args.out / name} ({len(content)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
