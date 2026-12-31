#!/usr/bin/env bash
# Build pure-bionic LiteRT-LM runner and headless shims for arm64 Linux.
#
# Usage:
#   tools/lm/build.sh [OUT_DIR]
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
bionic_init_stubs lm

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

for ahwb_soname in libandroid.so libnativewindow.so; do
  "${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
    -Wl,-soname,"${ahwb_soname}" \
    "${SCRIPT_DIR}/shim_android.c" \
    -L"${STUB_DIR}" -lc \
    -o "${OUT_DIR}/shim/${ahwb_soname}"
done

for gl_soname in libEGL.so libGLESv2.so libGLESv3.so; do
  "${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
    -Wl,-soname,"${gl_soname}" \
    "${SCRIPT_DIR}/shim_gl.c" \
    -o "${OUT_DIR}/shim/${gl_soname}"
done

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,liblog.so \
  "${SCRIPT_DIR}/shim_log.c" \
  -L"${STUB_DIR}" -lc \
  -o "${OUT_DIR}/shim/liblog.so"

# Binder-free AStatus shim used by libedgetpu_litert.so and shim_tachyon.c.
"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libbinder_ndk.so \
  "${SCRIPT_DIR}/shim_binder_ndk.c" \
  -L"${STUB_DIR}" -lc \
  -o "${OUT_DIR}/shim/libbinder_ndk.so"

# Combine GetEdgeTpuFd (tools/tpu/shim_client.c) with our in-process Binder-free
# Tachyon Compute Service shim (bridging directly into /vendor/lib64/libtachyon_core.so).
"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libedgetpu_client.google.so \
  "${TOOLS_DIR}/tpu/shim_client.c" \
  "${SCRIPT_DIR}/shim_tachyon.c" \
  -L"${OUT_DIR}/shim" -lbinder_ndk \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/shim/libedgetpu_client.google.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libmetrics_logger.so \
  "${TOOLS_DIR}/tpu/shim_metrics.c" \
  -o "${OUT_DIR}/shim/libmetrics_logger.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" "${BIONIC_PIE_FLAGS[@]}" -rdynamic \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-lm-worker"

chmod 0755 "${OUT_DIR}/headless-lm-worker" "${OUT_DIR}/shim/"*.so

echo "Built headless-lm runtime in ${OUT_DIR}:"
ls -lh "${OUT_DIR}/headless-lm-worker" "${OUT_DIR}/shim/"*.so
