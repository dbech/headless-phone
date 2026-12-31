#!/usr/bin/env python3
"""Unit tests for packages/build-device-bundle.sh and generic --base rootfs staging."""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import tarfile
import tempfile
import unittest

from rootfs.arch import collect_arch_sources

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _make_synthetic_boot_dir(boot_dir: pathlib.Path, *, device: str, kver: str) -> pathlib.Path:
    boot_dir.mkdir(parents=True, exist_ok=True)
    boot_img = boot_dir / "boot.img"
    boot_img.write_bytes(b"synthetic-boot-image-" + device.encode("ascii"))

    mod_tar = boot_dir / f"modules-{kver}.tar.zst"
    tbuf = io.BytesIO()
    with tarfile.open(fileobj=tbuf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        dep = b"kernel/dummy.ko:\n"
        ti = tarfile.TarInfo(name=f"lib/modules/{kver}/modules.dep")
        ti.size = len(dep)
        ti.mode = 0o644
        tf.addfile(ti, io.BytesIO(dep))
    subprocess.run(["zstd", "-q", "-o", str(mod_tar)], input=tbuf.getvalue(), check=True)

    manifest = {
        "schema_version": 1,
        "device": device,
        "kernel_release": kver,
        "images": [
            {
                "partition": "boot",
                "file": "boot.img",
                "size": boot_img.stat().st_size,
                "sha256": hashlib.sha256(boot_img.read_bytes()).hexdigest(),
            }
        ],
    }
    (boot_dir / "boot-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    sums = [
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}"
        for p in sorted((boot_img, mod_tar, boot_dir / "boot-manifest.json"), key=lambda x: x.name)
    ]
    (boot_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return boot_dir


class TestDeviceBundle(unittest.TestCase):
    def test_build_debian_device_bundle_rango_and_pdx223(self) -> None:
        if not shutil.which("dpkg-deb"):
            self.skipTest("dpkg-deb required")
        with tempfile.TemporaryDirectory(prefix="dev-bundle-deb-") as td:
            tmp = pathlib.Path(td)
            # 1. rango with stub runtimes -> has_wave6_vpu_worker = True
            rango_boot = _make_synthetic_boot_dir(tmp / "boot-rango", device="rango", kver="6.18.12-test")
            rt_root = tmp / "runtimes"
            for sub in ("tpu", "lm", "vpu", "gxp", "camera", "gpu", "sensors", "gnss"):
                d = rt_root / sub
                d.mkdir(parents=True)
                (d / f"headless-{sub}-worker").write_bytes(b"worker")
            out = tmp / "out"
            pkgs_out = tmp / "pkgs-out"
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/build-device-bundle.sh"),
                    "--device",
                    "rango",
                    "--distro",
                    "debian",
                    "--boot-dir",
                    str(rango_boot),
                    "--version",
                    "0.9.0",
                    "--runtime-root",
                    str(rt_root),
                    "--pkgs-out",
                    str(pkgs_out),
                    str(out),
                ],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
                text=True,
            )
            bundle = out / "headless-phone-device-pkgs-rango-debian.tar"
            self.assertTrue(bundle.is_file())
            with tarfile.open(bundle, "r:") as tf:
                names = {m.name.lstrip("./") for m in tf.getmembers() if m.isfile()}
                self.assertIn("manifest.json", names)
                self.assertIn("SHA256SUMS.txt", names)
                self.assertIn("headless-phone-device-rango_0.9.0_arm64.deb", names)
                self.assertIn("headless-phone-kernel-rango-6.18.12-test_0.9.0_arm64.deb", names)
                self.assertIn("headless-phone-kernel-rango_0.9.0_arm64.deb", names)
                manifest = json.loads(tf.extractfile("./manifest.json").read().decode("utf-8"))
                self.assertEqual(manifest["schema_version"], 1)
                self.assertEqual(manifest["device"], "rango")
                self.assertEqual(manifest["distro"], "debian")
                self.assertEqual(manifest["required_system_version"], "0.9.0")
                self.assertEqual(manifest["kernel_release"], "6.18.12-test")
                self.assertTrue(manifest["capabilities"]["has_wave6_vpu_worker"])
                self.assertFalse(manifest["signed"])
                roles = [p["role"] for p in manifest["packages"]]
                self.assertEqual(roles, ["device", "kernel-versioned", "kernel-meta"])
            # Verify --pkgs-out exported raw .debs + valid SHA256SUMS.txt
            subprocess.run(["sha256sum", "-c", "SHA256SUMS.txt"], cwd=pkgs_out, check=True, capture_output=True)

            # 2. pdx223 -> enable_services includes pd-mapper & tqftpserv, disable_services includes rmtfs
            pdx_boot = _make_synthetic_boot_dir(tmp / "boot-pdx223", device="pdx223", kver="7.3.8-test")
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/build-device-bundle.sh"),
                    "--device",
                    "pdx223",
                    "--distro",
                    "debian",
                    "--boot-dir",
                    str(pdx_boot),
                    "--version",
                    "0.9.0",
                    "--skip-runtimes",
                    str(out),
                ],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
                text=True,
            )
            pdx_bundle = out / "headless-phone-device-pkgs-pdx223-debian.tar"
            with tarfile.open(pdx_bundle, "r:") as tf:
                m = json.loads(tf.extractfile("./manifest.json").read().decode("utf-8"))
                self.assertEqual(m["enable_services"], ["pd-mapper.service", "tqftpserv.service"])
                self.assertEqual(m["disable_services"], ["rmtfs.service"])
                self.assertFalse(m["capabilities"]["has_wave6_vpu_worker"])

    def test_build_signed_arch_device_bundle_flame(self) -> None:
        gpg = shutil.which("gpg")
        gpgv = shutil.which("gpgv")
        if not gpg or not gpgv:
            self.skipTest("gpg and gpgv required")
        with tempfile.TemporaryDirectory(prefix="dev-bundle-arch-") as td:
            tmp = pathlib.Path(td)
            flame_boot = _make_synthetic_boot_dir(tmp / "boot-flame", device="flame", kver="7.3.8-test")
            gnupg = tmp / "gnupg"
            gnupg.mkdir(mode=0o700)
            batch = (
                "%no-protection\nKey-Type: RSA\nKey-Length: 2048\nKey-Usage: sign\n"
                "Name-Real: Bundle Sign Key\nName-Email: bundle@headless.invalid\nExpire-Date: 0\n%commit\n"
            )
            subprocess.run([gpg, "--batch", "--no-tty", "--homedir", str(gnupg), "--gen-key"],
                           input=batch, text=True, check=True, capture_output=True)
            fpr = next(
                ln.split(":")[9]
                for ln in subprocess.check_output(
                    [gpg, "--batch", "--no-tty", "--homedir", str(gnupg), "--list-secret-keys", "--with-colons"],
                    text=True,
                ).splitlines()
                if ln.startswith("fpr:")
            )
            pub_kbx = tmp / "pub.kbx"
            pub_kbx.write_bytes(
                subprocess.check_output([gpg, "--batch", "--no-tty", "--homedir", str(gnupg), "--export", fpr])
            )

            out = tmp / "out"
            subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "packages/build-device-bundle.sh"),
                    "--device",
                    "flame",
                    "--distro",
                    "arch",
                    "--boot-dir",
                    str(flame_boot),
                    "--version",
                    "0.9.0",
                    "--skip-runtimes",
                    "--gpg-homedir",
                    str(gnupg),
                    "--gpg-key-id",
                    fpr,
                    str(out),
                ],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
                text=True,
            )
            bundle = out / "headless-phone-device-pkgs-flame-arch.tar"
            extract_dir = tmp / "extracted"
            extract_dir.mkdir()
            with tarfile.open(bundle, "r:") as tf:
                tf.extractall(extract_dir)
            subprocess.run(["sha256sum", "-c", "SHA256SUMS.txt"], cwd=extract_dir, check=True, capture_output=True)
            manifest = json.loads((extract_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["signed"])
            self.assertEqual(manifest["required_system_version"], "0.9.0-1")
            self.assertEqual(manifest["enable_services"], ["pd-mapper.service", "rmtfs.service", "tqftpserv.service"])
            self.assertTrue((extract_dir / "manifest.json.sig").is_file())
            subprocess.run(
                [gpgv, "--ignore-time-conflict", "--keyring", str(pub_kbx), str(extract_dir / "manifest.json.sig"), str(extract_dir / "manifest.json")],
                check=True,
                capture_output=True,
            )
            for p in manifest["packages"]:
                pkg_file = extract_dir / p["filename"]
                sig_file = extract_dir / f"{p['filename']}.sig"
                self.assertTrue(sig_file.is_file())
                subprocess.run(
                    [gpgv, "--ignore-time-conflict", "--keyring", str(pub_kbx), str(sig_file), str(pkg_file)],
                    check=True,
                    capture_output=True,
                )

    def test_collect_arch_sources_target_base_naming(self) -> None:
        with tempfile.TemporaryDirectory(prefix="arch-src-base-") as td:
            tmp = pathlib.Path(td)
            manifest = tmp / "pacman-manifest-arch.tsv"
            manifest.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "base\t3-3\tGPL-2.0-only\thttps://archlinux.org\tbase\t123\tcore\tany\n"
                "headless-phone-system\t0.9.0-1\tAGPL-3.0-only\thttps://github.com/dbech/headless-phone\theadless-phone-system\t456\theadless-phone\tany\n",
                encoding="utf-8",
            )
            src = tmp / "sources"
            src.mkdir()
            (src / "wpan-tools-0.10-1.src.tar.gz").write_bytes(b"fixture")
            summary = collect_arch_sources.collect(
                "base",
                manifest,
                tmp / "out",
                src,
                mode="local-only",
            )
            self.assertEqual(pathlib.Path(summary["report"]).name, "SOURCES-AND-LICENSES-rootfs-arch.txt")
            self.assertEqual(pathlib.Path(summary["archives"][0]).name, "rootfs-arch-local-source.tar.zst")

    def test_base_flag_cli_validation(self) -> None:
        # --base combined with a device name must fail cleanly
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "rootfs/build.sh"), "--base", "raven"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--base cannot be combined", res.stderr)

        # Arch --base stages shared base packages + identity markers without requiring OUT_DIR/boot/
        with tempfile.TemporaryDirectory(prefix="arch-base-stage-") as td:
            tmp = pathlib.Path(td)
            captured = tmp / "captured"
            tools = tmp / "tools"
            captured.mkdir()
            tools.mkdir()
            for name, body in {
                "uname": "echo aarch64",
                "unshare": "exit 0",
                "img2simg": "exit 1",
                "curl": 'while [[ "$1" != -o ]]; do shift; done; cp -R "${2%/*}/stage" "${2%/*}/output" "$CAPTURED/"; exit 22',
            }.items():
                p = tools / name
                p.write_text(f"#!/usr/bin/env bash\nset -eu\n{body}\n", encoding="utf-8")
                p.chmod(0o755)
            env = {
                **os.environ,
                "OUT_DIR": str(tmp / "out"),
                "CAPTURED": str(captured),
                "BUILD_WORKDIR": str(tmp),
                "BOOTSTRAP_MODE": "unshare",
                "PATH": f"{tools}:{os.environ['PATH']}",
            }
            ares = subprocess.run(
                ["bash", str(REPO_ROOT / "rootfs/arch/build.sh"), "--base"],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ares.returncode, 22, ares.stderr)
            self.assertEqual((captured / "stage/identity/image-kind").read_text(encoding="utf-8").strip(), "generic-base")
            self.assertTrue((captured / "stage/identity/system-version").read_text(encoding="utf-8").strip())
            pkgs_txt = (captured / "stage/packages.txt").read_text(encoding="utf-8")
            self.assertIn("linux-firmware-qcom", pkgs_txt)
            self.assertIn("linux-firmware-atheros", pkgs_txt)
            self.assertEqual(
                sorted(p.name for p in (captured / "stage/packages").iterdir()),
                ["btop", "qcom-userspace", "wpan-tools"],
            )
            staged_hp = sorted(p.name for p in (captured / "output/pkgs").glob("*.pkg.tar.zst"))
            self.assertEqual(len(staged_hp), 1)
            self.assertTrue(staged_hp[0].startswith("headless-phone-system-"))


if __name__ == "__main__":
    unittest.main()
