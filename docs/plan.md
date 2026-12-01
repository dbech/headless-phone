# headless-phone: Build & Bring-Up Plan

Status: draft rev 2, 2026-12-01 (updated after technical review).

## Target Repo Layout

```
headless-phone/
  docs/
    architecture.md          # System design, multi-device strategy, and hardware notes
    plan.md                  # This bring-up and implementation plan
  devices/
    raven/
      device.env             # Pixel 6 Pro (GS101): Kleaf target, Header v4, partitions, cmdline
      modules.boot           # Curated first-stage .ko list for initramfs
    <codename>/              # Additional GrapheneOS Pixels (6–10+) or mainline phones (e.g. flame)
  kernel/
    VERSIONS.env             # Pinned commits/tags (kernel_pixel_6.1, Kleaf, factory baseline)
    headless.fragment        # Shared Kconfig additions (systemd, Docker, iptables-nft, USB net)
    patches/                 # Minimal patches per kernel backend
    build.sh                 # Dispatches Kleaf (grapheneos-6.1/6.18) or mainline kernel builds
  initramfs/
    init                     # BusyBox PID 1 (GPT PARTNAME discovery, boot modules, switch_root)
    build.sh                 # Packages matched boot/vendor_boot/(init_boot) images per device.env
  rootfs/
    build.sh                 # Builds device-agnostic Debian arm64 base rootfs (no secrets baked in)
    overlay/                 # systemd-networkd, sshd, avahi, USB DRP helper, slot-success, charge-cap, watchdog
  tools/
    mkconfig.py              # Optional: YAML -> cloud-init NoCloud seed dir (Windows + Linux, rootless)
    flash.py                 # Host flasher: injects optional password/SSH key/seed into userdata, wraps fastboot
```

---

## Phase 0: Hardware Triage & Baseline Capture (All 3 Pixel 6 Pros)

Goal: Verify which of the 3 broken-screen `raven` units can be unlocked, establish a reproducible firmware baseline, and document recovery before wiping anything.

- [ ] **Warning / backup check:** Unlocking the bootloader and later flashing Debian to shared `userdata` wipes all Android user data. Keep the official Google `raven` factory image zip + `flash-all` restore steps verified on hand before touching any unit.
- [ ] Test each phone's display state:
  - Partially visible screen → attach USB-C OTG mouse, enable Developer Options → **OEM unlocking** (and USB debugging).
  - Blank screen with existing ADB authorization → drive via `scrcpy`.
  - Completely dead display with no ADB and locked bootloader → mark as spare parts (Pixel 6 Pro has no USB-C DisplayPort Alt Mode). For an unlocked or unlockable phone with a fully blank display, verify how to confirm the unlock prompt selection reliably (or attach a temporary donor display) rather than guessing blind.
- [ ] Boot each unlockable phone into bootloader (`Volume Down + Power` or `adb reboot bootloader`) and record `fastboot getvar all` (active slot, bootloader version, partition sizes, baseband).
- [ ] Unlock bootloader (`fastboot flashing unlock`).
- [ ] Verify the actual Google factory image build ID that matches GrapheneOS's pinned `17-qpr2` 6.1 kernel (don't assume dates without checking `board-info.txt` / GrapheneOS release notes), flash that baseline across **both** A/B slots so both slots have rollback-compatible bootloaders, and record all versions in `kernel/VERSIONS.env`.
- [ ] Unpack the stock baseline `boot.img`, `vendor_boot.img`, `dtbo.img`, and `vbmeta*.img` with `unpack_bootimg.py` + `avbtool info_image` to capture exact Header v4 fields, DTB ordering, DTBO layout, cmdline, bootconfig, and chained AVB descriptors.
- [ ] **Designate roles:** Unit 1 = primary bring-up, Unit 2 = known-good/backup once working, Unit 3 = spare or parallel mainline Linux test unit.

**Exit criteria:** At least one unlocked Pixel 6 Pro on a pinned, verified factory baseline across both A/B slots, with `fastboot getvar all` and unpacked stock boot headers archived.

---

## Phase 1: Baseline First Boot → Custom 6.1 Kernel + Minimal Linux Shell

