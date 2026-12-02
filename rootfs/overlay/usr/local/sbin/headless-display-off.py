#!/usr/bin/env python3
"""Power down bootloader splash displays on headless phones via standard Linux DRM KMS.

Android bootloaders (e.g. Pixel ABL) leave the OLED/LCD panel powered on displaying
the static splash logo (continuous splash), burning ~0.8-1.1 W and risking OLED
burn-in on intact screens. Taking DRM ownership with a transient black dumb buffer
and immediately disabling every CRTC transitions the DSI panel cleanly to Off
(0 mW on VSYS_PWR_DISPLAY) without requiring any userspace compositor or library.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import glob
import os
import pathlib
import struct
import sys
import time

# Standard Linux uapi/drm/drm.h ioctl numbers (identical on arm64 and x86_64)
DRM_IOCTL_MODE_GETRESOURCES = 0xC04064A0  # _IOWR('d', 0xA0, struct drm_mode_card_res [64])
DRM_IOCTL_MODE_SETCRTC = 0xC06864A2       # _IOWR('d', 0xA2, struct drm_mode_crtc [104])
DRM_IOCTL_MODE_GETENCODER = 0xC01464A6    # _IOWR('d', 0xA6, struct drm_mode_get_encoder [20])
DRM_IOCTL_MODE_GETCONNECTOR = 0xC05064A7  # _IOWR('d', 0xA7, struct drm_mode_get_connector [80])
DRM_IOCTL_MODE_ADDFB = 0xC01C64AE         # _IOWR('d', 0xAE, struct drm_mode_fb_cmd [28])
DRM_IOCTL_MODE_RMFB = 0xC00464AF          # _IOWR('d', 0xAF, __u32 [4])
DRM_IOCTL_MODE_CREATE_DUMB = 0xC02064B2   # _IOWR('d', 0xB2, struct drm_mode_create_dumb [32])
DRM_IOCTL_MODE_DESTROY_DUMB = 0xC00464B4  # _IOWR('d', 0xB4, struct drm_mode_destroy_dumb [4])

DRM_MODE_CONNECTED = 1
DRM_MODE_MODEINFO_SIZE = 68
DRM_ENUM_MAX_RETRIES = 4
DEFAULT_STATE_DIR = pathlib.Path("/run/headless-display-off")


def get_resources(fd: int) -> tuple[list[int], list[int]]:
    """Enumerate CRTC and connector IDs, retrying if counts grow between ioctls."""
    cap_crtc = 0
    cap_conn = 0
    for _ in range(DRM_ENUM_MAX_RETRIES):
        crtcs = (ctypes.c_uint32 * max(1, cap_crtc))()
        conns = (ctypes.c_uint32 * max(1, cap_conn))()
        buf = bytearray(
            struct.pack(
                "<QQQQIIIIIIII",
                0,
                ctypes.addressof(crtcs) if cap_crtc else 0,
                ctypes.addressof(conns) if cap_conn else 0,
                0,
                0,
                cap_crtc,
                cap_conn,
                0,
                0,
                0,
                0,
                0,
            )
        )
        fcntl.ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, buf)
        _, _, _, _, _, out_crtc, out_conn, _, _, _, _, _ = struct.unpack("<QQQQIIIIIIII", buf)
        if out_crtc == 0:
            return [], []
        if out_crtc <= cap_crtc and out_conn <= cap_conn:
            return list(crtcs)[:out_crtc], list(conns)[:out_conn]
        cap_crtc = max(cap_crtc, out_crtc)
        cap_conn = max(cap_conn, out_conn)
    raise OSError("DRM resource counts kept changing during enumeration")


def get_connector_info(fd: int, conn_id: int) -> tuple[int, bytes | None, list[int]]:
    """Return (connection_status, first_mode_bytes_or_None, encoder_ids), retrying on count growth."""
    cap_modes = 0
    cap_encs = 0
    for _ in range(DRM_ENUM_MAX_RETRIES):
        modes_buf = (ctypes.c_ubyte * (DRM_MODE_MODEINFO_SIZE * max(1, cap_modes)))()
        encs_buf = (ctypes.c_uint32 * max(1, cap_encs))()
        cb = bytearray(80)
        struct.pack_into(
            "<QQQQIIIIIIIIIII",
            cb,
            0,
            ctypes.addressof(encs_buf) if cap_encs else 0,
            ctypes.addressof(modes_buf) if cap_modes else 0,
            0,
            0,
            cap_modes,
            0,
            cap_encs,
            0,
            conn_id,
            0,
            0,
            0,
            0,
            0,
            0,
        )
        fcntl.ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, cb)
        _, _, _, _, out_modes, _, out_encs, _, _, _, _, out_status, _, _, _ = struct.unpack_from(
            "<QQQQIIIIIIIIIII", cb, 0
        )
        if out_status != DRM_MODE_CONNECTED or out_modes == 0:
            return out_status, None, []
        if out_modes <= cap_modes and out_encs <= cap_encs:
            return out_status, bytes(modes_buf[:DRM_MODE_MODEINFO_SIZE]), list(encs_buf)[:out_encs]
        cap_modes = max(cap_modes, out_modes)
        cap_encs = max(cap_encs, out_encs)
    raise OSError(f"DRM connector {conn_id} counts kept changing during enumeration")


def pick_crtc_for_encoders(fd: int, crtcs: list[int], enc_ids: list[int]) -> int:
    for enc_id in enc_ids:
        eb = bytearray(struct.pack("<IIIII", enc_id, 0, 0, 0, 0))
        try:
            fcntl.ioctl(fd, DRM_IOCTL_MODE_GETENCODER, eb)
        except OSError:
            continue
        _, _, _, possible_crtcs, _ = struct.unpack("<IIIII", eb)
        for idx, crtc_id in enumerate(crtcs):
            if possible_crtcs & (1 << idx):
                return crtc_id
    return crtcs[0]


def disable_crtc(fd: int, crtc_id: int) -> None:
    sc_off = bytearray(104)
    struct.pack_into("<QIIIIIII", sc_off, 0, 0, 0, crtc_id, 0, 0, 0, 0, 0)
    fcntl.ioctl(fd, DRM_IOCTL_MODE_SETCRTC, sc_off)


def power_off_connector(fd: int, conn_id: int, crtc_id: int, mode0: bytes) -> None:
    _, hdisp, _, _, _, _, vdisp = struct.unpack_from("<IHHHHHH", mode0, 0)
    if hdisp == 0 or vdisp == 0:
        raise ValueError(f"invalid mode geometry {hdisp}x{vdisp}")

    dumb = bytearray(struct.pack("<IIIIIIQ", vdisp, hdisp, 32, 0, 0, 0, 0))
    fcntl.ioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, dumb)
    _, _, _, _, handle, pitch, _ = struct.unpack("<IIIIIIQ", dumb)
    fb_id = 0
    try:
        fb = bytearray(struct.pack("<IIIIIII", 0, hdisp, vdisp, pitch, 32, 24, handle))
        fcntl.ioctl(fd, DRM_IOCTL_MODE_ADDFB, fb)
        fb_id = struct.unpack_from("<I", fb, 0)[0]

        conn_arr = (ctypes.c_uint32 * 1)(conn_id)
        sc_on = bytearray(104)
        struct.pack_into("<QIIIIIII", sc_on, 0, ctypes.addressof(conn_arr), 1, crtc_id, fb_id, 0, 0, 0, 1)
        sc_on[36:104] = mode0
        fcntl.ioctl(fd, DRM_IOCTL_MODE_SETCRTC, sc_on)
        disable_crtc(fd, crtc_id)
    finally:
        if fb_id:
            try:
                fcntl.ioctl(fd, DRM_IOCTL_MODE_RMFB, bytearray(struct.pack("<I", fb_id)))
            except OSError:
                pass
        try:
            fcntl.ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, bytearray(struct.pack("<I", handle)))
        except OSError:
            pass


def power_off_card(card_path: str) -> tuple[int, int]:
    """Take DRM ownership of connected displays on `card_path` and power them off.

    Leaves cards without any connected display connectors untouched (benign).
    Returns (turned_off_count, failure_count).
    """
    fd = os.open(card_path, os.O_RDWR)
    turned_off = 0
    failures = 0
    eligible = 0
    try:
        crtcs, conns = get_resources(fd)
        if not crtcs or not conns:
            return 0, 0
        for conn_id in conns:
            try:
                status, mode0, enc_ids = get_connector_info(fd, conn_id)
                if status != DRM_MODE_CONNECTED or mode0 is None:
                    continue
                eligible += 1
                crtc_id = pick_crtc_for_encoders(fd, crtcs, enc_ids)
                power_off_connector(fd, conn_id, crtc_id, mode0)
                turned_off += 1
            except (OSError, ValueError) as exc:
                failures += 1
                print(f"[headless-display-off] ERROR: {card_path} conn {conn_id}: {exc}", file=sys.stderr)
        if eligible > 0:
            for crtc_id in crtcs:
                try:
                    disable_crtc(fd, crtc_id)
                except OSError as exc:
                    failures += 1
                    print(f"[headless-display-off] ERROR: {card_path} disable crtc {crtc_id}: {exc}", file=sys.stderr)
    finally:
        os.close(fd)
    return turned_off, failures


def wait_for_drm_cards(wait_seconds: int) -> list[str]:
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        cards = sorted(glob.glob("/dev/dri/card[0-9]*"))
        if cards or time.monotonic() >= deadline:
            return cards
        time.sleep(0.25)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Power off bootloader splash displays via DRM KMS.")
    parser.add_argument(
        "--wait-seconds",
        type=int,
        default=10,
        help="Bounded wait for /dev/dri/card* device registration before assuming headless-only kernel",
    )
    parser.add_argument(
        "--state-dir",
        type=pathlib.Path,
        default=DEFAULT_STATE_DIR,
        help="Per-boot runtime stamp directory so udev re-triggers skip already powered-off cards",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore per-boot runtime stamps and power off all cards again",
    )
    args = parser.parse_args(argv)

    cards = wait_for_drm_cards(args.wait_seconds)
    if not cards:
        print(f"[headless-display-off] no /dev/dri/card* devices after {args.wait_seconds}s; nothing to power off")
        return 0

    try:
        args.state_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    total_off = 0
    total_failures = 0
    for card in cards:
        stamp = args.state_dir / pathlib.Path(card).name
        if not args.force and stamp.is_file():
            continue
        try:
            off, fail = power_off_card(card)
            total_off += off
            total_failures += fail
            if fail == 0:
                try:
                    stamp.write_text(f"{off}\n", encoding="utf-8")
                except OSError:
                    pass
        except OSError as exc:
            total_failures += 1
            print(f"[headless-display-off] ERROR: failed on {card}: {exc}", file=sys.stderr)

    print(f"[headless-display-off] powered off {total_off} display connector(s) across {len(cards)} card(s)")
    if total_failures:
        print(f"[headless-display-off] ERROR: {total_failures} DRM operation(s) failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
