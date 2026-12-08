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
