# ADR 0106: "Pick Up Where I Left Off" Smart Workspaces & Everyday File Finder

## Status
Accepted (2026-12-27)

## Context
Everyday users should never have to remember settings menus, shell `find` flags, or deep directory trees just to return to what they were doing or locate a file they downloaded yesterday. SiOS already provides a 3-mode shell (`Talk` / `Hybrid` / `Manual`), adaptive hardware power profiles (`eco` / `balanced` / `full`), zero-jargon comfort settings (`human_settings.py`), and safe dry-run file action suggestions (`drop_advisor.py`), all guarded by Audit 4's strict user-folder allowlist.

## Decision
1. **Smart Workspaces (`src/sios/core/smart_resume.py`)**:
   - Snapshots real live state from `workspace_mode.py`, `hardware_tuner.py`, and `human_settings.py`, plus an optional working folder strictly validated against the Audit 4 allowlist (`Documents`, `Downloads`, `Pictures`, `Music`, `Videos`, `Desktop`; symlink-safe via `os.path.realpath`, refusing hidden/secret paths) and a short sanitized plain-English note.
   - Persists 100% locally in `SIOS_HOME/workspaces.json` (`0o600`) using atomic temp-file writes with zero `sudo` and zero cloud dependencies.
   - `resume_workspace(name=None)` captures the current state into `undo_state` before applying the target workspace atomically, and `undo_workspace_switch()` reverts atomically in one click.
   - Deleting a workspace requires a two-step, single-use `confirm_token` bound to the workspace name (`request_delete_workspace` -> `delete_workspace`).

2. **Natural-Language Everyday File Finder (`src/sios/core/human_finder.py`)**:
   - Deterministic plain-English query parser (`parse_file_query`) extracting file category, time window (`today`, `yesterday`, `this_week`, `this_month`), folder hint, sort order (`recent` or `largest`), and clean keyword tokens.
   - Strictly bounded read-only walk inside the 6 Audit 4 allowlisted user folders only, resolving symlinks with `os.path.realpath` and refusing any path that escapes the allowlist or contains hidden segments (`.` prefix) or secret paths.
   - Enriches top matches with human-friendly size, relative modified time, folder label, and a safe dry-run next step from `drop_advisor.suggest_file_actions`.

3. **Authenticated Local API, Lazy Breath UI, CLI & Chat Router**:
   - Wired behind `127.0.0.1` + `X-SiOS-Token` + `Host`/`Origin` validation: `GET /api/workspaces` (backward-compatible), `POST /api/workspaces/save`, `POST /api/workspaces/resume`, `POST /api/workspaces/undo`, `POST /api/workspaces/delete`, and `POST /api/files/find`.
   - Added a lazy-loaded "Workspaces & Everyday File Finder" card inside the existing **Rewind & Focus** tab (keeping 12 top-level tabs, 0 eager fetches on initial page load, 100% `createElement`/`textContent` DOM safety, 0 external CDNs).
   - Extended `sios resume` (preserving full backward compatibility with session recorder subactions) and added `sios find` with lazy imports keeping CLI import time <= 80 ms.
   - Added plain-English chat router intents in `src/sios/core/chat_router.py` without breaking any existing routes.

## Verification
- Comprehensive unit, HTTP, CLI, chat router, headless Chrome, Python 3.10 AST, function length, and protected-manifest tests in `tests/test_smart_resume_and_finder.py`.
- Audit 2–4 attack suite, full Python unit suite, Go USB-maker tests, and full E2E suite verified sequentially.
- `src/sios/core/protected_manifest.json` regenerated and verified `healthy=True`.
