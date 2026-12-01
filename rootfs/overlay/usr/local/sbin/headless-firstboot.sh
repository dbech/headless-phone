#!/usr/bin/env bash
# First-boot setup for headless-phone.
# Runs before network/avahi/sshd:
#   1. Independently retryable ext4 rootfs expansion (own stamp, never silently skipped).
#   2. Fallback unique default hostname (<codename>-<serial6>) if cloud-init hasn't
#      already configured a custom hostname (runs before avahi/DHCP advertise it).
#   3. Fallback unique SSH host key generation if keys are still missing.

set -euo pipefail

STATE_DIR="/var/lib/headless-phone"
RESIZE_STAMP="${STATE_DIR}/resize-done"
HOST_STAMP="${STATE_DIR}/hostname-done"
mkdir -p "${STATE_DIR}"

# 1. Online rootfs expansion (independently retryable if resize2fs fails).
if [[ ! -f "${RESIZE_STAMP}" ]]; then
  ROOT_DEV="$(findmnt -n -o SOURCE / || true)"
  if [[ -b "${ROOT_DEV}" ]] && command -v resize2fs >/dev/null 2>&1; then
    echo "[headless-firstboot] expanding ${ROOT_DEV}"
    if resize2fs "${ROOT_DEV}"; then
      touch "${RESIZE_STAMP}"
    else
      echo "[headless-firstboot] WARN: resize2fs failed; will retry on next boot" >&2
    fi
  fi
fi

# 2. Unique per-device default hostname if still on generic placeholder.
if [[ ! -f "${HOST_STAMP}" ]]; then
  CUR_HOST="$(tr -d '[:space:]' < /etc/hostname 2>/dev/null || true)"
  if [[ -z "${CUR_HOST}" || "${CUR_HOST}" == "headless-phone" ]]; then
    SERIAL=""
    for src in /proc/cmdline /proc/bootconfig; do
      [[ -r "${src}" ]] || continue
      for arg in $(tr '\n' ' ' < "${src}"); do
        arg="${arg%\"}"
        arg="${arg#\"}"
        case "${arg}" in
          androidboot.serialno=*) SERIAL="${arg#androidboot.serialno=}"; SERIAL="${SERIAL%\"}" ;;
        esac
      done
      [[ -n "${SERIAL}" ]] && break
    done
    if [[ -z "${SERIAL}" && -r /sys/firmware/devicetree/base/serial-number ]]; then
      SERIAL="$(tr -d '\0\n' < /sys/firmware/devicetree/base/serial-number)"
    fi
    SHORT="$(echo "${SERIAL}" | tr -cd 'A-Za-z0-9' | tail -c 6 | tr '[:upper:]' '[:lower:]')"
    if [[ -z "${SHORT}" ]]; then
      SHORT="$(cut -c1-6 /etc/machine-id 2>/dev/null || echo 'node')"
    fi
    CODENAME="$(tr -d '[:space:]' < /etc/headless-phone/device 2>/dev/null || echo 'pixel')"
    NEW_HOST="${CODENAME}-${SHORT}"
    echo "[headless-firstboot] setting default hostname -> ${NEW_HOST}"
    printf '%s\n' "${NEW_HOST}" > /etc/hostname
    hostname "${NEW_HOST}" || true
    if grep -q '^127\.0\.1\.1' /etc/hosts 2>/dev/null; then
      sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t${NEW_HOST}/" /etc/hosts
    else
      printf '127.0.1.1\t%s\n' "${NEW_HOST}" >> /etc/hosts
    fi
  fi
  touch "${HOST_STAMP}"
fi

# 3. Fallback SSH host keys if cloud-init did not already generate them.
if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
  echo "[headless-firstboot] generating unique SSH host keys"
  ssh-keygen -A
fi
