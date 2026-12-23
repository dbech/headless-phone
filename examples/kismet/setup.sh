#!/usr/bin/env bash
# Deploy upstream Kismet (official Debian trixie arm64 APT) on headless-phone
# as a wireless RF / MAC observer and defensive WIDS:
#   - Zero-transmit passive sources auto-detected when attached:
#       * External USB-C OTG Wi-Fi adapters (wlx*; onboard wlan0 is protected)
#       * External USB-C RTL-SDR dongles (rtl433 / rtladsb)
#   - Self-contained internal-hardware portable mode (--portable):
#       * Broadcasts a local WPA2 hotspot on virtual ap0 (10.42.0.1/24) via
#         kismet-ap.service (hostapd + isolated dnsmasq) for the Kismet Web UI
#       * Scans nearby Wi-Fi APs on internal wlan0 via iw scan -> Kismet Wi-Fi
#         Scanning Mode API (kismet-wifi-scan.service, least-privilege scanreport token)
#       * Enables onboard Bluetooth 5.2 / BLE discovery on internal hci0
#       * Pre-provisions strong random Kismet admin credentials before binding Web UI
#   - Onboard GNSS geo-tagging (kismet-gnss.service via gnss-ctl: Pixel BCM47765 & Qualcomm QMI LOC)
#   - Hardware companion (kismet-companion.service + kismet-tui) for pdx223 RGB LED,
#     physical buttons, SSH/serial TUI, and auto-detected /dev/fb0 or DRM KMS displays
#
# Usage:
#   sudo bash examples/kismet/setup.sh [options]
#   sudo bash examples/kismet/setup.sh --portable [options]
#   sudo bash examples/kismet/setup.sh --teardown
#
# Options:
#   --portable          Self-contained internal-hardware bundle: enables --ap-mode,
#                       --wifi-scan, and --enable-bluetooth (broadcasts WPA2 hotspot
#                       for Web UI + collects internal Wi-Fi APs & Bluetooth)
#   --ap-mode           Broadcast a local WPA2 hotspot on virtual ap0 (10.42.0.1) for Web UI
#   --ap-ssid NAME      Hotspot SSID (default: headless-kismet-<codename>)
#   --ap-passphrase-file PATH
#                       Read hotspot WPA2 passphrase (8..63 chars) from a file or '-' for stdin
#                       (default: auto-generated in /etc/headless-kismet/hotspot.creds)
#   --ap-channel N      2.4 GHz hotspot channel 1..11 (default: 6)
#   --ap-country CC     2-letter regulatory country code (default: US)
#   --ap-iface IFACE    Virtual AP interface name (default: ap0)
#   --ap-base-iface IF  Base internal Wi-Fi interface for creating AP VIF (default: wlan0)
#   --ap-ip IP          Hotspot IPv4 address (default: 10.42.0.1)
#   --wifi-scan         Feed internal `iw dev <iface> scan` AP results into Kismet Scanning Mode
#   --scan-iface IFACE  Managed Wi-Fi interface to scan (default: wlan0)
#   --scan-interval N   Wi-Fi AP scan interval in seconds (default: 15)
#   --bind-address IP   Kismet Web UI bind address (default: 127.0.0.1, or 0.0.0.0 with --ap-mode)
#   --port N            Kismet Web UI / REST API port (default: 2501)
#   --wifi-iface IFACE  Explicit monitor-mode Wi-Fi capture iface (repeatable; auto-detects USB wlx*)
#   --no-wifi           Do not configure monitor-mode Wi-Fi capture sources
#   --allow-mgmt-wifi   Allow claiming onboard management wlan0 for monitor mode
#   --enable-bluetooth  Opt in to active Linux HCI Bluetooth/BLE discovery on detected hci* devices
#   --bt-iface IFACE    Explicit Bluetooth HCI interface (repeatable; implies active HCI discovery)
#   --no-bluetooth      Explicitly disable Bluetooth capture sources (default unless --portable)
#   --sdr-mode MODE     RTL-SDR capture mode: auto (default), off, rtl433, or rtladsb
#   --gps-mode MODE     GPS source: auto (default: onboard GNSS via gnss-ctl if ready, else off),
#                       off, gnss, pixel-gnss (alias), or gpsd
#   --gnss-port N       Loopback TCP port for onboard GNSS NMEA bridge (default: 10110)
#   --user NAME         Non-root service user that owns Kismet logs & runs kismet.service (default: kismet)
#   --operator-user NAME
#                       Interactive non-root SSH user granted kismet-group access for kismet-tui
#                       (also read from HEADLESS_OPERATOR_USER; default: SUDO_USER or non-factory sudo user)
#   --no-companion      Do not install/enable kismet-companion.service (RGB LED, buttons, display)
#   --no-led            Disable RGB status LED output in kismet-companion.service
#   --no-buttons        Disable physical button listener in kismet-companion.service
#   --no-display        Disable /dev/fb0 and DRM KMS display output in kismet-companion.service
#   --skip-apt          Skip adding Kismet APT repo and installing packages (use already-installed kismet)
#   --force-config      Overwrite existing /etc/kismet/kismet_site.conf
#   --teardown          Stop/disable Kismet services and remove headless-phone companion files
#   -h, --help          Show this help text

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_LIB="/usr/local/lib/headless-kismet"
STATE_DIR="/var/lib/headless-kismet"
DAEMON_CRED_DIR="/etc/headless-kismet"
KISMET_MAIN_CONF="/etc/kismet/kismet.conf"
SITE_CONF="/etc/kismet/kismet_site.conf"
KISMET_DROPIN_DIR="/etc/systemd/system/kismet.service.d"
KISMET_DROPIN="${KISMET_DROPIN_DIR}/headless-phone.conf"
KISMET_FALLBACK_UNIT="/etc/systemd/system/kismet.service"
KISMET_FALLBACK_MARKER="# Managed by headless-phone examples/kismet/setup.sh"

PORTABLE_MODE="0"
AP_MODE="0"
AP_SSID=""
AP_PASSPHRASE_FILE=""
AP_PASSPHRASE=""
AP_CHANNEL="6"
AP_COUNTRY="US"
AP_IFACE="ap0"
AP_IFACE_EXPLICIT="0"
AP_BASE_IFACE="wlan0"
AP_IP="10.42.0.1"
WIFI_SCAN="0"
SCAN_IFACE="wlan0"
SCAN_INTERVAL="15"

BIND_ADDRESS="127.0.0.1"
HAS_BIND_FLAG="0"
PORT="2501"
WIFI_IFACES=()
NO_WIFI="0"
ALLOW_MGMT_WIFI="0"
ENABLE_BLUETOOTH="0"
BT_IFACES=()
NO_BLUETOOTH="0"
SDR_MODE="auto"
GPS_MODE="auto"
GNSS_PORT="10110"
KISMET_USER=""
KISMET_USER_EXPLICIT="0"
OPERATOR_USER_ARG="${HEADLESS_OPERATOR_USER:-}"
ENABLE_COMPANION="1"
NO_LED="0"
NO_BUTTONS="0"
NO_DISPLAY="0"
SKIP_APT="0"
FORCE_CONFIG="0"
DO_TEARDOWN="0"
HAS_CONFIG_OVERRIDE_FLAG="0"

