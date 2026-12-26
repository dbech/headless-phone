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

die() { echo "ERROR: $*" >&2; exit 1; }

JOBS="${JOBS:-$(nproc 2>/dev/null || echo 4)}"
BOOTSTRAP_MODE="${BOOTSTRAP_MODE:-auto}"
BUILD_WORKDIR="${BUILD_WORKDIR:-/tmp}"
ALARM_URL="${ALARM_URL:-https://mirrors.dotsrc.org/archlinuxarm/os/ArchLinuxARM-aarch64-latest.tar.gz}"

[[ "${JOBS}" =~ ^[1-9][0-9]*$ ]] || die "invalid JOBS: ${JOBS}"
[[ -n "${BTOP_ARCH_PKGREL:-}" && "${BTOP_ARCH_PKGREL}" =~ ^[1-9][0-9]*$ ]] || die "invalid BTOP_ARCH_PKGREL in VERSIONS.env"

if [[ "${BOOTSTRAP_MODE}" == "auto" ]]; then
  if (( EUID == 0 )); then BOOTSTRAP_MODE="root"; else BOOTSTRAP_MODE="unshare"; fi
fi
case "${BOOTSTRAP_MODE}" in
  root)
    (( EUID == 0 )) || die "BOOTSTRAP_MODE=root requires root"
    ns=()
    ;;
  unshare)
    ns=(unshare --user --map-auto --map-root-user --mount --pid --fork --kill-child)
    ;;
  *)
    die "unsupported BOOTSTRAP_MODE '${BOOTSTRAP_MODE}' (use auto, unshare, or root)"
    ;;
esac

for tool in unshare gpg gpgv curl zstd tar python3 chroot sha256sum; do
  command -v "${tool}" >/dev/null || die "missing host tool: ${tool}"
done

if [[ "$(uname -m)" != "aarch64" ]]; then
  grep -qs '^enabled' /proc/sys/fs/binfmt_misc/qemu-aarch64* ||
    die "install qemu-user with aarch64 binfmt_misc support (or run on an aarch64 host)"
fi

"${ns[@]}" unshare --mount --pid --fork true ||
  die "cannot create build namespace (check subuid/subgid and mount permissions)"

mkdir -p "${BUILD_WORKDIR}" "${OUT_DIR}"
WORK_DIR="$(mktemp -d "${BUILD_WORKDIR}/headless-btop-arch-XXXXXX")"
trap 'rm -rf -- "${WORK_DIR}"' EXIT

# 1. Verify pinned ALARM signing key fingerprint before trusting any archive.
ALARM_KEY="${ARCH_DIR}/keys/alarm-builder.asc"
mkdir -m 0700 "${WORK_DIR}/gpg"
KEY_COLONS="$(gpg --homedir "${WORK_DIR}/gpg" --batch --with-colons --show-keys "${ALARM_KEY}")"
PUB_COUNT="$(printf '%s\n' "${KEY_COLONS}" | awk -F: '/^pub:/{n++} END{print n+0}')"
[[ "${PUB_COUNT}" == "1" ]] || die "expected exactly 1 primary key in ALARM signing keyring (got ${PUB_COUNT})"
ALARM_FPR="$(printf '%s\n' "${KEY_COLONS}" | awk -F: '/^pub:/{primary=1} /^fpr:/ && primary {print $10; primary=0}')"
[[ "${ALARM_FPR}" == "68B3537F39A313B3E574D06777193F152BDBE6A6" ]] || die "unexpected ALARM signing key fingerprint: ${ALARM_FPR}"
gpg --batch --dearmor < "${ALARM_KEY}" > "${WORK_DIR}/alarm.gpg"

if [[ -n "${ALARM_CACHE:-}" ]]; then
  mkdir -p "${ALARM_CACHE}"
  ALARM_TAR="${ALARM_CACHE}/ArchLinuxARM-aarch64-latest.tar.gz"
  ALARM_SIG="${ALARM_TAR}.sig"
else
  ALARM_TAR="${WORK_DIR}/alarm.tar.gz"
  ALARM_SIG="${WORK_DIR}/alarm.tar.gz.sig"
fi

if [[ ! -f "${ALARM_TAR}" || ! -f "${ALARM_SIG}" ]]; then
  echo "Downloading Arch Linux ARM root tarball + signature..."
  curl -fsSL --retry 3 -o "${ALARM_SIG}.tmp" "${ALARM_URL}.sig"
  curl -fsSL --retry 3 -o "${ALARM_TAR}.tmp" "${ALARM_URL}"
  mv -f "${ALARM_SIG}.tmp" "${ALARM_SIG}"
  mv -f "${ALARM_TAR}.tmp" "${ALARM_TAR}"
fi
gpgv --keyring "$(realpath "${WORK_DIR}/alarm.gpg")" "${ALARM_SIG}" "${ALARM_TAR}"
echo "Verified Arch Linux ARM tarball GPG signature (${ALARM_FPR})."

