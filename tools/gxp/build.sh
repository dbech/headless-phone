#!/usr/bin/env bash
# Build pure-bionic Google GXP (Aurora DSP) worker binary for arm64 Linux
# (Pixel 10 Pro Fold `rango` / Tensor G5 `gxp-ganymede`).
#
# Usage:
#   tools/gxp/build.sh [OUT_DIR]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TOOLS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/out}"

# shellcheck source=../_bionic_common.sh
source "${TOOLS_DIR}/_bionic_common.sh"
bionic_detect_compiler
bionic_init_stubs gxp

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libheadless_gxp_props.so \
  "${SCRIPT_DIR}/shim_props.c" \
  -L"${STUB_DIR}" -lc \
  -o "${OUT_DIR}/shim/libheadless_gxp_props.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,gxp_metrics_logger.so \
  "${SCRIPT_DIR}/shim_metrics.c" \
  -o "${OUT_DIR}/shim/gxp_metrics_logger.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" "${BIONIC_PIE_FLAGS[@]}" \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-gxp-worker"

chmod 0755 \
  "${OUT_DIR}/headless-gxp-worker" \
  "${OUT_DIR}/shim/libheadless_gxp_props.so" \
  "${OUT_DIR}/shim/gxp_metrics_logger.so"
echo "Built Pixel GXP Aurora DSP worker in ${OUT_DIR}/headless-gxp-worker"
