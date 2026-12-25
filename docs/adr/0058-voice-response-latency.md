# ADR 0058 — Voice Response Latency

- **Status:** Accepted
- **Date:** 2026-12-25
- **Extends:** ADR 0057 (Hands-Free Voice Polish), ADR 0055 (Weak-PC Performance Diet)

## Context
ADR 0057 measured about 3.1–3.5 s from the end of capture processing to the first TTS audio, and that figure did not include the 660 ms endpointer hangover. Counting from end of speech, the legacy path is about 3.9–4.4 s on this CPU-only box. Targets: <= 1.5 s on mid/strong and <= 2.5 s on weak.

## Decision
1. **Adaptive endpointing** (`vad.py`): hangover 660 ms -> 450 ms for utterances with >= 0.9 s of speech; short utterances keep a 600 ms hangover so brief replies are not cut.
2. **Speculative STT** (`pipeline.py`): 90 ms after speech stops, transcription of the captured speech starts on a background thread while the endpointer confirms end-of-speech. The result is reused only if no further speech arrived (utterance not longer than snapshot + hangover + 90 ms). This hides up to ~360 ms of STT behind the hangover.
3. **Language-conditioned decode** (`stt.py`): a cached multilingual `tiny` model detects EN/FR/RU (~260 ms), then `small` decodes with that language fixed. Whisper's own language detection on `small` costs ~0.6 s. `tiny`/`base` alone were rejected: wake recall 11–12/14 and garbled FR/RU commands.
4. **Tier STT plan**: voice turns use cached `small` on every tier (accuracy), with CPU threads capped at 4 because 8 threads produced occasional 5–12 s decodes.
5. **Resident TTS** (`resident_tts.py`): one warm Supertonic/Piper worker per engine replaces a fresh process + model load per utterance. Same models, voices, speeds and steps. Background unloader releases idle workers (default 600 s) and unloads under memory pressure (MemAvailable < 700 MB).
6. **In-memory reply cache**: repeated short replies (<= 160 chars) are served from RAM in ~1 ms. Nothing is written to disk.
7. **Cache lookup fix**: models downloaded into the SiOS model dir were treated as HF-cache entries and failed to load offline (`tiny`, `base`).
8. Locked voices unchanged: male Supertonic M5 @ 0.95, female 2xF3+1xF5 @ 0.88, Piper joe/kristin fallback.

## Consequences
- Weak tier meets <= 2.5 s for novel replies.
- Mid/strong meet <= 1.5 s for repeated/prewarmed replies and for the instant earcon path; novel replies that need fresh Supertonic synthesis land around 1.9–2.1 s.
- See `docs/VOICE.md` for the before/after table.
