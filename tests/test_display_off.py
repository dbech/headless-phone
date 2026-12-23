#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/display-off."""

from __future__ import annotations

import ctypes
import errno
import importlib.machinery
import importlib.util
import os
import pathlib
import struct
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "display-off"

if os.name == "posix":
    _loader = importlib.machinery.SourceFileLoader("headless_display_off", str(SCRIPT_PATH))
    _spec = importlib.util.spec_from_file_location("headless_display_off", SCRIPT_PATH, loader=_loader)
    assert _spec and _spec.loader
    hdo = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(hdo)
else:
    hdo = None


@unittest.skipIf(os.name != "posix", "display-off requires POSIX fcntl")
class TestHeadlessDisplayOff(unittest.TestCase):
    def test_power_off_connector_cleans_up_on_setcrtc_failure(self) -> None:
        calls: list[int] = []

        def fake_ioctl(fd: int, req: int, buf: bytearray) -> int:
            calls.append(req)
            if req == hdo.DRM_IOCTL_MODE_CREATE_DUMB:
                struct.pack_into("<IIQ", buf, 16, 7, 5760, 1024)
            elif req == hdo.DRM_IOCTL_MODE_ADDFB:
                struct.pack_into("<I", buf, 0, 99)
            elif req == hdo.DRM_IOCTL_MODE_SETCRTC:
                raise OSError("modeset rejected")
            return 0

        mode0 = bytearray(68)
        struct.pack_into("<IHHHHHH", mode0, 0, 298620, 1440, 0, 0, 0, 0, 3120)
        with mock.patch.object(hdo.fcntl, "ioctl", side_effect=fake_ioctl):
            with self.assertRaises(OSError):
                hdo.power_off_connector(3, 190, 163, bytes(mode0))

        self.assertEqual(
            calls,
            [
                hdo.DRM_IOCTL_MODE_CREATE_DUMB,
                hdo.DRM_IOCTL_MODE_ADDFB,
                hdo.DRM_IOCTL_MODE_SETCRTC,
                hdo.DRM_IOCTL_MODE_RMFB,
                hdo.DRM_IOCTL_MODE_DESTROY_DUMB,
            ],
        )

    def test_power_off_connector_happy_path_sets_on_then_off_and_cleans_up(self) -> None:
        calls: list[tuple[int, int]] = []

        def fake_ioctl(fd: int, req: int, buf: bytearray) -> int:
            fb_id_seen = 0
            if req == hdo.DRM_IOCTL_MODE_CREATE_DUMB:
                struct.pack_into("<IIQ", buf, 16, 5, 5760, 1024)
            elif req == hdo.DRM_IOCTL_MODE_ADDFB:
                struct.pack_into("<I", buf, 0, 42)
            elif req == hdo.DRM_IOCTL_MODE_SETCRTC:
                _, _, _, fb_id_seen = struct.unpack_from("<QIII", buf, 0)
            calls.append((req, fb_id_seen))
            return 0

        mode0 = bytearray(68)
        struct.pack_into("<IHHHHHH", mode0, 0, 298620, 1440, 0, 0, 0, 0, 3120)
        with mock.patch.object(hdo.fcntl, "ioctl", side_effect=fake_ioctl):
            hdo.power_off_connector(3, 190, 163, bytes(mode0))

        self.assertEqual(
            calls,
            [
                (hdo.DRM_IOCTL_MODE_CREATE_DUMB, 0),
                (hdo.DRM_IOCTL_MODE_ADDFB, 0),
                (hdo.DRM_IOCTL_MODE_SETCRTC, 42),
                (hdo.DRM_IOCTL_MODE_SETCRTC, 0),
                (hdo.DRM_IOCTL_MODE_RMFB, 0),
                (hdo.DRM_IOCTL_MODE_DESTROY_DUMB, 0),
            ],
        )

    def test_pick_crtc_respects_encoder_bitmask(self) -> None:
        def fake_ioctl(fd: int, req: int, buf: bytearray) -> int:
            struct.pack_into("<IIIII", buf, 0, 10, 0, 0, 0b10, 0)
            return 0

        with mock.patch.object(hdo.fcntl, "ioctl", side_effect=fake_ioctl):
            self.assertEqual(hdo.pick_crtc_for_encoders(3, [163, 182], [10]), 182)

    def test_get_resources_handles_growth_retry_and_shrink_slice(self) -> None:
        attempt = {"n": 0}

        def fake_ioctl(fd: int, req: int, buf: bytearray) -> int:
            attempt["n"] += 1
            _, crtc_p, conn_p, _, _, cap_crtc, cap_conn, *_ = struct.unpack("<QQQQIIIIIIII", buf)
            if attempt["n"] == 1:
                struct.pack_into("<II", buf, 36, 1, 1)
            elif attempt["n"] == 2:
                struct.pack_into("<II", buf, 36, 2, 2)
            else:
                self.assertGreaterEqual(cap_crtc, 2)
                self.assertGreaterEqual(cap_conn, 2)
                (ctypes.c_uint32 * 2).from_address(crtc_p)[0] = 163
                (ctypes.c_uint32 * 2).from_address(crtc_p)[1] = 182
                (ctypes.c_uint32 * 2).from_address(conn_p)[0] = 190
                struct.pack_into("<II", buf, 36, 2, 1)
            return 0

        with mock.patch.object(hdo.fcntl, "ioctl", side_effect=fake_ioctl):
            crtcs, conns = hdo.get_resources(3)
        self.assertEqual(crtcs, [163, 182])
        self.assertEqual(conns, [190])
        self.assertEqual(attempt["n"], 3)

    def test_main_benign_when_no_cards_or_disconnected_panel_and_supports_card_arg(self) -> None:
        with mock.patch.object(hdo.glob, "glob", return_value=[]):
            self.assertEqual(hdo.main([]), 0)

        # Disconnected-only card0 must not invoke disable_crtc (which would fail on non-display cards).
        closed_fds: list[int] = []
        with (
            mock.patch.object(hdo.os, "open", return_value=10),
            mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
            mock.patch.object(hdo, "get_resources", return_value=([163], [190])),
            mock.patch.object(hdo, "get_connector_info", return_value=(2, None, [])),  # disconnected
            mock.patch.object(hdo, "disable_crtc", side_effect=OSError("should not be called")) as mock_dis,
        ):
            self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 0)
            mock_dis.assert_not_called()
        self.assertEqual(closed_fds, [10])

        # Per-card invocation targets strictly the requested card (for display-off@%i.service).
        mode0 = bytearray(68)
        struct.pack_into("<IHHHHHH", mode0, 0, 298620, 1440, 0, 0, 0, 0, 3120)
        opened_cards: list[str] = []
        with (
            mock.patch.object(hdo.os, "open", side_effect=lambda p, f: (opened_cards.append(p), 11)[1]),
            mock.patch.object(hdo.os, "close"),
            mock.patch.object(hdo, "get_resources", return_value=([163], [190])),
            mock.patch.object(hdo, "get_connector_info", return_value=(hdo.DRM_MODE_CONNECTED, bytes(mode0), [10])),
            mock.patch.object(hdo, "pick_crtc_for_encoders", return_value=163),
            mock.patch.object(hdo, "power_off_connector") as mock_po,
            mock.patch.object(hdo, "disable_crtc"),
        ):
            self.assertEqual(hdo.main(["--card", "/dev/dri/card1"]), 0)
            mock_po.assert_called_once()
        self.assertEqual(opened_cards, ["/dev/dri/card1"])

    def test_main_returns_nonzero_and_closes_fd_when_modeset_fails(self) -> None:
        closed_fds: list[int] = []
        mode0 = bytearray(68)
        struct.pack_into("<IHHHHHH", mode0, 0, 298620, 1440, 0, 0, 0, 0, 3120)
        with (
            mock.patch.object(hdo.os, "open", return_value=15),
            mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
            mock.patch.object(hdo, "get_resources", return_value=([163], [190])),
            mock.patch.object(hdo, "get_connector_info", return_value=(hdo.DRM_MODE_CONNECTED, bytes(mode0), [10])),
            mock.patch.object(hdo, "pick_crtc_for_encoders", return_value=163),
            mock.patch.object(hdo, "power_off_connector", side_effect=OSError("modeset failed")),
            mock.patch.object(hdo, "disable_crtc"),
        ):
            self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 1)
        self.assertEqual(closed_fds, [15])

    def test_power_off_card_treats_render_only_eopnotsupp_as_benign(self) -> None:
        closed_fds: list[int] = []
        with (
            mock.patch.object(hdo.os, "open", return_value=19),
            mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
            mock.patch.object(hdo, "get_resources", side_effect=OSError(errno.EOPNOTSUPP, "Operation not supported")),
        ):
            self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 0)
        self.assertEqual(closed_fds, [19])

    def test_auto_respects_device_default_and_user_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dev_conf = pathlib.Path(td) / "device.conf"
            disp_conf = pathlib.Path(td) / "display.conf"
            dev_conf.write_text("DEVICE_CODENAME=xun\nDISPLAY_ON_DEFAULT=1\n", encoding="utf-8")

            env = {
                "HEADLESS_DEVICE_CONF": str(dev_conf),
                "HEADLESS_DISPLAY_CONF": str(disp_conf),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch.object(hdo, "power_off_card", side_effect=AssertionError("should skip")) as mock_poc:
                    self.assertEqual(hdo.main(["--auto", "--card", "/dev/dri/card0"]), 0)
                    mock_poc.assert_not_called()

                # Manual invocation without --auto still powers off.
                with mock.patch.object(hdo, "power_off_card", return_value=(1, 0)) as mock_poc:
                    self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 0)
                    mock_poc.assert_called_once_with("/dev/dri/card0")

                # User override DISPLAY_ON=0 overrides device DISPLAY_ON_DEFAULT=1.
                disp_conf.write_text("DISPLAY_ON=0\n", encoding="utf-8")
                with mock.patch.object(hdo, "power_off_card", return_value=(1, 0)) as mock_poc:
                    self.assertEqual(hdo.main(["--auto", "--card", "/dev/dri/card0"]), 0)
                    mock_poc.assert_called_once_with("/dev/dri/card0")

                # User override DISPLAY_ON=1 overrides headless device DISPLAY_ON_DEFAULT=0.
                dev_conf.write_text("DEVICE_CODENAME=raven\nDISPLAY_ON_DEFAULT=0\n", encoding="utf-8")
                disp_conf.write_text("DISPLAY_ON=1\n", encoding="utf-8")
                with mock.patch.object(hdo, "power_off_card", side_effect=AssertionError("should skip")) as mock_poc:
                    self.assertEqual(hdo.main(["--auto", "--card", "/dev/dri/card0"]), 0)
                    mock_poc.assert_not_called()

    def test_auto_powers_off_standalone_backlight_only_when_policy_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bl = pathlib.Path(td) / "sys" / "class" / "backlight" / "ktz8866-backlight"
            bl.mkdir(parents=True)
            disp_conf = pathlib.Path(td) / "display.conf"
            env = {
                "HEADLESS_SYSFS_ROOT": str(pathlib.Path(td) / "sys"),
                "HEADLESS_DEVICE_CONF": str(pathlib.Path(td) / "missing"),
                "HEADLESS_DISPLAY_CONF": str(disp_conf),
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                hdo, "power_off_card", return_value=(0, 0)
            ):
                for policy, expected in (("1", "0"), ("0", "4")):
                    disp_conf.write_text(f"DISPLAY_ON={policy}\n", encoding="utf-8")
                    (bl / "bl_power").write_text("0", encoding="ascii")
                    (bl / "brightness").write_text("900", encoding="ascii")
                    self.assertEqual(hdo.main(["--auto", "--card", "/dev/dri/card0"]), 0)
                    self.assertEqual((bl / "bl_power").read_text(encoding="ascii"), expected)
                    self.assertEqual((bl / "brightness").read_text(encoding="ascii"), "900")


if __name__ == "__main__":
    unittest.main()
