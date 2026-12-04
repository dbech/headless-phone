#!/usr/bin/env python3
"""ZeroMQ IPC detector bridge for Frigate NVR on Google Tensor Edge TPU (/dev/abrolhos).

Implements Frigate's built-in `type: zmq` detector protocol (`zmq_ipc.py`) over
a local ZMQ REP IPC socket, backed by a persistent `headless-tpu.py serve` worker
process running on the Pixel 6 / 6 Pro Google Tensor Edge TPU.

Highlights:
  - Works with stock, unmodified `ghcr.io/blakeblackshear/frigate:stable`.
  - No privileged Docker containers and no /dev/abrolhos passthrough needed.
  - Accepts Frigate's built-in `/cpu_model.tflite` automatically via ZMQ model
    transfer on first startup, strips CPU post-processing, compiles natively to
    an Abrolhos `.dgc` executable (~0.7s), caches it, and runs hardware TPU
    inference at ~3-4 ms/frame (~250-300 FPS).
  - Performs fast vectorized NumPy SSD box decoding + per-class NMS (<0.5 ms),
    with a pure-Python fallback if NumPy is unavailable.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import re
import signal
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any

try:
    import numpy as np
except ImportError:  # Pure-Python fallback when NumPy is not installed
    np = None  # type: ignore[assignment]

try:
    import zmq
except ImportError:  # Allowed for unit tests exercising pure-Python protocol helpers
    zmq = None  # type: ignore[assignment]


DEFAULT_ENDPOINT = "ipc:///run/headless-frigate/zmq_detector"
DEFAULT_CACHE_DIR = pathlib.Path("/var/lib/headless-frigate/models")
DEFAULT_TPU_CLI = pathlib.Path("/usr/local/bin/headless-tpu.py")
DEFAULT_POWER_STATE = 6
DEFAULT_SCORE_THRESHOLD = 0.10
DEFAULT_IOU_THRESHOLD = 0.50
MAX_FRIGATE_DETECTIONS = 20
FRIGATE_OUTPUT_BYTES = MAX_FRIGATE_DETECTIONS * 6 * 4  # (20, 6) float32 = 480 bytes
MAX_MODEL_UPLOAD_BYTES = 128 * 1024 * 1024  # 128 MiB safety cap
DEFAULT_STRIP_TIMEOUT_S = 60
DEFAULT_COMPILE_TIMEOUT_S = 120

_SAFE_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ZERO_DETECTIONS_BYTES = b"\x00" * FRIGATE_OUTPUT_BYTES


# ---------------------------------------------------------------------------
# Helpers: safe model naming, SSD decoder (NumPy + stdlib fallback)
# ---------------------------------------------------------------------------


def sanitize_model_name(raw_name: str) -> str:
    """Validate and return a safe basename for model caching (blocks path traversal)."""
    if not isinstance(raw_name, str):
        raise ValueError("model_name must be a string")
    stripped = raw_name.strip()
    if not stripped or "/" in stripped or "\\" in stripped or stripped in (".", ".."):
        raise ValueError(f"invalid model_name: {raw_name!r}")
    if not _SAFE_MODEL_NAME_RE.match(stripped):
        raise ValueError(f"unsupported characters in model_name: {raw_name!r}")
    return stripped


def ipc_socket_path(endpoint: str) -> pathlib.Path | None:
    """Extract filesystem path from an `ipc://` ZMQ endpoint, or None for other transports."""
    if endpoint.startswith("ipc://"):
        raw = endpoint[len("ipc://") :]
        if raw and not raw.startswith("@"):
            return pathlib.Path(raw)
    return None


def _compute_iou_py(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    iy0 = max(a[0], b[0])
    ix0 = max(a[1], b[1])
    iy1 = min(a[2], b[2])
    ix1 = min(a[3], b[3])
    inter = max(0.0, iy1 - iy0) * max(0.0, ix1 - ix0)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return (inter / denom) if denom > 0.0 else 0.0


class SsdDecoder:
    """Decodes stripped SSD TPU output tensors into Frigate's (20, 6) float32 wire format."""

    def __init__(
        self,
        meta: dict[str, Any],
        *,
        score_threshold: float = DEFAULT_SCORE_THRESHOLD,
        iou_threshold: float = DEFAULT_IOU_THRESHOLD,
        max_detections: int = MAX_FRIGATE_DETECTIONS,
    ) -> None:
        self.meta = meta
        self.score_threshold = float(score_threshold)
        self.iou_threshold = float(iou_threshold)
        self.max_detections = int(max_detections)

        self.num_anchors = int(meta["num_anchors"])
        self.num_classes = int(meta["num_classes"])
        self.has_bg = bool(meta.get("has_background_class", True))
        scales = meta["scales"]
        self.y_scale = float(scales["y"])
        self.x_scale = float(scales["x"])
        self.h_scale = float(scales["h"])
        self.w_scale = float(scales["w"])

        anc_bytes = base64.b64decode(meta["anchors_f32_b64"])
        if len(anc_bytes) != self.num_anchors * 16:
            raise ValueError(
                f"anchors byte size mismatch: got {len(anc_bytes)}, expected {self.num_anchors * 16}"
            )

        b_meta = meta["boxes"]
        s_meta = meta["scores"]
        self.box_dtype = str(b_meta["dtype"])
        self.box_scale = float(b_meta.get("scale", 1.0))
        self.box_zp = int(b_meta.get("zero_point", 0))
        self.score_dtype = str(s_meta["dtype"])
        self.score_scale = float(s_meta.get("scale", 1.0))
        self.score_zp = int(s_meta.get("zero_point", 0))

        self.box_elem_bytes = self._dtype_size(self.box_dtype)
        self.score_elem_bytes = self._dtype_size(self.score_dtype)
        self.box_bytes_len = self.num_anchors * 4 * self.box_elem_bytes
        self.score_bytes_len = self.num_anchors * self.num_classes * self.score_elem_bytes

        inp = meta.get("input") or {}
        in_shape = inp.get("shape") or [1, 320, 320, 3]
        self.input_shape = [int(d) for d in in_shape]
        self.input_dtype = str(inp.get("dtype", "uint8"))
        elem_sz = self._dtype_size(self.input_dtype)
        prod = 1
        for d in self.input_shape:
            prod *= d
        self.input_bytes_len = prod * elem_sz

        self._anc_bytes = anc_bytes
        if np is not None:
            self._anchors_np = np.frombuffer(anc_bytes, dtype=np.float32).reshape((self.num_anchors, 4)).copy()
            self._anchors_py: tuple[float, ...] | None = None
            self._box_np_dtype = self._to_np_dtype(self.box_dtype)
            self._score_np_dtype = self._to_np_dtype(self.score_dtype)
        else:
            self._anchors_np = None
            self._anchors_py = struct.unpack(f"<{self.num_anchors * 4}f", anc_bytes)
            self._box_np_dtype = None
            self._score_np_dtype = None

    @staticmethod
    def _dtype_size(dtype: str) -> int:
        if dtype in ("uint8", "int8"):
            return 1
        if dtype == "float32":
            return 4
        raise ValueError(f"unsupported tensor dtype: {dtype!r}")

    @staticmethod
    def _to_np_dtype(dtype: str) -> Any:
        assert np is not None
        if dtype == "uint8":
            return np.uint8
        if dtype == "int8":
            return np.int8
        if dtype == "float32":
            return np.float32
        raise ValueError(f"unsupported tensor dtype: {dtype!r}")

    def decode_to_frigate_bytes(self, boxes_raw: bytes, scores_raw: bytes) -> bytes:
        """Decode raw TPU output tensors into a (20, 6) little-endian float32 byte buffer."""
        if len(boxes_raw) != self.box_bytes_len:
            raise ValueError(
                f"boxes payload size {len(boxes_raw)} != expected {self.box_bytes_len}"
            )
        if len(scores_raw) != self.score_bytes_len:
            raise ValueError(
                f"scores payload size {len(scores_raw)} != expected {self.score_bytes_len}"
            )
        if np is not None and self._anchors_np is not None:
            return self._decode_numpy(boxes_raw, scores_raw)
        return self._decode_python(boxes_raw, scores_raw)

    def _decode_numpy(self, boxes_raw: bytes, scores_raw: bytes) -> bytes:
        assert np is not None and self._anchors_np is not None
        out = np.zeros((self.max_detections, 6), dtype=np.float32)

        scores_q = np.frombuffer(scores_raw, dtype=self._score_np_dtype).reshape(
            (self.num_anchors, self.num_classes)
        )
        start_cls = 1 if self.has_bg else 0
        fg_q = scores_q[:, start_cls:]

        if self.score_dtype in ("uint8", "int8") and self.score_scale > 0.0:
            # Fast quantized pre-filter before float conversion: only ~5-40 anchors survive.
            best_c_rel = np.argmax(fg_q, axis=1)
            best_q = fg_q[np.arange(self.num_anchors), best_c_rel]
            best_scores = (best_q.astype(np.float32) - np.float32(self.score_zp)) * np.float32(
                self.score_scale
            )
        else:
            fg_f = fg_q.astype(np.float32)
            best_c_rel = np.argmax(fg_f, axis=1)
            best_scores = fg_f[np.arange(self.num_anchors), best_c_rel]

        keep_idx = np.flatnonzero(best_scores >= self.score_threshold)
        if keep_idx.size == 0:
            return out.tobytes()

        boxes_q = np.frombuffer(boxes_raw, dtype=self._box_np_dtype).reshape((self.num_anchors, 4))
        sel_boxes = boxes_q[keep_idx].astype(np.float32)
        if self.box_dtype in ("uint8", "int8"):
            sel_boxes = (sel_boxes - np.float32(self.box_zp)) * np.float32(self.box_scale)

        sel_anc = self._anchors_np[keep_idx]
        sel_scores = best_scores[keep_idx]
        sel_cls = best_c_rel[keep_idx].astype(np.int32)

        yc = (sel_boxes[:, 0] / self.y_scale) * sel_anc[:, 2] + sel_anc[:, 0]
        xc = (sel_boxes[:, 1] / self.x_scale) * sel_anc[:, 3] + sel_anc[:, 1]
        bh = np.exp(np.minimum(sel_boxes[:, 2] / self.h_scale, 20.0)) * sel_anc[:, 2]
        bw = np.exp(np.minimum(sel_boxes[:, 3] / self.w_scale, 20.0)) * sel_anc[:, 3]

        ymin = np.clip(yc - bh * 0.5, 0.0, 1.0)
        xmin = np.clip(xc - bw * 0.5, 0.0, 1.0)
        ymax = np.clip(yc + bh * 0.5, 0.0, 1.0)
        xmax = np.clip(xc + bw * 0.5, 0.0, 1.0)

        order = np.argsort(-sel_scores)
        kept: list[tuple[int, float, float, float, float, float]] = []
        for idx in order:
            cid = int(sel_cls[idx])
            sc = float(sel_scores[idx])
            box = (float(ymin[idx]), float(xmin[idx]), float(ymax[idx]), float(xmax[idx]))
            suppressed = False
            for k in kept:
                if k[0] == cid and _compute_iou_py((k[2], k[3], k[4], k[5]), box) > self.iou_threshold:
                    suppressed = True
                    break
            if suppressed:
                continue
            kept.append((cid, sc, box[0], box[1], box[2], box[3]))
            if len(kept) >= self.max_detections:
                break

        for row_i, item in enumerate(kept):
            out[row_i, 0] = float(item[0])
            out[row_i, 1] = float(item[1])
            out[row_i, 2] = float(item[2])
            out[row_i, 3] = float(item[3])
            out[row_i, 4] = float(item[4])
            out[row_i, 5] = float(item[5])
        return out.tobytes()

    def _decode_python(self, boxes_raw: bytes, scores_raw: bytes) -> bytes:
        if self._anchors_py is None:
            self._anchors_py = struct.unpack(f"<{self.num_anchors * 4}f", self._anc_bytes)
        anchors_py = self._anchors_py
        if self.box_dtype == "uint8":
            boxes = [(b - self.box_zp) * self.box_scale for b in boxes_raw]
        elif self.box_dtype == "int8":
            boxes = [(v - self.box_zp) * self.box_scale for (v,) in struct.iter_unpack("<b", boxes_raw)]
        else:
            boxes = [v for (v,) in struct.iter_unpack("<f", boxes_raw)]

        if self.score_dtype == "uint8":
            scores = [(b - self.score_zp) * self.score_scale for b in scores_raw]
        elif self.score_dtype == "int8":
            scores = [(v - self.score_zp) * self.score_scale for (v,) in struct.iter_unpack("<b", scores_raw)]
        else:
            scores = [v for (v,) in struct.iter_unpack("<f", scores_raw)]

        start_cls = 1 if self.has_bg else 0
        cands: list[tuple[int, float, tuple[float, float, float, float]]] = []
        for i in range(self.num_anchors):
            base = i * self.num_classes
            best_c = -1
            best_s = -1.0
            for c in range(start_cls, self.num_classes):
                sc = scores[base + c]
                if sc > best_s:
                    best_s = sc
                    best_c = c
            if best_s < self.score_threshold or best_c < 0:
                continue
            ty, tx, th, tw = boxes[4 * i : 4 * i + 4]
            ay, ax, ah, aw = anchors_py[4 * i : 4 * i + 4]
            yc = (ty / self.y_scale) * ah + ay
            xc = (tx / self.x_scale) * aw + ax
            bh = math.exp(min(th / self.h_scale, 20.0)) * ah
            bw = math.exp(min(tw / self.w_scale, 20.0)) * aw
            box = (
                max(0.0, min(1.0, yc - bh * 0.5)),
                max(0.0, min(1.0, xc - bw * 0.5)),
                max(0.0, min(1.0, yc + bh * 0.5)),
                max(0.0, min(1.0, xc + bw * 0.5)),
            )
            cls_id = best_c - 1 if self.has_bg else best_c
            cands.append((cls_id, best_s, box))

        cands.sort(key=lambda item: item[1], reverse=True)
        kept: list[tuple[int, float, tuple[float, float, float, float]]] = []
        for cid, sc, box in cands:
            if any(k[0] == cid and _compute_iou_py(k[2], box) > self.iou_threshold for k in kept):
                continue
            kept.append((cid, sc, box))
            if len(kept) >= self.max_detections:
                break

        rows = bytearray(FRIGATE_OUTPUT_BYTES)
        for row_i, (cid, sc, box) in enumerate(kept):
            struct.pack_into(
                "<6f", rows, row_i * 24, float(cid), float(sc), box[0], box[1], box[2], box[3]
            )
        return bytes(rows)


