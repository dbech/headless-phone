#!/usr/bin/env python3
"""Phase 0 hardware triage, non-destructive capture, and profile draft kit for headless-phone.

Auto-discovers adb and fastboot (PATH or Android SDK), inspects any connected
device(s), parses stock Android boot images (Header v0-v4, init_boot,
vendor_boot, vendor_kernel_boot, dtbo, including Google/GrapheneOS factory zips),
and optionally saves full read-only snapshots + a draft `device.env.draft`
under `build/triage/<id>/` without modifying the device.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = str(Path(__file__).resolve().parent)
_OVERLAY_LIB_DIR = str(_REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "lib")
for _p in (_TOOLS_DIR, _OVERLAY_LIB_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from headless_bootimg import (  # noqa: E402
    AVB_FOOTER_MAGIC,
    AVB_FOOTER_SIZE,
    AVB_MAGIC,
    BOOT_MAGIC,
    BOOT_V3_PAGESIZE,
    DTBO_MAGIC,
    VENDOR_BOOT_MAGIC,
    VENDOR_RAMDISK_BOARD_ID_WORDS,
    VENDOR_RAMDISK_NAME_SIZE,
    VENDOR_RAMDISK_TYPES,
    _index_fdt_blob,
    _is_valid_fdt_blob,
    _split_fdt_blobs,
    _validate_fdt_blob_bytes,
    _verify_overlay_merges_into_base,
    detect_compression,
    parse_boot_image_bytes,
    parse_boot_image_stream,
    verify_dtb_and_overlays,
)
from verify_device_profiles import parse_env_file  # noqa: E402

GENERIC_HARDWARE_HINTS = frozenset({"android", "pixel", "qcom", "mtk", "exynos"})
QCOM_PARTITIONS = ("xbl", "abl", "aop")
QCOM_SOC_PREFIXES = ("sm", "sdm", "qcm", "sc", "qcs", "msm", "qcom")
QCOM_SOC_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])((?:SM|SDM|QCM|SC|QCS)[0-9]{4}|SDM[0-9]{3})(?:[^A-Za-z0-9]|$)",
    re.IGNORECASE,
)
QCOM_VARIANT_RE = re.compile(r"(?:^|[^A-Za-z0-9])(?:SM|SDM|QCM|QCS)_", re.IGNORECASE)

BOOT_IMAGE_FILENAMES = (
    "boot.img",
    "init_boot.img",
    "vendor_boot.img",
    "vendor_kernel_boot.img",
    "dtbo.img",
    "vbmeta.img",
)

TWO_PART_FASTBOOT_RE = re.compile(
    r"^(partition-size|partition-type|has-slot|slot-successful|slot-unbootable|"
    r"slot-retry-count|is-logical|logical-block-size|erase-block-size):([^:]+):(.*)$",
    re.IGNORECASE,
)

# Read-only ADB shell probes for --capture-profile (all tolerate SELinux EACCES gracefully).
ADB_CAPTURE_PROBES: tuple[tuple[str, str], ...] = (
    ("proc-cmdline.txt", "cat /proc/cmdline"),
    ("proc-bootconfig.txt", "cat /proc/bootconfig"),
    ("proc-version.txt", "cat /proc/version 2>&1 || true"),
    ("proc-modules.txt", "cat /proc/modules 2>&1 || lsmod 2>&1 || true"),
    ("proc-asound-cards.txt", "cat /proc/asound/cards 2>&1 || true"),
    (
        "block-devices.txt",
        "ls -la /dev/block/by-name /dev/block/bootdevice/by-name 2>&1 || true; "
        "echo '--- sys/class/block ---'; "
        "for u in /sys/class/block/*/uevent; do "
        "  [ -r \"$u\" ] || continue; "
        "  printf '=== %s ===\\n' \"$u\"; cat \"$u\" 2>/dev/null || true; "
        "done",
    ),
    (
        "sysfs-classes.txt",
        "for cls in udc typec power_supply drm video4linux net bluetooth; do "
        "  printf '=== /sys/class/%s ===\\n' \"$cls\"; "
        "  ls -la \"/sys/class/$cls\" 2>&1 || true; "
        "done; "
        "echo '=== power_supply knobs ==='; "
        "for p in /sys/class/power_supply/* /sys/devices/platform/google,charger; do "
        "  [ -d \"$p\" ] || continue; "
        "  printf '--- %s ---\\n' \"$p\"; "
        "  ls \"$p\" 2>/dev/null | grep -E 'charge|current|voltage|suspend|status|capacity|type' || true; "
        "done; "
        "echo '=== video4linux names ==='; "
        "for v in /sys/class/video4linux/video*/name; do "
        "  [ -r \"$v\" ] || continue; "
        "  printf '%s: %s\\n' \"$v\" \"$(cat \"$v\" 2>/dev/null || true)\"; "
        "done",
    ),
    (
        "vendor-modules.txt",
        "for d in /vendor/lib/modules /vendor_dlkm/lib/modules /system/lib/modules /system_dlkm/lib/modules; do "
        "  printf '=== %s ===\\n' \"$d\"; "
        "  ls -la \"$d\" 2>&1 || true; "
        "  for f in \"$d\"/modules.load*; do "
        "    [ -r \"$f\" ] || continue; "
        "    printf '--- %s ---\\n' \"$f\"; cat \"$f\" 2>/dev/null || true; "
        "  done; "
        "done",
    ),
)


def find_platform_tool(name: str) -> str | None:
    exe = f"{name}.exe" if platform.system() == "Windows" else name
    hit = shutil.which(exe) or shutil.which(name)
    if hit:
        return hit

    candidates: list[Path] = []
    if platform.system() == "Windows":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / exe)
        candidates.append(Path("C:/platform-tools") / exe)
    else:
        home = Path.home()
        candidates.extend(
            [
                home / "Android" / "Sdk" / "platform-tools" / exe,
                Path("/usr/lib/android-sdk/platform-tools") / exe,
            ]
        )

    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def run(cmd: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _inspect_zip_archive(
    zf: zipfile.ZipFile,
    out: dict[str, Any],
    hints: set[str],
    archive_hint: str = "",
) -> bool:
    """Inspect boot images in zf. Returns True if this archive contributed any selected image."""
    contributed = False
    names = zf.namelist()
    for member in names:
        base = Path(member).name
        if base in BOOT_IMAGE_FILENAMES and base not in out:
            contributed = True
            try:
                with zf.open(member) as src_fp, tempfile.TemporaryFile() as spool:
                    shutil.copyfileobj(src_fp, spool, length=1024 * 1024)
                    spool.seek(0)
                    out[base] = parse_boot_image_stream(spool, name=base)
            except (ValueError, struct.error, OSError, zipfile.BadZipFile) as exc:
                out[base] = {"format": "unknown", "error": str(exc)}

    if contributed and archive_hint:
        hints.add(archive_hint)

    # Spool nested Google/GrapheneOS image-<device>-*.zip to a temp file on disk (never RAM!).
    # Record the nested archive's codename hint ONLY when it actually contributes selected image(s).
    for member in names:
        base = Path(member).name
        if base.startswith("image-") and base.endswith(".zip"):
            m_img = re.match(r"^image-([a-z0-9_]+)-.+\.zip$", base, re.IGNORECASE)
            nested_hint = m_img.group(1).lower() if m_img else ""
            try:
                with zf.open(member) as src_fp, tempfile.TemporaryFile() as nested_spool:
                    shutil.copyfileobj(src_fp, nested_spool, length=1024 * 1024)
                    nested_spool.seek(0)
                    with zipfile.ZipFile(nested_spool) as nested_zf:
                        if _inspect_zip_archive(nested_zf, out, hints, archive_hint=nested_hint):
                            contributed = True
            except (zipfile.BadZipFile, OSError) as exc:
                out[base] = {"format": "unknown", "error": f"nested zip error: {exc}"}
    return contributed


def extract_image_product_hints(images: dict[str, Any], source_path: Path | None = None) -> set[str]:
    """Extract normalized product/codename hints from parsed boot images and archive/dir names."""
    hints: set[str] = set()
    meta = images.get("_meta")
    if isinstance(meta, dict):
        for h in meta.get("product_hints") or []:
            if isinstance(h, str) and h.strip():
                hints.add(h.strip().lower())

    if source_path is not None:
        stem = source_path.name.lower()
        for pat in (
            r"^image-([a-z0-9_]+)-",
            r"^([a-z0-9_]+)-(?:install|factory|ota)-",
            r"^([a-z0-9_]+)-(?:boot|init_boot|vendor_boot|vendor_kernel_boot|dtbo)\.img$",
            r"^phase\d+-([a-z0-9_]+)$",
        ):
            m = re.match(pat, stem)
            if m:
                hints.add(m.group(1))

    for key, info in images.items():
        if key.startswith("_") or not isinstance(info, dict):
            continue
        pname = str(info.get("product_name") or "").strip().lower()
        if pname and re.fullmatch(r"[a-z0-9_-]{2,32}", pname):
            hints.add(pname)
        for text_key in ("cmdline", "bootconfig"):
            txt = str(info.get(text_key) or "")
            for m in re.finditer(r'androidboot\.hardware\s*=\s*"?([a-zA-Z0-9_-]+)"?', txt):
                hw = m.group(1).lower()
                if hw not in GENERIC_HARDWARE_HINTS:
                    hints.add(hw)
    return hints


def inspect_image_source(path: Path) -> dict[str, Any]:
    """Inspect a boot image file, a directory of boot images, or a factory zip (spooled on disk)."""
    images: dict[str, Any] = {}
    hints: set[str] = set()
    if path.is_dir():
        for fname in BOOT_IMAGE_FILENAMES:
            cand = path / fname
            if cand.is_file():
                with cand.open("rb") as fp:
                    try:
                        images[fname] = parse_boot_image_stream(fp, name=fname)
                    except (ValueError, struct.error, OSError) as exc:
                        images[fname] = {"format": "unknown", "error": str(exc), "file_size": cand.stat().st_size}
    elif path.is_file() and path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            _inspect_zip_archive(zf, images, hints)
    elif path.is_file():
        with path.open("rb") as fp:
            try:
                images[path.name] = parse_boot_image_stream(fp, name=path.name)
            except (ValueError, struct.error, OSError) as exc:
                images[path.name] = {"format": "unknown", "error": str(exc), "file_size": path.stat().st_size}
    else:
        raise FileNotFoundError(f"Image source not found: {path}")

    all_hints = sorted(hints | extract_image_product_hints(images, source_path=path))
    if all_hints:
        images["_meta"] = {"source": str(path), "product_hints": all_hints}
    return images


def _list_tool_devices(tool: str, *, skip_header: bool, fastboot_only: bool = False) -> list[tuple[str, str]]:
    res = run([tool, "devices", "-l"])
    lines = res.stdout.splitlines()[1:] if skip_header else res.stdout.splitlines()
    devices: list[tuple[str, str]] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if fastboot_only:
            if "no permissions" in line.lower() or line.startswith("????????????"):
                continue
            tokens = line.split()
            if len(tokens) < 2 or tokens[1].lower() != "fastboot":
                continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            devices.append((parts[0], parts[1]))
    return devices


def list_adb_devices(adb: str) -> list[tuple[str, str]]:
    return _list_tool_devices(adb, skip_header=True)


def list_fastboot_devices(fastboot: str) -> list[tuple[str, str]]:
    return _list_tool_devices(fastboot, skip_header=False, fastboot_only=True)


def parse_fastboot_getvar(output: str) -> dict[str, str]:
    """Parse `fastboot getvar all` lines while preserving colons inside values."""
    parsed: dict[str, str] = {}
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("(bootloader)"):
            line = line[len("(bootloader)") :].strip()
        if not line or line.startswith("all:") or line.startswith("Finished"):
            continue
        m = TWO_PART_FASTBOOT_RE.match(line)
        if m:
            key = f"{m.group(1).lower()}:{m.group(2).strip()}"
            parsed[key] = m.group(3).strip()
        elif ":" in line:
            key, val = line.split(":", 1)
            parsed[key.strip()] = val.strip()
    return parsed


def _parse_int_size(raw: str | None) -> int | None:
    if not raw:
        return None
    text = raw.strip()
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text, 10)
    except ValueError:
        if re.fullmatch(r"[0-9a-fA-F]+", text):
            return int(text, 16)
        return None


def _detect_qcom_from_fastboot_fields(
    bootloader: str,
    variant: str,
    part_present_fn: Callable[[str], bool],
) -> tuple[str, bool]:
    """Detect Qualcomm SoC token and Qualcomm platform presence from fastboot fields."""
    detected_soc = ""
    for text in (bootloader, variant):
        m_soc = QCOM_SOC_RE.search(text)
        if m_soc:
            detected_soc = m_soc.group(1).lower()
            break
    has_qcom_parts = any(part_present_fn(p) for p in QCOM_PARTITIONS)
    is_qcom = bool(has_qcom_parts or detected_soc or QCOM_VARIANT_RE.search(variant))
    return detected_soc, is_qcom


def classify_fastboot_layout(kv: dict[str, str]) -> dict[str, Any]:
    """Infer boot partition layout, sizes, A/B slot scheme, and bootctrl hint from fastboot getvar all."""
    part_sizes: dict[str, int] = {}
    part_types: dict[str, str] = {}
    has_slot_map: dict[str, bool] = {}
    for k, v in kv.items():
        if k.startswith("partition-size:"):
            pname = k.split(":", 1)[1].strip()
            sz = _parse_int_size(v)
            if sz is not None:
                part_sizes[pname] = sz
        elif k.startswith("partition-type:"):
            pname = k.split(":", 1)[1].strip()
            vclean = v.strip()
            if vclean:
                part_types[pname] = vclean
        elif k.startswith("has-slot:"):
            pname = k.split(":", 1)[1].strip()
            vlow = v.strip().lower()
            if vlow in ("yes", "true", "1"):
                has_slot_map[pname] = True
            elif vlow in ("no", "false", "0"):
                has_slot_map[pname] = False

    def part_size(*candidates: str) -> int | None:
        for cand in candidates:
            sz = part_sizes.get(cand)
            if sz is not None and sz > 0:
                return sz
        return None

    def part_present(base: str) -> bool:
        candidates = (f"{base}_a", f"{base}_b", base)
        return (
            any(part_sizes.get(c, 0) > 0 for c in candidates)
            or any(c in part_types for c in candidates)
            or has_slot_map.get(base) is True
        )

    current_slot_norm = str(kv.get("current-slot") or "").strip().lstrip("_").lower()
    has_valid_current_slot = current_slot_norm in ("a", "b")
    slot_count_raw = _parse_int_size(kv.get("slot-count"))
    has_ab = bool(
        (slot_count_raw is not None and slot_count_raw >= 2)
        or has_valid_current_slot
        or any(has_slot_map.values())
        or any(p.endswith(("_a", "_b")) and sz > 0 for p, sz in part_sizes.items())
        or any(p.endswith(("_a", "_b")) for p in part_types)
    )

    boot_sz = part_size("boot_a", "boot_b", "boot")
    init_boot_sz = part_size("init_boot_a", "init_boot_b", "init_boot")
    vendor_boot_sz = part_size("vendor_boot_a", "vendor_boot_b", "vendor_boot")
    vendor_kboot_sz = part_size("vendor_kernel_boot_a", "vendor_kernel_boot_b", "vendor_kernel_boot")
    dtbo_sz = part_size("dtbo_a", "dtbo_b", "dtbo")

    has_part_table = bool(part_sizes) or bool(part_types) or bool(has_slot_map)
    boot_present = part_present("boot")
    init_boot_present = part_present("init_boot")
    vendor_boot_present = part_present("vendor_boot")
    vendor_kboot_present = part_present("vendor_kernel_boot")
    dtbo_present = part_present("dtbo")
    has_super = part_present("super")
    has_devinfo = part_present("devinfo")
    has_misc = part_present("misc")

    bl_str = kv.get("version-bootloader", "")
    variant_str = kv.get("variant", "")
    detected_soc, is_qcom = _detect_qcom_from_fastboot_fields(bl_str, variant_str, part_present)

    if vendor_kboot_present and init_boot_present:
        layout = "header-v4-5part"
        inferred_hdr = 4
    elif vendor_kboot_present:
        layout = "header-v4-vendor-kernel-boot"
        inferred_hdr = 4
    elif init_boot_present and vendor_boot_present:
        layout = "header-v4-init-boot"
        inferred_hdr = 4
    elif vendor_boot_present:
        layout = "header-v4-classic"
        inferred_hdr = 4
    elif boot_present:
        layout = "header-v2-legacy"
        inferred_hdr = 2
    else:
        layout = "unknown"
        inferred_hdr = 4

    if not has_ab:
        bootctrl_hint = "none"
    elif is_qcom:
        bootctrl_hint = "gpt-ab (verify on hardware; keep none initially)"
    elif has_devinfo:
        bootctrl_hint = "devinfo (or verify gpt-ab/bcb)"
    elif has_misc:
        bootctrl_hint = "gpt-ab or bcb"
    else:
        bootctrl_hint = "gpt-ab"

    return {
        "product": kv.get("product", ""),
        "variant": variant_str,
        "hw_revision": kv.get("hw-revision", ""),
        "bootloader": bl_str,
        "baseband": kv.get("version-baseband", ""),
        "unlocked": kv.get("unlocked", ""),
        "secure": kv.get("secure", ""),
        "current_slot": kv.get("current-slot", ""),
        "slot_count": slot_count_raw or (2 if has_ab else 0),
        "has_ab": has_ab,
        "has_super": has_super,
        "has_devinfo": has_devinfo,
        "has_misc": has_misc,
        "is_qcom": is_qcom,
        "detected_soc": detected_soc,
        "has_init_boot": init_boot_present if has_part_table else None,
        "has_vendor_boot": vendor_boot_present if has_part_table else None,
        "has_vendor_kernel_boot": vendor_kboot_present if has_part_table else None,
        "has_dtbo": dtbo_present if has_part_table else None,
        "layout": layout,
        "inferred_header_version": inferred_hdr,
        "bootctrl_hint": bootctrl_hint,
        "partition_sizes": {
            "boot": boot_sz,
            "init_boot": init_boot_sz,
            "vendor_boot": vendor_boot_sz,
            "vendor_kernel_boot": vendor_kboot_sz,
            "dtbo": dtbo_sz,
            "super": part_size("super"),
            "userdata": part_size("userdata"),
        },
        "all_partition_sizes": part_sizes,
        "all_partition_types": part_types,
        "has_slot": has_slot_map,
    }


def _extract_boot_device(cmdline: str, bootconfig: str, props: dict[str, str]) -> str:
    if props.get("ro.boot.boot_devices"):
        return props["ro.boot.boot_devices"].split(",")[0].strip()
    for text in (bootconfig, cmdline):
        m = re.search(r'androidboot\.boot_devices\s*=\s*"?([^\s"]+)"?', text)
        if m:
            return m.group(1).split(",")[0].strip()
    return ""


def _split_base_offset(addr: int | None, base: int) -> str:
    if addr is None:
        return "0x00000000"
    if addr >= base:
        return f"0x{addr - base:08x}"
    return f"0x{addr:08x}"


DEVICES_DIR = Path(__file__).resolve().parent.parent / "devices"


def _shell_quote_double(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def _load_known_device_aliases() -> dict[str, tuple[str, list[str]]]:
    """Scan devices/*/device.env to map lowercase device/SKU aliases to (canonical_codename, known_aliases)."""
    aliases: dict[str, tuple[str, list[str]]] = {}
    if not DEVICES_DIR.is_dir():
        return aliases
    for env_path in sorted(DEVICES_DIR.glob("*/device.env")):
        try:
            text = env_path.read_text(encoding="utf-8", errors="replace")
            fields = parse_env_file(text, source_label=str(env_path), strict=False)
        except (OSError, ValueError):
            continue
        codename = (fields.get("DEVICE_CODENAME") or env_path.parent.name).strip().lower()
        if not codename:
            continue
        raw_products = [
            tok.strip()
            for tok in re.split(r"[\s,]+", fields.get("FASTBOOT_PRODUCTS", ""))
            if tok.strip()
        ]
        known_aliases = list(dict.fromkeys([codename, *raw_products]))
        for alias in known_aliases:
            aliases[alias.lower()] = (codename, known_aliases)
    return aliases


