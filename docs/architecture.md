# headless-phone: Architecture

Status: rev 8, 2026-12-29 (verified Arch Linux ARM end-to-end on Pixel 6 Pro `raven` and Pixel 4 `flame` alongside live hardware verification on Pixel 6 Pro `raven` / Linux 6.1, Pixel 6 `oriole` / Linux 6.1, Pixel 10 Pro Fold `rango` / Tensor G5 `lga` / Linux 6.18.66 LTS, Sony Xperia 1 IV `pdx223` / SM8450 / mainline Linux 7.3.8, and Google Pixel 4 `flame` / SM8150 / mainline Linux 7.3.8). Research-backed and hardware-verified against GrapheneOS 6.1 (`17-qpr2`), GrapheneOS 6.18 (`17-qpr2-muzel`), mainline Linux `v7.3.8`, and standard USB-C Ethernet adapters/PD docks; see [plan.md](plan.md) for per-milestone verification results.

## Goal

Turn headless / broken-screen phones into Raspberry Pi-like Linux servers — spanning **Google Tensor Pixels** (`raven`, `oriole`, `rango`) and **mainline Linux Qualcomm phones** (**Google Pixel 4 `flame` / `sm8150`** and **Sony Xperia 1 IV `pdx223` / `sm8450`**):

- **No desktop environment by default, no Android user space** (for core operation)
- **Device-agnostic arm64 rootfs, Debian 13 by default** (`systemd`, `bash`, OpenSSH, `systemd-networkd`, `systemd-timesyncd`, mDNS) paired with small per-device profiles (`devices/<codename>/`), with Arch Linux ARM as an option on the same boot images
- **Zero-config wired networking over USB-C** (DHCP by default via standard USB-C Ethernet adapters and PD docks)
- **Optional pre-first-boot configuration** (Wi-Fi credentials, hostname, SSH keys/password, static IP) injected at flash time without rebuilding the base OS image
- **First-class Docker support** (namespaces, cgroups v2, OverlayFS, `iptables-nft`)
- **Good power management & battery safety** (SoC cpuidle/cpufreq/sleep states, hardware watchdog, charge-cap to prevent battery swelling)
- **Upgrade path for cameras, Tensor Edge TPU, and novel sensors** without painting ourselves into a corner

---

## Multi-Device Strategy

The codebase is split into a **device-agnostic rootfs + provisioning layer** (Debian, or optionally Arch Linux ARM) and a **pluggable per-device kernel/boot profile** under `devices/<codename>/`:

