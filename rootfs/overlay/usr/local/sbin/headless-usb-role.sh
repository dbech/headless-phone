#!/usr/bin/env bash
# Dual-Role USB-C gadget reconciler for headless-phone.
# Serialized through systemd (headless-usb-role.service) on typec/udc udev events.
#   - device (UFP, laptop): idempotently ensures configfs cdc_acm gadget is complete and bound.
#   - host (DFP, USB-C Ethernet/dock): unbinds gadget so xhci-exynos / USB NICs cleanly own the bus.

set -euo pipefail

G="/sys/kernel/config/usb_gadget/headless"

detect_role() {
  for p in /sys/class/typec/port*/data_role; do
    [[ -r "${p}" ]] || continue
    val="$(cat "${p}" 2>/dev/null || true)"
    if [[ "${val}" == *"[host]"* ]]; then
      echo "host"
      return 0
    elif [[ "${val}" == *"[device]"* ]]; then
      echo "device"
      return 0
    fi
  done
  echo "unknown"
}

unbind_gadget() {
  if [[ -w "${G}/UDC" ]]; then
    CUR="$(tr -d '[:space:]' < "${G}/UDC" 2>/dev/null || true)"
    if [[ -n "${CUR}" ]]; then
      echo "" > "${G}/UDC" || true
      echo "[headless-usb-role] unbound gadget from ${CUR}"
    fi
  fi
}

bind_gadget() {
  if ! mountpoint -q /sys/kernel/config 2>/dev/null; then
    mount -t configfs none /sys/kernel/config
  fi
  if [[ ! -d /sys/kernel/config/usb_gadget ]]; then
    echo "[headless-usb-role] usb_gadget configfs unavailable" >&2
    return 1
  fi

  # Create configfs gadget directories one level at a time (avoid mkdir -p EPERM on default groups).
  [[ -d "${G}" ]] || mkdir "${G}"
  for d in "${G}/strings/0x409" "${G}/configs/c.1" "${G}/configs/c.1/strings/0x409" "${G}/functions/acm.usb0"; do
    [[ -d "${d}" ]] || mkdir "${d}"
  done

  # Standard Linux-USB CDC ACM serial gadget IDs (binds Windows inbox usbser.sys cleanly).
  echo 0x0525 > "${G}/idVendor"
  echo 0xa4a7 > "${G}/idProduct"
  echo 0x0200 > "${G}/bcdUSB"
  echo 0x0510 > "${G}/bcdDevice"
  echo 0x02 > "${G}/bDeviceClass"
  echo 0x00 > "${G}/bDeviceSubClass"
  echo 0x00 > "${G}/bDeviceProtocol"
  echo "headless-phone" > "${G}/strings/0x409/manufacturer"
  echo "headless-debian" > "${G}/strings/0x409/product"
  hostname > "${G}/strings/0x409/serialnumber"
  echo "CDC ACM Console" > "${G}/configs/c.1/strings/0x409/configuration"
  echo 500 > "${G}/configs/c.1/MaxPower"
  if [[ ! -L "${G}/configs/c.1/acm.usb0" ]]; then
    ln -s "${G}/functions/acm.usb0" "${G}/configs/c.1/acm.usb0"
  fi

  UDC=""
  for u in /sys/class/udc/*; do
    if [[ -e "${u}" ]]; then
      UDC="$(basename "${u}")"
      break
    fi
  done
  if [[ -z "${UDC}" ]]; then
    echo "[headless-usb-role] no UDC registered yet; will reconcile on udc udev event"
    return 0
  fi

  CUR="$(tr -d '[:space:]' < "${G}/UDC" 2>/dev/null || true)"
  if [[ "${CUR}" == "${UDC}" ]]; then
    return 0
  fi
  if [[ -n "${CUR}" ]]; then
    echo "" > "${G}/UDC" || true
  fi
  echo "${UDC}" > "${G}/UDC"
  if [[ -w /sys/devices/platform/11110000.usb/usb_data_enabled ]]; then
    echo 1 > /sys/devices/platform/11110000.usb/usb_data_enabled 2>/dev/null || true
  fi
  if [[ -w /sys/devices/platform/11110000.usb/force_speed ]]; then
    echo high-speed > /sys/devices/platform/11110000.usb/force_speed 2>/dev/null || true
  fi
  if [[ -w /sys/class/typec/port0/device/update_sdp_enum_timeout ]]; then
    echo 0x1 > /sys/class/typec/port0/device/update_sdp_enum_timeout 2>/dev/null || true
  fi
  echo "[headless-usb-role] bound cdc_acm gadget to UDC ${UDC}"
}

ROLE="${1:-$(detect_role)}"
case "${ROLE}" in
  host)
    unbind_gadget
    ;;
  device)
    bind_gadget
    ;;
  *)
    unbind_gadget
    ;;
esac
