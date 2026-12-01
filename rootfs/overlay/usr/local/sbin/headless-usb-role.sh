#!/usr/bin/env bash
# Dual-Role USB-C gadget reconciler for headless-phone.
# Serialized through systemd (headless-usb-role.service) on typec/udc udev events.
#   - device (UFP, laptop): idempotently ensures configfs cdc_acm gadget is complete and bound.
#   - host (DFP, dbech/usbc-switch): unbinds gadget so xhci-exynos / r8152 cleanly owns the bus.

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

  # Idempotently create/repair every required gadget attribute and symlink.
  mkdir -p "${G}/strings/0x409" "${G}/configs/c.1/strings/0x409" "${G}/functions/acm.usb0"
  echo 0x18d1 > "${G}/idVendor"
  echo 0x4ee7 > "${G}/idProduct"
  echo "headless-phone" > "${G}/strings/0x409/manufacturer"
  echo "headless-debian" > "${G}/strings/0x409/product"
  hostname > "${G}/strings/0x409/serialnumber"
  echo "CDC ACM Console" > "${G}/configs/c.1/strings/0x409/configuration"
  if [[ ! -L "${G}/configs/c.1/acm.usb0" ]]; then
    ln -sf "${G}/functions/acm.usb0" "${G}/configs/c.1/acm.usb0"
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
