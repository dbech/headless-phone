#!/usr/bin/env python3
"""Camera selection, Frigate config.yml rendering, and safe YAML reconciliation.

Used by examples/frigate/setup.sh so users can configure any supported single
camera or 2-camera concurrent pair (e.g. `ultrawide,telephoto` or `rear,front`)
on Pixel 6 / 6 Pro without brittle shell text processing.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import pathlib
import re
import sys
from urllib.parse import urlsplit


MAX_CONCURRENT_CAMERAS = 2
PUBLISHER_MARKER = "headless-frigate-camera"
VALID_DETECTORS: tuple[str, ...] = ("tpu", "cpu", "onnx")
DEFAULT_DETECTOR = "tpu"
VALID_HWACCEL: tuple[str, ...] = ("none", "v4l2m2m-h264", "v4l2m2m-hevc")
DEFAULT_HWACCEL = "none"
DEFAULT_CPU_THREADS = 4
MIN_CPU_THREADS = 1
MAX_CPU_THREADS = 32
DEFAULT_ONNX_MODEL_TYPE = "yolo-generic"
DEFAULT_ONNX_WIDTH = 320
DEFAULT_ONNX_HEIGHT = 320
MIN_ONNX_DIM = 32
MAX_ONNX_DIM = 4096
DEFAULT_CAPTURE_WIDTH = 1600
DEFAULT_CAPTURE_HEIGHT = 1200
DEFAULT_DETECT_MAX_WIDTH = 960
DEFAULT_DETECT_WIDTH = 960
DEFAULT_DETECT_HEIGHT = 720
MIN_CAPTURE_WIDTH = 160
MAX_CAPTURE_WIDTH = 4096
MIN_CAPTURE_HEIGHT = 120
MAX_CAPTURE_HEIGHT = 3072

# Friendly lens aliases for Pixel GS101 (raven/oriole) and Pixel 10 Pro Fold (rango).
CAMERA_ALIASES: dict[str, tuple[str, str]] = {
    "rear": ("0", "pixel_rear"),
    "front": ("1", "pixel_front"),
    "wide": ("0.2", "pixel_wide"),
    "ultrawide": ("0.3", "pixel_ultrawide"),
    "telephoto": ("0.4", "pixel_telephoto"),
    "tele": ("0.4", "pixel_telephoto"),
    "front_outer": ("1.5", "pixel_front_outer"),
    "outer_front": ("1.5", "pixel_front_outer"),
    "front_inner": ("1.6", "pixel_front_inner"),
    "inner_front": ("1.6", "pixel_front_inner"),
}

SPEC_DEFAULT_NAMES: dict[str, str] = {
    "0": "pixel_rear",
    "1": "pixel_front",
    "0.2": "pixel_wide",
    "0.3": "pixel_ultrawide",
    "0.4": "pixel_telephoto",
    "1.5": "pixel_front_outer",
    "1.6": "pixel_front_inner",
}

INTERNAL_CAMERA_NAMES: frozenset[str] = frozenset(
    {
        "pixel_cam",
        "pixel_rear",
        "pixel_front",
        "pixel_wide",
        "pixel_ultrawide",
        "pixel_telephoto",
        "pixel_front_outer",
        "pixel_front_inner",
    }
)

_CAM_SPEC_RE = re.compile(r"^(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?$")
_CAM_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_ONNX_MODEL_TYPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_INTERNAL_NAME_RE = re.compile(r"^pixel_cam_[0-9]+(?:_[0-9]+)?$")
_LOCAL_RTSP_STREAM_RE = re.compile(
    r"^rtsp://(?:127\.0\.0\.1|localhost):8554/([A-Za-z0-9_.-]+)(?:[/?#].*)?$"
)
_ENABLED_VAL_RE = re.compile(
    r"""^\s*(?P<val>(?:true|false|yes|no|on|off|1|0)|"(?:true|false|yes|no|on|off|1|0)"|'(?:true|false|yes|no|on|off|1|0)')(?:\s+(?P<comment>#.*))?\s*$""",
    re.IGNORECASE,
)
_FALSE_TOKENS = frozenset({"false", "no", "off", "0"})


def _validate_even_dimensions(width: int, height: int, *, label: str) -> None:
    if (
        not isinstance(width, int)
        or isinstance(width, bool)
        or not isinstance(height, int)
        or isinstance(height, bool)
        or width < MIN_CAPTURE_WIDTH
        or width > MAX_CAPTURE_WIDTH
        or (width % 2) != 0
        or height < MIN_CAPTURE_HEIGHT
        or height > MAX_CAPTURE_HEIGHT
        or (height % 2) != 0
    ):
        raise ValueError(
            f"{label} must be even integers within "
            f"{MIN_CAPTURE_WIDTH}x{MIN_CAPTURE_HEIGHT}..{MAX_CAPTURE_WIDTH}x{MAX_CAPTURE_HEIGHT} "
            f"(got {width}x{height})"
        )


def default_detect_dimensions(
    capture_width: int,
    capture_height: int,
    *,
    max_width: int = DEFAULT_DETECT_MAX_WIDTH,
) -> tuple[int, int]:
    """Compute aspect-preserving even Frigate detect dimensions from capture dimensions.

    Matches capture dimensions when already <= max_width (default 960) wide; otherwise
    scales width to max_width and height to the nearest even integer preserving aspect
    ratio (e.g. 1600x1200 -> 960x720, 1280x720 -> 960x540, 2048x1536 -> 960x720).
    For extreme ultra-wide aspect ratios (>8:1), height is clamped to at least
    MIN_CAPTURE_HEIGHT (120, or capture_height if smaller) to remain within valid
    Frigate detect bounds.
    """
    _validate_even_dimensions(capture_width, capture_height, label="capture width/height")
    if (
        not isinstance(max_width, int)
        or isinstance(max_width, bool)
        or max_width < MIN_CAPTURE_WIDTH
        or (max_width % 2) != 0
    ):
        raise ValueError(f"max_width must be an even integer >= {MIN_CAPTURE_WIDTH}, got {max_width}")
    if capture_width <= max_width:
        return capture_width, capture_height
    detect_w = max_width
    detect_h = 2 * ((capture_height * detect_w + capture_width) // (2 * capture_width))
    detect_h = max(min(capture_height, MIN_CAPTURE_HEIGHT), min(capture_height, detect_h))
    return detect_w, detect_h


def resolve_detect_dimensions(
    capture_width: int,
    capture_height: int,
    detect_width: int | None = None,
    detect_height: int | None = None,
) -> tuple[int, int]:
    """Validate and resolve Frigate detect (width, height) against capture dimensions."""
    _validate_even_dimensions(capture_width, capture_height, label="capture width/height")
    if (detect_width is None) != (detect_height is None):
        raise ValueError("--detect-width and --detect-height must be specified together")
    if detect_width is None and detect_height is None:
        return default_detect_dimensions(capture_width, capture_height)
    assert detect_width is not None and detect_height is not None
    _validate_even_dimensions(detect_width, detect_height, label="detect width/height")
    if detect_width > capture_width or detect_height > capture_height:
        raise ValueError(
            f"detect resolution ({detect_width}x{detect_height}) cannot exceed "
            f"capture resolution ({capture_width}x{capture_height})"
        )
    return detect_width, detect_height


def parse_camera_spec(raw: str) -> tuple[int, int | None, str]:
    """Parse canonical camera spec '<logical>' or '<logical>.<physical>'."""
    text = raw.strip()
    m = _CAM_SPEC_RE.match(text)
    if not m:
        raise ValueError(
            f"invalid camera spec {raw!r} (expected alias like ultrawide/telephoto/rear/front "
            f"or numeric spec N / N.P such as 0.3, 0.4, 0, 1)"
        )
    logical = int(m.group(1))
    phys = int(m.group(2)) if m.group(2) is not None else None
    if logical > 0xFFFFFFFF or (phys is not None and phys > 0xFFFFFFFF):
        raise ValueError(f"camera ID out of range in {raw!r}")
    canon = f"{logical}.{phys}" if phys is not None else str(logical)
    return logical, phys, canon


def resolve_camera_selection(raw_list: str) -> list[tuple[str, str]]:
    """Resolve comma-separated user camera choice into validated [(name, spec), ...].

    Accepts aliases (`wide`, `ultrawide`, `telephoto`, `tele`, `rear`, `front`),
    raw HAL specs (`0`, `1`, `0.2`, `0.3`, `0.4`), or explicit `name=spec` pairs
    (e.g. `yard=ultrawide,gate=telephoto` or `driveway=0.4,porch=0.3`).
    """
    items = [tok.strip() for tok in raw_list.split(",") if tok.strip()]
    if not items:
        raise ValueError("camera list cannot be empty")
    if len(items) > MAX_CONCURRENT_CAMERAS:
        raise ValueError(
            f"GS101 ISP supports at most {MAX_CONCURRENT_CAMERAS} simultaneous cameras "
            f"(requested {len(items)}: {', '.join(items)})"
        )

    resolved: list[tuple[str, str]] = []
    parsed_specs: list[tuple[int, int | None, str]] = []
    for item in items:
        custom_name: str | None = None
        spec_token = item
        if "=" in item:
            custom_name, spec_token = item.split("=", 1)
            custom_name = custom_name.strip()
            spec_token = spec_token.strip()
            if not _CAM_NAME_RE.match(custom_name):
                raise ValueError(
                    f"invalid Frigate camera name {custom_name!r} "
                    f"(must start with a letter and contain only letters, digits, '_' or '-')"
                )
        alias_hit = CAMERA_ALIASES.get(spec_token.lower())
        if alias_hit is not None:
            canon_spec, default_name = alias_hit
            parsed = parse_camera_spec(canon_spec)
        else:
            parsed = parse_camera_spec(spec_token)
            canon_spec = parsed[2]
            default_name = SPEC_DEFAULT_NAMES.get(
                canon_spec, "pixel_cam_" + canon_spec.replace(".", "_")
            )
        name = custom_name if custom_name is not None else default_name
        resolved.append((name, canon_spec))
        parsed_specs.append(parsed)

    names = [n for n, _ in resolved]
    specs = [s for _, s in resolved]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate Frigate camera name in selection: {names}")
    if len(set(specs)) != len(specs):
        raise ValueError(f"duplicate camera sensor in selection: {specs}")

    if len(parsed_specs) == 2:
        (l0, p0, c0), (l1, p1, c1) = parsed_specs
        if l0 == l1:
            if p0 is None or p1 is None:
                raise ValueError(
                    f"concurrent streams from the same logical camera {l0} must use physical lens IDs "
                    f"(e.g. 'wide,ultrawide' or 'ultrawide,telephoto'), got {c0!r} and {c1!r}"
                )
        elif p0 is not None or p1 is not None:
            raise ValueError(
                f"concurrent streams across rear ({l0}) and front ({l1}) cannot use physical sub-IDs "
                f"on GS101 HAL — use 'rear,front' (0,1) instead of {c0!r} and {c1!r}"
            )
    return resolved


def _parse_single_focus_diopter(raw: str) -> str:
    """Validate a single non-negative diopter via Decimal and return canonical decimal string."""
    text = raw.strip()
    if not text or "_" in text:
        raise ValueError(f"invalid --focus-distance value {raw!r}")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"invalid --focus-distance value {raw!r}") from exc
    if not dec.is_finite() or dec < 0 or dec > Decimal("15"):
        raise ValueError(f"--focus-distance must be 0 or 0.000001..15.0 diopters (got {raw!r})")
    if dec.is_zero():
        return "0"
    if dec < Decimal("1e-6"):
        raise ValueError(
            f"positive --focus-distance must be >= 0.000001 diopters (use 0 for infinity, got {raw!r})"
        )
    return f"{float(dec):.6f}".rstrip("0").rstrip(".")


def resolve_focus_distance(raw_focus: str, selected_cameras: list[tuple[str, str]]) -> str:
    """Resolve scalar or per-camera --focus-distance (aliases, custom names, or HAL specs) to canonical form.

    Accepts:
      - Scalar diopter: '0.5', '0'
      - Scalar auto: 'auto'
      - Per-camera mapping: '0.4=0.5,0.2=auto', 'telephoto=0.5,wide=auto', 'gate=0.5,yard=auto'
    """
    text = raw_focus.strip()
    if not text:
        raise ValueError("--focus-distance cannot be empty")
    if "=" not in text and "," not in text:
        if text.lower() == "auto":
            return "auto"
        return _parse_single_focus_diopter(text)

    name_to_spec = {name: spec for name, spec in selected_cameras}
    active_specs = {spec for _, spec in selected_cameras}
    active_desc = ", ".join(f"{name}={spec}" for name, spec in selected_cameras)

    parts = text.split(",")
    if len(parts) > MAX_CONCURRENT_CAMERAS:
        raise ValueError(
            f"at most {MAX_CONCURRENT_CAMERAS} per-camera --focus-distance entries are supported (got {raw_focus!r})"
        )

    out_entries: list[str] = []
    seen_specs: set[str] = set()
    for part in parts:
        item = part.strip()
        if not item or "=" not in item:
            raise ValueError(
                f"invalid --focus-distance entry {part!r} (expected CAM=D|auto, e.g. 'telephoto=0.5,wide=auto')"
            )
        key_raw, val_raw = item.split("=", 1)
        if "=" in val_raw:
            raise ValueError(f"invalid --focus-distance entry {part!r}")
        key = key_raw.strip()
        val = val_raw.strip()
        if not key or not val:
            raise ValueError(f"invalid --focus-distance entry {part!r}")

        if key in name_to_spec:
            canon_spec = name_to_spec[key]
        else:
            alias_hit = CAMERA_ALIASES.get(key.lower())
            if alias_hit is not None:
                canon_spec = alias_hit[0]
            else:
                canon_spec = parse_camera_spec(key)[2]

        if canon_spec not in active_specs:
            raise ValueError(
                f"--focus-distance target {key!r} (sensor {canon_spec}) is not in selected camera(s): {active_desc}"
            )
        if canon_spec in seen_specs:
            raise ValueError(f"duplicate --focus-distance target for sensor {canon_spec} in {raw_focus!r}")
        seen_specs.add(canon_spec)

        if val.lower() == "auto":
            out_entries.append(f"{canon_spec}=auto")
        else:
            out_entries.append(f"{canon_spec}={_parse_single_focus_diopter(val)}")

    return ",".join(out_entries)


def _validate_detector_options(detector: str, cpu_threads: int) -> tuple[str, int]:
    det = detector.strip().lower() if isinstance(detector, str) else ""
    if det not in VALID_DETECTORS:
        raise ValueError(
            f"invalid --detector {detector!r} (expected one of: {', '.join(VALID_DETECTORS)})"
        )
    if (
        not isinstance(cpu_threads, int)
        or isinstance(cpu_threads, bool)
        or cpu_threads < MIN_CPU_THREADS
        or cpu_threads > MAX_CPU_THREADS
    ):
        raise ValueError(
            f"--cpu-threads must be an integer within {MIN_CPU_THREADS}..{MAX_CPU_THREADS} "
            f"(got {cpu_threads!r})"
        )
    return det, cpu_threads


def _redact_rtsp_url(url: str) -> str:
    """Strip userinfo credentials from a URL (or NAME=URL spec) before error/log output."""
    prefix = ""
    target = url
    if "://" in url:
        eq_idx = url.find("=")
        scheme_idx = url.find("://")
        if 0 <= eq_idx < scheme_idx:
            prefix = url[: eq_idx + 1]
            target = url[eq_idx + 1 :]
    m = re.match(r"^(\s*[A-Za-z][A-Za-z0-9+.-]*://)(.*)$", target, re.DOTALL)
    if not m:
        return url
    scheme_prefix, rest = m.group(1), m.group(2)
    end_auth = len(rest)
    for sep in ("/", "?", "#"):
        idx = rest.find(sep)
        if idx != -1 and idx < end_auth:
            end_auth = idx
    authority = rest[:end_auth]
    tail = rest[end_auth:]
    if "@" not in authority:
        return url
    userinfo, hostport = authority.rsplit("@", 1)
    redacted_userinfo = "***:***" if ":" in userinfo else "***"
    return f"{prefix}{scheme_prefix}{redacted_userinfo}@{hostport}{tail}"


def _is_yaml_printable_char(ch: str) -> bool:
    """Return True iff `ch` is permitted in a double-quoted YAML scalar by PyYAML/YAML 1.2."""
    cp = ord(ch)
    return (
        0x20 <= cp <= 0x7E
        or 0xA0 <= cp <= 0xD7FF
        or 0xE000 <= cp <= 0xFFFD
        or 0x10000 <= cp <= 0x10FFFF
    )


def _has_invalid_rtsp_url_char(url: str) -> bool:
    """Reject whitespace, quotes/backslashes, DEL (0x7F), C0/C1 controls, and YAML-forbidden chars."""
    return any(ch.isspace() or ch in "\"'\\" or not _is_yaml_printable_char(ch) for ch in url)


def _validate_onnx_options(
    detector: str,
    onnx_model_path: str | None,
    onnx_model_type: str,
    onnx_width: int,
    onnx_height: int,
) -> tuple[str | None, str, int, int]:
    path_clean: str | None = None
    if onnx_model_path is not None:
        if detector != "onnx":
            raise ValueError("--onnx-model-path can only be used with --detector onnx")
        if any(not _is_yaml_printable_char(ch) for ch in onnx_model_path):
            raise ValueError(f"invalid --onnx-model-path {onnx_model_path!r}")
        candidate = onnx_model_path.strip()
        if not candidate or any(
            ch.isspace() or ch in "\"'\\#" or not _is_yaml_printable_char(ch) for ch in candidate
        ):
            raise ValueError(f"invalid --onnx-model-path {onnx_model_path!r}")
        path_clean = candidate

    if not isinstance(onnx_model_type, str) or not _ONNX_MODEL_TYPE_RE.match(onnx_model_type.strip()):
        raise ValueError(
            f"invalid --onnx-model-type {onnx_model_type!r} "
            "(expected letters, digits, '.', '_' or '-')"
        )
    model_type_clean = onnx_model_type.strip()

    for flag, val in (("--onnx-width", onnx_width), ("--onnx-height", onnx_height)):
        if (
            not isinstance(val, int)
            or isinstance(val, bool)
            or val < MIN_ONNX_DIM
            or val > MAX_ONNX_DIM
        ):
            raise ValueError(f"{flag} must be an integer within {MIN_ONNX_DIM}..{MAX_ONNX_DIM} (got {val!r})")

    return path_clean, model_type_clean, onnx_width, onnx_height


def resolve_rtsp_cameras(
    raw_items: list[str],
    *,
    reserved_names: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Validate repeatable `--rtsp-camera NAME=rtsp://...` specs into [(name, url), ...]."""
    resolved: list[tuple[str, str]] = []
    seen_names: set[str] = set(reserved_names or ())
    for raw in raw_items:
        if any(not _is_yaml_printable_char(ch) for ch in raw):
            raise ValueError("invalid --rtsp-camera entry (contains non-printable control character)")
        item = raw.strip()
        if "=" not in item:
            raise ValueError(
                f"invalid --rtsp-camera {_redact_rtsp_url(raw)!r} "
                "(expected NAME=rtsp://... e.g. 'front=rtsp://192.168.1.50:554/stream1')"
            )
        name, url = item.split("=", 1)
        name = name.strip()
        url = url.strip()
        if not _CAM_NAME_RE.match(name):
            raise ValueError(
                f"invalid Frigate camera name {name!r} in --rtsp-camera "
                f"(must start with a letter and contain only letters, digits, '_' or '-')"
            )
        if name in seen_names:
            raise ValueError(f"duplicate Frigate camera name {name!r} in --rtsp-camera")
        safe_url = _redact_rtsp_url(url)
        if not url or _has_invalid_rtsp_url_char(url):
            raise ValueError(f"invalid RTSP URL {safe_url!r} for camera {name!r}")
        try:
            parsed = urlsplit(url)
            _ = parsed.port
        except ValueError:
            raise ValueError(
                f"invalid RTSP URL {safe_url!r} for camera {name!r} (expected rtsp:// or rtsps:// with valid host/port)"
            ) from None
        if parsed.scheme.lower() not in ("rtsp", "rtsps") or not parsed.hostname:
            raise ValueError(
                f"invalid RTSP URL {safe_url!r} for camera {name!r} (expected rtsp:// or rtsps:// with host)"
            )
        seen_names.add(name)
        resolved.append((name, url))
    return resolved


def _validate_hwaccel(hwaccel: str) -> str:
    mode = hwaccel.strip().lower() if isinstance(hwaccel, str) else ""
    if mode not in VALID_HWACCEL:
        raise ValueError(
            f"invalid --hwaccel {hwaccel!r} (expected one of: {', '.join(VALID_HWACCEL)})"
        )
    return mode


def render_config_yml(
    cameras: list[tuple[str, str]],
    *,
    rtsp_cameras: list[tuple[str, str]] | None = None,
    width: int = DEFAULT_CAPTURE_WIDTH,
    height: int = DEFAULT_CAPTURE_HEIGHT,
    detect_width: int | None = None,
    detect_height: int | None = None,
    detect_fps: int = 5,
    detector: str = DEFAULT_DETECTOR,
    cpu_threads: int = DEFAULT_CPU_THREADS,
    onnx_model_path: str | None = None,
    onnx_model_type: str = DEFAULT_ONNX_MODEL_TYPE,
    onnx_width: int = DEFAULT_ONNX_WIDTH,
    onnx_height: int = DEFAULT_ONNX_HEIGHT,
    hwaccel: str = DEFAULT_HWACCEL,
) -> str:
    """Render a Frigate 0.18 config.yml for the user's chosen detector and camera(s)."""
    det, threads = _validate_detector_options(detector, cpu_threads)
    hwaccel_mode = _validate_hwaccel(hwaccel)
    onnx_path, onnx_type, onnx_w, onnx_h = _validate_onnx_options(
        det, onnx_model_path, onnx_model_type, onnx_width, onnx_height
    )
    detect_w, detect_h = resolve_detect_dimensions(width, height, detect_width, detect_height)
    if not isinstance(detect_fps, int) or isinstance(detect_fps, bool) or detect_fps < 1:
        raise ValueError(f"detect_fps must be an integer >= 1, got {detect_fps}")

    cam_names: set[str] = set()
    for name, _ in cameras:
        if not _CAM_NAME_RE.match(name):
            raise ValueError(f"invalid Frigate camera name {name!r}")
        if name in cam_names:
            raise ValueError(f"duplicate Frigate camera name {name!r}")
        cam_names.add(name)

    ext_cameras: list[tuple[str, str]] = list(rtsp_cameras or [])
    if ext_cameras:
        seen_ext: set[str] = set()
        for name, url in ext_cameras:
            if not _CAM_NAME_RE.match(name):
                raise ValueError(f"invalid Frigate camera name {name!r}")
            if name in cam_names or name in seen_ext:
                raise ValueError(f"duplicate Frigate camera name {name!r}")
            safe_url = _redact_rtsp_url(url)
            if not url or _has_invalid_rtsp_url_char(url):
                raise ValueError(f"invalid RTSP URL {safe_url!r} for camera {name!r}")
            seen_ext.add(name)

    if det == "tpu":
        lines: list[str] = [
            "# Frigate NVR configuration for Pixel 6 / 6 Pro (headless-phone)",
            "#",
            "# Uses:",
            "#   - Google Tensor Edge TPU (/dev/abrolhos) via Frigate's built-in `zmq` IPC",
            "#     detector plugin (zero custom Docker image, zero container privileges).",
            "#   - Internal camera ISP (camera-ctl) hardware-encoded to H.264 on",
            "#     Samsung Exynos MFC (/dev/video7) and published to local go2rtc RTSP.",
            "",
            "mqtt:",
            "  enabled: false",
            "",
            "detectors:",
            "  tensor_tpu:",
            "    type: zmq",
            "    endpoint: ipc:///run/headless-frigate/zmq_detector",
            "    request_timeout_ms: 500",
            "",
            "# Stock 320x320 INT8 MobileDet COCO model shipped inside the Frigate image.",
            "# On first startup, Frigate transfers /cpu_model.tflite over ZMQ to",
            "# tpu-zmq-bridge.py, which strips CPU post-processing and compiles it natively",
            "# onto the Pixel 6 / 6 Pro Tensor Edge TPU (~0.7s one-time compile, cached).",
            "model:",
            "  path: /cpu_model.tflite",
            "  width: 320",
            "  height: 320",
            "  labelmap_path: /labelmap.txt",
            "",
        ]
    elif det == "cpu":
        lines = [
            "# Frigate NVR configuration for headless-phone (multi-core CPU detector)",
            "#",
            "# Uses Frigate's built-in TFLite CPU detector with the bundled /cpu_model.tflite",
            "# model (zero custom Docker image, zero extra model downloads).",
            "",
            "mqtt:",
            "  enabled: false",
            "",
            "detectors:",
            "  cpu1:",
            "    type: cpu",
            f"    num_threads: {threads}",
            "",
            "# Stock 320x320 INT8 MobileDet COCO model shipped inside the Frigate image.",
            "model:",
            "  path: /cpu_model.tflite",
            "  width: 320",
            "  height: 320",
            "  labelmap_path: /labelmap.txt",
            "",
        ]
    else:  # onnx
        lines = [
            "# Frigate NVR configuration for headless-phone (ONNX detector)",
            "#",
            "# Uses Frigate's built-in ONNX detector plugin (zero custom Docker image).",
            "",
            "mqtt:",
            "  enabled: false",
            "",
            "detectors:",
            "  onnx:",
            "    type: onnx",
            "",
        ]
        if onnx_path is not None:
            lines.extend(
                [
                    "model:",
                    f"  path: {onnx_path}",
                    f"  model_type: {onnx_type}",
                    f"  width: {onnx_w}",
                    f"  height: {onnx_h}",
                    "  input_tensor: nchw",
                    "  input_pixel_format: rgb",
                    "  input_dtype: float",
                    "  labelmap_path: /labelmap.txt",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "# Configure an ONNX model under /config/model_cache/ (see Frigate ONNX docs),",
                    "# or re-run setup.sh with --detector onnx --onnx-model-path /config/model_cache/<model>.onnx --force-config:",
                    "# model:",
                    "#   path: /config/model_cache/yolov9-t-320.onnx",
                    f"#   model_type: {onnx_type}",
                    f"#   width: {onnx_w}",
                    f"#   height: {onnx_h}",
                    "#   input_tensor: nchw",
                    "#   input_pixel_format: rgb",
                    "#   input_dtype: float",
                    "#   labelmap_path: /labelmap.txt",
                    "",
                ]
            )

    if hwaccel_mode != "none":
        codec = "h264_v4l2m2m" if hwaccel_mode == "v4l2m2m-h264" else "hevc_v4l2m2m"
        alt_codec = "hevc_v4l2m2m" if hwaccel_mode == "v4l2m2m-h264" else "h264_v4l2m2m"
        lines.extend(
            [
                f"# Hardware V4L2 M2M video decode ({codec}, e.g. Qualcomm Venus 5.4 on Pixel 4 / flame).",
                f"# Override per-camera with `hwaccel_args: [\"-c:v\", \"{alt_codec}\"]` for other codecs or",
                "# `hwaccel_args: []` to decode a specific camera on CPU.",
                "ffmpeg:",
                "  hwaccel_args:",
                "    - -c:v",
                f"    - {codec}",
                "",
            ]
        )

    if cameras:
        lines.append("go2rtc:")
        lines.append("  streams:")
        lines.append("    # Populated via loopback RTSP publish by frigate-camera.service.")
        for name, spec in cameras:
            lines.append(f'    "{name}": ""  # {PUBLISHER_MARKER} sensor {spec}')
        lines.append("")
    else:
        lines.extend(
            [
                "go2rtc:",
                "  streams: {}",
                "",
            ]
        )

    if cameras or ext_cameras:
        lines.append("cameras:")
        for name, spec in cameras:
            lines.extend(
                [
                    f'  "{name}":  # {PUBLISHER_MARKER} sensor {spec}',
                    "    enabled: true",
                    "    ffmpeg:",
                    "      inputs:",
                    f'        - path: "rtsp://127.0.0.1:8554/{name}"',
                    "          input_args: preset-rtsp-restream",
                    "          roles:",
                    "            - detect",
                    "            - record",
                    "    detect:",
                    "      enabled: true",
                    f"      width: {detect_w}",
                    f"      height: {detect_h}",
                    f"      fps: {detect_fps}",
                    "    objects:",
                    "      track:",
                    "        - person",
                    "        - cat",
                    "        - dog",
                    "        - car",
                    "    record:",
                    "      enabled: true",
                    "      motion:",
                    "        days: 3",
                    "    snapshots:",
                    "      enabled: true",
                    "      bounding_box: true",
                    "      retain:",
                    "        default: 7",
                    "",
                ]
            )
        for name, url in ext_cameras:
            yaml_url = f'"{url}"'
            lines.extend(
                [
                    f'  "{name}":',
                    "    enabled: true",
                    "    ffmpeg:",
                    "      inputs:",
                    f"        - path: {yaml_url}",
                    "          roles:",
                    "            - detect",
                    "            - record",
                    "    detect:",
                    "      enabled: true",
                    f"      fps: {detect_fps}",
                    "    objects:",
                    "      track:",
                    "        - person",
                    "        - cat",
                    "        - dog",
                    "        - car",
                    "    record:",
                    "      enabled: true",
                    "      motion:",
                    "        days: 3",
                    "    snapshots:",
                    "      enabled: true",
                    "      bounding_box: true",
                    "      retain:",
                    "        default: 7",
                    "",
                ]
            )
    else:
        lines.extend(
            [
                "cameras: {}",
                "",
            ]
        )

    lines.extend(
        [
            "# Optional: add external LAN RTSP cameras alongside (or instead of) the phone cameras.",
            "# cameras:",
            "#   front_door:",
            "#     enabled: true",
            "#     ffmpeg:",
            "#       inputs:",
            "#         - path: rtsp://username:password@camera.example.invalid:554/stream1",
            "#           roles:",
            "#             - detect",
            "#             - record",
            "#     detect:",
            "#       enabled: true",
            "#       width: 1280",
            "#       height: 720",
            "#       fps: 5",
            "",
            "version: 0.18-0",
            "",
        ]
    )
    return "\n".join(lines)


def _strip_comment(s: str) -> str:
    return re.sub(r"(?:^|\s)#.*$", "", s).rstrip()


def _parse_block_key(stripped: str) -> tuple[str | None, str]:
    """Match an unquoted or unescaped single/double-quoted YAML mapping key on a block line."""
    m = re.match(
        r"""^(?:(?:"([^"\\]+)"|'([^']+)')\s*:(.*)|([A-Za-z0-9_.-]+)\s*:(?:\s+(.*)|\s*$))$""",
        stripped,
    )
    if not m:
        return None, ""
    if m.group(1) is not None:
        return m.group(1), m.group(3).strip()
    if m.group(2) is not None:
        return m.group(2), m.group(3).strip()
    return m.group(4), (m.group(5) or "").strip()


def _is_internal_camera_name(name: str) -> bool:
    return name in INTERNAL_CAMERA_NAMES or bool(_INTERNAL_NAME_RE.match(name))


def _scan_top_level_blocks(
    lines: list[str], path: pathlib.Path
) -> dict[str, tuple[int, int, str]]:
    """Scan top-level YAML mapping keys strictly; fail closed on any unsupported/escaped key."""
    ordered: list[tuple[str, int, str]] = []
    seen_keys: set[str] = set()
    saw_doc_marker = False
    doc_end = len(lines)
    for i, raw in enumerate(lines):
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent != 0:
            continue
        if sc == "---":
            if ordered or saw_doc_marker:
                raise ValueError(f"cannot reconcile multi-document YAML in {path}")
            saw_doc_marker = True
            continue
        if sc == "...":
            # Only allow document end marker at the very end (trailing comments/blanks only).
            for tail in lines[i + 1 :]:
                if _strip_comment(tail).strip():
                    raise ValueError(f"cannot reconcile multi-document YAML in {path}")
            doc_end = i
            break
        if sc.startswith(("{", "[", "?", "%", "!", "&", "*")):
            raise ValueError(f"cannot reconcile non-block root YAML syntax at line {i + 1} in {path}")
        key, rest = _parse_block_key(sc)
        if key is None:
            raise ValueError(f"cannot reconcile unsupported top-level YAML key at line {i + 1} in {path}")
        if key in seen_keys:
            raise ValueError(f"duplicate top-level '{key}:' key at line {i + 1} in {path}")
        seen_keys.add(key)
        ordered.append((key, i, rest))

    blocks: dict[str, tuple[int, int, str]] = {}
    for idx, (key, start, rest) in enumerate(ordered):
        end = ordered[idx + 1][1] if idx + 1 < len(ordered) else doc_end
        blocks[key] = (start, end, rest)
    return blocks


def _find_top_level_cameras_block(
    lines: list[str], path: pathlib.Path
) -> tuple[int | None, int]:
    """Return (cameras_line_idx, cameras_block_end_idx) or raise ValueError on unsupported YAML."""
    top = _scan_top_level_blocks(lines, path)
    entry = top.get("cameras")
    if entry is None:
        return None, len(lines)
    start, end, rest = entry
    if rest == "{}":
        return None, end
    if rest:
        raise ValueError(f"cannot reconcile inline 'cameras:' mapping in {path}")
    return start, end


def _parse_go2rtc_publish_only_streams(
    lines: list[str], path: pathlib.Path
) -> tuple[set[str], set[str]]:
    """Inspect `go2rtc.streams` and return (publish_only_streams, external_source_streams).

    A publish-only stream has an empty value (`""`, `''`, or empty with no nested items)
    representing a slot fed by `frigate-camera.service`, whereas a non-empty
    value or list of URLs indicates an external upstream restream managed by go2rtc.
    """
    top = _scan_top_level_blocks(lines, path)
    g_entry = top.get("go2rtc")
    if g_entry is None:
        return set(), set()
    g_start, g_end, g_rest = g_entry
    if g_rest == "{}":
        return set(), set()
    if g_rest:
        raise ValueError(f"cannot reconcile inline 'go2rtc:' mapping in {path}")

    streams_start: int | None = None
    streams_end = g_end
    g_child_indent: int | None = None
    g_keys: list[tuple[str, int, str]] = []
    seen_g_keys: set[str] = set()
    for i in range(g_start + 1, g_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if g_child_indent is None:
            g_child_indent = indent
        if indent < g_child_indent:
            raise ValueError(f"inconsistent indentation inside 'go2rtc:' at line {i + 1} in {path}")
        if indent == g_child_indent:
            stripped = sc.lstrip(" ")
            if stripped == "-" or stripped.startswith("- "):
                if not g_keys or g_keys[-1][2]:
                    raise ValueError(
                        f"unexpected sequence item inside 'go2rtc:' at line {i + 1} in {path}"
                    )
                continue
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot reconcile non-block entry inside 'go2rtc:' at line {i + 1} in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(f"cannot reconcile unsupported key inside 'go2rtc:' at line {i + 1} in {path}")
            if key in seen_g_keys:
                raise ValueError(f"duplicate '{key}:' key inside 'go2rtc:' at line {i + 1} in {path}")
            seen_g_keys.add(key)
            g_keys.append((key, i, rest))

    for idx, (key, st_idx, rest) in enumerate(g_keys):
        if key == "streams":
            if rest == "{}":
                return set(), set()
            if rest:
                raise ValueError(f"cannot reconcile inline 'go2rtc.streams:' mapping in {path}")
            streams_start = st_idx
            streams_end = g_keys[idx + 1][1] if idx + 1 < len(g_keys) else g_end
            break

    if streams_start is None:
        return set(), set()

    publish_only: set[str] = set()
    external: set[str] = set()
    s_indent: int | None = None
    s_entries: list[tuple[str, int, str]] = []
    seen_s_keys: set[str] = set()
    for i in range(streams_start + 1, streams_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if s_indent is None:
            s_indent = indent
        if indent < s_indent:
            raise ValueError(f"inconsistent indentation inside 'go2rtc.streams:' at line {i + 1} in {path}")
        if indent == s_indent:
            stripped = sc.lstrip(" ")
            if stripped == "-" or stripped.startswith("- "):
                if not s_entries or s_entries[-1][2]:
                    raise ValueError(
                        f"unexpected sequence item inside 'go2rtc.streams:' at line {i + 1} in {path}"
                    )
                continue
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot reconcile non-block entry inside 'go2rtc.streams:' at line {i + 1} in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(f"cannot reconcile unsupported stream key at line {i + 1} in {path}")
            if key in seen_s_keys:
                raise ValueError(f"duplicate stream key '{key}:' inside 'go2rtc.streams:' at line {i + 1} in {path}")
            seen_s_keys.add(key)
            s_entries.append((key, i, rest))

    for idx, (name, st_idx, rest) in enumerate(s_entries):
        nxt_end = s_entries[idx + 1][1] if idx + 1 < len(s_entries) else streams_end
        has_children = any(_strip_comment(lines[j]).strip() for j in range(st_idx + 1, nxt_end))
        if not has_children and rest in ("", '""', "''"):
            publish_only.add(name)
        else:
            external.add(name)
    return publish_only, external


def _list_camera_blocks(
    lines: list[str], cam_idx: int, cam_end: int, path: pathlib.Path
) -> list[tuple[str, int, int, int]]:
    """Return [(cam_name, start_idx, end_idx, child_indent), ...] inside top-level `cameras:`."""
    entries: list[tuple[str, int, int]] = []
    seen_cams: set[str] = set()
    cam_child_indent: int | None = None
    for i in range(cam_idx + 1, cam_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if cam_child_indent is None:
            cam_child_indent = indent
        if indent < cam_child_indent:
            raise ValueError(f"inconsistent indentation inside 'cameras:' at line {i + 1} in {path}")
        if indent == cam_child_indent:
            stripped = sc.lstrip(" ")
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot reconcile non-block entry inside 'cameras:' in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(f"cannot reconcile unrecognized camera key at line {i + 1} in {path}")
            if rest:
                raise ValueError(f"cannot reconcile inline '{key}:' mapping in {path}")
            if key in seen_cams:
                raise ValueError(f"duplicate camera '{key}:' inside 'cameras:' at line {i + 1} in {path}")
            seen_cams.add(key)
            entries.append((key, i, cam_child_indent))

    blocks: list[tuple[str, int, int, int]] = []
    for idx, (name, start, c_indent) in enumerate(entries):
        end = entries[idx + 1][1] if idx + 1 < len(entries) else cam_end
        blocks.append((name, start, end, c_indent))
    return blocks


def _unquote_yaml_scalar(raw_val: str, path: pathlib.Path, line_no: int) -> str:
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] == '"':
        if len(val) < 2 or val[-1] != '"' or "\\" in val[1:-1] or '"' in val[1:-1]:
            raise ValueError(f"unsupported quoted scalar at line {line_no} in {path}")
        return val[1:-1]
    if val[0] == "'":
        if len(val) < 2 or val[-1] != "'" or "'" in val[1:-1]:
            raise ValueError(f"unsupported quoted scalar at line {line_no} in {path}")
        return val[1:-1]
    if val[0] in "|>{[&*!":
        raise ValueError(f"unsupported non-scalar value at line {line_no} in {path}")
    return val


def _camera_ffmpeg_input_paths(
    lines: list[str],
    name: str,
    start: int,
    end: int,
    path: pathlib.Path,
) -> list[str]:
    """Extract `cameras.<name>.ffmpeg.inputs[].path` values strictly (ignoring `live:` etc.)."""
    child_indent: int | None = None
    top_children: list[tuple[str, int, str]] = []
    for i in range(start + 1, end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if child_indent is None:
            child_indent = indent
        if indent < child_indent:
            raise ValueError(f"inconsistent indentation inside '{name}:' at line {i + 1} in {path}")
        if indent == child_indent:
            stripped = sc.lstrip(" ")
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot reconcile non-block entry inside '{name}:' in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(
                    f"cannot reconcile unsupported key inside '{name}:' at line {i + 1} in {path}"
                )
            top_children.append((key, i, rest))

    ff_span: tuple[int, int] | None = None
    for idx, (key, st_idx, rest) in enumerate(top_children):
        if key == "ffmpeg":
            if ff_span is not None:
                raise ValueError(f"duplicate 'ffmpeg:' key under '{name}:' in {path}")
            if rest == "{}":
                return []
            if rest:
                raise ValueError(f"cannot reconcile inline 'ffmpeg:' mapping under '{name}:' in {path}")
            nxt = top_children[idx + 1][1] if idx + 1 < len(top_children) else end
            ff_span = (st_idx, nxt)
    if ff_span is None:
        return []

    ff_start, ff_end = ff_span
    ff_indent: int | None = None
    ff_children: list[tuple[str, int, str]] = []
    for i in range(ff_start + 1, ff_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if ff_indent is None:
            ff_indent = indent
        if indent < ff_indent:
            raise ValueError(f"inconsistent indentation inside '{name}.ffmpeg:' at line {i + 1} in {path}")
        if indent == ff_indent:
            stripped = sc.lstrip(" ")
            if stripped == "-" or stripped.startswith("- "):
                if not ff_children or ff_children[-1][2]:
                    raise ValueError(
                        f"unexpected sequence item inside '{name}.ffmpeg:' at line {i + 1} in {path}"
                    )
                continue
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot reconcile non-block entry inside '{name}.ffmpeg:' in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(
                    f"cannot reconcile unsupported key inside '{name}.ffmpeg:' at line {i + 1} in {path}"
                )
            ff_children.append((key, i, rest))

    in_span: tuple[int, int, int] | None = None
    for idx, (key, st_idx, rest) in enumerate(ff_children):
        if key == "inputs":
            if in_span is not None:
                raise ValueError(f"duplicate 'inputs:' key under '{name}.ffmpeg:' in {path}")
            if rest == "[]":
                return []
            if rest:
                raise ValueError(f"cannot reconcile inline 'inputs:' sequence under '{name}.ffmpeg:' in {path}")
            nxt = ff_children[idx + 1][1] if idx + 1 < len(ff_children) else ff_end
            assert ff_indent is not None
            in_span = (st_idx, nxt, ff_indent)
    if in_span is None:
        return []

    in_start, in_end, inputs_key_indent = in_span
    item_starts: list[tuple[int, int, int, str]] = []
    item_indent: int | None = None
    for i in range(in_start + 1, in_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = sc.lstrip(" ")
        if item_indent is None:
            if not (stripped == "-" or stripped.startswith("- ")):
                raise ValueError(
                    f"expected sequence item under '{name}.ffmpeg.inputs:' at line {i + 1} in {path}"
                )
            if indent < inputs_key_indent:
                raise ValueError(
                    f"inconsistent indentation under '{name}.ffmpeg.inputs:' at line {i + 1} in {path}"
                )
            item_indent = indent
        if indent < item_indent:
            raise ValueError(
                f"inconsistent indentation under '{name}.ffmpeg.inputs:' at line {i + 1} in {path}"
            )
        if indent == item_indent:
            if not (stripped == "-" or stripped.startswith("- ")):
                raise ValueError(
                    f"expected sequence item under '{name}.ffmpeg.inputs:' at line {i + 1} in {path}"
                )
            after_dash = stripped[1:].lstrip(" ")
            dash_offset = 1 + (len(stripped[1:]) - len(after_dash))
            item_starts.append((i, indent, indent + dash_offset if after_dash else -1, after_dash))

    paths: list[str] = []
    for idx, (it_line, it_indent, key_col, after_dash) in enumerate(item_starts):
        it_end = item_starts[idx + 1][0] if idx + 1 < len(item_starts) else in_end
        prop_indent: int | None = key_col if key_col >= 0 else None
        last_prop_empty = False
        saw_path = False

        def _extract_path(rest_val: str, line_idx: int, p_indent: int) -> str:
            nonlocal saw_path
            if saw_path:
                raise ValueError(
                    f"duplicate 'path:' key in '{name}.ffmpeg.inputs' item at line {line_idx + 1} in {path}"
                )
            saw_path = True
            if not rest_val:
                raise ValueError(
                    f"unsupported empty or multi-line 'path:' in '{name}.ffmpeg.inputs' at line {line_idx + 1} in {path}"
                )
            for k in range(line_idx + 1, it_end):
                nxt_sc = _strip_comment(lines[k])
                if not nxt_sc.strip():
                    continue
                nxt_indent = len(lines[k]) - len(lines[k].lstrip(" "))
                if nxt_indent > p_indent:
                    raise ValueError(
                        f"unsupported multi-line 'path:' in '{name}.ffmpeg.inputs' at line {line_idx + 1} in {path}"
                    )
                break
            return _unquote_yaml_scalar(rest_val, path, line_idx + 1)

        if after_dash:
            if after_dash.startswith(("{", "[", "?")):
                raise ValueError(
                    f"cannot reconcile inline flow item under '{name}.ffmpeg.inputs:' at line {it_line + 1} in {path}"
                )
            key, rest = _parse_block_key(after_dash)
            if key is None:
                raise ValueError(
                    f"cannot reconcile unsupported key under '{name}.ffmpeg.inputs:' at line {it_line + 1} in {path}"
                )
            assert prop_indent is not None
            last_prop_empty = not bool(rest)
            if key == "path":
                paths.append(_extract_path(rest, it_line, prop_indent))

        for j in range(it_line + 1, it_end):
            raw = lines[j]
            sc = _strip_comment(raw)
            if not sc.strip():
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            if indent <= it_indent:
                raise ValueError(
                    f"inconsistent indentation under '{name}.ffmpeg.inputs:' at line {j + 1} in {path}"
                )
            if prop_indent is None:
                prop_indent = indent
            if indent < prop_indent:
                raise ValueError(
                    f"inconsistent indentation under '{name}.ffmpeg.inputs:' at line {j + 1} in {path}"
                )
            if indent == prop_indent:
                stripped = sc.lstrip(" ")
                if stripped == "-" or stripped.startswith("- "):
                    if not last_prop_empty:
                        raise ValueError(
                            f"unexpected sequence item under '{name}.ffmpeg.inputs:' at line {j + 1} in {path}"
                        )
                    continue
                if stripped.startswith(("?", "{", "[")):
                    raise ValueError(
                        f"cannot reconcile non-block entry under '{name}.ffmpeg.inputs:' at line {j + 1} in {path}"
                    )
                key, rest = _parse_block_key(stripped)
                if key is None:
                    raise ValueError(
                        f"cannot reconcile unsupported key under '{name}.ffmpeg.inputs:' at line {j + 1} in {path}"
                    )
                last_prop_empty = not bool(rest)
                if key == "path":
                    paths.append(_extract_path(rest, j, prop_indent))
    return paths


def _camera_local_rtsp_streams(
    lines: list[str],
    name: str,
    start: int,
    end: int,
    path: pathlib.Path,
) -> set[str]:
    found: set[str] = set()
    for url in _camera_ffmpeg_input_paths(lines, name, start, end, path):
        m = _LOCAL_RTSP_STREAM_RE.match(url)
        if m:
            found.add(m.group(1))
    return found


def _camera_has_publisher_marker(lines: list[str], start: int, end: int) -> bool:
    for i in range(start, end):
        if PUBLISHER_MARKER in lines[i]:
            return True
    return False


def _inspect_camera_enabled(
    lines: list[str],
    name: str,
    start: int,
    end: int,
    cam_indent: int,
    path: pathlib.Path,
) -> tuple[int | None, int | None, bool, str, str]:
    """Inspect a camera block's `enabled:` key strictly.

    Returns (enabled_line_idx, child_indent, is_enabled_truthy, raw_val_token, comment).
    Raises ValueError on unsupported YAML syntax, duplicate keys, or invalid scalar values.
    """
    child_indent: int | None = None
    enabled_indices: list[int] = []
    for i in range(start + 1, end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if child_indent is None:
            child_indent = indent
        if indent < child_indent:
            raise ValueError(f"inconsistent indentation inside '{name}:' at line {i + 1} in {path}")
        if indent == child_indent:
            stripped = sc.lstrip(" ")
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot reconcile non-block entry inside '{name}:' in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(
                    f"cannot reconcile unsupported key inside '{name}:' at line {i + 1} in {path}"
                )
            if key == "enabled":
                if not rest or rest[0] in "|>{[&*!":
                    raise ValueError(
                        f"cannot reconcile block scalar or non-scalar 'enabled:' under '{name}:' in {path}"
                    )
                for j in range(i + 1, end):
                    nxt_sc = _strip_comment(lines[j])
                    if not nxt_sc.strip():
                        continue
                    nxt_indent = len(lines[j]) - len(lines[j].lstrip(" "))
                    if nxt_indent > child_indent:
                        raise ValueError(
                            f"cannot reconcile multi-line 'enabled:' value under '{name}:' in {path}"
                        )
                    break
                enabled_indices.append(i)

    if len(enabled_indices) > 1:
        raise ValueError(f"duplicate 'enabled:' keys under '{name}:' in {path}")

    if not enabled_indices:
        # Frigate defaults enabled to true when omitted.
        return None, child_indent if child_indent is not None else cam_indent + 2, True, "", ""

    eidx = enabled_indices[0]
    raw = lines[eidx]
    raw_tail = raw.rstrip("\r\n").split(":", 1)[1]
    m_val = _ENABLED_VAL_RE.match(raw_tail)
    if not m_val:
        raise ValueError(
            f"unsupported 'enabled:' value {raw_tail.strip()!r} under '{name}:' in {path}"
        )
    val = m_val.group("val")
    comment = m_val.group("comment") or ""
    norm = val.strip("'\"").lower()
    is_truthy = norm not in _FALSE_TOKENS
    return eidx, child_indent, is_truthy, val, comment


def disable_internal_cameras_in_yaml(path: pathlib.Path) -> tuple[bool, list[str]]:
    """Disable publisher-owned internal camera blocks in `path` fail-closed.

    External cameras restreamed via go2rtc (whose `go2rtc.streams.<name>` has an
    external source URL) are preserved untouched.

    Returns (changed, disabled_names). Raises ValueError (exit code 2) without
    modifying `path` if the YAML uses unsupported/ambiguous syntax.
    """
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    cam_idx, cam_end = _find_top_level_cameras_block(lines, path)
    if cam_idx is None:
        return False, []

    publish_only_streams, external_streams = _parse_go2rtc_publish_only_streams(lines, path)
    blocks = _list_camera_blocks(lines, cam_idx, cam_end, path)

    # Validate EVERY camera block upfront (including external cameras) so unsupported/escaped
    # YAML keys anywhere under `cameras:` fail closed before mutating the file.
    inspected: dict[str, tuple[int | None, int | None, bool, str, str]] = {}
    targets: list[tuple[str, int, int, int]] = []
    for blk in blocks:
        name, start, end, cam_indent = blk
        inspected[name] = _inspect_camera_enabled(lines, name, start, end, cam_indent, path)
        local_streams = _camera_local_rtsp_streams(lines, name, start, end, path)
        uses_external_go2rtc = bool(local_streams & external_streams)
        is_pub_stream = bool(local_streams & publish_only_streams) and not uses_external_go2rtc
        if not uses_external_go2rtc and (
            _is_internal_camera_name(name)
            or _camera_has_publisher_marker(lines, start, end)
            or is_pub_stream
        ):
            targets.append(blk)

    if not targets:
        return False, []

    # Plan edits before mutating so any failure leaves the file untouched.
    replacements: dict[int, str] = {}
    insertions: list[tuple[int, str, bool]] = []
    disabled_names: list[str] = []

    for name, start, _end, _cam_indent in targets:
        eidx, child_indent, _is_truthy, val, comment = inspected[name]
        assert child_indent is not None
        if eidx is not None:
            if val.lower() != "false":
                raw = lines[eidx]
                nl = "\n" if raw.endswith("\n") else ""
                suffix = f" {comment}" if comment else ""
                replacements[eidx] = f"{' ' * child_indent}enabled: false{suffix}{nl}"
                disabled_names.append(name)
        else:
            insertions.append(
                (start, f"{' ' * child_indent}enabled: false\n", not lines[start].endswith("\n"))
            )
            disabled_names.append(name)

    if not replacements and not insertions:
        return False, []

    for idx, new_line in replacements.items():
        lines[idx] = new_line
    for start_idx, ins_line, needs_nl in sorted(insertions, key=lambda x: x[0], reverse=True):
        if needs_nl:
            lines[start_idx] += "\n"
        lines.insert(start_idx + 1, ins_line)

    path.write_text("".join(lines), encoding="utf-8")
    return True, disabled_names


def verify_cameras_ready_in_yaml(path: pathlib.Path, expected_names: list[str]) -> list[str]:
    """Verify every selected camera exists, is enabled, and is wired to the local RTSP publisher.

    Returns a list of human-readable mismatch reasons (empty if ready).
    """
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    cam_idx, cam_end = _find_top_level_cameras_block(lines, path)
    if cam_idx is None:
        return [f"missing camera '{name}' under cameras:" for name in expected_names]

    publish_only_streams, external_streams = _parse_go2rtc_publish_only_streams(lines, path)
    blocks_list = _list_camera_blocks(lines, cam_idx, cam_end, path)
    # Validate every camera block upfront so unsupported/escaped keys anywhere fail closed.
    inspected: dict[str, tuple[int | None, int | None, bool, str, str]] = {}
    blocks: dict[str, tuple[str, int, int, int]] = {}
    for blk in blocks_list:
        cname, cstart, cend, cindent = blk
        inspected[cname] = _inspect_camera_enabled(lines, cname, cstart, cend, cindent, path)
        blocks[cname] = blk

    issues: list[str] = []
    for name in expected_names:
        blk = blocks.get(name)
        if blk is None:
            issues.append(f"camera '{name}' is not configured under cameras:")
            continue
        _, start, end, _cam_indent = blk
        _eidx, _ci, is_enabled, val, _cmt = inspected[name]
        if not is_enabled:
            issues.append(f"camera '{name}' is disabled (enabled: {val})")
        local_streams = _camera_local_rtsp_streams(lines, name, start, end, path)
        if name not in local_streams:
            issues.append(
                f"camera '{name}' does not reference loopback publisher rtsp://127.0.0.1:8554/{name} in ffmpeg.inputs"
            )
        if name in external_streams:
            issues.append(
                f"go2rtc.streams.{name} is configured with an external source instead of an empty publish slot"
            )
        elif name not in publish_only_streams:
            issues.append(
                f"go2rtc.streams.{name} is missing an empty publish slot ('{name}: \"\"')"
            )
    return issues


def _camera_detect_dimensions(
    lines: list[str], start: int, end: int
) -> tuple[int, int] | None:
    """Best-effort extraction of integer `cameras.<name>.detect.{width,height}` values."""
    child_indent: int | None = None
    det_span: tuple[int, int] | None = None
    top_children: list[tuple[str, int, str]] = []
    for i in range(start + 1, end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if child_indent is None:
            child_indent = indent
        if indent == child_indent:
            key, rest = _parse_block_key(sc.lstrip(" "))
            if key is not None:
                top_children.append((key, i, rest))
    for idx, (key, st_idx, rest) in enumerate(top_children):
        if key == "detect" and not rest:
            nxt = top_children[idx + 1][1] if idx + 1 < len(top_children) else end
            det_span = (st_idx, nxt)
            break
    if det_span is None:
        return None
    det_start, det_end = det_span
    det_indent: int | None = None
    det_w: int | None = None
    det_h: int | None = None
    for i in range(det_start + 1, det_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if det_indent is None:
            det_indent = indent
        if indent == det_indent:
            key, rest = _parse_block_key(sc.lstrip(" "))
            if key in ("width", "height") and re.fullmatch(r"[0-9]{1,5}", rest):
                val = int(rest)
                if val > 0:
                    if key == "width":
                        det_w = val
                    else:
                        det_h = val
    if det_w is not None and det_h is not None:
        return det_w, det_h
    return None


def check_detect_dimensions_warnings(
    path: pathlib.Path,
    expected_names: list[str],
    capture_width: int,
    capture_height: int,
) -> list[str]:
    """Return non-fatal warnings when existing camera detect dims conflict with capture dims."""
    _validate_even_dimensions(capture_width, capture_height, label="capture width/height")
    rec_w, rec_h = default_detect_dimensions(capture_width, capture_height)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    cam_idx, cam_end = _find_top_level_cameras_block(lines, path)
    if cam_idx is None:
        return []
    blocks = {
        name: (start, end)
        for name, start, end, _indent in _list_camera_blocks(lines, cam_idx, cam_end, path)
    }
    warnings: list[str] = []
    for name in expected_names:
        span = blocks.get(name)
        if span is None:
            continue
        dims = _camera_detect_dimensions(lines, span[0], span[1])
        if dims is None:
            continue
        det_w, det_h = dims
        if det_w > capture_width or det_h > capture_height:
            warnings.append(
                f"camera '{name}' has detect {det_w}x{det_h} exceeding capture {capture_width}x{capture_height} "
                f"(recommended detect: {rec_w}x{rec_h})"
            )
        elif abs(det_w * capture_height - det_h * capture_width) * 100 > 5 * det_h * capture_width:
            warnings.append(
                f"camera '{name}' has detect {det_w}x{det_h} whose aspect ratio does not match "
                f"capture {capture_width}x{capture_height} (recommended detect: {rec_w}x{rec_h})"
            )
    return warnings


def inspect_config_detector(path: pathlib.Path) -> str:
    """Inspect top-level `detectors:` in `path` and return 'tpu', 'cpu', 'onnx', or 'unknown'.

    Fails closed (raises ValueError) on unsupported/non-block YAML under `detectors:`.
    """
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    top = _scan_top_level_blocks(lines, path)
    entry = top.get("detectors")
    if entry is None:
        return "unknown"
    d_start, d_end, d_rest = entry
    if d_rest == "{}":
        return "unknown"
    if d_rest:
        raise ValueError(f"cannot inspect inline 'detectors:' mapping in {path}")

    det_entries: list[tuple[str, int, str]] = []
    det_indent: int | None = None
    seen_names: set[str] = set()
    for i in range(d_start + 1, d_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if det_indent is None:
            det_indent = indent
        if indent < det_indent:
            raise ValueError(f"inconsistent indentation inside 'detectors:' at line {i + 1} in {path}")
        if indent == det_indent:
            stripped = sc.lstrip(" ")
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot inspect non-block entry inside 'detectors:' at line {i + 1} in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(f"cannot inspect unsupported detector key at line {i + 1} in {path}")
            if rest and rest != "{}":
                raise ValueError(f"cannot inspect inline detector '{key}:' mapping in {path}")
            if key in seen_names:
                raise ValueError(f"duplicate detector '{key}:' inside 'detectors:' at line {i + 1} in {path}")
            seen_names.add(key)
            det_entries.append((key, i, rest))

    if not det_entries:
        return "unknown"

    found: set[str] = set()
    for idx, (det_name, st_idx, rest) in enumerate(det_entries):
        nxt_end = det_entries[idx + 1][1] if idx + 1 < len(det_entries) else d_end
        if rest == "{}":
            found.add("tpu" if det_name.lower() == "tensor_tpu" else "unknown")
            continue
        prop_indent: int | None = None
        det_type = ""
        det_endpoint = ""
        for j in range(st_idx + 1, nxt_end):
            raw = lines[j]
            sc = _strip_comment(raw)
            if not sc.strip():
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            if prop_indent is None:
                prop_indent = indent
            if indent < prop_indent:
                raise ValueError(f"inconsistent indentation inside 'detectors.{det_name}:' at line {j + 1} in {path}")
            if indent == prop_indent:
                stripped = sc.lstrip(" ")
                if stripped.startswith(("?", "{", "[")):
                    raise ValueError(
                        f"cannot inspect non-block entry inside 'detectors.{det_name}:' at line {j + 1} in {path}"
                    )
                pkey, prest = _parse_block_key(stripped)
                if pkey is None:
                    raise ValueError(
                        f"cannot inspect unsupported key inside 'detectors.{det_name}:' at line {j + 1} in {path}"
                    )
                if pkey in ("type", "endpoint"):
                    if not prest or prest[0] in "|>{[&*!":
                        raise ValueError(
                            f"unsupported '{pkey}:' value inside 'detectors.{det_name}:' at line {j + 1} in {path}"
                        )
                    for k in range(j + 1, nxt_end):
                        nxt_sc = _strip_comment(lines[k])
                        if not nxt_sc.strip():
                            continue
                        nxt_indent = len(lines[k]) - len(lines[k].lstrip(" "))
                        if nxt_indent > prop_indent:
                            raise ValueError(
                                f"unsupported multi-line '{pkey}:' inside 'detectors.{det_name}:' at line {j + 1} in {path}"
                            )
                        break
                    val = _unquote_yaml_scalar(prest, path, j + 1)
                    if pkey == "type":
                        det_type = val.strip().lower()
                    else:
                        det_endpoint = val.strip().lower()

        if det_type == "zmq" or "zmq_detector" in det_endpoint or (not det_type and det_name.lower() == "tensor_tpu"):
            found.add("tpu")
        elif det_type == "cpu":
            found.add("cpu")
        elif det_type == "onnx":
            found.add("onnx")
        else:
            found.add("unknown")

    if "tpu" in found:
        return "tpu"
    if found == {"cpu"}:
        return "cpu"
    if found == {"onnx"}:
        return "onnx"
    return "unknown"


def config_has_active_model_path(path: pathlib.Path) -> bool:
    """Return True iff `path` has an active non-empty `model.path:` entry."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    top = _scan_top_level_blocks(lines, path)
    entry = top.get("model")
    if entry is None:
        return False
    m_start, m_end, m_rest = entry
    if m_rest == "{}":
        return False
    if m_rest:
        raise ValueError(f"cannot inspect inline 'model:' mapping in {path}")

    child_indent: int | None = None
    for i in range(m_start + 1, m_end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if child_indent is None:
            child_indent = indent
        if indent < child_indent:
            raise ValueError(f"inconsistent indentation inside 'model:' at line {i + 1} in {path}")
        if indent == child_indent:
            stripped = sc.lstrip(" ")
            if stripped.startswith(("?", "{", "[")):
                raise ValueError(f"cannot inspect non-block entry inside 'model:' at line {i + 1} in {path}")
            key, rest = _parse_block_key(stripped)
            if key is None:
                raise ValueError(f"cannot inspect unsupported key inside 'model:' at line {i + 1} in {path}")
            if key == "path":
                if not rest:
                    return False
                if rest[0] in "|>{[&*!":
                    raise ValueError(f"unsupported 'model.path:' value at line {i + 1} in {path}")
                for k in range(i + 1, m_end):
                    nxt_sc = _strip_comment(lines[k])
                    if not nxt_sc.strip():
                        continue
                    nxt_indent = len(lines[k]) - len(lines[k].lstrip(" "))
                    if nxt_indent > child_indent:
                        raise ValueError(f"unsupported multi-line 'model.path:' at line {i + 1} in {path}")
                    break
                is_quoted = rest[0] in ("'", '"')
                val = _unquote_yaml_scalar(rest, path, i + 1).strip()
                if not val:
                    return False
                if not is_quoted and val.lower() in ("null", "~"):
                    return False
                return True
    return False


V4L2M2M_HWACCEL_RE = re.compile(
    r"\b(?:[a-z0-9]+_v4l2m2m|preset-rpi-(?:32|64)-h26[45])\b",
    re.IGNORECASE,
)


def _hwaccel_value_uses_v4l2m2m(val: object) -> bool:
    if isinstance(val, str):
        return bool(V4L2M2M_HWACCEL_RE.search(val))
    if isinstance(val, (list, tuple)):
        return any(_hwaccel_value_uses_v4l2m2m(item) for item in val)
    return False


def _node_has_v4l2m2m_hwaccel(node: object) -> bool:
    if isinstance(node, dict):
        if _hwaccel_value_uses_v4l2m2m(node.get("hwaccel_args")):
            return True
        return any(_node_has_v4l2m2m_hwaccel(v) for v in node.values())
    if isinstance(node, list):
        return any(_node_has_v4l2m2m_hwaccel(item) for item in node)
    return False


def config_has_v4l2m2m_hwaccel(path: pathlib.Path) -> bool:
    """Return True if an existing Frigate config.yml configures V4L2 M2M decoder hwaccel args.

    Inspects top-level `ffmpeg.hwaccel_args`, per-camera `cameras.<name>.ffmpeg.hwaccel_args`,
    and per-input `cameras.<name>.ffmpeg.inputs[*].hwaccel_args` for direct V4L2 M2M codecs
    (`h264_v4l2m2m`, `hevc_v4l2m2m`, etc.) and Frigate's built-in V4L2 M2M presets
    (`preset-rpi-64-h264`, `preset-rpi-64-h265`, `preset-rpi-32-h264`, `preset-rpi-32-h265`).
    """
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")

    # Prefer a full YAML parse when PyYAML is available so nested camera/input blocks,
    # anchors, and multiline lists are handled accurately.
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        yaml = None

    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
        except Exception:
            doc = None
        if isinstance(doc, dict):
            for section in ("ffmpeg", "cameras"):
                if _node_has_v4l2m2m_hwaccel(doc.get(section)):
                    return True
            return False

    # Pure-stdlib fallback when PyYAML is unavailable: inspect unquoted/quoted `hwaccel_args:`
    # values (inline scalars, flow mappings/lists, folded/literal block scalars, and indented block lists).
    hwaccel_key_re = re.compile(r"(?<![A-Za-z0-9_-])(?:\"hwaccel_args\"|'hwaccel_args'|hwaccel_args)\s*:(.*)$")
    block_scalar_re = re.compile(r"^[|>](?:[+-][1-9]?|[1-9][+-]?)?\s*$")

    def _slice_flow_value(val: str) -> str:
        """Stop at the first top-level ',' or '}' outside quotes and brackets so sibling flow keys aren't scanned."""
        in_sq = False
        in_dq = False
        esc = False
        bracket = 0
        brace = 0
        for idx, ch in enumerate(val):
            if esc:
                esc = False
                continue
            if in_dq and ch == "\\":
                esc = True
                continue
            if ch == "'" and not in_dq:
                in_sq = not in_sq
            elif ch == '"' and not in_sq:
                in_dq = not in_dq
            elif not in_sq and not in_dq:
                if ch == "[":
                    bracket += 1
                elif ch == "]" and bracket > 0:
                    bracket -= 1
                elif ch == "{":
                    brace += 1
                elif ch == "}":
                    if brace == 0 and bracket == 0:
                        return val[:idx]
                    if brace > 0:
                        brace -= 1
                elif ch == "," and brace == 0 and bracket == 0:
                    return val[:idx]
        return val

    def _consume_flow_list_line(
        line: str, depth: int, in_sq: bool = False, in_dq: bool = False
    ) -> tuple[str, int, bool, bool]:
        """Return (slice_within_list, new_depth, in_sq, in_dq) stopping at matching ']' or unquoted '#'."""
        esc = False
        for idx, ch in enumerate(line):
            if esc:
                esc = False
                continue
            if in_dq and ch == "\\":
                esc = True
                continue
            if ch == "'" and not in_dq:
                in_sq = not in_sq
            elif ch == '"' and not in_sq:
                in_dq = not in_dq
            elif not in_sq and not in_dq:
                if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                    return line[:idx], depth, False, False
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth <= 0:
                        return line[: idx + 1], 0, False, False
        return line, depth, in_sq, in_dq

    lines = text.splitlines()
    for i, raw in enumerate(lines):
        sc = _strip_comment(raw)
        m = hwaccel_key_re.search(sc)
        if not m:
            continue
        key_indent = len(sc) - len(sc.lstrip(" "))
        in_flow_map = "{" in sc[: m.start()]
        rest_raw = m.group(1).strip()
        rest = _slice_flow_value(rest_raw).strip() if in_flow_map else rest_raw
        bracket_depth = 0
        list_in_sq = False
        list_in_dq = False
        if rest:
            if "[" in rest:
                _, bracket_depth, list_in_sq, list_in_dq = _consume_flow_list_line(rest, 0)
            if V4L2M2M_HWACCEL_RE.search(rest):
                return True
            is_multiline_val = bool(block_scalar_re.match(rest)) or bracket_depth > 0
            if not is_multiline_val:
                continue
        for k in range(i + 1, len(lines)):
            if bracket_depth > 0:
                seg, bracket_depth, list_in_sq, list_in_dq = _consume_flow_list_line(
                    lines[k], bracket_depth, list_in_sq, list_in_dq
                )
                if V4L2M2M_HWACCEL_RE.search(seg):
                    return True
                if bracket_depth <= 0:
                    break
                continue
            nxt_sc = _strip_comment(lines[k])
            if not nxt_sc.strip():
                continue
            nxt_indent = len(nxt_sc) - len(nxt_sc.lstrip(" "))
            if nxt_indent < key_indent or (
                nxt_indent == key_indent and not nxt_sc.lstrip(" ").startswith("-")
            ):
                break
            if V4L2M2M_HWACCEL_RE.search(nxt_sc):
                return True
    return False


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="frigate_config.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_res = sub.add_parser("resolve", help="Validate --cameras selection and print 'name=spec' lines.")
    sp_res.add_argument("--cameras", required=True)

    sp_foc = sub.add_parser(
        "resolve-focus",
        help="Validate and resolve --focus-distance (scalar or per-camera aliases/names/specs) against --cameras.",
    )
    sp_foc.add_argument("--cameras", required=True)
    sp_foc.add_argument("--focus-distance", required=True)

    sp_rtsp = sub.add_parser(
        "resolve-rtsp",
        help="Validate repeatable --rtsp-camera NAME=rtsp://... entries.",
    )
    sp_rtsp.add_argument("--cameras", default="")
    sp_rtsp.add_argument("--rtsp-camera", action="append", required=True)

    sp_gen = sub.add_parser("render", help="Render Frigate config.yml to a target path.")
    sp_gen.add_argument("--cameras", default="")
    sp_gen.add_argument("--rtsp-camera", action="append", default=[])
    sp_gen.add_argument("--detector", choices=VALID_DETECTORS, default=DEFAULT_DETECTOR)
    sp_gen.add_argument("--cpu-threads", type=int, default=DEFAULT_CPU_THREADS)
    sp_gen.add_argument("--onnx-model-path", default=None)
    sp_gen.add_argument("--onnx-model-type", default=DEFAULT_ONNX_MODEL_TYPE)
    sp_gen.add_argument("--onnx-width", type=int, default=DEFAULT_ONNX_WIDTH)
    sp_gen.add_argument("--onnx-height", type=int, default=DEFAULT_ONNX_HEIGHT)
    sp_gen.add_argument("--hwaccel", choices=VALID_HWACCEL, default=DEFAULT_HWACCEL)
    sp_gen.add_argument("--width", type=int, default=DEFAULT_CAPTURE_WIDTH)
    sp_gen.add_argument("--height", type=int, default=DEFAULT_CAPTURE_HEIGHT)
    sp_gen.add_argument("--detect-width", type=int, default=None)
    sp_gen.add_argument("--detect-height", type=int, default=None)
    sp_gen.add_argument("--detect-fps", type=int, default=5)
    sp_gen.add_argument("-o", "--output", type=pathlib.Path, required=True)

    sp_det = sub.add_parser(
        "inspect-detector",
        aliases=["detect-config-detector"],
        help="Inspect top-level detectors: in config.yml and print tpu, cpu, onnx, or unknown.",
    )
    sp_det.add_argument("config", type=pathlib.Path)

    sp_mod = sub.add_parser(
        "has-model-path",
        help="Check whether config.yml defines an active non-empty model.path (exit 0 if present, 1 if absent).",
    )
    sp_mod.add_argument("config", type=pathlib.Path)

    sp_hw = sub.add_parser(
        "has-v4l2m2m-hwaccel",
        help="Check whether config.yml configures active V4L2 M2M hardware decode (exit 0 if present, 1 if absent).",
    )
    sp_hw.add_argument("config", type=pathlib.Path)

    sp_dis = sub.add_parser("disable-internal", help="Disable internal camera blocks in existing config.yml.")
    sp_dis.add_argument("config", type=pathlib.Path)

    sp_chk = sub.add_parser("check-cameras", help="Verify chosen cameras are enabled and wired in config.yml.")
    sp_chk.add_argument("--cameras", required=True)
    sp_chk.add_argument("--width", type=int, default=None)
    sp_chk.add_argument("--height", type=int, default=None)
    sp_chk.add_argument("config", type=pathlib.Path)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "resolve":
            pairs = resolve_camera_selection(args.cameras)
            for name, spec in pairs:
                print(f"{name}={spec}")
            return 0
        if args.cmd == "resolve-focus":
            pairs = resolve_camera_selection(args.cameras)
            print(resolve_focus_distance(args.focus_distance, pairs))
            return 0
        if args.cmd == "resolve-rtsp":
            reserved = {n for n, _ in resolve_camera_selection(args.cameras)} if args.cameras.strip() else set()
            rtsp_pairs = resolve_rtsp_cameras(args.rtsp_camera, reserved_names=reserved)
            for name, url in rtsp_pairs:
                print(f"{name}={_redact_rtsp_url(url)}")
            return 0
        if args.cmd == "render":
            pairs = resolve_camera_selection(args.cameras) if args.cameras.strip() else []
            rtsp_pairs = (
                resolve_rtsp_cameras(args.rtsp_camera, reserved_names={n for n, _ in pairs})
                if args.rtsp_camera
                else []
            )
            text = render_config_yml(
                pairs,
                rtsp_cameras=rtsp_pairs,
                width=args.width,
                height=args.height,
                detect_width=args.detect_width,
                detect_height=args.detect_height,
                detect_fps=args.detect_fps,
                detector=args.detector,
                cpu_threads=args.cpu_threads,
                onnx_model_path=args.onnx_model_path,
                onnx_model_type=args.onnx_model_type,
                onnx_width=args.onnx_width,
                onnx_height=args.onnx_height,
                hwaccel=args.hwaccel,
            )
            args.output.write_text(text, encoding="utf-8")
            return 0
        if args.cmd in ("inspect-detector", "detect-config-detector"):
            print(inspect_config_detector(args.config))
            return 0
        if args.cmd == "has-model-path":
            has_path = config_has_active_model_path(args.config)
            print("1" if has_path else "0")
            return 0 if has_path else 1
        if args.cmd == "has-v4l2m2m-hwaccel":
            has_hw = config_has_v4l2m2m_hwaccel(args.config)
            print("1" if has_hw else "0")
            return 0 if has_hw else 1
        if args.cmd == "disable-internal":
            changed, disabled = disable_internal_cameras_in_yaml(args.config)
            if changed:
                print(",".join(disabled))
                return 10
            return 0
        if args.cmd == "check-cameras":
            if (args.width is None) != (args.height is None):
                raise ValueError("--width and --height must be specified together")
            pairs = resolve_camera_selection(args.cameras)
            names = [n for n, _ in pairs]
            issues = verify_cameras_ready_in_yaml(args.config, names)
            if issues:
                sys.stderr.write(
                    f"ERROR: existing {args.config} does not match selected camera(s):\n"
                    + "".join(f"  - {item}\n" for item in issues)
                    + "Pass --force-config to regenerate config.yml, or update config.yml manually.\n"
                )
                return 2
            if args.width is not None and args.height is not None:
                warnings = check_detect_dimensions_warnings(
                    args.config, names, args.width, args.height
                )
                if warnings:
                    sys.stderr.write(
                        f"WARNING: existing {args.config} detect settings may be stale for "
                        f"{args.width}x{args.height} capture:\n"
                        + "".join(f"  - {item}\n" for item in warnings)
                        + "Pass --force-config to regenerate config.yml, or update detect.width/height manually.\n"
                    )
            return 0
    except ValueError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
