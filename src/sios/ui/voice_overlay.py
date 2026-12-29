"""Voice-first omnipresence controller, live wake listener, streaming partials & hold-to-talk (U92/U93).

Provides:
- HoldToTalkStateMachine: real hold-to-talk (press records, release sends) with automatic
  toggle fallback for quick taps or global-hotkey setups that cannot detect key release.
- StreamingTranscriptWorker: bounded chunked re-decoding on a worker thread so partial
  words appear in the overlay while speaking without blocking GTK.
- WakeOverlayListener: local, energy-gated wake-word listener wired to LiveWakeFrameSource
  (pw-record / parec / parecord / arecord / sounddevice), strictly OFF by default until
  enabled in Settings, stops immediately when disabled or on screen lock / suspend, and
  keeps idle CPU tiny.
- VoiceOverlayController: coordinates summon -> barge-in -> live partials -> local STT ->
  existing router & task chaining (preserving confirmations/approvals) -> concise local
  TTS reply (overlay-only) with barge-in and graceful no-mic text fallback.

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

from sios.voice.capture import DEFAULT_FRAME_MS, DEFAULT_SAMPLE_RATE, LiveWakeFrameSource, MicrophoneStream
from sios.voice.config import VoiceSettings, load_voice_settings
from sios.voice.stt import STTResult
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector
from sios.voice.wake import ListeningState, VoicePrivacyAudit, WakeWordEngine

_MARKDOWN_STRIP_RE = re.compile(r"```[\s\S]*?```|`([^`]+)`|\*\*([^*]+)\*\*|__([^_]+)__|^\s*[-*•]\s*", re.M)
_WS_RE = re.compile(r"\s+")

HOLD_TO_TALK_THRESHOLD_S = 0.25


def short_spoken_summary(reply: str, *, max_chars: int = 220) -> str:
    """Distill an overlay reply into a concise, natural spoken answer for local TTS."""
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


class HoldToTalkStateMachine:
    """Real hold-to-talk with automatic toggle fallback.

    - Hold >= threshold_s and release -> sends immediately ("stop_send").
    - Quick tap (< threshold_s) or setups without key-release events -> stays recording
      in toggle mode until the next press ("stop_toggle").
    - Key auto-repeat while already holding is ignored ("ignore_repeat").
    """

    def __init__(self, *, hold_threshold_s: float = HOLD_TO_TALK_THRESHOLD_S) -> None:
        self.hold_threshold_s = max(0.05, float(hold_threshold_s))
        self.holding: bool = False
        self.toggle_active: bool = False
        self._press_ts: float = 0.0

    @property
    def active(self) -> bool:
        return self.holding or self.toggle_active

    def on_press(self, *, now: float | None = None) -> str:
        ts = time.monotonic() if now is None else float(now)
        if self.holding:
            return "ignore_repeat"
        if self.toggle_active:
            self.toggle_active = False
            self._press_ts = 0.0
            return "stop_toggle"
        self.holding = True
        self._press_ts = ts
        return "start"

    def on_release(self, *, now: float | None = None) -> str:
        ts = time.monotonic() if now is None else float(now)
        if not self.holding:
            return "noop"
        held_s = max(0.0, ts - self._press_ts)
        self.holding = False
        self._press_ts = 0.0
        if held_s >= self.hold_threshold_s:
            self.toggle_active = False
            return "stop_send"
        self.toggle_active = True
        return "continue_toggle"

    def on_toggle_only(self) -> str:
        """Fallback entry point when key-release events are unavailable (e.g. labwc external keybind)."""
        if self.active:
            self.holding = False
            self.toggle_active = False
            self._press_ts = 0.0
            return "stop_toggle"
        self.holding = False
        self.toggle_active = True
        self._press_ts = 0.0
        return "start"

    def on_cancel(self) -> str:
        was_active = self.active
        self.holding = False
        self.toggle_active = False
        self._press_ts = 0.0
        return "cancel" if was_active else "noop"


class StreamingTranscriptWorker:
    """Bounded worker-thread partial transcript decoder for live overlay feedback.

    Periodically snapshots at most `max_window_bytes` of in-memory PCM and runs local STT
    on a background daemon thread so the GTK main loop never blocks.
    """

    def __init__(
        self,
        *,
        snapshot_pcm_fn: Callable[[int], bytes],
        stt_fn: Callable[[bytes], STTResult],
        on_partial: Callable[[str], None],
        interval_s: float = 0.45,
        min_new_bytes: int = 4800,
        max_window_bytes: int = 256000,
        max_partials: int = 40,
        privacy_audit: VoicePrivacyAudit | None = None,
    ) -> None:
        self._snapshot_pcm_fn = snapshot_pcm_fn
        self._stt_fn = stt_fn
        self._on_partial = on_partial
        self._interval_s = max(0.02, float(interval_s))
        self._min_new_bytes = max(320, int(min_new_bytes))
        self._max_window_bytes = max(3200, int(max_window_bytes))
        self._max_partials = max(1, int(max_partials))
        self._privacy_audit = privacy_audit
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self.decodes_run: int = 0
        self.partials_emitted: int = 0
        self.last_partial: str = ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        if self.running:
            return True
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="sios-partial-stt", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)

    def _loop(self) -> None:
        last_len = 0
        while not self._stop_evt.wait(self._interval_s):
            if self.decodes_run >= self._max_partials:
                break
            try:
                pcm = self._snapshot_pcm_fn(self._max_window_bytes)
            except Exception:
                pcm = b""
            if not pcm or (len(pcm) - last_len) < self._min_new_bytes:
                continue
            last_len = len(pcm)
            if self._privacy_audit is not None:
                self._privacy_audit.record_pcm_processed(len(pcm), stage="stt_partial")
            self.decodes_run += 1
            try:
                res = self._stt_fn(pcm)
            except Exception:
                continue
            if self._stop_evt.is_set():
                break
            text = (res.text or "").strip() if res and res.ok else ""
            if text and text != self.last_partial:
                self.last_partial = text
                self.partials_emitted += 1
                try:
                    self._on_partial(text)
                except Exception:
                    pass


@dataclass
class VoiceOverlayState:
    """Observable UI state for the voice-first Ask SiOS overlay."""

    overlay_open: bool = False
    listening: bool = False
    thinking: bool = False
    speaking: bool = False
    wake_enabled: bool = False
    wake_listening_active: bool = False
    wake_status_text: str = ""
    global_htt_enabled: bool = True
    global_htt_key: str = "RightAlt"
    global_htt_active: bool = False
    global_htt_status_text: str = ""
    capture_backend: str = "none"
    mic_available: bool = True
    indicator_text: str = "Mic off"
    live_transcript: str = ""
    partial_transcript: str = ""
    last_reply: str = ""
    last_spoken: str = ""
    barge_in_count: int = 0
    network_bytes_sent: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class WakeOverlayListener:
    """Bounded-CPU local wake-phrase listener (strictly OFF by default).

    Can read from a LiveWakeFrameSource (pw-record / parec / parecord / arecord /
    sounddevice) or an injected frame_source_fn. Idle CPU stays tiny because silence
    frames only pass a lightweight integer RMS energy check (VoiceActivityDetector)
    and block on the kernel pipe or sleep between frames.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        phrase: str = "Hey SiOS",
        on_wake: Callable[[str], None] | None = None,
        spotter_fn: Callable[[bytes], str] | None = None,
        frame_source_fn: Callable[[], bytes | None] | None = None,
        live_source: LiveWakeFrameSource | None = None,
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
        _disp = (phrase or "Hey SiOS").strip()
        self._phrase_display = "Hey SiOS" if _disp.lower() == "hey sios" else _disp
        self._on_wake = on_wake
        self._spotter_fn = spotter_fn
        self._frame_source_fn = frame_source_fn
        self._live_source = live_source
        self._frame_sleep_s = max(0.01, float(frame_sleep_s))
        self._min_spot_interval_s = max(0.2, float(min_spot_interval_s))
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_spot_ts: float = 0.0
        self._paused_reason: str = ""
        self.mic_available: bool = True
        self.backend: str = "none"
        self.status_text: str = "Wake word off"
        self.frames_processed: int = 0
        self.spotter_calls: int = 0
        self.wake_triggers: int = 0

    @property
    def enabled(self) -> bool:
        return bool(self.wake_engine.enabled)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def paused_for_power(self) -> bool:
        return bool(self._paused_reason)

    @property
    def status_label(self) -> str:
        if not self.wake_engine.enabled:
            return "Mic off"
        if self._paused_reason:
            return f"Wake paused ({self._paused_reason})"
        if self.running:
            return f'● Wake listening ("{self._phrase_display}", local)'
        if not self.mic_available:
            return "Wake on — no mic detected"
        return ListeningState.WAKE_ARMED.indicator_label

    def set_enabled(self, enabled: bool) -> bool:
        self.wake_engine.enabled = bool(enabled)
        self.privacy_audit.wake_word_enabled = bool(enabled)
        if not enabled:
            self._paused_reason = ""
            self.stop()
            self.status_text = "Wake word off"
        return self.wake_engine.enabled

    def pause_for_lock_or_suspend(self, reason: str = "locked") -> None:
        """Stop live capture immediately when the screen locks or the system suspends."""
        self._paused_reason = (reason or "locked").strip()
        self.stop()
        self.status_text = f"Wake listener paused ({self._paused_reason})"

    def resume_after_unlock(self) -> bool:
        """Resume live capture after unlock/resume only if wake word is still enabled."""
        self._paused_reason = ""
        if not self.wake_engine.enabled:
            return False
        return self.start()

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
        if not self.wake_engine.enabled or self._paused_reason:
            return False
        if self.running:
            return True
        if self._live_source is not None:
            ok = self._live_source.start()
            self.backend = self._live_source.backend
            self.mic_available = bool(ok)
            self.status_text = self._live_source.status_text
            if not ok:
                return False
        elif self._frame_source_fn is None:
            self.mic_available = False
            self.status_text = "No microphone source configured — type instead."
            return False
        else:
            self.mic_available = True
            self.backend = "injected"
            self.status_text = "Listening locally"

        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="sios-wake-listener", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        if self._live_source is not None:
            try:
                self._live_source.stop()
            except Exception:
                pass
        th = self._thread
        self._thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)

    def _loop(self) -> None:
        while not self._stop_evt.is_set() and self.wake_engine.enabled:
            frame: bytes | None = None
            if self._live_source is not None:
                try:
                    frame = self._live_source.read_frame(timeout_s=0.05)
                except Exception:
                    frame = None
                if frame:
                    try:
                        self.feed_frame(frame)
                    except Exception:
                        pass
                elif not self._live_source.running:
                    break
            else:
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
        rem = self.endpointer.flush()
        if rem and self.wake_engine.enabled and not self._stop_evt.is_set():
            try:
                self.spotter_calls += 1
                transcript = self._spotter_fn(rem) if self._spotter_fn is not None else ""
                matched, trailing = self.wake_engine.feed_transcript(transcript)
                if matched:
                    self.wake_triggers += 1
                    if self._on_wake is not None:
                        self._on_wake(trailing)
            except Exception:
                pass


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
        snapshot_pcm_fn: Callable[[int], bytes] | None = None,
        stt_fn: Callable[[bytes], STTResult] | None = None,
        route_fn: Callable[[str, Any], dict[str, Any]] | None = None,
        speak_fn: Callable[[str], bool] | None = None,
        stop_speak_fn: Callable[[], bool] | None = None,
        is_speaking_fn: Callable[[], bool] | None = None,
        wake_frame_source_fn: Callable[[], bytes | None] | None = None,
        live_wake_source: LiveWakeFrameSource | None = None,
        partial_interval_s: float = 0.45,
    ) -> None:
        self.settings = (settings or load_voice_settings()).normalized()
        self._on_open_overlay = on_open_overlay
        self._on_close_overlay = on_close_overlay
        self._on_focus_text = on_focus_text
        self._on_state_change = on_state_change
        self._start_capture_fn = start_capture_fn
        self._stop_capture_fn = stop_capture_fn
        self._snapshot_pcm_fn = snapshot_pcm_fn
        self._stt_fn = stt_fn
        self._route_fn = route_fn
        self._speak_fn = speak_fn
        self._stop_speak_fn = stop_speak_fn
        self._is_speaking_fn = is_speaking_fn
        self._partial_interval_s = float(partial_interval_s)
        self._partial_worker: StreamingTranscriptWorker | None = None
        self.hold_to_talk = HoldToTalkStateMachine()

        self.privacy_audit = VoicePrivacyAudit(
            in_memory_only=not self.settings.store_audio_opt_in,
            store_audio_opt_in=self.settings.store_audio_opt_in,
            wake_word_enabled=self.settings.wake_word_enabled,
        )
        from sios.ui.global_hold_to_talk import GlobalHoldToTalkMonitor

        self.state = VoiceOverlayState(
            wake_enabled=self.settings.wake_word_enabled,
            global_htt_enabled=self.settings.global_hold_to_talk_enabled,
            global_htt_key=self.settings.global_hold_to_talk_key,
            indicator_text="Wake armed (local)" if self.settings.wake_word_enabled else "Mic off",
        )
        self.wake_listener = WakeOverlayListener(
            enabled=self.settings.wake_word_enabled,
            phrase=self.settings.wake_word_phrase,
            on_wake=self._handle_wake_trigger,
            spotter_fn=self._spot_pcm,
            frame_source_fn=wake_frame_source_fn,
            live_source=live_wake_source,
            privacy_audit=self.privacy_audit,
        )
        self.global_htt_monitor = GlobalHoldToTalkMonitor(
            enabled=self.settings.global_hold_to_talk_enabled,
            key=self.settings.global_hold_to_talk_key,
            on_press=self._handle_global_htt_press,
            on_release=self._handle_global_htt_release,
            on_cancel=self._handle_global_htt_cancel,
        )
        self.state.global_htt_status_text = self.global_htt_monitor.status_text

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
            return self.wake_listener.status_label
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
            started = self.wake_listener.start()
            self.state.wake_listening_active = bool(started)
            self.state.capture_backend = self.wake_listener.backend
            self.state.wake_status_text = self.wake_listener.status_text
            if not started and not self.wake_listener.mic_available:
                self.state.mic_available = False
        else:
            self.wake_listener.stop()
            self.state.wake_listening_active = False
            self.state.wake_status_text = self.wake_listener.status_text
        if not self.state.listening and not self.state.speaking and not self.state.thinking:
            self.state.indicator_text = self._idle_indicator()
        self._emit()
        return self.state.wake_enabled

    def _handle_global_htt_press(self) -> None:
        self.state.global_htt_active = True
        self.state.global_htt_status_text = self.global_htt_monitor.status_text
        self.summon_voice(source="global_htt")

    def _handle_global_htt_release(self) -> None:
        self.state.global_htt_active = False
        self.state.global_htt_status_text = self.global_htt_monitor.status_text
        self.finish_listening_and_run()

    def _handle_global_htt_cancel(self) -> None:
        self.state.global_htt_active = False
        self.state.global_htt_status_text = self.global_htt_monitor.status_text
        self._stop_partial_worker()
        if self._stop_capture_fn is not None and self.state.listening:
            try:
                self._stop_capture_fn()
            except Exception:
                pass
        self.state.listening = False
        self.state.partial_transcript = ""
        self.state.indicator_text = self._idle_indicator()
        self._emit()

    def set_global_htt_enabled(self, enabled: bool) -> bool:
        """Toggle session-wide global hold-to-talk (fail-closed when off)."""
        self.settings.global_hold_to_talk_enabled = bool(enabled)
        self.state.global_htt_enabled = bool(enabled)
        self.global_htt_monitor.set_enabled(bool(enabled))
        self.state.global_htt_active = self.global_htt_monitor.holding
        self.state.global_htt_status_text = self.global_htt_monitor.status_text
        self._emit()
        return self.state.global_htt_enabled

    def set_global_htt_key(self, key: str) -> str:
        """Change the configured allow-listed global hold-to-talk key."""
        norm = self.global_htt_monitor.set_key(key)
        self.settings.global_hold_to_talk_key = norm
        self.state.global_htt_key = norm
        self.state.global_htt_status_text = self.global_htt_monitor.status_text
        self._emit()
        return norm

    def on_screen_lock(self, locked: bool) -> None:
        """Stop wake & global hold-to-talk on screen lock; resume on unlock only if enabled."""
        if locked:
            self.wake_listener.pause_for_lock_or_suspend("locked")
            self.state.wake_listening_active = False
            self.global_htt_monitor.on_screen_lock(True)
            self.state.global_htt_active = False
        else:
            resumed = self.wake_listener.resume_after_unlock()
            self.state.wake_listening_active = bool(resumed)
            self.global_htt_monitor.on_screen_lock(False)
        self.state.wake_status_text = self.wake_listener.status_text
        self.state.global_htt_status_text = self.global_htt_monitor.status_text
        if not self.state.listening and not self.state.speaking and not self.state.thinking:
            self.state.indicator_text = self._idle_indicator()
        self._emit()

    def on_system_suspend(self, suspending: bool) -> None:
        """Stop wake & global hold-to-talk before suspend; resume after wake only if enabled."""
        if suspending:
            self.wake_listener.pause_for_lock_or_suspend("suspended")
            self.state.wake_listening_active = False
            self.global_htt_monitor.on_system_suspend(True)
            self.state.global_htt_active = False
        else:
            resumed = self.wake_listener.resume_after_unlock()
            self.state.wake_listening_active = bool(resumed)
            self.global_htt_monitor.on_system_suspend(False)
        self.state.wake_status_text = self.wake_listener.status_text
        self.state.global_htt_status_text = self.global_htt_monitor.status_text
        if not self.state.listening and not self.state.speaking and not self.state.thinking:
            self.state.indicator_text = self._idle_indicator()
        self._emit()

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

    def _start_partial_worker(self) -> None:
        self._stop_partial_worker()
        if self._snapshot_pcm_fn is None or self._stt_fn is None:
            return
        self._partial_worker = StreamingTranscriptWorker(
            snapshot_pcm_fn=self._snapshot_pcm_fn,
            stt_fn=self._stt_fn,
            on_partial=self._on_partial_transcript,
            interval_s=self._partial_interval_s,
            privacy_audit=self.privacy_audit,
        )
        self._partial_worker.start()

    def _stop_partial_worker(self) -> None:
        w = self._partial_worker
        self._partial_worker = None
        if w is not None:
            w.stop()

    def _on_partial_transcript(self, text: str) -> None:
        self.state.partial_transcript = text
        self.state.live_transcript = text
        self._emit()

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
            self.state.partial_transcript = ""
            self.state.indicator_text = "Listening…"
            self.state.live_transcript = "Listening…"
            self._start_partial_worker()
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
        self._stop_partial_worker()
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

        still_timer = threading.Timer(
            1.2,
            lambda: (
                setattr(self.state, "indicator_text", "Still thinking…"),
                self._emit(),
            ) if self.state.thinking else None,
        )
        still_timer.daemon = True
        still_timer.start()
        try:
            if self._route_fn is not None:
                routed = self._route_fn(cleaned, context)
            else:
                from sios.ui.native_chat import handle_native_chat

                routed = handle_native_chat(cleaned, input_style="voice", context=context)
        finally:
            still_timer.cancel()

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
        self._stop_partial_worker()
        self.global_htt_monitor.stop()
        self.hold_to_talk.on_cancel()
        self.barge_in()
        self.wake_listener.stop()
        self.state.overlay_open = False
        self.state.listening = False
        self.state.thinking = False
        self.state.wake_listening_active = False
        self.state.indicator_text = self._idle_indicator()
        if self._on_close_overlay is not None:
            try:
                self._on_close_overlay()
            except Exception:
                pass
        self._emit()
