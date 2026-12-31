<img src="assets/icon.svg" width="64" height="64" alt="headless-phone">

# headless-phone

**Bare-metal Linux + Docker directly on repurposed smartphones** — no VM, no emulation, no Android userspace.

Debian is the default on every device. Devices can also support **Arch Linux ARM** on the same kernel and boot images — verified live on **Pixel 6 Pro (`raven`)** and **Pixel 4 (`flame`)**, and experimental on Redmi Pad SE (`xun`).

Turn cracked-screen or retired phones into silent, low-power Linux servers that behave like a Raspberry Pi and plug cleanly into USB-C docks or USB-C to Ethernet adaptors.

- **Documentation:** [docs.headless-phone.funnyhat.club](https://docs.headless-phone.funnyhat.club/) ([`docs-site/`](docs-site/README.md))
- **WebUSB Installer:** [headless-phone.funnyhat.club](https://headless-phone.funnyhat.club/) ([`web/`](web/README.md))

## Highlights *(verified live on Pixel 6 Pro `raven`, Pixel 6 `oriole`, Pixel 10 Pro Fold `rango`, Pixel 4 `flame`, & Xperia 1 IV `pdx223`)*

- **14.7 s cold boot** to full `systemd`, Docker Engine, SSH, and Wi-Fi 6 on `raven` (10.7 s on wired USB-C dock), plus full **Debian 13 + Docker 29.10.1 + Linux 6.18.66 LTS** live bring-up on Pixel 10 Pro Fold (`rango` / Tensor G5)
- **0.22 W idle** on `raven` with OLED CRTC shut off via DRM KMS (`VSYS_PWR_DISPLAY = 0.00 mW`, 5× lower than ABL splash); **dual inner+outer OLED panels** shut off automatically via DRM KMS (`display-off@card1`) on `rango`
- **936 Mbps wired Gigabit Ethernet** over USB-C docks (`r8152`, USB 3.0 hubs, simultaneous PD power sink), **Wi-Fi 6** (`bcmdhd4389`, `raven`), and **Wi-Fi 7** (`bcmdhd4390`, `rango`) over standard `nl80211` / `wpa_supplicant`
- **First-class Docker** — `docker-ce`, `containerd`, `buildx`, and `compose` on cgroups v2, OverlayFS, and `iptables-nft`
- **Zero proprietary Android blobs redistributed** — stock `/vendor` firmware and bionic runtime libraries remain on the device's own `super` partition and are accessed strictly read-only (`dm-linear` with AOSP `liblp` SHA-256 verification) at runtime (the Debian rootfs includes Debian's redistributable `non-free-firmware` `firmware-realtek` package for USB-C Ethernet NICs)
- **Full onboard hardware unlocked on pure Linux:**
  - **Pixel 6 Pro (`raven` / GS101 — 22/22 subsystems verified live via `hw-status`):** 16-rail `s2mpg10/11-odpm` power telemetry (`power-metrics`), **4K hardware H.264/HEVC/VP8/VP9/AV1 video decode & encode** (`mfc-decode` up to 464.7 FPS 1080p H.264 / 156.6 FPS 4K HEVC; `mfc-encode` up to 84.8 FPS 4K HEVC at 0.67 W SoC), **hardware JPEG codec** (`hw-jpeg`, 720p in 3.7 ms / 4K in 28.5 ms), **Mali-G78 MP20 OpenCL 3.0 GPU compute** (`gpu-ctl`, 20 CUs @ 848 MHz, **549.7 GFLOPS** FP32 / **21.5 GB/s** SAXPY), **Google Tensor Edge TPU** (`tpu-ctl`, ~300 FPS MobileDet COCO at 0.31 W TPU rail), **internal 4-lens camera ISP capture** (`camera-ctl`), **38 AoC Context Hub sensors** (`sensors-ctl`: IMU, barometer, magnetometer, light, proximity, temperatures), **stereo CS35L41 speakers + 3× MEMS mics** (`audio-ctl`), **CS40L25A precision haptics** (`haptics-ctl`), **Bluetooth 5.2/BLE** (`bt-ctl`), **NFC NCI 2.0** (`nfc-ctl`), **8 GHz UWB 6LoWPAN + FiRa** (`uwb-ctl`), **dual-frequency L1+L5 GNSS + 1PPS** (`gnss-ctl`), **VL53L3 laser ToF** (`tof-range`), **LM3644TT dual-LED torch** (`flashlight`), **Qi wireless RX & reverse Battery Share TX** (`wireless-power`), **`/dev/kvm` EL2 hypervisor**, physical buttons (`hw-buttons`), and a **turnkey Frigate NVR example** ([examples/frigate/](examples/frigate/))
  - **Pixel 4 (`flame` / Snapdragon 855 `sm8150` — mainline Linux `v7.3.8` + Debian 13 + Docker CE):** Header v2 `boot` + 2-entry `dtbo` with AVB v1.0 hash footers, `gpt-ab` active-slot `mark-boot-ok` (`c2f2-0.5-8906123`) + verified same-slot OTA apply/rollback, early OLED shutoff (`panel-reset-hog` `GPIO_67`, ~1.3 W drop yielding positive PC USB charging), `qcom_wdt`, zero-blob read-only `super/vendor` + `modem_<slot>` staging, Wi-Fi 5 (`ath10k_snoc` with deterministic MAC), Bluetooth 5.0/BLE (`hci0`), Adreno 640 headless DRM GPU (`gpu-ctl`), **Qualcomm Venus 5.4 VPU** (`mfc-decode` H.264 1080p ~240 FPS / HEVC 480p ~1000 FPS / VP9 480p ~890 FPS / VP8 720p ~510 FPS; `mfc-encode` VP8 480p ~360 FPS / 720p ~169 FPS; automatic Frigate `h264_v4l2m2m` hardware decode), dual CS35L36 stereo speakers (`audio-ctl`), ST54J NCI 2.0 NFC (`nfc-ctl`), QMI LOC GNSS (`gnss-ctl`), PM8150L dual-tone torch (`flashlight`), physical buttons (`hw-buttons`), USB-C OTG + PD 3.0 + `ttyGS0`, `max1720x` fuel gauge + SM8150 `btop`, live Chromium WebUSB install, and cold-boot-verified Kismet + Frigate examples ([guide](devices/flame/README.md))

## Supported Devices

`headless-phone` separates a **device-agnostic arm64 rootfs** (Debian, or Arch currently) from small declarative per-device profiles under `devices/<codename>/`.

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

### Operating Systems

| OS | Devices | Build |
|---|---|---|
| **Debian 13 (`trixie`)** | All (default) | `rootfs/build.sh <device>` |
| **Arch Linux ARM** | `raven`, `flame` (**verified live**); `xun` (experimental) | `rootfs/build.sh --distro arch <device>` |

Both systems boot the same kernel and provide the same hardware commands, `admin` account, Docker, and native package-managed OS & kernel updates (`apt` on Debian, `pacman` on Arch) backed by `boot-ctl` for A/B flashing and rollback. Arch uses `pacman` and NetworkManager. Each OS must pass its own hardware checks before entering default CI and GitHub Releases (complete GPL/copyleft corresponding source archives are built and published alongside every verified Arch image). See [`devices/flame/README.md`](devices/flame/README.md#build-and-flash) or [`devices/xun/README.md`](devices/xun/README.md#arch-linux-arm).

Both are headless by default. On an Arch device with a working screen, the optional [KDE Plasma example](examples/kde-desktop/README.md) turns it into a tablet or desktop.

Want to contribute a new `experimental` device profile or promote a device / Arch Linux ARM port to `verified`? See [CONTRIBUTING.md](CONTRIBUTING.md).

## Quick Start

> **Browser WebUSB Installer (`web/`):** On Chromium desktop browsers (Chrome, Edge, Brave), you can flash GitHub Releases or local builds directly over WebUSB with Raspberry Pi Imager-style `cloud-init` setup (client-side SHA-256 verification + WASM `libext2fs` seed injection, zero native tool installs). See [web/README.md](web/README.md) for local dev and Cloudflare Pages deployment.

### 1. Prerequisites

- A supported Pixel with an **unlocked bootloader** and stock GrapheneOS / factory firmware installed across **both** A/B slots (so `super`/`vendor` firmware blobs and matched bootloaders are present).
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
# rootfs/build.sh --distro arch xun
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
  > **Migrating an existing `<= v0.6.0` Debian phone off `os-upgrade`:** Run the one-time `headless-migrate-apt` transition helper (see [Updates & Rollback](https://headless-phone.funnyhat.club/operations/ota-updates/)) to switch to `https://repo.headless-phone.funnyhat.club/apt`, install the native `.deb` packages, and cleanly retire legacy unmanaged `/usr/local/*` duplicates while preserving local edits.
- **Arch Linux ARM (`sudo pacman -Syu`):** Fresh Arch Linux ARM images deliver the same unified package-native update model via the GPG-signed Cloudflare R2 Pacman repository at `https://repo.headless-phone.funnyhat.club/pacman/$arch` (`SigLevel = Required DatabaseRequired`, hosting `headless-phone-system`, `headless-phone-device-<codename>`, `headless-phone-kernel-<codename>`, and Pixel/Qualcomm-aware `headless-btop`). The device kernel metapackage (`headless-phone-kernel-<codename>`) invokes `boot-ctl` during package install/upgrade to flash its matched versioned kernel package (`headless-phone-kernel-<codename>-<kver>`, recording `pending-flash.json` on failure for `sudo boot-ctl flash --pending`), and a `PreTransaction` ALPM hook (`10-headless-phone-kernel-guard.hook`, `AbortOnFail`) blocks uninstalling any running, pending, or fallback kernel; after rebooting, remove only old kernels approved by `sudo boot-ctl check-removable <kver>` (e.g. `sudo pacman -Rns headless-phone-kernel-<codename>-<old-kver>`). Existing `<= v0.6.0` Arch devices can transition in place with `headless-migrate-pacman` (see [Updates & Rollback](https://headless-phone.funnyhat.club/operations/ota-updates/)).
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

## Hardware Acceleration & Onboard Peripherals

Every hardware CLI below is preinstalled in the Debian rootfs image and redistributes **zero proprietary Android `/vendor` or `super` binaries** (stock `/vendor` firmware and bionic runtime libraries remain on the phone's own read-only `super` partition and are extracted ephemerally at runtime into `/run/headless-*`; the base Debian rootfs includes Debian's redistributable `non-free-firmware` `firmware-realtek` package for USB-C Ethernet NICs).

Run **`sudo hw-status`** (or `--json`) for a single-command health dashboard across all **22** GS101 subsystems (`raven`) or **26** Tensor G5 subsystems (`rango`):

| Subsystem | Hardware / Kernel Node | CLI Tool | Verified Live Result (`raven`) |
|---|---|---|---|
| **Edge TPU (NPU)** | Google Tensor Abrolhos (`/dev/abrolhos`) | `tpu-ctl` | On-device TFLite → DGC compiler; MobileDet COCO 1.24 ms TPU / 3.3 ms pipe (~300 FPS, 0.31 W) |
| **GPU Compute** | ARM Mali-G78 MP20 (`/dev/mali0`) | `gpu-ctl` | OpenCL 3.0, 20 CUs @ 848 MHz, 11.5 GiB global mem, **549.7 GFLOPS** FP32, **21.5 GB/s** SAXPY |
| **Video Decode** | Exynos MFC (`/dev/video6`) | `mfc-decode` | Zero-copy DMA-BUF H.264/HEVC/VP8/VP9/AV1: **464.7 FPS** 1080p H.264, **156.6 FPS** 4K HEVC |
| **Video Encode** | Exynos MFC (`/dev/video7`) | `mfc-encode` | Zero-copy DMA-BUF H.264/HEVC/VP8/VP9: **251 FPS** 1080p H.264, **84.8 FPS** 4K HEVC (0.67 W) |
| **JPEG Codec** | Exynos SMFC (`/dev/video12`) | `hw-jpeg` | V4L2 USERPTR hardware JPEG encode/decode: 720p **3.7 ms** enc / **4.6 ms** dec, 4K **28.5 ms** enc |
| **Cameras (ISP)** | 4 sensors (`/dev/lwis-*`, APEX) | `camera-ctl` | Rear Wide (`0.2`), Ultrawide (`0.3`), 4× Tele (`0.4`), Front (`1`); 2-camera simultaneous `stream-multi` |
| **AoC Sensors** | AoC Context Hub (`/dev/acd-com.google.usf`) | `sensors-ctl` | **38 sensors**: LSM6DSR IMU, ICP-10101 baro, MMC56X3X mag, TMD3719 ALS/prox, VD6282 rear ALS, temps |
| **Stereo Audio** | Dual CS35L41 + 3× MEMS mics (ALSA) | `audio-ctl` | `google,aoc-snd-card` MMAP playback & capture; 880 Hz acoustic loopback **498.2× SNR** |
| **Haptics (LRA)** | Cirrus CS40L25A (`/sys/class/leds/vibrator`) | `haptics-ctl` | Firmware 10.7.9, 11 ROM waveforms + timed buzz with fail-safe `activate=0` teardown |
| **Bluetooth 5.2** | Broadcom BCM4389C1 (`/dev/ttySAC16`) | `bt-ctl` | 3 Mbps FastDownload (`BCM.hcd` in 1.69 s), native Linux `hci0` (`bt-init.service`) + BLE scan |
| **NFC Reader** | ST21NFC (`/dev/st21nfc`) | `nfc-ctl` | Zero-blob pure NCI 2.0 controller init & NFC-A/B/F/V RF discovery |
| **UWB (8 GHz)** | Qorvo DW3000 (`wpan0` / `phy0`) | `uwb-ctl` | 6LoWPAN IPv6 mesh (2.13 ms RTT on ch 9 @ 7.99 GHz), FiRa region status, 136 calibration keys |
| **Dual-Freq GNSS** | Broadcom BCM47765 (`/dev/ttyBCM`, 1PPS) | `gnss-ctl` | L1+L5 GPS/GLONASS/Galileo/BeiDou/QZSS/NavIC NMEA streaming + hardware `bbd_pps` 1PPS |
| **Laser ToF** | ST VL53L3 (`/dev/ispolin_ranging1`) | `tof-range` | 30 Hz multi-object millimeter laser ranging with sigma, SPAD, signal/ambient MCPS |
| **Dual-LED Torch** | TI LM3644TT (`/dev/lwis-flash-lm3644`) | `flashlight` | Independent dual-tone LED1/LED2 mA brightness control, blink, fail-safe auto-off on close |
| **Qi Wireless** | Renesas P9412 (`p9221` `8-003c`) | `wireless-power` | Qi RX telemetry + Reverse Battery Share TX (`rtx on/off` with battery SOC guard) |
| **Virtualization** | ARM64 EL2 KVM (`/dev/kvm`) | `90-headless-hw-access.rules` | `KVM_API_VERSION=12` (`kvm` group `0660`), DRM-secure MFC nodes locked `0600 root` |
| **Buttons / Power** | `gpio_keys`, `s2mpg10/11-odpm` | `hw-buttons`, `power-metrics`, `btop` | Power/Vol+/Vol- short & long-press triggers; 16-rail ODPM mW + Prometheus exporter; Pixel-aware `btop` (Mali-G78, Edge TPU, ODPM W, cluster temps, USB-PD) |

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

> **Note:** The `--test-pattern`, container muxing (`.mp4`/`.mkv`), and JPEG/PNG auto-resize examples below use `ffmpeg` (`sudo apt install ffmpeg`). Raw `--raw-nv12` piping, SMFC JPEG, OpenCL GPU compute, AoC sensors, audio, haptics, radios, and raw `.rgb` TPU inference work out of the box.

### 4K Hardware Video Encoding (`mfc-encode`)

Uses zero-copy `DMA-BUF` (`/dev/dma_heap/system` + `V4L2_MEMORY_DMABUF`) on Samsung Exynos MFC (`/dev/video7`):

```bash
# Hardware-encode a synthetic 4K HEVC MP4 test clip (or pass -i input.mp4 / rtsp://...)
sudo mfc-encode --test-pattern --width 3840 --height 2160 --fps 30 --duration 5 --codec hevc --bitrate 15M -o out_4k.mp4

# Raw NV12 pipe mode (zero ffmpeg wrapper overhead)
ffmpeg -i input.mp4 -pix_fmt nv12 -f rawvideo pipe:1 \
  | sudo mfc-encode --raw-nv12 -i - --width 1920 --height 1080 --codec h264 -o out.h264
```

### Google Tensor Edge TPU & On-Device LLM (`tpu-ctl`, `lm-ctl`)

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

### Internal Camera ISP Capture (`camera-ctl`)

Drives the phone's rear (`0`, plus physical lenses `0.2` Wide / `0.3` Ultrawide / `0.4` 4× Telephoto on Pixel 6 Pro) and front (`1`) cameras directly through the GS101 hardware ISP (`/dev/lwis-*`) using in-place read-only loop mounting of the phone's own camera HAL APEX — with zero Android init, zero `servicemanager`, zero proprietary binary redistribution, a cross-process ISP hardware lock (`.hw.lock`), and up to **2 concurrent camera streams** inside a single `CameraProvider` process (`stream-multi`):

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

### Mali-G78 MP20 OpenCL 3.0 GPU, AoC Sensors, GNSS, Codecs & Peripherals

```bash
# Unified 22-subsystem hardware dashboard
sudo hw-status

# Mali-G78 MP20 GPU: info, SAXPY + FP32 FMA GFLOPS benchmark, or custom .cl kernel
sudo gpu-ctl info
sudo gpu-ctl bench
sudo gpu-ctl run my_kernel.cl --kernel my_fn --size 65536

# AoC Context Hub: list all 38 sensors or sample IMU / barometer / light / temps
sudo sensors-ctl list
sudo sensors-ctl read --sensors accel,gyro,mag,baro,light,prox,imu_temp,baro_temp

# Exynos MFC hardware video decode & SMFC hardware JPEG
sudo mfc-decode clip.mp4 --null
hw-jpeg encode frame.ppm -o frame.jpg --quality 90

# Radios, audio, optics & power
sudo bt-ctl scan --duration 6               # Bluetooth 5.2 / BLE passive scan (or `attach` for hci0)
sudo nfc-ctl poll --timeout 10              # Zero-blob NCI 2.0 NFC tag polling
sudo uwb-ctl mesh-up --channel 9 --ipv6 fd00:dead::1/64
sudo gnss-ctl fix --timeout 15              # Dual-frequency L1+L5 GNSS + 1PPS
sudo audio-ctl loopback-test --gain 8       # Dual CS35L41 speakers + 3x MEMS mics
sudo haptics-ctl effect 1 --gain 25         # CS40L25A LRA crisp click
sudo tof-range read --samples 5               # ST VL53L3 laser distance (mm)
sudo flashlight on --brightness 20 --duration 5
sudo wireless-power status              # Qi RX & Battery Share RTX
sudo hw-buttons watch                      # Power / Vol+ / Vol- events
```

### Example Project: All-in-One Frigate NVR ([examples/frigate/](examples/frigate/))

Turn a single Pixel 6 / 6 Pro into a ~1 W AI NVR running stock, unprivileged `ghcr.io/blakeblackshear/frigate:stable`:

- Uses **Google Tensor Edge TPU (`/dev/abrolhos`)** via Frigate's built-in `type: zmq` IPC detector (`tpu-zmq-bridge.py`), auto-compiling Frigate's bundled `/cpu_model.tflite` on-device in 0.71 s (3.68 ms burst / ~272 FPS).
- Streams **1 or 2 user-chosen internal phone cameras simultaneously** (e.g. `--cameras ultrawide,telephoto` or `--cameras rear,front`, or `--no-camera` for external RTSP only) via `camera-ctl stream-multi` → 2× Exynos MFC H.264 (`/dev/video7`) → Frigate's built-in `go2rtc` RTSP server, drawing **0.78 W** (1 camera) or **1.30 W** (2 simultaneous cameras) total SoC ODPM power while running live detection, recording, and Web UI.
- See [examples/frigate/README.md](examples/frigate/README.md) for sensor specs, benchmarks, and deployment (`sudo bash examples/frigate/setup.sh --cameras ultrawide,telephoto`).

### Example Project: Kismet RF Observer & WIDS ([examples/kismet/](examples/kismet/))

Turn a Sony Xperia 1 IV (`pdx223`), Google Pixel 4 (`flame`), Pixel 6 Pro (`raven`), or Pixel 10 Pro Fold (`rango`) into a low-power wireless device/MAC observer and defensive WIDS running official upstream [Kismet](https://www.kismetwireless.net/) (Debian 13 `trixie` `arm64` APT):

- **Self-contained `--portable` mode (100% internal hardware):** Broadcasts a local WPA2 hotspot on virtual `ap0` (`10.42.0.1/24` via `hostapd` + isolated `dnsmasq` alongside managed `wlan0`) for the Kismet Web UI, feeds internal `iw dev wlan0 scan` AP results into Kismet's Wi-Fi Scanning Mode API (`scanreport` token), enables onboard Bluetooth 5.2 (`hci0`), and pre-provisions random admin + hotspot credentials.
- **Zero-transmit passive mode (default):** Auto-detects external USB-C OTG Wi-Fi adapters (`wlx*`, using pre-installed `mt76*`/`ath9k_htc`/`rt2800usb`/`rtw88_*` drivers while protecting management `wlan0`), optional USB-C RTL-SDR dongles (`rtl433`/`rtladsb`), and onboard GNSS (`gnss-ctl` → `kismet-gnss.service`), binding `127.0.0.1:2501` for safe SSH-tunnel enrollment.
- Configures metadata & WIDS-only logging (`log_types=kismet`, `kis_log_packets=false`, `dot11_keep_eapol=false`) and includes a lightweight hardware companion (`kismet-companion.service` + `kismet-tui`) for the Sony Xperia 1 IV RGB notification LED (`flashlight rgb`), physical buttons (`hw-buttons`), SSH/serial TUI, and auto-detected `/dev/fb0`/KMS displays.
- See [examples/kismet/README.md](examples/kismet/README.md) for deployment (`sudo bash examples/kismet/setup.sh --portable`).

### Example Project: KDE Plasma Desktop on Arch ([examples/kde-desktop/](examples/kde-desktop/))

Your device, your space: this is one example of what to do with an Arch install on a device with a screen. `sudo bash examples/kde-desktop/setup.sh` installs KDE Plasma from the Arch packages, with tablet defaults for the Redmi Pad SE (`xun`), and `--uninstall` goes back to headless. Verified on an 8 GB `xun` tablet (Huaxing panel) from a `fastboot boot` rootfs, including both autologin and `--no-autologin` touch login. See [examples/kde-desktop/README.md](examples/kde-desktop/README.md).

## Safety & Recovery

- **A/B slot preservation:** Flash `headless-phone` to one slot (`a` or `b`) while keeping the opposite slot as a known-good boot fallback during kernel iteration. Note that `userdata` is shared across slots — returning to stock Android requires wiping/restoring `userdata` with a factory image.
- **Bootloader anti-rollback & A/B slot-success:** On Google Tensor devices, marking a slot successful (`DEVINFO_FLAG_SUCCESSFUL=1`) causes ABL to advance one-way, device-wide anti-rollback counters (`ap-ar-ns` / `ap-ar-s`) on the next boot. Always keep **both** A/B slots on the same bootloader version (`tools/update-firmware.py` handles this automatically). `mark-boot-ok` refuses to write A/B metadata unless `ssh.service` and a carrier-up global uplink are verified **and** the running bootloader matches `BOOTCTRL_ALLOW_BOOTLOADERS` (or, when ABL omits `androidboot.bootloader`, the booted slot's paired `abl_<slot>` + `xbl_<slot>` signed ELF SHA-256 digests match `BOOTCTRL_ALLOW_ABL_SHA256` / `BOOTCTRL_ALLOW_XBL_SHA256` with full UFS Boot LUN, GPT, MBN v7, SMEM, and zero-tail verification — enabled via `devinfo` on `raven` and active-slot `oriole`/`rango`, via `gpt-ab` on active-slot `flame` `c2f2-0.5-8906123` and active-slot `pdx223` `8450-0001_X_Boot_SM8450_LA2.0_U_205`, and kept `BOOTCTRL_BACKEND="none"` on experimental profiles such as `xun`).
- **Hardware watchdog:** `s3c2410_wdt` (GS101), `google_wdt` (Tensor G5 `rango`, dual `/dev/watchdog0` + `/dev/watchdog1`), `qcom_wdt` (Qualcomm mainline `flame`), or `softdog` (`pdx223`) loads in early boot to keep ABL's boot watchdog alive and hands off to `systemd` (`RuntimeWatchdogSec=30s`, `RebootWatchdogSec=2min`) so a wedged headless node automatically reboots.
- **Battery swelling protection & foldable hinge safety:** `charge-limit` configures `google,charger` sysfs limits on boot to cap battery charge between **55% and 70%** for safe 24/7 operation. On foldables (`rango`), `/etc/headless-phone/logind/90-headless-phone.conf` (symlinked into `/run/systemd/logind.conf.d/90-headless-phone.conf` at early boot via `/etc/tmpfiles.d/90-headless-logind.conf` to preserve OTA allowlist compatibility) sets `HandleLidSwitch=ignore` so closing the hinge (`hall_sensor` `SW_LID`) never suspends the server.
- **Recovery:** Hold **Volume Down** while rebooting (or use the USB `ttyGS0` serial console) to enter fastboot, switch slots (`fastboot --set-active=<a|b>`), or re-flash a boot image set.

## Documentation & Layout

- **[docs.headless-phone.funnyhat.club](https://docs.headless-phone.funnyhat.club/)** ([`docs-site/`](docs-site/README.md)) — Full project documentation site (Astro Starlight on Cloudflare Pages): quickstart, OTA updates, brownout guard, all 22 verified hardware subsystems, Frigate NVR, and porting guides
- [docs/architecture.md](docs/architecture.md) — System design, multi-device strategy, boot chain, and hardware notes
- [docs/device-parity-checklist.md](docs/device-parity-checklist.md) & [AGENTS.md](AGENTS.md) — Required 7-stage feature-parity checklist and contributor/agent invariants for porting new devices
- [CONTRIBUTING.md](CONTRIBUTING.md) — PR workflow for adding `experimental` devices, promoting devices or Arch Linux ARM support to `verified`, and running local validation
- [docs/plan.md](docs/plan.md) — Bring-up milestones, verification log, and hardware roadmap
- `devices/<codename>/` — Per-device kernel/boot profiles (`device.env`, `modules.boot`, `kernel.fragment`) and device guides ([`devices/rango/README.md`](devices/rango/README.md), [`devices/flame/README.md`](devices/flame/README.md), [`devices/pdx223/README.md`](devices/pdx223/README.md), [`devices/xun/README.md`](devices/xun/README.md)), with optional files for one device (`overlay/`) or for Arch on it (`arch/`)
- `kernel/`, `initramfs/`, `rootfs/` — Reproducible kernel, Header v4 boot image, and rootfs builders (Debian, and Arch Linux ARM in `rootfs/arch/`)
- `packages/`, `apt/`, `pacman/`, `repo-worker/` — Native Debian (`arm64` `.deb`) and Arch Linux ARM (`aarch64`/`any` `.pkg.tar.zst`) package builders (`packages/{system,device,kernel,migrate,btop}/`, including Pixel/Qualcomm-aware `btop` patched from pinned upstream `aristocratos/btop` in `packages/btop/VERSIONS.env` plus upstream update checker `packages/btop/update_upstream.py`), GPG-signed static APT (`apt/build_repo.py`) and Pacman (`pacman/build_repo.py`) repository builders, zero-dependency 3-phase Cloudflare R2 publisher (`apt/publish_r2.py`), and Cloudflare Worker + Analytics Engine proxy (`repo-worker/`, `apt/repo_usage.py`) serving `https://repo.headless-phone.funnyhat.club/{apt,pacman}`
- `tools/` — Cross-platform host tools (`flash.py`, `mkconfig.py`, `update-firmware.py`) and pure-C Binder-free shims/workers for Tensor Edge TPU (`tools/tpu/`), Pixel camera ISP (`tools/camera/`), Mali-G78 OpenCL (`tools/gpu/`), AoC USF sensors (`tools/sensors/`), and BCM47765 GNSS (`tools/gnss/`)
- `web/` — WebUSB browser flasher, first-boot setup installer, reproducible WASM `libext2fs`/`zstd` modules, and Cloudflare Pages Functions release proxy ([web/README.md](web/README.md))
- `examples/` — End-to-end recipes, including [t3os Agent Host (unofficial arm64 port, Debian & Arch)](examples/t3os/), [Frigate NVR on Tensor Edge TPU + internal camera](examples/frigate/), [Kismet RF observer & WIDS](examples/kismet/), and [KDE Plasma desktop on Arch](examples/kde-desktop/)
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