| Device Family | Kernel Backend | Example Codenames | Notes |
|---|---|---|---|
| **Pixels 6–9 & 10a** | `grapheneos-6.1` (`kernel_pixel_6.1`, Kleaf) | `raven` *(first target)*, `oriole`, `bluejay`, `pantah`, `lynx`, `tangorpro`, `felix`, `shusky`, `akita`, `caimito`, `comet`, `tegu`, `stallion` | All 16+ devices share **one** `kernel_common-6.1` tree + **one** `headless.fragment`; adding a device is mainly its `devices/<codename>/device.env` (boot header version, `init_boot` vs `boot`, cmdline, module list) + Kleaf target name. |
| **Pixel 10 series** | `grapheneos-6.18` (`kernel_pixel` `17-qpr2-muzel`, Linux `6.18.66 LTS`, Kleaf) | `rango` *(verified live)*; planned: `mustang`, `blazer`, `frankel` | 5-partition Android Header v4 (`boot`, `init_boot`, `vendor_boot`, `vendor_kernel_boot`, `dtbo`), `CONFIG_RANDSTRUCT_FULL=y`, hardware MTE (`bootloader.pixel.MTE_FORCE_ON`), `CONFIG_DEBUG_INFO_BTF=n` (~34 MiB `Image` under ABL's 40 MiB limit), and 6 kernel patches under `kernel/patches/grapheneos-6.18/`. |
| **Mainline-supported phones** | `mainline` (upstream Linux / postmarketOS-style) | Google Pixel 4 (`flame` / `sm8150`, *verified live*), Sony Xperia 1 IV (`pdx223` / `sm8450`, *verified live*), Xiaomi Redmi Pad SE (`xun` / `sm6225`, *experimental*); planned: future mainline `gs101` | Standard `make Image.gz dtbs modules` backend feeding the exact same Debian rootfs, initramfs, and flasher (`flame`: Header v2 `boot`+`dtbo` + AVB hash footers + `gpt-ab`; `pdx223`: Header v4 `boot`+`vendor_boot`+`dtbo` + AVB hash footers + `gpt-ab`). |

> **Boot-partition difference handled declaratively in `device.env`:** Pixel 4 (`flame`) uses a **2-partition Android Header v2 layout** (`boot.img` carrying `Image.gz` with `text_offset=0x80000` + gzip ramdisk + base DTB, plus a 2-entry no-op `dtbo.img`, both signed with AVB v1.0 SHA-256 hash footers; no `vendor_boot` or `init_boot`). Pixel 6 (`raven`/`oriole`/`bluejay`) and Xperia 1 IV (`pdx223`) use a **3-partition Header v4 layout** (`boot` + `vendor_boot` + `dtbo`, no `init_boot`). Pixel 10 Pro Fold (`rango`) uses a **5-partition Android Header v4 layout**: `boot.img` (kernel only, `Image.lz4`), `init_boot.img` (generic BusyBox + `/init` ramdisk), `vendor_boot.img` (vendor cmdline + bootconfig), `vendor_kernel_boot.img` (DTBs `lga-a0.dtb` + `lga-b0.dtb` + 130 Stage-1 early-boot modules), and `dtbo.img` (`lga-rango-*.dtbo`). Keeping this declarative in `devices/<codename>/device.env` lets `initramfs/build.sh`, `tools/flash.py`, `os-upgrade`, and the WebUSB installer support all device families without special-casing scripts.

### Shared Boot Images, Decoupled Base Rootfs (`O(devices + distros)`)

The OS is a separate choice from the device, and release builds decouple generic per-distro base rootfs images from per-device hardware & kernel packages (see [`design-decoupled-base-rootfs.md`](design-decoupled-base-rootfs.md) for the full design):

```
Per-distro (built ONCE per release):
  rootfs/build.sh --base                  ->  base-rootfs-debian.simg.zst  (+ rootfs-debian-source.tar)
  rootfs/build.sh --distro arch --base    ->  base-rootfs-arch.simg.zst    (+ rootfs-arch-source*.tar)

Per-device (built ONCE per device):
  kernel/build.sh + initramfs/build.sh    ->  headless-phone-boot-<device>.tar.zst
  packages/build-device-bundle.sh         ->  headless-phone-device-pkgs-<device>-<distro>.tar

Flash time (WebUSB ext4-seed.wasm or tools/flash.py --device-pkgs):
  Streams device-pkgs into /var/lib/headless-phone/firstboot-pkgs/ (read-back SHA-256 verified)

First boot (100% offline, strictly Before=systemd-udevd.service):
  firstboot-provision.service installs headless-phone-device-<dev> BEFORE headless-phone-kernel-<dev>-<kver>
  (enforcing modprobe blacklists before /usr/lib/modules/<kver> exists), removes staged pkgs, and
  firstboot-activate-services.service starts newly enabled device daemons in multi-user.target.
```

*(Monolithic per-device local builds — `rootfs/build.sh <device>` and `rootfs/build.sh --distro arch <device>` — and legacy `<= v0.8.x` `userdata-<device>[-arch].simg.zst` releases remain fully supported.)*

| | Debian 13 | Arch Linux ARM |
|---|---|---|
| Devices | All (default) | Those with `arch` in `SUPPORTED_DISTROS`; currently `raven` and `flame` (**verified live**), plus `xun` (experimental) |
| Base | `mmdebstrap` from the Debian archive | Arch Linux ARM tarball, checked against the pinned `rootfs/arch/keys/alarm-builder.asc` |
| Packages | `apt` (`https://repo.headless-phone.funnyhat.club/apt` + `boot-ctl`) | `pacman` (`https://repo.headless-phone.funnyhat.club/pacman` + `boot-ctl`) |
| Network | `systemd-networkd`, Netplan | NetworkManager (`nmcli`) |
| SSH unit | `ssh.service` | `sshd.service` |
| Docker | Docker CE packages | Arch packages |
| Swap | None by default | zram (`zram-generator`) |
| Flash-time network settings | Netplan `network-config` | `.nmconnection` files in `/etc/NetworkManager/system-connections/`, written by `user-data` |
| Decoupled release images | `base-rootfs-debian.simg.zst` + `headless-phone-device-pkgs-<dev>-debian.tar` | `base-rootfs-arch.simg.zst` + `headless-phone-device-pkgs-<dev>-arch.tar` (GPG-signed on `v*` tags) |
| Monolithic local builds | `out/<device>/rootfs/` (+ `debs/*.deb`) | `out/<device>/rootfs-arch/` (+ `pkgs/*.pkg.tar.zst`) |
| Native packages | `headless-phone-{system,device-<dev>,kernel-<dev>}` + `btop` (`.deb`) | `headless-phone-{system,device-<dev>,kernel-<dev>}` + `headless-btop` (`.pkg.tar.zst`) |

The hardware commands (installed under `/usr/bin/` with `/usr/local/bin/` compatibility symlinks), the core daemons, `firstboot-provision`, `boot-ctl`, the `admin` user, and `cloud-init` are shared across both OSes.

**Identity markers under `/etc/headless-phone/`** tie this together: `distro` (`debian` or `arch`), `factory-user` (`admin`), and — on decoupled generic base images — `image-kind` (`generic-base`) and `system-version` (with `/etc/headless-phone/device` written only once `firstboot-provision` installs `headless-phone-device-<dev>` on first boot). `tools/flash.py` and the WebUSB installer validate these markers fail-closed before flashing. Package updates never change `distro`, so switching OS means flashing `userdata` again. Images without `distro` are older Debian images.

**Verification is per OS.** `ARCH_VERIFICATION_STATUS` and `distros.arch` in `hardware-verification.json` are separate from the Debian record, and a result on one OS does not count for the other.

**The default stays headless.** Display, touchscreen and sensor drivers are part of the device profile. A desktop is an example workload on top, such as [`examples/kde-desktop/`](../examples/kde-desktop/README.md).

---

## High-Level System Architecture

```
┌──────────────────────────────────────────────────────────────────────┐
│                      Pixel 6 Pro (raven / GS101)                     │
│                                                                      │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  Debian arm64 rootfs (userdata partition, ext4)                │  │
│  │  • systemd + bash + openssh-server + avahi-daemon              │  │
│  │  • systemd-networkd (DHCP on r8152 / USB NICs / wlan0)         │  │
│  │  • systemd-resolved + systemd-timesyncd (DNS & NTP clock sync) │  │
│  │  • cloud-init (optional NoCloud seed injected at flash time)   │  │
│  │  • A/B slot-success marker service (prevents rollback)         │  │
│  │  • Docker Engine (cgroups v2, OverlayFS, iptables-nft)         │  │
│  │  • Battery charge-cap daemon + systemd hardware watchdog       │  │
│  │  • [Later] Droidian/libhybris vendor container (camera / NPU)  │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                  ▲                                   │
│                                  │ switch_root                       │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  Minimal Initramfs (matched boot + vendor_boot + dtbo, Hdr v4) │  │
│  │  • Loads UFS + clocks/PMIC/IOMMU/power-domain .ko modules      │  │
│  │  • Resolves GPT PARTNAME -> mounts userdata (+ vendor ro)      │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                  ▲                                   │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  GrapheneOS 6.1 LTS Kernel Fork (GS101 / raviole via Kleaf)    │  │
│  │  • Pinned revision of kernel_pixel_6.1 (17-qpr2, 6.1.193+ LTS) │  │
│  │  • Custom Kconfig fragment: systemd + Docker + USB networking  │  │
│  │  • GKI + raviole out-of-tree modules built & signed together   │  │
│  └────────────────────────────────────────────────────────────────┘  │
└──────────────────────────────────┬───────────────────────────────────┘
                                   │ USB-C (Dual-Role Port)
              ┌────────────────────┴────────────────────┐
              ▼ (Host / DFP mode)                       ▼ (Device / UFP mode)
   ┌─────────────────────┐                   ┌─────────────────────┐
   │ USB-C Ethernet /    │                   │ Laptop / Desktop    │
   │ PD Dock / Hub       │                   │ Recovery / console  │
   │ (r8152 1G/2.5G,     │                   │ (USB ACM serial +   │
   │  ASIX, CDC-NCM/ECM) │                   │  optional NCM)      │
   └─────────────────────┘                   └─────────────────────┘
```

---

## Key Design Decisions

### 1. Kernel Base: GrapheneOS 6.1 LTS (not LineageOS, not mainline yet)

| Option | Verdict | Why |
|---|---|---|
| **GrapheneOS `kernel_pixel_6.1`** | **Chosen (primary)** | Actively maintained **Linux 6.1.193+ LTS** source tree with security/stability backports and a single-command Kleaf/Bazel build (`build_raviole.sh`). Full GS101 driver coverage: Wi-Fi (`bcmdhd4389`), USB-C DRP (`dwc3-exynos-usb`, `tcpci_max77759`), charging + Qi (`google-charger`, `p9221`), thermal/PM (`exynos-pm`, `exynos-cpupm`, `gs_acpm`), Edge TPU (`abrolhos`), camera ISP (`lwis`), UWB (`dw3000`), ToF (`stmvl53l1`), power rails (`odpm-whi`). |
| **LineageOS** | Rejected for kernel | `LineageOS/android_kernel_google_gs101` was abandoned in July 2023 (`lineage-20` / 5.10). Current `lineage-24.0` ships prebuilt 6.1 binaries (`android_device_google_raviole-kernels`), not a maintained kernel source fork. LineageOS device trees remain useful as a reference for firmware paths and `libhybris`. |
| **Stock AOSP 6.1** | Fallback only | Frozen once Google stops updating `raven`; misses ongoing 6.1 LTS fixes that GrapheneOS merges into `kernel_common-6.1`. |
| **Mainline Linux (Linaro GS101)** | Parallel test track | Upstream Linux has base GS101 support (6.8+ through 7.x), but Wi-Fi, deep power management, and charging remain incomplete. Keep one of the 3 phones available to test mainline as it matures; the Debian rootfs can migrate over later with minimal changes. |

**Build source & commands (verified against GrapheneOS build docs):**

```bash
git clone https://gitlab.com/grapheneos/kernel_pixel_6.1.git -b 17-qpr2 --recurse-submodules
cd kernel_pixel_6.1
KLEAF_REPO_MANIFEST=aosp_manifest.xml ./build_raviole.sh
```

Pin exact commit SHAs for `kernel_pixel_6.1`, submodules (`kernel_common-6.1`, `private/devices/google/raviole`, etc.), Kleaf manifest, Debian release, Docker Engine release, and stock factory firmware build ID once Phase 0–1 validates a baseline.

Outputs land in `out/raviole/dist/`: `Image.lz4`, `gs101-a0.dtb`, `gs101-b0.dtb`, `dtbo.img`, all signed `.ko` modules, and `modules.load` / `vendor_dlkm.modules.load`.

**Kleaf / GKI build mechanics:** Enabling container/systemd Kconfig options (`USER_NS`, `PID_NS`, `SYSVIPC`, `CGROUP_PIDS`, etc.) changes kernel struct layouts and trips Google's GKI KMI ABI checks. Disabling KMI ABI enforcement alone does **not** bypass symbol trimming (`TRIM_UNUSED_KSYMS`), modversion CRCs, protected symbol exports, or module signature verification. Therefore:
- Always build and package the GKI kernel, GKI modules, and `raviole` out-of-tree modules **together from the same build**.
- Retain Kleaf's module signing (do not strip `.ko` files after signing) and run `depmod` for both the initramfs and rootfs module trees.
- Validate the unmodified baseline build on hardware **first** before applying `headless.fragment`.

**GrapheneOS EOL note:** Pixel 6 Pro transitioned to GrapheneOS legacy extended support after Google's October 2026 EOL window. Forking `kernel_pixel_6.1` pins the `raviole` out-of-tree driver tree while still allowing merges from upstream `kernel_common-6.1` (or stable 6.1 LTS).

---

### 2. Kernel Configuration Delta (`headless.fragment`)

Audited directly against `GrapheneOS/kernel_common-6.1` `arch/arm64/configs/gki_defconfig`:

- **Already enabled in `gki_defconfig`:** `CONFIG_NAMESPACES`, `CONFIG_CGROUPS`, `CONFIG_MEMCG`, `CONFIG_CGROUP_SCHED`, `CONFIG_CGROUP_FREEZER`, `CONFIG_CPUSETS`, `CONFIG_CGROUP_CPUACCT`, `CONFIG_CGROUP_BPF`, `CONFIG_BLK_CGROUP`, `CONFIG_VETH`, `CONFIG_BRIDGE`, `CONFIG_DUMMY`, `CONFIG_OVERLAY_FS`, `CONFIG_IP_NF_FILTER`, `CONFIG_IP_NF_NAT`, `CONFIG_IP_NF_TARGET_MASQUERADE`, `CONFIG_IP_NF_TARGET_NETMAP`, `CONFIG_NETFILTER_XT_MATCH_CONNTRACK`, `CONFIG_EXT4_FS`, `CONFIG_VFAT_FS`, `CONFIG_TMPFS`, `CONFIG_USB_RTL8152=m`, `CONFIG_USB_CONFIGFS` (+ `NCM`, `ACM`, `MASS_STORAGE`), `CONFIG_ANDROID_BINDERFS`, `CONFIG_ANDROID_BINDER_IPC`.
- **Must be added/enabled in `headless.fragment`:**
  - **systemd:** `CONFIG_FHANDLE=y` *(explicitly disabled in `gki_defconfig`)*, `CONFIG_DEVTMPFS=y`, `CONFIG_DEVTMPFS_MOUNT=y`, `CONFIG_AUTOFS_FS=y`, `CONFIG_TMPFS_POSIX_ACL=y`, `CONFIG_TMPFS_XATTR=y`, `CONFIG_INOTIFY_USER=y`, `CONFIG_SIGNALFD=y`, `CONFIG_TIMERFD=y`, `CONFIG_EPOLL=y`.
  - **Docker & `iptables-nft`:**
    - Isolation & IPC: `CONFIG_PID_NS=y` *(explicitly disabled in `gki_defconfig`)*, `CONFIG_USER_NS=y`, `CONFIG_IPC_NS=y`, `CONFIG_UTS_NS=y`, `CONFIG_NET_NS=y`, `CONFIG_SYSVIPC=y`, `CONFIG_POSIX_MQUEUE=y`, `CONFIG_KEYS=y`, `CONFIG_SECCOMP=y`, `CONFIG_SECCOMP_FILTER=y`.
    - Cgroups: `CONFIG_CGROUP_PIDS=y`, `CONFIG_CGROUP_DEVICE=y` (v1 compat), `CONFIG_CFS_BANDWIDTH=y`. *(Note: on cgroup v2, Docker enforces device restrictions via **BPF** using `CONFIG_CGROUP_BPF`, not `CONFIG_CGROUP_DEVICE`; both must be verified at runtime rather than trusting `check-config.sh` alone.)*
    - Networking / `nftables`: `CONFIG_NF_TABLES=y`, `CONFIG_NF_TABLES_INET=y`, `CONFIG_NF_TABLES_IPV4=y`, `CONFIG_NF_TABLES_IPV6=y`, `CONFIG_NFT_COMPAT=y`, `CONFIG_NFT_CT=y`, `CONFIG_NFT_NAT=y`, `CONFIG_NFT_MASQ=y`, `CONFIG_NFT_CHAIN_NAT=y`, `CONFIG_NFT_REJECT=y`, `CONFIG_BRIDGE_NETFILTER=y`, `CONFIG_NETFILTER_XT_MATCH_ADDRTYPE=y`, `CONFIG_NETFILTER_XT_MATCH_IPVS=y`, `CONFIG_NETFILTER_XT_MARK=y`, `CONFIG_VXLAN=y`, `CONFIG_MACVLAN=y`, `CONFIG_IPVLAN=y`.
  - **USB networking:** Keep `CONFIG_USB_RTL8152=m` (or `=y`), ensure `CONFIG_USB_NET_CDC_NCM=m` and `CONFIG_USB_NET_CDCETHER=m` are present (already built in `raviole`'s dist).
  - **GrapheneOS hardening overrides:** Keep low-overhead hardening where compatible with Docker; disable only options that break systemd/Docker or measurably degrade container workloads.

**Docker storage backend:** Pin the Docker Engine release in `rootfs/build.sh` and either explicitly configure `overlay2` or accept containerd's OverlayFS snapshotter (the default on fresh Docker Engine 29+ installations).

**Kernel command line adjustments** (compared to stock `gs101` `BoardConfig-common.mk`):
- **Retain until explicitly tested:** `androidboot.boot_devices=14700000.ufs` (in `bootconfig`), `disable_dma32=on`, `swiotlb=noforce`, `at24.write_timeout=100`, `rcupdate.rcu_expedited=1`, `rcu_nocbs=all`, `rcutree.enable_rcu_lazy`. Do **not** pass `earlycon=exynos4210,...` by default — stock `raven` keeps UART0 disabled (`fastboot oem uart disable`), so `earlycon` hangs `start_kernel()`. Only add `earlycon=exynos4210,mmio32,0x10A00000 console=ttySAC0,115200n8` when hardware UART is explicitly enabled via `fastboot oem uart enable`.
- **Drop:** `cgroup.memory=nokmem` (breaks Docker kernel memory accounting).
- **Add & verify:** `systemd.unified_cgroup_hierarchy=1` and `selinux=0` — verify effective `/proc/cmdline` and `/sys/kernel/security/lsm` on boot (some Android kernels ignore `selinux=0` unless `CONFIG_SECURITY_SELINUX_BOOTPARAM` is enabled).

**Vendor hook & display modules:** Start from the pinned baseline module load order. Only trim Android-specific vendor hooks (`vh_cgroup.ko`, `vh_sched.ko`, `vh_mm.ko`) and display/touch modules (`exynos-drm`, `panel-*`, `sec_touch`, `ftm5`) *after* USB, charging, and suspend are verified on hardware so we can attribute any regression immediately.

---

### 3. Boot Chain, Partitions & A/B Slot Safety (`raven`)

Pixel 6 Pro uses **Android Boot Image Header v4** (`mkbootimg --header_version 4`), A/B slots (`_a` / `_b`), LZ4-compressed ramdisks, and **no `init_boot` partition** (`init_boot` was introduced on Pixel 7).

| Partition | Size | Role in `headless-phone` |
|---|---|---|
| `boot_a` / `boot_b` | 64 MiB | Custom `Image.lz4` + our minimal BusyBox initramfs (loads UFS/SoC boot modules, resolves GPT `PARTNAME` to mount `userdata`, `switch_root` to `/sbin/init`). |
| `vendor_boot_a` / `vendor_boot_b` | 64 MiB | Concatenated DTBs (`gs101-a0.dtb` + `gs101-b0.dtb`), bootconfig, kernel cmdline, and a matched minimal vendor ramdisk. *(In Header v4, the bootloader concatenates `vendor_boot` ramdisk followed by `boot` ramdisk; generic `/init` overlays the same path, but stale vendor modules or bootconfig in a mismatched `vendor_boot` will still interfere. Always flash and test `boot`, `vendor_boot`, and `dtbo` as a matched set.)* |
| `dtbo_a` / `dtbo_b` | 16 MiB | `dtbo.img` built by Kleaf. |
| `vbmeta_a` / `vbmeta_b` (+ `vbmeta_system`, `vbmeta_vendor`) | 64 KiB each | Inspect stock chained AVB descriptors first; apply `--disable-verity --disable-verification` only to the `vbmeta` partitions required by the unlocked baseline. |
| `super` | ~7.95 GiB | **Preserved untouched** (contains stock `vendor` with firmware blobs and Android vendor libs for future `libhybris` camera/NPU support). Never overwritten by routine flashes. |
| `userdata` | ~110+ GiB | **The OS rootfs, Debian on `raven`** (`ext4`, `LABEL=headless-root`), flashed as a sparse image (`img2simg`) and expanded to fill the partition on first boot (`resize2fs`). Also holds the optional injected `cloud-init` NoCloud seed. |
| `metadata` | 16 MiB | **Do not touch.** Android's GS101 fstab stores `userdata` metadata-encryption keys under `/metadata/vold/metadata_encryption`; overwriting it corrupts Android state. |
| `misc` | 1 MiB | **Keep intact** — read by bootloader (BCB) for reboot commands (`bootonce-bootloader`); Tensor Pixels store A/B slot state in `devinfo`, not `misc`. |
| `devinfo` | 4 MiB (LUN `sdd1`) | Google Tensor `devinfo_t` (`DEVI` v3.3+): stores A/B slot retry counters and flags (`active`, `successful`, `unbootable`, `fastboot_ok`) at offset `0x30`/`0x34`. |

**Critical initramfs detail:** BusyBox + `devtmpfs` does **not** automatically create Android's `/dev/block/by-name/*` symlinks. Our initramfs `init` script must scan `/sys/block/*/uevent` (or run `mdev`/udev rules) matching `PARTNAME=userdata` / `PARTNAME=super` (or filesystem `LABEL=headless-root`) to locate partitions deterministically.

**Critical A/B & rollback caveats:**
- **A/B protects boot images only — `userdata` is shared.** Flashing Debian to `userdata` wipes Android's user data, so returning to stock Android requires a factory restore/wipe (Google factory image). Both slots should hold rollback-compatible bootloaders, with one slot kept as a known-good boot set during kernel iteration.
- **Slot-success marking & UFS Boot LUN switching (verified on `raven`).** Pixel A/B bootloaders decrement the active slot's retry counter on every boot until userspace marks the slot successful (Android's `update_engine` / `bootctl`). Without this, Debian will exhaust retries after a few reboots and the bootloader will automatically roll back to the other slot. On Google Tensor (`gs101+`), verified live on `raven` (`slider-17.0-15681480`), A/B slot metadata lives in `PARTNAME=devinfo` (`devinfo_t` v3.15 at offset `0x30`/`0x34`), whereas legacy AOSP devices use `misc` BCB. `mark-boot-ok` verifies `ssh.service` plus a usable global IP on a carrier-up (`LOWER_UP`) default-route uplink (or carrier-up non-virtual link in routerless setups, excluding `NO-CARRIER` `docker0` and container/overlay bridges) and checks `androidboot.bootloader` against `BOOTCTRL_ALLOW_BOOTLOADERS` before marking `DEVINFO_FLAG_SUCCESSFUL=1`. Verified live across 6 consecutive cold boots (`slot-successful:b=yes`, `retry_count` held steady); note that on the next boot after `successful=1` is set, ABL advances the device-wide, one-way anti-rollback counters to the booted bootloader's level (observed `ap-ar-ns` 5→6, `ap-ar-s` 2→3), reaching the same end state as stock BootControl — bootloaders or factory images below `ns=6/s=3` will no longer boot on either slot, so both A/B slots must share the pinned bootloader. For cross-slot A/B switching (`os-upgrade --slot-policy inactive-ab` and rollback), GS101 BL1/BL2/ABL select the boot slot from UFS `bBootLunEn` (`/sys/devices/platform/14700000.ufs/pixel/boot_lun_enabled`: `1` = Boot LUN A / slot `_a`, `2` = Boot LUN B / slot `_b`) in addition to `devinfo` — writing `devinfo` alone causes ABL on the old Boot LUN to revert `devinfo` back to the prior slot. `headless_bootctrl.py` therefore validates that `pixel/boot_lun_enabled` is readable (`1` or `2`) and agrees with `devinfo` before mutating anything, writes and read-back verifies `devinfo` first, then writes and read-back verifies `pixel/boot_lun_enabled`. If the LUN write or read-back fails, it inspects the LUN, attempts compensating restoration, and reverts `devinfo` only after confirming the original LUN is intact; whenever either state remains unknown or the two disagree, `os-upgrade` treats the active slot as indeterminate, preserves staged modules and recovery journals, and blocks automatic cleanup. Verified live end-to-end across both `same-slot` and `inactive-ab` (`_b` ↔ `_a`) cold-boot OTA + rollback cycles on `raven` Unit 3 (`slider-17.0-15681480`).

---

### 4. USB-C Networking, Dual-Role Recovery & Wi-Fi

#### Wired over USB-C (Primary, Zero-Config)
`headless-phone` targets standard **USB-C Ethernet adapters, USB-C hubs, and USB-C PD pass-through docks** (1 Gbps and 2.5 Gbps Realtek, ASIX, and CDC-ECM/NCM NICs):

- **USB Role & GS101 Host Mode:** Pixel 6 Pro acts as **USB Host (DFP)** via `dwc3-exynos-usb.ko`, `xhci-exynos.ko`, `phy-exynos-usbdrd-super.ko`, and `tcpci_max77759.ko`. On GS101, `dwc3-exynos-otg` gates USB Host mode on `aoc_core` booting `/vendor/firmware/aoc.bin` and `aoc_usb_driver` signaling host readiness (`dwc3_otg_host_ready`), so AoC modules are deferred via `90-headless-vendor-fw.conf` (`options aoc_core aoc_autoload_firmware=1`) and loaded by `mount-vendor` once `/vendor` mounts read-only.
- **Drivers & Firmware:** `r8152.ko` (Realtek RTL8152 10/100 Mbps, RTL8153 Gigabit, and RTL8156/RTL8156B 2.5G, including `rtl8152_cfgselector_probe`), `ax88179_178a.ko` / `asix.ko`, and `cdc_ether.ko` / `cdc_ncm.ko` are compiled in GrapheneOS 6.1. The Debian rootfs includes `firmware-realtek` so firmware files such as `/lib/firmware/rtl_nic/rtl8153b-2.fw` and `rtl8156b-2.fw` are available for matching NIC revisions.
- **Unprogrammed NIC MAC caveat:** Some OEM/bare-board Realtek adapters without a burned eFuse/EEPROM MAC receive a random MAC from `r8152` on each attach. Assign a deterministic locally-administered MAC via a `systemd-networkd` `.link` rule if you need MAC-based DHCP reservations; separately, unique per-device mDNS hostnames let SSH clients reach the phone even when its IP address changes.
- **Default behavior:** `systemd-networkd` runs DHCPv4 (plus IPv6 SLAAC when the network advertises a suitable prefix) on matched wired/USB Ethernet interfaces (`en*`, `eth*`). Netplan-generated profiles assign route metric `100` to Ethernet and `600` to Wi-Fi (`100 < 600`, so the lower metric prefers wired over Wi-Fi), while the shipped unseeded fallback (`90-wired-dhcp.network`) leaves `RouteMetric` unset (`systemd-networkd` default `1024` for DHCPv4). `avahi-daemon` announces a **per-device unique hostname** (e.g., `raven-<short-serial>.local`) so multiple nodes on the same LAN never collide on mDNS.

#### USB-C Dual-Role Recovery (Plugged into a Laptop)
Because GS101's USB-C port is Dual-Role (DRP), a lightweight udev/systemd helper watches kernel USB data-role (`typec` `data_role`) and UDC state:
- **In `device` (UFP) role** (plugged into a host PC): bind a `configfs` USB gadget exposing `cdc_acm` serial console (`getty` on `/dev/ttyGS0`) and optional `cdc_ncm` link-local fallback.
- **In `host` (DFP) role** (plugged into a USB-C Ethernet adapter, hub, or PD dock): unbind the gadget so `xhci-exynos` / USB NIC drivers cleanly own the bus.

#### Wi-Fi (`bcmdhd4389`) — Dedicated Bring-Up Gate
- Driven by `bcmdhd4389.ko` over PCIe (`pcie-exynos-gs.ko`, `pcie-exynos-gs101-rc-cal.ko`) using `nl80211` / `wpa_supplicant`.
- **Firmware path caveat:** `bcmdhd4389` may open firmware, board calibration (`bcmdhd.cal`), regulatory (`clm_blob`), and MAC/NVRAM files via explicit driver paths (e.g., `/vendor/firmware/...`) rather than exclusively through `request_firmware()` / `firmware_class.path`. Trace the exact paths in the pinned `bcmdhd4389` Kconfig/source and make those files available *before* module probe (mounting stock `vendor` read-only or symlinking `/vendor/firmware`).
- Wi-Fi-only first boot is gated on proving scan, WPA2/WPA3 association, reconnect, and resume through `nl80211` without Android's Wi-Fi HAL (or reproducing any required init steps explicitly).

---

### 5. SSH Access & Optional Pre-First-Boot Provisioning

First-boot usability is a hard requirement: a user must be able to flash an image, plug the phone into a USB-C Ethernet adapter or dock, and **SSH straight in on first boot** without extra ceremony.

- **Zero-config stock flash (works immediately over SSH):**
  - The base image ships with `openssh-server` enabled, `PasswordAuthentication yes`, and a default admin user (`admin` with passwordless `sudo` and a documented default password `headless`; `<= v0.6.0` releases used `pixel`).
  - On first boot, unique SSH host keys, a unique `/etc/machine-id`, and a unique default hostname (`raven-<short-serial>`) are generated before `avahi-daemon` and `sshd` start, so all three nodes advertise distinct `<hostname>.local` names with no collisions.
  - Wired DHCP + mDNS + SSH work out of the box with zero extra files.
- **Optional pre-first-boot config (`cloud-init` NoCloud seed — same path for SSH & Wi-Fi):**
  - Users can optionally supply a custom **username, password, and/or SSH public key** alongside Wi-Fi credentials, hostname, or static IP via the same provisioning interface (`tools/flash.py --password ... --ssh-key ...` or `--config node.yaml`).
  - Instead of repurposing `metadata`, `tools/mkconfig.py` / `tools/flash.py` writes standard `cloud-init` NoCloud files (`user-data`, `network-config`, `meta-data` with a unique `instance-id`) into `/var/lib/cloud/seed/nocloud/` inside the per-device `userdata` image prior to `img2simg` + `fastboot flash userdata`. On Arch images the network settings are NetworkManager profiles in `user-data`; `network-config` then only stops `cloud-init` from adding its own.
  - If the user sets a custom password or SSH key in config, it overrides the default credentials; disabling password auth (`ssh_pwauth: false`) is strictly opt-in for users who want key-only access.
  - **Reprovisioning without wiping `userdata`:** Done either over SSH (push updated config / bump `instance-id` + `cloud-init clean --reboot`) or via the USB `cdc_acm` recovery console (which also recovers from malformed seeds or broken static IPs).
  - **Release hygiene:** Operator Wi-Fi secrets, personal passwords, and private SSH keys stay in local per-node config files and are never baked into CI release artifacts. Only accept seeds from flash-time operator provisioning or authenticated SSH/recovery.

---

### 6. Power, Thermals, Sleep States & Headless Reliability

- **Powering alongside wired USB-C networking:** For 24/7 operation while acting as a USB Host:
  - **USB-C PD pass-through dock/hub (Gigabit dock verified on `raven` as USB host + PD sink):** Enables single-cable power, wired Ethernet, and USB peripherals when the dock supports keeping the phone in USB Host (DFP) data role while sinking USB-C PD power (which may involve a PD `DR_SWAP` negotiation depending on the dock controller).
  - **Qi wireless charging pad** (`p9221.ko`, rated by Google up to 12 W with Qi-certified EPP chargers): Keeps the USB-C port dedicated to bus-powered or non-PD USB-C Ethernet adapters — the actual Debian net charging rate under sustained CPU + wired Ethernet load remains open to measure over a long soak.
- **Battery swelling protection:** A systemd service configures `google-battery.ko` / `google-charger.ko` sysfs limits on boot to cap charge around **60–70%**. Must test behavior across reboot, dead-battery recovery, charger removal/reattach, and service failure (fail safe so the phone doesn't refuse to boot or overcharge).
- **Sleep states & frequency scaling:** Load `exynos-acme.ko` (cpufreq), `exynos-cpupm.ko` / `exynos-cpuhp.ko` / `exynos-pm.ko`, `gs_acpm.ko`, `exynos-pd*.ko`, `gs_thermal.ko`, and `gs101_spmic_thermal.ko`. Keep automatic suspend **disabled** until link recovery (`r8152` / `bcmdhd4389`) and wake behavior (RTC `rtc-s2mpg10.ko` / network wake) are verified.
- **Power telemetry & watchdog:** Expose per-rail power telemetry via `s2mpg10-powermeter.ko`, `s2mpg11-powermeter.ko`, and `odpm-whi.ko`. Wire `s3c2410_wdt.ko` to systemd (`RuntimeWatchdogSec=30s`) so a wedged headless node auto-reboots.
- **Serial debug during bring-up:** USB configfs `cdc_acm` (`0525:a4a7` -> `/dev/ttyGS0`) works on any stock USB-C cable with no hardware adapter; opt-in hardware UART (`fastboot oem uart enable` + `earlycon=exynos4210,mmio32,0x10A00000 console=ttySAC0,115200n8`) and `pstore`/ramoops (`dss.ko`) remain available for early-kernel panic triage. Note that `s3c2410_wdt.ko` must load in Stage 1 so `CONFIG_WATCHDOG_HANDLE_BOOT_ENABLED` keeps ABL's ~180s hardware watchdog petted.

---

### 7. Hardware Subsystems & Zero-Blob Bionic Architecture

All Pixel 6 Pro (`raven`) hardware subsystems are accessible directly on vanilla Debian 13 arm64 without Android `init`, `servicemanager`, or redistributing proprietary binaries. Subsystems fall into two clean tiers:

1. **Pure Linux kernel interfaces (zero Android libraries):**
   - **Exynos MFC (`/dev/video6` decode, `/dev/video7` encode) & SMFC JPEG (`/dev/video12`):** Direct V4L2 M2M (`DMA-BUF` on MFC, `USERPTR` on SMFC) loading `/vendor/firmware/mfc_fw.bin`.
   - **Stereo Audio (`google,aoc-snd-card`) & Haptics (`CS40L25A`):** Deferred module loading (`aoc_channel_dev`, `aoc_char_dev`, `aoc_control_dev`, `haptics_cs40l2x`, `snd_soc_cs40l2x`, `aoc_alsa_dev`) after `/vendor` mounts enables ALSA MMAP playback/capture on dual `CS35L41` speakers + 3× MEMS mics and precision LRA haptics.
   - **Wireless Radios:** `bcmdhd4389` Wi-Fi 6E (`nl80211`), `BCM4389C1` Bluetooth 5.2 (`/dev/ttySAC16` FastDownload `BCM.hcd` → native `hci0`), `ST21NFC` bare-metal NCI 2.0 (`/dev/st21nfc`), and Qorvo `DW3000` 8 GHz UWB (`wpan0` 6LoWPAN + `mcps802154_region_fira`).
   - **Optics, Power & Platform:** ST `VL53L3` laser ToF (`stmvl53l1` → `/dev/ispolin_ranging1` + `/dev/input/event*`), TI `LM3644TT` dual-LED torch (`/dev/lwis-flash-lm3644` LWIS ioctl), Renesas `P9412` Qi RX/TX (`p9221`), 16-rail `s2mpg10/11-odpm` power meters, `/dev/kvm` EL2 virtualization, `/dev/hwrng`, and `gpio_keys` physical buttons.
2. **Ephemeral read-only bionic runtime (zero Android init / zero blob redistribution):**
   - Subsystems with proprietary vendor userspace libraries (**Edge TPU** `tools/tpu/`, **Camera ISP** `tools/camera/`, **Mali-G78 MP20 OpenCL 3.0** `tools/gpu/`, **AoC Context Hub 38 Sensors** `tools/sensors/`, and **BCM47765 L1+L5 GNSS** `tools/gnss/`) extract only `linker64`, `libc.so`, `libm.so`, `libdl.so` (from `com.android.runtime.apex`) plus ~490 KiB–1.2 MiB of read-only `/system/lib64/*.so` libraries directly from the device's own `super` partition into `/run/headless-{tpu,camera,bionic}` at runtime, then immediately tear down all temporary DM/loop mounts. Tiny pure-C freestanding shims compiled from open source in `tools/` replace Binder/wakelock/RIL/metrics calls so vendor HALs execute natively under Debian.
   - **Critical AoC module ordering:** `aoc_channel_dev` **must** load before `aoc_char_dev` (enforced in `devices/{raven,oriole}/device.env`) so `com.google.usf` binds to the `aoc_chan` channel-multiplexer driver (`AOCC_CMD_OPEN_CHANNEL`) rather than the catch-all `aoc_char` driver.

---

### 8. Tensor G5 Architecture & Live Findings (`rango` / Pixel 10 Pro Fold)

Verified live on Pixel 10 Pro Fold (`rango`, `MP1.0`, `deepspace-17.4-16433848`, 16 GiB Micron LPDDR5, 512 GiB Micron UFS 4.0 ZUFS) running Debian 13 (`trixie`) arm64 + GrapheneOS `kernel_pixel` `17-qpr2-muzel` (**Linux `6.18.66 LTS`**):

- **Kernel & ABL constraints (`devices/rango/kernel.fragment`, `kernel/patches/grapheneos-6.18/`):**
  - Preserves hardware MTE (`bootloader.pixel.MTE_FORCE_ON`, `CONFIG_SLAB_CANARY=n`) and `CONFIG_RANDSTRUCT_FULL=y` (with `0006-kbuild-sync-randstruct-hash-with-localversion.patch` keeping the randstruct seed synchronized with localversion).
  - Disables `CONFIG_DEBUG_INFO_BTF` / `CONFIG_DEBUG_INFO_BTF_MODULES` so the uncompressed kernel `Image` is ~34 MiB, safely under `deepspace` ABL's 40 MiB limit.
  - 6 clean backend-scoped patches in `kernel/patches/grapheneos-6.18/` (standard Linux INET sockets, `bcmdhd` netdev type-confusion guard, `devtmpfs` for Debian, `ipc_ns` export for Rust Binder, `ufs-google` power-domain null check, and Kbuild randstruct hash sync).
- **5-Partition Header v4 & ZUFS Storage Layout:**
  - `boot.img` (`Image.lz4`), `init_boot.img` (BusyBox + `/init`), `vendor_boot.img` (vendor cmdline + bootconfig), `vendor_kernel_boot.img` (`lga-a0.dtb` + `lga-b0.dtb` + 130 Stage-1 early-boot modules), `dtbo.img` (`lga-rango-*.dtbo`), plus `vbmeta` (empty AVB0 disabled flags) and `userdata`.
  - The 512 GiB Micron UFS 4.0 ZUFS device exposes a **31.3 GiB conventional non-zoned `userdata` partition** (expanded online by `firstboot-setup` `resize2fs` to 31 GiB ext4 for Debian 13) alongside a separate **427.5 GiB `host-managed` ZUFS block device (`/dev/sde`)**.
- **Zero-Blob Deferred `/vendor` Binding & Dual-OLED / Hinge Handling:**
  - All Tensor G5 firmware (`usb_phy_fw_2.27.0.bin`, `fw_bcmdhd.bin_4390_b1`, `edgetpu-buenos.fw`, `gxp-ganymede.fw`, `aoc.bin`, `rgx.fw.signed.*`, `u100FwUpdate.bin`, `kepler.bin`, `BCM.hcd`) remains read-only on `super/vendor_{a,b}` via `mount-vendor.service` (`dm-linear`). Deferring `google-usb-phy` + `dwc3-google` (`c400000.dwc3`, paired with `max77759tcpc-spmi`) until after `/vendor` mounts gives a working USB-C CDC ACM console without packing `usb_phy_fw_2.27.0.bin` into ramdisks.
  - `display-off@card1` disables both OLED panels via DRM KMS (`panel-gs-rgea` 2152×2076 inner + `panel-gs-rgeb` 1080×2364 outer -> `powered off 2 display connector(s)`).
  - Dual `google_wdt` watchdogs (`/dev/watchdog0`, `/dev/watchdog1`), dual-battery `brownout-guard` (`battery` + `dualbatt` + `maxfg_base` + `maxfg_secondary`), `charge-limit` (`55–70%`), 32-rail `cpm:ODPM` `power-metrics`, and `hall_sensor` (`/dev/input/event1` `SW_LID`) paired with `/etc/headless-phone/logind/90-headless-phone.conf` (`HandleLidSwitch=ignore`, symlinked into `/run/systemd/logind.conf.d/90-headless-phone.conf` at early boot via `/etc/tmpfiles.d/90-headless-logind.conf` for 1-step OTA allowlist compatibility) keep the folded server online 24/7.
- **Verified Subsystems & Explicit Caveats:**
  - Live-verified (`25/26` onboard subsystems via `hw-status`, matching `17-qpr2-muzel` Dec 2026 QPR2 stock `super/vendor`): `dockerd` 29.10.1 (`overlayfs`, cgroup v2), `/dev/kvm`, `/dev/hwrng`, Wi-Fi 7 (`bcmdhd4390`, 2.4/5 GHz), Bluetooth UART (`3a322000.uart` `/dev/ttyS2`, `goog-dw-apb-uart` + `nitrous` + `BCM.hcd`/`BTFW_B.hcd`), NFC (`st21nfc`), UWB (`u100` FiRa UCI `/dev/uci` + 5 regional cal JSONs), Binder-free SLSI GNSS (`gnssif` + `gnss_spi` + `gnssd`, `/dev/gnss_ipc`, 155-key `gps.cfg`), **PowerVR DXT-48-1536 OpenCL 3.0 GPU** (`pvrsrvkm` `34f00000.gpu0` + `gpu_pf_state`, RGX ABI 41, `831.36` FP32 GFLOPS / `12.57 GB/s` SAXPY), **AoC DSP** (`aoc_core` -> 58 live AoC USF sensors via `sensors-ctl` + `aoc_alsa_dev` dual CS35L43 stereo amps/mics at `1071.39×` SNR), **Buenos Edge TPU** (`buenos` `/dev/edgetpu-soc`, `tpu-ctl` `411.2 FPS` MobileDet + `lm-ctl` LiteRT-LM Gemma 3 1B-IT at `209.8` prefill / `10.7` decode tok/s), **GXP Aurora DSP** (`gxp` `/dev/gxp`, `gxp-ctl` MCU boot + DVFS to `230.4 MHz`), **Chips&Media WAVE6 VPU** (`vpu.ko` + `samsung_dma_heap`, `/dev/vpu`, `mfc-encode`/`mfc-decode` H.264/HEVC/VP9/AV1), **all 5 Dublin ISP cameras** (`camera-ctl` single + dual concurrent `stream-multi` + Frigate NVR), LM3644TT torch (`/dev/lwis-flash-lm3644`), direct 8×8/4×4 VL53L8CX laser ToF (`tof-range` over `/dev/lwis-tof-tarasque`), `cs40l26_input` `EV_FF` haptics (`/dev/input/event2`), CPS4041 `google_wlc` Qi2 RX (RTX not supported in hardware), `gpio_keys`, and foldable hinge Hall switch (`hall_sensor`).
  - **Vendor firmware ABI matching:** PowerVR DXT GPU (`pvrsrvkm` RGX ABI 41) and AoC DSP require stock `super/vendor` matching **`17-qpr2-muzel` Dec 2026 QPR2** (older vendor firmware produces non-fatal `PVRSRV_ERROR_FW_IMAGE_MISMATCH` / AoC signature mismatch logs; update stock Pixel firmware safely via `tools/update-firmware.py`).
  - **A/B boot control:** `BOOTCTRL_BACKEND="devinfo"` is verified live on `deepspace-17.4-16433848` (`8 KiB` `devinfo` v3.19, active-slot `mark-boot-ok` + same-slot OTA) with `BOOTCTRL_ALLOW_SLOT_SWITCH="0"` keeping cross-slot OTA slot switching disabled until UFS boot LUN switching and cold-boot slot rollback are verified live.
  - **VPU / dedicated JPU:** Tensor G5 WAVE6 VPU uses a custom `/dev/vpu` ioctl driver (wrapped by `mfc-encode` / `mfc-decode`) and the SoC has no dedicated hardware JPEG unit (`hw-jpeg` reports unsupported cleanly).

---

### 9. Mainline Qualcomm SM8150 Architecture & Live Findings (`flame` / Google Pixel 4)

Verified live on Google Pixel 4 (`flame` MP1.0, stock Android 13 `TP1A.221005.002.B2`, ABL `c2f2-0.5-8906123`, 6 GiB RAM, 128 GiB UFS 2.1) running Debian 13 (`trixie`) arm64 + Docker CE on **mainline Linux `v7.3.8`** (see [`devices/flame/README.md`](../devices/flame/README.md)):

- **Header v2 + AVB Hash Footers + Clean Patch Split (`devices/flame/patches/`):**
  - 4 upstreamable patches (`0001`–`0004`: `sm8150.dtsi` Venus/ADSP/APR/PRNG, SM8150 Iris1 Venus 5.4 driver + GDSC lifecycle fix, `sdm845` `TERTIARY_MI2S_RX` + CS35L36 stereo support, `sm8150-google-flame.dts` with `panel-reset-hog` `GPIO_67=0`) kept strictly separate from 2 downstream ABL compatibility patches (`0005` `qcom,msm-id`/`board-id`, `0006` `text_offset=0x80000`).
  - Packages `Image.gz` + gzip ramdisk + base DTB into Header v2 `boot.img` (64 MiB) and a 2-entry no-op `dtbo.img` (8 MiB, MP1.0 + DVT), both padded with AVB v1.0 SHA-256 hash footers (`AVB_HASH_FOOTER=1`).
- **A/B Boot Control (`gpt-ab`) & Same-Slot OTA:**
  - Qualified live across 3 consecutive cold boots on `c2f2-0.5-8906123` (`BOOTCTRL_BACKEND="gpt-ab"`, `BOOTCTRL_ALLOW_SLOT_SWITCH="0"`). `headless_bootctrl.py` updates both primary and backup GPT headers cleanly (handling Pixel 4 ABL's `backup_hdr.partition_entry_lba == 2` layout) so `slot-successful:b` stays `yes` and `slot-retry-count:b` never decrements while stock Android on slot `a` stays untouched. Same-slot `os-upgrade` apply + cold boot + rollback + cold boot and live Chromium WebUSB browser installation are both verified.
- **Zero-Blob SM8150 Firmware Staging & Verified Peripherals:**
  - `mount-vendor` reads strictly read-only from `super/vendor_<slot>` (with read-only LP fallback to `vendor_a` when `vendor_b` is empty in stock Pixel 4 `super`) and active-slot `modem_<slot>`, staging ADSP/CDSP/MPSS/Venus/Adreno 640/WCN3998 Wi-Fi & BT firmware without touching `persist` or OEM calibration partitions, and generating deterministic per-device `wlan0` MAC and `hci0` BD_ADDR from `/etc/machine-id`.
  - Live-verified: early OLED shutoff (`GPIO_67`, ~1.3 W reduction and positive PC USB charging), `qcom_wdt`, `max1720x` fuel gauge + SM8150 `btop`, Wi-Fi 5 (`ath10k_snoc`), BT 5.0/BLE (`hci0`), Adreno 640 headless DRM render (`separate_gpu_kms=1`), **Qualcomm Venus 5.4 VPU** (`mfc-decode` H.264/HEVC/VP8/VP9, `mfc-encode` VP8, stable `/dev/qcom-venus-decoder` udev symlink + automatic Frigate `h264_v4l2m2m` decode), dual CS35L36 stereo speakers (`audio-ctl`), ST54J I2C NCI 2.0 NFC (`nfc-ctl`), QMI LOC GNSS (`gnss-ctl`), PM8150L dual-tone torch (`flashlight`), buttons (`hw-buttons`), USB-C OTG + PD 3.0 + `ttyGS0`, and live Kismet + Frigate examples.
- **Proven Unavailable Hardware:** EL2 KVM (QTEE/ABL drops to EL1), `/dev/hwrng` (`qcom,prng-ee` DRBG), Knowles IA8508 mics, CS40L25A haptics, IDT P9221 Qi, Spectra 380 cameras/ISP, SLPI CHRE sensor hub, Pixel Neural Core/Soli/Titan M/eSE (documented with exact kernel evidence in [`devices/flame/README.md`](../devices/flame/README.md)).

---

## Open Technical Questions (To Validate on Hardware)

1. ~~**Bootloader unlockability of remaining broken-screen Pixels:**~~ **Resolved on `raven` Units 1, 2 & 3** — all three Pixel 6 Pro units (`slider-17.0-15681480`) are unlocked and running Debian 13, with Unit 3 additionally verifying Stage 7 `same-slot` and `inactive-ab` (`devinfo` + UFS `pixel/boot_lun_enabled`) OTA apply & cold-boot rollback across both `_a` and `_b`, plus live Chromium WebUSB browser installation.
2. ~~**Stock `vendor` access from Linux:**~~ **Resolved on `raven` & `rango`** — `mount-vendor` parses & SHA-256-verifies AOSP `liblp` geometry/metadata in `super` and mounts `vendor_<slot>` via a block-level read-only `dm-linear` mapping (`/dev/mapper/headless-vendor`, `ro=1`).
3. ~~**A/B slot-success marking from Debian:**~~ **Resolved on `raven`, `rango`, & `flame`** — Tensor Pixels store A/B state in `PARTNAME=devinfo` (`DEVI` v3.15 on `raven` gated by `slider-17.0-15681480`; `DEVI` v3.19 on `rango` gated by `deepspace-17.4-16433848`), while Snapdragon Pixel 4 (`flame`) uses `BOOTCTRL_BACKEND="gpt-ab"` (`c2f2-0.5-8906123`).
4. ~~**BCM4389 Wi-Fi on plain Linux:**~~ **Resolved on `raven`** — `bcmdhd4389` loads cleanly once `/vendor` is mounted read-only; dual-band 2.4/5 GHz WPA2-PSK association, DHCP, mDNS, and SSH work through standard `Netplan` + `wpa_supplicant` + `systemd-networkd` with zero Android HALs.
5. **USB-C host Ethernet + Qi charging power budget:** Measure net battery charge rate on hardware with Qi (`p9221.ko`) charging while `dwc3-exynos-usb` sources VBUS in USB Host mode to a bus-powered USB-C Ethernet adapter under sustained CPU/network load (idle OLED-off draw already measured at `0.22–0.27 W`).
6. **Tensor G5 (`rango`) remaining cross-slot OTA gate:** Verify UFS boot LUN switching and cold-boot slot rollback on `deepspace` before enabling `BOOTCTRL_ALLOW_SLOT_SWITCH="1"` (active-slot `devinfo` `mark-boot-ok`, same-slot OTA, PowerVR DXT GPU, AoC DSP + 58 USF sensors, WAVE6 VPU, all 5 Dublin ISP cameras, Buenos Edge TPU + LiteRT-LM, GXP DSP, and VL53L8CX ToF are all verified live).
