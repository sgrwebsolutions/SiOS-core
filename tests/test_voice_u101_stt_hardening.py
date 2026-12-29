"""Unit tests for Upgrade 101 (ADR 0177): wake-window spotting, command split, hallucination guards & bounded retries."""

from __future__ import annotations

import math
import struct
import unittest

from sios.voice.config import VoiceSettings
from sios.voice.pipeline import VoicePipeline
from sios.voice.stt import (
    STTPlan,
    STTResult,
    WakeSpotResult,
    check_stt_quality,
    detect_repetition_loop,
    repeat_prompt_for_language,
)
from sios.voice.wake import (
    estimate_wake_end_s,
    has_partial_wake_signal,
    wake_hotwords_for_phrase,
)


def _tone_pcm(tone_s: float = 0.55, silence_s: float = 0.85, amp: int = 12000, rate: int = 16000) -> bytes:
    lead = [0] * int(0.15 * rate)
    tone = [int(amp * math.sin(2.0 * math.pi * 440.0 * i / rate)) for i in range(int(tone_s * rate))]
    trail = [0] * int(silence_s * rate)
    samples = lead + tone + trail
    return struct.pack(f"<{len(samples)}h", *samples)


class TestU101HallucinationGuardsAndWakeHelpers(unittest.TestCase):
    def test_detect_repetition_loop_catches_word_and_ngram_loops(self) -> None:
        self.assertTrue(detect_repetition_loop("merci merci merci merci"))
        self.assertTrue(detect_repetition_loop("Salut SiOS Salut SiOS Salut SiOS"))
        self.assertTrue(detect_repetition_loop("play music now play music now"))
        self.assertFalse(detect_repetition_loop("Hey SiOS, play this song"))
        self.assertFalse(detect_repetition_loop("Salut SiOS, joue de la musique"))
        self.assertFalse(detect_repetition_loop("Привет СиОС, включи музыку"))

    def test_check_stt_quality_thresholds(self) -> None:
        self.assertEqual(check_stt_quality(""), (False, "empty"))
        self.assertEqual(check_stt_quality("... !!!"), (False, "empty"))
        self.assertEqual(check_stt_quality("hello world", compression_ratio=2.5), (False, "compression_ratio"))
        self.assertEqual(check_stt_quality("hello world", no_speech_prob=0.80), (False, "no_speech"))
        self.assertEqual(check_stt_quality("hello world", avg_logprob=-1.4), (False, "low_logprob"))
        self.assertEqual(check_stt_quality("oui oui oui oui"), (False, "repetition_loop"))
        self.assertEqual(
            check_stt_quality("Hey SiOS, open the browser", avg_logprob=-0.35, compression_ratio=1.1, no_speech_prob=0.05),
            (True, ""),
        )

    def test_partial_wake_signal_bounds_non_wake_speech(self) -> None:
        self.assertTrue(has_partial_wake_signal("Hey something garbled"))
        self.assertTrue(has_partial_wake_signal("Salut truc"))
        self.assertTrue(has_partial_wake_signal("Привет с яйц"))
        self.assertTrue(has_partial_wake_signal("SiOS open browser"))
        self.assertFalse(has_partial_wake_signal("The weather looks sunny outside today"))
        self.assertFalse(has_partial_wake_signal("Il fait très beau dehors"))
        self.assertFalse(has_partial_wake_signal("Сегодня отличная погода"))

    def test_wake_hotwords_and_word_timestamp_boundary(self) -> None:
        hw = wake_hotwords_for_phrase("hey sios", ("en", "fr", "ru"))
        self.assertIn("Hey SiOS", hw)
        self.assertIn("Salut SiOS", hw)
        self.assertIn("Привет СиОС", hw)
        words = [
            {"word": "Salut", "start": 0.0, "end": 0.52, "prob": 0.94},
            {"word": "SiOS,", "start": 0.52, "end": 0.96, "prob": 0.80},
            {"word": "ouvre", "start": 1.15, "end": 1.45, "prob": 0.95},
        ]
        self.assertAlmostEqual(estimate_wake_end_s(words), 0.96, places=2)

    def test_repeat_prompts_en_fr_ru(self) -> None:
        self.assertEqual(repeat_prompt_for_language("en"), "Sorry, say that again?")
        self.assertIn("répéter", repeat_prompt_for_language("fr"))
        self.assertIn("повтори", repeat_prompt_for_language("ru"))


