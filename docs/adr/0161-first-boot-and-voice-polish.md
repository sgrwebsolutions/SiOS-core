# ADR 0161: First-Boot Welcome & Live Voice Polish (Upgrade 85)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
The first 60 seconds a person spends on SiOS (the Welcome / first-boot flow) and live spoken interaction on Breath Home define whether the OS feels calm and effortless or technical and fragile. An audit of `first_boot.py`, `ui/app.py`, `voice/tts.py`, `core/human_settings.py`, and `core/chat_router.py` found:
1. Raw model labels and internal voice codes (`M5`, `blend`, `Qwen 2.5 ...`, CLI commands like `sios privacy receipt`) appeared in first-boot copy.
2. Voice preview in Welcome ran on the GTK main thread without honest feedback when no audio output was present, and Welcome did not surface a clear `"No mic detected — you can type anytime."` indicator.
3. Welcome choices did not sync into `human_settings.json` or reload live `VoiceSettings` on Breath Home immediately after finishing setup.
4. Breath Home lacked full `idle` / `listening` / `thinking` / `speaking` visual states on the glass form, a dedicated `Stop speaking` pill, typing/Escape barge-in, and an in-flight synthesis generation guard in `VoiceSynthesizer`.
5. Natural voice-control chat commands for switching between Calm Male and Warm Female voices, `talk faster` / `talk slower` / `normal voice speed`, and `be quiet` were not wired end to end.

## Decision
1. **Jargon-free Welcome (`src/sios/first_boot.py`, `src/sios/ui/app.py`):**
   - Replace raw model/voice codes with plain-English helpers (`welcome_hardware_detail`, `mic_status_note`, `_friendly_ai_tier_label`, `_friendly_gpu_label`, `_friendly_storage_label`) and `Calm Male`, `Warm Female`, `Quiet / Text only` options.
   - Make the Welcome screen layout responsive across both 1280×800 and 1024×768 with zero clipping, off-thread voice previews with honest no-audio feedback, Ants strictly Off by default, and effortless `Import later` for optional Old-OS import.
   - Sync Welcome choices across `config.json`, `VoiceSettings`, and `human_settings`, and reload Breath Home's live voice settings immediately upon entering Breath Home.
2. **Clean barge-in, glass visual states & natural voice commands (`src/sios/voice/tts.py`, `src/sios/core/human_settings.py`, `src/sios/core/chat_router.py`, `src/sios/ui/app.py`):**
   - Add a generation counter (`_speak_gen`) and `_speaking_inflight` guard in `VoiceSynthesizer` plus process reaping in `AudioPlaybackHandle.stop()` so barge-in cancels active and in-flight speech cleanly with zero orphaned audio processes.
   - Wire `idle`, `listening`, `thinking`, and `speaking` visual states to `GlassFormView`, the status pill, and a non-overlapping `Stop speaking` pill; trigger immediate barge-in on typing in the prompt bar, pressing `Escape`, clicking `Stop speaking`, or tapping the mic/pebble.
   - Add `voice_gender` to `human_settings.py` (synced to `config.json["voice"]["gender"]`) and route natural voice-control phrases in `chat_router.py` while preserving precedence so unrelated prompts (`"what voice is this?"`, `"talk about music"`, `"stop the timer"`) are never hijacked.

## Verification
- Isolated probe script verified zero-jargon Welcome copy, full persistence across all 3 stores, all 10 natural voice-control chat commands + non-hijack guards, and 1.1 ms mock TTS barge-in with zero orphaned process.
- Real GTK4 desktop captures under Xvfb verified at 1280×800 and 1024×768 with zero clipping or overlap.
- Unit suite `tests/test_first_boot_voice_u85.py` and full repository test suites pass.
