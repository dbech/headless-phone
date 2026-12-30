#!/usr/bin/env bash
# Build a per-device `headless-phone-device-<codename>` Debian arm64 package (.deb)
# containing device metadata (/etc/headless-phone/{device,device.conf,bootctrl.conf,
# vendor.conf}), modprobe/device overlay rules (/usr/lib/...), and compiled
# pure-bionic accelerator workers/shims (/usr/lib/headless-phone/<subsys>/).
#
# Usage:
#   packages/device/build-deb.sh --device <codename> --version <deb-version> \
#     [--runtime-root <dir>] [--skip-runtimes] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

DEVICE=""
VERSION=""
RUNTIME_ROOT=""
SKIP_RUNTIMES="0"
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/device/build-deb.sh --device <codename> --version <ver> [--runtime-root <dir>] [--skip-runtimes] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
    --runtime-root) RUNTIME_ROOT="${2:-}"; shift 2 ;;
    --skip-runtimes) SKIP_RUNTIMES="1"; shift ;;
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
if ! [[ "${DEVICE}" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; then
  echo "ERROR: invalid device codename '${DEVICE}'" >&2
  exit 2
fi
if ! [[ "${VERSION}" =~ ^[0-9][A-Za-z0-9.+~:-]*$ ]]; then
  echo "ERROR: invalid Debian version '${VERSION}'" >&2
  exit 2
fi

DEVICE_DIR="${REPO_ROOT}/devices/${DEVICE}"
DEVICE_ENV="${DEVICE_DIR}/device.env"
if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/device}"
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${REPO_ROOT}" log -1 --format=%ct 2>/dev/null || date +%s)}"
export TZ="UTC"
export LC_ALL="C"

WORK_DIR="$(mktemp -d /tmp/headless-device-deb-XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT

PKG_NAME="headless-phone-device-${DEVICE}"
PKG_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${PKG_ROOT}/DEBIAN" \
  "${PKG_ROOT}/etc/headless-phone" \
  "${PKG_ROOT}/usr/lib/headless-phone" \
  "${PKG_ROOT}/usr/share/doc/${PKG_NAME}"

# 1. Generate device metadata files under /etc/headless-phone/
DEFAULT_HAS_VENDOR_BOOT="0"
if (( ${BOOT_HEADER_VERSION:-4} >= 3 )); then
  DEFAULT_HAS_VENDOR_BOOT="1"
fi
REQUIRES_VENDOR_BOOT_MODULES="0"
if [[ -f "${REPO_ROOT}/devices/${DEVICE}/modules.boot" ]] && grep -Eq '^[[:space:]]*[^#[:space:]]' "${REPO_ROOT}/devices/${DEVICE}/modules.boot"; then
  REQUIRES_VENDOR_BOOT_MODULES="1"
fi

printf '%s\n' "${DEVICE}" > "${PKG_ROOT}/etc/headless-phone/device"
{
  printf 'OS_DISTRO=debian\n'
  printf 'DEVICE_CODENAME=%s\n' "${DEVICE}"
  printf 'DEVICE_NAME=%s\n' "${DEVICE_NAME:-${DEVICE}}"
  printf 'DEVICE_SOC=%s\n' "${DEVICE_SOC:-unknown}"
  printf 'KERNEL_BACKEND=%s\n' "${KERNEL_BACKEND:-unknown}"
  printf 'IS_AB_DEVICE=%s\n' "${IS_AB_DEVICE:-1}"
  printf 'AVB_HASH_FOOTER=%s\n' "${AVB_HASH_FOOTER:-0}"
  printf 'BOOT_HEADER_VERSION=%s\n' "${BOOT_HEADER_VERSION:-4}"
  printf 'HAS_INIT_BOOT=%s\n' "${HAS_INIT_BOOT:-0}"
  printf 'HAS_VENDOR_BOOT=%s\n' "${HAS_VENDOR_BOOT:-${DEFAULT_HAS_VENDOR_BOOT}}"
  printf 'HAS_VENDOR_KERNEL_BOOT=%s\n' "${HAS_VENDOR_KERNEL_BOOT:-0}"
  printf 'HAS_DTBO=%s\n' "${HAS_DTBO:-1}"
  printf 'ROOTFS_PARTITION=%s\n' "${ROOTFS_PARTITION:-userdata}"
  printf 'ROOTFS_LABEL=%s\n' "${ROOTFS_LABEL:-headless-root}"
  printf 'REQUIRES_VENDOR_BOOT_MODULES=%s\n' "${REQUIRES_VENDOR_BOOT_MODULES}"
  printf 'REQUIRED_DTB_SYMBOLS=%s\n' "${REQUIRED_DTB_SYMBOLS:-}"
  printf 'CHARGE_LIMIT_ENABLED=%s\n' "${CHARGE_LIMIT_ENABLED:-1}"
} > "${PKG_ROOT}/etc/headless-phone/device.conf"
{
  printf 'BOOTCTRL_BACKEND=%s\n' "${BOOTCTRL_BACKEND:-none}"
  printf 'BOOT_DEVICE=%s\n' "${BOOT_DEVICE:-}"
  printf 'BOOTCTRL_ALLOW_BOOTLOADERS=%s\n' "${BOOTCTRL_ALLOW_BOOTLOADERS:-}"
  printf 'BOOTCTRL_ALLOW_ABL_SHA256=%s\n' "${BOOTCTRL_ALLOW_ABL_SHA256:-}"
  printf 'BOOTCTRL_ALLOW_XBL_SHA256=%s\n' "${BOOTCTRL_ALLOW_XBL_SHA256:-}"
  printf 'BOOTCTRL_ALLOW_SLOT_SWITCH=%s\n' "${BOOTCTRL_ALLOW_SLOT_SWITCH:-1}"
} > "${PKG_ROOT}/etc/headless-phone/bootctrl.conf"
{
  printf 'WIFI_MODULE=%s\n' "${WIFI_MODULE:-}"
  printf 'VENDOR_MODULES=%s\n' "${VENDOR_MODULES:-}"
  printf 'QCOM_FIRMWARE_SUBDIR=%s\n' "${QCOM_FIRMWARE_SUBDIR:-}"
  printf 'QCOM_AUDIOREACH_TPLG=%s\n' "${QCOM_AUDIOREACH_TPLG:-}"
  printf 'VENDOR_ALLOW_SLOT_FALLBACK=%s\n' "${VENDOR_ALLOW_SLOT_FALLBACK:-}"
} > "${PKG_ROOT}/etc/headless-phone/vendor.conf"
chmod 0644 "${PKG_ROOT}/etc/headless-phone/"*

# 2. Deferred vendor-firmware modprobe blacklist/options -> /usr/lib/modprobe.d/
if [[ -n "${VENDOR_BLACKLIST_MODULES:-}" || -n "${VENDOR_MODPROBE_OPTIONS:-}" ]]; then
  install -d -m 0755 "${PKG_ROOT}/usr/lib/modprobe.d"
  {
    printf '# Generated from devices/%s/device.env: defer /vendor firmware modules until mount-vendor.service.\n' "${DEVICE}"
    for mod in ${VENDOR_BLACKLIST_MODULES:-}; do
      printf 'blacklist %s\n' "${mod}"
    done
    if [[ -n "${VENDOR_MODPROBE_OPTIONS:-}" ]]; then
      printf '%s\n' "${VENDOR_MODPROBE_OPTIONS}"
    fi
  } > "${PKG_ROOT}/usr/lib/modprobe.d/90-headless-vendor-fw.conf"
  chmod 0644 "${PKG_ROOT}/usr/lib/modprobe.d/90-headless-vendor-fw.conf"
fi

# 3. Map optional devices/<codename>/overlay/ files cleanly into FHS
DEVICE_SERVICES=()
EXTRA_CONFFILES=()
DEVICE_OVERLAY="${DEVICE_DIR}/overlay"
if [[ -d "${DEVICE_OVERLAY}" ]]; then
  while IFS= read -r -d '' src; do
    rel="${src#"${DEVICE_OVERLAY}/"}"
    case "${rel}" in
      etc/modprobe.d/*)
        dst="${PKG_ROOT}/usr/lib/${rel#etc/}"
        ;;
      etc/systemd/system/*)
        dst="${PKG_ROOT}/usr/lib/${rel#etc/}"
        if [[ "${rel}" == etc/systemd/system/*.service && "${rel}" != *@.service ]] && grep -q '^\[Install\]' "${src}"; then
          DEVICE_SERVICES+=("${rel##*/}")
        fi
        ;;
      etc/udev/rules.d/*|etc/sysctl.d/*|etc/tmpfiles.d/*|etc/modules-load.d/*)
        dst="${PKG_ROOT}/usr/lib/${rel#etc/}"
        ;;
      etc/*)
        dst="${PKG_ROOT}/${rel}"
        EXTRA_CONFFILES+=("/${rel}")
        ;;
      usr/local/bin/*)
        dst="${PKG_ROOT}/usr/bin/${rel#usr/local/bin/}"
        ;;
      usr/local/sbin/*)
        dst="${PKG_ROOT}/usr/sbin/${rel#usr/local/sbin/}"
        ;;
      *)
        dst="${PKG_ROOT}/${rel}"
        ;;
    esac
    install -d -m 0755 "$(dirname "${dst}")"
    if [[ "${dst}" == "${PKG_ROOT}/usr/lib/systemd/system/"* ]]; then
      sed -e 's|/usr/local/sbin/|/usr/sbin/|g' -e 's|/usr/local/bin/|/usr/bin/|g' "${src}" > "${dst}"
      chmod 0644 "${dst}"
    elif [[ -x "${src}" ]]; then
      install -m 0755 "${src}" "${dst}"
    else
      install -m 0644 "${src}" "${dst}"
    fi
  done < <(find "${DEVICE_OVERLAY}" -type f -print0 | LC_ALL=C sort -z)
fi

# 4. Pure-bionic arm64 accelerator workers & shims -> /usr/lib/headless-phone/<subsys>/
accel=0 lga=0
case "${DEVICE_SOC:-}" in
  gs101) accel=1 ;;
  lga) accel=1 lga=1 ;;
esac

RUNTIMES=()
if [[ "${SKIP_RUNTIMES}" != "1" ]]; then
  for spec in "tpu:${accel}" "lm:${lga}" "vpu:${lga}" "gxp:${lga}" "camera:${accel}" "gpu:${accel}" "sensors:${accel}" "gnss:${accel}"; do
    rname="${spec%:*}"
    rvar="BUILD_${rname^^}_RUNTIME"
    enabled="${!rvar:-${spec#*:}}"
    if [[ "${enabled}" == "1" ]]; then
      RUNTIMES+=("${rname}")
    fi
  done
fi

for rname in "${RUNTIMES[@]}"; do
  dest_dir="${PKG_ROOT}/usr/lib/headless-phone/${rname}"
  install -d -m 0755 "${dest_dir}"
  if [[ -n "${RUNTIME_ROOT}" && -d "${RUNTIME_ROOT}/${rname}" ]]; then
    cp -a "${RUNTIME_ROOT}/${rname}/." "${dest_dir}/"
  else
    rstage="${WORK_DIR}/rt-${rname}"
    mkdir -p "${rstage}"
    bash "${REPO_ROOT}/tools/${rname}/build.sh" "${rstage}"
    cp -a "${rstage}/." "${dest_dir}/"
  fi
  find "${dest_dir}" -type d -exec chmod 0755 {} +
  find "${dest_dir}" -type f -exec chmod 0755 {} +
done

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
{
  printf '/etc/headless-phone/bootctrl.conf\n'
  printf '/etc/headless-phone/device\n'
  printf '/etc/headless-phone/device.conf\n'
  printf '/etc/headless-phone/vendor.conf\n'
  for cf in "${EXTRA_CONFFILES[@]}"; do
    printf '%s\n' "${cf}"
  done
} | LC_ALL=C sort -u > "${PKG_ROOT}/DEBIAN/conffiles"
chmod 0644 "${PKG_ROOT}/DEBIAN/conffiles"

DEVICE_INCOMING_B64="$(python3 - "${PKG_ROOT}" <<'PY'
import base64, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
data = {}
for rel in (
    "/etc/headless-phone/device",
    "/etc/headless-phone/device.conf",
    "/etc/headless-phone/bootctrl.conf",
    "/etc/headless-phone/vendor.conf",
):
    p = root / rel.lstrip("/")
    if p.is_file():
        data[rel] = base64.b64encode(p.read_bytes()).decode("ascii")
raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
print(base64.b64encode(raw).decode("ascii"))
PY
)"

DEVICE_INCOMING_NO_BOOTCTRL_B64="$(python3 - "${PKG_ROOT}" <<'PY'
import base64, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
data = {}
for rel in (
    "/etc/headless-phone/device",
    "/etc/headless-phone/device.conf",
    "/etc/headless-phone/vendor.conf",
):
    p = root / rel.lstrip("/")
    if p.is_file():
        data[rel] = base64.b64encode(p.read_bytes()).decode("ascii")
raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
print(base64.b64encode(raw).decode("ascii"))
PY
)"

DEVICE_BOOTCTRL_BACKEND="${BOOTCTRL_BACKEND:-none}"

cat > "${PKG_ROOT}/DEBIAN/preinst" <<EOF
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
            with tmp.open("wb") as fh:
                fh.write(raw)
                fh.flush()
                os.chmod(tmp, 0o600)
                os.fsync(fh.fileno())
            os.replace(tmp, sentinel)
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
    elif [ -z "\${HEADLESS_PKG_ROOT:-}" ] && { [ -f /var/lib/headless-phone/installed-system-manifest.json ] || [ -f /var/lib/headless-phone/installed-system-manifest.json.pre-apt ]; }; then
      # First-time <= v0.6.0 migration when dpkg unpacks headless-phone-device-<dev>
      # before headless-phone-system: preserve manifest, stash unmodified conffiles,
      # and atomically replace them in-place with incoming packaged contents so live
      # device configs are never absent on disk even across sudden power loss.
      /usr/bin/python3 - "\${INCOMING_B64}" <<'PY'
import base64, hashlib, json, os, pathlib, shutil, sys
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
incoming_raw = json.loads(base64.b64decode(sys.argv[1].encode("ascii")).decode("utf-8"))
incoming = {k: base64.b64decode(v.encode("ascii")) for k, v in incoming_raw.items()}
state = pathlib.Path("/var/lib/headless-phone")
orig = state / "installed-system-manifest.json"
pre = state / "installed-system-manifest.json.pre-apt"
if orig.is_file() and not pre.is_file():
    shutil.copy2(orig, pre)
known = {}
for name in ("installed-system-manifest.json", "installed-system-manifest.json.pre-apt"):
    p = state / name
    if p.is_file():
        try:
            for e in json.loads(p.read_text(encoding="utf-8")).get("files") or []:
                if isinstance(e, dict) and isinstance(e.get("path"), str) and isinstance(e.get("sha256"), str):
                    known.setdefault(e["path"], set()).add(e["sha256"].lower())
        except Exception:
            pass
manifest_path = state / "pre-apt-conffiles-device.json"
stash_dir = state / "pre-apt-conffiles" / "device"
saved = {}
if manifest_path.is_file():
    try:
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            saved = dict(loaded)
    except Exception:
        saved = {}
def bootctrl_backend(raw):
    val = ""
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.split("#", 1)[0].strip()
        if "=" in s:
            k, v = s.split("=", 1)
            if k.strip() == "BOOTCTRL_BACKEND":
                val = v.strip().strip("\"'").lower()
    return val
for cf in (
    "/etc/headless-phone/device",
    "/etc/headless-phone/device.conf",
    "/etc/headless-phone/bootctrl.conf",
    "/etc/headless-phone/vendor.conf",
):
    fp = pathlib.Path(cf)
    if not fp.is_file() or fp.is_symlink() or cf not in known or cf not in incoming:
        continue
    cur_bytes = fp.read_bytes()
    if hashlib.sha256(cur_bytes).hexdigest() not in known[cf]:
        continue
    new_bytes = incoming[cf]
    if cur_bytes == new_bytes:
        continue
    if (
        cf == "/etc/headless-phone/bootctrl.conf"
        and bootctrl_backend(cur_bytes) == "none"
        and bootctrl_backend(new_bytes) == "devinfo"
    ):
        continue
    orig_mode = fp.stat().st_mode & 0o777
    stash_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(stash_dir, 0o700)
    sname = cf.lstrip("/").replace("/", "__")
    stmp = stash_dir / f".{sname}.{os.getpid()}.tmp"
    shutil.copy2(fp, stmp)
    with stmp.open("rb") as fh:
        os.fsync(fh.fileno())
    os.replace(stmp, stash_dir / sname)
    fsync_dir(stash_dir)
    saved[cf] = {"stash": sname, "staged_sha256": hashlib.sha256(new_bytes).hexdigest()}
    mtmp = state / f".pre-apt-conffiles-device.{os.getpid()}.tmp"
    with mtmp.open("wb") as fh:
        fh.write((json.dumps(saved, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(mtmp, manifest_path)
    fsync_dir(state)
    ntmp = fp.parent / f".{fp.name}.{os.getpid()}.tmp"
    with ntmp.open("wb") as fh:
        fh.write(new_bytes)
        fh.flush()
        os.chmod(ntmp, orig_mode)
        os.fsync(fh.fileno())
    os.replace(ntmp, fp)
    fsync_dir(fp.parent)
PY
    fi
    ;;
esac
EOF
chmod 0755 "${PKG_ROOT}/DEBIAN/preinst"

ENABLE_LIST="${DEVICE_SERVICES[*]:-}"
DISABLE_LIST="${DISABLE_SERVICES:-}"

cat > "${PKG_ROOT}/DEBIAN/postinst" <<EOF
#!/bin/sh
set -e
case "\$1" in
  configure)
    if [ "${DEVICE_BOOTCTRL_BACKEND}" = "devinfo" ]; then
      /usr/bin/python3 - "${DEVICE}" <<'PY'
import os, pathlib, sys
dev = sys.argv[1]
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
def write_atomic(dst, data, mode):
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.chmod(tmp, mode)
        os.fsync(fh.fileno())
    os.replace(tmp, dst)
    fsync_dir(dst.parent)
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
            dist = root / "etc/headless-phone/bootctrl.conf.dpkg-dist"
            if not dist.is_symlink():
                write_atomic(dist, cur, 0o644)
            write_atomic(cfg, preserved, 0o644)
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
chmod 0755 "${PKG_ROOT}/DEBIAN/postinst"

{
  printf '#!/bin/sh\nset -e\nDEVICE="%s"\n' "${DEVICE}"
  cat <<'EOF'
case "$1" in
  abort-install|abort-upgrade)
    /usr/bin/python3 - "${DEVICE}" <<'PY'
import os, pathlib, sys
dev = sys.argv[1]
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
            tmp = cfg.parent / f".{cfg.name}.{os.getpid()}.tmp"
            with tmp.open("wb") as fh:
                fh.write(preserved)
                fh.flush()
                os.chmod(tmp, 0o644)
                os.fsync(fh.fileno())
            os.replace(tmp, cfg)
            fsync_dir(cfg.parent)
    sentinel.unlink(missing_ok=True)
    fsync_dir(state)
PY
    if [ -z "${HEADLESS_PKG_ROOT:-}" ] && [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase abort-device
    elif [ -z "${HEADLESS_PKG_ROOT:-}" ] && [ -f /var/lib/headless-phone/pre-apt-conffiles-device.json ]; then
      /usr/bin/python3 - <<'PY'
import hashlib, json, os, pathlib, shutil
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
state = pathlib.Path("/var/lib/headless-phone")
manifest_path = state / "pre-apt-conffiles-device.json"
stash_dir = state / "pre-apt-conffiles" / "device"
allowed = {
    "/etc/headless-phone/device",
    "/etc/headless-phone/device.conf",
    "/etc/headless-phone/bootctrl.conf",
    "/etc/headless-phone/vendor.conf",
}
try:
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
except Exception:
    saved = {}
if isinstance(saved, dict):
    for orig_abs, entry in saved.items():
        if orig_abs not in allowed:
            continue
        if isinstance(entry, str):
            sname, staged_sha = entry, None
        elif isinstance(entry, dict):
            sname = entry.get("stash")
            staged_sha = entry.get("staged_sha256")
        else:
            continue
        if not isinstance(sname, str) or "/" in sname or sname in ("", ".", ".."):
            continue
        sp = stash_dir / sname
        dp = pathlib.Path(orig_abs)
        if sp.is_file() and not sp.is_symlink():
            should_restore = (not dp.exists() and not dp.is_symlink()) or (
                isinstance(staged_sha, str)
                and dp.is_file()
                and not dp.is_symlink()
                and hashlib.sha256(dp.read_bytes()).hexdigest() == staged_sha.lower()
            )
            if should_restore:
                dp.parent.mkdir(parents=True, exist_ok=True)
                tmp = dp.parent / f".{dp.name}.{os.getpid()}.tmp"
                shutil.copy2(sp, tmp)
                with tmp.open("rb") as fh:
                    os.fsync(fh.fileno())
                os.replace(tmp, dp)
                fsync_dir(dp.parent)
            sp.unlink(missing_ok=True)
            fsync_dir(stash_dir)
manifest_path.unlink(missing_ok=True)
fsync_dir(state)
for d in (stash_dir, state / "pre-apt-conffiles"):
    try:
        d.rmdir()
    except OSError:
        pass
PY
    fi
    ;;
  remove|purge)
    for subsys in tpu lm vpu gxp camera gpu sensors gnss; do
      p="/usr/local/lib/headless-${subsys}"
      if [ -L "$p" ] && [ "$(readlink "$p")" = "/usr/lib/headless-phone/${subsys}" ]; then
        rm -f "$p"
      fi
    done
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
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

find "${PKG_ROOT}" -exec touch -h -d "@${SOURCE_DATE_EPOCH}" {} +

mkdir -p "${OUT_DIR}"
DEB_PATH="${OUT_DIR}/${PKG_NAME}_${VERSION}_arm64.deb"
TMP_DEB="${OUT_DIR}/.${PKG_NAME}_${VERSION}_arm64.deb.tmp"
dpkg-deb --root-owner-group --build -Zxz "${PKG_ROOT}" "${TMP_DEB}"
mv -f "${TMP_DEB}" "${DEB_PATH}"

echo "=== Built ${DEB_PATH} ($(stat -c%s "${DEB_PATH}") bytes) ==="
sha256sum "${DEB_PATH}"
