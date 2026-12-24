# ADR 0018 — "Need a hand?" Local Struggle Helper

- **Status:** Accepted
- **Date:** 2026-12-24
- **Stage:** 5

## Context
Manual Mode gives users a normal Linux PC when they want one, but users still hit friction: a Windows `.exe` that fails to launch, repeated failed commands, cryptic error dialogs, trying the same action three times, or wandering through settings menus. SiOS should notice and quietly offer to take over without ever feeling like Clippy or interrupting games/calls.

## Decision
1. **Purely local detection (`sios.helper.detector.StruggleDetector`)**:
   - Triggers on five explicit signals: `app_launch_failed`, `error_dialog`, `command_failed` (≥2 failures), `repeated_action` (≥3 tries in 120 s), and `settings_wandering` (≥4 panel visits across ≥3 distinct panels in 120 s).
   - Never transmits telemetry or shares events with Ants. All decisions are logged locally to `~/.sios/helper_log.jsonl`.
2. **Strict anti-annoyance & suppression**:
   - Never appears when `fullscreen`, `game_running`, or `call_active` is true.
   - Enforces a cooldown (120 s default) between offers.
   - Clicking **No thanks** triggers exponential back-off (5 min → 15 min → 45 min, capped at 60 min).
   - Users can mute a specific task (`task_key`) or disable the helper globally (`helper.enabled = false`).
3. **Calm non-modal pill → explicit intent + plan → one-click undoable execution**:
   - Appears as a small frosted pill near the bottom: `Need a hand?  [Yes] [No thanks]`, never stealing window focus.
   - Clicking **Yes** states the inferred intent as a question (e.g. *"You want to install or run setup.exe from this file, right?"*) and lists concrete steps.
   - One click executes via existing `sios.opener` and records an undo entry in `sios.journal`.

## Consequences
- Users in Manual Mode get help exactly when something breaks, with zero focus theft and zero privacy risk.
- Every offer and suppression reason is auditable locally and unit-tested.
