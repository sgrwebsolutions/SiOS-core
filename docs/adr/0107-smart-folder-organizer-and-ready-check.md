# ADR 0107: Reversible Smart Folder Organizer & "Everything Is Ready — Open Now?" Pre-Flight Check

## Status
Accepted (Upgrade 33)

## Context
Everyday users frequently end up with cluttered `Downloads` or `Desktop` folders and want a safe, plain-English way to tidy them without risking lost files or overwrites. Likewise, before opening an unfamiliar app, game, or installer, users want a single plain-English answer to "Is this ready to run on my PC right now?" without silent installs or cryptic errors.

## Decision
1. **Reversible Smart Folder Organizer (`src/sios/core/folder_organizer.py`)**:
   - Enforces the Audit 4 6-folder allowlist (`Downloads`, `Desktop`, `Documents`, `Pictures`, `Music`, `Videos`), resolves symlinks via `os.path.realpath`, and refuses hidden files (`.` prefix), symlinks, secret paths, and `..` traversal.
   - `plan_organization(folder_name)` scans top-level regular files only, classifies them into 8 human-friendly subfolders (`Documents`, `Spreadsheets`, `Images`, `Videos`, `Audio`, `Archives`, `Installers`, `Other`), leaves existing subfolders untouched, and issues a short-lived single-use `confirm_token` bound to `(folder, move_plan_hash)`.
   - `apply_organization(confirm_token)` consumes the single-use token, performs collision-safe moves (appending ` (2)`, ` (3)`, never overwriting), and records a full reversible receipt in `SIOS_HOME/organize_history.json` (`0o600`, atomic writes).
   - `undo_organization(batch_id=None)` restores files to their exact original paths (never overwriting occupied destinations) and removes empty subfolders created by that batch. Zero `sudo`, zero silent deletions.

2. **"Everything Is Ready — Open Now?" Pre-Flight Readiness Check (`src/sios/core/ready_launcher.py`)**:
   - Combines real local checks: compatibility & runtime probe via `compat_runner.resolve_compat` + real `shutil.which` check, hardware tier & recommended power profile from `hardware_tuner.detect_hardware_tier`, and real free disk space via `shutil.disk_usage`.
   - Returns `ready=True` with `"Everything is ready — do you want to open <Target> now?"`, recommended power profile tip, and a single-use `confirm_token` (never auto-launching or executing arbitrary shell), or `ready=False` with a one-sentence explanation and safe next steps. Zero `sudo`, zero silent installs.

3. **Authenticated Local API, Lazy Breath UI, CLI & Chat Router**:
   - Wired behind `127.0.0.1` + `X-SiOS-Token` + `Host`/`Origin` validation: `POST /api/files/organize/preview`, `/api/files/organize/apply`, `/api/files/organize/undo`, and `POST /api/ready/check`.
   - Added a lazy-loaded "Tidy Folders & Ready-to-Run Check" card inside the existing **Rewind & Focus** tab (12 tabs unchanged, 0 eager fetches on initial page load, 100% `createElement`/`textContent` DOM safety, 0 external CDNs).
   - Added lazy CLI commands `sios organize <folder> [--apply] [--undo] [--json]` and `sios ready <target> [--json]` keeping CLI import time <= 80 ms.
   - Added plain-English chat router intents in `src/sios/core/chat_router.py` without breaking existing routes.

## Verification
- Comprehensive unit, security, HTTP, CLI, chat router, headless Chrome, Python 3.10 AST, function length, and protected-manifest tests in `tests/test_folder_organizer_and_ready.py`.
- Audit 2–4 attack suite, full Python unit suite, Go USB-maker tests, and full E2E suite verified sequentially.
- `src/sios/core/protected_manifest.json` regenerated and verified `healthy=True`.
