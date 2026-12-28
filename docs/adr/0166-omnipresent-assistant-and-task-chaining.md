# ADR 0166 — Omnipresent Assistant Overlay, Local Context Awareness & Multi-Step Task Chaining (Upgrade 90)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Scope:** `src/sios/ui/command_overlay.py`, `src/sios/ui/app.py`, `src/sios/ui/session.py`, `src/sios/cli.py`, `scripts/build_iso.sh`, `src/sios/core/assistant_context.py`, `src/sios/core/task_chain.py`, `src/sios/core/chat_router.py`, `src/sios/core/pending_confirm.py`, `src/sios/ui/native_chat.py`, `src/sios/journal.py`, `tests/test_omnipresent_assistant_u90.py`

## Context
SiOS aims to feel like an omnipresent local assistant you can summon from anywhere, while keeping Manual mode a normal Linux desktop and Hybrid mode a blend of both. Previously, users in Manual, Files, or Rewind views had to switch back to Home or use a limited search box, deictic references like "what's this file?" or "rename these" had no awareness of the active selection, and multi-action sentences required multiple back-and-forth turns.

## Decision
1. **Omnipresent Glass Command Overlay ("Ask SiOS…")**:
   - Added a compact frosted-glass command overlay (`src/sios/ui/command_overlay.py`) mounted at the top of Breath's `Gtk.Overlay` stack so it opens over any view (Home, Hybrid, Manual, Files, Rewind).
   - Registered global in-app `Gtk.ShortcutController` shortcuts for `<Super>space` and `<Control>space` (plus `_on_key_pressed` fallback) and added unobtrusive orb trigger buttons in the Manual top bar and Hybrid panel.
   - Reuses the existing `handle_native_chat` router, glass light-form states (`idle`/`listening`/`thinking`/`speaking`), and push-to-talk `_toggle_voice_input()` path (gracefully keeping text entry focused when no mic is available). `Esc` or clicking the backdrop outside the glass card dismisses the overlay and restores focus to the prior widget.
   - Added `sios ui --summon` (user-private `$XDG_RUNTIME_DIR/sios-summon` signal polled lightly by `BreathApp`) and a minimal `labwc` `rc.xml` binding `W-space` (`Super+Space`) in `ensure_labwc_config()` and `/etc/xdg/labwc/rc.xml` in `scripts/build_iso.sh`. Note: under Wayland compositors without `xdg-activation` token handoff from external apps, `win.present()` raises SiOS reliably when SiOS owns the surface and requests focus best-effort when another native Wayland app is focused.

2. **Local-Only Context Awareness (`src/sios/core/assistant_context.py`)**:
   - Collects a bounded local snapshot (`mode`, `view`, `focused_folder`, `selected_files`) and passes it through `sanitize_context()`.
   - Every path is checked against `sios.security.guard.is_secret_path()`; flagged paths are silently dropped and never exposed to routing, UI badges, replies, or off-device services.
   - Resolves deictic requests (`"open this"`, `"what's this file?"`, `"rename these to ProjectAlpha-1..."`) safely. Batch renames are strictly non-mutating on Turn 1, queue a single-use expiring `pending_confirm` (`context_rename_execute`), execute via two-phase temp moves, and record an undoable Action Journal entry.

3. **Bounded Multi-Step Task Chaining (`src/sios/core/task_chain.py`)**:
   - Deterministically splits multi-action sentences (e.g. `"make a folder ProjectAlpha in Documents, move my PDFs from Downloads there and remind me at 6pm"`) into ordered `PlanStep`s (capped at `MAX_CHAIN_STEPS = 8`), with an optional bounded `llm_splitter` fallback.
   - Strictly avoids hijacking single commands (`"turn off wi-fi"`, `"what did Ants send?"`, `"pause the timer"`, `"open my report"`, `"pick up where I left off"`) or splitting `"and"` inside names/titles (`"Bread and Butter.pdf"`, `"Rock and Roll"`, `"Terms and Conditions.pdf"`).
   - Turn 1 is strictly non-mutating: displays a plain-English numbered plan and queues one single-use expiring `pending_confirm` (`task_chain_execute`).
   - Turn 2 (`"yes"`) executes steps sequentially off the UI thread with live overlay progress updates, re-checks `is_secret_path()` on every path, enforces fail-closed native approval (`NativeApprovalVerifier` / `NativeConfirmBridge`) on destructive and app/file-launch steps, stops on first failure with an honest report, and records a grouped `task_chain` entry in `sios.journal` for one-click Undo.

Read-only compound queries already handled by the existing compound orchestrator (ADR 0121), such as `"check my battery and show my notes"`, keep their previous routing.

## Verification
- `tests/test_omnipresent_assistant_u90.py` (13 tests: shortcut registration, overlay open/close across all 5 views, secret-path suppression, context open/inspect/rename/undo, chain parsing + non-split cases, cap at 8, non-mutating Turn 1, sequential execution with progress, stop-on-failure, fail-closed native approval, Action Journal undo, non-hijack, and labwc config/summon).
- Headless Xvfb GTK4 visual checks at 1280×800 and 1024×768 (`/workspace/sios-proof/overlay_u90_manual.png`, `overlay_u90_manual_1024.png`, `overlay_u90_chain.png`).
- Protected manifest regenerated (0 mismatches), Python 3.10 AST / ≤250-line / unused-import / CLI import-time checks, full Python test suite, Go USB maker tests, and 41/41 E2E checks.
