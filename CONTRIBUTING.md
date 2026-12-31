# Contributing to `headless-phone`

Thanks for contributing! This guide covers the pull request workflow for adding new devices (`experimental`), promoting devices or Arch Linux ARM support to `verified`, and running local validation.

For the full engineering contract and 7-stage bring-up requirements, see [`AGENTS.md`](AGENTS.md) and [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md).

## General PR Guidelines

- **Zero proprietary blobs & clean git hygiene:** Never commit proprietary Android `/vendor`, `super`, `modem`, `bluetooth`, or OEM firmware binaries, ELF executables, personal device serial numbers, LAN IP addresses, Wi-Fi passphrases, API tokens, or SSH private keys (including in docs, fixtures, or PR descriptions).
- **Keep all active device families regression-free:** Avoid SoC-specific assumptions in shared code across Tensor GS101 (`raven`), Tensor G5 (`rango`), and mainline Qualcomm (`flame`, `pdx223`).
- **Line endings & executable bits:** Keep LF line endings and executable permissions (`0755` / `100755`) on `*.sh` build scripts and overlay CLIs/daemons under `rootfs/overlay/usr/local/{bin,sbin}/`.
- **Use the PR template:** Fill out the relevant sections in [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) and remove optional sections that do not apply.

---

## Adding a New Device (`experimental`)

New devices — including pre-hardware contributor ports and early bring-up branches — always enter `master` as **`experimental`** until full live hardware verification is complete.

### Required Profile & Repo State

1. **`devices/<codename>/device.env` (fail-closed defaults):**
   - Set `DEVICE_VERIFICATION_STATUS="experimental"`.
   - Keep `BOOTCTRL_BACKEND="none"`, leave bootloader and ABL/XBL allowlists empty (`BOOTCTRL_ALLOW_BOOTLOADERS=""`, `BOOTCTRL_ALLOW_ABL_SHA256=""`, `BOOTCTRL_ALLOW_XBL_SHA256=""`), and omit `BOOTCTRL_ALLOW_SLOT_SWITCH` or set it to `"0"`.
   - Use strict bare `KEY="VALUE"` syntax (validated against Bash sourcing by `tools/verify_device_profiles.py`).
2. **Omit `devices/<codename>/hardware-verification.json`:** Do not commit speculative, partial, or placeholder attestation records.
3. **CI & WebUSB metadata:**
   - Keep the device **out** of default push/PR/release `DEVICES_JSON` matrices in `.github/workflows/ci.yml` (add `<codename>` only under `workflow_dispatch` inputs / the `all` dispatch branch).
   - If adding WebUSB metadata in `web/scripts/sync-devices.mjs` (`DEVICE_METADATA`), never hardcode `verificationStatus` or `distroVerificationStatus` — `sync-devices.mjs` derives them from `device.env` and `hardware-verification.json` — then run `cd web && pnpm run sync-devices`.
   - Any row added to `README.md` or `docs-site/src/content/docs/getting-started/overview.mdx` must use an experimental status label (e.g., `Profile ready` or `Experimental`, never `Verified` or `Verified live`).
4. **Bring-up notes / handoff guide:**
   - For pre-hardware or in-progress ports, add `devices/<codename>/BRINGUP-GUIDE.md` covering exact SKU/codename checks, OEM bootloader unlock prerequisites, safety rules (never re-lock on modified images; preserve the opposite A/B slot; shared `userdata` warning), and step-by-step triage → Stage 1 → Debian bring-up instructions (see the Pre-Hardware Contributor Handoff appendix in [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md)).

### What to Include in the PR Description

- Exact device model, SKU(s), SoC, kernel backend (`mainline`, `grapheneos-6.1`, or `grapheneos-6.18`), and boot header / partition layout.
- Current **compile and boot status** (e.g., kernel/DTB/DTBO `fdtoverlay` build, Stage 1 `SHELL_MODE=1` initramfs, rootfs build, or `tools/flash.py --dry-run` results; note clearly if not yet tested on physical hardware).
- Any bring-up notes, known limitations, or link to `devices/<codename>/BRINGUP-GUIDE.md`.

---

## Promoting `experimental` → `verified` (Device or Arch Linux ARM)

Promotion is machine-enforced fail-closed by `tools/verify_device_profiles.py` (CI across `ci.yml`, `web.yml`, and `docs.yml`) and `web/scripts/sync-devices.mjs`. **Debian 13 is the default OS** and is tracked separately from optional **Arch Linux ARM** support — a Debian test result never counts for Arch.

