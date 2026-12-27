#!/usr/bin/env python3
"""Supervises Pixel internal camera(s) -> hardware H.264 (Exynos MFC / WAVE6 VPU) -> RTSP publish.

Pipes live NV12 frames from 1 or 2 concurrent internal phone cameras via a single
`camera-ctl` CameraProvider process into dedicated hardware H.264 encoders
(`mfc-encode` on GS101 Samsung Exynos MFC `/dev/video7` or Tensor G5 Chips&Media
WAVE6 VPU `/dev/vpu`), then remuxes (`-c:v copy`, zero CPU re-encoding) via
`ffmpeg` into Frigate's built-in `go2rtc` RTSP server (`rtsp://127.0.0.1:8554/<stream>`).

Examples:
  # Dual rear lenses (Ultrawide 0.3 + Telephoto 0.4 on Pixel 6 Pro):
  camera-mfc-publisher.py \\
    --stream 0.3=rtsp://127.0.0.1:8554/pixel_ultrawide \\
    --stream 0.4=rtsp://127.0.0.1:8554/pixel_telephoto

  # Rear + Front simultaneously:
  camera-mfc-publisher.py \\
    --stream 0=rtsp://127.0.0.1:8554/pixel_rear \\
    --stream 1=rtsp://127.0.0.1:8554/pixel_front

  # Single camera (legacy shorthand):
  camera-mfc-publisher.py --camera 1 --rtsp-url rtsp://127.0.0.1:8554/pixel_front

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import math
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
from typing import Any


def _resolve_cli(name: str) -> pathlib.Path:
    for cand in (pathlib.Path("/usr/bin") / name, pathlib.Path("/usr/local/bin") / name):
        if cand.is_file():
            return cand
    found = shutil.which(name)
    return pathlib.Path(found) if found else pathlib.Path("/usr/bin") / name


DEFAULT_CAMERA_CLI = _resolve_cli("camera-ctl")
DEFAULT_MFC_CLI = _resolve_cli("mfc-encode")
DEFAULT_RTSP_URL = "rtsp://127.0.0.1:8554/pixel_cam"
MAX_CONCURRENT_STREAMS = 2
_CAM_SPEC_RE = re.compile(r"^(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?$")


def parse_rtsp_host_port(rtsp_url: str) -> tuple[str, int]:
    """Validate an rtsp:// URL and extract (host, port)."""
    parsed = urllib.parse.urlparse(rtsp_url)
    if parsed.scheme != "rtsp" or not parsed.hostname:
        raise ValueError(f"invalid RTSP URL (expected rtsp://host:port/stream): {rtsp_url!r}")
    port = parsed.port if parsed.port is not None else 554
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid RTSP port {port}")
    return parsed.hostname, port


def parse_camera_spec(raw: str | int) -> tuple[int, int | None, str]:
    """Parse camera spec '<logical>' or '<logical>.<physical>'."""
    text = str(raw).strip()
    m = _CAM_SPEC_RE.match(text)
    if not m:
        raise ValueError(f"invalid camera spec {raw!r} (expected N or N.P, e.g. '0', '1', '0.3', '0.4')")
    logical = int(m.group(1))
    phys = int(m.group(2)) if m.group(2) is not None else None
    if logical > 0xFFFFFFFF or (phys is not None and phys > 0xFFFFFFFF):
        raise ValueError(f"camera ID out of range in {raw!r}")
    canon = f"{logical}.{phys}" if phys is not None else str(logical)
    return logical, phys, canon


def parse_stream_target(raw: str) -> tuple[str, str]:
    """Parse '<camera_spec>=<rtsp_url>' (e.g. '0.3=rtsp://127.0.0.1:8554/pixel_ultrawide')."""
    if "=" not in raw:
        raise ValueError(
            f"invalid --stream value {raw!r} (expected '<spec>=<rtsp_url>', "
            f"e.g. '0.3=rtsp://127.0.0.1:8554/pixel_ultrawide')"
        )
    spec_raw, url = raw.split("=", 1)
    _, _, canon = parse_camera_spec(spec_raw)
    url = url.strip()
    parse_rtsp_host_port(url)
    return canon, url


