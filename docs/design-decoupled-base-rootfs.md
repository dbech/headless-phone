# Design: Decoupling Generic Base Rootfs Images from Per-Device Packages

> **Status:** Approved Engineering Design — Option B, Firmware Option 1 (bake into base), Arch `.pkg.tar.zst.sig` + `gpgv` on `v*` releases
> **Scope:** CI build pipeline, rootfs builders (Debian, Arch, and future distros), native packages, early first-boot provisioning, `tools/flash.py`, WebUSB (`ext4-seed.wasm` + Pages API), GPL corresponding-source packaging, and Cloudflare R2 package repositories.

---

## 1. Problem & Scaling Motivation

Today (`v0.8.0`), every `(device, distro)` pair builds, verifies, compresses, collects full GPL corresponding sources for, and uploads a standalone `userdata-<device>[-<distro>].simg.zst` image. That scales multiplicatively as **$O(D \times S)$** for $D$ devices and $S$ distros:

- **~98% of each rootfs is identical across devices** (base OS, `headless-phone-system`, `btop`, Docker CE, cloud-init, networking, SSH).
- **Per-device deltas are tiny and already packaged** in `packages/`:
  1. `headless-phone-device-<device>` (~50 KiB – 3 MiB): `/etc/headless-phone/{device,device.conf,bootctrl.conf,vendor.conf}`, `/usr/lib/modprobe.d/90-headless-vendor-fw.conf`, `devices/<dev>/overlay/*`, and compiled pure-bionic accelerator workers/shims (`/usr/lib/headless-phone/{tpu,lm,vpu,gxp,camera,gpu,sensors,gnss}/`).
  2. `headless-phone-kernel-<device>` + versioned `headless-phone-kernel-<device>-<kver>` (~25–75 MiB): `/usr/lib/modules/<kver>/*` and `/usr/lib/headless-phone/boot/<kver>/*`.
  3. `AUDIOREACH_TPLG_BUILD` (currently `xun` only: ~20 KiB compiled `SM6225-Xun-tplg.bin`).
  4. `EXTRA_ROOTFS_PACKAGES` (Debian) / `devices/<dev>/arch/{packages.txt,packages/*/PKGBUILD}` (Arch):
     - **Pixel (`raven`, `oriole`, `rango`):** zero extra Debian packages; `libnl` + `wpan-tools` (~60 KiB) on Arch.
     - **Qualcomm mainline (`pdx223`, `flame`, `xun`):** all three share the exact same Debian set (`firmware-qcom-soc`, `firmware-atheros`, `firmware-mediatek`, `wireless-regdb`, `protection-domain-mapper`, `qrtr-tools`, `bluez`, `rmtfs`, `tqftpserv`, `libqmi-utils`, `i2c-tools`) and nearly identical Arch sets (`linux-firmware-{qcom,atheros,mediatek}`, `libqmi`, `i2c-tools`, plus local `headless-qcom-userspace`).
- **Today's cost at $D=10, S=2$ (and worse at $S=3$):**
  - 20 full OS bootstraps (`mmdebstrap` / `pacman -Syu`), 20 full GPL source archives (~25–35 GiB), and 20 full `userdata-*.simg.zst` assets (~14 GiB) per release.
  - On release tags (`ci.yml`), `rootfs` and `rootfs-arch` wait 30–82 min behind `kernel` before even starting `mmdebstrap` / `collect_arch_sources.py`, pushing release wall-clock time to ~160–185 min.
  - Adding a 3rd distro multiplies every existing device's build time and release storage again.

**Goal:** Collapse base OS builds, GPL rootfs source archival, and full-rootfs release storage from **$O(D \times S)$** to **$O(D + S)$**, while preserving **100% offline first-boot reliability**, **zero proprietary blob redistribution**, **existing APT/Pacman OTA (`boot-ctl`) semantics**, and **full backward compatibility** with `v0.1.0`–`v0.8.x` releases.

---

## 2. Architectural Options Evaluated

| Dimension | Today (`O(D × S)`) | Option A: CI Thin Composition | **Option B (Recommended): Generic Base Rootfs + Flash-Time Staged Device Payload + Offline Early-Boot Install** |
|---|---|---|---|
| **Full OS bootstraps (`mmdebstrap`/`pacman`)** | $D \times S$ | $S$ | **$S$** |
| **Rootfs GPL source archives** | $D \times S$ (~30 GiB @ 10×2) | $S$ (~3 GiB) | **$S$ (~3 GiB)** |
| **Full rootfs `.simg.zst` release assets** | $D \times S$ (~14 GiB @ 10×2) | $D \times S$ (~14 GiB) | **$S$ (~1.4 GiB)** |
| **Per-device payload release assets** | $D$ `boot-bundle` (~550 MiB) | $D$ `boot-bundle` (~550 MiB) | $D$ `boot-bundle` (~550 MiB) + $D \times S$ small `device-pkgs` (~35–65 MiB each, ~0.9 GiB @ 10×2) |
| **Release CI critical path** | `kernel` → `rootfs`/`rootfs-arch` (~170 min) | `kernel` ∥ `base-rootfs` → compose (~95 min) | **`kernel` ∥ `base-rootfs-<distro>` → 2 min pkg/verify (~80 min)** |
| **User download size (1 install)** | ~650 MiB (Deb) / ~850 MiB (Arch) | Same | ~710 MiB (Deb) / ~910 MiB (Arch) (~+6–9%) |
| **Offline first-boot complexity** | None | None | Low-to-moderate: dedicated `firstboot-provision.service` strictly `Before=systemd-udevd.service` |
| **WebUSB / `ext4-seed.wasm` work** | None | None | Streaming chunked file writer in `ext4-seed.wasm` (stays inside 64 MiB WASM heap) + dual-mode `releases.ts` |
| **Backward compatibility (`v0.1`–`v0.8`)** | N/A | Full | Full (auto-detects legacy `userdata-<dev>` vs decoupled `base-rootfs-<distro>` + `device-pkgs`) |