def _canonicalize_device_codename(
    name: str,
    aliases: dict[str, tuple[str, list[str]]] | None = None,
) -> str:
    norm = name.strip().lower()
    if not norm:
        return ""
    alias_map = _load_known_device_aliases() if aliases is None else aliases
    hit = alias_map.get(norm)
    return hit[0] if hit is not None else norm


def _infer_device_codename(adb_info: dict[str, Any] | None, fastboot_info: dict[str, Any] | None) -> str:
    aliases = _load_known_device_aliases()
    fb_prod = (fastboot_info or {}).get("product") or ""
    if fb_prod:
        return _canonicalize_device_codename(str(fb_prod), aliases)
    props = (adb_info or {}).get("props") or {}
    for key in ("ro.product.device", "ro.build.product"):
        if props.get(key):
            return _canonicalize_device_codename(str(props[key]), aliases)
    return ""


def generate_device_env_draft(
    *,
    adb_info: dict[str, Any] | None = None,
    fastboot_info: dict[str, Any] | None = None,
    image_info: dict[str, Any] | None = None,
) -> str:
    """Synthesize a safe, bash-sourceable draft device.env from triage/image evidence."""
    props = (adb_info or {}).get("props") or {}
    fb = fastboot_info or {}
    imgs = image_info or {}
    aliases = _load_known_device_aliases()

    codename = _infer_device_codename(adb_info, fastboot_info)
    if not codename and imgs:
        img_hints = {_canonicalize_device_codename(h, aliases) for h in extract_image_product_hints(imgs)}
        img_hints.discard("")
        if len(img_hints) == 1:
            codename = next(iter(img_hints))
    codename = codename or "unknown"
    model = (props.get("ro.product.model") or f"Unknown ({codename})").strip()

    fb_soc = str(fb.get("detected_soc") or "").strip().lower()
    if "is_qcom" in fb and (fb_soc or not (fb.get("bootloader") or fb.get("variant"))):
        is_qcom_from_fb = bool(fb.get("is_qcom"))
    else:
        fb_part_sizes = fb.get("all_partition_sizes") or {}
        fb_part_types = fb.get("all_partition_types") or {}
        det_soc, det_qcom = _detect_qcom_from_fastboot_fields(
            str(fb.get("bootloader") or ""),
            str(fb.get("variant") or ""),
            lambda p: any(f"{p}{sfx}" in fb_part_sizes or f"{p}{sfx}" in fb_part_types for sfx in ("_a", "_b", "")),
        )
        if not fb_soc:
            fb_soc = det_soc
        is_qcom_from_fb = bool(fb.get("is_qcom") or det_qcom)

    def _has_qcom_hw_token(text: str) -> bool:
        return bool(re.search(r'androidboot\.hardware\s*=\s*"?qcom"?\b', text, re.IGNORECASE))

    is_qcom_from_imgs = any(
        isinstance(info, dict)
        and (
            _has_qcom_hw_token(str(info.get("cmdline") or ""))
            or _has_qcom_hw_token(str(info.get("bootconfig") or ""))
        )
        for k, info in imgs.items()
        if not k.startswith("_")
    )
    is_qcom_from_adb = _has_qcom_hw_token(str((adb_info or {}).get("cmdline") or "")) or _has_qcom_hw_token(
        str((adb_info or {}).get("bootconfig") or "")
    )
    is_qcom_hint = bool(is_qcom_from_fb or is_qcom_from_imgs or is_qcom_from_adb)

    soc = (
        props.get("ro.soc.model")
        or props.get("ro.board.platform")
        or props.get("ro.hardware")
        or fb_soc
        or ("qcom" if is_qcom_hint else "")
        or "unknown"
    ).strip().lower()
    is_qcom_soc = bool(is_qcom_hint or soc.startswith(QCOM_SOC_PREFIXES))

    boot_img: dict[str, Any] = imgs.get("boot.img") or {}
    init_boot_img: dict[str, Any] = imgs.get("init_boot.img") or {}
    vendor_boot_img: dict[str, Any] = imgs.get("vendor_boot.img") or {}
    vendor_kboot_img: dict[str, Any] = imgs.get("vendor_kernel_boot.img") or {}
    has_dtbo_img = isinstance(imgs.get("dtbo.img"), dict) and imgs["dtbo.img"].get("format") == "dtbo"

    # Support renamed standalone images (e.g. flame-boot.img) by falling back to parsed image role.
    for fname, info in imgs.items():
        if fname.startswith("_") or not isinstance(info, dict):
            continue
        fmt = info.get("format")
        if fmt == "boot":
            if info.get("kernel_size", 0) > 0 and not boot_img:
                boot_img = info
            elif (
                info.get("header_version") == 4
                and info.get("kernel_size", 0) == 0
                and info.get("ramdisk_size", 0) > 0
                and not init_boot_img
            ):
                init_boot_img = info
        elif fmt == "vendor_boot":
            if "vendor_kernel_boot" in fname.lower():
                if not vendor_kboot_img:
                    vendor_kboot_img = info
            elif not vendor_boot_img:
                vendor_boot_img = info
        elif fmt == "dtbo":
            has_dtbo_img = True

    valid_boot = boot_img if (boot_img.get("format") == "boot" and boot_img.get("kernel_size", 0) > 0) else {}
    valid_init_boot = (
        init_boot_img
        if (
            init_boot_img.get("format") == "boot"
            and init_boot_img.get("header_version") == 4
            and init_boot_img.get("kernel_size", 0) == 0
            and init_boot_img.get("ramdisk_size", 0) > 0
        )
        else {}
    )
    draft_warnings: list[str] = []
    if init_boot_img and not valid_init_boot:
        err_detail = init_boot_img.get("error") or (
            f"header_version={init_boot_img.get('header_version')}, "
            f"kernel_size={init_boot_img.get('kernel_size')}, "
            f"ramdisk_size={init_boot_img.get('ramdisk_size')}"
        )
        draft_warnings.append(
            f"ignored invalid init_boot.img ({err_detail}; requires ANDROID! v4 with kernel_size=0 and ramdisk_size>0)"
        )

    valid_vkboot = vendor_kboot_img if vendor_kboot_img.get("format") == "vendor_boot" else {}
    valid_vboot = vendor_boot_img if vendor_boot_img.get("format") == "vendor_boot" else {}
    if valid_vkboot and (
        not valid_vboot
        or valid_vkboot.get("dtb_size")
        or valid_vkboot.get("cmdline")
        or valid_vkboot.get("bootconfig")
    ):
        primary_vboot = valid_vkboot
    else:
        primary_vboot = valid_vboot

    header_ver = (
        valid_boot.get("header_version")
        if isinstance(valid_boot.get("header_version"), int)
        else fb.get("inferred_header_version", 4)
    )
    is_tensor_g5 = soc in ("lga", "laguna", "g5", "tensor g5", "google tensor g5") or codename in (
        "frankel",
        "blazer",
        "mustang",
        "rango",
    )
    if is_tensor_g5 and soc in ("unknown", "laguna", "g5", "tensor g5", "google tensor g5", codename):
        soc = "lga"

    boot_has_ramdisk = bool(valid_boot and valid_boot.get("ramdisk_size", 0) > 0)
    if boot_has_ramdisk and (bool(valid_init_boot) or fb.get("has_init_boot") is True):
        draft_warnings.append(
            f"conflict: boot.img carries a ramdisk (ramdisk_size={valid_boot['ramdisk_size']}) alongside init_boot; "
            'keeping HAS_INIT_BOOT="0" — verify partition layout before building'
        )
        has_init_boot = 0
    else:
        has_init_boot = (
            1
            if (
                header_ver >= 4
                and (
                    fb.get("has_init_boot") is True
                    or bool(valid_init_boot)
                    or (
                        is_tensor_g5
                        and fb.get("has_init_boot") is None
                        and not boot_has_ramdisk
                        and not init_boot_img
                    )
                )
            )
            else 0
        )
    has_vendor_kboot = (
        1
        if (
            header_ver >= 3
            and (
                fb.get("has_vendor_kernel_boot")
                or bool(valid_vkboot)
                or (is_tensor_g5 and header_ver >= 4 and fb.get("has_vendor_kernel_boot") is None)
            )
        )
        else 0
    )
    has_vendor_boot = (
        1
        if (
            header_ver >= 3
            and (
                fb.get("has_vendor_boot")
                or bool(valid_vboot)
                or (is_tensor_g5 and header_ver >= 4 and fb.get("has_vendor_boot") is None)
                or (not has_vendor_kboot and fb.get("has_vendor_boot") is None)
            )
        )
        else 0
    )

    if soc == "gs101":
        kernel_backend = "grapheneos-6.1"
    elif is_tensor_g5:
        kernel_backend = "grapheneos-6.18"
    elif header_ver <= 2 or is_qcom_soc:
        kernel_backend = "mainline"
    else:
        kernel_backend = "grapheneos-6.1"

    # Preserve DTBO when fastboot or dtbo.img proves a DTBO partition/image exists (e.g. Qualcomm
    # ABL Header v4 devices such as Sony Xperia 1 IV / SM8450 that require DTBO matching on mainline).
    # Keep explicit fastboot absence (`has_dtbo=False`) distinct from missing evidence (`None`).
    if has_dtbo_img or fb.get("has_dtbo") is True:
        has_dtbo = 1
    elif fb.get("has_dtbo") is False:
        has_dtbo = 0
    elif kernel_backend == "mainline":
        has_dtbo = 0
    else:
        has_dtbo = 1 if header_ver >= 4 else 0

    if codename in ("frankel", "blazer", "mustang"):
        kleaf_target = "muzel"
    elif codename in ("raven", "oriole"):
        kleaf_target = "raviole"
    else:
        kleaf_target = codename
    kleaf_build_script = (
        f"build_{kleaf_target}.sh"
        if kernel_backend.startswith("grapheneos-") and kleaf_target and kleaf_target != "unknown"
        else ""
    )

    rd_comp_candidates = (
        primary_vboot.get("ramdisk_compression"),
        valid_vboot.get("ramdisk_compression"),
        valid_vkboot.get("ramdisk_compression"),
        valid_init_boot.get("ramdisk_compression") if has_init_boot else "",
        valid_boot.get("ramdisk_compression"),
    )
    rd_comp = next((c for c in rd_comp_candidates if c in ("lz4", "gzip")), "gzip" if header_ver <= 2 else "lz4")

    k_comp = valid_boot.get("kernel_compression", "")
    if k_comp == "uncompressed":
        kernel_image = "Image"
    elif k_comp == "gzip":
        kernel_image = "Image.gz"
    elif k_comp == "lz4":
        kernel_image = "Image.lz4"
    elif is_qcom_soc and header_ver >= 3:
        kernel_image = "Image"
    elif kernel_backend == "mainline":
        kernel_image = "Image.gz"
    else:
        kernel_image = "Image.lz4"

    part_sizes = fb.get("partition_sizes") or {}
    boot_part_sz = part_sizes.get("boot") or 67108864
    init_boot_part_sz = part_sizes.get("init_boot") or 8388608
    vboot_part_sz = part_sizes.get("vendor_boot") or 67108864
    vkboot_part_sz = part_sizes.get("vendor_kernel_boot") or 67108864
    dtbo_part_sz = part_sizes.get("dtbo") or 16777216

    addr_src = primary_vboot if primary_vboot else boot_img
    boot_page_size = boot_img.get("page_size") or 4096
    vendor_page_size = (
        valid_vkboot.get("page_size")
        or valid_vboot.get("page_size")
        or (4096 if is_qcom_soc else (2048 if header_ver >= 3 else boot_page_size))
    )
    k_addr = addr_src.get("kernel_addr")
    r_addr = addr_src.get("ramdisk_addr")
    t_addr = addr_src.get("tags_addr")
    d_addr = addr_src.get("dtb_addr")
    base_val = 0x00000000 if (k_addr is not None or is_qcom_soc) else 0x10000000
    k_off = _split_base_offset(k_addr, base_val) if k_addr is not None else "0x00008000"
    r_off = _split_base_offset(r_addr, base_val) if r_addr is not None else "0x01000000"
    t_off = _split_base_offset(t_addr, base_val) if t_addr is not None else "0x00000100"
    d_off = _split_base_offset(d_addr, base_val) if d_addr is not None else "0x01f00000"

    stock_cmdline = (
        primary_vboot.get("cmdline")
        or valid_vboot.get("cmdline")
        or valid_vkboot.get("cmdline")
        or boot_img.get("cmdline")
        or (adb_info or {}).get("cmdline", "")
    ).strip()
    if stock_cmdline:
        cleaned = " ".join(tok for tok in stock_cmdline.split() if tok != "cgroup.memory=nokmem")
        for extra in ("systemd.unified_cgroup_hierarchy=1", "selinux=0"):
            if extra not in cleaned.split():
                cleaned = f"{cleaned} {extra}".strip()
        if header_ver >= 4 and "bootconfig" not in cleaned.split():
            cleaned = f"{cleaned} bootconfig".strip()
        cmdline_val = cleaned
    else:
        cmdline_val = "systemd.unified_cgroup_hierarchy=1 selinux=0" + (" bootconfig" if header_ver >= 4 else "")

    bootconfig_val = (
        primary_vboot.get("bootconfig")
        or valid_vboot.get("bootconfig")
        or valid_vkboot.get("bootconfig")
        or (adb_info or {}).get("bootconfig")
        or ""
    ).strip()
    boot_dev = _extract_boot_device(stock_cmdline, bootconfig_val, props)
    if not bootconfig_val and header_ver >= 4 and boot_dev:
        bootconfig_val = f"androidboot.boot_devices={boot_dev}"

    is_gs101 = soc == "gs101"
    rt_flag = "1" if is_gs101 else "0"
    bootloader = fb.get("bootloader") or props.get("ro.bootloader") or ""
    bootctrl_hint = fb.get("bootctrl_hint") or ("gpt-ab (verify on hardware; keep none initially)" if is_qcom_soc else "none")

    fb_product_raw = str(fb.get("product") or "").strip()
    adb_device_raw = str(props.get("ro.product.device") or "").strip()
    known_aliases = aliases[codename][1] if codename in aliases else []
    fastboot_products_list = list(
        dict.fromkeys(
            p
            for p in (
                codename if codename != "unknown" else "",
                adb_device_raw,
                fb_product_raw,
                *known_aliases,
            )
            if p
        )
    )
    emit_fastboot_products = bool(
        (fb_product_raw and (fb_product_raw != codename or len(fastboot_products_list) > 1 or is_qcom_soc))
        or len(fastboot_products_list) > 1
    )

    any_avb_footer = any(
        isinstance(info, dict) and info.get("has_avb_footer") is True
        for k, info in imgs.items()
        if not k.startswith("_")
    )
    emit_avb_hash_footer = bool(any_avb_footer or (is_qcom_soc and header_ver >= 3))

    vboot_table = primary_vboot.get("ramdisk_table") or []
    detected_single_platform = len(vboot_table) == 1 and vboot_table[0].get("type_name") == "platform"
    emit_single_platform_ramdisk = bool(
        has_vendor_boot
        and header_ver >= 4
        and (detected_single_platform or (is_qcom_soc and not has_vendor_kboot and not vboot_table))
    )

    emit_dtbo_dts_files = bool(has_dtbo and kernel_backend == "mainline")

    lines = [
        "# DRAFT device profile generated by tools/triage.py — review all TODOs before flashing!",
        f"# Target: {model} ({codename} / SoC: {soc})",
        f"# Observed bootloader: {bootloader or '<unknown>'} | Suggested bootctrl after live verification: {bootctrl_hint}",
        *[f"# WARNING: {w}" for w in draft_warnings],
        "",
        f'DEVICE_CODENAME="{_shell_quote_double(codename)}"',
        f'DEVICE_NAME="{_shell_quote_double(model)}"',
        'DEVICE_ARCH="arm64"',
        f'DEVICE_SOC="{_shell_quote_double(soc)}"',
        'DEVICE_VERIFICATION_STATUS="experimental"  # Keep "experimental" until Stage 7 passes and hardware-verification.json is recorded',
        *(
            [
                f'FASTBOOT_PRODUCTS="{_shell_quote_double(" ".join(fastboot_products_list))}"  # TODO: add codename/regional model aliases reported by fastboot getvar product'
            ]
            if emit_fastboot_products
            else []
        ),
        "",
        "# Kernel backend: grapheneos-6.1 | grapheneos-6.18 | mainline",
        f'KERNEL_BACKEND="{kernel_backend}"',
        f'KLEAF_TARGET="{_shell_quote_double(kleaf_target)}"  # TODO: verify upstream Kleaf target',
        f'KLEAF_BUILD_SCRIPT="{_shell_quote_double(kleaf_build_script)}"',
        'MAINLINE_DEFCONFIG="defconfig"  # Used only when KERNEL_BACKEND="mainline"',
        "",
        f"# Boot image geometry (detected layout: {fb.get('layout', 'image-inferred')})",
        f'BOOT_HEADER_VERSION="{header_ver}"',
        f'HAS_INIT_BOOT="{has_init_boot}"',
        f'HAS_VENDOR_BOOT="{has_vendor_boot}"',
        f'HAS_VENDOR_KERNEL_BOOT="{has_vendor_kboot}"',
        f'HAS_DTBO="{has_dtbo}"',
        f'RAMDISK_COMPRESSION="{rd_comp}"',
        f'BOOT_PARTITION_SIZE="{boot_part_sz}"',
        f'INIT_BOOT_PARTITION_SIZE="{init_boot_part_sz}"',
        f'VENDOR_BOOT_PARTITION_SIZE="{vboot_part_sz}"',
        f'VENDOR_KERNEL_BOOT_PARTITION_SIZE="{vkboot_part_sz}"',
        f'DTBO_PARTITION_SIZE="{dtbo_part_sz}"',
        f'BOOT_PAGESIZE="{boot_page_size}"',
        f'VENDOR_BOOT_PAGESIZE="{vendor_page_size}"',
        f'KERNEL_BASE="0x{base_val:08x}"',
        f'KERNEL_OFFSET="{k_off}"',
        f'RAMDISK_OFFSET="{r_off}"',
        f'TAGS_OFFSET="{t_off}"',
        f'DTB_OFFSET="{d_off}"',
        "",
        "# Kernel artifacts (TODO: fill exact DTB filenames produced by kernel/build.sh)",
        'DTB_FILES=""  # TODO: e.g. qcom/sm8450-sony-xperia-nagara-pdx223.dtb or lga-*.dtb',
        *(
            [
                'DTBO_DTS_FILES=""  # TODO: mainline DTBO overlay .dts files (e.g. devices/<device>/dtbo-noop.dts) or set PREBUILT_DTBO'
            ]
            if emit_dtbo_dts_files
            else []
        ),
        f'DTBO_FILE="{"dtbo.img" if has_dtbo else ""}"  # For mainline with DTBO, set PREBUILT_DTBO, DTBO_FILES, or DTBO_DTS_FILES',
        f'KERNEL_IMAGE="{kernel_image}"',
        *(['AVB_HASH_FOOTER="1"'] if emit_avb_hash_footer else []),
        *(['VENDOR_BOOT_SINGLE_PLATFORM_RAMDISK="1"'] if emit_single_platform_ramdisk else []),
        "",
        "# Storage / partitions",
        'ROOTFS_PARTITION="userdata"',
        'ROOTFS_LABEL="headless-root"',
        f'BOOT_DEVICE="{_shell_quote_double(boot_dev)}"',
        "",
        "# Kernel command line (derived from captured stock header/device; verify before flashing)",
        f'KERNEL_CMDLINE="{_shell_quote_double(cmdline_val)}"',
        "",
        "# Bootconfig entries (Header v4 vendor_boot / vendor_kernel_boot)",
        f'VENDOR_BOOTCONFIG="{_shell_quote_double(bootconfig_val)}"',
        "",
        "# Hardware modules & optional GS101 Bionic HAL bridges (disabled by default on non-GS101)",
        'WIFI_MODULE=""',
        'VENDOR_MODULES=""',
        'VENDOR_BLACKLIST_MODULES=""',
        'VENDOR_MODPROBE_OPTIONS=""',
        f'BUILD_TPU_RUNTIME="${{BUILD_TPU_RUNTIME:-{rt_flag}}}"',
        f'BUILD_CAMERA_RUNTIME="${{BUILD_CAMERA_RUNTIME:-{rt_flag}}}"',
        f'BUILD_GPU_RUNTIME="${{BUILD_GPU_RUNTIME:-{rt_flag}}}"',
        f'BUILD_SENSORS_RUNTIME="${{BUILD_SENSORS_RUNTIME:-{rt_flag}}}"',
        f'BUILD_GNSS_RUNTIME="${{BUILD_GNSS_RUNTIME:-{rt_flag}}}"',
        "",
        "# Anti-rollback safety policy: ALWAYS keep none until live-verified on real hardware!",
        'BOOTCTRL_BACKEND="none"',
        'BOOTCTRL_ALLOW_BOOTLOADERS=""',
        "",
    ]
    return "\n".join(lines)


