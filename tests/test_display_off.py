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
    def setUp(self) -> None:
        # Even a mocked DRM card can trigger a backlight write via sysfs.
        sysfs = tempfile.TemporaryDirectory()
        self.addCleanup(sysfs.cleanup)
        env = mock.patch.dict(os.environ, {"HEADLESS_SYSFS_ROOT": sysfs.name})
        env.start()
        self.addCleanup(env.stop)

    def _glob_cards(self, pattern: str) -> list[str]:
        self.assertEqual(pattern, "/dev/dri/card[0-9]*")
        return ["/dev/dri/card0", "/dev/dri/card1"]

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

    def test_pick_crtc_prefers_active_encoder_crtc_then_bitmask(self) -> None:
        def fake_ioctl(fd: int, req: int, buf: bytearray) -> int:
            # Encoder 10 is already active on CRTC 182 and compatible with both CRTCs (0b11).
            struct.pack_into("<IIIII", buf, 0, 10, 0, 182, 0b11, 0)
            return 0

        with mock.patch.object(hdo.fcntl, "ioctl", side_effect=fake_ioctl):
            self.assertEqual(hdo.pick_crtc_for_encoders(3, [163, 182], [10]), 182)

    def test_render_only_eopnotsupp_and_enotsup_exit_zero(self) -> None:
        for err_no in (errno.EOPNOTSUPP, errno.ENOTSUP):
            with self.subTest(errno=err_no):
                with mock.patch.object(
                    hdo.fcntl,
                    "ioctl",
                    side_effect=OSError(err_no, "Operation not supported"),
                ):
                    self.assertEqual(hdo.get_resources(3), ([], []))

                closed_fds: list[int] = []
                with (
                    mock.patch.object(hdo.os, "open", return_value=21),
                    mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
                    mock.patch.object(
                        hdo.fcntl,
                        "ioctl",
                        side_effect=OSError(err_no, "Operation not supported"),
                    ),
                ):
                    self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 0)
                self.assertEqual(closed_fds, [21])

                # Also verify direct get_resources raising EOPNOTSUPP/ENOTSUP is benign in power_off_card.
                closed_fds2: list[int] = []
                with (
                    mock.patch.object(hdo.os, "open", return_value=22),
                    mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds2.append(fd)),
                    mock.patch.object(
                        hdo,
                        "get_resources",
                        side_effect=OSError(err_no, "Operation not supported"),
                    ),
                ):
                    self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 0)
                self.assertEqual(closed_fds2, [22])

        # Real ioctl errors (e.g. EACCES) must still fail nonzero and close fd.
        closed_err: list[int] = []
        with (
            mock.patch.object(hdo.os, "open", return_value=23),
            mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_err.append(fd)),
            mock.patch.object(hdo.fcntl, "ioctl", side_effect=OSError(errno.EACCES, "Permission denied")),
        ):
            self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 1)
        self.assertEqual(closed_err, [23])

    def test_mixed_render_only_card_and_dual_panel_foldable_kms_card(self) -> None:
        # card0: PowerVR render-only (EOPNOTSUPP on GETRESOURCES)
        # card1: Foldable dual-panel KMS with outer panel (conn 190 -> CRTC 163) and inner panel (conn 200 -> CRTC 182)
        outer_mode = bytearray(68)
        struct.pack_into("<IHHHHHH", outer_mode, 0, 150000, 1080, 0, 0, 0, 0, 2424)
        inner_mode = bytearray(68)
        struct.pack_into("<IHHHHHH", inner_mode, 0, 300000, 2076, 0, 0, 0, 0, 2152)

        fd_map = {"/dev/dri/card0": 30, "/dev/dri/card1": 31}
        closed_fds: list[int] = []
        powered_off: list[tuple[int, int, int]] = []
        disabled_crtcs: list[tuple[int, int]] = []

        def fake_get_resources(fd: int) -> tuple[list[int], list[int]]:
            if fd == 30:
                raise OSError(errno.EOPNOTSUPP, "Operation not supported")
            return [163, 182], [190, 200]

        def fake_get_conn(fd: int, conn_id: int) -> tuple[int, bytes | None, list[int]]:
            self.assertEqual(fd, 31)
            if conn_id == 190:
                return hdo.DRM_MODE_CONNECTED, bytes(outer_mode), [10]
            return hdo.DRM_MODE_CONNECTED, bytes(inner_mode), [11]

        def fake_pick_crtc(fd: int, crtcs: list[int], enc_ids: list[int]) -> int:
            return 163 if enc_ids == [10] else 182

        with (
            mock.patch.object(hdo.glob, "glob", side_effect=self._glob_cards),
            mock.patch.object(hdo.os, "open", side_effect=lambda p, f: fd_map[p]),
            mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
            mock.patch.object(hdo, "get_resources", side_effect=fake_get_resources),
            mock.patch.object(hdo, "get_connector_info", side_effect=fake_get_conn),
            mock.patch.object(hdo, "pick_crtc_for_encoders", side_effect=fake_pick_crtc),
            mock.patch.object(
                hdo,
                "power_off_connector",
                side_effect=lambda fd, conn, crtc, mode: powered_off.append((fd, conn, crtc)),
            ),
            mock.patch.object(
                hdo,
                "disable_crtc",
                side_effect=lambda fd, crtc: disabled_crtcs.append((fd, crtc)),
            ),
        ):
            self.assertEqual(hdo.main([]), 0)

        self.assertEqual(closed_fds, [30, 31])
        self.assertEqual(powered_off, [(31, 190, 163), (31, 200, 182)])
        self.assertEqual(disabled_crtcs, [(31, 163), (31, 182)])

    def test_render_only_enotty_and_einval_skip_without_aborting_kms_cards(self) -> None:
        mode0 = bytearray(68)
        struct.pack_into("<IHHHHHH", mode0, 0, 150000, 1080, 0, 0, 0, 0, 2424)

        for err_no in (errno.ENOTTY, errno.EINVAL):
            with self.subTest(errno=err_no):
                with mock.patch.object(
                    hdo.fcntl,
                    "ioctl",
                    side_effect=OSError(err_no, "Non-KMS DRM node"),
                ):
                    self.assertEqual(hdo.get_resources(3), ([], []))

                # Mixed cards: card0 (PowerVR pvrsrvkm returning ENOTTY/EINVAL) + card1 (KMS display)
                fd_map = {"/dev/dri/card0": 40, "/dev/dri/card1": 41}
                closed_fds: list[int] = []
                powered_off: list[tuple[int, int, int]] = []

                def fake_ioctl(fd: int, req: int, buf: bytearray) -> int:
                    if fd == 40:
                        raise OSError(err_no, "Non-KMS DRM node")
                    _, crtc_p, conn_p, _, _, cap_crtc, cap_conn, *_ = struct.unpack("<QQQQIIIIIIII", buf)
                    if cap_crtc == 0:
                        struct.pack_into("<II", buf, 36, 1, 1)
                    else:
                        (ctypes.c_uint32 * 1).from_address(crtc_p)[0] = 163
                        (ctypes.c_uint32 * 1).from_address(conn_p)[0] = 190
                        struct.pack_into("<II", buf, 36, 1, 1)
                    return 0

                with (
                    mock.patch.object(hdo.glob, "glob", side_effect=self._glob_cards),
                    mock.patch.object(hdo.os, "open", side_effect=lambda p, f: fd_map[p]),
                    mock.patch.object(hdo.os, "close", side_effect=lambda fd: closed_fds.append(fd)),
                    mock.patch.object(hdo.fcntl, "ioctl", side_effect=fake_ioctl),
                    mock.patch.object(hdo, "get_connector_info", return_value=(hdo.DRM_MODE_CONNECTED, bytes(mode0), [10])),
                    mock.patch.object(hdo, "pick_crtc_for_encoders", return_value=163),
                    mock.patch.object(
                        hdo,
                        "power_off_connector",
                        side_effect=lambda fd, conn, crtc, mode: powered_off.append((fd, conn, crtc)),
                    ),
                    mock.patch.object(hdo, "disable_crtc"),
                ):
                    self.assertEqual(hdo.main([]), 0)

                self.assertEqual(closed_fds, [40, 41])
                self.assertEqual(powered_off, [(41, 190, 163)])

        # EINVAL on a retry AFTER initial KMS probe succeeded (cap_crtc > 0) must still raise.
        attempt = {"n": 0}

        def fail_second_probe(fd: int, req: int, buf: bytearray) -> int:
            attempt["n"] += 1
            if attempt["n"] == 1:
                struct.pack_into("<II", buf, 36, 1, 1)
                return 0
            raise OSError(errno.EINVAL, "unexpected second-pass EINVAL")

        with mock.patch.object(hdo.fcntl, "ioctl", side_effect=fail_second_probe):
            with self.assertRaises(OSError):
                hdo.get_resources(3)

    def test_auto_powers_off_unless_display_conf_keeps_the_display_on(self) -> None:
        for conf, args, powers_off in (
            (None, ["--auto"], True),
            ("DISPLAY_ON=0\n", ["--auto"], True),
            ("garbage\n", ["--auto"], True),
            ("# note\nDISPLAY_ON=1\n", ["--auto"], False),
            ("DISPLAY_ON=1\n", [], True),
        ):
            with self.subTest(conf=conf, args=args), tempfile.TemporaryDirectory() as td:
                path = pathlib.Path(td) / "display.conf"
                if conf is not None:
                    path.write_text(conf, encoding="utf-8")
                env = {"HEADLESS_DISPLAY_CONF": str(path), "HEADLESS_SYSFS_ROOT": td}
                with mock.patch.dict(os.environ, env), mock.patch.object(hdo, "power_off_card", return_value=(1, 0)) as off:
                    self.assertEqual(hdo.main([*args, "--card", "/dev/dri/card0"]), 0)
                self.assertEqual(off.called, powers_off)

    def test_backlight_is_blanked_only_behind_a_bootloader_framebuffer(self) -> None:
        for driver, want in (("simple-framebuffer", "4"), ("exynos-drm", "0")):
            with self.subTest(driver=driver), tempfile.TemporaryDirectory() as td:
                sysfs = pathlib.Path(td)
                (sysfs / "drivers" / driver).mkdir(parents=True)
                (sysfs / "class/drm/card0/device").mkdir(parents=True)
                (sysfs / "class/drm/card0/device/driver").symlink_to(sysfs / "drivers" / driver)
                bl = sysfs / "class/backlight/ktz8866"
                bl.mkdir(parents=True)
                (bl / "bl_power").write_text("0")
                (bl / "brightness").write_text("1024")
                with mock.patch.dict(os.environ, {"HEADLESS_SYSFS_ROOT": td}), mock.patch.object(
                    hdo, "power_off_card", return_value=(1, 0)
                ):
                    self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 0)
                self.assertEqual((bl / "bl_power").read_text(), want)
                self.assertEqual((bl / "brightness").read_text(), "1024")

    def test_backlight_write_failure_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sysfs = pathlib.Path(td)
            (sysfs / "simple-framebuffer").mkdir()
            (sysfs / "class/drm/card0/device").mkdir(parents=True)
            (sysfs / "class/drm/card0/device/driver").symlink_to(sysfs / "simple-framebuffer")
            (sysfs / "class/backlight/ktz8866/bl_power").mkdir(parents=True)  # not writable as a file
            with mock.patch.dict(os.environ, {"HEADLESS_SYSFS_ROOT": td}):
                self.assertEqual(hdo.blank_backlights("/dev/dri/card0"), 1)

    def test_auto_powers_off_standalone_backlight_only_when_policy_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bl = pathlib.Path(td) / "sys" / "class" / "backlight" / "ktz8866-backlight"
            bl.mkdir(parents=True)
            card = pathlib.Path(td) / "sys" / "class" / "drm" / "card0" / "device"
            card.mkdir(parents=True)
            driver = pathlib.Path(td) / "sys/bus/platform/drivers/simple-framebuffer"
            driver.mkdir(parents=True)
            (card / "driver").symlink_to(driver)
            disp_conf = pathlib.Path(td) / "display.conf"
            env = {
                "HEADLESS_SYSFS_ROOT": str(pathlib.Path(td) / "sys"),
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

    def test_vanished_card_exits_zero_without_touching_backlight(self) -> None:
        for err_no in (errno.ENOENT, errno.ENODEV):
            with self.subTest(errno=err_no):
                with (
                    mock.patch.object(hdo.os, "open", side_effect=OSError(err_no, "No such device")),
                    mock.patch.object(hdo, "blank_backlights") as mock_bl,
                    mock.patch.object(hdo, "blank_framebuffers") as mock_fb,
                ):
                    self.assertEqual(hdo.main(["--auto", "--card", "/dev/dri/card0"]), 0)
                mock_bl.assert_not_called()
                mock_fb.assert_not_called()

    def test_blanks_fbdev_after_power_off_to_prevent_drm_lastclose_relight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sysfs = pathlib.Path(td)
            fb0 = sysfs / "class" / "graphics" / "fb0"
            fb0.mkdir(parents=True)
            blank = fb0 / "blank"
            blank.write_text("0", encoding="ascii")
            with mock.patch.dict(os.environ, {"HEADLESS_SYSFS_ROOT": td}):
                # Render-only / 0 connectors turned off leaves fb0 untouched.
                with mock.patch.object(hdo, "power_off_card", return_value=(0, 0)):
                    self.assertEqual(hdo.main(["--card", "/dev/dri/card0"]), 0)
                self.assertEqual(blank.read_text(encoding="ascii"), "0")

                # Turning off >= 1 connector blanks fb0 afterwards so drm_lastclose() cannot light it back up.
                with mock.patch.object(hdo, "power_off_card", return_value=(1, 0)):
                    self.assertEqual(hdo.main(["--card", "/dev/dri/card1"]), 0)
                self.assertEqual(blank.read_text(encoding="ascii"), "4")

                # Benign driver errnos (e.g. fbdev without blank support) do not fail display-off.
                with mock.patch("builtins.open", side_effect=OSError(errno.EINVAL, "not supported")):
                    self.assertEqual(hdo.blank_framebuffers(), 0)

                # Permission errors still fail nonzero.
                with mock.patch("builtins.open", side_effect=OSError(errno.EACCES, "denied")):
                    self.assertEqual(hdo.blank_framebuffers(), 1)


class TestDisplayOffOverlayPackaging(unittest.TestCase):
    def test_getty_tty1_keep_dark_dropin_present_and_packaged_for_both_distros(self) -> None:
        dropin_rel = "/etc/systemd/system/getty@tty1.service.d/10-keep-dark.conf"
        dropin = REPO_ROOT / "rootfs" / "overlay" / dropin_rel.lstrip("/")
        self.assertTrue(dropin.is_file(), f"missing drop-in: {dropin}")
        body = dropin.read_text(encoding="utf-8")
        self.assertIn("[Service]", body)
        for directive in ("TTYReset=no", "TTYVHangup=no", "TTYVTDisallocate=no"):
            self.assertIn(directive, body)

        spec = importlib.util.spec_from_file_location(
            "build_system_bundle_for_display_test",
            REPO_ROOT / "rootfs" / "build_system_bundle.py",
        )
        assert spec and spec.loader
        bundler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bundler)

        updater = bundler._load_os_upgrade()
        ok, reason = updater.validate_managed_path(dropin_rel)
        self.assertTrue(ok, f"os-upgrade rejected {dropin_rel}: {reason}")

        with tempfile.TemporaryDirectory() as td:
            conf_stage = pathlib.Path(td)
            for name in ("device", "device.conf", "bootctrl.conf", "vendor.conf"):
                (conf_stage / name).write_text("xun\n", encoding="utf-8")
            for distro in ("debian", "arch"):
                with self.subTest(distro=distro):
                    staged = bundler._collect_staged_files(
                        overlay_dir=REPO_ROOT / "rootfs" / "overlay",
                        conf_stage=conf_stage,
                        distro=distro,
                    )
                    self.assertIn(dropin_rel, staged)
                    data, mode = staged[dropin_rel]
                    self.assertEqual(mode, 0o644)
                    self.assertIn(b"TTYVTDisallocate=no", data)


if __name__ == "__main__":
    unittest.main()
