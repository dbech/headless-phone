#!/usr/bin/env bash
# Package a matched Android boot image set (Header v2, v3, or v4: boot.img,
# optional init_boot.img, optional vendor_boot.img, optional vendor_kernel_boot.img,
# optional dtbo.img, modules.tar.zst, and boot-manifest.json) from kernel/build.sh output.
#
# Layouts supported via devices/<device>/device.env:
#   - Header v4 classic (Pixel 6 / Android 11-12):
#       boot.img (kernel + generic ramdisk), vendor_boot.img (platform + dlkm + dtb + bootconfig), dtbo.img
#   - Header v4 split init_boot + vendor_kernel_boot (Pixel 7-10 / Android 13-16+):
#       boot.img (kernel only), init_boot.img (generic ramdisk),
#       vendor_kernel_boot.img (dlkm + dtb + cmdline + bootconfig), optional vendor_boot.img, dtbo.img
#   - Header v2 legacy / mainline (Pixel 4 / Android 9-10):
#       boot.img (kernel + combined generic/module ramdisk + optional dtb + cmdline), optional dtbo.img
#
# Usage:
#   initramfs/build.sh <device>
#
# Environment variables:
#   PANEL    Display module, for devices that list several in PANEL_DTBS (<name>=<dtb> ...):
#            pack that DTB instead of DTB_FILES (default: empty, pack DTB_FILES)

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
E2FSCK_ARM64_EXPLICIT="${E2FSCK_ARM64+1}"
E2FSCK_ARM64="${E2FSCK_ARM64-/opt/headless-phone/arm64/e2fsck}"
REQUIRE_E2FSCK="${REQUIRE_E2FSCK:-0}"
ROOTFS_LABEL="${ROOTFS_LABEL:-headless-root}"
SHELL_MODE="${SHELL_MODE:-0}"
PANEL="${PANEL:-}"
OS_VERSION="${OS_VERSION:-17.0.0}"
OS_PATCH_LEVEL="${OS_PATCH_LEVEL:-2026-11}"

BOOT_HEADER_VERSION="${BOOT_HEADER_VERSION:-4}"
# Validate BOOT_HEADER_VERSION before any numeric comparison (supports Android Boot Header v2..v4).
if ! [[ "${BOOT_HEADER_VERSION}" =~ ^[2-4]$ ]]; then
  echo "ERROR: unsupported BOOT_HEADER_VERSION='${BOOT_HEADER_VERSION}' (expected 2, 3, or 4)" >&2
  exit 1
fi
HAS_INIT_BOOT="${HAS_INIT_BOOT:-0}"
if [[ "${BOOT_HEADER_VERSION}" -ge 3 ]]; then
  HAS_VENDOR_BOOT="${HAS_VENDOR_BOOT:-1}"
else
  HAS_VENDOR_BOOT="${HAS_VENDOR_BOOT:-0}"
fi
HAS_VENDOR_KERNEL_BOOT="${HAS_VENDOR_KERNEL_BOOT:-0}"
HAS_DTBO="${HAS_DTBO:-1}"
RAMDISK_COMPRESSION="${RAMDISK_COMPRESSION:-lz4}"
BOOT_PAGESIZE="${BOOT_PAGESIZE:-4096}"
VENDOR_BOOT_PAGESIZE="${VENDOR_BOOT_PAGESIZE:-2048}"
AVB_HASH_FOOTER="${AVB_HASH_FOOTER:-0}"
VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK="${VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK:-0}"

if [[ -n "${PANEL}" ]]; then
  if [[ -z "${PANEL_DTBS:-}" ]]; then
    echo "ERROR: PANEL='${PANEL}' is set, but devices/${DEVICE}/device.env has no PANEL_DTBS" >&2
    exit 1
  fi
  PANEL_DTB=""
  for entry in ${PANEL_DTBS}; do
    if [[ "${entry%%=*}" == "${PANEL}" && "${entry}" == *=?* ]]; then
      PANEL_DTB="${entry#*=}"
      break
    fi
  done
  if [[ -z "${PANEL_DTB}" ]]; then
    echo "ERROR: unknown PANEL='${PANEL}' for ${DEVICE} (PANEL_DTBS: ${PANEL_DTBS})" >&2
    exit 1
  fi
  DTB_FILES="${PANEL_DTB}"
fi

# Strict profile geometry validation before building any images.
if [[ -z "${BOOT_PARTITION_SIZE:-}" ]]; then
  echo "ERROR: BOOT_PARTITION_SIZE must be set in devices/${DEVICE}/device.env" >&2
  exit 1
fi
if [[ "${BOOT_HEADER_VERSION}" -lt 3 ]]; then
  if [[ "${HAS_INIT_BOOT}" == "1" || "${HAS_VENDOR_BOOT}" == "1" || "${HAS_VENDOR_KERNEL_BOOT}" == "1" ]]; then
    echo "ERROR: Header v${BOOT_HEADER_VERSION} does not support HAS_INIT_BOOT/HAS_VENDOR_BOOT/HAS_VENDOR_KERNEL_BOOT" >&2
    exit 1
  fi
  if [[ -z "${DTB_FILES:-}" ]]; then
    echo "ERROR: Header v2 requires non-empty DTB_FILES (AOSP mkbootimg requires --dtb for Header v2)" >&2
    exit 1
  fi
else
  # With a boot shim, boot.img carries our DTB and ramdisk, so the stock vendor_boot can stay.
  if [[ "${HAS_VENDOR_BOOT}" != "1" && "${HAS_VENDOR_KERNEL_BOOT}" != "1" \
    && ( -z "${BOOT_SHIM:-}" || "${HAS_INIT_BOOT}" != "1" ) ]]; then
    echo "ERROR: Header v${BOOT_HEADER_VERSION} requires HAS_VENDOR_BOOT=1 and/or HAS_VENDOR_KERNEL_BOOT=1" >&2
    exit 1
  fi
  if [[ -z "${DTB_FILES:-}" ]]; then
    echo "ERROR: Header v${BOOT_HEADER_VERSION} requires non-empty DTB_FILES for vendor boot image" >&2
    exit 1
  fi
  if [[ "${HAS_INIT_BOOT}" == "1" && "${BOOT_HEADER_VERSION}" -lt 4 ]]; then
    echo "ERROR: HAS_INIT_BOOT=1 requires BOOT_HEADER_VERSION=4 (got ${BOOT_HEADER_VERSION})" >&2
    exit 1
  fi
  if [[ "${HAS_VENDOR_KERNEL_BOOT}" == "1" && "${BOOT_HEADER_VERSION}" -lt 4 ]]; then
    echo "ERROR: HAS_VENDOR_KERNEL_BOOT=1 requires BOOT_HEADER_VERSION=4 (got ${BOOT_HEADER_VERSION})" >&2
    exit 1
  fi
  if [[ "${HAS_INIT_BOOT}" == "1" && -z "${INIT_BOOT_PARTITION_SIZE:-}" ]]; then
    echo "ERROR: HAS_INIT_BOOT=1 requires INIT_BOOT_PARTITION_SIZE" >&2
    exit 1
  fi
  if [[ "${HAS_VENDOR_BOOT}" == "1" && -z "${VENDOR_BOOT_PARTITION_SIZE:-}" ]]; then
    echo "ERROR: HAS_VENDOR_BOOT=1 requires VENDOR_BOOT_PARTITION_SIZE" >&2
    exit 1
  fi
  if [[ "${HAS_VENDOR_KERNEL_BOOT}" == "1" && -z "${VENDOR_KERNEL_BOOT_PARTITION_SIZE:-}" ]]; then
    echo "ERROR: HAS_VENDOR_KERNEL_BOOT=1 requires VENDOR_KERNEL_BOOT_PARTITION_SIZE" >&2
    exit 1
  fi
