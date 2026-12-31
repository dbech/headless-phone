# headless-phone Web Installer (`web/`)

Browser-based **WebUSB fastboot flasher** and **Raspberry Pi Imager-style setup wizard** for [`dbech/headless-phone`](https://github.com/dbech/headless-phone), hosted on **Cloudflare Pages** at [`headless-phone.funnyhat.club`](https://headless-phone.funnyhat.club/). See the [Web Installer Guide](https://docs.headless-phone.funnyhat.club/getting-started/web-installer/) on [`docs.headless-phone.funnyhat.club`](https://docs.headless-phone.funnyhat.club/) for flashing walkthroughs and full device documentation.

## Features

- **Zero native CLI installs on Chromium desktop browsers** (Chrome, Edge, Brave over HTTPS or `localhost`). Firefox/Safari automatically get **Config & CLI Companion Mode** (download `node.yaml` / NoCloud seed files + copy exact `tools/flash.py` commands).
- **Device profiles synced directly from `devices/*/device.env`** (`scripts/sync-devices.mjs`) so partition sizes, `HAS_INIT_BOOT`, `HAS_VENDOR_BOOT`, `HAS_VENDOR_KERNEL_BOOT`, `HAS_DTBO`, `BOOTCTRL_BACKEND`, and `BOOTCTRL_ALLOW_BOOTLOADERS` never drift.
- **Operating system selection** appears on devices that list multiple options in `SUPPORTED_DISTROS`. Debian 13 uses `userdata-<codename>.simg.zst` and Arch Linux ARM uses `userdata-<codename>-arch.simg.zst`. Both use the same boot bundle. Arch requires separate hardware verification, even on a verified Debian device.
- **Arch first boot** uses NetworkManager for Wi-Fi, access points and static Ethernet. On eligible Arch devices, **More options → Recipes** offers the optional KDE Plasma desktop recipe, and all Debian/Arch devices offer the unofficial arm64 **t3os Agent Host** recipe. Each recipe timer downloads and verifies a pinned source archive after boot. For CLI installs, use the exported NoCloud files to include recipe timers.
- **Constant-memory streaming pipeline (~40–60 MiB peak JS/WASM RAM):**
  - Streams GitHub Release `.tar.zst` and `.simg.zst` through a hardened same-origin Cloudflare Pages Functions proxy (`/api/releases/*`), and auto-resolves pinned source archive SHA-256 digests for Frigate, Kismet and KDE Plasma presets via `/api/archive-sha256/:ref`.
  - Verifies streaming SHA-256 against release `SHA256SUMS.txt` and inner boot bundle `SHA256SUMS.txt` *before* flashing a single byte.
  - Decompresses Zstandard in WASM (`zstd-stream.wasm`, capped at 32 MiB window) directly into a per-session **OPFS** sparse block store (`FileSystemSyncAccessHandle`).
  - Checks the image’s `/etc/headless-phone/distro` before writing. A missing marker identifies a legacy Debian image. An unreadable, malformed or mismatched marker stops the install.
  - Injects `/var/lib/cloud/seed/nocloud/{meta-data,user-data,network-config}` via real upstream `e2fsprogs` `libext2fs` compiled to WebAssembly (`ext4-seed.wasm`), probing `/etc/headless-phone/device` and `/etc/headless-phone/factory-user` (enforcing legacy `<= v0.6.0` `pixel` vs `admin` lockout protection), enforcing `0700`/`0600` `root:root` permissions, full inode/block reclamation, stale `network-config` removal, and read-only re-open byte-for-byte verification.
  - Resplits sparse chunks strictly `<= min(max-download-size, 256 MiB)` with full-partition leading/internal/trailing `DONT_CARE` headers (matching AOSP `libsparse`).
- **Safety & Anti-Rollback Guardrails:**
  - Hard partition allowlist (`vbmeta_{a,b}`, `boot_{a,b}`, `init_boot_{a,b}`, `vendor_boot_{a,b}`, `vendor_kernel_boot_{a,b}`, `dtbo_{a,b}`, `userdata`); hard-refuses `super`, `metadata`, `misc`, `devinfo`, `bootloader`, `radio`, `erase`, `format`, `oem`, `flashing`.
  - Preflight checks `product`, `unlocked`, `is-userspace`, `slot-count`, A/B slot states, and active `version-bootloader` without mutating A/B slot flags; defaults to installing on the verified active slot so installs don't jump onto an unverified inactive slot.
  - Browser-generated 4 KiB empty AVB0 `vbmeta` (`flags = 0x03`, `algorithm_type = 0`, zero proprietary blobs redistributed) flashed to `vbmeta_<slot>` automatically by default — with optional stock `vbmeta.img` flag patching (`flags |= 0x03`) or skip overrides under Image options.

## Local Development

```bash
cd web
pnpm install
pnpm run dev        # Vite frontend (http://localhost:5173)
pnpm run dev:pages  # Full Cloudflare Pages + /api/releases Functions via wrangler (http://localhost:8788)
```

## Verification & Tests

```bash
cd web
pnpm run typecheck
pnpm run test         # Vitest unit tests + real mkfs.ext4 / ext4-seed.wasm / e2fsck -fn integration
pnpm run test:browser # Playwright Chromium OPFS & wizard test
pnpm run build
```

## Rebuilding WebAssembly Modules

`web/src/wasm/ext4-seed.wasm` and `web/src/wasm/zstd-stream.wasm` are built reproducibly from SHA-256-verified upstream `e2fsprogs 1.47.2` and `zstd 1.5.7` sources via `wasi-sdk 25.0` (no Docker or root needed on Linux/WSL):

```bash
bash web/wasm/build-wasm.sh
```

See [`web/wasm/SOURCES-AND-LICENSES.txt`](wasm/SOURCES-AND-LICENSES.txt) and [`web/wasm/WASM-CHECKSUMS.txt`](wasm/WASM-CHECKSUMS.txt) for complete corresponding source URLs, SHA-256 checksums, and LGPL-2.0 / GPL-2.0 / MIT / BSD-3-Clause notices.

## Deploying to Cloudflare Pages

Configure a Cloudflare Pages project connected to `dbech/headless-phone`:

| Setting | Value |
|---|---|
| **Root directory** | `web` |
| **Build command** | `pnpm install --frozen-lockfile && pnpm run build` |
| **Build output directory** | `dist` |
| **Functions directory** | `functions` *(auto-detected inside `web/`)* |
| **Optional secret env var** | `GITHUB_TOKEN` *(read-only public-repo PAT for higher `api.github.com` metadata rate limits; isolated strictly to `/api/releases` and never forwarded to download hosts)* |
