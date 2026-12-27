#!/usr/bin/env python3
"""ZeroMQ IPC detector bridge for Frigate NVR on Google Tensor Edge TPU (/dev/abrolhos | /dev/buenos).

Implements Frigate's built-in `type: zmq` detector protocol (`zmq_ipc.py`) over
a local ZMQ REP IPC socket, backed by a persistent `tpu-ctl serve` worker
process running on the Pixel Google Tensor Edge TPU (GS101 Abrolhos or Tensor G5 Buenos).

Highlights:
  - Works with stock, unmodified `ghcr.io/blakeblackshear/frigate:stable`.
  - No privileged Docker containers and no /dev/abrolhos or /dev/buenos passthrough needed.
  - Accepts Frigate's built-in `/cpu_model.tflite` (SSD MobileDet) or custom
    uncompiled INT8 YOLO `.tflite` models (YOLOv9/v8/v11) automatically via ZMQ
    model transfer, auto-detects the model type via `tpu-ctl inspect`, compiles
    natively to a DarwiNN `.dgc` executable (GS101 Abrolhos / Tensor G5 Buenos,
    ~0.7-2.1s), caches it, hot-swaps when Frigate changes `model.path`, and runs
    hardware TPU inference at ~3-4 ms/frame (~250-300 FPS).
  - Performs fast vectorized NumPy SSD and YOLO box decoding + per-class NMS
    (<0.5 ms), with a pure-Python fallback if NumPy is unavailable.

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
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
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
def _resolve_tpu_cli() -> pathlib.Path:
    for cand in (pathlib.Path("/usr/bin/tpu-ctl"), pathlib.Path("/usr/local/bin/tpu-ctl")):
        if cand.is_file():
            return cand
    found = shutil.which("tpu-ctl")
    return pathlib.Path(found) if found else pathlib.Path("/usr/bin/tpu-ctl")


DEFAULT_TPU_CLI = _resolve_tpu_cli()
DEFAULT_POWER_STATE = 6
DEFAULT_SCORE_THRESHOLD = 0.10
DEFAULT_IOU_THRESHOLD = 0.50
MAX_FRIGATE_DETECTIONS = 20
FRIGATE_OUTPUT_BYTES = MAX_FRIGATE_DETECTIONS * 6 * 4  # (20, 6) float32 = 480 bytes
MAX_MODEL_UPLOAD_BYTES = 128 * 1024 * 1024  # 128 MiB safety cap
DEFAULT_INSPECT_TIMEOUT_S = 30
DEFAULT_STRIP_TIMEOUT_S = 60
DEFAULT_COMPILE_TIMEOUT_S = 120
DEFAULT_YOLO_STRIDES: tuple[int, ...] = (8, 16, 32)
DEFAULT_YOLO_REG_MAX = 16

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


def _dtype_size(dtype: str) -> int:
    if dtype in ("uint8", "int8"):
        return 1
    if dtype == "float32":
        return 4
    raise ValueError(f"unsupported tensor dtype: {dtype!r}")


def _to_np_dtype(dtype: str) -> Any:
    assert np is not None
    if dtype == "uint8":
        return np.uint8
    if dtype == "int8":
        return np.int8
    if dtype == "float32":
        return np.float32
    raise ValueError(f"unsupported tensor dtype: {dtype!r}")


def _shape_num_elements(shape: Sequence[int]) -> int:
    if not shape:
        return 0
    prod = 1
    for dim in shape:
        if int(dim) <= 0:
            raise ValueError(f"invalid non-positive tensor dimension in shape {list(shape)!r}")
        prod *= int(dim)
    return prod


def _tensor_byte_size(info: dict[str, Any]) -> int:
    shape = info.get("shape") or []
    dtype = str(info.get("dtype") or "")
    return _shape_num_elements(shape) * _dtype_size(dtype)


def _prepare_quant_input_bytes(tensor_bytes: bytes, src_dtype: str, dst_dtype: str) -> bytes:
    """Adapt uint8/int8 input tensor bytes from Frigate to the TPU model's input dtype."""
    src = src_dtype or "uint8"
    if src == dst_dtype:
        return tensor_bytes
    if {src, dst_dtype} == {"uint8", "int8"}:
        if np is not None:
            return np.bitwise_xor(np.frombuffer(tensor_bytes, dtype=np.uint8), np.uint8(128)).tobytes()
        return bytes(b ^ 0x80 for b in tensor_bytes)
    raise ValueError(f"dtype mismatch: got {src!r}, expected {dst_dtype!r}")


def _pack_frigate_nms_rows(
    cands: list[tuple[int, float, tuple[float, float, float, float]]],
    *,
    iou_threshold: float,
    max_detections: int,
) -> bytes:
    """Run per-class greedy IoU NMS and pack into Frigate's (20, 6) float32 wire format."""
    cands.sort(key=lambda item: item[1], reverse=True)
    kept: list[tuple[int, float, tuple[float, float, float, float]]] = []
    for cid, sc, box in cands:
        if any(k[0] == cid and _compute_iou_py(k[2], box) > iou_threshold for k in kept):
            continue
        kept.append((cid, sc, box))
        if len(kept) >= max_detections:
            break

    rows = bytearray(FRIGATE_OUTPUT_BYTES)
    for row_i, (cid, sc, box) in enumerate(kept):
        struct.pack_into("<6f", rows, row_i * 24, float(cid), float(sc), box[0], box[1], box[2], box[3])
    return bytes(rows)


def _dequant_list_py(raw: bytes, dtype: str, scale: float, zp: int) -> list[float]:
    if dtype == "uint8":
        return [(b - zp) * scale for b in raw]
    if dtype == "int8":
        return [(v - zp) * scale for (v,) in struct.iter_unpack("<b", raw)]
    if dtype == "float32":
        return [v for (v,) in struct.iter_unpack("<f", raw)]
    raise ValueError(f"unsupported tensor dtype: {dtype!r}")