class TestU101PipelineBoundedRetriesAndWorkerSplit(unittest.TestCase):
    def test_ordinary_non_wake_speech_triggers_zero_retries(self) -> None:
        calls = 0

        def fake_stt(_pcm: bytes) -> STTResult:
            nonlocal calls
            calls += 1
            return STTResult(True, "mock", "small", "The weather looks nice today.", "en", 0.02)

        pipe = VoicePipeline(
            VoiceSettings(enabled=True, wake_word_enabled=True),
            stt_fn=fake_stt,
            speak_fn=lambda _s: True,
        )
        try:
            res = pipe.process_pcm_stream(_tone_pcm(), mode="wake", speak_reply=False)
            self.assertFalse(res.ok)
            self.assertFalse(res.wake_triggered)
            self.assertEqual(res.route, "none")
            self.assertEqual(calls, 1, "Non-wake speech must not trigger extra STT retries")
        finally:
            pipe.close()

    def test_hallucination_loop_in_ptt_does_not_route_to_chat(self) -> None:
        calls = 0
        chat_calls: list[str] = []

        def fake_stt(_pcm: bytes) -> STTResult:
            nonlocal calls
            calls += 1
            return STTResult(True, "mock", "small", "merci merci merci merci", "fr", 0.02)

        pipe = VoicePipeline(
            VoiceSettings(enabled=True, wake_word_enabled=False),
            stt_fn=fake_stt,
            agent_fn=lambda t: (chat_calls.append(t) or "should-not-run"),
            speak_fn=lambda _s: True,
        )
        try:
            res = pipe.process_pcm_stream(_tone_pcm(), mode="ptt", speak_reply=False)
            self.assertFalse(res.ok)
            self.assertEqual(res.route, "none")
            self.assertEqual(calls, 2, "Should perform at most 1 targeted retry on hallucination")
            self.assertEqual(chat_calls, [], "Hallucinated garbage must never route to chat")
            self.assertIn("répéter", res.reply_text)
        finally:
            pipe.close()

    def test_worker_split_skips_command_decode_for_non_wake_and_splits_for_wake(self) -> None:
        class _FakeWorker:
            plan = STTPlan("faster-whisper", "small", "cpu", "int8", 4, "strong", "16gb", None, "test")

            def __init__(self) -> None:
                self.spot_calls = 0
                self.cmd_calls = 0
                self.next_spot: WakeSpotResult | None = None
                self.next_cmd: STTResult | None = None

            def spot_wake_pcm(self, _pcm: bytes, **_kw: object) -> WakeSpotResult:
                self.spot_calls += 1
                assert self.next_spot is not None
                return self.next_spot

            def transcribe_command_pcm(self, _pcm: bytes, **_kw: object) -> STTResult:
                self.cmd_calls += 1
                assert self.next_cmd is not None
                return self.next_cmd

            def close(self) -> None:
                pass

        worker = _FakeWorker()
        pipe = VoicePipeline(
            VoiceSettings(enabled=True, wake_word_enabled=True),
            agent_fn=lambda t: f"chat:{t}",
            speak_fn=lambda _s: True,
        )
        pipe._worker = worker  # type: ignore[assignment]
        try:
            # 1. Non-wake -> 1 spot call, 0 command calls
            worker.next_spot = WakeSpotResult(
                ok=True, matched=False, likely_wake=False, text="just talking", trailing_text="",
                language="en", language_probability=0.95, wake_end_s=0.0,
            )
            r_non = pipe.process_pcm_stream(_tone_pcm(), mode="wake", speak_reply=False)
            self.assertFalse(r_non.wake_triggered)
            self.assertEqual((worker.spot_calls, worker.cmd_calls), (1, 0))

            # 2. Wake + command -> 1 spot call + 1 command call
            worker.next_spot = WakeSpotResult(
                ok=True, matched=True, likely_wake=True, text="Salut SiOS", trailing_text="joue de la musique",
                language="fr", language_probability=0.96, wake_end_s=0.95,
            )
            worker.next_cmd = STTResult(True, "faster-whisper", "small", "joue de la musique", "fr", 0.1)
            r_wake = pipe.process_pcm_stream(_tone_pcm(tone_s=1.8), mode="wake", speak_reply=False)
            self.assertTrue(r_wake.ok)
            self.assertTrue(r_wake.wake_triggered)
            self.assertEqual(r_wake.language, "fr")
            self.assertEqual(r_wake.route, "goal")
            self.assertEqual(r_wake.goal_id, "play_music")
            self.assertEqual((worker.spot_calls, worker.cmd_calls), (2, 1))
        finally:
            pipe.close()


if __name__ == "__main__":
    unittest.main()
