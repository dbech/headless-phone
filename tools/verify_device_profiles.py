#!/usr/bin/env python3
"""Validate devices/<codename>/device.env profiles and enforce the hardware-verification gate.

Policy enforced fail-closed in CI (ci.yml, web.yml, docs.yml) and before web installer builds:
  - Every devices/<codename>/device.env must conform to a strict declarative KEY="VALUE"
    grammar (no `export`, command substitution, arbitrary shell code, or duplicate keys)
    and must resolve identically under Bash sourcing.
  - Every device profile starts in `DEVICE_VERIFICATION_STATUS="experimental"`.
  - A device CANNOT be promoted to `DEVICE_VERIFICATION_STATUS="verified"` (which moves it
    out of experimental on the website and docs) until real-hardware testing is recorded
    in `devices/<codename>/hardware-verification.json` binding the exact tested kernel
    backend, pinned kernel commit, A/B slot layout, boot header version, bootctrl backend,
    exact allowed bootloader set, and all 7 required live checks.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import subprocess
import sys
from typing import Any

SUPPORTED_KERNEL_BACKENDS = frozenset({"grapheneos-6.1", "grapheneos-6.18", "motorola-6.1", "mainline"})
SUPPORTED_VERIFICATION_STATUSES = frozenset({"experimental", "verified"})
SUPPORTED_UNLOCK_METHODS = frozenset({"standard-fastboot", "motorola-portal"})
SUPPORTED_BOOTCTRL_BACKENDS = frozenset({"none", "devinfo", "gpt-ab", "bcb"})
REQUIRED_HARDWARE_CHECKS = (
    "bootloader_unlocked",
    "stage1_initramfs_boot",
    "debian_cold_boot_ssh",
    "networking_verified",
    "usb_recovery_console",
    "ab_bootctrl_verified",
    "docker_verified",
)
PLACEHOLDER_RE = re.compile(r"\b(todo|tbd|placeholder|untested|changeme|fixme)\b", re.IGNORECASE)
HEX4_RE = re.compile(r"^[0-9a-fA-F]{4}$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
VAR_EXPAND_RE = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
DISALLOWED_SHELL_EXPR_RE = re.compile(r"\$\(|`|(?<!\\)\$[A-Za-z0-9_]")

BASH_CROSSCHECK_KEYS = (
    "DEVICE_CODENAME",
    "DEVICE_NAME",
    "DEVICE_ARCH",
    "DEVICE_SOC",
    "KERNEL_BACKEND",
    "BOOT_HEADER_VERSION",
    "HAS_INIT_BOOT",
    "HAS_VENDOR_BOOT",
    "HAS_VENDOR_KERNEL_BOOT",
    "HAS_DTBO",
    "VENDOR_RAMDISK_MODE",
    "IS_AB_DEVICE",
    "USB_VENDOR_ID",
    "DEVICE_UNLOCK_METHOD",
    "DEVICE_VERIFICATION_STATUS",
    "BOOTCTRL_BACKEND",
    "BOOTCTRL_ALLOW_BOOTLOADERS",
    "DEVICE_KERNEL_COMMIT",
)


def _expand_vars(text: str, scope: dict[str, str]) -> str:
    def _repl(match: re.Match[str]) -> str:
        name = match.group(1)
        fallback = match.group(2)
        val = scope.get(name, "")
        if val != "":
            return val
        if fallback is not None:
            return _expand_vars(fallback, scope)
        return ""

    return VAR_EXPAND_RE.sub(_repl, text)


def parse_env_file(
    text: str,
    base_scope: dict[str, str] | None = None,
    *,
    source_label: str = "<env>",
    strict: bool = True,
) -> dict[str, str]:
    """Parse strict declarative shell KEY=\"VALUE\" files (matching web/scripts/sync-devices.mjs).

    Rejects `export`, duplicate key assignments, command substitution (`$(...)` / backticks),
    unclosed quotes, trailing non-comment syntax, and non-assignment executable lines so
    validators and Bash sourcing always agree on every resolved value.
    """
    vars_map: dict[str, str] = dict(base_scope or {})
    seen_keys: set[str] = set()
    lines = text.replace("\r\n", "\n").split("\n")
    idx = 0
    while idx < len(lines):
        line_no = idx + 1
        raw = lines[idx]
        idx += 1
        trimmed = raw.strip()
        if not trimmed or trimmed.startswith("#"):
            continue

        if raw != raw.lstrip():
            if strict:
                raise ValueError(f"{source_label}:{line_no}: unexpected indented statement outside quotes: {trimmed!r}")
            continue

        eq = raw.find("=")
        if eq <= 0:
            if strict:
                raise ValueError(f"{source_label}:{line_no}: unsupported non-assignment statement: {trimmed!r}")
            continue

        key = raw[:eq]
        if not KEY_RE.fullmatch(key):
            if strict:
                raise ValueError(
                    f"{source_label}:{line_no}: invalid variable name {key!r} "
                    "(only bare UPPER_SNAKE_CASE assignments are permitted; no 'export' or shell commands)"
                )
            continue

        if key in seen_keys:
            raise ValueError(f"{source_label}:{line_no}: duplicate assignment to {key!r}")
        seen_keys.add(key)

        rest = raw[eq + 1 :]
        if rest.startswith('"'):
            val = rest[1:]
            closed = False
            trailing = ""
            while True:
                close = val.find('"')
                if close >= 0:
                    trailing = val[close + 1 :].strip()
                    val = val[:close]
                    closed = True
                    break
                if idx >= len(lines):
                    break
                val += "\n" + lines[idx]
                idx += 1
            if not closed:
                raise ValueError(f"{source_label}:{line_no}: unterminated double-quoted string for {key!r}")
            if trailing and not trailing.startswith("#"):
                raise ValueError(
                    f"{source_label}:{line_no}: unexpected trailing text after quoted value for {key!r}: {trailing!r}"
                )
            if DISALLOWED_SHELL_EXPR_RE.search(val):
                raise ValueError(
                    f"{source_label}:{line_no}: disallowed shell expansion/substitution in {key!r}; "
                    "use only ${{VAR}} or ${{VAR:-default}}"
                )
            vars_map[key] = _expand_vars(val, vars_map)
        elif rest.startswith("'"):
            val = rest[1:]
            closed = False
            trailing = ""
            while True:
                close = val.find("'")
                if close >= 0:
                    trailing = val[close + 1 :].strip()
                    val = val[:close]
                    closed = True
                    break
                if idx >= len(lines):
                    break
                val += "\n" + lines[idx]
                idx += 1
            if not closed:
                raise ValueError(f"{source_label}:{line_no}: unterminated single-quoted string for {key!r}")
            if trailing and not trailing.startswith("#"):
                raise ValueError(
                    f"{source_label}:{line_no}: unexpected trailing text after quoted value for {key!r}: {trailing!r}"
                )
            vars_map[key] = val
        else:
            comment = rest.find("#")
            if comment >= 0:
                rest = rest[:comment]
            val_raw = rest.strip()
            if any(ch in val_raw for ch in (";", "|", "&", "`")) or "$(" in val_raw:
                raise ValueError(f"{source_label}:{line_no}: disallowed shell metacharacters in {key!r}: {val_raw!r}")
            if DISALLOWED_SHELL_EXPR_RE.search(val_raw):
                raise ValueError(
                    f"{source_label}:{line_no}: disallowed bare $VAR expansion in {key!r}; use ${{VAR}}"
                )
            vars_map[key] = _expand_vars(val_raw, vars_map)
    return vars_map


def _crosscheck_with_bash(
    env_path: pathlib.Path,
    versions_path: pathlib.Path | None,
    parsed: dict[str, str],
) -> list[str]:
    """Verify that Bash sourcing resolves safety-critical keys identically to parse_env_file()."""
    keys_arg = " ".join(BASH_CROSSCHECK_KEYS)
    script = (
        "set -euo pipefail\n"
        'if [[ -n "$1" ]]; then source "$1"; fi\n'
        'source "$2"\n'
        f"for k in {keys_arg}; do\n"
        '  if [[ -v "$k" ]]; then\n'
        '    printf "%s\\0%s\\0" "$k" "${!k}"\n'
        "  fi\n"
        "done\n"
    )
    proc = subprocess.run(
        ["bash", "-c", script, "_", str(versions_path) if versions_path else "", str(env_path)],
        capture_output=True,
        check=False,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return [f"{env_path}: bash failed to source profile: {err}"]

    tokens = proc.stdout.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2 != 0:
        return [f"{env_path}: unexpected bash crosscheck output format"]

    bash_vals: dict[str, str] = {}
    for i in range(0, len(tokens), 2):
        bash_vals[tokens[i].decode("utf-8")] = tokens[i + 1].decode("utf-8")

    errors: list[str] = []
    for k in BASH_CROSSCHECK_KEYS:
        if k in bash_vals and parsed.get(k) != bash_vals[k]:
            errors.append(
                f"{env_path}: parser/bash mismatch for {k}: parser={parsed.get(k)!r} vs bash={bash_vals[k]!r}"
            )
    return errors


def _require_nonempty_string(obj: dict[str, Any], field: str, label: str, errors: list[str]) -> str:
    val = obj.get(field)
    if not isinstance(val, str) or not val.strip():
        errors.append(f"{label}: '{field}' must be a non-empty string")
        return ""
    cleaned = val.strip()
    if PLACEHOLDER_RE.search(cleaned):
        errors.append(f"{label}: '{field}' contains unresolved placeholder text ({cleaned!r})")
    return cleaned


def _expected_kernel_commit(kernel_backend: str, parsed: dict[str, str]) -> str:
    if kernel_backend == "grapheneos-6.1":
        return parsed.get("GRAPHENEOS_KERNEL_6_1_COMMIT", "").strip()
    if kernel_backend == "grapheneos-6.18":
        return parsed.get("GRAPHENEOS_KERNEL_6_18_COMMIT", "").strip()
    return (parsed.get("DEVICE_KERNEL_COMMIT") or parsed.get("MAINLINE_KERNEL_COMMIT") or "").strip()


def validate_hardware_verification_record(
    record: Any,
    *,
    codename: str,
    kernel_backend: str,
    expected_kernel_commit: str,
    boot_header_version: int,
    bootctrl_backend: str,
    allowed_bootloaders: list[str],
    is_ab: bool,
    source_label: str,
) -> list[str]:
    """Validate a parsed hardware-verification.json dict against strict promotion rules."""
    errors: list[str] = []
    if not isinstance(record, dict):
        return [f"{source_label}: root value must be a JSON object"]

    schema_version = record.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        errors.append(f"{source_label}: schema_version must be integer 1 (got {schema_version!r})")

    rec_dev_raw = record.get("device")
    if not isinstance(rec_dev_raw, str) or rec_dev_raw.strip().lower() != codename.lower():
        errors.append(f"{source_label}: device {rec_dev_raw!r} must be a string matching codename {codename!r}")

    if record.get("verified_on_real_hardware") is not True:
        errors.append(f"{source_label}: verified_on_real_hardware must be boolean true")

    date_str = _require_nonempty_string(record, "verified_date", source_label, errors)
    if date_str:
        m = DATE_RE.match(date_str)
        if not m:
            errors.append(f"{source_label}: verified_date must be ISO YYYY-MM-DD (got {date_str!r})")
        else:
            try:
                dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError as exc:
                errors.append(f"{source_label}: invalid verified_date {date_str!r}: {exc}")

    _require_nonempty_string(record, "verified_by", source_label, errors)
    _require_nonempty_string(record, "hardware_units", source_label, errors)
    _require_nonempty_string(record, "kernel_release", source_label, errors)
    _require_nonempty_string(record, "notes", source_label, errors)

    rec_backend = _require_nonempty_string(record, "kernel_backend", source_label, errors)
    if rec_backend and rec_backend != kernel_backend:
        errors.append(
            f"{source_label}: kernel_backend {rec_backend!r} does not match device.env KERNEL_BACKEND={kernel_backend!r}"
        )

    rec_commit = _require_nonempty_string(record, "kernel_commit", source_label, errors)
    if rec_commit and expected_kernel_commit and rec_commit.lower() != expected_kernel_commit.lower():
        errors.append(
            f"{source_label}: kernel_commit {rec_commit!r} does not match pinned commit {expected_kernel_commit!r}"
        )

    rec_is_ab = record.get("is_ab_device")
    if type(rec_is_ab) is not bool:
        errors.append(f"{source_label}: is_ab_device must be a boolean (got {rec_is_ab!r})")
    elif rec_is_ab != is_ab:
        errors.append(
            f"{source_label}: is_ab_device={rec_is_ab!r} does not match device.env A/B layout (is_ab={is_ab!r})"
        )

    rec_hdr = record.get("boot_header_version")
    if type(rec_hdr) is not int or rec_hdr != boot_header_version:
        errors.append(
            f"{source_label}: boot_header_version {rec_hdr!r} must match device.env BOOT_HEADER_VERSION={boot_header_version}"
        )

    rec_bootctrl = _require_nonempty_string(record, "bootctrl_backend", source_label, errors)
    if rec_bootctrl and rec_bootctrl != bootctrl_backend:
        errors.append(
            f"{source_label}: bootctrl_backend {rec_bootctrl!r} does not match device.env BOOTCTRL_BACKEND={bootctrl_backend!r}"
        )

    fb_prod = _require_nonempty_string(record, "fastboot_product", source_label, errors)
    if fb_prod and fb_prod.lower() != codename.lower():
        errors.append(f"{source_label}: fastboot_product {fb_prod!r} must match codename {codename!r}")

    bl_versions_raw = record.get("bootloader_versions")
    tested_bootloaders: list[str] = []
    if not isinstance(bl_versions_raw, list):
        errors.append(f"{source_label}: bootloader_versions must be a JSON array of tested bootloader version strings")
    else:
        for idx, item in enumerate(bl_versions_raw):
            if not isinstance(item, str) or not item.strip():
                errors.append(f"{source_label}: bootloader_versions[{idx}] must be a non-empty string")
            else:
                cleaned = item.strip()
                if PLACEHOLDER_RE.search(cleaned):
                    errors.append(
                        f"{source_label}: bootloader_versions[{idx}] contains placeholder text ({cleaned!r})"
                    )
                tested_bootloaders.append(cleaned)

    checks = record.get("required_checks")
    if not isinstance(checks, dict):
        errors.append(f"{source_label}: required_checks must be a JSON object")
    else:
        for chk in REQUIRED_HARDWARE_CHECKS:
            if checks.get(chk) is not True:
                errors.append(
                    f"{source_label}: required_checks.{chk} must be boolean true "
                    f"(got {checks.get(chk)!r})"
                )

    if is_ab:
        if bootctrl_backend == "none":
            errors.append(
                f"{source_label}: verified A/B device '{codename}' cannot use BOOTCTRL_BACKEND='none'; "
                "verify A/B slot-success marking on hardware first"
            )
        if not allowed_bootloaders:
            errors.append(
                f"{source_label}: verified A/B device '{codename}' must pin at least one tested "
                "bootloader in BOOTCTRL_ALLOW_BOOTLOADERS"
            )
        if not tested_bootloaders:
            errors.append(
                f"{source_label}: verified A/B device '{codename}' must list at least one tested "
                "bootloader in bootloader_versions"
            )
        if allowed_bootloaders and tested_bootloaders:
            allowed_set = {b.lower() for b in allowed_bootloaders}
            tested_set = {b.lower() for b in tested_bootloaders}
            if allowed_set != tested_set:
                untested = sorted(allowed_set - tested_set)
                missing_in_env = sorted(tested_set - allowed_set)
                detail = []
                if untested:
                    detail.append(f"untested in BOOTCTRL_ALLOW_BOOTLOADERS: {untested}")
                if missing_in_env:
                    detail.append(f"recorded in bootloader_versions but absent from device.env: {missing_in_env}")
                errors.append(
                    f"{source_label}: BOOTCTRL_ALLOW_BOOTLOADERS must exactly match hardware-tested "
                    f"bootloader_versions ({'; '.join(detail)})"
                )
    else:
        if bootctrl_backend != "none":
            errors.append(
                f"{source_label}: non-A/B device '{codename}' must use BOOTCTRL_BACKEND='none' (got {bootctrl_backend!r})"
            )

    return errors


def validate_device_profile_dir(
    device_dir: pathlib.Path,
    base_versions: dict[str, str],
    *,
    versions_path: pathlib.Path | None = None,
    crosscheck_bash: bool = True,
) -> list[str]:
    """Validate one devices/<codename>/ directory and its hardware-verification gate."""
    errors: list[str] = []
    dir_name = device_dir.name
    env_path = device_dir / "device.env"
    if not env_path.is_file():
        return [f"{device_dir}: missing device.env"]

    try:
        parsed = parse_env_file(
            env_path.read_text(encoding="utf-8"),
            base_versions,
            source_label=str(env_path),
            strict=True,
        )
    except ValueError as exc:
        return [str(exc)]

    if crosscheck_bash:
        errors.extend(_crosscheck_with_bash(env_path, versions_path, parsed))

    codename = parsed.get("DEVICE_CODENAME", "")
    if codename != dir_name:
        errors.append(f"{env_path}: DEVICE_CODENAME={codename!r} must match directory name {dir_name!r}")

    if not parsed.get("DEVICE_NAME", "").strip():
        errors.append(f"{env_path}: DEVICE_NAME must be non-empty")

    backend = parsed.get("KERNEL_BACKEND", "")
    if backend not in SUPPORTED_KERNEL_BACKENDS:
        errors.append(
            f"{env_path}: unsupported KERNEL_BACKEND={backend!r} "
            f"(expected one of {sorted(SUPPORTED_KERNEL_BACKENDS)})"
        )

    boot_hdr = parsed.get("BOOT_HEADER_VERSION", "4")
    if boot_hdr not in ("2", "3", "4"):
        errors.append(f"{env_path}: unsupported BOOT_HEADER_VERSION={boot_hdr!r} (expected 2, 3, or 4)")
    boot_hdr_int = int(boot_hdr) if boot_hdr in ("2", "3", "4") else 4

    usb_vid = parsed.get("USB_VENDOR_ID", "18d1")
    if not HEX4_RE.fullmatch(usb_vid):
        errors.append(f"{env_path}: USB_VENDOR_ID={usb_vid!r} must be a 4-digit hex USB vendor ID")

    unlock_method = parsed.get("DEVICE_UNLOCK_METHOD", "standard-fastboot")
    if unlock_method not in SUPPORTED_UNLOCK_METHODS:
        errors.append(
            f"{env_path}: unsupported DEVICE_UNLOCK_METHOD={unlock_method!r} "
            f"(expected one of {sorted(SUPPORTED_UNLOCK_METHODS)})"
        )

    bootctrl_backend = parsed.get("BOOTCTRL_BACKEND", "none")
    if bootctrl_backend not in SUPPORTED_BOOTCTRL_BACKENDS:
        errors.append(
            f"{env_path}: unsupported BOOTCTRL_BACKEND={bootctrl_backend!r} "
            f"(expected one of {sorted(SUPPORTED_BOOTCTRL_BACKENDS)})"
        )

    ver_status = parsed.get("DEVICE_VERIFICATION_STATUS", "experimental")
    if ver_status not in SUPPORTED_VERIFICATION_STATUSES:
        errors.append(
            f"{env_path}: unsupported DEVICE_VERIFICATION_STATUS={ver_status!r} "
            f"(expected 'experimental' or 'verified')"
        )

    is_ab_raw = parsed.get("IS_AB_DEVICE", "1")
    if is_ab_raw not in ("0", "1"):
        errors.append(f"{env_path}: IS_AB_DEVICE={is_ab_raw!r} must be '0' or '1'")
    is_ab = is_ab_raw != "0"

    vramdisk_mode = parsed.get("VENDOR_RAMDISK_MODE", "split")
    if vramdisk_mode not in ("split", "single-platform"):
        errors.append(
            f"{env_path}: unsupported VENDOR_RAMDISK_MODE={vramdisk_mode!r} (expected 'split' or 'single-platform')"
        )
    has_vendor_boot = parsed.get("HAS_VENDOR_BOOT", "1" if boot_hdr_int >= 3 else "0")
    if vramdisk_mode == "single-platform":
        if boot_hdr_int != 4:
            errors.append(
                f"{env_path}: VENDOR_RAMDISK_MODE='single-platform' requires BOOT_HEADER_VERSION='4'"
            )
        if has_vendor_boot != "1":
            errors.append(
                f"{env_path}: VENDOR_RAMDISK_MODE='single-platform' requires HAS_VENDOR_BOOT='1'"
            )
        if parsed.get("HAS_VENDOR_KERNEL_BOOT", "0") == "1":
            errors.append(
                f"{env_path}: VENDOR_RAMDISK_MODE='single-platform' is incompatible with HAS_VENDOR_KERNEL_BOOT='1'"
            )

    allow_raw = parsed.get("BOOTCTRL_ALLOW_BOOTLOADERS", "")
    allowed_bootloaders = [item.strip() for item in allow_raw.split(",") if item.strip()]
    expected_commit = _expected_kernel_commit(backend, parsed)

    hw_ver_path = device_dir / "hardware-verification.json"
    if ver_status == "verified":
        if not hw_ver_path.is_file():
            errors.append(
                f"{env_path}: DEVICE_VERIFICATION_STATUS='verified' is blocked by the hardware-verification gate: "
                f"missing {hw_ver_path.name}. Devices cannot leave experimental on the website until tested on real hardware."
            )
        else:
            try:
                record = json.loads(hw_ver_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"{hw_ver_path}: invalid JSON: {exc}")
            else:
                errors.extend(
                    validate_hardware_verification_record(
                        record,
                        codename=codename or dir_name,
                        kernel_backend=backend,
                        expected_kernel_commit=expected_commit,
                        boot_header_version=boot_hdr_int,
                        bootctrl_backend=bootctrl_backend,
                        allowed_bootloaders=allowed_bootloaders,
                        is_ab=is_ab,
                        source_label=str(hw_ver_path),
                    )
                )
    elif hw_ver_path.is_file():
        # If an experimental device includes a draft verification file, reject invalid JSON or premature true claim.
        try:
            record = json.loads(hw_ver_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{hw_ver_path}: invalid JSON: {exc}")
        else:
            if isinstance(record, dict) and record.get("verified_on_real_hardware") is True:
                errors.append(
                    f"{hw_ver_path}: verified_on_real_hardware is true while "
                    f"{env_path} still declares DEVICE_VERIFICATION_STATUS={ver_status!r}"
                )

    return errors


def validate_docs_device_tables(repo_root: pathlib.Path, statuses: dict[str, str]) -> list[str]:
    """Ensure README.md and docs-site overview never label an experimental device as Verified."""
    errors: list[str] = []
    targets = (
        repo_root / "README.md",
        repo_root / "docs-site" / "src" / "content" / "docs" / "getting-started" / "overview.mdx",
    )
    for doc_path in targets:
        if not doc_path.is_file():
            continue
        for line_no, line in enumerate(doc_path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) < 4:
                continue
            codename_cell = cells[1].strip("` ")
            status_cell = cells[3].lower()
            if codename_cell not in statuses:
                continue
            expected_status = statuses[codename_cell]
            claims_verified = "verified" in status_cell and "experimental" not in status_cell and "awaiting" not in status_cell
            if expected_status != "verified" and claims_verified:
                errors.append(
                    f"{doc_path}:{line_no}: device '{codename_cell}' is {expected_status!r} in devices/{codename_cell}/device.env "
                    f"but table claims {cells[3]!r}"
                )
            elif expected_status == "verified" and not claims_verified:
                errors.append(
                    f"{doc_path}:{line_no}: device '{codename_cell}' is 'verified' in devices/{codename_cell}/device.env "
                    f"but table lists {cells[3]!r}"
                )
    return errors


def validate_repo_devices(repo_root: pathlib.Path) -> tuple[list[str], list[tuple[str, str]]]:
    """Validate all devices/*/device.env profiles and docs status tables under repo_root."""
    versions_path = repo_root / "kernel" / "VERSIONS.env"
    devices_dir = repo_root / "devices"
    if not versions_path.is_file():
        return [f"missing {versions_path}"], []
    if not devices_dir.is_dir():
        return [f"missing {devices_dir}"], []

    try:
        base_versions = parse_env_file(
            versions_path.read_text(encoding="utf-8"),
            source_label=str(versions_path),
            strict=True,
        )
    except ValueError as exc:
        return [str(exc)], []

    all_errors: list[str] = []
    summary: list[tuple[str, str]] = []
    device_dirs = sorted(p for p in devices_dir.iterdir() if p.is_dir())
    if not device_dirs:
        return [f"no device profiles found under {devices_dir}"], []

    for ddir in device_dirs:
        errs = validate_device_profile_dir(ddir, base_versions, versions_path=versions_path, crosscheck_bash=True)
        all_errors.extend(errs)
        env_path = ddir / "device.env"
        if env_path.is_file():
            try:
                parsed = parse_env_file(
                    env_path.read_text(encoding="utf-8"),
                    base_versions,
                    source_label=str(env_path),
                    strict=True,
                )
                summary.append((ddir.name, parsed.get("DEVICE_VERIFICATION_STATUS", "experimental")))
            except ValueError:
                summary.append((ddir.name, "<parse-error>"))

    all_errors.extend(validate_docs_device_tables(repo_root, dict(summary)))
    return all_errors, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate device profiles and enforce the real-hardware verification gate."
    )
    parser.add_argument(
        "--repo-root",
        type=pathlib.Path,
        default=pathlib.Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of tools/)",
    )
    args = parser.parse_args(argv)
    errors, summary = validate_repo_devices(args.repo_root)
    for codename, status in summary:
        print(f"  device profile {codename:12s}: verification_status={status}")
    if errors:
        print("ERROR: device profile / hardware-verification gate failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(f"Verified {len(summary)} device profile(s) against hardware-verification gate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