def validate_stream_targets(targets: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Validate 1..2 concurrent stream targets against Pixel ISP topology rules (GS101 / Tensor G5)."""
    if not targets:
        raise ValueError("at least one stream target is required")
    if len(targets) > MAX_CONCURRENT_STREAMS:
        raise ValueError(
            f"at most {MAX_CONCURRENT_STREAMS} concurrent streams are supported on Pixel ISP (GS101 / Tensor G5) "
            f"(got {len(targets)})"
        )
    parsed = [(parse_camera_spec(spec), url) for spec, url in targets]
    canons = [p[0][2] for p in parsed]
    urls = [p[1] for p in parsed]
    if len(set(canons)) != len(canons):
        raise ValueError(f"duplicate camera spec in stream targets: {canons}")
    if len(set(urls)) != len(urls):
        raise ValueError(f"duplicate RTSP destination URL in stream targets: {urls}")
    for url in urls:
        parse_rtsp_host_port(url)

    if len(parsed) == 2:
        (l0, p0, c0), (l1, p1, c1) = parsed[0][0], parsed[1][0]
        if l0 == l1:
            if p0 is None or p1 is None:
                raise ValueError(
                    f"concurrent streams on logical camera {l0} require physical sub-IDs "
                    f"(e.g. '{l0}.3' and '{l0}.4'), got {c0!r} and {c1!r}"
                )
        elif p0 is not None or p1 is not None:
            raise ValueError(
                f"concurrent streams across different logical cameras ({l0} and {l1}) cannot "
                f"use physical sub-IDs (use '{l0}' and '{l1}'), got {c0!r} and {c1!r}"
            )
    return [(p[0][2], p[1]) for p in parsed]


def _validate_video_params(width: int, height: int, fps: int, bitrate: int, gop: int) -> None:
    if width < 160 or height < 120 or (width % 2) != 0 or (height % 2) != 0:
        raise ValueError(f"invalid even dimensions: {width}x{height}")
    if not (1 <= fps <= 60):
        raise ValueError(f"fps must be 1..60, got {fps}")
    if bitrate <= 0 or gop <= 0:
        raise ValueError(f"bitrate ({bitrate}) and gop ({gop}) must be positive")


def _build_encode_publish_pair(
    *,
    mfc_cli: pathlib.Path,
    ffmpeg_bin: str,
    width: int,
    height: int,
    fps: int,
    bitrate: int,
    gop: int,
    rtsp_url: str,
) -> tuple[list[str], list[str]]:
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
    return mfc_cmd, ff_cmd


def _parse_single_focus_diopter(raw: str) -> float:
    """Parse a single non-negative diopter value via Decimal to prevent underflow to 0."""
    text = raw.strip()
    if not text or "_" in text:
        raise ValueError(f"invalid focus_distance: {raw!r}")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"invalid focus_distance: {raw!r}") from exc
    if not dec.is_finite() or dec < 0 or dec > Decimal("15"):
        raise ValueError(f"focus_distance must be 0 or 0.000001..15.0 diopters, got {raw!r}")
    if dec.is_zero():
        return 0.0
    if dec < Decimal("1e-6"):
        raise ValueError(
            f"positive focus_distance must be >= 0.000001 diopters (use 0 for infinity), got {raw!r}"
        )
    return float(dec)


def _format_focus_diopter(val: float) -> str:
    if val == 0.0:
        return "0"
    return f"{val:.6f}".rstrip("0").rstrip(".")


def _parse_focus_distance_value(raw: str) -> tuple[str, float | list[tuple[str, float | None]]]:
    """Parse scalar diopter, 'auto', or per-camera 'SPEC=D|auto,...' mapping."""
    text = raw.strip()
    if not text:
        raise ValueError(f"invalid focus_distance: {raw!r}")
    if "=" not in text and "," not in text:
        if text.lower() == "auto":
            return ("auto", [])
        return ("scalar", _parse_single_focus_diopter(text))

    entries: list[tuple[str, float | None]] = []
    seen_specs: set[str] = set()
    parts = text.split(",")
    if len(parts) > MAX_CONCURRENT_STREAMS:
        raise ValueError(
            f"at most {MAX_CONCURRENT_STREAMS} per-camera focus entries supported, got {raw!r}"
        )
    for part in parts:
        item = part.strip()
        if not item or "=" not in item:
            raise ValueError(
                f"invalid per-camera focus entry {part!r} in {raw!r} (expected SPEC=D|auto, e.g. '0.4=0.5,0.2=auto')"
            )
        cam_raw, val_raw = item.split("=", 1)
        if "=" in val_raw:
            raise ValueError(f"invalid per-camera focus entry {part!r} in {raw!r}")
        _, _, canon_spec = parse_camera_spec(cam_raw)
        if canon_spec in seen_specs:
            raise ValueError(f"duplicate camera spec {canon_spec!r} in focus_distance {raw!r}")
        seen_specs.add(canon_spec)
        val_text = val_raw.strip()
        if not val_text:
            raise ValueError(f"missing focus value for camera {canon_spec!r} in {raw!r}")
        if val_text.lower() == "auto":
            entries.append((canon_spec, None))
        else:
            entries.append((canon_spec, _parse_single_focus_diopter(val_text)))
    return ("map", entries)


def _format_focus_map(entries: list[tuple[str, float | None]]) -> str:
    return ",".join(
        f"{spec}=auto" if val is None else f"{spec}={_format_focus_diopter(val)}"
        for spec, val in entries
    )


def parse_focus_distance(raw: str) -> float | str:
    """Parse CLI --focus-distance: scalar diopter (float), 'auto', or canonical 'SPEC=D|auto,...'."""
    try:
        kind, payload = _parse_focus_distance_value(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if kind == "scalar":
        assert isinstance(payload, float)
        return payload
    if kind == "auto":
        return "auto"
    assert isinstance(payload, list)
    return _format_focus_map(payload)


def _validate_exposure_focus_params(
    *,
    night_mode: str = "off",
    max_exposure_ms: int = 200,
    max_iso: int = 4800,
    night_target_luma: int = 75,
    ev_comp: int = 0,
    focus_distance: float | str | None = None,
    camera_specs: list[str] | None = None,
) -> list[str]:
    if night_mode not in ("off", "auto", "on"):
        raise ValueError(f"night_mode must be off, auto, or on, got {night_mode!r}")
    if not (33 <= max_exposure_ms <= 500):
        raise ValueError(f"max_exposure_ms must be 33..500, got {max_exposure_ms}")
    if not (400 <= max_iso <= 10000):
        raise ValueError(f"max_iso must be 400..10000, got {max_iso}")
    if not (20 <= night_target_luma <= 180):
        raise ValueError(f"night_target_luma must be 20..180, got {night_target_luma}")
    if not (-24 <= ev_comp <= 24):
        raise ValueError(f"ev_comp must be -24..24, got {ev_comp}")

    fd_arg: str | None = None
    if focus_distance is not None:
        if isinstance(focus_distance, bool):
            raise ValueError(f"invalid focus_distance: {focus_distance!r}")
        if isinstance(focus_distance, (int, float)):
            fval = float(focus_distance)
            if not math.isfinite(fval) or not (0.0 <= fval <= 15.0):
                raise ValueError(f"focus_distance must be finite 0.0..15.0 diopters, got {focus_distance}")
            if 0.0 < fval < 1e-6:
                raise ValueError(
                    f"positive focus_distance must be >= 0.000001 diopters (use 0 for infinity), got {focus_distance}"
                )
            fd_arg = _format_focus_diopter(fval)
        elif isinstance(focus_distance, str):
            kind, payload = _parse_focus_distance_value(focus_distance)
            if kind == "scalar":
                assert isinstance(payload, float)
                fd_arg = _format_focus_diopter(payload)
            elif kind == "auto":
                fd_arg = None
            else:
                assert isinstance(payload, list)
                if camera_specs is not None:
                    active = {parse_camera_spec(sp)[2] for sp in camera_specs}
                    for spec, _ in payload:
                        if spec not in active:
                            raise ValueError(
                                f"focus_distance target {spec!r} does not match active camera stream(s): {sorted(active)}"
                            )
                fd_arg = _format_focus_map(payload)
        else:
            raise ValueError(f"invalid focus_distance type: {type(focus_distance).__name__}")

    extra: list[str] = []
    if night_mode != "off":
        extra.extend(["--night-mode", night_mode])
        if max_exposure_ms != 200:
            extra.extend(["--max-exposure-ms", str(max_exposure_ms)])
        if max_iso != 4800:
            extra.extend(["--max-iso", str(max_iso)])
        if night_target_luma != 75:
            extra.extend(["--night-target-luma", str(night_target_luma)])
    if ev_comp != 0:
        extra.extend(["--ev-comp", str(ev_comp)])
    if fd_arg is not None:
        extra.extend(["--focus-distance", fd_arg])
    return extra


def build_pipeline_commands(
    *,
    camera_cli: pathlib.Path,
    mfc_cli: pathlib.Path,
    ffmpeg_bin: str,
    camera_id: int | str,
    width: int,
    height: int,
    fps: int,
    bitrate: int,
    gop: int,
    warmup: int,
    rtsp_url: str,
    night_mode: str = "off",
    max_exposure_ms: int = 200,
    max_iso: int = 4800,
    night_target_luma: int = 75,
    ev_comp: int = 0,
    focus_distance: float | str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Build exact argv lists for single-camera capture, MFC H.264 encode, and ffmpeg RTSP publish."""
    _validate_video_params(width, height, fps, bitrate, gop)
    _, _, cam_spec = parse_camera_spec(camera_id)
    parse_rtsp_host_port(rtsp_url)
    extra_cam_args = _validate_exposure_focus_params(
        night_mode=night_mode,
        max_exposure_ms=max_exposure_ms,
        max_iso=max_iso,
        night_target_luma=night_target_luma,
        ev_comp=ev_comp,
        focus_distance=focus_distance,
        camera_specs=[cam_spec],
    )

    cam_cmd = [
        sys.executable,
        str(camera_cli),
        "stream",
        "--camera", cam_spec,
        "--width", str(width),
        "--height", str(height),
        "--fps", str(fps),
        "--warmup", str(warmup),
        "--frames", "0",
        *extra_cam_args,
    ]
    mfc_cmd, ff_cmd = _build_encode_publish_pair(
        mfc_cli=mfc_cli,
        ffmpeg_bin=ffmpeg_bin,
        width=width,
        height=height,
        fps=fps,
        bitrate=bitrate,
        gop=gop,
        rtsp_url=rtsp_url,
    )
    return cam_cmd, mfc_cmd, ff_cmd


def build_multi_pipeline_commands(
    *,
    camera_cli: pathlib.Path,
    mfc_cli: pathlib.Path,
    ffmpeg_bin: str,
    streams_with_fds: list[tuple[str, int, str]],
    width: int,
    height: int,
    fps: int,
    bitrate: int,
    gop: int,
    warmup: int,
    night_mode: str = "off",
    max_exposure_ms: int = 200,
    max_iso: int = 4800,
    night_target_luma: int = 75,
    ev_comp: int = 0,
    focus_distance: float | str | None = None,
) -> tuple[list[str], list[tuple[list[str], list[str]]]]:
    """Build argv lists for one multi-stream camera process plus per-stream (MFC, ffmpeg) pairs."""
    _validate_video_params(width, height, fps, bitrate, gop)
    validated = validate_stream_targets([(spec, url) for spec, _, url in streams_with_fds])
    extra_cam_args = _validate_exposure_focus_params(
        night_mode=night_mode,
        max_exposure_ms=max_exposure_ms,
        max_iso=max_iso,
        night_target_luma=night_target_luma,
        ev_comp=ev_comp,
        focus_distance=focus_distance,
        camera_specs=[spec for spec, _ in validated],
    )
    fds = [fd for _, fd, _ in streams_with_fds]
    if len(set(fds)) != len(fds) or any(fd < 3 for fd in fds):
        raise ValueError(f"invalid or duplicate pipe fds: {fds}")

    cam_cmd = [sys.executable, str(camera_cli), "stream-multi"]
    pairs: list[tuple[list[str], list[str]]] = []
    for (spec, url), fd in zip(validated, fds):
        cam_cmd.extend(["--stream", f"{spec}:{fd}"])
        pairs.append(
            _build_encode_publish_pair(
                mfc_cli=mfc_cli,
                ffmpeg_bin=ffmpeg_bin,
                width=width,
                height=height,
                fps=fps,
                bitrate=bitrate,
                gop=gop,
                rtsp_url=url,
            )
        )
    cam_cmd.extend(
        [
            "--width", str(width),
            "--height", str(height),
            "--fps", str(fps),
            "--warmup", str(warmup),
            "--frames", "0",
            *extra_cam_args,
        ]
    )
    return cam_cmd, pairs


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
    """Launch all 3 stages for a single camera and monitor until any stage exits or stop_flag is set."""
    p_cam: subprocess.Popen[bytes] | None = None
    p_mfc: subprocess.Popen[bytes] | None = None
    p_ff: subprocess.Popen[bytes] | None = None
    try:
        p_cam = subprocess.Popen(cam_cmd, stdout=subprocess.PIPE, stderr=None)
        assert p_cam.stdout is not None
        p_mfc = subprocess.Popen(mfc_cmd, stdin=p_cam.stdout, stdout=subprocess.PIPE, stderr=None)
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


def run_once_multi(
    *,
    camera_cli: pathlib.Path,
    mfc_cli: pathlib.Path,
    ffmpeg_bin: str,
    targets: list[tuple[str, str]],
    width: int,
    height: int,
    fps: int,
    bitrate: int,
    gop: int,
    warmup: int,
    stop_flag: list[bool],
    night_mode: str = "off",
    max_exposure_ms: int = 200,
    max_iso: int = 4800,
    night_target_luma: int = 75,
    ev_comp: int = 0,
    focus_distance: float | str | None = None,
) -> list[int]:
    """Launch one multi-stream camera process feeding per-stream MFC + ffmpeg pipelines."""
    if len(targets) == 1:
        spec, url = targets[0]
        cam_cmd, mfc_cmd, ff_cmd = build_pipeline_commands(
            camera_cli=camera_cli,
            mfc_cli=mfc_cli,
            ffmpeg_bin=ffmpeg_bin,
            camera_id=spec,
            width=width,
            height=height,
            fps=fps,
            bitrate=bitrate,
            gop=gop,
            warmup=warmup,
            rtsp_url=url,
            night_mode=night_mode,
            max_exposure_ms=max_exposure_ms,
            max_iso=max_iso,
            night_target_luma=night_target_luma,
            ev_comp=ev_comp,
            focus_distance=focus_distance,
        )
        return list(run_once(cam_cmd, mfc_cmd, ff_cmd, stop_flag))

    open_fds: set[int] = set()
    read_fds: list[int] = []
    write_fds: list[int] = []
    p_cam: subprocess.Popen[bytes] | None = None
    mfc_procs: list[subprocess.Popen[bytes]] = []
    ff_procs: list[subprocess.Popen[bytes]] = []

    def _close_fd(fd: int) -> None:
        if fd in open_fds:
            open_fds.discard(fd)
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        streams_with_fds: list[tuple[str, int, str]] = []
        for spec, url in targets:
            r_fd, w_fd = os.pipe()
            open_fds.add(r_fd)
            open_fds.add(w_fd)
            os.set_inheritable(w_fd, True)
            read_fds.append(r_fd)
            write_fds.append(w_fd)
            streams_with_fds.append((spec, w_fd, url))

        cam_cmd, pairs = build_multi_pipeline_commands(
            camera_cli=camera_cli,
            mfc_cli=mfc_cli,
            ffmpeg_bin=ffmpeg_bin,
            streams_with_fds=streams_with_fds,
            width=width,
            height=height,
            fps=fps,
            bitrate=bitrate,
            gop=gop,
            warmup=warmup,
            night_mode=night_mode,
            max_exposure_ms=max_exposure_ms,
            max_iso=max_iso,
            night_target_luma=night_target_luma,
            ev_comp=ev_comp,
            focus_distance=focus_distance,
        )

        p_cam = subprocess.Popen(
            cam_cmd,
            stdout=subprocess.DEVNULL,
            stderr=None,
            pass_fds=tuple(write_fds),
        )
        for w_fd in write_fds:
            _close_fd(w_fd)

        for r_fd, (mfc_cmd, ff_cmd) in zip(read_fds, pairs):
            p_mfc = subprocess.Popen(mfc_cmd, stdin=r_fd, stdout=subprocess.PIPE, stderr=None)
            mfc_procs.append(p_mfc)
            _close_fd(r_fd)
            assert p_mfc.stdout is not None
            p_ff = subprocess.Popen(ff_cmd, stdin=p_mfc.stdout, stdout=subprocess.DEVNULL, stderr=None)
            ff_procs.append(p_ff)
            p_mfc.stdout.close()

        all_procs: list[subprocess.Popen[Any]] = [p_cam, *mfc_procs, *ff_procs]
        while not stop_flag[0]:
            if any(p.poll() is not None for p in all_procs):
                break
            time.sleep(0.25)
    finally:
        for fd in list(open_fds):
            _close_fd(fd)
        active: list[subprocess.Popen[Any]] = [*ff_procs, *mfc_procs]
        if p_cam is not None:
            active.append(p_cam)
        _terminate_procs(active)

    out_rcs: list[int] = [p_cam.returncode if p_cam and p_cam.returncode is not None else -1]
    for p in mfc_procs:
        out_rcs.append(p.returncode if p.returncode is not None else -1)
    for p in ff_procs:
        out_rcs.append(p.returncode if p.returncode is not None else -1)
    return out_rcs


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="camera-mfc-publisher.py",
        description="Stream 1 or 2 Pixel GS101 internal cameras via Exynos MFC hardware H.264 to go2rtc RTSP.",
    )
    p.add_argument(
        "--stream",
        action="append",
        default=[],
        help="Repeatable '<spec>=<rtsp_url>' (1-2 streams, e.g. '0.3=rtsp://127.0.0.1:8554/pixel_ultrawide').",
    )
    p.add_argument(
        "--camera",
        default=None,
        help="Single-camera shorthand spec N or N.P (used with --rtsp-url when --stream is omitted).",
    )
    p.add_argument("--width", type=int, default=1600, help="Frame width (default: 1600).")
    p.add_argument("--height", type=int, default=1200, help="Frame height (default: 1200).")
    p.add_argument("--fps", type=int, default=10, help="Target FPS 1..60 (default: 10).")
    p.add_argument(
        "--bitrate",
        type=int,
        default=3_000_000,
        help="Exynos MFC hardware H.264 target bitrate bps per stream (default: 3000000).",
    )
    p.add_argument(
        "--gop",
        type=int,
        default=None,
        help="Exynos MFC hardware H.264 GOP size in frames (default: 2 * fps, i.e. 20 at 10 fps).",
    )
    p.add_argument("--warmup", type=int, default=15, help="Camera 3A warmup frames (default: 15).")
    p.add_argument(
        "--night-mode",
        choices=("off", "auto", "on"),
        default="off",
        help="Color night-vision slow-shutter AE: off, auto (day/night switch), or on.",
    )
    p.add_argument("--max-exposure-ms", type=int, default=200, help="Night mode max shutter ms 33..500 (default: 200).")
    p.add_argument("--max-iso", type=int, default=4800, help="Night mode max sensor ISO 400..10000 (default: 4800).")
    p.add_argument("--night-target-luma", type=int, default=75, help="Night mode target mean luma 20..180 (default: 75).")
    p.add_argument("--ev-comp", type=int, default=0, help="HAL AE bias in 1/6 EV steps -24..24 (default: 0).")
    p.add_argument(
        "--focus-distance",
        type=parse_focus_distance,
        default=None,
        help="Manual focus in diopters (0 or 0.000001..15.0), 'auto', or per-camera 'SPEC=D|auto,...' (e.g. '0.4=0.5,0.2=auto').",
    )
    p.add_argument("--rtsp-url", default=DEFAULT_RTSP_URL, help=f"Destination RTSP URL for --camera mode (default: {DEFAULT_RTSP_URL}).")
    p.add_argument("--camera-cli", type=pathlib.Path, default=DEFAULT_CAMERA_CLI)
    p.add_argument("--mfc-cli", type=pathlib.Path, default=DEFAULT_MFC_CLI)
    p.add_argument("--once", action="store_true", help="Run once and exit without retry loop.")
    return p


