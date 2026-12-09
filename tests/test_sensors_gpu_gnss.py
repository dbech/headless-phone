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
LIB_DIR = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib"


def _load(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bionic = _load("headless_bionic_mod", LIB_DIR / "headless_bionic.py")
sensors = _load("headless_sensors", BIN_DIR / "sensors-ctl")
gpu = _load("headless_gpu", BIN_DIR / "gpu-ctl")
gnss = _load("headless_gnss", BIN_DIR / "gnss-ctl")
hw_status = _load("headless_hw_status", BIN_DIR / "hw-status")


class TestHwStatus(unittest.TestCase):
    def test_collect_hardware_status_synthetic_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "dev").mkdir()
            (root / "dev" / "kvm").write_text("")
            (root / "dev" / "hwrng").write_text("")
            (root / "dev" / "st21nfc").write_text("")
            (root / "dev" / "video6").write_text("")
            (root / "dev" / "video7").write_text("")
            (root / "dev" / "video12").write_text("")
            (root / "dev" / "lwis-flash-lm3644").write_text("")
            (root / "proc" / "asound").mkdir(parents=True)
            (root / "proc" / "asound" / "cards").write_text(" 0 [soundaoc]: google,aoc-snd-card\n")
            (root / "sys" / "class" / "net" / "wlan0").mkdir(parents=True)
            report = hw_status.collect_hardware_status(root)
            self.assertEqual(report["total_count"], 22)
            self.assertTrue(report["subsystems"]["kvm"]["ready"])
            self.assertTrue(report["subsystems"]["audio"]["ready"])
            self.assertTrue(report["subsystems"]["wifi"]["ready"])
            self.assertTrue(report["subsystems"]["rear_torch"]["ready"])
            self.assertFalse(report["subsystems"]["mali_gpu"]["ready"])


