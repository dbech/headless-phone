#!/usr/bin/env python3
"""Tests for tools/flash.py decoupled base-rootfs + --device-pkgs staging and preflight."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import flash  # noqa: E402


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_ext4_image(
    tmp_dir: Path,
    name: str,
    *,
    distro: str = "debian",
    image_kind: str | None = "generic-base",
    system_version: str | None = "0.9.0",
    device_marker: str | None = None,
    stale_pkg: bool = False,
    size_mb: int = 8,
) -> Path:
    tree = tmp_dir / f"tree-{name}"
    etc_hp = tree / "etc" / "headless-phone"
    etc_hp.mkdir(parents=True, exist_ok=True)
    (etc_hp / "distro").write_text(f"{distro}\n", encoding="utf-8")
    (etc_hp / "factory-user").write_text("admin\n", encoding="utf-8")
    if image_kind is not None:
        (etc_hp / "image-kind").write_text(f"{image_kind}\n", encoding="utf-8")
    if system_version is not None:
        (etc_hp / "system-version").write_text(f"{system_version}\n", encoding="utf-8")
    if device_marker is not None:
        (etc_hp / "device").write_text(f"{device_marker}\n", encoding="utf-8")
    if stale_pkg:
        st = tree / "var" / "lib" / "headless-phone" / "firstboot-pkgs"
        st.mkdir(parents=True, exist_ok=True)
        (st / "stale-old.deb").write_bytes(b"stale-payload")

    img = tmp_dir / f"{name}.ext4"
    with img.open("wb") as fp:
        fp.truncate(size_mb * 1024 * 1024)
    res = subprocess.run(
        ["mkfs.ext4", "-q", "-F", "-b", "4096", "-L", "headless-root", "-d", str(tree), str(img)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"mkfs.ext4 failed: {res.stderr}")
    return img


def _make_device_pkgs_tar(
    out_path: Path,
    *,
    device: str = "raven",
    distro: str = "debian",
    system_version: str = "0.9.0",
    kernel_release: str = "6.1.128-headless-raven",
    gpg_signed: bool = False,
    omit_role: str | None = None,
    tamper_pkg: bool = False,
    extra_undeclared: str | None = None,
) -> Path:
    ext = "deb" if distro == "debian" else "pkg.tar.zst"
    files: dict[str, bytes] = {}
    pkg_specs = [
        ("device", f"headless-phone-device-{device}_0.9.0_arm64.{ext}", b"DEV-PKG-DATA" * 100),
        ("kernel-versioned", f"headless-phone-kernel-{device}-{kernel_release}_0.9.0_arm64.{ext}", b"KERN-DATA" * 200),
        ("kernel-meta", f"headless-phone-kernel-{device}_0.9.0_arm64.{ext}", b"META-DATA" * 50),
    ]
    manifest_pkgs = []
    for role, fname, payload in pkg_specs:
        if role == omit_role:
            continue
        files[fname] = payload
        entry: dict[str, object] = {
            "role": role,
            "filename": fname,
            "sha256": _sha256_bytes(payload),
            "size": len(payload),
        }
        if gpg_signed:
            sig_name = f"{fname}.sig"
            sig_bytes = f"FAKE-SIG-{fname}".encode("utf-8")
            files[sig_name] = sig_bytes
        manifest_pkgs.append(entry)

    manifest = {
        "schema_version": 1,
        "device": device,
        "distro": distro,
        "package_format": "deb" if distro == "debian" else "arch",
        "version": system_version,
        "required_system_version": system_version,
        "kernel_release": kernel_release,
        "signed": gpg_signed,
        "packages": manifest_pkgs,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    files["manifest.json"] = manifest_bytes
    if gpg_signed:
        files["manifest.json.sig"] = b"FAKE-SIG-manifest.json"

    sums_lines = [f"{_sha256_bytes(files[name])}  {name}" for name in sorted(files)]
    files["SHA256SUMS.txt"] = ("\n".join(sums_lines) + "\n").encode("utf-8")

    if tamper_pkg:
        first_pkg = manifest_pkgs[0]["filename"]
        assert isinstance(first_pkg, str)
        files[first_pkg] = files[first_pkg] + b"CORRUPTED"

    if extra_undeclared is not None:
        files[extra_undeclared] = b"sneaky"

    with tarfile.open(out_path, "w") as tf:
        for name in sorted(files):
            info = tarfile.TarInfo(name=name)
            info.size = len(files[name])
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(files[name]))
    return out_path


class TestFlashDevicePkgs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="headless-test-flash-dpkgs-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_validate_userdata_reads_generic_base_and_staged_manifest(self) -> None:
        base_ext4 = _make_ext4_image(self.tmp, "base-debian", stale_pkg=True)
        info = flash.validate_userdata_image(base_ext4)
        self.assertEqual(info["image_kind"], "generic-base")
        self.assertEqual(info["system_version"], "0.9.0")
        self.assertEqual(info["distro"], "debian")
        self.assertIsNone(info["device_marker"])
        self.assertIsNone(info["staged_device"])

        bundle_tar = _make_device_pkgs_tar(self.tmp / "pkgs-raven-debian.tar", device="raven", distro="debian")
        _, staged_files = flash.validate_device_pkgs_bundle(
            bundle_tar,
            self.tmp / "extract",
            expected_device="raven",
            expected_distro="debian",
            expected_system_version="0.9.0",
            expected_kernel_release="6.1.128-headless-raven",
        )

        flash.inject_device_pkgs_into_ext4(base_ext4, staged_files, self.tmp)

        # Verify e2fsck -fn passes cleanly after injection
        fsck = subprocess.run(["e2fsck", "-fn", str(base_ext4)], capture_output=True, text=True, check=False)
        self.assertEqual(fsck.returncode, 0, f"e2fsck failed:\n{fsck.stdout}\n{fsck.stderr}")

        # Stale file must have been cleared
        stale = subprocess.run(
            ["debugfs", "-R", "stat /var/lib/headless-phone/firstboot-pkgs/stale-old.deb", str(base_ext4)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertIn("File not found", stale.stdout + stale.stderr)

        # Both raw ext4 and sparse .simg must expose staged_device == "raven"
        info_after = flash.validate_userdata_image(base_ext4)
        self.assertEqual(info_after["image_kind"], "generic-base")
        self.assertEqual(info_after["staged_device"], "raven")
        self.assertEqual(info_after["staged_distro"], "debian")

        if shutil.which("img2simg"):
            simg = self.tmp / "base-staged.simg"
            subprocess.run(["img2simg", str(base_ext4), str(simg)], check=True)
            sinfo = flash.validate_userdata_image(simg)
            self.assertEqual(sinfo["format"], "sparse")
            self.assertEqual(sinfo["image_kind"], "generic-base")
            self.assertEqual(sinfo["staged_device"], "raven")

    def test_validate_device_pkgs_bundle_fail_closed_checks(self) -> None:
        good_arch = _make_device_pkgs_tar(
            self.tmp / "arch-signed.tar",
            device="flame",
            distro="arch",
            gpg_signed=True,
        )
        manifest, files = flash.validate_device_pkgs_bundle(
            good_arch,
            self.tmp / "ext-good",
            expected_device="flame",
            expected_distro="arch",
            expected_system_version="0.9.0",
            expected_kernel_release="6.1.128-headless-raven",
        )
        self.assertTrue(manifest["signed"])
        # manifest.json + manifest.json.sig + SHA256SUMS.txt + 3 pkgs + 3 sigs = 9 files
        self.assertEqual(len(files), 9)

        # Wrong device
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                good_arch,
                self.tmp / "ext-dev",
                expected_device="raven",
                expected_distro="arch",
                expected_system_version="0.9.0",
                expected_kernel_release=None,
            )
        self.assertIn("targets device 'flame'", str(ctx.exception))

        # Wrong distro
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                good_arch,
                self.tmp / "ext-distro",
                expected_device="flame",
                expected_distro="debian",
                expected_system_version="0.9.0",
                expected_kernel_release=None,
            )
        self.assertIn("targets distro 'arch'", str(ctx.exception))

        # Wrong system version
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                good_arch,
                self.tmp / "ext-ver",
                expected_device="flame",
                expected_distro="arch",
                expected_system_version="0.8.0",
                expected_kernel_release=None,
            )
        self.assertIn("system_version", str(ctx.exception))

        # Wrong kernel_release
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                good_arch,
                self.tmp / "ext-krel",
                expected_device="flame",
                expected_distro="arch",
                expected_system_version="0.9.0",
                expected_kernel_release="6.12.99-other",
            )
        self.assertIn("kernel_release", str(ctx.exception))

        # Missing required role
        missing_role_tar = _make_device_pkgs_tar(self.tmp / "missing-role.tar", omit_role="kernel-meta")
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                missing_role_tar,
                self.tmp / "ext-role",
                expected_device="raven",
                expected_distro="debian",
                expected_system_version="0.9.0",
                expected_kernel_release=None,
            )
        self.assertIn("kernel-meta", str(ctx.exception))

        # Tampered package payload
        tampered_tar = _make_device_pkgs_tar(self.tmp / "tampered.tar", tamper_pkg=True)
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                tampered_tar,
                self.tmp / "ext-tamper",
                expected_device="raven",
                expected_distro="debian",
                expected_system_version="0.9.0",
                expected_kernel_release=None,
            )
        self.assertIn("SHA-256 mismatch", str(ctx.exception))

        # Undeclared extra file in tar
        extra_tar = _make_device_pkgs_tar(self.tmp / "extra.tar", extra_undeclared="evil.deb")
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                extra_tar,
                self.tmp / "ext-extra",
                expected_device="raven",
                expected_distro="debian",
                expected_system_version="0.9.0",
                expected_kernel_release=None,
            )
        self.assertIn("evil.deb", str(ctx.exception))

        # Path traversal in tar
        trav_tar = self.tmp / "trav.tar"
        with tarfile.open(trav_tar, "w") as tf:
            info = tarfile.TarInfo(name="../escape.txt")
            info.size = 3
            tf.addfile(info, io.BytesIO(b"bad"))
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                trav_tar,
                self.tmp / "ext-trav",
                expected_device="raven",
                expected_distro="debian",
                expected_system_version="0.9.0",
                expected_kernel_release=None,
            )
        self.assertIn("unsafe tar member", str(ctx.exception))

        # Unsigned bundle rejected when base rootfs requires GPG-signed device packages
        unsigned_arch = _make_device_pkgs_tar(
            self.tmp / "unsigned-arch.tar", device="flame", distro="arch", gpg_signed=False
        )
        with self.assertRaises(SystemExit) as ctx:
            flash.validate_device_pkgs_bundle(
                unsigned_arch,
                self.tmp / "ext-reqsig",
                expected_device="flame",
                expected_distro="arch",
                expected_system_version="0.9.0",
                expected_kernel_release="6.1.128-headless-raven",
                require_signed=True,
            )
        self.assertIn("requires GPG-signed", str(ctx.exception))

    def test_preflight_enforces_staged_device_on_generic_base(self) -> None:
        base_ext4 = _make_ext4_image(self.tmp, "unstaged")
        fake_getvar = (
            "(bootloader) unlocked:yes\n"
            "(bootloader) product:raven\n"
            "(bootloader) slot-count:2\n"
            "(bootloader) current-slot:a\n"
            "(bootloader) partition-size:userdata:0x10000000\n"
        )
        fake_res = subprocess.CompletedProcess(["fastboot"], 0, "", fake_getvar)

        def _run_preflight() -> dict[str, object]:
            with (
                mock.patch.object(flash.subprocess, "run", return_value=fake_res),
                mock.patch.object(flash, "_load_trusted_profile", return_value=None),
            ):
                return flash.preflight_fastboot_device(
                    fastboot="fastboot",
                    serial="TESTSER",
                    expected_device="raven",
                    slot="b",
                    ram_boot=False,
                    flash_targets=[("userdata", base_ext4)],
                )

        # Unstaged generic-base must be refused
        with self.assertRaises(SystemExit) as ctx:
            _run_preflight()
        self.assertIn("no staged device packages", str(ctx.exception))

        # Stage packages for wrong device (oriole) -> must be refused for raven
        oriole_tar = _make_device_pkgs_tar(self.tmp / "oriole.tar", device="oriole")
        _, staged_oriole = flash.validate_device_pkgs_bundle(
            oriole_tar,
            self.tmp / "ext-oriole",
            expected_device="oriole",
            expected_distro="debian",
            expected_system_version="0.9.0",
            expected_kernel_release=None,
        )
        flash.inject_device_pkgs_into_ext4(base_ext4, staged_oriole, self.tmp)
        with self.assertRaises(SystemExit) as ctx2:
            _run_preflight()
        self.assertIn("staged device packages for 'oriole'", str(ctx2.exception))

        # Stage packages for matching device (raven) -> must pass preflight!
        raven_tar = _make_device_pkgs_tar(self.tmp / "raven.tar", device="raven")
        _, staged_raven = flash.validate_device_pkgs_bundle(
            raven_tar,
            self.tmp / "ext-raven",
            expected_device="raven",
            expected_distro="debian",
            expected_system_version="0.9.0",
            expected_kernel_release=None,
        )
        flash.inject_device_pkgs_into_ext4(base_ext4, staged_raven, self.tmp)
        layout = _run_preflight()
        self.assertEqual(layout["product"], "raven")

    def test_main_simg_zst_and_device_pkgs_with_seed_and_fail_closed(self) -> None:
        base_ext4 = _make_ext4_image(self.tmp, "base-main")
        simg = self.tmp / "base-rootfs-debian.simg"
        simg_zst = self.tmp / "base-rootfs-debian.simg.zst"
        subprocess.run(["img2simg", str(base_ext4), str(simg)], check=True)
        subprocess.run(["zstd", "-q", "-f", str(simg), "-o", str(simg_zst)], check=True)

        legacy_ext4 = _make_ext4_image(
            self.tmp,
            "legacy-raven",
            image_kind=None,
            system_version=None,
            device_marker="raven",
        )
        bundle_tar = _make_device_pkgs_tar(
            self.tmp / "headless-phone-device-pkgs-raven-debian.tar",
            device="raven",
            distro="debian",
            kernel_release="6.1.128-headless-raven",
        )
        boot_dir = self.tmp / "boot"
        boot_dir.mkdir()
        boot_img = boot_dir / "boot.img"
        boot_img.write_bytes(b"ANDROID!" + b"\x00" * 64)

        fake_plan = [("boot", boot_img)]
        fake_meta = {
            "device": "raven",
            "fastboot_products": ["raven"],
            "header_version": 4,
            "shell_mode": 0,
            "kernel_release": "6.1.128-headless-raven",
            "parsed": {},
        }

        with (
            mock.patch.object(flash, "resolve_boot_plan", return_value=(fake_plan, fake_meta)),
            mock.patch.object(flash, "_load_trusted_profile", return_value=None),
            mock.patch.object(flash, "find_fastboot", return_value="fastboot"),
            mock.patch.object(flash, "resolve_pinned_fastboot_serial", return_value="SER123"),
        ):
            # 1. generic-base without --device-pkgs fails closed
            with self.assertRaises(SystemExit) as ctx1:
                flash.main(
                    [
                        "--boot-dir",
                        str(boot_dir),
                        "--slot",
                        "b",
                        "--userdata",
                        str(base_ext4),
                        "--dry-run",
                    ]
                )
            self.assertIn("pass --device-pkgs", str(ctx1.exception))

            # 2. legacy pre-baked device image WITH --device-pkgs fails closed
            with self.assertRaises(SystemExit) as ctx2:
                flash.main(
                    [
                        "--boot-dir",
                        str(boot_dir),
                        "--slot",
                        "b",
                        "--userdata",
                        str(legacy_ext4),
                        "--device-pkgs",
                        str(bundle_tar),
                        "--dry-run",
                    ]
                )
            self.assertIn("only be used with a generic-base", str(ctx2.exception))

            # 3. Full non-dry-run staging from .simg.zst + --device-pkgs + --hostname
            flashed_userdata: list[Path] = []
            seen_cmds: list[list[str]] = []

            def fake_preflight(**kwargs):  # type: ignore[no-untyped-def]
                for part, fp in kwargs["flash_targets"]:
                    if part == "userdata":
                        ud_info = flash.validate_userdata_image(fp)
                        self.assertEqual(ud_info["image_kind"], "generic-base")
                        self.assertEqual(ud_info["staged_device"], "raven")
                        flashed_userdata.append(fp)
                return {"product": "raven"}

            def fake_run_fb(_fb: str, _ser: str | None, args_list: list[str], _dry: bool) -> None:
                seen_cmds.append(args_list)

            with (
                mock.patch.object(flash, "preflight_fastboot_device", side_effect=fake_preflight),
                mock.patch.object(flash, "run_fb", side_effect=fake_run_fb),
            ):
                rc = flash.main(
                    [
                        "--boot-dir",
                        str(boot_dir),
                        "--slot",
                        "b",
                        "--distro",
                        "debian",
                        "--userdata",
                        str(simg_zst),
                        "--device-pkgs",
                        str(bundle_tar),
                        "--hostname",
                        "raven-offline",
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertEqual(len(flashed_userdata), 1)
                self.assertTrue(any(c[:2] == ["flash", "userdata"] for c in seen_cmds))

    def test_real_build_device_bundle_roundtrips_through_flash_validator(self) -> None:
        boot_dir = self.tmp / "real-boot"
        boot_dir.mkdir()
        (boot_dir / "boot.img").write_bytes(b"ANDROID!" + b"\x00" * 4088)
        mod_root = self.tmp / "mod-root"
        (mod_root / "lib" / "modules" / "6.1.128-headless-raven").mkdir(parents=True)
        (mod_root / "lib" / "modules" / "6.1.128-headless-raven" / "modules.dep").write_text("", encoding="utf-8")
        subprocess.run(
            ["tar", "--zstd", "-cf", str(boot_dir / "modules-6.1.128-headless-raven.tar.zst"), "-C", str(mod_root), "lib"],
            check=True,
        )
        (boot_dir / "boot-manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "device": "raven",
                    "kernel_release": "6.1.128-headless-raven",
                    "images": [{"partition": "boot", "file": "boot.img", "size": 4096}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        sums = [
            f"{_sha256_bytes((boot_dir / fn).read_bytes())}  {fn}"
            for fn in sorted(["boot.img", "boot-manifest.json", "modules-6.1.128-headless-raven.tar.zst"])
        ]
        (boot_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
        out_dir = self.tmp / "bundle-out"
        res = subprocess.run(
            [
                "bash",
                str(REPO_ROOT / "packages" / "build-device-bundle.sh"),
                "--device",
                "raven",
                "--distro",
                "debian",
                "--boot-dir",
                str(boot_dir),
                "--version",
                "0.9.0",
                "--skip-runtimes",
                str(out_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"build-device-bundle.sh failed:\n{res.stdout}\n{res.stderr}")
        bundle_tar = out_dir / "headless-phone-device-pkgs-raven-debian.tar"
        self.assertTrue(bundle_tar.is_file())
        manifest, staged = flash.validate_device_pkgs_bundle(
            bundle_tar,
            self.tmp / "real-extract",
            expected_device="raven",
            expected_distro="debian",
            expected_system_version="0.9.0",
            expected_kernel_release="6.1.128-headless-raven",
        )
        self.assertEqual(manifest["device"], "raven")
        self.assertEqual(manifest["distro"], "debian")
        self.assertFalse(manifest["signed"])
        self.assertEqual(len(staged), 5)


if __name__ == "__main__":
    unittest.main()
