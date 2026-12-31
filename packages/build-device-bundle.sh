#!/usr/bin/env bash
# Build a deterministic per-device, per-distro package bundle for decoupled base rootfs flashing:
#
#   headless-phone-device-pkgs-<device>-<distro>.tar
#
# Contents:
#   - manifest.json (schema_version=1: device, distro, version, required_system_version,
#                    kernel_release, signed, capabilities, enable_services, disable_services, packages[])
#   - SHA256SUMS.txt
#   - headless-phone-device-<device>*
#   - headless-phone-kernel-<device>-<kver>*
#   - headless-phone-kernel-<device>*
#   - optional extra packages (--extra-pkg <path>)
#   - optional detached GPG signatures (*.sig) when --gpg-homedir & --gpg-key-id are provided
#
# The outer archive is intentionally uncompressed POSIX tar because the inner .deb (xz)
# and .pkg.tar.zst (zstd) payloads are already compressed.
#
# Usage:
#   packages/build-device-bundle.sh --device <codename> --distro <debian|arch> \
#     --boot-dir <dir> --version <ver> [--pkgrel <rel>] \
#     [--device-pkg <path>] [--kernel-pkg-dir <dir>] [--extra-pkg <path>]... \
#     [--runtime-root <dir>] [--skip-runtimes] [--topology-bin <path>] \
#     [--topology-source-out <path>] [--skip-topology] \
#     [--gpg-homedir <dir> --gpg-key-id <fpr>] [--pkgs-out <dir>] [out_dir]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

DEVICE=""
DISTRO="debian"
BOOT_DIR=""
VERSION=""
PKGREL=""
DEVICE_PKG=""
KERNEL_PKG_DIR=""
EXTRA_PKGS=()
RUNTIME_ROOT=""
SKIP_RUNTIMES="0"
TOPOLOGY_BIN=""
TOPOLOGY_SOURCE_OUT=""
SKIP_TOPOLOGY="0"
GPG_HOMEDIR=""
GPG_KEY_ID=""
PKGS_OUT=""
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: packages/build-device-bundle.sh --device <codename> --distro <debian|arch> \
  --boot-dir <dir> --version <ver> [options] [out_dir]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --device) DEVICE="${2:-}"; shift 2 ;;
    --distro) DISTRO="${2:-}"; shift 2 ;;
    --boot-dir) BOOT_DIR="${2:-}"; shift 2 ;;
    --version) VERSION="${2:-}"; shift 2 ;;
    --pkgrel) PKGREL="${2:-}"; shift 2 ;;
    --device-pkg) DEVICE_PKG="${2:-}"; shift 2 ;;
    --kernel-pkg-dir) KERNEL_PKG_DIR="${2:-}"; shift 2 ;;
    --extra-pkg) EXTRA_PKGS+=("${2:-}"); shift 2 ;;
    --runtime-root) RUNTIME_ROOT="${2:-}"; shift 2 ;;
    --skip-runtimes) SKIP_RUNTIMES="1"; shift ;;
    --topology-bin) TOPOLOGY_BIN="${2:-}"; shift 2 ;;
    --topology-source-out) TOPOLOGY_SOURCE_OUT="${2:-}"; shift 2 ;;
    --skip-topology) SKIP_TOPOLOGY="1"; shift ;;
    --gpg-homedir) GPG_HOMEDIR="${2:-}"; shift 2 ;;
    --gpg-key-id) GPG_KEY_ID="${2:-}"; shift 2 ;;
    --pkgs-out) PKGS_OUT="${2:-}"; shift 2 ;;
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
if [[ "${DISTRO}" != "debian" && "${DISTRO}" != "arch" ]]; then
  echo "ERROR: unsupported --distro '${DISTRO}' (use debian or arch)" >&2
  exit 2
fi
if [[ ! -d "${BOOT_DIR}" || ! -f "${BOOT_DIR}/boot-manifest.json" ]]; then
  echo "ERROR: --boot-dir must exist and contain boot-manifest.json: ${BOOT_DIR}" >&2
  exit 1
fi
if [[ -n "${GPG_HOMEDIR}" || -n "${GPG_KEY_ID}" ]]; then
  if [[ -z "${GPG_HOMEDIR}" || -z "${GPG_KEY_ID}" ]]; then
    echo "ERROR: --gpg-homedir and --gpg-key-id must be passed together" >&2
    exit 2
  fi
fi

DEVICE_DIR="${REPO_ROOT}/devices/${DEVICE}"
DEVICE_ENV="${DEVICE_DIR}/device.env"
if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

