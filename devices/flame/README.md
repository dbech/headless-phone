# Google Pixel 4 (`flame` / Qualcomm SM8150)

Mainline Linux (`v7.3.8`) + bare-metal Debian 13 (`trixie`) or Arch Linux ARM + Docker profile for the Google Pixel 4 (`flame`, Snapdragon 855, 6 GiB RAM, 64/128 GiB UFS 2.1). Both Debian 13 (default) and Arch Linux ARM are verified live on real Pixel 4 hardware (cold boot, `gpt-ab` active-slot `mark-boot-ok`, same-slot `os-upgrade` + rollback, Docker, all onboard hardware CLIs, and Chromium WebUSB install).

## Patch Organization (Upstreamable vs Downstream)

Patches under [`patches/`](patches/) keep upstreamable mainline Linux contributions strictly separated from Google Pixel 4 ABL compatibility (before submitting `0001`–`0004` upstream to `linux-arm-msm` / `linux-media` / `alsa-devel`, replace placeholder authors with your real `Signed-off-by:`, add DT binding schema entries for `google,flame` in `Documentation/devicetree/bindings/arm/qcom.yaml` and `qcom,sm8150-venus` in the Qualcomm Venus bindings, and run `make dtbs_check`):

1. [`0001-arm64-dts-qcom-sm8150-add-Venus-ADSP-APR-audio-and-P.patch`](patches/0001-arm64-dts-qcom-sm8150-add-Venus-ADSP-APR-audio-and-P.patch) — *(upstreamable)* Add the SM8150 Venus 5.4 video codec node (with `venus_opp_table`), ADSP GLINK APR audio services (`q6core`, `q6afe`, `q6asm`, `q6adm`), top-level `sound` placeholder, and `rng@793000` (`qcom,prng-ee`) to `sm8150.dtsi`.
2. [`0002-media-qcom-venus-add-SM8150-Iris1-Venus-5.4-support.patch`](patches/0002-media-qcom-venus-add-SM8150-Iris1-Venus-5.4-support.patch) — *(upstreamable)* Add `qcom,sm8150-venus` (`VPU_VERSION_IRIS1`, `VIDEO.IR.1.2-00053-PROD-1`), Iris1 wrapper IRQ/CGC/VMIMSG initialization, OPP core rate voting, `core_power_v4()` lifecycle management for `vcodec0`/`vcodec1` GDSCs (preventing GDSC collapse while ARM9 stays active across back-to-back sessions while still autosuspending cleanly when idle), and VP8-only encoder capability gating.
3. [`0003-ASoC-qcom-sdm845-support-TERTIARY_MI2S_RX-and-CS35L3.patch`](patches/0003-ASoC-qcom-sdm845-support-TERTIARY_MI2S_RX-and-CS35L3.patch) — *(upstreamable)* Add `TERTIARY_MI2S_RX` clock and format handling in `sound/soc/qcom/sdm845.c`, setting `cs35l36` `sysclk` (`1.536 MHz`) and `SND_SOC_DAIFMT_GATED` across all codec DAIs on the stereo link.
4. [`0004-arm64-dts-qcom-add-Google-Pixel-4-flame.patch`](patches/0004-arm64-dts-qcom-add-Google-Pixel-4-flame.patch) — *(upstreamable)* Complete SM8150 board device tree (`sm8150-google-flame.dts`) covering UFS 2.1, RPMH/PM8150/PM8150B/PM8150L regulators, USB-C dual-role OTG + PD 3.0 (`pm8150b_typec`, `pm8150b_vbus`), `maxim,max17201` fuel gauge, WCN3998 Wi-Fi + Bluetooth, Adreno 640 GPU, Venus 5.4 VPU, dual CS35L36 stereo speakers (`TERTIARY_MI2S_RX`), ST54J NCI 2.0 NFC, PM8150L dual-tone flash/torch LEDs, physical buttons, `panel-reset-hog` (`GPIO_67` output-low for early OLED shutoff), and ADSP/CDSP/MPSS remoteprocs.
5. [`0005-arm64-dts-qcom-sm8150-flame-add-Google-ABL-compatibi.patch`](patches/0005-arm64-dts-qcom-sm8150-flame-add-Google-ABL-compatibi.patch) — *(downstream Google Pixel 4 ABL only)* Adds `qcom,msm-id`, `qcom,board-id`, empty `/memory` stub, and empty `chosen/bootargs` so Google Pixel 4 ABL (`c2f2-0.5-8906123`) matches and boots the mainline DTB.
6. [`0006-arm64-head-set-text_offset-to-0x80000-for-Google-Pix.patch`](patches/0006-arm64-head-set-text_offset-to-0x80000-for-Google-Pix.patch) — *(downstream Google Pixel 4 ABL only)* Sets arm64 `Image` header `text_offset = 0x80000` (Pixel 4 ABL rejects images with `text_offset = 0`).

