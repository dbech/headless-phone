#!/usr/bin/env bash
# Wrap DTB + kernel Image + initrd in the boot shim (see start.S).
#   build.sh DTB IMAGE INITRD CMDLINE OUT
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DTB="$1" IMAGE="$2" INITRD="$3" CMDLINE="$4" OUT="$5"
C="${CROSS_COMPILE-aarch64-linux-gnu-}"
if [[ "$(uname -m)" == "aarch64" ]] && ! command -v "${C}gcc" >/dev/null; then C=""; fi
T="$(mktemp -d)"
trap 'rm -rf "${T}"' EXIT

"${C}gcc" -c -o "${T}/start.o" "${HERE}/start.S"
"${C}gcc" -Os -Wall -Werror -ffreestanding -fno-builtin -fno-stack-protector -fno-pic \
  -mcmodel=tiny -mgeneral-regs-only -mstrict-align -fno-tree-loop-distribute-patterns \
  -fno-asynchronous-unwind-tables -c -o "${T}/handoff.o" "${HERE}/handoff.c"
"${C}ld" -T "${HERE}/shim.ld" -o "${T}/shim.elf" "${T}/start.o" "${T}/handoff.o"
"${C}objcopy" -O binary "${T}/shim.elf" "${T}/shim.bin"

# INITRD_DEST in start.S; the shim moves the end when it appends the bootconfig
size="$(stat -c%s "${INITRD}")"
end="$(printf '%x' $((0x90000000 + (size + 15) / 16 * 16)))"
cp "${DTB}" "${T}/dtb"
fdtput -t x "${T}/dtb" /chosen linux,initrd-start 0 90000000
fdtput -t x "${T}/dtb" /chosen linux,initrd-end 0 "${end}"
fdtput -t s "${T}/dtb" /chosen bootargs "${CMDLINE}"
python3 "${HERE}/pack-shim.py" "${T}/shim.bin" "${T}/dtb" "${IMAGE}" "${INITRD}" "${OUT}"
