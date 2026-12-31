"""Continuous call-style conversation for the SiOS web shell (Upgrade 116, ADR 0190).

The browser captures the microphone (one getUserMedia permission prompt from the
browser itself) and streams 16 kHz mono PCM frames to the local server. Frames are
fed into the same desktop ``LiveConversation`` pipeline used by U111/U115 (VAD,
endpointing, self-voice rejection, bye phrases, silence timeout), so behaviour is
not re-implemented here. Audio stays in memory only.
"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path
import secrets
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable

FRAME_BYTES = 960  # 30 ms at 16 kHz mono S16_LE
MAX_CHUNK_BYTES = 64 * 1024
IDLE_ABANDON_S = 20.0  # browser stopped sending audio (tab closed) -> end session

FALLBACK_MESSAGES = {
    "hold_to_talk": "Continuous conversation is off in Control Center, so hold the mic button to talk.",
    "mic_denied_setting": "Microphone use was turned off in Control Center. You can type, or allow it again in Models & Voice.",
    "no_speech_engine": "Speech recognition is not available here, so you can type your request instead.",
}


class BrowserFrameSource:
    """Capture source fed by the browser; LiveConversation only needs start/stop."""

    device = None

    def __init__(self) -> None:
        self.running = False

    def start(self) -> bool:
        self.running = True
        return True

    def stop(self) -> None:
        self.running = False

    def read_frame(self, timeout_s: float = 0.1) -> bytes:
        return b""


class _WebApp:
    """Duck-typed stand-in for the desktop app object LiveConversation talks to."""

    def __init__(self, session: "WebConversationSession") -> None:
        self._session = session
        self._conversation: Any = None
        self._wake_listener = None
        self._ctrl = SimpleNamespace(voice_mic_available=True)
        self._GLib = SimpleNamespace(idle_add=self._idle_add)
        self._active_synth = SimpleNamespace(is_speaking=False, settings=None, playback_ref=None)
        self._voice_visual_state = "idle"
        self._voice_cfg = SimpleNamespace(enabled=True, wake_word_enabled=False)
        self._ram_gb = session.ram_gb
        self._comfort_mode = "balanced"
        self._web_shell_capture = True
        self._screen_locked = False

    @staticmethod
    def _idle_add(fn: Callable[..., Any], *args: Any) -> bool:
        try:
            fn(*args)
        except Exception:
            pass
        return False

    def _submit_voice_text(self, text: str) -> bool:
        self._session._on_transcript(text)
        return False

    def _set_overlay_transcript(self, text: str) -> None:
        if text:
            self._session._emit("heard", text=text)

    def _set_reply_display(self, text: str, **_kw: Any) -> None:
        if text:
            self._session._emit("reply", text=text, speak=True)

    def _set_voice_visual_state(self, state: str) -> None:
        self._voice_visual_state = state

    def _speak_reply_async(self, text: str) -> None:
        if text:
            self._session._emit("reply", text=text, speak=True)

    def _barge_in_stop_speaking(self) -> bool:
        self._active_synth.is_speaking = False
        self._voice_visual_state = "idle"
        self._session._emit("interrupt")
        return True


def _speech_engine_available() -> bool:
    try:
        from sios.voice.stt import available_stt_engines

        return bool(available_stt_engines())
    except Exception:
        return False


def fallback_reason() -> str:
    """Return '' when continuous web conversation may start, else a fallback key."""
    from sios.ui import live_conversation as lc
    from sios.voice.config import load_voice_settings

    cfg = load_voice_settings()
    if not lc.enabled(cfg):
        return "hold_to_talk"
    if cfg.mic_consent_asked and not cfg.mic_consent_granted:
        return "mic_denied_setting"
    return ""


class WebConversationSession:
    def __init__(
        self,
        *,
        transcribe: Callable[[bytes], Any] | None = None,
        chat: Callable[[str, str], dict[str, Any]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        lang: str = "en",
        mode: str = "conversation",
        ram_gb: float | None = None,
    ) -> None:
        self.id = secrets.token_urlsafe(18)
        self.mode = mode
        self.lang = lang if lang in ("en", "fr", "ru") else "en"
        self._transcribe = transcribe
        self._chat = chat
        self._clock = clock
        self.ram_gb = float(ram_gb) if ram_gb is not None else _detect_ram_gb()
        self.app = _WebApp(self)
        self.conv: Any = None
        self.active = False
        self.close_reason = ""
        self._lock = threading.RLock()
        self._events: list[dict[str, Any]] = []
        self._pending = b""
        self._last_seq = -1
        self._last_audio_at = clock()
        self._jobs: list[threading.Thread] = []
        self.duplicates = 0
        self.turns = 0
        self._ptt_frames: list[bytes] = []

    # --- events -----------------------------------------------------------
    def _emit(self, kind: str, **data: Any) -> None:
        with self._lock:
            self._events.append({"seq": len(self._events), "type": kind, **data})
            if len(self._events) > 400:
                self._events = self._events[-200:]
                for i, ev in enumerate(self._events):
                    ev["seq"] = i

    def events_since(self, since: int) -> dict[str, Any]:
        self.check_alive()
        with self._lock:
            evs = [dict(e) for e in self._events if int(e["seq"]) >= max(0, int(since))]
            nxt = len(self._events)
        return {
            "ok": True,
            "session": self.id,
            "active": self.active,
            "mode": self.mode,
            "close_reason": self.close_reason,
            "label": self.label(),
            "state": self.state(),
            "events": evs,
            "next": nxt,
        }

    def state(self) -> str:
        if not self.active:
            return "ended"
        conv = self.conv
        if conv is not None and conv.speaking():
            return "speaking"
        if conv is not None and conv.busy():
            return "thinking"
        return "listening"

    def label(self) -> str:
        if not self.active:
            return ""
        if self.mode == "push_to_talk":
            return "● Recording — release to send"
        st = self.state()
        if st == "speaking":
            return "● In conversation — speaking, you can interrupt"
        if st == "thinking":
            return "● In conversation — thinking…"
        return "● In conversation — listening, tap to end"

    # --- lifecycle --------------------------------------------------------
    def start(self) -> bool:
        from sios.ui import live_conversation as lc
        from sios.voice.config import load_voice_settings

        cfg = load_voice_settings()
        conv = lc.LiveConversation(self.app, cfg, source=BrowserFrameSource(), transcribe=self._transcribe, clock=self._clock)
        if not conv.start(run_thread=False):
            self.close_reason = conv.close_reason or "no_microphone"
            return False
        self.conv = conv
        self.active = True
        self._last_audio_at = self._clock()
        self._apply_browser_aec()
        self._emit("started", mode=self.mode)
        return True

    def _apply_browser_aec(self) -> None:
        # The browser applies its own echo cancellation to the captured stream, so the
        # weak-tier "pause capture during TTS" fallback would only disable barge-in.
        conv = self.conv
        if conv is not None and conv.aec_status.backend == "pause-capture" and conv.cfg.barge_in_enabled:
            from sios.voice.aec import AECStatus

            conv.aec_status = AECStatus(
                enabled=True,
                active=True,
                backend="browser-webrtc",
                reason="Browser echo cancellation on the captured microphone stream",
            )

    def stop(self, reason: str = "user_tap") -> None:
        with self._lock:
            if self.conv is not None and self.conv.active:
                self.conv.stop(reason)
            was_active = self.active
            self.active = False
            if not self.close_reason:
                self.close_reason = (self.conv.close_reason if self.conv is not None else "") or reason
        if was_active:
            self._emit("ended", reason=self.close_reason)

    def _sync_active(self) -> None:
        if self.active and self.conv is not None and not self.conv.active:
            self.active = False
            self.close_reason = self.conv.close_reason or "ended"
            self._emit("ended", reason=self.close_reason)

    def check_alive(self) -> None:
        if self.active and self._clock() - self._last_audio_at > IDLE_ABANDON_S + float(
            getattr(getattr(self.conv, "cfg", None), "conversation_silence_timeout_s", 45.0)
        ):
            self.stop("browser_gone")
        self._sync_active()

    # --- audio ------------------------------------------------------------
    def push_audio(self, pcm: bytes, seq: int) -> dict[str, Any]:
        with self._lock:
            if not self.active or self.conv is None:
                return {"ok": False, "error": "not_active", "active": False, "close_reason": self.close_reason}
            if seq <= self._last_seq:
                self.duplicates += 1
                return {"ok": True, "duplicate": True, "active": self.active}
            self._last_seq = seq
            self._last_audio_at = self._clock()
            if self.mode == "push_to_talk":
                self._ptt_frames.append(pcm)
                return {"ok": True, "active": True}
            data = self._pending + pcm
            n = len(data) - (len(data) % FRAME_BYTES)
            self._pending = data[n:]
            self._apply_browser_aec()
            for off in range(0, n, FRAME_BYTES):
                if not self.conv.active:
                    break
                self.conv.feed(data[off:off + FRAME_BYTES], async_stt=True)
            # Silence timeout must also fire when the browser only sends silence.
            if self.conv.active:
                self.conv._check(self._clock())
        self._sync_active()
        return {"ok": True, "active": self.active, "close_reason": self.close_reason}

    def set_playback(self, speaking: bool) -> None:
        synth = self.app._active_synth
        synth.is_speaking = bool(speaking)
        self.app._voice_visual_state = "speaking" if speaking else "idle"
        if self.conv is not None and not speaking:
            self.conv.last_activity = self._clock()

    def finish_push_to_talk(self) -> dict[str, Any]:
        """Decode one held-button recording and answer it once."""
        with self._lock:
            pcm = b"".join(self._ptt_frames)
            self._ptt_frames = []
        result = None
        if pcm and self.conv is not None:
            try:
                result = self.conv._recognize(pcm)
            except Exception:
                result = None
        text = str(getattr(result, "text", "") or "").strip() if result is not None and getattr(result, "ok", False) else ""
        if text:
            self._on_transcript(text)
        else:
            self._emit("heard", text="I didn't catch that — hold the mic and try again.")
        self.stop("push_to_talk_done")
        return self.events_since(0)

    def drain(self, timeout_s: float = 10.0) -> None:
        """Wait for in-flight transcription and chat jobs (tests and bench)."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            stt = getattr(self.conv, "_stt_thread", None)
            jobs = [t for t in self._jobs if t.is_alive()]
            if (stt is None or not stt.is_alive()) and not jobs and not getattr(self.conv, "transcribing", False):
                break
            time.sleep(0.01)
        self._sync_active()

    # --- transcripts ------------------------------------------------------
    def _on_transcript(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        self.turns += 1
        self._emit("transcript", text=clean)
        job = threading.Thread(target=self._run_chat, args=(clean,), name="sios-web-conversation-chat", daemon=True)
        self._jobs.append(job)
        self._jobs = [t for t in self._jobs if t.is_alive() or t is job]
        if self.conv is not None:
            self.conv.begin_agent()
        job.start()

    def _run_chat(self, text: str) -> None:
        try:
            if self._chat is not None:
                res = self._chat(text, self.lang)
            else:
                res = default_chat(text, self.lang)
        except Exception:
            res = {"ok": False, "reply": "Something went wrong, but nothing was lost. I'm still listening."}
        finally:
            if self.conv is not None:
                self.conv.finish_agent()
        reply = str((res or {}).get("reply") or "").strip()
        data = (res or {}).get("data") if isinstance((res or {}).get("data"), dict) else {}
        if reply:
            self._emit(
                "reply",
                text=reply,
                speak=True,
                action=str((res or {}).get("action") or "reply"),
                undo_available=bool(data.get("undo_available")),
                pending=bool((res or {}).get("pending_proposal")),
            )


def default_chat(text: str, lang: str = "en") -> dict[str, Any]:
    """Same shared chat path as the desktop voice pipeline (act-first + undo, inline risk questions)."""
    from sios.ui.native_chat import handle_native_chat

    return handle_native_chat(text, lang=lang, input_style="voice")


def _detect_ram_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return float(line.split()[1]) / (1024.0 * 1024.0)
    except (OSError, ValueError, IndexError):
        pass
    return 8.0


_SESSIONS: dict[str, WebConversationSession] = {}
_SESSIONS_LOCK = threading.Lock()


def start_session(*, lang: str = "en", mode: str = "conversation", **kw: Any) -> dict[str, Any]:
    """Start a web conversation (or push-to-talk) session, ending any previous one."""
    want_ptt = mode == "push_to_talk"
    reason = "" if want_ptt else fallback_reason()
    if not want_ptt and not reason and kw.get("transcribe") is None and not _speech_engine_available():
        reason = "no_speech_engine"
    if reason:
        return {
            "ok": True,
            "mode": "push_to_talk" if reason == "hold_to_talk" else "type",
            "fallback": reason,
            "message": FALLBACK_MESSAGES[reason],
            "active": False,
        }
    sess = WebConversationSession(lang=lang, mode="push_to_talk" if want_ptt else "conversation", **kw)
    with _SESSIONS_LOCK:
        old = list(_SESSIONS.values())
        _SESSIONS.clear()
    for prev in old:
        prev.stop("replaced")
    if not sess.start():
        return {"ok": False, "mode": "type", "fallback": "no_microphone", "message": "No microphone detected — type your request instead.", "active": False}
    with _SESSIONS_LOCK:
        _SESSIONS[sess.id] = sess
    return {"ok": True, "session": sess.id, "mode": sess.mode, "active": True, "label": sess.label(), "state": sess.state()}


def get_session(session_id: str) -> WebConversationSession | None:
    with _SESSIONS_LOCK:
        return _SESSIONS.get(str(session_id or ""))


def decode_audio(data: dict[str, Any]) -> bytes | None:
    raw = data.get("pcm")
    if not isinstance(raw, str) or len(raw) > MAX_CHUNK_BYTES * 2:
        return None
    try:
        pcm = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(pcm) > MAX_CHUNK_BYTES or len(pcm) % 2:
        return None
    return pcm


def handle_request(path: str, data: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    """Route /api/voice/conversation/* POST requests. None means not ours."""
    if not path.startswith("/api/voice/conversation/"):
        return None
    action = path[len("/api/voice/conversation/"):]
    if action == "start":
        return 200, start_session(lang=str(data.get("lang") or "en"), mode=str(data.get("mode") or "conversation"))
    sess = get_session(str(data.get("session") or ""))
    if sess is None:
        return 404, {"ok": False, "error": "unknown_session", "active": False}
    if action == "audio":
        pcm = decode_audio(data)
        if pcm is None:
            return 400, {"ok": False, "error": "invalid_audio"}
        try:
            seq = int(data.get("seq", -1))
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "invalid_seq"}
        return 200, sess.push_audio(pcm, seq)
    if action == "events":
        try:
            since = int(data.get("since", 0))
        except (TypeError, ValueError):
            since = 0
        return 200, sess.events_since(since)
    if action == "playback":
        sess.set_playback(data.get("speaking") is True)
        return 200, {"ok": True, "active": sess.active}
    if action == "release":
        if sess.mode != "push_to_talk":
            return 400, {"ok": False, "error": "not_push_to_talk"}
        return 200, sess.finish_push_to_talk()
    if action == "stop":
        sess.stop("user_tap")
        return 200, sess.events_since(0)
    return 404, {"ok": False, "error": "not_found"}
