#!/usr/bin/env python3
"""Unit tests for smart CI device/job scoping and GPL artifact gates (tools/ci_plan.py)."""

from __future__ import annotations

import os
import pathlib
import shlex
import subprocess
import tempfile
import unittest

import yaml

from tools import ci_plan

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_TEXT = CI_PATH.read_text(encoding="utf-8")
WORKFLOW = yaml.safe_load(CI_TEXT)
DEBIAN_ROOTFS_ACTION_PATH = REPO_ROOT / ".github" / "actions" / "build-rootfs-debian" / "action.yml"
ARCH_ROOTFS_ACTION_PATH = REPO_ROOT / ".github" / "actions" / "build-rootfs-arch" / "action.yml"
DISPATCH_ROOTFS_ACTION_PATH = REPO_ROOT / ".github" / "actions" / "build-rootfs" / "action.yml"
DEVICE_PKGS_ACTION_PATH = REPO_ROOT / ".github" / "actions" / "build-device-pkgs" / "action.yml"
DEBIAN_ROOTFS_ACTION_TEXT = DEBIAN_ROOTFS_ACTION_PATH.read_text(encoding="utf-8")
ARCH_ROOTFS_ACTION_TEXT = ARCH_ROOTFS_ACTION_PATH.read_text(encoding="utf-8")
DISPATCH_ROOTFS_ACTION_TEXT = DISPATCH_ROOTFS_ACTION_PATH.read_text(encoding="utf-8")
DEVICE_PKGS_ACTION_TEXT = DEVICE_PKGS_ACTION_PATH.read_text(encoding="utf-8")
DEBIAN_ROOTFS_ACTION = yaml.safe_load(DEBIAN_ROOTFS_ACTION_TEXT)
ARCH_ROOTFS_ACTION = yaml.safe_load(ARCH_ROOTFS_ACTION_TEXT)
DISPATCH_ROOTFS_ACTION = yaml.safe_load(DISPATCH_ROOTFS_ACTION_TEXT)
DEVICE_PKGS_ACTION = yaml.safe_load(DEVICE_PKGS_ACTION_TEXT)
VERIFIED = ["raven", "oriole", "pdx223", "rango", "flame"]
PR_REP = ["raven", "pdx223", "flame"]


