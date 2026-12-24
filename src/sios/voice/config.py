"""Voice settings and chosen SiOS voice presets (Stage 5)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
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

SUPPORTED_LANGUAGES = ("en",)  # Structured for "fr", "ru" in future stages.


@dataclass
class VoiceSettings:
    enabled: bool = True
    gender: str = "male"  # "male" | "female"
    speed: float = 1.0  # User multiplier (0.6..1.5) applied on top of preset speed
    engine: str = "auto"  # "auto" | "supertonic" | "piper" | "off"
    language: str = "en"
    stt_engine: str = "auto"  # "auto" | "faster-whisper" | "vosk" | "off"
    push_to_talk_key: str = "Space"
    wake_word_enabled: bool = False  # Optional, off by default

    def normalized(self) -> "VoiceSettings":
        gender = self.gender if self.gender in PRESETS else "male"
        engine = self.engine if self.engine in ("auto", "supertonic", "piper", "off") else "auto"
        stt_engine = self.stt_engine if self.stt_engine in ("auto", "faster-whisper", "vosk", "off") else "auto"
        lang = self.language if self.language in SUPPORTED_LANGUAGES else "en"
        speed = max(0.6, min(1.5, float(self.speed)))
        return VoiceSettings(
            enabled=bool(self.enabled),
            gender=gender,
            speed=round(speed, 2),
            engine=engine,
            language=lang,
            stt_engine=stt_engine,
            push_to_talk_key=str(self.push_to_talk_key or "Space"),
            wake_word_enabled=bool(self.wake_word_enabled),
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
