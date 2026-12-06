#!/usr/bin/env bash
# Build kernel, modules, DTBs, and DTBO for a target device profile.
#
# Supported KERNEL_BACKEND values (set in devices/<device>/device.env):
#   - grapheneos-6.1  : Kleaf Bazel build against GrapheneOS 6.1 Pixel kernel (Pixels 6-9 + 10a)
#   - grapheneos-6.18 : Kleaf Bazel build against GrapheneOS 6.18 Pixel kernel (Pixel 10 / laguna)
#   - motorola-6.1    : LLVM/Clang arm64 kbuild against Motorola Linux 6.1 GKI + kernel-devicetree
#   - mainline        : Standard arm64 kbuild (`make ARCH=arm64`) for mainline/postmarketOS phones
#
# Usage:
#   kernel/build.sh <device>
#
# Environment variables:
#   BUILD_MODE        custom (default, applies kernel/headless.fragment) | baseline (unmodified)
#   BUILD_WORKDIR     Scratch dir for kernel source + Bazel/kbuild cache (default: /tmp/headless-build)
#   KERNEL_SRC_DIR    Optional existing local kernel source tree (used by mainline / motorola-6.1)
#   KERNEL_DT_SRC_DIR Optional existing local vendor devicetree checkout (used by motorola-6.1)
#   OUT_DIR           Output directory for dist artifacts (default: <repo>/out/<device>)
#   CI_JOBS          Parallel jobs (default: nproc, capped at 8)
#   LTO_MODE         thin (default on 6.1) | none (default on 6.18) | full (Kleaf backends)
#   KLEAF_LOCAL      1 (default in CI: --config=local --spawn_strategy=local) | 0
#   CROSS_COMPILE    Optional arm64 cross-compiler prefix for mainline (auto-detected on non-arm64)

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

BUILD_MODE="${BUILD_MODE:-custom}"
BUILD_WORKDIR="${BUILD_WORKDIR:-/tmp/headless-build}"
OUT_DIR="${OUT_DIR:-${REPO_ROOT}/out/${DEVICE}}"
DEFAULT_JOBS="$(nproc)"
if [[ "${DEFAULT_JOBS}" -gt 8 ]]; then DEFAULT_JOBS=8; fi
CI_JOBS="${CI_JOBS:-${DEFAULT_JOBS}}"
if [[ -z "${LTO_MODE:-}" ]]; then
  # GrapheneOS disables LTO on 6.18 Pixel builds (Rust/BTF incompatibility); keep thin on 6.1.
  if [[ "${KERNEL_BACKEND}" == "grapheneos-6.18" ]]; then
    LTO_MODE="none"
  else
    LTO_MODE="thin"
  fi
fi
KLEAF_LOCAL="${KLEAF_LOCAL:-1}"

KERNEL_OUT="${OUT_DIR}/kernel"
mkdir -p "${BUILD_WORKDIR}" "${KERNEL_OUT}"

