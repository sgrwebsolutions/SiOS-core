# ADR 0057 — Hands-Free Voice Polish

- **Status:** Accepted
- **Date:** 2026-12-25
- **Supersedes / Extends:** Stage 5 Voice Synthesis & Real Voice Input (`src/sios/voice/`), ADR 0051 (Weekly Privacy Receipt), ADR 0055 (Weak-PC Performance Diet)

## Context
SiOS is chat- and voice-first. While Stage 5 established local TTS (Supertonic 3 + Piper fallback) and in-memory local STT (`faster-whisper`), truly natural hands-free conversation requires:
1. Tier-aware wake-word handling so weak PCs (2 GB RAM, 2-core CPU) stay inside strict memory/CPU budgets via push-to-talk hotkey fallback while mid/strong PCs run light offline wake-word spotting.
2. Fast, reliable VAD endpointing, instant barge-in when the user talks over TTS, and a short follow-up listening window so multi-turn voice exchanges do not require repeating "Hey SiOS".
3. Short-utterance EN / FR / RU language detection that does not misclassify short English commands containing "SiOS" (such as `"Hey SiOS, play your music"`) when small Whisper models emit noisy language tags.
4. Concise, fail-closed spoken confirmations for risky actions and rate-limited spoken progress cues for long tasks (`"Installing, about 2 minutes."`).
5. Cryptographically signed Weekly Privacy Receipt proof of **zero voice bytes egress**.

## Decision
1. **Locked Chosen Voices (`src/sios/voice/config.py`):**
   - **Male (default):** Supertonic 3 style `M5` at speed `0.95`; fallback Piper `en_US-joe-medium` (CC0).
   - **Female:** Supertonic 3 blend `2x F3 + 1x F5` at speed `0.88`; fallback Piper `en_US-kristin-medium` (Public Domain).
2. **Tier-Aware Wake Policy (`src/sios/voice/wake.py`):**
   - `weak` (<= 2.5 GB RAM or < 4 GB & <= 2 cores): Push-to-Talk hotkey (`ptt_hotkey`, default `Space`), follow-up window disabled (`0.0 s`), strict CI budget (<= 2.0% idle VAD CPU, <= 180 MB RSS).
   - `mid` (4 GB, 2–4 cores): VAD-gated offline keyword spotting (`vad_kws`, or `openwakeword` ONNX when installed) + 5 s follow-up window.
   - `strong` (>= 8 GB, >= 4 cores): `openwakeword` / `vad_kws` + 6 s follow-up window.
   - Strict word-boundary wake matching eliminates false-positive magnets (`"hey chaos"`, `"hey ios"`, substring hits inside `"bios"` or `"key sios"`).
3. **Hybrid VAD, Barge-In & Follow-Up Window (`src/sios/voice/vad.py`, `src/sios/voice/pipeline.py`):**
   - `VoiceActivityDetector` supports Silero VAD ONNX (`faster_whisper.vad`), `webrtcvad`, and adaptive RMS+ZCR energy fallback, all strictly CPU-only and in RAM.
   - Barge-in immediately terminates active TTS playback and records `barge_in_latency_ms` (~1.1 ms measured on subprocess termination).
   - After a successful wake-mode reply, `VoicePipeline` enters `ListeningState.FOLLOW_UP` for `follow_up_window_s` (default 6.0 s on strong, 0.0 s on weak), accepting follow-up commands without repeating the wake phrase and closing cleanly on `"thanks"` / `"merci"` / `"спасибо"` / `"done"`.
4. **Short-Utterance EN/FR/RU Language Detection (`src/sios/voice/lang.py`):**
   - Deterministic offline detector (`detect_spoken_language`) strips the wake prefix, checks Cyrillic script, French diacritics/clitics, and curated EN/FR voice lexicons before fusing with Whisper's `(stt_lang, stt_prob)`.
   - Wired into both `VoicePipeline` and `goals/intents.py`.
   - Replies use the detected language in text/goals; because native FR/RU TTS voices are deferred, `tts_language_support()` marks `tts_language_fallback=True` and falls back gracefully to the English TTS voice.
5. **Spoken Confirmations & Non-Chatty Progress (`src/sios/voice/confirm.py`, `src/sios/voice/progress.py`):**
   - Risky plans remain fail-closed via `VoiceConfirmationGate` (EN/FR/RU).
   - `SpokenProgressReporter` stays silent for short tasks (< 15 s ETA), rate-limits updates (>= 20 s interval), and speaks concise cues (`"Installing, about 2 minutes."`, `"Almost done."`, `"Done."`).
6. **Privacy Receipt Integration (`src/sios/privacy/receipt.py`):**
   - `build_weekly_receipt()` embeds a signed `voice_privacy` proof verifying `voice_bytes_egress == 0`, `audio_stored_by_default == False`, `transcripts_logged_by_default == False`, and `in_memory_only == True`.

## Verification
- Unit & CI weak-PC budget tests: `tests/test_voice_handsfree.py` (9/9) + `tests/test_voice_input.py` + `tests/test_voice_stage5.py`
- Tuning bench (synthetic TTS -> real `faster-whisper` STT): `tests/bench/voice_bench.py`
- Clean-chroot E2E Scenario AA: `tools/e2e/harness.py`
- Detailed measurements & hardware caveats: `docs/VOICE.md`
