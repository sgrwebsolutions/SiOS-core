# ADR 0128: Plain-English Trust & Privacy Proof Center + One-Click Reversible Offline Lockdown

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
SiOS already provides strong local-first privacy guarantees (zero telemetry, loopback-only web shell with `X-SiOS-Token` authentication, `0o600` local stores, protected core manifest verification, and a unified Rewind Hub). Users need one calm, plain-English place to verify all five trust pillars at once with a deterministic cryptographic digest, and to toggle a strict **Offline Lockdown** posture (Local-Only mode + Ants P2P paused) with preview-first confirmation and full one-click undo.

## Decision
1. **Core Trust & Lockdown Engine (`src/sios/core/trust_center.py`):**
   - Stores state atomically at `SIOS_HOME/trust_center.json` with `0o600` owner-only permissions, tracking `lockdown_active`, `previous_posture`, and up to 20 reversible `undo_records`.
   - `build_trust_proof(sios_home=None)` runs 5 real, auditable local checks with zero `sudo`, zero fabricated data, and zero network calls:
     1. **Core Integrity** (`verify_protected_core()`).
     2. **Local Store Permissions** (owner-only `0o600` check over `SIOS_HOME/*.json`, reporting safe relative filenames only).
     3. **Network & Mode Posture** (Local vs Connected / Offline Lockdown, Ants P2P posture, loopback web shell bind, `X-SiOS-Token` auth).
     4. **Zero-Telemetry & Secret Hygiene** (0 telemetry endpoints + raw secret pattern scan over local JSON files without ever echoing matched secret text).
     5. **Rewind & Rollback Readiness** (16-subsystem `rewind_hub` availability and reversible history status).
   - Computes a deterministic `proof_sha256` over canonical JSON of the checks and posture summary.
   - `export_trust_receipt_text(sios_home=None)` renders a plain-English verifiable Trust & Privacy Proof Receipt.
   - `preview_lockdown`, `apply_lockdown`, and `undo_lockdown` enforce a single-use 15-minute TTL `confirm_token`, snapshot prior posture before toggling, and revert cleanly on undo.
2. **16-Subsystem Rewind Hub (`src/sios/core/rewind_hub.py`):**
   - Registers `trust_center` as the 16th rewind subsystem so Offline Lockdown toggles appear in the unified Rewind Anything timeline and can be undone from one place.
3. **Authenticated HTTP API (`src/sios/ui/trust_center_api.py` + `web_shell.py`):**
   - Exposes `GET /api/trust/proof`, `POST /api/trust/lockdown/preview`, `POST /api/trust/lockdown/apply`, and `POST /api/trust/lockdown/undo` strictly behind loopback + `X-SiOS-Token` auth via modular `web_shell.py` dispatchers.
4. **Breath UI (`index.html` + `control_center.js`):**
   - Adds a lazy `#cc-trust-center-card` inside the existing **Privacy & Kernel** tab (12 top-level tabs unchanged, 0 eager `/api/trust/*` fetches on initial load, DOM `createElement`/`textContent` only).
5. **CLI, Chat Router, Orchestrator & Command Palette:**
   - Adds lazy CLI subcommands `sios trust-proof [--receipt] [--json]` and `sios lockdown [--off] [--preview] [--confirm-token TOKEN] [--undo] [--json]`.
   - Adds read-only/preview routes in `chat_router.py`, registers `trust_center` as the 25th capability in `human_orchestrator.py`, and indexes trust proof / offline lockdown in `command_palette.py`.

## Consequences
- Users can verify SiOS's local trust posture in one click or one command and get a deterministic SHA-256 receipt.
- Offline Lockdown is strictly preview-first, single-use token gated, and reversible both from the Privacy tab and from Rewind Hub.
- All new modules are covered by `src/sios/core/protected_manifest.json` and verified across unit, auth, CLI, orchestrator, rewind, and Headless Chrome UI tests.
