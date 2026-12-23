#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/mark-boot-ok."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import struct
import subprocess
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "mark-boot-ok"

if os.name == "posix":
    _loader = importlib.machinery.SourceFileLoader("headless_mark_boot_ok", str(SCRIPT_PATH))
    _spec = importlib.util.spec_from_file_location("headless_mark_boot_ok", SCRIPT_PATH, loader=_loader)
    assert _spec and _spec.loader
    hmb = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(hmb)
else:
    hmb = None


def make_devinfo(
    magic: int = 0x49564544,
    major: int = 3,
    minor: int = 15,
    slot0: tuple[int, int] = (3, 0),
    slot1: tuple[int, int] = (2, 1 << 2),
) -> bytes:
    buf = bytearray(128)
    struct.pack_into("<IHH", buf, 0, magic, major, minor)
    buf[48], buf[49] = slot0
    buf[52], buf[53] = slot1
    return bytes(buf)


# Realistic Debian 13 iproute2 `ip -j` fixtures (including trailing empty {} entry in addr_info).
ADDR_DOCKER_AND_TENTATIVE = [
    {
        "ifindex": 49,
        "ifname": "docker0",
        "flags": ["NO-CARRIER", "BROADCAST", "MULTICAST", "UP"],
        "operstate": "DOWN",
        "addr_info": [{"family": "inet", "local": "172.17.0.1", "prefixlen": 16, "scope": "global"}],
    },
    {
        "ifindex": 50,
        "ifname": "wg0",
        "flags": ["POINTOPOINT", "NOARP", "UP", "LOWER_UP"],
        "operstate": "UNKNOWN",
        "addr_info": [{"family": "inet", "local": "10.99.0.2", "prefixlen": 32, "scope": "global"}],
    },
    {
        "ifindex": 46,
        "ifname": "wlan0",
        "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
        "operstate": "UP",
        "addr_info": [
            {"family": "inet6", "local": "2001:db8::1", "prefixlen": 64, "scope": "global", "tentative": True},
            {"family": "inet6", "local": "2001:db8::2", "prefixlen": 64, "scope": "global", "dadfailed": True},
            {},
        ],
    },
]

ADDR_WLAN0_READY = [
    ADDR_DOCKER_AND_TENTATIVE[0],
    {
        "ifindex": 46,
        "ifname": "wlan0",
        "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
        "operstate": "UP",
        "addr_info": [
            {"family": "inet", "local": "192.0.2.74", "prefixlen": 24, "scope": "global", "dynamic": True},
            {"family": "inet6", "local": "2001:db8:1234:5678::42", "prefixlen": 64, "scope": "global"},
            {},
        ],
    },
]

ADDR_USER_BRIDGE_READY = [
    {
        "ifindex": 12,
        "ifname": "br-lan",
        "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
        "operstate": "UP",
        "addr_info": [{"family": "inet", "local": "192.168.10.5", "prefixlen": 24, "scope": "global"}],
    },
]


