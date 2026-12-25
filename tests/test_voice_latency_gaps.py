"""ADR 0058 gap closure: earcon, reply-cache prewarm, streamed first clause, follow-up continuation."""

from __future__ import annotations

import io
import sys
import time
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sios.voice.config import VoiceSettings  # noqa: E402
from sios.voice.earcon import EARCON_DURATION_MS, earcon_wav_bytes  # noqa: E402
from sios.voice.pipeline import VoicePipeline  # noqa: E402
from sios.voice.stt import STTResult  # noqa: E402
from sios.voice.tts import split_first_clause  # noqa: E402


def _tone(ms: int, amp: int = 6000) -> bytes:
    import math
    import struct

    n = int(16000 * ms / 1000)
    return struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(n)])


def _silence(ms: int) -> bytes:
    return b"\x00\x00" * int(16 * ms)


class TestEarcon(unittest.TestCase):
    def test_earcon_is_short_and_subtle(self) -> None:
        self.assertLess(EARCON_DURATION_MS, 150)
        with wave.open(io.BytesIO(earcon_wav_bytes()), "rb") as wf:
            dur_ms = wf.getnframes() / wf.getframerate() * 1000
            frames = wf.readframes(wf.getnframes())
        self.assertLess(dur_ms, 150)
        import array

        samples = array.array("h")
        samples.frombytes(frames)
        self.assertLessEqual(max(abs(s) for s in samples), 6000)

    def test_settings_roundtrip(self) -> None:
        cfg = VoiceSettings(earcon_enabled=False, reply_prewarm_enabled=False).normalized()
        self.assertFalse(cfg.earcon_enabled)
        self.assertFalse(cfg.reply_prewarm_enabled)
        self.assertTrue(VoiceSettings().normalized().earcon_enabled)


class TestStreamingSplit(unittest.TestCase):
    def test_short_reply_not_split(self) -> None:
        self.assertIsNone(split_first_clause("Ready to play your music."))

    def test_long_reply_splits_on_clause(self) -> None:
        parts = split_first_clause("The update is ready to install. Please save your work before restarting.")
        self.assertIsNotNone(parts)
        assert parts is not None
        self.assertEqual(parts[0], "The update is")
        self.assertEqual(parts[1], "ready to install. Please save your work before restarting.")


class TestFollowUpContinuation(unittest.TestCase):
    def test_second_utterance_after_pause_is_processed(self) -> None:
        texts = ["Hey SiOS, play your music.", "Make it louder."]

        def stt(_pcm: bytes) -> STTResult:
            text = texts.pop(0) if texts else ""
            return STTResult(
                ok=bool(text), engine="stub", model="stub", text=text, language="en",
                latency_s=0.0, message="stub", device="cpu", in_memory=True,
            )

        spoken: list[str] = []
        pipe = VoicePipeline(
            VoiceSettings(enabled=True, wake_word_enabled=True, follow_up_window_s=6.0, reply_prewarm_enabled=False),
            stt_fn=stt,
            speak_fn=lambda t: spoken.append(t) or True,
            tier="strong",
        )
        pcm = _silence(300) + _tone(1400) + _silence(500) + _tone(800) + _silence(1200)
        res = pipe.process_pcm_stream(pcm, mode="wake", speak_reply=True)
        pipe.close()
        self.assertEqual(res.goal_id, "play_music")
        self.assertEqual(len(res.follow_up_turns), 1, res.to_dict())
        self.assertTrue(res.follow_up_turns[0]["used_follow_up"])
        self.assertIn("louder", res.follow_up_turns[0]["transcript"].lower())


class TestEarconInPipeline(unittest.TestCase):
    def setUp(self) -> None:
        from sios.voice import resident_tts

        resident_tts.POOL._cache.clear()
        resident_tts.POOL._cache_order.clear()

    def _run(self, **kw):
        def stt(_pcm: bytes) -> STTResult:
            return STTResult(ok=True, engine="stub", model="stub", text="Hey SiOS, play your music.",
                             language="en", latency_s=0.0, message="stub", device="cpu", in_memory=True)

        pipe = VoicePipeline(
            VoiceSettings(enabled=True, wake_word_enabled=True, reply_prewarm_enabled=False, **kw),
            stt_fn=stt,
            speak_fn=lambda _t: True,
            tier="strong",
        )
        pcm = _silence(300) + _tone(1400) + _silence(1200)
        res = pipe.process_pcm_stream(pcm, mode="wake", speak_reply=True)
        count = pipe.earcon_count
        pipe.close()
        return res, count

    def test_earcon_on_accepted_goal(self) -> None:
        res, count = self._run()
        self.assertEqual(res.goal_id, "play_music")
        self.assertTrue(res.earcon_played)
        self.assertEqual(count, 1)

    def test_earcon_setting_off(self) -> None:
        res, count = self._run(earcon_enabled=False)
        self.assertFalse(res.earcon_played)
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
