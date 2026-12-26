# KDE Plasma desktop on Arch Linux ARM

This is your space. A headless Arch device is a normal Arch Linux ARM install, and this is **one optional example** of what to do with it: turn a device with a screen, such as the Redmi Pad SE (`xun`), into a KDE Plasma tablet or desktop with upstream Arch packages. Nothing else in this repository needs it.

The settings are sto0ka's tablet defaults from the original `xun` Arch port: touch mode, on-screen keyboard, rotation, no lock screen and no automatic suspend.

> **Status:** tested on one 8 GB `xun` tablet (Huaxing panel) from a `fastboot boot` rootfs: Plasma reached desktop with autologin (0 failed units, hand-verified touch and auto-rotation), and `--no-autologin` verified touch login via Breeze + `plasma-keyboard` and SDDM's display rotation config. The BOE panel and 4/6 GB models have not been tested yet.

## You need

- An Arch Linux ARM image from this project, on a device whose screen works. Debian is refused.
- An existing user other than `root`, a network connection and a few GB of free space.

## Install

```bash
sudo bash examples/kde-desktop/setup.sh
sudo reboot
```

| Option | |
|---|---|
| `--user NAME` | Desktop user. Default: the name in `/etc/headless-phone/factory-user`, or `admin` |
| `--autologin`, `--no-autologin` | Start Plasma directly (default), or ask for the password |
| `--force` | Replace KDE settings that differ; the old files are kept as numbered backups (`kwinrc.~1~`) |
| `--dry-run` | Print what would be done and change nothing |
| `--uninstall` | Go back to headless |

With autologin and no lock screen, **anyone who holds the device can use it as that user**. Use `--no-autologin`, and turn on the lock screen in System Settings, if that matters.

## What it changes

- Updates the system and installs the packages in [`packages-arch.txt`](packages-arch.txt) (`pacman -Syu`).
- Copies the settings in [`overlay/`](overlay/etc/skel/.config) to `/etc/skel/.config` and `~/.config`. Files that already exist are kept, unless you pass `--force`.
- Writes `/etc/sddm.conf.d/10-headless-kde.conf` (Wayland KWin with Breeze theme and `--inputmethod plasma-keyboard`), copies `kwinoutputconfig.json` to `/var/lib/sddm/.config/kwinoutputconfig.json` (owned by `sddm`) so the login screen matches the tablet's orientation, enables `sddm.service`, and boots to `graphical.target`.
- Runs `display-ctl default on`. Without it, `display-off` turns the screen off at every boot.
- Enables `iio-sensor-proxy.service` for rotation and, on Qualcomm devices that have it, `hexagonrpcd`.

`kwinoutputconfig.json` describes the panel of `xun`: `DSI-1`, 1200×1920, mounted upside down, scale 1.5. On another device, delete `~/.config/kwinoutputconfig.json` or set the screen up in System Settings. `kwinrc` turns tablet mode on; remove `TabletMode=on` for a desktop with keyboard and mouse.

## Back to headless

```bash
sudo bash examples/kde-desktop/setup.sh --uninstall
sudo reboot
```

This disables SDDM and `iio-sensor-proxy`, removes the SDDM configuration and the unchanged files in `/etc/skel` and `/var/lib/sddm/.config/kwinoutputconfig.json`, turns the screen off at boot and restores `multi-user.target`. Packages, your files and `~/.config` stay, and `hexagonrpcd` stays enabled, because the `xun` image enables it itself. To remove the main packages as well, look at the list `pacman` shows before you confirm:

```bash
sudo pacman -Rns plasma-desktop plasma-workspace sddm sddm-kcm
```