class TestBionicHelper(unittest.TestCase):
    def test_build_ld_library_path_order(self) -> None:
        rt = pathlib.PurePosixPath("/run/test-bionic")
        ld = bionic.build_ld_library_path(
            extra_prepend=["/shim/a"],
            extra_append=["/extra/b"],
            paths={
                "bionic_dir": rt / "runtime" / "bionic",
                "syslib_dir": rt / "runtime" / "syslib64",
            },
        )
        parts = ld.split(":")
        self.assertEqual(parts[0], "/shim/a")
        self.assertEqual(parts[1], "/run/test-bionic/runtime/bionic")
        self.assertEqual(parts[2], "/run/test-bionic/runtime/syslib64")
        self.assertIn("/vendor/lib64/egl", parts)
        self.assertEqual(parts[-1], "/extra/b")

    def test_refuses_unowned_nonempty_dir_and_bad_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "foreign.txt").write_text("keep me\n")
            with self.assertRaises(RuntimeError):
                bionic._validate_claimable_runtime_dir(d)
            with self.assertRaises(RuntimeError):
                with bionic._runtime_lock(d, exclusive=True, create=True):
                    pass
            # Must not even have created .lock inside the unowned directory
            self.assertFalse((d / ".lock").exists())
            self.assertFalse(bionic.is_runtime_ready(d))

    def test_mountpoint_detection_unescapes_octal_and_preserves_unicode_whitespace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = pathlib.Path(td) / "mounts"
            pmi = pathlib.Path(td) / "mountinfo"
            nbsp_dir = "/run/stage\u00a0dir"
            pm.write_text(
                f"/dev/loop0 /run/stage\\040dir/apex ext4 ro 0 0\n"
                f"/dev/loop1 {nbsp_dir}/apex ext4 ro 0 0\n",
                encoding="utf-8",
            )
            pmi.write_text(
                f"55 1 7:1 / {nbsp_dir}/apex ro - ext4 /dev/loop1 ro\n",
                encoding="utf-8",
            )
            self.assertTrue(bionic.is_mountpoint_active(pathlib.PurePosixPath("/run/stage dir"), proc_mounts=pm))
            self.assertTrue(bionic.is_mountpoint_active(pathlib.PurePosixPath("/run/stage dir/apex"), proc_mounts=pm))
            self.assertTrue(bionic.is_mountpoint_active(pathlib.PurePosixPath(nbsp_dir), proc_mounts=pm))
            self.assertTrue(bionic.is_mountpoint_active(pathlib.PurePosixPath(f"{nbsp_dir}/apex"), proc_mounts=pm))
            self.assertFalse(bionic.is_mountpoint_active(pathlib.PurePosixPath("/run/other"), proc_mounts=pm))
            entries = bionic.get_exact_mountinfo_entries(
                pathlib.PurePosixPath(f"{nbsp_dir}/apex"), proc_mountinfo=pmi
            )
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["mount_id"], 55)
            self.assertEqual(entries[0]["mount_point"], f"{nbsp_dir}/apex")

    def test_cleanup_stage_dir_refuses_foreign_mounts_and_verifies_owned_mounts(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            stage = root / ".stage-test"
            (stage / "sys").mkdir(parents=True)
            (stage / "apex").mkdir(parents=True)
            dm_name = "headless-bio-sys-1234-5678"
            (stage / bionic.STAGE_MARKER_FILE).write_text(bionic.STAGE_MARKER_CONTENT)
            (stage / bionic.STAGE_DM_NAME_FILE).write_text(dm_name + "\n")
            apex_backing = (stage / "sys" / "system" / "apex" / "com.android.runtime.apex").as_posix()
            bionic._write_stage_meta(
                stage,
                {
                    "dm_name": dm_name,
                    "sys_mount_id": 101,
                    "apex_mount_id": 102,
                    "apex_backing": apex_backing,
                    "apex_offset": 4096,
                    "apex_sizelimit": 8192,
                },
            )
            pm = root / "mounts"
            pmi = root / "mountinfo"
            sys_dev = root / "sys_dev_block"
            sys_mnt_p = (stage / "sys").as_posix()
            apex_mnt_p = (stage / "apex").as_posix()

            # 1) Foreign bind mount at sys and foreign filesystem at apex -> NEVER unmount, preserve stage
            pm.write_text(
                f"/dev/sda1 {sys_mnt_p} ext4 ro 0 0\n"
                f"tmpfs {apex_mnt_p} tmpfs rw 0 0\n"
            )
            pmi.write_text(
                f"901 1 8:1 /foreign_sub {sys_mnt_p} ro - ext4 /dev/sda1 ro\n"
                f"902 1 0:42 / {apex_mnt_p} rw - tmpfs tmpfs rw\n"
            )
            with mock.patch.object(bionic.subprocess, "run") as run_mock:
                errs = bionic._cleanup_stage_dir(
                    stage, proc_mounts=pm, proc_mountinfo=pmi, sys_dev_block=sys_dev
                )
            run_mock.assert_not_called()
            self.assertTrue(stage.exists())
            self.assertTrue(any("refusing to unmount unverified mount" in e for e in errs))

            # 1b) Active mounts matching DM/loop source but missing recorded mount_id -> refuse & preserve stage
            bionic._write_stage_meta(
                stage,
                {
                    "dm_name": dm_name,
                    "apex_backing": apex_backing,
                    "apex_offset": 4096,
                    "apex_sizelimit": 8192,
                },
            )
            pm.write_text(
                f"/dev/mapper/{dm_name} {sys_mnt_p} ext4 ro 0 0\n"
                f"/dev/loop3 {apex_mnt_p} ext4 ro 0 0\n"
            )
            pmi.write_text(
                f"101 1 253:7 / {sys_mnt_p} ro,relatime - ext4 /dev/mapper/{dm_name} ro\n"
                f"102 1 7:3 / {apex_mnt_p} ro,relatime - ext4 /dev/loop3 ro\n"
            )
            with mock.patch.object(bionic.subprocess, "run") as run_mock_noid:
                errs_noid = bionic._cleanup_stage_dir(
                    stage, proc_mounts=pm, proc_mountinfo=pmi, sys_dev_block=sys_dev
                )
            run_mock_noid.assert_not_called()
            self.assertTrue(stage.exists())
            self.assertTrue(any("missing recorded mount_id" in e for e in errs_noid))

            # Restore full metadata with recorded mount_ids for verified cleanup check
            bionic._write_stage_meta(
                stage,
                {
                    "dm_name": dm_name,
                    "sys_mount_id": 101,
                    "apex_mount_id": 102,
                    "apex_backing": apex_backing,
                    "apex_offset": 4096,
                    "apex_sizelimit": 8192,
                },
            )

            # 2) Verified owned DM + APEX loop mounts -> cleanly unmounted and stage removed
            import os

            sysfs_attrs = {
                ("253:7", "dm/name"): dm_name,
                ("7:3", "loop/backing_file"): apex_backing,
                ("7:3", "loop/offset"): "4096",
                ("7:3", "loop/sizelimit"): "8192",
            }
            if os.name == "posix":
                (sys_dev / "253:7" / "dm").mkdir(parents=True)
                (sys_dev / "253:7" / "dm" / "name").write_text(dm_name + "\n")
                (sys_dev / "7:3" / "loop").mkdir(parents=True)
                (sys_dev / "7:3" / "loop" / "backing_file").write_text(apex_backing + "\n")
                (sys_dev / "7:3" / "loop" / "offset").write_text("4096\n")
                (sys_dev / "7:3" / "loop" / "sizelimit").write_text("8192\n")
            pm.write_text(
                f"/dev/mapper/{dm_name} {sys_mnt_p} ext4 ro 0 0\n"
                f"/dev/loop3 {apex_mnt_p} ext4 ro 0 0\n"
            )
            pmi.write_text(
                f"101 1 253:7 / {sys_mnt_p} ro,relatime - ext4 /dev/mapper/{dm_name} ro\n"
                f"102 1 7:3 / {apex_mnt_p} ro,relatime - ext4 /dev/loop3 ro\n"
            )
            calls: list[list[str]] = []

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                if cmd[0] == "umount":
                    target = pathlib.Path(cmd[1]).as_posix()
                    remaining = [ln for ln in pm.read_text().splitlines() if f" {target} " not in ln]
                    pm.write_text("\n".join(remaining) + ("\n" if remaining else ""))
                return mock.Mock(returncode=0, stdout="", stderr="")

            def fake_read_attr(_base, maj_min, rel):
                if (maj_min, rel) not in sysfs_attrs:
                    raise FileNotFoundError(rel)
                return sysfs_attrs[(maj_min, rel)]

            import contextlib

            ctx_attr = (
                mock.patch.object(bionic, "_read_sysfs_block_attr", side_effect=fake_read_attr)
                if os.name != "posix"
                else contextlib.nullcontext()
            )
            with (
                ctx_attr,
                mock.patch.object(bionic.subprocess, "run", side_effect=fake_run),
                mock.patch.object(bionic, "_dm_exists", return_value=True),
            ):
                errs2 = bionic._cleanup_stage_dir(
                    stage, proc_mounts=pm, proc_mountinfo=pmi, sys_dev_block=sys_dev
                )
            self.assertEqual(errs2, [])
            self.assertFalse(stage.exists())
            self.assertEqual([c[0] for c in calls], ["umount", "umount", "dmsetup"])

    def test_prune_old_generations_failure_preserves_published_generation(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td)
            old_gen = rt / ".runtime.1.1"
            new_gen = rt / ".runtime.2.2"
            for g in (old_gen, new_gen):
                g.mkdir()
                (g / bionic.GEN_MARKER_FILE).write_text(bionic.GEN_MARKER_CONTENT)
            (rt / "runtime").symlink_to(new_gen.name)
            with mock.patch.object(bionic, "is_mountpoint_active", side_effect=OSError("proc unavailable")):
                bionic._prune_old_generations(rt, keep_gen_dir=new_gen)
            # Published generation and symlink must remain intact
            self.assertTrue(new_gen.exists())
            self.assertTrue((rt / "runtime").is_symlink())
            self.assertEqual((rt / "runtime").resolve(), new_gen.resolve())

    def test_android_compat_sysctl_preflight_checks_and_stderr_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ps = root / "proc_sys"
            (ps / "kernel").mkdir(parents=True)
            (ps / "vm").mkdir(parents=True)
            fake_mali_dev = root / "dev" / "mali0"
            fake_mali_dev.parent.mkdir(parents=True)
            fake_mali_dev.write_text("", encoding="utf-8")
            fake_mali_lib = root / "vendor" / "lib64" / "egl" / "libGLES_mali.so"
            fake_mali_lib.parent.mkdir(parents=True)
            fake_mali_lib.write_text("", encoding="utf-8")
            missing_mali_paths = (root / "no_mali0", root / "no_libGLES_mali.so")

            # 1. Healthy Android-compatible values + 5-digit boundary -> zero warnings (even with Mali)
            (ps / "kernel" / "pid_max").write_text("32768\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("1048576\n", encoding="utf-8")
            self.assertEqual(
                bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=1234, mali_paths=(fake_mali_dev,)),
                [],
            )

            (ps / "kernel" / "pid_max").write_text("99999\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("262144\n", encoding="utf-8")
            self.assertEqual(
                bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=99999, mali_paths=(fake_mali_dev,)),
                [],
            )

            # 2. Debian defaults (pid_max=4194304, max_map_count=65530) on Mali -> both warnings on stderr only
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("65530\n", encoding="utf-8")
            buf_err = io.StringIO()
            buf_out = io.StringIO()
            with contextlib.redirect_stdout(buf_out):
                warns = bionic.warn_android_compat_sysctls(
                    "gpu-ctl", proc_sys_root=ps, current_pid=4200, mali_paths=(fake_mali_dev,), stream=buf_err
                )
            self.assertEqual(len(warns), 2)
            self.assertEqual(buf_out.getvalue(), "")
            err_txt = buf_err.getvalue()
            self.assertIn("[gpu-ctl] WARNING:", err_txt)
            self.assertIn("kernel.pid_max=4194304", err_txt)
            self.assertIn("malitl_%d_%p", err_txt)
            self.assertIn("CL_OUT_OF_HOST_MEMORY", err_txt)
            self.assertIn("kernel.pid_max = 32768", err_txt)
            self.assertIn("vm.max_map_count=65530", err_txt)
            self.assertIn("vm.max_map_count = 1048576", err_txt)

            # 2b. Non-Mali platforms (PowerVR rango / Adreno pdx223): Mali PID warning MUST NOT fire,
            #     while Bionic vm.max_map_count warning STILL fires!
            self.assertFalse(bionic.is_mali_present(missing_mali_paths))
            warns_non_mali = bionic.check_android_compat_sysctls(
                proc_sys_root=ps, current_pid=150000, mali_paths=missing_mali_paths
            )
            self.assertEqual(len(warns_non_mali), 1)
            self.assertIn("vm.max_map_count=65530", warns_non_mali[0])
            self.assertNotIn("malitl_%d_%p", warns_non_mali[0])

            # Non-Mali with healthy vm.max_map_count and high pid_max / 6-digit PID -> zero warnings
            (ps / "vm" / "max_map_count").write_text("1048576\n", encoding="utf-8")
            self.assertEqual(
                bionic.check_android_compat_sysctls(
                    proc_sys_root=ps, current_pid=150000, mali_paths=missing_mali_paths
                ),
                [],
            )

            # Either /dev/mali0 OR /vendor/lib64/egl/libGLES_mali.so alone enables Mali PID guard
            self.assertTrue(bionic.is_mali_present((root / "no_mali0", fake_mali_lib)))
            warns_lib_only = bionic.check_android_compat_sysctls(
                proc_sys_root=ps, current_pid=1234, mali_paths=(root / "no_mali0", fake_mali_lib)
            )
            self.assertEqual(len(warns_lib_only), 1)
            self.assertIn("kernel.pid_max=4194304", warns_lib_only[0])

            # 3. Safe pid_max=32768, safe max_map_count, but current PID > 99999 on Mali -> warns about 6-digit PID
            (ps / "kernel" / "pid_max").write_text("32768\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("1048576\n", encoding="utf-8")
            warns_pid = bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=100000, mali_present=True)
            self.assertEqual(len(warns_pid), 1)
            self.assertIn("current PID=100000", warns_pid[0])
            self.assertIn("malitl_%d_%p", warns_pid[0])

            # 4. Both pid_max > 99999 and current_pid > 99999 on Mali -> single combined Mali PID warning
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            warns_both = bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=150000, mali_present=True)
            self.assertEqual(len(warns_both), 1)
            self.assertIn("kernel.pid_max=4194304", warns_both[0])
            self.assertIn("current PID=150000", warns_both[0])

            # 5. Missing proc_sys_root with default current_pid=None stays silent on non-Linux,
            #    while on Linux with Mali + missing /proc/sys and 6-digit os.getpid() still warns!
            missing_ps = pathlib.Path(td) / "no_proc_sys"
            with mock.patch.object(bionic.sys, "platform", "win32"):
                self.assertEqual(
                    bionic.check_android_compat_sysctls(proc_sys_root=missing_ps, mali_present=True), []
                )
            with (
                mock.patch.object(bionic.sys, "platform", "linux"),
                mock.patch.object(bionic.os, "getpid", return_value=100000),
            ):
                warns_hidden_proc = bionic.check_android_compat_sysctls(proc_sys_root=missing_ps, mali_present=True)
                self.assertEqual(len(warns_hidden_proc), 1)
                self.assertIn("current PID=100000", warns_hidden_proc[0])
                self.assertEqual(
                    bionic.check_android_compat_sysctls(proc_sys_root=missing_ps, mali_present=False), []
                )

            # 6. Missing stderr (None) never leaks to stdout; BrokenPipeError on stderr never aborts launch
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("65530\n", encoding="utf-8")
            buf_none_out = io.StringIO()
            with (
                mock.patch.object(bionic.sys, "stderr", None),
                contextlib.redirect_stdout(buf_none_out),
            ):
                warns_none = bionic.warn_android_compat_sysctls(
                    "gpu-ctl", proc_sys_root=ps, current_pid=1234, mali_present=True
                )
            self.assertEqual(len(warns_none), 2)
            self.assertEqual(buf_none_out.getvalue(), "")

            class _BrokenStream:
                def write(self, _s: str) -> int:
                    raise BrokenPipeError("closed stderr pipe")

                def flush(self) -> None:
                    raise BrokenPipeError("closed stderr pipe")

            warns_broken = bionic.warn_android_compat_sysctls(
                "gpu-ctl",
                proc_sys_root=ps,
                current_pid=1234,
                mali_present=True,
                stream=_BrokenStream(),  # type: ignore[arg-type]
            )
            self.assertEqual(len(warns_broken), 2)

            # 7. Real subprocess with closed stderr pipe must still exit 0 (not 120) with clean JSON stdout
            import os
            import subprocess

            r_err, w_err = os.pipe()
            os.close(r_err)
            try:
                child_code = (
                    "import importlib.util, json, pathlib; "
                    f"spec = importlib.util.spec_from_file_location('hb', {str(LIB_DIR / 'headless_bionic.py')!r}); "
                    "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
                    f"mod.warn_android_compat_sysctls('gpu-ctl', proc_sys_root=pathlib.Path({str(ps)!r}), current_pid=1234, mali_present=True); "
                    "print(json.dumps({'ok': True}))"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", child_code],
                    stdout=subprocess.PIPE,
                    stderr=w_err,
                    text=True,
                    check=False,
                )
            finally:
                os.close(w_err)
            self.assertEqual(proc.returncode, 0, f"expected rc=0 with closed stderr pipe, got {proc.returncode}")
            self.assertEqual(json.loads(proc.stdout), {"ok": True})


