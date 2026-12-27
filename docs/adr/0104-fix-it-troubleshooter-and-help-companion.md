# ADR 0104: Plain-English "Fix It For Me" Troubleshooter & Manual-Mode Help Companion

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
SiOS aims to eliminate everyday PC complexity whether the user is talking to SiOS directly or working hands-on in Manual/Hybrid mode. Users should be able to say *"my wifi isn't working"*, *"no sound"*, *"my pc is slow"*, *"disk is full"*, or *"app won't open"* and get honest, real local diagnostics with safe, reversible one-click fixes — and when they get stuck in Manual/Hybrid mode, SiOS should gently ask *"Do you want some help?"* without ever being intrusive or recording private data.

## Decision
1. **Plain-English Troubleshooter (`src/sios/core/troubleshooter.py`)**:
   - Classifies everyday PC issues into `network`, `audio`, `performance`, `storage`, `app_compat`, or `general`.
   - Executes only real, read-only, non-privileged local probes (`/sys/class/net`, `ip`, `nmcli`, `wpctl`/`pactl`/`amixer`, `/proc/loadavg`, `/proc/meminfo`, `ps`, `shutil.disk_usage`, plus existing `hardware_tuner`, `storage_cleaner`, `compat_runner`, and `drop_advisor`). Gracefully reports when a probe tool or daemon is absent (e.g., headless containers) without fabricating results.
   - Enforces a strict allowlist of reversible user-level fix actions (`set_tune_profile`, `clean_safe_cache`, `unmute_audio`, `open_wifi_picker`, `create_task_plan`) gated by a short-lived, single-use `confirm_token` bound to `(action_id, params)`. Zero `sudo`, zero arbitrary shell execution, zero silent installs, zero destructive deletes.

2. **Manual-Mode "Need Help?" Companion (`src/sios/core/help_companion.py`)**:
   - Stores a bounded ring buffer (40 entries max, `0o600`) of privacy-sanitized friction events (`open_failed`, `command_error`, `repeated_search`, `mode_thrash`, `user_stuck`) in `SIOS_HOME/companion_signals.json`. Redacts secret-like tokens and strips absolute paths; never stores file contents.
   - Triggers a gentle two-step offer when `>= 2` related friction events occur within 10 minutes or on an explicit `user_stuck` signal:
     - Step 1: `"Do you want some help?"`
     - Step 2: `"It looks like you were trying to <inferred goal> — is that what you wanted to do?"`
   - Supports `dismiss`, `accept` (with single-use `confirm_token` handing off to `troubleshooter`, `compat_runner`, `storage_cleaner`, or `task_planner`), `toggle` (pause/resume), and `clear`.

3. **Authenticated Local API, Breath UI, CLI & Chat Intents**:
   - Wired `/api/troubleshoot/diagnose`, `/api/troubleshoot/apply`, `/api/companion/status`, `/api/companion/signal`, and `/api/companion/respond` under `127.0.0.1` with `X-SiOS-Token` + `Host`/`Origin` validation.
   - Added a lazy-loaded **Fix It For Me & Help Companion** card inside the existing **Health & Activity** Control Center tab (zero new top-level tabs, zero eager fetches on page load, 100% `createElement` + `textContent` DOM safety) plus an on-demand `Need help?` button in the Hybrid floating bar.
   - Added lazy-imported CLI `sios fix [query] [--scan] [--json]` keeping CLI import time well under 80 ms, and read-only offline chat intents.

## Verification
- Unit, HTTP, CLI, and headless Chrome tests in `tests/test_troubleshooter_and_companion.py`.
- Audit 2–4 attack suite, full Python unit suite, Go USB-maker tests, and full E2E suite verified sequentially.
- `src/sios/core/protected_manifest.json` regenerated and verified `healthy=True`.