echo "=== headless-phone kernel build ==="
echo "  device       : ${DEVICE} (${DEVICE_NAME})"
echo "  backend      : ${KERNEL_BACKEND}"
echo "  mode         : ${BUILD_MODE}"
echo "  jobs         : ${CI_JOBS}"
echo "  workdir      : ${BUILD_WORKDIR}"
echo "  out          : ${KERNEL_OUT}"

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
  local src_label="kernel_${KERNEL_BACKEND}_${DEVICE}"
  local src_dir="${KERNEL_SRC_DIR:-${BUILD_WORKDIR}/${src_label}}"
  local dt_label="dt_${KERNEL_BACKEND}_${DEVICE}"
  local dt_dir=""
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

  if [[ -z "${KERNEL_SRC_DIR:-}" ]]; then
    local repo="${DEVICE_KERNEL_REPO:-${MAINLINE_KERNEL_REPO:-}}"
    local branch="${DEVICE_KERNEL_BRANCH:-${MAINLINE_KERNEL_BRANCH:-}}"
    local commit="${DEVICE_KERNEL_COMMIT:-${MAINLINE_KERNEL_COMMIT:-}}"
    if [[ -z "${repo}" ]]; then
      echo "ERROR: KERNEL_BACKEND=${KERNEL_BACKEND} requires KERNEL_SRC_DIR, DEVICE_KERNEL_REPO, or MAINLINE_KERNEL_REPO" >&2
      exit 1
    fi
    clone_or_checkout_git "${repo}" "${branch}" "${commit}" "${src_dir}"
  elif [[ ! -d "${src_dir}" ]]; then
    echo "ERROR: KERNEL_SRC_DIR does not exist: ${src_dir}" >&2
    exit 1
  fi

  if [[ -n "${KERNEL_DT_SRC_DIR:-}" || -n "${DEVICE_DT_REPO:-}" ]]; then
    dt_dir="${KERNEL_DT_SRC_DIR:-${BUILD_WORKDIR}/${dt_label}}"
    if [[ -z "${KERNEL_DT_SRC_DIR:-}" ]]; then
      clone_or_checkout_git "${DEVICE_DT_REPO}" "${DEVICE_DT_BRANCH:-}" "${DEVICE_DT_COMMIT:-}" "${dt_dir}"
    elif [[ ! -d "${dt_dir}" ]]; then
      echo "ERROR: KERNEL_DT_SRC_DIR does not exist: ${dt_dir}" >&2
      exit 1
    fi
    local dt_subdir="${DEVICE_DT_SUBDIR:-arch/${DEVICE_ARCH:-arm64}/boot/dts/vendor}"
    local dt_mount="${src_dir}/${dt_subdir}"
    if [[ -e "${dt_mount}" && ! -L "${dt_mount}" ]]; then
      echo "ERROR: refusing to replace existing non-symlink directory ${dt_mount} with vendor devicetree" >&2
      exit 1
    fi
    mkdir -p "$(dirname "${dt_mount}")"
    local rel_dt
    rel_dt="$(python3 -c 'import os, sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "${dt_dir}" "$(dirname "${dt_mount}")")"
    ln -sfn "${rel_dt}" "${dt_mount}"
    echo "  vendor DT    : ${dt_mount} -> ${rel_dt}"
  fi

  local patch_files=()
  local patch_manifest="${BUILD_WORKDIR}/patches-manifest-${DEVICE}.tsv"
  rm -f "${patch_manifest}"
  shopt -s nullglob
  if [[ -d "${REPO_ROOT}/kernel/patches/${KERNEL_BACKEND}" ]]; then
    for pf in "${REPO_ROOT}/kernel/patches/${KERNEL_BACKEND}"/*.patch; do
      patch_files+=("${pf}")
    done
  fi
  shopt -u nullglob

  local src_is_git=0 dt_is_git=1
  if [[ -d "${src_dir}/.git" || -f "${src_dir}/.git" ]]; then
    src_is_git=1
  fi
  if [[ -n "${dt_dir}" && ! -d "${dt_dir}/.git" && ! -f "${dt_dir}/.git" ]]; then
    dt_is_git=0
  fi
  if [[ "${src_is_git}" == "1" && "${dt_is_git}" == "1" ]]; then
    local patch_src_dir="${dt_dir:-${src_dir}}"
    local patch_src_label="${dt_dir:+${dt_label}}"
    patch_src_label="${patch_src_label:-${src_label}}"
    python3 "${REPO_ROOT}/kernel/apply_patches.py" \
      --ack-dir "${src_dir}" \
      --src-dir "${patch_src_dir}" \
      --ack-label "${src_label}" \
      --src-label "${patch_src_label}" \
      --mode "${BUILD_MODE}" \
      --patches-root "${REPO_ROOT}/kernel/patches" \
      --manifest "${patch_manifest}" \
      -- ${patch_files[@]+"${patch_files[@]}"}
  elif [[ "${#patch_files[@]}" -gt 0 && "${BUILD_MODE}" == "custom" ]]; then
    echo "ERROR: ${KERNEL_BACKEND} has ${#patch_files[@]} patch(es) under kernel/patches/${KERNEL_BACKEND}/, which requires Git checkouts for KERNEL_SRC_DIR${dt_dir:+ and KERNEL_DT_SRC_DIR}" >&2
    exit 1
  fi

  local use_llvm="${KERNEL_USE_LLVM:-0}"
  if [[ -n "${LLVM:-}" && "${LLVM}" != "0" ]]; then
    use_llvm="1"
  fi

  local cross="${CROSS_COMPILE:-}"
  if [[ "${use_llvm}" == "1" ]]; then
    if ! command -v clang >/dev/null 2>&1 || ! command -v ld.lld >/dev/null 2>&1; then
      echo "ERROR: KERNEL_BACKEND=${KERNEL_BACKEND} with LLVM requires clang and ld.lld (install clang lld llvm)" >&2
      exit 1
    fi
  elif [[ -z "${cross}" && "${host_arch}" != "aarch64" ]]; then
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
  if [[ "${use_llvm}" == "1" ]]; then
    make_args+=("LLVM=${LLVM:-1}" "LLVM_IAS=1")
  fi

  mkdir -p "${kbuild_out}"
  echo "--- Configuring ${KERNEL_BACKEND} kernel (${defconfig}, mode=${BUILD_MODE}) ---"
  make "${make_args[@]}" "${defconfig}"

  if [[ -n "${KERNEL_BASE_FRAGMENTS:-}" ]]; then
    local cfg_root="${src_dir}/arch/${DEVICE_ARCH:-arm64}/configs"
    for bfrag in ${KERNEL_BASE_FRAGMENTS}; do
      local bfrag_path="${cfg_root}/${bfrag}"
      if [[ ! -f "${bfrag_path}" ]]; then
        echo "ERROR: KERNEL_BASE_FRAGMENTS entry not found: ${bfrag_path}" >&2
        exit 1
      fi
      echo "--- Merging base vendor config: ${bfrag} ---"
      python3 "${REPO_ROOT}/kernel/merge_fragment.py" \
        "${kbuild_out}/.config" \
        "${bfrag_path}" \
        --output "${kbuild_out}/.config"
    done
    make "${make_args[@]}" olddefconfig
  fi

  if [[ "${BUILD_MODE}" == "custom" ]]; then
    local frags=("${REPO_ROOT}/kernel/headless.fragment")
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
    make "${make_args[@]}" olddefconfig
  elif [[ "${BUILD_MODE}" != "baseline" ]]; then
    echo "ERROR: invalid BUILD_MODE='${BUILD_MODE}' (expected custom or baseline)" >&2
    exit 1
  fi

  if [[ "${KERNEL_BACKEND}" == "motorola-6.1" ]] && grep -q '^CONFIG_WERROR=y$' "${kbuild_out}/.config"; then
    # Older Qualcomm/Android 6.1 vendor drivers (e.g. kernel/sched/walt/walt.c) were compiled
    # with AOSP Clang 17 and emit -Wformat warnings that fail -Werror under distro Clang 18+.
    echo "--- Disabling CONFIG_WERROR for ${KERNEL_BACKEND} (distro Clang compatibility) ---"
    bash "${src_dir}/scripts/config" --file "${kbuild_out}/.config" --disable WERROR
    make "${make_args[@]}" olddefconfig
  fi

  local dtc_env_flags="${DTC_FLAGS:-}"
  if [[ "${HAS_DTBO:-0}" == "1" || "${KERNEL_BACKEND}" == "motorola-6.1" ]]; then
    # Pass -@ via environment (not a Make CLI override) so Kbuild's `DTC_FLAGS += ...`
    # preserves default/per-target flags while emitting /__symbols__ for DTBO overlays.
    case " ${dtc_env_flags} " in
      *" -@ "*) ;;
      *) dtc_env_flags="${dtc_env_flags:+${dtc_env_flags} }-@" ;;
    esac
  fi

  echo "--- Building ${KERNEL_BACKEND} ${img_target}, dtbs, and modules ---"
  if [[ -n "${dtc_env_flags}" ]]; then
    DTC_FLAGS="${dtc_env_flags}" make "${make_args[@]}" "${img_target}" dtbs modules
  else
    make "${make_args[@]}" "${img_target}" dtbs modules
  fi

  local kver
  kver="$(make -s "${make_args[@]}" kernelrelease)"
  echo "  kernelrelease : ${kver}"

  echo "--- Staging ${KERNEL_BACKEND} kernel artifacts -> ${KERNEL_OUT} ---"
  rm -rf "${KERNEL_OUT:?}"/*
  printf '%s\n' "${kver}" > "${KERNEL_OUT}/kernel.release"
  cp "${kbuild_out}/.config" "${KERNEL_OUT}/kernel.config"
  if [[ -f "${kbuild_out}/System.map" ]]; then
    cp "${kbuild_out}/System.map" "${KERNEL_OUT}/System.map"
  fi
  if [[ -f "${patch_manifest}" ]]; then
    cp -a "${patch_manifest}" "${KERNEL_OUT}/patches-manifest.tsv"
  fi

  local boot_img_dir="${kbuild_out}/arch/${DEVICE_ARCH:-arm64}/boot"
  if [[ "${KERNEL_IMAGE:-Image.gz}" == "Image.lz4" ]]; then
    lz4 -l -12 --favor-decSpeed -c "${boot_img_dir}/Image" > "${KERNEL_OUT}/Image.lz4"
  else
    cp "${boot_img_dir}/${img_target}" "${KERNEL_OUT}/${KERNEL_IMAGE:-${img_target}}"
  fi

  # Copy requested DTBs cleanly (preserving basename in KERNEL_OUT and relative path in KERNEL_OUT/dtbs/)
  mkdir -p "${KERNEL_OUT}/dtbs"
  for dtb in ${DTB_FILES:-}; do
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
    if [[ -n "${PREBUILT_DTBO:-}" ]]; then
      if [[ ! -f "${PREBUILT_DTBO}" ]]; then
        echo "ERROR: PREBUILT_DTBO does not exist: ${PREBUILT_DTBO}" >&2
        exit 1
      fi
      cp "${PREBUILT_DTBO}" "${KERNEL_OUT}/${DTBO_FILE}"
    elif [[ -n "${DTBO_FILES:-}" ]]; then
      local dtbo_inputs=()
      for ovl in ${DTBO_FILES}; do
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
      local dtbo_page_size="${DTBO_PAGESIZE:-4096}"
      if command -v mkdtimg >/dev/null 2>&1; then
        mkdtimg create "${KERNEL_OUT}/${DTBO_FILE}" "--page_size=${dtbo_page_size}" "${dtbo_inputs[@]}"
      elif command -v mkdtboimg.py >/dev/null 2>&1; then
        mkdtboimg.py create "${KERNEL_OUT}/${DTBO_FILE}" "--page_size=${dtbo_page_size}" "${dtbo_inputs[@]}"
      elif [[ -f "${REPO_ROOT}/tools/mkdtboimg.py" ]]; then
        python3 "${REPO_ROOT}/tools/mkdtboimg.py" create "${KERNEL_OUT}/${DTBO_FILE}" "--page_size=${dtbo_page_size}" "${dtbo_inputs[@]}"
      else
        echo "ERROR: HAS_DTBO=1 with DTBO_FILES requires mkdtimg, mkdtboimg.py, or tools/mkdtboimg.py" >&2
        exit 1
      fi
    else
      echo "ERROR: KERNEL_BACKEND=${KERNEL_BACKEND} with HAS_DTBO=1 requires PREBUILT_DTBO or DTBO_FILES (or set HAS_DTBO=0)" >&2
      exit 1
    fi
  fi

  make "${make_args[@]}" "INSTALL_MOD_PATH=${KERNEL_OUT}" INSTALL_MOD_STRIP=1 modules_install
  rm -f "${KERNEL_OUT}/lib/modules/${kver}/build" "${KERNEL_OUT}/lib/modules/${kver}/source"

  local mod_cnt
  mod_cnt="$(find "${KERNEL_OUT}/lib/modules/${kver}" -type f \( -name '*.ko' -o -name '*.ko.*' \) 2>/dev/null | wc -l | tr -d '[:space:]')"

  if [[ "${mod_cnt}" -gt 0 ]] && grep -q '^CONFIG_MODULE_SIG_ALL=y$' "${KERNEL_OUT}/kernel.config"; then
    echo "--- Checking module signature trailers (CONFIG_MODULE_SIG_ALL=y) ---"
    local unsigned_count=0 compressed_count=0 checked_count=0
    while IFS= read -r ko; do
      if [[ "${ko}" != *.ko ]]; then
        echo "ERROR: cannot inspect signature trailer on compressed module: ${ko}" >&2
        compressed_count=$((compressed_count + 1))
        continue
      fi
      checked_count=$((checked_count + 1))
      if ! tail -c 28 "${ko}" | grep -qa "Module signature appended"; then
        echo "ERROR: module is missing signature trailer: ${ko}" >&2
        unsigned_count=$((unsigned_count + 1))
      fi
    done < <(find "${KERNEL_OUT}/lib/modules/${kver}" -type f \( -name '*.ko' -o -name '*.ko.*' \) | sort)
    if [[ "${compressed_count}" -gt 0 || "${unsigned_count}" -gt 0 ]]; then
      echo "ERROR: module signature check failed (unsigned=${unsigned_count}, compressed=${compressed_count}, total=${mod_cnt})" >&2
      exit 1
    fi
    echo "  Verified ${checked_count}/${mod_cnt} .ko modules carry appended signature trailer"
  fi

  local check_cfg="${CHECK_CONFIG_SH:-/opt/headless-phone/check-config.sh}"
  if [[ -x "${check_cfg}" ]]; then
    echo "--- Running Docker check-config.sh ---"
    "${check_cfg}" "${KERNEL_OUT}/kernel.config" > "${KERNEL_OUT}/check-config.txt" 2>&1 || true
    cat "${KERNEL_OUT}/check-config.txt"
  fi

  local effective_lto="none"
  if grep -q '^CONFIG_LTO_CLANG_FULL=y$' "${KERNEL_OUT}/kernel.config"; then
    effective_lto="full"
  elif grep -q '^CONFIG_LTO_CLANG_THIN=y$' "${KERNEL_OUT}/kernel.config"; then
    effective_lto="thin"
  fi

  local src_sha="local"
  if [[ -d "${src_dir}/.git" || -f "${src_dir}/.git" ]]; then
    src_sha="$(git -C "${src_dir}" rev-parse HEAD)"
  fi
  local dt_sha=""
  if [[ -n "${dt_dir}" ]]; then
    dt_sha="local"
    if [[ -d "${dt_dir}/.git" || -f "${dt_dir}/.git" ]]; then
      dt_sha="$(git -C "${dt_dir}" rev-parse HEAD)"
    fi
  fi
  local scratch_kb
  scratch_kb="$(du -sk "${BUILD_WORKDIR}" 2>/dev/null | awk '{print $1}' || echo 0)"
  cat > "${KERNEL_OUT}/build-info.txt" <<EOF
DEVICE=${DEVICE}
KERNEL_BACKEND=${KERNEL_BACKEND}
MAINLINE_DEFCONFIG=${defconfig}
BUILD_MODE=${BUILD_MODE}
LTO_MODE=${effective_lto}
KERNEL_RELEASE=${kver}
KERNEL_SHA=${src_sha}
${dt_sha:+KERNEL_DT_SHA=${dt_sha}}
MODULE_COUNT=${mod_cnt}
SCRATCH_MIB=$((scratch_kb / 1024))
EOF
  sed -i '/^$/d' "${KERNEL_OUT}/build-info.txt"
  echo "=== Kernel build complete ==="
  cat "${KERNEL_OUT}/build-info.txt"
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
  local bazel_home="${BUILD_WORKDIR}/home"
  mkdir -p "${bazel_home}"

  if [[ -z "${KERNEL_SRC_DIR:-}" ]]; then
    clone_or_checkout_git "${repo}" "${branch}" "${commit}" "${src_dir}"
  elif [[ ! -d "${src_dir}" ]]; then
    echo "ERROR: KERNEL_SRC_DIR does not exist: ${src_dir}" >&2
    exit 1
  fi
  cd "${src_dir}"

  if [[ "${sync_mode}" == "sync-script" ]]; then
    # GrapheneOS 6.18 (10th-gen Pixel / muzel / rango) syncs common + vendor trees via sync.sh
    if [[ "${SKIP_SYNC:-0}" != "1" ]]; then
      if [[ ! -f "${src_dir}/sync.sh" ]]; then
        echo "ERROR: expected ${src_dir}/sync.sh for ${KERNEL_BACKEND} checkout" >&2
        exit 1
      fi
      echo "--- Running ${src_dir}/sync.sh ---"
      (cd "${src_dir}" && bash "${src_dir}/sync.sh")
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

  local ack_rel="${KLEAF_ACK_DIR:-${default_ack_rel}}"
  local ack_dir="${src_dir}/${ack_rel}"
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
    --ack-reset-path "arch/arm64/configs/gki_defconfig" \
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

  if [[ "${BUILD_MODE}" == "custom" ]]; then
    echo "--- Registering kernel/headless.fragment as Kleaf --defconfig_fragment ---"
    cp "${REPO_ROOT}/kernel/headless.fragment" "${ack_dir}/headless_defconfig"
    if [[ -f "${REPO_ROOT}/devices/${DEVICE}/kernel.fragment" ]]; then
      cat "${REPO_ROOT}/devices/${DEVICE}/kernel.fragment" >> "${ack_dir}/headless_defconfig"
    fi
    printf '\nexports_files(["headless_defconfig"], visibility = ["//visibility:public"])\n' >> "${ack_dir}/BUILD.bazel"

    bazel_args+=(
      "--defconfig_fragment=//${ack_rel}:headless_defconfig"
      "--notrim"
      "--nokmi_symbol_list_strict_mode"
      "--nokmi_symbol_list_violations_check"
    )
  elif [[ "${BUILD_MODE}" == "baseline" ]]; then
    echo "--- Building unmodified GrapheneOS baseline ---"
  else
    echo "ERROR: invalid BUILD_MODE='${BUILD_MODE}' (expected custom or baseline)" >&2
    exit 1
  fi

  local kleaf_pkg="${KLEAF_PACKAGE:-//private/devices/google/${KLEAF_TARGET}}"
  local kleaf_dist="${KLEAF_DIST_TARGET:-${kleaf_pkg}:${KLEAF_TARGET}/dist}"
  echo "--- Running Kleaf bazel dist for ${KLEAF_TARGET}: ${bazel_args[*]} ---"
  HOME="${bazel_home}" KLEAF_REPO_MANIFEST="${KLEAF_REPO_MANIFEST:-aosp_manifest.xml}" \
    "${src_dir}/tools/bazel" run \
    --config=stamp \
    --config="${KLEAF_TARGET}" \
    "${kleaf_dist}" \
    "${bazel_args[@]}"

  local dist_dir="${src_dir}/out/${KLEAF_TARGET}/dist"
  if [[ ! -d "${dist_dir}" ]]; then
    echo "ERROR: expected Kleaf dist directory missing: ${dist_dir}" >&2
    exit 1
  fi

  echo "--- Staging kernel dist artifacts -> ${KERNEL_OUT} ---"
  rm -rf "${KERNEL_OUT:?}"/*
  cp -a "${dist_dir}/." "${KERNEL_OUT}/"

  echo "--- Signing kernel modules with GKI (${ack_rel}) key ---"
  local sign_key=""
  while IFS= read -r cand; do
    [[ -z "${cand}" ]] && continue
    if [[ -f "${cand}" && -f "$(dirname "${cand}")/signing_key.x509" ]]; then
      sign_key="${cand}"
      break
    fi
  done < <(
    printf '%s\n' "${src_dir}/bazel-bin/${ack_rel}/kernel_aarch64/certs/signing_key.pem"
    find "${src_dir}/out/cache" "${src_dir}/out/bazel" -path "*/${ack_rel}/*" -name 'signing_key.pem' 2>/dev/null | sort || true
  )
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
  done < <(find "${KERNEL_OUT}" -maxdepth 1 -name '*.ko' | sort)
  echo "  Signed ${signed_now} modules (${already_signed} already signed by Kleaf, total ${total_ko})"

  echo "--- Verifying module signatures ---"
  local unsigned_count=0
  while IFS= read -r ko; do
    if ! tail -c 28 "${ko}" | grep -qa "Module signature appended"; then
      echo "ERROR: module is NOT signed: ${ko}" >&2
      unsigned_count=$((unsigned_count + 1))
    fi
  done < <(find "${KERNEL_OUT}" -maxdepth 1 -name '*.ko' | sort)

  if [[ "${total_ko}" -eq 0 ]]; then
    echo "ERROR: zero .ko modules found in ${KERNEL_OUT}" >&2
    exit 1
  fi
  if [[ "${unsigned_count}" -gt 0 ]]; then
    echo "ERROR: ${unsigned_count}/${total_ko} modules are unsigned (sign-file failed)" >&2
    exit 1
  fi
  echo "  Verified ${total_ko}/${total_ko} signed .ko modules"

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
    found_b="$(find "${src_dir}/bazel-bin/${ack_rel}" "${src_dir}/bazel-bin/private/devices/google/${KLEAF_TARGET}" -name "${bfile}" -print -quit 2>/dev/null || true)"
    if [[ -n "${found_b}" ]]; then
      cp -a "${found_b}" "${KERNEL_OUT}/${bfile}"
    fi
  done

  local gki_cfg="" dev_cfg=""
  while IFS= read -r cand; do
    [[ -z "${cand}" ]] && continue
    if [[ -f "${cand}" ]]; then
      gki_cfg="${cand}"
      break
    fi
  done < <(
    printf '%s\n' \
      "${src_dir}/bazel-bin/${ack_rel}/kernel_aarch64/.config" \
      "${src_dir}/bazel-bin/${ack_rel}/kernel_aarch64_config/.config"
    find "${src_dir}/out/cache" "${src_dir}/out/bazel" -path "*/${ack_rel}/.config" 2>/dev/null | sort || true
  )
  for cand in \
    "${KERNEL_OUT}/.config" \
    "${src_dir}/bazel-bin/private/devices/google/${KLEAF_TARGET}/${KLEAF_TARGET}/kernel/.config"; do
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

    local check_cfg="${CHECK_CONFIG_SH:-/opt/headless-phone/check-config.sh}"
    if [[ -x "${check_cfg}" ]]; then
      echo "--- Running Docker check-config.sh ---"
      "${check_cfg}" "${KERNEL_OUT}/kernel.config" > "${KERNEL_OUT}/check-config.txt" 2>&1 || true
      cat "${KERNEL_OUT}/check-config.txt"
    fi
  else
    echo "WARN: resolved .config not found in dist or bazel-bin" >&2
  fi

  local scratch_kb
  scratch_kb="$(du -sk "${BUILD_WORKDIR}" 2>/dev/null | awk '{print $1}' || echo 0)"
  local common_sha=""
  if [[ -d "${ack_dir}/.git" || -f "${ack_dir}/.git" ]]; then
    common_sha="$(git -C "${ack_dir}" rev-parse HEAD)"
  fi
  if [[ -f "${patch_manifest}" ]]; then
    cp -a "${patch_manifest}" "${KERNEL_OUT}/patches-manifest.tsv"
  fi
  cat > "${KERNEL_OUT}/build-info.txt" <<EOF
DEVICE=${DEVICE}
KERNEL_BACKEND=${KERNEL_BACKEND}
KLEAF_TARGET=${KLEAF_TARGET}
BUILD_MODE=${BUILD_MODE}
LTO_MODE=${LTO_MODE}
KERNEL_PIXEL_SHA=$(git rev-parse HEAD)
KERNEL_COMMON_SHA=${common_sha}
MODULE_COUNT=${total_ko}
SCRATCH_MIB=$((scratch_kb / 1024))
EOF

  echo "=== Kernel build complete ==="
  cat "${KERNEL_OUT}/build-info.txt"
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
  mainline|motorola-6.1)
    build_mainline
    ;;
  *)
    echo "ERROR: unsupported KERNEL_BACKEND='${KERNEL_BACKEND}' (expected grapheneos-6.1, grapheneos-6.18, motorola-6.1, or mainline)" >&2
    exit 1
    ;;
esac
