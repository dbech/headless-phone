#!/usr/bin/env bash
# Debian and Arch arm64 rootfs builder for headless-phone.
#
# Uses mmdebstrap in a real chroot mode (`--mode=unshare` when user namespaces are
# available, or `--mode=root` when run as root / native arm64 builder), rather than
# fragile fakechroot/LD_PRELOAD cross-arch emulation.
#
# Usage:
#   rootfs/build.sh [--distro debian|arch] <device>
#
# Environment variables:
#   OUT_DIR        Directory containing boot/modules-*.tar.zst (default: <repo>/out/<device>)
#   ROOTFS_SIZE    Initial ext4 image size before first-boot resize2fs (default: 2048M)
#   BOOTSTRAP_MODE auto (default: root if uid=0 else unshare) | unshare | root
#   DEFAULT_USER   Default admin user (default: admin)
#   DEFAULT_PASS   Default first-boot SSH password (default: headless)

set -euo pipefail

# Shared with rootfs/arch/build.sh. Keep boot layout and firmware policy identical.
stage_device_config() {
  # Stage device metadata and modprobe files directly on the host so arbitrary characters
  # (e.g. apostrophes in DEVICE_NAME) are never interpolated into mmdebstrap hook shell strings.
  printf '%s\n' "${DISTRO}" > "${CONF_STAGE}/distro"
  printf '%s\n' "${DEVICE}" > "${CONF_STAGE}/device"
  printf '%s\n' "${DEFAULT_USER}" > "${CONF_STAGE}/factory-user"
  local DEFAULT_HAS_VENDOR_BOOT="0" mod
  local bootctrl_backend="${BOOTCTRL_BACKEND:-none}"
  local bootctrl_bootloaders="${BOOTCTRL_ALLOW_BOOTLOADERS:-}"
  local bootctrl_abl="${BOOTCTRL_ALLOW_ABL_SHA256:-}" bootctrl_xbl="${BOOTCTRL_ALLOW_XBL_SHA256:-}"
  local bootctrl_slot_switch="${BOOTCTRL_ALLOW_SLOT_SWITCH:-1}"
  # BOOTCTRL_* in device.env is qualified on Debian. Arch gets no bootloader
  # writes until it has passed its own hardware tests.
  if [[ "${DISTRO}" == arch && "${ARCH_VERIFICATION_STATUS:-experimental}" != verified ]]; then
    bootctrl_backend="none"
    bootctrl_bootloaders="" bootctrl_abl="" bootctrl_xbl=""
    bootctrl_slot_switch="0"
  fi
  if (( ${BOOT_HEADER_VERSION:-4} >= 3 )); then
    DEFAULT_HAS_VENDOR_BOOT="1"
  fi
  {
    printf 'OS_DISTRO=%s\n' "${DISTRO}"
    printf 'DEVICE_CODENAME=%s\n' "${DEVICE}"
    printf 'DEVICE_NAME=%s\n' "${DEVICE_NAME:-${DEVICE}}"
    printf 'DEVICE_SOC=%s\n' "${DEVICE_SOC:-unknown}"
    printf 'KERNEL_BACKEND=%s\n' "${KERNEL_BACKEND:-unknown}"
    printf 'IS_AB_DEVICE=%s\n' "${IS_AB_DEVICE:-1}"
    printf 'AVB_HASH_FOOTER=%s\n' "${AVB_HASH_FOOTER:-0}"
    printf 'BOOT_HEADER_VERSION=%s\n' "${BOOT_HEADER_VERSION:-4}"
    printf 'HAS_INIT_BOOT=%s\n' "${HAS_INIT_BOOT:-0}"
    printf 'HAS_VENDOR_BOOT=%s\n' "${HAS_VENDOR_BOOT:-${DEFAULT_HAS_VENDOR_BOOT}}"
    printf 'HAS_VENDOR_KERNEL_BOOT=%s\n' "${HAS_VENDOR_KERNEL_BOOT:-0}"
    printf 'HAS_DTBO=%s\n' "${HAS_DTBO:-1}"
    printf 'REQUIRED_DTB_SYMBOLS=%s\n' "${REQUIRED_DTB_SYMBOLS:-}"
    printf 'CHARGE_LIMIT_ENABLED=%s\n' "${CHARGE_LIMIT_ENABLED:-1}"
  } > "${CONF_STAGE}/device.conf"
  {
    printf 'BOOTCTRL_BACKEND=%s\n' "${bootctrl_backend}"
    printf 'BOOT_DEVICE=%s\n' "${BOOT_DEVICE:-}"
    printf 'BOOTCTRL_ALLOW_BOOTLOADERS=%s\n' "${bootctrl_bootloaders}"
    printf 'BOOTCTRL_ALLOW_ABL_SHA256=%s\n' "${bootctrl_abl}"
    printf 'BOOTCTRL_ALLOW_XBL_SHA256=%s\n' "${bootctrl_xbl}"
    printf 'BOOTCTRL_ALLOW_SLOT_SWITCH=%s\n' "${bootctrl_slot_switch}"
  } > "${CONF_STAGE}/bootctrl.conf"
  {
    printf 'WIFI_MODULE=%s\n' "${WIFI_MODULE:-}"
    printf 'VENDOR_MODULES=%s\n' "${VENDOR_MODULES:-}"
    printf 'QCOM_FIRMWARE_SUBDIR=%s\n' "${QCOM_FIRMWARE_SUBDIR:-}"
    printf 'QCOM_AUDIOREACH_TPLG=%s\n' "${QCOM_AUDIOREACH_TPLG:-}"
    printf 'VENDOR_ALLOW_SLOT_FALLBACK=%s\n' "${VENDOR_ALLOW_SLOT_FALLBACK:-}"
  } > "${CONF_STAGE}/vendor.conf"
  chmod 0644 "${CONF_STAGE}/distro" "${CONF_STAGE}/device" "${CONF_STAGE}/factory-user" "${CONF_STAGE}/device.conf" "${CONF_STAGE}/bootctrl.conf" "${CONF_STAGE}/vendor.conf"

  if [[ -n "${VENDOR_BLACKLIST_MODULES:-}" || -n "${VENDOR_MODPROBE_OPTIONS:-}" ]]; then
    {
      printf '# Generated from devices/%s/device.env: defer /vendor firmware modules until mount-vendor.service.\n' "${DEVICE}"
      for mod in ${VENDOR_BLACKLIST_MODULES:-}; do
        printf 'blacklist %s\n' "${mod}"
      done
      if [[ -n "${VENDOR_MODPROBE_OPTIONS:-}" ]]; then
        printf '%s\n' "${VENDOR_MODPROBE_OPTIONS}"
      fi
    } > "${CONF_STAGE}/90-headless-vendor-fw.conf"
    chmod 0644 "${CONF_STAGE}/90-headless-vendor-fw.conf"
  fi
}

