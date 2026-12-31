#!/usr/bin/env bash
# Reproducible builder for headless-phone browser WebAssembly modules:
#   1. web/src/wasm/zstd-stream.wasm  (Meta libzstd 1.5.7, BSD-3-Clause)
#   2. web/src/wasm/ext4-seed.wasm    (e2fsprogs 1.47.2 libext2fs LGPL-2.0 + lib/et MIT)
#
# Uses pinned wasi-sdk 25.0 (self-contained clang + wasm-ld + musl sysroot) so builds run
# rootlessly on Linux, WSL, and GitHub Actions without Docker or Emscripten.
#
# Usage:
#   bash web/wasm/build-wasm.sh [--fetch-only]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WEB_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${WEB_ROOT}/src/wasm"
WORK_ROOT="${WASM_BUILD_DIR:-${HOME}/.cache/headless-wasm-build}"
if [[ -z "${WASM_JOBS:-}" ]]; then
  WASM_JOBS="$(nproc 2>/dev/null || echo 4)"
  if [[ "${WASM_JOBS}" =~ ^[1-9][0-9]*$ ]] && (( ${#WASM_JOBS} > 2 || WASM_JOBS > 64 )); then
    WASM_JOBS=64
  fi
fi
if ! [[ "${WASM_JOBS}" =~ ^[1-9][0-9]{0,2}$ ]] || (( WASM_JOBS > 64 )); then
  echo "ERROR: invalid WASM_JOBS='${WASM_JOBS}' (expected integer 1..64)" >&2
  exit 1
fi

WASI_SDK_VER="25.0"
WASI_SDK_TAG="wasi-sdk-25"
WASI_SDK_TAR="wasi-sdk-${WASI_SDK_VER}-x86_64-linux.tar.gz"
WASI_SDK_URL="https://github.com/WebAssembly/wasi-sdk/releases/download/${WASI_SDK_TAG}/${WASI_SDK_TAR}"
WASI_SDK_SHA256="52640dde13599bf127a95499e61d6d640256119456d1af8897ab6725bcf3d89c"

E2FS_VER="1.47.2"
E2FS_TAR="e2fsprogs-${E2FS_VER}.tar.xz"
E2FS_URL="https://mirrors.edge.kernel.org/pub/linux/kernel/people/tytso/e2fsprogs/v${E2FS_VER}/${E2FS_TAR}"
E2FS_SHA256="08242e64ca0e8194d9c1caad49762b19209a06318199b63ce74ae4ef2d74e63c"

ZSTD_VER="1.5.7"
ZSTD_TAR="zstd-${ZSTD_VER}.tar.gz"
ZSTD_URL="https://github.com/facebook/zstd/releases/download/v${ZSTD_VER}/${ZSTD_TAR}"
ZSTD_SHA256="eb33e51f49a15e023950cd7825ca74a4a2b43db8354825ac24fc1b7ee09e6fa3"

FETCH_ONLY=0
if [[ "${1:-}" == "--fetch-only" ]]; then
  FETCH_ONLY=1
fi

mkdir -p "${WORK_ROOT}/dl" "${WORK_ROOT}/src" "${WORK_ROOT}/obj" "${OUT_DIR}"

fetch_verified() {
  local url="$1" file="$2" sha="$3"
  local dest="${WORK_ROOT}/dl/${file}"
  if [[ ! -f "${dest}" ]]; then
    echo "Downloading ${file}..."
    curl -fsSL --retry 3 -o "${dest}" "${url}"
  fi
  echo "${sha}  ${dest}" | sha256sum -c -
}

fetch_verified "${WASI_SDK_URL}" "${WASI_SDK_TAR}" "${WASI_SDK_SHA256}"
fetch_verified "${E2FS_URL}" "${E2FS_TAR}" "${E2FS_SHA256}"
fetch_verified "${ZSTD_URL}" "${ZSTD_TAR}" "${ZSTD_SHA256}"

WASI_SDK_DIR="${WORK_ROOT}/wasi-sdk-${WASI_SDK_VER}-x86_64-linux"
E2FS_SRC="${WORK_ROOT}/src/e2fsprogs-${E2FS_VER}"
ZSTD_SRC="${WORK_ROOT}/src/zstd-${ZSTD_VER}"

[[ -d "${WASI_SDK_DIR}" ]] || tar -xzf "${WORK_ROOT}/dl/${WASI_SDK_TAR}" -C "${WORK_ROOT}"
[[ -d "${E2FS_SRC}" ]] || tar -xJf "${WORK_ROOT}/dl/${E2FS_TAR}" -C "${WORK_ROOT}/src"
[[ -d "${ZSTD_SRC}" ]] || tar -xzf "${WORK_ROOT}/dl/${ZSTD_TAR}" -C "${WORK_ROOT}/src"

if [[ "${FETCH_ONLY}" == "1" ]]; then
  echo "Fetch and verification complete in ${WORK_ROOT}"
  exit 0
fi

CC="${WASI_SDK_DIR}/bin/clang"
AR="${WASI_SDK_DIR}/bin/llvm-ar"
SYSROOT="${WASI_SDK_DIR}/share/wasi-sysroot"

COMMON_CFLAGS=(
  "--target=wasm32-wasi"
  "--sysroot=${SYSROOT}"
  "-O2"
  "-fno-exceptions"
  "-fdebug-prefix-map=${WORK_ROOT}=/build"
  "-fdebug-prefix-map=${SCRIPT_DIR}=/src"
  "-D_WASI_EMULATED_SIGNAL"
  "-D_WASI_EMULATED_PROCESS_CLOCKS"
)

compile_parallel() {
  local label="$1" obj_dir="$2" out_var="$3"
  shift 3
  local -a extra_cflags=()
  while (( $# > 0 )) && [[ "$1" != "--" ]]; do
    extra_cflags+=("$1")
    shift
  done
  shift # skip "--"

  local -n out_objs="${out_var}"
  out_objs=()
  local -a pids=()
  local src base obj
  for src in "$@"; do
    base="$(basename "${src}" .c)"
    obj="${obj_dir}/${base}.o"
    out_objs+=("${obj}")
    while (( $(jobs -pr | wc -l) >= WASM_JOBS )); do
      wait -n || true
    done
    "${CC}" "${COMMON_CFLAGS[@]}" "${extra_cflags[@]}" -c "${src}" -o "${obj}" &
    pids+=("$!")
  done
  local fail=0 pid
  for pid in "${pids[@]}"; do
    wait "${pid}" || fail=1
  done
  if (( fail != 0 )); then
    echo "ERROR: one or more ${label} WASM compilation jobs failed" >&2
    exit 1
  fi
}

echo "=== Building zstd-stream.wasm (zstd ${ZSTD_VER}) ==="
ZSTD_OBJ_DIR="${WORK_ROOT}/obj/zstd"
rm -rf "${ZSTD_OBJ_DIR}"
mkdir -p "${ZSTD_OBJ_DIR}"

ZSTD_COMMON_SRCS=(
  "${ZSTD_SRC}/lib/common/debug.c"
  "${ZSTD_SRC}/lib/common/entropy_common.c"
  "${ZSTD_SRC}/lib/common/error_private.c"
  "${ZSTD_SRC}/lib/common/fse_decompress.c"
  "${ZSTD_SRC}/lib/common/xxhash.c"
  "${ZSTD_SRC}/lib/common/zstd_common.c"
)
ZSTD_DEC_SRCS=(
  "${ZSTD_SRC}/lib/decompress/huf_decompress.c"
  "${ZSTD_SRC}/lib/decompress/zstd_ddict.c"
  "${ZSTD_SRC}/lib/decompress/zstd_decompress.c"
  "${ZSTD_SRC}/lib/decompress/zstd_decompress_block.c"
)

compile_parallel "zstd" "${ZSTD_OBJ_DIR}" ZSTD_OBJS \
  -I"${ZSTD_SRC}/lib" \
  -I"${ZSTD_SRC}/lib/common" \
  -I"${ZSTD_SRC}/lib/decompress" \
  -DZSTD_DISABLE_ASM=1 \
  -DZSTD_LEGACY_SUPPORT=0 \
  -DZSTD_MULTITHREAD=0 \
  -- "${ZSTD_COMMON_SRCS[@]}" "${ZSTD_DEC_SRCS[@]}" "${SCRIPT_DIR}/zstd_stream.c"

"${CC}" "${COMMON_CFLAGS[@]}" \
  -mexec-model=reactor \
  -Wl,--strip-all \
  -Wl,--export=malloc \
  -Wl,--export=free \
  -Wl,--export=zstd_init \
  -Wl,--export=zstd_reset \
  -Wl,--export=zstd_decompress_step \
  -Wl,--export=zstd_get_last_in_consumed \
  -Wl,--export=zstd_get_last_out_produced \
  -Wl,--export=zstd_get_last_hint \
  -Wl,--export=zstd_free \
  -Wl,--initial-memory=2097152 \
  -Wl,--max-memory=67108864 \
  "${ZSTD_OBJS[@]}" \
  -o "${OUT_DIR}/zstd-stream.wasm"

echo "Built ${OUT_DIR}/zstd-stream.wasm ($(stat -c%s "${OUT_DIR}/zstd-stream.wasm") bytes)"

echo "=== Building ext4-seed.wasm (e2fsprogs ${E2FS_VER}) ==="
E2FS_BUILD="${WORK_ROOT}/obj/e2fs"
rm -rf "${E2FS_BUILD}"
mkdir -p "${E2FS_BUILD}/inc/ext2fs" "${E2FS_BUILD}/inc/et"

# Generate ext2_err.h / ext2_err.c from ext2_err.et using Python (no host compile_et needed).
python3 "${SCRIPT_DIR}/gen_ext2_err.py" \
  "${E2FS_SRC}/lib/ext2fs/ext2_err.et.in" \
  "${E2FS_BUILD}/inc/ext2fs/ext2_err.h" \
  "${E2FS_BUILD}/ext2_err.c"

# Generate minimal wasm32-wasi ext2_types.h and config.h
cat > "${E2FS_BUILD}/inc/config.h" <<'EOF'
#define PACKAGE "e2fsprogs"
#define PACKAGE_VERSION "1.47.2"
#define VERSION "1.47.2"
#define HAVE_STDINT_H 1
#define HAVE_STDLIB_H 1
#define HAVE_STRING_H 1
#define HAVE_STRINGS_H 1
#define HAVE_UNISTD_H 1
#define HAVE_ERRNO_H 1
#define HAVE_INTTYPES_H 1
#define HAVE_LIMITS_H 1
#define HAVE_SYS_STAT_H 1
#define HAVE_SYS_TYPES_H 1
#define HAVE_SYS_TIME_H 1
#define HAVE_TIME_H 1
#define HAVE_FCNTL_H 1
#define HAVE_STRNLEN 1
#define HAVE_STRCASECMP 1
#define HAVE_STRDUP 1
#define HAVE_SNPRINTF 1
#define HAVE_GETTIMEOFDAY 1
#define HAVE_EXT2_IOCTLS 0
#define SIZEOF_SHORT 2
#define SIZEOF_INT 4
#define SIZEOF_LONG 4
#define SIZEOF_LONG_LONG 8
#define SIZEOF_OFF_T 8
#define SIZEOF_TIME_T 8
#define NO_INLINE_FUNCS 0
#define DISABLE_BACKTRACE 1
/* WASI does not provide POSIX uid/gid/sync syscalls; provide safe no-op shims. */
#include <sys/types.h>
static inline uid_t getuid(void) { return 0; }
static inline uid_t geteuid(void) { return 0; }
static inline gid_t getgid(void) { return 0; }
static inline gid_t getegid(void) { return 0; }
static inline int getpagesize(void) { return 4096; }
EOF

cat > "${E2FS_BUILD}/inc/ext2fs/ext2_types.h" <<'EOF'
#ifndef _EXT2_TYPES_H
#define _EXT2_TYPES_H
#include <stdint.h>
typedef uint8_t  __u8;
typedef int8_t   __s8;
typedef uint16_t __u16;
typedef int16_t  __s16;
typedef uint32_t __u32;
typedef int32_t  __s32;
typedef uint64_t __u64;
typedef int64_t  __s64;
typedef __u16    __le16;
typedef __u32    __le32;
typedef __u64    __le64;
typedef __u16    __be16;
typedef __u32    __be32;
typedef __u64    __be64;
#ifndef __bitwise
#define __bitwise
#endif
#ifndef __force
#define __force
#endif
#endif
EOF

# Generate crc32c_table.h using host compiler or Python
python3 "${SCRIPT_DIR}/gen_crc32c_table.py" "${E2FS_BUILD}/inc/ext2fs/crc32c_table.h"

# Copy headers into staging include path
cp "${E2FS_SRC}/lib/ext2fs/"*.h "${E2FS_BUILD}/inc/ext2fs/"
cp "${E2FS_SRC}/lib/et/com_err.h" "${E2FS_BUILD}/inc/et/"

# Core portable libext2fs + lib/et sources (excluding POSIX unix_io / unix-only device probing)
E2FS_SRCS=(
  "${E2FS_BUILD}/ext2_err.c"
  "${E2FS_SRC}/lib/et/error_message.c"
  "${E2FS_SRC}/lib/et/et_name.c"
  "${E2FS_SRC}/lib/et/com_err.c"
  "${E2FS_SRC}/lib/ext2fs/alloc.c"
  "${E2FS_SRC}/lib/ext2fs/alloc_sb.c"
  "${E2FS_SRC}/lib/ext2fs/alloc_stats.c"
  "${E2FS_SRC}/lib/ext2fs/alloc_tables.c"
  "${E2FS_SRC}/lib/ext2fs/atexit.c"
  "${E2FS_SRC}/lib/ext2fs/badblocks.c"
  "${E2FS_SRC}/lib/ext2fs/bb_inode.c"
  "${E2FS_SRC}/lib/ext2fs/bitmaps.c"
  "${E2FS_SRC}/lib/ext2fs/bitops.c"
  "${E2FS_SRC}/lib/ext2fs/blkmap64_ba.c"
  "${E2FS_SRC}/lib/ext2fs/blkmap64_rb.c"
  "${E2FS_SRC}/lib/ext2fs/blknum.c"
  "${E2FS_SRC}/lib/ext2fs/block.c"
  "${E2FS_SRC}/lib/ext2fs/bmap.c"
  "${E2FS_SRC}/lib/ext2fs/check_desc.c"
  "${E2FS_SRC}/lib/ext2fs/closefs.c"
  "${E2FS_SRC}/lib/ext2fs/crc16.c"
  "${E2FS_SRC}/lib/ext2fs/crc32c.c"
  "${E2FS_SRC}/lib/ext2fs/csum.c"
  "${E2FS_SRC}/lib/ext2fs/dblist.c"
  "${E2FS_SRC}/lib/ext2fs/dblist_dir.c"
  "${E2FS_SRC}/lib/ext2fs/dirblock.c"
  "${E2FS_SRC}/lib/ext2fs/dirhash.c"
  "${E2FS_SRC}/lib/ext2fs/dir_iterate.c"
  "${E2FS_SRC}/lib/ext2fs/expanddir.c"
  "${E2FS_SRC}/lib/ext2fs/ext_attr.c"
  "${E2FS_SRC}/lib/ext2fs/extent.c"
  "${E2FS_SRC}/lib/ext2fs/fallocate.c"
  "${E2FS_SRC}/lib/ext2fs/fileio.c"
  "${E2FS_SRC}/lib/ext2fs/finddev.c"
  "${E2FS_SRC}/lib/ext2fs/flushb.c"
  "${E2FS_SRC}/lib/ext2fs/freefs.c"
  "${E2FS_SRC}/lib/ext2fs/gen_bitmap.c"
  "${E2FS_SRC}/lib/ext2fs/gen_bitmap64.c"
  "${E2FS_SRC}/lib/ext2fs/get_num_dirs.c"
  "${E2FS_SRC}/lib/ext2fs/hashmap.c"
  "${E2FS_SRC}/lib/ext2fs/i_block.c"
  "${E2FS_SRC}/lib/ext2fs/ind_block.c"
  "${E2FS_SRC}/lib/ext2fs/initialize.c"
  "${E2FS_SRC}/lib/ext2fs/inline.c"
  "${E2FS_SRC}/lib/ext2fs/inline_data.c"
  "${E2FS_SRC}/lib/ext2fs/inode.c"
  "${E2FS_SRC}/lib/ext2fs/io_manager.c"
  "${E2FS_SRC}/lib/ext2fs/link.c"
  "${E2FS_SRC}/lib/ext2fs/llseek.c"
  "${E2FS_SRC}/lib/ext2fs/lookup.c"
  "${E2FS_SRC}/lib/ext2fs/mkdir.c"
  "${E2FS_SRC}/lib/ext2fs/mkjournal.c"
  "${E2FS_SRC}/lib/ext2fs/mmp.c"
  "${E2FS_SRC}/lib/ext2fs/namei.c"
  "${E2FS_SRC}/lib/ext2fs/native.c"
  "${E2FS_SRC}/lib/ext2fs/newdir.c"
  "${E2FS_SRC}/lib/ext2fs/nls_utf8.c"
  "${E2FS_SRC}/lib/ext2fs/openfs.c"
  "${E2FS_SRC}/lib/ext2fs/orphan.c"
  "${E2FS_SRC}/lib/ext2fs/punch.c"
  "${E2FS_SRC}/lib/ext2fs/rbtree.c"
  "${E2FS_SRC}/lib/ext2fs/read_bb.c"
  "${E2FS_SRC}/lib/ext2fs/read_bb_file.c"
  "${E2FS_SRC}/lib/ext2fs/res_gdt.c"
  "${E2FS_SRC}/lib/ext2fs/rw_bitmaps.c"
  "${E2FS_SRC}/lib/ext2fs/sha512.c"
  "${E2FS_SRC}/lib/ext2fs/swapfs.c"
  "${E2FS_SRC}/lib/ext2fs/symlink.c"
  "${E2FS_SRC}/lib/ext2fs/unlink.c"
  "${E2FS_SRC}/lib/ext2fs/valid_blk.c"
  "${E2FS_SRC}/lib/ext2fs/version.c"
)

compile_parallel "e2fsprogs" "${E2FS_BUILD}" E2FS_OBJS \
  -DHAVE_CONFIG_H \
  -I"${E2FS_BUILD}/inc" \
  -I"${E2FS_BUILD}/inc/ext2fs" \
  -I"${E2FS_SRC}/lib" \
  -I"${E2FS_SRC}/lib/ext2fs" \
  -I"${E2FS_SRC}/lib/et" \
  -Wno-unused-parameter \
  -Wno-sign-compare \
  -Wno-deprecated-declarations \
  -- "${E2FS_SRCS[@]}" "${SCRIPT_DIR}/ext4_seed.c"

"${AR}" rcs "${E2FS_BUILD}/libext2fs_wasm.a" "${E2FS_OBJS[@]}"

"${CC}" "${COMMON_CFLAGS[@]}" \
  -mexec-model=reactor \
  -Wl,--strip-all \
  -Wl,--export=malloc \
  -Wl,--export=free \
  -Wl,--export=headless_probe_rootfs_capabilities \
  -Wl,--export=headless_read_regular_file \
  -Wl,--export=headless_inject_nocloud_seed \
  -Wl,--export=headless_stage_begin \
  -Wl,--export=headless_stage_abort \
  -Wl,--export=headless_stage_file_open \
  -Wl,--export=headless_stage_file_write \
  -Wl,--export=headless_stage_file_close \
  -Wl,--export=headless_stage_finish \
  -Wl,--export=headless_stage_verify_open \
  -Wl,--export=headless_stage_verify_read \
  -Wl,--export=headless_stage_verify_close \
  -Wl,--export=headless_last_error_ptr \
  -Wl,--export=headless_last_error_len \
  -Wl,--initial-memory=4194304 \
  -Wl,--max-memory=67108864 \
  "${E2FS_BUILD}/ext4_seed.o" \
  "${E2FS_BUILD}/libext2fs_wasm.a" \
  -lwasi-emulated-signal \
  -lwasi-emulated-process-clocks \
  -o "${OUT_DIR}/ext4-seed.wasm"

echo "Built ${OUT_DIR}/ext4-seed.wasm ($(stat -c%s "${OUT_DIR}/ext4-seed.wasm") bytes)"

(
  cd "${OUT_DIR}"
  LC_ALL=C sha256sum ext4-seed.wasm zstd-stream.wasm > "${SCRIPT_DIR}/WASM-CHECKSUMS.txt"
)
cat "${SCRIPT_DIR}/WASM-CHECKSUMS.txt"
