#!/usr/bin/env python3
"""Unit tests for examples/frigate/tpu-zmq-bridge.py and camera-mfc-publisher.py."""

from __future__ import annotations

import base64
import json
import math
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._helpers import load_script_module

BRIDGE_PATH = REPO_ROOT / "examples" / "frigate" / "tpu-zmq-bridge.py"
PUB_PATH = REPO_ROOT / "examples" / "frigate" / "camera-mfc-publisher.py"
CFG_PATH = REPO_ROOT / "examples" / "frigate" / "frigate_config.py"

bridge_mod = load_script_module(BRIDGE_PATH, "frigate_tpu_zmq_bridge")
pub_mod = load_script_module(PUB_PATH, "frigate_camera_mfc_publisher")
cfg_mod = load_script_module(CFG_PATH, "frigate_config_helper")


def _make_fake_setup_env(
    root: pathlib.Path,
    *,
    force_tpu: str = "1",
    force_camera: str = "1",
) -> tuple[pathlib.Path, dict[str, str]]:
    fake_bin = root / "bin"
    fake_bin.mkdir(exist_ok=True)
    fake_id = fake_bin / "id"
    fake_id.write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
    os.chmod(fake_id, 0o755)
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["HEADLESS_FRIGATE_FORCE_GS101_TPU"] = force_tpu
    env["HEADLESS_FRIGATE_FORCE_GS101_CAMERA"] = force_camera
    return fake_bin, env


def _make_sandboxed_setup_harness(
    root: pathlib.Path,
    setup_text: str,
    *,
    prefix: str,
    fake_bin: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    log_docker: bool = False,
    mark_apt: bool = False,
) -> dict[str, object]:
    if fake_bin is None or env is None:
        fake_bin, env = _make_fake_setup_env(root, force_tpu="0", force_camera="0")
    svc_log = root / f"{prefix}_systemctl.log"
    docker_log = root / f"{prefix}_docker.log"
    apt_marker = root / f"{prefix}_apt_called"
    docker_body = f'#!/bin/sh\necho "$@" >> "{docker_log}"\nexit 0\n' if log_docker else "#!/bin/sh\nexit 0\n"
    apt_body = f'#!/bin/sh\ntouch "{apt_marker}"\nexit 99\n' if mark_apt else "#!/bin/sh\nexit 99\n"
    for name, body in (
        ("docker", docker_body),
        ("systemctl", f'#!/bin/sh\necho "$@" >> "{svc_log}"\nexit 0\n'),
        ("apt-get", apt_body),
        ("ip", "#!/bin/sh\necho '1.1.1.1 src 192.168.1.99'\n"),
    ):
        p = fake_bin / name
        p.write_text(body, encoding="utf-8")
        os.chmod(p, 0o755)

    state_dir = root / f"{prefix}_state"
    install_lib = root / f"{prefix}_lib"
    run_dir = root / f"{prefix}_run"
    systemd_dir = root / f"{prefix}_systemd"
    systemd_dir.mkdir(exist_ok=True)
    harness = root / f"{prefix}_setup.sh"
    harness.write_text(
        setup_text
        .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
        .replace('INSTALL_LIB="/usr/local/lib/headless-frigate"', f'INSTALL_LIB="{install_lib}"')
        .replace('STATE_DIR="/var/lib/headless-frigate"', f'STATE_DIR="{state_dir}"')
        .replace("/run/headless-frigate", str(run_dir))
        .replace("/etc/systemd/system", str(systemd_dir)),
        encoding="utf-8",
    )
    os.chmod(harness, 0o755)
    return {
        "setup": harness,
        "env": env,
        "state_dir": state_dir,
        "install_lib": install_lib,
        "run_dir": run_dir,
        "systemd_dir": systemd_dir,
        "svc_log": svc_log,
        "docker_log": docker_log,
        "apt_marker": apt_marker,
    }


def _sample_ssd_meta() -> dict:
    # 3 anchors: (y_center, x_center, height, width)
    anchors = [
        (0.5, 0.5, 0.4, 0.4),   # anchor 0: person (0.90)
        (0.52, 0.52, 0.4, 0.4), # anchor 1: overlapping person (0.75) -> suppressed by NMS
        (0.2, 0.8, 0.2, 0.2),   # anchor 2: car (0.80) -> kept
    ]
    anc_bytes = b"".join(struct.pack("<4f", *a) for a in anchors)
    return {
        "format": "headless-tpu-ssd-v1",
        "input": {"shape": [1, 4, 4, 3], "dtype": "uint8"},
        "boxes": {"dtype": "uint8", "scale": 0.1, "zero_point": 128, "shape": [1, 3, 4]},
        "scores": {"dtype": "uint8", "scale": 1.0 / 256.0, "zero_point": 0, "shape": [1, 3, 5]},
        "num_anchors": 3,
        "num_classes": 5,  # 1 background + 4 foreground classes (0..3)
        "has_background_class": True,
        "scales": {"y": 10.0, "x": 10.0, "h": 5.0, "w": 5.0},
        "anchors_f32_b64": base64.b64encode(anc_bytes).decode("ascii"),
    }


def _sample_raw_outputs() -> tuple[bytes, bytes]:
    # Zero box deltas -> zp=128 for all 3 anchors
    boxes_raw = bytes([128] * (3 * 4))
    # 3 anchors x 5 classes (col 0 = bg, col 1 = cls 0 person, col 3 = cls 2 car)
    scores = [0] * (3 * 5)
    scores[0 * 5 + 1] = 230  # anchor 0, cls 0 -> 230/256 = 0.8984
    scores[1 * 5 + 1] = 192  # anchor 1, cls 0 -> 192/256 = 0.7500 (overlaps anchor 0 -> NMS suppresses)
    scores[2 * 5 + 3] = 205  # anchor 2, cls 2 -> 205/256 = 0.8008
    return boxes_raw, bytes(scores)


class _FakeTpuClient:
    def __init__(self, boxes_raw: bytes, scores_raw: bytes) -> None:
        self.boxes_raw = boxes_raw
        self.scores_raw = scores_raw
        self.calls = 0
        self.stopped = False

    def infer(self, tensor_bytes: bytes) -> tuple[bytes, bytes]:
        self.calls += 1
        return self.boxes_raw, self.scores_raw

    def stop(self) -> None:
        self.stopped = True


