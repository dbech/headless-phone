#!/usr/bin/env bash
# Build a per-device `headless-phone-device-<codename>` Debian arm64 package (.deb)
# containing device metadata (/etc/headless-phone/{device,device.conf,bootctrl.conf,
# vendor.conf}), modprobe/device overlay rules (/usr/lib/...), and compiled
# pure-bionic accelerator workers/shims (/usr/lib/headless-phone/<subsys>/).
#
# Usage:
#   packages/device/build-deb.sh --device <codename> --version <deb-version> \
#     [--runtime-root <dir>] [--skip-runtimes] [--topology-bin <path>] \
#     [--topology-source-out <path>] [--skip-topology] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=../_pkg_common.sh
source "${REPO_ROOT}/packages/_pkg_common.sh"

DEVICE=""
VERSION=""
RUNTIME_ROOT=""
SKIP_RUNTIMES="0"
TOPOLOGY_BIN=""
TOPOLOGY_SOURCE_OUT=""
SKIP_TOPOLOGY="0"
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/device/build-deb.sh --device <codename> --version <ver> [--runtime-root <dir>] [--skip-runtimes] [--topology-bin <path>] [--topology-source-out <path>] [--skip-topology] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
    --runtime-root) RUNTIME_ROOT="${2:-}"; shift 2 ;;
    --skip-runtimes) SKIP_RUNTIMES="1"; shift ;;
    --topology-bin) TOPOLOGY_BIN="${2:-}"; shift 2 ;;
    --topology-source-out) TOPOLOGY_SOURCE_OUT="${2:-}"; shift 2 ;;
    --skip-topology) SKIP_TOPOLOGY="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown flag '$1'" >&2; exit 2 ;;
    *)
      if [[ -n "${OUT_DIR}" ]]; then
        echo "ERROR: unexpected extra argument '$1'" >&2; exit 2
      fi
      OUT_DIR="$1"; shift ;;
  esac
done

if [[ -z "${DEVICE}" || -z "${VERSION}" ]]; then
  usage >&2
  exit 2
fi
pkg_validate_device_codename "${DEVICE}"
pkg_validate_deb_version "${VERSION}"

DEVICE_DIR="${REPO_ROOT}/devices/${DEVICE}"
DEVICE_ENV="${DEVICE_DIR}/device.env"
if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

pkg_unset_device_env
# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/device}"
pkg_init_env "${REPO_ROOT}" "headless-device-deb"

PKG_NAME="headless-phone-device-${DEVICE}"
PKG_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${PKG_ROOT}/DEBIAN" \
  "${PKG_ROOT}/etc/headless-phone" \
  "${PKG_ROOT}/usr/lib/headless-phone" \
  "${PKG_ROOT}/usr/share/doc/${PKG_NAME}"

# 1-4. Device metadata, deferred modprobe blacklist, device overlay, topology, and bionic runtimes.
pkg_stage_device_metadata debian "${REPO_ROOT}" "${DEVICE}" "${PKG_ROOT}"
pkg_stage_device_modprobe "${DEVICE}" "${PKG_ROOT}"
pkg_stage_device_overlays debian "${DEVICE_DIR}" "${PKG_ROOT}"
if [[ -n "${DEBIAN_ENABLE_SERVICES:-}" ]]; then
  for svc in ${DEBIAN_ENABLE_SERVICES}; do
    DEVICE_SERVICES+=("${svc}")
  done
