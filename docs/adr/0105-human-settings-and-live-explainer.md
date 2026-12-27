# ADR 0105: Zero-Jargon Human Settings with One-Click Undo & Live PC Explainer

- **Status**: Accepted
- **Date**: 2026-12-27

## Context

Users should be able to adjust everyday comfort settings (text size, high contrast, warm screen, quiet mode, voice speed/mute, interface mode, power profile) in plain English without hunting through nested settings menus — and undo any change in a single click. They also need a friendly, jargon-free answer to "What is my PC doing right now?" based on real local telemetry, without exposing command-line secrets or running privileged commands.

## Decision

1. **Human Settings & One-Click Undo (`src/sios/core/human_settings.py`)**:
   - Exposes 8 plain-English comfort settings: `text_size`, `high_contrast`, `warm_screen`, `quiet_mode`, `voice_muted`, `voice_speed`, `interface_mode` (wired directly to `workspace_mode.py`), and `power_profile` (wired directly to `hardware_tuner.py`).
   - Persists local settings in `SIOS_HOME/human_settings.json` (`0o600`) and maintains a bounded undo stack in `SIOS_HOME/human_settings_history.json` (`0o600`).
   - Provides deterministic plain-English parsing (`parse_human_setting_request`), `get_human_settings`, `apply_human_setting`, `undo_last_setting`, and `reset_display_defaults`.
   - Zero `sudo`, zero arbitrary command execution, zero fabricated state.

2. **Plain-English Live PC Explainer (`src/sios/core/live_explainer.py`)**:
   - Reads real, read-only local telemetry (`/proc/loadavg`, `/proc/meminfo`, `/proc/<pid>/comm` + `/proc/<pid>/status`, `shutil.disk_usage`, `/sys/class/power_supply`, `/sys/class/net`, active interface mode, active power profile) with graceful degradation in headless/container hosts.
   - Never reads `/proc/<pid>/cmdline`; sanitizes process names strictly to executable basenames so command-line tokens or secrets can never leak.
   - Honestly omits battery status when no battery is present.

3. **Authenticated API, Breath UI, Lazy CLI & Chat Intents**:
   - Local-only authenticated endpoints (`GET /api/settings/human`, `POST /api/settings/human/apply`, `POST /api/settings/human/undo`, `GET /api/explain/now`) behind `127.0.0.1`, `X-SiOS-Token`, and `Host`/`Origin` validation.
   - Lazy-loaded "Quick Switches & Right Now" card inside the existing Health & Activity Control Center tab (zero new tabs, zero eager fetches on initial page load, 100% `createElement`/`textContent` DOM safety). Applying `text_size`, `high_contrast`, or `warm_screen` updates CSS attributes on `document.documentElement`, and Undo reverts them cleanly.
   - Lazy-imported CLI commands `sios quickset` and `sios explain` preserving CLI import latency ≤ 80 ms.
   - Plain-English chat router intents in `src/sios/core/chat_router.py` without colliding with existing intents.

## Consequences

- Everyday comfort changes and live system explanations work in plain English across Chat, Breath UI, and CLI with instant one-click Undo and zero technical jargon.
- No privileged commands, no network calls, and no command-line argument leakage.