class TestTpuZmqBridge(unittest.TestCase):
    def test_sanitize_model_name(self) -> None:
        self.assertEqual(bridge_mod.sanitize_model_name("cpu_model.tflite"), "cpu_model.tflite")
        self.assertEqual(bridge_mod.sanitize_model_name("mobiledet-v2_0.dgc"), "mobiledet-v2_0.dgc")
        for bad in ("", ".", "..", "../evil.tflite", "/etc/passwd", "a/b.tflite", "a\\b.tflite", "foo;rm -rf"):
            with self.assertRaises(ValueError):
                bridge_mod.sanitize_model_name(bad)

    def test_ipc_socket_path(self) -> None:
        self.assertEqual(
            bridge_mod.ipc_socket_path("ipc:///run/headless-frigate/zmq_detector"),
            pathlib.Path("/run/headless-frigate/zmq_detector"),
        )
        self.assertIsNone(bridge_mod.ipc_socket_path("tcp://127.0.0.1:5555"))
        self.assertIsNone(bridge_mod.ipc_socket_path("ipc://@abstract-socket"))

    def test_ssd_decoder_numpy_and_python_match_frigate_wire_format(self) -> None:
        meta = _sample_ssd_meta()
        boxes_raw, scores_raw = _sample_raw_outputs()
        dec = bridge_mod.SsdDecoder(meta, score_threshold=0.1, iou_threshold=0.5)

        py_out = dec._decode_python(boxes_raw, scores_raw)
        self.assertEqual(len(py_out), bridge_mod.FRIGATE_OUTPUT_BYTES)
        rows_py = [struct.unpack_from("<6f", py_out, i * 24) for i in range(20)]

        # Detection 0: cls 0 (person), score ~0.8984, box [0.3, 0.3, 0.7, 0.7]
        self.assertEqual(int(rows_py[0][0]), 0)
        self.assertAlmostEqual(rows_py[0][1], 230 / 256.0, places=4)
        self.assertAlmostEqual(rows_py[0][2], 0.3, places=4)
        self.assertAlmostEqual(rows_py[0][3], 0.3, places=4)
        self.assertAlmostEqual(rows_py[0][4], 0.7, places=4)
        self.assertAlmostEqual(rows_py[0][5], 0.7, places=4)

        # Detection 1: anchor 1 suppressed by NMS; anchor 2 cls 2 (car) kept
        self.assertEqual(int(rows_py[1][0]), 2)
        self.assertAlmostEqual(rows_py[1][1], 205 / 256.0, places=4)
        self.assertAlmostEqual(rows_py[1][2], 0.1, places=4)
        self.assertAlmostEqual(rows_py[1][3], 0.7, places=4)
        self.assertAlmostEqual(rows_py[1][4], 0.3, places=4)
        self.assertAlmostEqual(rows_py[1][5], 0.9, places=4)

        # Remaining rows zero-padded
        for r in rows_py[2:]:
            self.assertEqual(r, (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

        # Verify NumPy path matches pure-Python output if NumPy is installed
        if bridge_mod.np is not None:
            np_out = dec._decode_numpy(boxes_raw, scores_raw)
            self.assertEqual(len(np_out), bridge_mod.FRIGATE_OUTPUT_BYTES)
            rows_np = [struct.unpack_from("<6f", np_out, i * 24) for i in range(20)]
            for r_py, r_np in zip(rows_py, rows_np):
                for a, b in zip(r_py, r_np):
                    self.assertAlmostEqual(a, b, places=5)

    def test_zmq_protocol_model_handshake_compile_and_inference(self) -> None:
        meta = _sample_ssd_meta()
        boxes_raw, scores_raw = _sample_raw_outputs()
        fake_client = _FakeTpuClient(boxes_raw, scores_raw)

        with tempfile.TemporaryDirectory() as td:
            cache_dir = pathlib.Path(td)

            def fake_compiler(model_bytes: bytes, model_name: str):
                self.assertEqual(model_name, "cpu_model.tflite")
                self.assertEqual(model_bytes, b"FAKE_TFLITE_BYTES")
                dgc = cache_dir / "cpu_model.dgc"
                mp = cache_dir / "cpu_model.json"
                dgc.write_bytes(b"DGC0")
                mp.write_text(json.dumps(meta), encoding="utf-8")
                return dgc, mp

            br = bridge_mod.FrigateZmqBridge(
                cache_dir=cache_dir,
                client_factory=lambda _dgc, _dec: fake_client,
                compiler_fn=fake_compiler,
            )
            try:
                # 1. Model not cached yet -> model_available: false
                rep1 = br.handle_frames([json.dumps({"model_request": True, "model_name": "cpu_model.tflite"}).encode()])
                self.assertEqual(json.loads(rep1[0]), {"model_available": False, "model_loaded": False})

                # 2. Frigate transfers model_data -> compiled & loaded
                rep2 = br.handle_frames([
                    json.dumps({"model_data": True, "model_name": "cpu_model.tflite"}).encode(),
                    b"FAKE_TFLITE_BYTES",
                ])
                self.assertEqual(json.loads(rep2[0]), {"model_saved": True, "model_loaded": True})

                # 3. Subsequent model_request -> ready immediately
                rep3 = br.handle_frames([json.dumps({"model_request": True, "model_name": "cpu_model.tflite"}).encode()])
                self.assertEqual(json.loads(rep3[0]), {"model_available": True, "model_loaded": True})

                # 4. Valid inference frame (1x4x4x3 uint8 = 48 bytes)
                inf_hdr = json.dumps({"shape": [1, 4, 4, 3], "dtype": "uint8", "model_type": "ssd"}).encode()
                rep4 = br.handle_frames([inf_hdr, bytes(48)])
                self.assertEqual(len(rep4), 1)
                self.assertEqual(len(rep4[0]), bridge_mod.FRIGATE_OUTPUT_BYTES)
                self.assertEqual(fake_client.calls, 1)
                top = struct.unpack_from("<6f", rep4[0], 0)
                self.assertEqual(int(top[0]), 0)
                self.assertAlmostEqual(top[1], 230 / 256.0, places=4)

                # 5. Malformed payloads return safe zero detections without crashing
                self.assertEqual(br.handle_frames([b"not-json"]), [bridge_mod._ZERO_DETECTIONS_BYTES])
                self.assertEqual(br.handle_frames([inf_hdr, bytes(10)]), [bridge_mod._ZERO_DETECTIONS_BYTES])
                bad_dtype_hdr = json.dumps({"shape": [1, 4, 4, 3], "dtype": "float32"}).encode()
                self.assertEqual(br.handle_frames([bad_dtype_hdr, bytes(48)]), [bridge_mod._ZERO_DETECTIONS_BYTES])

                # 6. Path traversal in model_data rejected cleanly
                rep_bad = br.handle_frames([
                    json.dumps({"model_data": True, "model_name": "../escape.tflite"}).encode(),
                    b"DATA",
                ])
                self.assertEqual(json.loads(rep_bad[0]), {"model_saved": False, "model_loaded": False})
            finally:
                br.close()
                self.assertTrue(fake_client.stopped)

    def test_tpu_serve_client_matches_reordered_outputs_by_byte_size(self) -> None:
        meta = _sample_ssd_meta()
        boxes_raw, scores_raw = _sample_raw_outputs()
        dec = bridge_mod.SsdDecoder(meta)
        # Simulate worker reporting scores FIRST (15B) and boxes SECOND (12B)
        ready_json = json.dumps({
            "status": "ready",
            "inputs": [{"name": "in", "bytes": 48}],
            "outputs": [
                {"name": "scores", "bytes": len(scores_raw)},
                {"name": "boxes", "bytes": len(boxes_raw)},
            ],
        }).encode() + b"\n"

        fake_stdout = mock.Mock()
        fake_stdout.readline.return_value = ready_json
        fake_stdout.read.side_effect = [scores_raw, boxes_raw]
        fake_stdin = mock.Mock()
        fake_proc = mock.Mock()
        fake_proc.stdout = fake_stdout
        fake_proc.stdin = fake_stdin
        fake_proc.poll.return_value = None

        with mock.patch.object(bridge_mod.subprocess, "Popen", return_value=fake_proc):
            cli = bridge_mod.TpuServeClient(pathlib.Path("/tmp/fake.dgc"), dec)
            cli.start()
            self.assertEqual(cli.output_map, [1, 0])
            got_boxes, got_scores = cli.infer(bytes(48))
            self.assertEqual(got_boxes, boxes_raw)
            self.assertEqual(got_scores, scores_raw)
            cli.stop()

    def test_default_socket_mode_is_root_only_and_compile_timeout_enforced(self) -> None:
        args = bridge_mod.build_parser().parse_args([])
        self.assertEqual(args.socket_mode, "0600")

        # Verify docker-compose does not publish unauthenticated port 5000 and binds RTSP to loopback
        compose_text = (REPO_ROOT / "examples" / "frigate" / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotIn("5000:5000", compose_text)
        self.assertIn("8971:8971", compose_text)
        self.assertIn("127.0.0.1:8554:8554", compose_text)

        # Verify compiler subprocess timeout raises RuntimeError cleanly
        with tempfile.TemporaryDirectory() as td:
            cache_dir = pathlib.Path(td)
            with mock.patch.object(
                bridge_mod.subprocess,
                "run",
                side_effect=bridge_mod.subprocess.TimeoutExpired(cmd=["tpu-ctl"], timeout=5),
            ):
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    bridge_mod.compile_model_on_device(
                        b"TFL3DATA", "cpu_model.tflite", cache_dir, strip_timeout_s=5
                    )

    def test_setup_script_restarts_services_and_reconciles_no_camera_config(self) -> None:
        setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
        setup_text = setup_path.read_text(encoding="utf-8")

        # User-chosen camera resolution (aliases, raw specs, custom names, topology guardrails)
        self.assertEqual(
            cfg_mod.resolve_camera_selection("ultrawide,telephoto"),
            [("pixel_ultrawide", "0.3"), ("pixel_telephoto", "0.4")],
        )
        self.assertEqual(
            cfg_mod.resolve_camera_selection("rear,front"),
            [("pixel_rear", "0"), ("pixel_front", "1")],
        )
        self.assertEqual(
            cfg_mod.resolve_camera_selection("yard=ultrawide,gate=0.4"),
            [("yard", "0.3"), ("gate", "0.4")],
        )
        for bad_sel in (
            "",
            "wide,ultrawide,telephoto",
            "ultrawide,front",
            "rear,ultrawide",
            "ultrawide,ultrawide",
            "same=0.3,same=0.4",
            "1bad=0.3",
        ):
            with self.assertRaises(ValueError):
                cfg_mod.resolve_camera_selection(bad_sel)

        # Rendered dual-camera config contains both go2rtc streams and Frigate cameras
        rendered = cfg_mod.render_config_yml(
            [("pixel_ultrawide", "0.3"), ("pixel_telephoto", "0.4")],
            width=1280,
            height=720,
        )
        self.assertIn('"pixel_ultrawide": ""', rendered)
        self.assertIn('"pixel_telephoto": ""', rendered)
        self.assertIn("rtsp://127.0.0.1:8554/pixel_ultrawide", rendered)
        self.assertIn("rtsp://127.0.0.1:8554/pixel_telephoto", rendered)
        self.assertEqual(cfg_mod.render_config_yml([]).count("cameras: {}"), 1)

        with tempfile.TemporaryDirectory() as td:
            cfg = pathlib.Path(td) / "config.yml"
            # 1. Stock dual-camera config.yml -> disables both pixel_ultrawide and pixel_telephoto (rc=10), idempotent (rc=0)
            stock = (REPO_ROOT / "examples" / "frigate" / "config.yml").read_text(encoding="utf-8")
            cfg.write_text(stock, encoding="utf-8")
            r1 = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
            self.assertEqual(r1.returncode, 10, r1.stderr)
            updated = cfg.read_text(encoding="utf-8")
            self.assertIn("  pixel_ultrawide:  # headless-frigate-camera sensor 0.3\n    enabled: false\n", updated)
            self.assertIn("  pixel_telephoto:  # headless-frigate-camera sensor 0.4\n    enabled: false\n", updated)
            self.assertIn("tensor_tpu:", updated)
            r2 = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)

            # 2. External go2rtc-restreamed cameras (string URL, indented list, or indentless list) stay enabled
            cfg.write_text(
                "go2rtc:\n"
                "  streams:\n"
                "    driveway: rtsp://cam.example.invalid:554/stream1\n"
                "    side_yard:\n"
                "      - rtsp://cam2.example.invalid:554/stream1\n"
                "    porch:\n"
                "    - rtsp://cam3.example.invalid:554/live\n"
                '    yard: ""  # headless-frigate-camera sensor 0.3\n'
                "cameras:\n"
                "  driveway:\n"
                "    enabled: true\n"
                "    ffmpeg:\n"
                "      inputs:\n"
                "        - path: rtsp://127.0.0.1:8554/driveway\n"
                "  side_yard:\n"
                "    enabled: true\n"
                "    ffmpeg:\n"
                "      inputs:\n"
                "        - path: rtsp://127.0.0.1:8554/side_yard\n"
                "  porch:\n"
                "    enabled: true\n"
                "    ffmpeg:\n"
                "      inputs:\n"
                "        - path: rtsp://127.0.0.1:8554/porch\n"
                "  pixel_cam:\n"
                "    ffmpeg:\n"
                "      inputs: []\n"
                "  yard:\n"
                "    enabled: true\n"
                "    ffmpeg:\n"
                "      inputs:\n"
                "        - path: rtsp://127.0.0.1:8554/yard\n",
                encoding="utf-8",
            )
            r3 = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
            self.assertEqual(r3.returncode, 10, r3.stderr)
            out3 = cfg.read_text(encoding="utf-8")
            self.assertIn("  driveway:\n    enabled: true\n", out3)
            self.assertIn("  side_yard:\n    enabled: true\n", out3)
            self.assertIn("  porch:\n    enabled: true\n", out3)
            self.assertIn("  pixel_cam:\n    enabled: false\n    ffmpeg:\n", out3)
            self.assertIn("  yard:\n    enabled: false\n", out3)

            # 3. Existing config where user already removed internal cameras -> no-op (rc=0)
            custom_only = "cameras:\n  front_door:\n    enabled: true\n"
            cfg.write_text(custom_only, encoding="utf-8")
            r4 = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertEqual(cfg.read_text(encoding="utf-8"), custom_only)

            # 4. check-cameras validates presence, enabled state, loopback RTSP routing, and publish-only go2rtc slot
            cfg.write_text(rendered, encoding="utf-8")
            self.assertEqual(cfg_mod.verify_cameras_ready_in_yaml(cfg, ["pixel_ultrawide", "pixel_telephoto"]), [])
            # Missing cameras rejected
            missing_issues = cfg_mod.verify_cameras_ready_in_yaml(cfg, ["pixel_rear", "pixel_front"])
            self.assertEqual(len(missing_issues), 2)
            # Disabled cameras after disable-internal MUST be rejected by check-cameras
            r_dis = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
            self.assertEqual(r_dis.returncode, 10)
            r_chk_dis = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "ultrawide,telephoto", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_chk_dis.returncode, 2)
            self.assertIn("is disabled", r_chk_dis.stderr)
            # External go2rtc source collision rejected by check-cameras
            cfg.write_text(
                "go2rtc:\n  streams:\n    pixel_front: rtsp://external.example.invalid/live\n"
                "cameras:\n  pixel_front:\n    enabled: true\n    ffmpeg:\n      inputs:\n"
                "        - path: rtsp://127.0.0.1:8554/pixel_front\n",
                encoding="utf-8",
            )
            ext_issues = cfg_mod.verify_cameras_ready_in_yaml(cfg, ["pixel_front"])
            self.assertTrue(any("external source" in s for s in ext_issues))
            # Loopback URL appearing only under live.streams (NOT ffmpeg.inputs[].path) must be rejected
            cfg.write_text(
                'go2rtc:\n  streams:\n    pixel_rear: ""\n'
                "cameras:\n  pixel_rear:\n    enabled: true\n"
                "    ffmpeg:\n      inputs:\n        - path: rtsp://external.example.invalid/live\n"
                "    live:\n      streams:\n        main: rtsp://127.0.0.1:8554/pixel_rear\n",
                encoding="utf-8",
            )
            r_live_only = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "rear", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_live_only.returncode, 2)
            self.assertIn("ffmpeg.inputs", r_live_only.stderr)
            # Valid indentless YAML sequences under ffmpeg.inputs and roles must work for check-cameras
            cfg.write_text(
                'go2rtc:\n  streams:\n    pixel_rear: ""\n'
                "cameras:\n  pixel_rear:\n    enabled: true\n"
                "    ffmpeg:\n      inputs:\n"
                "      - roles:\n"
                "        - detect\n"
                "        path: rtsp://127.0.0.1:8554/pixel_rear\n",
                encoding="utf-8",
            )
            r_indentless_in = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "rear", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_indentless_in.returncode, 0, r_indentless_in.stderr)
            # Unquoted key without space after ':' (`- path:rtsp://...`) is a YAML string, NOT a mapping
            cfg.write_text(
                'go2rtc:\n  streams:\n    pixel_rear: ""\n'
                "cameras:\n  pixel_rear:\n    enabled: true\n"
                "    ffmpeg:\n      inputs:\n"
                "        - path:rtsp://127.0.0.1:8554/pixel_rear\n",
                encoding="utf-8",
            )
            r_no_space_colon = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "rear", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_no_space_colon.returncode, 2)
            # External camera reusing reserved name `pixel_rear` with indentless go2rtc source must be preserved
            cfg.write_text(
                "go2rtc:\n  streams:\n    pixel_rear:\n    - rtsp://external.example.invalid/live\n"
                "cameras:\n  pixel_rear:\n    enabled: true\n"
                "    ffmpeg:\n      inputs:\n        - path: rtsp://127.0.0.1:8554/pixel_rear\n"
                "...\n",
                encoding="utf-8",
            )
            r_ext_reserved = subprocess.run(
                [sys.executable, str(CFG_PATH), "disable-internal", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_ext_reserved.returncode, 0, r_ext_reserved.stderr)
            self.assertIn("enabled: true", cfg.read_text(encoding="utf-8"))
            # Unrelated external go2rtc stream with same name must NOT exempt camera whose input points elsewhere
            cfg.write_text(
                "go2rtc:\n  streams:\n    pixel_rear:\n    - rtsp://external.example.invalid/live\n"
                "cameras:\n  pixel_rear:\n    enabled: true\n"
                "    ffmpeg:\n      inputs:\n        - path: rtsp://127.0.0.1:8554/pixel_front\n",
                encoding="utf-8",
            )
            r_ext_mismatch = subprocess.run(
                [sys.executable, str(CFG_PATH), "disable-internal", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_ext_mismatch.returncode, 10, r_ext_mismatch.stderr)
            self.assertIn("enabled: false", cfg.read_text(encoding="utf-8"))
            # Valid YAML document ending with `...` after final `cameras:` block works for both commands
            cfg.write_text(
                'go2rtc:\n  streams:\n    pixel_rear: ""\n'
                "cameras:\n  pixel_rear:\n    enabled: true\n"
                "    ffmpeg:\n      inputs:\n        - path: rtsp://127.0.0.1:8554/pixel_rear\n"
                "...\n",
                encoding="utf-8",
            )
            r_doc_end_chk = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "rear", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_doc_end_chk.returncode, 0, r_doc_end_chk.stderr)
            r_doc_end_dis = subprocess.run(
                [sys.executable, str(CFG_PATH), "disable-internal", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_doc_end_dis.returncode, 10, r_doc_end_dis.stderr)
            self.assertIn("enabled: false", cfg.read_text(encoding="utf-8"))

            # 5. Quoted YAML keys ("cameras", "pixel_cam", "enabled" / single-quoted) disabled in place without duplicate keys
            for q_cfg in (
                '"cameras":\n  "pixel_cam":\n    "enabled": true # keep comment\n    detect:\n      enabled: true\n',
                "'cameras':\n  'pixel_cam':\n    'enabled': True\n",
            ):
                cfg.write_text(q_cfg, encoding="utf-8")
                rq = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
                self.assertEqual(rq.returncode, 10, rq.stderr)
                out_q = cfg.read_text(encoding="utf-8")
                self.assertIn("    enabled: false", out_q)
                if "detect:" in q_cfg:
                    self.assertIn("    detect:\n      enabled: true\n", out_q)
                    self.assertIn("# keep comment", out_q)
                self.assertNotIn('"enabled": true', out_q)
                self.assertNotIn("'enabled': True", out_q)
                rq2 = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
                self.assertEqual(rq2.returncode, 0, rq2.stderr)

            # 6. Inline flow, root JSON, escaped/complex YAML keys, multiline/block-scalar, duplicate keys, or bad quotes fail closed
            for unsupported in (
                "cameras:\n  pixel_cam: {enabled: true}\n",
                '{"cameras": {"pixel_cam": {"enabled": true}}}\n',
                '"camer\\x61s":\n  pixel_cam:\n    enabled: true\n',
                'cameras:\n  "pix\\x65l_cam":\n    enabled: true\n',
                'cameras:\n  pixel_cam:\n    "en\\x61bled": true\n',
                'cameras:\n  pixel_cam:\n    enabled: true\n  porch:\n    "en\\x61bled": true\n',
                "cameras:\n  ? pixel_cam\n  : {enabled: true}\n",
                "cameras:\n  pixel_cam:\n    enabled: |-\n      true\n",
                "cameras:\n  pixel_cam:\n    enabled: >\n      true\n",
                "cameras:\n  pixel_cam:\n    enabled: true\n      continuation\n",
                'cameras:\n  pixel_cam:\n    enabled: "true # still inside the quotes"\n',
                'cameras:\n  pixel_cam:\n    enabled: "true\n',
                'cameras:\n  pixel_cam:\n    enabled: \'true"\n',
                "cameras:\n  pixel_cam:\n    enabled: true\n    enabled: false\n",
                "cameras:\n  pixel_cam:\n    enabled: true\n  pixel_cam:\n    enabled: false\n",
                "go2rtc:\n  streams:\n    porch: \"\"\n    porch: rtsp://cam.example.invalid/live\ncameras:\n  porch:\n    enabled: true\n",
                "go2rtc:\n  streams:\n    porch: \"\"\n    - rtsp://cam.example.invalid/live\ncameras:\n  porch:\n    enabled: true\n",
                "cameras:\n  pixel_cam:\n    enabled: true\n    ffmpeg:\n      inputs:\n        - path:\n            rtsp://127.0.0.1:8554/pixel_cam\n",
                "cameras:\n  pixel_cam:\n    enabled: true\ncameras:\n  other:\n    enabled: true\n",
            ):
                cfg.write_text(unsupported, encoding="utf-8")
                ru = subprocess.run([sys.executable, str(CFG_PATH), "disable-internal", str(cfg)], capture_output=True, text=True)
                self.assertEqual(ru.returncode, 2, f"expected rc=2 for {unsupported!r}, got {ru.returncode}")
                self.assertEqual(cfg.read_text(encoding="utf-8"), unsupported)

            # 7. Verify setup.sh's actual bash control flow aborts with rc=2 before any service stop and rejects multi-cam --camera
            if os.name == "posix":
                block_start = setup_text.index('if [[ "${FORCE_CONFIG}" == "0" && -f "${CONFIG_PATH}" ]]; then\n')
                block_end = setup_text.index("\n# Verify required host tools", block_start)
                reconcile_bash = setup_text[block_start:block_end]
                stop_block_start = setup_text.index("else\n  systemctl disable --now frigate-camera.service")
                self.assertLess(block_start, stop_block_start)

                state_dir = pathlib.Path(td) / "state"
                (state_dir / "config").mkdir(parents=True)
                block_scalar_cfg = "cameras:\n  pixel_cam:\n    enabled: |-\n      true\n"
                cfg_file = state_dir / "config" / "config.yml"
                cfg_file.write_text(block_scalar_cfg, encoding="utf-8")
                marker_file = pathlib.Path(td) / "service_stopped"
                harness = (
                    "set -euo pipefail\n"
                    f"SCRIPT_DIR={REPO_ROOT / 'examples' / 'frigate'}\n"
                    "FORCE_CONFIG=0\n"
                    "ENABLE_CAMERA=0\n"
                    "RTSP_CAMERAS=()\n"
                    f"CONFIG_PATH={cfg_file}\n"
                    "systemctl() { touch " + str(marker_file) + "; }\n"
                    + reconcile_bash
                    + "\nsystemctl disable --now frigate-camera.service\n"
                )
                rb = subprocess.run(["bash", "-c", harness], capture_output=True, text=True)
                self.assertEqual(rb.returncode, 2, rb.stderr)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), block_scalar_cfg)
                self.assertFalse(marker_file.exists())

                # Verify --camera rejects a two-camera list via actual setup.sh arg parsing (with stubbed id=0)
                _fake_bin, env_fake = _make_fake_setup_env(pathlib.Path(td))
                r_single = subprocess.run(
                    ["bash", str(setup_path), "--camera", "rear,front"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_single.returncode, 2)
                self.assertIn("single camera only", r_single.stderr)

    def test_detect_dimension_scaling_and_validation(self) -> None:
        # Stock config.yml ships decoupled exact-4:3 960x720 detection
        stock = (REPO_ROOT / "examples" / "frigate" / "config.yml").read_text(encoding="utf-8")
        self.assertEqual(stock.count("    detect:\n      enabled: true\n      width: 960\n      height: 720\n      fps: 5\n"), 2)

        # Aspect-preserving auto detect scaling across common 4:3, 16:9, <=960, and extreme capture dims
        cases = (
            ((1600, 1200), (960, 720)),
            ((1280, 960), (960, 720)),
            ((2048, 1536), (960, 720)),
            ((4080, 3072), (960, 722)),
            ((1280, 720), (960, 540)),
            ((1920, 1080), (960, 540)),
            ((1366, 768), (960, 540)),
            ((960, 720), (960, 720)),
            ((800, 600), (800, 600)),
            ((640, 480), (640, 480)),
            ((4096, 120), (960, 120)),
        )
        for (cap_w, cap_h), expected in cases:
            with self.subTest(capture=(cap_w, cap_h)):
                got = cfg_mod.default_detect_dimensions(cap_w, cap_h)
                self.assertEqual(got, expected)
                self.assertEqual(got[0] % 2, 0)
                self.assertEqual(got[1] % 2, 0)

        # Explicit detect overrides and validation guardrails
        self.assertEqual(cfg_mod.resolve_detect_dimensions(1600, 1200), (960, 720))
        self.assertEqual(cfg_mod.resolve_detect_dimensions(1600, 1200, 640, 480), (640, 480))
        self.assertEqual(cfg_mod.resolve_detect_dimensions(1600, 1200, 1600, 1200), (1600, 1200))
        for bad_args in (
            (1600, 1200, 640, None),
            (1600, 1200, None, 480),
            (1280, 720, 1600, 720),
            (1280, 720, 960, 722),
            (1600, 1200, 641, 480),
            (1600, 1200, 640, 481),
            (1600, 1200, 158, 120),
            (1600, 1200, 160, 118),
            (1601, 1200, None, None),
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises(ValueError):
                    cfg_mod.resolve_detect_dimensions(*bad_args)

        # render_config_yml defaults to 1600x1200 capture -> 960x720 detect, scales custom capture dims,
        # and honors explicit detect_width / detect_height overrides
        cams = [("pixel_wide", "0.2")]
        rendered_default = cfg_mod.render_config_yml(cams)
        self.assertIn("    detect:\n      enabled: true\n      width: 960\n      height: 720\n      fps: 5\n", rendered_default)

        rendered_720p = cfg_mod.render_config_yml(cams, width=1280, height=720)
        self.assertIn("    detect:\n      enabled: true\n      width: 960\n      height: 540\n      fps: 5\n", rendered_720p)

        rendered_small = cfg_mod.render_config_yml(cams, width=640, height=480)
        self.assertIn("    detect:\n      enabled: true\n      width: 640\n      height: 480\n      fps: 5\n", rendered_small)

        rendered_explicit = cfg_mod.render_config_yml(cams, width=1600, height=1200, detect_width=640, detect_height=480)
        self.assertIn("    detect:\n      enabled: true\n      width: 640\n      height: 480\n      fps: 5\n", rendered_explicit)

        # CLI `frigate_config.py render` end-to-end checks
        with tempfile.TemporaryDirectory() as td:
            out_cfg = pathlib.Path(td) / "config.yml"
            r_def = subprocess.run(
                [sys.executable, str(CFG_PATH), "render", "--cameras", "wide", "-o", str(out_cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_def.returncode, 0, r_def.stderr)
            self.assertIn("width: 960\n      height: 720\n", out_cfg.read_text(encoding="utf-8"))

            r_ovr = subprocess.run(
                [
                    sys.executable,
                    str(CFG_PATH),
                    "render",
                    "--cameras",
                    "wide",
                    "--width",
                    "2048",
                    "--height",
                    "1536",
                    "--detect-width",
                    "1024",
                    "--detect-height",
                    "768",
                    "-o",
                    str(out_cfg),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_ovr.returncode, 0, r_ovr.stderr)
            self.assertIn("width: 1024\n      height: 768\n", out_cfg.read_text(encoding="utf-8"))

            for bad_cli in (
                ["render", "--cameras", "wide", "--detect-width", "640", "-o", str(out_cfg)],
                ["render", "--cameras", "wide", "--detect-width", "1920", "--detect-height", "1080", "-o", str(out_cfg)],
            ):
                r_err = subprocess.run(
                    [sys.executable, str(CFG_PATH), *bad_cli],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_err.returncode, 2, f"expected rc=2 for {bad_cli}")

    def test_check_cameras_warns_on_stale_detect_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = pathlib.Path(td) / "config.yml"
            # Matching 4:3 detect (960x720) for 1600x1200 capture -> zero warnings
            cfg.write_text(cfg_mod.render_config_yml([("pixel_wide", "0.2")]), encoding="utf-8")
            r_ok = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "wide", "--width", "1600", "--height", "1200", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertEqual(r_ok.stderr, "")

            # Legacy 16:9 detect (1280x720) with 1600x1200 capture -> non-fatal warning on stderr
            cfg.write_text(
                cfg_mod.render_config_yml([("pixel_wide", "0.2")], width=1280, height=720, detect_width=1280, detect_height=720),
                encoding="utf-8",
            )
            r_warn = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "wide", "--width", "1600", "--height", "1200", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_warn.returncode, 0, r_warn.stderr)
            self.assertIn("WARNING:", r_warn.stderr)
            self.assertIn("1280x720", r_warn.stderr)
            self.assertIn("960x720", r_warn.stderr)

            # Existing detect exceeding smaller capture -> non-fatal warning on stderr
            r_exceed = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "wide", "--width", "960", "--height", "540", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_exceed.returncode, 0, r_exceed.stderr)
            self.assertIn("exceeding capture", r_exceed.stderr)

            # Non-ASCII digits or huge values in detect: must be skipped silently without failing check-cameras
            cfg.write_text(
                'go2rtc:\n  streams:\n    pixel_wide: ""\n'
                "cameras:\n  pixel_wide:\n    enabled: true\n"
                "    ffmpeg:\n      inputs:\n        - path: rtsp://127.0.0.1:8554/pixel_wide\n"
                "    detect:\n      width: \u00b2\n      height: " + ("9" * 5000) + "\n",
                encoding="utf-8",
            )
            r_weird = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "wide", "--width", "1600", "--height", "1200", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_weird.returncode, 0, r_weird.stderr)
            self.assertEqual(r_weird.stderr, "")

            # Unpaired --width without --height rejected (rc=2)
            r_half = subprocess.run(
                [sys.executable, str(CFG_PATH), "check-cameras", "--cameras", "wide", "--width", "1600", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_half.returncode, 2)

    def test_setup_sh_4x3_defaults_detect_flags_and_render_plumbing(self) -> None:
        setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
        setup_text = setup_path.read_text(encoding="utf-8")

        if os.name != "posix":
            return

        with tempfile.TemporaryDirectory() as td:
            _fake_bin, env_fake = _make_fake_setup_env(pathlib.Path(td))

            r_help = subprocess.run(["bash", str(setup_path), "--help"], capture_output=True, text=True)
            self.assertEqual(r_help.returncode, 0, r_help.stderr)
            self.assertIn("--detect-width", r_help.stdout)
            self.assertIn("--detect-height", r_help.stdout)
            self.assertIn("default: 1600", r_help.stdout)
            self.assertIn("default: 3000000", r_help.stdout)

            for bad_setup_args in (
                ["--cameras", "wide", "--detect-width", "640"],
                ["--cameras", "wide", "--detect-height", "480"],
                ["--no-camera", "--detect-width", "640", "--detect-height", "480"],
                ["--cameras", "wide", "--detect-width", "641", "--detect-height", "480"],
                ["--cameras", "wide", "--detect-width", "07000", "--detect-height", "480"],
                ["--cameras", "wide", "--width", "1280", "--height", "960", "--detect-width", "1600", "--detect-height", "960"],
            ):
                r_bad = subprocess.run(
                    ["bash", str(setup_path), *bad_setup_args],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_bad.returncode, 2, f"expected rc=2 for {bad_setup_args}, err={r_bad.stderr}")

            # Exercise arg normalization, aspect-mismatch warning, existing-config reconciliation,
            # and actual RENDER_ARGS plumbing into frigate_config.py render.
            preflight_end = setup_text.index("# Validate camera selection and build publisher --stream args")
            pf = pathlib.Path(td) / "detect_pf.sh"
            pf.write_text(
                setup_text[:preflight_end]
                + '\necho "OK w=${WIDTH} h=${HEIGHT} dw=${DETECT_WIDTH} dh=${DETECT_HEIGHT} fps=${FPS} br=${BITRATE}"\n',
                encoding="utf-8",
            )
            os.chmod(pf, 0o755)
            r_def_pf = subprocess.run(["bash", str(pf), "--cameras", "wide"], env=env_fake, capture_output=True, text=True)
            self.assertEqual(r_def_pf.returncode, 0, r_def_pf.stderr)
            self.assertIn("OK w=1600 h=1200 dw= dh= fps=10 br=3000000", r_def_pf.stdout)

            r_norm_pf = subprocess.run(
                ["bash", str(pf), "--cameras", "wide", "--detect-width", "0640", "--detect-height", "0480"],
                env=env_fake,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_norm_pf.returncode, 0, r_norm_pf.stderr)
            self.assertIn("OK w=1600 h=1200 dw=640 dh=480 fps=10 br=3000000", r_norm_pf.stdout)
            self.assertEqual(r_norm_pf.stderr, "")

            # Mismatched explicit aspect (16:9 detect on 4:3 capture) warns without failing
            r_aspect_warn = subprocess.run(
                ["bash", str(pf), "--cameras", "wide", "--detect-width", "640", "--detect-height", "360"],
                env=env_fake,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_aspect_warn.returncode, 0, r_aspect_warn.stderr)
            self.assertIn("WARNING:", r_aspect_warn.stderr)
            self.assertIn("aspect ratio differs", r_aspect_warn.stderr)

            # Existing config.yml reconciliation + RENDER_ARGS plumbing harness
            reconcile_start = setup_text.index("# Validate or reconcile an existing config.yml")
            reconcile_end = setup_text.index("\n# Verify required host tools", reconcile_start)
            render_start = setup_text.index('if [[ "${FORCE_CONFIG}" == "1" || ! -f "${CONFIG_PATH}" ]]; then')
            render_end = setup_text.index(
                'if [[ "${DETECTOR}" == "tpu" || "${ENABLE_CAMERA}" == "1" ]]; then\n  echo "=== Preparing Tensor Edge TPU and camera runtimes ==="',
                render_start,
            )

            state_dir = pathlib.Path(td) / "state"
            (state_dir / "config").mkdir(parents=True)
            render_harness = pathlib.Path(td) / "render_harness.sh"
            render_harness.write_text(
                setup_text[:preflight_end]
                .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
                .replace('STATE_DIR="/var/lib/headless-frigate"', f'STATE_DIR="{state_dir}"')
                + "\n"
                + setup_text[reconcile_start:reconcile_end]
                + "\n"
                + setup_text[render_start:render_end],
                encoding="utf-8",
            )
            os.chmod(render_harness, 0o755)
            cfg_file = state_dir / "config" / "config.yml"

            # Fresh render with defaults -> 960x720 detect
            r_fresh = subprocess.run(["bash", str(render_harness), "--cameras", "wide"], env=env_fake, capture_output=True, text=True)
            self.assertEqual(r_fresh.returncode, 0, r_fresh.stderr)
            self.assertIn("width: 960\n      height: 720\n", cfg_file.read_text(encoding="utf-8"))

            # Re-run with explicit --detect-* WITHOUT --force-config -> rejected (rc=2), file preserved
            r_no_force = subprocess.run(
                ["bash", str(render_harness), "--cameras", "wide", "--detect-width", "640", "--detect-height", "480"],
                env=env_fake,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_no_force.returncode, 2, r_no_force.stderr)
            self.assertIn("--force-config", r_no_force.stderr)
            self.assertIn("width: 960\n      height: 720\n", cfg_file.read_text(encoding="utf-8"))

            # Re-run with explicit --detect-* WITH --force-config -> forwards RENDER_ARGS and writes 640x480
            r_force = subprocess.run(
                ["bash", str(render_harness), "--cameras", "wide", "--detect-width", "640", "--detect-height", "480", "--force-config"],
                env=env_fake,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_force.returncode, 0, r_force.stderr)
            self.assertIn("width: 640\n      height: 480\n", cfg_file.read_text(encoding="utf-8"))

            # Existing legacy 1280x720 config without --force-config -> warns on stderr during upgrade
            cfg_file.write_text(
                cfg_mod.render_config_yml([("pixel_wide", "0.2")], width=1280, height=720, detect_width=1280, detect_height=720),
                encoding="utf-8",
            )
            r_upgrade = subprocess.run(["bash", str(render_harness), "--cameras", "wide"], env=env_fake, capture_output=True, text=True)
            self.assertEqual(r_upgrade.returncode, 0, r_upgrade.stderr)
            self.assertIn("WARNING:", r_upgrade.stderr)
            self.assertIn("1280x720", r_upgrade.stderr)
            self.assertIn("960x720", r_upgrade.stderr)

    def test_build_yolo_meta_from_inspect_layouts_and_guards(self) -> None:
        in_u8 = {"name": "images", "shape": [1, 320, 320, 3], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0}
        # 1. Split DistLite (2 outputs: 4ch boxes + 18ch logits, like v2.2 yolov9-s-relu6)
        meta_dist = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [in_u8],
            "outputs": [
                {"name": "PartitionedCall:1", "shape": [1, 2100, 18], "dtype": "int8", "scale": 0.03, "zero_point": 13},
                {"name": "PartitionedCall:0", "shape": [1, 2100, 4], "dtype": "int8", "scale": 0.07, "zero_point": -127},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        self.assertEqual(meta_dist["format"], "headless-tpu-yolo-v1")
        self.assertEqual(meta_dist["layout"], "split_dist")
        self.assertEqual(meta_dist["num_anchors"], 2100)
        self.assertEqual(meta_dist["num_classes"], 18)
        self.assertEqual(meta_dist["boxes"]["name"], "PartitionedCall:0")
        self.assertEqual(meta_dist["scores"]["name"], "PartitionedCall:1")

        # 2. Split DFL (3 outputs: 64ch DFL + 80ch logits + 1ch auxiliary max score)
        meta_dfl = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_u8, "dtype": "int8", "zero_point": -128}],
            "outputs": [
                {"name": "dfl_boxes", "shape": [1, 2100, 64], "dtype": "int8", "scale": 0.1, "zero_point": 0},
                {"name": "cls_logits", "shape": [1, 2100, 80], "dtype": "int8", "scale": 0.05, "zero_point": 0},
                {"name": "max_score", "shape": [1, 2100, 1], "dtype": "int8", "scale": 0.05, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        self.assertEqual(meta_dfl["layout"], "split_dfl")
        self.assertEqual(meta_dfl["reg_max"], 16)
        self.assertEqual(meta_dfl["num_classes"], 80)
        self.assertEqual(len(meta_dfl["outputs"]), 3)

        # 3. Single-tensor standard Ultralytics [1, 84, 2100] (channels-first)
        meta_single = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [in_u8],
            "outputs": [
                {"name": "output0", "shape": [1, 84, 2100], "dtype": "int8", "scale": 0.004, "zero_point": -128},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        self.assertEqual(meta_single["layout"], "single")
        self.assertTrue(meta_single["channels_first"])
        self.assertEqual(meta_single["num_classes"], 80)
        self.assertEqual(meta_single["num_anchors"], 2100)

        # 4. Split 6-tensor per-scale NHWC (box + cls at 40x40, 20x20, 10x10)
        meta_6t = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [in_u8],
            "outputs": [
                {"name": "b32", "shape": [1, 10, 10, 4], "dtype": "int8", "scale": 0.1, "zero_point": -127},
                {"name": "c8", "shape": [1, 40, 40, 18], "dtype": "int8", "scale": 0.03, "zero_point": 0},
                {"name": "b8", "shape": [1, 40, 40, 4], "dtype": "int8", "scale": 0.1, "zero_point": -127},
                {"name": "c32", "shape": [1, 10, 10, 18], "dtype": "int8", "scale": 0.03, "zero_point": 0},
                {"name": "b16", "shape": [1, 20, 20, 4], "dtype": "int8", "scale": 0.1, "zero_point": -127},
                {"name": "c16", "shape": [1, 20, 20, 18], "dtype": "int8", "scale": 0.03, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        self.assertEqual(meta_6t["layout"], "split_6t")
        self.assertEqual(meta_6t["box_mode"], "dist")
        self.assertEqual([o["name"] for o in meta_6t["box_outputs"]], ["b8", "b16", "b32"])
        self.assertEqual([o["name"] for o in meta_6t["score_outputs"]], ["c8", "c16", "c32"])

        # 5. Coral edgetpu-custom-op rejected with actionable message
        with self.assertRaisesRegex(ValueError, "edgetpu-custom-op"):
            bridge_mod.build_yolo_meta_from_inspect({
                "inputs": [in_u8],
                "outputs": [{"name": "out", "shape": [1, 84, 2100], "dtype": "int8"}],
                "has_ssd_postprocess": False,
                "has_edgetpu_custom_op": True,
            })

        # 6. End-to-end NMS ([1, 300, 6]) and anchor-based YOLOv5 ([1, 25200, 85]) rejected (H1)
        with self.assertRaisesRegex(ValueError, "end-to-end NMS"):
            bridge_mod.build_yolo_meta_from_inspect({
                "inputs": [in_u8],
                "outputs": [{"name": "out", "shape": [1, 300, 6], "dtype": "int8"}],
                "has_ssd_postprocess": False,
                "has_edgetpu_custom_op": False,
            })
        with self.assertRaisesRegex(ValueError, "YOLOv5"):
            bridge_mod.build_yolo_meta_from_inspect({
                "inputs": [{**in_u8, "shape": [1, 640, 640, 3]}],
                "outputs": [{"name": "out", "shape": [1, 25200, 85], "dtype": "int8"}],
                "has_ssd_postprocess": False,
                "has_edgetpu_custom_op": False,
            })

        # 7. Generic ":0" suffix alone must NOT disambiguate 4-class split_dist (L1)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            bridge_mod.build_yolo_meta_from_inspect({
                "inputs": [in_u8],
                "outputs": [
                    {"name": "PartitionedCall:0", "shape": [1, 2100, 4], "dtype": "int8", "scale": 0.1, "zero_point": 0},
                    {"name": "PartitionedCall:1", "shape": [1, 2100, 4], "dtype": "int8", "scale": 0.1, "zero_point": 0},
                ],
                "has_ssd_postprocess": False,
                "has_edgetpu_custom_op": False,
            })

        # 8. Ambiguous (64, 4) pair without box/cls name hints rejected in both 2-tensor and 6-tensor (L2)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            bridge_mod.build_yolo_meta_from_inspect({
                "inputs": [in_u8],
                "outputs": [
                    {"name": "out0", "shape": [1, 2100, 64], "dtype": "int8", "scale": 0.1, "zero_point": 0},
                    {"name": "out1", "shape": [1, 2100, 4], "dtype": "int8", "scale": 0.1, "zero_point": 0},
                ],
                "has_ssd_postprocess": False,
                "has_edgetpu_custom_op": False,
            })
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            bridge_mod.build_yolo_meta_from_inspect({
                "inputs": [in_u8],
                "outputs": [
                    {"name": "a8", "shape": [1, 40, 40, 64], "dtype": "int8"},
                    {"name": "b8", "shape": [1, 40, 40, 4], "dtype": "int8"},
                    {"name": "a16", "shape": [1, 20, 20, 64], "dtype": "int8"},
                    {"name": "b16", "shape": [1, 20, 20, 4], "dtype": "int8"},
                    {"name": "a32", "shape": [1, 10, 10, 64], "dtype": "int8"},
                    {"name": "b32", "shape": [1, 10, 10, 4], "dtype": "int8"},
                ],
                "has_ssd_postprocess": False,
                "has_edgetpu_custom_op": False,
            })

        # 9. Non-standard int8 input quantization emits warning (M3)
        meta_warn = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{"name": "in", "shape": [1, 320, 320, 3], "dtype": "int8", "scale": 1.0 / 255.0, "zero_point": -80}],
            "outputs": [
                {"name": "boxes", "shape": [1, 2100, 4], "dtype": "int8", "scale": 0.1, "zero_point": -128},
                {"name": "scores", "shape": [1, 2100, 18], "dtype": "int8", "scale": 0.03, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        self.assertIn("input_quant_warning", meta_warn)
        self.assertNotIn("input_quant_warning", meta_dfl)

    def test_yolo_decoder_split_dist_dfl_6t_and_single_numpy_python_parity(self) -> None:
        # Use compact 32x32 input -> strides (8, 16, 32) -> 4x4 + 2x2 + 1x1 = 21 anchors
        in_spec = {"name": "in", "shape": [1, 32, 32, 3], "dtype": "int8", "scale": 1.0 / 255.0, "zero_point": -128}
        n_anc = 21
        nc = 5

        def _assert_parity(dec: bridge_mod.YoloDecoder, raw_outs: list[bytes]) -> list[tuple[float, ...]]:
            py_b = dec._decode_python(raw_outs)
            self.assertEqual(len(py_b), bridge_mod.FRIGATE_OUTPUT_BYTES)
            rows_py = [struct.unpack_from("<6f", py_b, i * 24) for i in range(20)]
            if bridge_mod.np is not None:
                np_b = dec._decode_numpy(raw_outs)
                rows_np = [struct.unpack_from("<6f", np_b, i * 24) for i in range(20)]
                for rp, rn in zip(rows_py, rows_np):
                    for a, b in zip(rp, rn):
                        self.assertAlmostEqual(a, b, places=4)
            return rows_py

        # 1. split_dist: anchor 20 is stride 32, center (0.5, 0.5) -> LTRB = (0.25, 0.25, 0.25, 0.25) -> [0.25, 0.25, 0.75, 0.75]
        # Quantized int8: boxes scale=0.25, zp=0 -> q=1 => 0.25; scores scale=0.5, zp=0 -> q=6 => logit 3.0 -> sigmoid ~0.9526
        dist_meta = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [in_spec],
            "outputs": [
                {"name": "boxes", "shape": [1, n_anc, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "scores", "shape": [1, n_anc, nc], "dtype": "int8", "scale": 0.5, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        dec_dist = bridge_mod.decoder_from_meta(dist_meta, score_threshold=0.2, iou_threshold=0.5)
        self.assertIsInstance(dec_dist, bridge_mod.YoloDecoder)
        # Verify uint8 -> int8 XOR-128 conversion on input
        self.assertEqual(dec_dist.prepare_input_bytes(bytes([0, 128, 255]), "uint8"), bytes([128, 0, 127]))
        self.assertEqual(dec_dist.prepare_input_bytes(bytes([128, 0, 127]), "int8"), bytes([128, 0, 127]))

        b_vals = [0] * (n_anc * 4)
        b_vals[20 * 4 : 20 * 4 + 4] = [1, 1, 1, 1]  # 0.25 stride units on all 4 sides
        s_vals = [-10] * (n_anc * nc)  # logit -5.0 -> prob 0.0067
        s_vals[20 * nc + 2] = 6        # cls 2, logit 3.0 -> prob 0.95257
        rows = _assert_parity(dec_dist, [struct.pack(f"<{len(b_vals)}b", *b_vals), struct.pack(f"<{len(s_vals)}b", *s_vals)])
        self.assertEqual(int(rows[0][0]), 2)
        self.assertAlmostEqual(rows[0][1], 1.0 / (1.0 + math.exp(-3.0)), places=4)
        self.assertAlmostEqual(rows[0][2], 0.25, places=4)
        self.assertAlmostEqual(rows[0][3], 0.25, places=4)
        self.assertAlmostEqual(rows[0][4], 0.75, places=4)
        self.assertAlmostEqual(rows[0][5], 0.75, places=4)
        self.assertEqual(rows[1], (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

        # 2. split_dfl: anchor 20 stride 32, put massive logit on bin 1 for l,t,r,b? Use bin 0 -> 0.0, or bin 1 on stride 8!
        # Anchor 5 is stride 8 grid (x=1, y=1) -> center (1.5, 1.5); bin 1 -> dist=1.0 -> (0.5..2.5)*8/32 = [0.125, 0.125, 0.625, 0.625]
        dfl_meta = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_spec, "dtype": "uint8", "zero_point": 0}],
            "outputs": [
                {"name": "dfl", "shape": [1, n_anc, 64], "dtype": "int8", "scale": 1.0, "zero_point": 0},
                {"name": "cls", "shape": [1, n_anc, nc], "dtype": "int8", "scale": 0.5, "zero_point": 0},
                {"name": "maxs", "shape": [1, n_anc, 1], "dtype": "int8", "scale": 0.5, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        dec_dfl = bridge_mod.decoder_from_meta(dfl_meta, score_threshold=0.2, iou_threshold=0.5)
        dfl_vals = [-20] * (n_anc * 64)
        for side in range(4):
            dfl_vals[5 * 64 + side * 16 + 1] = 20  # sharp peak on bin 1 -> distance 1.0
        s_dfl = [-10] * (n_anc * nc)
        s_dfl[5 * nc + 3] = 4  # cls 3, logit 2.0 -> prob ~0.8808
        rows_dfl = _assert_parity(
            dec_dfl,
            [struct.pack(f"<{len(dfl_vals)}b", *dfl_vals), struct.pack(f"<{len(s_dfl)}b", *s_dfl), bytes(n_anc)],
        )
        self.assertEqual(int(rows_dfl[0][0]), 3)
        self.assertAlmostEqual(rows_dfl[0][1], 1.0 / (1.0 + math.exp(-2.0)), places=4)
        self.assertAlmostEqual(rows_dfl[0][2], 0.125, places=4)
        self.assertAlmostEqual(rows_dfl[0][3], 0.125, places=4)
        self.assertAlmostEqual(rows_dfl[0][4], 0.625, places=4)
        self.assertAlmostEqual(rows_dfl[0][5], 0.625, places=4)

        # 3. split_6t (3 box scales + 3 cls scales)
        meta_6t = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_spec, "dtype": "uint8", "zero_point": 0}],
            "outputs": [
                {"name": "b8", "shape": [1, 4, 4, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "b16", "shape": [1, 2, 2, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "b32", "shape": [1, 1, 1, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "c8", "shape": [1, 4, 4, nc], "dtype": "int8", "scale": 0.5, "zero_point": 0},
                {"name": "c16", "shape": [1, 2, 2, nc], "dtype": "int8", "scale": 0.5, "zero_point": 0},
                {"name": "c32", "shape": [1, 1, 1, nc], "dtype": "int8", "scale": 0.5, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        dec_6t = bridge_mod.decoder_from_meta(meta_6t, score_threshold=0.2, iou_threshold=0.5)
        rows_6t = _assert_parity(
            dec_6t,
            [
                struct.pack("<64b", *([0] * 64)),
                struct.pack("<16b", *([0] * 16)),
                struct.pack("<4b", 1, 1, 1, 1),
                struct.pack(f"<{16 * nc}b", *([-10] * (16 * nc))),
                struct.pack(f"<{4 * nc}b", *([-10] * (4 * nc))),
                struct.pack(f"<{nc}b", -10, -10, 6, -10, -10),
            ],
        )
        self.assertEqual(int(rows_6t[0][0]), 2)
        self.assertAlmostEqual(rows_6t[0][2], 0.25, places=4)
        self.assertAlmostEqual(rows_6t[0][4], 0.75, places=4)

        # 4. single-tensor [1, 4+C, N] with pixel coords + overlapping box suppressed by NMS
        single_meta = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_spec, "dtype": "uint8", "zero_point": 0}],
            "outputs": [
                {"name": "output0", "shape": [1, 4 + nc, n_anc], "dtype": "float32", "scale": 1.0, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        dec_single = bridge_mod.decoder_from_meta(single_meta, score_threshold=0.2, iou_threshold=0.5)
        grid = [0.0] * ((4 + nc) * n_anc)
        # Anchor 0: pixel box cx=16, cy=16, w=16, h=16 -> [0.25, 0.25, 0.75, 0.75], cls 1 score 0.90
        grid[0 * n_anc + 0] = 16.0
        grid[1 * n_anc + 0] = 16.0
        grid[2 * n_anc + 0] = 16.0
        grid[3 * n_anc + 0] = 16.0
        grid[(4 + 1) * n_anc + 0] = 0.90
        # Anchor 1: overlapping cls 1 score 0.70 -> suppressed by NMS
        grid[0 * n_anc + 1] = 16.5
        grid[1 * n_anc + 1] = 16.5
        grid[2 * n_anc + 1] = 16.0
        grid[3 * n_anc + 1] = 16.0
        grid[(4 + 1) * n_anc + 1] = 0.70
        rows_s = _assert_parity(dec_single, [struct.pack(f"<{len(grid)}f", *grid)])
        self.assertEqual(int(rows_s[0][0]), 1)
        self.assertAlmostEqual(rows_s[0][1], 0.90, places=4)
        self.assertAlmostEqual(rows_s[0][2], 0.25, places=4)
        self.assertAlmostEqual(rows_s[0][3], 0.25, places=4)
        self.assertAlmostEqual(rows_s[0][4], 0.75, places=4)
        self.assertAlmostEqual(rows_s[0][5], 0.75, places=4)
        self.assertEqual(rows_s[1], (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

        # 5. Pure-Python XOR-128 input conversion fallback matches NumPy byte-for-byte
        sample_rgb = bytes(range(256))
        np_xored = bridge_mod._prepare_quant_input_bytes(sample_rgb, "uint8", "int8")
        with mock.patch.object(bridge_mod, "np", None):
            py_xored = bridge_mod._prepare_quant_input_bytes(sample_rgb, "uint8", "int8")
        self.assertEqual(py_xored, np_xored)
        self.assertEqual(py_xored[0], 128)
        self.assertEqual(py_xored[128], 0)
        self.assertEqual(py_xored[255], 127)

        # 6. Split heads with probability outputs [0, 1] (H2): all-zero scores must yield 0 detections, NOT 20x 0.5!
        prob_meta = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_spec, "dtype": "uint8", "zero_point": 0}],
            "outputs": [
                {"name": "boxes", "shape": [1, n_anc, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "cls_probs", "shape": [1, n_anc, nc], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        dec_prob = bridge_mod.decoder_from_meta(prob_meta, score_threshold=0.10, iou_threshold=0.5)
        self.assertTrue(dec_prob._scores_are_probs)
        zero_boxes = struct.pack(f"<{n_anc * 4}b", *([1] * (n_anc * 4)))
        zero_probs = bytes(n_anc * nc)  # all 0.0
        rows_zero = _assert_parity(dec_prob, [zero_boxes, zero_probs])
        self.assertEqual(rows_zero[0], (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

        # High probability on anchor 20, cls 4 -> q=204 => 204/255 = 0.80 exact (not sigmoid(0.80)!)
        one_prob = bytearray(n_anc * nc)
        one_prob[20 * nc + 4] = 204
        rows_prob = _assert_parity(dec_prob, [struct.pack(f"<{len(b_vals)}b", *b_vals), bytes(one_prob)])
        self.assertEqual(int(rows_prob[0][0]), 4)
        self.assertAlmostEqual(rows_prob[0][1], 204.0 / 255.0, places=4)
        self.assertEqual(rows_prob[1], (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

        # Same probability handling on split_6t
        meta_6t_prob = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_spec, "dtype": "uint8", "zero_point": 0}],
            "outputs": [
                {"name": "b8", "shape": [1, 4, 4, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "b16", "shape": [1, 2, 2, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "b32", "shape": [1, 1, 1, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "c8", "shape": [1, 4, 4, nc], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0},
                {"name": "c16", "shape": [1, 2, 2, nc], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0},
                {"name": "c32", "shape": [1, 1, 1, nc], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        dec_6t_prob = bridge_mod.decoder_from_meta(meta_6t_prob, score_threshold=0.10, iou_threshold=0.5)
        self.assertTrue(dec_6t_prob._scores_are_probs)
        rows_6t_zero = _assert_parity(
            dec_6t_prob,
            [
                struct.pack("<64b", *([1] * 64)),
                struct.pack("<16b", *([1] * 16)),
                struct.pack("<4b", 1, 1, 1, 1),
                bytes(16 * nc),
                bytes(4 * nc),
                bytes(nc),
            ],
        )
        self.assertEqual(rows_6t_zero[0], (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

        # 7. Split head with explicit objectness tensor (H3): score = prob(obj) * prob(cls)
        obj_meta = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_spec, "dtype": "uint8", "zero_point": 0}],
            "outputs": [
                {"name": "boxes", "shape": [1, n_anc, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "cls_probs", "shape": [1, n_anc, nc], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0},
                {"name": "objectness", "shape": [1, n_anc, 1], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        self.assertIn("objectness", obj_meta)
        dec_obj = bridge_mod.decoder_from_meta(obj_meta, score_threshold=0.20, iou_threshold=0.5)
        obj_bytes = bytearray(n_anc)
        obj_bytes[20] = 128  # ~0.5020 * 0.80 = ~0.4016 (passes 0.20)
        one_prob_obj = bytearray(one_prob)
        one_prob_obj[0 * nc + 1] = 230  # high cls prob ~0.90 on anchor 0, but obj_bytes[0] == 0 -> suppressed!
        rows_obj = _assert_parity(
            dec_obj,
            [struct.pack(f"<{len(b_vals)}b", *b_vals), bytes(one_prob_obj), bytes(obj_bytes)],
        )
        self.assertEqual(int(rows_obj[0][0]), 4)
        self.assertAlmostEqual(rows_obj[0][1], (204.0 / 255.0) * (128.0 / 255.0), places=4)
        self.assertEqual(rows_obj[1], (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

        # 8. Channels-first split_dist ([1, 4, N] and [1, C, N]) parity test
        cf_meta = bridge_mod.build_yolo_meta_from_inspect({
            "inputs": [{**in_spec, "dtype": "uint8", "zero_point": 0}],
            "outputs": [
                {"name": "boxes", "shape": [1, 4, n_anc], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                {"name": "scores", "shape": [1, nc, n_anc], "dtype": "int8", "scale": 0.5, "zero_point": 0},
            ],
            "has_ssd_postprocess": False,
            "has_edgetpu_custom_op": False,
        })
        self.assertTrue(cf_meta["boxes"]["channels_first"])
        self.assertTrue(cf_meta["scores"]["channels_first"])
        dec_cf = bridge_mod.decoder_from_meta(cf_meta, score_threshold=0.2, iou_threshold=0.5)
        b_cf = [0] * (4 * n_anc)
        for ch_i in range(4):
            b_cf[ch_i * n_anc + 20] = 1
        s_cf = [-10] * (nc * n_anc)
        s_cf[2 * n_anc + 20] = 6
        rows_cf = _assert_parity(dec_cf, [struct.pack(f"<{len(b_cf)}b", *b_cf), struct.pack(f"<{len(s_cf)}b", *s_cf)])
        self.assertEqual(int(rows_cf[0][0]), 2)
        self.assertAlmostEqual(rows_cf[0][1], 1.0 / (1.0 + math.exp(-3.0)), places=4)
        self.assertAlmostEqual(rows_cf[0][2], 0.25, places=4)
        self.assertAlmostEqual(rows_cf[0][4], 0.75, places=4)

    def test_tpu_serve_client_match_outputs_multi_and_shuffled(self) -> None:
        # 3-output shuffled with renamed outputs
        rt3 = [
            {"name": "darwinn_0", "bytes": 21},
            {"name": "darwinn_1", "bytes": 105},
            {"name": "darwinn_2", "bytes": 84},
        ]
        sizes3, map3 = bridge_mod.TpuServeClient._match_outputs(
            rt3, [("boxes", 84), ("scores", 105), ("obj", 21)]
        )
        self.assertEqual(sizes3, [21, 105, 84])
        self.assertEqual(map3, [2, 1, 0])

        # 6-output shuffled with missing names (unique byte sizes across 3 scales x 2 heads)
        rt6 = [
            {"name": "", "bytes": 18},   # c32 (1x1x18)
            {"name": "", "bytes": 16},   # b16 (2x2x4)
            {"name": "", "bytes": 288},  # c8  (4x4x18)
            {"name": "", "bytes": 4},    # b32 (1x1x4)
            {"name": "", "bytes": 72},   # c16 (2x2x18)
            {"name": "", "bytes": 64},   # b8  (4x4x4)
        ]
        exp6 = [("b8", 64), ("b16", 16), ("b32", 4), ("c8", 288), ("c16", 72), ("c32", 18)]
        _, map6 = bridge_mod.TpuServeClient._match_outputs(rt6, exp6)
        self.assertEqual(map6, [5, 1, 3, 2, 4, 0])

        # Equal byte sizes where Pass 1 matches one by name and Pass 2 resolves the remaining one (L3)
        rt_eq = [
            {"name": "renamed_a", "bytes": 84},
            {"name": "exact_b", "bytes": 84},
        ]
        _, map_eq = bridge_mod.TpuServeClient._match_outputs(rt_eq, [("orig_a", 84), ("exact_b", 84)])
        self.assertEqual(map_eq, [0, 1])

    def test_compile_model_on_device_routes_yolo_vs_ssd_and_hot_swap(self) -> None:
        # Verify compile_model_on_device skips strip-ssd for YOLO and uses it for SSD
        with tempfile.TemporaryDirectory() as td:
            cache_dir = pathlib.Path(td)
            calls: list[str] = []

            def fake_run(cmd, **_kwargs):
                subcmd = cmd[2]
                calls.append(subcmd)
                if subcmd == "inspect":
                    meta_out = pathlib.Path(cmd[cmd.index("--meta") + 1])
                    meta_out.write_text(json.dumps({
                        "format": "headless-tpu-tflite-v1",
                        "inputs": [{"name": "in", "shape": [1, 32, 32, 3], "dtype": "uint8", "scale": 1.0 / 255.0, "zero_point": 0}],
                        "outputs": [
                            {"name": "PartitionedCall:1", "shape": [1, 21, 5], "dtype": "int8", "scale": 0.5, "zero_point": 0},
                            {"name": "PartitionedCall:0", "shape": [1, 21, 4], "dtype": "int8", "scale": 0.25, "zero_point": 0},
                        ],
                        "has_ssd_postprocess": False,
                        "has_edgetpu_custom_op": False,
                    }), encoding="utf-8")
                elif subcmd == "compile":
                    pathlib.Path(cmd[4]).write_bytes(b"DGC_YOLO")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(bridge_mod.subprocess, "run", side_effect=fake_run):
                dgc_p, meta_p = bridge_mod.compile_model_on_device(b"TFL3YOLO", "yolov9_v22.tflite", cache_dir)
            self.assertEqual(calls, ["inspect", "compile"])
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            self.assertEqual(meta["format"], "headless-tpu-yolo-v1")
            self.assertEqual(meta["layout"], "split_dist")
            self.assertTrue(dgc_p.is_file())

            # Verify SSD inspect routes through inspect -> strip-ssd -> compile
            ssd_calls: list[str] = []

            def fake_run_ssd(cmd, **_kwargs):
                subcmd = cmd[2]
                ssd_calls.append(subcmd)
                if subcmd == "inspect":
                    meta_out = pathlib.Path(cmd[cmd.index("--meta") + 1])
                    meta_out.write_text(json.dumps({
                        "format": "headless-tpu-tflite-v1",
                        "inputs": [{"name": "in", "shape": [1, 4, 4, 3], "dtype": "uint8", "scale": 1.0, "zero_point": 0}],
                        "outputs": [],
                        "has_ssd_postprocess": True,
                        "has_edgetpu_custom_op": False,
                    }), encoding="utf-8")
                elif subcmd == "strip-ssd":
                    pathlib.Path(cmd[4]).write_bytes(b"STRIPPED_SSD")
                    meta_out = pathlib.Path(cmd[cmd.index("--meta") + 1])
                    meta_out.write_text(json.dumps(_sample_ssd_meta()), encoding="utf-8")
                elif subcmd == "compile":
                    pathlib.Path(cmd[4]).write_bytes(b"DGC_SSD_COMPILED")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(bridge_mod.subprocess, "run", side_effect=fake_run_ssd):
                ssd_dgc_p, ssd_meta_p = bridge_mod.compile_model_on_device(b"TFL3SSD", "mobiledet_ssd.tflite", cache_dir)
            self.assertEqual(ssd_calls, ["inspect", "strip-ssd", "compile"])
            self.assertTrue(ssd_dgc_p.is_file())
            self.assertTrue(ssd_meta_p.is_file())

            # Verify hot-swap on model_request: switching from cpu_model.tflite -> yolov9_v22.tflite loads cached YOLO
            ssd_meta = _sample_ssd_meta()
            (cache_dir / "cpu_model.dgc").write_bytes(b"DGC_SSD")
            (cache_dir / "cpu_model.json").write_text(json.dumps(ssd_meta), encoding="utf-8")
            (cache_dir / "broken.dgc").write_bytes(b"DGC_BROKEN")
            (cache_dir / "broken.json").write_text(json.dumps(ssd_meta), encoding="utf-8")
            created: list[tuple[str, str]] = []

            def fake_factory(dgc_path, dec):
                if dgc_path.name == "broken.dgc":
                    raise RuntimeError("simulated TPU worker startup failure")
                created.append((dgc_path.name, type(dec).__name__))
                return _FakeTpuClient(bytes(12), bytes(15))

            br = bridge_mod.FrigateZmqBridge(cache_dir=cache_dir, client_factory=fake_factory)
            try:
                r1 = br.handle_frames([json.dumps({"model_request": True, "model_name": "cpu_model.tflite"}).encode()])
                self.assertEqual(json.loads(r1[0]), {"model_available": True, "model_loaded": True})
                self.assertIsInstance(br.decoder, bridge_mod.SsdDecoder)

                # Now request yolov9_v22.tflite -> hot-swaps to YoloDecoder from cache!
                r2 = br.handle_frames([json.dumps({"model_request": True, "model_name": "yolov9_v22.tflite"}).encode()])
                self.assertEqual(json.loads(r2[0]), {"model_available": True, "model_loaded": True})
                self.assertIsInstance(br.decoder, bridge_mod.YoloDecoder)
                active_client_before_fail = br.client

                # Failed hot-swap rolls back cleanly: active client and loaded_model_name stay on yolov9_v22.tflite
                r_fail = br.handle_frames([json.dumps({"model_request": True, "model_name": "broken.tflite"}).encode()])
                self.assertEqual(json.loads(r_fail[0]), {"model_available": False, "model_loaded": False})
                self.assertIs(br.client, active_client_before_fail)
                self.assertEqual(br.loaded_model_name, "yolov9_v22.tflite")
                self.assertFalse(active_client_before_fail.stopped)

                # Requesting an uncached new model returns model_available=False so Frigate uploads it!
                r3 = br.handle_frames([json.dumps({"model_request": True, "model_name": "brand_new.tflite"}).encode()])
                self.assertEqual(json.loads(r3[0]), {"model_available": False, "model_loaded": False})
                self.assertEqual(created, [("cpu_model.dgc", "SsdDecoder"), ("yolov9_v22.dgc", "YoloDecoder")])
            finally:
                br.close()

    def test_non_gs101_detectors_rtsp_cameras_and_setup_capability_gating(self) -> None:
        # 1. CPU detector rendering: built-in TFLite cpu1 with configurable num_threads, no ZMQ TPU detector
        cpu_cfg = cfg_mod.render_config_yml(
            [],
            rtsp_cameras=[("front", "rtsp://user:pass@192.168.1.50:554/stream1")],
            detector="cpu",
            cpu_threads=6,
        )
        self.assertIn("detectors:\n  cpu1:\n    type: cpu\n    num_threads: 6\n", cpu_cfg)
        self.assertIn("path: /cpu_model.tflite\n", cpu_cfg)
        self.assertIn('  "front":\n', cpu_cfg)
        self.assertIn('path: "rtsp://user:pass@192.168.1.50:554/stream1"\n', cpu_cfg)
        self.assertNotIn("tensor_tpu", cpu_cfg)
        self.assertNotIn("zmq_detector", cpu_cfg)

        # 1b. YAML-ambiguous camera names (`true`, `True`, `yes`, `null`) and URLs with trailing
        # colons or fragments must be quoted so PyYAML round-trips every camera and URL verbatim.
        import yaml

        ambig_ext = cfg_mod.render_config_yml(
            [],
            rtsp_cameras=[
                ("true", "rtsp://cam1.example.invalid:554/s1"),
                ("True", "rtsp://cam2.example.invalid:554/s2"),
                ("yes", "rtsp://cam3.example.invalid/live:"),
                ("null", "rtsp://cam4.example.invalid:554/s4#frag"),
            ],
            detector="cpu",
        )
        parsed_ext = yaml.safe_load(ambig_ext)
        self.assertEqual(set(parsed_ext["cameras"].keys()), {"true", "True", "yes", "null"})
        for k in parsed_ext["cameras"]:
            self.assertIsInstance(k, str)
        self.assertEqual(
            parsed_ext["cameras"]["true"]["ffmpeg"]["inputs"][0]["path"],
            "rtsp://cam1.example.invalid:554/s1",
        )
        self.assertEqual(
            parsed_ext["cameras"]["True"]["ffmpeg"]["inputs"][0]["path"],
            "rtsp://cam2.example.invalid:554/s2",
        )
        self.assertEqual(
            parsed_ext["cameras"]["yes"]["ffmpeg"]["inputs"][0]["path"],
            "rtsp://cam3.example.invalid/live:",
        )
        self.assertEqual(
            parsed_ext["cameras"]["null"]["ffmpeg"]["inputs"][0]["path"],
            "rtsp://cam4.example.invalid:554/s4#frag",
        )

        # CLI --rtsp-camera with trailing colon round-trips through PyYAML cleanly
        colon_pairs = cfg_mod.resolve_rtsp_cameras(["yard=rtsp://camera.invalid/live:"])
        colon_yml = cfg_mod.render_config_yml([], rtsp_cameras=colon_pairs, detector="cpu")
        parsed_colon = yaml.safe_load(colon_yml)
        self.assertEqual(
            parsed_colon["cameras"]["yard"]["ffmpeg"]["inputs"][0]["path"],
            "rtsp://camera.invalid/live:",
        )

        # DEL (U+007F) and YAML-forbidden control characters must be rejected in BOTH
        # resolve_rtsp_cameras and render_config_yml.
        for bad_url in (
            "rtsp://camera.invalid/live\x7f",
            "rtsp://camera.invalid/live\x00",
            "rtsp://camera.invalid/live\x07",
            "rtsp://camera.invalid/live\x85",
            "rtsp://camera.invalid/live\x9f",
        ):
            with self.assertRaises(ValueError):
                cfg_mod.resolve_rtsp_cameras([f"yard={bad_url}"])
            with self.assertRaises(ValueError):
                cfg_mod.render_config_yml([], rtsp_cameras=[("yard", bad_url)], detector="cpu")

        # Control-character error MUST NOT echo camera credentials to stderr
        r_ctrl_cred = subprocess.run(
            [
                sys.executable,
                str(CFG_PATH),
                "resolve-rtsp",
                "--rtsp-camera",
                "front=rtsp://demo:dummy-secret@camera/live\x7f",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r_ctrl_cred.returncode, 0)
        self.assertNotIn("dummy-secret", r_ctrl_cred.stderr)
        self.assertNotIn("dummy-secret", r_ctrl_cred.stdout)

        ambig_int = cfg_mod.render_config_yml(
            [("true", "0.3"), ("True", "0.4")],
            detector="tpu",
        )
        parsed_int = yaml.safe_load(ambig_int)
        self.assertEqual(set(parsed_int["go2rtc"]["streams"].keys()), {"true", "True"})
        self.assertEqual(set(parsed_int["cameras"].keys()), {"true", "True"})
        for k in (*parsed_int["go2rtc"]["streams"].keys(), *parsed_int["cameras"].keys()):
            self.assertIsInstance(k, str)

        # 2. ONNX detector rendering: standard Frigate onnx detector block, no ZMQ TPU detector
        onnx_cfg = cfg_mod.render_config_yml([], detector="onnx")
        self.assertIn("detectors:\n  onnx:\n    type: onnx\n", onnx_cfg)
        self.assertNotIn("tensor_tpu", onnx_cfg)
        self.assertNotIn("zmq_detector", onnx_cfg)
        self.assertNotIn("\nmodel:\n  path: /cpu_model.tflite\n", onnx_cfg)

        # 3. CPU thread bounds & detector validation
        for bad_threads in (0, -1, 33, True):
            with self.assertRaises(ValueError):
                cfg_mod.render_config_yml([], detector="cpu", cpu_threads=bad_threads)
        with self.assertRaises(ValueError):
            cfg_mod.render_config_yml([], detector="bogus")

        # 4. External RTSP camera validation & CLI render
        self.assertEqual(
            cfg_mod.resolve_rtsp_cameras(
                [
                    "front=rtsp://192.168.1.50:554/stream1",
                    "yard=rtsps://cam.lan:322/live",
                ]
            ),
            [
                ("front", "rtsp://192.168.1.50:554/stream1"),
                ("yard", "rtsps://cam.lan:322/live"),
            ],
        )
        for bad_rtsp in (
            ["missing_equals"],
            ["1bad=rtsp://cam/stream"],
            ["front=http://cam/stream"],
            ["front=rtsp:///missing-host"],
            ["front=rtsp://cam/stream", "front=rtsp://cam2/stream"],
        ):
            with self.assertRaises(ValueError):
                cfg_mod.resolve_rtsp_cameras(bad_rtsp)

        with tempfile.TemporaryDirectory() as td:
            out_cpu = pathlib.Path(td) / "cpu.yml"
            r_cpu = subprocess.run(
                [
                    sys.executable,
                    str(CFG_PATH),
                    "render",
                    "--detector",
                    "cpu",
                    "--cpu-threads",
                    "8",
                    "--rtsp-camera",
                    "front=rtsp://192.168.1.50:554/stream1",
                    "-o",
                    str(out_cpu),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_cpu.returncode, 0, r_cpu.stderr)
            cpu_text = out_cpu.read_text(encoding="utf-8")
            self.assertIn("type: cpu\n    num_threads: 8\n", cpu_text)
            self.assertIn("rtsp://192.168.1.50:554/stream1", cpu_text)
            self.assertNotIn("zmq_detector", cpu_text)

            out_onnx = pathlib.Path(td) / "onnx.yml"
            r_onnx = subprocess.run(
                [sys.executable, str(CFG_PATH), "render", "--detector", "onnx", "-o", str(out_onnx)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_onnx.returncode, 0, r_onnx.stderr)
            self.assertIn("detectors:\n  onnx:\n    type: onnx\n", out_onnx.read_text(encoding="utf-8"))

            r_bad_threads = subprocess.run(
                [sys.executable, str(CFG_PATH), "render", "--detector", "cpu", "--cpu-threads", "64", "-o", str(out_cpu)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_bad_threads.returncode, 2)

            if os.name == "posix":
                setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
                # Syntax check on setup.sh
                r_syn = subprocess.run(["bash", "-n", str(setup_path)], capture_output=True, text=True)
                self.assertEqual(r_syn.returncode, 0, r_syn.stderr)

                setup_text = setup_path.read_text(encoding="utf-8")
                fake_bin, env_pdx = _make_fake_setup_env(pathlib.Path(td), force_tpu="0", force_camera="0")

                # Explicit --detector tpu without /dev/abrolhos fails early suggesting --detector cpu
                r_tpu_err = subprocess.run(
                    ["bash", str(setup_path), "--no-camera", "--detector", "tpu"],
                    env=env_pdx,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_tpu_err.returncode, 2)
                self.assertIn("--detector cpu", r_tpu_err.stderr)

                # Explicit --cameras on non-GS101 fails early pointing to --no-camera + external RTSP
                r_cam_err = subprocess.run(
                    ["bash", str(setup_path), "--cameras", "wide"],
                    env=env_pdx,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_cam_err.returncode, 2)
                self.assertIn("--no-camera", r_cam_err.stderr)

                # Omitting both --cameras and --no-camera on non-GS101 auto-enables --no-camera + cpu detector
                preflight_end = setup_text.index("# Verify required host tools")
                auto_pf = pathlib.Path(td) / "auto_pf.sh"
                auto_pf.write_text(
                    setup_text[:preflight_end]
                    .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
                    .replace('STATE_DIR="/var/lib/headless-frigate"', f'STATE_DIR="{pathlib.Path(td) / "state_auto"}"')
                    + '\necho "AUTO_OK det=${DETECTOR} threads=${CPU_THREADS} cam=${ENABLE_CAMERA}"\n',
                    encoding="utf-8",
                )
                os.chmod(auto_pf, 0o755)
                r_auto = subprocess.run(["bash", str(auto_pf)], env=env_pdx, capture_output=True, text=True)
                self.assertEqual(r_auto.returncode, 0, r_auto.stderr)
                self.assertIn("No Tensor Edge TPU detected; using multi-core CPU detector (4 threads)", r_auto.stdout)
                self.assertIn("automatically enabling --no-camera mode", r_auto.stdout)
                self.assertIn("AUTO_OK det=cpu threads=4 cam=0", r_auto.stdout)

                # End-to-end non-GS101 setup.sh execution without tpu-ctl/camera-ctl/mfc-encode or apt-get
                h_pdx = _make_sandboxed_setup_harness(
                    pathlib.Path(td), setup_text, prefix="pdx", fake_bin=fake_bin, env=env_pdx, mark_apt=True
                )
                state_dir = h_pdx["state_dir"]
                run_dir = h_pdx["run_dir"]
                svc_log = h_pdx["svc_log"]
                apt_marker = h_pdx["apt_marker"]
                pdx_setup = h_pdx["setup"]
                r_pdx = subprocess.run(
                    [
                        "bash",
                        str(pdx_setup),
                        "--no-camera",
                        "--cpu-threads",
                        "6",
                        "--rtsp-camera",
                        "front=rtsp://192.168.1.50:554/stream1",
                    ],
                    env=env_pdx,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_pdx.returncode, 0, r_pdx.stderr)
                self.assertFalse(apt_marker.exists(), "apt-get should not run for CPU + --no-camera mode")
                self.assertTrue(run_dir.is_dir())
                rendered_pdx = (state_dir / "config" / "config.yml").read_text(encoding="utf-8")
                self.assertIn("detectors:\n  cpu1:\n    type: cpu\n    num_threads: 6\n", rendered_pdx)
                self.assertIn("rtsp://192.168.1.50:554/stream1", rendered_pdx)
                self.assertNotIn("tensor_tpu", rendered_pdx)
                self.assertNotIn("zmq_detector", rendered_pdx)
                svc_actions = svc_log.read_text(encoding="utf-8")
                self.assertIn("disable --now frigate-tpu.service", svc_actions)
                self.assertIn("disable --now frigate-camera.service", svc_actions)
                self.assertNotIn("enable frigate-tpu.service", svc_actions)
                self.assertNotIn("enable frigate-camera.service", svc_actions)

    def test_detector_conflict_guard_onnx_model_gate_permissions_and_rtsp_redaction(self) -> None:
        # 1. URL credential redaction across helper, Python API errors, and CLI output/errors
        self.assertEqual(
            cfg_mod._redact_rtsp_url("rtsp://admin:SuperSecret123@192.168.1.50:554/stream1"),
            "rtsp://***:***@192.168.1.50:554/stream1",
        )
        self.assertEqual(
            cfg_mod._redact_rtsp_url("rtsps://admin:p@ss:word@192.168.1.50:322/live"),
            "rtsps://***:***@192.168.1.50:322/live",
        )
        self.assertEqual(
            cfg_mod._redact_rtsp_url("rtsp://admin@192.168.1.50:554/stream1"),
            "rtsp://***@192.168.1.50:554/stream1",
        )
        self.assertEqual(
            cfg_mod._redact_rtsp_url("rtsp://192.168.1.50:554/path@keep"),
            "rtsp://192.168.1.50:554/path@keep",
        )
        secret = "SuperSecret123"
        for bad_entry in (
            f"rtsp://admin:{secret}@192.168.1.50:554/stream1",
            f"front=http://admin:{secret}@192.168.1.50:554/stream1",
            f"front=rtsp://admin:{secret}@192.168.1.50:554/bad path",
            f"front=rtsp://admin:{secret}@192.168.1.50:99999/stream1",
            f'front=rtsp://admin:{secret}@"bad"/stream1',
        ):
            with self.assertRaises(ValueError) as ctx:
                cfg_mod.resolve_rtsp_cameras([bad_entry])
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("***:***", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx_ren:
            cfg_mod.render_config_yml([], rtsp_cameras=[("front", f"rtsp://admin:{secret}@bad host/s")])
        self.assertNotIn(secret, str(ctx_ren.exception))
        self.assertIn("***:***", str(ctx_ren.exception))

        r_rtsp_cli = subprocess.run(
            [sys.executable, str(CFG_PATH), "resolve-rtsp", "--rtsp-camera", f"front=rtsp://admin:{secret}@192.168.1.50:554/s"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_rtsp_cli.returncode, 0, r_rtsp_cli.stderr)
        self.assertNotIn(secret, r_rtsp_cli.stdout)
        self.assertIn("rtsp://***:***@192.168.1.50:554/s", r_rtsp_cli.stdout)

        # 2. inspect_config_detector & config_has_active_model_path
        with tempfile.TemporaryDirectory() as td:
            cfg = pathlib.Path(td) / "config.yml"
            for content, expected_det in (
                (cfg_mod.render_config_yml([("pixel_wide", "0.2")], detector="tpu"), "tpu"),
                (cfg_mod.render_config_yml([], detector="cpu"), "cpu"),
                (cfg_mod.render_config_yml([], detector="onnx"), "onnx"),
                ("detectors:\n  custom_zmq:\n    type: zmq\n", "tpu"),
                ("detectors:\n  tensor_tpu:\n    endpoint: ipc:///run/headless-frigate/zmq_detector\n", "tpu"),
                ("detectors:\n  cpu1:\n    type: cpu\n  tensor_tpu:\n    type: zmq\n", "tpu"),
                ("detectors:\n  coral:\n    type: edgetpu\n", "unknown"),
                ("cameras: {}\n", "unknown"),
            ):
                cfg.write_text(content, encoding="utf-8")
                self.assertEqual(cfg_mod.inspect_config_detector(cfg), expected_det)
                r_det = subprocess.run(
                    [sys.executable, str(CFG_PATH), "inspect-detector", str(cfg)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_det.returncode, 0, r_det.stderr)
                self.assertEqual(r_det.stdout.strip(), expected_det)

            cfg.write_text("detectors: {tensor_tpu: {type: zmq}}\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                cfg_mod.inspect_config_detector(cfg)

            # ONNX render with explicit --onnx-model-path emits complete active model: block
            onnx_active = cfg_mod.render_config_yml(
                [],
                detector="onnx",
                onnx_model_path="/config/model_cache/yolov9-t-320.onnx",
                onnx_model_type="yolo-generic",
                onnx_width=640,
                onnx_height=640,
            )
            self.assertIn(
                "model:\n"
                '  path: "/config/model_cache/yolov9-t-320.onnx"\n'
                "  model_type: yolo-generic\n"
                "  width: 640\n"
                "  height: 640\n"
                "  input_tensor: nchw\n"
                "  input_pixel_format: rgb\n"
                "  input_dtype: float\n"
                "  labelmap_path: /labelmap.txt\n",
                onnx_active,
            )
            cfg.write_text(onnx_active, encoding="utf-8")
            self.assertTrue(cfg_mod.config_has_active_model_path(cfg))
            self.assertEqual(
                subprocess.run([sys.executable, str(CFG_PATH), "has-model-path", str(cfg)], capture_output=True).returncode,
                0,
            )

            # ONNX render without --onnx-model-path emits commented template (with input_dtype: float) -> has-model-path returns 1
            onnx_tpl = cfg_mod.render_config_yml([], detector="onnx")
            self.assertIn("#   input_dtype: float\n", onnx_tpl)
            cfg.write_text(onnx_tpl, encoding="utf-8")
            self.assertFalse(cfg_mod.config_has_active_model_path(cfg))
            self.assertEqual(
                subprocess.run([sys.executable, str(CFG_PATH), "has-model-path", str(cfg)], capture_output=True).returncode,
                1,
            )

            with self.assertRaises(ValueError):
                cfg_mod.render_config_yml([], detector="cpu", onnx_model_path="/config/model_cache/m.onnx")

            # 3. End-to-end setup.sh checks: detector conflict fail-closed, ONNX template stop, 0700/0600 perms
            if os.name == "posix":
                setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
                h_fr = _make_sandboxed_setup_harness(
                    pathlib.Path(td), setup_path.read_text(encoding="utf-8"), prefix="frigate", log_docker=True
                )
                svc_log = h_fr["svc_log"]
                docker_log = h_fr["docker_log"]
                state_dir = h_fr["state_dir"]
                harness_setup = h_fr["setup"]
                env_non_gs101 = h_fr["env"]

                # 3a. Retained TPU config.yml + lost /dev/abrolhos (auto -> cpu) WITHOUT --force-config MUST fail closed BEFORE any service/docker mutation!
                (state_dir / "config").mkdir(parents=True)
                os.chmod(state_dir / "config", 0o755)
                cfg_path = state_dir / "config" / "config.yml"
                tpu_yaml = cfg_mod.render_config_yml([], detector="tpu")
                cfg_path.write_text(tpu_yaml, encoding="utf-8")
                os.chmod(cfg_path, 0o644)

                r_tpu_auto_conflict = subprocess.run(
                    ["bash", str(harness_setup), "--no-camera"],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_tpu_auto_conflict.returncode, 2, r_tpu_auto_conflict.stderr)
                self.assertIn("detector 'tpu'", r_tpu_auto_conflict.stderr)
                self.assertIn("--force-config", r_tpu_auto_conflict.stderr)
                self.assertFalse(svc_log.exists(), "systemctl must NOT run on detector mismatch")
                self.assertFalse(docker_log.exists(), "docker must NOT run on detector mismatch")
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), tpu_yaml)

                # 3b. Retained TPU config.yml + explicit --detector cpu WITHOUT --force-config MUST fail closed!
                r_tpu_exp_conflict = subprocess.run(
                    ["bash", str(harness_setup), "--no-camera", "--detector", "cpu"],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_tpu_exp_conflict.returncode, 2)
                self.assertIn("--force-config", r_tpu_exp_conflict.stderr)
                self.assertFalse(svc_log.exists())
                self.assertFalse(docker_log.exists())

                # 3c. Rewriting with --detector cpu --force-config succeeds, tightens dir to 0700 and config.yml to 0600!
                r_cpu_force = subprocess.run(
                    [
                        "bash",
                        str(harness_setup),
                        "--no-camera",
                        "--detector",
                        "cpu",
                        "--rtsp-camera",
                        f"front=rtsp://admin:{secret}@192.168.1.50:554/stream1",
                        "--force-config",
                    ],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_cpu_force.returncode, 0, r_cpu_force.stderr)
                self.assertEqual(os.stat(state_dir / "config").st_mode & 0o777, 0o700)
                self.assertEqual(os.stat(cfg_path).st_mode & 0o777, 0o600)
                self.assertEqual(list((state_dir / "config").glob(".config.yml.*")), [])
                self.assertIn("compose", docker_log.read_text(encoding="utf-8"))

                # 3d. Retained CPU config.yml + explicit --detector onnx WITHOUT --force-config MUST fail closed!
                svc_log.unlink(missing_ok=True)
                docker_log.unlink(missing_ok=True)
                r_cpu_vs_onnx = subprocess.run(
                    ["bash", str(harness_setup), "--no-camera", "--detector", "onnx"],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_cpu_vs_onnx.returncode, 2)
                self.assertIn("--force-config", r_cpu_vs_onnx.stderr)
                self.assertFalse(svc_log.exists())
                self.assertFalse(docker_log.exists())

                # 3e. Retained CPU config.yml re-run with matching --detector cpu tightens pre-existing 0644 -> 0600!
                os.chmod(cfg_path, 0o644)
                r_cpu_keep = subprocess.run(
                    ["bash", str(harness_setup), "--no-camera", "--detector", "cpu"],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_cpu_keep.returncode, 0, r_cpu_keep.stderr)
                self.assertEqual(os.stat(cfg_path).st_mode & 0o777, 0o600)

                # 3f. --detector onnx WITHOUT --onnx-model-path renders template config.yml and SKIPS `docker compose up -d`!
                svc_log.unlink(missing_ok=True)
                docker_log.unlink(missing_ok=True)
                r_onnx_tpl = subprocess.run(
                    ["bash", str(harness_setup), "--no-camera", "--detector", "onnx", "--force-config"],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_onnx_tpl.returncode, 0, r_onnx_tpl.stderr)
                self.assertIn("Skipping Frigate NVR container start", r_onnx_tpl.stdout)
                self.assertIn("--onnx-model-path", r_onnx_tpl.stdout)
                self.assertNotIn("up -d", docker_log.read_text(encoding="utf-8") if docker_log.exists() else "")
                self.assertEqual(os.stat(cfg_path).st_mode & 0o777, 0o600)

                # 3g. --detector onnx WITH --onnx-model-path emits active model: block AND starts Frigate!
                docker_log.unlink(missing_ok=True)
                r_onnx_active = subprocess.run(
                    [
                        "bash",
                        str(harness_setup),
                        "--no-camera",
                        "--detector",
                        "onnx",
                        "--onnx-model-path",
                        "/config/model_cache/yolov9-t-320.onnx",
                        "--onnx-width",
                        "640",
                        "--onnx-height",
                        "640",
                        "--force-config",
                    ],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_onnx_active.returncode, 0, r_onnx_active.stderr)
                self.assertIn("up -d", docker_log.read_text(encoding="utf-8"))
                onnx_text = cfg_path.read_text(encoding="utf-8")
                self.assertIn('path: "/config/model_cache/yolov9-t-320.onnx"\n', onnx_text)
                self.assertIn("width: 640\n", onnx_text)

                # 3h. Re-running --detector onnx without --onnx-model-path when retained config.yml ALREADY has active model.path starts Frigate!
                docker_log.unlink(missing_ok=True)
                r_onnx_retained = subprocess.run(
                    ["bash", str(harness_setup), "--no-camera", "--detector", "onnx"],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_onnx_retained.returncode, 0, r_onnx_retained.stderr)
                self.assertIn("up -d", docker_log.read_text(encoding="utf-8"))

                # 3i. Passing --onnx-model-path with --detector cpu fails early with rc=2!
                r_onnx_wrong_det = subprocess.run(
                    [
                        "bash",
                        str(harness_setup),
                        "--no-camera",
                        "--detector",
                        "cpu",
                        "--onnx-model-path",
                        "/config/model_cache/m.onnx",
                        "--force-config",
                    ],
                    env=env_non_gs101,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_onnx_wrong_det.returncode, 2)
                self.assertIn("--detector onnx", r_onnx_wrong_det.stderr)


class TestCameraMfcPublisher(unittest.TestCase):
    def test_parse_rtsp_host_port(self) -> None:
        self.assertEqual(pub_mod.parse_rtsp_host_port("rtsp://127.0.0.1:8554/pixel_cam"), ("127.0.0.1", 8554))
        self.assertEqual(pub_mod.parse_rtsp_host_port("rtsp://example.invalid/cam"), ("example.invalid", 554))
        with self.assertRaises(ValueError):
            pub_mod.parse_rtsp_host_port("http://127.0.0.1:8554/pixel_cam")
        with self.assertRaises(ValueError):
            pub_mod.parse_rtsp_host_port("not-a-url")

    def test_build_pipeline_commands(self) -> None:
        cam_cmd, mfc_cmd, ff_cmd = pub_mod.build_pipeline_commands(
            camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
            mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
            ffmpeg_bin="/usr/bin/ffmpeg",
            camera_id="0.3",
            width=1280,
            height=720,
            fps=15,
            bitrate=2_000_000,
            gop=30,
            warmup=15,
            rtsp_url="rtsp://127.0.0.1:8554/pixel_ultrawide",
        )
        self.assertIn("stream", cam_cmd)
        self.assertIn("--camera", cam_cmd)
        self.assertIn("0.3", cam_cmd)
        self.assertIn("--raw-nv12", mfc_cmd)
        self.assertIn("-o", mfc_cmd)
        self.assertEqual(mfc_cmd[-1], "-")
        self.assertIn("-c:v", ff_cmd)
        self.assertIn("copy", ff_cmd)
        self.assertIn("-use_wallclock_as_timestamps", ff_cmd)
        self.assertTrue(any("setts=" in arg for arg in ff_cmd))
        self.assertEqual(ff_cmd[-1], "rtsp://127.0.0.1:8554/pixel_ultrawide")

        with self.assertRaises(ValueError):
            pub_mod.build_pipeline_commands(
                camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
                mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
                ffmpeg_bin="/usr/bin/ffmpeg",
                camera_id=0,
                width=1281,
                height=720,
                fps=15,
                bitrate=2_000_000,
                gop=30,
                warmup=15,
                rtsp_url="rtsp://127.0.0.1:8554/pixel_cam",
            )

    def test_defaults_4x3_and_dynamic_gop_in_main(self) -> None:
        args = pub_mod.build_parser().parse_args([])
        self.assertEqual(args.width, 1600)
        self.assertEqual(args.height, 1200)
        self.assertEqual(args.fps, 10)
        self.assertEqual(args.bitrate, 3_000_000)
        self.assertIsNone(args.gop)

        captured: list[dict[str, object]] = []

        def fake_run_once(**kwargs):
            captured.append(kwargs)
            return [0, 0, 0]

        with (
            mock.patch.object(pub_mod.shutil, "which", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(pub_mod, "is_tcp_reachable", return_value=True),
            mock.patch.object(pub_mod, "run_once_multi", side_effect=fake_run_once),
        ):
            rc_def = pub_mod.main(["--stream", "0.2=rtsp://127.0.0.1:8554/pixel_wide", "--once"])
            self.assertEqual(rc_def, 0)
            self.assertEqual(captured[-1]["width"], 1600)
            self.assertEqual(captured[-1]["height"], 1200)
            self.assertEqual(captured[-1]["fps"], 10)
            self.assertEqual(captured[-1]["bitrate"], 3_000_000)
            self.assertEqual(captured[-1]["gop"], 20)

            rc_12 = pub_mod.main(["--stream", "0.2=rtsp://127.0.0.1:8554/pixel_wide", "--fps", "12", "--once"])
            self.assertEqual(rc_12, 0)
            self.assertEqual(captured[-1]["fps"], 12)
            self.assertEqual(captured[-1]["gop"], 24)

            rc_exp = pub_mod.main(["--stream", "0.2=rtsp://127.0.0.1:8554/pixel_wide", "--fps", "12", "--gop", "36", "--once"])
            self.assertEqual(rc_exp, 0)
            self.assertEqual(captured[-1]["gop"], 36)

            rc_bad_gop = pub_mod.main(["--stream", "0.2=rtsp://127.0.0.1:8554/pixel_wide", "--gop", "0", "--once"])
            self.assertEqual(rc_bad_gop, 2)

    def test_multi_stream_targets_and_command_builder(self) -> None:
        t0 = pub_mod.parse_stream_target("0.3=rtsp://127.0.0.1:8554/pixel_ultrawide")
        t1 = pub_mod.parse_stream_target("0.4=rtsp://127.0.0.1:8554/pixel_telephoto")
        self.assertEqual(pub_mod.validate_stream_targets([t0, t1]), [t0, t1])
        self.assertEqual(
            pub_mod.validate_stream_targets(
                [("0", "rtsp://127.0.0.1:8554/pixel_rear"), ("1", "rtsp://127.0.0.1:8554/pixel_front")]
            ),
            [("0", "rtsp://127.0.0.1:8554/pixel_rear"), ("1", "rtsp://127.0.0.1:8554/pixel_front")],
        )
        # Reject unsupported topologies, duplicates, and >2 streams
        for bad in (
            [],
            [t0, t0],
            [("0.3", "rtsp://127.0.0.1:8554/same"), ("0.4", "rtsp://127.0.0.1:8554/same")],
            [("0", "rtsp://127.0.0.1:8554/a"), ("0.3", "rtsp://127.0.0.1:8554/b")],
            [("0.3", "rtsp://127.0.0.1:8554/a"), ("1", "rtsp://127.0.0.1:8554/b")],
            [
                ("0.2", "rtsp://127.0.0.1:8554/a"),
                ("0.3", "rtsp://127.0.0.1:8554/b"),
                ("0.4", "rtsp://127.0.0.1:8554/c"),
            ],
        ):
            with self.assertRaises(ValueError):
                pub_mod.validate_stream_targets(bad)

        cam_cmd, pairs = pub_mod.build_multi_pipeline_commands(
            camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
            mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
            ffmpeg_bin="/usr/bin/ffmpeg",
            streams_with_fds=[
                ("0.3", 5, "rtsp://127.0.0.1:8554/pixel_ultrawide"),
                ("0.4", 7, "rtsp://127.0.0.1:8554/pixel_telephoto"),
            ],
            width=1280,
            height=720,
            fps=15,
            bitrate=2_000_000,
            gop=30,
            warmup=15,
        )
        self.assertIn("stream-multi", cam_cmd)
        self.assertIn("0.3:5", cam_cmd)
        self.assertIn("0.4:7", cam_cmd)
        self.assertEqual(len(pairs), 2)
        self.assertEqual(pairs[0][1][-1], "rtsp://127.0.0.1:8554/pixel_ultrawide")
        self.assertEqual(pairs[1][1][-1], "rtsp://127.0.0.1:8554/pixel_telephoto")

        args_multi = pub_mod.build_parser().parse_args(
            [
                "--stream", "0.3=rtsp://127.0.0.1:8554/pixel_ultrawide",
                "--stream", "0.4=rtsp://127.0.0.1:8554/pixel_telephoto",
            ]
        )
        self.assertEqual(pub_mod.resolve_cli_targets(args_multi), [t0, t1])
        args_empty = pub_mod.build_parser().parse_args([])
        with self.assertRaises(ValueError):
            pub_mod.resolve_cli_targets(args_empty)

        # Night mode & manual focus forwarding
        cam_cmd_night, _ = pub_mod.build_multi_pipeline_commands(
            camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
            mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
            ffmpeg_bin="/usr/bin/ffmpeg",
            streams_with_fds=[
                ("0.2", 5, "rtsp://127.0.0.1:8554/pixel_wide"),
                ("0.4", 7, "rtsp://127.0.0.1:8554/pixel_telephoto"),
            ],
            width=1280,
            height=720,
            fps=15,
            bitrate=2_000_000,
            gop=30,
            warmup=15,
            night_mode="auto",
            max_exposure_ms=180,
            focus_distance=0.0,
        )
        self.assertIn("--night-mode", cam_cmd_night)
        self.assertIn("auto", cam_cmd_night)
        self.assertIn("--max-exposure-ms", cam_cmd_night)
        self.assertIn("180", cam_cmd_night)
        self.assertIn("--focus-distance", cam_cmd_night)
        self.assertIn("0", cam_cmd_night)
        # Signed negative zero must normalize to "0"; small positive distances must stay positive
        cam_cmd_neg0, _, _ = pub_mod.build_pipeline_commands(
            camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
            mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
            ffmpeg_bin="/usr/bin/ffmpeg",
            camera_id="0.2",
            width=1280,
            height=720,
            fps=15,
            bitrate=2_000_000,
            gop=30,
            warmup=15,
            rtsp_url="rtsp://127.0.0.1:8554/pixel_wide",
            focus_distance=-0.0,
        )
        idx_fd = cam_cmd_neg0.index("--focus-distance")
        self.assertEqual(cam_cmd_neg0[idx_fd + 1], "0")

        cam_cmd_small, _, _ = pub_mod.build_pipeline_commands(
            camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
            mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
            ffmpeg_bin="/usr/bin/ffmpeg",
            camera_id="0.2",
            width=1280,
            height=720,
            fps=15,
            bitrate=2_000_000,
            gop=30,
            warmup=15,
            rtsp_url="rtsp://127.0.0.1:8554/pixel_wide",
            focus_distance=0.00001,
        )
        idx_fd_small = cam_cmd_small.index("--focus-distance")
        self.assertEqual(cam_cmd_small[idx_fd_small + 1], "0.00001")

        with self.assertRaises(ValueError):
            pub_mod.build_pipeline_commands(
                camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
                mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
                ffmpeg_bin="/usr/bin/ffmpeg",
                camera_id="0.2",
                width=1280,
                height=720,
                fps=15,
                bitrate=2_000_000,
                gop=30,
                warmup=15,
                rtsp_url="rtsp://127.0.0.1:8554/pixel_wide",
                focus_distance=1e-7,
            )

        # CLI Decimal parser must reject underflowing nonzero strings before float conversion
        pub_parser = pub_mod.build_parser()
        for ok_str, expected in (
            ("0", 0.0),
            ("-0", 0.0),
            ("0.00001", 1e-5),
            ("15", 15.0),
            ("auto", "auto"),
            ("0.4=0.5", "0.4=0.5"),
            ("0.4=0.5,0.2=auto", "0.4=0.5,0.2=auto"),
            ("0.4=-0,0.2=AUTO", "0.4=0,0.2=auto"),
            ("0.2=0.55,0.4=0.45", "0.2=0.55,0.4=0.45"),
        ):
            ns = pub_parser.parse_args([f"--focus-distance={ok_str}"])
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
            "0.4=0.5,0.4=0.3",
            "0.2=0.5,0.3=0.5,0.4=0.5",
            "0.4=0.0000001",
            "0.4=",
            "bogus=0.5",
        ):
            with self.assertRaises(SystemExit, msg=f"expected rejection for {bad_str!r}"):
                pub_parser.parse_args([f"--focus-distance={bad_str}"])

        # Per-camera focus forwarding and target matching in publisher builders
        cam_cmd_per, _ = pub_mod.build_multi_pipeline_commands(
            camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
            mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
            ffmpeg_bin="/usr/bin/ffmpeg",
            streams_with_fds=[
                ("0.2", 5, "rtsp://127.0.0.1:8554/pixel_wide"),
                ("0.4", 7, "rtsp://127.0.0.1:8554/pixel_telephoto"),
            ],
            width=1280,
            height=720,
            fps=15,
            bitrate=2_000_000,
            gop=30,
            warmup=15,
            focus_distance="0.4=0.5,0.2=auto",
        )
        idx_pfd = cam_cmd_per.index("--focus-distance")
        self.assertEqual(cam_cmd_per[idx_pfd + 1], "0.4=0.5,0.2=auto")

        cam_cmd_auto, _, _ = pub_mod.build_pipeline_commands(
            camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
            mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
            ffmpeg_bin="/usr/bin/ffmpeg",
            camera_id="0.2",
            width=1280,
            height=720,
            fps=15,
            bitrate=2_000_000,
            gop=30,
            warmup=15,
            rtsp_url="rtsp://127.0.0.1:8554/pixel_wide",
            focus_distance="auto",
        )
        self.assertNotIn("--focus-distance", cam_cmd_auto)

        with self.assertRaisesRegex(ValueError, "does not match active camera stream"):
            pub_mod.build_multi_pipeline_commands(
                camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
                mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
                ffmpeg_bin="/usr/bin/ffmpeg",
                streams_with_fds=[
                    ("0.2", 5, "rtsp://127.0.0.1:8554/pixel_wide"),
                    ("0.4", 7, "rtsp://127.0.0.1:8554/pixel_telephoto"),
                ],
                width=1280,
                height=720,
                fps=15,
                bitrate=2_000_000,
                gop=30,
                warmup=15,
                focus_distance="0.3=0.5",
            )

        # frigate_config.resolve_focus_distance resolves aliases, custom names, and HAL specs
        sel_wt = cfg_mod.resolve_camera_selection("wide,telephoto")
        self.assertEqual(cfg_mod.resolve_focus_distance("0.5", sel_wt), "0.5")
        self.assertEqual(cfg_mod.resolve_focus_distance("-0", sel_wt), "0")
        self.assertEqual(cfg_mod.resolve_focus_distance("AUTO", sel_wt), "auto")
        self.assertEqual(cfg_mod.resolve_focus_distance("telephoto=0.5,wide=auto", sel_wt), "0.4=0.5,0.2=auto")
        self.assertEqual(cfg_mod.resolve_focus_distance("tele=0.45", sel_wt), "0.4=0.45")
        self.assertEqual(cfg_mod.resolve_focus_distance("0.4=0.5,0.2=0.55", sel_wt), "0.4=0.5,0.2=0.55")
        sel_custom = cfg_mod.resolve_camera_selection("yard=wide,gate=telephoto")
        self.assertEqual(cfg_mod.resolve_focus_distance("gate=0.5,yard=auto", sel_custom), "0.4=0.5,0.2=auto")
        for bad_foc in ("ultrawide=0.5", "tele=0.5,0.4=0.3", "gate=0.5,telephoto=0.3", "0.4=0.0000001", "0.4=16"):
            with self.assertRaises(ValueError, msg=f"expected resolve_focus_distance rejection for {bad_foc!r}"):
                cfg_mod.resolve_focus_distance(bad_foc, sel_custom)

        setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
        setup_text = setup_path.read_text(encoding="utf-8")

        if os.name == "posix":
            with tempfile.TemporaryDirectory() as td:
                fake_bin, env_fake = _make_fake_setup_env(pathlib.Path(td))

                # Out-of-range octal traps (0700 -> 700 > 500, 030 -> 30 > 24), overflow, and sub-1e-6 focus must be rejected
                for bad_args in (
                    ["--cameras", "wide", "--max-exposure-ms", "0700"],
                    ["--cameras", "wide", "--max-exposure-ms", "18446744073709551716"],
                    ["--cameras", "wide", "--max-iso", "0300"],
                    ["--cameras", "wide", "--ev-comp", "030"],
                    ["--cameras", "wide", "--ev-comp", "-030"],
                    ["--cameras", "wide", "--focus-distance", "0.0000001"],
                ):
                    r_bad = subprocess.run(
                        ["bash", str(setup_path), *bad_args],
                        env=env_fake,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(r_bad.returncode, 2, f"expected rc=2 for {bad_args}, stderr={r_bad.stderr}")

                # Verify compatibility preflight catches BOTH old CLI wrapper AND updated wrapper + old worker
                old_cam = pathlib.Path(td) / "old-headless-camera.py"
                old_cam.write_text("#!/bin/sh\necho 'usage: headless-camera.py stream --camera'\n", encoding="utf-8")
                os.chmod(old_cam, 0o755)

                new_cam = pathlib.Path(td) / "new-headless-camera.py"
                new_cam.write_text(
                    "#!/bin/sh\necho 'usage: --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance'\n",
                    encoding="utf-8",
                )
                os.chmod(new_cam, 0o755)

                old_worker = pathlib.Path(td) / "old-worker"
                old_worker.write_bytes(b"\x7fELF\x00--camera\x00--width\x00")
                new_worker = pathlib.Path(td) / "new-worker"
                new_worker.write_bytes(
                    b"\x7fELF\x00--night-mode\x00--max-exposure-ms\x00--max-iso\x00"
                    b"--night-target-luma\x00--ev-comp\x00--focus-distance\x00"
                )

                preflight_end = setup_text.index("# Validate camera selection and build publisher --stream args")
                preflight_tpl = (
                    setup_text[:preflight_end]
                    + '\necho "PREFLIGHT_OK ps=${POWER_STATE} exp=${MAX_EXPOSURE_MS} ev=${EV_COMP}"\n'
                )

                def run_preflight(cam_bin: pathlib.Path, worker_bin: pathlib.Path, cli_args: list[str]):
                    pf = pathlib.Path(td) / "pf.sh"
                    txt = (
                        preflight_tpl
                        .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
                        .replace("/usr/local/bin/camera-ctl", str(cam_bin))
                        .replace("/usr/local/lib/headless-camera/headless-camera-worker", str(worker_bin))
                    )
                    pf.write_text(txt, encoding="utf-8")
                    os.chmod(pf, 0o755)
                    return subprocess.run(["bash", str(pf), *cli_args], env=env_fake, capture_output=True, text=True)

                # Previously valid leading-zero args (e.g. --power-state 06, --max-exposure-ms 080, --ev-comp -0)
                # must still be accepted and normalized to canonical decimal
                r_ps06 = run_preflight(old_cam, old_worker, ["--no-camera", "--power-state", "06"])
                self.assertEqual(r_ps06.returncode, 0, r_ps06.stderr)
                self.assertIn("PREFLIGHT_OK ps=6", r_ps06.stdout)

                r_norm = run_preflight(
                    new_cam,
                    new_worker,
                    ["--cameras", "wide", "--night-mode", "auto", "--max-exposure-ms", "080", "--ev-comp", "-0"],
                )
                self.assertEqual(r_norm.returncode, 0, r_norm.stderr)
                self.assertIn("PREFLIGHT_OK ps=6 exp=80 ev=0", r_norm.stdout)

                # Old wrapper rejected for ANY explicitly supplied exposure/focus option
                for opt_args in (
                    ["--cameras", "wide", "--night-mode", "off"],
                    ["--cameras", "wide", "--ev-comp", "0"],
                    ["--cameras", "wide", "--max-iso", "3200"],
                    ["--cameras", "wide", "--focus-distance", "0"],
                ):
                    r_old = run_preflight(old_cam, new_worker, opt_args)
                    self.assertEqual(r_old.returncode, 2, f"expected rc=2 for {opt_args}, out={r_old.stdout}, err={r_old.stderr}")
                    self.assertIn("does not support", r_old.stderr)

                # Updated wrapper paired with OLD worker must ALSO fail preflight
                r_old_worker = run_preflight(new_cam, old_worker, ["--cameras", "wide", "--night-mode", "auto"])
                self.assertEqual(r_old_worker.returncode, 2, r_old_worker.stderr)
                self.assertIn("headless-camera-worker does not support", r_old_worker.stderr)

                # Updated wrapper paired with UPDATED worker succeeds
                r_new_both = run_preflight(new_cam, new_worker, ["--cameras", "wide", "--night-mode", "auto", "--focus-distance", "0"])
                self.assertEqual(r_new_both.returncode, 0, r_new_both.stderr)
                self.assertIn("PREFLIGHT_OK", r_new_both.stdout)

                # Per-camera --focus-distance MUST fail preflight against scalar-only CLI/worker
                # and succeed against per-camera-capable CLI + worker
                per_cam_cli = pathlib.Path(td) / "per-cam-cli"
                per_cam_cli.write_text(
                    "#!/bin/sh\necho 'usage: --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance SPEC=D|auto'\n",
                    encoding="utf-8",
                )
                os.chmod(per_cam_cli, 0o755)
                per_cam_worker = pathlib.Path(td) / "per-cam-worker"
                per_cam_worker.write_bytes(
                    b"\x7fELF\x00--night-mode\x00--max-exposure-ms\x00--max-iso\x00"
                    b"--night-target-luma\x00--ev-comp\x00--focus-distance\x00SPEC=D|auto\x00"
                )
                r_old_cli_per = run_preflight(
                    new_cam, per_cam_worker, ["--cameras", "wide,telephoto", "--focus-distance", "telephoto=0.5,wide=auto"]
                )
                self.assertEqual(r_old_cli_per.returncode, 2, r_old_cli_per.stderr)
                self.assertIn("per-camera --focus-distance", r_old_cli_per.stderr)

                r_old_wrk_per = run_preflight(
                    per_cam_cli, new_worker, ["--cameras", "wide,telephoto", "--focus-distance", "telephoto=0.5,wide=auto"]
                )
                self.assertEqual(r_old_wrk_per.returncode, 2, r_old_wrk_per.stderr)
                self.assertIn("per-camera --focus-distance", r_old_wrk_per.stderr)

                r_new_per = run_preflight(
                    per_cam_cli, per_cam_worker, ["--cameras", "wide,telephoto", "--focus-distance", "telephoto=0.5,wide=auto"]
                )
                self.assertEqual(r_new_per.returncode, 0, r_new_per.stderr)
                self.assertIn("PREFLIGHT_OK", r_new_per.stdout)

                # Explicit scalar 'auto' is omitted from the rendered service command, so it
                # must pass preflight on older installs (both old CLI/worker and scalar-only worker)
                for cli_bin, wrk_bin, fd_val in (
                    (old_cam, old_worker, "auto"),
                    (new_cam, new_worker, "AUTO"),
                ):
                    r_auto_compat = run_preflight(cli_bin, wrk_bin, ["--cameras", "wide", "--focus-distance", fd_val])
                    self.assertEqual(r_auto_compat.returncode, 0, r_auto_compat.stderr)
                    self.assertIn("PREFLIGHT_OK", r_auto_compat.stdout)

                # Omitting all 6 options still passes preflight on an older CLI + older worker
                r_compat = run_preflight(old_cam, old_worker, ["--cameras", "wide"])
                self.assertEqual(r_compat.returncode, 0, r_compat.stderr)
                self.assertIn("PREFLIGHT_OK", r_compat.stdout)

                # Verify setup.sh focus capability preflight rejects fixed-focus & over-max diopters
                # and accepts mixed fixed+adjustable session (0.3+0.4) before replacing services
                focus_cam = pathlib.Path(td) / "focus-headless-camera.py"
                focus_cam.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = "list-cameras" ]; then\n'
                    '  cat <<"JSONEOF"\n'
                    '{"cameras":[{"id":0,"spec":"0","facing":"back","min_focus_distance":10.0,"physical_cameras":['
                    '{"id":2,"spec":"0.2","min_focus_distance":10.0},'
                    '{"id":3,"spec":"0.3","min_focus_distance":0.0},'
                    '{"id":4,"spec":"0.4","min_focus_distance":1.23456764}'
                    ']},{"id":1,"spec":"1","facing":"front","min_focus_distance":0.0,"physical_cameras":[]}]}\n'
                    "JSONEOF\n"
                    "  exit 0\n"
                    "fi\n"
                    "echo 'usage: --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance SPEC=D|auto'\n",
                    encoding="utf-8",
                )
                os.chmod(focus_cam, 0o755)
                focus_end = setup_text.index("# Validate or reconcile an existing config.yml")
                focus_tpl = (
                    setup_text[:focus_end]
                    .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
                    .replace("/usr/local/bin/camera-ctl", str(focus_cam))
                    .replace("/usr/local/lib/headless-camera/headless-camera-worker", str(per_cam_worker))
                    + '\necho "FOCUS_OK validated=${FOCUS_VALIDATED} resolved=${RESOLVED_FOCUS_DISTANCE}"\n'
                )
                focus_script = pathlib.Path(td) / "focus_preflight.sh"
                focus_script.write_text(focus_tpl, encoding="utf-8")
                os.chmod(focus_script, 0o755)

                # Fixed-focus ultrawide (0.3) rejects positive focus distance
                r_ff = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "ultrawide", "--focus-distance", "0.2"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_ff.returncode, 2, r_ff.stderr)
                self.assertIn("fixed-focus", r_ff.stderr)

                # Telephoto (0.4, max 1.23456764) rejects rounded-up 1.234568 and accepts 1.234567
                r_over = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "wide,telephoto", "--focus-distance", "1.234568"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_over.returncode, 2, r_over.stderr)
                self.assertIn("exceeds", r_over.stderr)

                r_exact = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "wide,telephoto", "--focus-distance", "1.234567"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_exact.returncode, 0, r_exact.stderr)
                self.assertIn("FOCUS_OK validated=1", r_exact.stdout)

                # Mixed ultrawide (0.3, fixed) + telephoto (0.4, max 1.25) accepts 0.2 diopters
                r_mix = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "ultrawide,telephoto", "--focus-distance", "0.2"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_mix.returncode, 0, r_mix.stderr)
                self.assertIn("FOCUS_OK validated=1", r_mix.stdout)

                # Per-camera focus: wide=2.0 (> tele max 1.23) + telephoto=0.5 succeeds (validated per lens!)
                r_per_ok = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "wide,telephoto", "--focus-distance", "wide=2.0,telephoto=0.5"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_per_ok.returncode, 0, r_per_ok.stderr)
                self.assertIn("FOCUS_OK validated=1 resolved=0.2=2,0.4=0.5", r_per_ok.stdout)

                # Per-camera focus: custom Frigate names + mixed auto/manual
                r_per_custom = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "yard=wide,gate=telephoto", "--focus-distance", "gate=0.5,yard=auto"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_per_custom.returncode, 0, r_per_custom.stderr)
                self.assertIn("FOCUS_OK validated=1 resolved=0.4=0.5,0.2=auto", r_per_custom.stdout)

                # Per-camera focus: rear=0.5 + front=auto passes even though front (1) is fixed-focus
                r_per_rf = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "rear,front", "--focus-distance", "rear=0.5,front=auto"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_per_rf.returncode, 0, r_per_rf.stderr)
                self.assertIn("FOCUS_OK validated=1 resolved=0=0.5,1=auto", r_per_rf.stdout)

                # Per-camera focus: explicit positive focus on fixed-focus ultrawide (0.3) is rejected
                r_per_ff = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "ultrawide,telephoto", "--focus-distance", "ultrawide=0.5,telephoto=0.5"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_per_ff.returncode, 2, r_per_ff.stderr)
                self.assertIn("fixed-focus", r_per_ff.stderr)

                # Per-camera focus: telephoto exceeding its own max (1.23456764) is rejected
                r_per_over = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "wide,telephoto", "--focus-distance", "wide=2.0,telephoto=1.5"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_per_over.returncode, 2, r_per_over.stderr)
                self.assertIn("exceeds camera '0.4'", r_per_over.stderr)

                # Per-camera focus: targeting an unselected camera fails fast with rc=2
                r_per_unmatched = subprocess.run(
                    ["bash", str(focus_script), "--cameras", "wide,telephoto", "--focus-distance", "ultrawide=0.5"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_per_unmatched.returncode, 2, r_per_unmatched.stderr)
                self.assertIn("not in selected camera", r_per_unmatched.stderr)

                # When an active publisher initially holds the ISP lock, a rejected --force-config
                # --focus-distance must fail BEFORE rewriting config.yml or bridge files and restore the service
                state_dir = pathlib.Path(td) / "frigate-state"
                (state_dir / "config").mkdir(parents=True)
                orig_cfg = "cameras:\n  pixel_wide:\n    enabled: true\n"
                cfg_file = state_dir / "config" / "config.yml"
                cfg_file.write_text(orig_cfg, encoding="utf-8")
                install_lib = pathlib.Path(td) / "install-lib"
                lock_flag = pathlib.Path(td) / "svc_running"
                lock_flag.write_text("1", encoding="utf-8")
                svc_log = pathlib.Path(td) / "svc.log"

                busy_cam = pathlib.Path(td) / "busy-headless-camera.py"
                busy_cam.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = "setup" ]; then exit 0; fi\n'
                    'if [ "$1" = "list-cameras" ]; then\n'
                    f'  if [ -f "{lock_flag}" ]; then echo "busy" >&2; exit 1; fi\n'
                    '  cat <<"JSONEOF"\n'
                    '{"cameras":[{"id":0,"spec":"0","facing":"back","min_focus_distance":10.0,"physical_cameras":['
                    '{"id":2,"spec":"0.2","min_focus_distance":10.0},'
                    '{"id":3,"spec":"0.3","min_focus_distance":0.0},'
                    '{"id":4,"spec":"0.4","min_focus_distance":1.25}'
                    ']}]}\n'
                    "JSONEOF\n"
                    "  exit 0\n"
                    "fi\n"
                    "echo 'usage: --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance'\n",
                    encoding="utf-8",
                )
                os.chmod(busy_cam, 0o755)
                for req_tool in ("tpu-stub", "mfc-stub"):
                    tp = pathlib.Path(td) / req_tool
                    tp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    os.chmod(tp, 0o755)
                fake_docker = fake_bin / "docker"
                fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(fake_docker, 0o755)
                fake_systemctl = fake_bin / "systemctl"
                fake_systemctl.write_text(
                    "#!/bin/sh\n"
                    f'echo "$@" >> "{svc_log}"\n'
                    'case "$1" in\n'
                    f'  is-active) [ -f "{lock_flag}" ] ;;\n'
                    f'  stop) rm -f "{lock_flag}" ;;\n'
                    f'  start) touch "{lock_flag}" ;;\n'
                    "esac\n",
                    encoding="utf-8",
                )
                os.chmod(fake_systemctl, 0o755)

                busy_end = setup_text.index(
                    'if [[ "${DETECTOR}" == "tpu" || "${ENABLE_CAMERA}" == "1" ]]; then\n  echo "=== Installing host Python/FFmpeg dependencies ==="'
                )
                busy_tpl = (
                    setup_text[:busy_end]
                    .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
                    .replace('INSTALL_LIB="/usr/local/lib/headless-frigate"', f'INSTALL_LIB="{install_lib}"')
                    .replace('STATE_DIR="/var/lib/headless-frigate"', f'STATE_DIR="{state_dir}"')
                    .replace("/usr/local/bin/camera-ctl", str(busy_cam))
                    .replace("/usr/local/bin/tpu-ctl", str(pathlib.Path(td) / "tpu-stub"))
                    .replace("/usr/local/bin/mfc-encode", str(pathlib.Path(td) / "mfc-stub"))
                    .replace("/usr/local/lib/headless-camera/headless-camera-worker", str(new_worker))
                    + "\necho REACHED_MUTATION\n"
                )
                busy_script = pathlib.Path(td) / "busy_focus_test.sh"
                busy_script.write_text(busy_tpl, encoding="utf-8")
                os.chmod(busy_script, 0o755)

                r_busy_ff = subprocess.run(
                    ["bash", str(busy_script), "--force-config", "--cameras", "ultrawide", "--focus-distance", "0.2"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_busy_ff.returncode, 2, r_busy_ff.stderr)
                self.assertIn("fixed-focus", r_busy_ff.stderr)
                self.assertNotIn("REACHED_MUTATION", r_busy_ff.stdout)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), orig_cfg)
                self.assertFalse(install_lib.exists())
                # Active service must have been restored after rejecting the bad focus distance
                self.assertTrue(lock_flag.exists())
                svc_actions = svc_log.read_text(encoding="utf-8")
                self.assertIn("stop frigate-camera.service", svc_actions)
                self.assertIn("start frigate-camera.service", svc_actions)

                # Path 1: SIGTERM during the focus probe must wait for a slow-exiting native worker
                # to finish BEFORE restarting frigate-camera.service (strict ordering!)
                probe_started = pathlib.Path(td) / "probe_started"
                order_log = pathlib.Path(td) / "order.log"
                order_log.write_text("", encoding="utf-8")
                mock_worker = pathlib.Path(td) / "slow_mock_worker.sh"
                mock_worker.write_text(
                    "#!/bin/sh\n"
                    f'trap "sleep 0.5; echo WORKER_EXITED >> \\"{order_log}\\"; exit 0" TERM\n'
                    f'touch "{probe_started}"\n'
                    "while true; do sleep 0.05; done\n",
                    encoding="utf-8",
                )
                os.chmod(mock_worker, 0o755)
                slow_cam = pathlib.Path(td) / "slow-headless-camera.py"
                slow_cam.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = "setup" ]; then exit 0; fi\n'
                    'if [ "$1" = "list-cameras" ]; then\n'
                    f'  if [ -f "{lock_flag}" ]; then echo "busy" >&2; exit 1; fi\n'
                    f'  sh "{mock_worker}" &\n'
                    "  wait\n"
                    "  exit 0\n"
                    "fi\n"
                    "echo 'usage: --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance'\n",
                    encoding="utf-8",
                )
                os.chmod(slow_cam, 0o755)
                fake_systemctl.write_text(
                    "#!/bin/sh\n"
                    f'echo "$@" >> "{svc_log}"\n'
                    'case "$1" in\n'
                    f'  is-active) [ -f "{lock_flag}" ] ;;\n'
                    f'  stop) rm -f "{lock_flag}" ;;\n'
                    f'  start) echo SERVICE_STARTED >> "{order_log}"; touch "{lock_flag}" ;;\n'
                    "esac\n",
                    encoding="utf-8",
                )
                os.chmod(fake_systemctl, 0o755)
                slow_script = pathlib.Path(td) / "slow_focus_test.sh"
                slow_script.write_text(busy_tpl.replace(str(busy_cam), str(slow_cam)), encoding="utf-8")
                os.chmod(slow_script, 0o755)
                svc_log.write_text("", encoding="utf-8")
                lock_flag.write_text("1", encoding="utf-8")

                proc_sig = subprocess.Popen(
                    ["bash", str(slow_script), "--force-config", "--cameras", "wide", "--focus-distance", "0.2"],
                    env=env_fake,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                deadline = time.monotonic() + 5.0
                while not probe_started.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(probe_started.exists(), "slow focus probe did not start in time")
                proc_sig.terminate()
                out_sig, err_sig = proc_sig.communicate(timeout=5)
                self.assertNotEqual(proc_sig.returncode, 0)
                self.assertNotIn("REACHED_MUTATION", out_sig)
                self.assertTrue(lock_flag.exists(), f"service not restored on SIGTERM: {err_sig}")
                self.assertIn("start frigate-camera.service", svc_log.read_text(encoding="utf-8"))
                order_lines = [ln.strip() for ln in order_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertIn("WORKER_EXITED", order_lines, f"worker exit not recorded: {order_lines}")
                self.assertIn("SERVICE_STARTED", order_lines, f"service start not recorded: {order_lines}")
                self.assertLess(
                    order_lines.index("WORKER_EXITED"),
                    order_lines.index("SERVICE_STARTED"),
                    f"service restarted before native worker exited: {order_lines}",
                )

                # Path 2: Failed systemctl start after a passing probe must abort BEFORE installation
                fail_start_flag = pathlib.Path(td) / "fail_start"
                fail_start_flag.write_text("1", encoding="utf-8")
                fake_systemctl.write_text(
                    "#!/bin/sh\n"
                    f'echo "$@" >> "{svc_log}"\n'
                    'case "$1" in\n'
                    f'  is-active) [ -f "{lock_flag}" ] ;;\n'
                    f'  stop) rm -f "{lock_flag}" ;;\n'
                    f'  start) if [ -f "{fail_start_flag}" ]; then exit 1; fi; touch "{lock_flag}" ;;\n'
                    "esac\n",
                    encoding="utf-8",
                )
                os.chmod(fake_systemctl, 0o755)
                lock_flag.write_text("1", encoding="utf-8")
                r_fail_restore = subprocess.run(
                    ["bash", str(busy_script), "--force-config", "--cameras", "wide", "--focus-distance", "0.2"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_fail_restore.returncode, 1, r_fail_restore.stderr)
                self.assertIn("failed to restore", r_fail_restore.stderr)
                self.assertNotIn("REACHED_MUTATION", r_fail_restore.stdout)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), orig_cfg)
                self.assertFalse(install_lib.exists())

                # Path 3: SIGTERM arriving AFTER `check_focus_capabilities &` launches and BEFORE
                # `FOCUS_PROBE_PID=$!` is assigned must defer cleanup until FOCUS_PROBE_PID is
                # recorded, wait for the probe's real flock to be released, and only then restart.
                isp_lock = pathlib.Path(td) / "isp.lock"
                launch_order_log = pathlib.Path(td) / "launch_order.log"
                launch_order_log.write_text("", encoding="utf-8")
                flock_worker = pathlib.Path(td) / "flock_worker.sh"
                flock_worker.write_text(
                    "#!/usr/bin/env bash\n"
                    f'exec 9>"{isp_lock}"\n'
                    "flock -x 9\n"
                    f'trap "sleep 0.4; echo WORKER_EXITED >> \\"{launch_order_log}\\"; exit 0" TERM\n'
                    f'touch "{probe_started}"\n'
                    "while true; do sleep 0.05; done\n",
                    encoding="utf-8",
                )
                os.chmod(flock_worker, 0o755)
                flock_cam = pathlib.Path(td) / "flock-headless-camera.py"
                flock_cam.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = "setup" ]; then exit 0; fi\n'
                    'if [ "$1" = "list-cameras" ]; then\n'
                    f'  if [ -f "{lock_flag}" ]; then echo "busy" >&2; exit 1; fi\n'
                    f'  exec bash "{flock_worker}"\n'
                    "fi\n"
                    "echo 'usage: --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance'\n",
                    encoding="utf-8",
                )
                os.chmod(flock_cam, 0o755)
                fake_systemctl.write_text(
                    "#!/bin/sh\n"
                    f'echo "$@" >> "{svc_log}"\n'
                    'case "$1" in\n'
                    f'  is-active) [ -f "{lock_flag}" ] ;;\n'
                    f'  stop) rm -f "{lock_flag}" ;;\n'
                    f'  start)\n'
                    f'    if ! flock -n "{isp_lock}" true; then\n'
                    f'      echo LOCK_BUSY >> "{launch_order_log}"\n'
                    "      exit 1\n"
                    "    fi\n"
                    f'    echo SERVICE_STARTED >> "{launch_order_log}"\n'
                    f'    touch "{lock_flag}"\n'
                    "    ;;\n"
                    "esac\n",
                    encoding="utf-8",
                )
                os.chmod(fake_systemctl, 0o755)
                # Deterministically deliver SIGTERM in the exact window between
                # `check_focus_capabilities &` and `FOCUS_PROBE_PID=$!` (also proving
                # the deferred signal handler preserves Bash's `$!`).
                launch_window_hook = (
                    "    check_focus_capabilities &\n"
                    f'    for _i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do [ -f "{probe_started}" ] && break; sleep 0.05; done\n'
                    '    kill -TERM "$$"\n'
                    "    FOCUS_PROBE_PID=$!\n"
                )
                self.assertIn(
                    "    check_focus_capabilities &\n    FOCUS_PROBE_PID=$!\n",
                    busy_tpl,
                )
                launch_race_script = pathlib.Path(td) / "launch_race_test.sh"
                launch_race_script.write_text(
                    busy_tpl.replace(str(busy_cam), str(flock_cam)).replace(
                        "    check_focus_capabilities &\n    FOCUS_PROBE_PID=$!\n",
                        launch_window_hook,
                    ),
                    encoding="utf-8",
                )
                os.chmod(launch_race_script, 0o755)
                probe_started.unlink(missing_ok=True)
                svc_log.write_text("", encoding="utf-8")
                lock_flag.write_text("1", encoding="utf-8")

                r_launch_race = subprocess.run(
                    ["bash", str(launch_race_script), "--force-config", "--cameras", "wide", "--focus-distance", "0.2"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(r_launch_race.returncode, 0)
                self.assertNotIn("REACHED_MUTATION", r_launch_race.stdout)
                self.assertTrue(lock_flag.exists(), f"service not restored after launch-window SIGTERM: {r_launch_race.stderr}")
                launch_lines = [ln.strip() for ln in launch_order_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertNotIn("LOCK_BUSY", launch_lines, f"service restarted while probe still held flock: {launch_lines}")
                self.assertIn("WORKER_EXITED", launch_lines, f"worker exit not recorded: {launch_lines}")
                self.assertIn("SERVICE_STARTED", launch_lines, f"service start not recorded: {launch_lines}")
                self.assertLess(
                    launch_lines.index("WORKER_EXITED"),
                    launch_lines.index("SERVICE_STARTED"),
                    f"service restarted before flock worker exited: {launch_lines}",
                )

                # Path 4: Failed `systemctl stop` that actually stops the service must keep
                # restoration armed and restart the previously active service before exiting.
                fake_systemctl.write_text(
                    "#!/bin/sh\n"
                    f'echo "$@" >> "{svc_log}"\n'
                    'case "$1" in\n'
                    f'  is-active) [ -f "{lock_flag}" ] ;;\n'
                    f'  stop) rm -f "{lock_flag}"; exit 1 ;;\n'
                    f'  start) touch "{lock_flag}" ;;\n'
                    "esac\n",
                    encoding="utf-8",
                )
                os.chmod(fake_systemctl, 0o755)
                svc_log.write_text("", encoding="utf-8")
                lock_flag.write_text("1", encoding="utf-8")
                r_fail_stop = subprocess.run(
                    ["bash", str(busy_script), "--force-config", "--cameras", "wide", "--focus-distance", "0.2"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_fail_stop.returncode, 1, r_fail_stop.stderr)
                self.assertIn("failed to pause", r_fail_stop.stderr)
                self.assertNotIn("REACHED_MUTATION", r_fail_stop.stdout)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), orig_cfg)
                self.assertFalse(install_lib.exists())
                self.assertTrue(lock_flag.exists(), f"previously active service left offline after failed stop: {r_fail_stop.stderr}")
                self.assertIn("start frigate-camera.service", svc_log.read_text(encoding="utf-8"))

        # Publisher must fail fast with exit code 2 without retrying when camera CLI exits with code 2
        call_count = [0]

        def fake_run_once(**_kwargs):
            call_count[0] += 1
            return [2, 0, 0]

        with (
            mock.patch.object(pub_mod.shutil, "which", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(pub_mod, "is_tcp_reachable", return_value=True),
            mock.patch.object(pub_mod, "run_once_multi", side_effect=fake_run_once),
        ):
            rc = pub_mod.main(["--stream", "0.3=rtsp://127.0.0.1:8554/pixel_ultrawide", "--focus-distance", "0.2"])
        self.assertEqual(rc, 2)
        self.assertEqual(call_count[0], 1)

        with self.assertRaises(ValueError):
            pub_mod.build_multi_pipeline_commands(
                camera_cli=pathlib.Path("/usr/local/bin/camera-ctl"),
                mfc_cli=pathlib.Path("/usr/local/bin/mfc-encode"),
                ffmpeg_bin="/usr/bin/ffmpeg",
                streams_with_fds=[("0.2", 5, "rtsp://127.0.0.1:8554/pixel_wide")],
                width=1280,
                height=720,
                fps=15,
                bitrate=2_000_000,
                gop=30,
                warmup=15,
                night_mode="bogus",
            )


class TestRangoFrigateSupport(unittest.TestCase):
    def test_rango_camera_wave6_vpu_and_buenos_tpu_support(self) -> None:
        setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
        for p in (BRIDGE_PATH, PUB_PATH, CFG_PATH, setup_path):
            self.assertNotIn(b"\r", p.read_bytes(), f"CRLF detected in {p.name}")

        # GS101 aliases stay intact alongside Pixel 10 Pro Fold (rango) foldable front aliases.
        for alias, expected in (
            ("rear", ("0", "pixel_rear")),
            ("front", ("1", "pixel_front")),
            ("wide", ("0.2", "pixel_wide")),
            ("ultrawide", ("0.3", "pixel_ultrawide")),
            ("telephoto", ("0.4", "pixel_telephoto")),
            ("tele", ("0.4", "pixel_telephoto")),
            ("front_outer", ("1.5", "pixel_front_outer")),
            ("outer_front", ("1.5", "pixel_front_outer")),
            ("front_inner", ("1.6", "pixel_front_inner")),
            ("inner_front", ("1.6", "pixel_front_inner")),
        ):
            self.assertEqual(cfg_mod.CAMERA_ALIASES[alias], expected)

        self.assertEqual(
            cfg_mod.resolve_camera_selection("front_outer"),
            [("pixel_front_outer", "1.5")],
        )
        self.assertEqual(
            cfg_mod.resolve_camera_selection("front_inner"),
            [("pixel_front_inner", "1.6")],
        )
        self.assertEqual(
            cfg_mod.resolve_camera_selection("wide,telephoto"),
            [("pixel_wide", "0.2"), ("pixel_telephoto", "0.4")],
        )
        self.assertEqual(
            cfg_mod.resolve_camera_selection("rear,front"),
            [("pixel_rear", "0"), ("pixel_front", "1")],
        )


class TestFlameVenusFrigateSupport(unittest.TestCase):
    def test_render_config_v4l2m2m_hwaccel_options(self) -> None:
        cfg_none = cfg_mod.render_config_yml(
            [],
            rtsp_cameras=[("front", "rtsp://192.0.2.10:554/stream1")],
            detector="cpu",
            cpu_threads=4,
            hwaccel="none",
        )
        self.assertNotIn("hwaccel_args:", cfg_none)

        cfg_h264 = cfg_mod.render_config_yml(
            [],
            rtsp_cameras=[("front", "rtsp://192.0.2.10:554/stream1")],
            detector="cpu",
            cpu_threads=4,
            hwaccel="v4l2m2m-h264",
        )
        self.assertIn("ffmpeg:\n  hwaccel_args:\n    - -c:v\n    - h264_v4l2m2m\n", cfg_h264)

        cfg_hevc = cfg_mod.render_config_yml(
            [],
            rtsp_cameras=[("front", "rtsp://192.0.2.10:554/stream1")],
            detector="cpu",
            cpu_threads=4,
            hwaccel="v4l2m2m-hevc",
        )
        self.assertIn("ffmpeg:\n  hwaccel_args:\n    - -c:v\n    - hevc_v4l2m2m\n", cfg_hevc)

        with self.assertRaises(ValueError):
            cfg_mod.render_config_yml([], detector="cpu", hwaccel="bogus")

    def test_setup_sh_and_udev_wire_qcom_venus_decoder(self) -> None:
        setup_text = (REPO_ROOT / "examples" / "frigate" / "setup.sh").read_text(encoding="utf-8")
        udev_text = (
            REPO_ROOT / "rootfs" / "overlay" / "etc" / "udev" / "rules.d" / "90-headless-hw-access.rules"
        ).read_text(encoding="utf-8")
        self.assertIn("qcom-venus-decoder", udev_text)
        self.assertIn('SYMLINK+="qcom-venus-decoder"', udev_text)

        # Verify config_has_v4l2m2m_hwaccel() detects active V4L2 M2M args and ignores comments
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            cfg_active = base / "active.yml"
            cfg_active.write_text("ffmpeg:\n  hwaccel_args:\n    - -c:v\n    - h264_v4l2m2m\n", encoding="utf-8")
            self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_active))
            r_act = subprocess.run([sys.executable, str(CFG_PATH), "has-v4l2m2m-hwaccel", str(cfg_active)], capture_output=True, text=True)
            self.assertEqual(r_act.returncode, 0)

            cfg_commented = base / "commented.yml"
            cfg_commented.write_text("# ffmpeg:\n#   hwaccel_args: [-c:v, h264_v4l2m2m]\nversion: 0.16-0\n", encoding="utf-8")
            self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_commented))
            r_cmt = subprocess.run([sys.executable, str(CFG_PATH), "has-v4l2m2m-hwaccel", str(cfg_commented)], capture_output=True, text=True)
            self.assertEqual(r_cmt.returncode, 1)

            # Built-in Frigate V4L2 M2M presets (top-level & per-camera/per-input) MUST also be detected
            cfg_preset = base / "preset.yml"
            cfg_preset.write_text("ffmpeg:\n  hwaccel_args: preset-rpi-64-h264\n", encoding="utf-8")
            self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_preset))

            cfg_cam_preset = base / "cam-preset.yml"
            cfg_cam_preset.write_text(
                "cameras:\n  front:\n    ffmpeg:\n      inputs:\n        - path: rtsp://192.0.2.10/s\n          hwaccel_args: preset-rpi-64-h265\n",
                encoding="utf-8",
            )
            self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_cam_preset))

            cfg_non_v4l2 = base / "vaapi.yml"
            cfg_non_v4l2.write_text("ffmpeg:\n  hwaccel_args: preset-vaapi\ncameras:\n  h264_v4l2m2m_cam:\n    enabled: true\n", encoding="utf-8")
            self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_non_v4l2))

            # Pure-stdlib fallback (PyYAML unavailable) must also detect flow mappings, quoted keys, and folded scalars
            cfg_flow = base / "flow.yml"
            cfg_flow.write_text(
                "cameras:\n  front:\n    ffmpeg:\n      inputs:\n        - {path: rtsp://192.0.2.10/s, hwaccel_args: preset-rpi-64-h264}\n",
                encoding="utf-8",
            )
            cfg_quoted = base / "quoted.yml"
            cfg_quoted.write_text('ffmpeg:\n  "hwaccel_args": preset-rpi-64-h265\n', encoding="utf-8")
            cfg_folded_bare = base / "folded-bare.yml"
            cfg_folded_bare.write_text("ffmpeg:\n  hwaccel_args: >\n    -c:v\n    h264_v4l2m2m\n", encoding="utf-8")
            cfg_folded = base / "folded.yml"
            cfg_folded.write_text("ffmpeg:\n  hwaccel_args: |2-\n    -c:v\n    h264_v4l2m2m\n", encoding="utf-8")
            cfg_flow_sibling = base / "flow-sibling.yml"
            cfg_flow_sibling.write_text(
                "ffmpeg: {hwaccel_args: preset-vaapi, output_args: '-c:v h264_v4l2m2m'}\n",
                encoding="utf-8",
            )
            cfg_multiline_flow_sibling = base / "multiline-flow-sibling.yml"
            cfg_multiline_flow_sibling.write_text(
                "ffmpeg: {hwaccel_args: [\n  -hwaccel,\n  vaapi], output_args: '-c:v h264_v4l2m2m'}\n",
                encoding="utf-8",
            )
            with mock.patch.dict(sys.modules, {"yaml": None}):
                self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_flow))
                self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_quoted))
                self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_folded_bare))
                self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_folded))
                self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_flow_sibling))
                self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_multiline_flow_sibling))
                self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_non_v4l2))

            # Verify setup.sh's hwaccel + legacy override migration logic:
            # 1. Fails closed without deleting docker-compose.hwaccel.yml or operator override when retained config needs Venus (including preset-rpi-64-h264)
            # 2. Unmodified 5-line legacy override is migrated & removed
            # 3. Customized legacy override (keeping line-1 comment) is preserved AND appended to COMPOSE_ARGS
            if os.name == "posix":
                helper_start = setup_text.index("is_unmodified_legacy_hwaccel_override() {\n")
                helper_end = setup_text.index('\nif [[ "${DO_TEARDOWN}" == "1" ]]; then', helper_start)
                helper_bash = setup_text[helper_start:helper_end]

                block_start = setup_text.index('RETAINED_CONFIG_USES_V4L2M2M="0"\n')
                block_end = setup_text.index('\nif [[ "${FORCE_CONFIG}" == "1"', block_start)
                hwaccel_bash = setup_text[block_start:block_end]

                state_dir = base / "state"
                (state_dir / "config").mkdir(parents=True)
                cfg_file = state_dir / "config" / "config.yml"
                cfg_file.write_text("ffmpeg:\n  hwaccel_args: preset-rpi-64-h264\n", encoding="utf-8")
                hw_file = state_dir / "docker-compose.hwaccel.yml"
                hw_file.write_text("# Auto-generated\nservices:\n  frigate:\n    devices:\n      - /dev/qcom-venus-decoder:/dev/video10\n", encoding="utf-8")
                user_ovr = state_dir / "docker-compose.override.yml"
                user_ovr.write_text("# Operator custom override\nservices:\n  frigate:\n    mem_limit: 2g\n", encoding="utf-8")

                harness = (
                    "set -euo pipefail\n"
                    f"SCRIPT_DIR={REPO_ROOT / 'examples' / 'frigate'}\n"
                    f"STATE_DIR={state_dir}\n"
                    f"CONFIG_PATH={cfg_file}\n"
                    f"HWACCEL_COMPOSE={hw_file}\n"
                    f"LEGACY_HWACCEL_OVERRIDE={user_ovr}\n"
                    + helper_bash
                    + "\nFORCE_CONFIG=0\n"
                    "HWACCEL=none\n"
                    "HWACCEL_MODE=auto\n"
                    "COMPOSE_ARGS=(-f dummy.yml)\n"
                    + hwaccel_bash
                )
                rb = subprocess.run(["bash", "-c", harness], capture_output=True, text=True)
                self.assertEqual(rb.returncode, 2, rb.stderr)
                self.assertIn("Qualcomm Venus decoder is currently unavailable", rb.stderr)
                self.assertTrue(hw_file.is_file(), "docker-compose.hwaccel.yml must be preserved on Venus outage")
                self.assertEqual(user_ovr.read_text(encoding="utf-8"), "# Operator custom override\nservices:\n  frigate:\n    mem_limit: 2g\n")

                # 2. Unmodified legacy override is removed when migrating to docker-compose.hwaccel.yml
                legacy_unmod = (
                    "# Auto-generated by examples/frigate/setup.sh for hardware V4L2 M2M video decode (v4l2m2m-h264).\n"
                    "services:\n"
                    "  frigate:\n"
                    "    devices:\n"
                    "      - /dev/qcom-venus-decoder:/dev/video10\n"
                )
                user_ovr.write_text(legacy_unmod, encoding="utf-8")
                harness_mig = (
                    "set -euo pipefail\n"
                    f"SCRIPT_DIR={REPO_ROOT / 'examples' / 'frigate'}\n"
                    f"STATE_DIR={state_dir}\n"
                    f"CONFIG_PATH={cfg_file}\n"
                    f"HWACCEL_COMPOSE={hw_file}\n"
                    f"LEGACY_HWACCEL_OVERRIDE={user_ovr}\n"
                    + helper_bash
                    + "\nFORCE_CONFIG=0\n"
                    "HWACCEL=v4l2m2m-h264\n"
                    "HWACCEL_MODE=auto\n"
                    "V4L2_DECODER_DEV=/dev/qcom-venus-decoder\n"
                    "COMPOSE_ARGS=(-f dummy.yml)\n"
                    + hwaccel_bash
                    + '\nprintf "%s\\n" "${COMPOSE_ARGS[@]}"\n'
                )
                rmig = subprocess.run(["bash", "-c", harness_mig], capture_output=True, text=True)
                self.assertEqual(rmig.returncode, 0, rmig.stderr)
                self.assertFalse(user_ovr.exists(), "Unmodified legacy override should be removed after migration")
                self.assertIn(str(hw_file), rmig.stdout)
                self.assertNotIn(str(user_ovr), rmig.stdout)

                # 3. Edited legacy override (extra line OR custom device /dev/video42) is preserved AND included in COMPOSE_ARGS last
                legacy_edited = legacy_unmod + "    mem_limit: 2g\n"
                user_ovr.write_text(legacy_edited, encoding="utf-8")
                red = subprocess.run(["bash", "-c", harness_mig], capture_output=True, text=True)
                self.assertEqual(red.returncode, 0, red.stderr)
                self.assertEqual(user_ovr.read_text(encoding="utf-8"), legacy_edited)
                args_out = red.stdout.splitlines()
                self.assertEqual(args_out[-2:], ["-f", str(user_ovr)])
                self.assertIn(str(hw_file), args_out)

                legacy_custom_dev = legacy_unmod.replace("/dev/qcom-venus-decoder", "/dev/video42")
                user_ovr.write_text(legacy_custom_dev, encoding="utf-8")
                rcust = subprocess.run(["bash", "-c", harness_mig], capture_output=True, text=True)
                self.assertEqual(rcust.returncode, 0, rcust.stderr)
                self.assertEqual(user_ovr.read_text(encoding="utf-8"), legacy_custom_dev)
                self.assertEqual(rcust.stdout.splitlines()[-2:], ["-f", str(user_ovr)])


