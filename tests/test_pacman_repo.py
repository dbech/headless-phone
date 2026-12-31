#!/usr/bin/env python3
"""Unit tests for the headless-phone static Pacman repository builder, GPG signing,
pool immutability, rolling-toolchain recipe reuse, and Arch overlay config."""

from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._helpers import (  # noqa: E402
    QuietHTTPRequestHandler as QuietHandler,
    gen_ephemeral_gpg_key as _gen_ephemeral_gpg_key,
    kill_gpg_agent as _kill_gpg_agent,
    load_script_module,
    seed_legacy_migration_tree,
    write_synthetic_boot_dir,
)


def _load_pacman_repo():
    return load_script_module(REPO_ROOT / "pacman" / "build_repo.py", "pacman_build_repo")


def _create_synthetic_arch_pkg(
    dest_dir: pathlib.Path,
    *,
    pkgname: str = "headless-btop",
    pkgver: str = "1.4.8-5",
    arch: str = "aarch64",
    payload: bytes = b"#!/bin/sh\necho ok\n",
    ext: str = ".pkg.tar.zst",
    extra_files: dict[str, bytes] | None = None,
) -> pathlib.Path:
    """Create a valid Arch .pkg.tar.zst (or .pkg.tar.gz) archive."""
    upver = pkgver.split("-", 1)[0]
    pkginfo = (
        f"pkgname = {pkgname}\n"
        f"pkgbase = {pkgname}\n"
        f"pkgver = {pkgver}\n"
        "pkgdesc = Resource monitor with telemetry for Pixel and Qualcomm phones\n"
        "url = https://github.com/aristocratos/btop\n"
        "builddate = 1796742000\n"
        "packager = headless-phone <apt@headless-phone.funnyhat.club>\n"
        f"size = {len(payload)}\n"
        f"arch = {arch}\n"
        "license = Apache-2.0\n"
        "conflict = btop\n"
        f"provides = btop={upver}\n"
        "depend = glibc\n"
        "depend = gcc-libs\n"
    ).encode("utf-8")

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
        entries: list[tuple[str, bytes, int]] = [
            (".PKGINFO", pkginfo, 0o644),
            (".MTREE", b"#mtree\n", 0o644),
            ("usr/bin/btop", payload, 0o755),
        ]
        for rel_name, rel_bytes in sorted((extra_files or {}).items()):
            entries.append((rel_name, rel_bytes, 0o644))
        for name, data, mode in entries:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = mode
            ti.mtime = 0
            tf.addfile(ti, io.BytesIO(data))
        di = tarfile.TarInfo(name="usr/bin")
        di.type = tarfile.DIRTYPE
        di.mode = 0o755
        tf.addfile(di)

    dest = dest_dir / f"{pkgname}-{pkgver}-{arch}{ext}"
    if ext == ".pkg.tar.zst":
        zstd = shutil.which("zstd")
        if not zstd:
            raise RuntimeError("zstd required for .pkg.tar.zst synthetic fixture")
        subprocess.run([zstd, "-q", "-o", str(dest)], input=tar_buf.getvalue(), check=True)
    elif ext == ".pkg.tar.gz":
        import gzip

        dest.write_bytes(gzip.compress(tar_buf.getvalue(), mtime=0))
    else:
        raise ValueError(f"unsupported ext: {ext}")
    return dest


class TestPacmanRepoBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_pacman_repo()

    def test_alpm_vercmp(self) -> None:
        v = self.mod.alpm_vercmp
        # Covers libalpm vercmptest cases, including separator-length and alpha/digit boundaries.
        cases = [
            ("1.4.8-5", "1.4.8-5", 0),
            ("1.4.8-5", "1.4.8-1", 1),
            ("1.4.8-10", "1.4.8-2", 1),
            ("1.4.10-1", "1.4.9-9", 1),
            ("1:1.0-1", "2.0-1", 1),
            ("1.0a-1", "1.0-1", -1),
            ("1.0.1-1", "1.0-1", 1),
            ("1.0a-1", "1.0.a-1", -1),
            ("1.0.a-1", "1.0a-1", 1),
            ("1.0a-1", "1.0.1-1", -1),
            ("1.0-1", "1..0-1", -1),
            ("1..0-1", "1.0-1", 1),
            ("1.0r-1", "1.0.r-1", -1),
            ("1.0.r-1", "1.0r-1", 1),
        ]
        for a, b, want in cases:
            with self.subTest(a=a, b=b):
                got = v(a, b)
                if want == 0:
                    self.assertEqual(got, 0)
                elif want > 0:
                    self.assertGreater(got, 0)
                else:
                    self.assertLess(got, 0)

    def test_build_unsigned_repo_layout_and_files_db(self) -> None:
        ext = ".pkg.tar.zst" if shutil.which("zstd") else ".pkg.tar.gz"
        with tempfile.TemporaryDirectory(prefix="pacman-repo-test-") as td:
            tmp = pathlib.Path(td)
            pkg = _create_synthetic_arch_pkg(tmp, pkgver="1.4.8-5", ext=ext)
            out = tmp / "repo"

            res = self.mod.build_repo(
                pkg_paths=[pkg],
                output_dir=out,
                repo_name="headless-phone",
                arch="aarch64",
                sign=False,
            )
            self.assertEqual(res["active_count"], 1)
            self.assertEqual(res["archived_count"], 0)
            self.assertFalse(res["signed"])

            arch_dir = out / "aarch64"
            for name in (
                "headless-phone.db",
                "headless-phone.db.tar.gz",
                "headless-phone.files",
                "headless-phone.files.tar.gz",
                "repo-manifest.json",
                pkg.name,
            ):
                p = arch_dir / name
                self.assertTrue(p.is_file() and not p.is_symlink(), f"expected regular file {p}")

            self.assertEqual((arch_dir / "headless-phone.db").read_bytes(), (arch_dir / "headless-phone.db.tar.gz").read_bytes())
            self.assertEqual(
                (arch_dir / "headless-phone.files").read_bytes(), (arch_dir / "headless-phone.files.tar.gz").read_bytes()
            )

            entries = self.mod.parse_db_archive((arch_dir / "headless-phone.db").read_bytes())
            e = entries[("headless-btop", "1.4.8-5", "aarch64")]
            self.assertEqual(e["filename"], pkg.name)
            self.assertEqual(e["sha256sum"], hashlib.sha256(pkg.read_bytes()).hexdigest())

            # Verify .files archive includes usr/bin/btop and excludes root metadata dotfiles.
            with tarfile.open(arch_dir / "headless-phone.files.tar.gz", mode="r:gz") as tf:
                f_member = tf.extractfile("headless-btop-1.4.8-5/files")
                assert f_member is not None
                files_txt = f_member.read().decode("utf-8")
            self.assertIn("usr/bin/btop\n", files_txt)
            self.assertNotIn(".PKGINFO", files_txt)
            self.assertNotIn(".MTREE", files_txt)

            html_txt = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn(pkg.name, html_txt)
            self.assertIn("https://repo.headless-phone.funnyhat.club/pacman", html_txt)
            self.assertIn("SigLevel = Required DatabaseRequired", html_txt)

    def test_duplicate_coordinates_and_mismatched_filename_rejected(self) -> None:
        ext = ".pkg.tar.zst" if shutil.which("zstd") else ".pkg.tar.gz"
        with tempfile.TemporaryDirectory(prefix="pacman-dup-") as td:
            tmp = pathlib.Path(td)
            d1, d2 = tmp / "a", tmp / "b"
            d1.mkdir()
            d2.mkdir()
            p1 = _create_synthetic_arch_pkg(d1, pkgver="1.4.8-5", ext=ext)
            p2 = _create_synthetic_arch_pkg(d2, pkgver="1.4.8-5", ext=ext)
            with self.assertRaises(ValueError):
                self.mod.build_repo(pkg_paths=[p1, p2], output_dir=tmp / "repo", sign=False)

            bad_name = d1 / f"wrongname-1.4.8-5-aarch64{ext}"
            shutil.copyfile(p1, bad_name)
            with self.assertRaises(ValueError):
                self.mod.read_arch_package(bad_name)

            with self.assertRaises(ValueError):
                self.mod.build_repo(pkg_paths=[p1], output_dir=tmp / "repo2", sign=True, public_key=None)

    def test_pool_immutability_recipe_reuse_and_version_retention(self) -> None:
        ext = ".pkg.tar.zst" if shutil.which("zstd") else ".pkg.tar.gz"
        with tempfile.TemporaryDirectory(prefix="pacman-immut-") as td:
            tmp = pathlib.Path(td)
            r_sha1 = hashlib.sha256(b"recipe-v1").hexdigest()
            r_sha2 = hashlib.sha256(b"recipe-v2").hexdigest()

            p5 = _create_synthetic_arch_pkg(tmp, pkgver="1.4.8-5", payload=b"v5-a\n", ext=ext)
            repo1 = tmp / "repo1"
            self.mod.build_repo(
                pkg_paths=[p5],
                output_dir=repo1,
                recipe_digests={"headless-btop": r_sha1},
                sign=False,
            )

            # Build a carry-forward snapshot directory mirroring fetch_verified_live_repo layout.
            cf1 = tmp / "cf1"
            (cf1 / "pkgs").mkdir(parents=True)
            shutil.copyfile(repo1 / "aarch64" / p5.name, cf1 / "pkgs" / p5.name)
            shutil.copyfile(repo1 / "aarch64/repo-manifest.json", cf1 / "repo-manifest.json")

            # Mutated bytes with DIFFERENT recipe digest MUST fail closed (force pkgrel bump!)
            d_mut = tmp / "mut"
            d_mut.mkdir()
            p5_mut = _create_synthetic_arch_pkg(d_mut, pkgver="1.4.8-5", payload=b"v5-changed\n", ext=ext)
            with self.assertRaises(RuntimeError) as cm:
                self.mod.build_repo(
                    pkg_paths=[p5_mut],
                    output_dir=tmp / "repo_bad_recipe",
                    carry_forward_dir=cf1,
                    recipe_digests={"headless-btop": r_sha2},
                    reuse_live_on_matching_recipe=True,
                    sign=False,
                )
            self.assertIn("BTOP_ARCH_PKGREL", str(cm.exception))

            # Mutated bytes with SAME recipe digest but reuse_live_on_matching_recipe=False MUST fail closed!
            with self.assertRaises(RuntimeError):
                self.mod.build_repo(
                    pkg_paths=[p5_mut],
                    output_dir=tmp / "repo_no_reuse",
                    carry_forward_dir=cf1,
                    recipe_digests={"headless-btop": r_sha1},
                    reuse_live_on_matching_recipe=False,
                    sign=False,
                )

            # Mutated bytes (rolling toolchain) with SAME recipe digest + reuse=True preserves exact live bytes!
            repo_reused = tmp / "repo_reused"
            self.mod.build_repo(
                pkg_paths=[p5_mut],
                output_dir=repo_reused,
                carry_forward_dir=cf1,
                recipe_digests={"headless-btop": r_sha1},
                reuse_live_on_matching_recipe=True,
                sign=False,
            )
            self.assertEqual((repo_reused / "aarch64" / p5.name).read_bytes(), p5.read_bytes())

            # Downgrade against live active version MUST fail closed!
            d_old = tmp / "v4_downgrade"
            d_old.mkdir()
            p4_old = _create_synthetic_arch_pkg(d_old, pkgver="1.4.8-4", payload=b"v4\n", ext=ext)
            with self.assertRaises(RuntimeError) as cm_down:
                self.mod.build_repo(
                    pkg_paths=[p4_old],
                    output_dir=tmp / "repo_downgrade",
                    carry_forward_dir=cf1,
                    sign=False,
                )
            self.assertIn("downgraded", str(cm_down.exception))

            # Unexpected unmanifested file in carry_forward_dir MUST fail closed!
            cf_bad = tmp / "cf_bad"
            shutil.copytree(cf1, cf_bad)
            _create_synthetic_arch_pkg(cf_bad / "pkgs", pkgver="1.4.8-9", payload=b"rogue\n", ext=ext)
            with self.assertRaises(RuntimeError):
                self.mod.build_repo(pkg_paths=[p5], output_dir=tmp / "repo_rogue", carry_forward_dir=cf_bad, sign=False)

            # Multiple versions: active is highest alpm_vercmp, older retained up to retain_prior_versions=2.
            pkgs = []
            for n in (5, 6, 7, 10):
                vdir = tmp / f"v{n}"
                vdir.mkdir()
                pkgs.append(_create_synthetic_arch_pkg(vdir, pkgver=f"1.4.8-{n}", payload=f"v{n}\n".encode(), ext=ext))
            repo_multi = tmp / "repo_multi"
            res = self.mod.build_repo(pkg_paths=pkgs, output_dir=repo_multi, retain_prior_versions=2, sign=False)
            self.assertEqual(res["active_count"], 1)
            self.assertEqual(res["archived_count"], 2)
            self.assertEqual(res["active"][0]["pkgver"], "1.4.8-10")
            self.assertEqual([a["pkgver"] for a in res["archived"]], ["1.4.8-7", "1.4.8-6"])
            self.assertFalse((repo_multi / f"aarch64/headless-btop-1.4.8-5-aarch64{ext}").exists())

    def test_gpg_sign_verify_fetch_live_and_tamper_rejection(self) -> None:
        gpg = shutil.which("gpg")
        if not gpg or os.name == "nt":
            self.skipTest("POSIX gpg required for signing and live-fetch tests")
        ext = ".pkg.tar.zst" if shutil.which("zstd") else ".pkg.tar.gz"

        with tempfile.TemporaryDirectory(prefix="pacman-gpg-live-") as td:
            tmp = pathlib.Path(td)
            fpr, pub_key = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg", "pac@example.invalid", slot="primary")
            other_fpr, other_pub = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg_other", "other@example.invalid", slot="other")

            # Secret key rejection (armored & binary)
            sec_a = tmp / "sec.asc"
            sec_a.write_bytes(
                subprocess.check_output(
                    [gpg, "--batch", "--no-tty", "--homedir", str(tmp / "gnupg"), "--armor", "--export-secret-keys", fpr]
                )
            )
            with self.assertRaises(ValueError):
                self.mod.validate_and_export_public_key(sec_a)
            sec_b = tmp / "sec.gpg"
            sec_b.write_bytes(
                subprocess.check_output(
                    [gpg, "--batch", "--no-tty", "--homedir", str(tmp / "gnupg"), "--export-secret-keys", fpr]
                )
            )
            with self.assertRaises(ValueError):
                self.mod.validate_and_export_public_key(sec_b)

            p4 = _create_synthetic_arch_pkg(tmp, pkgver="1.4.8-4", payload=b"v4\n", ext=ext)
            p5 = _create_synthetic_arch_pkg(tmp, pkgver="1.4.8-5", payload=b"v5\n", ext=ext)
            r_sha = hashlib.sha256(b"recipe-5").hexdigest()

            repo = tmp / "serve"
            res = self.mod.build_repo(
                pkg_paths=[p4, p5],
                output_dir=repo,
                public_key=pub_key,
                gpg_key_id=fpr,
                gpg_homedir=tmp / "gnupg",
                recipe_digests={"headless-btop": r_sha},
                sign=True,
            )
            self.assertTrue(res["signed"])
            self.assertEqual(res["active_count"], 1)
            self.assertEqual(res["archived_count"], 1)

            # Verify %PGPSIG% in .db matches binary .sig base64
            db_entries = self.mod.parse_db_archive((repo / "aarch64/headless-phone.db").read_bytes())
            sig_bytes = (repo / "aarch64" / f"{p5.name}.sig").read_bytes()
            self.assertEqual(db_entries[("headless-btop", "1.4.8-5", "aarch64")]["pgpsig"], base64.b64encode(sig_bytes).decode())

            # Offline audit passes with right key, fails with wrong key
            audit = self.mod.verify_local_repo(repo_dir=repo, public_key=pub_key)
            self.assertEqual(audit["active_count"], 1)
            self.assertEqual(audit["archived_count"], 1)
            with self.assertRaises(ValueError):
                self.mod.verify_local_repo(repo_dir=repo, public_key=other_pub)

            handler = functools.partial(QuietHandler, directory=str(repo))
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}"
                snap = tmp / "snap"
                info = self.mod.fetch_verified_live_repo(repo_url=base_url, public_key=pub_key, dest_dir=snap)
                self.assertEqual(info["key_fingerprint"], fpr)
                self.assertEqual(len(info["active"]), 1)
                self.assertEqual(len(info["archived"]), 1)

                # Renewal from verified live snapshot preserves exact bytes & archived packages
                renewed = tmp / "renewed"
                self.mod.build_repo(
                    pkg_paths=[snap / "pkgs" / p5.name],
                    output_dir=renewed,
                    public_key=pub_key,
                    gpg_key_id=fpr,
                    gpg_homedir=tmp / "gnupg",
                    carry_forward_dir=snap,
                    sign=True,
                )
                self.assertEqual((renewed / "aarch64" / p5.name).read_bytes(), p5.read_bytes())
                self.assertEqual((renewed / "aarch64" / p4.name).read_bytes(), p4.read_bytes())
                self.mod.verify_local_repo(repo_dir=renewed, public_key=pub_key)

                # Wrong key fails closed
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(repo_url=base_url, public_key=other_pub, dest_dir=tmp / "snap_badkey")

                # Tampered active package fails closed
                live_p5 = repo / "aarch64" / p5.name
                orig_p5 = live_p5.read_bytes()
                live_p5.write_bytes(orig_p5 + b"X")
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(repo_url=base_url, public_key=pub_key, dest_dir=tmp / "snap_badp5")
                live_p5.write_bytes(orig_p5)

                # Tampered archived package fails closed
                live_p4 = repo / "aarch64" / p4.name
                orig_p4 = live_p4.read_bytes()
                live_p4.write_bytes(orig_p4 + b"X")
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(repo_url=base_url, public_key=pub_key, dest_dir=tmp / "snap_badp4")
                live_p4.write_bytes(orig_p4)

                # Tampered repo-manifest.json fails closed
                live_m = repo / "aarch64/repo-manifest.json"
                orig_m = live_m.read_bytes()
                live_m.write_bytes(orig_m + b" ")
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(repo_url=base_url, public_key=pub_key, dest_dir=tmp / "snap_badm")
                live_m.write_bytes(orig_m)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

    def test_overlay_pacman_config_files_present_and_consistent(self) -> None:
        # Must NOT place raw files under rootfs/arch/overlay/etc/pacman.d or etc/pacman.conf
        self.assertFalse((REPO_ROOT / "rootfs/arch/overlay/etc/pacman.conf").exists())
        self.assertFalse((REPO_ROOT / "rootfs/arch/overlay/etc/pacman.d").exists())

        apt_key = REPO_ROOT / "rootfs/overlay/etc/headless-phone/apt/headless-phone.asc"
        pac_key = REPO_ROOT / "rootfs/arch/overlay/etc/headless-phone/pacman/headless-phone.asc"
        pac_conf = REPO_ROOT / "rootfs/arch/overlay/etc/headless-phone/pacman/headless-phone.conf"
        pac_trust = REPO_ROOT / "rootfs/arch/overlay/etc/headless-phone/pacman/headless-phone-trusted"

        self.assertEqual(pac_key.read_bytes(), apt_key.read_bytes(), "APT and Pacman public keys must stay identical")

        conf_text = pac_conf.read_text(encoding="utf-8")
        self.assertIn("[headless-phone]", conf_text)
        self.assertIn("SigLevel = Required DatabaseRequired", conf_text)
        self.assertIn("Server = https://repo.headless-phone.funnyhat.club/pacman/$arch", conf_text)

        trust_text = pac_trust.read_text(encoding="utf-8").strip()
        if shutil.which("gpg") and os.name != "nt":
            fpr, _ = self.mod.validate_and_export_public_key(pac_key)
            self.assertEqual(trust_text, f"{fpr}:4:")
        else:
            self.assertRegex(trust_text, r"^[0-9A-F]{40}:4:$")

    def test_any_and_aarch64_packages_and_max_kernel_versions_pruning(self) -> None:
        ext = ".pkg.tar.zst" if shutil.which("zstd") else ".pkg.tar.gz"
        with tempfile.TemporaryDirectory(prefix="pacman-kprune-") as td:
            tmp = pathlib.Path(td)
            def _kextra(kver: str, mod_bytes: bytes) -> dict[str, bytes]:
                mod_sha = hashlib.sha256(
                    b"F\0modules.dep\0" + hashlib.sha256(mod_bytes).hexdigest().encode("ascii") + b"\0"
                ).hexdigest()
                ko_sha = hashlib.sha256(b"").hexdigest()
                return {
                    f"usr/lib/modules/{kver}/modules.dep": mod_bytes,
                    f"usr/lib/headless-phone/boot/{kver}/modules.sha256": (mod_sha + "\n").encode("ascii"),
                    f"usr/lib/headless-phone/boot/{kver}/modules-ko.sha256": (ko_sha + "\n").encode("ascii"),
                }

            # Build 4 carried-forward kernel versions + 1 new primary version + an `any` system package.
            pkgs = []
            for idx in range(1, 5):
                ver = f"0.7.{idx}-1"
                kver = f"6.1.14{idx}-headless"
                vdir = tmp / f"k{idx}"
                vdir.mkdir()
                # Create synthetic versioned + meta kernel packages sharing pkgbase=headless-phone-kernel-raven.
                p_ver = _create_synthetic_arch_pkg(
                    vdir,
                    pkgname=f"headless-phone-kernel-raven-{kver}",
                    pkgver=ver,
                    arch="aarch64",
                    payload=f"kver-{ver}\n".encode(),
                    ext=ext,
                    extra_files=_kextra(kver, f"mod-{idx}\n".encode()),
                )
                p_meta = _create_synthetic_arch_pkg(
                    vdir,
                    pkgname="headless-phone-kernel-raven",
                    pkgver=ver,
                    arch="aarch64",
                    payload=f"meta-{ver}\n".encode(),
                    ext=ext,
                )
                pkgs.extend([p_ver, p_meta])
            sys_pkg = _create_synthetic_arch_pkg(tmp, pkgname="headless-phone-system", pkgver="0.7.4-1", arch="any", payload=b"sys\n", ext=ext)
            pkgs.append(sys_pkg)

            repo1 = tmp / "repo1"
            self.mod.build_repo(pkg_paths=pkgs, output_dir=repo1, retain_prior_versions=4, sign=False)
            cf = tmp / "cf"
            (cf / "pkgs").mkdir(parents=True)
            (cf / "archived").mkdir(parents=True)
            m1 = json.loads((repo1 / "aarch64/repo-manifest.json").read_text(encoding="utf-8"))
            shutil.copyfile(repo1 / "aarch64/repo-manifest.json", cf / "repo-manifest.json")
            for item in m1["active"]:
                shutil.copyfile(repo1 / "aarch64" / item["filename"], cf / "pkgs" / item["filename"])
            for item in m1["archived"]:
                shutil.copyfile(repo1 / "aarch64" / item["filename"], cf / "archived" / item["filename"])

            # Publish a 5th version with max_kernel_versions=2: versions 0.7.5-1 and 0.7.4-1 stay;
            # 0.7.1-1, 0.7.2-1, 0.7.3-1 are pruned across both versioned and metapackages, while `any` stays.
            v5 = tmp / "k5"
            v5.mkdir()
            p5_ver = _create_synthetic_arch_pkg(
                v5,
                pkgname="headless-phone-kernel-raven-6.1.145-headless",
                pkgver="0.7.5-1",
                arch="aarch64",
                payload=b"k5\n",
                ext=ext,
                extra_files=_kextra("6.1.145-headless", b"mod-5\n"),
            )
            p5_meta = _create_synthetic_arch_pkg(v5, pkgname="headless-phone-kernel-raven", pkgver="0.7.5-1", arch="aarch64", payload=b"m5\n", ext=ext)

            repo2 = tmp / "repo2"
            res = self.mod.build_repo(
                pkg_paths=[p5_ver, p5_meta],
                output_dir=repo2,
                carry_forward_dir=cf,
                retain_prior_versions=4,
                max_kernel_versions=2,
                sign=False,
            )
            db_entries = self.mod.parse_db_archive((repo2 / "aarch64/headless-phone.db").read_bytes())
            self.assertIn(("headless-phone-system", "0.7.4-1", "any"), db_entries)
            self.assertIn(("headless-phone-kernel-raven", "0.7.5-1", "aarch64"), db_entries)
            self.assertIn(("headless-phone-kernel-raven-6.1.145-headless", "0.7.5-1", "aarch64"), db_entries)
            self.assertIn(("headless-phone-kernel-raven-6.1.144-headless", "0.7.4-1", "aarch64"), db_entries)
            self.assertNotIn(("headless-phone-kernel-raven-6.1.143-headless", "0.7.3-1", "aarch64"), db_entries)
            self.assertNotIn(("headless-phone-kernel-raven-6.1.141-headless", "0.7.1-1", "aarch64"), db_entries)
            self.assertGreaterEqual(len(res["pruned_kernel_packages"]), 3)