Goal: Separate "can we boot our own initramfs on `raven`?" from "did our Kconfig delta break anything?", then verify a clean Docker-ready 6.1 kernel with a working USB recovery console.

### 1A. Unmodified Baseline Boot (Before Any Kconfig Changes)
- [ ] Provision a Linux x86_64 build host (local Linux box, WSL2, or `self-hosted CI` with ~40+ GB free disk).
- [ ] Clone `https://gitlab.com/grapheneos/kernel_pixel_6.1.git -b 17-qpr2 --recurse-submodules`, pin exact SHAs in `kernel/VERSIONS.env`, and verify an unmodified `KLEAF_REPO_MANIFEST=aosp_manifest.xml ./build_raviole.sh` succeeds.
- [ ] Build a minimal BusyBox initramfs (`initramfs/build.sh`) packaged as a **matched `boot.img` + `vendor_boot.img` + `dtbo.img` set** (Header v4, LZ4 ramdisk, matching unpacked stock header/DTB fields) — do **not** rely on `fastboot boot` alone since it cannot validate a replacement `vendor_boot` or `dtbo`.
  - Include `depmod` metadata and signed `.ko` modules from the unmodified baseline build (starting from the baseline `modules.load` order).
  - Resolve UFS partitions via GPT `PARTNAME` scanning (`/sys/block/*/uevent` or `mdev`) rather than assuming Android's `/dev/block/by-name/*` links exist automatically.
  - Bring up a USB `configfs` `cdc_acm` serial shell (+ optional `cdc_ncm`) when connected to a PC.
- [ ] Flash the matched boot set (plus required `vbmeta` flags if verified needed) to the **designated test slot** (e.g., `_b`, keeping stock Android boot images on `_a`).
- [ ] Verify inside the BusyBox shell:
  - UFS partitions (`userdata`, `super`) are discovered cleanly by `PARTNAME`.
  - `lsmod` and `dmesg` show zero unexpected symbol/signature/probe failures.
  - `pstore` / ramoops (`dss.ko`) panic-log capture works across a forced reboot.

### 1B. Apply `headless.fragment` & Validate Kernel
- [ ] Create `kernel/headless.fragment` enabling the `systemd`, Docker, `iptables-nft`, and USB networking Kconfig options from `docs/architecture.md`, and configure the Kleaf build so GKI kernel + GKI modules + `raviole` out-of-tree modules compile and sign together (disabling KMI ABI strict checks while validating symbol exports/CRCs/signatures).
- [ ] Update kernel cmdline: drop `cgroup.memory=nokmem`, add `systemd.unified_cgroup_hierarchy=1` and `selinux=0`, and retain GS101 hardware/DMA arguments until explicitly tested.
- [ ] Boot the custom matched boot set on the test slot and verify:
  - `/proc/cmdline` and `/sys/kernel/security/lsm` match expectations.
  - Docker's `check-config.sh` passes against the resolved `.config`.
  - No module signing or symbol errors across all loaded modules.

**Exit criteria:** Custom GrapheneOS 6.1 kernel boots cleanly on `raven` as a matched boot set, UFS partitions are visible, `check-config.sh` passes, and USB serial recovery shell works reliably.

---

## Phase 2: Headless Debian Rootfs, Wired DHCP (`usbc-switch`), SSH & Provisioning

Goal: Boot full Debian arm64 from `userdata`, connect to wired USB-C Ethernet / `usbc-switch` Rev A, acquire DHCP automatically, mark A/B slot success, and SSH in cleanly.

