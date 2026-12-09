# New Device Porting & Feature-Parity Checklist

This playbook defines the **Definition of Done** for adding a new phone to `headless-phone` so every supported device maintains as close to full feature parity as hardware and kernel drivers allow (modeled on Pixel 6 Pro `raven` and Sony Xperia 1 IV `pdx223`).

---

## Stage 1 — Triage, Kernel & Boot Image Profile (`devices/<codename>/`)

- [ ] **Capture factory hardware & bootloader metadata:** Run `python3 tools/triage.py --capture-profile --save` (and `--inspect-images` on stock `boot`/`vendor_boot`/`dtbo`) to generate `device.env.draft`.
- [ ] **Create `devices/<codename>/device.env`:**
  - Set `DEVICE_CODENAME`, `DEVICE_NAME`, `DEVICE_ARCH`, `DEVICE_SOC`, and `FASTBOOT_PRODUCTS` (all SKU product IDs reported by `fastboot getvar product`, e.g. `pdx223 XQ-CT72 XQ-CT54 XQ-CT62`).
  - Pin exact kernel source (`DEVICE_KERNEL_REPO`, `DEVICE_KERNEL_BRANCH`, `DEVICE_KERNEL_COMMIT` for `mainline`; or `KERNEL_BACKEND="grapheneos-6.1|6.18"`).
  - Match exact partition geometry (`BOOT_HEADER_VERSION`, `HAS_INIT_BOOT`, `HAS_VENDOR_BOOT`, `HAS_DTBO`, `*_PARTITION_SIZE`, `*_PAGESIZE`, `*_OFFSET`).
  - Enable `AVB_HASH_FOOTER="1"` if stock ABL requires AVB v1.0 `AVBf` hash footers on boot partitions, and `VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK="1"` when Stage 1 modules are built-in (`=y`).
  - Set `ROOTFS_SIZE` with >= 500 MiB headroom if `EXTRA_ROOTFS_PACKAGES` adds large Debian firmware packages (e.g. `2560M`).
  - Set `BUILD_*_RUNTIME="0"` for GS101-only bionic shims on non-GS101 SoCs.
  - Keep `BOOTCTRL_BACKEND="none"` until A/B slot-success writes (`devinfo` or `gpt-ab`) are explicitly verified on real hardware.
- [ ] **Separate upstreamable vs downstream kernel patches (`devices/<codename>/patches/`):**
  - Keep upstreamable DTS/driver enablement patches (`0001`–`000N`) clean and separate from any final downstream bootloader/hypervisor compatibility patch.
  - Ensure base DTB `qcom,msm-id` / board IDs cover every SKU advertised in `DTBO_DTS_FILES`.
  - Set `REQUIRED_DTB_SYMBOLS` (e.g. `firmware arch_timer tlmm`) whenever the bootloader runs multi-overlay `libufdt` merges, and verify with `fdtoverlay` before flashing.
- [ ] **Kernel fragment (`devices/<codename>/kernel.fragment`):**
  - Compile Stage 1 storage, PMIC, USB-C, and display-off/DRM prerequisites cleanly.
  - Ensure every enabled and disabled (`# CONFIG_... is not set`) fragment symbol passes the CI Kconfig audit.
  - Verify OLED / panel stays powered off from early boot (no lingering bootloader splash).

---

## Stage 2 — Zero-Blob Firmware, Networking & Opt-In Services

- [ ] **Zero proprietary blobs in git:** Stage vendor/modem/bluetooth firmware strictly at runtime in [`rootfs/overlay/usr/local/sbin/mount-vendor`](../rootfs/overlay/usr/local/sbin/mount-vendor):
  - Mount active-slot partitions strictly block-level read-only (`ro=1` verified in sysfs) with `ro,nosuid,nodev,noexec`.
  - Enforce intra-root symlink boundaries and exclusive atomic temp files (`NamedTemporaryFile` + `os.replace`).
  - Invalidate staged caches across A/B slot switches (`.headless-stage-stamp.json`).
  - Use redistributable Debian `non-free-firmware` packages (`EXTRA_ROOTFS_PACKAGES`) where mainline drivers need upstream firmware or fallback BDFs / AudioReach topologies (`QCOM_AUDIOREACH_TPLG`).
- [ ] **Consistent `wlan0` Wi-Fi naming for `cloud-init` / WebUSB:**
  - Flash-time `cloud-init` (`tools/mkconfig.py` and `web/src/config/seed.ts`) configures `wifis: wlan0:`.
  - If the onboard Wi-Fi driver is PCIe or otherwise renamed by systemd predictable naming (`wlp1s0`, etc.), add a targeted `.link` rule in `rootfs/overlay/etc/systemd/network/` pinning the onboard driver to `wlan0` while keeping external USB Wi-Fi adapters on predictable `wlx*` names (`20-usb-wifi-predictable.link`).