# ---------------------------------------------------------------------------
# Persistent `headless-tpu.py serve` subprocess wrapper
# ---------------------------------------------------------------------------


def _read_exact(stream: Any, nbytes: int) -> bytes:
    buf = bytearray()
    while len(buf) < nbytes:
        chunk = stream.read(nbytes - len(buf))
        if not chunk:
            raise EOFError(f"TPU worker EOF after {len(buf)}/{nbytes} bytes")
        buf.extend(chunk)
    return bytes(buf)


class TpuServeClient:
    """Manages a persistent `headless-tpu.py serve <model.dgc>` worker process."""

    def __init__(
        self,
        dgc_path: pathlib.Path,
        decoder: SsdDecoder,
        *,
        tpu_cli: pathlib.Path = DEFAULT_TPU_CLI,
        power_state: int = DEFAULT_POWER_STATE,
    ) -> None:
        self.dgc_path = dgc_path
        self.decoder = decoder
        self.tpu_cli = tpu_cli
        self.power_state = int(power_state)
        self._proc: subprocess.Popen[bytes] | None = None
        self.input_bytes_len = decoder.input_bytes_len
        self.output_sizes: list[int] = []
        self.box_out_idx = 0
        self.score_out_idx = 1

    def start(self) -> dict[str, Any]:
        self.stop()
        cmd = [
            sys.executable,
            str(self.tpu_cli),
            "serve",
            str(self.dgc_path),
            "--power-state",
            str(self.power_state),
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,  # inherit stderr for journald/console diagnostics
            bufsize=0,
        )
        assert proc.stdout is not None
        ready_line = proc.stdout.readline()
        if not ready_line:
            rc = proc.wait(timeout=5)
            raise RuntimeError(f"headless-tpu serve exited before ready (rc={rc})")
        try:
            header = json.loads(ready_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(f"invalid readiness header from headless-tpu serve: {ready_line!r}") from exc
        if header.get("status") != "ready":
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(f"unexpected readiness status from headless-tpu serve: {header!r}")

        inputs = header.get("inputs") or []
        outputs = header.get("outputs") or []
        if len(inputs) != 1 or len(outputs) != 2:
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(f"expected 1 input and 2 SSD outputs, got in={len(inputs)} out={len(outputs)}")

        self.input_bytes_len = int(inputs[0].get("bytes", inputs[0].get("size_bytes", 0)))
        self.output_sizes = [int(o.get("bytes", o.get("size_bytes", 0))) for o in outputs]

        # Match boxes vs scores output index by exact byte size (handles any DarwiNN output reorder).
        if (
            self.output_sizes[0] == self.decoder.box_bytes_len
            and self.output_sizes[1] == self.decoder.score_bytes_len
        ):
            self.box_out_idx, self.score_out_idx = 0, 1
        elif (
            self.output_sizes[1] == self.decoder.box_bytes_len
            and self.output_sizes[0] == self.decoder.score_bytes_len
        ):
            self.box_out_idx, self.score_out_idx = 1, 0
        else:
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(
                f"TPU output sizes {self.output_sizes} do not match SSD metadata "
                f"(boxes={self.decoder.box_bytes_len}, scores={self.decoder.score_bytes_len})"
            )

        self._proc = proc
        return header

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)

    def infer(self, tensor_bytes: bytes) -> tuple[bytes, bytes]:
        """Run one synchronous inference on /dev/abrolhos and return (boxes_raw, scores_raw)."""
        if len(tensor_bytes) != self.input_bytes_len:
            raise ValueError(
                f"input tensor size {len(tensor_bytes)} != expected {self.input_bytes_len}"
            )
        if self._proc is None or self._proc.poll() is not None:
            self.start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        try:
            self._proc.stdin.write(tensor_bytes)
            self._proc.stdin.flush()
            out0 = _read_exact(self._proc.stdout, self.output_sizes[0])
            out1 = _read_exact(self._proc.stdout, self.output_sizes[1])
        except (BrokenPipeError, EOFError, OSError):
            # Single transparent restart if worker died mid-stream.
            self.start()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            self._proc.stdin.write(tensor_bytes)
            self._proc.stdin.flush()
            out0 = _read_exact(self._proc.stdout, self.output_sizes[0])
            out1 = _read_exact(self._proc.stdout, self.output_sizes[1])
        outs = (out0, out1)
        return outs[self.box_out_idx], outs[self.score_out_idx]


