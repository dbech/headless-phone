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
if ! [[ "${DEVICE}" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; then
  echo "ERROR: invalid device codename '${DEVICE}'" >&2
  exit 2
fi
if ! [[ "${VERSION}" =~ ^[0-9][A-Za-z0-9.+~:-]*$ ]]; then
  echo "ERROR: invalid Debian version '${VERSION}'" >&2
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
# Debian package names allow lowercase [a-z0-9.+-] only.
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

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/kernel}"
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${REPO_ROOT}" log -1 --format=%ct 2>/dev/null || date +%s)}"
export TZ="UTC"
export LC_ALL="C"

WORK_DIR="$(mktemp -d /tmp/headless-kernel-deb-XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT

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

# Unpack modules into /usr/lib/modules/<kver> (Debian 13 usrmerge).
MOD_TMP="${WORK_DIR}/mods"
mkdir -p "${MOD_TMP}"
tar --zstd -xf "${MOD_TAR}" -C "${MOD_TMP}"
if [[ ! -f "${MOD_TMP}/lib/modules/${KVER}/modules.dep" ]]; then
  echo "ERROR: ${MOD_TAR} does not contain lib/modules/${KVER}/modules.dep" >&2
  exit 1
fi
mv "${MOD_TMP}/lib/modules/${KVER}" "${VER_ROOT}/usr/lib/modules/${KVER}"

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
    if [ -f "\$MOD_STAMP" ]; then
      OLD_SHA="\$(tr -d ' \t\r\n' < "\$MOD_STAMP")"
      if [ -n "\$OLD_SHA" ] && [ "\$OLD_SHA" != "${MOD_TREE_SHA256}" ]; then
        echo "[${VER_PKG_NAME}] ERROR: refusing in-place upgrade for unchanged kernel release ${KVER} with different module tree (installed=\${OLD_SHA}, incoming=${MOD_TREE_SHA256}); changed kernel modules require a distinct kernel_release." >&2
        exit 1
      fi
    elif [ -d "/usr/lib/modules/${KVER}" ]; then
      # Legacy unmanaged <= v0.6.0 installation lacks modules.sha256: compare .ko* binaries
      # (ignoring regenerated depmod indexes) BEFORE dpkg unpacks over the running kernel.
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
if [ "\$1" = "remove" ] || [ "\$1" = "purge" ]; then
  if [ "\${HEADLESS_SKIP_BOOT_FLASH:-0}" = "1" ] || { command -v ischroot >/dev/null 2>&1 && ischroot; }; then
    exit 0
  fi
  if [ -x /usr/sbin/boot-ctl ]; then
    /usr/sbin/boot-ctl check-removable "${KVER}"
  fi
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
Depends: headless-phone-system, headless-phone-device-${DEVICE}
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

# Running boot-ctl flash in the metapackage's postinst guarantees that dpkg configures
# ${VER_PKG_NAME} first and activates ONLY the metapackage's selected kernel once per
# upgrade transaction (retained older versioned kernel packages never double-flash).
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
  ACT_STATE="flash"
  if [ -e /var/lib/headless-phone/dpkg-kernel-activation-pending.json ] || [ -L /var/lib/headless-phone/dpkg-kernel-activation-pending.json ]; then
    ACT_STATE="\$(python3 - "${DEVICE}" "${META_PKG_NAME}" "${VERSION}" "${KVER}" "/usr/lib/headless-phone/boot/${KVER}" "${REQUIRED_BOOT_PARTITIONS}" <<'PY'
import hashlib, json, os, pathlib, re, sys
device, meta_pkg, version, kver, boot_dir, req_parts_str = sys.argv[1:7]
allowed_parts = {"boot", "init_boot", "vendor_boot", "vendor_kernel_boot", "dtbo"}
required_parts = {p for p in req_parts_str.split(",") if p in allowed_parts}
if not required_parts:
    raise SystemExit(f"[{meta_pkg}] ERROR: empty trusted required_boot_partitions for {device!r}")
state = pathlib.Path("/var/lib/headless-phone")
marker = state / "dpkg-kernel-activation-pending.json"
if marker.is_symlink() or not marker.is_file():
    raise SystemExit(f"[{meta_pkg}] ERROR: non-regular activation marker at {marker}")
def sha_or_empty(p: pathlib.Path) -> str:
    try:
        p.lstat()
    except FileNotFoundError:
        return ""
    if not p.is_file() or p.is_symlink():
        raise SystemExit(f"[{meta_pkg}] ERROR: unexpected non-regular file at {p}")
    return hashlib.sha256(p.read_bytes()).hexdigest()
try:
    data = json.loads(marker.read_text(encoding="utf-8"))
except Exception as exc:
    raise SystemExit(f"[{meta_pkg}] ERROR: unreadable {marker}: {exc}")
if not isinstance(data, dict):
    raise SystemExit(f"[{meta_pkg}] ERROR: invalid {marker} payload")
if data.get("device") != device or data.get("meta_pkg") != meta_pkg:
    raise SystemExit(
        f"[{meta_pkg}] ERROR: {marker} targets device={data.get('device')!r} meta_pkg={data.get('meta_pkg')!r}, "
        f"expected device={device!r} meta_pkg={meta_pkg!r}"
    )
m_ver = data.get("version")
m_kver = data.get("kver")
m_bdir = data.get("boot_dir")
if (
    not isinstance(m_ver, str)
    or not re.fullmatch(r"[0-9][A-Za-z0-9.+~:-]*", m_ver)
    or not isinstance(m_kver, str)
    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", m_kver)
    or not isinstance(m_bdir, str)
    or m_bdir != f"/usr/lib/headless-phone/boot/{m_kver}"
):
    raise SystemExit(
        f"[{meta_pkg}] ERROR: malformed activation marker fields in {marker} "
        f"(version={m_ver!r}, kver={m_kver!r}, boot_dir={m_bdir!r})"
    )
pre_last = data.get("pre_last_update_sha256")
pre_pend = data.get("pre_pending_update_sha256")
for name, val in (("pre_last_update_sha256", pre_last), ("pre_pending_update_sha256", pre_pend)):
    if not isinstance(val, str) or (val != "" and not re.fullmatch(r"[0-9a-f]{64}", val)):
        raise SystemExit(f"[{meta_pkg}] ERROR: invalid {name} in {marker}")
if m_ver != version or m_kver != kver or m_bdir != boot_dir:
    print("flash")
    raise SystemExit(0)

def _load_expected_hashes(bdir_str: str) -> dict[str, str] | None:
    bd = pathlib.Path(bdir_str)
    mp = bd / "boot-manifest.json"
    sp = bd / "SHA256SUMS.txt"
    if mp.is_symlink() or not mp.is_file() or sp.is_symlink() or not sp.is_file():
        return None
    try:
        mobj = json.loads(mp.read_text(encoding="utf-8"))
        sums: dict[str, str] = {}
        for ln in sp.read_text(encoding="utf-8").splitlines():
            parts = ln.strip().split()
            if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                sums[parts[1].lstrip("*")] = parts[0].lower()
        out: dict[str, str] = {}
        for ent in mobj.get("images") or []:
            if not isinstance(ent, dict):
                return None
            part = ent.get("partition")
            fname = ent.get("file")
            if (
                not isinstance(part, str)
                or part not in allowed_parts
                or part in out
                or not isinstance(fname, str)
                or fname not in sums
            ):
                return None
            out[part] = sums[fname]
        return out if set(out.keys()) == required_parts else None
    except Exception:
        return None

def _compare_identity(
    jobj: dict,
    kver_key: str,
    bdir_key: str,
    hashes_key: str,
    want_kver: str,
    want_bdir: str,
    exp_hashes: dict[str, str] | None,
) -> str:
    """Return 'match', 'mismatch', or 'indeterminate' without conflating malformed/unavailable evidence with mismatch."""
    kver_present = kver_key in jobj
    bdir_present = bdir_key in jobj
    hashes_present = hashes_key in jobj

    r_kver = jobj.get(kver_key) if kver_present else None
    if kver_present:
        if not isinstance(r_kver, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", r_kver):
            return "indeterminate"

    r_bdir = jobj.get(bdir_key) if bdir_present else None
    if bdir_present:
        if (
            not isinstance(r_bdir, str)
            or not r_bdir.startswith("/")
            or r_bdir.startswith("//")
            or r_bdir == "/"
            or r_bdir != r_bdir.strip()
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F or not ch.isprintable() for ch in r_bdir)
            or os.path.normpath(r_bdir) != r_bdir
        ):
            return "indeterminate"

    norm: dict[str, str] | None = None
    if hashes_present:
        rec_hashes = jobj[hashes_key]
        if not isinstance(rec_hashes, dict) or not rec_hashes:
            return "indeterminate"
        norm = {}
        for k, v in rec_hashes.items():
            if (
                not isinstance(k, str)
                or k not in allowed_parts
                or not isinstance(v, str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", v)
            ):
                return "indeterminate"
            norm[k] = v.lower()

    if norm is not None:
        if (
            set(norm.keys()) != required_parts
            or exp_hashes is None
            or set(exp_hashes.keys()) != required_parts
        ):
            return "indeterminate"
    if kver_present and r_kver != want_kver:
        return "mismatch"
    if norm is not None and exp_hashes is not None and norm != exp_hashes:
        return "mismatch"
    bdir_same: bool | None = None
    if bdir_present:
        if r_bdir == want_bdir:
            bdir_same = True
        else:
            try:
                res_r = pathlib.Path(r_bdir).resolve(strict=True)
                res_w = pathlib.Path(want_bdir).resolve(strict=True)
                bdir_same = (res_r == res_w) if (res_r.is_dir() and res_w.is_dir()) else None
            except (OSError, RuntimeError):
                bdir_same = None
    if (
        not kver_present
        or bdir_same is not True
        or norm is None
        or exp_hashes is None
        or set(exp_hashes.keys()) != required_parts
    ):
        return "indeterminate"
    return "match"

def _current_boot_id() -> str | None:
    try:
        return pathlib.Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None

last_p = state / "last-update.json"
pend_p = state / "pending-update.json"
cur_last = sha_or_empty(last_p)
cur_pend = sha_or_empty(pend_p)
lobj = None
pobj = None
if cur_last and cur_last != pre_last:
    try:
        parsed_last = json.loads(last_p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"[{meta_pkg}] ERROR: unreadable {last_p}: {exc}")
    if not isinstance(parsed_last, dict):
        raise SystemExit(f"[{meta_pkg}] ERROR: invalid JSON object in {last_p}")
    lobj = parsed_last
if cur_pend and cur_pend != pre_pend:
    try:
        parsed_pend = json.loads(pend_p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"[{meta_pkg}] ERROR: unreadable {pend_p}: {exc}")
    if not isinstance(parsed_pend, dict):
        raise SystemExit(f"[{meta_pkg}] ERROR: invalid JSON object in {pend_p}")
    pobj = parsed_pend

# Priority 1: Unresolved rollback or interrupted write/switch ALWAYS fails closed
# with state-specific recovery guidance before checking completed activation.
if pobj is not None:
    ps = str(pobj.get("status") or "")
    po = str(pobj.get("operation") or "")
    if po == "rollback":
        raise SystemExit(f"[{meta_pkg}] ERROR: unresolved boot-ctl rollback journal (status={ps!r}) in {pend_p}; refusing automatic re-flash")
    if ps == "writing":
        raise SystemExit(
            f"[{meta_pkg}] ERROR: interrupted boot-ctl A/B flash (status='writing') in {pend_p}; "
            f"inspect 'sudo boot-ctl status' and retry explicitly with "
            f"'sudo boot-ctl flash --slot-policy inactive-ab --boot-dir <dir>' "
            f"(pass '--allow-overwrite-android' only after 'boot-ctl status' confirms the inactive slot "
            f"is the incomplete target rather than stock Android), reboot once switched, then retry"
        )
    if ps == "switching":
        cur_bid = _current_boot_id()
        p_bid = str(pobj.get("boot_id") or "").strip() or None
        if (not cur_bid) or (not p_bid) or (p_bid == cur_bid):
            raise SystemExit(
                f"[{meta_pkg}] ERROR: unconfirmed boot-ctl A/B slot switch from this boot session "
                f"(status='switching') in {pend_p}; reboot first to confirm on-disk slot state, "
                f"then inspect 'sudo boot-ctl status' (and run 'sudo boot-ctl cleanup' or "
                f"'sudo boot-ctl rollback' if needed) before retrying"
            )
        raise SystemExit(
            f"[{meta_pkg}] ERROR: unresolved boot-ctl A/B slot switch from a previous boot "
            f"(status='switching') in {pend_p}; inspect 'sudo boot-ctl status' and reconcile with "
            f"'sudo boot-ctl cleanup' (or 'sudo boot-ctl rollback' if needed) before retrying"
        )
if lobj is not None:
    ls = str(lobj.get("status") or "")
    if ls in ("writing", "writing-rollback"):
        raise SystemExit(f"[{meta_pkg}] ERROR: unresolved boot-ctl journal (status={ls!r}) in {last_p}; refusing automatic re-flash")

exp_hashes = _load_expected_hashes(boot_dir)

# Priority 2: Subsequent completed rollback or confirmed bootloader fallback,
# strictly distinguishing matching, demonstrably different, and indeterminate identity.
if lobj is not None and str(lobj.get("status") or "") == "rolled-back":
    l_pol = str(lobj.get("policy") or "")
    if l_pol == "inactive-ab":
        rb_cmp = _compare_identity(lobj, "to_kver", "boot_dir", "target_hashes", kver, boot_dir, exp_hashes)
        if rb_cmp == "match":
            print("rolled-back")
            raise SystemExit(0)
        if rb_cmp == "indeterminate":
            raise SystemExit(
                f"[{meta_pkg}] ERROR: indeterminate inactive-ab rolled-back journal attribution in {last_p}; "
                f"preserving {marker} and refusing automatic replay"
            )
        # rb_cmp == "mismatch": demonstrably different earlier kernel/payload fallback — do not cancel this upgrade.
    elif l_pol == "same-slot":
        rb_src = lobj
        rb_kkey, rb_bkey, rb_hkey = "rolled_back_kver", "rolled_back_boot_dir", "rolled_back_target_hashes"
        if not (isinstance(lobj.get(rb_kkey), str) and lobj.get(rb_kkey) and isinstance(lobj.get(rb_bkey), str) and lobj.get(rb_bkey)):
            bid = lobj.get("backup_id")
            if isinstance(bid, str) and re.fullmatch(r"[A-Za-z0-9._+-]+", bid):
                bm_p = state / "backups" / bid / "backup-meta.json"
                if bm_p.is_file() and not bm_p.is_symlink():
                    try:
                        bm = json.loads(bm_p.read_text(encoding="utf-8"))
                        if isinstance(bm, dict):
                            rb_src = bm
                            rb_kkey, rb_bkey, rb_hkey = "to_kver", "boot_dir", "target_hashes"
                    except Exception:
                        pass
        rb_cmp = _compare_identity(rb_src, rb_kkey, rb_bkey, rb_hkey, kver, boot_dir, exp_hashes)
        if rb_cmp == "match":
            print("rolled-back")
            raise SystemExit(0)
        raise SystemExit(
            f"[{meta_pkg}] ERROR: subsequent same-slot rolled-back journal in {last_p} could not be "
            f"unambiguously attributed to {kver} ({boot_dir}) (attribution={rb_cmp}); "
            f"preserving {marker} and refusing automatic replay"
        )
    else:
        raise SystemExit(
            f"[{meta_pkg}] ERROR: unrecognized rolled-back journal policy {l_pol!r} in {last_p}; "
            f"preserving {marker} and refusing automatic replay"
        )

# Priority 3: Activation already completed for this exact target kernel + boot_dir + payload hashes;
# fail closed on indeterminate identity rather than claiming activation or blindly re-flashing.
def _needs_reboot(jobj: dict) -> bool:
    cur_bid = _current_boot_id()
    j_bid = str(jobj.get("boot_id") or "").strip() or None
    if cur_bid and j_bid:
        return cur_bid == j_bid
    return True

matched_act = None
if lobj is not None and str(lobj.get("status") or "") in ("flashed", "switched"):
    act_cmp = _compare_identity(lobj, "to_kver", "boot_dir", "target_hashes", kver, boot_dir, exp_hashes)
    if act_cmp == "match":
        matched_act = lobj
    elif act_cmp == "indeterminate":
        raise SystemExit(
            f"[{meta_pkg}] ERROR: indeterminate activation journal identity in {last_p} for {kver} ({boot_dir}); "
            f"preserving {marker} and refusing automatic replay"
        )
if matched_act is None and pobj is not None and str(pobj.get("status") or "") == "switched":
    act_cmp = _compare_identity(pobj, "to_kver", "boot_dir", "target_hashes", kver, boot_dir, exp_hashes)
    if act_cmp == "match":
        matched_act = pobj
    elif act_cmp == "indeterminate":
        raise SystemExit(
            f"[{meta_pkg}] ERROR: indeterminate pending switch journal identity in {pend_p} for {kver} ({boot_dir}); "
            f"preserving {marker} and refusing automatic replay"
        )
if matched_act is not None:
    print("already-activated-reboot" if _needs_reboot(matched_act) else "already-activated")
    raise SystemExit(0)
print("flash")
PY
)"
  fi
  _clear_dpkg_kernel_marker() {
    python3 - "${META_PKG_NAME}" "${VERSION}" <<'PY' 2>/dev/null || true
import json, os, pathlib, sys
meta_pkg, version = sys.argv[1], sys.argv[2]
state = pathlib.Path("/var/lib/headless-phone")
p = state / "dpkg-kernel-activation-pending.json"
if p.is_file() and not p.is_symlink():
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        d = None
    if isinstance(d, dict) and d.get("meta_pkg") == meta_pkg and d.get("version") == version:
        p.unlink(missing_ok=True)
        dfd = os.open(str(state), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
PY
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
      if [ "\$ACT_STATE" = "already-activated-reboot" ] && [ -d /var/run ]; then
        python3 - "${VER_PKG_NAME}" <<'PY'
import os, pathlib, sys
pkg = sys.argv[1]
rr = pathlib.Path("/var/run/reboot-required")
rr_tmp = rr.with_name(f".reboot-required.{os.getpid()}.tmp")
rr_tmp.write_text("*** System restart required ***\n", encoding="utf-8")
os.chmod(rr_tmp, 0o644)
os.replace(rr_tmp, rr)
pkgs_p = pathlib.Path("/var/run/reboot-required.pkgs")
existing = pkgs_p.read_text(encoding="utf-8").splitlines() if pkgs_p.is_file() else []
if pkg not in existing:
    existing.append(pkg)
pkgs_tmp = pkgs_p.with_name(f".reboot-required.pkgs.{os.getpid()}.tmp")
pkgs_tmp.write_text("\n".join(existing) + "\n", encoding="utf-8")
os.chmod(pkgs_tmp, 0o644)
os.replace(pkgs_tmp, pkgs_p)
PY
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
    except Exception:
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

find "${VER_ROOT}" "${META_ROOT}" -exec touch -h -d "@${SOURCE_DATE_EPOCH}" {} +

mkdir -p "${OUT_DIR}"
VER_DEB="${OUT_DIR}/${VER_PKG_NAME}_${VERSION}_arm64.deb"
META_DEB="${OUT_DIR}/${META_PKG_NAME}_${VERSION}_arm64.deb"

dpkg-deb --root-owner-group --build -Zxz "${VER_ROOT}" "${VER_DEB}.tmp"
mv -f "${VER_DEB}.tmp" "${VER_DEB}"
dpkg-deb --root-owner-group --build -Zxz "${META_ROOT}" "${META_DEB}.tmp"
mv -f "${META_DEB}.tmp" "${META_DEB}"

echo "=== Built ${VER_DEB} ($(stat -c%s "${VER_DEB}") bytes) ==="
echo "=== Built ${META_DEB} ($(stat -c%s "${META_DEB}") bytes) ==="
sha256sum "${VER_DEB}" "${META_DEB}"
