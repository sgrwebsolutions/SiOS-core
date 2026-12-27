# ADR 0124: Unified "Pick Up Where I Left Off" Session Continuity Engine (Upgrade 50)

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Users frequently switch between tasks, modes (Talk / Hybrid / Manual), Focus Shield profiles, workspaces, and pinned apps. While SiOS already has Smart Workspaces and a legacy session recorder, users benefit from a unified, privacy-safe local **Session Continuity Engine** that captures real local SiOS state as a single plain-English "work moment" and restores it safely with preview-first confirmation and full Rewind Hub undo.

## Decision
1. **Privacy-First Local Engine (`src/sios/core/session_continuity.py`):**
   - Stores moments, undo history, and short-lived confirmation tokens under `SIOS_HOME/session_continuity.json` using atomic `0o600` writes (capped at 30 moments, 20 undo records, and 20 pending tokens).
   - Automatically scrubs common secret patterns (`ghp_`, `github_pat_`, `sk-`, `AKIA...`, `Bearer ...`, `password=`, `token=`, private key headers) and rejects sensitive paths (`/etc`, `.ssh`, `.env`, etc.) before persisting. Never reads raw clipboard contents.
   - Provides `capture_moment`, `list_moments`, `get_resume_brief`, two-step `preview_restore` (15-minute single-use `confirm_token`) + `apply_restore` (snapshots pre-restore state into an undo log), `undo_restore`, and `delete_moment`.
2. **15th Rewind Hub Subsystem (`src/sios/core/rewind_hub.py`):**
   - Wires `session_continuity` into `list_rewind_timeline` and `_dispatch_subsystem_undo` so any session restore can be reviewed and undone from the unified Rewind Anything hub.
3. **Authenticated API & Lazy Breath UI:**
   - Adds `GET /api/continuity`, `POST /api/continuity/capture`, `POST /api/continuity/preview-restore`, `POST /api/continuity/apply-restore`, and `POST /api/continuity/undo` behind loopback + `X-SiOS-Token` auth (`src/sios/ui/session_continuity_api.py` + `web_shell.py`).
   - Adds a lazy DOM-only `#cc-continuity-card` inside the existing **Rewind & Focus** tab (12 top-level tabs unchanged, 0 eager fetches on initial load, 0 `innerHTML` with API data).
4. **CLI, Chat Router & 21st Orchestrator Capability:**
   - Adds lazy `sios continuity` (status/list/capture) and enhances bare `sios resume --json` with the unified resume brief + restore preview while preserving all existing Smart Workspace and legacy session flags.
   - Wires `_route_session_continuity` in `chat_router.py` and registers `session_continuity` as the 21st capability in `human_orchestrator.py` for compound requests.

## Consequences
- Users can capture and resume work moments in one plain-English ask with zero secret leakage, preview-first safety, and 1-click undo via Session Continuity or Rewind Hub.
- CLI import latency stays well below 80 ms and the 12-tab Breath Control Center layout stays clean and lazy.
