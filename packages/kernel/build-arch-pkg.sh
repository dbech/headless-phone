#!/usr/bin/env bash
# Build versioned + metapackage Arch Linux ARM aarch64 kernel packages (.pkg.tar.zst)
# from an `initramfs/build.sh` boot output directory (`out/<device>/boot/`):
#
#   1. headless-phone-kernel-<device>-<kver_pkg>-<pkgver>-<pkgrel>-aarch64.pkg.tar.zst
#        - /usr/lib/modules/<kver>/...
#        - /usr/lib/headless-phone/boot/<kver>/{boot.img, ..., boot-manifest.json, SHA256SUMS.txt}
#        - pre_remove invokes `/usr/bin/boot-ctl check-removable <kver>`
#   2. headless-phone-kernel-<device>-<pkgver>-<pkgrel>-aarch64.pkg.tar.zst (metapackage)
#        - depend = headless-phone-kernel-<device>-<kver_pkg>=<pkgver>-<pkgrel>
#        - post_install / post_upgrade invoke `/usr/bin/boot-ctl flash` (skipped in chroot/image builds)
#
# Because the metapackage depends on the latest versioned kernel package, `pacman -Syu`
# installs the new kernel alongside the running kernel without deleting the running
# `/usr/lib/modules/<running-kver>` before reboot; a PreTransaction ALPM hook guards
# kernel removal (`10-headless-phone-kernel-guard.hook`).
#
# Usage:
#   packages/kernel/build-arch-pkg.sh --device <codename> --boot-dir <dir> --version <ver> [--pkgrel <rel>] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

DEVICE=""
BOOT_DIR=""
VERSION=""
PKGREL=""
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/kernel/build-arch-pkg.sh --device <codename> --boot-dir <dir> --version <ver> [--pkgrel <rel>] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --boot-dir) BOOT_DIR="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
    --pkgrel) PKGREL="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown flag '$1'" >&2; exit 2 ;;
    *)
      if [[ -n "${OUT_DIR}" ]]; then
        echo "ERROR: unexpected extra argument '$1'" >&2; exit 2
      fi
      OUT_DIR="$1"; shift ;;
  esac
done

if [[ -z "${DEVICE}" || -z "${BOOT_DIR}" || -z "${VERSION}" ]]; then
  usage >&2
  exit 2
