# ADR 0114: Unified Plain-English OS Checkup

- **Status**: Accepted
- **Date**: 2026-12-27

## Context
Everyday PC users want one calm, plain-English answer to "How is my PC doing?" without opening four separate diagnostics screens or deciphering raw system counters. SiOS already exposes real, read-only signals for protected core integrity, privacy proof receipts, live hardware/speed feel, and everyday workspace readiness, but users had to inspect each pillar separately.

## Decision
1. **Unified Plain-English OS Checkup Engine (`src/sios/core/os_checkup.py`)**:
   - Strictly read-only (`read_only=True`), zero `sudo`, zero fabricated metrics.
   - Aggregates real signals across four pillars:
     1. **Core Integrity**: `verify_protected_core()` SHA-256 manifest verification.
     2. **Privacy Posture**: `generate_privacy_receipt()` (0 telemetry bytes, loopback-only web shell, `0o600` local stores).
     3. **Speed & Hardware**: `explain_pc_now()` + `get_tuning_profile()` (CPU feel, memory feel, disk headroom, active power profile).
     4. **Everyday Readiness**: interface mode, saved workspaces, active habits, pending offline catch-up queue, reversible rewind depth, and connected devices summary.
   - Produces a clear overall grade (`all_good` / `needs_attention`), plain-English headline, per-pillar `PASS`/`WARN` summaries, and up to 3 actionable plain-English recommendations.
2. **Authenticated Local API (`src/sios/ui/checkup_api.py` + `src/sios/ui/web_shell.py`)**:
   - Added `GET /api/checkup` behind standard loopback origin/host and session-token enforcement.
3. **Lazy Breath UI Card (`src/sios/ui/web/index.html` + `control_center.js`)**:
   - Added a **Unified OS Checkup** card inside the existing **Health & Activity** tab (12 Control Center tabs unchanged, 0 eager `/api/checkup` fetches on initial page load).
   - Renders grade pill, headline, 4 pillars, and recommendations exclusively via DOM APIs (`document.createElement` / `textContent`, zero `innerHTML`), with a **Run Checkup** refresh button.
4. **Lazy CLI & Read-Only Chat Router (`src/sios/cli.py` + `src/sios/core/chat_router.py`)**:
   - Added lazy-imported `sios checkup` (supporting `--json`) preserving CLI import time <= 80 ms.
   - Added read-only plain-English chat intents (`run an os checkup`, `how is my pc doing`, `system checkup`, `check my pc health`).

## Verification
- Unit, HTTP auth, CLI, chat router, headless Chrome (12 tabs, 0 eager fetches, DOM-safe rendering, 0 console/page errors), Python 3.10 AST, function length <= 250 lines, and `protected_manifest.json` integrity (`healthy=True`, 0 mismatches) verified in `tests/test_os_checkup.py`.
- `src/sios/core/protected_manifest.json` regenerated and verified `healthy=True`.
