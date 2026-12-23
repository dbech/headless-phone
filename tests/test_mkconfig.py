#!/usr/bin/env python3
"""Unit tests for tools/mkconfig.py."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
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
        import tempfile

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


if __name__ == "__main__":
    unittest.main()
