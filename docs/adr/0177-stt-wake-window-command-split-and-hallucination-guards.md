# ADR 0177: Upgrade 101 — Local STT Wake-Window Spotting, Language-Locked Command Split, Hallucination Guards & CPU Determinism

- **Status:** Accepted
- **Date:** 2026-12-29
- **Builds on:** ADR 0168, ADR 0169, ADR 0176

## Context

After Upgrade 100 added an armed-wake re-decode retry, `tests.test_voice_input.TestRealSynthesizedAudioENFRRUEndToEnd` still failed 3/20 repeats on local `faster-whisper` CPU inference:
- empty French transcripts,
- French repetition/hallucination loops,
- dropped trailing Russian command words ("Привет СиОС, включи" without "музыку"),
- EN/FR language-ID flips on short clips containing "SiOS".

The Upgrade 100 retry also ran up to 2 extra full decodes for ordinary non-wake ambient speech, which is costly on weak PCs, and was skipped whenever the follow-up window was active.

## Root Causes Found

1. **Stochastic temperature fallback (`temperature=(0.0, 0.2)`):** When greedy decoding tripped Whisper's internal thresholds, `faster-whisper` fell back to random sampling at `0.2`, causing non-deterministic drops and repetition loops.
2. **CTranslate2 multi-threaded CPU `int8` drift:** On x86_64 CPU, `faster-whisper small` with `compute_type="int8"` and 4 threads produced non-deterministic outputs across byte-identical short clips (including occasional hallucinations even at `temperature=0.0`). Running `float32` on strong-tier CPU (`small`, 4 threads) was 100% deterministic across 30/30 clips, and capping CPU `int8` to `<= 2` threads on weak/mid tiers preserved low RAM while eliminating 4-thread `int8` drift.
3. **Mixed-language wake biasing & timestamp jumps:** Passing all EN/FR/RU wake variants in one hotword string biased Russian/French decodes toward English tokens, and default timestamp prediction (`without_timestamps=False`) could skip the first ~1.0s wake phrase after a comma pause.
4. **Silero VAD clipping on retry:** Retrying an already-endpointed utterance with `vad_filter=True` occasionally clipped leading soft greetings ("Hey" / "Salut").
5. **No hallucination guards:** Segment `compression_ratio`, `avg_logprob`, `no_speech_prob`, and word/n-gram repetition loops were never checked, allowing garbage to reach chat.

## Decision & Changes

1. **Dedicated wake-window spotting (`STTWorker.spot_wake_pcm` in `src/sios/voice/stt.py`):**
   - Decodes only the leading wake window (default `1.8s` + `0.3s` trailing zero-pad so boundary words are not clipped) with `temperature=0.0`, `beam_size=2`, `max_new_tokens=24`, `word_timestamps=True`, and single-language wake `hotwords` selected *after* language ID.
   - Extracts `wake_end_s` from word timestamps (`estimate_wake_end_s` in `src/sios/voice/wake.py`).
   - Returns `likely_wake=False` for ordinary non-wake speech (`has_partial_wake_signal`), stopping immediately with **0 extra decodes**.
2. **Separate language-locked command decode (`STTWorker.transcribe_command_pcm`):**
   - Slices the audio after `wake_end_s - 0.08s` and decodes the command with the language locked from voted LID and **no wake hotwords** polluting the command.
3. **Multi-window voted language ID (`_detect_lang_voted`):**
   - Fast path: accepts a single full-clip `detect_language` pass when a configured language scores `>= 0.85`.
   - Uncertain path: votes across full + post-wake tail (+ middle window for longer clips) restricted to configured languages (`en/fr/ru`), preventing "SiOS" at the start from flipping FR/RU clips to EN.
4. **Hallucination & empty-result guards (`check_stt_quality`, `detect_repetition_loop`):**
   - Rejects empty/punctuation-only output, `compression_ratio > 2.2`, `no_speech_prob > 0.75` (or `> 0.60` with `avg_logprob < -0.90`), `avg_logprob < -1.25`, and word/n-gram repetition loops.
   - Performs **at most 1** targeted retry (`vad_filter=False`, `beam_size=5`, `no_speech_threshold=0.85`) on energetic audio; if still rejected on an active turn (PTT, follow-up, or confirmed wake), replies with a short localized repeat prompt (`"Sorry, say that again?"` / `"Désolé, peux-tu répéter ?"` / `"Извини, повтори, пожалуйста?"`) and `route="none"` instead of routing garbage to chat.
