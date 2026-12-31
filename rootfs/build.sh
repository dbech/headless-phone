#!/usr/bin/env bash
# Generic rootfs dispatcher and shared helpers for headless-phone.
#
# Supported distros are registered centrally in rootfs/distros.json; each distro
# implements its own builder under rootfs/<distro>/build.sh.
#
# Usage:
#   rootfs/build.sh [--distro <name>] (--base | <device>)
#
# Environment variables:
#   DISTRO         Target rootfs distro (default: debian)
#   OUT_DIR        Directory containing boot/modules-*.tar.zst (default: <repo>/out/<device>)
#   ROOTFS_SIZE    Initial ext4 image size before first-boot resize2fs
#   BOOTSTRAP_MODE auto (default: root if uid=0 else unshare) | unshare | root
#   DEFAULT_USER   Default admin user (default: admin)
#   DEFAULT_PASS   Default first-boot SSH password (default: headless)

set -euo pipefail

_rootfs_repo_root() {
  if [[ -n "${REPO_ROOT:-}" ]]; then
    printf '%s\n' "${REPO_ROOT}"
  else
    (cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
  fi
}

distro_registry_list() {
  local repo_root
  repo_root="$(_rootfs_repo_root)"
  python3 "${repo_root}/tools/distros.py" --repo-root "${repo_root}" list
}

distro_registry_default() {
  local repo_root
  repo_root="$(_rootfs_repo_root)"
  python3 "${repo_root}/tools/distros.py" --repo-root "${repo_root}" default
}

distro_registry_verification_vars() {
  local repo_root
  repo_root="$(_rootfs_repo_root)"
  python3 "${repo_root}/tools/distros.py" --repo-root "${repo_root}" verification-vars
}

distro_registry_field() {
  local distro="$1" field="$2" repo_root
  repo_root="$(_rootfs_repo_root)"
  python3 "${repo_root}/tools/distros.py" --repo-root "${repo_root}" field "${distro}" "${field}"
}

distro_verification_var_name() {
  local distro="$1" var_name
  if ! var_name="$(distro_registry_field "${distro}" verification_env_var 2>/dev/null)"; then
    echo "ERROR: distro '${distro}' is not registered in rootfs/distros.json" >&2
    return 1
  fi
  if [[ ! "${var_name}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
    echo "ERROR: invalid verification_env_var '${var_name}' for distro '${distro}'" >&2
    return 1
  fi
  printf '%s\n' "${var_name}"
}

# Shared across all rootfs/<distro>/build.sh builders. Keep boot layout and firmware policy identical.
stage_device_config() {
  # Stage device metadata and modprobe files directly on the host so arbitrary characters
  # (e.g. apostrophes in DEVICE_NAME) are never interpolated into bootstrap hook shell strings.
  printf '%s\n' "${DISTRO}" > "${CONF_STAGE}/distro"
  printf '%s\n' "${DEVICE}" > "${CONF_STAGE}/device"
  printf '%s\n' "${DEFAULT_USER}" > "${CONF_STAGE}/factory-user"
  local DEFAULT_HAS_VENDOR_BOOT="0" REQUIRES_VENDOR_BOOT_MODULES="0" mod
  local bootctrl_backend="${BOOTCTRL_BACKEND:-none}"
  local bootctrl_bootloaders="${BOOTCTRL_ALLOW_BOOTLOADERS:-}"
  local bootctrl_abl="${BOOTCTRL_ALLOW_ABL_SHA256:-}" bootctrl_xbl="${BOOTCTRL_ALLOW_XBL_SHA256:-}"
  local bootctrl_slot_switch="${BOOTCTRL_ALLOW_SLOT_SWITCH:-1}"
  local default_distro ver_var ver_val
  default_distro="$(distro_registry_default)"
  # BOOTCTRL_* in device.env is qualified on the default OS (Debian). Any non-default
  # distro gets no bootloader writes until its own <DISTRO>_VERIFICATION_STATUS="verified".
  if [[ "${DISTRO}" != "${default_distro}" ]]; then
    ver_var="$(distro_verification_var_name "${DISTRO}")"
    if [[ "${ver_var}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
      ver_val="${!ver_var:-experimental}"
    else
      ver_val="experimental"
    fi
    if [[ "${ver_val}" != "verified" ]]; then
      bootctrl_backend="none"
      bootctrl_bootloaders="" bootctrl_abl="" bootctrl_xbl=""
      bootctrl_slot_switch="0"
    fi
  fi
  if (( ${BOOT_HEADER_VERSION:-4} >= 3 )); then
    DEFAULT_HAS_VENDOR_BOOT="1"
  fi
  local repo_root
  repo_root="$(_rootfs_repo_root)"
  if [[ -f "${repo_root}/devices/${DEVICE}/modules.boot" ]] && grep -Eq '^[[:space:]]*[^#[:space:]]' "${repo_root}/devices/${DEVICE}/modules.boot"; then
    REQUIRES_VENDOR_BOOT_MODULES="1"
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
    printf 'BOOT_SHIM=%s\n' "${BOOT_SHIM:-}"
    printf 'ROOTFS_PARTITION=%s\n' "${ROOTFS_PARTITION:-userdata}"
    printf 'ROOTFS_LABEL=%s\n' "${ROOTFS_LABEL:-headless-root}"
    printf 'REQUIRES_VENDOR_BOOT_MODULES=%s\n' "${REQUIRES_VENDOR_BOOT_MODULES}"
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

resolve_headless_pkg_version() {
  local repo_root="${1:-$(_rootfs_repo_root)}"
  if [[ -f "${repo_root}/packages/_pkg_common.sh" ]]; then
    (
      # shellcheck source=../packages/_pkg_common.sh
      source "${repo_root}/packages/_pkg_common.sh"
      resolve_headless_pkg_version "${repo_root}"
    )
    return $?
  fi
  if [[ -n "${HEADLESS_PKG_VERSION:-}" ]]; then
    printf '%s\n' "${HEADLESS_PKG_VERSION}"
  elif [[ "${HEADLESS_VERSION:-}" =~ ^v([0-9][A-Za-z0-9.+~:-]*)$ ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
  else
    local next_release="${HEADLESS_NEXT_RELEASE:-}"
    if [[ -z "${next_release}" && -f "${repo_root}/packages/VERSIONS.env" ]]; then
      next_release="$(
        # shellcheck source=/dev/null
        source "${repo_root}/packages/VERSIONS.env"
        printf '%s' "${HEADLESS_NEXT_RELEASE:-}"
      )"
    fi
    if [[ -z "${next_release}" ]]; then
      echo "ERROR: HEADLESS_NEXT_RELEASE is unset (check ${repo_root}/packages/VERSIONS.env)" >&2
      return 1
    fi
    local commit_stamp short_sha
    commit_stamp="$(TZ=UTC git -C "${repo_root}" show -s --format=%cd --date=format:%Y%m%d%H%M HEAD 2>/dev/null || date -u +%Y%m%d%H%M)"
    short_sha="$(git -C "${repo_root}" rev-parse --short=7 HEAD 2>/dev/null || echo 'local')"
    printf '%s\n' "${next_release}~git${commit_stamp}.${short_sha}"
  fi
}

load_device_profile() {
  local repo_root
  repo_root="$(_rootfs_repo_root)"
  if ! [[ "${DEVICE}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    echo "ERROR: invalid device name '${DEVICE}'" >&2
    exit 1
  fi
  DEVICE_ENV="${repo_root}/devices/${DEVICE}/device.env"
  if [[ ! -f "${DEVICE_ENV}" ]]; then
    echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
    exit 1
  fi
  # Prevent caller environment from overriding declared distros or promoting experimental distros.
  unset SUPPORTED_DISTROS
  local vvar
  while IFS= read -r vvar; do
    [[ -n "${vvar}" ]] && unset "${vvar}"
  done < <(distro_registry_verification_vars)
  # shellcheck source=/dev/null
  source "${repo_root}/kernel/VERSIONS.env"
  # shellcheck source=/dev/null
  source "${repo_root}/packages/VERSIONS.env"
  # shellcheck source=/dev/null
  source "${repo_root}/packages/btop/VERSIONS.env"
  # shellcheck source=/dev/null
  source "${DEVICE_ENV}"
  local default_distro _supported_distros
  default_distro="$(distro_registry_default)"
  _supported_distros="$(printf '%s' "${SUPPORTED_DISTROS:-${default_distro}}" | tr '\t\n' '  ')"
  if [[ " ${_supported_distros} " != *" ${DISTRO} "* && "${ALLOW_UNSUPPORTED_DISTRO:-0}" != 1 ]]; then
    echo "ERROR: ${DEVICE} does not support distro '${DISTRO}' (supported: ${SUPPORTED_DISTROS:-${default_distro}})" >&2
    exit 1
  fi
}

if (return 0 2>/dev/null); then return 0; fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

usage() {
  local distros_pipe default_distro
  distros_pipe="$(distro_registry_list | paste -sd '|' -)"
  default_distro="$(distro_registry_default)"
  echo "Usage: rootfs/build.sh [--distro ${distros_pipe}] [--base | <device>]"
  echo "Defaults to DISTRO=${default_distro} and device raven. --distro / --base may appear in any order."
}

DEFAULT_DISTRO="$(distro_registry_default)"
DISTRO="${DISTRO-${DEFAULT_DISTRO}}"
DEVICE=""
BASE_MODE="0"
while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --base) BASE_MODE="1" ;;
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
if [[ "${BASE_MODE}" == "1" && -n "${DEVICE}" ]]; then
  echo "ERROR: --base cannot be combined with a device codename ('${DEVICE}')" >&2
  exit 1
fi
if [[ "${BASE_MODE}" == "0" ]]; then
  DEVICE="${DEVICE:-raven}"
fi

BUILDER_REL=""
if ! BUILDER_REL="$(distro_registry_field "${DISTRO}" builder 2>/dev/null)"; then
  DISTROS_CSV="$(distro_registry_list | paste -sd ', ' -)"
  echo "ERROR: invalid distro '${DISTRO}' (supported: ${DISTROS_CSV})" >&2
  exit 1
fi
BUILDER_PATH="${REPO_ROOT}/${BUILDER_REL}"
if [[ ! -f "${BUILDER_PATH}" ]]; then
  echo "ERROR: missing rootfs builder for distro '${DISTRO}': ${BUILDER_PATH}" >&2
  exit 1
fi

# Each distro entry point loads and validates its own profile, preserving the
# caller's environment before distro-specific defaults can take effect.
if [[ "${BASE_MODE}" == "1" ]]; then
  exec bash "${BUILDER_PATH}" --base
fi
exec bash "${BUILDER_PATH}" "${DEVICE}"
