"""Upgrade 92 tests: voice-first omnipresent overlay, wake toggle, PTT, no-mic, privacy, labwc raise (ADR 0168)."""

from __future__ import annotations

import os
import socket
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sios.ui.command_overlay import (
    build_labwc_rc_xml,
    read_summon_signal,
    write_summon_signal,
)
from sios.ui.voice_overlay import (
    VoiceOverlayController,
    WakeOverlayListener,
    short_spoken_summary,
)
from sios.voice.config import VoiceSettings
from sios.voice.stt import STTResult, initial_prompt_for_language


def _silence_frame(samples: int = 480) -> bytes:
    return b"\x00\x00" * samples


def _speech_pcm(duration_s: float = 0.45, amp: int = 4000) -> bytes:
    n = int(16000 * duration_s)
    # Alternating square-like wave so RMS energy clearly exceeds VAD speech threshold
    samples = [amp if (i % 16) < 8 else -amp for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


class TestVoiceOverlayU92(unittest.TestCase):
    def test_wake_toggle_off_by_default_and_never_starts_until_enabled(self) -> None:
        cfg = VoiceSettings()
        self.assertFalse(cfg.wake_word_enabled)
        ctrl = VoiceOverlayController(cfg, wake_frame_source_fn=_silence_frame)
        try:
            self.assertFalse(ctrl.state.wake_enabled)
            self.assertFalse(ctrl.wake_listener.enabled)
            self.assertFalse(ctrl.wake_listener.running)
            self.assertFalse(ctrl.wake_listener.start())
            self.assertEqual(ctrl.state.indicator_text, "Mic off")

            # Turning on in Settings arms local wake listener and updates indicator
            self.assertTrue(ctrl.set_wake_enabled(True))
            self.assertTrue(ctrl.state.wake_enabled)
            self.assertTrue(ctrl.wake_listener.running)
            self.assertIn("Hey SiOS", ctrl.state.indicator_text)

            # Turning back off stops it cleanly
            self.assertFalse(ctrl.set_wake_enabled(False))
            self.assertFalse(ctrl.wake_listener.running)
            self.assertEqual(ctrl.state.indicator_text, "Mic off")
        finally:
            ctrl.close()

    def test_ptt_path_with_stub_stt_tts_live_transcript_and_barge_in(self) -> None:
        opened: list[bool] = []
        spoken: list[str] = []
        stopped_speaking: list[bool] = []
        speaking_flag = {"active": True}

        def stub_stt(_pcm: bytes) -> STTResult:
            return STTResult(
                ok=True,
                engine="faster-whisper",
                model="small",
                text="what time is it",
                language="en",
                latency_s=0.05,
                language_probability=0.98,
                in_memory=True,
            )

        def stub_route(text: str, _ctx: object) -> dict[str, object]:
            return {"reply": f"It is 10:15 AM. Heard: {text}", "needs_confirm": False}

        def stub_speak(text: str) -> bool:
            spoken.append(text)
            return True

        def stub_stop_speak() -> bool:
            speaking_flag["active"] = False
            stopped_speaking.append(True)
            return True

        ctrl = VoiceOverlayController(
            VoiceSettings(enabled=True, wake_word_enabled=False, barge_in_enabled=True),
            on_open_overlay=lambda: opened.append(True),
            start_capture_fn=lambda: True,
            stop_capture_fn=lambda: _speech_pcm(0.3),
            stt_fn=stub_stt,
            route_fn=stub_route,
            speak_fn=stub_speak,
            stop_speak_fn=stub_stop_speak,
            is_speaking_fn=lambda: speaking_flag["active"],
        )
        try:
            st = ctrl.summon_voice(source="ptt")
            self.assertTrue(opened)
            self.assertTrue(stopped_speaking, "Summon must trigger barge-in when TTS is speaking")
            self.assertEqual(st.barge_in_count, 1)
            self.assertTrue(st.listening)
            self.assertEqual(st.indicator_text, "Listening…")
            self.assertEqual(st.live_transcript, "Listening…")

            res = ctrl.finish_listening_and_run()
            self.assertTrue(res["ok"])
            self.assertEqual(res["transcript"], "what time is it")
            self.assertEqual(ctrl.state.live_transcript, "what time is it")
            self.assertEqual(len(spoken), 1)
            self.assertIn("10:15 AM", spoken[0])
            self.assertEqual(res["privacy"]["network_bytes_sent"], 0)
            self.assertEqual(res["privacy"]["audio_files_written"], 0)
        finally:
            ctrl.close()

    def test_no_mic_graceful_fallback_shows_text_box_and_never_crashes(self) -> None:
        opened: list[bool] = []
        focused_text: list[bool] = []

        ctrl = VoiceOverlayController(
            VoiceSettings(enabled=True, wake_word_enabled=False),
            on_open_overlay=lambda: opened.append(True),
            on_focus_text=lambda: focused_text.append(True),
            start_capture_fn=lambda: False,
        )
        try:
            st = ctrl.summon_voice(source="ptt")
            self.assertTrue(opened)
            self.assertTrue(focused_text)
            self.assertFalse(st.mic_available)
            self.assertFalse(st.listening)
            self.assertIn("No mic", st.indicator_text)
            self.assertIn("No microphone", st.last_reply)
        finally:
            ctrl.close()

    def test_no_network_for_audio_and_approvals_preserved_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / "Documents"
            docs.mkdir(parents=True, exist_ok=True)
            spoken: list[str] = []

            def stub_stt(_pcm: bytes) -> STTResult:
                return STTResult(
                    ok=True,
                    engine="faster-whisper",
                    model="small",
                    text="make a folder ProjectAlpha in Documents and remind me at 6pm",
                    language="en",
                    latency_s=0.04,
                    language_probability=0.99,
                    in_memory=True,
                )

            env_patch = {"HOME": tmp, "SIOS_HOME": str(Path(tmp) / ".sios"), "SIOS_LLM": "mock"}
            with mock.patch.dict(os.environ, env_patch, clear=False), mock.patch.object(
                socket, "create_connection", side_effect=AssertionError("Network forbidden for local audio!")
            ):
                ctrl = VoiceOverlayController(
                    VoiceSettings(enabled=True, wake_word_enabled=False),
                    start_capture_fn=lambda: True,
                    stop_capture_fn=lambda: _speech_pcm(0.3),
                    stt_fn=stub_stt,
                    speak_fn=lambda txt: (spoken.append(txt) or True),
                )
                try:
                    ctrl.summon_voice(source="ptt")
                    res = ctrl.finish_listening_and_run()
                    self.assertTrue(res["ok"])
                    # Multi-step chain with mutating action must require explicit confirmation (fail-closed)
                    self.assertTrue(res["needs_confirm"], f"Expected confirmation gate, got: {res}")
                    self.assertFalse((docs / "ProjectAlpha").exists(), "Must not create folder before confirmation!")
                    self.assertEqual(res["privacy"]["network_bytes_sent"], 0)
                    self.assertTrue(res["privacy"]["verified_clean"])
                    self.assertTrue(spoken)
                finally:
                    ctrl.close()

    def test_wake_phrase_triggers_overlay_with_zero_network(self) -> None:
        woke_with: list[str] = []
        listener = WakeOverlayListener(
            enabled=True,
            phrase="Hey SiOS",
            on_wake=lambda trailing: woke_with.append(trailing),
            spotter_fn=lambda _pcm: "Hey SiOS, check battery",
            min_spot_interval_s=0.2,
        )
        pcm = _silence_frame(1600) + _speech_pcm(0.4) + _silence_frame(13600)
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("No network!")):
            matched, trailing = listener.feed_pcm_stream(pcm)
        self.assertTrue(matched)
        self.assertEqual(trailing, "check battery")
        self.assertEqual(woke_with, ["check battery"])
        self.assertEqual(listener.privacy_audit.network_bytes_sent, 0)

    def test_wake_listener_idle_cpu_bounded_and_skips_stt_on_silence(self) -> None:
        listener = WakeOverlayListener(
            enabled=True,
            frame_source_fn=_silence_frame,
            frame_sleep_s=0.04,
            spotter_fn=lambda _pcm: (_ for _ in ()).throw(AssertionError("STT must not run on silence")),
        )
        t_wall0 = time.monotonic()
        t_cpu0 = time.process_time()
        self.assertTrue(listener.start())
        time.sleep(0.5)
        listener.stop()
        wall = max(1e-6, time.monotonic() - t_wall0)
        cpu = max(0.0, time.process_time() - t_cpu0)
        cpu_pct = (cpu / wall) * 100.0
        self.assertGreaterEqual(listener.frames_processed, 5)
        self.assertEqual(listener.spotter_calls, 0)
        self.assertLess(cpu_pct, 10.0, f"Idle wake CPU too high: {cpu_pct:.2f}%")

    def test_single_language_stt_prompt_prevents_cross_lingual_bias(self) -> None:
        self.assertEqual(initial_prompt_for_language("en"), "Hey SiOS")
        self.assertEqual(initial_prompt_for_language("fr"), "Salut SiOS")
        self.assertEqual(initial_prompt_for_language("ru"), "Привет СиОС")
        self.assertIsNone(initial_prompt_for_language(None))
        self.assertNotIn("Hey SiOS", initial_prompt_for_language("fr") or "")

    def test_labwc_rc_xml_raises_overlay_over_other_apps_and_summon_voice_signal(self) -> None:
        xml = build_labwc_rc_xml()
        self.assertIn('key="W-space"', xml)
        self.assertIn('key="W-S-space"', xml)
        self.assertIn("sios ui --summon", xml)
        self.assertIn("sios ui --summon --voice", xml)
        self.assertIn('name="ForEach"', xml)
        self.assertIn('identifier="org.sios.BreathShell"', xml)
        self.assertIn('name="Focus"', xml)
        self.assertIn('name="Raise"', xml)

        with tempfile.TemporaryDirectory() as rt:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": rt}, clear=False):
                p1 = write_summon_signal(voice=False)
                mt1, v1 = read_summon_signal(p1)
                self.assertGreater(mt1, 0.0)
                self.assertFalse(v1)

                p2 = write_summon_signal(voice=True)
                mt2, v2 = read_summon_signal(p2)
                self.assertGreaterEqual(mt2, mt1)
                self.assertTrue(v2)

    def test_short_spoken_summary_is_concise(self) -> None:
        long_txt = "**Done!** I created the folder `ProjectAlpha` in Documents. " + ("Extra details. " * 30)
        summary = short_spoken_summary(long_txt, max_chars=120)
        self.assertLessEqual(len(summary), 121)
        self.assertNotIn("**", summary)
        self.assertNotIn("`", summary)
        self.assertIn("ProjectAlpha", summary)


if __name__ == "__main__":
    unittest.main()
