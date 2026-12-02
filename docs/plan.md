# headless-phone: Build & Bring-Up Plan

Status: active bring-up (Phase 0 & 1 complete on hardware; Phase 2 & 3 core verified on `raven`, 2026-12-02).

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

## Phase 0: Hardware Triage & Baseline Capture (`raven`)

Goal: Verify unlockable `raven` hardware, establish a reproducible firmware baseline, and document recovery before wiping anything.

- [x] **Warning / backup check:** Official GrapheneOS `raven-install-2026111800` factory image + signature archived locally (`build/factory/`); stock GrapheneOS preserved intact on slot `_a`.
- [x] Unlocked Unit 1 (`raven`, bootloader `slider-17.0-15681480`), captured `fastboot getvar all`, `lsmod`, `/proc/cmdline`, `/proc/bootconfig`, and `/vendor/firmware` inventory under `build/triage/`.
- [x] Flashed verified GrapheneOS `2026111800` baseline across both A/B slots and pinned exact commits/versions in `kernel/VERSIONS.env`.
- [x] Unpacked stock Header v4 `boot.img`, `vendor_boot.img`, `dtbo.img`, and `vbmeta.img` to capture exact page sizes, offsets, two-fragment ramdisk table (`platform` + `dlkm`), DTB ordering, cmdline, and bootconfig.
- [ ] Triage Units 2 & 3 when ready to expand beyond primary bring-up unit.

**Exit criteria:** MET on Unit 1 (`raven`).

---

## Phase 1: Baseline First Boot → Custom 6.1 Kernel + Minimal Linux Shell

Goal: Separate "can we boot our own initramfs on `raven`?" from "did our Kconfig delta break anything?", then verify a clean Docker-ready 6.1 kernel with a working USB recovery console.