## Google Pixel 4 ABL Boot & A/B Requirements

Stock Pixel 4 ABL (`c2f2-0.5-8906123`) enforces:

- **Android Boot Header v2**: gzip-compressed arm64 `Image.gz` (`text_offset = 0x80000`), gzip ramdisk, and base DTB (`sm8150-google-flame.dtb`) inside `boot_<slot>` (64 MiB), paired with a 2-entry no-op overlay in `dtbo_<slot>` (8 MiB, [`dtbo-noop.dts`](dtbo-noop.dts) MP1.0 `0x61e05` + [`dtbo-noop-dvt.dts`](dtbo-noop-dvt.dts) DVT `0x61405`). No `vendor_boot`, `init_boot`, or `vendor_kernel_boot` partitions exist on Pixel 4.
- **AVB v1.0 SHA-256 hash footers** on `boot` and `dtbo` (generated automatically by [`tools/avb_footer.py`](../../tools/avb_footer.py) via `AVB_HASH_FOOTER=1`), plus AVB verification disabled (`flags=3`) on `vbmeta_<slot>`.
- **A/B Slot-Success (`BOOTCTRL_BACKEND="gpt-ab"`)**: Qualified live on bootloader `c2f2-0.5-8906123` (`BOOTCTRL_ALLOW_BOOTLOADERS="c2f2-0.5-8906123"`, `BOOTCTRL_ALLOW_SLOT_SWITCH="0"`). `mark-boot-ok` marks the active `boot_<slot>` GPT entry `successful=1` (handling Pixel 4 ABL's `backup_hdr.partition_entry_lba == 2` layout safely) so `fastboot getvar slot-successful:<slot>` reports `yes` and `slot-retry-count` never decrements across cold reboots.
- **OLED Off from Early Boot**: `&tlmm` `panel-reset-hog` asserts `GPIO_67` low right at pinctrl probe (~1.3 W / ~312 mA reduction compared to ABL's lit Google logo, yielding positive PC USB charging right from cold boot). `options msm separate_gpu_kms=1` exposes Adreno 640 as a headless render-only DRM node.
- **Hands-Free Fastboot Entry**: `sudo systemctl reboot --reboot-argument=bootloader` writes `mode-bootloader = <0x2>` via `qcom-pon` (`PM8150` `PON_SOFT_RB_SPARE`) and enters Fastboot Mode without pressing physical buttons.

## Zero-Blob Runtime Firmware Staging

No proprietary Qualcomm or Google firmware blobs are redistributed in this repository. At boot, [`mount-vendor`](../../rootfs/overlay/usr/local/sbin/mount-vendor) (`QCOM_FIRMWARE_SUBDIR="qcom/sm8150/google/flame"`, `VENDOR_ALLOW_SLOT_FALLBACK="1"`) reads strictly from the phone's own read-only partitions:

- `super` (`vendor_<slot>`, falling back read-only to `vendor_a` when `vendor_b` is empty in stock Pixel 4 `super` images, block-level `ro=1` + `ro,nosuid,nodev,noexec`): squashes `adsp`/`cdsp`/`ipa_fws`/`venus` `.mbn` images, copies `*.jsn` PD manifests, symlinks Adreno 640 (`a630_sqe.fw`, `a630_gmu.bin`, `a640_zap.mbn`) and WCN3998 Bluetooth (`crbtfw21.tlv`, `crnv21.bin`) firmware, and packs `/vendor/firmware/bdwlan-flame.bin` into `/lib/firmware/updates/ath10k/WCN3990/hw1.0/board-2.bin`.
- Active-slot `modem_<slot>` (read-only VFAT, `blockdev --setro` + `ro,nosuid,nodev,noexec`, strict active slot only): squashes `modem.mbn` and mirrors `wlanmdsp.mbn` + `*.jsn` for `rmtfs`/`tqftpserv`/`pd-mapper`.
- **Deterministic Per-Device Radio Addresses (Zero `persist` Access & Read-Only Modem NV):** `mount-vendor` itself never touches `persist`, `modemst1`, `modemst2`, `fsg`, or `fsc`, and derives deterministic per-device locally-administered unicast addresses from `/etc/machine-id` for both `wlan0` (`/run/systemd/network/05-qcom-wifi-wlan0.link` for `ath10k_snoc`, preventing DHCP lease churn) and `hci0` (via Linux Bluetooth MGMT `HCI_CHANNEL_CONTROL`). Onboard WCN3998 (`ath10k_snoc`) hosts `wlanmdsp.mbn` inside MPSS (`remoteproc0`) via QMI WLFW, so Debian's `rmtfs.service` (`rmtfs -r -P -s`) remains enabled (`DISABLE_SERVICES=""`); `-r` enforces strictly **read-only** access to `modemst1`/`modemst2`/`fsg`/`fsc` so MPSS can boot Wi-Fi and Qualcomm `QMI_LOC` GNSS (`gnss-ctl`) without ever writing back to OEM modem NV partitions (`persist` remains completely untouched).

## Hardware Inventory & Evidence Table

Every physical subsystem on the Pixel 4 (`flame` / SM8150) has been probed against stock factory DTB and verified live on physical hardware:

| Subsystem | Classification | Hardware / Kernel Node | Verification Evidence |
|---|---|---|---|
| **CPU / SoC** | Working & live-verified | Snapdragon 855 (`sm8150`, 8× Kryo 485) | Cold-boot Debian 13 arm64, `systemctl --failed` = 0, Docker CE |
| **UFS Storage & `/vendor`** | Working & live-verified | `1d84000.ufshc` (UFS 2.1), `dm-linear` `super/vendor_a` | `mount-vendor` read-only (`ro,nosuid,nodev,noexec`), `gpt-ab` `mark-boot-ok` (`c2f2-0.5-8906123`) |
| **Hardware Watchdog** | Working & live-verified | `qcom_wdt` (`/dev/watchdog0`) | `RuntimeWatchdogSec=30s`; verified live hardware reset recovery |
| **OLED Display Shutoff** | Working & live-verified | `&tlmm` `panel-reset-hog` (`GPIO_67=0`) | ~312 mA (~1.3 W) power drop from early boot; screen stays off |
| **Battery & Charging** | Working & live-verified | `maxim,max17201` (`i2c7@0x36`), PM8150B SMB5 | Live fuel gauge telemetry (`btop`, `hw-status`), positive PC USB charging (+243..+367 mA with OLED off). Mainline `qcom_smbx` does not support PM8150B SMB5 charge-threshold sysfs (`CHARGE_LIMIT_ENABLED="0"`) |
| **Wi-Fi (Onboard)** | Working & live-verified | WCN3998 `ath10k_snoc` (`wlan0`, 5 GHz 802.11ac) | ~50 MB/s SCP, deterministic LAA MAC (`05-qcom-wifi-wlan0.link`), Kismet `iw scan` bridge |
| **Bluetooth / BLE** | Working & live-verified | WCN3998 `hci_uart` (`hci0`, BT 5.0) | `bt-ctl status --json` + `bt-ctl scan` live BLE discovery; deterministic BD_ADDR |
| **USB-C OTG & PD 3.0** | Working & live-verified | `pm8150b_typec`, `pm8150b_vbus`, `usb_1_dwc3` (`dr_mode="otg"`) | `typec/port0` (`usb_power_delivery_revision=3.0`, `PD_PPS`), `/dev/ttyGS0` CDC ACM console, zero deferred probes |
| **GPU Compute** | Working & live-verified | Adreno 640 (`msm` DRM `renderD128`, `separate_gpu_kms=1`) | `gpu-ctl info --json`, Mesa OpenCL / Freedreno headless render node |
| **Video VPU (Venus 5.4)** | Working & live-verified | `qcom-venus` (`VIDEO.IR.1.2-00053-PROD-1`, `/dev/qcom-venus-decoder` & `/dev/qcom-venus-encoder` udev symlinks) | `mfc-decode` live-verified back-to-back & across runtime autosuspend: **H.264 1080p @ ~240 FPS**, **HEVC 480p @ ~1000 FPS**, **VP9 480p @ ~890 FPS**, **VP8 720p @ ~510 FPS**; `mfc-encode` live-verified **VP8 480p @ ~360 FPS / 720p @ ~169 FPS**. Also wired into `examples/frigate/` (`h264_v4l2m2m` hardware RTSP decode). H.264/HEVC encode is honestly gated off in `venc.c` + `mfc-encode` because SM8150 Venus 5.4 H.264/HEVC encode requires downstream `fastcvpd` + LLCC `vidsc1` subcache |
| **Stereo Speakers** | Working & live-verified | Dual Cirrus Logic CS35L36 Rev B0 (`i2c15@0x40`/`0x41`) on `TERTIARY_MI2S_RX` (`sdm845` QDSP6) | `audio-ctl status --json` + `audio-ctl tone` (`stereo`, `top`, `bottom`), `1.536 MHz` SCLK PLL locked (`0x2c04=0x370`, zero `PLL Unlocked` warnings) |
| **NFC Reader** | Working & live-verified | STMicroelectronics ST54J (`i2c9` `/dev/i2c-1@0x08`, `gpio21`/`47`) | `nfc-ctl info --json` + live NCI 2.0 RF discovery (`nfc-ctl poll`) |
| **GNSS / GPS** | Working & live-verified | Qualcomm MPSS QRTR `QMI_LOC` (service 16) | `gnss-ctl status --json` + `gnss-ctl nmea` live multi-constellation GPS/GLONASS/Galileo NMEA streaming |
| **Flashlight / Torch** | Working & live-verified | PM8150L dual-tone LED (`white:flash`, `amber:flash`) | `flashlight info --json`, `on`/`off` visually verified on hardware |
| **Physical Buttons** | Working & live-verified | `pm8941_pwrkey` (Power), `pm8941_resin` (Vol Down), `gpio-keys` (Vol Up) | `hw-buttons info --json` + live `evdev` events |
| **Remoteproc DSPs** | Working & live-verified | `adsp`, `cdsp`, `modem` (`running`) + `/dev/fastrpc-{adsp,cdsp,cdsp-secure}` | All three remoteprocs online on cold boot |
| **KVM (`/dev/kvm`)** | Present, proven unavailable | ARM64 CPU started at EL1 | Kernel log: `CPU: All CPU(s) started at EL1`, `kvm [1]: HYP mode not available` (Qualcomm QTEE/ABL retains EL2) |
| **Hardware RNG (`/dev/hwrng`)** | Present, proven unavailable | `qcom,prng-ee` (`793000.rng`) | Kernel log: `qcom_rng 793000.rng: TRNG support not detected` (upstream `qcom-rng.c` intentionally sets `.hwrng_support = false` for `qcom,prng-ee` DRBG; Linux CRNG initializes normally) |
| **Built-in Microphones** | Present, proven unavailable | Knowles IA8508 (`knowles,iaxxx-spi` + `QUAT_TDM`) | No upstream mainline Linux driver for Knowles `iaxxx`; `audio-ctl record` reports this honestly |
| **Haptics (LRA)** | Present, proven unavailable | Cirrus Logic `cirrus,cs40l25a` (`i2c15@0x43`, `gpio152`/`129`) | Mainline Linux only ships `cs40l50`, not `cs40l25a` |
| **Qi Wireless Charging** | Present, proven unavailable | IDT `idt,p9221` (`i2c@880000@0x61`) | Downstream Google/IDT driver only; no upstream mainline driver |
| **Cameras / ISP / Face Unlock IR** | Present, proven unavailable | Qualcomm Spectra 380 (`qcom,cam-*` / CamX) | Mainline `qcom-camss` lacks SM8150 ISP/CSIPHY support |
| **Sensor Hub (SLPI)** | Present, proven unavailable | `remoteproc_slpi` (`slpi.mbn`) | Stock Google CHRE (`sar.cc:27`) fatal-loops without Android CHRE/SAR host calibration; kept `status = "disabled"` in DTS |
| **Pixel Neural Core / Soli / Titan M / eSE** | Present, proven unavailable | `abc,airbrush-*`, `bgt60*`, `google,citadel`, `st,st54j_se` | Proprietary Google/vendor out-of-tree drivers and protocols only |
| **microSD, 3.5 mm jack, UWB, fingerprint, laser ToF, RGB LED** | Absent from SKU/board | N/A | Hardware not present on Pixel 4 (`flame`) |

## Verified Example Projects

- **[`examples/kismet/`](../../examples/kismet/):** Live-verified across cold reboots (`0` failed units) with all 4 services active: `kismet.service`, `kismet-wifi-scan.service` (`wlan0` Scanning Mode AP reporting), `kismet-gnss.service` (SM8150 Qualcomm QMI LOC live NMEA on `127.0.0.1:10110`), onboard Bluetooth `hci0`, and `kismet-companion.service` (Power/Vol+/Vol− buttons).
- **[`examples/frigate/`](../../examples/frigate/):** Live-verified across cold reboots (`0` failed units) running unprivileged upstream `ghcr.io/blakeblackshear/frigate:stable` (`0.18.4`) with 4-thread Snapdragon 855 CPU detection (`~45 ms` inference) and automatic **Qualcomm Venus 5.4 V4L2 M2M hardware decode** (`/dev/qcom-venus-decoder` → `/dev/video10`, `h264_v4l2m2m` via dedicated `docker-compose.hwaccel.yml` leaving operator `docker-compose.override.yml` untouched, autosuspending cleanly when idle).

## Build and Flash

```bash
# 1. Build mainline Linux v7.3.8 kernel + DTBs + no-op DTBO
kernel/build.sh flame

# 2. Package Header v2 boot.img and dtbo.img with AVB v1.0 hash footers
initramfs/build.sh flame

# 3. Build Debian 13 (trixie) arm64 + Docker rootfs (verified default)
rootfs/build.sh flame

# 3b. Optional hardware-verified Arch Linux ARM rootfs (uses the same boot bundle;
# builds qrtr/rmtfs/tqftpserv/pd-mapper + headless-btop; ships active-slot gpt-ab
# mark-boot-ok on c2f2-0.5-8906123)
rootfs/build.sh --distro arch flame
```

### First-Time Install (Disables AVB on Slot `b` + Writes `userdata`)

> **WARNING — Shared `userdata` partition:** Flashing `--userdata` wipes the phone's shared `userdata` partition (used by Android across both A/B slots). Keeping stock Android boot partitions untouched on slot `a` preserves a fastboot-switchable fallback kernel/OS, but returning to stock Android after writing Debian to `userdata` requires wiping/restoring `userdata`.

On a fresh slot with stock AVB enabled, generate an unsigned verification-disabled `vbmeta.img` (`flags=3`) and pass `--vbmeta vbmeta.img` so Pixel 4 ABL accepts the custom boot images (or flash directly from Chromium using the WebUSB installer under [`web/`](../../web/)):

```bash
# Generate unsigned AVB0 verification-disabled vbmeta.img (4096 bytes, flags=3)
python3 tools/avb_footer.py make-vbmeta-disabled --output out/flame/boot/vbmeta.img

# Flash boot + dtbo + disabled vbmeta to slot b and Debian rootfs to userdata
python3 tools/flash.py \
  --boot-dir out/flame/boot \
  --slot b \
  --vbmeta out/flame/boot/vbmeta.img \
  --userdata out/flame/rootfs/userdata-flame.simg \
  --reboot
```

### Routine Same-Slot OS & Kernel Upgrades (Recommended)

Once Debian (or Arch Linux ARM) is running on slot `b`, upgrade OS packages, hardware CLIs, and kernels natively on the active slot (keeping stock Android on slot `a` untouched; `boot-ctl` runs automatically from the kernel metapackage):

```bash
# Debian:
sudo apt update && sudo apt full-upgrade
# Arch Linux ARM:
sudo pacman -Syu

# Inspect slot state / roll back to the previous same-slot backup if needed:
sudo boot-ctl status
sudo boot-ctl rollback --reboot
```

*(Existing `<= v0.6.0` installs still on `os-upgrade` can transition once with `headless-migrate-apt` or `headless-migrate-pacman`.)*