# Print the services of an overlay that can be enabled: they have [Install] and are no templates.
overlay_services() {
  local units="$1/etc/systemd/system" unit
  [[ -d "${units}" ]] || return 0
  while IFS= read -r unit; do
    if [[ "${unit}" != *@.service ]] && grep -q '^\[Install\]' "${unit}"; then
      printf '%s\n' "${unit##*/}"
    fi
  done < <(find "${units}" -maxdepth 1 -type f -name '*.service' | LC_ALL=C sort)
}

load_device_profile() {
  if ! [[ "${DEVICE}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    echo "ERROR: invalid device name '${DEVICE}'" >&2
    exit 1
  fi
  DEVICE_ENV="${REPO_ROOT}/devices/${DEVICE}/device.env"
  if [[ ! -f "${DEVICE_ENV}" ]]; then
    echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
    exit 1
  fi
  unset SUPPORTED_DISTROS ARCH_VERIFICATION_STATUS
  # shellcheck source=/dev/null
  source "${REPO_ROOT}/kernel/VERSIONS.env"
  if [[ "${DISTRO}" == debian ]]; then
    # shellcheck source=/dev/null
    source "${REPO_ROOT}/packages/btop/VERSIONS.env"
  fi
  # shellcheck source=/dev/null
  source "${DEVICE_ENV}"
  local _supported_distros
  _supported_distros="$(printf '%s' "${SUPPORTED_DISTROS:-debian}" | tr '\t\n' '  ')"
  if [[ " ${_supported_distros} " != *" ${DISTRO} "* && "${ALLOW_UNSUPPORTED_DISTRO:-0}" != 1 ]]; then
    echo "ERROR: ${DEVICE} does not support distro '${DISTRO}' (supported: ${SUPPORTED_DISTROS:-debian})" >&2
    exit 1
  fi
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then return; fi

usage() {
  echo "Usage: rootfs/build.sh [--distro debian|arch] <device>"
  echo "Defaults to DISTRO=debian and device raven. --distro may follow the device."
}

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DISTRO="${DISTRO-debian}"
DEVICE=""
while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --distro)
      if (( $# < 2 )); then usage >&2; exit 1; fi
      DISTRO="$2"; shift ;;
    --distro=*) DISTRO="${1#*=}" ;;
    -*) usage >&2; exit 1 ;;
    *)
      if [[ -n "${DEVICE}" || -z "$1" ]]; then usage >&2; exit 1; fi
      DEVICE="$1" ;;
  esac
  shift
done
DEVICE="${DEVICE:-raven}"
case "${DISTRO}" in
  # The Arch entry point loads and validates its own profile, preserving the
  # caller's environment before Debian-specific defaults can take effect.
  arch) exec "${REPO_ROOT}/rootfs/arch/build.sh" "${DEVICE}" ;;
  debian) load_device_profile ;;
  *) echo "ERROR: invalid distro '${DISTRO}' (use debian or arch)" >&2; exit 1 ;;
esac

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/${DEVICE}}"
ROOTFS_OUT="${OUT_DIR}/rootfs"
STAGE_DIR=""
CONF_STAGE=""
TPU_STAGE=""
LM_STAGE=""
VPU_STAGE=""
GXP_STAGE=""
CAMERA_STAGE=""
GPU_STAGE=""
SENSORS_STAGE=""
GNSS_STAGE=""
BTOP_STAGE=""
ROOTFS_SIZE="${ROOTFS_SIZE:-2048M}"
BOOTSTRAP_MODE="${BOOTSTRAP_MODE:-auto}"
DEFAULT_USER="${DEFAULT_USER:-admin}"
DEFAULT_PASS="${DEFAULT_PASS:-headless}"
INSTALL_DOCKER="${INSTALL_DOCKER:-1}"
INSTALL_BTOP="${INSTALL_BTOP:-1}"
BTOP_DEB_PATH="${BTOP_DEB_PATH:-}"
DEFAULT_GS101_RUNTIME="0"
DEFAULT_PIXEL_ACCEL_RUNTIME="0"
DEFAULT_LGA_RUNTIME="0"
if [[ "${DEVICE_SOC:-}" == "gs101" ]]; then
  DEFAULT_GS101_RUNTIME="1"
  DEFAULT_PIXEL_ACCEL_RUNTIME="1"
elif [[ "${DEVICE_SOC:-}" == "lga" ]]; then
  DEFAULT_PIXEL_ACCEL_RUNTIME="1"
  DEFAULT_LGA_RUNTIME="1"
