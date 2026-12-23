#!/usr/bin/env python3
"""Unit tests for Tensor G5 (rango) AoC USF sensor support in sensors-ctl and tools/sensors."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin"
SENSORS_TOOLS_DIR = REPO_ROOT / "tools" / "sensors"


def _load_sensors_ctl():
    name = "headless_sensors_rango_sut"
    path = BIN_DIR / "sensors-ctl"
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sensors = _load_sensors_ctl()

# Representative subset of live Pixel 10 Pro Fold (rango) AoC Context Hub catalog.
RANGO_CATALOG = [
    {"handle": 65537, "type": 1, "min_delay_us": 2500, "name": "ICM45631 Accelerometer"},
    {"handle": 65538, "type": 1, "min_delay_us": 5000, "name": "ICM45621 Accelerometer"},
    {"handle": 65539, "type": 2, "min_delay_us": 10000, "name": "Flip-side Magnetometer"},
    {"handle": 65540, "type": 2, "min_delay_us": 10000, "name": "MMC5616 Magnetometer"},
    {"handle": 65542, "type": 4, "min_delay_us": 2500, "name": "ICM45631 Gyroscope"},
    {"handle": 65544, "type": 5, "min_delay_us": 0, "name": "Virtual Ambient Light"},
    {"handle": 65547, "type": 6, "min_delay_us": 40000, "name": "SPL07003 Barometer"},
    {"handle": 65548, "type": 8, "min_delay_us": 0, "name": "Virtual Proximity (wake-up)"},
    {"handle": 65565, "type": 35, "min_delay_us": 2500, "name": "ICM45631 Accelerometer-Uncalibrated"},
    {"handle": 65567, "type": 36, "min_delay_us": 0, "name": "Hinge Angle (wake-up)"},
    {"handle": 65568, "type": 65538, "min_delay_us": 20000, "name": "ICM45631 Temperature"},
    {"handle": 65570, "type": 65539, "min_delay_us": 40000, "name": "SPL07003 Temperature"},
    {"handle": 65580, "type": 65545, "min_delay_us": 16000, "name": "VD6282 Rear Light Sensor"},
    {"handle": 65581, "type": 65547, "min_delay_us": 0, "name": "DRV5032 Hall Effect Sensor 0 (wake-up)"},
]


class TestSensorsRango(unittest.TestCase):
    def test_owned_sensor_sources_use_lf_and_zero_private_ips(self) -> None:
        files = [
            BIN_DIR / "sensors-ctl",
            SENSORS_TOOLS_DIR / "build.sh",
            SENSORS_TOOLS_DIR / "shim_nobinder.c",
            SENSORS_TOOLS_DIR / "worker.c",
        ]
        for path in files:
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CRLF detected in {path}")
            self.assertNotIn(b"192.168.88.", raw, f"Private LAN IP leaked in {path}")

    def test_ns_worker_cmd_mounts_persist_ro_norecovery_for_f2fs_and_ext4(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lib_dir = root / "lib"
            (lib_dir / "shim").mkdir(parents=True)
            (lib_dir / "headless-sensors-worker").write_bytes(b"\x7fELF")
            (lib_dir / "shim" / "libheadless_nobinder.so").write_bytes(b"\x7fELF")

            fake_bio = mock.Mock()
            fake_bio.verify_trusted_path.side_effect = lambda p, **_kw: pathlib.Path(p)
            fake_bio.build_ld_library_path.return_value = "/run/rt/bionic:/vendor/lib64"
            paths = {"linker": root / "rt" / "bionic" / "linker64"}

            cmd = sensors._build_ns_worker_cmd(
                ["list"],
                bio=fake_bio,
                paths=paths,
                runtime_dir=root / "rt",
                lib_dir=lib_dir,
            )
            self.assertEqual(cmd[:4], ["unshare", "-m", "--", "/bin/sh"])
            script = cmd[5]

            # Must use `norecovery` (works on f2fs on Tensor G5 AND ext4 on GS101)
            # with RO `noload` fallback, never bare `ro` without recovery suppression.
            self.assertIn("mount -o ro,nosuid,nodev,noexec,norecovery", script)
            self.assertIn("mount -o ro,nosuid,nodev,noexec,noload", script)
            self.assertNotIn("mount -o ro,noload ", script)
            self.assertIn("mkdir -p /data/vendor/sensors/registry /data/vendor/sensors/debug /mnt/vendor/persist", script)
            for dev_node in ("aoc", "acd-com.google.usf", "acd-com.google.usf.non_wake_up", "acd-logging"):
                self.assertIn(dev_node, script)

    def test_rango_aliases_units_and_formatting(self) -> None:
        self.assertEqual(sensors.SENSOR_ALIASES["hall"], 65547)
        self.assertEqual(sensors.TYPE_UNITS[65547], ("", 1))
        self.assertEqual(sensors.TYPE_UNITS[35], ("m/s^2", 6))

        chosen = sensors.select_sensor_handles(RANGO_CATALOG, "accel,gyro,baro,hinge,hall,imu_temp,baro_temp")
        self.assertEqual(
            [s["handle"] for s in chosen],
            [65537, 65542, 65547, 65567, 65581, 65568, 65570],
        )

        by_h = {s["handle"]: s for s in RANGO_CATALOG}
        baro_line = sensors.format_sample_line(
            {"handle": 65547, "type": 6, "values": [1005.9105, 0.0, 0.0]},
            by_h,
        )
        self.assertIn("SPL07003 Barometer", baro_line)
        self.assertIn("[1005.9105] hPa", baro_line)

        hall_line = sensors.format_sample_line(
            {"handle": 65581, "type": 65547, "values": [1.0, 99.0, 88.0]},
            by_h,
        )
        self.assertIn("DRV5032 Hall Effect Sensor 0 (wake-up)", hall_line)
        self.assertIn("[1.0000]", hall_line)
        self.assertNotIn("99.0", hall_line)

    def test_cmd_read_passes_per_sensor_samples_and_supports_trailing_json_flag(self) -> None:
        captured_cmds: list[list[str]] = []

        @contextlib.contextmanager
        def fake_use_runtime(_rt, **_kw):
            yield {"linker": pathlib.Path("/run/rt/bionic/linker64")}

        fake_bio = mock.Mock()
        fake_bio.use_runtime.side_effect = fake_use_runtime

        def fake_build_cmd(worker_args, **_kw):
            captured_cmds.append(list(worker_args))
            return ["fake-worker", *worker_args]

        ndjson = "\n".join(
            [
                json.dumps({"timestamp_ns": 100, "handle": 65537, "type": 1, "wakeup": 0, "values": [0.0, 0.3, 9.81, 0.0, 0.0, 0.0]}),
                json.dumps({"timestamp_ns": 200, "handle": 65542, "type": 4, "wakeup": 0, "values": [0.002, -0.003, 0.0, 0.0, 0.0, 0.0]}),
                json.dumps({"timestamp_ns": 700, "handle": 65547, "type": 6, "wakeup": 0, "values": [1005.91, 0.0, 0.0, 0.0, 0.0, 0.0]}),
            ]
        ) + "\n"

        with (
            mock.patch.object(sensors, "_ensure_ready"),
            mock.patch.object(sensors, "_load_bionic_helper", return_value=fake_bio),
            mock.patch.object(sensors, "_fetch_sensor_list", return_value=RANGO_CATALOG),
            mock.patch.object(sensors, "_build_ns_worker_cmd", side_effect=fake_build_cmd),
            mock.patch.object(
                sensors.subprocess,
                "run",
                return_value=mock.Mock(returncode=0, stdout=ndjson, stderr=""),
            ),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = sensors.main(["read", "--sensors", "accel,gyro,baro", "--samples", "3", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["total_samples"], 3)
            self.assertEqual({s["handle"] for s in payload["sensors"]}, {65537, 65542, 65547})

        self.assertEqual(len(captured_cmds), 1)
        # worker_args: ["read", handle_csv, period_ns, total_fallback, timeout_ms, include_meta, per_sensor]
        self.assertEqual(captured_cmds[0][0], "read")
        self.assertEqual(captured_cmds[0][1], "65537,65542,65547")
        self.assertEqual(captured_cmds[0][3], "9")
        self.assertEqual(captured_cmds[0][5], "0")
        self.assertEqual(captured_cmds[0][6], "3")

    def test_cmd_stream_preserves_total_count_and_supports_trailing_json_flag(self) -> None:
        captured_cmds: list[list[str]] = []

        @contextlib.contextmanager
        def fake_use_runtime(_rt, **_kw):
            yield {"linker": pathlib.Path("/run/rt/bionic/linker64")}

        fake_bio = mock.Mock()
        fake_bio.use_runtime.side_effect = fake_use_runtime

        def fake_build_cmd(worker_args, **_kw):
            captured_cmds.append(list(worker_args))
            return ["fake-worker", *worker_args]

        stream_lines = [
            json.dumps({"timestamp_ns": 100, "handle": 65537, "type": 1, "wakeup": 0, "values": [0.0, 0.3, 9.81, 0.0, 0.0, 0.0]}) + "\n",
            json.dumps({"timestamp_ns": 150, "handle": 65542, "type": 4, "wakeup": 0, "values": [0.002, -0.003, 0.0, 0.0, 0.0, 0.0]}) + "\n",
        ]
        fake_proc = mock.Mock()
        fake_proc.stdout = io.StringIO("".join(stream_lines))
        fake_proc.poll.return_value = 0
        fake_proc.wait.return_value = 0
        fake_proc.returncode = 0

        with (
            mock.patch.object(sensors, "_ensure_ready"),
            mock.patch.object(sensors, "_load_bionic_helper", return_value=fake_bio),
            mock.patch.object(sensors, "_fetch_sensor_list", return_value=RANGO_CATALOG),
            mock.patch.object(sensors, "_build_ns_worker_cmd", side_effect=fake_build_cmd),
            mock.patch.object(sensors.subprocess, "Popen", return_value=fake_proc),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = sensors.main(["stream", "--sensors", "accel,gyro", "--count", "5", "--json"])
            self.assertEqual(rc, 0)
            lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0]["name"], "ICM45631 Accelerometer")
            self.assertEqual(lines[1]["name"], "ICM45631 Gyroscope")

        # stream must NOT pass per-sensor arg so `--count N` remains exact total samples
        self.assertEqual(len(captured_cmds), 1)
        self.assertEqual(len(captured_cmds[0]), 5)
        self.assertEqual(captured_cmds[0][3], "5")

    def test_list_accepts_json_before_or_after_subcommand(self) -> None:
        @contextlib.contextmanager
        def fake_use_runtime(_rt, **_kw):
            yield {"linker": pathlib.Path("/run/rt/bionic/linker64")}

        fake_bio = mock.Mock()
        fake_bio.use_runtime.side_effect = fake_use_runtime

        with (
            mock.patch.object(sensors, "_ensure_ready"),
            mock.patch.object(sensors, "_load_bionic_helper", return_value=fake_bio),
            mock.patch.object(sensors, "_fetch_sensor_list", return_value=RANGO_CATALOG),
        ):
            for argv in (["--json", "list"], ["list", "--json"]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = sensors.main(argv)
                self.assertEqual(rc, 0)
                parsed = json.loads(out.getvalue())
                self.assertEqual(len(parsed), len(RANGO_CATALOG))


if __name__ == "__main__":
    unittest.main()