fi
if ! [[ "${DEVICE}" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; then
  echo "ERROR: invalid device codename '${DEVICE}'" >&2
  exit 2
fi
if [[ ! -d "${BOOT_DIR}" ]]; then
  echo "ERROR: --boot-dir does not exist: ${BOOT_DIR}" >&2
  exit 1
fi
if [[ ! -f "${BOOT_DIR}/boot-manifest.json" || ! -f "${BOOT_DIR}/SHA256SUMS.txt" ]]; then
  echo "ERROR: ${BOOT_DIR} must contain boot-manifest.json and SHA256SUMS.txt" >&2
  exit 1
fi

DEVICE_ENV="${REPO_ROOT}/devices/${DEVICE}/device.env"
if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi
# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

# Compute trusted device required boot partition set from device.env (matching boot-ctl).
_REQ_PARTS=("boot")
if [[ "${HAS_INIT_BOOT:-0}" == "1" ]]; then
  _REQ_PARTS+=("init_boot")
fi
if [[ -n "${HAS_VENDOR_BOOT:-}" ]]; then
  if [[ "${HAS_VENDOR_BOOT}" == "1" ]]; then
    _REQ_PARTS+=("vendor_boot")
  fi
elif [[ "${BOOT_HEADER_VERSION:-4}" -ge 3 ]]; then
  _REQ_PARTS+=("vendor_boot")
fi
if [[ "${HAS_VENDOR_KERNEL_BOOT:-0}" == "1" ]]; then
  _REQ_PARTS+=("vendor_kernel_boot")
fi
if [[ -n "${HAS_DTBO:-}" ]]; then
  if [[ "${HAS_DTBO}" == "1" ]]; then
    _REQ_PARTS+=("dtbo")
  fi
else
  _REQ_PARTS+=("dtbo")
fi
REQUIRED_BOOT_PARTITIONS="$(IFS=,; echo "${_REQ_PARTS[*]}")"

VER_ARGS=(sanitize-version "${VERSION}")
if [[ -n "${PKGREL}" ]]; then
  VER_ARGS+=(--pkgrel "${PKGREL}")
fi
read -r PKGVER RESOLVED_PKGREL < <(python3 "${REPO_ROOT}/packages/_arch_pkg.py" "${VER_ARGS[@]}")

# Verify inner SHA256SUMS.txt and extract kernel release + image list from boot-manifest.json.
(cd "${BOOT_DIR}" && sha256sum -c SHA256SUMS.txt >/dev/null)

MANIFEST_META="$(python3 - "${BOOT_DIR}/boot-manifest.json" "${DEVICE}" <<'PY'
import json, pathlib, re, sys

m = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
want_dev = sys.argv[2]
if m.get("schema_version") != 1:
    raise SystemExit("ERROR: unsupported boot-manifest.json schema_version")
if m.get("device") != want_dev:
    raise SystemExit(f"ERROR: boot-manifest.json device={m.get('device')!r} != {want_dev!r}")
kver = str(m.get("kernel_release") or "").strip()
if not kver or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", kver):
    raise SystemExit(f"ERROR: invalid kernel_release {kver!r}")
# Arch package names allow lowercase [a-z0-9@._+-] only.
kver_pkg = re.sub(r"[^a-z0-9.+-]+", "-", kver.lower()).strip("-")
imgs = [entry["file"] for entry in m.get("images") or []]
if not imgs:
    raise SystemExit("ERROR: boot-manifest.json contains no images")
print(kver)
print(kver_pkg)
print(" ".join(imgs))
PY
)"
KVER="$(printf '%s\n' "${MANIFEST_META}" | sed -n '1p')"
KVER_PKG="$(printf '%s\n' "${MANIFEST_META}" | sed -n '2p')"
IMG_FILES="$(printf '%s\n' "${MANIFEST_META}" | sed -n '3p')"

MOD_TAR="${BOOT_DIR}/modules-${KVER}.tar.zst"
if [[ ! -f "${MOD_TAR}" ]]; then
  echo "ERROR: missing modules archive: ${MOD_TAR}" >&2
  exit 1
fi

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/kernel-arch}"
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${REPO_ROOT}" log -1 --format=%ct 2>/dev/null || date +%s)}"
export TZ="UTC"
export LC_ALL="C"

WORK_DIR="$(mktemp -d /tmp/headless-kernel-arch-XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT

VER_PKG_NAME="headless-phone-kernel-${DEVICE}-${KVER_PKG}"
META_PKG_NAME="headless-phone-kernel-${DEVICE}"
FULL_VER="${PKGVER}-${RESOLVED_PKGREL}"

# ---- 1. Versioned kernel package ----
VER_ROOT="${WORK_DIR}/ver"
BOOT_DEST="${VER_ROOT}/usr/lib/headless-phone/boot/${KVER}"
install -d -m 0755 \
  "${VER_ROOT}/usr/lib/modules" \
  "${BOOT_DEST}" \
  "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}"

# Unpack modules strictly under /usr/lib/modules/<kver> (Arch symlinks /lib -> usr/lib).
MOD_TMP="${WORK_DIR}/mods"
mkdir -p "${MOD_TMP}"
tar --zstd -xf "${MOD_TAR}" -C "${MOD_TMP}"
if [[ -f "${MOD_TMP}/lib/modules/${KVER}/modules.dep" ]]; then
  mv "${MOD_TMP}/lib/modules/${KVER}" "${VER_ROOT}/usr/lib/modules/${KVER}"
elif [[ -f "${MOD_TMP}/usr/lib/modules/${KVER}/modules.dep" ]]; then
  mv "${MOD_TMP}/usr/lib/modules/${KVER}" "${VER_ROOT}/usr/lib/modules/${KVER}"
else
  echo "ERROR: ${MOD_TAR} does not contain lib/modules/${KVER}/modules.dep" >&2
  exit 1
fi

