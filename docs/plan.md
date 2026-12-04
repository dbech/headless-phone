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
- [x] Triaged, unlocked, and brought up **Unit 2** (512 GiB `raven`, `slider-17.0-15681480`) on slot `_a` (461 GiB `/`, 9.7s cold boot, `devinfo` slot `_a` marked `successful=1`; slot `_b` retains the stock Android boot/system images, though returning to Android requires wiping/restoring shared `userdata` per `docs/architecture.md`).
- [ ] Triage Unit 3 when ready for the mainline Linux watch.

**Exit criteria:** MET on Units 1 & 2 (`raven`).

---

## Phase 1: Baseline First Boot → Custom 6.1 Kernel + Minimal Linux Shell

Goal: Separate "can we boot our own initramfs on `raven`?" from "did our Kconfig delta break anything?", then verify a clean Docker-ready 6.1 kernel with a working USB recovery console.

- [x] Provisioned public GitHub Actions CI (`.github/workflows/ci.yml`) for x86_64 Kleaf kernel/boot builds, native ARM64 (`ubuntu-24.04-arm`) rootfs packaging, and automated `v*` GitHub Releases (retired legacy homelab `ci/` pipeline).
- [x] Pinned `kernel_pixel_6.1` + `kernel_common-6.1` (`17-qpr2`) in `kernel/VERSIONS.env`; verified matched Header v4 `boot.img` + `vendor_boot.img` + `dtbo.img` packaging via `initramfs/build.sh` (320 signed `.ko` modules, `79` boot modules in `dlkm` ramdisk).
- [x] Applied `kernel/headless.fragment` (`systemd`, cgroups v2, OverlayFS, Docker namespaces, `iptables-nft`, IPv4+IPv6 NAT, `r8152`, `CONFIG_WATCHDOG_HANDLE_BOOT_ENABLED=y`) + `kernel/patches/0001-allow-standard-linux-inet-sockets.patch` (removes GrapheneOS's hardcoded `AID_INET=3003` socket gate).
- [x] Verified live boot on `raven` Unit 1 slot `_b` in 13.5s to interactive BusyBox shell over USB CDC ACM (`0525:a4a7` -> `/dev/ttyGS0`): `79/79` requested boot modules (`95` loaded total, 0 signature/symbol failures), `/dev/watchdog0` keeping ABL's 180s watchdog alive indefinitely, UFS `sda1..27`/`sdd1` (`devinfo`) discovered by `PARTNAME`, programmatic fastboot reboot via `/dev/sda3` (`bootonce-bootloader\0`).
- [x] Booted CI build `86779f9` on slot B with the matching signed modules. The build passed all 70 fragment checks, including IPv6 NAT and MASQUERADE. On Debian, UID 1000 without GID 3003 opened both IPv4 and IPv6 TCP sockets and fetched a Debian mirror over HTTPS.

**Exit criteria:** MET on the Pixel 6 Pro.

---

## Phase 2: Headless Debian Rootfs, Wired USB-C Networking (DHCP), SSH & Provisioning

Goal: Boot full Debian arm64 from `userdata`, connect to wired USB-C Ethernet (adapter or PD dock), acquire DHCP automatically, mark A/B slot success, and SSH in cleanly.

- [x] Built reproducible, rootless, secret-free Debian 13 (`trixie`) arm64 rootfs (`rootfs/build.sh` via `mmdebstrap --mode=unshare` + `--unshare-helper`, verified with `e2fsck -fn` and `debugfs`).
- [x] Verified live cold boot on `raven` Unit 1 slot `_b`: online `resize2fs` expanded `/` to 109 GiB, unique `raven-<serial>` hostname, unique `/etc/machine-id` & SSH host keys, clean `pixel`/`headless` login (`1000:1000` `/home/pixel`), `PasswordAuthentication yes` default, `r8152` + `rtl8156b-2.fw` present, `headless-firstboot`/`ssh`/`systemd-networkd`/`systemd-resolved`/`headless-charge-limit`/`headless-mount-vendor` all active.
- [x] Verified `tools/mkconfig.py` + `tools/flash.py` live on hardware: both default password-auth + custom `--hostname`/`--password`/`--ssh-key` NoCloud seed injection AND opt-in `--disable-password-auth` key-only override (`50-cloud-init.conf` -> `sshd -T` `passwordauthentication no`), plus clean unseeded fallback (`errors: []`).
- [x] **Wired USB-C Dock & Gigabit Ethernet (`r8152`) verified live on Unit 1:** Solved GS101 USB Host gate (`dwc3_otg_host_ready` requires `aoc_core` booting `/vendor/firmware/aoc.bin` and `aoc_usb_driver` signaling host readiness) by deferring AoC modules (`90-headless-vendor-fw.conf` with `options aoc_core aoc_autoload_firmware=1`) until `headless-mount-vendor.py` mounts `/vendor`, and removed systemd burst throttling (`StartLimitIntervalSec=0`) on `headless-usb-role.service`. Verified zero-touch cold boot (`10.7s`, 0 failed units, 0 IRQ warnings) straight onto a USB-C dock's Realtek RTL8153B (`r8152` + `rtl8153b-2` firmware) at `1000Mb/s Full`: automatic wired DHCPv4 (Netplan metric `100 < 600` Wi-Fi, so the lower metric prefers wired) + IPv6 SLAAC where advertised, `0.31 ms` avg router RTT, **`936.7 Mbps` RX / `935.0 Mbps` TX** line-rate Gigabit against a wired LAN peer (`705 / 659 Mbps` phone-to-phone Wi-Fi 6 ↔ wired), plus USB 3.0 5 Gbps hub (`VIA Labs`), 2× USB 2.0 hubs, dual SD/microSD card readers (`NS1081`), and simultaneous USB Host + PD sink.
- [ ] **Additional USB-C Ethernet verification gate:**
  - [ ] Verify 2.5G (`RTL8156B` / `r8152`) and non-Realtek (ASIX / CDC-NCM) USB-C Ethernet adapters in both plug orientations, confirming a wired DHCP lease, mDNS resolution, and first-boot SSH over Ethernet.
  - [x] Verified GS101 `devinfo` (`/dev/sdd1`) slot-success write (`headless-mark-boot-ok.py --backend devinfo`) live on `raven` (`slider-17.0-15681480`) across **both** slot `_b` (Unit 1, 6+ cold boots) and slot `_a` (Unit 2, first boot): marked active slot `successful=1` after verifying `ssh.service` + carrier-up (`LOWER_UP`) global uplink, confirmed `slot-successful=yes` in fastboot, and enabled `BOOTCTRL_BACKEND="devinfo"` gated by `BOOTCTRL_ALLOW_BOOTLOADERS="${RAVEN_BOOTLOADER_VERSION}"` in `devices/raven/device.env`. Confirmed empirically that ABL advances the device-wide, one-way anti-rollback counters to `slider-17.0-15681480`'s level (`ap-ar-ns` 5→6, `ap-ar-s` 2→3) on the first post-mark boot (same end state as stock BootControl; bootloaders below `ns=6/s=3` will no longer boot on either slot — both slots on Units 1 & 2 carry `slider-17.0-15681480`).

---

## Phase 3: Docker Runtime, Wi-Fi Gate, Power Budget & 24/7 Hardening

Goal: Meet every core Pi-replacement requirement and prove safe unattended 24/7 operation.

- [x] **Wi-Fi (`bcmdhd4389`) on-device zero-blob mount & scan:** Implemented and live-verified `headless-mount-vendor.py` (AOSP `liblp` geometry+header+tables SHA-256 verification, backup fallback, block-level read-only `dm-linear` `/dev/mapper/headless-vendor` with `ro==1`, automatic `modprobe bcmdhd4389`). Verified automatic cold-boot `/vendor` mount, `wlan0` 2.4/5 GHz AP scan, and real Google factory OTP MAC (`permaddr`).
- [x] Verified WPA2-PSK and key-only SSH from a second LAN host on both 2.4 GHz (2462 MHz) and 5 GHz (5200 MHz), plus **zero-touch first-boot Wi-Fi provisioning from a flash-time NoCloud seed** (`tools/flash.py --wifi-ssid --wifi-psk --ssh-key --disable-password-auth`): fresh slot `_b` cold boot reached `graphical.target` in 14.7s, mounted `/vendor` ro, joined 5 GHz (`1200.5 MBit/s` Wi-Fi 6), answered mDNS (`<hostname>.local`), verified key-only SSH, and marked `devinfo` slot `_b` `successful=1` automatically with 0 failed units.
- [ ] Verify WPA3 association on hardware (when a WPA3 AP is available).
- [x] **Display shutoff & idle power reduction:** Measured ABL continuous splash burning ~780 mW on `VSYS_PWR_DISPLAY` via `s2mpg10/11-odpm`; implemented udev-triggered per-card `headless-display-off@.service` (`ACTION=="add|change"`, `ENV{DEVTYPE}=="drm_minor"`) + `headless-display-off.py` (DRM KMS CRTC disable), verified across cold boots cutting `VSYS_PWR_DISPLAY` to `0.00 mW` and total idle draw 5x (`1.34 W -> 0.22–0.27 W`).
- [x] **Battery charge-cap (`55%/70%`):** Implemented `headless-charge-limit.sh` (idempotent diff-only writes + bounded `ENODATA` retry), verified active on boot (`71% / Not charging` under `google,charger`).
- [x] **Deep sleep (`mem`) & hardware watchdog:** Verified `PM: suspend entry (deep)` + `s2mpg10-rtc` alarm wake (`irq 194`, `suspend_stats success=1 fail=0`, clean USB reconnect) and `/dev/watchdog0` with `RuntimeWatchdogSec=30s` / `RebootWatchdogSec=2min`.
- [x] **Docker runtime baked into reproducible rootfs & verified on hardware:** Pinned `docker-ce=5:29.10.1-1~debian.13~trixie`, `containerd.io=2.4.2-4~debian.13~trixie`, `docker-buildx-plugin=0.39.1-1~debian.13~trixie`, `docker-compose-plugin=5.8.1-1~debian.13~trixie`, and SHA-256-verified Docker APT GPG key in `kernel/VERSIONS.env` + `rootfs/build.sh` (`INSTALL_DOCKER=1`). Rebuilt rootlessly (`mmdebstrap --mode=unshare`, `731 MiB` sparse `userdata-raven.simg`, `e2fsck -fn` clean) and verified live on fresh cold boot: unprivileged `pixel` (`docker` group) runs `docker run --rm hello-world` (`overlayfs` + cgroup v2) and `docker compose version` (`v5.8.1`) out of the box; cgroup limits, seccomp, `iptables-nft` NAT, BPF device deny/allow, and Compose DNS all verified.
- [ ] **Sustained power & 48-hour soak test:** Measure net battery charge under sustained CPU + wired USB-C Ethernet load (both PD pass-through dock and Qi wireless charging + bus-powered USB-C NIC) across a 48-hour soak test (short 8-core Docker CPU load benchmark measured `5.69 W` across sampled ODPM rails, `BIG` 92 °C; net battery charge under sustained CPU + Ethernet load still to be measured).
- [x] **CI rootfs builds:** Wired native ARM64 (`ubuntu-24.04-arm`) Debian 13 + Docker rootfs builds alongside x86_64 Kleaf kernel/boot builds and tag release publishing in `.github/workflows/ci.yml` (verified YAML + isolated `busybox-static:arm64` fetch + `e2fsck`/`debugfs` checks).

---

## Phase 4: Wishlist Hardware (Cameras, Tensor Edge TPU, Novel Sensors)

Tackled incrementally after Phase 3 is stable, starting with one discovery test per subsystem:

- [x] **Initial Linux node & telemetry discovery verified on Debian 13 (`raven`):**
  - `s2mpg10-odpm` + `s2mpg11-odpm` (`/sys/bus/iio/devices/iio:device{0,1}/energy_value`) live with 16 per-rail energy counters (CPU Big/Mid/Little, TPU, Modem, DRAM, GPU, AoC, Display).
  - Direct device nodes live on Debian: `/dev/abrolhos` (Edge TPU), `/dev/mali0` (Mali-G78 MP20), `/dev/aoc`, 28 `/dev/lwis-*` camera/ISP/OIS/actuator nodes (including `gn1`, `imx586`, `imx386`, `imx663`), and `/dev/video6..12` codecs.
- [x] **Direct-from-Linux subsystems (initial probes & tooling verified on `raven`):**
  - **ODPM power-rail exporter (`headless-power-metrics.py`):** Reads all 16 `s2mpg10/11-odpm` rails + battery telemetry, prints mW summary or writes atomic Prometheus `node_exporter` textfile metrics (`--prom-file`). Measured **216–225 mW** idle ODPM vs **5.69 W** under 8-core Docker CPU load (`BIG` 3.26 W, `MID` 1.45 W, `LITTLE` 0.70 W).
  - **Hardware video & JPEG codecs (`exynos_mfc`, `exynos-jpeg`) + packaged CLI (`headless-mfc-encode.py`):** `/dev/video6` (MFC decoder: H.264/HEVC/VP8/VP9/AV1) and `/dev/video7` (MFC encoder: H.264/HEVC/VP8/VP9) load `/vendor/firmware/mfc_fw.bin` cleanly on pure Debian; `/dev/video12` (`1c700000.smfc`) encoded a valid JFIF JPEG in **1.72 ms** via V4L2 M2M. **Verified live zero-copy `DMA-BUF` (`/dev/dma_heap/system` + `V4L2_MEMORY_DMABUF`) hardware video encoding on `/dev/video7`** (`OUT_MPLANE` `NM12` before `CAP_MPLANE`, with MFC's 256-byte trailing plane padding): **720p H.264 @ 347.9 FPS**, **1080p H.264 @ 251.1 FPS**, **1080p HEVC @ 300.7 FPS**, **4K (`3840×2160`) H.264 @ 90.4 FPS**, and **4K HEVC @ 84.8 FPS** (all bitstreams verified decodable by `ffprobe`/`ffmpeg`; a ~3.6-second 300-frame 4K HEVC run at **83.7 FPS** drew only **`668 mW` (`0.67 W`)** total SoC ODPM with `CPU(BIG)` at `15.8 mW`). Packaged into `/usr/local/bin/headless-mfc-encode.py` (`--raw-nv12` pipe mode and automatic `ffmpeg` decode/mux mode, unit-tested and live-verified on 1080p HEVC, 4K HEVC, and 720p H.264 with exact `ffprobe` frame counts). On the tested encoder path, stock FFmpeg `h264_v4l2m2m`/`hevc_v4l2m2m` hits `V4L2_MEMORY_MMAP` rejection (MFC requires `DMABUF`) and `num_planes == 0` in `mfc_enc_s_fmt_vid_out_mplane`; on the decoder path, it hits `VIDIOC_REQBUFS` rejection without explicit `sizeimage`, and `/dev/video8..11` DRM-secure nodes precede `/dev/video6..7` unless permission-isolated.
  - **AoC DSP & Qorvo DW3000 UWB:** Now loaded cleanly on cold boot after `/vendor` mounts (`options aoc_core aoc_autoload_firmware=1`, zero IRQ warnings): boots `/vendor/firmware/aoc.bin` (69 services), unlocks GS101 USB Host mode (`aoc_usb_driver` → `dwc3_otg_host_ready`), binds `dw3000` (`deca0314`), and registers `/sys/class/ieee802154/phy0` + `wpan0` (`iwpan list` verified IEEE 802.15.4z page 4 channels 5 @ 6489.6 MHz and 9 @ 7987.2 MHz, `node` & `monitor` modes). Verified **live 2-phone 8 GHz UWB 6LoWPAN (`lowpan0` over `wpan0`, ch 9 @ 7987.2 MHz)** between Units 1 & 2 on pure Debian 13: 5/5 ICMPv6 pings, 0% packet loss, `2.13 ms` min / `3.14 ms` avg RTT.
  - **Google Tensor Edge TPU (`/dev/abrolhos`) — end-to-end on-device TFLite compilation & inference verified live:** Booted signed production TPU firmware (`/vendor/firmware/google/edgetpu-abrolhos.fw`, `1.0 vii=2 kci=3 cl=925724637`) via Trusty GSA and packaged a complete zero-blob, Binder-free runtime (`tools/tpu/` pure-C shims + `headless-tpu-worker`, plus `/usr/local/bin/headless-tpu.py`). At runtime, `headless-tpu.py setup` reads the phone's own read-only `super` (`system_<slot>` → `com.android.runtime.apex`) to stage only the 4 bionic runtime files (`linker64`, `libc.so`, `libm.so`, `libdl.so`, ~3.9 MiB) into ephemeral `/run/headless-tpu/bionic` and immediately unmounts all temporary dm/loop mappings. Inside an unshared mount namespace with our minimal `libedgetpu_client.google.so` (`/dev/abrolhos` direct open), `libmetrics_logger.so` (no-op table), and `liblog.so` shims, `/vendor/lib64/libedgetpu_tflite_compiler.so` (`chip_type=5`, using Linux `memfd_create` for `ASharedMemory_create`) compiles standard INT8 `.tflite` models on-device into Abrolhos `DGC0` binaries and executes them via `/vendor/lib64/libedgetpu_util.so` (DarwiNN API v2.63):
    - **MobileNet v1 224×224 INT8:** Compiled on-device in **~460 ms**; classified `parrot.jpg` as ImageNet class 89 (`macaw`, `255/255`). At `power_state=7` (max DVFS): **0.508 ms** TPU work / **1.72 ms** wall (**581.8 FPS**).
    - **Frigate SSD MobileDet COCO 320×320 INT8** (`headless-tpu.py strip-ssd` strips trailing CPU `TFLite_Detection_PostProcess` + `DEQUANTIZE` ops for pure UINT8 TPU execution + CPU box decode/NMS): Compiled on-device in **~750–810 ms**; detected `bird` (`0.770`, `[0.10, 0.15, 0.97, 0.91]`) on `parrot.jpg`. Precompiled `.dgc` burst (`50` iters, `power_state=7`): **1.236 ms** TPU work / **2.817 ms** wall (**354.9 FPS**); packaged persistent stdin/stdout binary-pipe `headless-tpu.py serve` mode (15 frames): **3.31 ms/frame (301.7 FPS)**; sustained ~11-second continuous run (`1200` iters, `power_state=7`, 94.9 FPS) drew **`309.3 mW`** on `S10M_VDD_TPU` and **`709.3 mW` (`0.71 W`)** total SoC ODPM (`27.3 °C`, battery flat, `firmware_crash_count=0`).
  - **Internal camera ISP capture (`headless-camera.py` + `tools/camera/`):** Live-verified direct bare-metal capture from all 4 Pixel 6 Pro sensors — Rear Wide (`0.2` GN1, `4080×3072`), Rear Ultrawide (`0.3` IMX386, `4032×3016`), Rear 4× Telephoto (`0.4` IMX586, `4000×3000`), and Front (`1` IMX663, `3264×2448`) — on Debian 13 with zero Android init or `servicemanager`, plus **2-camera concurrent streaming inside one `CameraProvider` process** (`stream-multi`, verified live on `0.3+0.4`, `0.2+0.3`, `0.2+0.4`, and `0+1`; GS101 ISP caps concurrency at 2 simultaneous sensors, guarded cross-process by `.hw.lock`). Stages only 4 bionic + 18 `/system/lib64/*.so` libraries (~5.1 MiB) from `super`, loop-mounts `/vendor/apex/com.google.pixel.camera.hal.apex` read-only in-place (`offset=4096`), shims AoC `usf_spectral_api.so` and CatPipe `SegmenterNode` (keeping `/dev/abrolhos` free), and pipes synchronized tear-free NV12 frames into 1–2 concurrent `headless-mfc-encode.py --raw-nv12` instances (`V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE=1`).
  - **All-in-one Frigate NVR example project (`examples/frigate/`):** Live-verified on Pixel 6 Pro (`raven`, 512 GiB UFS) with unmodified, unprivileged `ghcr.io/blakeblackshear/frigate:stable` (`0.18.3`). Uses Frigate's built-in `type: zmq` IPC detector talking to `examples/frigate/tpu-zmq-bridge.py` (auto-strips & compiles Frigate's bundled `/cpu_model.tflite` on-device in **0.71 s**, **3.68 ms** burst / ~272 FPS, **0.15 ms** NumPy SSD decode + NMS, **4.5 mW** avg TPU rail) and `examples/frigate/camera-mfc-publisher.py` + `setup.sh --cameras <list>` supporting any user-chosen 1- or 2-camera combination (or `--no-camera`). Verified live on **dual simultaneous Rear Ultrawide (`0.3`) + Rear 4× Telephoto (`0.4`)** (`5.0` & `5.1 FPS`, `0.0` skipped FPS, `14.6 ms` TPU detect, **1.30 W** total SoC ODPM at `34.1 °C`; single-camera **0.78 W** at `28.0 °C`).
  - **Exynos MFC Hardware Decoder (`/dev/video6`), SMFC Hardware JPEG (`/dev/video12`) & KVM udev rules:** Packaged `/usr/local/bin/headless-mfc-decode.py` (zero-copy `DMA-BUF`, `NN12` single-plane NV12, `VIDIOC_G_SELECTION(COMPOSE)` crop stripping, instant clean EOS via Samsung `V4L2_CID_MPEG_VIDEO_SRC_BUF_FLAG = 0x0099201E`: live-verified **464.7 FPS** 1080p H.264, **156.6 FPS** 4K HEVC, **417.8 FPS** 720p VP9), `/usr/local/bin/headless-jpeg.py` (`V4L2_MEMORY_USERPTR` baseline JPEG encode/decode: 720p **3.68 ms** enc / **4.60 ms** dec, 4K **28.48 ms** enc / **42.43 ms** dec), and `90-headless-hw-access.rules` (`/dev/kvm` `0660 root:kvm`, verified `KVM_API_VERSION=12` + `KVM_CREATE_VM`; DRM-secure MFC nodes locked `0600 root:root`).
  - **Stereo Speakers, 3× MEMS Microphones & CS40L25A Precision Haptics:** Deferred `haptics_cs40l2x` + `snd_soc_cs40l2x` + `aoc_alsa_dev` in `devices/{raven,oriole}/device.env` until `/vendor` mounts so `cs40l25a_clab.wmfw`/`cs40l20.bin` load and `google,aoc-snd-card` registers cleanly. Packaged `headless-audio.py` (MMAP playback/capture on dual `CS35L41` speakers + 3× internal mics; live acoustic loopback verified **498.2× SNR** at 880 Hz) and `headless-haptics.py` (11 ROM waveforms + timed buzz with `transient` trigger preservation and fail-safe `activate=0` teardown).
  - **Bluetooth 5.2/BLE, Bare-Metal NFC NCI 2.0 & UWB FiRa/6LoWPAN:** Packaged `headless-bt.py` + `headless-bt.service` (powers `rfkill0`, uploads 474 KB `BCM.hcd` via 3 Mbps Broadcom FastDownload in **1.69 s**, sets deterministic BD_ADDR, attaches native Linux `hci0` or runs standalone passive BLE scan), `headless-nfc.py` (zero-blob pure NCI 2.0 over `/dev/st21nfc`, verified STMicroelectronics NCI 2.0 RF discovery), and `headless-uwb.py` (Qorvo `DW3000` 6LoWPAN mesh + `mcps802154_region_fira` status + 136 calibration keys).
  - **ST VL53L3 Laser ToF, TI LM3644TT Dual-LED Torch, Qi RX/TX & Physical Buttons:** Deferred `stmvl53l1` in `device.env` so it binds cleanly after `slg51000` `ldo1` is up; live-verified `headless-tof.py` (`POWER_UP`/`START` ioctls on `/dev/ispolin_ranging1` + multi-object `EV_ABS` decoding at 30 Hz), `headless-torch.py` (`/dev/lwis-flash-lm3644` `#pragma pack(4)` `LWIS_CMD_PACKET`, identified `LM3644TT` chip ID `0x04`, independent dual-LED mA control with fail-safe auto-off), `headless-wireless-power.py` (Renesas `P9412` Qi RX telemetry + Reverse Battery Share TX `rtx=1 -> active` with battery SOC guard), and `headless-buttons.py` (`gpio_keys` Power/Vol+/Vol- short & long-press events).
  - **AoC Context Hub 38 Always-On Sensors (`tools/sensors/` + `headless-sensors.py`):** Solved `aoc_channel_dev` vs `aoc_char_dev` load ordering (`aoc_channel_dev` MUST load first so `com.google.usf` sends `AOCC_CMD_OPEN_CHANNEL`), mounted `persist` read-only for factory calibration registries, and built a pure-C bionic worker calling `sensorsHalGetSubHal_2_1` + `usf::SensorHal` inside a private `unshare -m` binderfs namespace. Live-verified all **38 sensors** (LSM6DSR accel/gyro/temp, ICP-10101 baro/temp, Fusion Mag / dual MMC56X3X, TMD3719 ALS/prox, VD6282 rear ALS, gravity, rotation vector, step counter).
  - **Mali-G78 MP20 OpenCL 3.0 GPU Compute (`tools/gpu/` + `headless-gpu.py`):** Built pure-C bionic OpenCL worker talking directly to `/dev/mali0` via `/vendor/lib64/libOpenCL.so` + shared `/run/headless-bionic` (~490 KiB `/system/lib64` subset). Live-verified all **20 compute units @ 848 MHz**, 11.5 GiB global memory, **21.47 GB/s** verified SAXPY bandwidth (`verify_errors=0`), **549.71 GFLOPS** FP32 FMA peak compute, and custom `.cl` kernel compilation/execution.
  - **Broadcom BCM47765 Dual-Frequency L1+L5 GNSS (`tools/gnss/` + `headless-gnss.py`):** Added `bcm47765` to `VENDOR_MODULES`, built standalone shims (`libheadless_gnss_stubs.so` + `libcom.android.tethering.connectivity_native.so`), and live-verified `lhd` (`SensorHub.patch` 100% downloaded & verified in **0.895 s**, ASIC `0x054776A0`) + `gpsd` (`Broadcom,BCM4776,657860`) streaming live multi-constellation L1+L5 NMEA 0183 + Broadcom AGC/power telemetry + hardware 1PPS (`bbd_pps`).
  - **Unified Hardware Dashboard (`headless-hw-status.py`):** Live-verified **22/22 subsystems READY** on Pixel 6 Pro (`raven`).
- [x] **Phase 4 complete on Pixel 6 Pro (`raven`)** — optional future exploration: 2-phone UWB FiRa precision time-of-flight ranging (6LoWPAN mesh & FiRa region module already verified).
- [ ] **Post-bring-up / Open-Source Release Maintenance:**
  - [x] **Firmware & `/vendor` update workflow:** Implemented `tools/update-firmware.py` (+ unit tests) to safely update dual-slot bootloader, radio, and `super` (`/vendor` blobs) from unpacked GrapheneOS/factory releases while strictly refusing to touch `userdata`, `metadata`, `boot*`, `vendor_boot*`, `dtbo*`, `vbmeta*`, or `devinfo`.
  - [x] **Multi-device, open-source & public `v0.1.0` release:** Published `dbech/headless-phone` publicly under `AGPL-3.0-only` (`kernel/patches/` stays `GPL-2.0-only`), moved CI to public GitHub Actions (x86_64 Kleaf + free native `ubuntu-24.04-arm` rootfs + complete GPLv2/GPLv3 corresponding source archives), added Google Pixel 6 (`devices/oriole/`) profile (`BOOTCTRL_BACKEND="none"` until verified on `oriole` hardware), and published **`v0.1.0`** GitHub Release.
  - [ ] **Unpin build-time Docker versions for release:** Keep build-time pins in `kernel/VERSIONS.env` during active bring-up to reduce variables; drop or make optional before 1.0 release so fresh rootfs builds pull latest Docker CE automatically (installed phones already track updates freely via `apt upgrade`).

---

## Parallel Track: Mainline Linux Watch (Unit 3)

- Periodically test Linaro's upstream GS101 kernel (`pixelscripts`, Linux 6.18+/7.x) on Unit 3 with the same Debian rootfs.
- Track upstream status of: BCM4389 Wi-Fi, USB-C PD/DRP (`tcpci_max77759`), charging (`max77759`/`p9221`), and GS101 cpuidle/suspend.
- Once those four work upstream, switch the matched boot set (`boot` + `vendor_boot`/DTBs) to mainline and drop the 6.1 vendor kernel fork.
