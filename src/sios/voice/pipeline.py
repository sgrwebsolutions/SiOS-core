"""End-to-end local Voice Input Pipeline wired to Goal Engine, Chat Agent, and TTS.

Features:
- Microphone capture via PipeWire/PulseAudio/ALSA with hot-plug and graceful text fallback.
- Local wake word ("Hey SiOS" / EN / FR / RU, off by default) + Push-to-Talk.
- Adaptive VAD + endpointing with pre-roll.
- Barge-in: user speech or PTT immediately interrupts active TTS playback.
- Hardware-fit local STT (EN/FR/RU auto-detect) strictly in memory.
- Suppression during games, fullscreen apps, and active calls (reuses SuppressionContext).
- Spoken confirmation gate for risky actions (fail-closed in EN/FR/RU).
- Goal Engine + Chat Agent routing with spoken reply.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from pathlib import Path
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from sios.goals.engine import GoalEngine
from sios.goals.intents import parse_goal_intent
from sios.goals.system import get_goal_system
from sios.hardware import HardwareProfile
from sios.helper.detector import SuppressionContext
from sios.voice.capture import (
    DEFAULT_FRAME_MS,
    DEFAULT_SAMPLE_RATE,
    AudioDevice,
    HotPlugMonitor,
    MicrophoneStatus,
    MicrophoneStream,
)
from sios.voice.config import VoiceSettings, load_voice_settings
from sios.voice.confirm import ConfirmationOutcome, VoiceConfirmationGate
from sios.voice.lang import detect_spoken_language, tts_language_support
from sios.voice.progress import SpokenProgressEvent, SpokenProgressReporter
from sios.voice.stt import STTResult, STTPlan, STTWorker, select_stt_plan, transcribe_pcm
from sios.voice.stt import _cached_faster_whisper_models
from sios.voice.tts import VoiceSynthesizer
from sios.voice.vad import EndpointingStateMachine, EndpointState, VoiceActivityDetector
from sios.voice.wake import ListeningState, VoicePrivacyAudit, WakeTierPolicy, WakeWordEngine, select_wake_policy


def latency_stt_plan(plan: STTPlan) -> STTPlan:
    """ADR 0058: prefer multilingual 'small' for voice turns when it is cached.

    'tiny'/'base' drop the wake phrase and garble FR/RU commands (measured wake
    11-12/14), so the latency path keeps 'small' and speeds it up with a tiny
    language-ID pass plus language-conditioned decoding instead.
    """
    import os
    from dataclasses import replace

    if os.environ.get("SIOS_VOICE_LATENCY_STT", "1") == "0":
        return plan
    if plan.engine != "faster-whisper" or plan.model == "" or plan.model.endswith(".en"):
        return plan
    # >4 CPU threads made small erratic on this box (occasional 5-12 s decodes).
    threads = max(1, min(4, plan.threads))
    if plan.model == "small":
        return replace(plan, threads=threads)
    if "small" in _cached_faster_whisper_models():
        return replace(plan, model="small", threads=threads, reason=plan.reason + "; ADR 0058 latency path uses cached small, <=4 threads")
    return plan


SPECULATIVE_SILENCE_FRAMES = 3  # ~90 ms of trailing silence -> start speculative STT
RISKY_STEP_KINDS = {"delete", "format", "remove_package", "system_config", "sudo_install", "risky"}
_FOLLOW_UP_END_RE = re.compile(r"^\s*(?:thanks|thank you|that\'s all|done|nevermind|never mind|merci|c\'est bon|terminé|fini|спасибо|всё|все|готово)[!.?\s]*$", re.I)


@dataclass
class VoiceTurnResult:
    ok: bool
    mode: str  # "ptt" | "wake" | "text_fallback" | "suppressed"
    listening_state: str
    transcript: str = ""
    language: str = "en"
    wake_triggered: bool = False
    barge_in_triggered: bool = False
    suppressed_reason: str = ""
    route: str = ""  # "goal" | "chat" | "cancelled" | "none"
    goal_id: str = ""
    reply_text: str = ""
    spoken_reply: bool = False
    confirmation: dict[str, Any] | None = None
    used_follow_up: bool = False
    barge_in_latency_ms: float = 0.0
    tts_language_fallback: bool = False
    tts_language_note: str = ""
    language_confidence: float = 0.0
    latency_ms: float = 0.0
    earcon_played: bool = False
    follow_up_turns: list[dict[str, Any]] = field(default_factory=list)
    privacy: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _has_speech(pcm: bytes, threshold: int = 500) -> bool:
    """Cheap energy check so trailing silence is not re-processed as a turn."""
    import array

    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return False
    step = 160  # 10 ms
    loud = 0
    for i in range(0, len(samples) - step, step):
        acc = 0
        for v in samples[i : i + step]:
            acc += v * v
        if (acc / step) ** 0.5 > threshold:
            loud += 1
            if loud >= 5:
                return True
    return False


def _plan_is_risky(plan: Any) -> tuple[bool, str]:
    """Inspect a GoalPlan for risky steps or warnings requiring spoken confirmation."""
    warnings = getattr(plan, "warnings", None) or []
    if warnings:
        return True, "; ".join(str(w) for w in warnings[:2])
    steps = getattr(plan, "steps", None) or []
    for st in steps:
        kind = str(getattr(st, "kind", "")).lower()
        title = str(getattr(st, "title", ""))
        if kind in RISKY_STEP_KINDS or any(k in title.lower() for k in ("delete", "remove", "erase", "format")):
            return True, title or kind
    return False, ""


class VoicePipeline:
    """Orchestrates local voice input -> Goal Engine / Chat Agent -> voice reply."""

    def __init__(
        self,
        settings: VoiceSettings | None = None,
        *,
        hw: HardwareProfile | None = None,
        comfort_mode: str = "balanced",
        synthesizer: VoiceSynthesizer | None = None,
        goal_engine: GoalEngine | None = None,
        agent_fn: Callable[[str], str] | None = None,
        stt_fn: Callable[[bytes], STTResult] | None = None,
        speak_fn: Callable[[str], bool] | None = None,
        list_devices_fn: Callable[[], list[AudioDevice]] | None = None,
        clock: Callable[[], float] | None = None,
        tier: str | None = None,
    ) -> None:
        self.settings = (settings or load_voice_settings()).normalized()
        self.hw = hw
        self._clock = clock or time.monotonic
        ram_gb = (hw.ram_mb / 1024.0) if hw is not None else 8.0
        cores = max(1, hw.cpu_cores) if hw is not None else 4
        self.wake_policy: WakeTierPolicy = select_wake_policy(
            tier=tier,
            ram_gb=ram_gb,
            cores=cores,
            hotkey=self.settings.push_to_talk_key,
        )
        self._follow_up_until: float = 0.0
        self.comfort_mode = comfort_mode
        self.privacy_audit = VoicePrivacyAudit(
            in_memory_only=not self.settings.store_audio_opt_in,
            store_audio_opt_in=self.settings.store_audio_opt_in,
            wake_word_enabled=self.settings.wake_word_enabled,
        )
        self.synthesizer = synthesizer or VoiceSynthesizer(self.settings, comfort_mode=comfort_mode)
        self.goal_engine = goal_engine or GoalEngine(system=get_goal_system(simulate=True))
        self._agent_fn = agent_fn
        self._stt_fn = stt_fn
        self._speak_fn = speak_fn
        self._list_devices_fn = list_devices_fn
        self.hotplug = HotPlugMonitor(
            preferred_mic=self.settings.preferred_mic,
            list_devices_fn=list_devices_fn,
        )
        self.vad = VoiceActivityDetector(sample_rate=DEFAULT_SAMPLE_RATE)
        self.endpointer = EndpointingStateMachine(
            frame_ms=DEFAULT_FRAME_MS,
            vad=self.vad,
        )
        self.wake_engine = WakeWordEngine(
            enabled=self.settings.wake_word_enabled,
            phrase=self.settings.wake_word_phrase,
            spotter_fn=self._spot_pcm,
            privacy_audit=self.privacy_audit,
        )
        self._worker: STTWorker | None = None
        self.speculative_stt = True
        self._spec_thread: threading.Thread | None = None
        self._spec_result: STTResult | None = None
        self._spec_snapshot_len = 0
        self._prewarm_thread: threading.Thread | None = None
        from sios.voice import resident_tts

        self._voice_gate = resident_tts.VOICE_TURN_GATE
        self._turn_active = 0
        self.earcon_count = 0
        self._earcon_this_turn = False
        self.progress = SpokenProgressReporter(
            speak_fn=self._speak_reply,
            clock=self._clock,
        )
        self.state: ListeningState = self._initial_state()
        self._state_listeners: list[Callable[[ListeningState], None]] = []
        self._prewarm_timer: threading.Timer | None = None
        self.schedule_idle_prewarm()

    def schedule_idle_prewarm(self, delay_s: float = 4.0) -> None:
        """At idle, prewarm common replies for the selected locked voice."""
        if not self.settings.reply_prewarm_enabled or not self.settings.enabled:
            return
        if self.settings.engine == "off":
            return
        if os.environ.get("SIOS_REPLY_PREWARM", "1") == "0":
            return
        if self._prewarm_timer is not None:
            self._prewarm_timer.cancel()
        timer = threading.Timer(delay_s, self._idle_prewarm)
        timer.daemon = True
        timer.name = "sios-reply-prewarm-idle"
        self._prewarm_timer = timer
        timer.start()

    def _idle_prewarm(self) -> None:
        from sios.voice import resident_tts

        if resident_tts.mem_available_mb() < 900:
            return  # stay inside the weak-PC memory budget
        self.prewarm_replies(background=False)

    def _initial_state(self) -> ListeningState:
        if not self.settings.enabled or self.settings.stt_engine == "off":
            return ListeningState.OFF
        return ListeningState.WAKE_ARMED if self.settings.wake_word_enabled else ListeningState.IDLE_PTT

    def on_state_change(self, cb: Callable[[ListeningState], None]) -> None:
        self._state_listeners.append(cb)

    def _set_state(self, new_state: ListeningState) -> None:
        self.state = new_state
        for cb in list(self._state_listeners):
            try:
                cb(new_state)
            except Exception:
                pass

    def mic_status(self) -> MicrophoneStatus:
        st = self.hotplug.poll_once()
        if not st.available:
            self._set_state(ListeningState.NO_MIC_FALLBACK)
        return st

    def _run_speculative(self, pcm: bytes) -> None:
        try:
            self._spec_result = self._transcribe_in_memory(pcm)
        except Exception:
            self._spec_result = None

    def _take_speculative(self, utterance: bytes) -> STTResult | None:
        th = self._spec_thread
        self._spec_thread = None
        if th is None:
            return None
        th.join(timeout=30)
        res = self._spec_result
        self._spec_result = None
        if res is None or not res.ok or not res.text:
            return None
        snap_len = self._spec_snapshot_len
        if len(utterance) < snap_len:
            return None
        extra_ms = (len(utterance) - snap_len) / 32.0
        if extra_ms > self.endpointer.hangover_ms + 90:
            return None
        return res

    def _retry_wake_decode(
        self, stt_res: STTResult, utterance: bytes, pcm_bytes: bytes, mode: str
    ) -> STTResult:
        """Re-decode up to twice when an armed wake turn did not hear the wake phrase.

        Local faster-whisper decoding of short multilingual clips is not bit-stable
        on CPU: occasionally the leading greeting + "SiOS" is dropped or replaced by
        an unrelated phrase. When wake-word listening is armed and the first decode
        does not contain the wake phrase, decode the same in-memory audio once more
        (the full captured stream, which keeps the leading audio) and use that
        result only if it does contain the wake phrase. Audio stays in RAM.
        """
        from sios.voice.wake import match_wake_phrase

        if mode != "wake" or not self.wake_engine.enabled or self.is_follow_up_active():
            return stt_res
        phrase = self.wake_engine.phrase

        def _score(res: STTResult) -> int:
            if not (res.ok and res.text):
                return 0
            matched, trailing = match_wake_phrase(res.text, phrase)
            if not matched:
                return 0
            return 2 if trailing.strip() else 1

        best = stt_res
        best_score = _score(stt_res)
        if best_score == 2:
            return best
        retry_pcm = pcm_bytes if pcm_bytes and len(pcm_bytes) >= len(utterance) else utterance
        for _attempt in range(2):
            try:
                retry = self._transcribe_in_memory(retry_pcm if _attempt == 0 else utterance)
            except Exception:
                break
            score = _score(retry)
            if score > best_score:
                best, best_score = retry, score
            if best_score == 2:
                break
        return best

    def _transcribe_in_memory(self, pcm_bytes: bytes) -> STTResult:
        self.privacy_audit.record_pcm_processed(len(pcm_bytes), stage="stt")
        if self._stt_fn is not None:
            return self._stt_fn(pcm_bytes)
        if self._worker is None:
            plan = select_stt_plan(self.settings, hw=self.hw, comfort_mode=self.comfort_mode)
            if plan.engine == "faster-whisper":
                plan = latency_stt_plan(plan)
                self._worker = STTWorker(plan)
        if self._worker is not None and self.settings.stt_language == "auto":
            return self._worker.transcribe_low_latency(pcm_bytes)
        return transcribe_pcm(
            pcm_bytes,
            settings=self.settings,
            hw=self.hw,
            comfort_mode=self.comfort_mode,
            worker=self._worker,
        )

    def _spot_pcm(self, pcm_bytes: bytes) -> str:
        res = self._transcribe_in_memory(pcm_bytes)
        return res.text if res.ok else ""

    def reply_is_cached(self, text: str) -> bool:
        from sios.voice import resident_tts

        if not text or not resident_tts.resident_enabled():
            return False
        syn = self.synthesizer
        key = "|".join(
            [
                syn.chosen_engine(),
                syn.settings.gender,
                str(syn.settings.effective_supertonic_speed()),
                str(syn.settings.effective_piper_length_scale()),
                text[:260],
            ]
        )
        return resident_tts.POOL.cache_get(key) is not None

    def play_earcon(self) -> bool:
        """Play the subtle acknowledgement chime (<150 ms), in memory."""
        if not self.settings.earcon_enabled or not self.settings.enabled:
            return False
        from sios.voice.earcon import earcon_wav_bytes
        from sios.voice.tts import play_wav_handle

        path = Path(tempfile.gettempdir()) / f"sios-earcon-{os.getpid()}.wav"
        try:
            path.write_bytes(earcon_wav_bytes())
        except OSError:
            return False
        handle = play_wav_handle(path, blocking=False)
        self.earcon_count += 1
        # Reply synthesis proceeds while the chime plays; playback of the reply
        # waits for the chime to finish so the two never overlap.
        self.synthesizer.playback_gate = handle
        return True

    def _speak_reply(self, text: str, *, earcon: bool = False) -> bool:
        if not text or not self.settings.enabled:
            return False
        self._set_state(ListeningState.SPEAKING)
        # Earcon when the goal is accepted, unless disabled or the reply is
        # already cached (then the real reply starts within ~300 ms anyway).
        if earcon and self.settings.earcon_enabled and not self.reply_is_cached(text):
            self.play_earcon()
            self._earcon_this_turn = True
        if self._speak_fn is not None:
            return bool(self._speak_fn(text))
        res = self.synthesizer.speak(text[:260], blocking=False)
        return res.ok

    def prewarm_replies(self, *, background: bool = True) -> threading.Thread | None:
        """Prewarm the in-memory reply cache with common acknowledgements and
        progress phrases for the selected locked voice (idle-time work)."""
        if not self.settings.reply_prewarm_enabled or not self.settings.enabled:
            return None
        from sios.voice.progress import format_progress_cue

        phrases = [
            "On it.", "Done.", "Almost done.", "Okay.", "I'm listening.",
            "Ready to play your music.", "Okay, cancelled.",
            format_progress_cue("Installing", eta_seconds=120),
            format_progress_cue("Installing", eta_seconds=60),
            format_progress_cue("Downloading", eta_seconds=30),
        ]

        def _run() -> None:
            from sios.voice import resident_tts

            tmp = Path(tempfile.gettempdir()) / f"sios-prewarm-{os.getpid()}.wav"
            for ph in phrases:
                # Never synthesize while a voice turn is running: concurrent TTS
                # starves STT and corrupts transcripts. One phrase at a time.
                while resident_tts.voice_turn_active() or self._turn_active:
                    time.sleep(0.05)
                with self._voice_gate:
                    if resident_tts.voice_turn_active() or self._turn_active:
                        continue_later = True
                    else:
                        continue_later = False
                        try:
                            if not self.reply_is_cached(ph):
                                self.synthesizer.synthesize_to_wav(ph, tmp)
                        except Exception:
                            pass
                if continue_later:
                    while self._turn_active:
                        time.sleep(0.05)
                    with self._voice_gate:
                        try:
                            if not self.reply_is_cached(ph):
                                self.synthesizer.synthesize_to_wav(ph, tmp)
                        except Exception:
                            pass
            try:
                tmp.unlink()
            except OSError:
                pass

        if not background:
            _run()
            return None
        th = threading.Thread(target=_run, name="sios-reply-prewarm", daemon=True)
        th.start()
        self._prewarm_thread = th
        return th

    @property
    def effective_follow_up_window_s(self) -> float:
        if self.settings.follow_up_window_s <= 0:
            return 0.0
        if self.wake_policy.tier == "weak":
            return 0.0
        return float(self.settings.follow_up_window_s)

    def is_follow_up_active(self) -> bool:
        return self.effective_follow_up_window_s > 0 and self._clock() < self._follow_up_until

    def open_follow_up_window(self) -> None:
        win = self.effective_follow_up_window_s
        if win > 0:
            self._follow_up_until = self._clock() + win
            self._set_state(ListeningState.FOLLOW_UP)

    def close_follow_up_window(self) -> None:
        self._follow_up_until = 0.0
        self._set_state(self._initial_state())

    def report_task_progress(
        self,
        action_label: str,
        *,
        eta_seconds: float | None = None,
        percent: float | None = None,
        done: bool = False,
        lang: str = "en",
    ) -> SpokenProgressEvent:
        """Emit a short, rate-limited spoken progress cue for long tasks."""
        if not self.settings.enabled or not self.settings.spoken_progress_enabled:
            return SpokenProgressEvent(False, "", "disabled")
        return self.progress.report(
            action_label,
            eta_seconds=eta_seconds,
            percent=percent,
            done=done,
            lang=lang,
        )

    def trigger_barge_in(self) -> bool:
        """Interrupt active TTS playback immediately if barge-in is enabled."""
        if not self.settings.barge_in_enabled:
            return False
        if self.synthesizer.is_speaking:
            return self.synthesizer.stop_speaking()
        return False

    def route_text(
        self,
        text: str,
        *,
        language: str = "en",
        language_probability: float = 0.0,
        confirm_listen_fn: Callable[[], str] | None = None,
        force_risky_confirm: str | None = None,
        speak_reply: bool = True,
    ) -> VoiceTurnResult:
        """Route transcribed (or fallback-typed) text to Goal Engine or Chat Agent."""
        cleaned = (text or "").strip()
        if not cleaned:
            self._set_state(self._initial_state())
            return VoiceTurnResult(
                ok=False,
                mode="ptt",
                listening_state=self.state.value,
                transcript="",
                language=language,
                route="none",
                privacy=self.privacy_audit.to_dict(),
            )

        lang_det = detect_spoken_language(cleaned, stt_lang=language, stt_prob=language_probability)
        detected_lang = lang_det.language
        _, tts_fb, tts_note = tts_language_support(detected_lang)
        intent = parse_goal_intent(cleaned)
        if intent is not None:
            plan = self.goal_engine.resolve(cleaned)
            risky, risk_summary = _plan_is_risky(plan)
            if force_risky_confirm:
                risky, risk_summary = True, force_risky_confirm

            confirm_dict: dict[str, Any] | None = None
            if risky and self.settings.voice_confirm_risky:
                gate = VoiceConfirmationGate(
                    speak_fn=(lambda p: self._speak_reply(p)) if speak_reply else None,
                    listen_fn=confirm_listen_fn,
                )
                outcome: ConfirmationOutcome = gate.ask(risk_summary, lang=intent.language or language)
                confirm_dict = asdict(outcome)
                if not outcome.confirmed:
                    cancel_msg = (
                        "D'accord, action annulée."
                        if (intent.language or language) == "fr"
                        else ("Хорошо, действие отменено." if (intent.language or language) == "ru" else "Okay, cancelled.")
                    )
                    spoke = self._speak_reply(cancel_msg) if speak_reply else False
                    self._set_state(self._initial_state())
                    return VoiceTurnResult(
                        ok=True,
                        mode="ptt",
                        listening_state=self.state.value,
                        transcript=cleaned,
                        language=intent.language or language,
                        route="cancelled",
                        goal_id=intent.goal_id,
                        reply_text=cancel_msg,
                        spoken_reply=spoke,
                        confirmation=confirm_dict,
                        privacy=self.privacy_audit.to_dict(),
                    )

            # Answer any pending preference questions with their default so voice flows smoothly
            answers: dict[str, str] = {}
            for _ in range(4):
                if plan.pending_question is None or not plan.pending_question.options:
                    break
                opt = plan.pending_question.options[0]
                answers[plan.pending_question.key] = getattr(opt, "id", str(opt))
                plan = self.goal_engine.resolve(cleaned, answers=answers)
            exec_res = self.goal_engine.execute(plan)
            reply = exec_res.ready_title or exec_res.message or plan.intent.ready_title
            spoke = self._speak_reply(reply, earcon=bool(exec_res.ok)) if speak_reply else False
            self._set_state(self._initial_state())
            return VoiceTurnResult(
                ok=exec_res.ok,
                mode="ptt",
                listening_state=self.state.value,
                transcript=cleaned,
                language=detected_lang,
                route="goal",
                tts_language_fallback=tts_fb,
                tts_language_note=tts_note,
                language_confidence=lang_det.confidence,
                goal_id=intent.goal_id,
                reply_text=reply,
                spoken_reply=spoke,
                confirmation=confirm_dict,
                privacy=self.privacy_audit.to_dict(),
            )

        # Fallback to Chat Agent
        if self._agent_fn is not None:
            reply = self._agent_fn(cleaned)
        else:
            from sios.agent import Agent

            reply = Agent().handle(cleaned).reply
        spoke = self._speak_reply(reply) if speak_reply else False
        self._set_state(self._initial_state())
        return VoiceTurnResult(
            ok=True,
            mode="ptt",
            listening_state=self.state.value,
            transcript=cleaned,
            language=detected_lang,
            route="chat",
            tts_language_fallback=tts_fb,
            tts_language_note=tts_note,
            language_confidence=lang_det.confidence,
            reply_text=reply,
            spoken_reply=spoke,
            privacy=self.privacy_audit.to_dict(),
        )

    def handle_text_fallback(self, text: str, *, speak_reply: bool = False) -> VoiceTurnResult:
        """Graceful text-input path when no microphone is available."""
        res = self.route_text(text, speak_reply=speak_reply)
        res.mode = "text_fallback"
        res.listening_state = ListeningState.NO_MIC_FALLBACK.value
        return res

    def process_pcm_stream(
        self,
        pcm_bytes: bytes,
        **kwargs: Any,
    ) -> VoiceTurnResult:
        from sios.voice import resident_tts

        depth = getattr(self, "_follow_up_depth", 0)
        if depth:
            return self._process_pcm_stream(pcm_bytes, **kwargs)
        with self._voice_gate:
            self._turn_active += 1
            resident_tts.voice_turn_started()
            try:
                return self._process_pcm_stream(pcm_bytes, **kwargs)
            finally:
                self._turn_active -= 1
                resident_tts.voice_turn_finished()

    def _process_pcm_stream(
        self,
        pcm_bytes: bytes,
        *,
        mode: str = "ptt",  # "ptt" | "wake"
        suppression: SuppressionContext | None = None,
        confirm_listen_fn: Callable[[], str] | None = None,
        force_risky_confirm: str | None = None,
        speak_reply: bool = True,
    ) -> VoiceTurnResult:
        """Run an in-memory PCM stream through suppression -> barge-in -> VAD -> wake/PTT -> STT -> Goal/Chat."""
        t_turn_start = self._clock()
        self._earcon_this_turn = False
        # 1. Game / call / fullscreen suppression (like the screen helper)
        if self.settings.suppress_in_games_calls and suppression is not None:
            blocked = suppression.blocked_reason()
            if blocked:
                self._set_state(ListeningState.SUPPRESSED)
                return VoiceTurnResult(
                    ok=False,
                    mode="suppressed",
                    listening_state=ListeningState.SUPPRESSED.value,
                    suppressed_reason=blocked,
                    route="none",
                    privacy=self.privacy_audit.to_dict(),
                )

        # 2. Stream frames through VAD + barge-in + endpointing strictly in RAM
        stream = MicrophoneStream(injected_pcm=pcm_bytes)
        self.endpointer.reset()
        barge_in = False
        barge_in_latency_ms = 0.0
        utterance: bytes | None = None
        consumed = 0

        self._set_state(ListeningState.LISTENING if mode == "ptt" else ListeningState.WAKE_ARMED)
        for frame in stream.frames():
            consumed += len(frame)
            self.privacy_audit.record_pcm_processed(len(frame), stage="capture")
            vad_res, maybe_utt = self.endpointer.feed(frame)
            if vad_res.is_barge_in and self.synthesizer.is_speaking and self.settings.barge_in_enabled:
                t_bi = time.perf_counter()
                if self.synthesizer.stop_speaking():
                    barge_in = True
                    barge_in_latency_ms = round((time.perf_counter() - t_bi) * 1000.0, 3)
            if mode == "wake" and self.wake_engine.enabled:
                self.wake_engine.feed_pcm_frame(frame, is_speech=vad_res.is_speech)
            # Speculative STT (ADR 0058): once trailing silence begins, start
            # transcribing the speech captured so far while the endpointer waits
            # to confirm end-of-speech. The result is reused only if no more
            # speech arrived before the endpoint.
            if (
                self.speculative_stt
                and self._stt_fn is None
                and self.endpointer.state == EndpointState.SPEECH_ACTIVE
                and self.endpointer.silence_frames == SPECULATIVE_SILENCE_FRAMES
                and self._spec_thread is None
            ):
                snapshot = self.endpointer.buffered_pcm()
                self._spec_snapshot_len = len(snapshot)
                self._spec_thread = threading.Thread(
                    target=self._run_speculative, args=(snapshot,), daemon=True
                )
                self._spec_thread.start()
            if maybe_utt is not None:
                utterance = maybe_utt
                break

        if utterance is None:
            utterance = self.endpointer.flush()
        if utterance is None and pcm_bytes:
            # In PTT mode, even short/quiet clips are transcribed on release
            utterance = pcm_bytes if mode == "ptt" else None

        if not utterance:
            self._set_state(self._initial_state())
            return VoiceTurnResult(
                ok=False,
                mode=mode,
                listening_state=self.state.value,
                barge_in_triggered=barge_in,
                route="none",
                privacy=self.privacy_audit.to_dict(),
            )

        # 3. Transcribe in memory
        self._set_state(ListeningState.PROCESSING)
        stt_res = self._take_speculative(utterance) or self._transcribe_in_memory(utterance)
        stt_res = self._retry_wake_decode(stt_res, utterance, pcm_bytes, mode)
        if not stt_res.ok or not stt_res.text:
            self._set_state(self._initial_state())
            return VoiceTurnResult(
                ok=False,
                mode=mode,
                listening_state=self.state.value,
                transcript=stt_res.text,
                language=stt_res.language,
                barge_in_triggered=barge_in,
                route="none",
                privacy=self.privacy_audit.to_dict(),
            )

        command_text = stt_res.text
        wake_triggered = False
        used_follow_up = False
        follow_up_open = (mode == "wake" and self.is_follow_up_active())

        # 4. Wake-word gate (bypassed cleanly during active follow-up window,
        #    while still recognizing an explicit wake phrase if spoken again)
        if mode == "wake" and follow_up_open:
            matched_again, trailing_again = self.wake_engine.feed_transcript(stt_res.text)
            if matched_again:
                wake_triggered = True
                command_text = trailing_again
            else:
                used_follow_up = True
            if not wake_triggered and _FOLLOW_UP_END_RE.match(stt_res.text):
                self.close_follow_up_window()
                return VoiceTurnResult(
                    ok=True,
                    mode="wake",
                    listening_state=self.state.value,
                    transcript=stt_res.text,
                    language=detect_spoken_language(stt_res.text, stt_lang=stt_res.language, stt_prob=stt_res.language_probability).language,
                    used_follow_up=True,
                    barge_in_triggered=barge_in,
                    barge_in_latency_ms=barge_in_latency_ms,
                    route="none",
                    reply_text="",
                    latency_ms=round((self._clock() - t_turn_start) * 1000.0, 2),
                    privacy=self.privacy_audit.to_dict(),
                )
        elif mode == "wake":
            if not self.wake_engine.enabled:
                self._set_state(ListeningState.IDLE_PTT)
                return VoiceTurnResult(
                    ok=False,
                    mode="wake",
                    listening_state=ListeningState.IDLE_PTT.value,
                    transcript=stt_res.text,
                    language=stt_res.language,
                    wake_triggered=False,
                    barge_in_triggered=barge_in,
                    route="none",
                    privacy=self.privacy_audit.to_dict(),
                )
            matched, trailing = self.wake_engine.feed_transcript(stt_res.text)
            if not matched:
                self._set_state(ListeningState.WAKE_ARMED)
                return VoiceTurnResult(
                    ok=False,
                    mode="wake",
                    listening_state=ListeningState.WAKE_ARMED.value,
                    transcript=stt_res.text,
                    language=stt_res.language,
                    wake_triggered=False,
                    barge_in_triggered=barge_in,
                    barge_in_latency_ms=barge_in_latency_ms,
                    route="none",
                    privacy=self.privacy_audit.to_dict(),
                )
            wake_triggered = True
            command_text = trailing
            if not command_text:
                # Wake word heard alone; open follow-up listening window
                self.open_follow_up_window()
                self._set_state(ListeningState.LISTENING)
                return VoiceTurnResult(
                    ok=True,
                    mode="wake",
                    listening_state=ListeningState.LISTENING.value,
                    transcript=stt_res.text,
                    language=stt_res.language,
                    wake_triggered=True,
                    barge_in_triggered=barge_in,
                    barge_in_latency_ms=barge_in_latency_ms,
                    route="none",
                    reply_text="I'm listening.",
                    privacy=self.privacy_audit.to_dict(),
                )

        # 5. Route command to Goal Engine / Chat Agent & answer by voice
        turn = self.route_text(
            command_text,
            language=stt_res.language,
            language_probability=stt_res.language_probability,
            confirm_listen_fn=confirm_listen_fn,
            force_risky_confirm=force_risky_confirm,
            speak_reply=speak_reply,
        )
        turn.mode = mode
        turn.transcript = stt_res.text
        turn.wake_triggered = wake_triggered
        turn.used_follow_up = used_follow_up
        turn.barge_in_triggered = barge_in
        turn.barge_in_latency_ms = barge_in_latency_ms
        turn.latency_ms = round((self._clock() - t_turn_start) * 1000.0, 2)
        if mode == "wake" and turn.ok and turn.route in ("goal", "chat"):
            self.open_follow_up_window()
            turn.listening_state = self.state.value
        turn.privacy = self.privacy_audit.to_dict()
        turn.earcon_played = self._earcon_this_turn
        # Follow-up after a short pause: the endpointer may split the stream into
        # several utterances. Keep processing audio that follows this endpoint
        # while the follow-up window is open, instead of dropping it.
        remaining = pcm_bytes[consumed:] if utterance is not None else b""
        depth = getattr(self, "_follow_up_depth", 0)
        if (
            mode == "wake"
            and remaining
            and depth < 3
            and self.is_follow_up_active()
            and _has_speech(remaining)
        ):
            self._follow_up_depth = depth + 1
            try:
                nxt = self.process_pcm_stream(
                    remaining,
                    mode="wake",
                    suppression=suppression,
                    confirm_listen_fn=confirm_listen_fn,
                    force_risky_confirm=force_risky_confirm,
                    speak_reply=speak_reply,
                )
            finally:
                self._follow_up_depth = depth
            if nxt.route != "none" or nxt.used_follow_up or nxt.wake_triggered:
                turn.follow_up_turns.append(
                    {
                        "transcript": nxt.transcript,
                        "route": nxt.route,
                        "goal_id": nxt.goal_id,
                        "reply_text": nxt.reply_text,
                        "used_follow_up": nxt.used_follow_up,
                    }
                )
                turn.follow_up_turns.extend(nxt.follow_up_turns)
        return turn

    def close(self) -> None:
        if self._prewarm_timer is not None:
            self._prewarm_timer.cancel()
        self.hotplug.stop()
        if self._worker is not None:
            self._worker.close()
            self._worker = None
