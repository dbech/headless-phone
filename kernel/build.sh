#!/usr/bin/env bash
# Build kernel, modules, DTBs, and DTBO for a target device profile.
#
# Supported KERNEL_BACKEND values (set in devices/<device>/device.env):
#   - grapheneos-6.1  : Kleaf Bazel build against GrapheneOS 6.1 Pixel kernel (Pixels 6-9 + 10a)
#   - grapheneos-6.18 : Kleaf Bazel build against GrapheneOS 6.18 Pixel kernel (Pixel 10 / laguna)
#   - mainline        : Standard arm64 kbuild (`make ARCH=arm64`) for mainline/postmarketOS phones
#
# Usage:
#   kernel/build.sh <device>
#
# Environment variables:
#   BUILD_MODE       custom (default, applies kernel/headless.fragment + mainline-trim.fragment on mainline) | baseline (unmodified)
#   BUILD_WORKDIR    Scratch dir for kernel source + Bazel/kbuild cache (default: /tmp/headless-build)
#   KERNEL_SRC_DIR   Optional existing local kernel source tree (used by mainline backend)
#   OUT_DIR          Output directory for dist artifacts (default: <repo>/out/<device>)
#   CI_JOBS          Parallel jobs (default: min(nproc, 8, RAM-aware cap when <24 GiB RAM))
#   LTO_MODE         thin (default on 6.1) | none (default on 6.18) | full (Kleaf backends)
#   KLEAF_LOCAL         1 (default in CI: --config=local --spawn_strategy=local) | 0
#   KLEAF_DISK_CACHE     Optional local Bazel --disk_cache directory for warm Kleaf rebuilds
#   KLEAF_LOCAL_RAM_MB   Optional Bazel --local_ram_resources cap in MiB for Kleaf builds
#   USE_CCACHE           auto (local default) | 1 | 0 (CI default) — wrap mainline CC with ccache
#   MAINLINE_ALL_DTBS    0 (default: compile only configured DTB_FILES/EXTRA_DTB_FILES/DTBO_FILES) | 1 (all dtbs)
#   MAINLINE_TRIM_CONFIG 1 (default: merge kernel/mainline-trim.fragment on mainline custom builds) | 0
#   CROSS_COMPILE       Optional arm64 cross-compiler prefix for mainline (auto-detected on non-arm64)
#   KERNEL_LOCALVERSION Optional CONFIG_LOCALVERSION suffix for custom builds (default: -hp<tag> on
#                       v* release tags or -hp<sha7> on dev builds so every release gets a distinct
#                       uname -r for safe side-by-side APT/Pacman kernel co-installation & rollback;
#                       set KERNEL_LOCALVERSION="" explicitly to opt out)

resolve_kmod_tool() {
  local tool="$1"
  local bin=""
  bin="$(command -v "${tool}" 2>/dev/null || true)"
  if [[ -z "${bin}" && -x "/usr/sbin/${tool}" ]]; then
    bin="/usr/sbin/${tool}"
  elif [[ -z "${bin}" && -x "/sbin/${tool}" ]]; then
    bin="/sbin/${tool}"
  fi
  printf '%s' "${bin}"
}

# Verify that every module under mod_dir shares a consistent vermagic (optionally
# matching expected_kver) and that kernel_path contains that exact vermagic.
# Sets VERIFIED_VERMAGIC and VERIFIED_KO_COUNT on success.
verify_kernel_vermagic() {
  local mod_dir="$1" kernel_path="$2" expected_kver="${3:-}"
  VERIFIED_VERMAGIC=""
  VERIFIED_KO_COUNT=0

  local modinfo_bin
  modinfo_bin="$(resolve_kmod_tool modinfo)"
  if [[ -z "${modinfo_bin}" ]]; then
    echo "ERROR: modinfo not found (install kmod) — cannot verify kernel module vermagic" >&2
    return 1
  fi

  local expected_vm="" vm_mismatch=0 ko_count=0 ko_path="" ko_vm=""
  while IFS= read -r ko_path; do
    [[ -z "${ko_path}" ]] && continue
    ko_count=$((ko_count + 1))
    ko_vm="$("${modinfo_bin}" -F vermagic "${ko_path}" 2>/dev/null | sed 's/[[:space:]]*$//' || true)"
    if [[ -z "${ko_vm}" ]]; then
      echo "ERROR: empty vermagic in module $(basename "${ko_path}")" >&2
      vm_mismatch=$((vm_mismatch + 1))
    elif [[ -n "${expected_kver}" && "${ko_vm%% *}" != "${expected_kver}" ]]; then
      echo "ERROR: module $(basename "${ko_path}") vermagic release '${ko_vm%% *}' != KVER '${expected_kver}'" >&2
      vm_mismatch=$((vm_mismatch + 1))
    elif [[ -z "${expected_vm}" ]]; then
      expected_vm="${ko_vm}"
    elif [[ "${ko_vm}" != "${expected_vm}" ]]; then
      echo "ERROR: module vermagic mismatch in $(basename "${ko_path}"): '${ko_vm}' != '${expected_vm}'" >&2
      vm_mismatch=$((vm_mismatch + 1))
    fi
  done < <(find "${mod_dir}" -type f \( -name '*.ko' -o -name '*.ko.*' \) | sort)

  if [[ "${vm_mismatch}" -gt 0 || -z "${expected_vm}" ]]; then
    echo "ERROR: ${vm_mismatch}/${ko_count} module(s) have invalid or mismatched vermagic (refusing to continue)" >&2
    return 1
  fi
  if [[ ! -f "${kernel_path}" ]]; then
    echo "ERROR: kernel image not found for vermagic verification: ${kernel_path}" >&2
    return 1
  fi

  local -a decomp=()
  case "${kernel_path}" in
    *.lz4) decomp=(lz4 -dc) ;;
    *.gz)  decomp=(gzip -dc) ;;
    *.zst) decomp=(zstd -dc) ;;
  esac
  local vm_ok=0
  if [[ "${#decomp[@]}" -gt 0 ]]; then
    if "${decomp[@]}" "${kernel_path}" | grep -aF -- "${expected_vm}" >/dev/null; then
      vm_ok=1
    fi
  elif grep -aF -- "${expected_vm}" "${kernel_path}" >/dev/null; then
    vm_ok=1
  fi
  if [[ "${vm_ok}" -ne 1 ]]; then
    echo "ERROR: packed kernel ${kernel_path} does not match module vermagic '${expected_vm}'" >&2
    return 1
  fi

  VERIFIED_VERMAGIC="${expected_vm}"
  VERIFIED_KO_COUNT="${ko_count}"
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEVICE="${1:-raven}"
DEVICE_ENV="${REPO_ROOT}/devices/${DEVICE}/device.env"
VERSIONS_ENV="${REPO_ROOT}/kernel/VERSIONS.env"

if [[ ! -f "${DEVICE_ENV}" ]]; then
  echo "ERROR: unknown device '${DEVICE}' (missing ${DEVICE_ENV})" >&2
  exit 1
fi

# shellcheck source=/dev/null
source "${VERSIONS_ENV}"
# shellcheck source=/dev/null
source "${DEVICE_ENV}"

resolve_default_jobs() {
  local cpus="${1:-$(nproc)}"
  local meminfo="${2:-/proc/meminfo}"
  local jobs="${cpus}"
  if [[ "${jobs}" -gt 8 ]]; then
    jobs=8
  fi
  if [[ -r "${meminfo}" ]]; then
    local mem_kib
    mem_kib="$(awk '/^MemTotal:/ {print $2; exit}' "${meminfo}" 2>/dev/null || true)"
    # Cap default parallelism at ~1 job per 2 GiB RAM when total memory is under 24 GiB
    # (prevents OOM/swap thrashing on high-core, moderate-RAM hosts like 16-vCPU/15-GiB WSL2).
    if [[ "${mem_kib}" =~ ^[0-9]+$ ]] && (( mem_kib < 25165824 )); then
      local ram_jobs=$(( mem_kib / 2097152 ))
      if (( ram_jobs < 2 )); then ram_jobs=2; fi
      if (( jobs > ram_jobs )); then jobs="${ram_jobs}"; fi
    fi
  fi
  printf '%s\n' "${jobs}"
}

