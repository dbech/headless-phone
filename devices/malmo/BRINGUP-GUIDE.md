# Motorola Moto G85 5G (`malmo`) — Hardware Bring-Up & Agent Handoff Guide

This guide is written for **both a human operator and an AI coding agent** taking over this branch with a physical **Motorola Moto G85 5G** (`malmo`, model `XT2427-1/2/3/4`) in hand.

Everything that can be prepared and verified without physical hardware is already wired up on this branch. Follow the phases below in order. **Do not skip safety checks**, and **never mark `malmo` as `verified` until every check in Phase 4 passes on real hardware.**

---

## 0. Current Branch Status (What Is Already Done vs. Needs Hardware)

### Already implemented & verified offline on this branch
- **Device profile:** [`devices/malmo/device.env`](device.env), [`devices/malmo/kernel.fragment`](kernel.fragment), [`devices/malmo/modules.boot`](modules.boot) (80 verified in-tree `blair.bzl` boot modules).
- **Kernel backend (`motorola-6.1`):** [`kernel/build.sh`](../../kernel/build.sh) + [`kernel/VERSIONS.env`](../../kernel/VERSIONS.env) pinned to official Motorola Linux **6.1.145** GKI (`MotorolaMobilityLLC/kernel-msm` + `MotorolaMobilityLLC/kernel-devicetree`, Android 16 tag `MMI-W1UOS36H.35-39-7`, LLVM/Clang kbuild, zero out-of-tree repo dependencies for base boot + UFS + USB-C).
- **Critical DTB patch (`GPL-2.0-only`):** [`kernel/patches/motorola-6.1/0001-blair-dts-docker-bootargs.patch`](../../kernel/patches/motorola-6.1/0001-blair-dts-docker-bootargs.patch) removes Motorola's hardcoded `cgroup.memory=nokmem,nosocket` (which breaks Docker memory cgroups) and switches `fw_devlink.strict=1` → `fw_devlink=permissive` in `qcom/blair-moto-common-base.dtsi`.
- **Zero-dependency DTBO builder:** [`tools/mkdtboimg.py`](../../tools/mkdtboimg.py) builds AOSP DTBO v0 images (`page_size=4096`) following the inspected stock `malmo` DTBO header format (verify live with ABL in Phase 2).
- **Motorola fastboot & unlock support:**
  - [`tools/triage.py`](../../tools/triage.py), [`tools/flash.py`](../../tools/flash.py), and [`web/src/fastboot/preflight.ts`](../../web/src/fastboot/preflight.ts) accept Motorola's `securestate: flashing_unlocked` when `getvar unlocked` is omitted (while staying fail-closed on `unlocked=no` or `oem_locked`).
  - `python3 tools/triage.py --format-moto-unlock-data` scrubs `fastboot oem get_unlock_data` into the exact single-line string required by Motorola's Unlock Portal.
  - Web installer (`web/`) includes `malmo` under **Experimental** with Motorola USB Vendor ID `22b8` driver help and Motorola unlock instructions.
- **CI support:** [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) accepts `device=malmo` via `workflow_dispatch` and runs the hardware-verification promotion gate (`python3 tools/verify_device_profiles.py`).
- **Hardware-verification gate:** [`tools/verify_device_profiles.py`](../../tools/verify_device_profiles.py) and [`web/scripts/sync-devices.mjs`](../../web/scripts/sync-devices.mjs) block any device from moving out of `experimental` until a valid `devices/<codename>/hardware-verification.json` is committed.

### Known Hardware Specifications (`malmo`)
| Property | Value (from upstream sources & stock dumps) | Live Hardware Verification Needed? |
|---|---|---|
| Codename / Models | `malmo` (`malmo_g` / `malmo_cn`, `XT2427-1/2/3/4`) | Confirm `fastboot getvar product` == `malmo` |
| SoC / Platform | Qualcomm Snapdragon 6s Gen 3 (`SM6375` / `SM_STRAIT`, platform `blair`) | Confirm `ro.board.platform` / `cpu` |
| PMICs | PM6125 + PM7250B (`qcom,pmic-id = <0x2D 0x0 0x2E 0x0>`) | Verify charger & ADC sysfs |
| Storage | UFS 2.2 (`4804000.ufshc`) + microSD (`4784000.sdhci`) | Verify `PARTNAME=userdata` & `super` |
| USB-C Controller | `4e00000.dwc3` — **USB 2.0 High-Speed ONLY** (`maximum-speed = "high-speed"`) | Expect ~300–400 Mbps on USB-C Ethernet (not 936 Mbps USB 3.0) |
| USB Vendor ID | `22b8` (Motorola) | Used for udev / Windows WinUSB |
| Boot Layout | Android Header v4: `boot` (96 MiB) + `init_boot` (8 MiB) + `vendor_boot` (96 MiB) + `dtbo` (8 MiB); NO `vendor_kernel_boot` | **Verify exact partition sizes** in live `fastboot getvar all`! |
| Page Sizes | `boot=4096`, `vendor_boot=4096`, `dtbo=4096` | Verify against stock dump |
| A/B Boot Control | Qualcomm GPT A/B (`gpt-ab` in `headless_bootctrl.py`) | **Keep `BOOTCTRL_BACKEND="none"` until Phase 4!** |
| Wi-Fi / BT | Qualcomm WCN3988 (`qca_cld3_wlan` out-of-tree; firmware on `modem_<slot>`) | Deferred to Phase 4b; use USB-C Ethernet first |
| Display | 6.67" pOLED (`msm_drm` out-of-tree) | Check blanking/power in Phase 3 |