usage() {
  sed -n '2,63p' "$0" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --portable)
      PORTABLE_MODE="1"
      AP_MODE="1"
      WIFI_SCAN="1"
      ENABLE_BLUETOOTH="1"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift
      ;;
    --ap-mode)
      AP_MODE="1"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift
      ;;
    --ap-ssid)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      AP_SSID="$2"
      shift 2
      ;;
    --ap-passphrase-file)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a file path (or '-' for stdin)" >&2; exit 2; }
      AP_PASSPHRASE_FILE="$2"
      shift 2
      ;;
    --ap-passphrase|--ap-passphrase=*)
      echo "ERROR: --ap-passphrase is not supported because CLI arguments are exposed in process listings; use --ap-passphrase-file PATH (or '-' for stdin)." >&2
      exit 2
      ;;
    --ap-channel)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      AP_CHANNEL="$2"
      shift 2
      ;;
    --ap-country)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      AP_COUNTRY="$2"
      shift 2
      ;;
    --ap-iface)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      AP_IFACE="$2"
      AP_IFACE_EXPLICIT="1"
      shift 2
      ;;
    --ap-base-iface)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      AP_BASE_IFACE="$2"
      shift 2
      ;;
    --ap-ip)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      AP_IP="$2"
      shift 2
      ;;
    --wifi-scan)
      WIFI_SCAN="1"
      shift
      ;;
    --scan-iface)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      SCAN_IFACE="$2"
      shift 2
      ;;
    --scan-interval)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      SCAN_INTERVAL="$2"
      shift 2
      ;;
    --bind-address)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      BIND_ADDRESS="$2"
      HAS_BIND_FLAG="1"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      PORT="$2"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift 2
      ;;
    --wifi-iface)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      WIFI_IFACES+=("$2")
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift 2
      ;;
    --no-wifi)
      NO_WIFI="1"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift
      ;;
    --allow-mgmt-wifi)
      ALLOW_MGMT_WIFI="1"
      shift
      ;;
    --enable-bluetooth)
      ENABLE_BLUETOOTH="1"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift
      ;;
    --bt-iface)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      BT_IFACES+=("$2")
      ENABLE_BLUETOOTH="1"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift 2
      ;;
    --no-bluetooth)
      NO_BLUETOOTH="1"
      ENABLE_BLUETOOTH="0"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift
      ;;
    --sdr-mode)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      SDR_MODE="$2"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift 2
      ;;
    --gps-mode)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      GPS_MODE="$2"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift 2
      ;;
    --gnss-port)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      GNSS_PORT="$2"
      HAS_CONFIG_OVERRIDE_FLAG="1"
      shift 2
      ;;
    --user)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      KISMET_USER="$2"
      KISMET_USER_EXPLICIT="1"
      shift 2
      ;;
    --operator-user)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
      OPERATOR_USER_ARG="$2"
      shift 2
      ;;
    --no-companion)
      ENABLE_COMPANION="0"
      shift
      ;;
    --no-led)
      NO_LED="1"
      shift
      ;;
    --no-buttons)
      NO_BUTTONS="1"
      shift
      ;;
    --no-display)
      NO_DISPLAY="1"
      shift
      ;;
    --skip-apt)
      SKIP_APT="1"
      shift
      ;;
    --force-config)
      FORCE_CONFIG="1"
      shift
      ;;
    --teardown)
      DO_TEARDOWN="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: ${1%%=*}" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: please run as root with sudo (e.g. sudo bash $0 ...)" >&2
  exit 1
fi

if ! [[ "${PORT}" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "ERROR: --port must be an integer in 1..65535 (got '${PORT}')" >&2
  exit 2
fi
if ! [[ "${GNSS_PORT}" =~ ^[0-9]+$ ]] || (( GNSS_PORT < 1 || GNSS_PORT > 65535 )); then
  echo "ERROR: --gnss-port must be an integer in 1..65535 (got '${GNSS_PORT}')" >&2
  exit 2
fi
if ! [[ "${AP_CHANNEL}" =~ ^[0-9]+$ ]] || (( AP_CHANNEL < 1 || AP_CHANNEL > 11 )); then
  echo "ERROR: --ap-channel must be 1..11 (got '${AP_CHANNEL}')" >&2
  exit 2
fi
if ! [[ "${SCAN_INTERVAL}" =~ ^[0-9]+$ ]] || (( SCAN_INTERVAL < 5 || SCAN_INTERVAL > 3600 )); then
  echo "ERROR: --scan-interval must be 5..3600 seconds (got '${SCAN_INTERVAL}')" >&2
  exit 2
fi
for if_check in "${AP_IFACE}" "${AP_BASE_IFACE}" "${SCAN_IFACE}"; do
  if ! [[ "${if_check}" =~ ^[A-Za-z0-9_.:-]{1,15}$ ]]; then
    echo "ERROR: invalid interface name '${if_check}' (must be 1..15 chars)" >&2
    exit 2
  fi
done
if [[ "${AP_MODE}" == "1" && "${AP_IFACE}" == "${AP_BASE_IFACE}" ]]; then
  echo "ERROR: --ap-iface ('${AP_IFACE}') must differ from --ap-base-iface ('${AP_BASE_IFACE}')" >&2
  exit 2
fi
case "${SDR_MODE}" in
  off|auto|rtl433|rtladsb) ;;
  *) echo "ERROR: --sdr-mode must be off, auto, rtl433, or rtladsb (got '${SDR_MODE}')" >&2; exit 2 ;;
esac
case "${GPS_MODE}" in
  auto|off|gnss|pixel-gnss|gpsd) ;;
  *) echo "ERROR: --gps-mode must be auto, off, gnss, pixel-gnss, or gpsd (got '${GPS_MODE}')" >&2; exit 2 ;;
esac

if [[ "${DO_TEARDOWN}" == "1" ]]; then
  echo "=== Tearing down headless-phone Kismet services ==="
  systemctl disable --now kismet-wifi-scan.service 2>/dev/null || true
  systemctl disable --now kismet-companion.service 2>/dev/null || true
  systemctl disable --now kismet-gnss.service 2>/dev/null || true
  systemctl disable --now kismet.service 2>/dev/null || true
  systemctl disable --now kismet-ap.service 2>/dev/null || true
  if [[ -x "${INSTALL_LIB}/ap-hotspot.sh" && -f /run/headless-kismet/ap.iface && ! -L /run/headless-kismet/ap.iface ]]; then
    RECORDED_AP_IFACE="$(awk -F= '$1=="iface"{print $2; exit}' /run/headless-kismet/ap.iface 2>/dev/null || true)"
    if [[ -n "${RECORDED_AP_IFACE}" ]]; then
      "${INSTALL_LIB}/ap-hotspot.sh" stop "${RECORDED_AP_IFACE}" 2>/dev/null || true
    fi
  fi
  rm -f /etc/systemd/system/kismet-wifi-scan.service
  rm -f /etc/systemd/system/kismet-companion.service
  rm -f /etc/systemd/system/kismet-gnss.service
  rm -f /etc/systemd/system/kismet-ap.service
  rm -f "${KISMET_DROPIN}"
  rmdir "${KISMET_DROPIN_DIR}" 2>/dev/null || true
  if [[ -f "${KISMET_FALLBACK_UNIT}" ]] && grep -qF "${KISMET_FALLBACK_MARKER}" "${KISMET_FALLBACK_UNIT}"; then
    rm -f "${KISMET_FALLBACK_UNIT}"
  fi
  rm -f /usr/local/bin/kismet-tui
  rm -rf "${INSTALL_LIB}"
  systemctl daemon-reload
  echo "Removed systemd units and companion helpers."
  echo "Preserved ${SITE_CONF}, ${DAEMON_CRED_DIR}, and ${STATE_DIR} (remove manually if no longer needed)."
  exit 0
fi

# When AP mode is requested without an explicit --bind-address, bind 0.0.0.0
# (paired with pre-provisioned random admin credentials below so there is never
# an unauthenticated first-boot enrollment window).
if [[ "${AP_MODE}" == "1" && "${HAS_BIND_FLAG}" == "0" ]]; then
  BIND_ADDRESS="0.0.0.0"
fi

# Reject conflicting CLI config flags when preserving an existing site config.
if [[ -f "${SITE_CONF}" && "${FORCE_CONFIG}" == "0" && "${HAS_CONFIG_OVERRIDE_FLAG}" == "1" ]]; then
  echo "ERROR: ${SITE_CONF} already exists; pass --force-config to apply new config flags (or omit config flags to keep the existing config)." >&2
  exit 2
fi

# Default to a dedicated unprivileged 'kismet' service account instead of a passwordless-sudo admin user.
if [[ -z "${KISMET_USER}" ]]; then
  KISMET_USER="kismet"
fi

if ! [[ "${KISMET_USER}" =~ ^[A-Za-z_][A-Za-z0-9_.-]{0,31}$ ]]; then
  echo "ERROR: invalid --user name '${KISMET_USER}'" >&2
  exit 2
fi
if ! id "${KISMET_USER}" >/dev/null 2>&1; then
  USERADD_ARGS=(--system --home-dir "${STATE_DIR}" --shell /usr/sbin/nologin)
  # Kismet capture packages (e.g. kismet-capture-linux-wifi) pre-create the 'kismet' group
  # without creating a user; attach to it explicitly when present so useradd does not exit 9.
  if getent group "${KISMET_USER}" >/dev/null 2>&1; then
    USERADD_ARGS+=(-g "${KISMET_USER}")
  fi
  useradd "${USERADD_ARGS[@]}" "${KISMET_USER}"
fi

if [[ "$(id -u "${KISMET_USER}")" -eq 0 || "$(id -g "${KISMET_USER}")" -eq 0 ]]; then
  echo "ERROR: --user must be a non-root account (UID 0 / primary GID 0 are not permitted for kismet.service)" >&2
  exit 2
