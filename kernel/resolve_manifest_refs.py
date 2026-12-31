#!/usr/bin/env python3
"""Rewrite stale upstream branch refs in a pinned repo manifest without mutating git history.

When an upstream repository renames or deletes a branch referenced in `upstream=`
(for example, GrapheneOS renaming `refs/heads/17` -> `refs/heads/17-qpr2` on
`kernel_build` and `kernel_prebuilts_clang-tools`), `repo sync --current-branch`
fails even though the pinned 40-hex `revision=` commit is still reachable under
the renamed branch.

This helper checks projects belonging to the selected remote(s), queries
`git ls-remote --heads` for each project whose `upstream` ref is missing, and
writes a standalone copy of the manifest with `upstream` (and matching
`dest-branch`) pointed at the branch carrying that pinned commit.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from typing import Callable, Iterable, Mapping

SHA_RE = re.compile(r"^[0-9a-f]{40}$")

LsRemoteFn = Callable[[str], Mapping[str, str]]


def default_ls_remote_heads(remote_url: str) -> dict[str, str]:
    """Return {ref_name: commit_sha} for all refs/heads/* on remote_url."""
    proc = subprocess.run(
        ["git", "-c", "http.version=HTTP/1.1", "ls-remote", "--heads", remote_url],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    heads: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1].startswith("refs/heads/"):
            heads[parts[1]] = parts[0].lower()
    return heads


def _normalize_head_ref(ref: str) -> str | None:
    if ref.startswith("refs/heads/"):
        return ref
    if ref.startswith("refs/"):
        return None
    return f"refs/heads/{ref}"


def _choose_replacement_ref(
    old_ref: str,
    revision: str,
    remote_heads: Mapping[str, str],
) -> tuple[str | None, bool]:
    """Pick a replacement refs/heads/* for a missing upstream ref.

    Returns (new_ref, exact_tip_match).
    """
    rev = revision.lower()
    exact_matches = sorted(ref for ref, sha in remote_heads.items() if sha.lower() == rev)
    if exact_matches:
        prefix = f"{old_ref}-"
        prefixed = [ref for ref in exact_matches if ref.startswith(prefix)]
        return (prefixed[0] if prefixed else exact_matches[0]), True

    prefix = f"{old_ref}-"
    prefixed_all = sorted(ref for ref in remote_heads if ref.startswith(prefix))
    if len(prefixed_all) == 1:
        return prefixed_all[0], False
    if prefixed_all:
        # Prefer qpr branches when multiple prefixed branches exist (e.g. 17-qpr2).
        qpr = [ref for ref in prefixed_all if "-qpr" in ref]
        if len(qpr) == 1:
            return qpr[0], False

    if len(remote_heads) == 1:
        return next(iter(remote_heads)), False

    return None, False


def rewrite_manifest_xml(
    xml_text: str,
    *,
    remotes: Iterable[str] = ("grapheneos",),
    ls_remote: LsRemoteFn | None = None,
) -> tuple[str, list[str]]:
    """Return (possibly rewritten xml_text, list of human-readable change notes)."""
    ls_fn = default_ls_remote_heads if ls_remote is None else ls_remote
    target_remotes = set(remotes)
    root = ET.fromstring(xml_text)

    default_elem = root.find("default")
    default_remote = default_elem.attrib.get("remote", "") if default_elem is not None else ""
    remote_urls: dict[str, str] = {}
    for rem in root.findall("remote"):
        name = rem.attrib.get("name", "")
        fetch = rem.attrib.get("fetch", "")
        if name and fetch:
            remote_urls[name] = fetch

    changes: list[str] = []
    cache: dict[str, Mapping[str, str]] = {}

    for proj in root.findall("project"):
        rem_name = proj.attrib.get("remote") or default_remote
        if target_remotes and rem_name not in target_remotes:
            continue
        revision = proj.attrib.get("revision", "").strip()
        upstream = proj.attrib.get("upstream", "").strip()
        name = proj.attrib.get("name", "").strip()
        if not name or not upstream or not SHA_RE.match(revision.lower()):
            continue
        fetch_base = remote_urls.get(rem_name)
        if not fetch_base:
            continue

        norm_upstream = _normalize_head_ref(upstream)
        if norm_upstream is None:
            continue

        remote_url = fetch_base.rstrip("/") + "/" + name.lstrip("/")
        if remote_url not in cache:
            cache[remote_url] = ls_fn(remote_url)
        heads = cache[remote_url]

        if norm_upstream in heads:
            continue

        replacement, exact_tip = _choose_replacement_ref(norm_upstream, revision, heads)
        if replacement is None:
            head_list = ", ".join(sorted(heads)) or "<none>"
            print(
                f"[resolve-manifest] WARN: {name}: upstream ref {upstream} is missing on remote and no "
                f"unambiguous replacement branch matched rev {revision[:12]} (available heads: {head_list})",
                file=sys.stderr,
            )
            continue

        if not exact_tip and len(heads) == 1 and not replacement.startswith(f"{norm_upstream}-"):
            print(
                f"[resolve-manifest] WARN: {name}: falling back to sole remote branch {replacement} "
                f"(tip does not match pinned rev {revision[:12]}; pinned SHA still verified on sync)",
                file=sys.stderr,
            )

        new_attr = replacement if upstream.startswith("refs/heads/") else replacement.removeprefix("refs/heads/")
        old_dest = proj.attrib.get("dest-branch", "").strip()
        proj.attrib["upstream"] = new_attr
        if old_dest and _normalize_head_ref(old_dest) == norm_upstream:
            proj.attrib["dest-branch"] = (
                replacement if old_dest.startswith("refs/heads/") else replacement.removeprefix("refs/heads/")
            )
        tip_note = ""
        if not exact_tip:
            if "clone-depth" in proj.attrib:
                del proj.attrib["clone-depth"]
                tip_note = " (branch tip differs from pinned commit; dropped clone-depth)"
            else:
                tip_note = " (branch tip differs from pinned commit)"
        changes.append(f"{name}: {upstream} -> {new_attr} [rev {revision[:12]}]{tip_note}")

    if not changes:
        return xml_text, []

    ET.indent(root, space="  ")
    rendered = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"
    return rendered, changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve stale upstream branch refs in a repo manifest.")
    parser.add_argument("--input", required=True, type=pathlib.Path)
    parser.add_argument("--output", required=True, type=pathlib.Path)
    parser.add_argument("--remote", action="append", default=[], help="Remote name to inspect (default: grapheneos)")
    args = parser.parse_args(argv)

    remotes = tuple(args.remote) if args.remote else ("grapheneos",)
    src_text = args.input.read_text(encoding="utf-8")
    rewritten, changes = rewrite_manifest_xml(src_text, remotes=remotes)
    if changes:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rewritten, encoding="utf-8", newline="\n")
        for note in changes:
            print(f"[resolve-manifest] rewrote stale upstream ref: {note}", file=sys.stderr)
        print(str(args.output.resolve()))
    else:
        print(str(args.input.resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
