# Google Pixel 10 Pro Fold (`rango` / Tensor G5 `lga` / Linux 6.18.66 LTS)

GrapheneOS `17-qpr2-muzel` (**Linux 6.18.66 LTS**) + bare-metal Debian 13 (`trixie`) arm64 + Docker profile for the Google Pixel 10 Pro Fold (`rango`, Tensor G5 Laguna `lga`, 16 GiB Micron LPDDR5, 512 GiB Micron UFS 4.0 ZUFS — 31.3 GiB conventional non-zoned `userdata` ext4 + 427.5 GiB `host-managed` ZUFS `/dev/sde`).

## Kernel Patches (`grapheneos-6.18`, `0001`–`0006`)

The `grapheneos-6.18` Kleaf backend (`GrapheneOS/kernel_pixel` `17-qpr2-muzel` pinned in [`kernel/VERSIONS.env`](../../kernel/VERSIONS.env)) applies six minimal `GPL-2.0-only` patches under [`kernel/patches/grapheneos-6.18/`](../../kernel/patches/grapheneos-6.18/) via `kernel/apply_patches.py`:

1. [`0001-allow-standard-linux-inet-sockets.patch`](../../kernel/patches/grapheneos-6.18/0001-allow-standard-linux-inet-sockets.patch) — Disables GrapheneOS's hardcoded Android `AID_INET` (GID 3003) gate in `af_inet.c` / `af_inet6.c` so non-root Linux daemons (`avahi-daemon`, `_apt`) and Docker containers can open standard IPv4/IPv6 sockets.
2. [`0002-bcmdhd-fix-non-dhd-netdev-type-confusion.patch`](../../kernel/patches/grapheneos-6.18/0002-bcmdhd-fix-non-dhd-netdev-type-confusion.patch) — Rejects non-DHD hidden cfg80211 netdevs (`aware_nmi0`, `p2p0`) in `dhd_ioctl_entry_local()` and `wl_cfg80211_dump_station()` so `systemd-networkd` / `iw` never triggers a `bcmdhd` type-confusion Oops.
3. [`0003-lga-enable-devtmpfs-for-debian.patch`](../../kernel/patches/grapheneos-6.18/0003-lga-enable-devtmpfs-for-debian.patch) — Enables `CONFIG_DEVTMPFS` and `CONFIG_DEVTMPFS_MOUNT` directly in `private/devices/google/lga/lga_defconfig` so Kleaf post-defconfig verification succeeds for Debian `systemd`/`udev`.
4. [`0004-ipc-export-ipc-ns-for-rust-binder.patch`](../../kernel/patches/grapheneos-6.18/0004-ipc-export-ipc-ns-for-rust-binder.patch) — Exports `init_ipc_ns` and `put_ipc_ns` (`EXPORT_SYMBOL_GPL`) so modular `rust_binder.ko` links cleanly with `CONFIG_IPC_NS=y` (required by Docker).
5. [`0005-ufs-google-null-check-power-domains.patch`](../../kernel/patches/grapheneos-6.18/0005-ufs-google-null-check-power-domains.patch) — Guards optional NULL `host->cpu_top_cl` in `ufs_google_detach_power_domains()` against NULL pointer dereferences on `-EPROBE_DEFER` teardown.
6. [`0006-kbuild-sync-randstruct-hash-with-localversion.patch`](../../kernel/patches/grapheneos-6.18/0006-kbuild-sync-randstruct-hash-with-localversion.patch) — Keeps `include/generated/randstruct_hash.h` synchronized with `localversion` across Kleaf `--config=local` rebuilds so `Image` and out-of-tree `.ko` modules share identical `CONFIG_RANDSTRUCT_FULL=y` vermagics.

