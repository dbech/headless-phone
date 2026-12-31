#!/usr/bin/env python3
"""Unit tests for examples/kismet/ (kismet_config, wifi-scan-bridge, gnss-nmea-bridge, kismet-hw-companion, setup)."""

from __future__ import annotations

import http.client
import http.server
import io
import json
import os
import pathlib
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._helpers import load_script_module

KISMET_DIR = REPO_ROOT / "examples" / "kismet"
CFG_PATH = KISMET_DIR / "kismet_config.py"
GNSS_PATH = KISMET_DIR / "gnss-nmea-bridge.py"
COMP_PATH = KISMET_DIR / "kismet-hw-companion.py"
WIFI_SCAN_PATH = KISMET_DIR / "wifi-scan-bridge.py"
AP_HOTSPOT_SH = KISMET_DIR / "ap-hotspot.sh"
SETUP_SH = KISMET_DIR / "setup.sh"
HW_BUTTONS_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "hw-buttons"

cfg_mod = load_script_module(CFG_PATH, "kismet_example_config")
gnss_mod = load_script_module(GNSS_PATH, "kismet_example_gnss")
comp_mod = load_script_module(COMP_PATH, "kismet_example_companion")
wifi_scan_mod = load_script_module(WIFI_SCAN_PATH, "kismet_example_wifi_scan")
hw_buttons_mod = load_script_module(HW_BUTTONS_PATH, "kismet_test_hw_buttons")


def _run_with_sigterm_in_wait(mod: object, runner: object) -> tuple[int, float]:
    """Run `runner()` while firing SIGTERM once `mod._wait_interruptible` is entered."""
    orig_wait = mod._wait_interruptible  # type: ignore[attr-defined]
    entered_wait = threading.Event()
    done = threading.Event()

    def wait_wrapper(*args, **kwargs):
        entered_wait.set()
        return orig_wait(*args, **kwargs)

    def send_term_in_wait() -> None:
        if not entered_wait.wait(timeout=10.0) or done.is_set():
            return
        if done.wait(timeout=0.05):
            return
        os.kill(os.getpid(), signal.SIGTERM)

    t = threading.Thread(target=send_term_in_wait, daemon=True)
    t.start()
    t0 = time.monotonic()
    try:
        with mock.patch.object(mod, "_wait_interruptible", side_effect=wait_wrapper):
            rc = runner()  # type: ignore[operator]
    finally:
        done.set()
        entered_wait.set()
        t.join(timeout=2.0)
    return rc, time.monotonic() - t0


def _nmea_with_checksum(body: str) -> str:
    csum = 0
    for ch in body.encode("ascii"):
        csum ^= ch
    return f"${body}*{csum:02X}"


