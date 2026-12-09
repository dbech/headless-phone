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
            missing_apex_dir = root / "missing_camera_apex"
            missing_vendor_apex = root / "missing_vendor.apex"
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
                mock.patch.object(tof, "DEFAULT_CAMERA_APEX_DIR", missing_apex_dir),
                mock.patch.object(tof, "DEFAULT_VENDOR_CAMERA_APEX", missing_vendor_apex),
            ):
                self.assertEqual(tof.detect_tof_backend(), "lwis-tof")

                # When on-device camera HAL APEX is absent, lwis-tof reports firmware_available=False & ready=False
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
                        self.assertFalse(data["firmware_available"])
                        self.assertFalse(data["direct_ranging_supported"])
                        self.assertFalse(data["ready"])
                        self.assertIn("Dublin camera HAL", data["explanation"])
                        self.assertIn("tof-tarasque", data["explanation"])

                # Human-readable status output without APEX
                human_buf = io.StringIO()
                with contextlib.redirect_stdout(human_buf):
                    rc_human = tof.main(["status"])
                self.assertEqual(rc_human, 0)
                human_txt = human_buf.getvalue()
                self.assertIn("lwis-tof", human_txt)
                self.assertIn("tof-tarasque", human_txt)
                self.assertIn(str(tarasque), human_txt)
                self.assertIn("loaded", human_txt)
                self.assertIn("unavailable", human_txt)

                # When RO camera HAL APEX is available, lwis-tof reports ready=True & direct_ranging_supported=True
                mounted_lib = missing_apex_dir / "lib64" / "liblyric_hwl.so"
                mounted_lib.parent.mkdir(parents=True)
                mounted_lib.write_bytes(b"\x7fELF")
                ready_buf = io.StringIO()
                with (
                    mock.patch.object(tof, "verify_ro_apex_mount", return_value=(True, "ok")),
                    contextlib.redirect_stdout(ready_buf),
                ):
                    rc_ready = tof.main(["--json", "status"])
                self.assertEqual(rc_ready, 0)
                ready_data = json.loads(ready_buf.getvalue())
                self.assertTrue(ready_data["firmware_available"])
                self.assertEqual(ready_data["firmware_source"], "mounted_apex")
                self.assertTrue(ready_data["direct_ranging_supported"])
                self.assertTrue(ready_data["ready"])

                human_ready = io.StringIO()
                with (
                    mock.patch.object(tof, "verify_ro_apex_mount", return_value=(True, "ok")),
                    contextlib.redirect_stdout(human_ready),
                ):
                    rc_hr = tof.main(["status"])
                self.assertEqual(rc_hr, 0)
                self.assertIn("READY (direct LWIS SPI ranging)", human_ready.getvalue())
                self.assertIn("supported (8x8 / 4x4 multi-zone)", human_ready.getvalue())
                mounted_lib.unlink()

                # Reflect /sys/module/lwis absence cleanly
                fake_lwis_sysfs.rmdir()
                out_unloaded = io.StringIO()
                with contextlib.redirect_stdout(out_unloaded):
                    rc_unloaded = tof.main(["--json", "status"])
                self.assertEqual(rc_unloaded, 0)
                self.assertFalse(json.loads(out_unloaded.getvalue())["lwis_loaded"])

                # Without APEX firmware, read/stream and bind fail cleanly and NEVER touch modprobe or /dev/lwis-tof
                for cmd in (["read"], ["read", "--samples", "1"], ["stream", "--count", "1"], ["bind"]):
                    with self.subTest(cmd=cmd):
                        err_buf = io.StringIO()
                        with (
                            mock.patch.object(tof.subprocess, "run") as run_mock,
                            mock.patch.object(tof.os, "open", wraps=os.open) as open_mock,
                            contextlib.redirect_stderr(err_buf),
                        ):
                            rc_cmd = tof.main(cmd)
                        self.assertNotEqual(rc_cmd, 0)
                        run_mock.assert_not_called()
                        dev_opens = [
                            c.args[0]
                            for c in open_mock.call_args_list
                            if c.args and ("lwis-tof" in str(c.args[0]) or str(c.args[0]).endswith(".lock"))
                        ]
                        self.assertEqual(dev_opens, [])
                        self.assertTrue(err_buf.getvalue().strip())

    def test_stmvl53l1_backward_compatibility_and_backend_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_dev = root / "dev"
            fake_dev_input = fake_dev / "input"
            fake_input_sysfs = root / "sys_input"
            fake_i2c_devices = root / "i2c_devices"
            fake_i2c_driver = root / "i2c_drivers" / "stmvl53l1"
            fake_lwis_sysfs = root / "sys_module_lwis"
            missing_apex_dir = root / "missing_apex_dir"
            missing_vendor_apex = root / "missing_vendor.apex"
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
                mock.patch.object(tof, "DEFAULT_CAMERA_APEX_DIR", missing_apex_dir),
                mock.patch.object(tof, "DEFAULT_VENDOR_CAMERA_APEX", missing_vendor_apex),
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

                # Forced --backend lwis-tof override fails cleanly when no /dev/lwis-tof-* exists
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
                self.assertIn("LWIS ToF", err_buf.getvalue())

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

    @staticmethod
    def _build_synthetic_akupara_elf() -> tuple[bytes, int]:
        """Build a tiny synthetic binary with valid Akupara header & DCI preset geometry (zero real blobs)."""
        expected_crc = 0x12345678
        chunk0_sz = 0x4100  # 16640 bytes across page 9
        patch_b_off = 0xA0 + chunk0_sz
        patch_a_off = patch_b_off + 4
        total_sz = patch_a_off + 4
        hdr = [0] * 40
        hdr[0], hdr[1] = 6, 12
        hdr[5] = 0xA0
        hdr[6] = total_sz
        hdr[7] = expected_crc
        hdr[8], hdr[9], hdr[10], hdr[11] = 0xA0, chunk0_sz, 9, 0
        hdr[24], hdr[25], hdr[26], hdr[27] = patch_a_off, 4, 3, 0x1034
        hdr[28], hdr[29], hdr[30], hdr[31] = patch_b_off, 4, 3, 0x1038
        fw_blob = struct.pack("<40I", *hdr) + (b"\xAA" * chunk0_sz) + b"\x11\x22\x33\x44" + b"\x55\x66\x77\x88"

        def _make_preset(grid_code: int, step: int, tpz: int) -> bytes:
            out = bytearray()
            # 0x5400 (4B fw version)
            out += struct.pack("<IHH", 0x54000040, 11, 5)
            # 0x540C (20B config)
            cfg = bytearray(20)
            cfg[0] = grid_code
            out += struct.pack("<I", 0x540C0140) + bytes(cfg)
            # 0xCA2C (16B geometry)
            ca2c = bytearray(16)
            ca2c[9] = step
            out += struct.pack("<I", 0xCA2C0100) + bytes(ca2c)
            # 0xE200 (4B targets/zone)
            out += struct.pack("<IBBBB", 0xE2000040, 2, 1, tpz, 0)
            # 0x549C (80B output list)
            out += struct.pack("<I", 0x549C0144) + (b"\x00" * 80)
            return bytes(out)

        p_8x8_1t = _make_preset(0x3E, 1, 1)
        p_4x4_1t = _make_preset(0x2E, 4, 1)
        synthetic_elf = b"\x7fELF" + (b"\x00" * 60) + fw_blob + (b"\x00" * 16) + p_8x8_1t + p_4x4_1t + (b"\x00" * 16)
        return synthetic_elf, expected_crc

    @staticmethod
    def _build_synthetic_dci_frame(
        *,
        grid_dim: int = 8,
        center_mm: float = 1580.0,
        near_mm: float | None = 600.0,
        stream_count: int = 1,
        temp_c: int = 34,
        status_code: int = 5,
    ) -> bytes:
        """Build a synthetic swapped DCI result payload matching VL53L8CH/Akupara framing."""
        zone_count = grid_dim * grid_dim
        total_slots = zone_count + 4
        dists_q2 = [int(round(center_mm * 4.0))] * total_slots
        if near_mm is not None:
            dists_q2[0] = int(round(near_mm * 4.0))
        sigmas_q7 = [int(round(2.5 * 128.0))] * total_slots
        signals_q11 = [int(round(60.0 * 2048.0))] * total_slots
        ambients_q11 = [int(round(1.0 * 2048.0))] * total_slots
        spads_q8 = [int(round(20.0 * 256.0))] * total_slots
        nb_tgts = [1] * total_slots
        statuses = [status_code] * total_slots

        def _blk(abs_idx: int, btype: int, payload: bytes) -> bytes:
            rel_idx = abs_idx - tof.AKUPARA_DCI_RESULT_BASE_IDX
            bcnt = (len(payload) // btype) if (1 <= btype <= 0xC) else len(payload)
            hdr = (rel_idx << 16) | (bcnt << 4) | btype
            pad = (-len(payload)) & 3
            return struct.pack("<I", hdr) + payload + (b"\x00" * pad)

        meta_common = bytearray(12)
        meta_common[7] = stream_count & 0xFF
        meta_common[8] = temp_c & 0xFF
        meta_layout = struct.pack("<HBBBBBB", 0x0FCE, zone_count, 1, 4, 0xFB, 0, 0)

        dci_body = bytearray()
        dci_body += _blk(tof.AKUPARA_BLK_META_COMMON, 0, bytes(meta_common))
        dci_body += _blk(tof.AKUPARA_BLK_META_LAYOUT, 0, meta_layout)
        dci_body += _blk(tof.AKUPARA_BLK_AMBIENT_PER_SPAD, 4, struct.pack(f"<{total_slots}I", *ambients_q11))
        dci_body += _blk(tof.AKUPARA_BLK_EFFECTIVE_SPADS, 2, struct.pack(f"<{total_slots}H", *spads_q8))
        dci_body += _blk(tof.AKUPARA_BLK_NB_TARGETS, 1, bytes(nb_tgts))
        dci_body += _blk(tof.AKUPARA_BLK_SIGNAL_PER_SPAD, 4, struct.pack(f"<{total_slots}I", *signals_q11))
        dci_body += _blk(tof.AKUPARA_BLK_RANGE_SIGMA_MM, 2, struct.pack(f"<{total_slots}H", *sigmas_q7))
        dci_body += _blk(tof.AKUPARA_BLK_DISTANCE_MM, 2, struct.pack(f"<{total_slots}h", *dists_q2))
        dci_body += _blk(tof.AKUPARA_BLK_TARGET_STATUS, 1, bytes(statuses))
        dci_body += struct.pack("<I", tof.AKUPARA_DCI_FOOTER_HDR)

        # Layout: 4B SPI dummy + 4B status + 32B header + (4B hdr_guard + dci_body) + 4B ftr_guard + 4B pad
        # So hdr_sz=40, off=36, body_sz=4+len(dci_body), total_len=hdr_sz+body_sz+8 = 48+body_sz
        hdr_guard = stream_count & 0xFFFF
        ftr_guard = (~hdr_guard) & 0xFFFF
        body = bytearray()
        body += bytes([0x11, 0x00, 0x00, stream_count & 0xFF])
        body += b"\x00" * 32  # hdr_sz = 40 => off = 36
        body += struct.pack("<HH", hdr_guard, 0)
        body += dci_body
        body += struct.pack("<HH", ftr_guard, 0)
        body += b"\x00" * 4
        raw_unswapped = b"\x00\x00\x00\x00" + bytes(body)
        return tof._swap32(raw_unswapped)

    def test_lwis_tof_firmware_and_preset_extraction_and_apex_span(self) -> None:
        import zipfile

        synthetic_elf, expected_crc = self._build_synthetic_akupara_elf()
        fw = tof.extract_akupara_firmware(synthetic_elf)
        self.assertEqual(fw["version"], "6.12")
        self.assertEqual(fw["expected_crc"], expected_crc)
        self.assertEqual(fw["chunk0"][2], 9)
        self.assertEqual(fw["patch_a"][3], 0x1034)
        self.assertEqual(fw["patch_b"][3], 0x1038)

        presets = tof.extract_akupara_presets(synthetic_elf)
        self.assertIn(("8x8", 1), presets)
        self.assertIn(("4x4", 1), presets)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Prepare uncompressed ZIP_STORED .apex payload & mock loop sysfs provenance
            apex_file = root / "camera.apex"
            payload_bytes = b"EXT4_SYNTHETIC_PAYLOAD" * 16
            with zipfile.ZipFile(apex_file, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("apex_payload.img", payload_bytes)
            off, sz = tof.find_apex_payload_span(apex_file)
            self.assertEqual(sz, len(payload_bytes))
            with apex_file.open("rb") as f:
                f.seek(off)
                self.assertEqual(f.read(sz), payload_bytes)

            sys_block = root / "sys_block"
            loop0_meta = sys_block / "loop0" / "loop"
            loop0_meta.mkdir(parents=True)
            (loop0_meta / "backing_file").write_text(f"{apex_file}\n", encoding="utf-8")
            (loop0_meta / "offset").write_text(f"{off}\n", encoding="utf-8")
            (loop0_meta / "sizelimit").write_text(f"{sz}\n", encoding="utf-8")

            # 1. Mounted RO APEX fast path (must verify RO loop mount + backing_file + span)
            apex_dir = root / "apex"
            lib_path = apex_dir / "lib64" / "liblyric_hwl.so"
            lib_path.parent.mkdir(parents=True)
            lib_path.write_bytes(synthetic_elf)
            fake_mounts = root / "proc_mounts"
            fake_mounts.write_text(f"/dev/loop0 {apex_dir} ext4 ro,nosuid,nodev,noexec 0 0\n", encoding="utf-8")
            bundle = tof.load_tarasque_firmware_bundle(
                grid="4x4",
                camera_apex_dir=apex_dir,
                vendor_apex=apex_file,
                proc_mounts=fake_mounts,
                sys_block_dir=sys_block,
            )
            self.assertEqual(bundle["source_kind"], "mounted_apex")
            self.assertEqual(bundle["preset_grid"], "4x4")
            self.assertEqual(bundle["firmware"]["expected_crc"], expected_crc)

            # 1b. Absent vendor_apex or writable (rw) mount must NOT pass RO provenance verification
            ok_absent, _ = tof.verify_ro_apex_mount(
                apex_dir, vendor_apex=root / "absent.apex", proc_mounts=fake_mounts, sys_block_dir=sys_block
            )
            self.assertFalse(ok_absent)
            rw_mounts = root / "proc_mounts_rw"
            rw_mounts.write_text(f"/dev/loop0 {apex_dir} ext4 rw,relatime 0 0\n", encoding="utf-8")
            ok_rw, _ = tof.verify_ro_apex_mount(
                apex_dir, vendor_apex=apex_file, proc_mounts=rw_mounts, sys_block_dir=sys_block
            )
            self.assertFalse(ok_rw)

            # 1c. Symlinked intermediate `lib64` directory under APEX root must be rejected
            if os.name == "posix":
                outside_dir = root / "outside_lib64"
                outside_dir.mkdir()
                (outside_dir / "liblyric_hwl.so").write_bytes(synthetic_elf)
                sym_apex = root / "sym_apex"
                sym_apex.mkdir()
                (sym_apex / "lib64").symlink_to(outside_dir)
                self.assertFalse(tof._has_regular_file_under_root(sym_apex, tof.APEX_LYRIC_RELPATH))
                with self.assertRaises(OSError):
                    tof._read_regular_file_under_root(sym_apex, tof.APEX_LYRIC_RELPATH)
                # 1d. FIFO at leaf must be rejected immediately via O_NONBLOCK + fstat(S_ISREG) without hanging
                fifo_apex = root / "fifo_apex"
                (fifo_apex / "lib64").mkdir(parents=True)
                os.mkfifo(fifo_apex / "lib64" / "liblyric_hwl.so")
                self.assertFalse(tof._has_regular_file_under_root(fifo_apex, tof.APEX_LYRIC_RELPATH))
                with self.assertRaises(PermissionError):
                    tof._read_regular_file_under_root(fifo_apex, tof.APEX_LYRIC_RELPATH)

            # 2. Fallback RO loop mount: verifies mount provenance before reading ELF and cleans up
            run_dir = root / "run_tof"
            mount_calls: list[list[str]] = []
            tmp_mounts = root / "proc_mounts_tmp"
            tmp_mounts.write_text("", encoding="utf-8")

            def fake_run(cmd: list[str], **kwargs):
                mount_calls.append(cmd)
                if cmd[0] == "mount":
                    target = pathlib.Path(cmd[-1])
                    dst = target / "lib64" / "liblyric_hwl.so"
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(synthetic_elf)
                    tmp_mounts.write_text(f"/dev/loop0 {target} ext4 ro,nosuid,nodev,noexec 0 0\n", encoding="utf-8")
                elif cmd[0] == "umount":
                    target = pathlib.Path(cmd[-1])
                    dst = target / "lib64" / "liblyric_hwl.so"
                    if dst.exists():
                        dst.unlink()
                    if dst.parent.exists():
                        dst.parent.rmdir()
                    tmp_mounts.write_text("", encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(tof.os, "geteuid", return_value=0, create=True),
                mock.patch.object(tof.subprocess, "run", side_effect=fake_run),
            ):
                fb = tof.load_tarasque_firmware_bundle(
                    grid="8x8",
                    camera_apex_dir=root / "nonexistent",
                    vendor_apex=apex_file,
                    run_dir=run_dir,
                    proc_mounts=tmp_mounts,
                    sys_block_dir=sys_block,
                )
            self.assertEqual(fb["source_kind"], "vendor_apex")
            self.assertEqual(fb["preset_grid"], "8x8")
            self.assertEqual([c[0] for c in mount_calls], ["mount", "umount"])
            self.assertIn("ro,nosuid,nodev,noexec,loop", mount_calls[0][2])
            # Temporary mount dir must be cleaned up after umount
            self.assertEqual([p.name for p in run_dir.iterdir() if p.is_dir()], [])

            # 3. Failed umount must raise loudly and leave the mountpoint unremoved
            def fake_run_umount_fail(cmd: list[str], **kwargs):
                if cmd[0] == "mount":
                    target = pathlib.Path(cmd[-1])
                    dst = target / "lib64" / "liblyric_hwl.so"
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(synthetic_elf)
                    tmp_mounts.write_text(f"/dev/loop0 {target} ext4 ro,nosuid,nodev,noexec 0 0\n", encoding="utf-8")
                    return mock.Mock(returncode=0, stdout="", stderr="")
                return mock.Mock(returncode=32, stdout="", stderr="target is busy")

            with (
                mock.patch.object(tof.os, "geteuid", return_value=0, create=True),
                mock.patch.object(tof.subprocess, "run", side_effect=fake_run_umount_fail),
                mock.patch.object(tof.time, "sleep"),
            ):
                with self.assertRaisesRegex(RuntimeError, "umount .* failed"):
                    tof.load_tarasque_firmware_bundle(
                        grid="8x8",
                        camera_apex_dir=root / "nonexistent",
                        vendor_apex=apex_file,
                        run_dir=run_dir,
                        proc_mounts=tmp_mounts,
                        sys_block_dir=sys_block,
                    )

            # 4. SPI span & alignment bounds guards reject invalid addresses before ioctl
            with self.assertRaises(ValueError):
                tof._validate_spi_span(-4, 8)
            with self.assertRaises(ValueError):
                tof._validate_spi_span(0xFFF0, 32)
            with self.assertRaises(ValueError):
                tof._validate_spi_span(0x1002, 4, word_aligned=True)

            # 5. probe_lwis_tof fails closed on lock open error without issuing DEVICE_ENABLE
            tarasque = root / "lwis-tof-tarasque"
            tarasque.write_bytes(b"")
            seen_cmds: list[int] = []

            def fake_ioctl_lock_err(_fd: int, _req: int, buf: bytearray, _mut: bool = True) -> int:
                cid = struct.unpack_from("<I", buf, 0)[0]
                seen_cmds.append(cid)
                if cid == tof.LWIS_CMD_ID_GET_DEVICE_INFO:
                    struct.pack_into("<ii", buf, 16, 27, tof.LWIS_DEVICE_TYPE_SPI)
                    buf[24:36] = b"tof-tarasque"
                return 0

            def fake_open_lock_err(path: str, flags: int, mode: int = 0o600) -> int:
                if path.endswith(".lock"):
                    raise PermissionError("simulated lock open failure")
                return 101

            with (
                mock.patch.object(tof.os, "open", side_effect=fake_open_lock_err),
                mock.patch.object(tof.os, "close"),
                mock.patch.object(tof.fcntl, "ioctl", side_effect=fake_ioctl_lock_err),
            ):
                err_res = tof.probe_lwis_tof(tarasque, probe_spi=True, lock_path=root / "isp.lock")
            self.assertFalse(err_res["spi_probed"])
            self.assertIn("lock", err_res["error"] or "")
            self.assertEqual(seen_cmds, [tof.LWIS_CMD_ID_GET_DEVICE_INFO])

    def test_lwis_tof_decode_akupara_frame(self) -> None:
        raw = self._build_synthetic_dci_frame(grid_dim=8, center_mm=1585.5, near_mm=595.0, stream_count=7, temp_c=33)
        unswapped = tof._swap32(raw)[4:]
        off = 36
        end = len(unswapped) - 4
        pos = off + 4
        blocks: dict[int, bytes] = {}
        while pos + 4 <= end:
            bh = struct.unpack_from("<I", unswapped, pos)[0]
            bt, bi, bc = bh & 0xF, (bh >> 16) & 0xFFFF, (bh >> 4) & 0xFFF
            if bt == 0xF or bh == 0:
                break
            bsz = bc * bt if (1 <= bt <= 0xC) else bc
            blocks[bi + tof.AKUPARA_DCI_RESULT_BASE_IDX] = unswapped[pos + 4 : pos + 4 + bsz]
            pos += 4 + ((bsz + 3) & ~3)

        frame = tof.decode_akupara_frame(blocks, stream_count=7, timestamp_ns=1700000000_123456789)
        self.assertEqual(frame["backend"], "lwis-tof")
        self.assertEqual(frame["grid"], "8x8")
        self.assertEqual(frame["zone_count"], 64)
        self.assertEqual(frame["valid_zones"], 64)
        self.assertEqual(frame["stream_count"], 7)
        self.assertEqual(frame["silicon_temp_c"], 33)
        self.assertEqual(frame["status"], "valid")
        self.assertAlmostEqual(frame["distance_mm"], 1585.5, places=1)
        self.assertEqual(frame["num_objects"], 2)
        self.assertAlmostEqual(frame["objects"][0]["distance_mm"], 1585.5, places=1)
        self.assertAlmostEqual(frame["objects"][0]["sigma_mm"], 2.5, places=2)
        self.assertAlmostEqual(frame["objects"][1]["distance_mm"], 595.0, places=1)
        self.assertEqual(len(frame["zones"]), 64)

        empty = tof.decode_akupara_frame({}, stream_count=0)
        self.assertIsNone(empty["distance_mm"])
        self.assertEqual(empty["status"], "no_target")
        self.assertEqual(empty["objects"], [])

    def test_lwis_tof_session_ranging_cli_and_cleanup(self) -> None:
        synthetic_elf, expected_crc = self._build_synthetic_akupara_elf()
        frame_bytes_1 = self._build_synthetic_dci_frame(grid_dim=8, center_mm=1580.0, near_mm=600.0, stream_count=1)
        frame_bytes_2 = self._build_synthetic_dci_frame(grid_dim=8, center_mm=1584.5, near_mm=602.0, stream_count=2)
        body_sz = len(frame_bytes_1) - 48  # total_len = hdr_sz(40) + body_sz + 8

        state: dict[str, object] = {
            "page": 2,
            "cmds": [],
            "tx_id": 0,
            "last_dci_cmd": 0,
            "dci_cmds": [],
            "frame_idx": 0,
            "fail_on_read": False,
        }
        frames_queue = [frame_bytes_1, frame_bytes_2]

        def fake_ioctl(fd: int, req: int, buf: bytearray, mutate: bool = True) -> int:
            cmd_id, _rc, _next = struct.unpack_from("<IiQ", buf, 0)
            state["cmds"].append(cmd_id)
            if cmd_id != tof.LWIS_CMD_ID_REG_IO:
                return 0
            num_ops, ptr = struct.unpack_from("<IQ", buf, 16)
            raw = (tof.ctypes.c_ubyte * (num_ops * tof.LWIS_IO_ENTRY_SIZE)).from_address(ptr)
            arr = bytearray(raw)
            for idx in range(num_ops):
                op_type, _bid, offset = struct.unpack_from("<iiQ", arr, idx * tof.LWIS_IO_ENTRY_SIZE)
                if op_type == tof.LWIS_IO_ENTRY_WRITE:
                    val = struct.unpack_from("<Q", arr, idx * tof.LWIS_IO_ENTRY_SIZE + 16)[0] & 0xFF
                    if offset == tof.ST_TOF_REG_PAGE_SELECT:
                        state["page"] = val
                elif op_type == tof.LWIS_IO_ENTRY_READ:
                    val = 0
                    pg = state["page"]
                    if pg == 0 and offset == 0x0000:
                        val = 0xF0
                    elif pg == 0 and offset == 0x0001:
                        val = 0x0C
                    elif pg == 0 and offset == 0x0006:
                        val = 0x01
                    elif pg == 0 and offset == 0x0007:
                        val = 0x20
                    elif pg == 1 and offset == 0x0021:
                        val = 0x04
                    struct.pack_into("<Q", arr, idx * tof.LWIS_IO_ENTRY_SIZE + 16, val)
                elif op_type == tof.LWIS_IO_ENTRY_WRITE_BATCH:
                    sz, bptr = struct.unpack_from("<QQ", arr, idx * tof.LWIS_IO_ENTRY_SIZE + 16)
                    wbytes = bytes((tof.ctypes.c_ubyte * sz).from_address(bptr))
                    if state["page"] == 2 and offset + sz == 0x2FF8:
                        unsw = tof._swap32(wbytes)
                        trailer = struct.unpack_from("<I", unsw, len(unsw) - 4)[0]
                        state["last_dci_cmd"] = (trailer >> 16) & 0xFF
                        state["tx_id"] = (trailer >> 24) & 0xFF
                        state["dci_cmds"].append(state["last_dci_cmd"])
                elif op_type == tof.LWIS_IO_ENTRY_READ_BATCH:
                    sz, bptr = struct.unpack_from("<QQ", arr, idx * tof.LWIS_IO_ENTRY_SIZE + 16)
                    dst = (tof.ctypes.c_ubyte * sz).from_address(bptr)
                    out = bytearray(sz)
                    if state["page"] == 2 and offset == 0x2FFC and sz == 4:
                        out[:] = tof._swap32(struct.pack("<I", expected_crc))
                    elif state["page"] == 2 and offset == 0x2FF4 and sz == 8:
                        tx = int(state["tx_id"])
                        lcmd = int(state["last_dci_cmd"])
                        rsz = 12 if lcmd == 2 else (20 if lcmd == 3 else 4)
                        rh = (tx << 24) | (0x03 << 16) | rsz
                        out[:] = tof._swap32(struct.pack("<II", 0, rh))
                    elif state["page"] == 2 and offset < 0x2FF4 and offset > 0x2000:
                        lcmd = int(state["last_dci_cmd"])
                        if lcmd == 2:
                            payload = struct.pack("<IIHHI", 0, tof.AKUPARA_DCI_FW_VERSION_HDR, 11, 5, tof.AKUPARA_DCI_FOOTER_HDR)
                        else:
                            w21 = 36
                            w22 = w21 + 4 + body_sz
                            payload = struct.pack(
                                "<IIHHHHHHI", 0, 0x544400C0, 0, 0, 0, w21, w22, 0x0004, tof.AKUPARA_DCI_FOOTER_HDR
                            )
                        out[:] = tof._swap32(payload[:sz])
                    elif state["page"] == 2 and offset == 0x0000:
                        if state["fail_on_read"]:
                            raise OSError("simulated SPI read error")
                        fidx = min(int(state["frame_idx"]), len(frames_queue) - 1)
                        state["frame_idx"] = fidx + 1
                        out[:] = frames_queue[fidx][:sz]
                    for i, b in enumerate(out):
                        dst[i] = b
            for i, b in enumerate(arr):
                raw[i] = b
            return 0

        closed_fds: list[int] = []
        flock_ops: list[int] = []
        real_open = os.open
        real_close = os.close

        def fake_open(path: str, flags: int, mode: int = 0o600, **kwargs) -> int:
            if "dir_fd" in kwargs:
                return real_open(path, flags, mode, **kwargs)
            if "lwis-tof" in str(path):
                return 201
            if str(path).endswith(".lock"):
                return 202
            return real_open(path, flags, mode)

        def fake_close(fd: int) -> None:
            if fd in (201, 202):
                closed_fds.append(fd)
            else:
                real_close(fd)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_dev = root / "dev"
            fake_lwis = root / "sys_module_lwis"
            apex_dir = root / "apex"
            lib_path = apex_dir / "lib64" / "liblyric_hwl.so"
            for d in (fake_dev, fake_lwis, lib_path.parent):
                d.mkdir(parents=True)
            tarasque = fake_dev / "lwis-tof-tarasque"
            tarasque.write_text("", encoding="utf-8")
            lib_path.write_bytes(synthetic_elf)
            lock_path = root / "isp.lock"

            with (
                mock.patch.object(tof, "DEFAULT_DEV_DIR", fake_dev),
                mock.patch.object(tof, "DEFAULT_LWIS_SYSFS", fake_lwis),
                mock.patch.object(tof, "DEFAULT_RANGING_DEV", fake_dev / "missing_ranging"),
                mock.patch.object(tof, "DEFAULT_I2C_DRIVER_DIR", root / "missing_drv"),
                mock.patch.object(tof, "DEFAULT_I2C_DEVICES_DIR", root / "missing_i2c"),
                mock.patch.object(tof, "DEFAULT_INPUT_SYSFS", root / "missing_input"),
                mock.patch.object(tof, "DEFAULT_CAMERA_APEX_DIR", apex_dir),
                mock.patch.object(tof, "verify_ro_apex_mount", return_value=(True, "ok")),
                mock.patch.object(tof, "DEFAULT_CAMERA_ISP_LOCK", lock_path),
                mock.patch.object(tof.os, "open", side_effect=fake_open),
                mock.patch.object(tof.os, "close", side_effect=fake_close),
                mock.patch.object(tof.fcntl, "ioctl", side_effect=fake_ioctl),
                mock.patch.object(tof.fcntl, "flock", side_effect=lambda _fd, op: flock_ops.append(op)),
                mock.patch.object(tof.time, "sleep"),
            ):
                # 1. `tof-range --json read --samples 2`
                out_read = io.StringIO()
                with contextlib.redirect_stdout(out_read):
                    rc = tof.main(["--json", "read", "--samples", "2"])
                self.assertEqual(rc, 0)
                data = json.loads(out_read.getvalue())
                self.assertEqual(data["samples"], 2)
                self.assertEqual(data["valid_samples"], 2)
                self.assertAlmostEqual(data["min_mm"], 1580.0, places=1)
                self.assertAlmostEqual(data["max_mm"], 1584.5, places=1)
                self.assertEqual(data["frames"][0]["grid"], "8x8")
                self.assertEqual(data["frames"][0]["valid_zones"], 64)
                self.assertEqual(
                    state["dci_cmds"],
                    [
                        tof.AKUPARA_DCI_CMD_GET_PARMS,
                        tof.AKUPARA_DCI_CMD_SET_PARMS,
                        tof.AKUPARA_DCI_CMD_START_RANGING,
                        tof.AKUPARA_DCI_CMD_STOP_RANGING,
                    ],
                )
                self.assertEqual(state["cmds"][0], tof.LWIS_CMD_ID_DEVICE_ENABLE)
                self.assertEqual(state["cmds"][-1], tof.LWIS_CMD_ID_DEVICE_DISABLE)
                self.assertEqual(flock_ops, [tof.fcntl.LOCK_EX | tof.fcntl.LOCK_NB, tof.fcntl.LOCK_UN])
                self.assertEqual(sorted(closed_fds), [201, 202])

                # 2. `tof-range stream --count 2`
                state["frame_idx"] = 0
                out_stream = io.StringIO()
                with contextlib.redirect_stdout(out_stream):
                    rc_s = tof.main(["stream", "--count", "2"])
                self.assertEqual(rc_s, 0)
                stream_txt = out_stream.getvalue()
                self.assertIn("1580.0mm", stream_txt)
                self.assertIn("1584.5mm", stream_txt)
                self.assertIn("zones=64/64", stream_txt)

                # 3. Mid-session SPI error MUST still issue STOP_RANGING, DEVICE_DISABLE, close, and unlock
                state["cmds"].clear()
                state["dci_cmds"].clear()
                closed_fds.clear()
                flock_ops.clear()
                state["fail_on_read"] = True
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_err = tof.main(["read", "--samples", "1"])
                self.assertEqual(rc_err, 1)
                self.assertIn("simulated SPI read error", err_buf.getvalue())
                self.assertIn(tof.AKUPARA_DCI_CMD_STOP_RANGING, state["dci_cmds"])
                self.assertIn(tof.LWIS_CMD_ID_DEVICE_DISABLE, state["cmds"])
                self.assertEqual(flock_ops, [tof.fcntl.LOCK_EX | tof.fcntl.LOCK_NB, tof.fcntl.LOCK_UN])
                self.assertEqual(sorted(closed_fds), [201, 202])

    def test_lwis_tof_probe_spi_chip_id_and_cleanup(self) -> None:
        self.assertEqual(tof.decode_lwis_tof_chip(0xF0, 0x0C), "STMicroelectronics VL53L8CX/VL53L8CH (tarasque)")
        self.assertIn("VL53L5", tof.decode_lwis_tof_chip(0xF0, 0x02) or "")
        self.assertIn("Unknown", tof.decode_lwis_tof_chip(0x12, 0x34) or "")
        self.assertIsNone(tof.decode_lwis_tof_chip(None, None))

        seen_cmds: list[int] = []
        seen_ops: list[tuple[int, int, int]] = []

        def fake_ioctl(fd: int, req: int, buf: bytearray, mutate: bool = True) -> int:
            self.assertEqual(req, tof.LWIS_CMD_PACKET)
            cmd_id, _rc, _next = struct.unpack_from("<IiQ", buf, 0)
            seen_cmds.append(cmd_id)
            if cmd_id == tof.LWIS_CMD_ID_GET_DEVICE_INFO:
                struct.pack_into("<ii", buf, 16, 27, tof.LWIS_DEVICE_TYPE_SPI)
                name_bytes = b"tof-tarasque\x00"
                buf[24 : 24 + len(name_bytes)] = name_bytes
            elif cmd_id == tof.LWIS_CMD_ID_REG_IO:
                num_ops, ptr = struct.unpack_from("<IQ", buf, 16)
                raw = (tof.ctypes.c_ubyte * (num_ops * tof.LWIS_IO_ENTRY_SIZE)).from_address(ptr)
                arr = bytearray(raw)
                for idx in range(num_ops):
                    op_type, _bid, offset, val = struct.unpack_from("<iiQQ", arr, idx * tof.LWIS_IO_ENTRY_SIZE)
                    seen_ops.append((op_type, offset, val))
                    if op_type == tof.LWIS_IO_ENTRY_READ and offset == tof.ST_TOF_REG_DEVICE_ID:
                        struct.pack_into("<Q", arr, idx * tof.LWIS_IO_ENTRY_SIZE + 16, 0xF0)
                    elif op_type == tof.LWIS_IO_ENTRY_READ and offset == tof.ST_TOF_REG_REVISION_ID:
                        struct.pack_into("<Q", arr, idx * tof.LWIS_IO_ENTRY_SIZE + 16, 0x0C)
                for i, b in enumerate(arr):
                    raw[i] = b
            return 0

        closed_fds: list[int] = []
        flock_ops: list[int] = []

        def fake_open(path: str, flags: int, mode: int = 0o600) -> int:
            return 101 if "lwis-tof" in path else 102

        def fake_close(fd: int) -> None:
            closed_fds.append(fd)

        def fake_flock(fd: int, op: int) -> None:
            flock_ops.append(op)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_dev = root / "dev"
            fake_lwis = root / "sys_module_lwis"
            fake_dev.mkdir()
            fake_lwis.mkdir()
            tarasque = fake_dev / "lwis-tof-tarasque"
            tarasque.write_text("", encoding="utf-8")
            lock_path = root / "camera-isp.lock"

            with (
                mock.patch.object(tof.os, "open", side_effect=fake_open),
                mock.patch.object(tof.os, "close", side_effect=fake_close),
                mock.patch.object(tof.fcntl, "ioctl", side_effect=fake_ioctl),
                mock.patch.object(tof.fcntl, "flock", side_effect=fake_flock),
            ):
                res = tof.probe_lwis_tof(tarasque, probe_spi=True, lock_path=lock_path)

            self.assertTrue(res["probed"])
            self.assertTrue(res["spi_probed"])
            self.assertEqual(res["device_id"], 27)
            self.assertEqual(res["device_type_name"], "spi")
            self.assertEqual(res["lwis_name"], "tof-tarasque")
            self.assertEqual(res["chip_device_id"], 0xF0)
            self.assertEqual(res["chip_device_id_hex"], "0xF0")
            self.assertEqual(res["chip_revision_id"], 0x0C)
            self.assertEqual(res["chip_revision_id_hex"], "0x0C")
            self.assertEqual(res["chip_model"], "STMicroelectronics VL53L8CX/VL53L8CH (tarasque)")
            self.assertIsNone(res["error"])
            self.assertEqual(
                seen_cmds,
                [
                    tof.LWIS_CMD_ID_GET_DEVICE_INFO,
                    tof.LWIS_CMD_ID_DEVICE_ENABLE,
                    tof.LWIS_CMD_ID_REG_IO,
                    tof.LWIS_CMD_ID_DEVICE_DISABLE,
                ],
            )
            self.assertEqual(
                seen_ops,
                [
                    (tof.LWIS_IO_ENTRY_WRITE, tof.ST_TOF_REG_PAGE_SELECT, tof.ST_TOF_PAGE_ID),
                    (tof.LWIS_IO_ENTRY_READ, tof.ST_TOF_REG_DEVICE_ID, 0),
                    (tof.LWIS_IO_ENTRY_READ, tof.ST_TOF_REG_REVISION_ID, 0),
                    (tof.LWIS_IO_ENTRY_WRITE, tof.ST_TOF_REG_PAGE_SELECT, tof.ST_TOF_PAGE_DEFAULT),
                ],
            )
            self.assertEqual(flock_ops, [tof.fcntl.LOCK_EX | tof.fcntl.LOCK_NB, tof.fcntl.LOCK_UN])
            self.assertEqual(sorted(closed_fds), [101, 102])

            # When camera ISP lock is busy, probe returns GET_DEVICE_INFO without powering up SPI
            busy_cmds: list[int] = []

            def busy_ioctl(fd: int, req: int, buf: bytearray, mutate: bool = True) -> int:
                cmd_id, _rc, _next = struct.unpack_from("<IiQ", buf, 0)
                busy_cmds.append(cmd_id)
                if cmd_id == tof.LWIS_CMD_ID_GET_DEVICE_INFO:
                    struct.pack_into("<ii", buf, 16, 27, tof.LWIS_DEVICE_TYPE_SPI)
                    buf[24:37] = b"tof-tarasque\x00"
                return 0

            with (
                mock.patch.object(tof.os, "open", side_effect=fake_open),
                mock.patch.object(tof.os, "close", side_effect=fake_close),
                mock.patch.object(tof.fcntl, "ioctl", side_effect=busy_ioctl),
                mock.patch.object(tof.fcntl, "flock", side_effect=BlockingIOError),
                mock.patch.object(tof.time, "sleep"),
            ):
                busy_res = tof.probe_lwis_tof(tarasque, probe_spi=True, lock_path=lock_path)
            self.assertTrue(busy_res["probed"])
            self.assertFalse(busy_res["spi_probed"])
            self.assertIn("busy", busy_res["error"] or "")
            self.assertEqual(busy_cmds, [tof.LWIS_CMD_ID_GET_DEVICE_INFO])

            # Ensure DEVICE_DISABLE and close still run if REG_IO fails
            fail_cmds: list[int] = []

            def failing_ioctl(fd: int, req: int, buf: bytearray, mutate: bool = True) -> int:
                cmd_id, _rc, _next = struct.unpack_from("<IiQ", buf, 0)
                fail_cmds.append(cmd_id)
                if cmd_id == tof.LWIS_CMD_ID_GET_DEVICE_INFO:
                    struct.pack_into("<ii", buf, 16, 27, tof.LWIS_DEVICE_TYPE_SPI)
                    buf[24:37] = b"tof-tarasque\x00"
                    return 0
                if cmd_id == tof.LWIS_CMD_ID_REG_IO:
                    raise OSError("SPI timeout")
                return 0

            closed_fds.clear()
            with (
                mock.patch.object(tof.os, "open", side_effect=fake_open),
                mock.patch.object(tof.os, "close", side_effect=fake_close),
                mock.patch.object(tof.fcntl, "ioctl", side_effect=failing_ioctl),
                mock.patch.object(tof.fcntl, "flock", side_effect=fake_flock),
            ):
                fail_res = tof.probe_lwis_tof(tarasque, probe_spi=True, lock_path=lock_path)

            self.assertTrue(fail_res["probed"])
            self.assertFalse(fail_res["spi_probed"])
            self.assertIn("SPI timeout", fail_res["error"] or "")
            self.assertIn(tof.LWIS_CMD_ID_DEVICE_DISABLE, fail_cmds)
            self.assertEqual(sorted(closed_fds), [101, 102])

            # Integration with collect_status + human cmd_info when char device is present
            with (
                mock.patch.object(tof, "DEFAULT_DEV_DIR", fake_dev),
                mock.patch.object(tof, "DEFAULT_LWIS_SYSFS", fake_lwis),
                mock.patch.object(tof, "DEFAULT_RANGING_DEV", fake_dev / "missing_ranging"),
                mock.patch.object(tof, "DEFAULT_I2C_DRIVER_DIR", root / "missing_drv"),
                mock.patch.object(tof, "DEFAULT_I2C_DEVICES_DIR", root / "missing_i2c"),
                mock.patch.object(tof, "DEFAULT_INPUT_SYSFS", root / "missing_input"),
                mock.patch.object(tof, "_is_char_device", return_value=True),
                mock.patch.object(tof, "probe_lwis_tof", return_value=res),
            ):
                out_human = io.StringIO()
                with contextlib.redirect_stdout(out_human):
                    rc_h = tof.main(["status"])
                self.assertEqual(rc_h, 0)
                txt = out_human.getvalue()
                self.assertIn("id=27, type=spi, name=tof-tarasque", txt)
                self.assertIn("device_id=0xF0, rev=0x0C", txt)
                self.assertIn("VL53L8CX/VL53L8CH", txt)

                out_json = io.StringIO()
                with contextlib.redirect_stdout(out_json):
                    rc_j = tof.main(["status", "--json"])
                self.assertEqual(rc_j, 0)
                jdata = json.loads(out_json.getvalue())
                self.assertEqual(jdata["chip_device_id"], "0xF0")
                self.assertEqual(jdata["chip_revision_id"], "0x0C")
                self.assertEqual(jdata["chip_model"], "STMicroelectronics VL53L8CX/VL53L8CH (tarasque)")
                self.assertTrue(jdata["lwis_probe"]["spi_probed"])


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
