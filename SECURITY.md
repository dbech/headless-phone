# Security Policy

## Supported Versions

Security fixes are applied to the `master` branch and published in the latest release and signed APT / Pacman package repositories (`repo.headless-phone.funnyhat.club`).

| Version | Supported |
| --- | --- |
| `master` / latest release (`v0.7.x`+) | Yes |
| Older releases (`< v0.7.0`) | No — upgrade to the latest release |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for suspected security vulnerabilities.

Use GitHub's **Private Vulnerability Reporting** for this repository:

- <https://github.com/dbech/headless-phone/security/advisories/new>

Include as much of the following as you can:

- Affected component (e.g., WebUSB installer / Cloudflare Pages Functions, `repo-worker`, APT/Pacman signing pipeline, `boot-ctl` / `packages/migrate/` / legacy `os-upgrade`, `mount-vendor`, `tools/flash.py`, or a specific device profile).
- Steps to reproduce or proof of concept.
- Potential impact and any suggested remediation.

You can expect an initial acknowledgment within a few days, followed by coordination on a fix and disclosure timeline.

## Scope

In-scope security boundaries include:

- **WebUSB Installer & Pages Functions (`web/`):** flasher guardrails, release checksum verification, ext4 WASM seed generation, CSP / security headers, and partition protection.
- **Package Repositories & Signing (`apt/`, `pacman/`, `repo-worker/`, `.github/workflows/`):** GPG signature verification (APT repository metadata and Pacman databases/packages), repository integrity, Cloudflare R2 publication, and CI supply-chain controls.
- **On-Device System Helpers (`rootfs/overlay/usr/local/sbin/`, `packages/`):** `mount-vendor` read-only partition/symlink enforcement, `boot-ctl` / `packages/migrate/` / legacy `os-upgrade` checksum, boot-image, and path/allowlist validation, and privilege boundaries.
- **Zero-Blob & Privacy Guarantees:** accidental inclusion of proprietary firmware blobs, private keys, or personal credentials.

### Out of Scope

- Attacks that require physical access to an already bootloader-unlocked phone over USB/fastboot (unlocked bootloaders do not provide hardware verified boot against a physically present attacker).
- Upstream vulnerabilities in Debian, Arch Linux ARM, Docker Engine, or vendor bootloader/firmware binaries unless caused or worsened by `headless-phone` configuration.

## Package Repository Signing Key

The official Debian APT repository metadata (`InRelease` / `Release.gpg`, authenticating `.deb` packages via SHA-256 checksums in `Packages`) and the Arch Linux ARM Pacman repository database, manifest, and `.pkg.tar.zst` packages published at `https://repo.headless-phone.funnyhat.club/{apt,pacman}` are signed with the following GPG key:

- **Fingerprint:** `CE9A 4C14 318D 0392 7428 7F5F 8D7F A9A6 2ED5 18E0`
- **Public key in this repository:**
  - `rootfs/overlay/etc/headless-phone/apt/headless-phone.asc`
  - `rootfs/arch/overlay/etc/headless-phone/pacman/headless-phone.asc`
