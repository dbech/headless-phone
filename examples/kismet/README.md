# Kismet RF Observer & WIDS on `headless-phone`

Deploy upstream **[Kismet](https://www.kismetwireless.net/)** from the official Debian 13 (`trixie`) `arm64` APT repository as a **low-power wireless device/MAC observer and defensive WIDS (Wireless Intrusion Detection System)** — portable across **Sony Xperia 1 IV (`pdx223`)**, **Google Pixel 4 (`flame`)**, **Google Pixel 6 Pro (`raven`)**, and **Google Pixel 10 Pro Fold (`rango`)**.

---

## Two Deployment Modes

1. **Self-Contained Portable Mode (`--portable`, 100% internal hardware — zero USB dongles):**
   - **Broadcasts its own WPA2 Wi-Fi hotspot (`kismet-ap.service`):** Creates a dedicated virtual AP interface `ap0` (`10.42.0.1/24`) alongside managed `wlan0` on the Sony Xperia 1 IV's internal Qualcomm WCN6855 (`ath11k_pci`, which supports concurrent `AP` + `managed` virtual interfaces on up to 2 channels), running `hostapd` + an isolated `dnsmasq` DHCP/DNS server so any phone or laptop can connect and open Kismet's Web UI at **`http://10.42.0.1:2501`** (or `http://kismet.local:2501`).
   - **Collects internal Wi-Fi APs (`kismet-wifi-scan.service`):** Runs periodic `iw dev wlan0 scan` (works without monitor mode, ignoring our own `ap0` BSSID) and submits AP BSSIDs, SSIDs, bands/channels, signal strength, and encryption capabilities to Kismet's official **Wi-Fi Scanning Mode REST API** (`POST /phy/phy80211/scan/scan_report.cmd`) using an automatically minted least-privilege `scanreport` API token. *(Scanning mode observes advertising Wi-Fi APs; raw Wi-Fi client/frame capture requires an external monitor-capable USB adapter.)*
   - **Collects internal Bluetooth / BLE (`hci0`):** Enables Kismet's `linuxbluetooth` datasource on onboard Bluetooth 5.2 (`qcom,wcn6855-bt` on `pdx223`, `bt-init.service` on Pixel).
   - **Safe out-of-the-box authentication:** Automatically pre-provisions strong random Kismet admin credentials (`0600` in `/etc/headless-kismet/admin.creds` + Kismet's `kismet_httpd.conf`) and a strong random WPA2 passphrase (`0600` in `/etc/headless-kismet/hotspot.creds`) before starting the hotspot or Web UI — zero unauthenticated first-boot window.
2. **Default Zero-Transmit Passive Mode (`setup.sh` with no extra flags):**
   - Binds Kismet Web UI to `127.0.0.1:2501` for safe SSH-tunnel enrollment.
   - Auto-detects strictly zero-transmit external USB-C OTG monitor-mode Wi-Fi adapters (`wlx*`, protecting onboard `wlan0`) and USB-C RTL-SDR dongles (`rtl433` / `rtladsb`).
   - Keeps active Bluetooth HCI (`--enable-bluetooth`), internal Wi-Fi scanning (`--wifi-scan`), and hotspot broadcasting (`--ap-mode`) opt-in.

Both modes configure **metadata & WIDS-only logging** (`/etc/kismet/kismet_site.conf`: `log_types=kismet`, `kis_log_packets=false`, `dot11_keep_eapol=false` — no raw packet payloads, `pcapng` dumps, or EAPOL handshake caching; *note: disabling `dot11_keep_eapol` also disables Kismet's EAP/KRACK replay WIDS alerts*) and run the lightweight **`kismet-companion.service`** + **`kismet-tui`** hardware companion.

---

## Hardware Support Matrix (`pdx223` vs. Pixel)

| Capture Source / Peripheral | Sony Xperia 1 IV (`pdx223`) | Google Pixel 4 (`flame`) | Pixel 6 Pro (`raven`) | Mode & Notes |
| --- | --- | --- | --- | --- |
| **Local WPA2 Hotspot (`ap0`)** | **Supported** (`ath11k_pci` `AP` + `managed` VIF creation verified live, `#channels <= 2`) | Supported when PHY advertises `AP` + `managed` | Supported when PHY advertises `AP` + `managed` | `--portable` or `--ap-mode` (`hostapd` + isolated `dnsmasq` on `10.42.0.1/24`) |
| **Internal Wi-Fi AP Scan (`wlan0`)** | **Supported** (`iw dev wlan0 scan` verified live → Kismet Scanning Mode) | **Verified live** (`ath10k_snoc` `iw dev wlan0 scan` → Kismet Scanning Mode) | Supported (`iw dev wlan0 scan` → Kismet Scanning Mode) | `--portable` or `--wifi-scan` (APs only, no monitor mode needed) |
| **Onboard Bluetooth / BLE (`hci0`)** | **Supported** (`qcom,wcn6855-bt`, `hci0` verified live) | **Verified live** (WCN3998 `hci_uart`, `hci0`) | **Supported** (`bt-init.service` auto-enabled) | `--portable` or `--enable-bluetooth` (active HCI discovery) |
| **External USB-C OTG Wi-Fi (`wlx*`)** | **Drivers & firmware pre-installed** (`mt76*`, `ath9k_htc`, `rt2800usb`, `rtw88_*`) | **Drivers & firmware pre-installed** (`mt76*`, `ath9k_htc`, `rt2800usb`, `rtw88_*`) | Supported when USB Wi-Fi dongle is attached | Zero-transmit passive monitor mode (auto-detected; protects `wlan0`) |
| **USB-C RTL-SDR (`rtl433` / `rtladsb`)** | **Supported** (USB-C OTG host mode) | **Supported** (USB-C OTG host mode) | **Supported** (USB-C OTG host mode) | Zero-transmit passive (`--sdr-mode auto\|rtl433\|rtladsb`) |
| **Onboard GNSS Geo-Tagging** | **Out of the box** (`gnss-ctl` QMI LOC → `kismet-gnss.service`) | **Verified live** (`gnss-ctl` SM8150 QMI LOC → `kismet-gnss.service`, no IPA required) | **Out of the box** (`gnss-ctl` BCM47765 → `kismet-gnss.service`) | Serves NMEA 0183 on `127.0.0.1:10110` (`gps=tcp`) |
| **RGB Notification LED** | **Verified live** (`/sys/class/leds/rgb:status`) | Auto-skipped (no RGB LED) | Auto-skipped (no RGB LED) | `flashlight rgb` via `kismet-companion.service` (`--no-led` to disable) |
| **Physical Buttons** | **All 5 buttons** (Power, Vol+, Vol-, Camera Focus, Shutter) | **3 buttons** (Power, Vol+, Vol-) | **3 buttons** (Power, Vol+, Vol-) | `hw-buttons --json watch` (`--no-buttons` to disable) |
| **Display Output** | Headless by default (OLED off, render-only DRM); Web UI + `kismet-tui` + auto `/dev/fb0`/KMS | Headless (OLED off, render-only DRM); Web UI + `kismet-tui` | Headless (OLED off); Web UI + `kismet-tui` + auto `/dev/fb0`/KMS | Keeps `headless-phone`'s low-power headless kernel untouched |

---

## Architecture (`--portable` Internal-Hardware Mode)

```text
+---------------------------------------------------------------------------------+
| Sony Xperia 1 IV (pdx223) / headless-phone — 100% Internal Hardware             |
|                                                                                 |
|  Internal WCN6855 Wi-Fi (phy#0, DBS concurrent VIFs):                           |
|    ap0   (type AP, 10.42.0.1/24) ---> [kismet-ap.service: hostapd + dnsmasq]    |
|                                         Broadcasts WPA2 SSID for Web UI         |
|    wlan0 (type managed) ------------> [kismet-wifi-scan.service]                |
|                                         iw scan -> POST scan_report.cmd         |
|                                         (least-privilege scanreport token)      |
|                                                 |                               |
|  Internal WCN6855 BT (hci0) --------------------+                               |
|  Optional USB-C Wi-Fi (wlx*) / RTL-SDR ---------+--> [kismet.service]           |
|  Onboard GNSS (`gnss-ctl` 127.0.0.1:10110) -----+      - Unprivileged user      |
|                                                        - Metadata & WIDS only   |
|                                                        - Web UI on :2501        |
|                                                                 |               |
|                                                                 | Unprivileged  |
|                                                                 | RO SQLite     |
|                                                                 v               |
|                                                     [kismet-companion.service]  |
|                                                       - pdx223 RGB LED          |
|                                                       - 5 physical buttons      |
|                                                       - Auto /dev/fb0 or KMS    |
|                                                       - SSH/serial kismet-tui   |
+---------------------------------------------------------------------------------+
```

---

## Quick Start

### Option A: Self-Contained Portable Mode (All Internal Hardware)

```bash
sudo bash examples/kismet/setup.sh --portable
```

Then read the generated hotspot passphrase and Kismet Web UI login:

```bash
sudo cat /etc/headless-kismet/hotspot.creds
sudo cat /etc/headless-kismet/admin.creds
```

Connect your phone or laptop to the `headless-kismet-pdx223` Wi-Fi network and open **`http://10.42.0.1:2501`** (or **`http://kismet.local:2501`**).

### Option B: Zero-Transmit Passive Mode (External USB-C Adapters / SSH Tunnel)

```bash
# Default: strictly zero-transmit passive sources, bound to 127.0.0.1:2501
sudo bash examples/kismet/setup.sh

# Access first-boot admin enrollment securely over SSH forwarding:
ssh -L 2501:127.0.0.1:2501 pixel@<phone-ip>
# Open http://127.0.0.1:2501
```

### Option C: Web Installer First-Boot Preset (Connected to Existing Wi-Fi / LAN)

In the [WebUSB Installer](../../web/) (**More options → Workloads → Set up Kismet RF Observer & WIDS**), enable Kismet alongside your normal Wi-Fi or wired Ethernet settings and supply a pinned release tag (`>= v0.5.0`) or commit SHA plus its archive SHA-256. On first boot, `kismet-bootstrap.timer` installs upstream Kismet non-blockingly after SSH is up, binds `127.0.0.1:2501` by default (for encrypted SSH port forwarding; opt-in `0.0.0.0:2501` LAN HTTP is available for trusted networks), pre-provisions random credentials at `/etc/headless-kismet/admin.creds`, and runs internal `wlan0` AP scanning (`--wifi-scan`) + onboard Bluetooth (`hci0`) without needing AP hotspot mode. Monitor progress with `tail -f /var/log/kismet-bootstrap.log`.

### Common Variations

```bash
# Portable mode with a custom hotspot SSID, channel, and country code:
sudo bash examples/kismet/setup.sh --portable \
  --ap-ssid MyRadioPet --ap-channel 1 --ap-country AU --force-config

# Internal Wi-Fi scan + Bluetooth without broadcasting a hotspot (use existing LAN):
sudo bash examples/kismet/setup.sh --wifi-scan --enable-bluetooth --force-config

# Enable 433 MHz ISM weather/TPMS sensors or 1090 MHz ADS-B via RTL-SDR:
sudo bash examples/kismet/setup.sh --sdr-mode rtl433 --force-config
sudo bash examples/kismet/setup.sh --sdr-mode rtladsb --force-config

# Re-apply config without re-running apt:
sudo bash examples/kismet/setup.sh --portable --skip-apt --force-config
```

---

## Terminal TUI, RGB LED & Physical Buttons

Attach the retro status card anytime over SSH or the USB-C serial recovery console (`/dev/ttyACM0`):

```bash
kismet-tui
```

- **TUI keys:** `r` refresh · `l` toggle LED quiet indicator · `q` quit
- **Physical buttons (`kismet-companion.service`):**
  - **Camera Shutter** *(Sony)* or **Volume Up** (short press) — Trigger immediate status refresh
  - **Camera Focus** *(Sony)* or **Volume Down** (short press) — Cycle display page (`Summary` ↔ `Recent Observations`)
  - **Camera Focus** *(Sony)* or **Volume Down** (long press `>= 1 s`) — Toggle RGB LED quiet mode

### Companion Backend Note

By default, `kismet-companion.service` and `kismet-tui` read the active `.kismet` SQLite log in read-only mode (isolated under unprivileged `--sqlite-user` in the daemon) with no API token required. Note that Kismet's built-in `readonly` API role also permits access to Kismet's live packet-capture/pcap streaming endpoints even when `kis_log_packets=false`; keep the default SQLite backend unless you specifically want live REST API polling (if opted in, install the token atomically into `/etc/headless-kismet/api.key` via `sudo install -m 0600 -o root -g root /dev/stdin /etc/headless-kismet/api.key`).

---

## Teardown

```bash
sudo bash examples/kismet/setup.sh --teardown
```

Stops and disables `kismet-wifi-scan.service`, `kismet-companion.service`, `kismet-gnss.service`, `kismet.service`, and `kismet-ap.service`, removes `ap0` and helper scripts, and preserves `/etc/kismet/kismet_site.conf`, `/etc/headless-kismet`, and `/var/lib/headless-kismet/logs` until you delete them manually.
