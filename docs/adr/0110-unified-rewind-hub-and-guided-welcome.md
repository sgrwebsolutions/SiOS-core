# ADR 0110 — Unified "Rewind Anything" Undo Hub & 15-Second "Meet SiOS" Guided Welcome

## Context
SiOS gives users reversible actions across six subsystems (human settings, smart workspaces, folder organizer, storage cleaner, optional old-OS importer, and task planner), and supports three interface styles (Talk, Hybrid, Manual) plus three hardware feels (Eco, Balanced, Full Power). However, users should never have to remember *which* subsystem made a change in order to undo it, nor spend minutes learning technical menus on day one.

## Decision
1. **Unified "Rewind Anything" Timeline & Undo Hub (`src/sios/core/rewind_hub.py`)**:
   - `list_rewind_timeline(limit=25)` aggregates real local undo histories across `human_settings`, `smart_resume`, `folder_organizer`, `storage_cleaner`, `old_os_import`, and `task_planner` into one normalized, newest-first timeline with zero fabricated entries and zero disk writes.
   - `request_rewind_undo(source=None, entry_id=None)` previews the target change and issues a short-lived, single-use `confirm_token` bound to `(source, entry_id)` persisted at `0o600` in `SIOS_HOME/rewind_hub_pending.json`.
   - `apply_rewind_undo(confirm_token)` validates and consumes the token once and dispatches exclusively to the real audited subsystem undo function (zero `sudo`, zero shell execution).

2. **15-Second "Meet SiOS" Guided Welcome (`src/sios/core/guided_welcome.py`)**:
   - `get_welcome_status()` returns read-only completion state (`SIOS_HOME/welcome_state.json`), real detected hardware summary, active mode/power/comfort settings, the 3 plain-English choice groups, and 3 tailored starter prompts.
   - `apply_welcome_choices(mode, power_profile, comfort="normal", local_only=True)` atomically updates `workspace_mode`, `hardware_tuner`, and `human_settings` (`easy_read` sets `text_size="large"` + `warm_screen=True`), saves `welcome_state.json` (`0o600`), and returns personalized starter prompts.
   - `skip_welcome()` dismisses the welcome cleanly without modifying any existing settings.

3. **Authenticated Local API, Lazy UI, CLI & Chat Router**:
   - `src/sios/ui/rewind_welcome_api.py` + `web_shell.py`: extends `GET /api/rewind/timeline` (backward-compatible with Rewind Time-Machine checkpoints + unified `entries`), and adds `POST /api/rewind/undo`, `GET /api/welcome/status`, and `POST /api/welcome/apply` behind `127.0.0.1` + `X-SiOS-Token` + `Host`/`Origin` validation.
   - Breath UI adds a lazy-loaded "Rewind Anything Hub & Quick Welcome" card inside the existing **Rewind & Focus** tab (12 tabs unchanged, 0 eager fetches, 100% `createElement`/`textContent` DOM safety).
   - Lazy CLI subcommands `sios rewind-hub` and `sios welcome` keep CLI import time ≤ 80 ms.
   - Chat router routes `"undo what I just did"`, `"show my rewind timeline"`, `"rewind my last change"`, `"show me how sios works"`, and `"guided setup"` read-only without colliding with existing intents.