class TestSensors(unittest.TestCase):
    def test_select_sensor_handles_and_formatting(self) -> None:
        catalog = [
            {"handle": 65537, "type": 1, "name": "LSM6DSR Accelerometer"},
            {"handle": 65540, "type": 4, "name": "LSM6DSR Gyroscope"},
            {"handle": 65542, "type": 6, "name": "ICP10101 Pressure Sensor"},
            {"handle": 65558, "type": 65538, "name": "LSM6DSR Temperature"},
        ]
        chosen = sensors.select_sensor_handles(catalog, "accel,baro,imu_temp,65540")
        self.assertEqual([s["handle"] for s in chosen], [65537, 65542, 65558, 65540])

        by_h = {s["handle"]: s for s in catalog}
        line = sensors.format_sample_line(
            {"handle": 65542, "type": 6, "values": [1007.65, 0.0, 0.0]}, by_h
        )
        self.assertIn("ICP10101 Pressure Sensor", line)
        self.assertIn("1007.6500", line)
        self.assertIn("hPa", line)

    def test_hinge_angle_alias_units_and_lf_endings(self) -> None:
        self.assertNotIn(b"\r", (BIN_DIR / "sensors-ctl").read_bytes(), "CRLF detected in sensors-ctl")
        self.assertEqual(sensors.DEFAULT_USF_SYSFS, pathlib.Path("/sys/devices/platform/19000000.aoc/com.google.usf"))
        self.assertEqual(sensors.SENSOR_ALIASES["hinge"], 36)
        self.assertEqual(sensors.TYPE_UNITS[36], ("deg", 1))
        desc = sensors.build_parser().description or ""
        self.assertIn("GS101", desc)
        self.assertIn("Tensor G5", desc)

        catalog = [
            {"handle": 65537, "type": 1, "name": "LSM6DSR Accelerometer"},
            {"handle": 65600, "type": 36, "name": "Hinge Angle Sensor"},
        ]
        self.assertEqual([s["handle"] for s in sensors.select_sensor_handles(catalog, "hinge")], [65600])
        self.assertEqual([s["handle"] for s in sensors.select_sensor_handles(catalog, "36")], [65600])
        self.assertEqual([s["handle"] for s in sensors.select_sensor_handles(catalog, "all")], [65537, 65600])

        line = sensors.format_sample_line(
            {"handle": 65600, "type": 36, "values": [179.5, 99.0, 88.0]},
            {65600: catalog[1]},
        )
        self.assertIn("Hinge Angle Sensor", line)
        self.assertIn("[179.5000] deg", line)
        self.assertNotIn("99.0", line)

    def test_discover_usf_sysfs_and_driver_binding(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bus_devs = root / "sys" / "bus" / "aoc" / "devices"
            plat_dir = root / "sys" / "devices" / "platform"
            drivers_dir = root / "sys" / "bus" / "aoc" / "drivers"

            # 1. Empty sysfs -> falls back to GS101 DEFAULT_USF_SYSFS
            self.assertEqual(
                sensors.discover_usf_sysfs(aoc_bus_devices=bus_devs, platform_dir=plat_dir),
                sensors.DEFAULT_USF_SYSFS,
            )

            # 2. Platform glob finds non-GS101 Tensor G5 AoC address (2a000000.aoc)
            t5_aoc = plat_dir / "2a000000.aoc"
            t5_usf = t5_aoc / "com.google.usf"
            t5_usf_nwu = t5_aoc / "com.google.usf.non_wake_up"
            t5_usf.mkdir(parents=True)
            t5_usf_nwu.mkdir(parents=True)
            self.assertEqual(
                sensors.discover_usf_sysfs(aoc_bus_devices=bus_devs, platform_dir=plat_dir),
                t5_usf,
            )

            # 3. /sys/bus/aoc/devices/com.google.usf takes priority and resolves symlink
            t5_alt_usf = plat_dir / "2b000000.aoc" / "com.google.usf"
            t5_alt_usf.mkdir(parents=True)
            bus_devs.mkdir(parents=True)
            if os.name == "posix":
                os.symlink(str(t5_alt_usf), bus_devs / "com.google.usf")
                self.assertEqual(
                    sensors.discover_usf_sysfs(aoc_bus_devices=bus_devs, platform_dir=plat_dir),
                    t5_alt_usf.resolve(),
                )
                # Broken bus symlink falls through to platform glob
                (bus_devs / "com.google.usf").unlink()
                os.symlink(str(root / "does_not_exist"), bus_devs / "com.google.usf")
                self.assertEqual(
                    sensors.discover_usf_sysfs(aoc_bus_devices=bus_devs, platform_dir=plat_dir),
                    t5_usf,
                )
                (bus_devs / "com.google.usf").unlink()
                os.symlink(str(t5_usf), bus_devs / "com.google.usf")

                # 4. Dynamic get_usf_driver & ensure_aoc_channel_driver unbind aoc_char -> bind aoc_chan
                (drivers_dir / "aoc_char").mkdir(parents=True)
                (drivers_dir / "aoc_chan").mkdir(parents=True)
                char_unbind = drivers_dir / "aoc_char" / "unbind"
                chan_bind = drivers_dir / "aoc_chan" / "bind"
                char_unbind.write_text("", encoding="utf-8")
                chan_bind.write_text("", encoding="utf-8")
                os.symlink(str(drivers_dir / "aoc_char"), t5_usf / "driver")
                os.symlink(str(drivers_dir / "aoc_char"), t5_usf_nwu / "driver")

                with (
                    mock.patch.object(sensors, "DEFAULT_AOC_BUS_DEVICES", bus_devs),
                    mock.patch.object(sensors, "DEFAULT_PLATFORM_DEVICES", plat_dir),
                ):
                    self.assertEqual(sensors.get_usf_driver(), "aoc_char")

                    unbinds: list[str] = []
                    binds: list[str] = []
                    real_open = open

                    def fake_open(path, mode="r", *a, **kw):
                        p = pathlib.Path(path)
                        if "w" in mode and p == char_unbind:
                            class _UnbindWriter:
                                def __enter__(self):
                                    return self
                                def __exit__(self, *_exc):
                                    return False
                                def write(self, dev_name: str) -> int:
                                    unbinds.append(dev_name)
                                    link = t5_aoc / dev_name / "driver"
                                    if link.is_symlink():
                                        link.unlink()
                                    return len(dev_name)
                            return _UnbindWriter()
                        if "w" in mode and p == chan_bind:
                            class _BindWriter:
                                def __enter__(self):
                                    return self
                                def __exit__(self, *_exc):
                                    return False
                                def write(self, dev_name: str) -> int:
                                    binds.append(dev_name)
                                    link = t5_aoc / dev_name / "driver"
                                    if link.is_symlink():
                                        link.unlink()
                                    os.symlink(str(drivers_dir / "aoc_chan"), link)
                                    return len(dev_name)
                            return _BindWriter()
                        return real_open(path, mode, *a, **kw)

                    with (
                        mock.patch.object(
                            sensors.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
                        ),
                        mock.patch("builtins.open", side_effect=fake_open),
                    ):
                        final_drv = sensors.ensure_aoc_channel_driver(drivers_dir=drivers_dir)
                    self.assertEqual(final_drv, "aoc_chan")
                    self.assertEqual(unbinds, ["com.google.usf", "com.google.usf.non_wake_up"])
                    self.assertEqual(binds, ["com.google.usf", "com.google.usf.non_wake_up"])

                # 5. Explicit usf_sysfs argument still respected (GS101 backward compatibility)
                gs101_usf = plat_dir / "19000000.aoc" / "com.google.usf"
                gs101_usf.mkdir(parents=True)
                os.symlink(str(drivers_dir / "aoc_chan"), gs101_usf / "driver")
                self.assertEqual(sensors.get_usf_driver(gs101_usf), "aoc_chan")
                self.assertEqual(
                    sensors.ensure_aoc_channel_driver(usf_sysfs=gs101_usf, drivers_dir=drivers_dir),
                    "aoc_chan",
                )

    def test_hinge_hall_discovery_states_and_subcommand(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            hall_drv_dir = root / "sys" / "bus" / "platform" / "drivers" / "hall_sensor"
            plat_dir = root / "sys" / "devices" / "platform"
            proc_input = root / "proc" / "bus" / "input" / "devices"
            proc_input.parent.mkdir(parents=True)

            # 1. Non-foldable device (no hall_sensor sysfs, unrelated input devices only)
            proc_input.write_text(
                "I: Bus=0019 Vendor=0001 Product=0001 Version=0100\n"
                'N: Name="gpio-keys"\n'
                "H: Handlers=kbd event0\n"
                "B: EV=3\n"
                "B: KEY=100000 0 0 0\n\n"
                "I: Bus=0019 Vendor=0000 Product=0005 Version=0000\n"
                'N: Name="Lid Switch"\n'
                "H: Handlers=event1\n"
                "B: EV=21\n"
                "B: SW=1\n",
                encoding="utf-8",
            )
            absent = sensors.read_hinge_hall_status(
                hall_driver_dir=hall_drv_dir, platform_dir=plat_dir, proc_input_devices=proc_input
            )
            self.assertFalse(absent["present"])
            self.assertIsNone(absent["sysfs_path"])
            self.assertIsNone(absent["state"])
            self.assertIsNone(absent["folded"])
            self.assertIsNone(absent["input_event"])

            # CLI `hinge` on non-foldable exits non-zero cleanly (human + --json)
            with (
                mock.patch.object(sensors, "DEFAULT_HALL_DRIVER_DIR", hall_drv_dir),
                mock.patch.object(sensors, "DEFAULT_PLATFORM_DEVICES", plat_dir),
                mock.patch.object(sensors, "DEFAULT_PROC_INPUT_DEVICES", proc_input),
            ):
                out_h, err_h = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_h), contextlib.redirect_stderr(err_h):
                    rc_h = sensors.main(["hinge"])
                self.assertEqual(rc_h, 1)
                self.assertEqual(out_h.getvalue(), "")
                self.assertIn("hall_sensor", err_h.getvalue())

                out_j = io.StringIO()
                with contextlib.redirect_stdout(out_j):
                    rc_j = sensors.main(["hinge", "--json"])
                self.assertEqual(rc_j, 1)
                payload_j = json.loads(out_j.getvalue())
                self.assertFalse(payload_j["present"])
                self.assertIn("error", payload_j)

            # 2. Foldable rango: hall_sensor driver dir + /proc/bus/input/devices ("hall effect sensor"), state=0 (unfolded)
            hall_plat = plat_dir / "soc:hall_sensor"
            hall_plat.mkdir(parents=True)
            (hall_plat / "state").write_text("0\n", encoding="utf-8")
            (hall_plat / "enable").write_text("", encoding="utf-8")
            hall_drv_dir.mkdir(parents=True)
            (hall_drv_dir / "bind").write_text("", encoding="utf-8")
            (hall_drv_dir / "unbind").write_text("", encoding="utf-8")
            (hall_drv_dir / "uevent").write_text("", encoding="utf-8")
            fake_mod = root / "sys" / "module" / "hall_sensor"
            fake_mod.mkdir(parents=True)
            if os.name == "posix":
                os.symlink(str(fake_mod), hall_drv_dir / "module")
                os.symlink(str(hall_plat), hall_drv_dir / "soc:hall_sensor")

            proc_input.write_text(
                "I: Bus=0019 Vendor=0001 Product=0001 Version=0100\n"
                'N: Name="gpio-keys"\n'
                "H: Handlers=kbd event0\n"
                "B: EV=3\n\n"
                "I: Bus=0019 Vendor=0000 Product=0000 Version=0000\n"
                'N: Name="hall effect sensor"\n'
                "P: Phys=\n"
                "S: Sysfs=/devices/platform/soc:hall_sensor/input/input4\n"
                "H: Handlers=event4\n"
                "B: EV=21\n"
                "B: SW=1\n",
                encoding="utf-8",
            )
            unfolded = sensors.read_hinge_hall_status(
                hall_driver_dir=hall_drv_dir, platform_dir=plat_dir, proc_input_devices=proc_input
            )
            self.assertTrue(unfolded["present"])
            self.assertEqual(unfolded["sysfs_path"], str(hall_plat.resolve()))
            self.assertEqual(unfolded["state"], 0)
            self.assertIs(unfolded["folded"], False)
            self.assertEqual(unfolded["posture"], "unfolded")
            self.assertEqual(unfolded["input_event"], "/dev/input/event4")
            self.assertEqual(unfolded["input_name"], "hall effect sensor")

            # Verify both `sensors-ctl hinge --json` and `sensors-ctl --json hinge` and human output
            with (
                mock.patch.object(sensors, "DEFAULT_HALL_DRIVER_DIR", hall_drv_dir),
                mock.patch.object(sensors, "DEFAULT_PLATFORM_DEVICES", plat_dir),
                mock.patch.object(sensors, "DEFAULT_PROC_INPUT_DEVICES", proc_input),
            ):
                for argv in (["hinge", "--json"], ["--json", "hinge"]):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = sensors.main(argv)
                    self.assertEqual(rc, 0)
                    parsed = json.loads(buf.getvalue())
                    self.assertTrue(parsed["present"])
                    self.assertEqual(parsed["state"], 0)
                    self.assertIs(parsed["folded"], False)
                    self.assertEqual(parsed["input_event"], "/dev/input/event4")

                buf_txt = io.StringIO()
                with contextlib.redirect_stdout(buf_txt):
                    rc_txt = sensors.main(["hinge"])
                self.assertEqual(rc_txt, 0)
                self.assertIn("unfolded (open) (state=0)", buf_txt.getvalue())
                self.assertIn("/dev/input/event4", buf_txt.getvalue())

            # 3. Platform *hall* fallback (no hall_driver_dir) with state=1 (folded)
            (hall_plat / "state").write_text("1\n", encoding="utf-8")
            folded = sensors.read_hinge_hall_status(
                hall_driver_dir=root / "no_hall_drv", platform_dir=plat_dir, proc_input_devices=proc_input
            )
            self.assertTrue(folded["present"])
            self.assertEqual(folded["state"], 1)
            self.assertIs(folded["folded"], True)
            self.assertEqual(folded["posture"], "folded")
            self.assertEqual(folded["input_event"], "/dev/input/event4")

            with (
                mock.patch.object(sensors, "DEFAULT_HALL_DRIVER_DIR", root / "no_hall_drv"),
                mock.patch.object(sensors, "DEFAULT_PLATFORM_DEVICES", plat_dir),
                mock.patch.object(sensors, "DEFAULT_PROC_INPUT_DEVICES", proc_input),
            ):
                buf_f = io.StringIO()
                with contextlib.redirect_stdout(buf_f):
                    self.assertEqual(sensors.main(["hinge"]), 0)
                self.assertIn("folded (closed) (state=1)", buf_f.getvalue())

            # 4. Unexpected state value -> folded is None; input-only detection -> present=True, state=None
            (hall_plat / "state").write_text("2\n", encoding="utf-8")
            weird = sensors.read_hinge_hall_status(
                hall_driver_dir=root / "no_hall_drv", platform_dir=plat_dir, proc_input_devices=proc_input
            )
            self.assertTrue(weird["present"])
            self.assertEqual(weird["state"], 2)
            self.assertIsNone(weird["folded"])

            input_only = sensors.read_hinge_hall_status(
                hall_driver_dir=root / "no_hall_drv",
                platform_dir=root / "no_plat",
                proc_input_devices=proc_input,
            )
            self.assertTrue(input_only["present"])
            self.assertIsNone(input_only["sysfs_path"])
            self.assertIsNone(input_only["state"])
            self.assertIsNone(input_only["folded"])
            self.assertEqual(input_only["input_event"], "/dev/input/event4")

    def test_status_reports_usf_sysfs_and_hinge_hall_preserving_gs101_keys(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bus_devs = root / "sys" / "bus" / "aoc" / "devices"
            plat_dir = root / "sys" / "devices" / "platform"
            drivers_dir = root / "sys" / "bus" / "aoc" / "drivers"
            (drivers_dir / "aoc_chan").mkdir(parents=True)
            usf_dev = root / "dev" / "acd-com.google.usf"
            usf_dev.parent.mkdir(parents=True)
            usf_dev.write_text("", encoding="utf-8")
            vendor_hal = root / "vendor" / "lib64" / "sensors.usf.so"
            vendor_hal.parent.mkdir(parents=True)
            vendor_hal.write_bytes(b"\x7fELF")
            lib_dir = root / "lib"
            lib_dir.mkdir()
            (lib_dir / "headless-sensors-worker").write_bytes(b"\x7fELF")
            persist_dev = root / "dev" / "persist"
            persist_dev.write_text("", encoding="utf-8")

            t5_usf = plat_dir / "2a000000.aoc" / "com.google.usf"
            t5_usf.mkdir(parents=True)
            bus_devs.mkdir(parents=True)
            if os.name == "posix":
                os.symlink(str(drivers_dir / "aoc_chan"), t5_usf / "driver")
                os.symlink(str(t5_usf), bus_devs / "com.google.usf")

            hall_plat = plat_dir / "hall_sensor"
            hall_plat.mkdir(parents=True)
            (hall_plat / "state").write_text("0\n", encoding="utf-8")
            proc_input = root / "proc_input"
            proc_input.write_text(
                'N: Name="hall effect sensor"\nH: Handlers=event3\nB: EV=21\nB: SW=1\n',
                encoding="utf-8",
            )

            fake_bio = mock.Mock()
            fake_bio.is_runtime_ready.return_value = True

            # 1. Foldable Tensor G5 status (JSON + human)
            with (
                mock.patch.object(sensors, "_load_bionic_helper", return_value=fake_bio),
                mock.patch.object(sensors, "DEFAULT_USF_DEV", usf_dev),
                mock.patch.object(sensors, "DEFAULT_VENDOR_HAL", vendor_hal),
                mock.patch.object(sensors, "DEFAULT_PERSIST_DEV", persist_dev),
                mock.patch.object(sensors, "DEFAULT_AOC_BUS_DEVICES", bus_devs),
                mock.patch.object(sensors, "DEFAULT_PLATFORM_DEVICES", plat_dir),
                mock.patch.object(sensors, "DEFAULT_HALL_DRIVER_DIR", root / "no_drv"),
                mock.patch.object(sensors, "DEFAULT_PROC_INPUT_DEVICES", proc_input),
            ):
                buf_json = io.StringIO()
                with contextlib.redirect_stdout(buf_json):
                    rc = sensors.main(["--lib-dir", str(lib_dir), "--json", "status"])
                self.assertEqual(rc, 0)
                st = json.loads(buf_json.getvalue())
                # All legacy GS101 JSON keys intact
                for key in (
                    "usf_device",
                    "usf_present",
                    "usf_driver",
                    "aoc_channel_ok",
                    "vendor_hal_present",
                    "worker_present",
                    "bionic_ready",
                    "persist_partition_present",
                    "ready",
                ):
                    self.assertIn(key, st)
                self.assertTrue(st["ready"])
                self.assertEqual(st["usf_driver"], "aoc_chan")
                self.assertEqual(st["usf_sysfs"], str(t5_usf.resolve()))
                self.assertTrue(st["hinge_hall"]["present"])
                self.assertEqual(st["hinge_hall"]["state"], 0)
                self.assertIs(st["hinge_hall"]["folded"], False)
                self.assertEqual(st["hinge_hall"]["input_event"], "/dev/input/event3")

                buf_txt = io.StringIO()
                with contextlib.redirect_stdout(buf_txt):
                    rc_txt = sensors.main(["--lib-dir", str(lib_dir), "status"])
                self.assertEqual(rc_txt, 0)
                txt = buf_txt.getvalue()
                self.assertIn("AoC Context Hub Sensors: READY", txt)
                self.assertIn("USF sysfs:", txt)
                self.assertIn("Hinge Hall:", txt)
                self.assertIn("unfolded (open, state=0)", txt)

            # 2. Non-foldable GS101 status: ready=True, hinge_hall.present=False, human omits Hinge Hall
            gs_plat = root / "gs_plat"
            gs_usf = gs_plat / "19000000.aoc" / "com.google.usf"
            gs_usf.mkdir(parents=True)
            if os.name == "posix":
                os.symlink(str(drivers_dir / "aoc_chan"), gs_usf / "driver")
            with (
                mock.patch.object(sensors, "_load_bionic_helper", return_value=fake_bio),
                mock.patch.object(sensors, "DEFAULT_USF_DEV", usf_dev),
                mock.patch.object(sensors, "DEFAULT_VENDOR_HAL", vendor_hal),
                mock.patch.object(sensors, "DEFAULT_PERSIST_DEV", persist_dev),
                mock.patch.object(sensors, "DEFAULT_AOC_BUS_DEVICES", root / "no_bus"),
                mock.patch.object(sensors, "DEFAULT_PLATFORM_DEVICES", gs_plat),
                mock.patch.object(sensors, "DEFAULT_HALL_DRIVER_DIR", root / "no_drv"),
                mock.patch.object(sensors, "DEFAULT_PROC_INPUT_DEVICES", root / "no_proc_input"),
            ):
                buf_gs_json = io.StringIO()
                with contextlib.redirect_stdout(buf_gs_json):
                    rc_gs = sensors.main(["--lib-dir", str(lib_dir), "status", "--json"])
                self.assertEqual(rc_gs, 0)
                st_gs = json.loads(buf_gs_json.getvalue())
                self.assertTrue(st_gs["ready"])
                self.assertFalse(st_gs["hinge_hall"]["present"])

                buf_gs_txt = io.StringIO()
                with contextlib.redirect_stdout(buf_gs_txt):
                    self.assertEqual(sensors.main(["--lib-dir", str(lib_dir), "status"]), 0)
                self.assertIn("AoC Context Hub Sensors: READY", buf_gs_txt.getvalue())
                self.assertNotIn("Hinge Hall:", buf_gs_txt.getvalue())


class TestGPU(unittest.TestCase):
    def test_read_mali_sysfs_units(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "cur_freq").write_text("400000\n")
            (d / "min_freq").write_text("150000\n")
            (d / "max_freq").write_text("848000\n")
            (d / "utilization").write_text("12\n")
            (d / "gpuinfo").write_text("Mali-G78 20 cores r0p0 0x9202\n")
            st = gpu.read_mali_sysfs(d)
            self.assertTrue(st["sysfs_present"])
            self.assertEqual(st["cur_freq_mhz"], 400.0)
            self.assertEqual(st["max_freq_mhz"], 848.0)
            self.assertEqual(st["utilization_pct"], 12)
            self.assertIn("Mali-G78", st["gpuinfo"])

    def test_gpu_info_json_preflight_warns_on_stderr_without_polluting_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ps = root / "proc_sys"
            (ps / "kernel").mkdir(parents=True)
            (ps / "vm").mkdir(parents=True)
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("65530\n", encoding="utf-8")

            lib_dir = root / "lib"
            lib_dir.mkdir()
            (lib_dir / "headless-gpu-worker").write_bytes(b"\x7fELF")

            fake_paths = {
                "runtime_dir": root / "rt",
                "bionic_dir": root / "rt" / "bionic",
                "syslib_dir": root / "rt" / "syslib64",
                "linker": root / "rt" / "bionic" / "linker64",
            }
            worker_payload = {
                "device_name": "Mali-G78",
                "device_vendor": "ARM",
                "device_version": "OpenCL 3.0",
                "opencl_c_version": "OpenCL C 3.0",
                "compute_units": 20,
                "max_clock_mhz": 848,
                "global_mem_bytes": 12 * 1024 * 1024 * 1024,
                "local_mem_bytes": 32 * 1024,
                "max_work_group_size": 512,
            }

            @contextlib.contextmanager
            def fake_use_runtime(_rt, **_kw):
                yield fake_paths

            args = gpu.build_parser().parse_args(
                ["--runtime-dir", str(root / "rt"), "--lib-dir", str(lib_dir), "--json", "info"]
            )
            fake_proc = mock.Mock(returncode=0, stdout=json.dumps(worker_payload), stderr="")

            fake_mali0 = root / "mali0"
            fake_mali0.write_text("", encoding="utf-8")
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with (
                mock.patch.object(gpu, "_load_bionic_helper", return_value=bionic),
                mock.patch.object(bionic, "DEFAULT_PROC_SYS_ROOT", ps),
                mock.patch.object(bionic, "DEFAULT_MALI_PATHS", (fake_mali0,)),
                mock.patch.object(bionic.os, "getpid", return_value=1234),
                mock.patch.object(bionic, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bionic, "use_runtime", side_effect=fake_use_runtime),
                mock.patch.object(gpu.subprocess, "run", return_value=fake_proc),
                mock.patch.object(gpu, "read_mali_sysfs", return_value={"sysfs_present": False}),
                contextlib.redirect_stdout(buf_out),
                contextlib.redirect_stderr(buf_err),
            ):
                rc = gpu.cmd_info(args)

            self.assertEqual(rc, 0)
            parsed = json.loads(buf_out.getvalue())
            self.assertEqual(parsed["device_name"], "Mali-G78")
            self.assertIn("[gpu-ctl] WARNING:", buf_err.getvalue())
            self.assertIn("malitl_%d_%p", buf_err.getvalue())
            self.assertIn("kernel.pid_max = 32768", buf_err.getvalue())
            self.assertIn("vm.max_map_count=65530", buf_err.getvalue())

            # Safe sysctls -> zero warnings on stderr and clean JSON stdout
            (ps / "kernel" / "pid_max").write_text("32768\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("1048576\n", encoding="utf-8")
            buf_out_ok = io.StringIO()
            buf_err_ok = io.StringIO()
            with (
                mock.patch.object(gpu, "_load_bionic_helper", return_value=bionic),
                mock.patch.object(bionic, "DEFAULT_PROC_SYS_ROOT", ps),
                mock.patch.object(bionic, "DEFAULT_MALI_PATHS", (fake_mali0,)),
                mock.patch.object(bionic.os, "getpid", return_value=1234),
                mock.patch.object(bionic, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bionic, "use_runtime", side_effect=fake_use_runtime),
                mock.patch.object(gpu.subprocess, "run", return_value=fake_proc),
                mock.patch.object(gpu, "read_mali_sysfs", return_value={"sysfs_present": False}),
                contextlib.redirect_stdout(buf_out_ok),
                contextlib.redirect_stderr(buf_err_ok),
            ):
                rc_ok = gpu.cmd_info(args)
            self.assertEqual(rc_ok, 0)
            self.assertEqual(buf_err_ok.getvalue(), "")
            self.assertEqual(json.loads(buf_out_ok.getvalue())["device_name"], "Mali-G78")

            # Partial-upgrade compatibility: older headless_bionic lacking warn_android_compat_sysctls
            # must NOT block worker launch with AttributeError.
            class _LegacyBionic:
                verify_trusted_path = staticmethod(lambda p, **_kw: p)
                use_runtime = staticmethod(fake_use_runtime)
                build_ld_library_path = staticmethod(bionic.build_ld_library_path)

            buf_out_legacy = io.StringIO()
            with (
                mock.patch.object(gpu, "_load_bionic_helper", return_value=_LegacyBionic()),
                mock.patch.object(gpu.subprocess, "run", return_value=fake_proc),
                mock.patch.object(gpu, "read_mali_sysfs", return_value={"sysfs_present": False}),
                contextlib.redirect_stdout(buf_out_legacy),
            ):
                rc_legacy = gpu.cmd_info(args)
            self.assertEqual(rc_legacy, 0)
            self.assertEqual(json.loads(buf_out_legacy.getvalue())["device_name"], "Mali-G78")

    def test_powervr_discovery_devfreq_power_state_mem_thermal_and_status(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            dev = root / "dev"
            vendor = root / "vendor" / "lib64"
            lib_dir = root / "lib"
            meminfo = root / "meminfo"

            # Tensor G5 (rango) PowerVR DXT platform + devfreq + DRM render node + thermal
            plat = sysfs / "devices" / "platform" / "34800000.gpu0"
            (plat / "of_node").mkdir(parents=True)
            (plat / "of_node" / "compatible").write_bytes(b"google,lga-gpu\x00img,gpu\x00")
            if os.name == "posix":
                os.symlink("/sys/bus/platform/drivers/pvrsrvkm", plat / "driver")
            else:
                (plat / "uevent").write_text("DRIVER=pvrsrvkm\n", encoding="utf-8")
            (plat / "power_state").mkdir()
            (plat / "power_state" / "current").write_text("ON\n", encoding="utf-8")
            (plat / "power_state" / "states").write_text("OFF IDLE ON\n", encoding="utf-8")
            (plat / "power_state" / "entry_count").write_text("42\n", encoding="utf-8")
            (plat / "power_state" / "time_in_state_ms").write_text(
                "OFF 12000\nIDLE 500\nON 3500\n",
                encoding="utf-8",
            )
            (plat / "power_state" / "last_entry_ms").write_text("1000\n", encoding="utf-8")
            (plat / "power_state" / "last_exit_ms").write_text("900\n", encoding="utf-8")
            (plat / "uid_time_in_state").write_text("0: 3500\n", encoding="utf-8")
            (plat / "total_page_count").write_text("16384\n", encoding="utf-8")

            df = sysfs / "class" / "devfreq" / "34800000.gpu0"
            df.mkdir(parents=True)
            (df / "cur_freq").write_text("594000000\n", encoding="utf-8")
            (df / "min_freq").write_text("150000000\n", encoding="utf-8")
            (df / "max_freq").write_text("1100000000\n", encoding="utf-8")
            (df / "available_frequencies").write_text(
                "150000000 396000000 594000000 1100000000\n",
                encoding="utf-8",
            )
            (df / "governor").write_text("simple_ondemand\n", encoding="utf-8")
            (df / "trans_stat").write_text("     From  :   To\n", encoding="utf-8")

            (dev / "dri").mkdir(parents=True)
            (dev / "dri" / "renderD128").write_text("", encoding="utf-8")
            drm_dev = sysfs / "class" / "drm" / "renderD128" / "device"
            drm_dev.mkdir(parents=True)
            if os.name == "posix":
                os.symlink("/sys/bus/platform/drivers/pvrsrvkm", drm_dev / "driver")
            else:
                (drm_dev / "uevent").write_text("DRIVER=pvrsrvkm\n", encoding="utf-8")

            tz = sysfs / "class" / "thermal" / "thermal_zone4"
            tz.mkdir(parents=True)
            (tz / "type").write_text("GPU\n", encoding="utf-8")
            (tz / "temp").write_text("43200\n", encoding="utf-8")

            (vendor / "hw").mkdir(parents=True)
            for rel in (
                "libOpenCL.so",
                "libPVROCL.so",
                "libOpenCL-pixel.so",
                "hw/vulkan.powervr.so",
                "libGLESv2_powervr.so",
            ):
                (vendor / rel).write_bytes(b"\x7fELF")

            lib_dir.mkdir()
            (lib_dir / "headless-gpu-worker").write_bytes(b"\x7fELF")
            meminfo.write_text("MemTotal:       16000000 kB\nGpu:               32768 kB\n", encoding="utf-8")

            self.assertEqual(
                gpu.detect_gpu_backend(dev_dir=dev, sysfs_root=sysfs, vendor_dir=vendor),
                "powervr",
            )
            self.assertEqual(
                gpu.detect_gpu_backend(requested="mali", dev_dir=dev, sysfs_root=sysfs, vendor_dir=vendor),
                "mali",
            )

            pvr_sys = gpu.read_powervr_sysfs(sysfs_root=sysfs, proc_meminfo=meminfo)
            self.assertTrue(pvr_sys["sysfs_present"])
            self.assertEqual(pvr_sys["driver"], "pvrsrvkm")
            self.assertIn("google,lga-gpu", pvr_sys["compatible"])
            self.assertIn("img,gpu", pvr_sys["compatible"])
            self.assertEqual(pvr_sys["cur_freq_mhz"], 594.0)
            self.assertEqual(pvr_sys["min_freq_mhz"], 150.0)
            self.assertEqual(pvr_sys["max_freq_mhz"], 1100.0)
            self.assertEqual(pvr_sys["available_frequencies_mhz"], [150.0, 396.0, 594.0, 1100.0])
            self.assertEqual(pvr_sys["governor"], "simple_ondemand")
            self.assertTrue(pvr_sys["trans_stat_present"])
            self.assertEqual(pvr_sys["power_state"]["current"], "ON")
            self.assertEqual(pvr_sys["power_state"]["time_in_state_ms"], {"OFF": 12000, "IDLE": 500, "ON": 3500})
            self.assertEqual(pvr_sys["total_page_count"], 16384)
            self.assertEqual(pvr_sys["gpu_mem_bytes"], 16384 * 4096)
            self.assertEqual(pvr_sys["gpu_mem_mib"], 64.0)
            self.assertEqual(pvr_sys["gpu_mem_source"], "total_page_count")
            self.assertEqual(pvr_sys["thermal_zone"]["type"], "GPU")
            self.assertEqual(pvr_sys["thermal_zone"]["temp_c"], 43.2)

            # Removing total_page_count falls back cleanly to /proc/meminfo Gpu:
            (plat / "total_page_count").unlink()
            pvr_meminfo = gpu.read_powervr_sysfs(sysfs_root=sysfs, proc_meminfo=meminfo)
            self.assertIsNone(pvr_meminfo["total_page_count"])
            self.assertEqual(pvr_meminfo["gpu_mem_bytes"], 32768 * 1024)
            self.assertEqual(pvr_meminfo["gpu_mem_mib"], 32.0)
            self.assertEqual(pvr_meminfo["gpu_mem_source"], "proc_meminfo")

            st = gpu.read_gpu_status(
                runtime_dir=root / "rt",
                lib_dir=lib_dir,
                dev_dir=dev,
                sysfs_root=sysfs,
                vendor_dir=vendor,
                proc_meminfo=meminfo,
                bionic_ready=False,
            )
            self.assertEqual(st["backend"], "powervr")
            self.assertTrue(st["ready"])
            self.assertEqual(st["device"], str(dev / "dri" / "renderD128"))
            self.assertIn(str(dev / "dri"), st["device_nodes"])
            self.assertIn(str(dev / "dri" / "renderD128"), st["device_nodes"])
            self.assertEqual(st["opencl_lib"], str(vendor / "libOpenCL.so"))
            self.assertTrue(st["libpvrocl_present"])
            self.assertTrue(st["libopencl_pixel_present"])
            self.assertTrue(st["vulkan_powervr_present"])
            self.assertTrue(st["libgles_powervr_present"])

            # CLI status JSON and human output on PowerVR
            buf_json = io.StringIO()
            with (
                mock.patch.object(gpu, "read_gpu_status", return_value=st),
                contextlib.redirect_stdout(buf_json),
            ):
                self.assertEqual(gpu.main(["--json", "status"]), 0)
            self.assertEqual(json.loads(buf_json.getvalue())["backend"], "powervr")

            buf_txt = io.StringIO()
            with (
                mock.patch.object(gpu, "read_gpu_status", return_value=st),
                contextlib.redirect_stdout(buf_txt),
            ):
                self.assertEqual(gpu.main(["status"]), 0)
            txt = buf_txt.getvalue()
            self.assertIn("PowerVR DXT OpenCL GPU (pvrsrvkm): READY", txt)
            self.assertIn("594.0 MHz", txt)
            self.assertIn("32.0 MiB (proc_meminfo)", txt)
            self.assertIn("43.2 C", txt)

            # Live rango layout: libGLESv2_powervr.so lives under /vendor/lib64/egl/
            (vendor / "libGLESv2_powervr.so").unlink()
            (vendor / "egl").mkdir(exist_ok=True)
            egl_pvr = vendor / "egl" / "libGLESv2_powervr.so"
            egl_pvr.write_bytes(b"\x7fELF")

            vlibs = gpu.discover_gpu_vendor_libs(vendor)
            self.assertEqual(vlibs.get("egl/libGLESv2_powervr.so"), str(egl_pvr))
            self.assertNotIn("libGLESv2_powervr.so", vlibs)

            st_egl = gpu.read_gpu_status(
                runtime_dir=root / "rt",
                lib_dir=lib_dir,
                dev_dir=dev,
                sysfs_root=sysfs,
                vendor_dir=vendor,
                proc_meminfo=meminfo,
                bionic_ready=False,
            )
            self.assertEqual(st_egl["backend"], "powervr")
            self.assertTrue(st_egl["ready"])
            self.assertTrue(st_egl["libgles_powervr_present"])
            self.assertEqual(st_egl["vendor_libs"].get("egl/libGLESv2_powervr.so"), str(egl_pvr))

            # Detection from egl/libGLESv2_powervr.so alone (without sysfs/dev nodes)
            egl_only_vendor = root / "egl_only_vendor" / "lib64"
            (egl_only_vendor / "egl").mkdir(parents=True)
            (egl_only_vendor / "egl" / "libGLESv2_powervr.so").write_bytes(b"\x7fELF")
            self.assertEqual(
                gpu.detect_gpu_backend(
                    dev_dir=root / "no_dev",
                    sysfs_root=root / "no_sys",
                    vendor_dir=egl_only_vendor,
                ),
                "powervr",
            )

    def test_gpu_opencl_fallback_env_mali_compat_and_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            vendor = root / "vendor" / "lib64"
            vendor.mkdir(parents=True)

            # OpenCL vendor library fallback priority: libOpenCL.so -> libPVROCL.so -> libOpenCL-pixel.so
            for name in ("libOpenCL.so", "libPVROCL.so", "libOpenCL-pixel.so"):
                (vendor / name).write_bytes(b"\x7fELF")
            self.assertEqual(gpu.find_opencl_lib(vendor), vendor / "libOpenCL.so")
            (vendor / "libOpenCL.so").unlink()
            self.assertEqual(gpu.find_opencl_lib(vendor), vendor / "libPVROCL.so")

            env_fb = gpu.build_worker_env(
                {},
                "/rt/bionic:/vendor/lib64",
                vendor_dir=vendor,
                dev_dir=root / "no_dev",
                sysfs_root=root / "no_sys",
            )
            self.assertEqual(env_fb["HEADLESS_GPU_OPENCL_LIB"], str(vendor / "libPVROCL.so"))

            env_ovr = gpu.build_worker_env(
                {},
                "/rt/bionic:/vendor/lib64",
                opencl_lib_override="/custom/libPVROCL.so",
                vendor_dir=vendor,
                dev_dir=root / "no_dev",
                sysfs_root=root / "no_sys",
            )
            self.assertEqual(env_ovr["HEADLESS_GPU_OPENCL_LIB"], "/custom/libPVROCL.so")

            (vendor / "libPVROCL.so").unlink()
            self.assertEqual(gpu.find_opencl_lib(vendor), vendor / "libOpenCL-pixel.so")
            (vendor / "libOpenCL-pixel.so").unlink()
            self.assertIsNone(gpu.find_opencl_lib(vendor))

            # GS101 Mali backward compatibility
            mali_dev_dir = root / "mali_dev"
            mali_dev_dir.mkdir()
            (mali_dev_dir / "mali0").write_text("", encoding="utf-8")
            mali_sys = root / "mali_sys"
            (mali_sys / "devices" / "platform" / "1c500000.mali").mkdir(parents=True)
            (mali_sys / "devices" / "platform" / "1c500000.mali" / "cur_freq").write_text("400000\n", encoding="utf-8")
            mali_vendor = root / "mali_vendor" / "lib64"
            (mali_vendor / "egl").mkdir(parents=True)
            (mali_vendor / "libOpenCL.so").write_bytes(b"\x7fELF")
            (mali_vendor / "egl" / "libGLES_mali.so").write_bytes(b"\x7fELF")
            mali_lib = root / "mali_lib"
            mali_lib.mkdir()
            (mali_lib / "headless-gpu-worker").write_bytes(b"\x7fELF")

            st_mali = gpu.read_gpu_status(
                runtime_dir=root / "rt",
                lib_dir=mali_lib,
                dev_dir=mali_dev_dir,
                sysfs_root=mali_sys,
                vendor_dir=mali_vendor,
                bionic_ready=True,
            )
            self.assertEqual(st_mali["backend"], "mali")
            self.assertTrue(st_mali["ready"])
            self.assertTrue(st_mali["libgles_mali_present"])
            self.assertEqual(st_mali["sysfs"]["cur_freq_mhz"], 400.0)
            self.assertIn(str(mali_dev_dir / "mali0"), st_mali["device_nodes"])

            # Non-PowerVR DRM render node (e.g. desktop i915) must NOT be misdetected as PowerVR
            x86_dev = root / "x86_dev"
            (x86_dev / "dri").mkdir(parents=True)
            (x86_dev / "dri" / "renderD128").write_text("", encoding="utf-8")
            x86_sys = root / "x86_sys"
            (x86_sys / "class" / "drm" / "renderD128" / "device").mkdir(parents=True)
            (x86_sys / "class" / "drm" / "renderD128" / "device" / "uevent").write_text("DRIVER=i915\n", encoding="utf-8")
            st_none = gpu.read_gpu_status(
                runtime_dir=root / "rt",
                lib_dir=root / "no_lib",
                dev_dir=x86_dev,
                sysfs_root=x86_sys,
                vendor_dir=root / "no_vendor",
                bionic_ready=False,
            )
            self.assertEqual(st_none["backend"], "none")
            self.assertFalse(st_none["ready"])

            # LF-only endings + worker.c OpenCL fallback chain & build.sh stubs
            for path in (
                BIN_DIR / "gpu-ctl",
                REPO_ROOT / "tools" / "gpu" / "worker.c",
                REPO_ROOT / "tools" / "gpu" / "build.sh",
            ):
                self.assertNotIn(b"\r", path.read_bytes(), f"CRLF detected in {path}")
            gpu_worker_src = (REPO_ROOT / "tools" / "gpu" / "worker.c").read_text(encoding="utf-8")
            gpu_build_sh = (REPO_ROOT / "tools" / "gpu" / "build.sh").read_text(encoding="utf-8")
            self.assertIn("HEADLESS_GPU_OPENCL_LIB", gpu_worker_src)
            self.assertIn("/vendor/lib64/libOpenCL.so", gpu_worker_src)
            self.assertIn("/vendor/lib64/libPVROCL.so", gpu_worker_src)
            self.assertIn("/vendor/lib64/libOpenCL-pixel.so", gpu_worker_src)
            self.assertIn("char *getenv(void)", gpu_build_sh)
            self.assertIn("int dlclose(void)", gpu_build_sh)


class TestGNSS(unittest.TestCase):
    def test_nmea_checksum_and_parsers(self) -> None:
        # Verified live BCM47765 sentences
        gga_no_fix = "$GPGGA,000004.00,,,,,0,00,999.9,,M,,M,,*62"
        self.assertTrue(gnss.verify_nmea_checksum(gga_no_fix))
        p = gnss.parse_nmea_sentence(gga_no_fix)
        assert p is not None
        self.assertEqual(p["kind"], "gga")
        self.assertEqual(p["fix_quality"], 0)
        self.assertIsNone(p["lat"])

        # Synthetic Perth fix sentence (31 deg 57.1410' S, 115 deg 51.6300' E)
        body = "GNGGA,112233.00,3157.1410,S,11551.6300,E,1,12,0.8,24.5,M,0.0,M,,"
        cs = 0
        for b in body.encode("ascii"):
            cs ^= b
        gga_fix = f"${body}*{cs:02X}"
        self.assertTrue(gnss.verify_nmea_checksum(gga_fix))
        pf = gnss.parse_nmea_sentence(gga_fix)
        assert pf is not None
        self.assertEqual(pf["fix_quality"], 1)
        self.assertEqual(pf["satellites"], 12)
        self.assertAlmostEqual(pf["lat"], -31.95235, places=4)
        self.assertAlmostEqual(pf["lon"], 115.8605, places=4)
        self.assertAlmostEqual(pf["altitude_m"], 24.5, places=1)

        agc = "$PGLOR,3,AGC,G,37.1,R,9.9,B,9.9,E5A,0.0,AL1,24.1,AL5,0.0,LTE,,PM1,,PM5,*09"
        self.assertTrue(gnss.verify_nmea_checksum(agc))
        pa = gnss.parse_nmea_sentence(agc)
        assert pa is not None
        self.assertEqual(pa["kind"], "pglor_agc")
        self.assertAlmostEqual(pa["agc"]["G"], 37.1, places=1)
        self.assertAlmostEqual(pa["agc"]["AL1"], 24.1, places=1)

    def test_nmea_rejects_missing_checksum_and_invalid_coords(self) -> None:
        no_csum = gnss.parse_nmea_sentence("$GNGGA,112233.00,3157.1410,S,11551.6300,E,1,12,0.8,24.5,M,0.0,M,,")
        assert no_csum is not None
        self.assertFalse(no_csum["checksum_ok"])

        self.assertIsNone(gnss._nmea_deg("9100.0000", "N", is_lat=True))   # > 90 deg
        self.assertIsNone(gnss._nmea_deg("3165.0000", "S", is_lat=True))   # minutes >= 60
        self.assertIsNone(gnss._nmea_deg("3157.1410", "X", is_lat=True))   # invalid hemi
        self.assertIsNone(gnss._nmea_deg("nan", "N", is_lat=True))         # NaN
        self.assertIsNone(gnss._nmea_deg("18100.0000", "E", is_lat=False)) # > 180 deg

    def test_build_standalone_gps_xml(self) -> None:
        stock = (
            '<glgps><hal SensorsMask="0x244" SuplEnable="true" '
            'NmeaOutName="/data/vendor/gps/nmea_out" CtrlPipe="/data/vendor/gps/glgpsctrl"/></glgps>'
        )
        out = gnss.build_standalone_gps_xml(
            stock,
            pathlib.PurePosixPath("/run/headless-gnss/nmea_out"),
            pathlib.PurePosixPath("/run/headless-gnss/glgpsctrl"),
        )
        self.assertIn('SensorsMask="0x0"', out)
        self.assertIn('SuplEnable="false"', out)
        self.assertIn('NmeaOutName="/run/headless-gnss/nmea_out"', out)
        self.assertIn('CtrlPipe="/run/headless-gnss/glgpsctrl"', out)
        self.assertIn('id="Periodic"', out)

    def test_busy_gnss_session_does_not_delete_active_fifos(self) -> None:
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            run_dir = pathlib.Path(td) / "gnss_run"
            run_dir.mkdir(mode=0o755)
            nmea = run_dir / "nmea_out"
            ctrl = run_dir / "glgpsctrl"
            if hasattr(os, "mkfifo"):
                os.mkfifo(nmea)
                os.mkfifo(ctrl)
            else:
                nmea.write_text("")
                ctrl.write_text("")

            lock_path = run_dir / ".hw.lock"
            if gnss.fcntl is not None:
                holder_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                gnss.fcntl.flock(holder_fd, gnss.fcntl.LOCK_EX | gnss.fcntl.LOCK_NB)
            else:
                holder_fd = None

            try:
                fake_bio = mock.Mock()
                fake_bio.require_root.return_value = None
                fake_bio.verify_trusted_path.side_effect = lambda p, **_kw: p
                sess = gnss.GNSSSession(
                    runtime_dir=pathlib.Path(td) / "rt",
                    lib_dir=pathlib.Path(td) / "lib",
                    run_dir=run_dir,
                )
                if gnss.fcntl is not None:
                    with mock.patch.object(gnss, "_load_bionic_helper", return_value=fake_bio):
                        with self.assertRaisesRegex(RuntimeError, "already holds"):
                            with sess:
                                pass
                else:
                    fake_fcntl = mock.Mock()
                    fake_fcntl.LOCK_EX = 2
                    fake_fcntl.LOCK_NB = 4
                    fake_fcntl.LOCK_UN = 8
                    fake_fcntl.flock.side_effect = BlockingIOError()
                    with (
                        mock.patch.object(gnss, "_load_bionic_helper", return_value=fake_bio),
                        mock.patch.object(gnss, "fcntl", fake_fcntl),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "already holds"):
                            with sess:
                                pass
                # Both active session FIFOs must remain completely untouched
                self.assertTrue(nmea.exists())
                self.assertTrue(ctrl.exists())
            finally:
                if holder_fd is not None:
                    gnss.fcntl.flock(holder_fd, gnss.fcntl.LOCK_UN)
                    os.close(holder_fd)

    def test_slsi_gps_cfg_parser_and_summary(self) -> None:
        self.assertNotIn(b"\r", (BIN_DIR / "gnss-ctl").read_bytes(), "CRLF detected in gnss-ctl")
        sample = (
            "# Samsung SLSI GNSS config\n"
            "[COMMON]\n"
            "RF_CHIP_NAME = S5N6420\n"
            "IPC_DEV = /dev/gnss_ipc # misc ipc char device\n"
            "L5_ENABLE = 1 ; dual frequency\n"
            "SUPL_HOST = \"supl.google.com\"\n"
            "SUPL_PORT = 7275\n"
            "NTP_SERVER = https://time.google.com/ntp // inline comment\n"
            "UNRELATED_FLAG = 42\n"
        )
        parsed = gnss.parse_slsi_gps_cfg(sample)
        self.assertEqual(parsed["RF_CHIP_NAME"], "S5N6420")
        self.assertEqual(parsed["IPC_DEV"], "/dev/gnss_ipc")
        self.assertEqual(parsed["L5_ENABLE"], "1")
        self.assertEqual(parsed["SUPL_HOST"], "supl.google.com")
        self.assertEqual(parsed["SUPL_PORT"], "7275")
        self.assertEqual(parsed["NTP_SERVER"], "https://time.google.com/ntp")
        summary = gnss.extract_gps_cfg_summary(parsed)
        self.assertIn("RF_CHIP_NAME", summary)
        self.assertIn("IPC_DEV", summary)
        self.assertIn("L5_ENABLE", summary)
        self.assertNotIn("UNRELATED_FLAG", summary)

    def test_slsi_gnssif_and_bcm47765_backend_detection_status_and_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Pixel 10 Pro Fold (rango): Samsung SLSI gnssif + gnss_spi
            dev_dir = root / "dev"
            dev_dir.mkdir()
            (dev_dir / "gnss_ipc").write_text("", encoding="utf-8")
            (dev_dir / "gnss_boot").write_text("", encoding="utf-8")
            proc_mods = root / "proc_modules"
            proc_mods.write_text(
                "gnssif 65536 1 gnss_spi, Live 0x0\n"
                "gnss_spi 24576 0 - Live 0x0\n",
                encoding="utf-8",
            )
            misc_sysfs = root / "sys_misc"
            (misc_sysfs / "gnss_ipc").mkdir(parents=True)
            (misc_sysfs / "gnss_ipc" / "dev").write_text("10:120\n", encoding="utf-8")

            gps_cfg = root / "vendor" / "etc" / "gnss" / "gps.cfg"
            gps_cfg.parent.mkdir(parents=True)
            gps_cfg.write_text("RF_CHIP_NAME=S5N6420\nIPC_DEV=/dev/gnss_ipc\nL5_ENABLE=1\n", encoding="utf-8")
            gnssd = root / "vendor" / "bin" / "hw" / "gnssd"
            gnss_test = root / "vendor" / "bin" / "hw" / "gnss_test"
            gnss_hal = root / "vendor" / "bin" / "hw" / "android.hardware.gnss-service.pixel"
            gnssd.parent.mkdir(parents=True)
            for p in (gnssd, gnss_test, gnss_hal):
                p.write_bytes(b"\x7fELF")

            st = gnss.read_gnss_status(
                runtime_dir=root / "rt",
                lib_dir=root / "lib",
                dev_dir=dev_dir,
                proc_modules=proc_mods,
                misc_sysfs=misc_sysfs,
                gps_data_dir=root / "data",
                pps_sysfs=root / "no_pps",
                firmware_patch=root / "no_patch",
                bcm_lhd=root / "no_lhd",
                bcm_gpsd=root / "no_gpsd",
                stock_gps_xml=root / "no_xml",
                stock_lhd_conf=root / "no_lhd_conf",
                slsi_gps_cfg=gps_cfg,
                slsi_gnssd=gnssd,
                slsi_gnss_test=gnss_test,
                slsi_gnss_hal=gnss_hal,
                bionic_ready=False,
            )
            self.assertEqual(st["backend"], "slsi-gnssif")
            self.assertTrue(st["ready"])
            self.assertTrue(st["gnss_ipc_present"])
            self.assertEqual(st["gnss_devices"][0], str(dev_dir / "gnss_ipc"))
            self.assertEqual(len(st["gnss_devices"]), 2)
            self.assertTrue(st["slsi"]["gnssif_loaded"])
            self.assertTrue(st["slsi"]["gnss_spi_loaded"])
            self.assertTrue(st["slsi"]["gnssd_present"])
            self.assertTrue(st["slsi"]["gnss_test_present"])
            self.assertTrue(st["slsi"]["gnss_hal_present"])
            self.assertTrue(st["slsi"]["gps_cfg_present"])
            self.assertEqual(st["slsi"]["gps_cfg_fields"]["RF_CHIP_NAME"], "S5N6420")

            # CLI `status` human & JSON on slsi-gnssif
            out_json = io.StringIO()
            with (
                mock.patch.object(gnss, "read_gnss_status", return_value=st),
                contextlib.redirect_stdout(out_json),
            ):
                rc_st = gnss.main(["--json", "status"])
            self.assertEqual(rc_st, 0)
            self.assertEqual(json.loads(out_json.getvalue())["backend"], "slsi-gnssif")

            out_txt = io.StringIO()
            with (
                mock.patch.object(gnss, "read_gnss_status", return_value=st),
                contextlib.redirect_stdout(out_txt),
            ):
                rc_txt = gnss.main(["status"])
            self.assertEqual(rc_txt, 0)
            self.assertIn("Samsung SLSI GNSS (gnssif/gnss_spi): READY", out_txt.getvalue())
            self.assertIn("RF_CHIP_NAME=S5N6420", out_txt.getvalue())

            # `fix`, `nmea`, `start`, `stop` on slsi-gnssif must NEVER try to load bcm47765 or enter GNSSSession
            with (
                mock.patch.object(gnss, "detect_gnss_backend", return_value="slsi-gnssif"),
                mock.patch.object(gnss, "ensure_bcm47765_loaded", side_effect=AssertionError("must not load bcm47765")),
                mock.patch.object(gnss, "GNSSSession", side_effect=AssertionError("must not launch BCM47765 session")),
            ):
                for subcmd in ("fix", "nmea"):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc_cmd = gnss.main(["--json", subcmd])
                    self.assertEqual(rc_cmd, 1)
                    payload = json.loads(buf.getvalue())
                    self.assertEqual(payload["backend"], "slsi-gnssif")
                    self.assertFalse(payload["supported"])
                    self.assertIn("/dev/gnss_ipc", payload["reason"])
                    self.assertIn("gnssd", payload["reason"])

                start_buf = io.StringIO()
                with (
                    mock.patch.object(gnss, "ensure_slsi_gnssif_loaded", return_value=True),
                    contextlib.redirect_stdout(start_buf),
                ):
                    rc_start = gnss.main(["--json", "start"])
                self.assertEqual(rc_start, 0)
                self.assertTrue(json.loads(start_buf.getvalue())["gnssif_loaded"])

                stop_buf = io.StringIO()
                with contextlib.redirect_stdout(stop_buf):
                    rc_stop = gnss.main(["--json", "stop"])
                self.assertEqual(rc_stop, 0)
                self.assertEqual(json.loads(stop_buf.getvalue())["backend"], "slsi-gnssif")

            # 2. Pixel 6 / 6 Pro (BCM47765) backward compatibility preserved
            bcm_dev = root / "bcm_dev"
            bcm_dev.mkdir()
            (bcm_dev / "ttyBCM").write_text("", encoding="utf-8")
            (bcm_dev / "bbd_control").write_text("", encoding="utf-8")
            patch_fw = root / "SensorHub.patch"
            patch_fw.write_bytes(b"\x00")
            lhd = root / "lhd"
            gpsd = root / "gpsd"
            lhd.write_bytes(b"\x7fELF")
            gpsd.write_bytes(b"\x7fELF")
            bcm_lib = root / "bcm_lib"
            (bcm_lib / "shim").mkdir(parents=True)
            (bcm_lib / "shim" / "libheadless_gnss_stubs.so").write_bytes(b"\x7fELF")

            st_bcm = gnss.read_gnss_status(
                runtime_dir=root / "rt",
                lib_dir=bcm_lib,
                dev_dir=bcm_dev,
                proc_modules=root / "no_mods",
                misc_sysfs=root / "no_misc",
                gps_data_dir=root / "data",
                pps_sysfs=root / "no_pps",
                firmware_patch=patch_fw,
                bcm_lhd=lhd,
                bcm_gpsd=gpsd,
                slsi_gps_cfg=root / "no_cfg",
                slsi_gnssd=root / "no_gnssd",
                slsi_gnss_test=root / "no_test",
                slsi_gnss_hal=root / "no_hal",
                bionic_ready=True,
            )
            self.assertEqual(st_bcm["backend"], "bcm47765")
            self.assertTrue(st_bcm["ready"])
            self.assertTrue(st_bcm["tty_bcm_present"])
            self.assertTrue(st_bcm["bbd_control_present"])

            # 3. No GNSS hardware -> backend == "none"
            st_none = gnss.read_gnss_status(
                runtime_dir=root / "rt",
                lib_dir=root / "lib",
                dev_dir=root / "empty_dev",
                proc_modules=root / "no_mods",
                misc_sysfs=root / "no_misc",
                gps_data_dir=root / "data",
                pps_sysfs=root / "no_pps",
                firmware_patch=root / "no_patch",
                bcm_lhd=root / "no_lhd",
                bcm_gpsd=root / "no_gpsd",
                stock_gps_xml=root / "no_xml",
                stock_lhd_conf=root / "no_lhd_conf",
                slsi_gps_cfg=root / "no_cfg",
                slsi_gnssd=root / "no_gnssd",
                slsi_gnss_test=root / "no_test",
                slsi_gnss_hal=root / "no_hal",
                bionic_ready=False,
            )
            self.assertEqual(st_none["backend"], "none")
            self.assertFalse(st_none["ready"])


if __name__ == "__main__":
    unittest.main()
