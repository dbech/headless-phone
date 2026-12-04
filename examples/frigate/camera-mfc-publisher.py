#!/usr/bin/env python3
"""Supervises Pixel 6 / 6 Pro internal camera -> Exynos MFC H.264 -> RTSP publish.

Pipes live NV12 frames from the phone's internal camera ISP (`headless-camera.py`)
into zero-copy DMA-BUF hardware H.264 encoding (`headless-mfc-encode.py` on
`/dev/video7`), then remuxes (`-c:v copy`, zero CPU re-encoding) via `ffmpeg`
into Frigate's built-in `go2rtc` RTSP server (`rtsp://127.0.0.1:8554/pixel_cam`).

Benefits:
  - Frigate runs in a vanilla, unprivileged Docker container with zero camera or
    V4L2 device passthrough.
  - Waits for go2rtc's RTSP TCP listener before powering on the camera ISP.
  - Cleans up all 3 pipeline processes cleanly on SIGTERM/SIGINT or stage exit,
    with bounded exponential backoff retries.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
from typing import Any


DEFAULT_CAMERA_CLI = pathlib.Path("/usr/local/bin/headless-camera.py")
DEFAULT_MFC_CLI = pathlib.Path("/usr/local/bin/headless-mfc-encode.py")
DEFAULT_RTSP_URL = "rtsp://127.0.0.1:8554/pixel_cam"


def parse_rtsp_host_port(rtsp_url: str) -> tuple[str, int]:
    """Validate an rtsp:// URL and extract (host, port)."""
    parsed = urllib.parse.urlparse(rtsp_url)
    if parsed.scheme != "rtsp" or not parsed.hostname:
        raise ValueError(f"invalid RTSP URL (expected rtsp://host:port/stream): {rtsp_url!r}")
    port = parsed.port if parsed.port is not None else 554
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid RTSP port {port}")
    return parsed.hostname, port


def build_pipeline_commands(
    *,
    camera_cli: pathlib.Path,
    mfc_cli: pathlib.Path,
    ffmpeg_bin: str,
    camera_id: int,
    width: int,
    height: int,
    fps: int,
    bitrate: int,
    gop: int,
    warmup: int,
    rtsp_url: str,
) -> tuple[list[str], list[str], list[str]]:
    """Build exact argv lists for camera capture, MFC H.264 encode, and ffmpeg RTSP publish."""
    if width < 160 or height < 120 or (width % 2) != 0 or (height % 2) != 0:
        raise ValueError(f"invalid even dimensions: {width}x{height}")
    if not (1 <= fps <= 60):
        raise ValueError(f"fps must be 1..60, got {fps}")
    if bitrate <= 0 or gop <= 0:
        raise ValueError(f"bitrate ({bitrate}) and gop ({gop}) must be positive")
    parse_rtsp_host_port(rtsp_url)

    cam_cmd = [
        sys.executable,
        str(camera_cli),
        "stream",
        "--camera", str(camera_id),
        "--width", str(width),
        "--height", str(height),
        "--fps", str(fps),
        "--warmup", str(warmup),
        "--frames", "0",
    ]
    mfc_cmd = [
        sys.executable,
        str(mfc_cli),
        "--raw-nv12",
        "-i", "-",
        "--width", str(width),
        "--height", str(height),
        "--fps", str(fps),
        "--gop", str(gop),
        "--bitrate", str(bitrate),
        "--codec", "h264",
        "-o", "-",
    ]
    ff_cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "warning",
        "-use_wallclock_as_timestamps", "1",
        "-f", "h264",
        "-framerate", str(fps),
        "-i", "pipe:0",
        "-c:v", "copy",
        "-bsf:v", "setts=dts=if(eq(N\\,0)\\,DTS\\,max(DTS\\,PREV_OUTDTS+1)):pts=if(eq(N\\,0)\\,PTS\\,max(PTS\\,PREV_OUTPTS+1))",
        "-f", "rtsp",
        "-rtsp_transport", "tcp",
        rtsp_url,
    ]
    return cam_cmd, mfc_cmd, ff_cmd


