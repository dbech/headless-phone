#!/usr/bin/env bash
# Shared ext4 filesystem, headroom, and packaged FHS CLI/daemon/lib verification
# for both Debian and Arch Linux ARM rootfs builds.
set -euo pipefail

DISTRO="" RAW_IMG="" DEVICE="" BASE_MODE="0" MODULES_SOURCE="fresh-kernel-build" REPO_ROOT="${GITHUB_WORKSPACE:-${PWD}}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --distro) DISTRO="$2"; shift 2 ;;
    --raw-img) RAW_IMG="$2"; shift 2 ;;
    --device) DEVICE="$2"; shift 2 ;;
    --base) BASE_MODE="1"; shift ;;
    --modules-source) MODULES_SOURCE="$2"; shift 2 ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ "${DISTRO}" == "debian" || "${DISTRO}" == "arch" ]] && [[ -f "${RAW_IMG}" ]]
if [[ "${BASE_MODE}" == "0" ]]; then
  [[ -n "${DEVICE}" ]]
fi

echo "--- Running e2fsck -fn (${DISTRO}) ---"
e2fsck -fn "${RAW_IMG}"

if [[ "${BASE_MODE}" == "1" || "${MODULES_SOURCE}" == "ci-verify-stub" ]]; then
  MIN_FREE_BYTES=134217728
  MIN_FREE_MIB=128
  if [[ "${BASE_MODE}" == "1" ]]; then
    MIN_FREE_BYTES=268435456
    MIN_FREE_MIB=256
  fi
  echo "--- Checking ext4 free-space headroom (>= ${MIN_FREE_MIB} MiB) ---"
  DUMPE2FS_HDR="$(dumpe2fs -h "${RAW_IMG}" 2>/dev/null)"
  FREE_BLOCKS="$(awk -F: '/^Free blocks:/ {gsub(/[[:space:]]/, "", $2); print $2}' <<<"${DUMPE2FS_HDR}")"
  BLOCK_SIZE="$(awk -F: '/^Block size:/ {gsub(/[[:space:]]/, "", $2); print $2}' <<<"${DUMPE2FS_HDR}")"
  FREE_BYTES=$(( FREE_BLOCKS * BLOCK_SIZE ))
  echo "ext4 free headroom: $(( FREE_BYTES / 1048576 )) MiB (${FREE_BLOCKS} x ${BLOCK_SIZE} B)"
  if (( FREE_BYTES < MIN_FREE_BYTES )); then
    echo "ERROR: ext4 free headroom ($(( FREE_BYTES / 1048576 )) MiB) is below ${MIN_FREE_MIB} MiB reserve" >&2
    exit 1
  fi
fi

image_stat() { echo "Checking $1" >&2; debugfs -R "stat $1" "${RAW_IMG}"; }
check_file() { image_stat "$1" | grep -Eq "Type:[[:space:]]+regular[[:space:]]+Mode:[[:space:]]+$2([[:space:]]|$)"; }

FACTORY_USER="$(debugfs -R 'cat /etc/headless-phone/factory-user' "${RAW_IMG}" | tr -d '[:space:]')"
test "${FACTORY_USER}" = "admin"
image_stat "/home/${FACTORY_USER}" | grep -Eq 'User:[[:space:]]+1000[[:space:]]+Group:[[:space:]]+1000([[:space:]]|$)'
test "$(debugfs -R 'cat /etc/headless-phone/distro' "${RAW_IMG}" | tr -d '[:space:]')" = "${DISTRO}"
if [[ "${BASE_MODE}" == "1" ]]; then
  test "$(debugfs -R 'cat /etc/headless-phone/image-kind' "${RAW_IMG}" | tr -d '[:space:]')" = "generic-base"
  test -n "$(debugfs -R 'cat /etc/headless-phone/system-version' "${RAW_IMG}" | tr -d '[:space:]')"
  if image_stat /etc/headless-phone/device | grep -Eq 'Type:[[:space:]]+'; then
    echo "ERROR: generic-base ${DISTRO} image must not pre-populate /etc/headless-phone/device" >&2
    exit 1
  fi
  image_stat /var/lib/headless-phone/firstboot-pkgs | grep -Eq 'Type:[[:space:]]+directory[[:space:]]+Mode:[[:space:]]+0700([[:space:]]|$)'
  if [[ "${DISTRO}" == "arch" && "${GITHUB_EVENT_NAME:-}" == "push" && "${GITHUB_REF:-}" == refs/tags/v* ]]; then
    test "$(debugfs -R 'cat /etc/headless-phone/require-signed-firstboot-pkgs' "${RAW_IMG}" | tr -d '[:space:]')" = "1"
  fi
else
  test "$(debugfs -R 'cat /etc/headless-phone/device' "${RAW_IMG}")" = "${DEVICE}"
fi

SBIN_DIR="/usr/sbin" MIGRATE_BIN="headless-migrate-apt" MIGRATE_LIB="headless_apt_migrate.py"
if [[ "${DISTRO}" == "arch" ]]; then
  SBIN_DIR="/usr/bin" MIGRATE_BIN="headless-migrate-pacman" MIGRATE_LIB="headless_pacman_migrate.py"
fi

# Derive expected FHS binaries and shared Python libs from the repo overlay so Debian & Arch never drift.
OVERLAY_DIR="${REPO_ROOT}/rootfs/overlay"
shopt -s nullglob
bin_count=0 sbin_count=0 lib_count=0
for f in "${OVERLAY_DIR}/usr/local/bin/"*; do
  [[ -f "${f}" ]] || continue
  check_file "/usr/bin/$(basename "${f}")" 0755; bin_count=$((bin_count + 1))
done
for f in "${OVERLAY_DIR}/usr/local/sbin/"*; do
  [[ -f "${f}" ]] || continue
  base="$(basename "${f}")"
  case "${base}" in os-upgrade|apt-repo-sync|pacman-repo-sync) continue ;; esac
  check_file "${SBIN_DIR}/${base}" 0755; sbin_count=$((sbin_count + 1))
done
for f in "${OVERLAY_DIR}/usr/local/lib/"headless_*.py; do
  [[ -f "${f}" ]] || continue
  check_file "/usr/lib/headless-phone/$(basename "${f}")" 0644; lib_count=$((lib_count + 1))
done
shopt -u nullglob
test "${bin_count}" -gt 0 && test "${sbin_count}" -gt 0 && test "${lib_count}" -gt 0
check_file "${SBIN_DIR}/${MIGRATE_BIN}" 0755
check_file "/usr/lib/headless-phone/${MIGRATE_LIB}" 0644
[[ ! -f "${REPO_ROOT}/packages/migrate/headless_migrate_common.py" ]] || \
  check_file "/usr/lib/headless-phone/headless_migrate_common.py" 0644

for dropin in /usr/lib/systemd/journald.conf.d/90-headless-phone.conf /usr/lib/systemd/logind.conf.d/90-headless-phone.conf; do
  check_file "${dropin}" 0644
done

for retired in /usr/sbin/os-upgrade /usr/bin/os-upgrade /usr/local/sbin/os-upgrade \
    /usr/sbin/apt-repo-sync /usr/bin/apt-repo-sync /usr/local/sbin/apt-repo-sync \
    /usr/bin/pacman-repo-sync /usr/local/sbin/pacman-repo-sync; do
  if image_stat "${retired}" | grep -Eq 'Type:[[:space:]]+'; then
    echo "ERROR: retired tool ${retired} should not exist in ${DISTRO} image" >&2
    exit 1
  fi
done
