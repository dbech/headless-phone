import contextlib
import io
import json
import os
import pathlib
import struct
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._helpers import load_script_module

BIN_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin"
GNSS_TOOLS_DIR = REPO_ROOT / "tools" / "gnss"

gnss = load_script_module(BIN_DIR / "gnss-ctl", "headless_gnss_slsi")


def _nmea(body: str) -> str:
    cs = 0
    for b in body.encode("ascii"):
        cs ^= b
    return f"${body}*{cs:02X}"


class TestSlsiGnssProtocol(unittest.TestCase):
    def test_betp_frame_roundtrip_and_crc_validation(self) -> None:
        payload = struct.pack("<IIHH", 1, 0, 0x0019, 0)
        f1 = gnss.make_betp_frame(gnss.SLSI_BETP_PROTO_COMMON, gnss.SLSI_MIDSID_OPSTATE, payload)
        f2 = gnss.make_betp_frame(gnss.SLSI_BETP_PROTO_ANDROID, gnss.SLSI_MIDSID_TARGET_GNSS_INIT, b"\x01")

        # Leading garbage + two valid frames + partial trailing frame
        partial = f2[:7]
        frames, rem = gnss.parse_betp_frames(b"\xff\x00noise" + f1 + f2 + partial)
        self.assertEqual(len(frames), 2)
        self.assertEqual(rem, partial)
        self.assertTrue(frames[0]["crc_ok"])
        self.assertEqual(frames[0]["proto"], gnss.SLSI_BETP_PROTO_COMMON)
        self.assertEqual(frames[0]["midsid"], gnss.SLSI_MIDSID_OPSTATE)
        self.assertEqual(frames[0]["payload"], payload)

        op = gnss.parse_slsi_opstate(frames[0]["payload"])
        self.assertTrue(op["operational"])
        self.assertEqual(op["chip_type_id"], 0x0019)
        self.assertEqual(op["chip_type"], "K042")

        # Corrupted payload flips crc_ok to False
        corrupt = bytearray(f1)
        corrupt[8] ^= 0xFF
        bad_frames, bad_rem = gnss.parse_betp_frames(bytes(corrupt))
        self.assertEqual(len(bad_frames), 1)
        self.assertFalse(bad_frames[0]["crc_ok"])
        self.assertEqual(bad_rem, b"")

    def test_target_gnss_start_payload_and_nmea_report_decode(self) -> None:
        start_pl = gnss.build_slsi_gnss_start_payload(interval_ms=1000, start_type=1)
        self.assertEqual(len(start_pl), 12)
        self.assertEqual(struct.unpack("<BIBBBI", start_pl), (1, 0, 0, 0, 0, 1000))
        with self.assertRaises(ValueError):
            gnss.build_slsi_gnss_start_payload(interval_ms=-1)

        sent = _nmea("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
        sent_bytes = (sent + "\r\n").encode("ascii")
        nmea_pl = struct.pack("<IQB", 42, 1700000000123, len(sent_bytes)) + sent_bytes
        rep = gnss.parse_slsi_nmea_report(nmea_pl)
        self.assertIsNotNone(rep)
        assert rep is not None
        self.assertEqual(rep["tc"], 42)
        self.assertEqual(rep["timestamp"], 1700000000123)
        self.assertEqual(rep["sentence"], sent)

        parsed = gnss.parse_nmea_sentence(rep["sentence"])
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["checksum_ok"])
        self.assertEqual(parsed["kind"], "gga")
        self.assertEqual(parsed["satellites"], 8)
        self.assertAlmostEqual(parsed["lat"], 48.1173, places=4)

        self.assertIsNone(gnss.parse_slsi_nmea_report(b"\x00\x01\x02"))

    def test_patch_slsi_gps_cfg_in_place_without_duplicate_keys(self) -> None:
        sample = (
            "debug_console=0\n"
            "debug_enable=0\n"
            "GlueLayer_IsUseCustomGnssLib=1\n"
            "gnss_device_type=K042\n"
            "\n"
            "GNSS_CARRIER_CONFIG_BEGIN\n"
            "debug_console=0\n"
            "CARRIER=TEST\n"
            "GNSS_CARRIER_CONFIG_END\n"
        )
        patched = gnss.patch_slsi_gps_cfg(
            sample,
            {
                "debug_console": "0",
                "debug_enable": "0",
                "use_cp_monitor": "0",
                "wait_cp_boot_complete": "0",
                "GlueLayer_IsUseCustomGnssLib": "0",
            },
        )
        head, tail = patched.split("GNSS_CARRIER_CONFIG_BEGIN", 1)
        head_keys = [ln.split("=", 1)[0].strip() for ln in head.splitlines() if "=" in ln]
        self.assertEqual(len(head_keys), len(set(head_keys)), "global gps.cfg section must not duplicate keys")
        self.assertIn("GlueLayer_IsUseCustomGnssLib=0", head)
        self.assertIn("use_cp_monitor=0", head)
        self.assertIn("wait_cp_boot_complete=0", head)
        self.assertIn("gnss_device_type=K042", head)
        self.assertIn("CARRIER=TEST", tail)


