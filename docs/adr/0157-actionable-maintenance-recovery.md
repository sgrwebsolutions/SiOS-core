# ADR 0157 — Actionable Maintenance & Recovery Confirmations (Upgrade 81)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
After Upgrades 75–80 connected native GTK4 chat, app setup, and everyday PC controls, ten maintenance and recovery intents in `src/sios/core/chat_router.py` (`memory_wipe_preview`, `files_cleanup_preview`, `file_recovery_preview`, `rewind_restore_preview`, `backup_run_preview`, `clipboard_clear_preview`, `self_improve_rollback_preview`, `app_delete_preview`, `offline_sync_preview`, `task_plan_undo_preview`) plus several undo/focus previews still returned dead-end read-only previews telling the user to open another tab. Several status replies also used robotic `(read-only):` headers.

## Decision
1. **Actionable two-turn confirmations (`src/sios/core/maintenance_actions.py`):**
   - The first turn remains strictly non-mutating (`read_only: True, mutated: False`) and preserves existing intent names.
   - When there is actual work to do, attach a single-use, expiring `PendingProposal` in `src/sios/core/pending_confirm.py` carrying a SHA-256 fingerprint (`state_hash`) of the exact previewed state (files, snapshot ID, installed app, plan ID, clipboard items, queue).
   - If the underlying state changes before the user replies `yes`, execution refuses to mutate and returns an updated preview.
   - If there is nothing to do (empty folder, no snapshot, app not installed, empty queue/clipboard, Local mode), report plainly without asking.
   - On `yes`, execute the existing real SiOS implementation and report how to undo where snapshots/undo exist.
   - Destructive / irreversible actions (`memory_wipe`, `rewind_restore`, `self_improve_rollback`, `app_uninstall`) require out-of-band native GTK4 approval via `NativeConfirmBridge` / `NativeApprovalVerifier` and fail closed when no UI is available.
2. **Friendly status replies:** Remove robotic `(read-only):` headers across status routes and offer natural yes/no follow-ups where appropriate (toggling Manual Mode Helper, undoing the latest journaled action).
3. **Upgrade 80 follow-ups:**
   - Use relative CLI stepping (`10%+` / `+15%`) and post-change probing for volume and brightness when live probes are unavailable.
   - Ship `swaylock` alongside `grim` in `scripts/build_iso.sh` and invoke `swaylock` on Wayland (`labwc`) in `lock_screen()`.
   - Display a plain-English AI assistant label in the GTK4 Settings drawer instead of a raw model tag.
   - Lazy-import `argparse` and `pathlib` in `src/sios/cli.py` to keep `import sios.cli` well under the 45 ms budget.

## Consequences
- Users can complete maintenance and recovery tasks directly in conversation without dead-end previews, while Audit 1–5 safety, privacy, and out-of-band approval invariants remain intact.
