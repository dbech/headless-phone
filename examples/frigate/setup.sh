#!/usr/bin/env bash
# Deploy Frigate NVR on headless-phone:
#   - Pixel 6 / 6 Pro (GS101): Google Tensor Edge TPU (/dev/abrolhos) via Frigate's
#     built-in ZMQ detector + 1-2 internal cameras via camera-ctl + Exynos MFC H.264 (/dev/video7)
#   - Pixel 10 Pro Fold (rango / Tensor G5): Google Tensor G5 Edge TPU (Buenos,
#     /dev/edgetpu-soc or /dev/buenos) via Frigate's ZMQ detector + 1-2 internal
#     cameras via camera-ctl + Chips&Media WAVE6 VPU H.264 (/dev/vpu)
#   - Mainline Qualcomm devices (e.g. Pixel 4 / flame SM8150, Sony Xperia 1 IV / pdx223):
#     external LAN RTSP cameras with Frigate's built-in multi-core CPU or ONNX detector
#     (plus automatic Qualcomm Venus 5.4 V4L2 M2M hardware decode on flame)
#
# Usage:
#   sudo bash examples/frigate/setup.sh --cameras LIST [options]
#   sudo bash examples/frigate/setup.sh --no-camera [--rtsp-camera NAME=URL ...] [options]
#   sudo bash examples/frigate/setup.sh --teardown
#
# Camera selection (required on Pixel GS101 / Tensor G5 unless --teardown; other devices default to --no-camera):
#   --cameras LIST    1 or 2 comma-separated Pixel internal cameras (aliases, raw specs, or name=spec):
#                       Aliases (Pixel GS101 & Pixel 10 Pro Fold):
#                         ultrawide (0.3), telephoto/tele (0.4), wide (0.2),
#                         rear (0), front (1)
#                       Additional Pixel 10 Pro Fold (rango) foldable front aliases:
#                         front_outer/outer_front (1.5), front_inner/inner_front (1.6)
#                       Valid 2-camera pairs (ISP supports 2 concurrent sensors):
#                         ultrawide,telephoto  | wide,ultrawide | wide,telephoto | rear,front
#                       Custom names:
#                         --cameras yard=ultrawide,gate=telephoto
#   --camera SPEC     Single-camera shorthand for --cameras SPEC
#   --no-camera       Skip internal camera publisher (external LAN RTSP cameras only)
#   --rtsp-camera S   External RTSP camera as NAME=rtsp://... (repeatable; rendered into config.yml)
#
# Detector options:
#   --detector MODE   Detector backend: auto (default: tpu if Tensor Edge TPU present, else cpu),
#                     tpu, cpu, or onnx
#   --cpu-threads N   CPU detector thread count 1..32 (default: 4; used with --detector cpu)
#   --onnx-model-path P Container path to ONNX model (e.g. /config/model_cache/yolov9-t-320.onnx);
#                     required for auto-starting Frigate with --detector onnx unless config.yml
#                     already defines model.path
#   --onnx-model-type T ONNX model_type (default: yolo-generic; used with --detector onnx)
#   --onnx-width W    ONNX model input width 32..4096 (default: 320; used with --detector onnx)
#   --onnx-height H   ONNX model input height 32..4096 (default: 320; used with --detector onnx)
#   --power-state N   Tensor Edge TPU DVFS power state 0..7 (default: 6; TPU mode only)
#   --hwaccel MODE    FFmpeg hardware decode: auto (default: v4l2m2m-h264 when Qualcomm Venus
#                     decoder is present, else none), none, v4l2m2m-h264, or v4l2m2m-hevc
#
# Pixel internal camera options:
#   --width W         Camera capture width (default: 1600)
#   --height H        Camera capture height (default: 1200)
#   --detect-width W  Frigate detect width (default: auto 960x720 at 1600x1200; <= --width;
#                     requires --force-config if config.yml already exists)
#   --detect-height H Frigate detect height (default: auto aspect-preserving; <= --height)
#   --fps F           Camera capture & HW H.264 encode FPS (default: 10; Exynos MFC or WAVE6 VPU)
#   --bitrate BPS     HW H.264 bitrate in bps per stream (default: 3000000; Exynos MFC or WAVE6 VPU)
#   --night-mode M    Color night-vision AE: off (default), auto, or on
#   --max-exposure-ms N Max shutter ms in night mode 33..500 (default: 200)
#   --max-iso N       Max sensor ISO in night mode 400..10000 (default: 4800)
#   --night-target-luma N Target mean luma in night mode 20..180 (default: 75)
#   --ev-comp N       HAL AE bias in 1/6 EV steps -24..24 (default: 0)
#   --focus-distance V Optional focus control: diopters 0 or 0.000001..15.0, 'auto',
#                      or per-camera 'CAM=D|auto,...' using aliases, custom names, or HAL specs
#                      (e.g. 'telephoto=0.5,wide=auto' or '0.4=0.5,0.2=auto')
#
# Other options:
#   --force-config    Overwrite existing /var/lib/headless-frigate/config/config.yml
#   --teardown        Stop and remove Frigate container + host systemd services

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_LIB="/usr/local/lib/headless-frigate"
STATE_DIR="/var/lib/headless-frigate"

CAMERAS_SPEC=""
HAS_CAMERA_FLAG="0"
SINGLE_CAMERA_ONLY="0"
HAS_NO_CAMERA_FLAG="0"
RTSP_CAMERAS=()
RTSP_RENDER_ARGS=()
DETECTOR_MODE="auto"
DETECTOR=""
HWACCEL_MODE="auto"
HWACCEL="none"
HAS_HWACCEL_FLAG="0"
V4L2_DECODER_DEV=""
CPU_THREADS="4"
ONNX_MODEL_PATH=""
ONNX_MODEL_TYPE="yolo-generic"
ONNX_WIDTH="320"
ONNX_HEIGHT="320"
HAS_ONNX_MODEL_OPT="0"
SKIP_DOCKER_START="0"
WIDTH="1600"
HEIGHT="1200"
DETECT_WIDTH=""
DETECT_HEIGHT=""
FPS="10"
BITRATE="3000000"
NIGHT_MODE="off"
MAX_EXPOSURE_MS="200"
MAX_ISO="4800"
NIGHT_TARGET_LUMA="75"
EV_COMP="0"
FOCUS_DISTANCE=""
RESOLVED_FOCUS_DISTANCE=""
IS_PER_CAMERA_FOCUS="0"
HAS_EXPOSURE_FOCUS_FLAG="0"
POWER_STATE="6"
FORCE_CONFIG="0"
DO_TEARDOWN="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --cameras)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: $1 requires a value" >&2
        exit 2
      fi
      if [[ "${HAS_CAMERA_FLAG}" == "1" ]]; then
        echo "ERROR: specify only one of --cameras or --camera" >&2
        exit 2
      fi
      CAMERAS_SPEC="$2"
      HAS_CAMERA_FLAG="1"
      shift 2
      ;;
    --camera)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: $1 requires a value" >&2
        exit 2
      fi
      if [[ "${HAS_CAMERA_FLAG}" == "1" ]]; then
        echo "ERROR: specify only one of --cameras or --camera" >&2
        exit 2
      fi
      CAMERAS_SPEC="$2"
      HAS_CAMERA_FLAG="1"
      SINGLE_CAMERA_ONLY="1"
      shift 2
      ;;
    --width)        WIDTH="${2:?--width requires a value}"; shift 2 ;;
    --height)       HEIGHT="${2:?--height requires a value}"; shift 2 ;;
    --detect-width)  DETECT_WIDTH="${2:?--detect-width requires a value}"; shift 2 ;;
    --detect-height) DETECT_HEIGHT="${2:?--detect-height requires a value}"; shift 2 ;;
    --fps)          FPS="${2:?--fps requires a value}"; shift 2 ;;
    --bitrate)           BITRATE="${2:?--bitrate requires a value}"; shift 2 ;;
    --night-mode)        NIGHT_MODE="${2:?--night-mode requires a value}"; HAS_EXPOSURE_FOCUS_FLAG="1"; shift 2 ;;
    --max-exposure-ms)   MAX_EXPOSURE_MS="${2:?--max-exposure-ms requires a value}"; HAS_EXPOSURE_FOCUS_FLAG="1"; shift 2 ;;
    --max-iso)           MAX_ISO="${2:?--max-iso requires a value}"; HAS_EXPOSURE_FOCUS_FLAG="1"; shift 2 ;;
    --night-target-luma) NIGHT_TARGET_LUMA="${2:?--night-target-luma requires a value}"; HAS_EXPOSURE_FOCUS_FLAG="1"; shift 2 ;;
    --ev-comp)           EV_COMP="${2:?--ev-comp requires a value}"; HAS_EXPOSURE_FOCUS_FLAG="1"; shift 2 ;;
    --focus-distance)    FOCUS_DISTANCE="${2:?--focus-distance requires a value}"; shift 2 ;;
    --power-state)       POWER_STATE="${2:?--power-state requires a value}"; shift 2 ;;
    --detector)          DETECTOR_MODE="${2:?--detector requires a value}"; shift 2 ;;
    --hwaccel)           HWACCEL_MODE="${2:?--hwaccel requires a value}"; HAS_HWACCEL_FLAG="1"; shift 2 ;;
    --cpu-threads)       CPU_THREADS="${2:?--cpu-threads requires a value}"; shift 2 ;;
    --onnx-model-path)   ONNX_MODEL_PATH="${2:?--onnx-model-path requires a value}"; HAS_ONNX_MODEL_OPT="1"; shift 2 ;;
    --onnx-model-type)   ONNX_MODEL_TYPE="${2:?--onnx-model-type requires a value}"; HAS_ONNX_MODEL_OPT="1"; shift 2 ;;
    --onnx-width)        ONNX_WIDTH="${2:?--onnx-width requires a value}"; HAS_ONNX_MODEL_OPT="1"; shift 2 ;;
    --onnx-height)       ONNX_HEIGHT="${2:?--onnx-height requires a value}"; HAS_ONNX_MODEL_OPT="1"; shift 2 ;;
    --rtsp-camera)       RTSP_CAMERAS+=("${2:?--rtsp-camera requires a value}"); shift 2 ;;
    --no-camera)    HAS_NO_CAMERA_FLAG="1"; shift ;;
    --force-config) FORCE_CONFIG="1"; shift ;;
    --teardown)     DO_TEARDOWN="1"; shift ;;
    -h|--help)
      awk 'NR>1 { if (/^#/) print; else exit }' "$0"
      exit 0
      ;;
    *)
      echo "ERROR: unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: run with sudo (required for systemd, Docker, and hardware device setup)" >&2
  exit 1
