# ADR 0191: Conversation turn-taking polish

## Status

Accepted (Upgrade 117).

## Context

Upgrade 116 brought continuous call-style conversation to the web shell on top of the shared `LiveConversation` pipeline (ADR 0187, ADR 0189). Testing found four gaps:

1. Frames that arrived while the previous turn was still being transcribed or answered were dropped (`if self.busy(): self.endpointer.reset(); return`). A follow-up such as "actually make it 30%" spoken right after "set volume to 50" was lost, on both the desktop and the web shell.
2. The microphone level check ran on the first 20 frames (about 600 ms). When the stream started with silence, as it usually does, SiOS wrongly said "I can't hear you well".
3. The web shell captured audio with the deprecated `ScriptProcessorNode`, which runs on the main thread.
4. In web hold-to-talk mode, releasing the Mic button or Space before the microphone and session had finished starting was ignored, so recording stayed on.

## Decision

1. **Queued follow-up turns.** While the pipeline is busy, endpointing keeps running. Each finished utterance is queued in memory (at most 3 utterances and 30 seconds of audio). When transcription finishes and the agent is no longer working, the oldest queued utterance is transcribed and handled, in spoken order. Each queued utterance is removed from the queue before it is transcribed, so it is handled exactly once. If the user says "bye" while busy, the conversation ends and anything queued after it is discarded. The queue is cleared when the conversation stops. If a reply is playing while processing is still busy, the existing self-voice rejection and barge-in rules still apply.
2. **Mic gain judged on real signal.** The level check waits until at least 5 frames carry speech-like energy (RMS at or above 0.0008) and at least 20 frames have been seen; it then judges the most recent 3 seconds. If no speech-like energy appears for about 6 seconds, the check runs on the whole window, so a dead or muted microphone is still reported.
3. **AudioWorklet capture.** The page loads `/web/pcm-capture-worklet.js` from the local server (same origin, allowed by the existing CSP, no CDN) and captures with `AudioWorkletNode`. If AudioWorklet is missing or the module fails to load, it falls back to `ScriptProcessorNode`. Both paths share the same resampling and sending code.
4. **Hold-to-talk release is remembered.** The client tracks whether the hold is still pressed. A release that happens while starting sets a flag, and when the session starts it is released and closed immediately. `pointercancel` is handled like a release.

## Consequences

- Follow-ups and corrections spoken while SiOS is thinking are no longer lost, and they run after the earlier turn, once each.
- A queued follow-up is acted on after the previous action has finished, so a correction such as "actually make it 30%" applies to the result of the earlier command.
- The frozen bench `tests/bench/turn_taking_bench_u117.py` (sha256 `268028b2325303c041d56b848ae87ad4446f38ae738100de8296f292b693d2e4`) went from 3/12 before to 12/12 after.
- Audio is still processed in memory only. Tests use synthetic audio; real microphones and browsers still need field testing.
