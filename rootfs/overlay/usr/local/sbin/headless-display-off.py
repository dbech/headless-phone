#!/usr/bin/env python3
"""Power down bootloader splash displays on headless phones via standard Linux DRM KMS.

Android bootloaders (e.g. Pixel ABL) leave the OLED/LCD panel powered on displaying
the static splash logo (continuous splash), burning ~0.8-1.1 W and risking OLED
burn-in on intact screens. Taking DRM ownership with a transient black dumb buffer
and immediately disabling every CRTC transitions the DSI panel cleanly to Off
(0 mW on VSYS_PWR_DISPLAY) without requiring any userspace compositor or library.
"""

from __future__ import annotations

import ctypes
import fcntl
import glob
import os
import struct
import sys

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


def get_resources(fd: int) -> tuple[list[int], list[int]]:
    buf = bytearray(64)
    fcntl.ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, buf)
    _, _, _, _, _, n_crtc, n_conn, _, _, _, _, _ = struct.unpack("<QQQQIIIIIIII", buf)
    if n_crtc == 0:
        return [], []

    crtcs = (ctypes.c_uint32 * n_crtc)()
    conns = (ctypes.c_uint32 * max(1, n_conn))()
    buf2 = bytearray(
        struct.pack(
            "<QQQQIIIIIIII",
            0,
            ctypes.addressof(crtcs),
            ctypes.addressof(conns) if n_conn else 0,
            0,
            0,
            n_crtc,
            n_conn,
            0,
            0,
            0,
            0,
            0,
        )
    )
    fcntl.ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, buf2)
    return list(crtcs), list(conns)[:n_conn]


def get_connector_info(fd: int, conn_id: int) -> tuple[int, bytes | None, list[int]]:
    """Return (connection_status, first_mode_bytes_or_None, encoder_ids)."""
    cb = bytearray(80)
    struct.pack_into("<QQQQIIIIIIIIIII", cb, 0, 0, 0, 0, 0, 0, 0, 0, 0, conn_id, 0, 0, 0, 0, 0, 0)
    fcntl.ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, cb)
    _, _, _, _, n_modes, _, n_encs, _, _, _, _, conn_status, _, _, _ = struct.unpack_from("<QQQQIIIIIIIIIII", cb, 0)

    if conn_status != DRM_MODE_CONNECTED or n_modes == 0:
        return conn_status, None, []

    modes_buf = (ctypes.c_ubyte * (DRM_MODE_MODEINFO_SIZE * n_modes))()
    encs_buf = (ctypes.c_uint32 * max(1, n_encs))()
    cb2 = bytearray(80)
    struct.pack_into(
        "<QQQQIIIIIIIIIII",
        cb2,
        0,
        ctypes.addressof(encs_buf) if n_encs else 0,
        ctypes.addressof(modes_buf),
        0,
        0,
        n_modes,
        0,
        n_encs,
        0,
        conn_id,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    fcntl.ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, cb2)
    return conn_status, bytes(modes_buf[:DRM_MODE_MODEINFO_SIZE]), list(encs_buf)[:n_encs]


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


def power_off_card(card_path: str) -> int:
    """Take DRM ownership of connected displays on `card_path` and power them off. Returns count powered off."""
    fd = os.open(card_path, os.O_RDWR)
    turned_off = 0
    try:
        crtcs, conns = get_resources(fd)
        if not crtcs:
            return 0
        for conn_id in conns:
            try:
                status, mode0, enc_ids = get_connector_info(fd, conn_id)
                if status != DRM_MODE_CONNECTED or mode0 is None:
                    continue
                crtc_id = pick_crtc_for_encoders(fd, crtcs, enc_ids)
                power_off_connector(fd, conn_id, crtc_id, mode0)
                turned_off += 1
            except (OSError, ValueError) as exc:
                print(f"[headless-display-off] WARN: {card_path} conn {conn_id}: {exc}", file=sys.stderr)
        for crtc_id in crtcs:
            try:
                disable_crtc(fd, crtc_id)
            except OSError:
                pass
    finally:
        os.close(fd)
    return turned_off


def main() -> int:
    cards = sorted(glob.glob("/dev/dri/card[0-9]*"))
    if not cards:
        print("[headless-display-off] no /dev/dri/card* devices; nothing to power off")
        return 0
    total = 0
    for card in cards:
        try:
            total += power_off_card(card)
        except OSError as exc:
            print(f"[headless-display-off] WARN: skipping {card}: {exc}", file=sys.stderr)
    print(f"[headless-display-off] powered off {total} display connector(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
