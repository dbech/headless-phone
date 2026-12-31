#!/usr/bin/env bash
# Shared packaging, staging, tarball-fetch, and ALARM-chroot helpers sourced by
# packages/{system,device,kernel,btop}/build-{deb,arch-pkg}.sh and rootfs/{,arch/}build.sh.
#
# License: AGPL-3.0-only

if [[ "${_HEADLESS_PKG_COMMON_LOADED:-0}" == "1" ]]; then
  return 0
fi
_HEADLESS_PKG_COMMON_LOADED="1"

_PKG_COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_PKG_COMMON_REPO_ROOT="$(cd "${_PKG_COMMON_DIR}/.." && pwd)"

resolve_headless_pkg_version() {
  local repo_root="${1:-${_PKG_COMMON_REPO_ROOT}}"
  if [[ -n "${HEADLESS_PKG_VERSION:-}" ]]; then
    printf '%s\n' "${HEADLESS_PKG_VERSION}"
  elif [[ "${HEADLESS_VERSION:-}" =~ ^v([0-9][A-Za-z0-9.+~:-]*)$ ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
  else
    local next_release="${HEADLESS_NEXT_RELEASE:-}"
    if [[ -z "${next_release}" && -f "${repo_root}/packages/VERSIONS.env" ]]; then
      next_release="$(
        # shellcheck source=/dev/null
        source "${repo_root}/packages/VERSIONS.env"
        printf '%s' "${HEADLESS_NEXT_RELEASE:-}"
      )"
    fi
    if [[ -z "${next_release}" ]]; then
      echo "ERROR: HEADLESS_NEXT_RELEASE is unset (check ${repo_root}/packages/VERSIONS.env)" >&2
      return 1
    fi
    local commit_stamp short_sha
    commit_stamp="$(TZ=UTC git -C "${repo_root}" show -s --format=%cd --date=format:%Y%m%d%H%M HEAD 2>/dev/null || date -u +%Y%m%d%H%M)"
    short_sha="$(git -C "${repo_root}" rev-parse --short=7 HEAD 2>/dev/null || echo 'local')"
    printf '%s\n' "${next_release}~git${commit_stamp}.${short_sha}"
  fi
}

pkg_validate_device_codename() {
  local dev="$1"
  if ! [[ "${dev}" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; then
    echo "ERROR: invalid device codename '${dev}'" >&2
    exit 2
  fi
}

pkg_validate_deb_version() {
  local ver="$1"
  if ! [[ "${ver}" =~ ^[0-9][A-Za-z0-9.+~:-]*$ ]]; then
    echo "ERROR: invalid Debian version '${ver}'" >&2
    exit 2
  fi
}

pkg_sanitize_arch_version() {
  local repo_root="$1" raw_ver="$2" pkgrel="${3:-}"
  local ver_args=(sanitize-version "${raw_ver}")
  if [[ -n "${pkgrel}" ]]; then
    ver_args+=(--pkgrel "${pkgrel}")
  fi
  read -r PKGVER RESOLVED_PKGREL < <(python3 "${repo_root}/packages/_arch_pkg.py" "${ver_args[@]}")
}

pkg_init_env() {
  local repo_root="$1" tmp_prefix="$2"
  export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${repo_root}" log -1 --format=%ct 2>/dev/null || date +%s)}"
  export TZ="UTC"
  export LC_ALL="C"
  WORK_DIR="$(mktemp -d "/tmp/${tmp_prefix}-XXXXXX")"
  trap 'rm -rf "${WORK_DIR}"' EXIT
}

pkg_unset_device_env() {
  unset SUPPORTED_DISTROS ARCH_VERIFICATION_STATUS DEVICE_VERIFICATION_STATUS \
    DEVICE_NAME DEVICE_SOC KERNEL_BACKEND IS_AB_DEVICE AVB_HASH_FOOTER \
    BOOT_HEADER_VERSION HAS_INIT_BOOT HAS_VENDOR_BOOT HAS_VENDOR_KERNEL_BOOT \
    HAS_DTBO BOOT_SHIM ROOTFS_PARTITION ROOTFS_LABEL REQUIRED_DTB_SYMBOLS \
    CHARGE_LIMIT_ENABLED BOOTCTRL_BACKEND BOOT_DEVICE \
    BOOTCTRL_ALLOW_BOOTLOADERS BOOTCTRL_ALLOW_ABL_SHA256 \
    BOOTCTRL_ALLOW_XBL_SHA256 BOOTCTRL_ALLOW_SLOT_SWITCH \
    WIFI_MODULE VENDOR_MODULES VENDOR_BLACKLIST_MODULES \
    VENDOR_MODPROBE_OPTIONS QCOM_FIRMWARE_SUBDIR QCOM_AUDIOREACH_TPLG \
    VENDOR_ALLOW_SLOT_FALLBACK DISABLE_SERVICES DEBIAN_ENABLE_SERVICES ARCH_ENABLE_SERVICES \
    EXTRA_ROOTFS_PACKAGES AUDIOREACH_TPLG_BUILD AUDIOREACH_TPLG_REPO AUDIOREACH_TPLG_COMMIT
}

pkg_stage_device_topology() {
  local repo_root="$1" device="$2" pkg_root="$3" work_dir="$4"
  local topology_bin="${5:-}" topology_source_out="${6:-}" skip_topology="${7:-0}"
  [[ -n "${AUDIOREACH_TPLG_BUILD:-}" && "${skip_topology}" != "1" ]] || return 0
  local tplg_rel="${AUDIOREACH_TPLG_BUILD%%=*}"
  local tplg_m4="${AUDIOREACH_TPLG_BUILD#*=}"
  if [[ -z "${tplg_rel}" || "${tplg_rel}" == /* || "${tplg_rel}" == *..* ]]; then
    echo "ERROR: invalid AUDIOREACH_TPLG_BUILD destination '${tplg_rel}'" >&2
    exit 1
  fi
  local tplg_dst="${pkg_root}/usr/lib/firmware/${tplg_rel}"
  install -d -m 0755 "$(dirname "${tplg_dst}")"
  if [[ -n "${topology_bin}" ]]; then
    if [[ ! -s "${topology_bin}" ]]; then
      echo "ERROR: --topology-bin does not exist or is empty: ${topology_bin}" >&2
      exit 1
    fi
    install -m 0644 "${topology_bin}" "${tplg_dst}"
    return 0
  fi
  if ! [[ "${AUDIOREACH_TPLG_COMMIT:-}" =~ ^[a-f0-9]{40}$ ]] || [[ -z "${AUDIOREACH_TPLG_REPO:-}" ]]; then
    echo "ERROR: AUDIOREACH_TPLG_REPO and 40-char AUDIOREACH_TPLG_COMMIT are required for AUDIOREACH_TPLG_BUILD" >&2
    exit 1
  fi
  local ttool
  for ttool in git m4 alsatplg; do
    command -v "${ttool}" >/dev/null 2>&1 || {
      echo "ERROR: ${ttool} is required to compile AudioReach topology for ${device} (install alsa-utils/m4/git, or pass --topology-bin)" >&2
      exit 1
    }
  done
  local tplg_work="${work_dir}/audioreach-topology"
  git init -q "${tplg_work}"
  git -C "${tplg_work}" fetch -q --depth=1 "${AUDIOREACH_TPLG_REPO}" "${AUDIOREACH_TPLG_COMMIT}"
  git -C "${tplg_work}" checkout -q --detach "${AUDIOREACH_TPLG_COMMIT}"
  sed 's/\r$//' "${repo_root}/${tplg_m4}" > "${work_dir}/topology.m4"
  (
    cd "${tplg_work}"
    unset M4PATH
    m4 -I "${tplg_work}" "${work_dir}/topology.m4"
  ) > "${work_dir}/topology.conf"
  alsatplg -c "${work_dir}/topology.conf" -o "${tplg_dst}"
  test -s "${tplg_dst}"
  chmod 0644 "${tplg_dst}"
  if [[ -n "${topology_source_out}" ]]; then
    install -d -m 0755 "$(dirname "${topology_source_out}")"
    tar --exclude=.git -caf "${topology_source_out}" -C "${work_dir}" topology.m4 audioreach-topology
  fi
}

pkg_pack_deb() {
  local pkg_root="$1" deb_path="$2"
  find "${pkg_root}" -exec touch -h -d "@${SOURCE_DATE_EPOCH}" {} +
  mkdir -p "$(dirname "${deb_path}")"
  local tmp_deb="${deb_path}.tmp"
  dpkg-deb --root-owner-group --build -Zxz "${pkg_root}" "${tmp_deb}"
  mv -f "${tmp_deb}" "${deb_path}"
}

pkg_read_list_file() {
  local file="$1"
  local -n _out_arr="$2"
  [[ -f "${file}" ]] || return 0
  local line
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%%#*}"
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    if [[ -n "${line}" ]]; then
      _out_arr+=("${line}")
    fi
  done < "${file}"
  return 0
}

# ---- Shared system package helpers ----

pkg_stage_system_common() {
  local distro="$1" repo_root="$2" pkg_root="$3"
  local overlay_dir="${repo_root}/rootfs/overlay"
  local arch_overlay_dir="${repo_root}/rootfs/arch/overlay"
  local migrate_dir="${repo_root}/packages/migrate"
  local sbin_dir="/usr/sbin" migrate_bin="headless-migrate-apt" migrate_lib="headless_apt_migrate.py"
  if [[ "${distro}" == "arch" ]]; then
    sbin_dir="/usr/bin"
    migrate_bin="headless-migrate-pacman"
    migrate_lib="headless_pacman_migrate.py"
  fi

  PACKAGED_BINS=()
  PACKAGED_SBINS=()
  PACKAGED_LIBS=()

  local f base unit_root unit_src rel dst
  for f in "${overlay_dir}/usr/local/bin/"*; do
    [[ -f "${f}" ]] || continue
    base="$(basename "${f}")"
    install -m 0755 "${f}" "${pkg_root}/usr/bin/${base}"
    PACKAGED_BINS+=("${base}")
  done

  for f in "${overlay_dir}/usr/local/sbin/"*; do
    [[ -f "${f}" ]] || continue
    base="$(basename "${f}")"
    case "${base}" in
      os-upgrade|apt-repo-sync|pacman-repo-sync) continue ;;
    esac
    install -m 0755 "${f}" "${pkg_root}${sbin_dir}/${base}"
    PACKAGED_SBINS+=("${base}")
  done
  install -m 0755 "${migrate_dir}/${migrate_bin}" "${pkg_root}${sbin_dir}/${migrate_bin}"
  PACKAGED_SBINS+=("${migrate_bin}")

  for f in "${overlay_dir}/usr/local/lib/"headless_*.py; do
    [[ -f "${f}" ]] || continue
    base="$(basename "${f}")"
    install -m 0644 "${f}" "${pkg_root}/usr/lib/headless-phone/${base}"
    PACKAGED_LIBS+=("${base}")
  done
  install -m 0644 "${migrate_dir}/headless_migrate_common.py" \
    "${pkg_root}/usr/lib/headless-phone/headless_migrate_common.py"
  PACKAGED_LIBS+=("headless_migrate_common.py")
  install -m 0644 "${migrate_dir}/${migrate_lib}" \
    "${pkg_root}/usr/lib/headless-phone/${migrate_lib}"
  PACKAGED_LIBS+=("${migrate_lib}")

  local unit_roots=("${overlay_dir}/etc/systemd/system")
  if [[ "${distro}" == "arch" ]]; then
    unit_roots+=("${arch_overlay_dir}/etc/systemd/system")
  fi
  for unit_root in "${unit_roots[@]}"; do
    [[ -d "${unit_root}" ]] || continue
    while IFS= read -r -d '' unit_src; do
      rel="${unit_src#"${unit_root}/"}"
      if [[ "${distro}" == "arch" ]]; then
        case "${rel}" in
          apt-repo-sync.service|pacman-repo-sync.service|ssh.service.d/*|systemd-journald.service.d/*|systemd-networkd-wait-online.service.d/*) continue ;;
        esac
      else
        case "${rel}" in
          apt-repo-sync.service|systemd-journald.service.d/*) continue ;;
        esac
      fi
      dst="${pkg_root}/usr/lib/systemd/system/${rel}"
      install -d -m 0755 "$(dirname "${dst}")"
      if [[ "${distro}" == "arch" ]]; then
        sed -e 's|/usr/local/sbin/|/usr/bin/|g' \
            -e 's|/usr/local/bin/|/usr/bin/|g' \
            -e 's|/usr/sbin/|/usr/bin/|g' \
            "${unit_src}" > "${dst}"
      else
        sed -e 's|/usr/local/sbin/|/usr/sbin/|g' \
            -e 's|/usr/local/bin/|/usr/bin/|g' \
            "${unit_src}" > "${dst}"
      fi
      chmod 0644 "${dst}"
    done < <(find "${unit_root}" -type f -print0 | LC_ALL=C sort -z)
  done

  if [[ "${distro}" == "arch" ]]; then
    if grep -rnE '/usr/local/|/usr/sbin/' "${pkg_root}/usr/lib/systemd/system/"; then
      echo "ERROR: packaged Arch systemd unit still references /usr/local/ or /usr/sbin/" >&2
      exit 1
    fi
  else
    if grep -rn '/usr/local/' "${pkg_root}/usr/lib/systemd/system/"; then
      echo "ERROR: packaged systemd unit still references /usr/local/" >&2
      exit 1
    fi
  fi

  install -m 0644 "${overlay_dir}/etc/systemd/system.conf.d/10-watchdog.conf" \
    "${pkg_root}/usr/lib/systemd/system.conf.d/10-watchdog.conf"
  install -m 0644 "${overlay_dir}/etc/headless-phone/journald/90-headless-phone.conf" \
    "${pkg_root}/usr/lib/systemd/journald.conf.d/90-headless-phone.conf"
  install -m 0644 "${overlay_dir}/etc/headless-phone/logind/90-headless-phone.conf" \
    "${pkg_root}/usr/lib/systemd/logind.conf.d/90-headless-phone.conf"

  local prev_nullglob=0
  local -a net_files=()
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  if [[ "${distro}" == "arch" ]]; then
    net_files=("${overlay_dir}/etc/systemd/network/"*.link)
  else
    net_files=("${overlay_dir}/etc/systemd/network/"*)
  fi
  (( prev_nullglob )) || shopt -u nullglob
  for f in "${net_files[@]}"; do
    [[ -f "${f}" ]] || continue
    install -m 0644 "${f}" "${pkg_root}/usr/lib/systemd/network/$(basename "${f}")"
  done
  for f in "${overlay_dir}/etc/udev/rules.d/"*; do
    [[ -f "${f}" ]] || continue
    install -m 0644 "${f}" "${pkg_root}/usr/lib/udev/rules.d/$(basename "${f}")"
  done
  install -m 0644 "${overlay_dir}/etc/sysctl.d/90-headless-phone.conf" \
    "${pkg_root}/usr/lib/sysctl.d/90-headless-phone.conf"
  install -m 0644 "${overlay_dir}/etc/tmpfiles.d/90-headless-run.conf" \
    "${pkg_root}/usr/lib/tmpfiles.d/90-headless-run.conf"
  install -m 0644 "${overlay_dir}/etc/modules-load.d/headless-phone.conf" \
    "${pkg_root}/usr/lib/modules-load.d/headless-phone.conf"
}

pkg_emit_system_live_reload() {
  local sysctl_bin="$1" indent="$2"
  cat <<EOF
${indent}systemctl daemon-reload || true
${indent}if command -v udevadm >/dev/null 2>&1; then
${indent}  udevadm control --reload || true
${indent}fi
${indent}if [ -x ${sysctl_bin} ]; then
${indent}  ${sysctl_bin} --system >/dev/null 2>&1 || true
${indent}elif [ -x /usr/lib/systemd/systemd-sysctl ]; then
${indent}  /usr/lib/systemd/systemd-sysctl >/dev/null 2>&1 || true
${indent}fi
${indent}# Restart only safe non-transport daemons (never ssh/sshd, networkd/NetworkManager, docker, usb-role, mount-vendor).
${indent}for svc in systemd-journald.service charge-limit.service brownout-guard.service; do
${indent}  if systemctl is-active --quiet "\$svc" 2>/dev/null; then
${indent}    systemctl try-restart "\$svc" || true
${indent}  fi
${indent}done
EOF
}

pkg_emit_system_compat_cleanup() {
  local daemon_dir="$1" bin_list="$2" sbin_list="$3" lib_list="$4" indent="$5"
  cat <<EOF
${indent}for name in ${bin_list}; do
${indent}  p="/usr/local/bin/\${name}"
${indent}  if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/bin/\${name}" ]; then
${indent}    rm -f "\$p"
${indent}  fi
${indent}done
${indent}for name in ${sbin_list}; do
${indent}  p="/usr/local/sbin/\${name}"
${indent}  if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "${daemon_dir}/\${name}" ]; then
${indent}    rm -f "\$p"
${indent}  fi
${indent}done
${indent}for name in ${lib_list}; do
${indent}  p="/usr/local/lib/\${name}"
${indent}  if [ -L "\$p" ] && [ "\$(readlink "\$p")" = "/usr/lib/headless-phone/\${name}" ]; then
${indent}    rm -f "\$p"
${indent}  fi
${indent}done
EOF
}

# ---- Shared Debian conffile preinst/postrm fallback generators ----

pkg_encode_conffiles_b64() {
  local pkg_root="$1"; shift
  python3 - "${pkg_root}" "$@" <<'PY'
import base64, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
data = {}
for rel in sys.argv[2:]:
    p = root / rel.lstrip("/")
    if p.is_file():
        data[rel] = base64.b64encode(p.read_bytes()).decode("ascii")
raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
print(base64.b64encode(raw).decode("ascii"))
PY
}

pkg_emit_deb_conffile_preinst_fallback() {
  local scope="$1"; shift
  local cf_py
  cf_py="$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@")"
  cat <<EOF
    elif [ -z "\${HEADLESS_PKG_ROOT:-}" ] && { [ -f /var/lib/headless-phone/installed-system-manifest.json ] || [ -f /var/lib/headless-phone/installed-system-manifest.json.pre-apt ] || [ -f /var/lib/headless-phone/apt-managed.sha256 ]; }; then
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
def write_atomic(dst, data, mode):
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.chmod(tmp, mode)
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
        fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
def copy_atomic(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
    try:
        shutil.copy2(src, tmp)
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
        fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
def bootctrl_backend(raw):
    val = ""
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.split("#", 1)[0].strip()
        if "=" in s:
            k, v = s.split("=", 1)
            if k.strip() == "BOOTCTRL_BACKEND":
                val = v.strip().strip("\"'").lower()
    return val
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
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(doc, dict):
            for e in doc.get("files") or []:
                if isinstance(e, dict) and isinstance(e.get("path"), str) and isinstance(e.get("sha256"), str):
                    known.setdefault(e["path"], set()).add(e["sha256"].lower())
apt_s = state / "apt-managed.sha256"
if apt_s.is_file():
    try:
        for ln in apt_s.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = ln.strip().split()
            if len(parts) == 2 and len(parts[0]) == 64:
                known.setdefault(parts[1], set()).add(parts[0].lower())
    except OSError:
        pass
manifest_path = state / "pre-apt-conffiles-${scope}.json"
stash_dir = state / "pre-apt-conffiles" / "${scope}"
saved = {}
if manifest_path.is_file():
    try:
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            saved = loaded
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        saved = {}
for cf in ${cf_py}:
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
    copy_atomic(fp, stash_dir / sname)
    saved[cf] = {"stash": sname, "staged_sha256": hashlib.sha256(new_bytes).hexdigest()}
    write_atomic(manifest_path, (json.dumps(saved, indent=2, sort_keys=True) + "\n").encode("utf-8"), 0o644)
    write_atomic(fp, new_bytes, orig_mode)
PY
    fi
EOF
}

pkg_emit_deb_conffile_postrm_fallback() {
  local scope="$1"; shift
  local cf_py
  cf_py="$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@")"
  cat <<EOF
    elif [ -z "\${HEADLESS_PKG_ROOT:-}" ] && [ -f /var/lib/headless-phone/pre-apt-conffiles-${scope}.json ]; then
      /usr/bin/python3 - <<'PY'
import hashlib, json, os, pathlib, shutil, sys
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
manifest_path = state / "pre-apt-conffiles-${scope}.json"
stash_dir = state / "pre-apt-conffiles" / "${scope}"
allowed = set(${cf_py})
try:
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
    print(f"[headless-apt-migrate] WARN: unreadable {manifest_path} ({exc}); preserving recovery manifest", file=sys.stderr)
    raise SystemExit(0)
if isinstance(saved, dict):
    for orig_abs, entry in saved.items():
        if orig_abs not in allowed or not isinstance(entry, dict):
            continue
        sname = entry.get("stash")
        staged_sha = entry.get("staged_sha256")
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
                try:
                    shutil.copy2(sp, tmp)
                    with tmp.open("rb") as fh:
                        os.fsync(fh.fileno())
                    os.replace(tmp, dp)
                    fsync_dir(dp.parent)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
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
EOF
}

# ---- Shared device package helpers ----

pkg_stage_device_metadata() {
  local distro="$1" repo_root="$2" device="$3" pkg_root="$4"
  local default_has_vendor_boot="0" requires_vb_mods="0"
  if (( ${BOOT_HEADER_VERSION:-4} >= 3 )); then
    default_has_vendor_boot="1"
  fi
  if [[ -f "${repo_root}/devices/${device}/modules.boot" ]] && grep -Eq '^[[:space:]]*[^#[:space:]]' "${repo_root}/devices/${device}/modules.boot"; then
    requires_vb_mods="1"
  fi

  local bc_backend="${BOOTCTRL_BACKEND:-none}"
  local bc_bootloaders="${BOOTCTRL_ALLOW_BOOTLOADERS:-}"
  local bc_abl="${BOOTCTRL_ALLOW_ABL_SHA256:-}"
  local bc_xbl="${BOOTCTRL_ALLOW_XBL_SHA256:-}"
  local bc_slot_switch="${BOOTCTRL_ALLOW_SLOT_SWITCH:-1}"

  # BOOTCTRL_* in device.env is qualified on Debian. Arch receives no bootloader
  # writes until its canonical verification var (ARCH_VERIFICATION_STATUS) passes its hardware gate.
  if [[ "${distro}" == "arch" ]]; then
    local arch_ver_var arch_ver_status="experimental"
    arch_ver_var="$(python3 "${repo_root}/tools/distros.py" --repo-root "${repo_root}" field arch verification_env_var)"
    if [[ "${arch_ver_var}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
      arch_ver_status="${!arch_ver_var:-experimental}"
    fi
    if [[ "${arch_ver_status}" != "verified" ]]; then
      bc_backend="none"
      bc_bootloaders=""
      bc_abl=""
      bc_xbl=""
      bc_slot_switch="0"
    fi
  fi

  printf '%s\n' "${device}" > "${pkg_root}/etc/headless-phone/device"
  {
    printf 'OS_DISTRO=%s\n' "${distro}"
    printf 'DEVICE_CODENAME=%s\n' "${device}"
    printf 'DEVICE_NAME=%s\n' "${DEVICE_NAME:-${device}}"
    printf 'DEVICE_SOC=%s\n' "${DEVICE_SOC:-unknown}"
    printf 'KERNEL_BACKEND=%s\n' "${KERNEL_BACKEND:-unknown}"
    printf 'IS_AB_DEVICE=%s\n' "${IS_AB_DEVICE:-1}"
    printf 'AVB_HASH_FOOTER=%s\n' "${AVB_HASH_FOOTER:-0}"
    printf 'BOOT_HEADER_VERSION=%s\n' "${BOOT_HEADER_VERSION:-4}"
    printf 'HAS_INIT_BOOT=%s\n' "${HAS_INIT_BOOT:-0}"
    printf 'HAS_VENDOR_BOOT=%s\n' "${HAS_VENDOR_BOOT:-${default_has_vendor_boot}}"
    printf 'HAS_VENDOR_KERNEL_BOOT=%s\n' "${HAS_VENDOR_KERNEL_BOOT:-0}"
    printf 'HAS_DTBO=%s\n' "${HAS_DTBO:-1}"
    printf 'BOOT_SHIM=%s\n' "${BOOT_SHIM:-}"
    printf 'ROOTFS_PARTITION=%s\n' "${ROOTFS_PARTITION:-userdata}"
    printf 'ROOTFS_LABEL=%s\n' "${ROOTFS_LABEL:-headless-root}"
    printf 'REQUIRES_VENDOR_BOOT_MODULES=%s\n' "${requires_vb_mods}"
    printf 'REQUIRED_DTB_SYMBOLS=%s\n' "${REQUIRED_DTB_SYMBOLS:-}"
    printf 'CHARGE_LIMIT_ENABLED=%s\n' "${CHARGE_LIMIT_ENABLED:-1}"
  } > "${pkg_root}/etc/headless-phone/device.conf"
  {
    printf 'BOOTCTRL_BACKEND=%s\n' "${bc_backend}"
    printf 'BOOT_DEVICE=%s\n' "${BOOT_DEVICE:-}"
    printf 'BOOTCTRL_ALLOW_BOOTLOADERS=%s\n' "${bc_bootloaders}"
    printf 'BOOTCTRL_ALLOW_ABL_SHA256=%s\n' "${bc_abl}"
    printf 'BOOTCTRL_ALLOW_XBL_SHA256=%s\n' "${bc_xbl}"
    printf 'BOOTCTRL_ALLOW_SLOT_SWITCH=%s\n' "${bc_slot_switch}"
  } > "${pkg_root}/etc/headless-phone/bootctrl.conf"
  {
    printf 'WIFI_MODULE=%s\n' "${WIFI_MODULE:-}"
    printf 'VENDOR_MODULES=%s\n' "${VENDOR_MODULES:-}"
    printf 'QCOM_FIRMWARE_SUBDIR=%s\n' "${QCOM_FIRMWARE_SUBDIR:-}"
    printf 'QCOM_AUDIOREACH_TPLG=%s\n' "${QCOM_AUDIOREACH_TPLG:-}"
    printf 'VENDOR_ALLOW_SLOT_FALLBACK=%s\n' "${VENDOR_ALLOW_SLOT_FALLBACK:-}"
  } > "${pkg_root}/etc/headless-phone/vendor.conf"
  chmod 0644 "${pkg_root}/etc/headless-phone/"*
}

pkg_stage_device_modprobe() {
  local device="$1" pkg_root="$2"
  [[ -n "${VENDOR_BLACKLIST_MODULES:-}" || -n "${VENDOR_MODPROBE_OPTIONS:-}" ]] || return 0
  install -d -m 0755 "${pkg_root}/usr/lib/modprobe.d"
  {
    printf '# Generated from devices/%s/device.env: defer /vendor firmware modules until mount-vendor.service.\n' "${device}"
    local mod
    for mod in ${VENDOR_BLACKLIST_MODULES:-}; do
      printf 'blacklist %s\n' "${mod}"
    done
    if [[ -n "${VENDOR_MODPROBE_OPTIONS:-}" ]]; then
      printf '%s\n' "${VENDOR_MODPROBE_OPTIONS}"
    fi
  } > "${pkg_root}/usr/lib/modprobe.d/90-headless-vendor-fw.conf"
  chmod 0644 "${pkg_root}/usr/lib/modprobe.d/90-headless-vendor-fw.conf"
}

pkg_stage_device_overlays() {
  local distro="$1" device_dir="$2" pkg_root="$3"
  DEVICE_SERVICES=()
  EXTRA_CONFFILES=()
  local overlay_trees=("${device_dir}/overlay")
  if [[ "${distro}" == "arch" ]]; then
    overlay_trees+=("${device_dir}/arch/overlay")
  fi
  local overlay_tree src rel dst
  for overlay_tree in "${overlay_trees[@]}"; do
    [[ -d "${overlay_tree}" ]] || continue
    while IFS= read -r -d '' src; do
      rel="${src#"${overlay_tree}/"}"
      case "${rel}" in
        etc/modprobe.d/*|etc/udev/rules.d/*|etc/sysctl.d/*|etc/tmpfiles.d/*|etc/modules-load.d/*)
          dst="${pkg_root}/usr/lib/${rel#etc/}"
          ;;
        etc/systemd/system/*)
          dst="${pkg_root}/usr/lib/${rel#etc/}"
          if [[ "${rel}" == etc/systemd/system/*.service && "${rel}" != *@.service ]] && grep -q '^\[Install\]' "${src}"; then
            DEVICE_SERVICES+=("${rel##*/}")
          fi
          ;;
        etc/*)
          dst="${pkg_root}/${rel}"
          if [[ "${distro}" == "arch" ]]; then
            EXTRA_CONFFILES+=("${rel}")
          else
            EXTRA_CONFFILES+=("/${rel}")
          fi
          ;;
        usr/local/bin/*)
          dst="${pkg_root}/usr/bin/${rel#usr/local/bin/}"
          ;;
        usr/local/sbin/*)
          if [[ "${distro}" == "arch" ]]; then
            dst="${pkg_root}/usr/bin/${rel#usr/local/sbin/}"
          else
            dst="${pkg_root}/usr/sbin/${rel#usr/local/sbin/}"
          fi
          ;;
        usr/sbin/*)
          if [[ "${distro}" == "arch" ]]; then
            dst="${pkg_root}/usr/bin/${rel#usr/sbin/}"
          else
            dst="${pkg_root}/${rel}"
          fi
          ;;
        *)
          dst="${pkg_root}/${rel}"
          ;;
      esac
      install -d -m 0755 "$(dirname "${dst}")"
      if [[ "${dst}" == "${pkg_root}/usr/lib/systemd/system/"* ]]; then
        if [[ "${distro}" == "arch" ]]; then
          sed -e 's|/usr/local/sbin/|/usr/bin/|g' \
              -e 's|/usr/local/bin/|/usr/bin/|g' \
              -e 's|/usr/sbin/|/usr/bin/|g' \
              "${src}" > "${dst}"
        else
          sed -e 's|/usr/local/sbin/|/usr/sbin/|g' \
              -e 's|/usr/local/bin/|/usr/bin/|g' \
              "${src}" > "${dst}"
        fi
        chmod 0644 "${dst}"
      elif [[ -x "${src}" ]]; then
        install -m 0755 "${src}" "${dst}"
      else
        install -m 0644 "${src}" "${dst}"
      fi
    done < <(find "${overlay_tree}" -type f -print0 | LC_ALL=C sort -z)
  done
}

# Single canonical SoC accelerator runtime selection & staging helpers shared by
# packages/device/build-{deb,arch-pkg}.sh and rootfs/arch/build.sh.
pkg_select_device_runtimes() {
  local strict="${1:-0}"
  local accel=0 lga=0 spec rname rvar enabled
  case "${DEVICE_SOC:-}" in
    gs101) accel=1 ;;
    lga) accel=1 lga=1 ;;
  esac
  RUNTIMES=()
  if [[ "${SKIP_RUNTIMES:-0}" != "1" ]]; then
    for spec in "tpu:${accel}" "lm:${lga}" "vpu:${lga}" "gxp:${lga}" "camera:${accel}" "gpu:${accel}" "sensors:${accel}" "gnss:${accel}"; do
      rname="${spec%:*}"
      rvar="BUILD_${rname^^}_RUNTIME"
      enabled="${!rvar:-${spec#*:}}"
      if [[ "${strict}" == "1" && ! "${enabled}" =~ ^[01]$ ]]; then
        echo "ERROR: ${rvar} must be 0 or 1" >&2
        exit 1
      fi
      if [[ "${enabled}" == "1" ]]; then
        RUNTIMES+=("${rname}")
      fi
    done
  fi
}

pkg_stage_device_runtimes() {
  local repo_root="$1" pkg_root="$2" work_dir="$3" runtime_root="${4:-}"
  local rname dest_dir rstage
  for rname in "${RUNTIMES[@]}"; do
    dest_dir="${pkg_root}/usr/lib/headless-phone/${rname}"
    install -d -m 0755 "${dest_dir}"
    if [[ -n "${runtime_root}" && -d "${runtime_root}/${rname}" ]]; then
      cp -a "${runtime_root}/${rname}/." "${dest_dir}/"
    else
      rstage="${work_dir}/rt-${rname}"
      mkdir -p "${rstage}"
      bash "${repo_root}/tools/${rname}/build.sh" "${rstage}"
      cp -a "${rstage}/." "${dest_dir}/"
    fi
    find "${dest_dir}" -type d -exec chmod 0755 {} +
    find "${dest_dir}" -type f -exec chmod 0755 {} +
  done
}

# ---- Shared kernel package helpers ----

pkg_kernel_required_boot_partitions() {
  local parts=("boot")
  [[ "${HAS_INIT_BOOT:-0}" == "1" ]] && parts+=("init_boot")
  if [[ "${HAS_VENDOR_BOOT:-}" == "1" || ( -z "${HAS_VENDOR_BOOT:-}" && "${BOOT_HEADER_VERSION:-4}" -ge 3 ) ]]; then
    parts+=("vendor_boot")
  fi
  [[ "${HAS_VENDOR_KERNEL_BOOT:-0}" == "1" ]] && parts+=("vendor_kernel_boot")
  [[ "${HAS_DTBO:-1}" == "1" ]] && parts+=("dtbo")
  REQUIRED_BOOT_PARTITIONS="$(IFS=,; echo "${parts[*]}")"
}

pkg_kernel_parse_manifest() {
  local boot_dir="$1" device="$2"
  local manifest_meta
  manifest_meta="$(python3 - "${boot_dir}" "${device}" <<'PY'
import json, pathlib, re, sys

boot_dir = pathlib.Path(sys.argv[1])
want_dev = sys.argv[2]

def check_safe_basename(name: object, label: str) -> str:
    if not isinstance(name, str) or not name:
        raise SystemExit(f"ERROR: invalid {label}: {name!r}")
    if name.startswith("-") or "/" in name or "\\" in name or ".." in name or name == ".":
        raise SystemExit(f"ERROR: unsafe {label}: {name!r}")
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,255}", name):
        raise SystemExit(f"ERROR: disallowed characters in {label}: {name!r}")
    return name

def check_safe_checksum_path(name: object, label: str) -> str:
    if not isinstance(name, str) or not name:
        raise SystemExit(f"ERROR: invalid {label}: {name!r}")
    if name.startswith("/") or name.endswith("/") or "\\" in name:
        raise SystemExit(f"ERROR: unsafe {label}: {name!r}")
    parts = name.split("/")
    if len(parts) == 1:
        return check_safe_basename(parts[0], label)
    if parts[0] not in ("sources", "licenses"):
        raise SystemExit(f"ERROR: unexpected subdirectory in {label}: {name!r}")
    for comp in parts:
        if not comp or comp in (".", "..") or comp.startswith("-"):
            raise SystemExit(f"ERROR: unsafe path component in {label}: {name!r}")
        if not re.fullmatch(r"[A-Za-z0-9._+@~:-]{1,255}", comp):
            raise SystemExit(f"ERROR: disallowed characters in {label}: {name!r}")
    return name

def check_regular_non_symlink(name: str, label: str) -> pathlib.Path:
    cur = boot_dir
    parts = name.split("/")
    for comp in parts[:-1]:
        cur = cur / comp
        if cur.is_symlink() or not cur.is_dir():
            raise SystemExit(f"ERROR: {label} parent must be a non-symlink directory: {cur}")
    p = cur / parts[-1]
    if p.is_symlink() or not p.is_file():
        raise SystemExit(f"ERROR: {label} must be a non-symlink regular file: {p}")
    return p

sums_path = check_regular_non_symlink("SHA256SUMS.txt", "SHA256SUMS.txt")
manifest_path = check_regular_non_symlink("boot-manifest.json", "boot-manifest.json")

checksummed: dict[str, str] = {}
for lineno, line in enumerate(sums_path.read_text(encoding="utf-8").splitlines(), start=1):
    m_sum = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
    if not m_sum:
        raise SystemExit(f"ERROR: malformed SHA256SUMS.txt line {lineno}: {line!r}")
    digest, fname = m_sum.group(1).lower(), m_sum.group(2)
    check_safe_checksum_path(fname, f"SHA256SUMS.txt entry (line {lineno})")
    if fname in checksummed:
        raise SystemExit(f"ERROR: duplicate SHA256SUMS.txt entry: {fname!r}")
    check_regular_non_symlink(fname, f"SHA256SUMS.txt target {fname!r}")
    checksummed[fname] = digest
if not checksummed:
    raise SystemExit("ERROR: SHA256SUMS.txt contains no entries")

m = json.loads(manifest_path.read_text(encoding="utf-8"))
if not isinstance(m, dict) or m.get("schema_version") != 1:
    raise SystemExit("ERROR: unsupported boot-manifest.json schema_version")
if m.get("device") != want_dev:
    raise SystemExit(f"ERROR: boot-manifest.json device={m.get('device')!r} != {want_dev!r}")
kver = str(m.get("kernel_release") or "").strip()
if not kver or ".." in kver or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", kver):
    raise SystemExit(f"ERROR: invalid kernel_release {kver!r}")
# Canonical package suffix character set matching boot-ctl:_kver_to_pkg_suffix.
kver_pkg = re.sub(r"[^a-z0-9.+-]+", "-", kver.lower()).strip("-")

raw_images = m.get("images")
if not isinstance(raw_images, list) or not raw_images:
    raise SystemExit("ERROR: boot-manifest.json contains no images")
imgs: list[str] = []
seen_imgs: set[str] = set()
img_declared_shas: dict[str, str] = {}
for entry in raw_images:
    if not isinstance(entry, dict):
        raise SystemExit("ERROR: invalid boot-manifest.json image entry")
    fname = check_safe_basename(entry.get("file"), "boot-manifest.json image filename")
    if fname in ("boot-manifest.json", "SHA256SUMS.txt"):
        raise SystemExit(f"ERROR: reserved filename in boot-manifest.json images: {fname!r}")
    if fname in seen_imgs:
        raise SystemExit(f"ERROR: duplicate image filename in boot-manifest.json: {fname!r}")
    seen_imgs.add(fname)
    imgs.append(fname)
    if "sha256" in entry and entry["sha256"] is not None:
        if not isinstance(entry["sha256"], str):
            raise SystemExit(f"ERROR: invalid sha256 in boot-manifest.json for {fname!r}")
        img_declared_shas[fname] = entry["sha256"].lower()

mod_tar_name = check_safe_basename(f"modules-{kver}.tar.zst", "modules archive")

for req_name in (*imgs, "boot-manifest.json", mod_tar_name):
    check_regular_non_symlink(req_name, f"required boot artifact {req_name!r}")
    if req_name not in checksummed:
        raise SystemExit(f"ERROR: {req_name!r} is not covered by SHA256SUMS.txt")
for fname, declared_sha in img_declared_shas.items():
    if checksummed[fname] != declared_sha:
        raise SystemExit(f"ERROR: boot-manifest.json sha256 mismatch with SHA256SUMS.txt for {fname!r}")

print(kver)
print(kver_pkg)
print(" ".join(imgs))
PY
)"
  { IFS= read -r KVER; IFS= read -r KVER_PKG; IFS= read -r IMG_FILES; } <<< "${manifest_meta}"
  MOD_TAR="${boot_dir}/modules-${KVER}.tar.zst"
  if [[ -L "${MOD_TAR}" || ! -f "${MOD_TAR}" ]]; then
    echo "ERROR: missing or non-regular modules archive: ${MOD_TAR}" >&2
    exit 1
  fi
  (cd "${boot_dir}" && sha256sum -c SHA256SUMS.txt >/dev/null)
}

pkg_kernel_stage_modules_and_boot() {
  local distro="$1" boot_dir="$2" ver_root="$3" work_dir="$4"
  local boot_dest="${ver_root}/usr/lib/headless-phone/boot/${KVER}"
  local mod_tmp="${work_dir}/mods"
  mkdir -p "${mod_tmp}"
  tar --zstd -xf "${MOD_TAR}" -C "${mod_tmp}"
  if [[ -f "${mod_tmp}/lib/modules/${KVER}/modules.dep" ]]; then
    mv "${mod_tmp}/lib/modules/${KVER}" "${ver_root}/usr/lib/modules/${KVER}"
  elif [[ -f "${mod_tmp}/usr/lib/modules/${KVER}/modules.dep" ]]; then
    mv "${mod_tmp}/usr/lib/modules/${KVER}" "${ver_root}/usr/lib/modules/${KVER}"
  else
    echo "ERROR: ${MOD_TAR} does not contain lib/modules/${KVER}/modules.dep" >&2
    exit 1
  fi

  if [[ "${distro}" == "arch" && ! -f "${ver_root}/usr/lib/modules/${KVER}/modules.order" ]]; then
    # Arch's 60-depmod.hook deletes modules.dep when modules.order is absent.
    : > "${ver_root}/usr/lib/modules/${KVER}/modules.order"
    chmod 0644 "${ver_root}/usr/lib/modules/${KVER}/modules.order"
  fi

  read -r MOD_TREE_SHA256 MOD_KO_SHA256 < <(
    python3 - "${ver_root}/usr/lib/modules/${KVER}" <<'PY'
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
  printf '%s\n' "${MOD_TREE_SHA256}" > "${boot_dest}/modules.sha256"
  printf '%s\n' "${MOD_KO_SHA256}" > "${boot_dest}/modules-ko.sha256"
  chmod 0644 "${boot_dest}/modules.sha256" "${boot_dest}/modules-ko.sha256"

  install -m 0644 "${boot_dir}/boot-manifest.json" "${boot_dest}/boot-manifest.json"
  local img_arr=() img
  read -ra img_arr <<< "${IMG_FILES}"
  for img in "${img_arr[@]}"; do
    install -m 0644 "${boot_dir}/${img}" "${boot_dest}/${img}"
  done
  (
    cd "${boot_dest}"
    LC_ALL=C sha256sum -- "${img_arr[@]}" boot-manifest.json > SHA256SUMS.txt
  )
  chmod 0644 "${boot_dest}/SHA256SUMS.txt"
}

# ---- Shared upstream btop tarball fetch/verify with safe caching ----

PKG_CACHE_TMP_FILES=()

pkg_cleanup_cache_tmps() {
  if (( ${#PKG_CACHE_TMP_FILES[@]} )); then
    rm -f -- "${PKG_CACHE_TMP_FILES[@]}"
    PKG_CACHE_TMP_FILES=()
  fi
}

pkg_fetch_verify_btop_tarball() {
  local work_dir="$1" version="$2" url="$3" want_sha="$4"
  local tarball_name="btop-${version}.tar.gz"
  local work_tar="${work_dir}/${tarball_name}"
  local got_sha

  if [[ -n "${TARBALL_CACHE:-}" ]]; then
    local cache_dir="${TARBALL_CACHE}"
    [[ "${cache_dir}" == /* ]] || cache_dir="${PWD}/${cache_dir}"
    command -v flock >/dev/null || { echo "ERROR: missing host tool: flock (required when TARBALL_CACHE is set)" >&2; exit 1; }
    mkdir -p "${cache_dir}"
    local cache_tar="${cache_dir}/${tarball_name}"
    local lock_fd cache_valid=0 tmp_tar
    exec {lock_fd}<"${cache_dir}"
    flock "${lock_fd}"
    if [[ -f "${cache_tar}" ]]; then
      cp -f --reflink=auto -- "${cache_tar}" "${work_tar}"
      got_sha="$(sha256sum "${work_tar}" | awk '{print $1}')"
      if [[ "${got_sha}" == "${want_sha}" ]]; then
        cache_valid=1
      else
        echo "WARN: cached ${tarball_name} failed SHA-256 verification; refreshing cache once..." >&2
        rm -f -- "${work_tar}"
      fi
    fi
    if (( cache_valid == 0 )); then
      echo "Downloading ${url}..."
      tmp_tar="$(mktemp "${cache_dir}/.btop-tar.XXXXXX")"
      PKG_CACHE_TMP_FILES+=("${tmp_tar}")
      curl -fsSL --retry 3 "${url}" -o "${tmp_tar}"
      got_sha="$(sha256sum "${tmp_tar}" | awk '{print $1}')"
      if [[ "${got_sha}" != "${want_sha}" ]]; then
        rm -f -- "${tmp_tar}"
        PKG_CACHE_TMP_FILES=()
        flock -u "${lock_fd}"
        exec {lock_fd}<&-
        echo "ERROR: upstream btop tarball SHA-256 mismatch! got=${got_sha}, want=${want_sha}" >&2
        exit 1
      fi
      chmod 0644 "${tmp_tar}"
      cp -f --reflink=auto -- "${tmp_tar}" "${work_tar}"
      mv -f "${tmp_tar}" "${cache_tar}"
      PKG_CACHE_TMP_FILES=()
    fi
    flock -u "${lock_fd}"
    exec {lock_fd}<&-
  else
    echo "Downloading ${url}..."
    curl -fsSL --retry 3 "${url}" -o "${work_tar}.tmp"
    got_sha="$(sha256sum "${work_tar}.tmp" | awk '{print $1}')"
    if [[ "${got_sha}" != "${want_sha}" ]]; then
      rm -f -- "${work_tar}.tmp"
      echo "ERROR: upstream btop tarball SHA-256 mismatch! got=${got_sha}, want=${want_sha}" >&2
      exit 1
    fi
    mv -f "${work_tar}.tmp" "${work_tar}"
  fi

  TARBALL_PATH="${work_tar}"
  echo "Verified upstream btop tarball SHA-256: ${want_sha}"
}

# ---- Shared hardened Arch Linux ARM chroot bootstrap, cache, and runner ----

pkg_alarm_init_namespace() {
  local mode="${1:-auto}"
  if [[ "${mode}" == "auto" ]]; then
    if (( EUID == 0 )); then mode="root"; else mode="unshare"; fi
  fi
  BOOTSTRAP_MODE="${mode}"
  case "${BOOTSTRAP_MODE}" in
    root)
      (( EUID == 0 )) || { echo "ERROR: BOOTSTRAP_MODE=root requires root" >&2; exit 1; }
      ALARM_NS=()
      ;;
    unshare)
      ALARM_NS=(unshare --user --map-auto --map-root-user --mount --pid --fork --kill-child)
      ;;
    *)
      echo "ERROR: unsupported BOOTSTRAP_MODE '${BOOTSTRAP_MODE}' (use auto, unshare, or root)" >&2
      exit 1
      ;;
  esac

  if [[ "$(uname -m)" != "aarch64" ]]; then
    local prev_nullglob=0 bf binfmts=() ok=0
    shopt -q nullglob && prev_nullglob=1
    shopt -s nullglob
    binfmts=(/proc/sys/fs/binfmt_misc/qemu-aarch64*)
    (( prev_nullglob )) || shopt -u nullglob
    for bf in "${binfmts[@]}"; do
      if grep -qs '^enabled' "${bf}"; then
        ok=1
        break
      fi
    done
    if (( ok == 0 )); then
      echo "ERROR: install qemu-user with aarch64 binfmt_misc support (or run on an aarch64 host)" >&2
      exit 1
    fi
  fi

  "${ALARM_NS[@]}" unshare --mount --pid --fork true || {
    echo "ERROR: cannot create build namespace (check subuid/subgid and mount permissions)" >&2
    exit 1
  }
}

pkg_fetch_verify_alarm_tarball() {
  local repo_root="$1" work_dir="$2"
  local key="${repo_root}/rootfs/arch/keys/alarm-builder.asc"
  local default_url="https://mirrors.dotsrc.org/archlinuxarm/os/ArchLinuxARM-aarch64-latest.tar.gz"
  local alarm_url="${ALARM_URL:-${default_url}}"

  mkdir -m 0700 "${work_dir}/gpg"
  local key_colons pub_count fpr
  key_colons="$(gpg --homedir "${work_dir}/gpg" --batch --with-colons --show-keys "${key}")"
  pub_count="$(printf '%s\n' "${key_colons}" | awk -F: '/^pub:/{n++} END{print n+0}')"
  [[ "${pub_count}" == "1" ]] || { echo "ERROR: expected exactly 1 primary key in ALARM signing keyring (got ${pub_count})" >&2; exit 1; }
  fpr="$(printf '%s\n' "${key_colons}" | awk -F: '/^pub:/{primary=1} /^fpr:/ && primary {print $10; primary=0}')"
  [[ "${fpr}" == "68B3537F39A313B3E574D06777193F152BDBE6A6" ]] || { echo "ERROR: unexpected ALARM signing key: ${fpr}" >&2; exit 1; }
  gpg --batch --dearmor < "${key}" > "${work_dir}/alarm.gpg"

  local keyring
  keyring="$(realpath "${work_dir}/alarm.gpg")"
  local work_tar="${work_dir}/alarm.tar.gz"
  local work_sig="${work_dir}/alarm.tar.gz.sig"

  if [[ -n "${ALARM_CACHE:-}" && "${alarm_url}" != file://* ]]; then
    local cache_dir="${ALARM_CACHE}"
    [[ "${cache_dir}" == /* ]] || cache_dir="${PWD}/${cache_dir}"
    command -v flock >/dev/null || { echo "ERROR: missing host tool: flock (required when ALARM_CACHE is set)" >&2; exit 1; }
    mkdir -p "${cache_dir}"
    local cache_tar cache_sig url_hash
    if [[ "${alarm_url}" == "${default_url}" ]]; then
      cache_tar="${cache_dir}/ArchLinuxARM-aarch64-latest.tar.gz"
    else
      url_hash="$(printf '%s' "${alarm_url}" | sha256sum | awk '{print substr($1, 1, 16)}')"
      cache_tar="${cache_dir}/ArchLinuxARM-aarch64-${url_hash}.tar.gz"
    fi
    cache_sig="${cache_tar}.sig"
    local lock_fd cache_valid=0 tmp_sig tmp_tar
    exec {lock_fd}<"${cache_dir}"
    flock "${lock_fd}"
    if [[ -f "${cache_tar}" && -f "${cache_sig}" ]]; then
      cp -f -- "${cache_sig}" "${work_sig}"
      cp -f --reflink=auto -- "${cache_tar}" "${work_tar}"
      if gpgv --keyring "${keyring}" "${work_sig}" "${work_tar}" >/dev/null 2>&1; then
        cache_valid=1
      else
        echo "WARN: cached Arch Linux ARM archive failed GPG verification; refreshing cache once..." >&2
        rm -f -- "${work_sig}" "${work_tar}"
      fi
    fi
    if (( cache_valid == 0 )); then
      tmp_sig="$(mktemp "${cache_dir}/.alarm-sig.XXXXXX")"
      tmp_tar="$(mktemp "${cache_dir}/.alarm-tar.XXXXXX")"
      PKG_CACHE_TMP_FILES+=("${tmp_sig}" "${tmp_tar}")
      curl -fsSL --retry 3 -o "${tmp_sig}" "${alarm_url}.sig"
      curl -fsSL --retry 3 -o "${tmp_tar}" "${alarm_url}"
      gpgv --keyring "${keyring}" "${tmp_sig}" "${tmp_tar}"
      chmod 0644 "${tmp_sig}" "${tmp_tar}"
      cp -f -- "${tmp_sig}" "${work_sig}"
      cp -f --reflink=auto -- "${tmp_tar}" "${work_tar}"
      mv -f "${tmp_sig}" "${cache_sig}"
      mv -f "${tmp_tar}" "${cache_tar}"
      PKG_CACHE_TMP_FILES=()
    fi
    flock -u "${lock_fd}"
    exec {lock_fd}<&-
  else
    curl -fsSL --retry 3 -o "${work_sig}" "${alarm_url}.sig"
    curl -fsSL --retry 3 -o "${work_tar}" "${alarm_url}"
  fi
  gpgv --keyring "${keyring}" "${work_sig}" "${work_tar}"
  ALARM_TAR="${work_tar}"
  ALARM_FPR="${fpr}"
}

pkg_run_alarm_chroot() {
  local root="$1" script_in_chroot="$2"; shift 2
  unshare --mount --pid --fork --kill-child bash -euo pipefail -c '
    root="$1" script="$2"; shift 2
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
      TERM=dumb LANG=C.UTF-8 /bin/bash "$script" "$@"
  ' _ "${root}" "${script_in_chroot}" "$@"
}
export -f pkg_run_alarm_chroot