5. **CPU determinism & short-clip stability:**
   - `temperature=0.0`, `repetition_penalty=1.1`, `no_repeat_ngram_size=3`, `without_timestamps=True` for short utterances (`<= 20s`), `log_prob_threshold=None` so Python `check_stt_quality` owns rejection.
   - Strong-tier CPU `small` uses `float32`; weak/mid CPU `int8` caps `cpu_threads <= 2`.

## Verification

### 1. Standalone 30x EN/FR/RU Real-Audio Proof
- Command: `PYTHONPATH=src:tests python3 -m unittest tests.test_voice_input.TestRealSynthesizedAudioENFRRUEndToEnd` x 30
- Result: **30/30 passed** (100%, ~11.0s per full EN+FR+RU run).

### 2. Locked Held-Out Set (12 Fresh Synthesized Clips, Created Before Tuning)
12 new Piper clips in EN/FR/RU (9 wake+command, 3 non-wake controls) using different voices (`en_US-amy`, `en_GB-alan`, `en_US-ryan`, `en_GB-cori`, `fr_FR-tom`, `fr_FR-upmc`, `ru_RU-irina`, `ru_RU-ruslan`) and different sentences from the test fixtures, SHA-256 locked before tuning and run once at the end through the production worker wake+command split:
- **Wake detection:** **9/9** (100%)
- **Non-wake controls (no false wake, 0 retries):** **3/3** (100%)
- **Language & command accuracy on wake clips:** **8/9** (88.9%)
  - Honest miss: `ru_wake_3` (`ru_RU-irina-medium`, "Привет СиОС, поставь таймер на пять минут.") triggered wake cleanly, but the post-wake command slice flipped to `en` and produced a Whisper hallucination ("Thanks for watching.").

### 3. Measured Latency per Hardware Tier (Warm Worker, Offline CPU)

| Tier | Model | Single Full Decode (Wake) | Split Wake (Spot + Cmd) | Non-Wake Control (Spot Only, 0 Retries) |
|---|---|---:|---:|---:|
| Weak (3.5 GB, 2c) | `tiny` (int8, <=2t) | 399 ms | 452 + 397 = 849 ms | 407 ms (vs 408 ms single) |
| Mid (8 GB, 4c) | `base` (int8, <=2t) | 908 ms | 881 + 771 = 1653 ms | 789 ms (vs 840 ms single) |
| Strong (16 GB, 8c) | `small` (float32, 4t) | 2290 ms | 2323 + 1859 = 4181 ms | 2478 ms (vs 2171 ms single) |

Non-wake ambient speech incurs **0 retries** and **0 command decodes** on all tiers (a major win over Upgrade 100's 3x full decode cost on non-wake speech).

### 4. Stage-5 ISO Rebuild & QEMU Proof
- **ISO:** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`
- **Size:** `1,186,897,920` bytes (`1131 MiB`, < 2 GB)
- **SHA-256:** `f541c61ddcc0bff356de57deea2c75003de6b741b141ed76bb566624722219c8`
- **Installed VM disk:** `/workspace/sios-proof/installed-u101.qcow2`
- **QEMU proof (`tools/e2e/qemu_iso_proof.py`):** Exit 0, all live + installed boot probes green (`core_healthy`, `u100_global_htt_sendkey_ok`, `u100_hybrid_clarify_ok`, `u100_modes_ok`, `u100_open_anything_ok`, `u100_ui_transitions_ok`).

### 5. Suites & CI
- New unit tests: `tests/test_voice_u101_stt_hardening.py` (8 tests).
- Go `tools/usb-maker`: `go test -count=1 ./...` and `go build` pass.
- E2E (`tools/e2e/run.sh`): 41/41 scenarios pass.
- Full `scripts/test.sh` and GitHub Actions CI verified green.

## Honest Limitations

- **Synthesized audio is not a real microphone.** Both the 30x fixture repeats and the 12-clip held-out evaluation use clean Piper-synthesized speech; real-world microphones introduce room reverb, background noise, clipping, accents, and far-field attenuation that still require bare-metal hardware testing.
- **Short Russian post-wake slices can still flip language:** As shown by `ru_wake_3` (8/9 on held-out), a short post-wake command slice can occasionally mis-ID as English and emit a stock Whisper phrase ("Thanks for watching.") that passes logprob/compression thresholds. A future pass can tighten language-consistency checks between the wake greeting and the command slice and add a small stock-hallucination filter.
- **Split wake+command adds one extra Whisper encoder pass on confirmed wakes** (since Whisper pads every window to 30s), roughly doubling latency on confirmed wake+command turns while eliminating the 3x penalty on non-wake ambient speech.
