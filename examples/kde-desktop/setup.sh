#!/usr/bin/env bash
# Turn a headless Arch Linux ARM install into a KDE Plasma tablet or desktop.
#
# Usage:
#   sudo bash examples/kde-desktop/setup.sh [options]
#   sudo bash examples/kde-desktop/setup.sh --uninstall
#
# Options:
#   --user NAME      Desktop user, who must already exist and cannot be root
#                    (default: /etc/headless-phone/factory-user, or admin)
#   --autologin      Start Plasma without asking for a password (default)
#   --no-autologin   Show the SDDM login screen
#   --force          Replace existing KDE settings; the old files are kept as numbered backups
#   --dry-run        Print what would be done and change nothing
#   --uninstall      Go back to headless; packages and personal files stay
#   -h, --help       Show this help text

set -euo pipefail
export LC_ALL=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PACKAGE_LIST="${SCRIPT_DIR}/packages-arch.txt"
SKEL_SRC="${SCRIPT_DIR}/overlay/etc/skel/.config"
SKEL_DST="/etc/skel/.config"
SDDM_CONF="/etc/sddm.conf.d/10-headless-kde.conf"
SDDM_HOME="/var/lib/sddm"
SDDM_OUTPUT_CONF="${SDDM_HOME}/.config/kwinoutputconfig.json"
DISPLAY_CONF="/etc/headless-phone/display.conf"

DESKTOP_USER=""
AUTOLOGIN="1"
DRY_RUN="0"
FORCE="0"
UNINSTALL="0"

usage() { sed -n '2,/^$/s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"; }
die() { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "WARNING: $*" >&2; }
log() { echo "=== $* ==="; }

# run COMMAND... : execute it, or only print it with --dry-run
run() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

# write_file PATH : replace PATH with stdin
write_file() {
  local content
  content="$(cat)"
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf '[dry-run] write %s:\n' "$1"
    printf '%s\n' "${content}" | sed 's/^/    /'
  else
    install -d -m 0755 "$(dirname "$1")"
    printf '%s\n' "${content}" > "$1"
    chmod 0644 "$1"
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)
      [[ $# -ge 2 ]] || die "--user needs a name (see --help)"
      DESKTOP_USER="$2"
      [[ -n "${DESKTOP_USER}" ]] || die "--user needs a name (see --help)"
      shift
      ;;
    --autologin) AUTOLOGIN="1" ;;
    --no-autologin) AUTOLOGIN="0" ;;
    --force) FORCE="1" ;;
    --dry-run) DRY_RUN="1" ;;
    --uninstall) UNINSTALL="1" ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument '$1' (see --help)" ;;
  esac
  shift
done

is_arch() {
  command -v pacman >/dev/null || return 1
  [[ -e /etc/arch-release ]] || [[ "$(cat /etc/headless-phone/distro 2>/dev/null || true)" == "arch" ]]
}

