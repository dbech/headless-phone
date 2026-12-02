#!/usr/bin/env bash
# Package a matched Android Boot Image Header v4 set (boot.img, vendor_boot.img,
# optional init_boot.img, dtbo.img, and modules.tar.zst) from kernel/build.sh output.
#
# Layout (Header v4):
#   - Generic ramdisk (boot.img on Pixel 6; init_boot.img on Pixel 7+):
#       /dev/console CPIO node + BusyBox static arm64 + initramfs/init
#   - Vendor ramdisk (vendor_boot.img):
#       Dependency-closed signed first-stage .ko modules + modules.builtin* + depmod + modules.boot
#       + concatenated DTBs + kernel cmdline + vendor bootconfig
#
# Usage:
#   initramfs/build.sh <device>

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEVICE="${1:-raven}"
DEVICE_ENV="${REPO_ROOT}/devices/${DEVICE}/device.env"
VERSIONS_ENV="${REPO_ROOT}/kernel/VERSIONS.env"

if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

# shellcheck source=/dev/null
source "${VERSIONS_ENV}"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/${DEVICE}}"
KERNEL_DIR="${OUT_DIR}/kernel"
BOOT_OUT="${OUT_DIR}/boot"
STAGE_DIR="${OUT_DIR}/.stage-initramfs"
BUSYBOX_ARM64="${BUSYBOX_ARM64:-/opt/headless-phone/arm64/busybox}"
SHELL_MODE="${SHELL_MODE:-0}"
OS_VERSION="${OS_VERSION:-17.0.0}"
OS_PATCH_LEVEL="${OS_PATCH_LEVEL:-2026-11}"

MKBOOTIMG="${MKBOOTIMG:-${KERNEL_DIR}/mkbootimg/mkbootimg.py}"
UNPACK_BOOTIMG="${UNPACK_BOOTIMG:-${KERNEL_DIR}/mkbootimg/unpack_bootimg.py}"

if [[ ! -f "${MKBOOTIMG}" ]]; then
  echo "ERROR: mkbootimg.py not found at ${MKBOOTIMG}" >&2
  exit 1
fi
if [[ ! -x "${BUSYBOX_ARM64}" ]]; then
  echo "ERROR: static arm64 busybox not found at ${BUSYBOX_ARM64}" >&2
  exit 1
fi
if [[ ! -f "${KERNEL_DIR}/${KERNEL_IMAGE}" ]]; then
  echo "ERROR: kernel image missing: ${KERNEL_DIR}/${KERNEL_IMAGE}" >&2
  exit 1
fi

rm -rf "${STAGE_DIR}" "${BOOT_OUT}"
mkdir -p "${STAGE_DIR}/generic" "${STAGE_DIR}/vendor" "${STAGE_DIR}/all-modules" "${BOOT_OUT}"

# Detect exact kernel release string (vermagic) from a built .ko module (avoid find|head SIGPIPE under pipefail).
SAMPLE_KO="$(find "${KERNEL_DIR}" -maxdepth 1 -name '*.ko' -print -quit)"
if [[ -z "${SAMPLE_KO}" ]]; then
  echo "ERROR: no .ko modules found in ${KERNEL_DIR}" >&2
  exit 1
fi
KVER="$(modinfo -F vermagic "${SAMPLE_KO}" | awk '{print $1}')"
if [[ -z "${KVER}" ]]; then
  echo "ERROR: failed to read kernel vermagic from ${SAMPLE_KO}" >&2
  exit 1
fi
echo "=== Packaging matched boot set for ${DEVICE} (kver=${KVER}, shell=${SHELL_MODE}) ==="

# ---------------------------------------------------------------------------
# 1. Generic ramdisk: /dev/console node + static arm64 BusyBox + /init
# ---------------------------------------------------------------------------
GEN="${STAGE_DIR}/generic"
mkdir -p "${GEN}/bin" "${GEN}/sbin" "${GEN}/proc" "${GEN}/sys" "${GEN}/dev" "${GEN}/run" "${GEN}/mnt/root"
chmod 0755 "${GEN}" "${GEN}/bin" "${GEN}/sbin" "${GEN}/proc" "${GEN}/sys" "${GEN}/dev" "${GEN}/run" "${GEN}/mnt" "${GEN}/mnt/root"
cp "${BUSYBOX_ARM64}" "${GEN}/bin/busybox"
chmod 0755 "${GEN}/bin/busybox"

