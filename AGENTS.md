# AGENTS.md — Contributor & Agent Engineering Guide

This file summarizes the non-negotiable invariants and feature-parity expectations for `headless-phone`. When adding a new device or modifying shared tooling, follow this guide together with [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md).

## Core Invariants

1. **Zero proprietary blob redistribution:** Never commit or package proprietary Android `/vendor`, `super`, `modem`, or `bluetooth` binaries into git or release images. Read factory firmware strictly read-only at runtime via `mount-vendor` (verified block-level `ro=1` + `ro,nosuid,nodev,noexec`), and rely only on redistributable Debian `main` / `non-free-firmware` packages in rootfs builds.
2. **Protect stock partitions & calibration data:** Flashers (`tools/flash.py`, `web/`) and OTA (`os-upgrade`) must never touch `super`, `modem`, `bluetooth`, or OEM calibration/DRM partitions (`ta`, `ltabel`, `modemst1`, `modemst2`, `fsg`, `fsc`, `efs`, `persist`). Never bypass `fastboot_products` allowlists, AVB hash-footer checks, or live partition-size checks.
3. **Keep Pixel (`raven`/`oriole`) and mainline (`pdx223`, ...) regression-free:** Never break GS101-specific paths when adding mainline Linux backends, and never let GS101-only assumptions (e.g., `/dev/abrolhos`, `/dev/lwis-*`, `/sys/class/power_supply/battery`, `google,charger`, `devinfo`, `/dev/ttySAC16`) break or stall boot on non-GS101 targets.
4. **Unified CLI parity over device-specific one-offs:** When a new device brings up a hardware subsystem that already has a CLI under `rootfs/overlay/usr/local/bin/` or `/usr/local/sbin/` (`hw-status`, `flashlight`, `hw-buttons`, `audio-ctl`, `bt-ctl`, `nfc-ctl`, `wireless-power`, `power-metrics`), extend that existing CLI with a clean standard Linux kernel backend instead of forcing users into raw `sysfs` / `amixer` / `netlink` commands.
5. **Portable examples:** Examples under `examples/` (such as `examples/frigate/`) must auto-detect available hardware accelerators and internal cameras, degrading cleanly to standard multi-core CPU/ONNX + external RTSP on devices without Pixel GS101 hardware.
6. **Clean upstreamable vs downstream kernel patches:** For `KERNEL_BACKEND="mainline"` devices, keep upstreamable hardware DTS/driver patches (`0001`–`000N`) cleanly separated from any final downstream bootloader/hypervisor compatibility patch. Always verify DTBs with `fdtget` (`REQUIRED_DTB_SYMBOLS`) and `fdtoverlay` before flashing real hardware.

## Adding a New Device — Required Parity Checklist

Every new device port MUST work through all 7 stages in [`docs/device-parity-checklist.md`](docs/device-parity-checklist.md):

1. **Triage & Profile** (`tools/triage.py`, `devices/<codename>/device.env`, `kernel.fragment`, `modules.boot`, `patches/`)
2. **Boot & Runtime Firmware** (`initramfs/build.sh` `/etc/headless-kver`, `mount-vendor` slot-scoped RO staging, Wi-Fi `wlan0` `.link` naming, `DISABLE_SERVICES` for opt-in daemons)
3. **Daemons, Groups & OTA Parity** (`os-upgrade`, `brownout-guard`, `charge-limit`, `power-metrics`, `display-off`, `usb-role`, `bt-init.service`, `90-headless-hw-access.rules`, `render`/`kvm`/`audio`/`video` groups, `packages/btop/`)
4. **Unified Hardware CLIs** (`hw-status`, `flashlight`, `hw-buttons`, `audio-ctl`, `bt-ctl`, `nfc-ctl`, `wireless-power`)
5. **Examples** (`examples/frigate/` auto-detection + live config test)
6. **Flashers, CI & Docs** (`tools/flash.py`, `web/` sync + pre-flash validation + `cli-export`, `.github/workflows/ci.yml`, `README.md`, `devices/<codename>/README.md`, `docs-site/`)
7. **Live Hardware Verification & Full Test Suites**

## Verification Commands

Run all relevant checks before considering work complete:

```bash
git diff --check
bash -n kernel/build.sh initramfs/build.sh rootfs/build.sh examples/frigate/setup.sh devices/*/device.env
python3 -c 'import yaml; yaml.safe_load(open(".github/workflows/ci.yml"))'
umask 022 && python3 -m unittest discover -s tests
(cd web && pnpm run sync-devices && pnpm run typecheck && pnpm run test && pnpm run build)
(cd docs-site && pnpm run check && pnpm build)
```
