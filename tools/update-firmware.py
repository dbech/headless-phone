#!/usr/bin/env python3
"""Safe stock firmware updater for headless-phone (Windows + Linux).

Updates stock Pixel firmware from a verified GrapheneOS or Google factory image
directory WITHOUT touching Debian's `userdata` rootfs or the headless-phone
boot image set (`boot`, `init_boot`, `vendor_boot`, `vendor_kernel_boot`,
`dtbo`, `vbmeta`):

  1. Validates ALL firmware images, product codename agreement (across
     `android-info.txt`, `bootloader-<product>-*.img`, `radio-<product>-*.img`,
     `flash-all.sh`/`script.txt`, and `--device`), split `super` chunk count,
     and connected device state (`product`, `slot-count == 2`,
     `unlocked == yes`, pinned `-s <serial>`) BEFORE flashing anything.
  2. Updates `bootloader` on BOTH A/B slots safely using the GrapheneOS
     `flash-all.sh` two-pass `--slot=other` + `--set-active=other` +
     `reboot-bootloader` sequence (never overwriting the active slot first),
     waiting for the pinned serial to return and verifying both flipped
     `current-slot` and updated `version-bootloader` after EACH pass.
  3. Updates `radio` (baseband) on both A/B slots (`--slot=all`) and waits for
     the pinned serial after `reboot-bootloader`.
  4. Optionally updates the `super` partition (`super_1.img..super_N.img` or
     monolithic `super.img`) so read-only `/vendor` firmware blobs stay current.
     For split `super`, verifies live `max-download-size`, explicitly switches
     to slot `a` (`--set-active=a`), and verifies `current-slot == a` before
     flashing (per GrapheneOS `flash-all.sh`: the layout of the split super
     partition depends on the current slot, hardcoded to slot A).
  5. Restores the active A/B slot (explicit `--slot` or pre-update slot).

Note on `slot-successful` after `--set-active`:
  `fastboot --set-active=<slot>` resets `slot-successful:<slot>` to `no`.
  - On devices with `BOOTCTRL_BACKEND=devinfo` (e.g. `raven`, `oriole`, `rango`) or `gpt-ab`
    (e.g. `flame`, `pdx223`), Linux marks the active slot successful again automatically on
    the next healthy boot.
  - On devices with `BOOTCTRL_BACKEND=none` (e.g. experimental profiles), `slot-retry-count`
    will decrement on each reboot unless slot-success is marked manually.

Every fastboot command passes a strict allowlist/denylist guard that refuses
`erase`, `format`, `-w`, `update`, or any operation targeting `userdata`,
`metadata`, `boot*`, `init_boot*`, `vendor_boot*`, `vendor_kernel_boot*`,
`dtbo*`, `vbmeta*`, `misc`, `devinfo`, or Sony/Qualcomm calibration/radio
partitions (`ta`, `ltabel`, `ltalabel`, `modemst1`, `modemst2`, `fsg`, `fsc`).

Note on non-Pixel / mainline devices (e.g. Sony Xperia 1 IV / `pdx223`):
  This tool targets Pixel/GrapheneOS factory images (`bootloader` + `radio` +
  `super`) only. Sony Xperia firmware must be updated via official Sony/Newflasher
  tooling.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from verify_device_profiles import parse_env_file  # noqa: E402

ALLOWED_FLASH_PARTITIONS = frozenset({"bootloader", "radio", "super"})
ALLOWED_SLOTS = frozenset({"a", "b"})
ALLOWED_SET_ACTIVE_VALUES = frozenset({"a", "b", "other"})
ALLOWED_FLASH_SLOTS_BY_PART: dict[str, frozenset[str | None]] = {
    # Bootloader MUST always use --slot=other (never overwrite the running slot directly).
    "bootloader": frozenset({"other"}),
    # Radio is A/B slotted (modem_a / modem_b); update both slots cleanly.
    "radio": frozenset({"all", "a", "b", None}),
    # super is a single non-slotted physical partition.
    "super": frozenset({None}),
}

FORBIDDEN_FASTBOOT_TOKENS = frozenset(
    {
        "erase",
        "format",
        "oem",
        "flashing",
        "update",
        "-w",
        "--wipe",
    }
)
FORBIDDEN_PARTITIONS = frozenset(
    {
        "userdata",
        "metadata",
        "boot",
        "boot_a",
        "boot_b",
        "vendor_boot",
        "vendor_boot_a",
        "vendor_boot_b",
        "vendor_kernel_boot",
        "vendor_kernel_boot_a",
        "vendor_kernel_boot_b",
        "init_boot",
        "init_boot_a",
        "init_boot_b",
        "dtbo",
        "dtbo_a",
        "dtbo_b",
        "vbmeta",
        "vbmeta_a",
        "vbmeta_b",
        "vbmeta_system",
        "vbmeta_system_a",
        "vbmeta_system_b",
        "vbmeta_vendor",
        "vbmeta_vendor_a",
        "vbmeta_vendor_b",
        "misc",
        "devinfo",
        "persist",
        "efs",
        "efs_backup",
        "pvmfw",
        "pvmfw_a",
        "pvmfw_b",
        # Critical Sony/Xiaomi/Qualcomm calibration, trim-area, OEM cust, and modem NV partitions (defense-in-depth).
        "ta",
        "ltabel",
        "ltalabel",
        "cust",
        "modemst1",
        "modemst2",
        "fsg",
        "fsc",
    }
)

SUPER_CHUNK_RE = re.compile(r"^super_(\d+)\.img$")
BOOTLOADER_FILENAME_RE = re.compile(r"^bootloader-([A-Za-z0-9_]+)-(.+)\.img$", re.IGNORECASE)
BOOTLOADER_VERSION_RE = re.compile(r"^([A-Za-z0-9_]+)-(\d+(?:\.\d+)*)-(\d+)$")
RADIO_FILENAME_RE = re.compile(r"^radio-([A-Za-z0-9_]+)-(.+)\.img$", re.IGNORECASE)
REQUIRE_LINE_RE = re.compile(r"^require\s+([A-Za-z0-9._-]+)\s*=\s*(.+)$")

SCRIPT_PRODUCT_RE = re.compile(r"^check-var\s+product\s+([A-Za-z0-9_]+)$")
SCRIPT_MAX_DL_RE = re.compile(r"^check-var\s+max-download-size\s+(0x[0-9a-fA-F]+|\d+)$")
SCRIPT_BOOTLOADER_RE = re.compile(r"^flash\s+bootloader\s+(?:\./)?(\S+)(?:\s+.*)?$")
SCRIPT_SUPER_CHUNK_RE = re.compile(r"^flash\s+super\s+(?:\./)?super_(\d+)\.img$")

FLASH_ALL_PRODUCT_RE = re.compile(
    r'^if\s+(?:!\s*)?\[\s*"?\$product"?\s*(?:=|==|!=)\s*"?([A-Za-z0-9_]+)"?\s*\]'
)
FLASH_ALL_MAX_DL_RE = re.compile(
    r'^if\s+(?:!\s*)?\[\s*"?\$maxdownloadsize"?\s*(?:=|==|!=)\s*"?(0x[0-9a-fA-F]+|\d+)"?\s*\]'
)
FLASH_ALL_BOOTLOADER_RE = re.compile(
    r'^(?:fastboot|"\$?fastboot")\s+(?:--[^\s]+\s+)*flash\s+(?:--slot=\S+\s+)?bootloader\s+"?(?:\./)?([^\s"]+)"?(?:\s|$)'
)
FLASH_ALL_SUPER_CHUNK_RE = re.compile(
    r'^(?:fastboot|"\$?fastboot")\s+(?:--[^\s]+\s+)*flash\s+super\s+"?(?:\./)?super_(\d+)\.img"?(?:\s|$)'
)
FLASH_ALL_SUPER_ECHO_RE = re.compile(r"^echo\s+Flashing\s+super,\s*(\d+)/(\d+)\s*$")

DEFAULT_REBOOT_WAIT_SECONDS = 5.0
DEFAULT_REBOOT_TIMEOUT_SECONDS = 60.0
DEFAULT_POLL_INTERVAL_SECONDS = 1.0

SLOT_SUCCESSFUL_NOTE = (
    "Note: `fastboot --set-active=<slot>` resets `slot-successful:<slot>` to `no`.\n"
    "  - On devices with BOOTCTRL_BACKEND=devinfo (e.g. raven, oriole, rango) or gpt-ab (e.g. flame, pdx223),\n"
    "    Linux marks the active slot successful again automatically on the next healthy boot.\n"
    "  - On devices with BOOTCTRL_BACKEND=none (e.g. experimental profiles), `slot-retry-count` will\n"
    "    decrement on reboot unless slot-success is marked manually.\n"
    "  - Scope: Pixel/GrapheneOS factory images (bootloader + radio + super) only.\n"
    "    Sony Xperia / mainline devices (e.g. pdx223) must use official Sony/Newflasher tooling."
)


@dataclass(frozen=True)
class AndroidInfo:
    boards: tuple[str, ...] = ()
    version_bootloader: str | None = None
    version_baseband: str | None = None
    required_partitions: tuple[str, ...] = ()


@dataclass(frozen=True)
class InstallerManifest:
    sources: tuple[str, ...] = ()
    product: str | None = None
    bootloader_version: str | None = None
    super_count: int | None = None
    max_download_size: int | None = None
    max_download_size_raw: str | None = None


@dataclass(frozen=True)
class FirmwareBundle:
    firmware_dir: Path
    bootloader_img: Path
    radio_img: Path
    super_imgs: tuple[Path, ...]
    super_is_split: bool
    expected_products: tuple[str, ...]
    expected_bootloader_versions: tuple[str, ...]
    android_info: AndroidInfo | None
    manifest: InstallerManifest | None = None


@dataclass(frozen=True)
class FastbootStep:
    args: tuple[str, ...]
    description: str
    wait_after_seconds: float = 0.0
    wait_for_device_after: bool = False
    verify_slot_after: str | None = None
    verify_bootloader_version_after: bool = False
    verify_max_download_size_before: bool = False


DEVICES_DIR = Path(__file__).resolve().parent.parent / "devices"


def _parse_device_env_fields(env_path: Path) -> dict[str, str]:
    try:
        return parse_env_file(env_path.read_text(encoding="utf-8"), source_label=str(env_path), strict=True)
    except ValueError as exc:
        raise SystemExit(f"ERROR: invalid device profile {env_path}: {exc}") from exc


def _list_supported_firmware_devices() -> list[str]:
    """Return sorted codenames of in-repo Pixel/GrapheneOS profiles (KERNEL_BACKEND=grapheneos-*)."""
    if not DEVICES_DIR.is_dir():
        return []
    supported: list[str] = []
    for env_path in sorted(DEVICES_DIR.glob("*/device.env")):
        fields = _parse_device_env_fields(env_path)
        backend = fields.get("KERNEL_BACKEND", "").strip().lower()
        if backend.startswith("grapheneos-"):
            codename = fields.get("DEVICE_CODENAME", env_path.parent.name).strip().lower()
            if codename and codename not in supported:
                supported.append(codename)
    return supported


def _resolve_device_profile(device: str | None) -> tuple[str, dict[str, str]] | None:
    """Resolve a device codename or FASTBOOT_PRODUCTS alias against in-repo devices/*/device.env."""
    if not device:
        return None
    norm = device.strip().lower()
    if not norm or not re.fullmatch(r"[a-z0-9._-]+", norm):
        return None
    if not DEVICES_DIR.is_dir():
        return None

    direct = DEVICES_DIR / norm / "device.env"
    if direct.is_file():
        fields = _parse_device_env_fields(direct)
        codename = fields.get("DEVICE_CODENAME", norm).strip().lower() or norm
        return codename, fields

    for env_path in sorted(DEVICES_DIR.glob("*/device.env")):
        fields = _parse_device_env_fields(env_path)
        codename = fields.get("DEVICE_CODENAME", env_path.parent.name).strip().lower()
        products = [
            tok.lower()
            for tok in re.split(r"[\s,]+", fields.get("FASTBOOT_PRODUCTS", ""))
            if tok
        ]
        if norm == codename or norm in products:
            return codename, fields
    return None


