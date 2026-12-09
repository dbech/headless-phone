#!/usr/bin/env bash
# Build pure-bionic Google GXP (Aurora DSP) worker binary for arm64 Linux
# (Pixel 10 Pro Fold `rango` / Tensor G5 `gxp-ganymede`).
#
# Links against tiny synthetic LIBC-versioned stub shared libraries generated
# on the fly (zero Android headers, zero NDK, zero proprietary blobs). At
# runtime on the device, Android's read-only bionic linker64 + libc.so/libdl.so
# from the phone's own super partition resolve all dynamic symbols.
#
# Usage:
#   tools/gxp/build.sh [OUT_DIR]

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

STUB_DIR="$(mktemp -d /tmp/headless-gxp-stubs-XXXXXX)"
trap 'rm -rf "${STUB_DIR}"' EXIT

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

cat > "${STUB_DIR}/libc.map" <<'EOF'
LIBC {
  global:
    *;
};
EOF

cat > "${STUB_DIR}/stub_libc.c" <<'EOF'
void __libc_init(void) {}
int open(void) { return 0; }
long read(void) { return 0; }
int close(void) { return 0; }
int printf(void) { return 0; }
int fprintf(void) { return 0; }
int fflush(void) { return 0; }
void *memset(void) { return 0; }
int strcmp(void) { return 0; }
long strtol(void) { return 0; }
char *getenv(void) { return 0; }
int *__errno(void) { return 0; }
int clock_gettime(void) { return 0; }
int nanosleep(void) { return 0; }
void *stdout = 0;
void *stderr = 0;
EOF

cat > "${STUB_DIR}/stub_libdl.c" <<'EOF'
void *dlopen(void) { return 0; }
void *dlsym(void) { return 0; }
int dlclose(void) { return 0; }
const char *dlerror(void) { return 0; }
EOF

"${COMPILER}" -shared -fPIC -nostdlib -fno-builtin -fno-stack-protector \
  -Wl,-soname,libc.so -Wl,--version-script="${STUB_DIR}/libc.map" \
  "${STUB_DIR}/stub_libc.c" -o "${STUB_DIR}/libc.so"

"${COMPILER}" -shared -fPIC -nostdlib -fno-builtin -fno-stack-protector \
  -Wl,-soname,libdl.so -Wl,--version-script="${STUB_DIR}/libc.map" \
  "${STUB_DIR}/stub_libdl.c" -o "${STUB_DIR}/libdl.so"

"${COMPILER}" -O2 -Wall -Wextra -shared -fPIC \
  -ffreestanding -nostdlib -fno-builtin -fno-stack-protector -mno-outline-atomics \
  -Wl,-soname,libheadless_gxp_props.so -Wl,--no-as-needed \
  "${SCRIPT_DIR}/shim_props.c" \
  -L"${STUB_DIR}" -lc \
  -o "${OUT_DIR}/shim/libheadless_gxp_props.so"

"${COMPILER}" -O2 -Wall -Wextra -shared -fPIC \
  -ffreestanding -nostdlib -fno-builtin -fno-stack-protector -mno-outline-atomics \
  -Wl,-soname,gxp_metrics_logger.so \
  "${SCRIPT_DIR}/shim_metrics.c" \
  -o "${OUT_DIR}/shim/gxp_metrics_logger.so"

"${COMPILER}" -O2 -Wall -Wextra -fPIE -pie \
  -ffreestanding -nostdlib -fno-builtin -fno-stack-protector -mno-outline-atomics \
  -Wl,--no-as-needed -Wl,-dynamic-linker,/system/bin/linker64 \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-gxp-worker"

chmod 0755 \
  "${OUT_DIR}/headless-gxp-worker" \
  "${OUT_DIR}/shim/libheadless_gxp_props.so" \
  "${OUT_DIR}/shim/gxp_metrics_logger.so"
echo "Built Pixel GXP Aurora DSP worker in ${OUT_DIR}/headless-gxp-worker"
