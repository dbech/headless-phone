#!/usr/bin/env bash
# Build the Arch Linux ARM FHS-compliant `headless-phone-system` (`any`) package
# (.pkg.tar.zst) containing shared CLIs, daemons & boot-ctl under /usr/bin/,
# shared Python libraries under /usr/lib/headless-phone/, systemd units & rules
# under /usr/lib/, Arch overlay configs with backup=() .pacnew preservation,
# and the signed Cloudflare R2 Pacman repository configuration + keyring.
#
# CRITICAL Arch FHS rule: Arch Linux ARM symlinks /usr/sbin -> bin. This package
# NEVER contains /usr/sbin/ or /usr/local/ entries.
#
# Usage:
#   packages/system/build-arch-pkg.sh --version <ver> [--pkgrel <rel>] [--repo-url <url>] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OVERLAY_DIR="${REPO_ROOT}/rootfs/overlay"
ARCH_OVERLAY_DIR="${REPO_ROOT}/rootfs/arch/overlay"

# shellcheck source=/dev/null
source "${REPO_ROOT}/packages/VERSIONS.env"
# shellcheck source=../_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

VERSION=""
PKGREL=""
REPO_URL="${PACMAN_REPO_URL:-${PACMAN_REPO_URL_DEFAULT:-https://repo.headless-phone.funnyhat.club/pacman}}"
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/system/build-arch-pkg.sh --version <ver> [--pkgrel <rel>] [--repo-url <url>] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2:-}"; shift 2 ;;
    --pkgrel) PKGREL="${2:-}"; shift 2 ;;
    --repo-url) REPO_URL="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown flag '$1'" >&2; exit 2 ;;
    *)
      if [[ -n "${OUT_DIR}" ]]; then
        echo "ERROR: unexpected extra positional argument '$1'" >&2; exit 2
      fi
      OUT_DIR="$1"; shift ;;
  esac
done

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/system-arch}"
REPO_URL="${REPO_URL%/}"

if [[ -z "${VERSION}" ]]; then
  echo "ERROR: --version is required (e.g. 0.7.0 or 0.7.0git202612261855.abc1234)" >&2
  exit 2
fi

pkg_sanitize_arch_version "${REPO_ROOT}" "${VERSION}" "${PKGREL}"
pkg_init_env "${REPO_ROOT}" "headless-system-arch"

PKG_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${PKG_ROOT}/usr/bin" \
  "${PKG_ROOT}/usr/lib/headless-phone" \
  "${PKG_ROOT}/usr/lib/systemd/system" \
  "${PKG_ROOT}/usr/lib/systemd/system.conf.d" \
  "${PKG_ROOT}/usr/lib/systemd/journald.conf.d" \
  "${PKG_ROOT}/usr/lib/systemd/logind.conf.d" \
  "${PKG_ROOT}/usr/lib/systemd/network" \
  "${PKG_ROOT}/usr/lib/udev/rules.d" \
  "${PKG_ROOT}/usr/lib/sysctl.d" \
  "${PKG_ROOT}/usr/lib/tmpfiles.d" \
  "${PKG_ROOT}/usr/lib/modules-load.d" \
  "${PKG_ROOT}/usr/share/libalpm/hooks" \
  "${PKG_ROOT}/usr/share/headless-phone/firstboot-pacman-hooks" \
  "${PKG_ROOT}/usr/share/pacman/keyrings" \
  "${PKG_ROOT}/usr/share/licenses/headless-phone-system" \
  "${PKG_ROOT}/etc/pacman.d" \
  "${PKG_ROOT}/etc/NetworkManager/conf.d" \
  "${PKG_ROOT}/etc/systemd" \
  "${PKG_ROOT}/etc/ssh/sshd_config.d" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d"

# 1-4. Shared CLIs, daemons (/usr/bin), Python libs, systemd units, and /usr/lib rules.
pkg_stage_system_common arch "${REPO_ROOT}" "${PKG_ROOT}"

