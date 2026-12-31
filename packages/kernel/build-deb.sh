#!/usr/bin/env bash
# Build versioned + metapackage Debian arm64 kernel packages (.deb) from an
# `initramfs/build.sh` boot output directory (`out/<device>/boot/`):
#
#   1. headless-phone-kernel-<device>-<kver_pkg>_<version>_arm64.deb
#        - /usr/lib/modules/<kver>/... (Debian 13 usrmerge)
#        - /usr/lib/headless-phone/boot/<kver>/{boot.img, ..., boot-manifest.json, SHA256SUMS.txt}
#        - preinst verifies same-release module identity before unpack
#        - prerm invokes `/usr/sbin/boot-ctl check-removable <kver>`
#   2. headless-phone-kernel-<device>_<version>_arm64.deb (metapackage)
#        - Depends: headless-phone-kernel-<device>-<kver_pkg> (= <version>)
#        - postinst invokes `/usr/sbin/boot-ctl flash` (skips inside chroot/image builds)
#
# Usage:
#   packages/kernel/build-deb.sh --device <codename> --boot-dir <dir> --version <deb-version> [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=../_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

DEVICE=""
BOOT_DIR=""
VERSION=""
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/kernel/build-deb.sh --device <codename> --boot-dir <dir> --version <ver> [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --boot-dir) BOOT_DIR="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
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
pkg_validate_device_codename "${DEVICE}"
pkg_validate_deb_version "${VERSION}"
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

pkg_unset_device_env
# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

pkg_kernel_required_boot_partitions
pkg_kernel_parse_manifest "${BOOT_DIR}" "${DEVICE}"

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/kernel}"
pkg_init_env "${REPO_ROOT}" "headless-kernel-deb"

VER_PKG_NAME="headless-phone-kernel-${DEVICE}-${KVER_PKG}"
META_PKG_NAME="headless-phone-kernel-${DEVICE}"

# ---- 1. Versioned kernel package ----
VER_ROOT="${WORK_DIR}/ver"
BOOT_DEST="${VER_ROOT}/usr/lib/headless-phone/boot/${KVER}"
install -d -m 0755 \
  "${VER_ROOT}/DEBIAN" \
  "${VER_ROOT}/usr/lib/modules" \
  "${BOOT_DEST}" \
  "${VER_ROOT}/usr/share/doc/${VER_PKG_NAME}"

pkg_kernel_stage_modules_and_boot debian "${BOOT_DIR}" "${VER_ROOT}" "${WORK_DIR}"

cat > "${VER_ROOT}/usr/share/doc/${VER_PKG_NAME}/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: headless-phone
Source: https://github.com/dbech/headless-phone

Files: *
Copyright: Linux kernel and headless-phone contributors
License: GPL-2.0-only
EOF
chmod 0644 "${VER_ROOT}/usr/share/doc/${VER_PKG_NAME}/copyright"

cat > "${VER_ROOT}/DEBIAN/preinst" <<EOF
#!/bin/sh
set -e
if [ "\$1" = "install" ] || [ "\$1" = "upgrade" ]; then
  if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" != "1" ] && { ! command -v ischroot >/dev/null 2>&1 || ! ischroot; }; then
    MOD_STAMP="/usr/lib/headless-phone/boot/${KVER}/modules.sha256"
    OLD_SHA=""
    if [ -f "\$MOD_STAMP" ]; then
      OLD_SHA="\$(tr -d ' \t\r\n' < "\$MOD_STAMP")"
    fi
    if [ -n "\$OLD_SHA" ]; then
      if [ "\$OLD_SHA" != "${MOD_TREE_SHA256}" ]; then
        echo "[${VER_PKG_NAME}] ERROR: refusing in-place upgrade for unchanged kernel release ${KVER} with different module tree (installed=\${OLD_SHA}, incoming=${MOD_TREE_SHA256}); changed kernel modules require a distinct kernel_release." >&2
        exit 1
      fi
    elif [ -d "/usr/lib/modules/${KVER}" ]; then
      # Missing or empty modules.sha256 (legacy <= v0.6.0 or truncated stamp): compare .ko*
      # binaries BEFORE dpkg unpacks over the running kernel.
      EXISTING_KO_SHA="\$(/usr/bin/python3 - "/usr/lib/modules/${KVER}" <<'PY'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
