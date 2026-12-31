#!/usr/bin/env bash
# Assemble Arch Linux ARM userspace using native headless-phone Pacman packages
# (headless-phone-system, headless-phone-device-<device>, headless-phone-kernel-<device>,
# and Pixel/Qualcomm-aware headless-btop).
set -euo pipefail
umask 022
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
# shellcheck source=../build.sh
source "$REPO_ROOT/rootfs/build.sh"
# shellcheck source=../../packages/_pkg_common.sh
source "$REPO_ROOT/packages/_pkg_common.sh"

die() { echo "ERROR: $*" >&2; exit 1; }
usage() {
  cat <<'EOF'
Usage: rootfs/arch/build.sh (--base | <device>)
Device mode requires OUT_DIR/boot/{boot-manifest.json,SHA256SUMS.txt,modules-*.tar.zst}.
Base mode (--base) builds a generic shared Arch rootfs (out/base/rootfs-arch/base-rootfs-arch.{ext4,simg}).
BOOTSTRAP_MODE=auto|root|unshare  ROOTFS_SIZE=3584M  INSTALL_DOCKER=1  INSTALL_BTOP=1
COLLECT_ARCH_SOURCES=1|0 (default: 1 = full GPL/copyleft corresponding source archive)
BUILD_{TPU,LM,VPU,GXP,CAMERA,GPU,SENSORS,GNSS}_RUNTIME=0|1 (default: by SoC, as on Debian)
SYSTEM_PKG_PATH=...  DEVICE_PKG_PATH=...  KERNEL_PKG_DIR=...  BTOP_PKG_PATH=...
PACMAN_REPO_URL=https://repo.headless-phone.funnyhat.club/pacman
DEFAULT_USER=admin  DEFAULT_PASS=headless  BUILD_WORKDIR=/tmp  CI_JOBS=nproc
ALARM_URL may point to a mirror or local file:// archive with adjacent .sig.
ALARM_CACHE may point to a local cache directory for the GPG-verified ALARM tarball & .sig.
EOF
}

