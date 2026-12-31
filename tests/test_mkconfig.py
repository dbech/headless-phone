#!/usr/bin/env python3
"""Unit tests for tools/mkconfig.py and the distro detection in tools/flash.py."""

from __future__ import annotations

import configparser
import contextlib
import io
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
import flash  # noqa: E402
import mkconfig  # noqa: E402


SAMPLE_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test@host"


class TestMkConfig(unittest.TestCase):
    def test_default_keeps_password_auth_enabled(self) -> None:
        files = mkconfig.build_seed({"hostname": "raven-lab"})
        self.assertIn("ssh_pwauth: true", files["user-data"])
        self.assertIn('hostname: "raven-lab"', files["user-data"])
        self.assertIn('local-hostname: "raven-lab"', files["meta-data"])
        self.assertNotIn("network-config", files)

    def test_disable_password_auth_requires_valid_key(self) -> None:
        with self.assertRaises(SystemExit):
            mkconfig.build_seed({"disable_password_auth": True})

        files = mkconfig.build_seed({"disable_password_auth": True, "ssh_authorized_keys": [SAMPLE_KEY]})
        self.assertIn("ssh_pwauth: false", files["user-data"])
        self.assertIn(SAMPLE_KEY, files["user-data"])

    def test_wifi_and_static_ip_render_netplan_v2(self) -> None:
        files = mkconfig.build_seed(
            {
                "wifi_ssid": "LabWiFi",
                "wifi_psk": "supersecret",
                "static_ip": "192.168.88.50/24",
                "gateway": "192.168.88.1",
                "dns": ["1.1.1.1"],
            }
        )
        nc = files["network-config"]
        self.assertIn("version: 2", nc)
        self.assertIn("renderer: networkd", nc)
        self.assertIn('"en*"', nc)
        self.assertIn('"eth*"', nc)
        self.assertIn('"192.168.88.50/24"', nc)
        self.assertIn('"LabWiFi":', nc)
        self.assertIn('password: "supersecret"', nc)

    def test_non_default_user_locks_factory_account(self) -> None:
        files = mkconfig.build_seed({"user": "ops", "ssh_authorized_keys": [SAMPLE_KEY]})
        self.assertIn('name: "ops"', files["user-data"])
        self.assertIn("groups: [sudo, dialout, plugdev]", files["user-data"])
        self.assertIn(
            '"for g in docker kvm audio video render; do if getent group \\"$g\\" >/dev/null; then usermod -aG \\"$g\\" ops; fi; done"',
            files["user-data"],
        )
        self.assertIn("bootcmd:", files["user-data"])
        self.assertIn("/etc/headless-phone/factory-user", files["user-data"])
        self.assertIn('fusers=\\"admin pixel\\"', files["user-data"])
        self.assertIn('passwd -l \\"$fuser\\"', files["user-data"])
        self.assertIn("00-headless-factory-lock-fail.conf", files["user-data"])

    def test_legacy_pixel_image_factory_user_lockout_guard(self) -> None:
        # Published <= v0.6.0 rootfs images lack /etc/headless-phone/factory-user, so tools/flash.py
        # infers image_factory_user="pixel". Seeding such an image with default admin and no credentials
        # must fail closed rather than creating a passwordless admin and locking pixel.
        with self.assertRaises(SystemExit):
            mkconfig.build_seed({"hostname": "sony-node1"}, image_factory_user="pixel")

        # Providing an SSH key creates admin and locks legacy pixel via bootcmd.
        files = mkconfig.build_seed(
            {"hostname": "sony-node1", "ssh_authorized_keys": [SAMPLE_KEY]},
            image_factory_user="pixel",
        )
        self.assertIn('name: "admin"', files["user-data"])
        self.assertIn("bootcmd:", files["user-data"])
        self.assertIn("/etc/headless-phone/factory-user", files["user-data"])

        # Explicitly keeping user=pixel on a legacy pixel image works without credentials or bootcmd lock.
        keep_legacy = mkconfig.build_seed({"hostname": "sony-node1", "user": "pixel"}, image_factory_user="pixel")
        self.assertIn('name: "pixel"', keep_legacy["user-data"])
        self.assertNotIn("bootcmd:", keep_legacy["user-data"])

    def test_wifi_ssid_help_is_not_stale(self) -> None:
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "mkconfig.py"), "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--wifi-ssid", res.stdout)
        self.assertIn("--wifi-mode", res.stdout)
        self.assertNotIn("Phase 3+", res.stdout)
        self.assertNotIn("bcmdhd4389", res.stdout)

    def test_wifi_client_preserves_spaces_and_raw_64_hex_psk(self) -> None:
        raw_psk = "a" * 64
        files = mkconfig.build_seed(
            {
                "wifi_ssid": " Lab WiFi ",
                "wifi_psk": raw_psk,
            }
        )
        nc = yaml.safe_load(files["network-config"])
        aps = nc["wifis"]["wlan0"]["access-points"]
        self.assertIn(" Lab WiFi ", aps)
        self.assertEqual(aps[" Lab WiFi "]["password"], raw_psk)

    def test_wifi_client_wpa3_and_country(self) -> None:
        files = mkconfig.build_seed(
            {
                "wifi_mode": "client",
                "wifi_ssid": "LabWPA3",
                "wifi_security": "wpa3",
                "wifi_psk": "supersecret123",
                "wifi_country": "au",
            }
        )
        nc = yaml.safe_load(files["network-config"])
        wlan0 = nc["wifis"]["wlan0"]
        self.assertEqual(wlan0["regulatory-domain"], "AU")
        self.assertEqual(wlan0["access-points"]["LabWPA3"]["auth"]["key-management"], "sae")
        self.assertEqual(wlan0["access-points"]["LabWPA3"]["auth"]["password"], "supersecret123")

    def test_wifi_ap_mode_generates_valid_wpa_networkd_and_service(self) -> None:
        files = mkconfig.build_seed(
            {
                "hostname": "raven-ap",
                "wifi_mode": "ap",
                "wifi_ssid": "RavenAP",
                "wifi_security": "wpa2",
                "wifi_psk": "hotspotpass123",
                "wifi_country": "US",
                "wifi_ap_band": "5ghz",
                "wifi_ap_ip": "192.168.4.1/24",
            }
        )
        ud = yaml.safe_load(files["user-data"])
        nc = yaml.safe_load(files["network-config"])
        self.assertIn("ethernets", nc)
        self.assertNotIn("wifis", nc)

        wf_by_path = {entry["path"]: entry for entry in ud["write_files"]}
        wpa = wf_by_path["/etc/headless-phone/wifi-ap-wpa.conf"]
        self.assertEqual(wpa["permissions"], "0600")
        self.assertIn("ap_scan=2", wpa["content"])
        self.assertIn("country=US", wpa["content"])
        self.assertIn("sae_pwe=2", wpa["content"])
        self.assertIn('ssid="RavenAP"', wpa["content"])
        self.assertIn("mode=2", wpa["content"])
        self.assertIn("frequency=5180", wpa["content"])
        self.assertIn("key_mgmt=WPA-PSK SAE", wpa["content"])
        self.assertIn("ieee80211w=1", wpa["content"])
        self.assertIn('psk="hotspotpass123"', wpa["content"])

        net = wf_by_path["/etc/systemd/network/05-headless-wifi-ap.network"]
        self.assertIn("RequiredForOnline=no", net["content"])
        self.assertIn("Address=192.168.4.1/24", net["content"])
        self.assertIn("DHCPServer=yes", net["content"])
        self.assertIn("KeepConfiguration=static", net["content"])
        self.assertIn("PoolOffset=10", net["content"])
        self.assertIn("PoolSize=100", net["content"])

        svc = wf_by_path["/etc/systemd/system/headless-wifi-ap.service"]
        self.assertIn("Conflicts=wpa_supplicant@wlan0.service wpa_supplicant-nl80211@wlan0.service", svc["content"])
        self.assertIn("ExecStartPre=-/usr/sbin/iw reg set US", svc["content"])
        self.assertIn("/usr/sbin/wpa_supplicant -c /etc/headless-phone/wifi-ap-wpa.conf", svc["content"])
        self.assertTrue(any("headless-wifi-ap.service" in cmd for cmd in ud["runcmd"]))

    def test_wifi_ap_special_ssid_open_and_validation(self) -> None:
        files = mkconfig.build_seed(
            {
                "wifi_mode": "ap",
                "wifi_ssid": 'Test "AP" #1',
                "wifi_security": "open",
                "wifi_ap_ip": "10.99.0.1/28",
            }
        )
        ud = yaml.safe_load(files["user-data"])
        wf_by_path = {entry["path"]: entry for entry in ud["write_files"]}
        wpa_text = wf_by_path["/etc/headless-phone/wifi-ap-wpa.conf"]["content"]
        self.assertIn(f"ssid={'Test \"AP\" #1'.encode('utf-8').hex()}", wpa_text)
        self.assertIn("key_mgmt=NONE", wpa_text)
        self.assertNotIn("psk=", wpa_text)
        net_text = wf_by_path["/etc/systemd/network/05-headless-wifi-ap.network"]["content"]
        self.assertIn("Address=10.99.0.1/28", net_text)
        self.assertNotIn("PoolOffset=", net_text)

        for bad_cfg in (
            {"wifi_mode": "ap"},
            # Fail closed: omitting wifi_psk and wifi_security in AP mode must NOT silently create an open AP
            {"wifi_mode": "ap", "wifi_ssid": "MissingPsk"},
            {"wifi_mode": "ap", "wifi_ssid": "FiveGNoCountry", "wifi_psk": "password123", "wifi_ap_band": "5ghz"},
            {"wifi_mode": "ap", "wifi_ssid": "TrailingNewline", "wifi_psk": "password123\n"},
            {"wifi_mode": "ap", "wifi_ssid": "BadQuote", "wifi_psk": 'pass"word123'},
            {"wifi_mode": "ap", "wifi_ssid": "BadDottedMask", "wifi_security": "open", "wifi_ap_ip": "10.42.0.1/255.255.255.0"},
            {"wifi_mode": "ap", "wifi_ssid": "BadZeroPrefix", "wifi_security": "open", "wifi_ap_ip": "10.42.0.1/08"},
            {"wifi_mode": "ap", "wifi_ssid": "BadNet", "wifi_security": "open", "wifi_ap_ip": "10.42.0.0/24"},
            {"wifi_mode": "ap", "wifi_ssid": "BadMask", "wifi_security": "open", "wifi_ap_ip": "10.42.0.1/30"},
            {"wifi_mode": "ap", "wifi_ssid": "BadLoop", "wifi_security": "open", "wifi_ap_ip": "127.0.0.1/24"},
            {"wifi_mode": "client", "wifi_ssid": "ClientWithApBand", "wifi_ap_band": "5ghz"},
            {"wifi_mode": "client", "wifi_ssid": "ClientWithApIp", "wifi_ap_ip": "192.168.4.1/24"},
            {"wifi_psk": "orphanpass123"},
            {"wifi_country": "US"},
            {"wifi_mode": "invalid", "wifi_ssid": "Test"},
        ):
            with self.assertRaises(SystemExit, msg=f"Expected rejection for {bad_cfg!r}"):
                mkconfig.build_seed(bad_cfg)

    def test_ssh_lockout_guards_emoji_yaml_and_stale_network_cleanup(self) -> None:
        # Lockout & wire-format SSH key guards
        for bad_cfg in (
            {"user": "ops"},  # custom user without password or SSH key
            {"user": "root", "password": "secret"},  # root login disabled by sshd
            {"password": ""},  # empty password
            {"hostname": "-bad-host"},  # invalid hostname
            {
                "disable_password_auth": True,
                "ssh_authorized_keys": ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyDataForHeadlessPhoneTesting123456 bad"],
            },  # invalid 65-char Base64
            {
                "disable_password_auth": True,
                "ssh_authorized_keys": ["ssh-ed25519 AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA bad"],
            },  # valid Base64, invalid SSH wire format
        ):
            with self.assertRaises(SystemExit, msg=f"Expected rejection for {bad_cfg!r}"):
                mkconfig.build_seed(bad_cfg)

        # Emoji / non-BMP UTF-8 values must not produce UTF-16 surrogates in YAML
        emoji_files = mkconfig.build_seed({"wifi_ssid": "Lab📶Phone", "wifi_psk": "secret1234"})
        nc = yaml.safe_load(emoji_files["network-config"])
        aps = nc["wifis"]["wlan0"]["access-points"]
        self.assertIn("Lab📶Phone", aps)

        # Early bootcmd factory-account lock passes POSIX sh -n and scopes stamp per instance_id
        seed_a = mkconfig.build_seed({"instance_id": "inst-1", "user": "ops", "ssh_authorized_keys": [SAMPLE_KEY]})
        custom_files = mkconfig.build_seed({"instance_id": "inst-2", "user": "ops", "ssh_authorized_keys": [SAMPLE_KEY]})
        ud_a = yaml.safe_load(seed_a["user-data"])
        ud = yaml.safe_load(custom_files["user-data"])
        self.assertIn("bootcmd", ud)
        self.assertNotEqual(ud_a["bootcmd"][0], ud["bootcmd"][0])
        sh_chk = subprocess.run(["sh", "-n"], input=ud["bootcmd"][0], text=True, capture_output=True, check=False)
        self.assertEqual(sh_chk.returncode, 0, sh_chk.stderr)

        # Regenerating into an existing seed dir without Wi-Fi removes stale network-config
        with tempfile.TemporaryDirectory() as td:
            out_dir = pathlib.Path(td)
            mkconfig.write_seed_dir(out_dir, emoji_files)
            self.assertTrue((out_dir / "network-config").is_file())
            mkconfig.write_seed_dir(out_dir, custom_files)
            self.assertFalse((out_dir / "network-config").exists())

    def test_debian_wired_validation_and_psk_consistency_bugs_221_222(self) -> None:
        """BUG221 & BUG222: Debian validates static_ip/gateway/dns and enforces consistent wifi_psk rules."""
        for bad_cfg in (
            {"static_ip": "192.0.2.5"},
            {"static_ip": "not-a-cidr/24"},
            {"static_ip": "192.0.2.5/24", "gateway": "router"},
            {"static_ip": "192.0.2.5/24", "dns": ["1.1.1.1;evil"]},
            {"wifi_ssid": "Lab", "wifi_psk": "short"},
            {"wifi_ssid": "Lab", "wifi_psk": "g" * 64},
            {"wifi_ssid": "Lab", "wifi_psk": "supersecret\x07"},
            {"wifi_ssid": "Lab", "wifi_psk": "supersecr\u00e8t"},
            {"wifi_ssid": "Lab", "wifi_security": "wpa3", "wifi_psk": "short"},
            {"wifi_ssid": "Lab", "wifi_security": "wpa3", "wifi_psk": "a" * 64},
            {"wifi_mode": "ap", "wifi_ssid": "LabAP", "wifi_psk": "back\\slash12"},
        ):
            with self.subTest(cfg=bad_cfg), self.assertRaises(SystemExit):
                mkconfig.build_seed(bad_cfg)

        # Arch AP mode allows quotes and backslashes (NetworkManager keyfile escapes them cleanly)
        arch_ap = mkconfig.build_seed(
            {"wifi_mode": "ap", "wifi_ssid": "LabAP", "wifi_psk": 'pass"\\word12'},
            distro="arch",
        )
        self.assertIn("headless-wifi-ap.nmconnection", arch_ap["user-data"])

        # Arch wpa3 rejects short / control / non-ASCII PSKs
        for bad_psk in ("short", "supersecret\x07", "supersecr\u00e8t", "a" * 64):
            with self.subTest(psk=bad_psk), self.assertRaises(SystemExit):
                mkconfig.build_seed({"wifi_ssid": "Lab", "wifi_security": "wpa3", "wifi_psk": bad_psk}, distro="arch")


