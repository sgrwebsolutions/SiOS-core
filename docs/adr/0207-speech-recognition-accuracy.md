# ADR 0207: Speech Recognition Accuracy for Everyday Requests (Upgrade 135)

- **Status:** Accepted
- **Date:** 2027-01-01
- **Upgrade:** 135

## Context

Upgrade 134 (ADR 0206) added spoken-transcript normalization, phonetic file
matching and EN/FR/RU spoken confirmations on top of SiOS's local speech-to-text
(`faster-whisper`). The U134 main spoken bench reached 82/84 clean and 72/84
noisy, but the held-out spoken set stayed at 17/30 clean and 16/30 noisy.
A new unseen spoken set was frozen before any product change (commit 24ae9e3)
so the first score after the change could be recorded blind.

## Decision

Keep only changes that do not regress the U134 main spoken bench, and keep
weak-PC behaviour and the lean ISO unchanged.

1. **First-pass decode stays the U134 decode.**
   Always-on audio conditioning and command hotwords were tried and then turned
   off for the first pass. Together they restored clean audio on some held-out
   clips, but they dropped the U134 main noisy score from 72/84 to 63/84.
   The shipped first pass therefore does not denoise, uses only the wake-phrase
   hotwords, and keeps the U134 short-clip `without_timestamps=True` default.
   The conditioning code remains available behind an explicit `denoise` flag,
   which is off by default.

2. **Low-confidence second hypothesis (`src/sios/voice/asr_enhance.py`).**
   When the first decode is low confidence (`avg_logprob < -0.72`) or is a
   single word on energetic speech, a second hypothesis is decoded without
   hotwords and the candidates are rescored by acoustic log-probability,
   no-speech probability, compression ratio and known SiOS domain words.
   User file names are not injected into Whisper hotwords. A stricter gate
   (`avg_logprob < -0.80`) was measured and rejected because the main noisy
   score fell to 70/84.

3. **Optional `stt-small` add-on (`src/sios/voice/stt_addon.py`).**
   The ISO still ships the compact model only. Mid and strong machines on AC
   power, and not in Quiet, battery or offline mode, may use an optional
   SHA-256-verified `stt-small` pack under `$SIOS_HOME/addons/stt-small`.
   Hash mismatch, path traversal and symlinks fail closed. Weak PCs stay on
   the compact model. CPU determinism for strong hardware with `small` is
   preserved.

4. **Spoken "Did you mean…?" clarification.**
   On a voice turn that falls through to the generic fallback, SiOS may ask
   whether the user meant the closest safe everyday command, in EN/FR/RU.
   Yes runs the clarified request. No or silence does nothing. Clarification
   never suggests a destructive action. The frozen scorer counts the
   clarification prompt itself as a miss, because the action is not taken
   until the user confirms.

## Consequences

- On the restored first pass, the U134 main spoken bench returned to 82/84
  clean and 72/84 noisy on the mock path. Repeat runs of the same code were
  not perfectly stable: one repeat scored 77/84 and 66/84, and a later repeat
  scored 82/84 and 72/84 again.
- Held-out gains are smaller than the earlier always-on conditioning result.
  The restored code scored held-out 20/30 clean and 17/30 noisy, and a later
  repeat scored 19/30 and 17/30, both still above U134's 17/30 and 16/30.
- The earlier blind first-sight score on the frozen unseen set used the
  pre-regression code and is reported separately from the final-code score,
  which is not blind.
- Weak PCs get no new background threads or timers from this change.
