#!/usr/bin/env bash
# Build pure-bionic Pixel Tensor G5 Chips&Media WAVE6 VPU worker for arm64 Linux.
#
# Usage:
#   tools/vpu/build.sh [OUT_DIR]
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
bionic_init_stubs vpu

mkdir -p "${OUT_DIR}"
chmod 0755 "${OUT_DIR}"

"${COMPILER}" "${COMMON_FLAGS[@]}" "${BIONIC_PIE_FLAGS[@]}" \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-vpu-worker"

chmod 0755 "${OUT_DIR}/headless-vpu-worker"
echo "Built WAVE6 VPU worker in ${OUT_DIR}/headless-vpu-worker"