# 2. Download & SHA-256-verify upstream btop source tarball on the host.
TARBALL_NAME="btop-${BTOP_UPSTREAM_VERSION}.tar.gz"
if [[ -n "${TARBALL_CACHE:-}" ]]; then
  mkdir -p "${TARBALL_CACHE}"
  TARBALL_PATH="${TARBALL_CACHE}/${TARBALL_NAME}"
else
  TARBALL_PATH="${WORK_DIR}/${TARBALL_NAME}"
fi

if [[ ! -f "${TARBALL_PATH}" ]]; then
  echo "Downloading ${BTOP_UPSTREAM_TARBALL_URL}..."
  curl -fsSL --retry 3 -o "${TARBALL_PATH}.tmp" "${BTOP_UPSTREAM_TARBALL_URL}"
  mv -f "${TARBALL_PATH}.tmp" "${TARBALL_PATH}"
fi

GOT_SHA="$(sha256sum "${TARBALL_PATH}" | awk '{print $1}')"
if [[ "${GOT_SHA}" != "${BTOP_UPSTREAM_TARBALL_SHA256}" ]]; then
  echo "ERROR: upstream btop tarball SHA-256 mismatch!" >&2
  echo "  got : ${GOT_SHA}" >&2
  echo "  want: ${BTOP_UPSTREAM_TARBALL_SHA256}" >&2
  exit 1
fi
echo "Verified upstream btop tarball SHA-256: ${GOT_SHA}"

# 3. Stage LF-normalized PKGBUILD + shared btop sources and compute canonical recipe digest.
STAGE_PKG="${WORK_DIR}/stage-btop"
mkdir -p "${STAGE_PKG}"
sed 's/\r$//' "${ARCH_DIR}/packages/btop/PKGBUILD" > "${STAGE_PKG}/PKGBUILD"
cp "${TARBALL_PATH}" "${STAGE_PKG}/${TARBALL_NAME}"
shopt -s nullglob
SRC_FILES=("${PKG_DIR}/src/"* "${PKG_DIR}/patches/"*.patch)
shopt -u nullglob
(( ${#SRC_FILES[@]} > 0 )) || die "no btop telemetry source/patch files found under ${PKG_DIR}"
RECIPE_FILES=("${STAGE_PKG}/PKGBUILD" "${PKG_DIR}/build-arch-pkg.sh")
for f in "${SRC_FILES[@]}"; do
  sed 's/\r$//' "${f}" > "${STAGE_PKG}/$(basename "${f}")"
  RECIPE_FILES+=("${STAGE_PKG}/$(basename "${f}")")
done

RECIPE_SHA256="$(python3 "${REPO_ROOT}/pacman/build_repo.py" --compute-recipe-digest "${RECIPE_FILES[@]}")"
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

cp "${pkg_file}" "/build/out/${expected_pkg}"
CHROOT_EOF
  chmod 0755 "${root}/build/run-makepkg.sh"

  unshare --mount --pid --fork --kill-child bash -euo pipefail -c '
    root="$1"; shift
    mount -t proc proc "$root/proc"
    mount -t tmpfs -o mode=0755 tmpfs "$root/dev"
    for dev in null zero random urandom tty full; do
      touch "$root/dev/$dev"
      mount --bind "/dev/$dev" "$root/dev/$dev"
    done
    mkdir "$root/dev/pts" "$root/dev/shm"
    mount -t devpts -o newinstance,ptmxmode=0666,mode=0620 devpts "$root/dev/pts"
    mount -t tmpfs tmpfs "$root/dev/shm"
    ln -s pts/ptmx "$root/dev/ptmx"
    ln -s /proc/self/fd "$root/dev/fd"
    streams=(stdin stdout stderr)
    for n in 0 1 2; do
      ln -s "/proc/self/fd/$n" "$root/dev/${streams[n]}"
    done
    mount -t tmpfs tmpfs "$root/tmp"
    mount -t tmpfs tmpfs "$root/run"
    mount -t tmpfs -o mode=0755 tmpfs "$root/var/cache/pacman/pkg"
    exec chroot "$root" /usr/bin/env -i HOME=/root PATH=/usr/local/sbin:/usr/local/bin:/usr/bin \
      TERM=dumb LANG=C.UTF-8 /bin/bash /build/run-makepkg.sh "$@"
  ' _ "${root}" "${JOBS}" "${BTOP_SOURCE_DATE_EPOCH}" "${EXPECTED_PKG_NAME}" "${BTOP_UPSTREAM_VERSION}"

  cp "${root}/build/out/${EXPECTED_PKG_NAME}" "${WORK_DIR}/${EXPECTED_PKG_NAME}"
}

export -f build_in_chroot
export WORK_DIR ALARM_TAR STAGE_PKG JOBS BTOP_SOURCE_DATE_EPOCH EXPECTED_PKG_NAME BTOP_UPSTREAM_VERSION

echo "=== Building ${EXPECTED_PKG_NAME} natively in verified Arch Linux ARM chroot ==="
"${ns[@]}" bash -euo pipefail -c build_in_chroot

cp "${WORK_DIR}/${EXPECTED_PKG_NAME}" "${OUT_DIR}/${EXPECTED_PKG_NAME}"
chmod 0644 "${OUT_DIR}/${EXPECTED_PKG_NAME}"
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
