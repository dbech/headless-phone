#!/usr/bin/env bash
# Unified production Cloudflare R2 GPG signing, staged verification, and atomic publisher
# shared by apt-repo.yml (master/weekly renewal) and ci.yml (v* release tags).
set -euo pipefail

# shellcheck source=/dev/null
source packages/VERSIONS.env
# shellcheck source=/dev/null
source packages/btop/VERSIONS.env

PUBLISH_MODE="${PUBLISH_MODE:-both}"
IS_BOOTSTRAP_APT="${IS_BOOTSTRAP_APT:-false}"
IS_BOOTSTRAP_PACMAN="${IS_BOOTSTRAP_PACMAN:-false}"
IS_RENEW_ONLY="${IS_RENEW_ONLY:-false}"
REUSE_LIVE_APT_BTOP="${REUSE_LIVE_APT_BTOP:-false}"
PUBLISH_ROOT_INDEX="${PUBLISH_ROOT_INDEX:-false}"

if [[ -z "${APT_GPG_PRIVATE_KEY:-}" ]]; then
  echo "ERROR: APT_GPG_PRIVATE_KEY secret is not configured" >&2
  exit 1
fi
if [[ -z "${R2_ACCOUNT_ID:-}" || -z "${R2_ACCESS_KEY_ID:-}" || -z "${R2_SECRET_ACCESS_KEY:-}" ]]; then
  echo "ERROR: R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, and R2_SECRET_ACCESS_KEY secrets are required for Cloudflare R2 publishing" >&2
  exit 1
fi
if [[ "${IS_RENEW_ONLY}" == "true" && ( "${IS_BOOTSTRAP_APT}" == "true" || "${IS_BOOTSTRAP_PACMAN}" == "true" ) ]]; then
  echo "ERROR: renew_signatures_only cannot be combined with bootstrap or bootstrap_pacman" >&2
  exit 1
fi

LIVE_APT_URL="${APT_REPO_URL_VAR:-${APT_REPO_URL_DEFAULT}}"
LIVE_APT_URL="${LIVE_APT_URL%/}"
LIVE_PACMAN_URL="${PACMAN_REPO_URL_VAR:-${PACMAN_REPO_URL_DEFAULT}}"
LIVE_PACMAN_URL="${LIVE_PACMAN_URL%/}"
BUCKET="${R2_BUCKET_VAR:-${R2_BUCKET_DEFAULT}}"

PUB_KEY="${PWD}/rootfs/overlay/etc/headless-phone/apt/headless-phone.asc"
PACMAN_PUB_KEY="${PWD}/rootfs/arch/overlay/etc/headless-phone/pacman/headless-phone.asc"
cmp -s "${PUB_KEY}" "${PACMAN_PUB_KEY}" || {
  echo "ERROR: committed APT and Pacman public keys diverge!" >&2
  exit 1
}

GPG_WORK_DIR="$(mktemp -d /tmp/pkg-prod-gpg-XXXXXX)"
LIVE_APT_SNAP="$(mktemp -d /tmp/apt-live-snap-XXXXXX)"
LIVE_PACMAN_SNAP="$(mktemp -d /tmp/pacman-live-snap-XXXXXX)"
DEB_INPUT_STAGE="$(mktemp -d /tmp/apt-input-stage-XXXXXX)"
PAC_INPUT_STAGE="$(mktemp -d /tmp/pacman-input-stage-XXXXXX)"
trap 'rm -rf "${GPG_WORK_DIR}" "${LIVE_APT_SNAP}" "${LIVE_PACMAN_SNAP}" "${DEB_INPUT_STAGE}" "${PAC_INPUT_STAGE}"' EXIT
chmod 0700 "${GPG_WORK_DIR}"
export GNUPGHOME="${GPG_WORK_DIR}"

gpg --batch --no-tty --import <<<"${APT_GPG_PRIVATE_KEY}" >/dev/null 2>&1
unset APT_GPG_PRIVATE_KEY
FPR="$(gpg --list-secret-keys --with-colons | awk -F: '$1 == "fpr" {print $10; exit}')"
test -n "${FPR}"

rm -rf "${PWD}/site" "${PWD}/site-root"
mkdir -p "${PWD}/site/apt" "${PWD}/site/pacman" "${PWD}/site-root"

