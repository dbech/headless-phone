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

from tools import distros as distro_registry  # noqa: E402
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
SHARED_BIONIC_RUNTIME_PATHS = frozenset({
    "tools/_bionic_common.sh",
    "tools/_bionic_common.h",
})
SHARED_RUNTIME_FILE_CONSUMERS: dict[str, tuple[str, ...]] = {
    "tools/lm/shim_log.c": ("lm", "tpu"),
    "tools/sensors/shim_nobinder.c": ("sensors", "gnss"),
}
ROOTFS_BOTH_ACTIONS = (
    ".github/actions/prepare-boot-bundle/",
    ".github/actions/scripts/verify-rootfs-image.sh",
    ".github/actions/scripts/fetch-live-btop.sh",
)
ARCH_ONLY_ACTIONS = (
    ".github/actions/build-rootfs-arch/",
    ".github/actions/scripts/verify-arch-release-sources.sh",
)
CHECKS_ONLY_ACTIONS = (
    ".github/actions/publish-r2-repo/",
    ".github/actions/scripts/stage-dedup.sh",
    ".github/actions/scripts/btop-ci-build.sh",
    ".github/actions/scripts/gh-btop-lookup.py",
    ".github/actions/scripts/alarm-chroot.sh",
)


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


def classify_ci_workflow_diff_by_distro(
    ci_text: str | None,
    diff_text: str | None,
    base_ci_text: str | None = None,
    *,
    registry: distro_registry.DistroRegistry | None = None,
) -> tuple[bool, dict[str, bool], list[str]]:
    """Classify changed hunks in `.github/workflows/ci.yml` by owning YAML job.

    Returns `(shared_kernels, distro_all_map, touched_sections)`.
    Fails closed (`shared_kernels=True`, all distros True) when the diff/file is
    unavailable, unparseable, lacks unambiguous `kernel` / `checks:plan` structure,
    deletes structural job/top-level/`id: plan` lines, splits the planner step,
    touches top-level workflow config, touches `kernel`, touches `checks`
    metadata/pre-plan/plan lines (in either old or new revision), or touches an
    unknown job.
    """
    reg = registry or distro_registry.REGISTRY
    all_true = {d: True for d in reg.order}

    if ci_text is None or diff_text is None:
        return True, dict(all_true), ["<unclassified>"]

    owners, plan_lines, seen_jobs, saw_plan_step, saw_unknown_job_syntax, plan_step_end = _map_ci_workflow_lines(ci_text)
    max_line = len(owners) - 1
    if max_line <= 0:
        return True, dict(all_true), ["<empty>"]
    if saw_unknown_job_syntax or not saw_plan_step or "kernel" not in seen_jobs:
        return True, dict(all_true), ["<unverified-structure>"]

    old_owners: list[str] | None = None
    old_plan_lines: set[int] = set()
    old_max_line = 0
    if base_ci_text is not None:
        old_owners, old_plan_lines, old_seen_jobs, old_saw_plan, old_unknown, _ = _map_ci_workflow_lines(base_ci_text)
        old_max_line = len(old_owners) - 1
        if old_max_line <= 0 or old_unknown or not old_saw_plan or "kernel" not in old_seen_jobs:
            return True, dict(all_true), ["<unverified-base-structure>"]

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
                    return True, dict(all_true), [guard_reason]
            m = HUNK_HEADER_RE.match(line)
            if not m:
                return True, dict(all_true), ["<malformed-hunk>"]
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
                            return True, dict(all_true), ["<base-boundary>"]
                else:
                    for pos in range(old_start, old_start + old_count):
                        if 1 <= pos <= old_max_line:
                            touched_old.add(pos)
                        else:
                            return True, dict(all_true), ["<base-oob>"]

            if new_count == 0:
                # Pure deletion: inspect both neighboring lines so boundary edits fail closed.
                for pos in (new_start, new_start + 1):
                    if 1 <= pos <= max_line:
                        touched_new.add(pos)
                        cur_hunk_new_lines.add(pos)
                    else:
                        return True, dict(all_true), ["<boundary>"]
            else:
                for pos in range(new_start, new_start + new_count):
                    if 1 <= pos <= max_line:
                        touched_new.add(pos)
                        cur_hunk_new_lines.add(pos)
                    else:
                        return True, dict(all_true), ["<oob>"]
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
                    return True, dict(all_true), ["<structural-delete>"]
                if deleted.startswith("  ") and len(deleted) > 2 and not deleted[2].isspace() and not deleted.lstrip().startswith("#"):
                    return True, dict(all_true), ["<structural-delete>"]
                sm = STEP_ID_RE.match(deleted)
                if sm and sm.group(1) == "plan":
                    return True, dict(all_true), ["<plan-id-delete>"]

    if not saw_hunk:
        # Empty diff (e.g. mode-only) or missing hunk markers -> fail closed safely.
        return True, dict(all_true), ["<no-hunks>"]
    guard_reason = _check_single_rev_hunk_guards()
    if guard_reason is not None:
        return True, dict(all_true), [guard_reason]

    # Separate per-distro jobs (e.g. rootfs-arch, rootfs-arch-verify) vs unified rootfs/rootfs-verify.
    has_separate_distro_jobs = any(
        f"rootfs-{d}" in seen_jobs or f"rootfs-{d}-verify" in seen_jobs for d in reg.non_default_distros
    )
    distro_job_map: dict[str, str] = {}
    for d in reg.non_default_distros:
        distro_job_map[f"rootfs-{d}"] = d
        distro_job_map[f"rootfs-{d}-verify"] = d

    sections: list[str] = []
    shared_k = False
    distro_all: dict[str, bool] = {d: False for d in reg.order}

    def _record_line(owner_map: list[str], p_lines: set[int], lineno: int) -> None:
        nonlocal shared_k
        sec = owner_map[lineno]
        if sec == "checks" and lineno in p_lines:
            sec = "checks:plan"
        if sec not in sections:
            sections.append(sec)
        if sec in ("rootfs", "rootfs-verify"):
            if has_separate_distro_jobs:
                distro_all[reg.default_distro] = True
            else:
                for d in reg.order:
                    distro_all[d] = True
        elif sec == "base-rootfs-debian":
            distro_all[reg.default_distro] = True
        elif sec == "base-rootfs-arch":
            if "arch" in distro_all:
                distro_all["arch"] = True
        elif sec in ("device-pkgs", "device-pkgs-verify", "verify-device-install"):
            for d in reg.order:
                distro_all[d] = True
        elif sec in distro_job_map:
            distro_all[distro_job_map[sec]] = True
        elif sec in ("sign-release-device-pkgs", "release", "checks") or sec.startswith("publish-release-"):
            pass
        else:
            # `<top>`, `kernel`, `checks:plan`, or any unrecognized job fails closed.
            shared_k = True
            for d in reg.order:
                distro_all[d] = True

    if old_owners is not None:
        for lineno in sorted(touched_old):
            _record_line(old_owners, old_plan_lines, lineno)
    for lineno in sorted(touched_new):
        _record_line(owners, plan_lines, lineno)

    return shared_k, distro_all, sections


