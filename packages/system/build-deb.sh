#!/usr/bin/env bash
# Build the FHS-compliant `headless-phone-system` Debian `all` package (.deb)
# containing shared CLIs (/usr/bin), daemons & boot-ctl (/usr/sbin), Python
# libraries (/usr/lib/headless-phone), systemd units, udev/sysctl/tmpfiles/
# modules-load rules, and the signed APT repository configuration.
#
# Usage:
#   packages/system/build-deb.sh --version <deb-version> [--repo-url <url>] [--suite <suite>] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OVERLAY_DIR="${REPO_ROOT}/rootfs/overlay"
# shellcheck source=../_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

VERSION=""
REPO_URL="${APT_REPO_URL:-https://repo.headless-phone.funnyhat.club/apt}"
SUITE="${DEBIAN_SUITE:-trixie}"
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/system/build-deb.sh --version <ver> [--repo-url <url>] [--suite <suite>] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2:-}"; shift 2 ;;
    --repo-url) REPO_URL="${2:-}"; shift 2 ;;
    --suite) SUITE="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown flag '$1'" >&2; exit 2 ;;
    *)
      if [[ -n "${OUT_DIR}" ]]; then
        echo "ERROR: unexpected extra positional argument '$1'" >&2; exit 2
      fi
      OUT_DIR="$1"; shift ;;
  esac
done

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/system}"
REPO_URL="${REPO_URL%/}"

if [[ -z "${VERSION}" ]]; then
  echo "ERROR: --version is required (e.g. 0.7.0 or 0.7.0~git20261226.abc1234)" >&2
  exit 2
fi
pkg_validate_deb_version "${VERSION}"
pkg_init_env "${REPO_ROOT}" "headless-system-deb"

PKG_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${PKG_ROOT}/DEBIAN" \
  "${PKG_ROOT}/usr/bin" \
  "${PKG_ROOT}/usr/sbin" \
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
  "${PKG_ROOT}/usr/share/keyrings" \
  "${PKG_ROOT}/usr/share/doc/headless-phone-system" \
  "${PKG_ROOT}/etc/apt/sources.list.d" \
  "${PKG_ROOT}/etc/apt/preferences.d" \
  "${PKG_ROOT}/etc/ssh/sshd_config.d" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d"

# 1-5. Shared CLIs, daemons, Python libs, systemd units, and /usr/lib rules.
pkg_stage_system_common debian "${REPO_ROOT}" "${PKG_ROOT}"

# 6. Signed APT repository keyring + conffiles
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/apt/headless-phone.asc" \
  "${PKG_ROOT}/usr/share/keyrings/headless-phone.asc"
cat > "${PKG_ROOT}/etc/apt/sources.list.d/headless-phone.sources" <<EOF
Types: deb
URIs: ${REPO_URL}
Suites: ${SUITE}
Components: main
Architectures: arm64
Signed-By: /usr/share/keyrings/headless-phone.asc
EOF
chmod 0644 "${PKG_ROOT}/etc/apt/sources.list.d/headless-phone.sources"
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/apt/90-headless-phone" \
  "${PKG_ROOT}/etc/apt/preferences.d/90-headless-phone"
install -m 0644 "${OVERLAY_DIR}/etc/ssh/sshd_config.d/90-headless-phone.conf" \
  "${PKG_ROOT}/etc/ssh/sshd_config.d/90-headless-phone.conf"
install -m 0644 "${OVERLAY_DIR}/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg"

cat > "${PKG_ROOT}/usr/share/doc/headless-phone-system/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: headless-phone
Source: https://github.com/dbech/headless-phone

Files: *
Copyright: headless-phone contributors
License: AGPL-3.0-only
EOF
chmod 0644 "${PKG_ROOT}/usr/share/doc/headless-phone-system/copyright"

# 7. DEBIAN metadata & maintainer scripts
SYSTEM_CONFFILES=(
  "/etc/apt/sources.list.d/headless-phone.sources"
  "/etc/apt/preferences.d/90-headless-phone"
  "/etc/ssh/sshd_config.d/90-headless-phone.conf"
  "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg"
)
printf '%s\n' "${SYSTEM_CONFFILES[@]}" | LC_ALL=C sort -u > "${PKG_ROOT}/DEBIAN/conffiles"
chmod 0644 "${PKG_ROOT}/DEBIAN/conffiles"

SYSTEM_INCOMING_B64="$(pkg_encode_conffiles_b64 "${PKG_ROOT}" "${SYSTEM_CONFFILES[@]}")"

{
  cat <<EOF
#!/bin/sh
set -e
INCOMING_B64='${SYSTEM_INCOMING_B64}'
case "\$1" in
  install|upgrade)
    if ! dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      dpkg-divert --package headless-phone-system --add --rename \\
        --divert /usr/bin/cloud-init.distrib /usr/bin/cloud-init
    fi
    if [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase preinst-system --incoming-b64 "\${INCOMING_B64}"
EOF
  pkg_emit_deb_conffile_preinst_fallback system "${SYSTEM_CONFFILES[@]}"
  cat <<'EOF'
    ;;
esac
EOF
} > "${PKG_ROOT}/DEBIAN/preinst"
chmod 0755 "${PKG_ROOT}/DEBIAN/preinst"

