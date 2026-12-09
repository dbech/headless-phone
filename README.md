<img src="assets/icon.svg" width="64" height="64" alt="headless-phone">

# headless-phone

**Bare-metal Debian 13 (`trixie`) arm64 + Docker directly on repurposed smartphones** — no VM, no emulation, no Android userspace.

Turn cracked-screen or retired Pixel phones into silent, low-power Linux servers that behave like a Raspberry Pi and plug cleanly into USB-C docks or USB-C to Ethernet adaptors.

- **Documentation:** [docs.headless-phone.funnyhat.club](https://docs.headless-phone.funnyhat.club/) ([`docs-site/`](docs-site/README.md))
- **WebUSB Installer:** [headless-phone.funnyhat.club](https://headless-phone.funnyhat.club/) ([`web/`](web/README.md))

## Highlights *(verified live on Pixel 6 Pro `raven`)*

- **14.7 s cold boot** to full `systemd`, Docker Engine, SSH, and Wi-Fi 6 (10.7 s on wired USB-C dock)
- **0.22 W idle** with OLED CRTC shut off via DRM KMS (`VSYS_PWR_DISPLAY = 0.00 mW`, 5× lower than ABL splash)
- **936 Mbps wired Gigabit Ethernet** over USB-C docks (`r8152`, USB 3.0 hubs, simultaneous PD power sink) and **Wi-Fi 6** (`bcmdhd4389` over standard `nl80211` / `wpa_supplicant`)
- **First-class Docker** — `docker-ce`, `containerd`, `buildx`, and `compose` on cgroups v2, OverlayFS, and `iptables-nft`
- **Zero proprietary Android blobs redistributed** — stock `/vendor` firmware and bionic runtime libraries remain on the device's own `super` partition and are accessed strictly read-only (`dm-linear` with AOSP `liblp` SHA-256 verification) at runtime (the Debian rootfs includes Debian's redistributable `non-free-firmware` `firmware-realtek` package for USB-C Ethernet NICs)
- **Full onboard hardware unlocked on pure Linux (22/22 subsystems verified live via `hw-status`)** — 16-rail `s2mpg10/11-odpm` power telemetry (`power-metrics`), **4K hardware H.264/HEVC/VP8/VP9/AV1 video decode & encode** (`mfc-decode` up to 464.7 FPS 1080p H.264 / 156.6 FPS 4K HEVC; `mfc-encode` up to 84.8 FPS 4K HEVC at 0.67 W SoC), **hardware JPEG codec** (`hw-jpeg`, 720p in 3.7 ms / 4K in 28.5 ms), **Mali-G78 MP20 OpenCL 3.0 GPU compute** (`gpu-ctl`, 20 CUs @ 848 MHz, **549.7 GFLOPS** FP32 / **21.5 GB/s** SAXPY), **Google Tensor Edge TPU** (`tpu-ctl`, ~300 FPS MobileDet COCO at 0.31 W TPU rail), **internal 4-lens camera ISP capture** (`camera-ctl`), **38 AoC Context Hub sensors** (`sensors-ctl`: IMU, barometer, magnetometer, light, proximity, temperatures), **stereo CS35L41 speakers + 3× MEMS mics** (`audio-ctl`), **CS40L25A precision haptics** (`haptics-ctl`), **Bluetooth 5.2/BLE** (`bt-ctl`), **NFC NCI 2.0** (`nfc-ctl`), **8 GHz UWB 6LoWPAN + FiRa** (`uwb-ctl`), **dual-frequency L1+L5 GNSS + 1PPS** (`gnss-ctl`), **VL53L3 laser ToF** (`tof-range`), **LM3644TT dual-LED torch** (`flashlight`), **Qi wireless RX & reverse Battery Share TX** (`wireless-power`), **`/dev/kvm` EL2 hypervisor**, physical buttons (`hw-buttons`), and a **turnkey Frigate NVR example** ([examples/frigate/](examples/frigate/))

## Supported Devices

`headless-phone` separates a **device-agnostic Debian arm64 rootfs** from small declarative per-device profiles under `devices/<codename>/`.

| Device | Codename | SoC / Kernel Backend | Status | Notes |
|---|---|---|---|---|
| **Google Pixel 6 Pro** | `raven` | Tensor GS101 / `grapheneos-6.1` (`raviole`) | **Verified live** | Wired GigE, Wi-Fi 6, Docker, `devinfo` A/B slot-success, OLED off, charge cap, watchdog |
| **Sony Xperia 1 IV** | `pdx223` | Snapdragon 8 Gen 1 (`sm8450`) / `mainline` (`v7.3.8`) | **Verified live** | Native mainline Linux `7.3.8` + bare-metal Debian 13 (`trixie`) + Docker 29.10, UFS 3.1, microSD (`mmc0`), OLED off, Wi-Fi 6E (`ath11k_pci` `wlan0`) + USB-C OTG monitor/injection Wi-Fi modules, Bluetooth 5.2/BLE (`hci0`), NFC (`nfc0`), ALSA audio (WCD9385 + CS35L41 amps + AudioReach), Adreno 730 headless GPU (`/dev/dri/renderD128`), torch + RGB LEDs, all 5 buttons, USB-C dual-role + Qi telemetry, ADSP/CDSP/SLPI/FastRPC + opt-in MPSS modem, WebUSB flasher & CI |
| **Google Pixel 6** | `oriole` | Tensor GS101 / `grapheneos-6.1` (`raviole`) | **Profile ready** | Shares `raviole` Kleaf target & Header v4 layout; awaiting hardware verification (`BOOTCTRL_BACKEND="none"`) |
| **Xiaomi Redmi Pad SE (11")** | `xun` | Snapdragon 680 (`sm6225`) / `mainline` (`7.2.9`) | **Experimental (profile ready)** | Mainline `sm6225-mainline` 7.2.9 + Header v4 (`boot` + `init_boot` + `vendor_boot` + `dtbo`), eMMC 5.1, microSD, IPS backlight shutoff, WCN3990 Wi-Fi / WCN3950 BT, Adreno 610, Venus 6.0; awaiting live bring-up ([`devices/xun/BRINGUP-GUIDE.md`](devices/xun/BRINGUP-GUIDE.md)) |
| **Pixel 7–9 & 10a** | `pantah`, `lynx`, `shusky`, `akita`, `caimito`, `tegu`, ... | Tensor GS201–G4 / `grapheneos-6.1` | Planned | Same kernel tree & fragment; Header v4 with separate `init_boot` |
| **Pixel 10 series** | `rango`, `mustang`, `blazer`, `frankel` | Tensor G5 / `grapheneos-6.18` | Planned | Kleaf 6.18 backend with `init_boot` |
| **Other mainline Linux phones** | e.g. `flame` (Pixel 4), future mainline `gs101` | Upstream Linux (`mainline`) | Planned | Standard `Image`/`Image.gz` + DTBs sharing the same Debian rootfs and flasher |

## Quick Start

> **Browser WebUSB Installer (`web/`):** On Chromium desktop browsers (Chrome, Edge, Brave), you can flash GitHub Releases or local builds directly over WebUSB with Raspberry Pi Imager-style `cloud-init` setup (client-side SHA-256 verification + WASM `libext2fs` seed injection, zero native tool installs). See [web/README.md](web/README.md) for local dev and Cloudflare Pages deployment.

### 1. Prerequisites

- A supported Pixel with an **unlocked bootloader** and stock GrapheneOS / factory firmware installed across **both** A/B slots (so `super`/`vendor` firmware blobs and matched bootloaders are present).
- Host machine (Linux or Windows) with:
  - Android Platform Tools (`fastboot` ≥ 35.0.1)
  - Python 3.10+
  - `zstd` (and `tar` with `--zstd` support) to unpack prebuilt CI / Release archives
  - `e2fsprogs` (`debugfs`) and `android-sdk-libsparse-utils` (`simg2img`, `img2simg`) on Linux — or WSL with those packages on Windows — when converting `userdata-<device>.simg` to raw `.ext4` and injecting flash-time `cloud-init` config
  - Optional: `pip install pyyaml` if provisioning from a YAML file (`--config node.yaml`)

### 2. Download CI / Release Artifacts (or Build Locally)

#### Option 1: Download prebuilt CI / Release artifacts

Each GitHub Release and CI build publishes:

- `headless-phone-boot-raven.tar.zst` — matched `boot.img`, `vendor_boot.img`, `dtbo.img`, `modules-*.tar.zst`, `kernel.config`, and `SOURCES-AND-LICENSES.txt`
- `userdata-raven.simg.zst` — compressed Android sparse ext4 Debian 13 arm64 + Docker rootfs
- Corresponding source archives and license notices (`kernel-source-raven.tar.zst`, `busybox-source-raven.tar.zst`, `rootfs-debian-source-raven.tar`, and `SOURCES-AND-LICENSES-*.txt`)
- Checksums: **GitHub Releases** publish one combined `SHA256SUMS.txt` covering all assets; **GitHub Actions CI runs** publish a separate `SHA256SUMS.txt` inside each artifact (`boot-bundle-raven/SHA256SUMS.txt` and `rootfs-raven/SHA256SUMS.txt`)

Unpack the release archives before flashing:

```bash
# Optional: verify checksums of downloaded files
# (For a GitHub Release, use the single combined SHA256SUMS.txt;
#  for CI artifacts, verify inside each extracted artifact directory.)
sha256sum -c --ignore-missing SHA256SUMS.txt

# Extract matched boot set (boot.img, vendor_boot.img, dtbo.img, ...)
mkdir -p boot-raven
tar --zstd -xf headless-phone-boot-raven.tar.zst -C boot-raven/

# Decompress sparse rootfs (can be flashed directly for Option A wired DHCP)
zstd -d userdata-raven.simg.zst

# Only needed for Option B/C (flash-time NoCloud Wi-Fi/SSH seed with tools/flash.py):
# Convert sparse -> raw ext4 (requires android-sdk-libsparse-utils on Linux or WSL)
simg2img userdata-raven.simg rootfs-raven.ext4
```

#### Option 2: Build locally on Linux

Build from source on a Linux host (userns or root, `gcc` + `g++-14` on arm64, or `gcc-aarch64-linux-gnu` + `g++-14-aarch64-linux-gnu` + `qemu-user-static` on x86_64):

```bash
# 1. Build pinned GrapheneOS 6.1 kernel + headless.fragment + signed modules
kernel/build.sh raven

# 2. Package matched Android Header v4 boot.img, vendor_boot.img, dtbo.img
initramfs/build.sh raven

# 3. Build rootless, secret-free Debian 13 arm64 + Docker rootfs images
rootfs/build.sh raven
```

*(Substitute `oriole` for Pixel 6. Local build outputs land in `out/<device>/boot/` and `out/<device>/rootfs/`.)*

### 3. Flash

Boot the phone into fastboot mode (hold **Volume Down** during reboot) and preview with `--dry-run` before writing. The examples below use the unpacked CI / Release paths (`boot-raven/`, `userdata-raven.simg`, `rootfs-raven.ext4`); if you built locally, substitute `out/raven/boot` and `out/raven/rootfs/...`.

> **First-time AVB note:** If AVB verification is still enabled on the target slot, pass `--vbmeta path/to/stock-vbmeta.img` on your first flash to disable verity/verification on that slot (`vbmeta_<slot>`).

#### Option A: Zero-config wired DHCP *(plug into a USB-C Ethernet adapter or PD dock)*

You can flash the decompressed sparse `userdata-raven.simg` directly without converting to raw `.ext4`:

```bash
python tools/flash.py \
  --boot-dir boot-raven \
  --slot b \
  --userdata userdata-raven.simg \
  --reboot
```

Ships with `openssh-server`, DHCPv4/IPv6 SLAAC, mDNS, NTP (`systemd-timesyncd`), and default credentials `pixel` / `headless` (change on first login).

#### Option B: Wi-Fi + SSH key via flash-time NoCloud seed *(keeps password fallback)*

Use the raw `.ext4` image whenever injecting pre-first-boot `cloud-init` config (`simg2img userdata-raven.simg rootfs-raven.ext4` from a release download, or `out/raven/rootfs/rootfs-raven.ext4` from a local build):

```bash
python tools/flash.py \
  --boot-dir boot-raven \
  --slot b \
  --userdata rootfs-raven.ext4 \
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
  --userdata rootfs-raven.ext4 \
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
  ssh pixel@<hostname>.local
  ```
  Unseeded installs automatically generate a unique per-device hostname (`<codename>-<last-6-of-serial>.local`, e.g. `raven-a1b2c3.local`), unique `/etc/machine-id`, and unique SSH host keys on first boot, then expand `/` online to fill `userdata`.
- **Over USB recovery console (`ttyGS0`):**
  Plug the phone into any PC with a standard USB-C cable. The dual-role USB helper (`usb-role`) binds a `configfs` CDC ACM gadget (`0525:a4a7`) exposing a login prompt on `/dev/ttyGS0` (`/dev/ttyACM0` on Linux, COM port on Windows) for offline triage or fixing network configs.

### 5. Keeping Updated

- **Kernel, boot images & `headless-phone` tools (on-device OTA):** Use `os-upgrade` directly on the phone to fetch verified GitHub Release boot + system bundles, preserve customized `/etc/` configs, and support A/B rollback:
  ```bash
  sudo os-upgrade status
  sudo os-upgrade check
  sudo os-upgrade apply --dry-run
  sudo os-upgrade apply            # applies boot + system overlay; reboot to activate
  sudo os-upgrade rollback         # reverts to the prior backup if needed
  ```
  > **Upgrading from `v0.2.0` or pre-rename builds:**
  > - `v0.2.0` predates `os-upgrade` — either re-flash via the Web Installer / `tools/flash.py`, or copy `os-upgrade` + `headless_{bootctrl,bootimg}.py` onto the node to apply a release system bundle once.
  > - Applying the renamed system bundle over an unmanifested `v0.2.0` rootfs migrates systemd units, udev rules, and cloud-init drop-ins in place, while leaving the old unused `headless-*` executables in `/usr/local/{bin,sbin}` untouched because no prior system manifest exists to orphan-clean them safely.
  > - On pre-rename `master` builds (`4e84a77`) that shipped `headless-update.py`, the first upgrade hop runs the pre-rename updater binary (which does not yet carry over optional `headless-bt.service` enablement or preserve legacy Frigate CLIs). Either invoke the new `os-upgrade` directly for the rename hop, or re-enable `bt-init.service` and re-run `sudo bash examples/frigate/setup.sh ...` right after upgrading.
- **Debian OS, Docker Engine & Pixel-aware `btop`:** Standard APT updates directly on the phone. Fresh rootfs images preinstall Pixel-aware `btop` and preconfigure the GPG-signed `headless-phone` APT repository at `https://dbech.github.io/headless-phone/apt/` with a `btop`-scoped `Pin-Priority: 900`; OTA updates on existing devices configure the repository and pin automatically, so `sudo apt update && sudo apt install btop` installs or upgrades to the Pixel hardware telemetry build (and `sudo apt upgrade` prefers it over Debian's default archive). To opt out of automatic APT repo syncing on a device, create `/etc/headless-phone/apt/disabled` or run `sudo systemctl disable --now apt-repo-sync.service`:
  ```bash
  sudo apt update && sudo apt upgrade
  ```
  *(On devices flashed from older images before `systemd-timesyncd` was baked in, if `apt update` fails OpenPGP/TLS date checks due to clock skew, set the UTC clock once with `sudo date -u -s "YYYY-MM-DD HH:MM:SS"` and run `sudo apt update && sudo apt install -y systemd-timesyncd`.)*
- **Stock bootloader, radio & `/vendor` firmware blobs:** Use `tools/update-firmware.py` with an unpacked, signature-verified GrapheneOS or Google factory image directory. It updates `bootloader` across both A/B slots safely (`--slot=other` + `reboot-bootloader`), updates `radio`, and refreshes `super` **without touching `userdata`, `metadata`, `boot`, `vendor_boot`, or `dtbo`**:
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

## Hardware Acceleration & Onboard Peripherals *(Pixel 6 Pro `raven`)*

Every hardware CLI below is preinstalled in the Debian rootfs image and redistributes **zero proprietary Android `/vendor` or `super` binaries** (stock `/vendor` firmware and bionic runtime libraries remain on the phone's own read-only `super` partition and are extracted ephemerally at runtime into `/run/headless-*`; the base Debian rootfs includes Debian's redistributable `non-free-firmware` `firmware-realtek` package for USB-C Ethernet NICs).

Run **`sudo hw-status`** (or `--json`) for a single-command health dashboard across all **22** onboard subsystems:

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

### Google Tensor Edge TPU (`tpu-ctl`)

Compiles standard INT8 `.tflite` models on-device for Abrolhos (`chip_type=5`) and runs inference directly over `/dev/abrolhos` without Android Binder or `servicemanager`:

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

## Safety & Recovery

- **A/B slot preservation:** Flash `headless-phone` to one slot (`a` or `b`) while keeping the opposite slot as a known-good boot fallback during kernel iteration. Note that `userdata` is shared across slots — returning to stock Android requires wiping/restoring `userdata` with a factory image.
- **Bootloader anti-rollback warning:** On Google Tensor devices, marking a slot successful (`DEVINFO_FLAG_SUCCESSFUL=1`) causes ABL to advance one-way, device-wide anti-rollback counters (`ap-ar-ns` / `ap-ar-s`) on the next boot. Always keep **both** A/B slots on the same bootloader version (`tools/update-firmware.py` handles this automatically). `mark-boot-ok` refuses to write `devinfo` unless `ssh.service` and a carrier-up global uplink are verified **and** the running bootloader matches `BOOTCTRL_ALLOW_BOOTLOADERS` (kept `BOOTCTRL_BACKEND="none"` on unverified profiles like `oriole`).
- **Hardware watchdog:** `s3c2410_wdt` loads in Stage 1 initramfs to keep ABL's ~180 s boot watchdog alive and hands off to `systemd` (`RuntimeWatchdogSec=30s`, `RebootWatchdogSec=2min`) so a wedged headless node automatically reboots.
- **Battery swelling protection:** `charge-limit` configures `google,charger` sysfs limits on boot to cap battery charge between **55% and 70%** for safe 24/7 operation.
- **Recovery:** Hold **Volume Down** while rebooting (or use the USB `ttyGS0` serial console) to enter fastboot, switch slots (`fastboot --set-active=<a|b>`), or re-flash a boot image set.

## Documentation & Layout

- **[docs.headless-phone.funnyhat.club](https://docs.headless-phone.funnyhat.club/)** ([`docs-site/`](docs-site/README.md)) — Full project documentation site (Astro Starlight on Cloudflare Pages): quickstart, OTA updates, brownout guard, all 22 verified hardware subsystems, Frigate NVR, and porting guides
- [docs/architecture.md](docs/architecture.md) — System design, multi-device strategy, boot chain, and hardware notes
- [docs/device-parity-checklist.md](docs/device-parity-checklist.md) & [AGENTS.md](AGENTS.md) — Required 7-stage feature-parity checklist and contributor/agent invariants for porting new devices
- [docs/plan.md](docs/plan.md) — Bring-up milestones, verification log, and hardware roadmap
- `devices/<codename>/` — Per-device kernel/boot profiles (`device.env`, `modules.boot`)
- `kernel/`, `initramfs/`, `rootfs/` — Reproducible kernel, Header v4 boot image, and Debian rootfs builders
- `packages/`, `apt/` — Pixel-aware Debian arm64 package builders (`packages/btop/` patched from upstream `btop v1.4.8` with Mali GPU, Edge TPU, ODPM rail watts, cluster thermal, and USB-PD telemetry) and GPG-signed static APT repository builder (`apt/build_repo.py`) published to GitHub Pages
- `tools/` — Cross-platform host tools (`flash.py`, `mkconfig.py`, `update-firmware.py`) and pure-C Binder-free shims/workers for Tensor Edge TPU (`tools/tpu/`), Pixel camera ISP (`tools/camera/`), Mali-G78 OpenCL (`tools/gpu/`), AoC USF sensors (`tools/sensors/`), and BCM47765 GNSS (`tools/gnss/`)
- `web/` — WebUSB browser flasher, first-boot setup installer, reproducible WASM `libext2fs`/`zstd` modules, and Cloudflare Pages Functions release proxy ([web/README.md](web/README.md))
- `examples/` — End-to-end example projects, including [Frigate NVR on Tensor Edge TPU + internal camera](examples/frigate/)
- `tests/` — Unit test suite (`python -m unittest discover -s tests -v`)

## Licensing

- **Original `headless-phone` repository:** Build scripts, initramfs `init`, host tools, rootfs overlay units/configs, and documentation authored in this repository are licensed under the [GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)](LICENSE).
- **Kernel patches (`kernel/patches/`):** Patches targeting the Linux kernel are licensed under **GPL-2.0-only**, matching the Linux kernel.
- **Published binary artifacts (CI & GitHub Releases):** Prebuilt boot bundles (`headless-phone-boot-<device>.tar.zst`) and Debian rootfs images (`userdata-<device>.simg.zst`) redistribute third-party open-source software under their respective licenses, accompanied by complete corresponding source archives from the same download location:
  - **Linux kernel, DTBs, and kernel modules (`GPL-2.0-only`):** Built from pinned GrapheneOS `kernel_pixel_6.1` and `kernel_common-6.1` commits plus `kernel/patches/` and `kernel/headless.fragment`. Every CI boot artifact and GitHub Release uploads the complete patched kernel + out-of-tree module + Kleaf build source archive (`kernel-source-<device>.tar.zst`, including resolved `kernel.config`, `build-info.txt`, `VERSIONS.env`, `headless.fragment`, and `patches/`), alongside `SOURCES-AND-LICENSES-boot-<device>.txt` (also embedded inside the boot bundle).
  - **BusyBox (`GPL-2.0-only` / `GPL-2.0`):** Initramfs embeds Ubuntu Ports `busybox-static:arm64`; its exact matching Debian/Ubuntu source package (`busybox-source-<device>.tar.zst`, containing `.dsc`, `.orig.tar.*`, and `.debian.tar.*`) is uploaded alongside every boot bundle artifact and attached to every GitHub Release.
  - **Debian 13 (`trixie`) & Docker Engine (`GPL`/`LGPL`/`Apache-2.0`/`MIT`/`BSD`, plus Debian `non-free-firmware` for `firmware-realtek`):** Every rootfs artifact and GitHub Release includes `rootfs-debian-source-<device>.tar` containing the exact matching Debian `main` source packages (`.dsc`, `.orig.tar.*`, `.debian.tar.*`) for every installed Debian `main` package, plus `SOURCES-AND-LICENSES-rootfs-<device>.txt` containing the complete installed `dpkg` binary-to-source package manifest, Debian `deb-src` URLs, and Apache-2.0 Docker CE upstream source repositories.
  - **Pixel-aware `btop` (`Apache-2.0`):** Preinstalled in fresh rootfs images and published via the GPG-signed `headless-phone` APT repository (`https://dbech.github.io/headless-phone/apt/`). Built from pinned upstream `aristocratos/btop` (`v1.4.8`) plus `packages/btop/src/btop_pixel.hpp` and `packages/btop/patches/` (all `Apache-2.0`).
  - **Proprietary Android `/vendor` and `super` binaries are never redistributed:** stock `/vendor` firmware and bionic runtime files remain on the device's own `super` partition and are read strictly read-only at runtime.
