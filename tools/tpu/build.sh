#!/usr/bin/env bash
# Build pure-bionic Tensor Edge TPU shims and worker binary for arm64 Linux.
#
# Usage:
#   tools/tpu/build.sh [OUT_DIR]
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
bionic_init_stubs tpu

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libedgetpu_client.google.so \
  "${SCRIPT_DIR}/shim_client.c" \
  -L"${STUB_DIR}" -lc \
  -o "${OUT_DIR}/shim/libedgetpu_client.google.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libmetrics_logger.so \
  "${SCRIPT_DIR}/shim_metrics.c" \
  -o "${OUT_DIR}/shim/libmetrics_logger.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -DHEADLESS_LOG_PREFIX='"tpu"' \
  -Wl,-soname,liblog.so \
  "${TOOLS_DIR}/lm/shim_log.c" \
  -L"${STUB_DIR}" -lc \
  -o "${OUT_DIR}/shim/liblog.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" "${BIONIC_PIE_FLAGS[@]}" -rdynamic \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-tpu-worker"

chmod 0755 \
  "${OUT_DIR}/headless-tpu-worker" \
  "${OUT_DIR}/shim/libedgetpu_client.google.so" \
  "${OUT_DIR}/shim/libmetrics_logger.so" \
  "${OUT_DIR}/shim/liblog.so"

echo "Built headless-tpu runtime in ${OUT_DIR}:"
ls -lh "${OUT_DIR}/headless-tpu-worker" "${OUT_DIR}/shim/"*.so
