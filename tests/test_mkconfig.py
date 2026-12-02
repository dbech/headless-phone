#!/usr/bin/env python3
"""Unit tests for tools/mkconfig.py."""

from __future__ import annotations

import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
import mkconfig  # noqa: E402


SAMPLE_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyDataForHeadlessPhoneTesting123456 test@host"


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

    def test_non_default_user_locks_factory_pixel_account(self) -> None:
        files = mkconfig.build_seed({"user": "ops", "ssh_authorized_keys": [SAMPLE_KEY]})
        self.assertIn('name: "ops"', files["user-data"])
        self.assertIn("groups: [sudo, dialout, plugdev]", files["user-data"])
        self.assertIn('"if getent group docker >/dev/null; then usermod -aG docker ops; fi"', files["user-data"])
        self.assertIn('"passwd -l pixel"', files["user-data"])


if __name__ == "__main__":
    unittest.main()
