import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin"
BT_INIT_SERVICE = REPO_ROOT / "rootfs" / "overlay" / "etc" / "systemd" / "system" / "bt-init.service"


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

    def test_lwis_tof_auto_detection_status_and_ranging_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_dev = root / "dev"
            fake_dev_input = fake_dev / "input"
            fake_input_sysfs = root / "sys_input"
            fake_i2c_devices = root / "i2c_devices"
            fake_i2c_driver = root / "i2c_drivers" / "stmvl53l1"
            fake_lwis_sysfs = root / "sys_module_lwis"
            for d in (fake_dev, fake_dev_input, fake_input_sysfs, fake_i2c_devices, fake_lwis_sysfs):
                d.mkdir(parents=True)

            tarasque = fake_dev / "lwis-tof-tarasque"
            tarasque.write_text("", encoding="utf-8")
            # Unrelated LWIS and I2C nodes must not interfere with lwis-tof detection
            (fake_dev / "lwis-flash-lm3644").write_text("", encoding="utf-8")
            unrelated_i2c = fake_i2c_devices / "1-0029"
            unrelated_i2c.mkdir()
            (unrelated_i2c / "name").write_text("max77779\n", encoding="utf-8")

            missing_ranging = fake_dev / "ispolin_ranging1"
            self.assertEqual(tof.discover_lwis_tof_devices(fake_dev), [tarasque])
            self.assertEqual(tof.lwis_tof_sensor_name(tarasque), "tof-tarasque")

            with (
                mock.patch.object(tof, "DEFAULT_DEV_DIR", fake_dev),
                mock.patch.object(tof, "DEFAULT_DEV_INPUT", fake_dev_input),
                mock.patch.object(tof, "DEFAULT_RANGING_DEV", missing_ranging),
                mock.patch.object(tof, "DEFAULT_INPUT_SYSFS", fake_input_sysfs),
                mock.patch.object(tof, "DEFAULT_I2C_DEVICES_DIR", fake_i2c_devices),
                mock.patch.object(tof, "DEFAULT_I2C_DRIVER_DIR", fake_i2c_driver),
                mock.patch.object(tof, "DEFAULT_LWIS_SYSFS", fake_lwis_sysfs),
            ):
                self.assertEqual(tof.detect_tof_backend(), "lwis-tof")

                # JSON status and info alias (both --json placements)
                for argv in (["--json", "status"], ["status", "--json"], ["--json", "info"], ["info", "--json"]):
                    with self.subTest(argv=argv):
                        out_buf = io.StringIO()
                        with contextlib.redirect_stdout(out_buf):
                            rc = tof.main(argv)
                        self.assertEqual(rc, 0)
                        data = json.loads(out_buf.getvalue())
                        self.assertEqual(data["backend"], "lwis-tof")
                        self.assertEqual(data["device"], str(tarasque))
                        self.assertTrue(data["device_present"])
                        self.assertEqual(data["sensor_name"], "tof-tarasque")
                        self.assertTrue(data["lwis_loaded"])
                        self.assertFalse(data["direct_ranging_supported"])
                        self.assertIn("Dublin camera HAL", data["explanation"])
                        self.assertIn("tof-tarasque", data["explanation"])
                        self.assertIn("stmvl53l1", data["explanation"])

                # Human-readable status output
                human_buf = io.StringIO()
                with contextlib.redirect_stdout(human_buf):
                    rc_human = tof.main(["status"])
                self.assertEqual(rc_human, 0)
                human_txt = human_buf.getvalue()
                self.assertIn("lwis-tof", human_txt)
                self.assertIn("tof-tarasque", human_txt)
                self.assertIn(str(tarasque), human_txt)
                self.assertIn("loaded", human_txt)
                self.assertIn("unsupported", human_txt)
                self.assertIn("Dublin camera HAL", human_txt)

                # Reflect /sys/module/lwis absence cleanly
                fake_lwis_sysfs.rmdir()
                out_unloaded = io.StringIO()
                with contextlib.redirect_stdout(out_unloaded):
                    rc_unloaded = tof.main(["--json", "status"])
                self.assertEqual(rc_unloaded, 0)
                self.assertFalse(json.loads(out_unloaded.getvalue())["lwis_loaded"])

                # Ranging and bind commands must fail cleanly and NEVER run modprobe stmvl53l1 or open /dev/ispolin_ranging1
                for cmd in (["read"], ["read", "--samples", "1"], ["stream", "--count", "1"], ["bind"]):
                    with self.subTest(cmd=cmd):
                        err_buf = io.StringIO()
                        with (
                            mock.patch.object(tof.subprocess, "run") as run_mock,
                            mock.patch.object(tof.os, "open") as open_mock,
                            contextlib.redirect_stderr(err_buf),
                        ):
                            rc_cmd = tof.main(cmd)
                        self.assertNotEqual(rc_cmd, 0)
                        run_mock.assert_not_called()
                        open_mock.assert_not_called()
                        err_txt = err_buf.getvalue()
                        self.assertIn("lwis-tof", err_txt)
                        self.assertIn("tof-tarasque", err_txt)
                        self.assertIn("Dublin camera HAL", err_txt)

    def test_stmvl53l1_backward_compatibility_and_backend_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_dev = root / "dev"
            fake_dev_input = fake_dev / "input"
            fake_input_sysfs = root / "sys_input"
            fake_i2c_devices = root / "i2c_devices"
            fake_i2c_driver = root / "i2c_drivers" / "stmvl53l1"
            fake_lwis_sysfs = root / "sys_module_lwis"
            for d in (fake_dev, fake_dev_input, fake_input_sysfs, fake_i2c_devices, fake_i2c_driver):
                d.mkdir(parents=True)

            ranging_dev = fake_dev / "ispolin_ranging1"
            ranging_dev.write_text("", encoding="utf-8")
            i2c_dev_dir = fake_i2c_devices / "1-0029"
            i2c_dev_dir.mkdir()
            (i2c_dev_dir / "name").write_text("stmvl53l1\n", encoding="utf-8")
            os.symlink(fake_i2c_driver, i2c_dev_dir / "driver")

            ev_dev_dir = fake_input_sysfs / "event4" / "device"
            ev_dev_dir.mkdir(parents=True)
            (ev_dev_dir / "name").write_text("STM VL53L1 proximity sensor\n", encoding="utf-8")
            input_node = fake_dev_input / "event4"
            input_node.write_text("", encoding="utf-8")

            with (
                mock.patch.object(tof, "DEFAULT_DEV_DIR", fake_dev),
                mock.patch.object(tof, "DEFAULT_DEV_INPUT", fake_dev_input),
                mock.patch.object(tof, "DEFAULT_RANGING_DEV", ranging_dev),
                mock.patch.object(tof, "DEFAULT_INPUT_SYSFS", fake_input_sysfs),
                mock.patch.object(tof, "DEFAULT_I2C_DEVICES_DIR", fake_i2c_devices),
                mock.patch.object(tof, "DEFAULT_I2C_DRIVER_DIR", fake_i2c_driver),
                mock.patch.object(tof, "DEFAULT_LWIS_SYSFS", fake_lwis_sysfs),
            ):
                self.assertEqual(tof.detect_tof_backend(), "stmvl53l1")

                out_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf):
                    rc = tof.main(["--json", "info"])
                self.assertEqual(rc, 0)
                data = json.loads(out_buf.getvalue())
                self.assertEqual(data["backend"], "stmvl53l1")
                self.assertEqual(data["i2c_device"], "1-0029")
                self.assertTrue(data["i2c_present"])
                self.assertEqual(data["bound_driver"], "stmvl53l1")
                self.assertEqual(data["ranging_device"], str(ranging_dev))
                self.assertTrue(data["ranging_present"])
                self.assertEqual(data["input_device"], str(input_node))
                self.assertTrue(data["direct_ranging_supported"])
                self.assertTrue(data["ready"])

                # Forced --backend lwis-tof override rejects read without modprobe/open
                err_buf = io.StringIO()
                with (
                    mock.patch.object(tof.subprocess, "run") as run_mock,
                    mock.patch.object(tof.os, "open") as open_mock,
                    contextlib.redirect_stderr(err_buf),
                ):
                    rc_override = tof.main(["--backend", "lwis-tof", "read"])
                self.assertEqual(rc_override, 1)
                run_mock.assert_not_called()
                open_mock.assert_not_called()
                self.assertIn("lwis-tof", err_buf.getvalue())

                # Forced --backend lwis-tof status when no /dev/lwis-tof-* exists returns exit 1
                out_forced = io.StringIO()
                with contextlib.redirect_stdout(out_forced):
                    rc_forced = tof.main(["--backend", "lwis-tof", "--json", "status"])
                self.assertEqual(rc_forced, 1)
                forced_data = json.loads(out_forced.getvalue())
                self.assertEqual(forced_data["backend"], "lwis-tof")
                self.assertIsNone(forced_data["device"])
                self.assertFalse(forced_data["device_present"])
                self.assertFalse(forced_data["direct_ranging_supported"])

                # "none" backend when neither stmvl53l1 nor lwis-tof hardware exists
                ranging_dev.unlink()
                (i2c_dev_dir / "driver").unlink()
                (i2c_dev_dir / "name").unlink()
                i2c_dev_dir.rmdir()
                fake_i2c_driver.rmdir()
                input_node.unlink()

                self.assertEqual(tof.detect_tof_backend(), "none")
                out_none = io.StringIO()
                with contextlib.redirect_stdout(out_none):
                    rc_none = tof.main(["--json", "status"])
                self.assertEqual(rc_none, 1)
                none_data = json.loads(out_none.getvalue())
                self.assertEqual(none_data["backend"], "none")
                self.assertFalse(none_data["ready"])
                self.assertFalse(none_data["direct_ranging_supported"])

                err_none = io.StringIO()
                with (
                    mock.patch.object(tof.subprocess, "run") as run_mock,
                    contextlib.redirect_stderr(err_none),
                ):
                    rc_read_none = tof.main(["read"])
                self.assertEqual(rc_read_none, 1)
                run_mock.assert_not_called()

                # Explicit --backend stmvl53l1 override still works even if /dev/lwis-tof-tarasque is present
                (fake_dev / "lwis-tof-tarasque").write_text("", encoding="utf-8")
                out_stm = io.StringIO()
                with contextlib.redirect_stdout(out_stm):
                    rc_stm = tof.main(["--backend", "stmvl53l1", "--json", "status"])
                self.assertEqual(rc_stm, 1)
                self.assertEqual(json.loads(out_stm.getvalue())["backend"], "stmvl53l1")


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

    def test_sysfs_flash_backend_info_on_off_blink_and_failsafe(self) -> None:
        import contextlib
        import io
        import json
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            leds = pathlib.Path(td) / "leds"
            white = leds / "white:flash"
            other = leds / "amber:torch"
            vib = leds / "vibrator"
            rgb = leds / "rgb:status"
            for d in (white, other, vib, rgb):
                d.mkdir(parents=True)
            (white / "brightness").write_text("0\n", encoding="utf-8")
            (white / "max_brightness").write_text("255\n", encoding="utf-8")
            (white / "flash_strobe").write_text("0\n", encoding="utf-8")
            (white / "flash_timeout").write_text("500000\n", encoding="utf-8")
            (white / "max_flash_timeout").write_text("1280000\n", encoding="utf-8")
            (other / "brightness").write_text("0\n", encoding="utf-8")
            (vib / "brightness").write_text("0\n", encoding="utf-8")
            (rgb / "brightness").write_text("0\n", encoding="utf-8")
            (rgb / "max_brightness").write_text("511\n", encoding="utf-8")
            (rgb / "multi_index").write_text("red green blue\n", encoding="utf-8")
            (rgb / "multi_intensity").write_text("0 0 0\n", encoding="utf-8")

            self.assertEqual(torch.find_sysfs_flash_led(leds), white)
            self.assertEqual(torch.find_sysfs_rgb_led(leds), rgb)
            self.assertEqual(torch.pct_to_sysfs_brightness(0, 255), 0)
            self.assertEqual(torch.pct_to_sysfs_brightness(50, 255), 128)
            self.assertEqual(torch.pct_to_sysfs_brightness(100, 255), 255)
            with self.assertRaises(ValueError):
                torch.pct_to_sysfs_brightness(101, 255)

            # Fail-safe shutoff on exception inside SysfsFlash context
            with self.assertRaises(RuntimeError):
                with torch.SysfsFlash(white) as sf:
                    st = sf.set_torch(50, 50)
                    self.assertEqual(st["brightness_raw"], 128)
                    self.assertEqual((white / "brightness").read_text(encoding="utf-8").strip(), "128")
                    raise RuntimeError("boom")
            self.assertEqual((white / "brightness").read_text(encoding="utf-8").strip(), "0")

            # Auto-select SysfsFlash when /dev/lwis-flash-lm3644 does not exist, and report rgb_led
            pidfile = pathlib.Path(td) / "torch.pid"
            missing_lwis = pathlib.Path(td) / "no-lwis"
            with mock.patch.object(torch, "DEFAULT_DEVICE", missing_lwis):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = torch.main(["--leds-sysfs", str(leds), "--pidfile", str(pidfile), "--json", "info"])
                self.assertEqual(rc, 0)
                info = json.loads(buf.getvalue())
                self.assertEqual(info["backend"], "sysfs")
                self.assertEqual(info["led_name"], "white:flash")
                self.assertEqual(info["max_brightness"], 255)
                self.assertEqual(info["max_flash_timeout"], 1280000)
                self.assertIn("rgb_led", info)
                self.assertEqual(info["rgb_led"]["led_name"], "rgb:status")
                self.assertEqual(info["rgb_led"]["max_brightness"], 511)

                # Explicit --device /dev/... forces LWISFlash even when sysfs flash LED exists
                args_lwis = torch.build_parser().parse_args(
                    ["--leds-sysfs", str(leds), "--device", "/dev/lwis-flash-lm3644", "info"]
                )
                self.assertIsInstance(torch._open_flash_backend(args_lwis), torch.LWISFlash)

                # `on --duration 0.02` turns LED on and extinguishes to 0 on exit
                buf_on = io.StringIO()
                with contextlib.redirect_stdout(buf_on):
                    rc_on = torch.main(
                        ["--leds-sysfs", str(leds), "--pidfile", str(pidfile), "--json", "on", "--brightness", "40", "--duration", "0.02"]
                    )
                self.assertEqual(rc_on, 0)
                on_out = json.loads(buf_on.getvalue())
                self.assertEqual(on_out["backend"], "sysfs")
                self.assertEqual(on_out["brightness_raw"], 102)
                self.assertEqual((white / "brightness").read_text(encoding="utf-8").strip(), "0")
                self.assertFalse(pidfile.exists())

                # `blink` completes cleanly and leaves brightness=0
                rc_bl = torch.main(
                    ["--leds-sysfs", str(leds), "--pidfile", str(pidfile), "blink", "--count", "2", "--on-ms", "1", "--off-ms", "1", "--brightness", "25"]
                )
                self.assertEqual(rc_bl, 0)
                self.assertEqual((white / "brightness").read_text(encoding="utf-8").strip(), "0")

                # `off` forces brightness=0 even without an active holder
                (white / "brightness").write_text("200\n", encoding="utf-8")
                rc_off = torch.main(["--leds-sysfs", str(leds), "--pidfile", str(pidfile), "off"])
                self.assertEqual(rc_off, 0)
                self.assertEqual((white / "brightness").read_text(encoding="utf-8").strip(), "0")

    def test_rgb_status_led_scaling_ordering_and_cli(self) -> None:
        import contextlib
        import io
        import json

        with tempfile.TemporaryDirectory() as td:
            leds = pathlib.Path(td) / "leds"
            rgb = leds / "rgb:status"
            rgb.mkdir(parents=True)
            (rgb / "brightness").write_text("0\n", encoding="utf-8")
            (rgb / "max_brightness").write_text("511\n", encoding="utf-8")
            (rgb / "multi_index").write_text("red green blue\n", encoding="utf-8")
            (rgb / "multi_intensity").write_text("0 0 0\n", encoding="utf-8")

            # Set via space-separated R G B (0..255 -> 0..511), verifying multi_intensity written before brightness
            writes: list[tuple[str, str]] = []
            orig_write_text = pathlib.Path.write_text

            def _track_write(self_p: pathlib.Path, data: str, *a, **kw):
                writes.append((self_p.name, data.strip()))
                return orig_write_text(self_p, data, *a, **kw)

            buf = io.StringIO()
            from unittest import mock

            with mock.patch.object(pathlib.Path, "write_text", _track_write):
                with contextlib.redirect_stdout(buf):
                    rc = torch.main(["--leds-sysfs", str(leds), "--json", "rgb", "set", "255", "0", "128"])
            self.assertEqual(rc, 0)
            self.assertEqual(writes, [("multi_intensity", "511 0 257"), ("brightness", "511")])
            res = json.loads(buf.getvalue())
            self.assertEqual(res["multi_intensity"], [511, 0, 257])
            self.assertEqual(res["brightness"], 511)
            self.assertEqual((rgb / "multi_intensity").read_text(encoding="utf-8").strip(), "511 0 257")
            self.assertEqual((rgb / "brightness").read_text(encoding="utf-8").strip(), "511")

            # Set via comma-separated R,G,B = 0,0,0 -> brightness MUST become 0
            rc0 = torch.main(["--leds-sysfs", str(leds), "rgb", "set", "0,0,0"])
            self.assertEqual(rc0, 0)
            self.assertEqual((rgb / "multi_intensity").read_text(encoding="utf-8").strip(), "0 0 0")
            self.assertEqual((rgb / "brightness").read_text(encoding="utf-8").strip(), "0")

            # Raw mode + custom multi_index channel order (blue green red)
            (rgb / "multi_index").write_text("blue green red\n", encoding="utf-8")
            rc_raw = torch.main(["--leds-sysfs", str(leds), "rgb", "set", "--raw", "10", "200", "511"])
            self.assertEqual(rc_raw, 0)
            self.assertEqual((rgb / "multi_intensity").read_text(encoding="utf-8").strip(), "511 200 10")
            self.assertEqual((rgb / "brightness").read_text(encoding="utf-8").strip(), "511")

            # `rgb info --json` reports current values
            buf_info = io.StringIO()
            with contextlib.redirect_stdout(buf_info):
                rc_info = torch.main(["--leds-sysfs", str(leds), "rgb", "info", "--json"])
            self.assertEqual(rc_info, 0)
            rinfo = json.loads(buf_info.getvalue())
            self.assertEqual(rinfo["multi_intensity"], [511, 200, 10])
            self.assertEqual(rinfo["brightness"], 511)

            # `rgb off` zeros multi_intensity and brightness
            rc_off = torch.main(["--leds-sysfs", str(leds), "rgb", "off"])
            self.assertEqual(rc_off, 0)
            self.assertEqual((rgb / "multi_intensity").read_text(encoding="utf-8").strip(), "0 0 0")
            self.assertEqual((rgb / "brightness").read_text(encoding="utf-8").strip(), "0")

            # Out-of-range channel rejected cleanly
            with self.assertRaises(ValueError):
                torch.scale_rgb_channels(256, 0, 0, 511)
            with self.assertRaises(ValueError):
                torch.scale_rgb_channels(512, 0, 0, 511, raw=True)

    def test_sysfs_torch_watchdog_failsafe_and_sighup_registration(self) -> None:
        import os
        import signal
        import time
        from unittest import mock

        if not hasattr(os, "fork"):
            self.skipTest("POSIX fork required for sysfs torch watchdog test")

        with tempfile.TemporaryDirectory() as td:
            leds = pathlib.Path(td) / "leds"
            white = leds / "white:flash"
            white.mkdir(parents=True)
            bright = white / "brightness"
            bright.write_text("0\n", encoding="utf-8")
            (white / "max_brightness").write_text("255\n", encoding="utf-8")

            # 1. Clean shutdown sending "OK" exits watchdog without touching brightness
            bright.write_text("128\n", encoding="utf-8")
            wd = torch.SysfsTorchWatchdog(white, duration=5.0)
            wd.start()
            self.assertIsNotNone(wd._pid)
            wd.stop(clean=True)
            self.assertIsNone(wd._pid)
            self.assertEqual(bright.read_text(encoding="utf-8").strip(), "128")

            # 2. Holder dying via SIGKILL (without sending "OK") causes watchdog to write "0"
            bright.write_text("0\n", encoding="utf-8")
            r_fd, w_fd = os.pipe()
            holder_pid = os.fork()
            if holder_pid == 0:
                try:
                    os.close(r_fd)
                    child_wd = torch.SysfsTorchWatchdog(white, duration=30.0)
                    child_wd.start()
                    bright.write_text("200\n", encoding="utf-8")
                    os.write(w_fd, b"1")
                    os.close(w_fd)
                    while True:
                        time.sleep(1.0)
                finally:
                    os._exit(0)
            os.close(w_fd)
            try:
                self.assertEqual(os.read(r_fd, 1), b"1")
            finally:
                os.close(r_fd)
            self.assertEqual(bright.read_text(encoding="utf-8").strip(), "200")
            os.kill(holder_pid, signal.SIGKILL)
            os.waitpid(holder_pid, 0)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if bright.read_text(encoding="utf-8").strip() == "0":
                    break
                time.sleep(0.02)
            self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")

            # 3. Duration expiry without "OK" causes watchdog to write "0", and stop() still reaps cleanly
            bright.write_text("150\n", encoding="utf-8")
            wd_to = torch.SysfsTorchWatchdog(white, duration=0.05, grace_s=0.05)
            wd_to.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if bright.read_text(encoding="utf-8").strip() == "0":
                    break
                time.sleep(0.02)
            self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
            wd_to.stop(clean=True)
            self.assertIsNone(wd_to._pid)

            # 4. SIGHUP is registered BEFORE brightness write in cmd_on and cmd_blink and cleanly shuts off LED
            if hasattr(signal, "SIGHUP"):
                pidfile = pathlib.Path(td) / "torch.pid"
                missing_lwis = pathlib.Path(td) / "no-lwis"
                orig_hup = signal.getsignal(signal.SIGHUP)
                seen_hup_during_set: list[object] = []
                orig_set_torch = torch.SysfsFlash.set_torch

                def _spy_set_torch(self_sf, l1: int, l2: int):
                    cur_hup = signal.getsignal(signal.SIGHUP)
                    seen_hup_during_set.append(cur_hup)
                    res = orig_set_torch(self_sf, l1, l2)
                    os.kill(os.getpid(), signal.SIGHUP)
                    return res

                with (
                    mock.patch.object(torch, "DEFAULT_DEVICE", missing_lwis),
                    mock.patch.object(torch.SysfsFlash, "set_torch", _spy_set_torch),
                ):
                    rc_on = torch.main(
                        ["--leds-sysfs", str(leds), "--pidfile", str(pidfile), "on", "--brightness", "30", "--duration", "10"]
                    )
                    self.assertEqual(rc_on, 0)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                    self.assertEqual(len(seen_hup_during_set), 1)
                    self.assertNotEqual(seen_hup_during_set[0], orig_hup)
                    self.assertEqual(signal.getsignal(signal.SIGHUP), orig_hup)

                    seen_hup_during_set.clear()
                    rc_bl = torch.main(
                        ["--leds-sysfs", str(leds), "--pidfile", str(pidfile), "blink", "--count", "3", "--on-ms", "10", "--off-ms", "10"]
                    )
                    self.assertEqual(rc_bl, 0)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                    self.assertEqual(len(seen_hup_during_set), 1)
                    self.assertNotEqual(seen_hup_during_set[0], orig_hup)
                    self.assertEqual(signal.getsignal(signal.SIGHUP), orig_hup)

            # 5. End-to-end `on --daemon` with SysfsFlash: returns cleanly without hanging pipes and SIGKILL extinguishes LED
            import json
            import subprocess

            daemon_pidfile = pathlib.Path(td) / "daemon.pid"
            bright.write_text("0\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BIN_DIR / "flashlight"),
                    "--device",
                    str(white),
                    "--pidfile",
                    str(daemon_pidfile),
                    "--json",
                    "on",
                    "--daemon",
                    "--brightness",
                    "40",
                    "--duration",
                    "30",
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            started = json.loads(proc.stdout.strip())
            self.assertEqual(started["status"], "started")
            daemon_pid = int(started["pid"])
            self.assertEqual(bright.read_text(encoding="utf-8").strip(), "102")
            try:
                os.kill(daemon_pid, signal.SIGKILL)
            finally:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if bright.read_text(encoding="utf-8").strip() == "0":
                        break
                    time.sleep(0.02)
            self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")

            # 6. Suspending `flashlight blink` during pulse 1 past the watchdog deadline
            # must extinguish the LED and refuse subsequent pulses after SIGCONT (even if
            # the resumed process is then SIGKILLed).
            if hasattr(signal, "SIGSTOP") and hasattr(signal, "SIGCONT"):
                # Direct watchdog API check: once expired, set_brightness(>0) is rejected.
                bright.write_text("0\n", encoding="utf-8")
                wd_exp = torch.SysfsTorchWatchdog(white, duration=0.05, grace_s=0.05)
                wd_exp.start()
                wd_exp.set_brightness(51)
                self.assertEqual(bright.read_text(encoding="utf-8").strip(), "51")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if bright.read_text(encoding="utf-8").strip() == "0":
                        break
                    time.sleep(0.02)
                self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                with self.assertRaises(TimeoutError):
                    wd_exp.set_brightness(51)
                self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                wd_exp.stop(clean=True)

                # End-to-end CLI blink: SIGSTOP during pulse 1 until watchdog zeroes brightness,
                # then SIGCONT must reject pulse 2 and never write 51 back to sysfs.
                blink_pidfile = pathlib.Path(td) / "blink.pid"
                bright.write_text("0\n", encoding="utf-8")
                bproc = subprocess.Popen(
                    [
                        sys.executable,
                        str(BIN_DIR / "flashlight"),
                        "--device",
                        str(white),
                        "--pidfile",
                        str(blink_pidfile),
                        "blink",
                        "--count",
                        "2",
                        "--on-ms",
                        "150",
                        "--off-ms",
                        "50",
                        "--brightness",
                        "20",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    lit_deadline = time.monotonic() + 3.0
                    while time.monotonic() < lit_deadline:
                        if bright.read_text(encoding="utf-8").strip() == "51":
                            break
                        time.sleep(0.01)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "51")
                    os.kill(bproc.pid, signal.SIGSTOP)
                    exp_deadline = time.monotonic() + 3.0
                    while time.monotonic() < exp_deadline:
                        if bright.read_text(encoding="utf-8").strip() == "0":
                            break
                        time.sleep(0.02)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                    os.kill(bproc.pid, signal.SIGCONT)
                    saw_nonzero = False
                    wait_deadline = time.monotonic() + 3.0
                    while time.monotonic() < wait_deadline:
                        sample = bright.read_text(encoding="utf-8").strip()
                        if sample and sample != "0":
                            saw_nonzero = True
                        if bproc.poll() is not None:
                            break
                        time.sleep(0.005)
                    out_s, err_s = bproc.communicate(timeout=3.0)
                    self.assertFalse(saw_nonzero, msg=f"brightness went non-zero after watchdog expiry (out={out_s!r}, err={err_s!r})")
                    self.assertNotEqual(bproc.returncode, 0, msg="expected non-zero exit after watchdog expiry")
                    self.assertIn("watchdog expired", err_s)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                finally:
                    if bproc.poll() is None:
                        try:
                            os.kill(bproc.pid, signal.SIGCONT)
                        except OSError:
                            pass
                        bproc.kill()
                        bproc.wait(timeout=2.0)

                # 7. Pausing the watchdog between blink pulses, letting the holder queue the next SET,
                # killing the holder, running `off`, and resuming the watchdog must:
                #   (a) serialize `off` behind watchdog cleanup (never report success while paused), and
                #   (b) discard the queued SET when the holder pipe closed (never writing 51 again).
                wd_race_pidfile = pathlib.Path(td) / "wd_race.pid"
                bright.write_text("0\n", encoding="utf-8")
                bproc2 = subprocess.Popen(
                    [
                        sys.executable,
                        str(BIN_DIR / "flashlight"),
                        "--device",
                        str(white),
                        "--pidfile",
                        str(wd_race_pidfile),
                        "blink",
                        "--count",
                        "2",
                        "--on-ms",
                        "80",
                        "--off-ms",
                        "120",
                        "--brightness",
                        "20",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                wd_pid: int | None = None
                try:
                    # Wait for pulse 1 to light (51) and discover watchdog child PID via /proc.
                    dl1 = time.monotonic() + 3.0
                    while time.monotonic() < dl1:
                        if bright.read_text(encoding="utf-8").strip() == "51":
                            break
                        time.sleep(0.005)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "51")
                    for proc_entry in pathlib.Path("/proc").iterdir():
                        if not proc_entry.name.isdigit():
                            continue
                        try:
                            st_txt = (proc_entry / "status").read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            continue
                        if f"\nPPid:\t{bproc2.pid}\n" in st_txt:
                            wd_pid = int(proc_entry.name)
                            break
                    self.assertIsNotNone(wd_pid, "could not locate SysfsTorchWatchdog child PID")
                    assert wd_pid is not None

                    # Wait for pulse 1 to turn off (entering off_ms gap between pulses).
                    dl2 = time.monotonic() + 3.0
                    while time.monotonic() < dl2:
                        if bright.read_text(encoding="utf-8").strip() == "0":
                            break
                        time.sleep(0.005)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")

                    # Pause watchdog, let holder queue pulse 2's `SET 51\n`, then SIGKILL holder.
                    os.kill(wd_pid, signal.SIGSTOP)
                    time.sleep(0.20)
                    os.kill(bproc2.pid, signal.SIGKILL)
                    bproc2.wait(timeout=2.0)

                    # Start `flashlight off`: must wait behind paused watchdog cleanup (not exit early).
                    off_proc = subprocess.Popen(
                        [
                            sys.executable,
                            str(BIN_DIR / "flashlight"),
                            "--device",
                            str(white),
                            "--pidfile",
                            str(wd_race_pidfile),
                            "off",
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        time.sleep(0.15)
                        self.assertIsNone(off_proc.poll(), "flashlight off returned before paused watchdog cleaned up")

                        # Resume watchdog and monitor brightness continuously until `off` finishes:
                        # queued `SET 51` must be discarded and brightness must NEVER become non-zero.
                        os.kill(wd_pid, signal.SIGCONT)
                        saw_relight = False
                        dl3 = time.monotonic() + 3.0
                        while time.monotonic() < dl3:
                            sample = bright.read_text(encoding="utf-8").strip()
                            if sample and sample != "0":
                                saw_relight = True
                            if off_proc.poll() is not None:
                                break
                            time.sleep(0.002)
                        off_out, off_err = off_proc.communicate(timeout=3.0)
                        self.assertEqual(off_proc.returncode, 0, msg=f"off failed: {off_out!r} {off_err!r}")
                        self.assertFalse(saw_relight, "queued SET relit LED after holder died and off ran")
                        self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                    finally:
                        if off_proc.poll() is None:
                            off_proc.kill()
                            off_proc.wait(timeout=2.0)
                finally:
                    if wd_pid is not None:
                        try:
                            os.kill(wd_pid, signal.SIGCONT)
                        except OSError:
                            pass
                    if bproc2.poll() is None:
                        bproc2.kill()
                        bproc2.wait(timeout=2.0)
                    for pipe in (bproc2.stdout, bproc2.stderr):
                        if pipe is not None:
                            pipe.close()

                # 8. Watchdog lock and LED holder stop mechanism must depend solely on the resolved
                # LED and one fixed runtime directory (never --pidfile):
                #   (a) `on --duration 0 --pidfile a.pid` stopped cleanly by `off --pidfile b.pid`
                #   (b) `off --pidfile b.pid` still waits behind a paused watchdog from `a.pid`
                self.assertEqual(
                    torch._watchdog_lock_path(pathlib.Path("/sys/class/leds/white:flash")),
                    torch._watchdog_lock_path(pathlib.Path("/sys/class/leds/white:flash/")),
                )
                pid_dir_a = pathlib.Path(td) / "pid_a"
                pid_dir_b = pathlib.Path(td) / "pid_b"
                pid_dir_a.mkdir()
                pid_dir_b.mkdir()
                bright.write_text("0\n", encoding="utf-8")
                indef_proc = subprocess.Popen(
                    [
                        sys.executable,
                        str(BIN_DIR / "flashlight"),
                        "--device",
                        str(white),
                        "--pidfile",
                        str(pid_dir_a / "a.pid"),
                        "on",
                        "--duration",
                        "0",
                        "--brightness",
                        "20",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    dl_lit = time.monotonic() + 3.0
                    while time.monotonic() < dl_lit:
                        if bright.read_text(encoding="utf-8").strip() == "51":
                            break
                        time.sleep(0.005)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "51")
                    off_res = subprocess.run(
                        [
                            sys.executable,
                            str(BIN_DIR / "flashlight"),
                            "--device",
                            str(white),
                            "--pidfile",
                            str(pid_dir_b / "b.pid"),
                            "--json",
                            "off",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=4.0,
                        check=False,
                    )
                    self.assertEqual(off_res.returncode, 0, msg=f"{off_res.stdout!r} {off_res.stderr!r}")
                    self.assertTrue(json.loads(off_res.stdout.strip())["stopped_holder"])
                    indef_proc.wait(timeout=3.0)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                finally:
                    if indef_proc.poll() is None:
                        indef_proc.kill()
                        indef_proc.wait(timeout=2.0)
                    for pipe in (indef_proc.stdout, indef_proc.stderr):
                        if pipe is not None:
                            pipe.close()

                # Three-pidfile replacement handoff: holder A exits and replacement holder B
                # (using a different pidfile) acquires the LED lock while `off` (using a third
                # pidfile) is waiting for the lock. `off` MUST re-discover and stop holder B
                # within the same deadline and leave brightness at "0".
                import contextlib
                import io
                from unittest import mock

                pid_dir_c = pathlib.Path(td) / "pid_c"
                pid_dir_c.mkdir()
                holder_a = subprocess.Popen(
                    [
                        sys.executable,
                        str(BIN_DIR / "flashlight"),
                        "--device",
                        str(white),
                        "--pidfile",
                        str(pid_dir_a / "a2.pid"),
                        "on",
                        "--duration",
                        "0",
                        "--brightness",
                        "20",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                holder_b: subprocess.Popen[str] | None = None
                try:
                    dl_a = time.monotonic() + 3.0
                    while time.monotonic() < dl_a and bright.read_text(encoding="utf-8").strip() != "51":
                        time.sleep(0.005)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "51")

                    real_kill = torch.os.kill
                    handoff_done = False

                    def _kill_then_spawn_replacement(pid: int, sig: int) -> None:
                        nonlocal holder_b, handoff_done
                        real_kill(pid, sig)
                        if not handoff_done and pid == holder_a.pid:
                            handoff_done = True
                            holder_a.wait(timeout=3.0)
                            holder_b = subprocess.Popen(
                                [
                                    sys.executable,
                                    str(BIN_DIR / "flashlight"),
                                    "--device",
                                    str(white),
                                    "--pidfile",
                                    str(pid_dir_b / "b2.pid"),
                                    "on",
                                    "--duration",
                                    "0",
                                    "--brightness",
                                    "20",
                                ],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                            )
                            dl_b = time.monotonic() + 3.0
                            while time.monotonic() < dl_b:
                                entry = torch._read_pidfile_entry(torch._watchdog_lock_path(white))
                                if entry is not None and entry[0] == holder_b.pid and bright.read_text(encoding="utf-8").strip() == "51":
                                    break
                                time.sleep(0.005)
                            self.assertEqual(bright.read_text(encoding="utf-8").strip(), "51")

                    off_args = torch.build_parser().parse_args(
                        [
                            "--device",
                            str(white),
                            "--pidfile",
                            str(pid_dir_c / "c.pid"),
                            "--json",
                            "off",
                        ]
                    )
                    out_buf = io.StringIO()
                    real_wd_lock = torch._watchdog_cleanup_lock

                    def _wd_lock_with_ci_headroom(lock_path, *, timeout_s: float = 2.0, stop_holders: bool = False):
                        return real_wd_lock(lock_path, timeout_s=max(timeout_s, 5.0), stop_holders=stop_holders)

                    with (
                        mock.patch.object(torch.os, "kill", side_effect=_kill_then_spawn_replacement),
                        mock.patch.object(torch, "_watchdog_cleanup_lock", side_effect=_wd_lock_with_ci_headroom),
                    ):
                        with contextlib.redirect_stdout(out_buf):
                            rc_off = torch.cmd_off(off_args)
                    self.assertEqual(rc_off, 0)
                    self.assertTrue(handoff_done)
                    self.assertTrue(json.loads(out_buf.getvalue().strip())["stopped_holder"])
                    assert holder_b is not None
                    holder_b.wait(timeout=3.0)
                    self.assertEqual(bright.read_text(encoding="utf-8").strip(), "0")
                finally:
                    for proc in (holder_a, holder_b):
                        if proc is None:
                            continue
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        for pipe in (proc.stdout, proc.stderr):
                            if pipe is not None:
                                pipe.close()

    def test_dynamic_lwis_flash_discovery_and_device_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_dev = pathlib.Path(td)

            # Empty /dev falls back to DEFAULT_DEVICE (/dev/lwis-flash-lm3644)
            self.assertEqual(torch.discover_flash_devices(fake_dev), [])
            self.assertEqual(torch.resolve_flash_device(None, dev_dir=fake_dev), torch.DEFAULT_DEVICE)

            # Ignores non-flash LWIS nodes and picks first sorted /dev/lwis-flash-* when lm3644 is absent
            (fake_dev / "lwis-tof-tarasque").write_text("", encoding="utf-8")
            (fake_dev / "lwis-sensor-0").write_text("", encoding="utf-8")
            flash_zeta = fake_dev / "lwis-flash-zeta"
            flash_alpha = fake_dev / "lwis-flash-alpha"
            flash_zeta.write_text("", encoding="utf-8")
            flash_alpha.write_text("", encoding="utf-8")

            self.assertEqual(torch.discover_flash_devices(fake_dev), [flash_alpha, flash_zeta])
            self.assertEqual(torch.resolve_flash_device(None, dev_dir=fake_dev), flash_alpha)

            # Prefers lwis-flash-lm3644 over alphabetically earlier lwis-flash-* nodes
            flash_lm3644 = fake_dev / "lwis-flash-lm3644"
            flash_lm3644.write_text("", encoding="utf-8")
            self.assertEqual(torch.discover_flash_devices(fake_dev), [flash_lm3644, flash_alpha, flash_zeta])
            self.assertEqual(torch.resolve_flash_device(None, dev_dir=fake_dev), flash_lm3644)

            # Explicit --device override always wins over discovery
            custom = pathlib.Path("/dev/lwis-flash-custom")
            self.assertEqual(torch.resolve_flash_device(str(custom), dev_dir=fake_dev), custom)

    def test_status_and_info_report_discovered_device_and_lwis_status(self) -> None:
        opened_devices: list[pathlib.Path] = []

        class FakeFlash:
            def __init__(self, dev: pathlib.Path) -> None:
                self.device = dev
                self.chip_id = 0x04

            def __enter__(self) -> "FakeFlash":
                opened_devices.append(self.device)
                return self

            def __exit__(self, *args) -> None:
                pass

            def get_device_info(self) -> dict[str, object]:
                return {"device_id": 7, "device_type": 3, "name": "flash-lm3644"}

            def device_enable(self) -> None:
                pass

            def read_regs(self, regs: list[int]) -> dict[int, int]:
                vals = {r: 0 for r in regs}
                vals[torch.LM3644_REG_DEVICE_ID] = 0x04
                return vals

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_dev = root / "dev"
            fake_lwis = root / "sys_module_lwis"
            fake_dev.mkdir()
            fake_lwis.mkdir()
            pidfile = root / "torch.pid"

            # Verify fallback discovery + status/info JSON and human output
            alt_flash = fake_dev / "lwis-flash-alt"
            alt_flash.write_text("", encoding="utf-8")

            with (
                mock.patch.object(torch, "DEFAULT_DEV_DIR", fake_dev),
                mock.patch.object(torch, "DEFAULT_LWIS_SYSFS", fake_lwis),
                mock.patch.object(torch, "LWISFlash", FakeFlash),
            ):
                for argv in (
                    ["--pidfile", str(pidfile), "--json", "status"],
                    ["--pidfile", str(pidfile), "status", "--json"],
                    ["--pidfile", str(pidfile), "--json", "info"],
                ):
                    with self.subTest(argv=argv):
                        out_buf = io.StringIO()
                        with contextlib.redirect_stdout(out_buf):
                            rc = torch.main(argv)
                        self.assertEqual(rc, 0)
                        data = json.loads(out_buf.getvalue())
                        self.assertEqual(data["device"], str(alt_flash))
                        self.assertTrue(data["device_present"])
                        self.assertEqual(data["discovered_devices"], [str(alt_flash)])
                        self.assertTrue(data["lwis_loaded"])
                        self.assertTrue(data["ready"])
                        self.assertEqual(data["chip_id"], 0x04)
                        self.assertEqual(data["chip_name"], "LM3644TT")
                        self.assertEqual(data["lwis"]["name"], "flash-lm3644")
                        self.assertFalse(data["pidfile_active"])

                # Human output includes discovered path and LWIS driver status
                human_buf = io.StringIO()
                with contextlib.redirect_stdout(human_buf):
                    rc_human = torch.main(["--pidfile", str(pidfile), "status"])
                self.assertEqual(rc_human, 0)
                self.assertIn(str(alt_flash), human_buf.getvalue())
                self.assertIn("LWIS:", human_buf.getvalue())
                self.assertIn("loaded", human_buf.getvalue())

                # Explicit --device override is honored even when /dev/lwis-flash-lm3644 exists
                lm3644 = fake_dev / "lwis-flash-lm3644"
                lm3644.write_text("", encoding="utf-8")
                opened_devices.clear()
                override_buf = io.StringIO()
                with contextlib.redirect_stdout(override_buf):
                    rc_ov = torch.main(["--device", "/dev/lwis-flash-override", "--pidfile", str(pidfile), "--json", "info"])
                self.assertEqual(rc_ov, 0)
                self.assertEqual(opened_devices, [pathlib.Path("/dev/lwis-flash-override")])
                self.assertEqual(json.loads(override_buf.getvalue())["device"], "/dev/lwis-flash-override")

            # Missing flash node returns exit 1 with structured JSON including lwis_loaded=False
            fake_lwis.rmdir()
            missing_dev = root / "empty_dev"
            missing_dev.mkdir()
            with (
                mock.patch.object(torch, "DEFAULT_DEV_DIR", missing_dev),
                mock.patch.object(torch, "DEFAULT_DEVICE", missing_dev / "lwis-flash-lm3644"),
                mock.patch.object(torch, "DEFAULT_LWIS_SYSFS", fake_lwis),
            ):
                missing_buf = io.StringIO()
                with contextlib.redirect_stdout(missing_buf):
                    rc_missing = torch.main(["--pidfile", str(pidfile), "--json", "status"])
                self.assertEqual(rc_missing, 1)
                missing_data = json.loads(missing_buf.getvalue())
                self.assertFalse(missing_data["device_present"])
                self.assertFalse(missing_data["lwis_loaded"])
                self.assertFalse(missing_data["ready"])

            # Help text must be multi-device (no Pixel 6-only wording)
            help_text = torch.build_parser().format_help()
            self.assertNotIn("Pixel 6", help_text)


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
            drv_p9221 = root / "drivers" / "p9221"
            drv_p9221.mkdir(parents=True)
            os.symlink(drv_p9221, p9221 / "driver")

            st = qi.collect_status(wpsy, bpsy, p9221)
            self.assertTrue(st["driver_present"])
            self.assertEqual(st["backend"], "p9221")
            self.assertTrue(st["rtx_supported"])
            self.assertEqual(st["controller_driver"], "p9221")
            self.assertTrue(st["rtx"]["supported"])
            self.assertEqual(st["rx"]["fw_rev"], "1234")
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
            self.assertTrue(st2["rtx"]["supported"])
            st3 = qi.set_rtx(False, wireless_psy=wpsy, battery_psy=bpsy, p9221_dir=p9221, settle_s=0)
            self.assertFalse(st3["rtx"]["enabled"])

    def test_qcom_power_supply_discovery_rx_only_and_enodata_resilience(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            psy = pathlib.Path(td) / "power_supply"
            wls = psy / "qcom-battmgr-wls"
            bat = psy / "qcom-battmgr-bat"
            usb = psy / "qcom-battmgr-usb"
            for d in (wls, bat, usb):
                d.mkdir(parents=True)
            (usb / "type").write_text("USB\n", encoding="utf-8")
            (wls / "type").write_text("Wireless\n", encoding="utf-8")
            (wls / "online").write_text("1\n", encoding="utf-8")
            (wls / "present").write_text("1\n", encoding="utf-8")
            (wls / "voltage_now").write_text("9000000\n", encoding="utf-8")
            (wls / "current_now").write_text("1250000\n", encoding="utf-8")
            (wls / "temp").write_text("340\n", encoding="utf-8")
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "capacity").write_text("82\n", encoding="utf-8")

            self.assertEqual(qi.discover_wireless_psy(psy), wls)
            self.assertEqual(qi.discover_battery_psy(psy), bat)

            st = qi.collect_status(psy_sysfs=psy)
            self.assertTrue(st["driver_present"])
            self.assertEqual(st["backend"], "power_supply")
            self.assertFalse(st["rtx_supported"])
            self.assertIsNone(st["p9221_sysfs"])
            self.assertEqual(st["battery_soc_pct"], 82)
            self.assertTrue(st["rx"]["online"])
            self.assertAlmostEqual(st["rx"]["voltage_v"], 9.0, places=3)
            self.assertAlmostEqual(st["rx"]["current_ma"], 1250.0, places=1)
            self.assertAlmostEqual(st["rx"]["temp_c"], 34.0, places=1)

            # RTX on/off must fail clearly on non-p9221 RX-only controllers
            with self.assertRaisesRegex(RuntimeError, "Renesas P9412"):
                qi.set_rtx(True, psy_sysfs=psy, settle_s=0)
            with self.assertRaisesRegex(RuntimeError, "Renesas P9412"):
                qi.set_rtx(False, psy_sysfs=psy, settle_s=0)

            # Python 3.13 -ENODATA / TypeError resilience in _read_text
            with mock.patch.object(pathlib.Path, "read_bytes", side_effect=TypeError("NoneType")):
                self.assertIsNone(qi._read_text(bat / "capacity"))
            with mock.patch.object(pathlib.Path, "read_bytes", side_effect=OSError(61, "No data available")):
                self.assertIsNone(qi._read_text(bat / "capacity"))

            # When `present` sysfs node is absent (e.g. Qualcomm qcom-battmgr-wls):
            # infer present=True when online=1, and present=None when online=0.
            (wls / "present").unlink()
            (wls / "online").write_text("1\n", encoding="utf-8")
            st_on = qi.collect_status(psy_sysfs=psy)
            self.assertTrue(st_on["rx"]["online"])
            self.assertIs(st_on["rx"]["present"], True)

            (wls / "online").write_text("0\n", encoding="utf-8")
            st_idle = qi.collect_status(psy_sysfs=psy)
            self.assertFalse(st_idle["rx"]["online"])
            self.assertIsNone(st_idle["rx"]["present"])

    def test_google_wlc_cps4041_discovery_telemetry_and_no_rtx_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wpsy = root / "wireless"
            bpsy = root / "battery"
            ctrl = root / "44-0030"
            drv_wlc = root / "drivers" / "google_wlc"
            for d in (wpsy, bpsy, ctrl, drv_wlc):
                d.mkdir(parents=True)

            os.symlink(ctrl, wpsy / "device")
            os.symlink(drv_wlc, ctrl / "driver")

            (wpsy / "online").write_text("1\n")
            (wpsy / "present").write_text("1\n")
            (wpsy / "voltage_now").write_text("9000000\n")
            (wpsy / "current_now").write_text("1250000\n")
            (wpsy / "temp").write_text("342\n")
            (bpsy / "capacity").write_text("80\n")

            # Live Pixel 10 Pro Fold (cps4041 / google_wlc) sysfs: NO `rtx` attribute.
            (ctrl / "qispec").write_text("Qi 2.0 MPP\n")
            (ctrl / "wpc_ready").write_text("1\n")
            (ctrl / "version").write_text("0x4041_v2.3\n")
            (ctrl / "rx_vertag").write_text("CPS4041_RX_01\n")
            (ctrl / "alignment").write_text("100\n")
            (ctrl / "operating_freq").write_text("360\n")
            (ctrl / "negopower").write_text("15000000\n")
            (ctrl / "maxpower").write_text("15000000\n")

            missing_fallback = root / "no_p9221"
            discovered = qi.discover_p9221_dir(wpsy, fallback=missing_fallback)
            self.assertEqual(discovered, ctrl.resolve())

            st = qi.collect_status(wpsy, bpsy)
            self.assertTrue(st["driver_present"])
            self.assertEqual(st["controller_driver"], "google_wlc")
            self.assertEqual(st["p9221_sysfs"], str(ctrl.resolve()))
            self.assertTrue(st["rx"]["online"])
            self.assertAlmostEqual(st["rx"]["voltage_v"], 9.0)
            self.assertAlmostEqual(st["rx"]["current_ma"], 1250.0)
            self.assertEqual(st["rx"]["qispec"], "Qi 2.0 MPP")
            self.assertEqual(st["rx"]["alignment"], 100)
            self.assertEqual(st["rx"]["operating_freq_khz"], 360)
            self.assertEqual(st["rx"]["negotiated_power"], "15000000")
            self.assertEqual(st["rx"]["max_power"], "15000000")
            self.assertEqual(st["rx"]["fw_rev"], "0x4041_v2.3")
            self.assertFalse(st["rtx"]["supported"])
            self.assertFalse(st["rtx"]["enabled"])
            self.assertIsNone(st["rtx"]["status"])
            self.assertIsNone(st["rtx"]["err"])
            self.assertFalse(st["rtx"]["connected"])

            # Fallback from `version` -> `rx_vertag` when `version` is absent.
            (ctrl / "version").unlink()
            st_vertag = qi.collect_status(wpsy, bpsy, ctrl)
            self.assertEqual(st_vertag["rx"]["fw_rev"], "CPS4041_RX_01")

            # Discoverable via any single non-rtx attribute (`qispec`, `wpc_ready`, `version`).
            for attr in ("qispec", "wpc_ready", "version"):
                with self.subTest(probe_attr=attr):
                    c_single = root / f"single_{attr}"
                    w_single = root / f"w_{attr}"
                    c_single.mkdir()
                    w_single.mkdir()
                    os.symlink(c_single, w_single / "device")
                    (c_single / attr).write_text("1\n")
                    self.assertEqual(qi.discover_p9221_dir(w_single, fallback=missing_fallback), c_single.resolve())

            # Both `rtx on` and `rtx off` raise clear RuntimeError when `rtx` sysfs does not exist.
            for enable in (True, False):
                with self.assertRaisesRegex(RuntimeError, "not supported"):
                    qi.set_rtx(enable, force=True, wireless_psy=wpsy, battery_psy=bpsy, p9221_dir=ctrl, settle_s=0)

            # CLI status output renders cleanly for google_wlc without rtx, and `rtx on` exits 1.
            out_buf = io.StringIO()
            with (
                mock.patch.object(qi, "DEFAULT_WIRELESS_PSY", wpsy),
                mock.patch.object(qi, "DEFAULT_BATTERY_PSY", bpsy),
                mock.patch.object(qi, "DEFAULT_P9221_FALLBACK", missing_fallback),
                contextlib.redirect_stdout(out_buf),
            ):
                self.assertEqual(qi.main(["status"]), 0)
            self.assertIn("google_wlc", out_buf.getvalue())
            self.assertIn("not supported on this controller", out_buf.getvalue())

            err_buf = io.StringIO()
            with (
                mock.patch.object(qi, "DEFAULT_WIRELESS_PSY", wpsy),
                mock.patch.object(qi, "DEFAULT_BATTERY_PSY", bpsy),
                mock.patch.object(qi, "DEFAULT_P9221_FALLBACK", missing_fallback),
                contextlib.redirect_stderr(err_buf),
            ):
                self.assertEqual(qi.main(["rtx", "on"]), 1)
            self.assertIn("not supported", err_buf.getvalue())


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

        # Sony Xperia 1 IV two-stage camera key codes (528=camera_focus, 212=camera_shutter)
        ev_cf_p = tr.feed_raw_event(30, 0, buttons.EV_KEY, 528, 1)
        assert ev_cf_p is not None and ev_cf_p["key"] == "camera_focus"
        ev_cf_r = tr.feed_raw_event(30, 120_000, buttons.EV_KEY, 528, 0)
        assert ev_cf_r is not None and ev_cf_r["key"] == "camera_focus" and ev_cf_r["press_type"] == "short_press"

        ev_cs_p = tr.feed_raw_event(31, 0, buttons.EV_KEY, 212, 1)
        assert ev_cs_p is not None and ev_cs_p["key"] == "camera_shutter"
        ev_cs_r = tr.feed_raw_event(32, 200_000, buttons.EV_KEY, 212, 0)
        assert ev_cs_r is not None and ev_cs_r["key"] == "camera_shutter" and ev_cs_r["press_type"] == "long_press"

    def test_multi_device_discovery_and_concurrent_select_stream(self) -> None:
        import contextlib
        import io
        import json
        import os
        import struct
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sys_in = root / "sys_input"
            dev_in = root / "dev_input"
            sys_in.mkdir()
            dev_in.mkdir()

            def _add_ev(ev_name: str, dev_label: str) -> pathlib.Path:
                d = sys_in / ev_name / "device"
                d.mkdir(parents=True)
                (d / "name").write_text(f"{dev_label}\n", encoding="utf-8")
                node = dev_in / ev_name
                node.write_bytes(b"")
                return node

            n0 = _add_ev("event0", "pmic_pwrkey")
            n1 = _add_ev("event1", "pmic_resin")
            n2 = _add_ev("event2", "gpio-keys")
            _add_ev("event3", "synaptics_dsx_touch")
            n10 = _add_ev("event10", "pon_pwrkey")

            found = buttons.find_button_devices(sys_in, dev_in)
            self.assertEqual(found, [(n0, "pmic_pwrkey"), (n1, "pmic_resin"), (n2, "gpio-keys"), (n10, "pon_pwrkey")])

            # Backwards-compatible find_gpio_keys_device still works for Pixel gpio_keys
            n4 = _add_ev("event4", "gpio_keys")
            self.assertEqual(buttons.find_gpio_keys_device(sys_in, dev_in), n4)

            # `info --json` preserves both `device` and `devices`
            buf_info = io.StringIO()
            with mock.patch.object(buttons, "find_button_devices", return_value=[(n0, "pmic_pwrkey"), (n2, "gpio-keys")]):
                with contextlib.redirect_stdout(buf_info):
                    rc_info = buttons.main(["--json", "info"])
            self.assertEqual(rc_info, 0)
            info = json.loads(buf_info.getvalue())
            self.assertEqual(info["device"], str(n0))
            self.assertEqual(len(info["devices"]), 2)
            self.assertEqual(info["devices"][1]["name"], "gpio-keys")

            # Verify parser accepts Xperia camera key choices
            parsed = buttons.build_parser().parse_args(["wait", "--key", "camera_shutter", "--timeout", "1"])
            self.assertEqual(parsed.key, "camera_shutter")

            # Concurrent select across 3 FIFOs (POSIX): camera_focus ignored, camera_shutter triggers wait!
            if hasattr(os, "mkfifo"):
                f0 = root / "ev0.fifo"
                f1 = root / "ev1.fifo"
                f2 = root / "ev2.fifo"
                for fp in (f0, f1, f2):
                    os.mkfifo(fp)
                w0 = os.open(str(f0), os.O_RDWR | os.O_NONBLOCK)
                w1 = os.open(str(f1), os.O_RDWR | os.O_NONBLOCK)
                w2 = os.open(str(f2), os.O_RDWR | os.O_NONBLOCK)
                try:
                    # Write camera_focus (528) then camera_shutter (212) on f2, plus power (116) on f0
                    os.write(
                        w2,
                        struct.pack(buttons.INPUT_EVENT_FMT, 100, 0, buttons.EV_KEY, 528, 1)
                        + struct.pack(buttons.INPUT_EVENT_FMT, 100, 50_000, buttons.EV_KEY, 528, 0)
                        + struct.pack(buttons.INPUT_EVENT_FMT, 100, 100_000, buttons.EV_KEY, 212, 1)
                        + struct.pack(buttons.INPUT_EVENT_FMT, 100, 250_000, buttons.EV_KEY, 212, 0),
                    )
                    buf_w = io.StringIO()
                    with contextlib.redirect_stdout(buf_w):
                        rc_w = buttons._stream_events(
                            [f0, f1, f2],
                            long_press_ms=1000,
                            duration_s=1.0,
                            wait_key="camera_shutter",
                            as_json=True,
                        )
                    self.assertEqual(rc_w, 0)
                    ev = json.loads(buf_w.getvalue().strip())
                    self.assertEqual(ev["key"], "camera_shutter")
                    self.assertEqual(ev["press_type"], "short_press")
                    self.assertEqual(ev["device"], str(f2))
                finally:
                    for fd in (w0, w1, w2):
                        os.close(fd)

    def test_per_fd_button_tracker_isolates_simultaneous_presses(self) -> None:
        import contextlib
        import io
        import json
        import os
        import struct
        import threading

        if not hasattr(os, "mkfifo"):
            self.skipTest("POSIX mkfifo required")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            f0 = root / "ev0.fifo"
            f1 = root / "ev1.fifo"
            os.mkfifo(f0)
            os.mkfifo(f1)
            w0 = os.open(str(f0), os.O_RDWR | os.O_NONBLOCK)
            w1 = os.open(str(f1), os.O_RDWR | os.O_NONBLOCK)
            try:
                two_presses = threading.Event()

                class _SignalingStringIO(io.StringIO):
                    def __init__(self) -> None:
                        super().__init__()
                        self._lines = 0

                    def write(self, s: str) -> int:
                        n = super().write(s)
                        self._lines += s.count("\n")
                        if self._lines >= 2:
                            two_presses.set()
                        return n

                # Both devices press the same key code (116 = power) at different timestamps
                os.write(w0, struct.pack(buttons.INPUT_EVENT_FMT, 10, 0, buttons.EV_KEY, 116, 1))
                os.write(w1, struct.pack(buttons.INPUT_EVENT_FMT, 10, 500_000, buttons.EV_KEY, 116, 1))

                def _emit_releases() -> None:
                    if two_presses.wait(timeout=1.0):
                        os.write(w0, struct.pack(buttons.INPUT_EVENT_FMT, 11, 200_000, buttons.EV_KEY, 116, 0))
                        os.write(w1, struct.pack(buttons.INPUT_EVENT_FMT, 11, 300_000, buttons.EV_KEY, 116, 0))

                writer = threading.Thread(target=_emit_releases, daemon=True)
                writer.start()
                buf = _SignalingStringIO()
                with contextlib.redirect_stdout(buf):
                    rc = buttons._stream_events(
                        [f0, f1],
                        long_press_ms=1000,
                        duration_s=2.0,
                        max_events=4,
                        as_json=True,
                    )
                writer.join(timeout=1.0)
                self.assertEqual(rc, 0)

                events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
                releases = {ev["device"]: ev for ev in events if ev["action"] == "release"}
                self.assertEqual(set(releases.keys()), {str(f0), str(f1)})
                # f0 held 10.0s -> 11.2s = 1200ms (long_press), unaffected by f1's press at 10.5s
                self.assertAlmostEqual(releases[str(f0)]["duration_ms"], 1200.0, places=1)
                self.assertEqual(releases[str(f0)]["press_type"], "long_press")
                # f1 held 10.5s -> 11.3s = 800ms (short_press), unaffected by f0's release
                self.assertAlmostEqual(releases[str(f1)]["duration_ms"], 800.0, places=1)
                self.assertEqual(releases[str(f1)]["press_type"], "short_press")
            finally:
                os.close(w0)
                os.close(w1)

    def _make_fake_input(
        self,
        sysfs: pathlib.Path,
        dev_dir: pathlib.Path,
        event_name: str,
        dev_name: str,
        *,
        ev_cap: str | None = None,
        key_cap: str | None = None,
    ) -> pathlib.Path:
        ev_dir = sysfs / event_name / "device"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "name").write_text(f"{dev_name}\n", encoding="utf-8")
        if ev_cap is not None or key_cap is not None:
            cap_dir = ev_dir / "capabilities"
            cap_dir.mkdir(parents=True, exist_ok=True)
            if ev_cap is not None:
                (cap_dir / "ev").write_text(f"{ev_cap}\n", encoding="utf-8")
            if key_cap is not None:
                (cap_dir / "key").write_text(f"{key_cap}\n", encoding="utf-8")
        dev_node = dev_dir / event_name
        dev_node.write_text("", encoding="utf-8")
        return dev_node

    def test_find_button_devices_prefers_gpio_keys_and_discovers_pmic_and_fallback(self) -> None:
        # 64-bit capability words for KEY_VOLUMEDOWN(114), KEY_VOLUMEUP(115), KEY_POWER(116)
        key_power = f"{1 << (116 - 64):x} 0"
        key_vol = f"{(1 << (114 - 64)) | (1 << (115 - 64)):x} 0"
        key_all = f"{(1 << (114 - 64)) | (1 << (115 - 64)) | (1 << (116 - 64)):x} 0"

        # 1. Exact `gpio_keys` is preferred first over PMIC devices and suppresses Tier-2 fallback devices.
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys_input"
            dev_dir = root / "dev_input"
            sysfs.mkdir()
            dev_dir.mkdir()

            d_pmic = self._make_fake_input(sysfs, dev_dir, "event0", "da9188-onkey", ev_cap="3", key_cap=key_power)
            d_hall = self._make_fake_input(sysfs, dev_dir, "event1", "gpio-keys-hall", ev_cap="21", key_cap="0")
            d_gpio = self._make_fake_input(sysfs, dev_dir, "event2", "gpio_keys", ev_cap="3", key_cap=key_all)
            self._make_fake_input(sysfs, dev_dir, "event3", "USB Keyboard", ev_cap="120013", key_cap=key_all)

            devs = buttons.find_button_devices(sysfs, dev_input=dev_dir, word_bits=64)
            self.assertEqual(devs, [(d_gpio, "gpio_keys"), (d_pmic, "da9188-onkey")])
            self.assertNotIn(d_hall, [p for p, _ in devs])
            self.assertEqual(buttons.find_gpio_keys_device(sysfs, dev_input=dev_dir), d_gpio)

        # 2. Portable standard names without `gpio_keys` (`gpio-keys`, `pmic_pwrkey`, `pmic_resin`, `s2mpg*`, `max77779*`)
        for name in ("gpio-keys", "pmic_pwrkey", "pmic_resin", "s2mpg14-keys", "da9188-pwrkey", "max77779-keys"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td)
                sysfs = root / "sys_input"
                dev_dir = root / "dev_input"
                sysfs.mkdir()
                dev_dir.mkdir()
                d_dev = self._make_fake_input(sysfs, dev_dir, "event0", name)
                self.assertEqual(buttons.find_button_devices(sysfs, dev_input=dev_dir, word_bits=64), [(d_dev, name)])

        # 3. Fallback by KEY_POWER / KEY_VOLUMEUP / KEY_VOLUMEDOWN when no known name matches.
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys_input"
            dev_dir = root / "dev_input"
            sysfs.mkdir()
            dev_dir.mkdir()

            self._make_fake_input(sysfs, dev_dir, "event0", "HDMI Jack", ev_cap="21", key_cap="0")
            d_pwr = self._make_fake_input(sysfs, dev_dir, "event1", "Power Button", ev_cap="3", key_cap=key_power)
            d_vol = self._make_fake_input(sysfs, dev_dir, "event2", "lga-volume-pad", ev_cap="3", key_cap=key_vol)

            devs = buttons.find_button_devices(sysfs, dev_input=dev_dir, word_bits=64)
            self.assertEqual(devs, [(d_pwr, "Power Button"), (d_vol, "lga-volume-pad")])

    @unittest.skipIf(os.name != "posix", "FIFO evdev streaming test requires POSIX")
    def test_stream_events_watches_multiple_devices_and_cmd_info_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fifo_pwr = root / "event0"
            fifo_vol = root / "event1"
            os.mkfifo(fifo_pwr)
            os.mkfifo(fifo_vol)

            def _writer() -> None:
                # Open both FIFOs for write after reader opens them
                with open(fifo_pwr, "wb", buffering=0) as fp, open(fifo_vol, "wb", buffering=0) as fv:
                    fp.write(struct.pack(buttons.INPUT_EVENT_FMT, 100, 0, buttons.EV_KEY, 116, 1))
                    fp.write(struct.pack(buttons.INPUT_EVENT_FMT, 100, 200_000, buttons.EV_KEY, 116, 0))
                    fv.write(struct.pack(buttons.INPUT_EVENT_FMT, 101, 0, buttons.EV_KEY, 115, 1))
                    fv.write(struct.pack(buttons.INPUT_EVENT_FMT, 101, 100_000, buttons.EV_KEY, 115, 0))

            writer_thread = threading.Thread(target=_writer, daemon=True)
            writer_thread.start()
            stdout_buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(stdout_buf):
                    rc = buttons._stream_events(
                        [fifo_pwr, fifo_vol],
                        long_press_ms=1000,
                        duration_s=5.0,
                        max_events=4,
                        as_json=True,
                    )
            finally:
                writer_thread.join(timeout=5.0)

            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(events), 4)
            keys_seen = {(e["key"], e["action"]) for e in events}
            self.assertEqual(
                keys_seen,
                {("power", "press"), ("power", "release"), ("vol_up", "press"), ("vol_up", "release")},
            )

            # Verify cmd_info --json reports both `device` (primary) and `devices` (all).
            info_buf = io.StringIO()
            with (
                mock.patch.object(buttons, "find_button_devices", return_value=[fifo_pwr, fifo_vol]),
                mock.patch.object(buttons, "_read_device_name", return_value="da9188-onkey"),
                contextlib.redirect_stdout(info_buf),
            ):
                rc_info = buttons.main(["--json", "info"])
            self.assertEqual(rc_info, 0)
            info = json.loads(info_buf.getvalue())
            self.assertTrue(info["present"])
            self.assertEqual(info["device"], str(fifo_pwr))
            self.assertEqual(
                info["devices"],
                [
                    {"device": str(fifo_pwr), "name": "da9188-onkey"},
                    {"device": str(fifo_vol), "name": "da9188-onkey"},
                ],
            )


class TestBtInitService(unittest.TestCase):
    def test_bt_init_service_is_portable_across_pixel_6_and_10(self) -> None:
        raw = BT_INIT_SERVICE.read_bytes()
        self.assertNotIn(b"\r", raw, "CRLF detected in bt-init.service")
        text = raw.decode("utf-8")
        self.assertIn("[Unit]", text)
        self.assertNotIn("ConditionPathExists=/dev/ttySAC16", text)
        self.assertIn("ConditionPathExists=|/vendor/firmware/brcm/BCM.hcd", text)
        self.assertIn("ConditionPathExists=|/vendor/firmware/brcm/BTFW_B.hcd", text)
        self.assertIn("ExecStart=/usr/bin/python3 /usr/local/bin/bt-ctl attach", text)
        # Ensure ConditionPathExists directives are inside [Unit] (before [Service])
        self.assertLess(text.index("ConditionPathExists=|/vendor/firmware/brcm/BCM.hcd"), text.index("[Service]"))
        self.assertLess(text.index("ConditionPathExists=|/vendor/firmware/brcm/BTFW_B.hcd"), text.index("[Service]"))


if __name__ == "__main__":
    unittest.main()
