#!/usr/bin/env bash
# Debian 13 (trixie) arm64 rootfs builder for headless-phone.
#
# Uses mmdebstrap in a real chroot mode (`--mode=unshare` when user namespaces are
# available, or `--mode=root` when run as root / native arm64 builder), rather than
# fragile fakechroot/LD_PRELOAD cross-arch emulation.
#
# Usage:
#   rootfs/debian/build.sh [--base | <device>]
#   rootfs/build.sh [--distro debian] [--base | <device>]
#
# Environment variables:
#   OUT_DIR        Directory containing boot/modules-*.tar.zst (default: <repo>/out/<device>)
#   ROOTFS_SIZE    Initial ext4 image size before first-boot resize2fs (default: 2048M)
#   BOOTSTRAP_MODE auto (default: root if uid=0 else unshare) | unshare | root
#   DEFAULT_USER   Default admin user (default: admin)
#   DEFAULT_PASS   Default first-boot SSH password (default: headless)

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${HERE}/../.." && pwd)"
# shellcheck source=../build.sh
source "${REPO_ROOT}/rootfs/build.sh"
# shellcheck source=../../packages/_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

usage() {
  echo "Usage: rootfs/debian/build.sh [--base | <device>]"
  echo "Defaults to device raven. Use --base for a shared generic Debian base rootfs."
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
esac
if (( $# > 1 )); then
  usage >&2
  exit 1
fi

DISTRO="debian"
BASE_MODE="0"
DEVICE=""
if [[ "${1:-}" == "--base" ]]; then
  BASE_MODE="1"
  # shellcheck source=/dev/null
  source "${REPO_ROOT}/kernel/VERSIONS.env"
  # shellcheck source=/dev/null
  source "${REPO_ROOT}/packages/VERSIONS.env"
  # shellcheck source=/dev/null
  source "${REPO_ROOT}/packages/btop/VERSIONS.env"
  ROOTFS_LABEL="${ROOTFS_LABEL:-headless-root}"
  ROOTFS_SIZE="${ROOTFS_SIZE:-3072M}"
  OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/base}"
  ROOTFS_OUT="${OUT_DIR}/rootfs-debian"
else
  DEVICE="${1:-raven}"
  load_device_profile
  OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/${DEVICE}}"
  ROOTFS_OUT="${OUT_DIR}/rootfs"
fi
TARGET_TAG="${DEVICE:-base}"
STAGE_DIR=""
CONF_STAGE=""
DEB_STAGE=""
ROOTFS_SIZE="${ROOTFS_SIZE:-2048M}"
BOOTSTRAP_MODE="${BOOTSTRAP_MODE:-auto}"
DEFAULT_USER="${DEFAULT_USER:-admin}"
DEFAULT_PASS="${DEFAULT_PASS:-headless}"
INSTALL_DOCKER="${INSTALL_DOCKER:-1}"
INSTALL_BTOP="${INSTALL_BTOP:-1}"
BTOP_DEB_PATH="${BTOP_DEB_PATH:-}"
SYSTEM_DEB_PATH="${SYSTEM_DEB_PATH:-}"
DEVICE_DEB_PATH="${DEVICE_DEB_PATH:-}"
KERNEL_DEB_DIR="${KERNEL_DEB_DIR:-}"
APT_REPO_URL="${APT_REPO_URL:-${APT_REPO_URL_DEFAULT:-https://repo.headless-phone.funnyhat.club/apt}}"

if ! [[ "${DEFAULT_USER}" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "${DEFAULT_USER}" != "root" ]]; then
  echo "ERROR: invalid DEFAULT_USER '${DEFAULT_USER}'" >&2
  exit 1
fi
if [[ "${DEFAULT_PASS}" == *$'\n'* || "${DEFAULT_PASS}" == *$'\r'* ]]; then
  echo "ERROR: invalid DEFAULT_PASS (must not contain CR or LF)" >&2
  exit 1
fi

# Resolve a deterministic, Debian-valid package version for headless-phone-{system,device,kernel}.
DEB_VERSION="$(resolve_headless_pkg_version "${REPO_ROOT}")"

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

if [[ "${BASE_MODE}" == "0" && -z "${KERNEL_DEB_DIR}" ]]; then
  if [[ -z "$(find "${OUT_DIR}/boot" -maxdepth 1 -name 'modules-*.tar.zst' -print -quit 2>/dev/null || true)" ]]; then
    echo "ERROR: modules archive not found under ${OUT_DIR}/boot (run initramfs/build.sh first)" >&2
    exit 1
  fi
fi

rm -rf "${ROOTFS_OUT}"
mkdir -p "${ROOTFS_OUT}/debs"
STAGE_DIR="$(mktemp -d "/tmp/headless-rootfs-${TARGET_TAG}-XXXXXX")"
CONF_STAGE="$(mktemp -d "/tmp/headless-conf-${TARGET_TAG}-XXXXXX")"
DEB_STAGE="$(mktemp -d "/tmp/headless-debs-${TARGET_TAG}-XXXXXX")"
chmod 0755 "${CONF_STAGE}" "${DEB_STAGE}"
TMP_RAW_IMG="${ROOTFS_OUT}/.rootfs-${TARGET_TAG}.ext4.tmp"
TMP_DOCKER_KEY=""
trap 'rm -rf "${STAGE_DIR}" "${CONF_STAGE}" "${DEB_STAGE}" "${TMP_RAW_IMG}" "${TMP_DOCKER_KEY}"' EXIT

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
if [[ "${BASE_MODE}" == "1" ]]; then
  # Shared Qualcomm userspace + redistributable non-free firmware (uniform base image;
  # Qualcomm services stay disabled by default and are enabled per-device by headless-phone-device-<dev>).
  PACKAGES+=(
    firmware-qcom-soc
    firmware-atheros
    firmware-mediatek
    wireless-regdb
    protection-domain-mapper
    qrtr-tools
    bluez
    rmtfs
    tqftpserv
    libqmi-utils
    i2c-tools
  )
elif [[ -n "${EXTRA_ROOTFS_PACKAGES:-}" ]]; then
  for extra_pkg in ${EXTRA_ROOTFS_PACKAGES}; do
    PACKAGES+=("${extra_pkg}")
  done
fi

EXTRA_MIRRORS=()
DOCKER_HOOKS=()
BTOP_VERIFY_HOOKS=()
USER_GROUPS="sudo,dialout,plugdev,kvm,audio,video,render"
ENABLE_SERVICES="systemd-networkd.service systemd-resolved.service systemd-timesyncd.service ssh.service avahi-daemon.service"
DISABLE_SERVICES="${DISABLE_SERVICES:-}"
if [[ "${BASE_MODE}" == "1" ]]; then
  DISABLE_SERVICES="rmtfs.service tqftpserv.service pd-mapper.service qrtr-ns.service"
fi
DISABLE_SERVICE_HOOKS=()
if [[ -n "${DISABLE_SERVICES}" ]]; then
  if [[ "${BASE_MODE}" == "1" ]]; then
    DISABLE_SERVICE_HOOKS+=(
      --customize-hook="chroot \"\$1\" sh -c 'for s in ${DISABLE_SERVICES}; do systemctl disable \"\$s\" >/dev/null 2>&1 || true; done'"
    )
  fi
  for dsvc in ${DISABLE_SERVICES}; do
    DISABLE_SERVICE_HOOKS+=(
      --customize-hook="test ! -e \"\$1/etc/systemd/system/multi-user.target.wants/${dsvc}\" && test ! -L \"\$1/etc/systemd/system/multi-user.target.wants/${dsvc}\""
    )
  done
fi

# Image-identity files (not owned by any .deb so upgrades never overwrite them).
printf '%s\n' "${DISTRO}" > "${CONF_STAGE}/distro"
printf '%s\n' "${DEFAULT_USER}" > "${CONF_STAGE}/factory-user"
chmod 0644 "${CONF_STAGE}/distro" "${CONF_STAGE}/factory-user"
IDENTITY_HOOK_CMD="install -d -m 0755 \"\$1/etc/headless-phone\" && install -m 0644 '${CONF_STAGE}/distro' \"\$1/etc/headless-phone/distro\" && install -m 0644 '${CONF_STAGE}/factory-user' \"\$1/etc/headless-phone/factory-user\""
if [[ "${BASE_MODE}" == "1" ]]; then
  printf 'generic-base\n' > "${CONF_STAGE}/image-kind"
  printf '%s\n' "${DEB_VERSION}" > "${CONF_STAGE}/system-version"
  chmod 0644 "${CONF_STAGE}/image-kind" "${CONF_STAGE}/system-version"
  IDENTITY_HOOK_CMD="${IDENTITY_HOOK_CMD} && install -m 0644 '${CONF_STAGE}/image-kind' \"\$1/etc/headless-phone/image-kind\" && install -m 0644 '${CONF_STAGE}/system-version' \"\$1/etc/headless-phone/system-version\" && install -d -m 0700 -o 0 -g 0 \"\$1/var/lib/headless-phone/firstboot-pkgs\""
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

# Build (or reuse prebuilt) native Debian .deb packages.
echo "=== Building headless-phone Debian packages (version=${DEB_VERSION}, target=${TARGET_TAG}) ==="
if [[ -n "${SYSTEM_DEB_PATH}" ]]; then
  test -f "${SYSTEM_DEB_PATH}" || { echo "ERROR: SYSTEM_DEB_PATH does not exist: ${SYSTEM_DEB_PATH}" >&2; exit 1; }
  install -m 0644 "${SYSTEM_DEB_PATH}" "${DEB_STAGE}/$(basename "${SYSTEM_DEB_PATH}")"
else
  bash "${REPO_ROOT}/packages/system/build-deb.sh" \
    --version "${DEB_VERSION}" \
    --repo-url "${APT_REPO_URL}" \
    --suite "${DEBIAN_SUITE}" \
    "${DEB_STAGE}"
fi

DEVICE_VERIFY_HOOKS=()
if [[ "${BASE_MODE}" == "0" ]]; then
  if [[ -n "${DEVICE_DEB_PATH}" ]]; then
    test -f "${DEVICE_DEB_PATH}" || { echo "ERROR: DEVICE_DEB_PATH does not exist: ${DEVICE_DEB_PATH}" >&2; exit 1; }
    install -m 0644 "${DEVICE_DEB_PATH}" "${DEB_STAGE}/$(basename "${DEVICE_DEB_PATH}")"
  else
    bash "${REPO_ROOT}/packages/device/build-deb.sh" \
      --device "${DEVICE}" \
      --version "${DEB_VERSION}" \
      "${DEB_STAGE}"
  fi

  if [[ -n "${KERNEL_DEB_DIR}" ]]; then
    test -d "${KERNEL_DEB_DIR}" || { echo "ERROR: KERNEL_DEB_DIR does not exist: ${KERNEL_DEB_DIR}" >&2; exit 1; }
    cp -a "${KERNEL_DEB_DIR}/headless-phone-kernel-${DEVICE}"*.deb "${DEB_STAGE}/"
  else
    bash "${REPO_ROOT}/packages/kernel/build-deb.sh" \
      --device "${DEVICE}" \
      --boot-dir "${OUT_DIR}/boot" \
      --version "${DEB_VERSION}" \
      "${DEB_STAGE}"
  fi
  DEVICE_VERIFY_HOOKS+=(
    --customize-hook="test \"\$(chroot \"\$1\" dpkg-query -W -f='\${Version}' headless-phone-device-${DEVICE})\" = '${DEB_VERSION}'"
    --customize-hook="test \"\$(chroot \"\$1\" dpkg-query -W -f='\${Version}' headless-phone-kernel-${DEVICE})\" = '${DEB_VERSION}'"
    --customize-hook="chroot \"\$1\" sh -c 'ls /lib/modules/*/modules.dep >/dev/null'"
  )
else
  DEVICE_VERIFY_HOOKS+=(
    --customize-hook="test ! -e \"\$1/etc/headless-phone/device\""
  )
fi

if [[ "${INSTALL_BTOP}" == "1" ]]; then
  if [[ -n "${BTOP_DEB_PATH}" ]]; then
    test -f "${BTOP_DEB_PATH}" || { echo "ERROR: BTOP_DEB_PATH does not exist: ${BTOP_DEB_PATH}" >&2; exit 1; }
    install -m 0644 "${BTOP_DEB_PATH}" "${DEB_STAGE}/btop_${BTOP_DEB_VERSION}_arm64.deb"
  else
    bash "${REPO_ROOT}/packages/btop/build-deb.sh" "${DEB_STAGE}"
    test -f "${DEB_STAGE}/btop_${BTOP_DEB_VERSION}_arm64.deb" || {
      echo "ERROR: expected built btop .deb missing: ${DEB_STAGE}/btop_${BTOP_DEB_VERSION}_arm64.deb" >&2
      exit 1
    }
  fi
  BTOP_DEB_SHA256="$(sha256sum "${DEB_STAGE}/btop_${BTOP_DEB_VERSION}_arm64.deb" | awk '{print $1}')"
  printf '%s  btop_%s_arm64.deb\n' "${BTOP_DEB_SHA256}" "${BTOP_DEB_VERSION}" > "${ROOTFS_OUT}/btop-deb.sha256"
  chmod 0644 "${ROOTFS_OUT}/btop-deb.sha256"
  BTOP_VERIFY_HOOKS+=(
    --customize-hook="test \"\$(chroot \"\$1\" dpkg-query -W -f='\${Version}' btop)\" = '${BTOP_DEB_VERSION}'"
  )
fi

chmod 0644 "${DEB_STAGE}/"*.deb
cp -a "${DEB_STAGE}/"*.deb "${ROOTFS_OUT}/debs/"
(cd "${ROOTFS_OUT}/debs" && LC_ALL=C sha256sum *.deb > SHA256SUMS.txt)
chmod 0644 "${ROOTFS_OUT}/debs/SHA256SUMS.txt"

PKG_CSV="$(IFS=,; echo "${PACKAGES[*]}")"

echo "=== Bootstrapping Debian ${DEBIAN_SUITE} (arm64, mode=${BOOTSTRAP_MODE}, docker=${INSTALL_DOCKER}) for ${TARGET_TAG} ==="
HEADLESS_DEFAULT_PASS="${DEFAULT_PASS}" mmdebstrap \
  --mode="${BOOTSTRAP_MODE}" \
  --architectures=arm64 \
  --variant=minbase \
  --components="main,non-free-firmware" \
  --include="${PKG_CSV}" \
  --customize-hook="${IDENTITY_HOOK_CMD}" \
  --customize-hook="printf '%s\n' 'headless-phone' > \"\$1/etc/hostname\"" \
  --customize-hook="chroot \"\$1\" sh -c 'for g in plugdev kvm audio video render; do getent group \"\$g\" >/dev/null || groupadd -r \"\$g\"; done; useradd -m -s /bin/bash -G ${USER_GROUPS} \"${DEFAULT_USER}\"'" \
  --customize-hook="printf '%s:%s\n' '${DEFAULT_USER}' \"\${HEADLESS_DEFAULT_PASS}\" | chroot \"\$1\" chpasswd" \
  --customize-hook="printf '%s ALL=(ALL:ALL) NOPASSWD:ALL\n' '${DEFAULT_USER}' > \"\$1/etc/sudoers.d/90-headless-phone\" && chmod 0440 \"\$1/etc/sudoers.d/90-headless-phone\"" \
  --customize-hook="chroot \"\$1\" passwd -l root" \
  --customize-hook="install -d -m 0755 \"\$1/tmp/headless-debs\" && cp '${DEB_STAGE}/'*.deb \"\$1/tmp/headless-debs/\" && chroot \"\$1\" sh -c 'HEADLESS_SKIP_BOOT_FLASH=1 exec dpkg -i /tmp/headless-debs/*.deb' && rm -rf \"\$1/tmp/headless-debs\"" \
  --customize-hook="audit_out=\"\$(chroot \"\$1\" dpkg --audit)\" && test -z \"\${audit_out}\"" \
  --customize-hook="test \"\$(chroot \"\$1\" dpkg-query -W -f='\${Version}' headless-phone-system)\" = '${DEB_VERSION}'" \
  "${DEVICE_VERIFY_HOOKS[@]}" \
  --customize-hook="rm -f \"\$1/etc/ssh/ssh_host_\"*_key \"\$1/etc/ssh/ssh_host_\"*_key.pub" \
  --customize-hook="rm -f \"\$1/etc/machine-id\" \"\$1/var/lib/dbus/machine-id\" && : > \"\$1/etc/machine-id\"" \
  --customize-hook="install -d -m 0700 -o 0 -g 0 \"\$1/var/lib/cloud/seed/nocloud\"" \
  --customize-hook="chroot \"\$1\" systemctl enable ${ENABLE_SERVICES}" \
  "${DISABLE_SERVICE_HOOKS[@]}" \
  --customize-hook="ln -sf /run/systemd/resolve/stub-resolv.conf \"\$1/etc/resolv.conf\"" \
  --customize-hook="printf 'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s %s main non-free-firmware\ndeb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s %s-updates main non-free-firmware\ndeb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://security.debian.org/debian-security %s-security main non-free-firmware\n' '${DEBIAN_MIRROR}' '${DEBIAN_SUITE}' '${DEBIAN_MIRROR}' '${DEBIAN_SUITE}' '${DEBIAN_SUITE}' > \"\$1/etc/apt/sources.list\" && chmod 0644 \"\$1/etc/apt/sources.list\"" \
  "${DOCKER_HOOKS[@]}" \
  "${BTOP_VERIFY_HOOKS[@]}" \
  --customize-hook="test -L \"\$1/lib\" && chroot \"\$1\" test -e /lib/ld-linux-aarch64.so.1" \
  --customize-hook="test ! -s \"\$1/etc/machine-id\"" \
  --customize-hook="test \"\$(readlink \"\$1/etc/resolv.conf\")\" = /run/systemd/resolve/stub-resolv.conf" \
  --customize-hook="test -x \"\$1/usr/lib/systemd/systemd-timesyncd\" && test -f \"\$1/usr/lib/systemd/system/systemd-timesyncd.service\" && test -f \"\$1/etc/systemd/timesyncd.conf\"" \
  --customize-hook="test \"\$(readlink \"\$1/etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service\")\" = /usr/lib/systemd/system/systemd-timesyncd.service" \
  --customize-hook="test \"\$(readlink \"\$1/etc/systemd/system/dbus-org.freedesktop.timesync1.service\")\" = /usr/lib/systemd/system/systemd-timesyncd.service" \
  --customize-hook="test ! -e \"\$1/etc/systemd/system/sysinit.target.wants/systemd-time-wait-sync.service\" && test ! -L \"\$1/etc/systemd/system/sysinit.target.wants/systemd-time-wait-sync.service\"" \
  --customize-hook="test \"\$(readlink \"\$1/usr/bin/cloud-init\")\" = /usr/sbin/cloud-init-lite" \
  --customize-hook="test -x \"\$1/usr/sbin/boot-ctl\" && test -x \"\$1/usr/sbin/brownout-guard\" && test -x \"\$1/usr/sbin/firstboot-provision\"" \
  --customize-hook="test ! -e \"\$1/usr/sbin/os-upgrade\" && test ! -e \"\$1/usr/local/sbin/os-upgrade\"" \
  --customize-hook="test -f \"\$1/usr/share/keyrings/headless-phone.asc\" && test -f \"\$1/etc/apt/sources.list.d/headless-phone.sources\"" \
  "${DEBIAN_SUITE}" \
  "${STAGE_DIR}/rootfs.tar" \
  "${DEBIAN_MIRROR}" \
  "${EXTRA_MIRRORS[@]}"

echo "=== Building ext4 + Android sparse userdata images (${ROOTFS_SIZE}) ==="
if [[ "${BASE_MODE}" == "1" ]]; then
  RAW_IMG="${ROOTFS_OUT}/base-rootfs-debian.ext4"
  SPARSE_IMG="${ROOTFS_OUT}/base-rootfs-debian.simg"
else
  RAW_IMG="${ROOTFS_OUT}/rootfs-${DEVICE}.ext4"
  SPARSE_IMG="${ROOTFS_OUT}/userdata-${DEVICE}.simg"
fi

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
