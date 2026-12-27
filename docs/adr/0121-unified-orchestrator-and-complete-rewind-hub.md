# ADR 0121: Unified Natural-Language Orchestrator & Complete Rewind Anything Hub

- **Status:** Accepted
- **Date:** 2026-12-27
- **Upgrade:** 47

## Context
Upgrades 25 through 46 gave SiOS a broad offline everyday-human toolbox covering health checkups, power/thermal/startup advice, privacy receipts, connected devices, live explanations, offline calculations/world clocks, notes, privacy-first clipboard history, duplicate scanning, safe file conversion, batch renaming, photo quick-fixing, safe archives, PDF combining/splitting, and focus sessions.

To deepen OS-level cohesion without adding UI clutter:
1. Users should be able to speak naturally with compound requests (for example, *"check my pc health and battery, then tell me what time it is in Tokyo"*) and have SiOS deterministically chain read-only checks offline while gating any state-changing step behind explicit confirmation.
2. The unified **Rewind Anything** timeline in `src/sios/core/rewind_hub.py` (ADR 0110) previously aggregated 6 subsystems; it should now aggregate all 14 reversible SiOS subsystems so users have one chronological undo timeline across the entire OS.

## Decision

### 1. Unified Natural-Language Multi-Step Orchestrator (`src/sios/core/human_orchestrator.py`)
- **Capability Registry (`list_capabilities()`)**: Exposes structured metadata for 13 read-only everyday capabilities (`os_checkup`, `power_startup`, `privacy_receipt`, `device_helper`, `live_explainer`, `everyday_calc`, `quick_notes`, `clipboard_vault`, `focus_status`, `duplicate_scan`, `rewind_timeline`, `phrasebook`, `offline_catchup`) plus 6 preview-gated mutation intents (`focus_start`, `storage_cleanup`, `batch_rename`, `file_convert`, `pdf_merge`, `archive_extract`).
- **Deterministic Clause Splitter (`split_compound_request()`)**: Splits compound speech on strong boundaries (`; `, ` + `, `and then`, `then`, `and also`, `also`) and safe `and` boundaries only when both sides resolve to distinct capabilities, strictly capped at `MAX_STEPS = 5`.
- **Safe Plan & Execute (`run_orchestrated_request()`)**:
  - Lazy-imports each core capability module only when that step runs.
  - Read-only steps execute immediately and return structured `data` + plain-English `summary`.
  - State-changing steps **never** silently mutate files or settings; they return `status="needs_confirmation"` with a plain-English preview and CLI/UI hint.
  - Unmatched clauses return `status="unmatched"` without failing the rest of the chain.
- **API, Chat Router, and Lazy CLI**:
  - Authenticated loopback API (`src/sios/ui/orchestrator_api.py`, wired in `src/sios/ui/web_shell.py`): `GET /api/orchestrate/capabilities` and `POST /api/orchestrate`.
  - `src/sios/core/chat_router.py`: `_route_compound_orchestrator` activates only when a message chains 2+ distinct capabilities, preserving 100% of single-intent routes.
  - `src/sios/cli.py`: lazy subcommand `sios chain "<request>"` (with `--capabilities`, `--plan-only`, and `--json`).

### 2. Complete Rewind Anything Hub (`src/sios/core/rewind_hub.py`)
- Expanded from 6 to **14 reversible subsystems** by adding modular collectors and lazy undo dispatchers for:
  1. `file_converter` (`convert_history.json` -> `undo_conversion`)
  2. `quick_notes` (`quick_notes.json` deleted buffer -> `undo_delete_note`)
  3. `duplicate_finder` (`duplicate_trash_history.json` -> `undo_trash_duplicates`)
  4. `archive_helper` (`archive_history.json` -> `undo_archive_action`)
  5. `batch_renamer` (`rename_history.json` -> `undo_batch_rename`)
  6. `image_helper` (`image_history.json` -> `undo_image_fix`)
  7. `pdf_toolkit` (`pdf_history.json` -> `undo_pdf_action`)
  8. `focus_shield` (`focus_state.json` active session -> `stop_focus_session`)
- Preserves `request_rewind_undo` / `apply_rewind_undo` and exposes `preview_rewind_entry` / `execute_rewind_entry` aliases backed by the same single-use `0o600` `confirm_token` flow.
- Existing Breath Control Center **Rewind & Focus** tab renders all 14 subsystem sources dynamically via `textContent` / `createElement` with zero new top-level tabs and zero eager fetches on initial load.

## Security & Quality Invariants
- 100% Python 3.10 AST compatible, zero unused imports, all functions <= 250 lines.
- Zero `sudo`, zero `shell=True`, zero `eval()`/`exec()`, zero `innerHTML` with API data, zero external CDNs.
- CLI import time remains <= 80 ms.
- `src/sios/core/protected_manifest.json` regenerated and verified healthy.
