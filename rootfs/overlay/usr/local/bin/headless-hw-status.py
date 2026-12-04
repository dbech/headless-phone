#!/usr/bin/env python3
"""Headless-phone unified bare-metal hardware status dashboard CLI.

Audits onboard hardware subsystems using lightweight kernel/sysfs/devnode probes
without disturbing active workloads. On GS101 (Pixel 6 / 6 Pro) emits the full
22-subsystem GS101 hardware matrix; on other SoCs (e.g. Qualcomm SM8150 Pixel 4,
Tensor G5 Laguna Pixel 10) emits portable Linux subsystem checks driven by
`/etc/headless-phone/device.conf`.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any


def _read_text(path: pathlib.Path) -> str | None:
    try:
        val = path.read_text(encoding="utf-8", errors="replace").strip()
        return val if val else None
    except OSError:
        return None


def _read_device_conf(root: pathlib.Path) -> dict[str, str]:
    info: dict[str, str] = {}
    conf = root / "etc" / "headless-phone" / "device.conf"
    if conf.is_file():
        for line in conf.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            info[k.strip()] = v.strip().strip('"').strip("'")
    if "DEVICE_CODENAME" not in info:
        dev_name = _read_text(root / "etc" / "headless-phone" / "device")
        if dev_name:
            info["DEVICE_CODENAME"] = dev_name
    return info


def _find_input_by_name(substr: str, input_sysfs: pathlib.Path) -> str | None:
    if not input_sysfs.is_dir():
        return None
    needle = substr.upper()
    for entry in sorted(input_sysfs.glob("event*")):
        name = _read_text(entry / "device" / "name")
        if name and needle in name.upper():
            return f"/dev/input/{entry.name}"
    return None


def _find_input_by_any_name(substrs: tuple[str, ...], input_sysfs: pathlib.Path) -> tuple[str | None, str | None]:
    if not input_sysfs.is_dir():
        return None, None
    needles = tuple(s.upper() for s in substrs)
    for entry in sorted(input_sysfs.glob("event*")):
        name = _read_text(entry / "device" / "name")
        if name and any(n in name.upper() for n in needles):
            return f"/dev/input/{entry.name}", name
    return None, None


def _has_net_iface(prefix_list: tuple[str, ...], net_sysfs: pathlib.Path) -> list[str]:
    if not net_sysfs.is_dir():
        return []
    return sorted(e.name for e in net_sysfs.iterdir() if e.name.startswith(prefix_list))


def _collect_gs101_status(root: pathlib.Path, dev_info: dict[str, str]) -> dict[str, Any]:
    dev = root / "dev"
    sysfs = root / "sys"
    proc = root / "proc"
    vendor = root / "vendor"
    usr_lib = root / "usr" / "local" / "lib"

    asound_cards = _read_text(proc / "asound" / "cards") or ""
    aoc_audio_ok = "aoc-snd-card" in asound_cards or "sound-aoc" in asound_cards

    usf_drv_link = sysfs / "devices" / "platform" / "19000000.aoc" / "com.google.usf" / "driver"
    usf_drv = usf_drv_link.resolve().name if usf_drv_link.is_symlink() else None

    mali_gpuinfo = _read_text(sysfs / "devices" / "platform" / "1c500000.mali" / "gpuinfo")
    vib_fw = _read_text(sysfs / "class" / "leds" / "vibrator" / "device" / "f0_measured")
    vib_present = (sysfs / "class" / "leds" / "vibrator" / "activate").exists() or (
        sysfs / "class" / "leds" / "vibrator" / "trigger"
    ).exists()

    p9221_rtx = _read_text(sysfs / "bus" / "i2c" / "devices" / "8-003c" / "rtx_status")
    wifi_ifaces = _has_net_iface(("wlan",), sysfs / "class" / "net")
    eth_ifaces = _has_net_iface(("eth", "enx", "enp"), sysfs / "class" / "net")
    uwb_ifaces = _has_net_iface(("wpan", "lowpan"), sysfs / "class" / "net")
    bt_hci = sorted(e.name for e in (sysfs / "class" / "bluetooth").iterdir()) if (sysfs / "class" / "bluetooth").is_dir() else []
    odpm_rails = len(list((sysfs / "bus" / "iio" / "devices").glob("iio:device*/energy_value"))) if (sysfs / "bus" / "iio" / "devices").is_dir() else 0

    lwis_nodes = list(dev.glob("lwis-*")) if dev.is_dir() else []
    tof_input = _find_input_by_name("VL53L1", sysfs / "class" / "input")
    btn_input = _find_input_by_name("gpio_keys", sysfs / "class" / "input")

    subsystems: dict[str, dict[str, Any]] = {
        "kvm": {
            "ready": (dev / "kvm").exists(),
            "detail": "/dev/kvm (ARM64 EL2 hypervisor)",
        },
        "hwrng": {
            "ready": (dev / "hwrng").exists(),
            "detail": "/dev/hwrng",
        },
        "odpm_power": {
            "ready": odpm_rails > 0,
            "detail": f"{odpm_rails} S2MPG10/11 ODPM IIO meters",
        },
        "wifi": {
            "ready": bool(wifi_ifaces),
            "detail": ", ".join(wifi_ifaces) if wifi_ifaces else "no wlan interface",
        },
        "ethernet": {
            "ready": bool(eth_ifaces),
            "detail": ", ".join(eth_ifaces) if eth_ifaces else "no wired NIC attached",
        },
        "bluetooth": {
            "ready": (dev / "ttySAC16").exists() and (vendor / "firmware" / "brcm" / "BCM.hcd").is_file(),
            "detail": f"BCM4389C1 /dev/ttySAC16 ({', '.join(bt_hci) if bt_hci else 'ready for headless-bt.py'})",
        },
        "nfc": {
            "ready": (dev / "st21nfc").exists(),
            "detail": "ST21NFC NCI 2.0 (/dev/st21nfc)",
        },
        "uwb": {
            "ready": bool(uwb_ifaces) or (sysfs / "class" / "ieee802154").is_dir(),
            "detail": f"Qorvo DW3000 ({', '.join(uwb_ifaces) if uwb_ifaces else 'phy present'})",
        },
        "gnss": {
            "ready": (dev / "ttyBCM").exists() and (dev / "bbd_control").exists(),
            "detail": "Broadcom BCM47765 L1+L5 GNSS (/dev/ttyBCM + 1PPS)",
        },
        "edge_tpu": {
            "ready": (dev / "abrolhos").exists() and (usr_lib / "headless-tpu" / "headless-tpu-worker").is_file(),
            "detail": "Google Tensor Abrolhos (/dev/abrolhos)",
        },
        "mali_gpu": {
            "ready": (dev / "mali0").exists() and (usr_lib / "headless-gpu" / "headless-gpu-worker").is_file(),
            "detail": mali_gpuinfo or "Mali-G78 MP20 OpenCL 3.0 (/dev/mali0)",
        },
        "mfc_decode": {
            "ready": (dev / "video6").exists(),
            "detail": "Exynos MFC H.264/HEVC/VP8/VP9/AV1 decoder (/dev/video6)",
        },
        "mfc_encode": {
            "ready": (dev / "video7").exists(),
            "detail": "Exynos MFC H.264/HEVC encoder (/dev/video7)",
        },
        "jpeg_codec": {
            "ready": (dev / "video12").exists(),
            "detail": "Exynos SMFC hardware JPEG encode/decode (/dev/video12)",
        },
        "cameras": {
            "ready": len(lwis_nodes) > 0 and (vendor / "apex" / "com.google.pixel.camera.hal.apex").is_file(),
            "detail": f"{len(lwis_nodes)} /dev/lwis-* ISP nodes",
        },
        "laser_tof": {
            "ready": (dev / "ispolin_ranging1").exists() and tof_input is not None,
            "detail": f"ST VL53L3 (/dev/ispolin_ranging1, {tof_input or 'unbound'})",
        },
        "rear_torch": {
            "ready": (dev / "lwis-flash-lm3644").exists(),
            "detail": "TI LM3644TT dual-LED torch (/dev/lwis-flash-lm3644)",
        },
        "audio": {
            "ready": aoc_audio_ok,
            "detail": "google,aoc-snd-card (dual CS35L41 speakers + 3x MEMS mics)",
        },
        "haptics": {
            "ready": vib_present,
            "detail": f"Cirrus CS40L25A LRA (/sys/class/leds/vibrator{', f0=' + vib_fw if vib_fw else ''})",
        },
        "aoc_sensors": {
            "ready": (dev / "acd-com.google.usf").exists() and usf_drv == "aoc_chan",
            "detail": f"AoC Context Hub 38 sensors (/dev/acd-com.google.usf, driver={usf_drv or 'none'})",
        },
        "wireless_power": {
            "ready": p9221_rtx is not None,
            "detail": f"Renesas P9412 Qi RX/TX (rtx_status={p9221_rtx or 'missing'})",
        },
        "buttons": {
            "ready": btn_input is not None,
            "detail": f"gpio_keys Power/Vol+/Vol- ({btn_input or 'missing'})",
        },
    }

    ready_count = sum(1 for item in subsystems.values() if item["ready"])
    return {
        "ready_count": ready_count,
        "total_count": len(subsystems),
        "subsystems": subsystems,
    }


def _collect_generic_status(root: pathlib.Path, dev_info: dict[str, str]) -> dict[str, Any]:
    dev = root / "dev"
    sysfs = root / "sys"
    proc = root / "proc"

    wifi_ifaces = _has_net_iface(("wlan", "wlp"), sysfs / "class" / "net")
    eth_ifaces = _has_net_iface(("eth", "enx", "enp"), sysfs / "class" / "net")
    bt_hci = sorted(e.name for e in (sysfs / "class" / "bluetooth").iterdir()) if (sysfs / "class" / "bluetooth").is_dir() else []

    drm_cards = sorted(p.name for p in (dev / "dri").glob("card*")) if (dev / "dri").is_dir() else []
    drm_renders = sorted(p.name for p in (dev / "dri").glob("renderD*")) if (dev / "dri").is_dir() else []

    v4l2_nodes: list[str] = []
    v4l2_sysfs = sysfs / "class" / "video4linux"
    if v4l2_sysfs.is_dir():
        for entry in sorted(v4l2_sysfs.glob("video*")):
            vname = _read_text(entry / "name")
            v4l2_nodes.append(f"{entry.name}({vname})" if vname else entry.name)

    asound_text = _read_text(proc / "asound" / "cards") or ""
    alsa_ok = bool(asound_text) and "no soundcards" not in asound_text.lower()

    udc_names = sorted(e.name for e in (sysfs / "class" / "udc").iterdir()) if (sysfs / "class" / "udc").is_dir() else []
    typec_ports = sorted(e.name for e in (sysfs / "class" / "typec").glob("port*")) if (sysfs / "class" / "typec").is_dir() else []

    bat_detail = "no battery power_supply"
    bat_ok = False
    ps_sysfs = sysfs / "class" / "power_supply"
    if ps_sysfs.is_dir():
        for ps in sorted(ps_sysfs.iterdir()):
            ptype = _read_text(ps / "type")
            if ptype == "Battery" or ps.name == "battery":
                cap = _read_text(ps / "capacity")
                status = _read_text(ps / "status")
                bat_ok = True
                bat_detail = f"{ps.name} ({cap or '?'}%, {status or 'unknown'})"
                break

    vib_present = (sysfs / "class" / "leds" / "vibrator" / "activate").exists() or (
        sysfs / "class" / "leds" / "vibrator" / "trigger"
    ).exists()
    btn_path, btn_name = _find_input_by_any_name(
        ("gpio_keys", "gpio-keys", "pm8941_pwrkey", "pon", "volume", "pwrkey"),
        sysfs / "class" / "input",
    )

    subsystems: dict[str, dict[str, Any]] = {
        "kvm": {
            "ready": (dev / "kvm").exists(),
            "detail": "/dev/kvm (ARM64 EL2 hypervisor)",
        },
        "hwrng": {
            "ready": (dev / "hwrng").exists(),
            "detail": "/dev/hwrng",
        },
        "wifi": {
            "ready": bool(wifi_ifaces),
            "detail": ", ".join(wifi_ifaces) if wifi_ifaces else "no wlan interface",
        },
        "ethernet": {
            "ready": bool(eth_ifaces),
            "detail": ", ".join(eth_ifaces) if eth_ifaces else "no wired NIC attached",
        },
        "bluetooth": {
            "ready": bool(bt_hci),
            "detail": ", ".join(bt_hci) if bt_hci else "no HCI adapter active",
        },
        "drm_gpu": {
            "ready": bool(drm_renders or drm_cards),
            "detail": ", ".join(drm_renders + drm_cards) if (drm_renders or drm_cards) else "no /dev/dri nodes",
        },
        "v4l2_media": {
            "ready": bool(v4l2_nodes),
            "detail": ", ".join(v4l2_nodes[:6]) + (" ..." if len(v4l2_nodes) > 6 else "")
            if v4l2_nodes
            else "no /dev/video* nodes",
        },
        "audio": {
            "ready": alsa_ok,
            "detail": asound_text.splitlines()[0].strip() if alsa_ok else "no ALSA soundcards",
        },
        "usb_typec": {
            "ready": bool(udc_names or typec_ports),
            "detail": f"udc={','.join(udc_names) or 'none'} typec={','.join(typec_ports) or 'none'}",
        },
        "battery": {
            "ready": bat_ok,
            "detail": bat_detail,
        },
        "haptics": {
            "ready": vib_present,
            "detail": "/sys/class/leds/vibrator" if vib_present else "no vibrator sysfs node",
        },
        "buttons": {
            "ready": btn_path is not None,
            "detail": f"{btn_name} ({btn_path})" if btn_path else "no power/volume key input node",
        },
    }

    ready_count = sum(1 for item in subsystems.values() if item["ready"])
    return {
        "device": {
            "codename": dev_info.get("DEVICE_CODENAME", "unknown"),
            "name": dev_info.get("DEVICE_NAME", dev_info.get("DEVICE_CODENAME", "Unknown")),
            "soc": dev_info.get("DEVICE_SOC", "unknown"),
            "kernel_backend": dev_info.get("KERNEL_BACKEND", "unknown"),
        },
        "ready_count": ready_count,
        "total_count": len(subsystems),
        "subsystems": subsystems,
    }


def collect_hardware_status(root: pathlib.Path = pathlib.Path("/")) -> dict[str, Any]:
    """Collect non-invasive readiness status across hardware subsystems for the current device."""
    dev_info = _read_device_conf(root)
    soc = dev_info.get("DEVICE_SOC", "").lower()
    if not soc or soc == "gs101":
        return _collect_gs101_status(root, dev_info)
    return _collect_generic_status(root, dev_info)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Headless-phone unified hardware status dashboard")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    report = collect_hardware_status()
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    dev_meta = report.get("device")
    if isinstance(dev_meta, dict):
        dev_label = f"{dev_meta.get('name', 'Headless Phone')} ({dev_meta.get('soc', 'unknown')})"
        print(f"Headless Phone Hardware Status [{dev_label}]: {report['ready_count']}/{report['total_count']} subsystems ready\n")
    else:
        print(f"Headless Phone Hardware Status: {report['ready_count']}/{report['total_count']} subsystems ready\n")
    for name, info in report["subsystems"].items():
        badge = "[ OK ]" if info["ready"] else "[ -- ]"
        print(f"  {badge} {name:16s} {info['detail']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
