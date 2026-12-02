#!/usr/bin/env bash
# Build kernel, modules, DTBs, and DTBO for a target device profile.
#
# Usage:
#   kernel/build.sh <device>
#
# Environment variables:
#   BUILD_MODE       custom (default, applies kernel/headless.fragment) | baseline (unmodified GrapheneOS)
#   BUILD_WORKDIR    Scratch dir for kernel source + Bazel cache (default: /tmp/headless-build)
#   OUT_DIR          Output directory for dist artifacts (default: <repo>/out/<device>)
#   CI_JOBS          Parallel Bazel jobs (default: nproc, capped at 8)
#   LTO_MODE         thin (default) | full | none
#   KLEAF_LOCAL      1 (default in CI: --config=local --spawn_strategy=local) | 0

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

BUILD_MODE="${BUILD_MODE:-custom}"
BUILD_WORKDIR="${BUILD_WORKDIR:-/tmp/headless-build}"
OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/${DEVICE}}"
DEFAULT_JOBS="$(nproc)"
if [[ "${DEFAULT_JOBS}" -gt 8 ]]; then DEFAULT_JOBS=8; fi
CI_JOBS="${CI_JOBS:-${DEFAULT_JOBS}}"
LTO_MODE="${LTO_MODE:-thin}"
KLEAF_LOCAL="${KLEAF_LOCAL:-1}"

KERNEL_OUT="${OUT_DIR}/kernel"
mkdir -p "${BUILD_WORKDIR}" "${KERNEL_OUT}"

echo "=== headless-phone kernel build ==="
echo "  device       : ${DEVICE} (${DEVICE_NAME})"
echo "  backend      : ${KERNEL_BACKEND}"
echo "  kleaf target : ${KLEAF_TARGET}"
echo "  mode         : ${BUILD_MODE}"
echo "  lto / jobs   : ${LTO_MODE} / ${CI_JOBS}"
echo "  workdir      : ${BUILD_WORKDIR}"
echo "  out          : ${KERNEL_OUT}"

if [[ "${KERNEL_BACKEND}" != "grapheneos-6.1" ]]; then
  echo "ERROR: KERNEL_BACKEND='${KERNEL_BACKEND}' is not implemented yet in kernel/build.sh" >&2
  exit 1
fi

SRC_DIR="${BUILD_WORKDIR}/kernel_pixel_6.1"
BAZEL_HOME="${BUILD_WORKDIR}/home"
mkdir -p "${BAZEL_HOME}"

# Shallow-clone pinned GrapheneOS 6.1 Pixel kernel + common/ack submodule.
# Force HTTP/1.1 with retry to avoid GitLab HAProxy HTTP/2 sideband disconnects on large packs.
if [[ ! -d "${SRC_DIR}/.git" ]]; then
  echo "--- Cloning ${GRAPHENEOS_KERNEL_6_1_REPO} (${GRAPHENEOS_KERNEL_6_1_BRANCH}) ---"
  CLONED=0
  for attempt in 1 2 3; do
    rm -rf "${SRC_DIR}"
    if git \
      -c http.version=HTTP/1.1 \
      -c http.lowSpeedLimit=1000 \
      -c http.lowSpeedTime=120 \
      clone --depth 1 --single-branch -b "${GRAPHENEOS_KERNEL_6_1_BRANCH}" \
      "${GRAPHENEOS_KERNEL_6_1_REPO}" "${SRC_DIR}"; then
      CLONED=1
      break
    fi
    echo "WARN: git clone attempt ${attempt}/3 failed; retrying in 10s..." >&2
    sleep 10
  done
  if [[ "${CLONED}" != "1" ]]; then
    echo "ERROR: failed to clone ${GRAPHENEOS_KERNEL_6_1_REPO} after 3 attempts" >&2
    exit 1
  fi
fi

cd "${SRC_DIR}"

if [[ -n "${GRAPHENEOS_KERNEL_6_1_COMMIT:-}" ]]; then
  CUR_SHA="$(git rev-parse HEAD)"
  if [[ "${CUR_SHA}" != "${GRAPHENEOS_KERNEL_6_1_COMMIT}" ]]; then
    echo "--- Fetching pinned commit ${GRAPHENEOS_KERNEL_6_1_COMMIT} ---"
    git -c http.version=HTTP/1.1 fetch --depth 1 origin "${GRAPHENEOS_KERNEL_6_1_COMMIT}"
    git checkout --detach "${GRAPHENEOS_KERNEL_6_1_COMMIT}"
  fi
