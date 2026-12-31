#!/usr/bin/env bash
# Build pure-bionic Pixel 6 / 6 Pro / Pixel 10 Pro Fold camera HAL shims and
# capture worker for arm64 Linux.
#
# Usage:
#   tools/camera/build.sh [OUT_DIR]
#
# Environment variables:
#   CC  ARM64 C compiler (default: gcc on aarch64, or aarch64-linux-gnu-gcc)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TOOLS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/out}"

# shellcheck source=../_bionic_common.sh
source "${TOOLS_DIR}/_bionic_common.sh"
bionic_detect_compiler
bionic_init_stubs camera

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

cat > "${STUB_DIR}/catpipe.map" <<'EOF'
VERS_1.0 {
  global:
    CatNodeCreate;
    CatNodeHALCallProcessFrame;
    CatNodeDestroy;
  local:
    *;
};
EOF

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,usf_spectral_api.so \
  "${SCRIPT_DIR}/shim_usf.c" \
  -o "${OUT_DIR}/shim/usf_spectral_api.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libheadless_catpipe_shim.so \
  -Wl,--version-script="${STUB_DIR}/catpipe.map" \
  "${SCRIPT_DIR}/shim_catpipe.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/shim/libheadless_catpipe_shim.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" "${BIONIC_PIE_FLAGS[@]}" -rdynamic \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-camera-worker"

chmod 0755 \
  "${OUT_DIR}/headless-camera-worker" \
  "${OUT_DIR}/shim/usf_spectral_api.so" \
  "${OUT_DIR}/shim/libheadless_catpipe_shim.so"

echo "Built headless-camera runtime in ${OUT_DIR}:"
ls -lh \
  "${OUT_DIR}/headless-camera-worker" \
  "${OUT_DIR}/shim/usf_spectral_api.so" \
  "${OUT_DIR}/shim/libheadless_catpipe_shim.so"
