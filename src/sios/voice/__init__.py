"""Offline voice stack for SiOS: TTS (Supertonic 3 + Piper fallback) and STT (push-to-talk)."""

from sios.voice.config import (
    FEMALE_PRESET,
    MALE_PRESET,
    PIPER_CLEAN_VOICES,
    VoicePreset,
    VoiceSettings,
    load_voice_settings,
    save_voice_settings,
)
from sios.voice.stt import (
    STTResult,
    WakeWordHook,
    select_stt_engine,
    transcribe_wav,
)
from sios.voice.tts import (
    TTSResult,
    VoiceSynthesizer,
    blend_style_vectors,
    select_tts_engine,
)

__all__ = [
    "FEMALE_PRESET",
    "MALE_PRESET",
    "PIPER_CLEAN_VOICES",
    "STTResult",
    "TTSResult",
    "VoicePreset",
    "VoiceSettings",
    "VoiceSynthesizer",
    "WakeWordHook",
    "blend_style_vectors",
    "load_voice_settings",
    "save_voice_settings",
    "select_stt_engine",
    "select_tts_engine",
    "transcribe_wav",
]
