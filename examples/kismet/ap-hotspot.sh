#!/usr/bin/env bash
# Managed local WPA2 hotspot helper for headless-phone Kismet portable mode.
# Creates a dedicated virtual AP interface (ap0) alongside managed wlan0 on
# WCN6855 / ath11k (and other AP+STA-capable PHYs), assigns 10.42.0.1/24,
# runs an isolated dnsmasq DHCP/DNS instance bound strictly to ap0, and supervises
# hostapd behind a FIFO to emit systemd readiness notification on AP-ENABLED.
#
# Usage:
#   ap-hotspot.sh start <base_iface> <ap_iface> <ap_mac> <ap_cidr> <hostapd_conf> <dnsmasq_conf>
#   ap-hotspot.sh stop  <ap_iface>

set -euo pipefail

RUN_DIR="/run/headless-kismet"
DNSMASQ_PID="${RUN_DIR}/dnsmasq.pid"
AP_MARKER="${RUN_DIR}/ap.iface"

find_bin() {
  PATH="${PATH}:/usr/sbin:/sbin:/usr/bin:/bin" command -v "$1" 2>/dev/null
}

IW_BIN=""
IP_BIN=""

require_net_bins() {
  IW_BIN="$(find_bin iw)" || { echo "[kismet-ap] ERROR: iw binary not found" >&2; exit 1; }
  IP_BIN="$(find_bin ip)" || { echo "[kismet-ap] ERROR: ip binary not found" >&2; exit 1; }
}

validate_iface() {
  local iface="$1"
  if ! [[ "${iface}" =~ ^[A-Za-z0-9_.:-]{1,15}$ ]]; then
    echo "[kismet-ap] ERROR: invalid interface name '${iface}'" >&2
    exit 2
  fi
}

marker_owns_iface() {
  local ap_iface="$1"
  [[ -f "${AP_MARKER}" && ! -L "${AP_MARKER}" ]] || return 1
  local recorded_iface recorded_mac live_mac
  recorded_iface="$(awk -F= '$1=="iface"{print $2; exit}' "${AP_MARKER}" 2>/dev/null || true)"
  recorded_mac="$(awk -F= '$1=="mac"{print tolower($2); exit}' "${AP_MARKER}" 2>/dev/null || true)"
  [[ "${recorded_iface}" == "${ap_iface}" ]] || return 1
  [[ "${recorded_mac}" =~ ^([0-9a-f]{2}:){5}[0-9a-f]{2}$ ]] || return 1
  [[ -r "/sys/class/net/${ap_iface}/address" ]] || return 1
  live_mac="$(tr '[:upper:]' '[:lower:]' < "/sys/class/net/${ap_iface}/address" 2>/dev/null || true)"
  [[ "${live_mac}" == "${recorded_mac}" ]] || return 1
  return 0
}

stop_dnsmasq() {
  if [[ -f "${DNSMASQ_PID}" && ! -L "${DNSMASQ_PID}" ]]; then
    local pid comm
    pid="$(cat "${DNSMASQ_PID}" 2>/dev/null || true)"
    if [[ -n "${pid}" && "${pid}" =~ ^[0-9]+$ ]] && kill -0 "${pid}" 2>/dev/null; then
      comm="$(cat "/proc/${pid}/comm" 2>/dev/null || true)"
      if [[ "${comm}" == "dnsmasq" ]]; then
        kill "${pid}" 2>/dev/null || true
        for _ in 1 2 3 4 5; do
          kill -0 "${pid}" 2>/dev/null || break
          sleep 0.2
        done
        if kill -0 "${pid}" 2>/dev/null; then
          kill -9 "${pid}" 2>/dev/null || true
        fi
      fi
    fi
    rm -f "${DNSMASQ_PID}"
  fi
}

stop_hotspot() {
  local ap_iface="$1"
  validate_iface "${ap_iface}"
  # Only touch dnsmasq and bring down/delete an interface owned by THIS service (recorded in AP_MARKER).
  if [[ -d "/sys/class/net/${ap_iface}" ]]; then
    if marker_owns_iface "${ap_iface}"; then
      stop_dnsmasq
      require_net_bins
      "${IP_BIN}" link set "${ap_iface}" down 2>/dev/null || true
      "${IW_BIN}" dev "${ap_iface}" del 2>/dev/null || true
      rm -f "${AP_MARKER}"
    else
      echo "[kismet-ap] WARN: refusing to delete unmanaged interface '${ap_iface}' (no matching ${AP_MARKER})" >&2
    fi
  else
    local recorded_iface=""
    if [[ -f "${AP_MARKER}" && ! -L "${AP_MARKER}" ]]; then
      recorded_iface="$(awk -F= '$1=="iface"{print $2; exit}' "${AP_MARKER}" 2>/dev/null || true)"
    fi
    if [[ -z "${recorded_iface}" || "${recorded_iface}" == "${ap_iface}" ]]; then
      stop_dnsmasq
      if [[ "${recorded_iface}" == "${ap_iface}" ]]; then
        rm -f "${AP_MARKER}"
      fi
    fi
  fi
}

