#!/usr/bin/env bash
# Build the headless-phone Arch Linux ARM aarch64 headless-btop .pkg.tar.zst package
# inside a GPG-verified Arch Linux ARM chroot from the shared packages/btop sources
# and rootfs/arch/packages/btop/PKGBUILD.
#
# Requires either a native aarch64 host (e.g. ubuntu-24.04-arm CI) or qemu-aarch64
# binfmt_misc support, plus unshare/gpg/gpgv/curl/zstd/tar/python3/chroot.
#
# Usage:
#   packages/btop/build-arch-pkg.sh [out_dir]
#
# Environment variables:
#   BOOTSTRAP_MODE  auto|root|unshare (default: auto)
#   ALARM_URL       Mirror or file:// URL for ArchLinuxARM-aarch64-latest.tar.gz (+ .sig)
#   ALARM_CACHE     Optional directory to cache the GPG-verified ALARM tarball & .sig
#   TARBALL_CACHE   Optional directory to cache the SHA-256-verified upstream btop tarball
#   BUILD_WORKDIR   Temporary build base directory (default: /tmp)
#   JOBS            Parallel make jobs (default: nproc)

set -euo pipefail
umask 022

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PKG_DIR="${REPO_ROOT}/packages/btop"
ARCH_DIR="${REPO_ROOT}/rootfs/arch"
OUT_DIR="${1:-${REPO_ROOT}/out/packages/btop-arch}"

# shellcheck source=/dev/null
source "${PKG_DIR}/VERSIONS.env"
# shellcheck source=../_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

die() { echo "ERROR: $*" >&2; exit 1; }

JOBS="${JOBS:-$(nproc 2>/dev/null || echo 4)}"
BOOTSTRAP_MODE="${BOOTSTRAP_MODE:-auto}"
BUILD_WORKDIR="${BUILD_WORKDIR:-/tmp}"

[[ "${JOBS}" =~ ^[1-9][0-9]*$ ]] || die "invalid JOBS: ${JOBS}"
[[ -n "${BTOP_ARCH_PKGREL:-}" && "${BTOP_ARCH_PKGREL}" =~ ^[1-9][0-9]*$ ]] || die "invalid BTOP_ARCH_PKGREL in VERSIONS.env"

for tool in unshare gpg gpgv curl zstd tar python3 chroot sha256sum; do
  command -v "${tool}" >/dev/null || die "missing host tool: ${tool}"
done
pkg_alarm_init_namespace "${BOOTSTRAP_MODE}"

mkdir -p "${BUILD_WORKDIR}" "${OUT_DIR}"
WORK_DIR="$(mktemp -d "${BUILD_WORKDIR}/headless-btop-arch-XXXXXX")"
trap 'pkg_cleanup_cache_tmps; rm -rf -- "${WORK_DIR}"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# 1. Verify pinned ALARM signing key + fetch/verify/cache ALARM tarball safely (locked, no TOCTOU).
pkg_fetch_verify_alarm_tarball "${REPO_ROOT}" "${WORK_DIR}"
echo "Verified Arch Linux ARM tarball GPG signature (${ALARM_FPR})."

# 2. Download & SHA-256-verify upstream btop source tarball on the host (verified before caching).
TARBALL_NAME="btop-${BTOP_UPSTREAM_VERSION}.tar.gz"
pkg_fetch_verify_btop_tarball "${WORK_DIR}" "${BTOP_UPSTREAM_VERSION}" "${BTOP_UPSTREAM_TARBALL_URL}" "${BTOP_UPSTREAM_TARBALL_SHA256}"

