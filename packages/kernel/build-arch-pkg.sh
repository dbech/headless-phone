#!/usr/bin/env bash
# Build versioned + metapackage Arch Linux ARM aarch64 kernel packages (.pkg.tar.zst)
# from an `initramfs/build.sh` boot output directory (`out/<device>/boot/`):
#
#   1. headless-phone-kernel-<device>-<kver_pkg>-<pkgver>-<pkgrel>-aarch64.pkg.tar.zst
#        - /usr/lib/modules/<kver>/...
#        - /usr/lib/headless-phone/boot/<kver>/{boot.img, ..., boot-manifest.json, SHA256SUMS.txt}
#        - pre_remove invokes `/usr/bin/boot-ctl check-removable <kver>`
#   2. headless-phone-kernel-<device>-<pkgver>-<pkgrel>-aarch64.pkg.tar.zst (metapackage)
#        - depend = headless-phone-kernel-<device>-<kver_pkg>=<pkgver>-<pkgrel>
#        - post_install / post_upgrade invoke `/usr/bin/boot-ctl flash` (skipped in chroot/image builds)
#
# Usage:
#   packages/kernel/build-arch-pkg.sh --device <codename> --boot-dir <dir> --version <ver> [--pkgrel <rel>] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=../_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

DEVICE=""
BOOT_DIR=""
VERSION=""
PKGREL=""
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/kernel/build-arch-pkg.sh --device <codename> --boot-dir <dir> --version <ver> [--pkgrel <rel>] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --boot-dir) BOOT_DIR="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
    --pkgrel) PKGREL="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown flag '$1'" >&2; exit 2 ;;
    *)
      if [[ -n "${OUT_DIR}" ]]; then
        echo "ERROR: unexpected extra argument '$1'" >&2; exit 2
      fi
      OUT_DIR="$1"; shift ;;
  esac
done

if [[ -z "${DEVICE}" || -z "${BOOT_DIR}" || -z "${VERSION}" ]]; then
  usage >&2
  exit 2
fi
pkg_validate_device_codename "${DEVICE}"
if [[ ! -d "${BOOT_DIR}" ]]; then
  echo "ERROR: --boot-dir does not exist: ${BOOT_DIR}" >&2
  exit 1
fi
if [[ ! -f "${BOOT_DIR}/boot-manifest.json" || ! -f "${BOOT_DIR}/SHA256SUMS.txt" ]]; then
  echo "ERROR: ${BOOT_DIR} must contain boot-manifest.json and SHA256SUMS.txt" >&2
  exit 1
fi

DEVICE_ENV="${REPO_ROOT}/devices/${DEVICE}/device.env"
if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

pkg_unset_device_env
# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

pkg_kernel_required_boot_partitions
pkg_sanitize_arch_version "${REPO_ROOT}" "${VERSION}" "${PKGREL}"
pkg_kernel_parse_manifest "${BOOT_DIR}" "${DEVICE}"

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/kernel-arch}"
pkg_init_env "${REPO_ROOT}" "headless-kernel-arch"

VER_PKG_NAME="headless-phone-kernel-${DEVICE}-${KVER_PKG}"
META_PKG_NAME="headless-phone-kernel-${DEVICE}"
FULL_VER="${PKGVER}-${RESOLVED_PKGREL}"

# ---- 1. Versioned kernel package ----
VER_ROOT="${WORK_DIR}/ver"
BOOT_DEST="${VER_ROOT}/usr/lib/headless-phone/boot/${KVER}"
install -d -m 0755 \
  "${VER_ROOT}/usr/lib/modules" \
  "${BOOT_DEST}" \
  "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}"

pkg_kernel_stage_modules_and_boot arch "${BOOT_DIR}" "${VER_ROOT}" "${WORK_DIR}"

cat > "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}/LICENSE" <<'EOF'
Linux kernel and headless-phone kernel patches.
License: GPL-2.0-only
Source: https://github.com/dbech/headless-phone
EOF
chmod 0644 "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}/LICENSE"

VER_INSTALL="${WORK_DIR}/${VER_PKG_NAME}.install"
cat > "${VER_INSTALL}" <<EOF
_is_chroot_or_skip() {
  if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ]; then
    return 0
  fi
  if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt --chroot >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

pre_remove() {
  # Hard transaction abort is enforced by /usr/share/libalpm/hooks/10-headless-phone-kernel-guard.hook
  # (PreTransaction + AbortOnFail). Keep pre_remove as an informational backstop.
  if _is_chroot_or_skip; then
    return 0
  fi
  if [ -x /usr/bin/boot-ctl ]; then
    /usr/bin/boot-ctl check-removable "${KVER}"
    return \$?
  fi
  return 0
}
EOF
chmod 0644 "${VER_INSTALL}"

VER_PKG="$(python3 "${REPO_ROOT}/packages/_arch_pkg.py" pack \
  --pkg-root "${VER_ROOT}" \
  --out-dir "${OUT_DIR}" \
  --pkgname "${VER_PKG_NAME}" \
  --pkgbase "${META_PKG_NAME}" \
  --pkgver "${PKGVER}" \
  --pkgrel "${RESOLVED_PKGREL}" \
  --arch "aarch64" \
  --pkgdesc "Linux kernel ${KVER} and Android boot images for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})" \
  --url "https://github.com/dbech/headless-phone" \
  --builddate "${SOURCE_DATE_EPOCH}" \
  --license "GPL-2.0-only" \
  --depend "headless-phone-system>=${FULL_VER}" \
  --depend "headless-phone-device-${DEVICE}" \
  --install-script "${VER_INSTALL}")"