- [ ] Build a reproducible, **secret-free** Debian arm64 base rootfs (`rootfs/build.sh` via `mmdebstrap` / `debootstrap` + `qemu-user-static`, pinned Debian release) containing:
  - `systemd`, `systemd-networkd`, `systemd-resolved`, `bash`, `openssh-server`, `avahi-daemon`, `cloud-init`, `firmware-realtek`, `wpasupplicant`, `iw`, `ca-certificates`, `curl`, `kmod`, `iproute2`, `nftables`, `sudo`.
  - All compiled & signed `.ko` modules installed under `/lib/modules/<kver>/` with `depmod` run cleanly.
  - Default admin user (`pixel`, passwordless `sudo`, documented default password, `PasswordAuthentication yes`) so a stock flash is immediately SSH-accessible on first boot over wired DHCP.
  - First-boot unit generating **unique SSH host keys, unique `/etc/machine-id`, and a unique hostname (`raven-<short-serial>`)** before `avahi-daemon` and `sshd` start, plus `resize2fs` to expand `userdata`.
  - **A/B slot-success service** marking the active slot boot-successful once `multi-user.target` + networking are up (preventing bootloader slot rollback).
  - Default `systemd-networkd` `.network` matching wired/USB Ethernet (`en*`, `eth*`) with `DHCP=yes`.
  - Kernel USB data-role / UDC helper: binds `cdc_acm` (+ optional `cdc_ncm`) gadget in `device` role (laptop), unbinds in `host` role (`usbc-switch`).
- [ ] Build `tools/mkconfig.py` and `tools/flash.py` (Windows + Linux, rootless):
  - `flash.py` works with zero config flags (boots straight to DHCP + SSH with default credentials), and optionally accepts `--password`, `--ssh-key <pubkey>`, and/or `--config node.yaml` to inject a `cloud-init` NoCloud seed (`user-data`, `network-config`, `meta-data`) directly into the per-device `userdata` ext4 image before `img2simg` + `fastboot flash userdata` (leaving `metadata` untouched).
  - Document non-destructive reprovisioning (over SSH or USB `cdc_acm` recovery console without wiping `userdata`).
- [ ] **Wired & USB-C Rev A verification gate:**
  - Verify `fastboot flash` → cold boot → A/B slot marked successful across **5+ consecutive reboots** without slot rollback.
  - Verify **cold boot enumeration** of an RTL8156BG / `usbc-switch` Rev A port in **both USB-C plug orientations**, negotiated SuperSpeed rate, `rtl_nic/rtl8156b-2.fw` load, DHCP lease, `<hostname>.local` mDNS, and immediate first-boot SSH login (both stock zero-config password login and custom password / SSH key override).
  - Verify unplug/replug, laptop gadget ↔ `usbc-switch` host role transitions, and blank-chip behavior across all 4 `usbc-switch` ports (adding deterministic per-phone MAC rules if needed before eFuse programming).
  - Verify optional `cloud-init` provisioning (hostname, custom password / SSH key override, optional `ssh_pwauth: false`, static IP) and recovery from a malformed seed / bad static IP / same-instance reseed via USB recovery console. *(Wi-Fi seed testing waits for the Phase 3 Wi-Fi gate.)*

**Exit criteria:** Cold boot straight into Debian SSH over wired DHCP with unique per-node identities, confirmed A/B slot-success persistence, reliable USB host/device role switching, and working optional flash-time provisioning.

---

## Phase 3: Docker Runtime, Wi-Fi Gate, Power Budget & 24/7 Hardening

Goal: Meet every core Pi-replacement requirement and prove safe unattended 24/7 operation.

- [ ] **Docker runtime validation (pinned Docker Engine release):**
  - Install `docker-ce` (arm64); confirm storage backend (`overlay2` or containerd OverlayFS snapshotter on Engine 29+).
  - Exercise actual runtime features beyond `check-config.sh`: cgroup v2 memory limits (`--memory`), PID limits (`--pids-limit`), CPU quotas (`--cpus`), BPF device filtering (`--device` / default device isolation), seccomp profiles, container DNS resolution, bridge networking, `iptables-nft` NAT/masquerade, and published ports across a multi-container Compose stack.
- [ ] **Wi-Fi (`bcmdhd4389`) bring-up gate:**
  - Trace exact firmware, board calibration, regulatory (`clm_blob`), and MAC paths in the pinned `bcmdhd4389` source; supply `/vendor/firmware` (read-only mount of `super`/`vendor` or symlink) *before* module probe.
  - Identify and reproduce any required init/setup steps outside the kernel module.
  - Prove Wi-Fi scan, WPA2/WPA3 association, automatic reconnect, and resume via `nl80211` / `wpa_supplicant` + `systemd-networkd`.
  - **Only after Wi-Fi works standalone:** test pre-first-boot Wi-Fi credentials via `tools/mkconfig.py` + `cloud-init` NoCloud seed.
