# Google Pixel 6 (`oriole`) — Bring-Up & Verification Guide

**Status:** `verified` (`DEVICE_VERIFICATION_STATUS="verified"`, `BOOTCTRL_BACKEND="devinfo"`, `BOOTCTRL_ALLOW_BOOTLOADERS="slider-17.0-15681480"`, `BOOTCTRL_ALLOW_SLOT_SWITCH="0"` — verified live on hardware by `@nonragiono` in Discussion #34; see [`README.md`](README.md) and [`hardware-verification.json`](hardware-verification.json)).
Pixel 6 (`oriole`) shares the Google Tensor GS101 SoC, GrapheneOS 6.1 `raviole` Kleaf kernel target, and 3-partition Android Header v4 layout (`boot`, `vendor_boot`, `dtbo`) with verified Pixel 6 Pro (`raven`).

---

## Non-Negotiable Safety Rules

1. **Confirm SKU / codename:** `fastboot getvar product` must return `oriole` (never flash `raven` or `bluejay` factory firmware onto `oriole`).
2. **Never re-lock the bootloader** (`fastboot flashing lock`) while modified boot or rootfs images are flashed.
3. **Never enable `BOOTCTRL_BACKEND="devinfo"` while A/B slots run different bootloader versions:** On Tensor GS101, setting `DEVINFO_FLAG_SUCCESSFUL=1` causes ABL on the next boot to advance **device-wide, one-way anti-rollback counters** (`ap-ar-ns` / `ap-ar-s`) to the booted slot's bootloader level. If one slot has a newer bootloader (for example `slider-17.0-15681480`) and the other still has an older bootloader (for example `slider-17.0-15199431`), advancing anti-rollback can make the older slot unbootable. Always sync **both** bootloader slots first with `tools/update-firmware.py`.
4. **Shared `userdata` caveat:** Flashing Debian's `userdata` replaces Android's shared `userdata` partition across both A/B slots. Keeping stock boot partitions on the opposite slot preserves its boot chain, not Android's `userdata`; returning to stock Android requires wiping/restoring `userdata` with a factory image.
5. **Retry-counter awareness on pre-`v0.8.0` installs or unlisted bootloaders:** `v0.8.0+` `oriole` builds default to `BOOTCTRL_BACKEND="devinfo"` on `slider-17.0-15681480`. On older `BOOTCTRL_BACKEND="none"` builds or unlisted bootloaders, each reboot decrements `slot-retry-count:<slot>`. Check `fastboot getvar slot-retry-count:<slot>` before multi-reboot or OTA tests and run `fastboot --set-active=<debian-slot>` to refresh retries if low. If ABL ever falls back onto a stock Android slot against Debian's `userdata`, **never accept a factory-reset prompt** — reboot to fastboot and run `fastboot --set-active=<debian-slot>`.

---

## Known Hardware Differences vs. Pixel 6 Pro (`raven`)

| Subsystem | Pixel 6 Pro (`raven`) | Pixel 6 (`oriole`) | Notes |
|---|---|---|---|
| **UWB radio** | Qorvo DW3000 (`wpan0` / `phy0`) | **Absent from SKU** | `hw-status` omits `uwb` on `oriole` (21-subsystem matrix); `uwb-ctl status` reports `backend=none`. |
| **Rear cameras** | Wide (`0.2`), Ultrawide (`0.3`), 4× Telephoto (`0.4`), Front (`1`) | Wide (`0.2`), Ultrawide (`0.3`), Front (`1`) | No telephoto lens (`0.4`). Use `rear,front` or `wide,ultrawide` for dual-camera Frigate presets. |
| **All other GS101 subsystems** | 20 onboard + external USB-C Ethernet | Same GS101 platform | Wi-Fi 6E (`bcmdhd4389`), AoC audio/sensors, Abrolhos Edge TPU, Mali-G78 OpenCL, Exynos MFC/SMFC, ST21NFC, VL53L3 ToF, LM3644TT torch, BCM47765 GNSS, CS40L25A haptics, P9412 Qi, 16-rail ODPM, `/dev/kvm`, `/dev/hwrng`, `gpio_keys`. |

---

## Phase 1 — Align Stock Firmware (`tools/update-firmware.py`)

Download and signature-verify an official GrapheneOS `oriole` factory bundle matching `kernel/VERSIONS.env`'s `grapheneos-6.1` (`17-qpr2`) baseline (for example `oriole-install-2026113000`, bootloader `slider-17.0-15681480`), unpack it, and preview before flashing:

```bash
python3 tools/update-firmware.py \
  --firmware-dir path/to/oriole-install-2026113000 \
  --device oriole \
  --slot b \
  --dry-run
```

Then run without `--dry-run` (optionally with `--reboot`). This safely updates `bootloader` on **both** A/B slots, updates `radio`, and flashes a clean factory `super` (aligning `/vendor` blobs with the `grapheneos-6.1` kernel ABI and clearing any stale/unmerged Virtual A/B slot-1 LP metadata) **without touching `userdata` or headless-phone boot partitions**.

---

## Phase 2 — Native `oriole` Build & Clean Cold Boot

Build a native `oriole` bundle locally (or via `.github/workflows/ci.yml` `workflow_dispatch` with `device=oriole`):

```bash
kernel/build.sh oriole
initramfs/build.sh oriole
rootfs/build.sh oriole
```

Flash to one A/B slot (keeping the opposite slot untouched; if you downloaded a `.simg.zst` CI artifact, decompress it first with `zstd -d userdata-oriole.simg.zst` because `tools/flash.py` expects an uncompressed `.simg` or `.ext4`):

```bash
python3 tools/flash.py \
  --boot-dir out/oriole/boot \
  --userdata out/oriole/rootfs/userdata-oriole.simg \
  --slot b \
  --vbmeta path/to/vbmeta.img \
  --dry-run
```

On the booted phone (after provisioning Wi-Fi or Ethernet SSH so `systemd-networkd-wait-online.service` succeeds):

```bash
uname -r
systemctl is-system-running
systemctl --failed
hw-status --json
sudo power-metrics --prometheus | head -n 30
sudo brownout-guard --status
systemctl status charge-limit.service
docker run --rm hello-world
```

---

## Phase 3 — Hardware Parity & Example Checks

Verify operational behavior (not status-only) on the physical `oriole` unit:

```bash
sudo tpu-ctl setup && sudo tpu-ctl status
sudo gpu-ctl bench
mfc-encode --test-pattern --duration 2 -o /tmp/mfc-test.h264 && mfc-decode /tmp/mfc-test.h264 --null --json
hw-jpeg benchmark --iters 5 --json
sudo camera-ctl setup
sudo camera-ctl list-cameras
# .nv12 works with the default rootfs; .jpg output additionally requires `ffmpeg`
sudo camera-ctl snapshot --camera 0.2 -o /tmp/wide.nv12
sudo camera-ctl snapshot --camera 0.3 -o /tmp/ultrawide.nv12
sudo camera-ctl snapshot --camera 1 -o /tmp/front.nv12
sudo sensors-ctl list && sudo sensors-ctl read --samples 1
sudo audio-ctl status --json && sudo audio-ctl loopback-test
sudo haptics-ctl info && sudo haptics-ctl buzz --duration 50
sudo bt-ctl status && sudo bt-ctl scan --duration 5
sudo nfc-ctl info && sudo nfc-ctl poll --timeout 3
sudo gnss-ctl setup && sudo gnss-ctl nmea --duration 5
tof-range status && sudo tof-range read --samples 3
sudo flashlight info && sudo flashlight blink --count 1
wireless-power status --json
hw-buttons info --json
uwb-ctl status --json   # Expected: backend=none (no UWB silicon on oriole)
```

For `examples/frigate/`, test with `oriole`'s lenses (e.g., `--cameras rear,front` or `--cameras wide,ultrawide`, verifying services stay active across a cold reboot).

---

## Phase 4 — Verification & Optional Cross-Slot Qualification

`oriole` is verified live for Debian 13 with active-slot `devinfo` (`BOOTCTRL_BACKEND="devinfo"`, `BOOTCTRL_ALLOW_BOOTLOADERS="slider-17.0-15681480"`, `BOOTCTRL_ALLOW_SLOT_SWITCH="0"`). Use the checks below when re-qualifying a new bootloader version or qualifying optional cross-slot `inactive-ab` switching:

1. **Same-slot kernel flash + rollback (`boot-ctl`):**
   ```bash
   # Install the built versioned + metapackage kernel .debs (or run `sudo apt full-upgrade`):
   sudo dpkg -i headless-phone-kernel-oriole-*.deb headless-phone-kernel-oriole_*.deb
   sudo reboot
   # After cold boot: verify 0 failed units and `sudo boot-ctl status`, then roll back:
   sudo boot-ctl rollback --reboot
   # After cold boot: verify restored kernel and 0 failed units.
   ```
2. **`devinfo` qualification on a new bootloader version (only after both slots share the same bootloader):**
   ```bash
   # Step 1: read-only inspection (never writes)
   sudo mark-boot-ok --backend devinfo --inspect
   # Step 2: inspect bootloader version from kernel cmdline/bootconfig
   grep -E 'androidboot\.bootloader[[:space:]]*=' /proc/cmdline /proc/bootconfig
   # Step 3: controlled active-slot write + multi-reboot retry-counter check
   sudo mark-boot-ok --backend devinfo --allow-bootloaders <BOOTLOADER_VERSION>
   ```
   *(Cross-slot `inactive-ab` OTA requires separate live qualification across both slots before enabling `BOOTCTRL_ALLOW_SLOT_SWITCH="1"`.)*
3. **Automated gates:** After updating `devices/oriole/hardware-verification.json` or `devices/oriole/device.env`, run `python3 tools/verify_device_profiles.py`, `python3 tools/run_tests.py`, `web/`, and `docs-site/`.
