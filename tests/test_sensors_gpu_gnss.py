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
            ps = pathlib.Path(td) / "proc_sys"
            (ps / "kernel").mkdir(parents=True)
            (ps / "vm").mkdir(parents=True)

            # 1. Healthy Android-compatible values + 5-digit boundary -> zero warnings
            (ps / "kernel" / "pid_max").write_text("32768\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("1048576\n", encoding="utf-8")
            self.assertEqual(bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=1234), [])

            (ps / "kernel" / "pid_max").write_text("99999\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("262144\n", encoding="utf-8")
            self.assertEqual(bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=99999), [])

            # 2. Debian defaults (pid_max=4194304, max_map_count=65530) -> both actionable warnings on stderr only
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("65530\n", encoding="utf-8")
            buf_err = io.StringIO()
            buf_out = io.StringIO()
            with contextlib.redirect_stdout(buf_out):
                warns = bionic.warn_android_compat_sysctls(
                    "gpu-ctl", proc_sys_root=ps, current_pid=4200, stream=buf_err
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

            # 3. Safe pid_max=32768, safe max_map_count, but current PID > 99999 -> warns about 6-digit PID
            (ps / "kernel" / "pid_max").write_text("32768\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("1048576\n", encoding="utf-8")
            warns_pid = bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=100000)
            self.assertEqual(len(warns_pid), 1)
            self.assertIn("current PID=100000", warns_pid[0])
            self.assertIn("malitl_%d_%p", warns_pid[0])

            # 4. Both pid_max > 99999 and current_pid > 99999 -> single combined Mali PID warning
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            warns_both = bionic.check_android_compat_sysctls(proc_sys_root=ps, current_pid=150000)
            self.assertEqual(len(warns_both), 1)
            self.assertIn("kernel.pid_max=4194304", warns_both[0])
            self.assertIn("current PID=150000", warns_both[0])

            # 5. Missing proc_sys_root with default current_pid=None stays silent on non-Linux,
            #    while on Linux with missing /proc/sys and 6-digit os.getpid() still warns!
            missing_ps = pathlib.Path(td) / "no_proc_sys"
            with mock.patch.object(bionic.sys, "platform", "win32"):
                self.assertEqual(bionic.check_android_compat_sysctls(proc_sys_root=missing_ps), [])
            with (
                mock.patch.object(bionic.sys, "platform", "linux"),
                mock.patch.object(bionic.os, "getpid", return_value=100000),
            ):
                warns_hidden_proc = bionic.check_android_compat_sysctls(proc_sys_root=missing_ps)
                self.assertEqual(len(warns_hidden_proc), 1)
                self.assertIn("current PID=100000", warns_hidden_proc[0])

            # 6. Missing stderr (None) never leaks to stdout; BrokenPipeError on stderr never aborts launch
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("65530\n", encoding="utf-8")
            buf_none_out = io.StringIO()
            with (
                mock.patch.object(bionic.sys, "stderr", None),
                contextlib.redirect_stdout(buf_none_out),
            ):
                warns_none = bionic.warn_android_compat_sysctls("gpu-ctl", proc_sys_root=ps, current_pid=1234)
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
                    f"mod.warn_android_compat_sysctls('gpu-ctl', proc_sys_root=pathlib.Path({str(ps)!r}), current_pid=1234); "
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

            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with (
                mock.patch.object(gpu, "_load_bionic_helper", return_value=bionic),
                mock.patch.object(bionic, "DEFAULT_PROC_SYS_ROOT", ps),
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


if __name__ == "__main__":
    unittest.main()
