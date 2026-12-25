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
9. **Instant earcon** (`earcon.py`): a 140 ms soft two-note breath chime, generated in memory, played when a spoken goal is accepted and the reply is not already cached. Setting `earcon_enabled` (default on). Skipped when the reply is in the in-memory cache, because that reply starts in about 1 ms. Reply playback waits for the chime so the two do not overlap. Confirmation prompts, cancellations and progress cues do not play it.
10. **Idle reply-cache prewarm**: about 4 s after the pipeline starts, common acknowledgements and progress phrases for the selected locked voice are synthesized into the RAM cache (about 10 phrases, under 1.5 MB). Setting `reply_prewarm_enabled` (default on). Skipped when MemAvailable < 900 MB. Prewarm waits while any voice turn is active: concurrent Supertonic synthesis was measured to corrupt faster-whisper transcripts and stretch decodes to 7–13 s.
11. **Streamed novel replies** (`tts.py`): replies of 40+ characters are spoken as a short first chunk (a clause of at most 4 words, otherwise the first 3 words), then the remainder is synthesized while that chunk plays. Same voice, speed and 10 steps. Short replies are synthesized whole, because a one-word chunk costs almost as much as the short sentence.
12. **Follow-up continuation**: `process_pcm_stream` used to stop at the first endpoint and drop later audio in the same stream. When the follow-up window is open, audio after that endpoint is processed as the next turn, without requiring the wake phrase again.

## Consequences
- Weak tier meets <= 2.5 s for novel replies.
- Mid/strong meet <= 1.5 s for repeated/prewarmed replies and for the instant earcon path; novel replies that need fresh Supertonic synthesis land around 1.8–2.0 s.
- Streaming cuts the first chunk of a long novel reply from about 1.25 s to about 0.55 s of Supertonic time. End of speech to that first chunk is still about 1.85 s on mid/strong, because STT dominates. The earcon is what brings perceived acknowledgement under 1.5 s for a novel reply.
- Gap-closure medians (9 runs/tier): novel short reply weak 1828, mid 1935, strong 2003 ms; cached reply 1726 / 1294 / 1281 ms; earcon 1727 / 1295 / 1281 ms. Long novel reply, full synthesis 1849 / 2566 / 2596 ms; streamed first chunk 1764 / 1854 / 1885 ms.
- See `docs/VOICE.md` for the before/after table.
