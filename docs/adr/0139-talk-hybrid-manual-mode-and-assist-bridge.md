# ADR 0139: Seamless Talk / Hybrid / Manual Mode Switcher & Calm Struggle-Assist Engine

- **Date:** 2026-12-28
- **Status:** Accepted

## Context
SiOS's core interaction vision gives everyone effortless, reversible control over how much AI help is present at any moment:
- **Talk mode**: Central Breath bar comes first; desktop tucked away so you can talk to your PC like a human.
- **Hybrid mode**: Normal desktop plus a calm Breath helper that notices friction and gently asks *"Need a hand? Is this what you wanted to do?"* with a preview-first plan.
- **Manual mode**: Pure classic desktop where SiOS stays completely silent and out of the way until called.

## Decision
1. **Unified Mode Bridge & Struggle-Assist Engine (`src/sios/core/mode_bridge.py`)**:
   - Persists mode state, dismissed assist hint codes, and a bounded 20-entry undo history in `SIOS_HOME/mode_bridge.json` with atomic `0o600` writes and secret scrubbing.
   - Provides `get_mode_state()`, `switch_mode(target_mode, reason="")`, `undo_last_mode_switch()`, `dismiss_assist_hint(code)`, `reset_dismissed_hints()`, and `evaluate_struggle_assist(signals=None)`.
   - `evaluate_struggle_assist()` is 100% offline and zero-telemetry:
     - Strictly quiet in Manual mode (`reason: "manual_mode_quiet"`) and when Focus Shield is active (`reason: "focus_shield_active"`).
     - Reads recent local friction signals from `human_errors.get_recent_friendly_errors()` and optional explicit local signals (`missing_app`, `file_not_found`, `exe_or_dmg_click`, `slow_pc`, `permission_blocked`, `offline_error`).
     - Never nags once a hint code is dismissed and always returns `preview_only: True` (never auto-executes).
   - Registered `mode_bridge.json` in `src/sios/core/personal_backup.py` (12th allowlisted personal store) and `mode_bridge` in `src/sios/core/rewind_hub.py` (22nd reversible subsystem).
2. **Surface Wiring (Lazy & Authenticated)**:
   - **CLI (`src/sios/cli.py`)**: Extended lazy `sios mode` with `status`, `talk`, `hybrid`, `manual`, and `assist` (plus `--json`) while preserving `local`/`connected` compatibility and keeping `import sios.cli` median <= 45 ms.
   - **Web API (`src/sios/ui/web_shell.py`)**: Added session-authenticated `GET /api/mode/state`, `POST /api/mode/switch`, `GET /api/mode/assist`, and `POST /api/mode/assist/dismiss` (401/403 unauthenticated; unauthenticated `GET /` leaks no token).
   - **Breath UI (`src/sios/ui/web/index.html`, `control_center.js`)**: Wired the topbar segmented Talk · Hybrid · Manual pill to `POST /api/mode/switch` with calm status text (`#mode-bridge-status`), 0 eager fetches on initial page load, zero `innerHTML` with API data, and 12 Control Center tabs unchanged.
   - **NLU, Chat Router, Human Orchestrator & Command Palette**: Wired natural speech (`"I wanna use the pc manually"`, `"switch to manual mode"`, `"switch to hybrid mode"`, `"back to talk mode"`, `"leave me alone for now"`, `"do you see what I'm stuck on"`) and indexed mode switching in `command_palette.py`.

## Verification
- `tests/test_mode_bridge.py` covering `0o600` persistence, mode switching, 22nd Rewind Hub undo, 12th Personal Backup store, struggle-assist detection from `friendly_errors.json` and explicit signals, Manual/Focus-Shield silence, non-nagging dismissal, authenticated Web API, CLI smoke + import speed <= 45 ms, NLU/chat/orchestrator/palette routing, AST/hygiene, protected manifest, and headless Chrome verification.
- Regenerated `src/sios/core/protected_manifest.json` (`verify_protected_core()` `healthy=True`, 0 mismatches/missing).
- Sequential verification: targeted tests, full unit suite (`bash scripts/test.sh`), Go USB Maker (`go test ./...`), and full E2E suite (`bash tools/e2e/run.sh`).
