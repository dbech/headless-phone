#!/usr/bin/env bash
# Deploy Frigate NVR on a headless-phone Pixel 6 / 6 Pro using:
#   - Google Tensor Edge TPU (/dev/abrolhos) via Frigate's built-in ZMQ detector
#   - Phone's internal camera ISP + Exynos MFC hardware H.264 encoder -> go2rtc
#
# Usage:
#   sudo bash examples/frigate/setup.sh [options]
#
# Options:
#   --camera ID       Internal camera ID: 0=rear wide (default), 1=front
#   --width W         Camera capture width (default: 1280)
#   --height H        Camera capture height (default: 720)
#   --fps F           Camera capture & MFC encode FPS (default: 15)
#   --bitrate BPS     MFC H.264 bitrate in bps (default: 2000000)
#   --power-state N   Tensor Edge TPU DVFS power state 0..7 (default: 6)
#   --no-camera       Skip internal camera publisher (e.g. external RTSP cameras only)
#   --force-config    Overwrite existing /var/lib/headless-frigate/config/config.yml
#   --teardown        Stop and remove Frigate container + host systemd services

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_LIB="/usr/local/lib/headless-frigate"
STATE_DIR="/var/lib/headless-frigate"

CAMERA_ID="0"
WIDTH="1280"
HEIGHT="720"
FPS="15"
BITRATE="2000000"
POWER_STATE="6"
ENABLE_CAMERA="1"
FORCE_CONFIG="0"
DO_TEARDOWN="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --camera)       CAMERA_ID="$2"; shift 2 ;;
    --width)        WIDTH="$2"; shift 2 ;;
    --height)       HEIGHT="$2"; shift 2 ;;
    --fps)          FPS="$2"; shift 2 ;;
    --bitrate)      BITRATE="$2"; shift 2 ;;
    --power-state)  POWER_STATE="$2"; shift 2 ;;
    --no-camera)    ENABLE_CAMERA="0"; shift ;;
    --force-config) FORCE_CONFIG="1"; shift ;;
    --teardown)     DO_TEARDOWN="1"; shift ;;
    -h|--help)
      sed -n '2,20p' "$0"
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

for kv in "camera:${CAMERA_ID}" "width:${WIDTH}" "height:${HEIGHT}" "fps:${FPS}" "bitrate:${BITRATE}" "power-state:${POWER_STATE}"; do
  k="${kv%%:*}"
  v="${kv#*:}"
  if [[ ! "${v}" =~ ^[0-9]+$ ]]; then
    echo "ERROR: --${k} must be a non-negative integer (got '${v}')" >&2
    exit 2
  fi
done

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

install -d -m 0755 "${STATE_DIR}/config" "${STATE_DIR}/media" "${STATE_DIR}/models"
install -d -m 0700 /run/headless-frigate
install -m 0644 "${SCRIPT_DIR}/docker-compose.yml" "${STATE_DIR}/docker-compose.yml"
if [[ "${FORCE_CONFIG}" == "1" || ! -f "${STATE_DIR}/config/config.yml" ]]; then
  install -m 0644 "${SCRIPT_DIR}/config.yml" "${STATE_DIR}/config/config.yml"
fi

if [[ "${ENABLE_CAMERA}" == "0" ]]; then
  # Reconcile pixel_cam in both fresh and existing config.yml before stopping the publisher.
  if python3 - "${STATE_DIR}/config/config.yml" <<'PY'
import pathlib, re, sys

p = pathlib.Path(sys.argv[1])
lines = p.read_text(encoding="utf-8").splitlines(keepends=True)

def strip_comment(s: str) -> str:
    return re.sub(r"(?:^|\s)#.*$", "", s).rstrip()

def match_key(stripped: str, key: str) -> tuple[bool, str]:
    m = re.match(rf"""^(?:{key}|"{key}"|'{key}')\s*:(.*)$""", stripped)
    if not m:
        return False, ""
    return True, m.group(1).strip()

def fail(reason: str) -> None:
    sys.stderr.write(
        f"ERROR: cannot reconcile {reason} in {p}; "
        "disable or remove pixel_cam manually or pass --force-config\n"
    )
    sys.exit(2)

cam_idx = None
for i, raw in enumerate(lines):
    sc = strip_comment(raw)
    if not sc.strip():
        continue
    indent = len(raw) - len(raw.lstrip(" "))
    if indent == 0:
        if sc.startswith(("{", "[", "?")):
            fail("non-block root YAML syntax")
        ok, rest = match_key(sc, "cameras")
        if ok:
            if rest:
                fail("inline 'cameras:' mapping")
            cam_idx = i
            break

if cam_idx is None:
    sys.exit(0)

# Find direct child 'pixel_cam:' inside top-level 'cameras:' block.
cam_end = len(lines)
cam_child_indent = None
pixel_idx = None
for i in range(cam_idx + 1, len(lines)):
    raw = lines[i]
    sc = strip_comment(raw)
    if not sc.strip():
        continue
    indent = len(raw) - len(raw.lstrip(" "))
    if indent == 0:
        cam_end = i
        break
    if cam_child_indent is None:
        cam_child_indent = indent
    if indent == cam_child_indent:
        stripped = sc.lstrip(" ")
        if stripped.startswith(("?", "{", "[")):
            fail("non-block entry inside 'cameras:'")
        ok, rest = match_key(stripped, "pixel_cam")
        if ok:
            if rest:
                fail("inline 'pixel_cam:' mapping")
            pixel_idx = i
            break

