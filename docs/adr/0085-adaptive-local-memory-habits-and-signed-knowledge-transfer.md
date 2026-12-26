# ADR 0085: 100% Local SQLite FTS5 Adaptive Memory, Habit Learning & Signed Model-Agnostic Knowledge Transfer

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

SiOS needs to adapt naturally to how a person works ("adapts like a pet and makes all sense after a week of use") while guaranteeing two non-negotiable properties:

1. **Strict local privacy:** Personal preferences, workflows, and habits must never leave the machine, never sync to Ants or cloud, and never store secrets (SSH keys, PEM private keys, API keys, Bearer/JWT tokens, passwords, or seed phrases).
2. **Model-agnostic continuity:** When a user upgrades or switches their local AI model (for example from `qwen2.5:1.5b` to `qwen2.5:3b` or any future local model), 100% of what SiOS learned must carry over cleanly without depending on model weights.

## Decision

1. **Convert `sios.memory` into a modular package (`src/sios/memory/`):**
   - Preserve 100% backward compatibility with legacy `memory.json` / `history.jsonl` callers in `src/sios/memory/legacy.py`, re-exported from `src/sios/memory/__init__.py`.
   - Inject read-only `AdaptiveMemoryStore.context_summary()` into `memory_context()` so `Agent._context()` automatically receives learned preferences, workflows, and high-confidence habits.

2. **Add `src/sios/memory/adaptive.py`:**
   - `AdaptiveMemoryStore`: local SQLite + FTS5 (`adaptive_memory.db`, WAL mode, `0600` permissions) storing typed items (`preference`, `workflow`, `shortcut`, `fact`) and timestamped `usage_events`. Every write passes through `scrub_secret_check()` (`SecretRejectedError`).
   - `HabitLearner`: deterministic local pattern detector identifying recurring 2-step sequences, time-of-day workspace/app preferences, and frequently used tools. All suggestions set `requires_approval=True` and never act silently.
   - `KnowledgeTransfer`: exports and imports canonical JSON bundles (`sios-adaptive-knowledge-v1`) with SHA-256 content digests and Ed25519 signatures backed by `KeySealManager` (`adaptive_memory_ed25519`). Imports fail closed on tampered payloads, missing/invalid signatures, oversized bundles (> 4 MiB), or embedded secrets.

3. **Wire Model-Switch Continuity, CLI, and Breath Evolved Control Center:**
   - `src/sios/ui/models_voice_api.py`: exposes adaptive memory continuity status in `GET /api/models/live` and exports + verifies a signed continuity bundle during `POST /api/models/switch`.
   - `src/sios/cli.py`: adds `sios memory status`, `search`, `habits`, `export`, and `import` while keeping `--remember` / `--forget`.
   - `src/sios/ui/memory_api.py` + `src/sios/ui/web_shell.py` + Breath Evolved `Memory & Habits` tab: adds `GET /api/memory/live`, `GET /api/memory/search`, `POST /api/memory/export`, and fail-closed `PermissionBroker` + `WebConfirmationStore` gated `DELETE /api/memory/item/<id>`, `POST /api/memory/clear`, and `POST /api/memory/import` (creating Rewind checkpoints before destructive mutations).

## Verification

- `tests/test_adaptive_memory.py`: unit tests for FTS5 storage/search, secret scrubber, habit detection, signed export/import & fail-closed tamper rejection, CLI subcommands, live HTTP API security gating, and Headless Chrome E2E across desktop (1440×900), tablet (1024×768), and mobile (390×844) viewports with 0 console/page errors and 0 horizontal overflow.
- Full `bash scripts/test.sh`, `go test ./...` in `tools/usb-maker`, and `bash tools/e2e/run.sh`.