fi
if id -nG "${KISMET_USER}" 2>/dev/null | grep -qw sudo; then
  if [[ "${KISMET_USER_EXPLICIT}" != "1" || "${KISMET_USER}" == "kismet" ]]; then
    echo "ERROR: kismet.service user '${KISMET_USER}' belongs to the 'sudo' group; remove 'kismet' from 'sudo' or pass an explicit unprivileged '--user <name>'" >&2
    exit 2
  fi
  echo "WARN: kismet.service user '${KISMET_USER}' belongs to the 'sudo' group; consider using dedicated '--user kismet'" >&2
fi

if [[ -n "${OPERATOR_USER_ARG}" ]]; then
  if ! [[ "${OPERATOR_USER_ARG}" =~ ^[A-Za-z_][A-Za-z0-9_.-]{0,31}$ ]]; then
    echo "ERROR: invalid operator user name '${OPERATOR_USER_ARG}'" >&2
    exit 2
  fi
  if [[ "${OPERATOR_USER_ARG}" == "root" ]] || ! id "${OPERATOR_USER_ARG}" >/dev/null 2>&1 || [[ "$(id -u "${OPERATOR_USER_ARG}")" -eq 0 ]]; then
    echo "ERROR: operator user '${OPERATOR_USER_ARG}' must be an existing non-root account" >&2
    exit 2
  fi
fi

if [[ "${SKIP_APT}" == "0" ]]; then
  echo "=== Installing upstream Kismet from official kismetwireless.net APT repo ==="
  DISTRO_CODENAME="trixie"
  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    source /etc/os-release
    if [[ -n "${VERSION_CODENAME:-}" ]]; then
      DISTRO_CODENAME="${VERSION_CODENAME}"
    fi
  fi

  HAS_RTLSDR="0"
  if [[ "${SDR_MODE}" == "rtl433" || "${SDR_MODE}" == "auto" ]]; then
    if python3 "${SCRIPT_DIR}/kismet_config.py" detect --json | python3 -c 'import json, sys; sys.exit(0 if json.load(sys.stdin)["rtlsdr_devices"] else 1)'; then
      HAS_RTLSDR="1"
    fi
  fi

  APT_OPTS=(
    -o DPkg::Lock::Timeout=60
    -o Acquire::http::Timeout=30
    -o Acquire::https::Timeout=30
    -o Acquire::Retries=3
  )
  export DEBIAN_FRONTEND=noninteractive

  # Pre-seed the official Debian trixie kismet-capture-common debconf templates before
  # any interrupted-dpkg repair or apt-get install so recovery stays non-interactive
  # (device-access is a select template with choices 'udev' and 'suid').
  debconf-set-selections <<EOF || true
kismet-capture-common kismet-common/install-setuid boolean true
kismet-capture-common kismet-common/device-access select udev
EOF

  if [[ -n "$(find /var/lib/dpkg/updates -maxdepth 1 -type f -name '[0-9]*' 2>/dev/null || true)" ]] || [[ -n "$(dpkg --audit 2>/dev/null || true)" ]]; then
    echo "=== Repairing interrupted dpkg transaction before APT install ==="
    DPKG_ERR=""
    for _ in $(seq 1 12); do
      if DPKG_ERR="$(dpkg --configure -a --force-confold 2>&1)"; then
        break
      fi
      if [[ "${DPKG_ERR}" == *"lock"* ]]; then
        sleep 5
        continue
      fi
      echo "${DPKG_ERR}" >&2
      break
    done
    if [[ -n "$(find /var/lib/dpkg/updates -maxdepth 1 -type f -name '[0-9]*' 2>/dev/null || true)" ]]; then
      echo "ERROR: interrupted dpkg journal could not be replayed; run 'sudo dpkg --configure -a && sudo apt-get -f install' and retry." >&2
      exit 1
    fi
    if ! apt-get "${APT_OPTS[@]}" -f install -y; then
      echo "ERROR: could not repair broken APT/dpkg state; run 'sudo dpkg --configure -a && sudo apt-get -f install' and retry." >&2
      exit 1
    fi
  fi

  apt-get "${APT_OPTS[@]}" update -qq
  apt-get "${APT_OPTS[@]}" install -y --no-install-recommends ca-certificates curl gnupg iw sqlite3

  KEYRING="/usr/share/keyrings/kismet-archive-keyring.gpg"
  TMP_KEY="$(mktemp)"
  trap 'rm -f "${TMP_KEY}"' EXIT
  curl -fsSL --retry 3 --connect-timeout 10 --max-time 60 https://www.kismetwireless.net/repos/kismet-release.gpg.key | gpg --dearmor > "${TMP_KEY}"
  install -m 0644 "${TMP_KEY}" "${KEYRING}"
  rm -f "${TMP_KEY}"
  trap - EXIT

  cat > /etc/apt/sources.list.d/kismet.list <<EOF
deb [signed-by=${KEYRING}] https://www.kismetwireless.net/repos/apt/release/${DISTRO_CODENAME} ${DISTRO_CODENAME} main
EOF

  apt-get "${APT_OPTS[@]}" update -qq
  PKGS=(kismet)
  if [[ "${SDR_MODE}" == "rtl433" || ( "${SDR_MODE}" == "auto" && "${HAS_RTLSDR}" == "1" ) ]]; then
    PKGS+=(rtl-433)
  fi
  if [[ "${AP_MODE}" == "1" ]]; then
    # Use dnsmasq-base (binary only) so no system-wide dnsmasq.service fights systemd-resolved.
    PKGS+=(hostapd dnsmasq-base)
  fi
  apt-get "${APT_OPTS[@]}" install -y "${PKGS[@]}"
  if [[ "${AP_MODE}" == "1" ]]; then
    systemctl disable --now hostapd.service 2>/dev/null || true
  fi
fi

if ! command -v kismet >/dev/null 2>&1; then
  echo "ERROR: 'kismet' binary not found in PATH (re-run without --skip-apt to install it)" >&2
  exit 1
fi

if [[ "${AP_MODE}" == "1" ]]; then
  for req_bin in hostapd dnsmasq; do
    if ! command -v "${req_bin}" >/dev/null 2>&1 && [[ ! -x "/usr/sbin/${req_bin}" && ! -x "/sbin/${req_bin}" ]]; then
      echo "ERROR: '${req_bin}' binary not found (re-run without --skip-apt or install hostapd + dnsmasq-base)" >&2
      exit 1
    fi
  done
fi

for grp in kismet plugdev; do
  if getent group "${grp}" >/dev/null 2>&1; then
    usermod -aG "${grp}" "${KISMET_USER}"
  fi
done

# Verify capture helper permissions on existing installations where debconf already ran.
for helper in /usr/bin/kismet_cap_linux_wifi /usr/bin/kismet_cap_linux_bluetooth; do
  if [[ -e "${helper}" ]] && ! su -s /bin/sh "${KISMET_USER}" -c "test -x '${helper}'" 2>/dev/null; then
    echo "WARN: ${KISMET_USER} cannot execute ${helper}; run 'sudo dpkg-reconfigure kismet-capture-common' and add '${KISMET_USER}' to the kismet group." >&2
  fi
done

