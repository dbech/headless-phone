#!/usr/bin/env bash
# Deploy Frigate NVR on a headless-phone Pixel 6 / 6 Pro using:
#   - Google Tensor Edge TPU (/dev/abrolhos) via Frigate's built-in ZMQ detector
#   - User-chosen phone internal camera(s) (1 or 2 concurrent sensors) via
#     headless-camera.py + Exynos MFC hardware H.264 -> go2rtc local RTSP
#
# Usage:
#   sudo bash examples/frigate/setup.sh --cameras LIST [options]
#   sudo bash examples/frigate/setup.sh --no-camera [options]
#   sudo bash examples/frigate/setup.sh --teardown
#
# Camera selection (required unless --teardown):
#   --cameras LIST    1 or 2 comma-separated cameras (aliases, raw specs, or name=spec):
#                       Aliases (Pixel 6 Pro):
#                         ultrawide (0.3), telephoto/tele (0.4), wide (0.2),
#                         rear (0), front (1)
#                       Valid 2-camera pairs (GS101 ISP supports 2 concurrent sensors):
#                         ultrawide,telephoto  | wide,ultrawide | wide,telephoto | rear,front
#                       Custom names:
#                         --cameras yard=ultrawide,gate=telephoto
#   --camera SPEC     Single-camera shorthand for --cameras SPEC
#   --no-camera       Skip internal camera publisher (external LAN RTSP cameras only)
#
# Other options:
#   --width W         Camera capture width (default: 1280)
#   --height H        Camera capture height (default: 720)
#   --fps F           Camera capture & MFC encode FPS (default: 15)
#   --bitrate BPS     MFC H.264 bitrate in bps per stream (default: 2000000)
#   --power-state N   Tensor Edge TPU DVFS power state 0..7 (default: 6)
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
WIDTH="1280"
HEIGHT="720"
FPS="15"
BITRATE="2000000"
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
    --fps)          FPS="${2:?--fps requires a value}"; shift 2 ;;
    --bitrate)      BITRATE="${2:?--bitrate requires a value}"; shift 2 ;;
    --power-state)  POWER_STATE="${2:?--power-state requires a value}"; shift 2 ;;
    --no-camera)    HAS_NO_CAMERA_FLAG="1"; shift ;;
    --force-config) FORCE_CONFIG="1"; shift ;;
    --teardown)     DO_TEARDOWN="1"; shift ;;
    -h|--help)
      sed -n '2,32p' "$0"
      exit 0
      ;;
    *)
      echo "ERROR: unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: run with sudo (required for systemd, /dev/abrolhos, /dev/lwis-*, /dev/video7)" >&2
  exit 1
fi

if [[ "${DO_TEARDOWN}" == "1" ]]; then
  echo "=== Stopping Frigate NVR and host accelerator services ==="
  systemctl disable --now headless-frigate-camera.service 2>/dev/null || true
  systemctl disable --now headless-frigate-tpu.service 2>/dev/null || true
  if [[ -f "${STATE_DIR}/docker-compose.yml" ]]; then
    docker compose -f "${STATE_DIR}/docker-compose.yml" down 2>/dev/null || true
  fi
  rm -f /etc/systemd/system/headless-frigate-camera.service /etc/systemd/system/headless-frigate-tpu.service
  systemctl daemon-reload
  rm -rf "${INSTALL_LIB}"
  echo "Stopped services and removed systemd units. Media/config preserved under ${STATE_DIR}."
  exit 0
fi

if [[ "${HAS_CAMERA_FLAG}" == "1" && "${HAS_NO_CAMERA_FLAG}" == "1" ]]; then
  echo "ERROR: cannot combine --cameras/--camera with --no-camera" >&2
  exit 2
fi

if [[ "${HAS_CAMERA_FLAG}" == "0" && "${HAS_NO_CAMERA_FLAG}" == "0" ]]; then
  cat >&2 <<'EOF'
ERROR: choose which camera(s) to configure (or pass --no-camera for external RTSP only).

Inspect the sensors on this phone:
  sudo headless-camera.py setup && sudo headless-camera.py list-cameras

