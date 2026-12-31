#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/bin/camera-ctl."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._helpers import load_script_module, make_bionic_slot_fallback_harness  # noqa: E402

SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "camera-ctl"
cam = load_script_module(SCRIPT_PATH, "headless_camera")


class TestPropertyParsing(unittest.TestCase):
    def test_parse_bootconfig_and_build_prop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bc = root / "bootconfig"
            bc.write_text(
                'androidboot.hw.soc.rev = "3"\n'
                'androidboot.revision = "MP1.0"\n'
                'androidboot.hardware.sku = "TESTSKU"\n'
                "# ignored comment\n",
                encoding="utf-8",
            )
            vp = root / "build.prop"
            vp.write_text(
                "# vendor props\n"
                "ro.board.platform=gs101\n"
                "ro.product.vendor.device=oriole\n"
                "ro.product.vendor.model=Pixel 6\n"
                "ro.vendor.build.version.sdk=37\n"
                "ro.product.first_api_level=31\n"
                "ro.board.api_level=202604\n"
                "ro.hardware.egl=mali\n"
                "ro.hardware.vulkan=mali\n",
                encoding="utf-8",
            )
            env = cam.build_worker_prop_env(bootconfig_path=bc, vendor_prop_path=vp)
            self.assertEqual(env["HEADLESS_CAMERA_PLATFORM"], "gs101")
            self.assertEqual(env["HEADLESS_CAMERA_DEVICE"], "oriole")
            self.assertEqual(env["HEADLESS_CAMERA_MODEL"], "Pixel 6")
            self.assertEqual(env["HEADLESS_CAMERA_SOC_REV"], "3")
            self.assertEqual(env["HEADLESS_CAMERA_REVISION"], "MP1.0")
            self.assertEqual(env["HEADLESS_CAMERA_SKU"], "TESTSKU")
            self.assertEqual(env["HEADLESS_CAMERA_SDK"], "37")

    def test_missing_files_fall_back_to_gs101_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = pathlib.Path(td) / "nonexistent"
            env = cam.build_worker_prop_env(
                bootconfig_path=missing,
                vendor_prop_path=missing,
                device_conf_path=missing,
            )
            self.assertEqual(env["HEADLESS_CAMERA_PLATFORM"], "gs101")
            self.assertEqual(env["HEADLESS_CAMERA_DEVICE"], "raven")
            self.assertEqual(env["HEADLESS_CAMERA_MODEL"], "Pixel 6 Pro")
            self.assertEqual(env["HEADLESS_CAMERA_SOC_REV"], "3")
            self.assertEqual(env["HEADLESS_CAMERA_EGL"], "mali")

            dc_oriole = pathlib.Path(td) / "oriole.conf"
            dc_oriole.write_text(
                'DEVICE_CODENAME="oriole"\nDEVICE_NAME="Google Pixel 6"\nDEVICE_SOC="gs101"\n',
                encoding="utf-8",
            )
            env_oriole = cam.build_worker_prop_env(
                bootconfig_path=missing,
                vendor_prop_path=missing,
                device_conf_path=dc_oriole,
            )
            self.assertEqual(env_oriole["HEADLESS_CAMERA_PLATFORM"], "gs101")
            self.assertEqual(env_oriole["HEADLESS_CAMERA_DEVICE"], "oriole")
            self.assertEqual(env_oriole["HEADLESS_CAMERA_MODEL"], "Google Pixel 6")

    def test_rango_device_conf_avoids_gs101_fallbacks_and_status_reports_lwis_sensors(self) -> None:
        self.assertNotIn(b"\r", SCRIPT_PATH.read_bytes(), "CRLF detected in camera-ctl")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            missing = root / "nonexistent"

            # 1. device.conf with DEVICE=rango / DEVICE_SOC=lga avoids gs101/raven/mali fallbacks
            dc_short = root / "device_short.conf"
            dc_short.write_text("DEVICE=rango\nDEVICE_SOC=lga\n", encoding="utf-8")
            env_rango = cam.build_worker_prop_env(
                bootconfig_path=missing,
                vendor_prop_path=missing,
                device_conf_path=dc_short,
            )
            self.assertEqual(env_rango["HEADLESS_CAMERA_PLATFORM"], "laguna")
            self.assertEqual(env_rango["HEADLESS_CAMERA_DEVICE"], "rango")
            self.assertEqual(env_rango["HEADLESS_CAMERA_MODEL"], "Pixel 10 Pro Fold")
            self.assertEqual(env_rango["HEADLESS_CAMERA_SOC_MODEL"], "Tensor G5")
            self.assertEqual(env_rango["HEADLESS_CAMERA_SOC_MANUFACTURER"], "Google")
            self.assertEqual(env_rango["HEADLESS_CAMERA_EGL"], "powervr")
            self.assertEqual(env_rango["HEADLESS_CAMERA_VULKAN"], "powervr")
            self.assertNotIn("HEADLESS_CAMERA_SOC_REV", env_rango)
            self.assertNotIn("HEADLESS_CAMERA_SKU", env_rango)

            # 2. device.conf with DEVICE_CODENAME=rango + live vendor/bootconfig props
            dc_full = root / "device_full.conf"
            dc_full.write_text(
                "DEVICE_CODENAME=rango\nDEVICE_NAME=Google Pixel 10 Pro Fold\nDEVICE_SOC=lga\n",
                encoding="utf-8",
            )
            bc = root / "bootconfig"
            bc.write_text(
                'androidboot.hardware = "rango"\n'
                'androidboot.revision = "MP1.0"\n'
                'androidboot.hardware.sku = "GU0NP"\n',
                encoding="utf-8",
            )
            vp = root / "build.prop"
            vp.write_text(
                "ro.board.platform=laguna\n"
                "ro.product.vendor.device=rango\n"
                "ro.product.vendor.model=Pixel 10 Pro Fold\n"
                "ro.vendor.build.version.sdk=36\n"
                "ro.product.first_api_level=36\n"
                "ro.board.api_level=202504\n"
                "ro.hardware.egl=powervr\n"
                "ro.hardware.vulkan=powervr\n",
                encoding="utf-8",
            )
            env_live = cam.build_worker_prop_env(
                bootconfig_path=bc,
                vendor_prop_path=vp,
                device_conf_path=dc_full,
            )
            self.assertEqual(env_live["HEADLESS_CAMERA_PLATFORM"], "laguna")
            self.assertEqual(env_live["HEADLESS_CAMERA_DEVICE"], "rango")
            self.assertEqual(env_live["HEADLESS_CAMERA_SKU"], "GU0NP")
            self.assertEqual(env_live["HEADLESS_CAMERA_EGL"], "powervr")

            # 3. Verify 5-sensor foldable rango constants & collect_status reporting
            expected_sensor_nodes = {
                "lwis-sensor-barghest": "rango_rear_barghest_normal",
                "lwis-sensor-imentet": "rango_rear_imentet_wide",
                "lwis-sensor-dokkaebi-tele": "rango_rear_dokkaebi_tele",
                "lwis-sensor-svarog-outer": "rango_frontouter_svarog_normal",
                "lwis-sensor-svarog": "rango_frontinner_svarog_normal",
            }
            self.assertEqual(len(cam.RANGO_CAMERA_SENSORS), 5)
            for node_name, sensor_name in expected_sensor_nodes.items():
                self.assertIn(node_name, cam.RANGO_LWIS_SENSOR_BY_NAME)
                self.assertEqual(cam.RANGO_LWIS_SENSOR_BY_NAME[node_name]["sensor"], sensor_name)

            fake_dev = root / "dev"
            fake_dev.mkdir()
            for node_name in expected_sensor_nodes:
                (fake_dev / node_name).write_text("", encoding="utf-8")
            for idx in range(24):
                (fake_dev / f"lwis-isp-{idx}").write_text("", encoding="utf-8")

            fake_apex = root / "com.google.pixel.camera.hal.apex"
            fake_apex.write_bytes(b"APEX")
            fake_mapper = root / "mapper.pixel.so"
            fake_mapper.write_bytes(b"ELF")
            rt = root / "rt"
            rt.mkdir()
            lib = root / "lib"
            lib.mkdir()

            st = cam.collect_status(
                rt,
                lib,
                fake_apex,
                dev_dir=fake_dev,
                mapper_pixel=fake_mapper,
                device_conf_path=dc_short,
                bootconfig_path=missing,
                vendor_prop_path=missing,
            )
            # Existing GS101 status keys preserved
            for key in (
                "runtime_dir",
                "runtime_ready",
                "apex_mounted",
                "binder_ready",
                "vendor_apex",
                "vendor_apex_present",
                "lwis_device_count",
                "worker_binary_present",
                "usf_shim_present",
                "catpipe_shim_present",
                "properties",
            ):
                self.assertIn(key, st)
            self.assertEqual(st["lwis_device_count"], 29)
            self.assertTrue(st["vendor_apex_present"])
            self.assertTrue(st["camera_apex_present"])
            self.assertTrue(st["mapper_pixel_present"])
            self.assertEqual(len(st["lwis_sensor_nodes"]), 5)
            self.assertEqual(
                {pathlib.Path(p).name for p in st["lwis_sensor_nodes"]},
                set(expected_sensor_nodes),
            )
            sensors_by_name = {entry["name"]: entry for entry in st["lwis_sensors"]}
            for node_name, sensor_name in expected_sensor_nodes.items():
                self.assertEqual(sensors_by_name[node_name]["sensor"], sensor_name)
            self.assertEqual(st["properties"]["HEADLESS_CAMERA_PLATFORM"], "laguna")
            self.assertEqual(st["properties"]["HEADLESS_CAMERA_DEVICE"], "rango")
            self.assertEqual(st["properties"]["HEADLESS_CAMERA_EGL"], "powervr")

            # Missing APEX and mapper.pixel.so cleanly reported as False
            st_absent = cam.collect_status(
                rt,
                lib,
                missing,
                dev_dir=fake_dev,
                mapper_pixel=missing,
                device_conf_path=missing,
                bootconfig_path=missing,
                vendor_prop_path=missing,
            )
            self.assertFalse(st_absent["vendor_apex_present"])
            self.assertFalse(st_absent["camera_apex_present"])
            self.assertFalse(st_absent["mapper_pixel_present"])
            self.assertEqual(st_absent["properties"]["HEADLESS_CAMERA_PLATFORM"], "gs101")