unset SUPPORTED_DISTROS ARCH_VERIFICATION_STATUS DEBIAN_ENABLE_SERVICES ARCH_ENABLE_SERVICES \
  DISABLE_SERVICES AUDIOREACH_TPLG_BUILD AUDIOREACH_TPLG_REPO AUDIOREACH_TPLG_COMMIT
# shellcheck source=/dev/null
source "${REPO_ROOT}/kernel/VERSIONS.env"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/device-bundles/${DEVICE}}"
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "${REPO_ROOT}" log -1 --format=%ct 2>/dev/null || date +%s)}"
export TZ="UTC"
export LC_ALL="C"

WORK_DIR="$(mktemp -d "/tmp/headless-devbundle-${DEVICE}-${DISTRO}-XXXXXX")"
trap 'rm -rf "${WORK_DIR}"' EXIT
STAGE="${WORK_DIR}/stage"
BUILD_PKGS="${WORK_DIR}/built"
mkdir -p "${STAGE}" "${BUILD_PKGS}"

# 1. Resolve canonical version strings and build (or reuse) device + kernel packages.
REQUIRED_SYS_VER="${VERSION}"
PKG_FMT="deb"
if [[ "${DISTRO}" == "arch" ]]; then
  PKG_FMT="arch"
  VER_ARGS=(sanitize-version "${VERSION}")
  if [[ -n "${PKGREL}" ]]; then
    VER_ARGS+=(--pkgrel "${PKGREL}")
  fi
  read -r ARCH_PKGVER ARCH_PKGREL < <(python3 "${REPO_ROOT}/packages/_arch_pkg.py" "${VER_ARGS[@]}")
  REQUIRED_SYS_VER="${ARCH_PKGVER}-${ARCH_PKGREL}"
fi

BOOT_KVER_PKG="$(python3 - "${BOOT_DIR}/boot-manifest.json" "${DEVICE}" <<'PY'
import json, pathlib, re, sys
m = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if m.get("device") != sys.argv[2]:
    raise SystemExit(f"ERROR: boot-manifest.json device={m.get('device')!r} != {sys.argv[2]!r}")
kver = str(m.get("kernel_release") or "").strip()
if not kver:
    raise SystemExit("ERROR: boot-manifest.json missing kernel_release")
print(re.sub(r"[^a-z0-9.+-]+", "-", kver.lower()).strip("-"))
PY
)"
EXPECTED_VER_KERNEL_PKG="headless-phone-kernel-${DEVICE}-${BOOT_KVER_PKG}"
EXPECTED_META_KERNEL_PKG="headless-phone-kernel-${DEVICE}"
EXPECTED_PKG_VER="${REQUIRED_SYS_VER}"
EXPECTED_PKG_ARCH="arm64"
if [[ "${DISTRO}" == "arch" ]]; then
  EXPECTED_PKG_ARCH="aarch64"
fi

_inspect_pkg_meta() {
  local pkg_path="$1"
  if [[ "${DISTRO}" == "debian" ]]; then
    local pname pver parch pdeps
    pname="$(dpkg-deb -f "${pkg_path}" Package)"
    pver="$(dpkg-deb -f "${pkg_path}" Version)"
    parch="$(dpkg-deb -f "${pkg_path}" Architecture)"
    pdeps="$(dpkg-deb -f "${pkg_path}" Depends)"
    printf '%s\t%s\t%s\t%s\n' "${pname}" "${pver}" "${parch}" "${pdeps}"
  else
    tar --zstd -xOf "${pkg_path}" .PKGINFO 2>/dev/null | python3 -c '
import sys
name = ver = arch = ""
deps = []
for ln in sys.stdin:
    if " = " not in ln:
        continue
    k, v = ln.strip().split(" = ", 1)
    if k == "pkgname": name = v
    elif k == "pkgver": ver = v
    elif k == "arch": arch = v
    elif k == "depend": deps.append(v)
print(name, ver, arch, ", ".join(deps), sep="\t")
'
  fi
}

_has_exact_dep() {
  local deps_csv="$1"
  local want="$2"
  local item trimmed
  IFS=',' read -r -a _dep_items <<< "${deps_csv}"
  for item in "${_dep_items[@]}"; do
    trimmed="${item#"${item%%[![:space:]]*}"}"
    trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
    if [[ "${trimmed}" == "${want}" ]]; then
      return 0
    fi
  done
  return 1
}

