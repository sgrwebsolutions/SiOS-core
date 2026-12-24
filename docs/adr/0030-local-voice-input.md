# ADR 0030 — Real Local Voice Input (Capture, Opt-In Wake Word, Hardware-Fit EN/FR/RU STT, Barge-In, Privacy)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** Voice Input (builds on ADR 0017, ADR 0020, ADR 0026)

## Context
SiOS is chat-and-voice-first. ADR 0017 locked in the offline TTS stack (Supertonic 3 male `M5` / female `2×F3+1×F5` + clean-licensed Piper fallback) and sketched push-to-talk STT. To make spoken interaction genuinely usable on any PC—weak or strong—without compromising user privacy or causing lag, SiOS needs a complete local voice input pipeline.

## Decision
1. **Microphone capture & hot-plug (`sios.voice.capture`)**:
   - Auto-discovers real capture devices via PipeWire (`pw-record` / `pactl`), PulseAudio (`parecord` / `pactl`), and ALSA (`arecord -l`), filtering out `.monitor` loopback sources.
   - `HotPlugMonitor` detects USB/Bluetooth mic plug and unplug events and automatically re-picks the best device.
   - When no microphone is present, SiOS enters `NO_MIC_FALLBACK` and degrades gracefully to text input with a clear indicator ("No mic — type here").
2. **Opt-in local wake word & push-to-talk (`sios.voice.wake`)**:
   - Push-to-talk (glass bar tap / Mic button / hotkey) is always available.
   - Local wake word (`"Hey SiOS"`, plus `"Salut SiOS"` and `"Привет СиОС"`) is **OFF by default** and strictly opt-in in Settings or CLI.
   - Uses `openWakeWord` ONNX when installed, or a VAD-gated offline local keyword spotter with phonetic/multilingual matching.
   - Visible listening indicator on the central glass bar reflects exact state (`idle_ptt`, `wake_armed`, `listening`, `processing`, `speaking`, `suppressed`, `no_mic_fallback`).
3. **Hardware-fit multilingual STT (`sios.voice.stt`)**:
   - Reuses `sios.brain.fit.hardware_class_and_bucket` and `comfort_threads` to choose engine, model, device, and threads:
     - Ultra-weak (`< 2 GB RAM`): `vosk` small model (or `faster-whisper tiny`).
     - Weak (`< 4–6 GB RAM`) or `quiet` comfort mode: `faster-whisper tiny` (CPU `int8`, 2 threads).
     - Mid (`8 GB RAM`): `faster-whisper base` (CPU `int8`, 4 threads).
     - Strong (`>= 16 GB RAM` or NVIDIA GPU `>= 2 GB VRAM`): `faster-whisper small` (`cuda/float16` on GPU, `cpu/int8` on CPU).
     - Fallback: `whisper.cpp` (`whisper-cli`) when installed without `faster-whisper`.
   - Language auto-detect (`stt_language="auto"`) supports **English, French, and Russian** out of the box.
   - Models are fetched on demand into `/workspace/sios-models/stt` (or `~/.sios/models/stt`) and are never committed to the git repository.
4. **VAD, endpointing, barge-in, confirmations & suppression (`sios.voice.vad`, `confirm`, `pipeline`)**:
   - Adaptive RMS + zero-crossing-rate VAD (with optional `webrtcvad`) + pre-roll endpointing keeps idle CPU near 0% and prevents clipping the first syllable.
   - **Barge-in**: user speech or tapping the glass bar immediately terminates active TTS playback via `AudioPlaybackHandle`.
   - **Voice confirmations**: risky actions require explicit spoken confirmation in EN/FR/RU (`yes/oui/да` vs `no/non/нет`) and fail closed on ambiguity or timeout.
   - **Suppression**: reuses `sios.helper.detector.SuppressionContext` to pause wake-word/ambient listening during games, fullscreen apps, and active calls.
5. **Verifiable local privacy (`VoicePrivacyAudit`, `docs/VOICE_PRIVACY.md`)**:
   - Audio is streamed strictly in RAM (`transcribe_pcm` pipes PCM over stdin to the local worker); **zero audio files are persisted** unless `store_audio_opt_in=True`, and **zero network bytes** ever leave the PC.

## Consequences
- Spoken goals in EN, FR, and RU (`"play this song"`, `"joue de la musique"`, `"включи музыку"`) run end to end through the Goal Engine and answer by voice.
- Users on PCs without a microphone get a seamless text experience with zero errors.
- Voice privacy matches the Ants privacy ethos: local-only, auditable, opt-in, and never sneaky.
