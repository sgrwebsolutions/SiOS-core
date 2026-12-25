"""Offline voice stack for SiOS: TTS (Supertonic 3 + Piper fallback) and real local voice input."""

from sios.voice.capture import (
    AudioDevice,
    HotPlugMonitor,
    MicrophoneStatus,
    MicrophoneStream,
    list_input_devices,
    pick_best_input_device,
    wav_to_pcm16_mono_16k,
)
from sios.voice.config import (
    FEMALE_PRESET,
    MALE_PRESET,
    PIPER_CLEAN_VOICES,
    VoicePreset,
    VoiceSettings,
    load_voice_settings,
    save_voice_settings,
)
from sios.voice.lang import (
    LangDetectionResult,
    detect_spoken_language,
    tts_language_support,
)
from sios.voice.progress import (
    SpokenProgressEvent,
    SpokenProgressReporter,
    format_eta_phrase,
    format_progress_cue,
)
from sios.voice.confirm import (
    ConfirmationOutcome,
    VoiceConfirmationGate,
    parse_voice_confirmation,
)
from sios.voice.pipeline import (
    VoicePipeline,
    VoiceTurnResult,
)
from sios.voice.stt import (
    PushToTalkRecorder,
    STTPlan,
    STTResult,
    STTWorker,
    WakeWordHook,
    select_stt_engine,
    select_stt_plan,
    transcribe_pcm,
    transcribe_wav,
)
from sios.voice.tts import (
    AudioPlaybackHandle,
    TTSResult,
    VoiceSynthesizer,
    blend_style_vectors,
    select_tts_engine,
)
from sios.voice.vad import (
    EndpointState,
    EndpointingStateMachine,
    VADFrameResult,
    VoiceActivityDetector,
)
from sios.voice.wake import (
    ListeningState,
    VoicePrivacyAudit,
    WakeTierPolicy,
    WakeWordEngine,
    match_wake_phrase,
    measure_false_wake_rate,
    select_wake_policy,
)

__all__ = [
    "AudioDevice",
    "AudioPlaybackHandle",
    "ConfirmationOutcome",
    "EndpointState",
    "EndpointingStateMachine",
    "FEMALE_PRESET",
    "HotPlugMonitor",
    "ListeningState",
    "MALE_PRESET",
    "MicrophoneStatus",
    "MicrophoneStream",
    "PIPER_CLEAN_VOICES",
    "PushToTalkRecorder",
    "STTPlan",
    "STTResult",
    "STTWorker",
    "TTSResult",
    "VADFrameResult",
    "VoiceActivityDetector",
    "VoiceConfirmationGate",
    "VoicePipeline",
    "VoicePreset",
    "VoicePrivacyAudit",
    "VoiceSettings",
    "VoiceSynthesizer",
    "VoiceTurnResult",
    "LangDetectionResult",
    "SpokenProgressEvent",
    "SpokenProgressReporter",
    "WakeTierPolicy",
    "WakeWordEngine",
    "detect_spoken_language",
    "format_eta_phrase",
    "format_progress_cue",
    "measure_false_wake_rate",
    "select_wake_policy",
    "tts_language_support",
    "WakeWordHook",
    "blend_style_vectors",
    "list_input_devices",
    "load_voice_settings",
    "match_wake_phrase",
    "parse_voice_confirmation",
    "pick_best_input_device",
    "save_voice_settings",
    "select_stt_engine",
    "select_stt_plan",
    "select_tts_engine",
    "transcribe_pcm",
    "transcribe_wav",
    "wav_to_pcm16_mono_16k",
]
