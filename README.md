<div align="center">

<img src="assets/icon.svg" width="76" height="76" alt="headless-phone">

# headless-phone

**🚀 Bare-metal Linux + Docker directly on repurposed smartphones**

*No VM. No emulation. No Android userspace. Pure Debian 13 or Arch Linux ARM on flagship pocket silicon.*

[![WebUSB Installer](https://img.shields.io/badge/WebUSB_Installer-headless--phone.funnyhat.club-65a30d?style=for-the-badge&labelColor=182514)](https://headless-phone.funnyhat.club/)
[![Docs](https://img.shields.io/badge/Docs-docs.headless--phone.funnyhat.club-182514?style=for-the-badge&labelColor=27272a)](https://docs.headless-phone.funnyhat.club/)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL--3.0--only-4d7c0f?style=for-the-badge&labelColor=182514)](LICENSE)

[Why?](#-the-problem-flagship-silicon-collecting-dust) · [Use Cases](#-whatever-you-need-your-old-phone-can-do-it) · [What We Offer](#-what-we-offer) · [Recipes](#-ready-to-run-recipes) · [Supported Devices](#-supported-devices) · [Hardware Matrix](#-feature--hardware-tables) · [Technical Docs](#-technical-reference-setup--contributor-docs)

</div>

---

## ♻️ The Problem: Flagship Silicon Collecting Dust

Almost all of us have a drawer full of retired smartphones — a spider-webbed screen, a cracked back glass, a worn-out display, or a flagship the OEM stopped updating years ago. Too damaged to carry every day, too good to throw in e-waste.

Crack past the broken glass and look at what is still sitting inside that slab:

- 🧠 **8-core ARM64 CPUs** with **6–16 GB of fast LPDDR5** and **UFS 2.1–4.0 flash**
- ⚡ **Dedicated Edge TPUs / NPUs, OpenCL 3.0 GPUs, and 4K hardware video codecs**
- 📷 **Multi-lens ISP cameras, 30–50+ onboard sensors, laser ToF, speakers & MEMS mics**
- 📡 **Wi-Fi 6 / 6E / 7, Bluetooth 5.x, NFC, 8 GHz UWB, dual-frequency GNSS & USB-C PD**
- 🔋 **A built-in lithium battery UPS** — all in a silent, pocket-sized package

`headless-phone` gives the world a way to keep using that silicon. Wipe out Android's userspace, shut off the screen at the kernel level, and boot real bare-metal Linux straight onto the metal.

---

## 🛠️ Whatever You Need, Your Old Phone Can Do It

| Use Case | What It Looks Like on `headless-phone` |
|---|---|
| 🍓 **DIY Like a Raspberry Pi (Only Faster)** | Silent, sub-watt Linux box (**0.22 W idle** on Pixel 6 Pro!) with a built-in battery UPS, USB-C PD + **936 Mbps Gigabit Ethernet** dock support, native Docker Engine, `/dev/kvm`, and clean CLIs for every sensor, camera, speaker, torch, and laser rangefinder. |
| 🤖 **Run `t3os` & Spread Your Coding Agents** | Stop bottlenecking your laptop or paying for cloud VMs. Deploy **[t3os](examples/t3os/README.md)** on spare phones to run **T3 Code**, **AGY**, **Claude Code**, **Codex**, isolated per-session virtual X11 displays + browser MCP, `nftables`, and Tailscale — on Debian 13 & Arch Linux ARM. |
| 📡 **Drop Box, RF Observer & Security Testing** | Turn a pocketable handset into a wireless drop box, RF recon node, or defensive WIDS with **[Kismet](examples/kismet/README.md)** — self-contained `--portable` hotspot + internal Wi-Fi/BLE scanning, or zero-transmit USB-C OTG monitor/injection adapters, RTL-SDR dongles, onboard GNSS geo-tagging, button triggers, and RGB status LEDs. |
| 🎥 **~1 W Self-Contained AI Camera & NVR** | Point a cracked Pixel at your driveway as a turnkey **[Frigate NVR](examples/frigate/README.md)** using up to 2 simultaneous internal ISP cameras, hardware H.264/HEVC encoding, and the Google Tensor Edge TPU (~300–411 FPS MobileDet) — or run LAN RTSP streams with Qualcomm Venus hardware decode on Pixel 4. |
| 🧠 **On-Device AI, GPU & Media Crunch** | Compile & run Edge TPU models (`tpu-ctl`), chat with local LLMs directly on the Tensor G5 NPU (`lm-ctl` + LiteRT-LM), push **550–831 GFLOPS** of OpenCL 3.0 GPU compute (`gpu-ctl`), or encode/decode 4K H.264/HEVC/AV1 in hardware (`mfc-encode` / `mfc-decode`). |
| 🖥️ **Optional Linux Tablet / Desktop** | Headless by default on every device — and if your screen still works on Arch Linux ARM, an opt-in **[KDE Plasma Desktop](examples/kde-desktop/README.md)** recipe turns it into a touch desktop (with a clean `--uninstall` back to headless). |

---

## ✨ What We Offer

- 🌐 **Browser WebUSB Installer (`web/`)** — Flash directly from Chrome, Edge, or Brave at [headless-phone.funnyhat.club](https://headless-phone.funnyhat.club/) with Raspberry Pi Imager-style Wi-Fi & SSH `cloud-init` seeding, client-side SHA-256 verification, and WASM `libext2fs` injection. Zero host tools required.
- 🐧 **Real Bare-Metal Linux — Your Choice of OS** — **Debian 13 (`trixie`)** by default on every device, plus **Arch Linux ARM** sharing the exact same kernel, boot images, hardware CLIs, and Docker stack (verified live on Pixel 6 Pro `raven` & Pixel 4 `flame`; experimental on Redmi Pad SE `xun`).
- ⚡ **Fast Cold Boots & Sub-Watt Idle** — **14.7 s** cold boot to full `systemd`, Docker, SSH, and Wi-Fi 6 on `raven` (**10.7 s** wired), sipping **0.22 W idle** with OLED panels shut off via DRM KMS (`0.00 mW` display draw).
- 🐳 **First-Class Docker & Virtualization** — Native `docker-ce`, `containerd`, `buildx`, and `compose` on cgroups v2, OverlayFS, and `iptables-nft`, plus ARM64 `/dev/kvm` EL2 hypervisor support where firmware allows.
- 🔄 **Native `apt` & `pacman` Updates + A/B Rollback** — Signed APT and Pacman repos update the OS, hardware CLIs, Pixel/Qualcomm-aware `btop`, and versioned Linux kernels with `boot-ctl` voltage gates and A/B rollback protection.
- 🛡️ **Engineered for 24/7 Unattended Operation** — Automatic **55–70% battery charge cap** (no spicy pillows), hardware watchdog auto-reboot, `brownout-guard`, foldable lid-ignore, and an always-ready USB-C serial recovery console (`ttyGS0`).
- 🔒 **Zero Proprietary Android Blobs Redistributed** — Stock `/vendor` firmware and bionic runtimes stay untouched on the phone's own partitions and are accessed strictly read-only at runtime. Every published image ships with complete GPL/AGPL corresponding source archives.

---

## 🧰 Ready-to-Run Recipes

| Recipe | Workload | Highlights |
|---|---|---|
| 🎥 **[Frigate NVR](examples/frigate/README.md)** | ~1 W AI Security Camera / NVR | Stock unprivileged Frigate container + Tensor Edge TPU ZMQ detector (`raven`/`oriole`/`rango`), 1–2 simultaneous internal ISP cameras + HW H.264 encode, or external RTSP + Venus HW decode (`flame`) / CPU & ONNX (`pdx223`). |
| 🤖 **[t3os](examples/t3os/README.md)** | Coding-Agent Host on Phone Silicon | Debian 13 & Arch Linux ARM port of [`pingdotgg/t3os`](https://github.com/pingdotgg/t3os). Isolated per-session virtual X11 displays (`t3os-space` + `desktop_mcp.py`), `nftables` firewall, Tailscale, and native arm64 T3 Code, AGY, Claude Code, Codex, and Chrome/Chromium. |
| 📡 **[Kismet RF Observer & WIDS](examples/kismet/README.md)** | Wireless Drop Box & Defensive WIDS | Official upstream Kismet with self-contained `--portable` hotspot + internal Wi-Fi/BLE scanning, or passive USB-C OTG external Wi-Fi (`mt76`/`ath9k_htc`/`rtw88`) + RTL-SDR + onboard GNSS geo-tagging + LED/button TUI companion. |
| 🖥️ **[KDE Plasma Desktop](examples/kde-desktop/README.md)** | Optional Tablet / Desktop on Arch | Opt-in KDE Plasma on Arch Linux ARM for devices with working screens (verified on 8 GB `xun`), with `--uninstall` to return cleanly to headless mode. |

---

## 📱 Supported Devices

`headless-phone` separates a **device-agnostic arm64 rootfs** (Debian 13 or Arch Linux ARM) from small declarative per-device profiles under `devices/<codename>/`.

| Device | Codename | SoC / Kernel Backend | Status | Notes |
|---|---|---|---|---|
| **Google Pixel 6 Pro** | `raven` | Tensor GS101 / `grapheneos-6.1` (`raviole`) | **Verified live** | Debian 13 & Arch Linux ARM, wired GigE, Wi-Fi 6, Docker, `devinfo` A/B slot-success + cross-slot OTA, OLED off, charge cap, watchdog, 22/22 subsystems |
| **Google Pixel 10 Pro Fold** | `rango` | Tensor G5 (`lga`) / `grapheneos-6.18` (`rango`, Linux `6.18.66 LTS`) | **Verified live** | 5-partition Header v4, `devinfo` v3.19 A/B `mark-boot-ok`, Debian 13, Docker, `/dev/kvm`, dual OLED off, Wi-Fi 7, PowerVR DXT-48-1536 OpenCL 3.0 GPU (831.36 GFLOPS), Buenos Edge TPU (`tpu-ctl` 411.2 FPS MobileDet & `lm-ctl` Gemma 3 1B at 209.8 prefill / 10.7 decode tok/s), GXP Aurora DSP (`gxp-ctl`), WAVE6 VPU (`mfc-encode`/`mfc-decode` H.264/HEVC/VP9/AV1), all 5 Dublin ISP cameras (`camera-ctl`) + Frigate NVR, 58 AoC sensors (`sensors-ctl`), AoC stereo audio (1071.39× SNR), radios/haptics/torch/ToF/hinge, 32-rail ODPM (`25/26` onboard `hw-status`; [guide](devices/rango/README.md)); requires matching `17-qpr2-muzel` (Dec 2026 QPR2) `/vendor` firmware |
| **Google Pixel 4** | `flame` | Snapdragon 855 (`sm8150`) / `mainline` (`v7.3.8`) | **Verified live** | Native mainline Linux `7.3.8` + Debian 13 & Arch Linux ARM + Docker, Header v2 `boot` + `dtbo` (AVB hash footers), `gpt-ab` active-slot `mark-boot-ok` (`c2f2-0.5-8906123`) & same-slot OTA, early OLED off (`GPIO_67`), UFS 2.1, Wi-Fi 5 (`ath10k_snoc`), Bluetooth 5.0/BLE (`hci0`), Adreno 640 headless GPU, Venus 5.4 VPU (`mfc-decode`/`mfc-encode` + Frigate `h264_v4l2m2m`), dual CS35L36 stereo speakers, ST54J NFC, QMI LOC GNSS, PM8150L dual-tone torch, `max1720x` fuel gauge, WebUSB flasher & CI ([guide](devices/flame/README.md)) |
| **Sony Xperia 1 IV** | `pdx223` | Snapdragon 8 Gen 1 (`sm8450`) / `mainline` (`v7.3.8`) | **Verified live** | Native mainline Linux `7.3.8` + bare-metal Debian 13 (`trixie`) + Docker 29.10, active-slot `gpt-ab` A/B slot-success (`8450-0001_X_Boot_SM8450_LA2.0_U_205` with XBL/ABL boot-chain verification) & same-slot OTA, live-verified WebUSB flasher, UFS 3.1, microSD (`mmc0`), OLED off, Wi-Fi 6E (`ath11k_pci` `wlan0`) + USB-C OTG monitor/injection Wi-Fi modules, Bluetooth 5.2/BLE (`hci0`), NFC (`nfc0`), QMI LOC GNSS, ALSA audio (WCD9385 + CS35L41 amps + AudioReach), Adreno 730 headless GPU (`/dev/dri/renderD128`), torch + RGB LEDs, all 5 buttons, USB-C dual-role + Qi telemetry, ADSP/CDSP/SLPI/FastRPC + opt-in MPSS modem & CI ([guide](devices/pdx223/README.md)) |
| **Google Pixel 6** | `oriole` | Tensor GS101 / `grapheneos-6.1` (`raviole`) | **Verified live** | Debian 13, Docker, Wi-Fi 6E, OLED off, charge cap, `devinfo` active-slot `mark-boot-ok` (`slider-17.0-15681480`, same-slot updates), live WebUSB install, Mali-G78 OpenCL (555 GFLOPS), Edge TPU (298 FPS), MFC/SMFC, 3-lens ISP, AoC audio/sensors, BT/NFC/GNSS/ToF/torch/haptics (`20/21` onboard `hw-status`; no UWB or telephoto on Pixel 6 SKU; verified live by `@nonragiono`, [guide](devices/oriole/README.md)) |
| **Xiaomi Redmi Pad SE (11")** | `xun` | Snapdragon 680 (`sm6225`) / `mainline` (`7.2.9`) | **Experimental** | Mainline `sm6225-mainline` 7.2.9 + boot shim; experimental builds of Debian and Arch Linux ARM have both booted from RAM on an 8 GB tablet; eMMC, Wi-Fi, Bluetooth and GPU work; video codec not working; flashing the full image set, OTA, WebUSB, the BOE panel and the 4 and 6 GB models untested; screen off by default (`BOOTCTRL_BACKEND="none"`) ([`devices/xun/BRINGUP-GUIDE.md`](devices/xun/BRINGUP-GUIDE.md)) |
| **Pixel 7–9 & 10a** | `pantah`, `lynx`, `shusky`, `akita`, `caimito`, `tegu`, ... | Tensor GS201–G4 / `grapheneos-6.1` | Planned | Same kernel tree & fragment; Header v4 with separate `init_boot` |
| **Other Pixel 10 series** | `mustang`, `blazer`, `frankel` | Tensor G5 / `grapheneos-6.18` | Planned | Shares `grapheneos-6.18` Kleaf backend & 5-partition Header v4 layout with `rango` |
| **Other mainline Linux phones** | e.g. future mainline `gs101` and Snapdragon targets | Upstream Linux (`mainline`) | Planned | Standard `Image`/`Image.gz` + DTBs sharing the same Debian rootfs and flasher |

### 🐧 Operating Systems

| OS | Devices | Build |
|---|---|---|
| **Debian 13 (`trixie`)** | All (default) | `rootfs/build.sh <device>` |
| **Arch Linux ARM** | `raven`, `flame` (**verified live**); `xun` (experimental) | `rootfs/build.sh --distro arch <device>` |

Both systems boot the same kernel and provide the same hardware commands, `admin` account, Docker, and native package-managed OS & kernel updates (`apt` on Debian, `pacman` on Arch) backed by `boot-ctl` for A/B flashing and rollback. Arch uses `pacman` and NetworkManager. Each OS must pass its own hardware checks before entering default CI and GitHub Releases (complete GPL/copyleft corresponding source archives are built and published alongside every verified Arch image). See [`devices/flame/README.md`](devices/flame/README.md#build-and-flash) or [`devices/xun/README.md`](devices/xun/README.md#arch-linux-arm).

> 🤝 **Want to port a new device or promote an experimental port to `verified`?** See [CONTRIBUTING.md](CONTRIBUTING.md).

---

## ⚡ Feature & Hardware Tables

### 📊 Verified Platform Matrix at a Glance

| Capability | Pixel 6 Pro (`raven`) | Pixel 6 (`oriole`) | Pixel 10 Pro Fold (`rango`) | Pixel 4 (`flame`) | Xperia 1 IV (`pdx223`) |
|---|---|---|---|---|---|
| **OS Verified Live** | Debian 13 + Arch | Debian 13 | Debian 13 | Debian 13 + Arch | Debian 13 |
| **Kernel** | GrapheneOS 6.1 | GrapheneOS 6.1 | GrapheneOS 6.18 LTS | Mainline `7.3.8` | Mainline `7.3.8` |
| **Docker + A/B OTA (`boot-ctl`)** | ✅ Cross-slot + Same-slot | ✅ Same-slot | ✅ Active-slot `devinfo` | ✅ Same-slot `gpt-ab` | ✅ Same-slot `gpt-ab` |
| **OLED Auto-Off + Watchdog** | ✅ DRM KMS (0.22 W idle) | ✅ DRM KMS | ✅ Dual OLED KMS + Hinge | ✅ Early `GPIO_67` + `qcom_wdt` | ✅ Panel off + `softdog` |
| **Wi-Fi / BT / USB-C** | Wi-Fi 6 / BT 5.2 / GigE PD | Wi-Fi 6E / BT 5.2 / USB-C | Wi-Fi 7 / BT / USB-C | Wi-Fi 5 / BT 5.0 / OTG PD | Wi-Fi 6E / BT 5.2 / OTG + microSD |
| **NPU / Edge TPU & LLM** | ✅ Abrolhos (~300 FPS) | ✅ Abrolhos (298 FPS) | ✅ Buenos (411 FPS) + `lm-ctl` LLM | — | — *(ADSP/CDSP/SLPI FastRPC)* |
| **GPU Compute** | ✅ Mali-G78 (549.7 GFLOPS) | ✅ Mali-G78 (555 GFLOPS) | ✅ PowerVR DXT (831.4 GFLOPS) | ✅ Adreno 640 DRM | ✅ Adreno 730 DRM |
| **HW Video Codec (`mfc-*`)** | ✅ 4K H.264/HEVC/VP9/AV1 | ✅ 4K H.264/HEVC/VP9/AV1 | ✅ WAVE6 H.264/HEVC/VP9/AV1 | ✅ Venus 5.4 Dec + VP8 Enc | — |
| **Internal ISP Cameras** | ✅ 4 lenses (2× concurrent) | ✅ 3 lenses (2× concurrent) | ✅ All 5 lenses (2× concurrent) | — | — |
| **Audio / NFC / GNSS / Torch** | ✅ All + UWB + ToF + Qi RX/RTX | ✅ Audio / NFC / GNSS / Torch / ToF; Qi telemetry only (pad untested) | ✅ Audio / NFC / Torch / ToF / UWB / GXP / Qi2 RX; GNSS via opt-in modem | ✅ Stereo + NFC + GNSS + Torch | ✅ Stereo + NFC + Torch/RGB; GNSS via opt-in MPSS |

### 🔧 Onboard Hardware CLIs & Verified Live Results

Every hardware CLI below is preinstalled and redistributes **zero proprietary Android `/vendor` or `super` binaries** (stock `/vendor` firmware and bionic runtime libraries remain on the phone's own read-only `super` partition and are extracted ephemerally at runtime into `/run/headless-*`; the base Debian rootfs includes Debian's redistributable `non-free-firmware` `firmware-realtek` package for USB-C Ethernet NICs).

Run **`sudo hw-status`** (or `--json`) for a single-command health dashboard across all **22** GS101 subsystems (`raven`), **26** Tensor G5 subsystems (`rango`), or portable mainline targets (`flame`, `pdx223`):

| Subsystem | Hardware / Kernel Node | CLI Tool | Verified Live Result (`raven` baseline; see notes below for `rango`/`flame`/`pdx223`) |
|---|---|---|---|
| 🧠 **Edge TPU (NPU)** | Google Tensor Abrolhos (`/dev/abrolhos`) | `tpu-ctl` | On-device TFLite → DGC compiler; MobileDet COCO 1.24 ms TPU / 3.3 ms pipe (~300 FPS, 0.31 W); **411.2 FPS** on `rango` Buenos (`/dev/edgetpu-soc`) |
| 💬 **On-Device NPU LLM** | Tensor G5 Buenos (`/dev/edgetpu-soc`) | `lm-ctl` | Open-source LiteRT-LM on `rango` NPU: **Gemma 3 1B-IT** INT8 AOT at **209.8 tok/s prefill / 10.7 tok/s decode** (449 mW TPU rail) |
| 🎮 **GPU Compute** | ARM Mali-G78 MP20 (`/dev/mali0`) | `gpu-ctl` | OpenCL 3.0, 20 CUs @ 848 MHz, 11.5 GiB mem, **549.7 GFLOPS** FP32, **21.5 GB/s** SAXPY (**831.36 GFLOPS** PowerVR on `rango`; Adreno DRM on `flame`/`pdx223`) |
| 🔬 **Vision / Compute DSP** | Tensor G5 GXP Ganymede (`/dev/gxp`) | `gxp-ctl` | 3 DSP cores on `rango`; MCU boot, DVFS scaling to `230.4 MHz`, clean suspend back to `0.0 MHz` |
| 🎬 **Video Decode** | Exynos MFC (`/dev/video6`) | `mfc-decode` | Zero-copy DMA-BUF H.264/HEVC/VP8/VP9/AV1: **464.7 FPS** 1080p H.264, **156.6 FPS** 4K HEVC (also WAVE6 on `rango`, Venus 5.4 ~240 FPS 1080p on `flame`) |
| 🎞️ **Video Encode** | Exynos MFC (`/dev/video7`) | `mfc-encode` | Zero-copy DMA-BUF H.264/HEVC/VP8/VP9: **251 FPS** 1080p H.264, **84.8 FPS** 4K HEVC at 0.67 W (also WAVE6 H.264/HEVC/AV1 on `rango`, Venus VP8 on `flame`) |
| 🖼️ **JPEG Codec** | Exynos SMFC (`/dev/video12`) | `hw-jpeg` | V4L2 USERPTR hardware JPEG encode/decode: 720p **3.7 ms** enc / **4.6 ms** dec, 4K **28.5 ms** enc |
| 📷 **Cameras (ISP)** | 4 sensors (`/dev/lwis-*`, APEX) | `camera-ctl` | Rear Wide (`0.2`), Ultrawide (`0.3`), 4× Tele (`0.4`), Front (`1`); 2-camera simultaneous `stream-multi` (all 5 lenses on `rango`) |
| 🧭 **AoC Sensors** | AoC Context Hub (`/dev/acd-com.google.usf`) | `sensors-ctl` | **38 sensors** (`raven`) / **58 sensors** (`rango`): IMU, barometer, magnetometer, light, proximity, hinge angle, temperatures |
| 🔊 **Stereo Audio** | Dual CS35L41 + 3× MEMS mics (ALSA) | `audio-ctl` | `google,aoc-snd-card` MMAP playback & capture; 880 Hz acoustic loopback **498.2× SNR** (`raven`) / **1071.39× SNR** (`rango`); stereo ALSA on `flame` & `pdx223` |
| 📳 **Haptics (LRA)** | Cirrus CS40L25A / CS40L26 | `haptics-ctl` | Firmware 10.7.9, 11 ROM waveforms + timed buzz with fail-safe `activate=0` teardown (`EV_FF` on `rango`) |
| 📶 **Bluetooth 5.x / BLE** | Broadcom UART / native `hci0` | `bt-ctl` | 3 Mbps FastDownload (`BCM.hcd` in 1.69 s), native Linux `hci0` (`bt-init.service`) + BLE scan (`raven`, `oriole`, `rango`, `flame`, `pdx223`) |
| 🏷️ **NFC Reader** | ST21NFC / ST54J / Linux `nfc0` | `nfc-ctl` | Zero-blob NCI 2.0 controller init & NFC-A/B/F/V RF discovery (`raven`, `oriole`, `rango`, `flame`, `pdx223`) |
| 📡 **UWB (8 GHz)** | Qorvo DW3000 (`wpan0`) / SLSI U100 (`/dev/uci`) | `uwb-ctl` | 6LoWPAN IPv6 mesh (2.13 ms RTT on ch 9 @ 7.99 GHz), FiRa region status, 136 calibration keys (`raven`); UCI `probe` on `rango` |
| 🛰️ **Dual-Freq GNSS** | BCM47765 / SLSI `gnssd` / QMI LOC | `gnss-ctl` | L1+L5 GPS/GLONASS/Galileo/BeiDou/QZSS/NavIC NMEA + hardware `bbd_pps` 1PPS (`raven`/`oriole`); QMI LOC on `flame` & `pdx223` (opt-in MPSS); SLSI `gnssd` on `rango` (requires opt-in cellular modem) |
| 📏 **Laser ToF** | ST VL53L3 / VL53L8CX | `tof-range` | 30 Hz multi-object millimeter laser ranging (`raven`/`oriole`) & 8×8 / 4×4 multi-zone ranging (`rango`) |
| 🔦 **Torch & Status LEDs** | TI LM3644TT / PM8150L / `rgb:status` | `flashlight` | Independent dual-tone LED1/LED2 brightness control, blink, fail-safe auto-off on close (+ RGB LED on `pdx223`) |
| 🔋 **Qi Wireless Power** | Renesas P9412 (`p9221`) / `google_wlc` | `wireless-power` | Qi RX telemetry + Reverse Battery Share TX (`rtx on/off` with SOC guard on `raven`; telemetry verified / pad untested on `oriole`; Qi2 RX on `rango`; RX telemetry on `pdx223`) |
| 🖥️ **Virtualization** | ARM64 EL2 KVM (`/dev/kvm`) | `90-headless-hw-access.rules` | `KVM_API_VERSION=12` (`kvm` group `0660`), DRM-secure MFC nodes locked `0600 root` |
| 🎛️ **Buttons & Telemetry** | `gpio_keys`, ODPM / fuel gauges | `hw-buttons`, `power-metrics`, `btop` | Power/Vol/Shutter press triggers; 16-rail (`raven`) & 32-rail (`rango`) ODPM mW + Prometheus exporter; Pixel/Qualcomm-aware `btop` |

---

<br>

## 📖 Technical Reference, Setup & Contributor Docs

> *Everything below covers CLI flashing, local builds, OS & firmware updates, hardware CLI usage, per-device technical notes, safety & recovery, repository layout, contributor/agent workflows, and GPL/AGPL licensing.*

---

## Quick Start

> **Browser WebUSB Installer (`web/`):** On Chromium desktop browsers (Chrome, Edge, Brave), you can flash GitHub Releases or local builds directly over WebUSB with Raspberry Pi Imager-style `cloud-init` setup (client-side SHA-256 verification + WASM `libext2fs` seed injection, zero native tool installs). See [web/README.md](web/README.md) for local dev and Cloudflare Pages deployment.

### 1. Prerequisites

- A supported device with an **unlocked bootloader** and stock GrapheneOS / factory firmware installed across **both** A/B slots (so `super`/`vendor` firmware blobs and matched bootloaders are present).
- Host machine (Linux or Windows) with:
  - Android Platform Tools (`fastboot` ≥ 35.0.1)
  - Python 3.10+
  - `zstd` (and `tar` with `--zstd` support) to unpack prebuilt CI / Release archives
  - `e2fsprogs` (`debugfs`) and `android-sdk-libsparse-utils` (`simg2img`, `img2simg`) on Linux — or WSL with those packages on Windows — when staging `--device-pkgs` into a generic base rootfs image or injecting flash-time `cloud-init` config
  - Optional: `pip install pyyaml` if provisioning from a YAML file (`--config node.yaml`)

### 2. Download CI / Release Artifacts (or Build Locally)

#### Option 1: Download prebuilt CI / Release artifacts

Each GitHub Release (`v*` tags) and manual `workflow_dispatch` CI build (`package_sources=true`, the default) publishes a decoupled `O(devices + distros)` artifact set:

- `headless-phone-boot-<device>.tar.zst` — matched Android boot images (`boot.img`, `vendor_boot.img`, `dtbo.img` on GS101 `raven`/`oriole` and `pdx223`; `boot.img` + `dtbo.img` Header v2 with AVB hash footers on Pixel 4 `flame`; plus `init_boot.img` and `vendor_kernel_boot.img` on Tensor G5 `rango`), `modules-*.tar.zst`, `kernel.config`, and `SOURCES-AND-LICENSES.txt`
- `base-rootfs-debian.simg.zst` (and `base-rootfs-arch.simg.zst` for Arch-verified devices `raven` and `flame`) — shared generic arm64 rootfs + Docker + `headless-phone-system` + Pixel/Qualcomm-aware `btop`, built once per OS
- `headless-phone-device-pkgs-<device>-<distro>.tar` — small per-device package bundle (`headless-phone-device-<device>` + `headless-phone-kernel-<device>` + `manifest.json` + `SHA256SUMS.txt`, plus detached GPG `.sig` signatures on Arch `v*` releases) staged into `/var/lib/headless-phone/firstboot-pkgs/` at flash time by the WebUSB installer or `tools/flash.py --device-pkgs` and installed offline before `systemd-udevd` on first boot *(older `<= v0.8.x` releases instead shipped monolithic `userdata-<device>[-arch].simg.zst` images; both formats remain supported by the WebUSB installer and `tools/flash.py`)*
- Corresponding source archives and license notices (`kernel-source-<device>.tar.zst`, `busybox-source-<device>.tar.zst`, `e2fsprogs-source-<device>.tar.zst`, `rootfs-debian-source.tar`, `rootfs-arch-source*.tar`, and `SOURCES-AND-LICENSES-*.txt`)
- Checksums: **GitHub Releases** publish one combined `SHA256SUMS.txt` covering all assets; **manual `workflow_dispatch` CI runs** publish a separate `SHA256SUMS.txt` inside each artifact (`boot-bundle-<device>/`, `base-rootfs-<distro>/`, and `device-pkgs-<device>/`). *(Automatic PR and non-tag `master` CI runs are verification-only and upload build logs only.)*

Unpack the release boot bundle before flashing (`tools/flash.py --device-pkgs` decompresses `base-rootfs-<distro>.simg.zst` and stages `headless-phone-device-pkgs-<device>-<distro>.tar` automatically):

```bash
# Optional: verify checksums of downloaded files
# (For a GitHub Release, use the single combined SHA256SUMS.txt;
#  for CI artifacts, verify inside each extracted artifact directory.)
sha256sum -c --ignore-missing SHA256SUMS.txt

# Extract matched boot set (boot.img, vendor_boot.img, dtbo.img, ...)
mkdir -p boot-raven
tar --zstd -xf headless-phone-boot-raven.tar.zst -C boot-raven/
```

*(For legacy `<= v0.8.x` monolithic releases: decompress `zstd -d userdata-raven.simg.zst` and convert `simg2img userdata-raven.simg rootfs-raven.ext4` if injecting flash-time `cloud-init` config.)*

#### Option 2: Build locally on Linux

Build from source on a Linux host (userns or root, `gcc` + `g++-14` on arm64, or `gcc-aarch64-linux-gnu` + `g++-14-aarch64-linux-gnu` + `qemu-user-static` on x86_64):

```bash
# 1. Build pinned GrapheneOS 6.1 kernel + headless.fragment + signed modules
kernel/build.sh raven

# 2. Package matched Android Header v4 boot.img, vendor_boot.img, dtbo.img
initramfs/build.sh raven

# 3. Build rootless, secret-free Debian 13 arm64 + Docker rootfs images
rootfs/build.sh raven

# On devices that support it: Arch Linux ARM instead of Debian
# rootfs/build.sh --distro arch raven
```

*(Substitute `oriole` for Pixel 6, `rango` for Pixel 10 Pro Fold, `flame` for Pixel 4 mainline Header v2, or `pdx223` for Sony Xperia 1 IV mainline Header v4. Local build outputs land in `out/<device>/boot/` and `out/<device>/rootfs/` — or `out/<device>/rootfs-arch/` with the `-arch` filename suffix for Arch Linux ARM.)*

### 3. Flash

Boot the phone into fastboot mode (hold **Volume Down** during reboot) and preview with `--dry-run` before writing. The examples below use the decoupled CI / Release assets (`boot-raven/`, `base-rootfs-debian.simg.zst`, `headless-phone-device-pkgs-raven-debian.tar`); if you built a monolithic local rootfs (`rootfs/build.sh raven`), omit `--device-pkgs` and pass `--userdata out/raven/rootfs/userdata-raven.simg` (or `rootfs-raven.ext4` when seeding).

> **First-time AVB note:** If AVB verification is still enabled on the target slot, pass `--vbmeta path/to/stock-vbmeta.img` on your first flash to disable verity/verification on that slot (`vbmeta_<slot>`).

#### Option A: Zero-config wired DHCP *(plug into a USB-C Ethernet adapter or PD dock)*

```bash
python tools/flash.py \
  --boot-dir boot-raven \
  --slot b \
  --userdata base-rootfs-debian.simg.zst \
  --device-pkgs headless-phone-device-pkgs-raven-debian.tar \
  --reboot
```

Ships with `openssh-server`, DHCPv4/IPv6 SLAAC, mDNS, NTP (`systemd-timesyncd`), and default credentials `admin` / `headless` (change on first login; `<= v0.6.0` releases used `pixel` / `headless`).

#### Option B: Wi-Fi + SSH key via flash-time NoCloud seed *(keeps password fallback)*

```bash
python tools/flash.py \
  --boot-dir boot-raven \
  --slot b \
  --userdata base-rootfs-debian.simg.zst \
  --device-pkgs headless-phone-device-pkgs-raven-debian.tar \
  --hostname pixel-node1 \
  --wifi-ssid "YourNetwork" \
  --wifi-psk "YourPassphrase" \
  --ssh-key ~/.ssh/id_ed25519.pub \
  --reboot
```

#### Option C: Opt-in key-only SSH hardening *(disables password auth; requires `--ssh-key`)*

```bash
python tools/flash.py \
  --boot-dir boot-raven \
  --slot b \
  --userdata base-rootfs-debian.simg.zst \
  --device-pkgs headless-phone-device-pkgs-raven-debian.tar \
  --hostname pixel-node1 \
  --wifi-ssid "YourNetwork" \
  --wifi-psk "YourPassphrase" \
  --ssh-key ~/.ssh/id_ed25519.pub \
  --disable-password-auth \
  --reboot
```

You can also pass `--config node.yaml` (or generate standalone seed files with `tools/mkconfig.py`) for static IP, custom admin username, and `runcmd` hooks.

### 4. Connect

- **Over the network (mDNS):**
  ```bash
  ssh admin@<hostname>.local
  ```
  Unseeded installs automatically generate a unique per-device hostname (`<codename>-<last-6-of-serial>.local`, e.g. `raven-a1b2c3.local`), unique `/etc/machine-id`, and unique SSH host keys on first boot, then expand `/` online to fill `userdata`.
- **Over USB recovery console (`ttyGS0`):**
  Plug the phone into any PC with a standard USB-C cable. The dual-role USB helper (`usb-role`) binds a `configfs` CDC ACM gadget (`0525:a4a7`) exposing a login prompt on `/dev/ttyGS0` (`/dev/ttyACM0` on Linux, COM port on Windows) for offline triage or fixing network configs.

### 5. Keeping Updated

- **Debian OS, Docker Engine, `headless-phone` tools, kernels & Pixel-aware `btop`:** Everything updates natively through Debian APT via the GPG-signed repository at `https://repo.headless-phone.funnyhat.club/apt` (`headless-phone-system`, `headless-phone-device-<codename>`, `headless-phone-kernel-<codename>`, and `btop`):
  ```bash
  sudo apt update && sudo apt full-upgrade
  # When a kernel update touches /var/run/reboot-required:
  sudo reboot
  ```
  Versioned kernel packages (`headless-phone-kernel-<codename>-<kver>`) install `/usr/lib/modules/<kver>` + `/usr/lib/headless-phone/boot/<kver>/*`, and the tracking metapackage (`headless-phone-kernel-<codename>`) invokes `boot-ctl` during `dpkg` configuration to validate and flash the matched boot partitions with battery/voltage gates, `brownout-guard` locking, and A/B rollback protection:
  ```bash
  sudo boot-ctl status             # inspect active slot, booted kernel, and saved backups
  sudo boot-ctl rollback           # revert to the prior boot backup if needed
  sudo apt autoremove              # prune older unused kernel packages after rebooting
  ```
  > **Migrating an existing `<= v0.6.0` Debian phone off `os-upgrade`:** Run the one-time `headless-migrate-apt` transition helper (see [Updates & Rollback](https://docs.headless-phone.funnyhat.club/operations/ota-updates/)) to switch to `https://repo.headless-phone.funnyhat.club/apt`, install the native `.deb` packages, and cleanly retire legacy unmanaged `/usr/local/*` duplicates while preserving local edits.
- **Arch Linux ARM (`sudo pacman -Syu`):** Fresh Arch Linux ARM images deliver the same unified package-native update model via the GPG-signed Cloudflare R2 Pacman repository at `https://repo.headless-phone.funnyhat.club/pacman/$arch` (`SigLevel = Required DatabaseRequired`, hosting `headless-phone-system`, `headless-phone-device-<codename>`, `headless-phone-kernel-<codename>`, and Pixel/Qualcomm-aware `headless-btop`). The device kernel metapackage (`headless-phone-kernel-<codename>`) invokes `boot-ctl` during package install/upgrade to flash its matched versioned kernel package (`headless-phone-kernel-<codename>-<kver>`, recording `pending-flash.json` on failure for `sudo boot-ctl flash --pending`), and a `PreTransaction` ALPM hook (`10-headless-phone-kernel-guard.hook`, `AbortOnFail`) blocks uninstalling any running, pending, or fallback kernel; after rebooting, remove only old kernels approved by `sudo boot-ctl check-removable <kver>` (e.g. `sudo pacman -Rns headless-phone-kernel-<codename>-<old-kver>`). Existing `<= v0.6.0` Arch devices can transition in place with `headless-migrate-pacman` (see [Updates & Rollback](https://docs.headless-phone.funnyhat.club/operations/ota-updates/)).
  *(On older Debian images flashed before `systemd-timesyncd` was baked in, if `apt update` fails OpenPGP/TLS date checks due to clock skew, set the UTC clock once with `sudo date -u -s "YYYY-MM-DD HH:MM:SS"` and run `sudo apt update && sudo apt install -y systemd-timesyncd`.)*
- **Stock bootloader, radio & `/vendor` firmware blobs:** On GrapheneOS-backed Google Tensor Pixel profiles (`raven`, `oriole`, `rango`), use `tools/update-firmware.py` with an unpacked, signature-verified GrapheneOS or Google factory image directory. It updates `bootloader` across both A/B slots safely (`--slot=other` + `reboot-bootloader`), updates `radio`, and refreshes `super` **without touching `userdata`, `metadata`, `boot`, `vendor_boot`, or `dtbo`** *(EOL Pixel 4 `flame` runs Google's final stock Android 13 `TP1A.221005.002.B2` / `c2f2-0.5-8906123` factory firmware and is outside `tools/update-firmware.py`'s GrapheneOS Pixel scope — note that Google's standard stock factory-image `flash-all` procedure wipes Debian's `userdata` partition; non-Pixel OEMs fail closed and use their vendor's verified firmware update procedure)*:
  ```bash
  # Always preview the plan first with --dry-run
  python tools/update-firmware.py \
    --firmware-dir path/to/raven-install-YYYYMMDD00 \
    --device raven \
    --slot b \
    --dry-run

  # Run live (add --skip-super or --only-bootloader-radio to skip rewriting super)
  python tools/update-firmware.py \
    --firmware-dir path/to/raven-install-YYYYMMDD00 \
    --device raven \
    --slot b
  ```

## Per-Device Verification Notes & CLI Examples

### Pixel 10 Pro Fold (`rango` / Tensor G5 `lga` / Linux 6.18.66 LTS)

Live-verified on `rango` (`MP1.0`, Dec 2026 QPR2 `rango-install-2026120600` / `deepspace-17.4-16433848`, 16 GiB Micron LPDDR5, 512 GiB Micron UFS 4.0 ZUFS — 31.3 GiB conventional non-zoned `userdata` ext4 + 427.5 GiB `host-managed` ZUFS `/dev/sde`) running GrapheneOS `kernel_pixel` `17-qpr2-muzel` (**Linux 6.18.66 LTS**, `CONFIG_RANDSTRUCT_FULL=y`, hardware MTE `bootloader.pixel.MTE_FORCE_ON`, `CONFIG_DEBUG_INFO_BTF=n`, 6 clean kernel patches in `kernel/patches/grapheneos-6.18/`) with **25/26 onboard `hw-status` subsystems ready** (26/26 when optional USB-C Ethernet is attached; see [`devices/rango/README.md`](devices/rango/README.md)):

- **Core Linux, A/B Bootctrl & Foldable Ergonomics:** Full `systemd` boot, `firstboot-setup` online `resize2fs` to 31 GiB, `devinfo` v3.19 A/B `mark-boot-ok` (`BOOTCTRL_BACKEND="devinfo"`, `deepspace-17.4-16433848`, `0x80..0x1FFF` preserved), unique hostname (`rango-<serial6>`), `dockerd` 29.10.1 (`overlayfs`, cgroup v2), `/dev/kvm` EL2 hypervisor, `/dev/hwrng`, dual `google_wdt` watchdogs (`/dev/watchdog0`, `/dev/watchdog1`), dual OLED DRM KMS shutoff (`display-off@card1`: `panel-gs-rgea` 2152×2076 inner + `panel-gs-rgeb` 1080×2364 outer), deferred zero-blob USB-C console (`google-usb-phy` + `dwc3-google` `c400000.dwc3` + `max77759tcpc-spmi`), `charge-limit` (`55–70%`), dual-battery `brownout-guard` (`battery` + `dualbatt` + `maxfg_base` + `maxfg_secondary`), 32-rail `cpm:ODPM` `power-metrics`, `google_wlc` CPS4041 Qi2 RX (no hardware RTX), Tensor G5 multi-tier `btop` telemetry (PowerVR/Buenos/ODPM/`BIG_MID`), and foldable hinge Hall switch (`hall_sensor` `/dev/input/event1` `SW_LID` + `HandleLidSwitch=ignore` in `/etc/headless-phone/logind/90-headless-phone.conf`, symlinked into `/run/systemd/logind.conf.d/90-headless-phone.conf` at early boot via `/etc/tmpfiles.d/90-headless-logind.conf`, so folding shut never suspends the server).
- **Compute Accelerators (Edge TPU + On-Device LLM, PowerVR GPU, GXP DSP) *(all live-verified)*:**
  - **Buenos Edge TPU (`tpu-ctl` & `lm-ctl`):** `/dev/edgetpu-soc` (`/dev/buenos`, prod fw `1.1 vii=3 kci=3`): MobileDet COCO compiles in **0.97 s** and runs at **411.2 FPS** (`power_state=7`) / **280.8 FPS** persistent `serve` with 2 s idle WakeLock auto-suspend (`0 mW` idle). **`lm-ctl`** runs open-source Apache-2.0 **LiteRT-LM** directly on the Tensor G5 NPU via Binder-free Tachyon + DMA-BUF shims (**Gemma 3 1B-IT** INT8 AOT at **209.8 tok/s prefill / 10.7 tok/s decode** at `449 mW` TPU rail, multi-turn interactive `chat`, zero crashes).
  - **PowerVR D-Series DXT-48-1536 GPU (`gpu-ctl`):** `/dev/dri/renderD128` (`pvrsrvkm` `34f00000.gpu0` + `gpu_pf_state`), OpenCL 3.0, driver `26.1@6967606`, 6 CUs @ 1094 MHz, 15.5 GB global mem; **831.36 FP32 GFLOPS / 12.57 GB/s SAXPY** (0 verify errors).
  - **GXP Aurora DSP (`gxp-ctl`):** `/dev/gxp` (`gxp_ganymede`, 3 DSP cores, `GxpCapi 1.74` / Kernel `1.34`, 15 virtual devices); `gxp-ctl probe` boots MCU firmware `cl=962493364`, scales DVFS to `230.4 MHz`, and suspends cleanly back to `0.0 MHz`.
- **WAVE6 VPU Codecs, All 5 Dublin ISP Cameras & Frigate NVR *(all live-verified)*:**
  - **Chips&Media WAVE6770 VPU (`mfc-encode` / `mfc-decode`):** Zero-shim pure-Bionic worker over `/dev/vpu` (`vpu.ko`, FW `0x265ad9a`) supporting **H.264/HEVC/AV1 encode** (77.3 FPS 720p Frigate H.264 pipe, 75.4 FPS 720p AV1, 41.7 FPS 1080p HEVC) and **H.264/HEVC/VP9/AV1 decode** (58.3 FPS 1080p H.264, 82.0 FPS 720p AV1, 116.2 FPS 480p VP9, 144.9 FPS 480p H.264 @ 99.90 dB PSNR).
  - **All 5 Foldable Dublin ISP Cameras (`camera-ctl` & `examples/frigate/`):** Rear wide (`0.2` `barghest`), ultrawide (`0.3` `imentet`), 5× tele (`0.4` `dokkaebi-tele`), cover front (`1.5` `svarog-outer`), and inner front (`1.6` `svarog`) — single capture, continuous 15 fps streaming, 4 concurrent `stream-multi` pairs, night mode, manual/per-lens focus, and turnkey Frigate NVR (`--cameras` + WAVE6 H.264 + Buenos TPU).
- **AoC Sensors, Audio, Optics & Radios *(all live-verified)*:** **58 live AoC Context Hub sensors** (`sensors-ctl`: dual IMUs `ICM45631`/`ICM45621`, magnetometers, `SPL07003` barometer, ALS/prox, hinge angle, dual Hall sensors), **AoC ALSA stereo audio** (`google,aoc-snd-card` `card=0`, dual CS35L43 speakers + AoC built-in mics, **1071.39× SNR** loopback), **direct 8×8 / 4×4 multi-zone ST VL53L8CX/CH laser ToF millimeter ranging** (`tof-range read`/`stream` over `/dev/lwis-tof-tarasque` using runtime RO APEX firmware), rear torch (`LM3644TT` blinked live), `cs40l26_input` `EV_FF` haptics (clicked live), `gpio_keys` physical buttons, Wi-Fi 7 (`bcmdhd4390`), Bluetooth UART (`/dev/ttyS2`), NFC (`st21nfc`), UWB (`u100` FiRa UCI `/dev/uci` + 5 regional cal JSONs), and Binder-free SLSI GNSS (`gnss-ctl` + `gnssd` `S.LSI,K042`, `@GNSSND` BETP+CRC32 ready).
- **Explicit hardware & firmware notes:**
  - **Matching Dec 2026 QPR2 `/vendor` firmware required for GPU & AoC:** PowerVR DXT GPU (`pvrsrvkm`, RGX ABI 41) and AoC DSP (`aoc_core` → `google,aoc-snd-card` + `/sys/bus/aoc/devices/com.google.usf`) require stock `super/vendor` firmware matching the **`17-qpr2-muzel` Dec 2026 QPR2** release (`rango-install-2026120600` / `deepspace-17.4-16433848`, installable safely via `tools/update-firmware.py`).
  - **No separate JPU/BigOcean block:** Tensor G5 (`lga`) handles all hardware video encode/decode on Chips&Media WAVE6 (`/dev/vpu`) and has no dedicated JPU JPEG silicon (`hw-jpeg` reports this cleanly).
  - **Cellular modem offline by default:** SLSI Kepler GNSS (`K042`) is hosted inside the Exynos 5400 (`cpif`) cellular modem; `headless-phone` keeps the cellular modem offline by default (never touching `modem`/`efs`), so `gnss-ctl nmea`/`fix` cleanly report `modem_state=OFFLINE` unless the modem is explicitly brought online.

### Pixel 4 (`flame` / Snapdragon 855 `sm8150`) & Xperia 1 IV (`pdx223` / Snapdragon 8 Gen 1 `sm8450`)

- **Pixel 4 (`flame`):** Mainline Linux `v7.3.8` + Debian 13 & Arch Linux ARM + Docker CE, Header v2 `boot` + 2-entry `dtbo` with AVB v1.0 hash footers, `gpt-ab` active-slot `mark-boot-ok` (`c2f2-0.5-8906123`) + verified same-slot OTA apply/rollback, early OLED shutoff (`panel-reset-hog` `GPIO_67`, ~1.3 W drop yielding positive PC USB charging), `qcom_wdt`, zero-blob read-only `super/vendor` + `modem_<slot>` staging, Wi-Fi 5 (`ath10k_snoc` with deterministic MAC), Bluetooth 5.0/BLE (`hci0`), Adreno 640 headless DRM GPU (`gpu-ctl`), **Qualcomm Venus 5.4 VPU** (`mfc-decode` H.264 1080p ~240 FPS / HEVC 480p ~1000 FPS / VP9 480p ~890 FPS / VP8 720p ~510 FPS; `mfc-encode` VP8 480p ~360 FPS / 720p ~169 FPS; automatic Frigate `h264_v4l2m2m` hardware decode), dual CS35L36 stereo speakers (`audio-ctl`), ST54J NCI 2.0 NFC (`nfc-ctl`), QMI LOC GNSS (`gnss-ctl`), PM8150L dual-tone torch (`flashlight`), physical buttons (`hw-buttons`), USB-C OTG + PD 3.0 + `ttyGS0`, `max1720x` fuel gauge + SM8150 `btop`, live Chromium WebUSB install, and cold-boot-verified Kismet, Frigate, and `t3os` examples ([guide](devices/flame/README.md)).
- **Sony Xperia 1 IV (`pdx223`):** Native mainline Linux `v7.3.8` + Debian 13 + Docker 29.10, active-slot `gpt-ab` (`8450-0001_X_Boot_SM8450_LA2.0_U_205` with XBL/ABL boot-chain verification) & same-slot OTA, live-verified WebUSB flasher, UFS 3.1, microSD (`mmc0`), OLED off, Wi-Fi 6E (`ath11k_pci` `wlan0`) + USB-C OTG monitor/injection Wi-Fi modules, Bluetooth 5.2/BLE (`hci0`), NFC (`nfc0`), QMI LOC GNSS, ALSA audio (WCD9385 + CS35L41 amps + AudioReach), Adreno 730 headless GPU (`/dev/dri/renderD128`), torch + RGB status LED (`flashlight rgb`), all 5 buttons (including 2-stage camera shutter), USB-C dual-role + Qi telemetry, ADSP/CDSP/SLPI/FastRPC + opt-in MPSS modem ([guide](devices/pdx223/README.md)).

### Hardware CLI Examples

> **Note:** The `--test-pattern`, container muxing (`.mp4`/`.mkv`), and JPEG/PNG auto-resize examples below use `ffmpeg` (`sudo apt install ffmpeg`). Raw `--raw-nv12` piping, SMFC JPEG, OpenCL GPU compute, AoC sensors, audio, haptics, radios, and raw `.rgb` TPU inference work out of the box.

#### 4K Hardware Video Encoding (`mfc-encode`)

Uses zero-copy `DMA-BUF` (`/dev/dma_heap/system` + `V4L2_MEMORY_DMABUF`) on Samsung Exynos MFC (`/dev/video7`), WAVE6 (`/dev/vpu`), or Venus V4L2 M2M:

```bash
# Hardware-encode a synthetic 4K HEVC MP4 test clip (or pass -i input.mp4 / rtsp://...)
sudo mfc-encode --test-pattern --width 3840 --height 2160 --fps 30 --duration 5 --codec hevc --bitrate 15M -o out_4k.mp4

# Raw NV12 pipe mode (zero ffmpeg wrapper overhead)
ffmpeg -i input.mp4 -pix_fmt nv12 -f rawvideo pipe:1 \
  | sudo mfc-encode --raw-nv12 -i - --width 1920 --height 1080 --codec h264 -o out.h264
```

#### Google Tensor Edge TPU & On-Device LLM (`tpu-ctl`, `lm-ctl`)

Compiles standard INT8 `.tflite` models on-device for Abrolhos (`raven`/`oriole`, `chip_type=5`) or Buenos (`rango` Tensor G5) and runs inference directly over `/dev/abrolhos` or `/dev/edgetpu-soc` without Android Binder or `servicemanager`. On Tensor G5 (`rango`), `lm-ctl` additionally runs open-source **LiteRT-LM** `.litertlm` models directly on the Buenos Edge TPU:

```bash
# Check TPU status & firmware counters
tpu-ctl status

# Prepare a Coral/Frigate SSD model (strips trailing CPU TFLite_Detection_PostProcess + DEQUANTIZE)
tpu-ctl strip-ssd ssdlite_mobiledet_coco_qat_postprocess.tflite mobiledet_tpu.tflite --meta mobiledet_tpu.json

# Precompile once to an Abrolhos .dgc executable (~0.8 s) and run object detection + NMS
sudo tpu-ctl compile mobiledet_tpu.tflite mobiledet_tpu.dgc
sudo tpu-ctl detect-ssd mobiledet_tpu.dgc --meta mobiledet_tpu.json --input photo.jpg --labels coco_labels.txt

# Or launch persistent stdin/stdout binary-frame worker (~3.3 ms/frame, ready for Frigate custom detectors)
sudo tpu-ctl serve mobiledet_tpu.dgc --power-state 6

# On Tensor G5 (rango): on-device LiteRT-LM LLM inference on the Buenos Edge TPU
sudo lm-ctl setup
sudo lm-ctl pull gemma3-1b
sudo lm-ctl chat /var/lib/headless-lm/models/Gemma3-1B-IT_int8_aot_ekv4096_G5.litertlm
```

#### Internal Camera ISP Capture (`camera-ctl`)

Drives the phone's rear (`0`, plus physical lenses `0.2` Wide / `0.3` Ultrawide / `0.4` 4× Telephoto on Pixel 6 Pro) and front (`1`) cameras directly through the hardware ISP (`/dev/lwis-*`) using in-place read-only loop mounting of the phone's own camera HAL APEX — with zero Android init, zero `servicemanager`, zero proprietary binary redistribution, a cross-process ISP hardware lock (`.hw.lock`), and up to **2 concurrent camera streams** inside a single `CameraProvider` process (`stream-multi`):

```bash
# Prepare ephemeral /run/headless-camera runtime + in-place APEX loop mount
sudo camera-ctl setup

# List logical & physical lenses (facing, focal length, active array, YUV resolutions)
sudo camera-ctl list-cameras

# Capture a single JPEG snapshot from any lens (e.g. 0.3 ultrawide, 0.4 telephoto, or 1 front)
sudo camera-ctl snapshot --camera 0.3 --width 1280 --height 720 -o photo.jpg

# Pipe live 720p NV12 frames directly into hardware Exynos MFC H.264 encoding
sudo camera-ctl stream --camera 0.3 --width 1280 --height 720 --fps 15 \
  | sudo mfc-encode --raw-nv12 -i - --width 1280 --height 720 --fps 15 --bitrate 2M --codec h264 -o live.h264
```

#### OpenCL GPU, AoC Sensors, GNSS, Codecs & Peripherals

```bash
# Unified hardware dashboard
sudo hw-status

# OpenCL 3.0 GPU: info, SAXPY + FP32 FMA GFLOPS benchmark, or custom .cl kernel
sudo gpu-ctl info
sudo gpu-ctl bench
sudo gpu-ctl run my_kernel.cl --kernel my_fn --size 65536

# AoC Context Hub: list all sensors or sample IMU / barometer / light / temps
sudo sensors-ctl list
sudo sensors-ctl read --sensors accel,gyro,mag,baro,light,prox,imu_temp,baro_temp

# Hardware video decode & SMFC hardware JPEG
sudo mfc-decode clip.mp4 --null
hw-jpeg encode frame.ppm -o frame.jpg --quality 90

# Radios, audio, optics & power
sudo bt-ctl scan --duration 6               # Bluetooth 5.x / BLE passive scan (or `attach` for hci0)
sudo nfc-ctl poll --timeout 10              # Zero-blob NCI 2.0 NFC tag polling
sudo uwb-ctl mesh-up --channel 9 --ipv6 fd00:dead::1/64
sudo gnss-ctl fix --timeout 15              # Dual-frequency L1+L5 GNSS + 1PPS (or QMI LOC)
sudo audio-ctl loopback-test --gain 8       # Dual speakers + built-in mics
sudo haptics-ctl effect 1 --gain 25         # Precision LRA crisp click
sudo tof-range read --samples 5             # Laser distance (mm)
sudo flashlight on --brightness 20 --duration 5
sudo wireless-power status                  # Qi RX & Battery Share RTX
sudo hw-buttons watch                       # Power / Vol+ / Vol- / Shutter events
```

## Example Projects (Deployment Commands)

- **All-in-One Frigate NVR ([examples/frigate/](examples/frigate/)):** Stock, unprivileged `ghcr.io/blakeblackshear/frigate:stable` using the Tensor Edge TPU via Frigate's `type: zmq` IPC detector (`tpu-zmq-bridge.py`) + 1–2 simultaneous internal cameras (`camera-ctl stream-multi` → Exynos MFC / WAVE6 H.264 → `go2rtc` at **0.78 W** for 1 camera / **1.30 W** for 2 cameras on `raven`), or external RTSP + Venus `h264_v4l2m2m` decode on `flame` / CPU & ONNX on `pdx223`. Deploy: `sudo bash examples/frigate/setup.sh --cameras ultrawide,telephoto` (see [examples/frigate/README.md](examples/frigate/README.md)).
- **t3os ([examples/t3os/](examples/t3os/)):** Unofficial community arm64 port of [`pingdotgg/t3os`](https://github.com/pingdotgg/t3os) (MIT) for Debian 13 and Arch Linux ARM on `headless-phone` — per-session isolated virtual X11 displays (`t3os-space` + TigerVNC + Openbox + `desktop_mcp.py`), `nftables` firewall, `net-watchdog`, Tailscale, and native arm64 T3 Code, AGY, Claude Code, Codex, and Chrome/Chromium while keeping `headless-phone`'s kernel, hardware CLIs, `charge-limit`, and `ttyGS0` recovery intact (tested live across cold reboots on `raven` Arch and `flame` Debian). Deploy: `sudo bash examples/t3os/setup.sh` (see [examples/t3os/README.md](examples/t3os/README.md)).
- **Kismet RF Observer & WIDS ([examples/kismet/](examples/kismet/)):** Official upstream [Kismet](https://www.kismetwireless.net/) on `pdx223`, `flame`, `raven`, and `rango` — self-contained `--portable` hotspot (`ap0`) + internal Wi-Fi/BLE scanning, or passive default mode with USB-C OTG external Wi-Fi adapters (`wlx*`), optional RTL-SDR (`rtl433`/`rtladsb`), onboard GNSS (`kismet-gnss.service`), metadata/WIDS-only logging, and `kismet-companion.service` + `kismet-tui` (RGB LED, physical buttons, serial/SSH TUI). Deploy: `sudo bash examples/kismet/setup.sh --portable` (see [examples/kismet/README.md](examples/kismet/README.md)).
- **KDE Plasma Desktop on Arch ([examples/kde-desktop/](examples/kde-desktop/)):** Opt-in KDE Plasma from Arch packages for devices with a working screen (verified on an 8 GB `xun` tablet from RAM boot, including touch login and `--uninstall` back to headless). Deploy: `sudo bash examples/kde-desktop/setup.sh` (see [examples/kde-desktop/README.md](examples/kde-desktop/README.md)).

## Safety & Recovery

- **A/B slot preservation:** Flash `headless-phone` to one slot (`a` or `b`) while keeping the opposite slot as a known-good boot fallback during kernel iteration. Note that `userdata` is shared across slots — returning to stock Android requires wiping/restoring `userdata` with a factory image.
- **Bootloader anti-rollback & A/B slot-success:** On Google Tensor devices, marking a slot successful (`DEVINFO_FLAG_SUCCESSFUL=1`) causes ABL to advance one-way, device-wide anti-rollback counters (`ap-ar-ns` / `ap-ar-s`) on the next boot. Always keep **both** A/B slots on the same bootloader version (`tools/update-firmware.py` handles this automatically). `mark-boot-ok` refuses to write A/B metadata unless `ssh.service` and a carrier-up global uplink are verified **and** the running bootloader matches `BOOTCTRL_ALLOW_BOOTLOADERS` (or, when ABL omits `androidboot.bootloader`, the booted slot's paired `abl_<slot>` + `xbl_<slot>` signed ELF SHA-256 digests match `BOOTCTRL_ALLOW_ABL_SHA256` / `BOOTCTRL_ALLOW_XBL_SHA256` with full UFS Boot LUN, GPT, MBN v7, SMEM, and zero-tail verification — enabled via `devinfo` on `raven` and active-slot `oriole`/`rango`, via `gpt-ab` on active-slot `flame` `c2f2-0.5-8906123` and active-slot `pdx223` `8450-0001_X_Boot_SM8450_LA2.0_U_205`, and kept `BOOTCTRL_BACKEND="none"` on experimental profiles such as `xun`).
- **Hardware watchdog:** `s3c2410_wdt` (GS101), `google_wdt` (Tensor G5 `rango`, dual `/dev/watchdog0` + `/dev/watchdog1`), `qcom_wdt` (Qualcomm mainline `flame`), or `softdog` (`pdx223`) loads in early boot to keep ABL's boot watchdog alive and hands off to `systemd` (`RuntimeWatchdogSec=30s`, `RebootWatchdogSec=2min`) so a wedged headless node automatically reboots.
- **Battery swelling protection & foldable hinge safety:** `charge-limit` configures `google,charger` sysfs limits on boot to cap battery charge between **55% and 70%** for safe 24/7 operation. On foldables (`rango`), `/etc/headless-phone/logind/90-headless-phone.conf` (symlinked into `/run/systemd/logind.conf.d/90-headless-phone.conf` at early boot via `/etc/tmpfiles.d/90-headless-logind.conf` to preserve OTA allowlist compatibility) sets `HandleLidSwitch=ignore` so closing the hinge (`hall_sensor` `SW_LID`) never suspends the server.
- **Recovery:** Hold **Volume Down** while rebooting (or use the USB `ttyGS0` serial console) to enter fastboot, switch slots (`fastboot --set-active=<a|b>`), or re-flash a boot image set.

## Documentation, Layout & Agent / Contributor Guides

- **[AGENTS.md](AGENTS.md) & [docs/device-parity-checklist.md](docs/device-parity-checklist.md)** — Authoritative engineering contract, non-negotiable safety/verification invariants, canonical CLI registry, and required 7-stage feature-parity checklist for contributors and coding agents porting new devices or examples
- **[CONTRIBUTING.md](CONTRIBUTING.md)** — PR workflow for adding `experimental` devices, promoting devices or Arch Linux ARM support to `verified`, and running local validation (`python3 tools/verify_device_profiles.py`, unit tests, `web/`, `docs-site/`)
- **[docs.headless-phone.funnyhat.club](https://docs.headless-phone.funnyhat.club/)** ([`docs-site/`](docs-site/README.md)) — Full project documentation site (Astro Starlight on Cloudflare Pages): quickstart, OTA updates, brownout guard, verified hardware subsystems, recipes, and porting guides
- **[docs/architecture.md](docs/architecture.md)** — System design, multi-device strategy, boot chain, and hardware notes
- **[docs/plan.md](docs/plan.md)** — Bring-up milestones, verification log, and hardware roadmap
- `devices/<codename>/` — Per-device kernel/boot profiles (`device.env`, `modules.boot`, `kernel.fragment`, `hardware-verification.json`) and device guides ([`devices/rango/README.md`](devices/rango/README.md), [`devices/flame/README.md`](devices/flame/README.md), [`devices/pdx223/README.md`](devices/pdx223/README.md), [`devices/oriole/README.md`](devices/oriole/README.md), [`devices/xun/README.md`](devices/xun/README.md)), with optional device overlays (`overlay/`) or Arch overlays (`arch/`)
- `kernel/`, `initramfs/`, `rootfs/` — Reproducible kernel, Android boot image, and rootfs builders (Debian, and Arch Linux ARM in `rootfs/arch/`)
- `packages/`, `apt/`, `pacman/`, `repo-worker/` — Native Debian (`arm64` `.deb`) and Arch Linux ARM (`aarch64`/`any` `.pkg.tar.zst`) package builders (`packages/{system,device,kernel,migrate,btop}/`, including Pixel/Qualcomm-aware `btop` patched from pinned upstream `aristocratos/btop` in `packages/btop/VERSIONS.env` plus upstream update checker `packages/btop/update_upstream.py`), GPG-signed static APT (`apt/build_repo.py`) and Pacman (`pacman/build_repo.py`) repository builders, zero-dependency 3-phase Cloudflare R2 publisher (`apt/publish_r2.py`), and Cloudflare Worker + Analytics Engine proxy (`repo-worker/`, `apt/repo_usage.py`) serving `https://repo.headless-phone.funnyhat.club/{apt,pacman}`
- `tools/` — Cross-platform host tools (`flash.py`, `mkconfig.py`, `update-firmware.py`, `verify_device_profiles.py`) and pure-C Binder-free shims/workers for Tensor Edge TPU (`tools/tpu/`), Pixel camera ISP (`tools/camera/`), Mali-G78 OpenCL (`tools/gpu/`), AoC USF sensors (`tools/sensors/`), and BCM47765 GNSS (`tools/gnss/`)
- `web/` — WebUSB browser flasher, first-boot setup installer, reproducible WASM `libext2fs`/`zstd` modules, and Cloudflare Pages Functions release proxy ([web/README.md](web/README.md))
- `examples/` — End-to-end recipes, including [t3os (arm64 Debian & Arch)](examples/t3os/), [Frigate NVR on Tensor Edge TPU + internal camera](examples/frigate/), [Kismet RF observer & WIDS](examples/kismet/), and [KDE Plasma desktop on Arch](examples/kde-desktop/)
- `tests/` — Unit test suite (`python -m unittest discover -s tests -v`)

## Licensing

- **Original `headless-phone` repository:** Build scripts, initramfs `init`, host tools, rootfs overlay units/configs, and documentation authored in this repository are licensed under the [GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)](LICENSE).
- **Kernel patches (`kernel/patches/`, `devices/<codename>/patches/`):** Patches targeting the Linux kernel are licensed under **GPL-2.0-only**, matching the Linux kernel.
- **Unofficial `t3os` arm64 recipe (`examples/t3os/`):** Scripts, arm64/multi-distro patches (`examples/t3os/patches/`), upstream sync helper, and docs under `examples/t3os/` are licensed under the **[MIT License](examples/t3os/LICENSE)** (not `AGPL-3.0-only`) so upstream [`pingdotgg/t3os`](https://github.com/pingdotgg/t3os) can adopt any fixes or improvements freely without copyleft obligations.
- **Published binary artifacts (CI & GitHub Releases):** Prebuilt boot bundles (`headless-phone-boot-<device>.tar.zst`), generic base rootfs images (`base-rootfs-{debian,arch}.simg.zst`), and per-device package bundles (`headless-phone-device-pkgs-<device>-<distro>.tar`) redistribute third-party open-source software under their respective licenses, accompanied by complete corresponding source archives from the same download location:
  - **Linux kernel, DTBs, and kernel modules (`GPL-2.0-only`):** Built from pinned GrapheneOS `kernel_pixel_6.1` + `kernel_common-6.1` (GS101), `kernel_pixel` `17-qpr2-muzel` + `kernel_common-6.18` (Tensor G5 `rango`, Linux `6.18.66 LTS`), or upstream stable mainline Linux `v7.3.8` (`flame` / `pdx223`) commits plus `kernel/patches/` (`kernel/patches/grapheneos-6.18/` for 6.18; `devices/<codename>/patches/` for mainline) and `kernel/headless.fragment` (+ optional `devices/<codename>/kernel.fragment`). Every published CI boot artifact (`workflow_dispatch` with `package_sources=true`) and GitHub Release uploads the complete patched kernel + out-of-tree module + build source archive (`kernel-source-<device>.tar.zst`, including resolved `kernel.config`, `build-info.txt`, `VERSIONS.env`, `headless.fragment`, and `patches/`), alongside `SOURCES-AND-LICENSES-boot-<device>.txt` (also embedded inside the boot bundle). Automatic PR and non-tag `master` CI runs are verification-only and do not upload binary artifacts.
  - **BusyBox (`GPL-2.0-only` / `GPL-2.0`) & `e2fsck` (`e2fsprogs`, `GPL-2` / `LGPL-2` / `LGPL-2.1` / `BSD-3-Clause`):** Initramfs embeds Ubuntu Ports `busybox-static:arm64` and pinned `e2fsck-static:arm64` (version & SHA-256 pinned in `kernel/VERSIONS.env` for boot-time ext4 check/repair); complete Debian/Ubuntu copyright files and full license texts (`GPL-2`, `LGPL-2`, `LGPL-2.1`) ship inside every boot bundle under `licenses/`, and their exact matching source packages (`busybox-source-<device>.tar.zst` and `e2fsprogs-source-<device>.tar.zst` covering `e2fsprogs` plus statically linked `util-linux` `libblkid`/`libuuid` and `glibc`) are uploaded alongside every published boot bundle artifact and attached to every GitHub Release.
  - **Debian 13 (`trixie`) & Docker Engine (`GPL`/`LGPL`/`Apache-2.0`/`MIT`/`BSD`, plus Debian `non-free-firmware` for `firmware-{realtek,qcom-soc,atheros,mediatek}`):** Every published base rootfs artifact and GitHub Release includes `rootfs-debian-source.tar` containing the exact matching Debian `main` + `Built-Using` source packages (`.dsc`, `.orig.tar.*`, `.debian.tar.*`) for every installed Debian `main` package, plus `SOURCES-AND-LICENSES-rootfs-debian.txt` containing the complete installed `dpkg` binary-to-source package manifest, Debian `deb-src` URLs, and Apache-2.0 Docker CE upstream source repositories.
  - **Arch Linux ARM (`raven`, `flame`, rolling):** Every published verified Arch base rootfs artifact (`workflow_dispatch` with `package_sources=true`) and GitHub Release includes `rootfs-arch-source.tar` (automatically split into `rootfs-arch-source-partNN.tar` if an archive would approach GitHub's 2 GiB limit) containing the exact-version corresponding source for every locally built PKGBUILD (`makepkg --allsource`), every copyleft-licensed package (GPL, LGPL, AGPL, GFDL, MPL, Sleepycat, etc., including any `linux-firmware-*` split package carrying a copyleft license), and every non-firmware package with a `custom` or unrecognized license — resolved at its exact matching commit in `archlinuxarm/PKGBUILDs` or exact version tag in upstream Arch Linux packaging with all upstream tarballs/VCS archives cryptographically verified against PKGBUILD checksums — alongside `SOURCES-AND-LICENSES-rootfs-arch.txt` listing the full installed `pacman` manifest and license classification policy.
  - **Pixel-aware `btop` (`Apache-2.0`) & native `headless-phone` Debian/Arch packages (`AGPL-3.0-only` / `GPL-2.0-only`):** Preinstalled in fresh rootfs images and published via the GPG-signed Cloudflare R2 APT (`https://repo.headless-phone.funnyhat.club/apt`) and Pacman (`https://repo.headless-phone.funnyhat.club/pacman`) repositories. `btop` / `headless-btop` is built from pinned upstream `aristocratos/btop` (version/SHA-256 in `packages/btop/VERSIONS.env`) plus `packages/btop/src/btop_pixel.hpp` and `packages/btop/patches/` (all `Apache-2.0`).
  - **Proprietary Android `/vendor` and `super` binaries are never redistributed:** stock `/vendor` firmware and bionic runtime files remain on the device's own `super` partition and are read strictly read-only at runtime.
