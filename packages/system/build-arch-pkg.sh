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
MIGRATE_DIR="${REPO_ROOT}/packages/migrate"

# shellcheck source=/dev/null
source "${REPO_ROOT}/packages/VERSIONS.env"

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

VER_ARGS=(sanitize-version "${VERSION}")
if [[ -n "${PKGREL}" ]]; then
  VER_ARGS+=(--pkgrel "${PKGREL}")
fi
read -r PKGVER RESOLVED_PKGREL < <(python3 "${REPO_ROOT}/packages/_arch_pkg.py" "${VER_ARGS[@]}")

export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${REPO_ROOT}" log -1 --format=%ct 2>/dev/null || date +%s)}"
export TZ="UTC"
export LC_ALL="C"

WORK_DIR="$(mktemp -d /tmp/headless-system-arch-XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT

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
  "${PKG_ROOT}/usr/share/pacman/keyrings" \
  "${PKG_ROOT}/usr/share/licenses/headless-phone-system" \
  "${PKG_ROOT}/etc/pacman.d" \
  "${PKG_ROOT}/etc/NetworkManager/conf.d" \
  "${PKG_ROOT}/etc/systemd" \
  "${PKG_ROOT}/etc/ssh/sshd_config.d" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d"

# 1. User CLIs + system daemons & boot-ctl -> /usr/bin/ (NEVER /usr/sbin/ on Arch!)
PACKAGED_BINS=()
for f in "${OVERLAY_DIR}/usr/local/bin/"*; do
  [[ -f "${f}" ]] || continue
  base="$(basename "${f}")"
  install -m 0755 "${f}" "${PKG_ROOT}/usr/bin/${base}"
  PACKAGED_BINS+=("${base}")
done

PACKAGED_DAEMONS=()
for f in "${OVERLAY_DIR}/usr/local/sbin/"*; do
  [[ -f "${f}" ]] || continue
  base="$(basename "${f}")"
  case "${base}" in
    os-upgrade|apt-repo-sync|pacman-repo-sync) continue ;;
  esac
  install -m 0755 "${f}" "${PKG_ROOT}/usr/bin/${base}"
  PACKAGED_DAEMONS+=("${base}")
done
install -m 0755 "${MIGRATE_DIR}/headless-migrate-pacman" "${PKG_ROOT}/usr/bin/headless-migrate-pacman"
PACKAGED_DAEMONS+=("headless-migrate-pacman")

# 2. Shared Python libraries -> /usr/lib/headless-phone/
PACKAGED_LIBS=()
for f in "${OVERLAY_DIR}/usr/local/lib/"headless_*.py; do
  [[ -f "${f}" ]] || continue
  base="$(basename "${f}")"
  install -m 0644 "${f}" "${PKG_ROOT}/usr/lib/headless-phone/${base}"
  PACKAGED_LIBS+=("${base}")
done
install -m 0644 "${MIGRATE_DIR}/headless_pacman_migrate.py" \
  "${PKG_ROOT}/usr/lib/headless-phone/headless_pacman_migrate.py"
PACKAGED_LIBS+=("headless_pacman_migrate.py")

