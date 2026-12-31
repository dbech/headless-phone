#!/usr/bin/env python3
"""Query deduplicated GitHub PRs and bot-authored issues for upstream btop updates."""

from __future__ import annotations

import json
import subprocess
import sys

BOT_LOGINS = frozenset({"app/github-actions", "github-actions[bot]", "github-actions"})


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("pr", "issue"):
        sys.exit("Usage: gh-btop-lookup.py {pr <branch>|issue <title>}")
    kind, want = argv
    if kind == "pr":
        items = json.loads(subprocess.check_output(
            ["gh", "pr", "list", "--head", want, "--base", "master", "--state", "open",
             "--json", "number,isCrossRepository,headRefName"], text=True,
        ))
        match = next((str(p["number"]) for p in items if not p.get("isCrossRepository") and p.get("headRefName") == want), "")
    else:
        items = json.loads(subprocess.check_output(
            ["gh", "issue", "list", "--state", "all", "--search", f'"{want}" in:title',
             "--limit", "100", "--json", "number,title,author"], text=True,
        ))
        match = next((str(i["number"]) for i in items if i.get("title") == want and (i.get("author") or {}).get("login") in BOT_LOGINS), "")
    if match:
        print(match)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
