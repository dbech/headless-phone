#!/usr/bin/env python3
"""Unit tests for native ARM64 mainline kernel runners and mainline Kconfig trimming."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import subprocess
import unittest

import yaml

from kernel.merge_fragment import merge_defconfig
from tools import ci_plan

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
KERNEL_BUILD = REPO_ROOT / "kernel" / "build.sh"
TRIM_FRAGMENT = REPO_ROOT / "kernel" / "mainline-trim.fragment"
HEADLESS_FRAGMENT = REPO_ROOT / "kernel" / "headless.fragment"

CI_TEXT = CI_PATH.read_text(encoding="utf-8")
WORKFLOW = yaml.safe_load(CI_TEXT)
PLAN_SCRIPT = next(s["run"] for s in WORKFLOW["jobs"]["checks"]["steps"] if s.get("id") == "plan")


def _parse_fragment(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s:
            continue
        if (m := re.match(r"^(CONFIG_[A-Za-z0-9_]+)=(.*)$", s)):
            out[m.group(1)] = m.group(2)
        elif (m := re.match(r"^# (CONFIG_[A-Za-z0-9_]+) is not set$", s)):
            out[m.group(1)] = "n"
    return out


def _run_plan(device: str, distro: str = "debian", *, event: str = "workflow_dispatch", ref: str = "refs/heads/master") -> dict[str, str]:
    env = {
        "INPUT_DEVICE": device,
        "INPUT_DISTRO": distro,
        "INPUT_PANEL": "",
        "INPUT_BUILD_MODE": "custom",
        "INPUT_PACKAGE_SOURCES": "true",
        "GITHUB_EVENT_NAME": event,
        "GITHUB_REF": ref,
        "GITHUB_EVENT_BEFORE": "",
    }
    setup = "".join(f"{k}={shlex.quote(v)}\n" for k, v in env.items())
    setup += 'set -e\nGITHUB_OUTPUT="$(mktemp)"\ntrap \'rm -f "$GITHUB_OUTPUT"\' EXIT\n'
    proc_env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
    res = subprocess.run(
        ["bash", "-s"],
        cwd=REPO_ROOT,
        env=proc_env,
        input=(setup + "(\n" + PLAN_SCRIPT + ') >/dev/null\ncat "$GITHUB_OUTPUT"\n').encode("utf-8"),
        capture_output=True,
        timeout=60,
    )
    if res.returncode != 0:
        raise AssertionError(f"plan script failed: {res.stderr.decode()}")
    return dict(line.split("=", 1) for line in res.stdout.decode().splitlines())


class TestMainlineComputeTrim(unittest.TestCase):
    def test_kernel_matrix_routes_mainline_to_arm64_and_kleaf_to_x86_64(self) -> None:
        out = _run_plan("all", "debian")
        matrix = json.loads(out["kernel_matrix"])
        by_device = {entry["device"]: entry["runner"] for entry in matrix}
        self.assertEqual(
            by_device,
            {
                "raven": "ubuntu-24.04",
                "oriole": "ubuntu-24.04",
                "rango": "ubuntu-24.04",
                "pdx223": "ubuntu-24.04-arm",
                "flame": "ubuntu-24.04-arm",
                "xun": "ubuntu-24.04-arm",
            },
        )

        tag_out = _run_plan("raven", "debian", event="push", ref="refs/tags/v0.8.0")
        tag_matrix = json.loads(tag_out["kernel_matrix"])
        self.assertEqual(
            tag_matrix,
            [
                {"device": "raven", "runner": "ubuntu-24.04"},
                {"device": "pdx223", "runner": "ubuntu-24.04-arm"},
                {"device": "rango", "runner": "ubuntu-24.04"},
                {"device": "flame", "runner": "ubuntu-24.04-arm"},
            ],
        )

    def test_workflow_kernel_job_uses_dynamic_runner_and_skips_kleaf_cleanup_on_arm64(self) -> None:
        kernel_job = WORKFLOW["jobs"]["kernel"]
        self.assertEqual(kernel_job["runs-on"], "${{ matrix.runner }}")
        self.assertIn("needs.checks.outputs.kernel_matrix", kernel_job["strategy"]["matrix"]["include"])
        reclaim = next(s for s in kernel_job["steps"] if s.get("name") == "Reclaim runner disk space for Kleaf")
        self.assertEqual(reclaim["if"], "matrix.runner != 'ubuntu-24.04-arm'")
        self.assertNotIn("actions/cache", CI_TEXT)
        self.assertIn("kernel/mainline-trim.fragment", CI_TEXT)

    def test_mainline_trim_fragment_never_conflicts_with_required_fragments(self) -> None:
        trim_syms = _parse_fragment(TRIM_FRAGMENT)
        self.assertGreaterEqual(len(trim_syms), 25)
        for sym, val in trim_syms.items():
            self.assertEqual(val, "n", f"mainline-trim.fragment should only disable options, found {sym}={val}")

        # Must NEVER disable CONFIG_MD (wraps CONFIG_BLK_DEV_DM / DM_VERITY), CONFIG_PCI, or CONFIG_KVM.
        for must_not_disable in (
            "CONFIG_MD",
            "CONFIG_BLK_DEV_DM",
            "CONFIG_DM_VERITY",
            "CONFIG_PCI",
            "CONFIG_KVM",
            "CONFIG_USB",
            "CONFIG_USB_NET_DRIVERS",
            "CONFIG_USB_RTL8152",
            "CONFIG_WLAN",
            "CONFIG_DRM",
            "CONFIG_DRM_MSM",
            "CONFIG_SND_SOC",
            "CONFIG_SND_USB_AUDIO",
        ):
            self.assertNotIn(must_not_disable, trim_syms)

        headless_syms = _parse_fragment(HEADLESS_FRAGMENT)
        for device in ("flame", "pdx223", "xun"):
            with self.subTest(device=device):
                dev_frag = REPO_ROOT / "devices" / device / "kernel.fragment"
                dev_syms = _parse_fragment(dev_frag)
                enabled_required = {
                    k: v for k, v in {**headless_syms, **dev_syms}.items() if v != "n"
                }
                overlap = sorted(set(trim_syms) & set(enabled_required))
                self.assertEqual(
                    overlap,
                    [],
                    f"mainline-trim.fragment conflicts with enabled symbols for {device}: {overlap}",
                )

                # Simulate merge_defconfig pipeline: base defconfig -> trim -> headless -> device.
                synthetic_base = "\n".join(
                    [f"{k}=y" for k in sorted(trim_syms)]
                    + ["CONFIG_MD=y", "CONFIG_PCI=y", "CONFIG_KVM=y", "CONFIG_USB_RTL8152=m"]
                ) + "\n"
                merged = synthetic_base
                for fp in (TRIM_FRAGMENT, HEADLESS_FRAGMENT, dev_frag):
                    merged, _, _ = merge_defconfig(merged, fp.read_text(encoding="utf-8"))
                for sym in trim_syms:
                    self.assertIn(f"# {sym} is not set", merged)
                for sym, val in enabled_required.items():
                    self.assertIn(f"{sym}={val}", merged)

    def test_ci_plan_scopes_mainline_trim_fragment_to_mainline_only(self) -> None:
        plan = ci_plan.plan_automatic_ci(
            REPO_ROOT,
            event="pull_request",
            ref="refs/pull/1/merge",
            verified_devices=["raven", "pdx223", "rango", "flame"],
            changed_files=["kernel/mainline-trim.fragment"],
        )
        self.assertEqual(plan["kernel_devices"], ["pdx223", "flame"])
        self.assertEqual(plan["rootfs_devices"], ["pdx223", "flame"])

    def test_shell_syntax_and_lf_hygiene(self) -> None:
        for path in (KERNEL_BUILD, TRIM_FRAGMENT, CI_PATH):
            self.assertNotIn(b"\r\n", path.read_bytes(), f"CRLF detected in {path}")
        res = subprocess.run(["bash", "-n", str(KERNEL_BUILD)], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
