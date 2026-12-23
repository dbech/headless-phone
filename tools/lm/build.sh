#!/usr/bin/env bash
# Build pure-bionic LiteRT-LM runner and headless shims for arm64 Linux.
#
# Links against tiny synthetic LIBC-versioned stub shared libraries generated
# on the fly (zero Android headers, zero NDK, zero proprietary blobs). At
# runtime on the device, Android's read-only bionic linker64 + libc/libm/libdl
# from /run/headless-bionic resolve all dynamic symbols alongside upstream
# Apache-2.0 liblitert-lm.so + libLiteRtDispatch_GoogleTensor.so and the
# phone's own read-only /vendor/lib64/libedgetpu_litert.so.
#
# Usage:
#   tools/lm/build.sh [OUT_DIR]
#
# Environment variables:
#   CC  ARM64 C compiler (default: gcc on aarch64, or aarch64-linux-gnu-gcc)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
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

STUB_DIR="$(mktemp -d /tmp/headless-lm-stubs-XXXXXX)"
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
void *realloc(void) { return 0; }
void free(void) {}
void abort(void) {}
int *__errno(void) { return 0; }
void *memcpy(void) { return 0; }
void *memset(void) { return 0; }
int strcmp(void) { return 0; }
unsigned long strlen(void) { return 0; }
int atoi(void) { return 0; }
double strtod(void) { return 0.0; }
char *getenv(void) { return 0; }
int fprintf(void) { return 0; }
int vfprintf(void) { return 0; }
int dprintf(void) { return 0; }
int fflush(void) { return 0; }
int clock_gettime(void) { return 0; }
int eventfd(void) { return 0; }
int getpid(void) { return 0; }
int usleep(void) { return 0; }
int ioctl(void) { return 0; }
void *mmap(void) { return 0; }
int munmap(void) { return 0; }
int poll(void) { return 0; }
int pthread_mutex_init(void) { return 0; }
int pthread_mutex_destroy(void) { return 0; }
int pthread_mutex_lock(void) { return 0; }
int pthread_mutex_unlock(void) { return 0; }
int pthread_cond_init(void) { return 0; }
int pthread_cond_destroy(void) { return 0; }
int pthread_cond_broadcast(void) { return 0; }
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
  "${REPO_ROOT}/tools/tpu/shim_client.c" \
  "${SCRIPT_DIR}/shim_tachyon.c" \
  -L"${OUT_DIR}/shim" -lbinder_ndk \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/shim/libedgetpu_client.google.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -shared -fPIC \
  -Wl,-soname,libmetrics_logger.so \
  "${REPO_ROOT}/tools/tpu/shim_metrics.c" \
  -o "${OUT_DIR}/shim/libmetrics_logger.so"

"${COMPILER}" "${COMMON_FLAGS[@]}" -fPIE -pie -rdynamic \
  -Wl,--dynamic-linker=/system/bin/linker64 \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-lm-worker"

chmod 0755 "${OUT_DIR}/headless-lm-worker" "${OUT_DIR}/shim/"*.so

echo "Built headless-lm runtime in ${OUT_DIR}:"
ls -lh "${OUT_DIR}/headless-lm-worker" "${OUT_DIR}/shim/"*.so