@unittest.skipIf(os.name != "posix", "mark-boot-ok requires POSIX fcntl")
class TestHeadlessMarkBootOk(unittest.TestCase):
    def test_slot_suffix_requires_exact_match_and_agreement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cmd = pathlib.Path(td) / "cmdline"
            bc = pathlib.Path(td) / "bootconfig"

            cmd.write_text("console=tty0 androidboot.slot_suffix=_b quiet\n", encoding="utf-8")
            bc.write_text('androidboot.slot_suffix = "_b"\n', encoding="utf-8")
            self.assertEqual(hmb.read_slot_suffix((str(cmd), str(bc))), "_b")

            # Reject malformed value like _bad
            cmd.write_text("androidboot.slot_suffix=_bad\n", encoding="utf-8")
            bc.write_text("", encoding="utf-8")
            self.assertIsNone(hmb.read_slot_suffix((str(cmd), str(bc))))

            # Reject disagreement between cmdline and bootconfig
            cmd.write_text("androidboot.slot_suffix=_a\n", encoding="utf-8")
            bc.write_text('androidboot.slot_suffix = "_b"\n', encoding="utf-8")
            self.assertIsNone(hmb.read_slot_suffix((str(cmd), str(bc))))

    def test_bootloader_version_and_allowlist_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cmd = pathlib.Path(td) / "cmdline"
            bc = pathlib.Path(td) / "bootconfig"
            cmd.write_text("quiet\n", encoding="utf-8")
            bc.write_text('androidboot.bootloader = "slider-17.0-15681480"\n', encoding="utf-8")
            self.assertEqual(hmb.read_bootloader_version((str(cmd), str(bc))), "slider-17.0-15681480")

            # Conflict between cmdline and bootconfig returns None
            cmd.write_text("androidboot.bootloader=slider-1.2-9883526\n", encoding="utf-8")
            self.assertIsNone(hmb.read_bootloader_version((str(cmd), str(bc))))

        ok, _ = hmb.check_bootloader_allowlist("slider-17.0-15681480", "slider-17.0-15681480")
        self.assertTrue(ok)
        ok, _ = hmb.check_bootloader_allowlist("slider-17.0-15681480", "slider-18.0-99999999")
        self.assertFalse(ok)
        ok, _ = hmb.check_bootloader_allowlist("", "slider-17.0-15681480")
        self.assertFalse(ok)
        ok, _ = hmb.check_bootloader_allowlist("slider-17.0-15681480", None)
        self.assertFalse(ok)
        ok, _ = hmb.check_bootloader_allowlist("", None, allow_unverified=True)
        self.assertTrue(ok)

    def test_validate_devinfo_bytes_guards(self) -> None:
        ok, detail = hmb.validate_devinfo_bytes(make_devinfo(), slot=1)
        self.assertTrue(ok)
        self.assertEqual(detail, "v3.15")

        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(), slot=0)
        self.assertFalse(ok)
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(slot0=(3, 1 << 2), slot1=(2, 1 << 2)), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(slot1=(2, (1 << 2) | (1 << 0))), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(major=4, minor=0), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(major=3, minor=2), slot=1)
        self.assertFalse(ok)
        ok, _ = hmb.validate_devinfo_bytes(make_devinfo(magic=0x12345678), slot=1)
        self.assertFalse(ok)

        # Pixel 10 Pro Fold (rango / Tensor G5) 8 KiB devinfo v3.19 with trailing DIFR/DIUS TLV records.
        # Matches live hardware header layout: slot 0 = (3, 0x00), slot 1 = (2, 0x0c = active|fastboot_ok).
        rango_hdr = make_devinfo(major=3, minor=19, slot0=(3, 0x00), slot1=(2, 0x0C))
        rango_tail = b"DIFR" + b"\xAB" * (8192 - 128 - 4)
        ok, detail = hmb.validate_devinfo_bytes(rango_hdr + rango_tail, slot=1)
        self.assertTrue(ok)
        self.assertEqual(detail, "v3.19")
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "devinfo.img"
            p.write_bytes(rango_hdr + rango_tail)
            fd = os.open(str(p), os.O_RDWR)
            try:
                self.assertEqual(hmb._bc.mark_devinfo_fd(fd, slot=1, inspect_only=False, label=str(p)), 0)
                # Idempotent re-run must leave buffer byte-identical and return 0.
                self.assertEqual(hmb._bc.mark_devinfo_fd(fd, slot=1, inspect_only=False, label=str(p)), 0)
                inspected = hmb._bc.inspect_devinfo_fd(fd, label=str(p))
            finally:
                os.close(fd)
            after = p.read_bytes()
            self.assertEqual(len(after), 8192)
            # Only byte 0x35 (slot 1 flags) mutates from 0x0c -> 0x0e (DEVINFO_FLAG_SUCCESSFUL).
            self.assertEqual(after[:53], rango_hdr[:53])
            self.assertEqual(after[53], 0x0E)
            self.assertEqual(after[54:128], rango_hdr[54:128])
            self.assertEqual(after[128:], rango_tail)
            self.assertTrue(inspected["valid"])
            self.assertEqual(inspected["active_slot"], 1)
            self.assertTrue(inspected["slots"]["b"]["successful"])
            self.assertTrue(inspected["slots"]["b"]["fastboot_ok"])
            self.assertFalse(inspected["slots"]["a"]["successful"])

        # Bootloader allowlist check for Tensor G5 rango bootloader version string.
        ok, _ = hmb.check_bootloader_allowlist("deepspace-17.4-16433848", "deepspace-17.4-16433848")
        self.assertTrue(ok)
        ok, _ = hmb.check_bootloader_allowlist("deepspace-17.4-16433848", "deepspace-18.0-99999999")
        self.assertFalse(ok)

        # BOOTCTRL_ALLOW_SLOT_SWITCH=0 keeps cross-slot OTA switching disabled while allowing mark-boot-ok.
        self.assertTrue(hmb._bc.slot_switch_allowed("1"))
        self.assertTrue(hmb._bc.slot_switch_allowed(""))
        self.assertFalse(hmb._bc.slot_switch_allowed("0"))
        self.assertFalse(hmb._bc.slot_switch_allowed("bogus"))
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "devinfo.img"
            p.write_bytes(rango_hdr + rango_tail)
            ok_sw, msg_sw = hmb._bc.set_active_slot(
                0,
                backend="devinfo",
                allow_bootloaders="deepspace-17.4-16433848",
                allow_slot_switch="0",
                bootloader="deepspace-17.4-16433848",
                current_slot=1,
                device_path=p,
                require_blkdev=False,
            )
            self.assertFalse(ok_sw)
            self.assertIn("BOOTCTRL_ALLOW_SLOT_SWITCH", msg_sw)
            # devinfo bytes must remain completely untouched
            self.assertEqual(p.read_bytes(), rango_hdr + rango_tail)

        # Confirm rango device.env gates OTA slot switching while enabling devinfo mark-boot-ok
        rango_env = (REPO_ROOT / "devices" / "rango" / "device.env").read_text(encoding="utf-8")
        self.assertIn('BOOTCTRL_BACKEND="devinfo"', rango_env)
        self.assertIn('BOOTCTRL_ALLOW_SLOT_SWITCH="0"', rango_env)

    def test_check_network_ready_default_route_and_virtual_filtering(self) -> None:
        def make_runner(ssh_rc: int, r4: list, r6: list, addr_list: list, addr_rc: int = 0):
            def fake_run(cmd, **kwargs):
                if cmd[0] == "systemctl":
                    return subprocess.CompletedProcess(cmd, ssh_rc)
                if cmd[:3] == ["ip", "-4", "-j"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(r4), stderr="")
                if cmd[:3] == ["ip", "-6", "-j"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(r6), stderr="")
                return subprocess.CompletedProcess(cmd, addr_rc, stdout=json.dumps(addr_list), stderr="")
            return fake_run

        # ssh.service inactive -> not ready
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(3, [{"dev": "wlan0"}], [], ADDR_WLAN0_READY)):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertFalse(ready)
            self.assertIn("ssh.service", reason)

        # ip addr non-zero -> not ready
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(0, [], [], [], addr_rc=1)):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertFalse(ready)
            self.assertIn("ip addr probe failed", reason)

        # docker0 (NO-CARRIER), wg0 (virtual, no default route), tentative/dadfailed IPv6 -> not ready
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(0, [], [], ADDR_DOCKER_AND_TENTATIVE)):
            ready, _ = hmb.check_network_and_ssh_ready()
            self.assertFalse(ready)

        # wlan0 owning default route with LOWER_UP + usable global IP -> ready
        with mock.patch.object(
            hmb.subprocess,
            "run",
            side_effect=make_runner(0, [{"dst": "default", "dev": "wlan0"}], [], ADDR_WLAN0_READY),
        ):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertTrue(ready)
            self.assertIn("wlan0", reason)

        # User bridge `br-lan` (not 12-hex Docker bridge) accepted both with default route and in routerless fallback
        with mock.patch.object(hmb.subprocess, "run", side_effect=make_runner(0, [], [], ADDR_USER_BRIDGE_READY)):
            ready, reason = hmb.check_network_and_ssh_ready()
            self.assertTrue(ready)
            self.assertIn("br-lan", reason)

    def test_wait_for_network_ready_retries_and_deadline_expiry(self) -> None:
        attempts = [(False, "no IP yet"), (False, "still waiting"), (True, "1 global address(es) active")]
        with (
            mock.patch.object(hmb, "check_network_and_ssh_ready", side_effect=attempts),
            mock.patch.object(hmb.time, "sleep") as mock_sleep,
        ):
            ready, _ = hmb.wait_for_network_and_ssh_ready(10)
            self.assertTrue(ready)
            self.assertEqual(mock_sleep.call_count, 2)

        # Non-zero wait_seconds expires past deadline cleanly
        clock = iter([100.0, 101.0, 102.0, 106.0])
        with (
            mock.patch.object(hmb.time, "monotonic", side_effect=lambda: next(clock)),
            mock.patch.object(hmb, "check_network_and_ssh_ready", return_value=(False, "offline")),
            mock.patch.object(hmb.time, "sleep") as mock_sleep,
        ):
            ready, reason = hmb.wait_for_network_and_ssh_ready(5)
            self.assertFalse(ready)
            self.assertEqual(reason, "offline")
            self.assertEqual(mock_sleep.call_count, 2)

    def test_main_exit_codes_and_wait_skip_modes(self) -> None:
        base_cfg = {
            "BOOTCTRL_BACKEND": "devinfo",
            "BOOT_DEVICE": "14700000.ufs",
            "BOOTCTRL_ALLOW_BOOTLOADERS": "slider-17.0-15681480",
        }
        # Deferred offline returns EXIT_DEFERRED (75)
        with (
            mock.patch.object(hmb, "read_config", return_value=base_cfg),
            mock.patch.object(hmb, "read_slot_suffix", return_value="_b"),
            mock.patch.object(hmb, "read_bootloader_version", return_value="slider-17.0-15681480"),
            mock.patch.object(hmb, "wait_for_network_and_ssh_ready", return_value=(False, "offline")),
        ):
            self.assertEqual(hmb.main(["--wait-seconds", "1"]), hmb.EXIT_DEFERRED)

        # Unverified bootloader returns permanent error (1) without waiting for network
        with (
            mock.patch.object(hmb, "read_config", return_value=base_cfg),
            mock.patch.object(hmb, "read_slot_suffix", return_value="_b"),
            mock.patch.object(hmb, "read_bootloader_version", return_value="slider-99.0-unverified"),
            mock.patch.object(hmb, "wait_for_network_and_ssh_ready") as mock_wait,
        ):
            self.assertEqual(hmb.main([]), 1)
            mock_wait.assert_not_called()

        # --inspect, --force-offline, and backend=none all skip wait_for_network_and_ssh_ready
        for argv, backend in (
            (["--inspect"], "devinfo"),
            (["--force-offline"], "devinfo"),
            ([], "none"),
        ):
            cfg = dict(base_cfg, BOOTCTRL_BACKEND=backend)
            with (
                mock.patch.object(hmb, "read_config", return_value=cfg),
                mock.patch.object(hmb, "read_slot_suffix", return_value="_b"),
                mock.patch.object(hmb, "read_bootloader_version", return_value="slider-17.0-15681480"),
                mock.patch.object(hmb, "wait_for_network_and_ssh_ready") as mock_wait,
                mock.patch.object(hmb, "mark_devinfo", return_value=0),
            ):
                self.assertEqual(hmb.main(argv), 0)
                mock_wait.assert_not_called()


if __name__ == "__main__":
    unittest.main()