# ---- 2. Device kernel metapackage (owns automatic boot-ctl activation) ----
META_ROOT="${WORK_DIR}/meta"
install -d -m 0755 "${META_ROOT}/usr/share/licenses/${META_PKG_NAME}"
cp "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}/LICENSE" \
  "${META_ROOT}/usr/share/licenses/${META_PKG_NAME}/LICENSE"

META_INSTALL="${WORK_DIR}/${META_PKG_NAME}.install"
cat > "${META_INSTALL}" <<EOF
_is_chroot_or_skip() {
  if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ]; then
    return 0
  fi
  if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt --chroot >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

_clear_kernel_activation_pending() {
  if [ -f /var/lib/headless-phone/pacman-kernel-activation-pending.json ]; then
    python3 -c 'import os, pathlib; p = pathlib.Path("/var/lib/headless-phone/pacman-kernel-activation-pending.json"); p.unlink(missing_ok=True); dfd = os.open(str(p.parent), os.O_RDONLY); os.fsync(dfd); os.close(dfd)' 2>/dev/null || rm -f /var/lib/headless-phone/pacman-kernel-activation-pending.json
  fi
}

_flash_boot_images() {
  if _is_chroot_or_skip; then
    echo "[${META_PKG_NAME}] skipping raw boot partition flash inside chroot/image build" >&2
    return 0
  fi
  if [ ! -e /proc/cmdline ] || [ ! -d /sys/class/block ]; then
    echo "[${META_PKG_NAME}] skipping raw boot partition flash (no live /proc or /sys)" >&2
    return 0
  fi
  /usr/bin/boot-ctl flash \\
    --boot-dir "/usr/lib/headless-phone/boot/${KVER}" \\
    --skip-if-matching \\
    --record-pending-on-fail \\
    --touch-reboot-required \\
    --pkg-name "${VER_PKG_NAME}"
  rc=\$?
  if [ "\$rc" -eq 0 ]; then
    _clear_kernel_activation_pending
    if [ -f /var/run/reboot-required ]; then
      echo "[${META_PKG_NAME}] kernel ${KVER} staged; reboot to activate (sudo reboot)."
      echo "[${META_PKG_NAME}] After rebooting, inspect 'sudo boot-ctl status' and remove only old kernels approved by 'sudo boot-ctl check-removable <kver>' (e.g. 'sudo pacman -Rns headless-phone-kernel-${DEVICE}-<old-kver>')."
    fi
  elif [ "\$rc" -ne 0 ]; then
    if [ -f /var/lib/headless-phone/pending-flash.json ] && python3 -c 'import json, pathlib, sys; d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")); sys.exit(0 if isinstance(d, dict) and d.get("boot_dir") == sys.argv[2] else 1)' /var/lib/headless-phone/pending-flash.json "/usr/lib/headless-phone/boot/${KVER}" 2>/dev/null; then
      _clear_kernel_activation_pending
      echo "[${META_PKG_NAME}] ERROR: raw boot flash failed (rc=\$rc); kernel files remain installed and pending-flash.json was recorded." >&2
      echo "[${META_PKG_NAME}] Resolve the issue (e.g., charge battery or clear pending switch) and retry with: sudo boot-ctl flash --pending" >&2
    elif /usr/bin/python3 /usr/lib/headless-phone/headless_migrate_common.py check-kernel-activated \\
      --device "${DEVICE}" \\
      --boot-dir "/usr/lib/headless-phone/boot/${KVER}" \\
      --kver "${KVER}" \\
      --required-parts "${REQUIRED_BOOT_PARTITIONS}" 2>/dev/null; then
      echo "[${META_PKG_NAME}] WARNING: raw boot flash for ${KVER} already succeeded, but post-flash bookkeeping failed (rc=\$rc)." >&2
      echo "[${META_PKG_NAME}] Inspect 'sudo boot-ctl status' and resolve disk space/permissions before rebooting — do NOT re-flash." >&2
    else
      echo "[${META_PKG_NAME}] ERROR: raw boot flash failed (rc=\$rc) and pending-flash.json could not be recorded for ${KVER}." >&2
      echo "[${META_PKG_NAME}] Resolve the issue (e.g., free disk space / charge battery) and retry manually with: sudo boot-ctl flash --boot-dir \"/usr/lib/headless-phone/boot/${KVER}\"" >&2
    fi
  fi
  return "\$rc"
}

post_install() {
  _flash_boot_images
}

post_upgrade() {
  _flash_boot_images
}
EOF
chmod 0644 "${META_INSTALL}"

META_PKG="$(python3 "${REPO_ROOT}/packages/_arch_pkg.py" pack \
  --pkg-root "${META_ROOT}" \
  --out-dir "${OUT_DIR}" \
  --pkgname "${META_PKG_NAME}" \
  --pkgbase "${META_PKG_NAME}" \
  --pkgver "${PKGVER}" \
  --pkgrel "${RESOLVED_PKGREL}" \
  --arch "aarch64" \
  --pkgdesc "Latest Linux kernel metapackage for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})" \
  --url "https://github.com/dbech/headless-phone" \
  --builddate "${SOURCE_DATE_EPOCH}" \
  --license "GPL-2.0-only" \
  --depend "${VER_PKG_NAME}=${FULL_VER}" \
  --install-script "${META_INSTALL}")"

echo "=== Built ${VER_PKG} ($(stat -c%s "${VER_PKG}") bytes) ==="
echo "=== Built ${META_PKG} ($(stat -c%s "${META_PKG}") bytes) ==="
sha256sum "${VER_PKG}" "${META_PKG}"