Examples:
  # Rear Ultrawide + Rear 4x Telephoto simultaneously (Pixel 6 Pro):
  sudo bash examples/frigate/setup.sh --cameras ultrawide,telephoto

  # Rear + Front simultaneously (Pixel 6 / 6 Pro):
  sudo bash examples/frigate/setup.sh --cameras rear,front

  # Single front camera:
  sudo bash examples/frigate/setup.sh --cameras front

  # External LAN RTSP cameras only (Tensor Edge TPU detector without phone camera):
  sudo bash examples/frigate/setup.sh --no-camera
EOF
  exit 2
fi

ENABLE_CAMERA="1"
if [[ "${HAS_NO_CAMERA_FLAG}" == "1" ]]; then
  ENABLE_CAMERA="0"
fi

for kv in "width:${WIDTH}" "height:${HEIGHT}" "fps:${FPS}" "bitrate:${BITRATE}" "power-state:${POWER_STATE}"; do
  k="${kv%%:*}"
  v="${kv#*:}"
  if [[ ! "${v}" =~ ^[0-9]+$ ]]; then
    echo "ERROR: --${k} must be a non-negative integer (got '${v}')" >&2
    exit 2
  fi
done
if (( WIDTH < 160 || WIDTH > 4096 || (WIDTH % 2) != 0 || HEIGHT < 120 || HEIGHT > 3072 || (HEIGHT % 2) != 0 )); then
  echo "ERROR: --width/--height must be even integers within 160x120..4096x3072 (got ${WIDTH}x${HEIGHT})" >&2
  exit 2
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

# Validate camera selection and build publisher --stream args before mutating system state.
CAMERA_NAMES=()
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
    STREAM_ARGS+=(--stream "${cam_spec}=rtsp://127.0.0.1:8554/${cam_name}")
  done <<< "${RESOLVED_LINES}"
  if [[ "${SINGLE_CAMERA_ONLY}" == "1" && "${#CAMERA_NAMES[@]}" -ne 1 ]]; then
    echo "ERROR: --camera accepts a single camera only (got ${#CAMERA_NAMES[@]})" >&2
    exit 2
  fi
fi

# Validate or reconcile an existing config.yml before stopping/restarting any services.
CONFIG_PATH="${STATE_DIR}/config/config.yml"
if [[ "${FORCE_CONFIG}" == "0" && -f "${CONFIG_PATH}" ]]; then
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
    python3 "${SCRIPT_DIR}/frigate_config.py" check-cameras --cameras "${CAMERAS_SPEC}" "${CONFIG_PATH}"
  fi
fi

for req in /usr/local/bin/headless-tpu.py /usr/local/bin/headless-mfc-encode.py; do
  if [[ ! -x "${req}" ]]; then
    echo "ERROR: required tool missing: ${req}" >&2
    exit 1
  fi
done
if [[ "${ENABLE_CAMERA}" == "1" && ! -x /usr/local/bin/headless-camera.py ]]; then
  echo "ERROR: required camera tool missing: /usr/local/bin/headless-camera.py" >&2
  exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker is not installed" >&2
  exit 1
fi

echo "=== Installing host Python/FFmpeg dependencies ==="
MISSING_PKGS=()
python3 -c 'import zmq' 2>/dev/null || MISSING_PKGS+=(python3-zmq)
python3 -c 'import numpy' 2>/dev/null || MISSING_PKGS+=(python3-numpy)
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  command -v ffmpeg >/dev/null 2>&1 || MISSING_PKGS+=(ffmpeg)
fi
if [[ "${#MISSING_PKGS[@]}" -gt 0 ]]; then
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${MISSING_PKGS[@]}"
fi

echo "=== Installing Frigate host bridges to ${INSTALL_LIB} ==="
install -d -m 0755 "${INSTALL_LIB}"
install -m 0755 "${SCRIPT_DIR}/tpu-zmq-bridge.py" "${INSTALL_LIB}/tpu-zmq-bridge.py"
install -m 0755 "${SCRIPT_DIR}/camera-mfc-publisher.py" "${INSTALL_LIB}/camera-mfc-publisher.py"
install -m 0755 "${SCRIPT_DIR}/frigate_config.py" "${INSTALL_LIB}/frigate_config.py"