def _run_bash(
    script: str,
    *,
    cwd: pathlib.Path = REPO_ROOT,
    extra_env: dict[str, str] | None = None,
    capture_github_output: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env.pop("GITHUB_STEP_SUMMARY", None)
    prefix = ""
    if extra_env:
        prefix += "".join(f"export {k}={shlex.quote(v)}\n" for k, v in extra_env.items())
    if capture_github_output:
        prefix += 'GITHUB_OUTPUT="$(mktemp)"\ntrap \'rm -f "$GITHUB_OUTPUT"\' EXIT\n'
        full_script = prefix + "(\n" + script + '\n) >/dev/null\ncat "$GITHUB_OUTPUT"\n'
    elif extra_env is not None:
        prefix += 'GITHUB_OUTPUT="$(mktemp)"\ntrap \'rm -f "$GITHUB_OUTPUT"\' EXIT\n'
        full_script = prefix + script
    else:
        full_script = script
    return subprocess.run(
        ["bash", "-s"],
        cwd=cwd,
        env=env,
        input=full_script.encode("utf-8"),
        capture_output=True,
        timeout=60,
    )


class TestCiPlanScoping(unittest.TestCase):
    def _plan(
        self,
        changed_files: list[str],
        *,
        event: str = "pull_request",
        ref: str | None = None,
        versions_diff: str | None = None,
    ) -> dict[str, object]:
        if ref is None:
            ref = "refs/pull/1/merge" if event == "pull_request" else "refs/heads/master"
        return ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event=event,
            ref=ref,
            verified_devices=VERIFIED,
            changed_files=changed_files,
            versions_diff=versions_diff,
        )

    def test_rootfs_only_pr_and_master_skip_all_kernels(self) -> None:
        for event, ref in (("pull_request", "refs/pull/1/merge"), ("push", "refs/heads/master")):
            with self.subTest(event=event):
                p = self._plan(
                    [
                        "rootfs/overlay/usr/local/sbin/mount-vendor",
                        "tests/test_mount_vendor.py",
                    ],
                    event=event,
                    ref=ref,
                )
                self.assertFalse(p["run_build"])
                self.assertTrue(p["run_debian_build"])
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], VERIFIED)
                self.assertFalse(p["package_sources"])

    def test_non_build_and_arch_only_paths_skip_all_builds(self) -> None:
        p = self._plan([
            "README.md",
            "AGENTS.md",
            "docs/architecture.md",
            "docs-site/src/content/docs/index.mdx",
            "web/src/App.tsx",
            "examples/frigate/setup.sh",
            "tests/test_ci_plan.py",
            "tools/flash.py",
            "rootfs/arch/build.sh",
            "devices/flame/arch/packages/qcom-userspace/PKGBUILD",
            "devices/raven/README.md",
            "devices/raven/hardware-verification.json",
        ])
        self.assertFalse(p["run_build"])
        self.assertFalse(p["run_debian_build"])
        self.assertEqual(p["kernel_devices"], [])
        self.assertEqual(p["rootfs_devices"], [])

    def test_experimental_device_files_trigger_zero_verified_builds(self) -> None:
        p = self._plan([
            "devices/xun/device.env",
            "devices/xun/patches/0001-xun.patch",
        ])
        self.assertFalse(p["run_build"])
        self.assertFalse(p["run_debian_build"])
        self.assertEqual(p["kernel_devices"], [])
        self.assertEqual(p["rootfs_devices"], [])

    def test_single_verified_device_scoping(self) -> None:
        flame = self._plan(["devices/flame/patches/0001-dts.patch"])
        self.assertEqual(flame["kernel_devices"], ["flame"])
        self.assertEqual(flame["rootfs_devices"], ["flame"])

        oriole_env = self._plan(["devices/oriole/device.env"])
        self.assertEqual(oriole_env["kernel_devices"], ["oriole"])
        self.assertEqual(oriole_env["rootfs_devices"], ["oriole"])

        raven_overlay = self._plan(["devices/raven/overlay/etc/modprobe.d/test.conf"])
        self.assertEqual(raven_overlay["kernel_devices"], [])
        self.assertEqual(raven_overlay["rootfs_devices"], ["raven"])

        rango_frag = self._plan(["devices/rango/kernel.fragment"])
        self.assertEqual(rango_frag["kernel_devices"], ["rango"])
        self.assertEqual(rango_frag["rootfs_devices"], ["rango"])

    def test_backend_specific_kernel_scoping(self) -> None:
        p_618 = self._plan(["kernel/patches/grapheneos-6.18/0003-lga-enable-devtmpfs-for-debian.patch"])
        self.assertEqual(p_618["kernel_devices"], ["rango"])
        self.assertEqual(p_618["rootfs_devices"], ["rango"])

        p_manifest = self._plan(["kernel/resolve_manifest_refs.py"])
        self.assertEqual(p_manifest["kernel_devices"], ["rango"])
        self.assertEqual(p_manifest["rootfs_devices"], ["rango"])

        p_61 = self._plan(["kernel/patches/0001-allow-standard-linux-inet-sockets.patch"])
        self.assertEqual(p_61["kernel_devices"], ["raven", "oriole"])
        self.assertEqual(p_61["rootfs_devices"], ["raven", "oriole"])

        p_61_backslash = self._plan([r"kernel/patches/example\name.patch"])
        self.assertEqual(p_61_backslash["kernel_devices"], ["raven", "oriole"])
        self.assertEqual(p_61_backslash["rootfs_devices"], ["raven", "oriole"])

        for mainline_file in ("kernel/merge_fragment.py", "kernel/mainline-trim.fragment"):
            with self.subTest(path=mainline_file):
                p_ml = self._plan([mainline_file])
                self.assertEqual(p_ml["kernel_devices"], ["pdx223", "flame"])
                self.assertEqual(p_ml["rootfs_devices"], ["pdx223", "flame"])

        p_apply = self._plan(["kernel/apply_patches.py"])
        self.assertEqual(p_apply["kernel_devices"], ["raven", "oriole", "rango"])
        self.assertEqual(p_apply["rootfs_devices"], ["raven", "oriole", "rango"])

        p_avb = self._plan(["tools/avb_footer.py"])
        self.assertEqual(p_avb["kernel_devices"], ["pdx223", "flame"])
        self.assertEqual(p_avb["rootfs_devices"], ["pdx223", "flame"])

    def test_runtime_tools_and_packages_scoping(self) -> None:
        for subsys in ("lm", "vpu", "gxp"):
            with self.subTest(subsys=subsys):
                p = self._plan([f"tools/{subsys}/worker.c"])
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], ["rango"])

        for subsys in ("tpu", "camera", "gpu", "sensors", "gnss"):
            with self.subTest(subsys=subsys):
                p = self._plan([f"tools/{subsys}/worker.c"])
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], ["raven", "oriole", "rango"])

        for path in ("packages/btop/src/btop_pixel.hpp", "apt/build_repo.py"):
            with self.subTest(path=path):
                p = self._plan([path])
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], VERIFIED)

    def test_wave1_and_wave2a_shared_files_trigger_dependent_jobs(self) -> None:
        arch_verified = ["raven", "flame"]
        self.assertFalse(hasattr(ci_plan, "classify_changed_files"))
        cases = [
            ("tools/_bionic_common.sh", [], ["raven", "oriole", "rango"], ["raven"]),
            ("tools/_bionic_common.h", [], ["raven", "oriole", "rango"], ["raven"]),
            ("tools/tpu/tpu_devpath.h", [], ["raven", "oriole", "rango"], ["raven"]),
            ("tools/lm/shim_log.c", [], ["raven", "oriole", "rango"], ["raven"]),
            ("tools/sensors/shim_nobinder.c", [], ["raven", "oriole", "rango"], ["raven"]),
            ("rootfs/overlay/usr/local/lib/headless_v4l2.py", [], VERIFIED, arch_verified),
            ("rootfs/overlay/usr/local/lib/headless_sysfs.py", [], VERIFIED, arch_verified),
            ("apt/repo_common.py", [], VERIFIED, arch_verified),
            ("packages/_pkg_common.sh", [], VERIFIED, arch_verified),
            ("packages/migrate/headless_migrate_common.py", [], VERIFIED, arch_verified),
        ]
        for path, want_k, want_r, want_a in cases:
            with self.subTest(path=path):
                p = ci_plan.plan_automatic_ci(
                    REPO_ROOT,
                    event="pull_request",
                    ref="refs/pull/1/merge",
                    verified_devices=VERIFIED,
                    verified_arch_devices=arch_verified,
                    changed_files=[path],
                )
                self.assertEqual(p["kernel_devices"], want_k)
                self.assertEqual(p["rootfs_devices"], want_r)
                self.assertEqual(p["arch_devices"], want_a)

    def test_versions_env_diff_aware_scoping(self) -> None:
        comment_only = self._plan(
            ["kernel/VERSIONS.env"],
            versions_diff="-# old comment\n+# new comment\n",
        )
        self.assertEqual(comment_only["kernel_devices"], [])
        self.assertEqual(comment_only["rootfs_devices"], [])

        for var in ("DOCKER_CE_VERSION", "CONTAINERD_IO_VERSION", "DEBIAN_SUITE"):
            with self.subTest(var=var):
                bump = self._plan(
                    ["kernel/VERSIONS.env"],
                    versions_diff=f'-{var}="old"\n+{var}="new"\n',
                )
                self.assertEqual(bump["kernel_devices"], [])
                self.assertEqual(bump["rootfs_devices"], VERIFIED)

        k61_bump = self._plan(
            ["kernel/VERSIONS.env"],
            versions_diff='-GRAPHENEOS_KERNEL_6_1_COMMIT="aaa"\n+GRAPHENEOS_KERNEL_6_1_COMMIT="bbb"\n',
        )
        self.assertEqual(k61_bump["kernel_devices"], ["raven", "oriole"])
        self.assertEqual(k61_bump["rootfs_devices"], ["raven", "oriole"])

        k618_bump = self._plan(
            ["kernel/VERSIONS.env"],
            versions_diff='-GRAPHENEOS_KERNEL_6_18_COMMIT="aaa"\n+GRAPHENEOS_KERNEL_6_18_COMMIT="bbb"\n',
        )
        self.assertEqual(k618_bump["kernel_devices"], ["rango"])
        self.assertEqual(k618_bump["rootfs_devices"], ["rango"])

        raven_meta = self._plan(
            ["kernel/VERSIONS.env"],
            versions_diff='-RAVEN_BOOTLOADER_VERSION="old"\n+RAVEN_BOOTLOADER_VERSION="new"\n',
        )
        self.assertEqual(raven_meta["kernel_devices"], [])
        self.assertEqual(raven_meta["rootfs_devices"], ["raven"])

        e2fsck_pr = self._plan(
            ["kernel/VERSIONS.env"],
            versions_diff='-E2FSCK_STATIC_VERSION="1"\n+E2FSCK_STATIC_VERSION="2"\n',
        )
        self.assertEqual(e2fsck_pr["kernel_devices"], PR_REP)
        self.assertEqual(e2fsck_pr["rootfs_devices"], PR_REP)

        unknown_pr_fail_closed = self._plan(
            ["kernel/VERSIONS.env"],
            event="pull_request",
            ref="refs/pull/1/merge",
            versions_diff='-RANGO_BOOTLOADER_VERSION="1"\n+RANGO_BOOTLOADER_VERSION="2"\n',
        )
        self.assertEqual(unknown_pr_fail_closed["kernel_devices"], VERIFIED)
        self.assertEqual(unknown_pr_fail_closed["rootfs_devices"], VERIFIED)

        missing_diff = self._plan(
            ["kernel/VERSIONS.env"],
            event="pull_request",
            ref="refs/pull/1/merge",
            versions_diff=None,
        )
        self.assertEqual(missing_diff["kernel_devices"], VERIFIED)
        self.assertEqual(missing_diff["rootfs_devices"], VERIFIED)

    def test_shared_kernel_and_ci_pr_vs_master_vs_release_tag(self) -> None:
        pr_kbuild = self._plan(["kernel/build.sh"], event="pull_request")
        self.assertEqual(pr_kbuild["kernel_devices"], PR_REP)
        self.assertEqual(pr_kbuild["rootfs_devices"], PR_REP)
        self.assertFalse(pr_kbuild["package_sources"])

        master_kbuild = self._plan(["kernel/build.sh"], event="push", ref="refs/heads/master")
        self.assertEqual(master_kbuild["kernel_devices"], VERIFIED)
        self.assertEqual(master_kbuild["rootfs_devices"], VERIFIED)
        self.assertFalse(master_kbuild["package_sources"])

        pr_ci = self._plan([".github/workflows/ci.yml"], event="pull_request")
        self.assertEqual(pr_ci["kernel_devices"], PR_REP)
        self.assertEqual(pr_ci["rootfs_devices"], VERIFIED)
        self.assertFalse(pr_ci["package_sources"])

        master_ci = self._plan([".github/workflows/ci.yml"], event="push", ref="refs/heads/master")
        self.assertEqual(master_ci["kernel_devices"], VERIFIED)
        self.assertEqual(master_ci["rootfs_devices"], VERIFIED)

        mixed_pr = self._plan([
            "devices/flame/patches/0001-dts.patch",
            "rootfs/overlay/usr/local/bin/hw-status",
        ])
        self.assertEqual(mixed_pr["kernel_devices"], ["flame"])
        self.assertEqual(mixed_pr["rootfs_devices"], VERIFIED)

        release_tag = self._plan([], event="push", ref="refs/tags/v0.7.0")
        self.assertEqual(release_tag["kernel_devices"], VERIFIED)
        self.assertEqual(release_tag["rootfs_devices"], VERIFIED)
        self.assertTrue(release_tag["run_build"])
        self.assertTrue(release_tag["run_debian_build"])
        self.assertTrue(release_tag["package_sources"])

    def test_arch_scoping_and_release_arch_matrix(self) -> None:
        arch_verified = ["raven", "flame"]
        p_arch = ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event="pull_request",
            ref="refs/pull/1/merge",
            verified_devices=VERIFIED,
            verified_arch_devices=arch_verified,
            changed_files=["rootfs/arch/build.sh", "pacman/build_repo.py"],
        )
        self.assertFalse(p_arch["run_build"])
        self.assertFalse(p_arch["run_debian_build"])
        self.assertTrue(p_arch["run_arch_build"])
        self.assertEqual(p_arch["arch_devices"], arch_verified)
        self.assertFalse(p_arch["package_sources"])

        p_pdx = ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event="pull_request",
            ref="refs/pull/1/merge",
            verified_devices=VERIFIED,
            verified_arch_devices=arch_verified,
            changed_files=["devices/pdx223/patches/0001-dts.patch"],
        )
        self.assertFalse(p_pdx["run_arch_build"])
        self.assertEqual(p_pdx["arch_devices"], [])

        p_tag = ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event="push",
            ref="refs/tags/v0.7.0",
            verified_devices=VERIFIED,
            verified_arch_devices=arch_verified,
            changed_files=[],
        )
        self.assertEqual(p_tag["arch_devices"], arch_verified)
        self.assertTrue(p_tag["run_arch_build"])
        self.assertTrue(p_tag["package_sources"])

    def test_packages_and_composite_action_scoping(self) -> None:
        arch_verified = ["raven", "flame"]
        cases = [
            ("packages/btop/build-deb.sh", [], VERIFIED, []),
            ("packages/device/build-deb.sh", [], VERIFIED, []),
            (".github/actions/build-rootfs-debian/action.yml", [], VERIFIED, []),
            ("packages/btop/build-arch-pkg.sh", [], [], arch_verified),
            ("packages/device/build-arch-pkg.sh", [], [], arch_verified),
            ("packages/_pkg_common.sh", [], VERIFIED, arch_verified),
            (".github/actions/build-rootfs-arch/action.yml", [], [], arch_verified),
            (".github/actions/build-rootfs/action.yml", [], VERIFIED, arch_verified),
            (".github/actions/build-device-pkgs/action.yml", [], VERIFIED, arch_verified),
            ("rootfs/debian/build.sh", [], VERIFIED, []),
            ("rootfs/arch/build.sh", [], [], arch_verified),
            ("rootfs/distros.json", [], VERIFIED, arch_verified),
            ("tools/distros.py", [], VERIFIED, arch_verified),
            (".github/actions/scripts/verify-arch-release-sources.sh", [], [], arch_verified),
            (".github/actions/prepare-boot-bundle/action.yml", [], VERIFIED, arch_verified),
            (".github/actions/scripts/verify-rootfs-image.sh", [], VERIFIED, arch_verified),
            (".github/actions/scripts/fetch-live-btop.sh", [], VERIFIED, arch_verified),
            (".github/actions/publish-r2-repo/publish.sh", [], [], []),
            (".github/actions/scripts/stage-dedup.sh", [], [], []),
            (".github/actions/scripts/btop-ci-build.sh", [], [], []),
            (".github/actions/scripts/gh-btop-lookup.py", [], [], []),
            (".github/actions/scripts/alarm-chroot.sh", [], [], []),
            (".github/actions/scripts/isolated-apt.sh", PR_REP, VERIFIED, arch_verified),
            (".github/actions/reclaim-runner-disk/action.yml", PR_REP, VERIFIED, arch_verified),
            ("packages/btop/update_upstream.py", [], [], []),
            ("packages/VERSIONS.env", [], VERIFIED, arch_verified),
            (".github/actions/other-action/action.yml", PR_REP, VERIFIED, arch_verified),
        ]
        for path, want_k, want_r, want_a in cases:
            with self.subTest(path=path):
                p = ci_plan.plan_automatic_ci(
                    REPO_ROOT,
                    event="pull_request",
                    ref="refs/pull/1/merge",
                    verified_devices=VERIFIED,
                    verified_arch_devices=arch_verified,
                    changed_files=[path],
                )
                self.assertEqual(p["kernel_devices"], want_k)
                self.assertEqual(p["rootfs_devices"], want_r)
                self.assertEqual(p["arch_devices"], want_a)

    def test_ci_workflow_diff_job_scoping_and_fail_closed(self) -> None:
        arch_verified = ["raven", "flame"]
        lines = CI_TEXT.splitlines()

        def _line_for(needle: str) -> int:
            for idx, ln in enumerate(lines, start=1):
                if needle in ln:
                    return idx
            raise AssertionError(f"needle not found in ci.yml: {needle!r}")

        def _plan_ci_hunk(lineno: int, *, event: str = "pull_request", extra_diff: str = "") -> dict[str, object]:
            diff = f"@@ -{lineno},1 +{lineno},1 @@\n-    old\n+    new\n{extra_diff}"
            return ci_plan.plan_automatic_ci(
                REPO_ROOT,
                event=event,
                ref="refs/pull/1/merge" if event == "pull_request" else "refs/heads/master",
                verified_devices=VERIFIED,
                verified_arch_devices=arch_verified,
                changed_files=[".github/workflows/ci.yml"],
                ci_yml_diff=diff,
                ci_yml_text=CI_TEXT,
            )

        # Release-only / publish-only / sign-only edits skip kernels and rootfs on PRs & master.
        for needle in (
            "Verify artifact checksums and stage release assets",
            "Sign Arch device-pkgs bundles and verify with gpgv",
            "Deduplicate, sign, and publish release .debs",
            "name: Publish Release Arch Packages to Cloudflare R2",
            "name: Shell syntax and device profile checks",
        ):
            with self.subTest(checks_only=needle):
                p = _plan_ci_hunk(_line_for(needle))
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], [])
                self.assertEqual(p["arch_devices"], [])

        # Debian base rootfs job edits scope strictly to Debian (0 kernels, 0 Arch).
        for needle in ("name: Base Rootfs (Debian, arm64)",):
            with self.subTest(debian_only=needle):
                p = _plan_ci_hunk(_line_for(needle))
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], VERIFIED)
                self.assertEqual(p["arch_devices"], [])

        # Arch base rootfs job edits scope strictly to Arch (0 kernels, 0 Debian).
        for needle in ("name: Base Rootfs (Arch, arm64)",):
            with self.subTest(arch_only=needle):
                p = _plan_ci_hunk(_line_for(needle))
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], [])
                self.assertEqual(p["arch_devices"], arch_verified)

        # Device-pkgs & composed-install verification job edits scope to Debian + Arch (0 kernels).
        for needle in (
            "name: Device Pkgs (${{ matrix.device }}, arm64)",
            "name: Device Pkgs Verify (${{ matrix.device }}, arm64)",
            "name: Verify Composed Offline Install (arm64)",
        ):
            with self.subTest(device_pkgs_only=needle):
                p = _plan_ci_hunk(_line_for(needle))
                self.assertEqual(p["kernel_devices"], [])
                self.assertEqual(p["rootfs_devices"], VERIFIED)
                self.assertEqual(p["arch_devices"], arch_verified)

        # Kernel job, checks outputs, pre-plan checkout, checks planner, and top-level config fail closed.
        for needle in (
            "name: Build kernel, signed modules, DTBs, and DTBO",
            "fetch-depth: 0",
            "id: plan",
            "run_build: ${{ steps.plan.outputs.run_build }}",
            "cancel-in-progress:",
        ):
            with self.subTest(fail_closed=needle):
                p_pr = _plan_ci_hunk(_line_for(needle), event="pull_request")
                self.assertEqual(p_pr["kernel_devices"], PR_REP)
                self.assertEqual(p_pr["rootfs_devices"], VERIFIED)
                self.assertEqual(p_pr["arch_devices"], arch_verified)

        # Structural deletion of a job header or `id: plan` fails closed even inside a non-kernel hunk.
        rel_line = _line_for("Verify artifact checksums and stage release assets")
        for extra in ("-  kernel:\n", "-        id: plan\n", "-  kernel: # comment\n"):
            with self.subTest(structural_delete=extra.strip()):
                p_del = _plan_ci_hunk(rel_line, extra_diff=extra)
                self.assertEqual(p_del["kernel_devices"], PR_REP)
                self.assertEqual(p_del["rootfs_devices"], VERIFIED)
                self.assertEqual(p_del["arch_devices"], arch_verified)

        # YAML variations: quoted/commented/first-key `id: plan` must recognize `checks:plan`
        # (failing closed on plan edits while still allowing later checks-only edits).
        plan_line = _line_for("id: plan")
        checks_only_line = _line_for("name: Shell syntax and device profile checks")
        first_key_text = CI_TEXT.replace(
            "      - name: Determine build scope\n        id: plan",
            "      - id: plan\n        name: Determine build scope",
            1,
        )
        for label, mutated_text in (
            ("quoted-id", CI_TEXT.replace("id: plan", 'id: "plan"', 1)),
            ("commented-id", CI_TEXT.replace("id: plan", "id: plan # scope", 1)),
            ("first-key-id", first_key_text),
        ):
            with self.subTest(yaml_variant=label):
                plan_diff = f"@@ -{plan_line},1 +{plan_line},1 @@\n-    old\n+    new\n"
                sk, ar, aa, _ = ci_plan.classify_ci_workflow_diff(mutated_text, plan_diff)
                self.assertTrue(sk and ar and aa)
                # Control: later checks-only edit stays checks-only (proves recognition, not fallback).
                chk_diff = f"@@ -{checks_only_line},1 +{checks_only_line},1 @@\n-    old\n+    new\n"
                sk2, ar2, aa2, secs2 = ci_plan.classify_ci_workflow_diff(mutated_text, chk_diff)
                self.assertEqual((sk2, ar2, aa2, secs2), (False, False, False, ["checks"]))

        # Missing plan step and commented kernel header must fail closed.
        for label, mutated_text, target_lineno in (
            ("missing-plan-step", CI_TEXT.replace("id: plan", "id: build_plan", 1), rel_line),
            ("commented-kernel-header", CI_TEXT.replace("  kernel:\n", "  kernel: # builds\n", 1), _line_for("name: Build kernel, signed modules, DTBs, and DTBO")),
        ):
            with self.subTest(fail_closed_variant=label):
                diff = f"@@ -{target_lineno},1 +{target_lineno},1 @@\n-    old\n+    new\n"
                sk, ar, aa, _ = ci_plan.classify_ci_workflow_diff(mutated_text, diff)
                self.assertTrue(sk and ar and aa)

        # Inline or block job-level properties added or commented out after `checks.steps:` must fail closed.
        kernel_line = _line_for("  kernel:")
        insert_at = kernel_line - 1  # 0-based index right before `  kernel:`
        for prop_line in (
            '    env: {GIT_CONFIG_NOSYSTEM: "1"}',
            "    if: false",
            "    permissions: read-all",
            "    defaults: {run: {shell: bash}}",
        ):
            with self.subTest(post_steps_prop=prop_line.strip()):
                mutated = "\n".join(lines[:insert_at] + [prop_line] + lines[insert_at:]) + "\n"
                diff = f"@@ -{insert_at},0 +{insert_at + 1},1 @@\n+{prop_line}\n"
                sk, ar, aa, _ = ci_plan.classify_ci_workflow_diff(mutated, diff)
                self.assertTrue(sk and ar and aa)

        # Commenting out an existing post-steps `checks` property must fail closed even without base_ci_text.
        commented = "\n".join(lines[:insert_at] + ["    # permissions: read-all"] + lines[insert_at:]) + "\n"
        comment_diff = f"@@ -{insert_at + 1},1 +{insert_at + 1},1 @@\n-    permissions: read-all\n+    # permissions: read-all\n"
        sk, ar, aa, _ = ci_plan.classify_ci_workflow_diff(commented, comment_diff)
        self.assertTrue(sk and ar and aa)

        # Inserting a step inside `steps.plan` fails closed without base_ci_text (2-arg guard).
        split_at = _line_for('echo "run_build=${RUN_BUILD}" | tee -a "${GITHUB_OUTPUT}"')
        injected = ["      - name: Report build scope", "        run: |"]
        mutated_split = "\n".join(lines[: split_at - 1] + injected + lines[split_at - 1 :]) + "\n"
        split_diff = f"@@ -{split_at - 1},0 +{split_at},2 @@\n+{injected[0]}\n+{injected[1]}\n"
        sk, ar, aa, _ = ci_plan.classify_ci_workflow_diff(mutated_split, split_diff)
        self.assertTrue(sk and ar and aa)

        # Mixed hunk removing planner lines and renaming the immediately following step
        # must fail closed both via dual-revision `old_owners` AND via the 2-arg guard.
        next_step_line = _line_for("name: Shell syntax and device profile checks")
        plan_tail_line = next_step_line - 2  # `          fi` at end of `steps.plan`
        removed_slice = lines[plan_tail_line - 1 : next_step_line]
        renamed_header = "      - name: Shell syntax and device profile checks (renamed)"
        mutated_mixed = "\n".join(lines[: plan_tail_line - 1] + [renamed_header] + lines[next_step_line:]) + "\n"
        mixed_diff = (
            f"@@ -{plan_tail_line},{len(removed_slice)} +{plan_tail_line},1 @@\n"
            + "".join(f"-{l}\n" for l in removed_slice)
            + f"+{renamed_header}\n"
        )
        for base_arg, expected_sec in ((CI_TEXT, "checks:plan"), (None, "<plan-boundary-step>")):
            with self.subTest(mixed_boundary_has_base=base_arg is not None):
                sk, ar, aa, secs = ci_plan.classify_ci_workflow_diff(mutated_mixed, mixed_diff, base_ci_text=base_arg)
                self.assertTrue(sk and ar and aa)
                self.assertIn(expected_sec, secs)

        # Malformed hunk fails closed.
        shared_k, all_r, all_a, _ = ci_plan.classify_ci_workflow_diff(CI_TEXT, "@@ bad hunk @@\n")
        self.assertTrue(shared_k and all_r and all_a)

    def test_non_master_branch_push_skips_builds(self) -> None:
        p = self._plan(["kernel/build.sh"], event="push", ref="refs/heads/feat/foo")
        self.assertFalse(p["run_build"])
        self.assertFalse(p["run_debian_build"])
        self.assertEqual(p["kernel_devices"], [])
        self.assertEqual(p["rootfs_devices"], [])

    def test_git_changed_files_handles_non_ascii_paths_unquoted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "ci-test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "ci-test@example.invalid"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            non_ascii = repo / "rootfs" / "overlay" / "café.conf"
            non_ascii.parent.mkdir(parents=True)
            non_ascii.write_text("ok=1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add non-ascii"], cwd=repo, check=True)

            changed = ci_plan._git_changed_files(repo, base_sha, "HEAD")
            self.assertEqual(changed, ["rootfs/overlay/café.conf"])
            p = self._plan(changed or [])
            self.assertEqual(p["kernel_devices"], [])
            self.assertEqual(p["rootfs_devices"], VERIFIED)


