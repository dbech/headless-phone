#!/usr/bin/env python3
"""Unit tests for packages/btop/update_upstream.py and package-repo workflow YAML/bash syntax."""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import tarfile
import tempfile
import threading
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_updater():
    mod_path = REPO_ROOT / "packages" / "btop" / "update_upstream.py"
    spec = importlib.util.spec_from_file_location("btop_update_upstream", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_fake_upstream_tarball(dest: pathlib.Path, version: str, files: dict[str, bytes]) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in sorted(files.items()):
            ti = tarfile.TarInfo(name=f"btop-{version}/{rel}")
            ti.size = len(data)
            ti.mode = 0o644
            ti.mtime = 0
            tf.addfile(ti, io.BytesIO(data))
    raw = buf.getvalue()
    dest.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


class TestBtopUpstreamUpdater(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_updater()

    def test_parse_semver_and_reject_invalid_tags(self) -> None:
        self.assertEqual(self.mod.parse_semver("1.4.8"), (1, 4, 8))
        self.assertEqual(self.mod.parse_semver("v1.5.12"), (1, 5, 12))
        for bad in ("v1.5.0-rc1", "1.5", "latest", "../etc/passwd", "v1.2.3+meta"):
            with self.assertRaises(ValueError):
                self.mod.parse_semver(bad)

    def test_update_versions_env_and_pkgbuild(self) -> None:
        versions_orig = (REPO_ROOT / "packages/btop/VERSIONS.env").read_text(encoding="utf-8")
        pkgbuild_orig = (REPO_ROOT / "rootfs/arch/packages/btop/PKGBUILD").read_text(encoding="utf-8")
        fake_commit = "a" * 40
        fake_tar_sha = "b" * 64
        h1 = "c" * 64
        h2 = "d" * 64

        updated_env = self.mod.update_versions_env_text(
            versions_orig,
            version="1.5.0",
            tag="v1.5.0",
            commit=fake_commit,
            tarball_url="https://github.com/aristocratos/btop/archive/refs/tags/v1.5.0.tar.gz",
            tarball_sha256=fake_tar_sha,
            deb_version="1.5.0-1+headless1",
            arch_pkgrel="1",
            source_date_epoch=1800000000,
        )
        self.assertIn('BTOP_UPSTREAM_VERSION="1.5.0"', updated_env)
        self.assertIn('BTOP_UPSTREAM_TAG="v1.5.0"', updated_env)
        self.assertIn(f'BTOP_UPSTREAM_COMMIT="{fake_commit}"', updated_env)
        self.assertIn('BTOP_DEB_VERSION="1.5.0-1+headless1"', updated_env)
        self.assertIn('BTOP_ARCH_PKGREL="1"', updated_env)
        self.assertIn('BTOP_SOURCE_DATE_EPOCH="1800000000"', updated_env)
        # Pinned Debian container image comment/var must remain untouched
        self.assertIn("BTOP_BUILD_CONTAINER_IMAGE=", updated_env)

        updated_pb = self.mod.update_pkgbuild_text(
            pkgbuild_orig,
            version="1.5.0",
            pkgrel="1",
            tarball_sha256=fake_tar_sha,
            local_file_hashes=[h1, h2],
        )
        self.assertIn("pkgver=1.5.0\n", updated_pb)
        self.assertIn("pkgrel=1\n", updated_pb)
        self.assertIn(fake_tar_sha, updated_pb)
        self.assertIn(h1, updated_pb)
        self.assertIn(h2, updated_pb)

        if shutil.which("bash") and os.name != "nt":
            script = updated_pb + '\nprintf "%s|%s|%s|%s\\n" "$pkgver" "$pkgrel" "${#sha256sums[@]}" "${sha256sums[0]}"\n'
            out = subprocess.check_output(["bash", "-euo", "pipefail", "-s"], input=script, text=True).strip()
            self.assertEqual(out, f"1.5.0|1|3|{fake_tar_sha}")

    def test_verify_patches_apply_clean_and_conflict(self) -> None:
        if not shutil.which("patch") or os.name == "nt":
            self.skipTest("POSIX patch required")
        with tempfile.TemporaryDirectory(prefix="btop-patch-ut-") as td:
            tmp = pathlib.Path(td)
            btop_dir = tmp / "btop"
            (btop_dir / "src").mkdir(parents=True)
            (btop_dir / "patches").mkdir(parents=True)
            (btop_dir / "src/btop_pixel.hpp").write_text("// pixel\n", encoding="utf-8")
            (btop_dir / "patches/0001-test.patch").write_text(
                "--- a/src/linux/btop_collect.cpp\n"
                "+++ b/src/linux/btop_collect.cpp\n"
                "@@ -1,2 +1,3 @@\n"
                " #include \"../btop_tools.hpp\"\n"
                "+#include \"btop_pixel.hpp\"\n"
                " int main() { return 0; }\n",
                encoding="utf-8",
            )

            good_tar = tmp / "good.tar.gz"
            _make_fake_upstream_tarball(
                good_tar,
                "1.5.0",
                {"src/linux/btop_collect.cpp": b'#include "../btop_tools.hpp"\nint main() { return 0; }\n'},
            )
            ok, err = self.mod.verify_patches_apply(tarball_path=good_tar, version="1.5.0", btop_dir=btop_dir)
            self.assertTrue(ok, err)
            self.assertEqual(err, "")

            bad_tar = tmp / "bad.tar.gz"
            _make_fake_upstream_tarball(
                bad_tar,
                "1.5.0",
                {"src/linux/btop_collect.cpp": b"// completely refactored upstream\n"},
            )
            ok2, err2 = self.mod.verify_patches_apply(tarball_path=bad_tar, version="1.5.0", btop_dir=btop_dir)
            self.assertFalse(ok2)
            self.assertIn("0001-test.patch", err2)

    def test_mock_github_api_check_and_annotated_tag_resolution(self) -> None:
        tag_obj_sha = "1" * 40
        commit_sha = "2" * 40
        routes = {
            "/repos/aristocratos/btop/releases/latest": {
                "tag_name": "v1.5.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2027-01-15T12:00:00Z",
                "html_url": "https://github.com/aristocratos/btop/releases/tag/v1.5.0",
            },
            "/repos/aristocratos/btop/git/ref/tags/v1.5.0": {
                "object": {"type": "tag", "sha": tag_obj_sha},
            },
            f"/repos/aristocratos/btop/git/tags/{tag_obj_sha}": {
                "object": {"type": "commit", "sha": commit_sha},
            },
        }

        class MockGitHubHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                payload = routes.get(self.path)
                if payload is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockGitHubHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            api_base = f"http://127.0.0.1:{srv.server_address[1]}"
            rel = self.mod.fetch_upstream_release(api_base=api_base)
            self.assertEqual(rel["version"], "1.5.0")
            self.assertEqual(rel["tag"], "v1.5.0")
            resolved = self.mod.resolve_tag_commit(tag="v1.5.0", api_base=api_base)
            self.assertEqual(resolved, commit_sha)

            with tempfile.TemporaryDirectory(prefix="btop-check-out-") as td:
                tmp = pathlib.Path(td)
                fake_repo = tmp / "repo"
                (fake_repo / "packages/btop").mkdir(parents=True)
                (fake_repo / "rootfs/arch/packages/btop").mkdir(parents=True)
                (fake_repo / "packages/btop/VERSIONS.env").write_text(
                    'BTOP_UPSTREAM_VERSION="1.4.8"\nBTOP_DEB_VERSION="1.4.8-1+headless5"\nBTOP_ARCH_PKGREL="5"\n',
                    encoding="utf-8",
                )
                shutil.copyfile(
                    REPO_ROOT / "rootfs/arch/packages/btop/PKGBUILD",
                    fake_repo / "rootfs/arch/packages/btop/PKGBUILD",
                )
                gh_out = tmp / "github_output.txt"
                rc = self.mod.main(
                    ["--repo-root", str(fake_repo), "--api-base", api_base, "--check-only", "--github-output", str(gh_out)]
                )
                self.assertEqual(rc, 0)
                text = gh_out.read_text(encoding="utf-8")
                self.assertIn("update_available=true\n", text)
                self.assertIn("new_tag=v1.5.0\n", text)

                # When the pinned version already matches or exceeds 1.5.0, check-only reports up-to-date.
                (fake_repo / "packages/btop/VERSIONS.env").write_text(
                    'BTOP_UPSTREAM_VERSION="1.5.0"\nBTOP_DEB_VERSION="1.5.0-1+headless1"\nBTOP_ARCH_PKGREL="1"\n',
                    encoding="utf-8",
                )
                gh_out2 = tmp / "github_output2.txt"
                rc2 = self.mod.main(
                    ["--repo-root", str(fake_repo), "--api-base", api_base, "--check-only", "--github-output", str(gh_out2)]
                )
                self.assertEqual(rc2, 0)
                self.assertIn("update_available=false\n", gh_out2.read_text(encoding="utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_repo_workflows_yaml_and_bash_syntax(self) -> None:
        import yaml

        bash = shutil.which("bash")
        if not bash or os.name == "nt":
            self.skipTest("POSIX bash required")

        for rel in (".github/workflows/apt-repo.yml", ".github/workflows/btop-upstream-update.yml"):
            wf_path = REPO_ROOT / rel
            with self.subTest(workflow=rel):
                doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
                self.assertIn("jobs", doc)
                for job_name, job in doc["jobs"].items():
                    for step in job.get("steps", []):
                        if "run" not in step:
                            continue
                        res = subprocess.run(
                            [bash, "-n", "-s"],
                            input=step["run"].encode("utf-8"),
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(
                            res.returncode,
                            0,
                            f"{rel} job={job_name} step={step.get('name')!r} bash -n failed:\n{res.stderr.decode()}",
                        )


if __name__ == "__main__":
    unittest.main()
