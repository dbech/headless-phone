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