h = hashlib.sha256()
for p in sorted(root.rglob("*"), key=lambda x: x.relative_to(root).as_posix()):
    rel_s = p.relative_to(root).as_posix()
    if not any(rel_s.endswith(suf) for suf in (".ko", ".ko.gz", ".ko.xz", ".ko.zst")):
        continue
    rel = rel_s.encode("utf-8")
    if p.is_symlink():
        h.update(b"L\0" + rel + b"\0" + str(p.readlink()).encode("utf-8") + b"\0")
    elif p.is_file():
        h.update(b"F\0" + rel + b"\0" + hashlib.sha256(p.read_bytes()).hexdigest().encode("ascii") + b"\0")
print(h.hexdigest())
PY
)"
      if [ -n "\$EXISTING_KO_SHA" ] && [ "\$EXISTING_KO_SHA" != "${MOD_KO_SHA256}" ]; then
        echo "[${VER_PKG_NAME}] ERROR: refusing to overwrite existing unmanaged /usr/lib/modules/${KVER} with incompatible kernel modules (installed=\${EXISTING_KO_SHA}, incoming=${MOD_KO_SHA256}); migrate with --skip-kernel until a distinct kernel_release is available." >&2
        exit 1
      fi
    fi
  fi
fi
EOF
chmod 0755 "${VER_ROOT}/DEBIAN/preinst"

cat > "${VER_ROOT}/DEBIAN/prerm" <<EOF
#!/bin/sh
set -e
[ "\$1" = "remove" ] || exit 0
if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ] || { command -v ischroot >/dev/null 2>&1 && ischroot; }; then
  exit 0
fi
if [ -x /usr/sbin/boot-ctl ]; then
  /usr/sbin/boot-ctl check-removable "${KVER}"
fi
EOF
chmod 0755 "${VER_ROOT}/DEBIAN/prerm"

VER_INSTALLED_SIZE="$(du -sk "${VER_ROOT}" --exclude="${VER_ROOT}/DEBIAN" | awk '{print $1}')"

cat > "${VER_ROOT}/DEBIAN/control" <<EOF
Package: ${VER_PKG_NAME}
Source: headless-phone-kernel-${DEVICE}
Version: ${VERSION}
Architecture: arm64
Maintainer: headless-phone <apt@headless-phone.funnyhat.club>
Installed-Size: ${VER_INSTALLED_SIZE}
Depends: headless-phone-system (>= ${VERSION}), headless-phone-device-${DEVICE}
X-Headless-Modules-Sha256: ${MOD_TREE_SHA256}
Section: kernel
Priority: optional
Homepage: https://github.com/dbech/headless-phone
Description: Linux kernel ${KVER} and Android boot images for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})
 Installs /usr/lib/modules/${KVER} and verified Android boot partition images
 under /usr/lib/headless-phone/boot/${KVER}/, paired with
 headless-phone-kernel-${DEVICE} which activates the target A/B slot safely via
 boot-ctl during package configuration.
EOF
chmod 0644 "${VER_ROOT}/DEBIAN/control"

# ---- 2. Device kernel metapackage (owns automatic boot-ctl activation) ----
META_ROOT="${WORK_DIR}/meta"
install -d -m 0755 "${META_ROOT}/DEBIAN" "${META_ROOT}/usr/share/doc/${META_PKG_NAME}"
cp "${VER_ROOT}/usr/share/doc/${VER_PKG_NAME}/copyright" "${META_ROOT}/usr/share/doc/${META_PKG_NAME}/copyright"

