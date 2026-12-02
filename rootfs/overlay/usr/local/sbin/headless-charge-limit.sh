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

# Retry discovery, read, apply, and read-back within a bounded 15s window because
# google_charger exposes sysfs nodes before delayed battery init finishes (returning ENODATA)
# and rejects re-writing an unchanged threshold with -EINVAL.
FOUND_TARGET=""
LAST_ERR="no supported charge_stop_level sysfs node appeared"
for _ in $(seq 1 15); do
  TARGET=""
  for base in /sys/devices/platform/google,charger /sys/class/power_supply/battery; do
    if [[ -w "${base}/charge_start_level" && -w "${base}/charge_stop_level" ]]; then
      TARGET="${base}"
      break
    fi
  done

  if [[ -z "${TARGET}" ]]; then
    sleep 1
    continue
  fi
  FOUND_TARGET="${TARGET}"

  CUR_START="$(tr -d '[:space:]' < "${TARGET}/charge_start_level" 2>/dev/null || true)"
  CUR_STOP="$(tr -d '[:space:]' < "${TARGET}/charge_stop_level" 2>/dev/null || true)"
  if ! [[ "${CUR_START}" =~ ^[0-9]+$ && "${CUR_STOP}" =~ ^[0-9]+$ ]]; then
    LAST_ERR="charge levels unreadable on ${TARGET} (driver still initializing)"
    sleep 1
    continue
  fi

  APPLY_OK=1
  if (( CHARGE_STOP > CUR_STOP )); then
    if printf '%s\n' "${CHARGE_STOP}" > "${TARGET}/charge_stop_level" 2>/dev/null; then
      CUR_STOP="${CHARGE_STOP}"
    else
      APPLY_OK=0
    fi
  fi
  if (( APPLY_OK == 1 && CHARGE_START != CUR_START )); then
    printf '%s\n' "${CHARGE_START}" > "${TARGET}/charge_start_level" 2>/dev/null || APPLY_OK=0
  fi
  if (( APPLY_OK == 1 && CHARGE_STOP != CUR_STOP )); then
    printf '%s\n' "${CHARGE_STOP}" > "${TARGET}/charge_stop_level" 2>/dev/null || APPLY_OK=0
  fi

  if (( APPLY_OK == 1 )); then
    GOT_START="$(tr -d '[:space:]' < "${TARGET}/charge_start_level" 2>/dev/null || true)"
    GOT_STOP="$(tr -d '[:space:]' < "${TARGET}/charge_stop_level" 2>/dev/null || true)"
    if [[ "${GOT_START}" == "${CHARGE_START}" && "${GOT_STOP}" == "${CHARGE_STOP}" ]]; then
      echo "[headless-charge-limit] verified ${TARGET}: start=${GOT_START}% stop=${GOT_STOP}%"
      exit 0
    fi
    LAST_ERR="read-back mismatch on ${TARGET} (want ${CHARGE_START}/${CHARGE_STOP}, got ${GOT_START}/${GOT_STOP})"
  else
    LAST_ERR="sysfs write failed on ${TARGET} (possible ENODATA during battery init)"
  fi
  sleep 1
done

if [[ -z "${FOUND_TARGET}" ]]; then
  echo "[headless-charge-limit] ${LAST_ERR} after 15s; leaving defaults"
  exit 0
fi

echo "[headless-charge-limit] ERROR: ${LAST_ERR} after 15s" >&2
exit 1
