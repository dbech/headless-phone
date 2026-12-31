#!/usr/bin/env python3
"""Unit and Git integration tests for kernel patches and multi-repo patch routing."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from kernel import apply_patches


def _git(repo: pathlib.Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} in {repo} failed ({proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc.stdout


def _init_git_repo(repo: pathlib.Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@headless-phone.local")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "core.autocrlf", "false")
    for rel, content in files.items():
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")


def _make_kleaf_fixture(tmp_root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Create a realistic kernel_pixel_6.1 super-repo with a common/ack submodule."""
    ack_upstream = tmp_root / "ack_upstream"
    _init_git_repo(
        ack_upstream,
        {
            "BUILD.bazel": "# ack BUILD.bazel\n",
            "arch/arm64/configs/gki_defconfig": "CONFIG_BASE=y\n",
            "net/ipv4/af_inet.c": "static inline int current_has_network(void)\n{\n\treturn 0;\n}\n",
            "net/ipv6/af_inet6.c": "static inline int current_has_network(void)\n{\n\treturn 0;\n}\n",
        },
    )

    src_dir = tmp_root / "kernel_pixel_6.1"
    _init_git_repo(
        src_dir,
        {
            "BUILD.bazel": "# super-repo BUILD.bazel\n",
            "private/google-modules/wlan/bcm4389/dhd_linux.c": (
                "int dhd_ioctl_entry_local(void *net)\n{\n\treturn 0;\n}\n"
            ),
            "private/google-modules/wlan/bcm4389/wl_cfg80211.c": (
                "static int wl_cfg80211_dump_station(void)\n{\n\treturn 0;\n}\n"
            ),
        },
    )

    # Register common/ack as a genuine Git submodule (gitlink 160000 in src_dir).
    _git(
        src_dir,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(ack_upstream),
        "common/ack",
    )
    _git(src_dir, "commit", "-m", "add common/ack submodule")
    ack_dir = src_dir / "common" / "ack"
    return src_dir, ack_dir


class TestRepoKernelPatches(unittest.TestCase):
    def test_all_repo_patches_are_lf_and_parse_cleanly(self) -> None:
        patches_dir = REPO_ROOT / "kernel" / "patches"
        patch_files = sorted(patches_dir.glob("*.patch"))
        self.assertGreaterEqual(len(patch_files), 2)

        for pf in patch_files:
            raw = pf.read_bytes()
            self.assertNotIn(b"\r", raw, f"{pf.name} must use Unix LF line endings")
            text = raw.decode("utf-8")
            self.assertIn("From:", text, f"{pf.name} missing From: header")
            self.assertIn("Subject:", text, f"{pf.name} missing Subject: header")
            paths = apply_patches.extract_patch_paths(pf)
            self.assertTrue(paths, f"{pf.name} extracted no paths")

    def test_bcmdhd_patch_targets_all_four_pixel_broadcom_drivers(self) -> None:
        pf = REPO_ROOT / "kernel" / "patches" / "0002-bcmdhd-fix-non-dhd-netdev-type-confusion.patch"
        paths = apply_patches.extract_patch_paths(pf)
        expected = [
            f"private/google-modules/wlan/{drv}/{fn}"
            for drv in ("bcm4383", "bcm4389", "bcm4390", "bcm4398")
            for fn in ("dhd_linux.c", "wl_cfg80211.c")
        ]
        self.assertEqual(paths, expected)

    def test_extract_patch_paths_ignores_ambient_git_subdir_and_env(self) -> None:
        pf = REPO_ROOT / "kernel" / "patches" / "0001-allow-standard-linux-inet-sockets.patch"
        old_cwd = os.getcwd()
        old_git_dir = os.environ.get("GIT_DIR")
        try:
            os.chdir(REPO_ROOT / "kernel")
            os.environ["GIT_DIR"] = str(REPO_ROOT / ".git")
            paths = apply_patches.extract_patch_paths(pf)
        finally:
            os.chdir(old_cwd)
            if old_git_dir is None:
                os.environ.pop("GIT_DIR", None)
            else:
                os.environ["GIT_DIR"] = old_git_dir
        self.assertEqual(paths, ["net/ipv4/af_inet.c", "net/ipv6/af_inet6.c"])


