"""Voice-first omnipresence controller and bounded wake listener (Upgrade 92 / ADR 0168).

Provides:
- WakeOverlayListener: local, energy-gated wake-word listener that stays OFF by default
  until the user turns it on in Settings, with bounded idle CPU for weak hardware.
- VoiceOverlayController: coordinates summon -> barge-in -> local STT -> live transcript
  -> existing router & task chaining (preserving all confirmations/approvals) -> concise
  local TTS reply with barge-in, and graceful no-mic text fallback.

Privacy & safety invariants:
- Strictly local STT and TTS only (zero network bytes sent for audio).
- Zero disk audio persistence (strictly in-memory PCM).
- Never bypasses NativeApprovalVerifier, NativeConfirmBridge, or confirmation prompts.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable

from sios.voice.capture import DEFAULT_FRAME_MS, DEFAULT_SAMPLE_RATE, MicrophoneStream
from sios.voice.config import VoiceSettings, load_voice_settings
from sios.voice.stt import STTResult
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector
from sios.voice.wake import ListeningState, VoicePrivacyAudit, WakeWordEngine

_MARKDOWN_STRIP_RE = re.compile(r"\x60\x60\x60[\s\S]*?\x60\x60\x60|\x60([^\x60]+)\x60|\*\*([^*]+)\*\*|__([^_]+)__|^\s*[-*•]\s*", re.M)
_WS_RE = re.compile(r"\s+")


def short_spoken_summary(reply: str, *, max_chars: int = 220) -> str:
    """Distill a reply into a concise, natural spoken answer for local TTS."""
    raw = (reply or "").strip()
    if not raw:
        return ""
    cleaned = _MARKDOWN_STRIP_RE.sub(lambda m: m.group(1) or m.group(2) or m.group(3) or "", raw)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    joined = " ".join(lines)
    joined = _WS_RE.sub(" ", joined).strip()
    if len(joined) <= max_chars:
        return joined
    cut = joined[:max_chars]
    for sep in (". ", "! ", "? "):
        idx = cut.rfind(sep)
        if idx >= max_chars // 2:
            return cut[: idx + 1].strip()
    return cut.rstrip(" ,;:") + "."


@dataclass
class VoiceOverlayState:
    """Observable UI state for the voice-first Ask SiOS overlay."""

    overlay_open: bool = False
    listening: bool = False
    thinking: bool = False
    speaking: bool = False
    wake_enabled: bool = False
    mic_available: bool = True
    indicator_text: str = "Mic off"
    live_transcript: str = ""
    last_reply: str = ""
    last_spoken: str = ""
    barge_in_count: int = 0
    network_bytes_sent: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class WakeOverlayListener:
    """Bounded-CPU local wake-phrase listener (strictly OFF by default).

    Idle CPU stays tiny because silence frames only pass a lightweight integer
    RMS energy check (VoiceActivityDetector) and sleep between frames; the local
    STT spotter is never invoked on silence and is rate-limited under noise.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        phrase: str = "Hey SiOS",
        on_wake: Callable[[str], None] | None = None,
        spotter_fn: Callable[[bytes], str] | None = None,
        frame_source_fn: Callable[[], bytes | None] | None = None,
        frame_sleep_s: float = 0.04,
        min_spot_interval_s: float = 1.5,
        privacy_audit: VoicePrivacyAudit | None = None,
    ) -> None:
        self.privacy_audit = privacy_audit or VoicePrivacyAudit(
            in_memory_only=True,
            store_audio_opt_in=False,
            wake_word_enabled=bool(enabled),
        )
        self.wake_engine = WakeWordEngine(
            enabled=bool(enabled),
            phrase=phrase,
            spotter_fn=spotter_fn,
            privacy_audit=self.privacy_audit,
        )
        self.vad = VoiceActivityDetector(sample_rate=DEFAULT_SAMPLE_RATE)
        self.endpointer = EndpointingStateMachine(frame_ms=DEFAULT_FRAME_MS, vad=self.vad)
        self._on_wake = on_wake
        self._spotter_fn = spotter_fn
        self._frame_source_fn = frame_source_fn
        self._frame_sleep_s = max(0.01, float(frame_sleep_s))
        self._min_spot_interval_s = max(0.2, float(min_spot_interval_s))
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_spot_ts: float = 0.0
        self.frames_processed: int = 0
        self.spotter_calls: int = 0
        self.wake_triggers: int = 0

    @property
    def enabled(self) -> bool:
        return bool(self.wake_engine.enabled)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def set_enabled(self, enabled: bool) -> bool:
        self.wake_engine.enabled = bool(enabled)
        self.privacy_audit.wake_word_enabled = bool(enabled)
        if not enabled:
            self.stop()
        return self.wake_engine.enabled

    def feed_frame(self, frame: bytes) -> tuple[bool, str]:
        """Process one 30 ms 16 kHz mono PCM frame in memory (zero disk/network)."""
        if not self.wake_engine.enabled or not frame:
            return False, ""
        self.frames_processed += 1
        self.privacy_audit.record_pcm_processed(len(frame), stage="wake")
        vad_res, maybe_utt = self.endpointer.feed(frame)
        self.wake_engine.feed_pcm_frame(frame, is_speech=vad_res.is_speech)
        if maybe_utt is None:
            return False, ""
        now = time.monotonic()
        if (now - self._last_spot_ts) < self._min_spot_interval_s:
            return False, ""
        self._last_spot_ts = now
        self.spotter_calls += 1
        transcript = self._spotter_fn(maybe_utt) if self._spotter_fn is not None else ""
        matched, trailing = self.wake_engine.feed_transcript(transcript)
        if matched:
            self.wake_triggers += 1
            if self._on_wake is not None:
                self._on_wake(trailing)
        return matched, trailing

    def feed_pcm_stream(self, pcm_bytes: bytes) -> tuple[bool, str]:
        """Feed an entire in-memory PCM buffer through VAD + wake spotting."""
        if not self.wake_engine.enabled or not pcm_bytes:
            return False, ""
        self.endpointer.reset()
        stream = MicrophoneStream(injected_pcm=pcm_bytes)
        for frame in stream.frames():
            matched, trailing = self.feed_frame(frame)
            if matched:
                return True, trailing
        rem = self.endpointer.flush()
        if rem:
            self.spotter_calls += 1
            transcript = self._spotter_fn(rem) if self._spotter_fn is not None else ""
            matched, trailing = self.wake_engine.feed_transcript(transcript)
            if matched:
                self.wake_triggers += 1
                if self._on_wake is not None:
                    self._on_wake(trailing)
                return True, trailing
        return False, ""

    def start(self) -> bool:
        """Start the bounded background listener only when wake_word_enabled is True."""
        if not self.wake_engine.enabled:
            return False
        if self.running:
            return True
        if self._frame_source_fn is None:
            return False
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="sios-wake-listener", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)

    def _loop(self) -> None:
        while not self._stop_evt.is_set() and self.wake_engine.enabled:
            frame = None
            try:
                if self._frame_source_fn is not None:
                    frame = self._frame_source_fn()
            except Exception:
                frame = None
            if frame:
                try:
                    self.feed_frame(frame)
                except Exception:
                    pass
            self._stop_evt.wait(self._frame_sleep_s)