# Arch Linux's 60-depmod.hook (/usr/share/libalpm/scripts/depmod) runs `depmod`
# only when `modules.order` exists and otherwise deletes `modules.dep` and removes
# the directory (treating it as a kernel uninstall). Always ship `modules.order`
# so all-built-in, Kleaf, and verification kernels preserve `/usr/lib/modules/<kver>`.
if [[ ! -f "${VER_ROOT}/usr/lib/modules/${KVER}/modules.order" ]]; then
  : > "${VER_ROOT}/usr/lib/modules/${KVER}/modules.order"
  chmod 0644 "${VER_ROOT}/usr/lib/modules/${KVER}/modules.order"
fi

# Record canonical module-tree SHA-256 (full tree + .ko* binaries ignoring depmod indexes)
# so same-release installs/upgrades cannot silently overwrite an incompatible /usr/lib/modules/<kver>.
read -r MOD_TREE_SHA256 MOD_KO_SHA256 < <(
  python3 - "${VER_ROOT}/usr/lib/modules/${KVER}" <<'PY'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
h_all = hashlib.sha256()
h_ko = hashlib.sha256()
for p in sorted(root.rglob("*"), key=lambda x: x.relative_to(root).as_posix()):
    rel_s = p.relative_to(root).as_posix()
    rel = rel_s.encode("utf-8")
    is_ko = any(rel_s.endswith(suf) for suf in (".ko", ".ko.gz", ".ko.xz", ".ko.zst"))
    if p.is_symlink():
        entry = b"L\0" + rel + b"\0" + str(p.readlink()).encode("utf-8") + b"\0"
        h_all.update(entry)
        if is_ko:
            h_ko.update(entry)
    elif p.is_file():
        entry = b"F\0" + rel + b"\0" + hashlib.sha256(p.read_bytes()).hexdigest().encode("ascii") + b"\0"
        h_all.update(entry)
        if is_ko:
            h_ko.update(entry)
print(h_all.hexdigest(), h_ko.hexdigest())
PY
)
printf '%s\n' "${MOD_TREE_SHA256}" > "${BOOT_DEST}/modules.sha256"
printf '%s\n' "${MOD_KO_SHA256}" > "${BOOT_DEST}/modules-ko.sha256"
chmod 0644 "${BOOT_DEST}/modules.sha256" "${BOOT_DEST}/modules-ko.sha256"

# Stage boot images + boot-manifest.json + directory-local SHA256SUMS.txt.
install -m 0644 "${BOOT_DIR}/boot-manifest.json" "${BOOT_DEST}/boot-manifest.json"
read -ra IMG_ARR <<< "${IMG_FILES}"
for img in "${IMG_ARR[@]}"; do
  install -m 0644 "${BOOT_DIR}/${img}" "${BOOT_DEST}/${img}"
done
(
  cd "${BOOT_DEST}"
  LC_ALL=C sha256sum "${IMG_ARR[@]}" boot-manifest.json > SHA256SUMS.txt
)
chmod 0644 "${BOOT_DEST}/SHA256SUMS.txt"

cat > "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}/LICENSE" <<'EOF'
Linux kernel and headless-phone kernel patches.
License: GPL-2.0-only
Source: https://github.com/dbech/headless-phone
EOF
chmod 0644 "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}/LICENSE"

VER_INSTALL="${WORK_DIR}/${VER_PKG_NAME}.install"
cat > "${VER_INSTALL}" <<EOF
_is_chroot_or_skip() {
  if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ]; then
    return 0
  fi
  if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt --chroot >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

pre_remove() {
  # Hard transaction abort is enforced by /usr/share/libalpm/hooks/10-headless-phone-kernel-guard.hook
  # (PreTransaction + AbortOnFail). Keep pre_remove as an informational backstop.
  if _is_chroot_or_skip; then
    return 0
  fi
  if [ -x /usr/bin/boot-ctl ]; then
    /usr/bin/boot-ctl check-removable "${KVER}"
    return \$?
  fi
  return 0
}
EOF
chmod 0644 "${VER_INSTALL}"