fi
DEDUP_SERVICES=()
if (( ${#DEVICE_SERVICES[@]} )); then
  mapfile -t DEDUP_SERVICES < <(printf '%s\n' "${DEVICE_SERVICES[@]}" | LC_ALL=C sort -u)
fi
pkg_stage_device_topology "${REPO_ROOT}" "${DEVICE}" "${PKG_ROOT}" "${WORK_DIR}" \
  "${TOPOLOGY_BIN}" "${TOPOLOGY_SOURCE_OUT}" "${SKIP_TOPOLOGY}"
pkg_select_device_runtimes
pkg_stage_device_runtimes "${REPO_ROOT}" "${PKG_ROOT}" "${WORK_DIR}" "${RUNTIME_ROOT}"

cat > "${PKG_ROOT}/usr/share/doc/${PKG_NAME}/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: headless-phone
Source: https://github.com/dbech/headless-phone

Files: *
Copyright: headless-phone contributors
License: AGPL-3.0-only
EOF
chmod 0644 "${PKG_ROOT}/usr/share/doc/${PKG_NAME}/copyright"

# 5. DEBIAN metadata & maintainer scripts
DEVICE_CONFFILES=(
  "/etc/headless-phone/device"
  "/etc/headless-phone/device.conf"
  "/etc/headless-phone/bootctrl.conf"
  "/etc/headless-phone/vendor.conf"
)
printf '%s\n' "${DEVICE_CONFFILES[@]}" "${EXTRA_CONFFILES[@]}" | LC_ALL=C sort -u > "${PKG_ROOT}/DEBIAN/conffiles"
chmod 0644 "${PKG_ROOT}/DEBIAN/conffiles"

DEVICE_INCOMING_B64="$(pkg_encode_conffiles_b64 "${PKG_ROOT}" "${DEVICE_CONFFILES[@]}")"
DEVICE_INCOMING_NO_BOOTCTRL_B64="$(pkg_encode_conffiles_b64 "${PKG_ROOT}" \
  "/etc/headless-phone/device" \
  "/etc/headless-phone/device.conf" \
  "/etc/headless-phone/vendor.conf")"
DEVICE_BOOTCTRL_BACKEND="${BOOTCTRL_BACKEND:-none}"

_emit_bootctrl_sentinel_restore() {
  local mode="$1" dev_expr="$2" indent="$3"
  printf '%s/usr/bin/python3 - %s <<'\''PY'\''\n' "${indent}" "${dev_expr}"
  printf 'import os, pathlib, sys\ndev = sys.argv[1]\nmode = "%s"\n' "${mode}"
  cat <<'EOF_PY'
root = pathlib.Path(os.environ.get("HEADLESS_PKG_ROOT") or "/")
state = root / "var/lib/headless-phone"
sentinel = state / f"preserve-bootctrl-none-{dev}.conf"
def fsync_dir(d):
    try:
        dfd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)
def write_atomic(dst, data, mode_bits):
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.chmod(tmp, mode_bits)
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
        fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
if sentinel.is_file() and not sentinel.is_symlink():
    preserved = sentinel.read_bytes()
    cfg = root / "etc/headless-phone/bootctrl.conf"
    if cfg.is_file() and not cfg.is_symlink():
        cur = cfg.read_bytes()
        backend = ""
        for line in cur.decode("utf-8", errors="replace").splitlines():
            s = line.split("#", 1)[0].strip()
            if "=" in s:
                k, v = s.split("=", 1)
                if k.strip() == "BOOTCTRL_BACKEND":
                    backend = v.strip().strip("\"'").lower()
        if backend != "none":
            if mode == "postinst":
                dist = root / "etc/headless-phone/bootctrl.conf.dpkg-dist"
                if not dist.is_symlink():
                    write_atomic(dist, cur, 0o644)
            write_atomic(cfg, preserved, 0o644)
            if mode == "postinst":
                print(
                    f"[headless-phone-device-{dev}] NOTE: preserved existing BOOTCTRL_BACKEND=none in "
                    "/etc/headless-phone/bootctrl.conf across upgrade (new devinfo config saved to "
                    "/etc/headless-phone/bootctrl.conf.dpkg-dist). Align both A/B bootloader slots first, "
                    "then adopt it to enable automatic devinfo boot-success marking.",
                    file=sys.stderr,
                )
    sentinel.unlink(missing_ok=True)
    fsync_dir(state)
PY
EOF_PY
}

{
  cat <<EOF
#!/bin/sh
set -e
INCOMING_B64='${DEVICE_INCOMING_B64}'
INCOMING_NO_BOOTCTRL_B64='${DEVICE_INCOMING_NO_BOOTCTRL_B64}'
case "\$1" in
  install|upgrade)
    if [ "${DEVICE_BOOTCTRL_BACKEND}" = "devinfo" ]; then
      /usr/bin/python3 - "${DEVICE}" <<'PY'
import os, pathlib, sys
dev = sys.argv[1]
root = pathlib.Path(os.environ.get("HEADLESS_PKG_ROOT") or "/")
cfg = root / "etc/headless-phone/bootctrl.conf"
if cfg.is_file() and not cfg.is_symlink():
    raw = cfg.read_bytes()
    backend = ""
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.split("#", 1)[0].strip()
        if "=" in s:
            k, v = s.split("=", 1)
            if k.strip() == "BOOTCTRL_BACKEND":
                backend = v.strip().strip("\"'").lower()
    if backend == "none":
        state = root / "var/lib/headless-phone"
        state.mkdir(parents=True, exist_ok=True)
        sentinel = state / f"preserve-bootctrl-none-{dev}.conf"
        if not sentinel.is_symlink():
            tmp = state / f".preserve-bootctrl-none-{dev}.{os.getpid()}.tmp"
            try:
                with tmp.open("wb") as fh:
                    fh.write(raw)
                    fh.flush()
                    os.chmod(tmp, 0o600)
                    os.fsync(fh.fileno())
                os.replace(tmp, sentinel)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            try:
                dfd = os.open(str(state), os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
PY
      if [ -f "\${HEADLESS_PKG_ROOT:-}/var/lib/headless-phone/preserve-bootctrl-none-${DEVICE}.conf" ] && [ ! -L "\${HEADLESS_PKG_ROOT:-}/var/lib/headless-phone/preserve-bootctrl-none-${DEVICE}.conf" ]; then
        INCOMING_B64="\${INCOMING_NO_BOOTCTRL_B64}"
      fi
    fi
    if [ -z "\${HEADLESS_PKG_ROOT:-}" ] && [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase preinst-device --incoming-b64 "\${INCOMING_B64}"
EOF
  pkg_emit_deb_conffile_preinst_fallback device "${DEVICE_CONFFILES[@]}"
  cat <<'EOF'
    ;;
esac
EOF
} > "${PKG_ROOT}/DEBIAN/preinst"
chmod 0755 "${PKG_ROOT}/DEBIAN/preinst"

ENABLE_LIST="${DEDUP_SERVICES[*]:-}"
DISABLE_LIST="${DISABLE_SERVICES:-}"

{
  cat <<EOF
#!/bin/sh
set -e
case "\$1" in
  configure)
    if [ "${DEVICE_BOOTCTRL_BACKEND}" = "devinfo" ]; then
EOF
  _emit_bootctrl_sentinel_restore postinst "\"${DEVICE}\"" "      "
  cat <<EOF
    fi
    if [ -z "\${HEADLESS_PKG_ROOT:-}" ] && [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase postinst-device --device "${DEVICE}"
    fi
    if [ -z "\${HEADLESS_PKG_ROOT:-}" ] && command -v systemctl >/dev/null 2>&1; then
      # Apply default enable/disable state only on initial install (preserve operator overrides such as opt-in rmtfs.service).
      if [ -z "\$2" ]; then
        for svc in ${ENABLE_LIST}; do
          systemctl enable "\$svc" >/dev/null 2>&1 || true
        done
        for svc in ${DISABLE_LIST}; do
          systemctl disable "\$svc" >/dev/null 2>&1 || true
        done
      fi
      if [ -d /run/systemd/system ] && { ! command -v ischroot >/dev/null 2>&1 || ! ischroot; }; then
        systemctl daemon-reload || true
      fi
    fi
    ;;
esac
EOF
} > "${PKG_ROOT}/DEBIAN/postinst"
chmod 0755 "${PKG_ROOT}/DEBIAN/postinst"

{
  printf '#!/bin/sh\nset -e\nDEVICE="%s"\n' "${DEVICE}"
  cat <<'EOF'
case "$1" in
  abort-install|abort-upgrade)
EOF
  _emit_bootctrl_sentinel_restore abort '"${DEVICE}"' "    "
  cat <<'EOF'
    if [ -z "${HEADLESS_PKG_ROOT:-}" ] && [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase abort-device
EOF
  pkg_emit_deb_conffile_postrm_fallback device "${DEVICE_CONFFILES[@]}"
  cat <<'EOF'
    ;;
  remove|purge)
    for subsys in tpu lm vpu gxp camera gpu sensors gnss; do
      p="/usr/local/lib/headless-${subsys}"
      if [ -L "$p" ] && [ "$(readlink "$p")" = "/usr/lib/headless-phone/${subsys}" ]; then
        rm -f "$p"
      fi
    done
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1 && { ! command -v ischroot >/dev/null 2>&1 || ! ischroot; }; then
      systemctl daemon-reload || true
    fi
    ;;
esac
EOF
} > "${PKG_ROOT}/DEBIAN/postrm"
chmod 0755 "${PKG_ROOT}/DEBIAN/postrm"

# Compute Depends: headless-phone-system (= VERSION) + EXTRA_ROOTFS_PACKAGES
DEPENDS="headless-phone-system (= ${VERSION})"
if [[ -n "${EXTRA_ROOTFS_PACKAGES:-}" ]]; then
  for extra_pkg in ${EXTRA_ROOTFS_PACKAGES}; do
    DEPENDS="${DEPENDS}, ${extra_pkg}"
  done
fi

INSTALLED_SIZE="$(du -sk "${PKG_ROOT}" --exclude="${PKG_ROOT}/DEBIAN" | awk '{print $1}')"

cat > "${PKG_ROOT}/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Source: headless-phone
Version: ${VERSION}
Architecture: arm64
Maintainer: headless-phone <apt@headless-phone.funnyhat.club>
Installed-Size: ${INSTALLED_SIZE}
Depends: ${DEPENDS}
Provides: headless-phone-device
Conflicts: headless-phone-device
Replaces: headless-phone-device
Section: admin
Priority: optional
Homepage: https://github.com/dbech/headless-phone
Description: Device configuration and accelerator runtimes for ${DEVICE_NAME:-${DEVICE}} (${DEVICE})
 Provides device profile metadata (/etc/headless-phone/*.conf), vendor module
 blacklists, and pure-bionic hardware accelerator workers/shims for
 ${DEVICE_NAME:-${DEVICE}} (SoC: ${DEVICE_SOC:-unknown}).
EOF
chmod 0644 "${PKG_ROOT}/DEBIAN/control"

DEB_PATH="${OUT_DIR}/${PKG_NAME}_${VERSION}_arm64.deb"
pkg_pack_deb "${PKG_ROOT}" "${DEB_PATH}"

echo "=== Built ${DEB_PATH} ($(stat -c%s "${DEB_PATH}") bytes) ==="
sha256sum "${DEB_PATH}"
