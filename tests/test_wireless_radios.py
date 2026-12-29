#!/usr/bin/env python3
"""Unit tests for bt-ctl, nfc-ctl, and uwb-ctl (cross-platform)."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import struct
import tempfile
import unittest
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "bt-ctl"
BT_SERVICE_PATH = REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system" / "bt-init.service"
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

    def test_native_hci_mgmt_parsers_scan_status_and_attach(self) -> None:
        import contextlib
        import io
        import json
        import tempfile
        from unittest import mock

        # Build synthetic MGMT_OP_READ_INFO (0x0004) response body (BD_ADDR 02:11:22:33:44:55 LE)
        bdaddr_le = bytes([0x55, 0x44, 0x33, 0x22, 0x11, 0x02])
        name_bytes = b"pdx223-wcn6855".ljust(249, b"\x00")
        short_bytes = b"pdx223".ljust(11, b"\x00")
        sup_settings = bt_mod.MGMT_SETTING_POWERED | bt_mod.MGMT_SETTING_LE
        cur_settings = 0  # Initially unpowered and LE disabled to verify SET_LE + SET_POWERED
        read_info_body = (
            struct.pack("<6sBHII3s", bdaddr_le, 12, 0x001D, sup_settings, cur_settings, b"\x00\x00\x00")
            + name_bytes
            + short_bytes
        )
        parsed_info = bt_mod.parse_mgmt_read_info(read_info_body)
        self.assertEqual(parsed_info["bd_addr"], "02:11:22:33:44:55")
        self.assertEqual(parsed_info["manufacturer"], "0x001d")
        self.assertEqual(parsed_info["name"], "pdx223-wcn6855")
        self.assertFalse(parsed_info["powered"])
        self.assertFalse(parsed_info["le_enabled"])

        # Build synthetic MGMT_EV_DEVICE_FOUND (0x0012) body
        ad1 = bytes([2, 0x01, 0x06, 10, 0x09]) + b"XperiaTag" + bytes([5, 0xFF, 0x2D, 0x01, 0xAA, 0xBB])
        dev1_body = struct.pack("<6sBbIH", bytes([0x66, 0x55, 0x44, 0x33, 0x22, 0x11]), 2, -54, 0x00000004, len(ad1)) + ad1
        dev1 = bt_mod.parse_mgmt_device_found(dev1_body)
        assert dev1 is not None
        self.assertEqual(dev1["address"], "11:22:33:44:55:66")
        self.assertEqual(dev1["addr_type"], "random")
        self.assertEqual(dev1["rssi_dbm"], -54)
        self.assertEqual(dev1["name"], "XperiaTag")
        self.assertEqual(dev1["company_id"], "0x012D")

        def _mgmt_pkt(ev_or_op: int, idx: int, payload: bytes) -> bytes:
            return struct.pack("<HHH", ev_or_op, idx, len(payload)) + payload

        class FakeMgmtSocket:
            def __init__(self) -> None:
                self.sent_ops: list[tuple[int, int, bytes]] = []
                self.rx_queue: list[bytes] = []

            def settimeout(self, _t: float) -> None:
                pass

            def close(self) -> None:
                pass

            def send(self, data: bytes) -> int:
                op, idx, plen = struct.unpack_from("<HHH", data, 0)
                payload = data[6 : 6 + plen]
                self.sent_ops.append((op, idx, payload))
                if op == bt_mod.MGMT_OP_READ_INFO:
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HB", op, 0) + read_info_body))
                elif op in (bt_mod.MGMT_OP_SET_LE, bt_mod.MGMT_OP_SET_POWERED):
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HBI", op, 0, sup_settings)))
                elif op == bt_mod.MGMT_OP_START_DISCOVERY:
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HBB", op, 0, bt_mod.DISCOV_TYPE_LE)))
                    # Emit two sightings of dev1 and one of dev2
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_DEVICE_FOUND, idx, dev1_body))
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_DEVICE_FOUND, idx, dev1_body))
                    ad2 = bytes([6, 0x09]) + b"Beacon"
                    dev2_body = struct.pack("<6sBbIH", bytes([0x01, 0x02, 0x03, 0x04, 0x05, 0x06]), 1, -78, 0, len(ad2)) + ad2
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_DEVICE_FOUND, idx, dev2_body))
                elif op == bt_mod.MGMT_OP_STOP_DISCOVERY:
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HBB", op, 0, bt_mod.DISCOV_TYPE_LE)))
                return len(data)

            def recv(self, _bufsize: int) -> bytes:
                if self.rx_queue:
                    return self.rx_queue.pop(0)
                raise TimeoutError("no more packets")

        fake_sock = FakeMgmtSocket()
        ctrl, found = bt_mod.scan_native_hci_mgmt(index=0, duration=0.06, sock=fake_sock)
        self.assertEqual(ctrl["backend"], "native-hci")
        self.assertEqual(ctrl["bd_addr"], "02:11:22:33:44:55")
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0]["address"], "11:22:33:44:55:66")
        self.assertEqual(found[0]["seen_count"], 2)
        self.assertEqual(found[1]["address"], "06:05:04:03:02:01")
        self.assertEqual(found[1]["addr_type"], "public")
        ops_and_payloads = [(op, payload) for op, _, payload in fake_sock.sent_ops]
        self.assertEqual(
            ops_and_payloads,
            [
                (bt_mod.MGMT_OP_READ_INFO, b""),
                (bt_mod.MGMT_OP_SET_LE, b"\x01"),
                (bt_mod.MGMT_OP_SET_POWERED, b"\x01"),
                (bt_mod.MGMT_OP_START_DISCOVERY, struct.pack("<B", bt_mod.DISCOV_TYPE_LE)),
                (bt_mod.MGMT_OP_STOP_DISCOVERY, struct.pack("<B", bt_mod.DISCOV_TYPE_LE)),
                (bt_mod.MGMT_OP_SET_POWERED, b"\x00"),
                (bt_mod.MGMT_OP_SET_LE, b"\x00"),
            ],
        )

        # `cmd_status` reports backend="native-hci" and reads BD_ADDR via MGMT when sysfs address file is absent
        with tempfile.TemporaryDirectory() as td:
            fake_bt_sysfs = pathlib.Path(td) / "bluetooth"
            (fake_bt_sysfs / "hci0").mkdir(parents=True)
            missing_uart = str(pathlib.Path(td) / "no-ttySAC16")

            orig_path_cls = bt_mod.pathlib.Path

            def _fake_path(arg):
                if str(arg) == "/sys/class/bluetooth":
                    return fake_bt_sysfs
                return orig_path_cls(arg)

            buf = io.StringIO()
            with (
                mock.patch.object(bt_mod.pathlib, "Path", side_effect=_fake_path),
                mock.patch.object(bt_mod, "find_bt_rfkill", return_value=None),
                mock.patch.object(bt_mod, "read_hci_info_mgmt", return_value={"bd_addr": "02:11:22:33:44:55"}),
            ):
                with contextlib.redirect_stdout(buf):
                    rc_st = bt_mod.main(["--uart", missing_uart, "status", "--json"])
            self.assertEqual(rc_st, 0)
            st = json.loads(buf.getvalue())
            self.assertEqual(st["backend"], "native-hci")
            self.assertEqual(st["hci_devices"], {"hci0": "02:11:22:33:44:55"})

            # `cmd_attach` exits 0 cleanly when native hci0 is already active and BCM4389 UART is absent
            buf_att = io.StringIO()
            with (
                mock.patch.object(bt_mod.os.path, "isdir", side_effect=lambda p: p == "/sys/class/bluetooth/hci0"),
                mock.patch.object(bt_mod.os.path, "exists", return_value=False),
                mock.patch.object(bt_mod, "_read_hci_bdaddr", return_value="02:11:22:33:44:55"),
            ):
                with contextlib.redirect_stdout(buf_att):
                    rc_att = bt_mod.main(["--uart", missing_uart, "attach"])
            self.assertEqual(rc_att, 0)
            self.assertIn("native hci0", buf_att.getvalue())

    def test_native_hci_mgmt_signal_ordering_setting_restore_and_busy_handling(self) -> None:
        import contextlib
        import io
        import signal

        sup_settings = bt_mod.MGMT_SETTING_POWERED | bt_mod.MGMT_SETTING_LE

        def _make_read_info(cur_settings: int) -> bytes:
            bdaddr_le = bytes([0x55, 0x44, 0x33, 0x22, 0x11, 0x02])
            return (
                struct.pack("<6sBHII3s", bdaddr_le, 12, 0x001D, sup_settings, cur_settings, b"\x00\x00\x00")
                + b"pdx223".ljust(249, b"\x00")
                + b"pdx223".ljust(11, b"\x00")
            )

        def _mgmt_pkt(ev_or_op: int, idx: int, payload: bytes) -> bytes:
            return struct.pack("<HHH", ev_or_op, idx, len(payload)) + payload

        tracked_sigs = [s for s in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)) if s is not None]
        orig_handlers = {s: signal.getsignal(s) for s in tracked_sigs}

        class InspectingMgmtSocket:
            def __init__(
                self,
                *,
                cur_settings: int,
                start_status: int = bt_mod.MGMT_STATUS_SUCCESS,
                stop_status: int = bt_mod.MGMT_STATUS_SUCCESS,
            ) -> None:
                self.cur_settings = cur_settings
                self.start_status = start_status
                self.stop_status = stop_status
                self.sent_ops: list[tuple[int, bytes]] = []
                self.handlers_at_send: list[tuple[int, dict[int, object]]] = []
                self.rx_queue: list[bytes] = []

            def settimeout(self, _t: float) -> None:
                pass

            def close(self) -> None:
                pass

            def send(self, data: bytes) -> int:
                op, idx, plen = struct.unpack_from("<HHH", data, 0)
                payload = data[6 : 6 + plen]
                self.sent_ops.append((op, payload))
                self.handlers_at_send.append((op, {s: signal.getsignal(s) for s in tracked_sigs}))
                if op == bt_mod.MGMT_OP_READ_INFO:
                    self.rx_queue.append(
                        _mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HB", op, 0) + _make_read_info(self.cur_settings))
                    )
                elif op in (bt_mod.MGMT_OP_SET_LE, bt_mod.MGMT_OP_SET_POWERED):
                    self.rx_queue.append(_mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HBI", op, 0, sup_settings)))
                elif op == bt_mod.MGMT_OP_START_DISCOVERY:
                    self.rx_queue.append(
                        _mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HBB", op, self.start_status, bt_mod.DISCOV_TYPE_LE))
                    )
                elif op == bt_mod.MGMT_OP_STOP_DISCOVERY:
                    self.rx_queue.append(
                        _mgmt_pkt(bt_mod.MGMT_EV_CMD_COMPLETE, idx, struct.pack("<HBB", op, self.stop_status, bt_mod.DISCOV_TYPE_LE))
                    )
                return len(data)

            def recv(self, _bufsize: int) -> bytes:
                if self.rx_queue:
                    return self.rx_queue.pop(0)
                raise TimeoutError("empty")

        # 1. Adapter already powered & LE enabled -> do NOT send SET_LE or SET_POWERED on entry or exit
        s_pre = InspectingMgmtSocket(cur_settings=sup_settings)
        bt_mod.scan_native_hci_mgmt(index=0, duration=0.05, sock=s_pre)
        self.assertEqual(
            [op for op, _ in s_pre.sent_ops],
            [bt_mod.MGMT_OP_READ_INFO, bt_mod.MGMT_OP_START_DISCOVERY, bt_mod.MGMT_OP_STOP_DISCOVERY],
        )
        # All signal handlers must be installed before START_DISCOVERY and remain installed during STOP_DISCOVERY
        for _op, snap in s_pre.handlers_at_send:
            for sig in tracked_sigs:
                self.assertNotEqual(snap[sig], orig_handlers[sig])
        for sig in tracked_sigs:
            self.assertEqual(signal.getsignal(sig), orig_handlers[sig])

        # 2. START_DISCOVERY returns BUSY on pre-enabled adapter -> raises, does NOT call STOP_DISCOVERY or power off
        s_busy_pre = InspectingMgmtSocket(cur_settings=sup_settings, start_status=bt_mod.MGMT_STATUS_BUSY)
        with self.assertRaisesRegex(RuntimeError, "BUSY"):
            bt_mod.scan_native_hci_mgmt(index=0, duration=0.05, sock=s_busy_pre)
        self.assertEqual(
            [op for op, _ in s_busy_pre.sent_ops],
            [bt_mod.MGMT_OP_READ_INFO, bt_mod.MGMT_OP_START_DISCOVERY],
        )
        for sig in tracked_sigs:
            self.assertEqual(signal.getsignal(sig), orig_handlers[sig])

        # 3. START_DISCOVERY returns BUSY after we enabled LE+POWERED -> restores POWERED(0) then LE(0), no STOP_DISCOVERY
        s_busy_off = InspectingMgmtSocket(cur_settings=0, start_status=bt_mod.MGMT_STATUS_BUSY)
        with self.assertRaisesRegex(RuntimeError, "BUSY"):
            bt_mod.scan_native_hci_mgmt(index=0, duration=0.05, sock=s_busy_off)
        self.assertEqual(
            s_busy_off.sent_ops,
            [
                (bt_mod.MGMT_OP_READ_INFO, b""),
                (bt_mod.MGMT_OP_SET_LE, b"\x01"),
                (bt_mod.MGMT_OP_SET_POWERED, b"\x01"),
                (bt_mod.MGMT_OP_START_DISCOVERY, struct.pack("<B", bt_mod.DISCOV_TYPE_LE)),
                (bt_mod.MGMT_OP_SET_POWERED, b"\x00"),
                (bt_mod.MGMT_OP_SET_LE, b"\x00"),
            ],
        )
        # Signal handlers stayed installed through SET_LE(0) teardown and were restored after
        for _op, snap in s_busy_off.handlers_at_send:
            for sig in tracked_sigs:
                self.assertNotEqual(snap[sig], orig_handlers[sig])
        for sig in tracked_sigs:
            self.assertEqual(signal.getsignal(sig), orig_handlers[sig])

        # 4. Non-zero STOP_DISCOVERY status logs warning without failing scan
        s_stop_warn = InspectingMgmtSocket(cur_settings=sup_settings, stop_status=bt_mod.MGMT_STATUS_REJECTED)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            bt_mod.scan_native_hci_mgmt(index=0, duration=0.05, sock=s_stop_warn)
        self.assertIn("STOP_DISCOVERY", err.getvalue())

    @staticmethod
    def _make_fake_tty(
        tty_sysfs: pathlib.Path,
        dev_dir: pathlib.Path,
        name: str,
        *,
        driver: str = "",
        port_type: str | None = "4",
        of_compatible: str | None = None,
        of_subnode: tuple[str, str] | None = None,
        uevent: str | None = None,
    ) -> pathlib.Path:
        dev_node = dev_dir / name
        dev_node.write_text("", encoding="utf-8")
        entry = tty_sysfs / name
        dev = entry / "device"
        dev.mkdir(parents=True, exist_ok=True)
        if port_type is not None:
            (entry / "type").write_text(f"{port_type}\n", encoding="utf-8")
        if driver:
            drv_dir = tty_sysfs.parent / "drivers" / driver
            drv_dir.mkdir(parents=True, exist_ok=True)
            (dev / "driver").symlink_to(drv_dir)
        if of_compatible is not None or of_subnode is not None:
            of_dir = dev / "of_node"
            of_dir.mkdir(parents=True, exist_ok=True)
            if of_compatible is not None:
                (of_dir / "compatible").write_bytes(of_compatible.encode("utf-8") + b"\x00")
            if of_subnode is not None:
                sub = of_dir / of_subnode[0]
                sub.mkdir(parents=True, exist_ok=True)
                (sub / "compatible").write_bytes(of_subnode[1].encode("utf-8") + b"\x00")
        if uevent is not None:
            (dev / "uevent").write_text(uevent, encoding="utf-8")
        return dev_node

    def test_uart_discovery_prefers_gs101_then_bt_bound_then_google_8250_dw(self) -> None:
        # 1. GS101 /dev/ttySAC16 always wins when present.
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            tty_sysfs = root / "tty"
            dev_dir = root / "dev"
            cmdline = root / "cmdline"
            tty_sysfs.mkdir()
            dev_dir.mkdir()
            cmdline.write_text("console=ttyS0,115200\n", encoding="utf-8")
            sac16 = dev_dir / "ttySAC16"
            sac16.write_text("", encoding="utf-8")
            self._make_fake_tty(tty_sysfs, dev_dir, "ttyS1", driver="google_8250_dw")
            self.assertEqual(
                bt_mod.discover_bt_uart(tty_sysfs=tty_sysfs, dev_dir=dev_dir, cmdline_path=cmdline),
                str(sac16),
            )

        # 2. Pixel 10 Pro Fold (rango): no ttySAC16, skips PORT_UNKNOWN and kernel console, picks google_8250_dw.
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            tty_sysfs = root / "tty"
            dev_dir = root / "dev"
            cmdline = root / "cmdline"
            tty_sysfs.mkdir()
            dev_dir.mkdir()
            (tty_sysfs / "console").mkdir()
            (tty_sysfs / "console" / "active").write_text("ttyS0\n", encoding="utf-8")
            cmdline.write_text("earlycon console=ttyS0,115200n8\n", encoding="utf-8")

            self._make_fake_tty(tty_sysfs, dev_dir, "ttyS0", driver="google_8250_dw", port_type="4")
            self._make_fake_tty(tty_sysfs, dev_dir, "ttyS1", driver="google_8250_dw", port_type="0")
            tty_s10 = self._make_fake_tty(tty_sysfs, dev_dir, "ttyS10", driver="google_8250_dw", port_type="4")
            tty_s2 = self._make_fake_tty(tty_sysfs, dev_dir, "ttyS2", driver="google_8250_dw", port_type="4")

            # Natural numeric sort picks ttyS2 before ttyS10!
            self.assertEqual(
                bt_mod.discover_bt_uart(tty_sysfs=tty_sysfs, dev_dir=dev_dir, cmdline_path=cmdline),
                str(tty_s2),
            )
            self.assertTrue(tty_s10.exists())

            # Explicit BT binding (e.g. DT bluetooth child or btbcm/nitrous) takes precedence over plain google_8250_dw.
            tty_s5 = self._make_fake_tty(
                tty_sysfs,
                dev_dir,
                "ttyS5",
                driver="google_8250_dw",
                of_subnode=("bluetooth", "brcm,bcm4390-bt"),
            )
            self.assertEqual(
                bt_mod.discover_bt_uart(tty_sysfs=tty_sysfs, dev_dir=dev_dir, cmdline_path=cmdline),
                str(tty_s5),
            )

            # Precedence: explicit --uart > BT_UART env > discovered UART.
            self.assertEqual(
                bt_mod.resolve_bt_uart(
                    None,
                    env={"BT_UART": "/dev/ttyS9"},
                    tty_sysfs=tty_sysfs,
                    dev_dir=dev_dir,
                    cmdline_path=cmdline,
                ),
                "/dev/ttyS9",
            )
            self.assertEqual(
                bt_mod.resolve_bt_uart(
                    "/dev/ttyS7",
                    env={"BT_UART": "/dev/ttyS9"},
                    tty_sysfs=tty_sysfs,
                    dev_dir=dev_dir,
                    cmdline_path=cmdline,
                ),
                "/dev/ttyS7",
            )

    def test_uart_discovery_linux_6_18_serial_base_goog_dw_apb_uart_skips_serial8250(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            tty_sysfs = sysfs / "class" / "tty"
            dev_dir = root / "dev"
            cmdline = root / "cmdline"
            tty_sysfs.mkdir(parents=True)
            dev_dir.mkdir(parents=True)
            cmdline.write_text("", encoding="utf-8")

            drivers_root = sysfs / "bus" / "platform" / "drivers"
            serial_base_drivers = sysfs / "bus" / "serial-base" / "drivers"
            for drv in ("goog-dw-apb-uart", "serial8250"):
                (drivers_root / drv).mkdir(parents=True)
            for drv in ("port", "ctrl"):
                (serial_base_drivers / drv).mkdir(parents=True)

            def _make_serial_base_tty(
                tty_name: str,
                plat_name: str,
                port_idx: int,
                *,
                plat_driver: str | None,
                of_compat: str | None = None,
                port_type: str = "4",
            ) -> pathlib.Path:
                dev_node = dev_dir / tty_name
                dev_node.write_text("", encoding="utf-8")
                plat_dir = sysfs / "devices" / "platform" / plat_name
                ctrl_dir = plat_dir / f"{plat_name}:0"
                port_dir = ctrl_dir / f"{plat_name}:0.{port_idx}"
                port_dir.mkdir(parents=True, exist_ok=True)
                if plat_driver and not (plat_dir / "driver").exists():
                    (plat_dir / "driver").symlink_to(drivers_root / plat_driver)
                if of_compat is not None:
                    (plat_dir / "of_node").mkdir(exist_ok=True)
                    (plat_dir / "of_node" / "compatible").write_bytes(of_compat.encode("utf-8") + b"\x00")
                if not (ctrl_dir / "driver").exists():
                    (ctrl_dir / "driver").symlink_to(serial_base_drivers / "ctrl")
                if not (port_dir / "driver").exists():
                    (port_dir / "driver").symlink_to(serial_base_drivers / "port")
                entry = tty_sysfs / tty_name
                entry.mkdir(parents=True, exist_ok=True)
                (entry / "type").write_text(f"{port_type}\n", encoding="utf-8")
                (entry / "device").symlink_to(port_dir)
                return dev_node

            # Plain serial8250 ports (even with non-zero port type and non-console) must be ignored.
            _make_serial_base_tty("ttyS0", "serial8250", 0, plat_driver="serial8250", port_type="4")
            _make_serial_base_tty("ttyS1", "serial8250", 1, plat_driver="serial8250", port_type="4")
            _make_serial_base_tty("ttyS3", "serial8250", 2, plat_driver="serial8250", port_type="4")

            # Without any goog-dw-apb-uart present, serial8250 alone must yield None.
            self.assertIsNone(
                bt_mod.discover_bt_uart(tty_sysfs=tty_sysfs, dev_dir=dev_dir, cmdline_path=cmdline)
            )

            # Live rango 6.18 layout: ttyS2 -> 3a322000.uart/3a322000.uart:0/3a322000.uart:0.0
            tty_s2 = _make_serial_base_tty(
                "ttyS2",
                "3a322000.uart",
                0,
                plat_driver="goog-dw-apb-uart",
                of_compat="goog,goog-dw-apb-uart",
                port_type="4",
            )
            self.assertEqual(
                bt_mod.discover_bt_uart(tty_sysfs=tty_sysfs, dev_dir=dev_dir, cmdline_path=cmdline),
                str(tty_s2),
            )

            # Also succeeds via grandparent of_node/compatible=goog,goog-dw-apb-uart even without driver symlink.
            (sysfs / "devices" / "platform" / "3a322000.uart" / "driver").unlink()
            self.assertEqual(
                bt_mod.discover_bt_uart(tty_sysfs=tty_sysfs, dev_dir=dev_dir, cmdline_path=cmdline),
                str(tty_s2),
            )

    def test_firmware_fallback_and_graceful_lpm_power_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fw_primary = root / "BCM.hcd"
            fw_fallback = root / "BTFW_B.hcd"

            # Neither present -> defaults to primary path.
            self.assertEqual(bt_mod.resolve_bt_firmware(None, candidates=(fw_primary, fw_fallback)), fw_primary)
            # Fallback BTFW_B.hcd used when BCM.hcd absent.
            fw_fallback.write_bytes(b"\x00")
            self.assertEqual(bt_mod.resolve_bt_firmware(None, candidates=(fw_primary, fw_fallback)), fw_fallback)
            # Primary BCM.hcd preferred when both present.
            fw_primary.write_bytes(b"\x00")
            self.assertEqual(bt_mod.resolve_bt_firmware(None, candidates=(fw_primary, fw_fallback)), fw_primary)
            # Explicit --firmware path preserved even if missing.
            explicit = root / "custom.hcd"
            self.assertEqual(bt_mod.resolve_bt_firmware(explicit, candidates=(fw_primary, fw_fallback)), explicit)

            # set_bt_power works when /proc/bluetooth/sleep/{lpm,btwrite} are absent (Pixel 10 6.18).
            rfkill_dir = root / "rfkill"
            rfk0 = rfkill_dir / "rfkill0"
            rfk0.mkdir(parents=True)
            (rfk0 / "type").write_text("bluetooth\n", encoding="utf-8")
            (rfk0 / "name").write_text("nitrous_bluetooth\n", encoding="utf-8")
            (rfk0 / "state").write_text("0\n", encoding="utf-8")
            (rfk0 / "soft").write_text("1\n", encoding="utf-8")

            missing_sleep = root / "no_sleep"
            bt_mod.set_bt_power(True, rfkill_base=rfkill_dir, sleep_dir=missing_sleep, settle=False)
            self.assertEqual((rfk0 / "state").read_text(encoding="utf-8").strip(), "1")
            bt_mod.set_bt_power(False, rfkill_base=rfkill_dir, sleep_dir=missing_sleep, settle=False)
            self.assertEqual((rfk0 / "state").read_text(encoding="utf-8").strip(), "0")

            # Also writes lpm + btwrite when present.
            sleep_dir = root / "sleep"
            sleep_dir.mkdir()
            (sleep_dir / "lpm").write_text("0\n", encoding="utf-8")
            (sleep_dir / "btwrite").write_text("0\n", encoding="utf-8")
            bt_mod.set_bt_power(True, rfkill_base=rfkill_dir, sleep_dir=sleep_dir, settle=False)
            self.assertEqual((sleep_dir / "lpm").read_text(encoding="utf-8").strip(), "1")
            self.assertEqual((sleep_dir / "btwrite").read_text(encoding="utf-8").strip(), "1")

            # cmd_status --json reports discovered UART, firmware, and rfkill state.
            buf = io.StringIO()
            with (
                mock.patch.object(bt_mod, "resolve_bt_uart", return_value="/dev/ttyS2"),
                mock.patch.object(bt_mod, "resolve_bt_firmware", return_value=fw_primary),
                mock.patch.object(bt_mod, "find_bt_rfkill", return_value=rfk0),
                mock.patch.object(bt_mod, "DEFAULT_BT_SLEEP_DIR", missing_sleep),
                contextlib.redirect_stdout(buf),
            ):
                rc = bt_mod.main(["status", "--json"])
            self.assertEqual(rc, 0)
            st = json.loads(buf.getvalue())
            self.assertEqual(st["uart"], "/dev/ttyS2")
            self.assertEqual(st["firmware"], str(fw_primary))
            self.assertTrue(st["firmware_present"])
            self.assertFalse(st["lpm_present"])
            self.assertEqual(st["rfkill_soft_blocked"], "1")

    def test_bt_ctl_and_service_lf_and_pixel_6_10_help(self) -> None:
        for p in (BT_PATH, BT_SERVICE_PATH):
            self.assertNotIn(b"\r", p.read_bytes(), f"CRLF detected in {p.name}")
        help_text = bt_mod.build_parser().format_help()
        self.assertIn("Pixel 6-10", help_text)
        self.assertIn("BT_UART", help_text)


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

    def test_linux_nfc_netlink_constants_decoders_and_poll_lifecycle(self) -> None:
        import errno
        import tempfile
        from unittest import mock

        # Exact kernel include/uapi/linux/nfc.h enum values
        self.assertEqual(nfc_mod.NFC_CMD_GET_DEVICE, 1)
        self.assertEqual(nfc_mod.NFC_CMD_DEV_UP, 2)
        self.assertEqual(nfc_mod.NFC_CMD_DEV_DOWN, 3)
        self.assertEqual(nfc_mod.NFC_CMD_START_POLL, 6)
        self.assertEqual(nfc_mod.NFC_CMD_STOP_POLL, 7)
        self.assertEqual(nfc_mod.NFC_CMD_GET_TARGET, 8)
        self.assertEqual(nfc_mod.NFC_EVENT_TARGETS_FOUND, 9)
        self.assertEqual(nfc_mod.NFC_ATTR_DEVICE_INDEX, 1)
        self.assertEqual(nfc_mod.NFC_ATTR_DEVICE_NAME, 2)
        self.assertEqual(nfc_mod.NFC_ATTR_PROTOCOLS, 3)
        self.assertEqual(nfc_mod.NFC_ATTR_RF_MODE, 11)
        self.assertEqual(nfc_mod.NFC_ATTR_DEVICE_POWERED, 12)
        self.assertEqual(nfc_mod.NFC_ATTR_IM_PROTOCOLS, 13)
        self.assertEqual(nfc_mod.NFC_ATTR_TARGET_ISO15693_DSFID, 26)
        self.assertEqual(nfc_mod.NFC_ATTR_TARGET_ISO15693_UID, 27)

        # Decode ISO 14443-A and ISO 15693 targets from netlink attributes
        nfca_attrs = nfc_mod.nla_parse(
            nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_TARGET_INDEX, 0)
            + nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_PROTOCOLS, nfc_mod.NFC_PROTO_MIFARE_MASK)
            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_SENS_RES, struct.pack("=H", 0x4400))
            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_SEL_RES, b"\x00")
            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_NFCID1, bytes([0x04, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF]))
        )
        t_a = nfc_mod.decode_netlink_target(nfca_attrs)
        self.assertEqual(t_a["technology"], "NFC-A (ISO 14443-A)")
        self.assertEqual(t_a["uid"], "04:AA:BB:CC:DD:EE:FF")
        self.assertEqual(t_a["atqa"], "0044")
        self.assertEqual(t_a["sak"], "0x00")

        nfcv_attrs = nfc_mod.nla_parse(
            nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_TARGET_INDEX, 1)
            + nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_PROTOCOLS, nfc_mod.NFC_PROTO_ISO15693_MASK)
            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_ISO15693_DSFID, b"\x01")
            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_ISO15693_UID, bytes([0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0xE0]))
        )
        t_v = nfc_mod.decode_netlink_target(nfcv_attrs)
        self.assertEqual(t_v["technology"], "NFC-V (ISO 15693)")
        self.assertEqual(t_v["uid"], "E0:07:06:05:04:03:02:01")
        self.assertEqual(t_v["dsfid"], "0x01")

        # End-to-end mock NETLINK_GENERIC lifecycle: GETFAMILY -> GET_DEVICE -> DEV_UP(EALREADY) -> START_POLL -> EVENT -> GET_TARGET -> STOP_POLL
        NFC_FAMILY_ID = 34
        EVENTS_MCAST_ID = 7

        def _nl_ack(seq: int, err: int = 0) -> bytes:
            payload = struct.pack("=i", err) + b"\x00" * 16
            return struct.pack("=IHHII", 16 + len(payload), nfc_mod.NLMSG_ERROR, 0, seq, 0) + payload

        def _nl_done(seq: int) -> bytes:
            payload = struct.pack("=i", 0)
            return struct.pack("=IHHII", 16 + len(payload), nfc_mod.NLMSG_DONE, nfc_mod.NLM_F_MULTI, seq, 0) + payload

        class FakeNetlinkSocket:
            def __init__(self) -> None:
                self.sent_cmds: list[tuple[int, int, int, dict[int, bytes]]] = []
                self.rx_queue: list[bytes] = []
                self.mcast_memberships: list[int] = []

            def setsockopt(self, level: int, optname: int, value: bytes) -> None:
                if level == nfc_mod.SOL_NETLINK and optname == nfc_mod.NETLINK_ADD_MEMBERSHIP:
                    self.mcast_memberships.append(struct.unpack("=i", value)[0])

            def send(self, data: bytes) -> int:
                for nl_type, nl_flags, nl_seq, _pid, payload in nfc_mod.iter_nlmsgs(data):
                    cmd = payload[0]
                    attrs = nfc_mod.nla_parse(payload[4:])
                    self.sent_cmds.append((nl_type, cmd, nl_flags, attrs))
                    if nl_type == nfc_mod.GENL_ID_CTRL and cmd == nfc_mod.CTRL_CMD_GETFAMILY:
                        grp_inner = nfc_mod.nla_pack_str(nfc_mod.CTRL_ATTR_MCAST_GRP_NAME, "events") + nfc_mod.nla_pack_u32(
                            nfc_mod.CTRL_ATTR_MCAST_GRP_ID, EVENTS_MCAST_ID
                        )
                        grp_list = nfc_mod.nla_pack(1, grp_inner)
                        reply_attrs = (
                            nfc_mod.nla_pack(nfc_mod.CTRL_ATTR_FAMILY_ID, struct.pack("=H", NFC_FAMILY_ID))
                            + nfc_mod.nla_pack_str(nfc_mod.CTRL_ATTR_FAMILY_NAME, "nfc")
                            + nfc_mod.nla_pack(nfc_mod.CTRL_ATTR_MCAST_GROUPS, grp_list)
                        )
                        self.rx_queue.append(nfc_mod.build_genl_msg(nfc_mod.GENL_ID_CTRL, 0, nl_seq, 1, attrs=reply_attrs))
                    elif nl_type == NFC_FAMILY_ID and cmd == nfc_mod.NFC_CMD_GET_DEVICE:
                        dev_attrs = (
                            nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_DEVICE_INDEX, 0)
                            + nfc_mod.nla_pack_str(nfc_mod.NFC_ATTR_DEVICE_NAME, "nfc0")
                            + nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_PROTOCOLS, nfc_mod.NFC_PROTO_ALL_MASK)
                            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_DEVICE_POWERED, b"\x01")
                            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_RF_MODE, b"\x02")
                        )
                        self.rx_queue.append(nfc_mod.build_genl_msg(NFC_FAMILY_ID, 0, nl_seq, cmd, attrs=dev_attrs))
                    elif nl_type == NFC_FAMILY_ID and cmd == nfc_mod.NFC_CMD_DEV_UP:
                        # Simulate already powered up (-EALREADY must be tolerated)
                        self.rx_queue.append(_nl_ack(nl_seq, -errno.EALREADY))
                    elif nl_type == NFC_FAMILY_ID and cmd == nfc_mod.NFC_CMD_START_POLL:
                        self.rx_queue.append(_nl_ack(nl_seq, 0))
                        # Enqueue asynchronous multicast TARGETS_FOUND event (seq=0)
                        ev_attrs = nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_DEVICE_INDEX, 0)
                        self.rx_queue.append(nfc_mod.build_genl_msg(NFC_FAMILY_ID, 0, 0, nfc_mod.NFC_EVENT_TARGETS_FOUND, attrs=ev_attrs))
                    elif nl_type == NFC_FAMILY_ID and cmd == nfc_mod.NFC_CMD_GET_TARGET:
                        tgt_attrs = (
                            nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_TARGET_INDEX, 0)
                            + nfc_mod.nla_pack_u32(nfc_mod.NFC_ATTR_PROTOCOLS, nfc_mod.NFC_PROTO_MIFARE_MASK)
                            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_SENS_RES, struct.pack("=H", 0x4400))
                            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_SEL_RES, b"\x00")
                            + nfc_mod.nla_pack(nfc_mod.NFC_ATTR_TARGET_NFCID1, bytes([0x04, 0x11, 0x22, 0x33]))
                        )
                        self.rx_queue.append(
                            nfc_mod.build_genl_msg(NFC_FAMILY_ID, nfc_mod.NLM_F_MULTI, nl_seq, cmd, attrs=tgt_attrs)
                            + _nl_done(nl_seq)
                        )
                    elif nl_type == NFC_FAMILY_ID and cmd == nfc_mod.NFC_CMD_STOP_POLL:
                        self.rx_queue.append(_nl_ack(nl_seq, 0))
                return len(data)

            def recv(self, _bufsize: int) -> bytes:
                if self.rx_queue:
                    return self.rx_queue.pop(0)
                raise TimeoutError("empty")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            nfc_sys = root / "nfc"
            i2c_dev = root / "4-0028"
            drv_dir = root / "nxp-nci_i2c"
            i2c_dev.mkdir()
            drv_dir.mkdir()
            (i2c_dev / "name").write_text("nxp-nci-i2c\n", encoding="utf-8")
            (i2c_dev / "driver").symlink_to(drv_dir)
            (nfc_sys / "nfc0").mkdir(parents=True)
            (nfc_sys / "nfc0" / "device").symlink_to(i2c_dev)

            self.assertEqual(nfc_mod.find_sysfs_nfc_device(nfc_sys), 0)
            with mock.patch.object(nfc_mod.os.path, "exists", return_value=False):
                self.assertEqual(nfc_mod._select_backend(None, nfc_sys), ("netlink", 0))
            with mock.patch.object(nfc_mod.os.path, "exists", return_value=True):
                self.assertEqual(nfc_mod._select_backend(None, nfc_sys), ("st21nfc", "/dev/st21nfc"))
            self.assertEqual(nfc_mod._select_backend("/dev/st21nfc", nfc_sys), ("st21nfc", "/dev/st21nfc"))
            self.assertEqual(nfc_mod._select_backend("nfc0", nfc_sys), ("netlink", 0))

            fake_nl = FakeNetlinkSocket()
            with nfc_mod.LinuxNfcNetlinkClient(dev_idx=0, nfc_sysfs=nfc_sys, sock=fake_nl) as client:
                self.assertEqual(client.family_id, NFC_FAMILY_ID)
                self.assertEqual(client.events_mcast_id, EVENTS_MCAST_ID)
                info = client.get_device()
                self.assertEqual(info["backend"], "netlink")
                self.assertEqual(info["device_name"], "nfc0")
                self.assertEqual(info["driver"], "nxp-nci_i2c")
                self.assertEqual(info["bus_address"], "4-0028")
                self.assertTrue(info["powered"])
                self.assertIn("T2T (MIFARE/NTAG)", info["protocols"])

                client.dev_up()
                client.subscribe_events()
                self.assertEqual(fake_nl.mcast_memberships, [EVENTS_MCAST_ID])
                client.start_poll(nfc_mod.NFC_PROTO_ALL_MASK)
                self.assertTrue(client.wait_targets_found(0.1))
                targets = client.get_targets()
                self.assertEqual(len(targets), 1)
                self.assertEqual(targets[0]["uid"], "04:11:22:33")
                self.assertEqual(targets[0]["atqa"], "0044")
                self.assertEqual(targets[0]["sak"], "0x00")

            # Exiting context manager must have sent NFC_CMD_STOP_POLL (and NOT DEV_DOWN because DEV_UP returned EALREADY)
            sent_nfc_cmds = [cmd for nl_type, cmd, _, _ in fake_nl.sent_cmds if nl_type == NFC_FAMILY_ID]
            self.assertEqual(
                sent_nfc_cmds,
                [
                    nfc_mod.NFC_CMD_GET_DEVICE,
                    nfc_mod.NFC_CMD_DEV_UP,
                    nfc_mod.NFC_CMD_START_POLL,
                    nfc_mod.NFC_CMD_GET_TARGET,
                    nfc_mod.NFC_CMD_STOP_POLL,
                ],
            )

    def test_linux_nfc_netlink_dev_down_lifecycle(self) -> None:
        import errno
        import tempfile

        NFC_FAMILY_ID = 34
        EVENTS_MCAST_ID = 7

        def _nl_ack(seq: int, err: int = 0) -> bytes:
            payload = struct.pack("=i", err) + b"\x00" * 16
            return struct.pack("=IHHII", 16 + len(payload), nfc_mod.NLMSG_ERROR, 0, seq, 0) + payload

        class FakeNfcSocket:
            def __init__(self, *, dev_up_err: int = 0, fail_mcast: bool = False) -> None:
                self.dev_up_err = dev_up_err
                self.fail_mcast = fail_mcast
                self.sent_cmds: list[tuple[int, int]] = []
                self.rx_queue: list[bytes] = []

            def setsockopt(self, _level: int, _optname: int, _value: bytes) -> None:
                if self.fail_mcast:
                    raise OSError(errno.EPERM, "Operation not permitted")

            def send(self, data: bytes) -> int:
                for nl_type, _nl_flags, nl_seq, _pid, payload in nfc_mod.iter_nlmsgs(data):
                    cmd = payload[0]
                    self.sent_cmds.append((nl_type, cmd))
                    if nl_type == nfc_mod.GENL_ID_CTRL and cmd == nfc_mod.CTRL_CMD_GETFAMILY:
                        grp_inner = nfc_mod.nla_pack_str(nfc_mod.CTRL_ATTR_MCAST_GRP_NAME, "events") + nfc_mod.nla_pack_u32(
                            nfc_mod.CTRL_ATTR_MCAST_GRP_ID, EVENTS_MCAST_ID
                        )
                        grp_list = nfc_mod.nla_pack(1, grp_inner)
                        reply_attrs = (
                            nfc_mod.nla_pack(nfc_mod.CTRL_ATTR_FAMILY_ID, struct.pack("=H", NFC_FAMILY_ID))
                            + nfc_mod.nla_pack_str(nfc_mod.CTRL_ATTR_FAMILY_NAME, "nfc")
                            + nfc_mod.nla_pack(nfc_mod.CTRL_ATTR_MCAST_GROUPS, grp_list)
                        )
                        self.rx_queue.append(nfc_mod.build_genl_msg(nfc_mod.GENL_ID_CTRL, 0, nl_seq, 1, attrs=reply_attrs))
                    elif nl_type == NFC_FAMILY_ID and cmd == nfc_mod.NFC_CMD_DEV_UP:
                        self.rx_queue.append(_nl_ack(nl_seq, self.dev_up_err))
                    elif nl_type == NFC_FAMILY_ID and cmd in (
                        nfc_mod.NFC_CMD_START_POLL,
                        nfc_mod.NFC_CMD_STOP_POLL,
                        nfc_mod.NFC_CMD_DEV_DOWN,
                    ):
                        self.rx_queue.append(_nl_ack(nl_seq, 0))
                return len(data)

            def recv(self, _bufsize: int) -> bytes:
                if self.rx_queue:
                    return self.rx_queue.pop(0)
                raise TimeoutError("empty")

        with tempfile.TemporaryDirectory() as td:
            nfc_sys = pathlib.Path(td) / "nfc"
            nfc_sys.mkdir()

            # 1. DEV_UP returns 0 -> normal exit sends STOP_POLL then DEV_DOWN (3)
            s_ok = FakeNfcSocket(dev_up_err=0)
            with nfc_mod.LinuxNfcNetlinkClient(dev_idx=0, nfc_sysfs=nfc_sys, sock=s_ok) as client:
                client.dev_up()
                self.assertTrue(client._powered_by_us)
                client.subscribe_events()
                client.start_poll()
            self.assertEqual(
                [cmd for nl_t, cmd in s_ok.sent_cmds if nl_t == NFC_FAMILY_ID],
                [
                    nfc_mod.NFC_CMD_DEV_UP,
                    nfc_mod.NFC_CMD_START_POLL,
                    nfc_mod.NFC_CMD_STOP_POLL,
                    nfc_mod.NFC_CMD_DEV_DOWN,
                ],
            )

            # 2. DEV_UP returns 0 and mid-setup subscribe_events() fails -> __exit__ still sends DEV_DOWN (no STOP_POLL)
            s_err = FakeNfcSocket(dev_up_err=0, fail_mcast=True)
            with self.assertRaises(OSError):
                with nfc_mod.LinuxNfcNetlinkClient(dev_idx=0, nfc_sysfs=nfc_sys, sock=s_err) as client:
                    client.dev_up()
                    client.subscribe_events()
            self.assertEqual(
                [cmd for nl_t, cmd in s_err.sent_cmds if nl_t == NFC_FAMILY_ID],
                [nfc_mod.NFC_CMD_DEV_UP, nfc_mod.NFC_CMD_DEV_DOWN],
            )

            # 3. DEV_UP returns -EALREADY -> __exit__ does NOT send DEV_DOWN (even on mid-setup failure)
            s_already = FakeNfcSocket(dev_up_err=-errno.EALREADY, fail_mcast=True)
            with self.assertRaises(OSError):
                with nfc_mod.LinuxNfcNetlinkClient(dev_idx=0, nfc_sysfs=nfc_sys, sock=s_already) as client:
                    client.dev_up()
                    self.assertFalse(client._powered_by_us)
                    client.subscribe_events()
            self.assertEqual(
                [cmd for nl_t, cmd in s_already.sent_cmds if nl_t == NFC_FAMILY_ID],
                [nfc_mod.NFC_CMD_DEV_UP],
            )

    def test_st21nfc_pixel_10_ioctl_parity_and_other_technologies(self) -> None:
        self.assertNotIn(b"\r", NFC_PATH.read_bytes(), "CRLF detected in nfc-ctl")
        # Verified identical across GS101 6.1 and Tensor G5 6.18 st21nfc.h
        self.assertEqual(nfc_mod.DEFAULT_DEVICE, "/dev/st21nfc")
        self.assertEqual(nfc_mod.ST21NFC_GET_WAKEUP, 0x8004EA01)
        self.assertEqual(nfc_mod.ST21NFC_PULSE_RESET, 0x8004EA02)
        self.assertEqual(nfc_mod.ST21NFC_SET_POLARITY_RISING, 0x8004EA03)
        help_text = nfc_mod.build_parser().format_help()
        self.assertIn("Pixel 6-10", help_text)
        self.assertIn("ST54L", help_text)

        # NFC-B tag (PUPI = 11:22:33:44)
        sensb = bytes([0x50, 0x11, 0x22, 0x33, 0x44, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
        tp_b = bytes([len(sensb)]) + sensb
        body_b = bytes([2, 2, 4, 1, 0, 0, len(tp_b)]) + tp_b
        tag_b = nfc_mod.parse_rf_intf_activated_ntf(bytes([0x61, 0x05, len(body_b)]) + body_b)
        self.assertEqual(tag_b["technology"], "NFC-B (ISO 14443-B)")
        self.assertEqual(tag_b["uid"], "11:22:33:44")

        # NFC-V tag (ISO 15693, UID reversed from LSB-first)
        tp_v = bytes([0x00, 0x01, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF, 0x01, 0xE0])
        body_v = bytes([3, 1, 6, 6, 0, 0, len(tp_v)]) + tp_v
        tag_v = nfc_mod.parse_rf_intf_activated_ntf(bytes([0x61, 0x05, len(body_v)]) + body_v)
        self.assertEqual(tag_v["technology"], "NFC-V (ISO 15693)")
        self.assertEqual(tag_v["dsfid"], "0x01")
        self.assertEqual(tag_v["uid"], "E0:01:FF:EE:DD:CC:BB:AA")

    def test_st54j_pixel4_i2c_detection_and_nci_protocol(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "proc" / "device-tree").mkdir(parents=True)
            (root / "proc" / "device-tree" / "compatible").write_bytes(b"google,flame\x00qcom,sm8150\x00")

            # Fake SM8150 i2c9 (a84000.i2c -> i2c-1) and TLMM pinctrl (3100000.pinctrl -> gpiochip3)
            i2c_real = root / "sys" / "devices" / "platform" / "soc@0" / "a84000.i2c" / "i2c-1"
            i2c_real.mkdir(parents=True)
            (root / "sys" / "bus" / "i2c" / "devices").mkdir(parents=True)
            (root / "sys" / "bus" / "i2c" / "devices" / "i2c-1").symlink_to(i2c_real)
            gpio_real = root / "sys" / "devices" / "platform" / "soc@0" / "3100000.pinctrl" / "gpiochip3"
            gpio_real.mkdir(parents=True)
            (root / "sys" / "bus" / "gpio" / "devices").mkdir(parents=True)
            (root / "sys" / "bus" / "gpio" / "devices" / "gpiochip3").symlink_to(gpio_real)
            (root / "dev").mkdir(parents=True)
            (root / "dev" / "i2c-1").write_text("", encoding="utf-8")
            (root / "dev" / "gpiochip3").write_text("", encoding="utf-8")

            cfg = nfc_mod.find_st54j_i2c_device(root=root)
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertEqual(cfg["i2c_addr"], 0x08)
            self.assertEqual(cfg["reset_gpio"], 21)
            self.assertEqual(cfg["irq_gpio"], 47)
            self.assertTrue(str(cfg["i2c_device"]).endswith("i2c-1"))
            self.assertTrue(str(cfg["gpiochip"]).endswith("gpiochip3"))

            # Auto-select picks st54j-i2c when neither /dev/st21nfc nor /sys/class/nfc exists
            with unittest.mock.patch.object(nfc_mod, "DEFAULT_DEVICE", str(root / "dev" / "st21nfc")):
                backend, target = nfc_mod._select_backend(None, nfc_sysfs=root / "no-nfc", root=root)
            self.assertEqual(backend, "st54j-i2c")
            self.assertEqual(target["i2c_addr"], 0x08)

            # Explicit spec parsing works cleanly
            backend2, target2 = nfc_mod._select_backend("st54j:/dev/i2c-2:0x08:/dev/gpiochip4:21:47", root=root)
            self.assertEqual(backend2, "st54j-i2c")
            self.assertEqual(target2["i2c_device"], "/dev/i2c-2")
            self.assertEqual(target2["gpiochip"], "/dev/gpiochip4")

            # GPIO v2 line request struct size & offsets match Linux UAPI (592 bytes)
            req = nfc_mod._pack_gpio_v2_line_request(21, nfc_mod.GPIO_V2_LINE_FLAG_OUTPUT, "nfc-ctl-rst")
            self.assertEqual(len(req), 592)
            self.assertEqual(struct.unpack_from("=I", req, 0)[0], 21)
            self.assertEqual(struct.unpack_from("=Q", req, 288)[0], nfc_mod.GPIO_V2_LINE_FLAG_OUTPUT)
            self.assertEqual(struct.unpack_from("=I", req, 560)[0], 1)

            # Non-Pixel-4 board does NOT false-match st54j-i2c
            (root / "proc" / "device-tree" / "compatible").write_bytes(b"sony,pdx223\x00qcom,sm8450\x00")
            self.assertIsNone(nfc_mod.find_st54j_i2c_device(root=root))

    def test_st54j_drain_honors_deadline_and_signal_cancellation(self) -> None:
        import unittest.mock as mock

        # 1. Endless unsolicited packets during post-reset drain must stop cleanly (bounded count/deadline)
        client_bounded = nfc_mod.St54jI2cClient("/dev/i2c-1", gpiochip="/dev/gpiochip3")
        read_calls = 0

        def _endless_pkt(_timeout: float = 0.5) -> bytes:
            nonlocal read_calls
            read_calls += 1
            return b"\x60\x00\x01\x00"

        ioctl_calls: list[tuple[int, int, int]] = []

        def _record_ioctl(fd: int, req: int, arg: int) -> int:
            ioctl_calls.append((fd, req, arg))
            return 0

        with (
            mock.patch.object(nfc_mod.os, "open", side_effect=[10, 13]),
            mock.patch.object(nfc_mod.os, "close"),
            mock.patch.object(nfc_mod.fcntl, "ioctl", side_effect=_record_ioctl),
            mock.patch.object(nfc_mod.time, "sleep"),
            mock.patch.object(client_bounded, "_request_gpio_line", side_effect=[11, 12]),
            mock.patch.object(client_bounded, "_set_reset"),
            mock.patch.object(client_bounded, "read_packet", side_effect=_endless_pkt),
            mock.patch.object(client_bounded, "send_cmd"),
        ):
            with client_bounded:
                self.assertEqual(read_calls, 16)
        self.assertIn((13, nfc_mod.I2C_SLAVE, nfc_mod.PIXEL4_ST54J_I2C_ADDR), ioctl_calls)
        self.assertIn((13, nfc_mod.I2C_TIMEOUT, 10), ioctl_calls)

        # 1b. read_packet handles ETIMEDOUT from kernel I2C_TIMEOUT cleanly without crashing
        client_tmo = nfc_mod.St54jI2cClient("/dev/i2c-1", gpiochip="/dev/gpiochip3")
        client_tmo.i2c_fd = 30
        with (
            mock.patch.object(client_tmo, "_irq_high", return_value=True),
            mock.patch.object(nfc_mod.os, "read", side_effect=OSError(nfc_mod.errno.ETIMEDOUT, "timed out")),
            mock.patch.object(nfc_mod.time, "sleep"),
        ):
            self.assertEqual(client_tmo.read_packet(timeout=0.02), b"")

        # 2. Signal cancellation mid-drain must raise InterruptedError and release I2C & GPIO fds
        stopped = False
        closed_fds: list[int] = []
        client_sig = nfc_mod.St54jI2cClient(
            "/dev/i2c-1",
            gpiochip="/dev/gpiochip3",
            stop_check=lambda: stopped,
        )

        def _pkt_then_sig(_timeout: float = 0.5) -> bytes:
            nonlocal stopped
            stopped = True
            return b"\x60\x00\x01\x00"

        with (
            mock.patch.object(nfc_mod.os, "open", side_effect=[20, 23]),
            mock.patch.object(nfc_mod.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
            mock.patch.object(nfc_mod.fcntl, "ioctl"),
            mock.patch.object(nfc_mod.time, "sleep"),
            mock.patch.object(client_sig, "_request_gpio_line", side_effect=[21, 22]),
            mock.patch.object(client_sig, "_set_reset"),
            mock.patch.object(client_sig, "read_packet", side_effect=_pkt_then_sig),
        ):
            with self.assertRaises(InterruptedError):
                client_sig.__enter__()
        self.assertIn(21, closed_fds)
        self.assertIn(22, closed_fds)
        self.assertIn(23, closed_fds)
        self.assertEqual(client_sig.i2c_fd, -1)
        self.assertEqual(client_sig.reset_fd, -1)
        self.assertEqual(client_sig.irq_fd, -1)


class TestHeadlessUwb(unittest.TestCase):
    def test_calibration_and_hex_u16_parsing(self) -> None:
        txt = "# comment\nant0.ch9.prf64.ant_delay=16440\nant0.selector_gpio=7\n"
        parsed = uwb_mod.parse_uwb_calibration(txt)
        self.assertEqual(parsed["ant0.ch9.prf64.ant_delay"], "16440")
        self.assertEqual(parsed["ant0.selector_gpio"], "7")
        self.assertEqual(uwb_mod.parse_hex_u16("0xBEEF", "pan"), 0xBEEF)
        with self.assertRaises(ValueError):
            uwb_mod.parse_hex_u16("0x10000", "pan")

    def test_uci_core_command_framing_and_response_parsing(self) -> None:
        self.assertNotIn(b"\r", UWB_PATH.read_bytes(), "CRLF detected in uwb-ctl")
        reset_cmd = uwb_mod.build_uci_core_reset_cmd()
        self.assertEqual(reset_cmd, bytes([0x20, 0x00, 0x00, 0x01, 0x00]))
        self.assertEqual(reset_cmd, uwb_mod.UCI_CORE_RESET_CMD)

        info_cmd = uwb_mod.build_uci_get_device_info_cmd()
        self.assertEqual(info_cmd, bytes([0x20, 0x02, 0x00, 0x00]))
        self.assertEqual(info_cmd, uwb_mod.UCI_CORE_GET_DEVICE_INFO_CMD)

        # CORE_RESET_RSP: MT=2, GID=0, OID=0, len=1, status=STATUS_OK (0x00)
        rst_ok = uwb_mod.parse_uci_core_reset_rsp(bytes([0x40, 0x00, 0x00, 0x01, 0x00]))
        self.assertTrue(rst_ok["ok"])
        self.assertEqual(rst_ok["status"], "STATUS_OK")
        rst_fail = uwb_mod.parse_uci_core_reset_rsp(bytes([0x40, 0x00, 0x00, 0x01, 0x02]))
        self.assertFalse(rst_fail["ok"])
        self.assertEqual(rst_fail["status"], "STATUS_FAILED")

        # CORE_DEVICE_STATUS_NTF: MT=3, GID=0, OID=1, len=1, state=READY (0x01)
        ntf = uwb_mod.parse_uci_device_status_ntf(bytes([0x60, 0x01, 0x00, 0x01, 0x01]))
        self.assertEqual(ntf["device_state_code"], 0x01)
        self.assertEqual(ntf["device_state"], "DEVICE_STATE_READY")

        # CORE_GET_DEVICE_INFO_RSP: status=0, uci=2.0.0, mac=1.1.0, phy=1.0.2, test=1.0.1, vendor=4B
        vendor_bytes = b"\xde\xad\xbe\xef"
        payload = bytes([0x00, 0x02, 0x00, 0x01, 0x10, 0x01, 0x02, 0x01, 0x01, len(vendor_bytes)]) + vendor_bytes
        raw_info = uwb_mod.build_uci_packet(
            uwb_mod.UCI_MT_RSP,
            uwb_mod.UCI_GID_CORE,
            uwb_mod.UCI_OID_CORE_GET_DEVICE_INFO,
            payload,
        )
        info = uwb_mod.parse_uci_device_info_rsp(raw_info)
        self.assertTrue(info["ok"])
        self.assertEqual(info["uci_version"], "2.0.0")
        self.assertEqual(info["mac_version"], "1.1.0")
        self.assertEqual(info["phy_version"], "1.0.2")
        self.assertEqual(info["uci_test_version"], "1.0.1")
        self.assertEqual(info["vendor_info_len"], 4)
        self.assertEqual(info["vendor_info_hex"], "deadbeef")

        # Error cases: truncated packet, mismatched OID, truncated vendor info
        with self.assertRaises(ValueError):
            uwb_mod.parse_uci_packet(b"\x40\x00\x00")
        with self.assertRaises(ValueError):
            uwb_mod.parse_uci_packet(b"\x40\x00\x00\x05\x00")
        with self.assertRaises(ValueError):
            uwb_mod.parse_uci_core_reset_rsp(raw_info)
        bad_vendor = uwb_mod.build_uci_packet(
            uwb_mod.UCI_MT_RSP,
            uwb_mod.UCI_GID_CORE,
            uwb_mod.UCI_OID_CORE_GET_DEVICE_INFO,
            bytes([0x00, 0x02, 0x00, 0x01, 0x00, 0x01, 0x00, 0x01, 0x00, 0x08, 0x01]),
        )
        with self.assertRaises(ValueError):
            uwb_mod.parse_uci_device_info_rsp(bad_vendor)

    def test_gs101_shared_aoc_uwb_modules_without_u100_report_no_backend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            proc_mods = root / "proc_modules"
            proc_mods.write_text(
                "aoc_uwb_platform_drv 16384 1 aoc_uwb_service_dev, Live 0x0\n"
                "aoc_uwb_service_dev 20480 0 - Live 0x0\n",
                encoding="utf-8",
            )
            backend = uwb_mod.detect_uwb_backend(
                uci_dev=root / "uci",
                uci_sysfs=root / "sys_uci",
                ieee802154_dir=root / "ieee802154",
                proc_modules=proc_mods,
                calib_dir=root / "uwb",
                u100_fw=root / "u100FwUpdate.bin",
                u100_hal=root / "uwb-service",
            )
            self.assertEqual(backend, "none")

    def test_mesh_commands_reject_none_backend_without_running_commands(self) -> None:
        for mesh_cmd in (["mesh-up"], ["mesh-down"]):
            err_buf = io.StringIO()
            with (
                mock.patch.object(uwb_mod, "detect_uwb_backend", return_value="none"),
                mock.patch.object(uwb_mod.shutil, "which", return_value="/usr/sbin/mock"),
                mock.patch.object(uwb_mod, "_run") as run_mock,
                contextlib.redirect_stderr(err_buf),
            ):
                rc_mesh = uwb_mod.main(mesh_cmd)
            self.assertEqual(rc_mesh, 1)
            self.assertIn("DW3000", err_buf.getvalue())
            self.assertIn("no UWB", err_buf.getvalue())
            run_mock.assert_not_called()

    def test_u100_uci_and_dw3000_backend_detection_status_and_mesh_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Pixel 10 Pro Fold (rango): Samsung SLSI U100 over /dev/uci
            uci_dev = root / "dev" / "uci"
            uci_dev.parent.mkdir(parents=True)
            uci_dev.write_text("", encoding="utf-8")

            spi_dev_dir = root / "sys" / "devices" / "platform" / "10970000.spi" / "spi_master" / "spi12" / "spi12.0"
            spi_dev_dir.mkdir(parents=True)
            drv_dir = root / "sys" / "bus" / "spi" / "drivers" / "u100"
            drv_dir.mkdir(parents=True)
            (spi_dev_dir / "driver").symlink_to(drv_dir)
            (spi_dev_dir / "modalias").write_text("spi:u100\n", encoding="utf-8")
            (spi_dev_dir / "uevent").write_text("DRIVER=u100\nOF_COMPATIBLE_0=samsung,u100\n", encoding="utf-8")

            uci_sysfs = root / "sys" / "class" / "misc" / "uci"
            uci_sysfs.mkdir(parents=True)
            (uci_sysfs / "dev").write_text("10:124\n", encoding="utf-8")
            (uci_sysfs / "device").symlink_to(spi_dev_dir)

            proc_mods = root / "proc_modules"
            proc_mods.write_text(
                "u100 131072 0 - Live 0x0\n"
                "aoc_uwb_platform_drv 16384 1 u100, Live 0x0\n"
                "aoc_uwb_service_dev 20480 0 - Live 0x0\n",
                encoding="utf-8",
            )
            fw = root / "vendor" / "firmware" / "u100FwUpdate.bin"
            fw.parent.mkdir(parents=True)
            fw.write_bytes(b"\x00\x01")
            hal = root / "vendor" / "bin" / "hw" / "android.hardware.samsung.uwb-service"
            hal.parent.mkdir(parents=True)
            hal.write_bytes(b"\x7fELF")
            cal_dir = root / "vendor" / "etc" / "uwb"
            cal_dir.mkdir(parents=True)
            (cal_dir / "samsung_uwb_hal_conf.json").write_text('{"uwb_chip":"u100"}\n', encoding="utf-8")
            (cal_dir / "samsung_uwb_region.json").write_text('{"regions":["US","EU"]}\n', encoding="utf-8")
            (cal_dir / "samsung_uwb_cal_region-US.json").write_text('{"tx_power":10}\n', encoding="utf-8")
            (cal_dir / "samsung_uwb_cal_region-EU.json").write_text('{"tx_power":8}\n', encoding="utf-8")

            empty_ieee = root / "empty_ieee"
            empty_net = root / "empty_net"

            st = uwb_mod.read_uwb_status(
                "default",
                uci_dev=uci_dev,
                uci_sysfs=uci_sysfs,
                ieee802154_dir=empty_ieee,
                net_dir=empty_net,
                proc_modules=proc_mods,
                calib_dir=cal_dir,
                u100_fw=fw,
                u100_hal=hal,
            )
            self.assertEqual(st["backend"], "u100-uci")
            self.assertEqual(st["phys"], [])
            self.assertIsNone(st["genl_nl802154_id"])
            self.assertTrue(st["u100"]["uci_present"])
            self.assertTrue(st["u100"]["ready"])
            self.assertTrue(st["u100"]["u100_module_loaded"])
            self.assertEqual(st["u100"]["aoc_uwb_modules_loaded"], ["aoc_uwb_platform_drv", "aoc_uwb_service_dev"])
            self.assertTrue(st["u100"]["firmware_present"])
            self.assertTrue(st["u100"]["hal_service_present"])
            self.assertEqual(st["u100"]["uci_sysfs"]["driver"], "u100")
            self.assertEqual(st["u100"]["uci_sysfs"]["spi_device"], "spi12.0")
            self.assertEqual(st["u100"]["uci_sysfs"]["dev"], "10:124")
            self.assertEqual(len(st["u100"]["cal_region_files"]), 2)

            # CLI `info --json` and `calib-info --json` under u100-uci
            out_buf = io.StringIO()
            with (
                mock.patch.object(uwb_mod, "read_uwb_status", return_value=st),
                contextlib.redirect_stdout(out_buf),
            ):
                rc = uwb_mod.main(["info", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out_buf.getvalue())["backend"], "u100-uci")

            cal_buf = io.StringIO()
            with (
                mock.patch.object(uwb_mod, "UWB_CALIB_DIR", cal_dir),
                mock.patch.object(uwb_mod, "detect_uwb_backend", return_value="u100-uci"),
                contextlib.redirect_stdout(cal_buf),
            ):
                rc_cal = uwb_mod.main(["calib-info", "--country", "US", "--json"])
            self.assertEqual(rc_cal, 0)
            cal_json = json.loads(cal_buf.getvalue())
            self.assertEqual(cal_json["backend"], "u100-uci")
            self.assertEqual(cal_json["hal_conf"]["uwb_chip"], "u100")
            self.assertEqual(cal_json["selected_cal_region"]["tx_power"], 10)

            # mesh-up and mesh-down must fail gracefully with clear U100 UCI message
            for mesh_cmd in (["mesh-up"], ["mesh-down"]):
                err_buf = io.StringIO()
                with (
                    mock.patch.object(uwb_mod, "detect_uwb_backend", return_value="u100-uci"),
                    contextlib.redirect_stderr(err_buf),
                ):
                    rc_mesh = uwb_mod.main(mesh_cmd)
                self.assertEqual(rc_mesh, 1)
                self.assertIn("SLSI U100", err_buf.getvalue())
                self.assertIn("/dev/uci", err_buf.getvalue())
                self.assertIn("DW3000", err_buf.getvalue())

            # 2. Pixel 6 / 6 Pro: DW3000 backend preserved cleanly
            ieee_dir = root / "sys_ieee"
            (ieee_dir / "phy0").mkdir(parents=True)
            net_dir = root / "sys_net"
            (net_dir / "wpan0").mkdir(parents=True)
            dw_mods = root / "dw_mods"
            dw_mods.write_text("dw3000 65536 0 - Live 0x0\nmcps802154 49152 1 dw3000, Live 0x0\n", encoding="utf-8")
            dw_cal = root / "dw_cal"
            dw_cal.mkdir()
            (dw_cal / "UWB-calibration-default.conf").write_text("ant0.ch9.prf64.ant_delay=16440\n", encoding="utf-8")

            with mock.patch.object(uwb_mod, "resolve_genl_family_id", return_value=31):
                st_dw = uwb_mod.read_uwb_status(
                    "default",
                    uci_dev=root / "no_uci",
                    uci_sysfs=root / "no_uci_sysfs",
                    ieee802154_dir=ieee_dir,
                    net_dir=net_dir,
                    proc_modules=dw_mods,
                    calib_dir=dw_cal,
                    u100_fw=root / "no_fw",
                    u100_hal=root / "no_hal",
                )
            self.assertEqual(st_dw["backend"], "dw3000")
            self.assertEqual(st_dw["phys"], ["phy0"])
            self.assertEqual(st_dw["interfaces"], ["wpan0"])
            self.assertEqual(st_dw["calibration_keys"], 1)
            self.assertEqual(st_dw["genl_nl802154_id"], 31)

            # 3. No UWB hardware -> backend == "none"
            st_none = uwb_mod.read_uwb_status(
                "default",
                uci_dev=root / "no_uci",
                uci_sysfs=root / "no_uci_sysfs",
                ieee802154_dir=empty_ieee,
                net_dir=empty_net,
                proc_modules=root / "no_mods",
                calib_dir=root / "no_cal",
                u100_fw=root / "no_fw",
                u100_hal=root / "no_hal",
            )
            self.assertEqual(st_none["backend"], "none")

            # 4. Pixel 6 (oriole) loads shared `aoc_uwb_platform_drv` with no UWB silicon -> must NOT report u100-uci!
            oriole_mods = root / "oriole_mods"
            oriole_mods.write_text("aoc_uwb_platform_drv 16384 0 - Live 0x0\n", encoding="utf-8")
            st_oriole = uwb_mod.read_uwb_status(
                "default",
                uci_dev=root / "no_uci",
                uci_sysfs=root / "no_uci_sysfs",
                ieee802154_dir=empty_ieee,
                net_dir=empty_net,
                proc_modules=oriole_mods,
                calib_dir=root / "no_cal",
                u100_fw=root / "no_fw",
                u100_hal=root / "no_hal",
            )
            self.assertEqual(st_oriole["backend"], "none")

    def test_uci_probe_and_reset_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_dev = pathlib.Path(td) / "uci"
            fake_dev.write_text("", encoding="utf-8")

            rst_rsp = bytes([0x40, 0x00, 0x00, 0x01, 0x00])
            status_ntf = bytes([0x60, 0x01, 0x00, 0x01, 0x01])
            info_payload = bytes([0x00, 0x02, 0x00, 0x01, 0x10, 0x01, 0x00, 0x01, 0x00, 0x02, 0xAB, 0xCD])
            info_rsp = uwb_mod.build_uci_packet(
                uwb_mod.UCI_MT_RSP,
                uwb_mod.UCI_GID_CORE,
                uwb_mod.UCI_OID_CORE_GET_DEVICE_INFO,
                info_payload,
            )

            writes: list[bytes] = []
            rx_queue = [status_ntf, rst_rsp, info_rsp]

            def fake_write(_fd: int, data: bytes) -> int:
                writes.append(bytes(data))
                return len(data)

            def fake_read_pkt(_fd: int, _timeout: float) -> bytes:
                if not rx_queue:
                    raise TimeoutError("no more packets")
                return rx_queue.pop(0)

            buf = io.StringIO()
            with (
                mock.patch.object(uwb_mod.os, "open", return_value=42),
                mock.patch.object(uwb_mod.os, "close"),
                mock.patch.object(uwb_mod.os, "write", side_effect=fake_write),
                mock.patch.object(uwb_mod, "_uci_read_packet", side_effect=fake_read_pkt),
                contextlib.redirect_stdout(buf),
            ):
                rc = uwb_mod.main(["probe", "--device", str(fake_dev), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(writes, [uwb_mod.UCI_CORE_RESET_CMD, uwb_mod.UCI_CORE_GET_DEVICE_INFO_CMD])
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed["reset"]["ok"])
            self.assertEqual(parsed["device_info"]["uci_version"], "2.0.0")
            self.assertEqual(parsed["device_info"]["vendor_info_hex"], "abcd")
            self.assertEqual(parsed["notifications"][0]["device_state"], "DEVICE_STATE_READY")


if __name__ == "__main__":
    unittest.main()