### Non-Negotiable Safety Rules
1. **NEVER re-lock the bootloader** (`fastboot oem lock` / `fastboot flashing lock`) while any modified image (`boot`, `init_boot`, `vendor_boot`, `dtbo`, or disabled `vbmeta`) is flashed. Re-locking Motorola phones without 100% signed stock firmware can hard-brick the device into Qualcomm EDL 9008!
2. **NEVER flash both A/B slots during bring-up.** Always keep a known-good stock Android slot untouched during Phase 2 (`SHELL_MODE=1`, before `userdata` is touched) so `fastboot set_active <stock_slot>` boots straight back to Android. Note that once you overwrite shared `userdata` in Phase 3, returning to stock Android also requires wiping/restoring `userdata` with your backed-up stock firmware.
3. **NEVER touch critical partitions:** `super`, `abl*`, `xbl*`, `tz*`, `modem*`, `fsg*`, `persist`, `metadata`, `misc`, `devinfo`, `fsc`, `cid`, `utags`.
4. **Always run live read-only triage (`python3 tools/triage.py --serial <SERIAL>`) AND preview the local command plan with `tools/flash.py ... --dry-run`** before executing any flash write (`--dry-run` verifies local files and prints exact commands without touching USB; live fastboot preflight runs immediately before the first write when `--dry-run` is omitted).
5. **Keep `BOOTCTRL_BACKEND="none"` and `DEVICE_VERIFICATION_STATUS="experimental"`** until live verification is complete in Phase 4.

---

## Phase 0: Pre-Unlock Eligibility Check, Triage & Stock Firmware Backup

Do this **before** wiping or unlocking the phone.

### 1. Check unlock eligibility (CRITICAL on Motorola)
Unlike Google Pixels (where retail units unlock directly with `fastboot flashing unlock`), Motorola enforces server-side unlock eligibility:

- **Carrier-locked SKUs are often permanently ineligible:** Phones sold by Verizon, AT&T, Cricket, TracFone/Straight Talk, Boost, Metro, or Visible frequently have a blocked `cid` or a permanently disabled **OEM Unlocking** toggle. Retail/factory-unlocked SKUs (`retau`, `reteu`, `retgb`, `retus`, `retla`, `retin`, typically `cid: 0x0032`) are generally eligible.
- **5–7 day online check-in wait:** On a brand-new or freshly factory-reset retail Motorola phone, **Settings → System → Developer Options → OEM unlocking** may be greyed out until the phone has been connected to Wi-Fi/internet and powered on for up to **5–7 days**. Do **not** factory-reset the phone while waiting (that resets the timer).
- **Warranty / eFuse note:** Unlocking permanently sets `iswarrantyvoid: yes` in bootloader variables and wipes `userdata`.

### 2. Run read-only hardware triage (`tools/triage.py`)
1. On stock Android, enable **Developer Options → USB debugging**, connect via USB-C, authorize ADB, and run:
   ```bash
   python3 tools/triage.py --capture-profile --save
   ```
2. Reboot into **bootloader fastboot mode** (NOT userspace `fastbootd`!):
   ```bash
   adb reboot bootloader
   # Or power off and hold Volume Down + Power
   ```
3. Run triage again while in bootloader fastboot (it merges into the same `build/triage/<serial>/` directory):
   ```bash
   python3 tools/triage.py --capture-profile --save
   ```
4. Inspect `build/triage/<serial>/fastboot-getvar-all-*.txt` and `triage-summary.json`. Record these values:
   - `product` (must be `malmo`)
   - `is-userspace` (must be `no` — if `yes`, run `fastboot reboot bootloader`)
   - `cid`, `ro.carrier`, `securestate`, `unlocked`
   - `version-bootloader`, `version-baseband`, Android build ID (`U3UO` = Android 14, `V1UO` = Android 15, `W1UO` = Android 16)
   - `current-slot` (`a` or `b`) and `slot-count` (`2`)
   - Exact partition sizes: `partition-size:boot_a`, `init_boot_a`, `vendor_boot_a`, `dtbo_a`, `vbmeta_a`, `vbmeta_system_a`, `userdata`
   - `max-download-size`