install -d -m 0755 "${STATE_DIR}/config" "${STATE_DIR}/media" "${STATE_DIR}/models"
install -d -m 0700 /run/headless-frigate
install -m 0644 "${SCRIPT_DIR}/docker-compose.yml" "${STATE_DIR}/docker-compose.yml"
if [[ "${FORCE_CONFIG}" == "1" || ! -f "${CONFIG_PATH}" ]]; then
  python3 "${SCRIPT_DIR}/frigate_config.py" render \
    --cameras "${CAMERAS_SPEC}" \
    --width "${WIDTH}" \
    --height "${HEIGHT}" \
    -o "${CONFIG_PATH}"
  chmod 0644 "${CONFIG_PATH}"
fi

echo "=== Preparing Tensor Edge TPU and camera runtimes ==="
/usr/local/bin/headless-tpu.py setup
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  /usr/local/bin/headless-camera.py setup
fi

echo "=== Installing systemd units ==="
cat > /etc/systemd/system/headless-frigate-tpu.service <<EOF
[Unit]
Description=Frigate NVR Google Tensor Edge TPU ZMQ Detector Bridge
After=headless-mount-vendor.service
Before=docker.service

[Service]
Type=simple
RuntimeDirectory=headless-frigate
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
ExecStartPre=/usr/local/bin/headless-tpu.py setup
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

if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  STREAM_EXEC_LINES=""
  for ((idx = 0; idx < ${#STREAM_ARGS[@]}; idx += 2)); do
    STREAM_EXEC_LINES+="  ${STREAM_ARGS[$idx]} ${STREAM_ARGS[$((idx + 1))]} \\"$'\n'
  done
  cat > /etc/systemd/system/headless-frigate-camera.service <<EOF
[Unit]
Description=Frigate NVR Pixel Internal Camera + Exynos MFC H.264 Publisher
After=headless-mount-vendor.service docker.service

[Service]
Type=simple
ExecStartPre=/usr/local/bin/headless-camera.py setup
ExecStart=/usr/bin/python3 ${INSTALL_LIB}/camera-mfc-publisher.py \\
${STREAM_EXEC_LINES}  --width ${WIDTH} \\
  --height ${HEIGHT} \\
  --fps ${FPS} \\
  --bitrate ${BITRATE} \\
  --gop $((FPS * 2))
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
fi

OLD_CID="$(docker inspect -f '{{.Id}}' frigate 2>/dev/null || true)"

systemctl daemon-reload
systemctl enable headless-frigate-tpu.service
systemctl restart headless-frigate-tpu.service

echo "=== Starting Frigate NVR container ==="
docker compose -f "${STATE_DIR}/docker-compose.yml" up -d
NEW_CID="$(docker inspect -f '{{.Id}}' frigate 2>/dev/null || true)"
if [[ -n "${OLD_CID}" && "${OLD_CID}" == "${NEW_CID}" ]]; then
  # Restart Frigate so its ZMQ detector reconnects to the restarted TPU bridge
  # and picks up any updated config.yml changes.
  docker compose -f "${STATE_DIR}/docker-compose.yml" restart frigate
fi

if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  systemctl enable headless-frigate-camera.service
  systemctl restart headless-frigate-camera.service
else
  systemctl disable --now headless-frigate-camera.service 2>/dev/null || true
  rm -f /etc/systemd/system/headless-frigate-camera.service
  systemctl daemon-reload
fi

LAN_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')"
if [[ -z "${LAN_IP}" ]]; then
  LAN_IP="$(hostname -I | awk '{print $1}')"
fi
echo "=== Done! ==="
echo "Frigate Web UI (HTTPS, authenticated): https://${LAN_IP}:8971"
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  echo "Configured internal camera(s): ${CAMERA_NAMES[*]}"
fi
echo "Initial admin credentials (first start): docker logs frigate | grep -A4 'Created a default user'"
echo "Inspect status:"
echo "  systemctl status headless-frigate-tpu.service"
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  echo "  systemctl status headless-frigate-camera.service"
fi
echo "  docker exec frigate curl -s http://127.0.0.1:5000/api/stats | python3 -m json.tool"