def classify_ci_workflow_diff(
    ci_text: str | None,
    diff_text: str | None,
    base_ci_text: str | None = None,
) -> tuple[bool, bool, bool, list[str]]:
    """Backward-compatible wrapper returning `(shared_kernels, all_debian, all_arch, touched_sections)`."""
    shared_k, distro_all, sections = classify_ci_workflow_diff_by_distro(
        ci_text, diff_text, base_ci_text=base_ci_text
    )
    return shared_k, distro_all.get("debian", False), distro_all.get("arch", False), sections


def build_rootfs_matrix(
    distro_devices: dict[str, list[str]],
    *,
    registry: distro_registry.DistroRegistry | None = None,
) -> list[dict[str, str]]:
    """Flatten `{distro: [devices...]}` into deterministic GitHub Actions matrix include entries."""
    reg = registry or distro_registry.REGISTRY
    entries: list[dict[str, str]] = []
    for d in reg.order:
        spec = reg.get(d)
        for dev in distro_devices.get(d, []):
            entries.append({"distro": d, "device": dev, "rootfs_subdir": spec.rootfs_subdir})
    return entries


def classify_changed_files_by_distro(
    changed_files: list[str],
    verified_devices: list[str],
    infos: dict[str, DeviceInfo],
    *,
    event: str,
    versions_diff: str | None = None,
    verified_distro_devices: dict[str, list[str]] | None = None,
    ci_yml_diff: str | None = None,
    ci_yml_text: str | None = None,
    base_ci_yml_text: str | None = None,
    registry: distro_registry.DistroRegistry | None = None,
) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """Map changed repo paths to `(kernel_devices, {distro: [devices...]}, reasons)` across all registered distros."""
    reg = registry or distro_registry.REGISTRY
    verified_set = set(verified_devices)
    verified_by_distro: dict[str, list[str]] = {}
    verified_sets_by_distro: dict[str, set[str]] = {}
    for d in reg.order:
        if verified_distro_devices is not None and d in verified_distro_devices:
            devs = list(verified_distro_devices[d])
        elif d == reg.default_distro:
            devs = list(verified_devices)
        else:
            devs = []
        verified_by_distro[d] = devs
        verified_sets_by_distro[d] = set(devs)

    is_pr = event == "pull_request"
    rep_devices = select_representative_pr_devices(verified_devices, infos)

    kernel_set: set[str] = set()
    distro_sets: dict[str, set[str]] = {d: set() for d in reg.order}
    reasons: list[str] = []

    def add_reason(msg: str) -> None:
        if msg not in reasons:
            reasons.append(msg)

    def devices_for_backend(backend: str) -> list[str]:
        return [d for d in verified_devices if infos[d].kernel_backend == backend]

    def mark_all_distros_for_devices(devs: list[str] | set[str]) -> None:
        for d in reg.order:
            distro_sets[d].update(dev for dev in devs if dev in verified_sets_by_distro[d])

    def mark_all_verified_distros() -> None:
        for d in reg.order:
            distro_sets[d].update(verified_by_distro[d])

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
            top_sub = parts[2]
            if top_sub in reg.non_default_distros:
                if dev in verified_sets_by_distro[top_sub]:
                    distro_sets[top_sub].add(dev)
                    add_reason(f"devices/{dev}/{top_sub}/: {reg.get(top_sub).short_label} rootfs-only for {dev}")
                continue
            if rel_dev == "hardware-verification.json":
                continue
            if "/" not in rel_dev and rel_dev.endswith(".md"):
                continue
            if rel_dev.startswith("overlay/"):
                mark_all_distros_for_devices([dev])
                add_reason(f"devices/{dev}/overlay/: rootfs-only for {dev}")
            else:
                kernel_set.add(dev)
                mark_all_distros_for_devices([dev])
                add_reason(f"devices/{dev}/: kernel+rootfs for {dev}")
            continue

        # 2. Kernel tree
        if parts[0] == "kernel":
            if path == "kernel/VERSIONS.env":
                backends, shared_k, strict_all_k, all_r, extra_r = classify_versions_env_diff(versions_diff)
                for backend in sorted(backends):
                    devs = devices_for_backend(backend)
                    kernel_set.update(devs)
                    distro_sets[reg.default_distro].update(devs)
                    add_reason(f"kernel/VERSIONS.env ({backend}): kernel+rootfs for {devs}")
                if strict_all_k:
                    kernel_set.update(verified_devices)
                    distro_sets[reg.default_distro].update(verified_devices)
                    add_reason("kernel/VERSIONS.env (unclassified): fail-closed kernel+rootfs for all verified devices")
                elif shared_k:
                    targets = rep_devices if is_pr else verified_devices
                    kernel_set.update(targets)
                    distro_sets[reg.default_distro].update(targets)
                    add_reason(f"kernel/VERSIONS.env (shared kernel): kernel+rootfs for {targets}")
                if all_r:
                    distro_sets[reg.default_distro].update(verified_by_distro[reg.default_distro])
                    add_reason("kernel/VERSIONS.env (rootfs/docker): rootfs for all verified devices")
                for dev in sorted(extra_r):
                    if dev in verified_set:
                        distro_sets[reg.default_distro].add(dev)
                        add_reason(f"kernel/VERSIONS.env ({dev} metadata): rootfs for {dev}")
                continue

            if path in ("kernel/merge_fragment.py", "kernel/mainline-trim.fragment"):
                devs = devices_for_backend("mainline")
                kernel_set.update(devs)
                mark_all_distros_for_devices(devs)
                add_reason(f"{path}: mainline kernel+rootfs for {devs}")
                continue

            if path == "kernel/resolve_manifest_refs.py":
                devs = devices_for_backend("grapheneos-6.18")
                kernel_set.update(devs)
                mark_all_distros_for_devices(devs)
                add_reason(f"kernel/resolve_manifest_refs.py: grapheneos-6.18 kernel+rootfs for {devs}")
                continue

            if path == "kernel/apply_patches.py":
                devs = [d for d in verified_devices if infos[d].kernel_backend != "mainline"]
                kernel_set.update(devs)
                mark_all_distros_for_devices(devs)
                add_reason(f"kernel/apply_patches.py: Kleaf kernel+rootfs for {devs}")
                continue

            if len(parts) >= 3 and parts[1] == "patches":
                if len(parts) == 3 and parts[2].endswith(".patch"):
                    devs = devices_for_backend("grapheneos-6.1")
                    kernel_set.update(devs)
                    mark_all_distros_for_devices(devs)
                    add_reason(f"kernel/patches/*.patch: grapheneos-6.1 kernel+rootfs for {devs}")
                elif len(parts) >= 4:
                    backend = parts[2]
                    devs = devices_for_backend(backend)
                    kernel_set.update(devs)
                    mark_all_distros_for_devices(devs)
                    add_reason(f"kernel/patches/{backend}/: kernel+rootfs for {devs}")
                else:
                    targets = rep_devices if is_pr else verified_devices
                    kernel_set.update(targets)
                    mark_all_distros_for_devices(targets)
                    add_reason(f"{path}: shared kernel+rootfs for {targets}")
                continue

            targets = rep_devices if is_pr else verified_devices
            kernel_set.update(targets)
            mark_all_distros_for_devices(targets)
            add_reason(f"{path}: shared kernel+rootfs for {targets}")
            continue

        # 3. Initramfs
        if parts[0] == "initramfs":
            targets = rep_devices if is_pr else verified_devices
            kernel_set.update(targets)
            mark_all_distros_for_devices(targets)
            add_reason(f"initramfs/: kernel+rootfs for {targets}")
            continue

        # 4. Rootfs (per-distro rootfs/<distro>/ vs shared rootfs/)
        if parts[0] == "rootfs":
            if len(parts) >= 2 and parts[1] in reg.known_distros:
                target_d = parts[1]
                d_verified = verified_by_distro[target_d]
                if d_verified:
                    distro_sets[target_d].update(d_verified)
                    add_reason(f"rootfs/{target_d}/: {reg.get(target_d).short_label} rootfs-only for {d_verified}")
                else:
                    add_reason(
                        f"rootfs/{target_d}/: {reg.get(target_d).short_label}-only "
                        "(verified by unit checks; manual dispatch builds images)"
                    )
                continue
            mark_all_verified_distros()
            add_reason("rootfs/: rootfs-only for all verified devices")
            continue

        # 5. Packages and APT/Pacman repo config consumed by Debian/Arch rootfs
        if parts[0] == "packages":
            if path in CHECKS_ONLY_PACKAGE_PATHS:
                add_reason(f"{path}: updater/check-only (0 image builds)")
                continue
            if path in DEBIAN_ONLY_PACKAGE_PATHS:
                distro_sets[reg.default_distro].update(verified_by_distro[reg.default_distro])
                add_reason(f"{path}: Debian rootfs-only for all verified devices")
                continue
            if path in ARCH_ONLY_PACKAGE_PATHS:
                if "arch" in distro_sets and verified_by_distro.get("arch"):
                    distro_sets["arch"].update(verified_by_distro["arch"])
                    add_reason(f"{path}: Arch rootfs-only for {verified_by_distro['arch']}")
                continue
            mark_all_verified_distros()
            add_reason("packages/: rootfs-only for all verified distros")
            continue
        if parts[0] == "apt":
            distro_sets[reg.default_distro].update(verified_by_distro[reg.default_distro])
            if path == "apt/repo_common.py" and "arch" in distro_sets and verified_by_distro.get("arch"):
                distro_sets["arch"].update(verified_by_distro["arch"])
                add_reason("apt/repo_common.py: Debian & Arch rootfs-only for verified devices")
            else:
                add_reason("apt/: Debian rootfs-only for all verified devices")
            continue
        if parts[0] == "pacman":
            if "arch" in distro_sets and verified_by_distro.get("arch"):
                distro_sets["arch"].update(verified_by_distro["arch"])
                add_reason(f"pacman/: Arch rootfs-only for {verified_by_distro['arch']}")
            continue

        # 6. Tools consumed by boot images or rootfs runtimes
        if parts[0] == "tools" and len(parts) >= 2:
            if path == "tools/avb_footer.py":
                devs = [d for d in verified_devices if infos[d].avb_hash_footer]
                kernel_set.update(devs)
                mark_all_distros_for_devices(devs)
                add_reason(f"tools/avb_footer.py: AVB kernel+rootfs for {devs}")
                continue
            if path == "tools/distros.py":
                mark_all_verified_distros()
                add_reason("tools/distros.py: rootfs-only for all verified distros")
                continue
            if path == "tools/ci_plan.py":
                targets = rep_devices if is_pr else verified_devices
                kernel_set.update(targets)
                mark_all_verified_distros()
                add_reason(f"tools/ci_plan.py: kernel {targets} + all verified rootfs")
                continue
            if path in SHARED_BIONIC_RUNTIME_PATHS:
                devs = [d for d in verified_devices if infos[d].runtimes]
                mark_all_distros_for_devices(devs)
                add_reason(f"{path}: shared bionic runtime -> rootfs-only for {devs}")
                continue
            if parts[1] in RUNTIME_SUBSYSTEMS:
                subsys = parts[1]
                # Cross-subsystem shared runtime files:
                #   - tools/lm/build.sh compiles shared shims from tools/tpu/
                #   - tools/tpu/build.sh compiles tools/lm/shim_log.c
                #   - tools/gnss/build.sh compiles tools/sensors/shim_nobinder.c
                if path in SHARED_RUNTIME_FILE_CONSUMERS:
                    needed = SHARED_RUNTIME_FILE_CONSUMERS[path]
                elif subsys == "tpu":
                    needed = ("tpu", "lm")
                else:
                    needed = (subsys,)
                devs = [d for d in verified_devices if any(r in infos[d].runtimes for r in needed)]
                mark_all_distros_for_devices(devs)
                add_reason(f"tools/{subsys}/: rootfs-only for {devs}")
                continue

        # 7. CI workflow and composite actions
        if path.startswith(".github/actions/build-device-pkgs/"):
            mark_all_verified_distros()
            add_reason(".github/actions/build-device-pkgs/: device-pkgs-only (0 kernels)")
            continue
        if path.startswith(".github/actions/"):
            matched_distro_action = False
            for d in reg.order:
                action_prefix = f"{reg.get(d).ci_action.rstrip('/')}/"
                if path.startswith(action_prefix):
                    d_verified = verified_by_distro[d]
                    if d_verified:
                        distro_sets[d].update(d_verified)
                        add_reason(f"{action_prefix}: {reg.get(d).short_label} rootfs-only for {d_verified}")
                    matched_distro_action = True
                    break
            if matched_distro_action:
                continue
            if path.startswith(ARCH_ONLY_ACTIONS):
                if "arch" in distro_sets and verified_by_distro.get("arch"):
                    distro_sets["arch"].update(verified_by_distro["arch"])
                    add_reason(f"{path}: Arch rootfs-only for {verified_by_distro['arch']}")
                continue
            if path.startswith(".github/actions/build-rootfs/") or path.startswith(ROOTFS_BOTH_ACTIONS):
                mark_all_verified_distros()
                add_reason(f"{path}: rootfs-only for all verified distros")
                continue
            if path.startswith(CHECKS_ONLY_ACTIONS):
                add_reason(f"{path}: release/repo-only GitHub action (0 kernels, 0 rootfs)")
                continue
            targets = rep_devices if is_pr else verified_devices
            kernel_set.update(targets)
            mark_all_verified_distros()
            add_reason(f"{path}: shared GitHub action -> kernel {targets} + all verified rootfs")
            continue
        if path == ".github/workflows/ci.yml":
            shared_k, distro_all, sections = classify_ci_workflow_diff_by_distro(
                ci_yml_text,
                ci_yml_diff,
                base_ci_text=base_ci_yml_text,
                registry=reg,
            )
            sec_label = ",".join(sections)
            if shared_k:
                targets = rep_devices if is_pr else verified_devices
                kernel_set.update(targets)
                mark_all_verified_distros()
                add_reason(f".github/workflows/ci.yml ({sec_label}): kernel {targets} + all verified rootfs")
            else:
                for d in reg.order:
                    if distro_all.get(d) and verified_by_distro[d]:
                        distro_sets[d].update(verified_by_distro[d])
                add_reason(f".github/workflows/ci.yml ({sec_label}): job-scoped (0 kernels)")
            continue

    # Every rebuilt kernel also rebuilds its matching rootfs for every distro verified on that device.
    mark_all_distros_for_devices(kernel_set)

    ordered_kernel = [d for d in verified_devices if d in kernel_set]
    ordered_by_distro = {
        d: [dev for dev in verified_by_distro[d] if dev in distro_sets[d]]
        for d in reg.order
    }
    return ordered_kernel, ordered_by_distro, reasons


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
    """Backward-compatible wrapper returning `(kernel_devices, debian_devices, arch_devices, reasons)`."""
    verified_distro_devices = {
        distro_registry.DEFAULT_DISTRO: list(verified_devices),
        "arch": list(verified_arch_devices or []),
    }
    kernel_devices, by_distro, reasons = classify_changed_files_by_distro(
        changed_files,
        verified_devices,
        infos,
        event=event,
        versions_diff=versions_diff,
        verified_distro_devices=verified_distro_devices,
        ci_yml_diff=ci_yml_diff,
        ci_yml_text=ci_yml_text,
        base_ci_yml_text=base_ci_yml_text,
    )
    return (
        kernel_devices,
        by_distro.get("debian", []),
        by_distro.get("arch", []),
        reasons,
    )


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


