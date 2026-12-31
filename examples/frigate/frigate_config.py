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

SPEC_DEFAULT_NAMES: dict[str, str] = {spec: name for spec, name in CAMERA_ALIASES.values()}

INTERNAL_CAMERA_NAMES: frozenset[str] = frozenset({"pixel_cam", *SPEC_DEFAULT_NAMES.values()})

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
    MIN_CAPTURE_HEIGHT (120) to remain within valid Frigate detect bounds.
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
    detect_h = max(MIN_CAPTURE_HEIGHT, min(capture_height, detect_h))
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


def parse_camera_spec(raw: str | int) -> tuple[int, int | None, str]:
    """Parse canonical camera spec '<logical>' or '<logical>.<physical>'."""
    text = str(raw).strip()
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


def validate_camera_topology(parsed_specs: list[tuple[int, int | None, str]]) -> None:
    """Enforce Pixel ISP 2-camera logical/physical concurrency rules (GS101 / Tensor G5)."""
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
                f"concurrent streams across different logical cameras ({l0} and {l1}) cannot use "
                f"physical sub-IDs — use 'rear,front' ({l0},{l1}) instead of {c0!r} and {c1!r}"
            )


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

    validate_camera_topology(parsed_specs)
    return resolved


def parse_single_focus_diopter(raw: str) -> float:
    """Parse a single non-negative diopter via Decimal to prevent underflow to 0."""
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
        return 0.0
    if dec < Decimal("1e-6"):
        raise ValueError(
            f"positive --focus-distance must be >= 0.000001 diopters (use 0 for infinity, got {raw!r})"
        )
    return float(dec)


def format_focus_diopter(val: float) -> str:
    if val == 0.0:
        return "0"
    return f"{val:.6f}".rstrip("0").rstrip(".")


def format_focus_map(entries: list[tuple[str, float | None]]) -> str:
    return ",".join(
        f"{spec}=auto" if val is None else f"{spec}={format_focus_diopter(val)}"
        for spec, val in entries
    )


def parse_focus_distance_value(
    raw: str,
    *,
    allow_aliases: bool = False,
    name_to_spec: dict[str, str] | None = None,
) -> tuple[str, float | list[tuple[str, float | None]]]:
    """Parse scalar diopter, 'auto', or per-camera 'CAM=D|auto,...' mapping."""
    text = raw.strip()
    if not text:
        raise ValueError("--focus-distance cannot be empty")
    if "=" not in text and "," not in text:
        if text.lower() == "auto":
            return ("auto", [])
        return ("scalar", parse_single_focus_diopter(text))

    parts = text.split(",")
    if len(parts) > MAX_CONCURRENT_CAMERAS:
        raise ValueError(
            f"at most {MAX_CONCURRENT_CAMERAS} per-camera --focus-distance entries are supported (got {raw!r})"
        )

    entries: list[tuple[str, float | None]] = []
    seen_keys: set[str] = set()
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

        if name_to_spec is not None and key in name_to_spec:
            canon_key = name_to_spec[key]
        elif allow_aliases:
            alias_hit = CAMERA_ALIASES.get(key.lower())
            if alias_hit is not None:
                canon_key = alias_hit[0]
            elif name_to_spec is None and _CAM_NAME_RE.match(key):
                canon_key = key
            else:
                canon_key = parse_camera_spec(key)[2]
        else:
            canon_key = parse_camera_spec(key)[2]

        if canon_key in seen_keys:
            raise ValueError(f"duplicate --focus-distance target {canon_key!r} in {raw!r}")
        seen_keys.add(canon_key)

        if val.lower() == "auto":
            entries.append((canon_key, None))
        else:
            entries.append((canon_key, parse_single_focus_diopter(val)))
    return ("map", entries)


def resolve_focus_distance(raw_focus: str, selected_cameras: list[tuple[str, str]]) -> str:
    """Resolve scalar or per-camera --focus-distance (aliases, custom names, or HAL specs) to canonical form.

    Accepts:
      - Scalar diopter: '0.5', '0'
      - Scalar auto: 'auto'
      - Per-camera mapping: '0.4=0.5,0.2=auto', 'telephoto=0.5,wide=auto', 'gate=0.5,yard=auto'
    """
    name_to_spec = {name: spec for name, spec in selected_cameras}
    kind, payload = parse_focus_distance_value(
        raw_focus, allow_aliases=True, name_to_spec=name_to_spec
    )
    if kind == "auto":
        return "auto"
    if kind == "scalar":
        assert isinstance(payload, float)
        return format_focus_diopter(payload)

    assert isinstance(payload, list)
    active_specs = {spec for _, spec in selected_cameras}
    active_desc = ", ".join(f"{name}={spec}" for name, spec in selected_cameras)
    for canon_spec, _ in payload:
        if canon_spec not in active_specs:
            raise ValueError(
                f"--focus-distance target {canon_spec!r} is not in selected camera(s): {active_desc}"
            )
    return format_focus_map(payload)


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
        if not candidate or any(ch.isspace() or ch in "\"'\\#" for ch in candidate):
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


