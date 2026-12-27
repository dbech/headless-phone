#!/usr/bin/env python3
"""Plan CI build matrices by scoping automatic runs to affected devices and jobs.

Keeps release tags (`refs/tags/v*`) and `workflow_dispatch` on full clean builds
with complete GPL corresponding sources while scoping `pull_request` and `push`
to `master` to only the devices and jobs affected by the git diff:
  - Rootfs-only changes (`rootfs/`, `packages/`, `apt/`, `tools/<subsys>/`,
    `devices/<dev>/overlay/`, Debian/Docker/containerd keys in
    `kernel/VERSIONS.env`) skip kernel builds completely.
  - Device-specific changes under `devices/<dev>/` only build `<dev>` when `<dev>`
    is in the verified matrix (experimental profiles trigger 0 verified builds).
  - Backend-specific kernel patches/helpers and `tools/avb_footer.py` only build
    verified devices using that backend/feature.
  - Shared `kernel/`/`initramfs/` and CI edits build a fast representative
    verified subset on PRs (covering `grapheneos-6.1` Header v4 + `mainline`
    Header v4/v2 while deferring 64-min `grapheneos-6.18` `rango` to `rango`-
    targeted PRs, `master` pushes, and `v*` release tags).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import pathlib
import re
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import verify_device_profiles as vdp  # noqa: E402

RUNTIME_SUBSYSTEMS = frozenset({"tpu", "lm", "vpu", "gxp", "camera", "gpu", "sensors", "gnss"})
PIXEL_ACCEL_RUNTIMES = frozenset({"tpu", "camera", "gpu", "sensors", "gnss"})
LGA_ONLY_RUNTIMES = frozenset({"lm", "vpu", "gxp"})
DIFF_KEY_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=")


@dataclass(frozen=True)
class DeviceInfo:
    codename: str
    soc: str
    kernel_backend: str
    boot_header_version: str
    avb_hash_footer: bool
    runtimes: frozenset[str]


def _resolve_device_runtimes(parsed: dict[str, str]) -> frozenset[str]:
    """Mirror rootfs/build.sh BUILD_<SUBSYS>_RUNTIME defaults and overrides."""
    soc = parsed.get("DEVICE_SOC", "")
    pixel_default = soc in ("gs101", "lga")
    lga_default = soc == "lga"
    enabled: set[str] = set()
    for subsys in sorted(RUNTIME_SUBSYSTEMS):
        default_val = "1" if (
            (subsys in PIXEL_ACCEL_RUNTIMES and pixel_default)
            or (subsys in LGA_ONLY_RUNTIMES and lga_default)
        ) else "0"
        raw = parsed.get(f"BUILD_{subsys.upper()}_RUNTIME", "")
        effective = raw if raw != "" else default_val
        if effective == "1":
            enabled.add(subsys)
    return frozenset(enabled)


def load_device_info(repo_root: pathlib.Path, devices: list[str]) -> dict[str, DeviceInfo]:
    """Load strict parsed device metadata for each requested codename."""
    versions_path = repo_root / "kernel" / "VERSIONS.env"
    base_versions = vdp.parse_env_file(
        versions_path.read_text(encoding="utf-8"),
        source_label=str(versions_path),
        strict=True,
    )
    infos: dict[str, DeviceInfo] = {}
    for codename in devices:
        env_path = repo_root / "devices" / codename / "device.env"
        parsed = vdp.parse_env_file(
            env_path.read_text(encoding="utf-8"),
            base_versions,
            source_label=str(env_path),
            strict=True,
        )
        infos[codename] = DeviceInfo(
            codename=codename,
            soc=parsed.get("DEVICE_SOC", ""),
            kernel_backend=parsed.get("KERNEL_BACKEND", ""),
            boot_header_version=parsed.get("BOOT_HEADER_VERSION", "4"),
            avb_hash_footer=parsed.get("AVB_HASH_FOOTER", "0") == "1",
            runtimes=_resolve_device_runtimes(parsed),
        )
    return infos


def _normalize_rel_path(raw: str) -> str:
    path = raw.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def select_representative_pr_devices(
    verified_devices: list[str],
    infos: dict[str, DeviceInfo],
) -> list[str]:
    """Pick fast verified devices covering every non-6.18 (backend, header) family on PRs.

    On current master (`raven`, `pdx223`, `rango`, `flame`), this selects:
      - `raven`  (`grapheneos-6.1`, Header v4, ~27 min)
      - `pdx223` (`mainline`, Header v4 + AVB, ~34 min)
      - `flame`  (`mainline`, Header v2 + AVB, ~31 min)
    deferring 64-min `grapheneos-6.18` (`rango`) to `rango`-targeted PRs, `master`
    pushes, and `v*` release tags.
    """
    chosen: list[str] = []
    seen_families: set[tuple[str, str, bool]] = set()
    for dev in verified_devices:
        info = infos[dev]
        if info.kernel_backend == "grapheneos-6.18":
            continue
        family = (info.kernel_backend, info.boot_header_version, info.avb_hash_footer)
        if family not in seen_families:
            seen_families.add(family)
            chosen.append(dev)

    if not chosen and verified_devices:
        chosen.append(verified_devices[0])
    return chosen


def classify_versions_env_diff(diff_text: str | None) -> tuple[set[str], bool, bool, bool, set[str]]:
    """Classify changed lines in `git diff -U0 ... -- kernel/VERSIONS.env`.

    Returns:
      (kernel_backends, shared_kernels, strict_all_kernels, all_rootfs, extra_rootfs_devices)
    Fails closed (strict_all_kernels=True, all_rootfs=True) if diff is unavailable or
    contains unrecognized/non-assignment lines so unknown device-specific keys build
    every verified device even on PRs.
    """
    if diff_text is None:
        return set(), False, True, True, set()

    backends: set[str] = set()
    shared_kernels = False
    all_rootfs = False
    extra_rootfs_devices: set[str] = set()

    for line in diff_text.splitlines():
        if not line or line[0] not in ("+", "-"):
            continue
        if line.startswith("+++ ") or line.startswith("--- "):
            continue
        body = line[1:].strip()
        if not body or body.startswith("#"):
            continue
        m = DIFF_KEY_RE.match(body)
        if not m:
            return set(), False, True, True, set()
        key = m.group(1)
        if key.startswith("GRAPHENEOS_KERNEL_6_1_"):
            backends.add("grapheneos-6.1")
        elif key.startswith("GRAPHENEOS_KERNEL_6_18_"):
            backends.add("grapheneos-6.18")
        elif key.startswith("MAINLINE_KERNEL_"):
            backends.add("mainline")
        elif key.startswith("E2FSCK_STATIC_"):
            shared_kernels = True
        elif key.startswith(("DEBIAN_", "DOCKER_", "CONTAINERD_")):
            all_rootfs = True
        elif key.startswith("RAVEN_"):
            extra_rootfs_devices.add("raven")
        else:
            return set(), False, True, True, set()

    return backends, shared_kernels, False, all_rootfs, extra_rootfs_devices


def classify_changed_files(
    changed_files: list[str],
    verified_devices: list[str],
    infos: dict[str, DeviceInfo],
    *,
    event: str,
    versions_diff: str | None = None,
    verified_arch_devices: list[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Map changed repo paths to ordered `(kernel_devices, rootfs_devices, reasons)`."""
    kernel_devices, rootfs_devices, _, reasons = classify_changed_files_full(
        changed_files,
        verified_devices,
        infos,
        event=event,
        versions_diff=versions_diff,
        verified_arch_devices=verified_arch_devices,
    )
    return kernel_devices, rootfs_devices, reasons


