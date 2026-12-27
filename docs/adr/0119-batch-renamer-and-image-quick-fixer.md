# ADR 0119: Plain-English Safe Batch File Renamer & Everyday Photo Quick-Fixer

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
Everyday users frequently need to tidy messy filenames across a folder (without learning regular expressions) and inspect, resize, rotate, or compress photos before sharing them. Both workflows carry high risk of accidental data loss if a tool overwrites existing files or operates outside safe user folders.

## Decision
1. **Plain-English Safe Batch File Renamer (`src/sios/core/batch_renamer.py`):**
   - Strictly enforces the Audit 4 user-folder allowlist (`Desktop`, `Documents`, `Downloads`, `Pictures`, `Music`, `Videos`, and `SIOS_HOME`), refusing symlinks, `..` traversal, hidden/secret paths, and non-regular files, with a hard cap of 200 files per batch.
   - Provides five plain-English rules preserving original file extensions: `clean_names`, `find_replace`, `prefix`, `suffix`, and `number_sequence`.
   - Resolves collisions deterministically without ever overwriting existing files, requires a single-use `confirm_token`, executes via a swap-safe two-phase rename, and persists `0o600` undo history in `SIOS_HOME/rename_history.json` for one-click `undo_batch_rename`.
2. **Everyday Photo & Image Quick-Fixer (`src/sios/core/image_helper.py`):**
   - Enforces the same Audit 4 allowlist + 50 MiB file cap.
   - Includes a pure-Python header parser for PNG, JPEG, GIF, BMP, and WebP so inspection works 100% offline even without Pillow.
   - Supports `resize`, `rotate` (90/180/270 degrees), and `compress` (quality 20–95) via Pillow when installed, with a clear non-crashing fallback when absent.
   - Never overwrites originals: writes collision-safe copies (`-resized`, `-rotated`, `-small`), requires a single-use `confirm_token`, and records `0o600` undo history moving created copies to `SIOS_HOME/trash/img-<id>/`.
3. **API, Lazy UI, Lazy CLI, and Chat Router:**
   - Authenticated loopback endpoints under `/api/rename/*` and `/api/image/*` (`src/sios/ui/rename_image_api.py`, wired in `web_shell.py`).
   - Lazy cards (`#cc-rename-card`, `#cc-image-card`) inside the existing **Files** tab (12 tabs unchanged, 0 eager fetches on initial load, `createElement`/`textContent` only).
   - Lazy-imported CLI commands `sios rename` and `sios image` keeping CLI import time ≤ 80 ms, plus read-only/preview plain-English intents in `chat_router.py`.

## Verification
- Unit, API, CLI, chat-router, and headless Chrome UI tests in `tests/test_rename_and_image.py`.
- Audit 2–4 attack tests, full unit suite, Go USB-maker tests, E2E suite, and `verify_protected_core()` manifest check.
