# Sony Xperia 1 IV (`pdx223` / `XQ-CT72` / Qualcomm SM8450)

Mainline Linux (`v7.3.8`) + bare-metal Debian 13 (`trixie`) arm64 + Docker profile for the Sony Xperia 1 IV (`nagara` platform, Snapdragon 8 Gen 1, 12 GiB RAM, 256 GiB UFS 3.1).

## Patch Organization (Upstreamable vs Downstream)

Patches under [`patches/`](patches/) are ordered so upstreamable Linux contributions stay cleanly separated from Sony bootloader compatibility (before submitting `0001`–`0015` upstream to `linux-arm-msm` / `netdev` / `alsa-devel` / `linux-pm`, replace placeholder authors with your real `Signed-off-by:`, run `make dtbs_check`, and split `0002` into USB-C vs VADC/thermal patches):

1. [`0001-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-ufs.patch`](patches/0001-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-ufs.patch) — *(upstreamable)* Enable UFS 3.1 host controller and QMP UFS PHY (`pm8350_l7`/`l9`/`l5`/`l6`, TLMM GPIO 210).
2. [`0002-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-pmic-glink.patch`](patches/0002-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-pmic-glink.patch) — *(upstreamable)* Enable PMIC GLINK USB-C dual-role (`role-switch-default-mode = "peripheral"`, `usb-psy-name = "qcom-battmgr-usb"`, orientation TLMM GPIO 91), `pmk8350_vadc` die-temp channels, and PM8350/PM8350B/PMR735A temp alarms.
3. [`0003-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-wcn6855.patch`](patches/0003-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-wcn6855.patch) — *(upstreamable)* Enable WCN6855 power sequencing PMU (GPIOs 80/81/82/204 + RPMh rails + `pmr735a_l7` 2.8 V RF switch), PCIe0 Wi-Fi 6E (`pci17cb,1103`), and UART20 Bluetooth (`qcom,wcn6855-bt`).
4. [`0004-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-gpu.patch`](patches/0004-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-gpu.patch) — *(upstreamable)* Enable Adreno 730 GPU (`&gpu`) and `gpu_zap_shader` (`qcom/sm8450/Sony/nagara/a730_zap.mbn`).
5. [`0005-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-leds.patch`](patches/0005-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-leds.patch) — *(upstreamable)* Enable PM8350C rear camera flash/torch (`white:flash`, 500 mA torch / 1000 mA flash) and top-bezel RGB notification LED (`rgb:status`).
6. [`0006-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-nfc.patch`](patches/0006-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-nfc.patch) — *(upstreamable)* Enable NXP SN1X0 NCI NFC controller (`nfc0` at `i2c-4/4-0028`, `PF_NFC`, GPIOs 34/45/46).
7. [`0007-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-audio.patch`](patches/0007-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-audio.patch) — *(upstreamable)* Enable `&vamacro` (`fsgen`), SoundWire `&swr1`/`&swr2` + WCD9385 codec (3.5 mm jack & mics), CS35L41 stereo speaker amp supplies (`5-0040`/`5-0041`), and `qcom,sm8450-sndcard` (`Sony-Xperia-1-IV`).
8. [`0008-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-mpss.patch`](patches/0008-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-mpss.patch) — *(upstreamable)* Enable MPSS cellular modem remoteproc (`remoteproc3`, `modem.mbn`, opt-in via `auto_boot = false` once `rmtfs`/`tqftpserv` are running).
9. [`0009-ASoC-codecs-wcd-common-guard-NULL-regmap-in-wcd_interrupt_callback.patch`](patches/0009-ASoC-codecs-wcd-common-guard-NULL-regmap-in-wcd_interrupt_callback.patch) — *(upstreamable)* Guard NULL `regmap` and `slave_irq` in `wcd_interrupt_callback()` so WCD9385 RX SoundWire slave alerts do not crash the `soundwire_qcom` IRQ thread and deadlock ALSA during playback.
10. [`0010-power-supply-qcom_battmgr-support-usb-sdp-input-current-limit.patch`](patches/0010-power-supply-qcom_battmgr-support-usb-sdp-input-current-limit.patch) — *(upstreamable)* Support `POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT` writes (`BATTMGR_USB_PROPERTY_SET` / `USB_INPUT_CURR_LIMIT`) on `qcom-battmgr-usb`, gating writes to `SDP` host ports (with early-boot caching, bounded `UNKNOWN`/offline retries, opcode/echoed-property reply matching — note same-opcode/same-property late replies after a timeout remain indistinguishable at the GLINK protocol layer — and synchronized devres shutdown).
11. [`0011-net-ipa-add-IPA_MEM_MODEM_STATS_DROP-memory-region.patch`](patches/0011-net-ipa-add-IPA_MEM_MODEM_STATS_DROP-memory-region.patch) — *(upstream patch by Esteban Urrutia & Nazar Kompanets)* Declare `IPA_MEM_MODEM_STATS_DROP` for IPA v5.0+.
12. [`0012-dt-bindings-net-qcom-ipa-add-SM8450-compatible.patch`](patches/0012-dt-bindings-net-qcom-ipa-add-SM8450-compatible.patch) — *(upstream patch by Esteban Urrutia & Nazar Kompanets)* Document `qcom,sm8450-ipa` compatible string in `Documentation/devicetree/bindings/net/qcom,ipa.yaml`.
13. [`0013-net-ipa-add-IPA-v5.1-configuration-data.patch`](patches/0013-net-ipa-add-IPA-v5.1-configuration-data.patch) — *(upstream patch by Esteban Urrutia & Nazar Kompanets)* Add Qualcomm SM8450 IPA v5.1 / GSI 3.0 driver data (`ipa_data-v5.1.c`, `qcom,sm8450-ipa`).
14. [`0014-arm64-dts-qcom-sm8450-add-IPA-node.patch`](patches/0014-arm64-dts-qcom-sm8450-add-IPA-node.patch) — *(upstreamable)* Add `ipa@3f40000` (`qcom,sm8450-ipa`, `qcom,gsi-loader = "self"`, `memory-region = <&ipa_fw_mem>`, `ipa_modem_tables` SRAM) in `sm8450.dtsi`.
15. [`0015-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-ipa.patch`](patches/0015-arm64-dts-qcom-sm8450-sony-xperia-nagara-enable-ipa.patch) — *(upstreamable)* Enable `&ipa` pointing to `qcom/sm8450/Sony/nagara/ipa_fws.mbn` so AP IPA completes the QMI/SMP2P handshake required by MPSS (`remoteproc3`) for QMI LOC GNSS and modem services.
16. [`0016-arm64-dts-qcom-sm8450-pdx223-sony-abl-gunyah-compat.patch`](patches/0016-arm64-dts-qcom-sm8450-pdx223-sony-abl-gunyah-compat.patch) — *(downstream Sony ABL only)* Adds `qcom,msm-id`, `qcom,board-id`, `/memory`, `/chosen`, `/ddr-regions`, `/soc`, and `/__symbols__` labels (`firmware`, `arch_timer`) required by Sony ABL + Gunyah's `HypOverlay DT` multi-overlay pass (pre-declaring `/firmware/qcom_scm` as `status = "disabled"` so mainline only probes `/firmware/scm`).

