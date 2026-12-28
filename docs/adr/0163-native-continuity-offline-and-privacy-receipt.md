# ADR 0163: Native Continuity, Offline Catch-Up & Weekly Privacy Receipt (Upgrade 87)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Supersedes / Refines:** ADR 0106, ADR 0124, ADR 0140, ADR 0152

## Context
SiOS already had core storage and engines for three signature everyday features — Continuity ("Pick up where I left off"), Offline Catch-Up ("Weeks offline, then catch up"), and the Weekly Privacy Receipt — but their chat routing, confirmation flows, data consistency, and native Breath GTK4 desktop surfaces had grown fragmented:
1. Overlapping continuity routes in `chat_router.py` left `session_continuity` resume replies without a single-use `pending_confirm` proposal, leaked raw `snapshot_id` strings in `_route_resume`, and missed natural capture phrases (`"save where I am"`, `"remember this spot"`). In addition, `continuity_engine.execute_resume_item` called `session_continuity.apply_restore` without obtaining a `confirm_token` first.
2. Offline catch-up did not handle natural `"I'm back online"` / `"what's queued for when I'm online?"` status queries, lacked a confirmed `"clear offline queue"` flow, and did not enforce out-of-band native approval for network/mutating catch-up items executed via chat confirmation.
3. `privacy_receipt.py` and `offline_catchup_receipt.py` inspected Ants/Borrow Power differently and omitted live outbound packet/byte counts from the Ants `PrivacyLedger`, and there was no one-step Markdown export for the weekly receipt or native Settings drawer row.

## Decision
1. **Unified Continuity:**
   - Expanded `_route_session_continuity` to capture natural phrases (`"save where I am"`, `"remember this spot"`) and route natural resume asks (`"pick up where I left off"`, `"what was I working on?"`, `"resume my last session"`) with strictly read-only turn-1 previews (`read_only: True, mutated: False`), stripped internal IDs, and a single-use `session_continuity_restore` proposal in `pending_confirm.py`.
   - Enforced `is_secret_path()` and fail-closed `_require_native_approval` when restoring moments that launch/pin apps.
   - Fixed `continuity_engine.execute_resume_item` to preview and supply a valid `confirm_token` to `session_continuity.apply_restore`, plus `is_secret_path()` defense-in-depth.
   - Added a subtle, dismissible `"Pick up where you left off"` pill on the Breath GTK4 Home view that appears only when a saved snapshot/session exists.
2. **Unified Offline Catch-Up:**
   - Added natural `"I'm back online"`, `"what's queued for when I'm online?"`, and confirmed two-step `"clear offline queue"` / `"drop queued offline items"` flows in `chat_router.py` and `pending_confirm.py`.
   - Enforced fail-closed `_require_native_approval` when executing mutating or network-reaching queued items (`app_install`, `model_upgrade`, `backup_sync`, `update_check`) and `is_secret_path()` blocking.
   - Added a compact `"Catch up (N)"` cue on the Breath GTK4 Home view when offline items are queued.
3. **Reconciled Weekly Privacy Receipt:**
   - Reconciled `privacy_receipt._inspect_ants_status` and `offline_catchup_receipt._inspect_ants_p2p` so both report identical live Ants, Borrow Power, and `PrivacyLedger` outbound packet/byte facts, omitting raw SHA-256 hashes from conversational replies unless explicitly requested.
   - Added `export_weekly_privacy_receipt_markdown()` (collision-safe, chmod `0600`, symlink-safe inside `~/Documents`) wired to `"export my weekly privacy receipt"` / `"save my privacy receipt"` in chat.
   - Added a compact `"Weekly privacy receipt"` row (`"View receipt"` inline summary + `"Save copy"` Markdown export) in the Breath GTK4 Settings drawer alongside Ants, Borrow Power, and Self-Improvement.

## Consequences
- All three signature features work conversationally in plain English, respect read-only turn-1 previews, enforce fail-closed native approval and secret-path guards, and are accessible natively in Breath GTK4 without opening the web shell.
- Existing tests and APIs remain backward compatible; `protected_manifest.json` is regenerated to cover all modified core files.