_bt_has_onboard_uart_hci() {
  local hci_dir dev_path
  for hci_dir in /sys/class/bluetooth/hci[0-9]*; do
    [[ -d "${hci_dir}" ]] || continue
    dev_path="$(readlink -f "${hci_dir}/device" 2>/dev/null || true)"
    case "${dev_path}" in
      */tty/tty*|*/serial/*) return 0 ;;
    esac
  done
  return 1
}

_bt_ifaces_all_present() {
  local req
  for req in "${BT_IFACES[@]}"; do
    [[ -d "/sys/class/bluetooth/${req}" ]] || return 1
  done
  return 0
}

# On Pixel GS101/Tensor G5, bring up onboard UART Bluetooth via bt-init.service if opted in.
if [[ "${ENABLE_BLUETOOTH}" == "1" && "${NO_BLUETOOTH}" == "0" ]]; then
  _bt_need_init="0"
  if [[ "${#BT_IFACES[@]}" -gt 0 ]]; then
    if ! _bt_ifaces_all_present && ! _bt_has_onboard_uart_hci; then
      _bt_need_init="1"
    fi
  elif ! _bt_has_onboard_uart_hci; then
    _bt_need_init="1"
  fi
  if [[ "${_bt_need_init}" == "1" ]] \
    && systemctl list-unit-files bt-init.service >/dev/null 2>&1 \
    && [[ -e /vendor/firmware/brcm/BCM.hcd || -e /vendor/firmware/brcm/BTFW_B.hcd ]]; then
    echo "=== Bringing up onboard Bluetooth (bt-init.service) ==="
    if ! systemctl enable --now bt-init.service; then
      echo "WARN: failed to start bt-init.service; continuing with available Bluetooth interfaces" >&2
    else
      # Broadcom UART FastDownload (BCM.hcd at 3 Mbps) takes ~1.7-2.5s before hciN registers.
      _bt_ready="0"
      _bt_failed="0"
      for _bt_wait in $(seq 1 20); do
        if [[ "${#BT_IFACES[@]}" -gt 0 ]]; then
          if _bt_ifaces_all_present; then
            _bt_ready="1"
            break
          fi
        elif _bt_has_onboard_uart_hci; then
          _bt_ready="1"
          break
        fi
        if systemctl is-failed --quiet bt-init.service; then
          echo "WARN: bt-init.service failed during Bluetooth bring-up; continuing with available interfaces" >&2
          _bt_failed="1"
          break
        fi
        sleep 0.5
      done
      if [[ "${_bt_ready}" != "1" && "${_bt_failed}" != "1" ]]; then
        if [[ "${#BT_IFACES[@]}" -gt 0 ]]; then
          echo "WARN: timed out waiting for requested Bluetooth interface(s) (${BT_IFACES[*]}); continuing with available interfaces" >&2
        else
          echo "WARN: timed out waiting for onboard Bluetooth HCI attachment via bt-init.service; continuing with available interfaces" >&2
        fi
      fi
    fi
  fi
fi

echo "=== Installing headless-phone Kismet helper scripts ==="
install -d -m 0755 "${INSTALL_LIB}"
install -m 0755 "${SCRIPT_DIR}/kismet_config.py" "${INSTALL_LIB}/kismet_config.py"
install -m 0755 "${SCRIPT_DIR}/gnss-nmea-bridge.py" "${INSTALL_LIB}/gnss-nmea-bridge.py"
install -m 0755 "${SCRIPT_DIR}/kismet-hw-companion.py" "${INSTALL_LIB}/kismet-hw-companion.py"
install -m 0755 "${SCRIPT_DIR}/wifi-scan-bridge.py" "${INSTALL_LIB}/wifi-scan-bridge.py"
install -m 0755 "${SCRIPT_DIR}/ap-hotspot.sh" "${INSTALL_LIB}/ap-hotspot.sh"

KISMET_GROUP="$(getent group kismet >/dev/null 2>&1 && echo kismet || id -gn "${KISMET_USER}")"
for state_path in "${STATE_DIR}" "${STATE_DIR}/logs" "${STATE_DIR}/.kismet"; do
  if [[ -L "${state_path}" ]]; then
    echo "ERROR: refusing symlink at ${state_path}" >&2
    exit 1
  fi
done
install -d -m 0750 "${STATE_DIR}" "${STATE_DIR}/logs"
install -d -m 0700 "${STATE_DIR}/.kismet"
chown -R -P "${KISMET_USER}:${KISMET_GROUP}" "${STATE_DIR}"
chmod 0750 "${STATE_DIR}" "${STATE_DIR}/logs"
chmod 0700 "${STATE_DIR}/.kismet"

# Resolve the interactive SSH operator account (never the nologin service account) and
# grant it read-only group access to ${STATE_DIR}/logs so `kismet-tui` works without sudo
# while ${STATE_DIR}/.kismet (httpd credentials) stays 0700 to ${KISMET_USER}.
OPERATOR_USER=""
OPERATOR_GRANT_USERS=()
if [[ -n "${OPERATOR_USER_ARG}" ]]; then
  OPERATOR_USER="${OPERATOR_USER_ARG}"
  if [[ "${OPERATOR_USER}" != "${KISMET_USER}" ]]; then
    OPERATOR_GRANT_USERS+=("${OPERATOR_USER}")
  fi
elif [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" && "${SUDO_USER}" != "${KISMET_USER}" ]] && id "${SUDO_USER}" >/dev/null 2>&1 && [[ "$(id -u "${SUDO_USER}")" -ne 0 ]]; then
  OPERATOR_USER="${SUDO_USER}"
  OPERATOR_GRANT_USERS+=("${OPERATOR_USER}")
else
  _factory_user="admin"
  if [[ -r /etc/headless-phone/factory-user ]]; then
    _fraw="$(tr -d '[:space:]' < /etc/headless-phone/factory-user)"
    if [[ -n "${_fraw}" ]]; then
      _factory_user="${_fraw}"
    fi
  fi
  _fallback_factory_sudo=""
  if getent group sudo >/dev/null 2>&1; then
    IFS=',' read -r -a _sudo_members <<< "$(getent group sudo | awk -F: '{print $4}')"
    for _cand in "${_sudo_members[@]}"; do
      [[ -n "${_cand}" && "${_cand}" != "root" && "${_cand}" != "${KISMET_USER}" ]] || continue
      if id "${_cand}" >/dev/null 2>&1 && [[ "$(id -u "${_cand}")" -ne 0 ]]; then
        _cand_shell="$(getent passwd "${_cand}" | awk -F: '{print $7}')"
        if [[ "${_cand_shell}" != */nologin && "${_cand_shell}" != */false ]]; then
          OPERATOR_GRANT_USERS+=("${_cand}")
          if [[ "${_cand}" != "${_factory_user}" ]]; then
            if [[ -z "${OPERATOR_USER}" ]]; then
              OPERATOR_USER="${_cand}"
            fi
          elif [[ -z "${_fallback_factory_sudo}" ]]; then
            _fallback_factory_sudo="${_cand}"
          fi
        fi
      fi
    done
  fi
  if [[ -z "${OPERATOR_USER}" && -n "${_fallback_factory_sudo}" ]]; then
    OPERATOR_USER="${_fallback_factory_sudo}"
  fi
  if [[ -z "${OPERATOR_USER}" && "${_factory_user}" != "root" && "${_factory_user}" != "${KISMET_USER}" ]] && id "${_factory_user}" >/dev/null 2>&1 && [[ "$(id -u "${_factory_user}")" -ne 0 ]]; then
    OPERATOR_USER="${_factory_user}"
    OPERATOR_GRANT_USERS+=("${OPERATOR_USER}")
  fi
  for _legacy_user in admin pixel; do
    if [[ -z "${OPERATOR_USER}" && "${KISMET_USER}" != "${_legacy_user}" ]] && id "${_legacy_user}" >/dev/null 2>&1 && [[ "$(id -u "${_legacy_user}")" -ne 0 ]]; then
      OPERATOR_USER="${_legacy_user}"
      OPERATOR_GRANT_USERS+=("${OPERATOR_USER}")
    fi
  done
fi
if [[ "${#OPERATOR_GRANT_USERS[@]}" -gt 0 ]]; then
  if [[ "${KISMET_GROUP}" == "kismet" ]] && getent group kismet >/dev/null 2>&1; then
    for _op_user in "${OPERATOR_GRANT_USERS[@]}"; do
      if ! usermod -aG kismet "${_op_user}"; then
        echo "WARN: failed to add '${_op_user}' to group 'kismet'; 'kismet-tui' may require sudo" >&2
      fi
    done
  else
    echo "WARN: Kismet logs use group '${KISMET_GROUP}' (no dedicated 'kismet' group); skipping automatic group grant — run 'sudo kismet-tui' for unprivileged access" >&2
  fi
fi

# Root-only credential & hotspot config directory (outside service-user tree).
install -d -m 0700 -o root -g root "${DAEMON_CRED_DIR}"
ADMIN_CREDS="${DAEMON_CRED_DIR}/admin.creds"
KISMET_HTTPD_USER_CONF="${STATE_DIR}/.kismet/kismet_httpd.conf"

echo "=== Detecting capture hardware ==="
DETECT_JSON="$(python3 "${INSTALL_LIB}/kismet_config.py" detect --json)"
python3 "${INSTALL_LIB}/kismet_config.py" detect
DEVICE_CODENAME="$(python3 -c 'import json, sys; print(json.load(sys.stdin)["device"]["codename"])' <<< "${DETECT_JSON}")"

# When an existing site config is being retained (no --force-config), preserve any
# previously configured auxiliary services (hotspot AP, internal Wi-Fi scanner)
# unless the caller explicitly reconfigures them or passes --force-config.
RETAIN_EXISTING_CONFIG="0"
if [[ -f "${SITE_CONF}" && "${FORCE_CONFIG}" != "1" ]]; then
  RETAIN_EXISTING_CONFIG="1"
fi

