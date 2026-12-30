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
from sios.voice.stt import (
    STTPlan,
    STTResult,
    STTWorker,
    _cached_faster_whisper_models,
    check_stt_quality,
    repeat_prompt_for_language,
    select_stt_plan,
    transcribe_pcm,
)
from sios.voice.tts import VoiceSynthesizer
from sios.voice.vad import EndpointingStateMachine, EndpointState, VoiceActivityDetector
from sios.voice.wake import (
    ListeningState,
    VoicePrivacyAudit,
    WakeTierPolicy,
    WakeWordEngine,
    has_partial_wake_signal,
    match_wake_phrase,
    select_wake_policy,
)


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
_CONVERSATION_END_RE = re.compile(
    r"^\s*(?:"
    r"bye|bye\s+bye|goodbye|good\s+bye|see\s+you|thanks|thank\s+you|thanks\s+sios|thank\s+you\s+sios"
    r"|stop|stop\s+listening|end\s+conversation|hang\s+up|that['’]?s\s+all|thats\s+all|all\s+done|done|never\s*mind"
    r"|merci|merci\s+sios|au\s+revoir|à\s+bientôt|arrête|arrete|stop\s+l['’]écoute|c['’]est\s+tout|c['’]est\s+bon|terminé|fini"
    r"|спасибо|спасибо\s+сиос|пока|до\s+свидания|хватит|стоп|прекрати|не\s+слушай|всё|все|готово"
    r")[!.?,\s]*$",
    re.I,
)
CONVERSATION_CLOSE_REPLIES: dict[str, str] = {
    "en": "Okay, I'm here whenever you need me.",
    "fr": "D'accord, je suis là quand vous avez besoin.",
    "ru": "Хорошо, я рядом, если понадоблюсь.",
}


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
    session_active: bool = False
    session_close_reason: str = ""
    mic_indicator_visible: bool = False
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
        self._conversation_active: bool = False
        self._conversation_started_at: float = 0.0
        self._conversation_last_activity_at: float = 0.0
        self._conversation_turns: int = 0
        self._conversation_trigger: str = ""
        self._conversation_close_reason: str = ""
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

    def _configured_languages(self) -> tuple[str, ...]:
        if self.settings.stt_language and self.settings.stt_language != "auto":
            return (self.settings.stt_language,)
        return ("en", "fr", "ru")

    def _ensure_worker(self) -> STTWorker | None:
        if self._stt_fn is not None:
            return None
        if self._worker is None:
            plan = select_stt_plan(self.settings, hw=self.hw, comfort_mode=self.comfort_mode)
            if plan.engine == "faster-whisper":
                plan = latency_stt_plan(plan)
                self._worker = STTWorker(plan)
        return self._worker

    def _apply_quality_guard(self, stt_res: STTResult) -> STTResult:
        if not stt_res.ok or not stt_res.text:
            return stt_res
        q_ok, q_reason = check_stt_quality(
            stt_res.text,
            avg_logprob=stt_res.avg_logprob,
            compression_ratio=stt_res.compression_ratio or 1.0,
            no_speech_prob=stt_res.no_speech_prob,
        )
        if q_ok:
            return stt_res
        from dataclasses import replace

        return replace(
            stt_res,
            ok=False,
            text="",
            hallucination_rejected=True,
            rejection_reason=q_reason,
            message=f"Rejected by STT quality guard: {q_reason}",
        )

    def _retry_wake_decode(
        self, stt_res: STTResult, utterance: bytes, pcm_bytes: bytes, mode: str
    ) -> STTResult:
        """Bounded single targeted retry for hallucinated/empty or likely-wake turns.

        Never retries ordinary non-wake speech (bounding weak-PC cost to 0 extra decodes).
        """
        stt_res = self._apply_quality_guard(stt_res)
        phrase = self.wake_engine.phrase
        retry_pcm = pcm_bytes if pcm_bytes and len(pcm_bytes) >= len(utterance) else utterance

        # Case 1: hallucination-rejected or empty on energetic speech -> at most 1 retry
        if stt_res.hallucination_rejected or (not stt_res.text and _has_speech(utterance)):
            if stt_res.retry_count >= 1:
                return stt_res
            try:
                retry = self._apply_quality_guard(self._transcribe_in_memory(retry_pcm))
            except Exception:
                return stt_res
            if retry.ok and retry.text:
                return retry
            return stt_res

        if mode != "wake" or not self.wake_engine.enabled:
            return stt_res

        matched, trailing = match_wake_phrase(stt_res.text, phrase)
        if matched and trailing.strip():
            return stt_res

        # Case 2: wake matched with empty trailing, yet audio continues with speech -> 1 retry
        # Case 3: wake not matched, ONLY retry when leading tokens show a likely-wake signal
        need_retry = False
        if matched and not trailing.strip():
            if len(utterance) > int(1.6 * 32000) and _has_speech(utterance[int(1.1 * 32000) :]):
                need_retry = True
        elif has_partial_wake_signal(stt_res.text, phrase):
            need_retry = True

        if not need_retry:
            return stt_res

        try:
            retry = self._apply_quality_guard(self._transcribe_in_memory(retry_pcm))
        except Exception:
            return stt_res
        if retry.ok and retry.text:
            r_matched, r_trailing = match_wake_phrase(retry.text, phrase)
            if r_matched and (not matched or (r_trailing.strip() and not trailing.strip())):
                return retry
        return stt_res

    def _decode_wake_turn_worker(
        self,
        worker: STTWorker,
        utterance: bytes,
        pcm_bytes: bytes,
    ) -> tuple[bool, str, str, float, str, bool]:
        """Dedicated wake-window spot + separate language-locked command decode.

        Returns (wake_triggered, command_text, language, lang_prob, full_transcript, needs_repeat).
        """
        langs = self._configured_languages()
        pref = self.settings.language if self.settings.stt_language == "auto" else self.settings.stt_language
        phrase = self.wake_engine.phrase
        self.privacy_audit.record_pcm_processed(len(utterance), stage="wake_spot")
        spot = worker.spot_wake_pcm(
            utterance,
            wake_phrase=phrase,
            languages=langs,
            preferred_language=pref,
        )
        if not spot.matched and not spot.likely_wake:
            return False, "", spot.language, spot.language_probability, spot.text, False

        if not spot.matched and spot.likely_wake:
            retry_pcm = pcm_bytes if pcm_bytes and len(pcm_bytes) > len(utterance) else utterance
            self.privacy_audit.record_pcm_processed(len(retry_pcm), stage="wake_spot_retry")
            spot2 = worker.spot_wake_pcm(
                retry_pcm,
                wake_phrase=phrase,
                languages=langs,
                preferred_language=pref,
                max_wake_s=2.4,
            )
            if spot2.matched:
                spot = spot2
            else:
                return False, "", spot.language, spot.language_probability, spot.text, False

        # Wake confirmed: check whether there is a command spoken after the wake phrase
        tail_has_speech = False
        if spot.wake_end_s > 0.25:
            tail_start = int(max(0.0, spot.wake_end_s - 0.05) * 16000) * 2
            if tail_start < len(utterance):
                tail_has_speech = _has_speech(utterance[tail_start:])
        elif len(utterance) > int(1.6 * 32000):
            tail_has_speech = _has_speech(utterance[int(1.1 * 32000) :])

        if not tail_has_speech and not spot.trailing_text.strip():
            self.wake_engine._fire("")
            return True, "", spot.language, spot.language_probability, spot.text, False

        self.privacy_audit.record_pcm_processed(len(utterance), stage="stt_command")
        cmd_res = worker.transcribe_command_pcm(
            utterance,
            language=spot.language,
            wake_end_s=spot.wake_end_s,
            wake_phrase=phrase,
            fallback_text=spot.trailing_text,
            configured_languages=langs,
        )
        if not cmd_res.ok or not cmd_res.text.strip():
            self.wake_engine._fire("")
            return True, "", cmd_res.language or spot.language, spot.language_probability, "", True

        cmd_text = cmd_res.text.strip()
        self.wake_engine._fire(cmd_text)
        full_tx = spot.text if (spot.trailing_text and spot.trailing_text.strip().lower() == cmd_text.lower()) else f"{phrase}, {cmd_text}"
        return True, cmd_text, cmd_res.language or spot.language, cmd_res.language_probability or spot.language_probability, full_tx, False

    def _transcribe_in_memory(self, pcm_bytes: bytes) -> STTResult:
        self.privacy_audit.record_pcm_processed(len(pcm_bytes), stage="stt")
        if self._stt_fn is not None:
            return self._stt_fn(pcm_bytes)
        worker = self._ensure_worker()
        langs = self._configured_languages()
        pref = self.settings.language if self.settings.stt_language == "auto" else self.settings.stt_language
        if worker is not None and self.settings.stt_language == "auto":
            return worker.transcribe_low_latency(
                pcm_bytes,
                configured_languages=langs,
                preferred_language=pref,
            )
        return transcribe_pcm(
            pcm_bytes,
            settings=self.settings,
            hw=self.hw,
            comfort_mode=self.comfort_mode,
            worker=worker,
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

    # ---- Call-style Conversation Mode (ADR 0187) ----
    @property
    def conversation_silence_timeout_s(self) -> float:
        return float(self.settings.conversation_silence_timeout_s)

    def start_conversation_session(
        self,
        *,
        trigger: str = "mic_tap",
        suppression: SuppressionContext | None = None,
    ) -> dict[str, Any]:
        """Open a live call-style conversation session on any hardware tier."""
        if self.settings.suppress_in_games_calls and suppression is not None:
            blocked = suppression.blocked_reason()
            if blocked:
                self._conversation_active = False
                self._conversation_close_reason = f"suppressed:{blocked}"
                self._set_state(ListeningState.SUPPRESSED)
                return {
                    "ok": False,
                    "active": False,
                    "suppressed_reason": blocked,
                    "listening_state": ListeningState.SUPPRESSED.value,
                    "mic_indicator_visible": False,
                    "tier": self.wake_policy.tier,
                }
        now = self._clock()
        self._conversation_active = True
        self._conversation_started_at = now
        self._conversation_last_activity_at = now
        self._conversation_turns = 0
        self._conversation_trigger = trigger
        self._conversation_close_reason = ""
        self._set_state(ListeningState.CONVERSATION_ACTIVE)
        return self.conversation_status()

    def end_conversation_session(self, reason: str = "user_tap") -> dict[str, Any]:
        """Close the active conversation session cleanly and stop any playback."""
        self._conversation_active = False
        self._conversation_close_reason = reason
        self._follow_up_until = 0.0
        if self.synthesizer.is_speaking:
            self.synthesizer.stop_speaking()
        self._set_state(self._initial_state())
        return self.conversation_status()

    def is_conversation_active(self) -> bool:
        """Return True if a live conversation session is open and within silence timeout."""
        if not self._conversation_active:
            return False
        elapsed = self._clock() - self._conversation_last_activity_at
        if elapsed >= self.conversation_silence_timeout_s:
            self._conversation_active = False
            self._conversation_close_reason = "silence_timeout"
            self._set_state(self._initial_state())
            return False
        return True

    def conversation_status(self) -> dict[str, Any]:
        active = self.is_conversation_active()
        remaining = 0.0
        if active:
            remaining = max(0.0, self.conversation_silence_timeout_s - (self._clock() - self._conversation_last_activity_at))
        return {
            "ok": True,
            "active": active,
            "listening_state": self.state.value,
            "indicator_label": self.state.indicator_label,
            "mic_indicator_visible": active or self.state in (ListeningState.LISTENING, ListeningState.WAKE_ARMED, ListeningState.FOLLOW_UP),
            "turns": self._conversation_turns,
            "silence_timeout_s": self.conversation_silence_timeout_s,
            "seconds_remaining": round(remaining, 2),
            "trigger": self._conversation_trigger,
            "close_reason": self._conversation_close_reason,
            "tier": self.wake_policy.tier,
        }

    def process_conversation_turn(
        self,
        pcm_bytes: bytes,
        *,
        suppression: SuppressionContext | None = None,
        confirm_listen_fn: Callable[[], str] | None = None,
        force_risky_confirm: str | None = None,
    ) -> VoiceTurnResult:
        """Process one audio turn inside an open call-style conversation session (all tiers)."""
        t0 = time.perf_counter()
        if self.settings.suppress_in_games_calls and suppression is not None:
            blocked = suppression.blocked_reason()
            if blocked:
                self._conversation_active = False
                self._conversation_close_reason = f"suppressed:{blocked}"
                self._set_state(ListeningState.SUPPRESSED)
                return VoiceTurnResult(
                    ok=False,
                    mode="suppressed",
                    listening_state=ListeningState.SUPPRESSED.value,
                    suppressed_reason=blocked,
                    route="none",
                    session_active=False,
                    session_close_reason=self._conversation_close_reason,
                    mic_indicator_visible=False,
                    privacy=self.privacy_audit.to_dict(),
                )

        if not self._conversation_active:
            self.start_conversation_session(trigger="mic_tap", suppression=suppression)
        elif not self.is_conversation_active():
            return VoiceTurnResult(
                ok=True,
                mode="conversation",
                listening_state=self.state.value,
                route="none",
                reply_text="",
                session_active=False,
                session_close_reason="silence_timeout",
                mic_indicator_visible=False,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                privacy=self.privacy_audit.to_dict(),
            )

        stream = MicrophoneStream(injected_pcm=pcm_bytes)
        self.endpointer.reset()
        barge_in = False
        barge_in_latency_ms = 0.0
        utterance: bytes | None = None
        self._set_state(ListeningState.CONVERSATION_ACTIVE)
        for frame in stream.frames():
            self.privacy_audit.record_pcm_processed(len(frame), stage="conversation_vad")
            vad_res, maybe_utt = self.endpointer.feed(frame)
            if vad_res.is_barge_in and self.synthesizer.is_speaking and self.settings.barge_in_enabled:
                t_bi = time.perf_counter()
                if self.trigger_barge_in():
                    barge_in = True
                    barge_in_latency_ms = round((time.perf_counter() - t_bi) * 1000.0, 3)
            if maybe_utt is not None:
                utterance = maybe_utt
                break
        if utterance is None:
            utterance = self.endpointer.flush()
        if not utterance:
            still_open = self.is_conversation_active()
            return VoiceTurnResult(
                ok=False,
                mode="conversation",
                listening_state=self.state.value,
                route="none",
                barge_in_triggered=barge_in,
                barge_in_latency_ms=barge_in_latency_ms,
                session_active=still_open,
                session_close_reason="" if still_open else self._conversation_close_reason,
                mic_indicator_visible=still_open,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                privacy=self.privacy_audit.to_dict(),
            )

        self._set_state(ListeningState.PROCESSING)
        stt_res = self._transcribe_in_memory(utterance)
        if not stt_res.ok or not stt_res.text.strip():
            self._conversation_last_activity_at = self._clock()
            self._set_state(ListeningState.CONVERSATION_ACTIVE)
            return VoiceTurnResult(
                ok=False,
                mode="conversation",
                listening_state=ListeningState.CONVERSATION_ACTIVE.value,
                language=stt_res.language,
                route="none",
                reply_text="Sorry, I didn't catch that — I'm still listening.",
                barge_in_triggered=barge_in,
                barge_in_latency_ms=barge_in_latency_ms,
                session_active=True,
                mic_indicator_visible=True,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                privacy=self.privacy_audit.to_dict(),
            )

        if _CONVERSATION_END_RE.match(stt_res.text):
            lang_dec = detect_spoken_language(
                stt_res.text,
                stt_lang=stt_res.language,
                stt_prob=stt_res.language_probability,
            )
            bye_reply = CONVERSATION_CLOSE_REPLIES.get(lang_dec.language, CONVERSATION_CLOSE_REPLIES["en"])
            spoken = self._speak_reply(bye_reply, earcon=False)
            self.end_conversation_session(reason="user_bye")
            return VoiceTurnResult(
                ok=True,
                mode="conversation",
                listening_state=self.state.value,
                transcript=stt_res.text,
                language=lang_dec.language,
                language_confidence=lang_dec.confidence,
                route="none",
                reply_text=bye_reply,
                spoken_reply=spoken,
                barge_in_triggered=barge_in,
                barge_in_latency_ms=barge_in_latency_ms,
                session_active=False,
                session_close_reason="user_bye",
                mic_indicator_visible=False,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                privacy=self.privacy_audit.to_dict(),
            )

        turn = self.route_text(
            stt_res.text,
            language=stt_res.language,
            language_probability=stt_res.language_probability,
            confirm_listen_fn=confirm_listen_fn,
            force_risky_confirm=force_risky_confirm,
            speak_reply=True,
        )
        self._conversation_turns += 1
        self._conversation_last_activity_at = self._clock()
        self._set_state(ListeningState.CONVERSATION_ACTIVE)
        turn.mode = "conversation"
        turn.listening_state = ListeningState.CONVERSATION_ACTIVE.value
        turn.barge_in_triggered = barge_in
        turn.barge_in_latency_ms = barge_in_latency_ms
        turn.session_active = True
        turn.session_close_reason = ""
        turn.mic_indicator_visible = True
        turn.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return turn

    def run_conversation_session(
        self,
        turns_pcm: list[bytes],
        *,
        trigger: str = "mic_tap",
        suppression: SuppressionContext | None = None,
        confirm_listen_fn: Callable[[], str] | None = None,
    ) -> list[VoiceTurnResult]:
        """Run a multi-turn conversation session with zero clicks between turns."""
        st = self.start_conversation_session(trigger=trigger, suppression=suppression)
        if not st.get("active"):
            return [
                VoiceTurnResult(
                    ok=False,
                    mode="suppressed",
                    listening_state=ListeningState.SUPPRESSED.value,
                    suppressed_reason=str(st.get("suppressed_reason") or "suppressed"),
                    route="none",
                    session_active=False,
                    session_close_reason=str(st.get("suppressed_reason") or "suppressed"),
                    mic_indicator_visible=False,
                    privacy=self.privacy_audit.to_dict(),
                )
            ]
        results: list[VoiceTurnResult] = []
        for pcm in turns_pcm:
            res = self.process_conversation_turn(
                pcm,
                suppression=suppression,
                confirm_listen_fn=confirm_listen_fn,
            )
            results.append(res)
            if not res.session_active:
                break
        return results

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
        if mode == "conversation":
            return self.process_conversation_turn(
                pcm_bytes,
                suppression=suppression,
                confirm_listen_fn=confirm_listen_fn,
                force_risky_confirm=force_risky_confirm,
            )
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
                and (mode != "wake" or not self.wake_engine.enabled or self.is_follow_up_active())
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

        # 3. Transcribe in memory (dedicated wake-window + command split when worker is active)
        self._set_state(ListeningState.PROCESSING)
        follow_up_open = mode == "wake" and self.is_follow_up_active()
        worker_wake_handled = False
        wake_triggered = False
        used_follow_up = False
        command_text = ""

        if mode == "wake" and not follow_up_open and self.wake_engine.enabled and self._stt_fn is None:
            worker = self._ensure_worker()
            if worker is not None:
                worker_wake_handled = True
                self._spec_thread = None
                self._spec_result = None
                early, wake_triggered, command_text, stt_res = self._handle_worker_wake_turn(
                    worker, utterance, pcm_bytes, barge_in=barge_in, barge_in_latency_ms=barge_in_latency_ms
                )
                if early is not None:
                    return early

        if not worker_wake_handled:
            stt_res = self._take_speculative(utterance) or self._transcribe_in_memory(utterance)
            stt_res = self._retry_wake_decode(stt_res, utterance, pcm_bytes, mode)
            if not stt_res.ok or not stt_res.text:
                self._set_state(self._initial_state())
                ask_repeat = (mode == "ptt" or follow_up_open) and (stt_res.hallucination_rejected or _has_speech(utterance))
                return VoiceTurnResult(
                    ok=False,
                    mode=mode,
                    listening_state=self.state.value,
                    transcript=stt_res.text,
                    language=stt_res.language,
                    barge_in_triggered=barge_in,
                    route="none",
                    reply_text=repeat_prompt_for_language(stt_res.language) if ask_repeat else "",
                    privacy=self.privacy_audit.to_dict(),
                )
            command_text = stt_res.text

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
        elif mode == "wake" and not worker_wake_handled:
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
        # Follow-up after a short pause: process remaining audio while follow-up window is open.
        remaining = pcm_bytes[consumed:] if utterance is not None else b""
        self._append_trailing_follow_up(
            turn, remaining, mode=mode, suppression=suppression,
            confirm_listen_fn=confirm_listen_fn, force_risky_confirm=force_risky_confirm,
            speak_reply=speak_reply,
        )
        return turn

    def _handle_worker_wake_turn(
        self,
        worker: STTWorker,
        utterance: bytes,
        pcm_bytes: bytes,
        *,
        barge_in: bool,
        barge_in_latency_ms: float,
    ) -> tuple[VoiceTurnResult | None, bool, str, STTResult]:
        w_hit, w_cmd, w_lang, w_prob, w_tx, w_repeat = self._decode_wake_turn_worker(
            worker, utterance, pcm_bytes
        )
        dummy = STTResult(False, worker.plan.engine, worker.plan.model, w_tx, w_lang, 0.0, language_probability=w_prob)
        if not w_hit:
            self._set_state(ListeningState.WAKE_ARMED)
            return (
                VoiceTurnResult(
                    ok=False, mode="wake", listening_state=ListeningState.WAKE_ARMED.value,
                    transcript=w_tx, language=w_lang, wake_triggered=False,
                    barge_in_triggered=barge_in, barge_in_latency_ms=barge_in_latency_ms,
                    route="none", privacy=self.privacy_audit.to_dict(),
                ),
                False, "", dummy,
            )
        if w_repeat:
            self._set_state(self._initial_state())
            return (
                VoiceTurnResult(
                    ok=False, mode="wake", listening_state=self.state.value,
                    transcript="", language=w_lang, wake_triggered=True,
                    barge_in_triggered=barge_in, barge_in_latency_ms=barge_in_latency_ms,
                    route="none", reply_text=repeat_prompt_for_language(w_lang),
                    privacy=self.privacy_audit.to_dict(),
                ),
                True, "", dummy,
            )
        stt_ok = STTResult(True, worker.plan.engine, worker.plan.model, w_tx, w_lang, 0.0, language_probability=w_prob)
        if not w_cmd:
            self.open_follow_up_window()
            self._set_state(ListeningState.LISTENING)
            return (
                VoiceTurnResult(
                    ok=True, mode="wake", listening_state=ListeningState.LISTENING.value,
                    transcript=w_tx, language=w_lang, wake_triggered=True,
                    barge_in_triggered=barge_in, barge_in_latency_ms=barge_in_latency_ms,
                    route="none", reply_text="I'm listening.", privacy=self.privacy_audit.to_dict(),
                ),
                True, "", stt_ok,
            )
        return None, True, w_cmd, stt_ok

    def _append_trailing_follow_up(
        self,
        turn: VoiceTurnResult,
        remaining: bytes,
        *,
        mode: str,
        suppression: SuppressionContext | None,
        confirm_listen_fn: Callable[[], str] | None,
        force_risky_confirm: str | None,
        speak_reply: bool,
    ) -> None:
        depth = getattr(self, "_follow_up_depth", 0)
        if not (
            mode == "wake"
            and remaining
            and depth < 3
            and self.is_follow_up_active()
            and _has_speech(remaining)
        ):
            return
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

    def close(self) -> None:
        if self._prewarm_timer is not None:
            self._prewarm_timer.cancel()
        self.hotplug.stop()
        if self._worker is not None:
            self._worker.close()
            self._worker = None
