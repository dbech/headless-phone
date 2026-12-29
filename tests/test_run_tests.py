#!/usr/bin/env python3
"""Unit tests for tools/run_tests.py parallel runner and HEADLESS_ZSTD_LEVEL validation."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from packages import _arch_pkg
from rootfs import build_system_bundle
from tools import run_tests

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestRunTestsRunner(unittest.TestCase):
    def test_resolve_test_modules_handles_paths_and_names(self) -> None:
        mods = run_tests.resolve_test_modules(
            ["tests/test_ci_plan.py", "test_lm", "tests.test_vpu"],
            tests_dir=REPO_ROOT / "tests",
        )
        self.assertEqual(mods, ["tests.test_ci_plan", "tests.test_lm", "tests.test_vpu"])

        all_mods = run_tests.resolve_test_modules([], tests_dir=REPO_ROOT / "tests")
        self.assertGreaterEqual(len(all_mods), 40)
        self.assertIn("tests.test_run_tests", all_mods)

    def test_runner_parallel_pass_fail_and_fail_on_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td)
            (tdir / "test_ok.py").write_text(
                "import unittest\n"
                "class OkTest(unittest.TestCase):\n"
                "    def test_pass(self):\n"
                "        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            (tdir / "test_skip.py").write_text(
                "import unittest\n"
                "class SkipTest(unittest.TestCase):\n"
                "    @unittest.skip('demo')\n"
                "    def test_skipped(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            (tdir / "test_fail.py").write_text(
                "import unittest\n"
                "class FailTest(unittest.TestCase):\n"
                "    def test_boom(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            (tdir / "test_unexp.py").write_text(
                "import unittest\n"
                "class UnexpTest(unittest.TestCase):\n"
                "    @unittest.expectedFailure\n"
                "    def test_passes(self):\n"
                "        self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )

            # Use a tiny package layout under PYTHONPATH so worker processes can import tests.<mod>.
            pkg = tdir / "tests"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            for name in ("test_ok.py", "test_skip.py", "test_fail.py", "test_unexp.py"):
                (tdir / name).rename(pkg / name)

            env = {**os.environ, "PYTHONPATH": f"{tdir}:{REPO_ROOT}"}
            run_ok = subprocess.run(
                [sys.executable, str(REPO_ROOT / "tools" / "run_tests.py"), "--tests-dir", str(pkg), "-j", "2", "test_ok"],
                cwd=tdir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(run_ok.returncode, 0, run_ok.stdout + run_ok.stderr)
            self.assertIn("Ran 1 tests across 1 modules", run_ok.stdout)

            run_skip_fail = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "run_tests.py"),
                    "--tests-dir",
                    str(pkg),
                    "--fail-on-skip",
                    "-j",
                    "1",
                    "test_skip",
                ],
                cwd=tdir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(run_skip_fail.returncode, 1)
            self.assertIn("disallowed by --fail-on-skip", run_skip_fail.stderr)

            run_fail = subprocess.run(
                [sys.executable, str(REPO_ROOT / "tools" / "run_tests.py"), "--tests-dir", str(pkg), "-j", "1", "test_fail"],
                cwd=tdir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(run_fail.returncode, 1)
            self.assertIn("FAIL:", run_fail.stderr)

            run_unexp = subprocess.run(
                [sys.executable, str(REPO_ROOT / "tools" / "run_tests.py"), "--tests-dir", str(pkg), "-j", "1", "test_unexp"],
                cwd=tdir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(run_unexp.returncode, 1)
            self.assertIn("UNEXPECTED SUCCESS:", run_unexp.stderr)

    def test_zstd_level_env_validation_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "root"
            (root / "usr" / "bin").mkdir(parents=True)
            (root / "usr" / "bin" / "hello").write_text("hi\n", encoding="utf-8")
            out_dir = pathlib.Path(td) / "out"

            for bad in ("0", "20", "-1", "fast"):
                with self.subTest(bad=bad), mock.patch.dict(os.environ, {"HEADLESS_ZSTD_LEVEL": bad}):
                    with self.assertRaisesRegex(ValueError, "HEADLESS_ZSTD_LEVEL"):
                        _arch_pkg.build_arch_package(
                            pkg_root=root,
                            out_dir=out_dir,
                            pkgname="demo",
                            pkgbase="demo",
                            pkgver="1.0",
                            pkgrel="1",
                            arch="any",
                            pkgdesc="demo",
                            url="https://example.invalid",
                            packager="test",
                            builddate=1700000000,
                            licenses=["MIT"],
                            depends=[],
                            optdepends=[],
                            provides=[],
                            conflicts=[],
                            replaces=[],
                            backups=[],
                        )

            conf = pathlib.Path(td) / "conf"
            conf.mkdir()
            for fn in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (conf / fn).write_text("xun\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HEADLESS_ZSTD_LEVEL": "99"}):
                with self.assertRaisesRegex(ValueError, "HEADLESS_ZSTD_LEVEL"):
                    build_system_bundle.build_system_bundle(
                        device="xun",
                        version="v1",
                        git_sha="local",
                        overlay_dir=REPO_ROOT / "rootfs" / "overlay",
                        conf_stage=conf,
                        output_tar=out_dir / "bundle.tar.zst",
                    )


if __name__ == "__main__":
    unittest.main()