class TestCiWorkflowWiring(unittest.TestCase):
    def test_triggers_and_gpl_artifact_upload_gates(self) -> None:
        on_cfg = WORKFLOW[True]
        self.assertEqual(on_cfg["push"]["branches"], ["master"])
        self.assertEqual(on_cfg["push"]["tags"], ["v*"])
        self.assertIn("pull_request", on_cfg)
        self.assertEqual(on_cfg["workflow_dispatch"]["inputs"]["package_sources"]["default"], True)

        kernel_upload = next(
            s for s in WORKFLOW["jobs"]["kernel"]["steps"] if s.get("name") == "Upload boot bundle artifact"
        )
        base_deb_upload = next(
            s
            for s in WORKFLOW["jobs"]["base-rootfs-debian"]["steps"]
            if s.get("name") == "Upload Debian base rootfs artifact"
        )
        base_arch_upload = next(
            s
            for s in WORKFLOW["jobs"]["base-rootfs-arch"]["steps"]
            if s.get("name") == "Upload Arch base rootfs artifact"
        )
        dpkgs_upload = next(
            s
            for s in WORKFLOW["jobs"]["device-pkgs"]["steps"]
            if s.get("name") == "Upload device package bundle artifact"
        )
        self.assertEqual(kernel_upload["if"], "needs.checks.outputs.package_sources == 'true'")
        self.assertEqual(base_deb_upload["if"], "needs.checks.outputs.package_sources == 'true'")
        self.assertEqual(base_arch_upload["if"], "needs.checks.outputs.package_sources == 'true'")
        self.assertEqual(dpkgs_upload["if"], "needs.checks.outputs.package_sources == 'true'")
        self.assertNotIn("actions/cache", CI_TEXT)
        self.assertNotIn("actions/cache", DEBIAN_ROOTFS_ACTION_TEXT)
        self.assertNotIn("actions/cache", ARCH_ROOTFS_ACTION_TEXT)
        self.assertNotIn("actions/cache", DISPATCH_ROOTFS_ACTION_TEXT)
        self.assertNotIn("actions/cache", DEVICE_PKGS_ACTION_TEXT)

        # Verification-only jobs and composite actions must never upload downloadable binary artifacts.
        for label, steps in (
            ("device-pkgs-verify", WORKFLOW["jobs"]["device-pkgs-verify"]["steps"]),
            ("build-rootfs action", DISPATCH_ROOTFS_ACTION["runs"]["steps"]),
            ("build-rootfs-debian action", DEBIAN_ROOTFS_ACTION["runs"]["steps"]),
            ("build-rootfs-arch action", ARCH_ROOTFS_ACTION["runs"]["steps"]),
            ("build-device-pkgs action", DEVICE_PKGS_ACTION["runs"]["steps"]),
        ):
            self.assertFalse(
                any("upload-artifact" in str(step.get("uses", "")) for step in steps),
                f"{label} must never upload downloadable binary artifacts",
            )

        # Manual workflow_dispatch on a v* tag always forces package_sources=true.
        plan_script = next(s["run"] for s in WORKFLOW["jobs"]["checks"]["steps"] if s.get("id") == "plan")
        env = {
            "INPUT_DEVICE": "raven",
            "INPUT_DISTRO": "debian",
            "INPUT_BUILD_MODE": "custom",
            "INPUT_PACKAGE_SOURCES": "false",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/tags/v0.7.0",
            "GITHUB_EVENT_BEFORE": "",
        }
        res = _run_bash("set -e\n" + plan_script, extra_env=env, capture_github_output=True)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        out = dict(line.split("=", 1) for line in res.stdout.decode().splitlines())
        self.assertEqual(out["package_sources"], "true")

    def test_device_pkgs_boot_step_gates_release_tags_and_builds_verify_stub(self) -> None:
        steps = DEVICE_PKGS_ACTION["runs"]["steps"]
        mod_script = next(s["run"] for s in steps if s.get("id") == "boot")

        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)

            # Release tag with PACKAGE_SOURCES=false must fail closed.
            res_tag = _run_bash(
                mod_script,
                cwd=tmp,
                extra_env={"DEVICE": "rango", "PACKAGE_SOURCES": "false", "GITHUB_REF": "refs/tags/v0.7.0"},
            )
            self.assertNotEqual(res_tag.returncode, 0)
            self.assertIn("release tag builds require PACKAGE_SOURCES=true", res_tag.stderr.decode())

            # PACKAGE_SOURCES=true without downloaded boot-bundle must fail closed.
            res_missing = _run_bash(
                mod_script,
                cwd=tmp,
                extra_env={"DEVICE": "rango", "PACKAGE_SOURCES": "true", "GITHUB_REF": "refs/tags/v0.7.0"},
            )
            self.assertNotEqual(res_missing.returncode, 0)

            # Verification-only run synthesizes minimal modules.dep stub cleanly.
            res_verify = _run_bash(
                mod_script,
                cwd=tmp,
                extra_env={"DEVICE": "rango", "PACKAGE_SOURCES": "false", "GITHUB_REF": "refs/pull/36/merge"},
                capture_github_output=True,
            )
            self.assertEqual(res_verify.returncode, 0, res_verify.stderr.decode())
            out = dict(line.split("=", 1) for line in res_verify.stdout.decode().splitlines())
            self.assertEqual(out["source"], "ci-verify-stub")
            stub_tar = tmp / "out" / "rango" / "boot" / "modules-0.0.0-ci-verify.tar.zst"
            self.assertTrue(stub_tar.is_file())
            self.assertTrue((tmp / "out" / "rango" / "boot" / "boot-manifest.json").is_file())
            self.assertTrue((tmp / "out" / "rango" / "boot" / "SHA256SUMS.txt").is_file())

    def test_release_disk_safety_r2_consolidation_and_workflow_hygiene(self) -> None:
        # F0018: dead checks.outputs.devices removed.
        self.assertNotIn("devices", WORKFLOW["jobs"]["checks"]["outputs"])

        # BUG007: release job reclaims disk BEFORE downloading artifacts.
        rel_steps = WORKFLOW["jobs"]["release"]["steps"]
        reclaim_idx = next(
            i for i, s in enumerate(rel_steps) if s.get("uses") == "./.github/actions/reclaim-runner-disk"
        )
        dl_idx = next(i for i, s in enumerate(rel_steps) if "download-artifact" in str(s.get("uses", "")))
        self.assertLess(reclaim_idx, dl_idx)

        # BUG008 & BUG320: publish-release-apt-r2 and publish-release-pacman-r2 download only lightweight
        # package artifacts (base-debs-debian / base-arch-pkgs + device-pkgs-*, never base-rootfs-*),
        # and both release R2 jobs delegate to the shared publish-r2-repo action.
        apt_pub_steps = WORKFLOW["jobs"]["publish-release-apt-r2"]["steps"]
        apt_dls = [s for s in apt_pub_steps if "download-artifact" in str(s.get("uses", ""))]
        self.assertEqual([s["with"].get("name") or s["with"].get("pattern") for s in apt_dls], ["base-debs-debian", "device-pkgs-*"])
        self.assertTrue(any(s.get("uses") == "./.github/actions/publish-r2-repo" for s in apt_pub_steps))

        pac_pub_steps = WORKFLOW["jobs"]["publish-release-pacman-r2"]["steps"]
        pac_dls = [s for s in pac_pub_steps if "download-artifact" in str(s.get("uses", ""))]
        self.assertEqual([s["with"].get("name") or s["with"].get("pattern") for s in pac_dls], ["base-arch-pkgs", "device-pkgs-*"])
        self.assertTrue(any(s.get("uses") == "./.github/actions/publish-r2-repo" for s in pac_pub_steps))

        # BUG320: shared publish-r2-repo runs isolated APT verification and verifies Pacman .sig files live.
        pub_script = (REPO_ROOT / ".github" / "actions" / "publish-r2-repo" / "publish.sh").read_text(encoding="utf-8")
        self.assertIn("scripts/isolated-apt.sh", pub_script)
        self.assertIn("headless-phone.db.sig", pub_script)
        self.assertIn("repo-manifest.json.sig", pub_script)
        # Prove PYTHONPATH="${PWD}/apt" imports publish_r2.verify_live_sha256 without python3-apt shadowing.
        imp_chk = subprocess.run(
            ["python3", "-c", "from publish_r2 import verify_live_sha256; assert callable(verify_live_sha256)"],
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "apt")},
            capture_output=True,
            text=True,
        )
        self.assertEqual(imp_chk.returncode, 0, imp_chk.stderr)

        # BUG001 & F0003: apt-repo.yml triggers on kernel/VERSIONS.env and tools/_bionic_common.{sh,h},
        # has no dead build-and-verify outputs, and uses publish-r2-repo.
        apt_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "apt-repo.yml").read_text(encoding="utf-8"))
        for trigger in ("push", "pull_request"):
            paths = apt_wf[True][trigger]["paths"]
            self.assertIn("kernel/VERSIONS.env", paths)
            self.assertIn("tools/_bionic_common.sh", paths)
            self.assertIn("tools/_bionic_common.h", paths)
        self.assertNotIn("outputs", apt_wf["jobs"]["build-and-verify"])
        self.assertTrue(
            any(
                s.get("uses") == "./.github/actions/publish-r2-repo"
                for s in apt_wf["jobs"]["sign-and-publish-r2"]["steps"]
            )
        )

        # BUG321 & F0013 & F0015: btop-upstream-update.yml uses run_tests.py --fail-on-skip with
        # test_btop_recipe_reuse.py, pinned ALARM fetch, and shared gh_lookup.py.
        btop_wf_text = (REPO_ROOT / ".github" / "workflows" / "btop-upstream-update.yml").read_text(encoding="utf-8")
        self.assertIn("tools/run_tests.py --fail-on-skip", btop_wf_text)
        self.assertIn("tests/test_btop_recipe_reuse.py", btop_wf_text)
        self.assertIn(".github/actions/scripts/alarm-chroot.sh fetch", btop_wf_text)
        self.assertIn(".github/actions/scripts/gh-btop-lookup.py", btop_wf_text)

    def test_shared_action_helpers_isolated_apt_and_stage_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)

            # isolated-apt init produces a complete sandbox and apt.conf.
            sb = tmp / "apt-sb"
            res = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / ".github" / "actions" / "scripts" / "isolated-apt.sh"),
                    "init",
                    str(sb),
                    "--arch",
                    "arm64",
                    "--with-preferences",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            conf = (sb / "apt.conf").read_text(encoding="utf-8")
            self.assertIn('APT::Architecture "arm64";', conf)
            self.assertIn('Acquire::Retries "3";', conf)
            self.assertIn("Dir::Etc::preferencesparts", conf)

            # stage-dedup verifies checksums, accepts identical duplicates, skips prefix, rejects mismatched duplicates.
            d1, d2, dest = tmp / "d1", tmp / "d2", tmp / "dest"
            d1.mkdir()
            d2.mkdir()
            for d in (d1, d2):
                (d / "pkg-a.deb").write_bytes(b"same-bytes")
                (d / "headless-btop-1.deb").write_bytes(b"skip-me")
            (d1 / "pkg-b.deb").write_bytes(b"only-in-d1")
            for d in (d1, d2):
                subprocess.run(
                    ["bash", "-c", "LC_ALL=C sha256sum *.deb > SHA256SUMS.txt"],
                    cwd=d,
                    check=True,
                )
            ok = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / ".github" / "actions" / "scripts" / "stage-dedup.sh"),
                    "--dest-dir",
                    str(dest),
                    "--pkg-glob",
                    "*.deb",
                    "--skip-prefix",
                    "headless-btop-",
                    "--",
                    str(d1),
                    str(d2),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(sorted(p.name for p in dest.iterdir()), ["pkg-a.deb", "pkg-b.deb"])

            # Mutating pkg-a.deb in d2 must fail closed as non-reproducible.
            (d2 / "pkg-a.deb").write_bytes(b"divergent-bytes")
            subprocess.run(["bash", "-c", "LC_ALL=C sha256sum *.deb > SHA256SUMS.txt"], cwd=d2, check=True)
            bad = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / ".github" / "actions" / "scripts" / "stage-dedup.sh"),
                    "--dest-dir",
                    str(tmp / "dest2"),
                    "--pkg-glob",
                    "*.deb",
                    "--",
                    str(d1),
                    str(d2),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("non-reproducible duplicate", bad.stderr)


if __name__ == "__main__":
    unittest.main()