if [[ "${DISTRO}" == "debian" ]]; then
  EXPECTED_SYS_DEP="headless-phone-system (= ${EXPECTED_PKG_VER})"
  EXPECTED_KVER_DEP="${EXPECTED_VER_KERNEL_PKG} (= ${EXPECTED_PKG_VER})"
else
  EXPECTED_SYS_DEP="headless-phone-system=${EXPECTED_PKG_VER}"
  EXPECTED_KVER_DEP="${EXPECTED_VER_KERNEL_PKG}=${EXPECTED_PKG_VER}"
fi

if [[ -n "${DEVICE_PKG}" ]]; then
  [[ -f "${DEVICE_PKG}" ]] || { echo "ERROR: --device-pkg not found: ${DEVICE_PKG}" >&2; exit 1; }
  IFS=$'\t' read -r DEV_META_NAME DEV_META_VER DEV_META_ARCH DEV_META_DEPS < <(_inspect_pkg_meta "${DEVICE_PKG}")
  if [[ "${DEV_META_NAME}" != "headless-phone-device-${DEVICE}" || "${DEV_META_VER}" != "${EXPECTED_PKG_VER}" || "${DEV_META_ARCH}" != "${EXPECTED_PKG_ARCH}" ]]; then
    echo "ERROR: --device-pkg ${DEVICE_PKG} metadata mismatch (got ${DEV_META_NAME} ${DEV_META_VER} ${DEV_META_ARCH}, expected headless-phone-device-${DEVICE} ${EXPECTED_PKG_VER} ${EXPECTED_PKG_ARCH})" >&2
    exit 1
  fi
  if ! _has_exact_dep "${DEV_META_DEPS}" "${EXPECTED_SYS_DEP}"; then
    echo "ERROR: --device-pkg ${DEVICE_PKG} does not depend on '${EXPECTED_SYS_DEP}' (Depends: ${DEV_META_DEPS})" >&2
    exit 1
  fi
  install -m 0644 "${DEVICE_PKG}" "${STAGE}/$(basename "${DEVICE_PKG}")"
  DEVICE_PKG_NAME="$(basename "${DEVICE_PKG}")"
else
  DEV_ARGS=(--device "${DEVICE}" --version "${VERSION}")
  if [[ "${DISTRO}" == "arch" && -n "${PKGREL}" ]]; then
    DEV_ARGS=(--device "${DEVICE}" --version "${ARCH_PKGVER}" --pkgrel "${ARCH_PKGREL}")
  fi
  [[ -n "${RUNTIME_ROOT}" ]] && DEV_ARGS+=(--runtime-root "${RUNTIME_ROOT}")
  [[ "${SKIP_RUNTIMES}" == "1" ]] && DEV_ARGS+=(--skip-runtimes)
  [[ -n "${TOPOLOGY_BIN}" ]] && DEV_ARGS+=(--topology-bin "${TOPOLOGY_BIN}")
  [[ -n "${TOPOLOGY_SOURCE_OUT}" ]] && DEV_ARGS+=(--topology-source-out "${TOPOLOGY_SOURCE_OUT}")
  [[ "${SKIP_TOPOLOGY}" == "1" ]] && DEV_ARGS+=(--skip-topology)
  if [[ "${DISTRO}" == "debian" ]]; then
    bash "${REPO_ROOT}/packages/device/build-deb.sh" "${DEV_ARGS[@]}" "${BUILD_PKGS}"
    BUILT_DEV="$(find "${BUILD_PKGS}" -maxdepth 1 -name "headless-phone-device-${DEVICE}_*.deb" -print -quit)"
  else
    bash "${REPO_ROOT}/packages/device/build-arch-pkg.sh" "${DEV_ARGS[@]}" "${BUILD_PKGS}"
    BUILT_DEV="$(find "${BUILD_PKGS}" -maxdepth 1 -name "headless-phone-device-${DEVICE}-*.pkg.tar.zst" -print -quit)"
  fi
  [[ -f "${BUILT_DEV}" ]] || { echo "ERROR: built device package not found" >&2; exit 1; }
  DEVICE_PKG_NAME="$(basename "${BUILT_DEV}")"
  install -m 0644 "${BUILT_DEV}" "${STAGE}/${DEVICE_PKG_NAME}"
fi