fi
if [[ "${HAS_DTBO}" == "1" ]]; then
  if [[ -z "${DTBO_FILE:-}" ]]; then
    echo "ERROR: HAS_DTBO=1 requires non-empty DTBO_FILE (set HAS_DTBO=0 if device does not use DTBO)" >&2
    exit 1
  fi
  if [[ -z "${DTBO_PARTITION_SIZE:-}" ]]; then
    echo "ERROR: HAS_DTBO=1 requires DTBO_PARTITION_SIZE" >&2
    exit 1
  fi
fi

if [[ -z "${MKBOOTIMG:-}" ]]; then
  for cand in \
    "${KERNEL_DIR}/mkbootimg/mkbootimg.py" \
    "/opt/headless-phone/mkbootimg/mkbootimg.py" \
    "${REPO_ROOT}/build/tools/mkbootimg/mkbootimg.py" \
    "$(command -v mkbootimg 2>/dev/null || true)"; do
    if [[ -n "${cand}" && -f "${cand}" ]]; then
      MKBOOTIMG="${cand}"
      break
    fi
  done
fi
if [[ -z "${UNPACK_BOOTIMG:-}" ]]; then
  for cand in \
    "${KERNEL_DIR}/mkbootimg/unpack_bootimg.py" \
    "/opt/headless-phone/mkbootimg/unpack_bootimg.py" \
    "${REPO_ROOT}/build/tools/mkbootimg/unpack_bootimg.py" \
    "$(command -v unpack_bootimg 2>/dev/null || true)"; do
    if [[ -n "${cand}" && -f "${cand}" ]]; then
      UNPACK_BOOTIMG="${cand}"
      break
    fi
  done
fi

if [[ -z "${MKBOOTIMG:-}" || ! -f "${MKBOOTIMG}" ]]; then
  echo "ERROR: mkbootimg not found (set MKBOOTIMG or install mkbootimg)" >&2
  exit 1
fi
if [[ ! -x "${BUSYBOX_ARM64}" ]]; then
  echo "ERROR: static arm64 busybox not found at ${BUSYBOX_ARM64}" >&2
  exit 1
fi
if ! [[ "${ROOTFS_LABEL}" =~ ^[A-Za-z0-9._:+-]{1,16}$ ]] || [[ "$(LC_ALL=C printf '%s' "${ROOTFS_LABEL}" | wc -c | tr -d '[:space:]')" -gt 16 ]]; then
  echo "ERROR: invalid ROOTFS_LABEL='${ROOTFS_LABEL}' (must be 1..16 ASCII bytes matching [A-Za-z0-9._:+-], no whitespace)" >&2
  exit 1
fi

HAS_E2FSCK="0"
if [[ -z "${E2FSCK_ARM64}" ]]; then
  if [[ "${REQUIRE_E2FSCK}" == "1" ]]; then
    echo "ERROR: REQUIRE_E2FSCK=1 but E2FSCK_ARM64 is empty" >&2
    exit 1
  fi
  echo "  boot-time e2fsck     : disabled (E2FSCK_ARM64 empty)"
elif [[ -x "${E2FSCK_ARM64}" ]]; then
  python3 - "${E2FSCK_ARM64}" <<'PY'
import pathlib, struct, sys

path = pathlib.Path(sys.argv[1])
data = path.read_bytes()
if len(data) < 64 or data[:4] != b"\x7fELF":
    sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) is not an ELF binary")
ei_class, ei_data = data[4], data[5]
if ei_class != 2 or ei_data != 1:
    sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) must be a 64-bit little-endian ELF (class={ei_class}, data={ei_data})")
e_type, e_machine = struct.unpack_from("<HH", data, 16)
if e_machine != 183:
    sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) must target AArch64 (EM_AARCH64=183, got {e_machine})")
if e_type not in (2, 3):
    sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) must be an executable ELF (e_type={e_type})")
e_phoff = struct.unpack_from("<Q", data, 32)[0]
e_phentsize, e_phnum = struct.unpack_from("<HH", data, 54)
if e_phnum == 0 or e_phentsize < 56 or e_phoff + e_phentsize * e_phnum > len(data):
    sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) has invalid ELF program headers")
for i in range(e_phnum):
    off = e_phoff + i * e_phentsize
    p_type, _p_flags, p_offset, _p_vaddr, _p_paddr, p_filesz = struct.unpack_from("<IIQQQQ", data, off)
    if p_type == 3:  # PT_INTERP
        sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) is dynamically linked (PT_INTERP present); a static arm64 e2fsck binary is required")
    if p_type == 2:  # PT_DYNAMIC (permitted only for static-PIE with zero DT_NEEDED entries)
        if p_offset + p_filesz > len(data):
            sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) has truncated PT_DYNAMIC segment")
        for d_off in range(p_offset, p_offset + p_filesz - 15, 16):
            d_tag, _d_val = struct.unpack_from("<qQ", data, d_off)
            if d_tag == 0:
                break
            if d_tag == 1:  # DT_NEEDED
                sys.exit(f"ERROR: E2FSCK_ARM64 ({path}) has dynamic library dependency (DT_NEEDED); a static arm64 e2fsck binary is required")
PY
  HAS_E2FSCK="1"
else
  if [[ "${REQUIRE_E2FSCK}" == "1" || -n "${E2FSCK_ARM64_EXPLICIT}" ]]; then
    echo "ERROR: static arm64 e2fsck not found or not executable at ${E2FSCK_ARM64}" >&2
    exit 1
  fi
  echo "WARN: static arm64 e2fsck not found at ${E2FSCK_ARM64}; building initramfs without boot-time ext4 repair (install e2fsck-static:arm64 or set E2FSCK_ARM64)" >&2
