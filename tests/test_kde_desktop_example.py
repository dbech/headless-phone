#!/usr/bin/env python3
"""Tests for examples/kde-desktop/ (setup.sh options and plan, package list, KDE settings)."""

from __future__ import annotations

import configparser
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
KDE_DIR = REPO_ROOT / "examples" / "kde-desktop"
SETUP_SH = KDE_DIR / "setup.sh"
SKEL = KDE_DIR / "overlay" / "etc" / "skel" / ".config"
CONFIG_FILES = {"kscreenlockerrc", "kwalletrc", "kwinoutputconfig.json", "kwinrc", "powerdevilrc"}


def _packages() -> list[str]:
    lines = (KDE_DIR / "packages-arch.txt").read_text(encoding="utf-8").splitlines()
    return [line.split("#")[0].strip() for line in lines if line.split("#")[0].strip()]


class TestKdeFiles(unittest.TestCase):
    def test_package_list_is_valid_and_has_no_duplicates(self) -> None:
        names = _packages()
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertRegex(name, r"^[a-z0-9@_+][a-z0-9@._+-]*$")
        for needed in ("plasma-desktop", "plasma-keyboard", "sddm", "iio-sensor-proxy"):
            self.assertIn(needed, names)

    def test_kde_settings(self) -> None:
        self.assertEqual({p.name for p in SKEL.iterdir()}, CONFIG_FILES)
        outputs = json.loads((SKEL / "kwinoutputconfig.json").read_text(encoding="utf-8"))
        self.assertEqual({entry["name"] for entry in outputs}, {"outputs", "setups"})
        self.assertIn("TabletMode=on", (SKEL / "kwinrc").read_text(encoding="utf-8"))

    def test_line_endings_and_mode(self) -> None:
        for path in KDE_DIR.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"\r", path.read_bytes(), path)
        listed = subprocess.run(
            ["git", "ls-files", "-s", "--", "examples/kde-desktop/setup.sh"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if listed.returncode == 0 and listed.stdout:
            self.assertTrue(listed.stdout.startswith("100755 "), listed.stdout)


@unittest.skipUnless(os.name == "posix", "setup.sh needs a POSIX host")
class TestKdeSetup(unittest.TestCase):
    def run_setup(self, *args: str, any_host: bool = True) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "HEADLESS_KDE_DRY_RUN_ANY_HOST": "1" if any_host else "0"}
        return subprocess.run(
            ["bash", str(SETUP_SH), *args], env=env, capture_output=True, text=True, timeout=30, check=False
        )

    def plan(self, *args: str) -> str:
        result = self.run_setup("--dry-run", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_help_lists_every_option(self) -> None:
        result = self.run_setup("--help", any_host=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        for option in ("--user", "--autologin", "--no-autologin", "--dry-run", "--force", "--uninstall", "--help"):
            self.assertIn(option, result.stdout)
        self.assertNotIn("set -euo", result.stdout)

    def test_bad_arguments(self) -> None:
        for args, message in (
            (["--nonsense"], "unknown argument"),
            (["extra"], "unknown argument"),
            (["--user"], "needs a name"),
            (["--user", ""], "needs a name"),
            (["--user", "root"], "cannot run as root"),
            (["--user", "Not Valid"], "not a valid user name"),
            (["--user", "a\nb"], "not a valid user name"),
            (["--user", "x" * 33], "not a valid user name"),
        ):
            with self.subTest(args=args):
                result = self.run_setup("--dry-run", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(result.stdout, "")

    @unittest.skipIf(pathlib.Path("/etc/arch-release").exists(), "this host is Arch")
    def test_other_systems_are_refused(self) -> None:
        for args, any_host in (([], False), (["--dry-run"], False), (["--uninstall"], False), ([], True)):
            with self.subTest(args=args, any_host=any_host):
                result = self.run_setup(*args, any_host=any_host)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("needs Arch Linux ARM", result.stderr)
                self.assertEqual(result.stdout, "")

    def sddm_conf(self, plan: str) -> configparser.ConfigParser:
        block = plan.split("write /etc/sddm.conf.d/10-headless-kde.conf:\n", 1)[1].split("[dry-run]", 1)[0]
        ini = configparser.ConfigParser(interpolation=None)
        ini.optionxform = str  # type: ignore[assignment,method-assign]
        ini.read_string("\n".join(line.strip() for line in block.splitlines()))
        return ini

    def test_dry_run_plan(self) -> None:
        plan = self.plan("--user", "kdetester")
        self.assertIn(f"pacman -Syu --needed --noconfirm {' '.join(_packages())}\n", plan)
        for name in CONFIG_FILES:
            self.assertIn(f"/etc/skel/.config/{name}\n", plan)
            self.assertIn(f"/etc/skel/.config/{name} /home/kdetester/.config/{name}\n", plan)
        self.assertIn("runuser -u kdetester -- mkdir -p /home/kdetester/.config", plan)
        self.assertIn("runuser -u sddm -- mkdir -p /var/lib/sddm/.config", plan)
        self.assertIn(
            "runuser -u sddm -- install -m 0644 /etc/skel/.config/kwinoutputconfig.json "
            "/var/lib/sddm/.config/kwinoutputconfig.json\n",
            plan,
        )
        for command in ("enable sddm.service", "set-default graphical.target", "enable iio-sensor-proxy.service"):
            self.assertIn(f"[dry-run] systemctl {command}\n", plan)
        self.assertTrue("display-ctl default on" in plan or "DISPLAY_ON=1" in plan, plan)
        self.assertIn("nothing was changed", plan)
        conf = self.sddm_conf(plan)
        self.assertEqual(dict(conf["Autologin"]), {"User": "kdetester", "Session": "plasma"})
        self.assertEqual(conf["General"]["DisplayServer"], "wayland")
        self.assertEqual(conf["General"]["InputMethod"], "")
        self.assertEqual(conf["Theme"]["Current"], "breeze")
        self.assertIn("--inputmethod plasma-keyboard", conf["Wayland"]["CompositorCommand"])

    def test_no_autologin_and_default_user(self) -> None:
        conf = self.sddm_conf(self.plan("--user", "kdetester", "--no-autologin"))
        self.assertNotIn("Autologin", conf)
        self.assertEqual(conf["General"]["InputMethod"], "")
        self.assertEqual(conf["Theme"]["Current"], "breeze")
        self.assertIn("--inputmethod plasma-keyboard", conf["Wayland"]["CompositorCommand"])
        if not pathlib.Path("/etc/headless-phone/factory-user").exists():
            self.assertEqual(self.sddm_conf(self.plan())["Autologin"]["User"], "admin")

    def test_force_keeps_backups(self) -> None:
        plan = self.plan("--user", "kdetester", "--force")
        self.assertEqual(plan.count("--backup=numbered"), 2 * len(CONFIG_FILES) + 1)
        self.assertNotIn("--backup", self.plan("--user", "kdetester"))

    def test_uninstall_plan(self) -> None:
        plan = self.plan("--uninstall")
        for command in (
            "systemctl disable sddm.service",
            "systemctl disable iio-sensor-proxy.service",
            "rm -f /etc/sddm.conf.d/10-headless-kde.conf",
            "systemctl set-default multi-user.target",
        ):
            self.assertIn(f"[dry-run] {command}\n", plan)
        self.assertTrue("display-ctl default off" in plan or "DISPLAY_ON=0" in plan, plan)
        self.assertNotIn("pacman", plan)
        self.assertNotIn("/home/", plan)

    def test_dry_run_uses_display_ctl_when_installed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tool = pathlib.Path(tmp) / "display-ctl"
            tool.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            tool.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "HEADLESS_KDE_DRY_RUN_ANY_HOST": "1",
            }
            for args, mode in ((["--user", "kdetester"], "on"), (["--uninstall"], "off")):
                result = subprocess.run(
                    ["bash", str(SETUP_SH), "--dry-run", *args], env=env, capture_output=True, text=True, check=False
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"[dry-run] {tool} default {mode}\n", result.stdout)


if __name__ == "__main__":
    unittest.main()
