#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/power-metrics."""

from __future__ import annotations

import contextlib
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


if __name__ == "__main__":
    unittest.main()
