#!/usr/bin/env python3
"""Merge a Kconfig fragment cleanly into a base defconfig file.

Replaces any existing `CONFIG_FOO=...` or `# CONFIG_FOO is not set` entries
for symbols present in the fragment, preserving all other base lines in order,
and appends newly added symbols at the end.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SET_RE = re.compile(r"^(CONFIG_[A-Za-z0-9_]+)=(.*)$")
UNSET_RE = re.compile(r"^# (CONFIG_[A-Za-z0-9_]+) is not set$")


def parse_symbol(line: str) -> str | None:
    s = line.strip()
    m = SET_RE.match(s)
    if m:
        return m.group(1)
    m = UNSET_RE.match(s)
    if m:
        return m.group(1)
    return None


def merge_defconfig(base_text: str, fragment_text: str) -> tuple[str, int, int]:
    overrides: dict[str, str] = {}
    order: list[str] = []
    for raw in fragment_text.splitlines():
        sym = parse_symbol(raw)
        if sym is None:
            continue
        if sym not in overrides:
            order.append(sym)
        overrides[sym] = raw.strip()

    replaced = 0
    seen: set[str] = set()
    out_lines: list[str] = []
    for raw in base_text.splitlines():
        sym = parse_symbol(raw)
        if sym is not None and sym in overrides:
            if sym not in seen:
                out_lines.append(overrides[sym])
                seen.add(sym)
                replaced += 1
            # Drop duplicate occurrences of overridden symbol
            continue
        out_lines.append(raw)

    added = 0
    new_lines = [overrides[sym] for sym in order if sym not in seen]
    if new_lines:
        out_lines.append("")
        out_lines.append("# --- headless-phone fragment additions ---")
        out_lines.extend(new_lines)
        added = len(new_lines)

    return "\n".join(out_lines) + "\n", replaced, added


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge a Kconfig fragment into a base defconfig.")
    parser.add_argument("base", type=Path, help="Base defconfig path (modified in place unless --output is set)")
    parser.add_argument("fragment", type=Path, help="Kconfig fragment path")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output path (defaults to base)")
    args = parser.parse_args()

    base_text = args.base.read_text(encoding="utf-8")
    frag_text = args.fragment.read_text(encoding="utf-8")
    merged, replaced, added = merge_defconfig(base_text, frag_text)
    dest = args.output or args.base
    dest.write_text(merged, encoding="utf-8", newline="\n")
    print(f"Merged {args.fragment.name} -> {dest}: replaced={replaced}, added={added}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