### Why Option B Over Option A
- **Option A** only cuts CI CPU and source-archive storage; it leaves GitHub Release binary storage and compression/upload jobs at $O(D \times S)$ (~14 GiB of redundant `.simg.zst` images at 10×2, ~21 GiB at 10×3).
- **Option B** achieves true $O(S)$ rootfs storage and $O(S)$ OS/source builds, eliminates all redundant `mmdebstrap`/`pacman -Syu`/`img2simg`/`zstd` rootfs work per device, and runs `base-rootfs-<distro>` completely in parallel with `kernel (<device>)`.

### Sub-Decision 1: Where Do `EXTRA_ROOTFS_PACKAGES` & AudioReach Topologies Live?
1. **Move `AUDIOREACH_TPLG_BUILD` (`xun`) into `headless-phone-device-<device>`** (`packages/device/build-{deb,arch-pkg}.sh`):
   - Compiled at device-package build time with host `m4` + `alsatplg` (~20 KiB binary under `/usr/lib/firmware/...`). Removes the last device-specific hook from `rootfs/build.sh` and `rootfs/arch/setup-rootfs.sh`.
2. **Move shared userspace & redistributable non-free firmware into `base-rootfs-<distro>` (with device-specific services disabled by default)**:
   - **Userspace (~3–5 MiB compressed):**
     - Debian: `wireless-regdb`, `protection-domain-mapper`, `qrtr-tools`, `bluez`, `rmtfs`, `tqftpserv`, `libqmi-utils`, `i2c-tools` (note: `wpan-tools` is already in Debian base).
     - Arch: `libnl`, `libqmi`, `i2c-tools` (`bluez`, `wireless-regdb` already in Arch `base.txt`), plus shared local PKGBUILDs `wpan-tools` (moved from `devices/raven/arch/packages/`) and a **unified `headless-qcom-userspace`** (merging `devices/{flame,xun}/arch/packages/qcom-userspace/` into `rootfs/arch/packages/` so `qrtr`, `rmtfs`, `tqftpserv`, `pd-mapper`, and `hexagonrpc` are built **once**).
   - **Redistributable firmware (~60–80 MiB compressed, ZERO extra GPL source archives):**
     - Debian `non-free-firmware`: `firmware-qcom-soc`, `firmware-atheros`, `firmware-mediatek`.
     - Arch `FIRMWARE_LICENSE_IDS`: `linux-firmware-qcom`, `linux-firmware-atheros`, `linux-firmware-mediatek`.
   - **Tradeoff:** Adds ~65–80 MiB (~12%) to Pixel downloads (0% change for Qualcomm) and eliminates **100%** of upstream distro dependency bundling, transitive closure resolution, and per-device `rootfs-*-source-<device>.tar` archives. Pixel users also gain OTG USB Wi-Fi firmware out of the box.
   - **Escape hatch for future devices:** The staged payload `manifest.json` supports an optional `extra_packages` list so a future device needing an unusually large (>150 MiB) device-only package can still bundle it without inflating every other device's base rootfs.
   - **Explicit service policy (critical):** `base-rootfs-<distro>` explicitly **disables** `rmtfs.service`, `tqftpserv.service`, `pd-mapper.service`, `qrtr-ns.service`, and `hexagonrpcd@.service`. Each `devices/<dev>/device.env` declares `DEBIAN_ENABLE_SERVICES` (alongside existing `DISABLE_SERVICES` / `ARCH_ENABLE_SERVICES` / `arch/services.txt`) so:
     - Pixels (`raven`, `oriole`, `rango`): all Qualcomm daemons stay disabled (0 failed units).
     - `pdx223`: `pd-mapper.service`, `tqftpserv.service` enabled; `rmtfs.service` stays disabled (modem remains opt-in).
     - `flame` / `xun`: `rmtfs.service`, `tqftpserv.service` (+ `pd-mapper.service` / `hexagonrpcd@*`) enabled on initial install.

### Sub-Decision 2: Separate `device-pkgs` Tar vs Extracting Boot Images from Kernel `.deb`?
- **Keep `headless-phone-boot-<device>.tar.zst` unchanged** and add **`headless-phone-device-pkgs-<device>-<distro>.tar`** (uncompressed `.tar` wrapping already-compressed `.deb`/`.pkg.tar.zst` + `manifest.json` + `SHA256SUMS.txt`).
- **Why not extract `boot.img` from `headless-phone-kernel-<device>-<kver>.deb` in WebUSB?**
  - Debian `.deb` uses `ar` + `data.tar.xz`; WebUSB does not ship an XZ WASM decoder, and `boot-bundle` also carries `build-info.txt`, `kernel.config`, and `licenses/` and powers `--boot-only` flashes.
  - Keeping `boot-bundle` untouched preserves 100% compatibility with `--boot-only`, recovery tooling, and `boot-bundle.ts` at a modest ~35–65 MiB (~6–9%) extra download during full installs, while still cutting release storage by **~80–90%**.
