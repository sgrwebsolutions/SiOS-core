"""Unit tests for Stage 5 offline voice stack (TTS, style blending, fallback, STT, manifest)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sios.models import fetch_voice_model, load_voice_manifest
from sios.voice.config import (
    FEMALE_PRESET,
    MALE_PRESET,
    PIPER_CLEAN_VOICES,
    VoiceSettings,
    load_voice_settings,
    save_voice_settings,
)
from sios.voice.stt import WakeWordHook, select_stt_engine
from sios.voice.tts import blend_style_vectors, comfort_threads, find_piper_model_path, select_tts_engine


class TestVoiceStage5(unittest.TestCase):
    def test_presets_match_owner_choices(self) -> None:
        self.assertEqual(MALE_PRESET.supertonic_weights, {"M5": 1.0})
        self.assertAlmostEqual(MALE_PRESET.supertonic_speed, 0.95)
        self.assertEqual(MALE_PRESET.piper_voice, "en_US-joe-medium")

        self.assertEqual(FEMALE_PRESET.supertonic_weights, {"F3": 2.0, "F5": 1.0})
        self.assertAlmostEqual(FEMALE_PRESET.supertonic_speed, 0.88)
        self.assertEqual(FEMALE_PRESET.piper_voice, "en_US-kristin-medium")

    def test_style_blending_2x_f3_plus_1x_f5(self) -> None:
        f3 = {"ttl": [[3.0, 6.0], [9.0, 12.0]], "dp": [3.0, 0.0]}
        f5 = {"ttl": [[0.0, 3.0], [0.0, 6.0]], "dp": [0.0, 9.0]}
        blended = blend_style_vectors([(f3, 2.0), (f5, 1.0)])
        self.assertAlmostEqual(blended["ttl"][0][0], 2.0)
        self.assertAlmostEqual(blended["ttl"][0][1], 5.0)
        self.assertAlmostEqual(blended["ttl"][1][0], 6.0)
        self.assertAlmostEqual(blended["ttl"][1][1], 10.0)
        self.assertAlmostEqual(blended["dp"][0], 2.0)
        self.assertAlmostEqual(blended["dp"][1], 3.0)

    def test_style_blending_rejects_invalid_weights(self) -> None:
        with self.assertRaises(ValueError):
            blend_style_vectors([])
        with self.assertRaises(ValueError):
            blend_style_vectors([({"ttl": [1.0], "dp": [1.0]}, -1.0)])
        with self.assertRaises(ValueError):
            blend_style_vectors([({"ttl": [1.0], "dp": [1.0]}, 0.0)])

    def test_tts_engine_selection_and_fallback(self) -> None:
        both = {"supertonic", "piper"}
        s = VoiceSettings(enabled=True, engine="auto")
        # Capable PC -> Supertonic
        self.assertEqual(select_tts_engine(s, ram_gb=8.0, comfort_mode="balanced", available=both), "supertonic")
        # Weak PC (<4 GB) -> Piper fallback
        self.assertEqual(select_tts_engine(s, ram_gb=2.0, comfort_mode="balanced", available=both), "piper")
        # Quiet mode on modest PC (<6 GB) -> Piper fallback
        self.assertEqual(select_tts_engine(s, ram_gb=4.0, comfort_mode="quiet", available=both), "piper")
        # Supertonic missing -> Piper fallback
        self.assertEqual(select_tts_engine(s, ram_gb=16.0, comfort_mode="turbo", available={"piper"}), "piper")
        # Disabled -> off
        self.assertEqual(select_tts_engine(VoiceSettings(enabled=False), ram_gb=16.0, available=both), "off")
        self.assertEqual(select_tts_engine(VoiceSettings(engine="off"), ram_gb=16.0, available=both), "off")

    def test_piper_clean_license_allowlist_enforced(self) -> None:
        self.assertEqual(set(PIPER_CLEAN_VOICES.keys()), {"en_US-joe-medium", "en_US-kristin-medium"})
        with self.assertRaises(ValueError):
            find_piper_model_path("en_US-ryan-high")

    def test_stt_selection_and_wake_word_default_off(self) -> None:
        s = VoiceSettings()
        self.assertFalse(s.wake_word_enabled)
        self.assertEqual(
            select_stt_engine(s, ram_gb=8.0, comfort_mode="balanced", available={"faster-whisper", "vosk"}),
            ("faster-whisper", "base.en"),
        )
        self.assertEqual(
            select_stt_engine(s, ram_gb=4.0, comfort_mode="quiet", available={"faster-whisper", "vosk"}),
            ("faster-whisper", "tiny.en"),
        )
        self.assertEqual(
            select_stt_engine(s, ram_gb=1.5, comfort_mode="balanced", available={"faster-whisper", "vosk"}),
            ("vosk", "vosk-model-small-en-us-0.15"),
        )
        # Wake word hook is off by default
        fired = []
        hook = WakeWordHook(enabled=False)
        hook.on_wake(lambda: fired.append(True))
        self.assertFalse(hook.feed_transcript("hey sios open documents"))
        self.assertEqual(fired, [])
        hook_on = WakeWordHook(enabled=True)
        hook_on.on_wake(lambda: fired.append(True))
        self.assertTrue(hook_on.feed_transcript("Hey SiOS, play Cyberpunk"))
        self.assertEqual(fired, [True])

    def test_settings_persistence_and_speed_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = tmp
            try:
                saved = save_voice_settings(VoiceSettings(gender="female", speed=2.5, enabled=True))
                self.assertEqual(saved.gender, "female")
                self.assertEqual(saved.speed, 1.5)  # clamped
                loaded = load_voice_settings()
                self.assertEqual(loaded.gender, "female")
                self.assertEqual(loaded.speed, 1.5)
                self.assertAlmostEqual(loaded.effective_supertonic_speed(), round(0.88 * 1.5, 3))
            finally:
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old

    def test_comfort_threads(self) -> None:
        self.assertEqual(comfort_threads("quiet", cpu_cores=8), 2)
        self.assertEqual(comfort_threads("balanced", cpu_cores=8), 4)
        self.assertEqual(comfort_threads("turbo", cpu_cores=8), 8)

    def test_voice_manifest_pinned_hashes(self) -> None:
        specs = load_voice_manifest()
        self.assertIn("supertonic-3", specs)
        self.assertIn("piper-en-clean", specs)
        st = specs["supertonic-3"]
        self.assertEqual(len(st.parts), 9)
        for p in st.parts:
            self.assertEqual(len(p.sha256), 64)
            self.assertTrue(p.url.startswith("https://huggingface.co/Supertone/supertonic-3/"))
        with tempfile.TemporaryDirectory() as tmp:
            res = fetch_voice_model("supertonic-3", dest_dir=Path(tmp), dry_run=True)
            self.assertEqual(res.status, "dry_run")
            res_off = fetch_voice_model(
                "supertonic-3", dest_dir=Path(tmp), online_check=lambda: False
            )
            self.assertEqual(res_off.status, "offline_fallback")
            self.assertTrue(res_off.retry_later)


if __name__ == "__main__":
    unittest.main()