resolve_mainline_dtb_targets() {
  if [[ "${MAINLINE_ALL_DTBS:-0}" == "1" ]]; then
    printf '%s\n' "dtbs"
    return 0
  fi
  local raw=()
  local item
  for item in ${DTB_FILES:-} ${EXTRA_DTB_FILES:-}; do
    [[ -n "${item}" ]] && raw+=("${item}")
  done
  if [[ "${HAS_DTBO:-0}" == "1" && -z "${PREBUILT_DTBO:-}" ]]; then
    for item in ${DTBO_FILES:-}; do
      [[ -n "${item}" ]] && raw+=("${item}")
    done
  fi
  if [[ "${#raw[@]}" -eq 0 ]]; then
    printf '%s\n' "dtbs"
    return 0
  fi
  local unique=()
  local seen=" "
  for item in "${raw[@]}"; do
    # Targeted kbuild DTB/DTBO rules require normalized relative vendor/name.dtb(o) segments.
    if [[ ! "${item}" =~ ^([A-Za-z0-9][A-Za-z0-9_.-]*/)+[A-Za-z0-9][A-Za-z0-9_.-]*\.dtbo?$ || "${item}" == *".."* ]]; then
      printf '%s\n' "dtbs"
      return 0
    fi
    if [[ "${seen}" != *" ${item} "* ]]; then
      unique+=("${item}")
      seen+="${item} "
    fi
  done
  printf '%s\n' "${unique[@]}"
}

BUILD_MODE="${BUILD_MODE:-custom}"
if [[ "${BUILD_MODE}" != "custom" && "${BUILD_MODE}" != "baseline" ]]; then
  echo "ERROR: invalid BUILD_MODE='${BUILD_MODE}' (expected custom or baseline)" >&2
  exit 1
fi
BUILD_WORKDIR="${BUILD_WORKDIR:-/tmp/headless-build}"
OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/${DEVICE}}"
DEFAULT_JOBS="$(resolve_default_jobs)"
CI_JOBS="${CI_JOBS:-${DEFAULT_JOBS}}"
if [[ -z "${USE_CCACHE+x}" ]]; then
  if [[ "${CI:-}" == "true" || "${CI:-}" == "1" ]]; then
    USE_CCACHE="0"
  else
    USE_CCACHE="auto"
  fi
fi
MAINLINE_ALL_DTBS="${MAINLINE_ALL_DTBS:-0}"
if [[ ! "${MAINLINE_ALL_DTBS}" =~ ^[01]$ ]]; then
  echo "ERROR: invalid MAINLINE_ALL_DTBS='${MAINLINE_ALL_DTBS}' (expected 0 or 1)" >&2
  exit 1
