# Arch Linux ARM on the Xiaomi Redmi Pad SE 11" (`xun`)

An alternative to the Debian image in this repository, for using the tablet **as a tablet**: KDE Plasma with touch, sound and rotation. The same build also makes a headless image.

It shares the kernel source, the device-specific patches, the sound topology, the [boot shim](../devices/xun/README.md#boot-shim-and-ram-size), the initramfs and `mount-vendor` with the Debian port in [`devices/xun/`](../devices/xun/README.md). Everything specific to Arch is in this folder. It is not part of the web installer, `os-upgrade` or the releases.

> Tested on one tablet: 8 GB RAM, 256 GB, Huaxing panel. The 4 and 6 GB models take their RAM size from the bootloader in the same way but are untested, and so is the BOE panel.

## What works

| | |
|---|---|
| Screen, brightness, GPU | Works |
| Touch, on-screen keyboard | Works |
| Rotation (accelerometer) | Works |
| Wi-Fi | Works. 802.11w (protected management frames) is off, because the chip receives nothing with it |
| Bluetooth | The controller works and finds devices; pairing is untested |
| Speakers, internal microphone | Work |
| Headphones, headset microphone | Set up, but untested |
| Battery level, charging from USB | Works |
| Clock | Kept across restarts and corrected over the network; the hardware clock cannot be set |
| Video codec | Does not work, see [`devices/xun/`](../devices/xun/README.md#video-codec). Video is decoded by the CPU |
| Cameras | Not supported |
| Suspend | Untested and switched off; the power button turns the screen off |
| Vibration | The tablet has no motor |

Both variants were built from scratch with `build.sh`, and started without a failed service. For that test the root filesystem was unpacked into a folder on `userdata`; writing the finished `userdata` image with fastboot is untested.

## Build

On an arm64 or x86-64 Linux host, as a normal user:

```bash
arch/build.sh --desktop kde --ssh-key ~/.ssh/id_ed25519.pub
```

| Option | |
|---|---|
| `--desktop kde\|headless` | What to install. Default: `kde` |
| `--panel huaxing\|boe` | Display module. Default: `huaxing`; if the screen stays black, try the other one |
| `--user NAME` | Login name. Default: `arch` |
| `--ssh-key FILE` | Your public key. SSH does not accept passwords, so without a key you log in on the screen or over USB serial |
| `ARCH_PASSWORD=...` | Password of that user. Default: `headless` — change it with `passwd` |
| `TIMEZONE=...` | Default: `UTC` |

You need `git make bc bison flex python3 aarch64-linux-gnu-gcc curl gpg bsdtar mkfs.ext4 img2simg cpio gzip fdtput mkbootimg` and, on x86-64, `qemu-user` with binfmt_misc. `kernel`, `rootfs` and `boot` as arguments run only those steps.

The result is `out/xun-arch/boot.img` and `out/xun-arch/userdata-<desktop>.simg`.

## Install

You need an unlocked bootloader. **Writing `userdata` erases everything stored on the tablet, for both slots.** The commands below use slot A for Arch and leave slot B alone, so stock Android's boot files stay there. If slot A is your only working Android, keep a stock fastboot ROM at hand.

```bash
fastboot flash userdata out/xun-arch/userdata-kde.simg
fastboot flash boot_a out/xun-arch/boot.img
fastboot --set-active=a
fastboot reboot
```

To try a kernel without writing it, use `fastboot boot out/xun-arch/boot.img`.

Nothing else is written. The firmware comes from the tablet's own stock partitions, which are only read, so do not erase `super` (vendor and odm), `modem_a`, `bluetooth_a`, `dsp_a` or `persist`.

On the first start the root filesystem grows to the whole partition and pacman creates its keys.

## Use

- **Wi-Fi** without a screen: connect the tablet to a PC, open the USB serial port (`/dev/ttyACM0`), log in and run `nmcli device wifi connect NAME --ask`.
- **Updates**: `sudo pacman -Syu`. The kernel is not an Arch package. To update it, build again, copy the modules to `/usr/lib/modules` and flash `boot_a`.
- **Back to Android**: flash the stock ROM.

## Contents

| | |
|---|---|
| `build.sh`, `setup-rootfs.sh` | The build; the second script runs inside the new root |
| `packages/` | Package lists, and a PKGBUILD for the Qualcomm services that Arch Linux ARM lacks |
| `kernel/` | Patches on top of `devices/xun/patches/`, and the kernel options for a tablet |
| `overlay/`, `overlay-kde/` | Configuration files |

## Credits and licences

The touchscreen driver (patch 0004) and parts of the device tree come from [xushengfeng/redmi_pad_se_xun_linux](https://github.com/xushengfeng/redmi_pad_se_xun_linux); the speaker amplifier driver, the audio topology and the battery gauge and charger support live in [`devices/xun/`](../devices/xun/README.md). Those files carry their own licence headers (GPL-2.0-only; BSD-3-Clause for the topology), which are kept. No vendor firmware is included or downloaded.
