# ADR 0145: Goal-to-Ready App & Game Concierge (Upgrade 69)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
Users should be able to ask for any app, game, or plain-English task ("edit a video", "Cyberpunk 2077", "VLC", "make music", "open a PDF") and receive calm, hardware-honest guidance without cryptic package names or silent slowdowns on Weak PCs. At the same time, SiOS must never pre-install game stores (Steam, Lutris, Heroic) — stores and compatibility layers are planned strictly on demand when a user asks for a Windows game or app — and every flow must end in a calm ready-to-open handoff (`"Everything is ready — do you want to open <App> now?"`).

## Decision
1. **Core engine (`src/sios/core/app_goal_concierge.py`):**
   - Local-only persistence in `SIOS_HOME/app_goals.json` (`0o600` permissions, atomic tempfile + `os.replace`, bounded to max 25 saved goals and max 20 undo records).
   - Hard `sios.security.guard.is_secret_path()` blocking and secret-token scrubbing before storing anything (`blocked=True, reason="secret_path_blocked"`).
   - Curated + dynamic catalog recognizing both direct app/game names and plain-English task goals.
   - Live hardware honesty via `run_hardware_preflight()` / `shutil.disk_usage()` (with optional `tier_override` and `free_gb_override`): flags heavy apps or low-disk targets as `hardware_fit="heavy_for_this_pc"` with a calm explanation and a lightweight alternative.
   - Already-installed native binary detection via `shutil.which()` producing `status="ready"` and `handoff_prompt="Everything is ready — do you want to open <App> now?"`.
   - 3-tier transparent preview-only route (`preview_only=True`): native Linux / Flatpak first, on-demand compatibility/store second (explicitly noting game stores are never pre-installed), and a lightweight alternative + manual option so the user is never trapped.
2. **Integrations:**
   - Register `app_goal_concierge` as the **25th** Rewind Hub subsystem (`src/sios/core/rewind_hub.py`) with two-step confirm undo.
   - Register `app_goals.json` as the **15th** allowlisted Personal Backup store (`src/sios/core/personal_backup.py`).
   - Wire NLU (`src/sios/core/nlu_intent.py`), `chat_router.py`, Command Palette (`"Ask for an app or game"`), `human_orchestrator.py`, lazy CLI (`sios want <request...> | list | dismiss <id> [--json]`), authenticated Web API (`GET /api/apps/goals`, `POST /api/apps/goal-plan`, `POST /api/apps/goals/dismiss`), and lazy pure-DOM Breath UI card `#cc-app-goal-concierge-card` inside Local Apps (0 eager fetches on initial load, 12 tabs unchanged, WCAG AA `:focus-visible`, `weak_pc_still` safe).

## Consequences
- Weak hardware is protected with honest guidance and smooth alternatives rather than silent lag.
- Game stores remain strictly on-demand and never pre-installed.
- Protected core manifest regenerated and verified healthy.
