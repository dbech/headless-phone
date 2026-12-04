#!/usr/bin/env bash
# Build pure-bionic ARM64 standalone shims for Pixel 6 / 6 Pro BCM47765 GNSS
# (lhd + gpsd) with zero Android headers, zero NDK, and zero proprietary blobs.
#
# Usage:
#   tools/gnss/build.sh [OUT_DIR]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/out}"

if [[ -n "${CC:-}" ]]; then
  COMPILER="${CC}"
elif [[ "$(uname -m)" == "aarch64" ]]; then
  COMPILER="gcc"
elif command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
  COMPILER="aarch64-linux-gnu-gcc"
else
  echo "ERROR: no arm64 C compiler found (install gcc on aarch64 or gcc-aarch64-linux-gnu)" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d /tmp/headless-gnss-build-XXXXXX)"
trap 'rm -rf "${TMP_DIR}"' EXIT

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

cat > "${TMP_DIR}/shim_connectivity_native.c" <<'EOF'
int AConnectivityNative_getNetworkBlockedReason(int uid, int *reason) {
    (void)uid;
    if (reason) {
        *reason = 0;
    }
    return 0;
}
EOF

COMMON_FLAGS=(
  -O2
  -Wall
  -Wextra
  -shared
  -fPIC
  -ffreestanding
  -nostdlib
  -fno-builtin
  -fno-stack-protector
  -mno-outline-atomics
)

"${COMPILER}" "${COMMON_FLAGS[@]}" \
  -Wl,-soname,libcom.android.tethering.connectivity_native.so \
  "${TMP_DIR}/shim_connectivity_native.c" \
  -o "${OUT_DIR}/shim/libcom.android.tethering.connectivity_native.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" \
  -Wl,-soname,libheadless_gnss_stubs.so \
  "${SCRIPT_DIR}/shim_gnss.c" \
  -o "${OUT_DIR}/shim/libheadless_gnss_stubs.so"

chmod 0755 \
  "${OUT_DIR}/shim/libcom.android.tethering.connectivity_native.so" \
  "${OUT_DIR}/shim/libheadless_gnss_stubs.so"
echo "Built BCM47765 GNSS shims in ${OUT_DIR}/shim"
