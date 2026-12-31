"""Live call-style conversation for the native SiOS desktop (ADR 0187).

The microphone is opened only for an active, consented conversation. Audio is
processed in memory, and there is no polling while no conversation is open.
"""

from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

_GAME_NAMES = frozenset({"gamescope", "gamescope-wl", "steam_app", "retroarch", "supertuxkart", "minetest", "luanti", "0ad"})
_BROWSER_NAMES = ("firefox", "chromium", "chrome", "brave")
_CALL_NAMES = (
    "zoom", "teams", "skype", "discord", "jitsi", "linphone", "signal", "telegram",
    "firefox", "chromium", "chrome", "brave", "slack", "element", "webex", "jami",
)


def active(app: Any) -> Any | None:
    conv = getattr(app, "_conversation", None)
    return conv if conv is not None and conv.active else None


def enabled(cfg: Any) -> bool:
    return bool(
        cfg is not None
        and getattr(cfg, "conversation_mode_enabled", False)
        and not getattr(cfg, "hold_to_talk_only", False)
    )


def screen_locked(app: Any) -> bool:
    if getattr(app, "_screen_locked", False):
        return True
    guard = getattr(app, "_lock_guard", None)
    # An explicit desktop tap can work on sessions without a logind lock service.
    # Actual lock or suspend always closes the conversation.
    return bool(
        guard is not None
        and (
            getattr(guard, "lock_state", "") == "locked"
            or getattr(guard, "suspended", False)
            or getattr(guard, "swaylock_active", False)
        )
    )


def _game_running() -> bool:
    uid = os.getuid() if hasattr(os, "getuid") else -1
    try:
        entries = os.scandir("/proc")
    except OSError:
        return False
    with entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat(follow_symlinks=False).st_uid != uid:
                    continue
                base = Path(entry.path)
                name = (base / "comm").read_text(encoding="utf-8", errors="replace").strip().lower()
                if name in _GAME_NAMES or name.startswith("steam_app"):
                    return True
                if name in ("reaper", "python3", "wine", "wine64", "wine64-preload", "wine-preloader"):
                    args = (base / "cmdline").read_bytes()[:4096].decode("utf-8", errors="replace").lower()
                    if "steamlaunch" in args or "/steamapps/common/" in args:
                        return True
            except OSError:
                continue
    return False