class TestSlsiGnssCli(unittest.TestCase):
    def _make_fake_slsi_tree(self, root: pathlib.Path, *, modem_state: str = "OFFLINE") -> dict[str, pathlib.Path]:
        dev_dir = root / "dev"
        dev_dir.mkdir()
        for name in ("gnss_ipc", "gnss_boot", "gnss_dump"):
            (dev_dir / name).write_text("", encoding="utf-8")

        proc_modules = root / "proc_modules"
        proc_modules.write_text("gnss_spi 16384 1 gnssif, Live 0x0\ngnssif 32768 0 - Live 0x0\n", encoding="utf-8")

        misc_sysfs = root / "sys_misc"
        (misc_sysfs / "gnss_ipc").mkdir(parents=True)

        vendor_etc = root / "vendor_etc_gnss"
        vendor_etc.mkdir()
        gps_cfg = vendor_etc / "gps.cfg"
        gps_cfg.write_text(
            "debug_console=0\n"
            "GlueLayer_IsUseCustomGnssLib=1\n"
            "gnss_device_type=K042\n"
            "gnss_device_patch_file=/vendor/firmware/kepler.bin\n"
            "gnss_device_data_port_chpp_spi_device=/dev/gnss_ipc\n",
            encoding="utf-8",
        )

        vendor_bin = root / "vendor_bin_hw"
        vendor_bin.mkdir()
        gnssd_bin = vendor_bin / "gnssd"
        gnssd_bin.write_bytes(b"\x7fELF")
        gnss_test = vendor_bin / "gnss_test"
        gnss_test.write_bytes(b"\x7fELF")
        gnss_hal = vendor_bin / "android.hardware.gnss-service.pixel"
        gnss_hal.write_bytes(b"\x7fELF")

        fw = root / "kepler.bin"
        fw.write_bytes(b"KEPLER")

        modem_state_file = root / "modem_state"
        modem_state_file.write_text(f"{modem_state}\n", encoding="utf-8")

        lib_dir = root / "lib_gnss"
        shim_dir = lib_dir / "shim"
        shim_dir.mkdir(parents=True)
        for name in gnss.SLSI_REQUIRED_SHIMS:
            (shim_dir / name).write_bytes(b"\x7fELF")
        (shim_dir / "libheadless_gnss_stubs.so").write_bytes(b"\x7fELF")

        run_dir = root / "run_gnss"
        run_dir.mkdir()
        gps_data = root / "gps_data"
        gps_data.mkdir()

        return {
            "dev_dir": dev_dir,
            "proc_modules": proc_modules,
            "misc_sysfs": misc_sysfs,
            "gps_cfg": gps_cfg,
            "gnssd": gnssd_bin,
            "gnss_test": gnss_test,
            "gnss_hal": gnss_hal,
            "firmware": fw,
            "modem_state": modem_state_file,
            "lib_dir": lib_dir,
            "run_dir": run_dir,
            "gps_data": gps_data,
        }

    def test_status_reports_k042_firmware_shims_and_modem_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = self._make_fake_slsi_tree(pathlib.Path(td), modem_state="OFFLINE")
            st = gnss.read_gnss_status(
                runtime_dir=pathlib.Path(td) / "rt",
                lib_dir=p["lib_dir"],
                run_dir=p["run_dir"],
                dev_dir=p["dev_dir"],
                proc_modules=p["proc_modules"],
                misc_sysfs=p["misc_sysfs"],
                gps_data_dir=p["gps_data"],
                pps_sysfs=pathlib.Path(td) / "missing_pps",
                slsi_gps_cfg=p["gps_cfg"],
                slsi_gnssd=p["gnssd"],
                slsi_gnss_test=p["gnss_test"],
                slsi_gnss_hal=p["gnss_hal"],
                slsi_firmware=p["firmware"],
                modem_state_path=p["modem_state"],
                bionic_ready=True,
            )
            self.assertEqual(st["backend"], "slsi-gnssif")
            self.assertTrue(st["ready"])
            self.assertEqual(st["slsi"]["chip_type"], "K042")
            self.assertTrue(st["slsi"]["firmware_present"])
            self.assertEqual(st["slsi"]["modem_state"], "OFFLINE")
            self.assertTrue(st["slsi"]["shims_present"])
            self.assertTrue(st["slsi"]["gnss_boot_present"])
            self.assertTrue(st["slsi"]["gnss_dump_present"])
            self.assertFalse(st["slsi"]["gnssd_running"])

    def test_nmea_and_fix_offline_report_and_online_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = self._make_fake_slsi_tree(pathlib.Path(td), modem_state="OFFLINE")
            with (
                mock.patch.object(gnss, "DEFAULT_DEV_DIR", p["dev_dir"]),
                mock.patch.object(gnss, "DEFAULT_PROC_MODULES", p["proc_modules"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_GPS_CFG", p["gps_cfg"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_GNSSD", p["gnssd"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_GNSS_TEST", p["gnss_test"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_GNSS_HAL", p["gnss_hal"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_FIRMWARE", p["firmware"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_CPIF_MODEM_STATE", p["modem_state"]),
                mock.patch.object(gnss, "detect_gnss_backend", return_value="slsi-gnssif"),
            ):
                # When CPIF modem is OFFLINE, nmea/fix return rc=1 with structured reason
                for subcmd in ("nmea", "fix"):
                    out_buf = io.StringIO()
                    with contextlib.redirect_stdout(out_buf):
                        rc = gnss.main(["--lib-dir", str(p["lib_dir"]), "--json", subcmd])
                    self.assertEqual(rc, 1)
                    data = json.loads(out_buf.getvalue())
                    self.assertEqual(data["backend"], "slsi-gnssif")
                    self.assertFalse(data["supported"])
                    self.assertEqual(data["modem_state"], "OFFLINE")
                    self.assertIn("/dev/gnss_ipc", data["reason"])
                    self.assertIn("gnssd", data["reason"])

                # When CPIF modem is ONLINE, fix runs SLSIGNSSSession and parses real NMEA
                p["modem_state"].write_text("ONLINE\n", encoding="utf-8")
                gga = _nmea("GPGGA,123519,3725.3200,N,12205.0400,W,1,09,0.8,15.2,M,0.0,M,,")

                class FakeSlsiSession:
                    def __init__(self, **kwargs) -> None:
                        self.chip_info = "S.LSI,K042"

                    def __enter__(self):
                        return self

                    def __exit__(self, *args) -> None:
                        return None

                    def iter_lines(self, duration_s: float = 10.0):
                        yield gga

                out_fix = io.StringIO()
                with (
                    mock.patch.object(gnss, "SLSIGNSSSession", FakeSlsiSession),
                    contextlib.redirect_stdout(out_fix),
                ):
                    rc_fix = gnss.main(["--lib-dir", str(p["lib_dir"]), "--json", "fix", "--timeout", "2"])
                self.assertEqual(rc_fix, 0)
                fix_data = json.loads(out_fix.getvalue())
                self.assertEqual(fix_data["backend"], "slsi-gnssif")
                self.assertTrue(fix_data["fix_acquired"])
                self.assertEqual(fix_data["satellites"], 9)
                self.assertEqual(fix_data["chip_info"], "S.LSI,K042")
                self.assertAlmostEqual(fix_data["lat"], 37.422, places=3)

                out_nmea = io.StringIO()
                with (
                    mock.patch.object(gnss, "SLSIGNSSSession", FakeSlsiSession),
                    contextlib.redirect_stdout(out_nmea),
                ):
                    rc_nmea = gnss.main(["--lib-dir", str(p["lib_dir"]), "--json", "nmea", "--count", "1"])
                self.assertEqual(rc_nmea, 0)
                nmea_row = json.loads(out_nmea.getvalue().strip())
                self.assertEqual(nmea_row["kind"], "gga")
                self.assertTrue(nmea_row["checksum_ok"])

    def test_start_exec_gnssd_and_stop_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            p = self._make_fake_slsi_tree(root, modem_state="OFFLINE")

            class FakeBio:
                def require_root(self, _label: str) -> None:
                    pass

                def verify_trusted_path(self, path: pathlib.Path, **_kw) -> pathlib.Path:
                    return path

                def setup_runtime(self, runtime_dir: pathlib.Path, force: bool = False) -> dict[str, object]:
                    return {"runtime_dir": str(runtime_dir)}

                def runtime_paths(self, runtime_dir: pathlib.Path) -> dict[str, pathlib.Path]:
                    return {
                        "runtime_dir": runtime_dir,
                        "bionic_dir": runtime_dir / "bionic",
                        "syslib_dir": runtime_dir / "syslib64",
                        "linker": runtime_dir / "bionic" / "linker64",
                    }

                def build_ld_library_path(self, _rt, extra_prepend=None, paths=None) -> str:
                    return ":".join((extra_prepend or []) + ["/vendor/lib64"])

            class FakeProc:
                pid = 42424

                def poll(self):
                    return None

            class FakeSock:
                def close(self) -> None:
                    pass

            captured_cmd: list[str] = []

            def fake_popen(cmd, **kwargs):
                captured_cmd.extend(cmd)
                return FakeProc()

            with (
                mock.patch.object(gnss, "DEFAULT_DEV_DIR", p["dev_dir"]),
                mock.patch.object(gnss, "DEFAULT_GNSS_RUN_DIR", p["run_dir"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_GPS_CFG", p["gps_cfg"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_GNSSD", p["gnssd"]),
                mock.patch.object(gnss, "DEFAULT_SLSI_CPIF_MODEM_STATE", p["modem_state"]),
                mock.patch.object(gnss, "detect_gnss_backend", return_value="slsi-gnssif"),
                mock.patch.object(gnss, "ensure_slsi_gnssif_loaded", return_value=True),
                mock.patch.object(gnss, "_load_bionic_helper", return_value=FakeBio()),
                mock.patch.object(gnss.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(gnss, "_connect_slsi_socket", return_value=FakeSock()),
                mock.patch.object(gnss, "_read_gnssd_chip_info", return_value="S.LSI,K042"),
            ):
                out_start = io.StringIO()
                with contextlib.redirect_stdout(out_start):
                    rc_s = gnss.main(["--lib-dir", str(p["lib_dir"]), "--json", "start", "--exec-gnssd"])
                self.assertEqual(rc_s, 0)
                sdata = json.loads(out_start.getvalue())
                self.assertTrue(sdata["started"])
                self.assertTrue(sdata["socket_ready"])
                self.assertTrue(sdata["binder_free"])
                self.assertEqual(sdata["pid"], 42424)
                self.assertEqual(sdata["chip_info"], "S.LSI,K042")
                self.assertEqual(captured_cmd[:3], ["unshare", "-m", "--"])
                self.assertIn("mkdir -p /data/vendor/gps", captured_cmd[-1])
                self.assertIn("nosuid,nodev,noexec", captured_cmd[-1])
                self.assertIn("--foreground", captured_cmd[-1])
                self.assertTrue((p["run_dir"] / "gnssd.pid").is_file())
                self.assertTrue((p["run_dir"] / "gnssd-gps.cfg").is_file())

                # Stop pins pidfd before verifying process identity and cleans up PID + temp patched cfg
                out_stop = io.StringIO()
                with (
                    mock.patch.object(gnss, "_terminate_verified_gnssd", return_value=True) as term_mock,
                    contextlib.redirect_stdout(out_stop),
                ):
                    rc_stop = gnss.main(["--json", "stop"])
                self.assertEqual(rc_stop, 0)
                term_mock.assert_called_once()
                self.assertEqual(term_mock.call_args.args[0], 42424)
                self.assertTrue(json.loads(out_stop.getvalue())["stopped"])
                self.assertFalse((p["run_dir"] / "gnssd.pid").exists())
                self.assertFalse((p["run_dir"] / "gnssd-gps.cfg").exists())

                # Stale / PID-reused record MUST NOT signal unrelated process (even with pidfd_open)
                (p["run_dir"] / "gnssd.pid").write_text('{"pid": 99999, "starttime": 12345}\n', encoding="utf-8")
                out_stale = io.StringIO()
                call_order: list[str] = []

                def fake_pidfd_open(pid: int, flags: int = 0) -> int:
                    call_order.append(f"pidfd_open:{pid}")
                    return 77

                def fake_is_expected(pid: int, **_kw) -> bool:
                    call_order.append(f"verify:{pid}")
                    return False

                real_close = gnss.os.close

                def fake_close(fd: int) -> None:
                    if fd == 77:
                        call_order.append("close:77")
                    else:
                        real_close(fd)

                with (
                    mock.patch.object(gnss.os, "pidfd_open", side_effect=fake_pidfd_open, create=True),
                    mock.patch.object(gnss.os, "close", side_effect=fake_close),
                    mock.patch.object(gnss.signal, "pidfd_send_signal", create=True) as pidfd_sig_mock,
                    mock.patch.object(gnss, "_is_expected_gnssd_proc", side_effect=fake_is_expected),
                    contextlib.redirect_stdout(out_stale),
                ):
                    rc_stale = gnss.main(["--json", "stop"])
                self.assertEqual(rc_stale, 0)
                pidfd_sig_mock.assert_not_called()
                self.assertEqual(call_order, ["pidfd_open:99999", "verify:99999", "close:77"])
                stale_json = json.loads(out_stale.getvalue())
                self.assertFalse(stale_json["stopped"])
                self.assertTrue(stale_json["stale_pid_ignored"])
                self.assertFalse((p["run_dir"] / "gnssd.pid").exists())

                # Transient SLSIGNSSSession rejecting an already-managed daemon MUST release slsi.lock
                (p["run_dir"] / "gnssd.pid").write_text('{"pid": 42424, "starttime": 10}\n', encoding="utf-8")
                sess = gnss.SLSIGNSSSession(
                    runtime_dir=root / "rt",
                    lib_dir=p["lib_dir"],
                    run_dir=p["run_dir"],
                    stock_gps_cfg=p["gps_cfg"],
                    gnssd_bin=p["gnssd"],
                )
                with (
                    mock.patch.object(gnss, "_is_expected_gnssd_proc", return_value=True),
                    self.assertRaisesRegex(RuntimeError, "already running"),
                ):
                    sess.__enter__()
                # Confirm slsi.lock is NOT left held by attempting a non-blocking exclusive flock
                if gnss.fcntl is not None:
                    chk_fd = os.open(str(p["run_dir"] / "slsi.lock"), os.O_RDWR)
                    try:
                        gnss.fcntl.flock(chk_fd, gnss.fcntl.LOCK_EX | gnss.fcntl.LOCK_NB)
                        gnss.fcntl.flock(chk_fd, gnss.fcntl.LOCK_UN)
                    finally:
                        os.close(chk_fd)
                (p["run_dir"] / "gnssd.pid").unlink(missing_ok=True)

                # SO_PEERCRED rejects mismatched uid or pid
                if hasattr(gnss.socket, "SO_PEERCRED"):
                    class PeerSock:
                        def __init__(self, pid: int, uid: int) -> None:
                            self._raw = struct.pack("iii", pid, uid, 0)

                        def getsockopt(self, _lvl: int, _opt: int, _sz: int) -> bytes:
                            return self._raw

                    ok_good, _ = gnss._verify_unix_peercred(PeerSock(42424, 0), expected_pid=42424, expected_uid=0)
                    self.assertTrue(ok_good)
                    ok_uid, _ = gnss._verify_unix_peercred(PeerSock(42424, 1000), expected_pid=42424, expected_uid=0)
                    self.assertFalse(ok_uid)
                    ok_pid, _ = gnss._verify_unix_peercred(PeerSock(11111, 0), expected_pid=42424, expected_uid=0)
                    self.assertFalse(ok_pid)

    def test_gnss_build_script_and_cli_invariants(self) -> None:
        self.assertNotIn(b"\r\n", (GNSS_TOOLS_DIR / "build.sh").read_bytes())
        self.assertNotIn(b"\r\n", (BIN_DIR / "gnss-ctl").read_bytes())

    def test_bug155_bug286_json_pidfile_and_empty_nmea_rejected(self) -> None:
        # BUG286: empty-body NMEA sentence "$*00" must be rejected
        self.assertFalse(gnss.verify_nmea_checksum("$*00"))
        # BUG155: _read_managed_gnssd_pid reads JSON pid record written by _write_gnssd_pid_record
        with tempfile.TemporaryDirectory() as td:
            run_dir = pathlib.Path(td)
            (run_dir / "gnssd.pid").write_text('{"pid": 54321, "starttime": 999}\n', encoding="utf-8")
            with mock.patch.object(gnss, "_is_expected_gnssd_proc", return_value=True):
                self.assertEqual(gnss._read_managed_gnssd_pid(run_dir), 54321)


if __name__ == "__main__":
    unittest.main()