class TestApplyPatchesRouting(unittest.TestCase):
    _ACK_AF_INET_DIFF = (
        "diff --git a/net/ipv4/af_inet.c b/net/ipv4/af_inet.c\n"
        "--- a/net/ipv4/af_inet.c\n"
        "+++ b/net/ipv4/af_inet.c\n"
        "@@ -1,4 +1,4 @@\n"
        " static inline int current_has_network(void)\n"
        " {\n"
        "-\treturn 0;\n"
        "+\treturn 1;\n"
        " }\n"
    )
    _VENDOR_BCMDHD_GUARDED_DIFF = (
        "diff --git a/private/google-modules/wlan/bcm4389/dhd_linux.c "
        "b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
        "--- a/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
        "+++ b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
        "@@ -1,4 +1,5 @@\n"
        " int dhd_ioctl_entry_local(void *net)\n"
        " {\n"
        "+\t/* guarded */\n"
        " \treturn 0;\n"
        " }\n"
    )
    _VENDOR_BCMDHD_STALE_DIFF = (
        "diff --git a/private/google-modules/wlan/bcm4389/dhd_linux.c "
        "b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
        "--- a/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
        "+++ b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
        "@@ -1,4 +1,4 @@\n"
        " int dhd_ioctl_entry_local(void *net)\n"
        " {\n"
        "-\treturn 999;\n"
        "+\treturn -1;\n"
        " }\n"
    )

    def _write_patch(self, tmp_root: pathlib.Path, name: str, content: str) -> pathlib.Path:
        pf = tmp_root / name
        pf.write_text(content, encoding="utf-8", newline="\n")
        return pf

    def test_custom_apply_idempotent_and_baseline_reset_across_both_repos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)

            ack_patch = self._write_patch(
                root,
                "0001-ack.patch",
                self._ACK_AF_INET_DIFF,
            )
            src_patch = self._write_patch(
                root,
                "0002-bcmdhd.patch",
                self._VENDOR_BCMDHD_GUARDED_DIFF,
            )
            manifest = root / "patches-manifest.tsv"

            # 1. Custom build applies each patch to its owning Git repo.
            res = apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[ack_patch, src_patch],
                mode="custom",
                ack_reset_paths=["arch/arm64/configs/gki_defconfig", "BUILD.bazel"],
                manifest_path=manifest,
            )
            self.assertEqual(
                [(r.patch.name, r.target_label, r.status) for r in res],
                [
                    ("0001-ack.patch", "common/ack", "applied"),
                    ("0002-bcmdhd.patch", "kernel_pixel_6.1", "applied"),
                ],
            )
            self.assertIn("return 1;", (ack_dir / "net/ipv4/af_inet.c").read_text("utf-8"))
            self.assertIn(
                "/* guarded */",
                (src_dir / "private/google-modules/wlan/bcm4389/dhd_linux.c").read_text("utf-8"),
            )
            self.assertEqual(
                manifest.read_text("utf-8"),
                "0001-ack.patch\tcommon/ack\tapplied\n"
                "0002-bcmdhd.patch\tkernel_pixel_6.1\tapplied\n",
            )

            # 2. Simulate Kleaf BUILD.bazel edit + repeat custom build (must be idempotent).
            (ack_dir / "BUILD.bazel").write_text("# dirty\n", encoding="utf-8", newline="\n")
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[ack_patch, src_patch],
                mode="custom",
                ack_reset_paths=["arch/arm64/configs/gki_defconfig", "BUILD.bazel"],
                manifest_path=manifest,
            )
            self.assertEqual((ack_dir / "BUILD.bazel").read_text("utf-8"), "# ack BUILD.bazel\n")
            self.assertIn("return 1;", (ack_dir / "net/ipv4/af_inet.c").read_text("utf-8"))
            self.assertIn(
                "/* guarded */",
                (src_dir / "private/google-modules/wlan/bcm4389/dhd_linux.c").read_text("utf-8"),
            )

            # 3. Switch to baseline: both ACK and super-repo must reset cleanly to HEAD.
            base_res = apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[ack_patch, src_patch],
                mode="baseline",
                ack_reset_paths=["arch/arm64/configs/gki_defconfig", "BUILD.bazel"],
                manifest_path=manifest,
            )
            self.assertEqual(
                [(r.patch.name, r.target_label, r.status) for r in base_res],
                [
                    ("0001-ack.patch", "common/ack", "skipped"),
                    ("0002-bcmdhd.patch", "kernel_pixel_6.1", "skipped"),
                ],
            )
            self.assertEqual(_git(ack_dir, "status", "--porcelain"), "")
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")
            self.assertEqual(
                manifest.read_text("utf-8"),
                "0001-ack.patch\tcommon/ack\tskipped\n"
                "0002-bcmdhd.patch\tkernel_pixel_6.1\tskipped\n",
            )

    def test_rejects_submodule_prefixed_path_not_tracked_in_super_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            bad_patch = self._write_patch(
                root,
                "bad-submodule-prefix.patch",
                "diff --git a/common/ack/net/ipv4/af_inet.c b/common/ack/net/ipv4/af_inet.c\n"
                "--- a/common/ack/net/ipv4/af_inet.c\n"
                "+++ b/common/ack/net/ipv4/af_inet.c\n"
                "@@ -1,4 +1,4 @@\n"
                " static inline int current_has_network(void)\n"
                " {\n"
                "-\treturn 0;\n"
                "+\treturn 1;\n"
                " }\n",
            )
            with self.assertRaisesRegex(apply_patches.PatchError, "not tracked"):
                apply_patches.resolve_patch_target(bad_patch, ack_dir, src_dir)

    def test_rejects_mixed_repo_patch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            mixed = self._write_patch(
                root,
                "mixed.patch",
                self._ACK_AF_INET_DIFF
                + "diff --git a/private/google-modules/wlan/bcm4389/dhd_linux.c "
                "b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "--- a/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "+++ b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "@@ -1,4 +1,4 @@\n"
                " int dhd_ioctl_entry_local(void *net)\n"
                " {\n"
                "-\treturn 0;\n"
                "+\treturn -1;\n"
                " }\n",
            )
            with self.assertRaisesRegex(apply_patches.PatchError, "mixes paths"):
                apply_patches.resolve_patch_target(mixed, ack_dir, src_dir)

    def test_rejects_ambiguous_target_and_disambiguates_when_unique_path_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            ambiguous = self._write_patch(
                root,
                "ambiguous.patch",
                "diff --git a/BUILD.bazel b/BUILD.bazel\n"
                "--- a/BUILD.bazel\n"
                "+++ b/BUILD.bazel\n"
                "@@ -1 +1,2 @@\n"
                " # ack BUILD.bazel\n"
                "+# extra\n",
            )
            with self.assertRaisesRegex(apply_patches.PatchError, "ambiguous"):
                apply_patches.resolve_patch_target(ambiguous, ack_dir, src_dir)

            disambiguated = self._write_patch(
                root,
                "disambiguated.patch",
                "diff --git a/BUILD.bazel b/BUILD.bazel\n"
                "--- a/BUILD.bazel\n"
                "+++ b/BUILD.bazel\n"
                "@@ -1 +1,2 @@\n"
                " # ack BUILD.bazel\n"
                "+# extra\n"
                + self._ACK_AF_INET_DIFF,
            )
            plan = apply_patches.resolve_patch_target(disambiguated, ack_dir, src_dir)
            self.assertEqual(plan.target_key, "ack")

    def test_rejects_new_file_rename_and_empty_patches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            plain_new = self._write_patch(
                root,
                "plain-new.patch",
                "--- /dev/null\n+++ b/new.c\n@@ -0,0 +1 @@\n+int x;\n",
            )
            git_new = self._write_patch(
                root,
                "git-new.patch",
                "diff --git a/new.c b/new.c\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/new.c\n"
                "@@ -0,0 +1 @@\n"
                "+int x;\n",
            )
            rename = self._write_patch(
                root,
                "rename.patch",
                "diff --git a/old.c b/new.c\n"
                "similarity index 100%\n"
                "rename from old.c\n"
                "rename to new.c\n",
            )
            empty = self._write_patch(root, "empty.patch", "From: nobody\nSubject: empty\n")

            with self.assertRaisesRegex(apply_patches.PatchError, "creating new files"):
                apply_patches.extract_patch_paths(plain_new)
            with self.assertRaisesRegex(apply_patches.PatchError, "creating new files"):
                apply_patches.extract_patch_paths(git_new)
            with self.assertRaisesRegex(apply_patches.PatchError, "renames/copies"):
                apply_patches.extract_patch_paths(rename)
            with self.assertRaisesRegex(
                apply_patches.PatchError, "no file changes|No valid patches"
            ):
                apply_patches.extract_patch_paths(empty)

    def test_rolls_back_earlier_patch_when_later_patch_fails_apply_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)

            good_ack = self._write_patch(
                root,
                "0001-good.patch",
                self._ACK_AF_INET_DIFF,
            )
            stale_src = self._write_patch(
                root,
                "0002-stale.patch",
                self._VENDOR_BCMDHD_STALE_DIFF,
            )
            manifest = root / "manifest.tsv"
            with self.assertRaisesRegex(apply_patches.PatchError, "apply --check failed"):
                apply_patches.sync_and_apply_patches(
                    ack_dir=ack_dir,
                    src_dir=src_dir,
                    patch_files=[good_ack, stale_src],
                    mode="custom",
                    ack_reset_paths=["BUILD.bazel"],
                    manifest_path=manifest,
                )

            # First patch must have been rolled back cleanly; manifest must not be written.
            self.assertEqual(_git(ack_dir, "status", "--porcelain"), "")
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")
            self.assertFalse(manifest.exists())

    def test_cli_zero_patches_resets_ack_and_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            (ack_dir / "BUILD.bazel").write_text("# modified\n", encoding="utf-8", newline="\n")
            manifest = root / "manifest.tsv"

            rc = apply_patches.main(
                [
                    "--ack-dir",
                    str(ack_dir),
                    "--src-dir",
                    str(src_dir),
                    "--mode",
                    "custom",
                    "--ack-reset-path",
                    "BUILD.bazel",
                    "--manifest",
                    str(manifest),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual((ack_dir / "BUILD.bazel").read_text("utf-8"), "# ack BUILD.bazel\n")
            self.assertEqual(manifest.read_text("utf-8"), "")

    def test_baseline_resets_previously_applied_vendor_patch_even_after_patch_file_removed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            vendor_file = src_dir / "private/google-modules/wlan/bcm4389/dhd_linux.c"
            original_vendor = vendor_file.read_text("utf-8")

            src_patch = self._write_patch(
                root,
                "0002-bcmdhd.patch",
                self._VENDOR_BCMDHD_GUARDED_DIFF,
            )
            manifest = root / "manifest.tsv"

            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[src_patch],
                mode="custom",
                ack_reset_paths=["BUILD.bazel"],
                manifest_path=manifest,
            )
            self.assertIn("/* guarded */", vendor_file.read_text("utf-8"))

            # Delete the patch file, then run baseline with an empty patch list.
            src_patch.unlink()
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[],
                mode="baseline",
                ack_reset_paths=["BUILD.bazel"],
                manifest_path=manifest,
            )
            self.assertEqual(vendor_file.read_text("utf-8"), original_vendor)
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")
            self.assertEqual(manifest.read_text("utf-8"), "")

    def test_rejects_nested_non_root_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            mono_repo = root / "mono"
            _init_git_repo(
                mono_repo,
                {
                    "common/ack/net/ipv4/af_inet.c": (
                        "static inline int current_has_network(void)\n{\n\treturn 0;\n}\n"
                    ),
                    "private/google-modules/wlan/bcm4389/dhd_linux.c": (
                        "int dhd_ioctl_entry_local(void *net)\n{\n\treturn 0;\n}\n"
                    ),
                },
            )
            nested_ack = mono_repo / "common" / "ack"
            ack_patch = self._write_patch(
                root,
                "0001-ack.patch",
                self._ACK_AF_INET_DIFF,
            )

            with self.assertRaisesRegex(apply_patches.PatchError, "nested directory"):
                apply_patches.resolve_patch_target(ack_patch, nested_ack, mono_repo)
            with self.assertRaisesRegex(apply_patches.PatchError, "nested directory"):
                apply_patches.sync_and_apply_patches(
                    ack_dir=nested_ack,
                    src_dir=mono_repo,
                    patch_files=[ack_patch],
                    mode="custom",
                )

    def test_failed_apply_removes_stale_manifest_and_manifest_write_error_rolls_back(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)

            good_ack = self._write_patch(
                root,
                "0001-good.patch",
                self._ACK_AF_INET_DIFF,
            )
            stale_src = self._write_patch(
                root,
                "0002-stale.patch",
                self._VENDOR_BCMDHD_STALE_DIFF,
            )
            manifest = root / "manifest.tsv"

            # 1. Establish a valid applied manifest from an earlier successful run.
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[good_ack],
                mode="custom",
                manifest_path=manifest,
            )
            self.assertTrue(manifest.is_file())

            # 2. A subsequent failed apply must roll back AND remove the stale manifest.
            with self.assertRaisesRegex(apply_patches.PatchError, "apply --check failed"):
                apply_patches.sync_and_apply_patches(
                    ack_dir=ack_dir,
                    src_dir=src_dir,
                    patch_files=[good_ack, stale_src],
                    mode="custom",
                    manifest_path=manifest,
                )
            self.assertEqual(_git(ack_dir, "status", "--porcelain"), "")
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")
            self.assertFalse(manifest.exists())

            # 3. A manifest write failure (path is a directory) must roll back applied patches.
            dir_manifest = root / "manifest_dir"
            dir_manifest.mkdir()
            with self.assertRaisesRegex(apply_patches.PatchError, "failed to write patch manifest"):
                apply_patches.sync_and_apply_patches(
                    ack_dir=ack_dir,
                    src_dir=src_dir,
                    patch_files=[good_ack],
                    mode="custom",
                    manifest_path=dir_manifest,
                )
            self.assertEqual(_git(ack_dir, "status", "--porcelain"), "")
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")

    def test_patches_root_preserves_relative_paths_for_same_basename_scoped_patches(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            patches_root = root / "patches"
            patches_root.mkdir()
            (patches_root / "grapheneos-6.1").mkdir()

            p_top = self._write_patch(
                patches_root,
                "0001-shared.patch",
                self._ACK_AF_INET_DIFF,
            )
            p_scoped = self._write_patch(
                patches_root / "grapheneos-6.1",
                "0001-shared.patch",
                "diff --git a/private/google-modules/wlan/bcm4389/dhd_linux.c "
                "b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "--- a/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "+++ b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "@@ -1,4 +1,5 @@\n"
                " int dhd_ioctl_entry_local(void *net)\n"
                " {\n"
                "+\t/* scoped */\n"
                " \treturn 0;\n"
                " }\n",
            )
            manifest = root / "manifest.tsv"

            # Without --patches-root, identical basenames collide and must be rejected.
            with self.assertRaisesRegex(apply_patches.PatchError, "duplicate patch manifest entry"):
                apply_patches.sync_and_apply_patches(
                    ack_dir=ack_dir,
                    src_dir=src_dir,
                    patch_files=[p_top, p_scoped],
                    mode="custom",
                    manifest_path=manifest,
                )

            # With --patches-root, relative paths disambiguate cleanly.
            res = apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[p_top, p_scoped],
                mode="custom",
                patches_root=patches_root,
                manifest_path=manifest,
            )
            self.assertEqual(
                [(r.manifest_name, r.target_label, r.status) for r in res],
                [
                    ("0001-shared.patch", "common/ack", "applied"),
                    ("grapheneos-6.1/0001-shared.patch", "kernel_pixel_6.1", "applied"),
                ],
            )
            self.assertEqual(
                manifest.read_text("utf-8"),
                "0001-shared.patch\tcommon/ack\tapplied\n"
                "grapheneos-6.1/0001-shared.patch\tkernel_pixel_6.1\tapplied\n",
            )

    def test_persists_pending_paths_before_first_apply_for_abrupt_crash_recovery(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            vendor_file = src_dir / "private/google-modules/wlan/bcm4389/dhd_linux.c"
            original_vendor = vendor_file.read_text("utf-8")

            src_patch = self._write_patch(
                root,
                "0001-vendor.patch",
                self._VENDOR_BCMDHD_GUARDED_DIFF,
            )
            ack_patch = self._write_patch(
                root,
                "0002-ack.patch",
                self._ACK_AF_INET_DIFF,
            )
            manifest = root / "manifest.tsv"

            # Simulate an abrupt SIGKILL/KeyboardInterrupt right after patch #1 applies.
            orig_apply = apply_patches._git_apply
            calls = 0

            def crash_on_second(repo_dir, patch_path, label):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise KeyboardInterrupt("simulated SIGKILL mid-apply")
                return orig_apply(repo_dir, patch_path, label)

            apply_patches._git_apply = crash_on_second
            try:
                with self.assertRaises(KeyboardInterrupt):
                    apply_patches.sync_and_apply_patches(
                        ack_dir=ack_dir,
                        src_dir=src_dir,
                        patch_files=[src_patch, ack_patch],
                        mode="custom",
                        manifest_path=manifest,
                    )
            finally:
                apply_patches._git_apply = orig_apply

            # Vendor patch is still sitting on disk after the abrupt crash.
            self.assertIn("/* guarded */", vendor_file.read_text("utf-8"))

            # Delete the vendor patch file and run baseline: persisted WAL state must recover it.
            src_patch.unlink()
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[],
                mode="baseline",
                manifest_path=manifest,
            )
            self.assertEqual(vendor_file.read_text("utf-8"), original_vendor)
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")
            self.assertEqual(manifest.read_text("utf-8"), "")

    def test_baseline_resets_remembered_path_even_after_git_rm_cached(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            rel_vendor = "private/google-modules/wlan/bcm4389/dhd_linux.c"
            vendor_file = src_dir / rel_vendor
            original_vendor = vendor_file.read_text("utf-8")

            src_patch = self._write_patch(
                root,
                "0002-vendor.patch",
                self._VENDOR_BCMDHD_GUARDED_DIFF,
            )
            manifest = root / "manifest.tsv"

            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[src_patch],
                mode="custom",
                manifest_path=manifest,
            )
            self.assertIn("/* guarded */", vendor_file.read_text("utf-8"))

            # Stage removal in index while leaving patched file on disk, then remove .patch.
            _git(src_dir, "rm", "--cached", rel_vendor)
            src_patch.unlink()

            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[],
                mode="baseline",
                manifest_path=manifest,
            )
            self.assertEqual(vendor_file.read_text("utf-8"), original_vendor)
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")
            self.assertEqual(manifest.read_text("utf-8"), "")

    def test_staged_removal_recovers_in_both_baseline_and_custom_when_patch_present(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            rel_vendor = "private/google-modules/wlan/bcm4389/dhd_linux.c"
            vendor_file = src_dir / rel_vendor
            original_vendor = vendor_file.read_text("utf-8")

            src_patch = self._write_patch(
                root,
                "0002-vendor.patch",
                self._VENDOR_BCMDHD_GUARDED_DIFF,
            )
            manifest = root / "manifest.tsv"

            # Apply in custom mode, stage removal with patch still on disk, recover in baseline.
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[src_patch],
                mode="custom",
                manifest_path=manifest,
            )
            _git(src_dir, "rm", "--cached", rel_vendor)
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[src_patch],
                mode="baseline",
                manifest_path=manifest,
            )
            self.assertEqual(vendor_file.read_text("utf-8"), original_vendor)
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")
            self.assertEqual(
                manifest.read_text("utf-8"),
                "0002-vendor.patch\tkernel_pixel_6.1\tskipped\n",
            )

            # Stage removal again with patch still on disk, recover + reapply in custom mode.
            _git(src_dir, "rm", "--cached", rel_vendor)
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[src_patch],
                mode="custom",
                manifest_path=manifest,
            )
            self.assertIn("/* guarded */", vendor_file.read_text("utf-8"))
            self.assertEqual(
                manifest.read_text("utf-8"),
                "0002-vendor.patch\tkernel_pixel_6.1\tapplied\n",
            )

    def test_remembered_path_that_became_directory_does_not_overwrite_child_edits(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)

            # Commit a file `private/item`, patch it so `private/item` is remembered in state.
            item_file = src_dir / "private" / "item"
            item_file.parent.mkdir(parents=True, exist_ok=True)
            item_file.write_text("v1\n", encoding="utf-8", newline="\n")
            _git(src_dir, "add", "private/item")
            _git(src_dir, "commit", "-m", "add private/item file")

            item_patch = self._write_patch(
                root,
                "0003-item.patch",
                "diff --git a/private/item b/private/item\n"
                "--- a/private/item\n"
                "+++ b/private/item\n"
                "@@ -1 +1 @@\n"
                "-v1\n"
                "+v2\n",
            )
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[item_patch],
                mode="custom",
            )

            # Upstream replaces file `private/item` with directory `private/item/child.txt`.
            _git(src_dir, "rm", "-f", "private/item")
            child = src_dir / "private" / "item" / "child.txt"
            child.parent.mkdir(parents=True, exist_ok=True)
            child.write_text("upstream child\n", encoding="utf-8", newline="\n")
            _git(src_dir, "add", "private/item/child.txt")
            _git(src_dir, "commit", "-m", "replace private/item with directory")

            # Make an unrelated local edit to `private/item/child.txt`.
            child.write_text("local edit\n", encoding="utf-8", newline="\n")
            self.assertFalse(apply_patches.is_head_file(src_dir, "private/item"))

            # Baseline run must skip the directory entry and preserve the unrelated child edit.
            apply_patches.sync_and_apply_patches(
                ack_dir=ack_dir,
                src_dir=src_dir,
                patch_files=[],
                mode="baseline",
            )
            self.assertEqual(child.read_text("utf-8"), "local edit\n")

    def test_validate_rel_path_rejects_dot_and_non_canonical_segments(self) -> None:
        for bad in ("", ".", "./foo.c", "a/./b.c", "a//b.c", "a/b/", "a/../b.c", "/abs.c", "\\abs.c"):
            with self.subTest(bad=bad):
                with self.assertRaises(apply_patches.PatchError):
                    apply_patches._validate_rel_path(bad, "test.patch")
        self.assertEqual(
            apply_patches._validate_rel_path("net/ipv4/af_inet.c", "test.patch"),
            "net/ipv4/af_inet.c",
        )

    def test_stale_manifest_unlink_failure_aborts_before_applying_patches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            src_dir, ack_dir = _make_kleaf_fixture(root)
            ack_patch = self._write_patch(
                root,
                "0001-ack.patch",
                self._ACK_AF_INET_DIFF,
            )
            manifest = root / "manifest.tsv"
            manifest.write_text("stale\tcommon/ack\tapplied\n", encoding="utf-8")

            with mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError("read-only")):
                with self.assertRaisesRegex(apply_patches.PatchError, "failed to clear stale manifest"):
                    apply_patches.sync_and_apply_patches(
                        ack_dir=ack_dir,
                        src_dir=src_dir,
                        patch_files=[ack_patch],
                        mode="custom",
                        manifest_path=manifest,
                    )

            # Neither repo may be modified when the stale manifest could not be cleared.
            self.assertEqual(_git(ack_dir, "status", "--porcelain"), "")
            self.assertEqual(_git(src_dir, "status", "--porcelain"), "")

    def test_kleaf_pre_sync_reset_allows_warm_commit_bump_and_preserves_external_edits(self) -> None:
        build_sh = (REPO_ROOT / "kernel" / "build.sh").read_text(encoding="utf-8")
        lines = build_sh.splitlines()

        def _fn(name: str) -> str:
            start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{name}() {{"))
            out = []
            for ln in lines[start:]:
                out.append(ln)
                if ln == "}":
                    break
            return "\n".join(out) + "\n"

        helper_src = _fn("reset_kleaf_worktrees_before_sync") + "\n" + _fn("clone_or_checkout_git")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Upstream ack repo + super-repo with two commits touching patched files and BUILD.bazel.
            ack_up = root / "ack_up"
            _init_git_repo(
                ack_up,
                {
                    "BUILD.bazel": "# ack BUILD v1\n",
                    "net/ipv4/af_inet.c": "static inline int current_has_network(void)\n{\n\treturn 0;\n}\n",
                },
            )
            src_up = root / "src_up"
            _init_git_repo(
                src_up,
                {
                    "private/google-modules/wlan/bcm4389/dhd_linux.c": (
                        "int dhd_ioctl_entry_local(void *net)\n{\n\treturn 0;\n}\n"
                    ),
                },
            )
            _git(src_up, "-c", "protocol.file.allow=always", "submodule", "add", str(ack_up), "common/ack")
            _git(src_up, "commit", "-m", "v1")
            sha_v1 = _git(src_up, "rev-parse", "HEAD").strip()

            # Bump upstream ack + super-repo on the exact same files that custom builds dirty.
            (ack_up / "BUILD.bazel").write_text("# ack BUILD v2\n", encoding="utf-8")
            (ack_up / "net/ipv4/af_inet.c").write_text(
                "static inline int current_has_network(void)\n{\n\t/* v2 */\n\treturn 0;\n}\n",
                encoding="utf-8",
            )
            _git(ack_up, "add", ".")
            _git(ack_up, "commit", "-m", "ack v2")

            _git(src_up / "common" / "ack", "pull", "origin", "master")
            (src_up / "private/google-modules/wlan/bcm4389/dhd_linux.c").write_text(
                "int dhd_ioctl_entry_local(void *net)\n{\n\t/* v2 */\n\treturn 0;\n}\n",
                encoding="utf-8",
            )
            _git(src_up, "add", ".")
            _git(src_up, "commit", "-m", "v2")
            sha_v2 = _git(src_up, "rev-parse", "HEAD").strip()

            # Simulate a cached warm checkout at v1 with patches + BUILD.bazel + headless_defconfig dirty.
            cached = root / "cached_kleaf"
            _git(root, "-c", "protocol.file.allow=always", "clone", str(src_up), str(cached))
            _git(cached, "checkout", "--detach", sha_v1)
            _git(cached, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "common/ack")
            cached_ack = cached / "common" / "ack"

            ack_patch = self._write_patch(
                root,
                "0001-ack.patch",
                self._ACK_AF_INET_DIFF,
            )
            src_patch = self._write_patch(
                root,
                "0002-src.patch",
                "diff --git a/private/google-modules/wlan/bcm4389/dhd_linux.c "
                "b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "--- a/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "+++ b/private/google-modules/wlan/bcm4389/dhd_linux.c\n"
                "@@ -1,4 +1,5 @@\n"
                " int dhd_ioctl_entry_local(void *net)\n"
                " {\n"
                "+\t/* patched */\n"
                " \treturn 0;\n"
                " }\n",
            )
            apply_patches.sync_and_apply_patches(
                ack_dir=cached_ack,
                src_dir=cached,
                patch_files=[ack_patch, src_patch],
                mode="custom",
                ack_reset_paths=["BUILD.bazel"],
            )
            (cached_ack / "headless_defconfig").write_text("CONFIG_FOO=y\n", encoding="utf-8")
            with (cached_ack / "BUILD.bazel").open("a", encoding="utf-8") as fh:
                fh.write('\nexports_files(["headless_defconfig"], visibility = ["//visibility:public"])\n')

            # Warm commit bump to v2 MUST succeed cleanly after reset_kleaf_worktrees_before_sync.
            script = (
                "set -euo pipefail\n"
                f"REPO_ROOT='{REPO_ROOT}'\n"
                f"{helper_src}\n"
                f"reset_kleaf_worktrees_before_sync '{cached}' '{cached_ack}' 'common/ack' 'kernel_pixel_6.1'\n"
                f"clone_or_checkout_git '{src_up}' '' '{sha_v2}' '{cached}'\n"
                f"git -C '{cached}' -c protocol.file.allow=always submodule update --init --depth 1 common/ack\n"
            )
            res = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse((cached_ack / "headless_defconfig").exists())
            self.assertEqual((cached_ack / "BUILD.bazel").read_text("utf-8"), "# ack BUILD v2\n")
            self.assertIn("/* v2 */", (cached_ack / "net/ipv4/af_inet.c").read_text("utf-8"))
            self.assertIn("/* v2 */", (cached / "private/google-modules/wlan/bcm4389/dhd_linux.c").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