- [x] Provisioned Home CICD (`self-hosted CI`, `ci/pipeline.json`, `ci/image/Dockerfile`, `ci/run.sh`) as canonical Kleaf kernel/boot build environment.
- [x] Pinned `kernel_pixel_6.1` + `kernel_common-6.1` (`17-qpr2`) in `kernel/VERSIONS.env`; verified matched Header v4 `boot.img` + `vendor_boot.img` + `dtbo.img` packaging via `initramfs/build.sh` (320 signed `.ko` modules, `79` boot modules in `dlkm` ramdisk).
- [x] Applied `kernel/headless.fragment` (`systemd`, cgroups v2, OverlayFS, Docker namespaces, `iptables-nft`, IPv4+IPv6 NAT, `r8152`, `CONFIG_WATCHDOG_HANDLE_BOOT_ENABLED=y`) + `kernel/patches/0001-allow-standard-linux-inet-sockets.patch` (removes GrapheneOS's hardcoded `AID_INET=3003` socket gate).
- [x] Verified live boot on `raven` slot `_b` in 13.5s to interactive BusyBox shell over USB CDC ACM (`0525:a4a7` -> `/dev/ttyGS0`): `79/79` requested boot modules (`95` loaded total, 0 signature/symbol failures), `/dev/watchdog0` keeping ABL's 180s watchdog alive indefinitely, UFS `sda1..27`/`sdd1` (`devinfo`) discovered by `PARTNAME`, programmatic fastboot reboot via `/dev/sda3` (`bootonce-bootloader\0`).
- [x] Booted CI build `86779f9` on slot B with the matching signed modules. The build passed all 70 fragment checks, including IPv6 NAT and MASQUERADE. On Debian, UID 1000 without GID 3003 opened both IPv4 and IPv6 TCP sockets and fetched a Debian mirror over HTTPS.

**Exit criteria:** MET on the Pixel 6 Pro.

---

## Phase 2: Headless Debian Rootfs, Wired DHCP (`usbc-switch`), SSH & Provisioning

Goal: Boot full Debian arm64 from `userdata`, connect to wired USB-C Ethernet / `usbc-switch` Rev A, acquire DHCP automatically, mark A/B slot success, and SSH in cleanly.

- [x] Built reproducible, rootless, secret-free Debian 13 (`trixie`) arm64 rootfs (`rootfs/build.sh` via `mmdebstrap --mode=unshare` + `--unshare-helper`, verified with `e2fsck -fn` and `debugfs`).
- [x] Verified live cold boot on `raven` slot `_b` (~29s): online `resize2fs` expanded `/` to 109 GiB, unique `raven-<serial>` hostname, unique `/etc/machine-id` & SSH host keys, clean `pixel`/`headless` login (`1000:1000` `/home/pixel`), `PasswordAuthentication yes` default, `r8152` + `rtl8156b-2.fw` present, `headless-firstboot`/`ssh`/`systemd-networkd`/`systemd-resolved`/`headless-charge-limit`/`headless-mount-vendor` all active.
- [x] Verified `tools/mkconfig.py` + `tools/flash.py` live on hardware: both default password-auth + custom `--hostname`/`--password`/`--ssh-key` NoCloud seed injection AND opt-in `--disable-password-auth` key-only override (`50-cloud-init.conf` -> `sshd -T` `passwordauthentication no`), plus clean unseeded fallback (`errors: []`).
- [ ] **Wired & USB-C Rev A verification gate:**
  - [ ] Verify `usbc-switch` Rev A / RTL8156BG in both plug orientations, then confirm a wired DHCP lease, mDNS resolution and first-boot SSH over Ethernet.
  - [x] Verified GS101 `devinfo` (`/dev/sdd1`) slot-success write (`headless-mark-boot-ok.py --backend devinfo`) live on `raven` (`slider-17.0-15681480`): starting from `slot-retry-count:b=1`, marked slot B `successful=1` after verifying `ssh.service` + carrier-up (`LOWER_UP`) default-route uplink global IP (waiting past Netplan `optional: true` Wi-Fi startup and rejecting `NO-CARRIER` `docker0`/virtual bridges), confirmed `slot-successful:b=yes` in fastboot, survived 6 consecutive cold boots staying on slot `_b` with `retry_count` steady at `1` and `0` failed systemd units. Confirmed empirically that ABL advances the device-wide, one-way anti-rollback counters to `slider-17.0-15681480`'s level (`ap-ar-ns` 5→6, `ap-ar-s` 2→3) on the first post-mark boot (same end state as stock BootControl; bootloaders below `ns=6/s=3` will no longer boot on either slot — both slots on Unit 1 were flashed to `slider-17.0-15681480` in Phase 0, slot A not yet re-booted post-AR advance). Enabled `BOOTCTRL_BACKEND="devinfo"` gated by `BOOTCTRL_ALLOW_BOOTLOADERS="${RAVEN_BOOTLOADER_VERSION}"` in `devices/raven/device.env`.

---

## Phase 3: Docker Runtime, Wi-Fi Gate, Power Budget & 24/7 Hardening

Goal: Meet every core Pi-replacement requirement and prove safe unattended 24/7 operation.

- [x] **Wi-Fi (`bcmdhd4389`) on-device zero-blob mount & scan:** Implemented and live-verified `headless-mount-vendor.py` (AOSP `liblp` geometry+header+tables SHA-256 verification, backup fallback, block-level read-only `dm-linear` `/dev/mapper/headless-vendor` with `ro==1`, automatic `modprobe bcmdhd4389`). Verified automatic cold-boot `/vendor` mount, `wlan0` 2.4/5 GHz AP scan, and real Google factory OTP MAC (`permaddr`).
- [x] Verified WPA2-PSK and key-only SSH from a second LAN host on both 2.4 GHz (2462 MHz) and 5 GHz (5200 MHz). After a reboot, Debian used the saved Netplan profiles to rejoin 5 GHz, acquired a DHCPv4 lease, answered a multicast DNS query for its `.local` name and accepted SSH by that name.
- [ ] Verify WPA3 association and first-boot Wi-Fi provisioning from a NoCloud seed on hardware.
- [x] **Display shutoff & idle power reduction:** Measured ABL continuous splash burning ~780 mW on `VSYS_PWR_DISPLAY` via `s2mpg10/11-odpm`; implemented udev-triggered per-card `headless-display-off@.service` + `headless-display-off.py` (DRM KMS CRTC disable), verified live cutting `VSYS_PWR_DISPLAY` to `0 mW` and total idle draw 5x (`1.34 W -> 0.27 W`).
- [x] **Battery charge-cap (`55%/70%`):** Implemented `headless-charge-limit.sh` (idempotent diff-only writes + bounded `ENODATA` retry), verified active on boot (`81% / Not charging` under `google,charger`).
- [x] **Deep sleep (`mem`) & hardware watchdog:** Verified `PM: suspend entry (deep)` + `s2mpg10-rtc` alarm wake (`irq 194`, `suspend_stats success=1 fail=0`, clean USB reconnect) and `/dev/watchdog0` with `RuntimeWatchdogSec=30s` / `RebootWatchdogSec=2min`.
- [x] **Docker runtime on the test phone.** Installed `docker-ce=5:29.10.1-1~debian.13~trixie` and ran the arm64 `hello-world` image with the OverlayFS snapshotter. A non-root BusyBox container had the requested CPU, memory and PID limits, seccomp filtering and HTTP egress through `iptables-nft` masquerading. The cgroup device filter denied access to `/dev/fuse` by default and allowed an explicit read grant. With Compose 5.8.1, a client container resolved a web service by name and fetched its test page.
- [ ] Include the verified Docker package versions in the reproducible rootfs build.
- [ ] **Qi + Rev A sustained load soak:** Measure net battery charge under sustained CPU + 2.5G Ethernet load + 48-hour soak test.
- [ ] **CI rootfs builds:** Wire Phase 2 Debian arm64 rootfs artifact builds into Home CICD alongside kernel/boot builds.

---

## Phase 4: Wishlist Hardware (Cameras, Tensor Edge TPU, Novel Sensors)

Tackled incrementally after Phase 3 is stable, starting with one discovery test per subsystem:

- [x] **Initial Linux node & telemetry discovery verified on Debian 13 (`raven`):**
  - `s2mpg10-odpm` + `s2mpg11-odpm` (`/sys/bus/iio/devices/iio:device{0,1}/energy_value`) live with 16 per-rail energy counters (CPU Big/Mid/Little, TPU, Modem, DRAM, GPU, AoC, Display).
  - Direct device nodes live on Debian: `/dev/abrolhos` (Edge TPU), `/dev/aoc`, 28 `/dev/lwis-*` camera/ISP/OIS/actuator nodes (including `gn1`, `imx586`, `imx386`, `imx663`), and `/dev/video6..12` codecs.
- [ ] **Direct-from-Linux subsystems (lowest friction):**
  - Expose ODPM power rails (`odpm-whi`) as Prometheus `node_exporter` textfile metrics.
  - Laser ToF (`stmvl53l1.ko`) and UWB (`dw3000.ko` / `mcps802154`) probe/read tests.
  - Hardware video codecs (`exynos_mfc.ko`, `bigwave.ko`) via V4L2/FFmpeg test.
- [ ] **Android-HAL subsystems (Cameras `lwis.ko`, Tensor Edge TPU `abrolhos.ko`, AoC `aoc_core.ko`):**
  - Evaluate minimal Android vendor container (`libhybris` / `/dev/binderfs`) reusing read-only `/vendor` to expose cameras (RTSP/MJPEG) and Tensor Edge TPU cleanly to Debian/Docker workloads.

---

## Parallel Track: Mainline Linux Watch (Unit 3)

- Periodically test Linaro's upstream GS101 kernel (`pixelscripts`, Linux 6.18+/7.x) on Unit 3 with the same Debian rootfs.
- Track upstream status of: BCM4389 Wi-Fi, USB-C PD/DRP (`tcpci_max77759`), charging (`max77759`/`p9221`), and GS101 cpuidle/suspend.
- Once those four work upstream, switch the matched boot set (`boot` + `vendor_boot`/DTBs) to mainline and drop the 6.1 vendor kernel fork.