{
  cat <<'EOF'
#!/bin/sh
set -e
case "$1" in
  configure)
    if dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      ln -sf /usr/sbin/cloud-init-lite /usr/bin/cloud-init
    fi

    /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase postinst-system

    if command -v systemctl >/dev/null 2>&1; then
      # Apply default service enablement only on initial install (preserve operator overrides on upgrades).
      if [ -z "$2" ]; then
        systemctl enable \
          firstboot-provision.service \
          firstboot-activate-services.service \
          firstboot-setup.service \
          mount-vendor.service \
          mark-boot-ok.service \
          usb-role.service \
          charge-limit.service \
          brownout-guard.service >/dev/null 2>&1 || true
        systemctl mask systemd-backlight@.service >/dev/null 2>&1 || true
      fi

      if [ -d /run/systemd/system ] && { ! command -v ischroot >/dev/null 2>&1 || ! ischroot; }; then
EOF
  pkg_emit_system_live_reload /usr/sbin/sysctl "        "
  cat <<'EOF'
      fi
    fi
    ;;
esac
EOF
} > "${PKG_ROOT}/DEBIAN/postinst"
chmod 0755 "${PKG_ROOT}/DEBIAN/postinst"

BIN_LIST="$(printf '%s\n' "${PACKAGED_BINS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
SBIN_LIST="$(printf '%s\n' "${PACKAGED_SBINS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
LIB_LIST="$(printf '%s\n' "${PACKAGED_LIBS[@]}" | LC_ALL=C sort -u | tr '\n' ' ' | sed 's/[[:space:]]*$//')"

{
  cat <<'EOF'
#!/bin/sh
set -e
case "$1" in
  abort-install|abort-upgrade)
    if [ "$1" = "abort-install" ] && dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      if [ -L /usr/bin/cloud-init ] && [ "$(readlink /usr/bin/cloud-init)" = "/usr/sbin/cloud-init-lite" ]; then
        rm -f /usr/bin/cloud-init
      fi
      dpkg-divert --package headless-phone-system --remove --rename \
        --divert /usr/bin/cloud-init.distrib /usr/bin/cloud-init
    fi
    if [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase abort-system
EOF
  pkg_emit_deb_conffile_postrm_fallback system "${SYSTEM_CONFFILES[@]}"
  cat <<'EOF'
    ;;
  remove|purge)
    if [ -L /usr/bin/cloud-init ] && [ "$(readlink /usr/bin/cloud-init)" = "/usr/sbin/cloud-init-lite" ]; then
      rm -f /usr/bin/cloud-init
    fi
    if dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      dpkg-divert --package headless-phone-system --remove --rename \
        --divert /usr/bin/cloud-init.distrib /usr/bin/cloud-init
    fi
EOF
  pkg_emit_system_compat_cleanup /usr/sbin "${BIN_LIST}" "${SBIN_LIST}" "${LIB_LIST}" "    "
  cat <<'EOF'
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1 && { ! command -v ischroot >/dev/null 2>&1 || ! ischroot; }; then
      systemctl daemon-reload || true
    fi
    ;;
esac
EOF
} > "${PKG_ROOT}/DEBIAN/postrm"
chmod 0755 "${PKG_ROOT}/DEBIAN/postrm"

INSTALLED_SIZE="$(du -sk "${PKG_ROOT}" --exclude="${PKG_ROOT}/DEBIAN" | awk '{print $1}')"

cat > "${PKG_ROOT}/DEBIAN/control" <<EOF
Package: headless-phone-system
Source: headless-phone
Version: ${VERSION}
Architecture: all
Maintainer: headless-phone <apt@headless-phone.funnyhat.club>
Installed-Size: ${INSTALLED_SIZE}
Depends: python3 (>= 3.11), python3-yaml, systemd, udev, dmsetup, e2fsprogs, kmod, zstd, curl, ca-certificates, cloud-init
Recommends: btop
Section: admin
Priority: optional
Homepage: https://github.com/dbech/headless-phone
Description: Core hardware CLIs, services, and boot manager for headless-phone
 Provides the headless-phone hardware management CLIs (/usr/bin/*), system
 daemons (/usr/sbin/*), Android A/B boot-partition manager (boot-ctl),
 systemd units, udev/sysctl rules, and signed APT repository configuration.
EOF
chmod 0644 "${PKG_ROOT}/DEBIAN/control"

DEB_PATH="${OUT_DIR}/headless-phone-system_${VERSION}_all.deb"
pkg_pack_deb "${PKG_ROOT}" "${DEB_PATH}"

echo "=== Built ${DEB_PATH} ($(stat -c%s "${DEB_PATH}") bytes) ==="
sha256sum "${DEB_PATH}"
