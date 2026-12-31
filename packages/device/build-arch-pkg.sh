#!/usr/bin/env bash
# Build a per-device `headless-phone-device-<codename>` Arch Linux ARM aarch64
# package (.pkg.tar.zst) containing device metadata (/etc/headless-phone/{device,
# device.conf,bootctrl.conf,vendor.conf}), modprobe/device overlay rules
# (/usr/lib/...), Arch device package dependencies, and compiled pure-bionic
# accelerator workers/shims (/usr/lib/headless-phone/<subsys>/).
#
# Preserves the ARCH_VERIFICATION_STATUS bootctrl gate: experimental Arch profiles
# never emit active BOOTCTRL_BACKEND writes.
#
# CRITICAL Arch FHS rule: NEVER emit /usr/sbin/ or /usr/local/ paths.
#
# Usage:
#   packages/device/build-arch-pkg.sh --device <codename> --version <ver> \
#     [--pkgrel <rel>] [--runtime-root <dir>] [--skip-runtimes] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

DEVICE=""
VERSION=""
PKGREL=""
RUNTIME_ROOT=""
SKIP_RUNTIMES="0"
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/device/build-arch-pkg.sh --device <codename> --version <ver> [--pkgrel <rel>] [--runtime-root <dir>] [--skip-runtimes] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
    --pkgrel) PKGREL="${2:-}"; shift 2 ;;
    --runtime-root) RUNTIME_ROOT="${2:-}"; shift 2 ;;
    --skip-runtimes) SKIP_RUNTIMES="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown flag '$1'" >&2; exit 2 ;;
    *)
      if [[ -n "${OUT_DIR}" ]]; then
        echo "ERROR: unexpected extra argument '$1'" >&2; exit 2
      fi
      OUT_DIR="$1"; shift ;;
  esac
done

if [[ -z "${DEVICE}" || -z "${VERSION}" ]]; then
  usage >&2
  exit 2