- [ ] **Keep power-hungry / opt-in radio daemons disabled by default:**
  - Audit every package added to `EXTRA_ROOTFS_PACKAGES` for systemd units that auto-start optional hardware (e.g. Debian's `rmtfs.service` runs `rmtfs -r -P -s` and boots the cellular modem!).
  - Add such units to `DISABLE_SERVICES` in `device.env` (verified automatically by `rootfs/build.sh` and CI `debugfs` checks), and ship ordering drop-ins under `/etc/systemd/system/<unit>.d/` so explicit opt-in (`systemctl enable --now ...`) starts cleanly after `mount-vendor.service`.

---

## Stage 3 — System Daemons, Permissions, OTA & Telemetry Parity

Verify every shared daemon and runtime helper behaves cleanly on the new device without GS101 assumptions or boot stalls:

| Component | Parity Requirement for New Devices |
|---|---|
| `os-upgrade` + `headless_bootimg.py` | Confirm `/etc/headless-kver` is stamped in `generic.cpio` (so 0-module kernels report non-empty `module_kvers`), `AVB_HASH_FOOTER` is recorded in trusted `/etc/headless-phone/device.conf` so OTA validates AVB hash footers + exact live partition sizes before any write, `parse_boot_image_file()` accepts all boot images, and sysfs reads handle Python 3.13 `-ENODATA` `TypeError`. |
| `brownout-guard` | Confirm battery (`type == Battery`) and charger supplies (`USB`, `USB_PD*`, `Wireless`, OEM `*-usb`/`*-wls` names) are classified accurately and `-ENODATA` reads never crash the loop. |
| `charge-limit` | If hardware charge thresholds aren't exposed by the SoC/PMIC, set `CHARGE_LIMIT_ENABLED="0"` in `device.env` (recorded as a hardware capability in `/etc/headless-phone/device.conf` by `rootfs/build.sh` so user thresholds in `charge-limit.conf` cannot re-enable it) so `charge-limit.service` exits `0` immediately even if battery initialization is late, avoiding any boot stall before `brownout-guard.service`. |
| `power-metrics` | Confirm `power-metrics` and `power-metrics --prometheus` exit `0` even without GS101 ODPM meters, emitting live battery power (`voltage_now * current_now`), charger state, and `/sys/class/thermal/thermal_zone*` readings. |
| `display-off` | Confirm render-only DRM nodes (`EOPNOTSUPP`/`ENOTSUP`) exit `0` so `display-off@card0.service` never fails. |
| `usb-role` + `90-headless-usb-role.rules` | Confirm USB-C host/peripheral switching triggers on `typec`, `udc`, and `usb_role` uevents, exposing `/dev/ttyGS0` gadget console in peripheral mode and USB Ethernet/docks in host mode. |
| `bt-init.service` | Guard device-specific bring-up units with `ConditionPathExists=` so enabling them on another device never crash-loops. |
| Groups & `90-headless-hw-access.rules` | Confirm non-root users (`pixel` in `rootfs/build.sh`, plus `cloud-init` users in `tools/mkconfig.py` and `web/src/config/seed.ts`) receive `sudo,dialout,plugdev,kvm,audio,video,render` and any SoC accelerator nodes (e.g. non-secure `/dev/fastrpc-*`) have safe group permissions while secure nodes stay `0600 root:root`. |
| `packages/btop/` | Confirm `btop` compiles cleanly, hides absent Pixel panels gracefully, detects the SoC name, and reads battery + USB-PD supplies accurately. |

---

## Stage 4 — Unified Hardware CLI Parity (`/usr/local/bin/*`)

Do **not** leave working kernel hardware buried behind raw `sysfs`, `amixer`, or `netlink` commands, and do **not** create device-specific duplicate CLIs when a unified command already exists. Extend the standard CLIs with clean Linux kernel backends while keeping existing GS101 backends untouched:

| CLI | Standard Mainline Linux Backend to Support |
|---|---|
| `hw-status` | Ensure `_collect_generic_status` reports all working portable subsystems (`kvm`, `hwrng`, `wifi`, `ethernet`, `bluetooth`, `nfc`, `gnss`, `drm_gpu`, `v4l2_media`, `audio`, `usb_typec`, `battery`, `wireless_power`, `torch_leds`, `microsd`, `remoteproc_dsp`, `haptics`, `buttons`). |
| `flashlight` | `/sys/class/leds/*:flash` or `*:torch` (`info`, `on`, `off`, `blink` with fail-safe shutoff) + multicolor status LEDs (`rgb:status`). |
| `hw-buttons` | Multi-device evdev across `gpio_keys`, `gpio-keys`, `pmic_pwrkey`, `pmic_resin` (including camera focus/shutter keys when present). |
| `audio-ctl` | Auto-detect ALSA sound card & configure DPCM/codec mixer routes cleanly for `status`, `play`, `tone`, `record`, `loopback-test`, always muting/unrouting on exit. |
| `bt-ctl` | Native Linux `hci0` fallback (`status`, `scan` via kernel Bluetooth MGMT socket `HCI_CHANNEL_CONTROL`, clean `attach` no-op when kernel manages `hci0`). |
| `nfc-ctl` | Native Linux `nfc0` generic netlink (`NETLINK_GENERIC` `"nfc"`) backend for `info` and `poll` when `/dev/st21nfc` is absent. |
| `gnss-ctl` | Native Linux `AF_QIPCRTR` QMI LOC (`service 16`) backend for Qualcomm MPSS GNSS (`status`, `setup`, `nmea`, `fix`) alongside Broadcom BCM47765 on GS101. |
| `wireless-power` | Dynamic `type == Wireless` + `type == Battery` `power_supply` discovery for `status` (reporting `rtx_supported: false` cleanly if reverse TX isn't available). |

Document honestly in `hw-status` and `docs-site/src/content/docs/hardware/overview.mdx` any hardware that is genuinely unavailable due to bootloader limits (e.g. EL1 hypervisor blocking `/dev/kvm`) or missing upstream kernel drivers.

---

## Stage 5 — Turnkey Examples (`examples/`)

- [ ] Test every example under `examples/` on the new device.
- [ ] **`examples/frigate/`:** Confirm `setup.sh` auto-detects missing Edge TPU (`/dev/abrolhos`) and internal ISP (`headless-camera-worker` + `/dev/video7`), switches cleanly to multi-core `--detector cpu` (or `--detector onnx`) + external RTSP cameras (`--no-camera`), skips GS101-only systemd units (`frigate-tpu.service`, `frigate-camera.service`), and produces a valid `config.yml` + running container.

---

## Stage 6 — Flashers, Safety Guardrails, CI & Docs

- [ ] **CLI flasher (`tools/flash.py`):** Verify `boot-manifest.json` `fastboot_products` stays a subset of the trusted `devices/<codename>/device.env`, and test `--dry-run` + real fastboot flashing.
- [ ] **Firmware updater (`tools/update-firmware.py`):** Add any critical OEM calibration/DRM partitions for the new vendor to `FORBIDDEN_PARTITIONS` and ensure non-Pixel profiles fail closed with clear guidance.
- [ ] **WebUSB installer (`web/`):**
  - Run `cd web && pnpm run sync-devices` and verify `src/generated/devices.json` reflects `fastbootProducts`, `avbHashFooter`, `bootHeaderVersion`, `hasVendorBoot`, `hasDtbo`, and `hasInitBoot`.
  - Verify pre-flash header + AVB hash-footer validation rejects mismatched boot sets with zero USB writes, and `CliExport` handles `auto`/`custom`/`skip` `vbmeta` modes accurately.
  - Add/update UI and preflight tests under `web/tests/`.
- [ ] **CI & Releases (`.github/workflows/ci.yml`):**
  - Add `<codename>` to `workflow_dispatch` inputs (and default matrix once live-verified on hardware).
  - Verify Kconfig audit (both enabled and disabled symbols), rootfs `debugfs` spot-checks (`DISABLE_SERVICES`, tool modes), and GPL corresponding source archive packaging.
- [ ] **Documentation:**
  - Add `devices/<codename>/README.md` with patch organization, bootloader requirements, zero-blob staging notes, explicit shared-`userdata` warning, complete first-install command (including `--vbmeta` if required), boot-only update command, and opt-in service notes.
  - Update root `README.md` and `docs-site/` (`index.mdx`, `getting-started/*`, `hardware/overview.mdx`, `porting/*`, `recipes/*`).

---

## Stage 7 — Live Hardware Verification & Review

- [ ] Flash to one A/B slot (keeping the opposite slot's stock boot partitions untouched) and verify clean cold boot (`systemctl --failed` shows `0` failed units).
- [ ] Live-test every applicable CLI (`hw-status`, `flashlight`, `hw-buttons info`, `audio-ctl`, `bt-ctl`, `nfc-ctl`, `wireless-power`, `power-metrics`, `brownout-guard --status`, `charge-limit`) and verify `examples/frigate/` renders and validates cleanly on the device.
- [ ] Run the full automated verification suite (`tests/`, `web/`, `docs-site/`, `ci.yml` YAML + `bash -n`) and send the full diff for independent code review before merging.