def assert_supported_firmware_device(device: str | None) -> None:
    """Strict allowlist gate: require an in-repo Pixel/GrapheneOS profile (KERNEL_BACKEND=grapheneos-*)."""
    if not device or not device.strip():
        raise SystemExit(
            "ERROR: empty or missing target device for tools/update-firmware.py. "
            "update-firmware.py targets only supported in-repo Pixel/GrapheneOS profiles "
            "(devices/*/device.env with KERNEL_BACKEND=grapheneos-*)."
        )
    resolved = _resolve_device_profile(device)
    if resolved is None:
        supported = _list_supported_firmware_devices()
        supported_str = ", ".join(supported) if supported else "<none>"
        raise SystemExit(
            f"ERROR: unknown/unsupported device '{device}' for tools/update-firmware.py. "
            f"update-firmware.py targets only supported in-repo Pixel/GrapheneOS profiles "
            f"(KERNEL_BACKEND=grapheneos-*: {supported_str}); "
            "non-Pixel / Sony Xperia firmware must be updated via OEM/Newflasher tooling."
        )
    codename, fields = resolved
    backend = fields.get("KERNEL_BACKEND", "").strip().lower()
    if not backend.startswith("grapheneos-"):
        dev_name = fields.get("DEVICE_NAME") or codename
        raise SystemExit(
            f"ERROR: device '{device}' (profile '{codename}' / {dev_name}, KERNEL_BACKEND={backend!r}) "
            "is not supported by tools/update-firmware.py. "
            "update-firmware.py targets Pixel/GrapheneOS factory images (bootloader + radio + super); "
            "Sony Xperia / non-Pixel firmware must be updated via official Sony/Newflasher tooling."
        )


def other_slot(slot: str) -> str:
    if slot == "a":
        return "b"
    if slot == "b":
        return "a"
    raise ValueError(f"Invalid A/B slot: {slot!r}")


def parse_size_int(raw: str, label: str) -> int:
    text = raw.strip()
    try:
        value = int(text, 0)
    except ValueError as exc:
        raise SystemExit(f"ERROR: invalid {label} value {raw!r} (expected hex or decimal integer)") from exc
    if value <= 0:
        raise SystemExit(f"ERROR: {label} must be > 0 (got {raw!r})")
    return value


def find_fastboot(allow_missing: bool = False) -> str:
    exe = "fastboot.exe" if platform.system() == "Windows" else "fastboot"
    hit = shutil.which(exe) or shutil.which("fastboot")
    if hit:
        return hit
    candidates: list[Path] = []
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / exe)
        candidates.append(Path("C:/platform-tools") / exe)
    else:
        candidates.extend(
            [
                Path.home() / "Android" / "Sdk" / "platform-tools" / exe,
                Path("/usr/lib/android-sdk/platform-tools") / exe,
            ]
        )
    for p in candidates:
        if p.is_file():
            return str(p)
    if allow_missing:
        return "fastboot"
    raise SystemExit("ERROR: fastboot not found on PATH or Android SDK platform-tools")


def parse_image_filename_metadata(path: Path, kind: str) -> tuple[str | None, str | None]:
    """Extract (product, version) from bootloader-<product>-<ver>.img or radio-<product>-<ver>.img."""
    pattern = BOOTLOADER_FILENAME_RE if kind == "bootloader" else RADIO_FILENAME_RE
    m = pattern.match(path.name)
    if not m:
        return None, None
    return m.group(1).strip().lower(), m.group(2).strip()


