# ADR 0108: Plain-English Personal Habits & "Weeks Offline, Then Catch Up" Briefing

## Status
Accepted (Upgrade 34)

## Context
Everyday users want their PC to handle small recurring comforts and checkups — like turning on a warm screen in the evening or previewing a Downloads cleanup on Sunday — without ever touching `cron`, `systemd`, or shell scripts. Likewise, users who spend days or weeks offline (or in Local-Only mode) want a calm way to queue safe follow-ups and get a single plain-English Welcome-Back briefing without silent downloads, background installs, or noisy network popups.

## Decision
1. **Plain-English Personal Habits (`src/sios/core/human_habits.py`)**:
   - `parse_habit_request(text)` extracts a human cadence (`morning`, `evening`, `daily`, `weekly`, `on_demand`) and strictly maps to 6 allowlisted, safe, reversible or read-only SiOS actions:
     1. `apply_human_setting` (`human_settings.py`, reversible)
     2. `resume_workspace` (`smart_resume.py`, reversible)
     3. `set_power_profile` (`hardware_tuner.py`, reversible)
     4. `preview_storage_cleanup` (`storage_cleaner.py`, read-only preview)
     5. `preview_folder_organize` (`folder_organizer.py`, read-only preview)
     6. `run_health_check` (`live_explainer.py`, read-only summary)
   - Rejects shell metacharacters, arbitrary commands, destructive deletes, silent installs, or unknown actions cleanly.
   - Persists locally in `SIOS_HOME/human_habits.json` (`0o600`, atomic temp-file writes, zero `sudo`).
   - Supports `create_habit`, `list_habits`, `toggle_habit`, `run_habit_now`, and two-step single-use `confirm_token` deletion (`request_delete_habit` + `delete_habit`) bound to `habit_id`.

2. **"Weeks Offline, Then Catch Up" Queue & Briefing (`src/sios/core/offline_catchup.py`)**:
   - Strictly allowlists 4 safe local/reviewable catch-up kinds (`check_health`, `preview_cleanup`, `preview_organize`, `saved_reminder`) — never silently downloads URLs, runs shell commands, or installs packages.
   - Detects connectivity via read-only local `/sys/class/net` inspection (zero outbound network calls; supports `online_override` for deterministic tests).
   - Persists locally in `SIOS_HOME/offline_catchup.json` (`0o600`, atomic writes) and produces a calm plain-English `"Welcome Back — Catch-Up Briefing"` via `run_catchup_briefing()`, marking reviewed items completed while keeping history until `clear_completed_catchup()`.

3. **Authenticated Local API, Lazy Breath UI, CLI & Chat Router**:
   - Wired behind `127.0.0.1` + `X-SiOS-Token` + `Host`/`Origin` validation:
     - `GET /api/habits`, `POST /api/habits/create`, `/toggle`, `/run`, `/delete`
     - `GET /api/catchup`, `POST /api/catchup/queue`, `/run`, `/clear`
   - Added a lazy-loaded "Personal Habits & Offline Catch-Up" card inside the existing **Rewind & Focus** tab (12 tabs unchanged, 0 eager fetches on initial page load, 100% `createElement`/`textContent` DOM safety, 0 external CDNs).
   - Added lazy CLI commands `sios habit` and `sios catchup` keeping CLI import time <= 80 ms.
   - Added plain-English chat router intents in `src/sios/core/chat_router.py` without colliding with existing routes.

## Verification
- Comprehensive unit, security, HTTP, CLI, chat router, headless Chrome, Python 3.10 AST, function length, and protected-manifest tests in `tests/test_habits_and_catchup.py`.
- Audit 2–4 attack suite, full Python unit suite, Go USB-maker tests, and full E2E suite verified sequentially.
- `src/sios/core/protected_manifest.json` regenerated and verified `healthy=True`.
