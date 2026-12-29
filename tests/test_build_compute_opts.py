#!/usr/bin/env python3
"""Unit tests for kernel build RAM-aware parallelism and targeted mainline DTB selection."""

from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
KERNEL_BUILD = REPO_ROOT / "kernel" / "build.sh"


def _extract_bash_fn(script_text: str, fn_name: str) -> str:
    lines = script_text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{fn_name}() {{"))
    out = []
    for ln in lines[start:]:
        out.append(ln)
        if ln == "}":
            break
    return "\n".join(out) + "\n"


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "MAINLINE_ALL_DTBS",
        "DTB_FILES",
        "EXTRA_DTB_FILES",
        "DTBO_FILES",
        "HAS_DTBO",
        "PREBUILT_DTBO",
    ):
        env.pop(key, None)
    return env


def _run_bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=REPO_ROOT,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestBuildComputeOptimizations(unittest.TestCase):
    def test_resolve_default_jobs_caps_by_ram_below_24gib(self) -> None:
        fn = _extract_bash_fn(KERNEL_BUILD.read_text(encoding="utf-8"), "resolve_default_jobs")
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            cases = [
                # (cpus, mem_gib, expected)
                (4, 16, "4"),    # GitHub ubuntu-24.04 runner: 4 vCPU / 16 GiB -> 4
                (6, 21, "6"),    # 6 vCPU / 21 GiB -> 6
                (16, 15, "7"),   # 16 vCPU / 15 GiB WSL2 -> capped at 7 to avoid OOM
                (8, 8, "4"),     # 8 vCPU / 8 GiB -> 4
                (16, 3, "2"),    # low-RAM floor -> 2
                (16, 32, "8"),   # >=24 GiB -> existing cap of 8
            ]
            for cpus, mem_gib, expected in cases:
                with self.subTest(cpus=cpus, mem_gib=mem_gib):
                    meminfo = tmp / f"meminfo-{cpus}-{mem_gib}"
                    meminfo.write_text(f"MemTotal:       {mem_gib * 1024 * 1024} kB\n", encoding="utf-8")
                    res = _run_bash(f"{fn}resolve_default_jobs {cpus} '{meminfo}'\n")
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertEqual(res.stdout.strip(), expected)

    def test_resolve_mainline_dtb_targets_scopes_to_device_dtbs(self) -> None:
        fn = _extract_bash_fn(KERNEL_BUILD.read_text(encoding="utf-8"), "resolve_mainline_dtb_targets")

        for device, expected in (
            ("flame", ["qcom/sm8150-google-flame.dtb"]),
            ("pdx223", ["qcom/sm8450-sony-xperia-nagara-pdx223.dtb"]),
            ("xun", ["qcom/sm6225-xiaomi-xun.dtb", "qcom/sm6225-xiaomi-xun-boe.dtb"]),
        ):
            with self.subTest(device=device):
                script = (
                    f"source kernel/VERSIONS.env\n"
                    f"source devices/{device}/device.env\n"
                    f"{fn}"
                    f"resolve_mainline_dtb_targets\n"
                )
                res = _run_bash(script)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.strip().splitlines(), expected)

        # Deduplicates overlapping DTB_FILES / EXTRA_DTB_FILES / DTBO_FILES (only when HAS_DTBO=1 without PREBUILT_DTBO).
        dedup = _run_bash(
            f"HAS_DTBO=1\n"
            f"DTB_FILES='qcom/a.dtb qcom/a.dtb'\n"
            f"EXTRA_DTB_FILES='qcom/b.dtb'\n"
            f"DTBO_FILES='qcom/c.dtbo qcom/a.dtb'\n"
            f"{fn}resolve_mainline_dtb_targets\n"
        )
        self.assertEqual(dedup.returncode, 0, dedup.stderr)
        self.assertEqual(dedup.stdout.strip().splitlines(), ["qcom/a.dtb", "qcom/b.dtb", "qcom/c.dtbo"])

        # DTBO_FILES is skipped when HAS_DTBO=0 or PREBUILT_DTBO is set.
        skip_dtbo = _run_bash(
            f"HAS_DTBO=0\n"
            f"DTB_FILES='qcom/a.dtb'\n"
            f"DTBO_FILES='qcom/c.dtbo'\n"
            f"{fn}resolve_mainline_dtb_targets\n"
        )
        self.assertEqual(skip_dtbo.returncode, 0, skip_dtbo.stderr)
        self.assertEqual(skip_dtbo.stdout.strip().splitlines(), ["qcom/a.dtb"])

        # MAINLINE_ALL_DTBS=1, empty DTB_FILES, bare filenames, or non-normalized paths fall back safely to `dtbs`.
        for label, setup in (
            ("opt-in-all", "MAINLINE_ALL_DTBS=1\nDTB_FILES='qcom/a.dtb'\n"),
            ("empty", "DTB_FILES=''\n"),
            ("bare-name", "DTB_FILES='a.dtb'\n"),
            ("traversal", "DTB_FILES='qcom/../evil.dtb'\n"),
            ("leading-dot", "DTB_FILES='./qcom/a.dtb'\n"),
            ("double-slash", "DTB_FILES='qcom//a.dtb'\n"),
            ("dot-segment", "DTB_FILES='qcom/./a.dtb'\n"),
            ("hidden-dtb", "DTB_FILES='qcom/.dtb'\n"),
        ):
            with self.subTest(fallback=label):
                res = _run_bash(f"{setup}{fn}resolve_mainline_dtb_targets\n")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.strip().splitlines(), ["dtbs"])


if __name__ == "__main__":
    unittest.main()
