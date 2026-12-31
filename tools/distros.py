#!/usr/bin/env python3
"""Central distro metadata registry loader backed by rootfs/distros.json.

Single source of truth for supported rootfs operating systems across:
  - rootfs/build.sh and rootfs/<distro>/build.sh
  - tools/verify_device_profiles.py
  - tools/mkconfig.py and tools/flash.py
  - tools/ci_plan.py and .github/workflows/ci.yml
  - web/scripts/sync-devices.mjs (reads rootfs/distros.json directly)

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import pathlib
import re
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DISTRO_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
RESERVED_DISTRO_IDS = frozenset({"auto", "all"})
ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
GROUP_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
SSH_SERVICE_RE = re.compile(r"^[A-Za-z0-9@_.-]{1,64}$")
PKG_MANAGER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
REL_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SUPPORTED_NETWORK_BACKENDS = frozenset({"netplan", "networkmanager"})
SUPPORTED_ATTESTATION_LOCATIONS = frozenset({"top_level", "distros"})
SUPPORTED_WORKLOADS = frozenset({"frigate", "kismet", "kde-desktop"})
SUPPORTED_SERIAL_WIFI_HINT_KINDS = frozenset({"netplan", "nmcli"})


@dataclass(frozen=True)
class DistroSpec:
    id: str
    label: str
    short_label: str
    builder: str
    rootfs_subdir: str
    image_suffix: str
    verification_env_var: str
    attestation_location: str
    ci_matrix_var: str
    ci_action: str
    network_backend: str
    ssh_service: str
    user_groups: tuple[str, ...]
    optional_groups: tuple[str, ...]
    package_manager: str
    supported_workloads: tuple[str, ...]
    has_legacy_factory_user: bool
    ap_band_shows_channel: bool
    serial_wifi_hint_kind: str
    docs_table_label: str

    def image_basename(self, device: str) -> str:
        return f"{device}{self.image_suffix}"


@dataclass(frozen=True)
class DistroRegistry:
    default_distro: str
    distros: dict[str, DistroSpec]
    order: tuple[str, ...]

    @property
    def known_distros(self) -> frozenset[str]:
        return frozenset(self.order)

    @property
    def non_default_distros(self) -> tuple[str, ...]:
        return tuple(d for d in self.order if d != self.default_distro)

    def get(self, name: str) -> DistroSpec:
        try:
            return self.distros[name]
        except KeyError as exc:
            raise ValueError(
                f"unknown distro {name!r} (expected one of: {', '.join(self.order)})"
            ) from exc

    def verification_env_var(self, distro: str) -> str:
        return self.get(distro).verification_env_var

    def ci_matrix_var(self, distro: str) -> str:
        return self.get(distro).ci_matrix_var


def _require_str(obj: dict[str, Any], field: str, label: str, *, allow_empty: bool = False) -> str:
    val = obj.get(field)
    if not isinstance(val, str) or (not allow_empty and not val.strip()):
        raise ValueError(f"{label}: '{field}' must be a {'string' if allow_empty else 'non-empty string'}")
    return val


def _require_bool(obj: dict[str, Any], field: str, label: str) -> bool:
    val = obj.get(field)
    if type(val) is not bool:
        raise ValueError(f"{label}: '{field}' must be a boolean")
    return val


def _require_str_tuple(obj: dict[str, Any], field: str, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    val = obj.get(field)
    if not isinstance(val, list) or (not allow_empty and not val):
        raise ValueError(f"{label}: '{field}' must be a non-empty list of strings")
    out: list[str] = []
    for idx, item in enumerate(val):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label}: '{field}[{idx}]' must be a non-empty string")
        out.append(item)
    return tuple(out)


def parse_distro_registry(raw: Any, *, source_label: str = "rootfs/distros.json") -> DistroRegistry:
    """Validate and construct a DistroRegistry from parsed JSON data."""
    if not isinstance(raw, dict):
        raise ValueError(f"{source_label}: root value must be a JSON object")

    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise ValueError(f"{source_label}: schema_version must be integer 1 (got {schema_version!r})")

    default_distro = _require_str(raw, "default_distro", source_label)
    if not DISTRO_ID_RE.fullmatch(default_distro):
        raise ValueError(f"{source_label}: invalid default_distro {default_distro!r}")

    raw_distros = raw.get("distros")
    if not isinstance(raw_distros, dict) or not raw_distros:
        raise ValueError(f"{source_label}: 'distros' must be a non-empty JSON object")

    specs: dict[str, DistroSpec] = {}
    order: list[str] = []
    seen_env_vars: set[str] = set()
    seen_matrix_vars: set[str] = set()
    seen_subdirs: set[str] = set()
    seen_suffixes: set[str] = set()

    for key, entry in raw_distros.items():
        if not isinstance(key, str) or not DISTRO_ID_RE.fullmatch(key) or key in RESERVED_DISTRO_IDS:
            raise ValueError(f"{source_label}: invalid or reserved distro id {key!r}")
        label = f"{source_label}: distros.{key}"
        if not isinstance(entry, dict):
            raise ValueError(f"{label} must be a JSON object")
        distro_id = _require_str(entry, "id", label)
        if distro_id != key:
            raise ValueError(f"{label}: 'id' ({distro_id!r}) must match key {key!r}")

        is_default = key == default_distro
        image_suffix = _require_str(entry, "image_suffix", label, allow_empty=True)
        expected_suffix = "" if is_default else f"-{key}"
        if image_suffix != expected_suffix:
            raise ValueError(f"{label}: image_suffix must be {expected_suffix!r} (got {image_suffix!r})")
        if image_suffix in seen_suffixes:
            raise ValueError(f"{label}: duplicate image_suffix {image_suffix!r}")
        seen_suffixes.add(image_suffix)

        attestation_location = _require_str(entry, "attestation_location", label)
        if attestation_location not in SUPPORTED_ATTESTATION_LOCATIONS:
            raise ValueError(
                f"{label}: unsupported attestation_location {attestation_location!r} "
                f"(expected one of {sorted(SUPPORTED_ATTESTATION_LOCATIONS)})"
            )
        expected_attest = "top_level" if is_default else "distros"
        if attestation_location != expected_attest:
            raise ValueError(f"{label}: attestation_location must be {expected_attest!r}")

        verification_var = _require_str(entry, "verification_env_var", label)
        expected_ver_var = "DEVICE_VERIFICATION_STATUS" if is_default else f"{key.upper().replace('-', '_')}_VERIFICATION_STATUS"
        if not ENV_VAR_RE.fullmatch(verification_var) or verification_var != expected_ver_var:
            raise ValueError(
                f"{label}: verification_env_var must be canonical {expected_ver_var!r} (got {verification_var!r})"
            )
        if verification_var in seen_env_vars:
            raise ValueError(f"{label}: duplicate verification_env_var {verification_var!r}")
        seen_env_vars.add(verification_var)

        ci_matrix_var_name = _require_str(entry, "ci_matrix_var", label)
        if not ENV_VAR_RE.fullmatch(ci_matrix_var_name):
            raise ValueError(f"{label}: invalid ci_matrix_var {ci_matrix_var_name!r}")
        if ci_matrix_var_name in seen_matrix_vars:
            raise ValueError(f"{label}: duplicate ci_matrix_var {ci_matrix_var_name!r}")
        seen_matrix_vars.add(ci_matrix_var_name)

        rootfs_subdir = _require_str(entry, "rootfs_subdir", label)
        expected_subdir = "rootfs" if is_default else f"rootfs-{key}"
        if rootfs_subdir != expected_subdir:
            raise ValueError(f"{label}: rootfs_subdir must be {expected_subdir!r} (got {rootfs_subdir!r})")
        if rootfs_subdir in seen_subdirs:
            raise ValueError(f"{label}: duplicate rootfs_subdir {rootfs_subdir!r}")
        seen_subdirs.add(rootfs_subdir)

        builder = _require_str(entry, "builder", label)
        if builder.startswith("/") or ".." in builder.split("/") or not REL_PATH_RE.fullmatch(builder):
            raise ValueError(f"{label}: invalid builder path {builder!r}")

        ci_action = _require_str(entry, "ci_action", label)
        if ci_action.startswith("/") or ".." in ci_action.split("/") or not REL_PATH_RE.fullmatch(ci_action):
            raise ValueError(f"{label}: invalid ci_action path {ci_action!r}")

        network_backend = _require_str(entry, "network_backend", label)
        if network_backend not in SUPPORTED_NETWORK_BACKENDS:
            raise ValueError(
                f"{label}: unsupported network_backend {network_backend!r} "
                f"(expected one of {sorted(SUPPORTED_NETWORK_BACKENDS)})"
            )

        ssh_service = _require_str(entry, "ssh_service", label)
        if not SSH_SERVICE_RE.fullmatch(ssh_service):
            raise ValueError(f"{label}: invalid ssh_service {ssh_service!r}")

        user_groups = _require_str_tuple(entry, "user_groups", label)
        for grp in user_groups:
            if not GROUP_NAME_RE.fullmatch(grp):
                raise ValueError(f"{label}: invalid user_groups entry {grp!r}")

        optional_groups = _require_str_tuple(entry, "optional_groups", label, allow_empty=True)
        for grp in optional_groups:
            if not GROUP_NAME_RE.fullmatch(grp):
                raise ValueError(f"{label}: invalid optional_groups entry {grp!r}")

        package_manager = _require_str(entry, "package_manager", label)
        if not PKG_MANAGER_RE.fullmatch(package_manager):
            raise ValueError(f"{label}: invalid package_manager {package_manager!r}")

        workloads = _require_str_tuple(entry, "supported_workloads", label, allow_empty=True)
        for wl in workloads:
            if wl not in SUPPORTED_WORKLOADS:
                raise ValueError(f"{label}: unsupported workload {wl!r} (expected one of {sorted(SUPPORTED_WORKLOADS)})")

        serial_hint_kind = _require_str(entry, "serial_wifi_hint_kind", label)
        if serial_hint_kind not in SUPPORTED_SERIAL_WIFI_HINT_KINDS:
            raise ValueError(
                f"{label}: unsupported serial_wifi_hint_kind {serial_hint_kind!r} "
                f"(expected one of {sorted(SUPPORTED_SERIAL_WIFI_HINT_KINDS)})"
            )

        specs[key] = DistroSpec(
            id=distro_id,
            label=_require_str(entry, "label", label),
            short_label=_require_str(entry, "short_label", label),
            builder=builder,
            rootfs_subdir=rootfs_subdir,
            image_suffix=image_suffix,
            verification_env_var=verification_var,
            attestation_location=attestation_location,
            ci_matrix_var=ci_matrix_var_name,
            ci_action=ci_action,
            network_backend=network_backend,
            ssh_service=ssh_service,
            user_groups=user_groups,
            optional_groups=optional_groups,
            package_manager=package_manager,
            supported_workloads=workloads,
            has_legacy_factory_user=_require_bool(entry, "has_legacy_factory_user", label),
            ap_band_shows_channel=_require_bool(entry, "ap_band_shows_channel", label),
            serial_wifi_hint_kind=serial_hint_kind,
            docs_table_label=_require_str(entry, "docs_table_label", label),
        )
        order.append(key)

    if default_distro not in specs:
        raise ValueError(f"{source_label}: default_distro {default_distro!r} is missing from distros")
    if order[0] != default_distro:
        raise ValueError(f"{source_label}: default_distro {default_distro!r} must be listed first in distros")

    return DistroRegistry(default_distro=default_distro, distros=specs, order=tuple(order))


def load_distro_registry(repo_root: pathlib.Path | None = None) -> DistroRegistry:
    root = repo_root or REPO_ROOT
    manifest_path = root / "rootfs" / "distros.json"
    if not manifest_path.is_file():
        raise ValueError(f"missing distro registry manifest: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{manifest_path}: invalid JSON: {exc}") from exc
    return parse_distro_registry(raw, source_label=str(manifest_path))


REGISTRY = load_distro_registry()
DEFAULT_DISTRO = REGISTRY.default_distro
DISTRO_ORDER = REGISTRY.order
DISTROS = REGISTRY.order
KNOWN_DISTROS = REGISTRY.known_distros
NON_DEFAULT_DISTROS = REGISTRY.non_default_distros


def get_distro(name: str) -> DistroSpec:
    return REGISTRY.get(name)


def verification_env_var(distro: str) -> str:
    return REGISTRY.verification_env_var(distro)


def ci_matrix_var(distro: str) -> str:
    return REGISTRY.ci_matrix_var(distro)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Query the central rootfs/distros.json registry.")
    parser.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="Print registered distro IDs, one per line.")
    sub.add_parser("default", help="Print the default distro ID.")
    sub.add_parser("verification-vars", help="Print all non-default distro verification env vars.")

    p_get = sub.add_parser("field", help="Print one field for a registered distro.")
    p_get.add_argument("distro", help="Distro ID")
    p_get.add_argument(
        "field",
        choices=[
            "builder",
            "rootfs_subdir",
            "image_suffix",
            "verification_env_var",
            "ci_matrix_var",
            "label",
            "network_backend",
            "ssh_service",
        ],
    )

    args = parser.parse_args(argv)
    reg = load_distro_registry(args.repo_root)

    if args.cmd == "list":
        for d in reg.order:
            print(d)
        return 0
    if args.cmd == "default":
        print(reg.default_distro)
        return 0
    if args.cmd == "verification-vars":
        for d in reg.non_default_distros:
            print(reg.get(d).verification_env_var)
        return 0
    if args.cmd == "field":
        try:
            spec = reg.get(args.distro)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(getattr(spec, args.field))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
