# New Device Porting & Feature-Parity Checklist

This playbook defines the **Definition of Done** for adding a new phone to `headless-phone` so every supported device achieves as close to full feature parity as its hardware and kernel drivers allow (modeled on Pixel 6 Pro `raven` / GS101, Pixel 10 Pro Fold `rango` / Tensor G5 `lga`, and Sony Xperia 1 IV `pdx223` / Qualcomm SM8450 mainline).

> **Booting Debian is Milestone 1, NOT Done.** Do not declare a physical device port complete while usable hardware subsystems remain unimplemented, stubbed to `DETECTED` only, untested on cold boot, missing from `web/` or `docs-site/`, or missing live-verified example support.
>
> - **Example-only work on already-verified devices:** Jump to [Stage 5](#stage-5--turnkey-example-projects-examples--live-deployed--web-flasher-wired) and complete its applicable WebUSB, docs, cold-reboot, test, and review checks (skip device unlock, boot-image flashing, and device-promotion gates).
> - **Adding Arch Linux ARM to a device:** Debian 13 is the default OS and comes first. Then follow [Optional Second OS: Arch Linux ARM](#appendix-optional-second-os-arch-linux-arm).
> - **Preparing a branch without physical hardware in hand:** Follow the [Pre-Hardware Contributor Handoff Mode](#appendix-pre-hardware-contributor-handoff-mode) at the end of this document.
> - **Opening an `experimental` device or `experimental` → `verified` promotion PR:** Follow [`CONTRIBUTING.md`](../CONTRIBUTING.md) and [`.github/PULL_REQUEST_TEMPLATE.md`](../.github/PULL_REQUEST_TEMPLATE.md) (including gate proof and any bring-up fixes needed in the PR description).

---

## Stage 1 — Triage, Unlock, Kernel & Boot Image Profile (`devices/<codename>/`)

- [ ] **Check vendor unlock requirements & eligibility before modifying anything:**
  - **Google Pixel:** Standard `fastboot flashing unlock` (after enabling OEM Unlocking in Developer Options).
  - **Sony Xperia:** Retail unlockable SKUs only; requires IMEI-generated 16-char unlock code from Sony Open Devices (`fastboot oem unlock 0x<CODE>`).
  - **Motorola:** Check carrier/`cid` eligibility (carrier-locked SKUs are often permanently ineligible), expect a 5–7 day online check-in wait for OEM Unlocking, and use `fastboot oem get_unlock_data` + Motorola's Unlock Portal.
  - **Xiaomi / Redmi:** Account for Mi Unlock account binding & wait window.
  - **Never** run `fastboot flashing lock` / `fastboot oem lock` while any modified partition image is flashed.
- [ ] **Two-pass hardware triage (`tools/triage.py`):** `tools/triage.py` probes whichever mode(s) are currently attached (it does not reboot between modes) and saves per-serial bundles under `<out>/<serial>/` (default `build/triage/<serial>/`):
  1. **Pass 1 (Stock Android / authorized ADB):** Run `python3 tools/triage.py --capture-profile --save` to capture `getprop`, cmdline, bootconfig, loaded modules, block devices, and sysfs layout into `build/triage/<serial>/triage-summary.json`.
  2. **Pass 2 (Bootloader fastboot + optional stock images):** Run `adb reboot bootloader` (verify `is-userspace: no`, NOT userspace `fastbootd`), then re-run `python3 tools/triage.py --capture-profile --save` (add `--inspect-images <factory-zip-or-dir>` on this pass so stock `ANDROID!`/`VNDRBOOT`/`DTBO`/`AVB0` headers merge directly into `build/triage/<serial>/`; running `--inspect-images` offline with no device attached prints a summary only unless `--save`, `--capture-profile`, or `--out` is also passed, in which case it writes a separate `build/triage/<stem>/` bundle). Pass `--serial` when multiple devices are connected. If ADB and fastboot report different serial strings, they write two separate subdirectories (`build/triage/<adb_serial>/` and `build/triage/<fb_serial>/`) — reconcile both snapshots manually before authoring `device.env`.
- [ ] **Select the right kernel backend:**
  - Prefer `KERNEL_BACKEND="mainline"` whenever upstream Linux supports storage, USB-C, and core peripherals on the SoC.
  - Use `grapheneos-6.1` (Pixels 6–9/10a) or `grapheneos-6.18` (Pixel 10+ Tensor G5) for GrapheneOS-supported Pixels.
  - Only fall back to vendor/OEM 6.x trees when mainline cannot bring up base storage/USB.
- [ ] **Verify stock `/vendor` firmware ABI matches the kernel:** On vendor/GrapheneOS kernels where GPU or DSP drivers enforce strict firmware ABIs (e.g., Tensor G5 PowerVR RGX ABI 41 & AoC requiring matching `17-qpr2-muzel` Dec 2026 QPR2 firmware), inspect the phone's current build/bootloader:
  - **Supported Google Pixels:** Download and signature-verify the matching factory bundle, review `python3 tools/update-firmware.py ... --dry-run`, and update `bootloader` (both A/B slots), `radio`, and `super` cleanly while preserving `FORBIDDEN_PARTITIONS` (`userdata`, `boot*`, `vbmeta*`, `devinfo`, `persist`, `efs`, etc.).
  - **Other OEMs:** `tools/update-firmware.py` intentionally fails closed on non-Pixel devices — use the OEM's own verified firmware update procedure instead.
- [ ] **Create `devices/<codename>/device.env`:**
  - Set `DEVICE_CODENAME`, `DEVICE_NAME`, `DEVICE_ARCH`, `DEVICE_SOC`, `DEVICE_VERIFICATION_STATUS="experimental"` (kept `experimental` until Stage 7 passes on real hardware and `devices/<codename>/hardware-verification.json` is recorded), and `FASTBOOT_PRODUCTS` (all SKU product IDs reported by `fastboot getvar product`, exact-case).
  - Set storage, networking, and cmdline fields: `BOOT_DEVICE` (used by `mark-boot-ok` and recorded in `/etc/headless-phone/device.conf`), `ROOTFS_PARTITION` (`userdata`), `ROOTFS_LABEL` (`headless-root`), `WIFI_MODULE`, and `KERNEL_CMDLINE` (plus `VENDOR_BOOTCONFIG` for Header v4). Note that `WATCHDOG_MODULE` is declarative metadata only — actual Stage-1 watchdog ordering is controlled by placing the watchdog `.ko` first in `devices/<codename>/modules.boot` (or building it `=y`).
  - Configure kernel source: for `mainline`, pin `DEVICE_KERNEL_REPO`, `DEVICE_KERNEL_BRANCH`, `DEVICE_KERNEL_COMMIT` in `device.env`; for Kleaf (`grapheneos-6.1` / `grapheneos-6.18`), pin upstream repo/branch/commit in `kernel/VERSIONS.env` and set `KLEAF_TARGET` and `KLEAF_BUILD_SCRIPT` in `device.env`.
  - Match exact partition geometry (`BOOT_HEADER_VERSION`, `HAS_INIT_BOOT`, `HAS_VENDOR_BOOT`, `HAS_VENDOR_KERNEL_BOOT`, `HAS_DTBO`, `*_PARTITION_SIZE`, `*_PAGESIZE`, `*_OFFSET`).
  - If the same model ships with different display modules (or other parts that need their own DTB), list the extra DTBs in `EXTRA_DTB_FILES` and name each variant in `PANEL_DTBS` (`<name>=<dtb>`). `kernel/build.sh` then builds all of them and `PANEL=<name> initramfs/build.sh <codename>` packs the chosen one. State which variants are tested.
  - Leave `SUPPORTED_DISTROS` unset (Debian only) unless you also build and maintain Arch for this device.
  - Enable `AVB_HASH_FOOTER="1"` if stock ABL requires AVB v1.0 `AVBf` hash footers on boot partitions, and set `VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK="1"` when the stock bootloader expects a single `platform` vendor ramdisk table entry and Stage 1 has no `dlkm` module fragment (all Stage 1 drivers built-in `=y`).
  - Set `ROOTFS_SIZE` with >= 500 MiB headroom if `EXTRA_ROOTFS_PACKAGES` adds large Debian firmware packages (e.g. `2560M`).
  - Explicitly set `BUILD_{TPU,LM,VPU,GXP,CAMERA,GPU,SENSORS,GNSS}_RUNTIME` (`0` for non-applicable Pixel bionic shims; `1` where the SoC implements them).
  - Keep `BOOTCTRL_BACKEND="none"` and `BOOTCTRL_ALLOW_BOOTLOADERS=""` until A/B slot-success writes (`devinfo`, `gpt-ab`, or `bcb`) and anti-rollback behavior are explicitly qualified on real hardware (and keep `BOOTCTRL_ALLOW_SLOT_SWITCH="0"` until cross-slot OTA switching + rollback is verified live).
- [ ] **Keep kernel patches cleanly organized:**
  - **`mainline` (`devices/<codename>/patches/`):** Keep upstreamable DTS/driver patches (`0001`–`000N`) strictly separated from any final downstream bootloader/hypervisor compatibility patch. Ensure base DTB `qcom,msm-id` / `qcom,board-id` cover every SKU in `DTBO_DTS_FILES`. Set `REQUIRED_DTB_SYMBOLS` (e.g. `firmware arch_timer tlmm`) whenever ABL runs multi-overlay `libufdt` merges, and verify with `fdtget` + `fdtoverlay` before flashing.
  - **Kleaf (`kernel/patches/`):** `grapheneos-6.1` applies legacy top-level `kernel/patches/*.patch` plus optional `kernel/patches/grapheneos-6.1/*.patch`; newer backends (`grapheneos-6.18`, etc.) apply `kernel/patches/<backend>/*.patch`. Every patch must route cleanly to a single Git repo via `kernel/apply_patches.py`.
- [ ] **Kernel fragment (`devices/<codename>/kernel.fragment`) & `modules.boot`:**
  - Compile Stage 1 storage, PMIC, USB-C, and display-off/DRM prerequisites cleanly (check ABL uncompressed `Image` size limits such as Tensor G5's 40 MiB cap — disable `CONFIG_DEBUG_INFO_BTF` if needed).
  - Load the hardware watchdog module **first** in `modules.boot` so ABL/DBL's boot watchdog is petted immediately; blacklist Stage-1 crashing/pKVM/vendor-hook modules (`VENDOR_BLACKLIST_MODULES`).
  - Ensure every enabled and disabled (`# CONFIG_... is not set`) symbol passes the CI Kconfig audit.
  - Verify **all** panels (including inner + outer panels on foldables) stay powered off from early boot with no lingering bootloader splash.
- [ ] **Stage 1 boot validation & hands-free diagnostic loop:**
  - Select the Stage 1 build mode conditionally: use `BUILD_MODE=baseline` where an unmodified upstream kernel can boot directly (`raven`/`oriole`), or the minimum bootable `BUILD_MODE=custom` where patches/fragments are mandatory (`pdx223`, `rango`).
  - Choose the bring-up slot from live `fastboot getvar current-slot` and the recovery plan (the opposite inactive slot on A/B devices, keeping the stock slot's boot partitions untouched; use `--slot none` on non-A/B CLI targets). Note that `tools/flash.py --dry-run` validates local files and prints the command plan without touching USB — live `product`, lock, slot, and partition-size preflight runs immediately before the first write on the real invocation. Pass `--vbmeta` on fresh slots where stock AVB verification is still enabled.
  - `SHELL_MODE=1` drops into a USB CDC ACM recovery shell (it does **not** include a built-in deadman timer). Pair it with `panic=5`/`panic=10`, `pstore` (`console-ramoops-0`), `fastboot oem dmesg`, watchdog-first `modules.boot`, and (where tested on the OEM bootloader) a temporary bring-up deadman mechanism (e.g., Linux `reboot(2)` `LINUX_REBOOT_CMD_RESTART2` with `"bootloader"` or OEM watchdog recovery) so failed early boots auto-recover to fastboot without human button presses.
  - During human-assisted fastboot debugging, never block on long `sleep` calls that delay reading user messages.
- [ ] **Record target A/B slot and fallback slot:** Choose the bring-up slot (the opposite inactive slot on A/B devices, leaving the stock slot's boot partitions untouched; `--slot none` on non-A/B CLI targets). Note that `userdata` is shared across A/B slots, so returning to stock Android after flashing Debian requires wiping/restoring `userdata` with a factory image.

---

## Stage 2 — Zero-Blob Runtime Firmware, Networking, SSH & Opt-In Services

- [ ] **Zero proprietary blobs in git (family-accurate mount policy in [`rootfs/overlay/usr/local/sbin/mount-vendor`](../rootfs/overlay/usr/local/sbin/mount-vendor)):**
  - **Pixel `/vendor` (`super/vendor_<slot>` via `dm-linear`):** Verify block-level `ro=1` in sysfs, mount `ro` with AOSP `liblp` SHA-256 verification (with LP metadata slot fallback), and do not impose `noexec` where Pixel runtimes (such as `gnssd`) execute binaries directly from `/vendor`.
  - **Qualcomm / mainline firmware partitions (`modem_<slot>`, `bluetooth_<slot>`):** Mount active-slot-only VFAT partitions strictly block-level `ro=1` + `ro,nosuid,nodev,noexec`, enforce intra-root symlink boundaries, use exclusive atomic temp files (`NamedTemporaryFile` + `os.replace`), invalidate staged caches across A/B slot switches (`.headless-stage-stamp.json`), and purge stale symlinks on mount failure.
  - Defer USB PHY/controller modules that require vendor firmware (e.g., `google-usb-phy` + `dwc3-google`) until after `/vendor` mounts so zero blobs enter initramfs.
  - Enforce critical module load ordering in `VENDOR_MODULES` where required by the kernel (on GS101, `aoc_channel_dev` before `aoc_char_dev`; on Tensor G5 / 6.18, both `aoc_channel_dev` and `aoc_alsa_dev` strictly **before** greedy `aoc_char_dev`).
  - Put files that only one device needs in `devices/<codename>/overlay/` (used for both Debian and Arch), not in `rootfs/overlay/`. If a helper there reads more stock partitions (as `xun-firmware` does with `odm`, `dsp_<slot>` and `persist`), hold it to the same rules: block-level read-only, `ro,nosuid,nodev,noexec`, no journal replay, no links that lead out of the partition.
  - Use redistributable Debian `non-free-firmware` packages (`EXTRA_ROOTFS_PACKAGES`) where mainline drivers need upstream firmware, BDF fallbacks, or AudioReach topologies (`QCOM_AUDIOREACH_TPLG`).
- [ ] **Consistent `wlan0` Wi-Fi naming for `cloud-init` / WebUSB:**
  - Flash-time `cloud-init` (`tools/mkconfig.py` and `web/src/config/seed.ts`) configures `wifis: wlan0:`.
  - If the onboard Wi-Fi driver is renamed by systemd predictable naming (`wlp1s0`, etc.), add a targeted `.link` rule in `rootfs/overlay/etc/systemd/network/` pinning the onboard driver to `wlan0` while keeping external USB Wi-Fi adapters on predictable `wlx*` names (`20-usb-wifi-predictable.link`).
- [ ] **Bring up Wi-Fi or Ethernet SSH early during bring-up:**
  - Connect the phone to the LAN and work over SSH rather than relying solely on USB serial `ttyGS0` (keeping USB serial as recovery fallback).
  - Never commit personal Wi-Fi credentials, LAN IPs, SSH private keys, or device serials.
- [ ] **Keep power-hungry / opt-in radio daemons disabled by default:**
  - Audit **every** package added to `EXTRA_ROOTFS_PACKAGES` for systemd units that auto-start optional hardware (e.g., Debian's `rmtfs.service` runs `rmtfs -r -P -s` and boots the cellular modem!).
  - Add such units to `DISABLE_SERVICES` in `device.env` (verified by `rootfs/build.sh` and CI `debugfs` checks), and ship ordering drop-ins under `/etc/systemd/system/<unit>.d/` so explicit opt-in starts cleanly after `mount-vendor.service`.

---

## Stage 3 — System Daemons, Permissions, Charging, OTA & Telemetry Parity

Verify every shared daemon under `rootfs/overlay/usr/local/sbin/` and system integration behaves cleanly on the new device without SoC-specific assumptions or boot stalls:

| Component | Parity Requirement for New Devices |
|---|---|
| `boot-ctl` + `headless_bootimg.py` + `build_system_bundle.py` | Confirm `/etc/headless-kver` is stamped in `generic.cpio` (so 0-module kernels report non-empty `module_kvers`), `AVB_HASH_FOOTER` & `HAS_VENDOR_KERNEL_BOOT` are recorded in trusted `/etc/headless-phone/device.conf`, `parse_boot_image_file()` validates all boot images (including FDT/AVB footers), every file under `rootfs/overlay/` stays inside `rootfs/build_system_bundle.py`'s `SYSTEM_ALLOWLIST_PREFIXES` and outside `SYSTEM_DENYLIST_EXACT` / `SYSTEM_DENYLIST_PREFIXES` (keep workload-managed units and state in `examples/<name>/setup.sh`, not `rootfs/overlay/`; device overlay files outside the allowlist reach a device only with a new rootfs image or native package), every `BUILD_*_RUNTIME` is wired into native package builders and `rootfs/build_system_bundle.py`, bundle path validation passes (`tests/test_update.py`), and sysfs reads handle Python 3.13 `-ENODATA` `TypeError`. |
| `mark-boot-ok` + `headless_bootctrl.py` | Keep `BOOTCTRL_BACKEND="none"` during bring-up (note: `mark-boot-ok --inspect` exits 0 without reading slot metadata when backend is `none`, and **each reboot decrements the bootloader's A/B slot retry counter** — check `fastboot getvar slot-retry-count:<slot>` / `slot-successful:<slot>` before multi-reboot/OTA cycles and re-run `fastboot --set-active=<debian-slot>` to refresh retries; if the device unexpectedly falls back to stock Android against Debian's `userdata`, **never accept a factory-reset prompt** — reboot straight to fastboot and run `fastboot --set-active=<debian-slot>`). To qualify a bootctrl backend: (1) inspect read-only with `sudo mark-boot-ok --backend <candidate> --inspect` confirming exact struct version/offsets/CRC and preserved trailing TLV records; (2) run a controlled active-slot write + read-back + multi-reboot retry-counter/anti-rollback check before enabling `BOOTCTRL_BACKEND` and pinning `BOOTCTRL_ALLOW_BOOTLOADERS` in `device.env`. Keep `BOOTCTRL_ALLOW_SLOT_SWITCH="0"` unless cross-slot OTA switching + rollback is qualified separately. Verified same-slot devices may retain `BOOTCTRL_BACKEND="none"` when no safe bootctrl path exists. |
| `firstboot-setup` + `cloud-init-lite` | Confirm online `resize2fs` expands `/` cleanly to `userdata` (leaving separate zoned/ZUFS devices untouched), generates unique `<codename>-<serial6>` hostname + SSH host keys + machine-id, and never hits `cloud-init` sysfs `EISDIR` crashes. Always extract rootfs/module tarballs with `tar --keep-directory-symlink` on Debian 13 (`/lib -> usr/lib`). |
| `brownout-guard` | Confirm single and dual batteries (`type == Battery`, `dualbatt`, OEM fuel gauges) and charger supplies (`USB`, `USB_PD*`, `Wireless`, OEM `*-usb`/`*-wls`) are classified accurately and `-ENODATA` reads never crash the loop. |
| `charge-limit` & **live charging** | **Live-verify the phone actually charges** over PC USB (`SDP`), USB-PD, and Qi where supported by the board (do not leave the device silently draining on PC USB — patch `qcom_battmgr` / charger drivers if SDP ICL is missing!). If hardware charge thresholds aren't exposed by the SoC/PMIC, set `CHARGE_LIMIT_ENABLED="0"` in `device.env` (recorded in `/etc/headless-phone/device.conf` so user config cannot re-enable it) so `charge-limit.service` exits `0` immediately without stalling boot. |
| `power-metrics` | Confirm `power-metrics` and `power-metrics --prometheus` exit `0` — emitting ODPM power rails when available (16-rail GS101 / 32-rail Tensor G5) or live battery power (`voltage_now * current_now`), charger state, and `/sys/class/thermal/thermal_zone*` readings otherwise. |
| `display-off` | Confirm all OLED/LCD connectors (including dual panels on foldables) power off via DRM KMS, and render-only DRM nodes (`EOPNOTSUPP`/`ENOTSUP`) exit `0` so `display-off@card*.service` never fails. On a bootloader framebuffer (`simpledrm`) also confirm that the backlight goes dark, not just the picture. If the screen can come back on at runtime, also test `display-ctl on`/`off` and `display-ctl default on` across a reboot. |
| `usb-role` + `90-headless-usb-role.rules` | On devices with USB-C dual-role hardware, confirm host/peripheral switching triggers on `typec`, `udc`, and `usb_role` uevents, exposing `/dev/ttyGS0` gadget console in peripheral mode and USB Ethernet/docks/dongles in host mode. On peripheral-only hardware, verify `/dev/ttyGS0` gadget console brings up cleanly and document host-mode absence honestly. |
| `bt-init.service` | Guard device-specific bring-up units with `ConditionPathExists=` so enabling them on another device never crash-loops. |
| Foldable / tablet lid switches (`logind`) | On devices exposing `SW_LID` (`hall_sensor` / flip cover), verify `/etc/headless-phone/logind/90-headless-phone.conf` (`HandleLidSwitch=ignore`, symlinked into `/run/systemd/logind.conf.d/` via `/etc/tmpfiles.d/90-headless-logind.conf` for OTA allowlist compliance) prevents closing the device from suspending the server. |
| Groups & `90-headless-hw-access.rules` | Confirm non-root users (`admin` in `rootfs/build.sh`, plus `cloud-init` users in `tools/mkconfig.py` and `web/src/config/seed.ts`) receive `sudo,dialout,plugdev,kvm,audio,video,render` and safe accelerator nodes (e.g., `/dev/kvm`, non-secure `/dev/fastrpc-*`, `/dev/dri/renderD*`) have appropriate group permissions while DRM/TEE-secure nodes stay `0600 root:root`. |
| `packages/{system,device,kernel,btop}/` | Confirm native Debian (`.deb`) and Arch (`.pkg.tar.zst`, when `arch` is in `SUPPORTED_DISTROS`) packages build cleanly (`headless-phone-{system,device-<codename>,kernel-<codename>}`), `btop` detects the SoC name, hides absent panels cleanly, reads GPU/TPU (including multi-tier priority utilization strings like `0 40 0`), ODPM watts, cluster thermals, and battery/USB-PD supplies accurately, passes `tests/test_btop_pixel.cpp`, and bumps `BTOP_DEB_VERSION` + `BTOP_ARCH_PKGREL` in `packages/btop/VERSIONS.env` and `pkgrel` in `rootfs/arch/packages/btop/PKGBUILD` when patched. |

---

## Stage 4 — Exhaustive Hardware Inventory & Functional CLI Parity (`/usr/local/bin/*`)

### Mandatory Per-Board Hardware Evidence Table & Anti-Stub Rule

Before moving past Stage 4, build a complete per-board hardware evidence table covering **every physical subsystem on the SoC and board** — both CLI-backed peripherals and inventory-only platform hardware (`kvm`, `hwrng`, `wifi`, `ethernet`, `microsd`, `remoteproc_dsp`, `usb_typec`, `battery`, etc.). Every subsystem must be classified into exactly one of four honest states:

1. **Working & live-verified** — Passed a real operational check via its canonical unified CLI (never a `DETECTED`-only status stub!) or concrete Linux test for inventory-only entries (e.g., `/dev/kvm` ioctl / minimal guest boot, `/dev/hwrng` entropy read, disposable microSD mount/read/write check, remoteproc `running` state + FastRPC probe, live Wi-Fi scan/association, USB-C Ethernet link + throughput).
2. **Working (opt-in disabled by default)** — Live-verified when opted in, kept disabled by default for power/radio hygiene (e.g., cellular MPSS modem via `rmtfs.service`).
3. **Absent from SKU/board hardware** — Silicon is not present on this device model (e.g., no Qi charging coil, no UWB chip, no dedicated JPU block, USB peripheral-only controller).
4. **Present but proven unavailable** — Blocked with exact kernel, firmware, or bootloader evidence (e.g., bootloader drops to EL1 preventing `/dev/kvm`; specific sensor/ISP lacks an upstream driver in the pinned mainline kernel) — documented honestly in `hw-status`, `devices/<codename>/README.md`, and `docs-site/src/content/docs/hardware/overview.mdx`.

Do **not** leave working kernel hardware buried behind raw `sysfs`, `amixer`, or `netlink` commands, do **not** invent device-specific duplicate CLIs, and do **not** declare a subsystem done until its **real action** passes live on hardware:

| CLI | Functional Parity Requirement (Must Work Live, Not Just `status`) |
|---|---|
| `hw-status` | Report every subsystem present on the SoC (and `--json`), including a dedicated SoC matrix when needed or extended `_collect_generic_status` (`kvm`, `hwrng`, `wifi`, `ethernet`, `bluetooth`, `nfc`, `drm_gpu`, `v4l2_media`, `audio`, `usb_typec`, `battery`, `wireless_power`, `torch_leds`, `microsd`, `remoteproc_dsp`, `gnss` when Qualcomm MPSS is present, `haptics`, `buttons`, plus `hinge` if present on the target). |
| `tpu-ctl` | If present: compile INT8 `.tflite` on-device and run real `infer`, `detect-ssd`, and persistent `serve` with idle power suspend. |
| `lm-ctl` | If the NPU supports on-device LLM execution (e.g., LiteRT-LM on Tensor G5): wire `setup`, `pull`, `run`, multi-turn `chat`, and `bench` verified live with 0 firmware crashes. |
| `gpu-ctl` | If GPU OpenCL/compute runtime is available: `info`, verified `bench` (FP32 GFLOPS + SAXPY, 0 verify errors), and custom `.cl` `run`. On mainline render-only GPUs (`/dev/dri/renderD128`), verify render node access and document Mesa/DRM status honestly. |
| `gxp-ctl` | If present (e.g., GXP Aurora): `info` + live `probe` (MCU boot, DVFS ramp, clean idle suspend). |
| `mfc-encode` | If present (V4L2 M2M MFC, WAVE6 `/dev/vpu`, Qualcomm Venus/Iris, etc.): encode real NV12/test streams (H.264/HEVC/AV1 as supported, with periodic IDR + SPS/PPS headers for RTSP streaming) verified by `ffprobe` + decode. |
| `mfc-decode` | If present: decode real H.264/HEVC/VP8/VP9/AV1 streams (`--null` / output + frame/PSNR check). |
| `hw-jpeg` | If dedicated hardware JPEG (`exynos-jpeg` / V4L2 M2M JPEG) is present: `encode`, `decode`, `benchmark`. If absent (e.g., Tensor G5), report honestly with clean exit. |
| `camera-ctl` | If internal cameras are accessible (LWIS/APEX HAL or mainline V4L2/libcamera): `list-cameras` across **every** physical lens (including cover/inner fold cameras), `snapshot`, `stream`, concurrent `stream-multi` (test each usable lens and supported concurrent pair), focus, and night controls. |
| `sensors-ctl` | If sensor hub or IIO/input sensors are present: `list`, `read`, `stream` returning real calibrated live readings (+ `hinge` on foldables). |
| `audio-ctl` | Auto-detect ALSA card & configure DPCM/codec mixer routes cleanly for `status`, `play`, `tone`, `record`, and `loopback-test`, snapshotting and restoring/muting mixer controls on exit/`SIGINT`/`SIGTERM`. |
| `haptics-ctl` | If LRA/vibrator is present: drive `info`, `effect`, `buzz` via sysfs LED or `EV_FF` input force-feedback with fail-safe off on teardown. |
| `bt-ctl` | `status`, `attach` (no-op when kernel manages `hci0`), and live `scan` (via kernel Bluetooth MGMT socket `HCI_CHANNEL_CONTROL` or UART bring-up) discovering nearby BLE/BT devices. |
| `nfc-ctl` | If NFC hardware is present: `info` and live `poll` (bare-metal `/dev/st21nfc` NCI 2.0 or Linux `nfc0` `NETLINK_GENERIC` `"nfc"`) with clean `DEV_DOWN` teardown. |
| `uwb-ctl` | If UWB hardware is present: `status`, `calib-info`, and live verification of supported operations (`uwb-ctl probe` UCI reset + device-info exchange on SLSI U100; `wpan0` 6LoWPAN peer mesh RTT on Qorvo DW3000). Document any unsupported peer/ranging functions and exact dependencies honestly. |
| `gnss-ctl` | `status`, `setup`, `nmea`, `fix` over the device's GNSS backend (current `master` backends: Broadcom `bcm47765`, Samsung SLSI `gnssif`/`gnssd`, and Qualcomm QRTR `QMI_LOC` service 16). Verify live NMEA/receiver telemetry where active; if GNSS depends on an opt-in cellular modem kept offline by default, document that dependency honestly (an offline status proves the gate, not satellite reception). |
| `tof-range` | If a laser Time-of-Flight sensor is present: `status`, `read`, and `stream` returning **real millimeter distance readings** (never stop at chip-ID detection!). |
| `flashlight` | If flash/torch/status LEDs are present: `/sys/class/leds/*:{flash,torch}` or LWIS flash (`info`, `on`, `off`, `blink` with fail-safe shutoff watchdog + `rgb` for multicolor status LEDs). |
| `wireless-power` | If Qi wireless charging hardware is present: dynamic `type == Wireless` + `type == Battery` `power_supply` discovery for live Qi RX `status` (and `rtx on/off` with SOC guard if reverse TX exists; `rtx_supported: false` honestly otherwise). |
| `hw-buttons` | Multi-device `evdev` across `gpio_keys`, `gpio-keys`, `pmic_pwrkey`, `pmic_resin` (including camera focus/shutter keys) verified live with `info`/`watch`/`wait`. |

- [ ] **New compiled runtime wiring (whenever adding `tools/<subsys>/`):** Wire `BUILD_<SUBSYS>_RUNTIME` in `packages/_pkg_common.sh` (`pkg_select_device_runtimes` / `pkg_stage_device_runtimes`, shared by `packages/device/build-deb.sh`, `packages/device/build-arch-pkg.sh`, and `rootfs/arch/build.sh`), `rootfs/build_system_bundle.py` (managed-path policy + legacy OTA bundles), and `.github/workflows/ci.yml` + `.github/workflows/apt-repo.yml` (changed-file triggers + cross-compile checks).

---

## Stage 5 — Turnkey Example Projects (`examples/`) — Live Deployed & Web-Flasher Wired

- [ ] **Update & live-test every applicable existing example under `examples/` on the new device:**
  - Wire **all working hardware relevant to the example's workload** — never skip working hardware out of inertia (e.g., for `examples/frigate/`, if the new phone has working `camera-ctl`, hardware video encode `mfc-encode`, or `tpu-ctl`, wire them in, degrading to `--detector cpu`/`onnx` + `--no-camera` external RTSP **only** when the phone genuinely lacks those backends; for `examples/kismet/`, wire working USB-C OTG Wi-Fi / RTL-SDR, `gnss-ctl`, `flashlight rgb`, and `hw-buttons` where present).
  - `examples/kde-desktop/` is an optional install shape for Arch devices with a working screen. It is not part of the port: keep the device headless by default, and keep the display, touchscreen and sensor drivers in `devices/<codename>/` so they work without the desktop. Set `supportsKdeDesktop` in `web/scripts/sync-devices.mjs` only if the screen works.
  - For internal-camera presets (Frigate currently configures 1 or 2 cameras per instance), live-verify each usable lens and each supported concurrent 2-lens pair individually.
  - **Live deployment is mandatory:** Run `setup.sh` on the physical phone, verify containers/services stay `active` across a cold reboot, and confirm real live output (video streams, detection FPS, Web UI, sensors/radios/GNSS as relevant).
- [ ] **When creating a new example project under `examples/<name>/` (or doing example-only work):**
  - **Deploy an existing upstream open-source project** (stock Docker container or Debian/upstream packages + thin hardware glue & `setup.sh`) — do **not** invent a bespoke custom application.
  - Keep workload-managed systemd units and runtime state inside `examples/<name>/setup.sh` / bootstrap — **not** inside `rootfs/overlay/` (respecting `rootfs/build_system_bundle.py`'s managed-path denylist).
  - Make it **portable across supported devices** (auto-detect available workload-relevant hardware cleanly, avoid hardcoding one phone).
  - **Deploy and verify live end-to-end on the physical device** (systemd units active after cold reboot, Web UI reachable, real hardware output verified).
  - **Wire into the WebUSB installer (`web/`) and docs:**
    - Update capability flags and gates across `web/scripts/sync-devices.mjs`, `web/src/types/devices.ts` (e.g., `supportsFrigate`, `supportsKismet`, `supportsFrigatePreset()`, `supportsFrigateInternalCamera()`), `web/src/wasm/ext4-seed.ts` (`probeCapabilities()`), `web/src/workers/image-pipeline.worker.ts` (`requireFrigateCaps`), `web/src/config/{schema,seed,cli-export}.ts` (separating detector capability from internal-camera/encoder capability and testing both accelerated and external-only provisioning), and `web/src/components/FirstBootSettings.tsx` (workload options & release-version floor hints).
    - Add unit/UI/seed tests in `web/tests/` (Vitest), browser tests in `web/e2e/*.spec.ts` (Playwright `test:browser`), and Python tests in `tests/`. Add a recipe page under `docs-site/src/content/docs/recipes/` and register it in `docs-site/astro.config.mjs` (sidebar), then run the verification suite & independent review.

---

## Stage 6 — Flashers, Real-Hardware Gate, CI & Complete Docs (`tools/`, `web/`, `.github/`, `docs-site/`)

- [ ] **CLI flasher (`tools/flash.py` & `tools/avb_footer.py`):**
  - Verify `boot-manifest.json` `fastboot_products` stays a subset of the trusted `devices/<codename>/device.env`.
  - Verify all boot partitions for the device's layout (3-part, 4-part `init_boot`, 5-part `vendor_kernel_boot`, legacy v2) + AVB hash footers + `--dry-run` (local plan check) + live fastboot preflight & flashing.
- [ ] **Firmware updater (`tools/update-firmware.py`):**
  - Add any critical OEM calibration/DRM/modem partitions for the new vendor to `FORBIDDEN_PARTITIONS`.
  - Ensure unsupported/non-Pixel firmware flows fail closed with clear guidance.
- [ ] **WebUSB installer (`web/`) & Real-Hardware Verification Gate:**
  - Add/update the device entry in `DEVICE_METADATA` inside [`web/scripts/sync-devices.mjs`](../web/scripts/sync-devices.mjs): `statusLabel`, `statusSummary`, `defaultSlot`, `preferDefaultSlot`, `supportsFrigate`, `supportsKismet` (and any other workload flags), `usbVendorId`, `usbProductId` (for udev/WinUSB hints; note WebUSB chooser filtering in `web/src/fastboot/client.ts` matches fastboot interface class/subclass/protocol), `fastbootInterfaceLabel`, `fastbootEntrySteps`, `fastbootReturnHint`, and `cameras` (every supported single and dual lens preset). **Never** hardcode `verificationStatus` in `DEVICE_METADATA` — `sync-devices.mjs` refuses it and derives `verificationStatus` exclusively from `DEVICE_VERIFICATION_STATUS` in `devices/<codename>/device.env` gated by `devices/<codename>/hardware-verification.json`. The same goes for `distroVerificationStatus`, which comes from `ARCH_VERIFICATION_STATUS` for Arch.
  - Update workload capability gates whenever enabling Frigate, Kismet, or another preset on a new SoC: `web/src/types/devices.ts` (`supportsFrigate`, `supportsKismet`, `supportsFrigatePreset()`, `supportsFrigateInternalCamera()`), `web/src/wasm/ext4-seed.ts` (`probeCapabilities()`), `web/src/workers/image-pipeline.worker.ts`, and `web/src/config/seed.ts` (keeping detector capability cleanly separated from camera/encoder capability and testing both accelerated and external-only provisioning).
  - **Real-Hardware Verification Gate (machine-enforced via `tools/verify_device_profiles.py` & `web/scripts/sync-devices.mjs`):** Keep `DEVICE_VERIFICATION_STATUS="experimental"` in `devices/<codename>/device.env` (and omit `hardware-verification.json`) until Stage 7 passes on real hardware (including real browser WebUSB install and same-slot OTA apply+rollback verification)! Only after Stage 7 passes, record `devices/<codename>/hardware-verification.json` (binding exact `kernel_backend`, pinned `kernel_commit`, `is_ab_device`, partition layout, `avb_hash_footer`, `bootctrl_backend`, `bootctrl_allow_slot_switch`, `fastboot_product`, tested `bootloader_versions`, and `required_checks` including `same_slot_ota_verified`, `webusb_install_verified`, and `cross_slot_ota_verified` with zero personal serials/IPs) and promote `DEVICE_VERIFICATION_STATUS="verified"`. Never claim untested profiles (like `xun`) as supported. *(Note: `web/src/fastboot/preflight.ts` and `sync-devices.mjs` enforce A/B `slot-count === 2`; non-A/B `IS_AB_DEVICE="0"` devices stay CLI-only / `experimental` on the website unless non-A/B WebUSB preflight & flashing support is implemented.)*
  - Run `python3 tools/verify_device_profiles.py` and `cd web && pnpm run sync-devices`, and verify `web/src/generated/devices.json` reflects exact partition limits, `fastbootProducts`, `avbHashFooter`, `requiredDtbSymbols`, `bootHeaderVersion`, `hasInitBoot`, `hasVendorBoot`, `hasVendorKernelBoot`, `hasDtbo`, `supportsChargeLimit`, `supportsFrigate`, and `supportsKismet`.
  - Update release-version floor guards and UI placeholder/hint text in `web/src/config/schema.ts`, `web/src/config/seed.ts`, `web/src/config/cli-export.ts`, and `web/src/components/FirstBootSettings.tsx` whenever the new device or example requires a new release tag (e.g., `v0.4.0+`, `v0.5.0+`).
  - Verify pre-flash header, FDT/DTBO, and AVB hash-footer validation rejects mismatched boot sets with zero USB writes, and `CliExport` handles `auto`/`custom`/`skip` `vbmeta` modes accurately.
  - Add/update Vitest unit/UI/seed/preflight tests under `web/tests/` (`pnpm run test`) and Playwright browser tests under `web/e2e/*.spec.ts` (`pnpm run test:browser`).
- [ ] **CI & Releases (`.github/workflows/ci.yml`):**
  - Add `<codename>` to `workflow_dispatch` inputs (and to the default push/PR/release `DEVICES_JSON` matrix **only** once `DEVICE_VERIFICATION_STATUS="verified"` with a valid `hardware-verification.json` — `tools/verify_device_profiles.py` enforces this fail-closed in `ci.yml`, `web.yml`, and `docs.yml`, along with `README.md` and `docs-site` table status agreement).
  - Add any new `tools/<subsys>/` directories to the changed-file build triggers.
  - Verify Kconfig audit (both enabled and disabled symbols), rootfs `debugfs` spot-checks (`DISABLE_SERVICES`, tool modes), `btop` `.deb` build, and GPL corresponding source archive packaging.
- [ ] **Complete Documentation Update & Stale-Claim Audit:**
  - **Repo docs (plain `.md`):**
    - Create/update `devices/<codename>/README.md` (patch organization, stock firmware ABI requirements, bootloader/partition layout, zero-blob staging notes, explicit shared-`userdata` warning, complete first-install command including `--vbmeta`, OTA upgrade + manual boot-only update commands, and opt-in service notes).
    - Update root [`README.md`](../README.md) (Highlights, Supported Devices table, hardware section, licensing if new upstream sources were added).
    - Update [`docs/architecture.md`](architecture.md) (Multi-Device Strategy table and SoC architecture notes).
  - **Hosted Docs Site (`docs-site/src/content/docs/`, Astro Starlight `.mdx` — escape `<` in prose or put inside backticks!, and register any new page in `docs-site/astro.config.mjs` sidebar):**
    - `index.mdx`
    - `getting-started/overview.mdx` (including Zero-Blob section!)
    - `getting-started/web-installer.mdx`
    - `getting-started/cli-flashing.mdx`
    - `getting-started/first-boot.mdx` (including `BOOTCTRL_BACKEND` notes!)
    - `hardware/overview.mdx` (complete verified matrix + unavailable/absent hardware caveats + CLI `--json`/sudo conventions)
    - Subsystem pages as applicable: `hardware/tpu-and-gpu.mdx`, `hardware/video-and-jpeg.mdx`, `hardware/camera.mdx`, `hardware/audio-haptics-sensors.mdx`, `hardware/radios-and-gnss.mdx`
    - Operations pages as applicable: `operations/firmware-and-ab.mdx`, `operations/ota-updates.mdx`, `operations/power-and-brownout.mdx`, `operations/system-services.mdx`
    - Porting & recipes: `porting/adding-new-devices.mdx`, `porting/building-from-source.mdx`, `recipes/*.mdx`
  - **Mandatory stale-claim grep:** Search `README.md`, `docs/`, `docs-site/`, `devices/`, `web/`, and `examples/` for the new codename/SoC and verify **zero** leftover bring-up caveats (stale `BOOTCTRL_BACKEND="none"`, stale "ongoing work", old subsystem counts, or outdated release-tag hints).

---

## Stage 7 — Live Cold-Boot Hardware Verification, Hygiene, Tests, Review & Release

- [ ] **Clean production flash & cold boot on one A/B slot:**
  - Flash the freshly built production boot set + Debian rootfs to the chosen A/B slot (keeping the opposite slot's stock boot partitions untouched).
  - Verify clean cold boot (`systemctl --failed` shows `0` failed units, zero manually loaded modules, zero stray temporary bring-up services or mounts).
  - Verify Wi-Fi + USB-C (`ttyGS0` + host mode if supported) + SSH + Docker CE + live battery charging + display powered off + foldable lid-switch ignore (if applicable).
- [ ] **Live WebUSB browser install test (required before promoting A/B devices out of `experimental`):**
  - Push the feature branch (while the profile is still `experimental` with `BOOTCTRL_BACKEND="none"`) so Cloudflare Pages deploys a live HTTPS preview build (`https://<branch>.headless-phone-web.pages.dev`) — do **not** bottleneck testing on SSH-tunneled local Vite dev servers. Run a real Chromium WebUSB install against the physical phone from that preview build (loading the local boot bundle + `userdata-<codename>.simg.zst`): verify WebUSB discovery, interface claim, read-only preflight, validated flash plan, actual install, cold first boot, and seeded SSH login.
- [ ] **Live Kernel Update (`boot-ctl`) & Boot-Control verification:**
  - **Slot retry-counter check (when `BOOTCTRL_BACKEND="none"`):** Before multi-reboot and kernel update cycles, check `fastboot getvar slot-retry-count:<slot>` / `slot-successful:<slot>` and re-run `fastboot --set-active=<debian-slot>` if retries are low so the bootloader never falls back onto stock Android mid-test. (If it ever does, **never** accept an Android factory-reset prompt — return to fastboot and `--set-active=<debian-slot>`.)
  - **Same-slot flash & rollback acceptance (required for all devices, including `BOOTCTRL_BACKEND="none"`):** Install a versioned + metapackage kernel `.deb` (or run `sudo boot-ctl flash --boot-dir ... --slot-policy same-slot`), cold-reboot into the updated kernel, verify `sudo boot-ctl status` and `0` failed units, then run `sudo boot-ctl rollback --reboot` and verify the restored boot set cold-boots cleanly while leaving the opposite stock slot untouched.
  - **Boot-control qualification (only when enabling `BOOTCTRL_BACKEND != "none"`):** Complete `sudo mark-boot-ok --backend <candidate> --inspect`, controlled active-slot write (`sudo mark-boot-ok --backend <candidate> --allow-bootloaders <BOOTLOADER>`) + read-back, and multi-reboot retry-counter/anti-rollback check before enabling in `device.env` (and qualify `inactive-ab` cross-slot switching separately before ever setting `BOOTCTRL_ALLOW_SLOT_SWITCH="1"`).
- [ ] **Live functional verification of every hardware item & example:**
  - Run `hw-status --json` and complete every row of the Stage 4 per-board hardware evidence table (functional CLI tests + operational checks for inventory-only peripherals like `/dev/kvm`, `/dev/hwrng`, microSD, remoteprocs) plus `power-metrics --prometheus`, `brownout-guard --status`, and `charge-limit`.
  - Verify every applicable example under `examples/` runs live on the phone and survives a cold reboot.
- [ ] **Privacy, binary & permissions hygiene scan:**
  - Confirm `0` ELF binaries, `0` proprietary blobs, `0` personal device serials, `0` LAN IPs, `0` Wi-Fi passphrases/tokens/private SSH keys in the git diff.
  - Confirm LF line endings and `100755` executable mode on every touched/added script under `rootfs/overlay/usr/local/{bin,sbin}/` and `*.sh` build scripts (via the touched-file check in `AGENTS.md` §6).
  - If handing the physical phone off to someone else, clear temporary personal SSH keys (`~/.ssh/authorized_keys`) and personal Wi-Fi configs from the phone and provide the clean login block.
- [ ] **Full automated verification suite & promotion gate:**
  - Once live hardware verification passes, record `devices/<codename>/hardware-verification.json` (zero personal serials/IPs), promote `DEVICE_VERIFICATION_STATUS="verified"` in `devices/<codename>/device.env`, and document proof of all passed gates plus any bring-up fixes in the promotion PR per [`CONTRIBUTING.md`](../CONTRIBUTING.md).
  - Run every check in `AGENTS.md` Section 6 on Linux/WSL2 with zero-skip host tools installed (`gpg`, `zstd`, `e2fsprogs`, `tar`, `g++`/`g++-14`, `python3-yaml`, `aarch64-linux-gnu-gcc`), including `python3 tools/verify_device_profiles.py`, full `unittest` (0 skips), `tests/test_btop_pixel.cpp`, arm64 `tools/*/build.sh` cross-compiles, `web` (`sync-devices`, `typecheck`, `test`, `test:browser`, `build`), and `docs-site` (`check`, `build`).
- [ ] **Independent code review, merge & release verification:**
  - Send the full diff for independent code review, fix every actionable finding, re-verify modified paths live on hardware, and merge with all CI checks green.
  - **Post-merge release check:** When cutting a GitHub Release tag (`vX.Y.Z`) so `headless-phone.funnyhat.club` publishes the new device or workload preset, verify the tag matches release-floor hints in `web/src/config/schema.ts` & `FirstBootSettings.tsx`, and confirm the WebUSB installer discovers and retrieves the published boot + rootfs assets with verified `SHA256SUMS.txt`.

---

## Appendix: Optional Second OS (Arch Linux ARM)

Arch Linux ARM shares the kernel, boot bundle, CLIs, core daemons, `admin` user, Docker, Pixel pure-Bionic workers (`BUILD_*_RUNTIME`), `packages/btop/` telemetry (`INSTALL_BTOP=1`), and `boot-ctl` with Debian. Only the rootfs differs, and Arch keeps its own tools: NetworkManager, `pacman`, `zram-generator`. Currently `raven` and `flame` are Arch-verified live on hardware, while `xun` declares experimental Arch support.

- [ ] **Enable it in `devices/<codename>/device.env`:** `SUPPORTED_DISTROS="debian arch"` and `ARCH_VERIFICATION_STATUS="experimental"`.
- [ ] **Add only what the device needs in `devices/<codename>/arch/`** (every part is optional):
  - `packages.txt` and `services.txt` — more Arch packages, and units to enable.
  - `overlay/` — files for Arch on this device, such as NetworkManager settings.
  - `packages/<name>/PKGBUILD` — software that Arch Linux ARM does not package.
  - Files that Debian needs too go in `devices/<codename>/overlay/`.
- [ ] **Host compiler requirements:** `rootfs/arch/build.sh` compiles Pixel pure-Bionic workers (`BUILD_*_RUNTIME`, enabled by default on `gs101`/`lga`) on the build host (requires `gcc` on `aarch64` or `aarch64-linux-gnu-gcc` on `x86_64`) and builds `headless-btop` inside the Arch chroot when `INSTALL_BTOP=1` (default). Keep `BOOTCTRL_BACKEND=none` forced on unverified Arch images until Arch passes its own hardware checks.
- [ ] **Build it with the unchanged boot bundle:** `rootfs/build.sh --distro arch <codename>` writes to `out/<codename>/rootfs-arch/`. Do not make a separate kernel or initramfs. The static arm64 `e2fsck` comes from the shared `initramfs/build.sh`.
- [ ] **Supply chain:** the root tarball must verify against the pinned `rootfs/arch/keys/alarm-builder.asc`. PKGBUILDs pin git sources to a full commit and list the real SHA-256 of every local file.
- [ ] **Test on hardware, on an Arch install.** Debian results do not count. Repeat the Stage 7 checks: cold boot with 0 failed units, SSH, Wi-Fi through a seeded NetworkManager profile, USB recovery console, Docker, native kernel package install / `boot-ctl flash` plus `boot-ctl rollback`, and a browser WebUSB install. Also check `pacman-init.service` and `sudo pacman -Syu`.
- [ ] **Record and promote:** add a `distros.arch` object to `hardware-verification.json` binding the exact build and hardware fields (`verified_on_real_hardware`, `verified_date`, `verified_by`, `hardware_units`, `kernel_backend`, `kernel_commit`, `kernel_release`, `is_ab_device`, `boot_header_version`, `has_init_boot`, `has_vendor_boot`, `has_vendor_kernel_boot`, `has_dtbo`, `avb_hash_footer`, `bootctrl_backend`, `bootctrl_allow_slot_switch`, `fastboot_product`, `bootloader_versions`, `notes`, and `required_checks`: `bootloader_unlocked`, `stage1_initramfs_boot`, `os_cold_boot_ssh`, `networking_verified`, `usb_recovery_console`, `docker_verified`, `same_slot_ota_verified`, `webusb_install_verified`, `ab_bootctrl_verified`, `cross_slot_ota_verified`). Then set `ARCH_VERIFICATION_STATUS="verified"`. `tools/verify_device_profiles.py` and `web/scripts/sync-devices.mjs` enforce this. The website shows Arch as verified only if Debian is verified on that device too.
- [ ] **Complete corresponding source & CI/Release wiring:** `rootfs/arch/build.sh` runs `collect_arch_sources.py --mode full` (`COLLECT_ARCH_SOURCES=1`) by default to resolve, checksum-verify, and archive the exact-version corresponding source for every locally built, copyleft-licensed, and custom/unrecognized-license package into `rootfs-arch-source-<codename>*.tar` (< 2 GiB per asset) alongside `SOURCES-AND-LICENSES-rootfs-<codename>-arch.txt`. Once `ARCH_VERIFICATION_STATUS="verified"` is recorded, add `<codename>` to `ARCH_DEVICES_JSON` in `.github/workflows/ci.yml` so CI builds and publishes the Arch rootfs, native `.pkg.tar.zst` packages (to Cloudflare R2), and corresponding source archive(s) in GitHub Releases.

---

## Appendix: Pre-Hardware Contributor Handoff Mode

When preparing a branch for a contributor whose physical device is **not** attached yet (modeled on contributor handoff branch `origin/feat/moto-g85-support` for `malmo`):

1. **Prepare everything verifiable offline:** `devices/<codename>/{device.env,kernel.fragment,modules.boot,patches/,dtbo-*.dts}` (if mainline), `mount-vendor` staging logic, `wlan0` `.link` rules, `packages/btop/` SoC name, `tools/update-firmware.py` `FORBIDDEN_PARTITIONS`, `web/` experimental metadata (`pnpm run sync-devices`), CI `workflow_dispatch` option, and full unit tests.
2. **Run a real build if the toolchain is available:** Compile the real kernel, DTBs, DTBO `fdtoverlay` merge, and Stage 1 `SHELL_MODE=1` initramfs (`tools/flash.py --dry-run`) before handing off — real builds catch `-Werror`, `DTC_FLAGS`, and DTB probe-order blockers before the contributor touches hardware.
3. **Fail closed on safety & verification status:**
   - Keep `DEVICE_VERIFICATION_STATUS="experimental"` in `devices/<codename>/device.env` (omit `hardware-verification.json`, and never hardcode `verificationStatus` in `web/scripts/sync-devices.mjs`).
   - Keep `BOOTCTRL_BACKEND="none"` and `BOOTCTRL_ALLOW_BOOTLOADERS=""` in `device.env`.
   - Keep the device **out** of default CI push/PR/release matrices in `.github/workflows/ci.yml` and pass `python3 tools/verify_device_profiles.py`.
4. **Write `devices/<codename>/BRINGUP-GUIDE.md` for both human contributors and AI agents:**
   - Exact SKU/codename warning so the wrong variant is never flashed.
   - Explicit OEM bootloader unlock prerequisites & non-negotiable safety rules (never re-lock on modified images; keep one stock A/B slot untouched; document that `--userdata` overwrites shared Android `userdata`).
   - Step-by-step Phase 0 (two-pass triage & backup) → Stage 1 (`SHELL_MODE=1` recovery shell boot) → Debian boot → full hardware parity, pointing the contributor's agent straight to [`AGENTS.md`](../AGENTS.md) and Stages 1–7 of this checklist to finish every subsystem, example, WebUSB verification & promotion, docs update, and review.