fi

cleanup_retained_legacy_frigate_clis() {
  # Remove pre-rename Frigate dependency CLIs temporarily preserved by os-upgrade
  # once no unmasked legacy headless-frigate-*.service units remain installed.
  local unit
  for unit in headless-frigate-tpu.service headless-frigate-camera.service; do
    if [[ -e "/etc/systemd/system/${unit}" ]]; then
      if [[ -L "/etc/systemd/system/${unit}" && "$(readlink "/etc/systemd/system/${unit}" 2>/dev/null || true)" == "/dev/null" ]]; then
        continue
      fi
      return 0
    fi
  done
  python3 - <<'PY' || true
import json
import pathlib

manifest_path = pathlib.Path("/var/lib/headless-phone/installed-system-manifest.json")
if not manifest_path.is_file():
    raise SystemExit(0)
try:
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError):
    raise SystemExit(0)
tracked = {
    item["path"]
    for item in doc.get("files", [])
    if isinstance(item, dict) and isinstance(item.get("path"), str)
}
pairs = (
    ("/usr/local/bin/headless-tpu.py", "/usr/local/bin/tpu-ctl"),
    ("/usr/local/bin/headless-camera.py", "/usr/local/bin/camera-ctl"),
    ("/usr/local/bin/headless-mfc-encode.py", "/usr/local/bin/mfc-encode"),
    ("/usr/local/sbin/headless-mount-vendor.py", "/usr/local/sbin/mount-vendor"),
)
removed = []
for legacy_str, modern_str in pairs:
    if legacy_str in tracked:
        continue
    legacy = pathlib.Path(legacy_str)
    modern = pathlib.Path(modern_str)
    if (legacy.is_file() or legacy.is_symlink()) and modern.is_file():
        try:
            legacy.unlink()
            removed.append(legacy_str)
        except OSError:
            pass
if removed:
    print("Removed retained legacy Frigate CLI(s): " + ", ".join(removed))
PY
}

HWACCEL_COMPOSE="${STATE_DIR}/docker-compose.hwaccel.yml"
LEGACY_HWACCEL_OVERRIDE="${STATE_DIR}/docker-compose.override.yml"

is_unmodified_legacy_hwaccel_override() {
  local path="${1}"
  local active_dev="${V4L2_DECODER_DEV:-}"
  [[ -f "${path}" && ! -L "${path}" ]] || return 1
  python3 - "${path}" "${active_dev}" <<'PY'
import pathlib, re, sys
text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
allowed_devs = {"/dev/qcom-venus-decoder"}
if sys.argv[2]:
    allowed_devs.add(sys.argv[2])
dev_alt = "|".join(re.escape(d) for d in sorted(allowed_devs))
pattern = re.compile(
    r"\A# Auto-generated by examples/frigate/setup\.sh for hardware V4L2 M2M video decode \((?:v4l2m2m-h264|v4l2m2m-hevc)\)\.\r?\n"
    r"services:\r?\n"
    r"  frigate:\r?\n"
    r"    devices:\r?\n"
    rf"      - (?:{dev_alt}):/dev/video10\r?\n\Z"
)
sys.exit(0 if pattern.fullmatch(text) else 1)
PY
}

cleanup_legacy_hwaccel_override() {
  if is_unmodified_legacy_hwaccel_override "${LEGACY_HWACCEL_OVERRIDE}"; then
    rm -f "${LEGACY_HWACCEL_OVERRIDE}"
  elif [[ -f "${LEGACY_HWACCEL_OVERRIDE}" ]] && head -n 1 "${LEGACY_HWACCEL_OVERRIDE}" 2>/dev/null | grep -q '^# Auto-generated by examples/frigate/setup.sh'; then
    echo "NOTE: Preserving customized ${LEGACY_HWACCEL_OVERRIDE} (not removing edited legacy override)." >&2
  fi
}

if [[ "${DO_TEARDOWN}" == "1" ]]; then
  echo "=== Stopping Frigate NVR and host accelerator services ==="
  systemctl disable --now frigate-camera.service 2>/dev/null || true
  systemctl disable --now frigate-tpu.service 2>/dev/null || true
  systemctl disable --now headless-frigate-camera.service 2>/dev/null || true
  systemctl disable --now headless-frigate-tpu.service 2>/dev/null || true
  if [[ -f "${STATE_DIR}/docker-compose.yml" ]]; then
    TEARDOWN_COMPOSE_ARGS=(-f "${STATE_DIR}/docker-compose.yml")
    if [[ -f "${HWACCEL_COMPOSE}" ]]; then
      TEARDOWN_COMPOSE_ARGS+=(-f "${HWACCEL_COMPOSE}")
    fi
    if [[ -f "${LEGACY_HWACCEL_OVERRIDE}" ]]; then
      TEARDOWN_COMPOSE_ARGS+=(-f "${LEGACY_HWACCEL_OVERRIDE}")
    fi
    docker compose "${TEARDOWN_COMPOSE_ARGS[@]}" down 2>/dev/null || true
  fi
  rm -f "${HWACCEL_COMPOSE}"
  cleanup_legacy_hwaccel_override
  rm -f /etc/systemd/system/frigate-camera.service /etc/systemd/system/frigate-tpu.service \
        /etc/systemd/system/headless-frigate-camera.service /etc/systemd/system/headless-frigate-tpu.service
  systemctl daemon-reload
  rm -rf "${INSTALL_LIB}"
  cleanup_retained_legacy_frigate_clis
  echo "Stopped services and removed systemd units. Media/config preserved under ${STATE_DIR}."
  exit 0
fi

# Auto-detect Google Tensor Edge TPU (GS101 /dev/abrolhos or Tensor G5 Buenos
# /dev/edgetpu-soc, /dev/buenos) and Pixel internal camera ISP + hardware H.264
# encoder (GS101 Exynos MFC /dev/video7 or Tensor G5 WAVE6 VPU /dev/vpu).
if [[ "${HEADLESS_FRIGATE_FORCE_GS101_TPU:-}" == "0" || "${HEADLESS_FRIGATE_FORCE_GS101_TPU:-}" == "1" ]]; then
  HAS_TENSOR_TPU="${HEADLESS_FRIGATE_FORCE_GS101_TPU}"
elif [[ ( -c /dev/abrolhos || -c /dev/edgetpu-soc || -c /dev/buenos ) && -x /usr/local/lib/headless-tpu/headless-tpu-worker ]]; then
  HAS_TENSOR_TPU="1"
else
  HAS_TENSOR_TPU="0"
fi

if [[ "${HEADLESS_FRIGATE_FORCE_GS101_CAMERA:-}" == "0" || "${HEADLESS_FRIGATE_FORCE_GS101_CAMERA:-}" == "1" ]]; then
  HAS_GS101_CAMERA="${HEADLESS_FRIGATE_FORCE_GS101_CAMERA}"