fi
if [[ -n "${KLEAF_DISK_CACHE:-}" && "${KLEAF_DISK_CACHE}" != /* ]]; then
  KLEAF_DISK_CACHE="${PWD}/${KLEAF_DISK_CACHE}"
fi
if [[ -z "${LTO_MODE:-}" ]]; then
  # GrapheneOS disables LTO on 6.18 Pixel builds (Rust/BTF incompatibility); keep thin on 6.1.
  if [[ "${KERNEL_BACKEND}" == "grapheneos-6.18" ]]; then
    LTO_MODE="none"
  else
    LTO_MODE="thin"
  fi
fi
KLEAF_LOCAL="${KLEAF_LOCAL:-1}"

# Resolve a short, deterministic CONFIG_LOCALVERSION suffix for custom builds so every
# tagged release (and dev commit) produces a distinct `uname -r` across all kernel backends
# (allowing APT/Pacman versioned kernel packages to co-install side-by-side even when the
# upstream kernel commit has not changed, e.g. for initramfs/Kconfig/patch updates).
# Note: on grapheneos-6.18 (rango), setting CONFIG_LOCALVERSION via --defconfig_fragment
# cleanly replaces gki_defconfig's default `-4k` suffix while preserving 4K page size.
if [[ -z "${KERNEL_LOCALVERSION+x}" ]]; then
  if [[ "${BUILD_MODE}" == "custom" ]]; then
    _hp_rel_raw=""
    if [[ "${GITHUB_REF:-}" =~ ^refs/tags/v[0-9] ]]; then
      _hp_rel_raw="${GITHUB_REF#refs/tags/}"
    elif [[ "${HEADLESS_VERSION:-}" =~ ^v?[0-9] ]]; then
      _hp_rel_raw="${HEADLESS_VERSION}"
    fi
    if [[ -n "${_hp_rel_raw}" ]]; then
      _hp_rel_norm="${_hp_rel_raw#v}"
      _hp_rel_cand="-hp${_hp_rel_norm}"
      if [[ "${_hp_rel_cand}" =~ ^-[a-z0-9][a-z0-9.-]{0,13}$ && "${_hp_rel_cand}" != *..* ]]; then
        KERNEL_LOCALVERSION="${_hp_rel_cand}"
      else
        # Hash tags with uppercase/`+`/special chars or >15-char length (e.g. v0.8.0+1, v0.8.0-RC1)
        # so distinct tags on the same commit never collide on lowercase folding or a commit-SHA fallback.
        _hp_tag_hash="$(printf '%s' "${_hp_rel_norm}" | sha256sum | awk '{print substr($1, 1, 8)}')"
        KERNEL_LOCALVERSION="-hpr${_hp_tag_hash}"
        unset _hp_tag_hash
      fi
      unset _hp_rel_norm _hp_rel_cand
    else
      _hp_sha="${GITHUB_SHA:-}"
      if [[ -z "${_hp_sha}" ]]; then
        _hp_sha="$(git -C "${REPO_ROOT}" rev-parse --short=7 HEAD 2>/dev/null || true)"
      fi
      _hp_sha="${_hp_sha:0:7}"
      if [[ "${_hp_sha}" =~ ^[0-9A-Fa-f]{7}$ ]]; then
        KERNEL_LOCALVERSION="-hp${_hp_sha,,}"
      else
        KERNEL_LOCALVERSION="-hpdev"
      fi
      unset _hp_sha
    fi
    unset _hp_rel_raw
  else
    KERNEL_LOCALVERSION=""
  fi
fi
if [[ "${BUILD_MODE}" != "custom" && -n "${KERNEL_LOCALVERSION}" ]]; then
  echo "ERROR: KERNEL_LOCALVERSION='${KERNEL_LOCALVERSION}' cannot be used with BUILD_MODE='${BUILD_MODE}'" >&2
  exit 1
fi
if [[ -n "${KERNEL_LOCALVERSION}" ]]; then
  # Keep suffix <= 15 chars, lowercase Debian/Arch package-name safe, and free of `..`
  # (rejected by pacman/build_repo.py) so every backend stays within Linux's 64-byte UTS_RELEASE limit.
  if ! [[ "${KERNEL_LOCALVERSION}" =~ ^-[a-z0-9][a-z0-9.-]{0,13}$ ]] || [[ "${KERNEL_LOCALVERSION}" == *..* ]]; then
    echo "ERROR: invalid KERNEL_LOCALVERSION='${KERNEL_LOCALVERSION}' (expected <=15 chars matching ^-[a-z0-9][a-z0-9.-]{0,13}$ without '..')" >&2
    exit 1
  fi
fi

KERNEL_OUT="${OUT_DIR}/kernel"
mkdir -p "${BUILD_WORKDIR}" "${KERNEL_OUT}"

echo "=== headless-phone kernel build ==="
echo "  device       : ${DEVICE} (${DEVICE_NAME})"
echo "  backend      : ${KERNEL_BACKEND}"
echo "  mode         : ${BUILD_MODE}"
echo "  localversion : ${KERNEL_LOCALVERSION:-<none>}"
echo "  jobs         : ${CI_JOBS}"
echo "  workdir      : ${BUILD_WORKDIR}"
echo "  out          : ${KERNEL_OUT}"

validate_kernel_release() {
  local kver="$1"
  if [[ "${#kver}" -gt 64 ]]; then
    echo "ERROR: kernel release '${kver}' exceeds 64-byte Linux UTS_RELEASE limit (${#kver} chars)" >&2
    exit 1
  fi
  if [[ -n "${KERNEL_LOCALVERSION}" && "${kver}" != *"${KERNEL_LOCALVERSION}"* ]]; then
    echo "ERROR: kernel release '${kver}' missing expected KERNEL_LOCALVERSION '${KERNEL_LOCALVERSION}'" >&2
    exit 1
  fi
}

finalize_kernel_build() {
  local patch_manifest="$1" mod_cnt="$2"
  shift 2
  if [[ -f "${KERNEL_OUT}/kernel.config" ]]; then
    local check_cfg="${CHECK_CONFIG_SH:-/opt/headless-phone/check-config.sh}"
    if [[ -x "${check_cfg}" ]]; then
      echo "--- Running Docker check-config.sh ---"
      "${check_cfg}" "${KERNEL_OUT}/kernel.config" > "${KERNEL_OUT}/check-config.txt" 2>&1 || true
      cat "${KERNEL_OUT}/check-config.txt"
    fi
  fi
  if [[ -f "${patch_manifest}" ]]; then
    cp -a "${patch_manifest}" "${KERNEL_OUT}/patches-manifest.tsv"
  fi
  local scratch_kb
  scratch_kb="$(du -sk "${BUILD_WORKDIR}" 2>/dev/null | awk 'NR==1{print $1}' || true)"
  scratch_kb="${scratch_kb:-0}"
  {
    printf 'DEVICE=%s\n' "${DEVICE}"
    printf 'KERNEL_BACKEND=%s\n' "${KERNEL_BACKEND}"
    printf 'BUILD_MODE=%s\n' "${BUILD_MODE}"
    printf 'KERNEL_LOCALVERSION=%s\n' "${KERNEL_LOCALVERSION}"
    local kv
    for kv in "$@"; do
      printf '%s\n' "${kv}"
    done
    printf 'MODULE_COUNT=%s\n' "${mod_cnt}"
    printf 'SCRATCH_MIB=%s\n' "$((scratch_kb / 1024))"
  } > "${KERNEL_OUT}/build-info.txt"
  echo "=== Kernel build complete ==="
  cat "${KERNEL_OUT}/build-info.txt"
}

reset_kleaf_worktrees_before_sync() {
  local src_dir="$1" ack_dir="$2" ack_rel="$3" dir_name="$4"
  rm -f "${ack_dir}/headless_defconfig"
  if [[ ( -d "${src_dir}/.git" || -f "${src_dir}/.git" ) && ( -d "${ack_dir}/.git" || -f "${ack_dir}/.git" ) ]]; then
    local reset_args=()
    if git -C "${ack_dir}" cat-file -e HEAD:BUILD.bazel 2>/dev/null; then
      reset_args+=(--ack-reset-path "BUILD.bazel")
    fi
    python3 "${REPO_ROOT}/kernel/apply_patches.py" \
      --ack-dir "${ack_dir}" \
      --src-dir "${src_dir}" \
      --ack-label "${ack_rel}" \
      --src-label "${dir_name}" \
      --mode baseline \
      ${reset_args[@]+"${reset_args[@]}"}
  fi
  if [[ -z "${KERNEL_SRC_DIR:-}" ]]; then
    local repo_dir
    for repo_dir in "${src_dir}" "${ack_dir}"; do
      if [[ -d "${repo_dir}/.git" || -f "${repo_dir}/.git" ]] && git -C "${repo_dir}" rev-parse --verify HEAD >/dev/null 2>&1; then
        git -C "${repo_dir}" reset --hard HEAD
      fi
    done
  fi
}

clone_or_checkout_git() {
  local repo="$1" branch="$2" commit="$3" dest="$4"
  if [[ -d "${dest}/.git" ]]; then
    local cur_origin
    cur_origin="$(git -C "${dest}" remote get-url origin 2>/dev/null || true)"
    if [[ "${cur_origin}" != "${repo}" ]]; then
      echo "--- Cached repo origin (${cur_origin:-none}) differs from ${repo}; re-cloning ---"
      rm -rf "${dest}"
    fi
  fi

  if [[ ! -d "${dest}/.git" ]]; then
    echo "--- Cloning ${repo} (${branch:-default}) ---"
    local cloned=0
    for attempt in 1 2 3; do
      rm -rf "${dest}"
      local clone_args=(clone --depth 1)
      if [[ -n "${branch}" ]]; then
        clone_args+=(--single-branch -b "${branch}")
      fi
      if git \
        -c http.version=HTTP/1.1 \
        -c http.lowSpeedLimit=1000 \
        -c http.lowSpeedTime=120 \
        "${clone_args[@]}" "${repo}" "${dest}"; then
        cloned=1
        break
      fi
      echo "WARN: git clone attempt ${attempt}/3 failed; retrying in 10s..." >&2
      sleep 10
    done
    if [[ "${cloned}" != "1" ]]; then
      echo "ERROR: failed to clone ${repo} after 3 attempts" >&2
      return 1
    fi
  fi

  if [[ -n "${commit}" ]]; then
    local cur_sha
    cur_sha="$(git -C "${dest}" rev-parse HEAD)"
    if [[ "${cur_sha}" != "${commit}" ]]; then
      echo "--- Fetching pinned commit ${commit} ---"
      git -C "${dest}" -c http.version=HTTP/1.1 fetch --depth 1 origin "${commit}"
      git -C "${dest}" checkout --detach "${commit}"
    fi
  elif [[ -n "${branch}" ]]; then
    local cur_branch cur_sha ls_refs head_sha tag_sha
    cur_branch="$(git -C "${dest}" symbolic-ref --short -q HEAD || true)"
    cur_sha="$(git -C "${dest}" rev-parse HEAD)"
    # Resolve namespace explicitly before fetching so a branch and tag sharing the same name
    # always match `git clone -b` (which prefers refs/heads/<name> over refs/tags/<name>).
    if ! ls_refs="$(git -C "${dest}" -c http.version=HTTP/1.1 ls-remote origin "refs/heads/${branch}" "refs/tags/${branch}" "refs/tags/${branch}^{}")"; then
      echo "ERROR: failed to query remote ${repo} for ref '${branch}'" >&2
      return 1
    fi
    head_sha="$(printf '%s\n' "${ls_refs}" | awk -v ref="refs/heads/${branch}" '$2 == ref {print $1; exit}')"
    if [[ -n "${head_sha}" ]]; then
      if [[ "${cur_branch}" != "${branch}" || "${cur_sha}" != "${head_sha}" ]]; then
        echo "--- Switching cached checkout to branch ${branch} ---"
        git -C "${dest}" -c http.version=HTTP/1.1 fetch --depth 1 origin "refs/heads/${branch}"
        git -C "${dest}" checkout -B "${branch}" FETCH_HEAD
      fi
    else
      tag_sha="$(printf '%s\n' "${ls_refs}" | awk -v ref="refs/tags/${branch}" '$2 == ref "^{}" {peeled=$1} $2 == ref {direct=$1} END {print (peeled ? peeled : direct)}')"
      if [[ -z "${tag_sha}" ]]; then
        echo "ERROR: remote ${repo} has neither branch nor tag '${branch}'" >&2
        return 1
      fi
      if [[ "${cur_sha}" != "${tag_sha}" || -n "${cur_branch}" ]]; then
        echo "--- Switching cached checkout to tag ${branch} ---"
        git -C "${dest}" -c http.version=HTTP/1.1 fetch --depth 1 origin "refs/tags/${branch}"
        git -C "${dest}" checkout --detach FETCH_HEAD
      fi
    fi
  else
    local cur_branch cur_sha ls_head default_ref default_branch head_sha
    cur_branch="$(git -C "${dest}" symbolic-ref --short -q HEAD || true)"
    cur_sha="$(git -C "${dest}" rev-parse HEAD)"
    if ! ls_head="$(git -C "${dest}" -c http.version=HTTP/1.1 ls-remote --symref origin HEAD)"; then
      echo "ERROR: failed to resolve default HEAD from remote ${repo}" >&2
      return 1
    fi
    default_ref="$(printf '%s\n' "${ls_head}" | awk '$1 == "ref:" && $3 == "HEAD" {print $2; exit}')"
    head_sha="$(printf '%s\n' "${ls_head}" | awk '$2 == "HEAD" {print $1; exit}')"
    if [[ -n "${default_ref}" && "${default_ref}" == refs/heads/* ]]; then
      default_branch="${default_ref#refs/heads/}"
      if [[ "${cur_branch}" != "${default_branch}" || ( -n "${head_sha}" && "${cur_sha}" != "${head_sha}" ) ]]; then
        echo "--- Switching cached checkout to default branch ${default_branch} ---"
        git -C "${dest}" -c http.version=HTTP/1.1 fetch --depth 1 origin "refs/heads/${default_branch}"
        git -C "${dest}" checkout -B "${default_branch}" FETCH_HEAD
      fi
    elif [[ -n "${head_sha}" ]]; then
      if [[ "${cur_sha}" != "${head_sha}" || -n "${cur_branch}" ]]; then
        echo "--- Switching cached checkout to detached remote HEAD (${head_sha}) ---"
        git -C "${dest}" -c http.version=HTTP/1.1 fetch --depth 1 origin HEAD
        git -C "${dest}" checkout --detach FETCH_HEAD
      fi
    else
      echo "ERROR: remote ${repo} did not advertise a default HEAD commit" >&2
      return 1
    fi
  fi
}

build_mainline() {
  local src_dir="${KERNEL_SRC_DIR:-${BUILD_WORKDIR}/kernel_mainline_${DEVICE}}"
  local kbuild_out="${BUILD_WORKDIR}/kbuild_${DEVICE}"
  local defconfig="${MAINLINE_DEFCONFIG:-defconfig}"
  local host_arch
  host_arch="$(uname -m)"

  local img_target="Image.gz"
  case "${KERNEL_IMAGE:-Image.gz}" in
    Image)     img_target="Image" ;;
    Image.gz)  img_target="Image.gz" ;;
    Image.lz4) img_target="Image" ;;
    *)
      echo "ERROR: unsupported KERNEL_IMAGE='${KERNEL_IMAGE}' (expected Image, Image.gz, or Image.lz4)" >&2
      exit 1
      ;;
  esac

  local patch_dir="${REPO_ROOT}/devices/${DEVICE}/patches"
  local patch_manifest="${BUILD_WORKDIR}/patches-manifest-${DEVICE}.tsv"
  rm -f "${patch_manifest}"
  shopt -s nullglob
  local device_patches=()
  if [[ -d "${patch_dir}" ]]; then
    device_patches=("${patch_dir}"/*.patch)
  fi
  shopt -u nullglob

  if [[ -z "${KERNEL_SRC_DIR:-}" ]]; then
    local repo="${DEVICE_KERNEL_REPO:-${MAINLINE_KERNEL_REPO:-}}"
    local branch="${DEVICE_KERNEL_BRANCH:-${MAINLINE_KERNEL_BRANCH:-}}"
    local commit="${DEVICE_KERNEL_COMMIT:-${MAINLINE_KERNEL_COMMIT:-}}"
    if [[ -z "${repo}" ]]; then
      echo "ERROR: KERNEL_BACKEND=mainline requires KERNEL_SRC_DIR, DEVICE_KERNEL_REPO, or MAINLINE_KERNEL_REPO" >&2
      exit 1
    fi
    # Reset managed cached clone BEFORE checkout so commit bumps, removed patches,
    # or mode switches never fail with local changes or leftover untracked files
    # (e.g. sound/soc/codecs/fs1815.c created by xun patches).
    if [[ -d "${src_dir}/.git" ]] && git -C "${src_dir}" rev-parse --verify HEAD >/dev/null 2>&1; then
      git -C "${src_dir}" reset --hard HEAD
      git -C "${src_dir}" clean -fd
    fi
    clone_or_checkout_git "${repo}" "${branch}" "${commit}" "${src_dir}"
  elif [[ ! -d "${src_dir}" ]]; then
    echo "ERROR: KERNEL_SRC_DIR does not exist: ${src_dir}" >&2
    exit 1
  fi

  if [[ "${BUILD_MODE}" == "custom" && "${#device_patches[@]}" -gt 0 ]]; then
    echo "--- Applying ${#device_patches[@]} mainline device patch(es) from ${patch_dir} ---"
    if [[ -n "${KERNEL_SRC_DIR:-}" ]] && cat "${device_patches[@]}" | git -C "${src_dir}" apply -R --check 2>/dev/null; then
      echo "  full patch series already applied to ${src_dir}; skipping re-apply"
      for p in "${device_patches[@]}"; do
        printf '%s\t%s\t%s\n' "$(basename "${p}")" "mainline" "already-applied" >> "${patch_manifest}"
      done
    else
      for p in "${device_patches[@]}"; do
        local pname
        pname="$(basename "${p}")"
        if [[ -n "${KERNEL_SRC_DIR:-}" ]] && git -C "${src_dir}" apply -R --check "${p}" 2>/dev/null; then
          echo "  already applied: ${pname}"
          printf '%s\t%s\t%s\n' "${pname}" "mainline" "already-applied" >> "${patch_manifest}"
          continue
        fi
        echo "  applying: ${pname}"
        if ! git -C "${src_dir}" apply --check "${p}" 2>/dev/null; then
          echo "ERROR: patch does not apply cleanly to ${src_dir}: ${p}" >&2
          git -C "${src_dir}" apply --check "${p}" || true
          exit 1
        fi
        git -C "${src_dir}" apply "${p}"
        printf '%s\t%s\t%s\n' "${pname}" "mainline" "applied" >> "${patch_manifest}"
      done
    fi
  fi

  local cross="${CROSS_COMPILE:-}"
  if [[ -z "${cross}" && "${host_arch}" != "aarch64" ]]; then
    if command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
      cross="aarch64-linux-gnu-"
    else
      echo "ERROR: non-arm64 host (${host_arch}) requires aarch64-linux-gnu-gcc or CROSS_COMPILE" >&2
      exit 1
    fi
  fi

  local make_args=(
    -C "${src_dir}"
    "O=${kbuild_out}"
    "ARCH=${DEVICE_ARCH:-arm64}"
    "-j${CI_JOBS}"
  )
  if [[ -n "${cross}" ]]; then
    make_args+=("CROSS_COMPILE=${cross}")
  fi
  if [[ -n "${LLVM:-}" ]]; then
    make_args+=("LLVM=${LLVM}")
  fi
  local enable_ccache=0
  case "${USE_CCACHE:-0}" in
    1)
      if ! command -v ccache >/dev/null 2>&1; then
        echo "ERROR: USE_CCACHE=1 requested but ccache is not installed" >&2
        exit 1
      fi
      enable_ccache=1
      ;;
    auto)
      if command -v ccache >/dev/null 2>&1; then
        enable_ccache=1
      fi
      ;;
    0|"")
      enable_ccache=0
      ;;
    *)
      echo "ERROR: invalid USE_CCACHE='${USE_CCACHE}' (expected auto, 1, or 0)" >&2
      exit 1
      ;;
  esac
  if [[ "${enable_ccache}" == "1" ]]; then
    local cc_bin="${cross}gcc"
    if [[ -n "${LLVM:-}" ]]; then
      if [[ "${LLVM}" == -* ]]; then
        cc_bin="clang${LLVM}"
      elif [[ "${LLVM}" == */ ]]; then
        cc_bin="${LLVM}clang"
      else
        cc_bin="clang"
      fi
    fi
    if [[ "${cc_bin}" == ccache\ * ]]; then
      echo "  ccache       : already enabled via ${cc_bin}"
    else
      make_args+=("CC=ccache ${cc_bin}")
      echo "  ccache       : enabled (CC=ccache ${cc_bin})"
    fi
  fi

  mkdir -p "${kbuild_out}"
  echo "--- Configuring mainline kernel (${defconfig}, mode=${BUILD_MODE}) ---"
  make "${make_args[@]}" "${defconfig}"

  local trim_cfg="${MAINLINE_TRIM_CONFIG:-1}"
  if [[ ! "${trim_cfg}" =~ ^[01]$ ]]; then
    echo "ERROR: invalid MAINLINE_TRIM_CONFIG='${trim_cfg}' (expected 0 or 1)" >&2
    exit 1
  fi

  if [[ "${BUILD_MODE}" == "custom" ]]; then
    local frags=()
    if [[ "${trim_cfg}" == "1" ]]; then
      if [[ ! -f "${REPO_ROOT}/kernel/mainline-trim.fragment" ]]; then
        echo "ERROR: MAINLINE_TRIM_CONFIG=1 requires ${REPO_ROOT}/kernel/mainline-trim.fragment" >&2
        exit 1
      fi
      frags+=("${REPO_ROOT}/kernel/mainline-trim.fragment")
    fi
    frags+=("${REPO_ROOT}/kernel/headless.fragment")
    if [[ -f "${REPO_ROOT}/devices/${DEVICE}/kernel.fragment" ]]; then
      frags+=("${REPO_ROOT}/devices/${DEVICE}/kernel.fragment")
    fi
    for frag in "${frags[@]}"; do
      echo "--- Merging fragment: ${frag} ---"
      python3 "${REPO_ROOT}/kernel/merge_fragment.py" \
        "${kbuild_out}/.config" \
        "${frag}" \
        --output "${kbuild_out}/.config"
    done
    if [[ -n "${KERNEL_LOCALVERSION}" ]]; then
      local lv_frag
      lv_frag="$(mktemp "${kbuild_out}/.localversion.XXXXXX")"
      printf 'CONFIG_LOCALVERSION="%s"\n' "${KERNEL_LOCALVERSION}" > "${lv_frag}"
      python3 "${REPO_ROOT}/kernel/merge_fragment.py" \
        "${kbuild_out}/.config" \
        "${lv_frag}" \
        --output "${kbuild_out}/.config"
      rm -f "${lv_frag}"
    fi
    make "${make_args[@]}" olddefconfig
  fi

  local dtb_targets=()
  mapfile -t dtb_targets < <(resolve_mainline_dtb_targets)
  echo "--- Building mainline ${img_target}, ${dtb_targets[*]}, and modules ---"
  local dtc_extra="${MAINLINE_DTC_FLAGS:-}"
  if [[ -z "${dtc_extra}" && "${HAS_DTBO:-0}" == "1" ]]; then
    dtc_extra="-@ -a 8"
  fi
  if [[ -n "${dtc_extra}" ]]; then
    # Pass via environment so kbuild's `DTC_FLAGS += -Wno-...` lines are preserved.
    DTC_FLAGS="${dtc_extra}" make "${make_args[@]}" "${img_target}" "${dtb_targets[@]}" modules
  else
    make "${make_args[@]}" "${img_target}" "${dtb_targets[@]}" modules
  fi

  local kver
  kver="$(make -s "${make_args[@]}" kernelrelease)"
  echo "  kernelrelease : ${kver}"
  validate_kernel_release "${kver}"

  echo "--- Staging mainline kernel artifacts -> ${KERNEL_OUT} ---"
  rm -rf "${KERNEL_OUT:?}"/*
  printf '%s\n' "${kver}" > "${KERNEL_OUT}/kernel.release"
  cp "${kbuild_out}/.config" "${KERNEL_OUT}/kernel.config"
  if [[ -f "${kbuild_out}/System.map" ]]; then
    cp "${kbuild_out}/System.map" "${KERNEL_OUT}/System.map"
  fi

  local boot_img_dir="${kbuild_out}/arch/${DEVICE_ARCH:-arm64}/boot"
  if [[ "${KERNEL_IMAGE:-Image.gz}" == "Image.lz4" ]]; then
    lz4 -l -12 --favor-decSpeed -c "${boot_img_dir}/Image" > "${KERNEL_OUT}/Image.lz4"
  else
    cp "${boot_img_dir}/${img_target}" "${KERNEL_OUT}/${KERNEL_IMAGE:-${img_target}}"
  fi

  # Copy requested DTBs, and the EXTRA_DTB_FILES of other board variants, cleanly (preserving basename in KERNEL_OUT and relative path in KERNEL_OUT/dtbs/)
  mkdir -p "${KERNEL_OUT}/dtbs"
  for dtb in ${DTB_FILES:-} ${EXTRA_DTB_FILES:-}; do
    local dtb_src="${boot_img_dir}/dts/${dtb}"
    if [[ ! -f "${dtb_src}" ]]; then
      dtb_src="$(find "${boot_img_dir}/dts" -name "$(basename "${dtb}")" -print -quit 2>/dev/null || true)"
    fi
    if [[ -z "${dtb_src}" || ! -f "${dtb_src}" ]]; then
      echo "ERROR: built DTB not found: ${dtb}" >&2
      exit 1
    fi
    mkdir -p "${KERNEL_OUT}/dtbs/$(dirname "${dtb}")"
    cp "${dtb_src}" "${KERNEL_OUT}/dtbs/${dtb}"
    cp "${dtb_src}" "${KERNEL_OUT}/$(basename "${dtb}")"
  done

  # Stage optional DTBO image when profile requires HAS_DTBO=1.
  if [[ "${HAS_DTBO:-0}" == "1" ]]; then
    if [[ -z "${DTBO_FILE:-}" ]]; then
      echo "ERROR: HAS_DTBO=1 requires non-empty DTBO_FILE" >&2
      exit 1
    fi
    rm -f "${KERNEL_OUT}/${DTBO_FILE}"
    local dtbo_inputs=()
    DTBO_UNPACK_DIR=""
    local staged_prebuilt_dtbo=""
    if [[ -n "${PREBUILT_DTBO:-}" ]]; then
      if [[ ! -f "${PREBUILT_DTBO}" ]]; then
        echo "ERROR: PREBUILT_DTBO does not exist: ${PREBUILT_DTBO}" >&2
        exit 1
      fi
      DTBO_UNPACK_DIR="$(mktemp -d "${KERNEL_OUT}/dtbs/.prebuilt-dtbo-XXXXXX")"
      trap '[[ -n "${DTBO_UNPACK_DIR:-}" ]] && rm -rf -- "${DTBO_UNPACK_DIR}"' EXIT
      staged_prebuilt_dtbo="${DTBO_UNPACK_DIR}/staged-dtbo.img"
      cp "${PREBUILT_DTBO}" "${staged_prebuilt_dtbo}"
      local unpack_list=""
      unpack_list="$(python3 - "${staged_prebuilt_dtbo}" "${DTBO_UNPACK_DIR}" <<'PY'
import pathlib, struct, sys

src = pathlib.Path(sys.argv[1]).read_bytes()
out_dir = pathlib.Path(sys.argv[2])
if len(src) < 32:
    raise SystemExit(f"ERROR: PREBUILT_DTBO too small ({len(src)} bytes)")
magic, total_sz, hdr_sz, entry_sz, entry_cnt, entries_off, page_sz, ver = struct.unpack(">8I", src[:32])
if (
    magic != 0xD7B7AB1E
    or hdr_sz < 32
    or total_sz < hdr_sz
    or total_sz > len(src)
    or entry_cnt <= 0
    or entry_sz < 32
    or entries_off < hdr_sz
    or entries_off + entry_cnt * entry_sz > total_sz
):
    raise SystemExit(
        f"ERROR: invalid PREBUILT_DTBO header (magic=0x{magic:08x}, total={total_sz}, hdr={hdr_sz}, entries={entry_cnt})"
    )
min_payload_off = entries_off + entry_cnt * entry_sz
for idx in range(entry_cnt):
    e_off = entries_off + idx * entry_sz
    sz, off = struct.unpack(">2I", src[e_off : e_off + 8])
    if sz <= 0 or off < min_payload_off or off + sz > total_sz:
        raise SystemExit(f"ERROR: PREBUILT_DTBO entry {idx} out of bounds ({off}+{sz} > {total_sz})")
    p = out_dir / f"entry-{idx}.dtbo"
    p.write_bytes(src[off : off + sz])
    print(p)
PY
      )"
      mapfile -t dtbo_inputs <<< "${unpack_list}"
    elif [[ -n "${DTBO_FILES:-}" || -n "${DTBO_DTS_FILES:-}" ]]; then
      for ovl in ${DTBO_FILES:-}; do
        local ovl_src="${boot_img_dir}/dts/${ovl}"
        if [[ ! -f "${ovl_src}" ]]; then
          ovl_src="$(find "${boot_img_dir}/dts" -name "$(basename "${ovl}")" -print -quit 2>/dev/null || true)"
        fi
        if [[ -z "${ovl_src}" || ! -f "${ovl_src}" ]]; then
          echo "ERROR: built DTBO overlay not found: ${ovl}" >&2
          exit 1
        fi
        dtbo_inputs+=("${ovl_src}")
      done
      local dtc_bin="${kbuild_out}/scripts/dtc/dtc"
      if [[ ! -x "${dtc_bin}" ]]; then
        dtc_bin="$(command -v dtc 2>/dev/null || true)"
      fi
      for dts_rel in ${DTBO_DTS_FILES:-}; do
        if [[ -z "${dtc_bin}" ]]; then
          echo "ERROR: DTBO_DTS_FILES requires dtc (neither ${kbuild_out}/scripts/dtc/dtc nor host dtc found)" >&2
          exit 1
        fi
        local dts_src="${dts_rel}"
        if [[ ! -f "${dts_src}" && -f "${REPO_ROOT}/${dts_rel}" ]]; then
          dts_src="${REPO_ROOT}/${dts_rel}"
        fi
        if [[ ! -f "${dts_src}" ]]; then
          echo "ERROR: DTBO overlay source not found: ${dts_rel}" >&2
          exit 1
        fi
        local ovl_out="${KERNEL_OUT}/dtbs/$(basename "${dts_src%.dts}.dtbo")"
        "${dtc_bin}" -@ -a 8 -I dts -O dtb -o "${ovl_out}" "${dts_src}"
        dtbo_inputs+=("${ovl_out}")
      done
    else
      echo "ERROR: KERNEL_BACKEND=mainline with HAS_DTBO=1 requires PREBUILT_DTBO, DTBO_FILES, or DTBO_DTS_FILES (or set HAS_DTBO=0)" >&2
      exit 1
    fi

    if [[ "${BUILD_MODE}" != "baseline" && -n "${REQUIRED_DTB_SYMBOLS:-}" ]]; then
      if ! command -v fdtget >/dev/null 2>&1; then
        echo "ERROR: REQUIRED_DTB_SYMBOLS check requires fdtget (device-tree-compiler)" >&2
        exit 1
      fi
      local sym_checked_dtbs=0
      for dtb in ${DTB_FILES:-} ${EXTRA_DTB_FILES:-}; do
        local base_dtb="${KERNEL_OUT}/$(basename "${dtb}")"
        if [[ -f "${base_dtb}" ]]; then
          sym_checked_dtbs=$((sym_checked_dtbs + 1))
          for sym in ${REQUIRED_DTB_SYMBOLS}; do
            if ! fdtget -t s "${base_dtb}" /__symbols__ "${sym}" >/dev/null 2>&1; then
              echo "ERROR: required /__symbols__/${sym} missing in ${base_dtb}" >&2
              exit 1
            fi
          done
        fi
      done
      if [[ "${sym_checked_dtbs}" -eq 0 ]]; then
        echo "ERROR: REQUIRED_DTB_SYMBOLS configured but no base DTB was found to verify" >&2
        exit 1
      fi
    fi

    if ! command -v fdtoverlay >/dev/null 2>&1; then
      echo "ERROR: fdtoverlay (device-tree-compiler) is required to verify DTBO overlays" >&2
      exit 1
    fi
    if [[ "${#dtbo_inputs[@]}" -eq 0 || -z "${dtbo_inputs[0]}" ]]; then
      echo "ERROR: no DTBO overlay entries found to verify for ${DTBO_FILE}" >&2
      exit 1
    fi
    local ovl_checked_dtbs=0
    for dtb in ${DTB_FILES:-} ${EXTRA_DTB_FILES:-}; do
      local base_dtb="${KERNEL_OUT}/$(basename "${dtb}")"
      if [[ -f "${base_dtb}" ]]; then
        ovl_checked_dtbs=$((ovl_checked_dtbs + 1))
        local merged_check="${KERNEL_OUT}/dtbs/.fdtoverlay-check.dtb"
        for ovl_in in "${dtbo_inputs[@]}"; do
          if ! fdtoverlay -i "${base_dtb}" -o "${merged_check}" "${ovl_in}"; then
            rm -f "${merged_check}"
            echo "ERROR: fdtoverlay failed applying ${ovl_in} onto ${base_dtb}" >&2
            exit 1
          fi
        done
        rm -f "${merged_check}"
      fi
    done
    if [[ "${ovl_checked_dtbs}" -eq 0 ]]; then
      echo "ERROR: HAS_DTBO=1 but no base DTB was found for fdtoverlay verification" >&2
      exit 1
    fi

    if [[ -n "${PREBUILT_DTBO:-}" ]]; then
      cp "${staged_prebuilt_dtbo}" "${KERNEL_OUT}/${DTBO_FILE}"
      rm -rf -- "${DTBO_UNPACK_DIR}"
      DTBO_UNPACK_DIR=""
    else
      if command -v mkdtimg >/dev/null 2>&1; then
        mkdtimg create "${KERNEL_OUT}/${DTBO_FILE}" "${dtbo_inputs[@]}"
      elif command -v mkdtboimg.py >/dev/null 2>&1; then
        mkdtboimg.py create "${KERNEL_OUT}/${DTBO_FILE}" "${dtbo_inputs[@]}"
      else
        python3 - "${KERNEL_OUT}/${DTBO_FILE}" "${dtbo_inputs[@]}" <<'PY'
import pathlib, struct, sys

out_path = pathlib.Path(sys.argv[1])
blobs = [pathlib.Path(p).read_bytes() for p in sys.argv[2:]]
header_size = 32
entry_size = 32
page_size = 4096
version = 0
entries_offset = header_size
data_offset = header_size + entry_size * len(blobs)
total_size = data_offset + sum(len(b) for b in blobs)

out = bytearray()
out += struct.pack(">8I", 0xD7B7AB1E, total_size, header_size, entry_size, len(blobs), entries_offset, page_size, version)
cur_off = data_offset
for blob in blobs:
    # Match mkdtimg create default id/rev/custom = 0.
    out += struct.pack(">8I", len(blob), cur_off, 0, 0, 0, 0, 0, 0)
    cur_off += len(blob)
for blob in blobs:
    out += blob
rem = len(out) % page_size
if rem:
    out += b"\x00" * (page_size - rem)
out_path.write_bytes(bytes(out))
PY
      fi
    fi
  fi

  make "${make_args[@]}" "INSTALL_MOD_PATH=${KERNEL_OUT}" INSTALL_MOD_STRIP=1 modules_install
  rm -f "${KERNEL_OUT}/lib/modules/${kver}/build" "${KERNEL_OUT}/lib/modules/${kver}/source"

  local mod_cnt
  mod_cnt="$(find "${KERNEL_OUT}/lib/modules/${kver}" -name '*.ko*' 2>/dev/null | wc -l | tr -d '[:space:]')"

  local src_sha="local"
  if [[ -d "${src_dir}/.git" ]]; then
    src_sha="$(git -C "${src_dir}" rev-parse HEAD)"
  fi
  finalize_kernel_build "${patch_manifest}" "${mod_cnt}" \
    "MAINLINE_DEFCONFIG=${defconfig}" \
    "MAINLINE_TRIM_CONFIG=${trim_cfg}" \
    "KERNEL_RELEASE=${kver}" \
    "KERNEL_SHA=${src_sha}"
}

build_kleaf_grapheneos() {
  local repo="$1" branch="$2" commit="$3" dir_name="$4" sync_mode="$5" default_ack_rel="$6"
  if [[ -z "${KERNEL_SRC_DIR:-}" && -z "${repo}" ]]; then
    echo "ERROR: ${KERNEL_BACKEND} requires KERNEL_SRC_DIR or repository configured in kernel/VERSIONS.env (e.g. GRAPHENEOS_KERNEL_6_18_REPO)" >&2
    exit 1
  fi
  echo "  kleaf target : ${KLEAF_TARGET}"
  echo "  lto          : ${LTO_MODE}"
  echo "  sync mode    : ${sync_mode}"

  local src_dir="${KERNEL_SRC_DIR:-${BUILD_WORKDIR}/${dir_name}}"
  local ack_rel="${KLEAF_ACK_DIR:-${default_ack_rel}}"
  local ack_dir="${src_dir}/${ack_rel}"
  local bazel_home="${BUILD_WORKDIR}/home"
  mkdir -p "${bazel_home}"

  # Reset previously patched worktrees and BUILD.bazel BEFORE checkout/sync so warm
  # Kleaf rebuilds across upstream commit bumps never choke on uncommitted local edits.
  if [[ -z "${KERNEL_SRC_DIR:-}" ]]; then
    if [[ -d "${src_dir}/.git" ]]; then
      local cur_origin
      cur_origin="$(git -C "${src_dir}" remote get-url origin 2>/dev/null || true)"
      if [[ "${cur_origin}" == "${repo}" ]]; then
        reset_kleaf_worktrees_before_sync "${src_dir}" "${ack_dir}" "${ack_rel}" "${dir_name}"
      fi
    fi
    clone_or_checkout_git "${repo}" "${branch}" "${commit}" "${src_dir}"
  elif [[ ! -d "${src_dir}" ]]; then
    echo "ERROR: KERNEL_SRC_DIR does not exist: ${src_dir}" >&2
    exit 1
  elif [[ "${SKIP_SYNC:-0}" != "1" ]]; then
    reset_kleaf_worktrees_before_sync "${src_dir}" "${ack_dir}" "${ack_rel}" "${dir_name}"
  fi
  cd "${src_dir}"

  if [[ "${sync_mode}" == "sync-script" ]]; then
    # GrapheneOS 6.18 (10th-gen Pixel / muzel / rango) syncs common + vendor trees via sync.sh (repo),
    # and Kleaf's workspace_status_stamp.py also relies on `repo` in PATH even when SKIP_SYNC=1.
    if ! command -v repo >/dev/null 2>&1 && [[ -x "${HOME}/.local/bin/repo" ]]; then
      export PATH="${HOME}/.local/bin:${PATH}"
    fi
    if [[ "${SKIP_SYNC:-0}" != "1" ]]; then
      if [[ ! -f "${src_dir}/sync.sh" ]]; then
        echo "ERROR: expected ${src_dir}/sync.sh for ${KERNEL_BACKEND} checkout" >&2
        exit 1
      fi
      echo "--- Running ${src_dir}/sync.sh ---"
      local sync_manifest="${src_dir}/aosp_manifest.xml"
      local staged_manifest="${BUILD_WORKDIR}/aosp_manifest.${DEVICE}.synced.xml"
      local sync_ok=0
      for attempt in 1 2 3; do
        local resolved_manifest="${sync_manifest}"
        if [[ -f "${sync_manifest}" ]]; then
          if ! resolved_manifest="$(python3 "${REPO_ROOT}/kernel/resolve_manifest_refs.py" --input "${sync_manifest}" --output "${staged_manifest}")"; then
            echo "WARN: resolve_manifest_refs.py failed on attempt ${attempt}/3; retrying..." >&2
            sleep 10
            continue
          fi
        fi
        if [[ "${resolved_manifest}" != "$(realpath "${sync_manifest}" 2>/dev/null || printf '%s' "${sync_manifest}")" ]]; then
          if repo init --standalone-manifest -u "file://${resolved_manifest}" --groups=dependencies --partial-clone && \
              repo sync --current-branch --no-tags "-j${CI_JOBS}"; then
            sync_ok=1
            break
          fi
        elif bash "${src_dir}/sync.sh" "-j${CI_JOBS}"; then
          sync_ok=1
          break
        fi
        echo "WARN: sync.sh attempt ${attempt}/3 failed; retrying in 10s..." >&2
        sleep 10
      done
      if [[ "${sync_ok}" != "1" ]]; then
        echo "ERROR: failed to run sync.sh after 3 attempts" >&2
        exit 1
      fi
    fi
  elif [[ "${sync_mode}" == "submodule-ack" ]]; then
    if [[ -f "${src_dir}/.gitmodules" ]] && grep -q "common/ack" "${src_dir}/.gitmodules"; then
      echo "--- Syncing submodule common/ack (shallow) ---"
      local sub_ok=0
      for attempt in 1 2 3; do
        if git -c http.version=HTTP/1.1 submodule update --init --depth 1 --jobs "${CI_JOBS}" common/ack; then
          sub_ok=1
          break
        fi
        echo "WARN: submodule update attempt ${attempt}/3 failed; retrying in 10s..." >&2
        sleep 10
      done
      if [[ "${sub_ok}" != "1" ]]; then
        echo "ERROR: failed to sync submodule common/ack after 3 attempts" >&2
        exit 1
      fi
    fi
  else
    echo "ERROR: unknown sync_mode='${sync_mode}'" >&2
    exit 1
  fi

  if [[ ! -d "${ack_dir}" || ! -f "${ack_dir}/BUILD.bazel" ]]; then
    echo "ERROR: expected common kernel tree missing after sync: ${ack_dir}" >&2
    exit 1
  fi
  echo "  kernel repo SHA      : $(git rev-parse HEAD 2>/dev/null || echo local)"
  if [[ -d "${ack_dir}/.git" || -f "${ack_dir}/.git" ]]; then
    echo "  ${ack_rel} SHA       : $(git -C "${ack_dir}" rev-parse HEAD)"
  fi

  # Collect patches scoped to this backend:
  #   - grapheneos-6.1 uses top-level kernel/patches/*.patch (plus optional kernel/patches/grapheneos-6.1/*.patch)
  #   - newer backends (e.g. grapheneos-6.18) use kernel/patches/<backend>/*.patch only so 6.1-specific patches
  #     never fail git-apply against newer ACK trees.
  local patch_files=()
  shopt -s nullglob
  if [[ "${KERNEL_BACKEND}" == "grapheneos-6.1" ]]; then
    for pf in "${REPO_ROOT}/kernel/patches"/*.patch; do
      patch_files+=("${pf}")
    done
  fi
  if [[ -d "${REPO_ROOT}/kernel/patches/${KERNEL_BACKEND}" ]]; then
    for pf in "${REPO_ROOT}/kernel/patches/${KERNEL_BACKEND}"/*.patch; do
      patch_files+=("${pf}")
    done
  fi
  shopt -u nullglob

  # Reset managed paths in both ACK and the kernel super-repo so baseline/custom
  # switches stay clean, then route and apply each patch to its owning Git repo.
  local patch_manifest="${BUILD_WORKDIR}/patches-manifest-${DEVICE}.tsv"
  rm -f "${ack_dir}/headless_defconfig"
  python3 "${REPO_ROOT}/kernel/apply_patches.py" \
    --ack-dir "${ack_dir}" \
    --src-dir "${src_dir}" \
    --ack-label "${ack_rel}" \
    --src-label "${dir_name}" \
    --mode "${BUILD_MODE}" \
    --patches-root "${REPO_ROOT}/kernel/patches" \
    --ack-reset-path "BUILD.bazel" \
    --manifest "${patch_manifest}" \
    -- ${patch_files[@]+"${patch_files[@]}"}

  local bazel_args=(
    "--lto=${LTO_MODE}"
    "--jobs=${CI_JOBS}"
  )
  if [[ "${KLEAF_LOCAL}" == "1" ]]; then
    bazel_args+=("--config=local" "--spawn_strategy=processwrapper-sandbox,local")
  fi
  if [[ -n "${KLEAF_DISK_CACHE:-}" ]]; then
    mkdir -p "${KLEAF_DISK_CACHE}"
    bazel_args+=("--disk_cache=${KLEAF_DISK_CACHE}")
  fi
  if [[ -n "${KLEAF_LOCAL_RAM_MB:-}" ]]; then
    if [[ ! "${KLEAF_LOCAL_RAM_MB}" =~ ^[1-9][0-9]*$ ]]; then
      echo "ERROR: invalid KLEAF_LOCAL_RAM_MB='${KLEAF_LOCAL_RAM_MB}' (expected positive integer MiB)" >&2
      exit 1
    fi
    bazel_args+=("--local_ram_resources=${KLEAF_LOCAL_RAM_MB}")
  fi

  if [[ "${BUILD_MODE}" == "custom" ]]; then
    echo "--- Registering kernel/headless.fragment as Kleaf --defconfig_fragment ---"
    cp "${REPO_ROOT}/kernel/headless.fragment" "${ack_dir}/headless_defconfig"
    if [[ -f "${REPO_ROOT}/devices/${DEVICE}/kernel.fragment" ]]; then
      cat "${REPO_ROOT}/devices/${DEVICE}/kernel.fragment" >> "${ack_dir}/headless_defconfig"
    fi
    if [[ -n "${KERNEL_LOCALVERSION}" ]]; then
      printf '\nCONFIG_LOCALVERSION="%s"\n' "${KERNEL_LOCALVERSION}" >> "${ack_dir}/headless_defconfig"
    fi
    printf '\nexports_files(["headless_defconfig"], visibility = ["//visibility:public"])\n' >> "${ack_dir}/BUILD.bazel"

    bazel_args+=(
      "--defconfig_fragment=//${ack_rel}:headless_defconfig"
      "--notrim"
      "--nokmi_symbol_list_strict_mode"
      "--nokmi_symbol_list_violations_check"
    )
  else
    echo "--- Building unmodified GrapheneOS baseline ---"
  fi

  local kleaf_pkg="${KLEAF_PACKAGE:-//private/devices/google/${KLEAF_TARGET}}"
  local kleaf_pkg_rel="${kleaf_pkg#//}"
  local kleaf_dist="${KLEAF_DIST_TARGET:-${kleaf_pkg}:${KLEAF_TARGET}/dist}"
  local stamp_args=(--config=stamp)
  if [[ "${KERNEL_BACKEND}" == "grapheneos-6.18" ]]; then
    stamp_args+=(--extra_git_project=private)
  fi
  echo "--- Running Kleaf bazel dist for ${KLEAF_TARGET}: ${bazel_args[*]} ---"
  HOME="${bazel_home}" KLEAF_REPO_MANIFEST="${KLEAF_REPO_MANIFEST:-aosp_manifest.xml}" \
    "${src_dir}/tools/bazel" run \
    "${stamp_args[@]}" \
    --config="${KLEAF_TARGET}" \
    "${kleaf_dist}" \
    "${bazel_args[@]}"

  local dist_dir="${KLEAF_DIST_DIR:-${src_dir}/out/${KLEAF_TARGET}/dist}"
  if [[ ! -d "${dist_dir}" ]]; then
    echo "ERROR: expected Kleaf dist directory missing: ${dist_dir}" >&2
    exit 1
  fi

  echo "--- Staging kernel dist artifacts -> ${KERNEL_OUT} ---"
  rm -rf "${KERNEL_OUT:?}"/*
  cp -a "${dist_dir}/." "${KERNEL_OUT}/"

  echo "--- Signing kernel modules with GKI (${ack_rel}) key ---"
  local sign_key=""
  local cand="${src_dir}/bazel-bin/${ack_rel}/kernel_aarch64/certs/signing_key.pem"
  if [[ -f "${cand}" && -f "$(dirname "${cand}")/signing_key.x509" ]]; then
    sign_key="${cand}"
  fi
  if [[ -z "${sign_key}" ]]; then
    while IFS= read -r cand; do
      [[ -z "${cand}" ]] && continue
      if [[ -f "${cand}" && -f "$(dirname "${cand}")/signing_key.x509" ]]; then
        sign_key="${cand}"
        break
      fi
    done < <(find "${src_dir}/out/cache" "${src_dir}/out/bazel" -path "*/${ack_rel}/*" -name 'signing_key.pem' -print -quit 2>/dev/null || true)
  fi
  if [[ -z "${sign_key}" ]]; then
    echo "ERROR: could not locate ${ack_rel} signing_key.pem + signing_key.x509" >&2
    find "${src_dir}/out" -name 'signing_key.*' 2>/dev/null >&2 || true
    exit 1
  fi
  local sign_x509
  sign_x509="$(dirname "${sign_key}")/signing_key.x509"
  echo "  GKI signing key  : ${sign_key}"
  echo "  GKI signing x509 : ${sign_x509} (sha256: $(sha256sum "${sign_x509}" | awk '{print $1}'))"

  SIGN_BIN="$(mktemp)"
  trap 'rm -f -- "${SIGN_BIN:-}"' EXIT
  gcc "${ack_dir}/scripts/sign-file.c" -lssl -lcrypto -o "${SIGN_BIN}"

  local signed_now=0 already_signed=0 total_ko=0
  while IFS= read -r ko; do
    total_ko=$((total_ko + 1))
    if tail -c 28 "${ko}" | grep -qa "Module signature appended"; then
      already_signed=$((already_signed + 1))
    else
      "${SIGN_BIN}" sha256 "${sign_key}" "${sign_x509}" "${ko}"
      signed_now=$((signed_now + 1))
    fi
  done < <(find "${KERNEL_OUT}" -type f -name '*.ko' | sort)
  echo "  Signed ${signed_now} modules (${already_signed} already signed by Kleaf, total ${total_ko})"

  echo "--- Verifying module signatures ---"
  local unsigned_count=0
  while IFS= read -r ko; do
    if ! tail -c 28 "${ko}" | grep -qa "Module signature appended"; then
      echo "ERROR: module is NOT signed: ${ko}" >&2
      unsigned_count=$((unsigned_count + 1))
    fi
  done < <(find "${KERNEL_OUT}" -type f -name '*.ko' | sort)

  if [[ "${total_ko}" -eq 0 ]]; then
    echo "ERROR: zero .ko modules found in ${KERNEL_OUT}" >&2
    exit 1
  fi
  if [[ "${unsigned_count}" -gt 0 ]]; then
    echo "ERROR: ${unsigned_count}/${total_ko} modules are unsigned (sign-file failed)" >&2
    exit 1
  fi
  echo "  Verified ${total_ko}/${total_ko} signed .ko modules"

  local target_kimg="${KERNEL_IMAGE:-Image}"
  echo "--- Verifying module vermagic consistency with ${target_kimg} ---"
  verify_kernel_vermagic "${KERNEL_OUT}" "${KERNEL_OUT}/${target_kimg}"
  echo "  Verified vermagic across ${target_kimg} + ${VERIFIED_KO_COUNT} modules: ${VERIFIED_VERMAGIC}"
  validate_kernel_release "${VERIFIED_VERMAGIC%% *}"

  if [[ -d "${src_dir}/tools/mkbootimg" ]]; then
    cp -a "${src_dir}/tools/mkbootimg" "${KERNEL_OUT}/mkbootimg"
    python3 "${KERNEL_OUT}/mkbootimg/mkbootimg.py" --help >/dev/null
    python3 "${KERNEL_OUT}/mkbootimg/unpack_bootimg.py" --help >/dev/null
  elif [[ "${KERNEL_BACKEND}" == "grapheneos-6.1" ]]; then
    echo "ERROR: expected tools/mkbootimg directory in ${src_dir}" >&2
    exit 1
  else
    echo "NOTE: ${src_dir}/tools/mkbootimg not present in ${KERNEL_BACKEND} checkout; initramfs/build.sh will use MKBOOTIMG/host mkbootimg"
  fi

  for bfile in modules.builtin modules.builtin.modinfo; do
    local found_b
    found_b="$(find "${src_dir}/bazel-bin/${ack_rel}" "${src_dir}/bazel-bin/${kleaf_pkg_rel}" -name "${bfile}" -print -quit 2>/dev/null || true)"
    if [[ -n "${found_b}" ]]; then
      cp -a "${found_b}" "${KERNEL_OUT}/${bfile}"
    fi
  done

  local gki_cfg="" dev_cfg=""
  for cand in \
    "${src_dir}/bazel-bin/${ack_rel}/kernel_aarch64/.config" \
    "${src_dir}/bazel-bin/${ack_rel}/kernel_aarch64_config/.config" \
    "${src_dir}/out/cache/last_build/${ack_rel}/.config" \
    "${src_dir}/out/cache/last_config/${ack_rel}/.config"; do
    if [[ -f "${cand}" ]]; then
      gki_cfg="${cand}"
      break
    fi
  done
  if [[ -z "${gki_cfg}" ]]; then
    gki_cfg="$(find "${src_dir}/out/cache" -maxdepth 3 -path "*/${ack_rel}/.config" -print -quit 2>/dev/null || true)"
  fi
  for cand in \
    "${KERNEL_OUT}/.config" \
    "${src_dir}/bazel-bin/${kleaf_pkg_rel}/${KLEAF_TARGET}/kernel/.config"; do
    if [[ -f "${cand}" ]]; then
      dev_cfg="${cand}"
      break
    fi
  done

  [[ -n "${gki_cfg}" ]] && cp "${gki_cfg}" "${KERNEL_OUT}/gki.config"
  [[ -n "${dev_cfg}" ]] && cp "${dev_cfg}" "${KERNEL_OUT}/device.config"

  local resolved_cfg="${gki_cfg:-${dev_cfg}}"
  if [[ -n "${resolved_cfg}" ]]; then
    cp "${resolved_cfg}" "${KERNEL_OUT}/kernel.config"
    echo "--- Saved resolved kernel config: ${KERNEL_OUT}/kernel.config (from ${resolved_cfg}) ---"
  else
    echo "WARN: resolved .config not found in dist or bazel-bin" >&2
  fi

  local common_sha=""
  if [[ -d "${ack_dir}/.git" || -f "${ack_dir}/.git" ]]; then
    common_sha="$(git -C "${ack_dir}" rev-parse HEAD)"
  fi
  finalize_kernel_build "${patch_manifest}" "${total_ko}" \
    "KLEAF_TARGET=${KLEAF_TARGET}" \
    "LTO_MODE=${LTO_MODE}" \
    "KERNEL_PIXEL_SHA=$(git rev-parse HEAD)" \
    "KERNEL_COMMON_SHA=${common_sha}"
}

case "${KERNEL_BACKEND}" in
  grapheneos-6.1)
    build_kleaf_grapheneos \
      "${GRAPHENEOS_KERNEL_6_1_REPO}" \
      "${GRAPHENEOS_KERNEL_6_1_BRANCH}" \
      "${GRAPHENEOS_KERNEL_6_1_COMMIT:-}" \
      "kernel_pixel_6.1" \
      "submodule-ack" \
      "common/ack"
    ;;
  grapheneos-6.18)
    build_kleaf_grapheneos \
      "${GRAPHENEOS_KERNEL_6_18_REPO:-}" \
      "${GRAPHENEOS_KERNEL_6_18_BRANCH:-}" \
      "${GRAPHENEOS_KERNEL_6_18_COMMIT:-}" \
      "kernel_pixel_6.18" \
      "sync-script" \
      "common"
    ;;
  mainline)
    build_mainline
    ;;
  *)
    echo "ERROR: unsupported KERNEL_BACKEND='${KERNEL_BACKEND}' (expected grapheneos-6.1, grapheneos-6.18, or mainline)" >&2
    exit 1
    ;;
esac
