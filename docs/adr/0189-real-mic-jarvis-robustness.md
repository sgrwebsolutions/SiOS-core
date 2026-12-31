# ADR 0189: Real-Mic Jarvis Conversation Robustness (Upgrade 115)

- **Status:** Accepted
- **Date:** 2026-12-31
- **Related:** ADR 0030 (Local Voice Input), ADR 0058 (Voice Response Latency), ADR 0187 (Jarvis Conversation Mode)

## Context

Upgrade 111 (ADR 0187) introduced call-style Jarvis conversation mode across all hardware tiers, but left honest real-hardware limits: no acoustic echo cancellation (loud speakers could trigger false barge-in on SiOS's own TTS), uncalibrated VAD on noisy rooms (fans, mechanical keyboards, street traffic), no first-run mic level check, and no automatic headset hot-plug switching during an active conversation.

## Decision

1. **PipeWire WebRTC AEC + Automatic Fallback**:
   - Ship `/etc/pipewire/pipewire.conf.d/60-sios-echo-cancel.conf` on the ISO to load `libpipewire-module-echo-cancel` with `aec/libspa-aec-webrtc` (AEC, noise suppression, gain control, high-pass filter), exposing `sios-aec-source` and `sios-aec-sink`.
   - Route TTS playback to `sios-aec-sink` and capture from `sios-aec-source` when active.
   - When PipeWire AEC is unavailable: mid/strong tiers fall back to software self-voice rejection; weak tier pauses capture during TTS playback (`pause-capture`) unless overridden via `aec_fallback_mode`.

2. **Self-Voice Rejection**:
   - Attach an in-memory `PlaybackReference` (16 kHz mono PCM) to active TTS playback handles.
   - `SelfVoiceRejector` performs fast coarse-to-fine normalized cross-correlation against the recent playback window, computes orthogonal residual energy, and enforces a minimum speech duration gate so TTS-only loopback never triggers barge-in while user speech over TTS does.

3. **Real-Mic Setup & Headset Hot-Plug**:
   - Rank non-monitor sources: `sios-aec-source` -> USB/Bluetooth headset -> internal mic array -> default source.
   - Analyze initial capture frames for silence, quiet gain, clipping, or high background noise with plain-language guidance and calibrate the VAD noise floor automatically.
   - Run a lightweight `HotPlugMonitor` during active real-mic conversations to switch automatically when a headset is plugged in or removed.

4. **Noisy-Room Endpointing & Plain Control Center Status**:
   - Add tier-tuned VAD profiles (`vad_profile_for_tier`), stationary-noise tracking, and 2-frame onset confirmation to reject steady fan/street hum and 1-frame keyboard clacks without missing speech.
   - Persist non-audio metadata only (`voice_status.json`) and surface AEC status, chosen mic, and last levels in Control Center's Voice section with zero eager fetches.

## Consequences

- Zero audio bytes are ever persisted or sent over the network.
- No `sudo` or `shell=True` is introduced in `src/`.
- Synthetic loopback and noisy-room benchmarks are repeatable in CI; physical microphone/speaker acoustics still benefit from beta tester field reports across diverse laptop hardware.