def _sigmoid_scalar(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _expected_yolo_anchors(height: int, width: int, strides: Sequence[int] = DEFAULT_YOLO_STRIDES) -> int:
    total = 0
    for st in strides:
        if height % st != 0 or width % st != 0:
            return -1
        total += (height // st) * (width // st)
    return total


def _tensor_quant_range(spec: dict[str, Any]) -> tuple[float, float] | None:
    """Return representable dequantized (min, max) for a quantized int8/uint8 tensor spec."""
    dtype = str(spec.get("dtype") or "")
    scale = float(spec.get("scale", 0.0))
    if dtype not in ("uint8", "int8") or scale <= 0.0:
        return None
    zp = int(spec.get("zero_point", 0))
    qmin, qmax = (0, 255) if dtype == "uint8" else (-128, 127)
    return (qmin - zp) * scale, (qmax - zp) * scale


def _tensor_outputs_probabilities(spec: dict[str, Any]) -> bool:
    """Return True if a quantized tensor's dequantized range lies in ~[0, 1] probabilities."""
    rng = _tensor_quant_range(spec)
    if rng is None:
        return False
    q_lo, q_hi = rng
    return q_lo >= -0.05 and q_hi <= 1.05 and (q_hi - q_lo) >= 0.5


def _check_quant_input_warning(in_info: dict[str, Any]) -> str | None:
    """Warn if an int8 model input has non-standard quantization for uint8^0x80 adaptation."""
    if str(in_info.get("dtype") or "") != "int8":
        return None
    rng = _tensor_quant_range(in_info)
    if rng is None:
        return None
    q_lo, q_hi = rng
    for exp_lo, exp_hi, tol in (
        (0.0, 1.0, 0.08),
        (-1.0, 1.0, 0.12),
        (0.0, 255.0, 5.0),
        (-128.0, 127.0, 5.0),
    ):
        if abs(q_lo - exp_lo) <= tol and abs(q_hi - exp_hi) <= tol:
            return None
    return (
        f"int8 input quantization range [{q_lo:.4g}, {q_hi:.4g}] "
        f"(scale={in_info.get('scale')}, zp={in_info.get('zero_point')}) "
        f"does not match standard [0,1]/[-1,1]/[0,255] uint8->int8 XOR-128 mapping"
    )


def _is_box_name_hint(info: dict[str, Any]) -> bool:
    nm = str(info.get("name") or "").lower()
    return any(tok in nm for tok in ("box", "bbox", "reg", "dist", "dfl", "loc"))


def _is_cls_name_hint(info: dict[str, Any]) -> bool:
    nm = str(info.get("name") or "").lower()
    return any(tok in nm for tok in ("cls", "class", "score", "prob", "cat"))


def _is_objectness_name_hint(info: dict[str, Any]) -> bool:
    nm = str(info.get("name") or "").lower()
    return "obj" in nm


def build_yolo_meta_from_inspect(inspect_meta: dict[str, Any]) -> dict[str, Any]:
    """Validate an inspected TFLite model as a supported INT8 YOLO layout and build bridge metadata."""
    if inspect_meta.get("has_edgetpu_custom_op"):
        raise ValueError(
            "model contains Coral 'edgetpu-custom-op'; Google Tensor Edge TPU requires an uncompiled INT8 .tflite"
        )
    if inspect_meta.get("has_ssd_postprocess"):
        raise ValueError("model contains TFLite_Detection_PostProcess (use SSD strip-ssd pipeline instead)")

    inputs = inspect_meta.get("inputs") or []
    outputs = inspect_meta.get("outputs") or []
    if len(inputs) != 1:
        raise ValueError(f"YOLO model must have exactly 1 input tensor, got {len(inputs)}")
    in_info = inputs[0]
    in_shape = [int(d) for d in (in_info.get("shape") or [])]
    in_dtype = str(in_info.get("dtype") or "")
    if len(in_shape) != 4 or in_shape[0] != 1 or in_shape[3] != 3:
        raise ValueError(f"unsupported YOLO input shape {in_shape!r}; expected [1, H, W, 3]")
    if in_dtype not in ("uint8", "int8"):
        raise ValueError(f"unsupported YOLO input dtype {in_dtype!r}; expected 'uint8' or 'int8'")
    in_h, in_w = in_shape[1], in_shape[2]
    if in_h < 32 or in_w < 32:
        raise ValueError(f"YOLO input dimensions too small: {in_h}x{in_w}")

    if not outputs:
        raise ValueError("YOLO model has no output tensors")
    for idx, out in enumerate(outputs):
        dtype = str(out.get("dtype") or "")
        if dtype not in ("uint8", "int8", "float32"):
            raise ValueError(f"unsupported YOLO output[{idx}] dtype {dtype!r}")

    expected_n = _expected_yolo_anchors(in_h, in_w)
    input_warn = _check_quant_input_warning(in_info)

    # Case 1: Single output tensor — standard Ultralytics/YOLO INT8 [1, 4+C, N] or [1, N, 4+C]
    if len(outputs) == 1:
        out = outputs[0]
        oshape = [int(d) for d in (out.get("shape") or [])]
        if len(oshape) != 3 or oshape[0] != 1:
            raise ValueError(f"unsupported single-output YOLO shape {oshape!r}; expected [1, 4+C, N] or [1, N, 4+C]")
        if expected_n <= 0:
            raise ValueError(
                f"single-output YOLO input {in_h}x{in_w} must be divisible by max stride {max(DEFAULT_YOLO_STRIDES)}"
            )
        d1, d2 = oshape[1], oshape[2]
        if d2 == expected_n and d1 != expected_n:
            channels_first = True
        elif d1 == expected_n:
            channels_first = False
        else:
            raise ValueError(
                f"unsupported single-output YOLO shape {oshape!r} for {in_h}x{in_w} input "
                f"(expected {expected_n} anchors for strides {list(DEFAULT_YOLO_STRIDES)}; "
                f"end-to-end NMS exports like [1, 300, 6] and anchor-based YOLOv5 exports are unsupported)"
            )
        ch = d1 if channels_first else d2
        n_anchors = d2 if channels_first else d1
        if ch < 5 or n_anchors < 1:
            raise ValueError(f"invalid single-output YOLO dimensions: channels={ch}, anchors={n_anchors}")
        meta: dict[str, Any] = {
            "format": "headless-tpu-yolo-v1",
            "layout": "single",
            "input": in_info,
            "width": in_w,
            "height": in_h,
            "channels_first": channels_first,
            "num_anchors": n_anchors,
            "num_classes": ch - 4,
            "output": out,
            "outputs": [out],
        }
        if input_warn:
            meta["input_quant_warning"] = input_warn
        return meta

    # Case 2: Split 2- or 3-tensor EdgeTPU YOLO (DFL 64ch or DistLite 4ch + class logits/probs)
    if len(outputs) in (2, 3):
        if expected_n <= 0:
            raise ValueError(
                f"split-head YOLO input {in_h}x{in_w} must be divisible by max stride {max(DEFAULT_YOLO_STRIDES)}"
            )
        parsed_3d: list[tuple[int, dict[str, Any], int, bool]] = []
        for idx, out in enumerate(outputs):
            oshape = [int(d) for d in (out.get("shape") or [])]
            if len(oshape) != 3 or oshape[0] != 1:
                raise ValueError(f"unsupported split-head YOLO output[{idx}] shape {oshape!r}")
            if oshape[1] == expected_n:
                parsed_3d.append((idx, out, oshape[2], False))
            elif oshape[2] == expected_n:
                parsed_3d.append((idx, out, oshape[1], True))
            else:
                raise ValueError(
                    f"split-head YOLO output[{idx}] shape {oshape!r} does not match expected anchors {expected_n}"
                )

        box_entry: tuple[int, dict[str, Any], int, bool] | None = None
        layout = ""
        reg_max = 0
        # Handle the special case where one tensor has 64 channels and another has 4 channels.
        ch_counts = {e[2] for e in parsed_3d}
        if 64 in ch_counts and 4 in ch_counts:
            c64 = [e for e in parsed_3d if e[2] == 64]
            c4 = [e for e in parsed_3d if e[2] == 4]
            if len(c64) == 1 and len(c4) == 1:
                b64, b4 = _is_box_name_hint(c64[0][1]), _is_box_name_hint(c4[0][1])
                s64, s4 = _is_cls_name_hint(c64[0][1]), _is_cls_name_hint(c4[0][1])
                if (b64 or s4) and not (b4 or s64):
                    box_entry, layout, reg_max = c64[0], "split_dfl", DEFAULT_YOLO_REG_MAX
                elif (b4 or s64) and not (b64 or s4):
                    box_entry, layout, reg_max = c4[0], "split_dist", 0
                else:
                    raise ValueError(
                        "ambiguous split-head YOLO outputs: channels 64 and 4 cannot be distinguished "
                        "between 64-ch DFL/4-class and 4-ch DistLite/64-class without box/cls tensor names"
                    )

        if box_entry is None:
            for box_ch, cand_layout, cand_reg in ((64, "split_dfl", DEFAULT_YOLO_REG_MAX), (4, "split_dist", 0)):
                matches = [e for e in parsed_3d if e[2] == box_ch]
                if len(matches) == 1:
                    box_entry = matches[0]
                    layout = cand_layout
                    reg_max = cand_reg
                    break
                if len(matches) > 1:
                    hinted = [e for e in matches if _is_box_name_hint(e[1])]
                    if len(hinted) == 1:
                        box_entry = hinted[0]
                        layout = cand_layout
                        reg_max = cand_reg
                        break
                    # DistLite boxes have non-negative range -> zp close to dtype min (-128/0)
                    def _min_val(e: tuple[int, dict[str, Any], int, bool]) -> float:
                        rng = _tensor_quant_range(e[1])
                        return rng[0] if rng is not None else -1e9

                    nonneg = [e for e in matches if _min_val(e) >= -0.5]
                    if len(nonneg) == 1:
                        box_entry = nonneg[0]
                        layout = cand_layout
                        reg_max = cand_reg
                        break
                    raise ValueError(
                        f"ambiguous split-head YOLO outputs: multiple tensors with {box_ch} channels"
                    )

        if box_entry is None:
            raise ValueError(
                f"split-head YOLO missing box tensor (expected 64 DFL or 4 DistLite channels, "
                f"got {[e[2] for e in parsed_3d]})"
            )

        remaining = [e for e in parsed_3d if e[0] != box_entry[0]]
        score_cands = [e for e in remaining if e[2] > 1] or remaining
        if len(score_cands) != 1:
            raise ValueError(
                f"split-head YOLO expected 1 class-score tensor alongside box tensor, got {[e[2] for e in score_cands]}"
            )
        score_entry = score_cands[0]
        aux_entries = [e for e in remaining if e[0] != score_entry[0]]
        obj_entry: tuple[int, dict[str, Any], int, bool] | None = None
        extra_outputs: list[dict[str, Any]] = []
        for e in aux_entries:
            if e[2] == 1 and obj_entry is None and _is_objectness_name_hint(e[1]):
                obj_entry = e
            else:
                extra_outputs.append(e[1])

        canonical_outputs = [box_entry[1], score_entry[1]]
        if obj_entry is not None:
            canonical_outputs.append(obj_entry[1])
        canonical_outputs.extend(extra_outputs)

        meta = {
            "format": "headless-tpu-yolo-v1",
            "layout": layout,
            "input": in_info,
            "width": in_w,
            "height": in_h,
            "strides": list(DEFAULT_YOLO_STRIDES),
            "reg_max": reg_max,
            "num_anchors": expected_n,
            "num_classes": score_entry[2],
            "boxes": {**box_entry[1], "channels_first": box_entry[3]},
            "scores": {**score_entry[1], "channels_first": score_entry[3]},
            "extra_outputs": extra_outputs,
            "outputs": canonical_outputs,
        }
        if obj_entry is not None:
            meta["objectness"] = {**obj_entry[1], "channels_first": obj_entry[3]}
        if input_warn:
            meta["input_quant_warning"] = input_warn
        return meta

    # Case 3: Split 6-tensor per-scale NHWC EdgeTPU YOLO (3 box scales + 3 class scales)
    if len(outputs) == 6:
        if expected_n <= 0:
            raise ValueError(
                f"6-tensor YOLO input {in_h}x{in_w} must be divisible by max stride {max(DEFAULT_YOLO_STRIDES)}"
            )
        expected_hw = [(in_h // st, in_w // st) for st in DEFAULT_YOLO_STRIDES]
        by_hw: dict[tuple[int, int], list[dict[str, Any]]] = {hw: [] for hw in expected_hw}
        for idx, out in enumerate(outputs):
            oshape = [int(d) for d in (out.get("shape") or [])]
            if len(oshape) != 4 or oshape[0] != 1:
                raise ValueError(f"unsupported 6-tensor YOLO output[{idx}] shape {oshape!r}; expected [1, H, W, C]")
            hw = (oshape[1], oshape[2])
            if hw not in by_hw:
                raise ValueError(f"6-tensor YOLO output[{idx}] spatial dims {hw} not in {expected_hw}")
            by_hw[hw].append(out)

        box_outs: list[dict[str, Any]] = []
        score_outs: list[dict[str, Any]] = []
        box_mode = ""
        cls_ch: int | None = None
        for hw in expected_hw:
            pair = by_hw[hw]
            if len(pair) != 2:
                raise ValueError(f"6-tensor YOLO expected 2 tensors for scale {hw}, got {len(pair)}")
            c0, c1 = int(pair[0]["shape"][3]), int(pair[1]["shape"][3])
            if c0 in (64, 4) and c1 not in (64, 4):
                b_out, s_out = pair[0], pair[1]
            elif c1 in (64, 4) and c0 not in (64, 4):
                b_out, s_out = pair[1], pair[0]
            elif c0 in (64, 4) and c1 in (64, 4):
                b0, b1 = _is_box_name_hint(pair[0]), _is_box_name_hint(pair[1])
                s0, s1 = _is_cls_name_hint(pair[0]), _is_cls_name_hint(pair[1])
                if (b0 or s1) and not (b1 or s0):
                    b_out, s_out = pair[0], pair[1]
                elif (b1 or s0) and not (b0 or s1):
                    b_out, s_out = pair[1], pair[0]
                else:
                    raise ValueError(
                        f"ambiguous 6-tensor YOLO channel pair ({c0}, {c1}) at scale {hw}: "
                        f"cannot distinguish box vs class tensors without box/cls tensor names"
                    )
            else:
                raise ValueError(f"ambiguous 6-tensor YOLO channel pair ({c0}, {c1}) at scale {hw}")
            cur_mode = "dfl" if int(b_out["shape"][3]) == 64 else "dist"
            if box_mode and box_mode != cur_mode:
                raise ValueError("inconsistent box head channels across 6-tensor YOLO scales")
            box_mode = cur_mode
            cur_cls = int(s_out["shape"][3])
            if cls_ch is not None and cls_ch != cur_cls:
                raise ValueError("inconsistent class channels across 6-tensor YOLO scales")
            cls_ch = cur_cls
            box_outs.append(b_out)
            score_outs.append(s_out)

        assert cls_ch is not None
        meta = {
            "format": "headless-tpu-yolo-v1",
            "layout": "split_6t",
            "box_mode": box_mode,
            "input": in_info,
            "width": in_w,
            "height": in_h,
            "strides": list(DEFAULT_YOLO_STRIDES),
            "reg_max": DEFAULT_YOLO_REG_MAX if box_mode == "dfl" else 0,
            "num_anchors": expected_n,
            "num_classes": cls_ch,
            "box_outputs": box_outs,
            "score_outputs": score_outs,
            "outputs": [*box_outs, *score_outs],
        }
        if input_warn:
            meta["input_quant_warning"] = input_warn
        return meta

    raise ValueError(
        f"unsupported YOLO output tensor count {len(outputs)} (supported: 1 single-tensor, 2-3 split-head, or 6 per-scale)"
    )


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
        self.box_name = str(b_meta.get("name") or "")
        self.score_name = str(s_meta.get("name") or "")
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
        return _dtype_size(dtype)

    @staticmethod
    def _to_np_dtype(dtype: str) -> Any:
        return _to_np_dtype(dtype)

    def expected_outputs(self) -> list[tuple[str, int]]:
        """Return canonical (name, byte_size) specs expected from `tpu-ctl serve`."""
        return [
            (self.box_name, self.box_bytes_len),
            (self.score_name, self.score_bytes_len),
        ]

    def prepare_input_bytes(self, tensor_bytes: bytes, src_dtype: str = "") -> bytes:
        """Adapt Frigate input tensor bytes to the compiled model's input dtype."""
        return _prepare_quant_input_bytes(tensor_bytes, src_dtype, self.input_dtype)

    def decode_outputs(self, raw_outputs: Sequence[bytes]) -> bytes:
        """Decode raw TPU outputs in canonical order into Frigate's (20, 6) float32 wire format."""
        if len(raw_outputs) != 2:
            raise ValueError(f"SSD decoder expected 2 output tensors, got {len(raw_outputs)}")
        return self.decode_to_frigate_bytes(raw_outputs[0], raw_outputs[1])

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


class YoloDecoder:
    """Decodes INT8 YOLO TPU outputs (split DistLite, split DFL, 6-tensor, or single-tensor).

    Supports:
      - `split_dist`: 2- or 3-tensor EdgeTPU YOLO with direct LTRB boxes `(1, N, 4)` + class logits `(1, N, C)`
      - `split_dfl`:  2- or 3-tensor EdgeTPU YOLO with 16-bin DFL boxes `(1, N, 64)` + class logits `(1, N, C)`
      - `split_6t`:   6-tensor per-scale NHWC `(1, H_i, W_i, 4|64)` + `(1, H_i, W_i, C)`
      - `single`:     1-tensor Ultralytics/YOLO `(1, 4+C, N)` or `(1, N, 4+C)`
    """

    def __init__(
        self,
        meta: dict[str, Any],
        *,
        score_threshold: float = DEFAULT_SCORE_THRESHOLD,
        iou_threshold: float = DEFAULT_IOU_THRESHOLD,
        max_detections: int = MAX_FRIGATE_DETECTIONS,
    ) -> None:
        self.meta = meta
        self.layout = str(meta["layout"])
        if self.layout not in ("split_dist", "split_dfl", "split_6t", "single"):
            raise ValueError(f"unsupported YOLO layout: {self.layout!r}")
        self.score_threshold = float(score_threshold)
        self.iou_threshold = float(iou_threshold)
        self.max_detections = int(max_detections)

        inp = meta.get("input") or {}
        in_shape = inp.get("shape") or [1, int(meta.get("height", 320)), int(meta.get("width", 320)), 3]
        self.input_shape = [int(d) for d in in_shape]
        self.input_dtype = str(inp.get("dtype", "uint8"))
        self.input_bytes_len = _shape_num_elements(self.input_shape) * _dtype_size(self.input_dtype)
        self.height = int(meta.get("height", self.input_shape[1]))
        self.width = int(meta.get("width", self.input_shape[2]))
        self.num_anchors = int(meta["num_anchors"])
        self.num_classes = int(meta["num_classes"])
        self.strides = tuple(int(s) for s in (meta.get("strides") or DEFAULT_YOLO_STRIDES))
        self.reg_max = int(meta.get("reg_max", DEFAULT_YOLO_REG_MAX if self.layout == "split_dfl" else 0))
        self.box_mode = str(meta.get("box_mode", "dfl" if self.layout == "split_dfl" else "dist"))
        self.channels_first = bool(meta.get("channels_first", False))

        p_clamped = max(1e-6, min(1.0 - 1e-6, self.score_threshold))
        self._min_logit = math.log(p_clamped / (1.0 - p_clamped))

        self.input_quant_warning: str | None = (
            str(meta["input_quant_warning"])
            if meta.get("input_quant_warning")
            else _check_quant_input_warning(inp)
        )
        self._scores_are_probs = False
        self._obj_meta: dict[str, Any] | None = None
        self._obj_is_prob = False
        if self.layout in ("split_dist", "split_dfl"):
            self._scores_are_probs = _tensor_outputs_probabilities(meta["scores"])
            if isinstance(meta.get("objectness"), dict):
                self._obj_meta = meta["objectness"]
                self._obj_is_prob = _tensor_outputs_probabilities(self._obj_meta)
        elif self.layout == "split_6t":
            s_outs = meta.get("score_outputs") or []
            self._scores_are_probs = bool(s_outs) and all(_tensor_outputs_probabilities(s) for s in s_outs)

        raw_outs = meta.get("outputs") or []
        if not raw_outs:
            raise ValueError("YOLO metadata missing 'outputs'")
        self._output_specs: list[tuple[str, int]] = [
            (str(o.get("name") or ""), _tensor_byte_size(o)) for o in raw_outs
        ]

        self._anchors_np: Any = None
        self._strides_np: Any = None
        self._anchors_py: list[tuple[float, float, float]] | None = None
        self._dfl_bins_np: Any = None
        if self.layout in ("split_dist", "split_dfl", "split_6t"):
            self._init_anchors()

    def _init_anchors(self) -> None:
        if np is not None:
            ancs = []
            stds = []
            for st in self.strides:
                fh, fw = self.height // st, self.width // st
                gy, gx = np.meshgrid(
                    np.arange(fh, dtype=np.float32),
                    np.arange(fw, dtype=np.float32),
                    indexing="ij",
                )
                ancs.append(np.stack((gx.ravel(), gy.ravel()), axis=1) + np.float32(0.5))
                stds.append(np.full((fh * fw, 1), float(st), dtype=np.float32))
            self._anchors_np = np.concatenate(ancs, axis=0)
            self._strides_np = np.concatenate(stds, axis=0)
            if self.reg_max > 0:
                self._dfl_bins_np = np.arange(self.reg_max, dtype=np.float32)
        else:
            self._anchors_py = []
            for st in self.strides:
                fh, fw = self.height // st, self.width // st
                st_f = float(st)
                for y in range(fh):
                    ay = y + 0.5
                    for x in range(fw):
                        self._anchors_py.append((x + 0.5, ay, st_f))

    def _get_anchors_py(self) -> list[tuple[float, float, float]]:
        if self._anchors_py is None:
            self._anchors_py = []
            for st in self.strides:
                fh, fw = self.height // st, self.width // st
                st_f = float(st)
                for y in range(fh):
                    ay = y + 0.5
                    for x in range(fw):
                        self._anchors_py.append((x + 0.5, ay, st_f))
        return self._anchors_py

    def expected_outputs(self) -> list[tuple[str, int]]:
        return list(self._output_specs)

    def prepare_input_bytes(self, tensor_bytes: bytes, src_dtype: str = "") -> bytes:
        return _prepare_quant_input_bytes(tensor_bytes, src_dtype, self.input_dtype)

    def decode_outputs(self, raw_outputs: Sequence[bytes]) -> bytes:
        if len(raw_outputs) != len(self._output_specs):
            raise ValueError(
                f"YOLO decoder ({self.layout}) expected {len(self._output_specs)} outputs, got {len(raw_outputs)}"
            )
        for idx, (raw, (_, exp_sz)) in enumerate(zip(raw_outputs, self._output_specs)):
            if len(raw) != exp_sz:
                raise ValueError(f"YOLO output[{idx}] size {len(raw)} != expected {exp_sz}")
        if np is not None:
            return self._decode_numpy(raw_outputs)
        return self._decode_python(raw_outputs)

    def _dequant_np(self, raw: bytes, spec: dict[str, Any], shape: tuple[int, ...]) -> Any:
        assert np is not None
        dtype = str(spec["dtype"])
        arr = np.frombuffer(raw, dtype=_to_np_dtype(dtype)).reshape(shape)
        if dtype in ("uint8", "int8"):
            scale = float(spec.get("scale", 1.0))
            zp = int(spec.get("zero_point", 0))
            return (arr.astype(np.float32) - np.float32(zp)) * np.float32(scale)
        return arr.astype(np.float32)

    def _decode_ltrb_numpy(self, box_vals: Any, keep_idx: Any, best_cls: Any, best_probs: Any, use_dfl: bool) -> bytes:
        assert np is not None and self._anchors_np is not None and self._strides_np is not None
        if use_dfl:
            reg = self.reg_max
            dfl = box_vals.reshape((-1, 4, reg))
            dfl_max = np.max(dfl, axis=2, keepdims=True)
            dfl_exp = np.exp(dfl - dfl_max)
            dfl_probs = dfl_exp / np.sum(dfl_exp, axis=2, keepdims=True)
            dists = np.sum(dfl_probs * self._dfl_bins_np.reshape((1, 1, reg)), axis=2)
        else:
            dists = np.maximum(box_vals, np.float32(0.0))

        sel_anc = self._anchors_np[keep_idx]
        sel_str = self._strides_np[keep_idx]
        inv_w = np.float32(1.0 / self.width)
        inv_h = np.float32(1.0 / self.height)

        x1 = np.clip((sel_anc[:, 0] - dists[:, 0]) * sel_str[:, 0] * inv_w, 0.0, 1.0)
        y1 = np.clip((sel_anc[:, 1] - dists[:, 1]) * sel_str[:, 0] * inv_h, 0.0, 1.0)
        x2 = np.clip((sel_anc[:, 0] + dists[:, 2]) * sel_str[:, 0] * inv_w, 0.0, 1.0)
        y2 = np.clip((sel_anc[:, 1] + dists[:, 3]) * sel_str[:, 0] * inv_h, 0.0, 1.0)

        cands: list[tuple[int, float, tuple[float, float, float, float]]] = []
        for i in range(keep_idx.size):
            ymin_v, xmin_v, ymax_v, xmax_v = float(y1[i]), float(x1[i]), float(y2[i]), float(x2[i])
            if ymax_v <= ymin_v or xmax_v <= xmin_v:
                continue
            cands.append((int(best_cls[i]), float(best_probs[i]), (ymin_v, xmin_v, ymax_v, xmax_v)))
        return _pack_frigate_nms_rows(
            cands, iou_threshold=self.iou_threshold, max_detections=self.max_detections
        )

    def _decode_numpy(self, raw_outputs: Sequence[bytes]) -> bytes:
        assert np is not None
        if self.layout in ("split_dist", "split_dfl"):
            b_meta = self.meta["boxes"]
            s_meta = self.meta["scores"]
            b_ch = 64 if self.layout == "split_dfl" else 4
            s_cf = bool(s_meta.get("channels_first", False))
            b_cf = bool(b_meta.get("channels_first", False))
            s_dtype = str(s_meta["dtype"])
            s_scale = float(s_meta.get("scale", 1.0))
            s_zp = int(s_meta.get("zero_point", 0))

            s_shape = (self.num_classes, self.num_anchors) if s_cf else (self.num_anchors, self.num_classes)
            scores_raw = np.frombuffer(raw_outputs[1], dtype=_to_np_dtype(s_dtype)).reshape(s_shape)
            if s_cf:
                scores_raw = scores_raw.T

            if s_dtype in ("uint8", "int8") and s_scale > 0.0:
                best_c = np.argmax(scores_raw, axis=1)
                best_q = scores_raw[np.arange(self.num_anchors), best_c]
                thresh_val = self.score_threshold if self._scores_are_probs else self._min_logit
                q_thresh = math.floor(thresh_val / s_scale + s_zp)
                cand_idx = np.flatnonzero(best_q >= q_thresh)
                if cand_idx.size == 0:
                    return _ZERO_DETECTIONS_BYTES
                raw_vals = (best_q[cand_idx].astype(np.float32) - np.float32(s_zp)) * np.float32(s_scale)
                probs = raw_vals if self._scores_are_probs else (1.0 / (1.0 + np.exp(-np.clip(raw_vals, -60.0, 60.0))))
                ok = probs >= self.score_threshold
                keep_idx = cand_idx[ok]
                if keep_idx.size == 0:
                    return _ZERO_DETECTIONS_BYTES
                sel_probs = probs[ok]
                sel_cls = best_c[keep_idx]
            else:
                s_f = scores_raw.astype(np.float32)
                best_c = np.argmax(s_f, axis=1)
                best_l = s_f[np.arange(self.num_anchors), best_c]
                probs = best_l if self._scores_are_probs else (1.0 / (1.0 + np.exp(-np.clip(best_l, -60.0, 60.0))))
                keep_idx = np.flatnonzero(probs >= self.score_threshold)
                if keep_idx.size == 0:
                    return _ZERO_DETECTIONS_BYTES
                sel_probs = probs[keep_idx]
                sel_cls = best_c[keep_idx]

            if self._obj_meta is not None:
                o_meta = self._obj_meta
                o_dtype = str(o_meta["dtype"])
                o_arr = np.frombuffer(raw_outputs[2], dtype=_to_np_dtype(o_dtype)).reshape((self.num_anchors,))
                sel_o = o_arr[keep_idx].astype(np.float32)
                if o_dtype in ("uint8", "int8"):
                    sel_o = (sel_o - np.float32(o_meta.get("zero_point", 0))) * np.float32(o_meta.get("scale", 1.0))
                obj_probs = sel_o if self._obj_is_prob else (1.0 / (1.0 + np.exp(-np.clip(sel_o, -60.0, 60.0))))
                sel_probs = sel_probs * obj_probs
                ok_obj = sel_probs >= self.score_threshold
                keep_idx = keep_idx[ok_obj]
                if keep_idx.size == 0:
                    return _ZERO_DETECTIONS_BYTES
                sel_probs = sel_probs[ok_obj]
                sel_cls = sel_cls[ok_obj]

            b_shape = (b_ch, self.num_anchors) if b_cf else (self.num_anchors, b_ch)
            b_dtype = str(b_meta["dtype"])
            b_arr = np.frombuffer(raw_outputs[0], dtype=_to_np_dtype(b_dtype)).reshape(b_shape)
            if b_cf:
                b_arr = b_arr.T
            sel_b = b_arr[keep_idx].astype(np.float32)
            if b_dtype in ("uint8", "int8"):
                sel_b = (sel_b - np.float32(b_meta.get("zero_point", 0))) * np.float32(b_meta.get("scale", 1.0))
            return self._decode_ltrb_numpy(
                sel_b, keep_idx, sel_cls, sel_probs, use_dfl=(self.layout == "split_dfl")
            )

        if self.layout == "split_6t":
            box_outs = self.meta["box_outputs"]
            score_outs = self.meta["score_outputs"]
            b_ch = 64 if self.box_mode == "dfl" else 4
            s_parts = []
            b_parts = []
            for idx, s_spec in enumerate(score_outs):
                n_s = int(s_spec["shape"][1]) * int(s_spec["shape"][2])
                s_parts.append(self._dequant_np(raw_outputs[3 + idx], s_spec, (n_s, self.num_classes)))
            all_scores = np.concatenate(s_parts, axis=0)
            best_c = np.argmax(all_scores, axis=1)
            best_l = all_scores[np.arange(self.num_anchors), best_c]
            probs = best_l if self._scores_are_probs else (1.0 / (1.0 + np.exp(-np.clip(best_l, -60.0, 60.0))))
            keep_idx = np.flatnonzero(probs >= self.score_threshold)
            if keep_idx.size == 0:
                return _ZERO_DETECTIONS_BYTES
            for idx, b_spec in enumerate(box_outs):
                n_b = int(b_spec["shape"][1]) * int(b_spec["shape"][2])
                b_parts.append(self._dequant_np(raw_outputs[idx], b_spec, (n_b, b_ch)))
            all_boxes = np.concatenate(b_parts, axis=0)
            return self._decode_ltrb_numpy(
                all_boxes[keep_idx],
                keep_idx,
                best_c[keep_idx],
                probs[keep_idx],
                use_dfl=(self.box_mode == "dfl"),
            )

        # layout == "single": [1, 4+C, N] or [1, N, 4+C]
        out_spec = self.meta["output"]
        ch = 4 + self.num_classes
        shape = (ch, self.num_anchors) if self.channels_first else (self.num_anchors, ch)
        data = self._dequant_np(raw_outputs[0], out_spec, shape)
        if self.channels_first:
            data = data.T  # -> (N, 4+C)
        cls = data[:, 4:]
        if cls.size == 0:
            return _ZERO_DETECTIONS_BYTES
        best_c = np.argmax(cls, axis=1)
        best_s = cls[np.arange(self.num_anchors), best_c]
        if float(np.min(cls)) < -0.05 or float(np.max(cls)) > 1.05:
            best_s = 1.0 / (1.0 + np.exp(-np.clip(best_s, -60.0, 60.0)))
        keep_idx = np.flatnonzero(best_s >= self.score_threshold)
        if keep_idx.size == 0:
            return _ZERO_DETECTIONS_BYTES
        sel_b = data[keep_idx, :4]
        if float(np.max(np.abs(sel_b))) > 2.0:
            cx = sel_b[:, 0] / np.float32(self.width)
            cy = sel_b[:, 1] / np.float32(self.height)
            bw = sel_b[:, 2] / np.float32(self.width)
            bh = sel_b[:, 3] / np.float32(self.height)
        else:
            cx, cy, bw, bh = sel_b[:, 0], sel_b[:, 1], sel_b[:, 2], sel_b[:, 3]
        ymin = np.clip(cy - bh * np.float32(0.5), 0.0, 1.0)
        xmin = np.clip(cx - bw * np.float32(0.5), 0.0, 1.0)
        ymax = np.clip(cy + bh * np.float32(0.5), 0.0, 1.0)
        xmax = np.clip(cx + bw * np.float32(0.5), 0.0, 1.0)
        cands: list[tuple[int, float, tuple[float, float, float, float]]] = []
        for i in range(keep_idx.size):
            y0, x0, y1, x1 = float(ymin[i]), float(xmin[i]), float(ymax[i]), float(xmax[i])
            if y1 <= y0 or x1 <= x0:
                continue
            cands.append((int(best_c[keep_idx[i]]), float(best_s[keep_idx[i]]), (y0, x0, y1, x1)))
        return _pack_frigate_nms_rows(
            cands, iou_threshold=self.iou_threshold, max_detections=self.max_detections
        )

    def _decode_ltrb_python(
        self,
        boxes_flat: list[float],
        scores_flat: list[float],
        *,
        box_ch: int,
        use_dfl: bool,
        boxes_cf: bool = False,
        scores_cf: bool = False,
        obj_flat: list[float] | None = None,
    ) -> bytes:
        anchors = self._get_anchors_py()
        n = self.num_anchors
        nc = self.num_classes
        inv_w = 1.0 / self.width
        inv_h = 1.0 / self.height
        cands: list[tuple[int, float, tuple[float, float, float, float]]] = []

        min_raw = self.score_threshold if self._scores_are_probs else self._min_logit
        for i in range(n):
            best_c = -1
            best_l = -1e9
            if scores_cf:
                for c in range(nc):
                    v = scores_flat[c * n + i]
                    if v > best_l:
                        best_l = v
                        best_c = c
            else:
                base = i * nc
                for c in range(nc):
                    v = scores_flat[base + c]
                    if v > best_l:
                        best_l = v
                        best_c = c
            if best_c < 0 or best_l < min_raw:
                continue
            prob = best_l if self._scores_are_probs else _sigmoid_scalar(best_l)
            if obj_flat is not None:
                ov = obj_flat[i]
                prob *= ov if self._obj_is_prob else _sigmoid_scalar(ov)
            if prob < self.score_threshold:
                continue

            if boxes_cf:
                bvals = [boxes_flat[k * n + i] for k in range(box_ch)]
            else:
                bvals = boxes_flat[i * box_ch : (i + 1) * box_ch]

            if use_dfl:
                reg = self.reg_max
                dists = [0.0, 0.0, 0.0, 0.0]
                for side in range(4):
                    sl = bvals[side * reg : (side + 1) * reg]
                    m = max(sl)
                    exps = [math.exp(v - m) for v in sl]
                    denom = sum(exps) or 1.0
                    dists[side] = sum(idx * (e / denom) for idx, e in enumerate(exps))
                dl, dt, dr, db = dists
            else:
                dl = max(0.0, bvals[0])
                dt = max(0.0, bvals[1])
                dr = max(0.0, bvals[2])
                db = max(0.0, bvals[3])

            ax, ay, st = anchors[i]
            xmin = max(0.0, min(1.0, (ax - dl) * st * inv_w))
            ymin = max(0.0, min(1.0, (ay - dt) * st * inv_h))
            xmax = max(0.0, min(1.0, (ax + dr) * st * inv_w))
            ymax = max(0.0, min(1.0, (ay + db) * st * inv_h))
            if ymax <= ymin or xmax <= xmin:
                continue
            cands.append((best_c, prob, (ymin, xmin, ymax, xmax)))

        return _pack_frigate_nms_rows(
            cands, iou_threshold=self.iou_threshold, max_detections=self.max_detections
        )

    def _decode_python(self, raw_outputs: Sequence[bytes]) -> bytes:
        if self.layout in ("split_dist", "split_dfl"):
            b_meta = self.meta["boxes"]
            s_meta = self.meta["scores"]
            boxes_flat = _dequant_list_py(
                raw_outputs[0], str(b_meta["dtype"]), float(b_meta.get("scale", 1.0)), int(b_meta.get("zero_point", 0))
            )
            scores_flat = _dequant_list_py(
                raw_outputs[1], str(s_meta["dtype"]), float(s_meta.get("scale", 1.0)), int(s_meta.get("zero_point", 0))
            )
            obj_flat: list[float] | None = None
            if self._obj_meta is not None:
                o_meta = self._obj_meta
                obj_flat = _dequant_list_py(
                    raw_outputs[2],
                    str(o_meta["dtype"]),
                    float(o_meta.get("scale", 1.0)),
                    int(o_meta.get("zero_point", 0)),
                )
            return self._decode_ltrb_python(
                boxes_flat,
                scores_flat,
                box_ch=64 if self.layout == "split_dfl" else 4,
                use_dfl=(self.layout == "split_dfl"),
                boxes_cf=bool(b_meta.get("channels_first", False)),
                scores_cf=bool(s_meta.get("channels_first", False)),
                obj_flat=obj_flat,
            )

        if self.layout == "split_6t":
            boxes_flat: list[float] = []
            scores_flat: list[float] = []
            for idx, b_spec in enumerate(self.meta["box_outputs"]):
                boxes_flat.extend(
                    _dequant_list_py(
                        raw_outputs[idx],
                        str(b_spec["dtype"]),
                        float(b_spec.get("scale", 1.0)),
                        int(b_spec.get("zero_point", 0)),
                    )
                )
            for idx, s_spec in enumerate(self.meta["score_outputs"]):
                scores_flat.extend(
                    _dequant_list_py(
                        raw_outputs[3 + idx],
                        str(s_spec["dtype"]),
                        float(s_spec.get("scale", 1.0)),
                        int(s_spec.get("zero_point", 0)),
                    )
                )
            return self._decode_ltrb_python(
                boxes_flat,
                scores_flat,
                box_ch=64 if self.box_mode == "dfl" else 4,
                use_dfl=(self.box_mode == "dfl"),
            )

        # layout == "single"
        out_spec = self.meta["output"]
        vals = _dequant_list_py(
            raw_outputs[0],
            str(out_spec["dtype"]),
            float(out_spec.get("scale", 1.0)),
            int(out_spec.get("zero_point", 0)),
        )
        n = self.num_anchors
        nc = self.num_classes
        ch = 4 + nc
        cls_min = 1e9
        cls_max = -1e9
        if self.channels_first:
            for c in range(4, ch):
                row_off = c * n
                for i in range(n):
                    v = vals[row_off + i]
                    if v < cls_min:
                        cls_min = v
                    if v > cls_max:
                        cls_max = v
        else:
            for i in range(n):
                base = i * ch + 4
                for c in range(nc):
                    v = vals[base + c]
                    if v < cls_min:
                        cls_min = v
                    if v > cls_max:
                        cls_max = v
        need_sigmoid = cls_min < -0.05 or cls_max > 1.05

        raw_cands: list[tuple[int, float, tuple[float, float, float, float]]] = []
        max_box_abs = 0.0
        for i in range(n):
            best_c = -1
            best_v = -1e9
            if self.channels_first:
                for c in range(nc):
                    v = vals[(4 + c) * n + i]
                    if v > best_v:
                        best_v = v
                        best_c = c
            else:
                base = i * ch + 4
                for c in range(nc):
                    v = vals[base + c]
                    if v > best_v:
                        best_v = v
                        best_c = c
            sc = _sigmoid_scalar(best_v) if need_sigmoid else best_v
            if best_c < 0 or sc < self.score_threshold:
                continue
            if self.channels_first:
                cx, cy, bw, bh = vals[i], vals[n + i], vals[2 * n + i], vals[3 * n + i]
            else:
                b0 = i * ch
                cx, cy, bw, bh = vals[b0], vals[b0 + 1], vals[b0 + 2], vals[b0 + 3]
            max_box_abs = max(max_box_abs, abs(cx), abs(cy), abs(bw), abs(bh))
            raw_cands.append((best_c, sc, (cx, cy, bw, bh)))

        scale_px = max_box_abs > 2.0
        cands: list[tuple[int, float, tuple[float, float, float, float]]] = []
        for cid, sc, (cx, cy, bw, bh) in raw_cands:
            if scale_px:
                cx /= self.width
                cy /= self.height
                bw /= self.width
                bh /= self.height
            ymin = max(0.0, min(1.0, cy - bh * 0.5))
            xmin = max(0.0, min(1.0, cx - bw * 0.5))
            ymax = max(0.0, min(1.0, cy + bh * 0.5))
            xmax = max(0.0, min(1.0, cx + bw * 0.5))
            if ymax <= ymin or xmax <= xmin:
                continue
            cands.append((cid, sc, (ymin, xmin, ymax, xmax)))
        return _pack_frigate_nms_rows(
            cands, iou_threshold=self.iou_threshold, max_detections=self.max_detections
        )


def decoder_from_meta(
    meta: dict[str, Any],
    *,
    score_threshold: float = DEFAULT_SCORE_THRESHOLD,
    iou_threshold: float = DEFAULT_IOU_THRESHOLD,
    max_detections: int = MAX_FRIGATE_DETECTIONS,
) -> SsdDecoder | YoloDecoder:
    """Instantiate the matching TPU output decoder from a compiled metadata JSON dict."""
    fmt = str(meta.get("format") or "")
    if fmt == "headless-tpu-yolo-v1" or ("layout" in meta and "anchors_f32_b64" not in meta):
        return YoloDecoder(
            meta,
            score_threshold=score_threshold,
            iou_threshold=iou_threshold,
            max_detections=max_detections,
        )
    return SsdDecoder(
        meta,
        score_threshold=score_threshold,
        iou_threshold=iou_threshold,
        max_detections=max_detections,
    )


# ---------------------------------------------------------------------------
# Persistent `tpu-ctl serve` subprocess wrapper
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
    """Manages a persistent `tpu-ctl serve <model.dgc>` worker process."""

    def __init__(
        self,
        dgc_path: pathlib.Path,
        decoder: SsdDecoder | YoloDecoder,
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
        self.output_map: list[int] = []
        self.box_out_idx = 0
        self.score_out_idx = 1

    @staticmethod
    def _match_outputs(
        runtime_outputs: list[dict[str, Any]],
        expected: list[tuple[str, int]],
    ) -> tuple[list[int], list[int]]:
        """Map canonical decoder outputs to runtime `tpu-ctl serve` output indices."""
        if len(runtime_outputs) != len(expected):
            raise RuntimeError(
                f"expected {len(expected)} TPU outputs, got {len(runtime_outputs)}"
            )
        rt_sizes = [int(o.get("bytes", o.get("size_bytes", 0))) for o in runtime_outputs]
        rt_names = [str(o.get("name") or "") for o in runtime_outputs]
        used: set[int] = set()
        mapping: list[int | None] = [None] * len(expected)

        # Pass 1: exact name + exact byte size match.
        for exp_i, (exp_name, exp_sz) in enumerate(expected):
            if not exp_name:
                continue
            matches = [
                rt_i
                for rt_i, (rn, rs) in enumerate(zip(rt_names, rt_sizes))
                if rt_i not in used and rn == exp_name and rs == exp_sz
            ]
            if len(matches) == 1:
                mapping[exp_i] = matches[0]
                used.add(matches[0])

        # Pass 2: iterative unique byte-size match (handles unnamed or DarwiNN-renamed outputs).
        while True:
            progressed = False
            for exp_i, (exp_name, exp_sz) in enumerate(expected):
                if mapping[exp_i] is not None:
                    continue
                matches = [
                    rt_i
                    for rt_i, rs in enumerate(rt_sizes)
                    if rt_i not in used and rs == exp_sz
                ]
                if len(matches) == 1:
                    mapping[exp_i] = matches[0]
                    used.add(matches[0])
                    progressed = True
            if not progressed:
                break

        for exp_i, (exp_name, exp_sz) in enumerate(expected):
            if mapping[exp_i] is None:
                raise RuntimeError(
                    f"TPU outputs {list(zip(rt_names, rt_sizes))} cannot uniquely match "
                    f"expected output[{exp_i}] ({exp_name!r}, {exp_sz} bytes)"
                )

        return rt_sizes, [int(i) for i in mapping if i is not None]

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
            raise RuntimeError(f"tpu-ctl serve exited before ready (rc={rc})")
        try:
            header = json.loads(ready_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(f"invalid readiness header from tpu-ctl serve: {ready_line!r}") from exc
        if header.get("status") != "ready":
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(f"unexpected readiness status from tpu-ctl serve: {header!r}")

        inputs = header.get("inputs") or []
        outputs = header.get("outputs") or []
        if len(inputs) != 1:
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(f"expected 1 TPU input, got in={len(inputs)} out={len(outputs)}")

        self.input_bytes_len = int(inputs[0].get("bytes", inputs[0].get("size_bytes", 0)))
        if self.input_bytes_len != self.decoder.input_bytes_len:
            proc.terminate()
            proc.wait(timeout=5)
            raise RuntimeError(
                f"TPU input size {self.input_bytes_len} != decoder expected {self.decoder.input_bytes_len}"
            )
        try:
            self.output_sizes, self.output_map = self._match_outputs(outputs, self.decoder.expected_outputs())
        except RuntimeError:
            proc.terminate()
            proc.wait(timeout=5)
            raise
        if len(self.output_map) >= 2:
            self.box_out_idx, self.score_out_idx = self.output_map[0], self.output_map[1]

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

    def infer(self, tensor_bytes: bytes) -> tuple[bytes, ...]:
        """Run one synchronous inference on the Tensor Edge TPU (/dev/abrolhos or /dev/buenos) and return canonical raw output tensors."""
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
            outs = [_read_exact(self._proc.stdout, sz) for sz in self.output_sizes]
        except (BrokenPipeError, EOFError, OSError):
            # Single transparent restart if worker died mid-stream.
            self.start()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            self._proc.stdin.write(tensor_bytes)
            self._proc.stdin.flush()
            outs = [_read_exact(self._proc.stdout, sz) for sz in self.output_sizes]
        return tuple(outs[idx] for idx in self.output_map)


# ---------------------------------------------------------------------------
# Protocol handler (decoupled from ZMQ socket for clean unit testing)
# ---------------------------------------------------------------------------


def compile_model_on_device(
    tflite_bytes: bytes,
    model_name: str,
    cache_dir: pathlib.Path,
    *,
    tpu_cli: pathlib.Path = DEFAULT_TPU_CLI,
    inspect_timeout_s: float = DEFAULT_INSPECT_TIMEOUT_S,
    strip_timeout_s: float = DEFAULT_STRIP_TIMEOUT_S,
    compile_timeout_s: float = DEFAULT_COMPILE_TIMEOUT_S,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Inspect, optionally strip SSD post-process, and compile an INT8 SSD/YOLO .tflite to (.dgc, .json)."""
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
            inspect_meta_path = td_path / "inspect.json"
            stripped_path = td_path / "stripped.tflite"
            tmp_meta = td_path / "meta.json"
            tmp_dgc = td_path / "model.dgc"
            raw_path.write_bytes(tflite_bytes)

            try:
                r_insp = subprocess.run(
                    [sys.executable, str(tpu_cli), "inspect", str(raw_path), "--meta", str(inspect_meta_path)],
                    capture_output=True,
                    text=True,
                    timeout=inspect_timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"tpu-ctl inspect timed out after {inspect_timeout_s}s") from exc
            if r_insp.returncode != 0:
                raise RuntimeError(f"tpu-ctl inspect failed: {(r_insp.stderr or r_insp.stdout).strip()}")

            inspect_meta = json.loads(inspect_meta_path.read_text(encoding="utf-8"))
            if inspect_meta.get("has_ssd_postprocess"):
                try:
                    r_strip = subprocess.run(
                        [sys.executable, str(tpu_cli), "strip-ssd", str(raw_path), str(stripped_path), "--meta", str(tmp_meta)],
                        capture_output=True,
                        text=True,
                        timeout=strip_timeout_s,
                        check=False,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise RuntimeError(f"tpu-ctl strip-ssd timed out after {strip_timeout_s}s") from exc
                if r_strip.returncode != 0:
                    raise RuntimeError(f"tpu-ctl strip-ssd failed: {(r_strip.stderr or r_strip.stdout).strip()}")
                compile_src = stripped_path
            else:
                yolo_meta = build_yolo_meta_from_inspect(inspect_meta)
                tmp_meta.write_text(json.dumps(yolo_meta, indent=2) + "\n", encoding="utf-8")
                compile_src = raw_path

            try:
                r_comp = subprocess.run(
                    [sys.executable, str(tpu_cli), "compile", str(compile_src), str(tmp_dgc)],
                    capture_output=True,
                    text=True,
                    timeout=compile_timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"tpu-ctl compile timed out after {compile_timeout_s}s") from exc
            if r_comp.returncode != 0:
                raise RuntimeError(f"tpu-ctl compile failed: {(r_comp.stderr or r_comp.stdout).strip()}")

            os.replace(tmp_dgc, dgc_path)
            os.replace(tmp_meta, meta_path)

    # Atomically update canonical model-name symlinks so subsequent startups hit cache immediately.
    for link_path, target_path in ((alias_dgc, dgc_path), (alias_meta, meta_path)):
        tmp_link = cache_dir / f".link.{os.getpid()}.{time.time_ns()}"
        os.symlink(target_path.name, tmp_link)
        os.replace(tmp_link, link_path)

    return dgc_path, meta_path


compile_ssd_model_on_device = compile_model_on_device


class FrigateZmqBridge:
    """Handles Frigate ZMQ multipart requests (model handshake + SSD/YOLO TPU inference)."""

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
        self._pinned_model = model_path is not None

        self.decoder: SsdDecoder | YoloDecoder | None = None
        self.client: Any = None
        self.loaded_model_name: str | None = None
        self.inferences_total = 0
        self.total_infer_ms = 0.0
        self._last_log_t = time.monotonic()

        if model_path is not None:
            resolved_meta = meta_path or model_path.with_suffix(".json")
            self.load_compiled_model(model_path, resolved_meta, model_name=model_path.name)

    def _default_client_factory(
        self, dgc_path: pathlib.Path, decoder: SsdDecoder | YoloDecoder
    ) -> TpuServeClient:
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
        return compile_model_on_device(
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
            raise FileNotFoundError(f"TPU model metadata JSON not found: {meta_path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        decoder = decoder_from_meta(
            meta,
            score_threshold=self.score_threshold,
            iou_threshold=self.iou_threshold,
        )
        # Tensor Edge TPU (/dev/abrolhos & /dev/buenos) supports concurrent DarwiNN contexts, so start the new
        # worker before stopping the old one to keep atomic rollback on failure.
        new_client = self._client_factory(dgc_path, decoder)
        if self.client is not None:
            self.client.stop()
        self.decoder = decoder
        self.client = new_client
        self.loaded_model_name = model_name
        if isinstance(decoder, YoloDecoder) and decoder.input_quant_warning:
            print(
                f"[tpu-zmq-bridge] WARNING: {model_name!r}: {decoder.input_quant_warning}",
                file=sys.stderr,
                flush=True,
            )
        kind = f"yolo:{decoder.layout}" if isinstance(decoder, YoloDecoder) else "ssd"
        print(
            f"[tpu-zmq-bridge] loaded TPU model {model_name!r} "
            f"(type={kind}, dgc={dgc_path.name}, input={decoder.input_shape}/{decoder.input_dtype}, "
            f"anchors={decoder.num_anchors}, classes={decoder.num_classes})",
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
            if self._pinned_model and self.client is not None and self.decoder is not None:
                return [json.dumps({"model_available": True, "model_loaded": True}).encode("utf-8")]
            if not req_name:
                loaded = self.client is not None and self.decoder is not None
                return [json.dumps({"model_available": loaded, "model_loaded": loaded}).encode("utf-8")]
            try:
                safe_req = sanitize_model_name(req_name)
            except ValueError as exc:
                print(f"[tpu-zmq-bridge] rejected invalid model_request name {req_name!r}: {exc}", file=sys.stderr, flush=True)
                return [json.dumps({"model_available": False, "model_loaded": False}).encode("utf-8")]
            if self.client is not None and self.decoder is not None and self.loaded_model_name == safe_req:
                return [json.dumps({"model_available": True, "model_loaded": True}).encode("utf-8")]
            try:
                if self._try_load_cached_model(safe_req):
                    return [json.dumps({"model_available": True, "model_loaded": True}).encode("utf-8")]
            except Exception as exc:
                print(
                    f"[tpu-zmq-bridge] failed loading cached model {req_name!r}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            return [json.dumps({"model_available": False, "model_loaded": False}).encode("utf-8")]

        # 2. Model transfer from Frigate ZmqIpcDetector -> inspect/strip + compile on Tensor Edge TPU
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
        tensor_bytes = frames[1]
        if len(tensor_bytes) != self.decoder.input_bytes_len:
            print(
                f"[tpu-zmq-bridge] payload size mismatch: got {len(tensor_bytes)}, "
                f"expected {self.decoder.input_bytes_len}",
                file=sys.stderr,
                flush=True,
            )
            return [_ZERO_DETECTIONS_BYTES]

        try:
            prepared_bytes = self.decoder.prepare_input_bytes(tensor_bytes, dtype)
        except ValueError as exc:
            print(f"[tpu-zmq-bridge] {exc}", file=sys.stderr, flush=True)
            return [_ZERO_DETECTIONS_BYTES]

        t0 = time.monotonic()
        try:
            raw_outputs = self.client.infer(prepared_bytes)
            det_bytes = self.decoder.decode_outputs(raw_outputs)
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
        description="Frigate NVR ZeroMQ IPC detector bridge for Google Tensor Edge TPU (GS101 abrolhos / Tensor G5 buenos).",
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
        help=f"Directory for compiled .dgc + .json SSD/YOLO models (default: {DEFAULT_CACHE_DIR}).",
    )
    p.add_argument("--model", type=pathlib.Path, default=None, help="Optional precompiled .dgc model to load at startup.")
    p.add_argument("--meta", type=pathlib.Path, default=None, help="Optional model metadata .json path (defaults to <model>.json).")
    p.add_argument("--tpu-cli", type=pathlib.Path, default=DEFAULT_TPU_CLI, help=f"Path to tpu-ctl (default: {DEFAULT_TPU_CLI}).")
    p.add_argument("--power-state", type=int, default=DEFAULT_POWER_STATE, help=f"TPU DVFS state 0..7 (default: {DEFAULT_POWER_STATE}).")
    p.add_argument("--score-threshold", type=float, default=DEFAULT_SCORE_THRESHOLD, help=f"Minimum detection score before NMS (default: {DEFAULT_SCORE_THRESHOLD}).")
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