*(Note on battery charge limits: Sony's SM8450 ADSP firmware does not implement Qualcomm's SM8550 `BATTMGR_CHG_CTRL_LIMIT_EN` `0x48` opcode—it uses OEM `somc_battmngr` properties instead—so `qcom_battmgr` intentionally uses upstream's `QCOM_BATTMGR_SM8350` profile.)*

## Sony SM8450 ABL Boot Requirements

Stock Sony ABL (`8450-0001_X_Boot_SM8450_LA2.0`) disables `fastboot boot` and enforces:

- **Android Boot Header v4**: uncompressed arm64 `Image` + LZ4 ramdisk in `boot_<slot>` (96 MiB), 4096-byte page `vendor_boot_<slot>` (96 MiB, single `platform` ramdisk fragment, base DTB + bootconfig), and 2-entry `dtbo_<slot>` (24 MiB, [`dtbo-noop.dts`](dtbo-noop.dts) + [`dtbo-noop-228.dts`](dtbo-noop-228.dts)).
- **AVB v1.0 SHA-256 hash footers** on `boot`, `vendor_boot`, and `dtbo` (generated automatically by [`tools/avb_footer.py`](../../tools/avb_footer.py) via `AVB_HASH_FOOTER=1`), plus AVB verification disabled (`Flags: 3`) on `vbmeta_<slot>`.
- **Gunyah `HypOverlay DT` symbols**: base DTB must be compiled with `DTC_FLAGS="-@ -a 8"` and export `/__symbols__/firmware`, `/__symbols__/arch_timer`, and `/__symbols__/tlmm`, otherwise ABL's `libufdt` multi-overlay merge fails with `"Your device is corrupt"`.
- **OLED off from early boot**: omitting Sony's downstream `splash_region` / panel DTBO nodes and keeping `&dispcc` disabled keeps the OLED panel off; `options msm separate_gpu_kms=1` exposes Adreno 730 as a headless render-only DRM node.

## Zero-Blob Runtime Firmware Staging

No proprietary Qualcomm or Sony firmware blobs are redistributed in this repository. At boot, [`mount-vendor`](../../rootfs/overlay/usr/local/sbin/mount-vendor) (`QCOM_FIRMWARE_SUBDIR="qcom/sm8450/Sony/nagara"`) reads strictly from the device's own read-only partitions:

- `super` (`vendor_a`/`vendor_b`, block-level read-only `dm-linear` ext4 at `/vendor`): links `a730_zap.mbn`, `a730_sqe.fw`, `gmu_gen70000.bin`, Cirrus `*cs35l41*` amp firmware (`updates/cirrus/`), and reads the OEM `bdwlan.eXX` board ID (`0x8d`) to select the matching Bluetooth NVM file.
- Active-slot `modem_<slot>` (read-only VFAT, `nosuid,nodev,noexec`): squashes split PIL ELF `.mdt` + `.bNN` segments into `/lib/firmware/updates/qcom/sm8450/Sony/nagara/{adsp,cdsp,slpi,modem,ipa_fws}.mbn`, copies `*.jsn` manifests, and mirrors `*.jsn` + read-only `modem_pr`/`nvconfig`/`waipio`/`Data.msc` symlinks into `/lib/firmware/qcom/sm8450/Sony/nagara/` for `protection-domain-mapper` and `tqftpserv`.
- Active-slot `bluetooth_<slot>` (read-only VFAT, `nosuid,nodev,noexec`): links `hpbtfw21.tlv` and board-matched `hpnv21.b8d` into `/lib/firmware/updates/qca/wcnhpbtfw21.tlv` and `/lib/firmware/updates/qca/wcnhpnv21.b8d`, then assigns a deterministic per-device BD_ADDR over the kernel Bluetooth MGMT socket (`HCI_CHANNEL_CONTROL`).

Debian's redistributable `non-free-firmware` (`firmware-atheros`, `firmware-qcom-soc`, `firmware-mediatek`, `firmware-realtek`, `wireless-regdb`) supplies:
- Mainline `ath11k` `WLAN.HSP.1.1` Wi-Fi firmware (`amss.bin`, `m3.bin`, `regdb.bin`) and `board-2.bin`; `mount-vendor` extracts the reference Qualcomm WCN6855 hw2.1 BDF (`qmi-board-id=255`) from `board-2.bin` to `/lib/firmware/updates/ath11k/WCN6855/hw2.1/board.bin` as a clean fallback for OEM `board_id=0x8d` (avoiding Android's `WLAN.HSP.2.0` BDFs, which crash `WLAN.HSP.1.1`). Onboard `ath11k_pci` is pinned to interface name `wlan0` via `10-qcom-wifi-wlan0.link` so flash-time `cloud-init` / WebUSB Wi-Fi provisioning works out of the box without affecting external USB Wi-Fi adapters.
- AudioReach topology fallback (`QCOM_AUDIOREACH_TPLG`): symlinks `qcom/sm8550/SM8550-HDK-tplg.bin` to `/lib/firmware/updates/qcom/sm8450/Sony-Xperia-1-IV-tplg.bin` when an SM8450-specific topology is absent, enabling ALSA `Sony-Xperia-1-IV` playback & capture on boot.
- External USB-C OTG Wi-Fi adapter firmware (`mt76x2u`, `mt7921u`, `mt7601u`, `mt7663u`, `mt76x0u`, `ath9k_htc`, `rt2800usb`, `rtw88_*`) for full monitor mode / packet injection (onboard WCN6855 does not expose raw monitor/injection in firmware).

## Build and Flash

```bash
# 1. Build mainline Linux v7.3.8 kernel + DTBs + no-op DTBO
kernel/build.sh pdx223

# 2. Package Header v4 boot/vendor_boot/dtbo with AVB v1.0 hash footers
initramfs/build.sh pdx223

# 3. Build Debian 13 (trixie) arm64 + Docker rootfs
rootfs/build.sh pdx223
```

### First-Time Install (Disables AVB on Slot `a` + Writes `userdata`)

> **WARNING — Shared `userdata` partition:** Flashing `--userdata` wipes the phone's shared `userdata` partition (used by Android across both A/B slots). Keeping stock Android boot partitions untouched on slot `b` preserves a fastboot-switchable fallback kernel/OS, but returning to stock Android after writing Debian to `userdata` requires wiping/restoring `userdata`.

On a fresh slot with stock AVB enabled, generate an unsigned verification-disabled `vbmeta.img` (`flags=3`) and pass `--vbmeta vbmeta.img` so Sony ABL accepts the custom boot set (or flash directly from Chromium using the WebUSB installer under [`web/`](../../web/)):

```bash
# Generate unsigned AVB0 verification-disabled vbmeta.img (4096 bytes, flags=3)
python3 tools/avb_footer.py make-vbmeta-disabled --output out/pdx223/boot/vbmeta.img

# Flash boot set + disabled vbmeta to slot a and Debian rootfs to userdata
python3 tools/flash.py \
  --boot-dir out/pdx223/boot \
  --slot a \
  --vbmeta out/pdx223/boot/vbmeta.img \
  --userdata out/pdx223/rootfs/userdata-pdx223.simg \
  --reboot
```

### Routine Kernel / OS Upgrades (Recommended)

Once Debian is installed and running, perform routine OS and kernel upgrades natively with `sudo apt update && sudo apt full-upgrade` (or offline by installing the built `headless-phone-kernel-pdx223-*.deb` + `headless-phone-kernel-pdx223_*.deb` packages). The kernel metapackage atomically installs `/usr/lib/modules/<kver>` alongside the AVB-verified `boot`, `vendor_boot`, and `dtbo` images via `boot-ctl` (inspect or revert with `sudo boot-ctl status` / `sudo boot-ctl rollback --reboot`), keeping Wi-Fi (`ath11k_pci`) and other kernel modules in sync across kernel builds. *(Existing `<= v0.6.0` installs can transition once with `headless-migrate-apt`.)*

### Manual Boot-Only Flash (Pre-Staged Exact-Build Modules Required)

Manual boot-only flashing via `tools/flash.py` (without `--userdata`) updates **only** the boot partitions and does **not** touch `/lib/modules` on `userdata`. Even when two patched builds share the same `uname -r`, kernel module symbol versions can differ; always extract the matching `out/pdx223/boot/modules-<kver>.tar.zst` produced by that **exact** boot build onto the phone (`sudo tar --keep-directory-symlink --zstd -xf modules-<kver>.tar.zst -C /`) **before** rebooting into the new boot set — otherwise `mount-vendor` cannot load `ath11k_pci` and a Wi-Fi-only Xperia will lose network access.

Once the exact build's matching modules are installed on `userdata` and `vbmeta_a` already has verification disabled:

```bash
python3 tools/flash.py \
  --boot-dir out/pdx223/boot \
  --slot a \
  --reboot
```

### Optional MPSS Cellular Modem & Onboard GNSS (`gnss-ctl` / `rmtfs`)

The MPSS subsystem (`remoteproc3`) is opt-in: `auto_boot = false` in DTS and Debian's `rmtfs.service` (whose `-s` flag auto-starts the modem) is disabled by default (`DISABLE_SERVICES="rmtfs.service"`). Stock Sony `modem.mbn` requires SM8450 IPA v5.1 (`ipa_fws.mbn` + `qcom,sm8450-ipa`), `pd-mapper`, `tqftpserv`, read-only `rmtfs` (`-r -P -s`), and the unprivileged zero-blob `sony-qmi-compat.service` (`DynamicUser=yes`, `PrivateDevices=yes`, never touches the factory `TA` partition; answers MPSS startup QMI services `227`/`228`/`230` so MPSS finishes initialization cleanly instead of tripping its 40 s watchdog).

Use the unified `gnss-ctl` CLI to bring up MPSS + `QMI_LOC` (QRTR service `16`) on demand for standalone multi-constellation NMEA/GPS:

```bash
gnss-ctl status
sudo gnss-ctl setup
sudo gnss-ctl nmea --duration 10
sudo gnss-ctl fix --timeout 30
```

Or enable MPSS permanently across reboots (its drop-in automatically orders and pulls in `sony-qmi-compat.service` and `tqftpserv.service`):

```bash
sudo systemctl enable --now tqftpserv.service rmtfs.service
```

## Troubleshooting: Flat Battery, A/B Retry Exhaustion & Recovery Console

Two separate issues can make a Sony Xperia 1 IV (`pdx223`) look "corrupted" after draining its battery completely flat:

1. **A/B retry-count exhaustion on an unconfirmed slot falling back to stock Android:** Current `pdx223` builds (`v0.7.0+`) qualify active-slot `BOOTCTRL_BACKEND="gpt-ab"` (`BOOTCTRL_ALLOW_SLOT_SWITCH="0"`, pinning fastboot ABL `8450-0001_X_Boot_SM8450_LA2.0_U_205` in `BOOTCTRL_ALLOW_BOOTLOADERS` and verifying the full Qualcomm XBL->GPT->ABL boot chain in Linux — UFS `bBootLunEn`, Boot LUN `unit_descriptor/boot_lun_id`, Boot LUN Primary+Backup GPT `xbl_<slot>` MBN v7 + runtime SMEM + all-zero tail + chained-ELF SHA-256 `809508ba6f31ce718ea29b41e16465eb441ef16201ab100b7ec9552c7df5c1b9` in `BOOTCTRL_ALLOW_XBL_SHA256`, LUN 0 Primary+Backup GPT active ABL Type GUID `bd6928a1-4ce0-a038-4f3a-1495e3eddffb` vs inactive `abl_<other>`, and the active slot's signed `abl_<slot>` ELF SHA-256 `ac5c53a10f8e9acc5961ea405cfb7681e3446f90f2bb027aed47f8ec5f2f9808` + all-zero tail in `BOOTCTRL_ALLOW_ABL_SHA256`), so `mark-boot-ok.service` automatically sets `slot-successful:<slot>=yes` once SSH and a global uplink come up (stopping ABL from decrementing `slot-retry-count:<slot>`). On **older installs** (`<= v0.6.0` with `BOOTCTRL_BACKEND="none"`) or **unlisted bootloader versions**, the Debian slot stays `slot-successful:<slot>=no`, so Sony's SM8450 ABL decrements `slot-retry-count:<slot>` on every reboot or flat-battery restart until retries hit `0`, marks that slot `slot-unbootable=yes`, and switches to the opposite stock Android slot — which then fails to boot or displays a corruption/factory-reset prompt because the shared `userdata` partition contains Debian's ext4 rootfs.
2. **Unclean ext4 shutdown after 0% PMIC UVLO cutoff:** Older boot images without initramfs `e2fsck` mounted `userdata` directly without preening; current boot images verify ext4 magic + the full 16-byte `headless-root` volume label read-only before running `/sbin/e2fsck -p` (with `broken_system_clock = true` to tolerate a flat-battery RTC reset to 1970) and mounting read-write, while `brownout-guard` now queues a graceful `systemctl poweroff --no-block` on sustained critical low-battery drain (`<= 5%` SOC for 60 s or `<= 3.25 V` for 30 s) before UVLO hits.

### Part 1 — Non-Destructive A/B Slot Recovery (Preserves `userdata`)

1. **Pre-charge briefly if completely dead:** Plug the phone into a reliable USB-C charger until it has enough charge to hold fastboot mode (a completely depleted battery may show a red LED and brown out during boot if started immediately).
2. **Enter Fastboot Mode:** Unplug, hold **Volume Up**, and plug the USB-C cable into your host PC until the top-bezel LED turns solid **blue**.
3. **Inspect A/B slot state and identify your Debian slot:**
   ```bash
   fastboot getvar all 2>&1 | grep -E 'current-slot|slot-retry-count|slot-successful|slot-unbootable|product|version-bootloader'
   ```
   Confirm which slot (`a` or `b`) holds your Debian install (default installs use `a`, where you will typically see `current-slot: b`, `slot-retry-count:a: 0`, `slot-unbootable:a: yes`, and `slot-successful:a: no`).
4. **Re-activate your Debian slot (non-destructive):** Replace `<slot>` with your verified Debian slot (`a` or `b`). Setting the slot active resets its retry counter and clears `slot-unbootable` without modifying `userdata`:
   ```bash
   fastboot --set-active=<slot>
   fastboot reboot
   ```

### Part 2 — Filesystem Inspection & Repair Over USB CDC ACM (`ttyACM0`)

Perform this **only** if Debian still fails to boot after restoring the right A/B slot and drops to Stage 1 initramfs recovery:

1. Leave the phone plugged into your PC over USB-C. Stage 1 binds the `0525:a4a7` CDC ACM gadget (`headless-initramfs-serial`) and spawns `headless-initramfs# ` on `/dev/ttyGS0` (`/dev/ttyACM0` on Linux, `/dev/cu.usbmodem*` on macOS, COM port on Windows; `115200 8N1`).
2. Connect with `screen /dev/ttyACM0 115200` (or `picocom -b 115200 /dev/ttyACM0`) and read the Stage 1 boot log first:
   ```sh
   cat /run/headless-init.log
   ```
3. **Confirm the target block device and volume label before any write** (never run `e2fsck` blindly on an unverified partition):
   ```sh
   grep -H '^PARTNAME=userdata$' /sys/class/block/*/uevent
   # Verify the exact device path logged in /run/headless-init.log (e.g. /dev/sdaXX)
   # and inspect filesystem damage READ-ONLY first:
   /sbin/e2fsck -fn /dev/sdaXX
   ```
4. **Approve repair only after reviewing `-fn` output** (note that `e2fsck -fy` can discard or truncate damaged metadata and move orphaned files to `lost+found`):
   ```sh
   /sbin/e2fsck -fy /dev/sdaXX
   sync
   reboot -f
   ```
5. On a healthy boot, `/run/headless-init.log` is preserved into Debian's `/run/` so you can review boot-time `e2fsck` output over SSH (`cat /run/headless-init.log`).
