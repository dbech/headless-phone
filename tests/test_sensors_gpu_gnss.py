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
            self.assertFalse(report["subsystems"]["uwb"]["ready"])
            self.assertIn("not present", report["subsystems"]["uwb"]["detail"])

            # Empty /sys/class/ieee802154 directory without phy* must stay not ready.
            (root / "sys" / "class" / "ieee802154").mkdir(parents=True)
            rep_empty_ieee = hw_status.collect_hardware_status(root)
            self.assertFalse(rep_empty_ieee["subsystems"]["uwb"]["ready"])
            self.assertIn("not present", rep_empty_ieee["subsystems"]["uwb"]["detail"])

            # Populated phy0 marks DW3000 UWB ready with accurate phy detail.
            (root / "sys" / "class" / "ieee802154" / "phy0").mkdir()
            rep_phy = hw_status.collect_hardware_status(root)
            self.assertTrue(rep_phy["subsystems"]["uwb"]["ready"])
            self.assertIn("phy0 present", rep_phy["subsystems"]["uwb"]["detail"])

    def test_gs101_oriole_omits_absent_uwb_subsystem(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "etc" / "headless-phone").mkdir(parents=True)
            (root / "etc" / "headless-phone" / "device.conf").write_text(
                'DEVICE_CODENAME="oriole"\nDEVICE_SOC="gs101"\n',
                encoding="utf-8",
            )
            rep_conf = hw_status.collect_hardware_status(root)
            self.assertEqual(rep_conf["total_count"], 21)
            self.assertNotIn("uwb", rep_conf["subsystems"])

            # Also omit when DT compatible identifies Pixel 6 (GrapheneOS "google,GS101 Oriole"
            # or mainline "google,gs101-oriole"), even if an adapted raven rootfs device.conf is present.
            for idx, dt_compat in enumerate(
                (
                    b"google,oriole\x00google,gs101\x00",
                    b"google,GS101 Oriole\x00google,GS101\x00",
                    b"google,gs101-oriole\x00google,gs101\x00",
                )
            ):
                root_dt = pathlib.Path(td) / f"dt_{idx}"
                (root_dt / "proc" / "device-tree").mkdir(parents=True)
                (root_dt / "proc" / "device-tree" / "compatible").write_bytes(dt_compat)
                if idx == 1:
                    (root_dt / "etc" / "headless-phone").mkdir(parents=True)
                    (root_dt / "etc" / "headless-phone" / "device.conf").write_text(
                        'DEVICE_CODENAME="raven"\nDEVICE_SOC="gs101"\n',
                        encoding="utf-8",
                    )
                rep_dt = hw_status.collect_hardware_status(root_dt)
                self.assertEqual(rep_dt["total_count"], 21)
                self.assertNotIn("uwb", rep_dt["subsystems"])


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

    def test_setup_runtime_falls_back_when_active_system_slot_fails_mount(self) -> None:
        import contextlib
        import io
        import zipfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            rt.mkdir(mode=0o755)
            fake_vendor = mock.Mock()
            fake_vendor.find_unique_part_block_device.return_value = pathlib.Path("/dev/sda99")
            fake_vendor.read_slot_suffix.return_value = "_b"
            fake_vendor.parse_lp_slot_with_backup.side_effect = [
                {"system_b": [(2000, 0, 4096)]},
                {"system_a": [(1000, 0, 2048)]},
            ]
            fake_vendor.build_dm_table.side_effect = lambda _dev, exts: f"0 {exts[0][0]} linear 259:10 {exts[0][2]}\n"
            fake_vendor.verify_readonly_dm.return_value = True

            cmds: list[list[str]] = []
            tables: list[str] = []
            sys_mount_attempts = 0

            def fake_run(cmd: list[str], input=None, **_kwargs: object) -> mock.Mock:
                cmds.append(cmd)
                if cmd[:3] == ["dmsetup", "create", "--readonly"]:
                    tables.append(input or "")
                return mock.Mock(returncode=0, stdout="", stderr="")

            def fake_mount(src: pathlib.Path, dst: pathlib.Path, *, loop: bool = False, **_kw: object) -> None:
                nonlocal sys_mount_attempts
                if not loop:
                    sys_mount_attempts += 1
                    if sys_mount_attempts == 1:
                        raise RuntimeError("bad geometry: block count exceeds size of device")
                    rt_apex = dst / "system" / "apex" / "com.android.runtime.apex"
                    rt_apex.parent.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(rt_apex, "w", compression=zipfile.ZIP_STORED) as zf:
                        zf.writestr("apex_payload.img", b"FAKE_RT_APEX")
                    for rel in bionic.SYSTEM_LIB64_FILES:
                        f = dst / "system" / "lib64" / rel
                        f.parent.mkdir(parents=True, exist_ok=True)
                        f.write_bytes(b"ELF_SYSLIB")
                else:
                    for rel_src, _, _ in bionic.BIONIC_FILES:
                        f = dst / rel_src
                        f.parent.mkdir(parents=True, exist_ok=True)
                        f.write_bytes(b"ELF_BIONIC")

            stderr = io.StringIO()
            with (
                mock.patch.object(bionic, "require_root"),
                mock.patch.object(bionic, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bionic, "_validate_generation_tree_trusted"),
                mock.patch.object(bionic, "_load_vendor_lp_module", return_value=fake_vendor),
                mock.patch.object(bionic, "_mount_ro", side_effect=fake_mount),
                mock.patch.object(bionic, "get_exact_mountinfo_entries", side_effect=[[{"mount_id": 101}], [{"mount_id": 102}]]),
                mock.patch.object(bionic, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bionic, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bionic, "is_mountpoint_active", return_value=False),
                mock.patch.object(bionic.subprocess, "run", side_effect=fake_run),
                contextlib.redirect_stderr(stderr),
            ):
                res = bionic.setup_runtime(rt, force=True)

            self.assertEqual(res["source_partition"], "system_a")
            self.assertEqual(tables, ["0 2000 linear 259:10 4096\n", "0 1000 linear 259:10 2048\n"])
            dm_cmds = [c for c in cmds if c[0] == "dmsetup"]
            self.assertEqual(
                [c[:2] for c in dm_cmds],
                [["dmsetup", "create"], ["dmsetup", "remove"], ["dmsetup", "create"], ["dmsetup", "remove"]],
            )
            self.assertEqual(dm_cmds[0][3], dm_cmds[1][2])
            self.assertEqual(dm_cmds[2][3], dm_cmds[3][2])
            self.assertTrue((rt / "runtime").is_symlink())
            self.assertIn("trying next system candidate", stderr.getvalue())
            self.assertIn("falling back to metadata slot 0 (system_a)", stderr.getvalue())

            # Fail closed without creating a second DM if removing the first failed DM fails.
            rt2 = pathlib.Path(td) / "rt2"
            rt2.mkdir(mode=0o755)
            fake_vendor.parse_lp_slot_with_backup.side_effect = [
                {"system_b": [(2000, 0, 4096)]},
                {"system_a": [(1000, 0, 2048)]},
            ]
            fail_cmds: list[list[str]] = []

            def fail_rm_run(cmd: list[str], **_kwargs: object) -> mock.Mock:
                fail_cmds.append(cmd)
                if cmd[:2] == ["dmsetup", "remove"]:
                    return mock.Mock(returncode=1, stdout="", stderr="device busy")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(bionic, "require_root"),
                mock.patch.object(bionic, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bionic, "_validate_generation_tree_trusted"),
                mock.patch.object(bionic, "_load_vendor_lp_module", return_value=fake_vendor),
                mock.patch.object(bionic, "_mount_ro", side_effect=RuntimeError("bad geometry")),
                mock.patch.object(bionic, "is_mountpoint_active", return_value=False),
                mock.patch.object(bionic.subprocess, "run", side_effect=fail_rm_run),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed to remove DM"):
                    bionic.setup_runtime(rt2, force=True)
            self.assertEqual(sum(1 for c in fail_cmds if c[:2] == ["dmsetup", "create"]), 1)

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

            # Qualcomm Adreno mainline DRM (e.g. Pixel 4 SM8150 2c00000.gpu / msm) -> backend == "adreno" (NOT powervr)
            adr_dev = root / "adr_dev"
            (adr_dev / "dri").mkdir(parents=True)
            (adr_dev / "dri" / "renderD128").write_text("", encoding="utf-8")
            adr_sys = root / "adr_sys"
            (adr_sys / "class" / "drm" / "renderD128" / "device").mkdir(parents=True)
            (adr_sys / "class" / "drm" / "renderD128" / "device" / "uevent").write_text("DRIVER=msm\n", encoding="utf-8")
            plat_gpu = adr_sys / "devices" / "platform" / "2c00000.gpu"
            (plat_gpu / "of_node").mkdir(parents=True)
            (plat_gpu / "uevent").write_text("DRIVER=adreno\n", encoding="utf-8")
            (plat_gpu / "of_node" / "compatible").write_bytes(b"qcom,adreno-640.1\x00qcom,adreno\x00")
            df_gpu = adr_sys / "class" / "devfreq" / "2c00000.gpu"
            df_gpu.mkdir(parents=True)
            (df_gpu / "cur_freq").write_text("257000000\n", encoding="utf-8")
            (df_gpu / "min_freq").write_text("257000000\n", encoding="utf-8")
            (df_gpu / "max_freq").write_text("585000000\n", encoding="utf-8")
            (df_gpu / "governor").write_text("msm-adreno-tz\n", encoding="utf-8")
            self.assertIsNone(gpu.discover_powervr_platform(adr_sys))
            st_adr = gpu.read_gpu_status(
                runtime_dir=root / "rt",
                lib_dir=root / "no_lib",
                dev_dir=adr_dev,
                sysfs_root=adr_sys,
                vendor_dir=root / "no_vendor",
                bionic_ready=False,
            )
            self.assertEqual(st_adr["backend"], "adreno")
            self.assertEqual(st_adr["driver"], "msm")
            self.assertTrue(st_adr["ready"])
            self.assertEqual(st_adr["sysfs"]["cur_freq_mhz"], 257.0)
            self.assertEqual(st_adr["sysfs"]["max_freq_mhz"], 585.0)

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

    def test_qmi_codec_and_bounds_validation(self) -> None:
        import struct

        msg = gnss.qmi_encode_msg(
            gnss.QMI_LOC_REGISTER_EVENTS,
            7,
            [(0x01, struct.pack("<Q", gnss.QMI_LOC_EVENT_MASK))],
        )
        flags, tx_id, msg_id, tlvs = gnss.qmi_decode_msg(msg)
        self.assertEqual(flags, gnss.QMI_FLAG_REQUEST)
        self.assertEqual(tx_id, 7)
        self.assertEqual(msg_id, gnss.QMI_LOC_REGISTER_EVENTS)
        self.assertEqual(struct.unpack("<Q", tlvs[0x01])[0], gnss.QMI_LOC_EVENT_MASK)

        ok, res, err = gnss.qmi_check_result({0x02: struct.pack("<HH", 0, 0)})
        self.assertTrue(ok)
        self.assertEqual((res, err), (0, 0))
        ok2, res2, err2 = gnss.qmi_check_result({0x02: struct.pack("<HH", 1, 0x0030)})
        self.assertFalse(ok2)
        self.assertEqual((res2, err2), (1, 0x0030))
        # Missing or truncated result TLV 0x02 MUST fail closed (never treated as success)
        self.assertEqual(gnss.qmi_check_result({}), (False, 1, 0xFFFF))
        self.assertEqual(gnss.qmi_check_result({0x02: b"\x00\x00"}), (False, 1, 0xFFFF))

        with self.assertRaises(ValueError):
            gnss.qmi_decode_msg(b"\x00\x01\x00")
        with self.assertRaises(ValueError):
            gnss.qmi_decode_msg(struct.pack("<BHHH", 0, 1, 0x21, 99) + b"\x01\x01\x00\x00")

    def test_qrtr_lookup_accepts_mpss_node_zero_and_prefers_highest_version(self) -> None:
        import os
        import struct

        class FakeQrtrSock:
            def __init__(self, responses: list[bytes]) -> None:
                self._r, self._w = os.pipe()
                os.set_blocking(self._r, False)
                self._queue = list(responses)
                self.sent: list[tuple[bytes, tuple[int, int]]] = []

            def setblocking(self, _flag: bool) -> None:
                pass

            def getsockname(self) -> tuple[int, int]:
                return (1, 16500)

            def fileno(self) -> int:
                return self._r

            def sendto(self, data: bytes, addr: tuple[int, int]) -> int:
                self.sent.append((data, addr))
                cmd = struct.unpack_from("<I", data, 0)[0]
                if cmd == gnss.QRTR_TYPE_NEW_LOOKUP and self._queue:
                    os.write(self._w, b"x")
                return len(data)

            def recvfrom(self, _n: int) -> tuple[bytes, tuple[int, int]]:
                pkt = self._queue.pop(0)
                if not self._queue:
                    try:
                        os.read(self._r, 16)
                    except BlockingIOError:
                        pass
                return pkt, (1, gnss.QRTR_PORT_CTRL)

            def close(self) -> None:
                for fd in (self._r, self._w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        # MPSS lives on QRTR node 0 (port != 0); end-of-list sentinel has all 4 fields zero.
        pkt_v1 = struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, gnss.QMI_SERVICE_LOC, 1, 0, 29)
        pkt_v2 = struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, gnss.QMI_SERVICE_LOC, (1 << 8) | 2, 0, 42)
        pkt_end = struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, 0, 0, 0, 0)
        sock = FakeQrtrSock([pkt_v1, pkt_v2, pkt_end])
        ep = gnss.qrtr_lookup_service(gnss.QMI_SERVICE_LOC, timeout_s=1.0, socket_factory=lambda *_: sock)
        self.assertEqual(ep, {"service": 16, "version": 2, "instance": 1, "node": 0, "port": 42})
        self.assertEqual(struct.unpack_from("<I", sock.sent[0][0], 0)[0], gnss.QRTR_TYPE_NEW_LOOKUP)
        self.assertEqual(struct.unpack_from("<I", sock.sent[-1][0], 0)[0], gnss.QRTR_TYPE_DEL_LOOKUP)

    def test_qmi_position_report_nmea_synthesis_and_minute_carry(self) -> None:
        import struct

        # Valid fix near Perth (-31.95235, 115.8605)
        tlvs = {
            0x01: struct.pack("<I", 0),  # SUCCESS
            0x10: struct.pack("<d", -31.95235),
            0x11: struct.pack("<d", 115.8605),
            0x18: struct.pack("<f", 2.5),  # m/s
            0x1B: struct.pack("<f", 24.5),  # alt m
            0x20: struct.pack("<f", 180.0),  # heading deg
            0x24: struct.pack("<fff", 1.2, 0.8, 1.0),  # pdop/hdop/vdop
            0x25: struct.pack("<Q", 1_765_280_000_000),  # UTC ms
            0x2C: struct.pack("<BHHH", 3, 1, 5, 12),
        }
        lines = gnss.nmea_from_qmi_position_report(tlvs)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertTrue(gnss.verify_nmea_checksum(line), line)
        gga = gnss.parse_nmea_sentence(lines[0])
        rmc = gnss.parse_nmea_sentence(lines[1])
        assert gga is not None and rmc is not None
        self.assertEqual(gga["fix_quality"], 1)
        self.assertEqual(gga["satellites"], 3)
        self.assertAlmostEqual(gga["lat"], -31.95235, places=4)
        self.assertAlmostEqual(gga["lon"], 115.8605, places=4)
        self.assertTrue(rmc["valid"])

        # Minute rounding carry edge case (e.g. 12.9999995 deg -> 59.99997' -> 1300.0000, never 1260.0000)
        lat_s, lat_h = gnss._deg_to_nmea(12.9999995, is_lat=True)
        self.assertEqual((lat_s, lat_h), ("1300.0000", "N"))

        # Searching / no-fix heartbeat
        no_fix_lines = gnss.nmea_from_qmi_position_report({0x01: struct.pack("<I", 1)}, fallback_sats=0)
        gga_nf = gnss.parse_nmea_sentence(no_fix_lines[0])
        assert gga_nf is not None
        self.assertTrue(gga_nf["checksum_ok"])
        self.assertEqual(gga_nf["fix_quality"], 0)

        # SV Info parser
        sv_entry_used = struct.pack("<IIHBIBfff", 0xFF, 1, 5, 1, 2, 0, 45.0, 120.0, 34.5)
        sv_entry_search = struct.pack("<IIHBIBfff", 0xFF, 1, 9, 1, 1, 0, 12.0, 220.0, 0.0)
        sv_res = gnss.parse_qmi_sv_info({0x10: bytes([2]) + sv_entry_used + sv_entry_search})
        self.assertEqual(sv_res, {"visible": 2, "used": 1})

    def test_qmi_loc_session_handshake_nmea_fallback_and_stop(self) -> None:
        import os
        import struct

        endpoint = {"service": 16, "version": 2, "instance": 0, "node": 0, "port": 42}
        dst = (0, 42)

        class FakeLocSock:
            def __init__(self, *, emit_raw_nmea: bool) -> None:
                self._r, self._w = os.pipe()
                os.set_blocking(self._r, False)
                self._queue: list[tuple[bytes, tuple[int, int]]] = []
                self.seen_reqs: list[tuple[int, dict[int, bytes]]] = []
                self._emit_raw_nmea = emit_raw_nmea

            def _push(self, pkt: bytes, src: tuple[int, int] = dst) -> None:
                was_empty = not self._queue
                self._queue.append((pkt, src))
                if was_empty:
                    os.write(self._w, b"x")

            def setblocking(self, _flag: bool) -> None:
                pass

            def getsockname(self) -> tuple[int, int]:
                return (1, 16501)

            def fileno(self) -> int:
                return self._r

            def sendto(self, data: bytes, addr: tuple[int, int]) -> int:
                if addr[1] == gnss.QRTR_PORT_CTRL:
                    cmd = struct.unpack_from("<I", data, 0)[0]
                    if cmd == gnss.QRTR_TYPE_NEW_LOOKUP:
                        self._push(
                            struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, 16, 2, 0, 42),
                            (1, gnss.QRTR_PORT_CTRL),
                        )
                        self._push(
                            struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, 0, 0, 0, 0),
                            (1, gnss.QRTR_PORT_CTRL),
                        )
                    return len(data)
                _flags, tx_id, msg_id, tlvs = gnss.qmi_decode_msg(data)
                self.seen_reqs.append((msg_id, tlvs))
                ok_tlv = [(0x02, struct.pack("<HH", 0, 0))]
                if msg_id == gnss.QMI_LOC_GET_ENGINE_LOCK:
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                    # Report locked (4=ALL) so session issues SET_ENGINE_LOCK(NONE)
                    self._push(
                        gnss.qmi_encode_msg(
                            msg_id,
                            0,
                            [(0x01, struct.pack("<I", 0)), (0x10, struct.pack("<I", 4))],
                            flags=gnss.QMI_FLAG_INDICATION,
                        )
                    )
                elif msg_id in (gnss.QMI_LOC_SET_ENGINE_LOCK, gnss.QMI_LOC_SET_OPERATION_MODE):
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                    self._push(
                        gnss.qmi_encode_msg(
                            msg_id, 0, [(0x01, struct.pack("<I", 0))], flags=gnss.QMI_FLAG_INDICATION
                        )
                    )
                elif msg_id == gnss.QMI_LOC_SET_NMEA_TYPES:
                    mask = struct.unpack("<I", tlvs[0x01])[0]
                    if mask == gnss.QMI_LOC_NMEA_EXTENDED_MASK:
                        # Reject extended mask so session falls back to core 0x1F
                        self._push(
                            gnss.qmi_encode_msg(
                                msg_id, tx_id, [(0x02, struct.pack("<HH", 1, 0x0030))], flags=gnss.QMI_FLAG_RESPONSE
                            )
                        )
                    else:
                        self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                        self._push(
                            gnss.qmi_encode_msg(
                                msg_id, 0, [(0x01, struct.pack("<I", 0))], flags=gnss.QMI_FLAG_INDICATION
                            )
                        )
                elif msg_id == gnss.QMI_LOC_REGISTER_EVENTS:
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                elif msg_id == gnss.QMI_LOC_START:
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                    # Push SV info + either raw NMEA or Position Report fallback
                    sv_entry = struct.pack("<IIHBIBfff", 0xFF, 1, 7, 1, 2, 0, 50.0, 90.0, 38.0)
                    self._push(
                        gnss.qmi_encode_msg(
                            gnss.QMI_LOC_EVENT_GNSS_SV_INFO_IND,
                            0,
                            [(0x10, bytes([1]) + sv_entry)],
                            flags=gnss.QMI_FLAG_INDICATION,
                        )
                    )
                    if self._emit_raw_nmea:
                        gga = gnss.format_nmea_sentence(
                            "GNGGA,120000.00,3157.1410,S,11551.6300,E,1,08,0.9,22.0,M,0.0,M,,"
                        )
                        self._push(
                            gnss.qmi_encode_msg(
                                gnss.QMI_LOC_EVENT_NMEA_IND,
                                0,
                                [(0x01, (gga + "\r\n").encode("ascii"))],
                                flags=gnss.QMI_FLAG_INDICATION,
                            )
                        )
                    else:
                        self._push(
                            gnss.qmi_encode_msg(
                                gnss.QMI_LOC_EVENT_POSITION_REPORT_IND,
                                0,
                                [
                                    (0x01, struct.pack("<I", 0)),
                                    (0x10, struct.pack("<d", -31.95235)),
                                    (0x11, struct.pack("<d", 115.8605)),
                                    (0x1B, struct.pack("<f", 22.0)),
                                    (0x25, struct.pack("<Q", 1_765_280_000_000)),
                                ],
                                flags=gnss.QMI_FLAG_INDICATION,
                            )
                        )
                elif msg_id == gnss.QMI_LOC_STOP:
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                return len(data)

            def recvfrom(self, _n: int) -> tuple[bytes, tuple[int, int]]:
                pkt, src = self._queue.pop(0)
                if not self._queue:
                    try:
                        os.read(self._r, 16)
                    except BlockingIOError:
                        pass
                return pkt, src

            def close(self) -> None:
                for fd in (self._r, self._w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        with tempfile.TemporaryDirectory() as td:
            run_dir = pathlib.Path(td) / "gnss_run"
            # Case 1: raw NMEA + engine unlock + extended->core mask fallback + STOP on exit
            sock1 = FakeLocSock(emit_raw_nmea=True)
            with gnss.QmiLocGNSSSession(
                run_dir=run_dir,
                endpoint=endpoint,
                socket_factory=lambda *_: sock1,
                require_root=False,
            ) as sess:
                self.assertEqual(sess.nmea_mask_applied, gnss.QMI_LOC_NMEA_CORE_MASK)
                lines = list(sess.iter_lines(duration_s=0.3))
                self.assertEqual(len(lines), 1)
                self.assertTrue(gnss.verify_nmea_checksum(lines[0]))
                self.assertEqual(sess.last_sv_info, {"visible": 1, "used": 1})
            sent_ids = [mid for mid, _ in sock1.seen_reqs]
            self.assertIn(gnss.QMI_LOC_SET_ENGINE_LOCK, sent_ids)
            self.assertIn(gnss.QMI_LOC_SET_OPERATION_MODE, sent_ids)
            self.assertEqual(sent_ids[-1], gnss.QMI_LOC_STOP)

            # Case 2: Position Report fallback when firmware omits 0x0026 raw NMEA
            sock2 = FakeLocSock(emit_raw_nmea=False)
            with gnss.QmiLocGNSSSession(
                run_dir=run_dir,
                endpoint=endpoint,
                socket_factory=lambda *_: sock2,
                require_root=False,
            ) as sess2:
                lines2 = list(sess2.iter_lines(duration_s=0.3))
                self.assertEqual(len(lines2), 2)
                parsed = gnss.parse_nmea_sentence(lines2[0])
                assert parsed is not None
                self.assertEqual(parsed["fix_quality"], 1)
                self.assertAlmostEqual(parsed["lat"], -31.95235, places=4)

    def test_detect_backend_distinguishes_bcm47765_and_qmi_loc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            dev = root / "dev"
            vendor = root / "vendor"
            dev.mkdir()
            vendor.mkdir()

            # SM8450 MPSS remoteproc (name=modem, compat=qcom,sm8450-mpss-pas)
            rp3 = sysfs / "class" / "remoteproc" / "remoteproc3"
            (rp3 / "device" / "of_node").mkdir(parents=True)
            (rp3 / "name").write_text("modem\n", encoding="utf-8")
            (rp3 / "firmware").write_text("qcom/sm8450/Sony/nagara/modem.mbn\n", encoding="utf-8")
            (rp3 / "device" / "of_node" / "compatible").write_bytes(b"qcom,sm8450-mpss-pas\x00")

            self.assertEqual(
                gnss.detect_gnss_backend(
                    dev_dir=dev,
                    proc_modules=root / "no_mods",
                    stock_gps_xml=root / "no_xml",
                    stock_lhd_conf=root / "no_lhd_conf",
                    bcm_lhd=root / "no_lhd",
                    bcm_gpsd=root / "no_gpsd",
                    slsi_gps_cfg=root / "no_cfg",
                    slsi_gnssd=root / "no_gnssd",
                    slsi_gnss_test=root / "no_test",
                    slsi_gnss_hal=root / "no_hal",
                    sysfs_root=sysfs,
                    qrtr_probe=lambda *_a, **_kw: None,
                ),
                "qmi-loc",
            )
            st_qmi = gnss.read_gnss_status(
                dev_dir=dev,
                proc_modules=root / "no_mods",
                stock_gps_xml=root / "no_xml",
                stock_lhd_conf=root / "no_lhd_conf",
                bcm_lhd=root / "no_lhd",
                bcm_gpsd=root / "no_gpsd",
                slsi_gps_cfg=root / "no_cfg",
                slsi_gnssd=root / "no_gnssd",
                slsi_gnss_test=root / "no_test",
                slsi_gnss_hal=root / "no_hal",
                sysfs_root=sysfs,
                root=root,
                qrtr_probe=lambda *_a, **_kw: {"service": 16, "version": 2, "instance": 0, "node": 0, "port": 42},
                bionic_ready=False,
            )
            self.assertEqual(st_qmi["backend"], "qmi-loc")
            self.assertTrue(st_qmi["ready"])
            self.assertTrue(st_qmi["qmi_loc_online"])
            out_qmi = io.StringIO()
            with (
                mock.patch.object(gnss, "read_gnss_status", return_value=st_qmi),
                contextlib.redirect_stdout(out_qmi),
            ):
                self.assertEqual(gnss.main(["status"]), 0)
            self.assertIn("Qualcomm MPSS QMI LOC GNSS: READY", out_qmi.getvalue())
            with mock.patch.object(gnss, "detect_gnss_backend", return_value="qmi-loc"):
                ns = gnss.build_parser().parse_args(["nmea"])
                self.assertIsNone(gnss._handle_non_bcm_stream_command(ns, "nmea"))
            # Pixel /dev/ttyBCM takes precedence over MPSS remoteproc
            (dev / "ttyBCM").write_text("", encoding="utf-8")
            self.assertEqual(
                gnss.detect_gnss_backend(
                    dev_dir=dev,
                    proc_modules=root / "no_mods",
                    stock_gps_xml=root / "no_xml",
                    stock_lhd_conf=root / "no_lhd_conf",
                    bcm_lhd=root / "no_lhd",
                    bcm_gpsd=root / "no_gpsd",
                    slsi_gps_cfg=root / "no_cfg",
                    slsi_gnssd=root / "no_gnssd",
                    slsi_gnss_test=root / "no_test",
                    slsi_gnss_hal=root / "no_hal",
                    sysfs_root=sysfs,
                    qrtr_probe=lambda *_a, **_kw: None,
                ),
                "bcm47765",
            )

    def test_ensure_qmi_loc_ready_bounds_stalled_systemctl_start_within_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            rp3 = sysfs / "class" / "remoteproc" / "remoteproc3"
            (rp3 / "device" / "of_node").mkdir(parents=True)
            (rp3 / "name").write_text("modem\n", encoding="utf-8")
            (rp3 / "state").write_text("offline\n", encoding="utf-8")
            (rp3 / "firmware").write_text("qcom/sm8450/Sony/nagara/modem.mbn\n", encoding="utf-8")
            (rp3 / "device" / "of_node" / "compatible").write_bytes(b"qcom,sm8450-mpss-pas\x00")
            (sysfs / "module" / "qrtr").mkdir(parents=True)
            (sysfs / "bus" / "platform" / "drivers" / "ipa" / "3f40000.ipa").mkdir(parents=True)
            fw_path = root / "lib" / "firmware" / "updates" / "qcom" / "sm8450" / "Sony" / "nagara" / "modem.mbn"
            fw_path.parent.mkdir(parents=True)
            fw_path.write_bytes(b"\x7fELF")

            seen_timeouts: list[tuple[list[str], float | None]] = []

            def fake_run(cmd: list[str], **kwargs: object) -> object:
                to = kwargs.get("timeout")
                seen_timeouts.append((list(cmd), float(to) if isinstance(to, (int, float)) else None))
                if cmd[:2] == ["systemctl", "start"] and cmd[2] == "sony-qmi-compat.service":
                    gnss.time.sleep(0.05)
                    raise gnss.subprocess.TimeoutExpired(cmd, to if isinstance(to, (int, float)) else 0.5)
                if cmd[:2] == ["systemctl", "is-active"]:
                    # If called post-deadline with a fresh 1s timeout, this would blow past 0.4s budget.
                    if isinstance(to, (int, float)) and to >= 0.9:
                        gnss.time.sleep(1.0)
                        raise gnss.subprocess.TimeoutExpired(cmd, to)
                return gnss.subprocess.CompletedProcess(cmd, 1, b"", b"")

            with (
                mock.patch.object(gnss.shutil, "which", return_value="/usr/bin/systemctl"),
                mock.patch.object(gnss, "_unit_exists", return_value=True),
                mock.patch.object(gnss.subprocess, "run", side_effect=fake_run),
            ):
                t0 = gnss.time.monotonic()
                with self.assertRaises(TimeoutError):
                    gnss.ensure_qmi_loc_ready(
                        timeout_s=0.4,
                        sysfs_root=sysfs,
                        root=root,
                        qrtr_probe=lambda *_a, **_kw: None,
                    )
                elapsed = gnss.time.monotonic() - t0

            self.assertLess(elapsed, 1.0)
            # Zero post-deadline systemctl is-active calls allowed (no 1.0s fresh timeouts after sony-qmi-compat timed out).
            self.assertTrue(all(to is not None and to <= 0.5 for _cmd, to in seen_timeouts))
            start_calls = [(cmd, to) for cmd, to in seen_timeouts if cmd[:2] == ["systemctl", "start"]]
            self.assertTrue(any(cmd[2] == "sony-qmi-compat.service" for cmd, _ in start_calls))
            # After sony-qmi-compat.service timed out, ensure_qmi_loc_ready must stop immediately
            # instead of starting rmtfs.service past the deadline.
            self.assertFalse(any(cmd[2] == "rmtfs.service" for cmd, _ in start_calls))

            # S5: exact remaining budget (no 100ms floor rounding on is-active).
            exact_to: list[float] = []

            def fake_exact(cmd: list[str], **kwargs: object) -> object:
                to = kwargs.get("timeout")
                assert isinstance(to, (int, float))
                exact_to.append(float(to))
                return gnss.subprocess.CompletedProcess(cmd, 0, b"", b"")

            with (
                mock.patch.object(gnss.shutil, "which", return_value="/usr/bin/systemctl"),
                mock.patch.object(gnss.subprocess, "run", side_effect=fake_exact),
            ):
                self.assertTrue(gnss._unit_is_active("rmtfs.service", timeout_s=0.04))
                self.assertAlmostEqual(exact_to[-1], 0.04, places=4)
                self.assertFalse(gnss._unit_is_active("rmtfs.service", timeout_s=0.0))

            # S9: transient failure on first remoteproc start helper retries and recovers on second attempt.
            popen_calls: list[list[str]] = []
            ep_ready = {"service": 16, "version": 2, "instance": 0, "node": 0, "port": 42}
            now_clk = [0.0]

            class _FakePopen:
                def __init__(self, rc: int) -> None:
                    self._rc = rc

                def poll(self) -> int | None:
                    return self._rc

                def wait(self, timeout: float | None = None) -> int:
                    return self._rc

            def fake_popen(cmd: list[str], **_kwargs: object) -> _FakePopen:
                popen_calls.append(list(cmd))
                if len(popen_calls) == 1:
                    return _FakePopen(1)
                (rp3 / "state").write_text("running\n", encoding="utf-8")
                return _FakePopen(0)

            def fake_probe(_svc: int, timeout_s: float = 0.5) -> dict[str, int] | None:
                if len(popen_calls) >= 2:
                    return ep_ready
                return None

            def fake_sleep(dt: float) -> None:
                now_clk[0] += max(dt, 2.1)

            with (
                mock.patch.object(gnss.shutil, "which", return_value=None),
                mock.patch.object(gnss.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(gnss.time, "monotonic", side_effect=lambda: now_clk[0]),
                mock.patch.object(gnss.time, "sleep", side_effect=fake_sleep),
            ):
                got_ep = gnss.ensure_qmi_loc_ready(
                    timeout_s=10.0,
                    sysfs_root=sysfs,
                    root=root,
                    run_dir=root / "run",
                    qrtr_probe=fake_probe,
                )
            self.assertEqual(got_ep, ep_ready)
            self.assertEqual(len(popen_calls), 2)

            # S5: qrtr_lookup_service starts deadline BEFORE socket setup (no 50ms floor).
            select_timeouts: list[float] = []
            clk = [100.0]

            class _IdleSock:
                def setblocking(self, _b: bool) -> None:
                    pass

                def getsockname(self) -> tuple[int, int]:
                    return (1, 9001)

                def sendto(self, _d: bytes, _a: object) -> int:
                    clk[0] += 0.008  # 8 ms spent in socket setup/send
                    return 20

                def close(self) -> None:
                    pass

            def _fake_select(_r: object, _w: object, _x: object, to: float) -> tuple[list[object], list[object], list[object]]:
                select_timeouts.append(to)
                clk[0] += to
                return ([], [], [])

            with (
                mock.patch.object(gnss.time, "monotonic", side_effect=lambda: clk[0]),
                mock.patch.object(gnss.select, "select", side_effect=_fake_select),
            ):
                self.assertIsNone(
                    gnss.qrtr_lookup_service(16, timeout_s=0.01, socket_factory=lambda *_: _IdleSock())
                )
                self.assertIsNone(
                    gnss.qrtr_lookup_service(16, timeout_s=0.0, socket_factory=lambda *_: _IdleSock())
                )
            self.assertEqual(len(select_timeouts), 1)
            self.assertAlmostEqual(select_timeouts[0], 0.002, places=4)

            # S11: per-remoteproc helper lock prevents concurrent writers while held and rechecks offline state.
            run_dir_lock = root / "run_lock"
            run_dir_lock.mkdir(mode=0o755)
            state_f = rp3 / "state"
            state_f.write_text("offline\n", encoding="utf-8")
            lock_f = run_dir_lock / ".rproc-remoteproc3.lock"
            holder_fd = gnss.os.open(str(lock_f), gnss.os.O_CREAT | gnss.os.O_RDWR, 0o600)
            try:
                gnss.fcntl.flock(holder_fd, gnss.fcntl.LOCK_EX | gnss.fcntl.LOCK_NB)
                res_busy = gnss.subprocess.run(
                    [sys.executable, "-c", gnss._RPROC_START_HELPER, str(state_f), str(lock_f)],
                    check=False,
                )
                self.assertEqual(res_busy.returncode, 2)
                self.assertEqual(state_f.read_text(encoding="utf-8").strip(), "offline")
            finally:
                gnss.fcntl.flock(holder_fd, gnss.fcntl.LOCK_UN)
                gnss.os.close(holder_fd)

            res_start = gnss.subprocess.run(
                [sys.executable, "-c", gnss._RPROC_START_HELPER, str(state_f), str(lock_f)],
                check=False,
            )
            self.assertEqual(res_start.returncode, 0)
            self.assertEqual(state_f.read_text(encoding="utf-8").strip(), "start")

            # Already non-offline state under lock must exit 0 without overwriting.
            state_f.write_text("running\n", encoding="utf-8")
            res_noop = gnss.subprocess.run(
                [sys.executable, "-c", gnss._RPROC_START_HELPER, str(state_f), str(lock_f)],
                check=False,
            )
            self.assertEqual(res_noop.returncode, 0)
            self.assertEqual(state_f.read_text(encoding="utf-8").strip(), "running")

    def test_qmi_loc_register_events_client_type_fallback_and_ctrl_disconnect(self) -> None:
        import os
        import struct

        endpoint = {"service": 16, "version": 2, "instance": 0, "node": 0, "port": 104}
        dst = (0, 104)

        class LegacyModemSock:
            """Rejects TLV 0x11 (Client Type) so QmiLocGNSSSession must fall back to mask-only."""

            def __init__(self) -> None:
                self._r, self._w = os.pipe()
                os.set_blocking(self._r, False)
                self._queue: list[tuple[bytes, tuple[int, int]]] = []
                self.reg_tlvs_seen: list[dict[int, bytes]] = []

            def _push(self, pkt: bytes, src: tuple[int, int] = dst) -> None:
                was_empty = not self._queue
                self._queue.append((pkt, src))
                if was_empty:
                    os.write(self._w, b"x")

            def setblocking(self, _flag: bool) -> None:
                pass

            def getsockname(self) -> tuple[int, int]:
                return (1, 16502)

            def fileno(self) -> int:
                return self._r

            def sendto(self, data: bytes, addr: tuple[int, int]) -> int:
                if addr[1] == gnss.QRTR_PORT_CTRL:
                    cmd = struct.unpack_from("<I", data, 0)[0]
                    if cmd == gnss.QRTR_TYPE_NEW_LOOKUP:
                        self._push(
                            struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, 16, 2, 0, 104),
                            (1, gnss.QRTR_PORT_CTRL),
                        )
                        self._push(
                            struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, 0, 0, 0, 0),
                            (1, gnss.QRTR_PORT_CTRL),
                        )
                    return len(data)
                _flags, tx_id, msg_id, tlvs = gnss.qmi_decode_msg(data)
                ok_tlv = [(0x02, struct.pack("<HH", 0, 0))]
                if msg_id == gnss.QMI_LOC_REGISTER_EVENTS:
                    self.reg_tlvs_seen.append(dict(tlvs))
                    if 0x11 in tlvs:
                        self._push(
                            gnss.qmi_encode_msg(
                                msg_id,
                                tx_id,
                                [(0x02, struct.pack("<HH", 1, 0x0030))],
                                flags=gnss.QMI_FLAG_RESPONSE,
                            )
                        )
                    else:
                        self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                else:
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                    if msg_id in (
                        gnss.QMI_LOC_GET_ENGINE_LOCK,
                        gnss.QMI_LOC_SET_OPERATION_MODE,
                        gnss.QMI_LOC_SET_NMEA_TYPES,
                    ):
                        ind_tlvs = [(0x01, struct.pack("<I", 0))]
                        if msg_id == gnss.QMI_LOC_GET_ENGINE_LOCK:
                            ind_tlvs.append((0x10, struct.pack("<I", gnss.QMI_LOC_LOCK_NONE)))
                        self._push(gnss.qmi_encode_msg(msg_id, 0, ind_tlvs, flags=gnss.QMI_FLAG_INDICATION))
                return len(data)

            def recvfrom(self, _n: int) -> tuple[bytes, tuple[int, int]]:
                pkt, src = self._queue.pop(0)
                if not self._queue:
                    try:
                        os.read(self._r, 16)
                    except BlockingIOError:
                        pass
                return pkt, src

            def close(self) -> None:
                for fd in (self._r, self._w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        with tempfile.TemporaryDirectory() as td:
            sock = LegacyModemSock()
            with gnss.QmiLocGNSSSession(
                run_dir=pathlib.Path(td) / "run",
                endpoint=endpoint,
                socket_factory=lambda *_: sock,
                require_root=False,
            ) as sess:
                # Verify struct qrtr_ctrl_pkt offsets for BYE, DEL_CLIENT, DEL_SERVER
                bye_hit = struct.pack("<IIIII", gnss.QRTR_TYPE_BYE, 0, 0, 99, 99)
                bye_miss = struct.pack("<IIIII", gnss.QRTR_TYPE_BYE, 5, 0, 0, 0)
                del_cli_hit = struct.pack("<IIIII", gnss.QRTR_TYPE_DEL_CLIENT, 0, 104, 0, 0)
                del_cli_miss = struct.pack("<IIIII", gnss.QRTR_TYPE_DEL_CLIENT, 0, 105, 0, 0)
                del_srv_hit = struct.pack("<IIIII", gnss.QRTR_TYPE_DEL_SERVER, 16, 2, 0, 104)
                del_srv_miss = struct.pack("<IIIII", gnss.QRTR_TYPE_DEL_SERVER, 17, 2, 0, 104)

                self.assertTrue(sess._is_ctrl_disconnect(bye_hit, (1, gnss.QRTR_PORT_CTRL)))
                self.assertFalse(sess._is_ctrl_disconnect(bye_miss, (1, gnss.QRTR_PORT_CTRL)))
                self.assertTrue(sess._is_ctrl_disconnect(del_cli_hit, (1, gnss.QRTR_PORT_CTRL)))
                self.assertFalse(sess._is_ctrl_disconnect(del_cli_miss, (1, gnss.QRTR_PORT_CTRL)))
                self.assertTrue(sess._is_ctrl_disconnect(del_srv_hit, (1, gnss.QRTR_PORT_CTRL)))
                self.assertFalse(sess._is_ctrl_disconnect(del_srv_miss, (1, gnss.QRTR_PORT_CTRL)))
                self.assertFalse(sess._is_ctrl_disconnect(bye_hit, (0, 104)))

        self.assertEqual(len(sock.reg_tlvs_seen), 2)
        self.assertEqual(
            struct.unpack("<I", sock.reg_tlvs_seen[0][0x11])[0],
            gnss.QMI_LOC_CLIENT_TYPE_PRIVILEGED,
        )
        self.assertNotIn(0x11, sock.reg_tlvs_seen[1])

    def test_qmi_loc_restart_watch_handshake_checks_and_nmea_fallback_gating(self) -> None:
        import os
        import struct

        endpoint = {"service": 16, "version": 2, "instance": 0, "node": 0, "port": 104}
        dst = (0, 104)

        class ScenarioLocSock:
            def __init__(
                self,
                *,
                fail_op_mode: bool = False,
                omit_ext_nmea_ind: bool = False,
                emit_del_server_after_start: bool = False,
                emit_gsv_and_bad_gga_then_pos: bool = False,
                omit_lookup_sentinel: bool = False,
            ) -> None:
                self._r, self._w = os.pipe()
                os.set_blocking(self._r, False)
                self._queue: list[tuple[bytes, tuple[int, int]]] = []
                self.ctrl_cmds: list[int] = []
                self.seen_qmi_ids: list[int] = []
                self._fail_op_mode = fail_op_mode
                self._omit_ext_nmea_ind = omit_ext_nmea_ind
                self._emit_del_server = emit_del_server_after_start
                self._emit_gsv_bad_then_pos = emit_gsv_and_bad_gga_then_pos
                self._omit_lookup_sentinel = omit_lookup_sentinel

            def _push(self, pkt: bytes, src: tuple[int, int] = dst) -> None:
                was_empty = not self._queue
                self._queue.append((pkt, src))
                if was_empty:
                    os.write(self._w, b"x")

            def setblocking(self, _flag: bool) -> None:
                pass

            def getsockname(self) -> tuple[int, int]:
                return (1, 16503)

            def fileno(self) -> int:
                return self._r

            def sendto(self, data: bytes, addr: tuple[int, int]) -> int:
                if addr[1] == gnss.QRTR_PORT_CTRL:
                    cmd = struct.unpack_from("<I", data, 0)[0]
                    self.ctrl_cmds.append(cmd)
                    if cmd == gnss.QRTR_TYPE_NEW_LOOKUP and not self._omit_lookup_sentinel:
                        self._push(
                            struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, 16, 2, 0, 104),
                            (1, gnss.QRTR_PORT_CTRL),
                        )
                        self._push(
                            struct.pack("<IIIII", gnss.QRTR_TYPE_NEW_SERVER, 0, 0, 0, 0),
                            (1, gnss.QRTR_PORT_CTRL),
                        )
                    return len(data)

                _flags, tx_id, msg_id, tlvs = gnss.qmi_decode_msg(data)
                self.seen_qmi_ids.append(msg_id)
                ok_tlv = [(0x02, struct.pack("<HH", 0, 0))]
                if msg_id == gnss.QMI_LOC_GET_ENGINE_LOCK:
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                    self._push(
                        gnss.qmi_encode_msg(
                            msg_id,
                            0,
                            [(0x01, struct.pack("<I", 0)), (0x10, struct.pack("<I", gnss.QMI_LOC_LOCK_NONE))],
                            flags=gnss.QMI_FLAG_INDICATION,
                        )
                    )
                elif msg_id == gnss.QMI_LOC_SET_OPERATION_MODE:
                    if self._fail_op_mode:
                        self._push(
                            gnss.qmi_encode_msg(
                                msg_id,
                                tx_id,
                                [(0x02, struct.pack("<HH", 1, 0x002E))],
                                flags=gnss.QMI_FLAG_RESPONSE,
                            )
                        )
                    else:
                        self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                        self._push(
                            gnss.qmi_encode_msg(
                                msg_id, 0, [(0x01, struct.pack("<I", 0))], flags=gnss.QMI_FLAG_INDICATION
                            )
                        )
                elif msg_id == gnss.QMI_LOC_SET_NMEA_TYPES:
                    mask = struct.unpack("<I", tlvs[0x01])[0]
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                    if not (self._omit_ext_nmea_ind and mask == gnss.QMI_LOC_NMEA_EXTENDED_MASK):
                        self._push(
                            gnss.qmi_encode_msg(
                                msg_id, 0, [(0x01, struct.pack("<I", 0))], flags=gnss.QMI_FLAG_INDICATION
                            )
                        )
                elif msg_id in (gnss.QMI_LOC_REGISTER_EVENTS, gnss.QMI_LOC_STOP):
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                elif msg_id == gnss.QMI_LOC_START:
                    self._push(gnss.qmi_encode_msg(msg_id, tx_id, ok_tlv, flags=gnss.QMI_FLAG_RESPONSE))
                    if self._emit_del_server:
                        self._push(
                            struct.pack("<IIIII", gnss.QRTR_TYPE_DEL_SERVER, 16, 2, 0, 104),
                            (1, gnss.QRTR_PORT_CTRL),
                        )
                    if self._emit_gsv_bad_then_pos:
                        # 1) Valid GSV-only frame + 2) Bad-checksum GGA -> must NOT suppress 0x0024 synthesis!
                        self._push(
                            gnss.qmi_encode_msg(
                                gnss.QMI_LOC_EVENT_NMEA_IND,
                                0,
                                [(0x01, b"$GPGSV,1,1,0,1*54\r\n$GPGGA,120000.00,,,,,,0,,,,,,,,*00\r\n")],
                                flags=gnss.QMI_FLAG_INDICATION,
                            )
                        )
                        self._push(
                            gnss.qmi_encode_msg(
                                gnss.QMI_LOC_EVENT_POSITION_REPORT_IND,
                                0,
                                [
                                    (0x01, struct.pack("<I", 0)),
                                    (0x10, struct.pack("<d", -31.95235)),
                                    (0x11, struct.pack("<d", 115.8605)),
                                    (0x1B, struct.pack("<f", 22.0)),
                                    (0x25, struct.pack("<Q", 1_765_280_000_000)),
                                ],
                                flags=gnss.QMI_FLAG_INDICATION,
                            )
                        )
                return len(data)

            def recvfrom(self, _n: int) -> tuple[bytes, tuple[int, int]]:
                pkt, src = self._queue.pop(0)
                if not self._queue:
                    try:
                        os.read(self._r, 16)
                    except BlockingIOError:
                        pass
                return pkt, src

            def close(self) -> None:
                for fd in (self._r, self._w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        with tempfile.TemporaryDirectory() as td:
            run_dir = pathlib.Path(td) / "run"

            # 1) Lookup watch timeout (no sentinel/match) must fail closed with TimeoutError
            s_timeout = ScenarioLocSock(omit_lookup_sentinel=True)
            with self.assertRaisesRegex(TimeoutError, "QRTR service watch"):
                with gnss.QmiLocGNSSSession(
                    run_dir=run_dir,
                    endpoint=endpoint,
                    socket_factory=lambda *_: s_timeout,
                    require_root=False,
                    watch_timeout_s=0.1,
                    transact_timeout_s=0.1,
                ):
                    pass
            self.assertEqual(s_timeout.seen_qmi_ids, [])
            self.assertEqual(s_timeout.ctrl_cmds, [gnss.QRTR_TYPE_NEW_LOOKUP, gnss.QRTR_TYPE_DEL_LOOKUP])

            # 2) Rejected SET_OPERATION_MODE(STANDALONE) must fail closed
            s_fail_op = ScenarioLocSock(fail_op_mode=True)
            with self.assertRaisesRegex(RuntimeError, "SET_OPERATION_MODE"):
                with gnss.QmiLocGNSSSession(
                    run_dir=run_dir,
                    endpoint=endpoint,
                    socket_factory=lambda *_: s_fail_op,
                    require_root=False,
                ):
                    pass
            self.assertNotIn(gnss.QMI_LOC_START, s_fail_op.seen_qmi_ids)
            self.assertEqual(s_fail_op.ctrl_cmds, [gnss.QRTR_TYPE_NEW_LOOKUP, gnss.QRTR_TYPE_DEL_LOOKUP])

            # 2) Missing indication on extended SET_NMEA_TYPES must fall back to core 0x1F,
            #    and DEL_SERVER during streaming raises RuntimeError immediately + skips QMI_LOC_STOP.
            s_disc = ScenarioLocSock(omit_ext_nmea_ind=True, emit_del_server_after_start=True)
            with self.assertRaisesRegex(RuntimeError, "disconnected"):
                with gnss.QmiLocGNSSSession(
                    run_dir=run_dir,
                    endpoint=endpoint,
                    socket_factory=lambda *_: s_disc,
                    require_root=False,
                    watch_timeout_s=0.1,
                    transact_timeout_s=0.1,
                ) as sess:
                    self.assertTrue(sess.standalone_mode_confirmed)
                    self.assertEqual(sess.nmea_mask_applied, gnss.QMI_LOC_NMEA_CORE_MASK)
                    list(sess.iter_lines(duration_s=5.0))
            self.assertNotIn(gnss.QMI_LOC_STOP, s_disc.seen_qmi_ids)
            self.assertEqual(s_disc.ctrl_cmds, [gnss.QRTR_TYPE_NEW_LOOKUP, gnss.QRTR_TYPE_DEL_LOOKUP])

            # 3) GSV-only + bad-checksum GGA must NOT suppress 0x0024 Position Report synthesis
            s_nmea = ScenarioLocSock(emit_gsv_and_bad_gga_then_pos=True)
            with gnss.QmiLocGNSSSession(
                run_dir=run_dir,
                endpoint=endpoint,
                socket_factory=lambda *_: s_nmea,
                require_root=False,
            ) as sess:
                lines = list(sess.iter_lines(duration_s=0.3))
            # Should yield GSV + bad GGA + synthesized GNGGA + synthesized GNRMC
            self.assertGreaterEqual(len(lines), 4)
            valid_ggas = [
                p
                for ln in lines
                if (p := gnss.parse_nmea_sentence(ln)) is not None
                and p.get("checksum_ok")
                and p.get("kind") == "gga"
            ]
            self.assertEqual(len(valid_ggas), 1)
            self.assertEqual(valid_ggas[0]["fix_quality"], 1)


class TestSonyQmiCompat(unittest.TestCase):
    def test_device_check_qmi_responses_and_service_hardening(self) -> None:
        import importlib.machinery
        import importlib.util
        import struct

        script = REPO_ROOT / "rootfs/overlay/usr/local/sbin/sony-qmi-compat"
        unit = REPO_ROOT / "rootfs/overlay/etc/systemd/system/sony-qmi-compat.service"
        self.assertTrue(script.is_file())
        self.assertTrue(unit.is_file())

        loader = importlib.machinery.SourceFileLoader("sony_qmi_compat_mod", str(script))
        spec = importlib.util.spec_from_loader("sony_qmi_compat_mod", loader)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            sony_dt = pathlib.Path(td) / "sony_compat"
            sony_dt.write_bytes(b"sony,pdx223\x00qcom,sm8450\x00")
            pixel_dt = pathlib.Path(td) / "pixel_compat"
            pixel_dt.write_bytes(b"google,gs101-raven\x00google,gs101\x00")
            self.assertTrue(mod.is_sony_device(sony_dt))
            self.assertFalse(mod.is_sony_device(pixel_dt))
            self.assertFalse(mod.is_sony_device(pathlib.Path(td) / "missing"))
            self.assertEqual(mod.main(["--check-device", "--compatible-path", str(sony_dt)]), 0)
            self.assertEqual(mod.main(["--check-device", "--compatible-path", str(pixel_dt)]), 1)

        # Valid QMI request for MiscTA unit 4901 -> status -22; mlog -> status 0
        req = struct.pack("<BHHH", 0x00, 7, 0x0002, 7) + struct.pack("<BHI", 0x01, 4, 4901)
        rsp = mod.build_qmi_status_response(req, -22)
        assert rsp is not None
        fl, tx, mid, mlen = struct.unpack_from("<BHHH", rsp, 0)
        self.assertEqual((fl, tx, mid, mlen), (0x02, 7, 0x0002, 7))
        self.assertEqual(struct.unpack_from("<BHi", rsp, 7), (0x01, 4, -22))
        # Reject non-requests, truncated frames, trailing bytes, and malformed TLV framing
        self.assertIsNone(mod.build_qmi_status_response(b"\x02\x01\x00\x02\x00\x00\x00", -22))
        self.assertIsNone(mod.build_qmi_status_response(b"\x00\x01\x00", -22))
        self.assertIsNone(mod.build_qmi_status_response(struct.pack("<BHHH", 0x00, 1, 2, 99), -22))
        self.assertIsNone(mod.build_qmi_status_response(req + b"\x99", -22))
        # Truncated TLV header (payload_len=2 < 3) and TLV length exceeding payload_len
        self.assertIsNone(mod.build_qmi_status_response(struct.pack("<BHHH", 0x00, 1, 2, 2) + b"\x01\x00", -22))
        self.assertIsNone(mod.build_qmi_status_response(struct.pack("<BHHH", 0x00, 1, 2, 4) + b"\x01\x08\x00\x00", -22))

        # Server registers 227/228/230, replies to MPSS requests, drains QRTR control packets, unregisters cleanly
        created_socks: list[object] = []

        class FakeQrtrSock:
            def __init__(self, idx: int) -> None:
                self.port = 16500 + idx
                self.sent: list[tuple[bytes, tuple[int, int]]] = []
                self.inbox: list[tuple[bytes, tuple[int, int]]] = []
                self.closed = False

            def setblocking(self, _flag: bool) -> None:
                pass

            def getsockname(self) -> tuple[int, int]:
                return (1, self.port)

            def sendto(self, data: bytes, addr: tuple[int, int]) -> int:
                self.sent.append((data, addr))
                return len(data)

            def recvfrom(self, _n: int) -> tuple[bytes, tuple[int, int]]:
                return self.inbox.pop(0)

            def close(self) -> None:
                self.closed = True

        def factory(*_args: object) -> FakeQrtrSock:
            s = FakeQrtrSock(len(created_socks))
            created_socks.append(s)
            return s

        srv = mod.SonyQmiCompatServer(socket_factory=factory)
        srv.open()
        self.assertEqual(len(created_socks), 3)
        reg_svcs = [struct.unpack_from("<IIIII", s.sent[0][0], 0)[1] for s in created_socks]  # type: ignore[attr-defined]
        self.assertEqual(reg_svcs, [227, 228, 230])

        # Control packet on miscta socket is drained silently without reply
        miscta_sock = created_socks[1]
        ctrl_bye = struct.pack("<IIIII", 3, 0, 0, 0, 0)
        miscta_sock.inbox.append((ctrl_bye, (1, mod.QRTR_PORT_CTRL)))  # type: ignore[attr-defined]
        self.assertFalse(srv.handle_readable(miscta_sock))
        self.assertEqual(len(miscta_sock.sent), 1)  # type: ignore[attr-defined]

        # Real MPSS MiscTA request gets -22 reply; mlog request gets 0 reply
        miscta_sock.inbox.append((req, (0, 37)))  # type: ignore[attr-defined]
        self.assertTrue(srv.handle_readable(miscta_sock))
        self.assertEqual(miscta_sock.sent[-1][1], (0, 37))  # type: ignore[attr-defined]
        self.assertEqual(struct.unpack_from("<BHi", miscta_sock.sent[-1][0], 7), (0x01, 4, -22))  # type: ignore[attr-defined]

        mlog_sock = created_socks[2]
        mlog_sock.inbox.append((req, (0, 52)))  # type: ignore[attr-defined]
        self.assertTrue(srv.handle_readable(mlog_sock))
        self.assertEqual(struct.unpack_from("<BHi", mlog_sock.sent[-1][0], 7), (0x01, 4, 0))  # type: ignore[attr-defined]
        self.assertEqual(srv.request_count, 2)

        srv.close()
        for s in created_socks:
            self.assertTrue(s.closed)  # type: ignore[attr-defined]
            self.assertEqual(struct.unpack_from("<I", s.sent[-1][0], 0)[0], mod.QRTR_TYPE_DEL_SERVER)  # type: ignore[attr-defined]

        # Partial open() failure must close BOTH already-registered sockets AND the failing socket
        partial_socks: list[FakeQrtrSock] = []

        def failing_factory(*_args: object) -> FakeQrtrSock:
            idx = len(partial_socks)
            s = FakeQrtrSock(idx)
            if idx == 1:
                def fail_send(_d: bytes, _a: tuple[int, int]) -> int:
                    raise OSError("QRTR send failed")
                s.sendto = fail_send  # type: ignore[method-assign]
            partial_socks.append(s)
            return s

        srv_fail = mod.SonyQmiCompatServer(socket_factory=failing_factory)
        with self.assertRaises(OSError):
            srv_fail.open()
        self.assertEqual(len(partial_socks), 2)
        self.assertTrue(all(s.closed for s in partial_socks))

        # Systemd unit must run unprivileged, read-only, zero block-device access, and Type=notify
        unit_text = unit.read_text(encoding="utf-8")
        for needle in (
            "Type=notify",
            "ExecCondition=/usr/local/sbin/sony-qmi-compat --check-device",
            "DynamicUser=yes",
            "PrivateDevices=yes",
            "ProtectSystem=strict",
            "RestrictAddressFamilies=AF_QIPCRTR AF_UNIX",
            "Before=rmtfs.service",
        ):
            self.assertIn(needle, unit_text)


if __name__ == "__main__":
    unittest.main()