Device-specific Kconfig overrides in [`kernel.fragment`](kernel.fragment) keep `# CONFIG_SLAB_CANARY is not set` (preserving Tensor G5 hardware MTE `bootloader.pixel.MTE_FORCE_ON`) and `# CONFIG_DEBUG_INFO_BTF is not set` (trimming ~7.2 MiB `.BTF` so uncompressed `Image` stays ~34 MiB, well under `deepspace` ABL's 40 MiB limit).

## Dec 2026 QPR2 Firmware Requirement (`deepspace-17.4-16433848`)

Matching **Dec 2026 QPR2 (`17-qpr2-muzel`)** stock factory firmware (`rango-install-2026120600` / bootloader `deepspace-17.4-16433848`) is **required** across both A/B slots and `super`:

- **PowerVR DXT-48-1536 GPU (`pvrsrvkm`, RGX ABI 41):** `/vendor/firmware/rgx.fw.signed.*` is strictly ABI-matched to the `17-qpr2-muzel` kernel driver. Booting over older Oct 2026 QPR1 (`CP3A.261005.005` / `deepspace-17.4-16119390`) `super/vendor` firmware produces a clean, non-fatal `PVRSRV_ERROR_FW_IMAGE_MISMATCH`.
- **AoC DSP (`aoc_core`, `aoc_alsa_dev`, `com.google.usf`):** Stock `/vendor` AoC firmware signatures must also match `17-qpr2-muzel` Dec 2026 QPR2; older Oct 2026 QPR1 `/vendor` blobs fail AoC signature verification until `super` is updated.

To update `bootloader` (safely across both A/B slots), `radio`, and `super` from an unpacked, signature-verified GrapheneOS `rango-install-2026120600` directory **without touching Debian `userdata` or `headless-phone` boot partitions**, use [`tools/update-firmware.py`](../../tools/update-firmware.py):

```bash
# Always preview the plan first with --dry-run
python3 tools/update-firmware.py \
  --firmware-dir path/to/rango-install-2026120600 \
  --device rango \
  --slot b \
  --dry-run

# Apply dual-slot bootloader (deepspace-17.4-16433848), radio, and super update
python3 tools/update-firmware.py \
  --firmware-dir path/to/rango-install-2026120600 \
  --device rango \
  --slot b
```

## 5-Partition Android Header v4 Layout & ABL Requirements

Verified against live `fastboot getvar all` and unpacked GrapheneOS `rango-install-2026120600` headers (see [`device.env`](device.env)):

- **`boot_<slot>` (64 MiB):** Header v4, kernel only (`Image.lz4`; uncompressed `Image` must stay under `deepspace` ABL's 40 MiB / `0x02800000` limit).
- **`init_boot_<slot>` (8 MiB):** Header v4, generic BusyBox + `/init` Stage 1 ramdisk.
- **`vendor_boot_<slot>` (64 MiB, 2048 B page):** Header v4, platform ramdisk + `vendor_cmdline` + `vendor_bootconfig` (no DTB).
- **`vendor_kernel_boot_<slot>` (64 MiB, 2048 B page):** Header v4, DTBs (`lga-a0.dtb` + `lga-b0.dtb`) + 130 Stage-1 early-boot `.ko` modules resolved from [`modules.boot`](modules.boot) (`google_wdt.ko` loads first to immediately pet DBL's 60 s boot watchdog; `arm_smmu_v3_kvm`, `vh_sched`, and Stage-1 `samsung_dma_heap` stay blacklisted in Stage 1).
- **`dtbo_<slot>` (16 MiB):** Rango board overlays (`lga-rango-*.dtbo`).
- **`vbmeta_<slot>`:** Unsigned 4 KiB AVB0 verification-disabled image (`flags=3`, generated by [`tools/avb_footer.py`](../../tools/avb_footer.py)) or stock `vbmeta.img` flashed with `--disable-verity --disable-verification` on a fresh slot.
- **Storage & ZUFS:** `userdata` is a **31.3 GiB conventional non-zoned UFS 4.0** partition expanded online via `resize2fs` on first boot; the separate **427.5 GiB `host-managed` ZUFS** block device (`/dev/sde`) is left untouched.
- **Dual OLED shutoff:** Display/DRM drivers load in Stage 2 so `display-off@card1` disables both `panel-gs-rgea` (2152×2076 inner) and `panel-gs-rgeb` (1080×2364 outer) cleanly via DRM KMS.

## Zero-Blob Read-Only `super/vendor` Mounting

Zero proprietary Android `/vendor` or `super` binaries are redistributed in this repository or release images. At boot, [`mount-vendor`](../../rootfs/overlay/usr/local/sbin/mount-vendor) parses the device's own `super` partition with AOSP `liblp` SHA-256 verification and mounts `/dev/mapper/headless-vendor` (`vendor_<slot>`) strictly block-level read-only (`ro=1`, `ro,nosuid,nodev`) at `/vendor` (keeping exec enabled so `gnss-ctl` can run `/vendor/bin/hw/gnssd`).

Once `/vendor` is mounted, Stage 2 loads `VENDOR_MODULES` cleanly in dependency order:

- **Deferred USB-C dual-role console:** `google-usb-phy` (loading `/vendor/firmware/usb_phy_fw_2.27.0.bin`) + `dwc3-google` (`c400000.dwc3`) bind after `/vendor` mounts so zero firmware blobs are packed into initramfs.
- **AoC DSP, audio & Context Hub ordering:** `aoc_core` (`options aoc_core aoc_autoload_firmware=1`), `aoc_usb_driver`, `aoc_channel_dev`, `aoc_control_dev`, `cs40l26-*`, `snd-soc-cs35l43-*`, and `aoc_alsa_dev` strictly load **before** `aoc_char_dev` (which greedily binds remaining unbound AoC services) so `com.google.usf` binds to `aoc_chan` and audio endpoints bind to `aoc_alsa`.
- **Accelerators, optics & radios:** `bcmdhd4390` (Wi-Fi 7), `nitrous` (BT UART), `st21nfc`, `u100` (UWB UCI), `gnssif`/`gnss_spi`, `buenos` (Edge TPU), `gxp` (Aurora DSP), `gpu_pf_state` + `pvrsrvkm` (PowerVR DXT-48-1536 OPP table up to 1094 MHz), `samsung_dma_heap` + `vpu` (Chips&Media WAVE VPU), `lwis` (Dublin ISP cameras, torch, ToF), and `hall_sensor`.

## Foldable Lid-Switch Headless Safety

`rango` exposes its foldable hinge Hall sensor via `hall_sensor` (`/dev/input/event1`, `SW_LID`), queryable anytime via `sudo sensors-ctl hinge`.

To ensure closing the phone never triggers `systemd-logind` suspend on a headless server, `headless-phone` ships `/etc/headless-phone/logind/90-headless-phone.conf` setting `HandleLidSwitch=ignore` (and `HandleLidSwitchExternalPower=ignore` / `HandleLidSwitchDocked=ignore`), symlinked into `/run/systemd/logind.conf.d/90-headless-phone.conf` at early boot via `/etc/tmpfiles.d/90-headless-logind.conf` (preserving `os-upgrade` OTA `/etc/` allowlist compatibility).

## Build and Flash

Local builds require `repo` in addition to standard Linux build tools:

```bash
# 1. Build pinned GrapheneOS 17-qpr2-muzel Linux 6.18.66 LTS kernel + 6 patches + signed modules
kernel/build.sh rango

# 2. Package 5-partition Header v4 boot set (boot, init_boot, vendor_boot, vendor_kernel_boot, dtbo)
initramfs/build.sh rango

# 3. Build Debian 13 (trixie) arm64 + Docker rootfs & OTA system bundle
rootfs/build.sh rango
```

### First-Time Install (Disables AVB on Target Slot + Writes `userdata`)

> **WARNING — Shared `userdata` partition:** Flashing `--userdata` wipes the phone's shared `userdata` partition (used by Android across both A/B slots). Keeping stock GrapheneOS/Android boot partitions untouched on the opposite slot preserves a fastboot-switchable fallback kernel/OS, but returning to stock Android after writing Debian to `userdata` requires wiping/restoring `userdata` with a factory image.

Boot into fastboot mode (hold **Volume Down** while rebooting), check `fastboot getvar current-slot`, and flash the **opposite (inactive) slot** (or use the Chromium WebUSB installer under [`web/`](../../web/)):

```bash
# Generate unsigned AVB0 verification-disabled vbmeta.img (4096 bytes, flags=3)
python3 tools/avb_footer.py make-vbmeta-disabled --output out/rango/boot/vbmeta.img

# Preview the complete 5-partition + userdata flash plan first
python3 tools/flash.py \
  --boot-dir out/rango/boot \
  --slot b \
  --vbmeta out/rango/boot/vbmeta.img \
  --userdata out/rango/rootfs/userdata-rango.simg \
  --dry-run

# Flash all 5 Header v4 boot partitions + disabled vbmeta + Debian rootfs and reboot
python3 tools/flash.py \
  --boot-dir out/rango/boot \
  --slot b \
  --vbmeta out/rango/boot/vbmeta.img \
  --userdata out/rango/rootfs/userdata-rango.simg \
  --reboot
```

*(For flash-time Wi-Fi/SSH `cloud-init` seeding, pass raw `out/rango/rootfs/rootfs-rango.ext4` with `--hostname`, `--wifi-ssid`, `--wifi-psk`, and `--ssh-key`.)*

### Routine Kernel / OS Upgrades (Recommended)

Once Debian is running, perform routine OS and kernel updates natively with `sudo apt update && sudo apt full-upgrade` (or offline by installing the built `headless-phone-kernel-rango-*.deb` + `headless-phone-kernel-rango_*.deb` packages), which atomically installs `/usr/lib/modules/<kver>` and flashes all 5 boot partitions via `boot-ctl` (inspect or revert with `sudo boot-ctl status` / `sudo boot-ctl rollback --reboot`). *(Existing `<= v0.6.0` installs can transition once with `headless-migrate-apt`.)*

### Manual Boot-Only Update (Keep `userdata`)

Manual boot-only flashing via [`tools/flash.py`](../../tools/flash.py) (omitting `--userdata`) updates only the 5 boot partitions and does **not** touch `/lib/modules` on `userdata`. Because `rango` builds with `CONFIG_RANDSTRUCT_FULL=y`, even rebuilds with the same `uname -r` can have mismatched struct-layout vermagics unless the exact build's `modules-<kver>.tar.zst` is extracted onto the phone first (`sudo tar --keep-directory-symlink --zstd -xf modules-<kver>.tar.zst -C /`):

```bash
python3 tools/flash.py \
  --boot-dir out/rango/boot \
  --slot b \
  --reboot
```

## A/B Boot Control (`BOOTCTRL_BACKEND="devinfo"`, `BOOTCTRL_ALLOW_SLOT_SWITCH="0"`)

`devices/rango/device.env` enables `BOOTCTRL_BACKEND="devinfo"` gated by `BOOTCTRL_ALLOW_BOOTLOADERS="deepspace-17.4-16433848"` with `BOOTCTRL_ALLOW_SLOT_SWITCH="0"`, verified by disassembling `/vendor/bin/hw/android.hardware.boot-service.default-pixel` and live-testing `mark-boot-ok` on `rango`:

- Tensor G5 `devinfo` (`/dev/disk/by-partlabel/devinfo`, 8 KiB, v3.19) uses the exact same 128-byte header (`0x00..0x7F`, slot A at `0x30`, slot B at `0x34`, zero header CRC) and writes only `0x00..0x7F`, leaving trailing `DIFR`/`DIUS` TLV records (`0x80..0x1FFF`) byte-for-byte untouched.
- Once SSH and network come up after boot, `mark-boot-ok.service` sets `DEVINFO_FLAG_SUCCESSFUL` (`0x02`) on the active slot so cold boots stop decrementing `slot-retry-count`.
- Cross-slot A/B slot switching (`set_active_slot`) stays explicitly disabled (`BOOTCTRL_ALLOW_SLOT_SWITCH="0"`, keeping `boot-ctl` on `same-slot`) until Tensor G5 UFS boot LUN switching and cold-boot slot rollback are verified live on hardware. Keep both A/B slots on the pinned QPR2 bootloader (`deepspace-17.4-16433848`).

## Live-Verified `hw-status` Summary (`25/26` Onboard Subsystems Ready on Dec 2026 QPR2)

Verified live on `rango` (`MP1.0`, `rango-install-2026120600` / `deepspace-17.4-16433848`, Linux `6.18.66 LTS`, Debian 13 + Docker 29.10.1):

| Status | Subsystems | Key Verified Details |
|---|---|---|
| **`[ OK ]` (25 / 26)** | `kvm`, `hwrng`, `watchdog`, `odpm_power`, `battery_bms`, `wireless_power`, `usb_typec`, `wifi`, `bluetooth`, `nfc`, `uwb`, `gnss`, `powervr_gpu`, `edge_tpu`, `gxp_dsp`, `vpu_codec`, `cameras`, `rear_torch`, `laser_tof`, `audio`, `haptics`, `aoc_sensors`, `hinge_hall`, `buttons`, `zufs_storage` | **Buenos Edge TPU** (`/dev/edgetpu-soc`, prod fw `1.1 vii=3 kci=3`, **`tpu-ctl`** MobileDet COCO `0.97 s` compile / **411.2 FPS** `power_state=7` / **280.8 FPS** persistent `serve` with auto-suspend; **`lm-ctl`** LiteRT-LM **Gemma 3 1B-IT** INT8 AOT on NPU at **209.8 tok/s prefill / 10.7 tok/s decode**, `449 mW` TPU rail, 0 crashes); **PowerVR DXT-48-1536 GPU** (`/dev/dri/renderD128`, OpenCL 3.0, driver `26.1@6967606`, 6 CUs @ 1094 MHz, 15.5 GB global mem, **831.36 FP32 GFLOPS / 12.57 GB/s SAXPY**, 0 verify errors); **GXP Aurora DSP** (`gxp-ctl`, 3 DSP cores, `GxpCapi 1.74`, MCU fw `cl=962493364`, live DVFS probe up to `230.4 MHz` -> `suspended`); **Chips&Media WAVE6 VPU** (`/dev/vpu`, `mfc-encode` / `mfc-decode` H.264/HEVC/AV1 encode & H.264/HEVC/VP9/AV1 decode, **58.3 FPS** 1080p H.264 decode / **77.3 FPS** 720p Frigate H.264 streaming / **75.4 FPS** 720p AV1 encode); **5 Dublin ISP cameras** (`camera-ctl`, rear wide `0.2` / ultrawide `0.3` / 5× tele `0.4` + outer `1.5` / inner `1.6` front, single + 2-cam concurrent `stream-multi`, night mode, manual focus); **58 AoC Context Hub sensors** (`sensors-ctl`: dual IMUs, magnetometers, barometer `1005.9 hPa`, ALS/prox, hinge angle, Hall sensors); **AoC ALSA audio** (`google,aoc-snd-card` `card=0`, dual CS35L43 speakers + AoC built-in mics, `audio-ctl loopback-test` **1071.39× SNR** at 880 Hz); dual OLED KMS off (`display-off@card1`); 32-rail `cpm:ODPM`; 55–70% `charge-limit`; dual-battery `brownout-guard`; Qi2 RX (`google_wlc`); Wi-Fi 7 (`bcmdhd4390`); BT UART (`/dev/ttyS2`); NFC (`st21nfc`); UWB UCI (`u100`); Binder-free SLSI GNSS (`gnss-ctl`, `gnssd` `S.LSI,K042`); LM3644TT torch; **direct 8×8 / 4×4 multi-zone ST VL53L8CX/CH laser ToF millimeter ranging** (`tof-range read`/`stream` over `/dev/lwis-tof-tarasque`, runtime RO APEX firmware); CS40L26 `EV_FF` haptics; `hall_sensor` `SW_LID` + `HandleLidSwitch=ignore`; `gpio_keys`; `/dev/kvm`; dual `google_wdt`; `host-managed` ZUFS `/dev/sde` |
| **`[ -- ]` (1 / 26)** | `ethernet` | Optional wired USB-C Ethernet NIC/dock — reports `[ OK ]` (`26/26`) whenever attached |

**Hardware notes:**
- Tensor G5 (`lga`) has **no** separate BigOcean AV1 or Chips&Media JPU hardware block; Chips&Media WAVE6 (`/dev/vpu`) handles all hardware video encode & decode (`H.264`, `HEVC`, `VP9`, `AV1`).
- SLSI GNSS (`gnss-ctl`) runs `/vendor/bin/hw/gnssd` Binder-free over `@GNSSND`; because Kepler K042 is hosted inside the Exynos 5400 (`cpif`) cellular modem and `headless-phone` keeps the cellular modem offline by default (never touching `modem`/`efs`), `gnss-ctl nmea`/`fix` report `modem_state=OFFLINE` cleanly unless the modem is explicitly brought online.
- For on-device LLM inference on the Buenos Edge TPU, run `sudo lm-ctl setup` (fetches SHA-256-verified open-source Apache-2.0 LiteRT-LM runtime libs), `sudo lm-ctl pull gemma3-1b`, and `sudo lm-ctl bench /var/lib/headless-lm/models/Gemma3-1B-IT_int8_aot_ekv4096_G5.litertlm`.
