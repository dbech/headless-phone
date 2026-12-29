#!/usr/bin/env python3
"""Unit tests for kernel/initramfs/Arch/CI build compute optimizations."""

from __future__ import annotations

import pathlib
import subprocess
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
KERNEL_BUILD = REPO_ROOT / "kernel" / "build.sh"
INITRAMFS_BUILD = REPO_ROOT / "initramfs" / "build.sh"
ARCH_BUILD = REPO_ROOT / "rootfs" / "arch" / "build.sh"
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _extract_bash_fn(script_text: str, fn_name: str) -> str:
    lines = script_text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{fn_name}() {{"))
    out = []
    for ln in lines[start:]:
        out.append(ln)
        if ln == "}":
            break
    return "\n".join(out) + "\n"


def _run_bash(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=REPO_ROOT,
        env=env,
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

        # Real mainline device profiles build only their configured DTBs (1-2 instead of 370+).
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

        # Deduplicates overlapping DTB_FILES / EXTRA_DTB_FILES / DTBO_FILES.
        dedup = _run_bash(
            f"DTB_FILES='qcom/a.dtb qcom/a.dtb'\n"
            f"EXTRA_DTB_FILES='qcom/b.dtb'\n"
            f"DTBO_FILES='qcom/c.dtbo qcom/a.dtb'\n"
            f"{fn}resolve_mainline_dtb_targets\n"
        )
        self.assertEqual(dedup.returncode, 0, dedup.stderr)
        self.assertEqual(dedup.stdout.strip().splitlines(), ["qcom/a.dtb", "qcom/b.dtb", "qcom/c.dtbo"])

        # MAINLINE_ALL_DTBS=1, empty DTB_FILES, bare filenames, or traversal fall back safely to `dtbs`.
        for label, setup in (
            ("opt-in-all", "MAINLINE_ALL_DTBS=1\nDTB_FILES='qcom/a.dtb'\n"),
            ("empty", "DTB_FILES=''\n"),
            ("bare-name", "DTB_FILES='a.dtb'\n"),
            ("traversal", "DTB_FILES='qcom/../evil.dtb'\n"),
        ):
            with self.subTest(fallback=label):
                res = _run_bash(f"{setup}{fn}resolve_mainline_dtb_targets\n")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.strip().splitlines(), ["dtbs"])

    def test_kernel_build_flags_and_ci_defaults(self) -> None:
        text = KERNEL_BUILD.read_text(encoding="utf-8")
        # CI defaults USE_CCACHE=0 for clean reproducible CI builds; local defaults to auto.
        self.assertIn('if [[ "${CI:-}" == "true" ]]; then\n    USE_CCACHE="0"', text)
        self.assertIn('make_args+=("CC=ccache ${cc_bin}")', text)
        self.assertIn('--disk_cache=${KLEAF_DISK_CACHE}', text)
        self.assertIn('--local_ram_resources=${KLEAF_LOCAL_RAM_MB}', text)
        # Mainline make invocation passes targeted DTB targets instead of catch-all `dtbs`.
        self.assertNotIn('"${img_target}" dtbs modules', text)
        self.assertIn('"${img_target}" "${dtb_targets[@]}" modules', text)

    def test_parallel_zstd_and_smart_disk_reclaim(self) -> None:
        initramfs_text = INITRAMFS_BUILD.read_text(encoding="utf-8")
        self.assertIn("tar -I 'zstd -T0' -cf \"${BOOT_OUT}/modules-${KVER}.tar.zst\"", initramfs_text)

        ci_text = CI_YML.read_text(encoding="utf-8")
        wf = yaml.safe_load(ci_text)
        kernel_steps = {s["name"]: s["run"] for s in wf["jobs"]["kernel"]["steps"] if "run" in s}

        reclaim = kernel_steps["Reclaim runner disk space for Kleaf"]
        self.assertIn('KERNEL_BACKEND:-}" == "mainline"', reclaim)
        self.assertIn("FREE_GIB >= 12", reclaim)
        self.assertIn('sudo rm -rf "${dir}" &', reclaim)
        self.assertIn('wait "${pid}"', reclaim)

        # Heavy tar archives in kernel job use multi-threaded zstd (-T0).
        self.assertIn("tar -I 'zstd -T0' -cf \"${ARTIFACT_DIR}/${BB_SRC_ARCHIVE}\"", ci_text)
        self.assertIn("tar -I 'zstd -T0' -cf \"${ARTIFACT_DIR}/${E2FSCK_SRC_ARCHIVE}\"", ci_text)
        self.assertIn("tar -I 'zstd -T0' -cf \"${ARTIFACT_DIR}/${BUNDLE_NAME}\"", ci_text)
        # Still zero actions/cache in ci.yml.
        self.assertNotIn("actions/cache", ci_text)

    def test_arch_rootfs_alarm_cache_verifies_gpg_always(self) -> None:
        text = ARCH_BUILD.read_text(encoding="utf-8")
        self.assertIn("ALARM_CACHE", text)
        self.assertIn('alarm_tar="${ALARM_CACHE}/ArchLinuxARM-aarch64-latest.tar.gz"', text)
        self.assertIn('tmp_tar="${alarm_tar}.tmp.$$"', text)
        # Both fresh downloads and cached hits must be verified with gpgv against the pinned keyring.
        self.assertGreaterEqual(text.count('gpgv --keyring "$(realpath "$work/alarm.gpg")"'), 2)
        self.assertIn('-xzpf "$alarm_tar" -C "$root"', text)
        # build_image runs in a child `bash -euo pipefail -c build_image`, so alarm_tar must be exported.
        self.assertIn("export work alarm_tar ", text)

    def test_shell_syntax_and_lf_hygiene(self) -> None:
        for script_path in (KERNEL_BUILD, INITRAMFS_BUILD, ARCH_BUILD):
            raw = script_path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF in {script_path}")
            res = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, f"bash -n failed on {script_path}: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