if [[ -n "${KERNEL_PKG_DIR}" ]]; then
  [[ -d "${KERNEL_PKG_DIR}" ]] || { echo "ERROR: --kernel-pkg-dir not found: ${KERNEL_PKG_DIR}" >&2; exit 1; }
  shopt -s nullglob
  if [[ "${DISTRO}" == "debian" ]]; then
    KPKGS=("${KERNEL_PKG_DIR}/headless-phone-kernel-${DEVICE}"*.deb)
  else
    KPKGS=()
    for cand in "${KERNEL_PKG_DIR}/headless-phone-kernel-${DEVICE}"*.pkg.tar.*; do
      [[ "${cand}" == *.sig ]] && continue
      KPKGS+=("${cand}")
    done
  fi
  shopt -u nullglob
else
  if [[ "${DISTRO}" == "debian" ]]; then
    bash "${REPO_ROOT}/packages/kernel/build-deb.sh" \
      --device "${DEVICE}" \
      --boot-dir "${BOOT_DIR}" \
      --version "${VERSION}" \
      "${BUILD_PKGS}"
    shopt -s nullglob
    KPKGS=("${BUILD_PKGS}/headless-phone-kernel-${DEVICE}"*.deb)
    shopt -u nullglob
  else
    K_ARGS=(--device "${DEVICE}" --boot-dir "${BOOT_DIR}" --version "${ARCH_PKGVER}" --pkgrel "${ARCH_PKGREL}")
    bash "${REPO_ROOT}/packages/kernel/build-arch-pkg.sh" "${K_ARGS[@]}" "${BUILD_PKGS}"
    shopt -s nullglob
    KPKGS=("${BUILD_PKGS}/headless-phone-kernel-${DEVICE}"*.pkg.tar.zst)
    shopt -u nullglob
  fi
fi

