#!/usr/bin/env python3
"""Unit tests for bt-ctl, nfc-ctl, and uwb-ctl (cross-platform)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import struct
import unittest


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "bt-ctl"
NFC_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "nfc-ctl"
UWB_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "uwb-ctl"


def _load(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bt_mod = _load("headless_bt", BT_PATH)
nfc_mod = _load("headless_nfc", NFC_PATH)
uwb_mod = _load("headless_uwb", UWB_PATH)


class TestHeadlessBluetooth(unittest.TestCase):
    def test_bd_addr_derivation_and_parsing(self) -> None:
        raw = bt_mod.derive_bd_addr("0123456789abcdef0123456789abcdef")
        self.assertEqual(len(raw), 6)
        self.assertEqual(raw[0] & 0x03, 0x02)  # locally administered unicast
        s = bt_mod.format_bd_addr(raw)
        self.assertEqual(bt_mod.parse_bd_addr(s), raw)
        for bad in ("", "00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF", "11:22:33"):
            with self.assertRaises(ValueError):
                bt_mod.parse_bd_addr(bad)

    def test_hcd_iteration_and_ble_adv_parsing(self) -> None:
        hcd = struct.pack("<HB", 0xFC4C, 4) + b"\x01\x02\x03\x04" + struct.pack("<HB", 0xFC4E, 4) + b"\xff\xff\xff\xff"
        cmds = list(bt_mod.iter_hcd_commands(hcd))
        self.assertEqual(cmds, [(0xFC4C, b"\x01\x02\x03\x04"), (0xFC4E, b"\xff\xff\xff\xff")])
        with self.assertRaises(ValueError):
            list(bt_mod.iter_hcd_commands(hcd + b"\x00"))

        # Build an HCI LE Advertising Report with Complete Local Name "PixelTest" + Apple mfg data
        ad = bytes([2, 0x01, 0x06, 10, 0x09]) + b"PixelTest" + bytes([5, 0xFF, 0x4C, 0x00, 0x10, 0x05])
        # addr LSB-first for AA:BB:CC:DD:EE:FF
        body = bytes([0x02, 0x01, 0x00, 0x01, 0xFF, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA, len(ad)]) + ad + struct.pack("b", -62)
        ev = bytes([0x04, 0x3E, len(body)]) + body
        reps = bt_mod.parse_le_adv_report(ev)
        self.assertEqual(len(reps), 1)
        self.assertEqual(reps[0]["address"], "AA:BB:CC:DD:EE:FF")
        self.assertEqual(reps[0]["addr_type"], "random")
        self.assertEqual(reps[0]["rssi_dbm"], -62)
        self.assertEqual(reps[0]["name"], "PixelTest")
        self.assertEqual(reps[0]["company_id"], "0x004C")


class TestHeadlessNfc(unittest.TestCase):
    def test_parse_st21nfc_reset_init_and_nfca_tag(self) -> None:
        rst_ntf = bytes.fromhex("60001f020120021a050303139677010700004464d60000b30d0000000152e93e9302")
        r = nfc_mod.parse_core_reset_ntf(rst_ntf)
        self.assertEqual(r["nci_version"], "2.0")
        self.assertEqual(r["manufacturer"], "STMicroelectronics")

        init_rsp = bytes.fromhex("400118001a7e0600010004ffff000c010501000200030000009000")
        i = nfc_mod.parse_core_init_rsp(init_rsp)
        self.assertEqual(i["status"], "ok")
        self.assertEqual(i["num_rf_interfaces"], 5)

        # Synthetic NFC-A T2T tag activation (ATQA=0044, 7-byte UID, SAK=0x00)
        tech_params = bytes([0x00, 0x44, 7, 0x04, 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 1, 0x00])
        body = bytes([1, 1, 2, 0, 0, 0, len(tech_params)]) + tech_params
        pkt = bytes([0x61, 0x05, len(body)]) + body
        tag = nfc_mod.parse_rf_intf_activated_ntf(pkt)
        self.assertEqual(tag["technology"], "NFC-A (ISO 14443-A)")
        self.assertEqual(tag["protocol"], "T2T (MIFARE/NTAG)")
        self.assertEqual(tag["uid"], "04:11:22:33:44:55:66")
        self.assertEqual(tag["atqa"], "0044")
        self.assertEqual(tag["sak"], "0x00")


class TestHeadlessUwb(unittest.TestCase):
    def test_calibration_and_hex_u16_parsing(self) -> None:
        txt = "# comment\nant0.ch9.prf64.ant_delay=16440\nant0.selector_gpio=7\n"
        parsed = uwb_mod.parse_uwb_calibration(txt)
        self.assertEqual(parsed["ant0.ch9.prf64.ant_delay"], "16440")
        self.assertEqual(parsed["ant0.selector_gpio"], "7")
        self.assertEqual(uwb_mod.parse_hex_u16("0xBEEF", "pan"), 0xBEEF)
        with self.assertRaises(ValueError):
            uwb_mod.parse_hex_u16("0x10000", "pan")


if __name__ == "__main__":
    unittest.main()
