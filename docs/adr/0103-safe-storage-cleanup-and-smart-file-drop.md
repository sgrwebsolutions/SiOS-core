# ADR 0103: Safe Storage Cleanup Assistant & "Drop Anything" Smart File Action Advisor

## Status
Accepted

## Context
Everyday PC users frequently hit low disk space or download unfamiliar files (`.pdf`, `.zip`, `.exe`, `.AppImage`, media) without knowing what is safe to remove or what to do next. Traditional disk cleaners permanently delete files or expose technical jargon, while file managers leave users guessing.

## Decision
1. **Plain-English Safe Storage Cleanup (`src/sios/core/storage_cleaner.py`):**
   - Scans disk usage (`shutil.disk_usage`) and safe cleanup candidates strictly inside allowlisted user folders (`Documents`, `Downloads`, `Pictures`, `Music`, `Videos`, `Desktop`) validated through `sios.security.guard`, plus explicit non-secret cache roots (`SIOS_HOME/cache` and `~/.cache/thumbnails`).
   - Refuses all hidden files/folders, symlinks, and secret/credential paths (`is_secret_path` + `check_user_file_access`).
   - Never permanently `unlink`s user files: `clean_items()` stages files into `SIOS_HOME/trash/<batch_id>/` with an atomic `manifest.json`, and `undo_cleanup()` restores them to their exact original paths while refusing to overwrite any newer file.
2. **"Drop Anything" Smart File Action Advisor (`src/sios/core/drop_advisor.py`):**
   - Validates file paths strictly through `sios.security.guard` (returning HTTP 403 on secret/hidden/disallowed paths) and returns 2–4 plain-English dry-run action suggestions backed by `sios.core.compat_runner.check_compatibility`.
3. **Breath Shell API, Compact Lazy UI, CLI & Offline Chat:**
   - Adds `GET /api/storage/scan`, `POST /api/storage/clean`, `POST /api/storage/undo` (both two-step `WebConfirmationStore` gated), and `POST /api/files/suggest-actions` in `src/sios/ui/storage_drop_api.py`, wired into `web_shell.py`.
   - Adds a compact, lazy-loaded **"Safe Space Cleanup & Smart File Actions"** card inside the existing `Files` tab (0 new tabs, 0 eager fetches on load, 0 `innerHTML` with API data).
   - Adds lazy CLI `sios cleanup scan|clean|undo [--json]` and read-only offline chat intents (`"why is my disk full"`, `"free up space"`, `"check disk space"`, `"undo cleanup"`).

## Consequences
- Users can free disk space and understand unfamiliar files in plain English with full one-click reversibility.
- All Audit 1–4 security invariants (allowlist-first file access, secret/symlink blocking, two-step web confirmations, `127.0.0.1` + `X-SiOS-Token` auth, protected-core SHA-256 manifest) remain strictly enforced.