class TestArchSeed(unittest.TestCase):
    NM_DIR = "/etc/NetworkManager/system-connections"

    def seed(self, cfg: dict) -> tuple[dict, dict[str, str]]:
        """Return the parsed user-data and the written files by path."""
        files = mkconfig.build_seed(cfg, distro="arch")
        ud = yaml.safe_load(files["user-data"])
        written = {entry["path"]: entry["content"] for entry in ud.get("write_files", [])}
        for entry in ud.get("write_files", []):
            if entry["path"].endswith(".nmconnection"):
                self.assertEqual((entry["permissions"], entry["owner"]), ("0600", "root:root"))
        if any(path.endswith(".nmconnection") for path in written):
            # cloud-init must not add a DHCP profile of its own
            self.assertEqual(files["network-config"], "config: disabled\n")
            self.assertTrue(any(cmd.startswith("nmcli connection reload") for cmd in ud["runcmd"]))
        else:
            self.assertNotIn("network-config", files)
        self.assertFalse([path for path in written if path.startswith("/etc/systemd/")])
        for cmd in ud["runcmd"]:
            check = subprocess.run(["sh", "-n"], input=cmd, text=True, capture_output=True, check=False)
            self.assertEqual(check.returncode, 0, f"{cmd}: {check.stderr}")
        return ud, written

    def profile(self, written: dict[str, str], name: str) -> configparser.ConfigParser:
        ini = configparser.ConfigParser(interpolation=None, delimiters=("=",), comment_prefixes=("#",))
        ini.read_string(written[f"{self.NM_DIR}/{name}.nmconnection"])
        return ini

    def test_debian_is_the_default_and_unchanged(self) -> None:
        cfg = {
            "instance_id": "i-1",
            "hostname": "node",
            "wifi_ssid": "Lab",
            "wifi_psk": "supersecret",
            "static_ip": "192.0.2.5/24",
        }
        plain = mkconfig.build_seed(cfg)
        self.assertEqual(plain, mkconfig.build_seed(cfg, distro="debian"))
        self.assertEqual(plain, mkconfig.build_seed({**cfg, "distro": "debian"}))
        self.assertIn("wifis:", plain["network-config"])
        self.assertNotIn("nmconnection", plain["user-data"])

    def test_distro_from_config_file_and_conflicts(self) -> None:
        self.assertIn("wheel", mkconfig.build_seed({"distro": "arch"})["user-data"])
        with self.assertRaisesRegex(SystemExit, "config sets distro 'arch'"):
            mkconfig.build_seed({"distro": "arch"}, distro="debian")
        with self.assertRaisesRegex(SystemExit, "invalid distro"):
            mkconfig.build_seed({"distro": "fedora"})

    def test_cli_option(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cmd = [sys.executable, str(REPO_ROOT / "tools" / "mkconfig.py"), "-o", td, "--wifi-ssid", "Lab"]
            subprocess.run([*cmd, "--distro", "arch"], check=True, capture_output=True)
            self.assertIn("headless-wifi.nmconnection", (pathlib.Path(td) / "user-data").read_text("utf-8"))
            bad = subprocess.run([*cmd, "--distro", "fedora"], check=False, capture_output=True)
            self.assertNotEqual(bad.returncode, 0)

    def test_user_groups_and_login(self) -> None:
        ud, written = self.seed(
            {"user": "ops", "password": "pw", "ssh_authorized_keys": [SAMPLE_KEY], "runcmd": ["echo last"]}
        )
        user = ud["users"][0]
        self.assertEqual(
            user["groups"], ["wheel", "dialout", "plugdev", "kvm", "audio", "video", "render", "input"]
        )
        self.assertEqual(user["sudo"], "ALL=(ALL) NOPASSWD:ALL")
        self.assertEqual(user["ssh_authorized_keys"], [SAMPLE_KEY])
        self.assertEqual(ud["chpasswd"]["users"][0]["password"], "pw")
        self.assertIn("passwd -l", ud["bootcmd"][0])
        self.assertIn("wheel dialout plugdev docker kvm audio video render input", ud["runcmd"][0])
        self.assertTrue(any("sshd.service" in cmd for cmd in ud["runcmd"]))
        self.assertEqual(ud["runcmd"][-1], "echo last")
        self.assertEqual(written, {})

    def test_wifi_client(self) -> None:
        cases = {
            "open": ({}, None),
            "wpa2": ({"wifi_psk": "supersecret"}, {"key-mgmt": "wpa-psk", "psk": "supersecret"}),
            "raw key": ({"wifi_psk": "a" * 64}, {"key-mgmt": "wpa-psk", "psk": "a" * 64}),
            "wpa3": (
                {"wifi_psk": "supersecret", "wifi_security": "wpa3"},
                {"key-mgmt": "sae", "pmf": "3", "psk": "supersecret"},
            ),
        }
        for name, (extra, security) in cases.items():
            with self.subTest(name=name):
                _, written = self.seed({"wifi_ssid": "Lab WiFi", **extra})
                ini = self.profile(written, "headless-wifi")
                self.assertEqual(
                    dict(ini["connection"]),
                    {
                        "id": "headless-wifi",
                        "type": "wifi",
                        "interface-name": "wlan0",
                        "autoconnect": "true",
                        "autoconnect-priority": "10",
                    },
                )
                self.assertEqual(dict(ini["wifi"]), {"mode": "infrastructure", "ssid": "Lab WiFi"})
                self.assertEqual(ini["ipv4"]["method"], "auto")
                self.assertEqual(ini["ipv6"]["method"], "auto")
                self.assertEqual(dict(ini["wifi-security"]) if "wifi-security" in ini else None, security)

    def test_wifi_country(self) -> None:
        ud, written = self.seed({"wifi_ssid": "Lab", "wifi_country": "au"})
        self.assertEqual(
            written["/etc/modprobe.d/90-headless-regdom.conf"].strip(), "options cfg80211 ieee80211_regdom=AU"
        )
        self.assertIn("iw reg set AU 2>/dev/null || true", ud["runcmd"])

    def test_special_characters_are_escaped(self) -> None:
        for ssid in (" Lab ", "Lab\U0001f4f6", "a;b", "12345", 'x="y"', "back\\slash"):
            with self.subTest(ssid=ssid):
                _, written = self.seed({"wifi_ssid": ssid})
                value = self.profile(written, "headless-wifi")["wifi"]["ssid"]
                self.assertRegex(value, r"^(\d+;)+$")
                self.assertEqual(bytes(int(b) for b in value.split(";")[:-1]).decode("utf-8"), ssid)
        _, written = self.seed({"wifi_ssid": "Lab", "wifi_psk": r" a\b;#=c "})
        self.assertIn("\npsk=\\sa\\\\b;#=c\\s\n", written[f"{self.NM_DIR}/headless-wifi.nmconnection"])

    def test_bad_network_values_are_refused(self) -> None:
        for cfg in (
            {"wifi_ssid": "Lab\n[ipv4]"},
            {"wifi_ssid": "Lab", "wifi_psk": "short"},
            {"wifi_ssid": "Lab", "wifi_psk": "g" * 64},
            {"wifi_ssid": "Lab", "wifi_psk": "supersecret\npmf=1"},
            {"wifi_ssid": "Lab", "wifi_psk": "supersecret\npmf=1", "wifi_security": "wpa3"},
            {"static_ip": "192.0.2.5"},
            {"static_ip": "192.0.2.5/24\nmethod=auto"},
            {"static_ip": "192.0.2.5/24", "gateway": "router"},
            {"static_ip": "192.0.2.5/24", "dns": ["1.1.1.1;evil"]},
        ):
            with self.subTest(cfg=cfg), self.assertRaises(SystemExit):
                mkconfig.build_seed(cfg, distro="arch")

    def test_wifi_access_point(self) -> None:
        base = {"wifi_mode": "ap", "wifi_ssid": "LabAP", "wifi_psk": "hotspotpass"}
        _, written = self.seed(base)
        ini = self.profile(written, "headless-wifi-ap")
        self.assertEqual(ini["connection"]["autoconnect-priority"], "20")
        self.assertEqual(ini["connection"]["interface-name"], "wlan0")
        self.assertEqual(dict(ini["wifi"]), {"mode": "ap", "band": "bg", "ssid": "LabAP"})
        self.assertEqual(
            dict(ini["wifi-security"]),
            {"key-mgmt": "wpa-psk", "proto": "rsn;", "pairwise": "ccmp;", "group": "ccmp;", "psk": "hotspotpass"},
        )
        self.assertEqual(dict(ini["ipv4"]), {"method": "shared", "address1": "10.42.0.1/24"})
        self.assertEqual(ini["ipv6"]["method"], "disabled")

        _, written = self.seed(
            {
                **base,
                "wifi_security": "wpa3",
                "wifi_ap_band": "5ghz",
                "wifi_country": "US",
                "wifi_ap_ip": "10.99.0.1/28",
            }
        )
        ini = self.profile(written, "headless-wifi-ap")
        self.assertEqual(ini["wifi"]["band"], "a")
        self.assertEqual(ini["ipv4"]["address1"], "10.99.0.1/28")
        self.assertEqual(dict(ini["wifi-security"]), {"key-mgmt": "sae", "pmf": "3", "psk": "hotspotpass"})

        _, written = self.seed({"wifi_mode": "ap", "wifi_ssid": "LabAP", "wifi_security": "open"})
        self.assertNotIn("wifi-security", self.profile(written, "headless-wifi-ap"))
        with self.assertRaises(SystemExit):  # never an open access point by accident
            mkconfig.build_seed({"wifi_mode": "ap", "wifi_ssid": "LabAP"}, distro="arch")

    def test_static_ip_is_for_wired_ethernet(self) -> None:
        _, written = self.seed(
            {
                "static_ip": "192.0.2.5/24",
                "gateway": "192.0.2.1",
                "dns": ["192.0.2.53", "2001:db8::53", "192.0.2.54"],
                "wifi_ssid": "Lab",
            }
        )
        ini = self.profile(written, "headless-wired")
        self.assertEqual(ini["connection"]["type"], "ethernet")
        self.assertEqual(ini["connection"]["autoconnect-priority"], "100")
        self.assertEqual(ini["match"]["interface-name"], "en*;eth*;")
        self.assertEqual(
            dict(ini["ipv4"]),
            {"method": "manual", "address1": "192.0.2.5/24,192.0.2.1", "dns": "192.0.2.53;192.0.2.54;"},
        )
        self.assertEqual(dict(ini["ipv6"]), {"method": "auto", "dns": "2001:db8::53;"})
        self.assertEqual(self.profile(written, "headless-wifi")["ipv4"]["method"], "auto")

        _, written = self.seed({"static_ip": "192.0.2.5/24"})
        self.assertEqual(dict(self.profile(written, "headless-wired")["ipv4"]), {"method": "manual", "address1": "192.0.2.5/24"})


@unittest.skipUnless(shutil.which("mkfs.ext4"), "mkfs.ext4 (e2fsprogs) is not installed")
class TestFlashDistroDetection(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

    def image(self, distro: str | None, name: str = "rootfs.ext4") -> pathlib.Path:
        tree = self.tmp / f"{name}.d"
        conf = tree / "etc" / "headless-phone"
        conf.mkdir(parents=True)
        (conf / "device").write_text("xun\n", encoding="utf-8")
        (conf / "factory-user").write_text("admin\n", encoding="utf-8")
        if distro is not None:
            (conf / "distro").write_text(distro, encoding="utf-8")
        img = self.tmp / name
        img.write_bytes(b"\0" * (4 * 1024 * 1024))
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(tree), str(img)], check=True, capture_output=True)
        return img

    def sparse(self, img: pathlib.Path) -> pathlib.Path:
        raw = img.read_bytes()
        blocks = len(raw) // 4096
        out = img.with_suffix(".simg")
        out.write_bytes(
            struct.pack("<IHHHHIIII", flash.SPARSE_HEADER_MAGIC, 1, 0, 28, 12, 4096, blocks, 1, 0)
            + struct.pack("<HHII", flash.SPARSE_CHUNK_RAW, 0, blocks, 12 + len(raw))
            + raw
        )
        return out

    def test_marker_is_read_from_raw_and_sparse_images(self) -> None:
        for index, (content, want) in enumerate(((None, "debian"), ("debian\n", "debian"), ("arch\n", "arch"))):
            img = self.image(content, f"ok{index}.ext4")
            for candidate in (img, self.sparse(img)):
                with self.subTest(content=content, image=candidate.name):
                    self.assertEqual(flash.validate_userdata_image(candidate)["distro"], want)
        for index, content in enumerate(("fedora\n", "", "Arch\n", "debian arch\n", "a" * 65)):
            img = self.image(content, f"bad{index}.ext4")
            for candidate in (img, self.sparse(img)):
                with self.subTest(content=content, image=candidate.name):
                    with self.assertRaisesRegex(SystemExit, "/etc/headless-phone/distro"):
                        flash.validate_userdata_image(candidate)

    def run_flash(self, img: pathlib.Path | None, *args: str) -> dict:
        """Run flash.py --dry-run past a stubbed boot set and return the arguments given to build_seed()."""
        boot = self.tmp / "boot.img"
        boot.write_bytes(b"")
        userdata = ["--userdata", str(img)] if img else []
        with (
            mock.patch.object(flash, "resolve_boot_plan", return_value=([("boot", boot)], {"header_version": 4})),
            mock.patch.object(flash, "build_seed", wraps=flash.build_seed) as seed,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            flash.main(["--boot-dir", str(self.tmp), "--slot", "a", "--dry-run", *userdata, *args])
        return dict(seed.call_args.kwargs) if seed.called else {}

    def test_flash_passes_the_distro_on_and_refuses_a_mismatch(self) -> None:
        arch, debian = self.image("arch\n", "arch.ext4"), self.image(None, "debian.ext4")
        self.assertEqual(self.run_flash(arch, "--hostname", "node")["distro"], "arch")
        self.assertEqual(self.run_flash(arch, "--distro", "arch", "--hostname", "node")["distro"], "arch")
        self.assertEqual(self.run_flash(debian, "--distro", "auto", "--hostname", "node")["distro"], "debian")
        self.assertEqual(self.run_flash(debian, "--distro", "debian"), {})
        for img, distro in ((arch, "debian"), (debian, "arch")):
            with self.subTest(distro=distro), self.assertRaisesRegex(SystemExit, f"--distro {distro} does not match"):
                self.run_flash(img, "--distro", distro)
        with self.assertRaisesRegex(SystemExit, "--distro requires --userdata"):
            self.run_flash(None, "--distro", "arch")
        config = self.tmp / "node.yaml"
        config.write_text("distro: debian\nhostname: node\n", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "config sets distro 'debian'"):
            self.run_flash(arch, "--config", str(config))

    def test_to_wsl_path_and_run_debugfs_pass_utf8_encoding_bug217(self) -> None:
        """BUG217: to_wsl_path and run_debugfs pass encoding='utf-8' to subprocess.run."""
        fake_ok = subprocess.CompletedProcess(["wsl"], 0, "/mnt/c/tmp/foo\n", "")
        with mock.patch.object(flash.subprocess, "run", return_value=fake_ok) as mock_run:
            self.assertEqual(flash.to_wsl_path(self.tmp / "foo"), "/mnt/c/tmp/foo")
            self.assertEqual(mock_run.call_args.kwargs.get("encoding"), "utf-8")

        fake_dbg = subprocess.CompletedProcess(["debugfs"], 0, "ok\n", "")
        with mock.patch.object(flash.subprocess, "run", return_value=fake_dbg) as mock_run:
            res = flash.run_debugfs(False, ["-R", "stat /", str(self.tmp / "rootfs.ext4")])
            self.assertEqual(res.returncode, 0)
            self.assertEqual(mock_run.call_args.kwargs.get("encoding"), "utf-8")


if __name__ == "__main__":
    unittest.main()