- **Why ship real `.deb` / `.pkg.tar.zst` packages instead of raw file tarballs?**
  - `dpkg` / `pacman` owns `headless-phone-device-<device>`, `headless-phone-kernel-<device>-<kver>`, and `headless-phone-kernel-<device>` from minute one with the exact reproducible versions/metadata published on Cloudflare R2 (`repo.headless-phone.funnyhat.club`).
  - Zero changes to `boot-ctl`, `apt/build_repo.py`, `pacman/build_repo.py`, or OTA upgrades.

---

## 3. Target Release Asset & Directory Layout

### 3.1 Release Assets (`v0.9.0+` — True `O(D + S)` Rootfs Scaling)

**Per-distro shared assets ($S$ sets — independent of device count):**
- `base-rootfs-<distro>.simg.zst` (generic arm64 ext4 sparse image: `3072M` logical on Debian, `3584M` on Arch; empty blocks are `DONT_CARE` = 0 bytes on disk/wire)
- `rootfs-<distro>-source[-partNN].tar` (single complete GPL corresponding-source archive per distro)
- `SOURCES-AND-LICENSES-rootfs-<distro>.txt`

**Per-device assets ($D$ sets):**
- `headless-phone-boot-<device>.tar.zst` (unchanged)
- `kernel-source-<device>.tar.zst`, `busybox-source-<device>.tar.zst`, `e2fsprogs-source-<device>.tar.zst` (unchanged)
- `SOURCES-AND-LICENSES-boot-<device>.txt` (unchanged)
- `headless-phone-device-pkgs-<device>-<distro>.tar` (one ~35–65 MiB uncompressed tar per supported distro for `<device>`):
  - `manifest.json`
  - `SHA256SUMS.txt`
  - `headless-phone-device-<device>_<ver>_arm64.deb` (or `.pkg.tar.zst`)
  - `headless-phone-kernel-<device>-<kver>_<ver>_arm64.deb` (or `.pkg.tar.zst`)
  - `headless-phone-kernel-<device>_<ver>_arm64.deb` (or `.pkg.tar.zst`)
  - *(optional, release-signed Arch)* `*.pkg.tar.zst.sig` detached GPG signatures
  - *(optional escape hatch)* `extra/*.deb` or `extra/*.pkg.tar.zst`

### 3.2 Identity Markers Inside `base-rootfs-<distro>.simg.zst`

To make every flasher fail closed against mismatched combinations:
- `/etc/headless-phone/distro` -> `debian` | `arch` (existing)
- `/etc/headless-phone/factory-user` -> `admin` (existing)
- `/etc/headless-phone/image-kind` -> `generic-base` (**new**; absent on legacy pre-composed images)
- `/etc/headless-phone/system-version` -> exact installed `headless-phone-system` package version, e.g. `0.9.0` or `0.9.0-1` (**new**)
- `/etc/headless-phone/device` -> **absent** in `base-rootfs-<distro>` (populated on first boot by `headless-phone-device-<device>`)

### 3.3 Staged Payload Schema (`/var/lib/headless-phone/firstboot-pkgs/manifest.json`)

```json
{
  "schema_version": 1,
  "device": "rango",
  "distro": "debian",
  "package_format": "deb",
  "version": "0.9.0",
  "required_system_version": "0.9.0",
  "kernel_release": "6.18.12-android17-...",
  "capabilities": {
    "has_wave6_vpu_worker": true,
    "runtimes": ["tpu", "lm", "vpu", "gxp", "camera", "gpu", "sensors", "gnss"]
  },
  "enable_services": [],
  "disable_services": [],
  "packages": [
    {
      "filename": "headless-phone-device-rango_0.9.0_arm64.deb",
      "role": "device",
      "size": 1428412,
      "sha256": "..."
    },
    {
      "filename": "headless-phone-kernel-rango-6.18.12_0.9.0_arm64.deb",
      "role": "kernel-versioned",
      "size": 58412032,
      "sha256": "..."
    },
    {
      "filename": "headless-phone-kernel-rango_0.9.0_arm64.deb",
      "role": "kernel-meta",
      "size": 4812,
      "sha256": "..."
    }
  ]
}
```

**Flash-time fail-closed invariants (enforced identically by both WebUSB and `tools/flash.py`):**
1. If `/etc/headless-phone/image-kind == "generic-base"`, flashing **without** a valid `device-pkgs` payload is **refused**.
2. `manifest.device` must match `expectedDevice` (and connected fastboot `product`).
3. `manifest.distro` must match `/etc/headless-phone/distro` and user-selected distro.
4. `manifest.required_system_version` must match `/etc/headless-phone/system-version` (guarantees `Depends: headless-phone-system (= <ver>)` can never fail offline on first boot!).
5. `manifest.kernel_release` must match `boot-manifest.json`'s `kernel_release` from `headless-phone-boot-<device>.tar.zst` (prevents mixing kernels across builds!).
6. Every file in `manifest.packages` is validated against `SHA256SUMS.txt` and read-back verified after injection into `/var/lib/headless-phone/firstboot-pkgs/`.
7. For WebUSB Frigate capability checks (`rango` WAVE6 VPU worker), `image-pipeline.worker.ts` reads `capabilities.has_wave6_vpu_worker` from the verified `manifest.json` when using a generic base rootfs (and still probes `/usr/bin/{tpu-ctl,mfc-encode,camera-ctl,docker}` directly on the base ext4).

