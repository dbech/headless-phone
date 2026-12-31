# AGENTS.md — Contributor & Agent Engineering Guide

This file is the authoritative engineering and bring-up contract for `headless-phone`.

- **Adding a new device or extending hardware support:** Follow this guide together with all 7 stages of [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md).
- **Adding or updating an example project only (on already-verified devices):** Follow the invariants below plus **Stage 5** of [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md) and its applicable WebUSB, docs, cold-reboot, test, and review checks (device unlock, boot-image flashing, and device promotion gates apply to device ports only).
- **Preparing a pre-hardware contributor handoff branch:** Follow the **Pre-Hardware Contributor Handoff Mode** appendix in [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md).
- **Opening a device (`experimental`) or promotion (`experimental` → `verified`) PR:** Follow [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) so the PR description includes compile/boot status or full gate proof plus any bring-up fixes needed.

---

## 1. Mission & Definition of Done

**Booting Debian is Milestone 1, NOT Done.**

When you are pointed at a physical phone to bring up (or an example project to build), work autonomously all the way to completion without stopping at intermediate milestones. Pause **only** for genuinely physical actions or missing user inputs:

- Vendor unlock portal keys/wait periods (e.g., Sony IMEI unlock code, Motorola unlock key / wait period, Xiaomi Mi Unlock).
- Physical button holds (including accepting an on-device bootloader unlock prompt), USB cable replugs, or power cycles when hands-free reboot is unavailable.
- Material product decisions that cannot be inferred from this repo.

A physical device port is **only complete** when all six pillars below are finished and verified:

