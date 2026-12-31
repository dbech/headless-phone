#!/usr/bin/env bash
# Build pure-bionic Pixel GPU OpenCL compute worker for arm64 Linux
# (Mali-G78 MP20 on GS101 & PowerVR DXT on Tensor G5).
#
# Usage:
#   tools/gpu/build.sh [OUT_DIR]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TOOLS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/out}"

# shellcheck source=../_bionic_common.sh
source "${TOOLS_DIR}/_bionic_common.sh"
bionic_detect_compiler
bionic_init_stubs gpu

mkdir -p "${OUT_DIR}"
chmod 0755 "${OUT_DIR}"

"${COMPILER}" "${COMMON_FLAGS[@]}" "${BIONIC_PIE_FLAGS[@]}" \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-gpu-worker"

chmod 0755 "${OUT_DIR}/headless-gpu-worker"
echo "Built Pixel OpenCL worker in ${OUT_DIR}/headless-gpu-worker"
