#!/usr/bin/env python3
"""Unit tests for audio-ctl and haptics-ctl (cross-platform, no hardware required)."""

from __future__ import annotations

import contextlib
import ctypes
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import struct
import tempfile
import unittest
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
AUDIO_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "audio-ctl"
HAPTICS_PATH = REPO_ROOT / "rootfs" / "overlay" / "usr" / "local" / "bin" / "haptics-ctl"


def _load(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


aud_mod = _load("headless_audio", AUDIO_PATH)
hap_mod = _load("headless_haptics", HAPTICS_PATH)


class TestHeadlessAudio(unittest.TestCase):
    def test_find_aoc_sound_card(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cards = pathlib.Path(td) / "cards"
            cards.write_text(
                " 0 [USB            ]: USB-Audio - USB DAC\n"
                " 1 [googleaocsndcar]: aoc-snd-card - google,aoc-snd-card\n"
                "                      google,aoc-snd-card\n",
                encoding="utf-8",
            )
            self.assertEqual(aud_mod.find_aoc_sound_card(cards), 1)
            cards.write_text("--- no soundcards ---\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                aud_mod.find_aoc_sound_card(cards)

    def test_mixer_control_builders_and_mic_list(self) -> None:
        self.assertEqual(aud_mod.parse_mic_list("0,1,2"), (0, 1, 2, -1))
        self.assertEqual(aud_mod.parse_mic_list("2"), (2, -1, -1, -1))
        with self.assertRaises(ValueError):
            aud_mod.parse_mic_list("4")

        st = dict(aud_mod.build_speaker_enable_controls("stereo", amp_gain=12, digital_volume=760))
        self.assertEqual(st["Main AMP Enable Switch"], "1")
        self.assertEqual(st["R Main AMP Enable Switch"], "1")
        self.assertEqual(st["TDM_0_RX Mixer EP2"], "1")

        top = dict(aud_mod.build_speaker_enable_controls("top"))
        self.assertEqual((top["Main AMP Enable Switch"], top["R Main AMP Enable Switch"]), ("1", "0"))
        bot = dict(aud_mod.build_speaker_enable_controls("bottom"))
        self.assertEqual((bot["Main AMP Enable Switch"], bot["R Main AMP Enable Switch"]), ("0", "1"))

        with self.assertRaises(ValueError):
            aud_mod.build_speaker_enable_controls("stereo", amp_gain=25)

    def test_sine_wav_and_goertzel_analysis(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wav = pathlib.Path(td) / "sine.wav"
            aud_mod.generate_sine_wav(wav, freq_hz=880.0, duration_s=0.25, amplitude=0.5)
            res = aud_mod.analyze_wav_tone(wav, target_hz=880.0)
            self.assertEqual(res["sample_rate"], 48000)
            self.assertEqual(res["channels"], 2)
            self.assertGreater(float(res["snr_ratio"]), 50.0)
            self.assertGreater(float(res["rms"]), 5000.0)

    def test_detect_audio_card_aoc_and_qcom_audioreach(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cards = pathlib.Path(td) / "cards"
            # Sony Xperia 1 IV (pdx223 SM8450 AudioReach)
            cards.write_text(
                " 0 [SonyXperia1IV  ]: sm8450 - Sony-Xperia-1-IV\n"
                "                      Sony-Xperia-1-IV\n",
                encoding="utf-8",
            )
            self.assertEqual(aud_mod.detect_audio_card(cards), (0, "qcom-audioreach"))
            self.assertEqual(aud_mod.detect_audio_card(cards, requested_card=0), (0, "qcom-audioreach"))
            self.assertEqual(aud_mod.backend_pcm_devices(0, "qcom-audioreach"), ("hw:0,0", "hw:0,2"))

            # Pixel 6 / 6 Pro (AoC ALSA)
            cards.write_text(
                " 0 [USB            ]: USB-Audio - USB DAC\n"
                " 1 [googleaocsndcar]: aoc-snd-card - google,aoc-snd-card\n",
                encoding="utf-8",
            )
            self.assertEqual(aud_mod.detect_audio_card(cards), (1, "aoc"))
            self.assertEqual(aud_mod.detect_audio_card(cards, requested_card=1), (1, "aoc"))
            self.assertEqual(aud_mod.backend_pcm_devices(1, "aoc"), ("hw:1,1", "hw:1,8"))

            # Unsupported card only -> RuntimeError on auto-detect
            cards.write_text(" 0 [Dummy]: Dummy - Dummy\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                aud_mod.detect_audio_card(cards)

    def test_qcom_audioreach_playback_capture_and_loopback_mixer_routes(self) -> None:
        import contextlib
        import io
        import json
        from unittest import mock

        pb_strict, pb_opt = aud_mod.build_qcom_playback_enable_controls()
        self.assertEqual(pb_strict, [("RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1", "1,1")])
        self.assertTrue(any(k == "HPHL Switch" for k, _ in pb_opt))
        self.assertEqual(
            aud_mod.build_qcom_playback_disable_controls(),
            [("RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1", "0,0")],
        )

        cap_strict, cap_opt = aud_mod.build_qcom_capture_enable_controls()
        self.assertEqual(cap_strict, [("MultiMedia3 Mixer TX_CODEC_DMA_TX_3", "1,1")])
        self.assertIn(("TX DEC0 MUX", "SWR_MIC"), cap_opt)
        self.assertIn(("TX SMIC MUX0", "SWR_MIC0"), cap_opt)
        self.assertIn(("TX_AIF1_CAP Mixer DEC0", "1"), cap_opt)
        self.assertIn(("ADC1_MIXER", "1"), cap_opt)
        self.assertIn(("TX_DEC0 Volume", "84"), cap_opt)
        self.assertEqual(
            aud_mod.build_qcom_capture_disable_controls(),
            [("MultiMedia3 Mixer TX_CODEC_DMA_TX_3", "0,0")],
        )

        with tempfile.TemporaryDirectory() as td:
            wav = pathlib.Path(td) / "test.wav"
            rec_out = pathlib.Path(td) / "rec.wav"
            aud_mod.generate_sine_wav(wav, freq_hz=880.0, duration_s=0.1, amplitude=0.3)

            calls: list[list[str]] = []
            cset_state: dict[str, str] = {
                "RX_HPH_PWR_MODE": "0",
                "HPHR_COMP Switch": "off",
                "HPHL Switch": "off",
                "HPHR Switch": "off",
                "RX_MACRO RX0 MUX": "0",
                "RX_MACRO RX1 MUX": "0",
                "RX INT0_1 MIX1 INP0": "0",
                "RX INT1_1 MIX1 INP0": "0",
                "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1": "off,off",
                "TX DEC0 MUX": "0",
                "TX SMIC MUX0": "0",
                "TX_AIF1_CAP Mixer DEC0": "off",
                "TX_DEC0 Volume": "72",
                "MultiMedia3 Mixer TX_CODEC_DMA_TX_3": "off,off",
            }
            sset_state: dict[str, str] = {
                "ADC1_MIXER": "off",
            }

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                if cmd[0] == "amixer":
                    if cmd[2] != "0":
                        return mock.Mock(returncode=0, stdout="", stderr="")
                    op = cmd[3]
                    if op == "cget":
                        cname = cmd[4].removeprefix("name=")
                        if cname in cset_state:
                            return mock.Mock(
                                returncode=0,
                                stdout=f"numid=1,iface=MIXER,name='{cname}'\n  : values={cset_state[cname]}\n",
                                stderr="",
                            )
                        return mock.Mock(returncode=1, stdout="", stderr="amixer: Cannot find the given element")
                    if op == "cset":
                        cname = cmd[4].removeprefix("name=")
                        if cname in cset_state:
                            cset_state[cname] = cmd[5]
                            return mock.Mock(returncode=0, stdout="", stderr="")
                        return mock.Mock(returncode=1, stdout="", stderr="amixer: Cannot find the given element")
                    if op == "sget":
                        sname = cmd[4]
                        if sname in sset_state:
                            return mock.Mock(
                                returncode=0,
                                stdout=f"Simple mixer control '{sname}',0\n  Mono: Playback [{sset_state[sname]}]\n",
                                stderr="",
                            )
                        return mock.Mock(returncode=1, stdout="", stderr="amixer: Unable to find simple control")
                    if op == "sset":
                        sname = cmd[4]
                        if sname in sset_state:
                            val = cmd[5]
                            sset_state[sname] = "on" if val in ("1", "on") else "off"
                            return mock.Mock(returncode=0, stdout="", stderr="")
                        return mock.Mock(returncode=1, stdout="", stderr="amixer: Unable to find simple control")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(aud_mod.shutil, "which", side_effect=lambda name: name),
                mock.patch.object(aud_mod.subprocess, "run", side_effect=fake_run),
            ):
                # 1. Playback: missing HPHL_COMP Switch is skipped; modified controls are restored in reverse order
                initial_pb = dict(cset_state)
                aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach")
                aplay_cmds = [c for c in calls if c[0] == "aplay"]
                self.assertEqual(aplay_cmds, [["aplay", "-D", "hw:0,0", str(wav)]])
                self.assertEqual(cset_state, initial_pb)
                mut_cmds = [c for c in calls if c[0] == "amixer" and c[3] in ("cset", "sset")]
                aplay_idx = next(i for i, c in enumerate(calls) if c[0] == "aplay")
                restore_cmds = [c for c in calls[aplay_idx + 1 :] if c[0] == "amixer" and c[3] in ("cset", "sset")]
                # First restored control must be the strict DPCM route (reverse order), and missing HPHL_COMP is absent
                self.assertEqual(
                    restore_cmds[0],
                    ["amixer", "-c", "0", "cset", "name=RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1", "off,off"],
                )
                self.assertEqual(
                    restore_cmds[-1],
                    ["amixer", "-c", "0", "cset", "name=RX_HPH_PWR_MODE", "0"],
                )
                self.assertFalse(any("HPHL_COMP Switch" in " ".join(c) for c in restore_cmds))
                self.assertEqual(len(restore_cmds), len(mut_cmds) // 2)

                # 2. Prior non-zero DPCM state is preserved (NOT unconditionally zeroed!)
                calls.clear()
                cset_state["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"] = "on,on"
                aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach")
                self.assertEqual(cset_state["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"], "on,on")
                cset_state["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"] = "off,off"

                # 3. Capture: includes sget/sset fallback for ADC1_MIXER and restores all modified controls in reverse order
                calls.clear()
                initial_cap_c = dict(cset_state)
                initial_cap_s = dict(sset_state)
                aud_mod.record_audio_file(rec_out, card=0, backend="qcom-audioreach", duration_s=1)
                arec_cmds = [c for c in calls if c[0] == "arecord"]
                self.assertEqual(len(arec_cmds), 1)
                self.assertNotIn("-M", arec_cmds[0])
                self.assertIn("hw:0,2", arec_cmds[0])
                self.assertEqual(cset_state, initial_cap_c)
                self.assertEqual(sset_state, initial_cap_s)
                arec_idx = next(i for i, c in enumerate(calls) if c[0] == "arecord")
                cap_restores = [c for c in calls[arec_idx + 1 :] if c[0] == "amixer" and c[3] in ("cset", "sset")]
                self.assertEqual(
                    cap_restores[0],
                    ["amixer", "-c", "0", "cset", "name=MultiMedia3 Mixer TX_CODEC_DMA_TX_3", "off,off"],
                )
                self.assertIn(["amixer", "-c", "0", "sset", "ADC1_MIXER", "off"], cap_restores)
                self.assertEqual(
                    cap_restores[-1],
                    ["amixer", "-c", "0", "cset", "name=TX DEC0 MUX", "0"],
                )

                # 4. If strict DPCM route fails, already-modified optional controls are still restored in reverse order
                calls.clear()
                saved_dpcm = cset_state.pop("RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1")
                try:
                    with self.assertRaises(RuntimeError):
                        aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach")
                finally:
                    cset_state["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"] = saved_dpcm
                self.assertEqual(cset_state["RX_HPH_PWR_MODE"], "0")
                self.assertEqual(cset_state["HPHL Switch"], "off")
                self.assertFalse(
                    any(
                        c[0] == "amixer"
                        and c[3] == "cset"
                        and "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1" in c[4]
                        for c in calls
                    )
                )

                # 5. AoC backend still uses -M and hw:1,1
                calls.clear()
                aud_mod.play_audio_file(wav, card=1, backend="aoc")
                aplay_aoc = [c for c in calls if c[0] == "aplay"]
                self.assertEqual(aplay_aoc, [["aplay", "-M", "-D", "hw:1,1", str(wav)]])

            # CLI `status --json` reports qcom-audioreach card metadata cleanly
            buf = io.StringIO()
            with mock.patch.object(aud_mod, "detect_audio_card", return_value=(0, "qcom-audioreach")):
                with contextlib.redirect_stdout(buf):
                    rc = aud_mod.main(["status", "--json"])
            self.assertEqual(rc, 0)
            st = json.loads(buf.getvalue())
            self.assertEqual(st["card"], 0)
            self.assertEqual(st["backend"], "qcom-audioreach")
            self.assertEqual(st["playback_device"], "hw:0,0")
            self.assertEqual(st["capture_device"], "hw:0,2")

    def test_qcom_audioreach_rejects_unsupported_gs101_flags(self) -> None:
        import contextlib
        import io
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            wav = pathlib.Path(td) / "test.wav"
            rec_out = pathlib.Path(td) / "rec.wav"
            aud_mod.generate_sine_wav(wav, freq_hz=880.0, duration_s=0.1, amplitude=0.3)

            with self.assertRaisesRegex(ValueError, "qcom-audioreach"):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach", output="top")
            with self.assertRaisesRegex(ValueError, "qcom-audioreach"):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach", amp_gain=16)
            with self.assertRaisesRegex(ValueError, "qcom-audioreach"):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach", digital_volume=500)
            with self.assertRaisesRegex(ValueError, "qcom-audioreach"):
                aud_mod.record_audio_file(rec_out, card=0, backend="qcom-audioreach", mics=(0, -1, -1, -1))
            with self.assertRaisesRegex(ValueError, "qcom-audioreach"):
                aud_mod.record_audio_file(rec_out, card=0, backend="qcom-audioreach", soft_gain_db=6)
            with self.assertRaisesRegex(ValueError, "qcom-audioreach"):
                aud_mod.run_loopback_test(0, backend="qcom-audioreach", amp_gain=16)

            for cli_argv in (
                ["play", str(wav), "--output", "bottom"],
                ["play", str(wav), "--gain", "18"],
                ["play", str(wav), "--volume", "400"],
                ["tone", "--output", "top"],
                ["record", "-o", str(rec_out), "--mics", "0,1"],
                ["record", "-o", str(rec_out), "--gain-db", "6"],
                ["loopback-test", "--gain", "16"],
            ):
                err = io.StringIO()
                with (
                    mock.patch.object(aud_mod, "detect_audio_card", return_value=(0, "qcom-audioreach")),
                    contextlib.redirect_stderr(err),
                ):
                    rc = aud_mod.main(cli_argv)
                self.assertEqual(rc, 1, msg=f"expected rc=1 for {cli_argv}")
                self.assertIn("qcom-audioreach", err.getvalue())

    def test_qcom_audioreach_overlapping_invocations_serialized_by_card_lock(self) -> None:
        import json
        import os
        import subprocess
        import sys
        import threading
        import time
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            lock_dir = td_path / "locks"
            wav = td_path / "test.wav"
            rec_out = td_path / "rec.wav"
            aud_mod.generate_sine_wav(wav, freq_hz=880.0, duration_s=0.1, amplitude=0.3)

            # 1. In-process overlapping play + record + loopback on the same card must serialize
            # from the first mixer read through final restoration, leaving every route at 0,0.
            state_lock = threading.Lock()
            cset_state: dict[str, str] = {
                "RX_HPH_PWR_MODE": "0",
                "HPHL Switch": "off",
                "HPHR Switch": "off",
                "RX_MACRO RX0 MUX": "0",
                "RX_MACRO RX1 MUX": "0",
                "RX INT0_1 MIX1 INP0": "0",
                "RX INT1_1 MIX1 INP0": "0",
                "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1": "0,0",
                "TX DEC0 MUX": "0",
                "TX SMIC MUX0": "0",
                "TX_AIF1_CAP Mixer DEC0": "off",
                "MultiMedia3 Mixer TX_CODEC_DMA_TX_3": "0,0",
            }
            pb_history: list[str] = []
            cap_history: list[str] = []
            first_aplay_started = threading.Event()
            pb_calls = 0

            def fake_run(cmd, *args, **kwargs):
                nonlocal pb_calls
                if cmd[0] == "amixer":
                    op = cmd[3]
                    cname = cmd[4].removeprefix("name=")
                    with state_lock:
                        if op == "cget":
                            if cname in cset_state:
                                return mock.Mock(
                                    returncode=0,
                                    stdout=f"numid=1,name='{cname}'\n  : values={cset_state[cname]}\n",
                                    stderr="",
                                )
                            return mock.Mock(returncode=1, stdout="", stderr="missing")
                        if op == "cset":
                            if cname in cset_state:
                                cset_state[cname] = cmd[5]
                                if cname == "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1":
                                    pb_history.append(cmd[5])
                                elif cname == "MultiMedia3 Mixer TX_CODEC_DMA_TX_3":
                                    cap_history.append(cmd[5])
                                return mock.Mock(returncode=0, stdout="", stderr="")
                            return mock.Mock(returncode=1, stdout="", stderr="missing")
                    return mock.Mock(returncode=1, stdout="", stderr="missing")
                if cmd[0] == "aplay":
                    with state_lock:
                        pb_calls += 1
                        call_no = pb_calls
                    if call_no == 1:
                        first_aplay_started.set()
                        time.sleep(0.15)
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if cmd[0] == "arecord":
                    time.sleep(0.05)
                    return mock.Mock(returncode=0, stdout="", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            def fake_popen(cmd, *args, **kwargs):
                out_wav = pathlib.Path(cmd[-1])
                aud_mod.generate_sine_wav(out_wav, freq_hz=880.0, duration_s=0.1, amplitude=0.3)
                proc = mock.Mock()
                proc.poll.return_value = 0
                proc.wait.return_value = 0
                return proc

            errors: list[BaseException] = []

            def run_second_play() -> None:
                try:
                    self.assertTrue(first_aplay_started.wait(timeout=3.0))
                    aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach")
                except BaseException as exc:
                    errors.append(exc)

            def run_record() -> None:
                try:
                    self.assertTrue(first_aplay_started.wait(timeout=3.0))
                    aud_mod.record_audio_file(rec_out, card=0, backend="qcom-audioreach", duration_s=1)
                except BaseException as exc:
                    errors.append(exc)

            def run_loopback() -> None:
                try:
                    self.assertTrue(first_aplay_started.wait(timeout=3.0))
                    aud_mod.run_loopback_test(0, backend="qcom-audioreach")
                except BaseException as exc:
                    errors.append(exc)

            with (
                mock.patch.dict(os.environ, {"HEADLESS_AUDIO_LOCK_DIR": str(lock_dir)}),
                mock.patch.object(aud_mod.shutil, "which", side_effect=lambda name: name),
                mock.patch.object(aud_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(aud_mod.subprocess, "Popen", side_effect=fake_popen),
            ):
                threads = [
                    threading.Thread(target=run_second_play),
                    threading.Thread(target=run_record),
                    threading.Thread(target=run_loopback),
                ]
                for t in threads:
                    t.start()
                aud_mod.play_audio_file(wav, card=0, backend="qcom-audioreach")
                for t in threads:
                    t.join(timeout=5.0)
                    self.assertFalse(t.is_alive())

            self.assertEqual(errors, [])
            # Each playback invocation transitions 1,1 -> 0,0 cleanly (never 1,1 -> 1,1 -> 0,0 -> 1,1).
            self.assertEqual(pb_history, ["1,1", "0,0", "1,1", "0,0", "1,1", "0,0"])
            self.assertEqual(cap_history, ["1,1", "0,0", "1,1", "0,0"])
            self.assertEqual(cset_state["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"], "0,0")
            self.assertEqual(cset_state["MultiMedia3 Mixer TX_CODEC_DMA_TX_3"], "0,0")

            # 2. Cross-process test with two concurrent `audio-ctl` subprocesses sharing a file-backed fake amixer
            bin_dir = td_path / "bin"
            bin_dir.mkdir()
            mixer_state = td_path / "mixer_state.json"
            mixer_state.write_text(
                json.dumps({"RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1": "0,0"}),
                encoding="utf-8",
            )
            started_flag = td_path / "aplay_started"
            fake_amixer = bin_dir / "amixer"
            fake_amixer.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, sys\n"
                f"state_p = pathlib.Path({str(mixer_state)!r})\n"
                "st = json.loads(state_p.read_text())\n"
                "op = sys.argv[3]\n"
                "cname = sys.argv[4].removeprefix('name=')\n"
                "if op == 'cget' and cname in st:\n"
                "    print(f\"numid=1,name='{cname}'\\n  : values={st[cname]}\")\n"
                "    sys.exit(0)\n"
                "if op == 'cset' and cname in st:\n"
                "    st[cname] = sys.argv[5]\n"
                "    state_p.write_text(json.dumps(st))\n"
                "    sys.exit(0)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            fake_amixer.chmod(0o755)
            fake_aplay = bin_dir / "aplay"
            fake_aplay.write_text(
                f"#!{sys.executable}\n"
                "import pathlib, time\n"
                f"flag = pathlib.Path({str(started_flag)!r})\n"
                "if not flag.exists():\n"
                "    flag.write_text('1')\n"
                "    time.sleep(0.25)\n",
                encoding="utf-8",
            )
            fake_aplay.chmod(0o755)

            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env["HEADLESS_AUDIO_LOCK_DIR"] = str(lock_dir)
            cmd = [
                sys.executable,
                str(AUDIO_PATH),
                "--card",
                "0",
                "--backend",
                "qcom-audioreach",
                "play",
                str(wav),
            ]
            p1 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            wait_dl = time.monotonic() + 3.0
            while time.monotonic() < wait_dl and not started_flag.exists():
                time.sleep(0.01)
            self.assertTrue(started_flag.exists(), "first audio-ctl process never reached aplay")
            p2 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            out1, err1 = p1.communicate(timeout=5.0)
            out2, err2 = p2.communicate(timeout=5.0)
            self.assertEqual(p1.returncode, 0, msg=err1)
            self.assertEqual(p2.returncode, 0, msg=err2)
            final_st = json.loads(mixer_state.read_text(encoding="utf-8"))
            self.assertEqual(final_st["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"], "0,0")

            # 3. SIGTERM arriving DURING an AudioReach mixer write (cset or sset fallback) after
            # the control was mutated must still restore the prior value before exiting.
            import signal

            for mode in ("cset", "sset"):
                sig_dir = td_path / f"sigterm_{mode}"
                sig_bin = sig_dir / "bin"
                sig_bin.mkdir(parents=True)
                sig_state = sig_dir / "mixer_state.json"
                sig_flag = sig_dir / "wrote_control"
                sig_state.write_text(
                    json.dumps(
                        {
                            "cset": {
                                "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1": "0,0",
                                "MultiMedia3 Mixer TX_CODEC_DMA_TX_3": "0,0",
                            },
                            "sset": {"ADC1_MIXER": "off"},
                        }
                    ),
                    encoding="utf-8",
                )
                target_op = mode
                sig_amixer = sig_bin / "amixer"
                sig_amixer.write_text(
                    f"#!{sys.executable}\n"
                    "import json, pathlib, sys, time\n"
                    f"state_p = pathlib.Path({str(sig_state)!r})\n"
                    f"flag_p = pathlib.Path({str(sig_flag)!r})\n"
                    f"pause_op = {target_op!r}\n"
                    "st = json.loads(state_p.read_text())\n"
                    "op = sys.argv[3]\n"
                    "if op == 'cget':\n"
                    "    cname = sys.argv[4].removeprefix('name=')\n"
                    "    if cname in st['cset']:\n"
                    "        print(f\"numid=1,name='{cname}'\\n  : values={st['cset'][cname]}\")\n"
                    "        sys.exit(0)\n"
                    "    sys.exit(1)\n"
                    "if op == 'cset':\n"
                    "    cname = sys.argv[4].removeprefix('name=')\n"
                    "    if cname in st['cset']:\n"
                    "        st['cset'][cname] = sys.argv[5]\n"
                    "        state_p.write_text(json.dumps(st))\n"
                    "        if pause_op == 'cset' and sys.argv[5] == '1,1' and not flag_p.exists():\n"
                    "            flag_p.write_text('1')\n"
                    "            dl = time.monotonic() + 3.0\n"
                    "            while time.monotonic() < dl:\n"
                    "                time.sleep(0.01)\n"
                    "        sys.exit(0)\n"
                    "    sys.exit(1)\n"
                    "if op == 'sget':\n"
                    "    sname = sys.argv[4]\n"
                    "    if sname in st['sset']:\n"
                    "        print(f\"Simple mixer control '{sname}',0\\n  Mono: Capture [{st['sset'][sname]}]\")\n"
                    "        sys.exit(0)\n"
                    "    sys.exit(1)\n"
                    "if op == 'sset':\n"
                    "    sname = sys.argv[4]\n"
                    "    if sname in st['sset']:\n"
                    "        val = sys.argv[5]\n"
                    "        st['sset'][sname] = 'on' if val in ('1', 'on') else 'off'\n"
                    "        state_p.write_text(json.dumps(st))\n"
                    "        if pause_op == 'sset' and val in ('1', 'on') and not flag_p.exists():\n"
                    "            flag_p.write_text('1')\n"
                    "            dl = time.monotonic() + 3.0\n"
                    "            while time.monotonic() < dl:\n"
                    "                time.sleep(0.01)\n"
                    "        sys.exit(0)\n"
                    "    sys.exit(1)\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                sig_amixer.chmod(0o755)
                for tool_name in ("aplay", "arecord"):
                    tbin = sig_bin / tool_name
                    tbin.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
                    tbin.chmod(0o755)

                sig_env = dict(os.environ)
                sig_env["PATH"] = f"{sig_bin}:{sig_env.get('PATH', '')}"
                sig_env["HEADLESS_AUDIO_LOCK_DIR"] = str(lock_dir)
                if mode == "cset":
                    sig_cmd = [
                        sys.executable,
                        str(AUDIO_PATH),
                        "--card",
                        "0",
                        "--backend",
                        "qcom-audioreach",
                        "play",
                        str(wav),
                    ]
                else:
                    sig_cmd = [
                        sys.executable,
                        str(AUDIO_PATH),
                        "--card",
                        "0",
                        "--backend",
                        "qcom-audioreach",
                        "record",
                        "-o",
                        str(sig_dir / "cap.wav"),
                        "--duration",
                        "1",
                    ]
                sp = subprocess.Popen(sig_cmd, env=sig_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    w_dl = time.monotonic() + 3.0
                    while time.monotonic() < w_dl and not sig_flag.exists():
                        time.sleep(0.01)
                    self.assertTrue(sig_flag.exists(), f"{mode} amixer stub never reached paused write")
                    sp.send_signal(signal.SIGTERM)
                    sp.communicate(timeout=5.0)
                    self.assertNotEqual(sp.returncode, 0, f"{mode} audio-ctl was not interrupted by SIGTERM")
                finally:
                    if sp.poll() is None:
                        sp.kill()
                        sp.wait(timeout=2.0)

                restored = json.loads(sig_state.read_text(encoding="utf-8"))
                self.assertEqual(restored["cset"]["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"], "0,0")
                self.assertEqual(restored["cset"]["MultiMedia3 Mixer TX_CODEC_DMA_TX_3"], "0,0")
                self.assertEqual(restored["sset"]["ADC1_MIXER"], "off")

            # 4. Process-group SIGTERM arriving DURING mixer restoration (at the first restore
            # after playback) must be blocked across child `amixer` restores and only delivered
            # after every control is restored and the card lock is released.
            rdir = td_path / "sigterm_restore"
            rbin = rdir / "bin"
            rbin.mkdir(parents=True)
            rstate = rdir / "mixer_state.json"
            rflag = rdir / "in_first_restore"
            rstate.write_text(
                json.dumps(
                    {
                        "RX_HPH_PWR_MODE": "0",
                        "HPHL Switch": "off",
                        "HPHR Switch": "off",
                        "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1": "0,0",
                    }
                ),
                encoding="utf-8",
            )
            ramixer = rbin / "amixer"
            ramixer.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, sys, time\n"
                f"state_p = pathlib.Path({str(rstate)!r})\n"
                f"flag_p = pathlib.Path({str(rflag)!r})\n"
                "st = json.loads(state_p.read_text())\n"
                "op = sys.argv[3]\n"
                "cname = sys.argv[4].removeprefix('name=')\n"
                "if op == 'cget' and cname in st:\n"
                "    print(f\"numid=1,name='{cname}'\\n  : values={st[cname]}\")\n"
                "    sys.exit(0)\n"
                "if op == 'cset' and cname in st:\n"
                "    val = sys.argv[5]\n"
                "    if cname == 'RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1' and val == '0,0' and not flag_p.exists():\n"
                "        flag_p.write_text('1')\n"
                "        time.sleep(0.25)\n"
                "    st[cname] = val\n"
                "    state_p.write_text(json.dumps(st))\n"
                "    sys.exit(0)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            ramixer.chmod(0o755)
            raplay = rbin / "aplay"
            raplay.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
            raplay.chmod(0o755)

            renv = dict(os.environ)
            renv["PATH"] = f"{rbin}:{renv.get('PATH', '')}"
            renv["HEADLESS_AUDIO_LOCK_DIR"] = str(lock_dir)
            rproc = subprocess.Popen(
                [
                    sys.executable,
                    str(AUDIO_PATH),
                    "--card",
                    "0",
                    "--backend",
                    "qcom-audioreach",
                    "play",
                    str(wav),
                ],
                env=renv,
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                rdl = time.monotonic() + 3.0
                while time.monotonic() < rdl and not rflag.exists():
                    time.sleep(0.01)
                self.assertTrue(rflag.exists(), "amixer stub never entered first restore")
                os.killpg(rproc.pid, signal.SIGTERM)
                rproc.communicate(timeout=5.0)
            finally:
                if rproc.poll() is None:
                    rproc.kill()
                    rproc.wait(timeout=2.0)

            r_final = json.loads(rstate.read_text(encoding="utf-8"))
            self.assertEqual(r_final["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"], "0,0")
            self.assertEqual(r_final["HPHL Switch"], "off")
            self.assertEqual(r_final["HPHR Switch"], "off")
            self.assertEqual(r_final["RX_HPH_PWR_MODE"], "0")

            # 5. SIGTERM during `tone` mixer restore must unmask while _sigterm_as_interrupt()
            # is still active so `tone`'s TemporaryDirectory cleans up instead of dying to SIG_DFL.
            tone_tmp = td_path / "tone-tmp"
            tone_tmp.mkdir()
            rflag.unlink(missing_ok=True)
            rstate.write_text(
                json.dumps(
                    {
                        "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1": "0,0",
                        "HPHL Switch": "off",
                        "HPHR Switch": "off",
                        "RX_HPH_PWR_MODE": "0",
                    }
                ),
                encoding="utf-8",
            )
            tenv = dict(renv)
            tenv["TMPDIR"] = str(tone_tmp)
            tproc = subprocess.Popen(
                [
                    sys.executable,
                    str(AUDIO_PATH),
                    "--card",
                    "0",
                    "--backend",
                    "qcom-audioreach",
                    "tone",
                    "--duration",
                    "0.1",
                ],
                env=tenv,
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                tdl = time.monotonic() + 3.0
                while time.monotonic() < tdl and not rflag.exists():
                    time.sleep(0.01)
                self.assertTrue(rflag.exists(), "amixer stub never entered tone restore")
                os.killpg(tproc.pid, signal.SIGTERM)
                tproc.communicate(timeout=5.0)
            finally:
                if tproc.poll() is None:
                    tproc.kill()
                    tproc.wait(timeout=2.0)

            self.assertNotEqual(tproc.returncode, 0)
            self.assertNotEqual(tproc.returncode, -signal.SIGTERM)
            self.assertEqual(list(tone_tmp.glob("headless-audio-*")), [])
            t_final = json.loads(rstate.read_text(encoding="utf-8"))
            self.assertEqual(t_final["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"], "0,0")
            self.assertEqual(t_final["HPHL Switch"], "off")
            self.assertEqual(t_final["HPHR Switch"], "off")
            self.assertEqual(t_final["RX_HPH_PWR_MODE"], "0")

    def test_cs35l43_speaker_controls_and_validation(self) -> None:
        self.assertNotIn(b"\r", AUDIO_PATH.read_bytes(), "CRLF detected in audio-ctl")

        # Default codec stays GS101 CS35L41 for 100% backward compatibility
        gs = dict(aud_mod.build_speaker_enable_controls("stereo"))
        self.assertEqual(gs["PCM Source"], "ASP")
        self.assertEqual(gs["R PCM Source"], "ASP")
        self.assertEqual(gs["AMP PCM Gain"], "12")
        self.assertEqual(gs["R AMP PCM Gain"], "12")
        self.assertEqual(gs["Boost Peak Current Limit"], "1.70A")
        self.assertEqual(gs["R Boost Peak Current Limit"], "1.90A")
        self.assertNotIn("TDM_0_RX Sample Rate", gs)
        self.assertNotIn("Amp Gain", gs)

        # Pixel 10 Pro Fold (rango / Tensor G5) dual CS35L43 controls
        rango_pairs = aud_mod.build_speaker_enable_controls("stereo", codec="cs35l43")
        rango = dict(rango_pairs)
        self.assertEqual(rango["TDM_0_RX Chan"], "Four")
        self.assertEqual(rango["TDM_0_RX Format"], "S32_LE")
        self.assertEqual(rango["TDM_0_RX Sample Rate"], "SR_48K")
        self.assertEqual(rango["PCM Source"], "ASPRX1")
        self.assertEqual(rango["R PCM Source"], "ASPRX1")
        self.assertEqual(rango["Amp Gain"], "17")
        self.assertEqual(rango["R Amp Gain"], "17")
        self.assertEqual(rango["Digital PCM Volume"], "760")
        self.assertEqual(rango["R Digital PCM Volume"], "760")
        self.assertEqual(rango["Main AMP Enable Switch"], "1")
        self.assertEqual(rango["R Main AMP Enable Switch"], "1")
        self.assertEqual(rango["TDM_0_RX Mixer EP2"], "1")
        self.assertNotIn("AMP PCM Gain", rango)
        self.assertNotIn("R AMP PCM Gain", rango)
        self.assertNotIn("Boost Peak Current Limit", rango)
        self.assertNotIn("R Boost Peak Current Limit", rango)

        # Single-channel routing & DSP/custom gain/full-scale digital volume on CS35L43
        top = dict(
            aud_mod.build_speaker_enable_controls(
                "top", amp_gain=15, digital_volume=817, pcm_source="DSP", codec="cs35l43"
            )
        )
        self.assertEqual((top["Main AMP Enable Switch"], top["R Main AMP Enable Switch"]), ("1", "0"))
        self.assertEqual((top["PCM Source"], top["R PCM Source"]), ("DSP", "DSP"))
        self.assertEqual((top["Amp Gain"], top["R Amp Gain"]), ("15", "15"))
        self.assertEqual((top["Digital PCM Volume"], top["R Digital PCM Volume"]), ("817", "817"))

        bot = dict(aud_mod.build_speaker_enable_controls("bottom", codec="cs35l43"))
        self.assertEqual((bot["Main AMP Enable Switch"], bot["R Main AMP Enable Switch"]), ("0", "1"))

        # Codec-specific PCM source & codec name validation
        with self.assertRaises(ValueError):
            aud_mod.build_speaker_enable_controls("stereo", pcm_source="ASP", codec="cs35l43")
        with self.assertRaises(ValueError):
            aud_mod.build_speaker_enable_controls("stereo", pcm_source="ASPRX1", codec="cs35l41")
        with self.assertRaises(ValueError):
            aud_mod.build_speaker_enable_controls("stereo", codec="unknown")

        # Disable & MEMS mic controls remain identical across CS35L41 and CS35L43
        self.assertEqual(
            dict(aud_mod.build_speaker_disable_controls()),
            {
                "TDM_0_RX Mixer EP2": "0",
                "Main AMP Enable Switch": "0",
                "R Main AMP Enable Switch": "0",
            },
        )
        self.assertEqual(
            dict(aud_mod.build_mic_enable_controls()),
            {
                "EP1 TX Mixer INTERNAL_MIC_TX": "1",
                "BUILDIN MIC ID CAPTURE LIST": "0,1,2,-1",
                "MIC DC Blocker": "1",
                "MIC Record Soft Gain (dB)": "0",
            },
        )

    def test_amp_codec_autodetect_and_cli_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            missing = root / "nonexistent"

            # 1. Live amixer controls take highest priority
            self.assertEqual(
                aud_mod.detect_amp_codec(
                    amixer_controls_text="numid=10,iface=MIXER,name='Amp Gain'\nnumid=11,iface=MIXER,name='R Amp Gain'\n",
                    device_conf_path=missing,
                    proc_modules_path=missing,
                ),
                "cs35l43",
            )
            self.assertEqual(
                aud_mod.detect_amp_codec(
                    amixer_controls_text="numid=10,iface=MIXER,name='AMP PCM Gain'\nnumid=11,iface=MIXER,name='R AMP PCM Gain'\n",
                    device_conf_path=missing,
                    proc_modules_path=missing,
                ),
                "cs35l41",
            )

            # 2. /etc/headless-phone/device.conf fallback (both DEVICE_SOC=lga and DEVICE=rango)
            dc_lga = root / "device_lga.conf"
            dc_lga.write_text("DEVICE_CODENAME=rango\nDEVICE_SOC=lga\n", encoding="utf-8")
            self.assertEqual(
                aud_mod.detect_amp_codec(device_conf_path=dc_lga, proc_modules_path=missing),
                "cs35l43",
            )
            dc_dev = root / "device_rango.conf"
            dc_dev.write_text("DEVICE=rango\n", encoding="utf-8")
            self.assertEqual(
                aud_mod.detect_amp_codec(device_conf_path=dc_dev, proc_modules_path=missing),
                "cs35l43",
            )
            dc_gs = root / "device_gs101.conf"
            dc_gs.write_text("DEVICE_CODENAME=raven\nDEVICE_SOC=gs101\n", encoding="utf-8")
            self.assertEqual(
                aud_mod.detect_amp_codec(device_conf_path=dc_gs, proc_modules_path=missing),
                "cs35l41",
            )

            # 3. /proc/modules fallback & default fallback
            mods = root / "modules"
            mods.write_text("snd_soc_cs35l43_spi 65536 1 - Live 0x0\n", encoding="utf-8")
            self.assertEqual(
                aud_mod.detect_amp_codec(device_conf_path=missing, proc_modules_path=mods),
                "cs35l43",
            )
            self.assertEqual(
                aud_mod.detect_amp_codec(device_conf_path=missing, proc_modules_path=missing),
                "cs35l41",
            )

            # 4. codec="auto" in build_speaker_enable_controls delegates to detect_amp_codec
            with mock.patch.object(aud_mod, "detect_amp_codec", return_value="cs35l43"):
                auto_ctrls = dict(aud_mod.build_speaker_enable_controls("stereo", codec="auto"))
            self.assertEqual(auto_ctrls["PCM Source"], "ASPRX1")
            self.assertEqual(auto_ctrls["Amp Gain"], "17")
            self.assertNotIn("Boost Peak Current Limit", auto_ctrls)

            # 5. Missing card error mentions both GS101 and Tensor G5 codec modules
            cards = root / "cards"
            cards.write_text("--- no soundcards ---\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as cm:
                aud_mod.find_aoc_sound_card(cards)
            err = str(cm.exception)
            self.assertIn("haptics_cs40l2x", err)
            self.assertIn("cs40l26", err)
            self.assertIn("snd_soc_cs35l43", err)

            # 6. CLI status --json includes amp_codec alongside existing fields
            buf = io.StringIO()
            fake_pcm = "00-01: aoc-ep2 : : playback 1\n00-08: aoc-ep1 : : capture 1\n"
            with (
                mock.patch.object(aud_mod.pathlib.Path, "read_text", return_value=fake_pcm),
                contextlib.redirect_stdout(buf),
            ):
                rc = aud_mod.main(["--card", "0", "--codec", "cs35l43", "status", "--json"])
            self.assertEqual(rc, 0)
            st = json.loads(buf.getvalue())
            self.assertEqual(st["card"], 0)
            self.assertEqual(st["amp_codec"], "cs35l43")
            self.assertEqual(st["playback_device"], "hw:0,1")
            self.assertEqual(st["capture_device"], "hw:0,8")
            self.assertEqual(st["pcm_streams"], 2)

    def test_qcom_qdsp6_cs35l36_playback_and_capture_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cards = root / "cards"
            cards.write_text(
                " 0 [G4             ]: sdm845 - Google Pixel 4\n"
                "                      Google Pixel 4\n",
                encoding="utf-8",
            )
            self.assertEqual(aud_mod.detect_audio_card(cards), (0, "qcom-qdsp6"))
            self.assertEqual(aud_mod.backend_pcm_devices(0, "qcom-qdsp6"), ("hw:0,0", ""))
            self.assertEqual(
                aud_mod.detect_amp_codec(
                    amixer_controls_text="numid=20,iface=MIXER,name='Left AMP Enable Switch'\n"
                ),
                "cs35l36",
            )

            ctrls = dict(aud_mod.build_qcom_qdsp6_playback_enable_controls("stereo", amp_gain=12, digital_volume=760))
            self.assertEqual(ctrls["Left Channel Mux"], "RX1")
            self.assertEqual(ctrls["Right Channel Mux"], "RX2")
            self.assertEqual(ctrls["Left AMP Enable Switch"], "1")
            self.assertEqual(ctrls["Right AMP Enable Switch"], "1")
            self.assertEqual(ctrls["Left BOOST Enable Switch"], "1")
            self.assertEqual(ctrls["Right BOOST Enable Switch"], "1")
            self.assertEqual(ctrls["TERT_MI2S_RX Audio Mixer MultiMedia1"], "1")

            top_ctrls = dict(aud_mod.build_qcom_qdsp6_playback_enable_controls("top"))
            self.assertEqual((top_ctrls["Left AMP Enable Switch"], top_ctrls["Right AMP Enable Switch"]), ("1", "0"))
            self.assertEqual((top_ctrls["Left BOOST Enable Switch"], top_ctrls["Right BOOST Enable Switch"]), ("1", "0"))

            with self.assertRaises(ValueError):
                aud_mod.build_qcom_qdsp6_playback_enable_controls("stereo", amp_gain=20)
            with self.assertRaises(ValueError):
                aud_mod.build_qcom_qdsp6_playback_enable_controls("stereo", digital_volume=999)

            wav = root / "tone.wav"
            aud_mod.generate_sine_wav(wav, freq_hz=880.0, duration_s=0.1, amplitude=0.25)
            state: dict[str, str] = {
                "Left Channel Mux": "0",
                "Right Channel Mux": "0",
                "Left Analog PCM Volume": "0",
                "Right Analog PCM Volume": "0",
                "Left Digital PCM Volume": "0",
                "Right Digital PCM Volume": "0",
                "Left BOOST Enable Switch": "off",
                "Right BOOST Enable Switch": "off",
                "Left AMP Enable Switch": "off",
                "Right AMP Enable Switch": "off",
                "TERT_MI2S_RX Audio Mixer MultiMedia1": "off",
            }
            initial = dict(state)
            calls: list[list[str]] = []

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                if cmd[0] == "amixer":
                    op = cmd[3]
                    cname = cmd[4].removeprefix("name=")
                    if op == "cget" and cname in state:
                        return mock.Mock(
                            returncode=0,
                            stdout=f"numid=1,iface=MIXER,name='{cname}'\n  : values={state[cname]}\n",
                            stderr="",
                        )
                    if op == "cset" and cname in state:
                        state[cname] = cmd[5]
                        return mock.Mock(returncode=0, stdout="", stderr="")
                    return mock.Mock(returncode=1, stdout="", stderr="not found")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(aud_mod.shutil, "which", side_effect=lambda name: name),
                mock.patch.object(aud_mod.subprocess, "run", side_effect=fake_run),
            ):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-qdsp6", output="stereo", amp_gain=12)
            self.assertEqual(state, initial)
            aplay_cmds = [c for c in calls if c[0] == "aplay"]
            self.assertEqual(aplay_cmds, [["aplay", "-D", "hw:0,0", str(wav)]])
            aplay_idx = next(i for i, c in enumerate(calls) if c[0] == "aplay")
            restores = [c for c in calls[aplay_idx + 1 :] if c[0] == "amixer" and c[3] == "cset"]
            self.assertEqual(
                restores[0],
                ["amixer", "-c", "0", "cset", "name=TERT_MI2S_RX Audio Mixer MultiMedia1", "off"],
            )

            # Capture and loopback fail honestly (Knowles iaxxx DSP has no mainline driver)
            with self.assertRaisesRegex(RuntimeError, "iaxxx"):
                aud_mod.record_audio_file(root / "rec.wav", card=0, backend="qcom-qdsp6", duration_s=1)
            with self.assertRaisesRegex(RuntimeError, "iaxxx"):
                aud_mod.run_loopback_test(0, backend="qcom-qdsp6")

            # CLI status --json reports cs35l36 and capture_supported=False
            buf = io.StringIO()
            fake_pcm = "00-00: MultiMedia1 (*) : : playback 1\n"
            with (
                mock.patch.object(aud_mod, "detect_audio_card", return_value=(0, "qcom-qdsp6")),
                mock.patch.object(aud_mod, "detect_amp_codec", return_value="cs35l36"),
                mock.patch.object(aud_mod.pathlib.Path, "read_text", return_value=fake_pcm),
                contextlib.redirect_stdout(buf),
            ):
                rc = aud_mod.main(["status", "--json"])
            self.assertEqual(rc, 0)
            st = json.loads(buf.getvalue())
            self.assertEqual(st["backend"], "qcom-qdsp6")
            self.assertEqual(st["amp_codec"], "cs35l36")
            self.assertEqual(st["playback_device"], "hw:0,0")
            self.assertIsNone(st["capture_device"])
            self.assertFalse(st["capture_supported"])

    def test_qcom_xun_detection_pcm_devices_and_controls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cards = pathlib.Path(td) / "cards"
            cards.write_text(
                " 0 [SM6225Xun      ]: sm4250 - SM6225-Xun\n"
                "                      SM6225-Xun\n",
                encoding="utf-8",
            )
            self.assertEqual(aud_mod.detect_audio_card(cards), (0, "qcom-xun"))
            self.assertEqual(aud_mod.detect_audio_card(cards, requested_card=0), (0, "qcom-xun"))
            self.assertEqual(aud_mod.backend_pcm_devices(0, "qcom-xun"), ("hw:0,0", "hw:0,1"))
            self.assertEqual(aud_mod.backend_pcm_devices(2, "qcom-xun"), ("hw:2,0", "hw:2,1"))

        pb_strict, pb_opt = aud_mod.build_qcom_xun_playback_enable_controls()
        self.assertEqual(
            pb_strict,
            [
                ("RX_RX0 Digital Volume", "84"),
                ("RX_RX2 Digital Volume", "84"),
                ("RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1", "1"),
            ],
        )
        self.assertEqual(
            pb_opt,
            [
                ("RX_MACRO RX0 MUX", "AIF1_PB"),
                ("RX_MACRO RX1 MUX", "AIF1_PB"),
                ("RX INT0_1 MIX1 INP0", "RX0"),
                ("RX INT2_1 MIX1 INP0", "RX1"),
                ("RX INT0 DEM MUX", "CLSH_DSM_OUT"),
                ("RX_EAR Mode Switch", "1"),
                ("RDAC3_MUX", "RX1"),
                ("HPHL Switch", "1"),
                ("LO Switch", "1"),
                ("EAR_RDAC Switch", "1"),
                ("AUX_RDAC Switch", "1"),
            ],
        )
        pb_quiet, _ = aud_mod.build_qcom_xun_playback_enable_controls(30)
        self.assertEqual(dict(pb_quiet)["RX_RX0 Digital Volume"], "30")
        self.assertEqual(dict(pb_quiet)["RX_RX2 Digital Volume"], "30")
        with self.assertRaises(ValueError):
            aud_mod.build_qcom_xun_playback_enable_controls(125)

        cap_strict, cap_opt = aud_mod.build_qcom_xun_capture_enable_controls()
        self.assertEqual(cap_strict, [("MultiMedia2 Mixer TX_CODEC_DMA_TX_3", "1")])
        self.assertEqual(
            cap_opt,
            [
                ("TX DEC0 MUX", "SWR_MIC"),
                ("TX SMIC MUX0", "SWR_MIC0"),
                ("TX_AIF1_CAP Mixer DEC0", "1"),
                ("TX_DEC0 Volume", "100"),
                ("ADC1_MIXER Switch", "1"),
                ("ADC1 Switch", "1"),
            ],
        )

    def test_qcom_xun_power_control_restored_when_interrupted_while_set(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctl = pathlib.Path(td) / "control"
            ctl.write_text("auto\n", encoding="utf-8")
            real_write = pathlib.Path.write_text

            def write_then_interrupt(path, *args, **kwargs):
                real_write(path, *args, **kwargs)
                raise KeyboardInterrupt

            saved: list = []
            with mock.patch.object(pathlib.Path, "write_text", write_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    aud_mod._enable_xun_sdw_power_control(saved, str(ctl))
            self.assertEqual(ctl.read_text(encoding="utf-8"), "on")
            aud_mod._restore_xun_sdw_power_control(saved)
            self.assertEqual(ctl.read_text(encoding="utf-8"), "auto")

    def test_qcom_xun_playback_capture_power_control_save_restore(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wav = root / "tone.wav"
            rec_out = root / "rec.wav"
            aud_mod.generate_sine_wav(wav, freq_hz=880.0, duration_s=0.1, amplitude=0.25)

            pwr_dir = root / "sdw:1:0217:010a:00:3" / "power"
            pwr_dir.mkdir(parents=True)
            power_file = pwr_dir / "control"
            power_file.write_text("auto", encoding="utf-8")
            glob_pat = str(root / "sdw:*:0217:010a:00:3" / "power" / "control")

            pb_strict, pb_opt = aud_mod.build_qcom_xun_playback_enable_controls()
            cap_strict, cap_opt = aud_mod.build_qcom_xun_capture_enable_controls()
            cset_state: dict[str, str] = {
                name: "off" for name, _ in pb_opt + pb_strict + cap_opt + cap_strict
            }
            cset_state["RX_RX0 Digital Volume"] = "60"
            cset_state["RX_RX2 Digital Volume"] = "65"
            cset_state["TX DEC0 MUX"] = "0"
            cset_state["TX SMIC MUX0"] = "0"
            cset_state["TX_DEC0 Volume"] = "50"
            cset_state["RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"] = "off"
            cset_state["MultiMedia2 Mixer TX_CODEC_DMA_TX_3"] = "off"
            initial = dict(cset_state)

            calls: list[list[str]] = []
            during_aplay: list[tuple[dict[str, str], str]] = []
            during_record: list[tuple[dict[str, str], str]] = []
            popen_calls: list[list[str]] = []
            popen_power: list[str] = []

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                if cmd[0] == "amixer":
                    op = cmd[3]
                    if op == "cget":
                        cname = cmd[4].removeprefix("name=")
                        if cname in cset_state:
                            return mock.Mock(
                                returncode=0,
                                stdout=f"numid=1,iface=MIXER,name='{cname}'\n  : values={cset_state[cname]}\n",
                                stderr="",
                            )
                        return mock.Mock(returncode=1, stdout="", stderr="not found")
                    if op == "cset":
                        cname = cmd[4].removeprefix("name=")
                        if cname in cset_state:
                            cset_state[cname] = cmd[5]
                            return mock.Mock(returncode=0, stdout="", stderr="")
                        return mock.Mock(returncode=1, stdout="", stderr="not found")
                    return mock.Mock(returncode=1, stdout="", stderr="not found")
                if cmd[0] == "aplay":
                    during_aplay.append((dict(cset_state), power_file.read_text(encoding="utf-8").strip()))
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if cmd[0] == "arecord":
                    during_record.append((dict(cset_state), power_file.read_text(encoding="utf-8").strip()))
                    aud_mod.generate_sine_wav(
                        pathlib.Path(cmd[-1]), freq_hz=880.0, duration_s=0.05, amplitude=0.4
                    )
                    return mock.Mock(returncode=0, stdout="", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            def fake_popen(cmd, *_args, **_kwargs):
                popen_calls.append(list(cmd))
                popen_power.append(power_file.read_text(encoding="utf-8").strip())
                aud_mod.generate_sine_wav(
                    pathlib.Path(cmd[-1]), freq_hz=880.0, duration_s=0.05, amplitude=0.4
                )
                proc = mock.Mock()
                proc.wait.return_value = 0
                proc.poll.return_value = 0
                return proc

            with (
                mock.patch.object(aud_mod, "XUN_SDW_POWER_CONTROL_GLOB", glob_pat),
                mock.patch.object(aud_mod.shutil, "which", side_effect=lambda name: name),
                mock.patch.object(aud_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(aud_mod.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(aud_mod.time, "sleep", lambda _sec: None),
            ):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-xun")
                aplay_cmds = [c for c in calls if c[0] == "aplay"]
                self.assertEqual(aplay_cmds, [["aplay", "-D", "hw:0,0", str(wav)]])
                self.assertEqual(cset_state, initial)
                self.assertEqual(during_aplay[-1][0]["RX_RX0 Digital Volume"], "84")
                self.assertEqual(during_aplay[-1][0]["RX_RX2 Digital Volume"], "84")
                self.assertEqual(during_aplay[-1][1], "auto")
                self.assertEqual(power_file.read_text(encoding="utf-8").strip(), "auto")

                calls.clear()
                aud_mod.play_audio_file(wav, card=0, backend="qcom-xun", digital_volume=30)
                self.assertEqual(during_aplay[-1][0]["RX_RX0 Digital Volume"], "30")
                self.assertEqual(during_aplay[-1][0]["RX_RX2 Digital Volume"], "30")
                self.assertEqual(cset_state, initial)

                calls.clear()
                aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", duration_s=1)
                arecord_cmds = [c for c in calls if c[0] == "arecord"]
                self.assertEqual(len(arecord_cmds), 1)
                self.assertEqual(
                    arecord_cmds[0],
                    [
                        "arecord",
                        "-D",
                        "hw:0,1",
                        "-f",
                        "S16_LE",
                        "-r",
                        "48000",
                        "-c",
                        "2",
                        "-d",
                        "1",
                        str(rec_out),
                    ],
                )
                self.assertEqual(during_record[-1][1], "on")
                during_cap = during_record[-1][0]
                self.assertEqual(during_cap["TX DEC0 MUX"], "SWR_MIC")
                self.assertEqual(during_cap["TX SMIC MUX0"], "SWR_MIC0")
                self.assertEqual(during_cap["TX_AIF1_CAP Mixer DEC0"], "1")
                self.assertEqual(during_cap["TX_DEC0 Volume"], "100")
                self.assertEqual(during_cap["ADC1_MIXER Switch"], "1")
                self.assertEqual(during_cap["ADC1 Switch"], "1")
                self.assertEqual(during_cap["MultiMedia2 Mixer TX_CODEC_DMA_TX_3"], "1")
                self.assertEqual(power_file.read_text(encoding="utf-8").strip(), "auto")
                self.assertEqual(cset_state, initial)

                calls.clear()
                res = aud_mod.run_loopback_test(0, backend="qcom-xun")
                self.assertEqual(len(popen_calls), 1)
                self.assertEqual(popen_calls[0][0], "arecord")
                self.assertIn("hw:0,1", popen_calls[0])
                self.assertEqual(popen_power[-1], "on")
                aplay_loop = [c for c in calls if c[0] == "aplay"]
                self.assertEqual(len(aplay_loop), 1)
                self.assertIn("hw:0,0", aplay_loop[0])
                self.assertEqual(power_file.read_text(encoding="utf-8").strip(), "auto")
                self.assertEqual(cset_state, initial)
                self.assertGreater(float(res["snr_ratio"]), 3.0)

                def failing_arecord(cmd, **kwargs):
                    if cmd[0] == "arecord":
                        during_record.append(
                            (dict(cset_state), power_file.read_text(encoding="utf-8").strip())
                        )
                        return mock.Mock(returncode=1, stdout="", stderr="arecord failed")
                    return fake_run(cmd, **kwargs)

                with mock.patch.object(aud_mod.subprocess, "run", side_effect=failing_arecord):
                    with self.assertRaises(RuntimeError):
                        aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", duration_s=1)
                self.assertEqual(during_record[-1][1], "on")
                self.assertEqual(power_file.read_text(encoding="utf-8").strip(), "auto")
                self.assertEqual(cset_state, initial)

                def interrupting_arecord(cmd, **kwargs):
                    if cmd[0] == "arecord":
                        during_record.append(
                            (dict(cset_state), power_file.read_text(encoding="utf-8").strip())
                        )
                        raise KeyboardInterrupt()
                    return fake_run(cmd, **kwargs)

                with mock.patch.object(aud_mod.subprocess, "run", side_effect=interrupting_arecord):
                    with self.assertRaises(KeyboardInterrupt):
                        aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", duration_s=1)
                self.assertEqual(during_record[-1][1], "on")
                self.assertEqual(power_file.read_text(encoding="utf-8").strip(), "auto")
                self.assertEqual(cset_state, initial)

                calls.clear()
                with mock.patch.object(aud_mod, "XUN_SDW_POWER_CONTROL_GLOB", str(root / "missing")):
                    with self.assertRaisesRegex(RuntimeError, "SoundWire"):
                        aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", duration_s=5)
                with mock.patch.object(pathlib.Path, "write_text", side_effect=PermissionError) as write:
                    with self.assertRaisesRegex(RuntimeError, "sudo"):
                        aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", duration_s=5)
                    write.assert_called_once_with("on", encoding="utf-8")
                self.assertFalse(calls)  # No mixer changes or PCM I/O on failure.
                self.assertEqual(power_file.read_text(encoding="utf-8"), "auto")

                power_file.write_text("on", encoding="utf-8")
                with mock.patch.object(pathlib.Path, "write_text") as write:
                    aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", duration_s=5)
                    write.assert_not_called()
                self.assertTrue(any(c[0] == "arecord" for c in calls))
                self.assertEqual(cset_state, initial)

    def test_qcom_xun_rejects_unsupported_flags(self) -> None:
        import contextlib
        import io
        import json
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            wav = root / "test.wav"
            rec_out = root / "rec.wav"
            aud_mod.generate_sine_wav(wav, freq_hz=880.0, duration_s=0.1, amplitude=0.3)

            with self.assertRaisesRegex(ValueError, "qcom-xun"):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-xun", output="top")
            with self.assertRaisesRegex(ValueError, "qcom-xun"):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-xun", amp_gain=12)
            with self.assertRaisesRegex(ValueError, "qcom-xun"):
                aud_mod.play_audio_file(wav, card=0, backend="qcom-xun", digital_volume=125)
            with self.assertRaisesRegex(ValueError, "qcom-xun"):
                aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", mics=(0, -1, -1, -1))
            with self.assertRaisesRegex(ValueError, "qcom-xun"):
                aud_mod.record_audio_file(rec_out, card=0, backend="qcom-xun", soft_gain_db=6)
            with self.assertRaisesRegex(ValueError, "qcom-xun"):
                aud_mod.run_loopback_test(0, backend="qcom-xun", amp_gain=12)

            for cli_argv in (
                ["play", str(wav), "--output", "bottom"],
                ["play", str(wav), "--gain", "18"],
                ["play", str(wav), "--volume", "125"],
                ["tone", "--output", "top"],
                ["tone", "--gain", "10"],
                ["tone", "--volume", "200"],
                ["record", "-o", str(rec_out), "--mics", "0,1"],
                ["record", "-o", str(rec_out), "--gain-db", "6"],
                ["loopback-test", "--gain", "16"],
            ):
                err = io.StringIO()
                with (
                    mock.patch.object(aud_mod, "detect_audio_card", return_value=(0, "qcom-xun")),
                    contextlib.redirect_stderr(err),
                ):
                    rc = aud_mod.main(cli_argv)
                self.assertEqual(rc, 1, msg=f"expected rc=1 for {cli_argv}")
                self.assertIn("qcom-xun", err.getvalue())

            buf = io.StringIO()
            fake_pcm = (
                "00-00: MultiMedia1 (*) : : playback 1\n"
                "00-01: MultiMedia2 (*) : : capture 1\n"
            )
            with (
                mock.patch.object(aud_mod, "detect_audio_card", return_value=(0, "qcom-xun")),
                mock.patch.object(aud_mod.pathlib.Path, "read_text", return_value=fake_pcm),
                contextlib.redirect_stdout(buf),
            ):
                rc = aud_mod.main(["status", "--json"])
            self.assertEqual(rc, 0)
            st = json.loads(buf.getvalue())
            self.assertEqual(st["card"], 0)
            self.assertEqual(st["backend"], "qcom-xun")
            self.assertEqual(st["playback_device"], "hw:0,0")
            self.assertEqual(st["capture_device"], "hw:0,1")
            self.assertTrue(st["capture_supported"])
            self.assertEqual(st["speaker_amp"], "fs1815")
            self.assertEqual(st["pcm_streams"], 2)


class TestHeadlessHaptics(unittest.TestCase):
    def test_gain_and_pattern_parsing(self) -> None:
        self.assertEqual(hap_mod.gain_percent_to_dig_scale(100), 0)
        self.assertEqual(hap_mod.gain_percent_to_dig_scale(80), 20)
        self.assertEqual(hap_mod.gain_percent_to_dig_scale(1), 99)
        with self.assertRaises(ValueError):
            hap_mod.gain_percent_to_dig_scale(0)
        with self.assertRaises(ValueError):
            hap_mod.gain_percent_to_dig_scale(101)

        self.assertEqual(hap_mod.parse_pattern("double"), [25, 70, 25])
        self.assertEqual(hap_mod.parse_pattern("40, 100, 60"), [40, 100, 60])
        with self.assertRaises(ValueError):
            hap_mod.parse_pattern("0,50")
        with self.assertRaises(ValueError):
            hap_mod.parse_pattern("")

    def test_sysfs_info_and_trigger_against_mock_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dev = root / "8-0043"
            led = root / "vibrator"
            dev.mkdir()
            led.mkdir()
            (led / "device").symlink_to(dev)
            (led / "state").write_text("0\n", encoding="utf-8")
            (led / "duration").write_text("0\n", encoding="utf-8")
            (led / "activate").write_text("0\n", encoding="utf-8")
            (dev / "fw_rev").write_text("10.7.9\n", encoding="utf-8")
            (dev / "num_waves").write_text("11\n", encoding="utf-8")
            (dev / "dig_scale").write_text("0\n", encoding="utf-8")
            (dev / "cp_dig_scale").write_text("0\n", encoding="utf-8")
            (dev / "cp_trigger_index").write_text("0\n", encoding="utf-8")
            (dev / "cp_trigger_duration").write_text("20\n", encoding="utf-8")

            info = hap_mod.read_haptics_info(led)
            self.assertEqual(info["fw_rev"], "10.7.9")
            self.assertEqual(info["num_waves"], "11")

            hap_mod.trigger_buzz(15, gain_percent=75, led_dir=led, wait=False)
            self.assertEqual((dev / "dig_scale").read_text(encoding="utf-8").strip(), "25")
            self.assertEqual((led / "state").read_text(encoding="utf-8").strip(), "1")
            self.assertEqual((led / "duration").read_text(encoding="utf-8").strip(), "15")
            self.assertEqual((led / "activate").read_text(encoding="utf-8").strip(), "1")

            # trigger_effect enforces finite duration and clears activate=0 in finally
            (dev / "cp_trigger_duration").write_text("480\n", encoding="utf-8")
            hap_mod.trigger_effect(2, gain_percent=90, led_dir=led)
            self.assertEqual((dev / "cp_dig_scale").read_text(encoding="utf-8").strip(), "10")
            self.assertEqual((dev / "cp_trigger_index").read_text(encoding="utf-8").strip(), "2")
            self.assertEqual((led / "activate").read_text(encoding="utf-8").strip(), "0")

            with self.assertRaises(ValueError):
                hap_mod.trigger_effect(0, led_dir=led)
            with self.assertRaises(ValueError):
                hap_mod.trigger_effect(11, led_dir=led)

            # Aliases to the same hardware device must resolve to the exact same lock file
            alias_link = root / "vib_symlink"
            alias_link.symlink_to(led)
            alias_dir = root / "vib_wrapper"
            alias_dir.mkdir()
            (alias_dir / "device").symlink_to(dev)
            lock_direct = hap_mod._resolve_lock_path(led)
            self.assertEqual(hap_mod._resolve_lock_path(alias_link), lock_direct)
            self.assertEqual(hap_mod._resolve_lock_path(alias_dir), lock_direct)

            # Default LED path and equivalent lexical variants map to DEFAULT_LOCK_PATH
            self.assertEqual(
                hap_mod._resolve_lock_path(pathlib.Path(str(hap_mod.DEFAULT_LED_DIR) + "/")),
                hap_mod.DEFAULT_LOCK_PATH,
            )

    @staticmethod
    def _encode_bitmap_64(bits: list[int]) -> str:
        if not bits:
            return "0"
        mask = 0
        for b in bits:
            mask |= 1 << b
        max_word = max(bits) // 64
        words = [(mask >> (w * 64)) & ((1 << 64) - 1) for w in range(max_word, -1, -1)]
        return " ".join(f"{w:x}" for w in words)

    @classmethod
    def _make_fake_cs40l26_tree(
        cls,
        root: pathlib.Path,
        event_name: str = "event3",
        device_name: str = "cs40l26_input",
        *,
        ev_bits: list[int] | None = None,
        ff_bits: list[int] | None = None,
        with_sysfs: bool = True,
    ) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path]:
        input_sysfs = root / "sys_input"
        dev_input = root / "dev_input"
        input_sysfs.mkdir(exist_ok=True)
        dev_input.mkdir(exist_ok=True)

        i2c_dev = root / "devices" / f"i2c-{event_name}"
        input_dev = i2c_dev / "input" / f"input_{event_name}"
        cap_dir = input_dev / "capabilities"
        cap_dir.mkdir(parents=True, exist_ok=True)
        (input_dev / "name").write_text(f"{device_name}\n", encoding="utf-8")
        (input_dev / "device").symlink_to(i2c_dev)

        ev_list = [0, hap_mod.EV_FF] if ev_bits is None else ev_bits
        ff_list = [hap_mod.FF_PERIODIC, hap_mod.FF_SINE, hap_mod.FF_CUSTOM, hap_mod.FF_GAIN] if ff_bits is None else ff_bits
        (cap_dir / "ev").write_text(cls._encode_bitmap_64(ev_list) + "\n", encoding="utf-8")
        (cap_dir / "ff").write_text(cls._encode_bitmap_64(ff_list) + "\n", encoding="utf-8")

        if with_sysfs:
            def_dir = i2c_dev / "default"
            cal_dir = i2c_dev / "calibration"
            def_dir.mkdir(exist_ok=True)
            cal_dir.mkdir(exist_ok=True)
            (def_dir / "fw_rev").write_text("07.03.00\n", encoding="utf-8")
            (def_dir / "num_waves").write_text("18\n", encoding="utf-8")
            (def_dir / "vibe_state").write_text("0\n", encoding="utf-8")
            (def_dir / "die_temp").write_text("312\n", encoding="utf-8")
            (def_dir / "f0_offset").write_text("12\n", encoding="utf-8")
            (def_dir / "dsp_state").write_text("2\n", encoding="utf-8")
            (def_dir / "owt_free_space").write_text("4096\n", encoding="utf-8")
            (cal_dir / "f0_stored").write_text("0x00280000\n", encoding="utf-8")
            (cal_dir / "redc_stored").write_text("0x00112233\n", encoding="utf-8")

        ev_entry = input_sysfs / event_name
        ev_entry.mkdir(exist_ok=True)
        (ev_entry / "device").symlink_to(input_dev)

        dev_node = dev_input / event_name
        dev_node.write_text("", encoding="utf-8")
        return input_sysfs, dev_input, dev_node, i2c_dev

    def test_cs40l26_ff_abi_and_effect_builders(self) -> None:
        self.assertNotIn(b"\r", HAPTICS_PATH.read_bytes(), "CRLF detected in haptics-ctl")
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(hap_mod.FFEffect), 48)
            self.assertEqual(hap_mod.EVIOCSFF, 0x40304580)
        self.assertEqual(hap_mod.EVIOCRMFF, 0x40044581)

        # Gain conversions
        self.assertEqual(hap_mod.gain_percent_to_ff_magnitude(100), 0x7FFF)
        self.assertEqual(hap_mod.gain_percent_to_ff_magnitude(50), round(0x7FFF * 0.5))
        self.assertEqual(hap_mod.gain_percent_to_ff_gain(100), 0xFFFF)
        self.assertEqual(hap_mod.gain_percent_to_ff_gain(50), round(0xFFFF * 0.5))
        for bad in (0, -1, 101):
            with self.assertRaises(ValueError):
                hap_mod.gain_percent_to_ff_magnitude(bad)
            with self.assertRaises(ValueError):
                hap_mod.gain_percent_to_ff_gain(bad)

        # FF_SINE timed buzz MUST use FF_PERIODIC (cs40l26 clears FF_RUMBLE!)
        sine = hap_mod.build_ff_sine_effect(125, gain_percent=80)
        self.assertEqual(sine.type, hap_mod.FF_PERIODIC)
        self.assertNotEqual(sine.type, hap_mod.FF_RUMBLE)
        self.assertEqual(sine.id, -1)
        self.assertEqual(sine.replay.length, 125)
        self.assertEqual(sine.u.periodic.waveform, hap_mod.FF_SINE)
        self.assertGreater(sine.u.periodic.period, 0)
        self.assertEqual(sine.u.periodic.magnitude, hap_mod.gain_percent_to_ff_magnitude(80))
        self.assertEqual(sine.u.periodic.custom_len, 0)

        # FF_CUSTOM waveform effect passes [bank, index] via custom_data
        eff, buf = hap_mod.build_ff_custom_effect(1, 7)
        self.assertEqual(eff.type, hap_mod.FF_PERIODIC)
        self.assertEqual(eff.id, -1)
        self.assertEqual(eff.u.periodic.waveform, hap_mod.FF_CUSTOM)
        self.assertEqual(eff.u.periodic.custom_len, 2)
        self.assertEqual((buf[0], buf[1]), (1, 7))
        self.assertEqual((eff.u.periodic.custom_data[0], eff.u.periodic.custom_data[1]), (1, 7))

        # Bank parsing
        self.assertEqual(hap_mod.parse_bank("ram"), 0)
        self.assertEqual(hap_mod.parse_bank("rom"), 1)
        self.assertEqual(hap_mod.parse_bank("owt"), 2)
        self.assertEqual(hap_mod.parse_bank("3"), 3)
        with self.assertRaises(ValueError):
            hap_mod.parse_bank("invalid")

    def test_cs40l26_discovery_autodetect_and_sysfs_info(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # Non-FF device and unrelated USB gamepad with EV_FF (no cs40l26 name or sysfs)
            self._make_fake_cs40l26_tree(root, "event0", "da9188-onkey", ev_bits=[0, 1], ff_bits=[], with_sysfs=False)
            self._make_fake_cs40l26_tree(
                root,
                "event1",
                "Xbox USB Gamepad",
                ev_bits=[0, hap_mod.EV_FF],
                ff_bits=[hap_mod.FF_RUMBLE, hap_mod.FF_PERIODIC],
                with_sysfs=False,
            )
            input_sysfs, dev_input, cs_dev, _ = self._make_fake_cs40l26_tree(root, "event4", "cs40l26_input")

            found = hap_mod.find_cs40l26_input_device(input_sysfs=input_sysfs, dev_input=dev_input, word_bits=64)
            self.assertEqual(found, cs_dev)

            # Auto-detect selects cs40l26 when LED dir absent, cs40l2x when LED dir present
            missing_led = root / "no_vibrator"
            self.assertEqual(
                hap_mod.detect_backend(missing_led, input_sysfs=input_sysfs, dev_input=dev_input, word_bits=64),
                "cs40l26",
            )
            present_led = root / "vibrator_led"
            present_led.mkdir()
            self.assertEqual(
                hap_mod.detect_backend(present_led, input_sysfs=input_sysfs, dev_input=dev_input, word_bits=64),
                "cs40l2x",
            )
            self.assertEqual(
                hap_mod.detect_backend(present_led, input_dev=cs_dev, input_sysfs=input_sysfs, dev_input=dev_input),
                "cs40l26",
            )

            # Info reads both default/ and calibration/ groups and FF capabilities
            info = hap_mod.read_cs40l26_info(cs_dev, input_sysfs=input_sysfs, dev_input=dev_input, word_bits=64)
            self.assertEqual(info["backend"], "cs40l26")
            self.assertEqual(info["device_name"], "cs40l26_input")
            self.assertEqual(info["fw_rev"], "07.03.00")
            self.assertEqual(info["num_waves"], "18")
            self.assertEqual(info["vibe_state"], "0")
            self.assertEqual(info["die_temp"], "312")
            self.assertEqual(info["f0_offset"], "12")
            self.assertEqual(info["dsp_state"], "2")
            self.assertEqual(info["owt_free_space"], "4096")
            self.assertEqual(info["f0_stored"], "0x00280000")
            self.assertEqual(info["redc_stored"], "0x00112233")
            self.assertIn("FF_PERIODIC", info["ff_capabilities"])
            self.assertIn("FF_CUSTOM", info["ff_capabilities"])
            self.assertNotIn("FF_RUMBLE", info["ff_capabilities"])

    def test_cs40l26_buzz_effect_stop_and_cleanup_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            input_sysfs, dev_input, cs_dev, _ = self._make_fake_cs40l26_tree(root, "event2", "cs40l26_input")

            ioctls: list[tuple[int, object]] = []
            writes: list[tuple[int, int, int]] = []
            sleeps: list[float] = []
            closed: list[int] = []

            def fake_open(_path: str, _flags: int) -> int:
                return 42

            def fake_ioctl(fd: int, req: int, arg: object) -> int:
                self.assertEqual(fd, 42)
                if req == hap_mod.EVIOCSFF:
                    assert isinstance(arg, hap_mod.FFEffect)
                    # Snapshot fields and simulate kernel assigning effect id = 3
                    snapshot = {
                        "type": arg.type,
                        "waveform": arg.u.periodic.waveform,
                        "length": arg.replay.length,
                        "magnitude": arg.u.periodic.magnitude,
                        "custom_len": arg.u.periodic.custom_len,
                        "custom_data": (
                            (arg.u.periodic.custom_data[0], arg.u.periodic.custom_data[1])
                            if arg.u.periodic.custom_len == 2
                            else None
                        ),
                    }
                    arg.id = 3
                    ioctls.append((req, snapshot))
                else:
                    ioctls.append((req, arg))
                return 0

            def fake_write(fd: int, data: bytes) -> int:
                self.assertEqual(fd, 42)
                self.assertEqual(len(data), hap_mod.INPUT_EVENT_SIZE)
                _sec, _usec, ev_type, code, value = struct.unpack(hap_mod.INPUT_EVENT_FMT, data)
                writes.append((ev_type, code, value))
                return len(data)

            # 1. Timed buzz via FF_PERIODIC + FF_SINE
            eid = hap_mod.cs40l26_trigger_buzz(
                80,
                gain_percent=75,
                event_dev=cs_dev,
                wait=True,
                input_sysfs=input_sysfs,
                dev_input=dev_input,
                ioctl_fn=fake_ioctl,
                open_fn=fake_open,
                write_fn=fake_write,
                close_fn=closed.append,
                sleep_fn=sleeps.append,
            )
            self.assertEqual(eid, 3)
            self.assertEqual(len(ioctls), 2)
            self.assertEqual(ioctls[0][0], hap_mod.EVIOCSFF)
            self.assertEqual(ioctls[0][1]["type"], hap_mod.FF_PERIODIC)
            self.assertEqual(ioctls[0][1]["waveform"], hap_mod.FF_SINE)
            self.assertEqual(ioctls[0][1]["length"], 80)
            self.assertEqual(ioctls[0][1]["magnitude"], hap_mod.gain_percent_to_ff_magnitude(75))
            # EVIOCRMFF passes effect_id by value as int!
            self.assertEqual(ioctls[1], (hap_mod.EVIOCRMFF, 3))
            self.assertEqual(
                writes,
                [
                    (hap_mod.EV_FF, hap_mod.FF_GAIN, 0xFFFF),
                    (hap_mod.EV_FF, 3, 1),
                    (hap_mod.EV_FF, 3, 0),
                ],
            )
            self.assertEqual(len(sleeps), 1)
            self.assertAlmostEqual(sleeps[0], 0.11, places=4)
            self.assertEqual(closed, [42])

            # 2. Waveform effect via FF_PERIODIC + FF_CUSTOM ([bank, index])
            ioctls.clear()
            writes.clear()
            sleeps.clear()
            closed.clear()
            eid2 = hap_mod.cs40l26_trigger_effect(
                5,
                gain_percent=60,
                bank="rom",
                duration_ms=90,
                event_dev=cs_dev,
                wait=True,
                input_sysfs=input_sysfs,
                dev_input=dev_input,
                ioctl_fn=fake_ioctl,
                open_fn=fake_open,
                write_fn=fake_write,
                close_fn=closed.append,
                sleep_fn=sleeps.append,
            )
            self.assertEqual(eid2, 3)
            self.assertEqual(ioctls[0][1]["type"], hap_mod.FF_PERIODIC)
            self.assertEqual(ioctls[0][1]["waveform"], hap_mod.FF_CUSTOM)
            self.assertEqual(ioctls[0][1]["custom_len"], 2)
            self.assertEqual(ioctls[0][1]["custom_data"], (1, 5))
            self.assertEqual(ioctls[1], (hap_mod.EVIOCRMFF, 3))
            self.assertEqual(
                writes,
                [
                    (hap_mod.EV_FF, hap_mod.FF_GAIN, hap_mod.gain_percent_to_ff_gain(60)),
                    (hap_mod.EV_FF, 3, 1),
                    (hap_mod.EV_FF, 3, 0),
                ],
            )
            self.assertAlmostEqual(sleeps[0], 0.12, places=4)
            self.assertEqual(closed, [42])

            # RAM bank enforces default/num_waves upper bound (18 -> 0..17)
            with self.assertRaises(ValueError):
                hap_mod.cs40l26_trigger_effect(
                    18,
                    bank="ram",
                    event_dev=cs_dev,
                    input_sysfs=input_sysfs,
                    dev_input=dev_input,
                    ioctl_fn=fake_ioctl,
                    open_fn=fake_open,
                    write_fn=fake_write,
                    close_fn=closed.append,
                    sleep_fn=sleeps.append,
                )

            # Interrupt during sleep still stops, erases via EVIOCRMFF, and closes fd
            ioctls.clear()
            writes.clear()
            closed.clear()

            def boom(_sec: float) -> None:
                raise KeyboardInterrupt()

            with self.assertRaises(KeyboardInterrupt):
                hap_mod.cs40l26_trigger_buzz(
                    50,
                    event_dev=cs_dev,
                    wait=True,
                    ioctl_fn=fake_ioctl,
                    open_fn=fake_open,
                    write_fn=fake_write,
                    close_fn=closed.append,
                    sleep_fn=boom,
                )
            self.assertEqual(ioctls[-1], (hap_mod.EVIOCRMFF, 3))
            self.assertEqual(writes[-1], (hap_mod.EV_FF, 3, 0))
            self.assertEqual(closed, [42])

            # cs40l26_stop_haptics mutes via FF_GAIN = 0
            writes.clear()
            closed.clear()
            hap_mod.cs40l26_stop_haptics(
                cs_dev,
                open_fn=fake_open,
                write_fn=fake_write,
                close_fn=closed.append,
            )
            self.assertEqual(writes, [(hap_mod.EV_FF, hap_mod.FF_GAIN, 0)])
            self.assertEqual(closed, [42])

    def test_morse_encoding_and_cli_subcommands(self) -> None:
        # "SOS" at unit_ms=50: ... (50,50,50,50,50) [150] --- (150,50,150,50,150) [150] ...
        sos = hap_mod.morse_to_pattern("sos", unit_ms=50)
        self.assertEqual(
            sos,
            [50, 50, 50, 50, 50, 150, 150, 50, 150, 50, 150, 150, 50, 50, 50, 50, 50],
        )
        # Word space = 7 * unit_ms
        hi = hap_mod.morse_to_pattern("E E", unit_ms=40)
        self.assertEqual(hi, [40, 280, 40])
        with self.assertRaises(ValueError):
            hap_mod.morse_to_pattern("   ")
        with self.assertRaises(ValueError):
            hap_mod.morse_to_pattern("E", unit_ms=5)
        with self.assertRaises(ValueError):
            hap_mod.morse_to_pattern("HELLO~")

        # Verify CLI status/click/morse dispatch on cs40l26
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            input_sysfs, dev_input, cs_dev, _ = self._make_fake_cs40l26_tree(root, "event5", "cs40l26_input")
            buf = io.StringIO()
            with (
                mock.patch.object(hap_mod, "DEFAULT_INPUT_SYSFS", input_sysfs),
                mock.patch.object(hap_mod, "DEFAULT_DEV_INPUT", dev_input),
                mock.patch.object(hap_mod, "read_cs40l26_info", return_value=hap_mod.read_cs40l26_info(cs_dev, input_sysfs=input_sysfs, dev_input=dev_input, word_bits=64)),
                contextlib.redirect_stdout(buf),
            ):
                rc = hap_mod.main(["--backend", "cs40l26", "--input-dev", str(cs_dev), "status", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["backend"], "cs40l26")
            self.assertEqual(parsed["fw_rev"], "07.03.00")

            buzz_calls: list[tuple[int, int]] = []
            with mock.patch.object(
                hap_mod,
                "cs40l26_trigger_buzz",
                side_effect=lambda dur, **kw: buzz_calls.append((dur, kw["gain_percent"])) or 1,
            ):
                self.assertEqual(
                    hap_mod.main(["--backend", "cs40l26", "--input-dev", str(cs_dev), "click", "--gain", "90"]),
                    0,
                )
            self.assertEqual(buzz_calls, [(25, 90)])

            morse_calls: list[tuple[int, int]] = []
            with (
                mock.patch.object(
                    hap_mod,
                    "cs40l26_trigger_buzz",
                    side_effect=lambda dur, **kw: morse_calls.append((dur, kw["gain_percent"])) or 1,
                ),
                mock.patch.object(hap_mod.time, "sleep"),
            ):
                self.assertEqual(
                    hap_mod.main(["--backend", "cs40l26", "--input-dev", str(cs_dev), "morse", "ET", "--unit", "40", "--gain", "70"]),
                    0,
                )
            self.assertEqual(morse_calls, [(40, 70), (120, 70)])


if __name__ == "__main__":
    unittest.main()