APPLETS=(
  sh ash mount umount mkdir rmdir ls cat echo grep egrep awk sed sleep
  modprobe insmod rmmod lsmod depmod switch_root dmesg uname basename dirname
  head tail ln rm cp mv chmod chown mknod ps kill reboot poweroff sync
  find wc cut tr ip ifconfig udhcpc vi less clear env id pwd readlink stat
  touch true false test "[" "[[" xargs sort uniq tee setsid cttyhack getty
  stty dd hexdump od printf
)
for app in "${APPLETS[@]}"; do
  ln -sf /bin/busybox "${GEN}/bin/${app}"
done
for sapp in modprobe insmod rmmod lsmod depmod switch_root mount umount reboot poweroff ip ifconfig udhcpc getty; do
  ln -sf /bin/busybox "${GEN}/sbin/${sapp}"
done

cp "${REPO_ROOT}/initramfs/init" "${GEN}/init"
chmod 0755 "${GEN}/init"

# Build a single clean newc CPIO archive and splice /dev/console (c 5 1) before TRAILER!!!
# (no intermediate TRAILER!!! and normalized 0755 directory permissions).
(
  cd "${GEN}"
  find . -mindepth 1 -printf '%P\0' | LC_ALL=C sort -z | cpio --null -o -H newc --owner 0:0 --quiet
) > "${STAGE_DIR}/generic_files.cpio"

python3 - "${STAGE_DIR}/generic_files.cpio" "${STAGE_DIR}/generic.cpio" <<'PY'
import sys, pathlib

def newc_entry(name: str, mode: int, rdev_major: int = 0, rdev_minor: int = 0, ino: int = 1) -> bytes:
    name_b = name.encode("ascii") + b"\x00"
    hdr = (
        f"070701"
        f"{ino:08x}{mode:08x}{0:08x}{0:08x}{1:08x}{0:08x}{0:08x}"
        f"{0:08x}{0:08x}{rdev_major:08x}{rdev_minor:08x}{len(name_b):08x}{0:08x}"
    ).encode("ascii")
    raw = hdr + name_b
    pad = (4 - (len(raw) % 4)) % 4
    return raw + (b"\x00" * pad)

src = pathlib.Path(sys.argv[1]).read_bytes()
# Locate TRAILER!!! header in newc stream and splice dev/console right before it.
pos = 0
trailer_pos = None
while pos + 110 <= len(src) and src[pos:pos+6] == b"070701":
    filesize = int(src[pos+54:pos+62], 16)
    namesize = int(src[pos+94:pos+102], 16)
    name = src[pos+110:pos+110+namesize-1].decode("ascii", errors="replace")
    if name == "TRAILER!!!":
        trailer_pos = pos
        break
    nhdr = (110 + namesize + 3) & ~3
    nfile = (filesize + 3) & ~3
    pos = pos + nhdr + nfile

if trailer_pos is None:
    raise SystemExit("ERROR: TRAILER!!! not found in generic_files.cpio")

dev_console = newc_entry("dev/console", 0o020600, 5, 1, ino=999999)
pathlib.Path(sys.argv[2]).write_bytes(src[:trailer_pos] + dev_console + src[trailer_pos:])
PY

lz4 -l -12 --favor-decSpeed -c "${STAGE_DIR}/generic.cpio" > "${STAGE_DIR}/generic_ramdisk.cpio.lz4"

