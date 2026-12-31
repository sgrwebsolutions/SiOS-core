"""Voice settings and chosen SiOS voice presets (Stage 5 + Real Voice Input)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from sios.config import load_config, update_config

# Strictly clean-licensed Piper voices allowed to ship in SiOS.
PIPER_CLEAN_VOICES: dict[str, dict[str, str]] = {
    "en_US-joe-medium": {
        "gender": "male",
        "language": "en",
        "license": "CC0",
    },
    "en_US-kristin-medium": {
        "gender": "female",
        "language": "en",
        "license": "Public Domain",
    },
}


@dataclass(frozen=True)
class VoicePreset:
    """Owner-selected voice definition across primary and fallback engines."""

    gender: str
    label: str
    supertonic_weights: dict[str, float]
    supertonic_speed: float
    supertonic_steps: int
    piper_voice: str
    piper_length_scale: float
    language: str = "en"


# Owner choices locked in during Stage 5 brainstorming:
# - Male (default): Supertonic 3 style M5 at speed 0.95; fallback Piper en_US-joe-medium (CC0)
# - Female: Supertonic 3 blend 2x F3 + 1x F5 at speed 0.88; fallback Piper en_US-kristin-medium (Public Domain)
MALE_PRESET = VoicePreset(
    gender="male",
    label="Deep & Reassuring (Male)",
    supertonic_weights={"M5": 1.0},
    supertonic_speed=0.95,
    supertonic_steps=10,
    piper_voice="en_US-joe-medium",
    piper_length_scale=1.06,
    language="en",
)

FEMALE_PRESET = VoicePreset(
    gender="female",
    label="Warm & Calm (Female)",
    supertonic_weights={"F3": 2.0, "F5": 1.0},
    supertonic_speed=0.88,
    supertonic_steps=10,
    piper_voice="en_US-kristin-medium",
    piper_length_scale=1.04,
    language="en",
)

PRESETS: dict[str, VoicePreset] = {
    "male": MALE_PRESET,
    "female": FEMALE_PRESET,
}

SUPPORTED_LANGUAGES = ("en", "fr", "ru", "auto")
STT_LANGUAGES = ("auto", "en", "fr", "ru")
STT_ENGINES = ("auto", "faster-whisper", "whisper-cpp", "vosk", "off")
GLOBAL_HOLD_TO_TALK_KEYS = ("RightAlt", "RightCtrl", "F8", "F9", "Pause", "ScrollLock")
AEC_FALLBACK_MODES = ("auto", "half_duplex", "pause_capture", "off")


@dataclass
class VoiceSettings:
    enabled: bool = True
    gender: str = "male"  # "male" | "female"
    speed: float = 1.0  # User multiplier (0.6..1.5) applied on top of preset speed
    engine: str = "auto"  # "auto" | "supertonic" | "piper" | "off"
    language: str = "en"  # TTS language ("en" default; "fr"/"ru"/"auto" supported)
    stt_language: str = "auto"  # STT language: "auto" (EN/FR/RU auto-detect) | "en" | "fr" | "ru"
    stt_engine: str = "auto"  # "auto" | "faster-whisper" | "whisper-cpp" | "vosk" | "off"
    push_to_talk_key: str = "Space"
    global_hold_to_talk_enabled: bool = True  # Session-wide hold-to-talk (off-switchable in Control Center)
    global_hold_to_talk_key: str = "RightAlt"  # Allow-listed global hold-to-talk key
    wake_word_enabled: bool = False  # Strictly opt-in, off by default
    wake_word_phrase: str = "hey sios"
    preferred_mic: str = ""  # Empty = auto-pick default non-monitor mic
    store_audio_opt_in: bool = False  # Privacy default: audio never persisted to disk
    barge_in_enabled: bool = True  # User speech or PTT interrupts TTS playback
    suppress_in_games_calls: bool = True  # Suppress wake word / ambient listening during games & calls
    voice_confirm_risky: bool = True  # Ask spoken confirmation before risky actions
    follow_up_window_s: float = 6.0  # Hands-free follow-up window after reply (0 disables)
    spoken_progress_enabled: bool = True  # Short spoken ETAs for long tasks
    log_transcripts_opt_in: bool = False  # Privacy default: never log voice transcripts
    earcon_enabled: bool = True  # Subtle acknowledgement chime when a spoken goal is accepted
    reply_prewarm_enabled: bool = True  # Prewarm common reply cache at idle
    conversation_mode_enabled: bool = True  # Call-style live session on mic tap or wake (ADR 0187)
    conversation_silence_timeout_s: float = 45.0  # Auto-end live conversation after silence (5..300 s)
    mic_consent_asked: bool = False  # First-run plain-language mic consent prompt shown
    mic_consent_granted: bool = False  # User granted mic consent for conversation mode
    hold_to_talk_only: bool = False  # Optional legacy push-to-talk mode instead of call-style session
    echo_cancel_enabled: bool = True  # PipeWire WebRTC AEC + self-voice guard (ADR 0189)
    aec_fallback_mode: str = "auto"  # "auto" | "half_duplex" | "pause_capture" | "off"
    auto_noise_calibrate: bool = True  # Calibrate VAD noise floor on conversation start

    def normalized(self) -> "VoiceSettings":
        gender = self.gender if self.gender in PRESETS else "male"
        engine = self.engine if self.engine in ("auto", "supertonic", "piper", "off") else "auto"
        stt_engine = self.stt_engine if self.stt_engine in STT_ENGINES else "auto"
        lang = self.language if self.language in SUPPORTED_LANGUAGES else "en"
        stt_lang = self.stt_language if self.stt_language in STT_LANGUAGES else "auto"
        speed = max(0.6, min(1.5, float(self.speed)))
        phrase = (self.wake_word_phrase or "hey sios").strip().lower() or "hey sios"
        aec_fb = str(self.aec_fallback_mode or "auto").strip().lower()
        if aec_fb not in AEC_FALLBACK_MODES:
            aec_fb = "auto"
        ghtt_key = (
            str(self.global_hold_to_talk_key).strip()
            if str(self.global_hold_to_talk_key or "").strip() in GLOBAL_HOLD_TO_TALK_KEYS
            else "RightAlt"
        )
        return VoiceSettings(
            enabled=bool(self.enabled),
            gender=gender,
            speed=round(speed, 2),
            engine=engine,
            language=lang,
            stt_language=stt_lang,
            stt_engine=stt_engine,
            push_to_talk_key=str(self.push_to_talk_key or "Space"),
            global_hold_to_talk_enabled=bool(self.global_hold_to_talk_enabled),
            global_hold_to_talk_key=ghtt_key,
            wake_word_enabled=bool(self.wake_word_enabled),
            wake_word_phrase=phrase,
            preferred_mic=str(self.preferred_mic or "").strip(),
            store_audio_opt_in=bool(self.store_audio_opt_in),
            barge_in_enabled=bool(self.barge_in_enabled),
            suppress_in_games_calls=bool(self.suppress_in_games_calls),
            voice_confirm_risky=bool(self.voice_confirm_risky),
            follow_up_window_s=round(max(0.0, min(30.0, float(self.follow_up_window_s))), 2),
            spoken_progress_enabled=bool(self.spoken_progress_enabled),
            log_transcripts_opt_in=bool(self.log_transcripts_opt_in),
            earcon_enabled=bool(self.earcon_enabled),
            reply_prewarm_enabled=bool(self.reply_prewarm_enabled),
            conversation_mode_enabled=bool(self.conversation_mode_enabled),
            conversation_silence_timeout_s=round(max(5.0, min(300.0, float(self.conversation_silence_timeout_s))), 2),
            mic_consent_asked=bool(self.mic_consent_asked),
            mic_consent_granted=bool(self.mic_consent_granted),
            hold_to_talk_only=bool(self.hold_to_talk_only),
            echo_cancel_enabled=bool(self.echo_cancel_enabled),
            aec_fallback_mode=aec_fb,
            auto_noise_calibrate=bool(self.auto_noise_calibrate),
        )

    def preset(self) -> VoicePreset:
        return PRESETS[self.normalized().gender]

    def effective_supertonic_speed(self) -> float:
        norm = self.normalized()
        return round(max(0.55, min(1.45, norm.preset().supertonic_speed * norm.speed)), 3)

    def effective_piper_length_scale(self) -> float:
        norm = self.normalized()
        # In Piper, lower length_scale = faster speech
        return round(max(0.6, min(1.7, norm.preset().piper_length_scale / norm.speed)), 3)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self.normalized())

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "VoiceSettings":
        if not isinstance(data, dict):
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known).normalized()


def load_voice_settings() -> VoiceSettings:
    cfg = load_config()
    return VoiceSettings.from_dict(cfg.get("voice"))


def save_voice_settings(settings: VoiceSettings) -> VoiceSettings:
    norm = settings.normalized()
    update_config(voice=norm.to_dict())
    return norm