def _is_valid_proc_capture(text: str, returncode: int) -> bool:
    """Reject empty output, non-zero exit codes, or shell/cat error messages on /proc/{cmdline,bootconfig}."""
    if returncode != 0 or not text:
        return False
    low = text.lower()
    if any(
        err in low
        for err in (
            "permission denied",
            "no such file or directory",
            "cannot open",
            "not found",
        )
    ):
        return False
    first_line = low.splitlines()[0].lstrip()
    if first_line.startswith(("cat:", "sh:", "/bin/sh:", "/system/bin/sh:")):
        return False
    return True


def parse_adb_getprop(output: str) -> dict[str, str]:
    """Parse `adb shell getprop` lines of the form `[key]: [value]`."""
    props: dict[str, str] = {}
    for line in output.splitlines():
        m = re.match(r"^\[([^\]]+)\]:\s*\[(.*)\]$", line.strip())
        if m:
            props[m.group(1)] = m.group(2)
    return props


def inspect_adb_device(
    adb: str,
    serial: str,
    out_dir: Path | None,
    capture_profile: bool = False,
) -> dict[str, Any]:
    print(f"\n=== ADB device: {serial} ===")
    props_list = [
        "ro.product.device",
        "ro.product.model",
        "ro.product.board",
        "ro.board.platform",
        "ro.hardware",
        "ro.soc.manufacturer",
        "ro.soc.model",
        "ro.build.display.id",
        "ro.build.fingerprint",
        "ro.build.version.release",
        "ro.build.version.security_patch",
        "ro.build.ab_update",
        "ro.boot.dynamic_partitions",
        "ro.boot.boot_devices",
        "ro.boot.slot_suffix",
        "ro.boot.verifiedbootstate",
        "ro.boot.flash.locked",
        "sys.oem_unlock_allowed",
        "ro.oem_unlock_supported",
        "ro.bootloader",
        "gsm.version.baseband",
    ]
    full = run([adb, "-s", serial, "shell", "getprop"], timeout=20)
    if full.returncode != 0:
        err = (full.stderr or full.stdout).strip() or f"exit code {full.returncode}"
        print(f"  ADB shell unavailable ({err}); skipping shell inspection.")
        return {"serial": serial, "props": {}, "kernel": "", "cmdline": "", "bootconfig": "", "error": err}

    all_props = parse_adb_getprop(full.stdout)
    collected_props: dict[str, str] = {}
    for prop in props_list:
        val = all_props.get(prop, "")
        if val:
            collected_props[prop] = val
        print(f"  {prop:32s}: {val}")

    uname_res = run([adb, "-s", serial, "shell", "uname", "-a"])
    kernel_uname = uname_res.stdout.strip() if uname_res.returncode == 0 else ""
    if kernel_uname:
        print(f"  {'kernel':32s}: {kernel_uname}")

    info: dict[str, Any] = {
        "serial": serial,
        "props": collected_props,
        "kernel": kernel_uname,
        "cmdline": "",
        "bootconfig": "",
    }

    if out_dir is not None:
        target = out_dir / serial
        target.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        p = target / f"adb-getprop-{ts}.txt"
        p.write_text(full.stdout, encoding="utf-8")
        print(f"  Saved full getprop -> {p}")

        if capture_profile:
            cap_dir = target / f"adb-capture-{ts}"
            cap_dir.mkdir(parents=True, exist_ok=True)
            for fname, shell_cmd in ADB_CAPTURE_PROBES:
                pres = run([adb, "-s", serial, "shell", shell_cmd], timeout=25)
                stdout_text = (pres.stdout or "").strip()
                body = (pres.stdout or "") + (("\n[stderr]\n" + pres.stderr) if pres.stderr else "")
                (cap_dir / fname).write_text(body, encoding="utf-8")
                if fname in ("proc-cmdline.txt", "proc-bootconfig.txt") and _is_valid_proc_capture(
                    stdout_text, pres.returncode
                ):
                    if fname == "proc-cmdline.txt":
                        info["cmdline"] = stdout_text
                    else:
                        info["bootconfig"] = stdout_text
            print(f"  Saved read-only ADB probes -> {cap_dir}")

    return info