def parse_android_info(path: Path) -> AndroidInfo:
    """Parse AOSP/GrapheneOS android-info.txt requirements."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"ERROR: failed to read {path}: {exc}") from exc

    board_sets: list[list[str]] = []
    version_bootloader: str | None = None
    version_baseband: str | None = None
    required_partitions: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = REQUIRE_LINE_RE.match(line)
        if not m:
            continue
        key = m.group(1).strip().lower()
        val = m.group(2).strip()
        if key in ("board", "product"):
            entries = [part.strip().lower() for part in val.split("|") if part.strip()]
            if not entries:
                raise SystemExit(f"ERROR: empty 'require {key}=' entry in {path}")
            board_sets.append(entries)
        elif key == "version-bootloader":
            version_bootloader = val
        elif key == "version-baseband":
            version_baseband = val
        elif key == "partition-exists":
            part = val.split("|", 1)[0].strip().lower()
            if not part:
                raise SystemExit(f"ERROR: empty 'require {key}=' entry in {path}")
            required_partitions.append(part)

    boards: tuple[str, ...] = ()
    if board_sets:
        common = board_sets[0]
        for extra in board_sets[1:]:
            extra_set = set(extra)
            common = [b for b in common if b in extra_set]
        if not common:
            raise SystemExit(f"ERROR: conflicting board/product requirements in {path}")
        boards = tuple(dict.fromkeys(common))

    return AndroidInfo(
        boards=boards,
        version_bootloader=version_bootloader,
        version_baseband=version_baseband,
        required_partitions=tuple(dict.fromkeys(required_partitions)),
    )


def _validate_manifest_super_indices(indices: list[int], path: Path) -> int | None:
    if not indices:
        return None
    expected = list(range(1, len(indices) + 1))
    if indices != expected:
        raise SystemExit(
            f"ERROR: non-contiguous split super chunk sequence in {path.name}: "
            f"found {indices}, expected 1..{len(indices)}"
        )
    return len(indices)


def parse_script_txt(path: Path) -> InstallerManifest:
    """Parse GrapheneOS installer script.txt for product, bootloader version, max-download-size, and split super count."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"ERROR: failed to read {path}: {exc}") from exc

    product: str | None = None
    bl_product: str | None = None
    bl_version: str | None = None
    max_dl: int | None = None
    max_dl_raw: str | None = None
    super_indices: list[int] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m_prod = SCRIPT_PRODUCT_RE.match(line)
        if m_prod:
            found_prod = m_prod.group(1).strip().lower()
            if product is not None and product != found_prod:
                raise SystemExit(f"ERROR: conflicting product checks in {path.name}: {product!r} vs {found_prod!r}")
            product = found_prod
            continue
        m_dl = SCRIPT_MAX_DL_RE.match(line)
        if m_dl:
            found_raw = m_dl.group(1).strip()
            found_val = parse_size_int(found_raw, f"max-download-size in {path.name}")
            if max_dl is not None and max_dl != found_val:
                raise SystemExit(
                    f"ERROR: conflicting max-download-size checks in {path.name}: {max_dl_raw!r} vs {found_raw!r}"
                )
            max_dl = found_val
            max_dl_raw = found_raw
            continue
        m_bl = SCRIPT_BOOTLOADER_RE.match(line)
        if m_bl:
            found_bl_prod, found_bl_ver = parse_image_filename_metadata(Path(m_bl.group(1)), "bootloader")
            if found_bl_prod is not None:
                if bl_product is not None and bl_product != found_bl_prod:
                    raise SystemExit(
                        f"ERROR: conflicting bootloader product targets in {path.name}: "
                        f"{bl_product!r} vs {found_bl_prod!r}"
                    )
                bl_product = found_bl_prod
            if found_bl_ver is not None:
                if bl_version is not None and bl_version.lower() != found_bl_ver.lower():
                    raise SystemExit(
                        f"ERROR: conflicting bootloader versions in {path.name}: "
                        f"{bl_version!r} vs {found_bl_ver!r}"
                    )
                bl_version = found_bl_ver
            continue
        m_super = SCRIPT_SUPER_CHUNK_RE.match(line)
        if m_super:
            super_indices.append(int(m_super.group(1)))

    if product is not None and bl_product is not None and product != bl_product:
        raise SystemExit(
            f"ERROR: product mismatch in {path.name}: product check is {product!r}, "
            f"but bootloader image targets {bl_product!r}"
        )

    return InstallerManifest(
        sources=(path.name,),
        product=product or bl_product,
        bootloader_version=bl_version,
        super_count=_validate_manifest_super_indices(super_indices, path),
        max_download_size=max_dl,
        max_download_size_raw=max_dl_raw,
    )


