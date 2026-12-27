# ADR 0100: Plain-English Multi-Step Task Planner, Friendly Open-Anything Recovery & One-Click Undo

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
SiOS aims to let anyone talk to their PC like a human with minimal technical complexity, while keeping every action transparent, safe, and reversible. Users often ask for multi-step goals ("organize Downloads and find large files", "set up focus mode", "prepare a workspace for ProjectAlpha") or try to open unfamiliar file formats ("open setup.exe", "open archive.dmg", "run app.AppImage", "play video.mkv"). Running actions blindly or showing cryptic tracebacks violates user trust.

## Decision
1. **Plain-English Task Planner (`src/sios/core/task_planner.py`):**
   - Converts everyday requests into structured, jargon-free `TaskPlan` previews before touching disk or settings.
   - Enforces `sios.security.guard` on every path: hard-blocks secret/credential paths (`.ssh`, `.env`, `.gnupg`, `.aws`, etc.) and refuses to move or copy hidden/system folders like `~/.config`, restricting automatic file organization strictly to `Documents`, `Downloads`, `Pictures`, `Music`, `Videos`, and `Desktop`.
   - Provides friendly "Open Anything" guidance via `sios.opener.detect` with zero raw tracebacks and zero silent package installs.
   - Persists linked undo checkpoints atomically in `SIOS_HOME/plans_history.json` via `write_atomic_json` so `undo_plan` / `undo_last_plan` reverses moved files, created folders, interface mode, focus pause state, and workspace presets in one click.
2. **Breath Evolved API & Inline Step Card (`src/sios/ui/task_planner_api.py`, `web_shell.py`, `index.html`, `control_center.js`):**
   - Adds `POST /api/plan/preview`, `POST /api/plan/execute`, `POST /api/plan/undo`, and `GET /api/plan/recent?limit=10` under existing `X-SiOS-Token`, Host/Origin, and `127.0.0.1` checks.
   - Mutating plan execution and undo require single-use, action-bound `WebConfirmationStore` tokens; read-only plans run directly.
   - Renders a pure-DOM inline Step Card directly in the Breath chat stream (zero `innerHTML` with API data, 13 Control Center tabs unchanged, zero eager fetches on load).
3. **CLI & Offline Chat Router:**
   - Adds lazy `sios plan "<request>" [--execute] [--dry-run] [--undo [plan_id]] [--json]` in `src/sios/cli.py`.
   - Adds offline intents in `src/sios/core/chat_router.py` while preserving all existing router and passthrough contracts.

## Consequences
- Users see plain-English steps before anything changes, confirm once for mutating plans, and undo the entire plan in one click.
- Audit 1–4 security boundaries, Python 3.10 compatibility, and CLI import speed budgets remain intact.