# ---------------------------------------------------------------------------
# Protocol handler (decoupled from ZMQ socket for clean unit testing)
# ---------------------------------------------------------------------------


def compile_ssd_model_on_device(
    tflite_bytes: bytes,
    model_name: str,
    cache_dir: pathlib.Path,
    *,
    tpu_cli: pathlib.Path = DEFAULT_TPU_CLI,
    strip_timeout_s: float = DEFAULT_STRIP_TIMEOUT_S,
    compile_timeout_s: float = DEFAULT_COMPILE_TIMEOUT_S,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Strip CPU post-process and compile a .tflite SSD model to cached (.dgc, .json)."""
    safe_name = sanitize_model_name(model_name)
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(tflite_bytes).hexdigest()[:16]
    stem = f"{pathlib.Path(safe_name).stem}_{digest}"
    dgc_path = cache_dir / f"{stem}.dgc"
    meta_path = cache_dir / f"{stem}.json"
    alias_dgc = cache_dir / f"{pathlib.Path(safe_name).stem}.dgc"
    alias_meta = cache_dir / f"{pathlib.Path(safe_name).stem}.json"

    if not (dgc_path.is_file() and meta_path.is_file()):
        with tempfile.TemporaryDirectory(prefix=".compile-", dir=str(cache_dir)) as td:
            td_path = pathlib.Path(td)
            raw_path = td_path / safe_name
            stripped_path = td_path / "stripped.tflite"
            tmp_meta = td_path / "meta.json"
            tmp_dgc = td_path / "model.dgc"
            raw_path.write_bytes(tflite_bytes)

            try:
                r_strip = subprocess.run(
                    [sys.executable, str(tpu_cli), "strip-ssd", str(raw_path), str(stripped_path), "--meta", str(tmp_meta)],
                    capture_output=True,
                    text=True,
                    timeout=strip_timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"headless-tpu strip-ssd timed out after {strip_timeout_s}s") from exc
            if r_strip.returncode != 0:
                raise RuntimeError(f"headless-tpu strip-ssd failed: {(r_strip.stderr or r_strip.stdout).strip()}")

            try:
                r_comp = subprocess.run(
                    [sys.executable, str(tpu_cli), "compile", str(stripped_path), str(tmp_dgc)],
                    capture_output=True,
                    text=True,
                    timeout=compile_timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"headless-tpu compile timed out after {compile_timeout_s}s") from exc
            if r_comp.returncode != 0:
                raise RuntimeError(f"headless-tpu compile failed: {(r_comp.stderr or r_comp.stdout).strip()}")

            os.replace(tmp_dgc, dgc_path)
            os.replace(tmp_meta, meta_path)

    # Atomically update canonical model-name symlinks so subsequent startups hit cache immediately.
    for link_path, target_path in ((alias_dgc, dgc_path), (alias_meta, meta_path)):
        tmp_link = cache_dir / f".link.{os.getpid()}.{time.time_ns()}"
        os.symlink(target_path.name, tmp_link)
        os.replace(tmp_link, link_path)

    return dgc_path, meta_path


class FrigateZmqBridge:
    """Handles Frigate ZMQ multipart requests (model handshake + SSD inference)."""

    def __init__(
        self,
        *,
        cache_dir: pathlib.Path = DEFAULT_CACHE_DIR,
        model_path: pathlib.Path | None = None,
        meta_path: pathlib.Path | None = None,
        tpu_cli: pathlib.Path = DEFAULT_TPU_CLI,
        power_state: int = DEFAULT_POWER_STATE,
        score_threshold: float = DEFAULT_SCORE_THRESHOLD,
        iou_threshold: float = DEFAULT_IOU_THRESHOLD,
        client_factory: Any = None,
        compiler_fn: Any = None,
    ) -> None:
        self.cache_dir = cache_dir
        self.tpu_cli = tpu_cli
        self.power_state = int(power_state)
        self.score_threshold = float(score_threshold)
        self.iou_threshold = float(iou_threshold)
        self._client_factory = client_factory or self._default_client_factory
        self._compiler_fn = compiler_fn or self._default_compiler_fn

        self.decoder: SsdDecoder | None = None
        self.client: Any = None
        self.loaded_model_name: str | None = None
        self.inferences_total = 0
        self.total_infer_ms = 0.0
        self._last_log_t = time.monotonic()

        if model_path is not None:
            resolved_meta = meta_path or model_path.with_suffix(".json")
            self.load_compiled_model(model_path, resolved_meta, model_name=model_path.name)

    def _default_client_factory(self, dgc_path: pathlib.Path, decoder: SsdDecoder) -> TpuServeClient:
        client = TpuServeClient(
            dgc_path,
            decoder,
            tpu_cli=self.tpu_cli,
            power_state=self.power_state,
        )
        client.start()
        return client

    def _default_compiler_fn(
        self, tflite_bytes: bytes, model_name: str
    ) -> tuple[pathlib.Path, pathlib.Path]:
        return compile_ssd_model_on_device(
            tflite_bytes, model_name, self.cache_dir, tpu_cli=self.tpu_cli
        )

    def load_compiled_model(
        self,
        dgc_path: pathlib.Path,
        meta_path: pathlib.Path,
        *,
        model_name: str,
    ) -> None:
        if not dgc_path.is_file():
            raise FileNotFoundError(f"compiled .dgc model not found: {dgc_path}")
        if not meta_path.is_file():
            raise FileNotFoundError(f"SSD metadata JSON not found: {meta_path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        decoder = SsdDecoder(
            meta,
            score_threshold=self.score_threshold,
            iou_threshold=self.iou_threshold,
        )
        new_client = self._client_factory(dgc_path, decoder)
        if self.client is not None:
            self.client.stop()
        self.decoder = decoder
        self.client = new_client
        self.loaded_model_name = model_name
        print(
            f"[tpu-zmq-bridge] loaded TPU model {model_name!r} "
            f"(dgc={dgc_path.name}, input={decoder.input_shape}, anchors={decoder.num_anchors})",
            file=sys.stderr,
            flush=True,
        )

    def close(self) -> None:
        if self.client is not None:
            self.client.stop()
            self.client = None

    def _try_load_cached_model(self, model_name: str) -> bool:
        safe_name = sanitize_model_name(model_name)
        stem = pathlib.Path(safe_name).stem
        cand_dgc = self.cache_dir / f"{stem}.dgc"
        cand_meta = self.cache_dir / f"{stem}.json"
        if cand_dgc.is_file() and cand_meta.is_file():
            self.load_compiled_model(cand_dgc, cand_meta, model_name=safe_name)
            return True
        return False

    def handle_frames(self, frames: list[bytes]) -> list[bytes]:
        """Process one Frigate ZMQ multipart request and return reply frames."""
        if not frames:
            return [_ZERO_DETECTIONS_BYTES]

        try:
            header = json.loads(frames[0].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"[tpu-zmq-bridge] invalid JSON header: {exc}", file=sys.stderr, flush=True)
            return [_ZERO_DETECTIONS_BYTES]

        if not isinstance(header, dict):
            return [_ZERO_DETECTIONS_BYTES]

        # 1. Model availability check from Frigate ZmqIpcDetector
        if header.get("model_request"):
            req_name = str(header.get("model_name") or "")
            if self.client is not None and self.decoder is not None:
                return [json.dumps({"model_available": True, "model_loaded": True}).encode("utf-8")]
            try:
                if req_name and self._try_load_cached_model(req_name):
                    return [json.dumps({"model_available": True, "model_loaded": True}).encode("utf-8")]
            except Exception as exc:
                print(
                    f"[tpu-zmq-bridge] failed loading cached model {req_name!r}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            return [json.dumps({"model_available": False, "model_loaded": False}).encode("utf-8")]

        # 2. Model transfer from Frigate ZmqIpcDetector -> strip + compile on Tensor Edge TPU
        if header.get("model_data"):
            if len(frames) < 2:
                return [json.dumps({"model_saved": False, "model_loaded": False}).encode("utf-8")]
            model_bytes = frames[1]
            if len(model_bytes) == 0 or len(model_bytes) > MAX_MODEL_UPLOAD_BYTES:
                print(
                    f"[tpu-zmq-bridge] rejected uploaded model size: {len(model_bytes)} bytes",
                    file=sys.stderr,
                    flush=True,
                )
                return [json.dumps({"model_saved": False, "model_loaded": False}).encode("utf-8")]
            try:
                safe_name = sanitize_model_name(str(header.get("model_name") or "model.tflite"))
                print(
                    f"[tpu-zmq-bridge] compiling transferred model {safe_name!r} "
                    f"({len(model_bytes)} bytes) for Tensor Edge TPU...",
                    file=sys.stderr,
                    flush=True,
                )
                dgc_path, meta_path = self._compiler_fn(model_bytes, safe_name)
                self.load_compiled_model(dgc_path, meta_path, model_name=safe_name)
                return [json.dumps({"model_saved": True, "model_loaded": True}).encode("utf-8")]
            except Exception as exc:
                print(f"[tpu-zmq-bridge] model compile/load failed: {exc}", file=sys.stderr, flush=True)
                return [json.dumps({"model_saved": False, "model_loaded": False}).encode("utf-8")]

        # 3. Inference request: [header_json, raw_tensor_bytes]
        if len(frames) < 2 or self.client is None or self.decoder is None:
            return [_ZERO_DETECTIONS_BYTES]

        dtype = str(header.get("dtype") or "")
        if dtype and dtype != self.decoder.input_dtype:
            print(
                f"[tpu-zmq-bridge] dtype mismatch: got {dtype!r}, expected {self.decoder.input_dtype!r}",
                file=sys.stderr,
                flush=True,
            )
            return [_ZERO_DETECTIONS_BYTES]

        tensor_bytes = frames[1]
        if len(tensor_bytes) != self.decoder.input_bytes_len:
            print(
                f"[tpu-zmq-bridge] payload size mismatch: got {len(tensor_bytes)}, "
                f"expected {self.decoder.input_bytes_len}",
                file=sys.stderr,
                flush=True,
            )
            return [_ZERO_DETECTIONS_BYTES]

        t0 = time.monotonic()
        try:
            boxes_raw, scores_raw = self.client.infer(tensor_bytes)
            det_bytes = self.decoder.decode_to_frigate_bytes(boxes_raw, scores_raw)
        except Exception as exc:
            print(f"[tpu-zmq-bridge] inference error: {exc}", file=sys.stderr, flush=True)
            return [_ZERO_DETECTIONS_BYTES]
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.inferences_total += 1
        self.total_infer_ms += elapsed_ms

        now = time.monotonic()
        if now - self._last_log_t >= 60.0:
            avg_ms = self.total_infer_ms / max(self.inferences_total, 1)
            print(
                f"[tpu-zmq-bridge] stats: inferences={self.inferences_total} avg_ms={avg_ms:.2f}",
                file=sys.stderr,
                flush=True,
            )
            self._last_log_t = now

        return [det_bytes]


# ---------------------------------------------------------------------------
# Main server loop
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tpu-zmq-bridge.py",
        description="Frigate NVR ZeroMQ IPC detector bridge for Google Tensor Edge TPU.",
    )
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help=f"ZMQ REP bind endpoint (default: {DEFAULT_ENDPOINT}).")
    p.add_argument(
        "--socket-mode",
        default="0600",
        help="Octal permissions for ipc:// socket file (default: 0600, root-only for Frigate container).",
    )
    p.add_argument(
        "--cache-dir",
        type=pathlib.Path,
        default=DEFAULT_CACHE_DIR,
        help=f"Directory for compiled .dgc + .json SSD models (default: {DEFAULT_CACHE_DIR}).",
    )
    p.add_argument("--model", type=pathlib.Path, default=None, help="Optional precompiled .dgc model to load at startup.")
    p.add_argument("--meta", type=pathlib.Path, default=None, help="Optional SSD metadata .json path (defaults to <model>.json).")
    p.add_argument("--tpu-cli", type=pathlib.Path, default=DEFAULT_TPU_CLI, help=f"Path to headless-tpu.py (default: {DEFAULT_TPU_CLI}).")
    p.add_argument("--power-state", type=int, default=DEFAULT_POWER_STATE, help=f"TPU DVFS state 0..7 (default: {DEFAULT_POWER_STATE}).")
    p.add_argument("--score-threshold", type=float, default=DEFAULT_SCORE_THRESHOLD, help=f"Minimum SSD score before NMS (default: {DEFAULT_SCORE_THRESHOLD}).")
    p.add_argument("--iou-threshold", type=float, default=DEFAULT_IOU_THRESHOLD, help=f"Per-class NMS IoU threshold (default: {DEFAULT_IOU_THRESHOLD}).")
    return p


def serve_forever(args: argparse.Namespace) -> int:
    if zmq is None:
        raise RuntimeError("pyzmq is required (install python3-zmq)")

    sock_path = ipc_socket_path(args.endpoint)
    if sock_path is not None:
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists() or sock_path.is_symlink():
            sock_path.unlink()

    bridge = FrigateZmqBridge(
        cache_dir=args.cache_dir,
        model_path=args.model,
        meta_path=args.meta,
        tpu_cli=args.tpu_cli,
        power_state=args.power_state,
        score_threshold=args.score_threshold,
        iou_threshold=args.iou_threshold,
    )

    ctx = zmq.Context()
    sock = ctx.socket(zmq.REP)
    sock.setsockopt(zmq.LINGER, 0)
    # Enforce hard ingress message cap in libzmq before allocating Python buffers.
    sock.setsockopt(zmq.MAXMSGSIZE, MAX_MODEL_UPLOAD_BYTES)
    sock.bind(args.endpoint)

    if sock_path is not None and sock_path.exists():
        mode = int(str(args.socket_mode), 8)
        os.chmod(sock_path, mode)

    stop = False

    def _on_signal(signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    decoder_backend = "numpy" if np is not None else "python"
    print(
        f"[tpu-zmq-bridge] listening on {args.endpoint} (decoder={decoder_backend}, power_state={args.power_state})",
        file=sys.stderr,
        flush=True,
    )

    poller = zmq.Poller()
    poller.register(sock, zmq.POLLIN)

    try:
        while not stop:
            events = dict(poller.poll(timeout=500))
            if sock not in events:
                continue
            frames = sock.recv_multipart()
            reply = bridge.handle_frames(frames)
            sock.send_multipart(reply)
    finally:
        bridge.close()
        sock.close(linger=0)
        ctx.term()
        if sock_path is not None:
            try:
                sock_path.unlink()
            except OSError:
                pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return serve_forever(args)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"[tpu-zmq-bridge] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
