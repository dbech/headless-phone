#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/bin/display-ctl."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "display-ctl"

_loader = importlib.machinery.SourceFileLoader("headless_display_ctl", str(SCRIPT_PATH))
_spec = importlib.util.spec_from_file_location("headless_display_ctl", SCRIPT_PATH, loader=_loader)
assert _spec and _spec.loader
dctl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dctl)


class TestDisplayCtl(unittest.TestCase):
    def _make_fake_sysfs(self, root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
        bl = root / "class" / "backlight" / "ktz8866"
        bl.mkdir(parents=True)
        (bl / "brightness").write_text("1024\n", encoding="utf-8")
        (bl / "actual_brightness").write_text("1024\n", encoding="utf-8")
        (bl / "max_brightness").write_text("2047\n", encoding="utf-8")
        (bl / "bl_power").write_text("0\n", encoding="utf-8")

        fb = root / "class" / "graphics" / "fb0"
        fb.mkdir(parents=True)
        (fb / "name").write_text("simpledrmdrmfb\n", encoding="utf-8")
        (fb / "virtual_size").write_text("1200,1920\n", encoding="utf-8")
        (fb / "blank").write_text("0\n", encoding="utf-8")
        return bl, fb

    def test_status_json_and_default_policy_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            self._make_fake_sysfs(sysfs)
            dev_conf = root / "device.conf"
            disp_conf = root / "display.conf"
            state_file = root / "state.json"
            dev_conf.write_text("DEVICE_CODENAME=xun\nDISPLAY_ON_DEFAULT=1\n", encoding="utf-8")

            env = {
                "HEADLESS_SYSFS_ROOT": str(sysfs),
                "HEADLESS_DEVICE_CONF": str(dev_conf),
                "HEADLESS_DISPLAY_CONF": str(disp_conf),
                "HEADLESS_DISPLAY_STATE": str(state_file),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(dctl.main(["status", "--json"]), 0)
                data = json.loads(buf.getvalue())
                self.assertTrue(data["policy"]["display_on_boot"])
                self.assertEqual(len(data["backlights"]), 1)
                self.assertEqual(data["backlights"][0]["name"], "ktz8866")
                self.assertEqual(data["backlights"][0]["percent"], 50)
                self.assertEqual(data["framebuffers"][0]["driver"], "simpledrmdrmfb")

                # Override boot default to off, verify, then reset back to device default.
                self.assertEqual(dctl.main(["default", "off"]), 0)
                self.assertFalse(dctl.resolve_boot_policy()["display_on_boot"])
                self.assertEqual(dctl.main(["default", "reset"]), 0)
                self.assertTrue(dctl.resolve_boot_policy()["display_on_boot"])

    def test_off_saves_brightness_and_on_restores_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sysfs = root / "sys"
            bl, fb = self._make_fake_sysfs(sysfs)
            dev_conf = root / "device.conf"
            disp_conf = root / "display.conf"
            state_file = root / "state.json"
            dev_conf.write_text("DISPLAY_ON_DEFAULT=1\n", encoding="utf-8")

            env = {
                "HEADLESS_SYSFS_ROOT": str(sysfs),
                "HEADLESS_DEVICE_CONF": str(dev_conf),
                "HEADLESS_DISPLAY_CONF": str(disp_conf),
                "HEADLESS_DISPLAY_STATE": str(state_file),
                "HEADLESS_DISPLAY_OFF_BIN": str(root / "nonexistent-display-off"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(dctl.main(["brightness", "80"]), 0)
                expected_80 = round(2047 * 80 / 100)
                self.assertEqual((bl / "brightness").read_text(encoding="utf-8").strip(), str(expected_80))
                self.assertEqual((bl / "bl_power").read_text(encoding="utf-8").strip(), "0")

                self.assertEqual(dctl.main(["off"]), 0)
                self.assertEqual((bl / "brightness").read_text(encoding="utf-8").strip(), "0")
                self.assertEqual((bl / "bl_power").read_text(encoding="utf-8").strip(), "1")
                self.assertEqual((fb / "blank").read_text(encoding="utf-8").strip(), "4")

                self.assertEqual(dctl.main(["on"]), 0)
                self.assertEqual((bl / "brightness").read_text(encoding="utf-8").strip(), str(expected_80))
                self.assertEqual((bl / "bl_power").read_text(encoding="utf-8").strip(), "0")
                self.assertEqual((fb / "blank").read_text(encoding="utf-8").strip(), "0")


if __name__ == "__main__":
    unittest.main()