def classify_changed_files_full(
    changed_files: list[str],
    verified_devices: list[str],
    infos: dict[str, DeviceInfo],
    *,
    event: str,
    versions_diff: str | None = None,
    verified_arch_devices: list[str] | None = None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Map changed repo paths to ordered `(kernel_devices, rootfs_devices, arch_devices, reasons)`."""
    verified_set = set(verified_devices)
    arch_verified = list(verified_arch_devices or [])
    arch_verified_set = set(arch_verified)
    is_pr = event == "pull_request"
    rep_devices = select_representative_pr_devices(verified_devices, infos)

    kernel_set: set[str] = set()
    rootfs_set: set[str] = set()
    arch_set: set[str] = set()
    reasons: list[str] = []

    def add_reason(msg: str) -> None:
        if msg not in reasons:
            reasons.append(msg)

    def devices_for_backend(backend: str) -> list[str]:
        return [d for d in verified_devices if infos[d].kernel_backend == backend]

    for raw_path in changed_files:
        path = _normalize_rel_path(raw_path)
        if not path:
            continue
        parts = path.split("/")

        # 1. Per-device directory
        if parts[0] == "devices" and len(parts) >= 3:
            dev = parts[1]
            rel_dev = "/".join(parts[2:])
            if dev not in verified_set:
                add_reason(f"devices/{dev}/: experimental profile (0 verified builds)")
                continue
            if rel_dev.startswith("arch/"):
                if dev in arch_verified_set:
                    arch_set.add(dev)
                    add_reason(f"devices/{dev}/arch/: Arch rootfs-only for {dev}")
                continue
            if rel_dev == "hardware-verification.json":
                continue
            if "/" not in rel_dev and rel_dev.endswith(".md"):
                continue
            if rel_dev.startswith("overlay/"):
                rootfs_set.add(dev)
                if dev in arch_verified_set:
                    arch_set.add(dev)
                add_reason(f"devices/{dev}/overlay/: rootfs-only for {dev}")
            else:
                kernel_set.add(dev)
                rootfs_set.add(dev)
                if dev in arch_verified_set:
                    arch_set.add(dev)
                add_reason(f"devices/{dev}/: kernel+rootfs for {dev}")
            continue

        # 2. Kernel tree
        if parts[0] == "kernel":
            if path == "kernel/VERSIONS.env":
                backends, shared_k, strict_all_k, all_r, extra_r = classify_versions_env_diff(versions_diff)
                for backend in sorted(backends):
                    devs = devices_for_backend(backend)
                    kernel_set.update(devs)
                    rootfs_set.update(devs)
                    add_reason(f"kernel/VERSIONS.env ({backend}): kernel+rootfs for {devs}")
                if strict_all_k:
                    kernel_set.update(verified_devices)
                    rootfs_set.update(verified_devices)
                    add_reason("kernel/VERSIONS.env (unclassified): fail-closed kernel+rootfs for all verified devices")
                elif shared_k:
                    targets = rep_devices if is_pr else verified_devices
                    kernel_set.update(targets)
                    rootfs_set.update(targets)
                    add_reason(f"kernel/VERSIONS.env (shared kernel): kernel+rootfs for {targets}")
                if all_r:
                    rootfs_set.update(verified_devices)
                    add_reason("kernel/VERSIONS.env (rootfs/docker): rootfs for all verified devices")
                for dev in sorted(extra_r):
                    if dev in verified_set:
                        rootfs_set.add(dev)
                        add_reason(f"kernel/VERSIONS.env ({dev} metadata): rootfs for {dev}")
                continue

            if path == "kernel/merge_fragment.py":
                devs = devices_for_backend("mainline")
                kernel_set.update(devs)
                rootfs_set.update(devs)
                add_reason(f"kernel/merge_fragment.py: mainline kernel+rootfs for {devs}")
                continue

            if path == "kernel/resolve_manifest_refs.py":
                devs = devices_for_backend("grapheneos-6.18")
                kernel_set.update(devs)
                rootfs_set.update(devs)
                add_reason(f"kernel/resolve_manifest_refs.py: grapheneos-6.18 kernel+rootfs for {devs}")
                continue

            if path == "kernel/apply_patches.py":
                devs = [d for d in verified_devices if infos[d].kernel_backend != "mainline"]
                kernel_set.update(devs)
                rootfs_set.update(devs)
                add_reason(f"kernel/apply_patches.py: Kleaf kernel+rootfs for {devs}")
                continue

            if len(parts) >= 3 and parts[1] == "patches":
                if len(parts) == 3 and parts[2].endswith(".patch"):
                    devs = devices_for_backend("grapheneos-6.1")
                    kernel_set.update(devs)
                    rootfs_set.update(devs)
                    add_reason(f"kernel/patches/*.patch: grapheneos-6.1 kernel+rootfs for {devs}")
                elif len(parts) >= 4:
                    backend = parts[2]
                    devs = devices_for_backend(backend)
                    kernel_set.update(devs)
                    rootfs_set.update(devs)
                    add_reason(f"kernel/patches/{backend}/: kernel+rootfs for {devs}")
                else:
                    targets = rep_devices if is_pr else verified_devices
                    kernel_set.update(targets)
                    rootfs_set.update(targets)
                    add_reason(f"{path}: shared kernel+rootfs for {targets}")
                continue

            targets = rep_devices if is_pr else verified_devices
            kernel_set.update(targets)
            rootfs_set.update(targets)
            add_reason(f"{path}: shared kernel+rootfs for {targets}")
            continue

        # 3. Initramfs
        if parts[0] == "initramfs":
            targets = rep_devices if is_pr else verified_devices
            kernel_set.update(targets)
            rootfs_set.update(targets)
            add_reason(f"initramfs/: kernel+rootfs for {targets}")
            continue

        # 4. Rootfs (Debian vs Arch)
        if parts[0] == "rootfs":
            if len(parts) >= 2 and parts[1] == "arch":
                if arch_verified:
                    arch_set.update(arch_verified)
                    add_reason(f"rootfs/arch/: Arch rootfs-only for {arch_verified}")
                else:
                    add_reason("rootfs/arch/: Arch-only (verified by unit checks; manual dispatch builds Arch images)")
                continue
            rootfs_set.update(verified_devices)
            if arch_verified:
                arch_set.update(arch_verified)
            add_reason("rootfs/: rootfs-only for all verified devices")
            continue

        # 5. Packages and APT/Pacman repo config consumed by Debian/Arch rootfs
        if parts[0] == "packages":
            rootfs_set.update(verified_devices)
            if arch_verified:
                arch_set.update(arch_verified)
            add_reason("packages/: Debian & Arch rootfs-only for verified devices")
            continue
        if parts[0] == "apt":
            rootfs_set.update(verified_devices)
            add_reason("apt/: Debian rootfs-only for all verified devices")
            continue
        if parts[0] == "pacman":
            if arch_verified:
                arch_set.update(arch_verified)
                add_reason(f"pacman/: Arch rootfs-only for {arch_verified}")
            continue

        # 6. Tools consumed by boot images or rootfs runtimes
        if parts[0] == "tools" and len(parts) >= 2:
            if path == "tools/avb_footer.py":
                devs = [d for d in verified_devices if infos[d].avb_hash_footer]
                kernel_set.update(devs)
                rootfs_set.update(devs)
                add_reason(f"tools/avb_footer.py: AVB kernel+rootfs for {devs}")
                continue
            if path == "tools/ci_plan.py":
                targets = rep_devices if is_pr else verified_devices
                kernel_set.update(targets)
                rootfs_set.update(verified_devices)
                if arch_verified:
                    arch_set.update(arch_verified)
                add_reason(f"tools/ci_plan.py: kernel {targets} + all verified rootfs")
                continue
            if parts[1] in RUNTIME_SUBSYSTEMS:
                subsys = parts[1]
                # tools/lm/build.sh compiles shared shims from tools/tpu/.
                needed = ("tpu", "lm") if subsys == "tpu" else (subsys,)
                devs = [d for d in verified_devices if any(r in infos[d].runtimes for r in needed)]
                rootfs_set.update(devs)
                arch_set.update(d for d in devs if d in arch_verified_set)
                add_reason(f"tools/{subsys}/: rootfs-only for {devs}")
                continue

        # 7. CI workflow itself
        if path == ".github/workflows/ci.yml":
            targets = rep_devices if is_pr else verified_devices
            kernel_set.update(targets)
            rootfs_set.update(verified_devices)
            if arch_verified:
                arch_set.update(arch_verified)
            add_reason(f".github/workflows/ci.yml: kernel {targets} + all verified rootfs")
            continue

    # Every rebuilt kernel also rebuilds its matching rootfs (and Arch rootfs if Arch-verified).
    rootfs_set.update(kernel_set)
    arch_set.update(d for d in kernel_set if d in arch_verified_set)

    ordered_kernel = [d for d in verified_devices if d in kernel_set]
    ordered_rootfs = [d for d in verified_devices if d in rootfs_set]
    ordered_arch = [d for d in arch_verified if d in arch_set]
    return ordered_kernel, ordered_rootfs, ordered_arch, reasons


def _git_changed_files(repo_root: pathlib.Path, base_ref: str, head_ref: str) -> list[str] | None:
    """Return unquoted changed file paths using NUL-delimited `git diff --name-only -z`."""
    res = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", base_ref, head_ref],
        cwd=repo_root,
        capture_output=True,
    )
    if res.returncode != 0:
        return None
    paths: list[str] = []
    for raw in res.stdout.split(b"\x00"):
        if not raw:
            continue
        paths.append(raw.decode("utf-8", errors="surrogateescape"))
    return paths


def _git_versions_diff(repo_root: pathlib.Path, base_ref: str, head_ref: str) -> str | None:
    res = subprocess.run(
        ["git", "diff", "-U0", base_ref, head_ref, "--", "kernel/VERSIONS.env"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def _git_ref_exists(repo_root: pathlib.Path, ref: str) -> bool:
    if not ref or ref == "0000000000000000000000000000000000000000":
        return False
    res = subprocess.run(
        ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
    )
    return res.returncode == 0


def plan_automatic_ci(
    repo_root: pathlib.Path,
    *,
    event: str,
    ref: str,
    verified_devices: list[str],
    verified_arch_devices: list[str] | None = None,
    event_before: str = "",
    changed_files: list[str] | None = None,
    versions_diff: str | None = None,
) -> dict[str, object]:
    """Compute the automatic (`push` / `pull_request`) CI build plan."""
    infos = load_device_info(repo_root, verified_devices)
    arch_verified = list(verified_arch_devices or [])

    if ref.startswith("refs/tags/v"):
        return {
            "kernel_devices": list(verified_devices),
            "rootfs_devices": list(verified_devices),
            "arch_devices": list(arch_verified),
            "run_build": True,
            "run_debian_build": True,
            "run_arch_build": bool(arch_verified),
            "package_sources": True,
            "reasons": ["release tag: full clean build with corresponding sources"],
        }

    if event not in ("push", "pull_request") or (event == "push" and ref != "refs/heads/master"):
        return {
            "kernel_devices": [],
            "rootfs_devices": [],
            "arch_devices": [],
            "run_build": False,
            "run_debian_build": False,
            "run_arch_build": False,
            "package_sources": False,
            "reasons": [f"{event} on {ref}: static checks only"],
        }

    if changed_files is None:
        base_ref: str | None = None
        if event == "push":
            if _git_ref_exists(repo_root, event_before):
                base_ref = event_before
        elif event == "pull_request":
            if _git_ref_exists(repo_root, "HEAD^1"):
                base_ref = "HEAD^1"

        if base_ref is None:
            return {
                "kernel_devices": list(verified_devices),
                "rootfs_devices": list(verified_devices),
                "arch_devices": list(arch_verified),
                "run_build": True,
                "run_debian_build": True,
                "run_arch_build": bool(arch_verified),
                "package_sources": False,
                "reasons": ["diff base unavailable: fail-closed full build"],
            }

        changed_files = _git_changed_files(repo_root, base_ref, "HEAD")
        if changed_files is None:
            return {
                "kernel_devices": list(verified_devices),
                "rootfs_devices": list(verified_devices),
                "arch_devices": list(arch_verified),
                "run_build": True,
                "run_debian_build": True,
                "run_arch_build": bool(arch_verified),
                "package_sources": False,
                "reasons": ["git diff failed: fail-closed full build"],
            }
        if "kernel/VERSIONS.env" in changed_files and versions_diff is None:
            versions_diff = _git_versions_diff(repo_root, base_ref, "HEAD")

    kernel_devices, rootfs_devices, arch_devices, reasons = classify_changed_files_full(
        changed_files,
        verified_devices,
        infos,
        event=event,
        versions_diff=versions_diff,
        verified_arch_devices=arch_verified,
    )
    return {
        "kernel_devices": kernel_devices,
        "rootfs_devices": rootfs_devices,
        "arch_devices": arch_devices,
        "run_build": bool(kernel_devices),
        "run_debian_build": bool(rootfs_devices),
        "run_arch_build": bool(arch_devices),
        "package_sources": False,
        "reasons": reasons or ["no build-relevant files changed"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute scoped CI build matrices.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Emit JSON CI plan for push/pull_request events.")
    p_plan.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT)
    p_plan.add_argument("--event", required=True)
    p_plan.add_argument("--ref", required=True)
    p_plan.add_argument("--verified-devices", required=True, help="JSON array of verified device codenames")
    p_plan.add_argument("--verified-arch-devices", default="[]", help="JSON array of Arch-verified device codenames")
    p_plan.add_argument("--event-before", default="")

    args = parser.parse_args(argv)
    verified_devices = json.loads(args.verified_devices)
    verified_arch_devices = json.loads(args.verified_arch_devices)
    result = plan_automatic_ci(
        args.repo_root,
        event=args.event,
        ref=args.ref,
        verified_devices=verified_devices,
        verified_arch_devices=verified_arch_devices,
        event_before=args.event_before,
    )
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