fi

echo "--- Syncing submodule common/ack (shallow) ---"
SUB_OK=0
for attempt in 1 2 3; do
  if git -c http.version=HTTP/1.1 submodule update --init --depth 1 --jobs "${CI_JOBS}" common/ack; then
    SUB_OK=1
    break
  fi
  echo "WARN: submodule update attempt ${attempt}/3 failed; retrying in 10s..." >&2
  sleep 10
done
if [[ "${SUB_OK}" != "1" ]]; then
  echo "ERROR: failed to sync submodule common/ack after 3 attempts" >&2
  exit 1
fi

echo "  kernel_pixel_6.1 SHA : $(git rev-parse HEAD)"
echo "  common/ack SHA       : $(git -C common/ack rev-parse HEAD)"

# Reset only build-managed paths in common/ack (defconfig, BUILD.bazel, and files touched
# by kernel/patches/*.patch) so baseline/custom switches stay clean without discarding
# unrelated local developer edits in a reused checkout.
MANAGED_PATHS=("arch/arm64/configs/gki_defconfig" "BUILD.bazel")
if [[ -d "${REPO_ROOT}/kernel/patches" ]]; then
  while IFS= read -r patched_file; do
    [[ -n "${patched_file}" ]] && MANAGED_PATHS+=("${patched_file}")
  done < <(
    for pf in "${REPO_ROOT}/kernel/patches"/*.patch; do
      [[ -f "${pf}" ]] || continue
      sed -n 's|^+++ b/||p' "${pf}"
    done | sort -u
  )
fi
git -C common/ack checkout -- "${MANAGED_PATHS[@]}"
rm -f "${SRC_DIR}/common/ack/headless_defconfig"

if [[ "${BUILD_MODE}" == "custom" && -d "${REPO_ROOT}/kernel/patches" ]]; then
  for patch_file in "${REPO_ROOT}/kernel/patches"/*.patch; do
    [[ -f "${patch_file}" ]] || continue
    echo "--- Applying kernel patch: $(basename "${patch_file}") ---"
    git -C "${SRC_DIR}/common/ack" apply --check "${patch_file}"
    git -C "${SRC_DIR}/common/ack" apply "${patch_file}"
  done
fi

BAZEL_ARGS=(
  "--lto=${LTO_MODE}"
  "--jobs=${CI_JOBS}"
)

if [[ "${KLEAF_LOCAL}" == "1" ]]; then
  # Use --config=local for heavy kernel actions and processwrapper-sandbox for
  # actions like KernelUapiHeaders that require a sandbox (no mount/userns caps needed).
  BAZEL_ARGS+=("--config=local" "--spawn_strategy=processwrapper-sandbox,local")
fi

if [[ "${BUILD_MODE}" == "custom" ]]; then
  echo "--- Registering kernel/headless.fragment as Kleaf --defconfig_fragment ---"
  cp "${REPO_ROOT}/kernel/headless.fragment" "${SRC_DIR}/common/ack/headless_defconfig"
  printf '\nexports_files(["headless_defconfig"], visibility = ["//visibility:public"])\n' >> "${SRC_DIR}/common/ack/BUILD.bazel"

  # Use Kleaf's native --defconfig_fragment so upstream gki_defconfig stays untouched
  # (passing check_defconfig) while Kleaf merges & verifies every requested symbol.
  # Disable KMI ABI strict checks & symbol trimming since GKI + all vendor modules
  # are compiled and signed together from source in this build.
  BAZEL_ARGS+=(
    "--defconfig_fragment=//common/ack:headless_defconfig"
    "--notrim"
    "--nokmi_symbol_list_strict_mode"
    "--nokmi_symbol_list_violations_check"
  )
elif [[ "${BUILD_MODE}" == "baseline" ]]; then
  echo "--- Building unmodified GrapheneOS baseline ---"
else
  echo "ERROR: invalid BUILD_MODE='${BUILD_MODE}' (expected custom or baseline)" >&2
  exit 1
fi

echo "--- Running Kleaf bazel dist for ${KLEAF_TARGET}: ${BAZEL_ARGS[*]} ---"
HOME="${BAZEL_HOME}" KLEAF_REPO_MANIFEST=aosp_manifest.xml \
  "${SRC_DIR}/tools/bazel" run \
  --config=stamp \
  --config="${KLEAF_TARGET}" \
  "//private/devices/google/${KLEAF_TARGET}:${KLEAF_TARGET}/dist" \
  "${BAZEL_ARGS[@]}"

DIST_DIR="${SRC_DIR}/out/${KLEAF_TARGET}/dist"
if [[ ! -d "${DIST_DIR}" ]]; then
  echo "ERROR: expected Kleaf dist directory missing: ${DIST_DIR}" >&2
  exit 1
fi

echo "--- Staging kernel dist artifacts -> ${KERNEL_OUT} ---"
rm -rf "${KERNEL_OUT:?}"/*
cp -a "${DIST_DIR}/." "${KERNEL_OUT}/"

# Sign all out-of-tree modules using the exact GKI (common/ack) signing key embedded in Image.lz4.
# (Upstream build_dist.sh uses `find out/ -name signing_key.pem`, which breaks under --config=local
# when multiple signing_key.pem copies exist across out/cache and out/bazel.)
echo "--- Signing kernel modules with GKI (common/ack) key ---"
SIGN_KEY=""
while IFS= read -r cand; do
  [[ -z "${cand}" ]] && continue
  if [[ -f "${cand}" && -f "$(dirname "${cand}")/signing_key.x509" ]]; then
    SIGN_KEY="${cand}"
    break
  fi
done < <(
  printf '%s\n' "${SRC_DIR}/bazel-bin/common/ack/kernel_aarch64/certs/signing_key.pem"
  find "${SRC_DIR}/out/cache" "${SRC_DIR}/out/bazel" -path '*/common/ack/*' -name 'signing_key.pem' 2>/dev/null | sort || true
)
if [[ -z "${SIGN_KEY}" ]]; then
  echo "ERROR: could not locate common/ack signing_key.pem + signing_key.x509" >&2
  find "${SRC_DIR}/out" -name 'signing_key.*' 2>/dev/null >&2 || true
  exit 1
fi
SIGN_X509="$(dirname "${SIGN_KEY}")/signing_key.x509"
echo "  GKI signing key  : ${SIGN_KEY}"
echo "  GKI signing x509 : ${SIGN_X509} (sha256: $(sha256sum "${SIGN_X509}" | awk '{print $1}'))"

SIGN_BIN="$(mktemp)"
trap 'rm -f -- "${SIGN_BIN}"' EXIT
gcc "${SRC_DIR}/common/ack/scripts/sign-file.c" -lssl -lcrypto -o "${SIGN_BIN}"

SIGNED_NOW=0
ALREADY_SIGNED=0
TOTAL_KO=0
while IFS= read -r ko; do
  TOTAL_KO=$((TOTAL_KO + 1))
  if tail -c 28 "${ko}" | grep -qa "Module signature appended"; then
    ALREADY_SIGNED=$((ALREADY_SIGNED + 1))
  else
    "${SIGN_BIN}" sha256 "${SIGN_KEY}" "${SIGN_X509}" "${ko}"
    SIGNED_NOW=$((SIGNED_NOW + 1))
  fi
done < <(find "${KERNEL_OUT}" -maxdepth 1 -name '*.ko' | sort)
echo "  Signed ${SIGNED_NOW} modules (${ALREADY_SIGNED} already signed by Kleaf, total ${TOTAL_KO})"

# Verify every single built .ko module has an appended module signature.
echo "--- Verifying module signatures ---"
UNSIGNED_COUNT=0
while IFS= read -r ko; do
  if ! tail -c 28 "${ko}" | grep -qa "Module signature appended"; then
    echo "ERROR: module is NOT signed: ${ko}" >&2
    UNSIGNED_COUNT=$((UNSIGNED_COUNT + 1))
  fi
done < <(find "${KERNEL_OUT}" -maxdepth 1 -name '*.ko' | sort)

if [[ "${TOTAL_KO}" -eq 0 ]]; then
  echo "ERROR: zero .ko modules found in ${KERNEL_OUT}" >&2
  exit 1
fi
if [[ "${UNSIGNED_COUNT}" -gt 0 ]]; then
  echo "ERROR: ${UNSIGNED_COUNT}/${TOTAL_KO} modules are unsigned (sign-file failed)" >&2
  exit 1
fi
echo "  Verified ${TOTAL_KO}/${TOTAL_KO} signed .ko modules"

# Stage full tools/mkbootimg directory (including gki/ helper package) + preflight check.
if [[ ! -d "${SRC_DIR}/tools/mkbootimg" ]]; then
  echo "ERROR: expected tools/mkbootimg directory in ${SRC_DIR}" >&2
  exit 1
fi
cp -a "${SRC_DIR}/tools/mkbootimg" "${KERNEL_OUT}/mkbootimg"
python3 "${KERNEL_OUT}/mkbootimg/mkbootimg.py" --help >/dev/null
python3 "${KERNEL_OUT}/mkbootimg/unpack_bootimg.py" --help >/dev/null

# Capture modules.builtin* from bazel-bin so depmod knows built-in symbols accurately.
for bfile in modules.builtin modules.builtin.modinfo; do
  FOUND_B="$(find "${SRC_DIR}/bazel-bin/common/ack" "${SRC_DIR}/bazel-bin/private/devices/google/${KLEAF_TARGET}" -name "${bfile}" -print -quit 2>/dev/null || true)"
  if [[ -n "${FOUND_B}" ]]; then
    cp -a "${FOUND_B}" "${KERNEL_OUT}/${bfile}"
  fi
done

# Capture both resolved GKI and device .config files if present.
GKI_CFG=""
DEV_CFG=""
while IFS= read -r cand; do
  [[ -z "${cand}" ]] && continue
  if [[ -f "${cand}" ]]; then
    GKI_CFG="${cand}"
    break
  fi
done < <(
  printf '%s\n' \
    "${SRC_DIR}/bazel-bin/common/ack/kernel_aarch64/.config" \
    "${SRC_DIR}/bazel-bin/common/ack/kernel_aarch64_config/.config"
  find "${SRC_DIR}/out/cache" "${SRC_DIR}/out/bazel" -path '*/common/ack/.config' 2>/dev/null | sort || true
)
for cand in \
  "${KERNEL_OUT}/.config" \
  "${SRC_DIR}/bazel-bin/private/devices/google/${KLEAF_TARGET}/${KLEAF_TARGET}/kernel/.config"; do
  if [[ -f "${cand}" ]]; then
    DEV_CFG="${cand}"
    break
  fi
