## Summary

<!-- Briefly describe the problem and the solution. Avoid personal serials, LAN IPs, passphrases, or tokens. -->

## Verification

<!-- List local commands run and observed results (e.g., `python3 tools/verify_device_profiles.py`, unit tests, `web/`, `docs-site/`). -->

- [ ] `python3 tools/verify_device_profiles.py`
- [ ] Relevant unit tests (`python3 -m unittest ...`)
- [ ] `web/` checks (`pnpm run sync-devices && pnpm run typecheck && pnpm run test && pnpm run test:browser && pnpm run build`, if applicable)
- [ ] `docs-site/` checks (`pnpm run check && pnpm run build`, if applicable)
- [ ] Hygiene checked: no proprietary blobs, ELF binaries, personal serial numbers, LAN IPs, or secrets; LF line endings and executable bits on scripts

---

<!-- Optional: keep the matching device section below and remove the others. -->

### Adding an `experimental` Device *(optional)*

- **Device / SKU / SoC / Kernel backend:**
- **Compile & boot status:** <!-- e.g., kernel/DTB/DTBO build, Stage 1 SHELL_MODE=1 initramfs, rootfs build, flash.py --dry-run, or untested offline handoff -->
- **Bring-up notes / guide:** <!-- link to `devices/<codename>/BRINGUP-GUIDE.md` or summarize key notes/limitations -->

- [ ] `DEVICE_VERIFICATION_STATUS="experimental"` and `BOOTCTRL_BACKEND="none"` (empty bootloader and ABL/XBL allowlists, with `BOOTCTRL_ALLOW_SLOT_SWITCH` omitted or `"0"`) in `devices/<codename>/device.env`
- [ ] `devices/<codename>/hardware-verification.json` omitted
- [ ] Excluded from default push/PR/release matrices in `.github/workflows/ci.yml` (`workflow_dispatch` only)
- [ ] Docs tables / `web/scripts/sync-devices.mjs` keep the device labeled experimental (never hardcoding `verificationStatus`)

### Promoting `experimental` → `verified` *(optional — Debian device or Arch Linux ARM)*

- **Target:** <!-- `<codename>` (Debian default OS) and/or `<codename>` (Arch Linux ARM via `ARCH_VERIFICATION_STATUS`) -->
- **Proof of gates passed:**
  - **Cold boot & core services:** <!-- cold boot result, `systemctl --failed` = 0, networking/SSH, USB `ttyGS0`, charging, display off, Docker; plus `pacman-init`/`pacman -Syu`/NetworkManager for Arch -->
  - **Hardware parity & examples:** <!-- `hw-status` summary, key CLI checks / unavailable-hardware evidence, live-deployed `examples/` -->
  - **OTA & bootctrl:** <!-- checksummed same-slot `os-upgrade apply` → cold boot → `rollback` → cold boot; plus active-slot `mark-boot-ok` / cross-slot OTA if enabled -->
  - **WebUSB install (A/B devices):** <!-- live Chromium WebUSB install over HTTPS Cloudflare Pages preview + cold boot -->
- **Bring-up fixes & workarounds needed:**
  <!-- Summarize kernel patches, DTS/DTBO edits, stock firmware ABI requirements, module ordering, udev/service workarounds, or shared code fixes required during bring-up -->

- [ ] `devices/<codename>/hardware-verification.json` committed (top-level for Debian; `distros.arch` for Arch) with zero personal serials/IPs
- [ ] `DEVICE_VERIFICATION_STATUS="verified"` (and/or `ARCH_VERIFICATION_STATUS="verified"`) updated in `devices/<codename>/device.env`
- [ ] `web/scripts/sync-devices.mjs` updated (if needed) and `web/` checks (`pnpm run sync-devices`, `typecheck`, `test`, `test:browser`, `build`) passing
- [ ] `README.md` and `docs-site/` tables/pages updated with zero stale experimental caveats; for Debian promotions, add `<codename>` to `DEVICES_JSON` in `.github/workflows/ci.yml` (Arch promotions keep `ARCH_DEVICES_JSON='[]'` and manual `workflow_dispatch` builds pending corresponding-source packaging)
