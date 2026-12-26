#!/usr/bin/env bash
# Assemble Arch Linux ARM userspace around the existing boot build's modules.
set -euo pipefail
umask 022
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
# shellcheck source=../build.sh
source "$REPO_ROOT/rootfs/build.sh"

die() { echo "ERROR: $*" >&2; exit 1; }
usage() {
  cat <<'EOF'
Usage: rootfs/arch/build.sh <device>
Requires OUT_DIR/boot/modules-*.tar.zst and a native arm64 host or qemu-aarch64
binfmt_misc. OUT_DIR defaults to out/<device>. Outputs go to OUT_DIR/rootfs-arch.
BOOTSTRAP_MODE=auto|root|unshare  ROOTFS_SIZE=3584M  INSTALL_DOCKER=1  INSTALL_BTOP=1
BUILD_{TPU,LM,VPU,GXP,CAMERA,GPU,SENSORS,GNSS}_RUNTIME=0|1 (default: by SoC, as on Debian)
DEFAULT_USER=admin  DEFAULT_PASS=headless  BUILD_WORKDIR=/tmp  CI_JOBS=nproc
ALARM_URL may point to a mirror or local file:// archive with adjacent .sig.
EOF
}

case "${1:-}" in -h|--help) usage; exit 0 ;; esac
[[ $# == 1 ]] || { usage >&2; exit 1; }
DEVICE="$1"
DISTRO=arch
arch_size="${ROOTFS_SIZE:-3584M}"
load_device_profile
ROOTFS_SIZE="$arch_size"
DEVICE_DIR="$REPO_ROOT/devices/$DEVICE"
OUT_DIR="${OUT_DIR:-$REPO_ROOT/out/$DEVICE}"
ROOTFS_OUT="$OUT_DIR/rootfs-arch"
DEFAULT_USER="${DEFAULT_USER:-admin}"
DEFAULT_PASS="${DEFAULT_PASS:-headless}"
INSTALL_DOCKER="${INSTALL_DOCKER:-1}"
INSTALL_BTOP="${INSTALL_BTOP:-1}"
CI_JOBS="${CI_JOBS:-$(nproc)}"
BOOTSTRAP_MODE="${BOOTSTRAP_MODE:-auto}"
[[ "$DEFAULT_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "$DEFAULT_USER" != root ]] || die "invalid DEFAULT_USER"
[[ "$DEFAULT_PASS" != *$'\n'* && "$DEFAULT_PASS" != *$'\r'* ]] || die "invalid DEFAULT_PASS"
[[ "$INSTALL_DOCKER" =~ ^[01]$ ]] || die "INSTALL_DOCKER must be 0 or 1"
[[ "$INSTALL_BTOP" =~ ^[01]$ ]] || die "INSTALL_BTOP must be 0 or 1"
[[ "$ROOTFS_SIZE" =~ ^[1-9][0-9]*[KMGTP]?$ ]] || die "invalid ROOTFS_SIZE"
[[ "$CI_JOBS" =~ ^[1-9][0-9]*$ ]] || die "invalid CI_JOBS"
# Pixel workers and shims from tools/<name>/build.sh, with the same defaults as Debian.
accel=0 lga=0
case "${DEVICE_SOC:-}" in
  gs101) accel=1 ;;
  lga) accel=1 lga=1 ;;
esac
runtimes=()
for spec in "tpu:$accel" "lm:$lga" "vpu:$lga" "gxp:$lga" "camera:$accel" "gpu:$accel" "sensors:$accel" "gnss:$accel"; do
  name="${spec%:*}"
  var="BUILD_${name^^}_RUNTIME"
  enabled="${!var:-${spec#*:}}"
  [[ "$enabled" =~ ^[01]$ ]] || die "$var must be 0 or 1"
  if [[ "$enabled" == 1 ]]; then runtimes+=("$name"); fi
done
if [[ "$BOOTSTRAP_MODE" == auto ]]; then
  if (( EUID == 0 )); then BOOTSTRAP_MODE=root; else BOOTSTRAP_MODE=unshare; fi
fi
case "$BOOTSTRAP_MODE" in
  root) (( EUID == 0 )) || die "BOOTSTRAP_MODE=root requires root"; ns=() ;;
  unshare) ns=(unshare --user --map-auto --map-root-user --mount --pid --fork --kill-child) ;;
  *) die "unsupported BOOTSTRAP_MODE (use auto, unshare, or root)" ;;