- [ ] **Power budget, Qi charging & battery safety (Rev A gate):**
  - Verify `google-battery.ko`, `google-charger.ko`, and `p9221.ko` (Qi wireless charging) while USB-C is in Host mode sourcing VBUS to `usbc-switch` Rev A.
  - **Measure net battery charge under sustained CPU + 2.5G network load** to confirm Qi keeps the phone net-positive (or document exact thermal/power ceiling). If testing a USB-C PD pass-through adapter, verify it keeps the phone in USB Host (DFP) data role while sinking power.
  - Implement and test 60–70% battery charge-cap service across: reboot, dead-battery recovery, charger loss/reattach, and service failure.
  - Expose ODPM per-rail power telemetry (`s2mpg10-powermeter.ko`, `s2mpg11-powermeter.ko`, `odpm-whi.ko`).
- [ ] **Module trimming, sleep states & watchdog:**
  - Now that USB, Wi-Fi, and charging are proven, trim unneeded display/touch/modem/Android-hook modules one group at a time and re-verify no regressions.
  - Confirm CPU frequency scaling (`exynos-acme.ko`), cpuidle, thermal throttling (`gs_thermal.ko`), and `s2idle` / `mem` suspend + RTC wake (`rtc-s2mpg10.ko`). Keep **automatic suspend disabled** until `r8152`/`bcmdhd4389` link recovery and wake behavior are proven.
  - Enable `s3c2410_wdt.ko` hardware watchdog via systemd (`RuntimeWatchdogSec=30s`) and verify automatic reboot from a simulated hang.
- [ ] **CI & Reproducibility:**
  - Wire kernel + secret-free Debian rootfs artifact builds into Home CICD (`self-hosted CI`).

**Exit criteria:** Unattended 48-hour soak test running Docker workloads over wired Ethernet (and Wi-Fi verified separately), net-positive power budget with charge capped at 60–70%, A/B slot stable, watchdog tested, and reproducible CI build artifacts.

---

## Phase 4: Wishlist Hardware (Cameras, Tensor Edge TPU, Novel Sensors)

Tackled incrementally after Phase 3 is stable, starting with one discovery test per subsystem:

- [ ] **Direct-from-Linux subsystems (lowest friction):**
  - ODPM power rails (`odpm-whi`) → Prometheus `node_exporter` textfile metrics.
  - Laser ToF (`stmvl53l1.ko`) and UWB (`dw3000.ko` / `mcps802154`) probe/read tests.
  - Hardware video codecs (`exynos_mfc.ko`, `bigwave.ko`) via V4L2/FFmpeg test.
- [ ] **Android-HAL subsystems (Cameras `lwis.ko`, Tensor Edge TPU `abrolhos.ko`, AoC `aoc_core.ko`):**
  - Run one kernel/firmware discovery test per device (`/dev/lwis-*`, `/dev/abrolhos`, `/dev/aoc*` with matching `/vendor/firmware`).
  - Preserve matching vendor/ODM libraries, HAL manifests, and required Android framework dependencies from stock `super`/`vendor`, then evaluate a minimal Android vendor container (LXC/Droidian-style with `/dev/binderfs` + `libhybris`) to expose cameras (RTSP/MJPEG) and Tensor Edge TPU (Google DarwiNN/NNAPI runtime) cleanly to Debian/Docker workloads.

---

## Parallel Track: Mainline Linux Watch (Unit 3)

- Periodically test Linaro's upstream GS101 kernel (`pixelscripts`, Linux 6.18+/7.x) on Unit 3 with the same Debian rootfs.
- Track upstream status of: BCM4389 Wi-Fi, USB-C PD/DRP (`tcpci_max77759`), charging (`max77759`/`p9221`), and GS101 cpuidle/suspend.
- Once those four work upstream, switch the matched boot set (`boot` + `vendor_boot`/DTBs) to mainline and drop the 6.1 vendor kernel fork.
