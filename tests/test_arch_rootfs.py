"""Offline checks for the distro dispatcher, ALARM build inputs and OTA payload."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import urllib.error
import urllib.parse

from rootfs import build_system_bundle
from rootfs.arch import collect_arch_sources

ROOT = Path(__file__).resolve().parents[1]
ARCH = ROOT / "rootfs/arch"
XUN = ROOT / "devices/xun/arch"
BTOP = ROOT / "packages/btop"


def lf_sha256(path):
    """Checksum of a file as Git stores it; Windows may check it out as CRLF."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def read_pkgbuild(path):
    """Let bash expand the variables and arrays of a PKGBUILD."""
    script = path.read_text(encoding="utf-8") + textwrap.dedent("""
        for name in pkgname pkgver pkgrel arch license depends makedepends provides conflicts source sha256sums; do
          list="$name[@]"
          printf '%s' "$name"
          for value in "${!list}"; do printf '\\t%s' "$value"; done
          echo
        done
    """)
    output = subprocess.run(["bash", "-euo", "pipefail", "-s"], input=script.encode(), check=True, capture_output=True)
    lines = (line.split("\t") for line in output.stdout.decode().splitlines())
    return {name: values for name, *values in lines}


def read_list(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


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
        for args in (("--distro", "arch", "pdx223"), ("pdx223", "--distro", "arch")):
            result = self.run_builder(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("does not support distro", result.stderr)
        self.assertIn("does not support distro", self.run_builder("pdx223", DISTRO="arch").stderr)
        self.assertIn("does not support distro", self.run_builder("pdx223", direct=True).stderr)
        for args, distro in ((("raven",), "debian"), (("raven", "--distro", "debian"), "arch")):
            result = self.run_builder(*args, DISTRO=distro, BOOTSTRAP_MODE="bad")
            self.assertIn("unsupported BOOTSTRAP_MODE", result.stderr)
        for device in ("xun", "flame", "raven"):
            with self.subTest(device=device):
                self.assertIn("modules archive", self.run_builder(device, DISTRO="arch").stderr)

    def test_arch_env_validation(self):
        for name, bad in (("BOOTSTRAP_MODE", "fake"), ("DEFAULT_USER", "bad:user"),
                          ("DEFAULT_PASS", "one\ntwo"), ("ROOTFS_SIZE", "-1"),
                          ("CI_JOBS", "0"), ("INSTALL_DOCKER", "yes"), ("INSTALL_BTOP", "yes"),
                          ("COLLECT_ARCH_SOURCES", "yes"),
                          ("BUILD_TPU_RUNTIME", "yes"), ("BUILD_GNSS_RUNTIME", "2")):
            with self.subTest(name=name):
                result = self.run_builder("xun", direct=True, ALLOW_UNSUPPORTED_DISTRO="1", **{name: bad})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)

    def test_device_staging_and_vendor_policy(self):
        for distro in ("debian", "arch"):
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(["bash", "-euo", "pipefail", "-c", """
                    source rootfs/build.sh
                    source packages/_pkg_common.sh
                    REPO_ROOT="$PWD"
                    DEVICE=xun
                    ALLOW_UNSUPPORTED_DISTRO=1
                    load_device_profile
                    mkdir -p "$PKG_ROOT/etc/headless-phone"
                    pkg_stage_device_metadata "$DISTRO" "$REPO_ROOT" "$DEVICE" "$PKG_ROOT"
                    pkg_stage_device_modprobe "$DEVICE" "$PKG_ROOT"
                """], check=True, cwd=ROOT, env={**os.environ, "DISTRO": distro, "PKG_ROOT": td})
                d = Path(td)
                self.assertEqual((d / "etc/headless-phone/device").read_text(), "xun\n")
                self.assertEqual((d / "etc/headless-phone/device.conf").stat().st_mode & 0o777, 0o644)
                self.assertIn(f"OS_DISTRO={distro}\n", (d / "etc/headless-phone/device.conf").read_text())
                self.assertIn("BOOTCTRL_BACKEND=none", (d / "etc/headless-phone/bootctrl.conf").read_text())
                self.assertIn("QCOM_FIRMWARE_SUBDIR=qcom/sm6225/", (d / "etc/headless-phone/vendor.conf").read_text())
                self.assertIn("blacklist ath10k_snoc", (d / "usr/lib/modprobe.d/90-headless-vendor-fw.conf").read_text())

    def test_experimental_arch_gets_no_bootctrl_writes(self):
        digest = "a" * 64
        profile = {"BOOTCTRL_BACKEND": "gpt-ab", "BOOTCTRL_ALLOW_BOOTLOADERS": "BL-1", "BOOTCTRL_ALLOW_SLOT_SWITCH": "1",
                   "BOOTCTRL_ALLOW_ABL_SHA256": digest, "BOOTCTRL_ALLOW_XBL_SHA256": digest}
        blocked = {"BOOTCTRL_BACKEND": "none", "BOOTCTRL_ALLOW_BOOTLOADERS": "", "BOOTCTRL_ALLOW_SLOT_SWITCH": "0",
                   "BOOTCTRL_ALLOW_ABL_SHA256": "", "BOOTCTRL_ALLOW_XBL_SHA256": ""}

        def stage(script, **env):
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(["bash", "-euo", "pipefail", "-c", script], check=True, cwd=ROOT,
                               env={**os.environ, "PKG_ROOT": td, **env})
                lines = (Path(td) / "etc/headless-phone/bootctrl.conf").read_text().splitlines()
            conf = dict(line.split("=", 1) for line in lines)
            self.assertTrue(conf.pop("BOOT_DEVICE"))
            return conf

        script = (
            'source packages/_pkg_common.sh; mkdir -p "$PKG_ROOT/etc/headless-phone"; '
            'pkg_stage_device_metadata "$DISTRO" "$PWD" "$DEVICE" "$PKG_ROOT"'
        )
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

        # Real Debian-verified profiles. The caller's environment cannot promote experimental Arch,
        # while Arch-verified profiles (flame, raven) receive their real bootctrl configuration.
        script = (
            'source rootfs/build.sh; source packages/_pkg_common.sh; REPO_ROOT="$PWD"; '
            'load_device_profile; mkdir -p "$PKG_ROOT/etc/headless-phone"; '
            'pkg_stage_device_metadata "$DISTRO" "$REPO_ROOT" "$DEVICE" "$PKG_ROOT"'
        )
        for device, backend, bootloader, slot_switch, arch_verified in (
            ("pdx223", "gpt-ab", "8450-0001_X_Boot_SM8450_LA2.0_U_205", "0", False),
            ("flame", "gpt-ab", "c2f2-0.5-8906123", "0", True),
            ("raven", "devinfo", "slider-17.0-15681480", "1", True),
        ):
            with self.subTest(device=device):
                env = {"DEVICE": device, "ARCH_VERIFICATION_STATUS": "verified", "RAVEN_BOOTLOADER_VERSION": "",
                       "ALLOW_UNSUPPORTED_DISTRO": "1" if device == "pdx223" else "0"}
                arch_staged = stage(script, DISTRO="arch", **env)
                debian = stage(script, DISTRO="debian", **env)
                self.assertEqual(debian["BOOTCTRL_BACKEND"], backend)
                self.assertEqual(debian["BOOTCTRL_ALLOW_BOOTLOADERS"], bootloader)
                self.assertEqual(debian["BOOTCTRL_ALLOW_SLOT_SWITCH"], slot_switch)
                if arch_verified:
                    self.assertEqual(arch_staged, debian)
                else:
                    self.assertEqual(arch_staged, blocked)

    def test_pinned_key(self):
        with tempfile.TemporaryDirectory() as home:
            output = subprocess.check_output(
                ["gpg", "--homedir", home, "--batch", "--with-colons", "--show-keys",
                 ARCH / "keys/alarm-builder.asc"], text=True,
            )
        self.assertEqual(output.count("pub:"), 1)
        self.assertEqual(re.search(r"^fpr:+([0-9A-F]+):", output, re.M)[1],
                         "68B3537F39A313B3E574D06777193F152BDBE6A6")

    def test_package_and_service_lists(self):
        def packages(path):
            names = read_list(path)
            for name in names:
                self.assertRegex(name, r"^[a-z0-9][a-z0-9@._+-]*$")
            self.assertEqual(len(names), len(set(names)))
            return set(names)

        base = packages(ARCH / "packages/base.txt")
        self.assertTrue({"networkmanager", "cloud-init", "dnsmasq", "zram-generator", "openssh"} <= base)
        self.assertNotIn("docker", base)
        for device, wanted in (
            ("xun", {"linux-firmware-qcom", "linux-firmware-atheros", "i2c-tools"}),
            ("flame", {"linux-firmware-qcom", "linux-firmware-atheros", "linux-firmware-mediatek", "libqmi", "i2c-tools"}),
            ("raven", {"libnl"}),
        ):
            with self.subTest(device=device):
                listed = packages(ROOT / "devices" / device / "arch/packages.txt")
                self.assertTrue(wanted <= listed)
                self.assertFalse(base & listed)
        services = read_list(ROOT / "devices/flame/arch/services.txt")
        self.assertEqual(services, ["rmtfs.service", "tqftpserv.service", "pd-mapper.service"])

    def test_pkgbuild_sources_are_pinned(self):
        recipes = [*ARCH.glob("packages/*/PKGBUILD"), *ROOT.glob("devices/*/arch/packages/*/PKGBUILD")]
        self.assertGreaterEqual(len(recipes), 4)
        for path in recipes:
            with self.subTest(recipe=path.relative_to(ROOT).as_posix()):
                recipe = read_pkgbuild(path)
                self.assertEqual(recipe["arch"], ["aarch64"])
                self.assertTrue(recipe["license"])
                self.assertEqual(len(recipe["source"]), len(recipe["sha256sums"]))
                for name, digest in zip(recipe["source"], recipe["sha256sums"]):
                    if name.startswith("git+"):
                        self.assertRegex(name, r"^git\+https://\S+#commit=[0-9a-f]{40}$")
                        self.assertEqual(digest, "SKIP")
                    else:
                        self.assertRegex(digest, r"^[0-9a-f]{64}$")
                    if "://" not in name:
                        local = path.parent / name
                        # rootfs/arch/build.sh copies these from packages/btop.
                        if path.parent == ARCH / "packages/btop":
                            local = next(BTOP.glob(f"*/{name}"))
                        self.assertEqual(digest, lf_sha256(local))

    def test_btop_recipe_matches_the_debian_package(self):
        output = subprocess.run(
            ["bash", "-c", 'source packages/btop/VERSIONS.env; printf "%s\\n" "$BTOP_UPSTREAM_VERSION" '
             '"$BTOP_ARCH_PKGREL" "$BTOP_UPSTREAM_TARBALL_URL" "$BTOP_UPSTREAM_TARBALL_SHA256"'],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )
        version, pkgrel, url, digest = output.stdout.split()
        recipe = read_pkgbuild(ARCH / "packages/btop/PKGBUILD")
        self.assertEqual(recipe["pkgver"], [version])
        self.assertEqual(recipe["pkgrel"], [pkgrel])
        self.assertEqual(recipe["provides"], [f"btop={version}"])
        self.assertEqual(recipe["conflicts"], ["btop"])
        self.assertEqual(recipe["source"][0], f"btop-{version}.tar.gz::{url}")
        self.assertEqual(recipe["sha256sums"][0], digest)
        # A new Debian patch has to reach the Arch package too.
        files = sorted(path.name for path in BTOP.glob("*/*") if path.parent.name in ("src", "patches"))
        self.assertEqual(sorted(recipe["source"][1:]), files)

    def test_qcom_recipes_share_upstream_revisions(self):
        def shared_sources(recipe):
            return {
                source for source in read_pkgbuild(recipe)["source"]
                if source.startswith("git+https://github.com/linux-msm/") and "/pd-mapper.git#" not in source
            }

        xun = shared_sources(XUN / "packages/qcom-userspace/PKGBUILD")
        flame = shared_sources(ROOT / "devices/flame/arch/packages/qcom-userspace/PKGBUILD")
        self.assertEqual(len(xun), 3)
        self.assertEqual(xun, flame)

    def stage_build(self, device, tmp, **env):
        """Run the real Arch rootfs builder with a fake compiler up to its first download;
        return the captured stage directory and packaged runtime files inside headless-phone-device-<dev>."""
        out, captured, tools = tmp / "out", tmp / "captured", tmp / "tools"
        for path in (out / "boot", captured, tools):
            path.mkdir(parents=True)
        kver = "6.1.0-test"
        # Populate minimal valid boot dir so packages/kernel/build-arch-pkg.sh runs cleanly.
        boot_img = out / "boot/boot.img"
        boot_img.write_bytes(b"synthetic-boot")
        mod_tar = out / f"boot/modules-{kver}.tar.zst"
        tbuf = io.BytesIO()
        with tarfile.open(fileobj=tbuf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            dep = b"kernel/dummy.ko:\n"
            ti = tarfile.TarInfo(name=f"lib/modules/{kver}/modules.dep")
            ti.size = len(dep)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(dep))
        subprocess.run(["zstd", "-q", "-o", str(mod_tar)], input=tbuf.getvalue(), check=True)
        manifest_obj = {
            "schema_version": 1,
            "device": device,
            "kernel_release": kver,
            "images": [
                {"partition": "boot", "file": "boot.img", "size": len(boot_img.read_bytes()),
                 "sha256": hashlib.sha256(boot_img.read_bytes()).hexdigest()}
            ],
        }
        (out / "boot/boot-manifest.json").write_text(json.dumps(manifest_obj) + "\n", encoding="utf-8")
        sums = [
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}"
            for p in sorted((boot_img, mod_tar, out / "boot/boot-manifest.json"), key=lambda x: x.name)
        ]
        (out / "boot/SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

        for name, body in {
            "uname": "echo aarch64",
            "unshare": "exit 0",
            "img2simg": "exit 1",
            # Write the output name into the -o file, and keep a log of all calls.
            "gcc": 'while [[ "$1" != -o ]]; do shift; done; echo "${2##*/}" > "$2"; echo "$2" >> "$CAPTURED/compiled"',
            # The first download comes after staging. Keep the stage and stop the build.
            "curl": 'while [[ "$1" != -o ]]; do shift; done; cp -R "${2%/*}/stage" "${2%/*}/output" "$CAPTURED/"; exit 22',
        }.items():
            (tools / name).write_text(f"#!/usr/bin/env bash\nset -eu\n{body}\n", encoding="utf-8", newline="\n")
            (tools / name).chmod(0o755)
        env = {**os.environ, "OUT_DIR": str(out), "CAPTURED": str(captured), "BUILD_WORKDIR": str(tmp),
               "BOOTSTRAP_MODE": "unshare", "HEADLESS_ZSTD_LEVEL": os.environ.get("HEADLESS_ZSTD_LEVEL", "1"),
               "PATH": f"{tools}:{os.environ['PATH']}", **env}
        env.pop("CC", None)
        result = subprocess.run(["bash", str(ARCH / "build.sh"), device], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 22, result.stderr)

        dev_pkgs = list((captured / "output/pkgs").glob(f"headless-phone-device-{device}-*-aarch64.pkg.tar.zst"))
        self.assertEqual(len(dev_pkgs), 1)
        raw_tar = subprocess.check_output(["zstd", "-dc", str(dev_pkgs[0])])
        workers = {}
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
            for member in tf.getmembers():
                if member.isfile() and member.name.startswith("usr/lib/headless-phone/"):
                    data = tf.extractfile(member).read()
                    workers["/" + member.name] = {
                        "mode": f"{member.mode:04o}",
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
        return captured, workers

    def test_pixel_runtimes_reach_the_device_package_and_stage(self):
        with tempfile.TemporaryDirectory() as td:
            captured, workers = self.stage_build("raven", Path(td))
            self.assertEqual({path.split("/")[4] for path in workers},
                             {"tpu", "camera", "gpu", "sensors", "gnss"})
            for path in ("/usr/lib/headless-phone/tpu/headless-tpu-worker",
                         "/usr/lib/headless-phone/tpu/shim/liblog.so",
                         "/usr/lib/headless-phone/gnss/shim/libheadless_gnss_stubs.so"):
                self.assertIn(path, workers)
            self.assertEqual({entry["mode"] for entry in workers.values()}, {"0755"})
            # All 4 native packages (system, device, versioned kernel, meta kernel) staged in output/pkgs
            staged_pkgs = sorted(p.name for p in (captured / "output/pkgs").glob("*.pkg.tar.zst"))
            self.assertEqual(len(staged_pkgs), 4)
            self.assertTrue(any(n.startswith("headless-phone-system-") and n.endswith("-any.pkg.tar.zst") for n in staged_pkgs))
            self.assertTrue(any(n.startswith("headless-phone-device-raven-") for n in staged_pkgs))
            self.assertTrue(any(n.startswith("headless-phone-kernel-raven-6.1.0-test-") for n in staged_pkgs))
            packages = captured / "stage/packages"
            self.assertEqual(sorted(path.name for path in packages.iterdir()), ["btop", "wpan-tools"])
            recipe = read_pkgbuild(packages / "btop/PKGBUILD")
            for name, digest in list(zip(recipe["source"], recipe["sha256sums"]))[1:]:
                self.assertEqual(hashlib.sha256((packages / "btop" / name).read_bytes()).hexdigest(), digest)

        # The caller can turn single runtimes off, and btop.
        with tempfile.TemporaryDirectory() as td:
            off = {f"BUILD_{name}_RUNTIME": "0" for name in ("TPU", "CAMERA", "SENSORS", "GNSS")}
            captured, workers = self.stage_build("raven", Path(td), INSTALL_BTOP="0", **off)
            self.assertEqual(list(workers), ["/usr/lib/headless-phone/gpu/headless-gpu-worker"])
            self.assertFalse((captured / "stage/packages/btop").exists())

        # Qualcomm devices need neither the workers nor an arm64 compiler.
        with tempfile.TemporaryDirectory() as td:
            captured, workers = self.stage_build("flame", Path(td))
            self.assertEqual(workers, {})
            self.assertFalse((captured / "compiled").exists())
            self.assertEqual(sorted(path.name for path in (captured / "stage/packages").iterdir()),
                             ["btop", "qcom-userspace"])

    def test_runtime_defaults_match_debian(self):
        # All three builders share pkg_select_device_runtimes via packages/_pkg_common.sh.
        for path in (
            ROOT / "packages/device/build-deb.sh",
            ROOT / "packages/device/build-arch-pkg.sh",
            ARCH / "build.sh",
        ):
            self.assertIn("pkg_select_device_runtimes", path.read_text(encoding="utf-8"))
        env = {key: value for key, value in os.environ.items() if not key.startswith("BUILD_")}
        script = 'source packages/_pkg_common.sh; pkg_select_device_runtimes 1; printf "%s\\n" "${RUNTIMES[@]}"\n'
        for soc, count in (("gs101", 5), ("lga", 8), ("sm8150", 0), ("sm6225", 0)):
            with self.subTest(soc=soc):
                got = subprocess.run(
                    ["bash", "-euo", "pipefail", "-s"],
                    input=script.encode(),
                    check=True,
                    capture_output=True,
                    cwd=ROOT,
                    env={**env, "DEVICE_SOC": soc},
                ).stdout.split()
                self.assertEqual(len(got), count)

    def test_source_report_and_invalid_records(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            manifest = tmp / "pacman.tsv"
            header = "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
            entry = "base\t3-3\tGPL-2.0-only\thttps://archlinux.org\tbase\t123\tcore\tany\n"
            for bad in (
                "",
                header,
                header + "bad\n",
                header + entry * 2,
                header + "nolicense\t1-1\t\thttps://example.org\tnolicense\t123\tcore\taarch64\n",
                header + "a\t1-1\tMIT\t\tsamebase\t123\tcore\taarch64\nb\t2-1\tMIT\t\tsamebase\t123\tcore\taarch64\n",
                header + "../evil\t1-1\tMIT\t\tevil\t123\tcore\taarch64\n",
                header + "badrepo\t1-1\tMIT\t\tbadrepo\t123\tunknown\taarch64\n",
            ):
                manifest.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    collect_arch_sources.read_manifest(manifest)
            # Local-only mode writes LOCAL DEVELOPMENT ONLY marker, archives local sources,
            # and uses the upstream repo URL for first-party headless-phone-* packages.
            manifest.write_text(
                header
                + entry
                + "local\t1-1\tMIT\t\tlocal\t321\tlocal\taarch64\n"
                + "headless-phone-system\t0.7.0-1\tAGPL-3.0-only\thttps://github.com/dbech/headless-phone\theadless-phone-system\t456\theadless-phone\tany\n",
                encoding="utf-8",
            )
            src = tmp / "sources"
            src.mkdir()
            local = src / "local-1-1.src.tar.gz"
            local.write_bytes(b"fixture")
            subprocess.run(
                [sys.executable, ARCH / "collect_arch_sources.py", "--device", "xun",
                 "--mode", "local-only", "--manifest", manifest, "--sources-dir", src, "--output-dir", tmp],
                check=True,
            )
            report = (tmp / "SOURCES-AND-LICENSES-rootfs-xun-arch.txt").read_text(encoding="utf-8")
            self.assertIn("https://archlinuxarm.org/packages/aarch64/base/files", report)
            self.assertIn(
                "headless-phone-system\t0.7.0-1\tAGPL-3.0-only\thttps://github.com/dbech/headless-phone\theadless-phone-system\t456\theadless-phone\tany\thttps://github.com/dbech/headless-phone",
                report,
            )
            self.assertIn(collect_arch_sources.LOCAL_DEV_ONLY_MARKER, report)
            archive = tmp / "rootfs-arch-local-source-xun.tar.zst"
            self.assertEqual(subprocess.check_output(["tar", "--zstd", "-xOf", archive, local.name]), b"fixture")
            for path in (local, archive):
                self.assertIn(hashlib.sha256(path.read_bytes()).hexdigest(), report)

    def test_license_classification_strict_and_fail_closed(self):
        def rec(name, licenses, pkgbase=None, repo="core"):
            parts = tuple(p.strip() for p in licenses.split(";")) if ";" in licenses else (licenses,)
            return collect_arch_sources.PackageRecord(
                name=name, version="1-1", licenses_raw=licenses, licenses=parts,
                url="", pkgbase=pkgbase or name, builddate="100", repo=repo, arch="aarch64",
            )

        # Valid copyleft classifications (including dual OR licenses and WITH exceptions).
        for expr in (
            "GPL-2.0-only",
            "LGPL-2.1-or-later AND GPL-2.0-or-later",
            "GPL-3.0-or-later WITH GCC-exception-3.1; GFDL-1.3-or-later",
            "GPL-3.0-only OR Apache-2.0",
            "BSD-3-Clause OR GPL-2.0-only",
            "AFL-2.1 OR GPL-2.0-or-later",
            "MPL-2.0",
            "Sleepycat",
            "GPL-2.0-or-later AND 0BSD AND LicenseRef-Public-Domain AND LGPL-2.1-or-later",
        ):
            with self.subTest(copyleft=expr):
                cls, _ = collect_arch_sources.classify_pkgbase("pkg", [rec("pkg", expr)])
                self.assertEqual(cls, "copyleft")

        # Purely permissive packages.
        for expr in (
            "MIT",
            "Apache-2.0",
            "BSD-3-Clause",
            "BSD-2-Clause; BSD-3-Clause WITH PCRE2-exception",
            "Apache-2.0 OR CC0-1.0 OR OpenSSL; BSD-2-Clause",
            "PSF-2.0",
            "0BSD; BSD-2-Clause; ISC; LicenseRef-Public-Domain; MIT",
        ):
            with self.subTest(permissive=expr):
                cls, _ = collect_arch_sources.classify_pkgbase("pkg", [rec("pkg", expr)])
                self.assertEqual(cls, "permissive")

        # First-party headless-phone-* packages classify as first-party (source in repo + kernel-source-*.tar.zst)
        # while still validating licenses strictly.
        for pkg, lic in (
            ("headless-phone-system", "AGPL-3.0-only"),
            ("headless-phone-device-raven", "AGPL-3.0-only"),
            ("headless-phone-kernel-raven", "GPL-2.0-only"),
            ("headless-phone-kernel-raven-6.1.140", "GPL-2.0-only"),
        ):
            with self.subTest(first_party=pkg):
                cls, _ = collect_arch_sources.classify_pkgbase(pkg, [rec(pkg, lic, repo="headless-phone")])
                self.assertEqual(cls, "first-party")

        # Custom / unrecognized licenses fail safe to archived (`custom-archived`).
        for expr in ("custom", "custom:vim", "LicenseRef-custom", "SomeNewLicense-1.0"):
            with self.subTest(custom=expr):
                cls, _ = collect_arch_sources.classify_pkgbase("pkg", [rec("pkg", expr)])
                self.assertEqual(cls, "custom-archived")

        # linux-firmware: non-copyleft split packages -> firmware; with GPL-2.0-only (atheros) -> copyleft!
        raven_fw = [
            rec("linux-firmware-realtek", "LicenseRef-WHENCE; LicenseRef-rtlwifi-firmware", pkgbase="linux-firmware"),
            rec("linux-firmware-whence", "LicenseRef-WHENCE", pkgbase="linux-firmware"),
        ]
        self.assertEqual(collect_arch_sources.classify_pkgbase("linux-firmware", raven_fw)[0], "firmware")
        flame_fw = [
            *raven_fw,
            rec("linux-firmware-atheros", "LicenseRef-WHENCE; GPL-2.0-only; LicenseRef-qca", pkgbase="linux-firmware"),
        ]
        self.assertEqual(collect_arch_sources.classify_pkgbase("linux-firmware", flame_fw)[0], "copyleft")

        # Local packages are always classified as local even if MIT/Apache-2.0.
        self.assertEqual(
            collect_arch_sources.classify_pkgbase("headless-btop", [rec("headless-btop", "Apache-2.0", repo="local")])[0],
            "local",
        )

        # Malformed or empty license expressions fail closed.
        for bad_expr in ("", "   ", "(MIT", "MIT)", "MIT AND", "OR MIT", "MIT AND OR BSD", "MIT WITH", "MIT; rm -rf /", "MIT??"):
            with self.subTest(bad=bad_expr):
                with self.assertRaises(ValueError):
                    collect_arch_sources.parse_license_expression(bad_expr)

    def test_gitlab_slug_and_pkgbuild_source_parsing(self):
        self.assertEqual(collect_arch_sources.gitlab_project_slug("tree"), "unix-tree")
        self.assertEqual(collect_arch_sources.gitlab_project_slug("gtk+"), "gtkplus")
        self.assertEqual(collect_arch_sources.gitlab_project_slug("foo+bar"), "foo-bar")
        self.assertEqual(collect_arch_sources.gitlab_project_slug("libsigc++"), "libsigcplusplus")
        self.assertEqual(collect_arch_sources.gitlab_version_tag("1:0.9rc5-2"), "1-0.9rc5-2")

        pb_text = textwrap.dedent("""
            pkgbase=demo
            pkgname=(demo demo-libs)
            epoch=1
            pkgver=2.3.4
            pkgrel=5
            arch=(aarch64)
            license=(GPL-2.0-only)
            source=(
              "https://example.org/demo-${pkgver}.tar.gz"
              "git+https://example.org/demo.git?signed#tag=v${pkgver}"
              "other::git+https://example.org/other.git#tag=r1?signed"
              "local.patch"
            )
            sha256sums=(
              "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
              "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
              "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
              "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
            )
            source_aarch64=("arm64.patch")
            sha256sums_aarch64=("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee")
        """)
        parsed = collect_arch_sources.parse_pkgbuild(pb_text)
        self.assertEqual(parsed.pkgbase, "demo")
        self.assertEqual(parsed.full_version, "1:2.3.4-5")
        entries = collect_arch_sources.parse_source_entries(parsed)
        self.assertEqual([e.kind for e in entries], ["http", "git", "git", "local", "local"])
        self.assertEqual(entries[1].vcs_base_url, "https://example.org/demo.git")
        self.assertEqual((entries[1].vcs_frag_kind, entries[1].vcs_frag_val), ("tag", "v2.3.4"))
        self.assertEqual(entries[2].dest, "other")
        self.assertEqual((entries[2].vcs_frag_kind, entries[2].vcs_frag_val), ("tag", "r1"))
        self.assertEqual(entries[4].dest, "arm64.patch")

        # Checksum array length mismatch fails closed.
        bad_len = pb_text.replace('"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"', "")
        with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "length"):
            collect_arch_sources.parse_pkgbuild(bad_len)

    def test_full_source_collection_alarm_gitlab_submodules_and_fail_closed(self):
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_AUTHOR_DATE": "1700000000 +0000",
            "GIT_COMMITTER_DATE": "1700000000 +0000",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }

        def git(cwd, *args):
            return subprocess.check_output(["git", "-C", str(cwd), *args], env=git_env, text=True).strip()

        def make_tar_gz(files: dict[str, bytes | str], symlinks: dict[str, str] | None = None) -> bytes:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for name, data in files.items():
                    raw = data.encode("utf-8") if isinstance(data, str) else data
                    ti = tarfile.TarInfo(name=name)
                    ti.size = len(raw)
                    ti.mode = 0o644
                    ti.mtime = 0
                    tf.addfile(ti, io.BytesIO(raw))
                for name, target in (symlinks or {}).items():
                    ti = tarfile.TarInfo(name=name)
                    ti.type = tarfile.SYMTYPE
                    ti.linkname = target
                    ti.mode = 0o777
                    ti.mtime = 0
                    tf.addfile(ti)
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1. Upstream submodule repo + parent git repo with pinned submodule gitlink.
            sub_repo = tmp / "submod-upstream"
            sub_repo.mkdir()
            git(sub_repo, "init", "-b", "main")
            (sub_repo / "sub.c").write_text("int sub_val(void) { return 7; }\n", encoding="utf-8")
            git(sub_repo, "add", ".")
            git(sub_repo, "commit", "-m", "init sub")
            sub_commit = git(sub_repo, "rev-parse", "HEAD")

            parent_repo = tmp / "parent-upstream"
            parent_repo.mkdir()
            git(parent_repo, "init", "-b", "main")
            (parent_repo / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (parent_repo / ".gitattributes").write_text(
                ".gitattributes export-ignore\nversion.txt export-subst\n", encoding="utf-8"
            )
            (parent_repo / "version.txt").write_text("$Format:%H$\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(parent_repo), "-c", "protocol.file.allow=always",
                 "submodule", "add", f"file://{sub_repo}", "deps/submod"],
                env=git_env, check=True, capture_output=True,
            )
            git(parent_repo, "add", ".gitattributes", "version.txt", "main.c")
            git(parent_repo, "commit", "-m", "v1.0")
            git(parent_repo, "tag", "v1.0")
            # Match Arch makepkg (pacman 9548d6cc): disable export-subst and export-ignore when checksumming git archive.
            (parent_repo / ".git/info/attributes").write_text("* -export-subst -export-ignore\n", encoding="utf-8")
            parent_tar_sha256 = hashlib.sha256(
                subprocess.check_output(
                    ["git", "-c", "core.abbrev=no", "-C", str(parent_repo), "archive", "--format", "tar", "v1.0"],
                    env={**git_env, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
                )
            ).hexdigest()

            # 2. Local archlinuxarm/PKGBUILDs fixture with:
            #    - core/alarm-head at HEAD (1.0-1) with an ARM patch
            #    - core/alarm-hist at commit 1 (2.0-1) and HEAD moved ahead to 2.1-1!
            alarm_repo = tmp / "alarm-PKGBUILDs"
            alarm_repo.mkdir()
            git(alarm_repo, "init", "-b", "master")
            tarball_bytes = b"upstream-tarball-payload-for-alarm-and-gitlab"
            tarball_sha256 = hashlib.sha256(tarball_bytes).hexdigest()
            patch_bytes = b"--- a/foo\n+++ b/foo\n+arm64 fix\n"
            patch_sha256 = hashlib.sha256(patch_bytes).hexdigest()

            (alarm_repo / "core/alarm-head").mkdir(parents=True)
            (alarm_repo / "core/alarm-head/arm.patch").write_bytes(patch_bytes)
            (alarm_repo / "core/alarm-head/PKGBUILD").write_text(textwrap.dedent(f"""
                pkgname=alarm-head
                pkgver=1.0
                pkgrel=1
                arch=(aarch64)
                license=(GPL-2.0-only)
                source=("https://upstream.example/alarm-head-1.0.tar.gz" "arm.patch")
                sha256sums=("{tarball_sha256}" "{patch_sha256}")
            """), encoding="utf-8")

            (alarm_repo / "core/alarm-hist").mkdir(parents=True)
            (alarm_repo / "core/alarm-hist/old-arm.patch").write_bytes(patch_bytes)
            (alarm_repo / "core/alarm-hist/PKGBUILD").write_text(textwrap.dedent(f"""
                pkgname=alarm-hist
                pkgver=2.0
                pkgrel=1
                arch=(aarch64)
                license=(LGPL-2.1-or-later)
                source=("https://upstream.example/alarm-hist-2.0.tar.gz" "old-arm.patch")
                sha256sums=("{tarball_sha256}" "{patch_sha256}")
            """), encoding="utf-8")
            git(alarm_repo, "add", ".")
            git(alarm_repo, "commit", "-m", "core/alarm-hist to 2.0-1")
            hist_commit = git(alarm_repo, "rev-parse", "HEAD")

            # Advance alarm-hist HEAD to 2.1-1 so history lookup is exercised!
            (alarm_repo / "core/alarm-hist/PKGBUILD").write_text(textwrap.dedent(f"""
                pkgname=alarm-hist
                pkgver=2.1
                pkgrel=1
                arch=(aarch64)
                license=(LGPL-2.1-or-later)
                source=("https://upstream.example/alarm-hist-2.1.tar.gz")
                sha256sums=("{tarball_sha256}")
            """), encoding="utf-8")
            git(alarm_repo, "add", ".")
            git(alarm_repo, "commit", "-m", "core/alarm-hist to 2.1-1")

            # 3. GitLab package with intra-root REUSE symlink + pinned git + bare submodule!
            gl_git_pb = textwrap.dedent(f"""
                pkgname=gl-gitpkg
                epoch=1
                pkgver=1.0
                pkgrel=2
                arch=(x86_64)
                license=(GPL-3.0-or-later)
                source=(
                  "parent::git+file://{parent_repo}?signed#tag=v1.0"
                  "submod::git+file://{sub_repo}"
                )
                sha256sums=("{parent_tar_sha256}" "SKIP")
            """)
            gl_git_archive = make_tar_gz(
                {
                    "gl-gitpkg-1-1.0-2/PKGBUILD": gl_git_pb,
                    "gl-gitpkg-1-1.0-2/LICENSE": "0BSD\n",
                },
                symlinks={"gl-gitpkg-1-1.0-2/LICENSES/0BSD.txt": "../LICENSE"},
            )

            # 4. Official sources.archlinux.org fallback package (404 on GitLab -> resolved from sources!).
            fb_bytes = b"official-sources-fallback-tarball"
            fb_sha256 = hashlib.sha256(fb_bytes).hexdigest()
            fb_pb = textwrap.dedent(f"""
                pkgname=fallback-pkg
                pkgver=3.0
                pkgrel=1
                arch=(x86_64)
                license=(custom:vim)
                source=("https://dead-upstream.example/fb-3.0.tar.gz")
                sha256sums=("{fb_sha256}")
            """)
            fb_src_archive = make_tar_gz({
                "fallback-pkg/PKGBUILD": fb_pb,
                "fallback-pkg/fb-3.0.tar.gz": fb_bytes,
            })

            # 5. Local makepkg --allsource package.
            local_dir = tmp / "local-sources"
            local_dir.mkdir()
            local_pb = textwrap.dedent("""
                pkgname=headless-btop
                pkgver=1.4.8
                pkgrel=1
                arch=(aarch64)
                license=(Apache-2.0)
            """)
            (local_dir / "headless-btop-1.4.8-1.src.tar.gz").write_bytes(
                make_tar_gz({"headless-btop/PKGBUILD": local_pb})
            )

            # Mock HTTP routes.
            routes = {
                "https://gitlab.example/packages/gl-gitpkg/-/archive/1-1.0-2/gl-gitpkg-1-1.0-2.tar.gz": gl_git_archive,
                "https://upstream.example/alarm-head-1.0.tar.gz": tarball_bytes,
                "https://upstream.example/alarm-hist-2.0.tar.gz": tarball_bytes,
                "https://sources.example/packages/fallback-pkg-3.0-1.src.tar.gz": fb_src_archive,
            }

            def fake_get_bytes(url: str) -> bytes:
                if url in routes:
                    return routes[url]
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

            def fake_download(url: str, dest: Path) -> None:
                dest.write_bytes(fake_get_bytes(url))

            manifest = tmp / "pacman.tsv"
            manifest.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "alarm-head\t1.0-1\tGPL-2.0-only\thttps://example.org\talarm-head\t100\tcore\taarch64\n"
                "alarm-hist\t2.0-1\tLGPL-2.1-or-later\thttps://example.org\talarm-hist\t100\tcore\taarch64\n"
                "gl-gitpkg\t1:1.0-2\tGPL-3.0-or-later\thttps://example.org\tgl-gitpkg\t100\textra\taarch64\n"
                "fallback-pkg\t3.0-1\tcustom:vim\thttps://example.org\tfallback-pkg\t100\textra\taarch64\n"
                "headless-btop\t1.4.8-1\tApache-2.0\thttps://example.org\theadless-btop\t100\tlocal\taarch64\n"
                "headless-phone-system\t0.7.0-1\tAGPL-3.0-only\thttps://github.com/dbech/headless-phone\theadless-phone-system\t100\theadless-phone\tany\n"
                "headless-phone-kernel-raven\t0.7.0-1\tGPL-2.0-only\thttps://github.com/dbech/headless-phone\theadless-phone-kernel-raven\t100\theadless-phone\taarch64\n"
                "permissive-mit\t9.0-1\tMIT\thttps://example.org\tpermissive-mit\t100\tcore\taarch64\n"
                "linux-firmware-realtek\t20261224-1\tLicenseRef-WHENCE; LicenseRef-rtlwifi-firmware\thttps://example.org\tlinux-firmware\t100\tcore\tany\n",
                encoding="utf-8",
            )

            out1 = tmp / "out1"
            out2 = tmp / "out2"
            common_kwargs = dict(
                alarm_repo=str(alarm_repo),
                gitlab_base_url="https://gitlab.example/packages",
                sources_base_url="https://sources.example/packages",
                allow_local_vcs=True,
                jobs=2,
                http_get_bytes=fake_get_bytes,
                http_download_file=fake_download,
            )
            res1 = collect_arch_sources.collect("raven", manifest, out1, local_dir, **common_kwargs)
            res2 = collect_arch_sources.collect("raven", manifest, out2, local_dir, **common_kwargs)

            self.assertEqual(res1["archived"], 5)
            self.assertEqual(res1["classifications"], {
                "local": 1, "first-party": 2, "copyleft": 3, "custom-archived": 1, "permissive": 1, "firmware": 1,
            })
            self.assertEqual(res1["origins"], {
                "arch-gitlab": 1, "archlinuxarm/PKGBUILDs": 2, "local": 1, "sources.archlinux.org": 1,
            })
            # Byte-identical deterministic archive output!
            self.assertEqual(res1["archives"][0]["sha256"], res2["archives"][0]["sha256"])

            arch_tar = Path(res1["archives"][0]["path"])
            self.assertEqual(arch_tar.name, "rootfs-arch-source-raven.tar")
            with tarfile.open(arch_tar, mode="r:") as tf:
                names = set(tf.getnames())
                self.assertIn("MANIFEST.json", names)
                self.assertIn("packages/alarm-head-1.0-1/arm.patch", names)
                self.assertIn("packages/alarm-hist-2.0-1/old-arm.patch", names)
                self.assertIn("packages/gl-gitpkg-1_1.0-2/parent-v1.0.tar.zst", names)
                self.assertIn(f"packages/gl-gitpkg-1_1.0-2/submod-{sub_commit[:12]}.tar.zst", names)
                self.assertIn("packages/gl-gitpkg-1_1.0-2/LICENSES/0BSD.txt", names)
                self.assertIn("packages/fallback-pkg-3.0-1/fb-3.0.tar.gz", names)
                self.assertIn("packages/headless-btop-1.4.8-1/headless-btop-1.4.8-1.src.tar.gz", names)
                # Permissive & non-copyleft firmware were skipped.
                self.assertFalse(any("permissive-mit" in n for n in names))
                self.assertFalse(any("linux-firmware" in n for n in names))
                meta = json.loads(tf.extractfile("packages/alarm-hist-2.0-1/SOURCE-METADATA.json").read())
                self.assertEqual(meta["origin_ref"], f"{hist_commit}:core/alarm-hist")

            report_text = Path(res1["report"]).read_text(encoding="utf-8")
            self.assertNotIn(collect_arch_sources.LOCAL_DEV_ONLY_MARKER, report_text)
            self.assertIn(f"{res1['archives'][0]['sha256']}  rootfs-arch-source-raven.tar", report_text)
            self.assertIn("linux-firmware-realtek", report_text)
            self.assertIn("permissive-mit", report_text)

            # Multi-part splitting when max_archive_bytes is smaller than combined payload.
            out_split = tmp / "out-split"
            split_limit = max(35_000, res1["archives"][0]["size"] - 8_192)
            res_split = collect_arch_sources.collect(
                "raven", manifest, out_split, local_dir, max_archive_bytes=split_limit, **common_kwargs
            )
            self.assertGreaterEqual(len(res_split["archives"]), 2)
            for a in res_split["archives"]:
                self.assertLessEqual(a["size"], split_limit)
            self.assertEqual(res_split["archives"][0]["name"], "rootfs-arch-source-raven-part01.tar")
            self.assertEqual(res_split["archives"][1]["name"], "rootfs-arch-source-raven-part02.tar")
            split_report = Path(res_split["report"]).read_text(encoding="utf-8")
            for a in res_split["archives"]:
                self.assertIn(f"{a['sha256']}  {a['name']}", split_report)

            # Fail-closed #1: checksum mismatch on upstream tarball.
            bad_routes = {**routes, "https://upstream.example/alarm-head-1.0.tar.gz": b"tampered"}

            def fake_bad_get(url: str) -> bytes:
                if url in bad_routes:
                    return bad_routes[url]
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "checksum mismatch"):
                collect_arch_sources.collect(
                    "raven", manifest, tmp / "fail-sum", local_dir,
                    **{**common_kwargs, "http_get_bytes": fake_bad_get,
                       "http_download_file": lambda u, d: d.write_bytes(fake_bad_get(u))},
                )

            # Fail-closed #2: ALARM override missing requested version refuses to silently fall back.
            m_bad_alarm = tmp / "bad-alarm.tsv"
            m_bad_alarm.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "alarm-hist\t9.9-1\tLGPL-2.1-or-later\thttps://example.org\talarm-hist\t100\tcore\taarch64\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "no commit matched exact version"):
                collect_arch_sources.collect("raven", m_bad_alarm, tmp / "fail-alarm", None, **common_kwargs)

            # Fail-closed #3: GitLab version mismatch inside PKGBUILD.
            m_bad_gl = tmp / "bad-gl.tsv"
            m_bad_gl.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "wrongver\t2.0-1\tGPL-2.0-only\thttps://example.org\twrongver\t100\textra\taarch64\n",
                encoding="utf-8",
            )
            wrong_gl_tar = make_tar_gz({
                "wrongver-2.0-1/PKGBUILD": "pkgname=wrongver\npkgver=1.9\npkgrel=1\narch=(x86_64)\nlicense=(GPL-2.0-only)\n"
            })
            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "version mismatch"):
                collect_arch_sources.collect(
                    "raven", m_bad_gl, tmp / "fail-gl", None,
                    **{**common_kwargs,
                       "http_get_bytes": lambda u: wrong_gl_tar if "wrongver" in u else fake_get_bytes(u)},
                )

            # Fail-closed #4: symlink escape in archive is rejected.
            evil_tar = make_tar_gz(
                {"evil-1.0-1/PKGBUILD": "pkgname=evil\npkgver=1.0\npkgrel=1\n"},
                symlinks={"evil-1.0-1/escape": "../../etc/passwd"},
            )
            with tarfile.open(fileobj=io.BytesIO(evil_tar), mode="r:gz") as tf:
                with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "symlink escapes"):
                    collect_arch_sources._safe_extract_tar(tf, tmp / "evil-out", strip_components=1)

            # Fail-closed #5: floating git #branch= and unpinned bare git+ submodule fail closed.
            m_branch = tmp / "bad-branch.tsv"
            m_branch.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "floatpkg\t1.0-1\tGPL-2.0-only\thttps://example.org\tfloatpkg\t100\textra\taarch64\n",
                encoding="utf-8",
            )
            branch_tar = make_tar_gz({
                "floatpkg-1.0-1/PKGBUILD": (
                    f"pkgname=floatpkg\npkgver=1.0\npkgrel=1\narch=(x86_64)\nlicense=(GPL-2.0-only)\n"
                    f"source=('git+file://{parent_repo}#branch=main')\nsha256sums=('SKIP')\n"
                )
            })
            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "floating git #branch"):
                collect_arch_sources.collect(
                    "raven", m_branch, tmp / "fail-branch", None,
                    **{**common_kwargs,
                       "http_get_bytes": lambda u: branch_tar if "floatpkg" in u else fake_get_bytes(u)},
                )

            bare_tar = make_tar_gz({
                "floatpkg-1.0-1/PKGBUILD": (
                    f"pkgname=floatpkg\npkgver=1.0\npkgrel=1\narch=(x86_64)\nlicense=(GPL-2.0-only)\n"
                    f"source=('git+file://{sub_repo}')\nsha256sums=('SKIP')\n"
                )
            })
            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "refusing floating HEAD"):
                collect_arch_sources.collect(
                    "raven", m_branch, tmp / "fail-bare", None,
                    **{**common_kwargs,
                       "http_get_bytes": lambda u: bare_tar if "floatpkg" in u else fake_get_bytes(u)},
                )

            # GNU mirror preference + audited pinned sunset git fallback + restricted PKGBUILD sandbox.
            self.assertEqual(
                collect_arch_sources._fallback_urls_for("https://ftp.gnu.org/gnu/which/which-2.26.tar.gz"),
                ["https://ftpmirror.gnu.org/which/which-2.26.tar.gz", "https://ftp.gnu.org/gnu/which/which-2.26.tar.gz"],
            )
            self.assertEqual(
                collect_arch_sources._fallback_urls_for("https://ftp.gnu.org/pub/gnu/sed/sed-4.10.tar.xz"),
                ["https://ftpmirror.gnu.org/sed/sed-4.10.tar.xz", "https://ftp.gnu.org/pub/gnu/sed/sed-4.10.tar.xz"],
            )
            self.assertEqual(
                collect_arch_sources._fallback_urls_for("https://gmplib.org/download/gmp/gmp-6.3.0.tar.lz"),
                [
                    "https://ftpmirror.gnu.org/gmp/gmp-6.3.0.tar.lz",
                    "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.lz",
                    "https://gmplib.org/download/gmp/gmp-6.3.0.tar.lz",
                ],
            )
            self.assertEqual(
                collect_arch_sources._fallback_urls_for("https://www.nano-editor.org/dist/v9/nano-9.4.tar.xz"),
                [
                    "https://ftpmirror.gnu.org/nano/nano-9.4.tar.xz",
                    "https://ftp.gnu.org/gnu/nano/nano-9.4.tar.xz",
                    "https://www.nano-editor.org/dist/v9/nano-9.4.tar.xz",
                ],
            )

            # Checksum-verified mirror failover: if the first mirror returns HTTP 200 with
            # corrupt/HTML bytes (e.g., CDN challenge page), the collector must fall through
            # to the next mirror and succeed once checksums match.
            gmp_bytes = b"authentic-gmp-tarball-bytes"
            gmp_sha256 = hashlib.sha256(gmp_bytes).hexdigest()
            gmp_sig = b"\x89\x01\x73\x04" + (b"\xaa" * 60)
            nano_bytes = b"authentic-nano-tarball-bytes"
            nano_sha256 = hashlib.sha256(nano_bytes).hexdigest()
            nano_asc = b"-----BEGIN PGP SIGNATURE-----\nfakebody\n-----END PGP SIGNATURE-----\n"
            nano_asc_df_url = collect_arch_sources._gentoo_distfiles_url(
                "https://distfiles.example/distfiles", "nano-9.4.tar.xz.asc"
            )
            m_mirrors = tmp / "mirrors.tsv"
            m_mirrors.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "gmp\t6.3.0-3\tGPL-2.0-or-later\thttps://gmplib.org/\tgmp\t100\tcore\taarch64\n"
                "nano\t9.4-1\tGPL-3.0-or-later\thttps://www.nano-editor.org\tnano\t100\tcore\taarch64\n",
                encoding="utf-8",
            )
            gmp_gl = make_tar_gz({
                "gmp-6.3.0-3/PKGBUILD": (
                    "pkgname=gmp\npkgver=6.3.0\npkgrel=3\narch=(x86_64)\nlicense=(GPL-2.0-or-later)\n"
                    "source=('https://gmplib.org/download/gmp/gmp-6.3.0.tar.lz' "
                    "'https://gmplib.org/download/gmp/gmp-6.3.0.tar.lz.sig')\n"
                    f"sha256sums=('{gmp_sha256}' 'SKIP')\n"
                )
            })
            nano_gl = make_tar_gz({
                "nano-9.4-1/PKGBUILD": (
                    "pkgname=nano\npkgver=9.4\npkgrel=1\narch=(x86_64)\nlicense=(GPL-3.0-or-later)\n"
                    "source=('https://www.nano-editor.org/dist/v9/nano-9.4.tar.xz' "
                    "'https://www.nano-editor.org/dist/v9/nano-9.4.tar.xz.asc')\n"
                    f"sha256sums=('{nano_sha256}' 'SKIP')\n"
                )
            })
            mirror_routes = {
                "https://gitlab.example/packages/gmp/-/archive/6.3.0-3/gmp-6.3.0-3.tar.gz": gmp_gl,
                "https://gitlab.example/packages/nano/-/archive/9.4-1/nano-9.4-1.tar.gz": nano_gl,
                # First GMP mirror serves bogus HTML with HTTP 200; second mirror serves genuine bytes.
                "https://ftpmirror.gnu.org/gmp/gmp-6.3.0.tar.lz": b"<html>rate limited</html>",
                "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.lz": gmp_bytes,
                "https://ftpmirror.gnu.org/gmp/gmp-6.3.0.tar.lz.sig": b"<html>not a pgp sig</html>",
                "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.lz.sig": gmp_sig,
                # Nano tarball from GNU mirror; nano-editor.org is down so .asc comes from Gentoo distfiles.
                "https://ftpmirror.gnu.org/nano/nano-9.4.tar.xz": nano_bytes,
                nano_asc_df_url: nano_asc,
            }

            def mirror_get(url: str) -> bytes:
                if url in mirror_routes:
                    return mirror_routes[url]
                if urllib.parse.urlparse(url).hostname == "www.nano-editor.org":
                    raise TimeoutError("simulated upstream timeout")
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

            res_mirrors = collect_arch_sources.collect(
                "raven",
                m_mirrors,
                tmp / "out-mirrors",
                None,
                **{
                    **common_kwargs,
                    "distfiles_base_url": "https://distfiles.example/distfiles",
                    "http_get_bytes": mirror_get,
                    "http_download_file": lambda u, d: d.write_bytes(mirror_get(u)),
                },
            )
            self.assertEqual(res_mirrors["archived"], 2)
            with tarfile.open(res_mirrors["archives"][0]["path"], mode="r:") as tf:
                names_m = set(tf.getnames())
                self.assertIn("packages/gmp-6.3.0-3/gmp-6.3.0.tar.lz", names_m)
                self.assertIn("packages/gmp-6.3.0-3/gmp-6.3.0.tar.lz.sig", names_m)
                self.assertIn("packages/nano-9.4-1/nano-9.4.tar.xz", names_m)
                self.assertIn("packages/nano-9.4-1/nano-9.4.tar.xz.asc", names_m)
                self.assertEqual(tf.extractfile("packages/gmp-6.3.0-3/gmp-6.3.0.tar.lz").read(), gmp_bytes)
                self.assertEqual(tf.extractfile("packages/nano-9.4-1/nano-9.4.tar.xz.asc").read(), nano_asc)

            # Unchecksummed signature with HTML content on all mirrors must fail closed.
            bad_sig_routes = {
                **mirror_routes,
                "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.lz.sig": b"<html>still html</html>",
                nano_asc_df_url: b"<html>not a signature</html>",
            }

            def bad_sig_get(url: str) -> bytes:
                if url in bad_sig_routes:
                    return bad_sig_routes[url]
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "valid OpenPGP signature"):
                collect_arch_sources.collect(
                    "raven",
                    m_mirrors,
                    tmp / "fail-badsig",
                    None,
                    **{
                        **common_kwargs,
                        "distfiles_base_url": "https://distfiles.example/distfiles",
                        "http_get_bytes": bad_sig_get,
                        "http_download_file": lambda u, d: d.write_bytes(bad_sig_get(u)),
                    },
                )

            # Generic unchecksummed signature filename without pkgbase must NOT query Gentoo distfiles.
            generic_df_queried: list[str] = []
            m_generic = tmp / "generic-sig.tsv"
            m_generic.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "myproj\t1.0-1\tGPL-2.0-only\thttps://example.org\tmyproj\t100\textra\taarch64\n",
                encoding="utf-8",
            )
            generic_gl = make_tar_gz({
                "myproj-1.0-1/PKGBUILD": (
                    "pkgname=myproj\npkgver=1.0\npkgrel=1\narch=(x86_64)\nlicense=(GPL-2.0-only)\n"
                    "source=('https://example.org/v1.0.tar.gz' 'https://example.org/v1.0.tar.gz.asc')\n"
                    f"sha256sums=('{gmp_sha256}' 'SKIP')\n"
                )
            })

            def generic_get(url: str) -> bytes:
                if urllib.parse.urlparse(url).hostname == "distfiles.example":
                    generic_df_queried.append(url)
                    return nano_asc
                if "myproj-1.0-1.tar.gz" in url:
                    return generic_gl
                if url == "https://example.org/v1.0.tar.gz":
                    return gmp_bytes
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "failed to download"):
                collect_arch_sources.collect(
                    "raven",
                    m_generic,
                    tmp / "fail-generic-sig",
                    None,
                    **{
                        **common_kwargs,
                        "distfiles_base_url": "https://distfiles.example/distfiles",
                        "http_get_bytes": generic_get,
                        "http_download_file": lambda u, d: d.write_bytes(generic_get(u)),
                    },
                )
            self.assertEqual(generic_df_queried, [])

            # Verify _detect_hg_version parses legacy vs modern Mercurial output cleanly.
            fake_hg = tmp / "fake-hg"
            fake_hg.write_text("#!/bin/sh\necho 'Mercurial Distributed SCM (version 6.7.2)'\n", encoding="utf-8")
            fake_hg.chmod(0o755)
            self.assertEqual(collect_arch_sources._detect_hg_version(str(fake_hg)), (6, 7, 2))
            self.assertLess(collect_arch_sources._detect_hg_version(str(fake_hg)), collect_arch_sources.MIN_ARCH_HG_VERSION)
            fake_hg.write_text("#!/bin/sh\necho 'Mercurial Distributed SCM (version 7.2.6)'\n", encoding="utf-8")
            self.assertEqual(collect_arch_sources._detect_hg_version(str(fake_hg)), (7, 2, 6))
            self.assertGreaterEqual(collect_arch_sources._detect_hg_version(str(fake_hg)), collect_arch_sources.MIN_ARCH_HG_VERSION)
            # parse_pkgbuild restricted sandbox blocks external commands, redirection, PATH mutation, and cd.
            for bad_pb in (
                "pkgname=bad\npkgver=1\npkgrel=1\n/bin/echo pwned\n",
                "pkgname=bad\npkgver=1\npkgrel=1\necho pwn > /tmp/should-not-write\n",
                "pkgname=bad\npkgver=1\npkgrel=1\nPATH=/usr/bin\n",
                "pkgname=bad\npkgver=1\npkgrel=1\ncd /tmp\n",
            ):
                with self.assertRaises(collect_arch_sources.SourceCollectionError):
                    collect_arch_sources.parse_pkgbuild(bad_pb, label="sandbox-test")

            # GNU bootstrap.conf GNULIB_REVISION pin (e.g. inetutils): pins bare gnulib git+ source
            # without .gitmodules, while rejecting non-gnulib bare git+ sources.
            gnulib_repo = tmp / "gnulib"
            gnulib_repo.mkdir()
            git(gnulib_repo, "init", "-b", "main")
            (gnulib_repo / "gnulib-tool").write_text("v1\n", encoding="utf-8")
            git(gnulib_repo, "add", ".")
            git(gnulib_repo, "commit", "-m", "gnulib pinned commit")
            gnulib_pinned = git(gnulib_repo, "rev-parse", "HEAD")
            (gnulib_repo / "gnulib-tool").write_text("v2-later\n", encoding="utf-8")
            git(gnulib_repo, "add", ".")
            git(gnulib_repo, "commit", "-m", "gnulib later commit")

            gnu_parent = tmp / "gnu-parent"
            gnu_parent.mkdir()
            git(gnu_parent, "init", "-b", "main")
            (gnu_parent / "bootstrap.conf").write_text(
                f"# GNU bootstrap config\nGNULIB_REVISION={gnulib_pinned}\n",
                encoding="utf-8",
            )
            (gnu_parent / "main.c").write_text("int main(void){return 0;}\n", encoding="utf-8")
            git(gnu_parent, "add", ".")
            git(gnu_parent, "commit", "-m", "release v2.8")
            git(gnu_parent, "tag", "v2.8")
            gnu_parent_sha = hashlib.sha256(
                subprocess.check_output(
                    ["git", "-c", "core.abbrev=no", "-C", str(gnu_parent), "archive", "--format", "tar", "v2.8"]
                )
            ).hexdigest()

            m_gnu = tmp / "gnu-bootstrap.tsv"
            m_gnu.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "gnupkg\t2.8-1\tGPL-3.0-or-later\thttps://gnu.org\tgnupkg\t100\tcore\taarch64\n",
                encoding="utf-8",
            )
            gnu_tar = make_tar_gz({
                "gnupkg-2.8-1/PKGBUILD": (
                    f"pkgname=gnupkg\npkgver=2.8\npkgrel=1\narch=(x86_64)\nlicense=(GPL-3.0-or-later)\n"
                    f"source=('git+file://{gnu_parent}#tag=v2.8' 'git+file://{gnulib_repo}')\n"
                    f"sha256sums=('{gnu_parent_sha}' 'SKIP')\n"
                )
            })
            res_gnu = collect_arch_sources.collect(
                "raven", m_gnu, tmp / "out-gnu", None,
                **{**common_kwargs, "http_get_bytes": lambda u: gnu_tar if "gnupkg" in u else fake_get_bytes(u)},
            )
            with tarfile.open(res_gnu["archives"][0]["path"], mode="r:") as tf:
                names_gnu = set(tf.getnames())
                self.assertIn(f"packages/gnupkg-2.8-1/gnulib-{gnulib_pinned[:12]}.tar.zst", names_gnu)
                meta_gnu = json.loads(tf.extractfile("packages/gnupkg-2.8-1/SOURCE-METADATA.json").read())
                gnulib_entry = next(f for f in meta_gnu["files"] if f["filename"].startswith("gnulib-"))
                self.assertEqual(gnulib_entry["commit"], gnulib_pinned)
                self.assertEqual(gnulib_entry["pin_source"], "bootstrap.conf:GNULIB_REVISION")

            # A non-gnulib bare git+ source must NOT match bootstrap.conf:GNULIB_REVISION.
            non_gnulib_tar = make_tar_gz({
                "gnupkg-2.8-1/PKGBUILD": (
                    f"pkgname=gnupkg\npkgver=2.8\npkgrel=1\narch=(x86_64)\nlicense=(GPL-3.0-or-later)\n"
                    f"source=('git+file://{gnu_parent}#tag=v2.8' 'git+file://{sub_repo}')\n"
                    f"sha256sums=('{gnu_parent_sha}' 'SKIP')\n"
                )
            })
            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "refusing floating HEAD"):
                collect_arch_sources.collect(
                    "raven", m_gnu, tmp / "fail-nongnulib", None,
                    **{**common_kwargs, "http_get_bytes": lambda u: non_gnulib_tar if "gnupkg" in u else fake_get_bytes(u)},
                )

    def test_device_services_are_enabled_by_the_system_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            units = tmp / "overlay/etc/systemd/system"
            units.mkdir(parents=True)
            (units / "template@.service").write_text("[Install]\n")
            (units / "static.service").write_text("[Unit]\n")
            found = subprocess.run(
                [
                    "bash", "-euo", "pipefail", "-c",
                    'source packages/_pkg_common.sh; '
                    'pkg_stage_device_overlays debian "$1" "$3/a"; printf "%s\\n" "${DEVICE_SERVICES[@]}"; '
                    'pkg_stage_device_overlays debian "$2" "$3/b"; printf "%s\\n" "${DEVICE_SERVICES[@]}"',
                    "_", "devices/xun", tmp, tmp / "staged",
                ],
                check=True, cwd=ROOT, capture_output=True, text=True,
            ).stdout.split()
            self.assertEqual(found, ["xun-firmware.service"])
            for filename in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (tmp / filename).write_text("xun\n")

            def bundle(distro, *services):
                command = [sys.executable, ROOT / "rootfs/build_system_bundle.py", "--distro", distro, "--device", "xun",
                           "--conf-stage", tmp, "--output-tar", tmp / "bundle.tar.zst",
                           "--output-manifest", tmp / "installed.json",
                           "--extra-overlay-dir", ROOT / "devices/xun/overlay"]
                for service in services:
                    command += ["--enable-service", service]
                result = subprocess.run(
                    command, capture_output=True, text=True,
                    env={**os.environ, "HEADLESS_ZSTD_LEVEL": os.environ.get("HEADLESS_ZSTD_LEVEL", "1")},
                )
                return result, json.loads((tmp / "installed.json").read_text())["default_enabled_services"]

            expected_base = {
                "debian": [
                    "firstboot-setup.service",
                    "mount-vendor.service",
                    "mark-boot-ok.service",
                    "usb-role.service",
                    "charge-limit.service",
                    "brownout-guard.service",
                    "apt-repo-sync.service",
                ],
                "arch": [
                    "firstboot-setup.service",
                    "mount-vendor.service",
                    "mark-boot-ok.service",
                    "usb-role.service",
                    "charge-limit.service",
                    "brownout-guard.service",
                    "pacman-repo-sync.service",
                ],
            }
            for distro in ("debian", "arch"):
                with self.subTest(distro=distro):
                    base = expected_base[distro]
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
                        "etc/systemd/system/frigate-test.service",
                        "etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg"):
                (extra / rel).parent.mkdir(parents=True, exist_ok=True)
                (extra / rel).write_text("override\n")
            archive = tmp / "bundle.tar.zst"
            installed = tmp / "installed.json"
            fast_env = {**os.environ, "HEADLESS_ZSTD_LEVEL": os.environ.get("HEADLESS_ZSTD_LEVEL", "1")}
            subprocess.run([sys.executable, ROOT / "rootfs/build_system_bundle.py", "--distro", "arch",
                            "--device", "xun", "--conf-stage", tmp, "--output-tar", archive,
                            "--output-manifest", installed, "--extra-overlay-dir", ARCH / "overlay",
                            "--extra-overlay-dir", extra], check=True, capture_output=True, env=fast_env)
            manifest = json.loads(subprocess.check_output(["tar", "--zstd", "-xOf", archive, "system-manifest.json"]))
            self.assertEqual(manifest["schema_version"], 2)
            self.assertEqual(manifest["distro"], "arch")
            installed_doc = json.loads(installed.read_text())
            self.assertEqual(installed_doc["schema_version"], 2)
            self.assertEqual(installed_doc["distro"], "arch")
            # Debian system bundles keep schema_version=1 for legacy updater compatibility.
            deb_archive = tmp / "bundle-debian.tar.zst"
            deb_installed = tmp / "installed-debian.json"
            subprocess.run([sys.executable, ROOT / "rootfs/build_system_bundle.py", "--distro", "debian",
                            "--device", "xun", "--conf-stage", tmp, "--output-tar", deb_archive,
                            "--output-manifest", deb_installed], check=True, capture_output=True, env=fast_env)
            deb_manifest = json.loads(subprocess.check_output(["tar", "--zstd", "-xOf", deb_archive, "system-manifest.json"]))
            self.assertEqual(deb_manifest["schema_version"], 1)
            self.assertEqual(deb_manifest["distro"], "debian")
            self.assertEqual(json.loads(deb_installed.read_text())["schema_version"], 1)
            for key in ("default_enabled_services", "live_restart_services"):
                self.assertNotIn("apt-repo-sync.service", manifest[key])
                self.assertIn("pacman-repo-sync.service", manifest[key])
            files = {entry["path"]: entry for entry in manifest["files"]}
            for path in files:
                for token in ("/apt/", "apt-repo-sync", "NetworkManager/conf.d", "ucm2", "sleep.conf.d",
                              "frigate-", "kde-desktop-"):
                    self.assertNotIn(token, path)
            self.assertIn("/usr/local/bin/hw-status", files)
            self.assertIn("/etc/systemd/system/pacman-init.service", files)
            self.assertIn("/etc/systemd/system/pacman-repo-sync.service", files)
            self.assertEqual(files["/usr/local/sbin/pacman-repo-sync"]["mode"], "0755")
            self.assertIn("/etc/headless-phone/pacman/headless-phone.asc", files)
            self.assertIn("/etc/headless-phone/pacman/headless-phone.conf", files)
            self.assertIn("/etc/headless-phone/pacman/headless-phone-trusted", files)
            self.assertEqual(files["/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg"]["sha256"],
                             hashlib.sha256(b"override\n").hexdigest())
            with self.assertRaisesRegex(RuntimeError, "violates os-upgrade policy"):
                build_system_bundle.build_system_bundle(device="xun", distro="arch", git_sha="local", version="v1",
                                                       overlay_dir=extra, conf_stage=tmp, output_tar=archive)

    def test_raven_zram_modprobe_reaches_arch_ota_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for filename in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (tmp / filename).write_text("raven\n")
            archive = tmp / "bundle.tar.zst"
            build_system_bundle.build_system_bundle(
                device="raven",
                distro="arch",
                git_sha="local",
                version="v1",
                overlay_dir=ROOT / "rootfs/overlay",
                extra_overlay_dirs=[ARCH / "overlay", ROOT / "devices/raven/overlay"],
                conf_stage=tmp,
                output_tar=archive,
            )
            manifest = json.loads(subprocess.check_output(["tar", "--zstd", "-xOf", archive, "system-manifest.json"]))
            paths = {entry["path"]: entry for entry in manifest["files"]}
            self.assertIn("/etc/modprobe.d/10-zram-gs.conf", paths)
            self.assertEqual(paths["/etc/modprobe.d/10-zram-gs.conf"]["mode"], "0644")


    def test_bug290_069_125_120_121_141_shell_hardening_regressions(self):
        pkg_common = ROOT / "packages/_pkg_common.sh"

        # BUG069: pkg_fetch_verify_btop_tarball rejects tampered cached file & re-fetches cleanly
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            payload = b"upstream-btop-tarball-bytes"
            sha = hashlib.sha256(payload).hexdigest()
            src_file = tmp / "server.tar.gz"
            src_file.write_bytes(payload)
            work_dir = tmp / "work"
            work_dir.mkdir()
            cache_dir = tmp / "cache"
            cache_dir.mkdir()
            poisoned = cache_dir / "btop-1.4.8.tar.gz"
            poisoned.write_bytes(b"POISONED-CACHE")
            res = subprocess.run(
                [
                    "bash", "-c",
                    'set -euo pipefail; source "$1"; TARBALL_CACHE="$5" pkg_fetch_verify_btop_tarball "$2" "$3" "$4" "$6"',
                    "_", str(pkg_common), str(work_dir), "1.4.8", f"file://{src_file}", str(cache_dir), sha,
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual((work_dir / "btop-1.4.8.tar.gz").read_bytes(), payload)
            self.assertEqual(poisoned.read_bytes(), payload)

    def test_bug126_to_138_collect_arch_sources_regressions(self):
        # BUG126: reject leading '-' and non-hex #commit= values on git VCS entries
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            collector = collect_arch_sources.ArchSourceCollector(
                work_dir=tmp / "work",
                alarm_repo=str(tmp / "unused"),
                gitlab_base_url="https://gitlab.example/packages",
                sources_base_url="https://sources.example/packages",
                allow_local_vcs=True,
            )
            fake_repo = tmp / "fake.git"
            fake_repo.mkdir()
            lock = collect_arch_sources.threading.Lock()
            for bad_kind, bad_val in (
                ("commit", "--upload-pack=id"),
                ("commit", "not-a-hex-sha"),
                ("tag", "--upload-pack=id"),
            ):
                with self.assertRaises(collect_arch_sources.SourceCollectionError):
                    collector._fetch_git_ref(fake_repo, lock, bad_kind, bad_val, "evil-pkg")

        # BUG129: _parse_retry_after_seconds handles None, numeric, negative, clamping, and HTTP-date
        self.assertEqual(collect_arch_sources._parse_retry_after_seconds(None, 2.5), 2.5)
        self.assertEqual(collect_arch_sources._parse_retry_after_seconds({"Retry-After": "5"}, 2.5), 5.0)
        self.assertEqual(collect_arch_sources._parse_retry_after_seconds({"Retry-After": "-3"}, 2.5), 0.0)
        self.assertEqual(collect_arch_sources._parse_retry_after_seconds({"Retry-After": "9999"}, 2.5), 30.0)
        self.assertEqual(collect_arch_sources._parse_retry_after_seconds({"Retry-After": "garbage"}, 2.5), 2.5)
        self.assertEqual(
            collect_arch_sources._parse_retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, 2.5),
            0.0,
        )

        # BUG131 + BUG134: _static_pkgbuild_version_hint ignores indented overrides, bails on +=, omits epoch=0
        self.assertEqual(
            collect_arch_sources._static_pkgbuild_version_hint("epoch=0\npkgver=1.2.3\npkgrel=4\n"),
            "1.2.3-4",
        )
        self.assertIsNone(
            collect_arch_sources._static_pkgbuild_version_hint("pkgver=1.2.3\npkgrel=4\nif true; then\n  epoch=1\nfi\n")
        )
        self.assertIsNone(
            collect_arch_sources._static_pkgbuild_version_hint("pkgver=1.2.3\npkgrel=4\npkgrel+=.1\n")
        )

        # BUG135: '::' only splits rename prefix when it occurs before any '/'
        parsed_pb = collect_arch_sources.ParsedPkgbuild(
            pkgbase="demo",
            full_version="1.0-1",
            arch=("aarch64",),
            source=("https://example.org/path/foo::bar-1.0.tar.gz", "renamed.tar.gz::https://example.org/a.tar.gz"),
            source_aarch64=(),
            checksums={},
            checksums_aarch64={},
            raw_text="",
        )
        parsed_entries = collect_arch_sources.parse_source_entries(parsed_pb)
        self.assertEqual(parsed_entries[0].url, "https://example.org/path/foo::bar-1.0.tar.gz")
        self.assertEqual(parsed_entries[0].dest, "foo::bar-1.0.tar.gz")
        self.assertEqual(parsed_entries[1].dest, "renamed.tar.gz")
        self.assertEqual(parsed_entries[1].url, "https://example.org/a.tar.gz")

        # BUG127: ensure_alarm_repo refreshes persistent --work-dir clones when upstream advances
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            upstream = tmp / "alarm-up"
            upstream.mkdir()
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
            }
            subprocess.run(["git", "init", "-q", "-b", "master", str(upstream)], check=True, env=env)
            (upstream / "core/foo").mkdir(parents=True)
            (upstream / "core/foo/PKGBUILD").write_text("pkgname=foo\npkgver=1.0\npkgrel=1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(upstream), "add", "."], check=True, env=env)
            subprocess.run(["git", "-C", str(upstream), "commit", "-qm", "v1"], check=True, env=env)
            work = tmp / "work"
            c1 = collect_arch_sources.ArchSourceCollector(
                work_dir=work, alarm_repo=str(upstream),
                gitlab_base_url="https://g", sources_base_url="https://s", allow_local_vcs=True,
            )
            c1.ensure_alarm_repo()
            self.assertIn("foo", c1._alarm_index)
            self.assertNotIn("bar", c1._alarm_index)
            # Push new package commit to upstream and run fresh collector against SAME work_dir!
            (upstream / "core/bar").mkdir(parents=True)
            (upstream / "core/bar/PKGBUILD").write_text("pkgname=bar\npkgver=1.0\npkgrel=1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(upstream), "add", "."], check=True, env=env)
            subprocess.run(["git", "-C", str(upstream), "commit", "-qm", "v2"], check=True, env=env)
            c2 = collect_arch_sources.ArchSourceCollector(
                work_dir=work, alarm_repo=str(upstream),
                gitlab_base_url="https://g", sources_base_url="https://s", allow_local_vcs=True,
            )
            c2.ensure_alarm_repo()
            self.assertIn("bar", c2._alarm_index)

        # BUG133 + BUG138: pack_source_archives preserves sibling device prefix archives & enforces single-pkg reserve
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "out"
            out.mkdir()
            sibling = out / "rootfs-arch-source-raven-pro.tar"
            sibling.write_bytes(b"sibling-device")
            stale = out / "rootfs-arch-source-raven-part01.tar"
            stale.write_bytes(b"stale-part")
            stage = tmp / "stage"
            stage.mkdir()
            (stage / "file.bin").write_bytes(b"x" * 2048)
            rec = collect_arch_sources.ArchivedPackageResult(
                pkgbase="demo", version="1.0-1", safe_dir_name="demo-1.0-1",
                classification="copyleft", origin="local", origin_ref="local", origin_url="",
                binaries=["demo"], licenses=["GPL-2.0-only"], files=["file.bin"], stage_dir=stage,
            )
            emitted = collect_arch_sources.pack_source_archives("raven", [rec], out, max_archive_bytes=200_000)
            self.assertEqual(len(emitted), 1)
            self.assertTrue(sibling.is_file(), "sibling device archive MUST NOT be deleted")
            self.assertFalse(stale.exists(), "stale part archive for exact device MUST be deleted")
            with self.assertRaisesRegex(collect_arch_sources.SourceCollectionError, "exceeds max_archive_bytes"):
                collect_arch_sources.pack_source_archives("raven", [rec], out, max_archive_bytes=10_000)

        # BUG136: --mode local-only validates licenses (fails closed on missing/malformed license) & forwards git_sha/repo_url
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bad_manifest = tmp / "bad.tsv"
            bad_manifest.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "unlicensed\t1.0-1\t\thttps://example.org\tunlicensed\t100\tcore\taarch64\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "missing license"):
                collect_arch_sources.collect(
                    "raven", bad_manifest, tmp / "out", None, mode="local-only",
                    git_sha="deadbeef", repo_url="https://example.org/repo",
                )
            bad_expr_manifest = tmp / "bad-expr.tsv"
            bad_expr_manifest.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "broken\t1.0-1\tGPL-2.0-only AND (\thttps://example.org\tbroken\t100\tcore\taarch64\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "license expression"):
                collect_arch_sources.collect("raven", bad_expr_manifest, tmp / "out-expr", None, mode="local-only")

            good_manifest = tmp / "good.tsv"
            good_manifest.write_text(
                "name\tversion\tlicenses\turl\tpkgbase\tbuilddate\trepo\tarch\n"
                "headless-btop\t1.4.8-1\tApache-2.0\thttps://example.org\theadless-btop\t100\theadless-phone\taarch64\n",
                encoding="utf-8",
            )
            res_loc = collect_arch_sources.collect(
                "raven", good_manifest, tmp / "out-ok", None, mode="local-only",
                git_sha="deadbeef1234", repo_url="https://example.org/custom-repo",
            )
            notice = Path(res_loc["report"]).read_text(encoding="utf-8")
            self.assertIn("https://example.org/custom-repo/tree/deadbeef1234/packages/btop", notice)


if __name__ == "__main__":
    unittest.main()