def _git_ref_exists(repo_root: pathlib.Path, ref: str) -> bool:
    if not ref or ref == "0000000000000000000000000000000000000000":
        return False
    res = subprocess.run(
        ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
    )
    return res.returncode == 0


def _format_plan_result(
    kernel_devices: list[str],
    distro_devices: dict[str, list[str]],
    *,
    package_sources: bool,
    reasons: list[str],
    registry: distro_registry.DistroRegistry,
) -> dict[str, object]:
    normalized = {d: list(distro_devices.get(d, [])) for d in registry.order}
    run_distro_builds = {d: bool(normalized[d]) for d in registry.order}
    rootfs_matrix = build_rootfs_matrix(normalized, registry=registry)
    device_pkgs_devices: list[str] = []
    seen_dpkgs: set[str] = set()
    for d in registry.order:
        for dev in normalized[d]:
            if dev not in seen_dpkgs:
                seen_dpkgs.add(dev)
                device_pkgs_devices.append(dev)
    return {
        "kernel_devices": list(kernel_devices),
        "distro_devices": normalized,
        "rootfs_matrix": rootfs_matrix,
        "rootfs_devices": normalized.get(registry.default_distro, []),
        "arch_devices": normalized.get("arch", []),
        "device_pkgs_devices": device_pkgs_devices,
        "run_build": bool(kernel_devices),
        "run_rootfs_build": bool(rootfs_matrix),
        "run_distro_builds": run_distro_builds,
        "run_debian_build": run_distro_builds.get("debian", False),
        "run_arch_build": run_distro_builds.get("arch", False),
        "package_sources": package_sources,
        "reasons": reasons,
    }


