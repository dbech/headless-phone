import importlib.machinery
import importlib.util
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin"


def _load(name: str, filename: str):
    path = BIN_DIR / filename
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


tof = _load("headless_tof", "tof-range")
torch = _load("headless_torch", "flashlight")
qi = _load("headless_wireless_power", "wireless-power")
buttons = _load("headless_buttons", "hw-buttons")


class TestToF(unittest.TestCase):
    def test_decode_multiobject_two_targets(self) -> None:
        # Obj0: 11 mm, sigma 1 mm, min 8, max 12, status 0 (valid), signal 34.5 MCPS
        # Obj1: 450 mm, sigma 5 mm, min 440, max 460, status 0 (valid), signal 2.25 MCPS
        abs_vals = {
            tof.ABS_HAT0X: 1700000000,
            tof.ABS_HAT0Y: 123456,
            tof.ABS_WHEEL: int(0.25 * 65536),
            tof.ABS_TILT_X: (0 << 16) | (42 << 8) | (2 << 6) | (0 << 2) | 3,
            tof.ABS_TILT_Y: 2800,
            tof.ABS_BRAKE: (int(128.5 * 256) << 16) | (0 << 8) | 0,
            tof.ABS_HAT1X: (11 << 16) | 1,
            tof.ABS_HAT1Y: (8 << 16) | 12,
            tof.ABS_HAT3X: int(34.5 * 65536),
            tof.ABS_HAT2X: (450 << 16) | 5,
            tof.ABS_HAT2Y: (440 << 16) | 460,
            tof.ABS_HAT3Y: int(2.25 * 65536),
        }
        frame = tof.decode_multiobject_frame(abs_vals)
        self.assertEqual(frame["num_objects"], 2)
        self.assertEqual(frame["stream_count"], 42)
        self.assertEqual(frame["distance_mm"], 11)
        self.assertEqual(frame["status"], "valid")
        self.assertAlmostEqual(frame["ambient_mcps"], 0.25, places=3)
        self.assertAlmostEqual(frame["effective_spads"], 128.5, places=2)
        self.assertEqual(len(frame["objects"]), 2)
        self.assertEqual(frame["objects"][0]["sigma_mm"], 1)
        self.assertAlmostEqual(frame["objects"][0]["signal_mcps"], 34.5, places=2)
        self.assertEqual(frame["objects"][1]["distance_mm"], 450)
        self.assertEqual(frame["objects"][1]["min_mm"], 440)
        self.assertEqual(frame["objects"][1]["max_mm"], 460)

    def test_decode_no_target(self) -> None:
        frame = tof.decode_multiobject_frame({tof.ABS_TILT_X: 0, tof.ABS_BRAKE: 0})
        self.assertEqual(frame["num_objects"], 0)
        self.assertIsNone(frame["distance_mm"])
        self.assertEqual(frame["status"], "no_target")
        self.assertEqual(frame["objects"], [])


