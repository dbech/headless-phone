#!/usr/bin/env bash
# Verify SHA256SUMS.txt in each package directory and deduplicate packages into --dest-dir
# while enforcing byte-identical SHA-256 across per-device builds.
set -euo pipefail

DEST_DIR="" PKG_GLOB="" SKIP_PREFIX=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dest-dir) DEST_DIR="$2"; shift 2 ;;
    --pkg-glob) PKG_GLOB="$2"; shift 2 ;;
    --skip-prefix) SKIP_PREFIX="$2"; shift 2 ;;
    --) shift; break ;;
    *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -n "${DEST_DIR}" && -n "${PKG_GLOB}" ]] && mkdir -p "${DEST_DIR}"

shopt -s nullglob
checked_dirs=0 staged_files=0
for pkg_dir in "$@"; do
  [[ -d "${pkg_dir}" ]] || continue
  (cd "${pkg_dir}" && sha256sum -c SHA256SUMS.txt)
  checked_dirs=$((checked_dirs + 1))
  for pkg in "${pkg_dir}"/${PKG_GLOB}; do
    [[ -f "${pkg}" ]] || continue
    base="$(basename "${pkg}")"
    [[ -n "${SKIP_PREFIX}" && "${base}" == "${SKIP_PREFIX}"* ]] && continue
    if [[ -f "${DEST_DIR}/${base}" ]]; then
      sha_a="$(sha256sum "${DEST_DIR}/${base}" | awk '{print $1}')"
      sha_b="$(sha256sum "${pkg}" | awk '{print $1}')"
      if [[ "${sha_a}" != "${sha_b}" ]]; then
        echo "ERROR: non-reproducible duplicate package ${base} across builds (${sha_a} != ${sha_b})" >&2
        exit 1
      fi
    else
      cp -a "${pkg}" "${DEST_DIR}/${base}"
      staged_files=$((staged_files + 1))
    fi
  done
done
shopt -u nullglob
(( checked_dirs > 0 && staged_files > 0 )) || { echo "ERROR: no verified packages staged" >&2; exit 1; }
echo "Verified and deduplicated ${staged_files} unique package(s) from ${checked_dirs} artifact directory(ies)."
