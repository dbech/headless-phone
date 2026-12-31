#!/usr/bin/env bash
# Shared arm64 freestanding Bionic toolchain discovery, compiler flags, and
# synthetic LIBC-versioned stub library builder for tools/*/build.sh.
#
# Zero Android headers, zero NDK, and zero proprietary blobs at build time:
# at runtime on the device, Android's read-only bionic linker64 + libc/libdl
# from the phone's own super partition resolve every dynamic symbol.
#
# Usage (from tools/<subsys>/build.sh):
#   SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
#   TOOLS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
#   OUT_DIR="${1:-${SCRIPT_DIR}/out}"
#   source "${TOOLS_DIR}/_bionic_common.sh"
#   bionic_detect_compiler
#   bionic_init_stubs <subsys>   # optional; omit for pure standalone shims

bionic_detect_compiler() {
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
}

# Freestanding pure-Bionic arm64 compile/link flags shared by all workers and shims.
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

BIONIC_PIE_FLAGS=(
  -fPIE
  -pie
  -Wl,--dynamic-linker=/system/bin/linker64
)

# Generate and compile synthetic LIBC-versioned libc.so and libdl.so into STUB_DIR
# (cleaned up automatically on EXIT). Only symbols actually referenced by a target
# object file appear in its dynamic symbol table at link time.
bionic_init_stubs() {
  local tag="${1:-bionic}"
  STUB_DIR="$(mktemp -d "/tmp/headless-${tag}-stubs-XXXXXX")"
  trap 'rm -rf "${STUB_DIR}"' EXIT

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
int pipe(void) { return 0; }
long lseek(void) { return 0; }
long read(void) { return 0; }
long write(void) { return 0; }
int ftruncate(void) { return 0; }
int ioctl(void) { return 0; }
void *mmap(void) { return 0; }
int munmap(void) { return 0; }
int eventfd(void) { return 0; }
int poll(void) { return 0; }
long syscall(void) { return 0; }
void *malloc(void) { return 0; }
void *calloc(void) { return 0; }
void *realloc(void) { return 0; }
void free(void) {}
void abort(void) {}
void _exit(void) {}
int getpid(void) { return 0; }
int usleep(void) { return 0; }
int nanosleep(void) { return 0; }
int clock_gettime(void) { return 0; }
int sigaction(void) { return 0; }
int pthread_create(void) { return 0; }
int pthread_join(void) { return 0; }
int pthread_mutex_init(void) { return 0; }
int pthread_mutex_destroy(void) { return 0; }
int pthread_mutex_lock(void) { return 0; }
int pthread_mutex_unlock(void) { return 0; }
void *memcpy(void) { return 0; }
void *memset(void) { return 0; }
int memcmp(void) { return 0; }
int strcmp(void) { return 0; }
unsigned long strlen(void) { return 0; }
int atoi(void) { return 0; }
long strtol(void) { return 0; }
double strtod(void) { return 0.0; }
char *getenv(void) { return 0; }
int *__errno(void) { return 0; }
const char *strerror(void) { return 0; }
int fprintf(void) { return 0; }
int vfprintf(void) { return 0; }
int dprintf(void) { return 0; }
int fflush(void) { return 0; }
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
}
