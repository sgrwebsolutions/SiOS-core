# ADR 0117: Everyday Notes & Reminders and Smart Duplicate File Finder with Reversible Cleanup

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Everyday desktop users frequently need two practical, low-friction capabilities that work 100% offline with zero technical complexity:
1. **Everyday Notes & Reminders** — a fast, private scratchpad for quick notes and lightweight reminders with tagging, pinning, completion tracking, search, and accidental-delete recovery.
2. **Smart Duplicate File Finder with Reversible Cleanup** — a safe way to find exact duplicate files across standard user folders and reclaim disk space without ever risking the last remaining copy of a file or permanently deleting anything.

## Decision
1. **`src/sios/core/quick_notes.py`**:
   - 100%-local storage under `SIOS_HOME/quick_notes.json` with atomic `0o600` writes (max 500 active notes, max 4000 characters per note).
   - Provides `add_note()`, `list_notes()` (pinned first, newest first, with `open_count`, `done_count`, `pinned_count`, `deleted_count`), `toggle_note_done()`, `toggle_note_pin()`, `delete_note()` (soft-delete into a reversible 50-item `deleted` buffer), and `undo_delete_note()`.
2. **`src/sios/core/duplicate_finder.py`**:
   - Strictly enforces the Audit 4 user-folder allowlist (`~/Desktop`, `~/Documents`, `~/Downloads`, `~/Pictures`, `~/Music`, `~/Videos`, and `SIOS_HOME`), refusing symlinks, `..` traversal, hidden/secret paths, non-regular files, and internal trash paths.
   - Caps scan count (`max_files=2000`) and single-file hash size (`<= 256 MiB`) for snappy performance on low-spec PCs.
   - Two-phase detection: group regular non-empty files by exact byte size, then compute streamed 64 KiB chunk SHA-256 hashes only for same-size candidates.
   - **Last-copy protection & reversible cleanup**: `preview_trash_duplicates()` verifies via SHA-256 that at least one identical copy outside the selected paths remains untouched before issuing a single-use `confirm_token`; `execute_trash_duplicates()` re-verifies hashes and survivors and moves files via `shutil.move` into `SIOS_HOME/trash/dupes-<batch_id>/` with a `0o600` undo manifest in `SIOS_HOME/duplicate_trash_history.json`; `undo_trash_duplicates()` restores files collision-safely.
3. **API, Breath UI, CLI, and Chat Router**:
   - Authenticated local endpoints in `src/sios/ui/notes_dupes_api.py` wired into `src/sios/ui/web_shell.py` behind loopback + `X-SiOS-Token`.
   - Lazy Breath UI cards added inside existing **Rewind & Focus** (Everyday Notes & Reminders) and **Files** (Smart Duplicate File Finder) tabs — 12 top-level tabs unchanged, 0 eager fetches on initial page load, strictly `createElement`/`textContent`.
   - Lazy-imported CLI subcommands `sios note [list|add|done|delete|undo]` and `sios dupes [scan|preview|trash|undo]` (`--json` supported, CLI import time kept <= 80 ms).
   - Read-only plain-English intents added to `src/sios/core/chat_router.py`.

## Consequences
- Users can capture notes and clean up duplicate files locally in plain English or through the Breath UI with zero risk of losing their last copy or accidentally wiping notes.
- Protected core manifest (`src/sios/core/protected_manifest.json`) is regenerated to cover the new core and UI modules.