# preinst snapshots pre-transaction boot-ctl journals so dpkg --configure -a retries
# recognize a subsequent operator rollback/fallback or already-completed flash instead
# of re-staging a rejected kernel.
cat > "${META_ROOT}/DEBIAN/preinst" <<EOF
#!/bin/sh
set -e
case "\$1" in
  install|upgrade)
    if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ] || { command -v ischroot >/dev/null 2>&1 && ischroot; }; then
      exit 0
    fi
    if [ ! -e /proc/cmdline ] || [ ! -d /sys/class/block ]; then
      exit 0
    fi
    python3 - "${DEVICE}" "${META_PKG_NAME}" "${VERSION}" "${KVER}" "/usr/lib/headless-phone/boot/${KVER}" <<'PY'
import hashlib, json, os, pathlib, sys
device, meta_pkg, version, kver, boot_dir = sys.argv[1:6]
state = pathlib.Path("/var/lib/headless-phone")
state.mkdir(parents=True, exist_ok=True)
def sha_or_empty(p: pathlib.Path) -> str:
    try:
        p.lstat()
    except FileNotFoundError:
        return ""
    if not p.is_file() or p.is_symlink():
        raise SystemExit(f"[{meta_pkg}] ERROR: unexpected non-regular file at {p}")
    return hashlib.sha256(p.read_bytes()).hexdigest()
dst = state / "dpkg-kernel-activation-pending.json"
tmp = state / f".dpkg-kernel-activation-pending.{os.getpid()}.tmp"
payload = (json.dumps({
    "device": device,
    "meta_pkg": meta_pkg,
    "version": version,
    "kver": kver,
    "boot_dir": boot_dir,
    "pre_last_update_sha256": sha_or_empty(state / "last-update.json"),
    "pre_pending_update_sha256": sha_or_empty(state / "pending-update.json"),
}, indent=2, sort_keys=True) + "\n").encode("utf-8")
try:
    with tmp.open("wb") as fh:
        fh.write(payload)
        fh.flush()
        os.chmod(tmp, 0o644)
        os.fsync(fh.fileno())
    os.replace(tmp, dst)
    dfd = os.open(str(state), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
except BaseException:
    tmp.unlink(missing_ok=True)
    raise
PY
    ;;
esac
EOF
chmod 0755 "${META_ROOT}/DEBIAN/preinst"

cat > "${META_ROOT}/DEBIAN/postinst" <<EOF
#!/bin/sh
set -e
if [ "\$1" = "configure" ]; then
  if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ] || { command -v ischroot >/dev/null 2>&1 && ischroot; }; then
    echo "[${META_PKG_NAME}] skipping raw boot partition flash inside chroot/image build" >&2
    exit 0
  fi
  if [ ! -e /proc/cmdline ] || [ ! -d /sys/class/block ]; then
    echo "[${META_PKG_NAME}] skipping raw boot partition flash (no live /proc or /sys)" >&2
    exit 0
  fi
  HELPER="/usr/lib/headless-phone/headless_migrate_common.py"
  ACT_STATE="flash"
  if [ -e /var/lib/headless-phone/dpkg-kernel-activation-pending.json ] || [ -L /var/lib/headless-phone/dpkg-kernel-activation-pending.json ]; then
    ACT_STATE="\$(/usr/bin/python3 "\$HELPER" check-dpkg-kernel \\
      --device "${DEVICE}" \\
      --meta-pkg "${META_PKG_NAME}" \\
      --version "${VERSION}" \\
      --kver "${KVER}" \\
      --boot-dir "/usr/lib/headless-phone/boot/${KVER}" \\
      --required-parts "${REQUIRED_BOOT_PARTITIONS}")"
  fi
  _clear_dpkg_kernel_marker() {
    /usr/bin/python3 "\$HELPER" clear-dpkg-kernel-marker --meta-pkg "${META_PKG_NAME}" --version "${VERSION}" || true
  }
  case "\$ACT_STATE" in
    rolled-back)
      echo "[${META_PKG_NAME}] NOTE: subsequent boot-ctl rollback/fallback detected; leaving rolled-back kernel active without re-flashing ${KVER}." >&2
      _clear_dpkg_kernel_marker
      exit 0
      ;;
    already-activated|already-activated-reboot)
      echo "[${META_PKG_NAME}] NOTE: kernel ${KVER} was already activated during this package transaction; completing package configuration without re-flashing." >&2
      /usr/sbin/boot-ctl sync-apt-pins
      if [ "\$ACT_STATE" = "already-activated-reboot" ]; then
        /usr/bin/python3 "\$HELPER" touch-reboot-required --pkg-name "${VER_PKG_NAME}"
      fi
      _clear_dpkg_kernel_marker
      exit 0
      ;;
  esac
  /usr/sbin/boot-ctl flash \\
    --boot-dir "/usr/lib/headless-phone/boot/${KVER}" \\
    --skip-if-matching \\
    --touch-reboot-required \\
    --pkg-name "${VER_PKG_NAME}"
  _clear_dpkg_kernel_marker
