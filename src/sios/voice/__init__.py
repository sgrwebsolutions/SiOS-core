"""Offline voice stack for SiOS: TTS (Supertonic 3 + Piper fallback) and real local voice input.

Uses PEP 562 lazy module exports so lightweight callers (such as Breath UI startup
reading VoiceSettings) do not eagerly import VoicePipeline, GoalEngine, Brain, or Ants.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS: dict[str, tuple[str, str]] = {
    # capture
    "AudioDevice": ("sios.voice.capture", "AudioDevice"),
    "HotPlugMonitor": ("sios.voice.capture", "HotPlugMonitor"),
    "LiveWakeFrameSource": ("sios.voice.capture", "LiveWakeFrameSource"),
    "MicrophoneStatus": ("sios.voice.capture", "MicrophoneStatus"),
    "detect_capture_backend": ("sios.voice.capture", "detect_capture_backend"),
    "MicrophoneStream": ("sios.voice.capture", "MicrophoneStream"),
    "list_input_devices": ("sios.voice.capture", "list_input_devices"),
    "pick_best_input_device": ("sios.voice.capture", "pick_best_input_device"),
    "wav_to_pcm16_mono_16k": ("sios.voice.capture", "wav_to_pcm16_mono_16k"),
    # config
    "FEMALE_PRESET": ("sios.voice.config", "FEMALE_PRESET"),
    "MALE_PRESET": ("sios.voice.config", "MALE_PRESET"),
    "PIPER_CLEAN_VOICES": ("sios.voice.config", "PIPER_CLEAN_VOICES"),
    "VoicePreset": ("sios.voice.config", "VoicePreset"),
    "VoiceSettings": ("sios.voice.config", "VoiceSettings"),
    "load_voice_settings": ("sios.voice.config", "load_voice_settings"),
    "save_voice_settings": ("sios.voice.config", "save_voice_settings"),
    # lang
    "LangDetectionResult": ("sios.voice.lang", "LangDetectionResult"),
    "detect_spoken_language": ("sios.voice.lang", "detect_spoken_language"),
    "tts_language_support": ("sios.voice.lang", "tts_language_support"),
    # progress
    "SpokenProgressEvent": ("sios.voice.progress", "SpokenProgressEvent"),
    "SpokenProgressReporter": ("sios.voice.progress", "SpokenProgressReporter"),
    "format_eta_phrase": ("sios.voice.progress", "format_eta_phrase"),
    "format_progress_cue": ("sios.voice.progress", "format_progress_cue"),
    # confirm
    "ConfirmationOutcome": ("sios.voice.confirm", "ConfirmationOutcome"),
    "VoiceConfirmationGate": ("sios.voice.confirm", "VoiceConfirmationGate"),
    "parse_voice_confirmation": ("sios.voice.confirm", "parse_voice_confirmation"),
    # pipeline (heavy: pulls GoalEngine/Brain/Ants — loaded lazily only when requested)
    "VoicePipeline": ("sios.voice.pipeline", "VoicePipeline"),
    "VoiceTurnResult": ("sios.voice.pipeline", "VoiceTurnResult"),
    # stt
    "PushToTalkRecorder": ("sios.voice.stt", "PushToTalkRecorder"),
    "STTPlan": ("sios.voice.stt", "STTPlan"),
    "STTResult": ("sios.voice.stt", "STTResult"),
    "STTWorker": ("sios.voice.stt", "STTWorker"),
    "WakeWordHook": ("sios.voice.stt", "WakeWordHook"),
    "select_stt_engine": ("sios.voice.stt", "select_stt_engine"),
    "select_stt_plan": ("sios.voice.stt", "select_stt_plan"),
    "transcribe_pcm": ("sios.voice.stt", "transcribe_pcm"),
    "transcribe_wav": ("sios.voice.stt", "transcribe_wav"),
    # tts
    "AudioPlaybackHandle": ("sios.voice.tts", "AudioPlaybackHandle"),
    "TTSResult": ("sios.voice.tts", "TTSResult"),
    "VoiceSynthesizer": ("sios.voice.tts", "VoiceSynthesizer"),
    "blend_style_vectors": ("sios.voice.tts", "blend_style_vectors"),
    "select_tts_engine": ("sios.voice.tts", "select_tts_engine"),
    # vad
    "EndpointState": ("sios.voice.vad", "EndpointState"),
    "EndpointingStateMachine": ("sios.voice.vad", "EndpointingStateMachine"),
    "VADFrameResult": ("sios.voice.vad", "VADFrameResult"),
    "VoiceActivityDetector": ("sios.voice.vad", "VoiceActivityDetector"),
    # wake
    "ListeningState": ("sios.voice.wake", "ListeningState"),
    "VoicePrivacyAudit": ("sios.voice.wake", "VoicePrivacyAudit"),
    "WakeTierPolicy": ("sios.voice.wake", "WakeTierPolicy"),
    "WakeWordEngine": ("sios.voice.wake", "WakeWordEngine"),
    "match_wake_phrase": ("sios.voice.wake", "match_wake_phrase"),
    "measure_false_wake_rate": ("sios.voice.wake", "measure_false_wake_rate"),
    "select_wake_policy": ("sios.voice.wake", "select_wake_policy"),
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module 'sios.voice' has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
