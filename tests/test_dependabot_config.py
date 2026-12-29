#!/usr/bin/env python3
"""Verify .github/dependabot.yml grouping and PR-concurrency limits."""

from __future__ import annotations

import pathlib
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPENDABOT_YML = REPO_ROOT / ".github" / "dependabot.yml"


class TestDependabotConfig(unittest.TestCase):
    def test_dependabot_groups_and_pr_limits(self) -> None:
        raw = DEPENDABOT_YML.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        cfg = yaml.safe_load(raw.decode("utf-8"))
        self.assertEqual(cfg["version"], 2)

        by_key = {(u["package-ecosystem"], u["directory"]): u for u in cfg["updates"]}
        self.assertEqual(
            set(by_key),
            {
                ("github-actions", "/"),
                ("npm", "/web"),
                ("npm", "/docs-site"),
                ("npm", "/repo-worker"),
            },
        )

        # Cap concurrent Dependabot PRs to avoid CI floods.
        for key, entry in by_key.items():
            with self.subTest(ecosystem=key):
                self.assertLessEqual(entry["open-pull-requests-limit"], 4)

        # Every npm workspace groups minor+patch AND major dev-dependencies while leaving
        # runtime production major bumps individual.
        for directory, dev_group in (
            ("/web", "web-dev-major"),
            ("/docs-site", "docs-site-dev-major"),
            ("/repo-worker", "repo-worker-dev-major"),
        ):
            with self.subTest(directory=directory):
                groups = by_key[("npm", directory)]["groups"]
                self.assertIn(dev_group, groups)
                self.assertEqual(groups[dev_group]["dependency-type"], "development")
                self.assertEqual(groups[dev_group]["update-types"], ["major"])

        # /web vite-major group must not overlap with web-dev-major.
        web_groups = by_key[("npm", "/web")]["groups"]
        self.assertEqual(
            set(web_groups["web-vite-major"]["patterns"]),
            set(web_groups["web-dev-major"]["exclude-patterns"]),
        )


if __name__ == "__main__":
    unittest.main()