def _call_recording(ignore_browser_capture: bool = False) -> bool:
    if not shutil.which("pactl"):
        return False
    try:
        proc = subprocess.run(
            ["pactl", "-f", "json", "list", "source-outputs"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if proc.returncode != 0:
            return False
        streams = json.loads(proc.stdout or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    if not isinstance(streams, list):
        return False
    for stream in streams:
        if not isinstance(stream, dict) or stream.get("corked"):
            continue
        props = stream.get("properties") or {}
        if not isinstance(props, dict):
            continue
        if str(props.get("application.process.id", "")) == str(os.getpid()):
            continue
        role = str(props.get("media.role", "")).lower()
        name = " ".join(
            str(props.get(k, ""))
            for k in ("application.name", "application.process.binary", "application.id")
        ).lower()
        if role in ("phone", "communication"):
            return True
        # The web shell's own browser microphone capture is not a call (ADR 0190).
        if ignore_browser_capture and any(k in name for k in _BROWSER_NAMES):
            continue
        if any(k in name for k in _CALL_NAMES):
            return True
    return False


def suppression_reason(app: Any, cfg: Any) -> str:
    if not getattr(cfg, "suppress_in_games_calls", True):
        return ""
    if _game_running():
        return "game"
    if _call_recording(ignore_browser_capture=bool(getattr(app, "_web_shell_capture", False))):
        return "call"
    ctrl = getattr(app, "_ctrl", None)
    # Goals mark games and calls active; honour these while the goal is current.
    if ctrl is not None and getattr(ctrl, "goal_result", None) is not None:
        if getattr(ctrl, "helper_game_running", False):
            return "game"
        if getattr(ctrl, "helper_call_active", False):
            return "call"
    return ""


class LiveConversation:
    def __init__(
        self,
        app: Any,
        cfg: Any,
        *,
        source: Any = None,
        transcribe: Callable[[bytes], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.cfg = cfg
        self.source = source
        self._transcribe = transcribe
        self._clock = clock
        self.active = False
        self.close_reason = ""
        self.last_activity = clock()
        self.transcribing = False
        self.agent_jobs = 0
        self.last_spoken = ""
        self.turns = 0
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._worker: Any = None
        self._thread: threading.Thread | None = None
        self._stt_thread: threading.Thread | None = None
        self._last_check = clock()
        self._was_speaking = False
        self._barge = False
        self._barge_frames = 0
        self._tail_frames = 0
        self._recent: deque[bytes] = deque(maxlen=10)
        self._last_label = ""
        self._hotplug: Any = None
        self._injected_source = source is not None
        self._calib_frames: list[bytes] = []
        self._calibrated = False
        self._level_frames: list[bytes] = []
        self._level_checked = False
        self.last_mic_check: Any = None
        # Utterances captured while the previous turn was still being transcribed or
        # answered (ADR 0191). Kept in memory only, bounded, processed in spoken order.
        self._held: deque[bytes] = deque()
        self._held_bytes = 0
        self._held_lock = threading.Lock()
        self._level_speech_frames = 0

        ram_gb = float(getattr(app, "_ram_gb", 8.0) or 8.0)
        self.hardware_tier = "weak" if ram_gb < 4.5 else ("strong" if ram_gb >= 14.0 else "mid")
        from sios.voice.aec import AECStatus, SelfVoiceRejector, choose_aec_strategy
        from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector, vad_profile_for_tier

        prof = vad_profile_for_tier(self.hardware_tier)
        self.endpointer = EndpointingStateMachine(
            min_speech_ms=prof.min_speech_ms,
            silence_timeout_ms=prof.silence_timeout_ms,
            onset_confirm_frames=prof.onset_confirm_frames,
            vad=VoiceActivityDetector(
                energy_threshold=prof.energy_threshold,
                noise_margin=prof.noise_margin,
                max_speech_zcr=prof.max_speech_zcr,
                use_silero=False,
            ),
        )
        self.aec_status: AECStatus = choose_aec_strategy(cfg, None, hardware_tier=self.hardware_tier)
        self._rejector = SelfVoiceRejector(min_speech_frames=3)

    def start(self, *, run_thread: bool = True) -> bool:
        app = self.app
        if self.source is None:
            from sios.voice.capture import LiveWakeFrameSource

            self.source = LiveWakeFrameSource(preferred_mic=self.cfg.preferred_mic)
        self.active = True
        app._conversation = self
        wl = getattr(app, "_wake_listener", None)
        if wl is not None:
            wl.stop()
        try:
            started = bool(self.source.start())
        except Exception:
            started = False
        if not started:
            self.stop("no_microphone")
            app._ctrl.voice_mic_available = False
            _message(app, "No microphone detected — type your request instead.")
            return False
        app._ctrl.voice_mic_available = True
        self._refresh_aec_and_status()
        self.last_activity = self._clock()
        refresh_ui(app)
        if run_thread:
            if not self._injected_source:
                self._start_hotplug()
            self._thread = threading.Thread(target=self._loop, name="sios-conversation", daemon=True)
            self._thread.start()
        return True

    def _refresh_aec_and_status(self) -> None:
        from sios.voice.aec import choose_aec_strategy, detect_pipewire_aec, save_voice_runtime_status

        dev = getattr(self.source, "device", None)
        if self._injected_source:
            detected = detect_pipewire_aec(devices=[dev] if dev is not None else [])
        else:
            detected = detect_pipewire_aec(devices=[dev] if dev is not None else None)
        self.aec_status = choose_aec_strategy(self.cfg, detected, hardware_tier=self.hardware_tier)
        mic_id = str(getattr(dev, "id", "") or "")
        mic_name = str(getattr(dev, "name", "") or mic_id or "System default")
        save_voice_runtime_status(
            {
                "aec_active": self.aec_status.active,
                "aec_backend": self.aec_status.backend,
                "aec_label": self.aec_status.label,
                "chosen_mic": mic_id,
                "mic_name": mic_name,
                "level_status": self.last_mic_check.status if self.last_mic_check else "listening",
                "level_label": self.last_mic_check.level_label if self.last_mic_check else "Listening",
                "last_rms": self.last_mic_check.rms if self.last_mic_check else 0.0,
                "last_peak": self.last_mic_check.peak if self.last_mic_check else 0.0,
                "noise_floor": self.endpointer.vad.noise_floor,
                "message": self.last_mic_check.message if self.last_mic_check else "",
            }
        )

    def _start_hotplug(self) -> None:
        try:
            from sios.voice.capture import HotPlugMonitor

            mon = HotPlugMonitor(preferred_mic=self.cfg.preferred_mic, poll_interval_s=3.0)
            mon.on_change(self._on_mic_hotplug)
            mon.start()
            self._hotplug = mon
        except Exception:
            self._hotplug = None

    def _on_mic_hotplug(self, status: Any) -> None:
        if not self.active or self._stop.is_set() or not getattr(status, "available", False):
            return
        dev = getattr(status, "device", None)
        if dev is None:
            return
        cur = getattr(self.source, "device", None)
        if cur is not None and getattr(cur, "id", "") == dev.id:
            return
        from sios.voice.capture import LiveWakeFrameSource

        new_src = LiveWakeFrameSource(preferred_mic=dev.id)
        if not new_src.start():
            return
        old_src = self.source
        self.source = new_src
        self._calibrated = False
        self._calib_frames.clear()
        self._level_checked = False
        self._level_frames.clear()
        if old_src is not None:
            try:
                old_src.stop()
            except Exception:
                pass
        self._refresh_aec_and_status()

    def begin_agent(self) -> None:
        with self._lock:
            self.agent_jobs += 1
            self.last_activity = self._clock()

    def finish_agent(self) -> bool:
        with self._lock:
            self.agent_jobs = max(0, self.agent_jobs - 1)
            self.last_activity = self._clock()
        self._flush_held()
        return False

    # --- queued turns (ADR 0191) -------------------------------------------
    def _hold_while_busy(self, frame: bytes) -> None:
        """Keep endpointing while the previous turn is processed; queue finished utterances."""
        now = self._clock()
        if self.speaking() and self.cfg.barge_in_enabled and self.aec_status.backend != "pause-capture":
            # Barge-in semantics stay the same while a reply plays during processing.
            if not self._barge:
                self._was_speaking = True
                self._recent.append(frame)
                synth = getattr(self.app, "_active_synth", None)
                ref = getattr(synth, "playback_ref", None) if synth is not None else None
                ref_window = ref.recent_window() if ref is not None else b""
                self._rejector.set_noise_floor(self.endpointer.vad.noise_floor)
                decision = self._rejector.process_frame(
                    frame, ref_window=ref_window, pipewire_aec_active=self.aec_status.active
                )
                if not decision.triggered:
                    return
                self._barge = True
                self._was_speaking = False
                self._rejector.reset()
                self.app._GLib.idle_add(self._interrupt)
                self.endpointer.reset()
                for prev in self._recent:
                    self.endpointer.feed(prev)
                self._recent.clear()
        elif self.speaking():
            return
        vad, utterance = self.endpointer.feed(frame)
        if vad.is_speech:
            self.last_activity = now
        if utterance is not None:
            self._barge = False
            with self._held_lock:
                if len(self._held) < 3 and self._held_bytes + len(utterance) <= 16000 * 2 * 30:
                    self._held.append(utterance)
                    self._held_bytes += len(utterance)
            # The agent may have finished while this utterance was being captured.
            self._flush_held()

    def _flush_held(self) -> None:
        """Start transcribing the oldest queued utterance once nothing else is in flight."""
        with self._held_lock:
            if not self._held or not self.active or self._stop.is_set():
                return
            if self.transcribing or (self.agent_jobs > 0 and not self._pending_confirmation()):
                return
            pcm = self._held.popleft()
            self._held_bytes -= len(pcm)
            self.transcribing = True
        self._stt_thread = threading.Thread(
            target=self._decode, args=(pcm, True), name="sios-conversation-stt", daemon=True
        )
        self._stt_thread.start()

    def _check_mic_level(self, frame: bytes) -> None:
        """Judge mic gain only after real speech energy, or after a long silent window (ADR 0191)."""
        from sios.voice.vad import frame_rms_and_zcr

        self._level_frames.append(frame)
        if len(self._level_frames) > 400:
            del self._level_frames[: len(self._level_frames) - 400]
        rms, _zcr = frame_rms_and_zcr(frame)
        if rms >= 0.0008:
            self._level_speech_frames += 1
        heard_speech = self._level_speech_frames >= 5 and len(self._level_frames) >= 20
        long_silence = len(self._level_frames) >= 200  # ~6 s with no speech-like energy
        if not (heard_speech or long_silence):
            return
        self._level_checked = True
        from sios.voice.capture import analyze_mic_frames

        window = self._level_frames[-100:] if heard_speech else list(self._level_frames)
        chk = analyze_mic_frames(window)
        self.last_mic_check = chk
        self._level_frames.clear()
        self._refresh_aec_and_status()
        if not chk.ok and chk.message:
            self.app._GLib.idle_add(lambda msg=chk.message: (self.app._set_overlay_transcript(msg), False)[1])

    def _pending_confirmation(self) -> bool:
        bridge = getattr(self.app, "_confirm_bridge", None)
        try:
            return bool(bridge is not None and bridge.has_pending())
        except Exception:
            return False

    def speaking(self) -> bool:
        synth = getattr(self.app, "_active_synth", None)
        return bool(
            getattr(self.app, "_voice_visual_state", "idle") == "speaking"
            or (synth is not None and getattr(synth, "is_speaking", False))
        )

    def busy(self) -> bool:
        if self.transcribing:
            return True
        return self.agent_jobs > 0 and not self._pending_confirmation()

    def label(self) -> str:
        if self.speaking():
            return "● Mic on — speaking, you can interrupt" if self.cfg.barge_in_enabled else "● Mic on — speaking"
        if self.busy():
            return "● Mic on — thinking…"
        return "● Listening — tap to end conversation"

    def _check(self, now: float) -> bool:
        if not self.active:
            return False
        if screen_locked(self.app):
            self._async_stop("screen_locked")
            return False
        if now - self._last_check >= 3.0:
            self._last_check = now
            from sios.voice.config import load_voice_settings

            latest = load_voice_settings()
            if not enabled(latest) or (latest.mic_consent_asked and not latest.mic_consent_granted):
                self._async_stop("permission_or_mode_changed")
                return False
            self.cfg.conversation_silence_timeout_s = latest.conversation_silence_timeout_s
            reason = suppression_reason(self.app, latest)
            if reason:
                self._async_stop("suppressed:" + reason)
                return False
        speaking = self.speaking()
        if self.busy() or speaking:
            self.last_activity = now
        elif now - self.last_activity >= float(self.cfg.conversation_silence_timeout_s):
            self._async_stop("silence_timeout")
            return False
        label = self.label()
        if label != self._last_label:
            self._last_label = label
            self.app._GLib.idle_add(self._refresh)
        return True

    def _refresh(self) -> bool:
        if active(self.app) is self:
            refresh_ui(self.app)
        return False

    def _async_stop(self, reason: str) -> None:
        self._stop.set()
        try:
            self.source.stop()
        except Exception:
            pass
        self.app._GLib.idle_add(lambda: (self.stop(reason), False)[1])

    def feed(self, frame: bytes, *, async_stt: bool = True) -> None:
        if not self.active or self._stop.is_set():
            return
        now = self._clock()
        if not self._check(now):
            return
        if self.busy():
            self._hold_while_busy(frame)
            return
        if self._held and not self.transcribing:
            self._flush_held()

        speaking = self.speaking()
        if speaking and not self._barge:
            self._was_speaking = True
            if self.aec_status.backend == "pause-capture" or not self.cfg.barge_in_enabled:
                self._rejector.reset()
                return
            self._recent.append(frame)
            synth = getattr(self.app, "_active_synth", None)
            ref = getattr(synth, "playback_ref", None) if synth is not None else None
            ref_window = ref.recent_window() if ref is not None else b""
            self._rejector.set_noise_floor(self.endpointer.vad.noise_floor)
            decision = self._rejector.process_frame(
                frame,
                ref_window=ref_window,
                pipewire_aec_active=self.aec_status.active,
            )
            self._barge_frames = decision.consecutive_frames
            if not decision.triggered:
                return
            self._barge = True
            self._was_speaking = False
            self._rejector.reset()
            self.app._GLib.idle_add(self._interrupt)
            self.endpointer.reset()
            for prev in self._recent:
                self.endpointer.feed(prev)
            self._recent.clear()
            self.last_activity = now
            return

        if not speaking and self._was_speaking:
            self._was_speaking = False
            self._tail_frames = 4
            self._barge_frames = 0
            self._rejector.reset()
            self._recent.clear()
            self.endpointer.reset()
        if self._tail_frames > 0:
            self._tail_frames -= 1
            return

        # Passive room noise-floor calibration from the first quiet frames (ADR 0189)
        if not self._calibrated and getattr(self.cfg, "auto_noise_calibrate", True):
            self._calib_frames.append(frame)
            if len(self._calib_frames) >= 5:
                self._calibrated = True
                floor = self.endpointer.vad.calibrate_noise_floor(self._calib_frames)
                self._rejector.set_noise_floor(floor)
                self._calib_frames.clear()

        if not self._level_checked:
            self._check_mic_level(frame)

        vad, utterance = self.endpointer.feed(frame)
        if vad.is_speech:
            self.last_activity = now
        if utterance is not None:
            self._barge = False
            self._barge_frames = 0
            self.transcribing = True
            if async_stt:
                self._stt_thread = threading.Thread(
                    target=self._decode, args=(utterance, True), name="sios-conversation-stt", daemon=True
                )
                self._stt_thread.start()
            else:
                self._decode(utterance, False)

    def _interrupt(self) -> bool:
        if active(self.app) is self:
            self.app._barge_in_stop_speaking()
            refresh_ui(self.app)
        return False

    def _recognize(self, pcm: bytes) -> Any:
        if self._transcribe is not None:
            return self._transcribe(pcm)
        from sios.voice.pipeline import latency_stt_plan
        from sios.voice.stt import STTWorker, select_stt_plan, transcribe_pcm

        comfort = getattr(self.app, "_comfort_mode", "balanced")
        if self._worker is None:
            plan = select_stt_plan(self.cfg, ram_gb=float(getattr(self.app, "_ram_gb", 8.0)), comfort_mode=comfort)
            if plan.engine == "faster-whisper":
                if plan.hardware_class != "weak":
                    plan = latency_stt_plan(plan)
                self._worker = STTWorker(plan)
        result = transcribe_pcm(pcm, settings=self.cfg, comfort_mode=comfort, worker=self._worker)
        if result.ok and result.text:
            from sios.voice.stt import check_stt_quality

            if not check_stt_quality(
                result.text,
                avg_logprob=result.avg_logprob,
                compression_ratio=result.compression_ratio or 1.0,
                no_speech_prob=result.no_speech_prob,
            )[0]:
                from dataclasses import replace

                result = replace(result, ok=False, text="")
        return result

    def _decode(self, pcm: bytes, schedule: bool) -> None:
        result = None
        try:
            result = self._recognize(pcm)
        except Exception:
            result = None
        finally:
            if not self.active:
                self._close_worker()
        if schedule:
            self.app._GLib.idle_add(self.handle_transcript, result)
        else:
            self.handle_transcript(result)

    def _close_worker(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            try:
                worker.close()
            except Exception:
                pass

    def handle_transcript(self, result: Any) -> bool:
        self.transcribing = False
        if active(self.app) is not self or self._stop.is_set():
            return False
        self.last_activity = self._clock()
        app = self.app
        if result is None or not getattr(result, "ok", False) or not str(getattr(result, "text", "")).strip():
            app._set_overlay_transcript("Listening…")
            refresh_ui(app)
            self._flush_held()
            return False
        text = str(result.text).strip()
        from sios.voice.pipeline import CONVERSATION_CLOSE_REPLIES, _CONVERSATION_END_RE

        pending = self._pending_confirmation() or bool(getattr(app, "_pending_router_proposal", False))
        end_phrase = bool(_CONVERSATION_END_RE.match(text))
        if end_phrase:
            # Drop follow-ups queued after "bye" before anything else can start them.
            with self._held_lock:
                self._held.clear()
                self._held_bytes = 0
        # A pending risky action must still receive a "stop" as a refusal.
        if end_phrase and pending and text.lower().strip(" .!?") in ("stop", "arrête", "arrete", "стоп", "хватит"):
            self.begin_agent()
            app._submit_voice_text(text)
            self.finish_agent()
            self.stop("user_end")
            return False
        if end_phrase:
            from sios.voice.lang import detect_spoken_language

            lang = detect_spoken_language(
                text,
                stt_lang=getattr(result, "language", None),
                stt_prob=float(getattr(result, "language_probability", 0.0) or 0.0),
            ).language
            self.stop("user_end")
            reply = CONVERSATION_CLOSE_REPLIES.get(lang, CONVERSATION_CLOSE_REPLIES["en"])
            app._set_reply_display(reply)
            if app._voice_cfg.enabled:
                app._speak_reply_async(reply)
            return False
        app._set_overlay_transcript(f"Heard: {text}")
        self.turns += 1
        app._submit_voice_text(text)
        refresh_ui(app)
        # Queued follow-ups run only after this turn was handed over, in spoken order.
        self._flush_held()
        return False

    def _loop(self) -> None:
        try:
            while self.active and not self._stop.is_set():
                frame = self.source.read_frame(timeout_s=0.1)
                if frame:
                    self.feed(frame)
                elif not self.source.running:
                    if self.active and not self._stop.is_set():
                        self._async_stop("microphone_disconnected")
                    break
                elif not self._check(self._clock()):
                    break
        except Exception:
            if self.active and not self._stop.is_set():
                self._async_stop("capture_error")
        finally:
            try:
                self.source.stop()
            except Exception:
                pass
            stt = self._stt_thread
            if stt is None or not stt.is_alive():
                self._close_worker()

    def stop(self, reason: str = "user_tap") -> None:
        if not self.active:
            return
        self.active = False
        self.close_reason = reason
        self._stop.set()
        with self._held_lock:
            self._held.clear()
            self._held_bytes = 0
        try:
            from sios.core.conversation_context import clear_conversation_context

            clear_conversation_context()
        except Exception:
            pass
        if self._hotplug is not None:
            try:
                self._hotplug.stop()
            except Exception:
                pass
            self._hotplug = None
        if self.source is not None:
            try:
                self.source.stop()
            except Exception:
                pass
        app = self.app
        if getattr(app, "_conversation", None) is self:
            app._conversation = None
        stt = self._stt_thread
        if self._thread is None and (stt is None or not stt.is_alive()):
            self._close_worker()
        if reason == "user_end" and self.speaking():
            app._barge_in_stop_speaking()
        if reason in ("user_tap", "screen_locked", "window_closed", "hold_to_talk") and self.speaking():
            app._barge_in_stop_speaking()
        app._set_overlay_transcript("")
        if not self.speaking():
            app._set_voice_visual_state("thinking" if self.agent_jobs > 0 else "idle")
        refresh_ui(app)
        if reason.startswith("suppressed:"):
            _message(app, "I stopped listening because a game or call is active. You can type or use hold-to-talk.")
        elif reason in ("microphone_disconnected", "capture_error"):
            _message(app, "The microphone stopped. Type your request or tap the mic to try again.")
        if reason != "window_closed" and reason != "hold_to_talk":
            try:
                wl = getattr(app, "_wake_listener", None)
                if (
                    wl is not None
                    and app._voice_cfg.wake_word_enabled
                    and not screen_locked(app)
                    and not getattr(wl, "paused_for_power", False)
                ):
                    wl.start()
            except Exception:
                pass


def _message(app: Any, text: str) -> None:
    app._set_reply_display(text)


def refresh_ui(app: Any) -> None:
    conv = active(app)
    label = conv.label() if conv is not None else ""
    for attr in ("_conversation_indicator", "_conversation_float_indicator"):
        widget = getattr(app, attr, None)
        if widget is not None:
            try:
                if label:
                    widget.set_label(label)
                widget.set_visible(bool(conv))
            except Exception:
                pass
    floating = getattr(app, "_conversation_float", None)
    if floating is not None:
        try:
            floating.set_visible(bool(conv))
        except Exception:
            pass
    if conv is not None:
        lbl = getattr(app, "voice_indicator_lbl", None)
        if lbl is not None:
            lbl.set_label(label)
    else:
        conv_any = getattr(app, "_conversation", None)
        if conv_any is None:
            lbl = getattr(app, "voice_indicator_lbl", None)
            if lbl is not None and lbl.get_label().startswith("● ") and (
                "Listening —" in lbl.get_label() or "Mic on" in lbl.get_label()
            ):
                lbl.set_label(app._idle_voice_state().indicator_label)


def build_indicator(app: Any, overlay: Any) -> None:
    Gtk = app._Gtk
    indicator = Gtk.Button(label="● Listening — tap to end conversation")
    indicator.add_css_class("sios-pill-btn-accent")
    indicator.set_halign(Gtk.Align.CENTER)
    indicator.set_valign(Gtk.Align.START)
    indicator.set_margin_top(12)
    indicator.set_tooltip_text("End the voice conversation and turn off the microphone")
    indicator.connect("clicked", lambda _b: end(app, "user_tap"))
    indicator.set_visible(False)
    overlay.add_overlay(indicator)
    app._conversation_indicator = indicator

    consent = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    consent.add_css_class("sios-quick-drawer")
    consent.set_halign(Gtk.Align.CENTER)
    consent.set_valign(Gtk.Align.START)
    consent.set_margin_top(60)
    consent.set_visible(False)
    overlay.add_overlay(consent)
    app._conversation_consent_box = consent


def _show_floating(app: Any) -> None:
    if getattr(app, "_conversation_float", None) is not None:
        refresh_ui(app)
        return
    Gtk = getattr(app, "_Gtk", None)
    if Gtk is None or getattr(app, "win", None) is None:
        return
    try:
        from sios.ui.command_overlay import detect_layer_shell

        ls = detect_layer_shell()
        if ls is None:
            return
        win = Gtk.Window()
        win.set_decorated(False)
        win.set_title("SiOS microphone")
        ls.init_for_window(win)
        ls.set_layer(win, ls.Layer.OVERLAY)
        ls.set_anchor(win, ls.Edge.TOP, True)
        ls.set_anchor(win, ls.Edge.RIGHT, True)
        ls.set_keyboard_mode(win, ls.KeyboardMode.NONE)
        ls.set_margin(win, ls.Edge.TOP, 12)
        ls.set_margin(win, ls.Edge.RIGHT, 12)
        btn = Gtk.Button(label="● Listening — tap to end conversation")
        btn.add_css_class("sios-pill-btn-accent")
        btn.connect("clicked", lambda _b: end(app, "user_tap"))
        win.set_child(btn)
        app._conversation_float = win
        app._conversation_float_indicator = btn
        refresh_ui(app)
    except Exception:
        app._conversation_float = None
        app._conversation_float_indicator = None


def end(app: Any, reason: str = "user_tap") -> None:
    conv = active(app)
    if conv is not None:
        conv.stop(reason)


def _settings(app: Any) -> Any:
    from sios.voice.config import load_voice_settings

    try:
        return load_voice_settings()
    except Exception:
        return app._voice_cfg


def save_consent(app: Any, granted: bool) -> Any:
    from sios.voice.config import save_voice_settings

    cfg = _settings(app)
    cfg.mic_consent_asked = True
    cfg.mic_consent_granted = bool(granted)
    if granted:
        cfg.conversation_mode_enabled = True
        cfg.hold_to_talk_only = False
    cfg = save_voice_settings(cfg)
    app._voice_cfg = cfg
    synth = getattr(app, "_active_synth", None)
    if synth is not None and hasattr(synth, "settings"):
        synth.settings = cfg
    return cfg


def show_consent(app: Any, *, start_after: bool = False) -> None:
    box = getattr(app, "_conversation_consent_box", None)
    if box is None:
        return
    child = box.get_first_child()
    while child is not None:
        box.remove(child)
        child = box.get_first_child()
    from sios.first_boot import MIC_CONSENT_PROMPT

    Gtk = app._Gtk
    label = Gtk.Label(label=MIC_CONSENT_PROMPT)
    label.set_wrap(True)
    label.set_max_width_chars(55)
    box.append(label)
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    row.set_halign(Gtk.Align.CENTER)

    def choose(granted: bool) -> None:
        box.set_visible(False)
        save_consent(app, granted)
        if granted and start_after:
            start(app)
        elif not granted:
            _message(app, "Microphone conversation is off. You can turn it on later in Control Center.")

    yes = Gtk.Button(label="Allow microphone")
    yes.add_css_class("sios-btn-primary")
    yes.connect("clicked", lambda _b: choose(True))
    no = Gtk.Button(label="Not now")
    no.add_css_class("sios-btn-secondary")
    no.connect("clicked", lambda _b: choose(False))
    row.append(yes)
    row.append(no)
    box.append(row)
    box.set_visible(True)
    win = getattr(app, "win", None)
    if win is not None:
        try:
            win.present()
        except Exception:
            pass


def start(app: Any, *, trigger: str = "mic_tap") -> bool:
    cfg = _settings(app)
    if not enabled(cfg):
        return False
    if screen_locked(app):
        return False
    if not cfg.mic_consent_asked:
        if trigger == "wake" and cfg.wake_word_enabled:
            # Enabling "Hey SiOS" was an explicit opt-in to local microphone use.
            pass
        else:
            show_consent(app, start_after=True)
            return False
    elif not cfg.mic_consent_granted:
        if trigger != "wake":
            show_consent(app, start_after=True)
        return False
    reason = suppression_reason(app, cfg)
    if reason:
        _message(app, "Conversation is paused during a game or call. You can type or use hold-to-talk.")
        return False
    existing = active(app)
    if existing is not None:
        return True
    app._voice_cfg = cfg
    synth = getattr(app, "_active_synth", None)
    if synth is not None and hasattr(synth, "settings"):
        synth.settings = cfg
    ok = LiveConversation(app, cfg).start()
    if ok:
        _show_floating(app)
    return ok


def toggle(app: Any) -> bool:
    """Handle a mic tap. Return False to preserve optional hold-to-talk behavior."""
    conv = active(app)
    if conv is not None:
        conv.stop("user_tap")
        return True
    rec = getattr(app, "_recorder", None)
    if rec is not None and getattr(rec, "recording", False):
        return False
    if not enabled(_settings(app)):
        return False
    start(app)
    return True


def on_wake(app: Any, trailing: str = "") -> bool:
    command = (trailing or "").strip()
    cfg = _settings(app)
    if not enabled(cfg):
        app.open_floating_command_overlay(start_listening=not bool(command), initial_transcript=command)
        return False
    if command:
        app.open_floating_command_overlay(start_listening=False)
        start(app, trigger="wake")
        app._submit_voice_text(command)
    else:
        app.open_floating_command_overlay(start_listening=False)
        start(app, trigger="wake")
    return False


def add_desktop_settings(app: Any, body: Any) -> None:
    """Add conversation and app-install permissions to the native settings drawer."""
    from sios.security.priv_helper import is_app_install_permission_granted, set_app_install_permission
    from sios.voice.config import save_voice_settings

    Gtk = app._Gtk
    row = Gtk.FlowBox()
    row.set_selection_mode(Gtk.SelectionMode.NONE)
    row.set_max_children_per_line(3)

    def add(label_fn: Callable[[Any], str], toggle_fn: Callable[[Any], None]) -> None:
        btn = Gtk.Button(label=label_fn(_settings(app)))
        btn.add_css_class("sios-pill-btn")

        def clicked(_b: Any) -> None:
            cfg = _settings(app)
            toggle_fn(cfg)
            btn.set_label(label_fn(_settings(app)))

        btn.connect("clicked", clicked)
        row.append(btn)

    def store(cfg: Any) -> None:
        app._voice_cfg = save_voice_settings(cfg)
        conv = active(app)
        if conv is not None and (
            not enabled(cfg) or (cfg.mic_consent_asked and not cfg.mic_consent_granted)
        ):
            conv.stop("permission_or_mode_changed")

    def mic(cfg: Any) -> None:
        granted = not cfg.mic_consent_granted
        cfg.mic_consent_asked = True
        cfg.mic_consent_granted = granted
        cfg.conversation_mode_enabled = True
        store(cfg)

    def hold(cfg: Any) -> None:
        cfg.hold_to_talk_only = not cfg.hold_to_talk_only
        if not cfg.hold_to_talk_only:
            cfg.conversation_mode_enabled = True
        store(cfg)

    def timeout(cfg: Any) -> None:
        choices = (15.0, 30.0, 45.0, 60.0, 120.0)
        cfg.conversation_silence_timeout_s = next(
            (v for v in choices if v > cfg.conversation_silence_timeout_s), choices[0]
        )
        store(cfg)

    add(lambda c: "Conversation microphone: " + ("Allowed" if c.mic_consent_granted else "Off"), mic)
    add(lambda c: "Tap Mic: " + ("Hold-to-talk" if not enabled(c) else "Continuous conversation"), hold)
    add(lambda c: f"End conversation after: {int(c.conversation_silence_timeout_s)} s", timeout)
    add(
        lambda _c: "Let SiOS install and set up apps for me: "
        + ("On" if is_app_install_permission_granted() else "Off"),
        lambda _c: set_app_install_permission(not is_app_install_permission_granted()),
    )
    body.append(row)