fi
BUILD_TPU_RUNTIME="${BUILD_TPU_RUNTIME:-${DEFAULT_PIXEL_ACCEL_RUNTIME}}"
BUILD_LM_RUNTIME="${BUILD_LM_RUNTIME:-${DEFAULT_LGA_RUNTIME}}"
BUILD_VPU_RUNTIME="${BUILD_VPU_RUNTIME:-${DEFAULT_LGA_RUNTIME}}"
BUILD_GXP_RUNTIME="${BUILD_GXP_RUNTIME:-${DEFAULT_LGA_RUNTIME}}"
BUILD_CAMERA_RUNTIME="${BUILD_CAMERA_RUNTIME:-${DEFAULT_PIXEL_ACCEL_RUNTIME}}"
BUILD_GPU_RUNTIME="${BUILD_GPU_RUNTIME:-${DEFAULT_PIXEL_ACCEL_RUNTIME}}"
BUILD_SENSORS_RUNTIME="${BUILD_SENSORS_RUNTIME:-${DEFAULT_PIXEL_ACCEL_RUNTIME}}"
BUILD_GNSS_RUNTIME="${BUILD_GNSS_RUNTIME:-${DEFAULT_PIXEL_ACCEL_RUNTIME}}"

if [[ "${BOOTSTRAP_MODE}" == "auto" ]]; then
  if [[ "$(id -u)" -eq 0 ]]; then
    BOOTSTRAP_MODE="root"
  else
    BOOTSTRAP_MODE="unshare"
  fi
fi

# Preflight: verify real chroot capability (mmdebstrap unshare helper or root) and arm64 exec.
if [[ "${BOOTSTRAP_MODE}" == "unshare" ]]; then
  if ! mmdebstrap --unshare-helper true 2>/dev/null; then
    echo "ERROR: mmdebstrap --mode=unshare requires user/mount namespaces with subordinate UID/GID maps." >&2
    echo "Run rootfs/build.sh on a host/worker with userns + /etc/subuid configured, or as root (BOOTSTRAP_MODE=root)." >&2
    exit 1
  fi
elif [[ "${BOOTSTRAP_MODE}" != "root" ]]; then
  echo "ERROR: unsupported BOOTSTRAP_MODE='${BOOTSTRAP_MODE}' (use auto, unshare, or root)" >&2
  exit 1
fi

HOST_ARCH="$(uname -m)"
if [[ "${HOST_ARCH}" != "aarch64" ]]; then
  if [[ ! -r /proc/sys/fs/binfmt_misc/qemu-aarch64 && ! -r /proc/sys/fs/binfmt_misc/qemu-aarch64-static ]]; then
    echo "ERROR: host is ${HOST_ARCH} and qemu-aarch64 binfmt_misc is not registered." >&2
    echo "Install qemu-user-static / binfmt-support on the worker node to cross-bootstrap Debian arm64." >&2
    exit 1
  fi
fi

MODULES_TAR="$(find "${OUT_DIR}/boot" -maxdepth 1 -name 'modules-*.tar.zst' -print -quit 2>/dev/null || true)"
if [[ -z "${MODULES_TAR}" ]]; then
  echo "ERROR: modules archive not found under ${OUT_DIR}/boot (run initramfs/build.sh first)" >&2
  exit 1
fi

rm -rf "${ROOTFS_OUT}"
mkdir -p "${ROOTFS_OUT}"
STAGE_DIR="$(mktemp -d "/tmp/headless-rootfs-${DEVICE}-XXXXXX")"
CONF_STAGE="$(mktemp -d "/tmp/headless-conf-${DEVICE}-XXXXXX")"
chmod 0755 "${CONF_STAGE}"
TMP_RAW_IMG="${ROOTFS_OUT}/.rootfs-${DEVICE}.ext4.tmp"
TMP_DOCKER_KEY=""
trap 'rm -rf "${STAGE_DIR}" "${CONF_STAGE}" "${TPU_STAGE}" "${LM_STAGE}" "${VPU_STAGE}" "${GXP_STAGE}" "${CAMERA_STAGE}" "${GPU_STAGE}" "${SENSORS_STAGE}" "${GNSS_STAGE}" "${BTOP_STAGE}" "${TMP_RAW_IMG}" "${TMP_DOCKER_KEY}"' EXIT

# Note: Debian trixie ships systemd-networkd inside systemd, and netplan.io renders
# cloud-init v2 network-config (static IP + Wi-Fi) cleanly to networkd + wpa_supplicant.
# mmdebstrap --variant=minbase skips Recommends, so include systemd-timesyncd explicitly
# for non-blocking NTP clock sync on boot (systemd-time-wait-sync.service stays disabled).
PACKAGES=(
  systemd
  systemd-sysv
  systemd-resolved
  systemd-timesyncd
  netplan.io
  dbus
  udev
  kmod
  bash
  sudo
  openssh-server
  avahi-daemon
  libnss-mdns
  cloud-init
  iproute2
  iputils-ping
  ethtool
  usbutils
  nftables
  iptables
  ca-certificates
  curl
  gnupg
  e2fsprogs
  dmsetup
  wpasupplicant
  iw
  rfkill
  alsa-utils
  wpan-tools
  firmware-realtek
  python3
  python3-yaml
  zstd
  locales
  tzdata
  htop
  less
  vim-tiny
)
if [[ -n "${EXTRA_ROOTFS_PACKAGES:-}" ]]; then
  for extra_pkg in ${EXTRA_ROOTFS_PACKAGES}; do
    PACKAGES+=("${extra_pkg}")
  done
fi

EXTRA_MIRRORS=()
DOCKER_HOOKS=()
MODPROBE_HOOKS=()
TPU_HOOKS=()
LM_HOOKS=()
VPU_HOOKS=()
GXP_HOOKS=()
CAMERA_HOOKS=()
GPU_HOOKS=()
SENSORS_HOOKS=()
GNSS_HOOKS=()
BTOP_HOOKS=()
TPLG_HOOKS=()
USER_GROUPS="sudo,dialout,plugdev,kvm,audio,video,render"
ENABLE_SERVICES="systemd-networkd.service systemd-resolved.service systemd-timesyncd.service ssh.service avahi-daemon.service firstboot-setup.service mount-vendor.service mark-boot-ok.service usb-role.service charge-limit.service brownout-guard.service apt-repo-sync.service"
DISABLE_SERVICES="${DISABLE_SERVICES:-}"
DISABLE_SERVICE_HOOKS=()
if [[ -n "${DISABLE_SERVICES}" ]]; then
  DISABLE_SERVICE_HOOKS+=(
    --customize-hook="chroot \"\$1\" systemctl disable ${DISABLE_SERVICES}"
  )
  for dsvc in ${DISABLE_SERVICES}; do
    DISABLE_SERVICE_HOOKS+=(
      --customize-hook="test ! -e \"\$1/etc/systemd/system/multi-user.target.wants/${dsvc}\" && test ! -L \"\$1/etc/systemd/system/multi-user.target.wants/${dsvc}\""
    )
  done