---

## 4. Offline First-Boot Architecture (Critical Boot-Order Analysis)

### 4.1 Why Ordering Before `systemd-udevd` Is Mandatory

Tracing boot from `initramfs/init` → PID 1 (`systemd`):

1. **Stage 1 (`initramfs/init`):** Uses Stage 1 `.ko` modules baked into `vendor_boot`/`vendor_kernel_boot`/`boot` (`devices/<dev>/modules.boot` transitive closure) to bring up clocks, PMIC, IOMMU, UFS/eMMC, USB-C, and `google_wdt` (`rango`). `initramfs/init` verifies `ROOTFS_LABEL="headless-root"`, runs `e2fsck -p`, mounts `userdata` **read-write** at `/mnt/root`, moves `/dev`, `/proc`, `/sys`, `/run`, and runs `switch_root`. **Does not touch `/usr/lib/modules` on `userdata`.**
2. **Stage 2 (`systemd` early boot — THE CRITICAL HAZARD):**
   - `systemd-udevd.service`, `systemd-udev-trigger.service`, and `systemd-modules-load.service` start immediately and coldplug all buses.
   - **Hazard A (`rango` kernel panic):** If `/usr/lib/modules/<kver>` were present without `/usr/lib/modprobe.d/90-headless-vendor-fw.conf`, udev would autoload `arm_smmu_v3_kvm` (EL1 Data Abort) and `vh_sched` (`smpboot_thread_fn` `BUG_ON`).
   - **Hazard B (missed drivers / firmware race):** If `systemd-udev-trigger.service` ran before `/usr/lib/modules/<kver>` and `90-headless-vendor-fw.conf` were installed, Stage 2 drivers (DRM panel for `display-off`, USB-C `r8152`, thermal/fuel-gauge, `qcom_wdt`/`softdog`, `bcmdhd4389`/`ath10k_snoc`/`ath11k_pci`) would either fail to load or attempt firmware loads before `mount-vendor.service`.
   - **Hazard C (systemd boot transaction snapshot):** PID 1 computes the `multi-user.target` transaction graph at boot start *before* `firstboot-provision.service` runs. Enabling a unit (`rmtfs.service`, `tqftpserv.service`, `pd-mapper.service`, `hexagonrpcd@*.service`) in `postinst` persists it for boot #2+, but does **not** automatically enqueue it into boot #1's already-computed transaction!

### 4.2 Exact First-Boot Unit Design

