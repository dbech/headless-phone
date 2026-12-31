#!/usr/bin/env bash
# Build pure-bionic Pixel Tensor (GS101 / Tensor G5) AoC Context Hub USF sensor
# worker + shim.
#
# Usage:
#   tools/sensors/build.sh [OUT_DIR]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TOOLS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/out}"

# shellcheck source=../_bionic_common.sh
source "${TOOLS_DIR}/_bionic_common.sh"
bionic_detect_compiler
bionic_init_stubs sensors

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libheadless_nobinder.so \
  "${SCRIPT_DIR}/shim_nobinder.c" \
  -o "${OUT_DIR}/shim/libheadless_nobinder.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" "${BIONIC_PIE_FLAGS[@]}" \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-sensors-worker"

chmod 0755 "${OUT_DIR}/headless-sensors-worker" "${OUT_DIR}/shim/libheadless_nobinder.so"
echo "Built AoC USF sensor worker in ${OUT_DIR}/headless-sensors-worker"
