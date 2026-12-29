#!/usr/bin/env python3
"""Verify Web Installer CI, Docs Site CI, and parallel WASM build invariants."""

from __future__ import annotations

import os
import pathlib
import subprocess
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


class TestWebDocsCiComputeWins(unittest.TestCase):
    def test_web_and_docs_push_triggers_restricted_to_master(self) -> None:
        for name in ("web.yml", "docs.yml"):
            with self.subTest(workflow=name):
                wf = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
                on_cfg = wf[True]
                self.assertEqual(on_cfg["push"].get("branches"), ["master"])
                self.assertIn("pull_request", on_cfg)

    def test_web_workflow_single_build_and_step_syntax(self) -> None:
        wf = yaml.safe_load((WORKFLOWS / "web.yml").read_text(encoding="utf-8"))
        steps = wf["jobs"]["web-verify"]["steps"]
        for step in steps:
            if "run" in step:
                with self.subTest(step=step.get("name")):
                    chk = subprocess.run(["bash", "-n", "-s"], input=step["run"].encode("utf-8"), capture_output=True)
                    self.assertEqual(chk.returncode, 0, chk.stderr.decode("utf-8", errors="replace"))

        run_scripts = "\n".join(s.get("run", "") for s in steps)
        self.assertEqual(run_scripts.count("pnpm run build"), 1)
        self.assertNotIn("pnpm run test:browser", run_scripts)

    def test_build_wasm_parallel_jobs_validation(self) -> None:
        script = REPO_ROOT / "web" / "wasm" / "build-wasm.sh"
        for bad in ("0", "-2", "abc", "65", "999999999999999999999"):
            with self.subTest(bad=bad):
                res = subprocess.run(
                    ["bash", str(script)],
                    env={**os.environ, "WASM_JOBS": bad},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("WASM_JOBS", res.stderr)


if __name__ == "__main__":
    unittest.main()
