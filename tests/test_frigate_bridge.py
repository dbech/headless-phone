#!/usr/bin/env python3
"""Unit tests for examples/frigate/tpu-zmq-bridge.py and camera-mfc-publisher.py."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BRIDGE_PATH = REPO_ROOT / "examples" / "frigate" / "tpu-zmq-bridge.py"
PUB_PATH = REPO_ROOT / "examples" / "frigate" / "camera-mfc-publisher.py"
CFG_PATH = REPO_ROOT / "examples" / "frigate" / "frigate_config.py"


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bridge_mod = _load_module("frigate_tpu_zmq_bridge", BRIDGE_PATH)
pub_mod = _load_module("frigate_camera_mfc_publisher", PUB_PATH)
cfg_mod = _load_module("frigate_config_helper", CFG_PATH)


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
            self.assertEqual(cli.box_out_idx, 1)
            self.assertEqual(cli.score_out_idx, 0)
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
                side_effect=bridge_mod.subprocess.TimeoutExpired(cmd=["headless-tpu.py"], timeout=5),
            ):
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    bridge_mod.compile_ssd_model_on_device(
                        b"TFL3DATA", "cpu_model.tflite", cache_dir, strip_timeout_s=5
                    )

    def test_setup_script_restarts_services_and_reconciles_no_camera_config(self) -> None:
        setup_path = REPO_ROOT / "examples" / "frigate" / "setup.sh"
        setup_text = setup_path.read_text(encoding="utf-8")
        # Re-running setup.sh must restart updated systemd units and Frigate on in-place upgrades
        self.assertIn("systemctl restart headless-frigate-tpu.service", setup_text)
        self.assertIn("systemctl restart headless-frigate-camera.service", setup_text)
        self.assertIn('docker compose -f "${STATE_DIR}/docker-compose.yml" restart frigate', setup_text)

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
        self.assertIn('pixel_ultrawide: ""', rendered)
        self.assertIn('pixel_telephoto: ""', rendered)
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
                block_end = setup_text.index("\nfor req in /usr/local/bin/headless-tpu.py", block_start)
                reconcile_bash = setup_text[block_start:block_end]
                stop_block_start = setup_text.index("else\n  systemctl disable --now headless-frigate-camera.service")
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
                    f"CONFIG_PATH={cfg_file}\n"
                    "systemctl() { touch " + str(marker_file) + "; }\n"
                    + reconcile_bash
                    + "\nsystemctl disable --now headless-frigate-camera.service\n"
                )
                rb = subprocess.run(["bash", "-c", harness], capture_output=True, text=True)
                self.assertEqual(rb.returncode, 2, rb.stderr)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), block_scalar_cfg)
                self.assertFalse(marker_file.exists())

                # Verify --camera rejects a two-camera list via actual setup.sh arg parsing (with stubbed id=0)
                fake_bin = pathlib.Path(td) / "bin"
                fake_bin.mkdir()
                fake_id = fake_bin / "id"
                fake_id.write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
                os.chmod(fake_id, 0o755)
                env_fake = dict(os.environ)
                env_fake["PATH"] = f"{fake_bin}:{env_fake.get('PATH', '')}"
                r_single = subprocess.run(
                    ["bash", str(setup_path), "--camera", "rear,front"],
                    env=env_fake,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(r_single.returncode, 2)
                self.assertIn("single camera only", r_single.stderr)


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
            camera_cli=pathlib.Path("/usr/local/bin/headless-camera.py"),
            mfc_cli=pathlib.Path("/usr/local/bin/headless-mfc-encode.py"),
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
                camera_cli=pathlib.Path("/usr/local/bin/headless-camera.py"),
                mfc_cli=pathlib.Path("/usr/local/bin/headless-mfc-encode.py"),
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
            camera_cli=pathlib.Path("/usr/local/bin/headless-camera.py"),
            mfc_cli=pathlib.Path("/usr/local/bin/headless-mfc-encode.py"),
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
        args_conflict = pub_mod.build_parser().parse_args(
            ["--camera", "0", "--stream", "0.3=rtsp://127.0.0.1:8554/pixel_ultrawide"]
        )
        with self.assertRaises(ValueError):
            pub_mod.resolve_cli_targets(args_conflict)


if __name__ == "__main__":
    unittest.main()
