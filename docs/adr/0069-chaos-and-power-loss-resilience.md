# ADR 0069: Chaos, Power-Loss, Disk-Full & 30-Day Offline Resilience Pass

- **Status:** Accepted
- **Date:** 2026-12-25

## Context

Reliability, rollback, and never breaking boot or chat come before everything else. An audit of SiOS's stateful stores uncovered real crash-consistency gaps: `os.replace` writes lacked `fsync` + parent-directory `fsync`, zero `.bak` fallback existed for truncated/corrupt primary JSON files, `family/profiles.py` performed a direct non-atomic `active_path.write_text(...)` overwrite, `ENOSPC` could leave partial `.tmp` files behind, and dead-PID `.lock` / orphaned `.part` files had no unified boot cleanup.

## Decision

1. **Unified Atomic Persistence (`src/sios/core/atomic.py`):**
   - `write_atomic_bytes` / `write_atomic_json`: unique temp file -> `flush()` + `os.fsync()` -> preserve previous valid file as `.bak` -> `os.replace()` -> `fsync_dir(parent)`. On `ENOSPC`/`EDQUOT`, deletes the temp file immediately, preserves prior state 100% intact, and raises `DiskFullError` with localized EN/FR/RU human-readable warnings.
   - `read_json_with_recovery`: transparently falls back to `.bak` and auto-heals the primary file if primary JSON is truncated or corrupt.
   - `recover_jsonl_tail`: drops half-written trailing lines from append-only JSONL logs after `SIGKILL` while keeping every prior valid line intact.
   - `cleanup_stale_locks_and_parts`: removes dead-PID `.lock` files and orphaned `.part`/`.tmp` staging files while leaving live-PID locks untouched.
2. **Hardened Stateful Stores:** Wired `src/sios/core/atomic.py` into `self_improve/journal.py`, `brain/manager.py`, `rewind/store.py`, `backup/engine.py`, `family/profiles.py` (including fixing the non-atomic `active.json` write), and `first_boot.py`.
3. **Chaos, ENOSPC, 30-Day Offline & Soak Verification:** Verified via real subprocess `SIGKILL` mid-write, 6-store corruption recovery, `ENOSPC` fault injection, 30-day metered offline catch-up, and a 120-operation rapid mixed soak.

## Verification
- Chaos harness: `tools/chaos_resilience_proof.py`
- Unit tests: `tests/test_chaos_resilience.py`
- Chroot E2E: Scenario AL (`scenario_al_chaos_and_resilience`) in `tools/e2e/harness.py`