def _make_synthetic_boot_dir(boot_dir: pathlib.Path, *, device: str = "raven", kver: str = "6.1.145-headless") -> pathlib.Path:
    return write_synthetic_boot_dir(boot_dir, device=device, kver=kver, include_modules_tar=True)


@unittest.skipUnless(shutil.which("zstd") and os.name != "nt", "requires POSIX shell and zstd")
class TestArchNativePackageBuilders(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.arch_pkg = load_script_module(REPO_ROOT / "packages/_arch_pkg.py", "headless_arch_pkg")
        cls.repo_mod = _load_pacman_repo()

    def test_version_sanitizer_and_fhs_rejection(self) -> None:
        san = self.arch_pkg.sanitize_arch_version
        vercmp = self.repo_mod.alpm_vercmp
        self.assertEqual(san("0.7.0"), ("0.7.0", "1"))
        self.assertEqual(san("0.7.0-2"), ("0.7.0", "2"))
        self.assertEqual(san("0.7.0", "3"), ("0.7.0", "3"))
        dev_v, dev_r = san("0.7.0~git202612261855.5777635")
        self.assertNotIn("-", dev_v)
        self.assertNotIn("~", dev_v)
        self.assertLess(vercmp(f"{dev_v}-{dev_r}", "0.7.0-1"), 0)
        rc_v, rc_r = san("0.7.0-rc1")
        self.assertLess(vercmp(f"{rc_v}-{rc_r}", "0.7.0-1"), 0)

        for bad in ("usr/sbin", "usr/sbin/boot-ctl", "usr/local/bin/foo", "lib/modules/6.1", "bin/sh", "sbin/init"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Arch FHS violation"):
                self.arch_pkg._check_arch_fhs_path(bad)

    def _inspect_pkg(self, pkg_path: pathlib.Path) -> tuple[list[str], str, str, str]:
        raw = subprocess.check_output(["zstd", "-dc", str(pkg_path)])
        names: list[str] = []
        pkginfo = ""
        mtree_txt = ""
        install_txt = ""
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
            for m in tf.getmembers():
                names.append(m.name)
                if m.name == ".PKGINFO":
                    pkginfo = tf.extractfile(m).read().decode("utf-8")
                elif m.name == ".MTREE":
                    import gzip

                    mtree_txt = gzip.decompress(tf.extractfile(m).read()).decode("utf-8")
                elif m.name == ".INSTALL":
                    install_txt = tf.extractfile(m).read().decode("utf-8")
        # Metadata dotfiles must come first and payload must contain zero /usr/sbin or /usr/local paths.
        self.assertEqual(names[0], ".PKGINFO")
        self.assertEqual(names[1], ".MTREE")
        for n in names:
            clean = n.lstrip("./")
            self.assertFalse(clean == "usr/sbin" or clean.startswith("usr/sbin/"), f"forbidden usr/sbin in {pkg_path}: {n}")
            self.assertFalse(clean == "usr/local" or clean.startswith("usr/local/"), f"forbidden usr/local in {pkg_path}: {n}")
            self.assertFalse(clean == "lib" or clean.startswith("lib/"), f"forbidden /lib in {pkg_path}: {n}")
        self.assertTrue(mtree_txt.startswith("#mtree\n"))
        return names, pkginfo, mtree_txt, install_txt

    def test_system_device_kernel_arch_builders_and_signed_repo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="arch-pkgs-ut-") as td:
            base = pathlib.Path(td)
            out = base / "pkgs"
            out.mkdir()

            # 1. System package (`any`)
            subprocess.run(
                ["bash", str(REPO_ROOT / "packages/system/build-arch-pkg.sh"), "--version", "0.7.0~ut1", str(out)],
                check=True,
                capture_output=True,
                text=True,
            )
            sys_pkg = out / "headless-phone-system-0.7.0ut1-1-any.pkg.tar.zst"
            sys_names, sys_info, sys_mtree, sys_inst = self._inspect_pkg(sys_pkg)
            self.assertIn("arch = any", sys_info)
            self.assertIn("backup = etc/pacman.d/headless-phone.conf", sys_info)
            self.assertIn("backup = etc/NetworkManager/conf.d/10-headless-phone.conf", sys_info)
            self.assertIn("backup = etc/systemd/zram-generator.conf", sys_info)
            self.assertIn("usr/bin/boot-ctl", sys_names)
            self.assertIn("usr/bin/mount-vendor", sys_names)
            self.assertIn("usr/bin/headless-migrate-pacman", sys_names)
            self.assertIn("usr/lib/headless-phone/headless_pacman_migrate.py", sys_names)
            self.assertIn("usr/lib/systemd/system/pacman-init.service", sys_names)
            self.assertIn("usr/lib/systemd/journald.conf.d/90-headless-phone.conf", sys_names)
            self.assertFalse(any("systemd-journald.service.d" in n for n in sys_names))
            self.assertIn("usr/lib/systemd/logind.conf.d/90-headless-phone.conf", sys_names)
            self.assertIn("usr/share/pacman/keyrings/headless-phone.gpg", sys_names)
            self.assertIn("usr/share/pacman/keyrings/headless-phone-trusted", sys_names)
            self.assertIn("./usr/bin/boot-ctl ", sys_mtree)
            self.assertIn("headless_pacman_migrate.py --phase postinst-system", sys_inst)
            self.assertIn("pacman-key --populate headless-phone", sys_inst)
            for retired in ("os-upgrade", "apt-repo-sync", "pacman-repo-sync"):
                self.assertFalse(any(retired in n for n in sys_names), f"unexpected retired {retired} in {sys_pkg}")
            # Verify R2 repo URL inside packaged /etc/pacman.d/headless-phone.conf and ALPM PreTransaction guard hook
            raw_sys = subprocess.check_output(["zstd", "-dc", str(sys_pkg)])
            with tarfile.open(fileobj=io.BytesIO(raw_sys), mode="r:") as tf:
                pconf = tf.extractfile("etc/pacman.d/headless-phone.conf").read().decode("utf-8")
                self.assertIn("Server = https://repo.headless-phone.funnyhat.club/pacman/$arch", pconf)
                self.assertIn("SigLevel = Required DatabaseRequired", pconf)
                hook_out = tf.extractfile("usr/share/libalpm/hooks/10-headless-phone-kernel-guard.hook").read().decode("utf-8")
                self.assertIn("When = PreTransaction", hook_out)
                self.assertIn("AbortOnFail", hook_out)
                self.assertIn("NeedsTargets", hook_out)
                self.assertIn("Exec = /usr/bin/boot-ctl check-removable-hook", hook_out)

            # 2. Device packages: verified raven (with stub runtime-root), verified flame, experimental pdx223
            rt_root = base / "runtimes"
            for sub in ("tpu", "camera", "gpu", "sensors", "gnss"):
                d = rt_root / sub
                d.mkdir(parents=True)
                (d / f"headless-{sub}-worker").write_bytes(b"worker")
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/device/build-arch-pkg.sh"),
                    "--device",
                    "raven",
                    "--version",
                    "0.7.0~ut1",
                    "--runtime-root",
                    str(rt_root),
                    str(out),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            raven_pkg = out / "headless-phone-device-raven-0.7.0ut1-1-aarch64.pkg.tar.zst"
            r_names, r_info, _r_mtree, r_inst = self._inspect_pkg(raven_pkg)
            self.assertIn("arch = aarch64", r_info)
            self.assertIn("depend = headless-phone-system=0.7.0ut1-1", r_info)
            self.assertIn("usr/lib/headless-phone/tpu/headless-tpu-worker", r_names)
            self.assertIn("usr/lib/modprobe.d/10-zram-gs.conf", r_names)
            self.assertIn("usr/lib/modprobe.d/90-headless-vendor-fw.conf", r_names)
            self.assertIn("--phase postinst-device", r_inst)
            self.assertNotIn("--device", r_inst)
            raw_raven = subprocess.check_output(["zstd", "-dc", str(raven_pkg)])
            with tarfile.open(fileobj=io.BytesIO(raw_raven), mode="r:") as tf:
                self.assertIn("OS_DISTRO=arch\n", tf.extractfile("etc/headless-phone/device.conf").read().decode("utf-8"))
                self.assertIn("BOOTCTRL_BACKEND=devinfo\n", tf.extractfile("etc/headless-phone/bootctrl.conf").read().decode("utf-8"))

            # Verify experimental Arch device NEVER gets bootctrl writes even with leaked env var!
            exp_out = base / "exp"
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/device/build-arch-pkg.sh"),
                    "--device",
                    "pdx223",
                    "--version",
                    "0.7.0~ut1",
                    "--skip-runtimes",
                    str(exp_out),
                ],
                check=True,
                capture_output=True,
                text=True,
                env={**os.environ, "ARCH_VERIFICATION_STATUS": "verified"},
            )
            pdx_pkg = exp_out / "headless-phone-device-pdx223-0.7.0ut1-1-aarch64.pkg.tar.zst"
            raw_pdx = subprocess.check_output(["zstd", "-dc", str(pdx_pkg)])
            with tarfile.open(fileobj=io.BytesIO(raw_pdx), mode="r:") as tf:
                bc = tf.extractfile("etc/headless-phone/bootctrl.conf").read().decode("utf-8")
                self.assertIn("BOOTCTRL_BACKEND=none\n", bc)
                self.assertIn("BOOTCTRL_ALLOW_SLOT_SWITCH=0\n", bc)

            # Verify flame Arch device deps & services
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/device/build-arch-pkg.sh"),
                    "--device",
                    "flame",
                    "--version",
                    "0.7.0~ut1",
                    "--skip-runtimes",
                    str(out),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            flame_pkg = out / "headless-phone-device-flame-0.7.0ut1-1-aarch64.pkg.tar.zst"
            _f_names, f_info, _f_mtree, f_inst = self._inspect_pkg(flame_pkg)
            self.assertIn("depend = linux-firmware-qcom", f_info)
            self.assertIn("rmtfs.service", f_inst)
            self.assertIn("tqftpserv.service", f_inst)
            self.assertIn("pd-mapper.service", f_inst)

            # Verify xun Arch device package bundles AudioReach topology via --topology-bin
            tplg_fixture = base / "SM6225-Xun-tplg.bin"
            tplg_fixture.write_bytes(b"synthetic-audioreach-tplg")
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/device/build-arch-pkg.sh"),
                    "--device",
                    "xun",
                    "--version",
                    "0.7.0~ut1",
                    "--skip-runtimes",
                    "--topology-bin",
                    str(tplg_fixture),
                    str(out),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            xun_pkg = out / "headless-phone-device-xun-0.7.0ut1-1-aarch64.pkg.tar.zst"
            x_names, _x_info, _x_mtree, _x_inst = self._inspect_pkg(xun_pkg)
            self.assertIn("usr/lib/firmware/qcom/sm4250/SM6225-Xun-tplg.bin", x_names)

            # 3. Kernel versioned + metapackage
            boot_dir = _make_synthetic_boot_dir(base / "boot", device="raven", kver="6.1.145-headless")
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/kernel/build-arch-pkg.sh"),
                    "--device",
                    "raven",
                    "--boot-dir",
                    str(boot_dir),
                    "--version",
                    "0.7.0~ut1",
                    str(out),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            kver_pkg = out / "headless-phone-kernel-raven-6.1.145-headless-0.7.0ut1-1-aarch64.pkg.tar.zst"
            kmeta_pkg = out / "headless-phone-kernel-raven-0.7.0ut1-1-aarch64.pkg.tar.zst"
            kv_names, kv_info, _kv_mtree, kv_inst = self._inspect_pkg(kver_pkg)
            self.assertIn("pkgbase = headless-phone-kernel-raven", kv_info)
            self.assertIn("usr/lib/modules/6.1.145-headless/modules.dep", kv_names)
            self.assertIn("usr/lib/modules/6.1.145-headless/modules.order", kv_names)
            self.assertIn("usr/lib/headless-phone/boot/6.1.145-headless/boot.img", kv_names)
            self.assertIn("usr/lib/headless-phone/boot/6.1.145-headless/SHA256SUMS.txt", kv_names)
            self.assertIn("usr/lib/headless-phone/boot/6.1.145-headless/modules.sha256", kv_names)
            self.assertIn("usr/lib/headless-phone/boot/6.1.145-headless/modules-ko.sha256", kv_names)
            # Versioned kernel owns removal check; metapackage owns automatic boot-ctl flash!
            self.assertNotIn("/usr/bin/boot-ctl flash", kv_inst)
            self.assertIn("check-removable", kv_inst)

            _km_names, km_info, _km_mtree, km_inst = self._inspect_pkg(kmeta_pkg)
            self.assertIn("depend = headless-phone-kernel-raven-6.1.145-headless=0.7.0ut1-1", km_info)
            self.assertIn("/usr/bin/boot-ctl flash", km_inst)
            self.assertIn("--record-pending-on-fail", km_inst)
            self.assertIn("--touch-reboot-required", km_inst)
            self.assertIn("HEADLESS_SKIP_BOOT_FLASH", km_inst)

            # 4. End-to-end: build and verify a GPG-signed Pacman repository containing all built packages!
            gpg = shutil.which("gpg")
            if gpg:
                fpr, pub_key = _gen_ephemeral_gpg_key(gpg, base / "gnupg", "arch-e2e@example.invalid", slot="primary")
                repo_dir = base / "repo"
                res = self.repo_mod.build_repo(
                    pkg_paths=[sys_pkg, raven_pkg, flame_pkg, kver_pkg, kmeta_pkg],
                    output_dir=repo_dir,
                    public_key=pub_key,
                    gpg_key_id=fpr,
                    gpg_homedir=base / "gnupg",
                    sign=True,
                )
                self.assertEqual(res["active_count"], 5)
                audit = self.repo_mod.verify_local_repo(repo_dir=repo_dir, public_key=pub_key)
                self.assertEqual(audit["active_count"], 5)