fi
EOF
chmod 0755 "${META_ROOT}/DEBIAN/postinst"

# Keep DEBIAN/postrm self-contained (headless-phone-system may be absent during purge).
cat > "${META_ROOT}/DEBIAN/postrm" <<EOF
#!/bin/sh
set -e
case "\$1" in
  abort-install|abort-upgrade|remove|purge)
    if [ -f /var/lib/headless-phone/dpkg-kernel-activation-pending.json ]; then
      python3 - "${META_PKG_NAME}" "${VERSION}" <<'PY' 2>/dev/null || true
import hashlib, json, os, pathlib, sys
meta_pkg, version = sys.argv[1], sys.argv[2]
state = pathlib.Path("/var/lib/headless-phone")
p = state / "dpkg-kernel-activation-pending.json"
def sha_or_empty(fp: pathlib.Path) -> str:
    try:
        fp.lstat()
    except FileNotFoundError:
        return ""
    if not fp.is_file() or fp.is_symlink():
        return "NONREG"
    return hashlib.sha256(fp.read_bytes()).hexdigest()
if p.is_file() and not p.is_symlink():
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        d = None
    if (
        isinstance(d, dict)
        and d.get("meta_pkg") == meta_pkg
        and d.get("version") == version
        and sha_or_empty(state / "last-update.json") == d.get("pre_last_update_sha256")
        and sha_or_empty(state / "pending-update.json") == d.get("pre_pending_update_sha256")
    ):
        p.unlink(missing_ok=True)
        dfd = os.open(str(state), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
PY
    fi
    ;;
esac
EOF
chmod 0755 "${META_ROOT}/DEBIAN/postrm"

META_INSTALLED_SIZE="$(du -sk "${META_ROOT}" --exclude="${META_ROOT}/DEBIAN" | awk '{print $1}')"

cat > "${META_ROOT}/DEBIAN/control" <<EOF
Package: ${META_PKG_NAME}
Source: headless-phone-kernel-${DEVICE}
Version: ${VERSION}
Architecture: arm64
Maintainer: headless-phone <apt@headless-phone.funnyhat.club>
Installed-Size: ${META_INSTALLED_SIZE}
Depends: ${VER_PKG_NAME} (= ${VERSION})
Section: kernel
Priority: optional
Homepage: https://github.com/dbech/headless-phone
Description: Latest Linux kernel metapackage for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})
 Tracks the current versioned headless-phone kernel package for
 ${DEVICE_NAME:-${DEVICE}} while keeping previous kernel modules installed
 until safe to autoremove after reboot.
EOF
chmod 0644 "${META_ROOT}/DEBIAN/control"

VER_DEB="${OUT_DIR}/${VER_PKG_NAME}_${VERSION}_arm64.deb"
META_DEB="${OUT_DIR}/${META_PKG_NAME}_${VERSION}_arm64.deb"
pkg_pack_deb "${VER_ROOT}" "${VER_DEB}"
pkg_pack_deb "${META_ROOT}" "${META_DEB}"

echo "=== Built ${VER_DEB} ($(stat -c%s "${VER_DEB}") bytes) ==="
echo "=== Built ${META_DEB} ($(stat -c%s "${META_DEB}") bytes) ==="
sha256sum "${VER_DEB}" "${META_DEB}"
