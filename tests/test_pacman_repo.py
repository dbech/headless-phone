#!/usr/bin/env python3
"""Unit tests for the headless-phone static Pacman repository builder, GPG signing,
pool immutability, rolling-toolchain recipe reuse, Arch overlay config, and pacman-repo-sync."""

from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_pacman_repo():
    mod_path = REPO_ROOT / "pacman" / "build_repo.py"
    spec = importlib.util.spec_from_file_location("pacman_build_repo", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _create_synthetic_arch_pkg(
    dest_dir: pathlib.Path,
    *,
    pkgname: str = "headless-btop",
    pkgver: str = "1.4.8-5",
    arch: str = "aarch64",
    payload: bytes = b"#!/bin/sh\necho ok\n",
    ext: str = ".pkg.tar.zst",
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
        for name, data, mode in (
            (".PKGINFO", pkginfo, 0o644),
            (".MTREE", b"#mtree\n", 0o644),
            ("usr/bin/btop", payload, 0o755),
        ):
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
        proc = subprocess.run([zstd, "-q", "-o", str(dest)], input=tar_buf.getvalue(), check=True)
        assert proc.returncode == 0
    elif ext == ".pkg.tar.gz":
        import gzip

        dest.write_bytes(gzip.compress(tar_buf.getvalue(), mtime=0))
    else:
        raise ValueError(f"unsupported ext: {ext}")
    return dest


def _gen_ephemeral_gpg_key(gpg: str, gnupg_home: pathlib.Path, email: str) -> tuple[str, pathlib.Path]:
    gnupg_home.mkdir(mode=0o700, exist_ok=True)
    batch = (
        "%no-protection\n"
        "Key-Type: RSA\n"
        "Key-Length: 2048\n"
        "Name-Real: headless-phone Pacman Test Key\n"
        f"Name-Email: {email}\n"
        "Expire-Date: 0\n"
        "%commit\n"
    )
    gen = subprocess.run(
        [gpg, "--batch", "--no-tty", "--homedir", str(gnupg_home), "--gen-key"],
        input=batch,
        text=True,
        capture_output=True,
        check=False,
    )
    if gen.returncode != 0:
        raise RuntimeError(f"gpg --gen-key failed: {gen.stderr}")

    lst = subprocess.run(
        [gpg, "--batch", "--no-tty", "--homedir", str(gnupg_home), "--list-secret-keys", "--with-colons"],
        text=True,
        capture_output=True,
        check=True,
    )
    fpr = next(
        cols[9].upper()
        for line in lst.stdout.splitlines()
        if (cols := line.split(":")) and cols[0] == "fpr" and len(cols) > 9
    )
    pub_key = gnupg_home.parent / f"{email.split('@')[0]}.asc"
    exp = subprocess.run(
        [gpg, "--batch", "--no-tty", "--homedir", str(gnupg_home), "--armor", "--export", fpr],
        capture_output=True,
        check=True,
    )
    pub_key.write_bytes(exp.stdout)
    return fpr, pub_key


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
            self.assertIn(("headless-btop", "1.4.8-5", "aarch64"), entries)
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

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        with tempfile.TemporaryDirectory(prefix="pacman-gpg-live-") as td:
            tmp = pathlib.Path(td)
            fpr, pub_key = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg", "pac@example.invalid")
            other_fpr, other_pub = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg_other", "other@example.invalid")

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
        self.assertIn("Server = https://dbech.github.io/headless-phone/pacman/$arch", conf_text)

        trust_text = pac_trust.read_text(encoding="utf-8").strip()
        if shutil.which("gpg") and os.name != "nt":
            fpr, _ = self.mod.validate_and_export_public_key(pac_key)
            self.assertEqual(trust_text, f"{fpr}:4:")
        else:
            self.assertRegex(trust_text, r"^[0-9A-F]{40}:4:$")

    def test_pacman_repo_sync_script_preservation_and_safety(self) -> None:
        bash = shutil.which("bash")
        if not bash or os.name == "nt":
            self.skipTest("POSIX bash required to exercise pacman-repo-sync")

        script = REPO_ROOT / "rootfs/arch/overlay/usr/local/sbin/pacman-repo-sync"
        with tempfile.TemporaryDirectory(prefix="pacman-sync-test-") as td:
            root = pathlib.Path(td) / "root"
            tpl = root / "etc/headless-phone/pacman"
            tpl.mkdir(parents=True)
            (tpl / "headless-phone.conf").write_text("[headless-phone]\nServer = https://v1/$arch\n", encoding="utf-8")
            (tpl / "headless-phone.asc").write_text("KEY-V1\n", encoding="utf-8")
            (tpl / "headless-phone-trusted").write_text("AAAA:4:\n", encoding="utf-8")
            pconf = root / "etc/pacman.conf"
            pconf.write_text("[options]\nArchitecture = auto\n\n[core]\nInclude = /etc/pacman.d/mirrorlist\n", encoding="utf-8")

            def run_sync() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [bash, str(script), "--root", str(root), "--no-keyring"],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            # 1. Fresh install seeds all 3 files + appends Include to pacman.conf once
            r1 = run_sync()
            self.assertEqual(r1.returncode, 0, r1.stderr)
            dst_conf = root / "etc/pacman.d/headless-phone.conf"
            dst_gpg = root / "usr/share/pacman/keyrings/headless-phone.gpg"
            dst_trust = root / "usr/share/pacman/keyrings/headless-phone-trusted"
            state = root / "var/lib/headless-phone/pacman-managed.sha256"
            for p, want in (
                (dst_conf, "[headless-phone]\nServer = https://v1/$arch\n"),
                (dst_gpg, "KEY-V1\n"),
                (dst_trust, "AAAA:4:\n"),
            ):
                self.assertEqual(p.read_text(encoding="utf-8"), want)
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
            self.assertEqual(pconf.read_text(encoding="utf-8").count("Include = /etc/pacman.d/headless-phone.conf"), 1)
            self.assertTrue(state.is_file())

            # 2. Idempotent re-run does not duplicate Include
            r2 = run_sync()
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(pconf.read_text(encoding="utf-8").count("Include = /etc/pacman.d/headless-phone.conf"), 1)

            # 3. Managed template update updates unmodified target
            (tpl / "headless-phone.conf").write_text("[headless-phone]\nServer = https://v2/$arch\n", encoding="utf-8")
            r3 = run_sync()
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("https://v2/", dst_conf.read_text(encoding="utf-8"))

            # 4. User-modified drop-in is preserved across template updates
            dst_conf.write_text("[headless-phone]\nServer = https://custom/$arch\n", encoding="utf-8")
            (tpl / "headless-phone.conf").write_text("[headless-phone]\nServer = https://v3/$arch\n", encoding="utf-8")
            r4 = run_sync()
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertIn("https://custom/", dst_conf.read_text(encoding="utf-8"))

            # 5. User removal of Include from /etc/pacman.conf is preserved (not re-added!)
            pconf.write_text("[options]\nArchitecture = auto\n", encoding="utf-8")
            r5 = run_sync()
            self.assertEqual(r5.returncode, 0, r5.stderr)
            self.assertNotIn("headless-phone", pconf.read_text(encoding="utf-8"))

            # 6. Opt-out marker disables sync cleanly
            (tpl / "disabled").write_text("", encoding="utf-8")
            dst_gpg.unlink()
            r6 = run_sync()
            self.assertEqual(r6.returncode, 0, r6.stderr)
            self.assertFalse(dst_gpg.exists())
            (tpl / "disabled").unlink()

            # 7. Symlink escape on destination or /etc/pacman.conf MUST fail closed
            outside = pathlib.Path(td) / "outside.txt"
            outside.write_text("DO-NOT-CLOBBER\n", encoding="utf-8")
            dst_conf.unlink()
            os.symlink(outside, dst_conf)
            r7 = run_sync()
            self.assertNotEqual(r7.returncode, 0)
            self.assertEqual(outside.read_text(encoding="utf-8"), "DO-NOT-CLOBBER\n")
            dst_conf.unlink()

            pconf.unlink()
            os.symlink(outside, pconf)
            r7b = run_sync()
            self.assertNotEqual(r7b.returncode, 0)
            self.assertEqual(outside.read_text(encoding="utf-8"), "DO-NOT-CLOBBER\n")
            pconf.unlink()
            pconf.write_text("[options]\n", encoding="utf-8")

            # 8. Directory at destination MUST be refused
            if dst_conf.exists():
                dst_conf.unlink()
            dst_conf.mkdir()
            r8 = run_sync()
            self.assertNotEqual(r8.returncode, 0)
            self.assertEqual(list(dst_conf.iterdir()), [])
            dst_conf.rmdir()

            # 9. Directory at state path MUST be refused
            state.unlink()
            state.mkdir()
            r9 = run_sync()
            self.assertNotEqual(r9.returncode, 0)
            self.assertEqual(list(state.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
