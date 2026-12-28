# ADR 0151: Runtime Cohesion for Recent Features (Upgrade 75)

## Status
Accepted (2026-12-28)

## Context
Upgrades 67–74 introduced local engines for continuity & 7-day rhythm (`continuity_engine`), offline catch-up & weekly privacy receipts (`offline_catchup_receipt`), goal-to-ready app concierge (`app_goal_concierge`), local model lifecycle & knowledge bundles (`model_lifecycle_transfer`), optional old-OS migration (`old_os_migration`), and the Boot-Safety Sentinel & SHA-256 self-improvement audit ledger (`boot_safety_sentinel`). Several of these produced preview-only plans and sat alongside existing execution pipelines without being wired into them.

## What Was Already Wired
- `WebConfirmationStore` (`/api/confirm/challenge`, `/api/confirm/approve`) and `requestInteractiveConfirmation` in Breath UI.
- Real execution pipelines: `sios.opener.resolve.open_anything`, `sios.core.session_continuity.apply_restore`, `sios.core.old_os_migration.execute_safe_import`, `sios.importer.state.record_import_receipt`, `sios.core.offline_catchup.detect_connectivity`, `sios.brain.manager.scout_models` / `switch_model`, `sios.brain.knowledge.build_knowledge_context`, `sios.self_improve.loop.SelfImprovementLoop`, and `sios.improve.run_improvement_cycle`.
- `_all_local_state_chmod_600` in `build_weekly_privacy_receipt`.

## What Changed (Upgrade 75)
No new standalone feature modules or Control Center tabs/cards were added. All confirmed execution sits behind existing auth, CSRF, and single-use action-bound `WebConfirmationStore` tokens.

1. **Automatic Continuity Recording**: Added `record_activity_safe` and privacy/memory opt-out checks in `continuity_engine.py`; hooked lazily (non-breaking) into `chat_router.route_chat_message`, `human_orchestrator.run_orchestrated_request`, `opener.resolve.open_anything`, `folder_organizer.apply_organization`, `app_goal_concierge`, and `old_os_migration.execute_safe_import`.
2. **Confirmed Resume Execution**: Added `continuity_engine.execute_resume_item(..., confirm=True)` routing through `open_anything`, `session_continuity.apply_restore`, and `chat_router`, exposed via `POST /api/continuity/resume` (action `continuity_resume`), confirmed chat command, and the "Resume now" button on the existing Continuity card.
3. **Confirmed App Goal Install & Open Handoff**: Added `execute_app_goal` and `open_ready_app_goal` in `app_goal_concierge.py` handing off to `open_anything`, warning first on `heavy_for_this_pc`, translating failures via `human_errors`, and showing the "Everything is ready — do you want to open <App> now?" handoff on success. Exposed via `POST /api/apps/goals/install` and `POST /api/apps/goals/open` and the existing App Goal card.
4. **Old-OS Import Execution & Reconciliation**: Added `POST /api/migration/execute` (action `old_os_migration_import`) and `POST /api/migration/undo`, wired "Import these files" + "1-Click Undo Import" into `#cc-old-os-migration-card`, and synced copy receipts into `sios.importer.state.record_import_receipt` so both import views share one coherent receipt history.
5. **Self-Improvement Ledger & Boot-Safety Pre-Apply Gate**: Wired `SelfImprovementLoop.evaluate_and_apply` and `improve.run_improvement_cycle` to run `run_boot_safety_sentinel` before apply (refusing if `verdict == "attention_needed"` or `can_talk_to_user` is false) and to record every completed applied/rejected cycle in `record_improvement_cycle` with its real `snapshot_id` rollback reference.
6. **Offline Catch-Up Connectivity & Confirmed Execution**: Added `sync_connectivity_state` (tracking real offline/online transitions via `detect_connectivity`), automatic offline queueing when app installs are requested offline, and `execute_catchup_item(..., confirm=True)` exposed via `POST /api/catchup/execute` and "Run now" in the existing catch-up card. Nothing runs automatically.
7. **Model Fit in Scout & Verified Knowledge Transfer on Swap**: Fed `recommend_local_model` into `brain.manager.scout_models` (`lifecycle_recommendation` + `lifecycle_recommended` flag) and added `execute_model_swap(..., confirm=True)` which exports + SHA-256 verifies a knowledge bundle, swaps via `brain.manager.switch_model`, and applies `build_knowledge_context`. Exposed via `POST /api/model/swap-execute` and "Confirm & Swap Model" in the existing Model Lifecycle card.
8. **Honest Claims**: Replaced hardcoded `True` guarantees in `build_weekly_privacy_receipt` (`zero_cloud_telemetry`, `secret_paths_never_indexed`, `manual_approval_required_for_network_catchup`) and `recommend_local_model` (`glitch_free_guarantee` / `headroom_verified`) with real local configuration, secret-path scan, and hardware headroom checks.

## Verification
- Protected core manifest regenerated and verified healthy.
- End-to-end tests in `tests/test_runtime_cohesion_u75.py`, targeted suites, full `scripts/test.sh`, Go USB-maker tests, 41/41 E2E, and headless Chrome at 1280×800 and 1024×768.