elif [[ -x /usr/local/lib/headless-camera/headless-camera-worker ]] && \
     { [[ -c /dev/video7 ]] || [[ -c /dev/vpu && -x /usr/local/lib/headless-vpu/headless-vpu-worker ]]; }; then
  HAS_GS101_CAMERA="1"
else
  HAS_GS101_CAMERA="0"
fi

if [[ "${HAS_CAMERA_FLAG}" == "1" && "${HAS_NO_CAMERA_FLAG}" == "1" ]]; then
  echo "ERROR: cannot combine --cameras/--camera with --no-camera" >&2
  exit 2
fi

HOST_DEVICE=""
HOST_SOC=""
DEVICE_FILE="${HEADLESS_DEVICE_FILE:-/etc/headless-phone/device}"
DEVICE_CONF="${HEADLESS_DEVICE_CONF:-/etc/headless-phone/device.conf}"
if [[ -r "${DEVICE_FILE}" ]]; then
  HOST_DEVICE="$(tr -d '[:space:]' < "${DEVICE_FILE}")"
fi
if [[ -r "${DEVICE_CONF}" ]]; then
  while IFS='=' read -r k v; do
    v="${v%\"}"
    v="${v#\"}"
    v="${v%\'}"
    v="${v#\'}"
    case "${k}" in
      DEVICE_CODENAME|DEVICE) [[ -z "${HOST_DEVICE}" ]] && HOST_DEVICE="${v}" ;;
      DEVICE_SOC) HOST_SOC="${v}" ;;
    esac
  done < "${DEVICE_CONF}"
fi

ENABLE_CAMERA="1"
if [[ "${HAS_CAMERA_FLAG}" == "1" ]]; then
  if [[ "${HAS_GS101_CAMERA}" != "1" ]]; then
    echo "ERROR: internal camera ISP capture (--cameras/--camera) requires Pixel camera + HW H.264 encoder hardware (/usr/local/lib/headless-camera/headless-camera-worker and either /dev/video7 or /dev/vpu + /usr/local/lib/headless-vpu/headless-vpu-worker)." >&2
    echo "On this device, run with --no-camera and external LAN RTSP cameras (e.g. --no-camera --rtsp-camera front=rtsp://...)." >&2
    exit 2
  fi
elif [[ "${HAS_NO_CAMERA_FLAG}" == "1" ]]; then
  ENABLE_CAMERA="0"
elif [[ "${HAS_GS101_CAMERA}" == "0" ]]; then
  ENABLE_CAMERA="0"
  echo "No Pixel internal camera ISP + HW H.264 encoder detected; automatically enabling --no-camera mode (external RTSP cameras)."
elif [[ "${#RTSP_CAMERAS[@]}" -gt 0 ]]; then
  ENABLE_CAMERA="0"
  echo "External --rtsp-camera specified without --cameras; enabling --no-camera mode."
else
  cat >&2 <<'EOF'
ERROR: choose which camera(s) to configure (or pass --no-camera for external RTSP only).

Inspect the sensors on this phone:
  sudo camera-ctl setup && sudo camera-ctl list-cameras

Examples:
  # Rear Ultrawide + Rear Telephoto simultaneously (Pixel 6 Pro):
  sudo bash examples/frigate/setup.sh --cameras ultrawide,telephoto

  # Rear + Front simultaneously (Pixel 6 / 6 Pro):
  sudo bash examples/frigate/setup.sh --cameras rear,front

  # Single front camera (Pixel 6 / 6 Pro):
  sudo bash examples/frigate/setup.sh --cameras front

  # External LAN RTSP cameras only (TPU on GS101 & Tensor G5 rango; multi-core CPU/ONNX on mainline):
  sudo bash examples/frigate/setup.sh --no-camera
EOF
  exit 2