# --- 1. Build & sign APT repository ---
if [[ "${PUBLISH_MODE}" == "apt" || "${PUBLISH_MODE}" == "both" ]]; then
  APT_EXTRA_ARGS=()
  if [[ "${IS_RENEW_ONLY}" != "true" ]]; then
    [[ -n "${DEB_STAGE_DIR:-}" && -d "${DEB_STAGE_DIR}" ]] || { echo "ERROR: missing DEB_STAGE_DIR" >&2; exit 1; }
    cp -a "${DEB_STAGE_DIR}/"*.deb "${DEB_INPUT_STAGE}/"
  fi
  DEB_INPUT_DIR="${DEB_INPUT_STAGE}"
  BTOP_DEB_RECIPE_SHA256="$(python3 packages/btop/recipe_digest.py debian)"

  if [[ "${IS_BOOTSTRAP_APT}" == "true" ]]; then
    PROBE_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "${LIVE_APT_URL}/dists/trixie/InRelease" || echo "000")"
    if [[ "${PROBE_CODE}" != "404" ]]; then
      echo "ERROR: bootstrap=true refused because ${LIVE_APT_URL}/dists/trixie/InRelease returned HTTP ${PROBE_CODE} (expected 404)." >&2
      exit 1
    fi
    echo "Verified initial R2 APT bootstrap state (HTTP 404 on live InRelease)."
    APT_EXTRA_ARGS+=(--recipe-digest "btop=${BTOP_DEB_RECIPE_SHA256}")
  else
    if ! python3 apt/build_repo.py \
      --fetch-live-url "${LIVE_APT_URL}" \
      --public-key "${PUB_KEY}" \
      --output-dir "${LIVE_APT_SNAP}" \
      --suite trixie \
      --component main \
      --arch arm64 \
      --retain-by-hash-generations 2 \
      --recover-from-by-hash; then
      echo "ERROR: failed to fetch & authenticate live APT repository at ${LIVE_APT_URL}." >&2
      echo "If this is the very first APT deployment to Cloudflare R2, trigger workflow_dispatch with bootstrap=true." >&2
      exit 1
    fi
    APT_EXTRA_ARGS+=(
      --carry-forward-dir "${LIVE_APT_SNAP}"
      --existing-packages "${LIVE_APT_SNAP}/dists/trixie/main/binary-arm64/Packages"
      --retain-by-hash-generations 2
      --max-kernel-versions "${APT_MAX_KERNEL_VERSIONS}"
    )
    if [[ "${IS_RENEW_ONLY}" == "true" ]]; then
      echo "Signature-renewal mode (APT): re-signing verified published .deb bytes and carrying forward signed recipe metadata without rebuilding."
      DEB_INPUT_DIR="${LIVE_APT_SNAP}/debs"
    elif [[ "${REUSE_LIVE_APT_BTOP}" == "true" ]]; then
      APT_EXTRA_ARGS+=(--recipe-digest "btop=${BTOP_DEB_RECIPE_SHA256}")
      LIVE_BTOP_DEB="${LIVE_APT_SNAP}/debs/btop_${BTOP_DEB_VERSION}_arm64.deb"
      if [[ -f "${LIVE_BTOP_DEB}" ]]; then
        LIVE_APT_MANIFEST="${LIVE_APT_SNAP}/dists/trixie/main/binary-arm64/recipe-manifest.json"
        if [[ -f "${LIVE_APT_MANIFEST}" ]] && python3 packages/btop/recipe_digest.py match-apt-manifest \
          --manifest "${LIVE_APT_MANIFEST}" \
          --version "${BTOP_DEB_VERSION}" \
          --recipe-sha256 "${BTOP_DEB_RECIPE_SHA256}" \
          --deb-path "${LIVE_BTOP_DEB}" >/dev/null; then
          echo "Reusing verified live APT btop_${BTOP_DEB_VERSION}_arm64.deb (recipe digest ${BTOP_DEB_RECIPE_SHA256} unchanged)."
          cp -f "${LIVE_BTOP_DEB}" "${DEB_INPUT_STAGE}/"
        fi
      fi
    fi
  fi

  python3 apt/build_repo.py \
    --deb-dir "${DEB_INPUT_DIR}" \
    --output-dir "${PWD}/site/apt" \
    --suite trixie \
    --component main \
    --origin headless-phone \
    --label headless-phone \
    --repo-url "${LIVE_APT_URL}" \
    --public-key "${PUB_KEY}" \
    --gpg-key-id "${FPR}" \
    --gpg-homedir "${GPG_WORK_DIR}" \
    --valid-days 180 \
    "${APT_EXTRA_ARGS[@]}"