class TestTorch(unittest.TestCase):
    def test_pct_and_current_math(self) -> None:
        self.assertEqual(torch.pct_to_torch_code(0), 0)
        self.assertEqual(torch.pct_to_torch_code(100), 0x7F)
        self.assertEqual(torch.pct_to_torch_code(50), 64)
        self.assertAlmostEqual(torch.torch_code_to_ma(0, 0x04), 1.95, places=2)
        self.assertAlmostEqual(torch.torch_code_to_ma(0x7F, 0x04), 357.55, places=2)
        self.assertAlmostEqual(torch.torch_code_to_ma(0x7F, 0x02), 178.78, places=2)
        with self.assertRaises(ValueError):
            torch.pct_to_torch_code(101)
        with self.assertRaises(ValueError):
            torch.pct_to_torch_code(-1)

    def test_enable_reg_modes(self) -> None:
        self.assertEqual(torch.build_enable_reg(0, 0), 0x00)
        self.assertEqual(torch.build_enable_reg(10, 0), 0x09)
        self.assertEqual(torch.build_enable_reg(0, 10), 0x0A)
        self.assertEqual(torch.build_enable_reg(10, 10), 0x0B)

    def test_duration_validation_and_pid_guard(self) -> None:
        self.assertEqual(torch._validate_duration(0.0), 0.0)
        self.assertEqual(torch._validate_duration(2.5), 2.5)
        for bad in (-1.0, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                torch._validate_duration(bad)
        self.assertFalse(torch._is_torch_holder_process(0, None))
        self.assertFalse(torch._is_torch_holder_process(-1, None))

    def test_holder_process_matches_new_and_legacy_names_with_starttime_guard(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            fake_cmdline = pathlib.Path(td) / "cmdline"
            orig_path_cls = torch.pathlib.Path

            def _fake_path(arg):
                if str(arg) == "/proc/4242/cmdline":
                    return fake_cmdline
                return orig_path_cls(arg)

            with mock.patch.object(torch.pathlib, "Path", side_effect=_fake_path):
                with mock.patch.object(torch, "_read_proc_starttime", return_value="12345"):
                    fake_cmdline.write_bytes(b"/usr/bin/python3\x00/usr/local/bin/flashlight\x00on\x00--daemon\x00")
                    self.assertTrue(torch._is_torch_holder_process(4242, "12345"))
                    # Start-time mismatch must still reject PID reuse
                    self.assertFalse(torch._is_torch_holder_process(4242, "99999"))

                    # Pre-upgrade legacy holder process must also be recognized
                    fake_cmdline.write_bytes(b"/usr/bin/python3\x00/usr/local/bin/headless-torch.py\x00on\x00--daemon\x00")
                    self.assertTrue(torch._is_torch_holder_process(4242, "12345"))

                    # Unrelated process must be rejected
                    fake_cmdline.write_bytes(b"/usr/bin/python3\x00/usr/local/bin/other-tool\x00")
                    self.assertFalse(torch._is_torch_holder_process(4242, "12345"))

    def test_timed_out_holder_preserves_pidfile(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            pidfile = pathlib.Path(td) / "torch.pid"
            pidfile.write_text("424242 99999\n", encoding="utf-8")
            with (
                mock.patch.object(torch, "_is_torch_holder_process", return_value=True),
                mock.patch.object(torch.os, "kill") as kill_mock,
            ):
                with self.assertRaises(TimeoutError):
                    torch._stop_existing_holder_unlocked(pidfile, timeout_s=0.02)
                kill_mock.assert_called_once()
            # PID file must remain intact when the holder refuses to exit
            self.assertTrue(pidfile.exists())
            self.assertEqual(pidfile.read_text(encoding="utf-8").strip(), "424242 99999")

    def test_blink_registers_cancellable_holder_and_releases_lock(self) -> None:
        from unittest import mock

        events: list[str] = []

        class FakeFlash:
            def __init__(self, _dev: pathlib.Path) -> None:
                self.chip_id = 0x04

            def __enter__(self) -> "FakeFlash":
                return self

            def __exit__(self, *args) -> None:
                events.append("exit")

            def device_enable(self) -> None:
                events.append("enable")

            def read_regs(self, regs: list[int]) -> dict[int, int]:
                return {r: 0x04 for r in regs}

            def set_torch(self, l1: int, l2: int) -> dict[str, object]:
                # During blinking, the pidfile must be populated AND the lock must NOT be held!
                entry = torch._read_pidfile_entry(pidfile)
                assert entry is not None and entry[0] == torch.os.getpid()
                with torch._pidfile_lock(pidfile, nonblocking=True) as acquired:
                    assert acquired, "pidfile lock remained held during blink loop"
                events.append(f"on:{l1},{l2}")
                return {}

            def set_off(self) -> None:
                events.append("off")

        with tempfile.TemporaryDirectory() as td:
            pidfile = pathlib.Path(td) / "torch.pid"
            args = torch.build_parser().parse_args(
                ["--pidfile", str(pidfile), "blink", "--count", "2", "--on-ms", "1", "--off-ms", "1", "--brightness", "10"]
            )
            with mock.patch.object(torch, "LWISFlash", FakeFlash):
                rc = torch.cmd_blink(args)
            self.assertEqual(rc, 0)
            self.assertEqual(events, ["enable", "on:10,10", "off", "on:10,10", "off", "exit"])
            self.assertFalse(pidfile.exists())


class TestWirelessPower(unittest.TestCase):
    def test_status_and_rtx_soc_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wpsy = root / "wireless"
            bpsy = root / "battery"
            p9221 = root / "p9221"
            for d in (wpsy, bpsy, p9221):
                d.mkdir()
            (wpsy / "online").write_text("0\n")
            (wpsy / "present").write_text("0\n")
            (wpsy / "voltage_now").write_text("-19\n")
            (wpsy / "current_now").write_text("0\n")
            (wpsy / "temp").write_text("315\n")
            (bpsy / "capacity").write_text("15\n")
            (p9221 / "rtx").write_text("0\n")
            (p9221 / "rtx_status").write_text("available\n")
            (p9221 / "rtx_err").write_text("0\n")
            (p9221 / "is_rtx_connected").write_text("0\n")
            (p9221 / "fw_rev").write_text("1234\n")

            st = qi.collect_status(wpsy, bpsy, p9221)
            self.assertTrue(st["driver_present"])
            self.assertIsNone(st["rx"]["voltage_v"])
            self.assertAlmostEqual(st["rx"]["temp_c"], 31.5)
            self.assertEqual(st["battery_soc_pct"], 15)

            with self.assertRaises(RuntimeError):
                qi.set_rtx(True, min_soc=20, wireless_psy=wpsy, battery_psy=bpsy, p9221_dir=p9221, settle_s=0)

            with self.assertRaises(ValueError):
                qi.set_rtx(True, min_soc=-5, wireless_psy=wpsy, battery_psy=bpsy, p9221_dir=p9221, settle_s=0)

            # Unknown SOC must fail closed unless --force is specified
            (bpsy / "capacity").write_text("-1\n")
            with self.assertRaises(RuntimeError):
                qi.set_rtx(True, min_soc=20, wireless_psy=wpsy, battery_psy=bpsy, p9221_dir=p9221, settle_s=0)

            st2 = qi.set_rtx(True, min_soc=20, force=True, wireless_psy=wpsy, battery_psy=bpsy, p9221_dir=p9221, settle_s=0)
            self.assertTrue(st2["rtx"]["enabled"])
            st3 = qi.set_rtx(False, wireless_psy=wpsy, battery_psy=bpsy, p9221_dir=p9221, settle_s=0)
            self.assertFalse(st3["rtx"]["enabled"])


class TestButtons(unittest.TestCase):
    def test_short_and_long_press_classification(self) -> None:
        tr = buttons.ButtonTracker(long_press_ms=1000)
        # Ignore non-EV_KEY and repeat
        self.assertIsNone(tr.feed_raw_event(10, 0, 0, 0, 0))
        self.assertIsNone(tr.feed_raw_event(10, 0, buttons.EV_KEY, 114, 2))

        ev_down = tr.feed_raw_event(10, 0, buttons.EV_KEY, 114, 1)
        assert ev_down is not None
        self.assertEqual(ev_down["key"], "vol_down")
        self.assertEqual(ev_down["action"], "press")

        ev_up = tr.feed_raw_event(10, 250_000, buttons.EV_KEY, 114, 0)
        assert ev_up is not None
        self.assertEqual(ev_up["action"], "release")
        self.assertEqual(ev_up["press_type"], "short_press")
        self.assertAlmostEqual(ev_up["duration_ms"], 250.0, places=1)

        tr.feed_raw_event(20, 0, buttons.EV_KEY, 116, 1)
        ev_long = tr.feed_raw_event(21, 500_000, buttons.EV_KEY, 116, 0)
        assert ev_long is not None
        self.assertEqual(ev_long["key"], "power")
        self.assertEqual(ev_long["press_type"], "long_press")
        self.assertAlmostEqual(ev_long["duration_ms"], 1500.0, places=1)


if __name__ == "__main__":
    unittest.main()