def plan_automatic_ci(
    repo_root: pathlib.Path,
    *,
    event: str,
    ref: str,
    verified_devices: list[str],
    verified_arch_devices: list[str] | None = None,
    verified_distro_devices: dict[str, list[str]] | None = None,
    event_before: str = "",
    changed_files: list[str] | None = None,
    versions_diff: str | None = None,
    ci_yml_diff: str | None = None,
    ci_yml_text: str | None = None,
    base_ci_yml_text: str | None = None,
    registry: distro_registry.DistroRegistry | None = None,
) -> dict[str, object]:
    """Compute the automatic (`push` / `pull_request`) CI build plan."""
    reg = registry or distro_registry.REGISTRY
    infos = load_device_info(repo_root, verified_devices)
    by_distro_verified: dict[str, list[str]] = {d: [] for d in reg.order}
    by_distro_verified[reg.default_distro] = list(verified_devices)
    if verified_arch_devices is not None and "arch" in by_distro_verified:
        by_distro_verified["arch"] = list(verified_arch_devices)
    if verified_distro_devices is not None:
        for d, devs in verified_distro_devices.items():
            if d in by_distro_verified:
                by_distro_verified[d] = list(devs)

    if ref.startswith("refs/tags/v"):
        return _format_plan_result(
            list(verified_devices),
            by_distro_verified,
            package_sources=True,
            reasons=["release tag: full clean build with corresponding sources"],
            registry=reg,
        )

    if event not in ("push", "pull_request") or (event == "push" and ref != "refs/heads/master"):
        return _format_plan_result(
            [],
            {d: [] for d in reg.order},
            package_sources=False,
            reasons=[f"{event} on {ref}: static checks only"],
            registry=reg,
        )

    if changed_files is None:
        base_ref: str | None = None
        if event == "push":
            if _git_ref_exists(repo_root, event_before):
                base_ref = event_before
        elif event == "pull_request":
            if _git_ref_exists(repo_root, "HEAD^1"):
                base_ref = "HEAD^1"

        if base_ref is None:
            return _format_plan_result(
                list(verified_devices),
                by_distro_verified,
                package_sources=False,
                reasons=["diff base unavailable: fail-closed full build"],
                registry=reg,
            )

        changed_files = _git_changed_files(repo_root, base_ref, "HEAD")
        if changed_files is None:
            return _format_plan_result(
                list(verified_devices),
                by_distro_verified,
                package_sources=False,
                reasons=["git diff failed: fail-closed full build"],
                registry=reg,
            )
        if "kernel/VERSIONS.env" in changed_files and versions_diff is None:
            versions_diff = _git_file_diff(repo_root, base_ref, "HEAD", "kernel/VERSIONS.env")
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
                    return _format_plan_result(
                        list(verified_devices),
                        by_distro_verified,
                        package_sources=False,
                        reasons=["base ci.yml unavailable: fail-closed full build"],
                        registry=reg,
                    )

    kernel_devices, distro_devices, reasons = classify_changed_files_by_distro(
        changed_files,
        verified_devices,
        infos,
        event=event,
        versions_diff=versions_diff,
        verified_distro_devices=by_distro_verified,
        ci_yml_diff=ci_yml_diff,
        ci_yml_text=ci_yml_text,
        base_ci_yml_text=base_ci_yml_text,
        registry=reg,
    )
    return _format_plan_result(
        kernel_devices,
        distro_devices,
        package_sources=False,
        reasons=reasons or ["no build-relevant files changed"],
        registry=reg,
    )