class TestFrigateBugRegressions(unittest.TestCase):
    def test_onnx_model_path_yaml_quoting_and_active_check(self) -> None:
        # BUG029: special YAML tokens in onnx_model_path must be quoted so YAML parses as str.
        for special_path in ("/models/foo:", "null", "~", "{evil:1}", "[1,2]", "&anc", "*anc", "!tag"):
            rendered = cfg_mod.render_config_yml([], detector="onnx", onnx_model_path=special_path)
            self.assertIn(f'  path: "{special_path}"\n', rendered)
            with tempfile.TemporaryDirectory() as td:
                cfg = pathlib.Path(td) / "config.yml"
                cfg.write_text(rendered, encoding="utf-8")
                self.assertTrue(
                    cfg_mod.config_has_active_model_path(cfg),
                    f"expected active model.path for {special_path!r}",
                )
                try:
                    import yaml  # type: ignore[import-not-found]
                except ImportError:
                    yaml = None
                if yaml is not None:
                    doc = yaml.safe_load(rendered)
                    self.assertEqual(doc["model"]["path"], special_path)

    def test_quote_aware_strip_comment_and_yaml_scanners(self) -> None:
        # BUG031: quoted ' #' must not be truncated by _strip_comment.
        self.assertEqual(
            cfg_mod._strip_comment('  path: "rtsp://u:p #w@host/s"  # trailing'),
            '  path: "rtsp://u:p #w@host/s"',
        )
        self.assertEqual(
            cfg_mod._strip_comment("  hwaccel_args: ['-c:v', 'foo #bar', 'h264_v4l2m2m'] # cmt"),
            "  hwaccel_args: ['-c:v', 'foo #bar', 'h264_v4l2m2m']",
        )

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            # BUG033: already-disabled YAML booleans (off/no/0/"false") must not report changed.
            for disabled_tok in ("off", "no", "0", '"false"', "'false'"):
                cfg = base / "disabled.yml"
                orig = f"cameras:\n  pixel_cam:\n    enabled: {disabled_tok}\n"
                cfg.write_text(orig, encoding="utf-8")
                changed, names = cfg_mod.disable_internal_cameras_in_yaml(cfg)
                self.assertFalse(changed, f"expected unchanged for enabled: {disabled_tok}")
                self.assertEqual(names, [])
                self.assertEqual(cfg.read_text(encoding="utf-8"), orig)

            # BUG034: zero-indented sequences under detectors.<name>: and model: must parse cleanly.
            cfg_seq = base / "zero_seq.yml"
            cfg_seq.write_text(
                "detectors:\n"
                "  onnx:\n"
                "    type: onnx\n"
                "    extra_args:\n"
                "    - a\n"
                "    - b\n"
                "model:\n"
                "  labels:\n"
                "  - person\n"
                "  path: /models/m.onnx\n",
                encoding="utf-8",
            )
            self.assertEqual(cfg_mod.inspect_config_detector(cfg_seq), "onnx")
            self.assertTrue(cfg_mod.config_has_active_model_path(cfg_seq))

            # BUG032: broken YAML fails closed under PyYAML; stdlib fallback avoids false pos/neg.
            cfg_broken = base / "broken.yml"
            cfg_broken.write_text("ffmpeg: [unclosed\n", encoding="utf-8")
            try:
                import yaml  # type: ignore[import-not-found]
            except ImportError:
                yaml = None
            if yaml is not None:
                with self.assertRaises(ValueError):
                    cfg_mod.config_has_v4l2m2m_hwaccel(cfg_broken)

            cfg_qhash = base / "qhash.yml"
            cfg_qhash.write_text('ffmpeg:\n  hwaccel_args: ["-c:v", "foo #bar", "h264_v4l2m2m"]\n', encoding="utf-8")
            cfg_ml_flow = base / "ml_flow.yml"
            cfg_ml_flow.write_text(
                "ffmpeg: {\n  hwaccel_args: preset-vaapi,\n  output_args: '-c:v h264_v4l2m2m'\n}\n",
                encoding="utf-8",
            )
            cfg_seq_sib = base / "seq_sib.yml"
            cfg_seq_sib.write_text(
                "cameras:\n  front:\n    ffmpeg:\n      inputs:\n"
                "        - hwaccel_args:\n          output_args: -c:v h264_v4l2m2m\n",
                encoding="utf-8",
            )
            cfg_non_section = base / "non_section.yml"
            cfg_non_section.write_text(
                'mqtt:\n  topic_prefix: "hwaccel_args: h264_v4l2m2m"\n'
                'cameras:\n  front:\n    name: "hwaccel_args: h264_v4l2m2m"\n',
                encoding="utf-8",
            )
            cfg_flow_seq_scalar = base / "flow_seq_scalar.yml"
            cfg_flow_seq_scalar.write_text(
                'cameras:\n  front:\n    ffmpeg:\n'
                '      inputs: [{path: "rtsp://cam/1", hwaccel_args: preset-rpi-64-h264}]\n',
                encoding="utf-8",
            )
            cfg_flow_seq_list = base / "flow_seq_list.yml"
            cfg_flow_seq_list.write_text(
                'cameras:\n  front:\n    ffmpeg:\n'
                '      inputs: [{path: "rtsp://cam/1", hwaccel_args: ["-c:v", "h264_v4l2m2m"]}]\n',
                encoding="utf-8",
            )
            cfg_flow_seq_sibling = base / "flow_seq_sibling.yml"
            cfg_flow_seq_sibling.write_text(
                'cameras:\n  front:\n    ffmpeg:\n'
                '      inputs: [{path: "rtsp://cam/1", hwaccel_args: preset-vaapi, output_args: ["-c:v", "h264_v4l2m2m"]}]\n',
                encoding="utf-8",
            )
            with mock.patch.dict(sys.modules, {"yaml": None}):
                self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_qhash))
                self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_ml_flow))
                self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_seq_sib))
                self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_non_section))
                self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_flow_seq_scalar))
                self.assertTrue(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_flow_seq_list))
                self.assertFalse(cfg_mod.config_has_v4l2m2m_hwaccel(cfg_flow_seq_sibling))

    def test_terminate_procs_and_pipe_cleanup_on_errors(self) -> None:
        # BUG027: TimeoutExpired after SIGKILL must not abort terminating remaining processes.
        p1 = mock.Mock()
        p1.poll.return_value = None
        p1.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="mfc", timeout=1),
            subprocess.TimeoutExpired(cmd="mfc", timeout=2),
        ]
        p2 = mock.Mock()
        p2.poll.return_value = None
        p2.wait.return_value = 0

        pub_mod._terminate_procs([p1, p2])
        p1.kill.assert_called_once()
        p2.terminate.assert_called_once()
        p2.wait.assert_called_once()

        # Pipe stdout FD closed when downstream Popen raises OSError.
        fake_stdout = mock.Mock()
        p_cam = mock.Mock()
        p_cam.stdout = fake_stdout
        p_cam.poll.return_value = 0
        p_cam.returncode = 0
        with mock.patch.object(
            pub_mod.subprocess, "Popen", side_effect=[p_cam, OSError("spawn failed")]
        ):
            with self.assertRaises(OSError):
                pub_mod.run_once(["cam"], ["mfc"], ["ff"], [False])
        fake_stdout.close.assert_called_once()

    def test_tpu_serve_client_partial_write_and_error_cleanup(self) -> None:
        # BUG040: _write_all retries short writes on unbuffered pipes.
        chunks: list[bytes] = []

        class PartialWriter:
            def __init__(self) -> None:
                self.flushed = False

            def write(self, data: bytes | memoryview) -> int:
                raw = bytes(data)
                take = min(5, len(raw))
                chunks.append(raw[:take])
                return take

            def flush(self) -> None:
                self.flushed = True

        pw = PartialWriter()
        payload = b"0123456789abcdef"
        bridge_mod._write_all(pw, payload)
        self.assertEqual(b"".join(chunks), payload)
        self.assertTrue(pw.flushed)

        # BUG041: TpuServeClient.start() cleans up proc + pipes and preserves input_bytes_len on malformed header.
        meta = {
            "num_anchors": 2,
            "num_classes": 2,
            "has_background_class": True,
            "scales": {"y": 10.0, "x": 10.0, "h": 5.0, "w": 5.0},
            "anchors_f32_b64": base64.b64encode(struct.pack("<8f", *([0.5, 0.5, 0.2, 0.2] * 2))).decode(),
            "input": {"shape": [1, 4, 4, 3], "dtype": "uint8"},
            "boxes": {"name": "boxes", "dtype": "uint8", "scale": 1.0, "zero_point": 0},
            "scores": {"name": "scores", "dtype": "uint8", "scale": 1.0, "zero_point": 0},
        }
        dec = bridge_mod.SsdDecoder(meta)
        fake_proc = mock.Mock()
        fake_proc.poll.return_value = None
        fake_proc.stdout = mock.Mock()
        fake_proc.stdin = mock.Mock()
        fake_proc.stdout.readline.return_value = b'{"status":"ready","inputs":["not-a-dict"],"outputs":[]}\n'
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="tpu", timeout=3), 0]
        with mock.patch.object(bridge_mod.subprocess, "Popen", return_value=fake_proc):
            cli = bridge_mod.TpuServeClient(pathlib.Path("/tmp/fake.dgc"), dec)
            with self.assertRaises(RuntimeError):
                cli.start()
            self.assertEqual(cli.input_bytes_len, dec.input_bytes_len)
            fake_proc.terminate.assert_called_once()
            fake_proc.kill.assert_called_once()
            fake_proc.stdin.close.assert_called_once()
            fake_proc.stdout.close.assert_called_once()

    def test_setup_sh_decimal_focus_preflight_and_non_mutating_disable_internal(self) -> None:
        if os.name != "posix":
            return
        setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
        setup_text = setup_path.read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_bin = base / "bin"
            fake_bin.mkdir()
            (fake_bin / "id").write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
            os.chmod(fake_bin / "id", 0o755)
            # BUG287: setup.sh accepts valid Decimal focus notations (.5, 1e-6) via frigate_config.py
            per_cam_cli = base / "camera-ctl"
            per_cam_cli.write_text(
                "#!/bin/sh\necho 'usage: --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance SPEC=D|auto'\n",
                encoding="utf-8",
            )
            os.chmod(per_cam_cli, 0o755)
            per_cam_worker = base / "worker"
            per_cam_worker.write_bytes(
                b"\x7fELF\x00--night-mode\x00--max-exposure-ms\x00--max-iso\x00"
                b"--night-target-luma\x00--ev-comp\x00--focus-distance\x00SPEC=D|auto\x00"
            )
            preflight_end = setup_text.index("# Validate camera selection and build publisher --stream args")
            pf = base / "pf_dec.sh"
            pf.write_text(
                setup_text[:preflight_end]
                .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
                .replace("/usr/local/bin/camera-ctl", str(per_cam_cli))
                .replace("/usr/local/lib/headless-camera/headless-camera-worker", str(per_cam_worker))
                + "\necho OK\n",
                encoding="utf-8",
            )
            os.chmod(pf, 0o755)
            env = dict(os.environ)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            env["HEADLESS_FRIGATE_FORCE_GS101_TPU"] = "1"
            env["HEADLESS_FRIGATE_FORCE_GS101_CAMERA"] = "1"
            for fd_val in (".5", "+0.5", "1e-6", "wide=.5,telephoto=1e-6"):
                r = subprocess.run(
                    ["bash", str(pf), "--cameras", "wide,telephoto", "--focus-distance", fd_val],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r.returncode, 0, f"expected rc=0 for {fd_val!r}: {r.stderr}")

            # BUG037: disable-internal must NOT mutate config.yml if docker preflight fails.
            state_dir = base / "state"
            (state_dir / "config").mkdir(parents=True)
            cfg_file = state_dir / "config" / "config.yml"
            orig_cfg = (
                "detectors:\n  cpu1:\n    type: cpu\n"
                "cameras:\n  pixel_wide:\n    enabled: true\n"
            )
            cfg_file.write_text(orig_cfg, encoding="utf-8")
            harness = base / "no_docker_setup.sh"
            harness.write_text(
                setup_text
                .replace('SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"', f'SCRIPT_DIR="{REPO_ROOT / "examples" / "frigate"}"')
                .replace('STATE_DIR="/var/lib/headless-frigate"', f'STATE_DIR="{state_dir}"')
                .replace("command -v docker", "false"),
                encoding="utf-8",
            )
            os.chmod(harness, 0o755)
            env_nodocker = dict(env)
            env_nodocker["HEADLESS_FRIGATE_FORCE_GS101_TPU"] = "0"
            env_nodocker["HEADLESS_FRIGATE_FORCE_GS101_CAMERA"] = "0"
            env_nodocker["HEADLESS_FRIGATE_V4L2_DECODER"] = "none"
            r_nd = subprocess.run(
                ["bash", str(harness), "--no-camera"],
                env=env_nodocker,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_nd.returncode, 1)
            self.assertIn("docker is not installed", r_nd.stderr)
            self.assertEqual(
                cfg_file.read_text(encoding="utf-8"),
                orig_cfg,
                "config.yml was mutated before docker preflight failed",
            )

            # BUG038: offline ip route failure under pipefail must fall back without aborting.
            ip_fail = fake_bin / "ip"
            ip_fail.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
            os.chmod(ip_fail, 0o755)
            hn_ok = fake_bin / "hostname"
            hn_ok.write_text("#!/bin/sh\necho '10.20.30.40'\n", encoding="utf-8")
            os.chmod(hn_ok, 0o755)
            ip_start = setup_text.index('LAN_IP="$(')
            ip_end = setup_text.index('\necho "=== Done! ==="', ip_start)
            r_ip = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + setup_text[ip_start:ip_end] + '\necho "IP=${LAN_IP}"\n'],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_ip.returncode, 0, r_ip.stderr)
            self.assertIn("IP=10.20.30.40", r_ip.stdout)


if __name__ == "__main__":
    unittest.main()