class TestKismetConfig(unittest.TestCase):
    def test_detect_device_info_from_device_conf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conf = pathlib.Path(td) / "device.conf"
            conf.write_text(
                'DEVICE_CODENAME="pdx223"\nDEVICE_NAME="Sony Xperia 1 IV"\nDEVICE_SOC="sm8450"\n',
                encoding="utf-8",
            )
            info = cfg_mod.detect_device_info(device_conf=conf)
            self.assertEqual(info["codename"], "pdx223")
            self.assertEqual(info["name"], "Sony Xperia 1 IV")
            self.assertEqual(info["soc"], "sm8450")

    def test_discover_bluetooth_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bt = pathlib.Path(td)
            (bt / "hci0").mkdir()
            (bt / "hci1").mkdir()
            (bt / "hci0:12").mkdir()
            (bt / "bogus").mkdir()
            self.assertEqual(cfg_mod.discover_bluetooth_sources(bt), ["hci0", "hci1"])

    def test_discover_wifi_protects_onboard_and_selects_usb_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            net = root / "net"
            net.mkdir()

            (net / "eth0").mkdir()

            wlan0 = net / "wlan0"
            (wlan0 / "wireless").mkdir(parents=True)
            (wlan0 / "phy80211").mkdir()
            (wlan0 / "phy80211" / "name").write_text("phy0\n", encoding="utf-8")
            drv_ath = root / "drivers" / "ath11k_pci"
            drv_ath.mkdir(parents=True)
            (wlan0 / "device").mkdir()
            (wlan0 / "device" / "driver").symlink_to(drv_ath)

            wlx_ok = net / "wlx001122334455"
            (wlx_ok / "wireless").mkdir(parents=True)
            (wlx_ok / "phy80211").mkdir()
            (wlx_ok / "phy80211" / "name").write_text("phy1\n", encoding="utf-8")
            drv_mt = root / "drivers" / "mt76x2u"
            drv_mt.mkdir(parents=True)
            (wlx_ok / "device").mkdir()
            (wlx_ok / "device" / "driver").symlink_to(drv_mt)

            wlx_nomon = net / "wlxdeadbeef0001"
            (wlx_nomon / "wireless").mkdir(parents=True)
            (wlx_nomon / "phy80211").mkdir()
            (wlx_nomon / "phy80211" / "name").write_text("phy2\n", encoding="utf-8")

            iw_outputs = {
                "phy0": "Supported interface modes:\n\t\t * managed\n\t\t * AP\nBand 1:\n",
                "phy1": "Supported interface modes:\n\t\t * managed\n\t\t * monitor\nBand 1:\n",
                "phy2": "Supported interface modes:\n\t\t * managed\nBand 1:\n",
            }
            summary = cfg_mod.detect_hardware_summary(
                net_sysfs=net,
                bt_sysfs=root / "no-bt",
                usb_sysfs=root / "no-usb",
                gnss_tty=root / "no-gnss",
                iw_phy_runner=lambda phy: iw_outputs.get(phy),
                gnss_ctl_bin="",
                rtl433_bin="",
                cap_rtl433_bin="",
                cap_rtladsb_bin="",
            )
            self.assertEqual(summary["auto_wifi_sources"], ["wlx001122334455"])
            by_name = {w["name"]: w for w in summary["wifi_interfaces"]}
            self.assertTrue(by_name["wlan0"]["is_onboard_mgmt"])
            self.assertFalse(by_name["wlan0"]["supports_monitor"])
            self.assertTrue(by_name["wlx001122334455"]["is_usb"])
            self.assertFalse(by_name["wlx001122334455"]["is_onboard_mgmt"])
            self.assertTrue(by_name["wlx001122334455"]["supports_monitor"])
            self.assertFalse(by_name["wlxdeadbeef0001"]["supports_monitor"])

    def test_default_plan_omits_active_bluetooth_and_binds_loopback(self) -> None:
        parser = cfg_mod.build_parser()
        args = parser.parse_args(["render"])
        fake_summary = {
            "device": {"codename": "pdx223", "name": "Sony Xperia 1 IV", "soc": "sm8450"},
            "bluetooth_interfaces": ["hci0"],
            "wifi_interfaces": [],
            "auto_wifi_sources": [],
            "rtlsdr_devices": [],
            "has_rtl_433": False,
            "has_cap_rtl433": False,
            "has_cap_rtladsb": False,
            "pixel_gnss_available": False,
        }
        with mock.patch.object(cfg_mod, "detect_hardware_summary", return_value=fake_summary):
            _, plan = cfg_mod._resolve_plan(args)
            self.assertEqual(plan["bind_address"], "127.0.0.1")
            self.assertEqual(plan["bluetooth_ifaces"], [])
            rendered = cfg_mod.render_kismet_site_conf(
                device_codename=plan["device_codename"],
                device_name=plan["device_name"],
                bind_address=plan["bind_address"],
                bluetooth_ifaces=plan["bluetooth_ifaces"],
            )
            self.assertIn("httpd_bind_address=127.0.0.1", rendered)
            self.assertNotIn("linuxbluetooth", rendered)

            # Opt-in --enable-bluetooth includes hci0
            args_bt = parser.parse_args(["render", "--enable-bluetooth"])
            _, plan_bt = cfg_mod._resolve_plan(args_bt)
            self.assertEqual(plan_bt["bluetooth_ifaces"], ["hci0"])

    def test_sdr_auto_and_explicit_helper_checks(self) -> None:
        parser = cfg_mod.build_parser()
        base_summary = {
            "device": {"codename": "pdx223", "name": "Sony Xperia 1 IV", "soc": "sm8450"},
            "bluetooth_interfaces": [],
            "wifi_interfaces": [],
            "auto_wifi_sources": [],
            "rtlsdr_devices": [{"usb_path": "1-1", "vid": "0bda", "pid": "2838", "product": "RTL-SDR"}],
            "has_rtl_433": True,
            "has_cap_rtl433": True,
            "has_cap_rtladsb": True,
            "pixel_gnss_available": False,
        }
        with mock.patch.object(cfg_mod, "detect_hardware_summary", return_value=base_summary):
            _, plan = cfg_mod._resolve_plan(parser.parse_args(["render"]))
            self.assertEqual(plan["sdr_mode"], "rtl433")

        missing_rtl433 = dict(base_summary, has_rtl_433=False)
        with mock.patch.object(cfg_mod, "detect_hardware_summary", return_value=missing_rtl433):
            _, plan = cfg_mod._resolve_plan(parser.parse_args(["render"]))
            self.assertEqual(plan["sdr_mode"], "rtladsb")
            with self.assertRaises(ValueError):
                cfg_mod._resolve_plan(parser.parse_args(["render", "--sdr-mode", "rtl433"]))

    def test_discover_rtlsdr_devices(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            usb = pathlib.Path(td)
            sdr = usb / "1-1"
            sdr.mkdir()
            (sdr / "idVendor").write_text("0bda\n", encoding="utf-8")
            (sdr / "idProduct").write_text("2838\n", encoding="utf-8")
            (sdr / "product").write_text("RTL2838UHIDIR\n", encoding="utf-8")

            other = usb / "1-2"
            other.mkdir()
            (other / "idVendor").write_text("1234\n", encoding="utf-8")
            (other / "idProduct").write_text("5678\n", encoding="utf-8")

            found = cfg_mod.discover_rtlsdr_devices(usb)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].vid, "0bda")
            self.assertEqual(found[0].pid, "2838")

    def test_render_and_validate_retained_site_conf_and_overrides(self) -> None:
        rendered = cfg_mod.render_kismet_site_conf(
            device_codename="pdx223",
            device_name="Sony Xperia 1 IV",
            bind_address="127.0.0.1",
            port=2505,
            log_dir=pathlib.Path("/var/lib/custom-kismet/logs"),
            bluetooth_ifaces=["hci0"],
            wifi_ifaces=["wlx001122334455"],
            sdr_mode="rtl433",
            sdr_count=1,
            gps_mode="pixel-gnss",
            gnss_port=10115,
        )
        diag = cfg_mod.validate_site_conf_text(rendered, strict_passive=True)
        self.assertTrue(diag["valid"])
        self.assertEqual(diag["effective"]["bind_address"], "127.0.0.1")
        self.assertEqual(diag["effective"]["port"], 2505)
        self.assertEqual(diag["effective"]["log_dir"], "/var/lib/custom-kismet/logs")
        self.assertEqual(diag["effective"]["gps_mode"], "pixel-gnss")
        self.assertEqual(diag["effective"]["gnss_port"], 10115)

        # Retained config claiming wlan0 fails unless allow_mgmt_wifi=True
        bad_conf = rendered + "\nsource=wlan0:type=linuxwifi\n"
        diag_bad = cfg_mod.validate_site_conf_text(bad_conf)
        self.assertFalse(diag_bad["valid"])
        self.assertEqual(diag_bad["claimed_mgmt_wifi"], ["wlan0"])

        # Local override claiming wlan0 is also caught
        diag_ov = cfg_mod.validate_site_conf_text(
            rendered, extra_texts=[("local.conf", "source=wlan0:type=linuxwifi\n")]
        )
        self.assertFalse(diag_ov["valid"])

        diag_allowed = cfg_mod.validate_site_conf_text(bad_conf, allow_mgmt_wifi=True)
        self.assertTrue(diag_allowed["valid"])

    def test_render_rejects_injection_and_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            cfg_mod.render_kismet_site_conf(wifi_ifaces=["wlx0\nsource=evil"])
        with self.assertRaises(ValueError):
            cfg_mod.render_kismet_site_conf(bluetooth_ifaces=["wlan0"])
        with self.assertRaises(ValueError):
            cfg_mod.render_kismet_site_conf(bind_address="not an ip")
        with self.assertRaises(ValueError):
            cfg_mod.render_kismet_site_conf(port=70000)
        with self.assertRaises(ValueError):
            cfg_mod.render_kismet_site_conf(admin_user="admin", admin_password=None)

    def test_validate_strict_passive_catches_raw_packet_logging(self) -> None:
        conf = "log_types=kismet,pcapng\nkis_log_packets=true\ndot11_keep_eapol=true\n"
        diag_warn = cfg_mod.validate_site_conf_text(conf, strict_passive=False)
        self.assertTrue(diag_warn["valid"])
        self.assertEqual(len(diag_warn["warnings"]), 4)

        diag_strict = cfg_mod.validate_site_conf_text(conf, strict_passive=True)
        self.assertFalse(diag_strict["valid"])
        self.assertEqual(len(diag_strict["errors"]), 3)

    def test_validate_expands_kismet_site_d_includes_and_append_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            etc = pathlib.Path(td)
            site_d = etc / "kismet_site.d"
            site_d.mkdir()
            main_conf = etc / "kismet_site.conf"
            extra_inc = etc / "custom.conf"

            main_conf.write_text(
                "httpd_bind_address=127.0.0.1\n"
                "httpd_port=2501\n"
                "log_prefix=/var/lib/headless-kismet/logs\n"
                "log_types=kismet\n"
                "opt_include=%E/custom.conf\n",
                encoding="utf-8",
            )
            extra_inc.write_text("log_types+=pcapng\n", encoding="utf-8")
            (site_d / "10-override.conf").write_text(
                "httpd_bind_address=0.0.0.0\n"
                "httpd_port=2599\n"
                "source+=wlan0:type=linuxwifi\n",
                encoding="utf-8",
            )

            extras = cfg_mod._collect_override_files(main_conf)
            diag = cfg_mod.validate_site_conf_text(
                main_conf.read_text(encoding="utf-8"),
                extra_texts=extras,
                conf_dir=etc,
                strict_passive=True,
            )
            self.assertFalse(diag["valid"])
            self.assertEqual(diag["effective"]["bind_address"], "0.0.0.0")
            self.assertEqual(diag["effective"]["port"], 2599)
            self.assertEqual(diag["claimed_mgmt_wifi"], ["wlan0"])
            self.assertIn("pcapng", diag["settings"]["log_types"])

    def test_validate_log_dir_rejects_unsafe_paths(self) -> None:
        self.assertEqual(cfg_mod.validate_log_dir("/var/lib/headless-kismet/logs"), "/var/lib/headless-kismet/logs")
        for bad in ("relative/logs", "/tmp/$(id)", "/tmp/a b", "/tmp/%h/logs", "/var/lib/../etc"):
            with self.assertRaises(ValueError):
                cfg_mod.validate_log_dir(bad)

    def test_main_config_trust_rejects_symlinks_and_non_root_when_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            real = root / "kismet_site.conf"
            real.write_text("httpd_port=2501\n", encoding="utf-8")
            link = root / "link.conf"
            link.symlink_to(real)

            with self.assertRaises(OSError):
                cfg_mod._read_trusted_conf_file(link)

            fake_stat = mock.Mock(st_mode=0o100644, st_uid=1000)
            with (
                mock.patch.object(cfg_mod.os, "geteuid", return_value=0),
                mock.patch.object(cfg_mod.os, "fstat", return_value=fake_stat),
            ):
                with self.assertRaises(PermissionError):
                    cfg_mod._read_trusted_conf_file(real)

    def test_override_precedence_natural_sort_deferred_and_replace_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            etc = pathlib.Path(td)
            site_d = etc / "kismet_site.d"
            site_d.mkdir()
            main_conf = etc / "kismet_site.conf"
            deferred_ov = etc / "deferred.conf"

            # opt_override at the top must be deferred past the later httpd_port=2501 in main_conf
            main_conf.write_text(
                "opt_override=%E/deferred.conf\n"
                "httpd_port=2501\n"
                "source=wlan0:type=linuxwifi\n"
                "gps=tcp:host=127.0.0.1,port=10110,name=pixel-gnss\n",
                encoding="utf-8",
            )
            deferred_ov.write_text("httpd_port=2502\n", encoding="utf-8")

            # Natural sort: 2-early.conf runs BEFORE 10-late.conf (lexical sort would invert them!)
            # Hidden dotfiles (.ignored.conf) are skipped just like Kismet's drop-in loader.
            # Stock kismet_site.d (opt_override_dir) applies each file as its own layer, so
            # 10-late.conf's `source=` replaces 2-early.conf's `source=`, while FIFO queue
            # runs deferred.conf (2502) AFTER kismet_site.d/*.conf!
            (site_d / ".ignored.conf").write_text("httpd_port=9999\nsource=wlan0:type=linuxwifi\n", encoding="utf-8")
            (site_d / "2-early.conf").write_text(
                "httpd_port=2503\nsource=wlx001122334455:type=linuxwifi\n", encoding="utf-8"
            )
            (site_d / "10-late.conf").write_text(
                "httpd_port=2504\n"
                "source=wlx66778899aabb:type=linuxwifi\n"
                "gps=gpsd:host=127.0.0.1,port=2947\n",
                encoding="utf-8",
            )

            dropin_errors: list[str] = []
            extras = cfg_mod._collect_override_files(main_conf, errors=dropin_errors)
            self.assertEqual(dropin_errors, [])
            self.assertEqual([pathlib.Path(lbl).name for lbl, _ in extras], ["2-early.conf", "10-late.conf"])
            diag = cfg_mod.validate_site_conf_text(
                main_conf.read_text(encoding="utf-8"),
                extra_texts=extras,
                conf_dir=etc,
                initial_errors=dropin_errors,
            )
            self.assertTrue(diag["valid"], msg=diag["errors"])
            self.assertEqual(diag["effective"]["port"], 2502)
            self.assertEqual(diag["effective"]["gps_mode"], "gpsd")
            self.assertEqual(diag["wifi_sources"], ["wlx66778899aabb"])
            self.assertEqual(diag["claimed_mgmt_wifi"], [])

            # Explicit wildcard opt_override=*.conf merges all matched files as ONE layer (keeps both sources)
            wild_dir = etc / "wild"
            wild_dir.mkdir()
            (wild_dir / "1-a.conf").write_text("source=wlx001122334455:type=linuxwifi\n", encoding="utf-8")
            (wild_dir / "2-b.conf").write_text("source=wlx66778899aabb:type=linuxwifi\n", encoding="utf-8")
            diag_wild = cfg_mod.validate_site_conf_text(
                "httpd_port=2501\nsource=wlan0:type=linuxwifi\nopt_override=%E/wild/*.conf\n",
                conf_dir=etc,
            )
            self.assertTrue(diag_wild["valid"], msg=diag_wild["errors"])
            self.assertEqual(diag_wild["wifi_sources"], ["wlx001122334455", "wlx66778899aabb"])

            # Without nested opt_override, 10-late.conf (2504) wins over 2-early.conf (2503)
            main_no_nested = "httpd_port=2501\nsource=wlan0:type=linuxwifi\n"
            diag_nat = cfg_mod.validate_site_conf_text(main_no_nested, extra_texts=extras, conf_dir=etc)
            self.assertTrue(diag_nat["valid"], msg=diag_nat["errors"])
            self.assertEqual(diag_nat["effective"]["port"], 2504)

            # A drop-in with `source+=wlan0` BEFORE `source=wlx...` must keep BOTH and fail validation
            diag_mix = cfg_mod.validate_site_conf_text(
                "httpd_port=2501\n",
                extra_texts=[
                    ("10-mix.conf", "source+=wlan0:type=linuxwifi\nsource=wlx001122334455:type=linuxwifi\n")
                ],
                conf_dir=etc,
            )
            self.assertFalse(diag_mix["valid"])
            self.assertEqual(diag_mix["claimed_mgmt_wifi"], ["wlan0"])
            self.assertEqual(diag_mix["wifi_sources"], ["wlan0", "wlx001122334455"])

            # Prior wlan0 replaced when drop-in has `source+=wlx0` then `source=wlx1` (keeps both drop-in sources)
            diag_rep_mix = cfg_mod.validate_site_conf_text(
                "httpd_port=2501\nsource=wlan0:type=linuxwifi\n",
                extra_texts=[
                    ("10-rep.conf", "source+=wlx001122334455:type=linuxwifi\nsource=wlx66778899aabb:type=linuxwifi\n")
                ],
                conf_dir=etc,
            )
            self.assertTrue(diag_rep_mix["valid"], msg=diag_rep_mix["errors"])
            self.assertEqual(diag_rep_mix["wifi_sources"], ["wlx001122334455", "wlx66778899aabb"])
            self.assertEqual(diag_rep_mix["claimed_mgmt_wifi"], [])

            # Untrusted symlink or FIFO drop-in in kismet_site.d must produce a validation error (non-blocking)
            outside = etc / "outside.conf"
            outside.write_text("httpd_port=9999\n", encoding="utf-8")
            (site_d / "99-link.conf").symlink_to(outside)
            fifo_path = site_d / "98-pipe.conf"
            os.mkfifo(fifo_path)
            sym_errors: list[str] = []
            cfg_mod._collect_override_files(main_conf, errors=sym_errors)
            self.assertGreaterEqual(len(sym_errors), 2)
            diag_sym = cfg_mod.validate_site_conf_text(
                "httpd_port=2501\n",
                initial_errors=sym_errors,
            )
            self.assertFalse(diag_sym["valid"])

            # Regular file at kismet_site.d must be rejected as an invalid directory type
            etc2 = pathlib.Path(td) / "etc2"
            etc2.mkdir()
            (etc2 / "kismet_site.conf").write_text("httpd_port=2501\n", encoding="utf-8")
            (etc2 / "kismet_site.d").write_text("not a dir\n", encoding="utf-8")
            dir_errors: list[str] = []
            cfg_mod._collect_override_files(etc2 / "kismet_site.conf", errors=dir_errors)
            self.assertEqual(len(dir_errors), 1)
            self.assertIn("not a real directory", dir_errors[0])

            # Kismet skips directories named *.conf before applying the 256-file cap:
            # 0.conf/ (directory) + 1.conf..256.conf (256 regular files) loads 256.conf,
            # while 257.conf is truncated.
            etc3 = pathlib.Path(td) / "etc3"
            d3 = etc3 / "kismet_site.d"
            d3.mkdir(parents=True)
            main3 = etc3 / "kismet_site.conf"
            main3.write_text("httpd_port=2501\n", encoding="utf-8")
            (d3 / "0.conf").mkdir()
            for i in range(1, 256):
                (d3 / f"{i}.conf").write_text("# noop\n", encoding="utf-8")
            (d3 / "256.conf").write_text("httpd_port=2506\n", encoding="utf-8")
            (d3 / "257.conf").write_text("httpd_port=2507\n", encoding="utf-8")
            extras3 = cfg_mod._collect_override_files(main3)
            self.assertEqual(len(extras3), 256)
            diag3 = cfg_mod.validate_site_conf_text(main3.read_text(encoding="utf-8"), extra_texts=extras3, conf_dir=etc3)
            self.assertEqual(diag3["effective"]["port"], 2506)

            # Inline opt_override_dir= obeys the exact same regular-file filter + 256-file cap
            diag3_inline = cfg_mod.validate_site_conf_text(
                "httpd_port=2501\nopt_override_dir=%E/kismet_site.d\n",
                conf_dir=etc3,
            )
            self.assertEqual(diag3_inline["effective"]["port"], 2506)

    def test_derive_ap_mac_and_render_hotspot_configs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mid = root / "machine-id"
            mid.write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
            mac1 = cfg_mod.derive_ap_mac(mid)
            mac2 = cfg_mod.derive_ap_mac(mid)
            self.assertEqual(mac1, mac2)
            first_octet = int(mac1.split(":")[0], 16)
            self.assertEqual(first_octet & 0x03, 0x02)  # locally administered + unicast

            hostapd = cfg_mod.render_hostapd_conf(
                ap_iface="ap0",
                ssid="headless-kismet-pdx223",
                passphrase="StrongPassphrase123",
                channel=6,
                country_code="au",
            )
            self.assertIn("interface=ap0", hostapd)
            self.assertIn("country_code=AU", hostapd)
            self.assertIn("ssid=headless-kismet-pdx223", hostapd)
            self.assertIn("wpa=2", hostapd)
            self.assertIn("rsn_pairwise=CCMP", hostapd)

            dnsmasq_def = cfg_mod.render_dnsmasq_conf(ap_iface="ap0", ap_ip="10.42.0.1")
            self.assertIn("listen-address=10.42.0.1", dnsmasq_def)
            self.assertIn("bind-interfaces", dnsmasq_def)
            self.assertIn("dhcp-range=10.42.0.10,10.42.0.100,255.255.255.0,12h", dnsmasq_def)
            self.assertIn("address=/kismet.local/10.42.0.1", dnsmasq_def)

            # Custom ap_ip inside .10..100 shifts DHCP pool to .110..200 automatically
            dnsmasq_alt = cfg_mod.render_dnsmasq_conf(ap_iface="ap0", ap_ip="10.42.0.50")
            self.assertIn("dhcp-range=10.42.0.110,10.42.0.200,255.255.255.0,12h", dnsmasq_alt)

            # Reject invalid hotspot parameters
            with self.assertRaises(ValueError):
                cfg_mod.render_hostapd_conf(ap_iface="thisifacenameistoolong", ssid="ok", passphrase="StrongPassphrase123")
            with self.assertRaises(ValueError):
                cfg_mod.render_hostapd_conf(ssid="ok", passphrase="short")
            with self.assertRaises(ValueError):
                cfg_mod.render_hostapd_conf(ssid="ok\nignore_broadcast_ssid=1", passphrase="StrongPassphrase123")
            with self.assertRaises(ValueError):
                cfg_mod.render_hostapd_conf(ssid="ok", passphrase="StrongPassphrase123", channel=13)
            with self.assertRaises(ValueError):
                cfg_mod.render_hostapd_conf(ssid="ok", passphrase="StrongPassphrase123", country_code="USA")
            with self.assertRaises(ValueError):
                cfg_mod.render_dnsmasq_conf(ap_iface="ap0", ap_ip="10.42.0.0")
            with self.assertRaises(ValueError):
                cfg_mod.render_dnsmasq_conf(ap_iface="ap0", ap_ip="10.42.0.255")

            # CLI render-ap with --passphrase-file preserves '=' inside passphrases and writes 0600 files
            creds = root / "hotspot.creds"
            creds.write_text("ssid=test-ap\npassphrase=File=Secret=Pass=123\n", encoding="utf-8")
            h_out = root / "hostapd.conf"
            d_out = root / "dnsmasq.conf"
            rc = cfg_mod.main(
                [
                    "render-ap",
                    "--ap-iface",
                    "ap0",
                    "--ssid",
                    "test-ap",
                    "--passphrase-file",
                    str(creds),
                    "--hostapd-out",
                    str(h_out),
                    "--dnsmasq-out",
                    str(d_out),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(h_out.stat().st_mode & 0o777, 0o600)
            self.assertIn("wpa_passphrase=File=Secret=Pass=123", h_out.read_text(encoding="utf-8"))

    def test_effective_auth_validation_and_check_auth(self) -> None:
        # Omitting httpd_bind_address defaults to 0.0.0.0 in Kismet 2026-10-R1
        diag_default_bind = cfg_mod.validate_site_conf_text("httpd_port=2501\n")
        self.assertTrue(diag_default_bind["valid"])
        self.assertEqual(diag_default_bind["effective"]["bind_address"], "0.0.0.0")

        # Repeated scalar in same layer: Kismet fetch_opt() takes the FIRST non-empty assignment;
        # empty assignments are skipped by Kismet (configfile.cc L148-L154), and mixed-case
        # INCLUDE/OPT_INCLUDE directives are NOT expanded (matched case-sensitively before str_lower).
        with tempfile.TemporaryDirectory() as td_inc:
            inc_root = pathlib.Path(td_inc)
            (inc_root / "ignored.conf").write_text("httpd_bind_address=127.0.0.1\n", encoding="utf-8")
            diag_repeat = cfg_mod.validate_site_conf_text(
                "httpd_bind_address=\nINCLUDE=%E/ignored.conf\nhttpd_bind_address=0.0.0.0\nhttpd_bind_address=127.0.0.1\n",
                conf_dir=inc_root,
            )
            self.assertTrue(diag_repeat["valid"], msg=diag_repeat["errors"])
            self.assertEqual(diag_repeat["effective"]["bind_address"], "0.0.0.0")

        # Override layer with '=' replaces earlier layer's scalar, taking the override's first value
        diag_ov_scalar = cfg_mod.validate_site_conf_text(
            "httpd_bind_address=0.0.0.0\n",
            extra_texts=[("10-local.conf", "httpd_bind_address=127.0.0.1\nhttpd_bind_address=0.0.0.0\n")],
        )
        self.assertTrue(diag_ov_scalar["valid"])
        self.assertEqual(diag_ov_scalar["effective"]["bind_address"], "127.0.0.1")

        diag_partial = cfg_mod.validate_site_conf_text("httpd_username=admin\n")
        self.assertFalse(diag_partial["valid"])
        self.assertFalse(diag_partial["effective"]["has_global_auth"])

        # Mixed-case credential keys are lowercased (matching Kismet str_lower) and redacted
        diag_global = cfg_mod.validate_site_conf_text(
            "HTTPD_USERNAME=admin\nHTTPD_PASSWORD=s=e=c=r=e=t\nHTTPD_AUTH_FILE=/etc/kismet/custom.conf\n"
        )
        self.assertTrue(diag_global["valid"])
        self.assertTrue(diag_global["effective"]["has_global_auth"])
        self.assertEqual(diag_global["effective"]["httpd_auth_file"], "/etc/kismet/custom.conf")
        self.assertEqual(diag_global["settings"]["httpd_password"], "<redacted>")
        self.assertNotIn("s=e=c=r=e=t", json.dumps(diag_global))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            valid_auth = root / "valid.conf"
            valid_auth.write_text(
                "HTTPD_USERNAME=kismet\nHTTPD_PASSWORD=first=pw\nHTTPD_PASSWORD=second=pw\n",
                encoding="utf-8",
            )
            self.assertEqual(
                cfg_mod.parse_httpd_auth_credentials(valid_auth.read_text(encoding="utf-8")),
                ("kismet", "first=pw"),
            )
            partial_auth = root / "partial.conf"
            partial_auth.write_text("httpd_username=kismet\n", encoding="utf-8")
            unterminated_auth = root / "unterminated.conf"
            unterminated_auth.write_text("httpd_username=kismet\nhttpd_password=a=b=c", encoding="utf-8")
            sym_auth = root / "sym.conf"
            sym_auth.symlink_to(valid_auth)

            self.assertEqual(cfg_mod.main(["check-auth", str(valid_auth)]), 0)
            self.assertEqual(cfg_mod.main(["check-auth", str(partial_auth)]), 1)
            self.assertEqual(cfg_mod.main(["check-auth", str(unterminated_auth)]), 1)
            self.assertEqual(cfg_mod.main(["check-auth", str(sym_auth)]), 1)

    def test_mint_check_role_duplicate_recovery_pid_guard_and_no_proxy(self) -> None:
        import base64

        expected_auth = "Basic " + base64.b64encode(b"kismet:Admin=Secret=99").decode("ascii")
        state: dict[str, object] = {
            "tokens": {
                "existing-scan-tok": ("headless-wifi-scan", "scanreport"),
                "ro-tok": ("ro-client", "readonly"),
                "admin-tok": ("web logon", "admin"),
            },
            "mint_calls": 0,
            "revoke_calls": 0,
            "auth_requests": 0,
            "redirect": False,
            "last_body": None,
        }

        class AuthHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                if state["redirect"]:
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/steal")
                    self.end_headers()
                    return
                if self.path == "/session/check_login":
                    cookie = self.headers.get("Cookie", "")
                    tokens = state["tokens"]
                    assert isinstance(tokens, dict)
                    matched_role = None
                    for tok, (_name, role) in tokens.items():
                        if f"KISMET={tok}" in cookie:
                            matched_role = role
                            break
                    if matched_role == "admin":
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b"Login valid\n")
                    else:
                        self.send_response(401)
                        self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                if state["redirect"]:
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/steal")
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                if self.path == "/phy/phy80211/scan/scan_report.cmd":
                    cookie = self.headers.get("Cookie", "")
                    tokens = state["tokens"]
                    assert isinstance(tokens, dict)
                    matched_role = None
                    for tok, (_name, role) in tokens.items():
                        if f"KISMET={tok}" in cookie:
                            matched_role = role
                            break
                    if matched_role not in ("scanreport", "admin"):
                        self.send_response(401)
                        self.end_headers()
                        return
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"status": "invalid source uuid", "success": false}\n')
                    return

                state["auth_requests"] = int(state["auth_requests"]) + 1
                if self.headers.get("Authorization") != expected_auth:
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.headers.get("Content-Type") != "application/json":
                    self.send_response(415)
                    self.end_headers()
                    return
                body = json.loads(raw_body)
                tokens = state["tokens"]
                assert isinstance(tokens, dict)

                if self.path == "/auth/apikey/revoke.cmd":
                    state["revoke_calls"] = int(state["revoke_calls"]) + 1
                    name = body.get("name")
                    for tok in [t for t, (n, _r) in tokens.items() if n == name]:
                        del tokens[tok]
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"revoked\n")
                    return

                if self.path == "/auth/apikey/generate.cmd":
                    state["last_body"] = body
                    name = body["name"]
                    if any(n == name for n, _r in tokens.values()):
                        self.send_response(500)
                        self.send_header("Content-Type", "text/plain")
                        self.end_headers()
                        self.wfile.write(b"cannot create duplicate auth\n")
                        return
                    state["mint_calls"] = int(state["mint_calls"]) + 1
                    new_tok = f"minted-scanreport-{state['mint_calls']}"
                    tokens[new_tok] = (name, body["role"])
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(new_tok.encode("ascii"))
                    return

                self.send_response(404)
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AuthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}"
        try:
            # Verify listener PID ownership guard (passes for our PID, refuses wrong PID without sending creds)
            self.assertTrue(cfg_mod.verify_local_listener_pid("127.0.0.1", port, os.getpid()))
            self.assertFalse(cfg_mod.verify_local_listener_pid("127.0.0.1", port, 1))

            with tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td)
                admin_conf = root / "admin.creds"
                admin_conf.write_text("httpd_username=kismet\nhttpd_password=Admin=Secret=99\n", encoding="utf-8")
                tok_file = root / "scanreport.key"

                # Wrong PID prevents ANY Basic Auth request from being transmitted
                with self.assertRaises(RuntimeError):
                    cfg_mod.mint_kismet_api_token(
                        kismet_url=url,
                        admin_user="kismet",
                        admin_password="Admin=Secret=99",
                        timeout_s=0.6,
                        expected_pid=1,
                    )
                self.assertEqual(state["auth_requests"], 0)

                # Environment HTTP_PROXY must be ignored for local Kismet requests
                with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}):
                    # Valid scanreport token is reused without minting
                    tok_file.write_text("existing-scan-tok\n", encoding="utf-8")
                    rc = cfg_mod.main(
                        [
                            "mint-token",
                            "--kismet-url",
                            url,
                            "--httpd-conf",
                            str(admin_conf),
                            "--token-out",
                            str(tok_file),
                            "--expect-pid",
                            str(os.getpid()),
                            "--reuse-valid",
                            "--timeout",
                            "5",
                        ]
                    )
                    self.assertEqual(rc, 0)
                    self.assertEqual(state["mint_calls"], 0)

                    # Over-privileged 'admin' token must be rejected by scanreport check
                    tok_file.write_text("admin-tok\n", encoding="utf-8")
                    rc_adm = cfg_mod.main(
                        [
                            "check-token",
                            "--kismet-url",
                            url,
                            "--token-file",
                            str(tok_file),
                            "--role",
                            "scanreport",
                            "--expect-pid",
                            str(os.getpid()),
                            "--timeout",
                            "3",
                        ]
                    )
                    self.assertEqual(rc_adm, 1)

                    # Wrong-role 'readonly' token is rejected; if listener PID disappears before revoke, revoke is aborted
                    tok_file.write_text("ro-tok\n", encoding="utf-8")
                    rc_ro = cfg_mod.main(
                        [
                            "check-token",
                            "--kismet-url",
                            url,
                            "--token-file",
                            str(tok_file),
                            "--role",
                            "scanreport",
                            "--expect-pid",
                            str(os.getpid()),
                            "--timeout",
                            "3",
                        ]
                    )
                    self.assertEqual(rc_ro, 1)

                    # Connected peer PID check aborts revoke BEFORE writing Basic Auth on the new connection
                    with mock.patch.object(cfg_mod, "verify_connected_peer_pid", side_effect=[True, False]):
                        with self.assertRaises(RuntimeError):
                            cfg_mod.mint_kismet_api_token(
                                kismet_url=url,
                                admin_user="kismet",
                                admin_password="Admin=Secret=99",
                                timeout_s=3.0,
                                expected_pid=os.getpid(),
                            )
                    self.assertEqual(state["revoke_calls"], 0)

                    # Normal duplicate-key recovery revokes stale named key and mints fresh scanreport token
                    rc2 = cfg_mod.main(
                        [
                            "mint-token",
                            "--kismet-url",
                            url,
                            "--httpd-conf",
                            str(admin_conf),
                            "--token-out",
                            str(tok_file),
                            "--expect-pid",
                            str(os.getpid()),
                            "--reuse-valid",
                            "--timeout",
                            "5",
                        ]
                    )
                    self.assertEqual(rc2, 0)
                    self.assertEqual(state["revoke_calls"], 1)
                    self.assertEqual(state["mint_calls"], 1)
                    self.assertEqual(state["last_body"], {"name": "headless-wifi-scan", "role": "scanreport", "duration": 0})
                    self.assertEqual(tok_file.read_text(encoding="utf-8").strip(), "minted-scanreport-1")
                    self.assertEqual(tok_file.stat().st_mode & 0o777, 0o600)

                # Redirect must be refused (never leak Basic Auth cross-origin)
                state["redirect"] = True
                with self.assertRaises(RuntimeError):
                    cfg_mod.mint_kismet_api_token(
                        kismet_url=url,
                        admin_user="kismet",
                        admin_password="Admin=Secret=99",
                        timeout_s=1.0,
                    )
        finally:
            server.shutdown()
            server.server_close()

    def test_which_tool_checks_sbin_paths_when_not_in_path(self) -> None:
        calls: list[tuple[str, str | None]] = []

        def fake_which(name: str, mode: int = os.F_OK | os.X_OK, path: str | None = None) -> str | None:
            calls.append((name, path))
            if path and "/usr/sbin" in path.split(os.pathsep):
                return "/usr/sbin/iw"
            return None

        with mock.patch.object(cfg_mod.shutil, "which", side_effect=fake_which):
            self.assertEqual(cfg_mod._which_tool("iw"), "/usr/sbin/iw")
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0][1])
        self.assertIn("/usr/sbin", calls[1][1] or "")