class TestArchPacmanMigrationHelper(unittest.TestCase):
    def test_full_legacy_arch_migration_lifecycle_and_user_edit_preservation(self) -> None:
        mig = load_script_module(REPO_ROOT / "packages/migrate/headless_pacman_migrate.py", "headless_pacman_migrate")
        with tempfile.TemporaryDirectory(prefix="pacman-mig-ut-") as td:
            root = pathlib.Path(td)

            # Populate FHS packaged binaries & runtimes as pacman would unpack them.
            (root / "usr/bin").mkdir(parents=True)
            (root / "usr/lib/headless-phone/tpu").mkdir(parents=True)
            for name in ("tpu-ctl", "hw-status", "boot-ctl", "cloud-init-lite", "headless-migrate-pacman"):
                (root / "usr/bin" / name).write_bytes(b"fhs-bin")
            (root / "usr/lib/headless-phone/headless_bionic.py").write_bytes(b"# lib")
            (root / "usr/lib/headless-phone/tpu/headless-tpu-worker").write_bytes(b"worker")

            # Seed legacy <= v0.6.0 unmanaged files & manifest.
            stock_zram = (REPO_ROOT / "rootfs/arch/overlay/etc/systemd/zram-generator.conf").read_bytes()
            legacy_files = {
                "/etc/systemd/zram-generator.conf": stock_zram,
                "/etc/NetworkManager/conf.d/10-headless-phone.conf": b"[main]\n# user edited!\n",
                "/etc/headless-phone/device.conf": b"OS_DISTRO=arch\n",
                "/etc/headless-phone/journald/90-headless-phone.conf": b"[Journal]\nSystemMaxUse=32M\n",
                "/etc/tmpfiles.d/90-headless-journald.conf": b"L /run/systemd/journald.conf.d/90-headless-phone.conf\n",
                "/etc/systemd/system/systemd-journald.service.d/10-headless-config.conf": b"[Service]\nExecStartPre=\n",
                "/etc/headless-phone/logind/90-headless-phone.conf": b"[Login]\nHandleLidSwitch=ignore\n",
                "/etc/tmpfiles.d/90-headless-logind.conf": b"L+ /run/systemd/logind.conf.d/90-headless-phone.conf\n",
                "/etc/headless-phone/vendor.conf": b"# user custom vendor\n",
                "/etc/systemd/system/mount-vendor.service": b"[Unit]\nDescription=old\n",
                "/etc/systemd/system/charge-limit.service": b"user-edited-unit",
                "/etc/systemd/system/pacman-repo-sync.service": b"[Unit]\nDescription=old-sync\n",
                "/etc/modprobe.d/90-headless-vendor-fw.conf": b"blacklist bcmdhd4389\n",
                "/usr/local/bin/tpu-ctl": b"old-tpu-ctl",
                "/usr/local/sbin/os-upgrade": b"old-os-upgrade",
                "/usr/local/sbin/pacman-repo-sync": b"old-pacman-repo-sync",
                "/usr/local/sbin/boot-ctl": b"old-boot-ctl",
                "/usr/local/lib/headless_bionic.py": b"old-bionic",
                "/usr/local/lib/headless-tpu/headless-tpu-worker": b"old-worker",
                "/usr/share/pacman/keyrings/headless-phone.gpg": b"old-key",
                "/usr/share/pacman/keyrings/headless-phone-trusted": b"old-trust",
            }
            seeded = seed_legacy_migration_tree(
                root,
                schema_version=2,
                distro="arch",
                legacy_files=legacy_files,
                recorded_overrides={
                    "/etc/systemd/system/charge-limit.service": b"original-stock-bytes",
                    "/etc/headless-phone/vendor.conf": b"original-stock-bytes",
                    "/etc/headless-phone/journald/90-headless-phone.conf": b"original-stock-bytes",
                },
                exclude_from_manifest=lambda p: p.startswith("/usr/share/pacman/") or p == "/etc/NetworkManager/conf.d/10-headless-phone.conf",
                wants_unit="pacman-repo-sync.service",
                extra_state_files={
                    "pacman-managed.sha256": f"{hashlib.sha256(b'old-key').hexdigest()}  /usr/share/pacman/keyrings/headless-phone.gpg\n",
                },
            )
            wants, run_j, run_l, state = seeded["wants"], seeded["run_j"], seeded["run_l"], seeded["state"]

            # 1. pre-migrate preserves stock configs & keyrings on disk (emitting --overwrite list)
            #    and stashes user-modified configs; rollback restores stashed edits cleanly!
            #    Executed through the standalone headless-migrate-pacman helper (single source of truth).
            migrate_sh = REPO_ROOT / "packages/migrate/headless-migrate-pacman"
            def _run_standalone_pre(mode: str, ow: Path | None = None) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [
                        "bash",
                        "-c",
                        'set -euo pipefail; source "$1"; _run_pre_migrate_py "$2" "$3" "$4"',
                        "_",
                        str(migrate_sh),
                        mode,
                        str(ow) if ow is not None else "",
                        str(root),
                    ],
                    capture_output=True,
                    text=True,
                )

            ow_file = root / "tmp-overwrites.txt"
            res_pre = _run_standalone_pre("pre-migrate", ow_file)
            self.assertEqual(res_pre.returncode, 0, res_pre.stderr)
            # Stock files MUST remain intact on disk before pacman commits (never unlinked pre-transaction)
            self.assertTrue((root / "etc/systemd/zram-generator.conf").is_file())
            self.assertTrue((root / "etc/headless-phone/device.conf").is_file())
            self.assertTrue((root / "usr/share/pacman/keyrings/headless-phone.gpg").is_file())
            ow_lines = set(ow_file.read_text(encoding="utf-8").splitlines())
            self.assertIn("etc/systemd/zram-generator.conf", ow_lines)
            self.assertIn("etc/headless-phone/device.conf", ow_lines)
            self.assertIn("usr/share/pacman/keyrings/headless-phone.gpg", ow_lines)
            # User-modified configs stay live on disk (never removed before pacman commits),
            # are backed up alongside, queued in --overwrite, and restored/cleaned cleanly on abort.
            self.assertTrue((root / "etc/NetworkManager/conf.d/10-headless-phone.conf").is_file())
            self.assertTrue((root / "etc/headless-phone/vendor.conf").is_file())
            self.assertIn("etc/NetworkManager/conf.d/10-headless-phone.conf", ow_lines)
            self.assertIn("etc/headless-phone/vendor.conf", ow_lines)
            self.assertTrue((root / "etc/NetworkManager/conf.d/10-headless-phone.conf.headless-pre-pacman").is_file())
            self.assertTrue((root / "etc/headless-phone/vendor.conf.headless-pre-pacman").is_file())

            # Test abort/cancel rollback safety: restores user-modified files byte-for-byte
            res_rb = _run_standalone_pre("rollback")
            self.assertEqual(res_rb.returncode, 0, res_rb.stderr)
            self.assertEqual((root / "etc/NetworkManager/conf.d/10-headless-phone.conf").read_bytes(), b"[main]\n# user edited!\n")
            self.assertEqual((root / "etc/headless-phone/vendor.conf").read_bytes(), b"# user custom vendor\n")
            self.assertFalse((state / "pre-pacman-saved-configs.json").exists())

            # Re-run pre-migrate for the happy-path install simulation
            res_pre2 = _run_standalone_pre("pre-migrate", ow_file)
            self.assertEqual(res_pre2.returncode, 0, res_pre2.stderr)

            # Simulate pacman unpacking the packaged defaults
            (root / "etc/NetworkManager/conf.d/10-headless-phone.conf").write_bytes(b"[main]\npackaged-default\n")
            (root / "etc/headless-phone/vendor.conf").write_bytes(b"packaged-vendor-default\n")

            # 2. postinst-system restores user edits + .pacnew, retires legacy files, installs compat symlinks
            self.assertEqual(mig.main(["--root", str(root), "--phase", "postinst-system"]), 0)
            self.assertEqual((root / "etc/NetworkManager/conf.d/10-headless-phone.conf").read_bytes(), b"[main]\n# user edited!\n")
            self.assertEqual((root / "etc/NetworkManager/conf.d/10-headless-phone.conf.pacnew").read_bytes(), b"[main]\npackaged-default\n")
            self.assertFalse((root / "usr/local/sbin/os-upgrade").exists())
            self.assertFalse((root / "usr/local/sbin/pacman-repo-sync").exists())
            self.assertFalse(wants.is_symlink())
            self.assertFalse((root / "etc/systemd/system/mount-vendor.service").exists())
            self.assertEqual((root / "etc/systemd/system/charge-limit.service").read_bytes(), b"user-edited-unit")
            # Locally modified journald target + both legacy wiring files + live /run symlink preserved;
            # unmodified logind target + wiring retired and dangling /run symlink removed.
            self.assertEqual((root / "etc/headless-phone/journald/90-headless-phone.conf").read_bytes(), b"[Journal]\nSystemMaxUse=32M\n")
            self.assertTrue((root / "etc/tmpfiles.d/90-headless-journald.conf").is_file())
            self.assertTrue((root / "etc/systemd/system/systemd-journald.service.d/10-headless-config.conf").is_file())
            self.assertEqual(os.readlink(run_j), "/etc/headless-phone/journald/90-headless-phone.conf")
            self.assertFalse((root / "etc/tmpfiles.d/90-headless-logind.conf").exists())
            self.assertFalse(run_l.is_symlink())
            self.assertFalse(run_l.parent.exists())
            self.assertEqual(os.readlink(root / "usr/local/bin/tpu-ctl"), "/usr/bin/tpu-ctl")
            self.assertEqual(os.readlink(root / "usr/local/sbin/boot-ctl"), "/usr/bin/boot-ctl")
            self.assertEqual(os.readlink(root / "usr/local/bin/cloud-init"), "/usr/bin/cloud-init-lite")
            self.assertEqual(os.readlink(root / "usr/local/lib/headless_bionic.py"), "/usr/lib/headless-phone/headless_bionic.py")
            self.assertEqual((root / "usr/local/bin/hw-status").read_bytes(), b"custom-user-script")

            # 3. postinst-device restores device user edit + .pacnew, retires modprobe & legacy runtime dir
            self.assertEqual(mig.main(["--root", str(root), "--phase", "postinst-device", "--device", "raven"]), 0)
            self.assertEqual((root / "etc/headless-phone/vendor.conf").read_bytes(), b"# user custom vendor\n")
            self.assertEqual((root / "etc/headless-phone/vendor.conf.pacnew").read_bytes(), b"packaged-vendor-default\n")
            self.assertFalse((root / "etc/modprobe.d/90-headless-vendor-fw.conf").exists())
            self.assertEqual(os.readlink(root / "usr/local/lib/headless-tpu"), "/usr/lib/headless-phone/tpu")
            self.assertTrue((state / "installed-system-manifest.json.migrated-to-pacman").is_file())
            self.assertFalse((state / "installed-system-manifest.json").exists())