fi
if [[ ! -f "${KERNEL_DIR}/${KERNEL_IMAGE}" ]]; then
  echo "ERROR: kernel image missing: ${KERNEL_DIR}/${KERNEL_IMAGE}" >&2
  exit 1
fi

run_mkbootimg() {
  if [[ "${MKBOOTIMG}" == *.py ]]; then
    python3 "${MKBOOTIMG}" "$@"
  else
    "${MKBOOTIMG}" "$@"
  fi
}

run_unpack_bootimg() {
  if [[ "${UNPACK_BOOTIMG}" == *.py ]]; then
    python3 "${UNPACK_BOOTIMG}" "$@"
  else
    "${UNPACK_BOOTIMG}" "$@"
  fi
}

compress_ramdisk() {
  case "${RAMDISK_COMPRESSION}" in
    lz4)
      lz4 -l -12 --favor-decSpeed -c
      ;;
    gzip)
      gzip -9 -n -c
      ;;
    *)
      echo "ERROR: unsupported RAMDISK_COMPRESSION='${RAMDISK_COMPRESSION}' (use lz4 or gzip)" >&2
      return 1
      ;;
  esac
}

case "${RAMDISK_COMPRESSION}" in
  lz4)  RD_EXT="lz4" ;;
  gzip) RD_EXT="gz" ;;
  *)
    echo "ERROR: unsupported RAMDISK_COMPRESSION='${RAMDISK_COMPRESSION}' (use lz4 or gzip)" >&2
    exit 1
    ;;
esac

rm -rf "${STAGE_DIR}" "${BOOT_OUT}"
mkdir -p "${STAGE_DIR}/generic" "${STAGE_DIR}/vendor" "${STAGE_DIR}/all-modules" "${BOOT_OUT}"

# Detect kernel release string (vermagic) from kernel.release, nested lib/modules/*, or a flat .ko.
KVER=""
if [[ -f "${KERNEL_DIR}/kernel.release" ]]; then
  KVER="$(tr -d '[:space:]' < "${KERNEL_DIR}/kernel.release")"
fi
if [[ -z "${KVER}" && -d "${KERNEL_DIR}/lib/modules" ]]; then
  KVER="$(find "${KERNEL_DIR}/lib/modules" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | head -n 1 || true)"
fi
SAMPLE_KO="$(find "${KERNEL_DIR}" -maxdepth 1 -name '*.ko' -print -quit 2>/dev/null || true)"
if [[ -z "${KVER}" && -n "${SAMPLE_KO}" ]]; then
  KVER="$(modinfo -F vermagic "${SAMPLE_KO}" | awk '{print $1}')"
fi
if [[ -z "${KVER}" && -d "${KERNEL_DIR}/lib/modules" ]]; then
  SAMPLE_KO="$(find "${KERNEL_DIR}/lib/modules" -name '*.ko' -print -quit 2>/dev/null || true)"
  if [[ -n "${SAMPLE_KO}" ]]; then
    KVER="$(modinfo -F vermagic "${SAMPLE_KO}" | awk '{print $1}')"
  fi
fi
if [[ -z "${KVER}" ]]; then
  SAMPLE_KO="$(find "${KERNEL_DIR}" -type f -name '*.ko' -print -quit 2>/dev/null || true)"
  if [[ -n "${SAMPLE_KO}" ]]; then
    KVER="$(modinfo -F vermagic "${SAMPLE_KO}" | awk '{print $1}')"
  fi
fi
if [[ -z "${KVER}" ]]; then
  echo "ERROR: could not determine kernel release (missing kernel.release and .ko modules in ${KERNEL_DIR})" >&2
  exit 1
fi
echo "=== Packaging matched boot set for ${DEVICE} (hdr=v${BOOT_HEADER_VERSION}, kver=${KVER}, comp=${RAMDISK_COMPRESSION}, shell=${SHELL_MODE}${PANEL:+, panel=${PANEL}}) ==="

# ---------------------------------------------------------------------------
# 1. Full module tree + depmod dependency resolution (supports Kleaf flat .ko
#    dist, kbuild lib/modules/<kver>/ tree, or zero-module built-in kernels)
# ---------------------------------------------------------------------------
ALL_MOD_ROOT="${STAGE_DIR}/all-modules"
ALL_MOD_DIR="${ALL_MOD_ROOT}/lib/modules/${KVER}"
mkdir -p "${ALL_MOD_DIR}"

if [[ -d "${KERNEL_DIR}/lib/modules/${KVER}" ]]; then
  cp -a "${KERNEL_DIR}/lib/modules/${KVER}/." "${ALL_MOD_DIR}/"
  rm -f "${ALL_MOD_DIR}/build" "${ALL_MOD_DIR}/source"