if (( ${#KPKGS[@]} != 2 )); then
  echo "ERROR: expected exactly 2 kernel packages (versioned + metapackage) for ${DEVICE} (${DISTRO}), found ${#KPKGS[@]}" >&2
  exit 1
fi

KERNEL_VER_NAME=""
KERNEL_META_NAME=""
for kp in "${KPKGS[@]}"; do
  kbase="$(basename "${kp}")"
  IFS=$'\t' read -r kpkg_name kpkg_ver kpkg_arch kpkg_deps < <(_inspect_pkg_meta "${kp}")
  if [[ "${kpkg_ver}" != "${EXPECTED_PKG_VER}" || "${kpkg_arch}" != "${EXPECTED_PKG_ARCH}" ]]; then
    echo "ERROR: kernel package ${kbase} version/arch mismatch (got ${kpkg_ver} ${kpkg_arch}, expected ${EXPECTED_PKG_VER} ${EXPECTED_PKG_ARCH})" >&2
    exit 1
  fi
  install -m 0644 "${kp}" "${STAGE}/${kbase}"
  if [[ "${kpkg_name}" == "${EXPECTED_META_KERNEL_PKG}" ]]; then
    if [[ -n "${KERNEL_META_NAME}" ]]; then
      echo "ERROR: duplicate kernel metapackage in kernel package inputs: ${KERNEL_META_NAME} and ${kbase}" >&2
      exit 1
    fi
    if ! _has_exact_dep "${kpkg_deps}" "${EXPECTED_KVER_DEP}"; then
      echo "ERROR: kernel metapackage ${kbase} does not depend on '${EXPECTED_KVER_DEP}' (Depends: ${kpkg_deps})" >&2
      exit 1
    fi
    KERNEL_META_NAME="${kbase}"
  elif [[ "${kpkg_name}" == "${EXPECTED_VER_KERNEL_PKG}" ]]; then
    if [[ -n "${KERNEL_VER_NAME}" ]]; then
      echo "ERROR: duplicate versioned kernel package in kernel package inputs: ${KERNEL_VER_NAME} and ${kbase}" >&2
      exit 1
    fi
    KERNEL_VER_NAME="${kbase}"
  else
    echo "ERROR: unexpected kernel package '${kpkg_name}' (${kbase}); expected '${EXPECTED_META_KERNEL_PKG}' or '${EXPECTED_VER_KERNEL_PKG}'" >&2
    exit 1
  fi
done
if [[ -z "${KERNEL_VER_NAME}" || -z "${KERNEL_META_NAME}" ]]; then
  echo "ERROR: could not distinguish versioned vs metapackage kernel packages in ${STAGE}" >&2
  exit 1
fi

EXTRA_NAMES=()
for ep in "${EXTRA_PKGS[@]}"; do
  [[ -f "${ep}" ]] || { echo "ERROR: --extra-pkg not found: ${ep}" >&2; exit 1; }
  ebase="$(basename "${ep}")"
  install -m 0644 "${ep}" "${STAGE}/${ebase}"
  EXTRA_NAMES+=("${ebase}")
done

SIGNED_FLAG="0"
if [[ -n "${GPG_HOMEDIR}" ]]; then
  SIGNED_FLAG="1"
fi

# 3. Resolve enabled/disabled services and runtime capabilities matching device.env.
ENABLE_SVCS=()
if [[ "${DISTRO}" == "debian" ]]; then
  if [[ -d "${DEVICE_DIR}/overlay/etc/systemd/system" ]]; then
    while IFS= read -r -d '' u; do
      ubase="$(basename "${u}")"
      if [[ "${ubase}" != *@.service ]] && grep -q '^\[Install\]' "${u}"; then
        ENABLE_SVCS+=("${ubase}")
      fi
    done < <(find "${DEVICE_DIR}/overlay/etc/systemd/system" -maxdepth 1 -type f -name '*.service' -print0 | LC_ALL=C sort -z)
  fi
  for svc in ${DEBIAN_ENABLE_SERVICES:-}; do
    ENABLE_SVCS+=("${svc}")
  done
else
  for tree in "${DEVICE_DIR}/overlay/etc/systemd/system" "${DEVICE_DIR}/arch/overlay/etc/systemd/system"; do
    [[ -d "${tree}" ]] || continue
    while IFS= read -r -d '' u; do
      ubase="$(basename "${u}")"
      if [[ "${ubase}" != *@.service ]] && grep -q '^\[Install\]' "${u}"; then
        ENABLE_SVCS+=("${ubase}")
      fi
    done < <(find "${tree}" -maxdepth 1 -type f -name '*.service' -print0 | LC_ALL=C sort -z)
  done
  if [[ -f "${DEVICE_DIR}/arch/services.txt" ]]; then
    while IFS= read -r svc; do
      svc="${svc%%#*}"
      svc="$(printf '%s' "${svc}" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
      [[ -n "${svc}" ]] && ENABLE_SVCS+=("${svc}")
    done < "${DEVICE_DIR}/arch/services.txt"
  fi
  for svc in ${ARCH_ENABLE_SERVICES:-}; do
    ENABLE_SVCS+=("${svc}")
  done
fi

# Derive advertised runtime capabilities from the actual packaged files in the staged device package
# so prebuilt --device-pkg inputs can never falsely advertise missing workers (e.g. WAVE6 VPU).
RUNTIMES=()
if [[ "${DISTRO}" == "debian" ]]; then
  DEV_PKG_FILES="$(dpkg-deb --fsys-tarfile "${STAGE}/${DEVICE_PKG_NAME}" | tar -tf -)"
else
  DEV_PKG_FILES="$(tar --zstd -tf "${STAGE}/${DEVICE_PKG_NAME}")"
fi
for rname in tpu lm vpu gxp camera gpu sensors gnss; do
  if [[ "${rname}" == "gnss" ]]; then
    want_pat='^(\./)?usr/lib/headless-phone/gnss/shim/libheadless_gnss_stubs\.so$'
  else
    want_pat="^(\./)?usr/lib/headless-phone/${rname}/headless-${rname}-worker$"
  fi
  if grep -Eq "${want_pat}" <<< "${DEV_PKG_FILES}"; then
    RUNTIMES+=("${rname}")
  fi
done

# 4. Generate manifest.json and SHA256SUMS.txt
python3 - \
  "${STAGE}" \
  "${BOOT_DIR}/boot-manifest.json" \
  "${DEVICE}" \
  "${DISTRO}" \
  "${PKG_FMT}" \
  "${VERSION}" \
  "${REQUIRED_SYS_VER}" \
  "${SIGNED_FLAG}" \
  "${DEVICE_PKG_NAME}" \
  "${KERNEL_VER_NAME}" \
  "${KERNEL_META_NAME}" \
  "${EXTRA_NAMES[*]:-}" \
  "${ENABLE_SVCS[*]:-}" \
  "${DISABLE_SERVICES:-}" \
  "${RUNTIMES[*]:-}" <<'PY'
import hashlib, json, pathlib, sys

stage = pathlib.Path(sys.argv[1])
boot_manifest = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
device = sys.argv[3]
distro = sys.argv[4]
pkg_fmt = sys.argv[5]
version = sys.argv[6]
req_sys_ver = sys.argv[7]
signed = sys.argv[8] == "1"
dev_pkg = sys.argv[9]
kver_pkg = sys.argv[10]
kmeta_pkg = sys.argv[11]
extras = [x for x in sys.argv[12].split() if x]
enable_svcs = sorted(set(x for x in sys.argv[13].split() if x))
disable_svcs = sorted(set(x for x in sys.argv[14].split() if x))
runtimes = sorted(set(x for x in sys.argv[15].split() if x))

if boot_manifest.get("device") != device:
    raise SystemExit(f"ERROR: boot-manifest.json device={boot_manifest.get('device')!r} != {device!r}")
kver = str(boot_manifest.get("kernel_release") or "").strip()
if not kver:
    raise SystemExit("ERROR: boot-manifest.json missing kernel_release")

def entry(fname: str, role: str) -> dict:
    fp = stage / fname
    data = fp.read_bytes()
    return {
        "filename": fname,
        "role": role,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }

packages = [entry(e, "extra") for e in extras]
packages.append(entry(dev_pkg, "device"))
packages.append(entry(kver_pkg, "kernel-versioned"))
packages.append(entry(kmeta_pkg, "kernel-meta"))

manifest = {
    "schema_version": 1,
    "device": device,
    "distro": distro,
    "package_format": pkg_fmt,
    "version": version,
    "required_system_version": req_sys_ver,
    "kernel_release": kver,
    "signed": signed,
    "capabilities": {
        "has_wave6_vpu_worker": "vpu" in runtimes,
        "runtimes": runtimes,
    },
    "enable_services": enable_svcs,
    "disable_services": disable_svcs,
    "packages": packages,
}
(stage / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY

# 4b. Optional detached GPG signatures (manifest.json + every package) BEFORE SHA256SUMS.txt
if [[ "${SIGNED_FLAG}" == "1" ]]; then
  for pname in "manifest.json" "${DEVICE_PKG_NAME}" "${KERNEL_VER_NAME}" "${KERNEL_META_NAME}" "${EXTRA_NAMES[@]}"; do
    gpg --batch --no-tty --yes --homedir "${GPG_HOMEDIR}" \
      --local-user "${GPG_KEY_ID}" \
      --detach-sign --output "${STAGE}/${pname}.sig" "${STAGE}/${pname}"
    chmod 0644 "${STAGE}/${pname}.sig"
  done
fi

python3 - "${STAGE}" <<'PY'
import hashlib, pathlib, sys
stage = pathlib.Path(sys.argv[1])
sum_lines = []
for p in sorted(stage.iterdir(), key=lambda x: x.name):
    if p.name == "SHA256SUMS.txt" or not p.is_file():
        continue
    h = hashlib.sha256(p.read_bytes()).hexdigest()
    sum_lines.append(f"{h}  {p.name}\n")
(stage / "SHA256SUMS.txt").write_text("".join(sum_lines), encoding="utf-8")
PY

chmod 0644 "${STAGE}/"*

# 5. Optional raw package export directory (for CI R2 repository publishing)
if [[ -n "${PKGS_OUT}" ]]; then
  mkdir -p "${PKGS_OUT}"
  for pname in "${DEVICE_PKG_NAME}" "${KERNEL_VER_NAME}" "${KERNEL_META_NAME}" "${EXTRA_NAMES[@]}"; do
    install -m 0644 "${STAGE}/${pname}" "${PKGS_OUT}/${pname}"
  done
  (
    cd "${PKGS_OUT}"
    find . -maxdepth 1 -type f ! -name 'SHA256SUMS.txt' -printf '%P\0' \
      | LC_ALL=C sort -z \
      | xargs -0 sha256sum > SHA256SUMS.txt
  )
  chmod 0644 "${PKGS_OUT}/SHA256SUMS.txt"
fi

# 6. Pack deterministic uncompressed tar archive
mkdir -p "${OUT_DIR}"
BUNDLE_NAME="headless-phone-device-pkgs-${DEVICE}-${DISTRO}.tar"
BUNDLE_PATH="${OUT_DIR}/${BUNDLE_NAME}"
TMP_BUNDLE="${OUT_DIR}/.${BUNDLE_NAME}.tmp"
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime="@${SOURCE_DATE_EPOCH}" \
  -cf "${TMP_BUNDLE}" -C "${STAGE}" .
mv -f "${TMP_BUNDLE}" "${BUNDLE_PATH}"
chmod 0644 "${BUNDLE_PATH}"

echo "=== Built ${BUNDLE_PATH} ($(stat -c%s "${BUNDLE_PATH}") bytes) ==="
sha256sum "${BUNDLE_PATH}"
