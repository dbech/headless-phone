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
HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
TOP_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]+:")
JOB_DEF_RE = re.compile(r"^  ([a-zA-Z0-9_-]+):\s*(?:#.*)?$")
CHECKS_STEPS_HEADER_RE = re.compile(r"^    steps:\s*(?:#.*)?$")
CHECKS_FOUR_SPACE_PROP_RE = re.compile(r"^    [a-zA-Z0-9_-]+:")
CHECKS_STEP_START_RE = re.compile(r"^      -\s+")
STEP_ID_RE = re.compile(r"^\s+(?:-\s+)?id:\s*['\"]?([a-zA-Z0-9_-]+)['\"]?\s*(?:#.*)?$")

DEBIAN_ONLY_PACKAGE_PATHS = frozenset({
    "packages/btop/build-deb.sh",
    "packages/device/build-deb.sh",
    "packages/kernel/build-deb.sh",
    "packages/system/build-deb.sh",
    "packages/migrate/headless-migrate-apt",
    "packages/migrate/headless_apt_migrate.py",
})
ARCH_ONLY_PACKAGE_PATHS = frozenset({
    "packages/_arch_pkg.py",
    "packages/btop/build-arch-pkg.sh",
    "packages/device/build-arch-pkg.sh",
    "packages/kernel/build-arch-pkg.sh",
    "packages/system/build-arch-pkg.sh",
    "packages/migrate/headless-migrate-pacman",
    "packages/migrate/headless_pacman_migrate.py",
})
CHECKS_ONLY_PACKAGE_PATHS = frozenset({
    "packages/btop/update_upstream.py",
})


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

    On current master (`raven`, `oriole`, `pdx223`, `rango`, `flame`), this selects:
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


def _map_ci_workflow_lines(ci_text: str) -> tuple[list[str], set[int], set[str], bool, bool, int | None]:
    """Map 1-based line numbers in ci.yml to owning top-level job names (or '<top>'),
    plus the set of protected `checks:plan` lines (all job-level `checks` properties
    before/after `steps:`, and all `checks` steps up through the end of `id: plan`).

    Returns `(owners, plan_lines, seen_jobs, saw_plan_step, saw_unknown_job_syntax, plan_step_end)`.
    """
    lines = ci_text.splitlines()
    owners: list[str] = ["<top>"] * (len(lines) + 1)
    in_jobs = False
    cur_job = "<top>"
    seen_jobs: set[str] = set()
    saw_unknown_job_syntax = False
    plan_lines: set[int] = set()
    in_checks_steps = False
    checks_start_line: int | None = None
    cur_step_start: int | None = None
    cur_step_is_plan = False
    saw_plan_step = False
    plan_step_end: int | None = None

    def _flush_step(end_line: int) -> None:
        nonlocal cur_step_start, cur_step_is_plan, saw_plan_step, plan_step_end
        if cur_step_is_plan and cur_step_start is not None:
            saw_plan_step = True
            plan_step_end = end_line
            plan_lines.update(range(cur_step_start, end_line + 1))
        cur_step_start = None
        cur_step_is_plan = False

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not in_jobs:
            if re.match(r"^jobs:\s*(?:#.*)?$", line):
                in_jobs = True
            owners[idx] = "<top>"
            continue
        if line and not line[0].isspace() and not stripped.startswith("#"):
            _flush_step(idx - 1)
            in_jobs = False
            cur_job = "<top>"
            in_checks_steps = False
            owners[idx] = "<top>"
            continue
        # Detect any 2-space job-level line under `jobs:` (including commented headers).
        if line.startswith("  ") and len(line) > 2 and not line[2].isspace() and not stripped.startswith("#"):
            jm = JOB_DEF_RE.match(line)
            if jm:
                _flush_step(idx - 1)
                cur_job = jm.group(1)
                seen_jobs.add(cur_job)
                in_checks_steps = False
                if cur_job == "checks" and checks_start_line is None:
                    checks_start_line = idx
            else:
                saw_unknown_job_syntax = True
        owners[idx] = cur_job
        if cur_job == "checks":
            # Any 4-space non-comment line under `checks:` is a job-level property (or unfamiliar syntax).
            if line.startswith("    ") and len(line) > 4 and not line[4].isspace() and not stripped.startswith("#"):
                _flush_step(idx - 1)
                if CHECKS_STEPS_HEADER_RE.match(line):
                    in_checks_steps = True
                else:
                    # Protect every job-level property (including inline values like `env: {...}`,
                    # `if: false`, `permissions: read-all`, `defaults: {...}`) before or after `steps:`.
                    in_checks_steps = False
                    plan_lines.add(idx)
            elif not in_checks_steps:
                plan_lines.add(idx)
            else:
                if CHECKS_STEP_START_RE.match(line):
                    _flush_step(idx - 1)
                    cur_step_start = idx
                    cur_step_is_plan = False
                sm = STEP_ID_RE.match(line)
                if sm and sm.group(1) == "plan":
                    cur_step_is_plan = True
    _flush_step(len(lines))
    # Protect every step prior to (and including) `id: plan` (e.g. `actions/checkout` fetch-depth: 0).
    if saw_plan_step and checks_start_line is not None and plan_step_end is not None:
        plan_lines.update(range(checks_start_line, plan_step_end + 1))
    return owners, plan_lines, seen_jobs, saw_plan_step, saw_unknown_job_syntax, plan_step_end