# 5. ALPM PreTransaction kernel removal guard + Pacman keyring
cat > "${PKG_ROOT}/usr/share/libalpm/hooks/10-headless-phone-kernel-guard.hook" <<'EOF'
[Trigger]
Operation = Remove
Type = Path
Target = usr/lib/headless-phone/boot/*/boot-manifest.json

[Action]
Description = Verifying no running, pending, or fallback headless-phone kernel is removed...
When = PreTransaction
Exec = /usr/bin/boot-ctl check-removable-hook
AbortOnFail
NeedsTargets
EOF
chmod 0644 "${PKG_ROOT}/usr/share/libalpm/hooks/10-headless-phone-kernel-guard.hook"

# Masked ALPM hooks used only during pre-sysinit firstboot-provision (prevents
# sshd-restart or premature modules-load before udev/sysinit are ready).
ln -s /dev/null "${PKG_ROOT}/usr/share/headless-phone/firstboot-pacman-hooks/10-openssh-mark-sshd-for-restart.hook"
ln -s /dev/null "${PKG_ROOT}/usr/share/headless-phone/firstboot-pacman-hooks/36-systemd-modules-load.hook"

cmp -s "${OVERLAY_DIR}/etc/headless-phone/apt/headless-phone.asc" \
       "${ARCH_OVERLAY_DIR}/etc/headless-phone/pacman/headless-phone.asc" || {
  echo "ERROR: APT and Pacman committed public keys diverge" >&2
  exit 1
}
install -m 0644 "${ARCH_OVERLAY_DIR}/etc/headless-phone/pacman/headless-phone.asc" \
  "${PKG_ROOT}/usr/share/pacman/keyrings/headless-phone.gpg"
install -m 0644 "${ARCH_OVERLAY_DIR}/etc/headless-phone/pacman/headless-phone-trusted" \
  "${PKG_ROOT}/usr/share/pacman/keyrings/headless-phone-trusted"

# 6. User-editable /etc/ configuration files (all declared in backup=() for .pacnew preservation)
cat > "${PKG_ROOT}/etc/pacman.d/headless-phone.conf" <<EOF
[headless-phone]
SigLevel = Required DatabaseRequired
Server = ${REPO_URL}/\$arch
EOF
chmod 0644 "${PKG_ROOT}/etc/pacman.d/headless-phone.conf"

install -m 0644 "${ARCH_OVERLAY_DIR}/etc/NetworkManager/conf.d/10-headless-phone.conf" \
  "${PKG_ROOT}/etc/NetworkManager/conf.d/10-headless-phone.conf"
install -m 0644 "${ARCH_OVERLAY_DIR}/etc/systemd/zram-generator.conf" \
  "${PKG_ROOT}/etc/systemd/zram-generator.conf"
install -m 0644 "${OVERLAY_DIR}/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg"
install -m 0644 "${ARCH_OVERLAY_DIR}/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg"
install -m 0644 "${OVERLAY_DIR}/etc/ssh/sshd_config.d/90-headless-phone.conf" \
  "${PKG_ROOT}/etc/ssh/sshd_config.d/90-headless-phone.conf"
install -m 0644 "${REPO_ROOT}/LICENSE" \
  "${PKG_ROOT}/usr/share/licenses/headless-phone-system/LICENSE"

# 7. Pacman .INSTALL scriptlet
BIN_LIST="$(printf '%s\n' "${PACKAGED_BINS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
DAEMON_LIST="$(printf '%s\n' "${PACKAGED_SBINS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
LIB_LIST="$(printf '%s\n' "${PACKAGED_LIBS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"

INSTALL_SCRIPT="${WORK_DIR}/headless-phone-system.install"
{
  cat <<'EOF'
_is_live_systemd() {
  [ -d /run/systemd/system ] || return 1
  if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt --chroot >/dev/null 2>&1; then
    return 1
  fi
  return 0
}

_configure_common() {
  if [ -f /usr/lib/headless-phone/headless_pacman_migrate.py ]; then
    /usr/bin/python3 /usr/lib/headless-phone/headless_pacman_migrate.py --phase postinst-system
  fi

  if [ "${HEADLESS_SKIP_KEYRING_POPULATE:-0}" != "1" ] && command -v pacman-key >/dev/null 2>&1 && \
     [ -d /etc/pacman.d/gnupg ] && { [ -f /etc/pacman.d/gnupg/pubring.gpg ] || [ -f /etc/pacman.d/gnupg/pubring.kbx ]; }; then
    pacman-key --populate headless-phone >/dev/null || echo "WARNING: pacman-key --populate headless-phone failed" >&2
  fi

  if command -v systemctl >/dev/null 2>&1 && _is_live_systemd; then
EOF
  pkg_emit_system_live_reload /usr/bin/sysctl "    "
  cat <<'EOF'
  fi
}

post_install() {
  # Wire Include = /etc/pacman.d/headless-phone.conf once on initial install
  # (post_upgrade intentionally respects user removal from /etc/pacman.conf).
  if [ -f /etc/pacman.conf ] && [ ! -L /etc/pacman.conf ]; then
    if ! grep -Eq '^[[:space:]]*(\[headless-phone\]|Include[[:space:]]*=[[:space:]]*/etc/pacman\.d/headless-phone\.conf)([[:space:]]|$)' /etc/pacman.conf; then
      printf '\n# headless-phone signed package repository\nInclude = /etc/pacman.d/headless-phone.conf\n' >> /etc/pacman.conf
    fi
  fi
  # Apply default service enablement only on initial install (preserve operator choices on upgrades).
  if command -v systemctl >/dev/null 2>&1; then
    systemctl enable \
      firstboot-provision.service \
      firstboot-activate-services.service \
      firstboot-setup.service \
      mount-vendor.service \
      mark-boot-ok.service \
      usb-role.service \
      charge-limit.service \
      brownout-guard.service \
      pacman-init.service >/dev/null 2>&1 || true
    systemctl mask systemd-backlight@.service >/dev/null 2>&1 || true
  fi
  _configure_common
}