def inspect_fastboot_device(fastboot: str, serial: str, out_dir: Path | None) -> dict[str, Any] | None:
    print(f"\n=== Fastboot device: {serial} ===")
    res = run([fastboot, "-s", serial, "getvar", "all"], timeout=20)
    combined = (res.stdout + "\n" + res.stderr).strip()
    if res.returncode != 0:
        print(f"  ERROR: fastboot getvar all exited with code {res.returncode}")
        if combined:
            print(combined)
        return None
    kv = parse_fastboot_getvar(combined)
    layout = classify_fastboot_layout(kv)

    summary_keys = [
        "product",
        "variant",
        "hw-revision",
        "version-bootloader",
        "version-baseband",
        "serialno",
        "secure",
        "unlocked",
        "current-slot",
        "slot-count",
        "slot-successful:a",
        "slot-successful:b",
        "slot-unbootable:a",
        "slot-unbootable:b",
        "slot-retry-count:a",
        "slot-retry-count:b",
        "is-userspace",
        "partition-size:boot",
        "partition-size:boot_a",
        "partition-size:boot_b",
        "partition-size:init_boot_a",
        "partition-size:init_boot_b",
        "partition-size:vendor_boot_a",
        "partition-size:vendor_boot_b",
        "partition-size:vendor_kernel_boot_a",
        "partition-size:vendor_kernel_boot_b",
        "partition-size:dtbo",
        "partition-size:dtbo_a",
        "partition-size:dtbo_b",
        "partition-size:devinfo",
        "partition-size:misc",
        "partition-size:super",
        "partition-size:userdata",
        "partition-size:metadata",
    ]
    for key in summary_keys:
        if key in kv:
            print(f"  {key:32s}: {kv[key]}")
    print(f"  {'inferred-boot-layout':32s}: {layout['layout']} (header v{layout['inferred_header_version']})")
    print(f"  {'inferred-bootctrl-hint':32s}: {layout['bootctrl_hint']}")

    if out_dir is not None:
        target = out_dir / serial
        target.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        p = target / f"fastboot-getvar-all-{ts}.txt"
        p.write_text(combined + "\n", encoding="utf-8")
        print(f"  Saved full getvar all -> {p}")

    return layout


