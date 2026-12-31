# ADR 0192: Conversational corrections and short-term context

## Status

Accepted (Upgrade 118).

## Context

Conversation mode (ADR 0187, 0189, 0190, 0191) lets people talk to SiOS like a phone call, and Upgrade 117 made sure a follow-up spoken while SiOS is busy is not lost. But a follow-up was still treated as a brand-new command. After "set volume to 50", saying "actually make it 30%" fell through to generic chat and the volume stayed at 50. "undo that" and "never mind" looked for Rewind snapshots that volume changes do not create. References such as "the second one", "open it", "send that to Alex" or "do the same for the other file" were not resolved, because file searches answered by the agent were never recorded in the dialogue state.

## Decision

1. **Shared in-memory context.** `src/sios/core/conversation_context.py` records the last turns (at most 8, expiring after 10 minutes) in process memory only: the control that changed (volume or brightness, with its previous value), the folder opened, files listed by a search, and the file last opened. Secret-looking paths and requests are not recorded. Nothing is written to disk.
2. **One wrapper for every surface.** `handle_native_chat` (typed desktop chat, desktop voice, and web voice through `web_conversation.default_chat`) and `BreathShellBridge.handle_chat` (web typed chat) call the same `resolve_followup` before normal routing and `remember_turn` afterwards. There is no per-surface copy.
3. **Corrections amend the previous action.**
   - "actually make it 30%", "no, make it 20", "I meant 30" set the control changed in the last action to the new value, once. The original command is not re-run.
   - "a bit more" / "a bit less" (and "louder", "quieter", "brighter", "dimmer") adjust the control from the last action.
   - "undo that", "never mind", "forget that" put the volume or brightness back to the value before the last change, using the same control functions that applied it.
   - "actually restart instead" after a pending risky question is routed as "restart", so the normal inline confirmation still applies. While any confirmation is pending, other follow-ups are left to the existing yes/no handling.
4. **References.** "the second one" opens that search hit; "open it" opens the single hit or asks which one when there are several; "no, the other one" opens the other hit, or the other of Documents/Downloads after a folder was opened; "do the same for the other file" repeats an open on the other listed file; "send that to Alex" resolves the file and asks for confirmation, and nothing is sent.
5. **Local LLM as optional helper.** With `SIOS_LLM=mock`, or when no local backend is available, only the deterministic rules run. When a local LLM is available and the rules do not match a short follow-up, the LLM may suggest one of the same fixed actions (set, adjust, undo, open N, other). Anything else is ignored, and any error falls back to normal routing.
6. **Clearing.** The context is cleared when a desktop or web voice conversation stops (shared `LiveConversation.stop`) and when the user types "bye".

## Consequences

- Corrections change the earlier result instead of producing a confused reply, and actions are not duplicated.
- Risky actions keep their inline confirmation.
- Limits: references cover files and the Documents/Downloads folders; "send that to Alex" asks but does not yet perform a confirmed send; corrections are English-first; the context lives in one process, so separate processes do not share it.
