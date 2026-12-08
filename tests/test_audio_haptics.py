#!/usr/bin/env python3
"""Unit tests for audio-ctl and haptics-ctl (cross-platform, no hardware required)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import tempfile
import unittest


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
                    "            time.sleep(2.0)\n"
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
                    "            time.sleep(2.0)\n"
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


if __name__ == "__main__":
    unittest.main()
