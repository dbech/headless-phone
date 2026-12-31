#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/bin/tpu-ctl."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import pathlib
import struct
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._helpers import (  # noqa: E402
    create_fake_buenos_tree,
    load_script_module,
    make_bionic_slot_fallback_harness,
)

SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "tpu-ctl"
tpu = load_script_module(SCRIPT_PATH, "headless_tpu")


# ---------------------------------------------------------------------------
# Minimal FlatBuffer builder for constructing synthetic TFLite v3 test models
# ---------------------------------------------------------------------------


class _MiniFB:
    """Bottom-up FlatBuffer builder matching the TFLite v3 binary schema."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def _pad(self, align: int) -> None:
        rem = len(self.buf) % align
        if rem:
            self.buf.extend(b"\x00" * (align - rem))

    def add_bytes_vec(self, data: bytes) -> int:
        self._pad(4)
        off = len(self.buf)
        self.buf.extend(struct.pack("<I", len(data)))
        self.buf.extend(data)
        self._pad(4)
        return off

    def add_str(self, s: str) -> int:
        raw = s.encode("utf-8")
        self._pad(4)
        off = len(self.buf)
        self.buf.extend(struct.pack("<I", len(raw)))
        self.buf.extend(raw + b"\x00")
        self._pad(4)
        return off

    def add_i32_vec(self, vals: list[int]) -> int:
        self._pad(4)
        off = len(self.buf)
        self.buf.extend(struct.pack("<I", len(vals)))
        for v in vals:
            self.buf.extend(struct.pack("<i", v))
        return off

    def add_f32_vec(self, vals: list[float]) -> int:
        self._pad(4)
        off = len(self.buf)
        self.buf.extend(struct.pack("<I", len(vals)))
        for v in vals:
            self.buf.extend(struct.pack("<f", v))
        return off

    def add_i64_vec(self, vals: list[int]) -> int:
        self._pad(8)
        off = len(self.buf)
        self.buf.extend(struct.pack("<I", len(vals)))
        for v in vals:
            self.buf.extend(struct.pack("<q", v))
        return off


def _build_flexbuffers_map(entries: dict[str, object]) -> bytes:
    """Build a valid FlatBuffers FlexBuffers root Map (4-byte element width)."""
    buf = bytearray()
    items = sorted(entries.items(), key=lambda kv: kv[0])

    # 1. NUL-terminated key strings
    key_offs: list[int] = []
    for k, _ in items:
        key_offs.append(len(buf))
        buf.extend(k.encode("utf-8") + b"\x00")

    # 2. String value payloads (u32 length prefix followed by UTF-8 + NUL)
    str_offs: dict[int, int] = {}
    for idx, (_, v) in enumerate(items):
        if isinstance(v, str):
            rem = len(buf) % 4
            if rem:
                buf.extend(b"\x00" * (4 - rem))
            raw = v.encode("utf-8")
            buf.extend(struct.pack("<I", len(raw)))
            str_offs[idx] = len(buf)
            buf.extend(raw + b"\x00")

    def pad4() -> None:
        rem = len(buf) % 4
        if rem:
            buf.extend(b"\x00" * (4 - rem))

    # 3. Keys typed vector: [u32 count] [u32 rel_off_0] ...
    pad4()
    buf.extend(struct.pack("<I", len(items)))
    keys_off = len(buf)
    for k_off in key_offs:
        slot = len(buf)
        buf.extend(struct.pack("<I", slot - k_off))

    # 4. Map header: [keys_rel_off, keys_width=4, count]
    pad4()
    keys_slot = len(buf)
    buf.extend(struct.pack("<III", keys_slot - keys_off, 4, len(items)))
    map_off = len(buf)

    # 5. Values vector (elem_width=4) + packed type bytes
    type_bytes = bytearray()
    for idx, (_, v) in enumerate(items):
        if isinstance(v, bool):
            buf.extend(struct.pack("<I", 1 if v else 0))
            type_bytes.append((tpu._FBT_BOOL << 2) | 0)
        elif isinstance(v, int):
            buf.extend(struct.pack("<i", v))
            type_bytes.append((tpu._FBT_INT << 2) | 2)
        elif isinstance(v, float):
            buf.extend(struct.pack("<f", v))
            type_bytes.append((tpu._FBT_FLOAT << 2) | 2)
        elif isinstance(v, str):
            slot = len(buf)
            buf.extend(struct.pack("<I", slot - str_offs[idx]))
            type_bytes.append((tpu._FBT_STRING << 2) | 2)
        elif v is None:
            buf.extend(struct.pack("<I", 0))
            type_bytes.append((tpu._FBT_NULL << 2) | 0)
        else:
            raise TypeError(f"unsupported test FlexBuffers value type: {type(v)!r}")
    buf.extend(type_bytes)

    # 6. Root trailer: [u32 rel_off to map] [packed_type=(FBT_MAP<<2)|2] [parent_width=4]
    pad4()
    root_off = len(buf)
    buf.extend(struct.pack("<IBB", root_off - map_off, (tpu._FBT_MAP << 2) | 2, 4))
    return bytes(buf)


def build_synthetic_ssd_tflite(
    *,
    anchors: list[tuple[float, float, float, float]],
    anchor_dtype: str = "float32",
    anchor_quant: tuple[float, int] | tuple[list[float], list[int]] | None = None,
    include_postprocess: bool = True,
    share_box_dequant: bool = False,
    score_channels: int = 91,
    include_custom_options: bool = True,
    postprocess_options: dict[str, object] | None = None,
) -> bytes:
    """Build a valid minimal TFLite v3 SSD FlatBuffer matching MobileDet's graph structure.

    Tensors:
      0: input          UINT8  [1, 320, 320, 3]
      1: anchors        F32    [N, 4]  (buffer 1)
      2: boxes_u8       UINT8  [1, N, 4]  (scale=0.1, zp=128)
      3: boxes_f32      F32    [1, N, 4]
      4: scores_u8      UINT8  [1, N, score_channels] (scale=1/256, zp=0)
      5: scores_f32     F32    [1, N, score_channels]
      6..9: postprocess outputs F32 []
    Ops:
      0: CONV_2D (builtin=3)           0 -> 2
      1: DEQUANTIZE (builtin=6)        2 -> 3
      2: LOGISTIC (builtin=14)         0 -> 4   (or uses 3 if share_box_dequant)
      3: DEQUANTIZE (builtin=6)        4 -> 5
      4: CUSTOM TFLite_Detection_PostProcess [3, 5, 1] -> [6, 7, 8, 9]
    """
    # _FlatBufReader uses unsigned u32 forward offsets (pos + u32(pos)), so every referenced
    # child MUST live at a higher offset than the table/vector slot referencing it.
    fb = _MiniFB()
    # Header: u32 root_offset, char[4] "TFL3"
    fb.buf.extend(struct.pack("<I4s", 0, b"TFL3"))

    # Reserve root table + vectors using a simple patch helper:
    patches: list[tuple[int, str]] = []
    targets: dict[str, int] = {}

    def emit_table_patched(name: str, num_fields: int, fields: dict[int, tuple[str, object]]) -> int:
        fb._pad(4)
        vtable_off = len(fb.buf)
        vtable_size = 4 + 2 * num_fields
        fb.buf.extend(b"\x00" * vtable_size)
        fb._pad(4)
        tbl_off = len(fb.buf)
        targets[name] = tbl_off
        fb.buf.extend(struct.pack("<i", tbl_off - vtable_off))
        foffs = [0] * num_fields
        for fi in range(num_fields):
            if fi not in fields:
                continue
            kind, val = fields[fi]
            if kind == "u8":
                foffs[fi] = len(fb.buf) - tbl_off
                fb.buf.append(int(val) & 0xFF)
            elif kind == "u32":
                fb._pad(4)
                foffs[fi] = len(fb.buf) - tbl_off
                fb.buf.extend(struct.pack("<I", int(val)))
            elif kind == "i32":
                fb._pad(4)
                foffs[fi] = len(fb.buf) - tbl_off
                fb.buf.extend(struct.pack("<i", int(val)))
            elif kind == "ref":
                fb._pad(4)
                slot = len(fb.buf)
                foffs[fi] = slot - tbl_off
                patches.append((slot, str(val)))
                fb.buf.extend(struct.pack("<I", 0))
        fb._pad(4)
        obj_size = len(fb.buf) - tbl_off
        struct.pack_into("<HH", fb.buf, vtable_off, vtable_size, obj_size)
        for fi, fo in enumerate(foffs):
            struct.pack_into("<H", fb.buf, vtable_off + 4 + 2 * fi, fo)
        return tbl_off

    def emit_ref_vec(name: str, item_names: list[str]) -> int:
        fb._pad(4)
        off = len(fb.buf)
        targets[name] = off
        fb.buf.extend(struct.pack("<I", len(item_names)))
        for item in item_names:
            slot = len(fb.buf)
            patches.append((slot, item))
            fb.buf.extend(struct.pack("<I", 0))
        return off

    # 1. Root Model table (fields: 0=version, 1=opcodes, 2=subgraphs, 4=buffers, 7=signature_defs)
    root_off = emit_table_patched(
        "root",
        8,
        {
            0: ("u32", 3),
            1: ("ref", "opcodes_vec"),
            2: ("ref", "subgraphs_vec"),
            4: ("ref", "buffers_vec"),
            7: ("ref", "sig_vec"),
        },
    )
    struct.pack_into("<I", fb.buf, 0, root_off)

    # 2. Top-level vectors (written BEFORE their referenced tables so all u32 offsets are positive!)
    emit_ref_vec("opcodes_vec", ["oc0", "oc1", "oc2", "oc3"])
    emit_ref_vec("subgraphs_vec", ["sg0"])
    emit_ref_vec("buffers_vec", ["buf0", "buf1"])
    emit_ref_vec("sig_vec", ["sig0"])

    # 3. Subgraph 0
    emit_table_patched(
        "sg0",
        5,
        {
            0: ("ref", "tensors_vec"),
            1: ("ref", "sg_in"),
            2: ("ref", "sg_out"),
            3: ("ref", "ops_vec"),
        },
    )
    emit_ref_vec("tensors_vec", [f"t{i}" for i in range(10)])
    op_names = ["op0", "op1", "op2", "op3"] + (["op4"] if include_postprocess else [])
    emit_ref_vec("ops_vec", op_names)

    # 4. Operator codes (0: CONV=3, 1: DEQUANT=6, 2: LOGISTIC=14, 3: CUSTOM=32)
    emit_table_patched("oc0", 4, {0: ("u8", 3), 3: ("i32", 3)})
    emit_table_patched("oc1", 4, {0: ("u8", 6), 3: ("i32", 6)})
    emit_table_patched("oc2", 4, {0: ("u8", 14), 3: ("i32", 14)})
    emit_table_patched("oc3", 4, {0: ("u8", 32), 1: ("ref", "pp_code_str"), 3: ("i32", 32)})

    # 5. Buffers (buf0=empty, buf1=anchors float32)
    emit_table_patched("buf0", 1, {})
    emit_table_patched("buf1", 1, {0: ("ref", "anchors_bytes")})
    emit_table_patched("sig0", 1, {})

    # 6. Tensors
    n = len(anchors)
    anc_ty = {"float32": 0, "uint8": 3, "int8": 9}[anchor_dtype]
    tensor_specs = [
        (0, "input", [1, 320, 320, 3], 3, 0, None),
        (1, "anchors", [n, 4], anc_ty, 1, anchor_quant),
        (2, "boxes_u8", [1, n, 4], 3, 0, (0.1, 128)),
        (3, "boxes_f32", [1, n, 4], 0, 0, None),
        (4, "scores_u8", [1, n, score_channels], 3, 0, (1.0 / 256.0, 0)),
        (5, "scores_f32", [1, n, score_channels], 0, 0, None),
        (6, "pp_0", [], 0, 0, None),
        (7, "pp_1", [], 0, 0, None),
        (8, "pp_2", [], 0, 0, None),
        (9, "pp_3", [], 0, 0, None),
    ]
    for idx, nm, sh, ty, bi, q in tensor_specs:
        fields: dict[int, tuple[str, object]] = {
            0: ("ref", f"t{idx}_sh"),
            1: ("u8", ty),
            2: ("u32", bi),
            3: ("ref", f"t{idx}_nm"),
        }
        if q is not None:
            fields[4] = ("ref", f"t{idx}_q")
        emit_table_patched(f"t{idx}", 5, fields)

    for idx, _, _, _, _, q in tensor_specs:
        if q is not None:
            emit_table_patched(f"t{idx}_q", 4, {2: ("ref", f"t{idx}_qsc"), 3: ("ref", f"t{idx}_qzp")})

    # 7. Operators
    op_defs = [
        ("op0", 0, [0], [2]),
        ("op1", 1, [2], [3]),
        ("op2", 2, [3] if share_box_dequant else [0], [4]),
        ("op3", 1, [4], [5]),
    ]
    if include_postprocess:
        op_defs.append(("op4", 3, [3, 5, 1], [6, 7, 8, 9]))
    for oname, oc_i, _, _ in op_defs:
        op_fields: dict[int, tuple[str, object]] = {
            0: ("u32", oc_i),
            1: ("ref", f"{oname}_in"),
            2: ("ref", f"{oname}_out"),
        }
        num_op_fields = 3
        if oname == "op4" and include_custom_options:
            op_fields[5] = ("ref", "pp_custom_opts")
            num_op_fields = 6
        emit_table_patched(oname, num_op_fields, op_fields)

    # 8. Leaf vectors & strings
    targets["sg_in"] = fb.add_i32_vec([0])
    targets["sg_out"] = fb.add_i32_vec([6, 7, 8, 9] if include_postprocess else [3, 5])
    targets["pp_code_str"] = fb.add_str(tpu.POSTPROCESS_CUSTOM_CODE)
    if include_postprocess and include_custom_options:
        opts = (
            postprocess_options
            if postprocess_options is not None
            else {
                "y_scale": 10.0,
                "x_scale": 10.0,
                "h_scale": 5.0,
                "w_scale": 5.0,
                "num_classes": score_channels - 1 if score_channels > 1 else score_channels,
                "max_detections": 10,
                "use_regular_nms": False,
            }
        )
        targets["pp_custom_opts"] = fb.add_bytes_vec(_build_flexbuffers_map(opts))
    if anchor_dtype == "float32":
        anc_raw = b"".join(struct.pack("<4f", *a) for a in anchors)
    elif anchor_dtype == "uint8":
        if anchor_quant is not None and not isinstance(anchor_quant[0], list):
            sc, zp = float(anchor_quant[0]), int(anchor_quant[1])
        else:
            sc, zp = 1.0 / 255.0, 0
        anc_raw = bytes(max(0, min(255, round(v / sc + zp))) for a in anchors for v in a)
    elif anchor_dtype == "int8":
        if anchor_quant is not None and not isinstance(anchor_quant[0], list):
            sc, zp = float(anchor_quant[0]), int(anchor_quant[1])
        else:
            sc, zp = 1.0 / 127.0, 0
        anc_raw = b"".join(struct.pack("<b", max(-128, min(127, round(v / sc + zp)))) for a in anchors for v in a)
    else:
        raise ValueError(anchor_dtype)
    targets["anchors_bytes"] = fb.add_bytes_vec(anc_raw)
    for idx, nm, sh, _, _, q in tensor_specs:
        targets[f"t{idx}_sh"] = fb.add_i32_vec(sh)
        targets[f"t{idx}_nm"] = fb.add_str(nm)
        if q is not None:
            q_scales = q[0] if isinstance(q[0], list) else [q[0]]
            q_zps = q[1] if isinstance(q[1], list) else [q[1]]
            targets[f"t{idx}_qsc"] = fb.add_f32_vec([float(x) for x in q_scales])
            targets[f"t{idx}_qzp"] = fb.add_i64_vec([int(x) for x in q_zps])
    for oname, _, ins, outs in op_defs:
        targets[f"{oname}_in"] = fb.add_i32_vec(ins)
        targets[f"{oname}_out"] = fb.add_i32_vec(outs)

    for slot, tgt_name in patches:
        tgt = targets[tgt_name]
        assert tgt > slot, f"non-forward offset for {tgt_name}: {tgt} <= {slot}"
        struct.pack_into("<I", fb.buf, slot, tgt - slot)

    return bytes(fb.buf)


class TestSsdStripper(unittest.TestCase):
    def test_strip_ssd_removes_postprocess_and_dequantize_and_clears_signature_defs(self) -> None:
        anchors = [(0.5, 0.5, 0.4, 0.4), (0.25, 0.25, 0.2, 0.2)]
        raw = build_synthetic_ssd_tflite(anchors=anchors, include_postprocess=True)

        patched, meta = tpu.strip_ssd_postprocess(raw)

        # Verify stripped metadata
        self.assertEqual(meta["format"], "headless-tpu-ssd-v1")
        self.assertEqual(meta["num_anchors"], 2)
        self.assertEqual(meta["num_classes"], 91)
        self.assertEqual(meta["postprocess_num_classes"], 90)
        self.assertTrue(meta["has_background_class"])
        self.assertEqual(meta["scales"], {"y": 10.0, "x": 10.0, "h": 5.0, "w": 5.0})
        self.assertEqual(meta["postprocess"]["max_detections"], 10)
        self.assertFalse(meta["postprocess"]["use_regular_nms"])
        self.assertEqual(meta["boxes"]["name"], "boxes_u8")
        self.assertEqual(meta["boxes"]["dtype"], "uint8")
        self.assertAlmostEqual(meta["boxes"]["scale"], 0.1, places=5)
        self.assertEqual(meta["boxes"]["zero_point"], 128)
        self.assertEqual(meta["scores"]["name"], "scores_u8")
        self.assertEqual(meta["scores"]["dtype"], "uint8")
        self.assertAlmostEqual(meta["scores"]["scale"], 1.0 / 256.0, places=6)
        self.assertEqual(meta["scores"]["zero_point"], 0)
        self.assertEqual(meta["stripped_op_indices"], [1, 3, 4])

        decoded_anc = struct.unpack("<8f", base64.b64decode(meta["anchors_f32_b64"]))
        self.assertAlmostEqual(decoded_anc[0], 0.5, places=5)
        self.assertAlmostEqual(decoded_anc[7], 0.2, places=5)

        # Verify patched FlatBuffer structure directly via _FlatBufReader
        r = tpu._FlatBufReader(patched)
        root = r.u32(0)
        self.assertEqual(r.table_field(root, 7), 0)  # signature_defs cleared
        sg = r.read_table_vec(r.table_field(root, 2))[0][0]
        outs, _ = r.read_i32_vec(r.table_field(sg, 2))
        ops, _ = r.read_table_vec(r.table_field(sg, 3))
        self.assertEqual(outs, [2, 4])  # boxes_u8, scores_u8
        self.assertEqual(len(ops), 2)   # only CONV_2D (op0) and LOGISTIC (op2) remain

        # Confirm shifted operator table offset still resolves cleanly to op2 (LOGISTIC, oc=2)
        oc_idx = r.u32(r.table_field(ops[1], 0))
        self.assertEqual(oc_idx, 2)

    def test_strip_ssd_preserves_shared_dequantize(self) -> None:
        raw = build_synthetic_ssd_tflite(
            anchors=[(0.5, 0.5, 0.4, 0.4)],
            include_postprocess=True,
            share_box_dequant=True,
        )
        patched, meta = tpu.strip_ssd_postprocess(raw)
        # op1 (box DEQUANTIZE) feeds op2, so only op3 (score DEQUANTIZE) and op4 (PostProcess) may be dropped!
        self.assertEqual(meta["stripped_op_indices"], [3, 4])
        self.assertEqual(meta["boxes"]["name"], "boxes_f32")
        self.assertEqual(meta["scores"]["name"], "scores_u8")

        r = tpu._FlatBufReader(patched)
        sg = r.read_table_vec(r.table_field(r.u32(0), 2))[0][0]
        outs, _ = r.read_i32_vec(r.table_field(sg, 2))
        self.assertEqual(outs, [3, 4])

    def test_strip_ssd_dequantizes_uint8_and_int8_anchors(self) -> None:
        want = [(0.5, 0.25, 0.4, 0.2), (0.75, 0.6, 0.3, 0.1)]
        for dtype, q in (("uint8", (0.005, 0)), ("int8", (0.01, -10))):
            with self.subTest(anchor_dtype=dtype):
                raw = build_synthetic_ssd_tflite(
                    anchors=want,
                    anchor_dtype=dtype,
                    anchor_quant=q,
                )
                _, meta = tpu.strip_ssd_postprocess(raw)
                self.assertEqual(meta["num_anchors"], 2)
                anc_f32 = struct.unpack("<8f", base64.b64decode(meta["anchors_f32_b64"]))
                flat_want = [v for tup in want for v in tup]
                for got_v, want_v in zip(anc_f32, flat_want):
                    self.assertAlmostEqual(got_v, want_v, delta=q[0])

        # Missing quantization parameters on quantized anchors must fail explicitly
        missing_q = build_synthetic_ssd_tflite(anchors=want, anchor_dtype="uint8", anchor_quant=None)
        with self.assertRaisesRegex(ValueError, "per-tensor quantization"):
            tpu.strip_ssd_postprocess(missing_q)

        # Per-axis quantization (multiple scales/zero_points) must fail explicitly
        per_axis_q = build_synthetic_ssd_tflite(
            anchors=want,
            anchor_dtype="uint8",
            anchor_quant=([0.005, 0.01], [0, 0]),
        )
        with self.assertRaisesRegex(ValueError, "per-tensor quantization"):
            tpu.strip_ssd_postprocess(per_axis_q)

    def test_strip_ssd_rejects_invalid_and_non_ssd_models(self) -> None:
        with self.assertRaises(ValueError):
            tpu.strip_ssd_postprocess(b"not-a-tflite")
        non_ssd = build_synthetic_ssd_tflite(anchors=[(0.5, 0.5, 0.2, 0.2)], include_postprocess=False)
        with self.assertRaises(ValueError):
            tpu.strip_ssd_postprocess(non_ssd)

    def test_strip_ssd_reads_custom_scales_and_no_background_class(self) -> None:
        raw = build_synthetic_ssd_tflite(
            anchors=[(0.5, 0.5, 0.4, 0.4)],
            score_channels=20,
            postprocess_options={
                "y_scale": 12.5,
                "x_scale": 8.0,
                "h_scale": 6.0,
                "w_scale": 4.0,
                "num_classes": 20,
            },
        )
        _, meta = tpu.strip_ssd_postprocess(raw)
        self.assertEqual(meta["num_classes"], 20)
        self.assertEqual(meta["postprocess_num_classes"], 20)
        self.assertFalse(meta["has_background_class"])
        self.assertAlmostEqual(meta["scales"]["y"], 12.5, places=5)
        self.assertAlmostEqual(meta["scales"]["x"], 8.0, places=5)
        self.assertAlmostEqual(meta["scales"]["h"], 6.0, places=5)
        self.assertAlmostEqual(meta["scales"]["w"], 4.0, places=5)

        # Decode with has_background_class=False -> class index 0 stays class_id 0!
        boxes_u8 = bytes([128, 128, 128, 128])
        scores_u8 = bytearray(20)
        scores_u8[0] = 220
        dets = tpu.decode_ssd_detections(boxes_u8, bytes(scores_u8), meta, score_threshold=0.5)
        self.assertEqual(len(dets), 1)
        self.assertEqual(dets[0]["class_id"], 0)

    def test_strip_ssd_rejects_missing_or_invalid_postprocess_options(self) -> None:
        anchors = [(0.5, 0.5, 0.2, 0.2)]
        no_opts = build_synthetic_ssd_tflite(anchors=anchors, include_custom_options=False)
        with self.assertRaisesRegex(ValueError, "custom_options"):
            tpu.strip_ssd_postprocess(no_opts)

        missing_scale = build_synthetic_ssd_tflite(
            anchors=anchors,
            postprocess_options={"x_scale": 10.0, "h_scale": 5.0, "w_scale": 5.0, "num_classes": 90},
        )
        with self.assertRaisesRegex(ValueError, "y_scale"):
            tpu.strip_ssd_postprocess(missing_scale)

        bool_nc = build_synthetic_ssd_tflite(
            anchors=anchors,
            score_channels=2,
            postprocess_options={
                "y_scale": 10.0,
                "x_scale": 10.0,
                "h_scale": 5.0,
                "w_scale": 5.0,
                "num_classes": True,
            },
        )
        with self.assertRaisesRegex(ValueError, "num_classes"):
            tpu.strip_ssd_postprocess(bool_nc)

        mismatch_nc = build_synthetic_ssd_tflite(
            anchors=anchors,
            score_channels=91,
            postprocess_options={
                "y_scale": 10.0,
                "x_scale": 10.0,
                "h_scale": 5.0,
                "w_scale": 5.0,
                "num_classes": 80,
            },
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            tpu.strip_ssd_postprocess(mismatch_nc)


class TestFlexBuffersAndBounds(unittest.TestCase):
    def test_parse_flexbuffers_map_scalars_and_errors(self) -> None:
        payload = _build_flexbuffers_map(
            {
                "y_scale": 10.5,
                "num_classes": 90,
                "use_regular_nms": True,
                "label": "coco",
                "empty": None,
            }
        )
        parsed = tpu.parse_flexbuffers_map(payload)
        self.assertAlmostEqual(parsed["y_scale"], 10.5, places=5)
        self.assertEqual(parsed["num_classes"], 90)
        self.assertIs(parsed["use_regular_nms"], True)
        self.assertEqual(parsed["label"], "coco")
        self.assertIsNone(parsed["empty"])

        # Truncated / bad root width / non-Map / out-of-bounds indirect offset -> ValueError
        for bad in (
            b"",
            b"\x01\x02",
            b"\x00\x00\x00\x00\x26\x03",  # invalid parent_width=3
            b"\x00\x00\x00\x00\x06\x04",  # root_type=1 (INT, not MAP)
            b"\xff\x00\x00\x00\x26\x04",  # indirect target < 0
            payload[:-2] + bytes([payload[-2], 8]),  # root width exceeds payload
        ):
            with self.assertRaises(ValueError):
                tpu.parse_flexbuffers_map(bad)

    def test_flatbuf_reader_rejects_corrupt_and_out_of_bounds(self) -> None:
        # Valid TFL3 header with out-of-range root table offset
        bad_root = struct.pack("<I4sQ", 0x10000, b"TFL3", 0)
        with self.assertRaises(ValueError):
            tpu.strip_ssd_postprocess(bad_root)

        # Corrupt vtable offset pointing outside buffer
        corrupt_vt = bytearray(build_synthetic_ssd_tflite(anchors=[(0.5, 0.5, 0.2, 0.2)]))
        root = struct.unpack_from("<I", corrupt_vt, 0)[0]
        struct.pack_into("<i", corrupt_vt, root, 0x7FFFFFF)
        with self.assertRaises(ValueError):
            tpu.strip_ssd_postprocess(bytes(corrupt_vt))

        # Truncated string / bytes / vector claims longer than buffer
        r = tpu._FlatBufReader(struct.pack("<II", 4, 1000))
        with self.assertRaises(ValueError):
            r.read_str(0)
        with self.assertRaises(ValueError):
            r.read_bytes_vec(0)
        with self.assertRaises(ValueError):
            r.read_i32_vec(0)
        with self.assertRaises(ValueError):
            r.read_table_vec(0)

        # Negative tensor index in subgraph inputs must raise ValueError, not index from end
        neg_in = bytearray(build_synthetic_ssd_tflite(anchors=[(0.5, 0.5, 0.2, 0.2)]))
        rr = tpu._FlatBufReader(neg_in)
        sg = rr.read_table_vec(rr.table_field(rr.u32(0), 2))[0][0]
        _, in_vec_off = rr.read_i32_vec(rr.table_field(sg, 1))
        struct.pack_into("<i", neg_in, in_vec_off + 4, -1)
        with self.assertRaises(ValueError):
            tpu.strip_ssd_postprocess(bytes(neg_in))

    def test_flatbuf_reader_reads_multi_element_i64_vec(self) -> None:
        buf = bytearray()
        buf.extend(struct.pack("<I", 4))  # field offset -> vector at offset 4
        buf.extend(struct.pack("<Iqq", 2, -128, 0x0102030405060708))
        r = tpu._FlatBufReader(buf)
        self.assertEqual(r.read_i64_vec(0), [-128, 0x0102030405060708])


class TestSsdDecodeAndNms(unittest.TestCase):
    def test_iou_and_nms_per_class(self) -> None:
        self.assertAlmostEqual(tpu.compute_iou((0.0, 0.0, 1.0, 1.0), (0.0, 0.0, 1.0, 1.0)), 1.0)
        self.assertAlmostEqual(tpu.compute_iou((0.0, 0.0, 0.4, 0.4), (0.5, 0.5, 0.9, 0.9)), 0.0)
        self.assertAlmostEqual(tpu.compute_iou((0.0, 0.0, 0.5, 0.5), (0.25, 0.0, 0.75, 0.5)), 1.0 / 3.0)

        # 3 anchors:
        #   0: bird @ [0.1..0.9, 0.1..0.9] score ~0.85
        #   1: bird overlapping anchor 0 strongly -> suppressed by NMS
        #   2: person overlapping anchor 0 strongly -> DIFFERENT class, must be kept!
        anchors = [
            (0.5, 0.5, 0.8, 0.8),
            (0.51, 0.51, 0.8, 0.8),
            (0.5, 0.5, 0.8, 0.8),
        ]
        meta = {
            "num_anchors": 3,
            "num_classes": 91,
            "has_background_class": True,
            "scales": {"y": 10.0, "x": 10.0, "h": 5.0, "w": 5.0},
            "boxes": {"dtype": "uint8", "scale": 0.1, "zero_point": 128},
            "scores": {"dtype": "uint8", "scale": 1.0 / 256.0, "zero_point": 0},
            "anchors_f32_b64": base64.b64encode(
                b"".join(struct.pack("<4f", *a) for a in anchors)
            ).decode("ascii"),
        }
        boxes_u8 = bytes([128] * (3 * 4))  # ty=tx=th=tw=0 -> exact anchor boxes
        scores_u8 = bytearray(3 * 91)
        # class 16 (index 16 -> cls_id 15 = bird)
        scores_u8[0 * 91 + 16] = 218  # 0.8516
        scores_u8[1 * 91 + 16] = 190  # 0.7422 (suppressed duplicate bird)
        # class 1 (index 1 -> cls_id 0 = person)
        scores_u8[2 * 91 + 1] = 180   # 0.7031 (kept different class)

        labels = {0: "person", 15: "bird"}
        dets = tpu.decode_ssd_detections(
            boxes_u8,
            bytes(scores_u8),
            meta,
            score_threshold=0.5,
            iou_threshold=0.5,
            labels=labels,
        )
        self.assertEqual(len(dets), 2)
        self.assertEqual(dets[0]["class_id"], 15)
        self.assertEqual(dets[0]["label"], "bird")
        self.assertAlmostEqual(dets[0]["score"], 218 / 256.0, places=3)
        self.assertEqual(dets[0]["box"], [0.1, 0.1, 0.9, 0.9])
        self.assertEqual(dets[1]["class_id"], 0)
        self.assertEqual(dets[1]["label"], "person")

    def test_load_label_map_numbered_and_plain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p1 = pathlib.Path(td) / "numbered.txt"
            p1.write_text("0  person\n15  bird\n\n", encoding="utf-8")
            self.assertEqual(tpu.load_label_map(p1), {0: "person", 15: "bird"})

            p2 = pathlib.Path(td) / "plain.txt"
            p2.write_text("background\nmacaw\n", encoding="utf-8")
            self.assertEqual(tpu.load_label_map(p2), {0: "background", 1: "macaw"})


class TestRuntimeHelpersAndCli(unittest.TestCase):
    def test_resolve_system_candidates_prefers_active_slot_and_falls_back(self) -> None:
        bio = tpu._load_bionic_helper()
        fake_vendor = mock.Mock()
        # Active slot _b empty, falls back to _a
        fake_vendor.parse_lp_slot_with_backup.side_effect = [
            {"vendor_b": [(100, 0, 4096)]},
            {"system_a": [(2048, 0, 8192)]},
        ]
        cands = bio.resolve_system_candidates(fake_vendor, pathlib.Path("/dev/sda99"), "_b")
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0][:3], (0, "system_a", [(2048, 0, 8192)]))

        # Both slots invalid -> RuntimeError
        fake_vendor.parse_lp_slot_with_backup.side_effect = ValueError("bad super")
        with self.assertRaises(RuntimeError):
            bio.resolve_system_candidates(fake_vendor, pathlib.Path("/dev/sda99"), "_a")

    def test_build_worker_command_checks_files_and_builds_namespaced_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rt = root / "rt"
            lib = root / "lib"
            (rt / "bionic").mkdir(parents=True)
            (lib / "shim").mkdir(parents=True)

            # Missing files -> clear error
            with self.assertRaises(RuntimeError):
                tpu.build_worker_command(["infer", "m.dgc"], runtime_dir=rt, lib_dir=lib)

            (rt / "bionic" / "linker64").write_bytes(b"ELF")
            (lib / "headless-tpu-worker").write_bytes(b"ELF")
            (lib / "shim" / "libedgetpu_client.google.so").write_bytes(b"ELF")
            (lib / "shim" / "libmetrics_logger.so").write_bytes(b"ELF")

            cmd = tpu.build_worker_command(
                ["serve", "/models/det.dgc", "--power-state", "7"],
                runtime_dir=rt,
                lib_dir=lib,
                vendor_dir=pathlib.Path("/vendor/lib64"),
            )
            self.assertEqual(cmd[:3], ["unshare", "-m", "sh"])
            self.assertEqual(cmd[3], "-c")
            script = cmd[4]
            self.assertIn("mount --bind", script)
            self.assertIn("/vendor/lib64/libedgetpu_client.google.so", script)
            self.assertIn("/vendor/lib64/libmetrics_logger.so", script)
            self.assertIn("LD_LIBRARY_PATH=", script)
            self.assertIn("headless-tpu-worker", script)
            self.assertIn("serve", script)

    def test_cli_status_and_strip_ssd_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            in_tflite = root / "ssd.tflite"
            out_tflite = root / "ssd_tpu.tflite"
            meta_json = root / "ssd_tpu.json"
            in_tflite.write_bytes(build_synthetic_ssd_tflite(anchors=[(0.5, 0.5, 0.3, 0.3)]))

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = tpu.main(["strip-ssd", str(in_tflite), str(out_tflite), "--meta", str(meta_json)])
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["num_anchors"], 1)
            self.assertTrue(out_tflite.is_file())
            self.assertTrue(meta_json.is_file())

            stdout2 = io.StringIO()
            with contextlib.redirect_stdout(stdout2):
                rc2 = tpu.main(["--runtime-dir", str(root / "rt"), "--lib-dir", str(root / "lib"), "status"])
            self.assertEqual(rc2, 0)
            st = json.loads(stdout2.getvalue())
            self.assertFalse(st["runtime_ready"])
            self.assertFalse(st["worker_present"])

    @unittest.skipIf(os.name != "posix", "atomic directory symlink replacement requires POSIX")
    def test_publish_bionic_generation_atomic_swap_and_prunes_old(self) -> None:
        bio = tpu._load_bionic_helper()
        prof = tpu._tpu_profile(bio)
        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            rt.mkdir(mode=0o755)
            os.chmod(rt, 0o755)
            (rt / tpu.RUNTIME_MARKER_FILE).write_text(tpu.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            os.chmod(rt / tpu.RUNTIME_MARKER_FILE, 0o644)
            old_gen = rt / ".bionic.1.1"
            old_gen.mkdir(mode=0o755)
            os.chmod(old_gen, 0o755)
            (old_gen / prof.gen_marker_file).write_text(prof.gen_marker_content, encoding="utf-8")
            os.chmod(old_gen / prof.gen_marker_file, 0o644)
            for _, fname, mode in tpu.BIONIC_FILES:
                f = old_gen / fname
                f.write_bytes(b"OLD")
                os.chmod(f, mode)

            bio._publish_generation_locked(rt, old_gen, profile=prof)
            self.assertTrue((rt / "bionic").is_symlink())
            self.assertTrue(tpu.is_runtime_ready(rt))
            self.assertEqual((rt / "bionic" / "linker64").read_bytes(), b"OLD")

            new_gen = rt / ".bionic.2.2"
            new_gen.mkdir(mode=0o755)
            os.chmod(new_gen, 0o755)
            (new_gen / prof.gen_marker_file).write_text(prof.gen_marker_content, encoding="utf-8")
            os.chmod(new_gen / prof.gen_marker_file, 0o644)
            for _, fname, mode in tpu.BIONIC_FILES:
                f = new_gen / fname
                f.write_bytes(b"NEW")
                os.chmod(f, mode)

            bio._publish_generation_locked(rt, new_gen, profile=prof)
            self.assertTrue((rt / "bionic").is_symlink())
            self.assertEqual((rt / "bionic" / "linker64").read_bytes(), b"NEW")
            self.assertFalse(old_gen.exists())
            self.assertTrue(new_gen.exists())

            # Refuses to overwrite an unrelated symlink (live or dangling) at `bionic`
            live_target = rt / "other_target"
            live_target.mkdir()
            for idx, bad_target in enumerate((str(live_target), "/nonexistent/dangling-target")):
                rt2 = pathlib.Path(td) / f"rt_bad_{idx}"
                rt2.mkdir(mode=0o755)
                os.chmod(rt2, 0o755)
                gen_ok = rt2 / ".bionic.3.3"
                gen_ok.mkdir(mode=0o755)
                os.chmod(gen_ok, 0o755)
                (gen_ok / prof.gen_marker_file).write_text(prof.gen_marker_content, encoding="utf-8")
                os.chmod(gen_ok / prof.gen_marker_file, 0o644)
                for _, fname, mode in tpu.BIONIC_FILES:
                    f = gen_ok / fname
                    f.write_bytes(b"ELF")
                    os.chmod(f, mode)
                os.symlink(bad_target, rt2 / "bionic")
                if idx == 0:
                    self.assertTrue((rt2 / "bionic").exists())
                else:
                    self.assertFalse((rt2 / "bionic").exists())
                with self.assertRaisesRegex(RuntimeError, "refusing to overwrite unowned runtime entry"):
                    bio._publish_generation_locked(rt2, gen_ok, profile=prof)
                self.assertEqual(os.readlink(rt2 / "bionic"), bad_target)

    def test_setup_runtime_preserves_stage_dir_and_reports_error_when_umount_fails(self) -> None:
        bio = tpu._load_bionic_helper()
        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            fake_vendor = mock.Mock()
            fake_vendor.find_unique_part_block_device.return_value = pathlib.Path("/dev/sda99")
            fake_vendor.read_slot_suffix.return_value = "_b"
            fake_vendor.parse_lp_slot_with_backup.return_value = {"system_b": [(100, 0, 4096)]}
            fake_vendor.build_dm_table.return_value = "0 4096 linear /dev/sda99 100\n"
            fake_vendor.verify_readonly_dm.return_value = True
            fake_vendor.get_mount_entry.return_value = ("/dev/mapper/headless-tpu-sys", "/mnt", "ext4", "ro")

            dm_calls: list[list[str]] = []

            def fake_run(cmd: list[str], **_kwargs: object) -> mock.Mock:
                dm_calls.append(cmd)
                if cmd[0] == "dmsetup" and cmd[1] == "create":
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if cmd[0] == "umount":
                    return mock.Mock(returncode=32, stdout="", stderr="target is busy")
                return mock.Mock(returncode=0, stdout="", stderr="")

            stderr_buf = io.StringIO()
            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=fake_vendor),
                mock.patch.object(bio, "_mount_ro"),
                mock.patch.object(bio, "get_exact_mountinfo_entries", return_value=[{"mount_id": 42}]),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "is_mountpoint_active", return_value=True),
                mock.patch.object(bio.subprocess, "run", side_effect=fake_run),
                contextlib.redirect_stderr(stderr_buf),
            ):
                with self.assertRaisesRegex(RuntimeError, "missing com.android.runtime.apex"):
                    tpu.setup_runtime(rt, force=True)
            self.assertIn("stage cleanup errors", stderr_buf.getvalue())

            # dmsetup remove must NOT be invoked while sys_mnt is still mounted
            self.assertFalse(any(c[:2] == ["dmsetup", "remove"] for c in dm_calls))
            # Stage directory must still exist (never rmtree'd over an active mount!)
            stage_dirs = [p for p in rt.iterdir() if p.name.startswith(".stage-")]
            self.assertEqual(len(stage_dirs), 1)
            self.assertTrue((stage_dirs[0] / "sys").is_dir())
            self.assertTrue((stage_dirs[0] / bio.STAGE_META_FILE).is_file())
            self.assertFalse(tpu.is_runtime_ready(rt))

    def test_setup_runtime_falls_back_when_active_system_slot_fails_mount(self) -> None:
        bio = tpu._load_bionic_helper()
        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            h = make_bionic_slot_fallback_harness(bionic_files=tpu.BIONIC_FILES)
            stderr = io.StringIO()
            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=h["fake_vendor"]),
                mock.patch.object(bio, "_mount_ro", side_effect=h["fake_mount"]),
                mock.patch.object(bio, "get_exact_mountinfo_entries", return_value=[{"mount_id": 42}]),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio.subprocess, "run", side_effect=h["fake_run"]),
                contextlib.redirect_stderr(stderr),
            ):
                bionic_link = tpu.setup_runtime(rt, force=True)

            self.assertTrue(tpu.is_runtime_ready(rt))
            self.assertTrue(bionic_link.is_symlink())
            self.assertEqual(h["tables"], ["0 2000 linear 259:10 4096\n", "0 1000 linear 259:10 2048\n"])
            dm_ops = [c[:2] for c in h["cmds"] if c[0] == "dmsetup"]
            self.assertEqual(
                dm_ops,
                [["dmsetup", "create"], ["dmsetup", "remove"], ["dmsetup", "create"], ["dmsetup", "remove"]],
            )
            self.assertIn("trying next system candidate", stderr.getvalue())
            self.assertIn("falling back to metadata slot 0 (system_a)", stderr.getvalue())

            # If removing the failed DM fails, setup_runtime must fail closed without creating a second DM.
            rt2 = pathlib.Path(td) / "rt2"
            h["reset_slots"]()
            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=h["fake_vendor"]),
                mock.patch.object(bio, "_mount_ro", side_effect=RuntimeError("bad geometry")),
                mock.patch.object(bio, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio.subprocess, "run", side_effect=h["fail_rm_run"]),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed to remove DM"):
                    tpu.setup_runtime(rt2, force=True)
            self.assertEqual(sum(1 for c in h["fail_cmds"] if c[:2] == ["dmsetup", "create"]), 1)

    def test_teardown_and_setup_ownership_guards_preserve_unrelated_files_and_lock_inode(self) -> None:
        bio = tpu._load_bionic_helper()
        prof = tpu._tpu_profile(bio)
        with tempfile.TemporaryDirectory() as td:
            # 1. Unrelated directory with lookalike names (`.stage-notes`, `.bionic.foo`, `.bionic.1.2` with
            #    extra file, unowned `cache`, unowned `bionic`): teardown must touch NOTHING and not create `.lock`.
            unrelated = pathlib.Path(td) / "unrelated"
            unrelated.mkdir(mode=0o755)
            os.chmod(unrelated, 0o755)
            (unrelated / "keep.txt").write_text("precious", encoding="utf-8")
            (unrelated / ".stage-notes").write_text("my notes", encoding="utf-8")
            (unrelated / ".stage-unrelated").mkdir()
            (unrelated / ".stage-unrelated" / "work.txt").write_text("keep", encoding="utf-8")
            (unrelated / ".bionic.1.2").mkdir()
            (unrelated / ".bionic.1.2" / "user.txt").write_text("not-bionic", encoding="utf-8")
            (unrelated / "cache").mkdir()
            (unrelated / "cache" / "app.dat").write_text("app", encoding="utf-8")
            (unrelated / "bionic").mkdir()
            (unrelated / "bionic" / "user_file.txt").write_text("not-tpu", encoding="utf-8")

            with mock.patch.object(tpu, "_require_root"):
                tpu.teardown_runtime(unrelated)
            self.assertEqual((unrelated / "keep.txt").read_text(encoding="utf-8"), "precious")
            self.assertEqual((unrelated / ".stage-notes").read_text(encoding="utf-8"), "my notes")
            self.assertEqual((unrelated / ".stage-unrelated" / "work.txt").read_text(encoding="utf-8"), "keep")
            self.assertEqual((unrelated / ".bionic.1.2" / "user.txt").read_text(encoding="utf-8"), "not-bionic")
            self.assertEqual((unrelated / "cache" / "app.dat").read_text(encoding="utf-8"), "app")
            self.assertEqual((unrelated / "bionic" / "user_file.txt").read_text(encoding="utf-8"), "not-tpu")
            self.assertFalse((unrelated / ".lock").exists())

            # setup_runtime must refuse to claim a non-empty directory with an unowned `cache/`
            with mock.patch.object(tpu, "_require_root"):
                with self.assertRaisesRegex(RuntimeError, "refusing to claim"):
                    tpu.setup_runtime(unrelated)
            self.assertFalse((unrelated / ".lock").exists())
            self.assertFalse((unrelated / tpu.RUNTIME_MARKER_FILE).exists())
            self.assertEqual((unrelated / "cache" / "app.dat").read_text(encoding="utf-8"), "app")

            # 2. Owned runtime directory with mixed unrelated files: removes ONLY verified owned artifacts
            #    and preserves unrelated files, unowned `.bionic.*`, and `.lock` inode.
            rt = pathlib.Path(td) / "rt"
            rt.mkdir(mode=0o755)
            os.chmod(rt, 0o755)
            lock_file = rt / ".lock"
            lock_file.write_bytes(b"")
            os.chmod(lock_file, 0o644)
            lock_ino_before = lock_file.stat().st_ino
            (rt / tpu.RUNTIME_MARKER_FILE).write_text(tpu.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            gen = rt / ".bionic.42.999"
            gen.mkdir(mode=0o755)
            os.chmod(gen, 0o755)
            (gen / prof.gen_marker_file).write_text(prof.gen_marker_content, encoding="utf-8")
            for _, fname, mode in tpu.BIONIC_FILES:
                f = gen / fname
                f.write_bytes(b"ELF")
                os.chmod(f, mode)
            foreign_bionic = rt / ".bionic.99.100"
            foreign_bionic.mkdir()
            (foreign_bionic / "extra_user_file").write_text("do-not-delete", encoding="utf-8")
            if os.name == "posix":
                os.symlink(gen.name, rt / "bionic")
            else:
                (rt / "bionic").mkdir()
                for _, fname, _ in tpu.BIONIC_FILES:
                    (rt / "bionic" / fname).write_bytes(b"ELF")
            (rt / "cache").mkdir()
            (rt / "cache" / tpu.CACHE_MARKER_FILE).write_text(tpu.CACHE_MARKER_CONTENT, encoding="utf-8")
            (rt / "cache" / "model.dgc").write_bytes(b"DGC")
            (rt / "unrelated_note.txt").write_text("keep", encoding="utf-8")
            (rt / "other_dir").mkdir()
            (rt / "other_dir" / "item").write_text("safe", encoding="utf-8")

            with mock.patch.object(tpu, "_require_root"):
                tpu.teardown_runtime(rt)
            self.assertFalse((rt / "bionic").exists() or (rt / "bionic").is_symlink())
            self.assertFalse(gen.exists())
            self.assertFalse((rt / "cache").exists())
            self.assertFalse((rt / tpu.RUNTIME_MARKER_FILE).exists())
            self.assertEqual((foreign_bionic / "extra_user_file").read_text(encoding="utf-8"), "do-not-delete")
            self.assertEqual((rt / "unrelated_note.txt").read_text(encoding="utf-8"), "keep")
            self.assertEqual((rt / "other_dir" / "item").read_text(encoding="utf-8"), "safe")
            self.assertTrue(lock_file.exists())
            self.assertEqual(lock_file.stat().st_ino, lock_ino_before)

    def test_is_mountpoint_active_handles_relative_escaped_paths_and_unreadable_mounts(self) -> None:
        bio = tpu._load_bionic_helper()
        prof = tpu._tpu_profile(bio)
        with tempfile.TemporaryDirectory() as td:
            spaced_dir = pathlib.Path(td) / "my tpu dir" / ".stage-abc"
            sys_mnt = spaced_dir / "sys"
            sys_mnt.mkdir(parents=True)
            abs_sys = os.path.realpath(str(sys_mnt))
            escaped_sys = abs_sys.replace("\\", "\\134").replace(" ", "\\040")

            proc_mounts = pathlib.Path(td) / "proc_mounts"
            proc_mounts.write_text(
                f"/dev/mapper/headless-tpu-sys-1 {escaped_sys} ext4 ro,relatime 0 0\n",
                encoding="utf-8",
            )

            # Exact match via escaped space path, AND relative path match, AND parent-dir check
            self.assertTrue(bio.is_mountpoint_active(sys_mnt, proc_mounts=proc_mounts))
            self.assertTrue(bio.is_mountpoint_active(spaced_dir, proc_mounts=proc_mounts))
            old_cwd = os.getcwd()
            try:
                os.chdir(td)
                rel_sys = pathlib.Path("my tpu dir") / ".stage-abc" / "sys"
                self.assertTrue(bio.is_mountpoint_active(rel_sys, proc_mounts=proc_mounts))
            finally:
                os.chdir(old_cwd)

            # Unreadable /proc/mounts must raise OSError, and _cleanup_stage_dir must fail closed & preserve stage
            missing_mounts = pathlib.Path(td) / "no_such_proc_mounts"
            with self.assertRaises(OSError):
                bio.is_mountpoint_active(sys_mnt, proc_mounts=missing_mounts)

            (spaced_dir / tpu.STAGE_MARKER_FILE).write_text(tpu.STAGE_MARKER_CONTENT, encoding="utf-8")
            with mock.patch.object(bio, "is_mountpoint_active", side_effect=OSError("procfs unavailable")):
                errs = bio._cleanup_stage_dir(spaced_dir, profile=prof)
            self.assertTrue(any("cannot verify mount state" in e for e in errs))
            self.assertTrue(spaced_dir.is_dir())

    def test_cleanup_stage_skips_dm_remove_on_apex_failure_or_other_stage_mount(self) -> None:
        bio = tpu._load_bionic_helper()
        prof = tpu._tpu_profile(bio)
        with tempfile.TemporaryDirectory() as td:
            # Case 1: apex unmount fails while sys unmounts -> dmsetup remove MUST NOT run
            st1 = pathlib.Path(td) / ".stage-1"
            (st1 / "apex").mkdir(parents=True)
            (st1 / "sys").mkdir(parents=True)
            (st1 / tpu.STAGE_MARKER_FILE).write_text(tpu.STAGE_MARKER_CONTENT, encoding="utf-8")
            (st1 / bio.STAGE_META_FILE).write_text(
                json.dumps({"dm_name": "headless-tpu-sys-101"}), encoding="utf-8"
            )

            calls1: list[list[str]] = []

            def run1(cmd: list[str], **_kw: object) -> mock.Mock:
                calls1.append(cmd)
                if cmd[0] == "umount" and cmd[1].endswith("apex"):
                    return mock.Mock(returncode=32, stdout="", stderr="busy")
                return mock.Mock(returncode=0, stdout="", stderr="")

            def active1(p: pathlib.Path, **_kw: object) -> bool:
                return p.name == "apex"

            with (
                mock.patch.object(bio.subprocess, "run", side_effect=run1),
                mock.patch.object(bio, "is_mountpoint_active", side_effect=active1),
                mock.patch.object(bio, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
            ):
                errs1 = bio._cleanup_stage_dir(
                    st1,
                    known_dm_name="headless-tpu-sys-101",
                    assume_mounted_apex=True,
                    assume_mounted_sys=True,
                    profile=prof,
                )
            self.assertFalse(any(c[:2] == ["dmsetup", "remove"] for c in calls1))
            self.assertTrue(any("skipping dmsetup remove" in e for e in errs1))
            self.assertTrue(st1.is_dir())

            # Case 2: apex and sys are unmounted, but another mount exists elsewhere under stage_dir
            st2 = pathlib.Path(td) / ".stage-2"
            (st2 / "apex").mkdir(parents=True)
            (st2 / "sys").mkdir(parents=True)
            (st2 / "extra").mkdir(parents=True)
            (st2 / tpu.STAGE_MARKER_FILE).write_text(tpu.STAGE_MARKER_CONTENT, encoding="utf-8")
            (st2 / bio.STAGE_META_FILE).write_text(
                json.dumps({"dm_name": "headless-tpu-sys-202"}), encoding="utf-8"
            )

            calls2: list[list[str]] = []

            def run2(cmd: list[str], **_kw: object) -> mock.Mock:
                calls2.append(cmd)
                return mock.Mock(returncode=0, stdout="", stderr="")

            def active2(p: pathlib.Path, **_kw: object) -> bool:
                return os.path.abspath(str(p)) == os.path.abspath(str(st2))

            with (
                mock.patch.object(bio.subprocess, "run", side_effect=run2),
                mock.patch.object(bio, "is_mountpoint_active", side_effect=active2),
            ):
                errs2 = bio._cleanup_stage_dir(st2, known_dm_name="headless-tpu-sys-202", profile=prof)
            self.assertFalse(any(c[:2] == ["dmsetup", "remove"] for c in calls2))
            self.assertTrue(any("skipping dmsetup remove" in e for e in errs2))
            self.assertTrue(st2.is_dir())

    def test_setup_cleanup_failure_skips_publish_and_teardown_recovers_mounts_and_dm(self) -> None:
        import zipfile as _zf

        bio = tpu._load_bionic_helper()
        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            fake_vendor = mock.Mock()
            fake_vendor.find_unique_part_block_device.return_value = pathlib.Path("/dev/sda99")
            fake_vendor.read_slot_suffix.return_value = "_b"
            fake_vendor.parse_lp_slot_with_backup.return_value = {"system_b": [(100, 0, 4096)]}
            fake_vendor.build_dm_table.return_value = "0 4096 linear /dev/sda99 100\n"
            fake_vendor.verify_readonly_dm.return_value = True

            # Track active mock mounts and DM mappings
            active_mounts: set[str] = set()
            active_dms: set[str] = set()
            umount_should_fail = True

            def fake_mount(src: pathlib.Path, target: pathlib.Path, *, loop: bool = False, **_kw: object) -> None:
                active_mounts.add(os.path.abspath(str(target)))
                if not loop:
                    apex_path = target / "system" / "apex" / "com.android.runtime.apex"
                    apex_path.parent.mkdir(parents=True, exist_ok=True)
                    with _zf.ZipFile(apex_path, "w") as zf:
                        zf.writestr("apex_payload.img", b"IMG")
                else:
                    for rel_src, _, _ in tpu.BIONIC_FILES:
                        f = target / rel_src
                        f.parent.mkdir(parents=True, exist_ok=True)
                        f.write_bytes(b"ELF")

            def fake_is_mounted(target: pathlib.Path, **_kw: object) -> bool:
                t = os.path.abspath(str(target))
                return any(m == t or m.startswith(t + os.sep) for m in active_mounts)

            def fake_run(cmd: list[str], **_kwargs: object) -> mock.Mock:
                if cmd[:2] == ["dmsetup", "create"]:
                    active_dms.add(cmd[3])
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if cmd[:2] == ["dmsetup", "info"]:
                    return mock.Mock(returncode=0 if cmd[2] in active_dms else 1, stdout="", stderr="")
                if cmd[:2] == ["dmsetup", "remove"]:
                    if cmd[2] in active_dms:
                        active_dms.remove(cmd[2])
                        return mock.Mock(returncode=0, stdout="", stderr="")
                    return mock.Mock(returncode=1, stdout="", stderr="not found")
                if cmd[0] == "umount":
                    if umount_should_fail:
                        return mock.Mock(returncode=32, stdout="", stderr="target is busy")
                    active_mounts.discard(os.path.abspath(cmd[1]))
                    return mock.Mock(returncode=0, stdout="", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=fake_vendor),
                mock.patch.object(bio, "_mount_ro", side_effect=fake_mount),
                mock.patch.object(bio, "get_exact_mountinfo_entries", return_value=[{"mount_id": 42}]),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "is_mountpoint_active", side_effect=fake_is_mounted),
                mock.patch.object(bio.subprocess, "run", side_effect=fake_run),
            ):
                # 1. Extraction succeeds, but umount fails -> must NOT publish bionic!
                with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                    tpu.setup_runtime(rt, force=True)

                self.assertFalse(tpu.is_runtime_ready(rt))
                self.assertFalse((rt / "bionic").exists() or (rt / "bionic").is_symlink())
                self.assertEqual([p for p in rt.iterdir() if p.name.startswith(".bionic.")], [])
                self.assertEqual(len(active_dms), 1)
                self.assertEqual(len(active_mounts), 2)

                # 2. Teardown while still busy must fail and preserve stage dir + DM
                with self.assertRaisesRegex(RuntimeError, "teardown encountered errors"):
                    tpu.teardown_runtime(rt)
                self.assertEqual(len([p for p in rt.iterdir() if p.name.startswith(".stage-")]), 1)
                self.assertEqual(len(active_dms), 1)

                # 3. Once mounts can unmount, teardown unmounts, removes DM, and deletes stage dir
                umount_should_fail = False
                tpu.teardown_runtime(rt)
                self.assertEqual(active_mounts, set())
                self.assertEqual(active_dms, set())
                self.assertEqual([p for p in rt.iterdir() if p.name.startswith(".stage-")], [])

    @unittest.skipIf(os.name != "posix", "POSIX O_NOFOLLOW and permission checks require POSIX")
    def test_tpu_runtime_hardening_rejects_symlink_lock_and_writable_bionic(self) -> None:
        """Regression test for BUG266: tpu-ctl delegates to hardened headless_bionic runtime."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o755)
            os.chmod(rt, 0o755)
            victim = root / "victim"
            victim.write_text("do-not-touch", encoding="utf-8")
            os.symlink(str(victim), rt / ".lock")
            with mock.patch.object(tpu, "_require_root"):
                with self.assertRaises(OSError):
                    tpu.setup_runtime(rt)
            self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch")

            # World-writable linker64 fails runtime readiness (BUG266)
            bio = tpu._load_bionic_helper()
            prof = tpu._tpu_profile(bio)
            rt2 = root / "rt2"
            rt2.mkdir(mode=0o755)
            os.chmod(rt2, 0o755)
            (rt2 / tpu.RUNTIME_MARKER_FILE).write_text(tpu.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            os.chmod(rt2 / tpu.RUNTIME_MARKER_FILE, 0o644)
            gen = rt2 / ".bionic.1.2"
            gen.mkdir(mode=0o755)
            os.chmod(gen, 0o755)
            (gen / prof.gen_marker_file).write_text(prof.gen_marker_content, encoding="utf-8")
            os.chmod(gen / prof.gen_marker_file, 0o644)
            for _, fname, mode in tpu.BIONIC_FILES:
                f = gen / fname
                f.write_bytes(b"ELF")
                os.chmod(f, mode)
            os.symlink(gen.name, rt2 / "bionic")
            self.assertTrue(tpu.is_runtime_ready(rt2))
            os.chmod(gen / "linker64", 0o777)
            self.assertFalse(tpu.is_runtime_ready(rt2))

    def test_pre_upgrade_unmarked_bionic_generation_teardown_and_setup_succeed(self) -> None:
        bio = tpu._load_bionic_helper()

        def _seed_pre_upgrade_rt(rt: pathlib.Path, *, include_root_marker: bool = True) -> pathlib.Path:
            rt.mkdir(mode=0o755)
            os.chmod(rt, 0o755)
            if include_root_marker:
                marker = rt / tpu.RUNTIME_MARKER_FILE
                marker.write_text(tpu.RUNTIME_MARKER_CONTENT, encoding="utf-8")
                os.chmod(marker, 0o644)
            legacy_gen = rt / ".bionic.1234.56789"
            legacy_gen.mkdir(mode=0o755)
            os.chmod(legacy_gen, 0o755)
            for _, fname, mode in tpu.BIONIC_FILES:
                f = legacy_gen / fname
                f.write_bytes(b"LEGACY_ELF")
                os.chmod(f, mode)
            os.symlink(legacy_gen.name, rt / "bionic")
            return legacy_gen

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Pre-upgrade /run/headless-tpu -> recognized as ready, teardown removes cleanly, setup recreates marked gen!
            rt1 = root / "rt_teardown_then_setup"
            legacy1 = _seed_pre_upgrade_rt(rt1, include_root_marker=True)
            self.assertTrue(tpu.is_runtime_ready(rt1))
            with mock.patch.object(tpu, "_require_root"):
                tpu.teardown_runtime(rt1)
            self.assertFalse(legacy1.exists())
            self.assertFalse((rt1 / "bionic").exists() or (rt1 / "bionic").is_symlink())
            self.assertFalse((rt1 / tpu.RUNTIME_MARKER_FILE).exists())

            h1 = make_bionic_slot_fallback_harness(bionic_files=tpu.BIONIC_FILES)
            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=h1["fake_vendor"]),
                mock.patch.object(bio, "_mount_ro", side_effect=h1["fake_mount"]),
                mock.patch.object(bio, "get_exact_mountinfo_entries", return_value=[{"mount_id": 42}]),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio.subprocess, "run", side_effect=h1["fake_run"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                bionic_link1 = tpu.setup_runtime(rt1, force=False)
            self.assertTrue(bionic_link1.is_symlink())
            self.assertTrue(tpu.is_runtime_ready(rt1))
            self.assertTrue((rt1 / os.readlink(bionic_link1) / tpu.GEN_MARKER_FILE).is_file())

            # 2. Pre-upgrade /run/headless-tpu -> force setup upgrades seamlessly and prunes legacy unmarked gen!
            rt2 = root / "rt_direct_setup"
            legacy2 = _seed_pre_upgrade_rt(rt2, include_root_marker=True)
            self.assertTrue(tpu.is_runtime_ready(rt2))
            h2 = make_bionic_slot_fallback_harness(bionic_files=tpu.BIONIC_FILES)
            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "verify_trusted_path", side_effect=lambda p, **_kw: p),
                mock.patch.object(bio, "_load_vendor_lp_module", return_value=h2["fake_vendor"]),
                mock.patch.object(bio, "_mount_ro", side_effect=h2["fake_mount"]),
                mock.patch.object(bio, "get_exact_mountinfo_entries", return_value=[{"mount_id": 42}]),
                mock.patch.object(bio, "verify_stage_sys_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "verify_stage_apex_mount", return_value=(True, "ok")),
                mock.patch.object(bio, "is_mountpoint_active", return_value=False),
                mock.patch.object(bio.subprocess, "run", side_effect=h2["fake_run"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                bionic_link2 = tpu.setup_runtime(rt2, force=True)
            self.assertTrue(bionic_link2.is_symlink())
            self.assertTrue(tpu.is_runtime_ready(rt2))
            self.assertFalse(legacy2.exists())
            self.assertTrue((rt2 / os.readlink(bionic_link2) / tpu.GEN_MARKER_FILE).is_file())

            # 3. Unowned dir WITHOUT .headless-tpu-runtime must STILL fail closed on both teardown and setup!
            rt3 = root / "rt_unowned"
            legacy3 = _seed_pre_upgrade_rt(rt3, include_root_marker=False)
            with mock.patch.object(tpu, "_require_root"):
                tpu.teardown_runtime(rt3)
                self.assertTrue(legacy3.is_dir())
                self.assertTrue((rt3 / "bionic").is_symlink())
                with self.assertRaisesRegex(RuntimeError, "refusing to claim"):
                    tpu.setup_runtime(rt3)
            self.assertTrue(legacy3.is_dir())

            # 4. Owned dir with .bionic.<digits>.<digits> containing an unrelated file must STILL preserve it!
            rt4 = root / "rt_owned_foreign"
            legacy4 = _seed_pre_upgrade_rt(rt4, include_root_marker=True)
            foreign = rt4 / ".bionic.9999.1111"
            foreign.mkdir(mode=0o755)
            os.chmod(foreign, 0o755)
            (foreign / "user_notes.txt").write_text("keep", encoding="utf-8")
            with mock.patch.object(tpu, "_require_root"):
                tpu.teardown_runtime(rt4)
            self.assertFalse(legacy4.exists())
            self.assertEqual((foreign / "user_notes.txt").read_text(encoding="utf-8"), "keep")

    def test_select_ssd_output_tensors_disambiguates_4_class_by_name(self) -> None:
        """Regression test for BUG177: 4-class SSD models have identical boxes & scores sizes."""
        meta = {
            "num_anchors": 2,
            "num_classes": 4,
            "boxes": {"name": "box_encodings", "dtype": "uint8"},
            "scores": {"name": "class_predictions", "dtype": "uint8"},
        }
        # Worker returns [scores, boxes] in reversed order, both 2 * 4 = 8 bytes
        outs = [
            {"name": "class_predictions", "dtype": "uint8", "bytes": 8},
            {"name": "box_encodings", "dtype": "uint8", "bytes": 8},
        ]
        raws = [b"SCORES_8", b"BOXES__8"]
        box_raw, score_raw = tpu._select_ssd_output_tensors(outs, raws, meta)
        self.assertEqual(box_raw, b"BOXES__8")
        self.assertEqual(score_raw, b"SCORES_8")

    def test_inspect_tflite_model_and_cli(self) -> None:
        ssd_raw = build_synthetic_ssd_tflite(
            anchors=[(0.5, 0.5, 0.2, 0.2), (0.2, 0.8, 0.1, 0.1)],
            include_postprocess=True,
        )
        ssd_info = tpu.inspect_tflite_model(ssd_raw)
        self.assertEqual(ssd_info["format"], "headless-tpu-tflite-v1")
        self.assertTrue(ssd_info["has_ssd_postprocess"])
        self.assertFalse(ssd_info["has_edgetpu_custom_op"])
        self.assertIn(tpu.POSTPROCESS_CUSTOM_CODE, ssd_info["custom_ops"])
        self.assertEqual(len(ssd_info["inputs"]), 1)
        self.assertEqual(ssd_info["inputs"][0]["shape"], [1, 320, 320, 3])
        self.assertEqual(ssd_info["inputs"][0]["dtype"], "uint8")

        non_ssd = build_synthetic_ssd_tflite(
            anchors=[(0.5, 0.5, 0.2, 0.2)],
            include_postprocess=False,
        )
        non_ssd_info = tpu.inspect_tflite_model(non_ssd)
        self.assertFalse(non_ssd_info["has_ssd_postprocess"])
        self.assertFalse(non_ssd_info["has_edgetpu_custom_op"])
        self.assertEqual(non_ssd_info["custom_ops"], [])

        # Build a clean edgetpu-custom-op FlatBuffer by swapping the string length prefix too.
        old_s = tpu.POSTPROCESS_CUSTOM_CODE.encode("ascii")
        new_s = tpu.EDGETPU_CUSTOM_CODE.encode("ascii")
        pos = ssd_raw.index(struct.pack("<I", len(old_s)) + old_s)
        edgetpu_buf = bytearray(ssd_raw)
        struct.pack_into("<I", edgetpu_buf, pos, len(new_s))
        edgetpu_buf[pos + 4 : pos + 4 + len(new_s) + 1] = new_s + b"\x00"
        etpu_info = tpu.inspect_tflite_model(bytes(edgetpu_buf))
        self.assertFalse(etpu_info["has_ssd_postprocess"])
        self.assertTrue(etpu_info["has_edgetpu_custom_op"])

        with self.assertRaises(ValueError):
            tpu.inspect_tflite_model(b"NOT_A_TFLITE")

        # Verify `tpu-ctl inspect <in.tflite> --meta <out.json>` CLI
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            in_p = td_path / "model.tflite"
            meta_p = td_path / "inspect.json"
            in_p.write_bytes(non_ssd)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tpu.main(["inspect", str(in_p), "--meta", str(meta_p)])
            self.assertEqual(rc, 0)
            out_json = json.loads(buf.getvalue())
            self.assertEqual(out_json["status"], "ok")
            self.assertFalse(out_json["has_ssd_postprocess"])
            self.assertTrue(meta_p.is_file())
            self.assertEqual(json.loads(meta_p.read_text(encoding="utf-8"))["format"], "headless-tpu-tflite-v1")


class TestBuenosAndMultiSocDiscovery(unittest.TestCase):
    def test_discover_tpu_device_buenos_abrolhos_and_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Tensor G5 (rango) via /sys/class/edgetpu/edgetpu-soc/device -> *.buenos
            t1 = create_fake_buenos_tree(root / "t1", firmware_version="buenos-1.2.3")
            d1 = tpu.discover_tpu_device(sysfs_root=t1["sysfs"], dev_root=t1["dev"])
            self.assertEqual(d1["backend"], "buenos")
            self.assertEqual(d1["driver"], "buenos")
            self.assertTrue(d1["device_present"])
            self.assertEqual(d1["devnode"], t1["dev"] / "edgetpu-soc")
            self.assertEqual(d1["class_path"], t1["cls"])
            if os.name == "posix":
                self.assertEqual(d1["sysfs_path"], t1["plat"].resolve())

            # 2. Tensor G5 via platform fallback /sys/devices/platform/*.buenos + /dev/buenos
            sys2 = root / "sys2"
            dev2 = root / "dev2"
            plat2 = sys2 / "devices" / "platform" / "38000000.buenos"
            plat2.mkdir(parents=True)
            dev2.mkdir(parents=True)
            (dev2 / "buenos").write_text("", encoding="utf-8")
            d2 = tpu.discover_tpu_device(sysfs_root=sys2, dev_root=dev2)
            self.assertEqual(d2["backend"], "buenos")
            self.assertEqual(d2["driver"], "buenos")
            self.assertTrue(d2["device_present"])
            self.assertEqual(d2["devnode"], dev2 / "buenos")
            self.assertEqual(d2["sysfs_path"], plat2)

            # 3. GS101 Abrolhos backward compatibility
            sys3 = root / "sys3"
            dev3 = root / "dev3"
            plat3 = sys3 / "devices" / "platform" / "1ce00000.abrolhos"
            plat3.mkdir(parents=True)
            dev3.mkdir(parents=True)
            (dev3 / "abrolhos").write_text("", encoding="utf-8")
            d3 = tpu.discover_tpu_device(sysfs_root=sys3, dev_root=dev3)
            self.assertEqual(d3["backend"], "abrolhos")
            self.assertEqual(d3["driver"], "abrolhos")
            self.assertTrue(d3["device_present"])
            self.assertEqual(d3["devnode"], dev3 / "abrolhos")
            self.assertEqual(d3["sysfs_path"], plat3)

            # 4. No TPU hardware -> backend == "none"
            sys4 = root / "sys4"
            dev4 = root / "dev4"
            sys4.mkdir()
            dev4.mkdir()
            d4 = tpu.discover_tpu_device(sysfs_root=sys4, dev_root=dev4)
            self.assertEqual(d4["backend"], "none")
            self.assertIsNone(d4["driver"])
            self.assertIsNone(d4["devnode"])
            self.assertIsNone(d4["sysfs_path"])
            self.assertFalse(d4["device_present"])

    def test_detect_device_identity_sources_and_abrolhos_only_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            missing = root / "nonexistent"

            # Fallback to gs101/raven ONLY when Abrolhos is present
            id_abr = tpu.detect_device_identity(
                backend="abrolhos",
                device_conf_path=missing,
                bootconfig_path=missing,
                vendor_prop_path=missing,
            )
            self.assertEqual(id_abr, {"platform": "gs101", "device": "raven", "soc": "gs101"})

            id_bue_empty = tpu.detect_device_identity(
                backend="buenos",
                device_conf_path=missing,
                bootconfig_path=missing,
                vendor_prop_path=missing,
            )
            self.assertEqual(id_bue_empty, {"platform": None, "device": None, "soc": None})

            # From /etc/headless-phone/device.conf
            dconf = root / "device.conf"
            dconf.write_text('DEVICE_CODENAME="rango"\nDEVICE_SOC="lga"\n', encoding="utf-8")
            id_dc = tpu.detect_device_identity(
                backend="buenos",
                device_conf_path=dconf,
                bootconfig_path=missing,
                vendor_prop_path=missing,
            )
            self.assertEqual(id_dc, {"platform": "lga", "device": "rango", "soc": "lga"})

            # From /proc/bootconfig
            bc = root / "bootconfig"
            bc.write_text(
                'androidboot.hardware = "rango"\nandroidboot.hardware.platform = "lga"\n',
                encoding="utf-8",
            )
            id_bc = tpu.detect_device_identity(
                backend="buenos",
                device_conf_path=missing,
                bootconfig_path=bc,
                vendor_prop_path=missing,
            )
            self.assertEqual(id_bc, {"platform": "lga", "device": "rango", "soc": "lga"})

            # From /vendor/build.prop
            vp = root / "build.prop"
            vp.write_text("ro.board.platform=lga\nro.product.vendor.device=rango\n", encoding="utf-8")
            id_vp = tpu.detect_device_identity(
                backend="buenos",
                device_conf_path=missing,
                bootconfig_path=missing,
                vendor_prop_path=vp,
            )
            self.assertEqual(id_vp, {"platform": "lga", "device": "rango", "soc": "lga"})

    def test_buenos_status_info_json_human_and_worker_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            tree = create_fake_buenos_tree(
                root,
                firmware_version="buenos-2026.06",
                extra_plat_attrs={"device_utilization": "17", "tpu_active_cycle_count": "987654"},
                vendor_libs=tpu.VENDOR_TPU_RUNTIME_LIBS,
                worker_bin_name="headless-tpu-worker",
                shim_files=("libedgetpu_client.google.so",),
                thermal_temp_mc=41500,
                firmware_relpath="google/edgetpu-buenos.fw",
                create_runtime_linker=True,
            )
            sysfs, dev, vendor_lib, vendor_fw = tree["sysfs"], tree["dev"], tree["vendor_lib"], tree["vendor_fw"]
            lib_dir, rt_dir, dconf = tree["lib_dir"], tree["rt_dir"], tree["dconf"]

            st = tpu.read_tpu_status(
                runtime_dir=rt_dir,
                lib_dir=lib_dir,
                sysfs_root=sysfs,
                dev_root=dev,
                vendor_dir=vendor_lib,
                firmware_root=vendor_fw,
                device_conf_path=dconf,
                bootconfig_path=root / "no_bc",
                vendor_prop_path=root / "no_vp",
            )
            self.assertEqual(st["backend"], "buenos")
            self.assertEqual(st["driver"], "buenos")
            self.assertTrue(st["device_present"])
            self.assertEqual(st["devnode"], str(dev / "edgetpu-soc"))
            self.assertEqual(st["platform"], "lga")
            self.assertEqual(st["device_codename"], "rango")
            self.assertEqual(st["soc"], "lga")
            self.assertEqual(st["firmware_path"], str(vendor_fw / "google" / "edgetpu-buenos.fw"))
            self.assertEqual(st["firmware_version"], "buenos-2026.06")
            self.assertEqual(st["default_chip_type"], tpu.DEFAULT_CHIP_TYPE_BUENOS)
            self.assertEqual(st["tpu_utilization"], 40)
            self.assertEqual(st["watchdog_timeout_count"], "0")
            self.assertEqual(st["thermal_zone"]["type"], "TPU")
            self.assertEqual(st["thermal_zone"]["temp_c"], 41.5)
            self.assertEqual(set(st["vendor_runtimes"].keys()), set(tpu.VENDOR_TPU_RUNTIME_LIBS))
            self.assertFalse(st["vendor_metrics_logger_present"])

            # CLI status/info JSON and human output
            with mock.patch.object(tpu, "read_tpu_status", return_value=st):
                out_status_human = io.StringIO()
                with contextlib.redirect_stdout(out_status_human):
                    self.assertEqual(tpu.main(["status", "--human"]), 0)
                txt_h = out_status_human.getvalue()
                self.assertIn("Google Tensor Edge TPU (buenos): READY", txt_h)
                self.assertIn("edgetpu-buenos.fw", txt_h)
                self.assertIn("libedgetpu_litert.so", txt_h)
                self.assertIn("41.5 C", txt_h)

                out_info_human = io.StringIO()
                with contextlib.redirect_stdout(out_info_human):
                    self.assertEqual(tpu.main(["info"]), 0)
                self.assertIn("Google Tensor Edge TPU (buenos): READY", out_info_human.getvalue())

                out_info_json = io.StringIO()
                with contextlib.redirect_stdout(out_info_json):
                    self.assertEqual(tpu.main(["--json", "info"]), 0)
                self.assertEqual(json.loads(out_info_json.getvalue())["backend"], "buenos")

            # build_worker_env passes HEADLESS_TPU_PLATFORM, DEVICE, DEVNODE, and auto-selects chip_type=24 for Buenos
            env_default = tpu.build_worker_env(
                {},
                sysfs_root=sysfs,
                dev_root=dev,
                device_conf_path=dconf,
                bootconfig_path=root / "no_bc",
                vendor_prop_path=root / "no_vp",
            )
            self.assertEqual(env_default["HEADLESS_TPU_PLATFORM"], "lga")
            self.assertEqual(env_default["HEADLESS_TPU_DEVICE"], "rango")
            self.assertEqual(env_default["HEADLESS_TPU_DEVNODE"], str(dev / "edgetpu-soc"))
            self.assertEqual(env_default["HEADLESS_TPU_CHIP_TYPE"], str(tpu.DEFAULT_CHIP_TYPE_BUENOS))
            self.assertEqual(tpu.default_chip_type_for_backend("buenos"), 24)
            self.assertEqual(tpu.default_chip_type_for_backend("abrolhos"), 5)

            env_override = tpu.build_worker_env(
                {"HEADLESS_TPU_DEVNODE": "/dev/custom-tpu"},
                sysfs_root=sysfs,
                dev_root=dev,
                device_conf_path=dconf,
                bootconfig_path=root / "no_bc",
                vendor_prop_path=root / "no_vp",
                chip_type=7,
                verbose=True,
            )
            self.assertEqual(env_override["HEADLESS_TPU_DEVNODE"], "/dev/custom-tpu")
            self.assertEqual(env_override["HEADLESS_TPU_CHIP_TYPE"], "7")
            self.assertEqual(env_override["HEADLESS_TPU_VERBOSE"], "1")

            # On Tensor G5 where /vendor/lib64/libmetrics_logger.so is absent:
            # build_worker_command must NOT fail even without shim/libmetrics_logger.so and must NOT bind-mount it!
            cmd_g5 = tpu.build_worker_command(
                ["infer", "/models/m.tflite"],
                runtime_dir=rt_dir,
                lib_dir=lib_dir,
                vendor_dir=vendor_lib,
            )
            self.assertIn("libedgetpu_client.google.so", cmd_g5[4])
            self.assertNotIn("libmetrics_logger.so", cmd_g5[4])

            # When /vendor/lib64/libmetrics_logger.so IS present (GS101): bind-mounted when shim exists
            (vendor_lib / "libmetrics_logger.so").write_bytes(b"\x7fELF")
            with self.assertRaisesRegex(RuntimeError, "libmetrics_logger.so"):
                tpu.build_worker_command(
                    ["infer", "/models/m.tflite"],
                    runtime_dir=rt_dir,
                    lib_dir=lib_dir,
                    vendor_dir=vendor_lib,
                )
            (lib_dir / "shim" / "libmetrics_logger.so").write_bytes(b"\x7fELF")
            cmd_gs101 = tpu.build_worker_command(
                ["infer", "/models/m.tflite"],
                runtime_dir=rt_dir,
                lib_dir=lib_dir,
                vendor_dir=vendor_lib,
            )
            self.assertIn("libedgetpu_client.google.so", cmd_gs101[4])
            self.assertIn("libmetrics_logger.so", cmd_gs101[4])

    def test_teardown_runtime_mountpoint_guard_and_locked_marker_recheck(self) -> None:
        bio = tpu._load_bionic_helper()
        prof = tpu._tpu_profile(bio)
        with tempfile.TemporaryDirectory() as td:
            rt = pathlib.Path(td) / "rt"
            rt.mkdir(mode=0o755)
            os.chmod(rt, 0o755)
            (rt / tpu.RUNTIME_MARKER_FILE).write_text(tpu.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            os.chmod(rt / tpu.RUNTIME_MARKER_FILE, 0o644)
            cache_dir = rt / "cache"
            cache_dir.mkdir(mode=0o755)
            os.chmod(cache_dir, 0o755)
            (cache_dir / tpu.CACHE_MARKER_FILE).write_text(tpu.CACHE_MARKER_CONTENT, encoding="utf-8")
            os.chmod(cache_dir / tpu.CACHE_MARKER_FILE, 0o644)
            (cache_dir / "model.dgc").write_bytes(b"DGC")

            # 1. Mounted cache directory must NEVER be rmtree'd and runtime marker must stay intact.
            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "is_mountpoint_active", side_effect=lambda p, **_kw: p == cache_dir),
            ):
                with self.assertRaisesRegex(RuntimeError, "refusing to delete mounted cache"):
                    tpu.teardown_runtime(rt)
            self.assertTrue((cache_dir / "model.dgc").is_file())
            self.assertTrue((rt / tpu.RUNTIME_MARKER_FILE).is_file())

            # 2. If runtime marker vanishes before lock is acquired, re-check inside lock exits cleanly.
            orig_lock = bio._runtime_lock

            @contextlib.contextmanager
            def _racing_lock(*args: object, **kwargs: object):
                with orig_lock(*args, **kwargs):
                    (rt / tpu.RUNTIME_MARKER_FILE).unlink()
                    yield

            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(bio, "_runtime_lock", side_effect=_racing_lock),
            ):
                tpu.teardown_runtime(rt)
            # Cache dir must NOT have been touched once marker was gone inside lock!
            self.assertTrue((cache_dir / "model.dgc").is_file())

            # 3. main() validates cache under runtime read lock and never calls unlocked ensure_trusted_dir.
            (rt / tpu.RUNTIME_MARKER_FILE).write_text(tpu.RUNTIME_MARKER_CONTENT, encoding="utf-8")
            os.chmod(rt / tpu.RUNTIME_MARKER_FILE, 0o644)
            gen = rt / ".bionic.1.1"
            gen.mkdir(mode=0o755)
            os.chmod(gen, 0o755)
            (gen / prof.gen_marker_file).write_text(prof.gen_marker_content, encoding="utf-8")
            os.chmod(gen / prof.gen_marker_file, 0o644)
            for _, fname, mode in tpu.BIONIC_FILES:
                f = gen / fname
                f.write_bytes(b"ELF")
                os.chmod(f, mode)
            os.symlink(gen.name, rt / "bionic")
            # Remove cache ownership marker to simulate tampered/unowned cache under read lock
            (cache_dir / tpu.CACHE_MARKER_FILE).unlink()

            stderr_buf = io.StringIO()
            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(tpu, "setup_runtime", return_value=rt / "bionic"),
                mock.patch.object(bio, "ensure_trusted_dir", side_effect=AssertionError("must not call unlocked ensure_trusted_dir")),
                mock.patch.object(tpu.subprocess, "run", side_effect=AssertionError("must not run worker with unowned cache")),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc = tpu.main(["--runtime-dir", str(rt), "infer", str(rt / "m.dgc")])
            self.assertEqual(rc, 1)
            self.assertIn("unowned TPU cache", stderr_buf.getvalue())

            # Same check for `serve`: must release lock_fd and fail closed without execvpe.
            stderr_buf2 = io.StringIO()
            released: list[int] = []
            orig_release = bio.release_runtime_lock_fd

            def _track_release(fd: int | None) -> None:
                if fd is not None:
                    released.append(fd)
                orig_release(fd)

            with (
                mock.patch.object(tpu, "_require_root"),
                mock.patch.object(tpu, "setup_runtime", return_value=rt / "bionic"),
                mock.patch.object(bio, "ensure_trusted_dir", side_effect=AssertionError("must not call unlocked ensure_trusted_dir")),
                mock.patch.object(bio, "release_runtime_lock_fd", side_effect=_track_release),
                mock.patch.object(tpu.os, "execvpe", side_effect=AssertionError("must not execvpe with unowned cache")),
                contextlib.redirect_stderr(stderr_buf2),
            ):
                rc_serve = tpu.main(["--runtime-dir", str(rt), "serve", str(rt / "m.dgc")])
            self.assertEqual(rc_serve, 1)
            self.assertEqual(len(released), 1)
            self.assertIn("unowned TPU cache", stderr_buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
