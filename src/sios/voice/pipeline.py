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
from sios.voice.stt import STTResult, STTWorker, select_stt_plan, transcribe_pcm
from sios.voice.tts import VoiceSynthesizer
from sios.voice.vad import EndpointingStateMachine, VoiceActivityDetector
from sios.voice.wake import ListeningState, VoicePrivacyAudit, WakeWordEngine


RISKY_STEP_KINDS = {"delete", "format", "remove_package", "system_config", "sudo_install", "risky"}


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
    privacy: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    ) -> None:
        self.settings = (settings or load_voice_settings()).normalized()
        self.hw = hw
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
        self.state: ListeningState = self._initial_state()
        self._state_listeners: list[Callable[[ListeningState], None]] = []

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

    def _transcribe_in_memory(self, pcm_bytes: bytes) -> STTResult:
        self.privacy_audit.record_pcm_processed(len(pcm_bytes), stage="stt")
        if self._stt_fn is not None:
            return self._stt_fn(pcm_bytes)
        if self._worker is None:
            plan = select_stt_plan(self.settings, hw=self.hw, comfort_mode=self.comfort_mode)
            if plan.engine == "faster-whisper":
                self._worker = STTWorker(plan)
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

    def _speak_reply(self, text: str) -> bool:
        if not text or not self.settings.enabled:
            return False
        self._set_state(ListeningState.SPEAKING)
        if self._speak_fn is not None:
            return bool(self._speak_fn(text))
        res = self.synthesizer.speak(text[:260], blocking=False)
        return res.ok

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
            spoke = self._speak_reply(reply) if speak_reply else False
            self._set_state(self._initial_state())
            return VoiceTurnResult(
                ok=exec_res.ok,
                mode="ptt",
                listening_state=self.state.value,
                transcript=cleaned,
                language=intent.language or language,
                route="goal",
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
            language=language,
            route="chat",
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
        *,
        mode: str = "ptt",  # "ptt" | "wake"
        suppression: SuppressionContext | None = None,
        confirm_listen_fn: Callable[[], str] | None = None,
        force_risky_confirm: str | None = None,
        speak_reply: bool = True,
    ) -> VoiceTurnResult:
        """Run an in-memory PCM stream through suppression -> barge-in -> VAD -> wake/PTT -> STT -> Goal/Chat."""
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
        utterance: bytes | None = None

        self._set_state(ListeningState.LISTENING if mode == "ptt" else ListeningState.WAKE_ARMED)
        for frame in stream.frames():
            self.privacy_audit.record_pcm_processed(len(frame), stage="capture")
            vad_res, maybe_utt = self.endpointer.feed(frame)
            if vad_res.is_barge_in and self.synthesizer.is_speaking and self.settings.barge_in_enabled:
                if self.synthesizer.stop_speaking():
                    barge_in = True
            if mode == "wake" and self.wake_engine.enabled:
                self.wake_engine.feed_pcm_frame(frame, is_speech=vad_res.is_speech)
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
        stt_res = self._transcribe_in_memory(utterance)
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

        # 4. Wake-word gate when in wake mode
        if mode == "wake":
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
                    route="none",
                    privacy=self.privacy_audit.to_dict(),
                )
            wake_triggered = True
            command_text = trailing
            if not command_text:
                # Wake word heard alone; ready for follow-up
                self._set_state(ListeningState.LISTENING)
                return VoiceTurnResult(
                    ok=True,
                    mode="wake",
                    listening_state=ListeningState.LISTENING.value,
                    transcript=stt_res.text,
                    language=stt_res.language,
                    wake_triggered=True,
                    barge_in_triggered=barge_in,
                    route="none",
                    reply_text="I'm listening.",
                    privacy=self.privacy_audit.to_dict(),
                )

        # 5. Route command to Goal Engine / Chat Agent & answer by voice
        turn = self.route_text(
            command_text,
            language=stt_res.language,
            confirm_listen_fn=confirm_listen_fn,
            force_risky_confirm=force_risky_confirm,
            speak_reply=speak_reply,
        )
        turn.mode = mode
        turn.transcript = stt_res.text
        turn.wake_triggered = wake_triggered
        turn.barge_in_triggered = barge_in
        turn.privacy = self.privacy_audit.to_dict()
        return turn

    def close(self) -> None:
        self.hotplug.stop()
        if self._worker is not None:
            self._worker.close()
            self._worker = None
