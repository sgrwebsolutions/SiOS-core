"""Native desktop wiring for call-style conversation mode (ADR 0187)."""

from __future__ import annotations

import math
import struct
import unittest
from types import SimpleNamespace
from unittest import mock

from sios.ui import live_conversation as lc
from sios.ui.app import _BreathAppMixin
from sios.voice.config import load_voice_settings, save_voice_settings
from sios.voice.stt import STTResult
from tests.helpers import isolate_home


def audio() -> bytes:
    speech = b"".join(
        struct.pack("<h", int(9000 * math.sin(2 * math.pi * 340 * i / 16000)))
        for i in range(9600)
    )
    return b"\x00" * 4800 + speech + b"\x00" * 25600


class Source:
    def __init__(self) -> None:
        self.running = False
        self.starts = 0

    def start(self) -> bool:
        self.running = True
        self.starts += 1
        return True

    def stop(self) -> None:
        self.running = False


class Indicator:
    def __init__(self) -> None:
        self.text = ""
        self.visible = False

    def set_label(self, text: str) -> None:
        self.text = text

    def set_visible(self, visible: bool) -> None:
        self.visible = visible


class FakeApp:
    _on_hold_talk_press = _BreathAppMixin._on_hold_talk_press
    _on_hold_talk_release = _BreathAppMixin._on_hold_talk_release
    _toggle_voice_input = _BreathAppMixin._toggle_voice_input

    def __init__(self) -> None:
        self._voice_cfg = load_voice_settings()
        self._voice_visual_state = "idle"
        self._ctrl = SimpleNamespace(voice_mic_available=True)
        self._GLib = SimpleNamespace(idle_add=lambda fn, *args: fn(*args))
        self._conversation_indicator = Indicator()
        self._active_synth = SimpleNamespace(is_speaking=False, settings=self._voice_cfg)
        self.submitted: list[str] = []
        self.replies: list[str] = []
        self.legacy = 0
        self._hold_to_talk = None
        self._wake_listener = Source()
        self._wake_listener.enabled = True
        self._wake_listener.paused_for_power = False

    def _submit_voice_text(self, text: str) -> None:
        self.submitted.append(text)

    def _set_overlay_transcript(self, text: str) -> None:
        pass

    def _set_reply_display(self, text: str, **kwargs: object) -> None:
        self.replies.append(text)

    def _set_voice_visual_state(self, state: str) -> None:
        self._voice_visual_state = state

    def _speak_reply_async(self, text: str) -> None:
        self.replies.append(text)

    def _barge_in_stop_speaking(self) -> bool:
        self._active_synth.is_speaking = False
        self._voice_visual_state = "idle"
        return True

    def _start_voice_recording(self) -> bool:
        self.legacy += 1
        return True

    def open_floating_command_overlay(self, **kwargs: object) -> None:
        pass


class TestNativeLiveConversation(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        cfg = load_voice_settings()
        cfg.mic_consent_asked = True
        cfg.mic_consent_granted = True
        save_voice_settings(cfg)
        self.app = FakeApp()
        self.now = [100.0]
        self.source = Source()
        self.words = iter(["open downloads", "turn volume up", "merci"])
        self.patches = [
            mock.patch.object(lc, "suppression_reason", return_value=""),
            mock.patch("sios.voice.capture.LiveWakeFrameSource", return_value=self.source),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def make(self) -> lc.LiveConversation:
        def transcribe(_pcm: bytes) -> STTResult:
            return STTResult(ok=True, engine="mock", model="tiny", text=next(self.words), language="en", latency_s=0.01)

        conv = lc.LiveConversation(
            self.app,
            load_voice_settings(),
            source=self.source,
            transcribe=transcribe,
            clock=lambda: self.now[0],
        )
        self.assertTrue(conv.start(run_thread=False))
        return conv

    def say(self, conv: lc.LiveConversation) -> None:
        pcm = audio()
        for off in range(0, len(pcm), 960):
            if not conv.active:
                break
            self.now[0] += 0.03
            conv.feed(pcm[off:off + 960].ljust(960, b"\x00"), async_stt=False)

    def test_multiple_turns_barge_in_and_closing_phrase(self) -> None:
        conv = self.make()
        self.assertTrue(self.app._conversation_indicator.visible)
        self.say(conv)
        self.app._active_synth.is_speaking = True
        self.say(conv)
        self.assertFalse(self.app._active_synth.is_speaking)
        self.say(conv)
        self.assertEqual(self.app.submitted, ["open downloads", "turn volume up"])
        self.assertEqual(conv.close_reason, "user_end")
        self.assertFalse(self.source.running)
        self.assertFalse(self.app._conversation_indicator.visible)

    def test_timeout_lock_revocation_and_suppression(self) -> None:
        conv = self.make()
        conv.begin_agent()
        self.now[0] += 60
        conv.feed(b"\x00" * 960, async_stt=False)
        self.assertTrue(conv.active)
        conv.finish_agent()
        self.now[0] += 46
        conv.feed(b"\x00" * 960, async_stt=False)
        self.assertEqual(conv.close_reason, "silence_timeout")

        conv = self.make()
        self.app._lock_guard = SimpleNamespace(lock_state="locked")
        conv.feed(b"\x00" * 960, async_stt=False)
        self.assertEqual(conv.close_reason, "screen_locked")
        self.app._lock_guard = None

        conv = self.make()
        lc.save_consent(self.app, False)
        self.now[0] += 4
        conv.feed(b"\x00" * 960, async_stt=False)
        self.assertEqual(conv.close_reason, "permission_or_mode_changed")
        with mock.patch.object(lc, "show_consent") as ask:
            self.assertFalse(lc.start(self.app))
            ask.assert_called_once()
        self.assertFalse(self.source.running)

    def test_desktop_mic_taps_wake_and_optional_hold_to_talk(self) -> None:
        original = lc.LiveConversation.start
        with mock.patch.object(
            lc.LiveConversation, "start",
            lambda conv, **kw: original(conv, run_thread=False),
        ):
            self.app._on_hold_talk_press()
            self.app._on_hold_talk_release()
            self.assertIsNotNone(lc.active(self.app))
            self.app._on_hold_talk_press()
            self.app._on_hold_talk_release()
            self.assertIsNone(lc.active(self.app))
            self.assertEqual(self.app.legacy, 0)

            lc.on_wake(self.app, "open downloads")
            self.assertIsNotNone(lc.active(self.app))
            self.assertEqual(self.app.submitted, ["open downloads"])
            lc.end(self.app)

            cfg = load_voice_settings()
            cfg.hold_to_talk_only = True
            save_voice_settings(cfg)
            self.app._on_hold_talk_press()
            self.assertIsNone(lc.active(self.app))
            self.assertEqual(self.app.legacy, 1)

    def test_first_use_asks_inline_and_game_blocks_start(self) -> None:
        cfg = load_voice_settings()
        cfg.mic_consent_asked = False
        cfg.mic_consent_granted = False
        save_voice_settings(cfg)
        with mock.patch.object(lc, "show_consent") as ask:
            self.app._toggle_voice_input()
            ask.assert_called_once_with(self.app, start_after=True)
        self.assertFalse(self.source.running)
        lc.save_consent(self.app, True)
        with mock.patch.object(lc, "suppression_reason", return_value="game"):
            self.assertFalse(lc.start(self.app))
        self.assertFalse(self.source.running)
