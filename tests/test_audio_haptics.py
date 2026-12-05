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