def classify_ci_workflow_diff(
    ci_text: str | None,
    diff_text: str | None,
    base_ci_text: str | None = None,
) -> tuple[bool, bool, bool, list[str]]:
    """Classify changed hunks in `.github/workflows/ci.yml` by owning YAML job.

    Returns `(shared_kernels, all_rootfs, all_arch, touched_sections)`.
    Fails closed (`shared_kernels=True, all_rootfs=True, all_arch=True`) when the
    diff/file is unavailable, unparseable, lacks unambiguous `kernel` / `checks:plan`
    structure, deletes structural job/top-level/`id: plan` lines, splits the planner
    step, touches top-level workflow config, touches `kernel`, touches `checks`
    metadata/pre-plan/plan lines (in either old or new revision), or touches an
    unknown job.
    """
    if ci_text is None or diff_text is None:
        return True, True, True, ["<unclassified>"]

    owners, plan_lines, seen_jobs, saw_plan_step, saw_unknown_job_syntax, plan_step_end = _map_ci_workflow_lines(ci_text)
    max_line = len(owners) - 1
    if max_line <= 0:
        return True, True, True, ["<empty>"]
    if saw_unknown_job_syntax or not saw_plan_step or "kernel" not in seen_jobs:
        return True, True, True, ["<unverified-structure>"]

    old_owners: list[str] | None = None
    old_plan_lines: set[int] = set()
    old_max_line = 0
    if base_ci_text is not None:
        old_owners, old_plan_lines, old_seen_jobs, old_saw_plan, old_unknown, _ = _map_ci_workflow_lines(base_ci_text)
        old_max_line = len(old_owners) - 1
        if old_max_line <= 0 or old_unknown or not old_saw_plan or "kernel" not in old_seen_jobs:
            return True, True, True, ["<unverified-base-structure>"]

    touched_new: set[int] = set()
    touched_old: set[int] = set()
    saw_hunk = False
    cur_hunk_new_lines: set[int] = set()
    cur_hunk_adds_step = False
    cur_hunk_dels_step = False
    cur_hunk_dels_non_step = False
    cur_hunk_dels_checks_prop = False

    def _check_single_rev_hunk_guards() -> str | None:
        # When base_ci_text is unavailable (direct 2-arg API), guard against edits
        # that move lines out of `checks:plan` or delete protected `checks` job properties.
        if old_owners is not None:
            return None
        touches_checks = any(owners[pos] == "checks" for pos in cur_hunk_new_lines)
        if touches_checks and cur_hunk_dels_checks_prop:
            return "<checks-prop-delete>"
        if (
            plan_step_end is not None
            and (plan_step_end + 1) in cur_hunk_new_lines
            and cur_hunk_adds_step
            and (not cur_hunk_dels_step or cur_hunk_dels_non_step)
        ):
            return "<plan-boundary-step>"
        return None

    for line in diff_text.splitlines():
        if line.startswith("@@"):
            if saw_hunk:
                guard_reason = _check_single_rev_hunk_guards()
                if guard_reason is not None:
                    return True, True, True, [guard_reason]
            m = HUNK_HEADER_RE.match(line)
            if not m:
                return True, True, True, ["<malformed-hunk>"]
            saw_hunk = True
            cur_hunk_new_lines = set()
            cur_hunk_adds_step = False
            cur_hunk_dels_step = False
            cur_hunk_dels_non_step = False
            cur_hunk_dels_checks_prop = False
            old_start = int(m.group(1))
            old_count = int(m.group(2)) if m.group(2) is not None else 1
            new_start = int(m.group(3))
            new_count = int(m.group(4)) if m.group(4) is not None else 1

            if old_owners is not None:
                if old_count == 0:
                    for pos in (old_start, old_start + 1):
                        if 1 <= pos <= old_max_line:
                            touched_old.add(pos)
                        elif pos != 0:
                            return True, True, True, ["<base-boundary>"]
                else:
                    for pos in range(old_start, old_start + old_count):
                        if 1 <= pos <= old_max_line:
                            touched_old.add(pos)
                        else:
                            return True, True, True, ["<base-oob>"]

            if new_count == 0:
                # Pure deletion: inspect both neighboring lines so boundary edits fail closed.
                for pos in (new_start, new_start + 1):
                    if 1 <= pos <= max_line:
                        touched_new.add(pos)
                        cur_hunk_new_lines.add(pos)
                    else:
                        return True, True, True, ["<boundary>"]
            else:
                for pos in range(new_start, new_start + new_count):
                    if 1 <= pos <= max_line:
                        touched_new.add(pos)
                        cur_hunk_new_lines.add(pos)
                    else:
                        return True, True, True, ["<oob>"]
        elif line.startswith("+") and not line.startswith("+++ "):
            added = line[1:]
            if CHECKS_STEP_START_RE.match(added):
                cur_hunk_adds_step = True
        elif line.startswith("-") and not line.startswith("--- "):
            deleted = line[1:]
            if deleted:
                if CHECKS_STEP_START_RE.match(deleted):
                    cur_hunk_dels_step = True
                else:
                    cur_hunk_dels_non_step = True
                if CHECKS_FOUR_SPACE_PROP_RE.match(deleted) and not CHECKS_STEPS_HEADER_RE.match(deleted):
                    cur_hunk_dels_checks_prop = True
                if TOP_KEY_RE.match(deleted) or JOB_DEF_RE.match(deleted):
                    return True, True, True, ["<structural-delete>"]
                if deleted.startswith("  ") and len(deleted) > 2 and not deleted[2].isspace() and not deleted.lstrip().startswith("#"):
                    return True, True, True, ["<structural-delete>"]
                sm = STEP_ID_RE.match(deleted)
                if sm and sm.group(1) == "plan":
                    return True, True, True, ["<plan-id-delete>"]

    if not saw_hunk:
        # Empty diff (e.g. mode-only) or missing hunk markers -> fail closed safely.
        return True, True, True, ["<no-hunks>"]
    guard_reason = _check_single_rev_hunk_guards()
    if guard_reason is not None:
        return True, True, True, [guard_reason]

    sections: list[str] = []
    shared_k = False
    all_r = False
    all_a = False

    def _record_line(owner_map: list[str], p_lines: set[int], lineno: int) -> None:
        nonlocal shared_k, all_r, all_a
        sec = owner_map[lineno]
        if sec == "checks" and lineno in p_lines:
            sec = "checks:plan"
        if sec not in sections:
            sections.append(sec)
        if sec in ("rootfs", "rootfs-verify"):
            all_r = True
        elif sec in ("rootfs-arch", "rootfs-arch-verify"):
            all_a = True
        elif sec in ("release", "publish-release-apt-r2", "publish-release-pacman-r2", "checks"):
            pass
        else:
            # `<top>`, `kernel`, `checks:plan`, or any unrecognized job fails closed.
            shared_k = True
            all_r = True
            all_a = True

    if old_owners is not None:
        for lineno in sorted(touched_old):
            _record_line(old_owners, old_plan_lines, lineno)
    for lineno in sorted(touched_new):
        _record_line(owners, plan_lines, lineno)

    return shared_k, all_r, all_a, sections


