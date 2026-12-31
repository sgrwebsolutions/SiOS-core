"""Web shell continuous call-style conversation (Upgrade 116, ADR 0190)."""

from __future__ import annotations

import ast
import base64
import http.client
import json
import math
import struct
import tempfile
import unittest
from pathlib import Path

from sios.ui import web_conversation as wc
from sios.ui.web_shell import BreathShellServer
from sios.voice.config import load_voice_settings, save_voice_settings
from sios.voice.stt import STTResult
from tests.helpers import isolate_home

ROOT = Path(__file__).resolve().parents[1]
FRAME = 960


def tone(ms: int, freq: float = 330.0, amp: int = 9000) -> bytes:
    n = int(16000 * ms / 1000)
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / 16000))) for i in range(n))


def utterance() -> bytes:
    return b"\x00" * 4800 + tone(700) + b"\x00" * 28800


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        isolate_home()
        cfg = load_voice_settings()
        cfg.mic_consent_asked = True
        cfg.mic_consent_granted = True
        save_voice_settings(cfg)
        self.calls: list[str] = []

    def make(self, words: list[str], **kw: object) -> wc.WebConversationSession:
        it = iter(words)

        def transcribe(_pcm: bytes) -> STTResult:
            return STTResult(ok=True, engine="mock", model="tiny", text=next(it, ""), language="en", latency_s=0.0)

        def chat(text: str, _lang: str) -> dict:
            self.calls.append(text)
            return {"ok": True, "reply": "Done — say 'undo' if that's not what you wanted", "data": {"undo_available": True}}

        sess = wc.WebConversationSession(transcribe=transcribe, chat=chat, **kw)  # type: ignore[arg-type]
        self.assertTrue(sess.start())
        return sess

    def feed(self, sess: wc.WebConversationSession, pcm: bytes, seq: int) -> int:
        for off in range(0, len(pcm), FRAME * 4):
            sess.push_audio(pcm[off:off + FRAME * 4], seq)
            seq += 1
        sess.drain()
        return seq


class TestWebConversationSession(_Base):
    def test_one_start_multiple_turns_then_bye(self) -> None:
        sess = self.make(["open downloads", "turn the volume up", "bye"])
        seq = self.feed(sess, utterance(), 0)
        self.assertTrue(sess.active)
        seq = self.feed(sess, utterance(), seq)
        self.assertTrue(sess.active)
        self.feed(sess, utterance(), seq)
        self.assertFalse(sess.active)
        self.assertEqual(sess.close_reason, "user_end")
        self.assertEqual(self.calls, ["open downloads", "turn the volume up"])
        replies = [e for e in sess.events_since(0)["events"] if e["type"] == "reply"]
        self.assertTrue(replies and replies[0]["undo_available"])

    def test_duplicate_and_out_of_order_chunks_do_not_repeat_actions(self) -> None:
        sess = self.make(["make a note", "make a note"])
        pcm = utterance()
        for i, off in enumerate(range(0, len(pcm), FRAME * 4)):
            chunk = pcm[off:off + FRAME * 4]
            sess.push_audio(chunk, i)
            sess.push_audio(chunk, i)
        sess.drain()
        self.assertEqual(self.calls, ["make a note"])
        self.assertGreater(sess.duplicates, 0)
        sess.stop()

    def test_barge_in_emits_interrupt_while_reply_plays(self) -> None:
        sess = self.make(["wait"])
        sess.set_playback(True)
        self.feed(sess, tone(600, 420.0, 12000), 0)
        kinds = [e["type"] for e in sess.events_since(0)["events"]]
        self.assertIn("interrupt", kinds)
        sess.stop()

    def test_silence_timeout_and_tap_end(self) -> None:
        now = [500.0]
        sess = self.make([], clock=lambda: now[0])
        seq = 0
        for _ in range(60):
            now[0] += 1.0
            seq = self.feed(sess, b"\x00" * FRAME * 33, seq)
            if not sess.active:
                break
        self.assertFalse(sess.active)
        self.assertEqual(sess.close_reason, "silence_timeout")
        other = self.make([])
        other.stop("user_tap")
        self.assertEqual(other.close_reason, "user_tap")
        self.assertEqual(other.label(), "")

    def test_in_call_label_is_clear(self) -> None:
        sess = self.make([])
        self.assertIn("In conversation", sess.label())
        sess.set_playback(True)
        self.assertIn("interrupt", sess.label())
        sess.stop()

    def test_push_to_talk_fallback_answers_once(self) -> None:
        sess = self.make(["open downloads"], mode="push_to_talk")
        sess.push_audio(utterance(), 0)
        out = sess.finish_push_to_talk()
        self.assertEqual(self.calls, ["open downloads"])
        self.assertFalse(out["active"])

    def test_browser_capture_is_not_treated_as_a_call(self) -> None:
        from unittest import mock

        from sios.ui import live_conversation as lc

        streams = [{"properties": {"application.name": "Chromium", "media.role": ""}}]
        proc = mock.Mock(returncode=0, stdout=json.dumps(streams))
        with mock.patch.object(lc.shutil, "which", return_value="/usr/bin/pactl"), mock.patch.object(
            lc.subprocess, "run", return_value=proc
        ):
            self.assertTrue(lc._call_recording())
            self.assertFalse(lc._call_recording(ignore_browser_capture=True))
            streams[0]["properties"]["media.role"] = "communication"
            proc.stdout = json.dumps(streams)
            self.assertTrue(lc._call_recording(ignore_browser_capture=True))