fi

stage_device_config

# Stage overlay archive, apt-repo-sync helper, and modules archive into 0755 CONF_STAGE
# so mmdebstrap --mode=unshare hooks can read them even when REPO_ROOT / OUT_DIR sits
# beneath a 0700 parent directory (e.g. ~/.t3/worktrees or a private $HOME).
tar -C "${REPO_ROOT}/rootfs/overlay" --exclude='__pycache__' --exclude='*.pyc' -cf "${CONF_STAGE}/overlay.tar" .
DEVICE_OVERLAY="${REPO_ROOT}/devices/${DEVICE}/overlay"
if [[ -d "${DEVICE_OVERLAY}" ]]; then
  tar -C "${DEVICE_OVERLAY}" --exclude='__pycache__' --exclude='*.pyc' -rf "${CONF_STAGE}/overlay.tar" .
fi
mapfile -t DEVICE_SERVICES < <(overlay_services "${DEVICE_OVERLAY}")
for svc in "${DEVICE_SERVICES[@]}"; do
  ENABLE_SERVICES="${ENABLE_SERVICES} ${svc}"
done
install -m 0755 "${REPO_ROOT}/rootfs/overlay/usr/local/sbin/apt-repo-sync" "${CONF_STAGE}/apt-repo-sync"
install -m 0644 "${MODULES_TAR}" "${CONF_STAGE}/modules.tar.zst"
chmod 0644 "${CONF_STAGE}/overlay.tar"

if [[ -f "${CONF_STAGE}/90-headless-vendor-fw.conf" ]]; then
  MODPROBE_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/etc/modprobe.d\" && install -m 0644 '${CONF_STAGE}/90-headless-vendor-fw.conf' \"\$1/etc/modprobe.d/90-headless-vendor-fw.conf\""
  )
fi

if [[ "${INSTALL_DOCKER}" == "1" ]]; then
  # Keep public GPG key outside 0700 STAGE_DIR so mmdebstrap's unshared apt/hooks can read it.
  TMP_DOCKER_KEY="$(mktemp /tmp/headless-docker-key-XXXXXX.asc)"
  curl -fsSL --retry 3 "${DOCKER_GPG_URL}" -o "${TMP_DOCKER_KEY}"
  GOT_DOCKER_SHA="$(sha256sum "${TMP_DOCKER_KEY}" | awk '{print $1}')"
  if [[ "${GOT_DOCKER_SHA}" != "${DOCKER_GPG_SHA256}" ]]; then
    echo "ERROR: Docker GPG key SHA-256 mismatch (got ${GOT_DOCKER_SHA}, expected ${DOCKER_GPG_SHA256})" >&2
    exit 1
  fi
  chmod 0644 "${TMP_DOCKER_KEY}"

  PACKAGES+=(
    "docker-ce=${DOCKER_CE_VERSION}"
    "docker-ce-cli=${DOCKER_CE_CLI_VERSION}"
    "containerd.io=${CONTAINERD_IO_VERSION}"
    "docker-buildx-plugin=${DOCKER_BUILDX_VERSION}"
    "docker-compose-plugin=${DOCKER_COMPOSE_VERSION}"
  )
  EXTRA_MIRRORS+=("deb [signed-by=${TMP_DOCKER_KEY} arch=arm64] ${DOCKER_APT_REPO} ${DEBIAN_SUITE} stable")
  ENABLE_SERVICES="${ENABLE_SERVICES} containerd.service docker.service"
  DOCKER_HOOKS+=(
    --customize-hook="chroot \"\$1\" sh -c 'getent group docker >/dev/null || groupadd -r docker; usermod -aG docker \"${DEFAULT_USER}\"'"
    --customize-hook="install -d -m 0755 \"\$1/etc/apt/keyrings\" && install -m 0644 '${TMP_DOCKER_KEY}' \"\$1/etc/apt/keyrings/docker.asc\""
    --customize-hook="printf 'Types: deb\nURIs: %s\nSuites: %s\nComponents: stable\nArchitectures: arm64\nSigned-By: /etc/apt/keyrings/docker.asc\n' '${DOCKER_APT_REPO}' '${DEBIAN_SUITE}' > \"\$1/etc/apt/sources.list.d/docker.sources\" && chmod 0644 \"\$1/etc/apt/sources.list.d/docker.sources\""
    --customize-hook="test \"\$(chroot \"\$1\" dpkg-query -W -f='\${Version}' docker-ce)\" = '${DOCKER_CE_VERSION}'"
  )
fi

