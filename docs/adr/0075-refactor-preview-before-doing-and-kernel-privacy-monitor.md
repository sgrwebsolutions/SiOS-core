# ADR 0075: Giant-Function Modularization, Preview Before Doing & Kernel Network Privacy Monitor (Audit Remediation Pass 3)

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

The final (`Then`) checklist of the 25 December 2026 external audit identified remaining maintainability, hygiene, and user-trust gaps:
1. A ~2,230-line `launch_breath_ui` function in `src/sios/ui/app.py` and five >340–848-line functions in `src/sios/goals/`.
2. Broad silent `except Exception:` handlers in core, privacy, security, phone, backup, Ants, rewind, and goal modules.
3. Dead unreachable code in `src/sios/tools.py`, unused imports across 23 modules, legacy plaintext phone keys unlinked without zero-overwriting, and unverified asset/shim status (`src/sios/hive/` and `glass/frames/*.png`).
4. No read-only dry-run diff ("Preview Before Doing") before risky multi-file changes.
5. Privacy Receipt relied only on SiOS's own self-reported egress log rather than inspecting Linux kernel socket tables directly.

## Decision

1. **Modularize Giant Functions:** Hoist `BreathApp` methods into top-level `_BreathAppMixin` in `src/sios/ui/app.py` (keeping a thin PyGObject `do_activate` bridge inside `launch_breath_ui`), and split `goals/capabilities.py`, `goals/intents.py`, `goals/registry.py`, `goals/engine.py`, and `goals/system.py` into cohesive domain helpers so no function in `ui/app.py` or `goals/` exceeds 250 lines.
2. **Narrow Broad Exception Handlers:** Replace 85 silent `except Exception:` blocks across 27 high-risk modules with concrete exception tuples or debug-logged handlers, preserving clearly documented top-level crash/rollback boundaries.
3. **Code Hygiene & Legacy Key Wipe:** Remove unreachable code in `src/sios/tools.py`, eliminate all unused top-level imports across `src/sios/` (enforced by AST test), add zero-overwrite + `fsync` wiping (`_wipe_plaintext`) for migrated phone keys in `src/sios/phone/pairing.py`, mark `src/sios/hive` as `DEPRECATED_SHIM = True`, and preserve `glass/frames/*.png` after confirming active usage by the non-GPU software renderer and shape-rule tests.
4. **Preview Before Doing (`src/sios/core/preview.py`):** Provide read-only `build_file_preview` (exact create/modify/delete/move lists, unified diffs, byte deltas, risk level, Rewind readiness) and fail-closed `apply_preview` (requiring `PermissionBroker` or explicit `confirm`, creating a Rewind checkpoint before atomic writes), plus read-only `/api/preview` in `web_shell.py`.
5. **Kernel-Level Network Privacy Monitor (`src/sios/privacy/kernel_monitor.py`):** Parse Linux `/proc/net/{tcp,tcp6,udp,udp6}` and `/proc/<pid>/fd` directly to report active non-loopback outbound endpoints and listeners; wire into Weekly Privacy Receipt (`privacy/receipt.py`), HTML export, and `sios --receipt`.

## Consequences

- Every item from the 25 Dec 2026 external audit (`Now`, `Next`, `Then`) is closed and regression-tested.
- Users can verify both planned filesystem mutations (before approving) and live kernel network sockets (in `sios --receipt`) without trusting self-reported summaries alone.
