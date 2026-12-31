#!/usr/bin/env bash
# Build pure-bionic ARM64 standalone shims for Pixel 6 / 6 Pro BCM47765 GNSS
# (lhd + gpsd) and Pixel 10 Pro Fold Samsung SLSI GNSS (gnssd) with zero
# Android headers, zero NDK, and zero proprietary blobs.
#
# Usage:
#   tools/gnss/build.sh [OUT_DIR]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TOOLS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${1:-${SCRIPT_DIR}/out}"

# shellcheck source=../_bionic_common.sh
source "${TOOLS_DIR}/_bionic_common.sh"
bionic_detect_compiler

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

# Empty pure-bionic stubs for SLSI gnssd's optional RIL/CP dlopen plugins so
# /vendor/bin/hw/gnssd stays 100% Binder-free instead of loading vendor
# libsitril-client.so and spinning forever on /dev/vndbinder.
cat > "${TMP_DIR}/shim_empty.c" <<'EOF'
int headless_gnss_slsi_noop_marker(void) {
    return 0;
}
EOF

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libcom.android.tethering.connectivity_native.so \
  "${TMP_DIR}/shim_connectivity_native.c" \
  -o "${OUT_DIR}/shim/libcom.android.tethering.connectivity_native.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libheadless_gnss_stubs.so \
  "${SCRIPT_DIR}/shim_gnss.c" \
  "${TOOLS_DIR}/sensors/shim_nobinder.c" \
  -o "${OUT_DIR}/shim/libheadless_gnss_stubs.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libcustomgnss.so \
  "${TMP_DIR}/shim_empty.c" \
  -o "${OUT_DIR}/shim/libcustomgnss.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libsitril-gps.so \
  "${TMP_DIR}/shim_empty.c" \
  -o "${OUT_DIR}/shim/libsitril-gps.so"

chmod 0755 \
  "${OUT_DIR}/shim/libcom.android.tethering.connectivity_native.so" \
  "${OUT_DIR}/shim/libheadless_gnss_stubs.so" \
  "${OUT_DIR}/shim/libcustomgnss.so" \
  "${OUT_DIR}/shim/libsitril-gps.so"
echo "Built GNSS shims (BCM47765 + SLSI) in ${OUT_DIR}/shim"