class VoiceOverlayController:
    """Orchestrates voice-first Ask SiOS overlay interactions locally with zero network audio."""

    def __init__(
        self,
        settings: VoiceSettings | None = None,
        *,
        on_open_overlay: Callable[[], None] | None = None,
        on_close_overlay: Callable[[], None] | None = None,
        on_focus_text: Callable[[], None] | None = None,
        on_state_change: Callable[[VoiceOverlayState], None] | None = None,
        start_capture_fn: Callable[[], bool] | None = None,
        stop_capture_fn: Callable[[], bytes] | None = None,
        stt_fn: Callable[[bytes], STTResult] | None = None,
        route_fn: Callable[[str, Any], dict[str, Any]] | None = None,
        speak_fn: Callable[[str], bool] | None = None,
        stop_speak_fn: Callable[[], bool] | None = None,
        is_speaking_fn: Callable[[], bool] | None = None,
        wake_frame_source_fn: Callable[[], bytes | None] | None = None,
    ) -> None:
        self.settings = (settings or load_voice_settings()).normalized()
        self._on_open_overlay = on_open_overlay
        self._on_close_overlay = on_close_overlay
        self._on_focus_text = on_focus_text
        self._on_state_change = on_state_change
        self._start_capture_fn = start_capture_fn
        self._stop_capture_fn = stop_capture_fn
        self._stt_fn = stt_fn
        self._route_fn = route_fn
        self._speak_fn = speak_fn
        self._stop_speak_fn = stop_speak_fn
        self._is_speaking_fn = is_speaking_fn

        self.privacy_audit = VoicePrivacyAudit(
            in_memory_only=not self.settings.store_audio_opt_in,
            store_audio_opt_in=self.settings.store_audio_opt_in,
            wake_word_enabled=self.settings.wake_word_enabled,
        )
        self.state = VoiceOverlayState(
            wake_enabled=self.settings.wake_word_enabled,
            indicator_text="Wake armed (local)" if self.settings.wake_word_enabled else "Mic off",
        )
        self.wake_listener = WakeOverlayListener(
            enabled=self.settings.wake_word_enabled,
            phrase=self.settings.wake_word_phrase,
            on_wake=self._handle_wake_trigger,
            spotter_fn=self._spot_pcm,
            frame_source_fn=wake_frame_source_fn,
            privacy_audit=self.privacy_audit,
        )

    def _emit(self) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change(self.state)
            except Exception:
                pass

    def _idle_indicator(self) -> str:
        if not self.state.mic_available:
            return "No mic — type instead"
        if self.state.wake_enabled:
            return ListeningState.WAKE_ARMED.indicator_label
        return "Mic off"

    def _spot_pcm(self, pcm: bytes) -> str:
        if not pcm or self._stt_fn is None:
            return ""
        self.privacy_audit.record_pcm_processed(len(pcm), stage="stt")
        res = self._stt_fn(pcm)
        return res.text if res.ok else ""

    def _handle_wake_trigger(self, trailing_command: str) -> None:
        self.barge_in()
        self.state.overlay_open = True
        if self._on_open_overlay is not None:
            self._on_open_overlay()
        if trailing_command.strip():
            self.state.live_transcript = trailing_command.strip()
            self._emit()
            self.submit_transcript(trailing_command.strip())
        else:
            self.summon_voice(source="wake")

    def set_wake_enabled(self, enabled: bool) -> bool:
        """Toggle local wake-word listening (off by default until user enables in Settings)."""
        self.settings.wake_word_enabled = bool(enabled)
        self.state.wake_enabled = bool(enabled)
        self.wake_listener.set_enabled(bool(enabled))
        if enabled:
            self.wake_listener.start()
        else:
            self.wake_listener.stop()
        if not self.state.listening and not self.state.speaking and not self.state.thinking:
            self.state.indicator_text = self._idle_indicator()
        self._emit()
        return self.state.wake_enabled

    def barge_in(self) -> bool:
        """Interrupt active local TTS immediately when the user speaks, taps mic, or presses Esc."""
        if not self.settings.barge_in_enabled:
            return False
        currently_speaking = self.state.speaking or (
            self._is_speaking_fn is not None and bool(self._is_speaking_fn())
        )
        if not currently_speaking:
            return False
        stopped = True
        if self._stop_speak_fn is not None:
            try:
                stopped = bool(self._stop_speak_fn())
            except Exception:
                stopped = True
        self.state.speaking = False
        if stopped:
            self.state.barge_in_count += 1
        if not self.state.listening:
            self.state.indicator_text = self._idle_indicator()
        self._emit()
        return stopped

    def summon_voice(self, *, source: str = "ptt") -> VoiceOverlayState:
        """Open Ask SiOS overlay and start listening immediately (graceful fallback if no mic)."""
        self.barge_in()
        self.state.overlay_open = True
        if self._on_open_overlay is not None:
            self._on_open_overlay()

        started = False
        if self._start_capture_fn is not None:
            try:
                started = bool(self._start_capture_fn())
            except Exception:
                started = False

        if started:
            self.state.mic_available = True
            self.state.listening = True
            self.state.thinking = False
            self.state.indicator_text = "Listening…"
            self.state.live_transcript = "Listening…"
            self._emit()
            return self.state

        self.state.mic_available = False
        self.state.listening = False
        self.state.thinking = False
        self.state.indicator_text = "No mic — type instead"
        self.state.live_transcript = ""
        self.state.last_reply = "No microphone detected — type your request above instead."
        if self._on_focus_text is not None:
            try:
                self._on_focus_text()
            except Exception:
                pass
        self._emit()
        return self.state

    def update_live_transcript(self, text: str) -> None:
        self.state.live_transcript = (text or "").strip()
        self._emit()

    def finish_listening_and_run(
        self,
        pcm_bytes: bytes | None = None,
        *,
        context: Any = None,
        speak_reply: bool = True,
    ) -> dict[str, Any]:
        """Stop mic capture, transcribe in memory, route through router/chaining, and speak short reply."""
        audio = pcm_bytes
        if audio is None and self._stop_capture_fn is not None:
            try:
                audio = self._stop_capture_fn()
            except Exception:
                audio = b""
        self.state.listening = False
        if not audio:
            self.state.thinking = False
            self.state.indicator_text = self._idle_indicator()
            self._emit()
            return {"ok": False, "transcript": "", "reply": "", "spoken": ""}

        self.state.thinking = True
        self.state.indicator_text = "Thinking…"
        self._emit()

        self.privacy_audit.record_pcm_processed(len(audio), stage="stt")
        if self._stt_fn is None:
            self.state.thinking = False
            self.state.indicator_text = self._idle_indicator()
            self._emit()
            return {"ok": False, "transcript": "", "reply": "Local speech-to-text is not ready.", "spoken": ""}

        stt_res = self._stt_fn(audio)
        if not stt_res.ok or not stt_res.text.strip():
            self.state.thinking = False
            self.state.indicator_text = self._idle_indicator()
            self._emit()
            return {"ok": False, "transcript": "", "reply": "", "spoken": ""}

        transcript = stt_res.text.strip()
        self.state.live_transcript = transcript
        self._emit()
        return self.submit_transcript(transcript, context=context, speak_reply=speak_reply)

    def submit_transcript(
        self,
        transcript: str,
        *,
        context: Any = None,
        speak_reply: bool = True,
    ) -> dict[str, Any]:
        """Route a finalized transcript through existing router/chaining and speak a short reply."""
        cleaned = (transcript or "").strip()
        if not cleaned:
            self.state.thinking = False
            self.state.indicator_text = self._idle_indicator()
            self._emit()
            return {"ok": False, "transcript": "", "reply": "", "spoken": ""}

        self.state.thinking = True
        self.state.indicator_text = "Thinking…"
        self._emit()

        if self._route_fn is not None:
            routed = self._route_fn(cleaned, context)
        else:
            from sios.ui.native_chat import handle_native_chat

            routed = handle_native_chat(cleaned, context=context)

        reply = str(routed.get("reply") or "")
        self.state.last_reply = reply
        self.state.thinking = False

        spoken = short_spoken_summary(reply) if (speak_reply and self.settings.enabled) else ""
        did_speak = False
        if spoken and self._speak_fn is not None:
            self.state.speaking = True
            self.state.indicator_text = "Speaking…"
            self._emit()
            try:
                did_speak = bool(self._speak_fn(spoken))
            except Exception:
                did_speak = False
            self.state.speaking = False
            self.state.last_spoken = spoken if did_speak else ""

        self.state.indicator_text = self._idle_indicator()
        self.state.network_bytes_sent = self.privacy_audit.network_bytes_sent
        self._emit()
        return {
            "ok": True,
            "transcript": cleaned,
            "reply": reply,
            "spoken": spoken if did_speak else "",
            "routed": routed,
            "needs_confirm": bool(routed.get("needs_confirm") or routed.get("pending_confirm") or routed.get("pending_proposal")),
            "privacy": self.privacy_audit.to_dict(),
        }

    def close(self) -> None:
        self.barge_in()
        self.wake_listener.stop()
        self.state.overlay_open = False
        self.state.listening = False
        self.state.thinking = False
        self.state.indicator_text = self._idle_indicator()
        if self._on_close_overlay is not None:
            try:
                self._on_close_overlay()
            except Exception:
                pass
        self._emit()
