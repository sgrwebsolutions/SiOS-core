# ADR 0131: CLI Fast-Boot Optimization & Safe Local Self-Repair Engine

## Status
Accepted (Upgrade 57)

## Context
As SiOS grew to 18 Rewind Hub subsystems and 27 orchestrator capabilities, `import sios.cli` had crept up toward ~71–89 ms because top-level imports eagerly loaded `sios.core.recovery`, `sios.config`, `sios.installer`, `sios.hardware`, `sios.improve`, and `sios.modes`. At the same time, users needed a zero-`sudo`, preview-first local self-repair tool to catch and fix common `SIOS_HOME` drift (loose file permissions, corrupted JSON stores, or a missing baseline backup) with full undo support.

## Decision
1. **CLI Fast-Boot (`src/sios/cli.py`):** Defer heavy top-level imports (`sios.config`, `sios.core.recovery`, `sios.hardware`, `sios.improve`, `sios.installer`, `sios.modes`, `sios.paths`) into lazy wrappers and PEP 562 `__getattr__`, keeping all public symbols backward-compatible while pulling fresh-subprocess `import sios.cli` median down to ~30 ms (well under the 55 ms target and 80 ms ceiling).
2. **Safe Local Self-Repair Engine (`src/sios/core/self_repair.py`):**
   - Runs a fast, 100% local, zero-`sudo` 5-pillar diagnostic: Protected Core Integrity, Local Store Health & Permissions, Backup & Rewind Safety Net, Disk & Runtime Headroom, and UI & Recovery Readiness.
   - Plans only strictly reversible repairs inside `SIOS_HOME` (`tighten_permissions`, `quarantine_corrupt_json`, `create_baseline_backup`), gated by a single-use 15-minute `confirm_token` stored in `0o600` `SIOS_HOME/self_repair_state.json`.
   - Provides one-click undo (`undo_safe_repairs`) restoring original permissions and moving quarantined files back cleanly.
3. **Full Surface Integration:**
   - Registered as the **19th Rewind Hub subsystem** (`self_repair`), **28th orchestrator capability**, indexed in `command_palette.py`, routed in `chat_router.py`, exposed via authenticated `/api/repair/*` endpoints in `self_repair_api.py` + `web_shell.py`, surfaced in a lazy DOM-safe `#cc-self-repair-card` inside the existing Health & Activity tab (12 tabs unchanged, 0 eager fetches), and exposed via lazy `sios self-repair`.

## Consequences
- CLI startup is ~2.5–3× faster with zero breaking changes.
- Users can diagnose and safely recover broken local settings or permission drift in one ask, with preview-first confirmation and full Rewind Hub undo.
