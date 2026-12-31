"""Conversation turn-taking polish (Upgrade 117, ADR 0191)."""

from __future__ import annotations

import ast
import math
import struct
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sios.ui import live_conversation as lc
from sios.ui import web_conversation as wc
from sios.ui.web_shell import WEB_DIR
from sios.voice.config import load_voice_settings, save_voice_settings
from sios.voice.stt import STTResult
from tests.helpers import isolate_home

ROOT = Path(__file__).resolve().parents[1]
FRAME = 960


def tone(ms: int, amp: int = 9000) -> bytes:
    n = int(16000 * ms / 1000)
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * 330 * i / 16000))) for i in range(n))


def silence(ms: int) -> bytes:
    return b"\x00" * (int(16000 * ms / 1000) * 2)


def utterance() -> bytes:
    return silence(150) + tone(700) + silence(900)


class FakeApp:
    def __init__(self) -> None:
        self._voice_cfg = load_voice_settings()
        self._voice_visual_state = "idle"
        self._ctrl = SimpleNamespace(voice_mic_available=True)
        self._GLib = SimpleNamespace(idle_add=lambda fn, *a: fn(*a))
        self._active_synth = SimpleNamespace(is_speaking=False, settings=self._voice_cfg, playback_ref=None)
        self._wake_listener = None
        self._ram_gb = 8.0
        self.submitted: list[str] = []
        self.overlays: list[str] = []

    def _submit_voice_text(self, text: str) -> bool:
        self.submitted.append(text)
        return False

    def _set_overlay_transcript(self, text: str) -> None:
        if text:
            self.overlays.append(text)

    def _set_reply_display(self, text: str, **_kw: object) -> None:
        pass

    def _set_voice_visual_state(self, state: str) -> None:
        self._voice_visual_state = state

    def _speak_reply_async(self, text: str) -> None:
        pass

    def _barge_in_stop_speaking(self) -> bool:
        self._active_synth.is_speaking = False
        self._voice_visual_state = "idle"
        return True


class Source:
    running = False
    device = None

    def start(self) -> bool:
        self.running = True
        return True

    def stop(self) -> None:
        self.running = False


def settle(conv: lc.LiveConversation) -> None:
    for _ in range(4):
        deadline = time.monotonic() + 5
        while conv.transcribing and time.monotonic() < deadline:
            time.sleep(0.01)
        for off in range(0, len(silence(300)), FRAME):
            conv.feed(silence(300)[off:off + FRAME], async_stt=True)
        time.sleep(0.05)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        cfg = load_voice_settings()
        cfg.mic_consent_asked = True
        cfg.mic_consent_granted = True
        cfg.conversation_mode_enabled = True
        cfg.hold_to_talk_only = False
        save_voice_settings(cfg)
        p = mock.patch.object(lc, "suppression_reason", return_value="")
        p.start()
        self.addCleanup(p.stop)

    def desktop(self, words: list[str]) -> tuple[lc.LiveConversation, FakeApp]:
        it = iter(words)
        lock = threading.Lock()

        def transcribe(_pcm: bytes) -> STTResult:
            with lock:
                text = next(it, "")
            return STTResult(ok=True, engine="mock", model="tiny", text=text, language="en", latency_s=0.0)

        app = FakeApp()
        conv = lc.LiveConversation(app, load_voice_settings(), source=Source(), transcribe=transcribe)
        self.assertTrue(conv.start(run_thread=False))
        return conv, app

    @staticmethod
    def feed(conv: lc.LiveConversation, pcm: bytes) -> None:
        for off in range(0, len(pcm), FRAME):
            if conv.active:
                conv.feed(pcm[off:off + FRAME].ljust(FRAME, b"\x00"), async_stt=True)