if [[ "${BUILD_TPU_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 Tensor Edge TPU shims + worker from tools/tpu/ (zero Android blobs).
  # Keep stage dir 0755 outside 0700 STAGE_DIR so mmdebstrap --mode=unshare hooks can read it.
  TPU_STAGE="$(mktemp -d /tmp/headless-tpu-build-XXXXXX)"
  chmod 0755 "${TPU_STAGE}"
  bash "${REPO_ROOT}/tools/tpu/build.sh" "${TPU_STAGE}"
  chmod 0755 "${TPU_STAGE}" "${TPU_STAGE}/shim"
  TPU_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-tpu/shim\" && install -m 0755 '${TPU_STAGE}/headless-tpu-worker' \"\$1/usr/local/lib/headless-tpu/headless-tpu-worker\" && install -m 0755 '${TPU_STAGE}/shim/libedgetpu_client.google.so' \"\$1/usr/local/lib/headless-tpu/shim/libedgetpu_client.google.so\" && install -m 0755 '${TPU_STAGE}/shim/libmetrics_logger.so' \"\$1/usr/local/lib/headless-tpu/shim/libmetrics_logger.so\" && install -m 0755 '${TPU_STAGE}/shim/liblog.so' \"\$1/usr/local/lib/headless-tpu/shim/liblog.so\""
  )
fi

if [[ "${BUILD_LM_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 LiteRT-LM Tensor NPU runner + Binder-free shims from tools/lm/ (zero Android blobs).
  LM_STAGE="$(mktemp -d /tmp/headless-lm-build-XXXXXX)"
  chmod 0755 "${LM_STAGE}"
  bash "${REPO_ROOT}/tools/lm/build.sh" "${LM_STAGE}"
  chmod 0755 "${LM_STAGE}" "${LM_STAGE}/shim"
  LM_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-lm/shim\" && install -m 0755 '${LM_STAGE}/headless-lm-worker' \"\$1/usr/local/lib/headless-lm/headless-lm-worker\" && for f in libedgetpu_client.google.so libbinder_ndk.so libandroid.so libnativewindow.so libEGL.so libGLESv2.so libGLESv3.so liblog.so libmetrics_logger.so; do install -m 0755 \"${LM_STAGE}/shim/\${f}\" \"\$1/usr/local/lib/headless-lm/shim/\${f}\"; done"
  )
fi

if [[ "${BUILD_VPU_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 Tensor G5 Chips&Media WAVE6 VPU codec worker from tools/vpu/ (zero Android blobs).
  VPU_STAGE="$(mktemp -d /tmp/headless-vpu-build-XXXXXX)"
  chmod 0755 "${VPU_STAGE}"
  bash "${REPO_ROOT}/tools/vpu/build.sh" "${VPU_STAGE}"
  chmod 0755 "${VPU_STAGE}"
  VPU_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-vpu\" && install -m 0755 '${VPU_STAGE}/headless-vpu-worker' \"\$1/usr/local/lib/headless-vpu/headless-vpu-worker\""
  )
fi

if [[ "${BUILD_GXP_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 Tensor G5 GXP Aurora DSP worker + shims from tools/gxp/ (zero Android blobs).
  GXP_STAGE="$(mktemp -d /tmp/headless-gxp-build-XXXXXX)"
  chmod 0755 "${GXP_STAGE}"
  bash "${REPO_ROOT}/tools/gxp/build.sh" "${GXP_STAGE}"
  chmod 0755 "${GXP_STAGE}" "${GXP_STAGE}/shim"
  GXP_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-gxp/shim\" && install -m 0755 '${GXP_STAGE}/headless-gxp-worker' \"\$1/usr/local/lib/headless-gxp/headless-gxp-worker\" && install -m 0755 '${GXP_STAGE}/shim/libheadless_gxp_props.so' \"\$1/usr/local/lib/headless-gxp/shim/libheadless_gxp_props.so\" && install -m 0755 '${GXP_STAGE}/shim/gxp_metrics_logger.so' \"\$1/usr/local/lib/headless-gxp/shim/gxp_metrics_logger.so\""
  )
fi

if [[ "${BUILD_CAMERA_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 Pixel camera HAL shims + capture worker from tools/camera/ (zero Android blobs).
  CAMERA_STAGE="$(mktemp -d /tmp/headless-camera-build-XXXXXX)"
  chmod 0755 "${CAMERA_STAGE}"
  bash "${REPO_ROOT}/tools/camera/build.sh" "${CAMERA_STAGE}"
  chmod 0755 "${CAMERA_STAGE}" "${CAMERA_STAGE}/shim"
  CAMERA_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-camera/shim\" && install -m 0755 '${CAMERA_STAGE}/headless-camera-worker' \"\$1/usr/local/lib/headless-camera/headless-camera-worker\" && install -m 0755 '${CAMERA_STAGE}/shim/usf_spectral_api.so' \"\$1/usr/local/lib/headless-camera/shim/usf_spectral_api.so\" && install -m 0755 '${CAMERA_STAGE}/shim/libheadless_catpipe_shim.so' \"\$1/usr/local/lib/headless-camera/shim/libheadless_catpipe_shim.so\""
  )
fi

if [[ "${BUILD_GPU_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 Mali-G78 MP20 OpenCL 3.0 worker from tools/gpu/ (zero Android blobs).
  GPU_STAGE="$(mktemp -d /tmp/headless-gpu-build-XXXXXX)"
  chmod 0755 "${GPU_STAGE}"
  bash "${REPO_ROOT}/tools/gpu/build.sh" "${GPU_STAGE}"
  chmod 0755 "${GPU_STAGE}"
  GPU_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-gpu\" && install -m 0755 '${GPU_STAGE}/headless-gpu-worker' \"\$1/usr/local/lib/headless-gpu/headless-gpu-worker\""
  )
fi

if [[ "${BUILD_SENSORS_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 AoC Context Hub USF sensor worker + shim from tools/sensors/ (zero Android blobs).
  SENSORS_STAGE="$(mktemp -d /tmp/headless-sensors-build-XXXXXX)"
  chmod 0755 "${SENSORS_STAGE}"
  bash "${REPO_ROOT}/tools/sensors/build.sh" "${SENSORS_STAGE}"
  chmod 0755 "${SENSORS_STAGE}" "${SENSORS_STAGE}/shim"
  SENSORS_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-sensors/shim\" && install -m 0755 '${SENSORS_STAGE}/headless-sensors-worker' \"\$1/usr/local/lib/headless-sensors/headless-sensors-worker\" && install -m 0755 '${SENSORS_STAGE}/shim/libheadless_nobinder.so' \"\$1/usr/local/lib/headless-sensors/shim/libheadless_nobinder.so\""
  )
fi

if [[ "${BUILD_GNSS_RUNTIME}" == "1" ]]; then
  # Build pure-bionic arm64 GNSS standalone shims (GS101 BCM47765 + Tensor G5 SLSI gnssd) from tools/gnss/ (zero Android blobs).
  GNSS_STAGE="$(mktemp -d /tmp/headless-gnss-build-XXXXXX)"
  chmod 0755 "${GNSS_STAGE}"
  bash "${REPO_ROOT}/tools/gnss/build.sh" "${GNSS_STAGE}"
  chmod 0755 "${GNSS_STAGE}" "${GNSS_STAGE}/shim"
  GNSS_HOOKS+=(
    --customize-hook="install -d -m 0755 \"\$1/usr/local/lib/headless-gnss/shim\" && for f in libheadless_gnss_stubs.so libcom.android.tethering.connectivity_native.so libcustomgnss.so libsitril-gps.so; do install -m 0755 \"${GNSS_STAGE}/shim/\${f}\" \"\$1/usr/local/lib/headless-gnss/shim/\${f}\"; done"
  )
fi

if [[ "${INSTALL_BTOP}" == "1" ]]; then
  # Build (or reuse prebuilt) Pixel-aware arm64 btop .deb and bake it into fresh rootfs images.
  BTOP_STAGE="$(mktemp -d /tmp/headless-btop-stage-XXXXXX)"
  chmod 0755 "${BTOP_STAGE}"
  if [[ -n "${BTOP_DEB_PATH}" ]]; then
    if [[ ! -f "${BTOP_DEB_PATH}" ]]; then
      echo "ERROR: BTOP_DEB_PATH does not exist: ${BTOP_DEB_PATH}" >&2
      exit 1
    fi
    install -m 0644 "${BTOP_DEB_PATH}" "${BTOP_STAGE}/btop.deb"
  else
    bash "${REPO_ROOT}/packages/btop/build-deb.sh" "${BTOP_STAGE}"
    BUILT_BTOP_DEB="${BTOP_STAGE}/btop_${BTOP_DEB_VERSION}_arm64.deb"
    if [[ ! -f "${BUILT_BTOP_DEB}" ]]; then
      echo "ERROR: expected built btop .deb missing: ${BUILT_BTOP_DEB}" >&2
      exit 1
    fi
    install -m 0644 "${BUILT_BTOP_DEB}" "${BTOP_STAGE}/btop.deb"
  fi
  chmod 0644 "${BTOP_STAGE}/btop.deb"
  BTOP_DEB_SHA256="$(sha256sum "${BTOP_STAGE}/btop.deb" | awk '{print $1}')"
  printf '%s  btop_%s_arm64.deb\n' "${BTOP_DEB_SHA256}" "${BTOP_DEB_VERSION}" > "${ROOTFS_OUT}/btop-deb.sha256"
  chmod 0644 "${ROOTFS_OUT}/btop-deb.sha256"
  BTOP_HOOKS+=(
    --customize-hook="install -m 0644 '${BTOP_STAGE}/btop.deb' \"\$1/tmp/headless-btop.deb\" && chroot \"\$1\" dpkg -i /tmp/headless-btop.deb && rm -f \"\$1/tmp/headless-btop.deb\""
    --customize-hook="test \"\$(chroot \"\$1\" dpkg-query -W -f='\${Version}' btop)\" = '${BTOP_DEB_VERSION}'"
    --customize-hook="audit_out=\"\$(chroot \"\$1\" dpkg --audit)\" && test -z \"\${audit_out}\""
  )
fi

# AudioReach sound card topology: expand the m4 macros here, compile with Debian's alsatplg.
if [[ -n "${AUDIOREACH_TPLG_BUILD:-}" ]]; then
  command -v m4 >/dev/null || { echo "ERROR: m4 is needed to build the sound card topology" >&2; exit 1; }
  TPLG_DST="/usr/lib/firmware/${AUDIOREACH_TPLG_BUILD%%=*}"
  git init -q "${CONF_STAGE}/audioreach-topology"
  git -C "${CONF_STAGE}/audioreach-topology" fetch -q --depth=1 "${AUDIOREACH_TPLG_REPO}" "${AUDIOREACH_TPLG_COMMIT}"
  git -C "${CONF_STAGE}/audioreach-topology" checkout -q FETCH_HEAD
  (
    cd "${CONF_STAGE}/audioreach-topology"
    unset M4PATH
    m4 "${REPO_ROOT}/${AUDIOREACH_TPLG_BUILD#*=}"
  ) > "${CONF_STAGE}/topology.conf"
  chmod 0644 "${CONF_STAGE}/topology.conf"
  TPLG_HOOKS+=(
    --customize-hook="install -m 0644 '${CONF_STAGE}/topology.conf' \"\$1/tmp/topology.conf\" && install -d -m 0755 \"\$1${TPLG_DST%/*}\" && chroot \"\$1\" alsatplg -c /tmp/topology.conf -o '${TPLG_DST}' && rm -f \"\$1/tmp/topology.conf\" && test -s \"\$1${TPLG_DST}\" && chmod 0644 \"\$1${TPLG_DST}\""
  )
fi

SYSTEM_BUNDLE_ARGS=(
  --device "${DEVICE}"
  --overlay-dir "${REPO_ROOT}/rootfs/overlay"
  --conf-stage "${CONF_STAGE}"
  --output-tar "${ROOTFS_OUT}/headless-phone-system-${DEVICE}.tar.zst"
  --output-manifest "${CONF_STAGE}/installed-system-manifest.json"
)
if [[ -d "${DEVICE_OVERLAY}" ]]; then
  SYSTEM_BUNDLE_ARGS+=(--extra-overlay-dir "${DEVICE_OVERLAY}")
fi
for svc in "${DEVICE_SERVICES[@]}"; do
  SYSTEM_BUNDLE_ARGS+=(--enable-service "${svc}")
done
if [[ -n "${HEADLESS_VERSION:-}" ]]; then
  SYSTEM_BUNDLE_ARGS+=(--version "${HEADLESS_VERSION}")
fi
if [[ -n "${GITHUB_SHA:-}" ]]; then
  SYSTEM_BUNDLE_ARGS+=(--git-sha "${GITHUB_SHA}")
fi
if [[ -n "${TPU_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--tpu-stage "${TPU_STAGE}"); fi
if [[ -n "${LM_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--lm-stage "${LM_STAGE}"); fi
if [[ -n "${VPU_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--vpu-stage "${VPU_STAGE}"); fi
if [[ -n "${GXP_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--gxp-stage "${GXP_STAGE}"); fi
if [[ -n "${CAMERA_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--camera-stage "${CAMERA_STAGE}"); fi
if [[ -n "${GPU_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--gpu-stage "${GPU_STAGE}"); fi
if [[ -n "${SENSORS_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--sensors-stage "${SENSORS_STAGE}"); fi
if [[ -n "${GNSS_STAGE}" ]]; then SYSTEM_BUNDLE_ARGS+=(--gnss-stage "${GNSS_STAGE}"); fi

echo "=== Packaging headless-phone-system-${DEVICE}.tar.zst OTA bundle ==="
python3 "${REPO_ROOT}/rootfs/build_system_bundle.py" "${SYSTEM_BUNDLE_ARGS[@]}"
chmod 0644 "${CONF_STAGE}/installed-system-manifest.json"

PKG_CSV="$(IFS=,; echo "${PACKAGES[*]}")"

echo "=== Bootstrapping Debian ${DEBIAN_SUITE} (arm64, mode=${BOOTSTRAP_MODE}, docker=${INSTALL_DOCKER}) for ${DEVICE} ==="
mmdebstrap \
  --mode="${BOOTSTRAP_MODE}" \
  --architectures=arm64 \
  --variant=minbase \
  --components="main,non-free-firmware" \
  --include="${PKG_CSV}" \
  --customize-hook="set -eu; tar --keep-directory-symlink --no-same-owner --no-same-permissions -C \"\$1\" -xf '${CONF_STAGE}/overlay.tar'; for d in \"\$1/etc/headless-phone\" \"\$1/etc/cloud/cloud.cfg.d\" \"\$1/etc/ssh/sshd_config.d\" \"\$1/etc/sysctl.d\" \"\$1/etc/systemd\" \"\$1/etc/tmpfiles.d\" \"\$1/etc/udev/rules.d\" \"\$1/etc/modules-load.d\" \"\$1/etc/modprobe.d\"; do if [ -d \"\$d\" ]; then find \"\$d\" -type f -exec chmod 0644 {} +; fi; done; bash '${CONF_STAGE}/apt-repo-sync' --root \"\$1\"" \
  --customize-hook="install -d -m 0755 \"\$1/etc/headless-phone\" && install -m 0644 '${CONF_STAGE}/distro' \"\$1/etc/headless-phone/distro\" && install -m 0644 '${CONF_STAGE}/device' \"\$1/etc/headless-phone/device\" && install -m 0644 '${CONF_STAGE}/factory-user' \"\$1/etc/headless-phone/factory-user\" && install -m 0644 '${CONF_STAGE}/device.conf' \"\$1/etc/headless-phone/device.conf\" && install -m 0644 '${CONF_STAGE}/bootctrl.conf' \"\$1/etc/headless-phone/bootctrl.conf\" && install -m 0644 '${CONF_STAGE}/vendor.conf' \"\$1/etc/headless-phone/vendor.conf\"" \
  --customize-hook="printf '%s\n' 'headless-phone' > \"\$1/etc/hostname\"" \
  --customize-hook="tar --keep-directory-symlink --zstd -xf '${CONF_STAGE}/modules.tar.zst' -C \"\$1\"" \
  --customize-hook="chroot \"\$1\" sh -c 'for g in plugdev kvm audio video render; do getent group \"\$g\" >/dev/null || groupadd -r \"\$g\"; done; useradd -m -s /bin/bash -G ${USER_GROUPS} \"${DEFAULT_USER}\"'" \
  --customize-hook="printf '%s:%s\n' '${DEFAULT_USER}' '${DEFAULT_PASS}' | chroot \"\$1\" chpasswd" \
  --customize-hook="printf '%s ALL=(ALL) NOPASSWD:ALL\n' '${DEFAULT_USER}' > \"\$1/etc/sudoers.d/90-headless-phone\" && chmod 0440 \"\$1/etc/sudoers.d/90-headless-phone\"" \
  --customize-hook="chroot \"\$1\" passwd -l root" \
  --customize-hook="chmod 0644 \"\$1/usr/local/lib/\"headless_*.py && find \"\$1/usr/local/bin\" \"\$1/usr/local/sbin\" -maxdepth 1 -type f -exec chmod 0755 {} + && ln -sf /usr/local/sbin/cloud-init-lite \"\$1/usr/local/bin/cloud-init\" && install -d -m 0755 \"\$1/var/lib/headless-phone\" && install -m 0644 '${CONF_STAGE}/installed-system-manifest.json' \"\$1/var/lib/headless-phone/installed-system-manifest.json\"" \
  --customize-hook="rm -f \"\$1/etc/ssh/ssh_host_\"*_key \"\$1/etc/ssh/ssh_host_\"*_key.pub" \
  --customize-hook="rm -f \"\$1/etc/machine-id\" \"\$1/var/lib/dbus/machine-id\" && : > \"\$1/etc/machine-id\"" \
  --customize-hook="install -d -m 0700 -o 0 -g 0 \"\$1/var/lib/cloud/seed/nocloud\"" \
  --customize-hook="chroot \"\$1\" systemctl enable ${ENABLE_SERVICES}" \
  --customize-hook="chroot \"\$1\" systemctl mask systemd-backlight@.service" \
  "${DISABLE_SERVICE_HOOKS[@]}" \
  --customize-hook="ln -sf /run/systemd/resolve/stub-resolv.conf \"\$1/etc/resolv.conf\"" \
  --customize-hook="printf 'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s %s main non-free-firmware\ndeb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s %s-updates main non-free-firmware\ndeb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://security.debian.org/debian-security %s-security main non-free-firmware\n' '${DEBIAN_MIRROR}' '${DEBIAN_SUITE}' '${DEBIAN_MIRROR}' '${DEBIAN_SUITE}' '${DEBIAN_SUITE}' > \"\$1/etc/apt/sources.list\" && chmod 0644 \"\$1/etc/apt/sources.list\"" \
  "${MODPROBE_HOOKS[@]}" \
  "${DOCKER_HOOKS[@]}" \
  "${TPU_HOOKS[@]}" \
  "${LM_HOOKS[@]}" \
  "${VPU_HOOKS[@]}" \
  "${GXP_HOOKS[@]}" \
  "${CAMERA_HOOKS[@]}" \
  "${GPU_HOOKS[@]}" \
  "${SENSORS_HOOKS[@]}" \
  "${GNSS_HOOKS[@]}" \
  "${BTOP_HOOKS[@]}" \
  "${TPLG_HOOKS[@]}" \
  --customize-hook="test -L \"\$1/lib\" && chroot \"\$1\" test -e /lib/ld-linux-aarch64.so.1 && chroot \"\$1\" sh -c 'ls /lib/modules/*/modules.dep >/dev/null'" \
  --customize-hook="test ! -s \"\$1/etc/machine-id\"" \
  --customize-hook="test \"\$(readlink \"\$1/etc/resolv.conf\")\" = /run/systemd/resolve/stub-resolv.conf" \
  --customize-hook="test -x \"\$1/usr/lib/systemd/systemd-timesyncd\" && test -f \"\$1/usr/lib/systemd/system/systemd-timesyncd.service\" && test -f \"\$1/etc/systemd/timesyncd.conf\"" \
  --customize-hook="test \"\$(readlink \"\$1/etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service\")\" = /usr/lib/systemd/system/systemd-timesyncd.service" \
  --customize-hook="test \"\$(readlink \"\$1/etc/systemd/system/dbus-org.freedesktop.timesync1.service\")\" = /usr/lib/systemd/system/systemd-timesyncd.service" \
  --customize-hook="test ! -e \"\$1/etc/systemd/system/sysinit.target.wants/systemd-time-wait-sync.service\" && test ! -L \"\$1/etc/systemd/system/sysinit.target.wants/systemd-time-wait-sync.service\"" \
  --customize-hook="test \"\$(readlink \"\$1/usr/local/bin/cloud-init\")\" = /usr/local/sbin/cloud-init-lite" \
  --customize-hook="test -x \"\$1/usr/local/sbin/os-upgrade\" && test -x \"\$1/usr/local/sbin/brownout-guard\"" \
  --customize-hook="test -s \"\$1/var/lib/headless-phone/installed-system-manifest.json\"" \
  "${DEBIAN_SUITE}" \
  "${STAGE_DIR}/rootfs.tar" \
  "${DEBIAN_MIRROR}" \
  "${EXTRA_MIRRORS[@]}"

echo "=== Building ext4 + Android sparse userdata images (${ROOTFS_SIZE}) ==="
RAW_IMG="${ROOTFS_OUT}/rootfs-${DEVICE}.ext4"
SPARSE_IMG="${ROOTFS_OUT}/userdata-${DEVICE}.simg"

if [[ "${BOOTSTRAP_MODE}" == "root" ]]; then
  mkdir -p "${STAGE_DIR}/tree"
  tar --numeric-owner -xf "${STAGE_DIR}/rootfs.tar" -C "${STAGE_DIR}/tree"
  test "$(stat -c '%u:%g' "${STAGE_DIR}/tree/home/${DEFAULT_USER}")" = '1000:1000'
  truncate -s "${ROOTFS_SIZE}" "${TMP_RAW_IMG}"
  mkfs.ext4 -q -F -L "${ROOTFS_LABEL}" -d "${STAGE_DIR}/tree" "${TMP_RAW_IMG}"
  mv -f "${TMP_RAW_IMG}" "${RAW_IMG}"
else
  # Inside mmdebstrap --unshare-helper, namespace UID 0 maps to the first subuid
  # (not the invoking user), so create & clean the temporary tree inside /tmp
  # within the namespace, stream rootfs.tar in via stdin, and stream the ext4
  # image out via stdout so RAW_IMG stays owned by the invoking user.
  mmdebstrap --unshare-helper bash -c '
    set -euo pipefail
    PACK_TMP="$(mktemp -d /tmp/headless-pack-XXXXXX)"
    trap "rm -rf \"${PACK_TMP}\"" EXIT
    mkdir -p "${PACK_TMP}/tree"
    # User namespaces cannot mknod device nodes; initramfs mounts devtmpfs over /dev.
    tar --numeric-owner --exclude="./dev/*" -xf - -C "${PACK_TMP}/tree" >&2
    mkdir -p "${PACK_TMP}/tree/dev"
    test "$(stat -c "%u:%g" "${PACK_TMP}/tree/home/$1")" = "1000:1000"
    truncate -s "$2" "${PACK_TMP}/rootfs.ext4"
    mkfs.ext4 -q -F -L "$3" -d "${PACK_TMP}/tree" "${PACK_TMP}/rootfs.ext4" >&2
    cat "${PACK_TMP}/rootfs.ext4"
  ' _ "${DEFAULT_USER}" "${ROOTFS_SIZE}" "${ROOTFS_LABEL}" \
    < "${STAGE_DIR}/rootfs.tar" \
    | dd of="${TMP_RAW_IMG}" bs=4M conv=sparse status=none
  mv -f "${TMP_RAW_IMG}" "${RAW_IMG}"
fi

img2simg "${RAW_IMG}" "${SPARSE_IMG}"

echo "=== Rootfs build complete ==="
ls -lh "${ROOTFS_OUT}"