### 3. Download matching stock firmware (your unbrick safety net)
Before flashing anything, obtain the official stock firmware archive matching your exact `ro.carrier` and build family (e.g., via Motorola Software Fix or verified mirror matching your `ro.build.display.id`) and verify its headers offline:
```bash
python3 tools/triage.py --inspect-images path/to/stock-firmware-dir/
```
Keep stock `vbmeta.img`, `vbmeta_system.img` (if present), `boot.img`, `init_boot.img`, `vendor_boot.img`, and `dtbo.img` saved safely on the host.

> **Important A/B OTA caveat:** `devices/malmo/device.env` is pinned to Motorola's Android 16 kernel tag (`MMI-W1UOS36H.35-39-7`). Note that an Android A/B OTA updates only the **inactive target slot** and switches to it, which can leave the previous slot on an older build/bootloader until a second OTA or full factory flash! Before flashing `headless-phone` to the opposite slot, verify both slots' state (`slot-successful:a`, `slot-successful:b`, `slot-unbootable:a`, `slot-unbootable:b`) and test booting your fallback slot (or keep the matching full stock firmware archive saved locally so you can reflash stock cleanly). (If you stay on Android 14 or 15, see Phase 1 for the pinned older kernel tags.)

---

## Phase 0.5: Unlock the Motorola Bootloader

### Host USB setup (Motorola Vendor ID `22b8`)
- **Linux:** Add a udev rule, reload, and replug:
  ```bash
  echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="22b8", MODE="0666", GROUP="plugdev"' \
    | sudo tee /etc/udev/rules.d/51-motorola-fastboot.rules
  sudo udevadm control --reload-rules && sudo udevadm trigger
  ```
- **Windows:**
  - For **native CLI `fastboot`** (`tools/flash.py`, `tools/triage.py`), install **Motorola Device Manager**.
  - For **Chromium WebUSB** (`web/`), use **Zadig** to bind `WinUSB` to the fastboot interface (`22b8`) — Chromium WebUSB requires WinUSB and cannot use Motorola Device Manager's vendor driver directly. Close `adb`/`fastboot` when switching to WebUSB.

### Unlock procedure
1. Back up anything you care about on the phone — **unlocking wipes `userdata`**.
2. In Android, toggle **Settings → System → Developer Options → OEM unlocking** ON.
3. Boot into bootloader fastboot mode (`adb reboot bootloader` or **Volume Down + Power**). Confirm `fastboot devices` sees the phone.
4. Extract and format Motorola's unlock data string using our built-in read-only helper:
   ```bash
   python3 tools/triage.py --format-moto-unlock-data live
   ```
   *(Or pipe saved output: `fastboot oem get_unlock_data 2>&1 | python3 tools/triage.py --format-moto-unlock-data`.)*
5. Sign in to Motorola's official Bootloader Unlock Portal:
   `https://en-us.support.motorola.com/app/standalone/bootloader/unlock-your-device-a`
6. Paste the single-line `#`-delimited string, click **Can my device be unlocked?**, accept the terms, and click **Request Unlock Key**. Motorola emails a 20-character key.
7. Run the unlock command and follow the on-screen/fastboot prompt (Motorola typically prints a warning asking you to re-run the same command once to confirm; only run it a second time if prompted):
   ```bash
   fastboot oem unlock <UNIQUE_KEY>
   ```
8. After the phone reboots/wipes, return to bootloader fastboot and verify:
   ```bash
   python3 tools/triage.py
   ```
   Confirm `securestate: flashing_unlocked` and `effective-unlocked: yes`.

---

## Phase 1: Reconcile `devices/malmo/device.env` Against Live Hardware

Compare `build/triage/<serial>/fastboot-getvar-all-*.txt` and your inspected stock images against [`devices/malmo/device.env`](device.env):