def _validate_rtsp_camera_pair(
    name: str, url: str, seen_names: set[str], *, context: str = ""
) -> tuple[str, str]:
    suffix = f" {context}" if context else ""
    if not _CAM_NAME_RE.match(name):
        raise ValueError(
            f"invalid Frigate camera name {name!r}{suffix} "
            f"(must start with a letter and contain only letters, digits, '_' or '-')"
        )
    if name in seen_names:
        raise ValueError(f"duplicate Frigate camera name {name!r}{suffix}")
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
    return name, url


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
        resolved.append(
            _validate_rtsp_camera_pair(name.strip(), url.strip(), seen_names, context="in --rtsp-camera")
        )
    return resolved


_TFLITE_MODEL_YAML_LINES: tuple[str, ...] = (
    "model:",
    "  path: /cpu_model.tflite",
    "  width: 320",
    "  height: 320",
    "  labelmap_path: /labelmap.txt",
    "",
)

_CAMERA_COMMON_YAML_LINES: tuple[str, ...] = (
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
)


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

    ext_cameras: list[tuple[str, str]] = []
    for name, url in rtsp_cameras or ():
        ext_cameras.append(_validate_rtsp_camera_pair(name, url, cam_names))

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
        ]
    elif det == "cpu":
        lines = [
            "# Frigate NVR configuration for headless-phone (multi-core CPU detector)",
            "#",
            "# Uses Frigate's built-in TFLite CPU detector with the bundled /cpu_model.tflite",
            "# model (zero custom Docker image, zero extra model downloads).",
            "",
        ]
    else:  # onnx
        lines = [
            "# Frigate NVR configuration for headless-phone (ONNX detector)",
            "#",
            "# Uses Frigate's built-in ONNX detector plugin (zero custom Docker image).",
            "",
        ]

    lines.extend(["mqtt:", "  enabled: false", ""])

    if det == "tpu":
        lines.extend(
            [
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
                *_TFLITE_MODEL_YAML_LINES,
            ]
        )
    elif det == "cpu":
        lines.extend(
            [
                "detectors:",
                "  cpu1:",
                "    type: cpu",
                f"    num_threads: {threads}",
                "",
                "# Stock 320x320 INT8 MobileDet COCO model shipped inside the Frigate image.",
                *_TFLITE_MODEL_YAML_LINES,
            ]
        )
    else:  # onnx
        lines.extend(["detectors:", "  onnx:", "    type: onnx", ""])
        onnx_model_lines = [
            "model:",
            f'  path: "{onnx_path}"' if onnx_path is not None else "  path: /config/model_cache/yolov9-t-320.onnx",
            f"  model_type: {onnx_type}",
            f"  width: {onnx_w}",
            f"  height: {onnx_h}",
            "  input_tensor: nchw",
            "  input_pixel_format: rgb",
            "  input_dtype: float",
            "  labelmap_path: /labelmap.txt",
        ]
        if onnx_path is not None:
            lines.extend([*onnx_model_lines, ""])
        else:
            lines.extend(
                [
                    "# Configure an ONNX model under /config/model_cache/ (see Frigate ONNX docs),",
                    "# or re-run setup.sh with --detector onnx --onnx-model-path /config/model_cache/<model>.onnx --force-config:",
                    *(f"# {ln}" for ln in onnx_model_lines),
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
                    *_CAMERA_COMMON_YAML_LINES,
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
                    *_CAMERA_COMMON_YAML_LINES,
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
    """Strip YAML `#` comments outside single/double-quoted scalars."""
    in_sq = False
    in_dq = False
    esc = False
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if esc:
            esc = False
            i += 1
            continue
        if in_dq:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_dq = False
            i += 1
            continue
        if in_sq:
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if ch == '"' and (i == 0 or s[i - 1].isspace() or s[i - 1] in ":,[{"):
            in_dq = True
        elif ch == "'" and (i == 0 or s[i - 1].isspace() or s[i - 1] in ":,[{"):
            in_sq = True
        elif ch == "#" and (i == 0 or s[i - 1].isspace()):
            return s[:i].rstrip()
        i += 1
    return s.rstrip()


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


def _ensure_single_line_scalar(
    lines: list[str],
    line_idx: int,
    end_idx: int,
    key_indent: int,
    label: str,
    path: pathlib.Path,
) -> None:
    """Reject indented continuation lines following a single-line YAML scalar."""
    for k in range(line_idx + 1, end_idx):
        nxt_sc = _strip_comment(lines[k])
        if not nxt_sc.strip():
            continue
        nxt_indent = len(lines[k]) - len(lines[k].lstrip(" "))
        if nxt_indent > key_indent:
            raise ValueError(f"unsupported multi-line {label} at line {line_idx + 1} in {path}")
        break


def _scan_mapping_children(
    lines: list[str],
    start: int,
    end: int,
    path: pathlib.Path,
    *,
    context: str,
    verb: str = "reconcile",
    allow_zero_indent_seq: bool = True,
    unique_keys: bool = False,
    disallow_inline_val: bool = False,
    allow_empty_inline_map: bool = False,
    best_effort: bool = False,
    min_indent: int | None = None,
    initial_indent: int | None = None,
    initial_last_empty: bool = False,
) -> tuple[int | None, list[tuple[str, int, int, str]]]:
    """Scan direct child key/value blocks inside a YAML block mapping `[start+1, end)`."""
    child_indent: int | None = initial_indent
    entries: list[tuple[str, int, str]] = []
    seen_keys: set[str] = set()
    last_empty = initial_last_empty

    for i in range(start + 1, end):
        raw = lines[i]
        sc = _strip_comment(raw)
        if not sc.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if min_indent is not None and indent < min_indent:
            if best_effort:
                continue
            raise ValueError(f"inconsistent indentation inside '{context}:' at line {i + 1} in {path}")
        if child_indent is None:
            child_indent = indent
        if indent < child_indent:
            if best_effort:
                continue
            raise ValueError(f"inconsistent indentation inside '{context}:' at line {i + 1} in {path}")
        if indent == child_indent:
            stripped = sc.lstrip(" ")
            if allow_zero_indent_seq and (stripped == "-" or stripped.startswith("- ")):
                if not last_empty:
                    if best_effort:
                        continue
                    raise ValueError(
                        f"unexpected sequence item inside '{context}:' at line {i + 1} in {path}"
                    )
                continue
            if not best_effort and stripped.startswith(("?", "{", "[")):
                raise ValueError(
                    f"cannot {verb} non-block entry inside '{context}:' at line {i + 1} in {path}"
                )
            key, rest = _parse_block_key(stripped)
            if key is None:
                if best_effort:
                    continue
                raise ValueError(
                    f"cannot {verb} unsupported key inside '{context}:' at line {i + 1} in {path}"
                )
            if (
                not best_effort
                and disallow_inline_val
                and rest
                and not (allow_empty_inline_map and rest == "{}")
            ):
                raise ValueError(f"cannot {verb} inline '{key}:' mapping in {path}")
            if unique_keys and key in seen_keys:
                raise ValueError(
                    f"duplicate '{key}:' key inside '{context}:' at line {i + 1} in {path}"
                )
            seen_keys.add(key)
            entries.append((key, i, rest))
            last_empty = not bool(rest)

    blocks: list[tuple[str, int, int, str]] = []
    for idx, (key, st_idx, rest) in enumerate(entries):
        blk_end = entries[idx + 1][1] if idx + 1 < len(entries) else end
        blocks.append((key, st_idx, blk_end, rest))
    return child_indent, blocks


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

    _, g_keys = _scan_mapping_children(
        lines, g_start, g_end, path, context="go2rtc", unique_keys=True
    )
    streams_span: tuple[int, int] | None = None
    for key, st_idx, blk_end, rest in g_keys:
        if key == "streams":
            if rest == "{}":
                return set(), set()
            if rest:
                raise ValueError(f"cannot reconcile inline 'go2rtc.streams:' mapping in {path}")
            streams_span = (st_idx, blk_end)
            break
    if streams_span is None:
        return set(), set()

    _, s_entries = _scan_mapping_children(
        lines, streams_span[0], streams_span[1], path, context="go2rtc.streams", unique_keys=True
    )
    publish_only: set[str] = set()
    external: set[str] = set()
    for name, st_idx, nxt_end, rest in s_entries:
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
    cam_child_indent, entries = _scan_mapping_children(
        lines,
        cam_idx,
        cam_end,
        path,
        context="cameras",
        allow_zero_indent_seq=False,
        unique_keys=True,
        disallow_inline_val=True,
    )
    if cam_child_indent is None:
        return []
    return [(name, start, end, cam_child_indent) for name, start, end, _rest in entries]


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
    _, top_children = _scan_mapping_children(
        lines, start, end, path, context=name, allow_zero_indent_seq=False
    )
    ff_span: tuple[int, int] | None = None
    for key, st_idx, blk_end, rest in top_children:
        if key == "ffmpeg":
            if ff_span is not None:
                raise ValueError(f"duplicate 'ffmpeg:' key under '{name}:' in {path}")
            if rest == "{}":
                return []
            if rest:
                raise ValueError(f"cannot reconcile inline 'ffmpeg:' mapping under '{name}:' in {path}")
            ff_span = (st_idx, blk_end)
    if ff_span is None:
        return []

    ff_indent, ff_children = _scan_mapping_children(
        lines, ff_span[0], ff_span[1], path, context=f"{name}.ffmpeg"
    )
    in_span: tuple[int, int, int] | None = None
    for key, st_idx, blk_end, rest in ff_children:
        if key == "inputs":
            if in_span is not None:
                raise ValueError(f"duplicate 'inputs:' key under '{name}.ffmpeg:' in {path}")
            if rest == "[]":
                return []
            if rest:
                raise ValueError(
                    f"cannot reconcile inline 'inputs:' sequence under '{name}.ffmpeg:' in {path}"
                )
            assert ff_indent is not None
            in_span = (st_idx, blk_end, ff_indent)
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
            _ensure_single_line_scalar(
                lines, line_idx, it_end, p_indent, f"'path:' in '{name}.ffmpeg.inputs'", path
            )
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

        item_prop_indent, item_children = _scan_mapping_children(
            lines,
            it_line,
            it_end,
            path,
            context=f"{name}.ffmpeg.inputs",
            min_indent=it_indent + 1,
            initial_indent=prop_indent,
            initial_last_empty=last_prop_empty,
        )
        for key, line_idx, _blk_end, rest in item_children:
            if key == "path":
                assert item_prop_indent is not None
                paths.append(_extract_path(rest, line_idx, item_prop_indent))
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
    child_indent, children = _scan_mapping_children(
        lines, start, end, path, context=name, allow_zero_indent_seq=False
    )
    enabled_indices: list[int] = []
    for key, i, _blk_end, rest in children:
        if key == "enabled":
            if not rest or rest[0] in "|>{[&*!":
                raise ValueError(
                    f"cannot reconcile block scalar or non-scalar 'enabled:' under '{name}:' in {path}"
                )
            assert child_indent is not None
            _ensure_single_line_scalar(
                lines, i, end, child_indent, f"'enabled:' value under '{name}:'", path
            )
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


def disable_internal_cameras_in_yaml(
    path: pathlib.Path, *, dry_run: bool = False
) -> tuple[bool, list[str]]:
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
        eidx, child_indent, is_truthy, _val, comment = inspected[name]
        assert child_indent is not None
        if eidx is not None:
            if is_truthy:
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

    if not dry_run:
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
    lines: list[str], start: int, end: int, path: pathlib.Path
) -> tuple[int, int] | None:
    """Best-effort extraction of integer `cameras.<name>.detect.{width,height}` values."""
    _, top_children = _scan_mapping_children(
        lines, start, end, path, context="camera", best_effort=True
    )
    det_span: tuple[int, int] | None = None
    for key, st_idx, blk_end, rest in top_children:
        if key == "detect" and not rest:
            det_span = (st_idx, blk_end)
            break
    if det_span is None:
        return None
    _, det_children = _scan_mapping_children(
        lines, det_span[0], det_span[1], path, context="detect", best_effort=True
    )
    det_w: int | None = None
    det_h: int | None = None
    for key, _st_idx, _blk_end, rest in det_children:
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
        dims = _camera_detect_dimensions(lines, span[0], span[1], path)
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

    _, det_entries = _scan_mapping_children(
        lines,
        d_start,
        d_end,
        path,
        context="detectors",
        verb="inspect",
        allow_zero_indent_seq=False,
        unique_keys=True,
        disallow_inline_val=True,
        allow_empty_inline_map=True,
    )
    if not det_entries:
        return "unknown"

    found: set[str] = set()
    for det_name, st_idx, nxt_end, rest in det_entries:
        if rest == "{}":
            found.add("tpu" if det_name.lower() == "tensor_tpu" else "unknown")
            continue
        prop_indent, props = _scan_mapping_children(
            lines,
            st_idx,
            nxt_end,
            path,
            context=f"detectors.{det_name}",
            verb="inspect",
            allow_zero_indent_seq=True,
        )
        det_type = ""
        det_endpoint = ""
        for pkey, j, _p_end, prest in props:
            if pkey in ("type", "endpoint"):
                if not prest or prest[0] in "|>{[&*!":
                    raise ValueError(
                        f"unsupported '{pkey}:' value inside 'detectors.{det_name}:' at line {j + 1} in {path}"
                    )
                assert prop_indent is not None
                _ensure_single_line_scalar(
                    lines, j, nxt_end, prop_indent, f"'{pkey}:' inside 'detectors.{det_name}:'", path
                )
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

    child_indent, children = _scan_mapping_children(
        lines, m_start, m_end, path, context="model", verb="inspect", allow_zero_indent_seq=True
    )
    for key, i, _blk_end, rest in children:
        if key == "path":
            if not rest:
                return False
            if rest[0] in "|>{[&*!":
                raise ValueError(f"unsupported 'model.path:' value at line {i + 1} in {path}")
            assert child_indent is not None
            _ensure_single_line_scalar(lines, i, m_end, child_indent, "'model.path:'", path)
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
    # anchors, and multiline lists are handled accurately; fail closed on invalid YAML.
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        yaml = None

    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"failed to parse YAML in {path}: {exc}") from exc
        if isinstance(doc, dict):
            for section in ("ffmpeg", "cameras"):
                if _node_has_v4l2m2m_hwaccel(doc.get(section)):
                    return True
        return False

    # Pure-stdlib fallback when PyYAML is unavailable: scope to `ffmpeg`/`cameras` sections
    # and inspect `hwaccel_args:` only in genuine block or flow key positions.
    hwaccel_block_re = re.compile(
        r"^(?P<prefix>\s*(?:-\s+)*)(?:\"hwaccel_args\"|'hwaccel_args'|hwaccel_args)\s*:(?P<rest>.*)$"
    )
    hwaccel_flow_key_re = re.compile(r"""^(?:"hwaccel_args"|'hwaccel_args'|hwaccel_args)\s*:""")
    block_scalar_re = re.compile(r"^[|>](?:[+-][1-9]?|[1-9][+-]?)?\s*$")

    def _scan_flow(
        line: str,
        *,
        stack: list[str] | None = None,
        in_sq: bool = False,
        in_dq: bool = False,
        stop_top_delim: bool = False,
        stop_bracket_zero: bool = False,
        collect_hwaccel: list[str] | None = None,
    ) -> tuple[str, list[str], bool, bool]:
        """Unified quote/escape/container-stack scanner for YAML flow values, lists, and key lookup."""
        st = list(stack) if stack else []
        esc = False
        n = len(line)
        idx = 0
        expect_key = bool(st) and st[-1] == "{" and not in_sq and not in_dq
        while idx < n:
            ch = line[idx]
            if esc:
                esc = False
                idx += 1
                continue
            if in_dq:
                if ch == "\\":
                    esc = True
                elif ch == '"':
                    in_dq = False
                idx += 1
                continue
            if in_sq:
                if ch == "'":
                    if idx + 1 < n and line[idx + 1] == "'":
                        idx += 2
                        continue
                    in_sq = False
                idx += 1
                continue
            if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                return line[:idx], st, False, False
            if collect_hwaccel is not None and expect_key and not ch.isspace():
                m_fk = hwaccel_flow_key_re.match(line[idx:])
                if m_fk is not None:
                    collect_hwaccel.append(line[idx + m_fk.end() :])
                    expect_key = False
                    idx += m_fk.end()
                    continue
                if ch not in "{},":
                    expect_key = False
            if ch == '"' and (idx == 0 or line[idx - 1].isspace() or line[idx - 1] in ":,[{"):
                in_dq = True
            elif ch == "'" and (idx == 0 or line[idx - 1].isspace() or line[idx - 1] in ":,[{"):
                in_sq = True
            elif ch == "[":
                st.append("[")
                expect_key = False
            elif ch == "]":
                if stop_top_delim and not st:
                    return line[:idx], st, False, False
                if st and st[-1] == "[":
                    st.pop()
                if stop_bracket_zero and not st:
                    return line[: idx + 1], [], False, False
                expect_key = False
            elif ch == "{":
                st.append("{")
                expect_key = True
            elif ch == "}":
                if stop_top_delim and not st:
                    return line[:idx], st, False, False
                if st and st[-1] == "{":
                    st.pop()
                expect_key = False
            elif ch == ",":
                if stop_top_delim and not st:
                    return line[:idx], st, False, False
                if st and st[-1] == "{":
                    expect_key = True
            idx += 1
        return line, st, in_sq, in_dq

    def _check_flow_rest(rest_raw: str, line_idx: int) -> bool:
        s = rest_raw.strip()
        if s.startswith("["):
            seg, list_stack, list_sq, list_dq = _scan_flow(s, stop_bracket_zero=True)
            if V4L2M2M_HWACCEL_RE.search(seg):
                return True
            for k in range(line_idx + 1, len(lines)):
                if not list_stack:
                    break
                seg, list_stack, list_sq, list_dq = _scan_flow(
                    lines[k], stack=list_stack, in_sq=list_sq, in_dq=list_dq, stop_bracket_zero=True
                )
                if V4L2M2M_HWACCEL_RE.search(seg):
                    return True
            return False
        val_slice, *_ = _scan_flow(s, stop_top_delim=True)
        return bool(V4L2M2M_HWACCEL_RE.search(val_slice))

    lines = text.splitlines()
    top_section: str | None = None
    flow_stack: list[str] = []
    flow_sq = False
    flow_dq = False
    skip_block_indent: int | None = None

    for i, raw in enumerate(lines):
        sc = _strip_comment(raw)
        stripped = sc.strip()
        if not stripped:
            continue
        indent = len(raw) - len(raw.lstrip(" "))

        if skip_block_indent is not None:
            if indent > skip_block_indent:
                continue
            skip_block_indent = None

        if not flow_stack and not flow_sq and not flow_dq:
            if stripped in ("---", "..."):
                top_section = None
                continue
            if indent == 0:
                tkey, _trest = _parse_block_key(stripped)
                if tkey is not None:
                    top_section = tkey
                elif stripped.startswith("{"):
                    top_section = None
                else:
                    top_section = ""

        in_target_section = top_section in ("ffmpeg", "cameras")

        if in_target_section and not flow_stack and not flow_sq and not flow_dq:
            m_blk = hwaccel_block_re.match(sc)
            if m_blk is not None:
                key_indent = len(m_blk.group("prefix"))
                rest = m_blk.group("rest").strip()
                if rest:
                    if rest.startswith("["):
                        if _check_flow_rest(rest, i):
                            return True
                    elif V4L2M2M_HWACCEL_RE.search(rest):
                        return True
                    elif block_scalar_re.match(rest):
                        for k in range(i + 1, len(lines)):
                            raw_k = lines[k]
                            if not raw_k.strip():
                                continue
                            if len(raw_k) - len(raw_k.lstrip(" ")) <= key_indent:
                                break
                            if V4L2M2M_HWACCEL_RE.search(raw_k):
                                return True
                else:
                    for k in range(i + 1, len(lines)):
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
            else:
                # Track non-hwaccel_args block scalars so literal text inside them is not scanned.
                _k, _r = _parse_block_key(re.sub(r"^(?:-\s+)+", "", stripped))
                if _k is not None and _k != "hwaccel_args" and block_scalar_re.match(_r):
                    skip_block_indent = indent

        flow_hits: list[str] = []
        _, flow_stack, flow_sq, flow_dq = _scan_flow(
            raw,
            stack=flow_stack,
            in_sq=flow_sq,
            in_dq=flow_dq,
            collect_hwaccel=flow_hits if in_target_section else None,
        )
        for rest_tail in flow_hits:
            if _check_flow_rest(rest_tail, i):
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

    sp_chk_foc = sub.add_parser(
        "check-focus",
        help="Validate --focus-distance syntax and print its kind ('auto', 'scalar', or 'per').",
    )
    sp_chk_foc.add_argument("--focus-distance", required=True)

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
    sp_dis.add_argument("--dry-run", action="store_true", help="Validate without modifying config.yml.")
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
        if args.cmd == "check-focus":
            kind, _ = parse_focus_distance_value(args.focus_distance, allow_aliases=True)
            print("per" if kind == "map" else kind)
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
        if args.cmd == "inspect-detector":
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
            changed, disabled = disable_internal_cameras_in_yaml(args.config, dry_run=args.dry_run)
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