fi

# --- 2. Build & sign Pacman repository ---
if [[ "${PUBLISH_MODE}" == "pacman" || "${PUBLISH_MODE}" == "both" ]]; then
  PACMAN_EXTRA_ARGS=(--max-kernel-versions "${PACMAN_MAX_KERNEL_VERSIONS}")
  if [[ "${IS_RENEW_ONLY}" != "true" ]]; then
    [[ -n "${PKG_STAGE_DIR:-}" && -d "${PKG_STAGE_DIR}" ]] || { echo "ERROR: missing PKG_STAGE_DIR" >&2; exit 1; }
    cp -a "${PKG_STAGE_DIR}/"*.pkg.tar.* "${PAC_INPUT_STAGE}/"
  fi
  PKG_INPUT_DIR="${PAC_INPUT_STAGE}"

  if [[ "${IS_BOOTSTRAP_PACMAN}" == "true" ]]; then
    PAC_DB_PROBE="$(curl -sS -o /dev/null -w '%{http_code}' "${LIVE_PACMAN_URL}/aarch64/headless-phone.db" || echo "000")"
    PAC_INREL_PROBE="$(curl -sS -o /dev/null -w '%{http_code}' "${LIVE_PACMAN_URL}/aarch64/InRelease" || echo "000")"
    if [[ "${PAC_DB_PROBE}" != "404" || "${PAC_INREL_PROBE}" != "404" ]]; then
      echo "ERROR: bootstrap_pacman=true refused because live repo is not empty (headless-phone.db HTTP ${PAC_DB_PROBE}, InRelease HTTP ${PAC_INREL_PROBE}; expected 404/404)." >&2
      if [[ "${PAC_INREL_PROBE}" == "200" ]]; then
        echo "A signed InRelease commit marker already exists; re-run without bootstrap_pacman=true so --recover-from-inrelease resumes automatically." >&2
      fi
      exit 1
    fi
    echo "Verified initial R2 Pacman bootstrap state (HTTP 404 on live headless-phone.db and InRelease)."
    if [[ -n "${BTOP_ARCH_RECIPE_FILE:-}" ]]; then
      PACMAN_EXTRA_ARGS+=(--recipe-digest-file "${BTOP_ARCH_RECIPE_FILE}")
    fi
  else
    if ! python3 pacman/build_repo.py \
      --fetch-live-url "${LIVE_PACMAN_URL}" \
      --public-key "${PUB_KEY}" \
      --output-dir "${LIVE_PACMAN_SNAP}" \
      --repo-name headless-phone \
      --arch aarch64 \
      --retain-prior-versions 4 \
      --recover-from-inrelease; then
      echo "ERROR: failed to fetch & authenticate live Pacman repository at ${LIVE_PACMAN_URL}." >&2
      echo "If this is the very first Pacman deployment to Cloudflare R2, trigger workflow_dispatch with bootstrap_pacman=true." >&2
      exit 1
    fi
    PACMAN_EXTRA_ARGS+=(
      --carry-forward-dir "${LIVE_PACMAN_SNAP}"
      --retain-prior-versions 4
    )
    if [[ "${IS_RENEW_ONLY}" == "true" ]]; then
      echo "Signature-renewal mode (Pacman): staging verified published .pkg.tar.zst bytes without rebuilding."
      PKG_INPUT_DIR="${LIVE_PACMAN_SNAP}/pkgs"
    elif [[ -n "${BTOP_ARCH_RECIPE_FILE:-}" ]]; then
      PACMAN_EXTRA_ARGS+=(
        --recipe-digest-file "${BTOP_ARCH_RECIPE_FILE}"
        --reuse-live-on-matching-recipe
      )
    fi
  fi

  python3 pacman/build_repo.py \
    --pkg-dir "${PKG_INPUT_DIR}" \
    --output-dir "${PWD}/site/pacman" \
    --repo-name headless-phone \
    --arch aarch64 \
    --repo-url "${LIVE_PACMAN_URL}" \
    --public-key "${PUB_KEY}" \
    --gpg-key-id "${FPR}" \
    --gpg-homedir "${GPG_WORK_DIR}" \
    "${PACMAN_EXTRA_ARGS[@]}"