1. **Partition sizes:** Stock dumps show `boot` = `100663296` (96 MiB), `init_boot` = `8388608` (8 MiB), `vendor_boot` = `100663296` (96 MiB), `dtbo` = `8388608` (8 MiB). Some third-party device trees report 128 MiB for `boot`. Update `*_PARTITION_SIZE` in `devices/malmo/device.env` to match live `fastboot getvar partition-size:*` (and re-run `cd web && pnpm run sync-devices`).
2. **Stock `boot` / `init_boot` / `vendor_boot` headers (`OS_VERSION`, `OS_PATCH_LEVEL`, cmdline, bootconfig):** Compare your `python3 tools/triage.py --inspect-images path/to/stock-firmware-dir/` output against `OS_VERSION`, `OS_PATCH_LEVEL`, `KERNEL_CMDLINE`, and `VENDOR_BOOTCONFIG` in `devices/malmo/device.env` **before building**. Adjust `OS_VERSION` and `OS_PATCH_LEVEL` if your stock `boot.img` / `init_boot.img` uses different values (or `0.0.0` per AOSP Header v4 GKI conventions), and ensure `cgroup.memory=nokmem` is NOT present.
3. **Kernel source tag (if staying on Android 14 or 15):**
   - Android 16 (`W1UO`, default pinned in [`kernel/VERSIONS.env`](../../kernel/VERSIONS.env)):
     - `MOTOROLA_MALMO_KERNEL_BRANCH="MMI-W1UOS36H.35-39-7"` / `e84e985ceaffdd728f2c71e0b551ad3ce13a05ea`
     - `MOTOROLA_MALMO_DT_BRANCH="MMI-W1UOS36H.35-39-7"` / `7da7048cd2502012427f145db239d8e691be5119`
   - Android 15 (`V1UO`, verified upstream tag on GitHub):
     - `MOTOROLA_MALMO_KERNEL_BRANCH="MMI-V1UOS35H.74-16-4-12-3-1"` / `66c13b2d1962d5b8cfdd6470b5e87ba5d734377f`
     - `MOTOROLA_MALMO_DT_BRANCH="MMI-V1UOS35H.74-16-4-12-3-1"` (pin commit from `git ls-remote`)
   - Android 14 (`U3UO`, verified upstream tag on GitHub):
     - `MOTOROLA_MALMO_KERNEL_BRANCH="MMI-U3UO34.49-140-3"` / `647b701e2e96773cb9e834a4e2b39ce919012384`
     - `MOTOROLA_MALMO_DT_BRANCH="MMI-U3UO34.49-140-3"` (pin commit from `git ls-remote`)
4. **Choose your test slot:** Note `current-slot` (say `a`). Target the **opposite** slot (`b`) for initial flashing so slot `a` stays stock Android!

---

## Phase 2: Stage 1 Non-Destructive Bring-Up (`SHELL_MODE=1`)

Never touch `userdata` until Stage 1 boots cleanly to a USB serial shell!

### 1. Build Stage 1 boot images (locally on Linux OR via GitHub Actions CI)

**Option A — GitHub Actions CI (easiest, no local toolchain setup):**
Trigger **Actions → CI → Run workflow** with `device: malmo`, `build_mode: custom`, `shell_mode: 1`, download the `boot-bundle-malmo` artifact, verify checksums, and unpack into `out/malmo/boot/`:
```bash
(cd boot-bundle-malmo && sha256sum -c SHA256SUMS.txt)
mkdir -p out/malmo/boot
tar --zstd -xf boot-bundle-malmo/headless-phone-boot-malmo.tar.zst -C out/malmo/boot/
```

**Option B — Local Linux build (Ubuntu 24.04 / Debian 13):**
```bash
sudo apt-get update && sudo apt-get install -y \
  clang lld llvm dwarves libelf-dev libssl-dev openssl pkg-config device-tree-compiler \
  lz4 cpio kmod bc bison flex perl python3 git zstd rsync

# Provision pinned AOSP mkbootimg (do NOT use Ubuntu 24.04's apt `mkbootimg` package:
# it omits the `gki` module and fails with ModuleNotFoundError).
source kernel/VERSIONS.env
TMP_MKBOOT="$(mktemp -d)"
git init -q "${TMP_MKBOOT}"
git -C "${TMP_MKBOOT}" remote add origin "${AOSP_MKBOOTIMG_REPO}"
git -C "${TMP_MKBOOT}" fetch --depth=1 origin "${AOSP_MKBOOTIMG_COMMIT}"
git -C "${TMP_MKBOOT}" checkout -q --detach FETCH_HEAD
rm -rf "${TMP_MKBOOT}/.git"
sudo rm -rf /opt/headless-phone/mkbootimg
sudo mkdir -p /opt/headless-phone
sudo mv "${TMP_MKBOOT}" /opt/headless-phone/mkbootimg
sudo chmod -R a+rX /opt/headless-phone/mkbootimg
python3 /opt/headless-phone/mkbootimg/mkbootimg.py --help >/dev/null
python3 /opt/headless-phone/mkbootimg/unpack_bootimg.py --help >/dev/null

# Static arm64 BusyBox expected at /opt/headless-phone/arm64/busybox (or set BUSYBOX_ARM64=...)
# See .github/workflows/ci.yml for fetching Ubuntu Ports busybox-static:arm64.

BUILD_MODE=custom kernel/build.sh malmo
SHELL_MODE=1 initramfs/build.sh malmo
```

Verify the build output before flashing:
- `out/malmo/kernel/build-info.txt` shows `KERNEL_BACKEND=motorola-6.1`, `KERNEL_SHA`, `KERNEL_DT_SHA`, and `MODULE_COUNT > 0`.
- `out/malmo/kernel/patches-manifest.tsv` shows `motorola-6.1/0001-blair-dts-docker-bootargs.patch	dt_motorola-6.1_malmo	applied`.
- `out/malmo/boot/boot-manifest.json` lists `boot.img`, `init_boot.img`, `vendor_boot.img`, and `dtbo.img`, all under partition limits.