post_upgrade() {
  _configure_common
}

post_remove() {
EOF
  pkg_emit_system_compat_cleanup /usr/bin "${BIN_LIST}" "${DAEMON_LIST}" "${LIB_LIST}" "  "
  cat <<'EOF'
  if [ -L /usr/local/bin/cloud-init ] && [ "$(readlink /usr/local/bin/cloud-init)" = "/usr/bin/cloud-init-lite" ]; then
    rm -f /usr/local/bin/cloud-init
  fi
  if _is_live_systemd && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
  fi
}
EOF
} > "${INSTALL_SCRIPT}"
chmod 0644 "${INSTALL_SCRIPT}"

PKG_PATH="$(python3 "${REPO_ROOT}/packages/_arch_pkg.py" pack \
  --pkg-root "${PKG_ROOT}" \
  --out-dir "${OUT_DIR}" \
  --pkgname "headless-phone-system" \
  --pkgbase "headless-phone-system" \
  --pkgver "${PKGVER}" \
  --pkgrel "${RESOLVED_PKGREL}" \
  --arch "any" \
  --pkgdesc "Core hardware CLIs, services, and boot manager for headless-phone" \
  --url "https://github.com/dbech/headless-phone" \
  --builddate "${SOURCE_DATE_EPOCH}" \
  --license "AGPL-3.0-only" \
  --depend "python" \
  --depend "python-yaml" \
  --depend "systemd" \
  --depend "device-mapper" \
  --depend "e2fsprogs" \
  --depend "kmod" \
  --depend "zstd" \
  --depend "curl" \
  --depend "ca-certificates" \
  --depend "cloud-init" \
  --depend "networkmanager" \
  --depend "openssh" \
  --depend "zram-generator" \
  --depend "gnupg" \
  --optdepend "headless-btop: Pixel and Qualcomm hardware-telemetry resource monitor" \
  --backup "etc/pacman.d/headless-phone.conf" \
  --backup "etc/NetworkManager/conf.d/10-headless-phone.conf" \
  --backup "etc/systemd/zram-generator.conf" \
  --backup "etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg" \
  --backup "etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg" \
  --backup "etc/ssh/sshd_config.d/90-headless-phone.conf" \
  --install-script "${INSTALL_SCRIPT}")"

echo "=== Built ${PKG_PATH} ($(stat -c%s "${PKG_PATH}") bytes) ==="
sha256sum "${PKG_PATH}"
