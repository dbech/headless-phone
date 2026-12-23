"""Offline checks for the distro dispatcher, ALARM build inputs and OTA payload."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from rootfs import build_system_bundle
from rootfs.arch import collect_arch_sources

ROOT = Path(__file__).resolve().parents[1]
ARCH = ROOT / "rootfs/arch"
XUN = ROOT / "devices/xun/arch"


class ArchRootfsTests(unittest.TestCase):
    def run_builder(self, *args, direct=False, **env):
        with tempfile.TemporaryDirectory() as td:
            return subprocess.run(
                ["bash", str((ARCH if direct else ARCH.parent) / "build.sh"), *args],
                cwd=ROOT, capture_output=True, text=True, timeout=20,
                env={**os.environ, "DISTRO": "debian", "BOOTSTRAP_MODE": "auto",
                     "ALLOW_UNSUPPORTED_DISTRO": "0", "OUT_DIR": td, **env},
            )

    def test_usage_and_invalid_options(self):
        for direct in (True, False):
            result = self.run_builder("--help", direct=direct)
            self.assertEqual(result.returncode, 0)
            self.assertIn("Usage:", result.stdout)
            for arg in ("../xun", "a/b", "..", "not-a-device"):
                self.assertNotEqual(self.run_builder(arg, direct=direct).returncode, 0)
        for args in (("--distro", "invalid"), ("--distro",), ("xun", "raven")):
            self.assertNotEqual(self.run_builder(*args).returncode, 0)
        self.assertIn("invalid distro", self.run_builder("xun", DISTRO="bad").stderr)
        self.assertNotEqual(self.run_builder(direct=True).returncode, 0)

    def test_profile_gate_and_dispatch(self):
        for args in (("--distro", "arch", "raven"), ("raven", "--distro", "arch")):
            result = self.run_builder(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("does not support distro", result.stderr)
        self.assertIn("does not support distro", self.run_builder("raven", DISTRO="arch").stderr)
        self.assertIn("does not support distro", self.run_builder("raven", direct=True).stderr)
        for args, distro in ((("raven",), "debian"), (("raven", "--distro", "debian"), "arch")):
            result = self.run_builder(*args, DISTRO=distro, BOOTSTRAP_MODE="bad")
            self.assertIn("unsupported BOOTSTRAP_MODE", result.stderr)
        result = self.run_builder("xun", DISTRO="arch", ALLOW_UNSUPPORTED_DISTRO="1")
        self.assertIn("modules archive", result.stderr)

    def test_arch_env_validation(self):
        for name, bad in (("BOOTSTRAP_MODE", "fake"), ("DEFAULT_USER", "bad:user"),
                          ("DEFAULT_PASS", "one\ntwo"), ("ROOTFS_SIZE", "-1"),
                          ("CI_JOBS", "0"), ("INSTALL_DOCKER", "yes")):
            with self.subTest(name=name):
                result = self.run_builder("xun", direct=True, ALLOW_UNSUPPORTED_DISTRO="1", **{name: bad})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)

    def test_device_staging_and_vendor_policy(self):
        for distro in ("debian", "arch"):
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(["bash", "-c", """
                    source rootfs/build.sh
                    REPO_ROOT="$PWD"
                    DEFAULT_USER=operator
                    DEVICE=xun
                    ALLOW_UNSUPPORTED_DISTRO=1
                    load_device_profile
                    stage_device_config
                """], check=True, cwd=ROOT, env={**os.environ, "DISTRO": distro, "CONF_STAGE": td})
                d = Path(td)
                self.assertEqual((d / "distro").read_text(), distro + "\n")
                self.assertEqual((d / "distro").stat().st_mode & 0o777, 0o644)
                self.assertEqual((d / "factory-user").read_text(), "operator\n")
                self.assertIn(f"OS_DISTRO={distro}\n", (d / "device.conf").read_text())
                self.assertIn("BOOTCTRL_BACKEND=none", (d / "bootctrl.conf").read_text())
                self.assertIn("QCOM_FIRMWARE_SUBDIR=qcom/sm6225/", (d / "vendor.conf").read_text())
                self.assertIn("blacklist ath10k_snoc", (d / "90-headless-vendor-fw.conf").read_text())

    def test_experimental_arch_gets_no_bootctrl_writes(self):
        digest = "a" * 64
        profile = {"BOOTCTRL_BACKEND": "gpt-ab", "BOOTCTRL_ALLOW_BOOTLOADERS": "BL-1", "BOOTCTRL_ALLOW_SLOT_SWITCH": "1",
                   "BOOTCTRL_ALLOW_ABL_SHA256": digest, "BOOTCTRL_ALLOW_XBL_SHA256": digest}
        blocked = {"BOOTCTRL_BACKEND": "none", "BOOTCTRL_ALLOW_BOOTLOADERS": "", "BOOTCTRL_ALLOW_SLOT_SWITCH": "0",
                   "BOOTCTRL_ALLOW_ABL_SHA256": "", "BOOTCTRL_ALLOW_XBL_SHA256": ""}

        def stage(script, **env):
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(["bash", "-euo", "pipefail", "-c", script], check=True, cwd=ROOT,
                               env={**os.environ, "DEFAULT_USER": "admin", "CONF_STAGE": td, **env})
                lines = (Path(td) / "bootctrl.conf").read_text().splitlines()
            conf = dict(line.split("=", 1) for line in lines)
            self.assertTrue(conf.pop("BOOT_DEVICE"))
            return conf

        script = "source rootfs/build.sh; stage_device_config"
        common = {"DEVICE": "test", "BOOT_DEVICE": "1.ufs", **profile}
        for distro, status, want in (
            ("arch", {"ARCH_VERIFICATION_STATUS": "experimental"}, blocked),
            ("arch", {}, blocked),
            ("arch", {"ARCH_VERIFICATION_STATUS": "verified"}, profile),
            ("debian", {"ARCH_VERIFICATION_STATUS": "experimental"}, profile),
            ("debian", {}, profile),
        ):
            with self.subTest(distro=distro, status=status):
                self.assertEqual(stage(script, DISTRO=distro, **common, **status), want)

        # A real Debian-verified profile. The caller's environment cannot promote Arch.
        script = 'source rootfs/build.sh; REPO_ROOT="$PWD"; load_device_profile; stage_device_config'
        env = {"DEVICE": "pdx223", "ALLOW_UNSUPPORTED_DISTRO": "1", "ARCH_VERIFICATION_STATUS": "verified"}
        self.assertEqual(stage(script, DISTRO="arch", **env), blocked)
        self.assertEqual(stage(script, DISTRO="debian", **env)["BOOTCTRL_BACKEND"], "gpt-ab")

    def test_pinned_key(self):
        with tempfile.TemporaryDirectory() as home:
            output = subprocess.check_output(
                ["gpg", "--homedir", home, "--batch", "--with-colons", "--show-keys",
                 ARCH / "keys/alarm-builder.asc"], text=True,
            )
        self.assertEqual(output.count("pub:"), 1)
        self.assertEqual(re.search(r"^fpr:+([0-9A-F]+):", output, re.M)[1],
                         "68B3537F39A313B3E574D06777193F152BDBE6A6")

    def test_package_lists_and_qcom_sources(self):
        def packages(path):
            names = [line for line in path.read_text().splitlines() if line and not line.startswith("#")]
            for name in names:
                self.assertRegex(name, r"^[a-z0-9][a-z0-9@._+-]*$")
            self.assertEqual(len(names), len(set(names)))
            return set(names)

        base = packages(ARCH / "packages/base.txt")
        device = packages(XUN / "packages.txt")
        self.assertTrue({"networkmanager", "cloud-init", "dnsmasq", "zram-generator", "openssh"} <= base)
        self.assertTrue({"linux-firmware-qcom", "linux-firmware-atheros", "i2c-tools"} <= device)
        self.assertFalse(base & device)
        self.assertNotIn("docker", base)
        recipe = XUN / "packages/qcom-userspace"
        data = (recipe / "PKGBUILD").read_text()
        sources = re.search(r"^source=\((.*?)\)", data, re.M | re.S)[1].replace("'", "").split()
        checksums = re.search(r"^sha256sums=\((.*?)\)", data, re.M | re.S)[1].split()
        self.assertEqual(len(sources), 6)
        self.assertEqual(len(checksums), len(sources))
        self.assertEqual(checksums.count("SKIP"), 4)
        for name, digest in zip(sources, checksums):
            if digest == "SKIP":
                self.assertRegex(name, r"^git\+https://\S+#commit=[0-9a-f]{40}$")
            else:
                self.assertEqual(digest, hashlib.sha256((recipe / name).read_bytes()).hexdigest())

    def test_source_report_and_invalid_records(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            manifest = tmp / "pacman.tsv"
            header = "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\n"
            entry = "base\t3-3\tGPL\thttps://archlinux.org\tbase\t123\n"
            for bad in ("", header, header + "bad\n", header + entry * 2):
                manifest.write_text(bad)
                with self.assertRaises(ValueError):
                    collect_arch_sources.read_manifest(manifest)
            manifest.write_text(header + entry + "local\t1-1\tMIT\t\tlocal\t321\n")
            src = tmp / "sources"
            src.mkdir()
            local = src / "local-1-1.src.tar.gz"
            local.write_bytes(b"fixture")
            subprocess.run([sys.executable, ARCH / "collect_arch_sources.py", "--device", "xun",
                            "--manifest", manifest, "--sources-dir", src, "--output-dir", tmp], check=True)
            report = (tmp / "SOURCES-AND-LICENSES-rootfs-xun-arch.txt").read_text()
            self.assertIn("https://archlinuxarm.org/packages/aarch64/base/files", report)
            self.assertIn("complete corresponding", report)
            archive = tmp / "rootfs-arch-local-source-xun.tar.zst"
            self.assertEqual(subprocess.check_output(["tar", "--zstd", "-xOf", archive, local.name]), b"fixture")
            for path in (local, archive):
                self.assertIn(hashlib.sha256(path.read_bytes()).hexdigest(), report)

    def test_device_services_are_enabled_by_the_system_bundle(self):
        found = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", 'source rootfs/build.sh; for d in "$@"; do overlay_services "$d"; done',
             "_", "devices/xun/overlay", "no/such/overlay"],
            check=True, cwd=ROOT, capture_output=True, text=True,
        ).stdout.split()
        self.assertEqual(found, ["xun-firmware.service"])
        for script in ("rootfs/build.sh", "rootfs/arch/build.sh"):
            self.assertIn("--enable-service", (ROOT / script).read_text())
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for filename in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (tmp / filename).write_text("xun\n")

            def bundle(distro, *services):
                command = [sys.executable, ROOT / "rootfs/build_system_bundle.py", "--distro", distro, "--device", "xun",
                           "--conf-stage", tmp, "--output-tar", tmp / "bundle.tar.zst",
                           "--output-manifest", tmp / "installed.json",
                           "--extra-overlay-dir", ROOT / "devices/xun/overlay"]
                for service in services:
                    command += ["--enable-service", service]
                result = subprocess.run(command, capture_output=True, text=True)
                return result, json.loads((tmp / "installed.json").read_text())["default_enabled_services"]

            for distro in ("debian", "arch"):
                with self.subTest(distro=distro):
                    base = [s for s in build_system_bundle.DEFAULT_ENABLED_SERVICES
                            if distro == "debian" or s != "apt-repo-sync.service"]
                    self.assertEqual(bundle(distro)[1], base)
                    self.assertEqual(bundle(distro, *found)[1], [*base, "xun-firmware.service"])
                    listed = bundle(distro, "z.service", *found, "usb-role.service", *found)[1]
                    self.assertEqual(listed, [*base, "xun-firmware.service", "z.service"])
            self.assertNotEqual(bundle("debian", "bad name")[0].returncode, 0)

    def test_arch_bundle_cli_overlay_precedence_and_policy(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for filename in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (tmp / filename).write_text("xun\n")
            extra = tmp / "extra"
            for rel in ("etc/NetworkManager/conf.d/test.conf", "usr/share/alsa/ucm2/test.conf",
                        "etc/systemd/sleep.conf.d/test.conf", "etc/systemd/system/kde-desktop-test.service",
                        "etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg"):
                (extra / rel).parent.mkdir(parents=True, exist_ok=True)
                (extra / rel).write_text("override\n")
            archive = tmp / "bundle.tar.zst"
            installed = tmp / "installed.json"
            subprocess.run([sys.executable, ROOT / "rootfs/build_system_bundle.py", "--distro", "arch",
                            "--device", "xun", "--conf-stage", tmp, "--output-tar", archive,
                            "--output-manifest", installed, "--extra-overlay-dir", ARCH / "overlay",
                            "--extra-overlay-dir", extra], check=True, capture_output=True)
            manifest = json.loads(subprocess.check_output(["tar", "--zstd", "-xOf", archive, "system-manifest.json"]))
            self.assertEqual(manifest["distro"], "arch")
            self.assertEqual(json.loads(installed.read_text())["distro"], "arch")
            for key in ("default_enabled_services", "live_restart_services"):
                self.assertNotIn("apt-repo-sync.service", manifest[key])
            files = {entry["path"]: entry for entry in manifest["files"]}
            for path in files:
                for token in ("/apt/", "apt-repo-sync", "NetworkManager/conf.d", "ucm2", "sleep.conf.d", "kde-desktop-"):
                    self.assertNotIn(token, path)
            self.assertIn("/usr/local/bin/hw-status", files)
            self.assertIn("/etc/systemd/system/pacman-init.service", files)
            self.assertEqual(files["/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg"]["sha256"],
                             hashlib.sha256(b"override\n").hexdigest())
            with self.assertRaisesRegex(RuntimeError, "violates os-upgrade policy"):
                build_system_bundle.build_system_bundle(device="xun", distro="arch", git_sha="local", version="v1",
                                                       overlay_dir=extra, conf_stage=tmp, output_tar=archive)


if __name__ == "__main__":
    unittest.main()
