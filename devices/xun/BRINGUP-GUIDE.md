# Xiaomi Redmi Pad SE (`xun`) — Hardware Bring-Up & Contributor Handoff Guide

This guide is written for **both a human contributor and an AI coding agent** taking over this branch with a physical **Xiaomi Redmi Pad SE 11"** (`xun`, models `23073RPBFG` Global / `23073RPBFC` China) in hand.

> **Check your hardware first!** This profile targets the **11-inch Xiaomi Redmi Pad SE (2023, codename `xun`, Qualcomm Snapdragon 680 / SM6225)**. It is **not** for the **Redmi Pad SE 8.7** (2024, codenames `flare` Wi-Fi / `spark` 4G, MediaTek Helio G85). Do not flash `xun` images onto `flare` or `spark`.

This guide uses Debian 13, the default OS. The boot images are the same for [Arch Linux ARM](README.md#arch-linux-arm), so Phases 0 to 2 apply to both. Each OS needs its own hardware verification.

On the 8 GB / Huaxing tablet, full CLI installs (`boot` + `init_boot` keeping stock `vendor_boot` and `dtbo`) and same-slot `os-upgrade` apply/rollback have passed for both [Debian](README.md#hardware-status) and [Arch](README.md#what-worked-on-arch), plus power-off cold boot (cable out) on Debian. A live Chromium WebUSB install (with `HAS_VENDOR_BOOT="0"` / `HAS_DTBO="0"`) and Arch power-off cold boot remain before promoting `xun` to `verified` (`hardware-verification.json`). The 4 and 6 GB models and the BOE panel remain untested and are optional for promotion. Note that `fastboot --set-active=<slot>` takes ~2.5 minutes after writing `userdata`, and `poweroff` with USB plugged in restarts after ~9 seconds.

Follow the phases in order. Keep `xun` experimental until all applicable checks in the [device parity checklist](../../docs/device-parity-checklist.md) pass on real hardware.

---

## 0. Current Branch Status (What Is Done vs. Needs Hardware)

### Already implemented & verified offline on this branch
- **Device profile:** [`devices/xun/device.env`](device.env), [`devices/xun/kernel.fragment`](kernel.fragment), and [`devices/xun/modules.boot`](modules.boot) (zero Stage 1 `.ko` modules — eMMC, PM6125, USB-C DWC3, and configfs CDC ACM are built-in `=y`). `vendor_boot` and `dtbo` stay stock, because ABL refuses to start with any others.
- **Mainline Linux backend (`KERNEL_BACKEND="mainline"`):** Pinned to `sm6225-mainline` Linux **7.2.9** (`https://gitlab.nura.eco/sm6225-mainline/kernels/linux-v.7.2.1.git`, branch `stable-sm6225`, commit `b8463e4b9111517f89da970d1e1145b851ce8d48`).
- **Cleanly separated kernel patches under [`devices/xun/patches/`](patches/):**
  1. `0001-arm64-dts-qcom-add-xiaomi-xun-headless-dts.patch` *(upstreamable)* — Adds `arch/arm64/boot/dts/qcom/sm6225-xiaomi-xun.dts` + Makefile entry: eMMC 5.1 with its command queue (`sdhc_1` / `4744000.mmc`), microSD (`sdhc_2` / `4784000.mmc`, GPIO 88 active-high CD + `sdhci-caps-mask`), fixed-peripheral High-Speed USB-C gadget (`usb_dwc3` for Stage 1/2 `ttyGS0` console), `i2c1` bus with the KTZ8866 backlight (`0x11`, enable GPIO 102), also used by the charger in patch `0007`, WCN3990 SNOC Wi-Fi + WCN3950 UART3 Bluetooth (`qcom,wcn3950-bt`), Adreno 610 headless render GPU, Venus 6.0 hardware video codec, ADSP/CDSP/MPSS remoteprocs, physical keys + Hall lid switch, `ramoops@5d000000` pstore, `qcom,pshold` shutdown, and the bootloader's framebuffer as a `simple-framebuffer` (the display controller stays disabled until patch `0013`).
  2. `0002-arm64-dts-qcom-sm6225-use-khaje-cluster-idle-states.patch` *(upstreamable)* — Cluster idle state from the stock SM6225 device tree.
  3. `0003-Bluetooth-hci_qca-keep-in-band-sleep-off-on-WCN3950.patch` *(workaround, not upstreamable as is)* — Keeps the Bluetooth controller answering after its firmware is loaded.
  4. `0004-ASoC-codecs-add-Foursemi-FS1815-speaker-amplifier.patch` — Driver for the four FS1815 speaker amplifiers.
  5. `0005-ASoC-wcd937x-bound-the-DT-channel-mapping-to-the-cha.patch` *(backport)* — Mainline fix for the WCD9370 driver.
  6. `0006-power-supply-bq25890-accept-the-BQ2589X-of-Xiaomi-ta.patch` *(upstreamable)* — Accepts part number 4 of the charger.
  7. `0007-arm64-dts-qcom-sm6225-xun-add-sound-battery-gauge-an.patch` *(upstreamable)* — Speakers, codec, battery gauge and charger.
  8. `0008-clk-qcom-dispcc-sm6375-make-the-SM6225-variant-usabl.patch` *(upstreamable)* — Makes the display clock controller driver usable on SM6225.
  9. `0009-drm-msm-dsi-support-more-than-one-DSC-slice-per-pack.patch` *(upstreamable)* — Several DSC slices per DSI packet, which these panels need.
  10. `0010-drm-panel-add-the-Xiaomi-Redmi-Pad-SE-11-panels.patch` *(upstreamable)* — Driver for the Huaxing and BOE panels.
  11. `0011-Input-add-FocalTech-FT8203-SPI-touchscreen-driver.patch` — Touchscreen driver.
  12. `0012-remoteproc-qcom-q6v5-do-not-log-repeated-handovers.patch` — Keeps harmless ADSP messages out of the log.
  13. `0013-arm64-dts-qcom-sm6225-xun-add-display-panel-and-touchscreen.patch` *(upstreamable)* — Panel and touchscreen nodes in `sm6225-xiaomi-xun.dts` (Huaxing), plus `sm6225-xiaomi-xun-boe.dts`.
  14. `0014-mmc-sdhci-msm-keep-CPUs-out-of-deep-idle-during-tran.patch` — Keeps the CPUs out of deep idle while the eMMC or microSD controller is active.
  15. `0015-mmc-sdhci-msm-poll-queued-tasks-every-2.3-us.patch` — Asks the eMMC every 2.3 µs instead of every 213 µs whether a queued task is ready.
  16. `0016-arm64-dts-qcom-sm6225-xun-xiaomi-abl-compat.patch` *(downstream Xiaomi ABL only, always last)* — Adds a `/memory` placeholder that the boot shim fills with ABL's RAM map (4/6/8 GB), and the IDs and nodes ABL looks for in a `vendor_boot` DTB.
- **Boot shim:** [`devices/xun/shim/`](shim/start.S) — the "kernel" in `boot.img`; starts our kernel with our own DTB and ramdisk. See [README](README.md#boot-shim-and-ram-size).
- **Panel variants:** `initramfs/build.sh xun` packs the Huaxing DTB; `PANEL=boe initramfs/build.sh xun` packs the BOE one (untested). See [README](README.md#panel-variants).
- **Device overlay ([`devices/xun/overlay/`](overlay/)):** `xun-firmware` provides the touchscreen firmware from `odm` and, on Arch, the sensor files from `dsp` and `persist`, all read-only. It also holds the UCM2 profiles and udev rules, and disables suspend. See [README](README.md#device-overlay).
- **Arch Linux ARM:** `rootfs/build.sh --distro arch xun` with [`devices/xun/arch/`](arch/). `SUPPORTED_DISTROS="debian arch"`, `ARCH_VERIFICATION_STATUS="experimental"`.
- **Zero-blob runtime firmware staging ([`rootfs/overlay/usr/local/sbin/mount-vendor`](../../rootfs/overlay/usr/local/sbin/mount-vendor)):**
  - Mounts stock `super` (`vendor_<slot>`, EROFS) block-level read-only (`ro=1`, `ro,nosuid,nodev,noexec`), plus active-slot `modem_<slot>` and `bluetooth_<slot>` read-only VFAT.
  - Squashes split PIL ELF `.mdt` + `.bNN` segments into `/lib/firmware/updates/qcom/sm6225/xiaomi/xun/{adsp,cdsp,modem,a610_zap}.mbn` and `qcom/venus-6.0/venus.mbn`, stages `*.jsn`, `wlanmdsp.mbn`, and `bdwlan*`/`bd84*`, and links WCN3950 (`cmbtfw*.tlv`/`cmnv*.bin`, requested by `qcom,wcn3950-bt`) and WCN3990 (`crbtfw*.tlv`/`crnv*.bin`) Bluetooth firmware directly under `/lib/firmware/updates/qca/` with deterministic per-device BD_ADDR setup via the kernel Bluetooth MGMT socket. Reconciles owned firmware symlinks on every boot so stale slot links never survive a rejected mount or slot switch.
- **Networking, OTA & Telemetry parity:**
  - [`10-qcom-wifi-wlan0.link`](../../rootfs/overlay/etc/systemd/network/10-qcom-wifi-wlan0.link) pins `ath10k_snoc` to `wlan0` so flash-time `cloud-init`/WebUSB Wi-Fi works out of the box without renaming USB Wi-Fi dongles (`wlx*`).
  - `boot-ctl` writes only `boot` and `init_boot` on `xun` and leaves the stock `vendor_boot` and `dtbo` alone.
  - `btop` detects `qcom,sm6225` as `"Qualcomm Snapdragon 680"`.
  - `tools/update-firmware.py` protects Xiaomi `cust` alongside `persist`, `modemst1`, `modemst2`, `fsg`, `fsc` and fails closed for non-Pixel profiles.
- **CI & WebUSB Installer:**
  - [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) accepts `device=xun` (plus `distro=arch` / `distro=all` and optional `panel=boe`) via `workflow_dispatch` (kept out of default push/PR/release matrices while experimental).
  - `web/` includes `xun` under **Experimental** (`Show experimental devices`) with Xiaomi fastboot instructions (`18d1:d00d`) and Mi Unlock guidance.

### Known Hardware Specifications (`xun`)

| Property | Expected Value (from stock `OS2.0.1.0.VMUMIXM` dump) | Live Hardware Verification Needed? |
|---|---|---|
| Codename / Models | `xun` (`23073RPBFG` Global, `23073RPBFC` China) | Confirm `fastboot getvar product` == `xun` |
| SoC / Platform | Qualcomm Snapdragon 680 (`SM6225`, platform `khaje` / `bengal`) | Confirm `ro.board.platform` |
| PMIC | `PM6125` (`qcom,pmic-id = <0x2d 0 0 0>`) | Verify regulators & RTC |
| RAM | 4 GB / 6 GB / 8 GB LPDDR4X | The shim reads the RAM map from ABL. Only the 8 GB model has booted in testing. |
| Storage | Internal eMMC 5.1 (mainline `4744000.mmc`, `mmcblk0` or `mmcblk1`; stock Android `4744000.sdhci`) + microSD (`4784000.mmc`, CD GPIO 88 active-high) | Verify `readlink -f /sys/class/block/mmcblk[01]` contains `4744000.mmc` and `PARTNAME=userdata`, `super`, `modem_<slot>`, `bluetooth_<slot>` |
| USB-C Controller | `4e00000.dwc3` (**USB 2.0 High-Speed**, fixed peripheral for Stage 1/2) + `WUSB3801` CC (`4a84000.i2c@0x60`, deferred to Phase 4) | Verify `/dev/ttyGS0` gadget first; wire + verify role switching & VBUS before USB-C Ethernet |
| Charger / Gauge | BQ2589X (`4a84000.i2c@0x6a`) and stock SH366101 gauge (`4a88000.i2c@0x55`, `ti,bq27421` binding) | Check `power-metrics` for battery current, percentage and voltage while charging from a PC. |
| Wi-Fi / BT | Qualcomm `WCN3990` SNOC Wi-Fi 5 (`ath10k_snoc` via `remoteproc_mpss` + `tqftpserv` + `rmtfs`) + `WCN3950` UART3 BT (`qcom,wcn3950-bt`, `cmbtfw*.tlv`/`cmnv*.bin`) | Verify `wlan0` and `hci0` after `mount-vendor` |
| GPU / Video | Adreno 610 (`msm` with `separate_gpu_kms=1` -> `/dev/dri/renderD128`) + Venus 6.0 | Verify the render node. The video codec does not work yet: its probe fails and there is no `/dev/video*`, see [README](README.md#video-codec) |
| Display / Backlight | 11" 1200×1920 IPS LCD (Huaxing or BOE, DSI with DSC) + `KTZ8866` backlight (`i2c1@0x11`, `hwen` TLMM GPIO 102) | Confirm the backlight goes dark once the OS starts, and that `display-ctl` works. Record which panel you have |
| Touchscreen | FocalTech `FT8203` on `spi0`, firmware from the stock `odm` partition | Check `systemctl status xun-firmware.service`, then touch events with `display-ctl on` |
| Boot Layout | Android Header v4: `boot` (128 MiB) + `init_boot` (8 MiB); stock `vendor_boot` (96 MiB) + `dtbo` (24 MiB) kept untouched | Sizes read from an 8 GB tablet; ABL returns to fastboot after ~8 s if `vendor_boot` or `dtbo` is modified |
| USB Fastboot ID | `18d1:d00d` (Xiaomi Qualcomm ABL fastboot) | Confirm in `lsusb` / Device Manager |
| A/B Boot Control | Qualcomm GPT A/B (`gpt-ab` in `headless_bootctrl.py`) | **Keep `BOOTCTRL_BACKEND="none"` while experimental.** |

### Non-Negotiable Safety Rules
1. **NEVER re-lock the bootloader** (`fastboot oem lock` / `fastboot flashing lock`) while any modified image (`boot`, `init_boot`, `vendor_boot`, `dtbo`, or disabled `vbmeta`) is flashed. Re-locking Xiaomi devices with modified partitions bricks the device into recovery/EDL!
2. **NEVER touch factory calibration, radio, or OEM partitions:** `super`, `modem_a/b`, `bluetooth_a/b`, `dsp_a/b`, `persist`, `cust`, `modemst1`, `modemst2`, `fsg`, `fsc`, `efs`, `xbl*`, `abl*`, `tz*`, `hyp*`. All firmware is read strictly read-only at runtime, including what `xun-firmware` takes from `odm`, `dsp_<slot>` and `persist`.
3. **Never write `userdata` until Stage 1 (`SHELL_MODE=1`) boots cleanly.** Remember Android A/B devices share a **single `userdata` partition** across both slots — writing Debian to `userdata` erases Android's user data!
4. **Never commit proprietary firmware blobs** from `/vendor`, `modem`, `bluetooth`, or stock ROM zips into git.

---

## Phase 0: Pre-Unlock Hardware Triage & Stock ROM Backup

### 1. Confirm exact device identity and capture read-only triage
1. On stock Android/HyperOS, verify **Settings → About tablet** shows the **11-inch Redmi Pad SE** with **Snapdragon 680** (NOT Redmi Pad SE 8.7 / Helio G85).
2. Enable **Developer Options → USB debugging**, connect via USB-C, authorize ADB, and capture read-only metadata:
   ```bash
   python3 tools/triage.py --capture-profile --save
   ```
3. Reboot into **bootloader fastboot mode** (NOT userspace `fastbootd`!):
   ```bash
   adb reboot bootloader
   # Or power off and hold Volume Down + Power until the FASTBOOT screen appears
   ```
4. Capture fastboot variables into the same `build/triage/<serial>/` directory:
   ```bash
   python3 tools/triage.py --capture-profile --save
   ```
5. Inspect `build/triage/<serial>/fastboot-getvar-all-*.txt` and `triage-summary.json`. Record:
   - `product` (expected: `xun` — if your regional SKU reports a different string, add it to `FASTBOOT_PRODUCTS` in `devices/xun/device.env` and re-run `cd web && pnpm run sync-devices`)
   - `is-userspace` (must be `no` — if `yes`, run `fastboot reboot bootloader`)
   - `unlocked` (`yes` after Phase 0.5)
   - `current-slot` (`a` or `b`) and `slot-count` (`2`). **Record these two shell variables once and reuse them everywhere below so you never overwrite your stock Android fallback slot:**
     ```bash
     # Replace with your actual fastboot getvar current-slot value (a or b):
     STOCK_SLOT="a"   # or "b" if stock HyperOS/Android is currently on slot b
     TEST_SLOT="$( [ "${STOCK_SLOT}" = "a" ] && echo b || echo a )"
     echo "Keeping stock Android intact on slot ${STOCK_SLOT}; flashing headless-phone to inactive slot ${TEST_SLOT}"
     ```
   - `slot-successful:a`, `slot-successful:b`, `slot-unbootable:a`, `slot-unbootable:b`
   - Exact partition sizes:
     - `partition-size:boot_a` / `boot_b`
     - `partition-size:init_boot_a` / `init_boot_b`
     - `partition-size:vendor_boot_a` / `vendor_boot_b`
     - `partition-size:dtbo_a` / `dtbo_b`
     - `partition-size:vbmeta_a` / `vbmeta_system_a`
     - `partition-size:userdata`
   - `max-download-size` and `version-bootloader`

### 2. Download matching stock Xiaomi fastboot ROM (unbrick safety net)
Before flashing anything, download the official Xiaomi **Fastboot ROM (`.tgz`)** matching your exact region (`MI` Global, `EU` EEA, `CN` China, `IN` India, `TW`, etc.) and HyperOS/MIUI version, unpack `images/`, and verify its boot headers offline:
```bash
python3 tools/triage.py --inspect-images path/to/xun-fastboot-rom/images/
```
Keep stock `boot.img`, `init_boot.img`, `vendor_boot.img`, `dtbo.img`, `vbmeta.img`, and `vbmeta_system.img` safely backed up on your host PC.

> **Factory-fresh `super` A/B slot note:** On a brand-new Xiaomi tablet that has never received an Android OTA update, `super` sometimes has logical extents populated only for `vendor_a` (with `vendor_b` empty). `mount-vendor` strictly mounts the **active slot's** `vendor_<slot>`, `modem_<slot>`, and `bluetooth_<slot>` so firmware never mixes across slots. If your tablet has never had an OTA, either let stock HyperOS apply one OTA before starting (populating both slots cleanly) or plan to check `mount-vendor` logs in Phase 3 when deciding whether to install on slot `a` vs `b`.

---

## Phase 0.5: Unlock the Xiaomi Bootloader

### Host USB setup (`18d1:d00d`)
- **Linux:** Add a udev rule, reload, and replug:
  ```bash
  echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="18d1", MODE="0666", GROUP="plugdev"' \
    | sudo tee /etc/udev/rules.d/51-xiaomi-fastboot.rules
  sudo udevadm control --reload-rules && sudo udevadm trigger
  ```
- **Windows:**
  - Install the **Google USB Driver** (or bind **WinUSB** via **Zadig** to `Android Bootloader Interface`, `18d1:d00d`). Close `adb`/`fastboot`/Mi Unlock when switching to Chromium WebUSB.

### Xiaomi unlock procedure
1. Back up all personal data — **unlocking wipes `userdata`**.
2. On HyperOS, request bootloader unlock permission in the **Xiaomi Community** app (Global) with your Mi Account, then toggle **Settings → Additional settings → Developer options → OEM unlocking** ON and bind your account under **Mi Unlock status → Add account and device**.
3. Boot into fastboot mode (`Volume Down + Power`) and run the official **Xiaomi Mi Unlock Tool** (Windows). Xiaomi typically enforces a waiting period (72–168 hours; do not sign out or factory-reset while waiting).
4. Once unlocked, re-enter fastboot and confirm:
   ```bash
   python3 tools/triage.py
   ```
   Confirm `unlocked: yes` and `is-userspace: no`.

---

## Phase 1: Reconcile `devices/xun/device.env` Against Live Hardware

Compare `build/triage/<serial>/fastboot-getvar-all-*.txt` and `triage.py --inspect-images` output against [`devices/xun/device.env`](device.env):

1. **Partition sizes:** An 8 GB tablet reports `boot` = `134217728` (128 MiB), `init_boot` = `8388608` (8 MiB), `vendor_boot` = `100663296` (96 MiB) and `dtbo` = `25165824` (24 MiB). If yours differ, update `*_PARTITION_SIZE` in `devices/xun/device.env` to match your live `fastboot getvar partition-size:*` values (and run `cd web && pnpm run sync-devices`).
2. **Header metadata (`OS_VERSION`, `OS_PATCH_LEVEL`):** Match your stock `boot.img` / `init_boot.img` if ABL checks header fields.
3. **AVB hash footers (`AVB_HASH_FOOTER`):** Defaults to `"0"` (matching community `xun` Header v4 boots with disabled `vbmeta`). If your HyperOS ABL rejects unsigned images even after flashing disabled `vbmeta` (`flags=3`), verify exact live partition sizes first, then set `AVB_HASH_FOOTER="1"` in `devices/xun/device.env` (and re-run `initramfs/build.sh xun` + `cd web && pnpm run sync-devices`).
4. **Confirm your test slot.** Keep the `STOCK_SLOT` and `TEST_SLOT` values recorded in Phase 0. Flashing Stage 1 activates the initially inactive `TEST_SLOT`. Recomputing the inactive slot afterwards would target the stock boot partitions.

---

## Phase 2: Stage 1 Non-Destructive Bring-Up (`SHELL_MODE=1`)

Never touch `userdata` until Stage 1 boots cleanly to a USB serial shell (`/dev/ttyGS0`)!

### 1. Build Stage 1 boot images (GitHub Actions CI OR local Linux)

**Option A — GitHub Actions CI (easiest, zero local toolchain setup):**
Trigger **Actions → CI → Run workflow** on this branch with:
- `device: xun`
- `build_mode: custom`
- `shell_mode: 1`

Download the `boot-bundle-xun` artifact, verify checksums, and unpack:
```bash
(cd boot-bundle-xun && sha256sum -c SHA256SUMS.txt)
mkdir -p out/xun/boot
tar --zstd -xf boot-bundle-xun/headless-phone-boot-xun.tar.zst -C out/xun/boot/
```

**Option B — Local Linux build (Ubuntu 24.04 / Debian 13):**
```bash
sudo apt-get update && sudo apt-get install -y \
  gcc-aarch64-linux-gnu make device-tree-compiler libelf-dev libssl-dev openssl \
  lz4 cpio kmod bc bison flex perl python3 git zstd rsync curl m4

# Provision pinned AOSP mkbootimg (do NOT use Ubuntu's apt mkbootimg — it lacks `gki`)
AOSP_MKBOOTIMG_COMMIT="d2bb0af5ba6d3198a3e99529c97eda1be0b5a093"
TMP_MKBOOT="$(mktemp -d)"
git init -q "${TMP_MKBOOT}"
git -C "${TMP_MKBOOT}" remote add origin https://android.googlesource.com/platform/system/tools/mkbootimg
git -C "${TMP_MKBOOT}" fetch --depth=1 origin "${AOSP_MKBOOTIMG_COMMIT}"
git -C "${TMP_MKBOOT}" checkout -q --detach FETCH_HEAD
rm -rf "${TMP_MKBOOT}/.git"
sudo rm -rf /opt/headless-phone/mkbootimg
sudo mkdir -p /opt/headless-phone
sudo mv "${TMP_MKBOOT}" /opt/headless-phone/mkbootimg
sudo chmod -R a+rX /opt/headless-phone/mkbootimg

# Place static arm64 BusyBox at /opt/headless-phone/arm64/busybox
# (see .github/workflows/ci.yml for GPG-verified Ubuntu Ports download)

BUILD_MODE=custom kernel/build.sh xun
SHELL_MODE=1 initramfs/build.sh xun
# With a BOE panel (untested): PANEL=boe SHELL_MODE=1 initramfs/build.sh xun
```
*(Note: cloning `gitlab.nura.eco/sm6225-mainline/kernels/linux-v.7.2.1.git` on first run can take ~5–10 minutes; subsequent builds reuse `/tmp/headless-build/kernel_mainline_xun`.)*

Verify build outputs before flashing:
- `out/xun/kernel/build-info.txt` shows `KERNEL_BACKEND=mainline`, `KERNEL_SHA=b8463e4b...`, and `KERNEL_RELEASE=7.2.9*`.
- `out/xun/kernel/patches-manifest.tsv` shows all patches under `devices/xun/patches/` as `applied`.
- `out/xun/boot/boot-manifest.json` lists `boot.img` and `init_boot.img`, both under their live partition limits.

> **Try it from RAM first:** `fastboot boot out/xun/boot/boot.img` starts this build without writing anything, with the stock `init_boot`, `vendor_boot` and `dtbo` in place. Either way, confirm full RAM (`grep '^MemTotal:' /proc/meminfo`) before moving to Phase 3 (`userdata`).

### 2. Flash Stage 1 to the inactive slot (`${TEST_SLOT}`, leaving `userdata` untouched!)
First, generate a 4 KiB verification-disabled `vbmeta` image (`flags=3`):
```bash
python3 tools/avb_footer.py make-vbmeta-disabled --output out/xun/boot/vbmeta-disabled.img
```

Preview with `--dry-run` first using your inactive `${TEST_SLOT}` recorded in Phase 0:
```bash
python3 tools/flash.py \
  --boot-dir out/xun/boot \
  --slot "${TEST_SLOT}" \
  --keep-stock-partition vendor_boot --keep-stock-partition dtbo \
  --vbmeta out/xun/boot/vbmeta-disabled.img \
  --dry-run
```

Then flash Stage 1 (no `--userdata`!) and reboot:
```bash
python3 tools/flash.py \
  --boot-dir out/xun/boot \
  --slot "${TEST_SLOT}" \
  --keep-stock-partition vendor_boot --keep-stock-partition dtbo \
  --vbmeta out/xun/boot/vbmeta-disabled.img \
  --reboot
```

### 3. Connect to the Stage 1 USB serial recovery shell
Wait ~10–15 seconds. Watch `dmesg -w` (Linux) or Device Manager (Windows) for **`0525:a4a7`** (`headless-initramfs-serial` CDC ACM):
- **Linux:** `picocom -b 115200 /dev/ttyACM0` (or `screen /dev/ttyACM0 115200`)
- **Windows:** Open the new USB Serial `COMx` port at 115200 8N1 (PuTTY / TeraTerm / `pyserial`)

At the `headless-initramfs#` prompt, verify every Stage 1 milestone:
```sh
uname -a
cat /proc/device-tree/model; echo           # Confirm the shim passed our DTB
grep '^MemTotal:' /proc/meminfo             # Confirm full 4 / 6 / 8 GB RAM (about 2 GB = fallback map)
cat /proc/cmdline
cat /proc/bootconfig
ls -la /dev/mmcblk*                         # Confirm internal eMMC probed (mmcblk0 or mmcblk1, it varies per boot)
readlink -f /sys/class/block/mmcblk[01]     # Confirm one path contains 4744000.mmc (matches BOOT_DEVICE!)
grep -H '^PARTNAME=' /sys/class/block/*/uevent | sort
# Confirm userdata, super, modem_a/b, bluetooth_a/b appear under 4744000.mmc!
ls -la /sys/class/udc
dmesg | grep -iE 'sdhci|mmc|dwc3|pm6125|ramoops|err|fail' | tail -n 60
```
The screen stays on in this shell and shows the kernel log; it is Debian that turns it off (Phase 3).

### Stage 1 Troubleshooting Notes
- **Return to Android only while its shared `userdata` is intact.** During Stage 1, hold **Volume Down + Power** until FASTBOOT appears, then switch back to the untouched `${STOCK_SLOT}` recorded in Phase 0.
  ```bash
  fastboot --set-active="${STOCK_SLOT}" && fastboot reboot
  ```
- **If the tablet reboots immediately or fails AVB:**
  1. Check that `vendor_boot_<slot>` and `dtbo_<slot>` are the stock ones: with any others ABL goes back to fastboot after about 8 seconds. AVB hash footers make no difference.
  2. If ABL still fails AVB on `vbmeta_system_<slot>`, inspect `fastboot getvar all` and your stock `vbmeta.img` chain offline — **do not run ad-hoc raw `fastboot flash` writes outside `tools/flash.py` preflight**; extend `tools/flash.py` with validated `vbmeta_system` handling instead.
  3. Check `/sys/fs/pstore/` on the next boot (stock Android or a subsequent boot) if the kernel panicked after starting — `ramoops@5d000000` preserves the crash log across warm resets!
- **If you see no USB serial (`0525:a4a7`):** Read the kernel log on the tablet's own screen; the framebuffer console is always built in. To keep it once Debian runs, use `sudo display-ctl default on`.
- **If the tablet hangs before Linux prints anything:** the boot shim draws its progress as coloured bands at the top of the screen; [`start.S`](shim/start.S) lists what they mean.

---

## Phase 3: Stage 2 Full Debian 13 + Docker Cold Boot

First verify the DTB, full RAM and eMMC partitions in the Stage 1 USB shell. With `BOOTCTRL_BACKEND="none"`, check `slot-retry-count` and `slot-successful` for the test slot in fastboot before repeated boots or updates. Follow the [Stage 7 retry instructions](../../docs/device-parity-checklist.md#stage-7--live-cold-boot-hardware-verification-hygiene-tests-review--release) to avoid falling back to Android. Never accept an Android factory reset prompt after installing Debian.

1. **Only proceed on a backed-up tablet whose owner agrees to erase it.** Both the CLI install and the WebUSB install overwrite `userdata`, which Android shares across both slots. Leave the boot partitions on `${STOCK_SLOT}` untouched.
2. Build production boot images and the Debian 13 arm64 + Docker rootfs locally.
   ```bash
   SHELL_MODE=0 initramfs/build.sh xun
   rootfs/build.sh xun
   ```
   For CI builds (`device=xun`, `shell_mode=0`), verify both artifacts' checksums and unpack the production boot bundle as in Phase 2. Decompress `userdata-xun.simg.zst` with `zstd -d` and convert the sparse image with `simg2img` to `out/xun/rootfs/rootfs-xun.ext4`.

   The initramfs build recreates `out/xun/boot/`. Generate `vbmeta` again after building or unpacking the production images.
   ```bash
   python3 tools/avb_footer.py make-vbmeta-disabled --output out/xun/boot/vbmeta-disabled.img
   ```
3. Return to bootloader fastboot. Use the same `${TEST_SLOT}` recorded in Phase 0, even if Stage 1 made it active. Preview the plan with your Wi-Fi and SSH settings. Check every target before removing `--dry-run` to flash.
   ```bash
   python3 tools/flash.py \
     --boot-dir out/xun/boot \
     --slot "${TEST_SLOT}" \
     --keep-stock-partition vendor_boot --keep-stock-partition dtbo \
     --vbmeta out/xun/boot/vbmeta-disabled.img \
     --userdata out/xun/rootfs/rootfs-xun.ext4 \
     --hostname xun-node1 \
     --wifi-ssid "YourNetwork" \
     --wifi-psk "YourPassphrase" \
     --ssh-key ~/.ssh/id_ed25519.pub \
     --dry-run --reboot
   ```
   *(You can also log in directly over the `/dev/ttyGS0` USB serial gadget console at any time!)*
4. After first boot completes, shut down and start from power-off. Connect over SSH (`ssh admin@xun-node1.local`) and verify core boot health without manual mounts or module loads.
   ```bash
   uname -a
   systemctl --failed                                # Target: 0 failed units
   journalctl -u mount-vendor.service --no-pager     # Confirm RO /vendor, modem, bluetooth staging
   ls -la /lib/firmware/updates/qcom/sm6225/xiaomi/xun/ /lib/firmware/updates/qca/ /lib/firmware/updates/qcom/venus-6.0/
   docker run --rm hello-world
   ```
5. Check the screen. The backlight goes off once Debian starts (check in a dark room: a lit backlight still glows behind a black picture):
   ```bash
   systemctl status 'display-off@*' --no-pager
   sudo display-ctl on && sleep 5 && sudo display-ctl off
   display-ctl status --json
   ```
   Then run `sudo display-ctl default on`, reboot, and confirm that the screen stays on. `sudo display-ctl default off` goes back.

### Arch Linux ARM instead of Debian

Use the same boot images and slot. Build with `rootfs/build.sh --distro arch xun` and pass `--userdata out/xun/rootfs-arch/rootfs-xun-arch.ext4` in step 3. `tools/flash.py` detects Arch from the image. **This erases `userdata` again.** In step 4, also check:

```bash
cat /etc/headless-phone/distro                    # arch
nmcli device status                               # wlan0 connected
systemctl status NetworkManager sshd pacman-init xun-firmware rmtfs tqftpserv --no-pager
sudo pacman -Syu
```

Test headless Arch first. The [KDE Plasma example](../../examples/kde-desktop/README.md) is optional and comes after that.

---

## Phase 4: Hardware Parity Verification & Follow-Up Tuning

Work through every applicable subsystem in [`docs/device-parity-checklist.md`](../../docs/device-parity-checklist.md). Record the commit and redacted results. The following checks require working drivers and real operations on the tablet.

- **Video** — Resolve the [Venus probe failure](README.md#video-codec). Do not use the earlier Iris encoder for this check. It can freeze and reset the tablet. Once a working encoder is available, encode a clip with `mfc-encode`, inspect it with `ffprobe`, then decode it with `mfc-decode` and verify the frame count.
- **Audio** — [Speaker playback and microphone recording passed](README.md#audio) on the 8 GB tablet. The five-second listening check is complete. Sound card detection at boot has been intermittent.
- **Battery level** — Verify that `power-metrics` reports a percentage that changes as the battery charges or discharges. Check voltage too. On Debian, verify that `sudo boot-ctl status --json` reports both `battery.capacity_percent` and `battery.voltage_uv`.

The [tested 8 GB tablet has no vibration motor](README.md#hardware-status). Skip the haptics test and leave PM6125 GPIO 8 alone.

Also collect these diagnostics after a cold boot.

```bash
# 1. Unified hardware dashboard
hw-status
hw-status --json

# 2. Networking (onboard WCN3990 Wi-Fi 5)
ip addr show wlan0
iw dev wlan0 link
systemctl status pd-mapper.service tqftpserv.service rmtfs.service --no-pager

# 3. Bluetooth (WCN3950 UART3 + deterministic BD_ADDR)
bt-ctl status
sudo bt-ctl scan --duration 5

# 4. Physical buttons + Hall switch (Power, Vol+, Vol-, SW_LID)
hw-buttons info

# 5. GPU (Adreno 610 render-only) & Venus 6.0 hardware video codec
ls -la /dev/dri                             # Venus does not start yet, so no /dev/video*

# 6. Storage (eMMC 5.1 + microSD — test boot with no card, live insert, and removal!)
lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINT,PARTLABEL

# 7. Power, thermals, brownout-guard, charge-limit & btop
power-metrics
power-metrics --prometheus | head -n 40
brownout-guard --status
charge-limit                                      # Should exit 0 cleanly (CHARGE_LIMIT_ENABLED=0)
btop                                              # Confirm "Qualcomm Snapdragon 680"

# 8. USB-C gadget console (fixed peripheral mode until Phase 4b wires role switching)
systemctl status usb-role.service --no-pager
cat /sys/kernel/config/usb_gadget/headless/UDC

# 9. Portable Frigate NVR auto-detection dry-run (CPU/ONNX + external RTSP)
sudo bash examples/frigate/setup.sh --no-camera --dry-run
```

### Known Follow-Up Hardware Items to Verify Live on `xun`
1. **WCN3950 Bluetooth NVM variant:** In-band sleep is already off (patch `0003`), because the controller stopped answering with it. If `hci0` still fails, check `dmesg | grep -i qca` for the exact NVM filename requested (`cmnv13.bin` vs `cmnv13s.bin`/`cmnv13t.bin`) against what is inside `bluetooth_<slot>/image/`.
2. **Charger IC (`4a84000.i2c@0x6a`), Fuel Gauge (`4a88000.i2c@0x55`) & USB-C Dual-Role Host/OTG (`4a84000.i2c@0x60`):**
   - The charger and the gauge are enabled (patches `0006` and `0007`). The charger is a BQ2589X that reports part number 4 in `REG14`. The gauge is an SH366101 with the registers of the BQ27421. The device tree gives the gauge no `monitored-battery`, because the driver would then reprogram it.
   - `typec@60` (`wusb3801`) stays **deferred**: upstream `wusb3801.c` does not yet drive DWC3's `usb-role-switch` (`usb-role` only binds and unbinds the gadget). Add and verify that before enabling USB-C host or Ethernet mode.
   - **Do NOT run a default `i2cdetect` bus scan**: its writes can change settings of the charger and gauge. The DTS label `i2c1` does not have to be `/dev/i2c-1`; look for `4a84000.i2c` in sysfs.
3. **microSD Card-Detect Polarity (`sdhc_2`, GPIO 88):** Configured with `cd-gpios = <&tlmm 88 GPIO_ACTIVE_HIGH>` (matching stock ABL's `<&tlmm 88 0>` with pull-up in `sdc2_state_on`) and `sdhci-caps-mask = <0x00000002 0x00000000>`. Verified live on the 8 GB tablet (128 GB exFAT UHS-I DDR50 boot detection, hotplug remove/insert, and 64 MB R/W on Arch and Debian).
4. **PM6125 Power-Off (`qcom-pon`):** Test `sudo poweroff`. If `poweroff` reboots the tablet instead of powering off (PMIC `PS_HOLD` default reset behavior), check whether `qcom-pon` needs `PON_PS_HOLD_RST_CTL` configured for `SHUTDOWN` before `PS_HOLD` release.
5. **Audio** — Patch `0007` replaces the APR services of the pinned `sm6225.dtsi` with AudioReach. The four FS1815 amplifiers sit at `0x34` and `0x35` on both `i2c1` and `i2c2`. The card is `SM6225-Xun`, with playback on device 0 and the microphone on device 1 (left channel).
   - When the card is available, `audio-ctl status` reports `backend=qcom-xun`. On [one Debian boot](README.md#audio), the ADSP reported `running` but QRTR services for node 5 and the GPR devices under `qcom,apr` were missing. The cause is unknown.
   - The WCD9370 capture device would suspend after about one second and record zeros from then on. `audio-ctl` keeps it awake while it records and restores the setting afterwards. Recording and loopback need write access to the TX device’s `power/control` when it is set to `auto`. Use `sudo` for those operations.
   - The sound card needs its topology file, which `rootfs/build.sh` and `rootfs/arch/build.sh` compile from [`sound/SM6225-Xun.m4`](sound/SM6225-Xun.m4) directly into the rootfs (images from before this change need a rebuilt rootfs).

### Same-slot update, rollback and WebUSB install

1. Build or download the matching `headless-phone-kernel-xun-*` and `headless-phone-kernel-xun` packages (`.deb` on Debian or `.pkg.tar.zst` on Arch; because `xun` is `experimental`, its kernels are not published to the default release repos yet).
2. Install the kernel packages (`sudo apt install ./headless-phone-kernel-xun-*.deb ./headless-phone-kernel-xun_*.deb` on Debian or `sudo pacman -U ...` on Arch), which stage `/lib/modules/<kver>` and `/usr/lib/headless-phone/boot/<kver>` and invoke `boot-ctl` automatically (to re-flash an already-installed kernel directory manually, run `sudo boot-ctl flash --slot-policy same-slot --boot-dir /usr/lib/headless-phone/boot/<kver>`). Cold boot and verify the update. Run `sudo boot-ctl rollback --reboot`, then start from power-off and verify the previous kernel and modules.
3. Install the local boot and rootfs bundles through WebUSB in Chromium from the Cloudflare Pages HTTPS branch preview. Check the flash plan targets the original test slot. **This erases shared `userdata` again.** Confirm a clean cold boot and login with the seeded SSH key.

---

## Phase 5: Promoting `xun` & Submitting Your PR

Debian and Arch are promoted separately. The steps below are for Debian. For Arch, run the same tests on an Arch install, record them under `distros.arch` in `hardware-verification.json` and set `ARCH_VERIFICATION_STATUS="verified"` (see the [checklist appendix](../../docs/device-parity-checklist.md#appendix-optional-second-os-arch-linux-arm)).

Once live hardware testing succeeds, follow Stage 7 for promotion. Same-slot OTA can keep `BOOTCTRL_BACKEND="none"`. Enabling `gpt-ab` requires separate hardware qualification, including read-only inspection with `sudo mark-boot-ok --backend gpt-ab --inspect`, controlled write and read-back tests, and pinning the tested bootloader version.

Two more checks are needed on the tablet before promotion:

- [x] **Touch after a headless boot:** verified on the 8 GB Huaxing tablet (`43eee89` Arch RAM boot) — booting with the screen off (`display-ctl default off`) and running `sudo display-ctl on` delivers touch events cleanly.
- [ ] **BOE panel:** on a tablet with that panel, verify that `PANEL=boe` images show a picture and that touch works. Nothing stops a boot image for the wrong panel yet: add panel-mismatch checks to `boot-ctl` and `tools/flash.py` before BOE images go into a release.

1. Update [`devices/xun/device.env`](device.env) with any reconciled partition sizes, `FASTBOOT_PRODUCTS`, kernel patches, and `BOOTCTRL_*` settings.
2. Record the live results in `devices/xun/hardware-verification.json`, set `DEVICE_VERIFICATION_STATUS="verified"` in `device.env`, update `statusLabel`/`statusSummary` in [`web/scripts/sync-devices.mjs`](../../web/scripts/sync-devices.mjs), and run `python3 tools/verify_device_profiles.py && (cd web && pnpm run sync-devices)`. A real browser WebUSB install has to pass first (see [`AGENTS.md`](../../AGENTS.md)).
3. Add `xun` to the default matrix in [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) (every default `DEVICES_JSON`).
4. Update [`devices/xun/README.md`](README.md), root [`README.md`](../../README.md), and [`docs-site/`](../../docs-site/) (`getting-started/*`, `hardware/overview.mdx`, `porting/*`) with live-verified results and honest notes on any unavailable subsystems.
5. Run the full verification suite from [`AGENTS.md`](../../AGENTS.md):
   ```bash
   git diff --check
   bash -n kernel/build.sh initramfs/build.sh rootfs/build.sh examples/frigate/setup.sh devices/*/device.env
   python3 -c 'import yaml; yaml.safe_load(open(".github/workflows/ci.yml"))'
   umask 022 && python3 -m unittest discover -s tests
   (cd web && pnpm run sync-devices && pnpm run typecheck && pnpm run test && pnpm run build)
   (cd docs-site && pnpm run check && pnpm build)
   ```
6. Open a PR against `master` including your live `hw-status --json`, `systemctl --failed`, and `mount-vendor` verification logs!
