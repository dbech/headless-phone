#!/usr/bin/env bash
# Configure battery charge limits via kernel power_supply / google-charger sysfs
# to prevent lithium-ion swelling on 24/7 plugged-in headless nodes.
#
# Supported hardware-enforced sysfs interfaces (probed in priority order):
#   1. Pixel google-charger / google-battery: charge_start_level + charge_stop_level
#   2. Standard Linux power_supply thresholds: charge_control_end_threshold
#      (with optional charge_control_start_threshold)
#
# Retries briefly while charger modules finish probing, validates ranges, and
# verifies applied thresholds by reading them back.

set -euo pipefail

CHARGE_START="${CHARGE_START:-55}"
CHARGE_STOP="${CHARGE_STOP:-70}"
SYSFS_ROOT="${HEADLESS_SYSFS_ROOT:-/sys}"
RETRY_SECONDS="${HEADLESS_CHARGE_LIMIT_RETRIES:-15}"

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
if ! [[ "${RETRY_SECONDS}" =~ ^[0-9]+$ ]] || (( RETRY_SECONDS < 1 )); then
  RETRY_SECONDS=1
fi

apply_pair_thresholds() {
  local target="$1" start_node="$2" stop_node="$3"
  local cur_start cur_stop apply_ok got_start got_stop

  cur_start="$(tr -d '[:space:]' < "${target}/${start_node}" 2>/dev/null || true)"
  cur_stop="$(tr -d '[:space:]' < "${target}/${stop_node}" 2>/dev/null || true)"
  if ! [[ "${cur_start}" =~ ^[0-9]+$ && "${cur_stop}" =~ ^[0-9]+$ ]]; then
    LAST_ERR="charge levels unreadable on ${target} (driver still initializing)"
    return 1
  fi

  apply_ok=1
  if (( CHARGE_STOP > cur_stop )); then
    if printf '%s\n' "${CHARGE_STOP}" > "${target}/${stop_node}" 2>/dev/null; then
      cur_stop="${CHARGE_STOP}"
    else
      apply_ok=0
    fi
  fi
  if (( apply_ok == 1 && CHARGE_START != cur_start )); then
    printf '%s\n' "${CHARGE_START}" > "${target}/${start_node}" 2>/dev/null || apply_ok=0
  fi
  if (( apply_ok == 1 && CHARGE_STOP != cur_stop )); then
    printf '%s\n' "${CHARGE_STOP}" > "${target}/${stop_node}" 2>/dev/null || apply_ok=0
  fi

  if (( apply_ok == 1 )); then
    got_start="$(tr -d '[:space:]' < "${target}/${start_node}" 2>/dev/null || true)"
    got_stop="$(tr -d '[:space:]' < "${target}/${stop_node}" 2>/dev/null || true)"
    if [[ "${got_start}" == "${CHARGE_START}" && "${got_stop}" == "${CHARGE_STOP}" ]]; then
      echo "[headless-charge-limit] verified ${target}: start=${got_start}% stop=${got_stop}%"
      return 0
    fi
    LAST_ERR="read-back mismatch on ${target} (want ${CHARGE_START}/${CHARGE_STOP}, got ${got_start}/${got_stop})"
  else
    LAST_ERR="sysfs write failed on ${target} (possible ENODATA during battery init)"
  fi
  return 1
}

apply_end_only_threshold() {
  local target="$1" stop_node="$2"
  local cur_stop got_stop

  cur_stop="$(tr -d '[:space:]' < "${target}/${stop_node}" 2>/dev/null || true)"
  if ! [[ "${cur_stop}" =~ ^[0-9]+$ ]]; then
    LAST_ERR="charge threshold unreadable on ${target} (driver still initializing)"
    return 1
  fi

  if (( CHARGE_STOP != cur_stop )); then
    if ! printf '%s\n' "${CHARGE_STOP}" > "${target}/${stop_node}" 2>/dev/null; then
      LAST_ERR="sysfs write failed on ${target}/${stop_node}"
      return 1
    fi
  fi

  got_stop="$(tr -d '[:space:]' < "${target}/${stop_node}" 2>/dev/null || true)"
  if [[ "${got_stop}" == "${CHARGE_STOP}" ]]; then
    echo "[headless-charge-limit] verified ${target}: stop=${got_stop}% (${stop_node})"
    return 0
  fi
  LAST_ERR="read-back mismatch on ${target}/${stop_node} (want ${CHARGE_STOP}, got ${got_stop})"
  return 1
}

FOUND_TARGET=""
LAST_ERR="no supported hardware charge-threshold sysfs node appeared"
shopt -s nullglob
for attempt in $(seq 1 "${RETRY_SECONDS}"); do
  TARGET=""
  MODE=""

  # Priority 1: Pixel google_charger / google_battery (charge_start_level + charge_stop_level)
  for base in "${SYSFS_ROOT}/devices/platform/google,charger" "${SYSFS_ROOT}/class/power_supply/battery" "${SYSFS_ROOT}/class/power_supply"/*; do
    [[ -d "${base}" ]] || continue
    if [[ -w "${base}/charge_start_level" && -w "${base}/charge_stop_level" ]]; then
      TARGET="${base}"
      MODE="google"
      break
    fi
  done

  # Priority 2: Standard Linux power_supply charge_control_{start,end}_threshold
  if [[ -z "${TARGET}" ]]; then
    for base in "${SYSFS_ROOT}/class/power_supply/battery" "${SYSFS_ROOT}/class/power_supply"/*; do
      [[ -d "${base}" ]] || continue
      if [[ -w "${base}/charge_control_start_threshold" && -w "${base}/charge_control_end_threshold" ]]; then
        TARGET="${base}"
        MODE="linux_pair"
        break
      fi
    done
  fi
  if [[ -z "${TARGET}" ]]; then
    for base in "${SYSFS_ROOT}/class/power_supply/battery" "${SYSFS_ROOT}/class/power_supply"/*; do
      [[ -d "${base}" ]] || continue
      if [[ -w "${base}/charge_control_end_threshold" ]]; then
        TARGET="${base}"
        MODE="linux_end"
        break
      fi
    done
  fi

  if [[ -z "${TARGET}" ]]; then
    if (( attempt < RETRY_SECONDS )); then
      sleep 1
    fi
    continue
  fi
  FOUND_TARGET="${TARGET}"

  if [[ "${MODE}" == "google" ]]; then
    if apply_pair_thresholds "${TARGET}" "charge_start_level" "charge_stop_level"; then
      exit 0
    fi
  elif [[ "${MODE}" == "linux_pair" ]]; then
    if apply_pair_thresholds "${TARGET}" "charge_control_start_threshold" "charge_control_end_threshold"; then
      exit 0
    fi
  elif [[ "${MODE}" == "linux_end" ]]; then
    if apply_end_only_threshold "${TARGET}" "charge_control_end_threshold"; then
      exit 0
    fi
  fi

  if (( attempt < RETRY_SECONDS )); then
    sleep 1
  fi
done
shopt -u nullglob

if [[ -z "${FOUND_TARGET}" ]]; then
  echo "[headless-charge-limit] ${LAST_ERR} after ${RETRY_SECONDS}s; leaving defaults"
  exit 0
fi

echo "[headless-charge-limit] ERROR: ${LAST_ERR} after ${RETRY_SECONDS}s" >&2
exit 1