1. **Cold-boot Debian + Core Services:** Clean cold boot (`systemctl --failed` shows `0` failed units), display powered off from early boot, working charging (PC USB SDP + PD/Qi where hardware supports it), working Wi-Fi + USB-C (dual-role where hardware supports it) + SSH, Docker CE, watchdog, verified same-slot OTA (`boot-ctl flash` / kernel package install + cold boot + `boot-ctl rollback` + cold boot), and `packages/btop/` telemetry. An optional second OS (see [OS Model](#os-model-debian-by-default-arch-linux-arm-optional)) has to pass the same core checks on its own.
2. **Full Hardware Parity (No Detection-Only Stubs):** Complete per-board hardware evidence table covering **every** physical subsystem on the SoC/board — classifying each one as (a) **Working & live-verified** through its canonical `/usr/local/bin/` CLI or concrete operational check, (b) **Working (opt-in disabled by default)**, (c) **Absent from SKU/board hardware**, or (d) **Present but proven unavailable** with exact kernel/firmware/bootloader evidence (never left as "ongoing work").
3. **Working, Live-Deployed Example Projects:** Every applicable example under `examples/` updated to use all working hardware relevant to its workload (e.g., cameras/VPU/TPU for Frigate; radios/GNSS for RF examples — never skip relevant working hardware out of inertia) and **live-verified running on the phone**.
4. **WebUSB Flasher Ready & Live-Verified:** `devices/<codename>/device.env` passes `tools/verify_device_profiles.py` and syncs into `web/src/generated/devices.json`, `DEVICE_METADATA` and workload capability gates are updated, preflight/UI/browser tests are added, `web/` builds cleanly, and a real browser WebUSB install passes on hardware (push the feature branch and test via its live HTTPS **Cloudflare Pages preview build** rather than tunneling a local dev server) before recording `devices/<codename>/hardware-verification.json` and promoting `DEVICE_VERIFICATION_STATUS="verified"` *(note: WebUSB preflight in `web/src/fastboot/preflight.ts` currently requires A/B `slot-count === 2`; non-A/B targets stay CLI-only / `experimental` unless non-A/B WebUSB support is implemented)*.
5. **Repo Docs & Docs Site Updated:** `devices/<codename>/README.md`, `README.md`, `docs/architecture.md`, and every relevant page under `docs-site/src/content/docs/` updated with zero stale caveats, and `docs-site` passes Astro check + build + link validation.
6. **All Tested & Independently Reviewed:** Full Linux/WSL2 test suite (0 skips), C++ `btop` tests, arm64 runtime cross-compiles, `web/` unit + browser tests/build, `docs-site/` check/build, privacy/blob/mode hygiene scan, live cold-boot verification, and independent code review.

### OS Model: Debian by Default, Arch Linux ARM Optional

**Debian 13 (`trixie`) is the default OS on every device.** A profile can also support **Arch Linux ARM** by listing it in `SUPPORTED_DISTROS`. Currently `raven` (Pixel 6 Pro, Arch-verified live on hardware), `flame` (Pixel 4, Arch-verified live on hardware), and `xun` (Redmi Pad SE, experimental) declare Arch support.

- **Shared by both:** the kernel and boot bundle (`kernel/build.sh` + `initramfs/build.sh`), the `/usr/local/bin/*` CLIs, the core daemons, the `admin` user, Docker, `cloud-init` seeding and `boot-ctl`. Never fork the kernel, patches or initramfs per OS.
- **Different on purpose:** let Arch stay Arch. It uses NetworkManager (`nmcli`), `pacman`, `sshd.service` and `zram-generator`; Debian uses `systemd-networkd`/Netplan, `apt` and `ssh.service`. Do not port Debian's network stack or APT setup to Arch.
- **Build:** `rootfs/build.sh --base` / `rootfs/build.sh --distro arch --base` build shared generic base images (`base-rootfs-{debian,arch}.{ext4,simg}`), paired with `packages/build-device-bundle.sh` (`headless-phone-device-pkgs-<device>-<distro>.tar`) for `O(devices + distros)` releases; per-device monolithic local builds (`rootfs/build.sh <device>`, `rootfs/build.sh --distro arch <device>`) also remain supported.
- **Marker:** every image has `/etc/headless-phone/distro` (`debian` or `arch`). Generic base images also carry `/etc/headless-phone/image-kind` (`generic-base`) and `/etc/headless-phone/system-version` (with `/etc/headless-phone/device` omitted until `firstboot-provision` installs `headless-phone-device-<codename>` offline on first boot). `tools/flash.py` and the WebUSB installer read these markers to enforce matching distro/device/version/kernel compatibility and refuse mismatched images. Images without `distro` are older Debian images.
- **Headless by default on both.** Drivers for the display, touchscreen and sensors belong in the device profile (`devices/<codename>/`), so every install has them. A desktop environment is an optional example workload: see [`examples/kde-desktop/`](examples/kde-desktop/).

---

## 2. Core Non-Negotiable Invariants

1. **Zero proprietary blob redistribution (family-accurate runtime mount policy):** Never commit or package proprietary Android `/vendor`, `super`, `modem`, `bluetooth`, or OEM firmware binaries into git or release images. Read factory partitions strictly read-only at runtime via `mount-vendor`:
   - **Pixel `/vendor` (`super/vendor_<slot>` via `dm-linear`):** Verify block-level `ro=1` in sysfs, mount `ro` with AOSP `liblp` SHA-256 verification (with LP metadata slot fallback), and avoid forcing `noexec` where Pixel runtimes (such as `gnssd`) execute binaries from `/vendor`.
   - **Qualcomm / mainline firmware partitions (`modem_<slot>`, `bluetooth_<slot>`):** Mount active-slot partitions strictly block-level `ro=1` + `ro,nosuid,nodev,noexec`, enforce intra-root symlink boundaries, use exclusive atomic temp files (`NamedTemporaryFile` + `os.replace`), and invalidate staged caches across A/B slot switches (`.headless-stage-stamp.json`).
   - Only redistributable Debian `main` / `non-free-firmware` packages belong in rootfs builds.
2. **Protect stock partitions & OEM calibration/DRM data:**
   - **Debian flashers (`tools/flash.py`, `web/`) and boot/OTA (`boot-ctl`):** Must never touch `super`, `modem`/`radio`, `bluetooth`, `metadata`, `misc`, `devinfo` (except validated `mark-boot-ok` / `boot-ctl` slot writes), or OEM calibration/DRM partitions (`ta`, `ltabel`, `ltalabel`, `modemst1`, `modemst2`, `fsg`, `fsc`, `efs`, `efs_backup`, `persist`, `cid`, `utags`, `cust`). Never bypass `fastboot_products` allowlists, AVB hash-footer checks, or live partition-size checks.
   - **Authorized Pixel factory-firmware updater (`tools/update-firmware.py`):** Explicitly restricted to supported Google Pixels using a signature-verified matching factory bundle after reviewing `--dry-run`; intentionally updates `bootloader` (both A/B slots), `radio` (A/B modem partitions), and `super` while strictly refusing `FORBIDDEN_PARTITIONS` (calibration/DRM, `userdata`, `metadata`, `misc`, `devinfo`, `boot*`, `vbmeta*`). Non-Pixel OEMs fail closed and must use their vendor's verified firmware update procedure.
   - **Bootloader & A/B safety:** Never re-lock a bootloader while modified images are flashed. Always keep the opposite A/B slot's stock boot partitions untouched during bring-up (note that `userdata` is shared across A/B slots, so returning to stock Android later requires wiping/restoring `userdata`).
3. **Keep ALL device families regression-free:** Audit all active device families before modifying shared code:
   - **Pixel Tensor GS101** (`raven`, `oriole` — `grapheneos-6.1`, 3-part Header v4)
   - **Pixel Tensor G5** (`rango` — `grapheneos-6.18`, 5-part Header v4 with `init_boot` + `vendor_kernel_boot`)
   - **Mainline Linux / Qualcomm** (`pdx223` — `mainline`, 3-part Header v4 + `AVB_HASH_FOOTER=1` + `gpt-ab` + `QCOM_FIRMWARE_SUBDIR`; `flame` — `mainline`, 2-part Header v2 `boot`+`dtbo` + `AVB_HASH_FOOTER=1` + `gpt-ab` + `QCOM_FIRMWARE_SUBDIR`)
   - Never let SoC-specific assumptions (`/dev/abrolhos`, `/dev/edgetpu-soc`, `/dev/lwis-*`, `/dev/video7`, `google,charger`, `devinfo`, `/dev/ttySAC16`, `/dev/ttyS2`) break or stall boot on other targets.
4. **Real-hardware verification gate (machine-enforced — never claim untested hardware as supported):**
   - Never set `DEVICE_VERIFICATION_STATUS="verified"` in `devices/<codename>/device.env`, never commit a real-hardware `devices/<codename>/hardware-verification.json` record, never add a device to default push/PR/release matrices in `.github/workflows/ci.yml`, and never enable `BOOTCTRL_BACKEND` writes (`devinfo` / `gpt-ab` / `bcb`) until verified live on physical hardware (including a real browser WebUSB install before WebUSB promotion).
   - Both `tools/verify_device_profiles.py` (CI gate across `ci.yml`, `web.yml`, `docs.yml`) and `web/scripts/sync-devices.mjs` fail closed if `DEVICE_METADATA` hardcodes `verificationStatus`, if `hardware-verification.json` is missing/mismatched, if an `experimental` profile enables `BOOTCTRL_BACKEND != "none"`, if `IS_AB_DEVICE="0"` is marked `verified` on the website, or if `README.md` / `docs-site` tables or `ci.yml` default matrices drift from `device.env`. *(Historical pre-gate exemption: `rango` — for `same_slot_ota_verified` and `webusb_install_verified` — which shipped on hardware before the Stage 7 attestation fields existed, remains explicitly grandfathered in `PRE_GATE_GRANDFATHERED_CHECKS` until confirmed live; never add new devices to that exemption list.)*
   - **The gate applies per OS.** `DEVICE_VERIFICATION_STATUS` and the top-level record in `hardware-verification.json` cover Debian only. Arch has its own `ARCH_VERIFICATION_STATUS`, which may only be `verified` once `hardware-verification.json` has a `distros.arch` attestation from tests on an Arch install (`os_cold_boot_ssh`, `same_slot_ota_verified`, `webusb_install_verified` and the other required checks). A Debian result never counts for Arch. `ARCH_DEVICES_JSON` in `ci.yml` may only list Arch-verified devices outside `workflow_dispatch`.
   - Never claim hardware-untested experimental profiles (such as `xun` or pre-hardware contributor branches) as "supported" in user-facing copy, release notes, or example docs.
5. **Functional parity — no detection-only stubs:** Reporting `DETECTED` in `hw-status` or `<tool> status` is **not** feature parity. Every applicable CLI must execute its real hardware operation and pass live testing (and inventory-only peripherals like `/dev/kvm`, `/dev/hwrng`, microSD, or remoteproc DSPs must pass concrete operational checks). If a subsystem is absent from the SKU or genuinely blocked by bootloader EL1 limits / missing upstream kernel drivers, document it with exact evidence.
6. **Consistent helper command names & UX:** Extend existing CLIs under `rootfs/overlay/usr/local/bin/` and `/usr/local/sbin/` rather than leaving users on raw `sysfs`/`amixer`/`netlink` or creating device-specific duplicates (no `sony-bt`, `rango-tpu`, `.py` extensions, or `headless-` prefixes on user-facing commands/services). Only introduce a new CLI when a genuinely new hardware class has no existing tool (e.g., `lm-ctl`, `gxp-ctl`). Every hardware CLI must provide `status`/`info`, `--json` support, clean non-root read-only behavior where safe, honest errors on unsupported hardware, and fail-safe hardware teardown on exit/`SIGINT`/`SIGTERM`.
7. **Upstream-project-first, live-verified examples:** Examples under `examples/` deploy real upstream open-source projects (stock container images or Debian/upstream packages with thin hardware bridges & `setup.sh`) — do **not** build bespoke custom applications. Wire every working hardware capability relevant to the example's workload, deploy and verify the example **live on the phone**, and expose it cleanly in `web/` and `docs-site/src/content/docs/recipes/`. An example may turn a device into something else, such as a desktop or tablet (`examples/kde-desktop/`), but it must be opt-in, leave the headless default alone and offer a way back.
8. **Clean upstreamable vs. downstream kernel patches:** For `KERNEL_BACKEND="mainline"` targets, keep upstreamable hardware DTS/driver patches (`0001`–`000N`) strictly separated from any final downstream bootloader/hypervisor compatibility patch. Verify DTBs with `fdtget` (`REQUIRED_DTB_SYMBOLS`) and `fdtoverlay` before flashing. For Kleaf backends, `grapheneos-6.1` applies legacy top-level `kernel/patches/*.patch` plus optional `kernel/patches/grapheneos-6.1/*.patch`, while newer backends (`grapheneos-6.18`, etc.) apply `kernel/patches/<backend>/*.patch` (`kernel/apply_patches.py` enforces exact single-repo routing).
9. **Managed-path allowlist/denylist & Debian usrmerge discipline:** Every managed file under `rootfs/overlay/` must match `rootfs/build_system_bundle.py`'s `SYSTEM_ALLOWLIST_PREFIXES` (`/usr/local/{bin,sbin,lib}/`, `/etc/headless-phone/`, `/etc/systemd/{system,system.conf.d,network}/`, `/etc/udev/rules.d/`, `/etc/sysctl.d/`, `/etc/tmpfiles.d/`, `/etc/modules-load.d/`, `/etc/modprobe.d/`, `/etc/ssh/sshd_config.d/`, `/etc/cloud/cloud.cfg.d/`) **and** must not collide with `SYSTEM_DENYLIST_EXACT` (`/etc/headless-phone/{charge-limit,brownout-guard,display,update}.conf`, `/etc/headless-phone/{distro,factory-user}`, `/etc/hostname`, `/etc/passwd`, etc.) or `SYSTEM_DENYLIST_PREFIXES` (`/home/`, `/root/`, `/var/lib/{docker,cloud,headless-phone}/`, `/etc/netplan/`, `/etc/NetworkManager/system-connections/`, `/etc/sddm.conf.d/`, `/etc/ssh/ssh_host_`, `/etc/systemd/system/frigate-`, `/etc/systemd/system/headless-frigate-`, `/etc/systemd/system/kde-desktop-`, `/etc/systemd/system/t3os-`, `/etc/sudoers.d/`). Files in `rootfs/arch/overlay/`, `devices/<codename>/overlay/` and `devices/<codename>/arch/overlay/` may lie outside these prefixes, but then they only reach a device with a new rootfs image (or native package), never by legacy OTA bundle. Keep example-managed systemd units and state out of `rootfs/overlay/` (install them via `examples/<name>/setup.sh`). For drop-ins outside the allowlist (e.g., `systemd-logind`), store the file under `/etc/headless-phone/<area>/` and symlink it into `/run/...` via `/etc/tmpfiles.d/`. Always pass `--keep-directory-symlink` to `tar` when extracting archives onto Debian 13 (`/lib -> usr/lib`).
10. **Privacy, security & git hygiene:** Never commit ELF binaries, proprietary firmware, personal device serial numbers, LAN IP addresses, Wi-Fi passphrases, API tokens, or SSH private keys (including in docs or test fixtures). Keep LF line endings, `0755` (`100755` in git) on all overlay CLIs/daemons and `*.sh` build scripts, and scrub temporary Wi-Fi/SSH keys from a physical phone if handing it off.
11. **Arch supply chain & GPL source:**
   - Verify the Arch Linux ARM root tarball against the pinned key `rootfs/arch/keys/alarm-builder.asc` and its fingerprint in `rootfs/arch/build.sh` before extracting it. Never turn off `pacman` signature checks.
   - In local PKGBUILDs, pin every git source to a full commit and give every local file (patches, units) its real SHA-256. `SKIP` is only for commit-pinned git sources.
   - The boot-time `e2fsck` is the static arm64 one that the shared `initramfs/build.sh` packs. Do not add an Arch-specific one.
   - Arch is a rolling release, so links to upstream PKGBUILDs are not corresponding source. Every Arch image built for CI or public GitHub Releases runs `rootfs/arch/collect_arch_sources.py --mode full` (`COLLECT_ARCH_SOURCES=1` — `--target base` for generic `base-rootfs-arch`, or `--device <codename>` for per-device local builds), which strictly classifies libalpm licenses (fail-closed on missing/unparseable licenses), resolves exact-version packaging from `archlinuxarm/PKGBUILDs` (preferred) or upstream Arch GitLab / `sources.archlinux.org`, verifies every upstream source tarball/VCS archive against PKGBUILD checksums (failing closed on any mismatch or missing source), packs deterministic `rootfs-arch-source*.tar` archive(s) under GitHub's 2 GiB limit, and writes `SOURCES-AND-LICENSES-rootfs-arch.txt` (or `SOURCES-AND-LICENSES-rootfs-<device>-arch.txt`). Never publish an Arch image produced with `COLLECT_ARCH_SOURCES=0` (`--mode local-only`). On `v*` release tags, `headless-phone-device-pkgs-<device>-arch.tar` bundles also carry detached GPG `.sig` signatures verified offline via `gpgv --keyring /usr/share/pacman/keyrings/headless-phone.gpg` before `pacman -U`.

---

## 3. Canonical CLI & Daemon Registry

Always extend the existing command for a subsystem instead of inventing a new name.

### User Hardware CLIs (`rootfs/overlay/usr/local/bin/`)

| Command | Subsystem | Functional Parity Bar (Beyond `status`/`info`) | Current Backends on `master` |
|---|---|---|---|
| `hw-status` | Hardware dashboard | Single-command matrix + `--json` covering every subsystem present on the SoC | GS101 (22), Tensor G5 (26), Portable Linux |
| `tpu-ctl` | Edge TPU / NPU | `setup`, `status`, `strip-ssd`, `compile`, `infer`, `detect-ssd`, `serve` (real inference + idle suspend) | Abrolhos (`/dev/abrolhos`), Buenos (`/dev/edgetpu-soc`) |
| `lm-ctl` | On-device NPU LLM | `setup`, `pull`, `run`, `chat`, `bench` (streaming multi-turn on NPU when supported) | Tensor G5 Buenos + LiteRT-LM |
| `gpu-ctl` | GPU compute | `info`, `bench` (GFLOPS + SAXPY verified 0 errors), `run` | Mali-G78 OpenCL, PowerVR DXT OpenCL, Adreno DRM render (`info`) |
| `gxp-ctl` | Vision/Compute DSP | `info`, `probe` (MCU boot + DVFS + clean suspend) | Tensor G5 GXP Ganymede (`/dev/gxp`) |
| `mfc-encode` | HW video encode | Raw NV12 & media encode (H.264/HEVC/AV1/VP8 as supported), verified via `ffprobe`/decode | Exynos MFC V4L2 M2M, WAVE6 `/dev/vpu`, Qualcomm Venus 5.4 V4L2 M2M (VP8) |
| `mfc-decode` | HW video decode | Decode H.264/HEVC/VP8/VP9/AV1 (`--null` / output + PSNR/frame count verified) | Exynos MFC V4L2 M2M, WAVE6 `/dev/vpu`, Qualcomm Venus 5.4 V4L2 M2M |
| `hw-jpeg` | HW JPEG codec | `encode`, `decode`, `benchmark` (or honest report if SoC has no dedicated JPU) | Exynos SMFC (`/dev/video12`) |
| `camera-ctl` | Internal ISP cameras | `setup`, `list-cameras`, `snapshot`, `stream`, `stream-multi`, focus/night controls (each usable lens & supported pair) | GS101 & Tensor G5 Dublin LWIS/APEX HAL |
| `sensors-ctl` | Hardware/hub sensors | `list`, `read`, `stream` (+ `hinge` on foldables) returning real live values | GS101 & Tensor G5 AoC USF (`hall_sensor`) |
| `audio-ctl` | Speakers & mics | `status`, `play`, `tone`, `record`, `loopback-test` with mixer snapshot/restore on exit | Pixel AoC ALSA, Mainline ALSA/AudioReach & QDSP6 (`sdm845`/CS35L36) |
| `haptics-ctl` | LRA vibrator | `info`, `effect`, `buzz` with fail-safe off on teardown | CS40L25A sysfs, CS40L26 `EV_FF` |
| `bt-ctl` | Bluetooth / BLE | `status`, `attach` (no-op if kernel-managed), `scan` finding live BLE/BT devices | Broadcom UART (`/dev/ttySAC16`, `/dev/ttyS2`), native `hci0` MGMT |
| `nfc-ctl` | NFC reader | `info`, `poll` activating live RF discovery with clean `DEV_DOWN` | Bare-metal `/dev/st21nfc` NCI 2.0, ST54J I2C NCI 2.0, Linux `nfc0` generic netlink |
| `uwb-ctl` | Ultra-Wideband | `status`, `calib-info`, `probe` (UCI reset + device info) or live peer mesh (`wpan0` 6LoWPAN) where supported; record any blocked ranging/peer dependency honestly | Qorvo DW3000 (`wpan0` mesh + FiRa status), SLSI U100 (`/dev/uci` UCI `probe`) |
| `gnss-ctl` | GNSS / GPS | `status`, `setup`, `nmea`, `fix` returning live NMEA/receiver telemetry where receiver/modem is active; when an opt-in modem is kept offline by default, document that dependency honestly (offline status proves the gate, not RF reception) | Broadcom BCM47765, Samsung SLSI `gnssif`/`gnssd`, Qualcomm QRTR `QMI_LOC` (service 16) |
| `tof-range` | Laser Time-of-Flight | `status`, `read`, `stream` returning real millimeter distance readings | ST VL53L3 (`stmvl53l1`), VL53L8CX (`/dev/lwis-tof-*`) |
| `flashlight` | Torch & status LEDs | `info`, `on`, `off`, `blink` (+ `rgb` if present) with fail-safe auto-off watchdog | LM3644TT LWIS, `/sys/class/leds/*:{flash,torch}` & `rgb:status` |
| `wireless-power` | Qi wireless RX/TX | `status` (live Qi RX telemetry + honest `rtx_supported` reporting), `rtx on/off` (when hardware has Qi) | `p9221`, `google_wlc`, generic `power_supply` (`type == Wireless`) |
| `display-ctl` | Screen & backlight | `status`, `on`, `off`, `brightness`, `default on\|off` (the screen is off by default everywhere) | Linux backlight, fbdev blanking, DRM KMS via `display-off` |
| `hw-buttons` | Physical buttons | `info`, `watch`, `wait` across all PMIC/GPIO keys (incl. camera shutter/focus) | Multi-device Linux `evdev` |

### System Daemons & Helpers (`rootfs/overlay/usr/local/sbin/`, packaged at `/usr/sbin/` on Debian and `/usr/bin/` on Arch)

`firstboot-provision` (early-boot offline installer running `Before=systemd-udevd.service` to install staged `headless-phone-device-<dev>` + `headless-phone-kernel-<dev>` packages from `/var/lib/headless-phone/firstboot-pkgs/`), `mount-vendor`, `firstboot-setup`, `cloud-init-lite`, `mark-boot-ok`, `boot-ctl` (Debian & Arch boot-partition manager invoked by kernel `.deb`/`.pkg.tar.zst` hooks & manual rollback; replaced legacy pre-v0.7.0 `os-upgrade`), `apt-repo-sync`, `display-off`, `usb-role`, `charge-limit`, `brownout-guard`, `power-metrics`, `sony-qmi-compat` (plus shared libraries under `rootfs/overlay/usr/local/lib/headless_{bionic,bootctrl,bootimg,sysfs,v4l2}.py` and migration helpers under `packages/migrate/{headless-migrate-apt,headless_apt_migrate.py,headless-migrate-pacman,headless_pacman_migrate.py,headless_migrate_common.py}`). Helpers for a single device live in its overlay (`devices/<codename>/overlay/`).

> **New CLI rule:** Only add a new command when no existing CLI covers the hardware class. Use `<subsystem>-ctl` (no `headless-` prefix, no `.py` suffix), accept `--json` cleanly (supporting `--json` both before and after subcommands on new tools), and register it in `docs-site/src/content/docs/hardware/overview.mdx` and this file.

---

## 4. Live Bring-Up Operating Playbook

- **Build environment:** Use local Linux / WSL2 for fast cross-compiles, unit tests, and rootfs iteration, and GitHub Actions CI for heavy release builds. Do not push ad-hoc builds onto unrelated agent machines when local Linux/WSL2 or CI is available. Always compile-test new kernel patches/Kconfig for real — never assume untested DTS/Kconfig compiles cleanly.
- **Kernel choice:** Prefer `KERNEL_BACKEND="mainline"` whenever upstream Linux supports storage, USB, and core peripherals on the SoC; use `grapheneos-6.1` / `grapheneos-6.18` for GrapheneOS-supported Pixels; use vendor/OEM 6.x trees only when mainline lacks basic bring-up.
- **Unlock & stock firmware first:** Check OEM unlock mechanics before attempting `fastboot flashing unlock` (Pixels: direct; Sony: IMEI portal + `fastboot oem unlock 0x<CODE>`; Motorola: CID/carrier eligibility + 5–7 day wait + `oem get_unlock_data`; Xiaomi: Mi Unlock). Verify the phone's stock `super`/`vendor` firmware release matches the kernel's driver ABI (e.g., Pixel 10 QPR2 `17-qpr2-muzel` for PowerVR RGX ABI 41 and AoC) — use `tools/update-firmware.py` on supported Pixels (or the OEM's verified update path on other vendors) when an update is needed.
- **Hands-free early-boot diagnostics:** `SHELL_MODE=1` drops into a USB CDC ACM recovery shell (it has no built-in deadman timer). Pair Stage 1 kernel iteration with `panic=5` / `panic=10`, `pstore` (`console-ramoops-0`), `fastboot oem dmesg`, watchdog-first `modules.boot`, and — where tested on the OEM bootloader — a temporary bring-up deadman mechanism (e.g., Linux `reboot(2)` `LINUX_REBOOT_CMD_RESTART2` with `"bootloader"` or OEM watchdog recovery) so failed boots return to fastboot with logs automatically. During human-assisted fastboot tests, **never** block on long `sleep` commands that delay reading user messages.
- **Get onto Wi-Fi/Ethernet SSH early:** Once Debian boots over USB serial (`ttyGS0`), connect the phone to Wi-Fi or wired Ethernet and use SSH for subsystem bring-up so flaky USB gadget resets never strand you.
- **Live WebUSB verification via Cloudflare Pages preview builds:** Never ask the user to SSH-tunnel a local Vite dev server for live browser WebUSB verification. Instead, push the feature branch (with the new device still `experimental` and `BOOTCTRL_BACKEND="none"`) so Cloudflare Pages automatically publishes an HTTPS branch preview build (`https://<branch>.headless-phone-web.pages.dev`), then load local boot + rootfs bundles in Chromium over HTTPS.
- **Watch for silent hardware traps:**
  - Verify **battery charging** while plugged into a PC (`status == Charging` or positive/controlled USB ICL, not silent drain on SDP).
  - Verify **foldable/tablet lid switches** (`SW_LID`) never suspend the server (`HandleLidSwitch=ignore` via `/etc/headless-phone/logind/90-headless-phone.conf` + `/etc/tmpfiles.d/90-headless-logind.conf`).
  - Verify **module load ordering** (`watchdog` first in Stage 1; USB PHY deferred until after `/vendor` mounts if it needs vendor firmware; on AoC kernels, `aoc_channel_dev` before `aoc_char_dev` — and on Tensor G5 / 6.18, `aoc_alsa_dev` before `aoc_char_dev` as well).
  - Always verify **cold-boot persistence** (never declare success from manually `modprobe`'d modules or hand-started daemons).

---

## 5. Repo Touchpoint Map

When adding or extending support, audit every relevant touchpoint below:

- **New Device Profile:** `devices/<codename>/{device.env,hardware-verification.json,kernel.fragment,modules.boot,patches/,README.md}`, `kernel/VERSIONS.env` (pinned upstream Kleaf/tool revisions) & `kernel/build.sh` (if new backend), `initramfs/build.sh`, `rootfs/build.sh`, `rootfs/overlay/etc/systemd/network/` (onboard `wlan0` `.link`), `rootfs/overlay/usr/local/sbin/mount-vendor`, `rootfs/overlay/usr/local/lib/headless_{bootctrl,bootimg}.py`, `packages/btop/{src/btop_pixel.hpp,patches/,VERSIONS.env,build-deb.sh,build-arch-pkg.sh,update_upstream.py}` + `rootfs/arch/packages/btop/PKGBUILD` + `tests/test_btop_pixel.cpp`, `tools/{triage,flash,update-firmware,verify_device_profiles}.py` (`FORBIDDEN_PARTITIONS`, gate), `.github/workflows/ci.yml`, `tests/`.
- **Device overlay & board variants:** `devices/<codename>/overlay/` (files for one device, in both the Debian and the Arch image), `EXTRA_DTB_FILES` (more DTBs for `kernel/build.sh` to build) and `PANEL_DTBS` (`<name>=<dtb>` pairs that `PANEL=<name> initramfs/build.sh <device>` can pack instead of `DTB_FILES`).
- **Arch Linux ARM support:** `rootfs/arch/{build.sh,setup-rootfs.sh,collect_arch_sources.py,keys/,overlay/,packages/}`, `packages/{_arch_pkg.py,system/build-arch-pkg.sh,device/build-arch-pkg.sh,kernel/build-arch-pkg.sh,migrate/headless-migrate-pacman,migrate/headless_pacman_migrate.py}`, `pacman/build_repo.py`, `apt/publish_r2.py`, `repo-worker/`, `devices/<codename>/arch/{packages.txt,services.txt,overlay/,packages/*/PKGBUILD}`, `SUPPORTED_DISTROS` and `ARCH_VERIFICATION_STATUS` in `device.env`, `tools/{flash,mkconfig}.py` and `web/src/config/seed.ts` (NetworkManager seeds; keep both in step), `web/src/types/{devices,image-selection}.ts`, `tests/test_{arch_rootfs,pacman_repo,boot_ctl}.py`.
- **New Compiled Runtime (`tools/<subsys>/`):** Must be wired across `packages/device/build-deb.sh` (`BUILD_<SUBSYS>_RUNTIME` for Debian), `packages/device/build-arch-pkg.sh` & `rootfs/arch/build.sh` (`BUILD_<SUBSYS>_RUNTIME` for Arch), `rootfs/build_system_bundle.py` (managed-path policy + `<subsys>_stage` & `runtime_specs` for legacy OTA bundles), and `.github/workflows/ci.yml` + `.github/workflows/apt-repo.yml` (changed-file trigger paths + cross-compile/test coverage).
- **WebUSB Installer (`web/`) & Workload Presets:**
  - Device profile & UX metadata: `web/scripts/sync-devices.mjs` (`DEVICE_METADATA` — `statusLabel`, `statusSummary`, USB VID/PID for udev/WinUSB docs, fastboot steps, `defaultSlot`, `cameras`, `supportsFrigate`, `supportsKismet`, `supportsKdeDesktop`; **never** hardcode `verificationStatus` or `distroVerificationStatus` — they are derived exclusively from `DEVICE_VERIFICATION_STATUS` and `ARCH_VERIFICATION_STATUS` in `device.env` + `hardware-verification.json`) → run `python3 tools/verify_device_profiles.py && (cd web && pnpm run sync-devices)` and verify `web/src/generated/devices.json`. *(Note: WebUSB device selection in `web/src/fastboot/client.ts` filters by fastboot USB interface class/subclass/protocol, not catalog VID/PID.)*
  - Workload capability gates (e.g., `examples/frigate/`, `examples/kismet/`, `examples/kde-desktop/`, or new examples): `web/src/types/devices.ts` (`supportsFrigate`, `supportsKismet`, `supportsKdeDesktop`, `supportsFrigatePreset()`, `supportsFrigateInternalCamera()`), `web/src/wasm/ext4-seed.ts` (`probeCapabilities()`), `web/src/workers/image-pipeline.worker.ts` (`requireFrigateCaps`), `web/src/config/{schema,seed,cli-export}.ts` (separate detector capability from internal-camera/encoder capability; update release-version floor guards), `web/src/components/FirstBootSettings.tsx` (workload options & release-version floor hints), `web/src/fastboot/{guardrails,preflight,vbmeta}.ts`, `web/tests/` (Vitest), and `web/e2e/*.spec.ts` (Playwright `test:browser`).
- **Docs & Docs Site:** `devices/<codename>/README.md`, `README.md`, `docs/architecture.md`, `docs-site/astro.config.mjs` (register every new page manually in the sidebar!), and `docs-site/src/content/docs/` (`index.mdx`, `getting-started/{overview,web-installer,cli-flashing,first-boot}.mdx`, `hardware/*.mdx`, `operations/*.mdx`, `porting/*.mdx`, `recipes/*.mdx`). Remember `docs-site/` uses `.mdx` (escape `<` in prose or wrap in backticks so JSX never breaks Astro builds), while repo docs stay plain `.md`. Grep across `README.md`, `docs/`, `docs-site/`, `devices/`, `web/`, and `examples/` for stale caveats (old `BOOTCTRL_BACKEND="none"`, old subsystem counts, old release pins) before finishing!

---

## 6. Required 7-Stage Checklist & Verification Suite

Work through all 7 stages in [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md):

1. **Triage, Unlock, Kernel & Boot Profile**
2. **Zero-Blob Runtime Firmware, Networking, SSH & Opt-In Services**
3. **System Daemons, Permissions, Charging, OTA & Telemetry Parity**
4. **Exhaustive Hardware Inventory & Functional CLI Parity**
5. **Turnkey Example Projects (`examples/`) — Live Deployed & Web-Flasher Wired**
6. **Flashers, Real-Hardware Verification Gate, CI & Complete Docs**
7. **Live Cold-Boot Hardware Verification, Hygiene, Tests, Review & Release**

### Pre-Merge Verification Commands

Run all relevant checks on **Linux / WSL2** with the zero-skip host dependencies installed (`gpg`, `zstd`, `e2fsprogs` (`mkfs.ext4`, `debugfs`), `device-tree-compiler`, `tar`, `g++` / `g++-14`, `python3-yaml`, plus `aarch64-linux-gnu-gcc` when cross-compiling `tools/*/build.sh` workers):

```bash
# 1. Diff whitespace/conflict check, LF line endings & executable bits (100755) on touched files
git diff --check
python3 - <<'PY'
import os, pathlib, subprocess, sys
def _lines(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return [l.strip() for l in p.stdout.splitlines() if l.strip()] if p.returncode == 0 else []
touched = sorted(
    set(_lines(["git", "diff", "--name-only", "origin/master...HEAD"]))
    | set(_lines(["git", "diff", "--name-only", "--cached"]))
    | set(_lines(["git", "diff", "--name-only"]))
    | set(_lines(["git", "ls-files", "--others", "--exclude-standard"]))
)
modes = {}
for line in _lines(["git", "ls-files", "-s"]):
    mode, _, _, path = line.split(None, 3)
    modes[path] = mode
bad = []
for path in touched:
    p = pathlib.Path(path)
    if not p.is_file():
        continue
    is_exec_script = path.startswith(("rootfs/overlay/usr/local/bin/", "rootfs/overlay/usr/local/sbin/")) or path.endswith(".sh")
    if is_exec_script:
        if path in modes and modes[path] != "100755":
            bad.append(f"mode {modes[path]} (expected 100755; run git update-index --chmod=+x): {path}")
        elif path not in modes and os.name == "posix" and not os.access(p, os.X_OK):
            bad.append(f"untracked script not executable (run chmod +x before git add): {path}")
    if path.endswith((".sh", ".py", ".md", ".mdx", ".yml", ".yaml", ".env")) or path.startswith("rootfs/overlay/usr/local/"):
        if b"\r\n" in p.read_bytes():
            bad.append(f"CRLF line endings: {path}")
if bad:
    print("\n".join(bad), file=sys.stderr)
    sys.exit(1)
print(f"mode + LF check OK ({len(touched)} touched file(s))")
PY

# 2. Device profile / hardware-verification gate + shell syntax
python3 tools/verify_device_profiles.py
for f in $(git ls-files '*.sh'); do bash -n "$f"; done
while IFS= read -r f; do
  if [[ "$(head -n 1 "$f")" == *bash* ]]; then
    bash -n "$f"
  fi
done < <(git ls-files 'rootfs/overlay/usr/local/bin/*' 'rootfs/overlay/usr/local/sbin/*')
sh -n initramfs/init
for f in devices/*/device.env; do
  bash -c 'set -euo pipefail; source "$1"' _ "$f"
  bash -c 'set -euo pipefail; source "$1"; source "$2"' _ kernel/VERSIONS.env "$f"
done
bash -c 'set -euo pipefail; source "$1"' _ packages/btop/VERSIONS.env

# 3. YAML syntax across all workflows
python3 -c 'import glob, yaml; [yaml.safe_load(open(p)) for p in glob.glob(".github/workflows/*.yml")]'

# 4. Python compile (all *.py + python3 overlay scripts via shebang) + full unit test suite (0 skips)
mapfile -t py_files < <(git ls-files '*.py')
while IFS= read -r f; do
  if [[ "$(head -n 1 "$f")" == *python3* ]]; then
    py_files+=("$f")
  fi
done < <(git ls-files 'rootfs/overlay/usr/local/bin/*' 'rootfs/overlay/usr/local/sbin/*')
python3 -m py_compile "${py_files[@]}"
python3 tools/run_tests.py --fail-on-skip --timing
# (Serial fallback: umask 022 && python3 -m unittest discover -s tests -p 'test_*.py' -v)

# 5. C++23 btop telemetry tests (when touching packages/btop/ or SoC telemetry)
g++ -std=c++23 -Wall -Wextra -Wpedantic -Werror -O2 tests/test_btop_pixel.cpp -o /tmp/test_btop_pixel && /tmp/test_btop_pixel && rm -f /tmp/test_btop_pixel

# 6. WebUSB installer sync, typecheck, unit tests, Playwright Chromium OPFS tests & build
#    (first-time setup: cd web && pnpm install --frozen-lockfile && pnpm exec playwright install chromium)
(cd web && pnpm run sync-devices && pnpm run typecheck && pnpm run test && pnpm run test:browser && pnpm run build)

# 7. Docs site Astro check, static build & link validation
#    (first-time setup: cd docs-site && pnpm install --frozen-lockfile)
(cd docs-site && pnpm run check && pnpm run build)
```

### Compute-Conscious Iteration & Local Caches

- **Iterate with targeted test modules, run the full parallel suite before pushing:** During inner edit/review loops, run `python3 tools/run_tests.py tests/test_<area>.py` (1–2 s) rather than repeating the full 800+ test suite on every minor edit; run the full `python3 tools/run_tests.py --fail-on-skip` suite before pushing or requesting final review sign-off.
- **Reuse local build caches on Linux / WSL2:** Set `TARBALL_CACHE`, `ALARM_CACHE`, and `WASM_BUILD_DIR` to persistent directories outside temporary worktrees when iterating locally, and offload full arm64 rootfs builds to GitHub Actions `workflow_dispatch` (native `ubuntu-24.04-arm`, ~2 min) instead of running `qemu-aarch64` `mmdebstrap` on x86_64 unless actively debugging rootfs assembly.
- **Batch review fixes:** Group independent review findings into a single fix+verify pass rather than re-running full suites and multi-reviewer rounds per individual nit.

Also cross-compile any modified `tools/*/build.sh` arm64 workers, validate `rootfs/build_system_bundle.py` path policy whenever modifying managed files under `rootfs/overlay/` (`python3 -m unittest tests.test_update`), verify zero ELF binaries / blobs / personal serials / LAN IPs / credentials in the diff, send the full diff for independent code review, and cut a GitHub Release tag after merge when the WebUSB installer needs updated release artifacts.