def parse_flash_all_sh(path: Path) -> InstallerManifest:
    """Parse GrapheneOS/factory flash-all.sh for product, bootloader version, max-download-size, and split super count."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"ERROR: failed to read {path}: {exc}") from exc

    product: str | None = None
    bl_product: str | None = None
    bl_version: str | None = None
    max_dl: int | None = None
    max_dl_raw: str | None = None
    super_indices: list[int] = []
    echo_totals: set[int] = set()

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m_prod = FLASH_ALL_PRODUCT_RE.match(line)
        if m_prod:
            found_prod = m_prod.group(1).strip().lower()
            if product is not None and product != found_prod:
                raise SystemExit(f"ERROR: conflicting product checks in {path.name}: {product!r} vs {found_prod!r}")
            product = found_prod
            continue
        m_dl = FLASH_ALL_MAX_DL_RE.match(line)
        if m_dl:
            found_raw = m_dl.group(1).strip()
            found_val = parse_size_int(found_raw, f"max-download-size in {path.name}")
            if max_dl is not None and max_dl != found_val:
                raise SystemExit(
                    f"ERROR: conflicting max-download-size checks in {path.name}: {max_dl_raw!r} vs {found_raw!r}"
                )
            max_dl = found_val
            max_dl_raw = found_raw
            continue
        m_bl = FLASH_ALL_BOOTLOADER_RE.match(line)
        if m_bl:
            found_bl_prod, found_bl_ver = parse_image_filename_metadata(Path(m_bl.group(1)), "bootloader")
            if found_bl_prod is not None:
                if bl_product is not None and bl_product != found_bl_prod:
                    raise SystemExit(
                        f"ERROR: conflicting bootloader product targets in {path.name}: "
                        f"{bl_product!r} vs {found_bl_prod!r}"
                    )
                bl_product = found_bl_prod
            if found_bl_ver is not None:
                if bl_version is not None and bl_version.lower() != found_bl_ver.lower():
                    raise SystemExit(
                        f"ERROR: conflicting bootloader versions in {path.name}: "
                        f"{bl_version!r} vs {found_bl_ver!r}"
                    )
                bl_version = found_bl_ver
            continue
        m_echo = FLASH_ALL_SUPER_ECHO_RE.match(line)
        if m_echo:
            echo_totals.add(int(m_echo.group(2)))
            continue
        m_super = FLASH_ALL_SUPER_CHUNK_RE.match(line)
        if m_super:
            super_indices.append(int(m_super.group(1)))

    if product is not None and bl_product is not None and product != bl_product:
        raise SystemExit(
            f"ERROR: product mismatch in {path.name}: product check is {product!r}, "
            f"but bootloader image targets {bl_product!r}"
        )

    super_count = _validate_manifest_super_indices(super_indices, path)
    if echo_totals:
        if len(echo_totals) > 1 or echo_totals != {super_count}:
            raise SystemExit(
                f"ERROR: inconsistent split super counts in {path.name}: "
                f"flash commands count={super_count}, echo totals={sorted(echo_totals)}"
            )

    return InstallerManifest(
        sources=(path.name,),
        product=product or bl_product,
        bootloader_version=bl_version,
        super_count=super_count,
        max_download_size=max_dl,
        max_download_size_raw=max_dl_raw,
    )


def load_installer_manifest(firmware_dir: Path) -> InstallerManifest | None:
    """Load and cross-check flash-all.sh and/or script.txt if present."""
    manifests: list[InstallerManifest] = []
    flash_all_path = firmware_dir / "flash-all.sh"
    if flash_all_path.is_file():
        manifests.append(parse_flash_all_sh(flash_all_path))
    script_path = firmware_dir / "script.txt"
    if script_path.is_file():
        manifests.append(parse_script_txt(script_path))

    if not manifests:
        return None
    if len(manifests) == 1:
        return manifests[0]

    first, second = manifests[0], manifests[1]
    if first.product and second.product and first.product != second.product:
        raise SystemExit(
            f"ERROR: product mismatch between {first.sources[0]} ({first.product!r}) "
            f"and {second.sources[0]} ({second.product!r})"
        )
    if (
        first.bootloader_version
        and second.bootloader_version
        and first.bootloader_version.lower() != second.bootloader_version.lower()
    ):
        raise SystemExit(
            f"ERROR: version-bootloader mismatch between {first.sources[0]} ({first.bootloader_version!r}) "
            f"and {second.sources[0]} ({second.bootloader_version!r})"
        )
    if first.super_count is not None and second.super_count is not None and first.super_count != second.super_count:
        raise SystemExit(
            f"ERROR: split super chunk count mismatch between {first.sources[0]} ({first.super_count}) "
            f"and {second.sources[0]} ({second.super_count})"
        )
    if (
        first.max_download_size is not None
        and second.max_download_size is not None
        and first.max_download_size != second.max_download_size
    ):
        raise SystemExit(
            f"ERROR: max-download-size mismatch between {first.sources[0]} ({first.max_download_size_raw}) "
            f"and {second.sources[0]} ({second.max_download_size_raw})"
        )

    return InstallerManifest(
        sources=first.sources + second.sources,
        product=first.product or second.product,
        bootloader_version=first.bootloader_version or second.bootloader_version,
        super_count=first.super_count if first.super_count is not None else second.super_count,
        max_download_size=(
            first.max_download_size if first.max_download_size is not None else second.max_download_size
        ),
        max_download_size_raw=first.max_download_size_raw or second.max_download_size_raw,
    )


def _require_nonempty_file(path: Path, label: str) -> Path:
    if not path.is_file():
        raise SystemExit(f"ERROR: missing {label} image: {path}")
    if path.stat().st_size == 0:
        raise SystemExit(f"ERROR: {label} image is empty (0 bytes): {path}")
    return path


def _find_unique_image(firmware_dir: Path, pattern: str, label: str) -> Path:
    matches = sorted(p for p in firmware_dir.glob(pattern) if p.is_file())
    if not matches:
        raise SystemExit(f"ERROR: missing required {label} image ({pattern}) in {firmware_dir}")
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches)
        raise SystemExit(f"ERROR: multiple {label} images found in {firmware_dir}: {names}")
    return _require_nonempty_file(matches[0], label)


def discover_super_images(
    firmware_dir: Path,
    *,
    expected_split_count: int | None = None,
    count_source: str | None = None,
) -> tuple[tuple[Path, ...], bool]:
    """Find either monolithic `super.img` or a verified complete `super_1.img..super_N.img` set.

    Returns `(paths, is_split)`. Refuses to guess completeness for split `super_*.img`
    chunks when neither `flash-all.sh`/`script.txt` nor `--super-count N` provides N.
    """
    monolithic = firmware_dir / "super.img"
    has_monolithic = monolithic.is_file()

    numbered: list[tuple[int, Path]] = []
    for entry in firmware_dir.iterdir():
        if not entry.is_file():
            continue
        m = SUPER_CHUNK_RE.match(entry.name)
        if m:
            numbered.append((int(m.group(1)), entry))

    if has_monolithic and numbered:
        raise SystemExit(
            f"ERROR: ambiguous super images in {firmware_dir}: found both super.img and super_*.img chunks"
        )

    if has_monolithic:
        if expected_split_count is not None:
            src = count_source or "--super-count"
            raise SystemExit(
                f"ERROR: {src} expects {expected_split_count} split super_*.img chunk(s), "
                f"but {firmware_dir} contains monolithic super.img"
            )
        return (_require_nonempty_file(monolithic, "super"),), False

    if not numbered:
        raise SystemExit(
            f"ERROR: missing required super image (super.img or super_1.img..super_N.img) in {firmware_dir}. "
            "Use an unpacked GrapheneOS *-install-*.zip / factory directory, or pass --skip-super / --only-bootloader-radio."
        )

    numbered.sort(key=lambda pair: pair[0])
    indices = [idx for idx, _ in numbered]
    expected = list(range(1, len(numbered) + 1))
    if indices != expected:
        raise SystemExit(
            f"ERROR: non-contiguous super chunk numbering in {firmware_dir}: "
            f"found {indices}, expected contiguous 1..{len(numbered)}"
        )

    if expected_split_count is None:
        raise SystemExit(
            f"ERROR: found {len(numbered)} split super chunk(s) (super_1.img..super_{len(numbered)}.img) in "
            f"{firmware_dir}, but neither flash-all.sh nor script.txt defines the expected chunk count and "
            f"--super-count was not provided. Refusing to guess completeness; include flash-all.sh/script.txt "
            f"or pass --super-count {len(numbered)} to confirm."
        )

    if len(numbered) != expected_split_count:
        src = count_source or "manifest"
        raise SystemExit(
            f"ERROR: incomplete or mismatched split super chunks in {firmware_dir}: "
            f"found {len(numbered)} chunk(s) (super_1.img..super_{len(numbered)}.img), "
            f"but {src} expects {expected_split_count} chunk(s)"
        )

    return tuple(_require_nonempty_file(path, f"super_{idx}") for idx, path in numbered), True


def _resolve_expected_products(
    *,
    android_info: AndroidInfo | None,
    manifest: InstallerManifest | None,
    bootloader_img: Path,
    bootloader_product: str | None,
    radio_img: Path,
    radio_product: str | None,
    expected_device: str | None,
) -> tuple[str, ...]:
    """Cross-check product codenames across every source and fail closed if ambiguous or missing."""
    sources: list[tuple[str, tuple[str, ...]]] = []
    if android_info and android_info.boards:
        sources.append(("android-info.txt", android_info.boards))
    if bootloader_product:
        sources.append((f"bootloader filename '{bootloader_img.name}'", (bootloader_product,)))
    if radio_product:
        sources.append((f"radio filename '{radio_img.name}'", (radio_product,)))
    if manifest and manifest.product:
        sources.append((f"{'/'.join(manifest.sources)}", (manifest.product,)))

    # Validate pairwise agreement across all bundle-derived sources first.
    common: list[str] | None = None
    common_label = ""
    for label, products in sources:
        if common is None:
            common = list(products)
            common_label = label
            continue
        product_set = set(products)
        next_common = [p for p in common if p in product_set]
        if not next_common:
            raise SystemExit(
                f"ERROR: product mismatch — {common_label} targets [{', '.join(common)}], "
                f"but {label} targets [{', '.join(products)}]"
            )
        common = next_common
        common_label = f"{common_label} & {label}"

    normalized_device = expected_device.strip().lower() if expected_device else None
    if normalized_device:
        if common is not None and normalized_device not in common:
            raise SystemExit(
                f"ERROR: product mismatch — firmware ({common_label}) targets [{', '.join(common)}], "
                f"but --device '{normalized_device}' was requested"
            )
        return (normalized_device,)

    if not common:
        raise SystemExit(
            "ERROR: could not determine target product/board from firmware bundle "
            "(missing android-info.txt, unrecognizable product token in bootloader/radio filenames, "
            "no flash-all.sh/script.txt product check, and no --device specified). "
            "Refusing to flash without a verified target product."
        )

    return tuple(dict.fromkeys(common))


def _resolve_expected_bootloader_versions(
    *,
    android_info: AndroidInfo | None,
    manifest: InstallerManifest | None,
    bootloader_img: Path,
    bootloader_version: str | None,
    expected_bootloader: str | None,
) -> tuple[str, ...]:
    """Require and cross-check a known expected version-bootloader across all sources."""
    sources: list[tuple[str, tuple[str, ...]]] = []
    if android_info and android_info.version_bootloader:
        info_versions = tuple(
            dict.fromkeys(v.strip() for v in android_info.version_bootloader.split("|") if v.strip())
        )
        if not info_versions:
            raise SystemExit("ERROR: empty 'require version-bootloader=' entry in android-info.txt")
        sources.append(("android-info.txt version-bootloader", info_versions))
    if bootloader_version:
        sources.append((f"bootloader filename '{bootloader_img.name}'", (bootloader_version,)))
    if manifest and manifest.bootloader_version:
        sources.append((f"{'/'.join(manifest.sources)}", (manifest.bootloader_version,)))

    common: list[str] | None = None
    common_label = ""
    for label, versions in sources:
        if common is None:
            common = list(versions)
            common_label = label
            continue
        version_lower_set = {v.lower() for v in versions}
        next_common = [v for v in common if v.lower() in version_lower_set]
        if not next_common:
            raise SystemExit(
                f"ERROR: version-bootloader mismatch — {common_label} expects [{', '.join(common)}], "
                f"but {label} expects [{', '.join(versions)}]"
            )
        common = next_common
        common_label = f"{common_label} & {label}"

    if expected_bootloader is not None:
        cleaned = expected_bootloader.strip()
        if not cleaned:
            raise SystemExit("ERROR: --expected-bootloader must be a non-empty version string")
        if common is not None and cleaned.lower() not in {v.lower() for v in common}:
            raise SystemExit(
                f"ERROR: version-bootloader mismatch — firmware ({common_label}) expects [{', '.join(common)}], "
                f"but --expected-bootloader '{cleaned}' was requested"
            )
        return (cleaned,)

    if not common:
        raise SystemExit(
            f"ERROR: could not determine expected version-bootloader for '{bootloader_img.name}' "
            "(not parseable from bootloader-<product>-<version>.img, missing from android-info.txt "
            "and flash-all.sh/script.txt, and --expected-bootloader was not provided). "
            "Refusing to flash bootloader without post-reboot version-bootloader verification."
        )

    return tuple(dict.fromkeys(common))


def validate_firmware_dir(
    firmware_dir: Path,
    *,
    expected_device: str | None = None,
    expected_bootloader: str | None = None,
    include_super: bool = True,
    super_count: int | None = None,
) -> FirmwareBundle:
    """Validate ALL firmware files, manifests, product agreement, bootloader version & super count BEFORE fastboot."""
    if expected_device is not None:
        assert_supported_firmware_device(expected_device)
    if not firmware_dir.is_dir():
        raise SystemExit(f"ERROR: firmware directory does not exist: {firmware_dir}")
    if super_count is not None and super_count < 1:
        raise SystemExit(f"ERROR: --super-count must be >= 1 (got {super_count})")

    bootloader_img = _find_unique_image(firmware_dir, "bootloader-*.img", "bootloader")
    radio_img = _find_unique_image(firmware_dir, "radio-*.img", "radio")

    bl_product, bl_version = parse_image_filename_metadata(bootloader_img, "bootloader")
    radio_product, radio_version = parse_image_filename_metadata(radio_img, "radio")

    manifest = load_installer_manifest(firmware_dir)

    android_info: AndroidInfo | None = None
    info_path = firmware_dir / "android-info.txt"
    if info_path.is_file():
        android_info = parse_android_info(info_path)

    expected_products = _resolve_expected_products(
        android_info=android_info,
        manifest=manifest,
        bootloader_img=bootloader_img,
        bootloader_product=bl_product,
        radio_img=radio_img,
        radio_product=radio_product,
        expected_device=expected_device,
    )
    for prod in expected_products:
        assert_supported_firmware_device(prod)

    expected_bl_versions = _resolve_expected_bootloader_versions(
        android_info=android_info,
        manifest=manifest,
        bootloader_img=bootloader_img,
        bootloader_version=bl_version,
        expected_bootloader=expected_bootloader,
    )

    if android_info and android_info.version_baseband:
        bb_versions = [v.strip() for v in android_info.version_baseband.split("|") if v.strip()]
        if bb_versions:
            if radio_version is not None:
                if radio_version.lower() not in {v.lower() for v in bb_versions}:
                    raise SystemExit(
                        f"ERROR: radio filename '{radio_img.name}' (version '{radio_version}') does not match "
                        f"android-info.txt version-baseband '{android_info.version_baseband}'"
                    )
            elif not any(v.lower() in radio_img.name.lower() for v in bb_versions):
                raise SystemExit(
                    f"ERROR: radio filename '{radio_img.name}' does not match "
                    f"android-info.txt version-baseband '{android_info.version_baseband}'"
                )

    super_imgs: tuple[Path, ...] = ()
    super_is_split = False
    if include_super:
        manifest_super_count = manifest.super_count if manifest is not None else None
        manifest_src = "/".join(manifest.sources) if manifest is not None else None
        if manifest_super_count is not None:
            if super_count is not None and super_count != manifest_super_count:
                raise SystemExit(
                    f"ERROR: split super chunk count mismatch — {manifest_src} expects "
                    f"{manifest_super_count} chunk(s), but --super-count {super_count} was specified"
                )
            expected_split_count: int | None = manifest_super_count
            count_source: str | None = manifest_src
        elif super_count is not None:
            expected_split_count = super_count
            count_source = "--super-count"
        else:
            expected_split_count = None
            count_source = None
        super_imgs, super_is_split = discover_super_images(
            firmware_dir,
            expected_split_count=expected_split_count,
            count_source=count_source,
        )

    return FirmwareBundle(
        firmware_dir=firmware_dir,
        bootloader_img=bootloader_img,
        radio_img=radio_img,
        super_imgs=super_imgs,
        super_is_split=super_is_split,
        expected_products=expected_products,
        expected_bootloader_versions=expected_bl_versions,
        android_info=android_info,
        manifest=manifest,
    )


def assert_safe_fastboot_args(args: list[str] | tuple[str, ...]) -> None:
    """Defense-in-depth guardrail: allow ONLY safe firmware-update fastboot operations.

    Raises ValueError on any attempt to erase/format/wipe or touch userdata,
    metadata, boot*, init_boot*, vendor_boot*, vendor_kernel_boot*, dtbo*,
    vbmeta*, misc, or devinfo.
    """
    tokens = list(args)
    if not tokens:
        raise ValueError("Refusing empty fastboot command")

    # `fastboot devices` takes no serial selector or extra arguments.
    if tokens == ["devices"]:
        return

    # Strip optional leading `-s <serial>`.
    if len(tokens) >= 2 and tokens[0] == "-s":
        if not tokens[1] or tokens[1].startswith("-"):
            raise ValueError(f"Refusing invalid -s serial argument in {list(args)!r}")
        tokens = tokens[2:]
    if not tokens:
        raise ValueError("Refusing fastboot command with only -s <serial>")

    lowered = [t.lower() for t in tokens]
    for tok in lowered:
        if tok in FORBIDDEN_FASTBOOT_TOKENS:
            raise ValueError(f"Refusing forbidden fastboot operation '{tok}' in {list(args)!r}")

    op = tokens[0]
    if op == "getvar":
        if len(tokens) != 2 or not tokens[1]:
            raise ValueError(f"Refusing malformed getvar command: {list(args)!r}")
        return

    if op in ("reboot-bootloader", "reboot"):
        if len(tokens) != 1:
            raise ValueError(f"Refusing unexpected arguments to {op}: {list(args)!r}")
        return

    if op.startswith("--set-active="):
        slot_val = op.split("=", 1)[1]
        if len(tokens) != 1 or slot_val not in ALLOWED_SET_ACTIVE_VALUES:
            raise ValueError(f"Refusing unsafe --set-active command: {list(args)!r}")
        return

    if op == "flash":
        idx = 1
        slot_arg: str | None = None
        if idx < len(tokens) and tokens[idx].startswith("--slot="):
            slot_arg = tokens[idx].split("=", 1)[1]
            idx += 1
        if len(tokens) - idx != 2:
            raise ValueError(f"Refusing malformed flash command: {list(args)!r}")
        partition = tokens[idx]
        image_path = tokens[idx + 1]
        if not image_path:
            raise ValueError(f"Refusing flash command with empty image path: {list(args)!r}")
        if partition.lower() in FORBIDDEN_PARTITIONS or partition not in ALLOWED_FLASH_PARTITIONS:
            raise ValueError(
                f"Refusing to flash forbidden/non-firmware partition '{partition}' in {list(args)!r}"
            )
        allowed_slots = ALLOWED_FLASH_SLOTS_BY_PART[partition]
        if slot_arg not in allowed_slots:
            raise ValueError(
                f"Refusing unsafe slot selector '--slot={slot_arg}' for partition '{partition}' in {list(args)!r}"
            )
        return

    raise ValueError(f"Refusing unexpected fastboot command: {list(args)!r}")


def build_firmware_plan(
    bundle: FirmwareBundle,
    *,
    restore_slot: str | None = None,
    reboot: bool = False,
    reboot_wait: float = DEFAULT_REBOOT_WAIT_SECONDS,
) -> list[FastbootStep]:
    """Construct the ordered, validated fastboot command sequence."""
    if restore_slot is not None and restore_slot not in ALLOWED_SLOTS:
        raise SystemExit(f"ERROR: invalid slot '{restore_slot}' (expected 'a' or 'b')")
    if reboot_wait < 0:
        raise SystemExit(f"ERROR: --reboot-wait must be >= 0 (got {reboot_wait})")
    if not bundle.expected_bootloader_versions:
        raise SystemExit(
            "ERROR: refusing to build bootloader update plan without a verified expected version-bootloader"
        )

    steps: list[FastbootStep] = [
        # Pass 1: flash inactive ("other") slot first so running bootloader stays intact.
        FastbootStep(
            args=("flash", "--slot=other", "bootloader", str(bundle.bootloader_img)),
            description="Flash bootloader to inactive (other) slot [pass 1/2]",
        ),
        FastbootStep(
            args=("--set-active=other",),
            description="Activate newly flashed bootloader slot [pass 1/2]",
        ),
        FastbootStep(
            args=("reboot-bootloader",),
            description="Reboot into newly flashed bootloader and verify slot + version-bootloader [pass 1/2]",
            wait_after_seconds=reboot_wait,
            wait_for_device_after=True,
            verify_slot_after="other",
            verify_bootloader_version_after=True,
        ),
        # Pass 2: now running the new bootloader, update the original slot and switch back.
        FastbootStep(
            args=("flash", "--slot=other", "bootloader", str(bundle.bootloader_img)),
            description="Flash bootloader to original (now other) slot [pass 2/2]",
        ),
        FastbootStep(
            args=("--set-active=other",),
            description="Switch active slot back to original slot [pass 2/2]",
        ),
        FastbootStep(
            args=("reboot-bootloader",),
            description="Reboot bootloader and verify original slot + version-bootloader [pass 2/2]",
            wait_after_seconds=reboot_wait,
            wait_for_device_after=True,
            verify_slot_after="initial",
            verify_bootloader_version_after=True,
        ),
        # Radio (baseband): flash both A/B modem slots and reload bootloader.
        FastbootStep(
            args=("flash", "--slot=all", "radio", str(bundle.radio_img)),
            description="Flash radio (baseband) firmware on both A/B slots",
        ),
        FastbootStep(
            args=("reboot-bootloader",),
            description="Reboot bootloader after radio update",
            wait_after_seconds=reboot_wait,
            wait_for_device_after=True,
        ),
    ]

    if bundle.super_imgs:
        need_max_dl_check = bundle.super_is_split or (
            bundle.manifest is not None and bundle.manifest.max_download_size is not None
        )
        if bundle.super_is_split:
            # Per GrapheneOS flash-all.sh: layout of the super partition depends on
            # the current slot, which is hardcoded to slot A.
            steps.append(
                FastbootStep(
                    args=("--set-active=a",),
                    description="Switch active slot to 'a' and verify current-slot=a before flashing split super",
                    verify_slot_after="a",
                    verify_max_download_size_before=need_max_dl_check,
                )
            )
            need_max_dl_check = False

        total_super = len(bundle.super_imgs)
        for idx, simg in enumerate(bundle.super_imgs, 1):
            label = f" ({idx}/{total_super})" if total_super > 1 else ""
            steps.append(
                FastbootStep(
                    args=("flash", "super", str(simg)),
                    description=f"Flash super partition{label} for updated /vendor firmware blobs",
                    verify_max_download_size_before=(idx == 1 and need_max_dl_check),
                )
            )

    if restore_slot is not None:
        steps.append(
            FastbootStep(
                args=(f"--set-active={restore_slot}",),
                description=f"Ensure active A/B slot is set to '{restore_slot}'",
            )
        )

    if reboot:
        steps.append(
            FastbootStep(
                args=("reboot",),
                description="Reboot device into OS",
            )
        )

    for step in steps:
        assert_safe_fastboot_args(step.args)

    return steps


def parse_fastboot_devices(output: str) -> tuple[list[str], list[str]]:
    """Parse `fastboot devices` output into (ready_serials, permission_error_lines)."""
    ready: list[str] = []
    perm_errors: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "no permissions" in line.lower() or line.startswith("????????????"):
            perm_errors.append(line)
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1].lower() == "fastboot":
            serial = parts[0]
            if serial not in ready:
                ready.append(serial)
    return ready, perm_errors


def list_fastboot_devices(fastboot: str) -> tuple[list[str], list[str]]:
    args = ["devices"]
    assert_safe_fastboot_args(args)
    cmd = [fastboot, *args]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = f"{res.stdout}\n{res.stderr}"
    if res.returncode != 0:
        raise SystemExit(
            f"ERROR: fastboot devices failed (exit {res.returncode}): {combined.strip()}"
        )
    return parse_fastboot_devices(res.stdout)


def resolve_device_serial(fastboot: str, explicit_serial: str | None) -> str:
    """Resolve and pin a single fastboot serial for the entire session across reboots."""
    if explicit_serial is not None:
        cleaned = explicit_serial.strip()
        if not cleaned or cleaned.startswith("-"):
            raise SystemExit(f"ERROR: invalid --serial value {explicit_serial!r}")
        return cleaned

    ready, perm_errors = list_fastboot_devices(fastboot)
    if perm_errors:
        raise SystemExit(
            "ERROR: fastboot device detected without sufficient permissions "
            f"(check USB/udev rules): {'; '.join(perm_errors)}"
        )
    if not ready:
        raise SystemExit(
            "ERROR: no fastboot devices detected; connect the target phone in bootloader/fastboot mode "
            "or verify USB drivers/udev rules"
        )
    if len(ready) > 1:
        raise SystemExit(
            f"ERROR: multiple fastboot devices detected ({', '.join(ready)}); "
            "pass --serial <serial> to pin the target device"
        )
    return ready[0]


def wait_for_fastboot_device(
    fastboot: str,
    serial: str,
    *,
    initial_wait: float = DEFAULT_REBOOT_WAIT_SECONDS,
    timeout: float = DEFAULT_REBOOT_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
) -> None:
    """Wait after reboot-bootloader until the pinned serial returns in fastboot mode."""
    if initial_wait > 0:
        time.sleep(initial_wait)

    deadline = time.monotonic() + timeout
    last_detail = "no fastboot devices detected"

    while True:
        args = ["devices"]
        assert_safe_fastboot_args(args)
        cmd = [fastboot, *args]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            ready, perm_errors = parse_fastboot_devices(res.stdout)
            if serial in ready:
                return
            details: list[str] = []
            if ready:
                details.append(f"saw other serial(s): {', '.join(ready)}")
            if perm_errors:
                details.append(f"permission errors: {'; '.join(perm_errors)}")
            last_detail = "; ".join(details) if details else "no fastboot devices detected"
        else:
            combined = f"{res.stdout}\n{res.stderr}".strip()
            last_detail = f"fastboot devices exited {res.returncode}: {combined}"

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SystemExit(
                f"ERROR: timed out waiting for pinned fastboot device '{serial}' to return after "
                f"reboot-bootloader (timeout={timeout:g}s; last status: {last_detail})"
            )
        if poll_interval > 0:
            time.sleep(min(poll_interval, remaining))


def parse_fastboot_getvar(output: str, var: str) -> str | None:
    """Extract `<var>: <value>` from fastboot getvar stdout/stderr output."""
    pattern = re.compile(rf"^(?:\(bootloader\)\s*)?{re.escape(var)}:\s*(.+?)\s*$", re.MULTILINE)
    m = pattern.search(output)
    return m.group(1).strip() if m else None


def query_fastboot_var(fastboot: str, serial: str | None, var: str) -> str:
    full_args = (["-s", serial] if serial else []) + ["getvar", var]
    assert_safe_fastboot_args(full_args)
    cmd = [fastboot, *full_args]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = f"{res.stdout}\n{res.stderr}"
    if res.returncode != 0:
        raise SystemExit(
            f"ERROR: fastboot getvar {var} failed (exit {res.returncode}): {combined.strip()}"
        )
    val = parse_fastboot_getvar(combined, var)
    if val is None:
        raise SystemExit(f"ERROR: could not parse '{var}' from fastboot getvar output:\n{combined.strip()}")
    return val


def query_fastboot_var_optional(fastboot: str, serial: str | None, var: str) -> str | None:
    full_args = (["-s", serial] if serial else []) + ["getvar", var]
    assert_safe_fastboot_args(full_args)
    cmd = [fastboot, *full_args]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = f"{res.stdout}\n{res.stderr}"
    if res.returncode != 0:
        return None
    val = parse_fastboot_getvar(combined, var)
    return val.strip() if val is not None and val.strip() else None


def fastboot_partition_exists(fastboot: str, serial: str, partition: str, current_slot: str) -> tuple[bool, str]:
    """Check whether `partition` exists on the pinned fastboot device (AOSP `require partition-exists`).

    Mirrors AOSP fastboot requirement checking: queries `has-slot:<partition>`,
    appends `_<current_slot>` when slotted, and checks `partition-type:<target>`
    (falling back to positive `partition-size:<target>` if `partition-type` is absent).
    """
    has_slot = query_fastboot_var_optional(fastboot, serial, f"has-slot:{partition}")
    target = f"{partition}_{current_slot}" if has_slot and has_slot.lower() == "yes" else partition

    ptype = query_fastboot_var_optional(fastboot, serial, f"partition-type:{target}")
    if ptype is not None and ptype.lower() not in ("none", "unknown"):
        return True, target

    raw_size = query_fastboot_var_optional(fastboot, serial, f"partition-size:{target}")
    if raw_size is not None:
        try:
            if parse_size_int(raw_size, f"partition-size:{target}") > 0:
                return True, target
        except SystemExit:
            pass

    return False, target


def verify_required_partitions(
    fastboot: str,
    serial: str,
    bundle: FirmwareBundle,
    current_slot: str,
) -> None:
    """Verify all `require partition-exists=...` entries from android-info.txt on the pinned device."""
    info = bundle.android_info
    if info is None:
        return
    for part in info.required_partitions:
        exists, target = fastboot_partition_exists(fastboot, serial, part, current_slot)
        if not exists:
            raise SystemExit(
                f"ERROR: firmware requires partition '{part}' (checked: {target}), "
                f"which was not reported by connected device '{serial}'; refusing to flash"
            )


def query_current_slot(fastboot: str, serial: str) -> str:
    raw_slot = query_fastboot_var(fastboot, serial, "current-slot")
    current_slot = raw_slot.lstrip("_").lower()
    if current_slot not in ALLOWED_SLOTS:
        raise SystemExit(
            f"ERROR: unexpected current-slot value {raw_slot!r} from device '{serial}' (expected 'a' or 'b')"
        )
    return current_slot


def parse_bootloader_version(version: str) -> tuple[str, tuple[int, ...], int] | None:
    """Parse Pixel fastboot version-bootloader strings like 'slider-17.0-15681480'."""
    m = BOOTLOADER_VERSION_RE.fullmatch(version.strip())
    if not m:
        return None
    family = m.group(1).lower()
    release_parts = tuple(int(part) for part in m.group(2).split("."))
    build_num = int(m.group(3))
    return family, release_parts, build_num


def check_bootloader_not_downgrade(
    live_version: str,
    expected_versions: tuple[str, ...],
    *,
    allow_downgrade: bool = False,
) -> None:
    """Refuse bootloader downgrades or unorderable versions before flashing (anti-rollback protection)."""
    live_clean = live_version.strip()
    if not expected_versions:
        raise SystemExit(
            "ERROR: firmware bundle has no verified expected version-bootloader; refusing to flash"
        )

    expected_lower = {v.strip().lower() for v in expected_versions if v.strip()}
    if live_clean and live_clean.lower() in expected_lower:
        return

    live_parsed = parse_bootloader_version(live_clean)
    expected_desc = ", ".join(expected_versions)
    if live_parsed is None:
        if allow_downgrade:
            print(
                f"WARN: live version-bootloader '{live_clean}' could not be ordered against [{expected_desc}]; "
                "proceeding because --allow-bootloader-downgrade was specified",
                file=sys.stderr,
            )
            return
        raise SystemExit(
            f"ERROR: cannot safely compare live version-bootloader '{live_clean}' against bundle [{expected_desc}] "
            "(unrecognized format); refusing to flash due to Tensor one-way anti-rollback risk "
            "(pass --allow-bootloader-downgrade only if you have verified anti-rollback compatibility)"
        )

    live_family, live_rel, live_build = live_parsed
    for exp in expected_versions:
        exp_parsed = parse_bootloader_version(exp)
        if exp_parsed is None:
            if allow_downgrade:
                print(
                    f"WARN: bundle version-bootloader '{exp}' could not be ordered against live '{live_clean}'; "
                    "proceeding because --allow-bootloader-downgrade was specified",
                    file=sys.stderr,
                )
                return
            raise SystemExit(
                f"ERROR: cannot safely compare bundle version-bootloader '{exp}' against live '{live_clean}' "
                "(unrecognized format); refusing to flash due to Tensor one-way anti-rollback risk "
                "(pass --allow-bootloader-downgrade only if you have verified anti-rollback compatibility)"
            )
        exp_family, exp_rel, exp_build = exp_parsed
        if exp_family != live_family:
            if allow_downgrade:
                print(
                    f"WARN: bundle version-bootloader family '{exp}' differs from live '{live_clean}'; "
                    "proceeding because --allow-bootloader-downgrade was specified",
                    file=sys.stderr,
                )
                return
            raise SystemExit(
                f"ERROR: bootloader family mismatch — live device runs '{live_clean}' but bundle contains '{exp}'; "
                "refusing to flash (pass --allow-bootloader-downgrade only if you have verified compatibility)"
            )
        max_len = max(len(live_rel), len(exp_rel))
        live_rel_pad = live_rel + (0,) * (max_len - len(live_rel))
        exp_rel_pad = exp_rel + (0,) * (max_len - len(exp_rel))
        if (exp_rel_pad, exp_build) < (live_rel_pad, live_build):
            if allow_downgrade:
                print(
                    f"WARN: flashing older bootloader '{exp}' over live '{live_clean}' because "
                    "--allow-bootloader-downgrade was specified",
                    file=sys.stderr,
                )
                return
            raise SystemExit(
                f"ERROR: refusing bootloader downgrade — connected device is already on '{live_clean}', "
                f"which is newer than bundle '{exp}'. Flashing an older bootloader below the Tensor anti-rollback "
                "level can permanently prevent the slot from booting "
                "(pass --allow-bootloader-downgrade only if you have confirmed anti-rollback safety)"
            )


def verify_connected_device(
    fastboot: str,
    serial: str,
    bundle: FirmwareBundle,
    expected_device: str | None = None,
    *,
    allow_bootloader_downgrade: bool = False,
) -> tuple[str, str]:
    """Verify product, slot-count=2, unlocked=yes, version-bootloader ordering, current-slot, and required partitions."""
    if not serial:
        raise SystemExit("ERROR: refusing to verify device without a pinned fastboot serial")

    product = query_fastboot_var(fastboot, serial, "product").strip().lower()
    assert_supported_firmware_device(product)
    normalized_device = expected_device.strip().lower() if expected_device else None
    if normalized_device and product != normalized_device:
        raise SystemExit(
            f"ERROR: product mismatch — connected device '{serial}' is '{product}', "
            f"but --device '{normalized_device}' was requested"
        )
    if not bundle.expected_products:
        raise SystemExit(
            "ERROR: firmware bundle has no verified target product; refusing to flash connected device"
        )
    if product not in bundle.expected_products:
        allowed = ", ".join(bundle.expected_products)
        raise SystemExit(
            f"ERROR: product mismatch — firmware targets [{allowed}], "
            f"but connected device '{serial}' reports product '{product}'"
        )

    slot_count = query_fastboot_var(fastboot, serial, "slot-count").strip()
    if slot_count != "2":
        raise SystemExit(
            f"ERROR: expected A/B device with slot-count=2 for safe dual-slot bootloader update, "
            f"but connected device '{serial}' reported slot-count={slot_count!r}"
        )

    unlocked = query_fastboot_var(fastboot, serial, "unlocked").strip().lower()
    if unlocked != "yes":
        raise SystemExit(
            f"ERROR: connected device '{serial}' reports unlocked={unlocked!r}; "
            "bootloader must be unlocked (unlocked=yes) before updating firmware"
        )

    live_bootloader = query_fastboot_var(fastboot, serial, "version-bootloader").strip()
    check_bootloader_not_downgrade(
        live_bootloader,
        bundle.expected_bootloader_versions,
        allow_downgrade=allow_bootloader_downgrade,
    )

    current_slot = query_current_slot(fastboot, serial)
    verify_required_partitions(fastboot, serial, bundle, current_slot)
    return product, current_slot


def verify_max_download_size(fastboot: str, serial: str, bundle: FirmwareBundle) -> int:
    """Verify live max-download-size matches manifest exactly (if present) and is >= largest split super chunk."""
    raw = query_fastboot_var(fastboot, serial, "max-download-size")
    live_bytes = parse_size_int(raw, "fastboot max-download-size")

    if bundle.manifest and bundle.manifest.max_download_size is not None:
        req = bundle.manifest.max_download_size
        req_raw = bundle.manifest.max_download_size_raw or hex(req)
        src = "/".join(bundle.manifest.sources)
        if live_bytes != req:
            raise SystemExit(
                f"ERROR: device '{serial}' max-download-size ({raw} = {live_bytes} bytes) does not match "
                f"expected {req_raw} ({req} bytes) from {src}; refusing to flash super"
            )

    if bundle.super_is_split and bundle.super_imgs:
        largest_chunk = max(bundle.super_imgs, key=lambda p: p.stat().st_size)
        largest_size = largest_chunk.stat().st_size
        if live_bytes < largest_size:
            raise SystemExit(
                f"ERROR: device '{serial}' max-download-size ({raw} = {live_bytes} bytes) is smaller than "
                f"largest super chunk '{largest_chunk.name}' ({largest_size} bytes); refusing to flash super"
            )

    return live_bytes


def _resolve_expected_slot(spec: str, initial_slot: str | None) -> str:
    if spec in ALLOWED_SLOTS:
        return spec
    if initial_slot not in ALLOWED_SLOTS:
        raise SystemExit(f"ERROR: cannot verify slot '{spec}' without initial_slot")
    if spec == "initial":
        return initial_slot
    if spec == "other":
        return other_slot(initial_slot)
    raise SystemExit(f"ERROR: unsupported verify_slot_after specifier {spec!r}")


def execute_plan(
    fastboot: str,
    serial: str | None,
    steps: list[FastbootStep],
    *,
    bundle: FirmwareBundle | None = None,
    initial_slot: str | None = None,
    reboot_timeout: float = DEFAULT_REBOOT_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    dry_run: bool = False,
) -> list[list[str]]:
    """Execute (or print under --dry-run) all validated fastboot commands and live checks."""
    if not dry_run and not serial:
        raise SystemExit("ERROR: refusing live fastboot execution without a pinned device serial")

    executed: list[list[str]] = []
    for step in steps:
        full_args = (["-s", serial] if serial else []) + list(step.args)
        assert_safe_fastboot_args(full_args)

        if step.verify_max_download_size_before:
            if dry_run:
                if bundle and bundle.manifest and bundle.manifest.max_download_size_raw:
                    print(
                        f"# [live check] verify getvar max-download-size == {bundle.manifest.max_download_size_raw} "
                        "and >= largest super chunk"
                    )
                else:
                    print("# [live check] verify getvar max-download-size >= largest super chunk")
            else:
                if not serial:
                    raise SystemExit("ERROR: refusing live fastboot execution without a pinned device serial")
                if bundle is None:
                    raise SystemExit("ERROR: cannot verify max-download-size without FirmwareBundle metadata")
                max_dl = verify_max_download_size(fastboot, serial, bundle)
                print(f"# Verified max-download-size={hex(max_dl)} ({max_dl} bytes) on '{serial}'")

        cmd = [fastboot, *full_args]
        print(f"# {step.description}")
        print("+", " ".join(cmd))
        executed.append(cmd)
        if dry_run:
            if step.wait_for_device_after:
                print("# [live check] wait for pinned serial to return in fastboot after reboot-bootloader")
            if step.verify_slot_after:
                print(f"# [live check] verify getvar current-slot == {step.verify_slot_after}")
            if step.verify_bootloader_version_after:
                if bundle is None or not bundle.expected_bootloader_versions:
                    raise SystemExit(
                        "ERROR: refusing to plan bootloader reboot without an expected version-bootloader to verify"
                    )
                print(
                    "# [live check] verify getvar version-bootloader in "
                    f"[{', '.join(bundle.expected_bootloader_versions)}]"
                )
            continue

        if not serial:
            raise SystemExit("ERROR: refusing live fastboot execution without a pinned device serial")
        res = subprocess.run(cmd, check=False)
        if res.returncode != 0:
            raise SystemExit(f"ERROR: fastboot command failed with exit code {res.returncode}: {' '.join(cmd)}")

        if step.wait_for_device_after:
            wait_for_fastboot_device(
                fastboot,
                serial,
                initial_wait=step.wait_after_seconds,
                timeout=reboot_timeout,
                poll_interval=poll_interval,
            )
        elif step.wait_after_seconds > 0:
            time.sleep(step.wait_after_seconds)

        if step.verify_slot_after:
            expected_slot = _resolve_expected_slot(step.verify_slot_after, initial_slot)
            actual_slot = query_current_slot(fastboot, serial)
            if actual_slot != expected_slot:
                raise SystemExit(
                    f"ERROR: slot verification failed after '{step.description}' — "
                    f"expected current-slot='{expected_slot}' on device '{serial}', "
                    f"but got '{actual_slot}'. Aborting before continuing."
                )

        if step.verify_bootloader_version_after:
            if bundle is None or not bundle.expected_bootloader_versions:
                raise SystemExit(
                    "ERROR: refusing to continue after bootloader reboot without an expected version-bootloader to verify"
                )
            actual_bl = query_fastboot_var(fastboot, serial, "version-bootloader").strip()
            expected_lower = {v.lower() for v in bundle.expected_bootloader_versions}
            if actual_bl.lower() not in expected_lower:
                expected_str = ", ".join(bundle.expected_bootloader_versions)
                raise SystemExit(
                    f"ERROR: bootloader version verification failed after '{step.description}' — "
                    f"expected version-bootloader [{expected_str}] on device '{serial}', "
                    f"but got '{actual_bl}'. Aborting before continuing."
                )

    return executed


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Safely update Pixel bootloader (both A/B slots), radio, and optional super "
            "(/vendor blobs) from a verified GrapheneOS / factory image directory without "
            "touching userdata, metadata, boot, init_boot, vendor_boot, vendor_kernel_boot, "
            "dtbo, or vbmeta."
        ),
        epilog=SLOT_SUCCESSFUL_NOTE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--firmware-dir",
        type=Path,
        required=True,
        help="Path to unpacked GrapheneOS or factory image directory",
    )
    parser.add_argument(
        "--device",
        "--product",
        dest="device",
        default=None,
        help=(
            "Expected Pixel device codename (e.g. raven, oriole, rango) to verify against bundle "
            "and fastboot (non-Pixel/mainline profiles such as pdx223 are rejected)"
        ),
    )
    parser.add_argument(
        "--expected-bootloader",
        default=None,
        help=(
            "Expected fastboot version-bootloader string to verify after pass 1 and pass 2 "
            "(required if not parseable from bootloader filename, android-info.txt, or flash-all.sh/script.txt; "
            "cross-checked against those sources if present)"
        ),
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Fastboot device serial (when omitted in live mode, requires exactly one device and pins its serial)",
    )
    parser.add_argument(
        "--slot",
        choices=["a", "b"],
        default=None,
        help="A/B slot to restore/set active after dual-slot update (defaults to preserving current slot)",
    )
    parser.add_argument(
        "--super-count",
        type=int,
        default=None,
        help=(
            "Expected count N of split super_1.img..super_N.img chunks "
            "(fallback when flash-all.sh and script.txt do not define a count; must match manifest if present)"
        ),
    )
    parser.add_argument(
        "--skip-super",
        action="store_true",
        help="Skip flashing super partition (update only bootloader on both slots and radio)",
    )
    parser.add_argument(
        "--only-bootloader-radio",
        action="store_true",
        help="Alias for --skip-super: update only bootloader (both slots) and radio",
    )
    parser.add_argument(
        "--reboot",
        action="store_true",
        help="Reboot device after completing firmware update",
    )
    parser.add_argument(
        "--reboot-wait",
        type=float,
        default=DEFAULT_REBOOT_WAIT_SECONDS,
        help=f"Initial seconds to wait after each reboot-bootloader before polling fastboot (default: {DEFAULT_REBOOT_WAIT_SECONDS:g})",
    )
    parser.add_argument(
        "--reboot-timeout",
        type=float,
        default=DEFAULT_REBOOT_TIMEOUT_SECONDS,
        help=(
            "Maximum seconds to poll for the pinned serial after reboot-bootloader "
            f"(default: {DEFAULT_REBOOT_TIMEOUT_SECONDS:g})"
        ),
    )
    parser.add_argument(
        "--allow-bootloader-downgrade",
        action="store_true",
        help=(
            "Override the anti-rollback bootloader version guard (DANGEROUS: flashing a bootloader "
            "older than the device's one-way Tensor anti-rollback level can prevent booting)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate all images and print fastboot commands without executing them",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.reboot_wait < 0:
        raise SystemExit(f"ERROR: --reboot-wait must be >= 0 (got {args.reboot_wait})")
    if args.reboot_timeout < 0:
        raise SystemExit(f"ERROR: --reboot-timeout must be >= 0 (got {args.reboot_timeout})")
    if args.super_count is not None and args.super_count < 1:
        raise SystemExit(f"ERROR: --super-count must be >= 1 (got {args.super_count})")

    # 0. Strict Pixel/GrapheneOS allowlist check on explicit --device before touching anything.
    if args.device is not None:
        assert_supported_firmware_device(args.device)

    skip_super = bool(args.skip_super or args.only_bootloader_radio)

    # 1. Validate ALL required images, product agreement, bootloader version & super count BEFORE calling fastboot.
    bundle = validate_firmware_dir(
        args.firmware_dir,
        expected_device=args.device,
        expected_bootloader=args.expected_bootloader,
        include_super=not skip_super,
        super_count=args.super_count,
    )

    # 2. Resolve fastboot binary (in --dry-run, fall back to "fastboot" if absent on host).
    fastboot = find_fastboot(allow_missing=args.dry_run)

    # 3. Pin serial, verify connected device, and determine active slot to preserve/restore.
    pinned_serial: str | None = args.serial.strip() if args.serial else None
    if args.serial is not None and (not pinned_serial or pinned_serial.startswith("-")):
        raise SystemExit(f"ERROR: invalid --serial value {args.serial!r}")

    initial_slot: str | None = None
    restore_slot = args.slot
    if not args.dry_run:
        pinned_serial = resolve_device_serial(fastboot, pinned_serial)
        product, initial_slot = verify_connected_device(
            fastboot,
            pinned_serial,
            bundle,
            args.device,
            allow_bootloader_downgrade=args.allow_bootloader_downgrade,
        )
        print(
            f"Verified connected fastboot device: serial={pinned_serial}, product={product}, "
            f"unlocked=yes, slot-count=2, current-slot={initial_slot}"
        )
        if restore_slot is None:
            restore_slot = initial_slot
    else:
        print(f"[dry-run] verified firmware target product(s): {', '.join(bundle.expected_products)}")
        if bundle.expected_bootloader_versions:
            print(
                f"[dry-run] expected bootloader version(s): {', '.join(bundle.expected_bootloader_versions)}"
            )
        if bundle.android_info and bundle.android_info.required_partitions:
            req_desc = ", ".join(bundle.android_info.required_partitions)
            print(f"[dry-run] live mode will verify required partition(s): {req_desc}")
        if bundle.super_imgs:
            if bundle.super_is_split:
                largest = max(p.stat().st_size for p in bundle.super_imgs)
                dl_info = (
                    f"; manifest max-download-size {bundle.manifest.max_download_size_raw}"
                    if bundle.manifest and bundle.manifest.max_download_size_raw
                    else ""
                )
                print(
                    f"[dry-run] verified split super: {len(bundle.super_imgs)} chunk(s) "
                    f"(largest {largest} bytes{dl_info})"
                )
            else:
                print(f"[dry-run] verified monolithic super image: {bundle.super_imgs[0].name}")
        if pinned_serial is None:
            print(
                "[dry-run] no --serial specified; live mode will query 'fastboot devices', "
                "require exactly 1 device, and pin -s <serial> across all reboots"
            )
        if restore_slot is None:
            print("[dry-run] no --slot specified; live mode will query and restore the device's current-slot")

    # 4. Build and validate complete fastboot plan (strict partition/operation allowlist).
    steps = build_firmware_plan(
        bundle,
        restore_slot=restore_slot,
        reboot=args.reboot,
        reboot_wait=args.reboot_wait,
    )

    # 5. Execute plan (or print under --dry-run).
    execute_plan(
        fastboot,
        pinned_serial,
        steps,
        bundle=bundle,
        initial_slot=initial_slot,
        reboot_timeout=args.reboot_timeout,
        dry_run=args.dry_run,
    )
    if args.dry_run and restore_slot is None:
        print("# [live step] restore active A/B slot to pre-update current-slot (--set-active=<initial_slot>)")

    print(
        "\nFirmware update plan complete (userdata, metadata, boot, init_boot, vendor_boot, "
        "vendor_kernel_boot, dtbo, and vbmeta were NOT touched)."
    )
    print(SLOT_SUCCESSFUL_NOTE)
    if bundle.expected_bootloader_versions:
        bl_label = ", ".join(bundle.expected_bootloader_versions)
        print(
            f"Note: if bootloader '{bl_label}' is newer than BOOTCTRL_ALLOW_BOOTLOADERS "
            "in /etc/headless-phone/bootctrl.conf, verify the system boots cleanly before allowlisting it."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
