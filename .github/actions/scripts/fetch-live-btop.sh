#!/usr/bin/env bash
# Fetch or recipe-digest reuse GPG-verified btop / headless-btop from live R2.
# Prints the staged destination file path to stdout on hit, or nothing on non-strict miss.
set -euo pipefail

DISTRO="" REPO_URL="" DEST_DIR="" STRICT_RELEASE="false" WRITE_METADATA="false"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --distro) DISTRO="$2"; shift 2 ;;
    --repo-url) REPO_URL="$2"; shift 2 ;;
    --dest-dir) DEST_DIR="$2"; shift 2 ;;
    --strict-release) STRICT_RELEASE="true"; shift ;;
    --write-metadata) WRITE_METADATA="true"; shift ;;
    *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ "${DISTRO}" == "debian" || "${DISTRO}" == "arch" ]] && [[ -n "${REPO_URL}" && -n "${DEST_DIR}" ]]

# shellcheck source=/dev/null
source packages/btop/VERSIONS.env
REPO_URL="${REPO_URL%/}"
mkdir -p "${DEST_DIR}"
LIVE_TMP="$(mktemp -d /tmp/live-btop-fetch-XXXXXX)"
trap 'rm -rf "${LIVE_TMP}"' EXIT
chmod 0700 "${LIVE_TMP}"

LOCAL_RECIPE=""
if [[ "${DISTRO}" == "debian" ]]; then
  PKG_NAME="btop_${BTOP_DEB_VERSION}_arm64.deb"
  FETCHED="${LIVE_TMP}/debs/${PKG_NAME}"
  CMD=(python3 apt/build_repo.py --fetch-live-url "${REPO_URL}"
    --public-key "${PWD}/rootfs/overlay/etc/headless-phone/apt/headless-phone.asc"
    --output-dir "${LIVE_TMP}" --suite trixie --component main --arch arm64
    --require-unexpired --package "btop=${BTOP_DEB_VERSION}")
  REUSE_KEY="btop" RECOVER_FLAG="--recover-from-by-hash"
else
  PKG_NAME="headless-btop-${BTOP_UPSTREAM_VERSION}-${BTOP_ARCH_PKGREL}-aarch64.pkg.tar.zst"
  FETCHED="${LIVE_TMP}/pkgs/${PKG_NAME}"
  CMD=(python3 pacman/build_repo.py --fetch-live-url "${REPO_URL}"
    --public-key "${PWD}/rootfs/arch/overlay/etc/headless-phone/pacman/headless-phone.asc"
    --output-dir "${LIVE_TMP}" --repo-name headless-phone --arch aarch64
    --package "headless-btop=${BTOP_UPSTREAM_VERSION}-${BTOP_ARCH_PKGREL}")
  REUSE_KEY="headless-btop" RECOVER_FLAG="--recover-from-inrelease"
fi

if [[ "${STRICT_RELEASE}" == "true" ]]; then
  "${CMD[@]}" >&2
  if [[ ! -s "${FETCHED}" ]]; then
    echo "ERROR: live signed ${DISTRO} repo (${REPO_URL}) does not contain ${PKG_NAME}; publish repo before tagging release." >&2
    exit 1
  fi
else
  LOCAL_RECIPE="$(python3 packages/btop/recipe_digest.py "${DISTRO}")"
  if "${CMD[@]}" "${RECOVER_FLAG}" --require-recipe-digest "${REUSE_KEY}=${LOCAL_RECIPE}" >&2 && [[ -s "${FETCHED}" ]]; then
    echo "Reused GPG-verified live ${DISTRO} ${PKG_NAME} (recipe ${LOCAL_RECIPE} unchanged)." >&2
  else
    echo "Live ${DISTRO} ${REUSE_KEY} reuse unavailable or recipe changed; building from source." >&2
    exit 0
  fi
fi

cp -f "${FETCHED}" "${DEST_DIR}/${PKG_NAME}"
chmod 0644 "${DEST_DIR}/${PKG_NAME}"
if [[ "${WRITE_METADATA}" == "true" ]]; then
  (cd "${DEST_DIR}" && LC_ALL=C sha256sum "${PKG_NAME}" > SHA256SUMS.txt)
  chmod 0644 "${DEST_DIR}/SHA256SUMS.txt"
  if [[ "${DISTRO}" == "arch" && -n "${LOCAL_RECIPE}" ]]; then
    printf 'headless-btop=%s\n' "${LOCAL_RECIPE}" > "${DEST_DIR}/RECIPE-SHA256.txt"
    chmod 0644 "${DEST_DIR}/RECIPE-SHA256.txt"
  fi
fi
printf '%s\n' "${DEST_DIR}/${PKG_NAME}"
