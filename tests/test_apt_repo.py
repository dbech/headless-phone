#!/usr/bin/env python3
"""Unit tests for the headless-phone static APT repository builder, GPG signing,
pool immutability, overlay APT configuration templates, and apt-repo-sync."""

from __future__ import annotations

import functools
import gzip
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import lzma
import os
import pathlib
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_build_repo():
    mod_path = REPO_ROOT / "apt" / "build_repo.py"
    spec = importlib.util.spec_from_file_location("apt_build_repo", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_ar_member(name: str, payload: bytes) -> bytes:
    header = (
        f"{name:<16}"
        f"{'0':<12}"
        f"{'0':<6}"
        f"{'0':<6}"
        f"{'100644':<8}"
        f"{len(payload):<10}"
        "`\n"
    ).encode("ascii")
    pad = b"\n" if (len(payload) % 2) else b""
    return header + payload + pad


def _create_synthetic_deb(
    dest: pathlib.Path,
    *,
    package: str,
    version: str,
    arch: str = "arm64",
    payload: bytes = b"#!/bin/sh\necho ok\n",
) -> pathlib.Path:
    """Create a valid Debian .deb archive (works with both dpkg-deb and pure-Python parser)."""
    control = (
        f"Package: {package}\n"
        f"Source: {package}\n"
        f"Version: {version}\n"
        f"Architecture: {arch}\n"
        "Maintainer: headless-phone <apt@headless-phone.funnyhat.club>\n"
        "Installed-Size: 42\n"
        "Depends: libc6 (>= 2.38)\n"
        "Section: utils\n"
        "Priority: optional\n"
        "Description: Synthetic test package\n"
        " Used for unit testing apt/build_repo.py.\n"
    ).encode("utf-8")

    ctrl_buf = io.BytesIO()
    with tarfile.open(fileobj=ctrl_buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo(name="./control")
        ti.size = len(control)
        ti.mode = 0o644
        tf.addfile(ti, io.BytesIO(control))

    data_buf = io.BytesIO()
    with tarfile.open(fileobj=data_buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo(name="./usr/bin/dummy")
        ti.size = len(payload)
        ti.mode = 0o755
        tf.addfile(ti, io.BytesIO(payload))

    ar_bytes = (
        b"!<arch>\n"
        + _make_ar_member("debian-binary", b"2.0\n")
        + _make_ar_member("control.tar.gz", ctrl_buf.getvalue())
        + _make_ar_member("data.tar.gz", data_buf.getvalue())
    )
    dest.write_bytes(ar_bytes)
    return dest


_CACHED_GPG_KEYS: dict[tuple[str, str], tuple[str, pathlib.Path, bytes]] = {}
_GPG_CACHE_DIR: pathlib.Path | None = None


def _kill_gpg_agent(homedir: pathlib.Path) -> None:
    gpgconf = shutil.which("gpgconf")
    if gpgconf and homedir.is_dir():
        subprocess.run([gpgconf, "--homedir", str(homedir), "--kill", "all"], capture_output=True, check=False)


def _cleanup_gpg_cache() -> None:
    global _GPG_CACHE_DIR
    for _fpr, seed_home, _pub in list(_CACHED_GPG_KEYS.values()):
        _kill_gpg_agent(seed_home)
    _CACHED_GPG_KEYS.clear()
    if _GPG_CACHE_DIR is not None:
        shutil.rmtree(_GPG_CACHE_DIR, ignore_errors=True)
        _GPG_CACHE_DIR = None


def _gen_ephemeral_gpg_key(
    gpg: str,
    gnupg_home: pathlib.Path,
    email: str,
    *,
    slot: str | None = None,
) -> tuple[str, pathlib.Path]:
    global _GPG_CACHE_DIR
    cache_slot = slot if slot is not None else email
    cache_key = (gpg, cache_slot)
    if cache_key not in _CACHED_GPG_KEYS:
        if _GPG_CACHE_DIR is None:
            _GPG_CACHE_DIR = pathlib.Path(tempfile.mkdtemp(prefix="apt-test-gpg-cache-"))
            os.chmod(_GPG_CACHE_DIR, 0o700)
            unittest.addModuleCleanup(_cleanup_gpg_cache)
        seed_dir_name = hashlib.sha256(cache_slot.encode("utf-8")).hexdigest()[:16]
        seed_home = _GPG_CACHE_DIR / seed_dir_name
        seed_home.mkdir(mode=0o700, exist_ok=True)
        os.chmod(seed_home, 0o700)
        batch = (
            "%no-protection\n"
            "Key-Type: RSA\n"
            "Key-Length: 2048\n"
            "Key-Usage: sign\n"
            "Name-Real: headless-phone Test Key\n"
            f"Name-Email: {email}\n"
            "Expire-Date: 0\n"
            "%commit\n"
        )
        gen = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", str(seed_home), "--gen-key"],
            input=batch,
            text=True,
            capture_output=True,
            check=False,
        )
        if gen.returncode != 0:
            raise RuntimeError(f"gpg --gen-key failed: {gen.stderr}")

        lst = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", str(seed_home), "--list-secret-keys", "--with-colons"],
            text=True,
            capture_output=True,
            check=True,
        )
        fpr = ""
        for line in lst.stdout.splitlines():
            cols = line.split(":")
            if cols and cols[0] == "fpr" and len(cols) > 9:
                fpr = cols[9].upper()
                break
        if not fpr:
            raise RuntimeError("failed to extract generated GPG key fingerprint")

        exp = subprocess.run(
            [gpg, "--batch", "--no-tty", "--homedir", str(seed_home), "--armor", "--export", fpr],
            capture_output=True,
            check=True,
        )
        _kill_gpg_agent(seed_home)
        _CACHED_GPG_KEYS[cache_key] = (fpr, seed_home, exp.stdout)

    fpr, seed_home, pub_bytes = _CACHED_GPG_KEYS[cache_key]
    if gnupg_home.exists():
        shutil.rmtree(gnupg_home)
    shutil.copytree(seed_home, gnupg_home, ignore=shutil.ignore_patterns("S.*"))
    os.chmod(gnupg_home, 0o700)
    pub_key = gnupg_home.parent / f"{email.split('@')[0]}.asc"
    pub_key.write_bytes(pub_bytes)
    return fpr, pub_key


class TestAptRepoBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_build_repo()

    def test_pool_prefix_and_control_parsing(self) -> None:
        self.assertEqual(self.mod.pool_prefix("btop"), "b")
        self.assertEqual(self.mod.pool_prefix("libfoo"), "libf")
        self.assertEqual(self.mod.pool_prefix("lib"), "l")

        fields = self.mod.parse_control_fields(
            "Package: btop\nVersion: 1.4.8-1+headless1\nDescription: line 1\n line 2\n"
        )
        self.assertEqual(fields["Package"], "btop")
        self.assertEqual(fields["Version"], "1.4.8-1+headless1")
        self.assertIn("line 2", fields["Description"])

    def test_build_unsigned_repo_layout_by_hash_and_valid_until(self) -> None:
        with tempfile.TemporaryDirectory(prefix="apt-repo-test-") as td:
            tmp = pathlib.Path(td)
            deb = _create_synthetic_deb(
                tmp / "btop_1.4.8-1+headless1_arm64.deb",
                package="btop",
                version="1.4.8-1+headless1",
            )
            out = tmp / "repo"

            res = self.mod.build_repo(
                deb_paths=[deb],
                output_dir=out,
                suite="trixie",
                component="main",
                origin="headless-phone",
                label="headless-phone",
                sign=False,
                date_str="Sat, 05 Dec 2026 09:00:00 UTC",
                valid_until_str="Fri, 05 Mar 2027 09:00:00 UTC",
            )

            self.assertEqual(res["package_count"], 1)
            self.assertEqual(res["architectures"], ["arm64"])
            self.assertFalse(res["signed"])

            pooled = out / "pool/main/b/btop/btop_1.4.8-1+headless1_arm64.deb"
            self.assertTrue(pooled.is_file())
            self.assertEqual(pooled.read_bytes(), deb.read_bytes())

            bin_dir = out / "dists/trixie/main/binary-arm64"
            pkgs_path = bin_dir / "Packages"
            pkgs_gz = bin_dir / "Packages.gz"
            pkgs_xz = bin_dir / "Packages.xz"
            comp_rel = bin_dir / "Release"
            rel_path = out / "dists/trixie/Release"
            idx_html = out / "index.html"

            for p in (pkgs_path, pkgs_gz, pkgs_xz, comp_rel, rel_path, idx_html):
                self.assertTrue(p.is_file(), f"missing expected output {p}")

            pkgs_bytes = pkgs_path.read_bytes()
            self.assertEqual(gzip.decompress(pkgs_gz.read_bytes()), pkgs_bytes)
            self.assertEqual(lzma.decompress(pkgs_xz.read_bytes()), pkgs_bytes)

            # Verify Acquire-By-Hash files exist for every index file
            for idx_file in (pkgs_path, pkgs_gz, pkgs_xz, comp_rel):
                raw = idx_file.read_bytes()
                sha256_path = bin_dir / "by-hash/SHA256" / hashlib.sha256(raw).hexdigest()
                sha512_path = bin_dir / "by-hash/SHA512" / hashlib.sha512(raw).hexdigest()
                self.assertTrue(sha256_path.is_file(), f"missing by-hash SHA256 for {idx_file.name}")
                self.assertTrue(sha512_path.is_file(), f"missing by-hash SHA512 for {idx_file.name}")
                self.assertEqual(sha256_path.read_bytes(), raw)
                self.assertEqual(sha512_path.read_bytes(), raw)

            pkgs_text = pkgs_bytes.decode("utf-8")
            self.assertIn("Package: btop\n", pkgs_text)
            self.assertIn("Version: 1.4.8-1+headless1\n", pkgs_text)
            self.assertIn("Filename: pool/main/b/btop/btop_1.4.8-1+headless1_arm64.deb\n", pkgs_text)
            self.assertIn(f"SHA256: {hashlib.sha256(deb.read_bytes()).hexdigest()}\n", pkgs_text)

            rel_text = rel_path.read_text(encoding="utf-8")
            self.assertIn("Origin: headless-phone\n", rel_text)
            self.assertIn("Suite: trixie\n", rel_text)
            self.assertIn("Codename: trixie\n", rel_text)
            self.assertIn("Valid-Until: Fri, 05 Mar 2027 09:00:00 UTC\n", rel_text)
            self.assertIn("Acquire-By-Hash: yes\n", rel_text)
            self.assertIn("Architectures: arm64\n", rel_text)
            self.assertIn(hashlib.sha256(pkgs_bytes).hexdigest(), rel_text)
            self.assertIn(hashlib.sha256(pkgs_gz.read_bytes()).hexdigest(), rel_text)

            html_text = idx_html.read_text(encoding="utf-8")
            self.assertIn("btop_1.4.8-1+headless1_arm64.deb", html_text)
            self.assertIn("Package: btop\n", html_text)
            self.assertNotIn("Package: *\n", html_text)

    def test_duplicate_package_coordinates_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="apt-repo-dup-") as td:
            tmp = pathlib.Path(td)
            deb1 = _create_synthetic_deb(tmp / "a.deb", package="btop", version="1.4.8-1+headless1")
            deb2 = _create_synthetic_deb(tmp / "b.deb", package="btop", version="1.4.8-1+headless1")
            with self.assertRaises(ValueError):
                self.mod.build_repo(deb_paths=[deb1, deb2], output_dir=tmp / "repo", sign=False)

    def test_signed_build_requires_public_key(self) -> None:
        with tempfile.TemporaryDirectory(prefix="apt-repo-nopub-") as td:
            tmp = pathlib.Path(td)
            deb = _create_synthetic_deb(tmp / "btop.deb", package="btop", version="1.4.8-1+headless1")
            with self.assertRaises(ValueError):
                self.mod.build_repo(deb_paths=[deb], output_dir=tmp / "repo", sign=True, public_key=None)

    def test_pool_immutability_enforced(self) -> None:
        with tempfile.TemporaryDirectory(prefix="apt-repo-immut-") as td:
            tmp = pathlib.Path(td)
            deb_v1 = _create_synthetic_deb(
                tmp / "v1.deb",
                package="btop",
                version="1.4.8-1+headless1",
                payload=b"#!/bin/sh\necho v1\n",
            )
            out1 = tmp / "repo1"
            self.mod.build_repo(deb_paths=[deb_v1], output_dir=out1, sign=False)
            live_pkgs = out1 / "dists/trixie/main/binary-arm64/Packages"

            # Rebuilding identical bytes under same version succeeds
            out_same = tmp / "repo_same"
            self.mod.build_repo(
                deb_paths=[deb_v1],
                output_dir=out_same,
                existing_packages_files=[live_pkgs],
                sign=False,
            )

            # Rebuilding DIFFERENT bytes under same version MUST fail
            deb_v1_mutated = _create_synthetic_deb(
                tmp / "v1_mutated.deb",
                package="btop",
                version="1.4.8-1+headless1",
                payload=b"#!/bin/sh\necho mutated\n",
            )
            with self.assertRaises(RuntimeError) as cm:
                self.mod.build_repo(
                    deb_paths=[deb_v1_mutated],
                    output_dir=tmp / "repo_bad",
                    existing_packages_files=[live_pkgs],
                    sign=False,
                )
            self.assertIn("Bump the package Debian version", str(cm.exception))

            # Bumping Debian revision (+headless2) succeeds
            deb_v2 = _create_synthetic_deb(
                tmp / "v2.deb",
                package="btop",
                version="1.4.8-1+headless2",
                payload=b"#!/bin/sh\necho v2\n",
            )
            out_v2 = tmp / "repo_v2"
            res_v2 = self.mod.build_repo(
                deb_paths=[deb_v2],
                output_dir=out_v2,
                existing_packages_files=[live_pkgs],
                sign=False,
            )
            self.assertEqual(res_v2["package_count"], 1)

    def test_parse_packages_fails_closed_on_malformed_or_empty_input(self) -> None:
        for bad in (
            "",
            "   \n\n  ",
            "<html><body>502 Bad Gateway</body></html>\n",
            "Package: btop\nVersion: 1.0\nArchitecture: arm64\nFilename: pool/main/b/btop/btop_1.0_arm64.deb\n",
            "Package: btop\nVersion: 1.0\nArchitecture: arm64\nFilename: pool/main/b/btop/btop_1.0_arm64.deb\nSHA256: nothex\n",
            f"Package: btop\nVersion: 1.0\nArchitecture: arm64\nFilename: ../etc/passwd\nSHA256: {'a' * 64}\n",
            f"Package: btop\nVersion: 1.0\nArchitecture: arm64\nFilename: other/foo.deb\nSHA256: {'a' * 64}\n",
        ):
            with self.assertRaises(ValueError, msg=f"expected failure for {bad!r}"):
                self.mod.parse_packages_index(bad)

    def test_carry_forward_preserves_pool_debs_and_two_prior_by_hash_generations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="apt-repo-cf-") as td:
            tmp = pathlib.Path(td)
            pkgs_sha_by_ver: dict[str, str] = {}
            prev_repo: pathlib.Path | None = None

            for n in (1, 2, 3, 4):
                ver = f"1.4.8-1+headless{n}"
                deb = _create_synthetic_deb(
                    tmp / f"btop_{ver}_arm64.deb",
                    package="btop",
                    version=ver,
                    payload=f"#!/bin/sh\necho v{n}\n".encode("utf-8"),
                )
                out = tmp / f"repo_v{n}"
                kwargs: dict[str, object] = {
                    "deb_paths": [deb],
                    "output_dir": out,
                    "sign": False,
                    "retain_by_hash_generations": 2,
                }
                if prev_repo is not None:
                    kwargs["carry_forward_dir"] = prev_repo
                    kwargs["existing_packages_files"] = [prev_repo / "dists/trixie/main/binary-arm64/Packages"]
                self.mod.build_repo(**kwargs)  # type: ignore[arg-type]
                pkgs_bytes = (out / "dists/trixie/main/binary-arm64/Packages").read_bytes()
                pkgs_sha_by_ver[ver] = hashlib.sha256(pkgs_bytes).hexdigest()
                prev_repo = out

            assert prev_repo is not None
            # All 4 published .deb files must remain present in pool/ and Packages
            for n in (1, 2, 3, 4):
                ver = f"1.4.8-1+headless{n}"
                self.assertTrue((prev_repo / f"pool/main/b/btop/btop_{ver}_arm64.deb").is_file())
            final_pkgs = (prev_repo / "dists/trixie/main/binary-arm64/Packages").read_text(encoding="utf-8")
            for n in (1, 2, 3, 4):
                self.assertIn(f"Version: 1.4.8-1+headless{n}\n", final_pkgs)

            # Current (v4) + 2 prior generations (v3, v2) must remain in by-hash/SHA256; v1 pruned
            by_hash_256 = prev_repo / "dists/trixie/main/binary-arm64/by-hash/SHA256"
            self.assertTrue((by_hash_256 / pkgs_sha_by_ver["1.4.8-1+headless4"]).is_file())
            self.assertTrue((by_hash_256 / pkgs_sha_by_ver["1.4.8-1+headless3"]).is_file())
            self.assertTrue((by_hash_256 / pkgs_sha_by_ver["1.4.8-1+headless2"]).is_file())
            self.assertFalse((by_hash_256 / pkgs_sha_by_ver["1.4.8-1+headless1"]).exists())

            hist = json.loads((prev_repo / "dists/trixie/main/binary-arm64/by-hash-generations.json").read_text(encoding="utf-8"))
            self.assertEqual(len(hist["generations"]), 3)

    def test_fetch_verified_live_repo_and_signature_renewal_fail_closed(self) -> None:
        gpg = shutil.which("gpg")
        if not gpg or os.name == "nt":
            self.skipTest("POSIX gpg required for live-fetch authentication test")

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        with tempfile.TemporaryDirectory(prefix="apt-live-sync-") as td:
            tmp = pathlib.Path(td)
            fpr, pub_key = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg", "live@example.invalid", slot="primary")
            other_fpr, other_pub = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg_other", "other2@example.invalid", slot="other")

            deb_v1 = _create_synthetic_deb(
                tmp / "v1.deb", package="btop", version="1.4.8-1+headless1", payload=b"#!/bin/sh\necho v1\n"
            )
            repo_v1 = tmp / "serve_v1"
            self.mod.build_repo(
                deb_paths=[deb_v1],
                output_dir=repo_v1,
                public_key=pub_key,
                gpg_key_id=fpr,
                gpg_homedir=tmp / "gnupg",
                sign=True,
            )

            handler = functools.partial(QuietHandler, directory=str(repo_v1))
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                snap1 = tmp / "snap1"
                info1 = self.mod.fetch_verified_live_repo(
                    repo_url=base_url,
                    public_key=pub_key,
                    dest_dir=snap1,
                    require_unexpired=True,
                )
                self.assertEqual(info1["key_fingerprint"], fpr)
                self.assertEqual(len(info1["debs"]), 1)

                # Wrong key MUST fail closed
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(
                        repo_url=base_url,
                        public_key=other_pub,
                        dest_dir=tmp / "snap_wrong_key",
                    )

                # Pure signature renewal from verified live .debs (no rebuild!) preserves exact bytes
                renewed = tmp / "renewed"
                self.mod.build_repo(
                    deb_paths=sorted((snap1 / "debs").glob("*.deb")),
                    output_dir=renewed,
                    public_key=pub_key,
                    gpg_key_id=fpr,
                    gpg_homedir=tmp / "gnupg",
                    carry_forward_dir=snap1,
                    existing_packages_files=[snap1 / "dists/trixie/main/binary-arm64/Packages"],
                    sign=True,
                )
                self.assertEqual(
                    (renewed / "pool/main/b/btop/btop_1.4.8-1+headless1_arm64.deb").read_bytes(),
                    deb_v1.read_bytes(),
                )

                # Tampering with served .deb bytes MUST fail closed
                pooled_v1 = repo_v1 / "pool/main/b/btop/btop_1.4.8-1+headless1_arm64.deb"
                orig_bytes = pooled_v1.read_bytes()
                pooled_v1.write_bytes(orig_bytes + b"X")
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(
                        repo_url=base_url,
                        public_key=pub_key,
                        dest_dir=tmp / "snap_bad_deb",
                    )
                pooled_v1.write_bytes(orig_bytes)

                # Tampering with served Packages MUST fail closed against signed InRelease
                pkgs_v1 = repo_v1 / "dists/trixie/main/binary-arm64/Packages"
                pkgs_v1.write_bytes(pkgs_v1.read_bytes() + b"\n")
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(
                        repo_url=base_url,
                        public_key=pub_key,
                        dest_dir=tmp / "snap_bad_pkgs",
                    )

                # 404 on missing suite MUST fail closed
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(
                        repo_url=base_url,
                        public_key=pub_key,
                        dest_dir=tmp / "snap_404",
                        suite="nonexistent",
                    )
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

            # Expired Valid-Until MUST fail closed when require_unexpired=True
            repo_exp = tmp / "serve_expired"
            self.mod.build_repo(
                deb_paths=[deb_v1],
                output_dir=repo_exp,
                public_key=pub_key,
                gpg_key_id=fpr,
                gpg_homedir=tmp / "gnupg",
                valid_until_str="Thu, 01 Jan 2020 00:00:00 UTC",
                sign=True,
            )
            handler_exp = functools.partial(QuietHandler, directory=str(repo_exp))
            srv_exp = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_exp)
            t_exp = threading.Thread(target=srv_exp.serve_forever, daemon=True)
            t_exp.start()
            try:
                with self.assertRaises(RuntimeError):
                    self.mod.fetch_verified_live_repo(
                        repo_url=f"http://127.0.0.1:{srv_exp.server_address[1]}",
                        public_key=pub_key,
                        dest_dir=tmp / "snap_exp",
                        require_unexpired=True,
                    )
            finally:
                srv_exp.shutdown()
                srv_exp.server_close()
                t_exp.join(timeout=2)

    def test_gpg_sign_verify_and_secret_key_rejection(self) -> None:
        gpg = shutil.which("gpg")
        if not gpg or os.name == "nt":
            self.skipTest("POSIX gpg required for signing roundtrip test")

        with tempfile.TemporaryDirectory(prefix="apt-repo-gpg-") as td:
            tmp = pathlib.Path(td)
            fpr, pub_key = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg", "test@example.invalid", slot="primary")
            other_fpr, other_pub = _gen_ephemeral_gpg_key(gpg, tmp / "gnupg_other", "other@example.invalid", slot="other")

            # Export armored AND binary secret keys and verify validate_and_export_public_key rejects both!
            sec_armored = tmp / "secret.asc"
            exp_sec_a = subprocess.run(
                [gpg, "--batch", "--no-tty", "--homedir", str(tmp / "gnupg"), "--armor", "--export-secret-keys", fpr],
                capture_output=True,
                check=True,
            )
            sec_armored.write_bytes(exp_sec_a.stdout)
            with self.assertRaises(ValueError):
                self.mod.validate_and_export_public_key(sec_armored)

            sec_binary = tmp / "secret.gpg"
            exp_sec_b = subprocess.run(
                [gpg, "--batch", "--no-tty", "--homedir", str(tmp / "gnupg"), "--export-secret-keys", fpr],
                capture_output=True,
                check=True,
            )
            sec_binary.write_bytes(exp_sec_b.stdout)
            with self.assertRaises(ValueError):
                self.mod.validate_and_export_public_key(sec_binary)

            # Wrong expected_fpr rejected
            with self.assertRaises(ValueError):
                self.mod.validate_and_export_public_key(pub_key, expected_fpr=other_fpr)

            deb = _create_synthetic_deb(
                tmp / "btop_1.4.8-1+headless1_arm64.deb",
                package="btop",
                version="1.4.8-1+headless1",
            )
            out = tmp / "repo"
            res = self.mod.build_repo(
                deb_paths=[deb],
                output_dir=out,
                public_key=pub_key,
                gpg_key_id=fpr,
                gpg_homedir=tmp / "gnupg",
                sign=True,
            )
            self.assertTrue(res["signed"])
            self.assertEqual(res["key_fingerprint"], fpr)
            published_key = out / "headless-phone.asc"
            self.assertTrue(published_key.is_file())
            self.assertNotIn("PRIVATE KEY", published_key.read_text(encoding="utf-8"))
            self.assertTrue((out / "dists/trixie/Release.gpg").is_file())
            self.assertTrue((out / "dists/trixie/InRelease").is_file())

            # Verifying against a different key or wrong expected fingerprint MUST fail
            rel_path = out / "dists/trixie/Release"
            with self.assertRaises(RuntimeError):
                self.mod.verify_signatures(
                    rel_path,
                    out / "dists/trixie/Release.gpg",
                    out / "dists/trixie/InRelease",
                    other_pub.read_bytes(),
                    expected_fpr=other_fpr,
                )
            with self.assertRaises(RuntimeError):
                self.mod.verify_signatures(
                    rel_path,
                    out / "dists/trixie/Release.gpg",
                    out / "dists/trixie/InRelease",
                    pub_key.read_bytes(),
                    expected_fpr=other_fpr,
                )

            # Tampering with Release must fail verification
            rel_path.write_text(rel_path.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                self.mod.verify_signatures(
                    rel_path,
                    out / "dists/trixie/Release.gpg",
                    out / "dists/trixie/InRelease",
                    pub_key.read_bytes(),
                    expected_fpr=fpr,
                )

    def test_overlay_apt_config_files_present_and_consistent(self) -> None:
        # Must NOT place raw files under rootfs/overlay/etc/apt (preserves OTA allowlist compat)
        self.assertFalse(
            (REPO_ROOT / "rootfs/overlay/etc/apt").exists(),
            "rootfs/overlay/etc/apt must not exist; stage templates under /etc/headless-phone/apt/",
        )

        sources = REPO_ROOT / "rootfs/overlay/etc/headless-phone/apt/headless-phone.sources"
        prefs = REPO_ROOT / "rootfs/overlay/etc/headless-phone/apt/90-headless-phone"
        keyring = REPO_ROOT / "rootfs/overlay/etc/headless-phone/apt/headless-phone.asc"
        installer = REPO_ROOT / "rootfs/overlay/usr/local/sbin/apt-repo-sync"
        unit = REPO_ROOT / "rootfs/overlay/etc/systemd/system/apt-repo-sync.service"

        for p in (sources, prefs, keyring, installer, unit):
            self.assertTrue(p.is_file(), f"missing expected file {p}")

        src_text = sources.read_text(encoding="utf-8")
        self.assertIn("Types: deb", src_text)
        self.assertIn("URIs: https://repo.headless-phone.funnyhat.club/apt", src_text)
        self.assertIn("Suites: trixie", src_text)
        self.assertIn("Components: main", src_text)
        self.assertIn("Architectures: arm64", src_text)
        self.assertIn("Signed-By: /etc/apt/keyrings/headless-phone.asc", src_text)

        pref_text = prefs.read_text(encoding="utf-8")
        self.assertIn("Package: btop", pref_text)
        self.assertNotIn("Package: *", pref_text)
        self.assertIn("Pin: release o=headless-phone", pref_text)
        self.assertIn("Pin-Priority: 900", pref_text)

        key_text = keyring.read_text(encoding="utf-8")
        self.assertIn("-----BEGIN PGP PUBLIC KEY BLOCK-----", key_text)
        self.assertIn("-----END PGP PUBLIC KEY BLOCK-----", key_text)
        self.assertNotIn("PRIVATE KEY", key_text)
        self.assertNotIn("SECRET KEY", key_text)

        unit_text = unit.read_text(encoding="utf-8")
        self.assertIn("ExecStart=/usr/local/sbin/apt-repo-sync", unit_text)
        self.assertIn("RemainAfterExit=yes", unit_text)

    def test_apt_repo_sync_script_preservation_and_safety(self) -> None:
        bash = shutil.which("bash")
        if not bash or os.name == "nt":
            self.skipTest("POSIX bash required to exercise apt-repo-sync")

        script = REPO_ROOT / "rootfs/overlay/usr/local/sbin/apt-repo-sync"
        with tempfile.TemporaryDirectory(prefix="apt-sync-test-") as td:
            root = pathlib.Path(td) / "root"
            tpl = root / "etc/headless-phone/apt"
            tpl.mkdir(parents=True)
            (tpl / "headless-phone.asc").write_text("KEY-V1\n", encoding="utf-8")
            (tpl / "headless-phone.sources").write_text("SOURCES-V1\n", encoding="utf-8")
            (tpl / "90-headless-phone").write_text("PIN-V1\n", encoding="utf-8")

            def run_sync() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [bash, str(script), "--root", str(root)],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            # 1. Fresh install seeds all 3 files (0644) + state sha256 file
            r1 = run_sync()
            self.assertEqual(r1.returncode, 0, r1.stderr)
            dst_asc = root / "etc/apt/keyrings/headless-phone.asc"
            dst_src = root / "etc/apt/sources.list.d/headless-phone.sources"
            dst_pin = root / "etc/apt/preferences.d/90-headless-phone"
            state = root / "var/lib/headless-phone/apt-managed.sha256"
            for p, want in ((dst_asc, "KEY-V1\n"), (dst_src, "SOURCES-V1\n"), (dst_pin, "PIN-V1\n")):
                self.assertEqual(p.read_text(encoding="utf-8"), want)
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
            self.assertTrue(state.is_file())

            # 2. Idempotent re-run
            r2 = run_sync()
            self.assertEqual(r2.returncode, 0, r2.stderr)

            # 3. Managed template update updates unmodified target
            (tpl / "90-headless-phone").write_text("PIN-V2\n", encoding="utf-8")
            r3 = run_sync()
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertEqual(dst_pin.read_text(encoding="utf-8"), "PIN-V2\n")

            # 4. User-modified file is preserved across future template updates
            dst_pin.write_text("USER-CUSTOM-PIN\n", encoding="utf-8")
            (tpl / "90-headless-phone").write_text("PIN-V3\n", encoding="utf-8")
            r4 = run_sync()
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertEqual(dst_pin.read_text(encoding="utf-8"), "USER-CUSTOM-PIN\n")

            # 5. Pre-existing unmanaged file (without prior state) is preserved
            state.unlink()
            dst_src.write_text("PREEXISTING-USER-SOURCES\n", encoding="utf-8")
            r5 = run_sync()
            self.assertEqual(r5.returncode, 0, r5.stderr)
            self.assertEqual(dst_src.read_text(encoding="utf-8"), "PREEXISTING-USER-SOURCES\n")

            # 6. Opt-out marker disables sync cleanly
            (tpl / "disabled").write_text("", encoding="utf-8")
            dst_asc.unlink()
            r6 = run_sync()
            self.assertEqual(r6.returncode, 0, r6.stderr)
            self.assertFalse(dst_asc.exists())
            (tpl / "disabled").unlink()

            # 7. Symlink-escape at destination MUST be refused without clobbering target
            outside = pathlib.Path(td) / "outside.txt"
            outside.write_text("DO-NOT-CLOBBER\n", encoding="utf-8")
            dst_pin.unlink()
            os.symlink(outside, dst_pin)
            r7 = run_sync()
            self.assertNotEqual(r7.returncode, 0)
            self.assertEqual(outside.read_text(encoding="utf-8"), "DO-NOT-CLOBBER\n")
            dst_pin.unlink()

            # 8. Existing directory at destination MUST be refused (never mv temp file inside it!)
            dst_asc.unlink()
            dst_asc.mkdir()
            r8 = run_sync()
            self.assertNotEqual(r8.returncode, 0)
            self.assertEqual(list(dst_asc.iterdir()), [])
            dst_asc.rmdir()

            # 9. Existing directory at state file MUST be refused
            if state.exists():
                state.unlink()
            state.mkdir()
            r9 = run_sync()
            self.assertNotEqual(r9.returncode, 0)
            self.assertEqual(list(state.iterdir()), [])

    def test_kernel_version_pruning_and_deb_version_ordering(self) -> None:
        mod = _load_build_repo()
        # Verify exact Debian Policy §5.6.12 ordering including `~` pre-releases
        self.assertLess(mod.compare_deb_versions("0.7.0~git20261226.abc", "0.7.0"), 0)
        self.assertLess(mod.compare_deb_versions("0.7.0", "0.7.0-2"), 0)
        self.assertLess(mod.compare_deb_versions("0.7.0", "0.7.1~git20261227.def"), 0)
        self.assertEqual(mod.compare_deb_versions("1:1.0-1", "1:1.0-1"), 0)
        self.assertGreater(mod.compare_deb_versions("1:0.1", "9.9"), 0)

        with tempfile.TemporaryDirectory(prefix="apt-prune-test-") as td:
            base = pathlib.Path(td)
            carry = base / "carry" / "debs"
            carry.mkdir(parents=True)
            inp = base / "in"
            inp.mkdir()
            out = base / "out"

            # 4 older carried-forward kernel versions + 1 btop package
            for ver in ("0.6.0", "0.7.0~git1", "0.7.0", "0.8.0~git1"):
                _create_synthetic_deb(carry / f"headless-phone-kernel-raven_{ver}_arm64.deb", package="headless-phone-kernel-raven", version=ver, payload=ver.encode())
            _create_synthetic_deb(carry / "btop_1.4.8-1+headless5_arm64.deb", package="btop", version="1.4.8-1+headless5", payload=b"btop")
            # Newest input kernel version
            new_deb = _create_synthetic_deb(inp / "headless-phone-kernel-raven_0.8.0_arm64.deb", package="headless-phone-kernel-raven", version="0.8.0", payload=b"0.8.0")

            res = mod.build_repo(
                deb_paths=[new_deb],
                output_dir=out,
                carry_forward_dir=base / "carry",
                max_kernel_versions=2,
                sign=False,
            )
            kept_kvers = sorted(p["version"] for p in res["packages"] if p["package"] == "headless-phone-kernel-raven")
            self.assertEqual(kept_kvers, ["0.8.0", "0.8.0~git1"])
            # Non-kernel packages are never pruned by max_kernel_versions
            self.assertTrue(any(p["package"] == "btop" for p in res["packages"]))
            self.assertEqual(len(res["pruned_kernels"]), 3)

    def test_r2_publisher_three_phase_ordering_idempotency_and_prune(self) -> None:
        pub_spec = importlib.util.spec_from_file_location("apt_publish_r2", REPO_ROOT / "apt" / "publish_r2.py")
        assert pub_spec and pub_spec.loader
        pub = importlib.util.module_from_spec(pub_spec)
        pub_spec.loader.exec_module(pub)

        usage_spec = importlib.util.spec_from_file_location("apt_repo_usage", REPO_ROOT / "apt" / "repo_usage.py")
        assert usage_spec and usage_spec.loader
        usage = importlib.util.module_from_spec(usage_spec)
        usage_spec.loader.exec_module(usage)
        queries = usage.build_queries("headless_phone_repo_usage", 30)
        self.assertIn("by_package", queries)
        with self.assertRaises(ValueError):
            usage.build_queries("bad; DROP TABLE x", 30)

        # Mock S3/R2 server recording every PUT/DELETE in exact arrival order.
        store: dict[str, tuple[bytes, str]] = {}
        ops: list[tuple[str, str, str]] = []

        class MockR2Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args) -> None:
                pass

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("AWS4-HMAC-SHA256 "):
                    self.send_response(403)
                    self.end_headers()
                    return
                items_xml = "".join(
                    f"<Contents><Key>{k}</Key><ETag>\"{hashlib.md5(v[0]).hexdigest()}\"</ETag></Contents>"
                    for k, v in sorted(store.items())
                )
                xml = f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult><IsTruncated>false</IsTruncated>{items_xml}</ListBucketResult>'.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(xml)))
                self.end_headers()
                self.wfile.write(xml)

            def do_PUT(self) -> None:
                key = self.path.lstrip("/").split("/", 1)[1]
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                cc = self.headers.get("Cache-Control", "")
                store[key] = (body, cc)
                ops.append(("PUT", key, cc))
                self.send_response(200)
                self.end_headers()

            def do_DELETE(self) -> None:
                key = self.path.lstrip("/").split("/", 1)[1]
                store.pop(key, None)
                ops.append(("DELETE", key, ""))
                self.send_response(204)
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockR2Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory(prefix="r2-pub-test-") as td:
                stage = pathlib.Path(td) / "apt"
                (stage / "pool/main/b/btop").mkdir(parents=True)
                (stage / "dists/trixie/main/binary-arm64/by-hash/SHA256").mkdir(parents=True)
                (stage / "pool/main/b/btop/btop_1.4.8_arm64.deb").write_bytes(b"DEB-BYTES")
                (stage / "dists/trixie/main/binary-arm64/by-hash/SHA256" / ("a" * 64)).write_bytes(b"BYHASH")
                (stage / "dists/trixie/main/binary-arm64/Packages").write_bytes(b"PKG-IDX")
                (stage / "dists/trixie/InRelease").write_bytes(b"SIGNED-INRELEASE")
                (stage / "index.html").write_bytes(b"<html></html>")

                # Seed one stale remote key and one identical remote key to verify skip + prune.
                store["apt/pool/main/b/btop/btop_1.4.8_arm64.deb"] = (b"DEB-BYTES", "old")
                store["apt/dists/trixie/main/binary-arm64/by-hash/SHA256/" + "f" * 64] = (b"STALE", "old")

                client = pub.R2Client(
                    endpoint_url=f"http://127.0.0.1:{srv.server_port}",
                    bucket="headless-phone-repo",
                    access_key="AKIA_TEST",
                    secret_key="SECRET_TEST",
                )
                summary = pub.publish_directory(client=client, source_dir=stage, prefix="apt", prune=True)
                self.assertIn("apt/pool/main/b/btop/btop_1.4.8_arm64.deb", summary["skipped"])
                self.assertEqual(summary["pruned"], ["apt/dists/trixie/main/binary-arm64/by-hash/SHA256/" + "f" * 64])

                put_keys = [k for m, k, _ in ops if m == "PUT"]
                del_keys = [k for m, k, _ in ops if m == "DELETE"]
                # Phase 1 (by-hash) MUST upload before Phase 2 (Packages/index.html) before Phase 3 (InRelease) before Phase 4 (DELETE)
                idx_byhash = put_keys.index("apt/dists/trixie/main/binary-arm64/by-hash/SHA256/" + "a" * 64)
                idx_pkgs = put_keys.index("apt/dists/trixie/main/binary-arm64/Packages")
                idx_inrel = put_keys.index("apt/dists/trixie/InRelease")
                self.assertLess(idx_byhash, idx_pkgs)
                self.assertLess(idx_pkgs, idx_inrel)
                self.assertEqual(ops[-1][0], "DELETE")
                self.assertEqual(len(del_keys), 1)
                self.assertIn("immutable", store["apt/dists/trixie/main/binary-arm64/by-hash/SHA256/" + "a" * 64][1])
                self.assertIn("must-revalidate", store["apt/dists/trixie/InRelease"][1])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_device_deb_preserves_bootctrl_none_across_devinfo_upgrade(self) -> None:
        if not shutil.which("dpkg-deb"):
            self.skipTest("dpkg-deb required")
        with tempfile.TemporaryDirectory(prefix="oriole-deb-guard-") as td:
            base = pathlib.Path(td)
            out_dir = base / "out"
            out_dir.mkdir()
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/device/build-deb.sh"),
                    "--device",
                    "oriole",
                    "--version",
                    "0.8.0",
                    "--skip-runtimes",
                    str(out_dir),
                ],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
            )
            deb = out_dir / "headless-phone-device-oriole_0.8.0_arm64.deb"
            self.assertTrue(deb.is_file())
            ctrl = base / "ctrl"
            data = base / "data"
            subprocess.run(["dpkg-deb", "-e", str(deb), str(ctrl)], check=True)
            subprocess.run(["dpkg-deb", "-x", str(deb), str(data)], check=True)
            packaged_bootctrl = (data / "etc/headless-phone/bootctrl.conf").read_bytes()
            self.assertIn(b"BOOTCTRL_BACKEND=devinfo\n", packaged_bootctrl)

            # 1. Existing unmodified BOOTCTRL_BACKEND=none must stay none and stage .dpkg-dist
            root_none = base / "root_none"
            cfg_none = root_none / "etc/headless-phone/bootctrl.conf"
            cfg_none.parent.mkdir(parents=True)
            old_none = b"BOOTCTRL_BACKEND=none\nBOOT_DEVICE=14700000.ufs\nBOOTCTRL_ALLOW_BOOTLOADERS=\n"
            cfg_none.write_bytes(old_none)
            env_none = {**os.environ, "HEADLESS_PKG_ROOT": str(root_none)}
            subprocess.run(["sh", str(ctrl / "preinst"), "upgrade", "0.8.0~git1"], env=env_none, check=True)
            # Simulate dpkg replacing the unmodified conffile with packaged devinfo bytes
            cfg_none.write_bytes(packaged_bootctrl)
            res = subprocess.run(
                ["sh", str(ctrl / "postinst"), "configure", "0.8.0~git1"],
                env=env_none,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(cfg_none.read_bytes(), old_none)
            self.assertEqual((root_none / "etc/headless-phone/bootctrl.conf.dpkg-dist").read_bytes(), packaged_bootctrl)
            self.assertFalse((root_none / "var/lib/headless-phone/preserve-bootctrl-none-oriole.conf").exists())
            self.assertIn("preserved existing BOOTCTRL_BACKEND=none", res.stderr)

            # 2. Fresh install (no prior bootctrl.conf) gets devinfo directly
            root_fresh = base / "root_fresh"
            (root_fresh / "etc/headless-phone").mkdir(parents=True)
            env_fresh = {**os.environ, "HEADLESS_PKG_ROOT": str(root_fresh)}
            subprocess.run(["sh", str(ctrl / "preinst"), "install"], env=env_fresh, check=True)
            (root_fresh / "etc/headless-phone/bootctrl.conf").write_bytes(packaged_bootctrl)
            subprocess.run(["sh", str(ctrl / "postinst"), "configure"], env=env_fresh, check=True)
            self.assertEqual((root_fresh / "etc/headless-phone/bootctrl.conf").read_bytes(), packaged_bootctrl)
            self.assertFalse((root_fresh / "etc/headless-phone/bootctrl.conf.dpkg-dist").exists())

            # 3. Abort-upgrade after bootctrl.conf was flipped restores none and cleans sentinel
            root_abort = base / "root_abort"
            cfg_abort = root_abort / "etc/headless-phone/bootctrl.conf"
            cfg_abort.parent.mkdir(parents=True)
            cfg_abort.write_bytes(old_none)
            env_abort = {**os.environ, "HEADLESS_PKG_ROOT": str(root_abort)}
            subprocess.run(["sh", str(ctrl / "preinst"), "upgrade", "0.8.0~git1"], env=env_abort, check=True)
            sentinel_abort = root_abort / "var/lib/headless-phone/preserve-bootctrl-none-oriole.conf"
            self.assertTrue(sentinel_abort.is_file())
            cfg_abort.write_bytes(packaged_bootctrl)

            # 4. While the sentinel is present (e.g. power loss mid-upgrade), mark-boot-ok refuses devinfo writes
            mbo_path = REPO_ROOT / "rootfs/overlay/usr/local/sbin/mark-boot-ok"
            mbo_loader = importlib.machinery.SourceFileLoader("mark_boot_ok_sentinel_test", str(mbo_path))
            mbo_spec = importlib.util.spec_from_loader(mbo_loader.name, mbo_loader)
            assert mbo_spec is not None
            mbo = importlib.util.module_from_spec(mbo_spec)
            mbo_loader.exec_module(mbo)
            devinfo_cfg = {
                "BOOTCTRL_BACKEND": "devinfo",
                "BOOT_DEVICE": "14700000.ufs",
                "BOOTCTRL_ALLOW_BOOTLOADERS": "slider-17.0-15681480",
                "BOOTCTRL_ALLOW_ABL_SHA256": "",
                "BOOTCTRL_ALLOW_XBL_SHA256": "",
            }
            none_cfg = {**devinfo_cfg, "BOOTCTRL_BACKEND": "none", "BOOTCTRL_ALLOW_BOOTLOADERS": ""}
            with (
                mock.patch.object(mbo, "STATE_DIR", root_abort / "var/lib/headless-phone"),
                mock.patch.object(mbo, "read_config", return_value=devinfo_cfg),
                mock.patch.object(mbo, "read_slot_suffix", return_value="_b"),
                mock.patch.object(mbo, "read_bootloader_version_detailed") as bl_mock,
            ):
                self.assertEqual(mbo.main([]), 0)
                bl_mock.assert_not_called()

            # 5. Concurrent postinst removing the sentinel after restoring none cannot leave mark-boot-ok using stale devinfo
            with (
                mock.patch.object(mbo, "STATE_DIR", root_fresh / "var/lib/headless-phone"),
                mock.patch.object(mbo, "read_config", side_effect=[devinfo_cfg, none_cfg]),
                mock.patch.object(mbo, "read_slot_suffix", return_value="_b"),
                mock.patch.object(mbo, "_sync_apt_pins_best_effort"),
                mock.patch.object(mbo, "read_bootloader_version_detailed") as bl_mock,
            ):
                self.assertEqual(mbo.main([]), 0)
                bl_mock.assert_not_called()

            subprocess.run(["sh", str(ctrl / "postrm"), "abort-upgrade", "0.8.0~git1"], env=env_abort, check=True)
            self.assertEqual(cfg_abort.read_bytes(), old_none)
            self.assertFalse(sentinel_abort.exists())

            # 6. Legacy <= v0.6.0 APT migration pre-adoption skips bootctrl.conf none->devinfo transition
            mig_path = REPO_ROOT / "packages/migrate/headless_apt_migrate.py"
            mig_loader = importlib.machinery.SourceFileLoader("headless_apt_migrate_bootctrl_test", str(mig_path))
            mig_spec = importlib.util.spec_from_loader(mig_loader.name, mig_loader)
            assert mig_spec is not None
            mig = importlib.util.module_from_spec(mig_spec)
            mig_loader.exec_module(mig)
            root_legacy = base / "root_legacy"
            cfg_legacy = root_legacy / "etc/headless-phone/bootctrl.conf"
            cfg_legacy.parent.mkdir(parents=True)
            cfg_legacy.write_bytes(old_none)
            legacy_state = root_legacy / "var/lib/headless-phone"
            legacy_state.mkdir(parents=True)
            (legacy_state / "installed-system-manifest.json").write_text(
                json.dumps(
                    {
                        "files": [
                            {
                                "path": "/etc/headless-phone/bootctrl.conf",
                                "sha256": hashlib.sha256(old_none).hexdigest(),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                mig.phase_preinst(
                    root_legacy,
                    mig.DEVICE_CONFFILES,
                    "device",
                    incoming_contents={"/etc/headless-phone/bootctrl.conf": packaged_bootctrl},
                ),
                0,
            )
            self.assertEqual(cfg_legacy.read_bytes(), old_none)
            self.assertFalse((legacy_state / "pre-apt-conffiles-device.json").exists())


if __name__ == "__main__":
    unittest.main()
