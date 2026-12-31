#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/bin/display-ctl."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._helpers import load_script_module

SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "display-ctl"
dctl = load_script_module(SCRIPT_PATH, "headless_display_ctl")


class TestDisplayCtl(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.sysfs = self.root / "sys" / "class"
        self.conf = self.root / "display.conf"
        self.off_log = self.root / "display-off-ran"
        display_off = self.root / "display-off"
        display_off.write_text(f"open({str(self.off_log)!r}, 'w').close()\n", encoding="utf-8")
        env = {
            "HEADLESS_SYSFS_ROOT": str(self.root / "sys"),
            "HEADLESS_DEV_ROOT": str(self.root / "dev"),
            "HEADLESS_DISPLAY_CONF": str(self.conf),
            "HEADLESS_DISPLAY_OFF_BIN": str(display_off),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _files(self, path: pathlib.Path, **files: object) -> pathlib.Path:
        path.mkdir(parents=True)
        for name, value in files.items():
            (path / name).write_text(f"{value}\n", encoding="utf-8")
        return path

    def _tablet(self) -> tuple[pathlib.Path, pathlib.Path]:
        bl = self._files(self.sysfs / "backlight/ktz8866", brightness=1024, actual_brightness=1024, max_brightness=2047, bl_power=0)
        fb = self._files(self.sysfs / "graphics/fb0", name="simpledrmdrmfb", virtual_size="1200,1920", blank=0)
        return bl, fb

    def _connector(self, enabled: str) -> None:
        self._files(self.sysfs / "drm/card0-DSI-1", status="connected", enabled=enabled, dpms="On")

    def _run(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = dctl.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def _read(self, path: pathlib.Path) -> str:
        return path.read_text(encoding="utf-8").strip()

    def test_json_before_and_after_the_subcommand(self) -> None:
        self._tablet()
        for argv in (("--json", "status"), ("status", "--json"), ("--json", "info"), ("info", "--json")):
            with self.subTest(argv=argv):
                rc, out, _ = self._run(*argv)
                data = json.loads(out)
                self.assertEqual((rc, data["ok"], data["available"]), (0, True, True))
                self.assertFalse(data["policy"]["display_on_boot"])
                self.assertEqual(data["backlights"][0]["percent"], 50)
                self.assertEqual(data["framebuffers"][0]["driver"], "simpledrmdrmfb")

    def test_default_is_off_and_can_be_changed(self) -> None:
        self._tablet()
        for mode, want in (("on", True), ("off", False), ("on", True), ("reset", False), ("reset", False)):
            rc, out, _ = self._run("default", mode, "--json")
            self.assertEqual((rc, json.loads(out)["policy"]["display_on_boot"]), (0, want))
        self.assertFalse(self.conf.exists())

    def test_brightness_off_and_on_again(self) -> None:
        bl, fb = self._tablet()
        self.assertEqual(self._run("brightness", "80")[0], 0)
        for off in (("off",), ("brightness", "0"), ("off", "--device", "ktz8866")):
            with self.subTest(off=off):
                self.assertEqual(self._run(*off)[0], 0)
                self.assertEqual((self._read(bl / "bl_power"), self._read(bl / "brightness")), ("4", "1638"))
                self.assertEqual(self._run("on")[0], 0)
                self.assertEqual((self._read(bl / "bl_power"), self._read(bl / "brightness")), ("0", "1638"))
                self.assertEqual(self._read(fb / "blank"), "0")
        self.assertEqual(self._run("on", "--brightness", "10")[0], 0)
        self.assertEqual(self._read(bl / "brightness"), "205")

    def test_off_leaves_drm_displays_to_display_off(self) -> None:
        bl, fb = self._tablet()
        self._files(self.root / "dev/dri", card0="")
        rc, out, _ = self._run("off", "--json")
        self.assertEqual((rc, json.loads(out)["ok"]), (0, True))
        self.assertTrue(self.off_log.exists())
        self.assertEqual((self._read(bl / "bl_power"), self._read(fb / "blank")), ("0", "4"))

    def test_off_failure_names_missing_root(self) -> None:
        self._tablet()
        self._files(self.root / "dev/dri", card0="")
        (self.root / "display-off").write_text("raise SystemExit(1)\n", encoding="utf-8")
        for uid, want in ((1000, "needs root"), (0, "could not power down")):
            with self.subTest(uid=uid), mock.patch.object(dctl.os, "geteuid", return_value=uid):
                rc, _, err = self._run("off")
                self.assertEqual(rc, 1)
                self.assertIn(want, err)

    def test_on_reports_a_panel_it_cannot_bring_back(self) -> None:
        bl, fb = self._tablet()
        self._connector("disabled")
        (bl / "bl_power").write_text("4\n", encoding="utf-8")
        (fb / "blank").write_text("4\n", encoding="utf-8")
        for argv in (("on",), ("on", "--brightness", "50"), ("brightness", "50")):
            with self.subTest(argv=argv):
                rc, _, err = self._run(*argv)
                self.assertEqual(rc, 1)
                self.assertIn("card0-DSI-1", err)
                self.assertEqual(self._read(bl / "bl_power"), "4")
                # BUG149: fb0/blank must not be mutated before live output validation fails
                self.assertEqual(self._read(fb / "blank"), "4")

    def test_no_display_is_an_error_except_for_status(self) -> None:
        self.assertEqual(self._run("status")[0], 0)
        for argv in (("on",), ("off",), ("brightness", "50")):
            with self.subTest(argv=argv):
                rc, out, _ = self._run(*argv, "--json")
                self.assertEqual((rc, json.loads(out)["ok"]), (1, False))
        self.assertFalse(self.off_log.exists())

    def test_unknown_backlight_and_missing_root(self) -> None:
        bl, fb = self._tablet()
        (fb / "blank").write_text("4\n", encoding="utf-8")
        self.assertEqual(self._run("on", "--device", "nope")[0], 1)
        # BUG149: invalid --device must not mutate fb0/blank before raising DisplayError
        self.assertEqual(self._read(fb / "blank"), "4")
        with mock.patch.object(dctl.os, "geteuid", return_value=1000), mock.patch.object(
            dctl, "_write_sysfs", side_effect=PermissionError(13, "Permission denied")
        ):
            rc, _, err = self._run("on")
        self.assertEqual(rc, 1)
        self.assertIn("needs root", err)


if __name__ == "__main__":
    unittest.main()