class TestApexPayloadSpan(unittest.TestCase):
    def test_find_stored_apex_payload_span(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ap = pathlib.Path(td) / "test.apex"
            payload = b"EXT4_SUPERBLOCK_PAYLOAD_" * 256
            with zipfile.ZipFile(ap, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("apex_manifest.pb", b"\x0a\x04test")
                zf.writestr("apex_payload.img", payload)
            off, sz = cam.find_apex_payload_span(ap)
            self.assertEqual(sz, len(payload))
            with ap.open("rb") as f:
                f.seek(off)
                self.assertEqual(f.read(sz), payload)

    def test_rejects_compressed_apex_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ap = pathlib.Path(td) / "compressed.apex"
            with zipfile.ZipFile(ap, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("apex_payload.img", b"A" * 4096)
            with self.assertRaisesRegex(RuntimeError, "compressed"):
                cam.find_apex_payload_span(ap)


class TestMountAndOwnershipSafety(unittest.TestCase):
    def test_is_mountpoint_active_handles_octal_spaces_and_child_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td) / "my runtime"
            child = base / ".stage-1" / "sys"
            child.mkdir(parents=True)
            mounts = pathlib.Path(td) / "mounts"
            escaped = os.path.realpath(str(child)).replace(" ", r"\040")
            mounts.write_text(f"/dev/mapper/headless-cam-sys-1 {escaped} ext4 ro 0 0\n", encoding="utf-8")
            self.assertTrue(cam.is_mountpoint_active(base, proc_mounts=mounts))
            self.assertTrue(cam.is_mountpoint_active(child, proc_mounts=mounts))
            other = pathlib.Path(td) / "other"
            other.mkdir()
            self.assertFalse(cam.is_mountpoint_active(other, proc_mounts=mounts))

    def test_validate_claimable_refuses_unrelated_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td) / "unrelated"
            d.mkdir(mode=0o755)
            os.chmod(d, 0o755)
            (d / "important.txt").write_text("keep", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "refusing to claim"):
                cam._validate_claimable_runtime_dir(d)

    def test_teardown_refuses_unmarked_dir_and_preserves_unrelated_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td) / "mistyped"
            d.mkdir(mode=0o755)
            os.chmod(d, 0o755)
            (d / "notes.txt").write_text("do not delete", encoding="utf-8")
            (d / ".stage-notes").write_text("plain file", encoding="utf-8")
            with mock.patch.object(cam, "_require_root"):
                with self.assertRaisesRegex(RuntimeError, "refusing to tear down"):
                    cam.teardown_runtime(d)
            self.assertTrue((d / "notes.txt").exists())
            self.assertFalse((d / ".lock").exists())

    @unittest.skipIf(os.name != "posix", "symlink ownership checks require POSIX")
    def test_publish_runtime_generation_refuses_unrelated_live_and_dangling_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            live_target = root / "other_target"
            live_target.mkdir()
            for idx, bad_target in enumerate((str(live_target), "/nonexistent/dangling-target")):
                rt = root / f"rt_{idx}"
                rt.mkdir()
                gen = rt / ".runtime.10.20"
                gen.mkdir()
                (gen / cam.GEN_MARKER_FILE).write_text(cam.GEN_MARKER_CONTENT, encoding="utf-8")
                os.symlink(bad_target, rt / "runtime")
                with self.assertRaisesRegex(RuntimeError, "refusing to overwrite unowned runtime entry"):
                    cam._publish_runtime_generation(rt, gen)
                self.assertEqual(os.readlink(rt / "runtime"), bad_target)

    @unittest.skipIf(os.name != "posix", "teardown symlink + lock inode test requires POSIX")
    def test_teardown_removes_owned_artifacts_and_preserves_lock_and_foreign(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            rt.mkdir(mode=0o755)
            os.chmod(rt, 0o755)
            (rt / cam.RUNTIME_MARKER_FILE).write_text(cam.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            lock = rt / ".lock"
            lock.write_text("", encoding="utf-8")
            os.chmod(lock, 0o600)
            lock_ino = lock.stat().st_ino
            gen = rt / ".runtime.1.2"
            gen.mkdir(mode=0o755)
            os.chmod(gen, 0o755)
            (gen / cam.GEN_MARKER_FILE).write_text(cam.GEN_MARKER_CONTENT, encoding="utf-8")
            os.symlink(gen.name, rt / "runtime")
            foreign = rt / "keep.txt"
            foreign.write_text("safe", encoding="utf-8")

            with (
                mock.patch.object(cam, "_require_root"),
                mock.patch.object(cam, "is_mountpoint_active", return_value=False),
            ):
                cam.teardown_runtime(rt)

            self.assertFalse(gen.exists())
            self.assertFalse((rt / "runtime").is_symlink())
            self.assertFalse((rt / cam.RUNTIME_MARKER_FILE).exists())
            self.assertTrue(foreign.is_file())
            self.assertTrue(lock.is_file())
            self.assertEqual(lock.stat().st_ino, lock_ino)

    def test_cleanup_stage_dir_skips_dmsetup_remove_when_mounts_active(self) -> None:
        bio = cam._load_bionic_helper()
        with tempfile.TemporaryDirectory() as td:
            stage = pathlib.Path(td) / ".stage-abc"
            stage.mkdir()
            (stage / cam.STAGE_MARKER_FILE).write_text(cam.STAGE_MARKER_CONTENT, encoding="utf-8")
            (stage / bio.STAGE_META_FILE).write_text(
                json.dumps({"dm_name": "headless-cam-sys-99"}), encoding="utf-8"
            )
            (stage / "apex").mkdir()
            (stage / "sys").mkdir()

            calls: list[list[str]] = []

            def fake_run(cmd: list[str], **_kw: object) -> mock.Mock:
                calls.append(cmd)
                if cmd[0] == "umount":
                    return mock.Mock(returncode=32, stdout="", stderr="busy")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(bio, "is_mountpoint_active", return_value=True),
                mock.patch.object(bio, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bio.subprocess, "run", side_effect=fake_run),
            ):
                errs = bio._cleanup_stage_dir(
                    stage,
                    assume_mounted_apex=True,
                    assume_mounted_sys=True,
                    profile=cam._camera_profile(bio),
                )

            self.assertTrue(errs)
            self.assertTrue(stage.exists())
            self.assertFalse(any(c[0] == "dmsetup" and c[1] == "remove" for c in calls))

    def test_verify_apex_loop_mount_checks_ro_backing_offset_and_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            apex_dir = root / "apex"
            apex_dir.mkdir()
            vendor_apex = root / "cam.apex"
            vendor_apex.write_bytes(b"APEX")
            other_file = root / "other.img"
            other_file.write_bytes(b"OTHER")

            sys_block = root / "sys_block"
            loop_dir = sys_block / "loop7" / "loop"
            loop_dir.mkdir(parents=True)
            (loop_dir / "backing_file").write_text(str(vendor_apex) + "\n", encoding="utf-8")
            (loop_dir / "offset").write_text("4096\n", encoding="utf-8")
            (loop_dir / "sizelimit").write_text("65536\n", encoding="utf-8")

            mounts = root / "mounts"
            mounts.write_text(f"/dev/loop7 {apex_dir} ext4 ro,relatime 0 0\n", encoding="utf-8")

            ok, reason = cam.verify_apex_loop_mount(
                apex_dir, vendor_apex, 4096, 65536, proc_mounts=mounts, sys_block_dir=sys_block
            )
            self.assertTrue(ok, reason)

            # Reject rw mount
            mounts.write_text(f"/dev/loop7 {apex_dir} ext4 rw,relatime 0 0\n", encoding="utf-8")
            ok_rw, _ = cam.verify_apex_loop_mount(
                apex_dir, vendor_apex, 4096, 65536, proc_mounts=mounts, sys_block_dir=sys_block
            )
            self.assertFalse(ok_rw)

            # Reject non-loop mount
            mounts.write_text(f"/dev/sda1 {apex_dir} ext4 ro,relatime 0 0\n", encoding="utf-8")
            ok_nonloop, _ = cam.verify_apex_loop_mount(
                apex_dir, vendor_apex, 4096, 65536, proc_mounts=mounts, sys_block_dir=sys_block
            )
            self.assertFalse(ok_nonloop)

            # Reject mismatched backing_file, offset, or sizelimit
            mounts.write_text(f"/dev/loop7 {apex_dir} ext4 ro,relatime 0 0\n", encoding="utf-8")
            (loop_dir / "backing_file").write_text(str(other_file) + "\n", encoding="utf-8")
            self.assertFalse(
                cam.verify_apex_loop_mount(
                    apex_dir, vendor_apex, 4096, 65536, proc_mounts=mounts, sys_block_dir=sys_block
                )[0]
            )
            (loop_dir / "backing_file").write_text(str(vendor_apex) + "\n", encoding="utf-8")
            (loop_dir / "offset").write_text("8192\n", encoding="utf-8")
            self.assertFalse(
                cam.verify_apex_loop_mount(
                    apex_dir, vendor_apex, 4096, 65536, proc_mounts=mounts, sys_block_dir=sys_block
                )[0]
            )

    @unittest.skipIf(os.name != "posix", "POSIX permissions and O_NOFOLLOW checks require POSIX")
    def test_verify_trusted_path_and_nofollow_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o755)
            # Group/world-writable or sticky runtime leaf dir rejected
            os.chmod(rt, 0o775)
            with self.assertRaises(PermissionError):
                cam.verify_trusted_path(rt, expect_dir=True, strict_ancestors=False)
            os.chmod(rt, 0o1777)
            with self.assertRaises(PermissionError):
                cam.verify_trusted_path(rt, expect_dir=True, strict_ancestors=False)
            os.chmod(rt, 0o755)
            cam.verify_trusted_path(rt, expect_dir=True, strict_ancestors=False)

            # Sticky owned ancestor is allowed, while non-sticky writable ancestor is rejected
            sticky_parent = root / "sticky_parent"
            sticky_parent.mkdir(mode=0o755)
            os.chmod(sticky_parent, 0o1777)
            sticky_leaf = sticky_parent / "rt"
            sticky_leaf.mkdir(mode=0o755)

            writable_parent = root / "writable_parent"
            writable_parent.mkdir(mode=0o755)
            os.chmod(writable_parent, 0o777)
            writable_leaf = writable_parent / "rt"
            writable_leaf.mkdir(mode=0o755)

            real_lstat = os.lstat
            my_uid = os.geteuid()

            def _fake_lstat(p: object) -> os.stat_result:
                st = real_lstat(p)
                if st.st_uid == 0 and my_uid != 0:
                    return os.stat_result(
                        (
                            st.st_mode,
                            st.st_ino,
                            st.st_dev,
                            st.st_nlink,
                            my_uid,
                            st.st_gid,
                            st.st_size,
                            st.st_atime,
                            st.st_mtime,
                            st.st_ctime,
                        )
                    )
                return st

            try:
                with mock.patch("os.lstat", side_effect=_fake_lstat):
                    cam.verify_trusted_path(sticky_leaf, expect_dir=True, strict_ancestors=True)
                    with self.assertRaises(PermissionError):
                        cam.verify_trusted_path(writable_leaf, expect_dir=True, strict_ancestors=True)
            finally:
                os.chmod(sticky_parent, 0o755)
                os.chmod(writable_parent, 0o755)

            # Symlinked .lock rejected via O_NOFOLLOW
            victim = root / "victim"
            victim.write_text("keep", encoding="utf-8")
            os.symlink(str(victim), rt / ".lock")
            with self.assertRaises(OSError):
                with cam._runtime_lock(rt):
                    pass

    @unittest.skipIf(os.name != "posix", "generation tree permission checks require POSIX")
    def test_validate_generation_tree_rejects_writable_or_unexpected_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gen = pathlib.Path(td) / ".runtime.1.2"
            (gen / "bionic").mkdir(parents=True, mode=0o755)
            (gen / "syslib64" / "bootstrap").mkdir(parents=True, mode=0o755)
            for p in (gen, gen / "bionic", gen / "syslib64", gen / "syslib64" / "bootstrap"):
                os.chmod(p, 0o755)
            (gen / cam.GEN_MARKER_FILE).write_text(cam.GEN_MARKER_CONTENT, encoding="utf-8")
            os.chmod(gen / cam.GEN_MARKER_FILE, 0o644)
            for _, fn, mode in cam.BIONIC_FILES:
                f = gen / "bionic" / fn
                f.write_bytes(b"ELF")
                os.chmod(f, mode)
            for rel in cam.SYSTEM_LIB64_FILES:
                f = gen / "syslib64" / rel
                f.write_bytes(b"SO")
                os.chmod(f, 0o644)

            cam._validate_generation_tree_trusted(gen)

            # World-writable linker64 must be rejected
            os.chmod(gen / "bionic" / "linker64", 0o777)
            with self.assertRaises(PermissionError):
                cam._validate_generation_tree_trusted(gen)
            os.chmod(gen / "bionic" / "linker64", 0o755)

            # Extra unexpected file in bionic must be rejected
            (gen / "bionic" / "evil.so").write_bytes(b"BAD")
            with self.assertRaisesRegex(RuntimeError, "unexpected files"):
                cam._validate_generation_tree_trusted(gen)
            (gen / "bionic" / "evil.so").unlink()

            # Optional Android 17+ system library (graphicsenv_flags_c_lib.so) is allowed when valid
            opt_rel = cam.OPTIONAL_SYSTEM_LIB64_FILES[0]
            opt_file = gen / "syslib64" / opt_rel
            opt_file.write_bytes(b"SO")
            os.chmod(opt_file, 0o644)
            cam._validate_generation_tree_trusted(gen)

            # Empty or writable optional system library must still be rejected
            opt_file.write_bytes(b"")
            with self.assertRaisesRegex(RuntimeError, "empty optional system library"):
                cam._validate_generation_tree_trusted(gen)
            opt_file.write_bytes(b"SO")
            os.chmod(opt_file, 0o666)
            with self.assertRaises(PermissionError):
                cam._validate_generation_tree_trusted(gen)
            os.chmod(opt_file, 0o644)

            # Unexpected extra file in syslib64 must still be rejected
            (gen / "syslib64" / "evil_sys.so").write_bytes(b"BAD")
            with self.assertRaisesRegex(RuntimeError, "unexpected files"):
                cam._validate_generation_tree_trusted(gen)

    def test_teardown_preserves_marker_when_unverified_apex_mount_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            rt.mkdir(mode=0o755)
            marker = rt / cam.RUNTIME_MARKER_FILE
            marker.write_text(cam.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            apex = rt / "apex"
            apex.mkdir(mode=0o755)
            fake_vendor_apex = pathlib.Path(td) / "cam.apex"
            with zipfile.ZipFile(fake_vendor_apex, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("apex_payload.img", b"X" * 4096)

            umount_called = False

            def fake_umount(_target: pathlib.Path):
                nonlocal umount_called
                umount_called = True
                return None

            with (
                mock.patch.object(cam, "_require_root"),
                mock.patch.object(cam, "is_mountpoint_active", return_value=True),
                mock.patch.object(cam, "verify_apex_loop_mount", return_value=(False, "unrelated mount")),
                mock.patch.object(cam, "_umount_checked", side_effect=fake_umount),
            ):
                with self.assertRaisesRegex(RuntimeError, "refusing to unmount unverified mount"):
                    cam.teardown_runtime(rt, vendor_apex=fake_vendor_apex)

            self.assertFalse(umount_called)
            # Marker must remain intact when teardown fails!
            self.assertTrue(marker.is_file())


class TestWorkerCommandBuilder(unittest.TestCase):
    def test_build_worker_command_contains_rprivate_mounts_and_shims(self) -> None:
        rt = pathlib.Path("/run/headless-camera")
        lib = pathlib.Path("/usr/local/lib/headless-camera")
        cmd, env = cam.build_worker_command(
            ["--camera", "1", "--width", "1280", "--height", "720"],
            runtime_dir=rt,
            lib_dir=lib,
            skip_cat_types="11",
            prop_env={"HEADLESS_CAMERA_SOC_REV": "3"},
        )
        self.assertEqual(cmd[:3], ["unshare", "-m", "sh"])
        script = cmd[4]
        self.assertIn("mount --make-rprivate /", script)
        self.assertIn("usf_spectral_api.so", script)
        self.assertIn("libheadless_catpipe_shim.so", script)
        self.assertIn("HEADLESS_CAMERA_SKIP_CAT_TYPES=11", script)
        self.assertIn("cd /", script)
        self.assertIn("headless-camera-worker", script)
        self.assertEqual(env["HEADLESS_CAMERA_SOC_REV"], "3")

    def test_rejects_dotdot_traversal_and_normalizes_relative_paths(self) -> None:
        # Reject '..' parent traversal in verify_trusted_path and build_worker_command
        with self.assertRaises(PermissionError):
            cam.verify_trusted_path(pathlib.Path("/tmp/sym/../other"), expect_dir=True)
        with self.assertRaises(PermissionError):
            cam.build_worker_command(
                ["--list-cameras"],
                runtime_dir=pathlib.Path("/run/sym/../headless-camera"),
                lib_dir=pathlib.Path("/usr/local/lib/headless-camera"),
                prop_env={},
            )
        with self.assertRaises(PermissionError):
            cam.build_worker_command(
                ["--list-cameras"],
                runtime_dir=pathlib.Path("/run/headless-camera"),
                lib_dir=pathlib.Path("/usr/local/sym/../lib"),
                prop_env={},
            )

        # Relative runtime/lib paths are converted to absolute paths before `cd /`
        rel_rt = pathlib.Path("rel_runtime_dir")
        rel_lib = pathlib.Path("rel_lib_dir")
        cmd, _ = cam.build_worker_command(
            ["--list-cameras"],
            runtime_dir=rel_rt,
            lib_dir=rel_lib,
            prop_env={},
        )
        script = cmd[4]
        expected_rt = pathlib.Path(os.getcwd()) / rel_rt
        expected_lib = pathlib.Path(os.getcwd()) / rel_lib
        self.assertIn(str(expected_rt / "apex"), script)
        self.assertIn(str(expected_lib / "headless-camera-worker"), script)
        self.assertIn(str(expected_lib / "shim" / "usf_spectral_api.so"), script)

        # cmd_list_cameras must pass verified canonical paths from _verify_runtime_and_assets
        verified_rt = pathlib.Path("/verified/rt")
        verified_lib = pathlib.Path("/verified/lib")
        args = cam.build_parser().parse_args(
            ["--runtime-dir", "raw_rt", "--lib-dir", "raw_lib", "list-cameras"]
        )
        seen_kwargs: dict[str, object] = {}

        def fake_build(worker_args, **kwargs):
            seen_kwargs.update(kwargs)
            return (["true"], {})

        with (
            mock.patch.object(cam, "_require_root"),
            mock.patch.object(cam, "_acquire_camera_locks", return_value=[]),
            mock.patch.object(cam, "_release_lock_fds"),
            mock.patch.object(cam, "_verify_runtime_and_assets", return_value=(verified_rt, verified_lib)),
            mock.patch.object(cam, "build_worker_command", side_effect=fake_build),
            mock.patch.object(cam.os, "execvpe"),
        ):
            rc = cam.cmd_list_cameras(args)
        self.assertEqual(rc, 0)
        self.assertEqual(seen_kwargs["runtime_dir"], verified_rt)
        self.assertEqual(seen_kwargs["lib_dir"], verified_lib)

    def test_parse_and_validate_camera_specs(self) -> None:
        self.assertEqual(cam.parse_camera_spec("0"), (0, None, "0"))
        self.assertEqual(cam.parse_camera_spec("0.3"), (0, 3, "0.3"))
        self.assertEqual(cam.parse_camera_spec("0.4"), (0, 4, "0.4"))
        for bad in ("", "01", "0.", ".3", "-1", "0.2.3", "abc"):
            with self.assertRaises(ValueError):
                cam.parse_camera_spec(bad)

        self.assertEqual(cam.validate_camera_specs(["0.3", "0.4"]), ["0.3", "0.4"])
        self.assertEqual(cam.validate_camera_specs(["0", "1"]), ["0", "1"])
        for bad_list in (
            [],
            ["0.2", "0.3", "0.4"],
            ["0.3", "0.3"],
            ["0", "0.3"],
            ["0.3", "1"],
        ):
            with self.assertRaises(ValueError):
                cam.validate_camera_specs(bad_list)

        self.assertEqual(cam.parse_stream_fd_spec("0.3:4"), ("0.3", 4))
        for bad_sfd in ("0.3", "0.3:1", "0.3:2", "0.3:abc", "bad:4"):
            with self.assertRaises(ValueError):
                cam.parse_stream_fd_spec(bad_sfd)

    @unittest.skipIf(os.name != "posix", "flock ISP hardware lock tests require POSIX")
    def test_hw_lock_blocks_concurrent_holder_and_teardown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            isp_lock = root / "host-isp.lock"
            rt1 = root / "rt1"
            rt2 = root / "rt2"
            rt1.mkdir(mode=0o755)
            rt2.mkdir(mode=0o755)
            (rt1 / cam.RUNTIME_MARKER_FILE).write_text(cam.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            (rt2 / cam.RUNTIME_MARKER_FILE).write_text(cam.RUNTIME_MARKER_CONTENT, encoding="utf-8")

            with mock.patch.object(cam, "DEFAULT_ISP_LOCK_PATH", isp_lock):
                with cam._camera_hw_lock(rt1):
                    # Second holder on same runtime dir is blocked
                    with self.assertRaisesRegex(RuntimeError, "camera ISP hardware is busy"):
                        with cam._camera_hw_lock(rt1):
                            pass
                    # Second holder on a DIFFERENT --runtime-dir is ALSO blocked by host-wide ISP lock
                    with self.assertRaisesRegex(RuntimeError, "camera ISP hardware is busy"):
                        with cam._camera_hw_lock(rt2):
                            pass
                    # Teardown on active runtime dir is blocked
                    with mock.patch.object(cam, "_require_root"):
                        with self.assertRaisesRegex(RuntimeError, "camera runtime is busy"):
                            cam.teardown_runtime(rt1)

                    # BUG283: setup --force on active runtime dir is ALSO blocked BEFORE touching apex/runtime
                    umount_calls: list[pathlib.Path] = []
                    fake_apex = root / "cam.apex"
                    with zipfile.ZipFile(fake_apex, "w", compression=zipfile.ZIP_STORED) as zf:
                        zf.writestr("apex_payload.img", b"APEX")
                    with (
                        mock.patch.object(cam, "_require_root"),
                        mock.patch.object(cam, "ensure_binderfs"),
                        mock.patch.object(cam, "APEX_MOUNTPOINT_IN_NS", root / "ns_apex"),
                        mock.patch.object(cam, "SYSLIB_MOUNTPOINT_IN_NS", root / "ns_syslib"),
                        mock.patch.object(cam, "_umount_checked", side_effect=lambda p: umount_calls.append(p) or None),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "camera runtime is busy"):
                            cam.setup_runtime(rt1, vendor_apex=fake_apex, force=True)
                    self.assertEqual(umount_calls, [])

                # Teardown ALWAYS acquires .hw.lock even when .hw.lock has never existed yet (rt2)
                self.assertFalse((rt2 / cam.HW_LOCK_FILE).exists())
                with mock.patch.object(cam, "_require_root"):
                    cam.teardown_runtime(rt2)
                self.assertTrue((rt2 / cam.HW_LOCK_FILE).is_file())

                # Once released, teardown on rt1 succeeds and preserves .hw.lock inode
                hw_ino = (rt1 / cam.HW_LOCK_FILE).stat().st_ino
                with mock.patch.object(cam, "_require_root"):
                    cam.teardown_runtime(rt1)
                self.assertTrue((rt1 / cam.HW_LOCK_FILE).is_file())
                self.assertEqual((rt1 / cam.HW_LOCK_FILE).stat().st_ino, hw_ino)

    @unittest.skipIf(os.name != "posix", "pipe fd inheritance tests require POSIX")
    def test_cmd_stream_multi_validates_fds_and_passes_streams_to_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            isp_lock = root / "host-isp.lock"
            rt = root / "rt"
            rt.mkdir(mode=0o755)
            (rt / cam.RUNTIME_MARKER_FILE).write_text(cam.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            r0, w0 = os.pipe()
            r1, w1 = os.pipe()
            try:
                args = cam.build_parser().parse_args(
                    [
                        "--runtime-dir", str(rt),
                        "stream-multi",
                        "--stream", f"0.3:{w0}",
                        "--stream", f"0.4:{w1}",
                        "--width", "1280",
                        "--height", "720",
                        "--fps", "15",
                    ]
                )
                captured_args: list[str] = []
                lock_held_during_verify = False

                def fake_verify(rdir, ldir):
                    nonlocal lock_held_during_verify
                    # Confirm BOTH locks are already held when _verify_runtime_and_assets runs
                    with self.assertRaisesRegex(RuntimeError, "busy"):
                        cam._acquire_file_lock_nb(isp_lock, label="isp")
                    with self.assertRaisesRegex(RuntimeError, "busy"):
                        cam._acquire_file_lock_nb(rt / cam.HW_LOCK_FILE, label="rt")
                    lock_held_during_verify = True
                    return (rt, pathlib.Path("/lib"))

                def fake_build(worker_args, **kwargs):
                    captured_args.extend(worker_args)
                    return (["true"], {})

                exec_called = False

                def fake_execvpe(file, cmd, env):
                    nonlocal exec_called
                    exec_called = True
                    # Simulate execvpe failure to ensure lock fds get closed cleanly
                    raise RuntimeError("stop-before-exec")

                with (
                    mock.patch.object(cam, "DEFAULT_ISP_LOCK_PATH", isp_lock),
                    mock.patch.object(cam, "_require_root"),
                    mock.patch.object(cam, "_verify_runtime_and_assets", side_effect=fake_verify),
                    mock.patch.object(cam, "build_worker_command", side_effect=fake_build),
                    mock.patch.object(cam.os, "execvpe", side_effect=fake_execvpe),
                ):
                    with self.assertRaisesRegex(RuntimeError, "stop-before-exec"):
                        cam.cmd_stream_multi(args)

                    self.assertTrue(lock_held_during_verify)
                    self.assertTrue(exec_called)
                    self.assertIn("--stream", captured_args)
                    self.assertIn(f"0.3:{w0}", captured_args)
                    self.assertIn(f"0.4:{w1}", captured_args)
                    # Verify both locks were released cleanly after exec failure
                    with cam._camera_hw_lock(rt):
                        pass

                    # Closed fd must be rejected cleanly before opening locks
                    closed_fd = os.dup(w0)
                    os.close(closed_fd)
                    bad_args = cam.build_parser().parse_args(
                        ["--runtime-dir", str(rt), "stream-multi", "--stream", f"0.3:{closed_fd}"]
                    )
                    with self.assertRaisesRegex(RuntimeError, "not open"):
                        cam.cmd_stream_multi(bad_args)
            finally:
                for fd in (r0, w0, r1, w1):
                    os.close(fd)

    def test_exposure_and_focus_args_validation_and_forwarding(self) -> None:
        self.assertEqual(cam.validate_exposure_focus_args(), [])
        self.assertEqual(
            cam.validate_exposure_focus_args(
                night_mode="auto",
                max_exposure_ms=180,
                max_iso=3200,
                night_target_luma=80,
                ev_comp=6,
                focus_distance=0.0,
            ),
            [
                "--night-mode", "auto",
                "--max-exposure-ms", "180",
                "--max-iso", "3200",
                "--night-target-luma", "80",
                "--ev-comp", "6",
                "--focus-distance", "0",
            ],
        )
        self.assertEqual(
            cam.validate_exposure_focus_args(focus_distance=0.25),
            ["--focus-distance", "0.25"],
        )
        # Signed negative zero must normalize to "0" so freestanding worker accepts it
        self.assertEqual(
            cam.validate_exposure_focus_args(focus_distance=-0.0),
            ["--focus-distance", "0"],
        )
        # Small positive distances must preserve precision and never round down to "0"
        self.assertEqual(
            cam.validate_exposure_focus_args(focus_distance=0.00001),
            ["--focus-distance", "0.00001"],
        )
        self.assertEqual(
            cam.validate_exposure_focus_args(focus_distance=0.000001),
            ["--focus-distance", "0.000001"],
        )
        for bad_kw in (
            {"night_mode": "invalid"},
            {"max_exposure_ms": 10},
            {"max_exposure_ms": 600},
            {"max_iso": 100},
            {"max_iso": 20000},
            {"night_target_luma": 5},
            {"night_target_luma": 250},
            {"ev_comp": 25},
            {"ev_comp": -25},
            {"focus_distance": -0.1},
            {"focus_distance": 1e-7},
            {"focus_distance": 1e-9},
            {"focus_distance": 16.0},
            {"focus_distance": float("nan")},
            {"focus_distance": float("inf")},
        ):
            with self.assertRaises(ValueError):
                cam.validate_exposure_focus_args(**bad_kw)

        # CLI Decimal parser must reject underflowing nonzero strings before float conversion
        parser = cam.build_parser()
        for ok_str, expected in (
            ("0", 0.0),
            ("-0", 0.0),
            ("0.00001", 1e-5),
            ("15", 15.0),
            ("auto", "auto"),
            ("AUTO", "auto"),
            ("0.4=0.5", "0.4=0.5"),
            ("0.4=0.5,0.2=auto", "0.4=0.5,0.2=auto"),
            ("0.4=-0, 0.2=AUTO", "0.4=0,0.2=auto"),
            ("0.2=0.5500,0.4=0.45", "0.2=0.55,0.4=0.45"),
            ("0=0.5,1=auto", "0=0.5,1=auto"),
        ):
            ns = parser.parse_args(["stream", f"--focus-distance={ok_str}"])
            self.assertEqual(ns.focus_distance, expected)
        for bad_str in (
            "1e-1000",
            "-1e-1000",
            "1e-1000000000",
            "0.0000001",
            "15.000000000000000001",
            "nan",
            "inf",
            "1_0",
            "",
            ",",
            "0.4=",
            "=0.5",
            "0.4=0.5,",
            ",0.4=0.5",
            "0.4=0.5,,0.2=auto",
            "0.4=0.5=0.6",
            "0.4=0.5,0.4=0.3",
            "0.2=0.5,0.3=0.5,0.4=0.5",
            "bogus=0.5",
            "0.4=1e-7",
            "0.4=1e-1000",
            "0.4=-0.1",
            "0.4=16",
            "0.4=nan",
            "0.4=0.5,0.2",
        ):
            with self.assertRaises(SystemExit, msg=f"expected rejection for {bad_str!r}"):
                parser.parse_args(["stream", f"--focus-distance={bad_str}"])

        # Per-stream focus validation & forwarding against active camera specs
        self.assertEqual(cam.validate_exposure_focus_args(focus_distance="auto"), [])
        self.assertEqual(
            cam.validate_exposure_focus_args(focus_distance="0.4=0.5", camera_specs=["0.2", "0.4"]),
            ["--focus-distance", "0.4=0.5"],
        )
        self.assertEqual(
            cam.validate_exposure_focus_args(focus_distance="0.4=0.5,0.2=auto", camera_specs=["0.2", "0.4"]),
            ["--focus-distance", "0.4=0.5,0.2=auto"],
        )
        self.assertEqual(
            cam.validate_exposure_focus_args(focus_distance="0.2=0.55,0.4=0.45", camera_specs=["0.2", "0.4"]),
            ["--focus-distance", "0.2=0.55,0.4=0.45"],
        )
        with self.assertRaisesRegex(ValueError, "does not match active camera stream"):
            cam.validate_exposure_focus_args(focus_distance="0.3=0.5", camera_specs=["0.2", "0.4"])
        with self.assertRaises(ValueError):
            cam.validate_exposure_focus_args(focus_distance=True)

        # Help output must advertise SPEC=D|auto for setup.sh compatibility preflight
        multi_help = parser.format_help()
        self.assertIn("stream-multi", multi_help)
        sp_multi_help = next(
            a.choices["stream-multi"].format_help()
            for a in parser._actions
            if hasattr(a, "choices") and isinstance(a.choices, dict) and "stream-multi" in a.choices
        )
        self.assertIn("SPEC=D|auto", sp_multi_help)

        # Default snapshot waits for night-AE convergence when night-mode is auto/on while preserving explicit --warmup
        self.assertEqual(cam.build_snapshot_warmup_args(None, "off"), ["--warmup", "20"])
        self.assertEqual(cam.build_snapshot_warmup_args(None, "on"), ["--warmup", "20", "--wait-night-converge"])
        self.assertEqual(cam.build_snapshot_warmup_args(None, "auto"), ["--warmup", "20", "--wait-night-converge"])
        self.assertEqual(cam.build_snapshot_warmup_args(10, "auto"), ["--warmup", "10"])
        with self.assertRaises(ValueError):
            cam.build_snapshot_warmup_args(300, "auto")
        snap_ns = parser.parse_args(["snapshot", "-o", "/tmp/x.jpg", "--night-mode", "auto"])
        self.assertIsNone(snap_ns.warmup)

    def test_worker_luma_thresholds_handle_limited_range_black_at_target_20(self) -> None:
        worker_src = (REPO_ROOT / "tools" / "camera" / "worker.c").read_text(encoding="utf-8")
        fn_start = worker_src.index("static void compute_luma_thresholds(")
        fn_end = worker_src.index("static int candidate_frame_matches_convergence(", fn_start)
        fn_code = worker_src[fn_start:fn_end]
        self.assertIn("#define LUMA_LIMITED_BLACK 16.0", worker_src)

        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("gcc required for C luma threshold test")
        with tempfile.TemporaryDirectory() as td:
            src_c = pathlib.Path(td) / "test_thresh.c"
            bin_c = pathlib.Path(td) / "test_thresh"
            src_c.write_text(
                "#include <stdio.h>\n"
                "#define LUMA_LIMITED_BLACK 16.0\n"
                + fn_code
                + "\nint main(void) {\n"
                "  double dt=0, nlo=0, nhi=0;\n"
                "  compute_luma_thresholds(20.0, &dt, &nlo, &nhi);\n"
                "  /* Y=16 (limited-range black) must be strictly below both dark_thresh and night_lo */\n"
                "  if (!(16.0 < dt && 16.0 < nlo && nlo < 20.0 && nhi == 28.0)) {\n"
                "    fprintf(stderr, \"target=20 failed: dt=%.3f nlo=%.3f nhi=%.3f\\n\", dt, nlo, nhi);\n"
                "    return 1;\n"
                "  }\n"
                "  compute_luma_thresholds(75.0, &dt, &nlo, &nhi);\n"
                "  if (!(dt == 57.0 && nlo == 69.0 && nhi == 83.0)) {\n"
                "    fprintf(stderr, \"target=75 failed: dt=%.3f nlo=%.3f nhi=%.3f\\n\", dt, nlo, nhi);\n"
                "    return 2;\n"
                "  }\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            rc_comp = subprocess.run([gcc, "-Wall", "-Wextra", str(src_c), "-o", str(bin_c)], capture_output=True, text=True)
            self.assertEqual(rc_comp.returncode, 0, rc_comp.stderr)
            rc_run = subprocess.run([str(bin_c)], capture_output=True, text=True)
            self.assertEqual(rc_run.returncode, 0, rc_run.stderr)

    def test_worker_per_stream_focus_parser_and_libcxx_map_abi(self) -> None:
        worker_src = (REPO_ROOT / "tools" / "camera" / "worker.c").read_text(encoding="utf-8")
        # Verify ABI & capability markers relied on by HAL and setup.sh preflight
        self.assertIn("SPEC=D|auto", worker_src)
        self.assertIn("_ZN7android17google_camera_hal17HalCameraMetadata6CreateEmm", worker_src)
        self.assertIn('_Static_assert(sizeof(capture_req_t) == 0x88', worker_src)
        self.assertIn('_Static_assert(offsetof(capture_req_t, phys_settings) == 0x58', worker_src)

        roles_start = worker_src.index("typedef struct {\n    const char *lead;")
        roles_end = worker_src.index("static const char *env_or_default(", roles_start)
        roles_code = worker_src[roles_start:roles_end]

        map_start = worker_src.index("typedef struct libcxx_hash_node libcxx_hash_node_t;")
        map_end = worker_src.index("typedef struct {\n    uint32_t physical_camera_id;", map_start)
        map_code = worker_src[map_start:map_end]

        parse_start = worker_src.index("static int parse_u32_range(")
        parse_end = worker_src.index("static const char *facing_str(", parse_start)
        parse_code = worker_src[parse_start:parse_end]

        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("gcc required for C focus/libcxx ABI test")
        with tempfile.TemporaryDirectory() as td:
            src_c = pathlib.Path(td) / "test_focus.c"
            bin_c = pathlib.Path(td) / "test_focus"
            src_c.write_text(
                "#include <stddef.h>\n"
                "#include <stdint.h>\n"
                "#include <stdio.h>\n"
                "#include <string.h>\n"
                "#define MAX_STREAMS 2\n"
                "#define FOCUS_MODE_AUTO 0\n"
                "#define FOCUS_MODE_MANUAL 1\n"
                "typedef struct { void *begin; void *end; void *cap; } cpp_vec_t;\n"
                "typedef struct {\n"
                "  uint32_t logical_id; uint8_t is_physical; uint32_t physical_id;\n"
                "  int mode; float distance;\n"
                "} focus_entry_t;\n"
                "static int g_focus_has_global = 0;\n"
                "static int g_focus_global_mode = FOCUS_MODE_AUTO;\n"
                "static float g_focus_global_distance = 0.0f;\n"
                "static focus_entry_t g_focus_entries[MAX_STREAMS];\n"
                "static int g_num_focus_entries = 0;\n"
                + roles_code
                + "\n"
                + map_code
                + "\n"
                + parse_code
                + "\nstatic void *libcxx_find(const libcxx_u32_ptr_map_t *m, uint32_t key) {\n"
                "  size_t b = ((size_t)key) & (m->bucket_count - 1);\n"
                "  libcxx_hash_node_base_t *pred = (libcxx_hash_node_base_t *)m->bucket_ptr[b];\n"
                "  if (!pred) return NULL;\n"
                "  for (libcxx_hash_node_t *n = pred->next; n; n = n->base.next) {\n"
                "    if ((n->hash & (m->bucket_count - 1)) != b) break;\n"
                "    if (n->key == key) return n->value;\n"
                "  }\n"
                "  return NULL;\n"
                "}\n"
                "int main(void) {\n"
                "  void *buckets[8];\n"
                "  libcxx_u32_ptr_map_t m;\n"
                "  libcxx_hash_node_t n0, n1, n2;\n"
                "  int v2 = 2, v4 = 4, v10 = 10, init_meta = 99;\n"
                "  /* Distinct buckets (2 and 4) */\n"
                "  phys_map_init(&m, buckets, 8);\n"
                "  phys_map_put(&m, &n0, 4, &v4);\n"
                "  phys_map_put(&m, &n1, 2, &v2);\n"
                "  if (m.size != 2 || libcxx_find(&m, 4) != &v4 || libcxx_find(&m, 2) != &v2 || libcxx_find(&m, 3) != NULL) return 1;\n"
                "  /* Colliding bucket (10 collides with 2 mod 8) + distinct bucket (4) */\n"
                "  phys_map_put(&m, &n2, 10, &v10);\n"
                "  if (m.size != 3 || libcxx_find(&m, 10) != &v10 || libcxx_find(&m, 2) != &v2 || libcxx_find(&m, 4) != &v4) return 2;\n"
                "  /* Verify singly-linked list iteration sees all 3 entries */\n"
                "  int cnt = 0; for (libcxx_hash_node_t *p = m.p1.next; p; p = p->base.next) cnt++;\n"
                "  if (cnt != 3) return 3;\n"
                "  /* Multi-frame request attachment: physical focus attaches BOTH settings and phys_settings on every frame */\n"
                "  uint32_t pids[1] = {4}; void *pmetas[1] = {&v4};\n"
                "  for (uint32_t fn = 1; fn <= 3; fn++) {\n"
                "    capture_req_t req; libcxx_hash_node_t pnodes[MAX_STREAMS];\n"
                "    memset(&req, 0, sizeof(req));\n"
                "    populate_capture_req_focus_meta(&req, fn, 1, 0, &init_meta, 1, pids, pmetas, buckets, 8, pnodes);\n"
                "    if (req.frame_number != fn || req.settings != &init_meta || req.phys_settings.size != 1 || libcxx_find(&req.phys_settings, 4) != &v4) return 40 + (int)fn;\n"
                "  }\n"
                "  /* Non-physical focus attaches settings only on frame 1 or meta_dirty */\n"
                "  capture_req_t r1, r2, r3; libcxx_hash_node_t pnodes[MAX_STREAMS];\n"
                "  memset(&r1, 0, sizeof(r1)); memset(&r2, 0, sizeof(r2)); memset(&r3, 0, sizeof(r3));\n"
                "  populate_capture_req_focus_meta(&r1, 1, 0, 0, &init_meta, 0, NULL, NULL, buckets, 8, pnodes);\n"
                "  populate_capture_req_focus_meta(&r2, 2, 0, 0, &init_meta, 0, NULL, NULL, buckets, 8, pnodes);\n"
                "  populate_capture_req_focus_meta(&r3, 3, 0, 1, &init_meta, 0, NULL, NULL, buckets, 8, pnodes);\n"
                "  if (r1.settings != &init_meta || r2.settings != NULL || r3.settings != &init_meta) return 45;\n"
                "  /* Focus distance parser tests (including exact decimal upper/lower bounds) */\n"
                "  if (parse_focus_distance_arg(\"0.5\") != 0 || !g_focus_has_global || g_focus_global_mode != FOCUS_MODE_MANUAL) return 4;\n"
                "  if (parse_focus_distance_arg(\"15.00000000\") != 0 || g_focus_global_distance != 15.0f) return 46;\n"
                "  if (parse_focus_distance_arg(\"14.9999999\") != 0 || g_focus_global_distance > 15.0f) return 47;\n"
                "  if (parse_focus_distance_arg(\"0.000001\") != 0 || g_focus_global_distance <= 0.0f) return 48;\n"
                "  if (parse_focus_distance_arg(\"AUTO\") != 0 || !g_focus_has_global || g_focus_global_mode != FOCUS_MODE_AUTO) return 5;\n"
                "  if (parse_focus_distance_arg(\"0.4=0.5,0.2=auto\") != 0 || g_focus_has_global || g_num_focus_entries != 2) return 6;\n"
                "  if (g_focus_entries[0].logical_id != 0 || !g_focus_entries[0].is_physical || g_focus_entries[0].physical_id != 4 || g_focus_entries[0].mode != FOCUS_MODE_MANUAL) return 7;\n"
                "  if (g_focus_entries[1].logical_id != 0 || !g_focus_entries[1].is_physical || g_focus_entries[1].physical_id != 2 || g_focus_entries[1].mode != FOCUS_MODE_AUTO) return 8;\n"
                "  if (parse_focus_distance_arg(\"0=0.5,1=auto\") != 0 || g_num_focus_entries != 2 || g_focus_entries[0].is_physical || g_focus_entries[1].logical_id != 1) return 9;\n"
                "  const char *bad[] = {\"\", \",\", \"0.4=\", \"=0.5\", \"0.4=0.5,\", \"0.4=0.5,0.4=0.3\", \"0.2=0.5,0.3=0.5,0.4=0.5\", \"0.4=0.0000001\", \"0.4=0.000000999\", \"15.00000001\", \"0.4=15.00000001\", \"0.4=15.0000001\", \"0.4=15.1\", \"0.4=0.5,0.2\", \"-0.1\"};\n"
                "  for (size_t i = 0; i < sizeof(bad)/sizeof(bad[0]); i++) {\n"
                "    if (parse_focus_distance_arg(bad[i]) == 0) { fprintf(stderr, \"unexpectedly accepted %s\\n\", bad[i]); return 10 + (int)i; }\n"
                "  }\n"
                "  /* Lyric multicam role resolution for mixed Auto + Manual dual-physical streams */\n"
                "  if (strcmp(lyric_rear_cam_name_from_focal(2.35f), \"Ultrawide\") != 0) return 30;\n"
                "  if (strcmp(lyric_rear_cam_name_from_focal(6.81f), \"Wide\") != 0) return 31;\n"
                "  if (strcmp(lyric_rear_cam_name_from_focal(19.0f), \"Tele\") != 0) return 32;\n"
                "  if (lyric_rear_cam_name_from_focal(0.0f) != NULL) return 33;\n"
                "  const multicam_roles_t *roles = NULL;\n"
                "  /* Unknown auto caps must fail (-1) */\n"
                "  if (resolve_mixed_multicam_roles(1, 1, 0, 0, 6.81f, 19.0f, &roles) != -1 || roles != NULL) return 50;\n"
                "  /* Confirmed fixed-focus auto lens (0.3) needs no override (0, NULL) */\n"
                "  if (resolve_mixed_multicam_roles(1, 1, 1, 0, 2.35f, 19.0f, &roles) != 0 || roles != NULL) return 51;\n"
                "  /* Adjustable Wide auto + Tele manual resolves immutable Wide/Tele pair */\n"
                "  if (resolve_mixed_multicam_roles(1, 1, 1, 1, 6.81f, 19.0f, &roles) != 0 || !roles || strcmp(roles->lead, \"Wide\") != 0 || strcmp(roles->follower, \"Tele\") != 0) return 52;\n"
                "  /* Reverse: Tele auto + Wide manual */\n"
                "  if (resolve_mixed_multicam_roles(1, 1, 1, 1, 19.0f, 6.81f, &roles) != 0 || !roles || strcmp(roles->lead, \"Tele\") != 0 || strcmp(roles->follower, \"Wide\") != 0) return 53;\n"
                "  /* Unresolvable or identical focal lengths must fail (-2) */\n"
                "  if (resolve_mixed_multicam_roles(1, 1, 1, 1, 0.0f, 19.0f, &roles) != -2) return 54;\n"
                "  if (resolve_mixed_multicam_roles(1, 1, 1, 1, 6.81f, 6.81f, &roles) != -2) return 55;\n"
                "  (void)g_multicam_roles;\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            rc_comp = subprocess.run([gcc, "-Wall", "-Wextra", str(src_c), "-o", str(bin_c)], capture_output=True, text=True)
            self.assertEqual(rc_comp.returncode, 0, rc_comp.stderr)
            rc_run = subprocess.run([str(bin_c)], capture_output=True, text=True)
            self.assertEqual(rc_run.returncode, 0, rc_run.stderr)

    @unittest.skipIf(os.name != "posix", "SIGTERM lock-release ordering test requires POSIX")
    def test_cmd_list_cameras_holds_isp_lock_until_worker_exits_on_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            isp_lock = root / "host-isp.lock"
            rt = root / "rt"
            rt.mkdir(mode=0o755)
            (rt / cam.RUNTIME_MARKER_FILE).write_text(cam.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            ready_file = root / "worker_ready"
            exited_file = root / "worker_exited"
            slow_worker = root / "slow_worker.sh"
            slow_worker.write_text(
                "#!/bin/sh\n"
                f'trap "sleep 0.4; touch \\"{exited_file}\\"; exit 0" TERM\n'
                f'touch "{ready_file}"\n'
                "while true; do sleep 0.05; done\n",
                encoding="utf-8",
            )
            os.chmod(slow_worker, 0o755)

            runner = root / "run_list.py"
            runner.write_text(
                "import os, pathlib, sys\n"
                "from unittest import mock\n"
                f"sys.path.insert(0, {str(REPO_ROOT / 'tests')!r})\n"
                "import test_camera as tc\n"
                "cam = tc.cam\n"
                f"rt = pathlib.Path({str(rt)!r})\n"
                f"isp = pathlib.Path({str(isp_lock)!r})\n"
                f"args = cam.build_parser().parse_args(['--runtime-dir', str(rt), 'list-cameras'])\n"
                "with mock.patch.object(cam, 'DEFAULT_ISP_LOCK_PATH', isp), \\\n"
                "     mock.patch.object(cam, '_require_root'), \\\n"
                "     mock.patch.object(cam, '_verify_runtime_and_assets', return_value=(rt, rt)), \\\n"
                f"     mock.patch.object(cam, 'build_worker_command', return_value=([{(shutil.which('sh') or '/bin/sh')!r}, {str(slow_worker)!r}], dict(os.environ))):\n"
                "    raise SystemExit(cam.cmd_list_cameras(args))\n",
                encoding="utf-8",
            )

            proc = subprocess.Popen([sys.executable, str(runner)])
            import time as _time
            deadline = _time.monotonic() + 5.0
            while not ready_file.exists() and _time.monotonic() < deadline:
                _time.sleep(0.05)
            self.assertTrue(ready_file.exists(), "slow worker did not start")
            proc.terminate()
            # While slow worker is still cleaning up (0.4s), the ISP lock must remain held!
            _time.sleep(0.1)
            with self.assertRaisesRegex(RuntimeError, "busy"):
                cam._acquire_file_lock_nb(isp_lock, label="isp")
            proc.wait(timeout=5)
            self.assertTrue(exited_file.exists(), "wrapper exited before slow worker finished")
            # Once wrapper returns, lock must be released
            fd = cam._acquire_file_lock_nb(isp_lock, label="isp")
            os.close(fd)

    def test_worker_preflight_warns_on_stderr_for_high_pid_max_and_low_max_map_count(self) -> None:
        bio = cam._load_bionic_helper()
        self.assertIsNotNone(bio)
        assert bio is not None

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ps = root / "proc_sys"
            (ps / "kernel").mkdir(parents=True)
            (ps / "vm").mkdir(parents=True)
            (ps / "kernel" / "pid_max").write_text("4194304\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("65530\n", encoding="utf-8")

            rt = root / "rt"
            lib = root / "lib"
            fake_mali0 = root / "mali0"
            fake_mali0.write_text("", encoding="utf-8")

            # 1. cmd_stream: warns on stderr before execvpe on Mali host, leaves NV12 stdout untouched
            stream_args = cam.build_parser().parse_args(
                ["--runtime-dir", str(rt), "--lib-dir", str(lib), "stream", "--camera", "0.3"]
            )

            @contextlib.contextmanager
            def _stream_patches(*, mali_paths=(fake_mali0,), pid: int = 2345, bionic_override=None):
                with contextlib.ExitStack() as stack:
                    if bionic_override is not None:
                        stack.enter_context(mock.patch.object(cam, "_load_bionic_helper", return_value=bionic_override))
                    else:
                        stack.enter_context(mock.patch.object(bio, "DEFAULT_PROC_SYS_ROOT", ps))
                        if mali_paths is not None:
                            stack.enter_context(mock.patch.object(bio, "DEFAULT_MALI_PATHS", mali_paths))
                        stack.enter_context(mock.patch.object(bio.os, "getpid", return_value=pid))
                    stack.enter_context(mock.patch.object(cam, "_require_root"))
                    stack.enter_context(mock.patch.object(cam, "_acquire_camera_locks", return_value=[]))
                    stack.enter_context(mock.patch.object(cam, "_release_lock_fds"))
                    stack.enter_context(mock.patch.object(cam, "_verify_runtime_and_assets", return_value=(rt, lib)))
                    stack.enter_context(mock.patch.object(cam, "build_worker_command", return_value=(["true"], {})))
                    exec_mock = stack.enter_context(mock.patch.object(cam.os, "execvpe"))
                    yield exec_mock

            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with (
                _stream_patches() as exec_mock,
                contextlib.redirect_stdout(buf_out),
                contextlib.redirect_stderr(buf_err),
            ):
                rc = cam.cmd_stream(stream_args)
            self.assertEqual(rc, 0)
            exec_mock.assert_called_once()
            self.assertEqual(buf_out.getvalue(), "")
            self.assertIn("[camera-ctl] WARNING:", buf_err.getvalue())
            self.assertIn("malitl_%d_%p", buf_err.getvalue())
            self.assertIn("kernel.pid_max = 32768", buf_err.getvalue())
            self.assertIn("vm.max_map_count=65530", buf_err.getvalue())

            # 2. cmd_snapshot: warns non-fatally on stderr and still writes .nv12 frame
            snap_out = root / "snap.nv12"
            snap_args = cam.build_parser().parse_args(
                [
                    "--runtime-dir", str(rt),
                    "--lib-dir", str(lib),
                    "snapshot",
                    "-o", str(snap_out),
                    "--width", "4",
                    "--height", "4",
                ]
            )
            frame_bytes = b"\x80" * (4 * 4 * 3 // 2)
            buf_snap_out = io.StringIO()
            buf_snap_err = io.StringIO()
            with (
                mock.patch.object(bio, "DEFAULT_PROC_SYS_ROOT", ps),
                mock.patch.object(bio, "DEFAULT_MALI_PATHS", (fake_mali0,)),
                mock.patch.object(bio.os, "getpid", return_value=2345),
                mock.patch.object(cam, "_require_root"),
                mock.patch.object(cam, "_camera_hw_lock", side_effect=lambda *_a, **_kw: contextlib.nullcontext()),
                mock.patch.object(cam, "_verify_runtime_and_assets", return_value=(rt, lib)),
                mock.patch.object(cam, "build_worker_command", return_value=(["true"], {})),
                mock.patch.object(
                    cam.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["true"], 0, stdout=frame_bytes, stderr=b""),
                ),
                contextlib.redirect_stdout(buf_snap_out),
                contextlib.redirect_stderr(buf_snap_err),
            ):
                rc_snap = cam.cmd_snapshot(snap_args)
            self.assertEqual(rc_snap, 0)
            self.assertEqual(snap_out.read_bytes(), frame_bytes)
            self.assertIn("[camera-ctl] WARNING:", buf_snap_err.getvalue())
            self.assertIn("kernel.pid_max = 32768", buf_snap_err.getvalue())

            # 2b. Non-Mali host (PowerVR rango / Adreno pdx223): suppresses Mali PID warning, keeps max_map_count warning
            buf_nomali_err = io.StringIO()
            with _stream_patches(mali_paths=(root / "no_mali0",), pid=150000), contextlib.redirect_stderr(buf_nomali_err):
                self.assertEqual(cam.cmd_stream(stream_args), 0)
            self.assertNotIn("malitl_%d_%p", buf_nomali_err.getvalue())
            self.assertIn("vm.max_map_count=65530", buf_nomali_err.getvalue())

            # 3. Safe Android-compatible sysctls + 5-digit PID -> zero warnings on stderr
            (ps / "kernel" / "pid_max").write_text("32768\n", encoding="utf-8")
            (ps / "vm" / "max_map_count").write_text("1048576\n", encoding="utf-8")
            buf_ok_err = io.StringIO()
            with _stream_patches(mali_paths=None), contextlib.redirect_stderr(buf_ok_err):
                rc_ok = cam.cmd_stream(stream_args)
            self.assertEqual(rc_ok, 0)
            self.assertEqual(buf_ok_err.getvalue(), "")

            # 4. Partial-upgrade compatibility: older headless_bionic lacking warn_android_compat_sysctls
            #    or a failing helper load must NOT block camera worker launch.
            with _stream_patches(bionic_override=object()) as exec_legacy:
                self.assertEqual(cam.cmd_stream(stream_args), 0)
            exec_legacy.assert_called_once()

            with mock.patch.object(cam, "_load_bionic_helper", side_effect=ImportError("broken helper")):
                self.assertEqual(cam._warn_android_compat_sysctls(), [])

    def test_worker_tensor_g5_gralloc_and_android17_hal_abi(self) -> None:
        for rel in ("worker.c", "shim_usf.c", "shim_catpipe.c"):
            p = REPO_ROOT / "tools" / "camera" / rel
            self.assertNotIn(b"\r", p.read_bytes(), f"CRLF detected in tools/camera/{rel}")

        worker_src = (REPO_ROOT / "tools" / "camera" / "worker.c").read_text(encoding="utf-8")
        # Both GS101 (Path 1) and Tensor G5 / Android 17 (Path 2) paths must remain intact
        for marker in (
            "/vendor/lib64/hw/android.hardware.graphics.allocator-aidl-impl.so",
            "/vendor/lib64/hw/mapper.pixel.so",
            "_ZN7android17google_camera_hal14CameraProvider6CreateENSt3__110unique_ptrINS0_17CameraProviderHwlENS2_14default_deleteIS4_EEEE",
            "_ZN7android17google_camera_hal14CameraProvider6CreateERKNS0_11EntryPointsE",
            "on_capture_result",
            "on_batch_capture_result",
            "TAG_SCALER_ROTATE_AND_CROP",
            "vendor.gxp.force_disable_tachyon",
            "AServiceManager_registerForServiceNotifications",
            ".globl pixel_alloc_allocate_thunk",
            ".globl pixel_alloc_allocate2_thunk",
            ".globl pixel_alloc_is_supported_thunk",
            ".globl pixel_alloc_get_mapper_suffix_thunk",
            ".globl ep_create_hwl_thunk",
        ):
            self.assertIn(marker, worker_src, f"missing expected symbol/marker {marker!r}")

        abi_start = worker_src.index("/* Tensor G5 (rango) AIMapper / mapper.pixel.so in-process BnAllocator ABI structs */")
        abi_end = worker_src.index("static void *g_alloc_binder = NULL;", abi_start)
        abi_code = worker_src[abi_start:abi_end]

        str_start = worker_src.index("static const char *cpp_string_data(")
        str_end = worker_src.index("static void free_pixel_gralloc_handle(", str_start)
        str_code = worker_src[str_start:str_end]

        desc_start = worker_src.index("static void pixel_desc_from_info(")
        desc_end = worker_src.index("static void pixel_alloc_common(", desc_start)
        desc_code = worker_src[desc_start:desc_end]

        roles_start = worker_src.index("typedef struct {\n    const char *lead;")
        roles_end = worker_src.index("static const char *env_or_default(", roles_start)
        roles_code = worker_src[roles_start:roles_end]

        focal_start = worker_src.index("static const char *lyric_rear_cam_name_from_focal(")
        focal_end = worker_src.index("static const char *facing_str(", focal_start)
        focal_code = worker_src[focal_start:focal_end]

        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("gcc required for Tensor G5 gralloc ABI C test")
        with tempfile.TemporaryDirectory() as td:
            src_c = pathlib.Path(td) / "test_rango_abi.c"
            bin_c = pathlib.Path(td) / "test_rango_abi"
            src_c.write_text(
                "#include <stddef.h>\n"
                "#include <stdint.h>\n"
                "#include <stdio.h>\n"
                "#include <string.h>\n"
                "typedef struct { void *begin; void *end; void *cap; } cpp_vec_t;\n"
                "typedef struct { uint8_t bytes[24]; } cpp_string_t;\n"
                + abi_code
                + "\n"
                + str_code
                + "\n"
                + desc_code
                + "\n"
                + roles_code
                + "\n"
                + focal_code
                + "\nint main(void) {\n"
                "  /* Verify Tensor G5 rango focal lengths map cleanly to Lyric multicam names */\n"
                "  if (strcmp(lyric_rear_cam_name_from_focal(1.54f), \"Ultrawide\") != 0) return 1;\n"
                "  if (strcmp(lyric_rear_cam_name_from_focal(4.53f), \"Wide\") != 0) return 2;\n"
                "  if (strcmp(lyric_rear_cam_name_from_focal(14.20f), \"Tele\") != 0) return 3;\n"
                "  const multicam_roles_t *roles = NULL;\n"
                "  if (resolve_mixed_multicam_roles(1, 1, 1, 1, 1.54f, 14.20f, &roles) != 0 ||\n"
                "      !roles || strcmp(roles->lead, \"Ultrawide\") != 0 || strcmp(roles->follower, \"Tele\") != 0) return 4;\n"
                "  /* Verify pixel_desc_from_info with long libc++ string option and 128-byte unterminated name */\n"
                "  aidl_buf_desc_info_t info;\n"
                "  memset(&info, 0, sizeof(info));\n"
                "  memset(info.name, 'A', sizeof(info.name));\n"
                "  info.width = 1280; info.height = 720; info.layer_count = 1;\n"
                "  info.format = 0x23; info.usage = 0x20003LL; info.reserved_size = 4096;\n"
                "  aidl_ext_opt_t opts[2];\n"
                "  memset(opts, 0, sizeof(opts));\n"
                "  /* Short-string (SSO) non-matching option */\n"
                "  opts[0].name.bytes[0] = (uint8_t)(4U << 1);\n"
                "  memcpy(opts[0].name.bytes + 1, \"test\", 5);\n"
                "  opts[0].value = 99;\n"
                "  /* Long-string (heap) matching pixel.gralloc.compression option */\n"
                "  const char *comp_key = \"pixel.gralloc.compression\";\n"
                "  size_t comp_len = strlen(comp_key);\n"
                "  size_t cap_flag = 32U | 1U;\n"
                "  memcpy(opts[1].name.bytes, &cap_flag, sizeof(cap_flag));\n"
                "  memcpy(opts[1].name.bytes + 8, &comp_len, sizeof(comp_len));\n"
                "  memcpy(opts[1].name.bytes + 16, &comp_key, sizeof(comp_key));\n"
                "  opts[1].value = 7;\n"
                "  info.additional_options.begin = opts;\n"
                "  info.additional_options.end = opts + 2;\n"
                "  info.additional_options.cap = opts + 2;\n"
                "  pixel_gralloc_desc_t desc;\n"
                "  pixel_desc_from_info(&info, &desc);\n"
                "  if (strlen(desc.name) != 127 || desc.name[127] != '\\0') return 5;\n"
                "  if (desc.width != 1280 || desc.height != 720 || desc.layer_count != 1) return 6;\n"
                "  if (desc.format != 0x23 || desc.usage != 0x20003ULL || desc.reserved_size != 4096ULL) return 7;\n"
                "  if (desc.compression != 7) return 8;\n"
                "  (void)g_multicam_roles;\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            rc_comp = subprocess.run([gcc, "-Wall", "-Wextra", str(src_c), "-o", str(bin_c)], capture_output=True, text=True)
            self.assertEqual(rc_comp.returncode, 0, rc_comp.stderr)
            rc_run = subprocess.run([str(bin_c)], capture_output=True, text=True)
            self.assertEqual(rc_run.returncode, 0, rc_run.stderr)

    def test_setup_runtime_falls_back_when_active_system_slot_fails_mount(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o755)
            vendor_apex = root / "com.google.pixel.camera.hal.apex"
            with zipfile.ZipFile(vendor_apex, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("apex_payload.img", b"FAKE_VENDOR_APEX")

            h = make_bionic_slot_fallback_harness(
                bionic_files=cam.BIONIC_FILES,
                syslib_files=cam.SYSTEM_LIB64_FILES,
                apex_only_in_stage=True,
            )
            bio = cam._load_bionic_helper()
            stderr = io.StringIO()
            with (
                mock.patch.object(cam, "_require_root"),
                mock.patch.object(cam, "ensure_binderfs"),
                mock.patch.object(cam, "APEX_MOUNTPOINT_IN_NS", root / "ns_apex"),
                mock.patch.object(cam, "SYSLIB_MOUNTPOINT_IN_NS", root / "ns_syslib"),
                mock.patch.object(cam, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(cam, "verify_apex_loop_mount", return_value=(True, "ok")),
                mock.patch.object(cam, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio, "get_exact_mountinfo_entries", return_value=[{"mount_id": 42}]),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=h["fake_vendor"]),
                mock.patch.object(bio, "_mount_ro", side_effect=h["fake_mount"]),
                mock.patch.object(bio, "mount_ro", side_effect=h["fake_mount"]),
                mock.patch.object(bio.subprocess, "run", side_effect=h["fake_run"]),
                contextlib.redirect_stderr(stderr),
            ):
                cam.setup_runtime(rt, vendor_apex=vendor_apex, force=True)

            self.assertEqual(h["tables"], ["0 2000 linear 259:10 4096\n", "0 1000 linear 259:10 2048\n"])
            dm_cmds = [c for c in h["cmds"] if c[0] == "dmsetup"]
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
            rt2 = root / "rt2"
            rt2.mkdir(mode=0o755)
            h["reset_slots"]()
            with (
                mock.patch.object(cam, "_require_root"),
                mock.patch.object(cam, "ensure_binderfs"),
                mock.patch.object(cam, "APEX_MOUNTPOINT_IN_NS", root / "ns_apex2"),
                mock.patch.object(cam, "SYSLIB_MOUNTPOINT_IN_NS", root / "ns_syslib2"),
                mock.patch.object(cam, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(cam, "verify_apex_loop_mount", return_value=(True, "ok")),
                mock.patch.object(cam, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=h["fake_vendor"]),
                mock.patch.object(
                    bio,
                    "_mount_ro",
                    side_effect=lambda _s, _t, *, loop=False, **_kw: (
                        (_ for _ in ()).throw(RuntimeError("bad geometry")) if not loop else None
                    ),
                ),
                mock.patch.object(bio, "mount_ro"),
                mock.patch.object(bio.subprocess, "run", side_effect=h["fail_rm_run"]),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed to remove DM"):
                    cam.setup_runtime(rt2, vendor_apex=vendor_apex, force=True)
            self.assertEqual(sum(1 for c in h["fail_cmds"] if c[:2] == ["dmsetup", "create"]), 1)

    def test_setup_runtime_skips_fchmod_on_already_ro_mounted_apex(self) -> None:
        bio = cam._load_bionic_helper()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o755)
            os.chmod(rt, 0o755)
            apex_dir = rt / "apex"
            apex_dir.mkdir(mode=0o755)
            os.chmod(apex_dir, 0o755)
            apex_ino = apex_dir.stat().st_ino

            vendor_apex = root / "com.google.pixel.camera.hal.apex"
            with zipfile.ZipFile(vendor_apex, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("apex_payload.img", b"FAKE_VENDOR_APEX")

            apex_mounted = True
            umount_calls: list[pathlib.Path] = []
            mount_calls: list[pathlib.Path] = []
            fchmod_while_mounted: list[bool] = []
            real_fchmod = os.fchmod

            def fake_fchmod(fd: int, mode: int) -> None:
                if os.fstat(fd).st_ino == apex_ino:
                    fchmod_while_mounted.append(apex_mounted)
                    if apex_mounted:
                        raise OSError(errno.EROFS, "Read-only file system")
                real_fchmod(fd, mode)

            def fake_is_mounted(p: pathlib.Path, **_kw: object) -> bool:
                return apex_mounted and os.path.abspath(str(p)) == os.path.abspath(str(apex_dir))

            def fake_umount(p: pathlib.Path) -> str | None:
                nonlocal apex_mounted
                umount_calls.append(p)
                if os.path.abspath(str(p)) == os.path.abspath(str(apex_dir)):
                    apex_mounted = False
                return None

            def fake_mount_ro(_src: pathlib.Path, dst: pathlib.Path, **_kw: object) -> None:
                nonlocal apex_mounted
                mount_calls.append(dst)
                if os.path.abspath(str(dst)) == os.path.abspath(str(apex_dir)):
                    apex_mounted = True

            with (
                mock.patch.object(cam, "_require_root"),
                mock.patch.object(cam, "ensure_binderfs"),
                mock.patch.object(cam, "APEX_MOUNTPOINT_IN_NS", root / "ns_apex"),
                mock.patch.object(cam, "SYSLIB_MOUNTPOINT_IN_NS", root / "ns_syslib"),
                mock.patch.object(cam, "is_runtime_ready", return_value=False),
                mock.patch.object(cam, "is_mountpoint_active", side_effect=fake_is_mounted),
                mock.patch.object(cam, "verify_apex_loop_mount", return_value=(True, "ok")),
                mock.patch.object(cam, "_umount_checked", side_effect=fake_umount),
                mock.patch.object(cam, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "mount_ro", side_effect=fake_mount_ro),
                mock.patch.object(bio, "setup_runtime", return_value={"status": "ok"}),
                mock.patch.object(bio.os, "fchmod", side_effect=fake_fchmod),
            ):
                # 1. force=False with already RO-mounted apex_dir must not call fchmod (EROFS) or remount
                cam.setup_runtime(rt, vendor_apex=vendor_apex, force=False)
                self.assertEqual(umount_calls, [])
                self.assertEqual(mount_calls, [])
                self.assertEqual(fchmod_while_mounted, [])
                self.assertTrue(apex_mounted)

                # 2. force=True must unmount first, then call ensure_trusted_dir/fchmod, then remount
                cam.setup_runtime(rt, vendor_apex=vendor_apex, force=True)
                self.assertEqual(umount_calls, [apex_dir])
                self.assertEqual(mount_calls, [apex_dir])
                self.assertEqual(fchmod_while_mounted, [False])
                self.assertTrue(apex_mounted)


if __name__ == "__main__":
    unittest.main()
