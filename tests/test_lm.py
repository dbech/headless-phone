"""Unit tests for Tensor G5 LiteRT-LM NPU runtime (`lm-ctl` and `tools/lm/`)."""

from __future__ import annotations

import contextlib
import hashlib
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
import zipfile


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LM_CTL_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "lm-ctl"
BUILD_BUNDLE_PATH = REPO_ROOT / "rootfs" / "build_system_bundle.py"


def _load_module(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


lm = _load_module("headless_lm_ctl_test", LM_CTL_PATH)


def _make_zip(path: pathlib.Path, members: dict[str, bytes]) -> str:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_fake_buenos_tree(root: pathlib.Path) -> dict[str, pathlib.Path]:
    sysfs = root / "sys"
    dev = root / "dev"
    vendor_lib = root / "vendor" / "lib64"
    lib_dir = root / "lib"
    assets_dir = root / "assets"
    dconf = root / "device.conf"

    plat = sysfs / "devices" / "platform" / "38000000.buenos"
    (plat / "power").mkdir(parents=True)
    (plat / "firmware_type").write_text("prod\n", encoding="utf-8")
    (plat / "firmware_version").write_text("1.1 vii=3 kci=3 cl=962493364\n", encoding="utf-8")
    (plat / "inference_count").write_text("0 0 818\n", encoding="utf-8")
    (plat / "tpu_utilization").write_text("0 40 0\n", encoding="utf-8")
    (plat / "tpu_usage").write_text(
        "uid: 226000 500000 1113600\n"
        "0: 1000 2000 5000000\n",
        encoding="utf-8",
    )
    (plat / "firmware_crash_count").write_text("0\n", encoding="utf-8")
    (plat / "watchdog_timeout_count").write_text("0\n", encoding="utf-8")
    (plat / "power" / "runtime_status").write_text("suspended\n", encoding="utf-8")

    cls = sysfs / "class" / "edgetpu" / "edgetpu-soc"
    cls.mkdir(parents=True)
    if os.name == "posix":
        os.symlink(plat, cls / "device")
        os.symlink("/sys/bus/platform/drivers/buenos", plat / "driver")
    else:
        (cls / "power").mkdir(parents=True)
        for fname in (
            "firmware_type",
            "firmware_version",
            "inference_count",
            "tpu_utilization",
            "tpu_usage",
            "firmware_crash_count",
            "watchdog_timeout_count",
        ):
            (cls / fname).write_text((plat / fname).read_text(encoding="utf-8"), encoding="utf-8")
        (cls / "power" / "runtime_status").write_text("suspended\n", encoding="utf-8")
        (cls / "uevent").write_text("DRIVER=buenos\n", encoding="utf-8")
        plat = cls

    (dev / "dma_heap").mkdir(parents=True)
    (dev / "edgetpu-soc").write_text("", encoding="utf-8")
    (dev / "dma_heap" / "system").write_text("", encoding="utf-8")

    vendor_lib.mkdir(parents=True)
    for vname in lm.VENDOR_REQUIRED_LIBS:
        (vendor_lib / vname).write_bytes(b"\x7fELF")

    (lib_dir / "shim").mkdir(parents=True)
    (lib_dir / lm.WORKER_BIN_NAME).write_bytes(b"\x7fELF")
    for sname in lm.LM_SHIM_FILES:
        (lib_dir / "shim" / sname).write_bytes(b"\x7fELF")

    (assets_dir / "dispatch").mkdir(parents=True)
    (assets_dir / lm.LITERT_LM_SO_NAME).write_bytes(b"\x7fELF-lm")
    (assets_dir / lm.DISPATCH_SO_RELPATH).write_bytes(b"\x7fELF-dispatch")

    dconf.write_text("DEVICE_CODENAME=rango\nDEVICE_SOC=lga\n", encoding="utf-8")
    return {
        "sysfs": sysfs,
        "plat": plat,
        "dev": dev,
        "vendor_lib": vendor_lib,
        "lib_dir": lib_dir,
        "assets_dir": assets_dir,
        "dconf": dconf,
    }


class TestTpuSysfsTelemetry(unittest.TestCase):
    def test_buenos_discovery_usage_table_and_deltas(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tree = _create_fake_buenos_tree(pathlib.Path(td))
            tpu = lm.discover_tpu_device(dev_dir=tree["dev"], sysfs_root=tree["sysfs"])
            self.assertEqual(tpu["backend"], "buenos")
            self.assertEqual(tpu["driver"], "buenos")
            self.assertEqual(tpu["devnode"], tree["dev"] / "edgetpu-soc")

            before = lm.read_tpu_sysfs_snapshot(tpu["sysfs_dir"])
            self.assertTrue(before["sysfs_present"])
            self.assertEqual(before["inference_count"], 818)
            self.assertEqual(before["tpu_utilization_pct"], 40)
            self.assertEqual(before["tpu_usage_opps_khz"], [226000, 500000, 1113600])
            self.assertEqual(before["tpu_usage_us"], [1000, 2000, 5000000])

            # Advance counters across multiple OPPs so peak_opp_mhz != dominant_opp_mhz
            (tree["plat"] / "inference_count").write_text("0 0 949\n", encoding="utf-8")
            (tree["plat"] / "tpu_utilization").write_text("57 0 0\n", encoding="utf-8")
            (tree["plat"] / "tpu_usage").write_text(
                "uid: 226000 500000 1113600\n"
                "0: 1000 7002000 5224430\n",
                encoding="utf-8",
            )
            after = lm.read_tpu_sysfs_snapshot(tpu["sysfs_dir"])
            delta = lm.compute_tpu_delta(before, after)
            self.assertTrue(delta["tpu_executed"])
            self.assertEqual(delta["scope"], "device_wide")
            self.assertEqual(delta["inference_count_delta"], 131)
            self.assertAlmostEqual(delta["tpu_usage_delta_ms"], 7224.43, places=2)
            self.assertEqual(delta["peak_opp_mhz"], 1113.6)
            self.assertEqual(delta["dominant_opp_mhz"], 500.0)
            self.assertEqual(delta["firmware_crash_count_delta"], 0)
            self.assertEqual(delta["tpu_utilization_after_pct"], 57)

            # Unchanged counters must report tpu_executed=False (silent CPU fallback)
            flat = lm.compute_tpu_delta(after, after)
            self.assertFalse(flat["tpu_executed"])
            self.assertEqual(flat["inference_count_delta"], 0)
            self.assertEqual(flat["tpu_usage_delta_ms"], 0.0)


class TestResponseAndStreamParsing(unittest.TestCase):
    def test_extract_response_and_stream_chunks(self) -> None:
        env_json = json.dumps(
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Hello "},
                    {"type": "text", "text": "Tensor G5!"},
                ],
            }
        )
        self.assertEqual(lm.extract_response_text(env_json), "Hello Tensor G5!")
        self.assertEqual(lm.extract_stream_chunk_text(env_json), "Hello Tensor G5!")

        # Plain tokens and literal JSON tokens emitted by the model must not be mangled
        self.assertEqual(lm.extract_stream_chunk_text(" plain"), " plain")
        self.assertEqual(lm.extract_stream_chunk_text("{"), "{")
        self.assertEqual(lm.extract_stream_chunk_text('{"key": 42}'), '{"key": 42}')
        self.assertEqual(lm.extract_stream_chunk_text("[1, 2, 3]"), "[1, 2, 3]")


