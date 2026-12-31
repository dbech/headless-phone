#!/usr/bin/env python3
"""Unit tests for kernel/resolve_manifest_refs.py."""

from __future__ import annotations

import contextlib
import io
import pathlib
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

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
        self.assertIn("branch tip differs from pinned commit; dropped clone-depth", changes[0])
        root = ET.fromstring(out_xml)
        by_name = {p.attrib["name"]: p.attrib for p in root.findall("project")}
        self.assertEqual(by_name["kernel_prebuilts_clang-tools"]["upstream"], "refs/heads/17-qpr2")
        self.assertNotIn("clone-depth", by_name["kernel_prebuilts_clang-tools"])

    def test_warns_when_missing_upstream_ref_has_no_unambiguous_replacement(self) -> None:
        def fake_ls_remote(url: str) -> dict[str, str]:
            if url.endswith("/kernel_build"):
                return {
                    "refs/heads/18": "1111111111111111111111111111111111111111",
                    "refs/heads/19": "2222222222222222222222222222222222222222",
                }
            return {
                "refs/heads/17": "08326849a1d2fa63cea307c4fa7b673a7c706da2",
                "refs/heads/17-qpr2-muzel": "2938dcca8d10a2af70d0739f83412a202ffdaabb",
            }

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            out_xml, changes = mod.rewrite_manifest_xml(SAMPLE_MANIFEST, ls_remote=fake_ls_remote)
        self.assertEqual(changes, [])
        self.assertEqual(out_xml, SAMPLE_MANIFEST)
        self.assertIn("WARN: kernel_build: upstream ref refs/heads/17 is missing on remote", stderr.getvalue())

    def test_leaves_non_branch_tag_and_change_upstream_refs_untouched(self) -> None:
        tag_manifest = """<?xml version="1.0" encoding="UTF-8"?>
<manifest>
  <remote name="grapheneos" fetch="https://github.com/GrapheneOS/"/>
  <project name="kernel_tag_repo" path="tag_repo" remote="grapheneos" revision="5720ea70c1823c44acb7703edc68be3946312880" upstream="refs/tags/android-17.0.0_r1" dest-branch="refs/tags/android-17.0.0_r1" clone-depth="1"/>
  <project name="kernel_change_repo" path="chg_repo" remote="grapheneos" revision="08326849a1d2fa63cea307c4fa7b673a7c706da2" upstream="refs/changes/12/3456/1" clone-depth="1"/>
</manifest>
"""
        queried: list[str] = []

        def fake_ls_remote(url: str) -> dict[str, str]:
            queried.append(url)
            return {"refs/heads/main": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            out_xml, changes = mod.rewrite_manifest_xml(tag_manifest, ls_remote=fake_ls_remote)
        self.assertEqual(changes, [])
        self.assertEqual(queried, [])
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(out_xml, tag_manifest)

    def test_main_returns_input_when_unchanged_and_writes_output_when_rewritten(self) -> None:
        def fake_unchanged(_url: str) -> dict[str, str]:
            return {
                "refs/heads/17": "5720ea70c1823c44acb7703edc68be3946312880",
                "refs/heads/17-qpr2-muzel": "2938dcca8d10a2af70d0739f83412a202ffdaabb",
            }

        def fake_renamed(url: str) -> dict[str, str]:
            if url.endswith("/kernel_build"):
                return {"refs/heads/17-qpr2": "5720ea70c1823c44acb7703edc68be3946312880"}
            if url.endswith("/kernel_prebuilts_clang-tools"):
                return {"refs/heads/17-qpr2": "08326849a1d2fa63cea307c4fa7b673a7c706da2"}
            return {"refs/heads/17-qpr2-muzel": "2938dcca8d10a2af70d0739f83412a202ffdaabb"}

        with tempfile.TemporaryDirectory() as td:
            inp = pathlib.Path(td) / "aosp_manifest.xml"
            outp = pathlib.Path(td) / "out.xml"
            inp.write_text(SAMPLE_MANIFEST, encoding="utf-8")

            stdout = io.StringIO()
            with mock.patch.object(mod, "default_ls_remote_heads", side_effect=fake_unchanged), contextlib.redirect_stdout(stdout):
                rc = mod.main(["--input", str(inp), "--output", str(outp)])
            self.assertEqual(rc, 0)
            self.assertEqual(stdout.getvalue().strip(), str(inp.resolve()))
            self.assertFalse(outp.exists())

            stdout2 = io.StringIO()
            stderr2 = io.StringIO()
            with (
                mock.patch.object(mod, "default_ls_remote_heads", side_effect=fake_renamed),
                contextlib.redirect_stdout(stdout2),
                contextlib.redirect_stderr(stderr2),
            ):
                rc2 = mod.main(["--input", str(inp), "--output", str(outp)])
            self.assertEqual(rc2, 0)
            self.assertEqual(stdout2.getvalue().strip(), str(outp.resolve()))
            self.assertTrue(outp.exists())
            self.assertIn("refs/heads/17-qpr2", outp.read_text(encoding="utf-8"))
            self.assertIn("rewrote stale upstream ref: kernel_build", stderr2.getvalue())


if __name__ == "__main__":
    unittest.main()
