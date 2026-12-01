<img src="assets/icon.svg" width="64" height="64" alt="">

# headless-phone

A headless, Raspberry Pi-like Debian Linux OS for repurposed smartphones — starting with **Google Pixel 6 Pro (`raven`)**, structured around per-device profiles (`devices/<codename>/`) to support the **GrapheneOS Pixel family (Pixel 6–10+)** as well as **mainline-supported devices** (e.g. Pixel 4 `flame`). Built to plug into [`dbech/usbc-switch`](https://github.com/dbech/usbc-switch) for zero-config 2.5G wired networking and Docker workloads.

- Architecture: [docs/architecture.md](docs/architecture.md)
- Build & bring-up plan: [docs/plan.md](docs/plan.md)

## Core Stack

- **Kernel:** Pinned fork of GrapheneOS's 6.1 LTS Pixel kernel (`kernel_pixel_6.1` / `raviole`) with a custom Kconfig fragment for `systemd`, Docker (`iptables-nft`, cgroups v2, namespaces), and USB networking.
- **Rootfs:** Headless Debian arm64 on `userdata` (`systemd`, `bash`, OpenSSH, `systemd-networkd`, mDNS, A/B slot-success marker, Docker).
- **Networking:** USB-C Host mode (`r8152`) taking DHCP by default over `usbc-switch` with unique per-device mDNS hostnames, plus Broadcom `bcmdhd4389` Wi-Fi (Phase 3 gate) and Dual-Role USB serial console recovery when plugged into a laptop.
- **Provisioning:** Wired DHCP + SSH (with password auth enabled by default) work on first boot with zero extra config. Users can optionally override the password, add an SSH key, or configure Wi-Fi/hostname/static IP before first boot via the same `cloud-init` NoCloud seed injected at flash time.