# ---------------------------------------------------------------------------
# 2. Full module tree + depmod dependency resolution
# ---------------------------------------------------------------------------
ALL_MOD_ROOT="${STAGE_DIR}/all-modules"
ALL_MOD_DIR="${ALL_MOD_ROOT}/lib/modules/${KVER}"
mkdir -p "${ALL_MOD_DIR}"
cp -a "${KERNEL_DIR}"/*.ko "${ALL_MOD_DIR}/"
for bfile in modules.builtin modules.builtin.modinfo; do
  if [[ -f "${KERNEL_DIR}/${bfile}" ]]; then
    cp -a "${KERNEL_DIR}/${bfile}" "${ALL_MOD_DIR}/"
  fi
done
for meta in modules.load vendor_dlkm.modules.load vendor_dlkm.modules.blocklist init.insmod.*.cfg; do
  for f in "${KERNEL_DIR}"/${meta}; do
    if [[ -f "${f}" ]]; then
      cp -a "${f}" "${ALL_MOD_DIR}/"
    fi
  done
done

DEPMOD_ARGS=(-b "${ALL_MOD_ROOT}" -a)
if [[ -f "${KERNEL_DIR}/System.map" ]]; then
  DEPMOD_ARGS+=(-e -F "${KERNEL_DIR}/System.map")
fi
DEPMOD_ERR="$(depmod "${DEPMOD_ARGS[@]}" "${KVER}" 2>&1 || true)"
if [[ -n "${DEPMOD_ERR}" ]]; then
  echo "${DEPMOD_ERR}"
fi

# ---------------------------------------------------------------------------
# 3. Vendor ramdisk: dependency-closed boot modules + modules.builtin* + depmod
# ---------------------------------------------------------------------------
VEN="${STAGE_DIR}/vendor"
VEN_MOD_DIR="${VEN}/lib/modules/${KVER}"
mkdir -p "${VEN_MOD_DIR}"

BOOT_MOD_LIST="${REPO_ROOT}/devices/${DEVICE}/modules.boot"
if [[ ! -f "${BOOT_MOD_LIST}" ]]; then
  BOOT_MOD_LIST="${KERNEL_DIR}/modules.load"
fi
if [[ ! -f "${BOOT_MOD_LIST}" ]]; then
  echo "ERROR: neither devices/${DEVICE}/modules.boot nor kernel/modules.load found" >&2
  exit 1
fi

# Resolve transitive module dependency closure strictly; fail on any missing required entry.
python3 - "${BOOT_MOD_LIST}" "${ALL_MOD_DIR}" "${VEN_MOD_DIR}" "${VEN}/lib/modules/modules.boot" <<'PY'
import pathlib, shutil, sys

boot_list_path = pathlib.Path(sys.argv[1])
all_mod_dir = pathlib.Path(sys.argv[2])
ven_mod_dir = pathlib.Path(sys.argv[3])
out_boot_list = pathlib.Path(sys.argv[4])

dep_file = all_mod_dir / "modules.dep"
deps_map: dict[str, list[str]] = {}
for line in dep_file.read_text(encoding="utf-8").splitlines():
    if ":" not in line:
        continue
    lhs, rhs = line.split(":", 1)
    lhs_base = pathlib.Path(lhs.strip()).name
    rhs_bases = [pathlib.Path(x).name for x in rhs.strip().split() if x.strip()]
    deps_map[lhs_base] = rhs_bases

requested: list[str] = []
for raw in boot_list_path.read_text(encoding="utf-8").splitlines():
    s = raw.strip()
    if not s or s.startswith("#"):
        continue
    requested.append(pathlib.Path(s).name)

missing_req = [m for m in requested if not (all_mod_dir / m).is_file()]
if missing_req:
    print(f"ERROR: required boot modules missing from dist: {missing_req}", file=sys.stderr)
    sys.exit(1)

# Optional USB-C networking/console extras included with full dependency closure if built.
optional_extras = ["r8152.ko", "r8153_ecm.ko", "cdc_ncm.ko", "cdc_ether.ko", "cdc-acm.ko"]
seed = list(requested) + [m for m in optional_extras if (all_mod_dir / m).is_file()]

closure: list[str] = []
seen: set[str] = set()

def visit(mod: str) -> None:
    if mod in seen:
        return
    seen.add(mod)
    for dep in deps_map.get(mod, []):
        visit(dep)
    closure.append(mod)

for m in seed:
    visit(m)

missing_dep = [m for m in closure if not (all_mod_dir / m).is_file()]
if missing_dep:
    print(f"ERROR: dependency modules missing from dist: {missing_dep}", file=sys.stderr)
    sys.exit(1)

for m in closure:
    shutil.copy2(all_mod_dir / m, ven_mod_dir / m)

out_boot_list.write_text("\n".join(requested) + "\n", encoding="utf-8", newline="\n")
print(f"  vendor ramdisk modules : requested={len(requested)}, closure_total={len(closure)}")
PY

for bfile in modules.builtin modules.builtin.modinfo; do
  if [[ -f "${ALL_MOD_DIR}/${bfile}" ]]; then
    cp -a "${ALL_MOD_DIR}/${bfile}" "${VEN_MOD_DIR}/"
  fi
done

VEN_DEPMOD_ARGS=(-b "${VEN}" -a)
if [[ -f "${KERNEL_DIR}/System.map" ]]; then
  VEN_DEPMOD_ARGS+=(-e -F "${KERNEL_DIR}/System.map")
fi
VEN_DEPMOD_ERR="$(depmod "${VEN_DEPMOD_ARGS[@]}" "${KVER}" 2>&1 || true)"
if echo "${VEN_DEPMOD_ERR}" | grep -qi "needs unknown symbol"; then
  echo "ERROR: unresolved module symbols in vendor ramdisk:" >&2
  echo "${VEN_DEPMOD_ERR}" >&2
  exit 1
fi

chmod 0755 "${VEN}" "${VEN}/lib" "${VEN}/lib/modules" "${VEN_MOD_DIR}"
(
  cd "${VEN}"
  find . -mindepth 1 -printf '%P\0' | LC_ALL=C sort -z | cpio --null -o -H newc --owner 0:0 --quiet
) | lz4 -l -12 --favor-decSpeed -c > "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.lz4"

# Minimal platform ramdisk fragment (vendor_ramdisk00, type=platform) matching stock
# Header v4 two-fragment vendor_boot layout (platform + dlkm), zero-padded to 16 bytes
# (with >=4 trailing zero bytes so kernel unlz4 cleanly exits between fragments).
PLAT="${STAGE_DIR}/platform"
mkdir -p "${PLAT}/first_stage_ramdisk"
chmod 0755 "${PLAT}" "${PLAT}/first_stage_ramdisk"
(
  cd "${PLAT}"
  find . -mindepth 1 -printf '%P\0' | LC_ALL=C sort -z | cpio --null -o -H newc --owner 0:0 --quiet
) | lz4 -l -12 --favor-decSpeed -c > "${STAGE_DIR}/vendor_plat_ramdisk.cpio.lz4"

python3 - "${STAGE_DIR}/vendor_plat_ramdisk.cpio.lz4" "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.lz4" <<'PY'
import pathlib, sys
for arg in sys.argv[1:]:
    p = pathlib.Path(arg)
    data = p.read_bytes()
    pad = (16 - (len(data) % 16)) % 16
    if pad < 4:
        pad += 16
    p.write_bytes(data + (b"\x00" * pad))
PY

# ---------------------------------------------------------------------------
# 4. Concatenate DTBs + prepare cmdline & bootconfig
# ---------------------------------------------------------------------------
DTB_CAT="${STAGE_DIR}/dtb.img"
: > "${DTB_CAT}"
for dtb in ${DTB_FILES}; do
  if [[ ! -f "${KERNEL_DIR}/${dtb}" ]]; then
    echo "ERROR: missing DTB ${KERNEL_DIR}/${dtb}" >&2
    exit 1
  fi
  cat "${KERNEL_DIR}/${dtb}" >> "${DTB_CAT}"
done

FINAL_CMDLINE="${KERNEL_CMDLINE} headless.root_part=${ROOTFS_PARTITION}"
if [[ "${SHELL_MODE}" == "1" ]]; then
  FINAL_CMDLINE="${FINAL_CMDLINE} headless.shell=1"
fi

BOOTCONFIG_FILE="${STAGE_DIR}/vendor_bootconfig.txt"
printf '%s\n' "${VENDOR_BOOTCONFIG}" > "${BOOTCONFIG_FILE}"

# ---------------------------------------------------------------------------
# 5. Pack matched Header v4 boot images via mkbootimg.py
# ---------------------------------------------------------------------------
if [[ "${HAS_INIT_BOOT}" == "1" ]]; then
  python3 "${MKBOOTIMG}" \
    --header_version "${BOOT_HEADER_VERSION}" \
    --kernel "${KERNEL_DIR}/${KERNEL_IMAGE}" \
    --os_version "${OS_VERSION}" \
    --os_patch_level "${OS_PATCH_LEVEL}" \
    --output "${BOOT_OUT}/boot.img"

  python3 "${MKBOOTIMG}" \
    --header_version "${BOOT_HEADER_VERSION}" \
    --ramdisk "${STAGE_DIR}/generic_ramdisk.cpio.lz4" \
    --os_version "${OS_VERSION}" \
    --os_patch_level "${OS_PATCH_LEVEL}" \
    --output "${BOOT_OUT}/init_boot.img"
else
  python3 "${MKBOOTIMG}" \
    --header_version "${BOOT_HEADER_VERSION}" \
    --kernel "${KERNEL_DIR}/${KERNEL_IMAGE}" \
    --ramdisk "${STAGE_DIR}/generic_ramdisk.cpio.lz4" \
    --os_version "${OS_VERSION}" \
    --os_patch_level "${OS_PATCH_LEVEL}" \
    --output "${BOOT_OUT}/boot.img"
fi

python3 "${MKBOOTIMG}" \
  --header_version "${BOOT_HEADER_VERSION}" \
  --pagesize "${VENDOR_BOOT_PAGESIZE}" \
  --base "${KERNEL_BASE}" \
  --kernel_offset "${KERNEL_OFFSET}" \
  --ramdisk_offset "${RAMDISK_OFFSET}" \
  --tags_offset "${TAGS_OFFSET}" \
  --dtb_offset "${DTB_OFFSET}" \
  --dtb "${DTB_CAT}" \
  --vendor_cmdline "${FINAL_CMDLINE}" \
  --vendor_bootconfig "${BOOTCONFIG_FILE}" \
  --ramdisk_type platform \
  --ramdisk_name "" \
  --vendor_ramdisk_fragment "${STAGE_DIR}/vendor_plat_ramdisk.cpio.lz4" \
  --ramdisk_type dlkm \
  --ramdisk_name "dlkm" \
  --vendor_ramdisk_fragment "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.lz4" \
  --vendor_boot "${BOOT_OUT}/vendor_boot.img"

cp "${KERNEL_DIR}/${DTBO_FILE}" "${BOOT_OUT}/dtbo.img"

# ---------------------------------------------------------------------------
# 6. Verify generated headers with unpack_bootimg.py and check size limits
# ---------------------------------------------------------------------------
if [[ -f "${UNPACK_BOOTIMG}" ]]; then
  {
    echo "=== boot.img ==="
    python3 "${UNPACK_BOOTIMG}" --boot_img "${BOOT_OUT}/boot.img" --out "${STAGE_DIR}/verify-boot"
    echo "=== vendor_boot.img ==="
    python3 "${UNPACK_BOOTIMG}" --boot_img "${BOOT_OUT}/vendor_boot.img" --out "${STAGE_DIR}/verify-vboot"
  } > "${BOOT_OUT}/bootimg-headers.txt"
  cat "${BOOT_OUT}/bootimg-headers.txt"
fi

check_size() {
  local file="$1" limit="$2" label="$3"
  local actual
  actual="$(stat -c%s "${file}")"
  printf '  %-18s : %10d bytes (limit %d)\n' "${label}" "${actual}" "${limit}"
  if [[ "${actual}" -gt "${limit}" ]]; then
    echo "ERROR: ${label} exceeds partition size (${actual} > ${limit})" >&2
    exit 1
  fi
}

check_size "${BOOT_OUT}/boot.img" "${BOOT_PARTITION_SIZE}" "boot.img"
check_size "${BOOT_OUT}/vendor_boot.img" "${VENDOR_BOOT_PARTITION_SIZE}" "vendor_boot.img"
check_size "${BOOT_OUT}/dtbo.img" "${DTBO_PARTITION_SIZE}" "dtbo.img"

# Archive complete signed module tree for Phase 2 Debian rootfs.
tar --zstd -cf "${BOOT_OUT}/modules-${KVER}.tar.zst" -C "${ALL_MOD_ROOT}" lib

rm -rf "${STAGE_DIR}"
echo "=== Boot images ready in ${BOOT_OUT} ==="
ls -lh "${BOOT_OUT}"