# Configure self-contained WPA2 hotspot AP if requested.
HOTSPOT_CREDS="${DAEMON_CRED_DIR}/hotspot.creds"
PRESERVED_EXISTING_AP="0"
if [[ "${AP_MODE}" == "1" ]]; then
  if [[ -z "${AP_SSID}" ]]; then
    AP_SSID="headless-kismet-${DEVICE_CODENAME}"
  fi
  if [[ -n "${AP_PASSPHRASE_FILE}" ]]; then
    if [[ "${AP_PASSPHRASE_FILE}" == "-" ]]; then
      IFS= read -r AP_PASSPHRASE || true
      AP_PASSPHRASE="${AP_PASSPHRASE%$'\r'}"
    else
      if [[ ! -f "${AP_PASSPHRASE_FILE}" || -L "${AP_PASSPHRASE_FILE}" ]]; then
        echo "ERROR: --ap-passphrase-file must be a regular non-symlink file: ${AP_PASSPHRASE_FILE}" >&2
        exit 2
      fi
      IFS= read -r AP_PASSPHRASE < "${AP_PASSPHRASE_FILE}" || true
      AP_PASSPHRASE="${AP_PASSPHRASE%$'\r'}"
    fi
    if [[ -z "${AP_PASSPHRASE}" ]]; then
      echo "ERROR: empty passphrase from --ap-passphrase-file ${AP_PASSPHRASE_FILE}" >&2
      exit 2
    fi
  else
    if [[ -f "${HOTSPOT_CREDS}" && ! -L "${HOTSPOT_CREDS}" ]]; then
      AP_PASSPHRASE="$(awk '/^passphrase=/{sub(/^passphrase=/, ""); print; exit}' "${HOTSPOT_CREDS}" || true)"
    fi
    if [[ -z "${AP_PASSPHRASE}" ]]; then
      AP_PASSPHRASE="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import kismet_config as k; print(k.generate_secret_passphrase(16))' "${INSTALL_LIB}")"
    fi
  fi
  echo "=== Configuring local WPA2 hotspot (${AP_SSID} on ${AP_IFACE} / ${AP_IP}) ==="
  umask 077
  TMP_HOTSPOT_CREDS="$(mktemp "${DAEMON_CRED_DIR}/.hotspot.creds.XXXXXX")"
  trap 'rm -f "${TMP_HOTSPOT_CREDS}"' EXIT
  cat > "${TMP_HOTSPOT_CREDS}" <<EOF
ssid=${AP_SSID}
passphrase=${AP_PASSPHRASE}
ap_ip=${AP_IP}
ap_iface=${AP_IFACE}
EOF
  chown root:root "${TMP_HOTSPOT_CREDS}"
  chmod 0600 "${TMP_HOTSPOT_CREDS}"
  umask 022
  AP_MAC="$(python3 "${INSTALL_LIB}/kismet_config.py" render-ap \
    --ap-iface "${AP_IFACE}" \
    --ssid "${AP_SSID}" \
    --passphrase-file "${TMP_HOTSPOT_CREDS}" \
    --channel "${AP_CHANNEL}" \
    --country "${AP_COUNTRY}" \
    --ap-ip "${AP_IP}" \
    --hostapd-out "${DAEMON_CRED_DIR}/hostapd.conf" \
    --dnsmasq-out "${DAEMON_CRED_DIR}/dnsmasq.conf")"
  mv -f "${TMP_HOTSPOT_CREDS}" "${HOTSPOT_CREDS}"
  trap - EXIT

  cat > /etc/systemd/system/kismet-ap.service <<EOF
[Unit]
Description=Kismet headless-phone Local WPA2 Hotspot (${AP_IFACE})
After=mount-vendor.service network.target
Before=kismet.service kismet-wifi-scan.service

[Service]
Type=notify
NotifyAccess=all
TimeoutStartSec=30s
ExecStart=${INSTALL_LIB}/ap-hotspot.sh start ${AP_BASE_IFACE} ${AP_IFACE} ${AP_MAC} ${AP_IP}/24 ${DAEMON_CRED_DIR}/hostapd.conf ${DAEMON_CRED_DIR}/dnsmasq.conf
ExecStopPost=${INSTALL_LIB}/ap-hotspot.sh stop ${AP_IFACE}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
elif [[ "${RETAIN_EXISTING_CONFIG}" == "1" && -f /etc/systemd/system/kismet-ap.service ]]; then
  PRESERVED_EXISTING_AP="1"
  echo "=== Preserving existing kismet-ap.service (pass --force-config to remove or --ap-mode to reconfigure) ==="
else
  systemctl disable --now kismet-ap.service 2>/dev/null || true
  rm -f /etc/systemd/system/kismet-ap.service
fi

RENDER_ARGS=(
  --bind-address "${BIND_ADDRESS}"
  --port "${PORT}"
  --log-dir "${STATE_DIR}/logs"
  --sdr-mode "${SDR_MODE}"
  --gps-mode "${GPS_MODE}"
  --gnss-port "${GNSS_PORT}"
)
if [[ "${NO_WIFI}" == "1" ]]; then
  RENDER_ARGS+=(--no-wifi)
else
  for iface in "${WIFI_IFACES[@]}"; do
    RENDER_ARGS+=(--wifi-iface "${iface}")
  done
  if [[ "${ALLOW_MGMT_WIFI}" == "1" ]]; then
    RENDER_ARGS+=(--allow-mgmt-wifi)
  fi
fi
if [[ "${NO_BLUETOOTH}" == "1" ]]; then
  RENDER_ARGS+=(--no-bluetooth)
elif [[ "${ENABLE_BLUETOOTH}" == "1" ]]; then
  if [[ "${#BT_IFACES[@]}" -gt 0 ]]; then
    for hci in "${BT_IFACES[@]}"; do
      RENDER_ARGS+=(--bt-iface "${hci}")
    done
  else
    RENDER_ARGS+=(--enable-bluetooth)
  fi
fi

RENDERED_SITE_CONF="0"
if [[ ! -f "${SITE_CONF}" || "${FORCE_CONFIG}" == "1" ]]; then
  echo "=== Rendering ${SITE_CONF} ==="
  python3 "${INSTALL_LIB}/kismet_config.py" render "${RENDER_ARGS[@]}" --output "${SITE_CONF}"
  RENDERED_SITE_CONF="1"
else
  echo "=== Preserving existing ${SITE_CONF} (pass --force-config to regenerate) ==="
fi

# Validate the full root-owned Kismet configuration tree that kismet.service actually loads
# (/etc/kismet/kismet.conf -> includes -> kismet_site.conf -> kismet_site.d -> any later overrides)
# so neither service-user files under ${STATE_DIR} nor later overrides can silently change bind/auth.
VALIDATE_TARGET="${SITE_CONF}"
if [[ -e "${KISMET_MAIN_CONF}" || -L "${KISMET_MAIN_CONF}" ]]; then
  VALIDATE_TARGET="${KISMET_MAIN_CONF}"
fi
VALIDATE_ARGS=("${VALIDATE_TARGET}" --strict-passive --json)
if [[ "${ALLOW_MGMT_WIFI}" == "1" ]]; then
  VALIDATE_ARGS+=(--allow-mgmt-wifi)
fi

VAL_RC=0
VAL_JSON="$(python3 "${INSTALL_LIB}/kismet_config.py" validate "${VALIDATE_ARGS[@]}")" || VAL_RC=$?
if [[ "${VAL_RC}" -ne 0 ]]; then
  python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(1)
for e in d.get("errors", []):
    print(f"ERROR: {e}", file=sys.stderr)
for w in d.get("warnings", []):
    print(f"WARN: {w}", file=sys.stderr)
' <<< "${VAL_JSON}" || printf '%s\n' "${VAL_JSON}" >&2
  exit "${VAL_RC}"
fi
readarray -t EFF_VALUES < <(
  python3 -c '
import json, sys
d = json.load(sys.stdin)
eff = d["effective"]
for w in d.get("warnings", []):
    print(f"WARN: {w}", file=sys.stderr)
print(eff["bind_address"])
print(eff["port"])
print(eff["log_dir"])
print(eff["gps_mode"])
print(eff["gnss_port"])
print("1" if eff.get("has_global_auth") else "0")
print(eff.get("httpd_auth_file", "%h/.kismet/kismet_httpd.conf"))
' <<< "${VAL_JSON}"
)
EFF_BIND="${EFF_VALUES[0]}"
EFF_PORT="${EFF_VALUES[1]}"
EFF_LOG_DIR="${EFF_VALUES[2]}"
EFF_GPS_MODE="${EFF_VALUES[3]}"
EFF_GNSS_PORT="${EFF_VALUES[4]}"
EFF_HAS_GLOBAL_AUTH="${EFF_VALUES[5]}"
EFF_HTTPD_AUTH_FILE="${EFF_VALUES[6]}"
if [[ "${HAS_BIND_FLAG}" == "1" || "${RENDERED_SITE_CONF}" == "1" ]]; then
  if [[ "${EFF_BIND}" != "${BIND_ADDRESS}" ]]; then
    echo "ERROR: effective httpd_bind_address '${EFF_BIND}' does not match requested '${BIND_ADDRESS}' (overridden by a drop-in or opt_override under /etc/kismet/). Remove or update the conflicting override." >&2
    exit 2
  fi