# 3. Systemd units & drop-ins -> /usr/lib/systemd/system/ (rewriting /usr/local/{bin,sbin}/ & /usr/sbin/ -> /usr/bin/)
while IFS= read -r -d '' unit_src; do
  rel="${unit_src#"${OVERLAY_DIR}/etc/systemd/system/"}"
  case "${rel}" in
    apt-repo-sync.service|ssh.service.d/*|systemd-journald.service.d/*|systemd-networkd-wait-online.service.d/*) continue ;;
  esac
  dst="${PKG_ROOT}/usr/lib/systemd/system/${rel}"
  install -d -m 0755 "$(dirname "${dst}")"
  sed -e 's|/usr/local/sbin/|/usr/bin/|g' \
      -e 's|/usr/local/bin/|/usr/bin/|g' \
      -e 's|/usr/sbin/|/usr/bin/|g' \
      "${unit_src}" > "${dst}"
  chmod 0644 "${dst}"
done < <(find "${OVERLAY_DIR}/etc/systemd/system" -type f -print0 | LC_ALL=C sort -z)

while IFS= read -r -d '' unit_src; do
  rel="${unit_src#"${ARCH_OVERLAY_DIR}/etc/systemd/system/"}"
  case "${rel}" in
    pacman-repo-sync.service) continue ;;
  esac
  dst="${PKG_ROOT}/usr/lib/systemd/system/${rel}"
  install -d -m 0755 "$(dirname "${dst}")"
  sed -e 's|/usr/local/sbin/|/usr/bin/|g' \
      -e 's|/usr/local/bin/|/usr/bin/|g' \
      -e 's|/usr/sbin/|/usr/bin/|g' \
      "${unit_src}" > "${dst}"
  chmod 0644 "${dst}"
done < <(find "${ARCH_OVERLAY_DIR}/etc/systemd/system" -type f -print0 | LC_ALL=C sort -z)

# Fail closed if any packaged systemd unit still references /usr/local/ or /usr/sbin/.
if grep -rnE '/usr/local/|/usr/sbin/' "${PKG_ROOT}/usr/lib/systemd/system/"; then
  echo "ERROR: packaged Arch systemd unit still references /usr/local/ or /usr/sbin/" >&2
  exit 1
fi

# 4. Systemd manager config, journald/logind drop-ins, udev .link files, udev rules, sysctl, tmpfiles, modules-load -> /usr/lib/
install -m 0644 "${OVERLAY_DIR}/etc/systemd/system.conf.d/10-watchdog.conf" \
  "${PKG_ROOT}/usr/lib/systemd/system.conf.d/10-watchdog.conf"
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/journald/90-headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/systemd/journald.conf.d/90-headless-phone.conf"
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/logind/90-headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/systemd/logind.conf.d/90-headless-phone.conf"
for f in "${OVERLAY_DIR}/etc/systemd/network/"*.link; do
  [[ -f "${f}" ]] || continue
  install -m 0644 "${f}" "${PKG_ROOT}/usr/lib/systemd/network/$(basename "${f}")"
done
for f in "${OVERLAY_DIR}/etc/udev/rules.d/"*; do
  [[ -f "${f}" ]] || continue
  install -m 0644 "${f}" "${PKG_ROOT}/usr/lib/udev/rules.d/$(basename "${f}")"
done
install -m 0644 "${OVERLAY_DIR}/etc/sysctl.d/90-headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/sysctl.d/90-headless-phone.conf"
install -m 0644 "${OVERLAY_DIR}/etc/tmpfiles.d/90-headless-run.conf" \
  "${PKG_ROOT}/usr/lib/tmpfiles.d/90-headless-run.conf"
install -m 0644 "${OVERLAY_DIR}/etc/modules-load.d/headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/modules-load.d/headless-phone.conf"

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

if [[ -f "${REPO_ROOT}/LICENSE" ]]; then
  install -m 0644 "${REPO_ROOT}/LICENSE" \
    "${PKG_ROOT}/usr/share/licenses/headless-phone-system/LICENSE"
else
  printf 'License: AGPL-3.0-only (https://github.com/dbech/headless-phone)\n' \
    > "${PKG_ROOT}/usr/share/licenses/headless-phone-system/LICENSE"
  chmod 0644 "${PKG_ROOT}/usr/share/licenses/headless-phone-system/LICENSE"
fi

# 7. Pacman .INSTALL scriptlet
BIN_LIST="$(printf '%s\n' "${PACKAGED_BINS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
DAEMON_LIST="$(printf '%s\n' "${PACKAGED_DAEMONS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
LIB_LIST="$(printf '%s\n' "${PACKAGED_LIBS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"

INSTALL_SCRIPT="${WORK_DIR}/headless-phone-system.install"
cat > "${INSTALL_SCRIPT}" <<EOF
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

  if [ "\${HEADLESS_SKIP_KEYRING_POPULATE:-0}" != "1" ] && command -v pacman-key >/dev/null 2>&1; then
    if [ -d /etc/pacman.d/gnupg ] && { [ -f /etc/pacman.d/gnupg/pubring.gpg ] || [ -f /etc/pacman.d/gnupg/pubring.kbx ]; }; then
      pacman-key --populate headless-phone >/dev/null 2>&1 || true
    fi
  fi

  if command -v systemctl >/dev/null 2>&1 && _is_live_systemd; then
    systemctl daemon-reload || true
    if command -v udevadm >/dev/null 2>&1; then
      udevadm control --reload || true
    fi
    if [ -x /usr/bin/sysctl ]; then
      /usr/bin/sysctl --system >/dev/null 2>&1 || true
    elif [ -x /usr/lib/systemd/systemd-sysctl ]; then
      /usr/lib/systemd/systemd-sysctl >/dev/null 2>&1 || true
    fi
    # Restart only safe non-transport daemons (never sshd, NetworkManager, docker, usb-role, mount-vendor).
    # systemd-journald uses FDSTORE so try-restart safely reloads journald.conf.d limits.
    for svc in systemd-journald.service charge-limit.service brownout-guard.service; do
      if systemctl is-active --quiet "\$svc" 2>/dev/null; then
        systemctl try-restart "\$svc" || true
      fi
    done
  fi
}

post_install() {
  # Wire Include = /etc/pacman.d/headless-phone.conf once on initial install
  # (post_upgrade intentionally respects user removal from /etc/pacman.conf).
  if [ -f /etc/pacman.conf ] && [ ! -L /etc/pacman.conf ]; then
    if ! grep -Eq '^[[:space:]]*(\[headless-phone\]|Include[[:space:]]*=[[:space:]]*/etc/pacman\.d/headless-phone\.conf)([[:space:]]|\$)' /etc/pacman.conf; then
      printf '\n# headless-phone signed package repository\nInclude = /etc/pacman.d/headless-phone.conf\n' >> /etc/pacman.conf
    fi
  fi
  # Apply default service enablement only on initial install (preserve operator choices on upgrades).
  if command -v systemctl >/dev/null 2>&1; then
    systemctl enable \\
      firstboot-setup.service \\
      mount-vendor.service \\
      mark-boot-ok.service \\
      usb-role.service \\
      charge-limit.service \\
      brownout-guard.service \\
      pacman-init.service >/dev/null 2>&1 || true
    systemctl mask systemd-backlight@.service >/dev/null 2>&1 || true
  fi
  _configure_common
}

post_upgrade() {
  _configure_common
}

post_remove() {
  for name in ${BIN_LIST}; do
    p="/usr/local/bin/\${name}"
    if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/bin/\${name}" ]; then
      rm -f "\$p"
    fi
  done
  for name in ${DAEMON_LIST}; do
    p="/usr/local/sbin/\${name}"
    if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/bin/\${name}" ]; then
      rm -f "\$p"
    fi
  done
  for name in ${LIB_LIST}; do
    p="/usr/local/lib/\${name}"
    if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/lib/headless-phone/\${name}" ]; then
      rm -f "\$p"
    fi
  done
  if [ -L /usr/local/bin/cloud-init ] && [ "\$(readlink /usr/local/bin/cloud-init)" = "/usr/bin/cloud-init-lite" ]; then
    rm -f /usr/local/bin/cloud-init
  fi
  if _is_live_systemd && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
  fi
}
EOF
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