fi
if ! [[ "${DEVICE}" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; then
  echo "ERROR: invalid device codename '${DEVICE}'" >&2
  exit 2
fi

DEVICE_DIR="${REPO_ROOT}/devices/${DEVICE}"
DEVICE_ENV="${DEVICE_DIR}/device.env"
if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

# Prevent caller environment from promoting an experimental Arch profile or injecting bootctrl vars.
unset SUPPORTED_DISTROS ARCH_VERIFICATION_STATUS ARCH_ENABLE_SERVICES DISABLE_SERVICES \
  BOOTCTRL_BACKEND BOOTCTRL_ALLOW_BOOTLOADERS BOOTCTRL_ALLOW_ABL_SHA256 \
  BOOTCTRL_ALLOW_XBL_SHA256 BOOTCTRL_ALLOW_SLOT_SWITCH
# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

VER_ARGS=(sanitize-version "${VERSION}")
if [[ -n "${PKGREL}" ]]; then
  VER_ARGS+=(--pkgrel "${PKGREL}")
fi
read -r PKGVER RESOLVED_PKGREL < <(python3 "${REPO_ROOT}/packages/_arch_pkg.py" "${VER_ARGS[@]}")

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/device-arch}"
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${REPO_ROOT}" log -1 --format=%ct 2>/dev/null || date +%s)}"
export TZ="UTC"
export LC_ALL="C"

WORK_DIR="$(mktemp -d /tmp/headless-device-arch-XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT

PKG_NAME="headless-phone-device-${DEVICE}"
PKG_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${PKG_ROOT}/etc/headless-phone" \
  "${PKG_ROOT}/usr/lib/headless-phone" \
  "${PKG_ROOT}/usr/share/licenses/${PKG_NAME}"

# 1. Generate device metadata files under /etc/headless-phone/ with Arch bootctrl gate.
DEFAULT_HAS_VENDOR_BOOT="0"
if (( ${BOOT_HEADER_VERSION:-4} >= 3 )); then
  DEFAULT_HAS_VENDOR_BOOT="1"
fi
REQUIRES_VENDOR_BOOT_MODULES="0"
if [[ -f "${REPO_ROOT}/devices/${DEVICE}/modules.boot" ]] && grep -Eq '^[[:space:]]*[^#[:space:]]' "${REPO_ROOT}/devices/${DEVICE}/modules.boot"; then
  REQUIRES_VENDOR_BOOT_MODULES="1"
fi

BOOTCTRL_BACKEND_VAL="${BOOTCTRL_BACKEND:-none}"
BOOTCTRL_BOOTLOADERS_VAL="${BOOTCTRL_ALLOW_BOOTLOADERS:-}"
BOOTCTRL_ABL_VAL="${BOOTCTRL_ALLOW_ABL_SHA256:-}"
BOOTCTRL_XBL_VAL="${BOOTCTRL_ALLOW_XBL_SHA256:-}"
BOOTCTRL_SLOT_SWITCH_VAL="${BOOTCTRL_ALLOW_SLOT_SWITCH:-1}"

# BOOTCTRL_* in device.env is qualified on Debian. Arch receives no bootloader
# writes until its canonical verification var (ARCH_VERIFICATION_STATUS) passes its hardware gate.
ARCH_VER_VAR="$(python3 "${REPO_ROOT}/tools/distros.py" --repo-root "${REPO_ROOT}" field arch verification_env_var)"
ARCH_VER_STATUS="experimental"
if [[ "${ARCH_VER_VAR}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
  ARCH_VER_STATUS="${!ARCH_VER_VAR:-experimental}"
fi
if [[ "${ARCH_VER_STATUS}" != "verified" ]]; then
  BOOTCTRL_BACKEND_VAL="none"
  BOOTCTRL_BOOTLOADERS_VAL=""
  BOOTCTRL_ABL_VAL=""
  BOOTCTRL_XBL_VAL=""
  BOOTCTRL_SLOT_SWITCH_VAL="0"
fi

printf '%s\n' "${DEVICE}" > "${PKG_ROOT}/etc/headless-phone/device"
{
  printf 'OS_DISTRO=arch\n'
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
  printf 'ROOTFS_PARTITION=%s\n' "${ROOTFS_PARTITION:-userdata}"
  printf 'ROOTFS_LABEL=%s\n' "${ROOTFS_LABEL:-headless-root}"
  printf 'REQUIRES_VENDOR_BOOT_MODULES=%s\n' "${REQUIRES_VENDOR_BOOT_MODULES}"
  printf 'REQUIRED_DTB_SYMBOLS=%s\n' "${REQUIRED_DTB_SYMBOLS:-}"
  printf 'CHARGE_LIMIT_ENABLED=%s\n' "${CHARGE_LIMIT_ENABLED:-1}"
} > "${PKG_ROOT}/etc/headless-phone/device.conf"
{
  printf 'BOOTCTRL_BACKEND=%s\n' "${BOOTCTRL_BACKEND_VAL}"
  printf 'BOOT_DEVICE=%s\n' "${BOOT_DEVICE:-}"
  printf 'BOOTCTRL_ALLOW_BOOTLOADERS=%s\n' "${BOOTCTRL_BOOTLOADERS_VAL}"
  printf 'BOOTCTRL_ALLOW_ABL_SHA256=%s\n' "${BOOTCTRL_ABL_VAL}"
  printf 'BOOTCTRL_ALLOW_XBL_SHA256=%s\n' "${BOOTCTRL_XBL_VAL}"
  printf 'BOOTCTRL_ALLOW_SLOT_SWITCH=%s\n' "${BOOTCTRL_SLOT_SWITCH_VAL}"
} > "${PKG_ROOT}/etc/headless-phone/bootctrl.conf"
{
  printf 'WIFI_MODULE=%s\n' "${WIFI_MODULE:-}"
  printf 'VENDOR_MODULES=%s\n' "${VENDOR_MODULES:-}"
  printf 'QCOM_FIRMWARE_SUBDIR=%s\n' "${QCOM_FIRMWARE_SUBDIR:-}"
  printf 'QCOM_AUDIOREACH_TPLG=%s\n' "${QCOM_AUDIOREACH_TPLG:-}"
  printf 'VENDOR_ALLOW_SLOT_FALLBACK=%s\n' "${VENDOR_ALLOW_SLOT_FALLBACK:-}"
} > "${PKG_ROOT}/etc/headless-phone/vendor.conf"
chmod 0644 "${PKG_ROOT}/etc/headless-phone/"*

# 2. Deferred vendor-firmware modprobe blacklist/options -> /usr/lib/modprobe.d/
if [[ -n "${VENDOR_BLACKLIST_MODULES:-}" || -n "${VENDOR_MODPROBE_OPTIONS:-}" ]]; then
  install -d -m 0755 "${PKG_ROOT}/usr/lib/modprobe.d"
  {
    printf '# Generated from devices/%s/device.env: defer /vendor firmware modules until mount-vendor.service.\n' "${DEVICE}"
    for mod in ${VENDOR_BLACKLIST_MODULES:-}; do
      printf 'blacklist %s\n' "${mod}"
    done
    if [[ -n "${VENDOR_MODPROBE_OPTIONS:-}" ]]; then
      printf '%s\n' "${VENDOR_MODPROBE_OPTIONS}"
    fi
  } > "${PKG_ROOT}/usr/lib/modprobe.d/90-headless-vendor-fw.conf"
  chmod 0644 "${PKG_ROOT}/usr/lib/modprobe.d/90-headless-vendor-fw.conf"
fi

# 3. Map optional devices/<codename>/overlay/ and devices/<codename>/arch/overlay/ into Arch FHS
DEVICE_SERVICES=()
EXTRA_BACKUPS=()
for overlay_tree in "${DEVICE_DIR}/overlay" "${DEVICE_DIR}/arch/overlay"; do
  [[ -d "${overlay_tree}" ]] || continue
  while IFS= read -r -d '' src; do
    rel="${src#"${overlay_tree}/"}"
    case "${rel}" in
      etc/modprobe.d/*|etc/udev/rules.d/*|etc/sysctl.d/*|etc/tmpfiles.d/*|etc/modules-load.d/*)
        dst="${PKG_ROOT}/usr/lib/${rel#etc/}"
        ;;
      etc/systemd/system/*)
        dst="${PKG_ROOT}/usr/lib/${rel#etc/}"
        if [[ "${rel}" == etc/systemd/system/*.service && "${rel}" != *@.service ]] && grep -q '^\[Install\]' "${src}"; then
          DEVICE_SERVICES+=("${rel##*/}")
        fi
        ;;
      etc/*)
        dst="${PKG_ROOT}/${rel}"
        EXTRA_BACKUPS+=("${rel}")
        ;;
      usr/local/bin/*)
        dst="${PKG_ROOT}/usr/bin/${rel#usr/local/bin/}"
        ;;
      usr/local/sbin/*)
        dst="${PKG_ROOT}/usr/bin/${rel#usr/local/sbin/}"
        ;;
      usr/sbin/*)
        dst="${PKG_ROOT}/usr/bin/${rel#usr/sbin/}"
        ;;
      *)
        dst="${PKG_ROOT}/${rel}"
        ;;
    esac
    install -d -m 0755 "$(dirname "${dst}")"
    if [[ "${dst}" == "${PKG_ROOT}/usr/lib/systemd/system/"* ]]; then
      sed -e 's|/usr/local/sbin/|/usr/bin/|g' \
          -e 's|/usr/local/bin/|/usr/bin/|g' \
          -e 's|/usr/sbin/|/usr/bin/|g' \
          "${src}" > "${dst}"
      chmod 0644 "${dst}"
    elif [[ -x "${src}" ]]; then
      install -m 0755 "${src}" "${dst}"
    else
      install -m 0644 "${src}" "${dst}"
    fi
  done < <(find "${overlay_tree}" -type f -print0 | LC_ALL=C sort -z)
done

# Collect services from devices/<codename>/arch/services.txt and ARCH_ENABLE_SERVICES.
if [[ -f "${DEVICE_DIR}/arch/services.txt" ]]; then
  while IFS= read -r svc; do
    svc="${svc%%#*}"
    svc="$(printf '%s' "${svc}" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
    [[ -n "${svc}" ]] && DEVICE_SERVICES+=("${svc}")
  done < "${DEVICE_DIR}/arch/services.txt"
fi
if [[ -n "${ARCH_ENABLE_SERVICES:-}" ]]; then
  for svc in ${ARCH_ENABLE_SERVICES}; do
    DEVICE_SERVICES+=("${svc}")
  done
fi

# Deduplicate DEVICE_SERVICES while preserving deterministic order.
DEDUP_SERVICES=()
if (( ${#DEVICE_SERVICES[@]} )); then
  mapfile -t DEDUP_SERVICES < <(printf '%s\n' "${DEVICE_SERVICES[@]}" | LC_ALL=C sort -u)
fi

# 4. Pure-bionic arm64 accelerator workers & shims -> /usr/lib/headless-phone/<subsys>/
accel=0 lga=0
case "${DEVICE_SOC:-}" in
  gs101) accel=1 ;;
  lga) accel=1 lga=1 ;;
esac

RUNTIMES=()
if [[ "${SKIP_RUNTIMES}" != "1" ]]; then
  for spec in "tpu:${accel}" "lm:${lga}" "vpu:${lga}" "gxp:${lga}" "camera:${accel}" "gpu:${accel}" "sensors:${accel}" "gnss:${accel}"; do
    rname="${spec%:*}"
    rvar="BUILD_${rname^^}_RUNTIME"
    enabled="${!rvar:-${spec#*:}}"
    if [[ "${enabled}" == "1" ]]; then
      RUNTIMES+=("${rname}")
    fi
  done
fi

for rname in "${RUNTIMES[@]}"; do
  dest_dir="${PKG_ROOT}/usr/lib/headless-phone/${rname}"
  install -d -m 0755 "${dest_dir}"
  if [[ -n "${RUNTIME_ROOT}" && -d "${RUNTIME_ROOT}/${rname}" ]]; then
    cp -a "${RUNTIME_ROOT}/${rname}/." "${dest_dir}/"
  else
    rstage="${WORK_DIR}/rt-${rname}"
    mkdir -p "${rstage}"
    bash "${REPO_ROOT}/tools/${rname}/build.sh" "${rstage}"
    cp -a "${rstage}/." "${dest_dir}/"
  fi
  find "${dest_dir}" -type d -exec chmod 0755 {} +
  find "${dest_dir}" -type f -exec chmod 0755 {} +
done

if [[ -f "${REPO_ROOT}/LICENSE" ]]; then
  install -m 0644 "${REPO_ROOT}/LICENSE" \
    "${PKG_ROOT}/usr/share/licenses/${PKG_NAME}/LICENSE"
else
  printf 'License: AGPL-3.0-only (https://github.com/dbech/headless-phone)\n' \
    > "${PKG_ROOT}/usr/share/licenses/${PKG_NAME}/LICENSE"
  chmod 0644 "${PKG_ROOT}/usr/share/licenses/${PKG_NAME}/LICENSE"
fi

# 5. Collect Arch device dependencies from devices/<codename>/arch/packages.txt
PACK_ARGS=(
  pack
  --pkg-root "${PKG_ROOT}"
  --out-dir "${OUT_DIR}"
  --pkgname "${PKG_NAME}"
  --pkgbase "${PKG_NAME}"
  --pkgver "${PKGVER}"
  --pkgrel "${RESOLVED_PKGREL}"
  --arch "aarch64"
  --pkgdesc "Device configuration and accelerator runtimes for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})"
  --url "https://github.com/dbech/headless-phone"
  --builddate "${SOURCE_DATE_EPOCH}"
  --license "AGPL-3.0-only"
  --depend "headless-phone-system=${PKGVER}-${RESOLVED_PKGREL}"
  --provides "headless-phone-device"
  --conflict "headless-phone-device"
  --replaces "headless-phone-device"
  --backup "etc/headless-phone/bootctrl.conf"
  --backup "etc/headless-phone/device"
  --backup "etc/headless-phone/device.conf"
  --backup "etc/headless-phone/vendor.conf"
)

if [[ -f "${DEVICE_DIR}/arch/packages.txt" ]]; then
  while IFS= read -r dep; do
    dep="${dep%%#*}"
    dep="$(printf '%s' "${dep}" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
    [[ -n "${dep}" ]] && PACK_ARGS+=(--depend "${dep}")
  done < "${DEVICE_DIR}/arch/packages.txt"
fi
for b in "${EXTRA_BACKUPS[@]}"; do
  PACK_ARGS+=(--backup "${b}")
done

# 6. Pacman .INSTALL scriptlet
ENABLE_LIST="${DEDUP_SERVICES[*]:-}"
DISABLE_LIST="${DISABLE_SERVICES:-}"
INSTALL_SCRIPT="${WORK_DIR}/${PKG_NAME}.install"
cat > "${INSTALL_SCRIPT}" <<EOF
_is_live_systemd() {
  [ -d /run/systemd/system ] || return 1
  if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt --chroot >/dev/null 2>&1; then
    return 1
  fi
  return 0
}

_configure_device() {
  if [ -f /usr/lib/headless-phone/headless_pacman_migrate.py ]; then
    /usr/bin/python3 /usr/lib/headless-phone/headless_pacman_migrate.py --phase postinst-device --device "${DEVICE}"
  fi
  if command -v systemctl >/dev/null 2>&1 && _is_live_systemd; then
    systemctl daemon-reload || true
  fi
}

post_install() {
  # Apply default enable/disable state only on initial install (preserve operator choices on upgrades).
  if command -v systemctl >/dev/null 2>&1; then
    for svc in ${ENABLE_LIST}; do
      systemctl enable "\$svc" >/dev/null 2>&1 || true
    done
    for svc in ${DISABLE_LIST}; do
      systemctl disable "\$svc" >/dev/null 2>&1 || true
    done
  fi
  _configure_device
}

post_upgrade() {
  _configure_device
}

post_remove() {
  for subsys in tpu lm vpu gxp camera gpu sensors gnss; do
    p="/usr/local/lib/headless-\${subsys}"
    if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/lib/headless-phone/\${subsys}" ]; then
      rm -f "\$p"
    fi
  done
  if _is_live_systemd && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
  fi
}
EOF
chmod 0644 "${INSTALL_SCRIPT}"
PACK_ARGS+=(--install-script "${INSTALL_SCRIPT}")

PKG_PATH="$(python3 "${REPO_ROOT}/packages/_arch_pkg.py" "${PACK_ARGS[@]}")"

echo "=== Built ${PKG_PATH} ($(stat -c%s "${PKG_PATH}") bytes) ==="
sha256sum "${PKG_PATH}"
