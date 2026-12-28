# ADR 0136: Automatic Pre-Change File Safety Net & One-Click "Undo Last Change"

- **Date:** 2026-12-28
- **Status:** Accepted

## Context
Upgrade 59 introduced local pre-change file snapshots (`src/sios/core/file_recovery.py`) and integrated them into the unified Rewind Hub timeline. However, users still benefited only when a tool explicitly opted into snapshotting, and there was no single top-level "Undo last change" control in the Breath shell topbar, Command Palette, or unified `sios undo` CLI.

## Decision
1. **Automatic Pre-Change File Safety Net (`snapshot_before_change`)**:
   - Added a fail-safe `snapshot_before_change()` helper in `src/sios/core/file_recovery.py` that wraps `snapshot_user_file()`, strictly skips `is_secret_path()` (e.g. `~/Documents/passwords.txt`, `.env`, keys), skips non-existent files, respects the 10 MiB per-file / 64 MiB total cap, and never raises.
   - Wired `snapshot_before_change()` automatically into SiOS's user-facing file-modifying tools:
     - `src/sios/tools.py` (`tool_write_file` overwrites)
     - `src/sios/core/folder_organizer.py` (`apply_organization`)
     - `src/sios/core/storage_cleaner.py` (`clean_items`)
     - `src/sios/core/batch_renamer.py` (`execute_batch_rename`)
     - `src/sios/core/duplicate_finder.py` (`execute_trash_duplicates`)
     - `src/sios/files/organizer.py` (`apply_folder_cleanup`, `deduplicate_to_trash`, `apply_batch_rename_by_date`)
2. **One-Click "Undo Last Change" Everywhere**:
   - Added `preview_undo_last()` and `apply_undo_last()` in `src/sios/core/rewind_hub.py` (and fixed `_dispatch_subsystem_undo` to pass `eid` cleanly for `file_snapshots`).
   - Added authenticated `GET /api/rewind/undo-last` (read-only plain-English preview + single-use 15-min `confirm_token`) and `POST /api/rewind/undo-last` (requires valid session auth + single-use `confirm_token`) via `src/sios/ui/rewind_welcome_api.py` and `src/sios/ui/web_shell.py`.
   - Upgraded `sios undo` in `src/sios/cli.py` with `--json`, `--preview`, `--apply`, and `--confirm <token>` while keeping imports strictly lazy (`import sios.cli` median ≤ 45 ms) and preserving backwards-compatible `sios undo` for legacy journal actions.
   - Added a strictly lazy **"Undo last change"** button in the Breath web shell topbar and Rewind & Focus tab (0 eager initial fetches, zero `innerHTML` with API data), indexed `"Undo last change"` at top priority in `command_palette.py` (`Ctrl+K`), and highlighted the 3 friend-ready starters (`"Undo or get a file back"`, `"Why is my PC slow?"`, `"Open an app or game"`) in `smart_home_hub.py`.

## Verification
- `tests/test_auto_snapshot_and_undo.py` (auto-snapshots, secret-path exclusion, file + OS undo, API auth & single-use tokens, `sios undo` CLI + import speed ≤ 45 ms, Command Palette & Today Hub starters, and headless Chrome UI check).
- Regenerated `src/sios/core/protected_manifest.json` (`verify_protected_core()` healthy=True, 0 mismatches).
- Full unit suite (`bash scripts/test.sh`), Go USB Maker (`go test ./...`), and full E2E suite (`bash tools/e2e/run.sh`).
