#!/usr/bin/env bash
# Build the FHS-compliant `headless-phone-system` Debian `all` package (.deb)
# containing shared CLIs (/usr/bin), daemons & boot-ctl (/usr/sbin), Python
# libraries (/usr/lib/headless-phone), systemd units, udev/sysctl/tmpfiles/
# modules-load rules, and the signed APT repository configuration.
#
# Usage:
#   packages/system/build-deb.sh --version <deb-version> [--repo-url <url>] [--suite <suite>] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OVERLAY_DIR="${REPO_ROOT}/rootfs/overlay"
MIGRATE_DIR="${REPO_ROOT}/packages/migrate"

VERSION=""
REPO_URL="${APT_REPO_URL:-https://repo.headless-phone.funnyhat.club/apt}"
SUITE="${DEBIAN_SUITE:-trixie}"
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/system/build-deb.sh --version <ver> [--repo-url <url>] [--suite <suite>] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2:-}"; shift 2 ;;
    --repo-url) REPO_URL="${2:-}"; shift 2 ;;
    --suite) SUITE="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown flag '$1'" >&2; exit 2 ;;
    *)
      if [[ -n "${OUT_DIR}" ]]; then
        echo "ERROR: unexpected extra positional argument '$1'" >&2; exit 2
      fi
      OUT_DIR="$1"; shift ;;
  esac
done

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/packages/system}"
REPO_URL="${REPO_URL%/}"

if [[ -z "${VERSION}" ]]; then
  echo "ERROR: --version is required (e.g. 0.7.0 or 0.7.0~git20261226.abc1234)" >&2
  exit 2
fi
if ! [[ "${VERSION}" =~ ^[0-9][A-Za-z0-9.+~:-]*$ ]]; then
  echo "ERROR: invalid Debian version '${VERSION}'" >&2
  exit 2
fi

export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${REPO_ROOT}" log -1 --format=%ct 2>/dev/null || date +%s)}"
export TZ="UTC"
export LC_ALL="C"

WORK_DIR="$(mktemp -d /tmp/headless-system-deb-XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT

PKG_ROOT="${WORK_DIR}/pkg"
install -d -m 0755 \
  "${PKG_ROOT}/DEBIAN" \
  "${PKG_ROOT}/usr/bin" \
  "${PKG_ROOT}/usr/sbin" \
  "${PKG_ROOT}/usr/lib/headless-phone" \
  "${PKG_ROOT}/usr/lib/systemd/system" \
  "${PKG_ROOT}/usr/lib/systemd/system.conf.d" \
  "${PKG_ROOT}/usr/lib/systemd/journald.conf.d" \
  "${PKG_ROOT}/usr/lib/systemd/logind.conf.d" \
  "${PKG_ROOT}/usr/lib/systemd/network" \
  "${PKG_ROOT}/usr/lib/udev/rules.d" \
  "${PKG_ROOT}/usr/lib/sysctl.d" \
  "${PKG_ROOT}/usr/lib/tmpfiles.d" \
  "${PKG_ROOT}/usr/lib/modules-load.d" \
  "${PKG_ROOT}/usr/share/keyrings" \
  "${PKG_ROOT}/usr/share/doc/headless-phone-system" \
  "${PKG_ROOT}/etc/apt/sources.list.d" \
  "${PKG_ROOT}/etc/apt/preferences.d" \
  "${PKG_ROOT}/etc/ssh/sshd_config.d" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d"

# 1. User CLIs -> /usr/bin/
for f in "${OVERLAY_DIR}/usr/local/bin/"*; do
  [[ -f "${f}" ]] || continue
  install -m 0755 "${f}" "${PKG_ROOT}/usr/bin/$(basename "${f}")"
done

# 2. System daemons & helpers -> /usr/sbin/ (excluding retired os-upgrade & apt-repo-sync)
for f in "${OVERLAY_DIR}/usr/local/sbin/"*; do
  [[ -f "${f}" ]] || continue
  base="$(basename "${f}")"
  case "${base}" in
    os-upgrade|apt-repo-sync) continue ;;
  esac
  install -m 0755 "${f}" "${PKG_ROOT}/usr/sbin/${base}"
done
install -m 0755 "${MIGRATE_DIR}/headless-migrate-apt" "${PKG_ROOT}/usr/sbin/headless-migrate-apt"

# 3. Shared Python libraries -> /usr/lib/headless-phone/
for f in "${OVERLAY_DIR}/usr/local/lib/"headless_*.py; do
  [[ -f "${f}" ]] || continue
  install -m 0644 "${f}" "${PKG_ROOT}/usr/lib/headless-phone/$(basename "${f}")"
