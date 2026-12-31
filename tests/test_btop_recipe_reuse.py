#!/usr/bin/env python3
"""Unit tests for canonical btop recipe digests, InRelease-signed APT/Pacman
selective reuse, renewal preservation, and first-party headless-btop Arch source
attribution."""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from packages.btop import recipe_digest
from tests import test_apt_repo, test_pacman_repo
from tests._helpers import load_script_module


def _load_module(name: str, rel_path: str):
    return load_script_module(rel_path, name)


class _CountingHTTPHandler(http.server.SimpleHTTPRequestHandler):
    requests_log: list[str] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:
        self.requests_log.append(self.path.split("?", 1)[0])
        super().do_GET()


def _serve_dir(directory: pathlib.Path) -> tuple[http.server.ThreadingHTTPServer, threading.Thread, list[str]]:
    log: list[str] = []

    class Handler(_CountingHTTPHandler):
        requests_log = log

    handler = functools.partial(Handler, directory=str(directory))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread, log


class TestBtopRecipeReuse(unittest.TestCase):
    def test_debian_and_arch_digests_react_to_input_changes_and_ignore_dotfiles(self) -> None:
        with tempfile.TemporaryDirectory(prefix="btop-digest-test-") as td:
            root = pathlib.Path(td)
            (root / "packages/btop/src").mkdir(parents=True)
            (root / "packages/btop/patches").mkdir(parents=True)
            (root / "rootfs/arch/packages/btop").mkdir(parents=True)

            shutil.copy2(REPO_ROOT / "packages/btop/VERSIONS.env", root / "packages/btop/VERSIONS.env")
            shutil.copy2(REPO_ROOT / "packages/btop/build-deb.sh", root / "packages/btop/build-deb.sh")
            shutil.copy2(REPO_ROOT / "packages/btop/build-arch-pkg.sh", root / "packages/btop/build-arch-pkg.sh")
            shutil.copy2(REPO_ROOT / "packages/btop/src/btop_pixel.hpp", root / "packages/btop/src/btop_pixel.hpp")
            shutil.copy2(
                REPO_ROOT / "rootfs/arch/packages/btop/PKGBUILD",
                root / "rootfs/arch/packages/btop/PKGBUILD",
            )
            for p in (REPO_ROOT / "packages/btop/patches").glob("*.patch"):
                shutil.copy2(p, root / "packages/btop/patches" / p.name)

            deb_base = recipe_digest.compute_debian_btop_recipe_sha256(root)
            arch_base = recipe_digest.compute_arch_btop_recipe_sha256(root)

            # Hidden editor swap/dotfiles under src/ or patches/ must not pollute either digest.
            (root / "packages/btop/src/.DS_Store").write_bytes(b"junk")
            (root / "packages/btop/patches/.tmp.patch").write_bytes(b"junk")
            self.assertEqual(recipe_digest.compute_debian_btop_recipe_sha256(root), deb_base)
            self.assertEqual(recipe_digest.compute_arch_btop_recipe_sha256(root), arch_base)

            # Mutating shared Pixel telemetry source invalidates BOTH Debian and Arch digests.
            hpp = root / "packages/btop/src/btop_pixel.hpp"
            hpp.write_text(hpp.read_text(encoding="utf-8") + "\n// change\n", encoding="utf-8")
            self.assertNotEqual(recipe_digest.compute_debian_btop_recipe_sha256(root), deb_base)
            self.assertNotEqual(recipe_digest.compute_arch_btop_recipe_sha256(root), arch_base)

            # BUG071: mutating VERSIONS.env (e.g. BTOP_SOURCE_DATE_EPOCH) invalidates BOTH Debian and Arch digests.
            deb_after_hpp = recipe_digest.compute_debian_btop_recipe_sha256(root)
            arch_after_hpp = recipe_digest.compute_arch_btop_recipe_sha256(root)
            venv = root / "packages/btop/VERSIONS.env"
            venv.write_text(venv.read_text(encoding="utf-8") + "\n# bump\n", encoding="utf-8")
            self.assertNotEqual(recipe_digest.compute_debian_btop_recipe_sha256(root), deb_after_hpp)
            self.assertNotEqual(recipe_digest.compute_arch_btop_recipe_sha256(root), arch_after_hpp)

    def test_manifest_matchers_reject_empty_malformed_and_mismatched_inputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="btop-match-test-") as td:
            tmp = pathlib.Path(td)
            digest = hashlib.sha256(b"recipe-v1").hexdigest()
            deb_file = tmp / "btop.deb"
            deb_file.write_bytes(b"deb-bytes")
            deb_sha = hashlib.sha256(b"deb-bytes").hexdigest()

            # Pacman manifest validation
            pm = tmp / "repo-manifest.json"
            pm.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "active": [
                            {
                                "pkgname": "headless-btop",
                                "pkgver": "1.4.8-6",
                                "arch": "aarch64",
                                "filename": "headless-btop-1.4.8-6-aarch64.pkg.tar.zst",
                                "recipe_sha256": digest,
                            },
                            {
                                "pkgname": "headless-btop",
                                "pkgver": "1.4.8-7",
                                "arch": "aarch64",
                                "filename": "headless-btop-1.4.8-7-aarch64.pkg.tar.zst",
                                "recipe_sha256": "",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                recipe_digest.manifest_has_matching_btop(pm, expected_pkgver="1.4.8-6", expected_recipe_sha256=digest),
                "headless-btop-1.4.8-6-aarch64.pkg.tar.zst",
            )
            self.assertIsNone(
                recipe_digest.manifest_has_matching_btop(pm, expected_pkgver="1.4.8-7", expected_recipe_sha256="")
            )
            self.assertIsNone(
                recipe_digest.manifest_has_matching_btop(pm, expected_pkgver="1.4.9-1", expected_recipe_sha256=digest)
            )
            self.assertIsNone(
                recipe_digest.manifest_has_matching_btop(pm, expected_pkgver="1.4.8-6", expected_recipe_sha256="nothex")
            )
            pm.write_text(json.dumps({"schema_version": 1, "active": "bad"}), encoding="utf-8")
            self.assertIsNone(
                recipe_digest.manifest_has_matching_btop(pm, expected_pkgver="1.4.8-6", expected_recipe_sha256=digest)
            )

            # APT manifest validation
            am = tmp / "recipe-manifest.json"
            am.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "packages": [
                            {
                                "package": "btop",
                                "version": "1.4.8-1+headless1",
                                "arch": "arm64",
                                "sha256": deb_sha,
                                "recipe_sha256": digest,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                recipe_digest.apt_manifest_has_matching_btop(
                    am,
                    expected_version="1.4.8-1+headless1",
                    expected_recipe_sha256=digest,
                    deb_path=deb_file,
                ),
                deb_sha,
            )
            self.assertIsNone(
                recipe_digest.apt_manifest_has_matching_btop(
                    am, expected_version="1.4.8-1+headless1", expected_recipe_sha256=""
                )
            )
            # Mutated .deb bytes must fail closed against signed sha256 binding
            deb_file.write_bytes(b"tampered")
            self.assertIsNone(
                recipe_digest.apt_manifest_has_matching_btop(
                    am,
                    expected_version="1.4.8-1+headless1",
                    expected_recipe_sha256=digest,
                    deb_path=deb_file,
                )
            )

    def test_apt_signed_recipe_manifest_selective_fetch_and_renewal_preservation(self) -> None:
        gpg = shutil.which("gpg")
        if not gpg or os.name == "nt":
            self.skipTest("POSIX gpg required")
        apt_mod = _load_module("apt_build_repo_reuse", "apt/build_repo.py")

        with tempfile.TemporaryDirectory(prefix="apt-signed-recipe-") as td:
            tmp = pathlib.Path(td)
            fpr, pub_key = test_apt_repo._gen_ephemeral_gpg_key(gpg, tmp / "gnupg", "apt-reuse@example.invalid")
            r1 = hashlib.sha256(b"btop-recipe-1").hexdigest()
            r2 = hashlib.sha256(b"btop-recipe-2").hexdigest()

            btop_v1 = test_apt_repo._create_synthetic_deb(
                tmp / "btop_1.4.8-1+headless1_arm64.deb",
                package="btop",
                version="1.4.8-1+headless1",
                payload=b"btop-v1",
            )
            other_deb = test_apt_repo._create_synthetic_deb(
                tmp / "headless-phone-kernel-raven_0.7.0_arm64.deb",
                package="headless-phone-kernel-raven",
                version="0.7.0",
                payload=b"huge-kernel-payload",
            )
            repo_dir = tmp / "repo"
            apt_mod.build_repo(
                deb_paths=[btop_v1, other_deb],
                output_dir=repo_dir,
                public_key=pub_key,
                gpg_key_id=fpr,
                gpg_homedir=tmp / "gnupg",
                recipe_digests={"btop": r1},
                sign=True,
            )

            # Verify recipe-manifest.json is signed inside InRelease and stored in by-hash
            rm_path = repo_dir / "dists/trixie/main/binary-arm64/recipe-manifest.json"
            self.assertTrue(rm_path.is_file())
            rm_sha = hashlib.sha256(rm_path.read_bytes()).hexdigest()
            self.assertIn("main/binary-arm64/recipe-manifest.json", (repo_dir / "dists/trixie/Release").read_text())
            self.assertTrue((repo_dir / "dists/trixie/main/binary-arm64/by-hash/SHA256" / rm_sha).is_file())

            srv, thread, log = _serve_dir(repo_dir)
            try:
                base_url = f"http://127.0.0.1:{srv.server_port}"

                # 1. Selective fetch with matching recipe downloads ONLY btop (never the kernel .deb)
                log.clear()
                snap_hit = tmp / "snap_hit"
                res_hit = apt_mod.fetch_verified_live_repo(
                    repo_url=base_url,
                    public_key=pub_key,
                    dest_dir=snap_hit,
                    require_unexpired=True,
                    only_packages={"btop=1.4.8-1+headless1"},
                    require_recipe_digests={"btop": r1},
                )
                self.assertEqual([d["package"] for d in res_hit["debs"]], ["btop"])
                self.assertFalse(any("kernel-raven" in p for p in log))
                self.assertIsNotNone(
                    recipe_digest.apt_manifest_has_matching_btop(
                        snap_hit / "dists/trixie/main/binary-arm64/recipe-manifest.json",
                        expected_version="1.4.8-1+headless1",
                        expected_recipe_sha256=r1,
                        deb_path=snap_hit / "debs/btop_1.4.8-1+headless1_arm64.deb",
                    )
                )

                # 2. Selective fetch with mismatched recipe into the SAME dest_dir clears stale .deb files
                log.clear()
                res_miss = apt_mod.fetch_verified_live_repo(
                    repo_url=base_url,
                    public_key=pub_key,
                    dest_dir=snap_hit,
                    require_unexpired=True,
                    only_packages={"btop=1.4.8-1+headless1"},
                    require_recipe_digests={"btop": r2},
                )
                self.assertEqual(res_miss["debs"], [])
                self.assertEqual(list((snap_hit / "debs").glob("*.deb")), [])
                self.assertFalse(any(p.endswith(".deb") for p in log))

                # 3. Signature renewal preserves original signed recipe_sha256 (even if caller passes r2!)
                snap_full = tmp / "snap_full"
                apt_mod.fetch_verified_live_repo(
                    repo_url=base_url,
                    public_key=pub_key,
                    dest_dir=snap_full,
                    require_unexpired=True,
                )
                renewed = tmp / "renewed"
                apt_mod.build_repo(
                    deb_paths=sorted((snap_full / "debs").glob("*.deb")),
                    output_dir=renewed,
                    public_key=pub_key,
                    gpg_key_id=fpr,
                    gpg_homedir=tmp / "gnupg",
                    carry_forward_dir=snap_full,
                    existing_packages_files=[snap_full / "dists/trixie/main/binary-arm64/Packages"],
                    recipe_digests={"btop": r2},
                    sign=True,
                )
                renewed_rm = renewed / "dists/trixie/main/binary-arm64/recipe-manifest.json"
                # Must retain r1 (immutable binding to existing btop_v1 bytes), NEVER r2!
                self.assertIsNotNone(
                    recipe_digest.apt_manifest_has_matching_btop(
                        renewed_rm,
                        expected_version="1.4.8-1+headless1",
                        expected_recipe_sha256=r1,
                    )
                )
                self.assertIsNone(
                    recipe_digest.apt_manifest_has_matching_btop(
                        renewed_rm,
                        expected_version="1.4.8-1+headless1",
                        expected_recipe_sha256=r2,
                    )
                )

                # 4. Tampering with served recipe-manifest.json MUST fail closed against signed InRelease
                rm_path.write_text(rm_path.read_text(encoding="utf-8").replace(r1, r2), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    apt_mod.fetch_verified_live_repo(
                        repo_url=base_url,
                        public_key=pub_key,
                        dest_dir=tmp / "snap_tampered",
                        only_packages={"btop=1.4.8-1+headless1"},
                        require_recipe_digests={"btop": r2},
                    )
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2)

    def test_pacman_selective_fetch_skips_unrelated_and_archived_packages(self) -> None:
        gpg = shutil.which("gpg")
        if not gpg or os.name == "nt":
            self.skipTest("POSIX gpg required")
        pac_mod = _load_module("pacman_build_repo_reuse", "pacman/build_repo.py")

        with tempfile.TemporaryDirectory(prefix="pac-selective-") as td:
            tmp = pathlib.Path(td)
            fpr, pub_key = test_pacman_repo._gen_ephemeral_gpg_key(gpg, tmp / "gnupg", "pac-reuse@example.invalid")
            r1 = hashlib.sha256(b"arch-btop-v1").hexdigest()
            r2 = hashlib.sha256(b"arch-btop-v2").hexdigest()

            btop_v1 = test_pacman_repo._create_synthetic_arch_pkg(
                tmp,
                pkgname="headless-btop",
                pkgver="1.4.8-1",
                payload=b"btop-v1",
            )
            kernel_pkg = test_pacman_repo._create_synthetic_arch_pkg(
                tmp,
                pkgname="headless-phone-kernel-raven",
                pkgver="0.7.0-1",
                payload=b"big-kernel",
            )
            repo_v1 = tmp / "repo_v1"
            pac_mod.build_repo(
                pkg_paths=[btop_v1, kernel_pkg],
                output_dir=repo_v1,
                public_key=pub_key,
                gpg_key_id=fpr,
                gpg_homedir=tmp / "gnupg",
                recipe_digests={"headless-btop": r1},
                sign=True,
            )

            # Build carry-forward snapshot directory mirroring fetch_verified_live_repo layout
            cf1 = tmp / "cf1"
            (cf1 / "pkgs").mkdir(parents=True)
            for fname in (
                btop_v1.name,
                f"{btop_v1.name}.sig",
                kernel_pkg.name,
                f"{kernel_pkg.name}.sig",
            ):
                shutil.copyfile(repo_v1 / "aarch64" / fname, cf1 / "pkgs" / fname)
            shutil.copyfile(repo_v1 / "aarch64" / "repo-manifest.json", cf1 / "repo-manifest.json")
            shutil.copyfile(repo_v1 / "aarch64" / "repo-manifest.json.sig", cf1 / "repo-manifest.json.sig")

            # Publish a second btop version so v1 moves to archived history
            btop_v2 = test_pacman_repo._create_synthetic_arch_pkg(
                tmp,
                pkgname="headless-btop",
                pkgver="1.4.8-2",
                payload=b"btop-v2",
            )
            repo_v2 = tmp / "repo_v2"
            pac_mod.build_repo(
                pkg_paths=[btop_v2, kernel_pkg],
                output_dir=repo_v2,
                public_key=pub_key,
                gpg_key_id=fpr,
                gpg_homedir=tmp / "gnupg",
                carry_forward_dir=cf1,
                recipe_digests={"headless-btop": r2},
                sign=True,
            )

            srv, thread, log = _serve_dir(repo_v2)
            try:
                base_url = f"http://127.0.0.1:{srv.server_port}"

                # Selective hit downloads ONLY active headless-btop 1.4.8-2 (no kernel, no archived 1.4.8-1)
                log.clear()
                snap_hit = tmp / "snap_hit"
                res_hit = pac_mod.fetch_verified_live_repo(
                    repo_url=base_url,
                    public_key=pub_key,
                    dest_dir=snap_hit,
                    only_packages={"headless-btop=1.4.8-2"},
                    require_recipe_digests={"headless-btop": r2},
                )
                self.assertEqual([p["pkgname"] for p in res_hit["active"]], ["headless-btop"])
                self.assertEqual(res_hit["archived"], [])
                self.assertFalse(any("kernel-raven" in p or "1.4.8-1" in p for p in log))

                # Selective recipe miss downloads ZERO .pkg.tar.zst files
                log.clear()
                snap_miss = tmp / "snap_miss"
                res_miss = pac_mod.fetch_verified_live_repo(
                    repo_url=base_url,
                    public_key=pub_key,
                    dest_dir=snap_miss,
                    only_packages={"headless-btop=1.4.8-2"},
                    require_recipe_digests={"headless-btop": r1},
                )
                self.assertEqual(res_miss["active"], [])
                self.assertFalse(any(".pkg.tar.zst" in p for p in log))

                # Empty/malformed require_recipe_digests must fail closed (never match missing digest)
                with self.assertRaises(ValueError):
                    pac_mod._parse_recipe_digest_args(["headless-btop="], [], strict=True)
                with self.assertRaises(ValueError):
                    pac_mod.fetch_verified_live_repo(
                        repo_url=base_url,
                        public_key=pub_key,
                        dest_dir=tmp / "snap_bad_req",
                        only_packages={"headless-btop=1.4.8-2"},
                        require_recipe_digests={"headless-btop": ""},
                    )
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2)

    def test_collect_arch_sources_recognizes_prebuilt_first_party_headless_btop(self) -> None:
        cs = _load_module("collect_arch_sources_reuse", "rootfs/arch/collect_arch_sources.py")
        rec = cs.PackageRecord(
            name="headless-btop",
            version="1.4.8-1",
            licenses_raw="Apache-2.0",
            licenses=("Apache-2.0",),
            url="https://github.com/aristocratos/btop",
            pkgbase="headless-btop",
            builddate="1796742000",
            repo="headless-phone",
            arch="aarch64",
        )
        cls, _ = cs.classify_pkgbase("headless-btop", [rec], is_local=False)
        self.assertEqual(cls, "first-party")

        # Unrelated upstream package with repo != headless-phone must NOT be treated as first-party
        other = cs.PackageRecord(
            name="headless-btop",
            version="1.4.8-1",
            licenses_raw="Apache-2.0",
            licenses=("Apache-2.0",),
            url="https://example.invalid",
            pkgbase="headless-btop",
            builddate="1796742000",
            repo="extra",
            arch="aarch64",
        )
        self.assertFalse(cs._is_first_party_pkgbase("headless-btop", [other]))

        # Both local-only and full notices must point to this repo's packages/btop, not a 404 ALARM URL
        with tempfile.TemporaryDirectory(prefix="arch-src-local-") as td:
            out_dir = pathlib.Path(td)
            saved_env = {k: os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_SHA")}
            os.environ["GITHUB_SERVER_URL"] = "https://github.com"
            os.environ["GITHUB_REPOSITORY"] = "dbech/headless-phone"
            os.environ["GITHUB_SHA"] = "deadbeef1234"
            try:
                res = cs._collect_local_only("raven", [rec], out_dir, None)
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            local_text = pathlib.Path(res["report"]).read_text(encoding="utf-8")
            self.assertIn("https://github.com/dbech/headless-phone/tree/deadbeef1234/packages/btop", local_text)
            self.assertNotIn("archlinuxarm.org/packages/aarch64/headless-btop", local_text)

            full_dir = out_dir / "full"
            full_dir.mkdir()
            full_report = cs._write_full_notice(
                device="raven",
                packages=[rec],
                by_pkgbase={"headless-btop": [rec]},
                classifications={"headless-btop": ("first-party", ["Apache-2.0"])},
                archived_map={},
                emitted_archives=[],
                output_dir=full_dir,
                docker_enabled=False,
                git_sha="deadbeef1234",
                repo_url="https://github.com/dbech/headless-phone",
            )
            full_text = full_report.read_text(encoding="utf-8")
            self.assertIn("https://github.com/dbech/headless-phone/tree/deadbeef1234/packages/btop", full_text)
            self.assertIn("first-party=1", full_text)


if __name__ == "__main__":
    unittest.main()