fi

# Destroy signing key material before running verification or network uploads.
rm -rf "${GPG_WORK_DIR}"
unset GNUPGHOME

# --- 3. Verify staged repositories and publish atomically to Cloudflare R2 ---
if [[ "${PUBLISH_MODE}" == "apt" || "${PUBLISH_MODE}" == "both" ]]; then
  VERIFY_ARGS=(
    --repo-dir "${PWD}/site/apt"
    --pub-key "${PWD}/site/apt/headless-phone.asc"
    --btop-version "${BTOP_DEB_VERSION}"
  )
  [[ "${IS_RENEW_ONLY}" == "true" ]] && VERIFY_ARGS+=(--renew-probe)
  bash "${PWD}/.github/actions/scripts/isolated-apt.sh" verify-repo "${VERIFY_ARGS[@]}"

  INRELEASE_SHA256="$(sha256sum "${PWD}/site/apt/dists/trixie/InRelease" | awk '{print $1}')"
  python3 apt/publish_r2.py \
    --source-dir "${PWD}/site/apt" \
    --bucket "${BUCKET}" \
    --prefix apt \
    --prune \
    --verify-live-url "${LIVE_APT_URL}/dists/trixie/InRelease" \
    --verify-sha256 "${INRELEASE_SHA256}"
fi

if [[ "${PUBLISH_MODE}" == "pacman" || "${PUBLISH_MODE}" == "both" ]]; then
  python3 pacman/build_repo.py \
    --verify-local-dir "${PWD}/site/pacman" \
    --repo-name headless-phone \
    --arch aarch64 \
    --public-key "${PUB_KEY}"

  PACMAN_DB_SHA256="$(sha256sum "${PWD}/site/pacman/aarch64/headless-phone.db" | awk '{print $1}')"
  PACMAN_DB_SIG_SHA256="$(sha256sum "${PWD}/site/pacman/aarch64/headless-phone.db.sig" | awk '{print $1}')"
  PACMAN_MANIFEST_SIG_SHA256="$(sha256sum "${PWD}/site/pacman/aarch64/repo-manifest.json.sig" | awk '{print $1}')"

  python3 apt/publish_r2.py \
    --source-dir "${PWD}/site/pacman" \
    --bucket "${BUCKET}" \
    --prefix pacman \
    --prune \
    --verify-live-url "${LIVE_PACMAN_URL}/aarch64/headless-phone.db" \
    --verify-sha256 "${PACMAN_DB_SHA256}"

  PYTHONPATH="${PWD}/apt" python3 -c \
    'import sys; from publish_r2 import verify_live_sha256; [verify_live_sha256(u, s) for u, s in zip(sys.argv[1::2], sys.argv[2::2])]' \
    "${LIVE_PACMAN_URL}/aarch64/headless-phone.db.sig" "${PACMAN_DB_SIG_SHA256}" \
    "${LIVE_PACMAN_URL}/aarch64/repo-manifest.json.sig" "${PACMAN_MANIFEST_SIG_SHA256}"
fi

if [[ "${PUBLISH_ROOT_INDEX}" == "true" ]]; then
  cat > "${PWD}/site-root/index.html" <<'HTML'
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>headless-phone Package Repositories</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 760px; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; color: #1f2328; }
  code { background: #f6f8fa; border-radius: 6px; padding: 0.15em 0.35em; font-size: 0.9em; }
  ul { line-height: 1.9; }
</style>
</head>
<body>
<h1>headless-phone Package Repositories</h1>
<p>Signed arm64 / aarch64 package repositories for <a href="https://github.com/dbech/headless-phone">dbech/headless-phone</a>:</p>
<ul>
  <li><a href="./apt/"><strong>Debian 13 (trixie) APT Repository</strong></a> (<code>arm64</code>) — <code>headless-phone-{system,device-*,kernel-*}</code> and Pixel/Qualcomm-aware <code>btop</code></li>
  <li><a href="./pacman/"><strong>Arch Linux ARM Pacman Repository</strong></a> (<code>aarch64</code>) — <code>headless-phone-{system,device-*,kernel-*}</code> and Pixel/Qualcomm-aware <code>headless-btop</code></li>
</ul>
</body>
</html>
HTML
  python3 apt/publish_r2.py \
    --source-dir "${PWD}/site-root" \
    --bucket "${BUCKET}"
fi
