# ADR 0017 — Offline Voice Stack (Supertonic 3 + Piper Fallback + Push-to-Talk STT)

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 5

## Context
SiOS is a voice-and-chat-first OS that must sound warm, natural, and reassuring offline on ordinary PCs without lagging weak hardware or blowing past GitHub's 2 GB ISO limit.

During Stage 5 voice selection, the owner auditioned blind finalists across Piper, Kokoro, Supertonic 3, and Chatterbox and locked in:
- **Male (default):** Supertonic 3 style `M5` at speed `0.95` (deep, slow, bass-baritone ~92 Hz, UTMOS 4.40).
- **Female:** Supertonic 3 style blend `2×F3 + 1×F5` at speed `0.88` (warm, lower contralto ~166 Hz, UTMOS 4.45).

## Decision
1. **Primary TTS — Supertonic 3** (`Supertone/supertonic-3`, code MIT, model OpenRAIL-M):
   - Runs offline on CPU via ONNX Runtime (~6× faster than real time, ~380 MB model).
   - Fetched after install by the existing SiOS model fetcher (`sios.models.fetch_voice_model`) with pinned SHA-256 hashes for all 9 required ONNX + JSON files in `models_manifest.json`, keeping the ISO well under 2 GB.
   - Style blending (`blend_style_vectors`) computes the exact weighted average of `ttl` and `dp` style tensors.
2. **Fallback TTS — Piper (clean-licensed voices only)**:
   - Bundled in the ISO for instant offline voice on first boot and automatically selected on weak/low-RAM PCs (`< 4 GB RAM`, or `quiet` comfort mode with `< 6 GB RAM`) or whenever Supertonic is not yet downloaded.
   - Strict allowlist in `PIPER_CLEAN_VOICES`: `en_US-joe-medium` (CC0) for male and `en_US-kristin-medium` (Public Domain) for female. No CC-BY-NC or restricted voices may be loaded.
3. **Input STT — Push-to-talk offline**:
   - `faster-whisper` (`tiny.en` int8 on modest/quiet PCs, `base.en` int8 on capable PCs), with `Vosk` (`vosk-model-small-en-us-0.15`) as ultra-light fallback for `< 2 GB` RAM machines.
   - Push-to-talk first (hold Space or press-and-hold the Breath light form); optional `WakeWordHook` is **off by default**.
4. **Comfort budget & future languages**:
   - CPU threads scale with comfort mode (`quiet` = 2, `balanced` = 4, `turbo` = up to 8).
   - Settings (`enabled`, `gender`, `speed`, `engine`, `language`, `stt_engine`, `wake_word_enabled`) persist in `~/.sios/config.json`, structured for French and Russian in a later stage.

## Consequences
- Users get instant offline speech on first boot (Piper) and automatic upgrade to the chosen Supertonic 3 voices once online.
- Weak PCs never OOM or stutter during speech synthesis.
- Clean licensing is enforced in code and tests.