### 1. Promoting a Device (Debian — Default OS)

Before opening a promotion PR, complete live hardware verification across Stages 1–7 of [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md) (including pushing the experimental branch so Cloudflare Pages builds an HTTPS preview at `https://<branch>.headless-phone-web.pages.dev` for live Chromium WebUSB testing on A/B devices).

In the promotion PR:

1. **Commit `devices/<codename>/hardware-verification.json`:**
   - Bind the exact tested `schema_version` (`1`), `device`, `verified_on_real_hardware: true`, `verified_date` (`YYYY-MM-DD`), `verified_by`, `hardware_units`, `kernel_backend`, pinned `kernel_commit`, `kernel_release`, `is_ab_device`, boot header & partition layout flags (`boot_header_version`, `has_init_boot`, `has_vendor_boot`, `has_vendor_kernel_boot`, `has_dtbo`, `avb_hash_footer`), `bootctrl_backend`, `bootctrl_allow_slot_switch`, `fastboot_product`, tested `bootloader_versions` (plus paired ordered `abl_sha256` / `xbl_sha256` when used), `notes`, and `required_checks`:
     - Core checks: `bootloader_unlocked`, `stage1_initramfs_boot`, `debian_cold_boot_ssh`, `networking_verified`, `usb_recovery_console`, `docker_verified` (all `true`).
     - Stage 7 checks: `same_slot_ota_verified: true`, `webusb_install_verified: true`, `ab_bootctrl_verified` (`true` iff `BOOTCTRL_BACKEND != "none"`), `cross_slot_ota_verified` (`true` iff `BOOTCTRL_ALLOW_SLOT_SWITCH` is enabled).
   - Keep zero personal serial numbers or LAN IPs in the record.
2. **Flip `devices/<codename>/device.env`:**
   - Set `DEVICE_VERIFICATION_STATUS="verified"`.
   - If A/B boot control was separately qualified on hardware, set `BOOTCTRL_BACKEND` (`devinfo`, `gpt-ab`, or `bcb`), exact matching `BOOTCTRL_ALLOW_BOOTLOADERS` (and paired `BOOTCTRL_ALLOW_ABL_SHA256` / `BOOTCTRL_ALLOW_XBL_SHA256` if applicable), and `BOOTCTRL_ALLOW_SLOT_SWITCH` (`"0"` for active-slot only, `"1"` only after live cross-slot OTA + rollback verification).
   - *(Note: Although `tools/verify_device_profiles.py` accepts CLI-only non-A/B records with `webusb_install_verified: false`, `web/scripts/sync-devices.mjs` — enforced by Web Installer CI — currently rejects **any** `verified` non-A/B `IS_AB_DEVICE="0"` profile for both Debian and Arch because WebUSB preflight requires A/B `slot-count === 2`. Keep non-A/B profiles `experimental` until non-A/B WebUSB support or WebUSB catalog exclusion is implemented.)*
3. **Update WebUSB catalog, docs tables, and CI verified matrix:**
   - Update `DEVICE_METADATA` (`statusLabel`, `statusSummary`, workload/camera flags) in `web/scripts/sync-devices.mjs` (never hardcoding `verificationStatus`) and run `cd web && pnpm run sync-devices` to verify the generated `web/src/generated/devices.json` catalog.
   - Update `devices/<codename>/README.md`, `README.md`, `docs/architecture.md`, and `docs-site/src/content/docs/` (especially `getting-started/overview.mdx` status table and relevant hardware/operations/recipe pages), scrubbing all stale experimental caveats.
   - Add `<codename>` to the default verified `DEVICES_JSON` matrix in `.github/workflows/ci.yml`.

### 2. Promoting Arch Linux ARM Support (`ARCH_VERIFICATION_STATUS`)

Devices that list `SUPPORTED_DISTROS="debian arch"` (`debian` must come first) track Arch separately via `ARCH_VERIFICATION_STATUS` (default `"experimental"`).