class TestQueuedTurns(_Base):
    def test_follow_up_while_agent_busy_is_handled_in_order(self) -> None:
        conv, app = self.desktop(["set volume to 50", "actually make it 30%"])
        self.feed(conv, utterance())
        settle(conv)
        conv.begin_agent()
        self.feed(conv, utterance())
        self.assertEqual(app.submitted, ["set volume to 50"])
        conv.finish_agent()
        settle(conv)
        conv.stop("user_tap")
        self.assertEqual(app.submitted, ["set volume to 50", "actually make it 30%"])

    def test_queue_is_bounded_and_cleared_on_stop(self) -> None:
        conv, app = self.desktop(["one", "two", "three", "four", "five", "six"])
        conv.begin_agent()
        for _ in range(6):
            self.feed(conv, utterance())
        self.assertLessEqual(len(conv._held), 3)
        conv.stop("user_tap")
        self.assertEqual(len(conv._held), 0)
        conv.finish_agent()
        time.sleep(0.1)
        self.assertEqual(app.submitted, [])

    def test_bye_while_busy_ends_and_drops_later_queue(self) -> None:
        conv, app = self.desktop(["bye", "open downloads"])
        conv.begin_agent()
        self.feed(conv, utterance())
        self.feed(conv, utterance())
        conv.finish_agent()
        settle(conv)
        self.assertFalse(conv.active)
        self.assertEqual(conv.close_reason, "user_end")
        self.assertEqual(app.submitted, [])

    def test_bye_drops_later_queue_before_stop_completes(self) -> None:
        conv, app = self.desktop(["open downloads"])
        with conv._held_lock:
            conv._held.append(utterance())
        original_stop = conv.stop

        def delayed_stop(reason: str = "user_tap") -> None:
            # Another audio frame arriving during shutdown must not start a later queued turn.
            conv._flush_held()
            t = conv._stt_thread
            if t is not None:
                t.join(timeout=5)
            original_stop(reason)

        with mock.patch.object(conv, "stop", side_effect=delayed_stop):
            conv.handle_transcript(STTResult(ok=True, engine="mock", model="tiny", text="bye", language="en", latency_s=0.0))
        self.assertFalse(conv.active)
        self.assertEqual(app.submitted, [])

    def test_web_follow_up_while_thinking(self) -> None:
        gate = threading.Event()
        calls: list[str] = []
        it = iter(["set volume to 50", "actually make it 30%"])

        def transcribe(_pcm: bytes) -> STTResult:
            return STTResult(ok=True, engine="mock", model="tiny", text=next(it, ""), language="en", latency_s=0.0)

        def chat(text: str, _lang: str) -> dict:
            gate.wait(5.0)
            calls.append(text)
            return {"ok": True, "reply": "Done"}

        sess = wc.WebConversationSession(transcribe=transcribe, chat=chat)
        self.assertTrue(sess.start())
        seq = 0

        def push(pcm: bytes) -> None:
            nonlocal seq
            for off in range(0, len(pcm), FRAME * 4):
                sess.push_audio(pcm[off:off + FRAME * 4], seq)
                seq += 1

        push(utterance())
        time.sleep(0.2)
        push(utterance())
        gate.set()
        for _ in range(6):
            sess.drain()
            time.sleep(0.05)
        push(silence(300))
        sess.drain()
        sess.stop("user_tap")
        self.assertEqual(calls, ["set volume to 50", "actually make it 30%"])


class TestMicGainCheck(_Base):
    def test_silence_at_start_does_not_warn(self) -> None:
        conv, app = self.desktop(["hello"])
        self.feed(conv, silence(3000))
        self.feed(conv, utterance())
        conv.stop("user_tap")
        self.assertFalse([o for o in app.overlays if "hear you" in o], app.overlays)

    def test_long_dead_silence_still_warns(self) -> None:
        conv, app = self.desktop([])
        self.feed(conv, silence(7000))
        conv.stop("user_tap")
        self.assertTrue([o for o in app.overlays if "hear you" in o], app.overlays)

    def test_quiet_speech_still_warns(self) -> None:
        conv, app = self.desktop([])
        self.feed(conv, silence(1000) + tone(1500, amp=60) + silence(1000))
        conv.stop("user_tap")
        self.assertTrue([o for o in app.overlays if "hear you" in o], app.overlays)


class TestWebClient(unittest.TestCase):
    def test_worklet_module_local_and_fallback_present(self) -> None:
        js = (WEB_DIR / "conversation.js").read_text(encoding="utf-8")
        wl = (WEB_DIR / "pcm-capture-worklet.js").read_text(encoding="utf-8")
        self.assertIn('addModule("/web/pcm-capture-worklet.js")', js)
        self.assertIn("createScriptProcessor", js)
        self.assertIn("registerProcessor(\"sios-pcm-capture\"", wl)
        for text in (js, wl):
            self.assertNotIn("innerHTML", text)
            self.assertNotIn("https://", text)
            self.assertNotIn("http://", text)
            self.assertNotIn("cdn", text.lower())

    def test_hold_to_talk_release_before_start_is_remembered(self) -> None:
        js = (WEB_DIR / "conversation.js").read_text(encoding="utf-8")
        self.assertIn("pttReleasedEarly", js)
        self.assertIn("pointercancel", js)

    def test_hygiene(self) -> None:
        for rel in ("src/sios/ui/live_conversation.py", "src/sios/ui/web_conversation.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, feature_version=(3, 10))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual((node.end_lineno or node.lineno) - node.lineno + 1, 250, node.name)
            for bad in ("shell=True", "eval(", "exec(", "sudo"):
                self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
