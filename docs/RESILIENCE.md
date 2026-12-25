# SiOS Crash, Power-Loss, Disk-Full & Offline Resilience

## Atomic Persistence Guarantees (`src/sios/core/atomic.py`)
- Every critical JSON store (`self_improve`, `brain`, `rewind`, `backup`, `family`, `first_boot`) writes via `write_atomic_json` / `write_atomic_bytes` (`flush` -> `fsync` -> `.bak` backup -> `os.replace` -> parent-directory `fsync`).
- On truncated or corrupted primary state after power loss, `read_json_with_recovery` transparently restores from `.bak` and self-heals the primary file.
- Append-only JSONL logs recover cleanly from half-written trailing lines via `recover_jsonl_tail`.
- Boot cleanup (`cleanup_stale_locks_and_parts`) removes dead-PID `.lock` files and orphaned `.part`/`.tmp` staging files without touching live locks.
- On `ENOSPC` (disk full), partial temp files are deleted immediately, prior state stays 100% intact, and SiOS emits a plain-language EN/FR/RU warning (`DiskFullError`).

## Running the Chaos Proof
```bash
PYTHONPATH=src python3 tools/chaos_resilience_proof.py
```