def print_image_summary(images: dict[str, Any]) -> None:
    print("\n=== Boot Image Header Summary ===")
    for name, info in images.items():
        if name.startswith("_") or not isinstance(info, dict):
            continue
        fmt = info.get("format", "unknown")
        if fmt == "boot":
            avb_tag = " avb_footer=yes" if info.get("has_avb_footer") else ""
            print(
                f"  {name:24s}: ANDROID! v{info['header_version']} "
                f"page={info['page_size']} kernel={info['kernel_size']}({info['kernel_compression']}) "
                f"ramdisk={info['ramdisk_size']}({info['ramdisk_compression']}) "
                f"os={info.get('os_version') or '-'} patch={info.get('os_patch_level') or '-'}{avb_tag}"
            )
            if info.get("dtb_size"):
                print(f"    dtb_size={info['dtb_size']} dtb_addr=0x{info['dtb_addr']:08x}")
        elif fmt == "vendor_boot":
            frags = ", ".join(
                f"{e['type_name']}:{e['name'] or 'default'}({e['size']})" for e in info.get("ramdisk_table", [])
            )
            avb_tag = " avb_footer=yes" if info.get("has_avb_footer") else ""
            print(
                f"  {name:24s}: VNDRBOOT v{info['header_version']} "
                f"page={info['page_size']} dtb={info['dtb_size']} "
                f"bootconfig={info['bootconfig_size']} frags=[{frags or 'single'}]{avb_tag}"
            )
        elif fmt == "dtbo":
            avb_tag = " avb_footer=yes" if info.get("has_avb_footer") else ""
            print(f"  {name:24s}: DTBO v{info['version']} entries={info['entry_count']} size={info['file_size']}{avb_tag}")
        else:
            err = f" ({info['error']})" if info.get("error") else ""
            print(f"  {name:24s}: {fmt} size={info.get('file_size', 0)}{err}")