### 2. Flash Stage 1 to the inactive slot (triage + dry-run first!)
```bash
# 1. Live read-only check on the connected serial (verify product=malmo, effective-unlocked=yes,
#    is-userspace=no, current-slot, and live partition sizes before writing)
python3 tools/triage.py --serial <SERIAL>

# 2. Preview local bundle & exact fastboot commands offline (--dry-run does not touch USB)
python3 tools/flash.py \
  --boot-dir out/malmo/boot \
  --device malmo \
  --serial <SERIAL> \
  --slot b \
  --vbmeta path/to/stock-vbmeta.img \
  --reboot \
  --dry-run

# 3. Flash (runs live fastboot preflight before the first write; does NOT touch userdata or slot a)
python3 tools/flash.py \
  --boot-dir out/malmo/boot \
  --device malmo \
  --serial <SERIAL> \
  --slot b \
  --vbmeta path/to/stock-vbmeta.img \
  --reboot
```

### 3. Connect to the USB CDC ACM recovery shell (`0525:a4a7`)
Wait ~10–15 seconds after reboot. A USB serial device should appear on the host (`/dev/ttyACM0` on Linux, COM port on Windows, VID `0525` PID `a4a7`). Connect with `picocom -b 115200 /dev/ttyACM0` or `screen /dev/ttyACM0 115200` and press Enter.

Run these diagnostic checks inside `headless-initramfs#` and save the output:
```sh
uname -a
cat /proc/cmdline
cat /run/headless-init.log
ls -la /lib/modules /lib/modules/modules.boot
lsmod
ls -la /sys/class/udc /sys/class/typec /sys/class/typec/port0
grep -H '^PARTNAME=' /sys/class/block/*/uevent | grep -E 'userdata|super|boot_|vendor'
ls -la /dev/watchdog* /sys/class/power_supply/* /sys/class/thermal/*
dmesg | grep -Ei 'error|fail|defer|ufs|dwc3|usbpd|wdt|smb5|pstore' | tail -n 80
```

**Stage 1 pass criteria:**
- `cgroup.memory=nokmem` is **absent** from `/proc/cmdline` and `fw_devlink=permissive` is **present**.
- `/lib/modules/modules.boot` exists and `lsmod` shows `ufs_qcom`, `rtc_pm8xxx`, `qpnp_smb5_main`, `usbpd`, `eud`, `dwc3_msm`, `qcom_soc_wdt` loaded.
- `PARTNAME=userdata` and `PARTNAME=super` appear under `/sys/class/block/*/uevent`.
- `/sys/class/udc/4e00000.dwc3` and `/sys/class/typec/port0` exist.

### Stage 1 Troubleshooting Playbooks (Motorola-Specific)

#### Playbook A: `Preflash validation failed` during `fastboot flash`
1. Confirm you are in **bootloader fastboot**, NOT `fastbootd` (`fastboot getvar is-userspace` must be `no`).
2. Confirm `vbmeta_<slot>` was flashed with `--disable-verity --disable-verification` (which `tools/flash.py --vbmeta` does automatically).
3. Check `partition-size:vbmeta_system_a` in your `triage.py` output. AVB verification is disabled at the top-level `vbmeta_<slot>` partition (`--vbmeta`), because AOSP `fastboot` skips flag rewrites on `vbmeta_system` and AOSP `libavb` rejects nonzero flags on chained VBMeta partitions. If you also need to restore/sync the target slot's chained `vbmeta_system_<slot>` image to match stock firmware, pass `--vbmeta-system path/to/stock-vbmeta_system.img` to `tools/flash.py` (which preflights the partition and flashes the stock `vbmeta_system` bytes as-is).
4. Double-check `BOOT_PAGESIZE=4096`, `VENDOR_BOOT_PAGESIZE=4096`, `DTBO_PAGESIZE=4096`, and `OS_VERSION`/`OS_PATCH_LEVEL` against `triage.py --inspect-images` of your stock images.

