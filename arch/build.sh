#!/usr/bin/env bash
# Arch Linux ARM for the Xiaomi Redmi Pad SE 11" (xun), with KDE Plasma or headless.
#
#   arch/build.sh [options] [kernel] [rootfs] [boot]      default: all three
#
#   --desktop kde|headless   what to install (default: kde)
#   --panel huaxing|boe      display module of the tablet (default: huaxing)
#   --user NAME              login name (default: arch)
#   --ssh-key FILE           public key for that user; ssh takes no passwords
#
# Environment:
#   ARCH_PASSWORD  password of the user (default: headless)
#   TIMEZONE       e.g. Europe/Stockholm (default: UTC)
#   ROOTFS_SIZE    size of the image; it grows to the partition on first boot
#                  (default: 12G with KDE, 5G headless)
#   OUT_DIR        results (default: <repo>/out/xun-arch)
#   BUILD_WORKDIR  sources and build trees (default: /tmp/xun-arch-build)
#   CI_JOBS        parallel jobs (default: all cores)
#
# Runs as a normal user: the rootfs is built in a user namespace, with
# qemu-user (binfmt_misc) on hosts that are not arm64.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "${HERE}")"
# device.env sets a ROOTFS_SIZE for Debian; only the caller's counts here
IMAGE_SIZE="${ROOTFS_SIZE:-}"
# shellcheck source=/dev/null
source "${REPO_ROOT}/devices/xun/device.env"

ALARM_URL="http://os.archlinuxarm.org/os/ArchLinuxARM-aarch64-latest.tar.gz"
ALARM_KEY="68B3537F39A313B3E574D06777193F152BDBE6A6"
CMDLINE="console=tty0 consoleblank=0 fbcon=rotate:3 loglevel=4 panic=10 clk_ignore_unused pd_ignore_unused deferred_probe_timeout=120 bootconfig headless.root_part=${ROOTFS_PARTITION}"

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,/^set -euo/{/^set/d;s/^# \{0,1\}//p}' "${BASH_SOURCE[0]}"; }

DESKTOP="kde" PANEL="huaxing" USER_NAME="arch" SSH_KEY="" STEPS=()
while [[ $# -gt 0 ]]; do
  [[ "$1" != --?* || "$1" == --help || $# -gt 1 ]] || die "$1 needs a value (see --help)"
  case "$1" in
    --desktop) DESKTOP="${2-}"; shift ;;
    --panel) PANEL="${2-}"; shift ;;
    --user) USER_NAME="${2-}"; shift ;;
    --ssh-key) SSH_KEY="${2-}"; shift ;;
    kernel|rootfs|boot) STEPS+=("$1") ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument '$1' (see --help)" ;;
  esac
  shift