resolve_user() {
  if [[ -z "${DESKTOP_USER}" ]]; then
    DESKTOP_USER="$(tr -d '[:space:]' 2>/dev/null < /etc/headless-phone/factory-user || true)"
    DESKTOP_USER="${DESKTOP_USER:-admin}"
  fi
  [[ "${DESKTOP_USER}" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "'${DESKTOP_USER}' is not a valid user name"
  [[ "${DESKTOP_USER}" != "root" ]] || die "the desktop cannot run as root; choose a normal user with --user"
  if id -u "${DESKTOP_USER}" >/dev/null 2>&1; then
    [[ "$(id -u "${DESKTOP_USER}")" != "0" ]] || die "'${DESKTOP_USER}' is a root account; choose a normal user"
  elif [[ "${DRY_RUN}" == "1" ]]; then
    warn "user '${DESKTOP_USER}' does not exist here; a real run would stop"
  else
    die "user '${DESKTOP_USER}' does not exist; pass --user NAME"
  fi
}

# set_boot_display on|off : whether display-off leaves the screen on at boot
set_boot_display() {
  local tool
  tool="$(command -v display-ctl || true)"
  # sudo's PATH may not have /usr/local/bin
  [[ -n "${tool}" || ! -x /usr/local/bin/display-ctl ]] || tool="/usr/local/bin/display-ctl"
  if [[ -n "${tool}" ]]; then
    run "${tool}" default "$1"
  elif [[ "$1" == "on" ]]; then
    write_file "${DISPLAY_CONF}" <<< "DISPLAY_ON=1"
  else
    write_file "${DISPLAY_CONF}" <<< "DISPLAY_ON=0"
  fi
}

install_packages() {
  local packages
  mapfile -t packages < <(sed 's/#.*//; s/[[:space:]]//g; /^$/d' "${PACKAGE_LIST}")
  [[ ${#packages[@]} -gt 0 ]] || die "no packages in ${PACKAGE_LIST}"
  log "Installing ${#packages[@]} packages"
  run pacman -Syu --needed --noconfirm "${packages[@]}"
}

# The user's files are copied by that user, so that a symlink in their home cannot redirect a write by root.
install_settings() {
  local src name home
  home="$(getent passwd "${DESKTOP_USER}" | cut -d: -f6 || true)"
  home="${home:-/home/${DESKTOP_USER}}"
  log "KDE settings for ${DESKTOP_USER} and future users"
  run install -d -m 0755 "${SKEL_DST}"
  run runuser -u "${DESKTOP_USER}" -- mkdir -p "${home}/.config"
  for src in "${SKEL_SRC}"/*; do
    name="${src##*/}"
    if [[ "${FORCE}" == "1" ]]; then
      cmp -s "${src}" "${SKEL_DST}/${name}" ||
        run install -m 0644 --backup=numbered "${src}" "${SKEL_DST}/${name}"
      cmp -s "${src}" "${home}/.config/${name}" ||
        run runuser -u "${DESKTOP_USER}" -- install -m 0644 --backup=numbered "${SKEL_DST}/${name}" "${home}/.config/${name}"
      continue
    fi
    if [[ -e "${SKEL_DST}/${name}" ]]; then
      echo "keeping ${SKEL_DST}/${name}"
    else
      run install -m 0644 "${src}" "${SKEL_DST}/${name}"
    fi
    if [[ -e "${home}/.config/${name}" || -L "${home}/.config/${name}" ]]; then
      echo "keeping ${home}/.config/${name} (--force replaces it)"
    else
      run runuser -u "${DESKTOP_USER}" -- install -m 0644 "${SKEL_DST}/${name}" "${home}/.config/${name}"
    fi
  done
}

configure_login() {
  local output_src="${SKEL_SRC}/kwinoutputconfig.json"
  log "Login screen"
  {
    echo "# Managed by headless-phone examples/kde-desktop/setup.sh"
    if [[ "${AUTOLOGIN}" == "1" ]]; then
      printf '[Autologin]\nUser=%s\nSession=plasma\n\n' "${DESKTOP_USER}"
    fi
    printf '[General]\nDisplayServer=wayland\nInputMethod=\n'
    # SDDM's own default compositor, weston, is not installed; Breeze + KWin's
    # plasma-keyboard inputmethod enables the touch keyboard on the login screen.
    printf 'GreeterEnvironment=QT_WAYLAND_SHELL_INTEGRATION=layer-shell\n\n'
    printf '[Theme]\nCurrent=breeze\n\n[Wayland]\n'
    echo "CompositorCommand=kwin_wayland --drm --no-lockscreen --no-global-shortcuts --locale1 --inputmethod plasma-keyboard"
  } | write_file "${SDDM_CONF}"
  # Give SDDM's KWin the same display rotation/scale as the desktop session so
  # the login screen is upright on panels mounted upside down (such as xun).
  if [[ "${DRY_RUN}" == "1" ]] || id -u sddm >/dev/null 2>&1; then
    [[ -d "${SDDM_HOME}" ]] || run install -d -m 0750 -o sddm -g sddm "${SDDM_HOME}"
    run runuser -u sddm -- mkdir -p "${SDDM_HOME}/.config"
    if [[ "${FORCE}" == "1" ]]; then
      cmp -s "${output_src}" "${SDDM_OUTPUT_CONF}" 2>/dev/null ||
        run runuser -u sddm -- install -m 0644 --backup=numbered "${SKEL_DST}/kwinoutputconfig.json" "${SDDM_OUTPUT_CONF}"
    elif [[ -e "${SDDM_OUTPUT_CONF}" || -L "${SDDM_OUTPUT_CONF}" ]]; then
      echo "keeping ${SDDM_OUTPUT_CONF} (--force replaces it)"
    else
      run runuser -u sddm -- install -m 0644 "${SKEL_DST}/kwinoutputconfig.json" "${SDDM_OUTPUT_CONF}"
    fi
  else
    warn "user 'sddm' does not exist; skipping ${SDDM_OUTPUT_CONF}"
  fi
  run systemctl enable sddm.service
  run systemctl set-default graphical.target
}

enable_rotation() {
  local unit units=(iio-sensor-proxy.service)
  # Qualcomm tablets read the accelerometer through the ADSP
  [[ ! -e /dev/fastrpc-adsp ]] || units+=(hexagonrpcd@rootpd.service hexagonrpcd@sensorspd.service)
  log "Screen rotation"
  for unit in "${units[@]}"; do
    if [[ "${DRY_RUN}" == "0" ]] && ! systemctl cat "${unit}" >/dev/null 2>&1; then
      echo "skipping ${unit} (not installed)"
      continue
    fi
    run systemctl enable "${unit}" || warn "could not enable ${unit}; the screen may not rotate by itself"
  done
}

uninstall() {
  local src
  log "Back to headless"
  if [[ "${DRY_RUN}" == "1" ]] || systemctl cat sddm.service >/dev/null 2>&1; then
    run systemctl disable sddm.service
  fi
  if [[ "${DRY_RUN}" == "1" ]] || systemctl cat iio-sensor-proxy.service >/dev/null 2>&1; then
    run systemctl disable iio-sensor-proxy.service || warn "could not disable iio-sensor-proxy.service"
  fi
  run rm -f "${SDDM_CONF}"
  if [[ ! -L "${SDDM_HOME}" && ! -L "${SDDM_HOME}/.config" && ! -L "${SDDM_OUTPUT_CONF}" ]] &&
    cmp -s "${SKEL_SRC}/kwinoutputconfig.json" "${SDDM_OUTPUT_CONF}" 2>/dev/null; then
    if [[ "${DRY_RUN}" == "1" ]] || id -u sddm >/dev/null 2>&1; then
      run runuser -u sddm -- rm -f "${SDDM_OUTPUT_CONF}"
    else
      run rm -f "${SDDM_OUTPUT_CONF}"
    fi
  fi
  for src in "${SKEL_SRC}"/*; do
    if cmp -s "${src}" "${SKEL_DST}/${src##*/}"; then run rm -f "${SKEL_DST}/${src##*/}"; fi
  done
  set_boot_display off
  run systemctl set-default multi-user.target
  echo "Reboot to finish. The packages and the settings in home directories are still there; see README.md."
}

if ! is_arch; then
  # Lets the tests print the plan on other systems; it never allows a real run.
  [[ "${DRY_RUN}" == "1" && "${HEADLESS_KDE_DRY_RUN_ANY_HOST:-0}" == "1" ]] ||
    die "this example needs Arch Linux ARM (no pacman and /etc/arch-release here)"
fi
[[ "${UNINSTALL}" == "1" ]] || resolve_user
[[ "${DRY_RUN}" == "1" || "${EUID}" == "0" ]] || die "run this as root (sudo bash $0)"

if [[ "${UNINSTALL}" == "1" ]]; then
  uninstall
  exit 0
fi

install_packages
install_settings
configure_login
log "Keeping the screen on at boot"
set_boot_display on
enable_rotation
if [[ "${DRY_RUN}" == "1" ]]; then
  echo "Dry run: nothing was changed."
else
  echo "Done. Reboot to start KDE Plasma as ${DESKTOP_USER}."
fi
