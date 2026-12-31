#!/usr/bin/env bash
# Shared native arm64 btop Debian (.deb) & Arch (.pkg.tar.zst) build and smoke-test helper.
set -euo pipefail

# shellcheck source=/dev/null
source packages/btop/VERSIONS.env

case "${1:-}" in
  debian-build)
    mkdir -p "${PWD}/out/packages/btop"
    docker run --rm -v "${PWD}:/work" -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
      "${BTOP_BUILD_CONTAINER_IMAGE}" bash -euo pipefail -c '
        export DEBIAN_FRONTEND=noninteractive
        apt-get -o Acquire::Retries=3 update -qq
        apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
          ca-certificates curl file make patch python3 g++-14 binutils dpkg-dev >/dev/null
        echo "=== C++23 Pixel btop unit tests ==="
        g++-14 -std=c++23 -Wall -Wextra -Wpedantic -Werror -O2 /work/tests/test_btop_pixel.cpp -o /tmp/test_btop_pixel
        /tmp/test_btop_pixel; rm -f /tmp/test_btop_pixel
        echo "=== Building arm64 .deb natively in pinned Debian trixie ==="
        bash /work/packages/btop/build-deb.sh /work/out/packages/btop
        chown -R "${HOST_UID}:${HOST_GID}" /work/out/packages/btop
      '
    ;;
  debian-smoke)
    DEB_FILE="${PWD}/out/packages/btop/btop_${BTOP_DEB_VERSION}_arm64.deb"
    TMP_EXT="$(mktemp -d /tmp/btop-smoke-XXXXXX)"; trap 'rm -rf "${TMP_EXT}"' EXIT
    test -s "${DEB_FILE}" && test -s "${PWD}/out/packages/btop/SHA256SUMS.txt"
    dpkg-deb -x "${DEB_FILE}" "${TMP_EXT}"
    VER_CLEAN="$("${TMP_EXT}/usr/bin/btop" --version | sed -E 's/\x1b\[[0-9;]*[[:alpha:]]//g')"
    echo "${VER_CLEAN}"
    grep -Eq "^btop version: ${BTOP_UPSTREAM_VERSION}([+[:space:]]|\$)" <<<"${VER_CLEAN}"
    grep -Fq "GPU_SUPPORT=true" <<<"${VER_CLEAN}"
    ;;
  arch-build)
    mkdir -p "${PWD}/out/packages/btop-arch" "${RUNNER_TEMP}/alarm-cache" "${RUNNER_TEMP}/btop-cache"
    sudo env BOOTSTRAP_MODE=root ALARM_CACHE="${RUNNER_TEMP}/alarm-cache" TARBALL_CACHE="${RUNNER_TEMP}/btop-cache" \
      bash packages/btop/build-arch-pkg.sh "${PWD}/out/packages/btop-arch"
    sudo chown -R "$(id -u):$(id -g)" "${PWD}/out/packages/btop-arch"
    test -s "${PWD}/out/packages/btop-arch/headless-btop-${BTOP_UPSTREAM_VERSION}-${BTOP_ARCH_PKGREL}-aarch64.pkg.tar.zst"
    test -s "${PWD}/out/packages/btop-arch/RECIPE-SHA256.txt"
    ;;
  *) echo "Usage: $0 {debian-build|debian-smoke|arch-build}" >&2; exit 2 ;;
esac