done
install -m 0644 "${MIGRATE_DIR}/headless_apt_migrate.py" "${PKG_ROOT}/usr/lib/headless-phone/headless_apt_migrate.py"

# 4. Systemd units & drop-ins -> /usr/lib/systemd/system/ (rewriting /usr/local -> /usr)
while IFS= read -r -d '' unit_src; do
  rel="${unit_src#"${OVERLAY_DIR}/etc/systemd/system/"}"
  case "${rel}" in
    apt-repo-sync.service|systemd-journald.service.d/*) continue ;;
  esac
  dst="${PKG_ROOT}/usr/lib/systemd/system/${rel}"
  install -d -m 0755 "$(dirname "${dst}")"
  sed -e 's|/usr/local/sbin/|/usr/sbin/|g' -e 's|/usr/local/bin/|/usr/bin/|g' "${unit_src}" > "${dst}"
  chmod 0644 "${dst}"
done < <(find "${OVERLAY_DIR}/etc/systemd/system" -type f -print0 | LC_ALL=C sort -z)

# Fail closed if any packaged systemd unit still references /usr/local/.
if grep -rn '/usr/local/' "${PKG_ROOT}/usr/lib/systemd/system/"; then
  echo "ERROR: packaged systemd unit still references /usr/local/" >&2
  exit 1
fi

# 5. Systemd manager config, journald/logind drop-ins, networkd, udev, sysctl, tmpfiles, modules-load -> /usr/lib/
install -m 0644 "${OVERLAY_DIR}/etc/systemd/system.conf.d/10-watchdog.conf" \
  "${PKG_ROOT}/usr/lib/systemd/system.conf.d/10-watchdog.conf"
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/journald/90-headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/systemd/journald.conf.d/90-headless-phone.conf"
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/logind/90-headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/systemd/logind.conf.d/90-headless-phone.conf"
for f in "${OVERLAY_DIR}/etc/systemd/network/"*; do
  [[ -f "${f}" ]] || continue
  install -m 0644 "${f}" "${PKG_ROOT}/usr/lib/systemd/network/$(basename "${f}")"
done
for f in "${OVERLAY_DIR}/etc/udev/rules.d/"*; do
  [[ -f "${f}" ]] || continue
  install -m 0644 "${f}" "${PKG_ROOT}/usr/lib/udev/rules.d/$(basename "${f}")"
done
install -m 0644 "${OVERLAY_DIR}/etc/sysctl.d/90-headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/sysctl.d/90-headless-phone.conf"
install -m 0644 "${OVERLAY_DIR}/etc/tmpfiles.d/90-headless-run.conf" \
  "${PKG_ROOT}/usr/lib/tmpfiles.d/90-headless-run.conf"
install -m 0644 "${OVERLAY_DIR}/etc/modules-load.d/headless-phone.conf" \
  "${PKG_ROOT}/usr/lib/modules-load.d/headless-phone.conf"

# 6. Signed APT repository keyring + conffiles
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/apt/headless-phone.asc" \
  "${PKG_ROOT}/usr/share/keyrings/headless-phone.asc"
cat > "${PKG_ROOT}/etc/apt/sources.list.d/headless-phone.sources" <<EOF
Types: deb
URIs: ${REPO_URL}
Suites: ${SUITE}
Components: main
Architectures: arm64
Signed-By: /usr/share/keyrings/headless-phone.asc
EOF
chmod 0644 "${PKG_ROOT}/etc/apt/sources.list.d/headless-phone.sources"
install -m 0644 "${OVERLAY_DIR}/etc/headless-phone/apt/90-headless-phone" \
  "${PKG_ROOT}/etc/apt/preferences.d/90-headless-phone"
install -m 0644 "${OVERLAY_DIR}/etc/ssh/sshd_config.d/90-headless-phone.conf" \
  "${PKG_ROOT}/etc/ssh/sshd_config.d/90-headless-phone.conf"
install -m 0644 "${OVERLAY_DIR}/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg" \
  "${PKG_ROOT}/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg"

cat > "${PKG_ROOT}/usr/share/doc/headless-phone-system/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: headless-phone
Source: https://github.com/dbech/headless-phone

Files: *
Copyright: headless-phone contributors
License: AGPL-3.0-only
EOF
chmod 0644 "${PKG_ROOT}/usr/share/doc/headless-phone-system/copyright"

# 7. DEBIAN metadata & maintainer scripts
cat > "${PKG_ROOT}/DEBIAN/conffiles" <<'EOF'
/etc/apt/preferences.d/90-headless-phone
/etc/apt/sources.list.d/headless-phone.sources
/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg
/etc/ssh/sshd_config.d/90-headless-phone.conf
EOF
chmod 0644 "${PKG_ROOT}/DEBIAN/conffiles"

SYSTEM_INCOMING_B64="$(python3 - "${PKG_ROOT}" <<'PY'
import base64, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
data = {}
for rel in (
    "/etc/apt/sources.list.d/headless-phone.sources",
    "/etc/apt/preferences.d/90-headless-phone",
    "/etc/ssh/sshd_config.d/90-headless-phone.conf",
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg",
):
    p = root / rel.lstrip("/")
    if p.is_file():
        data[rel] = base64.b64encode(p.read_bytes()).decode("ascii")
raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
print(base64.b64encode(raw).decode("ascii"))
PY
)"

cat > "${PKG_ROOT}/DEBIAN/preinst" <<EOF
#!/bin/sh
set -e
INCOMING_B64='${SYSTEM_INCOMING_B64}'
case "\$1" in
  install|upgrade)
    if ! dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      dpkg-divert --package headless-phone-system --add --rename \\
        --divert /usr/bin/cloud-init.distrib /usr/bin/cloud-init
    fi
    if [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase preinst-system --incoming-b64 "\${INCOMING_B64}"
    elif [ -f /var/lib/headless-phone/installed-system-manifest.json ] || [ -f /var/lib/headless-phone/apt-managed.sha256 ]; then
      # First-time <= v0.6.0 migration before headless_apt_migrate.py is unpacked:
      # preserve manifest, stash unmodified unmanaged conffiles, and atomically
      # replace them in-place with incoming packaged contents so live configs are
      # never absent on disk even across sudden power loss.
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
apt_s = state / "apt-managed.sha256"
if apt_s.is_file():
    for ln in apt_s.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = ln.strip().split()
        if len(parts) == 2 and len(parts[0]) == 64:
            known.setdefault(parts[1], set()).add(parts[0].lower())
manifest_path = state / "pre-apt-conffiles-system.json"
stash_dir = state / "pre-apt-conffiles" / "system"
saved = {}
if manifest_path.is_file():
    try:
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            saved = dict(loaded)
    except Exception:
        saved = {}
for cf in (
    "/etc/apt/sources.list.d/headless-phone.sources",
    "/etc/apt/preferences.d/90-headless-phone",
    "/etc/ssh/sshd_config.d/90-headless-phone.conf",
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg",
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
    mtmp = state / f".pre-apt-conffiles-system.{os.getpid()}.tmp"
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

cat > "${PKG_ROOT}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
case "$1" in
  configure)
    if dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      ln -sf /usr/sbin/cloud-init-lite /usr/bin/cloud-init
    fi

    /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase postinst-system

    if command -v systemctl >/dev/null 2>&1; then
      # Apply default service enablement only on initial install (preserve operator overrides on upgrades).
      if [ -z "$2" ]; then
        systemctl enable \
          firstboot-setup.service \
          mount-vendor.service \
          mark-boot-ok.service \
          usb-role.service \
          charge-limit.service \
          brownout-guard.service >/dev/null 2>&1 || true
        systemctl mask systemd-backlight@.service >/dev/null 2>&1 || true
      fi

      if [ -d /run/systemd/system ] && { ! command -v ischroot >/dev/null 2>&1 || ! ischroot; }; then
        systemctl daemon-reload || true
        if command -v udevadm >/dev/null 2>&1; then
          udevadm control --reload || true
        fi
        if [ -x /usr/sbin/sysctl ]; then
          /usr/sbin/sysctl --system >/dev/null 2>&1 || true
        elif [ -x /usr/lib/systemd/systemd-sysctl ]; then
          /usr/lib/systemd/systemd-sysctl >/dev/null 2>&1 || true
        fi
        # Restart only safe non-transport daemons (never ssh, networkd, docker, usb-role, mount-vendor).
        # systemd-journald uses FDSTORE so try-restart safely reloads journald.conf.d limits.
        for svc in systemd-journald.service charge-limit.service brownout-guard.service; do
          if systemctl is-active --quiet "$svc" 2>/dev/null; then
            systemctl try-restart "$svc" || true
          fi
        done
      fi
    fi
    ;;
esac
EOF
chmod 0755 "${PKG_ROOT}/DEBIAN/postinst"

PACKAGED_BINS="$(cd "${PKG_ROOT}/usr/bin" && LC_ALL=C ls -1 | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
PACKAGED_SBINS="$(cd "${PKG_ROOT}/usr/sbin" && LC_ALL=C ls -1 | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
PACKAGED_LIBS="$(cd "${PKG_ROOT}/usr/lib/headless-phone" && LC_ALL=C ls -1 headless_*.py | tr '\n' ' ' | sed 's/[[:space:]]*$//')"

cat > "${PKG_ROOT}/DEBIAN/postrm" <<EOF
#!/bin/sh
set -e
case "\$1" in
  abort-install|abort-upgrade)
    if [ "\$1" = "abort-install" ] && dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      if [ -L /usr/bin/cloud-init ] && [ "\$(readlink /usr/bin/cloud-init)" = "/usr/sbin/cloud-init-lite" ]; then
        rm -f /usr/bin/cloud-init
      fi
      dpkg-divert --package headless-phone-system --remove --rename \\
        --divert /usr/bin/cloud-init.distrib /usr/bin/cloud-init
    fi
    if [ -f /usr/lib/headless-phone/headless_apt_migrate.py ]; then
      /usr/bin/python3 /usr/lib/headless-phone/headless_apt_migrate.py --phase abort-system
    elif [ -f /var/lib/headless-phone/pre-apt-conffiles-system.json ]; then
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
manifest_path = state / "pre-apt-conffiles-system.json"
stash_dir = state / "pre-apt-conffiles" / "system"
allowed = {
    "/etc/apt/sources.list.d/headless-phone.sources",
    "/etc/apt/preferences.d/90-headless-phone",
    "/etc/ssh/sshd_config.d/90-headless-phone.conf",
    "/etc/cloud/cloud.cfg.d/90-headless-nocloud.cfg",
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
    if [ -L /usr/bin/cloud-init ] && [ "\$(readlink /usr/bin/cloud-init)" = "/usr/sbin/cloud-init-lite" ]; then
      rm -f /usr/bin/cloud-init
    fi
    if dpkg-divert --listpackage /usr/bin/cloud-init 2>/dev/null | grep -qx 'headless-phone-system'; then
      dpkg-divert --package headless-phone-system --remove --rename \\
        --divert /usr/bin/cloud-init.distrib /usr/bin/cloud-init
    fi
    for name in ${PACKAGED_BINS}; do
      p="/usr/local/bin/\${name}"
      if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/bin/\${name}" ]; then
        rm -f "\$p"
      fi
    done
    for name in ${PACKAGED_SBINS}; do
      p="/usr/local/sbin/\${name}"
      if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/sbin/\${name}" ]; then
        rm -f "\$p"
      fi
    done
    for name in ${PACKAGED_LIBS}; do
      p="/usr/local/lib/\${name}"
      if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/lib/headless-phone/\${name}" ]; then
        rm -f "\$p"
      fi
    done
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
      systemctl daemon-reload || true
    fi
    ;;
esac
EOF
chmod 0755 "${PKG_ROOT}/DEBIAN/postrm"

INSTALLED_SIZE="$(du -sk "${PKG_ROOT}" --exclude="${PKG_ROOT}/DEBIAN" | awk '{print $1}')"

cat > "${PKG_ROOT}/DEBIAN/control" <<EOF
Package: headless-phone-system
Source: headless-phone
Version: ${VERSION}
Architecture: all
Maintainer: headless-phone <apt@headless-phone.funnyhat.club>
Installed-Size: ${INSTALLED_SIZE}
Depends: python3 (>= 3.11), python3-yaml, systemd, udev, dmsetup, e2fsprogs, kmod, zstd, curl, ca-certificates, cloud-init
Recommends: btop
Section: admin
Priority: optional
Homepage: https://github.com/dbech/headless-phone
Description: Core hardware CLIs, services, and boot manager for headless-phone
 Provides the headless-phone hardware management CLIs (/usr/bin/*), system
 daemons (/usr/sbin/*), Android A/B boot-partition manager (boot-ctl),
 systemd units, udev/sysctl rules, and signed APT repository configuration.
EOF
chmod 0644 "${PKG_ROOT}/DEBIAN/control"

# Normalize timestamps for bit-for-bit reproducible .deb archives.
find "${PKG_ROOT}" -exec touch -h -d "@${SOURCE_DATE_EPOCH}" {} +

mkdir -p "${OUT_DIR}"
DEB_PATH="${OUT_DIR}/headless-phone-system_${VERSION}_all.deb"
TMP_DEB="${OUT_DIR}/.headless-phone-system_${VERSION}_all.deb.tmp"
dpkg-deb --root-owner-group --build -Zxz "${PKG_ROOT}" "${TMP_DEB}"
mv -f "${TMP_DEB}" "${DEB_PATH}"

echo "=== Built ${DEB_PATH} ($(stat -c%s "${DEB_PATH}") bytes) ==="
sha256sum "${DEB_PATH}"
