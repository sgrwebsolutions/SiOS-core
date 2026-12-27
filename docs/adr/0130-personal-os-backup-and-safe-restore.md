# ADR 0130: Plain-English Personal OS Backup & Safe Restore ("Take My SiOS With Me")

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
SiOS stores a user's personal knowledge, routines, saved work moments, notes, habits, and preferences locally in `SIOS_HOME`. Moving to a new PC or recovering before a major change should be a plain-English, zero-terminal, tamper-evident action that never leaks secrets or clipboard contents and can always be undone in one click.

## Decision
Add `src/sios/core/personal_backup.py` with:
1. **Strict Allowlist & Secret Hygiene**: packages ONLY the 10 allowlisted personal JSON stores inside `SIOS_HOME` (`quick_notes.json`, `personal_recipes.json`, `session_continuity.json`, `smart_home_hub.json`, `app_concierge.json`, `command_palette.json`, `local_ai_advisor.json`, `trust_center.json`, `human_habits.json`, `focus_shield.json`). Explicitly excludes `clipboard_vault.json`, auth tokens, secret keys, symlinks, and any path outside `SIOS_HOME`, and recursively scrubs common secret patterns before writing.
2. **SHA-256 Verified `0o600` Bundles**: writes atomic `0o600` bundles into `SIOS_HOME/backups/` (`0o700`, max 25 retained) with per-store `sha256` and canonical overall `bundle_sha256`. `verify_backup_bundle` rejects any tampered, truncated, disallowed-store, or path-traversal `bundle_id`.
3. **Preview-First Restore & One-Click Undo**: `preview_restore_backup` verifies integrity first and issues a single-use 15-minute `confirm_token`; `apply_restore_backup` validates the token, re-verifies integrity, saves a `0o600` pre-restore snapshot (`personal_backup_state.json`, up to 20 `undo_records`), and atomically restores stores; `undo_restore_backup` restores modified stores and removes newly created ones.
4. **Full SiOS Surface Integration**: registered as the 18th Rewind Hub subsystem (`rewind_hub.py`), 27th capability in `human_orchestrator.py`, indexed in `command_palette.py`, routed in `chat_router.py`, exposed via authenticated `/api/backups*` endpoints (`personal_backup_api.py` + `web_shell.py`), rendered in a lazy DOM-safe `#cc-personal-backup-card` in the existing Rewind & Focus tab (12 tabs unchanged, 0 eager fetches), and accessible via lazy CLI subcommands `sios backup` and `sios restore-backup`.

## Consequences
- Users can back up, verify, restore, and undo their personal SiOS state in plain English without risking secret exposure or irreversible overwrites.
