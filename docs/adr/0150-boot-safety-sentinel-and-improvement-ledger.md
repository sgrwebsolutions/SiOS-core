# ADR 0150 — Boot-Safety Sentinel & Verifiable Self-Improvement Audit Ledger

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
SiOS's #1 invariant is *"never break boot or ability to talk to the user"*. As SiOS observes, proposes, sandboxes, and measures local improvements, users need (1) an instant, read-only, zero-privilege way to confirm that boot, protected core, Breath UI/CLI/NLU voice paths, Rewind/Backup safety, private state permissions, and recovery guards are all intact, and (2) a tamper-evident local audit ledger of every 6-stage self-improvement cycle.

## Decision
1. **Dedicated local-only engine (`src/sios/core/boot_safety_sentinel.py`):**
   - Persists strictly in `SIOS_HOME/boot_safety_sentinel.json` with `0o600` permissions, atomic tempfile + `os.replace`, bounded to max 30 ledger entries and max 20 undo records.
   - **5-Pillar Read-Only Boot & Voice Safety Sentinel (`run_boot_safety_sentinel`):**
     1. `protected_core`: runs `verify_protected_core()` (`healthy`, `checked_count`, `mismatches`, `missing`).
     2. `talk_to_user`: verifies Breath UI assets (`index.html`, `control_center.js`, `control_center.css`), CLI, offline `nlu_intent`, and `human_errors`.
     3. `rewind_and_backup`: verifies Rewind Hub source count, Personal Backup store count, and `file_snapshots` directory `0o700` safety when present.
     4. `private_state_permissions`: inspects `SIOS_HOME/*.json` owner-only `0o600` permissions and lists only loose-permission filenames (never contents).
     5. `recovery_guards`: verifies recovery, hardware pre-flight, `priv_helper` password-required invariants, and self-improvement guard modules.
   - **SHA-256 Hash-Chained 6-Stage Self-Improvement Audit Ledger:**
     - `record_improvement_cycle(title, observe, propose, sandbox_result, measure, outcome, rollback_ref="")` enforces valid outcomes (`"applied"` or `"rejected"`), hard-blocks secret paths via `sios.security.guard.is_secret_path()`, scrubs secret token patterns, and chains each entry's canonical SHA-256 `entry_hash` to `prev_hash` (starting from `"GENESIS"`, preserving `chain_anchor` across the 30-entry bound).
     - `verify_improvement_ledger()` walks every entry from index 0 and immediately flags any retroactive tampering (`valid=False`, `broken_index`).
     - `undo_sentinel_action()` cleanly removes a recorded entry while keeping the remaining SHA-256 chain valid.
2. **Ecosystem & UI Integration:**
   - Registered `boot_safety_sentinel` as the **28th** Rewind Hub subsystem and `boot_safety_sentinel.json` as the **18th** Personal Backup allowlisted store.
   - Wired NLU, `chat_router`, Command Palette (`"Check boot & voice safety"`, `"Self-improvement audit log"`), `human_orchestrator`, lazy CLI (`sios sentinel [status|ledger|verify] [--json]`), authenticated Web API (`GET /api/sentinel/status`, `GET /api/sentinel/ledger`, `POST /api/sentinel/verify-ledger`), and lazy pure-DOM Breath UI card (`#cc-boot-safety-sentinel-card` inside Privacy & Kernel; 12 tabs unchanged, 0 eager fetches on initial load).

## Consequences
- Users can verify in milliseconds that boot and voice are safe before rebooting or updating.
- Every self-improvement cycle leaves a cryptographically verifiable local trail where modifying even a single character breaks the SHA-256 chain.
