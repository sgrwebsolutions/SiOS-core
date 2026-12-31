# ADR 0190: Continuous Call-Style Conversation in the Web Shell (Upgrade 116)

- **Status:** Accepted
- **Date:** 2026-12-31
- **Related:** ADR 0187 (Jarvis Conversation Mode), ADR 0189 (Real-Mic Jarvis Robustness)

## Context

Upgrade 111 (ADR 0187) added call-style conversation on the desktop microphone, and Upgrade 115 (ADR 0189) made it robust on real microphones. The web shell (Breath Evolved page) still had no microphone capture: pressing Space only showed a "Push-to-talk listening" hint, so people using the web shell could not talk to SiOS at all, let alone hold a continuous conversation.

## Decision

1. **One tap starts a call.** A **Mic** button sits next to **Go** in the glass bar. One tap asks the browser for the microphone (the browser's own permission prompt, remembered by the browser) and opens a continuous conversation. The status line under the bar shows the in-call state: "In conversation — listening, tap to end", "thinking…", or "speaking, you can interrupt".
2. **Reuse, don't fork.** The browser streams 16 kHz mono PCM (base64 JSON, 120 ms chunks with sequence numbers) to `/api/voice/conversation/*`. `src/sios/ui/web_conversation.py` feeds those frames into the same `LiveConversation` used by the desktop (U111/U115): tier VAD and endpointing, self-voice rejection, bye phrases, the silence timeout, and settings reloads. Transcripts go to `handle_native_chat(..., input_style="voice")`, the same shared path as desktop voice, so everyday actions run first with an undo offer and real-risk questions stay inline.
3. **Barge-in.** The page reports when a spoken reply starts and ends. While a reply plays, user speech detected by the shared self-voice rejector stops playback in the browser (`interrupt` event). The browser's own echo cancellation is requested on capture; on the weak tier the desktop "pause capture during TTS" fallback is replaced by that browser echo cancellation so barge-in stays possible.
4. **Ending.** Say "bye" (EN/FR/RU closing phrases), tap the Mic button again, or stay silent for the configured timeout (default 45 s). Closing the tab ends the session; a session whose browser stops sending audio is closed server-side.
5. **No double actions.** Re-sent or out-of-order audio chunks (same or lower sequence number) are ignored, and frames arriving while a turn is being transcribed or answered are dropped by the shared pipeline.
6. **Graceful fallback.** If the browser blocks the microphone, no microphone exists, or the browser lacks audio capture, the status line says so in plain words and typing still works. If continuous conversation is turned off (hold-to-talk only), the Mic button becomes hold-to-talk: hold, speak, release, and the single recording is answered once. If microphone use was revoked in Control Center, the web shell respects that. If no speech engine is installed, voice falls back with a message.
7. **No extra dialogs.** SiOS shows no confirmation dialog of its own for microphone use or everyday actions in the web shell.
8. **Browser capture is not a call.** The desktop suppression that treats a browser recording the microphone as an active call ignores plain browser capture streams for web-shell sessions; streams marked as phone/communication still suppress.

## Security and privacy

- All conversation endpoints require the local session token and same-origin checks, like every other `/api/` route.
- Audio chunks are size-limited, decoded strictly, processed in memory, and never written to disk.
- The client uses `textContent` only and loads no external resources.

## Consequences

- The web shell gets the same continuous conversation as the desktop without duplicating conversation logic.
- Browser audio uses `ScriptProcessorNode` for broad compatibility; it is deprecated in favour of AudioWorklet and may be replaced later.
- Measurements on this box use Chrome's fake microphone fed with synthesized speech; real browser/microphone combinations still need field testing.
