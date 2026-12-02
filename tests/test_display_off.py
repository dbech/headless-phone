#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/headless-display-off.py."""

from __future__ import annotations

import importlib.util
import os
import pathlib
import struct
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "sbin" / "headless-display-off.py"

if os.name == "posix":
    _spec = importlib.util.spec_from_file_location("headless_display_off", SCRIPT_PATH)
    assert _spec and _spec.loader
    hdo = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(hdo)
else:
    hdo = None


@unittest.skipIf(os.name != "posix", "headless-display-off.py requires POSIX fcntl")
class TestHeadlessDisplayOff(unittest.TestCase):
    def test_power_off_connector_cleans_up_on_setcrtc_failure(self) -> None:
        calls: list[int] = []

        def fake_ioctl(fd: int, req: int, buf: bytearray) -> int:
            calls.append(req)
            if req == hdo.DRM_IOCTL_MODE_CREATE_DUMB:
                # write handle=7, pitch=5760, size=1024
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
            # bit 1 set -> second CRTC (182)
            struct.pack_into("<IIIII", buf, 0, 10, 0, 0, 0b10, 0)
            return 0

        with mock.patch.object(hdo.fcntl, "ioctl", side_effect=fake_ioctl):
            self.assertEqual(hdo.pick_crtc_for_encoders(3, [163, 182], [10]), 182)


if __name__ == "__main__":
    unittest.main()
