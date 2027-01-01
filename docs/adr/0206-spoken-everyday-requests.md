# ADR 0206: Spoken everyday requests (Upgrade 134)

## Status
Accepted

## Context
Upgrades 131–133 made typed everyday requests work well. Spoken requests arrive as speech-recognition text: no punctuation, fillers, false starts and self-corrections, homophones, misheard file names, and weak recognition of short French and Russian phrases. The desktop voice, hold-to-talk overlay and live conversation all send transcripts through `handle_native_chat(..., input_style="voice")`.

## Decision
- Add `sios.core.spoken_normalize`, used only when `input_style == "voice"`, so typed chat is unchanged.
  - Remove fillers (EN/FR/RU) and repeated false starts.
  - Convert spoken number words (EN/FR/RU) to digits in settings values, percentages and durations.
  - Apply self-corrections: keep the command after the last correction marker ("copy the, no, move …"), and carry the setting name over when the correction uses a pronoun ("turn the brightness up no wait turn it down").
  - Fix homophones in context ("too the desktop", trailing "down to", "write now", "to-do", "and do that" for "undo that") and common misheard command words, including French and Russian verb forms.
  - Repair misheard file names by sound against the user's standard folders, only in file-related requests, never rewriting the leading verb, and never swallowing a preposition.
- File actions: prefer a candidate whose name contains a spoken modifier ("holiday copy"), match misheard destination folders phonetically only when one folder is a clear winner, accept French "sur" as a destination preposition, and treat "put <file> on/in <folder>" as a move.
- Follow-ups: "copy it / move it to <folder>" uses the file from the previous turn.
- Safety: Russian mass deletion of documents and French/Russian requests to show a private key are refused.
- Spoken confirmation: when a voice turn leaves a confirmation pending, the reply says to answer yes or no and that silence means nothing happens. Yes/no in English, French and Russian are accepted, including after a filler; unrelated replies cancel the pending action.
- Spoken replies: `prepare_speech_text` says file names instead of long paths and summarises long lists.
- Language: short ambiguous voice turns can fall back to the language of recent voice turns, stored locally in the SiOS home.

## Consequences
Spoken scores on the frozen main bench rose clearly (see docs/perf/u134-results.md). The separate held-out spoken set improved much less, mainly because the small base speech-recognition model still mishears or drops entire short phrases. Voice audio stays local and is never uploaded.
