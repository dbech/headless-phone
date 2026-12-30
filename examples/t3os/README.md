# t3os Agent Host (Unofficial arm64 Port)

> **Unofficial community port:** This recipe adapts [`pingdotgg/t3os`](https://github.com/pingdotgg/t3os) (MIT) for **Debian 13 (`trixie`)** and **Arch Linux ARM (`aarch64`)** devices running `headless-phone`. It is not affiliated with or endorsed by T3 Tools Inc. / Ping Labs.

Turn a headless phone into a dedicated coding-agent host with per-session isolated virtual X11 displays (`t3os-space` + TigerVNC + Openbox + `desktop_mcp.py`), an `nftables` firewall, `net-watchdog`, and native arm64 **T3 Code**, **Claude Code**, **Codex**, and **Chrome/Chromium** — while preserving `headless-phone`'s kernel, hardware CLIs (`tpu-ctl`, `lm-ctl`, `gpu-ctl`, `camera-ctl`, `charge-limit`, `display-off`, `boot-ctl`), networking, and SSH defaults.

## Install on the Device

Works on both **Debian 13** and **Arch Linux ARM**:

```bash
# Preview every action first
sudo bash examples/t3os/setup.sh --dry-run

# Full install (packages + agent screens + firewall + Tailscale + arm64 T3 Code / Claude / Codex)
sudo bash examples/t3os/setup.sh
```

| Option | What it does |
|---|---|
| `--user NAME` | Target non-root operator user (default: `/etc/headless-phone/factory-user` or `admin`) |
| `--tarball PATH` | Use a local `pingdotgg/t3os` release tarball (still SHA-256 verified against `VERSIONS.env`) |
| `--key-only` | Disable SSH password auth **only if** `~/.ssh/authorized_keys` already contains a valid public key |
| `--skip-desktop` | Skip virtual X11 agent screens (`Xvnc`, Openbox, Chrome/Chromium, `desktop_mcp.py`) |
| `--skip-agents` | Skip downloading T3 Code, Claude Code, Codex, and user dev tools |
| `--skip-firewall` | Do not enable `t3os-firewall.service` |
| `--skip-tailscale` | Do not install Tailscale |
| `--t3-channel NAME` | T3 Code release channel (default: `stable`) |
| `--space-memory SIZE` | Override per-screen `MemoryMax` cgroup cap (default: auto-scaled from RAM, 1–6 GB) |
| `--vnc-password PASS` | Initial VNC password (default: generated randomly in `~/.config/t3os/vnc-password`) |
| `--dry-run` | Print the plan without modifying the system |
| `--uninstall` | Remove `t3os` services, configs, and scripts (packages and home data stay) |

## What Differs From Upstream x86_64 `t3os`

- **Networking & SSH:** `headless-phone` keeps ownership of Netplan / NetworkManager Wi-Fi and SSH host keys. SSH password auth stays untouched unless you pass `--key-only` (and have valid keys in `~/.ssh/authorized_keys`).
- **Kernel, Power & Storage:** Keeps `headless-phone-kernel-<device>`, `boot-ctl`, `charge-limit.service`, `display-off`, and the resized ext4 `userdata` partition (no Ubuntu HWE kernel, GRUB, LVM/XFS partitioning, laptop battery sysfs, or forced `performance` CPU governor).
- **Phone-safe memory & USB recovery:** Scales `t3os-space-.slice` `MemoryMax` automatically to half of device RAM (capped at `6G`), preserves stock USB-C CDC ACM serial recovery (`ttyGS0`), and allows `usb0` in `/etc/t3os/firewall.nft` when USB gadget networking is configured.
- **Browser:** Installs official native arm64 Google Chrome `.deb` on Debian (falling back to Debian `chromium`) and native `chromium` on Arch Linux ARM.
- **Hardware verification:** Tested live across cold reboots on Pixel 6 Pro (`raven`, Arch Linux ARM with Chromium) and Pixel 4 (`flame`, Debian 13 with native arm64 Google Chrome) — verifying isolated `t3os-space` displays, `desktop_mcp.py` browser/screenshot control, `t3os-firewall`, native arm64 T3 Code / Claude Code / Codex, `--uninstall`, and intact `headless-phone` hardware CLIs.

## Upstream Tracking & MIT Licensing

- Everything under `examples/t3os/` (including [`patches/`](patches/), [`setup.sh`](setup.sh), and [`update_upstream.py`](update_upstream.py)) is licensed under the **MIT License** (see [`LICENSE`](LICENSE)) — **not** `AGPL-3.0-only` — so `pingdotgg/t3os` can freely adopt any of our arm64 or distro portability improvements upstream.
- Pinned upstream release metadata lives in [`VERSIONS.env`](VERSIONS.env) and is checked automatically by `.github/workflows/t3os-upstream-update.yml`.

## Uninstall

```bash
sudo bash examples/t3os/setup.sh --uninstall
```
