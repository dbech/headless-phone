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

    def test_warm_mainline_rebuild_cleans_sound_and_removed_patch_edits(self) -> None:
        """BUG016: warm mainline rebuilds clean untracked sound/* files and reset edits even when all patches are removed."""
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@headless-phone.local",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@headless-phone.local",
        }
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            upstream = root / "upstream_kernel"
            upstream.mkdir()
            subprocess.run(["git", "init", "-b", "main", str(upstream)], check=True, capture_output=True, env=git_env)
            (upstream / "sound" / "soc" / "codecs").mkdir(parents=True)
            (upstream / "sound" / "soc" / "codecs" / "Makefile").write_text("obj-y += base.o\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(upstream), "add", "."], check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "-C", str(upstream), "commit", "-m", "init"], check=True, capture_output=True, env=git_env)

            shadow = root / "repo"
            (shadow / "kernel").mkdir(parents=True)
            for fn in ("build.sh", "VERSIONS.env", "merge_fragment.py", "headless.fragment", "mainline-trim.fragment"):
                (shadow / "kernel" / fn).write_text((REPO_ROOT / "kernel" / fn).read_text(encoding="utf-8"), encoding="utf-8")
            dev = shadow / "devices" / "testxun"
            (dev / "patches").mkdir(parents=True)
            (dev / "device.env").write_text(
                'DEVICE_CODENAME="testxun"\n'
                'DEVICE_NAME="Test Xun"\n'
                'DEVICE_ARCH="arm64"\n'
                'KERNEL_BACKEND="mainline"\n'
                f'DEVICE_KERNEL_REPO="{upstream}"\n'
                'DEVICE_KERNEL_BRANCH="main"\n'
                'DEVICE_KERNEL_COMMIT=""\n'
                'KERNEL_IMAGE="Image"\n'
                'HAS_DTBO="0"\n',
                encoding="utf-8",
            )
            patch_path = dev / "patches" / "0001-add-fs1815.patch"
            patch_path.write_text(
                "diff --git a/sound/soc/codecs/Makefile b/sound/soc/codecs/Makefile\n"
                "--- a/sound/soc/codecs/Makefile\n"
                "+++ b/sound/soc/codecs/Makefile\n"
                "@@ -1 +1,2 @@\n"
                " obj-y += base.o\n"
                "+obj-m += fs1815.o\n"
                "diff --git a/sound/soc/codecs/fs1815.c b/sound/soc/codecs/fs1815.c\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/sound/soc/codecs/fs1815.c\n"
                "@@ -0,0 +1 @@\n"
                "+int fs1815_init(void) { return 0; }\n",
                encoding="utf-8",
            )

            # Stub `make` that stops cleanly right after patch application so we test the real build_mainline flow.
            stub_bin = root / "bin"
            stub_bin.mkdir()
            stub_make = stub_bin / "make"
            stub_make.write_text("#!/bin/sh\necho STUB_MAKE_REACHED\nexit 99\n", encoding="utf-8")
            os.chmod(stub_make, 0o755)

            workdir = root / "work"
            out_dir = root / "out"
            run_env = {
                **os.environ,
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
                "BUILD_WORKDIR": str(workdir),
                "OUT_DIR": str(out_dir),
                "CROSS_COMPILE": "aarch64-linux-gnu-",
                "USE_CCACHE": "0",
            }
            cached_src = workdir / "kernel_mainline_testxun"

            # Run 1: clones and creates untracked sound/soc/codecs/fs1815.c.
            r1 = subprocess.run(["bash", str(shadow / "kernel" / "build.sh"), "testxun"], env=run_env, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 99, r1.stdout + r1.stderr)
            self.assertIn("STUB_MAKE_REACHED", r1.stdout)
            self.assertTrue((cached_src / "sound/soc/codecs/fs1815.c").is_file())

            # Run 2 (warm rebuild): MUST clean sound/soc/codecs/fs1815.c before re-applying 0001-add-fs1815.patch!
            r2 = subprocess.run(["bash", str(shadow / "kernel" / "build.sh"), "testxun"], env=run_env, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 99, r2.stdout + r2.stderr)
            self.assertIn("STUB_MAKE_REACHED", r2.stdout)
            self.assertNotIn("does not apply cleanly", r2.stderr)

            # Run 3 (all patches removed in custom mode): MUST still reset tracked edits and untracked sound/ files!
            patch_path.unlink()
            r3 = subprocess.run(["bash", str(shadow / "kernel" / "build.sh"), "testxun"], env=run_env, capture_output=True, text=True)
            self.assertEqual(r3.returncode, 99, r3.stdout + r3.stderr)
            self.assertFalse((cached_src / "sound/soc/codecs/fs1815.c").exists())
            self.assertEqual((cached_src / "sound/soc/codecs/Makefile").read_text(encoding="utf-8"), "obj-y += base.o\n")

    def test_verify_kernel_vermagic_checks_configured_image_and_zstd(self) -> None:
        """BUG021 & F0049: verify_kernel_vermagic checks the configured KERNEL_IMAGE (including .lz4 and .zst)."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            stub_bin = root / "bin"
            stub_bin.mkdir()
            vm = "6.18.66-rango SMP preempt mod_unload aarch64"
            modinfo = stub_bin / "modinfo"
            modinfo.write_text(f"#!/bin/sh\necho '{vm}'\n", encoding="utf-8")
            os.chmod(modinfo, 0o755)

            kout = root / "kout"
            kout.mkdir()
            (kout / "a.ko").write_bytes(b"\x7fELF")
            # Image matches vermagic, while Image.lz4 has a stale vermagic -> checking Image.lz4 MUST fail!
            (kout / "Image").write_bytes(vm.encode("ascii") + b"\x00" * 64)
            bad_lz4 = subprocess.run(["lz4", "-c"], input=b"6.18.66-stale SMP\x00", capture_output=True, check=True).stdout
            (kout / "Image.lz4").write_bytes(bad_lz4)

            env = {**os.environ, "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}"}
            r_bad = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", f"source '{KERNEL_BUILD}'; verify_kernel_vermagic '{kout}' '{kout}/Image.lz4'"],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("does not match module vermagic", r_bad.stderr)

            # Good Image.lz4 + good Image.zst both pass even when uncompressed Image has stale contents.
            (kout / "Image").write_bytes(b"stale-uncompressed-image")
            good_lz4 = subprocess.run(["lz4", "-c"], input=vm.encode("ascii") + b"\x00" * 64, capture_output=True, check=True).stdout
            (kout / "Image.lz4").write_bytes(good_lz4)
            r_lz4 = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", f"source '{KERNEL_BUILD}'; verify_kernel_vermagic '{kout}' '{kout}/Image.lz4' && echo \"$VERIFIED_VERMAGIC|$VERIFIED_KO_COUNT\""],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(r_lz4.returncode, 0, r_lz4.stderr)
            self.assertEqual(r_lz4.stdout.strip(), f"{vm}|1")

            good_zst = subprocess.run(["zstd", "-q", "-c"], input=vm.encode("ascii") + b"\x00" * 64, capture_output=True, check=True).stdout
            (kout / "Image.zst").write_bytes(good_zst)
            r_zst = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", f"source '{KERNEL_BUILD}'; verify_kernel_vermagic '{kout}' '{kout}/Image.zst'"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(r_zst.returncode, 0, r_zst.stderr)


if __name__ == "__main__":
    unittest.main()