# 3. Stage LF-normalized PKGBUILD + shared btop sources and compute canonical recipe digest.
STAGE_PKG="${WORK_DIR}/stage-btop"
mkdir -p "${STAGE_PKG}"
sed 's/\r$//' "${ARCH_DIR}/packages/btop/PKGBUILD" > "${STAGE_PKG}/PKGBUILD"
cp "${TARBALL_PATH}" "${STAGE_PKG}/${TARBALL_NAME}"
shopt -s nullglob
SRC_FILES=("${PKG_DIR}/src/"* "${PKG_DIR}/patches/"*.patch)
shopt -u nullglob
(( ${#SRC_FILES[@]} > 0 )) || die "no btop telemetry source/patch files found under ${PKG_DIR}"
for f in "${SRC_FILES[@]}"; do
  sed 's/\r$//' "${f}" > "${STAGE_PKG}/$(basename "${f}")"
done

RECIPE_SHA256="$(python3 "${PKG_DIR}/recipe_digest.py" arch)"
echo "Computed headless-btop recipe SHA-256: ${RECIPE_SHA256}"

EXPECTED_PKG_NAME="headless-btop-${BTOP_UPSTREAM_VERSION}-${BTOP_ARCH_PKGREL}-aarch64.pkg.tar.zst"

# 4. Build inside an isolated Arch Linux ARM chroot and smoke-test the built binary.
build_in_chroot() {
  local root="${WORK_DIR}/root"
  mkdir -p "${root}"
  trap 'rm -rf -- "${WORK_DIR}/root"' EXIT
  tar --warning=no-unknown-keyword --numeric-owner --exclude='dev/*' --exclude='./dev/*' -xzpf "${ALARM_TAR}" -C "${root}"
  mkdir -p "${root}"/{dev,proc,run,tmp,build/pkg,build/out}
  cp -a "${STAGE_PKG}/." "${root}/build/pkg/"
  rm -f "${root}/etc/resolv.conf"
  cp -L /etc/resolv.conf "${root}/etc/resolv.conf"

  cat > "${root}/build/run-makepkg.sh" <<'CHROOT_EOF'
#!/usr/bin/env bash
set -euo pipefail
umask 022
jobs="$1"
source_date_epoch="$2"
expected_pkg="$3"
expected_ver="$4"

cd /build
sed 's/^CheckSpace/#CheckSpace/' /etc/pacman.conf > /build/pacman.conf
mkdir -p /build/hooks
ln -sf /dev/null /build/hooks/10-openssh-mark-sshd-for-restart.hook
ln -sf /dev/null /build/hooks/36-systemd-modules-load.hook
pac() { pacman --hookdir /build/hooks --config /build/pacman.conf --noconfirm --disable-sandbox "$@"; }

pacman-key --init
pacman-key --populate archlinuxarm
for pkg in linux-aarch64 linux-firmware; do
  if pacman -Qq "${pkg}" >/dev/null 2>&1; then pac -Rns "${pkg}"; fi
done
sed -i '1iServer = https://mirrors.dotsrc.org/archlinuxarm/$arch/$repo' /etc/pacman.d/mirrorlist
pac -Syu --needed base-devel

useradd -r -m -d /build/home builder
chown -R builder: /build/pkg
(
  cd /build/pkg
  runuser -u builder -- env \
    MAKEFLAGS="-j${jobs}" \
    SOURCE_DATE_EPOCH="${source_date_epoch}" \
    PKGEXT=".pkg.tar.zst" \
    PACKAGER="headless-phone <apt@headless-phone.funnyhat.club>" \
    makepkg --noconfirm
)

pkg_file="/build/pkg/${expected_pkg}"
test -s "${pkg_file}"

# Smoke-test installation and binary execution inside the Arch chroot.
pac -U "${pkg_file}"
ver_out="$(/usr/bin/btop --version)"
ver_clean="$(printf '%s\n' "${ver_out}" | sed -E 's/\x1b\[[0-9;]*[[:alpha:]]//g')"
echo "Smoke test: ${ver_clean}"
grep -Eq "^btop version: ${expected_ver}([+[:space:]]|\$)" <<<"${ver_clean}"
grep -Fq "GPU_SUPPORT=true" <<<"${ver_clean}"

install -m 0644 "${pkg_file}" "/build/out/${expected_pkg}"
CHROOT_EOF
  chmod 0755 "${root}/build/run-makepkg.sh"

  pkg_run_alarm_chroot "${root}" /build/run-makepkg.sh \
    "${JOBS}" "${BTOP_SOURCE_DATE_EPOCH}" "${EXPECTED_PKG_NAME}" "${BTOP_UPSTREAM_VERSION}"

  install -m 0644 "${root}/build/out/${EXPECTED_PKG_NAME}" "${WORK_DIR}/${EXPECTED_PKG_NAME}"
}

export -f build_in_chroot
export WORK_DIR ALARM_TAR STAGE_PKG JOBS BTOP_SOURCE_DATE_EPOCH EXPECTED_PKG_NAME BTOP_UPSTREAM_VERSION

echo "=== Building ${EXPECTED_PKG_NAME} natively in verified Arch Linux ARM chroot ==="
"${ALARM_NS[@]}" bash -euo pipefail -c build_in_chroot

install -m 0644 "${WORK_DIR}/${EXPECTED_PKG_NAME}" "${OUT_DIR}/${EXPECTED_PKG_NAME}"
(
  cd "${OUT_DIR}"
  LC_ALL=C sha256sum "${EXPECTED_PKG_NAME}" > SHA256SUMS.txt
)
printf 'headless-btop=%s\n' "${RECIPE_SHA256}" > "${OUT_DIR}/RECIPE-SHA256.txt"
chmod 0644 "${OUT_DIR}/SHA256SUMS.txt" "${OUT_DIR}/RECIPE-SHA256.txt"

echo "=== Arch package built successfully ==="
ls -lh "${OUT_DIR}/${EXPECTED_PKG_NAME}"
cat "${OUT_DIR}/SHA256SUMS.txt"
cat "${OUT_DIR}/RECIPE-SHA256.txt"
