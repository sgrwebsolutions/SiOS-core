# ADR 0126: Modular `web_shell.py` Route Dispatcher & Unified Ctrl+K "Ask Anything" Command Palette

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
1. As SiOS grew through Upgrades 25–51, `_BreathRequestHandler.do_GET` and `do_POST` in `src/sios/ui/web_shell.py` accumulated inline core/static/telemetry/workspace routes, pushing `do_GET` past 240 lines and `do_POST` past 220 lines.
2. Users now have 23 plain-English capabilities, pinned/installed apps, saved Session Continuity moments, Today Hub quick actions, pinned Quick Notes, 3 interaction modes (`Talk`, `Hybrid`, `Manual`), and 12 Control Center tabs. Finding any action in one keypress without remembering jargon or tab names makes SiOS feel truly effortless.

## Decision
1. **Modular `web_shell.py` Route Dispatcher:**
   - Extract `_serve_static_get`, `_dispatch_telemetry_get`, `_dispatch_workspace_files_get`, `_dispatch_misc_api_get`, `_dispatch_core_chat_post`, `_dispatch_workspace_rewind_post`, and `_dispatch_files_apps_post` inside `_BreathRequestHandler`.
   - Reduce `do_GET` to 33 lines and `do_POST` to 20 lines while preserving 100% identical loopback binding, origin/host checks, `X-SiOS-Token` authentication, HTTP status codes, and Audit 2–4 security properties.
2. **Unified "Ask Anything" Command Palette (`src/sios/core/command_palette.py`):**
   - 100% local, fast, read-only fuzzy search across all `human_orchestrator` capabilities (with plain-English synonyms), `app_concierge` pinned/discovered apps, `session_continuity` moments, `smart_home_hub` custom quick actions, `quick_notes` pinned notes, interaction modes, and the 12 Control Center tabs.
   - Adapts to user habits via `SIOS_HOME/command_palette.json` (`0o600` atomic writes, secret-scrubbed, max 20 recents), boosting frequently and recently picked actions.
3. **API, Breath UI, CLI, Chat Router & Orchestrator Integration:**
   - Authenticated `GET /api/palette/search` and `POST /api/palette/pick` in `src/sios/ui/command_palette_api.py`.
   - Keyboard-triggered (`Ctrl+K` / `Cmd+K` or topbar `Ask · ⌘K` button) Breath UI overlay (`#cc-palette-overlay`, `#cc-palette-input`, `#cc-palette-results`) with 0 eager `/api/palette/*` fetches on page load, 12 Control Center tabs unchanged, safe DOM `createElement`/`textContent` rendering (0 `innerHTML`), and clean `Escape` close.
   - Lazy CLI subcommand `sios find-action [query] [--limit N] [--json]`.
   - Read-only `chat_router` route (`"find action ..."`, `"search commands ..."`, `"open command palette"`) and 23rd `human_orchestrator` capability (`command_palette`).

## Consequences
- `web_shell.py` routing is clean, modular, and well under our 100-line target for both `do_GET` and `do_POST`.
- Users can launch any SiOS capability, app, saved moment, note, mode, or tab in one keypress while maintaining strict local-only privacy and zero eager background fetches.