fi
shopt -s nullglob
FLAT_KOS=("${KERNEL_DIR}"/*.ko)
shopt -u nullglob
if [[ "${#FLAT_KOS[@]}" -gt 0 ]]; then
  cp -a "${FLAT_KOS[@]}" "${ALL_MOD_DIR}/"
fi
# Also collect nested .ko files if Kleaf stages modules under subdirs outside lib/modules.
while IFS= read -r nested_ko; do
  [[ -z "${nested_ko}" ]] && continue
  base_ko="$(basename "${nested_ko}")"
  if [[ ! -f "${ALL_MOD_DIR}/${base_ko}" ]]; then
    cp -a "${nested_ko}" "${ALL_MOD_DIR}/${base_ko}"
  fi
done < <(find "${KERNEL_DIR}" -mindepth 2 -not -path "${KERNEL_DIR}/lib/modules/*" -type f -name '*.ko' 2>/dev/null | sort || true)
for bfile in modules.builtin modules.builtin.modinfo modules.order; do
  if [[ -f "${KERNEL_DIR}/${bfile}" && ! -f "${ALL_MOD_DIR}/${bfile}" ]]; then
    cp -a "${KERNEL_DIR}/${bfile}" "${ALL_MOD_DIR}/"
  fi
done
for meta in modules.load vendor_kernel_boot.modules.load system_dlkm.modules.load vendor_dlkm.modules.load vendor_dlkm.modules.blocklist init.insmod.*.cfg; do
  for f in "${KERNEL_DIR}"/${meta}; do
    if [[ -f "${f}" ]]; then
      cp -a "${f}" "${ALL_MOD_DIR}/"
    fi
  done
done

ALL_KO_COUNT="$(find "${ALL_MOD_DIR}" -type f \( -name '*.ko' -o -name '*.ko.*' \) | wc -l | tr -d '[:space:]')"
DEPMOD_ARGS=(-b "${ALL_MOD_ROOT}" -a)
if [[ -f "${KERNEL_DIR}/System.map" ]]; then
  DEPMOD_ARGS+=(-e -F "${KERNEL_DIR}/System.map")
fi
if [[ "${ALL_KO_COUNT}" -gt 0 ]]; then
  DEPMOD_RC=0
  DEPMOD_ERR="$(depmod "${DEPMOD_ARGS[@]}" "${KVER}" 2>&1)" || DEPMOD_RC=$?
  if [[ -n "${DEPMOD_ERR}" ]]; then
    echo "${DEPMOD_ERR}"
  fi
  if [[ "${DEPMOD_RC}" -ne 0 || ! -f "${ALL_MOD_DIR}/modules.dep" ]] || grep -Eq '^depmod: ERROR:' <<< "${DEPMOD_ERR}"; then
    echo "ERROR: depmod failed (rc=${DEPMOD_RC}) while indexing ${ALL_KO_COUNT} kernel module(s)" >&2
    exit 1
  fi
else
  : > "${ALL_MOD_DIR}/modules.dep"
fi

# ---------------------------------------------------------------------------
# 2. Boot module closure (staged into VEN for v3/v4, or merged into GEN for v2)
# ---------------------------------------------------------------------------
VEN="${STAGE_DIR}/vendor"
VEN_MOD_DIR="${VEN}/lib/modules/${KVER}"
mkdir -p "${VEN_MOD_DIR}"

BOOT_MOD_LIST="${REPO_ROOT}/devices/${DEVICE}/modules.boot"
if [[ ! -f "${BOOT_MOD_LIST}" && -f "${KERNEL_DIR}/vendor_kernel_boot.modules.load" ]]; then
  BOOT_MOD_LIST="${KERNEL_DIR}/vendor_kernel_boot.modules.load"
elif [[ ! -f "${BOOT_MOD_LIST}" && -f "${KERNEL_DIR}/modules.load" ]]; then
  BOOT_MOD_LIST="${KERNEL_DIR}/modules.load"
fi

if [[ -f "${BOOT_MOD_LIST}" ]]; then
  # Resolve transitive module dependency closure strictly; fail on any missing required entry.
  python3 - "${BOOT_MOD_LIST}" "${ALL_MOD_DIR}" "${VEN_MOD_DIR}" "${VEN}/lib/modules/modules.boot" "${VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK}" <<'PY'
import pathlib, shutil, sys

boot_list_path = pathlib.Path(sys.argv[1])
all_mod_dir = pathlib.Path(sys.argv[2])
ven_mod_dir = pathlib.Path(sys.argv[3])
out_boot_list = pathlib.Path(sys.argv[4])
single_plat_rd = sys.argv[5] == "1"

# Index all .ko files in all_mod_dir (supports both flat Kleaf and nested kbuild trees).
ko_by_name: dict[str, pathlib.Path] = {}
for ko in sorted(all_mod_dir.rglob("*.ko*")):
    if ko.is_file() and (ko.name.endswith(".ko") or ".ko." in ko.name):
        base = ko.name.split(".ko", 1)[0] + ".ko"
        ko_by_name.setdefault(base, ko)

dep_file = all_mod_dir / "modules.dep"
deps_map: dict[str, list[str]] = {}
if dep_file.is_file():
    for line in dep_file.read_text(encoding="utf-8").splitlines():
        if ":" not in line:
            continue
        lhs, rhs = line.split(":", 1)
        lhs_base = pathlib.Path(lhs.strip()).name.split(".ko", 1)[0] + ".ko"
        rhs_bases = [pathlib.Path(x).name.split(".ko", 1)[0] + ".ko" for x in rhs.strip().split() if x.strip()]
        deps_map[lhs_base] = rhs_bases

requested: list[str] = []
for raw in boot_list_path.read_text(encoding="utf-8").splitlines():
    s = raw.strip()
    if not s or s.startswith("#"):
        continue
    name = pathlib.Path(s).name
    if not name.endswith(".ko"):
        name += ".ko"
    requested.append(name)

missing_req = [m for m in requested if m not in ko_by_name]
if missing_req:
    print(f"ERROR: required boot modules missing from dist: {missing_req}", file=sys.stderr)
    sys.exit(1)

optional_extras = ["r8152.ko", "r8153_ecm.ko", "cdc_ncm.ko", "cdc_ether.ko", "cdc-acm.ko"]
if single_plat_rd and not requested:
    seed = []
else:
    seed = list(requested) + [m for m in optional_extras if m in ko_by_name]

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

missing_dep = [m for m in closure if m not in ko_by_name]
if missing_dep:
    print(f"ERROR: dependency modules missing from dist: {missing_dep}", file=sys.stderr)
    sys.exit(1)

for m in closure:
    src = ko_by_name[m]
    rel = src.relative_to(all_mod_dir)
    dst = ven_mod_dir / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)

if requested:
    out_boot_list.write_text("\n".join(requested) + "\n", encoding="utf-8", newline="\n")
print(f"  boot ramdisk modules : requested={len(requested)}, closure_total={len(closure)}")
PY
else
  if [[ "${BOOT_HEADER_VERSION}" -ge 3 ]]; then
    echo "ERROR: neither devices/${DEVICE}/modules.boot nor kernel/modules.load found" >&2
    exit 1
  fi
  echo "  boot ramdisk modules : none (all boot drivers built-in)"
fi

for bfile in modules.builtin modules.builtin.modinfo modules.order; do
  if [[ -f "${ALL_MOD_DIR}/${bfile}" ]]; then
    cp -a "${ALL_MOD_DIR}/${bfile}" "${VEN_MOD_DIR}/"
  fi
done

VEN_KO_COUNT="$(find "${VEN_MOD_DIR}" -type f \( -name '*.ko' -o -name '*.ko.*' \) | wc -l | tr -d '[:space:]')"
VEN_DEPMOD_ARGS=(-b "${VEN}" -a)
if [[ -f "${KERNEL_DIR}/System.map" ]]; then
  VEN_DEPMOD_ARGS+=(-e -F "${KERNEL_DIR}/System.map")
fi
if [[ "${VEN_KO_COUNT}" -gt 0 ]]; then
  VEN_DEPMOD_RC=0
  VEN_DEPMOD_ERR="$(depmod "${VEN_DEPMOD_ARGS[@]}" "${KVER}" 2>&1)" || VEN_DEPMOD_RC=$?
  if grep -qi "needs unknown symbol" <<< "${VEN_DEPMOD_ERR}"; then
    echo "ERROR: unresolved module symbols in boot ramdisk:" >&2
    echo "${VEN_DEPMOD_ERR}" >&2
    exit 1
  fi
  if [[ "${VEN_DEPMOD_RC}" -ne 0 || ! -f "${VEN_MOD_DIR}/modules.dep" ]] || grep -Eq '^depmod: ERROR:' <<< "${VEN_DEPMOD_ERR}"; then
    echo "ERROR: depmod failed (rc=${VEN_DEPMOD_RC}) for boot ramdisk (${VEN_KO_COUNT} module(s)):" >&2
    echo "${VEN_DEPMOD_ERR}" >&2
    exit 1
  fi
else
  depmod "${VEN_DEPMOD_ARGS[@]}" "${KVER}" >/dev/null 2>&1 || : > "${VEN_MOD_DIR}/modules.dep"
fi
chmod 0755 "${VEN}" "${VEN}/lib" "${VEN}/lib/modules" "${VEN_MOD_DIR}"

# ---------------------------------------------------------------------------
# 3. Generic ramdisk: /dev/console node + static arm64 BusyBox + /init
#    (for Header v2, also merges boot modules directly into the single ramdisk)
# ---------------------------------------------------------------------------
GEN="${STAGE_DIR}/generic"
mkdir -p "${GEN}/bin" "${GEN}/sbin" "${GEN}/etc" "${GEN}/proc" "${GEN}/sys" "${GEN}/dev" "${GEN}/run" "${GEN}/mnt/root"
chmod 0755 "${GEN}" "${GEN}/bin" "${GEN}/sbin" "${GEN}/etc" "${GEN}/proc" "${GEN}/sys" "${GEN}/dev" "${GEN}/run" "${GEN}/mnt" "${GEN}/mnt/root"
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

if [[ "${HAS_E2FSCK}" == "1" ]]; then
  cp "${E2FSCK_ARM64}" "${GEN}/sbin/e2fsck"
  chmod 0755 "${GEN}/sbin/e2fsck"
  ln -sf /sbin/e2fsck "${GEN}/sbin/fsck.ext4"
  echo "  boot-time e2fsck     : included (${E2FSCK_ARM64})"
fi
# Tolerate RTC reset (e.g. 1970 epoch after a flat battery) during boot-time e2fsck -p.
cat > "${GEN}/etc/e2fsck.conf" <<'EOF'
[options]
broken_system_clock = true
EOF
chmod 0644 "${GEN}/etc/e2fsck.conf"
ln -sf /proc/mounts "${GEN}/etc/mtab"

# Stamp kernel release and expected ext4 root volume label inside generic ramdisk.
printf '%s\n' "${KVER}" > "${GEN}/etc/headless-kver"
chmod 0644 "${GEN}/etc/headless-kver"
printf '%s\n' "${ROOTFS_LABEL}" > "${GEN}/etc/headless-root-label"
chmod 0644 "${GEN}/etc/headless-root-label"

if [[ "${BOOT_HEADER_VERSION}" -lt 3 ]]; then
  # Header v2 has a single ramdisk in boot.img: merge boot modules directly into GEN.
  cp -a "${VEN}/lib" "${GEN}/"
fi

# Build a single clean newc CPIO archive and splice /dev/console (c 5 1) before TRAILER!!!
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

compress_ramdisk < "${STAGE_DIR}/generic.cpio" > "${STAGE_DIR}/generic_ramdisk.cpio.${RD_EXT}"

# ---------------------------------------------------------------------------
# 4. Concatenate DTBs + prepare cmdline & bootconfig
# ---------------------------------------------------------------------------
DTB_CAT="${STAGE_DIR}/dtb.img"
HAS_DTB_PAYLOAD="0"
: > "${DTB_CAT}"
if [[ -n "${DTB_FILES:-}" ]]; then
  for dtb in ${DTB_FILES}; do
    if [[ -f "${KERNEL_DIR}/${dtb}" ]]; then
      cat "${KERNEL_DIR}/${dtb}" >> "${DTB_CAT}"
    elif [[ -f "${KERNEL_DIR}/dtbs/${dtb}" ]]; then
      cat "${KERNEL_DIR}/dtbs/${dtb}" >> "${DTB_CAT}"
    else
      echo "ERROR: missing DTB ${KERNEL_DIR}/${dtb}" >&2
      exit 1
    fi
  done
  HAS_DTB_PAYLOAD="1"
fi

FINAL_CMDLINE="${KERNEL_CMDLINE} headless.root_part=${ROOTFS_PARTITION}"
if [[ -n "${ROOTFS_LABEL:-}" && "${ROOTFS_LABEL}" != "headless-root" ]]; then
  FINAL_CMDLINE="${FINAL_CMDLINE} headless.root_label=${ROOTFS_LABEL}"
fi
if [[ "${SHELL_MODE}" == "1" ]]; then
  FINAL_CMDLINE="${FINAL_CMDLINE} headless.shell=1"
fi

# Devices whose bootloader does not hand our DTB and ramdisk to the kernel wrap
# them, together with the kernel, into the boot.img payload.
BOOT_KERNEL="${KERNEL_DIR}/${KERNEL_IMAGE}"
if [[ -n "${BOOT_SHIM:-}" ]]; then
  BOOT_KERNEL="${STAGE_DIR}/shim-payload"
  "${REPO_ROOT}/${BOOT_SHIM}/build.sh" "${DTB_CAT}" "${KERNEL_DIR}/${KERNEL_IMAGE}" \
    "${STAGE_DIR}/generic_ramdisk.cpio.${RD_EXT}" "${FINAL_CMDLINE}" "${BOOT_KERNEL}"
fi

BOOTCONFIG_FILE="${STAGE_DIR}/vendor_bootconfig.txt"
printf '%s\n' "${VENDOR_BOOTCONFIG:-}" > "${BOOTCONFIG_FILE}"

# ---------------------------------------------------------------------------
# 4b. Mandatory vermagic verification across ALL modules + packed kernel payload
# ---------------------------------------------------------------------------
if [[ "${ALL_KO_COUNT}" -gt 0 ]]; then
  MODINFO_BIN="$(command -v modinfo 2>/dev/null || true)"
  if [[ -z "${MODINFO_BIN}" && -x /usr/sbin/modinfo ]]; then
    MODINFO_BIN="/usr/sbin/modinfo"
  elif [[ -z "${MODINFO_BIN}" && -x /sbin/modinfo ]]; then
    MODINFO_BIN="/sbin/modinfo"
  fi
  if [[ -z "${MODINFO_BIN}" ]]; then
    echo "ERROR: modinfo not found (install kmod) — cannot verify vermagic for ${ALL_KO_COUNT} kernel module(s)" >&2
    exit 1
  fi

  EXPECTED_VM=""
  VM_MISMATCH=0
  while IFS= read -r ko_path; do
    ko_vm="$("${MODINFO_BIN}" -F vermagic "${ko_path}" 2>/dev/null | sed 's/[[:space:]]*$//' || true)"
    if [[ -z "${ko_vm}" ]]; then
      echo "ERROR: empty vermagic in module $(basename "${ko_path}")" >&2
      VM_MISMATCH=$((VM_MISMATCH + 1))
    elif [[ "${ko_vm%% *}" != "${KVER}" ]]; then
      echo "ERROR: module $(basename "${ko_path}") vermagic release '${ko_vm%% *}' != KVER '${KVER}'" >&2
      VM_MISMATCH=$((VM_MISMATCH + 1))
    elif [[ -z "${EXPECTED_VM}" ]]; then
      EXPECTED_VM="${ko_vm}"
    elif [[ "${ko_vm}" != "${EXPECTED_VM}" ]]; then
      echo "ERROR: module vermagic mismatch in $(basename "${ko_path}"): '${ko_vm}' != '${EXPECTED_VM}'" >&2
      VM_MISMATCH=$((VM_MISMATCH + 1))
    fi
  done < <(find "${ALL_MOD_DIR}" -type f \( -name '*.ko' -o -name '*.ko.*' \) | sort)
  if [[ "${VM_MISMATCH}" -gt 0 || -z "${EXPECTED_VM}" ]]; then
    echo "ERROR: ${VM_MISMATCH}/${ALL_KO_COUNT} module(s) have invalid or mismatched vermagic (refusing to pack)" >&2
    exit 1
  fi

  PACKED_KERNEL="${KERNEL_DIR}/${KERNEL_IMAGE}"
  case "${KERNEL_IMAGE}" in
    *.lz4)
      if ! lz4 -dc "${PACKED_KERNEL}" | grep -aF -- "${EXPECTED_VM}" >/dev/null; then
        echo "ERROR: packed kernel ${PACKED_KERNEL} does not match module vermagic '${EXPECTED_VM}'" >&2
        exit 1
      fi
      ;;
    *.gz)
      if ! gzip -dc "${PACKED_KERNEL}" | grep -aF -- "${EXPECTED_VM}" >/dev/null; then
        echo "ERROR: packed kernel ${PACKED_KERNEL} does not match module vermagic '${EXPECTED_VM}'" >&2
        exit 1
      fi
      ;;
    *.zst)
      if ! zstd -dc "${PACKED_KERNEL}" | grep -aF -- "${EXPECTED_VM}" >/dev/null; then
        echo "ERROR: packed kernel ${PACKED_KERNEL} does not match module vermagic '${EXPECTED_VM}'" >&2
        exit 1
      fi
      ;;
    *)
      if ! grep -aF -- "${EXPECTED_VM}" "${PACKED_KERNEL}" >/dev/null; then
        echo "ERROR: packed kernel ${PACKED_KERNEL} does not match module vermagic '${EXPECTED_VM}'" >&2
        exit 1
      fi
      ;;
  esac
  echo "  vermagic verified    : ${EXPECTED_VM} (${ALL_KO_COUNT} module(s) + ${KERNEL_IMAGE})"
fi

# ---------------------------------------------------------------------------
# 5. Pack matched boot images via mkbootimg
# ---------------------------------------------------------------------------
MANIFEST_ENTRIES=()

if [[ "${BOOT_HEADER_VERSION}" -lt 3 ]]; then
  # Header v2 monolithic boot.img
  BOOT_ARGS=(
    --header_version "${BOOT_HEADER_VERSION}"
    --pagesize "${BOOT_PAGESIZE}"
    --base "${KERNEL_BASE}"
    --kernel_offset "${KERNEL_OFFSET}"
    --ramdisk_offset "${RAMDISK_OFFSET}"
    --tags_offset "${TAGS_OFFSET}"
    --kernel "${BOOT_KERNEL}"
    --ramdisk "${STAGE_DIR}/generic_ramdisk.cpio.${RD_EXT}"
    --cmdline "${FINAL_CMDLINE}"
    --os_version "${OS_VERSION}"
    --os_patch_level "${OS_PATCH_LEVEL}"
    --output "${BOOT_OUT}/boot.img"
  )
  if [[ "${BOOT_HEADER_VERSION}" -eq 2 && "${HAS_DTB_PAYLOAD}" == "1" ]]; then
    BOOT_ARGS+=(--dtb "${DTB_CAT}" --dtb_offset "${DTB_OFFSET}")
  fi
  run_mkbootimg "${BOOT_ARGS[@]}"
  MANIFEST_ENTRIES+=("boot:boot.img")
else
  # Header v3 / v4: build vendor DLKM + minimal platform ramdisks
  (
    cd "${VEN}"
    find . -mindepth 1 -printf '%P\0' | LC_ALL=C sort -z | cpio --null -o -H newc --owner 0:0 --quiet
  ) | compress_ramdisk > "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.${RD_EXT}"

  PLAT="${STAGE_DIR}/platform"
  mkdir -p "${PLAT}/first_stage_ramdisk"
  chmod 0755 "${PLAT}" "${PLAT}/first_stage_ramdisk"
  (
    cd "${PLAT}"
    find . -mindepth 1 -printf '%P\0' | LC_ALL=C sort -z | cpio --null -o -H newc --owner 0:0 --quiet
  ) | compress_ramdisk > "${STAGE_DIR}/vendor_plat_ramdisk.cpio.${RD_EXT}"

  if [[ "${BOOT_HEADER_VERSION}" -ge 4 ]]; then
    # Zero-pad v4 vendor ramdisk fragments to 16 bytes (>=4 trailing zeros for unlz4/gunzip boundary).
    python3 - "${STAGE_DIR}/vendor_plat_ramdisk.cpio.${RD_EXT}" "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.${RD_EXT}" <<'PY'
import pathlib, sys
for arg in sys.argv[1:]:
    p = pathlib.Path(arg)
    data = p.read_bytes()
    pad = (16 - (len(data) % 16)) % 16
    if pad < 4:
        pad += 16
    p.write_bytes(data + (b"\x00" * pad))
PY
  fi

  if [[ "${HAS_INIT_BOOT}" == "1" ]]; then
    run_mkbootimg \
      --header_version "${BOOT_HEADER_VERSION}" \
      --kernel "${BOOT_KERNEL}" \
      --os_version "${OS_VERSION}" \
      --os_patch_level "${OS_PATCH_LEVEL}" \
      --output "${BOOT_OUT}/boot.img"
    MANIFEST_ENTRIES+=("boot:boot.img")

    run_mkbootimg \
      --header_version "${BOOT_HEADER_VERSION}" \
      --ramdisk "${STAGE_DIR}/generic_ramdisk.cpio.${RD_EXT}" \
      --os_version "${OS_VERSION}" \
      --os_patch_level "${OS_PATCH_LEVEL}" \
      --output "${BOOT_OUT}/init_boot.img"
    MANIFEST_ENTRIES+=("init_boot:init_boot.img")
  else
    run_mkbootimg \
      --header_version "${BOOT_HEADER_VERSION}" \
      --kernel "${BOOT_KERNEL}" \
      --ramdisk "${STAGE_DIR}/generic_ramdisk.cpio.${RD_EXT}" \
      --os_version "${OS_VERSION}" \
      --os_patch_level "${OS_PATCH_LEVEL}" \
      --output "${BOOT_OUT}/boot.img"
    MANIFEST_ENTRIES+=("boot:boot.img")
  fi

  pack_vendor_boot_image() {
    local out_img="$1"
    local mode="$2" # full | dlkm_only | plat_cmdline | vkb_dtb_only
    local vargs=(
      --header_version "${BOOT_HEADER_VERSION}"
      --pagesize "${VENDOR_BOOT_PAGESIZE}"
      --base "${KERNEL_BASE}"
      --kernel_offset "${KERNEL_OFFSET}"
      --ramdisk_offset "${RAMDISK_OFFSET}"
      --tags_offset "${TAGS_OFFSET}"
      --dtb_offset "${DTB_OFFSET}"
    )
    if [[ "${HAS_DTB_PAYLOAD}" == "1" && "${mode}" != "plat_cmdline" ]]; then
      vargs+=(--dtb "${DTB_CAT}")
    fi
    if [[ "${mode}" != "vkb_dtb_only" ]]; then
      vargs+=(--vendor_cmdline "${FINAL_CMDLINE}")
    fi
    if [[ "${BOOT_HEADER_VERSION}" -ge 4 ]]; then
      if [[ "${mode}" != "vkb_dtb_only" ]]; then
        vargs+=(--vendor_bootconfig "${BOOTCONFIG_FILE}")
      fi
      if [[ "${mode}" == "full" || "${mode}" == "plat_cmdline" ]]; then
        vargs+=(
          --ramdisk_type platform
          --ramdisk_name ""
          --vendor_ramdisk_fragment "${STAGE_DIR}/vendor_plat_ramdisk.cpio.${RD_EXT}"
        )
      fi
      if [[ "${mode}" == "full" || "${mode}" == "dlkm_only" ]]; then
        if [[ "${mode}" == "full" && "${VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK}" == "1" && "${VEN_KO_COUNT}" -eq 0 ]]; then
          echo "  vendor_boot ramdisk  : single platform fragment (0 boot modules)"
        else
          vargs+=(
            --ramdisk_type dlkm
            --ramdisk_name "dlkm"
            --vendor_ramdisk_fragment "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.${RD_EXT}"
          )
        fi
      elif [[ "${mode}" == "vkb_dtb_only" ]]; then
        # Stock Pixel 10 (rango) vendor_kernel_boot packs early-boot modules as a single
        # platform ramdisk fragment (type=1, name="") alongside DTB, with cmdline/bootconfig
        # carried in vendor_boot.img.
        vargs+=(
          --ramdisk_type platform
          --ramdisk_name ""
          --vendor_ramdisk_fragment "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.${RD_EXT}"
        )
      fi
    else
      vargs+=(--vendor_ramdisk "${STAGE_DIR}/vendor_dlkm_ramdisk.cpio.${RD_EXT}")
    fi
    vargs+=(--vendor_boot "${out_img}")
    run_mkbootimg "${vargs[@]}"
  }

  if [[ "${HAS_VENDOR_KERNEL_BOOT}" == "1" ]]; then
    if [[ "${HAS_VENDOR_BOOT}" == "1" ]]; then
      # Split 5-partition Pixel 10 layout (verified against stock rango headers):
      #   - vendor_boot.img        : platform ramdisk + cmdline + bootconfig (no DTB)
      #   - vendor_kernel_boot.img : DTB + boot modules ramdisk (no cmdline/bootconfig)
      pack_vendor_boot_image "${BOOT_OUT}/vendor_boot.img" "plat_cmdline"
      MANIFEST_ENTRIES+=("vendor_boot:vendor_boot.img")
      pack_vendor_boot_image "${BOOT_OUT}/vendor_kernel_boot.img" "vkb_dtb_only"
      MANIFEST_ENTRIES+=("vendor_kernel_boot:vendor_kernel_boot.img")
    else
      pack_vendor_boot_image "${BOOT_OUT}/vendor_kernel_boot.img" "dlkm_only"
      MANIFEST_ENTRIES+=("vendor_kernel_boot:vendor_kernel_boot.img")
    fi
  elif [[ "${HAS_VENDOR_BOOT}" == "1" ]]; then
    pack_vendor_boot_image "${BOOT_OUT}/vendor_boot.img" "full"
    MANIFEST_ENTRIES+=("vendor_boot:vendor_boot.img")
  fi
fi

if [[ "${HAS_DTBO}" == "1" && -n "${DTBO_FILE:-}" ]]; then
  if [[ ! -f "${KERNEL_DIR}/${DTBO_FILE}" ]]; then
    echo "ERROR: DTBO file missing: ${KERNEL_DIR}/${DTBO_FILE}" >&2
    exit 1
  fi
  cp "${KERNEL_DIR}/${DTBO_FILE}" "${BOOT_OUT}/dtbo.img"
  MANIFEST_ENTRIES+=("dtbo:dtbo.img")
fi

# ---------------------------------------------------------------------------
# 6. Verify generated headers with unpack_bootimg and check size limits
# ---------------------------------------------------------------------------
if [[ -n "${UNPACK_BOOTIMG:-}" && -f "${UNPACK_BOOTIMG}" ]]; then
  {
    for img_name in boot.img init_boot.img vendor_boot.img vendor_kernel_boot.img; do
      if [[ -f "${BOOT_OUT}/${img_name}" ]]; then
        echo "=== ${img_name} ==="
        run_unpack_bootimg --boot_img "${BOOT_OUT}/${img_name}" --out "${STAGE_DIR}/verify-${img_name}"
      fi
    done
  } > "${BOOT_OUT}/bootimg-headers.txt"
  cat "${BOOT_OUT}/bootimg-headers.txt"
fi

if [[ "${AVB_HASH_FOOTER}" == "1" ]]; then
  AVB_TOOL="${REPO_ROOT}/tools/avb_footer.py"
  if [[ ! -f "${AVB_TOOL}" ]]; then
    echo "ERROR: AVB_HASH_FOOTER=1 requires ${AVB_TOOL}" >&2
    exit 1
  fi
  echo "=== Appending AVB v1.0 SHA-256 hash footers ==="
  AVB_PATCH_DATE="${OS_PATCH_LEVEL}"
  if [[ "${AVB_PATCH_DATE}" =~ ^[0-9]{4}-[0-9]{2}$ ]]; then
    AVB_PATCH_DATE="${AVB_PATCH_DATE}-01"
  fi
  python3 "${AVB_TOOL}" add-hash-footer \
    --image "${BOOT_OUT}/boot.img" \
    --partition-name boot \
    --partition-size "${BOOT_PARTITION_SIZE}" \
    --prop "com.android.build.boot.os_version:${OS_VERSION%%.*}" \
    --prop "com.android.build.boot.security_patch:${AVB_PATCH_DATE}"
  if [[ -f "${BOOT_OUT}/init_boot.img" && -n "${INIT_BOOT_PARTITION_SIZE:-}" ]]; then
    python3 "${AVB_TOOL}" add-hash-footer \
      --image "${BOOT_OUT}/init_boot.img" \
      --partition-name init_boot \
      --partition-size "${INIT_BOOT_PARTITION_SIZE}"
  fi
  if [[ -f "${BOOT_OUT}/vendor_boot.img" && -n "${VENDOR_BOOT_PARTITION_SIZE:-}" ]]; then
    python3 "${AVB_TOOL}" add-hash-footer \
      --image "${BOOT_OUT}/vendor_boot.img" \
      --partition-name vendor_boot \
      --partition-size "${VENDOR_BOOT_PARTITION_SIZE}"
  fi
  if [[ -f "${BOOT_OUT}/vendor_kernel_boot.img" && -n "${VENDOR_KERNEL_BOOT_PARTITION_SIZE:-}" ]]; then
    python3 "${AVB_TOOL}" add-hash-footer \
      --image "${BOOT_OUT}/vendor_kernel_boot.img" \
      --partition-name vendor_kernel_boot \
      --partition-size "${VENDOR_KERNEL_BOOT_PARTITION_SIZE}"
  fi
  if [[ -f "${BOOT_OUT}/dtbo.img" && -n "${DTBO_PARTITION_SIZE:-}" ]]; then
    python3 "${AVB_TOOL}" add-hash-footer \
      --image "${BOOT_OUT}/dtbo.img" \
      --partition-name dtbo \
      --partition-size "${DTBO_PARTITION_SIZE}"
  fi
fi

check_size() {
  local file="$1" limit="$2" label="$3"
  local actual
  actual="$(stat -c%s "${file}")"
  printf '  %-24s : %10d bytes (limit %d)\n' "${label}" "${actual}" "${limit}"
  if [[ "${actual}" -gt "${limit}" ]]; then
    echo "ERROR: ${label} exceeds partition size (${actual} > ${limit})" >&2
    exit 1
  fi
}

check_size "${BOOT_OUT}/boot.img" "${BOOT_PARTITION_SIZE}" "boot.img"
if [[ -f "${BOOT_OUT}/init_boot.img" && -n "${INIT_BOOT_PARTITION_SIZE:-}" ]]; then
  check_size "${BOOT_OUT}/init_boot.img" "${INIT_BOOT_PARTITION_SIZE}" "init_boot.img"
fi
if [[ -f "${BOOT_OUT}/vendor_boot.img" && -n "${VENDOR_BOOT_PARTITION_SIZE:-}" ]]; then
  check_size "${BOOT_OUT}/vendor_boot.img" "${VENDOR_BOOT_PARTITION_SIZE}" "vendor_boot.img"
fi
if [[ -f "${BOOT_OUT}/vendor_kernel_boot.img" && -n "${VENDOR_KERNEL_BOOT_PARTITION_SIZE:-}" ]]; then
  check_size "${BOOT_OUT}/vendor_kernel_boot.img" "${VENDOR_KERNEL_BOOT_PARTITION_SIZE}" "vendor_kernel_boot.img"
fi
if [[ -f "${BOOT_OUT}/dtbo.img" && -n "${DTBO_PARTITION_SIZE:-}" ]]; then
  check_size "${BOOT_OUT}/dtbo.img" "${DTBO_PARTITION_SIZE}" "dtbo.img"
fi

# Emit boot-manifest.json so tools/flash.py knows the exact partition layout and fails closed.
python3 - "${BOOT_OUT}" "${DEVICE}" "${KVER}" "${BOOT_HEADER_VERSION}" "${RAMDISK_COMPRESSION}" "${SHELL_MODE}" "${FASTBOOT_PRODUCTS:-}" "${PANEL}" "${MANIFEST_ENTRIES[@]}" <<'PY'
import json, pathlib, sys

boot_out = pathlib.Path(sys.argv[1])
fastboot_products = [p for p in sys.argv[7].split() if p]
manifest = {
    "schema_version": 1,
    "device": sys.argv[2],
    "kernel_release": sys.argv[3],
    "boot_header_version": int(sys.argv[4]),
    "ramdisk_compression": sys.argv[5],
    "shell_mode": int(sys.argv[6]),
    "images": [],
}
if fastboot_products:
    manifest["fastboot_products"] = fastboot_products
if sys.argv[8]:
    manifest["panel"] = sys.argv[8]
for item in sys.argv[9:]:
    part, fname = item.split(":", 1)
    fp = boot_out / fname
    manifest["images"].append({"partition": part, "file": fname, "size": fp.stat().st_size})
(boot_out / "boot-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY

# Archive complete signed/built module tree for Phase 2 Debian rootfs.
tar -I 'zstd -T0' -cf "${BOOT_OUT}/modules-${KVER}.tar.zst" -C "${ALL_MOD_ROOT}" lib

# Emit SHA256SUMS.txt covering all packed boot images, manifest, and modules archive so
# both local bundles and CI release bundles pass strict WebUSB inner-checksum verification.
(
  cd "${BOOT_OUT}"
  sum_files=()
  for f in boot.img init_boot.img vendor_boot.img vendor_kernel_boot.img dtbo.img boot-manifest.json "modules-${KVER}.tar.zst"; do
    [[ -f "${f}" ]] && sum_files+=("${f}")
  done
  if [[ "${#sum_files[@]}" -gt 0 ]]; then
    sha256sum "${sum_files[@]}" > SHA256SUMS.txt
  fi
)

rm -rf "${STAGE_DIR}"
echo "=== Boot images ready in ${BOOT_OUT} ==="
ls -lh "${BOOT_OUT}"