def is_tcp_reachable(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _terminate_procs(procs: list[subprocess.Popen[Any]]) -> None:
    for p in procs:
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + 4.0
    for p in procs:
        rem = max(0.05, deadline - time.monotonic())
        if p.poll() is None:
            try:
                p.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                    p.wait(timeout=2.0)
                except OSError:
                    pass


def run_once(
    cam_cmd: list[str],
    mfc_cmd: list[str],
    ff_cmd: list[str],
    stop_flag: list[bool],
) -> tuple[int, int, int]:
    """Launch all 3 stages and monitor until any stage exits or stop_flag[0] becomes True."""
    p_cam: subprocess.Popen[bytes] | None = None
    p_mfc: subprocess.Popen[bytes] | None = None
    p_ff: subprocess.Popen[bytes] | None = None
    try:
        p_cam = subprocess.Popen(cam_cmd, stdout=subprocess.PIPE, stderr=None)
        assert p_cam.stdout is not None
        p_mfc = subprocess.Popen(mfc_cmd, stdin=p_cam.stdout, stdout=subprocess.PIPE, stderr=None)
        # Close parent's copy of p_cam.stdout so p_cam gets SIGPIPE if p_mfc exits.
        p_cam.stdout.close()
        assert p_mfc.stdout is not None
        p_ff = subprocess.Popen(ff_cmd, stdin=p_mfc.stdout, stdout=subprocess.DEVNULL, stderr=None)
        p_mfc.stdout.close()

        procs = [p_cam, p_mfc, p_ff]
        while not stop_flag[0]:
            if any(p.poll() is not None for p in procs):
                break
            time.sleep(0.25)
    finally:
        active = [p for p in (p_ff, p_mfc, p_cam) if p is not None]
        _terminate_procs(active)

    return (
        p_cam.returncode if p_cam and p_cam.returncode is not None else -1,
        p_mfc.returncode if p_mfc and p_mfc.returncode is not None else -1,
        p_ff.returncode if p_ff and p_ff.returncode is not None else -1,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="camera-mfc-publisher.py",
        description="Stream Pixel 6 / 6 Pro internal camera via Exynos MFC H.264 to go2rtc RTSP.",
    )
    p.add_argument("--camera", type=int, default=0, help="Camera ID (0=rear wide, 1=front; default: 0).")
    p.add_argument("--width", type=int, default=1280, help="Frame width (default: 1280).")
    p.add_argument("--height", type=int, default=720, help="Frame height (default: 720).")
    p.add_argument("--fps", type=int, default=15, help="Target FPS 1..60 (default: 15).")
    p.add_argument("--bitrate", type=int, default=2_000_000, help="MFC H.264 target bitrate bps (default: 2000000).")
    p.add_argument("--gop", type=int, default=30, help="MFC H.264 GOP size in frames (default: 30).")
    p.add_argument("--warmup", type=int, default=15, help="Camera 3A warmup frames (default: 15).")
    p.add_argument("--rtsp-url", default=DEFAULT_RTSP_URL, help=f"Destination RTSP publish URL (default: {DEFAULT_RTSP_URL}).")
    p.add_argument("--camera-cli", type=pathlib.Path, default=DEFAULT_CAMERA_CLI)
    p.add_argument("--mfc-cli", type=pathlib.Path, default=DEFAULT_MFC_CLI)
    p.add_argument("--once", action="store_true", help="Run once and exit without retry loop.")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("[camera-mfc-publisher] ERROR: ffmpeg not found in PATH", file=sys.stderr, flush=True)
        return 1

    host, port = parse_rtsp_host_port(args.rtsp_url)
    cam_cmd, mfc_cmd, ff_cmd = build_pipeline_commands(
        camera_cli=args.camera_cli,
        mfc_cli=args.mfc_cli,
        ffmpeg_bin=ffmpeg_bin,
        camera_id=args.camera,
        width=args.width,
        height=args.height,
        fps=args.fps,
        bitrate=args.bitrate,
        gop=args.gop,
        warmup=args.warmup,
        rtsp_url=args.rtsp_url,
    )

    stop_flag = [False]

    def _on_signal(signum: int, _frame: Any) -> None:
        stop_flag[0] = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    backoff = 2.0
    while not stop_flag[0]:
        if not is_tcp_reachable(host, port, timeout=1.0):
            print(
                f"[camera-mfc-publisher] waiting for RTSP server {host}:{port}...",
                file=sys.stderr,
                flush=True,
            )
            for _ in range(10):
                if stop_flag[0]:
                    return 0
                time.sleep(0.2)
            continue

        print(
            f"[camera-mfc-publisher] starting camera={args.camera} "
            f"{args.width}x{args.height}@{args.fps}fps -> MFC H.264 ({args.bitrate} bps) -> {args.rtsp_url}",
            file=sys.stderr,
            flush=True,
        )
        t0 = time.monotonic()
        rcs = run_once(cam_cmd, mfc_cmd, ff_cmd, stop_flag)
        if stop_flag[0]:
            return 0
        ran_for = time.monotonic() - t0
        print(
            f"[camera-mfc-publisher] pipeline exited after {ran_for:.1f}s "
            f"(cam={rcs[0]}, mfc={rcs[1]}, ffmpeg={rcs[2]})",
            file=sys.stderr,
            flush=True,
        )
        if args.once:
            return 0 if all(rc == 0 for rc in rcs) else 1

        backoff = 2.0 if ran_for > 30.0 else min(backoff * 1.5, 15.0)
        sleep_until = time.monotonic() + backoff
        while not stop_flag[0] and time.monotonic() < sleep_until:
            time.sleep(0.2)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