done
[[ "${DESKTOP}" =~ ^(kde|headless)$ ]] || die "--desktop must be kde or headless"
[[ "${PANEL}" =~ ^(huaxing|boe)$ ]] || die "--panel must be huaxing or boe"
[[ "${USER_NAME}" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "--user is not a valid login name"
if [[ -n "${SSH_KEY}" ]]; then
  [[ -f "${SSH_KEY}" ]] || die "no such file: ${SSH_KEY}"
  ! grep -q "PRIVATE KEY" "${SSH_KEY}" || die "${SSH_KEY} is a private key; pass the .pub file"
fi
[[ ${#STEPS[@]} -gt 0 ]] || STEPS=(kernel rootfs boot)

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/xun-arch}"
WORK="${BUILD_WORKDIR:-/tmp/xun-arch-build}"
JOBS="${CI_JOBS:-$(nproc)}"
KBUILD="${WORK}/kbuild"
ROOT="${WORK}/root"
if [[ "${DESKTOP}" == "kde" ]]; then IMAGE_SIZE="${IMAGE_SIZE:-12G}"; else IMAGE_SIZE="${IMAGE_SIZE:-5G}"; fi
mkdir -p "${OUT_DIR}" "${WORK}/pkg"

need() {
  local c
  for c in "$@"; do command -v "${c}" >/dev/null || die "'${c}' is not installed"; done
}

# fetch_commit REPO COMMIT DIR : a clean checkout of exactly that commit
fetch_commit() {
  local repo="$1" commit="$2" dir="$3"
  [[ -d "${dir}/.git" ]] || git init -q "${dir}"
  if ! git -C "${dir}" cat-file -e "${commit}^{commit}" 2>/dev/null; then
    git -C "${dir}" fetch -q --depth 1 "${repo}" "${commit}"
  fi
  git -C "${dir}" -c advice.detachedHead=false checkout -q -f "${commit}"
  git -C "${dir}" clean -qfd
}

# in_namespace SCRIPT [ARGS...] : bash as root of a user namespace
in_namespace() {
  unshare --user --map-auto --map-root-user --mount --pid --fork --kill-child bash -euo pipefail -c "$1" _ "${@:2}"
}

# in_rootfs COMMAND... : run in the Arch root; stdin is passed on
in_rootfs() {
  # shellcheck disable=SC2016
  in_namespace '
    root="$1" cache="$2"; shift 2
    mount --bind "$root" "$root"
    mount -t proc proc "$root/proc"
    mount --rbind /dev "$root/dev"
    mount -t tmpfs tmpfs "$root/tmp"
    mount -t tmpfs tmpfs "$root/run"
    mount --bind "$cache" "$root/var/cache/pacman/pkg"
    rm -f "$root/etc/resolv.conf"
    cat /etc/resolv.conf > "$root/etc/resolv.conf"
    exec chroot "$root" /usr/bin/env -i HOME=/root PATH=/usr/bin TERM=dumb LANG=C.UTF-8 "$@"
  ' "${ROOT}" "${WORK}/pkg" "$@"
}

build_kernel() {
  need git make bc bison flex python3
  local src="${WORK}/linux" patch fragment
  local make_args=(-s -C "${src}" "O=${KBUILD}" ARCH=arm64 LOCALVERSION= "-j${JOBS}")
  if [[ "$(uname -m)" != "aarch64" ]]; then
    need aarch64-linux-gnu-gcc
    make_args+=(CROSS_COMPILE=aarch64-linux-gnu-)
  fi

  echo "=== kernel: ${DEVICE_KERNEL_COMMIT} ==="
  fetch_commit "${DEVICE_KERNEL_REPO}" "${DEVICE_KERNEL_COMMIT}" "${src}"
  for patch in "${REPO_ROOT}"/devices/xun/patches/*.patch "${HERE}"/kernel/patches/*.patch; do
    echo "  ${patch##*/}"
    git -C "${src}" apply "${patch}"
  done

  mkdir -p "${KBUILD}"
  make "${make_args[@]}" "${MAINLINE_DEFCONFIG}"
  for fragment in "${REPO_ROOT}/kernel/headless.fragment" "${REPO_ROOT}/devices/xun/kernel.fragment" "${HERE}/kernel/tablet.fragment"; do
    python3 "${REPO_ROOT}/kernel/merge_fragment.py" "${KBUILD}/.config" "${fragment}" --output "${KBUILD}/.config"
  done
  make "${make_args[@]}" olddefconfig
  make "${make_args[@]}" Image modules qcom/sm6225-xiaomi-xun-tablet.dtb

  rm -rf "${WORK}/modules"
  make "${make_args[@]}" INSTALL_MOD_PATH="${WORK}/modules/usr" INSTALL_MOD_STRIP=1 modules_install
  rm -f "${WORK}"/modules/usr/lib/modules/*/build
  echo "  built $(cat "${KBUILD}/include/config/kernel.release")"
}

unpack_alarm() {
  need curl gpg gpgv bsdtar
  local tar="${WORK}/alarm.tar.gz" gnupg="${WORK}/gnupg" server
  if [[ ! -f "${tar}" ]]; then
    # the key first: no point in downloading 800 MB that cannot be checked
    if [[ ! -s "${WORK}/alarm.gpg" ]]; then
      mkdir -p -m 700 "${gnupg}"
      for server in keyserver.ubuntu.com pgp.surf.nl; do
        curl -fsL --retry 2 "https://${server}/pks/lookup?op=get&options=mr&search=0x${ALARM_KEY}" |
          gpg --homedir "${gnupg}" --batch --quiet --import && break
      done
      gpg --homedir "${gnupg}" --batch --export "${ALARM_KEY}" > "${WORK}/alarm.gpg"
      gpgconf --homedir "${gnupg}" --kill all
      [[ -s "${WORK}/alarm.gpg" ]] || die "could not get the signing key of Arch Linux ARM"
    fi
    curl -fsSL --retry 3 -o "${tar}.sig" "${ALARM_URL}.sig"
    curl -fL -# --retry 3 -C - -o "${tar}.part" "${ALARM_URL}"
    gpgv --keyring "${WORK}/alarm.gpg" "${tar}.sig" "${tar}.part" || { rm -f "${tar}.part"; die "bad signature on ${ALARM_URL}"; }
    mv "${tar}.part" "${tar}"
  fi
  # shellcheck disable=SC2016
  in_namespace 'rm -rf "$2"; mkdir "$2"; bsdtar -xpf "$1" -C "$2"' "${tar}" "${ROOT}"
}

packages() { sed 's/#.*//' "$@" | xargs; }

build_rootfs() {
  need unshare python3 mkfs.ext4 img2simg
  local kver lists=("${HERE}/packages/base.txt") overlays=("${HERE}/overlay") stage="${WORK}/stage"
  [[ -d "${WORK}/modules" ]] || die "no kernel modules in ${WORK}; build the kernel first"
  [[ "$(uname -m)" == "aarch64" || -r /proc/sys/fs/binfmt_misc/qemu-aarch64 || -r /proc/sys/fs/binfmt_misc/qemu-aarch64-static ]] ||
    die "this host needs qemu-user with binfmt_misc to run arm64 programs"
  kver="$(cat "${KBUILD}/include/config/kernel.release")"
  if [[ "${DESKTOP}" == "kde" ]]; then
    lists+=("${HERE}/packages/kde.txt")
    overlays+=("${HERE}/overlay-kde")
  fi
  echo "=== rootfs: ${DESKTOP}, kernel ${kver} ==="
  unpack_alarm
  fetch_commit "${AUDIOREACH_TPLG_REPO}" "${AUDIOREACH_TPLG_COMMIT}" "${WORK}/audioreach-topology"

  # Everything the chroot needs, in one directory
  rm -rf "${stage}"
  mkdir -p "${stage}/overlay/etc/headless-phone" "${stage}/overlay/usr/local/sbin" "${stage}/overlay/etc/systemd/system"
  local overlay
  for overlay in "${overlays[@]}"; do cp -a "${overlay}/." "${stage}/overlay/"; done
  # Stock firmware is read from the tablet at boot, the same way as on Debian
  cp "${REPO_ROOT}/rootfs/overlay/usr/local/sbin/mount-vendor" "${stage}/overlay/usr/local/sbin/"
  cp "${REPO_ROOT}/rootfs/overlay/etc/systemd/system/mount-vendor.service" "${stage}/overlay/etc/systemd/system/"
  printf 'BOOT_DEVICE=%s\n' "${BOOT_DEVICE}" > "${stage}/overlay/etc/headless-phone/bootctrl.conf"
  # venus_core does not start on this kernel (-22)
  local modules="${VENDOR_MODULES// venus_core/}" module
  printf 'WIFI_MODULE=%s\nVENDOR_MODULES=%s\nQCOM_FIRMWARE_SUBDIR=%s\n' \
    "${WIFI_MODULE}" "${modules}" "${QCOM_FIRMWARE_SUBDIR}" > "${stage}/overlay/etc/headless-phone/vendor.conf"
  {
    echo "# loaded by mount-vendor.service, once their firmware is there"
    for module in ${modules} venus_core; do echo "blacklist ${module}"; done
  } > "${stage}/overlay/etc/modprobe.d/90-headless-vendor-fw.conf"
  cp -a "${HERE}/packages/qcom-userspace" "${WORK}/audioreach-topology" "${stage}/"
  # the sound card topology source lives with the device; setup-rootfs.sh sees it as sound/
  install -Dm644 "${REPO_ROOT}/devices/xun/sound/SM6225-Xun.m4" "${stage}/sound/SM6225-Xun.m4"
  cp "${HERE}/setup-rootfs.sh" "${stage}/"
  [[ -z "${SSH_KEY}" ]] || cp "${SSH_KEY}" "${stage}/authorized_keys"

  # shellcheck disable=SC2016
  in_namespace '
    root="$1"; rm -rf "$root/build"; mkdir "$root/build"
    cp -r --no-preserve=ownership "$2/." "$root/build/"
    cp -r --no-preserve=ownership "$3/usr/." "$root/usr/"
  ' "${ROOT}" "${stage}" "${WORK}/modules"
  printf '%s:%s\n' "${USER_NAME}" "${ARCH_PASSWORD:-headless}" |
    in_rootfs /bin/bash /build/setup-rootfs.sh "${DESKTOP}" "${USER_NAME}" "${kver}" "${TIMEZONE:-UTC}" "$(packages "${lists[@]}")"

  local raw="${WORK}/userdata.ext4"
  echo "--- image (${IMAGE_SIZE}) ---"
  rm -f "${raw}"
  # shellcheck disable=SC2016
  in_namespace '
    rm -rf "$1/build"
    ln -sf /run/systemd/resolve/stub-resolv.conf "$1/etc/resolv.conf"
    truncate -s "$3" "$2"
    mkfs.ext4 -q -F -L "$4" -d "$1" "$2"
    # hand it to the user outside of the namespace
    chown 0:0 "$2"
  ' "${ROOT}" "${raw}" "${IMAGE_SIZE}" "${ROOTFS_LABEL}"
  img2simg "${raw}" "${OUT_DIR}/userdata-${DESKTOP}.simg"
  rm -f "${raw}"
}

build_boot() {
  need cpio gzip fdtput python3 aarch64-linux-gnu-gcc
  local kver ram="${WORK}/ramdisk" boot="${OUT_DIR}/boot.img" app lib
  local mkbootimg="${MKBOOTIMG:-$(command -v mkbootimg || true)}"
  [[ -n "${mkbootimg}" ]] || die "mkbootimg not found (install it or set MKBOOTIMG)"
  [[ -f "${KBUILD}/arch/arm64/boot/Image" ]] || die "no kernel in ${KBUILD}; build it first"
  kver="$(cat "${KBUILD}/include/config/kernel.release")"
  echo "=== boot image: ${kver}, ${PANEL} panel ==="

  # Same init as the Debian image; busybox and e2fsck come from Arch Linux ARM
  rm -rf "${ram}"
  mkdir -p "${ram}"/{bin,sbin,etc,proc,sys,dev,run,mnt/root,usr/lib}
  ln -s usr/lib "${ram}/lib"
  for lib in $(in_rootfs /usr/bin/ldd /usr/bin/e2fsck </dev/null | grep -o '/[^ ]*'); do
    cp -L "${ROOT}/usr/lib/${lib##*/}" "${ram}/usr/lib/"
  done
  install -m 755 "${ROOT}/usr/bin/e2fsck" "${ram}/sbin/e2fsck"
  cp "${BUSYBOX_ARM64:-${ROOT}/usr/bin/busybox}" "${ram}/bin/busybox"
  file -L "${ram}/bin/busybox" | grep -q "aarch64.*static" || die "busybox must be a static arm64 program"
  for app in sh mount umount mkdir rmdir ls cat echo printf test '[' grep sed awk tr cut wc head tail od dd sleep modprobe \
    switch_root dmesg uname basename dirname ln rm cp mv chmod mknod readlink stty setsid sync true false reboot poweroff; do
    ln -s /bin/busybox "${ram}/bin/${app}"
  done
  install -m 755 "${REPO_ROOT}/initramfs/init" "${ram}/init"
  echo "${kver}" > "${ram}/etc/headless-kver"
  (cd "${ram}" && find . -mindepth 1 -printf '%P\0' | LC_ALL=C sort -z | cpio --null -o -H newc -R 0:0 --quiet) |
    gzip -9n > "${WORK}/ramdisk.gz"

  cp "${KBUILD}/arch/arm64/boot/dts/qcom/sm6225-xiaomi-xun-tablet.dtb" "${WORK}/xun.dtb"
  if [[ "${PANEL}" == "boe" ]]; then
    local dsi touch
    dsi="$(fdtget "${WORK}/xun.dtb" /__symbols__ panel)"
    touch="$(fdtget "${WORK}/xun.dtb" /__symbols__ touchscreen)"
    fdtput -t s "${WORK}/xun.dtb" "${dsi}" compatible xiaomi,xun-panel-boe
    fdtput -t s "${WORK}/xun.dtb" "${touch}" firmware-name focaltech_ts_fw_boe_ft8203.bin
  fi
  "${REPO_ROOT}/${BOOT_SHIM}/build.sh" "${WORK}/xun.dtb" "${KBUILD}/arch/arm64/boot/Image" \
    "${WORK}/ramdisk.gz" "${CMDLINE}" "${WORK}/shim.bin"
  : | cpio -o -H newc --quiet | gzip -9n > "${WORK}/empty.gz"
  local pack=("${mkbootimg}")
  [[ "${mkbootimg}" != *.py ]] || pack=(python3 "${mkbootimg}")
  "${pack[@]}" --header_version "${BOOT_HEADER_VERSION}" --os_version "${OS_VERSION}" --os_patch_level "${OS_PATCH_LEVEL}" \
    --kernel "${WORK}/shim.bin" --ramdisk "${WORK}/empty.gz" --cmdline '' -o "${boot}"
  python3 "${REPO_ROOT}/tools/avb_footer.py" add-hash-footer --image "${boot}" \
    --partition-name boot --partition-size "${BOOT_PARTITION_SIZE}"
}

for step in "${STEPS[@]}"; do "build_${step}"; done
echo "=== done: ${OUT_DIR} ==="
ls -lh "${OUT_DIR}"