esac
shopt -s nullglob
archives=("$OUT_DIR"/boot/modules-*.tar.zst)
(( ${#archives[@]} == 1 )) || die "expected exactly one modules archive under $OUT_DIR/boot"
MODULES_TAR="${archives[0]}"
KVER="${MODULES_TAR##*/modules-}"
KVER="${KVER%.tar.zst}"
[[ "$KVER" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.+-]*$ ]] || die "invalid kernel release"
for tool in unshare gpg gpgv curl zstd tar python3 mkfs.ext4 img2simg chroot; do
  command -v "$tool" >/dev/null || die "missing host tool: $tool"
done
if (( ${#runtimes[@]} )) && [[ -z "${CC:-}" ]]; then
  cc=aarch64-linux-gnu-gcc
  if [[ "$(uname -m)" == aarch64 ]]; then cc=gcc; fi
  command -v "$cc" >/dev/null || die "missing host tool: $cc (needed for the ${runtimes[*]} runtimes)"
fi
if [[ "$(uname -m)" != aarch64 ]]; then
  grep -qs '^enabled' /proc/sys/fs/binfmt_misc/qemu-aarch64* ||
    die "install qemu-user with aarch64 binfmt_misc support"
fi
"${ns[@]}" unshare --mount --pid --fork true || die "cannot create build namespace (check subuid/subgid and mount permissions)"

mkdir -p "${BUILD_WORKDIR:-/tmp}" "$ROOTFS_OUT"
work="$(mktemp -d "${BUILD_WORKDIR:-/tmp}/headless-arch-XXXXXX")"
trap 'rm -rf -- "$work"' EXIT
stage="$work/stage"
overlay="$stage/overlay"
CONF_STAGE="$overlay/etc/headless-phone"
mkdir -p "$CONF_STAGE" "$stage/packages" "$work/output"
export PYTHONDONTWRITEBYTECODE=1
bundle_args=(--distro arch --device "$DEVICE" --conf-stage "$CONF_STAGE"
  --git-sha "${GITHUB_SHA:-}" --version "${HEADLESS_VERSION:-}"
  --output-tar "$work/output/headless-phone-system-$DEVICE-arch.tar.zst"
  --output-manifest "$overlay/var/lib/headless-phone/installed-system-manifest.json")
for tree in "$REPO_ROOT/rootfs/overlay" "$HERE/overlay" "$DEVICE_DIR/overlay" "$DEVICE_DIR/arch/overlay"; do
  [[ -d "$tree" ]] || continue
  if [[ "$tree" != "$REPO_ROOT/rootfs/overlay" ]]; then bundle_args+=(--extra-overlay-dir "$tree"); fi
  tar -C "$tree" --exclude='__pycache__' --exclude='*.pyc' --exclude='./etc/headless-phone/apt' \
      --exclude='./etc/systemd/system/apt-repo-sync.service' --exclude='./usr/local/sbin/apt-repo-sync' -cf - . |
    tar --keep-directory-symlink --no-same-owner -C "$overlay" -xf -
done
declare -A seen_device_services=()
device_services=()
for svc_tree in "$DEVICE_DIR/overlay" "$DEVICE_DIR/arch/overlay"; do
  while IFS= read -r svc; do
    [[ -n "$svc" && -z "${seen_device_services[$svc]+x}" ]] || continue
    seen_device_services[$svc]=1
    device_services+=("$svc")
    bundle_args+=(--enable-service "$svc")
  done < <(overlay_services "$svc_tree")
done
stage_device_config
if [[ -f "$CONF_STAGE/90-headless-vendor-fw.conf" ]]; then
  install -Dm644 "$CONF_STAGE/90-headless-vendor-fw.conf" "$overlay/etc/modprobe.d/90-headless-vendor-fw.conf"
fi
# The image and the OTA bundle get the same files from the same build.
for name in "${runtimes[@]}"; do
  runtime="$work/runtimes/$name"
  mkdir -p "$runtime"
  bash "$REPO_ROOT/tools/$name/build.sh" "$runtime"
  mkdir -p "$overlay/usr/local/lib/headless-$name"
  cp -R "$runtime/." "$overlay/usr/local/lib/headless-$name/"
  bundle_args+=("--$name-stage" "$runtime")
done
python3 "$REPO_ROOT/rootfs/build_system_bundle.py" "${bundle_args[@]}"
rm -f "$CONF_STAGE/90-headless-vendor-fw.conf"
ln -s /usr/local/sbin/cloud-init-lite "$overlay/usr/local/bin/cloud-init"
install -m755 "$HERE/setup-rootfs.sh" "$stage/"
cp "$HERE/packages/base.txt" "$stage/packages.txt"
for list in packages services; do
  if [[ -f "$DEVICE_DIR/arch/$list.txt" ]]; then
    cat "$DEVICE_DIR/arch/$list.txt" >> "$stage/$list.txt"
  fi
done
if (( ${#device_services[@]} )); then
  printf '%s\n' "${device_services[@]}" >> "$stage/services.txt"
fi
for recipe in "$DEVICE_DIR"/arch/packages/*/PKGBUILD; do
  cp -R "${recipe%/*}" "$stage/packages/"
done
if [[ "$INSTALL_BTOP" == 1 ]]; then
  # One source for both distros. The checksums are of the LF files, but Git may
  # check them out as CRLF on Windows.
  mkdir "$stage/packages/btop"
  for file in "$HERE/packages/btop/PKGBUILD" "$REPO_ROOT/packages/btop/src/btop_pixel.hpp" \
      "$REPO_ROOT/packages/btop/patches/0001-pixel-gs101-telemetry.patch"; do
    sed 's/\r$//' "$file" > "$stage/packages/btop/${file##*/}"
  done
fi
tplg=""
if [[ -n "${AUDIOREACH_TPLG_BUILD:-}" ]]; then
  tplg="${AUDIOREACH_TPLG_BUILD%%=*}"
  [[ "$tplg" != /* && "$tplg" != *..* && "$AUDIOREACH_TPLG_COMMIT" =~ ^[a-f0-9]{40}$ ]] ||
    die "invalid AudioReach path or commit"
  git -C "$stage" init -q audioreach-topology
  git -C "$stage/audioreach-topology" fetch -q --depth=1 "$AUDIOREACH_TPLG_REPO" "$AUDIOREACH_TPLG_COMMIT"
  git -C "$stage/audioreach-topology" checkout -q --detach "$AUDIOREACH_TPLG_COMMIT"
  install -m644 "$REPO_ROOT/${AUDIOREACH_TPLG_BUILD#*=}" "$stage/topology.m4"
  sed -i 's/\r$//' "$stage/topology.m4"
fi

# Never trust a downloaded or cached archive until its detached signature verifies.
key="$HERE/keys/alarm-builder.asc"
mkdir -m700 "$work/gpg"
key_colons="$(gpg --homedir "$work/gpg" --batch --with-colons --show-keys "$key")"
pub_count="$(printf '%s\n' "$key_colons" | awk -F: '/^pub:/{n++} END{print n+0}')"
[[ "$pub_count" == 1 ]] || die "expected exactly 1 primary key in ALARM signing keyring (got $pub_count)"
fingerprint="$(printf '%s\n' "$key_colons" |
  awk -F: '/^pub:/{primary=1} /^fpr:/ && primary {print $10; primary=0}')"
[[ "$fingerprint" == 68B3537F39A313B3E574D06777193F152BDBE6A6 ]] || die "unexpected ALARM signing key"
gpg --batch --dearmor < "$key" > "$work/alarm.gpg"
ALARM_URL="${ALARM_URL:-https://mirrors.dotsrc.org/archlinuxarm/os/ArchLinuxARM-aarch64-latest.tar.gz}"
curl -fsSL --retry 3 -o "$work/alarm.tar.gz.sig" "$ALARM_URL.sig"
curl -fsSL --retry 3 -o "$work/alarm.tar.gz" "$ALARM_URL"
gpgv --keyring "$(realpath "$work/alarm.gpg")" "$work/alarm.tar.gz.sig" "$work/alarm.tar.gz"

# Extract, configure, pack and clean up under the same uid mapping. Keep host
# mounts in a shorter-lived private namespace so mkfs never sees /proc or /dev.
build_image() {
  local root="$work/root"
  mkdir "$root"
  trap 'rm -rf -- "$work/root"' EXIT
  tar --warning=no-unknown-keyword --numeric-owner --exclude='dev/*' --exclude='./dev/*' -xzpf "$work/alarm.tar.gz" -C "$root"
  tar --keep-directory-symlink --no-same-owner --zstd -xf "$MODULES_TAR" -C "$root"
  test -f "$root/usr/lib/modules/$KVER/modules.dep"
  mkdir -p "$root"/{dev,proc,run,tmp,build}
  cp -R "$stage/." "$root/build/"
  # PKGBUILD and list files can be checked out as CRLF by Git on Windows.
  sed -i 's/\r$//' "$root/build/"*.txt
  for recipe in "$root/build/packages/"*/PKGBUILD; do
    if [[ -f "$recipe" ]]; then sed -i 's/\r$//' "$recipe"; fi
  done
  # Canonicalize modes on mounted Windows checkouts before copying the overlay.
  find "$root/build/overlay" -type d -exec chmod 0755 {} +
  find "$root/build/overlay" -type f -exec chmod 0644 {} +
  rm -f "$root/etc/resolv.conf"
  cp -L /etc/resolv.conf "$root/etc/resolv.conf"
  unshare --mount --pid --fork --kill-child bash -euo pipefail -c '
    root="$1"; shift
    mount -t proc proc "$root/proc"
    # Isolate package hooks (particularly systemd-tmpfiles) from host devices.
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
      TERM=dumb LANG=C.UTF-8 /bin/bash /build/setup-rootfs.sh "$@"
  ' _ "$root" "$DEFAULT_USER" "$KVER" "$INSTALL_DOCKER" "$CI_JOBS" "$tplg" \
      "${ARCH_ENABLE_SERVICES:-}" "${DISABLE_SERVICES:-}" "$ROOTFS_LABEL"
  cp "$root/build/pacman-manifest.tsv" "$work/output/pacman-manifest-$DEVICE-arch.tsv"
  if [[ -d "$root/build/sources" ]]; then
    mv "$root/build/sources" "$work/sources"
  fi
  rm -rf "$root/build"
  test -s "$root/var/lib/headless-phone/installed-system-manifest.json"
  test ! -s "$root/etc/machine-id"
  test "$(stat -c '%u:%g' "$root/home/$DEFAULT_USER")" = 1000:1000
  local raw="$work/output/rootfs-$DEVICE-arch.ext4"
  truncate -s "$ROOTFS_SIZE" "$raw"
  mkfs.ext4 -q -F -L "$ROOTFS_LABEL" -d "$root" "$raw"
}
export -f build_image
export work stage MODULES_TAR KVER DEFAULT_USER INSTALL_DOCKER CI_JOBS tplg ARCH_ENABLE_SERVICES DISABLE_SERVICES
export ROOTFS_LABEL ROOTFS_SIZE DEVICE
# Pass the password only on stdin, never in the command line or chroot environment.
export -n DEFAULT_PASS
printf '%s\n' "$DEFAULT_PASS" | "${ns[@]}" bash -euo pipefail -c build_image
python3 "$HERE/collect_arch_sources.py" --device "$DEVICE" --output-dir "$work/output" \
  --manifest "$work/output/pacman-manifest-$DEVICE-arch.tsv" --sources-dir "$work/sources"
img2simg "$work/output/rootfs-$DEVICE-arch.ext4" "$work/output/userdata-$DEVICE-arch.simg"
mv -f "$work/output/"* "$ROOTFS_OUT/"
echo "=== Arch rootfs build complete: $ROOTFS_OUT ==="