if pixel_idx is None:
    # Fail closed if 'pixel_cam' still appears inside cameras: in an unrecognized form.
    for i in range(cam_idx + 1, cam_end):
        sc = strip_comment(lines[i])
        if re.search(r"(?:^|[^A-Za-z0-9_])pixel_cam(?:$|[^A-Za-z0-9_])", sc):
            fail("unrecognized 'pixel_cam' entry inside 'cameras:'")
    # User already removed pixel_cam from cameras:.
    sys.exit(0)

# Inspect direct children of pixel_cam: for 'enabled:'.
pixel_end = cam_end
pixel_child_indent = None
enabled_indices: list[int] = []
for i in range(pixel_idx + 1, cam_end):
    raw = lines[i]
    sc = strip_comment(raw)
    if not sc.strip():
        continue
    indent = len(raw) - len(raw.lstrip(" "))
    if indent <= cam_child_indent:
        pixel_end = i
        break
    if pixel_child_indent is None:
        pixel_child_indent = indent
    if indent == pixel_child_indent:
        stripped = sc.lstrip(" ")
        if stripped.startswith(("?", "{", "[")):
            fail("non-block entry inside 'pixel_cam:'")
        ok, rest = match_key(stripped, "enabled")
        if ok:
            if not rest or rest[0] in "|>{[&*!":
                fail("block scalar or non-scalar 'enabled:' value under 'pixel_cam:'")
            # Reject any indented continuation lines immediately following 'enabled:'.
            for j in range(i + 1, cam_end):
                nxt_sc = strip_comment(lines[j])
                if not nxt_sc.strip():
                    continue
                nxt_indent = len(lines[j]) - len(lines[j].lstrip(" "))
                if nxt_indent > pixel_child_indent:
                    fail("multi-line 'enabled:' value under 'pixel_cam:'")
                break
            enabled_indices.append(i)

if len(enabled_indices) > 1:
    fail("duplicate 'enabled:' keys under 'pixel_cam:'")

_ENABLED_VAL_RE = re.compile(
    r"""^\s*(?P<val>(?:true|false|yes|no|on|off|1|0)|"(?:true|false|yes|no|on|off|1|0)"|'(?:true|false|yes|no|on|off|1|0)')(?:\s+(?P<comment>#.*))?\s*$""",
    re.IGNORECASE,
)

changed = False
if enabled_indices:
    enabled_idx = enabled_indices[0]
    raw = lines[enabled_idx]
    raw_tail = raw.rstrip("\r\n").split(":", 1)[1]
    m_val = _ENABLED_VAL_RE.match(raw_tail)
    if not m_val:
        fail(f"unsupported 'enabled:' value {raw_tail.strip()!r} under 'pixel_cam:'")
    val = m_val.group("val")
    comment = m_val.group("comment") or ""
    if val.lower() != "false":
        nl = "\n" if raw.endswith("\n") else ""
        suffix = f" {comment}" if comment else ""
        lines[enabled_idx] = f"{' ' * pixel_child_indent}enabled: false{suffix}{nl}"
        changed = True
else:
    insert_indent = pixel_child_indent if pixel_child_indent is not None else cam_child_indent + 2
    if not lines[pixel_idx].endswith("\n"):
        lines[pixel_idx] += "\n"
    lines.insert(pixel_idx + 1, f"{' ' * insert_indent}enabled: false\n")
    changed = True

if changed:
    p.write_text("".join(lines), encoding="utf-8")
    sys.exit(10)
sys.exit(0)
PY
  then
    :
  else
    rc=$?
    if [[ "${rc}" -eq 10 ]]; then
      echo "Disabled pixel_cam in ${STATE_DIR}/config/config.yml"
    else
      exit "${rc}"
    fi
  fi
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
  cat > /etc/systemd/system/headless-frigate-camera.service <<EOF
[Unit]
Description=Frigate NVR Pixel Internal Camera + Exynos MFC H.264 Publisher
After=headless-mount-vendor.service docker.service

[Service]
Type=simple
ExecStartPre=/usr/local/bin/headless-camera.py setup
ExecStart=/usr/bin/python3 ${INSTALL_LIB}/camera-mfc-publisher.py \\
  --camera ${CAMERA_ID} \\
  --width ${WIDTH} \\
  --height ${HEIGHT} \\
  --fps ${FPS} \\
  --bitrate ${BITRATE} \\
  --gop $((FPS * 2)) \\
  --rtsp-url rtsp://127.0.0.1:8554/pixel_cam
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
  # and picks up any reconciled config.yml changes.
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
echo "Initial admin credentials (first start): docker logs frigate | grep -A4 'Created a default user'"
echo "Inspect status:"
echo "  systemctl status headless-frigate-tpu.service"
if [[ "${ENABLE_CAMERA}" == "1" ]]; then
  echo "  systemctl status headless-frigate-camera.service"
fi
echo "  docker exec frigate curl -s http://127.0.0.1:5000/api/stats | python3 -m json.tool"
