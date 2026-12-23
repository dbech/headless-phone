#!/usr/bin/env bash
# Build pure-bionic Pixel Tensor G5 Chips&Media WAVE6 VPU worker for arm64 Linux.
#
# Links against tiny synthetic LIBC-versioned stub shared libraries generated
# on the fly (zero Android headers, zero NDK, zero proprietary blobs). At
# runtime on the device, Android's read-only bionic linker64 + libc.so/libdl.so
# from the phone's own super partition resolve all dynamic symbols, and the
# worker dlopen()s read-only /vendor/lib64/libgc2_vdi_vpu.so to drive /dev/vpu.
#
# Usage:
#   tools/vpu/build.sh [OUT_DIR]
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

STUB_DIR="$(mktemp -d /tmp/headless-vpu-stubs-XXXXXX)"
trap 'rm -rf "${STUB_DIR}"' EXIT

mkdir -p "${OUT_DIR}"
chmod 0755 "${OUT_DIR}"

cat > "${STUB_DIR}/libc.map" <<'EOF'
LIBC {
  global:
    *;
};
EOF

cat > "${STUB_DIR}/stub_libc.c" <<'EOF'
void __libc_init(void) {}
int open(void) { return 0; }
int close(void) { return 0; }
int dup(void) { return 0; }
int dup2(void) { return 0; }
long read(void) { return 0; }
long write(void) { return 0; }
long lseek(void) { return 0; }
int ioctl(void) { return 0; }
void *mmap(void) { return 0; }
int munmap(void) { return 0; }
void *malloc(void) { return 0; }
void *calloc(void) { return 0; }
void *realloc(void) { return 0; }
void free(void) {}
void *memcpy(void) { return 0; }
void *memmove(void) { return 0; }
void *memset(void) { return 0; }
int memcmp(void) { return 0; }
int strcmp(void) { return 0; }
int strncmp(void) { return 0; }
unsigned long strlen(void) { return 0; }
long strtol(void) { return 0; }
unsigned long strtoul(void) { return 0; }
double strtod(void) { return 0.0; }
char *getenv(void) { return 0; }
int fprintf(void) { return 0; }
int snprintf(void) { return 0; }
int dprintf(void) { return 0; }
int fflush(void) { return 0; }
int clock_gettime(void) { return 0; }
int usleep(void) { return 0; }
int *__errno(void) { return 0; }
const char *strerror(void) { return 0; }
int sigaction(void) { return 0; }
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

"${COMPILER}" -O2 -Wall -Wextra -fPIE -pie \
  -ffreestanding -nostdlib -fno-builtin -fno-stack-protector -mno-outline-atomics \
  -Wl,--no-as-needed -Wl,-dynamic-linker,/system/bin/linker64 \
  "${SCRIPT_DIR}/worker.c" \
  -L"${STUB_DIR}" -lc -ldl \
  -o "${OUT_DIR}/headless-vpu-worker"

chmod 0755 "${OUT_DIR}/headless-vpu-worker"
echo "Built WAVE6 VPU worker in ${OUT_DIR}/headless-vpu-worker"