ACTION="${1:-}"
case "${ACTION}" in
  stop)
    [[ $# -ge 2 ]] || { echo "Usage: $0 stop <ap_iface>" >&2; exit 2; }
    stop_hotspot "$2"
    exit 0
    ;;
  start)
    [[ $# -eq 7 ]] || {
      echo "Usage: $0 start <base_iface> <ap_iface> <ap_mac> <ap_cidr> <hostapd_conf> <dnsmasq_conf>" >&2
      exit 2
    }
    BASE_IFACE="$2"
    AP_IFACE="$3"
    AP_MAC="$4"
    AP_CIDR="$5"
    HOSTAPD_CONF="$6"
    DNSMASQ_CONF="$7"

    validate_iface "${BASE_IFACE}"
    validate_iface "${AP_IFACE}"
    if [[ "${AP_IFACE}" == "${BASE_IFACE}" ]]; then
      echo "[kismet-ap] ERROR: AP interface '${AP_IFACE}' cannot match base interface '${BASE_IFACE}'" >&2
      exit 2
    fi
    if ! [[ "${AP_MAC}" =~ ^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$ ]]; then
      echo "[kismet-ap] ERROR: invalid MAC address '${AP_MAC}'" >&2
      exit 2
    fi

    require_net_bins
    HOSTAPD_BIN="$(find_bin hostapd)" || { echo "[kismet-ap] ERROR: hostapd not found" >&2; exit 1; }
    DNSMASQ_BIN="$(find_bin dnsmasq)" || { echo "[kismet-ap] ERROR: dnsmasq not found" >&2; exit 1; }
    RFKILL_BIN="$(find_bin rfkill || true)"

    install -d -m 0755 "${RUN_DIR}"

    # If AP_IFACE already exists, refuse to touch it unless it was created by this service.
    if [[ -d "/sys/class/net/${AP_IFACE}" ]] && ! marker_owns_iface "${AP_IFACE}"; then
      echo "[kismet-ap] ERROR: interface '${AP_IFACE}' already exists and is not managed by kismet-ap" >&2
      exit 1
    fi
    stop_hotspot "${AP_IFACE}"

    if [[ -n "${RFKILL_BIN}" ]]; then
      "${RFKILL_BIN}" unblock wifi 2>/dev/null || true
    fi

    # Wait briefly for base wireless interface (e.g. deferred ath11k_pci wlan0)
    for _ in $(seq 1 30); do
      [[ -d "/sys/class/net/${BASE_IFACE}" ]] && break
      sleep 0.5
    done
    if [[ ! -d "/sys/class/net/${BASE_IFACE}" ]]; then
      echo "[kismet-ap] ERROR: base interface ${BASE_IFACE} not found" >&2
      exit 1
    fi

    HOSTAPD_PID=""
    HOSTAPD_LAUNCHING="0"
    HOSTAPD_FIFO_DIR=""
    STOP_REQUESTED="0"
    on_signal() {
      STOP_REQUESTED="1"
      if [[ -n "${HOSTAPD_PID}" ]] && kill -0 "${HOSTAPD_PID}" 2>/dev/null; then
        kill "${HOSTAPD_PID}" 2>/dev/null || true
      elif [[ "${HOSTAPD_LAUNCHING}" != "1" ]]; then
        exit 0
      fi
    }
    cleanup() {
      if [[ -n "${HOSTAPD_PID}" ]] && kill -0 "${HOSTAPD_PID}" 2>/dev/null; then
        kill "${HOSTAPD_PID}" 2>/dev/null || true
        wait "${HOSTAPD_PID}" 2>/dev/null || true
      fi
      if [[ -n "${HOSTAPD_FIFO_DIR}" ]]; then
        rm -rf "${HOSTAPD_FIFO_DIR}"
      fi
      stop_hotspot "${AP_IFACE}"
    }
    trap on_signal INT TERM
    trap cleanup EXIT

    # Create dedicated virtual AP interface alongside managed BASE_IFACE
    if ! "${IW_BIN}" dev "${BASE_IFACE}" interface add "${AP_IFACE}" type __ap addr "${AP_MAC}" 2>/dev/null; then
      "${IW_BIN}" dev "${BASE_IFACE}" interface add "${AP_IFACE}" type __ap
      "${IP_BIN}" link set dev "${AP_IFACE}" address "${AP_MAC}" 2>/dev/null || true
    fi
    ACTUAL_MAC="$(tr '[:upper:]' '[:lower:]' < "/sys/class/net/${AP_IFACE}/address" 2>/dev/null || echo "${AP_MAC,,}")"
    umask 022
    cat > "${AP_MARKER}" <<EOF
iface=${AP_IFACE}
mac=${ACTUAL_MAC}
base=${BASE_IFACE}
EOF
    "${IP_BIN}" addr flush dev "${AP_IFACE}" 2>/dev/null || true
    "${IP_BIN}" addr add "${AP_CIDR}" dev "${AP_IFACE}"
    "${IP_BIN}" link set "${AP_IFACE}" up
    # Keep base managed interface UP so kismet-wifi-scan can scan concurrently
    "${IP_BIN}" link set "${BASE_IFACE}" up 2>/dev/null || true

    # Start isolated dnsmasq bound strictly to AP_IFACE
    "${DNSMASQ_BIN}" --conf-file="${DNSMASQ_CONF}" --pid-file="${DNSMASQ_PID}" --no-resolv --no-hosts

    echo "[kismet-ap] hosting WPA2 AP on ${AP_IFACE} (${AP_CIDR}, base=${BASE_IFACE})"
    AP_IP_ONLY="${AP_CIDR%%/*}"
    NOTIFY_BIN="$(find_bin systemd-notify || true)"
    STDBUF_BIN="$(find_bin stdbuf || true)"
    NOTIFIED_READY="0"

    # Open a private FIFO's read and write descriptors BEFORE launching hostapd so fast
    # hostapd exits can never drop log lines or race with PID capture.
    HOSTAPD_FIFO_DIR="$(mktemp -d "${RUN_DIR}/hostapd.XXXXXX")"
    chmod 0700 "${HOSTAPD_FIFO_DIR}"
    HOSTAPD_FIFO="${HOSTAPD_FIFO_DIR}/log.fifo"
    mkfifo -m 0600 "${HOSTAPD_FIFO}"
    exec {HOSTAPD_RW_FD}<>"${HOSTAPD_FIFO}"
    exec {HOSTAPD_RD_FD}<"${HOSTAPD_FIFO}"
    exec {HOSTAPD_WR_FD}>"${HOSTAPD_FIFO}"
    rm -rf "${HOSTAPD_FIFO_DIR}"
    HOSTAPD_FIFO_DIR=""
    exec {HOSTAPD_RW_FD}>&-

    [[ "${STOP_REQUESTED}" == "1" ]] && exit 0
    HOSTAPD_LAUNCHING="1"
    if [[ -n "${STDBUF_BIN}" ]]; then
      "${STDBUF_BIN}" -oL -eL "${HOSTAPD_BIN}" "${HOSTAPD_CONF}" >&"${HOSTAPD_WR_FD}" 2>&1 {HOSTAPD_RD_FD}<&- &
    else
      "${HOSTAPD_BIN}" "${HOSTAPD_CONF}" >&"${HOSTAPD_WR_FD}" 2>&1 {HOSTAPD_RD_FD}<&- &
    fi
    HOSTAPD_PID=$!
    HOSTAPD_LAUNCHING="0"
    exec {HOSTAPD_WR_FD}>&-
    if [[ "${STOP_REQUESTED}" == "1" ]]; then
      kill "${HOSTAPD_PID}" 2>/dev/null || true
      exit 0
    fi

    while IFS= read -r line <&"${HOSTAPD_RD_FD}"; do
      printf '%s\n' "${line}"
      if [[ "${NOTIFIED_READY}" == "0" && "${line}" == *"${AP_IFACE}: AP-ENABLED"* ]]; then
        if "${IP_BIN}" -4 -o addr show dev "${AP_IFACE}" 2>/dev/null | grep -qF " ${AP_IP_ONLY}/"; then
          NOTIFIED_READY="1"
          if [[ -n "${NOTIFY_SOCKET:-}" && -n "${NOTIFY_BIN}" ]]; then
            "${NOTIFY_BIN}" --ready --status="Hosting WPA2 AP on ${AP_IFACE} (${AP_CIDR})" || true
          fi
        fi
      fi
    done
    exec {HOSTAPD_RD_FD}<&-

    RC=0
    wait "${HOSTAPD_PID}" || RC=$?
    HOSTAPD_PID=""
    if [[ "${STOP_REQUESTED}" == "1" ]]; then
      exit 0
    fi
    if [[ "${NOTIFIED_READY}" == "0" && "${RC}" -eq 0 ]]; then
      exit 1
    fi
    exit "${RC}"
    ;;
  *)
    echo "Usage: $0 {start|stop} ..." >&2
    exit 2
    ;;
esac
