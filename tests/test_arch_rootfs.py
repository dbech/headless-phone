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
import textwrap
import unittest

from rootfs import build_system_bundle
from rootfs.arch import collect_arch_sources

ROOT = Path(__file__).resolve().parents[1]
ARCH = ROOT / "rootfs/arch"
BTOP = ROOT / "packages/btop"


def lf_sha256(path):
    """Checksum of a file as Git stores it; Windows may check it out as CRLF."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def read_pkgbuild(path):
    """Let bash expand the variables and arrays of a PKGBUILD."""
    script = path.read_text(encoding="utf-8") + textwrap.dedent("""
        for name in pkgname pkgver arch license depends makedepends provides conflicts source sha256sums; do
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
            for arg in ("../flame", "a/b", "..", "not-a-device"):
                self.assertNotEqual(self.run_builder(arg, direct=direct).returncode, 0)
        for args in (("--distro", "invalid"), ("--distro",), ("flame", "raven")):
            self.assertNotEqual(self.run_builder(*args).returncode, 0)
        self.assertIn("invalid distro", self.run_builder("flame", DISTRO="bad").stderr)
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
        for device in ("flame", "raven"):
            with self.subTest(device=device):
                self.assertIn("modules archive", self.run_builder(device, DISTRO="arch").stderr)

    def test_arch_env_validation(self):
        for name, bad in (("BOOTSTRAP_MODE", "fake"), ("DEFAULT_USER", "bad:user"),
                          ("DEFAULT_PASS", "one\ntwo"), ("ROOTFS_SIZE", "-1"),
                          ("CI_JOBS", "0"), ("INSTALL_DOCKER", "yes"), ("INSTALL_BTOP", "yes"),
                          ("BUILD_TPU_RUNTIME", "yes"), ("BUILD_GNSS_RUNTIME", "2")):
            with self.subTest(name=name):
                result = self.run_builder("flame", direct=True, **{name: bad})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)

    def test_device_staging_and_vendor_policy(self):
        for distro in ("debian", "arch"):
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(["bash", "-c", """
                    source rootfs/build.sh
                    REPO_ROOT="$PWD"
                    DEFAULT_USER=operator
                    DEVICE=flame
                    load_device_profile
                    stage_device_config
                """], check=True, cwd=ROOT, env={**os.environ, "DISTRO": distro, "CONF_STAGE": td})
                d = Path(td)
                self.assertEqual((d / "distro").read_text(), distro + "\n")
                self.assertEqual((d / "distro").stat().st_mode & 0o777, 0o644)
                self.assertEqual((d / "factory-user").read_text(), "operator\n")
                self.assertIn(f"OS_DISTRO={distro}\n", (d / "device.conf").read_text())
                self.assertIn("BOOTCTRL_BACKEND=gpt-ab", (d / "bootctrl.conf").read_text())
                self.assertIn("QCOM_FIRMWARE_SUBDIR=qcom/sm8150/google/flame", (d / "vendor.conf").read_text())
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

        # Real Debian-verified profiles. The caller's environment cannot promote experimental Arch,
        # while Arch-verified profiles (flame, raven) receive their real bootctrl configuration.
        script = 'source rootfs/build.sh; REPO_ROOT="$PWD"; load_device_profile; stage_device_config'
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
        self.assertGreaterEqual(len(recipes), 3)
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
             '"$BTOP_UPSTREAM_TARBALL_URL" "$BTOP_UPSTREAM_TARBALL_SHA256"'],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )
        version, url, digest = output.stdout.split()
        recipe = read_pkgbuild(ARCH / "packages/btop/PKGBUILD")
        self.assertEqual(recipe["pkgver"], [version])
        self.assertEqual(recipe["provides"], [f"btop={version}"])
        self.assertEqual(recipe["conflicts"], ["btop"])
        self.assertEqual(recipe["source"][0], f"btop-{version}.tar.gz::{url}")
        self.assertEqual(recipe["sha256sums"][0], digest)
        # A new Debian patch has to reach the Arch package too.
        files = sorted(path.name for path in BTOP.glob("*/*") if path.parent.name in ("src", "patches"))
        self.assertEqual(sorted(recipe["source"][1:]), files)

    def test_device_recipes(self):
        def commits(recipe):
            return dict(source.split("#commit=") for source in recipe["source"] if source.startswith("git+"))

        flame = read_pkgbuild(ROOT / "devices/flame/arch/packages/qcom-userspace/PKGBUILD")
        self.assertEqual(commits(flame), {
            "git+https://github.com/linux-msm/qrtr.git": "29e36ae164389580a0f8ea7a7fdb728140ae978d",
            "git+https://github.com/linux-msm/rmtfs.git": "b30a3eb38f9af283f18dbd3c7755653efc52c094",
            "git+https://github.com/linux-msm/tqftpserv.git": "eb4b9a04ff92d2753ededf32cc3b6ed287f6e29b",
            "git+https://github.com/linux-msm/pd-mapper.git": "34ae9570a7ab70850c84ba65bcc6994a73eabc79",
        })
        for field in ("provides", "conflicts"):
            self.assertEqual(flame[field], ["qrtr", "rmtfs", "tqftpserv", "pd-mapper"])
        wpan = read_pkgbuild(ROOT / "devices/raven/arch/packages/wpan-tools/PKGBUILD")
        self.assertEqual(commits(wpan),
                         {"git+https://github.com/linux-wpan/wpan-tools.git": "91b0f038aef2f62cb6a222d190b887fdfd6bc164"})
        self.assertIn("libnl", wpan["depends"])

    def stage_build(self, device, tmp, **env):
        """Run the real builder with a fake compiler up to its first download; return its stage and OTA bundle."""
        out, captured, tools = tmp / "out", tmp / "captured", tmp / "tools"
        for path in (out / "boot", captured, tools):
            path.mkdir(parents=True)
        (out / "boot/modules-6.1.0-test.tar.zst").touch()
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
               "BOOTSTRAP_MODE": "unshare",
               "PATH": f"{tools}:{os.environ['PATH']}", **env}
        env.pop("CC", None)
        result = subprocess.run(["bash", str(ARCH / "build.sh"), device], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 22, result.stderr)
        bundle = captured / f"output/headless-phone-system-{device}-arch.tar.zst"
        manifest = json.loads(subprocess.check_output(["tar", "--zstd", "-xOf", bundle, "system-manifest.json"]))
        workers = {entry["path"]: entry for entry in manifest["files"] if entry["path"].startswith("/usr/local/lib/headless-")}
        return captured, workers

    def test_pixel_runtimes_reach_the_image_and_the_bundle(self):
        def staged(captured):
            root = captured / "stage/overlay"
            return {"/" + path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in (root / "usr/local/lib").glob("headless-*/**/*") if path.is_file()}

        with tempfile.TemporaryDirectory() as td:
            captured, workers = self.stage_build("raven", Path(td))
            self.assertEqual({path.split("/")[4] for path in workers},
                             {f"headless-{name}" for name in ("tpu", "camera", "gpu", "sensors", "gnss")})
            for path in ("/usr/local/lib/headless-tpu/headless-tpu-worker", "/usr/local/lib/headless-tpu/shim/liblog.so",
                         "/usr/local/lib/headless-gnss/shim/libheadless_gnss_stubs.so"):
                self.assertIn(path, workers)
            self.assertEqual({entry["mode"] for entry in workers.values()}, {"0755"})
            self.assertEqual(staged(captured), {path: entry["sha256"] for path, entry in workers.items()})
            packages = captured / "stage/packages"
            self.assertEqual(sorted(path.name for path in packages.iterdir()), ["btop", "wpan-tools"])
            recipe = read_pkgbuild(packages / "btop/PKGBUILD")
            for name, digest in list(zip(recipe["source"], recipe["sha256sums"]))[1:]:
                self.assertEqual(hashlib.sha256((packages / "btop" / name).read_bytes()).hexdigest(), digest)

            # The builder resets all staged modes, so the chroot has to restore these.
            line = next(line for line in (ARCH / "setup-rootfs.sh").read_text(encoding="utf-8").splitlines()
                        if line.startswith("for dir in /usr/local/lib/headless-*/"))
            lib = captured / "stage/overlay/usr/local/lib"
            for path in lib.rglob("*"):
                path.chmod(0o755 if path.is_dir() else 0o644)
            subprocess.run(["bash", "-euc", "shopt -s nullglob; " + line.replace("/usr/local/lib", str(lib))], check=True)
            for path in lib.rglob("*"):
                if path.is_file():
                    want = 0o644 if path.parent == lib else 0o755
                    self.assertEqual(path.stat().st_mode & 0o777, want, path)

        # The caller can turn single runtimes off, and btop.
        with tempfile.TemporaryDirectory() as td:
            off = {f"BUILD_{name}_RUNTIME": "0" for name in ("TPU", "CAMERA", "SENSORS", "GNSS")}
            captured, workers = self.stage_build("raven", Path(td), INSTALL_BTOP="0", **off)
            self.assertEqual(list(workers), ["/usr/local/lib/headless-gpu/headless-gpu-worker"])
            self.assertEqual(set(staged(captured)), set(workers))
            self.assertFalse((captured / "stage/packages/btop").exists())

        # Qualcomm devices need neither the workers nor an arm64 compiler.
        with tempfile.TemporaryDirectory() as td:
            captured, workers = self.stage_build("flame", Path(td))
            self.assertEqual((workers, staged(captured)), ({}, {}))
            self.assertFalse((captured / "compiled").exists())
            self.assertEqual(sorted(path.name for path in (captured / "stage/packages").iterdir()),
                             ["btop", "qcom-userspace"])

    def test_runtime_defaults_match_debian(self):
        # Both builders pick the runtimes from DEVICE_SOC. Compare them without running a build.
        debian = (ROOT / "rootfs/build.sh").read_text(encoding="utf-8")
        debian = debian[debian.index('DEFAULT_GS101_RUNTIME="0"'):debian.index('if [[ "${BOOTSTRAP_MODE}" == "auto"')]
        arch = (ARCH / "build.sh").read_text(encoding="utf-8")
        arch = arch[arch.index("accel=0 lga=0"):arch.index('if [[ "$BOOTSTRAP_MODE" == auto')]
        names = ("TPU", "LM", "VPU", "GXP", "CAMERA", "GPU", "SENSORS", "GNSS")
        debian += "".join(f'if [[ "$BUILD_{name}_RUNTIME" == 1 ]]; then echo {name.lower()}; fi\n' for name in names)
        arch += 'for name in "${runtimes[@]}"; do echo "$name"; done\n'
        env = {key: value for key, value in os.environ.items() if not key.startswith("BUILD_")}
        for soc, count in (("gs101", 5), ("lga", 8), ("sm8150", 0)):
            with self.subTest(soc=soc):
                want, got = (
                    subprocess.run(["bash", "-euo", "pipefail", "-s"], input=script.encode(), check=True,
                                   capture_output=True, env={**env, "DEVICE_SOC": soc}).stdout.split()
                    for script in (debian, arch)
                )
                self.assertEqual(len(want), count)
                self.assertEqual(got, want)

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
            subprocess.run([sys.executable, ARCH / "collect_arch_sources.py", "--device", "flame",
                            "--manifest", manifest, "--sources-dir", src, "--output-dir", tmp], check=True)
            report = (tmp / "SOURCES-AND-LICENSES-rootfs-flame-arch.txt").read_text()
            self.assertIn("https://archlinuxarm.org/packages/aarch64/base/files", report)
            self.assertIn("complete corresponding", report)
            archive = tmp / "rootfs-arch-local-source-flame.tar.zst"
            self.assertEqual(subprocess.check_output(["tar", "--zstd", "-xOf", archive, local.name]), b"fixture")
            for path in (local, archive):
                self.assertIn(hashlib.sha256(path.read_bytes()).hexdigest(), report)

    def test_device_services_are_enabled_by_the_system_bundle(self):
        for script in ("rootfs/build.sh", "rootfs/arch/build.sh"):
            self.assertIn("--enable-service", (ROOT / script).read_text())
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            overlay = tmp / "overlay"
            units = overlay / "etc/systemd/system"
            units.mkdir(parents=True)
            (units / "fixture.service").write_text("[Install]\nWantedBy=multi-user.target\n")
            (units / "template@.service").write_text("[Install]\n")
            (units / "static.service").write_text("[Unit]\n")
            found = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", 'source rootfs/build.sh; for d in "$@"; do overlay_services "$d"; done',
                 "_", overlay, "no/such/overlay"],
                check=True, cwd=ROOT, capture_output=True, text=True,
            ).stdout.split()
            self.assertEqual(found, ["fixture.service"])
            for filename in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (tmp / filename).write_text("flame\n")

            def bundle(distro, *services):
                command = [sys.executable, ROOT / "rootfs/build_system_bundle.py", "--distro", distro, "--device", "flame",
                           "--conf-stage", tmp, "--output-tar", tmp / "bundle.tar.zst",
                           "--output-manifest", tmp / "installed.json",
                           "--extra-overlay-dir", overlay]
                for service in services:
                    command += ["--enable-service", service]
                result = subprocess.run(command, capture_output=True, text=True)
                return result, json.loads((tmp / "installed.json").read_text())["default_enabled_services"]

            for distro in ("debian", "arch"):
                with self.subTest(distro=distro):
                    base = [s for s in build_system_bundle.DEFAULT_ENABLED_SERVICES
                            if distro == "debian" or s != "apt-repo-sync.service"]
                    self.assertEqual(bundle(distro)[1], base)
                    self.assertEqual(bundle(distro, *found)[1], [*base, "fixture.service"])
                    listed = bundle(distro, "z.service", *found, "usb-role.service", *found)[1]
                    self.assertEqual(listed, [*base, "fixture.service", "z.service"])
            self.assertNotEqual(bundle("debian", "bad name")[0].returncode, 0)

    def test_arch_bundle_cli_overlay_precedence_and_policy(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for filename in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (tmp / filename).write_text("flame\n")
            extra = tmp / "extra"
            for rel in ("etc/NetworkManager/conf.d/test.conf", "usr/share/alsa/ucm2/test.conf",
                        "etc/systemd/sleep.conf.d/test.conf", "etc/systemd/system/frigate-test.service",
                        "etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg"):
                (extra / rel).parent.mkdir(parents=True, exist_ok=True)
                (extra / rel).write_text("override\n")
            archive = tmp / "bundle.tar.zst"
            installed = tmp / "installed.json"
            subprocess.run([sys.executable, ROOT / "rootfs/build_system_bundle.py", "--distro", "arch",
                            "--device", "flame", "--conf-stage", tmp, "--output-tar", archive,
                            "--output-manifest", installed, "--extra-overlay-dir", ARCH / "overlay",
                            "--extra-overlay-dir", extra], check=True, capture_output=True)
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
                            "--device", "flame", "--conf-stage", tmp, "--output-tar", deb_archive,
                            "--output-manifest", deb_installed], check=True, capture_output=True)
            deb_manifest = json.loads(subprocess.check_output(["tar", "--zstd", "-xOf", deb_archive, "system-manifest.json"]))
            self.assertEqual(deb_manifest["schema_version"], 1)
            self.assertEqual(deb_manifest["distro"], "debian")
            self.assertEqual(json.loads(deb_installed.read_text())["schema_version"], 1)
            for key in ("default_enabled_services", "live_restart_services"):
                self.assertNotIn("apt-repo-sync.service", manifest[key])
            files = {entry["path"]: entry for entry in manifest["files"]}
            for path in files:
                for token in ("/apt/", "apt-repo-sync", "NetworkManager/conf.d", "ucm2", "sleep.conf.d", "frigate-"):
                    self.assertNotIn(token, path)
            self.assertIn("/usr/local/bin/hw-status", files)
            self.assertIn("/etc/systemd/system/pacman-init.service", files)
            self.assertEqual(files["/etc/cloud/cloud.cfg.d/90-headless-phone-arch.cfg"]["sha256"],
                             hashlib.sha256(b"override\n").hexdigest())
            with self.assertRaisesRegex(RuntimeError, "violates os-upgrade policy"):
                build_system_bundle.build_system_bundle(device="flame", distro="arch", git_sha="local", version="v1",
                                                       overlay_dir=extra, conf_stage=tmp, output_tar=archive)

    def test_real_hardware_pixel_arch_fixes(self):
        # 1. Shared kernel fragment enables Landlock for pacman >= 7.0 download sandbox.
        headless_frag = (ROOT / "kernel/headless.fragment").read_text(encoding="utf-8")
        self.assertIn("CONFIG_SECURITY_LANDLOCK=y", headless_frag)
        # 2. flame disables RTC_HCTOSYS so read-only 1970 PMIC RTC cannot clobber systemd's clock.
        flame_frag = (ROOT / "devices/flame/kernel.fragment").read_text(encoding="utf-8")
        self.assertIn("# CONFIG_RTC_HCTOSYS is not set", flame_frag)
        self.assertIn("# CONFIG_RTC_SYSTOHC is not set", flame_frag)
        # 3. raven aliases zram -> zram_gs with zcomp_cpu softdep and ships via OTA bundle.
        zram_conf = ROOT / "devices/raven/overlay/etc/modprobe.d/10-zram-gs.conf"
        zram_txt = zram_conf.read_text(encoding="utf-8")
        self.assertIn("alias zram zram_gs", zram_txt)
        self.assertIn("softdep zram_gs pre: zcomp_cpu", zram_txt)
        self.assertNotIn(b"\r", zram_conf.read_bytes())
        # 4. pacman-init waits for time-set and guards against pre-build-epoch clocks.
        pacman_unit = (ARCH / "overlay/etc/systemd/system/pacman-init.service").read_text(encoding="utf-8")
        self.assertIn("After=time-set.target systemd-timesyncd.service", pacman_unit)
        self.assertIn("ExecStartPre=", pacman_unit)
        # 5. Arch sudoers matches Debian/first-boot.mdx passwordless wheel policy.
        setup_sh = (ARCH / "setup-rootfs.sh").read_text(encoding="utf-8")
        self.assertIn("%wheel ALL=(ALL:ALL) NOPASSWD:ALL", setup_sh)
        # 6. Verify raven overlay 10-zram-gs.conf is staged into raven Arch OTA bundle.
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
        # 7. usb-role reports headless-arch on Arch and headless-debian on Debian.
        usb_role = ROOT / "rootfs/overlay/usr/local/sbin/usb-role"
        subprocess.run(["bash", "-n", str(usb_role)], check=True)
        usb_txt = usb_role.read_text(encoding="utf-8")
        self.assertIn("headless-${DISTRO}", usb_txt)
        self.assertIn("/etc/headless-phone/distro", usb_txt)
        self.assertNotIn('echo "headless-debian"', usb_txt)


if __name__ == "__main__":
    unittest.main()
