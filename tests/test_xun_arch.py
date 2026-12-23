"""Arch Linux ARM image for the Redmi Pad SE (arch/): build options and xun-firmware."""

import importlib.machinery
import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
ARCH = REPO / "arch"


def load_xun_firmware():
    path = ARCH / "overlay/usr/local/sbin/xun-firmware"
    loader = importlib.machinery.SourceFileLoader("xun_firmware", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("xun_firmware", loader))
    # no __pycache__ in the overlay: it would end up in the image
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = old
    return module


class BuildOptionsTest(unittest.TestCase):
    def run_build(self, *args: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "OUT_DIR": f"{tmp}/out", "BUILD_WORKDIR": f"{tmp}/work"}
            return subprocess.run(
                ["bash", str(ARCH / "build.sh"), *args], env=env, capture_output=True, text=True, timeout=30
            )

    def test_help_lists_every_option(self) -> None:
        result = self.run_build("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for option in ("--desktop kde|headless", "--panel huaxing|boe", "--user", "--ssh-key"):
            self.assertIn(option, result.stdout)

    def test_bad_values_stop_before_any_work(self) -> None:
        for args in (
            ["--desktop", "gnome"],
            ["--panel", "other"],
            ["--user", "Not Valid"],
            ["--ssh-key", "/nonexistent.pub"],
            ["--desktop"],
            ["everything"],
        ):
            with self.subTest(args=args):
                result = self.run_build(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ERROR", result.stderr)

    def test_private_key_is_refused(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".pub") as key:
            key.write("-----BEGIN OPENSSH " + "PRIVATE KEY-----\n")
            key.flush()
            result = self.run_build("--ssh-key", key.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("private key", result.stderr)

    def test_package_lists_are_valid_and_do_not_repeat(self) -> None:
        names = []
        for path in (ARCH / "packages").glob("*.txt"):
            for line in path.read_text(encoding="utf-8").splitlines():
                names += line.split("#")[0].split()
        self.assertTrue(names)
        self.assertEqual(sorted(names), sorted(set(names)))
        for name in names:
            self.assertRegex(name, r"^[a-z0-9@._+-]+$")

    def test_both_panels_are_in_the_driver_and_the_firmware_names_match(self) -> None:
        patches = "".join(p.read_text(encoding="utf-8") for p in (ARCH / "kernel/patches").glob("*.patch"))
        build = (ARCH / "build.sh").read_text(encoding="utf-8")
        for compatible in ("xiaomi,xun-panel", "xiaomi,xun-panel-boe"):
            self.assertIn(f'.compatible = "{compatible}"', patches)
        self.assertIn('compatible = "xiaomi,xun-panel";', patches)  # the device tree's default
        self.assertIn("compatible xiaomi,xun-panel-boe\n", build)
        for panel in ("huaxing", "boe"):
            self.assertIn(f"focaltech_ts_fw_{panel}_ft8203.bin", patches + build)


class XunFirmwareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = load_xun_firmware()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

    def write(self, path: str, text: str = "x", mtime: int | None = None) -> None:
        target = self.tmp / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="ascii")
        if mtime is not None:
            os.utime(target, (mtime, mtime))

    def test_touch_firmware_is_linked_and_a_second_run_works(self) -> None:
        self.write("odm/firmware/focaltech_ts_fw_huaxing_ft8203.bin")
        self.write("odm/firmware/focaltech_ts_fw_boe_ft8203.bin")
        self.write("odm/firmware/unrelated.bin")
        for _ in range(2):
            self.assertEqual(self.mod.link_touch_firmware(self.tmp / "odm", self.tmp / "fw"), 2)
        link = self.tmp / "fw/focaltech_ts_fw_huaxing_ft8203.bin"
        self.assertEqual(link.readlink(), self.tmp / "odm/firmware/focaltech_ts_fw_huaxing_ft8203.bin")
        self.assertEqual(len(list((self.tmp / "fw").iterdir())), 2)

    def test_no_touch_firmware(self) -> None:
        self.assertEqual(self.mod.link_touch_firmware(self.tmp / "odm", self.tmp / "fw"), 0)

    def test_sensor_files_keep_their_timestamps(self) -> None:
        self.write("vendor/etc/sensors/config/accel.json", "config", 1_600_000_000)
        self.write("vendor/etc/sensors/sns_reg_config", "paths", 1_600_000_001)
        self.write("persist/sensors/registry/registry/accel.cal", "calibration", 1_600_000_002)
        self.write("persist/sensors/registry/sns_reg_version", "1", 1_600_000_003)
        self.write("dsp/adsp/skel.so", "code", 1_600_000_004)
        out = self.tmp / "out"
        out.mkdir()
        self.mod.copy_sensor_files(self.tmp / "vendor", self.tmp / "dsp", self.tmp / "persist", out)
        for path, mtime in {
            "sensors/config/accel.json": 1_600_000_000,
            "sensors/sns_reg.conf": 1_600_000_001,
            "sensors/registry/accel.cal": 1_600_000_002,
            "sensors/sns_reg_version": 1_600_000_003,
            "dsp/skel.so": 1_600_000_004,
        }.items():
            self.assertEqual(int((out / path).stat().st_mtime), mtime, path)
        self.assertEqual((out / "socinfo/soc_id").read_text(encoding="ascii"), "518\n")


class HygieneTest(unittest.TestCase):
    def test_no_addresses_keys_or_binaries(self) -> None:
        for path in ARCH.rglob("*"):
            if not path.is_file():
                continue
            with self.subTest(path=path.relative_to(REPO)):
                text = path.read_text(encoding="utf-8")  # fails on a binary
                self.assertIsNone(re.search(r"\b192\.168\.\d+\.\d+\b", text))
                self.assertIsNone(re.search(r"\b(psk|wifi-psk)=", text))
                self.assertIsNone(re.search(r"/home/(?!\$|builder|\")[a-z]", text))


if __name__ == "__main__":
    unittest.main()