#### Playbook B: Shell boots, but `/lib/modules/modules.boot` is missing (`no /lib/modules/modules.boot found`)
`devices/malmo/device.env` already sets `VENDOR_RAMDISK_MODE="single-platform"` so `initramfs/build.sh` packs `/lib/modules` directly into the single `type=1 (platform, name="")` fragment matching stock Moto G85 `vendor_boot.img` (rather than Pixel's split `platform` + `dlkm` fragments). If your ABL variant instead expects a separate `dlkm` fragment, switch `VENDOR_RAMDISK_MODE="split"` in `devices/malmo/device.env`, rebuild `initramfs/build.sh malmo`, and re-test.

#### Playbook C: Bootloop or no USB serial (`0525:a4a7`) appears
1. Hold **Volume Down + Power** to re-enter fastboot.
2. Recover stock Android at any time with: `fastboot set_active <stock_slot> && fastboot reboot`.
3. Test `BUILD_MODE=baseline kernel/build.sh malmo` + `SHELL_MODE=1 initramfs/build.sh malmo` to isolate whether an issue comes from `headless.fragment` vs. base kernel/DTB/DTBO.
4. Check if the bootloader rejected `dtbo.img` by temporarily testing with `PREBUILT_DTBO=path/to/stock-dtbo.img` during `kernel/build.sh malmo`.
5. If a kernel panic occurred before USB came up, boot stock Android on the other slot (or check `/sys/fs/pstore` if accessible) to see whether `console-ramoops` captured the panic.
6. Check `devices/malmo/modules.boot`: if any clock, regulator, interconnect, or PHY module needed for `4e00000.dwc3` or `4804000.ufshc` is missing, compare against the full list in `blair.bzl` inside the cloned `kernel-msm` checkout.

---

## Phase 3: Full Debian 13 Rootfs, Wired USB-C Ethernet & Docker

Once Stage 1 (`SHELL_MODE=1`) passes every check:

1. Rebuild boot images with `SHELL_MODE=0` and build the Debian 13 arm64 + Docker rootfs:
   ```bash
   SHELL_MODE=0 initramfs/build.sh malmo
   rootfs/build.sh malmo
   ```
   *(Or trigger GitHub Actions CI `workflow_dispatch` with `device=malmo`, `shell_mode=0`, verify `SHA256SUMS.txt` inside both `boot-bundle-malmo` and `rootfs-malmo`, unpack `headless-phone-boot-malmo.tar.zst` into `out/malmo/boot/`, and decompress `userdata-malmo.simg.zst`! Note: `tools/flash.py` requires a **raw `.ext4`** image whenever injecting `--ssh-key` or `--config`:
   ```bash
   mkdir -p out/malmo/boot out/malmo/rootfs
   tar --zstd -xf boot-bundle-malmo/headless-phone-boot-malmo.tar.zst -C out/malmo/boot/
   zstd -d rootfs-malmo/userdata-malmo.simg.zst -o out/malmo/rootfs/userdata-malmo.simg
   # Convert sparse -> raw ext4 when using --ssh-key / --config (requires android-sdk-libsparse-utils):
   simg2img out/malmo/rootfs/userdata-malmo.simg out/malmo/rootfs/rootfs-malmo.ext4
   ```
   For an unseeded wired-DHCP install with default `pixel`/`headless` credentials, you can flash `out/malmo/rootfs/userdata-malmo.simg` directly without `simg2img`.)*
2. Flash boot images + `userdata` to your test slot (**warning:** `userdata` is shared across A/B slots and this replaces Android's `userdata`; unlike Phase 2, returning to stock Android afterward requires wiping/restoring `userdata` with stock firmware in addition to switching slots):
   ```bash
   python3 tools/flash.py \
     --boot-dir out/malmo/boot \
     --device malmo \
     --slot b \
     --vbmeta path/to/stock-vbmeta.img \
     --userdata out/malmo/rootfs/rootfs-malmo.ext4 \
     --ssh-key ~/.ssh/id_ed25519.pub \
     --reboot
   ```
3. Unplug the host PC cable and plug the Moto G85 into a **USB-C Ethernet adapter or USB-C PD dock with Ethernet**.
   - **USB 2.0 speed note:** `malmo`'s USB-C port is hardware-limited to USB 2.0 High-Speed (`480 Mbps` signaling, ~300–400 Mbps real throughput). This is normal hardware behavior (`maximum-speed = "high-speed"` in Motorola's DTS).
   - If the phone doesn't grab DHCP immediately, plug back into a host PC to open the `/dev/ttyGS0` (`0525:a4a7`) recovery console (`pixel` / `headless`) and inspect `journalctl -u usb-role -u systemd-networkd -b`.
4. SSH into `pixel@malmo-<last6-serial>.local` and verify every subsystem:
   ```bash
   uname -a
   cat /etc/os-release
   df -h /                                    # Verify online resize2fs expanded userdata
   ip -br addr                                # Verify wired USB-C Ethernet (r8152/ax88179/cdc_ncm)
   cat /sys/fs/cgroup/cgroup.controllers      # Must include 'memory' and 'pids'
   sudo docker run --rm hello-world           # Full Docker Engine smoke test
   systemctl status mount-vendor.service      # Verify stock EROFS /vendor mounted RO via dm-linear
   ls -la /vendor /vendor/firmware_mnt 2>&1 || true
   hw-status                                  # Portable non-GS101 hardware report
   ```
5. **Inspect power, charger, display, and watchdog sysfs nodes** (record results for repo updates):
   ```bash
   # Battery / PM7250B charger knobs (note: qpnp-smb5 uses input_suspend, not charge_control_end_threshold)
   ls -la /sys/class/power_supply/battery/ /sys/class/power_supply/usb/
   cat /sys/class/power_supply/battery/status /sys/class/power_supply/battery/capacity

   # USB-C Type-C role switching & PD status
   cat /sys/class/typec/port0/data_role /sys/class/typec/port0/power_role

   # Watchdog (confirm systemd is petting qcom_soc_wdt)
   ls -la /dev/watchdog*
   systemctl show -p RuntimeWatchdogUSec

   # Display / backlight state (check whether OLED stays off or shows splash)
   ls -la /sys/class/drm/ /sys/class/backlight/ /sys/class/graphics/
   ```
   - If `qpnp-smb5` exposes `input_suspend` (0/1) on `/sys/class/power_supply/battery/input_suspend`, note the exact path so `rootfs/overlay/usr/local/sbin/charge-limit` can be extended to support Qualcomm `smb5` charge-cap hysteresis in a follow-up PR!
   - If the OLED splash stays lit on boot (because `msm_drm` is out-of-tree), measure idle power draw and check whether `/sys/class/backlight/*` or `qpnp-amoled-regulator` / `msm_drm` is needed to blank it.

---

## Phase 4: A/B Boot Control (`gpt-ab`), Optional Wi-Fi, & Promotion Gate

### 4a. Verify Qualcomm GPT A/B boot control (`gpt-ab`)
`rootfs/overlay/usr/local/lib/headless_bootctrl.py` already implements Qualcomm's standard `gpt-ab` backend (GPT partition attribute bits 48..55 on `boot_a` / `boot_b`). **Never enable it blindly — verify live GPT flags first:**

1. On the running Moto G85, inspect the GPT attributes of `boot_a` and `boot_b` **read-only** via `headless_bootctrl.inspect()`:
   ```bash
   sudo python3 - <<'PY'
   import json, sys
   sys.path.insert(0, "/usr/local/lib")
   import headless_bootctrl as bc

   print("slot_suffix:", bc.read_slot_suffix())
   print("bootloader :", bc.read_bootloader_version())
   print(json.dumps(bc.inspect("gpt-ab", boot_device="4804000.ufshc"), indent=2))
   PY
   ```
   Verify `valid: true`, and compare the reported `active_slot`, `priority`, `tries_remaining`, and `successful` fields against `fastboot getvar current-slot`, `slot-successful:a`, `slot-successful:b`, `slot-retry-count:a`, and `slot-retry-count:b`! Also check that `bc.read_bootloader_version()` returns the exact `version-bootloader` string from fastboot (non-empty and unambiguous across `/proc/cmdline` and `/proc/bootconfig`).
2. Ensure **both** slots run a hardware-tested stock bootloader version (`version-bootloader` from `fastboot getvar version-bootloader`).
3. Enable `gpt-ab` **on the running phone** first so `mark-boot-ok` actually writes to the live test rootfs (editing `devices/malmo/device.env` on your host alone does NOT update `/etc/headless-phone/bootctrl.conf` on an already-flashed phone!):
   ```bash
   # On the Moto G85 (replace <BOOTLOADER_VERSION> with the exact verified string):
   sudo tee /etc/headless-phone/bootctrl.conf <<'EOF'
   BOOTCTRL_BACKEND="gpt-ab"
   BOOT_DEVICE="4804000.ufshc"
   BOOTCTRL_ALLOW_BOOTLOADERS="<BOOTLOADER_VERSION>"
   EOF
   sudo systemctl restart mark-boot-ok.service
   sudo journalctl -u mark-boot-ok.service --no-pager -n 30
   ```
   Confirm the `mark-boot-ok.service` journal explicitly reports a **real `gpt-ab` write** (NOT `backend=none; no write performed` and NOT a bootloader allowlist refusal).
4. Reboot **3 consecutive times** (`sudo reboot`), confirm `systemctl status mark-boot-ok` succeeds after each boot, then enter fastboot and verify `slot-successful:<slot>: yes` and that `slot-retry-count:<slot>` did NOT decrement toward unbootable.
5. Once live GPT A/B writes are confirmed, commit the matching `BOOTCTRL_BACKEND="gpt-ab"` and `BOOTCTRL_ALLOW_BOOTLOADERS="<BOOTLOADER_VERSION>"` into `devices/malmo/device.env` (and rebuild/retest the rootfs image before finalizing promotion).

### 4b. Optional: Onboard Wi-Fi (`WCN3988` / `qca_cld3_wlan`)
Wired USB-C Ethernet works with zero extra modules. If you also want onboard Wi-Fi:
- `qca_cld3_wlan` + `icnss2` live in Motorola's out-of-tree module repositories (`MotorolaMobilityLLC/motorola-kernel-modules` / Qualcomm `qcacld-3.0`).
- Wireless firmware (`bdwlan*.bin`, `wlanmdsp.mbn`) already lives on the phone's own `modem_<slot>` partition (mounted read-only at `/vendor/firmware_mnt/image` on Android). Remember the project's strict rule: **never commit or redistribute proprietary firmware blobs** — always mount the device's own partition read-only at runtime (extending `mount-vendor` to mount `modem_<slot>` read-only if needed).

### 4c. Hardware-Verification Promotion Gate (`experimental` → `verified`)
This repository enforces an automated gate in [`tools/verify_device_profiles.py`](../../tools/verify_device_profiles.py), [`web/scripts/sync-devices.mjs`](../../web/scripts/sync-devices.mjs), and CI (`.github/workflows/ci.yml` + `.github/workflows/web.yml`): **a device cannot leave `experimental` on the website until real hardware verification is recorded and validated.**

Once **every** item below has passed on a real Moto G85 5G:
1. Create `devices/malmo/hardware-verification.json` (modeled on [`devices/raven/hardware-verification.json`](../raven/hardware-verification.json)):
   ```json
   {
     "schema_version": 1,
     "device": "malmo",
     "verified_on_real_hardware": true,
     "verified_date": "YYYY-MM-DD",
     "verified_by": "<your name / GitHub handle>",
     "hardware_units": "Motorola Moto G85 5G (XT2427-X, <carrier/region SKU>)",
     "kernel_backend": "motorola-6.1",
     "kernel_commit": "e84e985ceaffdd728f2c71e0b551ad3ce13a05ea",
     "is_ab_device": true,
     "boot_header_version": 4,
     "bootctrl_backend": "gpt-ab",
     "bootloader_versions": [
       "<exact fastboot getvar version-bootloader>"
     ],
     "fastboot_product": "malmo",
     "kernel_release": "<exact uname -r>",
     "required_checks": {
       "bootloader_unlocked": true,
       "stage1_initramfs_boot": true,
       "debian_cold_boot_ssh": true,
       "networking_verified": true,
       "usb_recovery_console": true,
       "ab_bootctrl_verified": true,
       "docker_verified": true
     },
     "notes": "Summary of verified hardware behavior, throughput, power/charger/display observations, and any quirks."
   }
   ```
2. Set `DEVICE_VERIFICATION_STATUS="verified"` in [`devices/malmo/device.env`](device.env) (alongside verified `BOOTCTRL_BACKEND="gpt-ab"` and `BOOTCTRL_ALLOW_BOOTLOADERS`).
3. Update the device tables in [`README.md`](../../README.md) and [`docs-site/src/content/docs/getting-started/overview.mdx`](../../docs-site/src/content/docs/getting-started/overview.mdx) and the `statusSummary` in [`web/scripts/sync-devices.mjs`](../../web/scripts/sync-devices.mjs).
4. Run the full verification suite before opening a PR:
   ```bash
   python3 tools/verify_device_profiles.py
   python3 -m unittest discover -s tests -p 'test_*.py' -v
   (cd web && pnpm run sync-devices && pnpm run typecheck && pnpm run test && pnpm run build)
   (cd docs-site && pnpm run check && pnpm run build)
   ```

---

## Agent Quick-Reference Checklist

Copy this checklist into your working notes when bringing up the phone:

- [ ] **Phase 0:** `python3 tools/triage.py --capture-profile --save` in ADB and bootloader fastboot; verified `product=malmo`, `is-userspace=no`, `cid`/`ro.carrier` unlock-eligible; backed up stock firmware.
- [ ] **Phase 0.5:** Enabled OEM Unlocking, formatted unlock data via `python3 tools/triage.py --format-moto-unlock-data live`, obtained key from Motorola Unlock Portal, ran `fastboot oem unlock <KEY>`, verified `securestate: flashing_unlocked` and `effective-unlocked: yes`.
- [ ] **Phase 1:** Reconciled `devices/malmo/device.env` partition sizes, cmdline, bootconfig, and kernel tag against live `build/triage/<serial>/`.
- [ ] **Phase 2:** Built & flashed `SHELL_MODE=1` to inactive slot only (with `--dry-run` first); connected via USB ACM `0525:a4a7`; verified `/proc/cmdline`, `/lib/modules/modules.boot`, UFS `userdata`/`super`, DWC3 UDC, Type-C, watchdog.
- [ ] **Phase 3:** Built & flashed `SHELL_MODE=0` + Debian 13 rootfs; verified SSH over USB-C Ethernet (~300–400 Mbps USB 2.0), online rootfs expansion, Docker CE (`hello-world` + memory cgroup), `mount-vendor` EROFS, `hw-status`, and inspected charger/display/watchdog sysfs.
- [ ] **Phase 4:** Verified `gpt-ab` GPT attributes read-only first, pinned `BOOTCTRL_BACKEND="gpt-ab"` + `BOOTCTRL_ALLOW_BOOTLOADERS`, verified `mark-boot-ok` across 3 cold reboots, committed `devices/malmo/hardware-verification.json`, set `DEVICE_VERIFICATION_STATUS="verified"`, and passed all repo/web/docs checks.
