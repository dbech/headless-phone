# Xiaomi Redmi Pad SE (`xun` / Qualcomm SM6225)

> **Status: Experimental — boots Debian 13 on an 8 GB tablet** (see [Hardware Status](#hardware-status)). The 4 and 6 GB models use the same code but are untested.
> Taking over this port with a physical Xiaomi Redmi Pad SE 11"? Start with **[`BRINGUP-GUIDE.md`](BRINGUP-GUIDE.md)** for the full step-by-step triage, unlock, Stage 1 bring-up, and verification playbook.

Mainline Linux (`sm6225-mainline` `7.2.9`) + bare-metal Debian 13 (`trixie`) arm64 + Docker profile for the **Xiaomi Redmi Pad SE 11"** (2023, codename `xun`, models `23073RPBFG` / `23073RPBFC`, Qualcomm Snapdragon 680 / SM6225 "Khaje", 4/6/8 GiB RAM, 128/256 GiB eMMC 5.1, microSD, Wi-Fi 5).

*(Not compatible with the 2024 **Redmi Pad SE 8.7** MediaTek Helio G85 models `flare` / `spark`.)*

## Patch Organization (Upstreamable vs Downstream)

Patches under [`patches/`](patches/) keep upstreamable hardware enablement cleanly separated from Xiaomi bootloader compatibility:

1. [`0001-arm64-dts-qcom-add-xiaomi-xun-headless-dts.patch`](patches/0001-arm64-dts-qcom-add-xiaomi-xun-headless-dts.patch) — *(upstreamable)* Adds `arch/arm64/boot/dts/qcom/sm6225-xiaomi-xun.dts` enabling eMMC 5.1 (`sdhc_1` / `4744000.mmc`), microSD (`sdhc_2` / `4784000.mmc`, GPIO 88 active-low CD), fixed-peripheral High-Speed USB-C gadget (`usb_dwc3` for Stage 1/2 console), `i2c1` bus (KTZ8866 IPS backlight `@0x11` + `TLMM GPIO 102`, plus the Type-C controller bus), 11" 1200×1920 `simple-framebuffer` (`0x5c000000`), WCN3990 Wi-Fi / WCN3950 Bluetooth (`qcom,wcn3950-bt`), Adreno 610 headless render GPU, Venus 6.0 hardware video codec, ADSP/CDSP/MPSS remoteprocs, physical buttons + Hall switch, `ramoops@5d000000` pstore, and `qcom,pshold`.
2. [`0002-arm64-dts-qcom-sm6225-use-khaje-cluster-idle-states.patch`](patches/0002-arm64-dts-qcom-sm6225-use-khaje-cluster-idle-states.patch) — *(upstreamable)* Uses the cluster idle state of the stock SM6225 device tree instead of the SM6115 ones.
3. [`0003-Bluetooth-hci_qca-keep-in-band-sleep-off-on-WCN3950.patch`](patches/0003-Bluetooth-hci_qca-keep-in-band-sleep-off-on-WCN3950.patch) — *(workaround, not upstreamable as is)* Without it the Bluetooth controller stops answering once its firmware is loaded. With it, suspend fails while Bluetooth is on (`qca_suspend()` waits for in-band sleep), which headless-phone does not use.
4. [`0004-ASoC-codecs-add-Foursemi-FS1815-speaker-amplifier.patch`](patches/0004-ASoC-codecs-add-Foursemi-FS1815-speaker-amplifier.patch) — Driver for the four FS1815 speaker amplifiers, from the GPL-2.0-only driver of [redmi_pad_se_xun_linux](https://github.com/xushengfeng/redmi_pad_se_xun_linux).
5. [`0005-ASoC-wcd937x-bound-the-DT-channel-mapping-to-the-cha.patch`](patches/0005-ASoC-wcd937x-bound-the-DT-channel-mapping-to-the-cha.patch) — *(backport)* Mainline fix: keeps the WCD9370 driver inside its channel mapping array.
6. [`0006-power-supply-bq25890-accept-the-BQ2589X-of-Xiaomi-ta.patch`](patches/0006-power-supply-bq25890-accept-the-BQ2589X-of-Xiaomi-ta.patch) — *(upstreamable)* The charger has the registers of the BQ25890 but reports part number 4. Only that number is added.
7. [`0007-arm64-dts-qcom-sm6225-xun-add-sound-battery-gauge-an.patch`](patches/0007-arm64-dts-qcom-sm6225-xun-add-sound-battery-gauge-an.patch) — *(upstreamable)* Device tree nodes for the amplifiers, the WCD9370 codec, AudioReach, the battery gauge and the charger.
8. [`0008-clk-qcom-sm6225-use-lucid-gpll11-and-vcodec0-hw-mode.patch`](patches/0008-clk-qcom-sm6225-use-lucid-gpll11-and-vcodec0-hw-mode.patch) — Use the Lucid GPLL11 configuration and hardware control for the video power domain.
9. [`0009-arm64-dts-qcom-xun-use-stock-video-memory-and-firmware.patch`](patches/0009-arm64-dts-qcom-xun-use-stock-video-memory-and-firmware.patch) — Reserve the stock 7 MiB video region, select the staged firmware and cap the clock at 300 MHz.
10. [`0010-media-iris-backport-sm6225-ar50-lite-gen2.patch`](patches/0010-media-iris-backport-sm6225-ar50-lite-gen2.patch) — Backport the SM6225 maintainer’s Iris driver for AR50 Lite with Gen2 firmware.
11. [`0011-media-iris-adapt-to-7.2.9-and-serialize-startup.patch`](patches/0011-media-iris-adapt-to-7.2.9-and-serialize-startup.patch) — Adapt Iris to 7.2.9 and serialize firmware startup across simultaneous opens.
12. [`0012-media-iris-restore-interconnect-and-clock-state-after-idle.patch`](patches/0012-media-iris-restore-interconnect-and-clock-state-after-idle.patch) — Restore the configuration bus vote and reset the clock request after the last session.
13. [`0013-media-iris-cover-encoder-slots-and-map-stop-replies.patch`](patches/0013-media-iris-cover-encoder-slots-and-map-stop-replies.patch) — Size AR50 Lite encoder motion-vector storage for the advertised slot count and match stop replies to the correct queue.
14. [`0014-media-iris-trace-open-and-runtime-pm-for-ram-test.patch`](patches/0014-media-iris-trace-open-and-runtime-pm-for-ram-test.patch) — Trace opens, suspend and resume during the temporary RAM test.
15. [`0015-media-iris-keep-queues-alive-through-firmware-close.patch`](patches/0015-media-iris-keep-queues-alive-through-firmware-close.patch) — Keep queues alive through firmware close, prevent pending jobs at teardown and report STOP and CLOSE failures.
16. [`0016-media-iris-trace-gen2-session-setup-for-ram-test.patch`](patches/0016-media-iris-trace-gen2-session-setup-for-ram-test.patch) — Trace Gen2 session commands and firmware replies during the temporary RAM test.
17. [`0017-media-iris-handle-encoder-setup-and-stop-failures.patch`](patches/0017-media-iris-handle-encoder-setup-and-stop-failures.patch) — Handle failures during encoder setup and wait for firmware close when a port fails to stop.
18. [`0018-media-iris-trace-gen2-encoder-port-commands-and-replies.patch`](patches/0018-media-iris-trace-gen2-encoder-port-commands-and-replies.patch) — Trace encoder START and STOP commands, ports and reply flags during the temporary RAM test.
19. [`0019-media-iris-disable-encoder-on-xun.patch`](patches/0019-media-iris-disable-encoder-on-xun.patch) — Register only the decoder on `xun`. Hardware encoding can freeze and reset the tablet.
20. [`0020-arm64-dts-qcom-sm6225-xun-xiaomi-abl-compat.patch`](patches/0020-arm64-dts-qcom-sm6225-xun-xiaomi-abl-compat.patch) — *(downstream Xiaomi ABL only)* Adds a `/memory` placeholder that the boot shim fills in, plus the IDs and nodes ABL looks for in a `vendor_boot` DTB.

## Boot Shim and RAM Size

ABL starts the kernel with the DTB and ramdisk from `vendor_boot`, not with ours. So the "kernel" in `boot.img` is a small [shim](shim/start.S) that carries our DTB, kernel and ramdisk, and starts them. From ABL it takes two things ([`handoff.c`](shim/handoff.c)):

- **The RAM map.** It differs between the 4, 6 and 8 GB models, so it is not hard-coded. It also ends the first bank at `0x7bb00000`; a DTB that claimed the memory above that froze the tablet within minutes under load.
- **The bootconfig**, which has the active slot (`androidboot.slot_suffix`).

If ABL gives no usable map, Linux starts with the 2 GB that every model has.

Everything Linux needs is in `boot`, and that is how it was tested: started from RAM, with the stock `init_boot`, `vendor_boot` and `dtbo` left in place. It writes nothing, so it is the way to try a build:

```bash
fastboot boot out/xun/boot/boot.img
```

The full image set that `tools/flash.py` writes (including our own `init_boot`, `vendor_boot` and `dtbo`) is untested on this tablet.

## Xiaomi SM6225 ABL Boot Requirements

Stock Xiaomi SM6225 (Khaje) Header v4 ABL boots:

- **Android Boot Header v4 with split `init_boot`**: uncompressed arm64 `Image` in `boot_<slot>` (128 MiB), LZ4 generic ramdisk in `init_boot_<slot>` (8 MiB), 4096-byte page `vendor_boot_<slot>` (96 MiB, single `platform` ramdisk fragment, base DTB + bootconfig), and no-op `dtbo_<slot>` (24 MiB, [`dtbo-noop.dts`](dtbo-noop.dts) matching `board-id <0x20022 0>` and `pmic-id <0x2d 0 0 0>`).
- **Disabled AVB (`vbmeta_<slot>`, `flags=3`)**: generated via `tools/avb_footer.py make-vbmeta-disabled` (or automatically by the WebUSB installer).
- **`options msm separate_gpu_kms=1`** keeps Adreno 610 exposed as a render GPU node.

## Screen

The screen is off by default, as on every other device. The kernel keeps the bootloader's framebuffer (`simple-framebuffer`, 1200×1920 at `0x5c000000`) with a text console on it, so boot messages stay visible until Debian starts. Then `display-off@.service` turns off the KTZ8866 backlight (`i2c1@0x11`, enable GPIO 102).

To use the screen, turn it on from the running tablet:

```bash
sudo display-ctl on --brightness 40   # until the next boot
sudo display-ctl off
sudo display-ctl default on           # on at every boot; "off" or "reset" goes back
```

## Hardware Status

sto0ka tested the 8 GB model with `fastboot boot` and a fresh Debian rootfs in a directory on `userdata`. The initial tests used `7a414fb` and the screen tests used `8417731`. [The audio and power tests](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994143038) used the code in `fd256fa` and `209fbe2` after a warm reboot. That boot lacked Wi-Fi settings and had one failed unit, `systemd-networkd-wait-online`.

| Subsystem | Status | Evidence |
|---|---|---|
| Boot | Works from RAM | The initial Debian boot reached `running` in about 30 s with 0 failed units. `SHELL_MODE=1` provided a USB shell. |
| RAM | Works | `MemTotal` 7748684 kB |
| eMMC and firmware staging | Works | All partitions found; `mount-vendor` mounts them read-only |
| Wi-Fi | Works | DHCP, DNS, internet |
| Bluetooth | Works | `bt-ctl scan` finds 20+ devices (patch `0003`) |
| GPU | Works | `gpu-ctl info` live checks pass |
| Modem, ADSP and CDSP processors | All reported `running` | On one boot the [audio services](#audio) were missing even though the ADSP was running. |
| Docker | Works | `docker run hello-world` |
| Screen | Works | Off by default; `display-ctl on`, `off`, `brightness` and `default on` across a reboot. Read from the backlight chip's registers, not checked by eye |
| Video codec | H.264 decoding passed on five RAM boots | [Iris encoding freezes the tablet](IRIS-TEST.md). The driver disables the encoder on `xun`. |
| Battery level and charger | PC charging observed | `power-metrics` reported 60%, 3.98 V and +150 to +200 mA at the battery. [On a later Debian boot](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994787724), `os-upgrade status --json` reported 60%, 3.979 V, `Charging` and `battery.ok=true`. A percentage change during one Debian session and wall charging remain unverified. |
| Speakers and microphone | Playback and recording passed | [sto0ka heard speech at both ends of a five-second recording](#audio). Sound card detection at boot has been intermittent. |
| Vibration motor | Absent on the tested 8 GB tablet | [sto0ka found no vibrator in either stock xun overlay or the Android vendor configuration](https://github.com/dbech/headless-phone/pull/31#issuecomment-7991440857). A 1.5 s pulse on PM6125 GPIO 8 produced no vibration. [Notebookcheck](https://www.notebookcheck.net/Xiaomi-Redmi-Pad-SE-Tablet-review-Downgrade-instead-of-improvement.792534.0.html) also reports no motor on the 11-inch model. |
| microSD, buttons, Hall switch | Not tested | |
| Flashing the full image set, install on `userdata`, start from power-off, OTA, WebUSB | Not tested | |
| 4 and 6 GB models | Not tested | |

## Audio

On the 8 GB tablet running Debian, [sto0ka heard speech at both ends of a five-second recording](https://github.com/dbech/headless-phone/pull/31#issuecomment-7999185845) made with `audio-ctl record`. The mixer and SoundWire TX power settings returned to their previous values. The recording was deleted.

The `SM6225-Xun` card appeared automatically on the three preceding boots. On the boot used for this test, the ADSP reported `running`, but QRTR listed no services for node 5 and `qcom,apr` registered no GPR devices. The card appeared after sto0ka restarted the ADSP through `remoteproc`. The cause is unknown.

[Earlier tests](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994143038) confirmed an 880 Hz tone near both ends of a five-second recording and restoration of the mixer and TX power settings even on SIGTERM. With the changes through `d533a30`, [`audio-ctl tone` and a one-second recording](https://github.com/dbech/headless-phone/pull/31#issuecomment-7994787724) both exited successfully.

## Video Codec

**Iris is decoder-only on this test branch.** Do not try to encode with older modules. The tablet froze and reset during H.264 encoding in [sto0ka’s final test](https://github.com/dbech/headless-phone/pull/31#issuecomment-8000107876). Patch `0019` prevents registration of the encoder node on `xun`. The guarded build has not been tested on hardware.

On the 8 GB tablet, [sto0ka first confirmed Gen2 firmware startup](https://github.com/dbech/headless-phone/pull/31#issuecomment-7995806857) with the GPLL11 fix. On [the next RAM boot at `9058807`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7996604623), `mfc-decode` returned all 30 frames of a 640×384 H.264 clip. All 11,059,200 NV12 bytes matched the software reference.

Six idle samples showed `suspended` before the tablet restarted. The saved log ends before the encoder launch marker. There was no persistent panic record. The first restart cannot be attributed to a particular operation. The raw encoder creates its output file only after both queues start, so the missing file cannot establish whether the command ran.

On [a separate RAM boot at `905459c`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7997493758), sto0ka repeated the exact decode, observed 16 seconds of idle, opened the encoder in 48 ms and closed it. The codec returned to `suspended`. That test stopped before buffer requests or streaming. The earlier gap between the last saved sample and USB loss was roughly eight seconds by host timing. The two-second interval was the log save period.

[At `372d049`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7998202756), sto0ka repeated the byte-exact decode and 16 seconds of idle. Both encoder queues returned four slots. Firmware acknowledged OPEN and CLOSE with `flags=0x1` and the codec suspended again. The driver rejected two optional controls, GOP closure and H.264 8×8 transform. This probe stopped before DMA-BUF allocation, queueing or streaming.

[At `79307d4`](https://github.com/dbech/headless-phone/pull/31#issuecomment-7998837341), sto0ka repeated the pixel match and idle check, allocated eight DMA-BUFs and queued four empty CAPTURE buffers. The firmware acknowledged OPEN, CAPTURE START and STOP (port 1) and CLOSE, all with `flags=0x1`. The codec suspended without a restart. OUTPUT stayed off, so Iris deferred the four buffers and no frame was encoded.

The [Venus test](https://github.com/dbech/headless-phone/pull/31#issuecomment-7992375385) timed out at `SYS_INIT` even after fixing the 5 MiB reservation and 6 MiB driver limit. Venus speaks Gen1 on this platform. [Both stock images use Gen2](https://github.com/dbech/headless-phone/pull/31#issuecomment-7992634674).

This test branch uses Iris with the stock 7 MiB video region at `0x55b17000`, a 35 MiB ADSP region and reserved gaps on either side of video. The 384 MHz operating point is disabled. The only firmware source is the read-only stock partition via `mount-vendor`. Automatic module loading stays disabled during testing.

On the [final RAM boot](IRIS-TEST.md), the same H.264 clip matched the reference for a fifth time. Both encoder ports started and stopped with empty queues. A real encode froze after the first raw frame was queued. No further testing is planned on this tablet.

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
# 1. Build sm6225-mainline Linux 7.2.9 kernel + DTB + no-op DTBO
kernel/build.sh xun

# 2. Package Header v4 boot/init_boot/vendor_boot/dtbo
#    (Pass SHELL_MODE=1 for initial non-destructive Stage 1 bring-up!)
initramfs/build.sh xun

# 3. Build Debian 13 (trixie) arm64 + Docker rootfs
rootfs/build.sh xun
```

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
  --vbmeta out/xun/boot/vbmeta-disabled.img \
  --userdata out/xun/rootfs/userdata-xun.simg \
  --reboot
```

### Routine Kernel / OS Upgrades

Once Debian is installed and verified, upgrade with `sudo os-upgrade apply --boot-bundle headless-phone-boot-xun.tar.zst --kernel-only` (or `--release latest` once promoted to releases). For manual boot-only flashes via `tools/flash.py`, always extract the matching `out/xun/boot/modules-<kver>.tar.zst` onto the tablet (`sudo tar --keep-directory-symlink --zstd -xf modules-<kver>.tar.zst -C /`) before rebooting so `ath10k_snoc` and other modules stay in sync.