VER_PKG="$(python3 "${REPO_ROOT}/packages/_arch_pkg.py" pack \
  --pkg-root "${VER_ROOT}" \
  --out-dir "${OUT_DIR}" \
  --pkgname "${VER_PKG_NAME}" \
  --pkgbase "${META_PKG_NAME}" \
  --pkgver "${PKGVER}" \
  --pkgrel "${RESOLVED_PKGREL}" \
  --arch "aarch64" \
  --pkgdesc "Linux kernel ${KVER} and Android boot images for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})" \
  --url "https://github.com/dbech/headless-phone" \
  --builddate "${SOURCE_DATE_EPOCH}" \
  --license "GPL-2.0-only" \
  --depend "headless-phone-system" \
  --depend "headless-phone-device-${DEVICE}" \
  --install-script "${VER_INSTALL}")"

# ---- 2. Device kernel metapackage (owns automatic boot-ctl activation) ----
META_ROOT="${WORK_DIR}/meta"
install -d -m 0755 "${META_ROOT}/usr/share/licenses/${META_PKG_NAME}"
cp "${VER_ROOT}/usr/share/licenses/${VER_PKG_NAME}/LICENSE" \
  "${META_ROOT}/usr/share/licenses/${META_PKG_NAME}/LICENSE"

# Running boot-ctl flash in the metapackage's post_install/post_upgrade ensures pacman
# unpacks ${VER_PKG_NAME} first and activates ONLY the metapackage's selected kernel once
# per upgrade transaction (retained older versioned kernel packages never double-flash).
META_INSTALL="${WORK_DIR}/${META_PKG_NAME}.install"
cat > "${META_INSTALL}" <<EOF
_is_chroot_or_skip() {
  if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ]; then
    return 0
  fi
  if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt --chroot >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

_clear_kernel_activation_pending() {
  if [ -f /var/lib/headless-phone/pacman-kernel-activation-pending.json ]; then
    python3 -c 'import os, pathlib; p = pathlib.Path("/var/lib/headless-phone/pacman-kernel-activation-pending.json"); p.unlink(missing_ok=True); dfd = os.open(str(p.parent), os.O_RDONLY); os.fsync(dfd); os.close(dfd)' 2>/dev/null || rm -f /var/lib/headless-phone/pacman-kernel-activation-pending.json
  fi
}