class TestWifiScanBridge(unittest.TestCase):
    def test_freq_mhz_to_channel_all_bands(self) -> None:
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(2412.0), "1")
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(2437.0), "6")
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(2484.0), "14")
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(5180.0), "36")
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(5745.0), "149")
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(5935.0), "2")
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(5955.0), "1")
        self.assertEqual(wifi_scan_mod.freq_mhz_to_channel(900.0), "")

    def test_parse_iw_scan_output_real_pdx223_fixture(self) -> None:
        sample = """\
BSS 02:70:64:78:22:30(on wlan0)
\tfreq: 2437.0
\tsignal: -20.00 dBm
\tcapability: ESS Privacy (0x0411)
\tSSID: headless-kismet-pdx223
\tRSN: * Version: 1
\t\t * Pairwise ciphers: CCMP
\t\t * Authentication suites: PSK
BSS aa:bb:cc:11:22:33(on wlan0)
\tfreq: 5180.0
\tsignal: -48.50 dBm
\tcapability: ESS Privacy ShortSlotTime (0x0411)
\tSSID: AT&T Lab\x1b[31m
\tRSN: * Version: 1
\t\t * Group cipher: CCMP
\t\t * Pairwise ciphers: CCMP
\t\t * Authentication suites: PSK SAE
\tWPS: * Version: 1.0
BSS 11:22:33:44:55:66(on wlan0)
\tfreq: 2412
\tsignal: -71.00 dBm
\tcapability: ESS (0x0401)
\tSSID: \\x00\\x00\\x00\\x00
BSS 66:55:44:33:22:11(on wlan0)
\tfreq: 5955.0
\tsignal: -64.00 dBm
\tlast seen: 45000 ms ago
\tcapability: ESS Privacy (0x0411)
\tSSID: Cafe-6E
\tRSN: * Version: 1
\t\t * Pairwise ciphers: GCMP-256
\t\t * Authentication suites: OWE
BSS 77:66:55:44:33:22(on wlan0)
\tfreq: 2437.0
\tsignal: -75.00 dBm
\tlast seen: 5000 ms ago
\tcapability: ESS Privacy (0x0411)
\tSSID: Legacy-WEP
\tWPA: * Version: 1
\t\t * Group cipher: WEP-104
\t\t * Pairwise ciphers: TKIP
\t\t * Authentication suites: PSK
BSS aa:bb:cc:11:22:33(on wlan0)
\tfreq: 5180.0
\tsignal: -90.00 dBm
\tSSID: DuplicateShouldBeIgnored
"""
        reports = wifi_scan_mod.parse_iw_scan_output(
            sample,
            timestamp=1700000100,
            ignore_bssids=["02:70:64:78:22:30"],
        )
        self.assertEqual(len(reports), 4)
        by_bssid = {r["bssid"]: r for r in reports}
        self.assertNotIn("02:70:64:78:22:30", by_bssid)

        r_att = by_bssid["aa:bb:cc:11:22:33"]
        self.assertEqual(r_att["ssid"], "AT&T Lab[31m")
        self.assertEqual(r_att["signal"], -48)
        self.assertEqual(r_att["freqkhz"], 5180000)
        self.assertEqual(r_att["channel"], "36")
        self.assertEqual(r_att["capabilities"], "[RSN-PSK+SAE-CCMP][WPS][ESS]")

        r_hidden = by_bssid["11:22:33:44:55:66"]
        self.assertNotIn("ssid", r_hidden)
        self.assertEqual(r_hidden["channel"], "1")
        self.assertEqual(r_hidden["capabilities"], "[ESS]")

        r_6e = by_bssid["66:55:44:33:22:11"]
        self.assertEqual(r_6e["channel"], "1")
        self.assertEqual(r_6e["freqkhz"], 5955000)
        self.assertEqual(r_6e["timestamp"], 1700000055)  # adjusted by last seen: 45000 ms ago
        self.assertEqual(r_6e["capabilities"], "[RSN-OWE-GCMP-256][ESS]")

        r_wep = by_bssid["77:66:55:44:33:22"]
        self.assertEqual(r_wep["timestamp"], 1700000095)
        self.assertIn("[WEP104]", r_wep["capabilities"])

        # Cached dump max_age_s filters out stale 45s-old entry while keeping 5s-old entry
        fresh_only = wifi_scan_mod.parse_iw_scan_output(
            sample,
            timestamp=1700000100,
            ignore_bssids=["02:70:64:78:22:30"],
            max_age_s=30.0,
        )
        fresh_bssids = {r["bssid"] for r in fresh_only}
        self.assertNotIn("66:55:44:33:22:11", fresh_bssids)
        self.assertIn("77:66:55:44:33:22", fresh_bssids)

        # Shutdown stops scan immediately without spawning fallback iw commands
        with mock.patch.object(wifi_scan_mod.subprocess, "Popen") as popen_mock:
            out, is_dump = wifi_scan_mod.run_iw_scan("wlan0", iw_bin="/usr/sbin/iw", is_stopped=lambda: True)
            self.assertEqual((out, is_dump), ("", False))
            popen_mock.assert_not_called()

        # Debian iw 6.9 space-, slash-, and numeric-OUI-formatted AKM spellings map accurately
        iw69_sample = """\
BSS 88:77:66:55:44:33(on wlan0)
\tfreq: 5180.0
\tsignal: -52.00 dBm
\tcapability: ESS Privacy (0x0411)
\tSSID: Corp-Enterprise
\tRSN: * Version: 1
\t\t * Pairwise ciphers: GCMP-256 CCMP
\t\t * Authentication suites: IEEE 802.1X/SUITE-B-192 FT/IEEE 802.1X PSK/SHA-256 FILS/SHA-256
BSS 99:88:77:66:55:44(on wlan0)
\tfreq: 5955.0
\tsignal: -58.00 dBm
\tcapability: ESS Privacy (0x0411)
\tSSID: WiFi7-ExtSAE
\tRSN: * Version: 1
\t\t * Pairwise ciphers: 00-0f-ac:9
\t\t * Authentication suites: 00-0f-ac:24 00-0f-ac:25
"""
        iw69_reports = wifi_scan_mod.parse_iw_scan_output(iw69_sample, timestamp=1700000100)
        self.assertEqual(len(iw69_reports), 2)
        by_b = {r["bssid"]: r for r in iw69_reports}
        self.assertEqual(
            by_b["88:77:66:55:44:33"]["capabilities"],
            "[RSN-EAP_SUITE_B_192+FT/EAP+PSK-SHA256+FILS-SHA256-GCMP-256+CCMP][ESS]",
        )
        self.assertEqual(
            by_b["99:88:77:66:55:44"]["capabilities"],
            "[RSN-SAE+FT/SAE-GCMP-256][ESS]",
        )

    def test_run_cmd_interruptible_drains_large_output_without_pipe_deadlock(self) -> None:
        # Exceeds 64 KiB Linux pipe buffer on both stdout and stderr
        rc, out, err = wifi_scan_mod._run_cmd_interruptible(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('A' * 262144); sys.stderr.write('E' * 131072)",
            ],
            timeout=5.0,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(out), 262144)
        self.assertEqual(len(err), 131072)

    def test_derive_uuid_and_load_trusted_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mid = root / "machine-id"
            mid.write_text("abcdef0123456789\n", encoding="utf-8")
            u1 = wifi_scan_mod.derive_source_uuid("wlan0", mid)
            u2 = wifi_scan_mod.derive_source_uuid("wlan0", mid)
            self.assertEqual(u1, u2)
            self.assertEqual(len(u1), 36)

            tok = root / "scanreport.key"
            tok.write_text("scan-secret-token\n", encoding="utf-8")
            link = root / "link.key"
            link.symlink_to(tok)
            self.assertEqual(wifi_scan_mod.load_trusted_token(tok), "scan-secret-token")
            self.assertIsNone(wifi_scan_mod.load_trusted_token(link))

            fake_stat = mock.Mock(st_mode=0o100600, st_size=18, st_uid=1000)
            with (
                mock.patch.object(wifi_scan_mod.os, "geteuid", return_value=0),
                mock.patch.object(wifi_scan_mod.os, "fstat", return_value=fake_stat),
            ):
                self.assertIsNone(wifi_scan_mod.load_trusted_token(tok))

    def test_submit_scan_reports_json_and_redirect_refusal(self) -> None:
        state = {"received": None, "cookie": "", "ctype": "", "mode": "ok"}

        class ScanHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                if state["mode"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/steal")
                    self.end_headers()
                    return
                if self.path != "/phy/phy80211/scan/scan_report.cmd":
                    self.send_response(404)
                    self.end_headers()
                    return
                state["cookie"] = self.headers.get("Cookie", "")
                state["ctype"] = self.headers.get("Content-Type", "")
                length = int(self.headers.get("Content-Length", "0"))
                state["received"] = json.loads(self.rfile.read(length).decode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if state["mode"] == "reject":
                    self.wfile.write(b'{"status":"invalid report","success":false}\n')
                else:
                    self.wfile.write(b'{"status":"Scan report accepted","success":true}\n')

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ScanHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            reports = [{"timestamp": 1700000100, "bssid": "aa:bb:cc:11:22:33", "ssid": "A&B=C", "signal": -55, "freqkhz": 2437000, "channel": "6"}]
            ok, detail = wifi_scan_mod.submit_scan_reports(
                reports,
                kismet_url=url,
                source_uuid="12345678-1234-5678-1234-567812345678",
                source_name="internal-wifi-scan",
                api_token="scan-tok-1",
            )
            self.assertTrue(ok, msg=detail)
            self.assertEqual(state["ctype"], "application/json")
            self.assertEqual(state["cookie"], "KISMET=scan-tok-1")
            assert state["received"] is not None
            self.assertEqual(state["received"]["reports"][0]["ssid"], "A&B=C")

            state["mode"] = "reject"
            ok_rej, _ = wifi_scan_mod.submit_scan_reports(
                reports,
                kismet_url=url,
                source_uuid="12345678-1234-5678-1234-567812345678",
                api_token="scan-tok-1",
            )
            self.assertFalse(ok_rej)

            state["mode"] = "redirect"
            ok_redir, _ = wifi_scan_mod.submit_scan_reports(
                reports,
                kismet_url=url,
                source_uuid="12345678-1234-5678-1234-567812345678",
                api_token="scan-tok-1",
            )
            self.assertFalse(ok_redir)
        finally:
            server.shutdown()
            server.server_close()

    def test_run_daemon_sigterm_wakes_promptly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_tok = pathlib.Path(td) / "missing.key"
            rc, elapsed = _run_with_sigterm_in_wait(
                wifi_scan_mod,
                lambda: wifi_scan_mod.run_daemon(
                    iface="wlan0",
                    token_file=missing_tok,
                    interval_s=30.0,
                    install_signals=True,
                ),
            )
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 2.5)

    def test_run_daemon_once_require_submit_rejects_stale_empty_dump(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok = pathlib.Path(td) / "scanreport.key"
            tok.write_text("scan-tok-stale\n", encoding="utf-8")
            stale_dump = (
                "BSS aa:bb:cc:11:22:33(on wlan0)\n"
                "\tfreq: 2437.0\n"
                "\tsignal: -55.00 dBm\n"
                "\tlast seen: 180000 ms ago\n"
                "\tSSID: StaleOnly\n"
            )
            fresh_scan = (
                "BSS aa:bb:cc:11:22:33(on wlan0)\n"
                "\tfreq: 2437.0\n"
                "\tsignal: -55.00 dBm\n"
                "\tlast seen: 500 ms ago\n"
                "\tSSID: FreshAP\n"
            )
            with (
                mock.patch.object(wifi_scan_mod, "run_iw_scan", return_value=(stale_dump, True)),
                mock.patch.object(wifi_scan_mod, "submit_scan_reports") as sub_mock,
            ):
                rc = wifi_scan_mod.run_daemon(
                    iface="wlan0",
                    token_file=tok,
                    interval_s=15.0,
                    once=True,
                    require_submit=True,
                    install_signals=False,
                )
                self.assertEqual(rc, 1)
                sub_mock.assert_not_called()

            with (
                mock.patch.object(wifi_scan_mod, "run_iw_scan", return_value=(fresh_scan, False)),
                mock.patch.object(wifi_scan_mod, "submit_scan_reports", return_value=(True, "HTTP 200")) as sub_mock,
            ):
                rc_ok = wifi_scan_mod.run_daemon(
                    iface="wlan0",
                    token_file=tok,
                    interval_s=15.0,
                    once=True,
                    require_submit=True,
                    install_signals=False,
                )
                self.assertEqual(rc_ok, 0)
                sub_mock.assert_called_once()

            # Cancellation before or during scan must fail (rc=1) under --once --require-submit
            pre_stop = threading.Event()
            pre_stop.set()
            self.assertEqual(
                wifi_scan_mod.run_daemon(
                    iface="wlan0",
                    token_file=tok,
                    once=True,
                    require_submit=True,
                    stop_event=pre_stop,
                    install_signals=False,
                ),
                1,
            )

            mid_stop = threading.Event()

            def cancel_during_scan(_iface: str, **_kwargs: object) -> tuple[str, bool]:
                mid_stop.set()
                return "", False

            with mock.patch.object(wifi_scan_mod, "run_iw_scan", side_effect=cancel_during_scan):
                self.assertEqual(
                    wifi_scan_mod.run_daemon(
                        iface="wlan0",
                        token_file=tok,
                        once=True,
                        require_submit=True,
                        stop_event=mid_stop,
                        install_signals=False,
                    ),
                    1,
                )

    def test_validate_root_kismet_conf_override_order_and_bare_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            etc = pathlib.Path(td)
            (etc / "kismet_site.d").mkdir()
            (etc / "kismet_httpd.conf").write_text("httpd_port=2501\nhttpd_bind_address=0.0.0.0\n", encoding="utf-8")
            (etc / "kismet_uav.conf").write_text("conf/kismet_uav.conf.yaml\n# comment\n", encoding="utf-8")
            (etc / "kismet_site.conf").write_text(
                "httpd_bind_address=127.0.0.1\nlog_prefix=/var/lib/headless-kismet/logs\n",
                encoding="utf-8",
            )
            (etc / "kismet_site.d" / "10-dropin.conf").write_text("httpd_bind_address=127.0.0.2\n", encoding="utf-8")
            (etc / "kismet.conf").write_text(
                "opt_override=%E/kismet_site.conf\n"
                "opt_override_dir=%E/kismet_site.d\n"
                "include=%E/kismet_httpd.conf\n"
                "include=%E/kismet_uav.conf\n",
                encoding="utf-8",
            )

            # kismet_site.d overrides kismet_site.conf (127.0.0.1 -> 127.0.0.2), while kismet_uav.conf bare line is skipped
            out1 = subprocess.check_output(
                [sys.executable, str(CFG_PATH), "validate", str(etc / "kismet.conf"), "--json"],
                text=True,
            )
            d1 = json.loads(out1)
            self.assertTrue(d1["valid"], msg=d1["errors"])
            self.assertEqual(d1["effective"]["bind_address"], "127.0.0.2")

            # Re-naming an ALREADY-INCLUDED file (kismet_httpd.conf) in a later opt_override must still apply it!
            with (etc / "kismet.conf").open("a", encoding="utf-8") as fh:
                fh.write("opt_override=%E/kismet_httpd.conf\n")
            out2 = subprocess.check_output(
                [sys.executable, str(CFG_PATH), "validate", str(etc / "kismet.conf"), "--json"],
                text=True,
            )
            d2 = json.loads(out2)
            self.assertTrue(d2["valid"], msg=d2["errors"])
            self.assertEqual(d2["effective"]["bind_address"], "0.0.0.0")

    def test_verify_local_listener_pid_exact_bind_rejects_wildcard_for_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = pathlib.Path(td)
            fd_dir = proc / "4242" / "fd"
            fd_dir.mkdir(parents=True)
            (fd_dir / "3").symlink_to("socket:[99001]")
            (fd_dir / "4").symlink_to("socket:[99002]")
            net_dir = proc / "net"
            net_dir.mkdir(parents=True)
            header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            port_hex = f"{2501:04X}"
            lo_hex = cfg_mod._encode_proc_ipv4("127.0.0.1")

            # Wildcard 0.0.0.0:2501 satisfies default (exact_bind=False) and exact_bind="0.0.0.0",
            # but MUST be rejected for exact_bind="127.0.0.1".
            (net_dir / "tcp").write_text(
                header + f"   0: 00000000:{port_hex} 00000000:0000 0A 00000000:00000000 00:00000000 00000000   1000 0 99001\n",
                encoding="utf-8",
            )
            (net_dir / "tcp6").write_text(header, encoding="utf-8")
            self.assertTrue(cfg_mod.verify_local_listener_pid("127.0.0.1", 2501, 4242, proc_root=proc))
            self.assertFalse(cfg_mod.verify_local_listener_pid("127.0.0.1", 2501, 4242, exact_bind=True, proc_root=proc))
            self.assertTrue(cfg_mod.verify_local_listener_pid("0.0.0.0", 2501, 4242, exact_bind=True, proc_root=proc))

            # Pure loopback 127.0.0.1:2501 passes exact_bind="127.0.0.1" and fails exact_bind="0.0.0.0".
            (net_dir / "tcp").write_text(
                header + f"   0: {lo_hex}:{port_hex} 00000000:0000 0A 00000000:00000000 00:00000000 00000000   1000 0 99001\n",
                encoding="utf-8",
            )
            self.assertTrue(cfg_mod.verify_local_listener_pid("127.0.0.1", 2501, 4242, exact_bind=True, proc_root=proc))
            self.assertFalse(cfg_mod.verify_local_listener_pid("0.0.0.0", 2501, 4242, exact_bind=True, proc_root=proc))

            # Dual socket (127.0.0.1 + 0.0.0.0) on same port MUST fail exact_bind="127.0.0.1".
            (net_dir / "tcp").write_text(
                header
                + f"   0: {lo_hex}:{port_hex} 00000000:0000 0A 00000000:00000000 00:00000000 00000000   1000 0 99001\n"
                + f"   1: 00000000:{port_hex} 00000000:0000 0A 00000000:00000000 00:00000000 00000000   1000 0 99002\n",
                encoding="utf-8",
            )
            self.assertFalse(cfg_mod.verify_local_listener_pid("127.0.0.1", 2501, 4242, exact_bind=True, proc_root=proc))


class TestGnssNmeaBridge(unittest.TestCase):
    def test_checksum_validation(self) -> None:
        valid = _nmea_with_checksum("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
        self.assertTrue(gnss_mod.is_valid_nmea_sentence(valid))
        self.assertFalse(gnss_mod.is_valid_nmea_sentence(valid[:-2] + "00"))
        self.assertFalse(gnss_mod.is_valid_nmea_sentence("not-nmea"))
        self.assertFalse(gnss_mod.is_valid_nmea_sentence("$*00"))

    def test_tcp_broadcaster_streams_valid_sentences_only(self) -> None:
        valid = _nmea_with_checksum("GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W")
        srv = gnss_mod.NmeaTcpBroadcaster(host="127.0.0.1", port=0)
        srv.start()
        try:
            with socket.create_connection(("127.0.0.1", srv.bound_port), timeout=2.0) as cli:
                cli.settimeout(2.0)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if srv.broadcast_line(valid) > 0:
                        break
                    time.sleep(0.05)
                self.assertEqual(srv.broadcast_line("junk line"), 0)
                received = cli.recv(4096)
                self.assertIn((valid + "\r\n").encode("ascii"), received)
        finally:
            srv.close()

    def test_bridge_shuts_down_cleanly_while_child_is_silent(self) -> None:
        stop = threading.Event()
        spawned: list[subprocess.Popen[bytes]] = []

        def fake_popen(_cmd, **kwargs):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            spawned.append(proc)
            return proc

        t = threading.Thread(
            target=gnss_mod.run_bridge,
            kwargs={
                "host": "127.0.0.1",
                "port": 0,
                "stop_event": stop,
                "install_signals": False,
                "popen_factory": fake_popen,
            },
            daemon=True,
        )
        t.start()
        deadline = time.monotonic() + 3.0
        while not spawned and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(spawned), 1)
        stop.set()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertIsNotNone(spawned[0].poll())
        assert spawned[0].stdout is not None
        self.assertTrue(spawned[0].stdout.closed)

    def test_bridge_sigterm_during_child_startup_does_not_deadlock(self) -> None:
        spawned: list[subprocess.Popen[bytes]] = []

        def fake_popen_and_sigterm(_cmd, **kwargs):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            spawned.append(proc)
            os.kill(os.getpid(), signal.SIGTERM)
            return proc

        rc = gnss_mod.run_bridge(
            host="127.0.0.1",
            port=0,
            gnss_ctl_bin="/nonexistent/gnss-ctl",
            install_signals=True,
            popen_factory=fake_popen_and_sigterm,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())
        assert spawned[0].stdout is not None
        self.assertTrue(spawned[0].stdout.closed)

    def test_bridge_sigterm_during_restart_wait_wakes_promptly(self) -> None:
        spawned_count = 0

        def fake_immediate_exit(_cmd, **kwargs):
            nonlocal spawned_count
            spawned_count += 1
            return subprocess.Popen(
                [sys.executable, "-c", "pass"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )

        rc, elapsed = _run_with_sigterm_in_wait(
            gnss_mod,
            lambda: gnss_mod.run_bridge(
                host="127.0.0.1",
                port=0,
                gnss_ctl_bin="/nonexistent/gnss-ctl",
                restart_delay_s=30.0,
                install_signals=True,
                popen_factory=fake_immediate_exit,
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(spawned_count, 1)
        self.assertLess(elapsed, 2.5)


class _MockKismetHandler(http.server.BaseHTTPRequestHandler):
    expected_token = "secret-readonly-token"
    redirect_mode = False
    oversize_mode = False

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        if self.redirect_mode:
            self.send_response(302)
            self.send_header("Location", "http://example.invalid/steal")
            self.end_headers()
            return
        cookie = self.headers.get("Cookie", "")
        if f"KISMET={self.expected_token}" not in cookie:
            self.send_response(401)
            self.end_headers()
            return
        if self.oversize_mode:
            body = b"{" + b" " * 2048 + b"}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        payload: object
        if self.path == "/system/status.json":
            payload = {"kismet.system.devices.count": 3}
        elif self.path == "/datasource/all_sources.json":
            payload = [
                {"kismet.datasource.name": "usb-wifi-0", "kismet.datasource.running": True},
            ]
        elif self.path.startswith("/devices/last-time/"):
            payload = [
                {
                    "kismet.device.base.phyname": "IEEE802.11",
                    "kismet.device.base.macaddr": "AA:BB:CC:11:22:33",
                    "kismet.device.base.manuf": "Ubiquiti",
                    "kismet.device.base.commonname": "Lab-WiFi\x1b[31m",
                    "kismet.device.base.signal": {"kismet.common.signal.last_signal": -54},
                    "kismet.device.base.last_time": 1700000020,
                },
                {
                    "kismet.device.base.phyname": "BTLE",
                    "kismet.device.base.macaddr": "11:22:33:44:55:66",
                    "kismet.device.base.manuf": "Sony",
                    "kismet.device.base.commonname": "WH-1000XM5",
                    "kismet.device.base.signal": {"kismet.common.signal.last_signal": -62},
                    "kismet.device.base.last_time": 1700000010,
                },
                {
                    "kismet.device.base.phyname": "RTL433",
                    "kismet.device.base.macaddr": "00:00:00:00:01:02",
                    "kismet.device.base.manuf": "Acurite",
                    "kismet.device.base.commonname": "Weather-01",
                    "kismet.device.base.last_time": 1700000005,
                },
            ]
        elif self.path == "/alerts/all_alerts.json":
            payload = [
                {
                    "kismet.alert.header": "DEAUTHFLOOD",
                    "kismet.alert.timestamp_sec": 1700000050,
                    "kismet.alert.timestamp_usec": 123,
                    "kismet.alert.transmitter_mac": "AA:BB:CC:11:22:33",
                }
            ]
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestKismetHwCompanion(unittest.TestCase):
    def test_sanitize_display_text_strips_ansi_and_controls(self) -> None:
        raw = "Hello\x1b[31m\nWorld\t\x00!"
        cleaned = comp_mod.sanitize_display_text(raw)
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertNotIn("\x00", cleaned)

    def test_sqlite_isolation_drops_uid_gid_and_extra_groups(self) -> None:
        fake_pw = mock.Mock(pw_uid=1001, pw_gid=1001)
        fake_grp = mock.Mock(gr_gid=120, gr_mem=["pixel"])
        captured_kwargs: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            captured_kwargs.update(kwargs)
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"online": True, "stale": False, "source_backend": "sqlite", "total_devices": 4}),
            )

        with (
            mock.patch.object(comp_mod.os, "geteuid", return_value=0),
            mock.patch.object(comp_mod.pwd, "getpwnam", return_value=fake_pw),
            mock.patch.object(comp_mod.grp, "getgrnam", return_value=fake_grp),
            mock.patch.object(comp_mod.subprocess, "run", side_effect=fake_run),
        ):
            snap = comp_mod.poll_kismet_sqlite_isolated(pathlib.Path("/var/lib/headless-kismet/logs"), sqlite_user="pixel")
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertEqual(snap.total_devices, 4)
            self.assertEqual(captured_kwargs["user"], 1001)
            self.assertEqual(captured_kwargs["group"], 1001)
            self.assertEqual(captured_kwargs["extra_groups"], [120])

        # Non-root UID with primary GID 0 must be refused
        bad_pw = mock.Mock(pw_uid=1001, pw_gid=0)
        with (
            mock.patch.object(comp_mod.os, "geteuid", return_value=0),
            mock.patch.object(comp_mod.pwd, "getpwnam", return_value=bad_pw),
            mock.patch.object(comp_mod.subprocess, "run") as run_mock,
        ):
            self.assertIsNone(
                comp_mod.poll_kismet_sqlite_isolated(pathlib.Path("/var/lib/headless-kismet/logs"), sqlite_user="bad")
            )
            run_mock.assert_not_called()

    def test_load_api_key_refuses_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            real = root / "real.key"
            real.write_text("my-token\n", encoding="utf-8")
            link = root / "link.key"
            link.symlink_to(real)
            self.assertEqual(comp_mod.load_api_key(None, real), "my-token")
            self.assertIsNone(comp_mod.load_api_key(None, link))

    def test_read_device_telemetry_portable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            conf = root / "device.conf"
            conf.write_text('DEVICE_CODENAME="pdx223"\nDEVICE_NAME="Sony Xperia 1 IV"\n', encoding="utf-8")
            ps = root / "power_supply"
            bat = ps / "qcom-battmgr-bat"
            bat.mkdir(parents=True)
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "capacity").write_text("84\n", encoding="utf-8")
            (bat / "status").write_text("Discharging\n", encoding="utf-8")

            th = root / "thermal"
            tz0 = th / "thermal_zone0"
            tz1 = th / "thermal_zone1"
            tz0.mkdir(parents=True)
            tz1.mkdir(parents=True)
            (tz0 / "temp").write_text("36500\n", encoding="utf-8")
            (tz1 / "temp").write_text("41200\n", encoding="utf-8")

            tel = comp_mod.read_device_telemetry(device_conf=conf, power_root=ps, thermal_root=th)
            self.assertEqual(tel.codename, "pdx223")
            self.assertEqual(tel.battery_pct, 84)
            self.assertEqual(tel.temp_c, 41.2)

    def test_poll_kismet_sqlite_uri_encoding_symlinks_and_staleness(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_dir = pathlib.Path(td)
            # Filename with URI delimiter characters (? and # and space)
            db_path = log_dir / "Kismet 2026?mode=rw#frag.kismet"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE devices (
                    first_time INT, last_time INT, devkey TEXT, phyname TEXT,
                    devmac TEXT, strongest_signal INT, type TEXT, device BLOB
                );
                CREATE TABLE alerts (
                    ts_sec INT, ts_usec INT, phyname TEXT, devmac TEXT,
                    lat REAL, lon REAL, header TEXT, json BLOB
                );
                CREATE TABLE datasources (
                    uuid TEXT, typestring TEXT, definition TEXT, name TEXT,
                    interface TEXT, json BLOB
                );
                """
            )
            conn.execute(
                "INSERT INTO devices VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    100,
                    200,
                    "k1",
                    "IEEE802.11",
                    "AA:BB:CC:DD:EE:01",
                    -49,
                    "Wi-Fi AP",
                    json.dumps(
                        {"kismet.device.base.manuf": "Sony", "kismet.device.base.commonname": "Studio-6E"}
                    ).encode("utf-8"),
                ),
            )
            conn.execute(
                "INSERT INTO alerts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (215, 5, "IEEE802.11", "AA:BB:CC:DD:EE:01", 0.0, 0.0, "BSSTIMESTAMP", b"{}"),
            )
            conn.execute(
                "INSERT INTO datasources VALUES (?, ?, ?, ?, ?, ?)",
                ("u1", "linuxwifi", "wlx0", "usb-wifi-0", "wlx0", b"{}"),
            )
            conn.commit()
            conn.close()

            # Symlink with newer mtime must be ignored
            target_elsewhere = pathlib.Path(td) / "outside.db"
            target_elsewhere.write_text("not a db", encoding="utf-8")
            (log_dir / "zzz-symlink.kismet").symlink_to(target_elsewhere)

            uri = comp_mod.build_readonly_sqlite_uri(db_path)
            self.assertIn("%3Fmode%3Drw%23frag", uri)
            self.assertTrue(uri.endswith("?mode=ro"))

            snap = comp_mod.poll_kismet_sqlite(log_dir, stale_after_s=120.0, now=time.time())
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertTrue(snap.online)
            self.assertFalse(snap.stale)
            self.assertEqual(snap.total_devices, 1)
            self.assertEqual(snap.last_alert_key, "215:5:BSSTIMESTAMP:AA:BB:CC:DD:EE:01")

            # Stale DB (future `now`) marks snap offline + stale
            snap_stale = comp_mod.poll_kismet_sqlite(log_dir, stale_after_s=60.0, now=time.time() + 300.0)
            self.assertIsNotNone(snap_stale)
            assert snap_stale is not None
            self.assertFalse(snap_stale.online)
            self.assertTrue(snap_stale.stale)
            mood = comp_mod.evaluate_mood(snap_stale, comp_mod.DeviceTelemetry(codename="pdx223"))
            self.assertEqual(mood.state, "STALE")

    def test_poll_kismet_api_auth_redirects_and_bounds(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockKismetHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            _MockKismetHandler.redirect_mode = False
            _MockKismetHandler.oversize_mode = False
            self.assertIsNone(comp_mod.poll_kismet_api(url, api_key=None))
            snap = comp_mod.poll_kismet_api(url, api_key="secret-readonly-token")
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertTrue(snap.online)
            self.assertEqual(snap.last_alert_key, "1700000050:123:DEAUTHFLOOD:AA:BB:CC:11:22:33")
            self.assertNotIn("\x1b", snap.recent_devices[0]["name"])

            # Cross-origin redirect must be refused
            _MockKismetHandler.redirect_mode = True
            self.assertIsNone(comp_mod.poll_kismet_api(url, api_key="secret-readonly-token"))

            # Oversized response is rejected
            _MockKismetHandler.redirect_mode = False
            _MockKismetHandler.oversize_mode = True
            with self.assertRaises(ValueError):
                comp_mod._http_get_json(f"{url}/system/status.json", api_key="secret-readonly-token", max_bytes=128)
        finally:
            _MockKismetHandler.redirect_mode = False
            _MockKismetHandler.oversize_mode = False
            server.shutdown()
            server.server_close()

    def test_alert_tracker_detects_new_alert_at_full_backlog(self) -> None:
        tracker = comp_mod.AlertTracker()
        s1 = comp_mod.KismetSnapshot(online=True, alert_count=100, last_alert_key="1000:1:OLD:AA")
        s2 = comp_mod.KismetSnapshot(online=True, alert_count=100, last_alert_key="1000:1:OLD:AA")
        s3 = comp_mod.KismetSnapshot(online=True, alert_count=100, last_alert_key="1005:2:NEW:BB")
        self.assertFalse(tracker.observe(s1))  # initial baseline
        self.assertFalse(tracker.observe(s2))  # unchanged
        self.assertTrue(tracker.observe(s3))   # same count=100, new key -> detected!

    def test_real_hw_buttons_events_dispatch_short_and_long_press(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            leds = pathlib.Path(td)
            rgb = leds / "rgb:status"
            rgb.mkdir()
            (rgb / "multi_index").write_text("red green blue\n", encoding="utf-8")

            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0)

            tracker = hw_buttons_mod.ButtonTracker(long_press_ms=1000)
            # Feed real raw EV_KEY events through hw-buttons ButtonTracker
            ev_press_short = tracker.feed_raw_event(100, 0, hw_buttons_mod.EV_KEY, 528, 1)  # camera_focus down
            ev_rel_short = tracker.feed_raw_event(100, 200_000, hw_buttons_mod.EV_KEY, 528, 0)  # 200ms short_press
            ev_press_long = tracker.feed_raw_event(102, 0, hw_buttons_mod.EV_KEY, 114, 1)  # vol_down down
            ev_rel_long = tracker.feed_raw_event(103, 500_000, hw_buttons_mod.EV_KEY, 114, 0)  # 1500ms long_press
            assert ev_press_short and ev_rel_short and ev_press_long and ev_rel_long
            self.assertEqual(ev_rel_short["press_type"], "short_press")
            self.assertEqual(ev_rel_long["press_type"], "long_press")

            with mock.patch.object(comp_mod.subprocess, "run", side_effect=fake_run):
                led = comp_mod.RgbLedController(enabled=True, leds_sysfs=leds, flashlight_bin="/usr/local/bin/flashlight")
                wake = threading.Event()
                page = [0]
                self.assertIsNone(comp_mod.handle_button_event(ev_press_short, led=led, wake_event=wake, page_holder=page))
                self.assertEqual(
                    comp_mod.handle_button_event(ev_rel_short, led=led, wake_event=wake, page_holder=page),
                    "next_page",
                )
                self.assertEqual(page[0], 1)
                self.assertEqual(
                    comp_mod.handle_button_event(ev_rel_long, led=led, wake_event=wake, page_holder=page),
                    "toggle_led",
                )
                self.assertTrue(led.quiet)
                self.assertEqual(calls[-1], ["/usr/local/bin/flashlight", "rgb", "off"])

    def test_drm_mode_geometry_and_setcrtc_ioctl_buffer_layout(self) -> None:
        # struct drm_mode_modeinfo: clock(I@0), hdisplay(H@4), hsync_start(H@6),
        # hsync_end(H@8), htotal(H@10), hskew(H@12), vdisplay(H@14), ...
        mode_bytes = bytearray(68)
        struct.pack_into("<IHHHHHH", mode_bytes, 0, 148500, 1920, 2008, 2052, 2200, 77, 1080)
        w, h = comp_mod.parse_drm_mode_geometry(bytes(mode_bytes))
        self.assertEqual((w, h), (1920, 1080))  # must read vdisplay@14, NOT hskew@12 (77)!

        sc = comp_mod.build_drm_setcrtc_payload(0x12345678, crtc_id=42, fb_id=99, mode_bytes=bytes(mode_bytes))
        self.assertEqual(len(sc), 104)
        ptr, cnt, crtc, fb, x, y, gamma, mode_valid = struct.unpack_from("<QIIIIIII", sc, 0)
        self.assertEqual((ptr, cnt, crtc, fb, x, y, gamma, mode_valid), (0x12345678, 1, 42, 99, 0, 0, 0, 1))
        self.assertEqual(bytes(sc[36:104]), bytes(mode_bytes))

    def test_fbdev_screeninfo_validation(self) -> None:
        def make_info(
            *,
            xres=320,
            yres=240,
            xoff=0,
            yoff=0,
            bpp=32,
            gray=0,
            rgb=(16, 8, 8, 8, 0, 8),
            visual=2,
            stride=1280,
            smem_len=1280 * 240,
        ):
            vinfo = bytearray(160)
            struct.pack_into("<8I", vinfo, 0, xres, yres, xres, yres, xoff, yoff, bpp, gray)
            struct.pack_into("<3I", vinfo, 32, rgb[0], rgb[1], 0)
            struct.pack_into("<3I", vinfo, 44, rgb[2], rgb[3], 0)
            struct.pack_into("<3I", vinfo, 56, rgb[4], rgb[5], 0)
            finfo = bytearray(68)
            struct.pack_into("<I", finfo, 24, smem_len)
            struct.pack_into("<I", finfo, 36, visual)
            struct.pack_into("<I", finfo, 48, stride)
            return bytes(vinfo), bytes(finfo)

        ok32 = comp_mod.parse_fb_screeninfo(*make_info())
        self.assertIsNotNone(ok32)
        assert ok32 is not None
        self.assertEqual(ok32["pixfmt"], "xrgb8888")

        ok16 = comp_mod.parse_fb_screeninfo(*make_info(bpp=16, rgb=(11, 5, 5, 6, 0, 5), stride=640, smem_len=640 * 240))
        self.assertIsNotNone(ok16)
        assert ok16 is not None
        self.assertEqual(ok16["pixfmt"], "rgb565")

        # Reject invalid visual, non-zero offset, undersized smem_len, or unknown channel layout
        self.assertIsNone(comp_mod.parse_fb_screeninfo(*make_info(visual=3)))
        self.assertIsNone(comp_mod.parse_fb_screeninfo(*make_info(yoff=10)))
        self.assertIsNone(comp_mod.parse_fb_screeninfo(*make_info(smem_len=100)))
        self.assertIsNone(comp_mod.parse_fb_screeninfo(*make_info(rgb=(0, 5, 5, 5, 10, 5))))

    def test_pixel_canvas_display_and_tui_rendering(self) -> None:
        snap = comp_mod.KismetSnapshot(
            online=True,
            source_backend="sqlite",
            total_devices=15,
            wifi_devices=9,
            ble_devices=5,
            sdr_devices=1,
            alert_count=0,
            active_sources=["usb-wifi-0"],
            recent_devices=[{"phy": "wifi", "mac": "AA:BB:CC:11:22:33", "manuf": "Sony", "name": "Test", "signal": -55}],
        )
        tel = comp_mod.DeviceTelemetry(codename="pdx223", battery_pct=77, temp_c=33.5)
        mood = comp_mod.evaluate_mood(snap, tel)

        for page in (0, 1):
            canvas = comp_mod.render_status_canvas(snap, tel, mood, width=320, height=240, page=page)
            ppm = canvas.to_ppm_bytes()
            self.assertTrue(ppm.startswith(b"P6\n320 240\n255\n"))
            self.assertEqual(len(ppm), len(b"P6\n320 240\n255\n") + 320 * 240 * 3)
            self.assertEqual(len(canvas.to_xrgb8888()), 320 * 240 * 4)
            self.assertEqual(len(canvas.to_rgb565()), 320 * 240 * 2)
            self.assertGreater(sum(canvas.pixels), 200)

        tui = comp_mod.format_tui_frame(snap, tel, mood, kismet_port=2501)
        self.assertIn("KISMET RF OBSERVER [pdx223]", tui)
        self.assertIn("TOTAL: 15", tui)
        self.assertIn("AA:BB:CC:11:22:33", tui)

        disp = comp_mod.DisplayBackend(enabled=True, fb_path="/nonexistent/fb0", drm_glob="/nonexistent/card*")
        self.assertEqual(disp.kind, "none")
        disp.close()


class TestKismetSetupScript(unittest.TestCase):
    def test_setup_and_ap_scripts_syntax_and_help(self) -> None:
        for script in (SETUP_SH, AP_HOTSPOT_SH):
            chk = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, msg=f"{script}: {chk.stderr}")

        hlp = subprocess.run(["bash", str(SETUP_SH), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(hlp.returncode, 0, msg=hlp.stderr)
        self.assertIn("--portable", hlp.stdout)
        self.assertIn("--ap-mode", hlp.stdout)
        self.assertIn("--ap-passphrase-file", hlp.stdout)
        self.assertIn("--wifi-scan", hlp.stdout)
        self.assertIn("--enable-bluetooth", hlp.stdout)
        self.assertIn("--sdr-mode", hlp.stdout)
        self.assertIn("--teardown", hlp.stdout)
        self.assertNotIn("rtlamr", hlp.stdout)

        # CLI --ap-passphrase (both space and '=' forms) and unknown --foo=val never echo secrets
        for bad_args, secret in (
            (["--ap-passphrase", "TopSecret999"], "TopSecret999"),
            (["--ap-passphrase=TopSecretEq999"], "TopSecretEq999"),
            (["--unknown-opt=UnknownSecret999"], "UnknownSecret999"),
        ):
            res = subprocess.run(
                ["bash", str(SETUP_SH), *bad_args],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 2)
            self.assertNotIn(secret, res.stderr)

        # Non-root refusal does not echo arbitrary CLI arguments back
        if os.geteuid() != 0:
            non_root = subprocess.run(
                ["bash", str(SETUP_SH), "--ap-ssid", "OpaqueSecretSsid"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(non_root.returncode, 1)
            self.assertNotIn("OpaqueSecretSsid", non_root.stderr)

        # ap-hotspot.sh rejects invalid names, base==ap collisions, and unmanaged interface deletion
        bad_if = subprocess.run(["bash", str(AP_HOTSPOT_SH), "stop", "../evil"], capture_output=True, text=True, check=False)
        self.assertEqual(bad_if.returncode, 2)
        same_if = subprocess.run(
            ["bash", str(AP_HOTSPOT_SH), "start", "wlan0", "wlan0", "02:11:22:33:44:55", "10.42.0.1/24", "/tmp/h", "/tmp/d"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(same_if.returncode, 2)
        unmanaged = subprocess.run(["bash", str(AP_HOTSPOT_SH), "stop", "lo"], capture_output=True, text=True, check=False)
        self.assertEqual(unmanaged.returncode, 0)
        self.assertIn("refusing to delete unmanaged interface", unmanaged.stderr)

        # setup.sh accepts --gps-mode gnss (rejecting bogus values with exit 2), wires kismet-gnss.service
        # after sony-qmi-compat.service, installs rollback trap before starting kismet-ap.service, and defers
        # enabling kismet-ap.service until KISMET_VERIFIED=1.
        import re

        setup_text = SETUP_SH.read_text(encoding="utf-8")
        gps_case_match = re.search(r'case "\$\{GPS_MODE\}" in.*?esac', setup_text, re.DOTALL)
        assert gps_case_match is not None, "missing GPS_MODE case validator in setup.sh"
        gps_case = gps_case_match.group(0)
        for mode_val, want_rc in (("auto", 0), ("off", 0), ("gnss", 0), ("pixel-gnss", 0), ("gpsd", 0), ("bogus", 2)):
            chk = subprocess.run(
                ["bash", "-c", f'GPS_MODE="$1"\n{gps_case}', "_", mode_val],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk.returncode, want_rc, msg=f"GPS_MODE={mode_val}: {chk.stderr}")

        self.assertIn("After=mount-vendor.service pd-mapper.service tqftpserv.service sony-qmi-compat.service", setup_text)
        self.assertLess(
            setup_text.index("trap cleanup_unverified_kismet EXIT"),
            setup_text.index("systemctl restart kismet-ap.service"),
        )
        self.assertLess(
            setup_text.index('KISMET_VERIFIED="1"'),
            setup_text.index("systemctl enable kismet-ap.service"),
        )

    def test_qcom_pdx223_onboard_gnss_autodetect_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            dev_conf = root / "device.conf"
            dev_conf.write_text(
                'DEVICE="pdx223"\nDEVICE_NAME="Sony Xperia 1 IV"\nDEVICE_SOC="sm8450"\n',
                encoding="utf-8",
            )
            rp3 = sysfs / "class" / "remoteproc" / "remoteproc3"
            (rp3 / "device" / "of_node").mkdir(parents=True)
            (rp3 / "name").write_text("modem\n", encoding="utf-8")
            (rp3 / "state").write_text("offline\n", encoding="utf-8")
            (rp3 / "firmware").write_text("qcom/sm8450/Sony/nagara/modem.mbn\n", encoding="utf-8")
            (rp3 / "device" / "of_node" / "compatible").write_bytes(b"qcom,sm8450-mpss-pas\x00")
            fw = root / "lib" / "firmware" / "updates" / "qcom" / "sm8450" / "Sony" / "nagara" / "modem.mbn"
            fw.parent.mkdir(parents=True)
            fw.write_bytes(b"\x7fELF")
            ipa_drv = sysfs / "bus" / "platform" / "drivers" / "ipa"
            (ipa_drv / "3f40000.ipa").mkdir(parents=True)

            avail, backend = cfg_mod.detect_onboard_gnss(
                gnss_tty=root / "no-ttyBCM",
                sysfs_root=sysfs,
                root=root,
                gnss_ctl_bin="/usr/local/bin/gnss-ctl",
                rmtfs_bin="/usr/bin/rmtfs",
                tqftpserv_bin="/usr/bin/tqftpserv",
            )
            self.assertTrue(avail)
            self.assertEqual(backend, "qmi-loc")

            summary = cfg_mod.detect_hardware_summary(
                device_conf=dev_conf,
                net_sysfs=root / "nonet",
                bt_sysfs=root / "nobt",
                usb_sysfs=root / "nousb",
                gnss_tty=root / "no-ttyBCM",
                sysfs_root=sysfs,
                root=root,
                gnss_ctl_bin="/usr/local/bin/gnss-ctl",
                rmtfs_bin="/usr/bin/rmtfs",
                tqftpserv_bin="/usr/bin/tqftpserv",
            )
            self.assertTrue(summary["gnss_available"])
            self.assertEqual(summary["gnss_backend"], "qmi-loc")

            with mock.patch.object(cfg_mod, "detect_hardware_summary", return_value=summary):
                ns = cfg_mod.build_parser().parse_args(["render", "--gps-mode", "auto"])
                _hw, plan = cfg_mod._resolve_plan(ns)
            self.assertEqual(plan["gps_mode"], "gnss")

            conf_gnss = cfg_mod.render_kismet_site_conf(
                device_codename="pdx223",
                device_name="Sony Xperia 1 IV",
                gps_mode=plan["gps_mode"],
            )
            self.assertIn("gps=tcp:host=127.0.0.1,port=10110,name=onboard-gnss", conf_gnss)

            # Backward-compatible pixel-gnss alias still renders the loopback TCP GPS bridge
            conf_alias = cfg_mod.render_kismet_site_conf(
                device_codename="pdx223",
                device_name="Sony Xperia 1 IV",
                gps_mode="pixel-gnss",
            )
            self.assertIn("gps=tcp:host=127.0.0.1,port=10110,name=pixel-gnss", conf_alias)

            # Missing IPA binding must not advertise QMI LOC GNSS as ready on SM8450
            (ipa_drv / "3f40000.ipa").rmdir()
            avail_no_ipa, backend_no_ipa = cfg_mod.detect_onboard_gnss(
                gnss_tty=root / "no-ttyBCM",
                sysfs_root=sysfs,
                root=root,
                gnss_ctl_bin="/usr/local/bin/gnss-ctl",
                rmtfs_bin="/usr/bin/rmtfs",
                tqftpserv_bin="/usr/bin/tqftpserv",
            )
            self.assertFalse(avail_no_ipa)
            self.assertIsNone(backend_no_ipa)

            # SM8150 (Pixel 4 flame) runs MPSS without AP IPA and exposes QMI LOC immediately
            (rp3 / "device" / "of_node" / "compatible").write_bytes(b"qcom,sm8150-mpss-pas\x00")
            (rp3 / "state").write_text("running\n", encoding="utf-8")
            avail_sm8150, backend_sm8150 = cfg_mod.detect_onboard_gnss(
                gnss_tty=root / "no-ttyBCM",
                sysfs_root=sysfs,
                root=root,
                gnss_ctl_bin="/usr/local/bin/gnss-ctl",
                rmtfs_bin="/usr/bin/rmtfs",
                tqftpserv_bin="/usr/bin/tqftpserv",
            )
            self.assertTrue(avail_sm8150)
            self.assertEqual(backend_sm8150, "qmi-loc")

    def test_wifi_scan_once_accepts_empty_scan_and_attaches_fresh_nmea_gps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok = pathlib.Path(td) / "scanreport.key"
            tok.write_text("scan-tok-gps\n", encoding="utf-8")

            # S1: Successful `iw scan` with 0 APs (rc=0, empty stdout) must succeed under `--once`
            # (without `--require-submit`), while non-zero `iw` failure still fails.
            with (
                mock.patch.object(wifi_scan_mod, "_find_tool", side_effect=lambda name, _o=None: f"/usr/sbin/{name}"),
                mock.patch.object(wifi_scan_mod, "_run_cmd_interruptible", return_value=(0, "", "")),
            ):
                raw_empty, is_dump = wifi_scan_mod.run_iw_scan("wlan0")
                self.assertEqual(raw_empty, "")
                self.assertFalse(is_dump)
                rc_empty = wifi_scan_mod.run_daemon(
                    iface="wlan0",
                    token_file=tok,
                    once=True,
                    require_submit=False,
                    install_signals=False,
                )
                self.assertEqual(rc_empty, 0)

            with (
                mock.patch.object(wifi_scan_mod, "_find_tool", side_effect=lambda name, _o=None: f"/usr/sbin/{name}"),
                mock.patch.object(wifi_scan_mod, "_run_cmd_interruptible", return_value=(240, "", "command failed: Device or resource busy")),
            ):
                rc_fail = wifi_scan_mod.run_daemon(
                    iface="wlan0",
                    token_file=tok,
                    once=True,
                    require_submit=False,
                    install_signals=False,
                )
                self.assertEqual(rc_fail, 1)

            # S1: When BOTH live triggers fail and only cached `scan dump` returns empty (or stale-only),
            # `--once` MUST fail (rc=1) instead of treating an empty cache fallback as a healthy scan.
            def _triggers_fail_empty_dump(cmd: list[str], **_kw: object) -> tuple[int, str, str]:
                if cmd[-1] == "dump":
                    return 0, "", ""
                if cmd[0].endswith("/ip"):
                    return 0, "", ""
                return 240, "", "Device or resource busy"

            with (
                mock.patch.object(wifi_scan_mod, "_find_tool", side_effect=lambda name, _o=None: f"/usr/sbin/{name}"),
                mock.patch.object(wifi_scan_mod, "_run_cmd_interruptible", side_effect=_triggers_fail_empty_dump),
            ):
                with self.assertRaises(RuntimeError) as ctx_empty_dump:
                    wifi_scan_mod.run_iw_scan("wlan0")
                self.assertIn("Device or resource busy", str(ctx_empty_dump.exception))
                self.assertIn("cached scan dump was empty", str(ctx_empty_dump.exception))
                self.assertEqual(
                    wifi_scan_mod.run_daemon(
                        iface="wlan0",
                        token_file=tok,
                        once=True,
                        require_submit=False,
                        install_signals=False,
                    ),
                    1,
                )

            stale_dump = (
                "BSS aa:bb:cc:11:22:33(on wlan0)\n"
                "\tfreq: 2437.0\n"
                "\tsignal: -55.00 dBm\n"
                "\tlast seen: 180000 ms ago\n"
                "\tSSID: StaleOnly\n"
            )
            with mock.patch.object(wifi_scan_mod, "run_iw_scan", return_value=(stale_dump, True)):
                self.assertEqual(
                    wifi_scan_mod.run_daemon(
                        iface="wlan0",
                        token_file=tok,
                        once=True,
                        require_submit=False,
                        install_signals=False,
                    ),
                    1,
                )

            # S2: NMEA GGA + RMC fix parsing, stale expiry, and report coordinate injection.
            gga = _nmea_with_checksum("GNGGA,123519.00,3157.1410,S,11551.6300,E,1,08,0.9,42.5,M,0.0,M,,")
            rmc = _nmea_with_checksum("GNRMC,123519.00,A,3157.1410,S,11551.6300,E,10.0,084.4,091226,,,A")

            now_val = [100.0]
            reader = wifi_scan_mod.NmeaTcpFixReader("127.0.0.1", 10110, max_age_s=10.0, clock=lambda: now_val[0])
            self.assertTrue(reader.ingest_line(gga))
            self.assertTrue(reader.ingest_line(rmc))
            fix = reader.get_fix()
            self.assertIsNotNone(fix)
            assert fix is not None
            self.assertAlmostEqual(fix["lat"], -31.95235, places=4)
            self.assertAlmostEqual(fix["lon"], 115.8605, places=4)
            self.assertAlmostEqual(fix["alt"], 42.5, places=1)
            self.assertAlmostEqual(fix["speed"], 18.52, places=2)

            enriched = wifi_scan_mod.attach_gps_fix([{"bssid": "aa:bb:cc:11:22:33", "signal": -55}], fix)
            self.assertAlmostEqual(enriched[0]["lat"], -31.95235, places=4)
            self.assertAlmostEqual(enriched[0]["lon"], 115.8605, places=4)
            self.assertAlmostEqual(enriched[0]["alt"], 42.5, places=1)

            # Fix expires once stale past max_age_s
            now_val[0] = 115.0
            self.assertIsNone(reader.get_fix())

            # Live loopback TCP integration: spin up a tiny local NMEA server and verify run_daemon
            # attaches coords on fresh scan (is_dump=False) and omits them on cached scan dump (is_dump=True).
            def _run_geo_daemon(scan_text: str, is_dump: bool) -> list[list[dict[str, object]]]:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", 0))
                port = srv.getsockname()[1]
                srv.listen(2)

                def _serve() -> None:
                    try:
                        srv.settimeout(3.0)
                        conn, _ = srv.accept()
                        with conn:
                            conn.sendall((gga + "\r\n").encode("ascii"))
                            time.sleep(0.3)
                    except OSError:
                        pass
                    finally:
                        srv.close()

                t_srv = threading.Thread(target=_serve, daemon=True)
                t_srv.start()
                cap: list[list[dict[str, object]]] = []

                def _slow(_iface: str, **_kw: object) -> tuple[str, bool]:
                    time.sleep(0.15)
                    return scan_text, is_dump

                def _cap(reports: list[dict[str, object]], **_kw: object) -> tuple[bool, str]:
                    cap.append(list(reports))
                    return True, "HTTP 200"

                with (
                    mock.patch.object(wifi_scan_mod, "run_iw_scan", side_effect=_slow),
                    mock.patch.object(wifi_scan_mod, "submit_scan_reports", side_effect=_cap),
                ):
                    rc_g = wifi_scan_mod.run_daemon(
                        iface="wlan0",
                        token_file=tok,
                        once=True,
                        nmea_tcp=f"127.0.0.1:{port}",
                        install_signals=False,
                    )
                t_srv.join(timeout=2.0)
                self.assertEqual(rc_g, 0)
                return cap

            fresh_scan = (
                "BSS aa:bb:cc:11:22:33(on wlan0)\n"
                "\tfreq: 2437.0\n"
                "\tsignal: -55.00 dBm\n"
                "\tSSID: GeoAP\n"
            )
            captured = _run_geo_daemon(fresh_scan, False)
            self.assertEqual(len(captured), 1)
            self.assertAlmostEqual(float(captured[0][0]["lat"]), -31.95235, places=4)
            self.assertAlmostEqual(float(captured[0][0]["lon"]), 115.8605, places=4)
            self.assertAlmostEqual(float(captured[0][0]["alt"]), 42.5, places=1)

            # S7: Cached `scan dump` (is_dump=True) MUST NOT attach current GPS coordinates to older BSS entries.
            cached_dump = (
                "BSS aa:bb:cc:11:22:33(on wlan0)\n"
                "\tfreq: 2437.0\n"
                "\tsignal: -55.00 dBm\n"
                "\tlast seen: 20000 ms ago\n"
                "\tSSID: CachedAP\n"
            )
            captured_dump = _run_geo_daemon(cached_dump, True)
            self.assertEqual(len(captured_dump), 1)
            self.assertNotIn("lat", captured_dump[0][0])
            self.assertNotIn("lon", captured_dump[0][0])

    def test_strict_passive_defaults_and_setup_unit_hardening(self) -> None:
        # S4: Omitting kis_log_packets or dot11_keep_eapol fails strict_passive because Kismet defaults both to true.
        minimal_unset = "httpd_bind_address=127.0.0.1\nlog_prefix=/var/lib/headless-kismet/logs\nlog_types=kismet\n"
        diag_unset = cfg_mod.validate_site_conf_text(minimal_unset, strict_passive=True)
        self.assertFalse(diag_unset["valid"])
        self.assertTrue(any("kis_log_packets" in e for e in diag_unset["errors"]))
        self.assertTrue(any("dot11_keep_eapol" in e for e in diag_unset["errors"]))

        explicit_passive = minimal_unset + "kis_log_packets=false\ndot11_keep_eapol=false\n"
        diag_ok = cfg_mod.validate_site_conf_text(explicit_passive, strict_passive=True)
        self.assertTrue(diag_ok["valid"], msg=diag_ok["errors"])

        # S3 & S4 & S2 & S8 wiring in setup.sh
        setup_text = SETUP_SH.read_text(encoding="utf-8")
        self.assertIn('VALIDATE_ARGS=("${VALIDATE_TARGET}" --strict-passive --json)', setup_text)
        self.assertIn("--nmea-tcp 127.0.0.1:${EFF_GNSS_PORT}", setup_text)

        # S8: Executing setup.sh's validation handler on a rejected config prints errors to stderr
        import re

        val_block_match = re.search(r'VAL_RC=0\n.*?^fi$', setup_text, re.DOTALL | re.MULTILINE)
        assert val_block_match is not None, "missing explicit VAL_RC validation error handler in setup.sh"
        with tempfile.TemporaryDirectory() as td:
            bad_conf = pathlib.Path(td) / "kismet_site.conf"
            bad_conf.write_text(minimal_unset, encoding="utf-8")
            script = (
                "set -euo pipefail\n"
                f'INSTALL_LIB="{CFG_PATH.parent}"\n'
                f'VALIDATE_ARGS=("{bad_conf}" --strict-passive --json)\n'
                + val_block_match.group(0)
                + "\n"
            )
            res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("ERROR:", res.stderr)
            self.assertIn("kis_log_packets", res.stderr)

        # Verify rollback trap keeps retained kismet-ap and kismet-wifi-scan untouched while still cleaning up
        # kismet/companion/gnss (and cleans up all 5 units on a fresh/non-preserved run).
        cleanup_match = re.search(
            r"CLEANUP_UNITS=\(.*?trap cleanup_unverified_kismet EXIT",
            setup_text,
            re.DOTALL,
        )
        assert cleanup_match is not None, "missing CLEANUP_UNITS rollback block in setup.sh"
        cleanup_block = cleanup_match.group(0)
        for preserved_ap, preserved_scan, want_units in (
            ("0", "0", ["kismet-companion.service", "kismet-wifi-scan.service", "kismet-gnss.service", "kismet.service", "kismet-ap.service"]),
            ("1", "1", ["kismet-companion.service", "kismet-gnss.service", "kismet.service"]),
            ("1", "0", ["kismet-companion.service", "kismet-wifi-scan.service", "kismet-gnss.service", "kismet.service"]),
        ):
            trap_script = (
                "set -euo pipefail\n"
                'systemctl() { echo "$*"; }\n'
                f'PRESERVED_EXISTING_AP="{preserved_ap}"\n'
                f'PRESERVED_EXISTING_WIFI_SCAN="{preserved_scan}"\n'
                + cleanup_block
                + "\nexit 1\n"
            )
            trap_res = subprocess.run(["bash", "-c", trap_script], capture_output=True, text=True, check=False)
            self.assertEqual(trap_res.returncode, 1)
            lines = [ln.strip() for ln in trap_res.stdout.splitlines() if ln.strip()]
            expected_lines = []
            for unit in want_units:
                expected_lines.append(f"stop {unit}")
                expected_lines.append(f"disable {unit}")
            self.assertEqual(lines, expected_lines, msg=f"ap={preserved_ap} scan={preserved_scan}")

        # Verify retained hotspot custom --ap-iface extraction for --wifi-scan reruns
        ap_extract_match = re.search(
            r'AP_IGNORE_ARG=""\n.*?AP_IGNORE_ARG=" --ap-iface \$\{RETAINED_AP_IFACE\}"\n  fi',
            setup_text,
            re.DOTALL,
        )
        assert ap_extract_match is not None, "missing retained AP iface extraction block in setup.sh"
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            fake_unit = td_path / "kismet-ap.service"
            fake_unit.write_text(
                "[Service]\n"
                "ExecStart=/usr/local/lib/headless-kismet/ap-hotspot.sh start wlan0 customap7 02:11:22:33:44:55 10.42.0.1/24 /etc/headless-kismet/hostapd.conf /etc/headless-kismet/dnsmasq.conf\n"
                "ExecStopPost=/usr/local/lib/headless-kismet/ap-hotspot.sh stop customap7\n",
                encoding="utf-8",
            )
            fake_creds = td_path / "hotspot.creds"
            fake_creds.write_text("ssid=test\nap_iface=credsap9\n", encoding="utf-8")
            snippet = ap_extract_match.group(0).replace("/etc/systemd/system/kismet-ap.service", str(fake_unit))
            # 1) Extracts from retained kismet-ap.service
            res1 = subprocess.run(
                [
                    "bash", "-c",
                    f'set -euo pipefail\nAP_MODE="0"\nPRESERVED_EXISTING_AP="1"\nAP_IFACE="ap0"\nAP_IFACE_EXPLICIT="0"\nHOTSPOT_CREDS="{fake_creds}"\n{snippet}\nprintf "%s" "${{AP_IGNORE_ARG}}"\n',
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(res1.stdout, " --ap-iface customap7")
            # 2) Falls back to hotspot.creds when unit lacks ap-hotspot.sh line
            fake_unit.write_text("[Service]\nExecStart=/usr/local/bin/custom-ap\n", encoding="utf-8")
            res2 = subprocess.run(
                [
                    "bash", "-c",
                    f'set -euo pipefail\nAP_MODE="0"\nPRESERVED_EXISTING_AP="1"\nAP_IFACE="ap0"\nAP_IFACE_EXPLICIT="0"\nHOTSPOT_CREDS="{fake_creds}"\n{snippet}\nprintf "%s" "${{AP_IGNORE_ARG}}"\n',
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(res2.stdout, " --ap-iface credsap9")
            # 3) Explicit --ap-iface overrides retained detection
            res3 = subprocess.run(
                [
                    "bash", "-c",
                    f'set -euo pipefail\nAP_MODE="0"\nPRESERVED_EXISTING_AP="1"\nAP_IFACE="explicit1"\nAP_IFACE_EXPLICIT="1"\nHOTSPOT_CREDS="{fake_creds}"\n{snippet}\nprintf "%s" "${{AP_IGNORE_ARG}}"\n',
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(res3.stdout, " --ap-iface explicit1")


class TestKismetBugRegressions(unittest.TestCase):
    def test_nmea_checksum_rejects_signed_hex_and_non_ascii(self) -> None:
        # BUG048: strict ASCII 2-hex-digit NMEA checksum validation shared by both bridges.
        self.assertFalse(gnss_mod.is_valid_nmea_sentence("$AA*+0"))
        self.assertFalse(gnss_mod.is_valid_nmea_sentence("$AA* 0"))
        self.assertFalse(gnss_mod.is_valid_nmea_sentence("$AA*-0"))
        self.assertIsNone(wifi_scan_mod._verify_nmea_checksum("$AA*+0"))
        # Non-ASCII byte inside body must be rejected rather than silently stripped.
        self.assertFalse(gnss_mod.is_valid_nmea_sentence("$AAé*00"))
        self.assertIsNone(wifi_scan_mod._verify_nmea_checksum("$AAé*00"))
        self.assertTrue(gnss_mod.is_valid_nmea_sentence("$AA*00"))

    def test_validate_iface_rejects_dot_traversal_and_leading_dash(self) -> None:
        # BUG062: block '.', '..', and leading '-' CLI option injection.
        for bad in (".", "..", "-V", "--help", "a" * 16):
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad!r}"):
                wifi_scan_mod.validate_iface(bad)
        self.assertEqual(wifi_scan_mod.validate_iface("wlan0"), "wlan0")

    def test_sqlite_wal_mtime_prevents_false_staleness(self) -> None:
        # BUG049: sibling <db>-wal mtime keeps WAL-mode sessions fresh.
        with tempfile.TemporaryDirectory() as td:
            log_dir = pathlib.Path(td)
            db = log_dir / "session.kismet"
            conn = sqlite3.connect(str(db))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE devices (devmac TEXT, phyname TEXT, type TEXT, strongest_signal INT, last_time INT, device BLOB)")
            conn.execute("INSERT INTO devices VALUES ('AA:BB:CC:DD:EE:FF', 'IEEE802.11', 'AP', -50, 1000, '{}')")
            conn.commit()
            conn.close()

            now = time.time()
            old_ts = now - 600.0
            os.utime(db, (old_ts, old_ts))
            wal = pathlib.Path(f"{db}-wal")
            wal.write_bytes(b"active-wal")
            os.utime(wal, (now - 5.0, now - 5.0))

            snap = comp_mod.poll_kismet_sqlite(log_dir=log_dir, stale_after_s=120.0, now=now)
            assert snap is not None
            self.assertTrue(snap.online)
            self.assertFalse(snap.stale)
            self.assertGreaterEqual(snap.updated_at, now - 10.0)

    def test_rgb_led_and_button_listener_synchronization_and_tui_honesty(self) -> None:
        # BUG050: RgbLedController serializes set_color() and toggle_quiet() so quiet stays off.
        with tempfile.TemporaryDirectory() as td:
            leds = pathlib.Path(td) / "leds"
            rgb_dir = leds / "rgb:status"
            rgb_dir.mkdir(parents=True)
            (rgb_dir / "multi_index").write_text("red green blue\n", encoding="utf-8")

            entered_set = threading.Event()
            release_set = threading.Event()
            calls: list[list[str]] = []

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                if cmd[2] == "set":
                    entered_set.set()
                    release_set.wait(timeout=2.0)
                res = mock.Mock()
                res.returncode = 0
                return res

            led = comp_mod.RgbLedController(enabled=True, leds_sysfs=leds, flashlight_bin="/usr/bin/flashlight")
            with mock.patch.object(comp_mod.subprocess, "run", side_effect=fake_run):
                t_set = threading.Thread(target=led.set_color, args=(10, 20, 30, 40))
                t_set.start()
                self.assertTrue(entered_set.wait(timeout=2.0))
                t_quiet = threading.Thread(target=led.toggle_quiet)
                t_quiet.start()
                time.sleep(0.05)
                release_set.set()
                t_set.join(timeout=2.0)
                t_quiet.join(timeout=2.0)

            self.assertTrue(led.quiet)
            self.assertIsNone(led._last_cmd)
            self.assertEqual([c[2] for c in calls], ["set", "off"])

        # BUG051: ButtonListener calls wait() after kill() on timeout and safely locks _proc.
        fake_proc = mock.Mock()
        fake_proc.stdout = io.StringIO("")
        fake_proc.poll.return_value = None
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="hw-buttons", timeout=2.0), 0]
        listener = comp_mod.ButtonListener(lambda _ev: None, enabled=True, hw_buttons_bin="/usr/bin/hw-buttons")

        def stop_on_popen(*_a, **_kw):
            listener._stop.set()
            return fake_proc

        with mock.patch.object(comp_mod.subprocess, "Popen", side_effect=stop_on_popen):
            listener._run()
        fake_proc.kill.assert_called_once()
        self.assertEqual(fake_proc.wait.call_count, 2)
        self.assertTrue(fake_proc.stdout.closed)

        # BUG052: TUI frame no longer advertises dead [l]ed toggle.
        tui = comp_mod.format_tui_frame(
            comp_mod.KismetSnapshot(online=True, source_backend="sqlite"),
            comp_mod.DeviceTelemetry(codename="pdx223"),
            comp_mod.PetMood("LISTENING", "(O_O)", "Listening...", (0, 0, 0), 10),
        )
        self.assertNotIn("[l]ed", tui)
        self.assertNotIn("LED:", tui)

    def test_load_api_key_nonblock_fifo_and_non_posix_termios_guard(self) -> None:
        # BUG280: FIFO at api_key_file returns None immediately without hanging.
        if os.name == "posix":
            with tempfile.TemporaryDirectory() as td:
                fifo = pathlib.Path(td) / "api.key"
                os.mkfifo(fifo, 0o600)
                t0 = time.monotonic()
                self.assertIsNone(comp_mod.load_api_key(None, fifo))
                self.assertLess(time.monotonic() - t0, 1.0)

        # BUG054: termios/tty imports are inside the non-POSIX ImportError guard.
        src = (REPO_ROOT / "examples" / "kismet" / "kismet-hw-companion.py").read_text(encoding="utf-8")
        try_idx = src.index("try:\n    import fcntl")
        self.assertNotIn("\nimport termios\n", src[:try_idx])
        self.assertNotIn("\nimport tty\n", src[:try_idx])

    def test_validate_extra_override_precedence_and_hostapd_passphrase(self) -> None:
        # BUG056: extra_texts must apply AFTER kismet.conf's own opt_override layers.
        with tempfile.TemporaryDirectory() as td:
            conf_dir = pathlib.Path(td)
            (conf_dir / "kismet_site.conf").write_text(
                "httpd_bind_address=127.0.0.1\nkis_log_packets=false\ndot11_keep_eapol=false\n",
                encoding="utf-8",
            )
            kismet_conf = "opt_override=%E/kismet_site.conf\n"
            res = cfg_mod.validate_site_conf_text(
                kismet_conf,
                extra_texts=[("extra.conf", "httpd_bind_address=0.0.0.0\nkis_log_packets=true\n")],
                conf_dir=conf_dir,
                main_label="kismet.conf",
                strict_passive=True,
            )
            self.assertEqual(res["effective"]["bind_address"], "0.0.0.0")
            self.assertFalse(res["valid"])
            self.assertTrue(any("kis_log_packets=true" in e for e in res["errors"]))

        # BUG057: render_hostapd_conf rejects non-ASCII and preserves edge spaces unstripped.
        with self.assertRaises(ValueError):
            cfg_mod.render_hostapd_conf(ssid="ok", passphrase="é" * 40)
        with self.assertRaises(ValueError):
            cfg_mod.render_hostapd_conf(ssid="ok", passphrase="pass\tword123")
        spaced = " pass1234 "
        hostapd = cfg_mod.render_hostapd_conf(ssid="ok", passphrase=spaced)
        self.assertIn(f"wpa_passphrase={spaced}\n", hostapd)

    def test_mint_token_reuse_valid_fails_closed_on_symlink_and_permission_error(self) -> None:
        # BUG058: --reuse-valid must NOT swallow ELOOP or PermissionError.
        if os.name != "posix":
            return
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            httpd_conf = base / "httpd.conf"
            httpd_conf.write_text("httpd_username=kismet\nhttpd_password=secret\n", encoding="utf-8")
            target = base / "real.key"
            target.write_text("tok123\n", encoding="utf-8")
            sym = base / "token.key"
            sym.symlink_to(target)
            with mock.patch.object(cfg_mod, "mint_kismet_api_token") as mock_mint:
                rc = cfg_mod.main(
                    [
                        "mint-token",
                        "--httpd-conf",
                        str(httpd_conf),
                        "--token-out",
                        str(sym),
                        "--reuse-valid",
                    ]
                )
            self.assertEqual(rc, 1)
            mock_mint.assert_not_called()

    def test_peer_pid_retry_and_check_token_permission_error_propagation(self) -> None:
        # BUG059: verify_connected_peer_pid retries across non-zero inode before fd_install completes.
        with tempfile.TemporaryDirectory() as td:
            proc_root = pathlib.Path(td)
            (proc_root / "net").mkdir()
            pid_dir = proc_root / "4242" / "fd"
            pid_dir.mkdir(parents=True)
            l_hex = f"{cfg_mod._encode_proc_ipv4('127.0.0.1')}:{2501:04X}"
            r_hex = f"{cfg_mod._encode_proc_ipv4('127.0.0.1')}:{54321:04X}"
            (proc_root / "net" / "tcp").write_text(
                f"  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                f"   0: {l_hex} {r_hex} 01 00000000:00000000 00:00000000 00000000     0        0 99999\n",
                encoding="utf-8",
            )
            fake_sock = mock.Mock()
            fake_sock.family = socket.AF_INET
            fake_sock.getsockname.return_value = ("127.0.0.1", 54321)
            fake_sock.getpeername.return_value = ("127.0.0.1", 2501)

            calls = [0]

            def delayed_inodes(_pid: int, **_kw):
                calls[0] += 1
                return {"99999"} if calls[0] >= 3 else set()

            with mock.patch.object(cfg_mod, "_pid_socket_inodes", side_effect=delayed_inodes):
                self.assertTrue(
                    cfg_mod.verify_connected_peer_pid(fake_sock, 4242, proc_root=proc_root, wait_s=0.3)
                )
            self.assertGreaterEqual(calls[0], 3)

        # BUG060: check_kismet_api_token propagates peer-PID PermissionError.
        with mock.patch.object(cfg_mod, "_local_http_request", side_effect=PermissionError("wrong peer")):
            with self.assertRaises(PermissionError):
                cfg_mod.check_kismet_api_token(api_token="tok", role="scanreport", expected_pid=1234)
            with self.assertRaises(PermissionError):
                cfg_mod.check_kismet_api_token(api_token="tok", role="any", expected_pid=1234)

    def test_gnss_discovery_numeric_sort_of_node_label_and_slsi_rango(self) -> None:
        # BUG288: numeric remoteproc sort, device/of_node/label, and Samsung SLSI detection.
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            rp10 = sysfs / "class" / "remoteproc" / "remoteproc10"
            rp2 = sysfs / "class" / "remoteproc" / "remoteproc2"
            (rp10 / "device" / "of_node").mkdir(parents=True)
            (rp2 / "device" / "of_node").mkdir(parents=True)
            (rp10 / "name").write_text("mpss-late\n", encoding="utf-8")
            (rp2 / "name").write_text("other\n", encoding="utf-8")
            (rp2 / "device" / "of_node" / "label").write_text("modem-subsystem\n", encoding="utf-8")
            found = cfg_mod._find_qcom_mpss_remoteproc(sysfs)
            self.assertEqual(found, rp2)

            # SLSI GNSS detection on Tensor G5 rango when CPIF modem is ONLINE
            (root / "dev").mkdir()
            (root / "dev" / "gnss_ipc").write_bytes(b"")
            (root / "vendor" / "bin" / "hw").mkdir(parents=True)
            (root / "vendor" / "bin" / "hw" / "gnssd").write_bytes(b"")
            (root / "vendor" / "etc" / "gnss").mkdir(parents=True)
            (root / "vendor" / "etc" / "gnss" / "gps.cfg").write_text("CHIP=K042\n", encoding="utf-8")
            cpif = sysfs / "devices" / "platform" / "cpif"
            cpif.mkdir(parents=True)
            (cpif / "modem_state").write_text("OFFLINE\n", encoding="utf-8")
            self.assertEqual(
                cfg_mod.detect_onboard_gnss(
                    gnss_tty=root / "dev" / "missing",
                    sysfs_root=sysfs,
                    root=root,
                    gnss_ctl_bin="/usr/local/bin/gnss-ctl",
                ),
                (False, None),
            )
            (cpif / "modem_state").write_text("ONLINE\n", encoding="utf-8")
            self.assertEqual(
                cfg_mod.detect_onboard_gnss(
                    gnss_tty=root / "dev" / "missing",
                    sysfs_root=sysfs,
                    root=root,
                    gnss_ctl_bin="/usr/local/bin/gnss-ctl",
                ),
                (True, "slsi-gnssif"),
            )

    def test_wifi_scan_bridge_select_error_http_exception_ip_up_and_daemon_cleanup(self) -> None:
        # BUG063: persistent select() OSError breaks cleanly instead of spinning until timeout.
        t0 = time.monotonic()
        with mock.patch.object(wifi_scan_mod.select, "select", side_effect=OSError("bad fd")):
            rc, _out, _err = wifi_scan_mod._run_cmd_interruptible(
                [sys.executable, "-c", "pass"], timeout=10.0
            )
        self.assertEqual(rc, 0)
        self.assertLess(time.monotonic() - t0, 2.0)

        # BUG064: submit_scan_reports catches http.client.HTTPException.
        with mock.patch.object(
            wifi_scan_mod._NO_REDIRECT_OPENER,
            "open",
            side_effect=http.client.BadStatusLine("truncated"),
        ):
            ok, detail = wifi_scan_mod.submit_scan_reports(
                [{"bssid": "aa:bb:cc:dd:ee:ff", "timestamp": 1}],
                source_uuid="12345678-1234-5678-1234-567812345678",
                api_token="tok",
            )
        self.assertFalse(ok)
        self.assertIn("truncated", detail)

        # BUG067: run_iw_scan tolerates TimeoutExpired from optional `ip link set up`.
        calls: list[list[str]] = []

        def fake_run(cmd, **_kw):
            calls.append(list(cmd))
            if cmd[0] == "/sbin/ip":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=5.0)
            return 0, "BSS aa:bb:cc:dd:ee:ff(on wlan0)\n\tfreq: 2412.0\n", ""

        with mock.patch.object(wifi_scan_mod, "_run_cmd_interruptible", side_effect=fake_run):
            out, is_dump = wifi_scan_mod.run_iw_scan("wlan0", iw_bin="/sbin/iw", ip_bin="/sbin/ip")
        self.assertFalse(is_dump)
        self.assertIn("BSS aa:bb:cc:dd:ee:ff", out)
        self.assertEqual(len(calls), 2)

        # BUG047 / BUG065: failed setup inside run_bridge / run_daemon restores signal handlers.
        orig_int = signal.getsignal(signal.SIGINT)
        orig_term = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(gnss_mod.NmeaTcpBroadcaster, "start", side_effect=OSError("EADDRINUSE")):
            with self.assertRaises(OSError):
                gnss_mod.run_bridge(host="127.0.0.1", port=0, gnss_ctl_bin="/bin/true", install_signals=True)
        self.assertIs(signal.getsignal(signal.SIGINT), orig_int)
        self.assertIs(signal.getsignal(signal.SIGTERM), orig_term)

        with mock.patch.object(
            wifi_scan_mod.signal,
            "signal",
            side_effect=[orig_int, ValueError("off main thread"), orig_int],
        ) as mock_sig:
            with self.assertRaises(ValueError):
                wifi_scan_mod.run_daemon(iface="wlan0", install_signals=True)
        # Verify SIGINT was restored even though SIGTERM registration failed.
        self.assertEqual(mock_sig.call_args_list[-1], mock.call(signal.SIGINT, orig_int))

    def test_setup_sh_early_stdin_passphrase_ipv6_banner_and_ap_hotspot_safety(self) -> None:
        if os.name != "posix":
            return
        setup_text = SETUP_SH.read_text(encoding="utf-8")
        # BUG055: --ap-passphrase-file - reads stdin and detaches FD 0 BEFORE apt-get / su.
        read_idx = setup_text.index('if [[ "${AP_PASSPHRASE_FILE}" == "-" ]]; then')
        self.assertLess(read_idx, setup_text.index('apt-get "${APT_OPTS[@]}"'))
        self.assertLess(read_idx, setup_text.index('su -s /bin/sh "${KISMET_USER}"'))
        self.assertIn("exec </dev/null", setup_text[read_idx : read_idx + 250])

        # BUG061: IPv6 loopback summary banner uses ${EFF_KISMET_URL} and ${EFF_LOCAL_HOST}.
        banner_start = setup_text.index('=== Done! Kismet RF Observer & WIDS is running ===')
        banner = setup_text[banner_start:]
        self.assertNotIn("http://127.0.0.1:${EFF_PORT}", banner)
        self.assertNotIn("${EFF_PORT}:127.0.0.1:${EFF_PORT}", banner)
        self.assertIn("${EFF_KISMET_URL}", banner)
        self.assertIn("${EFF_LOCAL_HOST}", banner)

        # BUG045: stop_hotspot on an unmanaged iface ('lo') must NOT touch dnsmasq.pid.
        ap_text = AP_HOTSPOT_SH.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            run_dir = pathlib.Path(td) / "run"
            run_dir.mkdir()
            dnsmasq_pid = run_dir / "dnsmasq.pid"
            dnsmasq_pid.write_text("999999\n", encoding="utf-8")
            (run_dir / "ap.iface").write_text("iface=ap0\nmac=02:11:22:33:44:55\n", encoding="utf-8")
            harness = pathlib.Path(td) / "ap.sh"
            harness.write_text(ap_text.replace('RUN_DIR="/run/headless-kismet"', f'RUN_DIR="{run_dir}"'), encoding="utf-8")
            os.chmod(harness, 0o755)
            r = subprocess.run(["bash", str(harness), "stop", "lo"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("refusing to delete unmanaged interface 'lo'", r.stderr)
            self.assertTrue(dnsmasq_pid.exists(), "stop lo deleted active ap0 dnsmasq.pid!")

            # BUG046: early SIGTERM during ap-hotspot.sh start before hostapd launch exits cleanly.
            self.assertIn('elif [[ "${HOSTAPD_LAUNCHING}" != "1" ]]; then\n        exit 0', ap_text)
            self.assertIn('[[ "${STOP_REQUESTED}" == "1" ]] && exit 0', ap_text)


if __name__ == "__main__":
    unittest.main()
