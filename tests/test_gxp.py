import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin"
GXP_TOOLS_DIR = REPO_ROOT / "tools" / "gxp"


def _load(name: str, filename: str):
    path = BIN_DIR / filename
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


gxp = _load("headless_gxp", "gxp-ctl")


SAMPLE_CAPI_INFO = {
    "gxp_lib": "/vendor/lib64/libgxp.so",
    "capi_version": "1.74",
    "kernel_version": "1.34",
    "device_family_id": 3,
    "device_family": "ganymede",
    "max_core_count": 3,
    "max_virtual_device_count": 15,
    "max_concurrent_virtual_device_count": 15,
    "buffer_coherency_support": True,
    "virtualization_support": True,
    "fence_support": True,
    "host_buffer_alignment": 128,
    "device_spec": {
        "device_family_id": 3,
        "device_family": "ganymede",
        "core_count": 3,
        "threads_per_core": 1,
        "tcm_kb_per_core": 512,
        "private_memory_kb_per_core": 32768,
        "shared_memory_kb_per_core": 196608,
        "cacheable_shared_memory_kb_all_cores": 1024,
        "stack_size_kb": 64,
        "stack_location": 1,
        "max_memory_allocation_blocks": 64,
        "max_virtual_device_count": 15,
        "max_concurrent_virtual_device_count": 15,
        "buffer_coherency_support": True,
        "virtualization_support": True,
    },
}


