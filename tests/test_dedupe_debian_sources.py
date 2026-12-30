#!/usr/bin/env python3
"""Unit tests for tools/dedupe_debian_sources.py."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from tools import dedupe_debian_sources as dds


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_deb_src_pkg(
    src_pkg: str,
    version: str,
    orig_bytes: bytes,
    debian_bytes: bytes,
    *,
    clearsigned: bool = False,
) -> dict[str, bytes]:
    no_epoch = version.split(":", 1)[-1]
    upstream = no_epoch.rsplit("-", 1)[0]
    orig_name = f"{src_pkg}_{upstream}.orig.tar.xz"
    deb_name = f"{src_pkg}_{no_epoch}.debian.tar.xz"
    dsc_name = f"{src_pkg}_{no_epoch}.dsc"
    body = (
        f"Format: 3.0 (quilt)\n"
        f"Source: {src_pkg}\n"
        f"Version: {version}\n"
        f"Checksums-Sha256:\n"
        f" {_sha256(orig_bytes)} {len(orig_bytes)} {orig_name}\n"
        f" {_sha256(debian_bytes)} {len(debian_bytes)} {deb_name}\n"
    )
    if clearsigned:
        body = (
            "-----BEGIN PGP SIGNED MESSAGE-----\n"
            "Hash: SHA512\n\n"
            + body
            + "\n-----BEGIN PGP SIGNATURE-----\n"
            "iQIzBAEBCgAdFiEEfake\n"
            "-----END PGP SIGNATURE-----\n"
        )
    return {
        orig_name: orig_bytes,
        deb_name: debian_bytes,
        dsc_name: body.encode("utf-8"),
    }


def _write_device_artifact(
    artifacts_dir: Path,
    device: str,
    files: dict[str, bytes],
    specs: list[tuple[str, str]],
    *,
    manifest_rows: str | None = None,
    write_specs: bool = True,
    tar_sha_override: str | None = None,
    declared_pkg_count: int | None = None,
) -> tuple[Path, str]:
    dev_dir = artifacts_dir / f"rootfs-{device}"
    dev_dir.mkdir(parents=True, exist_ok=True)
    tar_name = f"rootfs-debian-source-{device}.tar"
    tar_path = dev_dir / tar_name
    with tarfile.open(tar_path, "w") as tf:
        for name in sorted(files):
            data = files[name]
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    tar_sha = dds.sha256_file(tar_path)
    shown_sha = tar_sha_override if tar_sha_override is not None else tar_sha
    pkg_count = declared_pkg_count if declared_pkg_count is not None else len(specs)
    rows = manifest_rows or "".join(
        f"{sp}\tarm64\t{sv}\tadmin\t{sp}\t{sv}\t\n" for sp, sv in specs
    )
    notice_text = (
        f"headless-phone Debian Rootfs — Corresponding Source & License Notice\n"
        f"====================================================================\n\n"
        f"Device                : {device}\n"
        f"Architecture          : arm64 (aarch64)\n"
        f"Debian suite          : trixie\n\n"
        f"License & Corresponding Source Summary\n"
        f"--------------------------------------\n"
        f"- Debian trixie main packages inside userdata-{device}.simg.zst are distributed\n"
        f"  under their respective open-source licenses. Complete corresponding source\n"
        f"  every Built-Using static dependency is provided alongside in\n"
        f"  {tar_name}.\n\n"
        f"1. Debian trixie Corresponding Source Archive (GPLv2 §3(a) / GPLv3 §6(d))\n"
        f"----------------------------------------------------------------------------------\n"
        f"Source archive   : {tar_name} (uploaded alongside userdata-{device}.simg.zst in CI artifacts and attached to GitHub Releases)\n"
        f"Archive SHA-256  : {shown_sha}\n"
        f"Source packages  : {pkg_count} unique Debian main (+ Built-Using) source packages (all .dsc and Checksums-Sha256 entries verified)\n\n"
        f"Upstream Debian deb-src repositories used to assemble {tar_name}:\n"
        f"  deb-src https://deb.debian.org/debian trixie main\n\n"
        f"2. Docker CE & headless-phone APT Upstream Source Repositories (Apache-2.0)\n"
        f"---------------------------------------------------------------------------\n"
        f"Docker CE: enabled\n\n"
        f"3. Complete Installed Package Manifest (from /var/lib/dpkg/status)\n"
        f"------------------------------------------------------------------\n"
        f"BinaryPackage\tArchitecture\tBinaryVersion\tSection\tSourcePackage\tSourceVersion\tBuiltUsing\n"
        f"{rows}"
    )
    (dev_dir / f"SOURCES-AND-LICENSES-rootfs-{device}.txt").write_text(notice_text, encoding="utf-8")
    if write_specs:
        (dev_dir / f"debian-source-specs-{device}.tsv").write_text(
            "".join(f"{sp}\t{sv}\n" for sp, sv in specs),
            encoding="utf-8",
        )
    return tar_path, tar_sha


class DedupeDebianSourcesTests(unittest.TestCase):
    def test_multi_device_deduplication_and_notice_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "release-artifacts"
            out = root / "release-dist"

            base_bash = _make_deb_src_pkg("bash", "5.2.37-2", b"B" * 8192, b"bd" * 200, clearsigned=True)
            base_epoch = _make_deb_src_pkg("openssl", "1:3.5.0-1", b"O" * 16384, b"od" * 300)
            qcom_qrtr = _make_deb_src_pkg("qrtr", "1.1-1", b"Q" * 2048, b"qd" * 100)

            pixel_files = {**base_bash, **base_epoch}
            qcom_files = {**base_bash, **base_epoch, **qcom_qrtr}
            pixel_specs = [("bash", "5.2.37-2"), ("openssl", "1:3.5.0-1")]
            qcom_specs = [("bash", "5.2.37-2"), ("openssl", "1:3.5.0-1"), ("qrtr", "1.1-1")]

            _, raven_old_sha = _write_device_artifact(arts, "raven", pixel_files, pixel_specs)
            _, oriole_old_sha = _write_device_artifact(arts, "oriole", pixel_files, pixel_specs)
            _, flame_old_sha = _write_device_artifact(arts, "flame", qcom_files, qcom_specs)
            # Ensure rootfs-arch-* directories are ignored by the Debian deduplicator.
            (arts / "rootfs-arch-flame").mkdir(parents=True)

            summary = dds.dedupe_debian_sources(arts, out)
            self.assertEqual(summary["devices"], ["flame", "oriole", "raven"])
            self.assertEqual(summary["source_package_count"], 3)
            self.assertEqual(summary["unique_file_count"], 9)
            self.assertEqual(len(summary["output_archives"]), 1)
            self.assertEqual(summary["output_archives"][0]["name"], "rootfs-debian-source.tar")
            self.assertGreater(summary["saved_bytes"], 0)
            self.assertLess(summary["output_total_bytes"], summary["input_total_bytes"])

            out_tar = out / "rootfs-debian-source.tar"
            self.assertTrue(out_tar.is_file())
            out_sha = dds.sha256_file(out_tar)
            self.assertEqual(out_sha, summary["output_archives"][0]["sha256"])

            # Verify emitted tar contents, determinism, and MANIFEST.json.
            with tarfile.open(out_tar, "r:") as tf:
                names = tf.getnames()
                self.assertEqual(names[0], "MANIFEST.json")
                self.assertEqual(names[1:], sorted(qcom_files.keys()))
                manifest = json.loads(tf.extractfile("MANIFEST.json").read().decode("utf-8"))
                self.assertEqual(manifest["devices"], ["flame", "oriole", "raven"])
                self.assertEqual(manifest["archives"], ["rootfs-debian-source.tar"])
                self.assertEqual(manifest["source_package_count"], 3)
                self.assertEqual(manifest["files"]["qrtr_1.1.orig.tar.xz"]["devices"], ["flame"])
                self.assertEqual(
                    manifest["files"]["bash_5.2.37.orig.tar.xz"]["devices"],
                    ["flame", "oriole", "raven"],
                )
                for fname, expected_bytes in qcom_files.items():
                    self.assertEqual(tf.extractfile(fname).read(), expected_bytes)

            # Verify rewritten notices for every device.
            for dev, old_sha, dev_count in (
                ("raven", raven_old_sha, 2),
                ("oriole", oriole_old_sha, 2),
                ("flame", flame_old_sha, 3),
            ):
                notice = (out / f"SOURCES-AND-LICENSES-rootfs-{dev}.txt").read_text(encoding="utf-8")
                self.assertNotIn(f"rootfs-debian-source-{dev}.tar", notice)
                self.assertNotIn(old_sha, notice)
                self.assertIn(f"  {out_sha}  rootfs-debian-source.tar  ({out_tar.stat().st_size} bytes)", notice)
                self.assertIn(
                    f"Source packages  : {dev_count} unique Debian main (+ Built-Using) source packages for {dev} "
                    f"(3 deduplicated source packages in rootfs-debian-source.tar;",
                    notice,
                )
                # Original Section 3 manifest preserved byte-for-byte.
                orig_notice = (arts / f"rootfs-{dev}" / f"SOURCES-AND-LICENSES-rootfs-{dev}.txt").read_text("utf-8")
                marker = "3. Complete Installed Package Manifest (from /var/lib/dpkg/status)\n"
                self.assertEqual(notice.split(marker, 1)[1], orig_notice.split(marker, 1)[1])

            # Deterministic repeat run produces byte-identical tar.
            out2 = root / "release-dist-2"
            summary2 = dds.dedupe_debian_sources(arts, out2)
            self.assertEqual(summary2["output_archives"][0]["sha256"], out_sha)

    def test_mid_run_version_skew_shares_orig_and_keeps_both_revisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            orig = b"SHARED-ORIG-TARBALL" * 512
            pkg_v1 = _make_deb_src_pkg("curl", "8.14.1-1", orig, b"rev1-debian")
            pkg_v2 = _make_deb_src_pkg("curl", "8.14.1-2", orig, b"rev2-debian-security")
            _write_device_artifact(arts, "raven", pkg_v1, [("curl", "8.14.1-1")])
            _write_device_artifact(arts, "rango", pkg_v2, [("curl", "8.14.1-2")])

            summary = dds.dedupe_debian_sources(arts, out)
            self.assertEqual(summary["source_package_count"], 2)
            # 1 shared .orig + 2 .debian + 2 .dsc = 5 files
            self.assertEqual(summary["unique_file_count"], 5)
            with tarfile.open(out / "rootfs-debian-source.tar", "r:") as tf:
                self.assertIn("curl_8.14.1.orig.tar.xz", tf.getnames())
                self.assertIn("curl_8.14.1-1.dsc", tf.getnames())
                self.assertIn("curl_8.14.1-2.dsc", tf.getnames())

    def test_multipart_splitting_below_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            pkg_a = _make_deb_src_pkg("alpha", "1.0-1", b"A" * 10240, b"ad" * 100)
            pkg_b = _make_deb_src_pkg("beta", "2.0-1", b"B" * 10240, b"bd" * 100)
            pkg_c = _make_deb_src_pkg("gamma", "3.0-1", b"C" * 10240, b"cd" * 100)
            all_files = {**pkg_a, **pkg_b, **pkg_c}
            specs = [("alpha", "1.0-1"), ("beta", "2.0-1"), ("gamma", "3.0-1")]
            _write_device_artifact(arts, "raven", all_files, specs)

            # Force a split into multiple parts (< 30 KiB per part).
            summary = dds.dedupe_debian_sources(arts, out, max_archive_bytes=30_000)
            archive_names = [a["name"] for a in summary["output_archives"]]
            self.assertGreater(len(archive_names), 1)
            self.assertEqual(archive_names[0], "rootfs-debian-source-part01.tar")
            self.assertEqual(archive_names[1], "rootfs-debian-source-part02.tar")

            # Every file appears in exactly one part, every part stays <= max_archive_bytes, and MANIFEST.json is in part 1.
            seen_files: set[str] = set()
            for idx, a in enumerate(summary["output_archives"], start=1):
                p = out / a["name"]
                self.assertLessEqual(a["size"], 30_000)
                self.assertEqual(p.stat().st_size, a["size"])
                self.assertEqual(dds.sha256_file(p), a["sha256"])
                with tarfile.open(p, "r:") as tf:
                    members = tf.getnames()
                    if idx == 1:
                        self.assertEqual(members[0], "MANIFEST.json")
                        manifest = json.loads(tf.extractfile("MANIFEST.json").read().decode("utf-8"))
                        self.assertEqual(manifest["archives"], archive_names)
                        members = members[1:]
                    else:
                        self.assertNotIn("MANIFEST.json", members)
                    for m in members:
                        self.assertNotIn(m, seen_files)
                        seen_files.add(m)
            self.assertEqual(seen_files, set(all_files.keys()))

            notice = (out / "SOURCES-AND-LICENSES-rootfs-raven.txt").read_text(encoding="utf-8")
            for a in summary["output_archives"]:
                self.assertIn(f"  {a['sha256']}  {a['name']}  ({a['size']} bytes)", notice)
            self.assertIn(f"across {len(archive_names)} archive parts", notice)

    def test_fail_closed_on_divergent_duplicate_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            pkg_a = _make_deb_src_pkg("bash", "5.2.37-2", b"GOOD-ORIG", b"GOOD-DEB")
            pkg_b = _make_deb_src_pkg("bash", "5.2.37-2", b"TAMPERED!", b"GOOD-DEB")
            _write_device_artifact(arts, "raven", pkg_a, [("bash", "5.2.37-2")])
            _write_device_artifact(arts, "flame", pkg_b, [("bash", "5.2.37-2")])

            with self.assertRaises(dds.DebianSourceDedupeError) as ctx:
                dds.dedupe_debian_sources(arts, out)
            self.assertIn("non-identical duplicate", str(ctx.exception))

    def test_fail_closed_on_missing_dsc_checksum_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            pkg = _make_deb_src_pkg("bash", "5.2.37-2", b"ORIG", b"DEB")
            del pkg["bash_5.2.37.orig.tar.xz"]
            _write_device_artifact(arts, "raven", pkg, [("bash", "5.2.37-2")])

            with self.assertRaises(dds.DebianSourceDedupeError) as ctx:
                dds.dedupe_debian_sources(arts, out)
            self.assertIn("missing file 'bash_5.2.37.orig.tar.xz'", str(ctx.exception))

    def test_fail_closed_on_missing_spec_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            pkg = _make_deb_src_pkg("bash", "5.2.37-2", b"ORIG", b"DEB")
            _write_device_artifact(
                arts,
                "raven",
                pkg,
                [("bash", "5.2.37-2"), ("qrtr", "1.1-1")],
                declared_pkg_count=1,
            )

            with self.assertRaises(dds.DebianSourceDedupeError) as ctx:
                dds.dedupe_debian_sources(arts, out)
            self.assertIn("missing .dsc 'qrtr_1.1-1.dsc'", str(ctx.exception))

    def test_fail_closed_on_epoch_mismatch_and_missing_specs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            # Both 1:2.0-1 and 2:2.0-1 produce pkg_2.0-1.dsc; verify full Source+Version match.
            pkg = _make_deb_src_pkg("pkg", "1:2.0-1", b"ORIG", b"DEB")
            _write_device_artifact(arts, "raven", pkg, [("pkg", "2:2.0-1")])
            with self.assertRaises(dds.DebianSourceDedupeError) as ctx:
                dds.dedupe_debian_sources(arts, out)
            self.assertIn("declares pkg=1:2.0-1, expected pkg=2:2.0-1", str(ctx.exception))

            # Missing debian-source-specs-<dev>.tsv must fail closed by default.
            arts2 = root / "arts2"
            _write_device_artifact(arts2, "raven", pkg, [("pkg", "1:2.0-1")], write_specs=False)
            with self.assertRaises(dds.DebianSourceDedupeError) as ctx2:
                dds.dedupe_debian_sources(arts2, out)
            self.assertIn("missing required Debian source specs manifest", str(ctx2.exception))

    def test_fail_closed_on_overlapping_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            pkg = _make_deb_src_pkg("bash", "5.2.37-2", b"ORIG", b"DEB")
            tar_path, _ = _write_device_artifact(arts, "raven", pkg, [("bash", "5.2.37-2")])
            with self.assertRaises(dds.DebianSourceDedupeError) as ctx:
                dds.dedupe_debian_sources(arts, arts / "rootfs-raven")
            self.assertIn("must not overlap", str(ctx.exception))
            self.assertTrue(tar_path.is_file())

    def test_fail_closed_on_notice_sha_mismatch_or_verification_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            pkg = _make_deb_src_pkg("bash", "5.2.37-2", b"ORIG", b"DEB")
            _write_device_artifact(
                arts,
                "raven",
                pkg,
                [("bash", "5.2.37-2")],
                tar_sha_override="omitted (verification-only CI build)",
            )

            with self.assertRaises(dds.DebianSourceDedupeError) as ctx:
                dds.dedupe_debian_sources(arts, out)
            self.assertIn("Archive SHA-256", str(ctx.exception))

    def test_fail_closed_on_unsafe_tar_member(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arts = root / "arts"
            out = root / "out"
            dev_dir = arts / "rootfs-raven"
            dev_dir.mkdir(parents=True)
            tar_path = dev_dir / "rootfs-debian-source-raven.tar"
            with tarfile.open(tar_path, "w") as tf:
                ti = tarfile.TarInfo(name="../escape.dsc")
                ti.size = 4
                tf.addfile(ti, io.BytesIO(b"evil"))
            tar_sha = dds.sha256_file(tar_path)
            (dev_dir / "debian-source-specs-raven.tsv").write_text("escape\t1.0-1\n", encoding="utf-8")
            (dev_dir / "SOURCES-AND-LICENSES-rootfs-raven.txt").write_text(
                f"Source archive   : rootfs-debian-source-raven.tar\n"
                f"Archive SHA-256  : {tar_sha}\n"
                f"Upstream Debian deb-src repositories used to assemble rootfs-debian-source-raven.tar:\n",
                encoding="utf-8",
            )
            with self.assertRaises(dds.DebianSourceDedupeError) as ctx:
                dds.dedupe_debian_sources(arts, out)
            self.assertIn("unsafe or non-flat", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
