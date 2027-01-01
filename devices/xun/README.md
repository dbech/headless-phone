# Xiaomi Redmi Pad SE (`xun` / Qualcomm SM6225)

> **Status: Experimental, for both Debian 13 and Arch Linux ARM.** Full CLI install (`boot` + `init_boot` keeping stock `vendor_boot` and `dtbo`) and same-slot `os-upgrade` apply/rollback passed on one 8 GB Huaxing tablet for both Debian and Arch, plus power-off cold boot on Debian (see [Hardware Status](#hardware-status)). Not yet tested: WebUSB install, Arch power-off cold boot, Hall switch, the 4 and 6 GB models, and the BOE panel.
> Taking over this port with a physical Xiaomi Redmi Pad SE 11"? Start with **[`BRINGUP-GUIDE.md`](BRINGUP-GUIDE.md)** for the full step-by-step triage, unlock, Stage 1 bring-up, and verification playbook.

Debian 13 is the default OS. The same kernel and boot images also run [Arch Linux ARM](#arch-linux-arm). To use the tablet as a tablet, with its screen, touch and sound, add the optional [KDE Plasma example](../../examples/kde-desktop/README.md) to an Arch install.

Mainline Linux (`sm6225-mainline` `7.2.9`) + bare-metal Debian 13 (`trixie`) or Arch Linux ARM + Docker profile for the **Xiaomi Redmi Pad SE 11"** (2023, codename `xun`, models `23073RPBFG` / `23073RPBFC`, Qualcomm Snapdragon 680 / SM6225 "Khaje", 4/6/8 GiB RAM, 128/256 GiB eMMC 5.1, microSD, Wi-Fi 5).

*(Not compatible with the 2024 **Redmi Pad SE 8.7** MediaTek Helio G85 models `flare` / `spark`.)*

## Patch Organization (Upstreamable vs Downstream)

Patches under [`patches/`](patches/) keep upstreamable hardware enablement cleanly separated from Xiaomi bootloader compatibility:

1. [`0001-arm64-dts-qcom-add-xiaomi-xun-headless-dts.patch`](patches/0001-arm64-dts-qcom-add-xiaomi-xun-headless-dts.patch) — *(upstreamable)* Adds `arch/arm64/boot/dts/qcom/sm6225-xiaomi-xun.dts` enabling eMMC 5.1 with its command queue (`sdhc_1` / `4744000.mmc`), microSD (`sdhc_2` / `4784000.mmc`, GPIO 88 active-high CD), fixed-peripheral High-Speed USB-C gadget (`usb_dwc3` for Stage 1/2 console), `i2c1` bus (KTZ8866 IPS backlight `@0x11` + `TLMM GPIO 102`, plus the Type-C controller bus), 11" 1200×1920 `simple-framebuffer` (`0x5c000000`), WCN3990 Wi-Fi / WCN3950 Bluetooth (`qcom,wcn3950-bt`), Adreno 610 headless render GPU, Venus 6.0 hardware video codec, ADSP/CDSP/MPSS remoteprocs, physical buttons + Hall switch, `ramoops@5d000000` pstore, and `qcom,pshold`.
2. [`0002-arm64-dts-qcom-sm6225-use-khaje-cluster-idle-states.patch`](patches/0002-arm64-dts-qcom-sm6225-use-khaje-cluster-idle-states.patch) — *(upstreamable)* Uses the cluster idle state of the stock SM6225 device tree instead of the SM6115 ones.
3. [`0003-Bluetooth-hci_qca-keep-in-band-sleep-off-on-WCN3950.patch`](patches/0003-Bluetooth-hci_qca-keep-in-band-sleep-off-on-WCN3950.patch) — *(workaround, not upstreamable as is)* Without it the Bluetooth controller stops answering once its firmware is loaded. With it, suspend fails while Bluetooth is on (`qca_suspend()` waits for in-band sleep), which headless-phone does not use.
4. [`0004-ASoC-codecs-add-Foursemi-FS1815-speaker-amplifier.patch`](patches/0004-ASoC-codecs-add-Foursemi-FS1815-speaker-amplifier.patch) — Driver for the four FS1815 speaker amplifiers, from the GPL-2.0-only driver of [redmi_pad_se_xun_linux](https://github.com/xushengfeng/redmi_pad_se_xun_linux).
5. [`0005-ASoC-wcd937x-bound-the-DT-channel-mapping-to-the-cha.patch`](patches/0005-ASoC-wcd937x-bound-the-DT-channel-mapping-to-the-cha.patch) — *(backport)* Mainline fix: keeps the WCD9370 driver inside its channel mapping array.
6. [`0006-power-supply-bq25890-accept-the-BQ2589X-of-Xiaomi-ta.patch`](patches/0006-power-supply-bq25890-accept-the-BQ2589X-of-Xiaomi-ta.patch) — *(upstreamable)* The charger has the registers of the BQ25890 but reports part number 4. Only that number is added.
7. [`0007-arm64-dts-qcom-sm6225-xun-add-sound-battery-gauge-an.patch`](patches/0007-arm64-dts-qcom-sm6225-xun-add-sound-battery-gauge-an.patch) — *(upstreamable)* Device tree nodes for the amplifiers, the WCD9370 codec, AudioReach, the battery gauge and the charger.
8. [`0008-clk-qcom-dispcc-sm6375-make-the-SM6225-variant-usabl.patch`](patches/0008-clk-qcom-dispcc-sm6375-make-the-SM6225-variant-usabl.patch) — *(upstreamable)* Builds the display clock controller driver for SM6225 and adds the halt registers it lacked.
9. [`0009-drm-msm-dsi-support-more-than-one-DSC-slice-per-pack.patch`](patches/0009-drm-msm-dsi-support-more-than-one-DSC-slice-per-pack.patch) — *(upstreamable)* Lets a DSI panel driver ask for several DSC slices in one packet. These panels expect both 600 pixel slices of a line together.
10. [`0010-drm-panel-add-the-Xiaomi-Redmi-Pad-SE-11-panels.patch`](patches/0010-drm-panel-add-the-Xiaomi-Redmi-Pad-SE-11-panels.patch) — *(upstreamable)* Panel driver for the Huaxing and BOE modules, 1200×1920 at 90 Hz. Only Huaxing has been tested.
11. [`0011-Input-add-FocalTech-FT8203-SPI-touchscreen-driver.patch`](patches/0011-Input-add-FocalTech-FT8203-SPI-touchscreen-driver.patch) — Touchscreen driver, based on the GPL-2.0-only driver of [redmi_pad_se_xun_linux](https://github.com/xushengfeng/redmi_pad_se_xun_linux).
12. [`0012-remoteproc-qcom-q6v5-do-not-log-repeated-handovers.patch`](patches/0012-remoteproc-qcom-q6v5-do-not-log-repeated-handovers.patch) — Turns a harmless error into a debug message. The ADSP triggers it about five times a second while a motion sensor is read.
13. [`0013-arm64-dts-qcom-sm6225-xun-add-display-panel-and-touchscreen.patch`](patches/0013-arm64-dts-qcom-sm6225-xun-add-display-panel-and-touchscreen.patch) — *(upstreamable)* Panel and touchscreen nodes. `sm6225-xiaomi-xun.dts` describes the Huaxing module; `sm6225-xiaomi-xun-boe.dts` changes the two properties that differ for BOE.
14. [`0014-mmc-sdhci-msm-keep-CPUs-out-of-deep-idle-during-tran.patch`](patches/0014-mmc-sdhci-msm-keep-CPUs-out-of-deep-idle-during-tran.patch) — Limits system-wide CPU wake-up latency to 44 µs while the eMMC or microSD controller is active (including its 50 ms runtime autosuspend delay; battery impact unmeasured), like the stock kernel. Otherwise small reads wait for a CPU to leave deep idle.
15. [`0015-mmc-sdhci-msm-poll-queued-tasks-every-2.3-us.patch`](patches/0015-mmc-sdhci-msm-poll-queued-tasks-every-2.3-us.patch) — Asks the eMMC every 2.3 µs whether a queued task is ready (down from the 213 µs reset value). With CQE enabled (`0001` + `0014` + `0015`), parallel 4K reads (~3×) and sequential reads (~22%) improve while single-request 4K read latency stays ~40 µs higher than without CQE.
16. [`0016-arm64-dts-qcom-sm6225-xun-xiaomi-abl-compat.patch`](patches/0016-arm64-dts-qcom-sm6225-xun-xiaomi-abl-compat.patch) — *(downstream Xiaomi ABL only, always last)* Adds a `/memory` placeholder that the boot shim fills in, plus the IDs and nodes ABL looks for in a `vendor_boot` DTB.

## Boot Shim and RAM Size

ABL starts the kernel with the DTB and ramdisk from `vendor_boot`, not with ours. So the "kernel" in `boot.img` is a small [shim](shim/start.S) that carries our DTB, kernel and ramdisk, and starts them. From ABL it takes two things ([`handoff.c`](shim/handoff.c)):

- **The RAM map.** It differs between the 4, 6 and 8 GB models, so it is not hard-coded. It also ends the first bank at `0x7bb00000`; a DTB that claimed the memory above that froze the tablet within minutes under load.
- **The bootconfig**, which has the active slot (`androidboot.slot_suffix`).

If ABL gives no usable map, Linux starts with the 2 GB that every model has.

Everything Linux needs is in `boot`. It also starts from RAM, which writes nothing, so that is the way to try a build:

```bash
fastboot boot out/xun/boot/boot.img
```

**Keep the stock `vendor_boot` and `dtbo`.** With our own `vendor_boot`, our own no-op `dtbo`, or both, ABL goes back to fastboot after about 8 seconds, with or without AVB hash footers (tested on an 8 GB tablet). So the profile has `HAS_VENDOR_BOOT="0"` and `HAS_DTBO="0"`, and only `boot` and `init_boot` are built, flashed and updated. If they were overwritten, flash the ones from your backup of the stock firmware.

## Xiaomi SM6225 ABL Boot Requirements

Stock Xiaomi SM6225 (Khaje) Header v4 ABL boots:

- **Android Boot Header v4 with split `init_boot`**: uncompressed arm64 `Image` in `boot_<slot>` (128 MiB), LZ4 generic ramdisk in `init_boot_<slot>` (8 MiB), and the stock `vendor_boot_<slot>` (96 MiB) and `dtbo_<slot>` (24 MiB). No AVB hash footers are needed.
- **Disabled AVB (`vbmeta_<slot>`, `flags=3`)**: generated via `tools/avb_footer.py make-vbmeta-disabled` (or automatically by the WebUSB installer).
- **`options msm separate_gpu_kms=1`** keeps Adreno 610 exposed as a render GPU node.

## Screen

The screen is off by default, as on every other device, under Debian and Arch. The kernel starts on the bootloader's framebuffer (`simple-framebuffer`, 1200×1920 at `0x5c000000`) with a text console on it, so boot messages stay visible until the OS starts. The panel driver (patches `0008`–`0010` and `0013`) takes over when `mount-vendor` loads `msm`. `display-off@.service` turns the screen and its KTZ8866 backlight (`i2c1@0x11`, enable GPIO 102) off, blanks `fb*` so closing DRM does not re-enable the framebuffer console, and `/etc/systemd/system/getty@tty1.service.d/10-keep-dark.conf` disables systemd's TTY reset/vhangup/VT disallocation on `tty1` so `getty@tty1` does not unblank the panel on boot or shutdown.

To use the screen, turn it on from the running tablet:

```bash
sudo display-ctl on --brightness 40   # until the next boot
sudo display-ctl off
sudo display-ctl default on           # on at every boot; "off" or "reset" goes back
```

### Panel Variants

The tablet comes with a Huaxing or a BOE display module. Each needs its own panel timing and touchscreen firmware, so each has its own DTB (`PANEL_DTBS` in [`device.env`](device.env)). `kernel/build.sh xun` builds both. `initramfs/build.sh` packs one of them into `boot.img`:

```bash
initramfs/build.sh xun              # Huaxing (default, tested)
PANEL=boe initramfs/build.sh xun    # BOE (untested)
```

If the screen goes black once the OS starts and `display-ctl on` does not bring it back, try the other variant with `fastboot boot`, which writes nothing.

### Device Overlay

[`overlay/`](overlay/) goes into both the Debian and the Arch image, on top of the shared [`rootfs/overlay/`](../../rootfs/overlay/):

- **`xun-firmware.service`** runs after `mount-vendor`. It mounts the stock `odm` partition read-only, links the touchscreen firmware from there and then loads the touchscreen driver. If `hexagonrpcd` is installed, it also mounts `dsp_<slot>` and `persist` read-only for a moment and stages the motion and light sensor files in `/var/lib/xun-firmware/adsp` with a slot-and-source stamp (refreshing `dsp/` and `sensors/config` automatically after an A/B slot switch or stock firmware update while preserving the live `sensors/registry`). The files stay on the tablet and nothing is written to the stock partitions. Only the Arch image has `hexagonrpcd`, so Debian has touch but no sensors.
- **ALSA UCM2 profiles** describe the speakers, headphones and microphones for PipeWire and other desktop audio software.
- **udev rules** set the sensor type and orientation, keep the microphone codec awake, hide the stock partitions from file managers and leave the ADSP stopped after a crash, because the sound driver does not survive its restart.
- **Suspend is disabled** (`sleep.conf.d`), because it is untested on this tablet.

## Hardware Status

sto0ka tested the 8 GB model with `fastboot boot` and a fresh Debian rootfs in a directory on `userdata`. The initial tests used `7a414fb`, the screen tests used `8417731`, [the audio and power tests](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994143038) used `fd256fa` and `209fbe2`, and [the panel, touch, and microSD tests](https://github.com/dbech/headless-phone/pull/32#issuecomment-8063990720) used `43eee89` (where panel and touch drivers loaded, the screen stayed dark on boot, `display-ctl on`/`off` worked, and the active-high microSD fix detected the card; the only failed unit was `systemd-networkd-wait-online` because no Wi-Fi was configured).

The table covers Debian. For Arch, see [What Worked on Arch](#what-worked-on-arch).

| Subsystem | Status | Evidence |
|---|---|---|
| Boot | Works from flash and RAM | Full CLI install (`boot` + `init_boot`, disabled `vbmeta`, `userdata`, stock `vendor_boot`/`dtbo`) reached `running` with 0 failed units on Debian and Arch (`6a0e80c`); `/` grew to 220 GB; power-off cold boot (cable out) passed on Debian. Note: `poweroff` with USB plugged in restarts after ~9 s, and `fastboot --set-active=a` takes ~2.5 min after writing `userdata`. |
| RAM | Works | `MemTotal` 7748684 kB |
| eMMC and firmware staging | Works | All partitions found; `mount-vendor` mounts them read-only |
| Wi-Fi | Works | DHCP, DNS, internet |
| Bluetooth | Works | `bt-ctl scan` finds 20+ devices (patch `0003`) |
| GPU | Works | `gpu-ctl info` live checks pass |
| Modem, ADSP and CDSP processors | All reported `running` | On one boot the [audio services](#audio) were missing even though the ADSP was running. |
| Docker | Works | `docker run hello-world` |
| Screen | Works | Off by default; `display-ctl on`, `off`, `brightness` and `default on` across a reboot. Verified with both the bootloader framebuffer and the new DSI panel driver (`43eee89`). |
| Video codec | Venus does not work in this build | [A separate Iris build decoded H.264](#video-codec). Encoding froze and reset the tablet. |
| Battery level and charger | PC charging observed | `power-metrics` reported 60%, 3.98 V and +150 to +200 mA at the battery. [On a later Debian boot](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994787724), `os-upgrade status --json` reported 60%, 3.979 V, `Charging` and `battery.ok=true`. A percentage change during one Debian session and wall charging remain unverified. |
| Speakers and microphone | Playback and recording passed | [sto0ka heard speech at both ends of a five-second recording](#audio). Sound card detection at boot has been intermittent. |
| Vibration motor | Absent on the tested 8 GB tablet | [sto0ka found no vibrator in either stock xun overlay or the Android vendor configuration](https://github.com/dbech/headless-phone/pull/31#issuecomment-7991440857). A 1.5 s pulse on PM6125 GPIO 8 produced no vibration. [Notebookcheck](https://www.notebookcheck.net/Xiaomi-Redmi-Pad-SE-Tablet-review-Downgrade-instead-of-improvement.792534.0.html) also reports no motor on the 11-inch model. |
| microSD | Works | Verified on both Arch and Debian with `GPIO_ACTIVE_HIGH` CD on GPIO 88 (128 GB exFAT UHS-I DDR50 detected at boot and on hotplug; 64 MB R/W check passed at 28 MB/s write / 35 MB/s read). |
| Physical buttons | Works | `hw-buttons` verified Power, Volume Up, and Volume Down press/release on Arch (`43eee89`). |
| Hall switch | Not tested | No magnetic cover on hand during testing. |
| Same-slot OTA & rollback | Works (Debian & Arch) | `os-upgrade apply --slot-policy same-slot --require-checksums --bundle-dir` + restart and `os-upgrade rollback --reboot` passed on both Debian and Arch (`6a0e80c` ↔ `43eee89`), with all 10 boot images matching pre-update checksums and slot `b`/modem/calibration/`super` untouched. |
| WebUSB install | Not tested | Needs live Chromium WebUSB test with the `HAS_VENDOR_BOOT=0` / `HAS_DTBO=0` layout. |
| 4 and 6 GB models, BOE panel | Not tested | |

## Audio

On the 8 GB tablet running Debian, [sto0ka heard speech at both ends of a five-second recording](https://github.com/dbech/headless-phone/pull/31#issuecomment-7999185845) made with `audio-ctl record`. The mixer and SoundWire TX power settings returned to their previous values. The recording was deleted.

The `SM6225-Xun` card appeared automatically on the three preceding boots. On the boot used for this test, the ADSP reported `running`, but QRTR listed no services for node 5 and `qcom,apr` registered no GPR devices. The card appeared after sto0ka restarted the ADSP through `remoteproc`. The same intermittent startup behavior was later seen on 2 of 9 boots across `ccd9b3a` and `43eee89` (1 Arch, 1 Debian — both coinciding with unusually fast ~240 ms ADSP startup where `qcom,apr` never logged `Adding APR/GPR dev`). The root cause is still unknown.

[Earlier tests](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994143038) confirmed an 880 Hz tone near both ends of a five-second recording and restoration of the mixer and TX power settings even on SIGTERM. With the changes through `d533a30`, [`audio-ctl tone` and a one-second recording](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994787724) both exited successfully.

## Video Codec

The pinned kernel exposes no codec node for `mfc-decode` or `mfc-encode`. The stock firmware needs 7 MiB. The device tree reserves 5 MiB and the Venus driver caps the firmware at 6 MiB. Either check can return `-22` before authentication.

[sto0ka's RAM-only test](https://github.com/dbech/headless-phone/pull/31#issuecomment-7992375385) raised both limits and [shortened the audio DSP reservation](https://github.com/dbech/headless-phone/pull/31#issuecomment-7989985049) to avoid overlap at the stock video address (`0x55b17000`). Venus booted and resumed, then timed out waiting for the firmware to complete `SYS_INIT` (`-110`).

The pinned Venus driver speaks Gen1. [sto0ka checked the stock files on read-only `vendor_a`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7992634674). Both the preferred `venus.mbn` (2.6) and the fallback `vpu20_1v.mbn` (2.4) use Gen2.

On [the first Iris diagnostic boot](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994787724), opening the codec failed while enabling `gcc_video_venus_clk_src` (`-16`). After the GPLL11 fix, [the stock Gen2 firmware answered `SYS_INIT`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7995806857). On the separate [Iris test branch](https://github.com/dbech/headless-phone/tree/test/xun-iris), sto0ka decoded the same 30-frame H.264 clip with `mfc-decode` on five RAM boots. Every frame matched the software reference byte for byte.

**Do not use older Iris builds for encoding on `xun`.** On [the final RAM boot](https://github.com/dbech/headless-phone/pull/31#issuecomment-8000107876), both encoder ports started and stopped with empty queues. During a real encode the tablet froze after the first raw frame was queued and reset without producing output. The cause is unknown. The [earlier restart](https://github.com/dbech/headless-phone/pull/31#issuecomment-7996604623) may be related. The [Iris branch now disables the encoder on `xun`](https://github.com/dbech/headless-phone/blob/0a3964f1e59ba3b46e89eadcd7dc68f9a09ee22f/devices/xun/IRIS-TEST.md).

## Zero-Blob Runtime Firmware Staging

No proprietary Qualcomm or Xiaomi firmware blobs are redistributed in this repository. At boot, [`mount-vendor`](../../rootfs/overlay/usr/local/sbin/mount-vendor) (`QCOM_FIRMWARE_SUBDIR="qcom/sm6225/xiaomi/xun"`) reads strictly from the tablet's own read-only partitions:

- `super` (`vendor_<slot>`, block-level read-only `dm-linear` EROFS at `/vendor`): squashes split `a610_zap.mdt`+`.bNN` (or links `a610_zap.mbn`) to `/lib/firmware/updates/qcom/sm6225/xiaomi/xun/a610_zap.mbn` and links/squashes Venus 6.0 firmware to `/lib/firmware/updates/qcom/venus-6.0/venus.mbn`.
- Active-slot `modem_<slot>` (read-only VFAT, `nosuid,nodev,noexec`): squashes split PIL ELF `.mdt`+`.bNN` into `/lib/firmware/updates/qcom/sm6225/xiaomi/xun/{adsp,cdsp,modem}.mbn` and copies `*.jsn` PD manifests plus `wlanmdsp.mbn` / `bdwlan*` for WCN3990 Wi-Fi (`tqftpserv` + `rmtfs`).
- Active-slot `bluetooth_<slot>` (read-only VFAT, `nosuid,nodev,noexec`): links WCN3950/WCN3990 rampatch + NVM (`cmbtfw*.tlv`/`cmnv*.bin` and `crbtfw*.tlv`/`crnv*.bin`) directly under `/lib/firmware/updates/qca/` and assigns a deterministic per-device BD_ADDR over the kernel Bluetooth MGMT socket.

Debian's redistributable `non-free-firmware` (`firmware-atheros`, `firmware-qcom-soc`, `firmware-mediatek`, `firmware-realtek`, `wireless-regdb`) supplies mainline `ath10k/WCN3990/hw1.0/{firmware-5.bin,board-2.bin}`, `qcom/a630_sqe.fw`, and USB-C OTG Ethernet/Wi-Fi adapter firmware. Onboard `ath10k_snoc` is pinned to `wlan0` via [`10-qcom-wifi-wlan0.link`](../../rootfs/overlay/etc/systemd/network/10-qcom-wifi-wlan0.link).

> **Note on `rmtfs.service`:** Unlike cellular phones with PCIe Wi-Fi (`pdx223`), the Redmi Pad SE is a Wi-Fi-only tablet whose WCN3990 SNOC Wi-Fi (`ath10k_snoc`) loads `wlanmdsp.mbn` via `remoteproc_mpss`, `tqftpserv`, and `rmtfs`. `DISABLE_SERVICES` is therefore empty on `xun` so `rmtfs.service` starts cleanly after `mount-vendor.service`.

## Build and Flash

Install `m4` on the build host for the AudioReach topology. The first installation of this topology needs a fresh rootfs. The system overlay in `os-upgrade` does not install firmware files.

```bash
# 1. Build sm6225-mainline Linux 7.2.9 kernel + DTB
kernel/build.sh xun

# 2. Package Header v4 boot/init_boot (vendor_boot and dtbo stay stock)
#    (Pass SHELL_MODE=1 for initial non-destructive Stage 1 bring-up!)
initramfs/build.sh xun

# 3. Build Debian 13 (trixie) arm64 + Docker rootfs
rootfs/build.sh xun
# or Arch Linux ARM + Docker, with the same boot images
rootfs/build.sh --distro arch xun
```

For the BOE panel, use `PANEL=boe initramfs/build.sh xun` in step 2.

### First-Time Install (Disables AVB on Inactive Slot + Writes `userdata`)

> **WARNING — Shared `userdata` partition:** Flashing `--userdata` wipes the tablet's shared `userdata` partition (used by Android across both A/B slots). Complete Stage 1 (`SHELL_MODE=1` without `--userdata`) first per [`BRINGUP-GUIDE.md`](BRINGUP-GUIDE.md), record your active stock slot (`STOCK_SLOT`) and opposite inactive slot (`TEST_SLOT`), and keep a matching stock Xiaomi fastboot ROM backed up.

```bash
# Generate unsigned AVB0 verification-disabled vbmeta.img (4096 bytes, flags=3)
python3 tools/avb_footer.py make-vbmeta-disabled --output out/xun/boot/vbmeta-disabled.img

# Flash boot set + disabled vbmeta to your inactive TEST_SLOT (opposite of fastboot current-slot)
# and Debian rootfs to userdata
python3 tools/flash.py \
  --boot-dir out/xun/boot \
  --slot "${TEST_SLOT}" \
  --keep-stock-partition vendor_boot --keep-stock-partition dtbo \
  --vbmeta out/xun/boot/vbmeta-disabled.img \
  --userdata out/xun/rootfs/userdata-xun.simg \
  --reboot
```

### Routine Kernel / OS Upgrades

Once Debian is installed and verified, upgrade OS packages with `sudo apt update && sudo apt upgrade`. Because `xun` is still `experimental`, its kernel packages are excluded from the published release repositories until promoted: build local `headless-phone-kernel-xun` `.deb` packages (`packages/kernel/build-deb.sh --device xun ...`) and install them (`sudo apt install ...`, which invokes `boot-ctl` automatically and supports `sudo boot-ctl rollback --reboot`). For manual boot-only flashes via `tools/flash.py`, always extract the matching `out/xun/boot/modules-<kver>.tar.zst` onto the tablet (`sudo tar --keep-directory-symlink --zstd -xf modules-<kver>.tar.zst -C /`) before rebooting so `ath10k_snoc` and other modules stay in sync.

## Arch Linux ARM

Arch is an alternative to Debian on `userdata`, not an addition to it. It uses the same kernel, boot images, hardware commands, `mount-vendor`, `boot-ctl` and `admin` user. The rest is normal Arch Linux ARM: `pacman`, NetworkManager and zram.

### Build

Run steps 1 and 2 of [Build and Flash](#build-and-flash), then:

```bash
rootfs/build.sh --distro arch xun
```

The host needs `unshare`, `gpg`, `curl`, `git`, `zstd`, `mkfs.ext4` and `img2simg`, and on x86-64 also `qemu-user-static` with binfmt_misc. The output is in `out/xun/rootfs-arch/`: `rootfs-xun-arch.ext4`, `userdata-xun-arch.simg`, `headless-phone-system-xun-arch.tar.zst` and the source and license reports. [`arch/`](arch/) adds what this tablet needs: firmware packages, a PKGBUILD for `rmtfs`, `tqftpserv` and `hexagonrpcd`, and Wi-Fi settings.

### Flash

> **WARNING:** `--userdata` erases the shared `userdata` partition, as with Debian. Note that `fastboot --set-active=<slot>` takes ~2.5 minutes after flashing `userdata` (it is not stuck).

Generate `vbmeta-disabled.img` as in [First-Time Install](#first-time-install-disables-avb-on-inactive-slot--writes-userdata), then preview:

```bash
python3 tools/flash.py \
  --boot-dir out/xun/boot \
  --slot "${TEST_SLOT}" \
  --keep-stock-partition vendor_boot --keep-stock-partition dtbo \
  --vbmeta out/xun/boot/vbmeta-disabled.img \
  --userdata out/xun/rootfs-arch/rootfs-xun-arch.ext4 \
  --distro arch \
  --hostname xun-arch \
  --wifi-ssid "YourNetwork" \
  --wifi-psk "YourPassphrase" \
  --ssh-key ~/.ssh/id_ed25519.pub \
  --dry-run --reboot
```

`tools/flash.py` reads the OS from `/etc/headless-phone/distro` in the image and writes the Wi-Fi settings as a NetworkManager profile. `--distro arch` is optional: it refuses an image that is not Arch.

### Use

- Log in as `admin` with the password `headless`, unless you changed them while flashing.
- **Wi-Fi:** `sudo nmcli device wifi connect "YourNetwork" --ask`. Without a network, use the USB serial console. Protected management frames (802.11w) are off, because the chip receives nothing with them on. A WPA3-only network needs them, so use WPA2 or a mixed WPA2/WPA3 network.
- **Updates:** `sudo pacman -Syu` updates Arch packages and headless-phone system tools. Because `xun` is `experimental`, its kernel packages are excluded from the published release repos until promoted; install locally built `headless-phone-kernel-xun` `.pkg.tar.zst` packages (`packages/kernel/build-arch-pkg.sh --device xun ...`), which invoke `boot-ctl` automatically and roll back with `sudo boot-ctl rollback --reboot`.
- **Desktop:** `sudo bash examples/kde-desktop/setup.sh` installs KDE Plasma in tablet mode. See [`examples/kde-desktop/`](../../examples/kde-desktop/README.md).

### What Worked on Arch

sto0ka tested both RAM boots (`43eee89`, including KDE Plasma autologin and `--no-autologin` with Breeze + `plasma-keyboard`) and a full CLI install onto `userdata` (slot `a`, `6a0e80c` with stock `vendor_boot` and `dtbo`) on the 8 GB / Huaxing tablet. On the full install, headless Arch reached `running` with 0 failed units, `/` expanded to 220 GB, Wi-Fi, SSH, `ttyGS0`, Docker, `pacman -Sy`, PC charging, microSD, and same-slot `os-upgrade` apply + rollback (`6a0e80c` → `43eee89` and back, with slot `b`/modem/calibration/`super` checksums unchanged) all passed. *(Arch power-off cold boot with cable removed, WebUSB install, Hall switch, BOE panel, and 4/6 GB models remain untested.)*

| Subsystem | Result |
|---|---|
| Screen, brightness, GPU | Worked (stays dark on boot/shutdown via `10-keep-dark.conf`; `display-ctl on`/`off` works) |
| Touch, on-screen keyboard | Worked (both in Plasma and headless after `display-ctl on` from screen-off boot; `--no-autologin` SDDM touch login verified with Breeze + `plasma-keyboard`) |
| Rotation (accelerometer) | Worked |
| microSD (`sdhc_2`) | Worked (`GPIO_ACTIVE_HIGH` CD on GPIO 88; 128 GB exFAT UHS-I DDR50 hotplug + 64 MB R/W) |
| Physical buttons | Worked (`hw-buttons`: Power, Volume Up, Volume Down) |
| Docker & `pacman` | Worked (`docker run --rm hello-world`, native Landlock `pacman -Sy`, passwordless `sudo`) |
| Wi-Fi | Worked, without 802.11w |
| Bluetooth | Finds devices; pairing untested |
| Speakers, internal microphone | Worked (intermittent ADSP sound-card race seen on 2 of 9 boots) |
| Headphones, headset microphone | Set up, untested |
| Battery level, charging from USB | Worked |
| Clock | Kept across restarts and corrected over the network; the hardware clock cannot be set |
| Video codec | Does not work, see [Video Codec](#video-codec); the CPU decodes video |
| Cameras | Not supported |
| Suspend | Untested and disabled |

## Credits and Licenses

- **[sto0ka](https://github.com/sto0ka)** wrote the Arch Linux ARM port with its display, touchscreen and sensor support, and did the hardware testing on this page.
- **[xushengfeng/redmi_pad_se_xun_linux](https://github.com/xushengfeng/redmi_pad_se_xun_linux)** is the source of the FS1815 amplifier driver (`0004`), the basis of the FT8203 touchscreen driver (`0011`) and of parts of the device tree (GPL-2.0-only), and of the audio topology (BSD-3-Clause).

These files keep their own license headers. Kernel patches are GPL-2.0-only. No vendor firmware is included or downloaded.
