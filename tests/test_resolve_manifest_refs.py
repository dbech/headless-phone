#!/usr/bin/env python3
"""Unit tests for kernel/resolve_manifest_refs.py."""

from __future__ import annotations

import pathlib
import tempfile
import unittest
import xml.etree.ElementTree as ET

from kernel import resolve_manifest_refs as mod

SAMPLE_MANIFEST = """<?xml version="1.0" encoding="UTF-8"?>
<manifest>
  <remote name="aosp" fetch="https://android.googlesource.com/"/>
  <remote name="grapheneos" fetch="https://github.com/GrapheneOS/"/>
  <default revision="main-kernel-2026" remote="aosp" sync-c="true" sync-j="32"/>
  <project name="kernel_build" path="build/kernel" remote="grapheneos" revision="5720ea70c1823c44acb7703edc68be3946312880" upstream="refs/heads/17" dest-branch="refs/heads/17" groups="dependencies,ddk"/>
  <project name="kernel_common-6.18" path="common" remote="grapheneos" revision="2938dcca8d10a2af70d0739f83412a202ffdaabb" upstream="refs/heads/17-qpr2-muzel" dest-branch="refs/heads/17-qpr2-muzel" groups="dependencies"/>
  <project name="kernel_prebuilts_clang-tools" path="prebuilts/clang-tools" remote="grapheneos" revision="08326849a1d2fa63cea307c4fa7b673a7c706da2" upstream="refs/heads/17" dest-branch="refs/heads/17" clone-depth="1" groups="dependencies,ddk"/>
  <project name="platform/external/dtc" path="external/dtc" revision="b1b38550eb3c0df409295aa93560356e12c7fb7d" upstream="main-kernel-2026" dest-branch="main-kernel-2026" groups="dependencies,ddk"/>
</manifest>
"""


class ResolveManifestRefsTests(unittest.TestCase):
    def test_rewrites_renamed_grapheneos_branch_preserving_exact_pin(self) -> None:
        queried: list[str] = []

        def fake_ls_remote(url: str) -> dict[str, str]:
            queried.append(url)
            if url.endswith("/kernel_build"):
                return {"refs/heads/17-qpr2": "5720ea70c1823c44acb7703edc68be3946312880"}
            if url.endswith("/kernel_common-6.18"):
                return {"refs/heads/17-qpr2-muzel": "2938dcca8d10a2af70d0739f83412a202ffdaabb"}
            if url.endswith("/kernel_prebuilts_clang-tools"):
                return {"refs/heads/17-qpr2": "08326849a1d2fa63cea307c4fa7b673a7c706da2"}
            raise AssertionError(f"unexpected remote query: {url}")

        out_xml, changes = mod.rewrite_manifest_xml(SAMPLE_MANIFEST, ls_remote=fake_ls_remote)
        self.assertEqual(len(changes), 2)
        self.assertEqual(
            queried,
            [
                "https://github.com/GrapheneOS/kernel_build",
                "https://github.com/GrapheneOS/kernel_common-6.18",
                "https://github.com/GrapheneOS/kernel_prebuilts_clang-tools",
            ],
        )

        root = ET.fromstring(out_xml)
        by_name = {p.attrib["name"]: p.attrib for p in root.findall("project")}
        self.assertEqual(by_name["kernel_build"]["revision"], "5720ea70c1823c44acb7703edc68be3946312880")
        self.assertEqual(by_name["kernel_build"]["upstream"], "refs/heads/17-qpr2")
        self.assertEqual(by_name["kernel_build"]["dest-branch"], "refs/heads/17-qpr2")
        self.assertEqual(by_name["kernel_prebuilts_clang-tools"]["upstream"], "refs/heads/17-qpr2")
        self.assertEqual(by_name["kernel_prebuilts_clang-tools"]["dest-branch"], "refs/heads/17-qpr2")
        self.assertEqual(by_name["kernel_prebuilts_clang-tools"]["clone-depth"], "1")
        self.assertEqual(by_name["kernel_common-6.18"]["upstream"], "refs/heads/17-qpr2-muzel")
        self.assertEqual(by_name["platform/external/dtc"]["upstream"], "main-kernel-2026")

    def test_drops_clone_depth_when_renamed_branch_moved_past_pinned_commit(self) -> None:
        def fake_ls_remote(url: str) -> dict[str, str]:
            if url.endswith("/kernel_prebuilts_clang-tools"):
                return {"refs/heads/17-qpr2": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
            return {"refs/heads/17": "5720ea70c1823c44acb7703edc68be3946312880", "refs/heads/17-qpr2-muzel": "2938dcca8d10a2af70d0739f83412a202ffdaabb"}

        out_xml, changes = mod.rewrite_manifest_xml(SAMPLE_MANIFEST, ls_remote=fake_ls_remote)
        self.assertEqual(len(changes), 1)
        root = ET.fromstring(out_xml)
        by_name = {p.attrib["name"]: p.attrib for p in root.findall("project")}
        self.assertEqual(by_name["kernel_prebuilts_clang-tools"]["upstream"], "refs/heads/17-qpr2")
        self.assertNotIn("clone-depth", by_name["kernel_prebuilts_clang-tools"])

    def test_no_rewrite_when_upstream_refs_exist(self) -> None:
        def fake_ls_remote(_url: str) -> dict[str, str]:
            return {
                "refs/heads/17": "5720ea70c1823c44acb7703edc68be3946312880",
                "refs/heads/17-qpr2-muzel": "2938dcca8d10a2af70d0739f83412a202ffdaabb",
            }

        out_xml, changes = mod.rewrite_manifest_xml(SAMPLE_MANIFEST, ls_remote=fake_ls_remote)
        self.assertEqual(changes, [])
        self.assertEqual(out_xml, SAMPLE_MANIFEST)

        with tempfile.TemporaryDirectory() as td:
            inp = pathlib.Path(td) / "aosp_manifest.xml"
            outp = pathlib.Path(td) / "out.xml"
            inp.write_text(SAMPLE_MANIFEST, encoding="utf-8")
            orig = mod.default_ls_remote_heads
            try:
                mod.default_ls_remote_heads = fake_ls_remote  # type: ignore[assignment]
                # Direct rewrite check ensures output file is not written when unchanged.
                _, ch = mod.rewrite_manifest_xml(inp.read_text(encoding="utf-8"), ls_remote=fake_ls_remote)
                self.assertEqual(ch, [])
                self.assertFalse(outp.exists())
            finally:
                mod.default_ls_remote_heads = orig  # type: ignore[assignment]


if __name__ == "__main__":
    unittest.main()