fi
normalize_uint() {
  local raw="$1"
  if [[ ! "${raw}" =~ ^[0-9]+$ ]]; then
    return 1
  fi
  local stripped="${raw#"${raw%%[!0]*}"}"
  if [[ -z "${stripped}" ]]; then
    stripped="0"
  fi
  if (( ${#stripped} > 10 )); then
    return 1
  fi
  printf '%s\n' "${stripped}"
}

normalize_int() {
  local raw="$1"
  if [[ ! "${raw}" =~ ^-?[0-9]+$ ]]; then
    return 1
  fi
  local sign=""
  local body="${raw}"
  if [[ "${body}" == -* ]]; then
    sign="-"
    body="${body#-}"
  fi
  local stripped="${body#"${body%%[!0]*}"}"
  if [[ -z "${stripped}" ]]; then
    printf '0\n'
    return 0
  fi
  if (( ${#stripped} > 10 )); then
    return 1
  fi
  printf '%s%s\n' "${sign}" "${stripped}"
}

# Normalize integer options to canonical base-10 before range checks and systemd forwarding
# so leading zeros (e.g. --power-state 06 or --max-exposure-ms 0700) are never parsed as octal.
for opt_var in \
  "width:WIDTH" \
  "height:HEIGHT" \
  "fps:FPS" \
  "bitrate:BITRATE" \
  "max-exposure-ms:MAX_EXPOSURE_MS" \
  "max-iso:MAX_ISO" \
  "night-target-luma:NIGHT_TARGET_LUMA" \
  "power-state:POWER_STATE" \
  "cpu-threads:CPU_THREADS" \
  "onnx-width:ONNX_WIDTH" \
  "onnx-height:ONNX_HEIGHT"; do
  opt_name="${opt_var%%:*}"
  var_name="${opt_var#*:}"
  raw_val="${!var_name}"
  if ! norm_val="$(normalize_uint "${raw_val}")"; then
    echo "ERROR: --${opt_name} must be a non-negative integer (got '${raw_val}')" >&2
    exit 2
  fi
  printf -v "${var_name}" '%s' "${norm_val}"
done
if ! norm_ev="$(normalize_int "${EV_COMP}")" || (( norm_ev < -24 || norm_ev > 24 )); then
  echo "ERROR: --ev-comp must be an integer -24..24 (got '${EV_COMP}')" >&2
  exit 2
fi
EV_COMP="${norm_ev}"
if (( MAX_EXPOSURE_MS < 33 || MAX_EXPOSURE_MS > 500 )); then
  echo "ERROR: --max-exposure-ms must be 33..500 (got ${MAX_EXPOSURE_MS})" >&2
  exit 2
fi
if (( MAX_ISO < 400 || MAX_ISO > 10000 )); then
  echo "ERROR: --max-iso must be 400..10000 (got ${MAX_ISO})" >&2
  exit 2
fi
if (( NIGHT_TARGET_LUMA < 20 || NIGHT_TARGET_LUMA > 180 )); then
  echo "ERROR: --night-target-luma must be 20..180 (got ${NIGHT_TARGET_LUMA})" >&2
  exit 2
fi
if (( WIDTH < 160 || WIDTH > 4096 || (WIDTH % 2) != 0 || HEIGHT < 120 || HEIGHT > 3072 || (HEIGHT % 2) != 0 )); then
  echo "ERROR: --width/--height must be even integers within 160x120..4096x3072 (got ${WIDTH}x${HEIGHT})" >&2
  exit 2
fi
if [[ "${ENABLE_CAMERA}" == "0" && (-n "${DETECT_WIDTH}" || -n "${DETECT_HEIGHT}") ]]; then
  echo "ERROR: --detect-width/--detect-height cannot be combined with --no-camera" >&2
  exit 2
fi
if [[ (-n "${DETECT_WIDTH}" && -z "${DETECT_HEIGHT}") || (-z "${DETECT_WIDTH}" && -n "${DETECT_HEIGHT}") ]]; then
  echo "ERROR: --detect-width and --detect-height must be specified together" >&2
  exit 2
fi
if [[ -n "${DETECT_WIDTH}" ]]; then
  if ! norm_dw="$(normalize_uint "${DETECT_WIDTH}")"; then
    echo "ERROR: --detect-width must be a non-negative integer (got '${DETECT_WIDTH}')" >&2
    exit 2
  fi
  if ! norm_dh="$(normalize_uint "${DETECT_HEIGHT}")"; then
    echo "ERROR: --detect-height must be a non-negative integer (got '${DETECT_HEIGHT}')" >&2
    exit 2
  fi
  DETECT_WIDTH="${norm_dw}"
  DETECT_HEIGHT="${norm_dh}"
  if (( DETECT_WIDTH < 160 || DETECT_WIDTH > 4096 || (DETECT_WIDTH % 2) != 0 || DETECT_HEIGHT < 120 || DETECT_HEIGHT > 3072 || (DETECT_HEIGHT % 2) != 0 )); then
    echo "ERROR: --detect-width/--detect-height must be even integers within 160x120..4096x3072 (got ${DETECT_WIDTH}x${DETECT_HEIGHT})" >&2
    exit 2
  fi
  if (( DETECT_WIDTH > WIDTH || DETECT_HEIGHT > HEIGHT )); then
    echo "ERROR: --detect-width/--detect-height (${DETECT_WIDTH}x${DETECT_HEIGHT}) cannot exceed capture --width/--height (${WIDTH}x${HEIGHT})" >&2
    exit 2
  fi
  aspect_diff=$(( DETECT_WIDTH * HEIGHT - DETECT_HEIGHT * WIDTH ))
  if (( aspect_diff < 0 )); then
    aspect_diff=$(( -aspect_diff ))
  fi
  if (( aspect_diff * 100 > 5 * DETECT_HEIGHT * WIDTH )); then
    echo "WARNING: --detect-width/--detect-height (${DETECT_WIDTH}x${DETECT_HEIGHT}) aspect ratio differs from capture --width/--height (${WIDTH}x${HEIGHT}); Frigate will stretch detection frames" >&2
  fi
fi
if (( FPS < 1 || FPS > 60 )); then
  echo "ERROR: --fps must be 1..60 (got ${FPS})" >&2
  exit 2
fi
if (( BITRATE <= 0 )); then
  echo "ERROR: --bitrate must be > 0 (got ${BITRATE})" >&2
  exit 2
fi
if (( POWER_STATE > 7 )); then
  echo "ERROR: --power-state must be 0..7 (got ${POWER_STATE})" >&2
  exit 2
fi
if (( CPU_THREADS < 1 || CPU_THREADS > 32 )); then
  echo "ERROR: --cpu-threads must be 1..32 (got ${CPU_THREADS})" >&2
  exit 2
fi
if (( ONNX_WIDTH < 32 || ONNX_WIDTH > 4096 || ONNX_HEIGHT < 32 || ONNX_HEIGHT > 4096 )); then
  echo "ERROR: --onnx-width/--onnx-height must be integers within 32..4096 (got ${ONNX_WIDTH}x${ONNX_HEIGHT})" >&2
  exit 2
fi
if [[ ! "${ONNX_MODEL_TYPE}" =~ ^[A-Za-z0-9_.-]{1,64}$ ]]; then
  echo "ERROR: invalid --onnx-model-type '${ONNX_MODEL_TYPE}' (expected letters, digits, '.', '_' or '-')" >&2
  exit 2
fi
if [[ -n "${ONNX_MODEL_PATH}" ]]; then
  if [[ "${ONNX_MODEL_PATH}" =~ [[:space:]\"\'\\#] ]] || [[ "${ONNX_MODEL_PATH}" =~ [[:cntrl:]] ]]; then
    echo "ERROR: invalid --onnx-model-path '${ONNX_MODEL_PATH}'" >&2
    exit 2
  fi
fi
case "${DETECTOR_MODE}" in
  auto|tpu|cpu|onnx) ;;
  *)
    echo "ERROR: --detector must be auto, tpu, cpu, or onnx (got '${DETECTOR_MODE}')" >&2
    exit 2
    ;;
esac
if [[ "${DETECTOR_MODE}" == "auto" ]]; then
  if [[ "${HAS_TENSOR_TPU}" == "1" ]]; then
    DETECTOR="tpu"
  else
    DETECTOR="cpu"
    echo "No Tensor Edge TPU detected; using multi-core CPU detector (${CPU_THREADS} threads)"
  fi
else
  DETECTOR="${DETECTOR_MODE}"
  if [[ "${DETECTOR}" == "tpu" && "${HAS_TENSOR_TPU}" != "1" ]]; then
    echo "ERROR: --detector tpu requires Google Tensor Edge TPU hardware (/dev/abrolhos, /dev/edgetpu-soc, or /dev/buenos and /usr/local/lib/headless-tpu/headless-tpu-worker)." >&2
    echo "Re-run with --detector cpu (or --detector auto) on this device." >&2
    exit 2
  fi
fi
if [[ "${HAS_ONNX_MODEL_OPT}" == "1" && "${DETECTOR}" != "onnx" ]]; then
  echo "ERROR: --onnx-model-path/--onnx-model-type/--onnx-width/--onnx-height can only be used with --detector onnx" >&2
  exit 2
fi

detect_v4l2m2m_decoder() {
  if [[ -n "${HEADLESS_FRIGATE_V4L2_DECODER:-}" ]]; then
    if [[ "${HEADLESS_FRIGATE_V4L2_DECODER}" == "none" ]]; then
      return 1
    fi
    printf '%s\n' "${HEADLESS_FRIGATE_V4L2_DECODER}"
    return 0
  fi
  if [[ -c /dev/qcom-venus-decoder ]]; then
    printf '%s\n' "/dev/qcom-venus-decoder"
    return 0
  fi
  local d name
  for d in /sys/class/video4linux/video*; do
    [[ -r "${d}/name" ]] || continue
    name="$(cat "${d}/name" 2>/dev/null || true)"
    if [[ "${name}" == "qcom-venus-decoder" ]]; then
      printf '/dev/%s\n' "$(basename "${d}")"
      return 0
    fi
  done
  return 1
}

case "${HWACCEL_MODE}" in
  auto|none|v4l2m2m-h264|v4l2m2m-hevc) ;;
  *)
    echo "ERROR: --hwaccel must be auto, none, v4l2m2m-h264, or v4l2m2m-hevc (got '${HWACCEL_MODE}')" >&2
    exit 2
    ;;
esac

if [[ "${HWACCEL_MODE}" == "none" ]]; then
  HWACCEL="none"
elif V4L2_DECODER_DEV="$(detect_v4l2m2m_decoder)"; then
  if [[ "${HWACCEL_MODE}" == "auto" ]]; then
    HWACCEL="v4l2m2m-h264"
    echo "Detected Qualcomm Venus V4L2 M2M decoder (${V4L2_DECODER_DEV}); enabling hardware H.264 decode (--hwaccel v4l2m2m-h264)"
  else
    HWACCEL="${HWACCEL_MODE}"
  fi
else
  if [[ "${HWACCEL_MODE}" == "auto" ]]; then
    HWACCEL="none"
  else
    echo "ERROR: --hwaccel ${HWACCEL_MODE} requires a Qualcomm Venus V4L2 M2M decoder (/dev/qcom-venus-decoder or qcom-venus-decoder sysfs node)." >&2
    exit 2
  fi
fi
case "${NIGHT_MODE}" in
  off|auto|on) ;;
  *)
    echo "ERROR: --night-mode must be off, auto, or on (got '${NIGHT_MODE}')" >&2
    exit 2
    ;;
esac
if [[ -n "${FOCUS_DISTANCE}" ]]; then
  if ! FOCUS_KIND="$(python3 - "${FOCUS_DISTANCE}" <<'PYEOF'
from decimal import Decimal, InvalidOperation
import re, sys

raw = sys.argv[1].strip()
if not raw:
    sys.exit(2)

cam_spec_re = re.compile(r"^(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?$")
cam_name_re = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")

def valid_diopter(s: str) -> bool:
    t = s.strip()
    if not t or "_" in t or not re.match(r"^-?[0-9]+(?:\.[0-9]+)?$", t):
        return False
    try:
        v = Decimal(t)
    except InvalidOperation:
        return False
    if not v.is_finite() or v < 0 or v > Decimal("15"):
        return False
    if v == 0:
        return True
    return v >= Decimal("1e-6")

if "=" not in raw and "," not in raw:
    if raw.lower() == "auto":
        print("auto")
        sys.exit(0)
    if valid_diopter(raw):
        print("scalar")
        sys.exit(0)
    sys.exit(2)

parts = raw.split(",")
if len(parts) > 2:
    sys.exit(2)
for part in parts:
    item = part.strip()
    if not item or "=" not in item:
        sys.exit(2)
    k, v = item.split("=", 1)
    if "=" in v:
        sys.exit(2)
    k = k.strip()
    v = v.strip()
    if not (cam_spec_re.match(k) or cam_name_re.match(k)):
        sys.exit(2)
    if v.lower() != "auto" and not valid_diopter(v):
        sys.exit(2)
print("per")
PYEOF
  )"; then
    echo "ERROR: --focus-distance must be 0, 0.000001..15.0, auto, or CAM=D|auto,... (got '${FOCUS_DISTANCE}')" >&2
    exit 2
  fi
  if [[ "${FOCUS_KIND}" == "per" ]]; then
    IS_PER_CAMERA_FOCUS="1"
    HAS_EXPOSURE_FOCUS_FLAG="1"
  elif [[ "${FOCUS_KIND}" == "scalar" ]]; then
    HAS_EXPOSURE_FOCUS_FLAG="1"
  fi
fi

if [[ "${ENABLE_CAMERA}" == "1" && "${HAS_EXPOSURE_FOCUS_FLAG}" == "1" ]]; then
  if [[ -x /usr/local/bin/camera-ctl ]]; then
    CAM_HELP="$(/usr/local/bin/camera-ctl stream --help 2>&1 || true)"
    for req_flag in --night-mode --max-exposure-ms --max-iso --night-target-luma --ev-comp --focus-distance; do
      if [[ "${CAM_HELP}" != *"${req_flag}"* ]]; then
        echo "ERROR: installed /usr/local/bin/camera-ctl does not support ${req_flag}; update camera-ctl and headless-camera-worker first" >&2
        exit 2
      fi
    done
    if [[ "${IS_PER_CAMERA_FOCUS}" == "1" ]]; then
      CAM_MULTI_HELP="$(/usr/local/bin/camera-ctl stream-multi --help 2>&1 || true)"
      if [[ "${CAM_MULTI_HELP}" != *"SPEC=D|auto"* ]]; then
        echo "ERROR: installed /usr/local/bin/camera-ctl does not support per-camera --focus-distance; update camera-ctl and headless-camera-worker first" >&2
        exit 2
      fi
    fi
  fi
  WORKER_BIN="/usr/local/lib/headless-camera/headless-camera-worker"
  if [[ ! -f "${WORKER_BIN}" || ! -r "${WORKER_BIN}" ]] || ! python3 - "${WORKER_BIN}" "${IS_PER_CAMERA_FOCUS}" <<'PYEOF'
import pathlib, sys
try:
    blob = pathlib.Path(sys.argv[1]).read_bytes()
except OSError as exc:
    sys.stderr.write(f"ERROR: cannot read {sys.argv[1]}: {exc}\n")
    sys.exit(2)
flags = ["--night-mode", "--max-exposure-ms", "--max-iso", "--night-target-luma", "--ev-comp", "--focus-distance"]
missing = [f for f in flags if (f.encode("ascii") + b"\x00") not in blob]
if missing:
    sys.stderr.write("ERROR: installed headless-camera-worker does not support " + ", ".join(missing) + "; rebuild/update headless-camera-worker first\n")
    sys.exit(2)
if sys.argv[2] == "1" and b"SPEC=D|auto" not in blob:
    sys.stderr.write("ERROR: installed headless-camera-worker does not support per-camera --focus-distance; rebuild/update headless-camera-worker first\n")
    sys.exit(2)
PYEOF
  then
    if [[ ! -f "${WORKER_BIN}" || ! -r "${WORKER_BIN}" ]]; then
      echo "ERROR: required worker binary missing or unreadable: ${WORKER_BIN}; build/install headless-camera-worker first" >&2
    fi
    exit 2
  fi
fi

# Validate camera selection and build publisher --stream args before mutating system state.
CAMERA_NAMES=()
CAMERA_SPECS=()
STREAM_ARGS=()
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  if [[ "${SINGLE_CAMERA_ONLY}" == "1" && "${CAMERAS_SPEC}" == *","* ]]; then
    echo "ERROR: --camera accepts a single camera only (use --cameras '${CAMERAS_SPEC}' for multiple cameras)" >&2
    exit 2
  fi
  RESOLVED_LINES="$(python3 "${SCRIPT_DIR}/frigate_config.py" resolve --cameras "${CAMERAS_SPEC}")"
  while IFS='=' read -r cam_name cam_spec; do
    [[ -n "${cam_name}" ]] || continue
    CAMERA_NAMES+=("${cam_name}")
    CAMERA_SPECS+=("${cam_spec}")
    STREAM_ARGS+=(--stream "${cam_spec}=rtsp://127.0.0.1:8554/${cam_name}")
  done <<< "${RESOLVED_LINES}"
  if [[ "${SINGLE_CAMERA_ONLY}" == "1" && "${#CAMERA_NAMES[@]}" -ne 1 ]]; then
    echo "ERROR: --camera accepts a single camera only (got ${#CAMERA_NAMES[@]})" >&2
    exit 2
  fi
  if [[ -n "${FOCUS_DISTANCE}" ]]; then
    RESOLVED_FOCUS_DISTANCE="$(python3 "${SCRIPT_DIR}/frigate_config.py" resolve-focus --cameras "${CAMERAS_SPEC}" --focus-distance "${FOCUS_DISTANCE}")"
  fi
fi

RTSP_RENDER_ARGS=()
if [[ "${#RTSP_CAMERAS[@]}" -gt 0 ]]; then
  for rtsp_entry in "${RTSP_CAMERAS[@]}"; do
    RTSP_RENDER_ARGS+=(--rtsp-camera "${rtsp_entry}")
  done
  if [[ "${ENABLE_CAMERA}" == "1" ]]; then
    python3 "${SCRIPT_DIR}/frigate_config.py" resolve-rtsp --cameras "${CAMERAS_SPEC}" "${RTSP_RENDER_ARGS[@]}" >/dev/null
  else
    python3 "${SCRIPT_DIR}/frigate_config.py" resolve-rtsp "${RTSP_RENDER_ARGS[@]}" >/dev/null
  fi
fi

NEED_POSITIVE_FOCUS_CHECK="0"
FOCUS_VALIDATED="0"
if [[ "${ENABLE_CAMERA}" == "1" && -n "${RESOLVED_FOCUS_DISTANCE}" && "${RESOLVED_FOCUS_DISTANCE}" != "auto" ]]; then
  if python3 - "${RESOLVED_FOCUS_DISTANCE}" <<'PYEOF'
from decimal import Decimal
import sys
spec = sys.argv[1]
if "=" not in spec:
    sys.exit(0 if Decimal(spec) > 0 else 1)
for part in spec.split(","):
    _, val = part.split("=", 1)
    if val != "auto" and Decimal(val) > 0:
        sys.exit(0)
sys.exit(1)
PYEOF
  then
    NEED_POSITIVE_FOCUS_CHECK="1"
  fi
fi

# Returns 0 if selected camera(s) support positive RESOLVED_FOCUS_DISTANCE, 2 if unsupported,
# or 1 if list-cameras could not query hardware yet (e.g. runtime not ready or ISP busy).
check_focus_capabilities() {
  local cam_json=""
  if ! cam_json="$(/usr/local/bin/camera-ctl list-cameras 2>/dev/null)"; then
    return 1
  fi
  CAM_JSON="${cam_json}" python3 - "${RESOLVED_FOCUS_DISTANCE}" "${CAMERA_SPECS[@]}" <<'PYEOF'
from decimal import Decimal
import json, os, struct, sys

def _f32(val: float) -> float:
    return struct.unpack("f", struct.pack("f", val))[0]

focus_spec = sys.argv[1]
specs = sys.argv[2:]
try:
    data = json.loads(os.environ.get("CAM_JSON", ""))
except Exception as exc:
    sys.stderr.write(f"ERROR: failed to parse camera-ctl list-cameras JSON: {exc}\n")
    sys.exit(2)

focus_by_spec = {}
for cam in data.get("cameras", []):
    sp = str(cam.get("spec", ""))
    if sp:
        focus_by_spec[sp] = cam.get("min_focus_distance")
    for pcam in cam.get("physical_cameras", []):
        psp = str(pcam.get("spec", ""))
        if psp:
            focus_by_spec[psp] = pcam.get("min_focus_distance")

if "=" in focus_spec:
    for part in focus_spec.split(","):
        sp, val = part.split("=", 1)
        if val == "auto":
            continue
        req_dec = Decimal(val)
        if req_dec <= 0:
            continue
        if sp not in focus_by_spec:
            sys.stderr.write(f"ERROR: camera spec '{sp}' not found in list-cameras output\n")
            sys.exit(2)
        mfd = focus_by_spec[sp]
        if mfd is None:
            sys.stderr.write(
                f"ERROR: camera '{sp}' did not report min_focus_distance; rebuild/update headless-camera-worker first\n"
            )
            sys.exit(2)
        mfd_f32 = _f32(float(mfd))
        req_fd_f32 = _f32(float(f"{float(req_dec):.6f}"))
        if mfd_f32 <= 0.0:
            sys.stderr.write(
                f"ERROR: camera '{sp}' is fixed-focus; cannot honor --focus-distance {sp}={req_dec}\n"
            )
            sys.exit(2)
        if req_fd_f32 > mfd_f32:
            sys.stderr.write(
                f"ERROR: --focus-distance {sp}={req_dec} exceeds camera '{sp}' maximum {mfd_f32:.9g} diopters\n"
            )
            sys.exit(2)
    sys.exit(0)

req_dec = Decimal(focus_spec)
# Match the exact 6-decimal formatting and float32 comparison used by publisher/CLI/worker.c.
req_fd_f32 = _f32(float(f"{float(req_dec):.6f}"))
sessions = {}
for sp in specs:
    if sp not in focus_by_spec:
        sys.stderr.write(f"ERROR: camera spec '{sp}' not found in list-cameras output\n")
        sys.exit(2)
    mfd = focus_by_spec[sp]
    if mfd is None:
        sys.stderr.write(
            f"ERROR: camera '{sp}' did not report min_focus_distance; rebuild/update headless-camera-worker first\n"
        )
        sys.exit(2)
    logical = sp.split(".", 1)[0]
    sessions.setdefault(logical, []).append((sp, _f32(float(mfd))))

for logical, entries in sessions.items():
    adjustable = [mfd for _, mfd in entries if mfd > 0.0]
    if not adjustable:
        names = ",".join(sp for sp, _ in entries)
        sys.stderr.write(
            f"ERROR: camera session {logical} ({names}) has only fixed-focus lens(es); cannot honor --focus-distance {req_dec}\n"
        )
        sys.exit(2)
    max_diopters = min(adjustable)
    if req_fd_f32 > max_diopters:
        sys.stderr.write(
            f"ERROR: --focus-distance {req_dec} exceeds camera session {logical} maximum {max_diopters:.9g} diopters\n"
        )
        sys.exit(2)
PYEOF
}

if [[ "${NEED_POSITIVE_FOCUS_CHECK}" == "1" && -x /usr/local/bin/camera-ctl ]]; then
  if check_focus_capabilities; then
    FOCUS_VALIDATED="1"
  else
    fc_rc=$?
    if [[ "${fc_rc}" -eq 2 ]]; then
      exit 2
    fi
  fi
fi

# Validate or reconcile an existing config.yml before stopping/restarting any services.
CONFIG_PATH="${STATE_DIR}/config/config.yml"
if [[ "${FORCE_CONFIG}" == "0" && -f "${CONFIG_PATH}" ]]; then
  CONFIG_DETECTOR="$(python3 "${SCRIPT_DIR}/frigate_config.py" inspect-detector "${CONFIG_PATH}")"
  if [[ "${CONFIG_DETECTOR}" == "tpu" && "${DETECTOR:-}" != "tpu" ]]; then
    echo "ERROR: existing ${CONFIG_PATH} is configured for detector 'tpu' (type: zmq), which conflicts with resolved detector '${DETECTOR:-cpu}'." >&2
    if [[ "${DETECTOR_MODE:-auto}" == "auto" ]]; then
      echo "Google Tensor Edge TPU hardware (/dev/abrolhos, /dev/edgetpu-soc, /dev/buenos) is currently unavailable; continuing would stop frigate-tpu.service while config.yml still expects it." >&2
      echo "Restore TPU access or re-run with --detector ${DETECTOR:-cpu} --force-config to rewrite ${CONFIG_PATH}." >&2
    else
      echo "Pass --force-config to rewrite ${CONFIG_PATH} for --detector ${DETECTOR:-cpu}, or match the existing detector." >&2
    fi
    exit 2
  fi
  if [[ "${DETECTOR_MODE:-auto}" != "auto" && "${CONFIG_DETECTOR}" != "${DETECTOR:-}" ]]; then
    echo "ERROR: --detector ${DETECTOR:-} conflicts with existing ${CONFIG_PATH} (detected '${CONFIG_DETECTOR}')." >&2
    echo "Pass --force-config to regenerate ${CONFIG_PATH} for --detector ${DETECTOR:-}, or omit --detector." >&2
    exit 2
  fi
  if [[ "${CONFIG_DETECTOR}" != "unknown" && -n "${DETECTOR:-}" && "${CONFIG_DETECTOR}" != "${DETECTOR}" ]]; then
    echo "ERROR: existing ${CONFIG_PATH} is configured for detector '${CONFIG_DETECTOR}', which conflicts with resolved detector '${DETECTOR}'." >&2
    echo "Pass --detector ${CONFIG_DETECTOR} to keep the existing config, or pass --force-config to rewrite ${CONFIG_PATH} for '${DETECTOR}'." >&2
    exit 2
  fi
  if [[ "${HAS_ONNX_MODEL_OPT:-0}" == "1" ]]; then
    echo "ERROR: --onnx-* options cannot update existing ${CONFIG_PATH} without --force-config" >&2
    echo "Pass --force-config to regenerate config.yml, or update model: manually." >&2
    exit 2
  fi
  if [[ "${HAS_HWACCEL_FLAG:-0}" == "1" ]]; then
    echo "ERROR: --hwaccel cannot update existing ${CONFIG_PATH} without --force-config" >&2
    echo "Pass --force-config to regenerate config.yml, or update ffmpeg.hwaccel_args manually." >&2
    exit 2
  fi
  if [[ "${#RTSP_CAMERAS[@]}" -gt 0 ]]; then
    echo "ERROR: --rtsp-camera cannot update existing ${CONFIG_PATH} without --force-config" >&2
    echo "Pass --force-config to regenerate config.yml, or add external cameras manually." >&2
    exit 2
  fi
  if [[ "${ENABLE_CAMERA}" == "0" ]]; then
    if disabled="$(python3 "${SCRIPT_DIR}/frigate_config.py" disable-internal "${CONFIG_PATH}")"; then
      :
    else
      rc=$?
      if [[ "${rc}" -eq 10 ]]; then
        echo "Disabled internal camera(s) (${disabled}) in ${CONFIG_PATH}"
      else
        exit "${rc}"
      fi
    fi
  else
    if [[ -n "${DETECT_WIDTH}" ]]; then
      echo "ERROR: --detect-width/--detect-height cannot update existing ${CONFIG_PATH} without --force-config" >&2
      echo "Pass --force-config to regenerate config.yml, or update detect.width/height manually." >&2
      exit 2
    fi
    python3 "${SCRIPT_DIR}/frigate_config.py" check-cameras \
      --cameras "${CAMERAS_SPEC}" \
      --width "${WIDTH}" \
      --height "${HEIGHT}" \
      "${CONFIG_PATH}"
  fi
fi

# Verify required host tools for the active detector and camera mode.
if [[ "${DETECTOR}" == "tpu" ]]; then
  if [[ ! -x /usr/local/bin/tpu-ctl ]]; then
    echo "ERROR: required tool missing: /usr/local/bin/tpu-ctl" >&2
    exit 1
  fi
fi
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  for req in /usr/local/bin/mfc-encode /usr/local/bin/camera-ctl; do
    if [[ ! -x "${req}" ]]; then
      echo "ERROR: required camera tool missing: ${req}" >&2
      exit 1
    fi
  done
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker is not installed" >&2
  exit 1
fi

# Complete positive --focus-distance hardware capability check BEFORE installing bridge
# files, rendering/overwriting config.yml, or modifying any systemd units.
if [[ "${NEED_POSITIVE_FOCUS_CHECK}" == "1" && "${FOCUS_VALIDATED}" == "0" ]]; then
  /usr/local/bin/camera-ctl setup
  PAUSED_CAM_SVC=""
  FOCUS_PROBE_PID=""
  FOCUS_PROBE_LAUNCHING="0"
  PENDING_FOCUS_SIG=""
  restore_paused_cam_svc() {
    if [[ -n "${PAUSED_CAM_SVC}" ]]; then
      if systemctl start "${PAUSED_CAM_SVC}"; then
        PAUSED_CAM_SVC=""
      else
        return 1
      fi
    fi
  }
  cleanup_focus_probe_pgid() {
    local pgid="$1"
    if [[ -n "${pgid}" ]]; then
      kill -TERM -- "-${pgid}" 2>/dev/null || kill -TERM "${pgid}" 2>/dev/null || true
      wait "${pgid}" 2>/dev/null || true
      # Wait until every process in the probe process group (including native worker) exits
      # so the camera ISP is completely released before restarting frigate-camera.service.
      local wait_ticks=0
      while kill -0 -- "-${pgid}" 2>/dev/null; do
        if (( wait_ticks >= 50 )); then
          kill -KILL -- "-${pgid}" 2>/dev/null || true
        fi
        sleep 0.1
        wait_ticks=$((wait_ticks + 1))
        if (( wait_ticks >= 80 )); then
          break
        fi
      done
    fi
  }
  on_focus_probe_exit() {
    trap '' INT TERM HUP
    trap - EXIT
    local pgid="${FOCUS_PROBE_PID}"
    FOCUS_PROBE_PID=""
    cleanup_focus_probe_pgid "${pgid}"
    restore_paused_cam_svc || true
  }
  on_focus_probe_signal() {
    local sig="$1"
    if [[ "${FOCUS_PROBE_LAUNCHING}" == "1" ]]; then
      if [[ -z "${PENDING_FOCUS_SIG}" ]]; then
        PENDING_FOCUS_SIG="${sig}"
      fi
      return 0
    fi
    on_focus_probe_exit
    trap - "${sig}"
    kill -s "${sig}" "$$" 2>/dev/null || exit 143
  }
  trap 'on_focus_probe_exit' EXIT
  trap 'on_focus_probe_signal INT' INT
  trap 'on_focus_probe_signal TERM' TERM
  trap 'on_focus_probe_signal HUP' HUP

  for cam_svc in frigate-camera.service headless-frigate-camera.service; do
    if systemctl is-active --quiet "${cam_svc}" 2>/dev/null; then
      PAUSED_CAM_SVC="${cam_svc}"
      if ! systemctl stop "${cam_svc}"; then
        echo "ERROR: failed to pause ${cam_svc} for focus capability probe; attempting to restore it" >&2
        if ! restore_paused_cam_svc; then
          echo "ERROR: failed to restore ${cam_svc} after pause failure" >&2
        fi
        trap - EXIT INT TERM HUP
        exit 1
      fi
      break
    fi
  done

  fc_rc=0
  FOCUS_PROBE_LAUNCHING="1"
  if [[ -z "${PENDING_FOCUS_SIG}" ]]; then
    set -m
    check_focus_capabilities &
    FOCUS_PROBE_PID=$!
    set +m
  fi
  if [[ -n "${PENDING_FOCUS_SIG}" ]]; then
    trap '' INT TERM HUP
    FOCUS_PROBE_LAUNCHING="0"
    on_focus_probe_signal "${PENDING_FOCUS_SIG}"
  fi
  FOCUS_PROBE_LAUNCHING="0"
  if [[ -n "${PENDING_FOCUS_SIG}" ]]; then
    on_focus_probe_signal "${PENDING_FOCUS_SIG}"
  fi
  wait "${FOCUS_PROBE_PID}" || fc_rc=$?
  FOCUS_PROBE_PID=""

  restore_rc=0
  restore_paused_cam_svc || restore_rc=$?
  trap - EXIT INT TERM HUP

  if [[ "${restore_rc}" -ne 0 ]]; then
    echo "ERROR: failed to restore frigate-camera.service after focus capability probe; aborting before installation" >&2
    exit 1
  fi
  if [[ "${fc_rc}" -ne 0 ]]; then
    if [[ "${fc_rc}" -eq 1 ]]; then
      echo "ERROR: could not query camera focus capability via camera-ctl list-cameras; refusing to configure --focus-distance ${FOCUS_DISTANCE}" >&2
    fi
    exit 2
  fi
  FOCUS_VALIDATED="1"
fi

if [[ "${DETECTOR}" == "tpu" || "${ENABLE_CAMERA}" == "1" ]]; then
  echo "=== Installing host Python/FFmpeg dependencies ==="
  MISSING_PKGS=()
  if [[ "${DETECTOR}" == "tpu" ]]; then
    python3 -c 'import zmq' 2>/dev/null || MISSING_PKGS+=(python3-zmq)
    python3 -c 'import numpy' 2>/dev/null || MISSING_PKGS+=(python3-numpy)
  fi
  if [[ "${ENABLE_CAMERA}" == "1" ]]; then
    command -v ffmpeg >/dev/null 2>&1 || MISSING_PKGS+=(ffmpeg)
  fi
  if [[ "${#MISSING_PKGS[@]}" -gt 0 ]]; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${MISSING_PKGS[@]}"
  fi
fi

echo "=== Installing Frigate helper files to ${INSTALL_LIB} ==="
install -d -m 0755 "${INSTALL_LIB}"
if [[ "${DETECTOR}" == "tpu" ]]; then
  install -m 0755 "${SCRIPT_DIR}/tpu-zmq-bridge.py" "${INSTALL_LIB}/tpu-zmq-bridge.py"
fi
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  install -m 0755 "${SCRIPT_DIR}/camera-mfc-publisher.py" "${INSTALL_LIB}/camera-mfc-publisher.py"
fi
install -m 0755 "${SCRIPT_DIR}/frigate_config.py" "${INSTALL_LIB}/frigate_config.py"

install -d -m 0700 "${STATE_DIR}/config"
chmod 0700 "${STATE_DIR}/config"
install -d -m 0755 "${STATE_DIR}/media" "${STATE_DIR}/models"
install -d -m 0700 /run/headless-frigate
install -m 0644 "${SCRIPT_DIR}/docker-compose.yml" "${STATE_DIR}/docker-compose.yml"
COMPOSE_ARGS=(-f "${STATE_DIR}/docker-compose.yml")
RETAINED_CONFIG_USES_V4L2M2M="0"
if [[ "${FORCE_CONFIG}" != "1" && -f "${CONFIG_PATH}" ]]; then
  if python3 "${SCRIPT_DIR}/frigate_config.py" has-v4l2m2m-hwaccel "${CONFIG_PATH}" >/dev/null 2>&1; then
    RETAINED_CONFIG_USES_V4L2M2M="1"
  fi
fi
if [[ "${HWACCEL}" != "none" ]]; then
  tmp_hwaccel="$(mktemp "${STATE_DIR}/.docker-compose.hwaccel.yml.XXXXXX")"
  cat > "${tmp_hwaccel}" <<EOF
# Auto-generated by examples/frigate/setup.sh for hardware V4L2 M2M video decode (${HWACCEL}).
services:
  frigate:
    devices:
      - ${V4L2_DECODER_DEV}:/dev/video10
EOF
  chmod 0644 "${tmp_hwaccel}"
  mv -f "${tmp_hwaccel}" "${HWACCEL_COMPOSE}"
  cleanup_legacy_hwaccel_override
  COMPOSE_ARGS+=(-f "${HWACCEL_COMPOSE}")
elif [[ "${RETAINED_CONFIG_USES_V4L2M2M}" == "1" ]]; then
  if [[ "${HWACCEL_MODE}" == "none" ]]; then
    echo "ERROR: existing ${CONFIG_PATH} still configures V4L2 M2M hwaccel (h264_v4l2m2m / hevc_v4l2m2m)." >&2
    echo "Re-run with --hwaccel none --force-config to regenerate config.yml without hwaccel, or remove hwaccel_args manually." >&2
    exit 2
  else
    echo "ERROR: existing ${CONFIG_PATH} configures V4L2 M2M hwaccel (h264_v4l2m2m / hevc_v4l2m2m), but Qualcomm Venus decoder is currently unavailable." >&2
    echo "Preserving ${HWACCEL_COMPOSE} untouched; restore the Venus decoder device or re-run with --hwaccel none --force-config." >&2
    exit 2
  fi
else
  rm -f "${HWACCEL_COMPOSE}"
  cleanup_legacy_hwaccel_override
fi
if [[ -f "${LEGACY_HWACCEL_OVERRIDE}" ]]; then
  # Explicit -f flags disable Docker Compose's implicit docker-compose.override.yml merge;
  # include any operator-managed override last so custom mounts/env/ports stay active.
  COMPOSE_ARGS+=(-f "${LEGACY_HWACCEL_OVERRIDE}")
fi
if [[ "${FORCE_CONFIG}" == "1" || ! -f "${CONFIG_PATH}" ]]; then
  RENDER_ARGS=(
    --cameras "${CAMERAS_SPEC}"
    --detector "${DETECTOR}"
    --hwaccel "${HWACCEL}"
    --cpu-threads "${CPU_THREADS}"
    --width "${WIDTH}"
    --height "${HEIGHT}"
  )
  if [[ -n "${DETECT_WIDTH}" ]]; then
    RENDER_ARGS+=(--detect-width "${DETECT_WIDTH}" --detect-height "${DETECT_HEIGHT}")
  fi
  if [[ "${#RTSP_RENDER_ARGS[@]}" -gt 0 ]]; then
    RENDER_ARGS+=("${RTSP_RENDER_ARGS[@]}")
  fi
  if [[ -n "${ONNX_MODEL_PATH}" ]]; then
    RENDER_ARGS+=(--onnx-model-path "${ONNX_MODEL_PATH}")
  fi
  if [[ "${DETECTOR}" == "onnx" ]]; then
    RENDER_ARGS+=(
      --onnx-model-type "${ONNX_MODEL_TYPE}"
      --onnx-width "${ONNX_WIDTH}"
      --onnx-height "${ONNX_HEIGHT}"
    )
  fi
  (
    umask 077
    tmp_cfg="$(mktemp "${STATE_DIR}/config/.config.yml.XXXXXX")"
    trap 'rm -f "${tmp_cfg}"' EXIT
    chmod 0600 "${tmp_cfg}"
    python3 "${SCRIPT_DIR}/frigate_config.py" render \
      "${RENDER_ARGS[@]}" \
      -o "${tmp_cfg}"
    chmod 0600 "${tmp_cfg}"
    mv -f "${tmp_cfg}" "${CONFIG_PATH}"
    trap - EXIT
  )
elif [[ -f "${CONFIG_PATH}" ]]; then
  chmod 0600 "${CONFIG_PATH}"
fi

if [[ "${DETECTOR}" == "tpu" || "${ENABLE_CAMERA}" == "1" ]]; then
  echo "=== Preparing Tensor Edge TPU and camera runtimes ==="
  if [[ "${DETECTOR}" == "tpu" ]]; then
    /usr/local/bin/tpu-ctl setup
  fi
  if [[ "${ENABLE_CAMERA}" == "1" ]]; then
    /usr/local/bin/camera-ctl setup
  fi
fi

echo "=== Configuring host systemd units ==="
if [[ "${DETECTOR}" == "tpu" ]]; then
  cat > /etc/systemd/system/frigate-tpu.service <<EOF
[Unit]
Description=Frigate NVR Google Tensor Edge TPU ZMQ Detector Bridge
After=mount-vendor.service
Before=docker.service

[Service]
Type=simple
RuntimeDirectory=headless-frigate
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
ExecStartPre=/usr/local/bin/tpu-ctl setup
ExecStart=/usr/bin/python3 ${INSTALL_LIB}/tpu-zmq-bridge.py \\
  --endpoint ipc:///run/headless-frigate/zmq_detector \\
  --socket-mode 0600 \\
  --cache-dir ${STATE_DIR}/models \\
  --power-state ${POWER_STATE}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
fi

if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  STREAM_EXEC_LINES=""
  for ((idx = 0; idx < ${#STREAM_ARGS[@]}; idx += 2)); do
    STREAM_EXEC_LINES+="  ${STREAM_ARGS[$idx]} ${STREAM_ARGS[$((idx + 1))]} \\"$'\n'
  done
  EXTRA_CAM_LINES=""
  if [[ "${NIGHT_MODE}" != "off" ]]; then
    EXTRA_CAM_LINES+="  --night-mode ${NIGHT_MODE} \\"$'\n'
    if [[ "${MAX_EXPOSURE_MS}" != "200" ]]; then
      EXTRA_CAM_LINES+="  --max-exposure-ms ${MAX_EXPOSURE_MS} \\"$'\n'
    fi
    if [[ "${MAX_ISO}" != "4800" ]]; then
      EXTRA_CAM_LINES+="  --max-iso ${MAX_ISO} \\"$'\n'
    fi
    if [[ "${NIGHT_TARGET_LUMA}" != "75" ]]; then
      EXTRA_CAM_LINES+="  --night-target-luma ${NIGHT_TARGET_LUMA} \\"$'\n'
    fi
  fi
  if [[ "${EV_COMP}" != "0" ]]; then
    EXTRA_CAM_LINES+="  --ev-comp ${EV_COMP} \\"$'\n'
  fi
  if [[ -n "${RESOLVED_FOCUS_DISTANCE}" && "${RESOLVED_FOCUS_DISTANCE}" != "auto" ]]; then
    EXTRA_CAM_LINES+="  --focus-distance ${RESOLVED_FOCUS_DISTANCE} \\"$'\n'
  fi
  cat > /etc/systemd/system/frigate-camera.service <<EOF
[Unit]
Description=Frigate NVR Pixel Internal Camera + Hardware H.264 (Exynos MFC / WAVE6 VPU) Publisher
After=mount-vendor.service docker.service

[Service]
Type=simple
ExecStartPre=/usr/local/bin/camera-ctl setup
ExecStart=/usr/bin/python3 ${INSTALL_LIB}/camera-mfc-publisher.py \\
${STREAM_EXEC_LINES}  --width ${WIDTH} \\
  --height ${HEIGHT} \\
  --fps ${FPS} \\
  --bitrate ${BITRATE} \\
${EXTRA_CAM_LINES}  --gop $((FPS * 2))
Restart=always
RestartSec=3
RestartPreventExitStatus=2

[Install]
WantedBy=multi-user.target
EOF
fi

OLD_CID="$(docker inspect -f '{{.Id}}' frigate 2>/dev/null || true)"

# Retire any legacy pre-rename Frigate units so they cannot conflict on ZMQ or camera ISP locks.
systemctl disable --now headless-frigate-camera.service 2>/dev/null || true
systemctl disable --now headless-frigate-tpu.service 2>/dev/null || true
rm -f /etc/systemd/system/headless-frigate-camera.service /etc/systemd/system/headless-frigate-tpu.service

if [[ "${DETECTOR}" == "tpu" ]]; then
  systemctl daemon-reload
  systemctl enable frigate-tpu.service
  systemctl restart frigate-tpu.service
else
  systemctl disable --now frigate-tpu.service 2>/dev/null || true
  rm -f /etc/systemd/system/frigate-tpu.service
  systemctl daemon-reload
fi

SKIP_DOCKER_START="0"
if [[ "${DETECTOR}" == "onnx" ]]; then
  if python3 "${SCRIPT_DIR}/frigate_config.py" has-model-path "${CONFIG_PATH}" >/dev/null; then
    :
  else
    rc=$?
    if [[ "${rc}" -eq 1 ]]; then
      SKIP_DOCKER_START="1"
    else
      exit "${rc}"
    fi
  fi
fi

if [[ "${SKIP_DOCKER_START}" == "1" ]]; then
  echo "=== Skipping Frigate NVR container start (ONNX model not configured) ==="
  echo "Rendered ONNX template config at ${CONFIG_PATH}, but Frigate requires an active model.path before starting."
  echo "Next steps:"
  echo "  1. Place your ONNX model under ${STATE_DIR}/config/model_cache/ (container path /config/model_cache/<model>.onnx)"
  echo "     or under ${STATE_DIR}/models/ (mount into docker-compose.yml if storing models there)."
  echo "  2. Uncomment and edit the 'model:' block in ${CONFIG_PATH}, then start Frigate:"
  echo "       docker compose ${COMPOSE_ARGS[*]} up -d"
  echo "  Or re-run setup.sh with --detector onnx --onnx-model-path /config/model_cache/<model>.onnx --force-config"
else
  echo "=== Starting Frigate NVR container ==="
  docker compose "${COMPOSE_ARGS[@]}" up -d
  NEW_CID="$(docker inspect -f '{{.Id}}' frigate 2>/dev/null || true)"
  if [[ -n "${OLD_CID}" && "${OLD_CID}" == "${NEW_CID}" ]]; then
    # Restart Frigate so it picks up any updated config.yml changes (and reconnects
    # to the restarted TPU bridge when running in TPU mode).
    docker compose "${COMPOSE_ARGS[@]}" restart frigate
  fi
fi

if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  systemctl enable frigate-camera.service
  if [[ "${SKIP_DOCKER_START}" == "0" ]]; then
    systemctl restart frigate-camera.service
  fi
else
  systemctl disable --now frigate-camera.service 2>/dev/null || true
  rm -f /etc/systemd/system/frigate-camera.service
  systemctl daemon-reload
fi

cleanup_retained_legacy_frigate_clis

LAN_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')"
if [[ -z "${LAN_IP}" ]]; then
  LAN_IP="$(hostname -I | awk '{print $1}')"
fi
echo "=== Done! ==="
if [[ "${SKIP_DOCKER_START}" == "1" ]]; then
  echo "Frigate container: NOT started yet (add an ONNX model under ${STATE_DIR}/config/model_cache/ or ${STATE_DIR}/models/, then start Frigate)."
else
  echo "Frigate Web UI (HTTPS, authenticated): https://${LAN_IP}:8971"
fi
if [[ "${DETECTOR}" == "cpu" ]]; then
  echo "Detector: cpu (${CPU_THREADS} threads)"
else
  echo "Detector: ${DETECTOR}"
fi
if [[ "${HWACCEL}" != "none" ]]; then
  echo "Hardware video decode: ${HWACCEL} (${V4L2_DECODER_DEV} -> /dev/video10)"
fi
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  echo "Configured internal camera(s): ${CAMERA_NAMES[*]}"
fi
if [[ "${#RTSP_CAMERAS[@]}" -gt 0 ]]; then
  echo "Configured external RTSP camera(s): ${#RTSP_CAMERAS[@]}"
fi
if [[ "${SKIP_DOCKER_START}" == "0" ]]; then
  echo "Initial admin credentials (first start): docker logs frigate | grep -A4 'Created a default user'"
  echo "Inspect status:"
  if [[ "${DETECTOR}" == "tpu" ]]; then
    echo "  systemctl status frigate-tpu.service"
  fi
  if [[ "${ENABLE_CAMERA}" == "1" ]]; then
    echo "  systemctl status frigate-camera.service"
  fi
  echo "  docker exec frigate curl -s http://127.0.0.1:5000/api/stats | python3 -m json.tool"
fi