class TestStatusAndAssetVerification(unittest.TestCase):
    def test_read_lm_status_ready_and_missing_components(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tree = _create_fake_buenos_tree(pathlib.Path(td))
            lm_sha = lm.sha256_file(tree["assets_dir"] / lm.LITERT_LM_SO_NAME)
            dp_sha = lm.sha256_file(tree["assets_dir"] / lm.DISPATCH_SO_RELPATH)

            with (
                mock.patch.object(lm, "LITERT_LM_SO_SHA256", lm_sha),
                mock.patch.object(lm, "DISPATCH_SO_SHA256", dp_sha),
            ):
                st = lm.read_lm_status(
                    runtime_dir=pathlib.Path(td) / "rt",
                    lib_dir=tree["lib_dir"],
                    assets_dir=tree["assets_dir"],
                    dev_dir=tree["dev"],
                    sysfs_root=tree["sysfs"],
                    vendor_dir=tree["vendor_lib"],
                    device_conf=tree["dconf"],
                    bootconfig=pathlib.Path(td) / "no_bc",
                    vendor_build_prop=pathlib.Path(td) / "no_vp",
                    bionic_ready=True,
                )
            self.assertTrue(st["ready"])
            self.assertTrue(st["npu_supported"])
            self.assertEqual(st["backend"], "buenos")
            self.assertEqual(st["platform"], "laguna")
            self.assertEqual(st["device_codename"], "rango")
            self.assertTrue(st["runtime_assets"]["litert_lm_verified"])
            self.assertTrue(st["runtime_assets"]["dispatch_verified"])

            # Digest mismatch must mark ready=False
            st_bad = lm.read_lm_status(
                runtime_dir=pathlib.Path(td) / "rt",
                lib_dir=tree["lib_dir"],
                assets_dir=tree["assets_dir"],
                dev_dir=tree["dev"],
                sysfs_root=tree["sysfs"],
                vendor_dir=tree["vendor_lib"],
                device_conf=tree["dconf"],
                bootconfig=pathlib.Path(td) / "no_bc",
                vendor_build_prop=pathlib.Path(td) / "no_vp",
                bionic_ready=True,
            )
            self.assertFalse(st_bad["ready"])
            self.assertFalse(st_bad["runtime_assets"]["litert_lm_verified"])

            # Missing /dev/dma_heap/system marks npu_supported=False
            (tree["dev"] / "dma_heap" / "system").unlink()
            st_no_heap = lm.read_lm_status(
                runtime_dir=pathlib.Path(td) / "rt",
                lib_dir=tree["lib_dir"],
                assets_dir=tree["assets_dir"],
                dev_dir=tree["dev"],
                sysfs_root=tree["sysfs"],
                vendor_dir=tree["vendor_lib"],
                device_conf=tree["dconf"],
                bootconfig=pathlib.Path(td) / "no_bc",
                vendor_build_prop=pathlib.Path(td) / "no_vp",
                bionic_ready=True,
                verify_asset_digests=False,
            )
            self.assertFalse(st_no_heap["npu_supported"])
            self.assertFalse(st_no_heap["ready"])

    def test_offline_archive_setup_and_tamper_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lm_bytes = b"\x7fELF-fake-liblitert-lm-1.1.0"
            dp_bytes = b"\x7fELF-fake-dispatch-2.4.1"
            lm_sha = hashlib.sha256(lm_bytes).hexdigest()
            dp_sha = hashlib.sha256(dp_bytes).hexdigest()

            lm_zip = root / "litert_lm.zip"
            dp_aar = root / "dispatch.aar"
            zip_sha = _make_zip(lm_zip, {lm.LITERT_LM_ZIP_MEMBER: lm_bytes})
            aar_sha = _make_zip(dp_aar, {lm.DISPATCH_AAR_MEMBER: dp_bytes})

            assets_dir = root / "assets"
            with (
                mock.patch.object(lm, "LITERT_LM_ZIP_SHA256", zip_sha),
                mock.patch.object(lm, "LITERT_LM_SO_SHA256", lm_sha),
                mock.patch.object(lm, "DISPATCH_AAR_SHA256", aar_sha),
                mock.patch.object(lm, "DISPATCH_SO_SHA256", dp_sha),
            ):
                res1 = lm.install_runtime_assets(
                    assets_dir,
                    litert_lm_zip=lm_zip,
                    dispatch_aar=dp_aar,
                )
                self.assertTrue(res1["ready"])
                self.assertFalse(res1["cached"])
                self.assertEqual((assets_dir / lm.LITERT_LM_SO_NAME).read_bytes(), lm_bytes)
                self.assertEqual((assets_dir / lm.DISPATCH_SO_RELPATH).read_bytes(), dp_bytes)

                # Second call is idempotent & cached
                res2 = lm.install_runtime_assets(
                    assets_dir,
                    litert_lm_zip=lm_zip,
                    dispatch_aar=dp_aar,
                )
                self.assertTrue(res2["cached"])

                # Tampered archive must be rejected without corrupting destination
                bad_zip = root / "bad.zip"
                _make_zip(bad_zip, {lm.LITERT_LM_ZIP_MEMBER: b"tampered"})
                with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                    lm.install_runtime_assets(
                        root / "assets-bad",
                        litert_lm_zip=bad_zip,
                        dispatch_aar=dp_aar,
                    )
                self.assertFalse((root / "assets-bad" / lm.LITERT_LM_SO_NAME).exists())

            # Path traversal, symlinked asset dir, and non-HTTPS download rejection
            with self.assertRaisesRegex(ValueError, "unsafe archive member path"):
                lm.extract_verified_zip_member(lm_zip, "../etc/passwd", root / "out.bin")
            with self.assertRaisesRegex(ValueError, "only HTTPS downloads"):
                lm.download_verified_file("http://example.com/model.litertlm", root / "m.bin", "0" * 64)
            if os.name == "posix":
                real_target = root / "real_target"
                real_target.mkdir()
                sym_assets = root / "sym_assets"
                os.symlink(real_target, sym_assets)
                with self.assertRaisesRegex(PermissionError, "symlinked asset path"):
                    lm.install_runtime_assets(sym_assets, litert_lm_zip=lm_zip, dispatch_aar=dp_aar)


class TestBenchAndWorkerEnv(unittest.TestCase):
    def test_bench_detects_silent_cpu_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            model = root / "Gemma3.litertlm"
            model.write_bytes(b"LITERTLM")
            fake_worker_out = {
                "status": "ok",
                "mode": "conversation",
                "backend": "npu",
                "init_ms": 1650.0,
                "generate_ms": 10000.0,
                "response_json": json.dumps(
                    {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
                ),
                "benchmark": {
                    "init_time_s": 1.65,
                    "ttft_s": 0.4,
                    "max_num_tokens": 4096,
                    "prefill_tokens": 36,
                    "prefill_tokens_per_sec": 120.0,
                    "decode_tokens": 128,
                    "decode_tokens_per_sec": 10.7,
                },
            }

            snap_a = {
                "sysfs_present": True,
                "inference_count": 100,
                "tpu_usage_opps_khz": [1113600],
                "tpu_usage_us": [1000000],
                "tpu_usage_total_us": 1000000,
                "firmware_crash_count": 0,
                "watchdog_timeout_count": 0,
                "tpu_utilization_pct": 0,
                "runtime_status": "suspended",
            }
            snap_b = dict(snap_a, inference_count=231, tpu_usage_us=[8224430], tpu_usage_total_us=8224430)

            cache_dir = root / "cache"
            # Active TPU counters -> exit 0
            with (
                mock.patch.object(lm, "discover_tpu_device", return_value={"sysfs_dir": root}),
                mock.patch.object(lm, "read_tpu_sysfs_snapshot", side_effect=[snap_a, snap_b]),
                mock.patch.object(lm, "_run_worker_json", return_value=dict(fake_worker_out)),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = lm.main(["--cache-dir", str(cache_dir), "--json", "bench", str(model)])
                self.assertEqual(rc, 0)
                parsed = json.loads(out.getvalue())
                self.assertTrue(parsed["tpu_telemetry"]["tpu_executed"])
                self.assertEqual(parsed["tpu_telemetry"]["inference_count_delta"], 131)

            # Flat TPU counters under --backend npu -> exit 1 (blocks silent CPU fallback)
            with (
                mock.patch.object(lm, "discover_tpu_device", return_value={"sysfs_dir": root}),
                mock.patch.object(lm, "read_tpu_sysfs_snapshot", side_effect=[snap_a, snap_a]),
                mock.patch.object(lm, "_run_worker_json", return_value=dict(fake_worker_out)),
            ):
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = lm.main(["--cache-dir", str(cache_dir), "bench", str(model)])
                self.assertEqual(rc, 1)
                self.assertIn("silent CPU fallback", err.getvalue())

            # With --allow-cpu-fallback -> exit 0
            with (
                mock.patch.object(lm, "discover_tpu_device", return_value={"sysfs_dir": root}),
                mock.patch.object(lm, "read_tpu_sysfs_snapshot", side_effect=[snap_a, snap_a]),
                mock.patch.object(lm, "_run_worker_json", return_value=dict(fake_worker_out)),
            ):
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = lm.main(["--cache-dir", str(cache_dir), "bench", str(model), "--allow-cpu-fallback"])
                self.assertEqual(rc, 0)

    def test_ld_library_path_omits_dispatch_for_inspect_and_cpu_and_system_msg(self) -> None:
        bio = lm._load_bionic_helper()
        rt = pathlib.Path("/run/headless-bionic")
        shim = pathlib.Path("/usr/local/lib/headless-lm/shim")
        ap = lm.runtime_asset_paths(pathlib.Path("/var/lib/headless-lm/runtime"))
        fake_paths = {
            "bionic_dir": rt / "runtime" / "bionic",
            "syslib_dir": rt / "runtime" / "syslib64",
        }
        ld_npu = lm.build_worker_ld_library_path(bio, rt, shim, ap, include_dispatch=True, paths=fake_paths)
        ld_cpu = lm.build_worker_ld_library_path(bio, rt, shim, ap, include_dispatch=False, paths=fake_paths)
        self.assertIn(str(ap["dispatch_dir"]), ld_npu.split(":"))
        self.assertNotIn(str(ap["dispatch_dir"]), ld_cpu.split(":"))
        self.assertEqual(ld_npu.split(":")[0], str(shim))
        self.assertEqual(ld_cpu.split(":")[0], str(shim))

        # System message JSON must pass the content array (LiteRT-LM c/conversation.cc wraps role=system)
        sys_json = json.loads(lm._build_system_message_json("Be concise."))
        self.assertEqual(sys_json, [{"type": "text", "text": "Be concise."}])

    def test_stream_rejects_missing_done_event(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            args = lm.build_parser().parse_args(
                ["--cache-dir", str(root / "cache"), "generate", str(root / "m.litertlm"), "--prompt", "hi", "--stream"]
            )
            fake_bio = mock.MagicMock()
            fake_paths = {
                "linker": root / "linker64",
                "bionic_dir": root / "bionic",
                "syslib_dir": root / "syslib64",
            }
            fake_bio.use_runtime.return_value.__enter__.return_value = fake_paths
            fake_bio.build_ld_library_path.return_value = "/shim:/assets"
            fake_proc = mock.MagicMock()
            fake_proc.stdout = io.StringIO('{"event":"chunk","text":"partial"}\n')
            fake_proc.wait.return_value = 0
            fake_proc.poll.return_value = 0
            ap = lm.runtime_asset_paths(root / "assets")

            with (
                mock.patch.object(
                    lm,
                    "_prepare_worker_invocation",
                    return_value=(fake_bio, root / "rt", root / "worker", root / "shim", ap),
                ),
                mock.patch.object(lm.subprocess, "Popen", return_value=fake_proc),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(RuntimeError, "without a valid completion event"):
                        lm._run_generate_stream(args, ["generate", "m.litertlm"], None)


class TestSourcesBuildAndOtaBundle(unittest.TestCase):
    def test_lm_sources_lf_zero_blobs_and_abi_guards(self) -> None:
        lm_dir = REPO_ROOT / "tools" / "lm"
        expected_sources = [
            LM_CTL_PATH,
            lm_dir / "build.sh",
            lm_dir / "worker.c",
            lm_dir / "shim_tachyon.c",
            lm_dir / "shim_android.c",
            lm_dir / "shim_binder_ndk.c",
            lm_dir / "shim_gl.c",
            lm_dir / "shim_log.c",
        ]
        for path in expected_sources:
            self.assertTrue(path.is_file(), f"missing source file {path}")
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CRLF detected in {path}")
            self.assertFalse(raw.startswith(b"\x7fELF"), f"binary ELF committed in {path}")

        # Ensure zero compiled binaries or model weights exist in tools/lm
        for p in lm_dir.rglob("*"):
            if p.is_file():
                self.assertNotIn(p.suffix.lower(), {".so", ".litertlm", ".tflite", ".dgc", ".aar", ".zip"})

        build_sh = (lm_dir / "build.sh").read_text(encoding="utf-8")
        tachyon_c = (lm_dir / "shim_tachyon.c").read_text(encoding="utf-8")
        android_c = (lm_dir / "shim_android.c").read_text(encoding="utf-8")
        worker_c = (lm_dir / "worker.c").read_text(encoding="utf-8")
        binder_c = (lm_dir / "shim_binder_ndk.c").read_text(encoding="utf-8")

        self.assertIn("-mno-outline-atomics", build_sh)
        self.assertIn("sizeof(TachyonCoreClientSessionConfig) == 200", tachyon_c)
        self.assertIn("typedef void (*FnCoreStart)(int64_t session_handle);", tachyon_c)
        self.assertIn("dup_cloexec(", tachyon_c)
        self.assertIn("fd_stopped", tachyon_c)
        self.assertIn("g_core_state", tachyon_c)
        self.assertIn("DMA_HEAP_IOCTL_ALLOC", android_c)
        self.assertIn("DMA_BUF_IOCTL_SYNC", android_c)
        self.assertIn("dmabuf_sync_ioctl", android_c)
        self.assertIn("AHardwareBuffer_allocate", android_c)
        self.assertIn("wait_stream_complete", worker_c)
        self.assertIn("validate_api_for_run", worker_c)
        self.assertIn("if (!copy) return NULL;", binder_c)

        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertEqual(ci_yml.count("tools/lm/"), 2)

    def test_rootfs_build_and_ota_bundle_wiring(self) -> None:
        rootfs_sh = (REPO_ROOT / "rootfs" / "build.sh").read_text(encoding="utf-8")
        self.assertIn('DEFAULT_LGA_RUNTIME="0"', rootfs_sh)
        self.assertIn('BUILD_LM_RUNTIME="${BUILD_LM_RUNTIME:-${DEFAULT_LGA_RUNTIME}}"', rootfs_sh)
        self.assertIn('tools/lm/build.sh', rootfs_sh)
        self.assertIn('--lm-stage "${LM_STAGE}"', rootfs_sh)

        # Verify build_system_bundle collects all 10 headless-lm runtime files cleanly
        bb = _load_module("headless_build_bundle_lm_test", BUILD_BUNDLE_PATH)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            conf = root / "conf"
            conf.mkdir()
            for fname in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (conf / fname).write_text("rango\n", encoding="utf-8")
            lm_stage = root / "lm-stage"
            (lm_stage / "shim").mkdir(parents=True)
            (lm_stage / lm.WORKER_BIN_NAME).write_bytes(b"\x7fELF-worker")
            for sname in lm.LM_SHIM_FILES:
                (lm_stage / "shim" / sname).write_bytes(b"\x7fELF-shim")

            files = bb._collect_staged_files(
                overlay_dir=REPO_ROOT / "rootfs" / "overlay",
                conf_stage=conf,
                lm_stage=lm_stage,
            )
            self.assertIn("/usr/local/bin/lm-ctl", files)
            self.assertEqual(files["/usr/local/bin/lm-ctl"][1], 0o755)
            self.assertIn("/usr/local/lib/headless-lm/headless-lm-worker", files)
            for sname in lm.LM_SHIM_FILES:
                dest = f"/usr/local/lib/headless-lm/shim/{sname}"
                self.assertIn(dest, files)
                self.assertEqual(files[dest][1], 0o755)


if __name__ == "__main__":
    unittest.main()
