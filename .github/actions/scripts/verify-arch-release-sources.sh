#!/usr/bin/env bash
# Validate Arch Linux ARM GPL corresponding-source release requirements for one device directory.
set -euo pipefail

DIR="" DEVICE="" COMPRESSED="false"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DIR="$2"; shift 2 ;;
    --device) DEVICE="$2"; shift 2 ;;
    --compressed) COMPRESSED="$2"; shift 2 ;;
    *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -d "${DIR}" && -n "${DEVICE}" ]]

if [[ "${DEVICE}" == "base" ]]; then
  if [[ "${COMPRESSED}" == "true" ]]; then
    test -s "${DIR}/base-rootfs-arch.simg.zst"
  else
    test -s "${DIR}/base-rootfs-arch.simg"
  fi
  NOTICE="${DIR}/SOURCES-AND-LICENSES-rootfs-arch.txt"
else
  if [[ "${COMPRESSED}" == "true" ]]; then
    test -s "${DIR}/userdata-${DEVICE}-arch.simg.zst"
  else
    test -s "${DIR}/userdata-${DEVICE}-arch.simg"
  fi
  test ! -e "${DIR}/headless-phone-system-${DEVICE}-arch.tar.zst"
  NOTICE="${DIR}/SOURCES-AND-LICENSES-rootfs-${DEVICE}-arch.txt"
fi
test -s "${NOTICE}"
if grep -Fq 'LOCAL DEVELOPMENT ONLY' "${NOTICE}"; then
  echo "ERROR: ${NOTICE} is a local-only build without upstream corresponding sources" >&2
  exit 1
fi

shopt -s nullglob
if [[ "${DEVICE}" == "base" ]]; then
  if [[ -f "${DIR}/rootfs-arch-source.tar" ]]; then
    arch_src_tars=("${DIR}/rootfs-arch-source.tar")
  else
    arch_src_tars=("${DIR}"/rootfs-arch-source-part*.tar)
  fi
else
  if [[ -f "${DIR}/rootfs-arch-source-${DEVICE}.tar" ]]; then
    arch_src_tars=("${DIR}/rootfs-arch-source-${DEVICE}.tar")
  else
    arch_src_tars=("${DIR}"/rootfs-arch-source-"${DEVICE}"-part*.tar)
  fi
fi
shopt -u nullglob
test "${#arch_src_tars[@]}" -gt 0
for idx in "${!arch_src_tars[@]}"; do
  src_tar="${arch_src_tars[$idx]}"
  test -s "${src_tar}"
  src_sz="$(stat -c%s "${src_tar}")"
  if (( src_sz >= 2000000000 )); then
    echo "ERROR: ${src_tar} (${src_sz} bytes) exceeds GitHub 2 GiB release asset limit" >&2
    exit 1
  fi
  tar -tf "${src_tar}" >/dev/null
  (( idx != 0 )) || tar -tf "${src_tar}" MANIFEST.json >/dev/null
  src_sha="$(sha256sum "${src_tar}" | awk '{print $1}')"
  grep -Fq "${src_sha}  $(basename "${src_tar}")" "${NOTICE}"
done
