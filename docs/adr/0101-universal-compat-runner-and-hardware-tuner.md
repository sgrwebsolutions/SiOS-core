# ADR 0101: Universal App/Format Compatibility Resolver & Adaptive Hardware Tuner

## Status
Accepted (2026-12-27)

## Context
SiOS aims to run everything on every PC with zero technical complexity: older or low-RAM machines should never stutter, while strong machines should run at full speed without friction. Users also should not have to decode file extensions (`.exe`, `.dmg`, `.AppImage`, `.deb`, `.flatpak`) or wonder whether their PC can handle an app or game.

## Decision
1. **Universal App & Format Compatibility Resolver (`src/sios/core/compat_runner.py`):**
   - Inspects real local runtimes via `shutil.which` (no fake claims) and the machine's real hardware tier (`Weak` / `Mid` / `Strong`).
   - Returns a plain-English `CompatAdvice` dry-run plan with strategy, missing runtimes, hardware fit (`great` / `ok` / `heavy_for_this_pc`), alternatives, and dry-run steps.
   - Strictly dry-run: never installs packages, never pre-installs game stores, never runs shell commands, and validates any file path through `sios.security.guard` (Audit 4 allowlist + secret-path/hidden-folder protection).
2. **Adaptive Hardware & Live Performance Tuner (`src/sios/core/hardware_tuner.py`):**
   - Persists `eco`, `balanced`, or `full` atomically in `SIOS_HOME/perf_tune.json`, auto-picking the default from hardware tier (`Weak` -> `eco`, `Mid` -> `balanced`, `Strong` -> `full`).
   - Maps each profile to concrete runtime limits (`max_background_workers`, `index_interval_sec`, `animations_enabled`, `preferred_model_tier`) with plain-English explanations instead of technical sliders.
3. **Breath Shell API & Compact Lazy Card (`src/sios/ui/compat_api.py`, `web_shell.py`, `index.html`, `control_center.js`):**
   - Adds `GET /api/compat/profile`, `POST /api/compat/profile`, and `POST /api/compat/check` under existing `X-SiOS-Token`, Host/Origin, and `127.0.0.1` checks.
   - Adds a compact lazy-loaded "Run Anything & PC Tuning" section inside the existing `Games & Devices` tab (13 Control Center tabs unchanged, 0 eager fetches, 0 `innerHTML` with API data).
4. **CLI & Offline Chat Router:**
   - Adds lazy `sios run-check "<app or file>" [--json]` and `sios tune [eco|balanced|full] [--json]`.
   - Adds offline chat intents for eco/balanced/full power switching, "what can this pc run", and "can my pc run <app>" without breaking existing routes.

## Consequences
- Users get honest, jargon-free compatibility advice tailored to their exact PC and one-click `Eco / Balanced / Full Power` tuning.
- Audit 1–4 security boundaries, Python 3.10 AST compatibility, and CLI startup speed budgets remain intact.