def validate_image_device_match(
    *,
    device_codename: str,
    image_info: dict[str, Any],
    allow_mismatch: bool = False,
) -> tuple[bool, str]:
    """Require explicit product agreement before merging stock images with a connected device."""
    if allow_mismatch:
        return True, "image mismatch check bypassed (--allow-image-mismatch)"
    aliases = _load_known_device_aliases()
    canon_device = _canonicalize_device_codename(device_codename, aliases)
    if not canon_device:
        return False, "cannot verify image-to-device match because connected device codename is unknown"
    raw_hints = extract_image_product_hints(image_info)
    if not raw_hints:
        return (
            False,
            f"images contain no product/codename hints to verify against connected device '{canon_device}' "
            "(pass --allow-image-mismatch to combine explicitly)",
        )
    hints = {_canonicalize_device_codename(h, aliases) for h in raw_hints}
    hints.discard("")
    if len(hints) > 1:
        return (
            False,
            f"images contain conflicting product hints {sorted(hints)}; cannot verify single identity for '{canon_device}'",
        )
    if canon_device not in hints:
        return (
            False,
            f"image product hints {sorted(hints)} do not match connected device '{canon_device}'",
        )
    return True, f"verified image product match for '{canon_device}'"


def write_profile_bundle(
    dest_dir: Path,
    adb_info: dict[str, Any] | None,
    fastboot_info: dict[str, Any] | None,
    image_info: dict[str, Any] | None,
    *,
    allow_image_mismatch: bool = False,
) -> None:
    """Write triage-summary.json + device.env.draft, preserving prior ADB/fastboot/image sections."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    summary_path = dest_dir / "triage-summary.json"
    existing: dict[str, Any] = {}
    if summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}

    valid_new_adb = adb_info if (adb_info and not adb_info.get("error")) else None
    new_adb_codename = _infer_device_codename(valid_new_adb, None)
    new_fb_codename = _infer_device_codename(None, fastboot_info)
    if new_adb_codename and new_fb_codename and new_adb_codename != new_fb_codename:
        raise SystemExit(
            f"ERROR: ADB product '{new_adb_codename}' conflicts with fastboot product '{new_fb_codename}'"
        )

    prev_codename = _infer_device_codename(existing.get("adb"), existing.get("fastboot"))
    new_codename = new_fb_codename or new_adb_codename
    if prev_codename and new_codename and prev_codename != new_codename:
        raise SystemExit(
            f"ERROR: existing capture in {dest_dir} is for '{prev_codename}', "
            f"refusing to merge with '{new_codename}'"
        )

    merged_adb = valid_new_adb if valid_new_adb is not None else existing.get("adb")
    merged_fb = fastboot_info if fastboot_info is not None else existing.get("fastboot")
    merged_imgs = image_info if image_info is not None else existing.get("images")

    final_codename = _infer_device_codename(merged_adb, merged_fb)
    if merged_imgs is not None and (merged_adb is not None or merged_fb is not None):
        ok, reason = validate_image_device_match(
            device_codename=final_codename,
            image_info=merged_imgs,
            allow_mismatch=allow_image_mismatch,
        )
        if not ok:
            raise SystemExit(f"ERROR: refusing to merge images with device capture: {reason}")

    summary = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "adb": merged_adb,
        "fastboot": merged_fb,
        "images": merged_imgs,
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    draft_text = generate_device_env_draft(
        adb_info=merged_adb,
        fastboot_info=merged_fb,
        image_info=merged_imgs,
    )
    draft_path = dest_dir / "device.env.draft"
    draft_path.write_text(draft_text, encoding="utf-8", newline="\n")
    print(f"  Saved triage summary -> {summary_path}")
    print(f"  Saved draft profile  -> {draft_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect connected Android devices and/or stock boot images for headless-phone triage."
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Save full getprop / fastboot getvar all snapshots under build/triage/<serial>/",
    )
    parser.add_argument(
        "--capture-profile",
        action="store_true",
        help="Run full read-only ADB/fastboot capture and emit triage-summary.json + device.env.draft",
    )
    parser.add_argument(
        "--inspect-images",
        type=Path,
        default=None,
        help="Inspect stock boot images from a .img file, directory, or factory .zip (works offline too)",
    )
    parser.add_argument(
        "--allow-image-mismatch",
        action="store_true",
        help="Allow merging --inspect-images even when image product hints are absent or differ",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Optional ADB/fastboot serial filter when multiple devices are connected",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Override output directory for --save / --capture-profile (default: build/triage)",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    save_enabled = bool(args.save or args.capture_profile or args.out is not None)
    out_dir = (args.out if args.out is not None else (repo_root / "build" / "triage")) if save_enabled else None

    image_info: dict[str, Any] | None = None
    if args.inspect_images is not None:
        image_info = inspect_image_source(args.inspect_images)
        print_image_summary(image_info)

    probe_devices = args.inspect_images is None or args.capture_profile or args.serial is not None
    adb = find_platform_tool("adb") if probe_devices else None
    fastboot = find_platform_tool("fastboot") if probe_devices else None
    if probe_devices:
        print(f"adb      : {adb or 'NOT FOUND'}")
        print(f"fastboot : {fastboot or 'NOT FOUND'}")

    adb_results: dict[str, dict[str, Any]] = {}
    fb_results: dict[str, dict[str, Any]] = {}

    found_any = False
    if adb:
        for serial, info in list_adb_devices(adb):
            if args.serial and serial != args.serial:
                continue
            found_any = True
            state = info.split()[0]
            if state == "device":
                adb_results[serial] = inspect_adb_device(
                    adb,
                    serial,
                    out_dir,
                    capture_profile=args.capture_profile,
                )
            else:
                print(f"\n=== ADB device: {serial} ({info}) ===")
                print("  Not authorized / not ready for shell inspection.")

    if fastboot:
        for serial, _info in list_fastboot_devices(fastboot):
            if args.serial and serial != args.serial:
                continue
            found_any = True
            fb = inspect_fastboot_device(fastboot, serial, out_dir)
            if fb is not None:
                fb_results[serial] = fb

    if args.capture_profile or (image_info is not None and out_dir is not None):
        assert out_dir is not None
        all_serials = sorted(set(adb_results) | set(fb_results))
        if all_serials:
            if image_info is not None and len(all_serials) > 1 and not args.serial:
                raise SystemExit(
                    f"ERROR: multiple devices connected ({', '.join(all_serials)}) with --inspect-images; "
                    "pass --serial to specify which device owns these images"
                )
            for serial in all_serials:
                write_profile_bundle(
                    out_dir / serial,
                    adb_results.get(serial),
                    fb_results.get(serial),
                    image_info,
                    allow_image_mismatch=args.allow_image_mismatch,
                )
        elif image_info is not None:
            label = re.sub(r"[^A-Za-z0-9._-]+", "_", args.inspect_images.stem) if args.inspect_images else "images"
            write_profile_bundle(
                out_dir / label,
                None,
                None,
                image_info,
                allow_image_mismatch=args.allow_image_mismatch,
            )

    if not found_any and image_info is None:
        print("\nNo devices detected in adb or fastboot mode.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
