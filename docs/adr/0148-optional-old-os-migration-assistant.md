# ADR 0148 — Optional Old-OS Import & Calm First-Boot Migration Assistant

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
Users moving to SiOS from Windows, macOS, Linux, or an external drive may want to bring their personal files (Documents, Pictures, Music, Videos, Desktop, Downloads, Bookmarks) along — or they may want to start completely fresh with zero friction. Migration must never feel mandatory, must never touch the source OS, and must never sweep up credentials, SSH keys, or browser cookies.

## Decision
1. **Dedicated local-only engine (`src/sios/core/old_os_migration.py`):**
   - Persists strictly in `SIOS_HOME/old_os_migration.json` with `0o600` permissions, atomic tempfile + `os.replace`, bounded to max 20 plans, 20 imports, and 20 undo records.
   - **Always optional & skippable:** `skip_migration()` marks import skipped in one click and never nags.
   - **Strictly read-only on source OS & zero sudo:** `detect_old_os_sources()` scans standard safe mount directories (`/media`, `/mnt`, `/run/media`) plus optional `extra_roots`, classifying Windows, macOS, Linux, or External Drive.
   - **Hard secret, browser-credential, and symlink exclusion:** `_is_excluded_migration_file()` rejects symlinks (and parent symlinks / root traversal), calls `sios.security.guard.is_secret_path()`, and blocks browser credential/cookie databases (`Login Data`, `Cookies`, `key4.db`, `logins.json`, `Web Data`, `Local State`, `*.keychain*`, `*.kdbx`, `*.pem`, `*.key`, `.env*`, `*password*`, `*secret*`, `id_rsa*`, `id_ed25519*`).
   - **Preview-first & fail-closed:** `plan_optional_import()` returns a plain-English preview plan with per-category counts, `excluded_secret_count`, free disk check, and rollback note without copying anything. `execute_safe_import(plan_id, confirm=False)` refuses unless `confirm=True`, re-checks exclusions at copy time, uses collision-safe naming (`name (2).ext`), and records exact copied destination paths for 1-click undo (`undo_old_os_migration_action()`).
2. **Ecosystem & UI Integration:**
   - Registered `old_os_migration` as the **27th** Rewind Hub subsystem and `old_os_migration.json` as the **17th** Personal Backup allowlisted store.
   - Wired NLU, `chat_router`, Command Palette, `human_orchestrator`, lazy CLI (`sios migrate [status|scan|plan <path>|skip] [--json]`), authenticated Web API (`GET /api/migration/status`, `POST /api/migration/plan`, `POST /api/migration/skip`), and lazy pure-DOM Breath UI card (`#cc-old-os-migration-card` inside Backup & Phone; 0 eager fetches, 12 tabs unchanged).

## Consequences
- Users can start fresh in one click or safely preview & copy only non-secret personal files with full 1-click rollback.
- Existing source OS drives remain strictly untouched, and browser passwords/cookies/keys are never copied.