_flash_boot_images() {
  if _is_chroot_or_skip; then
    echo "[${META_PKG_NAME}] skipping raw boot partition flash inside chroot/image build" >&2
    return 0
  fi
  if [ ! -e /proc/cmdline ] || [ ! -d /sys/class/block ]; then
    echo "[${META_PKG_NAME}] skipping raw boot partition flash (no live /proc or /sys)" >&2
    return 0
  fi
  /usr/bin/boot-ctl flash \\
    --boot-dir "/usr/lib/headless-phone/boot/${KVER}" \\
    --skip-if-matching \\
    --record-pending-on-fail \\
    --touch-reboot-required \\
    --pkg-name "${VER_PKG_NAME}"
  rc=\$?
  if [ "\$rc" -eq 0 ]; then
    _clear_kernel_activation_pending
    if [ -f /var/run/reboot-required ]; then
      echo "[${META_PKG_NAME}] kernel ${KVER} staged; reboot to activate (sudo reboot)."
      echo "[${META_PKG_NAME}] After rebooting, inspect 'sudo boot-ctl status' and remove only old kernels approved by 'sudo boot-ctl check-removable <kver>' (e.g. 'sudo pacman -Rns headless-phone-kernel-${DEVICE}-<old-kver>')."
    fi
  elif [ "\$rc" -ne 0 ]; then
    if [ -f /var/lib/headless-phone/pending-flash.json ] && python3 -c 'import json, pathlib, sys; d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")); sys.exit(0 if isinstance(d, dict) and d.get("boot_dir") == sys.argv[2] else 1)' /var/lib/headless-phone/pending-flash.json "/usr/lib/headless-phone/boot/${KVER}" 2>/dev/null; then
      _clear_kernel_activation_pending
      echo "[${META_PKG_NAME}] ERROR: raw boot flash failed (rc=\$rc); kernel files remain installed and pending-flash.json was recorded." >&2
      echo "[${META_PKG_NAME}] Resolve the issue (e.g., charge battery or clear pending switch) and retry with: sudo boot-ctl flash --pending" >&2
    elif python3 -c '
import json, pathlib, re, sys
bdir, kver, req_str = sys.argv[1:4]
allowed_parts = {"boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"}
req_parts = {p for p in req_str.split(",") if p in allowed_parts}
state = pathlib.Path("/var/lib/headless-phone")
sums_p = pathlib.Path(bdir) / "SHA256SUMS.txt"
exp = None
if req_parts and sums_p.is_file() and not sums_p.is_symlink():
    sums = {}
    for line in sums_p.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*([0-9a-fA-F]{64})\s+\*?([^\s/]+)\s*$", line)
        if m:
            sums[m.group(2)] = m.group(1).lower()
    man_p = pathlib.Path(bdir) / "boot-manifest.json"
    if man_p.is_file() and not man_p.is_symlink():
        man = json.loads(man_p.read_text(encoding="utf-8"))
        if isinstance(man, dict) and isinstance(man.get("images"), list):
            tmp = {}
            ok = True
            for i in man["images"]:
                if not isinstance(i, dict):
                    ok = False
                    break
                p_name = i.get("partition")
                f_name = i.get("file")
                if (
                    not isinstance(p_name, str)
                    or p_name not in allowed_parts
                    or p_name in tmp
                    or not isinstance(f_name, str)
                    or f_name not in sums
                ):
                    ok = False
                    break
                tmp[p_name] = sums[f_name]
            if ok and set(tmp.keys()) == req_parts:
                exp = tmp
if exp:
    for fn, statuses in (("last-update.json", ("flashed", "switched")), ("pending-update.json", ("switched",))):
        p = state / fn
        if p.is_file() and not p.is_symlink():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("status") in statuses and d.get("to_kver") == kver and d.get("boot_dir") == bdir and isinstance(d.get("target_hashes"), dict):
                norm = {str(k): str(v).lower() for k, v in d["target_hashes"].items()}
                if norm == exp:
                    sys.exit(0)
sys.exit(1)
' "/usr/lib/headless-phone/boot/${KVER}" "${KVER}" "${REQUIRED_BOOT_PARTITIONS}" 2>/dev/null; then
      echo "[${META_PKG_NAME}] WARNING: raw boot flash for ${KVER} already succeeded, but post-flash bookkeeping failed (rc=\$rc)." >&2
      echo "[${META_PKG_NAME}] Inspect 'sudo boot-ctl status' and resolve disk space/permissions before rebooting — do NOT re-flash." >&2
    else
      echo "[${META_PKG_NAME}] ERROR: raw boot flash failed (rc=\$rc) and pending-flash.json could not be recorded for ${KVER}." >&2
      echo "[${META_PKG_NAME}] Resolve the issue (e.g., free disk space / charge battery) and retry manually with: sudo boot-ctl flash --boot-dir \"/usr/lib/headless-phone/boot/${KVER}\"" >&2
    fi
  fi
  return "\$rc"
}

post_install() {
  _flash_boot_images
}

post_upgrade() {
  _flash_boot_images
}
EOF
chmod 0644 "${META_INSTALL}"

META_PKG="$(python3 "${REPO_ROOT}/packages/_arch_pkg.py" pack \
  --pkg-root "${META_ROOT}" \
  --out-dir "${OUT_DIR}" \
  --pkgname "${META_PKG_NAME}" \
  --pkgbase "${META_PKG_NAME}" \
  --pkgver "${PKGVER}" \
  --pkgrel "${RESOLVED_PKGREL}" \
  --arch "aarch64" \
  --pkgdesc "Latest Linux kernel metapackage for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})" \
  --url "https://github.com/dbech/headless-phone" \
  --builddate "${SOURCE_DATE_EPOCH}" \
  --license "GPL-2.0-only" \
  --depend "${VER_PKG_NAME}=${FULL_VER}" \
  --install-script "${META_INSTALL}")"

echo "=== Built ${VER_PKG} ($(stat -c%s "${VER_PKG}") bytes) ==="
echo "=== Built ${META_PKG} ($(stat -c%s "${META_PKG}") bytes) ==="
sha256sum "${VER_PKG}" "${META_PKG}"