done

[[ -n "${GKI_CFG}" ]] && cp "${GKI_CFG}" "${KERNEL_OUT}/gki.config"
[[ -n "${DEV_CFG}" ]] && cp "${DEV_CFG}" "${KERNEL_OUT}/device.config"

RESOLVED_CFG="${GKI_CFG:-${DEV_CFG}}"
if [[ -n "${RESOLVED_CFG}" ]]; then
  cp "${RESOLVED_CFG}" "${KERNEL_OUT}/kernel.config"
  echo "--- Saved resolved kernel config: ${KERNEL_OUT}/kernel.config (from ${RESOLVED_CFG}) ---"

  CHECK_CFG="${CHECK_CONFIG_SH:-/opt/headless-phone/check-config.sh}"
  if [[ -x "${CHECK_CFG}" ]]; then
    echo "--- Running Docker check-config.sh ---"
    "${CHECK_CFG}" "${KERNEL_OUT}/kernel.config" > "${KERNEL_OUT}/check-config.txt" 2>&1 || true
    cat "${KERNEL_OUT}/check-config.txt"
  fi
else
  echo "WARN: resolved .config not found in dist or bazel-bin" >&2
fi

# Record build provenance and scratch disk footprint.
SCRATCH_KB="$(du -sk "${BUILD_WORKDIR}" 2>/dev/null | awk '{print $1}' || echo 0)"
cat > "${KERNEL_OUT}/build-info.txt" <<EOF
DEVICE=${DEVICE}
KLEAF_TARGET=${KLEAF_TARGET}
BUILD_MODE=${BUILD_MODE}
LTO_MODE=${LTO_MODE}
KERNEL_PIXEL_SHA=$(git rev-parse HEAD)
KERNEL_COMMON_SHA=$(git -C common/ack rev-parse HEAD)
MODULE_COUNT=${TOTAL_KO}
SCRATCH_MIB=$((SCRATCH_KB / 1024))
EOF

echo "=== Kernel build complete ==="
cat "${KERNEL_OUT}/build-info.txt"