1. **Test on real hardware on an Arch install:** Repeat the Stage 7 checks on Arch — cold boot (`0` failed systemd units), SSH, seeded NetworkManager Wi-Fi, USB recovery console (`ttyGS0`), Docker, `pacman-init` + `pacman -Syu`, checksummed same-slot kernel flash + `boot-ctl rollback`, and a live browser WebUSB install (plus cross-slot A/B `boot-ctl` update if `BOOTCTRL_ALLOW_SLOT_SWITCH` is enabled; non-A/B `IS_AB_DEVICE="0"` profiles remain `experimental` until WebUSB support or catalog exclusion is implemented).
2. **Add `distros.arch` to `devices/<codename>/hardware-verification.json`:** Include the same attestation fields and `required_checks` as the top-level Debian record (except root-level `schema_version` and `device`) — explicitly binding `verified_on_real_hardware: true`, `verified_date`, `verified_by`, `hardware_units`, `kernel_backend`, `kernel_commit`, `kernel_release`, `is_ab_device`, `boot_header_version`, `has_init_boot`, `has_vendor_boot`, `has_vendor_kernel_boot`, `has_dtbo`, `avb_hash_footer`, `bootctrl_backend`, `bootctrl_allow_slot_switch`, `fastboot_product`, `bootloader_versions` (plus paired `abl_sha256` / `xbl_sha256` if used), and `notes` — replacing `debian_cold_boot_ssh` with `os_cold_boot_ssh` in `required_checks`.
3. **Flip `ARCH_VERIFICATION_STATUS="verified"` in `devices/<codename>/device.env`.**
4. **Update WebUSB catalog, docs tables, and CI notes:**
   - Run `cd web && pnpm run sync-devices` (the WebUSB site displays Arch as verified only when Debian is also verified on that device).
   - Update the Operating Systems and Supported Devices tables in `README.md` and `docs-site/src/content/docs/getting-started/overview.mdx` (validated by `tools/verify_device_profiles.py`).
   - Add `<codename>` to `ARCH_DEVICES_JSON` in `.github/workflows/ci.yml` so verified Arch images, native `.pkg.tar.zst` packages (published to Cloudflare R2), and full GPL/copyleft corresponding source archives (`rootfs-arch-source-<codename>*.tar` + `SOURCES-AND-LICENSES-rootfs-<codename>-arch.txt`) are built and published alongside Debian in GitHub Releases (enforced by `tools/verify_device_profiles.py` and `tests/test_ci_arch_workflow.py`).

### 3. Required Evidence in the Promotion PR Description

Every promotion PR **must** include two clear sections in its description:

- **Proof of gates passed:** Summarize concrete live results from the physical phone — cold-boot time and `systemctl --failed` (`0`), networking/SSH/USB console/charging, Docker, the Stage 4 per-board hardware parity table (working CLI checks, opt-in, absent, or proven unavailable with kernel/firmware evidence), live-deployed applicable `examples/`, checksummed same-slot OTA (`boot-ctl flash` / kernel package install → cold boot → `boot-ctl rollback` → cold boot), A/B `bootctrl` / cross-slot OTA qualification (if enabled), live Chromium WebUSB install over the Cloudflare Pages preview (for A/B devices), and Arch-specific checks (`pacman-init`, `pacman -Syu`, NetworkManager) when promoting Arch.
- **Bring-up fixes & workarounds needed:** Document every kernel patch, DTS/DTBO change, stock firmware ABI/version prerequisite, module-ordering constraint, udev/systemd workaround, or shared helper fix discovered during bring-up so reviewers can verify zero regressions on existing device families.

---

## Local Validation

Run the checks relevant to your change on Linux or WSL2 before opening or updating a PR:

```bash
# 1. Hardware-verification & device profile gate (always run for device, docs, web, or CI changes)
python3 tools/verify_device_profiles.py

# 2. Python unit tests (full suite; or target specific modules such as tests.test_verify_device_profiles)
umask 022 && python3 -m unittest discover -s tests -p 'test_*.py' -v

# 3. WebUSB installer (when touching devices/, web/, or verification status)
(cd web && pnpm run sync-devices && pnpm run typecheck && pnpm run test && pnpm run test:browser && pnpm run build)

# 4. Documentation site (when touching docs-site/ or README.md)
(cd docs-site && pnpm run check && pnpm run build)
```

For the full pre-merge checklist — including `git diff --check`, LF/mode hygiene, shell syntax (`bash -n` / `sh -n`), workflow YAML checks, C++ `btop` tests (`tests/test_btop_pixel.cpp`), and arm64 runtime cross-compiles — see [`AGENTS.md` §6](AGENTS.md#pre-merge-verification-commands).
