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
    def test_resolve_test_targets_handles_paths_and_inventory(self) -> None:
        self.assertFalse(hasattr(run_tests, "resolve_test_modules"))
        mods = [
            t.name
            for t in run_tests.resolve_test_targets(
                ["tests/test_ci_plan.py", "test_lm", "tests.test_vpu"],
                tests_dir=REPO_ROOT / "tests",
            )
        ]
        self.assertEqual(mods, ["tests.test_ci_plan", "tests.test_lm", "tests.test_vpu"])

        all_mods = [t.name for t in run_tests.resolve_test_targets([], tests_dir=REPO_ROOT / "tests")]
        expected = {f"tests.{p.stem}" for p in (REPO_ROOT / "tests").glob("test_*.py")}
        self.assertTrue(expected.issubset(set(all_mods)))

        # Paths outside tests_dir must fail closed.
        with self.assertRaises(ValueError):
            run_tests.resolve_test_targets(["tools/run_tests.py"], tests_dir=REPO_ROOT / "tests")

    def test_runner_parallel_workers_errors_skips_unexpected_and_zero_tests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td)
            pkg = tdir / "tests"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "test_ok1.py").write_text(
                "import unittest\n"
                "class Ok1Test(unittest.TestCase):\n"
                "    def test_pass(self):\n"
                "        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            (pkg / "test_ok2.py").write_text(
                "import unittest\n"
                "class Ok2Test(unittest.TestCase):\n"
                "    def test_pass(self):\n"
                "        self.assertEqual(2 + 2, 4)\n",
                encoding="utf-8",
            )
            (pkg / "test_skip.py").write_text(
                "import unittest\n"
                "class SkipTest(unittest.TestCase):\n"
                "    @unittest.skip('demo')\n"
                "    def test_skipped(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            (pkg / "test_fail.py").write_text(
                "import unittest\n"
                "class FailTest(unittest.TestCase):\n"
                "    def test_boom(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            (pkg / "test_unexp.py").write_text(
                "import unittest\n"
                "class UnexpTest(unittest.TestCase):\n"
                "    @unittest.expectedFailure\n"
                "    def test_passes(self):\n"
                "        self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            (pkg / "test_sysexit0.py").write_text(
                "import sys\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            (pkg / "test_empty.py").write_text("# no tests defined\n", encoding="utf-8")

            env = {**os.environ, "PYTHONPATH": f"{tdir}:{REPO_ROOT}"}

            def _run(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(REPO_ROOT / "tools" / "run_tests.py"), "--tests-dir", str(pkg), *args],
                    cwd=tdir,
                    env=env,
                    capture_output=True,
                    text=True,
                )

            # Exercises actual ProcessPoolExecutor path across 2 modules.
            run_ok = _run("-j", "2", "test_ok1", "test_ok2")
            self.assertEqual(run_ok.returncode, 0, run_ok.stdout + run_ok.stderr)
            self.assertIn("Ran 2 tests across 2 modules", run_ok.stdout)
            self.assertIn("workers=2", run_ok.stdout)

            # Import-time sys.exit(0) must be captured as an error even in parallel mode.
            run_exit0 = _run("-j", "2", "test_ok1", "test_sysexit0")
            self.assertEqual(run_exit0.returncode, 1)
            self.assertIn("ERROR: tests.test_sysexit0", run_exit0.stderr)

            # Combined failure + unexpected success + skip checks.
            run_skip_fail = _run("--fail-on-skip", "-j", "1", "test_skip")
            self.assertEqual(run_skip_fail.returncode, 1)
            self.assertIn("disallowed by --fail-on-skip", run_skip_fail.stderr)

            run_bad = _run("-j", "2", "test_fail", "test_unexp")
            self.assertEqual(run_bad.returncode, 1)
            self.assertIn("FAIL:", run_bad.stderr)
            self.assertIn("UNEXPECTED SUCCESS:", run_bad.stderr)

            # Zero-test run fails closed with exit code 5 (matching Python 3.12+ unittest).
            run_empty = _run("-j", "1", "test_empty")
            self.assertEqual(run_empty.returncode, run_tests.NO_TESTS_EXITCODE)
            self.assertIn("NO TESTS RAN", run_empty.stderr)

    def test_zstd_level_env_validation_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "root"
            (root / "usr" / "bin").mkdir(parents=True)
            (root / "usr" / "bin" / "hello").write_text("hi\n", encoding="utf-8")
            out_dir = pathlib.Path(td) / "out"

            for bad in ("0", "20", "-1", "fast", "\u00b2", "\u0663"):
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
            with mock.patch.dict(os.environ, {"HEADLESS_ZSTD_LEVEL": "\u0663"}):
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
