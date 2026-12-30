#!/usr/bin/env python3
"""Validate devices/<codename>/device.env profiles and enforce the hardware-verification gate.

Policy enforced fail-closed in CI (ci.yml, web.yml, docs.yml) and before web installer builds:
  - Every devices/<codename>/device.env must conform to a strict declarative KEY="VALUE"
    grammar (no `export`, command substitution, arbitrary shell code, or duplicate keys)
    and must resolve identically under Bash sourcing.
  - Every device profile defaults to `DEVICE_VERIFICATION_STATUS="experimental"`.
  - A device CANNOT be promoted to `DEVICE_VERIFICATION_STATUS="verified"` (which moves it
    out of experimental on the website, docs, and default CI/release matrices) until real-hardware
    testing is recorded in `devices/<codename>/hardware-verification.json` binding the exact
    tested kernel backend, pinned kernel commit, A/B slot layout, boot header & partition layout,
    bootctrl backend, tested bootloader versions, fastboot product allowlist, and required checks.
  - `SUPPORTED_DISTROS` (default "debian") declares which OS images a profile builds (registered
    centrally in `rootfs/distros.json`). The top-level record attests the default OS (Debian);
    every non-default distro `<name>` has its own `<DISTRO>_VERIFICATION_STATUS` (default
    "experimental") and can only be "verified" with a separate real-hardware attestation under
    `distros.<name>`, which binds the same kernel, partition layout, bootctrl and bootloader
    fields as the top-level Debian record.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any

_TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(_TOOLS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR.parent))

from tools import distros as distro_registry  # noqa: E402

SUPPORTED_KERNEL_BACKENDS = frozenset({"grapheneos-6.1", "grapheneos-6.18", "mainline"})
SUPPORTED_VERIFICATION_STATUSES = frozenset({"experimental", "verified"})
SUPPORTED_BOOTCTRL_BACKENDS = frozenset({"none", "devinfo", "gpt-ab", "bcb"})
DEFAULT_DISTRO = distro_registry.DEFAULT_DISTRO
KNOWN_DISTROS = distro_registry.KNOWN_DISTROS
NON_DEFAULT_DISTROS = distro_registry.NON_DEFAULT_DISTROS
DEFAULT_SUPPORTED_DISTROS = DEFAULT_DISTRO
CORE_HARDWARE_CHECKS = (
    "bootloader_unlocked",
    "stage1_initramfs_boot",
    "debian_cold_boot_ssh",
    "networking_verified",
    "usb_recovery_console",
    "docker_verified",
)
# Same bar as CORE_HARDWARE_CHECKS, with the OS-neutral name for the cold-boot check.
NON_DEFAULT_CORE_HARDWARE_CHECKS = tuple(
    "os_cold_boot_ssh" if chk == "debian_cold_boot_ssh" else chk for chk in CORE_HARDWARE_CHECKS
)
ARCH_CORE_HARDWARE_CHECKS = NON_DEFAULT_CORE_HARDWARE_CHECKS
# Pre-gate shipped profiles promoted before Stage 7 attestation fields were added.
# Only these specific unrecorded historical checks may remain `false` until confirmed live;
# never add new devices here (all newly promoted devices must pass every applicable Stage 7 check).
PRE_GATE_GRANDFATHERED_CHECKS: dict[str, frozenset[str]] = {
    "rango": frozenset({"same_slot_ota_verified", "webusb_install_verified"}),
}
DOCS_VERIFIED_STATUS_LABELS = frozenset({"verified", "verified live"})
DOCS_EXPERIMENTAL_STATUS_LABELS = frozenset(
    {
        "profile ready",
        "experimental",
        "experimental (profile ready)",
        "unverified",
        "awaiting hardware verification",
    }
)
PLACEHOLDER_RE = re.compile(r"\b(todo|tbd|placeholder|untested|changeme|fixme)\b", re.IGNORECASE)
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
VAR_EXPAND_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)(?::-([^}]*))?\}")
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
DISALLOWED_SHELL_EXPR_RE = re.compile(r"\$(?!\{[A-Z][A-Z0-9_]*(?::-[^}$]*)?\})|`")
DISALLOWED_DQUOTE_ESCAPE_RE = re.compile(r'\\[\\"$`\n]|\\$')
UNQUOTED_VALUE_RE = re.compile(r"^(?:[A-Za-z0-9_./:+,-]|\$\{[A-Z][A-Z0-9_]*(?::-[A-Za-z0-9_./:+,-]*)?\})*$")
# Fields read literally (without shell variable expansion) by tools/flash.py, tools/update-firmware.py, or gate policy.
DISTRO_VERIFICATION_ENV_VARS = tuple(
    distro_registry.verification_env_var(d) for d in NON_DEFAULT_DISTROS
)
LITERAL_FLAG_KEYS = frozenset(
    {
        "DEVICE_CODENAME",
        "DEVICE_ARCH",
        "DEVICE_SOC",
        "KERNEL_BACKEND",
        "BOOTCTRL_BACKEND",
        "AVB_HASH_FOOTER",
        "BOOT_HEADER_VERSION",
        "HAS_INIT_BOOT",
        "HAS_VENDOR_BOOT",
        "HAS_VENDOR_KERNEL_BOOT",
        "HAS_DTBO",
        "IS_AB_DEVICE",
        "BOOTCTRL_ALLOW_SLOT_SWITCH",
        "DEVICE_VERIFICATION_STATUS",
        "FASTBOOT_PRODUCTS",
        "REQUIRED_DTB_SYMBOLS",
        "SUPPORTED_DISTROS",
        *DISTRO_VERIFICATION_ENV_VARS,
        "EXTRA_DTB_FILES",
        "PANEL_DTBS",
    }
)
FASTBOOT_PRODUCT_TOKEN_RE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")
DTB_SYMBOL_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
DTB_LIST_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+/=:,-]*$")
# Same path rules as parsePanelVariants() in web/scripts/sync-devices.mjs.
PANEL_DTB_TOKEN_RE = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9_-]{0,31})=(?P<dtb>(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_+.-]+\.dtb)$"
)
ABL_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DEVICES_JSON_RE = re.compile(r"""^DEVICES_JSON='(\[[^\n']*\])'(?:\s+#.*)?$""")
WORKFLOW_DISPATCH_IF_RE = re.compile(r"""==\s*["']?workflow_dispatch\b""")