case "${1:-}" in -h|--help) usage; exit 0 ;; esac
[[ $# == 1 ]] || { usage >&2; exit 1; }
DISTRO=arch
BASE_MODE=0
DEVICE=""
arch_size="${ROOTFS_SIZE:-3584M}"
if [[ "$1" == "--base" ]]; then
  BASE_MODE=1
  # shellcheck source=/dev/null
  source "${REPO_ROOT}/kernel/VERSIONS.env"
  # shellcheck source=/dev/null
  source "${REPO_ROOT}/packages/VERSIONS.env"
  # shellcheck source=/dev/null
  source "${REPO_ROOT}/packages/btop/VERSIONS.env"
  ROOTFS_LABEL="${ROOTFS_LABEL:-headless-root}"
  DEVICE_DIR=""
  OUT_DIR="${OUT_DIR:-$REPO_ROOT/out/base}"
else
  DEVICE="$1"
  load_device_profile
  DEVICE_DIR="$REPO_ROOT/devices/$DEVICE"
  OUT_DIR="${OUT_DIR:-$REPO_ROOT/out/$DEVICE}"
fi
ROOTFS_SIZE="$arch_size"
ROOTFS_OUT="$OUT_DIR/rootfs-arch"
DEFAULT_USER="${DEFAULT_USER:-admin}"
DEFAULT_PASS="${DEFAULT_PASS:-headless}"
INSTALL_DOCKER="${INSTALL_DOCKER:-1}"
INSTALL_BTOP="${INSTALL_BTOP:-1}"
SYSTEM_PKG_PATH="${SYSTEM_PKG_PATH:-}"
DEVICE_PKG_PATH="${DEVICE_PKG_PATH:-}"
KERNEL_PKG_DIR="${KERNEL_PKG_DIR:-}"
BTOP_PKG_PATH="${BTOP_PKG_PATH:-}"
PACMAN_REPO_URL="${PACMAN_REPO_URL:-${PACMAN_REPO_URL_DEFAULT:-https://repo.headless-phone.funnyhat.club/pacman}}"
COLLECT_ARCH_SOURCES="${COLLECT_ARCH_SOURCES:-1}"
CI_JOBS="${CI_JOBS:-$(nproc)}"
BOOTSTRAP_MODE="${BOOTSTRAP_MODE:-auto}"
[[ "$DEFAULT_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "$DEFAULT_USER" != root ]] || die "invalid DEFAULT_USER"
[[ "$DEFAULT_PASS" != *$'\n'* && "$DEFAULT_PASS" != *$'\r'* ]] || die "invalid DEFAULT_PASS"
[[ "$INSTALL_DOCKER" =~ ^[01]$ ]] || die "INSTALL_DOCKER must be 0 or 1"
[[ "$INSTALL_BTOP" =~ ^[01]$ ]] || die "INSTALL_BTOP must be 0 or 1"
[[ "$COLLECT_ARCH_SOURCES" =~ ^[01]$ ]] || die "COLLECT_ARCH_SOURCES must be 0 or 1"
[[ "$ROOTFS_SIZE" =~ ^[1-9][0-9]*[KMGTP]?$ ]] || die "invalid ROOTFS_SIZE"
[[ "$CI_JOBS" =~ ^[1-9][0-9]*$ ]] || die "invalid CI_JOBS"
[[ "$BOOTSTRAP_MODE" =~ ^(auto|root|unshare)$ ]] || die "unsupported BOOTSTRAP_MODE (use auto, unshare, or root)"

pkg_select_device_runtimes 1

shopt -s nullglob
KVER=""
if [[ "$BASE_MODE" == 0 ]]; then
  archives=("$OUT_DIR"/boot/modules-*.tar.zst)
  (( ${#archives[@]} == 1 )) || die "expected exactly one modules archive under $OUT_DIR/boot"
  MODULES_TAR="${archives[0]}"
  KVER="${MODULES_TAR##*/modules-}"
  KVER="${KVER%.tar.zst}"
  [[ "$KVER" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.+-]*$ ]] || die "invalid kernel release"
  if [[ -z "${KERNEL_PKG_DIR}" ]]; then
    [[ -f "$OUT_DIR/boot/boot-manifest.json" && -f "$OUT_DIR/boot/SHA256SUMS.txt" ]] ||
      die "expected boot-manifest.json and SHA256SUMS.txt under $OUT_DIR/boot (run initramfs/build.sh first)"
  fi
fi
shopt -u nullglob

for tool in unshare gpg gpgv curl zstd tar python3 mkfs.ext4 img2simg chroot sha256sum; do
  command -v "$tool" >/dev/null || die "missing host tool: $tool"
done
if [[ "$COLLECT_ARCH_SOURCES" == 1 || -n "${AUDIOREACH_TPLG_BUILD:-}" ]]; then
  command -v git >/dev/null || die "missing host tool: git (required when COLLECT_ARCH_SOURCES=1 or AUDIOREACH_TPLG_BUILD is set)"
fi
if [[ "$BASE_MODE" == 0 && -z "${DEVICE_PKG_PATH}" ]] && (( ${#RUNTIMES[@]} )) && [[ -z "${CC:-}" ]]; then
  cc=aarch64-linux-gnu-gcc
  if [[ "$(uname -m)" == aarch64 ]]; then cc=gcc; fi
  command -v "$cc" >/dev/null || die "missing host tool: $cc (needed for the ${RUNTIMES[*]} runtimes)"
fi

pkg_alarm_init_namespace "$BOOTSTRAP_MODE"

RAW_PKG_VERSION="$(resolve_headless_pkg_version "$REPO_ROOT")"
pkg_sanitize_arch_version "$REPO_ROOT" "$RAW_PKG_VERSION"
ARCH_PKGVER="$PKGVER"
ARCH_PKGREL="$RESOLVED_PKGREL"

mkdir -p "${BUILD_WORKDIR:-/tmp}" "$ROOTFS_OUT"
work="$(mktemp -d "${BUILD_WORKDIR:-/tmp}/headless-arch-XXXXXX")"
cleanup() {
  pkg_cleanup_cache_tmps
  rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
stage="$work/stage"
mkdir -p "$stage/headless-pkgs" "$stage/prebuilt-btop" "$stage/identity" "$stage/packages" "$work/output/pkgs"
export PYTHONDONTWRITEBYTECODE=1

# 1. Stage image-identity files (not owned by any package so upgrades never overwrite them).
printf '%s\n' "arch" > "$stage/identity/distro"
printf '%s\n' "$DEFAULT_USER" > "$stage/identity/factory-user"
if [[ "$BASE_MODE" == 1 ]]; then
  printf '%s\n' "generic-base" > "$stage/identity/image-kind"
  printf '%s\n' "${ARCH_PKGVER}-${ARCH_PKGREL}" > "$stage/identity/system-version"
  if [[ "${REQUIRE_SIGNED_FIRSTBOOT_PKGS:-0}" == "1" ]]; then
    printf '1\n' > "$stage/identity/require-signed-firstboot-pkgs"
  fi
fi
chmod 0644 "$stage/identity/"*

# 2. Build (or reuse prebuilt) native Arch .pkg.tar.zst packages.
echo "=== Building headless-phone Arch packages (version=${ARCH_PKGVER}-${ARCH_PKGREL}, target=${DEVICE:-base}) ==="
if [[ -n "${SYSTEM_PKG_PATH}" ]]; then
  [[ -f "${SYSTEM_PKG_PATH}" ]] || die "SYSTEM_PKG_PATH does not exist: ${SYSTEM_PKG_PATH}"
  install -m 0644 "${SYSTEM_PKG_PATH}" "$stage/headless-pkgs/$(basename "${SYSTEM_PKG_PATH}")"
else
  bash "${REPO_ROOT}/packages/system/build-arch-pkg.sh" \
    --version "${ARCH_PKGVER}" \
    --pkgrel "${ARCH_PKGREL}" \
    --repo-url "${PACMAN_REPO_URL}" \
    "$stage/headless-pkgs"
fi

if [[ "$BASE_MODE" == 0 ]]; then
  if [[ -n "${DEVICE_PKG_PATH}" ]]; then
    [[ -f "${DEVICE_PKG_PATH}" ]] || die "DEVICE_PKG_PATH does not exist: ${DEVICE_PKG_PATH}"
    install -m 0644 "${DEVICE_PKG_PATH}" "$stage/headless-pkgs/$(basename "${DEVICE_PKG_PATH}")"
  else
    dev_pkg_args=(
      --device "${DEVICE}"
      --version "${ARCH_PKGVER}"
      --pkgrel "${ARCH_PKGREL}"
    )
    if [[ -n "${AUDIOREACH_TPLG_BUILD:-}" ]]; then
      mkdir -p "$work/sources"
      dev_pkg_args+=(--topology-source-out "$work/sources/audioreach-topology.tar.zst")
    fi
    bash "${REPO_ROOT}/packages/device/build-arch-pkg.sh" \
      "${dev_pkg_args[@]}" \
      "$stage/headless-pkgs"
  fi

  if [[ -n "${KERNEL_PKG_DIR}" ]]; then
    [[ -d "${KERNEL_PKG_DIR}" ]] || die "KERNEL_PKG_DIR does not exist: ${KERNEL_PKG_DIR}"
    shopt -s nullglob
    kpkgs=("${KERNEL_PKG_DIR}/headless-phone-kernel-${DEVICE}"*.pkg.tar.*)
    shopt -u nullglob
    (( ${#kpkgs[@]} >= 2 )) || die "expected versioned + metapackage kernel .pkg.tar.* under ${KERNEL_PKG_DIR}"
    cp -a "${kpkgs[@]}" "$stage/headless-pkgs/"
  else
    bash "${REPO_ROOT}/packages/kernel/build-arch-pkg.sh" \
      --device "${DEVICE}" \
      --boot-dir "$OUT_DIR/boot" \
      --version "${ARCH_PKGVER}" \
      --pkgrel "${ARCH_PKGREL}" \
      "$stage/headless-pkgs"
  fi
fi

chmod 0644 "$stage/headless-pkgs/"*.pkg.tar.*
cp -a "$stage/headless-pkgs/"*.pkg.tar.* "$work/output/pkgs/"

# 3. Stage chroot setup script, upstream ALARM package list, and shared/device/btop PKGBUILDs.
install -m755 "$HERE/setup-rootfs.sh" "$stage/"
cp "$HERE/packages/base.txt" "$stage/packages.txt"
if [[ "$BASE_MODE" == 1 ]]; then
  cat >> "$stage/packages.txt" <<'EOF'
# Shared Qualcomm firmware and userspace tools (services disabled by default in base)
linux-firmware-qcom
linux-firmware-atheros
linux-firmware-mediatek
libqmi
i2c-tools
EOF
elif [[ -f "$DEVICE_DIR/arch/packages.txt" ]]; then
  cat "$DEVICE_DIR/arch/packages.txt" >> "$stage/packages.txt"
fi
shopt -s nullglob
for recipe in "$HERE"/packages/*/PKGBUILD; do
  [[ "${recipe%/*}" == "$HERE/packages/btop" ]] && continue
  cp -R "${recipe%/*}" "$stage/packages/"
done
if [[ "$BASE_MODE" == 0 ]]; then
  for recipe in "$DEVICE_DIR"/arch/packages/*/PKGBUILD; do
    cp -R "${recipe%/*}" "$stage/packages/"
  done
fi
shopt -u nullglob
if [[ "$INSTALL_BTOP" == 1 ]]; then
  if [[ -n "${BTOP_PKG_PATH}" ]]; then
    [[ -f "${BTOP_PKG_PATH}" ]] || die "BTOP_PKG_PATH does not exist: ${BTOP_PKG_PATH}"
    install -m 0644 "${BTOP_PKG_PATH}" "$stage/prebuilt-btop/$(basename "${BTOP_PKG_PATH}")"
    install -m 0644 "${BTOP_PKG_PATH}" "$work/output/pkgs/$(basename "${BTOP_PKG_PATH}")"
  else
    # One source for both distros. The checksums are of the LF files, but Git may
    # check them out as CRLF on Windows.
    mkdir "$stage/packages/btop"
    for file in "$HERE/packages/btop/PKGBUILD" "$REPO_ROOT/packages/btop/src/btop_pixel.hpp" \
        "$REPO_ROOT/packages/btop/patches/0001-pixel-gs101-telemetry.patch"; do
      sed 's/\r$//' "$file" > "$stage/packages/btop/${file##*/}"
    done
  fi
fi

# 4. Never trust a downloaded or cached archive until its detached signature verifies.
pkg_fetch_verify_alarm_tarball "$REPO_ROOT" "$work"

# 5. Extract, configure, pack and clean up under the same uid mapping. Keep host
# mounts in a shorter-lived private namespace so mkfs never sees /proc or /dev.
build_image() {
  local root="$work/root"
  mkdir "$root"
  trap 'rm -rf -- "$work/root"' EXIT
  tar --warning=no-unknown-keyword --numeric-owner --exclude='dev/*' --exclude='./dev/*' -xzpf "$ALARM_TAR" -C "$root"
  mkdir -p "$root"/{dev,proc,run,tmp,build}
  cp -R "$stage/." "$root/build/"
  # PKGBUILD and list files can be checked out as CRLF by Git on Windows.
  sed -i 's/\r$//' "$root/build/"*.txt
  shopt -s nullglob
  for recipe in "$root/build/packages/"*/PKGBUILD; do
    sed -i 's/\r$//' "$recipe"
  done
  shopt -u nullglob
  rm -f "$root/etc/resolv.conf"
  cp -L /etc/resolv.conf "$root/etc/resolv.conf"
  pkg_run_alarm_chroot "$root" /build/setup-rootfs.sh \
    "$DEFAULT_USER" "$KVER" "$INSTALL_DOCKER" "$CI_JOBS" \
    "${DEVICE:-__base__}" "${DISABLE_SERVICES:-}" "$ROOTFS_LABEL"
  if [[ "$BASE_MODE" == 1 ]]; then
    cp "$root/build/pacman-manifest.tsv" "$work/output/pacman-manifest-arch.tsv"
  else
    cp "$root/build/pacman-manifest.tsv" "$work/output/pacman-manifest-$DEVICE-arch.tsv"
  fi
  if [[ -d "$root/build/sources" ]]; then
    mkdir -p "$work/sources"
    cp -a "$root/build/sources/." "$work/sources/"
  fi
  if [[ -d "$root/build/built-pkgs" ]]; then
    shopt -s nullglob
    local bpkgs=("$root/build/built-pkgs/"*.pkg.tar.*)
    shopt -u nullglob
    if (( ${#bpkgs[@]} )); then
      install -m 0644 "${bpkgs[@]}" "$work/output/pkgs/"
    fi
  fi
  rm -rf "$root/build"

  if [[ "$BASE_MODE" == 1 ]]; then
    test ! -e "$root/etc/headless-phone/device"
    test "$(cat "$root/etc/headless-phone/image-kind")" = "generic-base"
    test -s "$root/etc/headless-phone/system-version"
  else
    test -f "$root/usr/lib/modules/$KVER/modules.dep"
  fi
  test -x "$root/usr/bin/boot-ctl"
  test -x "$root/usr/bin/firstboot-provision"
  test -x "$root/usr/bin/hw-status"
  test -f "$root/usr/lib/headless-phone/headless_bionic.py"
  test -f "$root/etc/pacman.d/headless-phone.conf"
  test -f "$root/usr/share/pacman/keyrings/headless-phone.gpg"
  test -f "$root/usr/share/pacman/keyrings/headless-phone-trusted"
  test "$(readlink "$root/usr/local/bin/cloud-init")" = "/usr/bin/cloud-init-lite"
  test ! -e "$root/usr/bin/os-upgrade" && test ! -e "$root/usr/local/sbin/os-upgrade"
  test ! -e "$root/usr/bin/pacman-repo-sync" && test ! -e "$root/usr/local/sbin/pacman-repo-sync"
  test ! -s "$root/etc/machine-id"
  test "$(stat -c '%u:%g' "$root/home/$DEFAULT_USER")" = 1000:1000

  local raw="$work/output/rootfs-$DEVICE-arch.ext4"
  if [[ "$BASE_MODE" == 1 ]]; then
    raw="$work/output/base-rootfs-arch.ext4"
  fi
  truncate -s "$ROOTFS_SIZE" "$raw"
  mkfs.ext4 -q -F -L "$ROOTFS_LABEL" -d "$root" "$raw"
}
export -f build_image
export work stage ALARM_TAR KVER DEFAULT_USER INSTALL_DOCKER CI_JOBS DISABLE_SERVICES
export ROOTFS_LABEL ROOTFS_SIZE DEVICE BASE_MODE
# Pass the password only on stdin, never in the command line or chroot environment.
export -n DEFAULT_PASS
printf '%s\n' "$DEFAULT_PASS" | "${ALARM_NS[@]}" bash -euo pipefail -c build_image
chmod 0644 "$work/output/pkgs/"*.pkg.tar.*
(
  cd "$work/output/pkgs"
  LC_ALL=C sha256sum *.pkg.tar.* > SHA256SUMS.txt
)
chmod 0644 "$work/output/pkgs/SHA256SUMS.txt"

shopt -s nullglob
btop_pkgs=("$work/output/pkgs"/headless-btop-*.pkg.tar.*)
shopt -u nullglob
if (( ${#btop_pkgs[@]} == 1 )); then
  btop_name="$(basename "${btop_pkgs[0]}")"
  btop_sha="$(sha256sum "${btop_pkgs[0]}" | awk '{print $1}')"
  printf '%s  %s\n' "$btop_sha" "$btop_name" > "$work/output/btop-pkg.sha256"
  chmod 0644 "$work/output/btop-pkg.sha256"
fi

if [[ -n "${LOCAL_SOURCES_OUT:-}" ]]; then
  rm -rf "${LOCAL_SOURCES_OUT}"
  mkdir -p "${LOCAL_SOURCES_OUT}"
  if [[ -d "$work/sources" ]]; then
    cp -a "$work/sources/." "${LOCAL_SOURCES_OUT}/"
  fi
fi

if [[ "${SKIP_SOURCE_COLLECTION:-0}" != 1 ]]; then
  source_mode="full"
  if [[ "$COLLECT_ARCH_SOURCES" == 0 ]]; then
    source_mode="local-only"
  fi
  if [[ "$BASE_MODE" == 1 ]]; then
    collect_args=(
      --target base
      --output-dir "$work/output"
      --manifest "$work/output/pacman-manifest-arch.tsv"
      --sources-dir "$work/sources"
      --mode "$source_mode"
      --docker-enabled "$INSTALL_DOCKER"
    )
  else
    collect_args=(
      --device "$DEVICE"
      --output-dir "$work/output"
      --manifest "$work/output/pacman-manifest-$DEVICE-arch.tsv"
      --sources-dir "$work/sources"
      --mode "$source_mode"
      --docker-enabled "$INSTALL_DOCKER"
    )
  fi
  if [[ -n "${ARCH_SOURCE_CACHE_DIR:-}" ]]; then
    collect_args+=(--work-dir "$ARCH_SOURCE_CACHE_DIR")
  fi
  python3 "$HERE/collect_arch_sources.py" "${collect_args[@]}"
fi
if [[ "$BASE_MODE" == 1 ]]; then
  img2simg "$work/output/base-rootfs-arch.ext4" "$work/output/base-rootfs-arch.simg"
else
  img2simg "$work/output/rootfs-$DEVICE-arch.ext4" "$work/output/userdata-$DEVICE-arch.simg"
fi
rm -rf "$ROOTFS_OUT/pkgs"
mv -f "$work/output/"* "$ROOTFS_OUT/"
echo "=== Arch rootfs build complete: $ROOTFS_OUT ==="