fi
if ! [[ "${EFF_LOG_DIR}" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
  echo "ERROR: unsafe log_prefix '${EFF_LOG_DIR}' in ${SITE_CONF}" >&2
  exit 2
fi

EFF_IS_LOOPBACK="0"
if [[ "${EFF_BIND}" == "127.0.0.1" || "${EFF_BIND}" == "localhost" || "${EFF_BIND}" == "::1" ]]; then
  EFF_IS_LOOPBACK="1"
fi

if [[ "${EFF_BIND}" == "0.0.0.0" || "${EFF_BIND}" == "127.0.0.1" || "${EFF_BIND}" == "localhost" ]]; then
  EFF_LOCAL_HOST="127.0.0.1"
elif [[ "${EFF_BIND}" == "::" || "${EFF_BIND}" == "::1" ]]; then
  EFF_LOCAL_HOST="[::1]"
elif [[ "${EFF_BIND}" == *:* ]]; then
  EFF_LOCAL_HOST="[${EFF_BIND}]"
else
  EFF_LOCAL_HOST="${EFF_BIND}"
fi
EFF_KISMET_URL="http://${EFF_LOCAL_HOST}:${EFF_PORT}"

# Verify or provision effective Kismet admin authentication AFTER reading effective
# bind/auth config so a non-loopback listener can never open unauthenticated enrollment.
# Always inspect/write ${STATE_DIR}/.kismet/ as ${KISMET_USER} (never as root).
RESOLVED_AUTH_FILE="${EFF_HTTPD_AUTH_FILE//%h/${STATE_DIR}}"
RESOLVED_AUTH_FILE="${RESOLVED_AUTH_FILE//%E/\/etc\/kismet}"
if [[ "${EFF_IS_LOOPBACK}" == "0" || "${AP_MODE}" == "1" || "${WIFI_SCAN}" == "1" ]]; then
  if [[ "${EFF_HAS_GLOBAL_AUTH}" != "1" ]]; then
    if [[ "${RESOLVED_AUTH_FILE}" == *"%"* || "${RESOLVED_AUTH_FILE}" == *".."* || "${RESOLVED_AUTH_FILE}" != /* ]]; then
      echo "ERROR: unsupported httpd_auth_file '${EFF_HTTPD_AUTH_FILE}' for non-loopback/managed setup" >&2
      exit 1
    fi
    if ! su -s /bin/sh "${KISMET_USER}" -c 'exec python3 "$1" check-auth "$2"' -- _ "${INSTALL_LIB}/kismet_config.py" "${RESOLVED_AUTH_FILE}" 2>/dev/null; then
      if [[ "${RESOLVED_AUTH_FILE}" == "${KISMET_HTTPD_USER_CONF}" ]]; then
        if ! python3 "${INSTALL_LIB}/kismet_config.py" check-auth "${ADMIN_CREDS}" 2>/dev/null; then
          GEN_ADMIN_PASS="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import kismet_config as k; print(k.generate_secret_passphrase(18))' "${INSTALL_LIB}")"
          umask 077
          cat > "${ADMIN_CREDS}" <<EOF
httpd_username=kismet
httpd_password=${GEN_ADMIN_PASS}
EOF
          chown root:root "${ADMIN_CREDS}"
          chmod 0600 "${ADMIN_CREDS}"
          umask 022
        fi
        su -s /bin/sh "${KISMET_USER}" -c 'umask 077 && rm -f -- "$1" && cat > "$1"' -- _ "${KISMET_HTTPD_USER_CONF}" < "${ADMIN_CREDS}"
        if ! su -s /bin/sh "${KISMET_USER}" -c 'exec python3 "$1" check-auth "$2"' -- _ "${INSTALL_LIB}/kismet_config.py" "${RESOLVED_AUTH_FILE}" 2>/dev/null; then
          echo "ERROR: failed to provision valid Kismet admin credentials at ${RESOLVED_AUTH_FILE}" >&2
          exit 1
        fi
      else
        echo "ERROR: effective bind ${EFF_BIND}:${EFF_PORT} requires configured Kismet admin credentials, but custom httpd_auth_file '${RESOLVED_AUTH_FILE}' is missing valid httpd_username/httpd_password." >&2
        exit 1
      fi
    fi
  fi
fi

# Install convenience TUI launcher with single-quoted literal paths.
printf -v Q_INSTALL_LIB '%q' "${INSTALL_LIB}"
printf -v Q_EFF_LOG_DIR '%q' "${EFF_LOG_DIR}"
printf -v Q_EFF_KISMET_URL '%q' "${EFF_KISMET_URL}"
cat > /usr/local/bin/kismet-tui <<EOF
#!/usr/bin/env bash
exec /usr/bin/python3 ${Q_INSTALL_LIB}/kismet-hw-companion.py \\
  --tui \\
  --kismet-url ${Q_EFF_KISMET_URL} \\
  --kismet-port '${EFF_PORT}' \\
  --log-dir ${Q_EFF_LOG_DIR} \\
  --api-key-file "\${XDG_CONFIG_HOME:-\${HOME}/.config}/headless-kismet/api.key" "\$@"
EOF
chmod 0755 /usr/local/bin/kismet-tui

# Configure onboard GNSS TCP bridge if selected in effective config.
if [[ "${EFF_GPS_MODE}" == "gnss" || "${EFF_GPS_MODE}" == "pixel-gnss" ]]; then
  echo "=== Configuring onboard GNSS NMEA bridge (kismet-gnss.service on 127.0.0.1:${EFF_GNSS_PORT}) ==="
  cat > /etc/systemd/system/kismet-gnss.service <<EOF
[Unit]
Description=Kismet Onboard GNSS NMEA 0183 TCP Bridge (gnss-ctl)
After=mount-vendor.service pd-mapper.service tqftpserv.service sony-qmi-compat.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${INSTALL_LIB}/gnss-nmea-bridge.py --bind 127.0.0.1 --port ${EFF_GNSS_PORT}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
else
  systemctl disable --now kismet-gnss.service 2>/dev/null || true
  rm -f /etc/systemd/system/kismet-gnss.service
fi

# Configure kismet.service with explicit --homedir, KillMode=control-group, and bounded stop timeout.
KISMET_BIN="$(command -v kismet)"
if [[ -f /lib/systemd/system/kismet.service || -f /usr/lib/systemd/system/kismet.service ]]; then
  install -d -m 0755 "${KISMET_DROPIN_DIR}"
  cat > "${KISMET_DROPIN}" <<EOF
[Unit]
After=network-online.target mount-vendor.service bt-init.service kismet-ap.service kismet-gnss.service
Wants=network-online.target

[Service]
User=${KISMET_USER}
Group=${KISMET_GROUP}
Environment=HOME=${STATE_DIR}
WorkingDirectory=${STATE_DIR}
ExecStart=
ExecStart=${KISMET_BIN} --no-ncurses --homedir ${STATE_DIR}
KillMode=control-group
TimeoutStopSec=15s
Restart=on-failure
RestartSec=3
EOF
else
  cat > "${KISMET_FALLBACK_UNIT}" <<EOF
${KISMET_FALLBACK_MARKER}
[Unit]
Description=Kismet RF Observer & WIDS
After=network-online.target mount-vendor.service bt-init.service kismet-ap.service kismet-gnss.service
Wants=network-online.target

[Service]
Type=simple
User=${KISMET_USER}
Group=${KISMET_GROUP}
Environment=HOME=${STATE_DIR}
WorkingDirectory=${STATE_DIR}
ExecStart=${KISMET_BIN} --no-ncurses --homedir ${STATE_DIR}
KillMode=control-group
TimeoutStopSec=15s
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
fi

# Configure internal Wi-Fi AP scanning bridge if requested.
SCAN_TOKEN_FILE="${DAEMON_CRED_DIR}/scanreport.key"
PRESERVED_EXISTING_WIFI_SCAN="0"
if [[ "${WIFI_SCAN}" == "1" ]]; then
  AP_IGNORE_ARG=""
  if [[ "${AP_MODE}" == "1" ]]; then
    AP_IGNORE_ARG=" --ap-iface ${AP_IFACE}"
  elif [[ "${PRESERVED_EXISTING_AP}" == "1" ]]; then
    RETAINED_AP_IFACE=""
    if [[ "${AP_IFACE_EXPLICIT}" == "1" ]]; then
      RETAINED_AP_IFACE="${AP_IFACE}"
    else
      if [[ -f /etc/systemd/system/kismet-ap.service && ! -L /etc/systemd/system/kismet-ap.service ]]; then
        RETAINED_AP_IFACE="$(awk '
          /^ExecStopPost=.*ap-hotspot\.sh[[:space:]]+stop[[:space:]]+/ {
            sub(/^.*ap-hotspot\.sh[[:space:]]+stop[[:space:]]+/, "");
            sub(/[[:space:]].*$/, "");
            print;
            exit;
          }
          /^ExecStart=.*ap-hotspot\.sh[[:space:]]+start[[:space:]]+/ {
            sub(/^.*ap-hotspot\.sh[[:space:]]+start[[:space:]]+[^[:space:]]+[[:space:]]+/, "");
            sub(/[[:space:]].*$/, "");
            print;
            exit;
          }
        ' /etc/systemd/system/kismet-ap.service || true)"
      fi
      if [[ ! "${RETAINED_AP_IFACE}" =~ ^[a-zA-Z0-9._-]{1,15}$ && -f "${HOTSPOT_CREDS}" && ! -L "${HOTSPOT_CREDS}" ]]; then
        RETAINED_AP_IFACE="$(awk '/^ap_iface=/{sub(/^ap_iface=/, ""); print; exit}' "${HOTSPOT_CREDS}" || true)"
      fi
      if [[ ! "${RETAINED_AP_IFACE}" =~ ^[a-zA-Z0-9._-]{1,15}$ ]]; then
        RETAINED_AP_IFACE="${AP_IFACE}"
      fi
    fi
    AP_IGNORE_ARG=" --ap-iface ${RETAINED_AP_IFACE}"
  fi
  NMEA_TCP_ARG=""
  WIFI_SCAN_AFTER="kismet.service kismet-ap.service mount-vendor.service"
  if [[ "${EFF_GPS_MODE}" == "gnss" || "${EFF_GPS_MODE}" == "pixel-gnss" ]]; then
    NMEA_TCP_ARG=" --nmea-tcp 127.0.0.1:${EFF_GNSS_PORT}"
    WIFI_SCAN_AFTER="kismet.service kismet-ap.service kismet-gnss.service mount-vendor.service"
  fi
  cat > /etc/systemd/system/kismet-wifi-scan.service <<EOF
[Unit]
Description=Kismet Internal Wi-Fi AP Scanner Bridge (${SCAN_IFACE} -> Scanning Mode API)
After=${WIFI_SCAN_AFTER}

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${INSTALL_LIB}/wifi-scan-bridge.py \\
  --iface ${SCAN_IFACE}${AP_IGNORE_ARG}${NMEA_TCP_ARG} \\
  --kismet-url ${EFF_KISMET_URL} \\
  --token-file ${SCAN_TOKEN_FILE} \\
  --interval ${SCAN_INTERVAL}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
elif [[ "${RETAIN_EXISTING_CONFIG}" == "1" && -f /etc/systemd/system/kismet-wifi-scan.service ]]; then
  PRESERVED_EXISTING_WIFI_SCAN="1"
  echo "=== Preserving existing kismet-wifi-scan.service (pass --force-config to remove or --wifi-scan to reconfigure) ==="
  # Migrate legacy Wants=kismet.service off retained scanner units so a failed bind rollback
  # cannot have kismet-wifi-scan.service pull an unverified kismet.service back up on reboot.
  if [[ ! -L /etc/systemd/system/kismet-wifi-scan.service ]]; then
    TMP_WIFI_SCAN_UNIT="$(mktemp /etc/systemd/system/.kismet-wifi-scan.service.XXXXXX)"
    trap 'rm -f "${TMP_WIFI_SCAN_UNIT}"' EXIT
    MIG_RC=0
    python3 - /etc/systemd/system/kismet-wifi-scan.service "${TMP_WIFI_SCAN_UNIT}" <<'PYEOF' || MIG_RC=$?
import pathlib, re, sys

def has_unescaped_trailing_backslash(text: str) -> bool:
    return ((len(text) - len(text.rstrip("\\"))) % 2) == 1

src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
raw_text = src.read_text(encoding="utf-8", errors="replace")
has_bom = raw_text.startswith("\ufeff")
if has_bom:
    raw_text = raw_text[1:]
raw_lines = raw_text.splitlines(keepends=True)
out: list[str] = []
changed = False
in_unit_section = False
i = 0
n = len(raw_lines)
while i < n:
    line = raw_lines[i]
    stripped = line.lstrip(" \t")
    if stripped.startswith(("#", ";")) or not stripped.strip():
        out.append(line)
        i += 1
        continue
    if stripped.startswith("[") and stripped.rstrip().endswith("]"):
        in_unit_section = stripped.strip() == "[Unit]"
        out.append(line)
        i += 1
        continue
    chunk = [line]
    parts = [line.rstrip("\r\n")]
    comments: list[str] = []
    while has_unescaped_trailing_backslash(parts[-1]):
        parts[-1] = parts[-1][:-1]
        i += 1
        while i < n:
            nxt = raw_lines[i]
            chunk.append(nxt)
            if nxt.lstrip(" \t").startswith(("#", ";")):
                comments.append(nxt)
                i += 1
                continue
            parts.append(nxt.rstrip("\r\n"))
            break
        else:
            break
    logical = " ".join(parts)
    if in_unit_section:
        m = re.match(r"^([ \t]*)Wants[ \t]*=(.*)$", logical)
        if m:
            tokens = m.group(2).split()
            if "kismet.service" in tokens:
                changed = True
                kept = [tok for tok in tokens if tok != "kismet.service"]
                out.extend(comments)
                if kept:
                    out.append(f"{m.group(1)}Wants={' '.join(kept)}\n")
                i += 1
                continue
    out.extend(chunk)
    i += 1

if changed:
    dst.write_text(("\ufeff" if has_bom else "") + "".join(out), encoding="utf-8")
    sys.exit(0)
sys.exit(10)
PYEOF
    if [[ "${MIG_RC}" -eq 0 ]]; then
      chmod 0644 "${TMP_WIFI_SCAN_UNIT}"
      mv -f "${TMP_WIFI_SCAN_UNIT}" /etc/systemd/system/kismet-wifi-scan.service
    elif [[ "${MIG_RC}" -eq 10 ]]; then
      rm -f "${TMP_WIFI_SCAN_UNIT}"
    else
      exit "${MIG_RC}"
    fi
    trap - EXIT
  fi
else
  systemctl disable --now kismet-wifi-scan.service 2>/dev/null || true
  rm -f /etc/systemd/system/kismet-wifi-scan.service
fi

# Configure optional hardware companion (RGB LED, physical buttons, optional display).
if [[ "${ENABLE_COMPANION}" == "1" ]]; then
  COMP_FLAGS=""
  [[ "${NO_LED}" == "1" ]] && COMP_FLAGS+=" --no-led"
  [[ "${NO_BUTTONS}" == "1" ]] && COMP_FLAGS+=" --no-buttons"
  [[ "${NO_DISPLAY}" == "1" ]] && COMP_FLAGS+=" --no-display"
  cat > /etc/systemd/system/kismet-companion.service <<EOF
[Unit]
Description=Kismet headless-phone Hardware Companion (RGB LED, Buttons & Display)
After=kismet.service mount-vendor.service
Wants=kismet.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${INSTALL_LIB}/kismet-hw-companion.py \\
  --kismet-url ${EFF_KISMET_URL} \\
  --kismet-port ${EFF_PORT} \\
  --log-dir ${EFF_LOG_DIR} \\
  --sqlite-user ${KISMET_USER} \\
  --api-key-file ${DAEMON_CRED_DIR}/api.key${COMP_FLAGS}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
else
  systemctl disable --now kismet-companion.service 2>/dev/null || true
  rm -f /etc/systemd/system/kismet-companion.service
fi

systemctl daemon-reload
# Install rollback trap BEFORE starting any Kismet unit (including optional kismet-ap.service)
# and defer enabling all Kismet services at boot until live listener bind verification
# (exact_bind=True) and any requested scanreport token provisioning succeed.
# Untouched retained hotspot/scanner units stay in their prior state if a rerun fails.
CLEANUP_UNITS=(kismet-companion.service)
if [[ "${PRESERVED_EXISTING_WIFI_SCAN}" != "1" ]]; then
  CLEANUP_UNITS+=(kismet-wifi-scan.service)
fi
CLEANUP_UNITS+=(kismet-gnss.service kismet.service)
if [[ "${PRESERVED_EXISTING_AP}" != "1" ]]; then
  CLEANUP_UNITS+=(kismet-ap.service)
fi
KISMET_VERIFIED="0"
cleanup_unverified_kismet() {
  if [[ "${KISMET_VERIFIED}" != "1" ]]; then
    for u in "${CLEANUP_UNITS[@]}"; do
      systemctl stop "$u" 2>/dev/null || true
      systemctl disable "$u" 2>/dev/null || true
    done
  fi
}
trap cleanup_unverified_kismet EXIT

if [[ "${AP_MODE}" == "1" ]]; then
  systemctl restart kismet-ap.service
  # Type=notify blocks until ap-hotspot.sh verifies hostapd + AP_IP, then confirm explicitly.
  AP_READY="0"
  for _ in $(seq 1 20); do
    if systemctl is-active --quiet kismet-ap.service && ip -4 -o addr show dev "${AP_IFACE}" 2>/dev/null | grep -qF " ${AP_IP}/"; then
      AP_READY="1"
      break
    fi
    systemctl is-active --quiet kismet-ap.service || break
    sleep 0.5
  done
  if [[ "${AP_READY}" != "1" ]]; then
    echo "ERROR: kismet-ap.service failed to bring up ${AP_IFACE} with ${AP_IP}/24 (inspect: journalctl -u kismet-ap.service -n 50)" >&2
    exit 1
  fi
fi

if [[ "${EFF_GPS_MODE}" == "gnss" || "${EFF_GPS_MODE}" == "pixel-gnss" ]]; then
  systemctl restart kismet-gnss.service
fi

systemctl restart kismet.service

KISMET_MAIN_PID="0"
KISMET_BIND_OK="0"
for _ in $(seq 1 50); do
  if ! systemctl is-active --quiet kismet.service; then
    break
  fi
  KISMET_MAIN_PID="$(systemctl show -p MainPID --value kismet.service 2>/dev/null || echo 0)"
  if [[ "${KISMET_MAIN_PID}" =~ ^[1-9][0-9]*$ ]] && \
    python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import kismet_config as k; sys.exit(0 if k.verify_local_listener_pid(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), exact_bind=True) else 1)' \
      "${INSTALL_LIB}" "${EFF_BIND}" "${EFF_PORT}" "${KISMET_MAIN_PID}"; then
    KISMET_BIND_OK="1"
    break
  fi
  sleep 0.5
done
if [[ "${KISMET_BIND_OK}" != "1" ]]; then
  echo "ERROR: kismet.service (MainPID=${KISMET_MAIN_PID}) did not exclusively bind ${EFF_BIND}:${EFF_PORT}; stopping and disabling kismet.service." >&2
  exit 1
fi

# Mint (or verify existing) least-privilege 'scanreport' API token for kismet-wifi-scan.service,
# verifying kismet.service MainPID exclusively owns the local listener before sending credentials.
if [[ "${WIFI_SCAN}" == "1" ]]; then
  echo "=== Ensuring least-privilege Kismet scanreport API token ==="
  TOKEN_OK="0"
  if [[ -s "${ADMIN_CREDS}" ]]; then
    if python3 "${INSTALL_LIB}/kismet_config.py" mint-token \
      --kismet-url "${EFF_KISMET_URL}" \
      --httpd-conf "${ADMIN_CREDS}" \
      --token-out "${SCAN_TOKEN_FILE}" \
      --role scanreport \
      --expect-pid "${KISMET_MAIN_PID}" \
      --reuse-valid \
      --timeout 25; then
      TOKEN_OK="1"
    fi
  fi
  if [[ "${TOKEN_OK}" != "1" && -s "${SCAN_TOKEN_FILE}" ]]; then
    if python3 "${INSTALL_LIB}/kismet_config.py" check-token \
      --kismet-url "${EFF_KISMET_URL}" \
      --token-file "${SCAN_TOKEN_FILE}" \
      --role scanreport \
      --expect-pid "${KISMET_MAIN_PID}" \
      --timeout 15; then
      TOKEN_OK="1"
    fi
  fi
  if [[ "${TOKEN_OK}" != "1" ]]; then
    echo "ERROR: could not provision or validate a Kismet 'scanreport' API token at ${SCAN_TOKEN_FILE}." >&2
    echo "       If you customized Kismet admin credentials, create a 'scanreport' API key in the Kismet Web UI," >&2
    echo "       install it atomically with: printf '%s\\n' '<TOKEN>' | sudo install -m 0600 -o root -g root /dev/stdin ${SCAN_TOKEN_FILE}" >&2
    echo "       and re-run: sudo bash $0 --wifi-scan --skip-apt" >&2
    exit 1
  fi
fi

KISMET_VERIFIED="1"
trap - EXIT
if [[ "${AP_MODE}" == "1" ]]; then
  systemctl enable kismet-ap.service
fi
if [[ "${EFF_GPS_MODE}" == "gnss" || "${EFF_GPS_MODE}" == "pixel-gnss" ]]; then
  systemctl enable kismet-gnss.service
fi
systemctl enable kismet.service
if [[ "${WIFI_SCAN}" == "1" ]]; then
  systemctl enable kismet-wifi-scan.service
  systemctl restart kismet-wifi-scan.service
elif [[ "${RETAIN_EXISTING_CONFIG}" == "1" && -f /etc/systemd/system/kismet-wifi-scan.service ]]; then
  if systemctl is-active --quiet kismet-wifi-scan.service 2>/dev/null || systemctl is-enabled --quiet kismet-wifi-scan.service 2>/dev/null; then
    systemctl restart kismet-wifi-scan.service
  fi
fi
if [[ "${ENABLE_COMPANION}" == "1" ]]; then
  systemctl enable kismet-companion.service
  systemctl restart kismet-companion.service
fi

LAN_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)"
if [[ -z "${LAN_IP}" ]]; then
  LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
fi
DISPLAY_HOST="${LAN_IP:-<phone-ip>}"

echo ""
echo "=== Done! Kismet RF Observer & WIDS is running ==="
if [[ "${AP_MODE}" == "1" ]]; then
  echo "Hotspot Wi-Fi:    SSID '${AP_SSID}' on ${AP_IFACE} (${AP_IP}/24)"
  echo "Hotspot creds:    sudo cat ${HOTSPOT_CREDS}"
  if [[ "${EFF_IS_LOOPBACK}" == "1" ]]; then
    echo "WARN:             Kismet httpd_bind_address is loopback (${EFF_BIND}); hotspot clients cannot reach port ${EFF_PORT} directly."
    echo "Kismet Web UI:    http://127.0.0.1:${EFF_PORT} (use SSH forward or --bind-address 0.0.0.0 --force-config)"
  else
    echo "Kismet Web UI:    http://${AP_IP}:${EFF_PORT} (or http://kismet.local:${EFF_PORT})"
  fi
  if [[ -s "${ADMIN_CREDS}" ]]; then
    echo "Kismet login:     sudo cat ${ADMIN_CREDS}"
  fi
elif [[ "${EFF_BIND}" == "127.0.0.1" || "${EFF_BIND}" == "localhost" || "${EFF_BIND}" == "::1" ]]; then
  echo "Kismet Web UI:    http://127.0.0.1:${EFF_PORT} (loopback-only for safe first-boot enrollment)"
  echo "SSH forward:      ssh -L ${EFF_PORT}:127.0.0.1:${EFF_PORT} ${OPERATOR_USER:-admin}@${DISPLAY_HOST}"
else
  echo "Kismet Web UI:    http://${DISPLAY_HOST}:${EFF_PORT}"
  if [[ -s "${ADMIN_CREDS}" ]]; then
    echo "Kismet login:     sudo cat ${ADMIN_CREDS}"
  fi
fi
if [[ "${WIFI_SCAN}" == "1" ]]; then
  echo "Internal Wi-Fi:   kismet-wifi-scan.service scanning ${SCAN_IFACE} every ${SCAN_INTERVAL}s"
fi
echo "Terminal TUI:     kismet-tui"
echo "Site config:      ${SITE_CONF}"
echo "Log directory:    ${EFF_LOG_DIR} (metadata & WIDS only; kis_log_packets=false)"
echo ""
echo "Inspect status:"
echo "  systemctl status kismet.service"
if [[ "${AP_MODE}" == "1" ]]; then
  echo "  systemctl status kismet-ap.service"
fi
if [[ "${WIFI_SCAN}" == "1" ]]; then
  echo "  systemctl status kismet-wifi-scan.service"
fi
if [[ "${EFF_GPS_MODE}" == "gnss" || "${EFF_GPS_MODE}" == "pixel-gnss" ]]; then
  echo "  systemctl status kismet-gnss.service"
fi
if [[ "${ENABLE_COMPANION}" == "1" ]]; then
  echo "  systemctl status kismet-companion.service"
fi
