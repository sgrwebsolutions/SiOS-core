"""Unit & CI budget tests for Hands-Free Voice Polish (ADR 0057)."""

from __future__ import annotations

import math
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from sios.hardware import HardwareProfile
from sios.privacy.ledger import record_egress
from sios.privacy.receipt import build_weekly_receipt, verify_receipt
from sios.voice.config import FEMALE_PRESET, MALE_PRESET, VoiceSettings
from sios.voice.lang import detect_spoken_language, tts_language_support
from sios.voice.pipeline import VoicePipeline
from sios.voice.progress import SpokenProgressReporter, format_eta_phrase, format_progress_cue
from sios.voice.stt import STTResult
from sios.voice.tts import AudioPlaybackHandle, VoiceSynthesizer
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector
from sios.voice.wake import (
    ListeningState,
    match_wake_phrase,
    measure_false_wake_rate,
    select_wake_policy,
)


def _tone_pcm(duration_s: float, freq_hz: float = 440.0, amp: int = 8000, sr: int = 16000) -> bytes:
    n = int(sr * duration_s)
    samples = [int(amp * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


def _silence_pcm(duration_s: float, sr: int = 16000) -> bytes:
    return b"\x00\x00" * int(sr * duration_s)


def _weak_hw() -> HardwareProfile:
    return HardwareProfile(
        hostname="sios-weak",
        os_name="SiOS",
        os_version="1.0",
        kernel="6.12",
        arch="x86_64",
        cpu_model="Intel Celeron N3050",
        cpu_cores=2,
        cpu_threads=2,
        ram_mb=2048,
        ram_available_mb=1300,
        gpus=[],
    )


class TestHandsFreeVoicePolish(unittest.TestCase):
    def test_01_chosen_voices_locked(self) -> None:
        self.assertEqual(MALE_PRESET.supertonic_weights, {"M5": 1.0})
        self.assertAlmostEqual(MALE_PRESET.supertonic_speed, 0.95)
        self.assertEqual(MALE_PRESET.piper_voice, "en_US-joe-medium")
        self.assertEqual(FEMALE_PRESET.supertonic_weights, {"F3": 2.0, "F5": 1.0})
        self.assertAlmostEqual(FEMALE_PRESET.supertonic_speed, 0.88)
        self.assertEqual(FEMALE_PRESET.piper_voice, "en_US-kristin-medium")

    def test_02_tier_aware_wake_policy_and_weak_ptt_fallback(self) -> None:
        weak = select_wake_policy(ram_gb=2.0, cores=2, hotkey="F8")
        mid = select_wake_policy(ram_gb=4.0, cores=4)
        strong = select_wake_policy(ram_gb=16.0, cores=8, openwakeword_available=True)

        self.assertEqual(weak.tier, "weak")
        self.assertEqual(weak.wake_mode, "ptt_hotkey")
        self.assertEqual(weak.hotkey, "F8")
        self.assertEqual(weak.follow_up_window_s, 0.0)
        self.assertFalse(weak.wake_word_default)

        self.assertEqual(mid.tier, "mid")
        self.assertEqual(mid.wake_mode, "vad_kws")
        self.assertGreater(mid.follow_up_window_s, 0.0)

        self.assertEqual(strong.tier, "strong")
        self.assertEqual(strong.wake_mode, "openwakeword")
        self.assertGreaterEqual(strong.follow_up_window_s, 6.0)

    def test_03_false_wake_rate_near_zero_and_true_wake_works(self) -> None:
        non_wake = [
            "check the bios settings",
            "my ios phone needs charging",
            "the chaos theory lecture",
            "the silos on the farm are full",
            "hey there how are you",
            "bonjour tout le monde",
            "salut marc tu viens",
            "привет всем как дела",
            "key sios is not a phrase",
        ]
        fw = measure_false_wake_rate(non_wake)
        self.assertEqual(fw["false_wakes"], 0, msg=f"Unexpected false wakes: {fw['false_hits']}")
        self.assertEqual(fw["false_wake_rate"], 0.0)

        for phrase, expected_cmd in [
            ("Hey SiOS, play your music", "play your music"),
            ("Salut SiOS, joue ta musique", "joue ta musique"),
            ("Привет СиОС, включи музыку", "включи музыку"),
        ]:
            ok, cmd = match_wake_phrase(phrase)
            self.assertTrue(ok, msg=f"Failed to match wake phrase: {phrase}")
            self.assertEqual(cmd, expected_cmd)

    def test_04_robust_en_fr_ru_short_utterance_language_detection(self) -> None:
        # Canonical regression: Whisper mis-tags "Hey SiOS, play your music" as "es" or "fr"
        det_en = detect_spoken_language("Hey SiOS, play your music", stt_lang="es", stt_prob=0.68)
        self.assertEqual(det_en.language, "en")
        self.assertGreaterEqual(det_en.confidence, 0.75)

        det_en2 = detect_spoken_language("Hey SiOS, play your music", stt_lang="fr", stt_prob=0.62)
        self.assertEqual(det_en2.language, "en")

        det_fr = detect_spoken_language("Salut SiOS, mets de la musique", stt_lang="en", stt_prob=0.65)
        self.assertEqual(det_fr.language, "fr")

        det_ru = detect_spoken_language("Привет СиОС, включи музыку", stt_lang="en", stt_prob=0.70)
        self.assertEqual(det_ru.language, "ru")

        # Short 1-2 word replies
        self.assertEqual(detect_spoken_language("plus fort").language, "fr")
        self.assertEqual(detect_spoken_language("make it louder").language, "en")
        self.assertEqual(detect_spoken_language("громче").language, "ru")

        # Graceful FR/RU TTS language fallback metadata
        eff_en, fb_en, _ = tts_language_support("en")
        eff_fr, fb_fr, note_fr = tts_language_support("fr")
        eff_ru, fb_ru, note_ru = tts_language_support("ru")
        self.assertEqual((eff_en, fb_en), ("en", False))
        self.assertEqual((eff_fr, fb_fr), ("en", True))
        self.assertIn("deferred", note_fr.lower())
        self.assertEqual((eff_ru, fb_ru), ("en", True))
        self.assertIn("deferred", note_ru.lower())

    def test_05_follow_up_listening_window_without_re_saying_wake_word(self) -> None:
        now = [100.0]
        transcripts = iter([
            STTResult(ok=True, engine="mock", model="tiny", text="Hey SiOS, play your music", language="es", language_probability=0.6, latency_s=0.05),
            STTResult(ok=True, engine="mock", model="tiny", text="make it louder", language="en", language_probability=0.9, latency_s=0.05),
            STTResult(ok=True, engine="mock", model="tiny", text="thanks", language="en", language_probability=0.95, latency_s=0.05),
            STTResult(ok=True, engine="mock", model="tiny", text="open firefox", language="en", language_probability=0.9, latency_s=0.05),
        ])
        settings = VoiceSettings(enabled=True, wake_word_enabled=True, follow_up_window_s=6.0)
        pipe = VoicePipeline(
            settings,
            stt_fn=lambda _pcm: next(transcripts),
            speak_fn=lambda _txt: True,
            agent_fn=lambda txt: f"Handled: {txt}",
            clock=lambda: now[0],
            tier="strong",
        )
        pcm = _silence_pcm(0.2) + _tone_pcm(0.45, amp=7000) + _silence_pcm(0.75)

        # Turn 1: wake phrase triggers and opens follow-up window
        t1 = pipe.process_pcm_stream(pcm, mode="wake", speak_reply=True)
        self.assertTrue(t1.ok)
        self.assertTrue(t1.wake_triggered)
        self.assertEqual(t1.language, "en")
        self.assertEqual(t1.listening_state, ListeningState.FOLLOW_UP.value)
        self.assertTrue(pipe.is_follow_up_active())

        # Turn 2 (2s later): NO wake word needed!
        now[0] += 2.0
        t2 = pipe.process_pcm_stream(pcm, mode="wake", speak_reply=True)
        self.assertTrue(t2.ok)
        self.assertFalse(t2.wake_triggered)
        self.assertTrue(t2.used_follow_up)

        # Turn 3 (1s later): "thanks" closes follow-up cleanly
        now[0] += 1.0
        t3 = pipe.process_pcm_stream(pcm, mode="wake", speak_reply=True)
        self.assertTrue(t3.ok)
        self.assertTrue(t3.used_follow_up)
        self.assertFalse(pipe.is_follow_up_active())

        # Turn 4: after closing, non-wake speech is ignored again
        now[0] += 1.0
        t4 = pipe.process_pcm_stream(pcm, mode="wake", speak_reply=True)
        self.assertFalse(t4.ok)
        self.assertFalse(t4.wake_triggered)
        self.assertFalse(t4.used_follow_up)

        # Weak tier disables follow-up window
        weak_pipe = VoicePipeline(settings, hw=_weak_hw(), speak_fn=lambda _t: True)
        self.assertEqual(weak_pipe.effective_follow_up_window_s, 0.0)

    def test_06_barge_in_stops_real_playback_fast(self) -> None:
        synth = VoiceSynthesizer(VoiceSettings(enabled=True))
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        synth.attach_playback(AudioPlaybackHandle(proc=proc))
        self.assertTrue(synth.is_speaking)

        pipe = VoicePipeline(
            VoiceSettings(enabled=True, barge_in_enabled=True),
            synthesizer=synth,
            stt_fn=lambda _pcm: STTResult(ok=True, engine="mock", model="tiny", text="stop", language="en", latency_s=0.02),
            speak_fn=lambda _txt: True,
            agent_fn=lambda _txt: "Stopped.",
        )
        loud_pcm = _silence_pcm(0.1) + _tone_pcm(0.45, amp=12000) + _silence_pcm(0.75)
        res = pipe.process_pcm_stream(loud_pcm, mode="ptt", speak_reply=False)
        self.assertTrue(res.barge_in_triggered)
        self.assertFalse(synth.is_speaking)
        self.assertGreater(res.barge_in_latency_ms, 0.0)
        self.assertLess(res.barge_in_latency_ms, 500.0)

    def test_07_spoken_progress_short_non_chatty_and_rate_limited(self) -> None:
        now = [0.0]
        spoken: list[str] = []
        rep = SpokenProgressReporter(
            speak_fn=lambda txt: (spoken.append(txt) or True),
            min_eta_to_speak_s=15.0,
            min_interval_s=20.0,
            clock=lambda: now[0],
        )
        # Short task stays silent
        ev_short = rep.report("Checking", eta_seconds=5.0)
        self.assertFalse(ev_short.spoken)
        self.assertFalse(rep.report("Checking", done=True).spoken)

        # Long task speaks once, throttles spam, then speaks completion
        ev1 = rep.report("Installing", eta_seconds=120.0, lang="en")
        self.assertTrue(ev1.spoken)
        self.assertEqual(ev1.text, "Installing, about 2 minutes.")

        now[0] += 5.0
        ev2 = rep.report("Installing", eta_seconds=115.0, lang="en")
        self.assertFalse(ev2.spoken)
        self.assertEqual(ev2.reason, "throttled")

        now[0] += 25.0
        ev3 = rep.report("Installing", percent=90.0, eta_seconds=10.0, lang="en")
        self.assertTrue(ev3.spoken)
        self.assertEqual(ev3.text, "Almost done.")

        ev4 = rep.report("Installing", done=True, lang="en")
        self.assertTrue(ev4.spoken)
        self.assertEqual(ev4.text, "Done.")
        self.assertEqual(format_eta_phrase(120, lang="fr"), "environ 2 minutes")
        self.assertEqual(format_progress_cue("Установка", eta_seconds=120, lang="ru"), "Установка, примерно 2 минуты.")

    def test_08_privacy_receipt_verifies_zero_voice_bytes_egress(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sios-voice-priv-") as td:
            base = Path(td)
            # Record a normal non-voice egress event
            record_egress(
                feature="updates",
                destination="github.com",
                bytes_sent=512,
                bytes_received=1024,
                reason="check signed release",
                base_dir=base,
            )
            receipt = build_weekly_receipt(base)
            ok, _notes = verify_receipt(receipt, base_dir=base)
            self.assertTrue(ok)
            vp = receipt["payload"]["voice_privacy"]
            self.assertEqual(vp["voice_bytes_egress"], 0)
            self.assertTrue(vp["verified_zero_egress"])
            self.assertFalse(vp["audio_stored_by_default"])
            self.assertFalse(vp["transcripts_logged_by_default"])
            self.assertTrue(vp["in_memory_only"])

    def test_09_weak_pc_ci_cpu_and_memory_budget(self) -> None:
        # Measure in a clean subprocess so ru_maxrss reflects the voice process,
        # not the cumulative peak RSS of hundreds of unrelated unittest modules.
        import json
        import os

        probe = "\n".join([
            "import json, resource, time",
            "from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector",
            "vad = VoiceActivityDetector(sample_rate=16000)",
            "ep = EndpointingStateMachine(frame_ms=30, vad=vad)",
            "idle_pcm = b\"\\x00\" * (16000 * 2 * 4)",
            "fb = 16000 * 2 * 30 // 1000",
            "t0 = time.process_time()",
            "triggers = 0",
            "for i in range(0, len(idle_pcm) - fb + 1, fb):",
            "    r, u = ep.feed(idle_pcm[i : i + fb])",
            "    if r.is_speech or u is not None:",
            "        triggers += 1",
            "cpu_pct = ((time.process_time() - t0) / 4.0) * 100.0",
            "rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0",
            "try:",
            "    for _ln in open('/proc/self/status', encoding='utf-8'):",
            "        if _ln.startswith('VmHWM:'):",
            "            rss_mb = int(_ln.split()[1]) / 1024.0",
            "            break",
            "except OSError:",
            "    pass",
            "print(json.dumps({'triggers': triggers, 'cpu_pct': cpu_pct, 'rss_mb': rss_mb}))",
        ])
        env = dict(os.environ)
        src_path = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = f"{src_path}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        metrics = json.loads(proc.stdout.strip())
        triggers = int(metrics["triggers"])
        cpu_pct = float(metrics["cpu_pct"])
        rss_mb = float(metrics["rss_mb"])
        self.assertEqual(triggers, 0)
        self.assertLessEqual(cpu_pct, 2.0, msg=f"Idle VAD CPU {cpu_pct:.3f}% exceeded weak-PC 2.0% budget")
        self.assertLessEqual(rss_mb, 180.0, msg=f"Voice process RSS {rss_mb:.1f} MB exceeded weak-PC 180 MB budget")


if __name__ == "__main__":
    unittest.main()