Ship two lightweight units in `headless-phone-system` (both 0 ms no-ops on boot #2+ and on legacy pre-composed images):

1. **`firstboot-provision.service`** (enabled in `sysinit.target.wants`):
   ```ini
   [Unit]
   Description=Install staged offline device and kernel packages on first boot
   DefaultDependencies=no
   ConditionPathExists=/var/lib/headless-phone/firstboot-pkgs/manifest.json
   After=systemd-remount-fs.service
   Before=systemd-udevd.service systemd-udev-trigger.service systemd-modules-load.service systemd-sysctl.service systemd-tmpfiles-setup.service systemd-sysusers.service mount-vendor.service firstboot-setup.service cloud-init-local.service sysinit.target

   [Service]
   Type=oneshot
   TimeoutStartSec=300
   ExecStart=/usr/sbin/firstboot-provision
   RemainAfterExit=yes

   [Install]
   WantedBy=sysinit.target
   ```
   *(On Arch, `ExecStart=/usr/bin/firstboot-provision` per FHS packaging rules.)*

2. **`firstboot-activate-services.service`** (enabled in `multi-user.target.wants`):
   ```ini
   [Unit]
   Description=Activate newly enabled device services on first boot
   After=sysinit.target firstboot-provision.service mount-vendor.service
   ConditionPathExists=/run/headless-phone/firstboot-start-units

   [Service]
   Type=oneshot
   ExecStart=/usr/sbin/firstboot-provision --activate-services
   RemainAfterExit=yes

   [Install]
   WantedBy=multi-user.target
   ```

### 4.3 `firstboot-provision` Execution Steps (Crash-Safe & Offline)

1. **Free-space guard:** If `/` has `< 256 MiB` free (unexpected since `base-rootfs` has >1 GiB free), run `resize2fs` on root block device first.
2. **Verify staged payload:** Parse `manifest.json`, verify `distro == /etc/headless-phone/distro`, verify `kernel_release == uname -r` (fail closed on mismatch), verify SHA-256 of every staged package file.
3. **Install strictly in dependency order (`device` before `kernel`) with `HEADLESS_SKIP_BOOT_FLASH=1`:**
   - Because `headless-phone-device-<device>` installs `/usr/lib/modprobe.d/90-headless-vendor-fw.conf` **before** `headless-phone-kernel-<device>-<kver>` unpacks `/usr/lib/modules/<kver>`, `rango` can never boot with unblacklisted `arm_smmu_v3_kvm`/`vh_sched` even across mid-install power loss.
   - **Debian:**
     ```bash
     DEBIAN_FRONTEND=noninteractive HEADLESS_SKIP_BOOT_FLASH=1 \
       dpkg --force-confnew -i <device.deb> <kernel-ver.deb> <kernel-meta.deb> [extra...]
     HEADLESS_SKIP_BOOT_FLASH=1 dpkg --configure -a
     test -z "$(dpkg --audit)"
     ```
   - **Arch (respecting `AGENTS.md` Invariant #11 — never disabling `pacman` signature checks):**
     - If detached `.sig` files are present in the staged payload (all official release builds), verify every package directly with `gpgv --keyring /usr/share/pacman/keyrings/headless-phone.gpg` (needs zero `/etc/pacman.d/gnupg`, zero network, zero clock sync).
     - Clear stale `/var/lib/pacman/db.lck` only if no `pacman` process is running (power-loss recovery).
     - Run `HEADLESS_SKIP_BOOT_FLASH=1 HEADLESS_SKIP_KEYRING_POPULATE=1 pacman --noconfirm --disable-sandbox --hookdir /usr/share/headless-phone/firstboot-pacman-hooks -U <device.pkg> <kernel-ver.pkg> <kernel-meta.pkg>` using stock `/etc/pacman.conf` (which keeps sync-repo `SigLevel = Required DatabaseOptional` and `LocalFileSigLevel = Optional` intact — never writing `SigLevel = Never`!).
     - *(Phase 0 check: verify `pacman -U` behavior with empty `/etc/pacman.d/gnupg` on live Arch Linux ARM chroot; if `libalpm` requires an initialized trustdb even with `LocalFileSigLevel = Optional`, run `pacman-init` clock-floor + keyring init or test exact `pacman` behavior before committing to Phase 2.)*
4. **Verify installed state:** Confirm `/etc/headless-phone/device == manifest.device` and `/usr/lib/modules/<kver>/modules.dep` exist.
5. **Systemd reload + boot-1 service activation handoff:**
   - Run `systemctl daemon-reload`.
   - Write non-empty `manifest.enable_services` list to `/run/headless-phone/firstboot-start-units` so `firstboot-activate-services.service` runs `systemctl start --no-block <units>` once `multi-user.target` starts (after `mount-vendor.service`).
6. **Atomic completion:** `sync`, write `/var/lib/headless-phone/firstboot-provision.done` (JSON provenance), then remove `/var/lib/headless-phone/firstboot-pkgs/` and `sync`.
   - **Power-loss safety:** If power cuts at any point before step 6 finishes, `/var/lib/headless-phone/firstboot-pkgs/manifest.json` remains on disk and the next boot re-runs `firstboot-provision` idempotently.
   - **Failure recovery:** Because `firstboot-provision.service` is `WantedBy=sysinit.target` (not `RequiredBy`), any unexpected failure still lets boot reach the USB-C `ttyGS0` recovery console (`usb-role.service` + `serial-getty@ttyGS0.service`) with full journal logs.

---

## 5. `ext4-seed.wasm` & WebUSB Pipeline Design

### 5.1 Current Limits Audited in `web/wasm/ext4_seed.c` & `web/wasm/build-wasm.sh`
- `ext4-seed.wasm` is linked with `-Wl,--initial-memory=4194304 -Wl,--max-memory=67108864` (**64 MiB max linear heap**).
- `headless_inject_nocloud_seed()` currently allocates entire seed files in WASM memory (`malloc(len)`) with a 1 MiB cap per file, and `verify_seed_file()` allocates another `malloc(expected_len)` buffer for read-back.
- `SparseBlockStore` (`web/src/storage/sparse-store.ts`) already supports up to **4 GiB** logical ext4 images (`DEFAULT_MAX_LOGICAL_BYTES`) over OPFS `FileSystemSyncAccessHandle`, allocating physical OPFS bytes **only** for non-zero/written 4 KiB blocks.

### 5.2 Streaming Staging Extension for `ext4-seed.wasm`

Add a streaming file-staging API to `web/wasm/ext4_seed.c` using `libext2fs`'s native chunked `ext2_file_t` I/O — **peak WASM memory stays ~4–8 MiB** regardless of package size:

```c
// 1. Open /userdata.ext4 RW, run validate_fs_clean(), read bitmaps, ensure
//    /var/lib/headless-phone/firstboot-pkgs (0700, root:root), unlink any stale files inside.
int32_t headless_stage_begin(void);

// 2. Create regular file inside /var/lib/headless-phone/firstboot-pkgs/<name>
//    (strict flat basename [A-Za-z0-9._+~-]{1,200}, no '/', no '..'), open ext2_file_t RW.
int32_t headless_stage_file_open(const char *name_ptr, uint32_t name_len, uint32_t mode_perm);

// 3. Stream a chunk (256 KiB - 1 MiB) from a single reusable WASM bounce buffer -> ext2fs_file_write().
int32_t headless_stage_file_write(const uint8_t *chunk_ptr, uint32_t chunk_len);

// 4. Close ext2_file_t, finalize exact inode size, mode (0644), uid=0, gid=0.
int32_t headless_stage_file_close(void);

// 5. Close RW ext2_filsys & flush OPFS, re-open RO, stream-read every staged file back
//    in 256 KiB chunks via a JS SHA-256 verification callback (or in-WASM SHA-256), verifying
//    exact byte length, mode, root:root ownership, and SHA-256 digest.
int32_t headless_stage_commit_and_verify(void);
```

### 5.3 Zero-Buffering Worker Pipeline (`web/src/workers/image-pipeline.worker.ts`)
1. Extend `StreamingTarExtractor` (`web/src/archive/tar.ts`) with an optional streaming sink (`onEntryStart`, `onEntryChunk`, `onEntryEnd`) so 30–75 MiB `.deb`/`.pkg.tar.zst` entries are **never buffered in JS heap**.
2. During `prepare_userdata`:
   - Stream `base-rootfs-<distro>.simg.zst` → `StreamingSha256` → `zstd-stream.wasm` → `StreamingSparseDecoder` → OPFS `SparseBlockStore`.
   - Probe `/etc/headless-phone/{distro,factory-user,image-kind,system-version}` + CLI/Docker capabilities.
   - If `image-kind == "generic-base"`:
     - Require `req.devicePkgsSource` (fail closed otherwise).
     - Stream `headless-phone-device-pkgs-<device>-<distro>.tar` → `StreamingSha256` (outer digest vs `SHA256SUMS.txt`) → `StreamingTarExtractor` → `ext4-seed.wasm` `headless_stage_file_write()` directly into OPFS!
     - Parse `manifest.json` (tiny, < 16 KiB), enforce all 7 fail-closed invariants (§3.3), and run `headless_stage_commit_and_verify()` (read-back SHA-256 verification of every staged file).
   - Inject optional NoCloud seed via `headless_inject_nocloud_seed()`.
   - Build resparse plan (`buildResparsePlan`) and stream to fastboot as today.
3. **Browser RAM & OPFS budget:**
   - Peak Worker JS + WASM RAM: **< 32 MiB** (constant, independent of package size).
   - OPFS scratch usage: ~1.6 GiB (Debian) / ~2.3 GiB (Arch) + ~50 MiB staged pkgs (~+3%).
   - Update `web/src/storage/sparse-store.ts` quota error hint accordingly.

### 5.4 Dual-Mode Release Normalization (`web/functions/api/releases/` & `web/src/api/releases.ts`)
- Extend `ASSET_RE` in `web/functions/api/releases/_shared.ts`:
  - `base-rootfs-(?:debian|arch)\.simg\.zst`
  - `headless-phone-device-pkgs-[a-z0-9_-]+-(?:debian|arch)\.tar`
  - `SOURCES-AND-LICENSES-rootfs-(?:debian|arch)\.txt`
- Extend `NormalizedRelease` with `baseRootfs: Partial<Record<Distro, NormalizedAsset>>` and `NormalizedDeviceRelease` with `devicePkgs: Partial<Record<Distro, NormalizedAsset>>`, while **keeping** legacy `rootfs` / `archRootfs` fields intact.
- Add `resolveInstallRootfsPlan(release, codename, distro)` returning either `{ mode: "decoupled", baseRootfs, devicePkgs }` or `{ mode: "legacy", rootfs }` so all historical releases (`v0.1.0`–`v0.8.x`) continue flashing with zero regressions.
- Update `web/src/config/cli-export.ts` to emit `--userdata base-rootfs-<distro>.simg.zst --device-pkgs headless-phone-device-pkgs-<device>-<distro>.tar` for decoupled releases and legacy commands for older releases.

---

## 6. CLI Flasher (`tools/flash.py`) & Local Workflows

1. **`tools/flash.py` enhancements:**
   - Add `--device-pkgs <tar-or-dir>` flag.
   - Auto-handle `.simg.zst` and `.simg` inputs when seeding or staging `--device-pkgs` (via `zstd -d` + `simg2img` into the temp workdir, then `img2simg` back), removing the manual pre-conversion friction for decoupled releases while keeping `--userdata <raw.ext4>` fast-path unchanged.
   - Inject staged packages into `/var/lib/headless-phone/firstboot-pkgs/` via `debugfs -w`, verifying every file's mode (`0644`), dir mode (`0700`), and SHA-256 read-back (streamed from `debugfs -R "cat ..."` to `hashlib.sha256`).
   - Enforce all 7 fail-closed invariants (§3.3): refuse flashing `generic-base` without `--device-pkgs`, refuse legacy pre-composed rootfs *with* `--device-pkgs`.
2. **Local developer builders:**
   - `rootfs/build.sh --base [--distro debian|arch]` (or dedicated `rootfs/build-base.sh`): builds `out/base/rootfs-<distro>/base-rootfs-<distro>.{ext4,simg}` + `headless-phone-system` + `btop`.
   - `packages/build-device-bundle.sh --device <dev> --distro <debian|arch> --boot-dir <dir> --version <ver>`: builds `headless-phone-device-pkgs-<dev>-<distro>.tar` in ~15 seconds.
   - Keep `rootfs/build.sh [--distro debian|arch] <device>` working as a convenience wrapper (building base + staging/composing `<device>`) so local developer ergonomics never regress.

---

## 7. New CI Pipeline & Cloudflare R2 Interaction

### 7.1 Target CI DAG (`.github/workflows/ci.yml`)

```
                       ┌──► kernel (D jobs: raven, oriole, pdx223, rango, flame)
                       │       └─► device-pkgs (D jobs, ~2 min each, arm64)
checks ────────────────┤             builds deb + arch device/kernel pkgs & tar
                       │
                       ├──► base-rootfs-debian (1 job, ~15 min, arm64)
                       │       mmdebstrap + system + btop + Docker + 1× deb-src
                       │
                       └──► base-rootfs-arch (1 job, ~45 min, arm64)
                               ALARM + system + btop + qcom/wpan + 1× collect_arch_sources
                                       │
                                       ▼ (all join)
                     verify-device-install (1 fast arm64 job, ~2-3 min)
                       dry-installs every (device, distro) device-pkgs onto
                       base-rootfs-<distro> in ephemeral chroot/overlay & runs
                       dpkg --audit / pacman -Qk + service/runtime/blacklist checks
                                       │
                                       ▼ (on v* tags)
                                    release
                       publishes O(S) base-rootfs + O(S) rootfs-sources +
                       O(D) boot-bundles + O(D×S) small device-pkgs tars
                                       │
                                       ▼
                publish-release-apt-r2 & publish-release-pacman-r2
                       reads system+btop from base-rootfs (1×, no dedup needed!)
                       + device+kernel pkgs from device-pkgs (D×) -> signs -> R2
```

### 7.2 Why This Improves CI & R2 Across the Board
- **Zero wasted duplicate work:** `headless-phone-system`, `btop`, `mmdebstrap`, `pacman -Syu`, `apt-get source`, and `collect_arch_sources.py` run **once per distro** instead of once per `(device, distro)`.
- **Parallel critical path:** `base-rootfs-debian` (~15 min) and `base-rootfs-arch` (~45 min) run **concurrently with `kernel`** (65–85 min) instead of serially after it, cutting release wall-clock time roughly in half!
- **Full CI regression coverage preserved:** `verify-device-install` still verifies every single `(device, distro)` install cleanly against the exact built `base-rootfs-<distro>` (checking `dpkg --audit`, `pacman -Qk`, bionic workers, `90-headless-vendor-fw.conf`, `modules.dep`, and `rmtfs.service` enable/disable state) without compressing or uploading $D \times S$ full ext4 images.
- **R2 (`repo.headless-phone.funnyhat.club`) stays 100% compatible:** `publish-release-apt-r2` and `publish-release-pacman-r2` publish the exact same `.deb` / `.pkg.tar.zst` package names and pool layout; existing deployed phones upgrade via `apt upgrade` / `pacman -Syu` with zero disruption.
- **`tools/ci_plan.py` gets cleaner:** Rootfs-only PRs run `base-rootfs-{debian,arch}` (1 job per distro) + `device-pkgs` (with `ci-verify-stub` kernels) + `verify-device-install` in ~15 min total!

### 7.3 GPL Corresponding-Source Compliance (`AGENTS.md` Invariant #11)
- **Debian:** Single `rootfs-debian-source.tar` + `SOURCES-AND-LICENSES-rootfs-debian.txt` covers 100% of Debian `main` + `Built-Using` packages in `base-rootfs-debian.simg.zst`. `firmware-{qcom-soc,atheros,mediatek}` are `non-free-firmware`.
- **Arch:** Single `rootfs-arch-source[-partNN].tar` + `SOURCES-AND-LICENSES-rootfs-arch.txt` produced by `rootfs/arch/collect_arch_sources.py --target base --mode full` covers 100% of ALARM + `wpan-tools` + unified `headless-qcom-userspace` packages in `base-rootfs-arch.simg.zst` (still strictly enforcing `< 2 GiB` split archives, exact checksum verification, and fail-closed license classification).
- **Per-device:** `kernel-source-<device>.tar.zst` + `busybox-source-<device>.tar.zst` + `e2fsprogs-source-<device>.tar.zst` remain per-device; `headless-phone-device-<device>` is original AGPL-3.0-only repo code (plus tiny `audioreach-topology` source tarball for `xun`).
- **Per-distro/device notice clarity:** `SOURCES-AND-LICENSES-rootfs-<distro>.txt` explicitly cross-references `SOURCES-AND-LICENSES-boot-<device>.txt` and `kernel-source-<device>.tar.zst`.

---

## 8. Phased Implementation Plan

Every phase lands as an independently testable, non-breaking PR until Phase 5 flips the release format after live hardware verification.

### Phase 0: Prerequisite Unifications & Prototype Spike (Zero Release Format Change)
1. **Move `AUDIOREACH_TPLG_BUILD`** from `rootfs/build.sh` & `rootfs/arch/setup-rootfs.sh` into `packages/device/build-{deb,arch-pkg}.sh` (so `headless-phone-device-xun` owns `SM6225-Xun-tplg.bin`).
2. **Unify Arch `headless-qcom-userspace` and `wpan-tools`** under `rootfs/arch/packages/` (removing duplicate PKGBUILDs under `devices/{flame,xun,raven}/arch/packages/`).
3. **Add explicit `DEBIAN_ENABLE_SERVICES` support** in `devices/*/device.env` and `packages/device/build-deb.sh` (matching Arch's `ARCH_ENABLE_SERVICES` / `services.txt`), and explicitly disable `rmtfs.service`, `tqftpserv.service`, `pd-mapper.service`, `qrtr-ns.service` in base OS builds.
4. **Verify Arch `pacman -U` offline behavior** in a fresh uninitialized-`/etc/pacman.d/gnupg` chroot to lock down exact invocation flags (confirming Invariant #11 compliance with zero `SigLevel = Never` hacks).

### Phase 1: Offline First-Boot Provisioner (`headless-phone-system`)
1. Implement `rootfs/overlay/usr/local/sbin/firstboot-provision`, `firstboot-provision.service`, and `firstboot-activate-services.service`; package in `packages/system/build-{deb,arch-pkg}.sh`.
2. Add comprehensive unit tests (`tests/test_firstboot_provision.py`) covering:
   - Manifest validation, SHA-256 verification, kernel-release mismatch fail-closed, distro mismatch fail-closed.
   - `device`-before-`kernel` install order (`90-headless-vendor-fw.conf` before modules).
   - Crash-recovery idempotency (simulated mid-install interruption + stale `db.lck`).
   - No-op behavior when `/var/lib/headless-phone/firstboot-pkgs/manifest.json` is absent.
   - `firstboot-activate-services.service` handoff for `rmtfs`/`tqftpserv`/`pd-mapper`.

### Phase 2: Generic Base Rootfs Builders & Device Package Bundler
1. Add `--base` mode to `rootfs/build.sh` and `rootfs/arch/build.sh` emitting `base-rootfs-<distro>.{ext4,simg}` with `/etc/headless-phone/{image-kind,system-version}`, shared userspace/firmware, and disabled Qualcomm services.
2. Extend `rootfs/arch/collect_arch_sources.py` with `--target base` for `rootfs-arch-source[-partNN].tar`.
3. Add `packages/build-device-bundle.sh` producing deterministic `headless-phone-device-pkgs-<device>-<distro>.tar` (`manifest.json` + `SHA256SUMS.txt` + `.deb`/`.pkg.tar.zst` + optional `.sig`).
4. Add chroot/overlay integration test proving every verified device's `device-pkgs` cleanly installs onto `base-rootfs-{debian,arch}`.

### Phase 3: CLI Flasher (`tools/flash.py`) & `ext4-seed.wasm` Streaming Injection
1. Extend `web/wasm/ext4_seed.c` with the streaming staging API (`headless_stage_{begin,file_open,file_write,file_close,commit_and_verify}`), rebuild reproducible `ext4-seed.wasm` via `web/wasm/build-wasm.sh`, update `WASM-CHECKSUMS.txt`, and add Vitest + `e2fsck -fn` integration tests (`web/tests/ext4-wasm.integration.test.ts`) injecting a 60+ MiB synthetic payload within the 64 MiB WASM heap!
2. Extend `web/src/archive/tar.ts` (`StreamingTarExtractor` chunk callbacks), `web/src/workers/image-pipeline.worker.ts`, `web/functions/api/releases/{_shared,_handlers}.ts`, `web/src/api/releases.ts`, `web/src/components/InstallStep.tsx`, and `web/src/config/cli-export.ts` with full **dual-mode** (decoupled + legacy `v0.1`–`v0.8`) support and unit/Playwright tests.
3. Extend `tools/flash.py` with `--device-pkgs`, automatic `.simg.zst`/`.simg` handling, read-back SHA-256 verification, fail-closed `generic-base` guards, and unit tests in `tests/test_flash.py`.

### Phase 4: CI Workflow Transition & Live Hardware Verification Gate
1. Wire `base-rootfs-debian`, `base-rootfs-arch`, `device-pkgs`, and `verify-device-install` jobs into `.github/workflows/ci.yml` and update `tools/ci_plan.py` + `tools/verify_device_profiles.py`.
2. Run a `workflow_dispatch` build producing decoupled artifacts + deploy WebUSB Cloudflare Pages preview branch.
3. **Live hardware verification (strictly offline first boot — zero internet until after `firstboot-provision` + `mount-vendor` complete):**
   - **Tensor GS101 (`raven`):** Debian + Arch via WebUSB preview & `tools/flash.py`; verify `systemctl --failed == 0`, cold reboot, Wi-Fi/SSH/Docker/btop/TPU/camera, `apt upgrade`/`pacman -Syu`, and `boot-ctl` status.
   - **Tensor G5 (`rango`):** Debian via WebUSB preview; verify `arm_smmu_v3_kvm`/`vh_sched` never load unblacklisted, WAVE6 VPU + Buenos TPU + display-off + cold reboot.
   - **Qualcomm mainline (`flame` Debian+Arch, `pdx223` Debian):** Verify `rmtfs.service` enabled on `flame` (WCN3998 Wi-Fi comes up offline from `/vendor` + `modem`) and disabled on `pdx223` (`ath11k_pci` Wi-Fi comes up offline with modem staying off).
   - **Legacy regression check:** Confirm WebUSB preview still flashes a `v0.8.0` legacy release cleanly.

### Phase 5: Release Cutover (`v0.9.0`) & Docs Update
1. Switch `release`, `publish-release-apt-r2`, and `publish-release-pacman-r2` to the decoupled asset layout.
2. Update `AGENTS.md`, `README.md`, `docs/architecture.md`, `docs/device-parity-checklist.md`, and `docs-site/` (Astro check + build + link validation).
3. Tag `v0.9.0` and validate end-to-end live release install on hardware.

---

## 9. Locked Design Decisions

1. **Architecture:** **Option B** — generic per-distro `base-rootfs-<distro>.simg.zst` + flash-time staged `headless-phone-device-pkgs-<device>-<distro>.tar` + offline pre-`udevd` `firstboot-provision.service`.
2. **Qualcomm redistributable firmware placement:** **Option 1** — bake `firmware-{qcom-soc,atheros,mediatek}` / `linux-firmware-{qcom,atheros,mediatek}` into `base-rootfs-<distro>` (keeping optional `extra_packages` escape hatch in `manifest.json` for future outlier SoC families).
3. **Arch `device-pkgs` GPG signatures on `v*` tags:** **Enabled** — attach detached `.pkg.tar.zst.sig` signatures inside `headless-phone-device-pkgs-<device>-arch.tar` on official `v*` releases and verify them via `gpgv --keyring /usr/share/pacman/keyrings/headless-phone.gpg` before `pacman -U` (respecting `AGENTS.md` Invariant #11; SHA-256 manifest verification on unsigned PR/local builds).