class TestWebConversationHttp(_Base):
    def _post(self, port: int, path: str, body: dict, token: str | None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-SiOS-Token"] = token
        conn.request("POST", path, body=json.dumps(body), headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8") or "{}")
        conn.close()
        return resp.status, data

    def test_routes_require_session_token_and_validate_audio(self) -> None:
        from unittest import mock

        engine = mock.patch.object(wc, "_speech_engine_available", return_value=True)
        engine.start()
        self.addCleanup(engine.stop)
        with tempfile.TemporaryDirectory() as td:
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=Path(td))
            host, port = srv.start()
            try:
                tok = BreathShellServer.get_inprocess_session_token(host, port)
                code, _ = self._post(port, "/api/voice/conversation/start", {}, None)
                self.assertEqual(code, 403)
                code, started = self._post(port, "/api/voice/conversation/start", {"lang": "en"}, tok)
                self.assertEqual(code, 200)
                self.assertTrue(started.get("active"), started)
                sid = started["session"]
                code, bad = self._post(port, "/api/voice/conversation/audio", {"session": sid, "seq": 0, "pcm": "!!!"}, tok)
                self.assertEqual(code, 400)
                pcm = base64.b64encode(b"\x00" * FRAME * 4).decode("ascii")
                code, ok = self._post(port, "/api/voice/conversation/audio", {"session": sid, "seq": 0, "pcm": pcm}, tok)
                self.assertEqual(code, 200)
                self.assertTrue(ok["active"])
                code, ev = self._post(port, "/api/voice/conversation/events", {"session": sid, "since": 0}, tok)
                self.assertEqual(code, 200)
                self.assertIn("In conversation", ev["label"])
                code, stopped = self._post(port, "/api/voice/conversation/stop", {"session": sid}, tok)
                self.assertEqual(code, 200)
                self.assertFalse(stopped["active"])
                code, _ = self._post(port, "/api/voice/conversation/events", {"session": "nope"}, tok)
                self.assertEqual(code, 404)
            finally:
                srv.stop()

    def test_missing_speech_engine_falls_back_with_message(self) -> None:
        from unittest import mock

        with mock.patch.object(wc, "_speech_engine_available", return_value=False):
            res = wc.start_session()
        self.assertFalse(res["active"])
        self.assertEqual(res["fallback"], "no_speech_engine")
        self.assertTrue(res["message"])

    def test_web_shell_has_mic_button_and_safe_client(self) -> None:
        html = (ROOT / "src/sios/ui/web/index.html").read_text(encoding="utf-8")
        js = (ROOT / "src/sios/ui/web/conversation.js").read_text(encoding="utf-8")
        self.assertIn('id="chat-mic-btn"', html)
        self.assertIn('id="conversation-status"', html)
        self.assertIn('/web/conversation.js', html)
        self.assertNotIn("Push-to-talk listening (local Whisper)", html)
        self.assertIn("getUserMedia", js)
        self.assertIn("echoCancellation: true", js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("confirm(", js)
        self.assertNotIn("http://", js.replace("http://www.w3.org", ""))
        self.assertNotIn("https://", js)
        tabs = html.count("data-cc-tab=")
        self.assertEqual(tabs, 12)

    def test_module_hygiene(self) -> None:
        src = (ROOT / "src/sios/ui/web_conversation.py").read_text(encoding="utf-8")
        tree = ast.parse(src, feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual((node.end_lineno or node.lineno) - node.lineno + 1, 250, node.name)
        for bad in ("shell=True", "eval(", "exec(", "sudo"):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