def classify_changed_files(
    changed_files: list[str],
    verified_devices: list[str],
    infos: dict[str, DeviceInfo],
    *,
    event: str,
    versions_diff: str | None = None,
    verified_arch_devices: list[str] | None = None,
    ci_yml_diff: str | None = None,
    ci_yml_text: str | None = None,
    base_ci_yml_text: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Map changed repo paths to ordered `(kernel_devices, rootfs_devices, reasons)`."""
    kernel_devices, rootfs_devices, _, reasons = classify_changed_files_full(
        changed_files,
        verified_devices,
        infos,
        event=event,
        versions_diff=versions_diff,
        verified_arch_devices=verified_arch_devices,
        ci_yml_diff=ci_yml_diff,
        ci_yml_text=ci_yml_text,
        base_ci_yml_text=base_ci_yml_text,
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
    ci_yml_diff: str | None = None,
    ci_yml_text: str | None = None,
    base_ci_yml_text: str | None = None,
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

            if path in ("kernel/merge_fragment.py", "kernel/mainline-trim.fragment"):
                devs = devices_for_backend("mainline")
                kernel_set.update(devs)
                rootfs_set.update(devs)
                add_reason(f"{path}: mainline kernel+rootfs for {devs}")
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
            if path in CHECKS_ONLY_PACKAGE_PATHS:
                add_reason(f"{path}: updater/check-only (0 image builds)")
                continue
            if path in DEBIAN_ONLY_PACKAGE_PATHS:
                rootfs_set.update(verified_devices)
                add_reason(f"{path}: Debian rootfs-only for all verified devices")
                continue
            if path in ARCH_ONLY_PACKAGE_PATHS:
                if arch_verified:
                    arch_set.update(arch_verified)
                    add_reason(f"{path}: Arch rootfs-only for {arch_verified}")
                continue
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

        # 7. CI workflow and rootfs composite actions
        if path.startswith(".github/actions/build-rootfs-debian/"):
            rootfs_set.update(verified_devices)
            add_reason(".github/actions/build-rootfs-debian/: Debian rootfs-only for all verified devices")
            continue
        if path.startswith(".github/actions/build-rootfs-arch/"):
            if arch_verified:
                arch_set.update(arch_verified)
                add_reason(f".github/actions/build-rootfs-arch/: Arch rootfs-only for {arch_verified}")
            continue
        if path.startswith(".github/actions/"):
            targets = rep_devices if is_pr else verified_devices
            kernel_set.update(targets)
            rootfs_set.update(verified_devices)
            if arch_verified:
                arch_set.update(arch_verified)
            add_reason(f"{path}: shared GitHub action -> kernel {targets} + all verified rootfs")
            continue
        if path == ".github/workflows/ci.yml":
            shared_k, all_r, all_a, sections = classify_ci_workflow_diff(
                ci_yml_text,
                ci_yml_diff,
                base_ci_text=base_ci_yml_text,
            )
            sec_label = ",".join(sections)
            if shared_k:
                targets = rep_devices if is_pr else verified_devices
                kernel_set.update(targets)
                rootfs_set.update(verified_devices)
                if arch_verified:
                    arch_set.update(arch_verified)
                add_reason(f".github/workflows/ci.yml ({sec_label}): kernel {targets} + all verified rootfs")
            else:
                if all_r:
                    rootfs_set.update(verified_devices)
                if all_a and arch_verified:
                    arch_set.update(arch_verified)
                add_reason(f".github/workflows/ci.yml ({sec_label}): job-scoped (0 kernels)")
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


def _git_file_diff(repo_root: pathlib.Path, base_ref: str, head_ref: str, rel_path: str) -> str | None:
    res = subprocess.run(
        ["git", "diff", "-U0", base_ref, head_ref, "--", rel_path],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def _git_file_at_ref(repo_root: pathlib.Path, ref: str, rel_path: str) -> str | None:
    res = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def _git_versions_diff(repo_root: pathlib.Path, base_ref: str, head_ref: str) -> str | None:
    return _git_file_diff(repo_root, base_ref, head_ref, "kernel/VERSIONS.env")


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
    ci_yml_diff: str | None = None,
    ci_yml_text: str | None = None,
    base_ci_yml_text: str | None = None,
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
        if ".github/workflows/ci.yml" in changed_files:
            if ci_yml_diff is None:
                ci_yml_diff = _git_file_diff(repo_root, base_ref, "HEAD", ".github/workflows/ci.yml")
            if ci_yml_text is None:
                ci_path = repo_root / ".github" / "workflows" / "ci.yml"
                if ci_path.is_file():
                    ci_yml_text = ci_path.read_text(encoding="utf-8")
            if base_ci_yml_text is None:
                base_ci_yml_text = _git_file_at_ref(repo_root, base_ref, ".github/workflows/ci.yml")
                if base_ci_yml_text is None:
                    return {
                        "kernel_devices": list(verified_devices),
                        "rootfs_devices": list(verified_devices),
                        "arch_devices": list(arch_verified),
                        "run_build": True,
                        "run_debian_build": True,
                        "run_arch_build": bool(arch_verified),
                        "package_sources": False,
                        "reasons": ["base ci.yml unavailable: fail-closed full build"],
                    }

    kernel_devices, rootfs_devices, arch_devices, reasons = classify_changed_files_full(
        changed_files,
        verified_devices,
        infos,
        event=event,
        versions_diff=versions_diff,
        verified_arch_devices=arch_verified,
        ci_yml_diff=ci_yml_diff,
        ci_yml_text=ci_yml_text,
        base_ci_yml_text=base_ci_yml_text,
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
