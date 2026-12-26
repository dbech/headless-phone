#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/power-metrics."""

from __future__ import annotations

import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import os
import pathlib
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "power-metrics"

_loader = importlib.machinery.SourceFileLoader("headless_power_metrics", str(SCRIPT_PATH))
_spec = importlib.util.spec_from_file_location("headless_power_metrics", SCRIPT_PATH, loader=_loader)
assert _spec and _spec.loader
hpm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hpm)


class TestHeadlessPowerMetrics(unittest.TestCase):
    def test_parse_enabled_rails_and_energy_value(self) -> None:
        rails = hpm.parse_enabled_rails("CH0[S10M_VDD_TPU]:TPU\nCH7[VSYS_PWR_DISPLAY]:Display\n")
        self.assertEqual(rails, {"S10M_VDD_TPU": "TPU", "VSYS_PWR_DISPLAY": "Display"})

        energy = hpm.parse_energy_value(
            "t=185334\n"
            "CH0(T=185334)[S10M_VDD_TPU], 1273684\n"
            "CH7(T=185336)[VSYS_PWR_DISPLAY], 249273790\n"
        )
        self.assertEqual(energy["S10M_VDD_TPU"], (185334, 1273684))
        self.assertEqual(energy["VSYS_PWR_DISPLAY"], (185336, 249273790))

    def test_compute_rail_power_mw_and_prometheus_output(self) -> None:
        snap1 = {
            ("s2mpg10-odpm", "S4M_VDD_CPUCL0"): ("CPU(LITTLE)", 1000, 50000),
            ("s2mpg11-odpm", "VSYS_PWR_DISPLAY"): ("Display", 1000, 100000),
        }
        snap2 = {
            ("s2mpg10-odpm", "S4M_VDD_CPUCL0"): ("CPU(LITTLE)", 3000, 150000),  # 100000 uJ / 2000 ms = 50.0 mW
            ("s2mpg11-odpm", "VSYS_PWR_DISPLAY"): ("Display", 3000, 100000),   # 0 mW
        }
        rows = hpm.compute_rail_power_mw(snap1, snap2)
        by_rail = {r["rail"]: r for r in rows}
        self.assertAlmostEqual(by_rail["S4M_VDD_CPUCL0"]["power_mw"], 50.0)
        self.assertAlmostEqual(by_rail["VSYS_PWR_DISPLAY"]["power_mw"], 0.0)

        prom = hpm.format_prometheus(rows, {"capacity_percent": 68, "voltage_v": 4.05, "power_mw": -270.0, "temp_c": 31.2})
        self.assertIn('headless_phone_rail_power_milliwatts{chip="s2mpg10-odpm",rail="S4M_VDD_CPUCL0",subsystem="CPU(LITTLE)"} 50.000', prom)
        self.assertIn("headless_phone_battery_capacity_percent 68", prom)
        self.assertIn("headless_phone_battery_power_milliwatts -270.000", prom)

    def test_read_battery_sysfs_and_atomic_prom_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bat = pathlib.Path(td) / "battery"
            bat.mkdir()
            (bat / "capacity").write_text("70\n", encoding="utf-8")
            (bat / "status").write_text("Not charging\n", encoding="utf-8")
            (bat / "voltage_now").write_text("4050000\n", encoding="utf-8")
            (bat / "current_now").write_text("-70000\n", encoding="utf-8")
            (bat / "temp").write_text("305\n", encoding="utf-8")
            tel = hpm.read_battery_telemetry(bat)
            self.assertEqual(tel["capacity_percent"], 70)
            self.assertAlmostEqual(tel["power_mw"], -283.5)

            out_file = pathlib.Path(td) / "prom" / "odpm.prom"
            hpm.atomic_write_text(out_file, "test_metric 1\n")
            self.assertEqual(out_file.read_text(encoding="utf-8"), "test_metric 1\n")

    @unittest.skipIf(os.name == "nt", "Windows NTFS forbids ':' in iio:device* directory names")
    def test_read_odpm_sysfs_and_reject_malformed_channel_record(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            iio = pathlib.Path(td) / "iio"
            dev0 = iio / "iio:device0"
            dev0.mkdir(parents=True)
            (dev0 / "name").write_text("s2mpg10-odpm\n", encoding="utf-8")
            (dev0 / "enabled_rails").write_text("CH0[S10M_VDD_TPU]:TPU\nCH1[VSYS_PWR_MODEM]:Modem\n", encoding="utf-8")
            (dev0 / "energy_value").write_text(
                "t=1000\n"
                "CH0(T=1000)[S10M_VDD_TPU], 42000\n"
                "CH1(T=1000)[VSYS_PWR_MODEM], 99000\n",
                encoding="utf-8",
            )

            errs: list[str] = []
            snap = hpm.sample_odpm(iio, errors=errs)
            self.assertEqual(errs, [])
            self.assertEqual(snap[("s2mpg10-odpm", "S10M_VDD_TPU")], ("TPU", 1000, 42000))

            # Malformed CH1 line must be flagged as an error and block prom-file overwrite.
            (dev0 / "energy_value").write_text(
                "t=2000\n"
                "CH0(T=2000)[S10M_VDD_TPU], 43000\n"
                "CH1(T=2000)[VSYS_PWR_MODEM], CORRUPT\n",
                encoding="utf-8",
            )
            prom_file = pathlib.Path(td) / "prom" / "odpm.prom"
            prom_file.parent.mkdir(parents=True)
            prom_file.write_text("# good previous metrics\n", encoding="utf-8")

            stderr_buf = io.StringIO()
            with (
                mock.patch.object(hpm, "IIO_ROOT", iio),
                mock.patch.object(hpm, "read_battery_telemetry", return_value={}),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc = hpm.main(["--interval", "0", "--prom-file", str(prom_file)])

            self.assertEqual(rc, 1)
            self.assertIn("malformed energy_value line", stderr_buf.getvalue())
            self.assertIn("missing enabled rails in energy_value: VSYS_PWR_MODEM", stderr_buf.getvalue())
            self.assertEqual(prom_file.read_text(encoding="utf-8"), "# good previous metrics\n")

    def test_counter_reset_and_partial_total_format(self) -> None:
        # All rails reset -> TOTAL must report n/a, never 0.00 mW.
        snap1 = {("s2mpg10-odpm", "S4M_VDD_CPUCL0"): ("CPU(LITTLE)", 2000, 50000)}
        snap2 = {("s2mpg10-odpm", "S4M_VDD_CPUCL0"): ("CPU(LITTLE)", 3000, 10000)}
        rows = hpm.compute_rail_power_mw(snap1, snap2)
        self.assertIsNone(rows[0]["power_mw"])
        table = hpm.format_table(rows, {})
        self.assertNotIn("0.00 mW", table)
        self.assertIn("TOTAL (ODPM)", table)
        self.assertRegex(table, r"TOTAL \(ODPM\)\s+n/a\s*$")

        # Partial reset (1 of 2 rails valid) -> TOTAL must disclose partial sample.
        snap1_p = {
            ("s2mpg10-odpm", "S4M_VDD_CPUCL0"): ("CPU(LITTLE)", 2000, 50000),
            ("s2mpg11-odpm", "VSYS_PWR_DISPLAY"): ("Display", 2000, 100000),
        }
        snap2_p = {
            ("s2mpg10-odpm", "S4M_VDD_CPUCL0"): ("CPU(LITTLE)", 3000, 10000),   # reset -> None
            ("s2mpg11-odpm", "VSYS_PWR_DISPLAY"): ("Display", 3000, 150000),   # 50 mW
        }
        table_p = hpm.format_table(hpm.compute_rail_power_mw(snap1_p, snap2_p), {})
        self.assertIn("n/a (partial: 50.00 mW across 1/2 rails)", table_p)

    def test_failed_second_snapshot_returns_nonzero_and_preserves_prom_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prom_file = pathlib.Path(td) / "odpm.prom"
            prom_file.write_text("# previous good metrics\n", encoding="utf-8")

            good_snap = {("s2mpg10-odpm", "S4M_VDD_CPUCL0"): ("CPU(LITTLE)", 1000, 50000)}

            def fake_sample(iio_root=hpm.IIO_ROOT, errors=None):
                if fake_sample.calls == 0:
                    fake_sample.calls += 1
                    return dict(good_snap)
                fake_sample.calls += 1
                if errors is not None:
                    errors.append("s2mpg10-odpm: failed to read energy_value: EIO")
                return {}

            fake_sample.calls = 0

            with (
                mock.patch.object(hpm, "sample_odpm", side_effect=fake_sample),
                mock.patch.object(hpm, "read_battery_telemetry", return_value={}),
                mock.patch.object(hpm.time, "sleep"),
            ):
                rc = hpm.main(["--interval", "0.5", "--prom-file", str(prom_file)])

            self.assertEqual(rc, 1)
            self.assertEqual(prom_file.read_text(encoding="utf-8"), "# previous good metrics\n")

    def test_discover_battery_supply_pixel_preference_and_qcom_battmgr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ps = pathlib.Path(td) / "power_supply"
            # Non-Pixel SM8450: qcom-battmgr-bat + qcom-battmgr-usb + qcom-battmgr-wls
            qbat = ps / "qcom-battmgr-bat"
            qusb = ps / "qcom-battmgr-usb"
            qwls = ps / "qcom-battmgr-wls"
            for d in (qbat, qusb, qwls):
                d.mkdir(parents=True)
            (qbat / "type").write_text("Battery\n", encoding="utf-8")
            (qusb / "type").write_text("USB_PD_DRP\n", encoding="utf-8")
            (qwls / "type").write_text("Wireless\n", encoding="utf-8")

            self.assertEqual(hpm.discover_battery_supply(ps), qbat)
            self.assertEqual(hpm.discover_charger_supplies(ps), [qusb, qwls])

            # If Pixel `battery` directory is present, it is preferred unchanged.
            pbat = ps / "battery"
            pbat.mkdir()
            (pbat / "type").write_text("Battery\n", encoding="utf-8")
            self.assertEqual(hpm.discover_battery_supply(ps), pbat)

    def test_sm8450_no_odpm_qcom_battmgr_and_thermals_prometheus_and_table(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            iio = root / "iio"
            iio.mkdir()
            ps = root / "power_supply"
            qbat = ps / "qcom-battmgr-bat"
            qusb = ps / "qcom-battmgr-usb"
            qwls = ps / "qcom-battmgr-wls"
            for d in (qbat, qusb, qwls):
                d.mkdir(parents=True)

            (qbat / "type").write_text("Battery\n", encoding="utf-8")
            (qbat / "capacity").write_text("82\n", encoding="utf-8")
            (qbat / "status").write_text("Charging\n", encoding="utf-8")
            (qbat / "voltage_now").write_text("4150000\n", encoding="utf-8")
            (qbat / "current_now").write_text("400000\n", encoding="utf-8")
            (qbat / "temp").write_text("295\n", encoding="utf-8")

            (qusb / "type").write_text("USB_PD_DRP\n", encoding="utf-8")
            (qusb / "online").write_text("1\n", encoding="utf-8")
            (qusb / "voltage_now").write_text("9000000\n", encoding="utf-8")
            (qusb / "current_now").write_text("1500000\n", encoding="utf-8")
            (qusb / "usb_type").write_text("C [PD_DRP] PD_PPS\n", encoding="utf-8")

            (qwls / "type").write_text("Wireless\n", encoding="utf-8")
            (qwls / "online").write_text("0\n", encoding="utf-8")

            thermal = root / "thermal"
            tz0 = thermal / "thermal_zone0"
            tz1 = thermal / "thermal_zone1"
            tz2 = thermal / "thermal_zone2"
            tz3 = thermal / "thermal_zone3"
            for d in (tz0, tz1, tz2, tz3):
                d.mkdir(parents=True)
            (tz0 / "type").write_text("cpu-0-0\n", encoding="utf-8")
            (tz0 / "temp").write_text("43200\n", encoding="utf-8")
            (tz1 / "type").write_text("gpu\n", encoding="utf-8")
            (tz1 / "temp").write_text("38500\n", encoding="utf-8")
            # Duplicate zone type is safely disambiguated for Prometheus uniqueness.
            (tz2 / "type").write_text("gpu\n", encoding="utf-8")
            (tz2 / "temp").write_text("39100\n", encoding="utf-8")
            # Uninitialized sentinel (-273000 mC) must be skipped.
            (tz3 / "type").write_text("modem-off\n", encoding="utf-8")
            (tz3 / "temp").write_text("-273000\n", encoding="utf-8")

            prom_file = root / "out" / "metrics.prom"
            with (
                mock.patch.object(hpm, "IIO_ROOT", iio),
                mock.patch.object(hpm, "POWER_SUPPLY_ROOT", ps),
                mock.patch.object(hpm, "THERMAL_ROOT", thermal),
            ):
                # 1. Prometheus stdout mode -> exit 0
                stdout_prom = io.StringIO()
                with contextlib.redirect_stdout(stdout_prom):
                    rc_prom = hpm.main(["--interval", "0", "--prometheus"])
                self.assertEqual(rc_prom, 0)
                prom_txt = stdout_prom.getvalue()
                self.assertIn("headless_phone_battery_capacity_percent 82", prom_txt)
                self.assertIn("headless_phone_battery_voltage_volts 4.1500", prom_txt)
                self.assertIn("headless_phone_battery_power_milliwatts 1660.000", prom_txt)
                self.assertIn("headless_phone_battery_temperature_celsius 29.5", prom_txt)
                self.assertIn('headless_phone_charger_online{supply="qcom-battmgr-usb",type="USB_PD_DRP"} 1', prom_txt)
                self.assertIn('headless_phone_charger_online{supply="qcom-battmgr-wls",type="Wireless"} 0', prom_txt)
                self.assertIn('headless_phone_charger_voltage_volts{supply="qcom-battmgr-usb"} 9.0000', prom_txt)
                self.assertIn('headless_phone_thermal_zone_celsius{zone="cpu-0-0"} 43.2', prom_txt)
                self.assertIn('headless_phone_thermal_zone_celsius{zone="gpu"} 38.5', prom_txt)
                self.assertIn('headless_phone_thermal_zone_celsius{zone="gpu#thermal_zone2"} 39.1', prom_txt)
                self.assertNotIn("modem-off", prom_txt)

                # 2. Prometheus file mode -> exit 0 & atomic write
                rc_file = hpm.main(["--interval", "0", "--prom-file", str(prom_file)])
                self.assertEqual(rc_file, 0)
                self.assertEqual(prom_file.read_text(encoding="utf-8"), prom_txt)

                # 3. Table mode -> exit 0 with Battery, Charger, and Thermal section
                stdout_tbl = io.StringIO()
                with contextlib.redirect_stdout(stdout_tbl):
                    rc_tbl = hpm.main(["--interval", "0"])
                self.assertEqual(rc_tbl, 0)
                tbl_txt = stdout_tbl.getvalue()
                self.assertIn("Battery (qcom-battmgr-bat): soc=82% status=Charging", tbl_txt)
                self.assertIn("Charger (qcom-battmgr-usb):", tbl_txt)
                self.assertNotIn("Charger (qcom-battmgr-wls):", tbl_txt)
                self.assertIn("Thermal zones (3):", tbl_txt)
                self.assertIn("cpu-0-0", tbl_txt)
                self.assertIn("43.2 C", tbl_txt)

    def test_enodata_typeerror_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ps = root / "power_supply"
            qbat = ps / "qcom-battmgr-bat"
            qbat.mkdir(parents=True)
            (qbat / "type").write_text("Battery\n", encoding="utf-8")
            (qbat / "capacity").write_text("64\n", encoding="utf-8")
            (qbat / "status").write_text("Discharging\n", encoding="utf-8")
            (qbat / "voltage_now").write_text("3950000\n", encoding="utf-8")
            (qbat / "current_now").write_text("-100000\n", encoding="utf-8")
            (qbat / "temp").write_text("310\n", encoding="utf-8")

            thermal = root / "thermal"
            tz0 = thermal / "thermal_zone0"
            tz1 = thermal / "thermal_zone1"
            tz0.mkdir(parents=True)
            tz1.mkdir(parents=True)
            (tz0 / "type").write_text("cpu-0-0\n", encoding="utf-8")
            (tz0 / "temp").write_text("41000\n", encoding="utf-8")
            (tz1 / "type").write_text("enodata-zone\n", encoding="utf-8")
            (tz1 / "temp").write_text("0\n", encoding="utf-8")

            orig_read_bytes = pathlib.Path.read_bytes

            def flaky_read_bytes(self_path: pathlib.Path) -> bytes:
                # Simulate Python 3.13 -ENODATA TypeError on specific sysfs attributes.
                if self_path == qbat / "current_now" or self_path == tz1 / "temp":
                    raise TypeError("simulated Python 3.13 -ENODATA read failure")
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", flaky_read_bytes):
                tel = hpm.read_battery_telemetry(ps_root=ps)
                self.assertEqual(tel["supply"], "qcom-battmgr-bat")
                self.assertEqual(tel["capacity_percent"], 64)
                self.assertAlmostEqual(tel["voltage_v"], 3.95)
                self.assertNotIn("current_ma", tel)
                self.assertNotIn("power_mw", tel)

                zones = hpm.read_thermal_zones(thermal)
                self.assertEqual(len(zones), 1)
                self.assertEqual(zones[0]["zone"], "cpu-0-0")
                self.assertAlmostEqual(zones[0]["temp_c"], 41.0)

    def test_battery_sysfs_handles_enodata_and_typeerror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bat = pathlib.Path(td) / "battery"
            bat.mkdir()
            (bat / "capacity").write_text("72\n", encoding="utf-8")
            (bat / "voltage_now").write_text("4100000\n", encoding="utf-8")
            (bat / "current_now").write_text("-50000\n", encoding="utf-8")
            (bat / "temp").write_text("310\n", encoding="utf-8")
            (bat / "status").write_text("Charging\n", encoding="utf-8")

            orig_read_text = pathlib.Path.read_text

            def flaky_read_text(self_path: pathlib.Path, *args, **kwargs) -> str:
                if self_path.name == "current_now":
                    raise OSError(errno.ENODATA, "No data available")
                if self_path.name in ("temp", "status"):
                    raise TypeError("simulated Python 3.13 sysfs TypeError")
                return orig_read_text(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "read_text", flaky_read_text):
                tel = hpm.read_battery_telemetry(bat)

            self.assertEqual(tel["capacity_percent"], 72)
            self.assertAlmostEqual(tel["voltage_v"], 4.1)
            self.assertNotIn("current_ma", tel)
            self.assertNotIn("power_mw", tel)
            self.assertNotIn("temp_c", tel)
            self.assertNotIn("status", tel)

            # Python 3.13 sysfs read_bytes() returning None must never raise AttributeError.
            orig_read_bytes = pathlib.Path.read_bytes

            def flaky_none(self_path: pathlib.Path) -> bytes | None:
                if self_path.name == "status":
                    return None
                return orig_read_bytes(self_path)

            with mock.patch.object(pathlib.Path, "read_bytes", flaky_none):
                tel2 = hpm.read_battery_telemetry(bat)
            self.assertEqual(tel2["capacity_percent"], 72)
            self.assertNotIn("status", tel2)

    def test_non_odpm_and_dual_battery_reporting_and_prometheus(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            empty_iio = root / "iio"
            empty_iio.mkdir()
            ps = root / "power_supply"
            ps.mkdir()

            # Non-battery USB supply must be ignored by battery discovery
            usb = ps / "max77779-usb"
            usb.mkdir()
            (usb / "type").write_text("USB_PD\n", encoding="utf-8")
            (usb / "voltage_now").write_text("9000000\n", encoding="utf-8")

            # Dual-cell foldable batteries without virtual `battery` aggregator
            base = ps / "maxfg_base"
            base.mkdir()
            (base / "type").write_text("Battery\n", encoding="utf-8")
            (base / "present").write_text("1\n", encoding="utf-8")
            (base / "capacity").write_text("80\n", encoding="utf-8")
            (base / "charge_full").write_text("3000000\n", encoding="utf-8")
            (base / "voltage_now").write_text("4100000\n", encoding="utf-8")
            (base / "current_now").write_text("-300000\n", encoding="utf-8")
            (base / "temp").write_text("300\n", encoding="utf-8")
            (base / "status").write_text("Discharging\n", encoding="utf-8")

            flip = ps / "maxfg_flip"
            flip.mkdir()
            (flip / "type").write_text("Battery\n", encoding="utf-8")
            (flip / "present").write_text("1\n", encoding="utf-8")
            (flip / "capacity").write_text("60\n", encoding="utf-8")
            (flip / "charge_full").write_text("1000000\n", encoding="utf-8")
            (flip / "voltage_now").write_text("4060000\n", encoding="utf-8")
            (flip / "current_now").write_text("-100000\n", encoding="utf-8")
            (flip / "temp").write_text("325\n", encoding="utf-8")
            (flip / "status").write_text("Discharging\n", encoding="utf-8")

            tel = hpm.read_battery_telemetry(power_supply_root=ps)
            # Weighted SOC: (80*3 + 60*1) / 4 = 75
            self.assertEqual(tel["capacity_percent"], 75)
            self.assertAlmostEqual(tel["voltage_v"], 4.08)
            self.assertAlmostEqual(tel["current_ma"], -400.0)
            self.assertAlmostEqual(tel["power_mw"], -1230.0 + -406.0)
            self.assertAlmostEqual(tel["temp_c"], 32.5)
            self.assertEqual(tel["status"], "Discharging")
            self.assertEqual(len(tel["supplies"]), 2)

            out_table = io.StringIO()
            out_prom = io.StringIO()
            prom_file = root / "out" / "power.prom"
            with (
                mock.patch.object(hpm, "IIO_ROOT", empty_iio),
                mock.patch.object(hpm, "POWER_SUPPLY_ROOT", ps),
            ):
                with contextlib.redirect_stdout(out_table):
                    rc_table = hpm.main(["--interval", "0"])
                with contextlib.redirect_stdout(out_prom):
                    rc_prom = hpm.main(["--interval", "0", "--prometheus"])
                rc_file = hpm.main(["--interval", "0", "--prom-file", str(prom_file)])

            self.assertEqual(rc_table, 0)
            self.assertEqual(rc_prom, 0)
            self.assertEqual(rc_file, 0)
            self.assertIn("No ODPM IIO power-meter devices found.", out_table.getvalue())
            self.assertIn("Battery: soc=75%", out_table.getvalue())
            self.assertIn("Battery[maxfg_base]:", out_table.getvalue())
            self.assertIn("Battery[maxfg_flip]:", out_table.getvalue())

            prom_text = out_prom.getvalue()
            self.assertIn("headless_phone_battery_capacity_percent 75", prom_text)
            self.assertIn('headless_phone_battery_supply_capacity_percent{supply="maxfg_base"} 80', prom_text)
            self.assertIn('headless_phone_battery_supply_capacity_percent{supply="maxfg_flip"} 60', prom_text)
            self.assertEqual(prom_file.read_text(encoding="utf-8"), prom_text)

            # When virtual `battery` exists but all numeric attributes fail with ENODATA,
            # fall back to aggregating the readable dual-battery sub-cells cleanly.
            virt = ps / "battery"
            virt.mkdir()
            (virt / "type").write_text("Battery\n", encoding="utf-8")
            (virt / "status").write_text("Unknown\n", encoding="utf-8")
            (virt / "capacity").write_text("50\n", encoding="utf-8")

            orig_read_text = pathlib.Path.read_text

            def virt_enodata(self_path: pathlib.Path, *args, **kwargs) -> str:
                if self_path.parent.name == "battery" and self_path.name == "capacity":
                    raise OSError(errno.ENODATA, "No data available")
                return orig_read_text(self_path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "read_text", virt_enodata):
                tel_fb = hpm.read_battery_telemetry(power_supply_root=ps)
            self.assertEqual(tel_fb["capacity_percent"], 75)
            self.assertAlmostEqual(tel_fb["voltage_v"], 4.08)

    @unittest.skipIf(os.name == "nt", "Windows NTFS forbids ':' in iio:device* directory names")
    def test_google_odpm_discovery_and_typeerror_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            iio = root / "iio"
            dev0 = iio / "iio:device0"
            dev0.mkdir(parents=True)
            (dev0 / "name").write_text("google_odpm\n", encoding="utf-8")
            (dev0 / "enabled_rails").write_text("CH0[VDD_TPU]:TPU\nCH1[VDD_AUX]:\n", encoding="utf-8")
            (dev0 / "energy_value").write_text(
                "t=5000\n"
                "CH0(T=5000)[VDD_TPU], 120000\n"
                "CH1(T=5000)[VDD_AUX], 30000\n",
                encoding="utf-8",
            )
            ps = root / "power_supply"
            ps.mkdir()

            out_prom = io.StringIO()
            with (
                mock.patch.object(hpm, "IIO_ROOT", iio),
                mock.patch.object(hpm, "POWER_SUPPLY_ROOT", ps),
                contextlib.redirect_stdout(out_prom),
            ):
                rc = hpm.main(["--interval", "0", "--prometheus"])

            self.assertEqual(rc, 0)
            prom_text = out_prom.getvalue()
            self.assertIn('chip="google_odpm",rail="VDD_TPU",subsystem="TPU"', prom_text)
            self.assertIn('chip="google_odpm",rail="VDD_AUX",subsystem="unknown"', prom_text)

            # TypeError on energy_value read must be recorded cleanly in errors, not crash.
            orig_read_text = pathlib.Path.read_text

            def raise_typeerror(self_path: pathlib.Path, *args, **kwargs) -> str:
                if self_path.name == "energy_value":
                    raise TypeError("simulated Python 3.13 sysfs TypeError")
                return orig_read_text(self_path, *args, **kwargs)

            errs: list[str] = []
            with mock.patch.object(pathlib.Path, "read_text", raise_typeerror):
                snap = hpm.sample_odpm(iio, errors=errs)
            self.assertEqual(snap, {})
            self.assertTrue(any("failed to read energy_value" in e for e in errs))


    def test_xun_bq27421_fuel_gauge_and_bq25890_charger_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ps = root / "power_supply"
            bat = ps / "bq27421-0"
            chg = ps / "bq25890-charger-0"
            bat.mkdir(parents=True)
            chg.mkdir(parents=True)

            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "capacity").write_text("62\n", encoding="utf-8")
            (bat / "voltage_now").write_text("3950000\n", encoding="utf-8")
            (bat / "current_now").write_text("150000\n", encoding="utf-8")
            (bat / "status").write_text("Charging\n", encoding="utf-8")
            (bat / "temp").write_text("300\n", encoding="utf-8")

            (chg / "type").write_text("USB\n", encoding="utf-8")
            (chg / "status").write_text("Charging\n", encoding="utf-8")
            (chg / "voltage_now").write_text("3944000\n", encoding="utf-8")
            (chg / "online").write_text("1\n", encoding="utf-8")
            (chg / "current_now").write_text("-1500000\n", encoding="utf-8")
            drv = root / "bus" / "i2c" / "drivers" / "bq25890-charger"
            drv.mkdir(parents=True)
            (chg / "device").mkdir()
            (chg / "device" / "driver").symlink_to(drv)

            self.assertEqual(hpm.discover_battery_supplies(ps), [bat])
            self.assertEqual(hpm.discover_battery_supply(ps), bat)
            self.assertEqual(hpm.discover_charger_supplies(ps), [chg])

            tel = hpm.read_battery_telemetry(power_supply_root=ps)
            self.assertEqual(tel["supply"], "bq27421-0")
            self.assertEqual(tel["capacity_percent"], 62)
            self.assertAlmostEqual(tel["voltage_v"], 3.95)
            self.assertEqual(tel["status"], "Charging")
            self.assertAlmostEqual(tel["temp_c"], 30.0)
            self.assertAlmostEqual(tel["power_mw"], 592.5)

            with mock.patch.object(hpm, "_read_sysfs_int", wraps=hpm._read_sysfs_int) as read:
                chargers = hpm.read_charger_telemetry(ps)
            self.assertNotIn(mock.call(chg / "voltage_now"), read.call_args_list)
            self.assertNotIn(mock.call(chg / "current_now"), read.call_args_list)
            self.assertEqual(len(chargers), 1)
            self.assertEqual(chargers[0]["name"], "bq25890-charger-0")
            self.assertEqual(chargers[0]["type"], "USB")
            self.assertEqual(chargers[0]["online"], 1)
            # bq25890 measures the battery side, not the USB input.
            self.assertNotIn("voltage_v", chargers[0])
            self.assertNotIn("current_ma", chargers[0])

            prom = hpm.format_prometheus([], tel, chargers=chargers)
            self.assertIn("headless_phone_battery_capacity_percent 62", prom)
            self.assertIn("headless_phone_battery_voltage_volts 3.9500", prom)
            self.assertIn('headless_phone_charger_online{supply="bq25890-charger-0",type="USB"} 1', prom)
            self.assertNotIn('headless_phone_charger_voltage_volts{supply="bq25890-charger-0"}', prom)

            table = hpm.format_table([], tel, chargers=chargers)
            self.assertIn("Battery (bq27421-0): soc=62% status=Charging v=3.950V", table)
            self.assertIn("Charger (bq25890-charger-0): type=USB online=1", table)
            self.assertNotIn("v=3.944V", table)

if __name__ == "__main__":
    unittest.main()
