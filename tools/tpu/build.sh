#!/usr/bin/env bash
# Build pure-bionic Tensor Edge TPU shims and worker binary for arm64 Linux.
#
# Links against tiny synthetic LIBC-versioned stub shared libraries generated
# on the fly (zero Android headers, zero NDK, zero proprietary blobs). At
# runtime on the device, Android's read-only bionic linker64 + libc.so/libdl.so
# from the phone's own super partition resolve all dynamic symbols.
#
# Usage:
#   tools/tpu/build.sh [OUT_DIR]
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

STUB_DIR="$(mktemp -d /tmp/headless-tpu-stubs-XXXXXX)"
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
int access(void) { return 0; }
int close(void) { return 0; }
int dup(void) { return 0; }
int dup2(void) { return 0; }
int fcntl(void) { return 0; }
long lseek(void) { return 0; }
long read(void) { return 0; }
long write(void) { return 0; }
int ftruncate(void) { return 0; }
long syscall(void) { return 0; }
void *malloc(void) { return 0; }
void free(void) {}
void abort(void) {}
int *__errno(void) { return 0; }
void *memcpy(void) { return 0; }
void *memset(void) { return 0; }
int strcmp(void) { return 0; }
char *strcpy(void) { return 0; }
unsigned long strlen(void) { return 0; }
int atoi(void) { return 0; }
char *getenv(void) { return 0; }
int fprintf(void) { return 0; }
int vfprintf(void) { return 0; }
int dprintf(void) { return 0; }
unsigned long fwrite(void) { return 0; }
int fputs(void) { return 0; }
int fputc(void) { return 0; }
int fflush(void) { return 0; }
int clock_gettime(void) { return 0; }
int poll(void) { return 0; }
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
  -Wl,--no-as-needed
)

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
  -Wl,-soname,liblog.so \
  "${SCRIPT_DIR}/shim_log.c" \
  -L"${STUB_DIR}" -lc \
  -o "${OUT_DIR}/shim/liblog.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -fPIE -pie -rdynamic \
  -Wl,--dynamic-linker=/system/bin/linker64 \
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