BASH_CROSSCHECK_KEYS = (
    "DEVICE_CODENAME",
    "DEVICE_NAME",
    "DEVICE_ARCH",
    "DEVICE_SOC",
    "FASTBOOT_PRODUCTS",
    "KERNEL_BACKEND",
    "BOOT_HEADER_VERSION",
    "HAS_INIT_BOOT",
    "HAS_VENDOR_BOOT",
    "HAS_VENDOR_KERNEL_BOOT",
    "HAS_DTBO",
    "AVB_HASH_FOOTER",
    "REQUIRED_DTB_SYMBOLS",
    "IS_AB_DEVICE",
    "DEVICE_VERIFICATION_STATUS",
    "BOOTCTRL_BACKEND",
    "BOOTCTRL_ALLOW_BOOTLOADERS",
    "BOOTCTRL_ALLOW_ABL_SHA256",
    "BOOTCTRL_ALLOW_XBL_SHA256",
    "BOOTCTRL_ALLOW_SLOT_SWITCH",
    "DEVICE_KERNEL_COMMIT",
    "SUPPORTED_DISTROS",
    *DISTRO_VERIFICATION_ENV_VARS,
    "EXTRA_DTB_FILES",
    "PANEL_DTBS",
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


def _literal_flag_keys(registry: distro_registry.DistroRegistry | None = None) -> frozenset[str]:
    if registry is None:
        return LITERAL_FLAG_KEYS
    return LITERAL_FLAG_KEYS | frozenset(registry.verification_env_var(d) for d in registry.non_default_distros)


def _bash_crosscheck_keys(registry: distro_registry.DistroRegistry | None = None) -> tuple[str, ...]:
    if registry is None:
        return BASH_CROSSCHECK_KEYS
    extra = tuple(
        v
        for v in (registry.verification_env_var(d) for d in registry.non_default_distros)
        if v not in BASH_CROSSCHECK_KEYS
    )
    return BASH_CROSSCHECK_KEYS + extra


def parse_env_file(
    text: str,
    base_scope: dict[str, str] | None = None,
    *,
    source_label: str = "<env>",
    strict: bool = True,
    registry: distro_registry.DistroRegistry | None = None,
) -> dict[str, str]:
    """Parse strict declarative shell KEY="VALUE" files (matching web/scripts/sync-devices.mjs).

    Rejects `export`, duplicate key assignments, command substitution (`$(...)` / backticks),
    unclosed quotes, trailing non-comment syntax, and non-assignment executable lines so
    validators and Bash sourcing always agree on every resolved value.
    """
    literal_keys = _literal_flag_keys(registry)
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
                    trailing = val[close + 1 :]
                    val = val[:close]
                    closed = True
                    break
                if idx >= len(lines):
                    break
                val += "\n" + lines[idx]
                idx += 1
            if not closed:
                raise ValueError(f"{source_label}:{line_no}: unterminated double-quoted string for {key!r}")
            trailing_stripped = trailing.strip(" \t")
            if trailing_stripped and not (trailing[:1] in (" ", "\t") and trailing_stripped.startswith("#")):
                raise ValueError(
                    f"{source_label}:{line_no}: unexpected trailing text after quoted value for {key!r}: {trailing_stripped!r}"
                )
            if DISALLOWED_SHELL_EXPR_RE.search(val) or DISALLOWED_DQUOTE_ESCAPE_RE.search(val):
                raise ValueError(
                    f"{source_label}:{line_no}: disallowed shell expansion/escape in {key!r}; "
                    "use only ${VAR} or ${VAR:-default}"
                )
            if strict and key in literal_keys and "${" in val:
                raise ValueError(
                    f"{source_label}:{line_no}: {key} must be a literal value (no ${{VAR}} expansion; tools/flash.py reads it literally)"
                )
            vars_map[key] = _expand_vars(val, vars_map)
        elif rest.startswith("'"):
            val = rest[1:]
            closed = False
            trailing = ""
            while True:
                close = val.find("'")
                if close >= 0:
                    trailing = val[close + 1 :]
                    val = val[:close]
                    closed = True
                    break
                if idx >= len(lines):
                    break
                val += "\n" + lines[idx]
                idx += 1
            if not closed:
                raise ValueError(f"{source_label}:{line_no}: unterminated single-quoted string for {key!r}")
            trailing_stripped = trailing.strip(" \t")
            if trailing_stripped and not (trailing[:1] in (" ", "\t") and trailing_stripped.startswith("#")):
                raise ValueError(
                    f"{source_label}:{line_no}: unexpected trailing text after quoted value for {key!r}: {trailing_stripped!r}"
                )
            vars_map[key] = val
        else:
            if strict:
                # Use ASCII space/tab matching Bash blank tokenization so Unicode whitespace
                # (e.g. trailing NBSP U+00A0) is never silently stripped before validation.
                if rest[:1] in (" ", "\t"):
                    rest_lstrip = rest.lstrip(" \t")
                    if rest_lstrip and not rest_lstrip.startswith("#"):
                        raise ValueError(
                            f"{source_label}:{line_no}: disallowed whitespace after '=' in {key!r}: {rest!r} "
                            "(Bash executes tokens after leading whitespace)"
                        )
                    val_raw = ""
                else:
                    val_raw = re.split(r"[ \t]+#", rest, maxsplit=1)[0].rstrip(" \t")
                if not UNQUOTED_VALUE_RE.fullmatch(val_raw):
                    raise ValueError(
                        f"{source_label}:{line_no}: disallowed unquoted syntax in {key!r}: {val_raw!r} "
                        "(quote values containing spaces or special characters)"
                    )
                if key in literal_keys and "${" in val_raw:
                    raise ValueError(
                        f"{source_label}:{line_no}: {key} must be a literal value (no ${{VAR}} expansion; tools/flash.py reads it literally)"
                    )
            else:
                comment = rest.find("#")
                if comment >= 0:
                    rest = rest[:comment]
                val_raw = rest.strip()
            vars_map[key] = _expand_vars(val_raw, vars_map)
    return vars_map


def parse_fastboot_products(raw: str | None, codename: str) -> list[str]:
    """Parse FASTBOOT_PRODUCTS with exact-case deduplication and codename first."""
    if not FASTBOOT_PRODUCT_TOKEN_RE.fullmatch(codename):
        raise ValueError(f"invalid codename token: {codename!r}")
    tokens: list[str] = []
    if raw is not None and raw.strip():
        for tok in re.split(r"[\s,]+", raw.strip()):
            if not tok:
                continue
            if not FASTBOOT_PRODUCT_TOKEN_RE.fullmatch(tok):
                raise ValueError(f"invalid FASTBOOT_PRODUCTS token: {tok!r}")
            tokens.append(tok)
    result: list[str] = []
    seen: set[str] = set()
    for tok in [codename, *tokens]:
        if tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result


def parse_supported_distros(
    raw: str | None,
    *,
    known_distros: frozenset[str] | None = None,
    default_distro: str = DEFAULT_DISTRO,
) -> list[str]:
    """Parse SUPPORTED_DISTROS (unset means default OS only); reject empty, unknown, or repeated tokens."""
    allowed = KNOWN_DISTROS if known_distros is None else known_distros
    text = default_distro if raw is None else raw
    # Same splitting as Bash's default IFS, so commas and Unicode whitespace fail closed.
    tokens = [tok for tok in re.split(r"[ \t\n]+", text) if tok]
    if not tokens:
        raise ValueError(f"SUPPORTED_DISTROS must list at least one distro (omit it for {default_distro} only)")
    for tok in tokens:
        if tok not in allowed:
            raise ValueError(
                f"unsupported SUPPORTED_DISTROS token: {tok!r} "
                f"(expected space-separated tokens from {sorted(allowed)})"
            )
    if len(set(tokens)) != len(tokens):
        raise ValueError(f"SUPPORTED_DISTROS lists a distro more than once: {text!r}")
    if tokens[0] != default_distro:
        raise ValueError(
            f"SUPPORTED_DISTROS must list {default_distro!r} first as the default OS (got {text!r})"
        )
    return tokens


def validate_panel_dtbs(raw: str, declared_dtbs: set[str]) -> list[str]:
    """Check PANEL_DTBS (`<name>=<dtb> ...`): unique names, and only DTBs that kernel/build.sh builds."""
    errors: list[str] = []
    seen: set[str] = set()
    for tok in re.split(r"[ \t\n]+", raw.strip(" \t\n")):
        if not tok:
            continue
        m = PANEL_DTB_TOKEN_RE.fullmatch(tok)
        if not m or ".." in tok:
            errors.append(f"invalid PANEL_DTBS token: {tok!r} (expected <name>=<path>.dtb)")
            continue
        if m["name"] in seen:
            errors.append(f"duplicate PANEL_DTBS panel name: {m['name']!r}")
        seen.add(m["name"])
        if m["dtb"] not in declared_dtbs:
            errors.append(f"PANEL_DTBS entry {tok!r} is not declared in DTB_FILES or EXTRA_DTB_FILES")
    return errors


def _crosscheck_with_bash(
    env_path: pathlib.Path,
    versions_path: pathlib.Path | None,
    parsed: dict[str, str],
    *,
    registry: distro_registry.DistroRegistry | None = None,
) -> list[str]:
    """Verify that Bash sourcing resolves safety-critical keys identically to parse_env_file()."""
    if os.name != "posix":
        # Windows hosts may resolve System32\bash.exe (WSL launcher) which rejects Windows drive paths.
        # Bash crosscheck runs unconditionally on POSIX (Linux / WSL2 / macOS / GitHub Actions CI).
        return []
    bash_bin = shutil.which("bash")
    if not bash_bin:
        return [f"{env_path}: bash executable not found for crosscheck"]

    keys_arg = " ".join(_bash_crosscheck_keys(registry))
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
        [
            bash_bin,
            "-c",
            script,
            "_",
            versions_path.as_posix() if versions_path else "",
            env_path.as_posix(),
        ],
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


def _require_iso_date(obj: dict[str, Any], field: str, label: str, errors: list[str]) -> None:
    date_str = _require_nonempty_string(obj, field, label, errors)
    if not date_str:
        return
    m = DATE_RE.match(date_str)
    if not m:
        errors.append(f"{label}: {field} must be ISO YYYY-MM-DD (got {date_str!r})")
        return
    try:
        dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError as exc:
        errors.append(f"{label}: invalid {field} {date_str!r}: {exc}")


def _require_bool_match(obj: dict[str, Any], field: str, expected: bool, label: str, errors: list[str]) -> None:
    val = obj.get(field)
    if type(val) is not bool:
        errors.append(f"{label}: '{field}' must be a boolean (got {val!r})")
    elif val != expected:
        errors.append(f"{label}: {field}={val!r} does not match device.env ({expected!r})")


def _expected_kernel_commit(kernel_backend: str, parsed: dict[str, str]) -> str:
    if kernel_backend == "grapheneos-6.1":
        return parsed.get("GRAPHENEOS_KERNEL_6_1_COMMIT", "").strip()
    if kernel_backend == "grapheneos-6.18":
        return parsed.get("GRAPHENEOS_KERNEL_6_18_COMMIT", "").strip()
    return (parsed.get("DEVICE_KERNEL_COMMIT") or parsed.get("MAINLINE_KERNEL_COMMIT") or "").strip()


def _validate_build_binding(
    record: dict[str, Any],
    source_label: str,
    errors: list[str],
    *,
    fastboot_products: list[str],
    kernel_backend: str,
    expected_kernel_commit: str,
    boot_header_version: int,
    has_init_boot: bool,
    has_vendor_boot: bool,
    has_vendor_kernel_boot: bool,
    has_dtbo: bool,
    avb_hash_footer: bool,
    bootctrl_backend: str,
    bootctrl_allow_slot_switch: bool,
    is_ab: bool,
) -> list[str]:
    """Check that an attestation (Debian or Arch) is for this exact build; return its bootloader versions."""
    rec_backend = _require_nonempty_string(record, "kernel_backend", source_label, errors)
    if rec_backend and rec_backend != kernel_backend:
        errors.append(
            f"{source_label}: kernel_backend {rec_backend!r} does not match device.env KERNEL_BACKEND={kernel_backend!r}"
        )

    rec_commit = _require_nonempty_string(record, "kernel_commit", source_label, errors)
    if not expected_kernel_commit:
        errors.append(
            f"{source_label}: pinned kernel commit missing in kernel/VERSIONS.env or device.env "
            f"for KERNEL_BACKEND={kernel_backend!r}"
        )
    elif rec_commit and rec_commit.lower() != expected_kernel_commit.lower():
        errors.append(
            f"{source_label}: kernel_commit {rec_commit!r} does not match pinned commit {expected_kernel_commit!r}"
        )

    _require_bool_match(record, "is_ab_device", is_ab, source_label, errors)

    rec_hdr = record.get("boot_header_version")
    if type(rec_hdr) is not int or rec_hdr != boot_header_version:
        errors.append(
            f"{source_label}: boot_header_version {rec_hdr!r} must match device.env BOOT_HEADER_VERSION={boot_header_version}"
        )

    _require_bool_match(record, "has_init_boot", has_init_boot, source_label, errors)
    _require_bool_match(record, "has_vendor_boot", has_vendor_boot, source_label, errors)
    _require_bool_match(record, "has_vendor_kernel_boot", has_vendor_kernel_boot, source_label, errors)
    _require_bool_match(record, "has_dtbo", has_dtbo, source_label, errors)
    _require_bool_match(record, "avb_hash_footer", avb_hash_footer, source_label, errors)

    rec_bootctrl = _require_nonempty_string(record, "bootctrl_backend", source_label, errors)
    if rec_bootctrl and rec_bootctrl != bootctrl_backend:
        errors.append(
            f"{source_label}: bootctrl_backend {rec_bootctrl!r} does not match device.env BOOTCTRL_BACKEND={bootctrl_backend!r}"
        )
    _require_bool_match(
        record, "bootctrl_allow_slot_switch", bootctrl_allow_slot_switch, source_label, errors
    )

    fb_prod = _require_nonempty_string(record, "fastboot_product", source_label, errors)
    if fb_prod and fb_prod not in fastboot_products:
        errors.append(
            f"{source_label}: fastboot_product {fb_prod!r} must be in FASTBOOT_PRODUCTS allowlist {fastboot_products!r}"
        )

    bl_versions_raw = record.get("bootloader_versions")
    tested_bootloaders: list[str] = []
    if not isinstance(bl_versions_raw, list) or not bl_versions_raw:
        errors.append(
            f"{source_label}: bootloader_versions must be a non-empty JSON array of tested bootloader version strings"
        )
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
    return tested_bootloaders


def validate_hardware_verification_record(
    record: Any,
    *,
    codename: str,
    fastboot_products: list[str],
    kernel_backend: str,
    expected_kernel_commit: str,
    boot_header_version: int,
    has_init_boot: bool,
    has_vendor_boot: bool,
    has_vendor_kernel_boot: bool,
    has_dtbo: bool,
    avb_hash_footer: bool,
    bootctrl_backend: str,
    bootctrl_allow_slot_switch: bool,
    allowed_bootloaders: list[str],
    is_ab: bool,
    source_label: str,
    allowed_abl_sha256: list[str] | None = None,
    allowed_xbl_sha256: list[str] | None = None,
) -> list[str]:
    """Validate a parsed hardware-verification.json dict against strict promotion rules."""
    errors: list[str] = []
    if not isinstance(record, dict):
        return [f"{source_label}: root value must be a JSON object"]

    schema_version = record.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        errors.append(f"{source_label}: schema_version must be integer 1 (got {schema_version!r})")

    rec_dev_raw = record.get("device")
    if not isinstance(rec_dev_raw, str) or rec_dev_raw.strip() != codename:
        errors.append(f"{source_label}: device {rec_dev_raw!r} must be a string matching codename {codename!r}")

    if record.get("verified_on_real_hardware") is not True:
        errors.append(f"{source_label}: verified_on_real_hardware must be boolean true")

    _require_iso_date(record, "verified_date", source_label, errors)
    _require_nonempty_string(record, "verified_by", source_label, errors)
    _require_nonempty_string(record, "hardware_units", source_label, errors)
    _require_nonempty_string(record, "kernel_release", source_label, errors)
    _require_nonempty_string(record, "notes", source_label, errors)

    tested_bootloaders = _validate_build_binding(
        record,
        source_label,
        errors,
        fastboot_products=fastboot_products,
        kernel_backend=kernel_backend,
        expected_kernel_commit=expected_kernel_commit,
        boot_header_version=boot_header_version,
        has_init_boot=has_init_boot,
        has_vendor_boot=has_vendor_boot,
        has_vendor_kernel_boot=has_vendor_kernel_boot,
        has_dtbo=has_dtbo,
        avb_hash_footer=avb_hash_footer,
        bootctrl_backend=bootctrl_backend,
        bootctrl_allow_slot_switch=bootctrl_allow_slot_switch,
        is_ab=is_ab,
    )

    checks = record.get("required_checks")
    if not isinstance(checks, dict):
        errors.append(f"{source_label}: required_checks must be a JSON object")
    else:
        for chk in CORE_HARDWARE_CHECKS:
            if checks.get(chk) is not True:
                errors.append(
                    f"{source_label}: required_checks.{chk} must be boolean true (got {checks.get(chk)!r})"
                )
        ab_chk = checks.get("ab_bootctrl_verified")
        if bootctrl_backend != "none":
            if ab_chk is not True:
                errors.append(
                    f"{source_label}: required_checks.ab_bootctrl_verified must be boolean true "
                    f"when BOOTCTRL_BACKEND={bootctrl_backend!r} (got {ab_chk!r})"
                )
        else:
            if ab_chk is not False:
                errors.append(
                    f"{source_label}: required_checks.ab_bootctrl_verified must be boolean false "
                    f"when BOOTCTRL_BACKEND='none' (got {ab_chk!r})"
                )

        grandfathered = PRE_GATE_GRANDFATHERED_CHECKS.get(codename, frozenset())

        def _check_stage7_bool(chk_name: str, required_active: bool, context_desc: str) -> None:
            val = checks.get(chk_name)
            if type(val) is not bool:
                errors.append(
                    f"{source_label}: required_checks.{chk_name} must be a boolean (got {val!r})"
                )
                return
            if required_active:
                if val is not True and chk_name not in grandfathered:
                    errors.append(
                        f"{source_label}: required_checks.{chk_name} must be boolean true {context_desc} (got {val!r})"
                    )
            else:
                if val is not False:
                    errors.append(
                        f"{source_label}: required_checks.{chk_name} must be boolean false {context_desc} (got {val!r})"
                    )

        _check_stage7_bool("same_slot_ota_verified", True, "for all verified devices")
        _check_stage7_bool(
            "webusb_install_verified",
            is_ab,
            "for A/B devices (WebUSB)" if is_ab else "for CLI-only non-A/B devices",
        )
        _check_stage7_bool(
            "cross_slot_ota_verified",
            bootctrl_allow_slot_switch,
            "when BOOTCTRL_ALLOW_SLOT_SWITCH is enabled (including by default)"
            if bootctrl_allow_slot_switch
            else "when cross-slot OTA switching is disabled",
        )

    errors.extend(
        _validate_boot_chain_hashes(
            record,
            codename=codename,
            is_ab=is_ab,
            bootctrl_backend=bootctrl_backend,
            allowed_abl_sha256=allowed_abl_sha256,
            allowed_xbl_sha256=allowed_xbl_sha256,
            source_label=source_label,
        )
    )

    if is_ab:
        if bootctrl_backend != "none":
            if not allowed_bootloaders:
                errors.append(
                    f"{source_label}: verified device '{codename}' with BOOTCTRL_BACKEND={bootctrl_backend!r} "
                    "must pin at least one tested bootloader in BOOTCTRL_ALLOW_BOOTLOADERS"
                )
            if allowed_bootloaders and tested_bootloaders:
                allowed_set = set(allowed_bootloaders)
                tested_set = set(tested_bootloaders)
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
            if allowed_bootloaders:
                errors.append(
                    f"{source_label}: device '{codename}' uses BOOTCTRL_BACKEND='none' "
                    "so BOOTCTRL_ALLOW_BOOTLOADERS must be empty"
                )
    else:
        if bootctrl_backend != "none":
            errors.append(
                f"{source_label}: non-A/B device '{codename}' must use BOOTCTRL_BACKEND='none' (got {bootctrl_backend!r})"
            )
        if allowed_bootloaders:
            errors.append(
                f"{source_label}: non-A/B device '{codename}' must keep BOOTCTRL_ALLOW_BOOTLOADERS empty"
            )

    return errors


def _validate_boot_chain_hashes(
    record: dict[str, Any],
    *,
    codename: str,
    is_ab: bool,
    bootctrl_backend: str,
    allowed_abl_sha256: list[str] | None,
    allowed_xbl_sha256: list[str] | None,
    source_label: str,
) -> list[str]:
    """Validate paired ordered ABL/XBL SHA-256 allowlists against a hardware attestation."""
    errors: list[str] = []
    abl_hashes_env = list(allowed_abl_sha256 or [])
    for idx, h in enumerate(abl_hashes_env):
        if not ABL_SHA256_RE.fullmatch(h):
            errors.append(
                f"{source_label}: BOOTCTRL_ALLOW_ABL_SHA256[{idx}] must be a 64-char lowercase hex SHA-256 (got {h!r})"
            )

    xbl_hashes_env = list(allowed_xbl_sha256 or [])
    for idx, h in enumerate(xbl_hashes_env):
        if not ABL_SHA256_RE.fullmatch(h):
            errors.append(
                f"{source_label}: BOOTCTRL_ALLOW_XBL_SHA256[{idx}] must be a 64-char lowercase hex SHA-256 (got {h!r})"
            )

    tested_abl_hashes: list[str] = []
    if "abl_sha256" in record:
        abl_hashes_raw = record["abl_sha256"]
        if not isinstance(abl_hashes_raw, list):
            errors.append(f"{source_label}: abl_sha256 must be a JSON array of 64-char lowercase hex SHA-256 strings")
        else:
            for idx, item in enumerate(abl_hashes_raw):
                if not isinstance(item, str) or not ABL_SHA256_RE.fullmatch(item.strip()):
                    errors.append(
                        f"{source_label}: abl_sha256[{idx}] must be a 64-char lowercase hex SHA-256 (got {item!r})"
                    )
                else:
                    tested_abl_hashes.append(item.strip())

    tested_xbl_hashes: list[str] = []
    if "xbl_sha256" in record:
        xbl_hashes_raw = record["xbl_sha256"]
        if not isinstance(xbl_hashes_raw, list):
            errors.append(f"{source_label}: xbl_sha256 must be a JSON array of 64-char lowercase hex SHA-256 strings")
        else:
            for idx, item in enumerate(xbl_hashes_raw):
                if not isinstance(item, str) or not ABL_SHA256_RE.fullmatch(item.strip()):
                    errors.append(
                        f"{source_label}: xbl_sha256[{idx}] must be a 64-char lowercase hex SHA-256 (got {item!r})"
                    )
                else:
                    tested_xbl_hashes.append(item.strip())

    if is_ab:
        if bootctrl_backend != "none":
            if abl_hashes_env or tested_abl_hashes or xbl_hashes_env or tested_xbl_hashes:
                if abl_hashes_env != tested_abl_hashes:
                    errors.append(
                        f"{source_label}: BOOTCTRL_ALLOW_ABL_SHA256 must exactly match hardware-tested abl_sha256 in order"
                    )
                if xbl_hashes_env != tested_xbl_hashes:
                    errors.append(
                        f"{source_label}: BOOTCTRL_ALLOW_XBL_SHA256 must exactly match hardware-tested xbl_sha256 in order"
                    )
                if len(abl_hashes_env) != len(xbl_hashes_env):
                    errors.append(
                        f"{source_label}: BOOTCTRL_ALLOW_ABL_SHA256 and BOOTCTRL_ALLOW_XBL_SHA256 must have the same number of paired entries"
                    )
                if len(tested_abl_hashes) != len(tested_xbl_hashes):
                    errors.append(
                        f"{source_label}: abl_sha256 and xbl_sha256 must have the same number of paired entries"
                    )
        elif abl_hashes_env or tested_abl_hashes or xbl_hashes_env or tested_xbl_hashes:
            errors.append(
                f"{source_label}: device '{codename}' uses BOOTCTRL_BACKEND='none' "
                "so BOOTCTRL_ALLOW_ABL_SHA256, BOOTCTRL_ALLOW_XBL_SHA256, abl_sha256, and xbl_sha256 must be empty"
            )
    elif abl_hashes_env or tested_abl_hashes or xbl_hashes_env or tested_xbl_hashes:
        errors.append(
            f"{source_label}: non-A/B device '{codename}' must keep BOOTCTRL_ALLOW_ABL_SHA256, "
            "BOOTCTRL_ALLOW_XBL_SHA256, abl_sha256, and xbl_sha256 empty"
        )
    return errors


def _distro_attestation(record: Any, distro: str) -> Any:
    """Return the raw `distros.<distro>` value of a hardware record (None when absent or malformed)."""
    distros = record.get("distros") if isinstance(record, dict) else None
    return distros.get(distro) if isinstance(distros, dict) else None


def validate_distros_shape(
    record: Any,
    *,
    source_label: str,
    non_default_distros: tuple[str, ...] | frozenset[str] = NON_DEFAULT_DISTROS,
) -> list[str]:
    """Validate the optional top-level `distros` object, whatever the verification status is."""
    if not isinstance(record, dict) or "distros" not in record:
        return []
    distros = record["distros"]
    if not isinstance(distros, dict):
        return [f"{source_label}: distros must be a JSON object"]
    allowed = set(non_default_distros)
    allowed_desc = ", ".join(repr(d) for d in sorted(allowed)) or "(none)"
    errors = [
        f"{source_label}: distros.{name} is not supported (expected {allowed_desc}; {DEFAULT_DISTRO} uses the top-level record)"
        for name in sorted(set(distros) - allowed)
    ]
    for name in sorted(set(distros) & allowed):
        if not isinstance(distros[name], dict):
            errors.append(f"{source_label}: distros.{name} must be a JSON object")
    return errors


def validate_distro_verification_record(
    record: Any,
    *,
    distro: str,
    codename: str,
    fastboot_products: list[str],
    kernel_backend: str,
    expected_kernel_commit: str,
    boot_header_version: int,
    has_init_boot: bool,
    has_vendor_boot: bool,
    has_vendor_kernel_boot: bool,
    has_dtbo: bool,
    avb_hash_footer: bool,
    bootctrl_backend: str,
    bootctrl_allow_slot_switch: bool,
    allowed_bootloaders: list[str],
    is_ab: bool,
    source_label: str,
    allowed_abl_sha256: list[str] | None = None,
    allowed_xbl_sha256: list[str] | None = None,
    verification_var: str | None = None,
) -> list[str]:
    """Validate the `distros.<distro>` attestation required by `<DISTRO>_VERIFICATION_STATUS='verified'`.

    The rules mirror Debian's, including for non-A/B devices: they may be verified, but stay
    CLI-only (webusb_install_verified=false) with BOOTCTRL_BACKEND='none'.
    """
    if not isinstance(record, dict):
        return [f"{source_label}: root value must be a JSON object"]
    errors: list[str] = []
    # Debian may still be experimental, in which case nothing else checks whose record this is.
    schema_version = record.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        errors.append(f"{source_label}: schema_version must be integer 1 (got {schema_version!r})")
    if record.get("device") != codename:
        errors.append(f"{source_label}: device {record.get('device')!r} must match codename {codename!r}")

    env_var = verification_var or (
        distro_registry.verification_env_var(distro)
        if distro in KNOWN_DISTROS
        else f"{distro.upper().replace('-', '_')}_VERIFICATION_STATUS"
    )
    entry = _distro_attestation(record, distro)
    if not isinstance(entry, dict):
        errors.append(
            f"{source_label}: {env_var}='verified' requires a distros.{distro} attestation object"
        )
        return errors

    label = f"{source_label}: distros.{distro}"
    if entry.get("verified_on_real_hardware") is not True:
        errors.append(f"{label}: verified_on_real_hardware must be boolean true")
    _require_iso_date(entry, "verified_date", label, errors)
    for field in ("verified_by", "hardware_units", "kernel_release", "notes"):
        _require_nonempty_string(entry, field, label, errors)
    tested_bootloaders = _validate_build_binding(
        entry,
        label,
        errors,
        fastboot_products=fastboot_products,
        kernel_backend=kernel_backend,
        expected_kernel_commit=expected_kernel_commit,
        boot_header_version=boot_header_version,
        has_init_boot=has_init_boot,
        has_vendor_boot=has_vendor_boot,
        has_vendor_kernel_boot=has_vendor_kernel_boot,
        has_dtbo=has_dtbo,
        avb_hash_footer=avb_hash_footer,
        bootctrl_backend=bootctrl_backend,
        bootctrl_allow_slot_switch=bootctrl_allow_slot_switch,
        is_ab=is_ab,
    )

    expected_checks = dict.fromkeys((*NON_DEFAULT_CORE_HARDWARE_CHECKS, "same_slot_ota_verified"), True)
    expected_checks["webusb_install_verified"] = is_ab
    expected_checks["ab_bootctrl_verified"] = bootctrl_backend != "none"
    expected_checks["cross_slot_ota_verified"] = bootctrl_allow_slot_switch
    checks = entry.get("required_checks")
    if not isinstance(checks, dict):
        errors.append(f"{label}: required_checks must be a JSON object")
    else:
        for chk, expected in expected_checks.items():
            if checks.get(chk) is not expected:
                errors.append(
                    f"{label}: required_checks.{chk} must be boolean {str(expected).lower()} "
                    f"for IS_AB_DEVICE={int(is_ab)}, BOOTCTRL_BACKEND={bootctrl_backend!r}, "
                    f"slot switching {'enabled' if bootctrl_allow_slot_switch else 'disabled'} "
                    f"(got {checks.get(chk)!r})"
                )

    if bootctrl_backend == "none":
        if allowed_bootloaders:
            errors.append(f"{label}: BOOTCTRL_BACKEND='none' requires an empty BOOTCTRL_ALLOW_BOOTLOADERS")
    elif not is_ab:
        errors.append(f"{label}: non-A/B device '{codename}' must use BOOTCTRL_BACKEND='none'")
    elif set(tested_bootloaders) != set(allowed_bootloaders):
        # The allowlist is shared across OSes, so each verified distro must have been tested on all of it.
        errors.append(
            f"{label}: BOOTCTRL_ALLOW_BOOTLOADERS {sorted(allowed_bootloaders)} must exactly match "
            f"hardware-tested bootloader_versions {sorted(tested_bootloaders)}"
        )
    errors.extend(
        _validate_boot_chain_hashes(
            entry,
            codename=codename,
            is_ab=is_ab,
            bootctrl_backend=bootctrl_backend,
            allowed_abl_sha256=allowed_abl_sha256,
            allowed_xbl_sha256=allowed_xbl_sha256,
            source_label=label,
        )
    )
    return errors


def validate_arch_verification_record(record: Any, **kwargs: Any) -> list[str]:
    """Backward-compatible wrapper validating `distros.arch`."""
    return validate_distro_verification_record(record, distro="arch", **kwargs)


def validate_device_profile_dir(
    device_dir: pathlib.Path,
    base_versions: dict[str, str],
    *,
    versions_path: pathlib.Path | None = None,
    crosscheck_bash: bool = True,
    registry: distro_registry.DistroRegistry | None = None,
) -> list[str]:
    """Validate one devices/<codename>/ directory and its hardware-verification gate."""
    reg = registry or distro_registry.REGISTRY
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
            registry=reg,
        )
    except ValueError as exc:
        return [str(exc)]

    if crosscheck_bash:
        errors.extend(_crosscheck_with_bash(env_path, versions_path, parsed, registry=reg))

    codename = parsed.get("DEVICE_CODENAME", "")
    if codename != dir_name:
        errors.append(f"{env_path}: DEVICE_CODENAME={codename!r} must match directory name {dir_name!r}")
    for d in reg.non_default_distros:
        spec = reg.get(d)
        if spec.image_suffix and (codename.endswith(spec.image_suffix) or dir_name.endswith(spec.image_suffix)):
            errors.append(
                f"{env_path}: DEVICE_CODENAME={codename!r} must not end in {spec.image_suffix!r}; "
                f"that suffix marks {spec.label} images (userdata-<codename>{spec.image_suffix}.simg.zst)"
            )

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

    has_init_boot = parsed.get("HAS_INIT_BOOT", "0") == "1"
    has_vendor_boot = (
        parsed["HAS_VENDOR_BOOT"] == "1" if "HAS_VENDOR_BOOT" in parsed else boot_hdr_int >= 3
    )
    has_vendor_kernel_boot = parsed.get("HAS_VENDOR_KERNEL_BOOT", "0") == "1"
    has_dtbo = parsed["HAS_DTBO"] == "1" if "HAS_DTBO" in parsed else True
    avb_hash_footer = parsed.get("AVB_HASH_FOOTER", "0") == "1"

    for flag_name in (
        "HAS_INIT_BOOT",
        "HAS_VENDOR_BOOT",
        "HAS_VENDOR_KERNEL_BOOT",
        "HAS_DTBO",
        "AVB_HASH_FOOTER",
        "BOOTCTRL_ALLOW_SLOT_SWITCH",
    ):
        if flag_name in parsed and parsed[flag_name] not in ("0", "1"):
            errors.append(f"{env_path}: {flag_name}={parsed[flag_name]!r} must be '0' or '1'")

    bootctrl_backend = parsed.get("BOOTCTRL_BACKEND", "none")
    if bootctrl_backend not in SUPPORTED_BOOTCTRL_BACKENDS:
        errors.append(
            f"{env_path}: unsupported BOOTCTRL_BACKEND={bootctrl_backend!r} "
            f"(expected one of {sorted(SUPPORTED_BOOTCTRL_BACKENDS)})"
        )
    if bootctrl_backend == "none" and parsed.get("BOOTCTRL_ALLOW_SLOT_SWITCH") == "1":
        errors.append(
            f"{env_path}: BOOTCTRL_ALLOW_SLOT_SWITCH='1' is invalid when BOOTCTRL_BACKEND='none'"
        )
    # Mirrors rootfs/build.sh and headless_bootctrl.py: unset BOOTCTRL_ALLOW_SLOT_SWITCH defaults to enabled ("1")
    # whenever a real bootctrl backend is active.
    bootctrl_allow_slot_switch = (
        bootctrl_backend != "none" and parsed.get("BOOTCTRL_ALLOW_SLOT_SWITCH", "1") != "0"
    )

    ver_status = parsed.get("DEVICE_VERIFICATION_STATUS", "experimental")
    if ver_status not in SUPPORTED_VERIFICATION_STATUSES:
        errors.append(
            f"{env_path}: unsupported DEVICE_VERIFICATION_STATUS={ver_status!r} "
            "(expected 'experimental' or 'verified')"
        )

    try:
        supported_distros = parse_supported_distros(
            parsed.get("SUPPORTED_DISTROS"),
            known_distros=reg.known_distros,
            default_distro=reg.default_distro,
        )
    except ValueError as exc:
        errors.append(f"{env_path}: {exc}")
        supported_distros = [reg.default_distro]

    non_default_statuses: dict[str, str] = {}
    for d in reg.non_default_distros:
        env_var = reg.verification_env_var(d)
        d_status = parsed.get(env_var, "experimental")
        non_default_statuses[d] = d_status
        if d_status not in SUPPORTED_VERIFICATION_STATUSES:
            errors.append(
                f"{env_path}: unsupported {env_var}={d_status!r} (expected 'experimental' or 'verified')"
            )
        if env_var in parsed and d not in supported_distros:
            errors.append(f"{env_path}: {env_var} requires {d!r} in SUPPORTED_DISTROS")

    is_ab_raw = parsed.get("IS_AB_DEVICE", "1")
    if is_ab_raw not in ("0", "1"):
        errors.append(f"{env_path}: IS_AB_DEVICE={is_ab_raw!r} must be '0' or '1'")
    is_ab = is_ab_raw != "0"

    try:
        fastboot_products = parse_fastboot_products(parsed.get("FASTBOOT_PRODUCTS"), codename or dir_name)
    except ValueError as exc:
        errors.append(f"{env_path}: {exc}")
        fastboot_products = [codename or dir_name]

    req_dtb_raw = parsed.get("REQUIRED_DTB_SYMBOLS", "").strip(" \t\n")
    if req_dtb_raw:
        # kernel/build.sh iterates with default Bash IFS ($' \t\n') (`for sym in ${REQUIRED_DTB_SYMBOLS}`);
        # split only on ASCII [ \t\n]+ so commas and Unicode whitespace (e.g. NBSP) fail closed.
        for sym in re.split(r"[ \t\n]+", req_dtb_raw):
            if not DTB_SYMBOL_TOKEN_RE.fullmatch(sym):
                errors.append(
                    f"{env_path}: invalid REQUIRED_DTB_SYMBOLS token: {sym!r} (must be ASCII space-separated FDT symbols)"
                )

    extra_dtbs = [tok for tok in re.split(r"[ \t\n]+", parsed.get("EXTRA_DTB_FILES", "")) if tok]
    for tok in extra_dtbs:
        if not DTB_LIST_TOKEN_RE.fullmatch(tok) or ".." in tok:
            errors.append(f"{env_path}: invalid EXTRA_DTB_FILES token: {tok!r}")
    declared_dtbs = {*re.split(r"[ \t\n]+", parsed.get("DTB_FILES", "")), *extra_dtbs}
    errors.extend(f"{env_path}: {err}" for err in validate_panel_dtbs(parsed.get("PANEL_DTBS", ""), declared_dtbs))

    allow_raw = parsed.get("BOOTCTRL_ALLOW_BOOTLOADERS", "")
    allowed_bootloaders = [item.strip() for item in allow_raw.split(",") if item.strip()]
    allow_abl_raw = parsed.get("BOOTCTRL_ALLOW_ABL_SHA256", "")
    allowed_abl_sha256 = [item.strip() for item in allow_abl_raw.split(",") if item.strip()]
    allow_xbl_raw = parsed.get("BOOTCTRL_ALLOW_XBL_SHA256", "")
    allowed_xbl_sha256 = [item.strip() for item in allow_xbl_raw.split(",") if item.strip()]
    expected_commit = _expected_kernel_commit(backend, parsed)

    hw_ver_path = device_dir / "hardware-verification.json"
    if ver_status == "verified":
        if not hw_ver_path.is_file():
            errors.append(
                f"{env_path}: DEVICE_VERIFICATION_STATUS='verified' is blocked by the hardware-verification gate: "
                f"missing {hw_ver_path.name}. Devices cannot leave experimental until tested on real hardware."
            )
        else:
            raw_json = hw_ver_path.read_text(encoding="utf-8")
            if re.search(r'"schema_version"\s*:\s*1\.', raw_json):
                errors.append(f"{hw_ver_path}: schema_version must be integer 1 (not a float)")
            try:
                record = json.loads(raw_json)
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"{hw_ver_path}: invalid JSON: {exc}")
            else:
                errors.extend(
                    validate_hardware_verification_record(
                        record,
                        codename=codename or dir_name,
                        fastboot_products=fastboot_products,
                        kernel_backend=backend,
                        expected_kernel_commit=expected_commit,
                        boot_header_version=boot_hdr_int,
                        has_init_boot=has_init_boot,
                        has_vendor_boot=has_vendor_boot,
                        has_vendor_kernel_boot=has_vendor_kernel_boot,
                        has_dtbo=has_dtbo,
                        avb_hash_footer=avb_hash_footer,
                        bootctrl_backend=bootctrl_backend,
                        bootctrl_allow_slot_switch=bootctrl_allow_slot_switch,
                        allowed_bootloaders=allowed_bootloaders,
                        is_ab=is_ab,
                        source_label=str(hw_ver_path),
                        allowed_abl_sha256=allowed_abl_sha256,
                        allowed_xbl_sha256=allowed_xbl_sha256,
                    )
                )
    elif ver_status == "experimental":
        if bootctrl_backend != "none":
            errors.append(
                f"{env_path}: experimental device '{codename or dir_name}' must keep BOOTCTRL_BACKEND='none' "
                f"until verified on real hardware (got {bootctrl_backend!r})"
            )
        if allowed_bootloaders:
            errors.append(
                f"{env_path}: experimental device '{codename or dir_name}' must keep BOOTCTRL_ALLOW_BOOTLOADERS empty "
                "until verified on real hardware"
            )
        if allowed_abl_sha256:
            errors.append(
                f"{env_path}: experimental device '{codename or dir_name}' must keep BOOTCTRL_ALLOW_ABL_SHA256 empty "
                "until verified on real hardware"
            )
        if allowed_xbl_sha256:
            errors.append(
                f"{env_path}: experimental device '{codename or dir_name}' must keep BOOTCTRL_ALLOW_XBL_SHA256 empty "
                "until verified on real hardware"
            )
        if hw_ver_path.is_file():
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

    if not hw_ver_path.is_file():
        for d in reg.non_default_distros:
            if d in supported_distros and non_default_statuses[d] == "verified":
                env_var = reg.verification_env_var(d)
                errors.append(
                    f"{env_path}: {env_var}='verified' is blocked by the hardware-verification gate: "
                    f"missing {hw_ver_path.name} with a distros.{d} attestation"
                )
    else:
        try:
            record = json.loads(hw_ver_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            # Reported above, unless DEVICE_VERIFICATION_STATUS itself is invalid (also an error).
            return errors
        errors.extend(
            validate_distros_shape(
                record,
                source_label=str(hw_ver_path),
                non_default_distros=reg.non_default_distros,
            )
        )
        for d in reg.non_default_distros:
            env_var = reg.verification_env_var(d)
            if d in supported_distros and non_default_statuses[d] == "verified":
                errors.extend(
                    validate_distro_verification_record(
                        record,
                        distro=d,
                        codename=codename or dir_name,
                        fastboot_products=fastboot_products,
                        kernel_backend=backend,
                        expected_kernel_commit=expected_commit,
                        boot_header_version=boot_hdr_int,
                        has_init_boot=has_init_boot,
                        has_vendor_boot=has_vendor_boot,
                        has_vendor_kernel_boot=has_vendor_kernel_boot,
                        has_dtbo=has_dtbo,
                        avb_hash_footer=avb_hash_footer,
                        bootctrl_backend=bootctrl_backend,
                        bootctrl_allow_slot_switch=bootctrl_allow_slot_switch,
                        allowed_bootloaders=allowed_bootloaders,
                        is_ab=is_ab,
                        source_label=str(hw_ver_path),
                        allowed_abl_sha256=allowed_abl_sha256,
                        allowed_xbl_sha256=allowed_xbl_sha256,
                        verification_var=env_var,
                    )
                )
            else:
                entry = _distro_attestation(record, d)
                if isinstance(entry, dict) and entry.get("verified_on_real_hardware") is True:
                    errors.append(
                        f"{hw_ver_path}: distros.{d}.verified_on_real_hardware is true while {env_path} "
                        f"does not declare {reg.get(d).label} as verified (SUPPORTED_DISTROS / {env_var})"
                    )

    return errors


def validate_docs_device_tables(
    repo_root: pathlib.Path,
    statuses: dict[str, str],
    arch_statuses: dict[str, str] | None = None,
    *,
    distro_statuses: dict[str, dict[str, str]] | None = None,
    registry: distro_registry.DistroRegistry | None = None,
) -> list[str]:
    """Ensure README.md and docs-site overview never label an experimental device or OS as Verified."""
    reg = registry or distro_registry.REGISTRY
    per_distro: dict[str, dict[str, str]] = {}
    if distro_statuses is not None:
        per_distro.update(distro_statuses)
    elif arch_statuses is not None:
        per_distro["arch"] = arch_statuses

    distro_by_doc_label: dict[str, tuple[str, distro_registry.DistroSpec]] = {}
    for d in reg.non_default_distros:
        if d in per_distro:
            spec = reg.get(d)
            distro_by_doc_label[spec.docs_table_label.lower()] = (d, spec)
            distro_by_doc_label[spec.label.lower()] = (d, spec)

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
            if distro_by_doc_label and len(cells) >= 2:
                os_label = " ".join(cells[0].replace("*", "").replace("_", "").replace("`", "").split()).lower()
                if os_label in distro_by_doc_label:
                    d_id, d_spec = distro_by_doc_label[os_label]
                    d_statuses = per_distro[d_id]
                    # A semicolon separates device groups with independent status labels.
                    for cell_text in cells[1].split(";"):
                        cell_norm = " ".join(cell_text.replace("*", "").replace("_", "").split()).lower()
                        has_verified_lbl = any(
                            re.search(rf"\b{re.escape(lbl)}\b", cell_norm) for lbl in DOCS_VERIFIED_STATUS_LABELS
                        )
                        has_exp_lbl = any(
                            re.search(rf"\b{re.escape(lbl)}\b", cell_norm) for lbl in DOCS_EXPERIMENTAL_STATUS_LABELS
                        )
                        claims_verified = has_verified_lbl or not has_exp_lbl
                        listed_devs = list(dict.fromkeys(re.findall(r"`([a-z0-9][a-z0-9._-]*)`", cell_text)))
                        for known_dev in sorted(set(statuses) | set(d_statuses)):
                            if known_dev not in listed_devs and re.search(rf"\b{re.escape(known_dev)}\b", cell_norm):
                                listed_devs.append(known_dev)
                        for dev in listed_devs:
                            if dev not in d_statuses:
                                errors.append(
                                    f"{doc_path}:{line_no}: {d_spec.label} table lists '{dev}', "
                                    f"which does not declare '{d_id}' in SUPPORTED_DISTROS"
                                )
                            elif claims_verified and d_statuses[dev] != "verified":
                                errors.append(
                                    f"{doc_path}:{line_no}: {d_spec.label} table claims '{dev}' is verified, "
                                    f"but devices/{dev}/device.env has {d_spec.verification_env_var}={d_statuses[dev]!r}"
                                )
                    continue
            if len(cells) < 4:
                continue
            codename_cell = cells[1].strip("` ")
            if codename_cell not in statuses:
                continue
            expected_status = statuses[codename_cell]
            normalized_status = " ".join(
                cells[3].replace("*", "").replace("_", "").replace("`", "").split()
            ).lower()
            if expected_status == "verified":
                if normalized_status not in DOCS_VERIFIED_STATUS_LABELS:
                    errors.append(
                        f"{doc_path}:{line_no}: device '{codename_cell}' is 'verified' in "
                        f"devices/{codename_cell}/device.env but table lists {cells[3]!r} "
                        f"(expected one of {sorted(DOCS_VERIFIED_STATUS_LABELS)})"
                    )
            else:
                if normalized_status not in DOCS_EXPERIMENTAL_STATUS_LABELS:
                    errors.append(
                        f"{doc_path}:{line_no}: device '{codename_cell}' is {expected_status!r} in "
                        f"devices/{codename_cell}/device.env but table claims {cells[3]!r} "
                        f"(expected one of {sorted(DOCS_EXPERIMENTAL_STATUS_LABELS)})"
                    )
            if per_distro and len(cells) >= 5:
                notes_norm = " ".join(cells[4].replace("*", "").replace("_", "").split()).lower()
                for d_id, d_statuses in per_distro.items():
                    d_spec = reg.get(d_id)
                    label_lc = d_spec.label.lower()
                    if label_lc in notes_norm and "experimental" not in notes_norm:
                        if d_statuses.get(codename_cell) != "verified":
                            errors.append(
                                f"{doc_path}:{line_no}: device '{codename_cell}' Notes mention '{d_spec.label}' "
                                f"without an experimental qualifier, but {d_spec.verification_env_var}="
                                f"{d_statuses.get(codename_cell)!r}"
                            )
    return errors


def validate_ci_devices_json(
    devices_json: str,
    statuses: dict[str, str],
    *,
    source_label: str = "--check-ci-devices",
) -> list[str]:
    """Validate a resolved JSON array of CI target devices contains only verified profiles."""
    try:
        devices = json.loads(devices_json)
    except json.JSONDecodeError as exc:
        return [f"{source_label}: invalid DEVICES_JSON literal: {exc}"]
    if not isinstance(devices, list) or not devices:
        return [f"{source_label}: DEVICES_JSON must be a non-empty JSON array of device codenames"]
    errors: list[str] = []
    for dev in devices:
        if not isinstance(dev, str) or not dev.strip():
            errors.append(f"{source_label}: invalid device entry {dev!r} in DEVICES_JSON")
        elif dev not in statuses:
            errors.append(f"{source_label}: default CI matrix lists unknown device {dev!r}")
        elif statuses[dev] != "verified":
            errors.append(
                f"{source_label}: default CI/release matrix includes unverified device {dev!r} "
                f"(DEVICE_VERIFICATION_STATUS={statuses[dev]!r}); keep experimental devices in workflow_dispatch only"
            )
    return errors


def validate_ci_distro_devices_json(
    devices_json: str,
    distro: str,
    distro_statuses: dict[str, str],
    *,
    source_label: str | None = None,
    registry: distro_registry.DistroRegistry | None = None,
) -> list[str]:
    """Validate a non-default distro's `<DISTRO>_DEVICES_JSON` matrix (every device supports and verifies it)."""
    reg = registry or distro_registry.REGISTRY
    spec = reg.get(distro)
    matrix_var = spec.ci_matrix_var
    label = source_label or f"--check-ci-{distro}-devices"
    try:
        devices = json.loads(devices_json)
    except json.JSONDecodeError as exc:
        return [f"{label}: invalid {matrix_var} literal: {exc}"]
    if not isinstance(devices, list):
        return [f"{label}: {matrix_var} must be a JSON array of device codenames"]
    errors: list[str] = []
    for dev in devices:
        if not isinstance(dev, str) or dev not in distro_statuses:
            errors.append(f"{label}: {matrix_var} lists {dev!r}, which has no {distro!r} in SUPPORTED_DISTROS")
        elif distro_statuses[dev] != "verified":
            errors.append(
                f"{label}: default {spec.short_label} CI/release matrix includes unverified device {dev!r} "
                f"({spec.verification_env_var}={distro_statuses[dev]!r}); keep it in workflow_dispatch only"
            )
    return errors


def validate_ci_arch_devices_json(
    devices_json: str,
    arch_statuses: dict[str, str],
    *,
    source_label: str = "--check-ci-arch-devices",
) -> list[str]:
    """Backward-compatible wrapper validating ARCH_DEVICES_JSON."""
    return validate_ci_distro_devices_json(
        devices_json,
        "arch",
        arch_statuses,
        source_label=source_label,
    )


def _validate_ci_distro_matrices(
    lines: list[str],
    distro_statuses: dict[str, dict[str, str]],
    ci_path: pathlib.Path,
    *,
    registry: distro_registry.DistroRegistry | None = None,
) -> list[str]:
    """Check every non-default `<DISTRO>_DEVICES_JSON` assignment that can run outside workflow_dispatch."""
    reg = registry or distro_registry.REGISTRY
    patterns: list[tuple[str, str, re.Pattern[str], re.Pattern[str], re.Pattern[str]]] = []
    for d in reg.non_default_distros:
        var = reg.ci_matrix_var(d)
        escaped = re.escape(var)
        patterns.append(
            (
                d,
                var,
                re.compile(rf"(?<![A-Za-z0-9_]){escaped}\+?="),
                re.compile(rf"""^(?:export\s+)?{escaped}='(\[[^\n']*\])'(?:\s+#.*)?$"""),
                re.compile(rf"""^(?:export\s+)?{escaped}=(?:""|''|"?\[\]"?)?(?:\s+#.*)?$"""),
            )
        )

    errors: list[str] = []
    # One entry per open shell `if`: is the current branch limited to workflow_dispatch?
    branches: list[bool] = []
    for line_no, line in enumerate(lines, 1):
        stripped = line.strip()
        is_dispatch = bool(WORKFLOW_DISPATCH_IF_RE.search(stripped)) and "||" not in stripped
        if stripped.startswith("if ") and stripped.endswith("then"):
            branches.append(is_dispatch)
        elif branches and re.match(r"(?:elif|else)\b", stripped):
            branches[-1] = is_dispatch
        elif branches and stripped == "fi":
            branches.pop()
        if stripped.startswith("#") or any(branches):
            continue
        for d, var, assign_re, json_re, empty_re in patterns:
            if assign_re.search(stripped):
                label = f"{ci_path}:{line_no}"
                m = json_re.fullmatch(stripped)
                if m:
                    errors.extend(
                        validate_ci_distro_devices_json(
                            m.group(1),
                            d,
                            distro_statuses.get(d, {}),
                            source_label=label,
                            registry=reg,
                        )
                    )
                elif not empty_re.fullmatch(stripped):
                    errors.append(
                        f"{label}: {var} outside workflow_dispatch must be a single-quoted JSON array literal"
                    )
    return errors


def collect_distro_statuses(
    repo_root: pathlib.Path,
    distro: str,
    *,
    registry: distro_registry.DistroRegistry | None = None,
) -> dict[str, str]:
    """Map each device that lists `distro` in SUPPORTED_DISTROS to its verification status."""
    reg = registry or distro_registry.REGISTRY
    spec = reg.get(distro)
    result: dict[str, str] = {}
    for env_path in sorted((repo_root / "devices").glob("*/device.env")):
        try:
            parsed = parse_env_file(
                env_path.read_text(encoding="utf-8"),
                source_label=str(env_path),
                registry=reg,
            )
            supported = parse_supported_distros(
                parsed.get("SUPPORTED_DISTROS"),
                known_distros=reg.known_distros,
                default_distro=reg.default_distro,
            )
            if distro in supported:
                result[env_path.parent.name] = parsed.get(spec.verification_env_var, "experimental")
        except ValueError:
            continue  # reported by validate_device_profile_dir()
    return result


def collect_all_distro_statuses(
    repo_root: pathlib.Path,
    *,
    registry: distro_registry.DistroRegistry | None = None,
) -> dict[str, dict[str, str]]:
    """Map every non-default distro ID to `{device_codename: verification_status}`."""
    reg = registry or distro_registry.REGISTRY
    return {d: collect_distro_statuses(repo_root, d, registry=reg) for d in reg.non_default_distros}


def collect_arch_statuses(repo_root: pathlib.Path) -> dict[str, str]:
    """Backward-compatible wrapper mapping Arch-supporting devices to ARCH_VERIFICATION_STATUS."""
    return collect_distro_statuses(repo_root, "arch")


def validate_ci_default_matrices(
    repo_root: pathlib.Path,
    statuses: dict[str, str],
    arch_statuses: dict[str, str] | None = None,
    *,
    distro_statuses: dict[str, dict[str, str]] | None = None,
    registry: distro_registry.DistroRegistry | None = None,
) -> list[str]:
    """Ensure .github/workflows/ci.yml default push/PR/release matrices contain only verified devices.

    Per-distro matrices (`<DISTRO>_DEVICES_JSON`, e.g. `ARCH_DEVICES_JSON`) are optional; when
    present outside workflow_dispatch they are held to the same rule per `<DISTRO>_VERIFICATION_STATUS`.
    """
    reg = registry or distro_registry.REGISTRY
    errors: list[str] = []
    ci_path = repo_root / ".github" / "workflows" / "ci.yml"
    if not ci_path.is_file():
        return errors

    lines = ci_path.read_text(encoding="utf-8").splitlines()
    in_workflow_dispatch_block = False
    matched_default_matrices = 0
    for line_no, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "GITHUB_EVENT_NAME" in stripped and "workflow_dispatch" in stripped and stripped.startswith("if "):
            in_workflow_dispatch_block = True
        elif stripped.startswith("elif ") or stripped == "else":
            in_workflow_dispatch_block = False
        elif stripped == "fi":
            in_workflow_dispatch_block = False

        m = DEVICES_JSON_RE.fullmatch(stripped)
        if not m or in_workflow_dispatch_block:
            continue
        matched_default_matrices += 1
        errors.extend(validate_ci_devices_json(m.group(1), statuses, source_label=f"{ci_path}:{line_no}"))
    if matched_default_matrices == 0:
        errors.append(
            f"{ci_path}: no non-workflow_dispatch DEVICES_JSON matrix assignments found; "
            "refusing silent pass (update verify_device_profiles.py if ci.yml matrix logic changed)"
        )
    if distro_statuses is None:
        distro_statuses = collect_all_distro_statuses(repo_root, registry=reg)
    else:
        distro_statuses = dict(distro_statuses)
    if arch_statuses is not None:
        distro_statuses["arch"] = arch_statuses
    errors.extend(_validate_ci_distro_matrices(lines, distro_statuses, ci_path, registry=reg))
    # Verify composite rootfs dispatcher wires every registered distro's ci_action when present.
    dispatcher_path = repo_root / ".github" / "actions" / "build-rootfs" / "action.yml"
    if dispatcher_path.is_file():
        dispatcher_text = dispatcher_path.read_text(encoding="utf-8")
        for d in reg.order:
            action_ref = f"./{reg.get(d).ci_action}"
            if action_ref not in dispatcher_text:
                errors.append(
                    f"{dispatcher_path}: distro {d!r} is registered in rootfs/distros.json "
                    f"but its ci_action ({action_ref!r}) is not wired in build-rootfs/action.yml"
                )
    # Verify workflow_dispatch.inputs.distro.options includes every registered distro when present.
    for idx, line in enumerate(lines):
        m_distro_key = re.fullmatch(r"(\s+)distro:\s*", line)
        if not m_distro_key:
            continue
        distro_indent = len(m_distro_key.group(1))
        opts: set[str] | None = None
        scan = idx + 1
        while scan < len(lines):
            sub = lines[scan]
            stripped_sub = sub.strip()
            if not stripped_sub or stripped_sub.startswith("#"):
                scan += 1
                continue
            sub_indent = len(sub) - len(sub.lstrip(" "))
            if sub_indent <= distro_indent:
                break
            m_flow = re.fullmatch(r"options:\s*\[([^\]]*)\]", stripped_sub)
            if m_flow:
                opts = {tok.strip().strip("'\"") for tok in m_flow.group(1).split(",") if tok.strip()}
                break
            if re.fullmatch(r"options:\s*", stripped_sub):
                opts = set()
                opt_indent = sub_indent
                scan += 1
                while scan < len(lines):
                    item_line = lines[scan]
                    item_stripped = item_line.strip()
                    if not item_stripped or item_stripped.startswith("#"):
                        scan += 1
                        continue
                    item_indent = len(item_line) - len(item_line.lstrip(" "))
                    if item_indent <= opt_indent:
                        break
                    m_item = re.fullmatch(r"-\s*(['\"]?)([^'\"]+)\1", item_stripped)
                    if m_item:
                        opts.add(m_item.group(2).strip())
                    scan += 1
                break
            scan += 1
        if opts is not None:
            for d in reg.order:
                if d not in opts:
                    errors.append(
                        f"{ci_path}:{idx + 1}: workflow_dispatch.inputs.distro.options is missing registered distro {d!r}"
                    )
        break
    return errors


def validate_repo_devices(
    repo_root: pathlib.Path,
    *,
    crosscheck_bash: bool = True,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Validate rootfs/distros.json, all devices/*/device.env profiles, docs tables, and CI default matrices."""
    manifest_path = repo_root / "rootfs" / "distros.json"
    if manifest_path.is_file():
        try:
            reg = distro_registry.load_distro_registry(repo_root)
        except ValueError as exc:
            return [str(exc)], []
    else:
        reg = distro_registry.REGISTRY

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
        errs = validate_device_profile_dir(
            ddir,
            base_versions,
            versions_path=versions_path,
            crosscheck_bash=crosscheck_bash,
            registry=reg,
        )
        all_errors.extend(errs)
        env_path = ddir / "device.env"
        if env_path.is_file():
            try:
                parsed = parse_env_file(
                    env_path.read_text(encoding="utf-8"),
                    base_versions,
                    source_label=str(env_path),
                    strict=True,
                    registry=reg,
                )
                summary.append((ddir.name, parsed.get("DEVICE_VERIFICATION_STATUS", "experimental")))
            except ValueError:
                summary.append((ddir.name, "<parse-error>"))

    statuses = dict(summary)
    all_distro_statuses = collect_all_distro_statuses(repo_root, registry=reg)
    all_errors.extend(
        validate_docs_device_tables(repo_root, statuses, distro_statuses=all_distro_statuses, registry=reg)
    )
    all_errors.extend(
        validate_ci_default_matrices(repo_root, statuses, distro_statuses=all_distro_statuses, registry=reg)
    )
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
    parser.add_argument(
        "--check-ci-devices",
        action="append",
        default=[],
        help="Optional resolved JSON array of CI target devices to validate as verified-only (repeatable)",
    )
    parser.add_argument(
        "--check-ci-arch-devices",
        default=None,
        metavar="JSON",
        help="Optional resolved JSON array of CI Arch devices to validate as Arch-verified only (may be [])",
    )
    parser.add_argument(
        "--check-ci-distro-devices",
        action="append",
        default=[],
        metavar="DISTRO=JSON",
        help="Optional resolved per-distro JSON array (e.g. arch='[\"raven\"]') to validate as verified only",
    )
    args = parser.parse_args(argv)
    errors, summary = validate_repo_devices(args.repo_root)
    for ci_devices_json in args.check_ci_devices:
        errors.extend(validate_ci_devices_json(ci_devices_json, dict(summary)))
    try:
        reg = (
            distro_registry.load_distro_registry(args.repo_root)
            if (args.repo_root / "rootfs" / "distros.json").is_file()
            else distro_registry.REGISTRY
        )
    except ValueError:
        reg = None
    all_distro_statuses = collect_all_distro_statuses(args.repo_root, registry=reg) if reg is not None else {}
    if reg is not None and args.check_ci_arch_devices is not None:
        errors.extend(
            validate_ci_distro_devices_json(
                args.check_ci_arch_devices,
                "arch",
                all_distro_statuses.get("arch", {}),
                source_label="--check-ci-arch-devices",
                registry=reg,
            )
        )
    for spec in args.check_ci_distro_devices if reg is not None else []:
        if "=" not in spec:
            errors.append(f"--check-ci-distro-devices: expected DISTRO=JSON (got {spec!r})")
            continue
        distro_name, devices_json = spec.split("=", 1)
        distro_name = distro_name.strip()
        if distro_name == reg.default_distro:
            errors.extend(
                validate_ci_devices_json(
                    devices_json,
                    dict(summary),
                    source_label=f"--check-ci-distro-devices {distro_name}",
                )
            )
        elif distro_name not in reg.known_distros:
            errors.append(
                f"--check-ci-distro-devices: unknown distro {distro_name!r} "
                f"(expected one of {sorted(reg.known_distros)})"
            )
        else:
            errors.extend(
                validate_ci_distro_devices_json(
                    devices_json,
                    distro_name,
                    all_distro_statuses.get(distro_name, {}),
                    source_label=f"--check-ci-distro-devices {distro_name}",
                    registry=reg,
                )
            )
    for codename, status in summary:
        extra_notes = [
            f"{d}={all_distro_statuses[d][codename]}"
            for d in (reg.non_default_distros if reg is not None else ())
            if codename in all_distro_statuses.get(d, {})
        ]
        note_str = f" ({', '.join(extra_notes)})" if extra_notes else ""
        print(f"  device profile {codename:12s}: verification_status={status}{note_str}")
    if errors:
        print("ERROR: device profile / hardware-verification gate failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(f"Verified {len(summary)} device profile(s) against hardware-verification gate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
