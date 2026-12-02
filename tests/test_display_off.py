#!/usr/bin/env python3
"""Unit tests for rootfs/overlay/usr/local/sbin/headless-display-off.py."""

from __future__ import annotations

import ctypes
import importlib.util
import os
import pathlib
import struct
import tempfile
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

    def test_main_benign_when_no_cards_or_disconnected_panel_and_late_card_handled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(hdo, "wait_for_drm_cards", return_value=[]):
                self.assertEqual(hdo.main(["--wait-seconds", "0", "--state-dir", td]), 0)

            # Disconnected-only card0 must not invoke disable_crtc (which would fail on non-display cards).
            closed_fds: list[int] = []
            with (
                mock.patch.object(hdo, "wait_for_drm_cards", return_value=["/dev/dri/card0"]),
                mock.patch.object(hdo.os, "open", return_value=10),
                mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
                mock.patch.object(hdo, "get_resources", return_value=([163], [190])),
                mock.patch.object(hdo, "get_connector_info", return_value=(2, None, [])),  # disconnected
                mock.patch.object(hdo, "disable_crtc", side_effect=OSError("should not be called")) as mock_dis,
            ):
                self.assertEqual(hdo.main(["--wait-seconds", "0", "--state-dir", td]), 0)
                mock_dis.assert_not_called()
            self.assertEqual(closed_fds, [10])

            # Later, card1 arrives with a real panel: card0 is skipped via stamp, card1 is powered off.
            mode0 = bytearray(68)
            struct.pack_into("<IHHHHHH", mode0, 0, 298620, 1440, 0, 0, 0, 0, 3120)
            opened_cards: list[str] = []
            with (
                mock.patch.object(hdo, "wait_for_drm_cards", return_value=["/dev/dri/card0", "/dev/dri/card1"]),
                mock.patch.object(hdo.os, "open", side_effect=lambda p, f: (opened_cards.append(p), 11)[1]),
                mock.patch.object(hdo.os, "close"),
                mock.patch.object(hdo, "get_resources", return_value=([163], [190])),
                mock.patch.object(hdo, "get_connector_info", return_value=(hdo.DRM_MODE_CONNECTED, bytes(mode0), [10])),
                mock.patch.object(hdo, "pick_crtc_for_encoders", return_value=163),
                mock.patch.object(hdo, "power_off_connector") as mock_po,
                mock.patch.object(hdo, "disable_crtc"),
            ):
                self.assertEqual(hdo.main(["--wait-seconds", "0", "--state-dir", td]), 0)
                mock_po.assert_called_once()
            self.assertEqual(opened_cards, ["/dev/dri/card1"])

    def test_main_returns_nonzero_and_closes_fd_when_modeset_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            closed_fds: list[int] = []
            mode0 = bytearray(68)
            struct.pack_into("<IHHHHHH", mode0, 0, 298620, 1440, 0, 0, 0, 0, 3120)
            with (
                mock.patch.object(hdo, "wait_for_drm_cards", return_value=["/dev/dri/card0"]),
                mock.patch.object(hdo.os, "open", return_value=15),
                mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
                mock.patch.object(hdo, "get_resources", return_value=([163], [190])),
                mock.patch.object(hdo, "get_connector_info", return_value=(hdo.DRM_MODE_CONNECTED, bytes(mode0), [10])),
                mock.patch.object(hdo, "pick_crtc_for_encoders", return_value=163),
                mock.patch.object(hdo, "power_off_connector", side_effect=OSError("modeset failed")),
                mock.patch.object(hdo, "disable_crtc"),
            ):
                self.assertEqual(hdo.main(["--wait-seconds", "0", "--state-dir", td]), 1)
            self.assertEqual(closed_fds, [15])
            # Failed card must NOT be stamped so a retry can still power it off.
            self.assertFalse((pathlib.Path(td) / "card0").exists())


if __name__ == "__main__":
    unittest.main()
