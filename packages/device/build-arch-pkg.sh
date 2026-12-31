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
#     [--pkgrel <rel>] [--runtime-root <dir>] [--skip-runtimes] \
#     [--topology-bin <path>] [--topology-source-out <path>] [--skip-topology] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=../_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

DEVICE=""
VERSION=""
PKGREL=""
RUNTIME_ROOT=""
SKIP_RUNTIMES="0"
TOPOLOGY_BIN=""
TOPOLOGY_SOURCE_OUT=""
SKIP_TOPOLOGY="0"
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/device/build-arch-pkg.sh --device <codename> --version <ver> [--pkgrel <rel>] [--runtime-root <dir>] [--skip-runtimes] [--topology-bin <path>] [--topology-source-out <path>] [--skip-topology] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
    --pkgrel) PKGREL="${2:-}"; shift 2 ;;
    --runtime-root) RUNTIME_ROOT="${2:-}"; shift 2 ;;
    --skip-runtimes) SKIP_RUNTIMES="1"; shift ;;
    --topology-bin) TOPOLOGY_BIN="${2:-}"; shift 2 ;;
    --topology-source-out) TOPOLOGY_SOURCE_OUT="${2:-}"; shift 2 ;;
    --skip-topology) SKIP_TOPOLOGY="1"; shift ;;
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
pkg_validate_device_codename "${DEVICE}"

DEVICE_DIR="${REPO_ROOT}/devices/${DEVICE}"
DEVICE_ENV="${DEVICE_DIR}/device.env"
if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

# Prevent caller environment from promoting an experimental Arch profile or injecting device vars.
pkg_unset_device_env
# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

pkg_sanitize_arch_version "${REPO_ROOT}" "${VERSION}" "${PKGREL}"
OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/device-arch}"
pkg_init_env "${REPO_ROOT}" "headless-device-arch"

PKG_NAME="headless-phone-device-${DEVICE}"
PKG_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${PKG_ROOT}/etc/headless-phone" \
  "${PKG_ROOT}/usr/lib/headless-phone" \
  "${PKG_ROOT}/usr/share/licenses/${PKG_NAME}"

# 1-4. Device metadata (with Arch bootctrl gate), modprobe, overlays, services, and runtimes.
pkg_stage_device_metadata arch "${REPO_ROOT}" "${DEVICE}" "${PKG_ROOT}"
pkg_stage_device_modprobe "${DEVICE}" "${PKG_ROOT}"
pkg_stage_device_overlays arch "${DEVICE_DIR}" "${PKG_ROOT}"
pkg_read_list_file "${DEVICE_DIR}/arch/services.txt" DEVICE_SERVICES
if [[ -n "${ARCH_ENABLE_SERVICES:-}" ]]; then
  for svc in ${ARCH_ENABLE_SERVICES}; do
    DEVICE_SERVICES+=("${svc}")
  done
fi

DEDUP_SERVICES=()
if (( ${#DEVICE_SERVICES[@]} )); then
  mapfile -t DEDUP_SERVICES < <(printf '%s\n' "${DEVICE_SERVICES[@]}" | LC_ALL=C sort -u)
fi

pkg_stage_device_topology "${REPO_ROOT}" "${DEVICE}" "${PKG_ROOT}" "${WORK_DIR}" \
  "${TOPOLOGY_BIN}" "${TOPOLOGY_SOURCE_OUT}" "${SKIP_TOPOLOGY}"
pkg_select_device_runtimes
pkg_stage_device_runtimes "${REPO_ROOT}" "${PKG_ROOT}" "${WORK_DIR}" "${RUNTIME_ROOT}"

install -m 0644 "${REPO_ROOT}/LICENSE" \
  "${PKG_ROOT}/usr/share/licenses/${PKG_NAME}/LICENSE"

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

ARCH_DEPS=()
pkg_read_list_file "${DEVICE_DIR}/arch/packages.txt" ARCH_DEPS
for dep in "${ARCH_DEPS[@]}"; do
  PACK_ARGS+=(--depend "${dep}")
done
for b in "${EXTRA_CONFFILES[@]}"; do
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
    /usr/bin/python3 /usr/lib/headless-phone/headless_pacman_migrate.py --phase postinst-device
  fi
  if command -v systemctl >/dev/null 2>&1 && _is_live_systemd; then
    systemctl daemon-reload || true
  fi
}

post_install() {
  # Apply default enable/disable state only on initial install (preserve operator choices on upgrades).
  if command -v systemctl >/dev/null 2>&1; then
    for svc in ${ENABLE_LIST}; do
      if ! systemctl enable "\$svc" >/dev/null 2>&1; then
        echo "WARN: systemctl enable \$svc failed" >&2
      fi
    done
    for svc in ${DISABLE_LIST}; do
      if ! systemctl disable "\$svc" >/dev/null 2>&1; then
        echo "WARN: systemctl disable \$svc failed" >&2
      fi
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