class TestGxpCtl(unittest.TestCase):
    def _make_fake_gxp_tree(self, root: pathlib.Path) -> dict[str, pathlib.Path]:
        dev_dir = root / "dev"
        dev_dir.mkdir()
        (dev_dir / "gxp").write_text("", encoding="utf-8")

        sysfs_root = root / "sys"
        plat_dir = sysfs_root / "devices" / "platform" / "sswrp_aur@38000000" / "38880000.gxp"
        (plat_dir / "gxp" / "gxp").mkdir(parents=True)
        (plat_dir / "power").mkdir(parents=True)
        (plat_dir / "of_node").mkdir(parents=True)
        df_dir = plat_dir / "devfreq" / "38880000.gxp"
        df_dir.mkdir(parents=True)
        drv_dir = sysfs_root / "bus" / "platform" / "drivers" / "gxp_ganymede"
        drv_dir.mkdir(parents=True)
        os.symlink(drv_dir, plat_dir / "driver")

        (sysfs_root / "class" / "gxp").mkdir(parents=True)
        os.symlink(plat_dir / "gxp" / "gxp", sysfs_root / "class" / "gxp" / "gxp")

        (plat_dir / "uevent").write_text(
            "DRIVER=gxp_ganymede\nOF_COMPATIBLE_0=google,gxp-lga\nOF_COMPATIBLE_N=1\n",
            encoding="utf-8",
        )
        (plat_dir / "of_node" / "compatible").write_bytes(b"google,gxp-lga\x00")
        (plat_dir / "load_firmware").write_text("google/gxp-ganymede.fw\n", encoding="utf-8")
        (plat_dir / "load_dsp_firmware").write_text("gxp_ganymede_fw_core\n", encoding="utf-8")
        (plat_dir / "firmware_crash_counter").write_text("0\n", encoding="utf-8")
        (plat_dir / "firmware_version").write_text("cl=962493364 priv=secure\n", encoding="utf-8")
        (plat_dir / "context_switch_count").write_text("0 0 0\n", encoding="utf-8")
        (plat_dir / "dsp_workload_count").write_text("3 0 0\n", encoding="utf-8")
        (plat_dir / "preempt_count").write_text("0 0 0\n", encoding="utf-8")

        (plat_dir / "power" / "runtime_status").write_text("suspended\n", encoding="utf-8")
        (plat_dir / "power" / "runtime_usage").write_text("0\n", encoding="utf-8")
        (plat_dir / "power" / "runtime_active_time").write_text("1200\n", encoding="utf-8")
        (plat_dir / "power" / "runtime_suspended_time").write_text("900000\n", encoding="utf-8")

        (df_dir / "cur_freq").write_text("0\n", encoding="utf-8")
        (df_dir / "min_freq").write_text("38400000\n", encoding="utf-8")
        (df_dir / "max_freq").write_text("1065600000\n", encoding="utf-8")
        (df_dir / "governor").write_text("powersave\n", encoding="utf-8")
        (df_dir / "available_frequencies").write_text("38400000 230400000 1065600000\n", encoding="utf-8")

        tz = sysfs_root / "class" / "thermal" / "thermal_zone33"
        tz.mkdir(parents=True)
        (tz / "type").write_text("AUR\n", encoding="utf-8")
        (tz / "temp").write_text("34500\n", encoding="utf-8")

        mod_params = sysfs_root / "module" / "gxp" / "parameters"
        mod_params.mkdir(parents=True)
        (mod_params / "work_mode").write_text("mcu\n", encoding="utf-8")
        (mod_params / "chip_rev").write_text("a0\n", encoding="utf-8")

        vendor_dir = root / "vendor_lib64"
        vendor_dir.mkdir()
        (vendor_dir / "libgxp.so").write_bytes(b"\x7fELF")

        vendor_fw = root / "vendor_fw"
        (vendor_fw / "google").mkdir(parents=True)
        (vendor_fw / "google" / "gxp-ganymede.fw").write_bytes(b"FW")
        for idx in range(3):
            (vendor_fw / f"gxp_ganymede_fw_core{idx}").write_bytes(b"DSP")

        lib_dir = root / "lib_gxp"
        (lib_dir / "shim").mkdir(parents=True)
        (lib_dir / "headless-gxp-worker").write_bytes(b"\x7fELF")
        (lib_dir / "shim" / "libheadless_gxp_props.so").write_bytes(b"\x7fELF")
        (lib_dir / "shim" / "gxp_metrics_logger.so").write_bytes(b"\x7fELF")

        return {
            "dev_dir": dev_dir,
            "sysfs_root": sysfs_root,
            "plat_dir": plat_dir,
            "df_dir": df_dir,
            "vendor_dir": vendor_dir,
            "vendor_fw": vendor_fw,
            "lib_dir": lib_dir,
            "runtime_dir": root / "rt",
        }

    def test_status_discovery_human_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = self._make_fake_gxp_tree(pathlib.Path(td))
            fake_bio = mock.Mock()
            fake_bio.is_runtime_ready.return_value = True
            with mock.patch.object(gxp, "_load_bionic_helper", return_value=fake_bio):
                out_json = io.StringIO()
                with contextlib.redirect_stdout(out_json):
                    rc = gxp.main(
                        [
                            "--json",
                            "--dev-dir", str(p["dev_dir"]),
                            "--sysfs-root", str(p["sysfs_root"]),
                            "--vendor-dir", str(p["vendor_dir"]),
                            "--vendor-fw-dir", str(p["vendor_fw"]),
                            "--lib-dir", str(p["lib_dir"]),
                            "--runtime-dir", str(p["runtime_dir"]),
                            "status",
                        ]
                    )
                self.assertEqual(rc, 0)
                st = json.loads(out_json.getvalue())
                self.assertTrue(st["device_present"])
                self.assertTrue(st["ready"])
                self.assertEqual(st["driver"], "gxp_ganymede")
                self.assertEqual(st["of_compatible"], ["google,gxp-lga"])
                self.assertTrue(st["firmware"]["mcu_firmware_present"])
                self.assertEqual(st["firmware"]["dsp_firmware_count"], 3)
                self.assertEqual(st["power"]["runtime_status"], "suspended")
                self.assertEqual(st["power"]["cur_freq_mhz"], 0.0)
                self.assertEqual(st["devfreq"]["min_freq_mhz"], 38.4)
                self.assertEqual(st["devfreq"]["max_freq_mhz"], 1065.6)
                self.assertEqual(st["thermal"]["type"], "AUR")
                self.assertAlmostEqual(st["thermal"]["temp_c"], 34.5, places=1)
                self.assertEqual(st["counters"]["work_mode"], "mcu")

                out_human = io.StringIO()
                with contextlib.redirect_stdout(out_human):
                    rc_h = gxp.main(
                        [
                            "--dev-dir", str(p["dev_dir"]),
                            "--sysfs-root", str(p["sysfs_root"]),
                            "--vendor-dir", str(p["vendor_dir"]),
                            "--vendor-fw-dir", str(p["vendor_fw"]),
                            "--lib-dir", str(p["lib_dir"]),
                            "--runtime-dir", str(p["runtime_dir"]),
                            "status",
                        ]
                    )
                self.assertEqual(rc_h, 0)
                txt = out_human.getvalue()
                self.assertIn("gxp_ganymede", txt)
                self.assertIn("38.4", txt)
                self.assertIn("1065.6", txt)
                self.assertIn("bionic=ready", txt)

                # Missing /dev/gxp returns exit 1
                (p["dev_dir"] / "gxp").unlink()
                out_miss = io.StringIO()
                with contextlib.redirect_stdout(out_miss):
                    rc_m = gxp.main(
                        [
                            "--json",
                            "--dev-dir", str(p["dev_dir"]),
                            "--sysfs-root", str(p["sysfs_root"]),
                            "status",
                        ]
                    )
                self.assertEqual(rc_m, 1)
                self.assertFalse(json.loads(out_miss.getvalue())["device_present"])

    def test_info_and_probe_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = self._make_fake_gxp_tree(pathlib.Path(td))
            fake_bio = mock.Mock()
            fake_bio.is_runtime_ready.return_value = True

            probe_worker_out = {
                "status": "ok",
                "device_mode": "shared_virtual_device",
                "device_valid": True,
                "is_tachyon_device": False,
                "error_recovery_supported": False,
                "requested_power_state": 13,
                "requested_memory_power_state": 1,
                "wakelock_acquired": True,
                "wakelock_released": True,
                "wakelock_acquire_ms": 21.4,
                "wakelock_release_ms": 0.25,
                "total_elapsed_ms": 145.0,
                "active_firmware_version": "cl=962493364 priv=secure",
                "active_runtime_status": "active",
                "active_cur_freq_raw": "230400000",
            }

            with mock.patch.object(gxp, "_load_bionic_helper", return_value=fake_bio):
                # info
                out_info = io.StringIO()
                with (
                    mock.patch.object(gxp, "run_worker", return_value=SAMPLE_CAPI_INFO) as rw_mock,
                    contextlib.redirect_stdout(out_info),
                ):
                    rc_i = gxp.main(
                        [
                            "--json",
                            "--dev-dir", str(p["dev_dir"]),
                            "--sysfs-root", str(p["sysfs_root"]),
                            "--vendor-dir", str(p["vendor_dir"]),
                            "--vendor-fw-dir", str(p["vendor_fw"]),
                            "--lib-dir", str(p["lib_dir"]),
                            "info",
                        ]
                    )
                self.assertEqual(rc_i, 0)
                rw_mock.assert_called_once()
                idata = json.loads(out_info.getvalue())
                self.assertEqual(idata["capi"]["device_family"], "ganymede")
                self.assertEqual(idata["capi"]["device_spec"]["core_count"], 3)

                # probe with named power state ("nom" -> 13)
                out_probe = io.StringIO()
                with (
                    mock.patch.object(gxp, "run_worker", return_value=probe_worker_out) as pw_mock,
                    contextlib.redirect_stdout(out_probe),
                ):
                    rc_p = gxp.main(
                        [
                            "--json",
                            "--dev-dir", str(p["dev_dir"]),
                            "--sysfs-root", str(p["sysfs_root"]),
                            "--vendor-dir", str(p["vendor_dir"]),
                            "--vendor-fw-dir", str(p["vendor_fw"]),
                            "--lib-dir", str(p["lib_dir"]),
                            "probe",
                            "--power-state", "nom",
                            "--hold-ms", "50",
                            "--settle-ms", "0",
                        ]
                    )
                self.assertEqual(rc_p, 0)
                args_passed = pw_mock.call_args.args[0]
                env_passed = pw_mock.call_args.kwargs["extra_env"]
                self.assertEqual(args_passed, ["probe", "13", "50"])
                self.assertIn("HEADLESS_GXP_SYSFS_FW", env_passed)
                self.assertIn("HEADLESS_GXP_SYSFS_PWR", env_passed)
                self.assertIn("HEADLESS_GXP_SYSFS_FREQ", env_passed)
                pdata = json.loads(out_probe.getvalue())
                self.assertTrue(pdata["ok"])
                self.assertTrue(pdata["returned_to_idle"])
                self.assertEqual(pdata["active_cur_freq_mhz"], 230.4)
                self.assertEqual(pdata["probe"]["active_firmware_version"], "cl=962493364 priv=secure")

                # Invalid power state rejected cleanly
                err_bad = io.StringIO()
                with contextlib.redirect_stderr(err_bad):
                    rc_bad = gxp.main(["probe", "--power-state", "bogus"])
                self.assertEqual(rc_bad, 1)
                self.assertIn("invalid power state", err_bad.getvalue())

    def test_run_worker_env_wires_props_preload_and_metrics_shim_first(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = self._make_fake_gxp_tree(pathlib.Path(td))
            rt_paths = {
                "runtime_dir": p["runtime_dir"],
                "bionic_dir": p["runtime_dir"] / "bionic",
                "syslib_dir": p["runtime_dir"] / "syslib64",
                "linker": p["runtime_dir"] / "bionic" / "linker64",
            }

            class FakeBio:
                def verify_trusted_path(self, path: pathlib.Path, **_kw) -> pathlib.Path:
                    return path

                @contextlib.contextmanager
                def use_runtime(self, _rt):
                    yield rt_paths

            captured: dict[str, object] = {}

            def fake_run(cmd, env=None, **_kw):
                captured["cmd"] = cmd
                captured["env"] = env
                m = mock.Mock()
                m.returncode = 0
                m.stdout = json.dumps(SAMPLE_CAPI_INFO) + "\n"
                m.stderr = ""
                return m

            with (
                mock.patch.object(gxp, "_load_bionic_helper", return_value=FakeBio()),
                mock.patch.object(gxp.subprocess, "run", side_effect=fake_run),
            ):
                res = gxp.run_worker(
                    ["info"],
                    lib_dir=p["lib_dir"],
                    runtime_dir=p["runtime_dir"],
                    vendor_dir=p["vendor_dir"],
                )
            self.assertEqual(res["device_family"], "ganymede")
            env_map = captured["env"]
            assert isinstance(env_map, dict)
            self.assertEqual(env_map["LD_PRELOAD"], str(p["lib_dir"] / "shim" / "libheadless_gxp_props.so"))
            ld_entries = env_map["LD_LIBRARY_PATH"].split(":")
            self.assertEqual(ld_entries[0], str(p["lib_dir"] / "shim"))
            self.assertIn(str(rt_paths["syslib_dir"]), ld_entries)

    def test_gxp_sources_invariants_and_lf_endings(self) -> None:
        files = [
            GXP_TOOLS_DIR / "worker.c",
            GXP_TOOLS_DIR / "shim_props.c",
            GXP_TOOLS_DIR / "shim_metrics.c",
            GXP_TOOLS_DIR / "build.sh",
            BIN_DIR / "gxp-ctl",
        ]
        import re

        lan_ip_re = re.compile(rb"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b")
        for path in files:
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, msg=f"CRLF detected in {path}")
            self.assertIsNone(lan_ip_re.search(raw), msg=f"private LAN IP leaked in {path}")

        worker_src = (GXP_TOOLS_DIR / "worker.c").read_text(encoding="utf-8")
        self.assertIn("__libc_init", worker_src)
        self.assertIn("GxpCapi_QueryDeviceCapabilities", worker_src)
        self.assertIn("GxpCapi_AcquireWakelock", worker_src)

        props_src = (GXP_TOOLS_DIR / "shim_props.c").read_text(encoding="utf-8")
        self.assertIn("vendor.gxp.force_disable_tachyon", props_src)

        metrics_src = (GXP_TOOLS_DIR / "shim_metrics.c").read_text(encoding="utf-8")
        self.assertIn("GxpCapi_CreateMetricsLogger", metrics_src)


if __name__ == "__main__":
    unittest.main()
