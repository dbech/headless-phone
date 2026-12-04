#!/usr/bin/env python3
"""Stereo speaker playback and built-in microphone capture CLI for Pixel 6 / 6 Pro AoC ALSA.

Drives `google,aoc-snd-card` (dual Cirrus Logic CS35L41 stereo speaker amplifiers +
3 built-in MEMS microphones via AoC DSP) using MMAP ALSA transfers (`aplay -M` /
`arecord -M`) and exact mixer routes from `/vendor/etc/mixer_paths.xml`.

Always disables speaker amplifiers and unroutes mixer paths on exit so the CS35L41
amps return to low-power hibernate when idle.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import pathlib
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import wave
from typing import Iterator, Sequence


AOC_CARD_TOKENS = ("googleaocsndcar", "aoc-snd-card", "google,aoc-snd-card")
DEFAULT_PLAYBACK_DEV = 1   # EP2 playback (low-latency)
DEFAULT_CAPTURE_DEV = 8    # EP1 capture (audio-record)
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_CHANNELS = 2
MIN_GAIN = 0
MAX_GAIN = 20
MIN_DIG_VOL = 0
MAX_DIG_VOL = 817  # 0 dB full-scale in CS35L41 mixer_paths.xml


def find_aoc_sound_card(asound_cards_path: pathlib.Path = pathlib.Path("/proc/asound/cards")) -> int:
    """Discover the ALSA card index of `google,aoc-snd-card` from `/proc/asound/cards`."""
    if not asound_cards_path.is_file():
        raise RuntimeError(f"{asound_cards_path} not found (ALSA not initialized)")
    text = asound_cards_path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        m = re.match(r"^\s*(\d+)\s+\[([^\]]+)\]:\s*(.*)$", line)
        if not m:
            continue
        idx = int(m.group(1))
        short_name = m.group(2).strip().lower()
        rest = m.group(3).strip().lower()
        if any(tok in short_name or tok in rest for tok in AOC_CARD_TOKENS):
            return idx
    raise RuntimeError(
        "google,aoc-snd-card not found in /proc/asound/cards — "
        "ensure /vendor is mounted and aoc_core, aoc_alsa_dev, haptics_cs40l2x, and snd_soc_cs40l2x are loaded"
    )


def parse_mic_list(raw: str) -> tuple[int, int, int, int]:
    """Parse 1..4 built-in mic IDs (0..3) into the 4-element `BUILDIN MIC ID CAPTURE LIST`."""
    parts = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not parts or len(parts) > 4:
        raise ValueError(f"--mics must specify 1..4 mic IDs (0..3), got {raw!r}")
    ids: list[int] = []
    for tok in parts:
        val = int(tok)
        if not (0 <= val <= 3):
            raise ValueError(f"mic ID must be 0..3, got {val}")
        if val not in ids:
            ids.append(val)
    while len(ids) < 4:
        ids.append(-1)
    return (ids[0], ids[1], ids[2], ids[3])


def build_speaker_enable_controls(
    output: str = "stereo",
    *,
    amp_gain: int = 12,
    digital_volume: int = 760,
    pcm_source: str = "ASP",
) -> list[tuple[str, str]]:
    """Return ordered `(control_name, value)` pairs to enable Pixel 6 / 6 Pro speakers."""
    if output not in ("stereo", "top", "bottom"):
        raise ValueError(f"output must be stereo|top|bottom, got {output!r}")
    if not (MIN_GAIN <= amp_gain <= MAX_GAIN):
        raise ValueError(f"amp_gain must be {MIN_GAIN}..{MAX_GAIN}, got {amp_gain}")
    if not (MIN_DIG_VOL <= digital_volume <= MAX_DIG_VOL):
        raise ValueError(f"digital_volume must be {MIN_DIG_VOL}..{MAX_DIG_VOL}, got {digital_volume}")
    if pcm_source not in ("ASP", "DSP"):
        raise ValueError(f"pcm_source must be ASP|DSP, got {pcm_source!r}")

    en_left = "1" if output in ("stereo", "top") else "0"
    en_right = "1" if output in ("stereo", "bottom") else "0"
    return [
        ("TDM_0_RX Chan", "Four"),
        ("TDM_0_RX Format", "S32_LE"),
        ("PCM Source", pcm_source),
        ("R PCM Source", pcm_source),
        ("AMP PCM Gain", str(amp_gain)),
        ("R AMP PCM Gain", str(amp_gain)),
        ("Digital PCM Volume", str(digital_volume)),
        ("R Digital PCM Volume", str(digital_volume)),
        ("Boost Peak Current Limit", "1.70A"),
        ("R Boost Peak Current Limit", "1.90A"),
        ("Main AMP Enable Switch", en_left),
        ("R Main AMP Enable Switch", en_right),
        ("TDM_0_RX Mixer EP2", "1"),
    ]


def build_speaker_disable_controls() -> list[tuple[str, str]]:
    return [
        ("TDM_0_RX Mixer EP2", "0"),
        ("Main AMP Enable Switch", "0"),
        ("R Main AMP Enable Switch", "0"),
    ]


def build_mic_enable_controls(
    mics: tuple[int, int, int, int] = (0, 1, 2, -1),
    *,
    soft_gain_db: int = 0,
    dc_blocker: bool = True,
) -> list[tuple[str, str]]:
    if not (-60 <= soft_gain_db <= 24):
        raise ValueError(f"soft_gain_db must be -60..24, got {soft_gain_db}")
    return [
        ("EP1 TX Mixer INTERNAL_MIC_TX", "1"),
        ("BUILDIN MIC ID CAPTURE LIST", ",".join(str(x) for x in mics)),
        ("MIC DC Blocker", "1" if dc_blocker else "0"),
        ("MIC Record Soft Gain (dB)", str(soft_gain_db)),
    ]


def build_mic_disable_controls() -> list[tuple[str, str]]:
    return [
        ("EP1 TX Mixer INTERNAL_MIC_TX", "0"),
        ("BUILDIN MIC ID CAPTURE LIST", "-1,-1,-1,-1"),
    ]


def generate_sine_wav(
    path: pathlib.Path,
    *,
    freq_hz: float = 880.0,
    duration_s: float = 0.6,
    amplitude: float = 0.25,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = DEFAULT_CHANNELS,
) -> None:
    if freq_hz <= 0 or freq_hz >= sample_rate / 2:
        raise ValueError(f"frequency {freq_hz} Hz out of range for {sample_rate} Hz sample rate")
    if duration_s <= 0 or duration_s > 60.0:
        raise ValueError(f"duration must be 0 < d <= 60s, got {duration_s}")
    if not (0.0 < amplitude <= 1.0):
        raise ValueError(f"amplitude must be in (0, 1], got {amplitude}")
    nframes = max(1, int(round(sample_rate * duration_s)))
    fade = min(500, max(1, nframes // 10))
    peak = int(round(32767.0 * amplitude))
    buf = bytearray()
    for i in range(nframes):
        env = min(1.0, i / fade, (nframes - 1 - i) / fade)
        val = int(round(peak * env * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)))
        if channels == 2:
            buf += struct.pack("<hh", val, val)
        else:
            buf += struct.pack("<h", val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))


def goertzel_magnitude(samples: Sequence[int], sample_rate: int, target_hz: float) -> float:
    """Compute normalized single-frequency Goertzel spectral magnitude."""
    n = len(samples)
    if n == 0:
        return 0.0
    k = int(0.5 + (n * target_hz) / sample_rate)
    omega = (2.0 * math.pi * k) / n
    coeff = 2.0 * math.cos(omega)
    s0 = s1 = s2 = 0.0
    for x in samples:
        s0 = float(x) + coeff * s1 - s2
        s2, s1 = s1, s0
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return math.sqrt(max(0.0, power)) / n


def analyze_wav_tone(wav_path: pathlib.Path, target_hz: float = 880.0) -> dict[str, float | int]:
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        nf = wf.getnframes()
        raw = wf.readframes(nf)
    if sw != 2:
        raise ValueError(f"expected 16-bit PCM WAV, got sample width {sw}")
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    mono = samples[0::ch] if ch > 1 else samples
    rms = math.sqrt(sum(x * x for x in mono) / max(1, len(mono)))
    peak = max((abs(x) for x in mono), default=0)
    e_target = goertzel_magnitude(mono, sr, target_hz)
    e_low = goertzel_magnitude(mono, sr, max(100.0, target_hz * 0.57))
    e_high = goertzel_magnitude(mono, sr, min(sr * 0.45, target_hz * 1.48))
    noise_floor = max(1e-6, (e_low + e_high) / 2.0)
    return {
        "frames": nf,
        "sample_rate": sr,
        "channels": ch,
        "rms": round(rms, 2),
        "peak": peak,
        "target_hz": target_hz,
        "target_energy": round(e_target, 3),
        "offband_energy": round(noise_floor, 3),
        "snr_ratio": round(e_target / noise_floor, 2),
    }


def _require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"required tool '{name}' not found (install alsa-utils)")
    return found


@contextlib.contextmanager
def _sigterm_as_interrupt() -> Iterator[None]:
    """Ensure SIGTERM unwinds `try/finally` blocks so speaker amps are always muted."""
    def _on_term(_signum: int, _frame) -> None:
        raise KeyboardInterrupt()

    prev = signal.signal(signal.SIGTERM, _on_term)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev)


def apply_mixer_controls(card: int, controls: Sequence[tuple[str, str]], *, best_effort: bool = False) -> None:
    amixer = _require_tool("amixer")
    for name, value in controls:
        try:
            proc = subprocess.run(
                [amixer, "-c", str(card), "cset", f"name={name}", value],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0 and not best_effort:
                raise RuntimeError(f"amixer cset {name!r}={value!r} failed: {proc.stderr.strip()}")
        except Exception:
            if not best_effort:
                raise


def _is_native_wav(path: pathlib.Path) -> bool:
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getsampwidth() == 2 and wf.getframerate() == DEFAULT_SAMPLE_RATE and wf.getnchannels() == 2
    except Exception:
        return False


def play_audio_file(
    path: pathlib.Path,
    *,
    card: int,
    output: str = "stereo",
    amp_gain: int = 12,
    digital_volume: int = 760,
) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"audio file not found: {path}")
    aplay = _require_tool("aplay")
    dev = f"hw:{card},{DEFAULT_PLAYBACK_DEV}"
    enable_ctrls = build_speaker_enable_controls(output, amp_gain=amp_gain, digital_volume=digital_volume)
    with _sigterm_as_interrupt():
        try:
            apply_mixer_controls(card, enable_ctrls)
            if _is_native_wav(path):
                proc = subprocess.run([aplay, "-M", "-D", dev, str(path)], check=False)
                if proc.returncode != 0:
                    raise RuntimeError(f"aplay failed with exit code {proc.returncode}")
            else:
                ffmpeg = shutil.which("ffmpeg")
                if not ffmpeg:
                    raise RuntimeError(
                        f"{path} is not 48 kHz 16-bit stereo WAV and ffmpeg is not installed to resample it"
                    )
                p_ff = subprocess.Popen(
                    [
                        ffmpeg,
                        "-v",
                        "error",
                        "-i",
                        str(path),
                        "-f",
                        "wav",
                        "-acodec",
                        "pcm_s16le",
                        "-ar",
                        str(DEFAULT_SAMPLE_RATE),
                        "-ac",
                        str(DEFAULT_CHANNELS),
                        "pipe:1",
                    ],
                    stdout=subprocess.PIPE,
                )
                try:
                    p_ap = subprocess.run([aplay, "-M", "-D", dev, "-"], stdin=p_ff.stdout, check=False)
                finally:
                    if p_ff.stdout is not None:
                        p_ff.stdout.close()
                    if p_ff.poll() is None:
                        p_ff.terminate()
                    rc_ff = p_ff.wait()
                if rc_ff != 0 or p_ap.returncode != 0:
                    raise RuntimeError(f"audio playback pipeline failed (ffmpeg={rc_ff}, aplay={p_ap.returncode})")
        finally:
            apply_mixer_controls(card, build_speaker_disable_controls(), best_effort=True)


def record_audio_file(
    output_path: pathlib.Path,
    *,
    card: int,
    duration_s: int = 5,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = DEFAULT_CHANNELS,
    mics: tuple[int, int, int, int] = (0, 1, 2, -1),
    soft_gain_db: int = 0,
) -> None:
    if duration_s < 1:
        raise ValueError(f"duration must be >= 1 second, got {duration_s}")
    arecord = _require_tool("arecord")
    dev = f"hw:{card},{DEFAULT_CAPTURE_DEV}"
    enable_ctrls = build_mic_enable_controls(mics, soft_gain_db=soft_gain_db)
    with _sigterm_as_interrupt():
        try:
            apply_mixer_controls(card, enable_ctrls)
            proc = subprocess.run(
                [
                    arecord,
                    "-M",
                    "-D",
                    dev,
                    "-f",
                    "S16_LE",
                    "-r",
                    str(sample_rate),
                    "-c",
                    str(channels),
                    "-d",
                    str(duration_s),
                    str(output_path),
                ],
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"arecord failed with exit code {proc.returncode}")
        finally:
            apply_mixer_controls(card, build_mic_disable_controls(), best_effort=True)


def run_loopback_test(card: int, *, freq_hz: float = 880.0, amp_gain: int = 12) -> dict[str, float | int]:
    aplay = _require_tool("aplay")
    arecord = _require_tool("arecord")
    enable_ctrls = (
        build_speaker_enable_controls("stereo", amp_gain=amp_gain, digital_volume=760)
        + build_mic_enable_controls((0, 1, 2, -1), soft_gain_db=0)
    )
    with tempfile.TemporaryDirectory(prefix="headless-audio-") as td, _sigterm_as_interrupt():
        tone_wav = pathlib.Path(td) / "tone.wav"
        cap_wav = pathlib.Path(td) / "cap.wav"
        generate_sine_wav(tone_wav, freq_hz=freq_hz, duration_s=0.6, amplitude=0.25)
        rec = None
        try:
            apply_mixer_controls(card, enable_ctrls)
            rec = subprocess.Popen(
                [
                    arecord,
                    "-q",
                    "-M",
                    "-D",
                    f"hw:{card},{DEFAULT_CAPTURE_DEV}",
                    "-f",
                    "S16_LE",
                    "-r",
                    str(DEFAULT_SAMPLE_RATE),
                    "-c",
                    str(DEFAULT_CHANNELS),
                    "-d",
                    "1",
                    str(cap_wav),
                ]
            )
            time.sleep(0.15)
            play_rc = subprocess.run(
                [aplay, "-q", "-M", "-D", f"hw:{card},{DEFAULT_PLAYBACK_DEV}", str(tone_wav)],
                check=False,
            ).returncode
            rec_rc = rec.wait(timeout=5)
            if play_rc != 0 or rec_rc != 0:
                raise RuntimeError(f"loopback failed (aplay={play_rc}, arecord={rec_rc})")
        finally:
            if rec is not None and rec.poll() is None:
                try:
                    rec.terminate()
                    rec.wait(timeout=2)
                except Exception:
                    try:
                        rec.kill()
                        rec.wait(timeout=2)
                    except Exception:
                        pass
            apply_mixer_controls(
                card,
                build_speaker_disable_controls() + build_mic_disable_controls(),
                best_effort=True,
            )
        return analyze_wav_tone(cap_wav, target_hz=freq_hz)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="headless-audio.py",
        description="Stereo speaker playback and built-in microphone capture for Pixel 6 / 6 Pro (AoC ALSA).",
    )
    p.add_argument("--card", type=int, default=-1, help="ALSA card index (default: auto-detect google,aoc-snd-card)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_st = sub.add_parser("status", help="Show AoC ALSA sound card status")
    sp_st.add_argument("--json", action="store_true")

    sp_pl = sub.add_parser("play", help="Play WAV or media file through Pixel stereo speakers")
    sp_pl.add_argument("file", type=pathlib.Path)
    sp_pl.add_argument("--output", choices=("stereo", "top", "bottom"), default="stereo")
    sp_pl.add_argument("--gain", type=int, default=12, help="CS35L41 AMP PCM Gain (0..20, default: 12)")
    sp_pl.add_argument("--volume", type=int, default=760, help="Digital PCM Volume (0..817, default: 760)")

    sp_tn = sub.add_parser("tone", help="Play a synthesized sine tone on the speakers")
    sp_tn.add_argument("--freq", type=float, default=880.0, help="Tone frequency in Hz (default: 880)")
    sp_tn.add_argument("--duration", type=float, default=0.5, help="Duration in seconds (default: 0.5)")
    sp_tn.add_argument("--amplitude", type=float, default=0.25, help="Amplitude 0..1 (default: 0.25)")
    sp_tn.add_argument("--output", choices=("stereo", "top", "bottom"), default="stereo")
    sp_tn.add_argument("--gain", type=int, default=12)
    sp_tn.add_argument("--volume", type=int, default=760)

    sp_rc = sub.add_parser("record", help="Record WAV audio from built-in MEMS microphones")
    sp_rc.add_argument("-o", "--output", type=pathlib.Path, required=True)
    sp_rc.add_argument("--duration", type=int, default=5, help="Duration in seconds (default: 5)")
    sp_rc.add_argument("--rate", type=int, default=DEFAULT_SAMPLE_RATE)
    sp_rc.add_argument("--channels", type=int, default=DEFAULT_CHANNELS, choices=(1, 2))
    sp_rc.add_argument("--mics", default="0,1,2", help="Comma-separated mic IDs 0..3 (default: 0,1,2)")
    sp_rc.add_argument("--gain-db", type=int, default=0, help="Soft gain in dB (-60..24, default: 0)")

    sp_lb = sub.add_parser("loopback-test", help="Play a brief tone and verify acoustic pickup on built-in mics")
    sp_lb.add_argument("--freq", type=float, default=880.0)
    sp_lb.add_argument("--gain", type=int, default=12)
    sp_lb.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        card = args.card if args.card >= 0 else find_aoc_sound_card()
        if args.cmd == "status":
            pcm_lines = pathlib.Path("/proc/asound/pcm").read_text(encoding="utf-8", errors="replace").splitlines()
            info = {
                "card": card,
                "playback_device": f"hw:{card},{DEFAULT_PLAYBACK_DEV}",
                "capture_device": f"hw:{card},{DEFAULT_CAPTURE_DEV}",
                "pcm_streams": len([ln for ln in pcm_lines if ln.startswith(f"{card:02d}-")]),
            }
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                print(
                    f"[headless-audio] card={card} playback={info['playback_device']} "
                    f"capture={info['capture_device']} streams={info['pcm_streams']}"
                )
            return 0

        if args.cmd == "play":
            play_audio_file(args.file, card=card, output=args.output, amp_gain=args.gain, digital_volume=args.volume)
            return 0

        if args.cmd == "tone":
            with tempfile.TemporaryDirectory(prefix="headless-audio-") as td:
                wav_p = pathlib.Path(td) / "tone.wav"
                generate_sine_wav(wav_p, freq_hz=args.freq, duration_s=args.duration, amplitude=args.amplitude)
                play_audio_file(wav_p, card=card, output=args.output, amp_gain=args.gain, digital_volume=args.volume)
            return 0

        if args.cmd == "record":
            mics = parse_mic_list(args.mics)
            record_audio_file(
                args.output,
                card=card,
                duration_s=args.duration,
                sample_rate=args.rate,
                channels=args.channels,
                mics=mics,
                soft_gain_db=args.gain_db,
            )
            print(f"[headless-audio] recorded {args.duration}s -> {args.output}")
            return 0

        if args.cmd == "loopback-test":
            res = run_loopback_test(card, freq_hz=args.freq, amp_gain=args.gain)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"[headless-audio] loopback {res['target_hz']:.0f}Hz: "
                    f"RMS={res['rms']} peak={res['peak']} "
                    f"E(target)={res['target_energy']} E(offband)={res['offband_energy']} "
                    f"SNR={res['snr_ratio']}x"
                )
            return 0 if float(res["snr_ratio"]) >= 3.0 else 1
    except Exception as exc:
        print(f"[headless-audio] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
