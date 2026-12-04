#!/usr/bin/env bash
# Build pure-bionic Pixel 6 / 6 Pro camera HAL shims and capture worker for arm64 Linux.
#
# Links against tiny synthetic LIBC-versioned stub shared libraries generated
# on the fly (zero Android headers, zero NDK, zero proprietary blobs). At
# runtime on the device, Android's read-only bionic linker64 + libc.so/libdl.so
# from the phone's own super partition resolve all dynamic symbols.
#
# Usage:
#   tools/camera/build.sh [OUT_DIR]
#
# Environment variables:
#   CC  ARM64 C compiler (default: gcc on aarch64, or aarch64-linux-gnu-gcc)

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

STUB_DIR="$(mktemp -d /tmp/headless-camera-stubs-XXXXXX)"
trap 'rm -rf "${STUB_DIR}"' EXIT

mkdir -p "${OUT_DIR}/shim"
chmod 0755 "${OUT_DIR}" "${OUT_DIR}/shim"

cat > "${STUB_DIR}/libc.map" <<'EOF'
LIBC {
  global:
    *;
};
EOF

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

cat > "${STUB_DIR}/stub_libc.c" <<'EOF'
void __libc_init(void) {}
int dup(void) { return 0; }
int dup2(void) { return 0; }
int fcntl(void) { return 0; }
int pipe(void) { return 0; }
long read(void) { return 0; }
long write(void) { return 0; }
int close(void) { return 0; }
int usleep(void) { return 0; }
int poll(void) { return 0; }
int clock_gettime(void) { return 0; }
int sigaction(void) { return 0; }
int pthread_create(void) { return 0; }
int pthread_join(void) { return 0; }
void _exit(void) {}
int *__errno(void) { return 0; }
void *malloc(void) { return 0; }
void free(void) {}
void *memcpy(void) { return 0; }
void *memset(void) { return 0; }
int strcmp(void) { return 0; }
unsigned long strlen(void) { return 0; }
char *getenv(void) { return 0; }
int fprintf(void) { return 0; }
int dprintf(void) { return 0; }
int fflush(void) { return 0; }
void *stderr = 0;
EOF

cat > "${STUB_DIR}/stub_libdl.c" <<'EOF'
void *dlopen(void) { return 0; }
void *dlsym(void) { return 0; }
const char *dlerror(void) { return 0; }
EOF

"${COMPILER}" -shared -fPIC -nostdlib -fno-builtin -fno-stack-protector \
  -Wl,-soname,libc.so -Wl,--version-script="${STUB_DIR}/libc.map" \
  "${STUB_DIR}/stub_libc.c" -o "${STUB_DIR}/libc.so"

"${COMPILER}" -shared -fPIC -nostdlib -fno-builtin -fno-stack-protector \
  -Wl,-soname,libdl.so -Wl,--version-script="${STUB_DIR}/libc.map" \
  "${STUB_DIR}/stub_libdl.c" -o "${STUB_DIR}/libdl.so"

COMMON_FLAGS=(
  -O2
  -Wall
  -Wextra
  -ffreestanding
  -nostdlib
  -fno-builtin
  -fno-stack-protector
  -mno-outline-atomics
  -Wl,--no-as-needed
)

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

"${COMPILER}" "${COMMON_FLAGS[@]}" -fPIE -pie -rdynamic \
  -Wl,--dynamic-linker=/system/bin/linker64 \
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