BASELINE_UNSUPPORTED_DEVICES = frozenset({"pdx223", "rango", "flame", "xun"})


def plan_dispatch_ci(
    repo_root: pathlib.Path,
    *,
    device: str,
    distro: str,
    all_devices: list[str],
    panel: str = "",
    build_mode: str = "custom",
    package_sources: bool = True,
    ref: str = "",
    registry: distro_registry.DistroRegistry | None = None,
) -> dict[str, object]:
    """Compute a validated workflow_dispatch CI plan across any registered distro or 'all'."""
    reg = registry or distro_registry.REGISTRY
    target_distro = (distro or reg.default_distro).strip()
    if target_distro != "all" and target_distro not in reg.known_distros:
        raise ValueError(f"unknown distro '{target_distro}'")

    if device == "all":
        candidate_devices = list(all_devices)
    elif re.fullmatch(r"[a-z0-9_-]+", device) and (repo_root / "devices" / device / "device.env").is_file():
        candidate_devices = [device]
    else:
        raise ValueError(f"unknown device '{device}'")

    all_non_default_supported = vdp.collect_all_distro_statuses(repo_root, registry=reg)
    distro_devices: dict[str, list[str]] = {d: [] for d in reg.order}

    if target_distro == "all":
        distro_devices[reg.default_distro] = list(candidate_devices)
        for d in reg.non_default_distros:
            supported_set = all_non_default_supported.get(d, {})
            distro_devices[d] = [dev for dev in candidate_devices if dev in supported_set]
        kernel_devices = list(candidate_devices)
    elif target_distro == reg.default_distro:
        distro_devices[reg.default_distro] = list(candidate_devices)
        kernel_devices = list(candidate_devices)
    else:
        supported_set = all_non_default_supported.get(target_distro, {})
        matching = [dev for dev in candidate_devices if dev in supported_set]
        if not matching:
            raise ValueError(f"{device} does not list {target_distro} in SUPPORTED_DISTROS")
        distro_devices[target_distro] = matching
        # Build kernels only for devices that will consume them.
        kernel_devices = list(matching)

    if panel:
        if len(kernel_devices) != 1:
            raise ValueError(f"panel='{panel}' needs a single device, not {json.dumps(kernel_devices, separators=(',', ':'))}")
        panel_dev = kernel_devices[0]
        env_path = repo_root / "devices" / panel_dev / "device.env"
        parsed = vdp.parse_env_file(
            env_path.read_text(encoding="utf-8"),
            source_label=str(env_path),
            strict=True,
            registry=reg,
        )
        panel_dtbs = parsed.get("PANEL_DTBS", "")
        panel_names = {
            entry.split("=", 1)[0]
            for entry in panel_dtbs.split()
            if "=" in entry and entry.split("=", 1)[1]
        }
        if panel not in panel_names:
            raise ValueError(f"{panel_dev} has no panel '{panel}' in PANEL_DTBS ({panel_dtbs or 'none'})")

    if (build_mode or "custom") == "baseline":
        bad_baseline = [dev for dev in kernel_devices if dev in BASELINE_UNSUPPORTED_DEVICES]
        if bad_baseline:
            raise ValueError(
                "build_mode=baseline cannot build a bootable pdx223, rango, flame, or xun bundle "
                "(pdx223 requires UFS/ABL patches; rango stock lga_defconfig disables devtmpfs and enables BTF "
                "exceeding ABL's Image size limit; flame requires board DTS and text_offset=0x80000 ABL patches; "
                "xun requires board DTS and ABL patches). Select build_mode=custom or target raven/oriole for baseline builds."
            )

    effective_package_sources = bool(package_sources) or ref.startswith("refs/tags/v")

    return _format_plan_result(
        kernel_devices,
        distro_devices,
        package_sources=effective_package_sources,
        reasons=[f"workflow_dispatch: device={device}, distro={target_distro}, package_sources={'true' if effective_package_sources else 'false'}"],
        registry=reg,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute scoped CI build matrices.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Emit JSON CI plan for push/pull_request events.")
    p_plan.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT)
    p_plan.add_argument("--event", required=True)
    p_plan.add_argument("--ref", required=True)
    p_plan.add_argument("--verified-devices", required=True, help="JSON array of verified device codenames")
    p_plan.add_argument("--verified-arch-devices", default=None, help="JSON array of Arch-verified device codenames")
    p_plan.add_argument(
        "--verified-distro-devices",
        default=None,
        help="JSON object mapping distro IDs to verified device codename arrays",
    )
    p_plan.add_argument("--event-before", default="")

    p_disp = sub.add_parser("dispatch", help="Emit JSON CI plan for workflow_dispatch events.")
    p_disp.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT)
    p_disp.add_argument("--device", required=True)
    p_disp.add_argument("--distro", default="")
    p_disp.add_argument("--all-devices", required=True, help="JSON array of all dispatchable device codenames")
    p_disp.add_argument("--panel", default="")
    p_disp.add_argument("--build-mode", default="custom")
    p_disp.add_argument("--package-sources", default="true")
    p_disp.add_argument("--ref", default="")

    args = parser.parse_args(argv)
    if args.cmd == "plan":
        verified_devices = json.loads(args.verified_devices)
        verified_arch_devices = json.loads(args.verified_arch_devices) if args.verified_arch_devices is not None else None
        verified_distro_devices = (
            json.loads(args.verified_distro_devices) if args.verified_distro_devices is not None else None
        )
        result = plan_automatic_ci(
            args.repo_root,
            event=args.event,
            ref=args.ref,
            verified_devices=verified_devices,
            verified_arch_devices=verified_arch_devices,
            verified_distro_devices=verified_distro_devices,
            event_before=args.event_before,
        )
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0

    if args.cmd == "dispatch":
        try:
            result = plan_dispatch_ci(
                args.repo_root,
                device=args.device,
                distro=args.distro,
                all_devices=json.loads(args.all_devices),
                panel=args.panel,
                build_mode=args.build_mode,
                package_sources=(args.package_sources.strip().lower() != "false"),
                ref=args.ref,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
