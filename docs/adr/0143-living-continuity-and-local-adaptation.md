# ADR 0143: Living Continuity ("Pick up where I left off") & Transparent 7-Day Local Adaptation

- **Status:** Accepted
- **Date:** 2026-12-28
- **Upgrade:** 67

## Context
Users returning to their computer want a calm, plain-English way to pick up where they left off without being tracked by cloud telemetry or surprised by opaque heuristics. They also want SiOS to adapt honestly to their everyday rhythm during the first week — while showing every learned preference transparently and letting them forget any single item, forget any trait, or wipe everything in one click.

## Decision
1. **Local-only Continuity Engine (`src/sios/core/continuity_engine.py`):**
   - Persists strictly in `SIOS_HOME/continuity_state.json` with `0o600` permissions and atomic `tempfile` + `os.replace` writes.
   - Bounded storage: max 25 recent safe items, max 20 learned traits, max 90 active days, max 20 reversible forget entries for Rewind Hub.
   - **Hard privacy guard:** Every target path, title, and metadata string passes `sios.security.guard.is_secret_path()` and secret-token scrubbing before recording. Secret/credential paths (`passwords.txt`, `.env`, `.ssh`, `.kdbx`, `.pem`, etc.) are never recorded (`recorded: False, reason: "secret_path_blocked"`).
   - **Preview-only resume:** `get_resume_summary(limit=3)` and `preview_resume_item(item_id)` return safe preview plans (`preview_only: True`), checking file existence and suggesting `open_anything_concierge` or workspace focus without ever auto-executing destructive actions.
   - **Transparent 7-day adaptation:** Tracks `first_seen_day`, `active_days`, `day_number` (1–7+ phase labels from `"Day 1 — Getting to know you"` to `"Week 1 complete — Tuned to your rhythm"`), `mode_counts`, top 3 `intent_counts`, `input_style`, `reply_style`, and plain-English `learned_traits`, each individually forgettable via `forget_trait(trait_key)`.
   - **One-click privacy controls:** `forget_item(item_id)`, `forget_trait(trait_key)`, and `reset_continuity(clear_adaptation=True)`.
2. **Integrations:**
   - Registered `continuity_engine` as the 23rd subsystem in `src/sios/core/rewind_hub.py` (with `undo_continuity_action`) and `continuity_state.json` as the 13th allowlisted store in `src/sios/core/personal_backup.py`.
   - Added `continuity_resume` and `continuity_adaptation` NLU intents in `src/sios/core/nlu_intent.py`, routed in `src/sios/core/chat_router.py`, `src/sios/core/human_orchestrator.py`, and `src/sios/core/command_palette.py` (`"Pick up where I left off"`).
   - Added lazy `sios resume [summary|status|preview|forget] [--all] [--trait] [--json]` CLI subcommand in `src/sios/cli.py` while preserving fast startup (`import sios.cli <= 45 ms`).
   - Added authenticated Web Shell endpoints (`GET /api/continuity/summary`, `POST /api/continuity/preview`, `POST /api/continuity/forget`, `POST /api/continuity/reset`) in `src/sios/ui/web_shell.py`.
   - Added lazy `#cc-living-continuity-card` inside the existing `Memory & Habits` Control Center tab (12 tabs unchanged, 0 eager fetches on initial load, pure DOM with zero `innerHTML`, WCAG AA `:focus-visible`, and `weak_pc_still` compatibility).

## Consequences
- Users get calm, transparent continuity and first-week adaptation with zero cloud telemetry and full one-click forget/reset control.
- Existing NLU accuracy, protected-core manifest integrity, CLI startup budget, and zero-eager-fetch Breath UI invariants remain intact.
