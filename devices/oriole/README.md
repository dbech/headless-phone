# Google Pixel 6 (`oriole` / Tensor GS101 / Linux 6.1 LTS)

GrapheneOS `17-qpr2` (**Linux 6.1.193+ LTS**) + bare-metal Debian 13 (`trixie`) arm64 + Docker profile for the Google Pixel 6 (`oriole`, Tensor GS101, 8 GiB LPDDR5, UFS 3.1).

**Real-hardware verification & bring-up credit:** Verified live on physical Google Pixel 6 (`oriole`) hardware by [`@nonragiono`](https://github.com/nonragiono) ([Discussion #34](https://github.com/dbech/headless-phone/discussions/34)), including key upstream bring-up fixes across PRs [#35](https://github.com/dbech/headless-phone/pull/35) (`mount-vendor` LP slot fallback & `hw-status` UWB-less GS101 handling), [#44](https://github.com/dbech/headless-phone/pull/44) (`uwb-ctl` `aoc_uwb_service_dev` detection fix), and [#61](https://github.com/dbech/headless-phone/pull/61) (`serial-getty@ttyGS0` `TTYReset=no` drop-in fixing unplugged `poweroff`/`reboot` watchdog resets across all devices).

---

## Hardware Summary vs. Pixel 6 Pro (`raven`)

Pixel 6 (`oriole`) shares the Google Tensor GS101 SoC, GrapheneOS 6.1 `raviole` Kleaf kernel target, and 3-partition Android Header v4 layout (`boot`, `vendor_boot`, `dtbo`) with Pixel 6 Pro (`raven`), with two SKU hardware differences:

- **No UWB silicon:** `hw-status` omits `uwb` on `oriole` (21-subsystem matrix: 20 onboard + external USB-C Ethernet), and `uwb-ctl status` reports `backend=none`.
- **3 internal cameras (no telephoto):** Wide (`0.2`), Ultrawide (`0.3`), and Front (`1`). Use `rear,front` or `wide,ultrawide` for dual-camera workloads.

## Verified Hardware Evidence (`oriole`)

Tested live on Google Pixel 6 (`oriole`, 128 GB) with both A/B slots aligned on GrapheneOS `oriole-install-2026113000` (bootloader `slider-17.0-15681480`, `ap-ar-ns:6`, `ap-ar-s:3`):

| Subsystem | Status | Live Evidence |
|---|---|---|
| **Boot, Initramfs & Cold Poweroff** | **Working & live-verified** | Native `oriole` Header v4 (`boot`, `vendor_boot`, `dtbo`), live Chromium WebUSB install via `headless-phone.funnyhat.club`, clean `systemctl poweroff` + Power-button cold boot (`0` failed units, `bootreason="reboot"`). |
| **A/B Boot Control (`devinfo`)** | **Working & live-verified** | `BOOTCTRL_BACKEND="devinfo"`, `BOOTCTRL_ALLOW_BOOTLOADERS="slider-17.0-15681480"`, `BOOTCTRL_ALLOW_SLOT_SWITCH="0"` — `devinfo` v3.15 active-slot `mark-boot-ok` verified across 3 consecutive reboots (`slot-successful:b=yes`, `retry_count` steady, anti-rollback counters unchanged). Cross-slot `inactive-ab` switching remains disabled until separately qualified. |
| **Same-Slot Updates & Rollback** | **Working (repeat reboot waived)** | Same-slot `boot-ctl` flash and rollback restored partitions bit-identically on `2b6eb07` (prior to `devinfo` enablement and PR #61, where the post-rollback reboot stopped in fastboot and recovered via `--set-active=b`; repeat post-`devinfo`/PR-#61 rollback reboot waived by maintainer given subsequent clean `devinfo` reboots and PR #61 cold poweroff/boot). |
| **Display Off & Charge Cap** | **Working & live-verified** | OLED shut off via DRM KMS (`display-off`); `charge-limit` (`55%`/`70%`) confirmed stopping charging above 70%. |
| **Wi-Fi 6E & SSH** | **Working & live-verified** | `bcmdhd4389` (`wlan0`) with key-only OpenSSH and Wi-Fi seeding via WebUSB `cloud-init`. |
| **USB-C Console (`ttyGS0`)** | **Working & live-verified** | `/dev/ttyGS0` CDC ACM login/password prompt verified on `/dev/ttyACM0`; `10-no-tty-reset.conf` (`TTYReset=no`, PR #61) prevents systemd's pre-exec TTY reset from blocking under the `/dev/console` lock when no USB host is attached, so `poweroff`/`reboot` stop getty cleanly without watchdog resets. |
| **Docker CE** | **Working & live-verified** | `docker` + `containerd` active; smoke containers verified. |
| **GPU Compute (`gpu-ctl`)** | **Working & live-verified** | Mali-G78 OpenCL: **555 GFLOPS**, `0` verification errors. |
| **Edge TPU (`tpu-ctl`)** | **Working & live-verified** | Abrolhos `/dev/abrolhos`: MobileDet SSD compiled on-device (**3.4 ms / 298 FPS**, zero firmware crashes on v0.6.0 slot `a`); `tpu-ctl setup` re-verified on native `2b6eb07` slot `b`. |
| **Video & JPEG Codecs** | **Working & live-verified** | Exynos MFC (`mfc-encode` / `mfc-decode` H.264) and SMFC (`hw-jpeg`) verified. |
| **Internal Cameras (`camera-ctl`)** | **Working & live-verified** | Wide (`0.2`), Ultrawide (`0.3`), and Front (`1`) snapshots verified (no telephoto `0.4` on Pixel 6 SKU). |
| **Sensors, Audio, Haptics, Torch, ToF** | **Working & live-verified** | AoC Context Hub (`sensors-ctl`), AoC stereo speakers/mics (`audio-ctl` loopback), CS40L25A (`haptics-ctl`), LM3644TT (`flashlight`), VL53L3 (`tof-range`), and physical buttons (`hw-buttons`). |
| **Bluetooth, NFC & GNSS** | **Working & live-verified** | `bt-ctl` BLE scan, `nfc-ctl` ST21NFC (tag read on v0.6.0 slot `a`, `nfc-ctl info` on `2b6eb07` slot `b`), and `gnss-ctl` BCM47765 live fix verified. |
| **KVM, HWRNG & ODPM** | **Ready in `hw-status`** | Reported ready in `hw-status` (`20/21` onboard); standalone KVM VM launch, `hwrng` read, `power-metrics`, and `btop` (not checked by `hw-status`) not separately logged during bring-up. |
| **UWB Radio** | **Absent from SKU** | Pixel 6 (`oriole`) lacks DW3000/U100 UWB silicon (`uwb-ctl status` reports `backend=none`; omitted from `hw-status` 21-subsystem matrix). |
| **Qi Wireless Power (`p9221`)** | **Telemetry verified (pad untested)** | `p9221` driver / sysfs telemetry present in `hw-status`; physical Qi pad RX/TX not yet tested on `oriole`. |
| **External USB-C Ethernet** | **Not tested** | No external USB-C Ethernet NIC attached during bring-up (`hw-status` `20/21` without external NIC). |

---

## Stock Firmware Alignment (`slider-17.0-15681480`)

Before flashing Debian (and before `mark-boot-ok` writes `DEVINFO_FLAG_SUCCESSFUL=1`), download and **signature-verify** an official GrapheneOS `oriole` factory bundle (`oriole-install-2026113000`, bootloader `slider-17.0-15681480`), unpack it, and align **both** A/B slots and `super` using [`tools/update-firmware.py`](../../tools/update-firmware.py) (which expects an already-verified bundle):

```bash
python3 tools/update-firmware.py \
  --firmware-dir path/to/oriole-install-2026113000 \
  --device oriole \
  --slot b \
  --dry-run
```

Then re-run without `--dry-run`. This updates `bootloader` across both slots, updates `radio`, and flashes factory `super` without touching `userdata` or `headless-phone` boot partitions.

> **Upgrading from an experimental pre-`v0.8.0` `oriole` install:** If `/etc/headless-phone/bootctrl.conf` currently sets `BOOTCTRL_BACKEND=none`, upgrading `headless-phone-device-oriole` via APT preserves `BOOTCTRL_BACKEND=none` and writes the verified `devinfo` configuration to `/etc/headless-phone/bootctrl.conf.dpkg-dist` so automatic boot-success marking never enables before both A/B bootloader slots are aligned. Once both slots run `slider-17.0-15681480`, adopt `/etc/headless-phone/bootctrl.conf.dpkg-dist` (and run `sudo mark-boot-ok` to verify).

## Build and Flash

Install directly from a Chromium browser via **[headless-phone.funnyhat.club](https://headless-phone.funnyhat.club/)**, or build and flash locally:

```bash
kernel/build.sh oriole
initramfs/build.sh oriole
rootfs/build.sh oriole

python3 tools/flash.py \
  --boot-dir out/oriole/boot \
  --userdata out/oriole/rootfs/userdata-oriole.simg \
  --slot b \
  --vbmeta path/to/vbmeta.img \
  --dry-run
```

For detailed step-by-step bring-up and verification commands, see [`BRINGUP-GUIDE.md`](BRINGUP-GUIDE.md).