class TestPacmanRepoSecurityAndRegressionFixes(unittest.TestCase):
    """Targeted regression tests for Arch packaging, pacman repo, and migration fixes."""

    def test_bug078_sanitize_arch_version_strips_existing_rel_on_override(self) -> None:
        arch_pkg = load_script_module(REPO_ROOT / "packages/_arch_pkg.py", "arch_pkg_bug078")
        self.assertEqual(arch_pkg.sanitize_arch_version("0.7.0-2", "3"), ("0.7.0", "3"))
        self.assertEqual(arch_pkg.sanitize_arch_version("0.7.0~rc1-2", "5"), ("0.7.0rc1", "5"))
        self.assertEqual(arch_pkg.sanitize_arch_version("0.7.0", None), ("0.7.0", "1"))
        self.assertEqual(arch_pkg.sanitize_arch_version("0.7.0-4", None), ("0.7.0", "4"))

    def test_bug119_recipe_digest_args_strict_validation(self) -> None:
        pac_repo = load_script_module(REPO_ROOT / "pacman/build_repo.py", "pac_repo_bug119")
        d1 = "a" * 64
        d2 = "b" * 64
        # Conflicting digests for the same pkg MUST fail in strict mode
        with self.assertRaisesRegex(ValueError, "conflicting"):
            pac_repo._parse_recipe_digest_args([f"headless-btop={d1}", f"headless-btop={d2}"], [], strict=True)
        # Malformed entries and invalid hex MUST fail in strict mode
        for bad in ("no-equals", "=abc", f"bad pkg={d1}", "headless-btop=not-hex"):
            with self.assertRaises(ValueError):
                pac_repo._parse_recipe_digest_args([bad], [], strict=True)
        # Same digest via CLI + file succeeds
        with tempfile.TemporaryDirectory(prefix="bug119-") as td:
            f = pathlib.Path(td) / "digests.txt"
            f.write_text(f"# comment\nheadless-btop={d1}\n", encoding="utf-8")
            self.assertEqual(pac_repo._parse_recipe_digest_args([f"headless-btop={d1}"], [f], strict=True), {"headless-btop": d1})
            # Conflict between CLI and file MUST fail
            f.write_text(f"headless-btop={d2}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "conflicting"):
                pac_repo._parse_recipe_digest_args([f"headless-btop={d1}"], [f], strict=True)

    def test_bug090_standalone_pacman_rollback_preserves_corrupt_manifest(self) -> None:
        migrate_sh = REPO_ROOT / "packages/migrate/headless-migrate-pacman"
        with tempfile.TemporaryDirectory(prefix="bug090-") as td:
            root = pathlib.Path(td)
            state = root / "var/lib/headless-phone"
            state.mkdir(parents=True)
            saved = state / "pre-pacman-saved-configs.json"
            saved.write_text("{corrupt-json", encoding="utf-8")
            res = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; _run_pre_migrate_py rollback "" "$2"',
                    "_",
                    str(migrate_sh),
                    str(root),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertTrue(saved.is_file(), "corrupt pre-pacman-saved-configs.json MUST NOT be deleted on rollback error")
            self.assertEqual(saved.read_text(encoding="utf-8"), "{corrupt-json")

    def test_bug093_and_bug102_pacman_migrate_state_and_invalid_utf8(self) -> None:
        mig = load_script_module(REPO_ROOT / "packages/migrate/headless_pacman_migrate.py", "pac_mig_bug093")
        with tempfile.TemporaryDirectory(prefix="bug093-") as td:
            root = pathlib.Path(td)
            state = root / "var/lib/headless-phone"
            state.mkdir(parents=True)
            # BUG093: pacman-managed.sha256 only cleaned up by postinst-device, not postinst-system
            p_sha = state / "pacman-managed.sha256"
            p_sha.write_text(f"{hashlib.sha256(b'k').hexdigest()}  /etc/pacman.d/headless-phone.conf\n", encoding="utf-8")
            self.assertEqual(mig.main(["--root", str(root), "--phase", "postinst-system"]), 0)
            self.assertTrue(p_sha.is_file())
            self.assertEqual(mig.main(["--root", str(root), "--phase", "postinst-device"]), 0)
            self.assertFalse(p_sha.exists())

            # BUG102: invalid UTF-8 in installed-system-manifest.json fails safely without crashing
            (state / "installed-system-manifest.json").write_bytes(b"\xff\xfe\x00invalid")
            self.assertEqual(mig.main(["--root", str(root), "--phase", "postinst-system"]), 0)

    def test_bug293_kernel_activation_already_activated_reboot_touches_reboot_required(self) -> None:
        common = load_script_module(REPO_ROOT / "packages/migrate/headless_migrate_common.py", "mig_common_bug293")
        mig = load_script_module(REPO_ROOT / "packages/migrate/headless_pacman_migrate.py", "pac_mig_bug293")
        with tempfile.TemporaryDirectory(prefix="bug293-") as td:
            root = pathlib.Path(td)
            (root / "etc/headless-phone").mkdir(parents=True)
            (root / "etc/headless-phone/device.conf").write_text(
                "DEVICE_CODENAME=raven\nBOOT_HEADER_VERSION=4\nHAS_VENDOR_BOOT=1\nHAS_DTBO=1\n",
                encoding="utf-8",
            )
            boot_dir = root / "usr/lib/headless-phone/boot/6.1.0-ut293"
            boot_dir.mkdir(parents=True)
            images = []
            parts_map = {}
            for part in ("boot", "vendor_boot", "dtbo"):
                data = f"{part}-payload".encode("utf-8")
                (boot_dir / f"{part}.img").write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                images.append({"partition": part, "file": f"{part}.img", "size": len(data), "sha256": sha})
                parts_map[part] = sha
            (boot_dir / "boot-manifest.json").write_text(
                json.dumps({"schema_version": 1, "device": "raven", "kernel_release": "6.1.0-ut293", "images": images}),
                encoding="utf-8",
            )
            (boot_dir / "SHA256SUMS.txt").write_text(
                "\n".join(f"{parts_map[p]}  {p}.img" for p in ("boot", "vendor_boot", "dtbo")) + "\n",
                encoding="utf-8",
            )
            state = root / "var/lib/headless-phone"
            state.mkdir(parents=True)
            # Active journal from current boot (needs reboot to enter flashed kernel!)
            boot_id = common.current_boot_id(root) or "same-boot-id"
            (state / "pending-update.json").write_text(
                json.dumps({
                    "policy": "inactive-ab",
                    "status": "switched",
                    "device": "raven",
                    "to_kver": "6.1.0-ut293",
                    "boot_dir": "/usr/lib/headless-phone/boot/6.1.0-ut293",
                    "boot_id": boot_id,
                    "target_hashes": parts_map,
                }),
                encoding="utf-8",
            )
            (state / "pacman-kernel-activation-pending.json").write_text(
                json.dumps({
                    "device": "raven",
                    "kver": "6.1.0-ut293",
                    "boot_dir": "/usr/lib/headless-phone/boot/6.1.0-ut293",
                    "meta_pkg": "headless-phone-kernel-raven",
                    "version": "0.7.0-1",
                    "pre_last_update_sha256": "",
                    "pre_pending_update_sha256": "",
                }),
                encoding="utf-8",
            )
            # Verify inspect_kernel_activation_journals detects already-activated-reboot AND
            # pacman postinst-kernel touches /var/run/reboot-required (BUG293)!
            state_str, _msg = common.inspect_kernel_activation_journals(
                root,
                target_kver="6.1.0-ut293",
                target_boot_dir="/usr/lib/headless-phone/boot/6.1.0-ut293",
                pre_last_sha="",
                pre_pend_sha="",
                required_parts={"boot", "vendor_boot", "dtbo"},
                log_prefix="[test]",
                context_pkg="headless-phone-kernel-raven",
                marker_label="test",
            )
            self.assertEqual(state_str, "already-activated-reboot")
            (root / "var/run").mkdir(parents=True, exist_ok=True)
            common.touch_reboot_required(root, "headless-phone-kernel-raven")
            self.assertTrue((root / "var/run/reboot-required").is_file())
            self.assertIn("headless-phone-kernel-raven", (root / "var/run/reboot-required.pkgs").read_text(encoding="utf-8"))
            # Verify headless_pacman_migrate.py calls touch_reboot_required on already-activated-reboot!
            pac_mig_src = (REPO_ROOT / "packages/migrate/headless_pacman_migrate.py").read_text(encoding="utf-8")
            self.assertIn('if act_state == "already-activated-reboot":\n            _common.touch_reboot_required(root, ver_pkg)', pac_mig_src)

    def test_bug100_bug139_bug080_cli_validation_symlink_and_list_reader(self) -> None:
        # BUG100: headless-migrate-pacman rejects empty --repo-url
        mig_sh = REPO_ROOT / "packages/migrate/headless-migrate-pacman"
        for argv in (["--repo-url", ""], ["--repo-url"]):
            res = subprocess.run(["bash", str(mig_sh), *argv], capture_output=True, text=True)
            self.assertEqual(res.returncode, 2, f"headless-migrate-pacman {argv}: {res.stderr}")

        # BUG139: pacman-repo-sync rejects dangling symlink at /etc/pacman.conf BEFORE checking -e
        sync_sh = REPO_ROOT / "rootfs/arch/overlay/usr/local/sbin/pacman-repo-sync"
        with tempfile.TemporaryDirectory(prefix="bug139-") as td:
            root = pathlib.Path(td)
            (root / "etc/headless-phone/pacman").mkdir(parents=True)
            (root / "etc/headless-phone/pacman/headless-phone.conf").write_text("[headless-phone]\n", encoding="utf-8")
            (root / "etc/pacman.conf").symlink_to("/nonexistent/dangling-target")
            res = subprocess.run(["bash", str(sync_sh), "--root", str(root)], capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("symlink", res.stderr.lower())

        # BUG080/BUG081: pkg_read_list_file reads last line even without trailing newline
        pkg_common = REPO_ROOT / "packages/_pkg_common.sh"
        with tempfile.TemporaryDirectory(prefix="bug080-") as td:
            lf = pathlib.Path(td) / "deps.txt"
            lf.write_text("# comment\nfirst-pkg\n  second-pkg  # inline\nlast-no-newline", encoding="utf-8")
            res = subprocess.run(
                ["bash", "-c", 'source "$1"; pkg_read_list_file "$2" items; printf "%s\\n" "${items[@]}"', "_", str(pkg_common), str(lf)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res.stdout.splitlines(), ["first-pkg", "second-pkg", "last-no-newline"])

    def test_legacy_cli_pre_migrate_rollback_and_managed_py_libs_lockstep(self) -> None:
        common = load_script_module(REPO_ROOT / "packages/migrate/headless_migrate_common.py", "mig_common_lockstep")
        mig = load_script_module(REPO_ROOT / "packages/migrate/headless_pacman_migrate.py", "pac_mig_compat_cli")

        # MANAGED_PY_LIBS must stay in lockstep with every rootfs/overlay/usr/local/lib/headless_*.py file.
        overlay_libs = sorted(p.name for p in (REPO_ROOT / "rootfs/overlay/usr/local/lib").glob("headless_*.py"))
        self.assertEqual(sorted(common.MANAGED_PY_LIBS), overlay_libs)
        self.assertIn("headless_sysfs.py", common.MANAGED_PY_LIBS)
        self.assertIn("headless_v4l2.py", common.MANAGED_PY_LIBS)

        with tempfile.TemporaryDirectory(prefix="pac-mig-cli-compat-") as td:
            root = pathlib.Path(td)
            (root / "usr/local/bin").mkdir(parents=True)
            (root / "usr/lib/headless-phone").mkdir(parents=True)
            for lib_name in ("headless_sysfs.py", "headless_v4l2.py"):
                (root / "usr/lib/headless-phone" / lib_name).write_bytes(b"# lib\n")
            stock_zram = (REPO_ROOT / "rootfs/arch/overlay/etc/systemd/zram-generator.conf").read_bytes()
            seeded = seed_legacy_migration_tree(
                root,
                schema_version=2,
                distro="arch",
                legacy_files={
                    "/etc/systemd/zram-generator.conf": stock_zram,
                    "/etc/NetworkManager/conf.d/10-headless-phone.conf": b"[main]\n# custom nm edit\n",
                    "/etc/headless-phone/vendor.conf": b"# custom vendor\n",
                    "/usr/local/lib/headless_sysfs.py": b"old-sysfs",
                    "/usr/local/lib/headless_v4l2.py": b"old-v4l2",
                    "/usr/share/pacman/keyrings/headless-phone.gpg": b"keyring-bytes",
                },
                recorded_overrides={"/etc/headless-phone/vendor.conf": b"original-stock-vendor"},
                exclude_from_manifest=lambda p: p.startswith("/usr/share/pacman/") or p == "/etc/NetworkManager/conf.d/10-headless-phone.conf",
                wants_unit="pacman-repo-sync.service",
            )
            state = seeded["state"]
            ow_file = root / "overwrites.txt"

            # Field devices running v0.7.0/v0.8.0 headless-migrate-pacman invoke --phase pre-migrate --overwrite-file ...
            self.assertEqual(
                mig.main(["--root", str(root), "--phase", "pre-migrate", "--overwrite-file", str(ow_file)]),
                0,
            )
            self.assertTrue((state / "installed-system-manifest.json.pre-pacman").is_file())
            ow_lines = set(ow_file.read_text(encoding="utf-8").splitlines())
            self.assertIn("etc/pacman.d/headless-phone.conf", ow_lines)
            self.assertIn("etc/systemd/zram-generator.conf", ow_lines)
            self.assertIn("etc/NetworkManager/conf.d/10-headless-phone.conf", ow_lines)
            self.assertIn("etc/headless-phone/vendor.conf", ow_lines)
            self.assertIn("usr/share/pacman/keyrings/headless-phone.gpg", ow_lines)
            self.assertTrue((root / "etc/NetworkManager/conf.d/10-headless-phone.conf.headless-pre-pacman").is_file())
            self.assertTrue((root / "etc/headless-phone/vendor.conf.headless-pre-pacman").is_file())
            self.assertTrue((state / "pre-pacman-saved-configs.json").is_file())

            # Unresolved stash file blocks a duplicate pre-migrate cleanly (exit 1).
            self.assertEqual(
                mig.main(["--root", str(root), "--phase", "pre-migrate", "--overwrite-file", str(ow_file)]),
                1,
            )

            # Simulate interrupted removal of live config, then verify --phase rollback-pre-migrate restores it.
            (root / "etc/headless-phone/vendor.conf").unlink()
            self.assertEqual(mig.main(["--root", str(root), "--phase", "rollback-pre-migrate"]), 0)
            self.assertEqual((root / "etc/headless-phone/vendor.conf").read_bytes(), b"# custom vendor\n")
            self.assertEqual(
                (root / "etc/NetworkManager/conf.d/10-headless-phone.conf").read_bytes(),
                b"[main]\n# custom nm edit\n",
            )
            self.assertFalse((root / "etc/headless-phone/vendor.conf.headless-pre-pacman").exists())
            self.assertFalse((state / "pre-pacman-saved-configs.json").exists())

            # Verify postinst-system retires old unmanaged headless_{sysfs,v4l2}.py and creates compat symlinks.
            self.assertEqual(mig.main(["--root", str(root), "--phase", "postinst-system"]), 0)
            for lib_name in ("headless_sysfs.py", "headless_v4l2.py"):
                self.assertEqual(
                    os.readlink(root / "usr/local/lib" / lib_name),
                    f"/usr/lib/headless-phone/{lib_name}",
                )

            # Corrupt recovery manifest fails closed (exit 1) without deleting the manifest.
            (state / "pre-pacman-saved-configs.json").write_text("{corrupt", encoding="utf-8")
            self.assertEqual(mig.main(["--root", str(root), "--phase", "rollback-pre-migrate"]), 1)
            self.assertTrue((state / "pre-pacman-saved-configs.json").is_file())


if __name__ == "__main__":
    unittest.main()