def resolve_cli_targets(args: argparse.Namespace) -> list[tuple[str, str]]:
    if args.stream and args.camera is not None:
        raise ValueError("cannot combine --stream with --camera")
    if args.stream:
        raw_targets = [parse_stream_target(item) for item in args.stream]
    else:
        cam = "0" if args.camera is None else str(args.camera)
        _, _, canon = parse_camera_spec(cam)
        parse_rtsp_host_port(args.rtsp_url)
        raw_targets = [(canon, args.rtsp_url)]
    return validate_stream_targets(raw_targets)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.gop is None:
        args.gop = args.fps * 2

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("[camera-mfc-publisher] ERROR: ffmpeg not found in PATH", file=sys.stderr, flush=True)
        return 1

    try:
        _validate_video_params(args.width, args.height, args.fps, args.bitrate, args.gop)
        targets = resolve_cli_targets(args)
        _validate_exposure_focus_params(
            night_mode=args.night_mode,
            max_exposure_ms=args.max_exposure_ms,
            max_iso=args.max_iso,
            night_target_luma=args.night_target_luma,
            ev_comp=args.ev_comp,
            focus_distance=args.focus_distance,
            camera_specs=[spec for spec, _ in targets],
        )
    except ValueError as exc:
        print(f"[camera-mfc-publisher] ERROR: {exc}", file=sys.stderr, flush=True)
        return 2

    endpoints = sorted({parse_rtsp_host_port(url) for _, url in targets})
    stop_flag = [False]

    def _on_signal(signum: int, _frame: Any) -> None:
        stop_flag[0] = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    backoff = 2.0
    while not stop_flag[0]:
        unreachable = [(h, p) for h, p in endpoints if not is_tcp_reachable(h, p, timeout=1.0)]
        if unreachable:
            h, p = unreachable[0]
            print(
                f"[camera-mfc-publisher] waiting for RTSP server {h}:{p}...",
                file=sys.stderr,
                flush=True,
            )
            for _ in range(10):
                if stop_flag[0]:
                    return 0
                time.sleep(0.2)
            continue

        desc = ", ".join(f"{spec}->{url}" for spec, url in targets)
        print(
            f"[camera-mfc-publisher] starting {len(targets)} stream(s) ({desc}) "
            f"{args.width}x{args.height}@{args.fps}fps -> MFC H.264 ({args.bitrate} bps/stream)",
            file=sys.stderr,
            flush=True,
        )
        t0 = time.monotonic()
        rcs = run_once_multi(
            camera_cli=args.camera_cli,
            mfc_cli=args.mfc_cli,
            ffmpeg_bin=ffmpeg_bin,
            targets=targets,
            width=args.width,
            height=args.height,
            fps=args.fps,
            bitrate=args.bitrate,
            gop=args.gop,
            warmup=args.warmup,
            stop_flag=stop_flag,
            night_mode=args.night_mode,
            max_exposure_ms=args.max_exposure_ms,
            max_iso=args.max_iso,
            night_target_luma=args.night_target_luma,
            ev_comp=args.ev_comp,
            focus_distance=args.focus_distance,
        )
        if stop_flag[0]:
            return 0
        ran_for = time.monotonic() - t0
        print(
            f"[camera-mfc-publisher] pipeline exited after {ran_for:.1f}s (rcs={rcs})",
            file=sys.stderr,
            flush=True,
        )
        if rcs and rcs[0] == 2:
            print(
                "[camera-mfc-publisher] ERROR: camera CLI rejected configuration (exit code 2); not retrying",
                file=sys.stderr,
                flush=True,
            )
            return 2
        if args.once:
            return 0 if all(rc == 0 for rc in rcs) else 1

        backoff = 2.0 if ran_for > 30.0 else min(backoff * 1.5, 15.0)
        sleep_until = time.monotonic() + backoff
        while not stop_flag[0] and time.monotonic() < sleep_until:
            time.sleep(0.2)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
