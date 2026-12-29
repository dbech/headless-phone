#!/usr/bin/env python3
"""Verify Web Installer CI, Docs Site CI, and parallel WASM build compute optimizations."""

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
                self.assertEqual(
                    on_cfg["push"].get("branches"),
                    ["master"],
                    f"{name} must restrict on.push to branches: [master] to avoid duplicate PR runs",
                )
                self.assertIn("pull_request", on_cfg)

    def test_web_workflow_avoids_double_build_and_gates_wasm_rebuild(self) -> None:
        text = (WORKFLOWS / "web.yml").read_text(encoding="utf-8")
        wf = yaml.safe_load(text)
        steps = wf["jobs"]["web-verify"]["steps"]
        run_scripts = "\n".join(s.get("run", "") for s in steps)

        # Ensure bash syntax is valid across every step.
        chk = subprocess.run(["bash", "-n", "-s"], input=run_scripts.encode("utf-8"), capture_output=True)
        self.assertEqual(chk.returncode, 0, chk.stderr.decode("utf-8", errors="replace"))

        # Must run production build once and invoke playwright/vitest directly without rebuilding.
        self.assertIn("pnpm run build", run_scripts)
        self.assertIn("pnpm exec vitest run", run_scripts)
        self.assertIn("pnpm exec playwright test", run_scripts)
        self.assertNotIn("pnpm run test:browser", run_scripts)

        # WASM checksums are always verified even when PR skips full C recompile.
        self.assertIn("sha256sum -c /tmp/expected-wasm-checksums.txt", run_scripts)
        self.assertIn("web/wasm web/src/wasm .github/workflows/web.yml", run_scripts)

    def test_build_wasm_parallel_jobs_validation_and_syntax(self) -> None:
        script = REPO_ROOT / "web" / "wasm" / "build-wasm.sh"
        syn = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        for bad in ("0", "-2", "abc"):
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
