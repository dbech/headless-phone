#!/usr/bin/env bash
# Configure Pixel battery charge limits via google-charger / google-battery sysfs
# to prevent lithium-ion swelling on 24/7 plugged-in headless nodes.
# Retries briefly while charger modules finish probing, validates ranges, and
# verifies both thresholds by reading them back.

set -euo pipefail

CHARGE_START="${CHARGE_START:-55}"
CHARGE_STOP="${CHARGE_STOP:-70}"

if [[ -r /etc/headless-phone/charge-limit.conf ]]; then
  # shellcheck source=/dev/null
  source /etc/headless-phone/charge-limit.conf
fi

if ! [[ "${CHARGE_START}" =~ ^[0-9]+$ && "${CHARGE_STOP}" =~ ^[0-9]+$ ]]; then
  echo "[headless-charge-limit] ERROR: non-integer thresholds (${CHARGE_START}/${CHARGE_STOP})" >&2
  exit 1
fi
if (( CHARGE_START < 20 || CHARGE_STOP > 100 || CHARGE_START >= CHARGE_STOP )); then
  echo "[headless-charge-limit] ERROR: invalid threshold range (${CHARGE_START}%..${CHARGE_STOP}%)" >&2
  exit 1
fi

TARGET=""
for _ in $(seq 1 15); do
  for base in /sys/devices/platform/google,charger /sys/class/power_supply/battery; do
    if [[ -w "${base}/charge_start_level" && -w "${base}/charge_stop_level" ]]; then
      TARGET="${base}"
      break 2
    fi
  done
  sleep 1
done

if [[ -z "${TARGET}" ]]; then
  echo "[headless-charge-limit] no supported charge_stop_level sysfs node appeared after 15s; leaving defaults"
  exit 0
fi

# Write stop first if raising or start first if lowering to satisfy start < stop driver guards.
printf '%s\n' "${CHARGE_STOP}" > "${TARGET}/charge_stop_level" 2>/dev/null || true
printf '%s\n' "${CHARGE_START}" > "${TARGET}/charge_start_level"
printf '%s\n' "${CHARGE_STOP}" > "${TARGET}/charge_stop_level"

GOT_START="$(tr -d '[:space:]' < "${TARGET}/charge_start_level")"
GOT_STOP="$(tr -d '[:space:]' < "${TARGET}/charge_stop_level")"
if [[ "${GOT_START}" != "${CHARGE_START}" || "${GOT_STOP}" != "${CHARGE_STOP}" ]]; then
  echo "[headless-charge-limit] ERROR: read-back mismatch on ${TARGET} (want ${CHARGE_START}/${CHARGE_STOP}, got ${GOT_START}/${GOT_STOP})" >&2
  exit 1
fi
echo "[headless-charge-limit] verified ${TARGET}: start=${GOT_START}% stop=${GOT_STOP}%"
