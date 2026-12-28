# ADR 0155: Working End-to-End App & Game Setup (Upgrade 79)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Scope:** Chat router, Pending confirmations, App Goal Concierge, Opener, GoalEngine desktop reconnection, Continuity resume, Privacy replies

## Context
After Upgrades 76–78 delivered native GTK4 parity, inline confirmations, and calm human conversation, real end-to-end app and game requests ("I wanna run Cyberpunk", "install VLC") still broke after the user said yes:

1. `plan_app_goal` returned its identifier as `id` (`goal-xxxxxxxx`), while `chat_router.py` and `pending_confirm.py` read `goal_id`, causing confirmed installs to fail with `App goal '' was not found.`
2. `GoalEngine` (`src/sios/goals/engine.py`) was disconnected from `src/sios/ui/app.py` in Upgrade 76, leaving Cyberpunk without its multi-step plan (GPU driver, i386, on-demand Steam, Proton, GameMode, `steam://install/1091500`), progress screen, and ready screen ("Everything is ready. You wanna play now?").
3. 13 of 16 entries in `app_goal_concierge._CATALOG` failed under `SIOS_OPEN=simulate` because display names were passed directly to `open_anything`, Flatpak-only apps (Spotify, Discord) had no curated Flatpak install path, and failures were masked by a generic error message.
4. `execute_app_goal` launched the app during preparation and misreported substitutes (installing GIMP for Photoshop, then asking to open Adobe Photoshop).
5. Blanket `confirm=lambda _q: True` callbacks existed in `app_goal_concierge.py`, `continuity_engine.py`, `goals/system.py`, `ui/app.py`, and `helper/flow.py`.
6. `execute_resume_item` replayed raw chat text through `route_chat_message`, duplicating notes on resume and claiming success when nothing matched.
7. `old_os_migration` confirmation read `path` instead of `source_root` and imported a nonexistent `execute_old_os_migration` function.
8. `privacy_receipt`, `weekly_privacy_receipt`, and `is my system safe` returned hardcoded optimistic copy regardless of live receipt, Ants state, or trust proof status.

## Decision
1. **Fix goal IDs everywhere:** `plan_app_goal` returns both `id` and `goal_id`, `chat_router.py` and `pending_confirm.py` read `id or goal_id`, manual confirm regexes accept `(?:ag|goal)-`, and `_INTERNAL_ID_RE` strips `goal-` IDs.
2. **Reconnect GoalEngine on the native desktop:** When the user confirms an `app_goal_install` proposal on the GTK4 desktop, resolve a real, non-empty `GoalEngine` plan off the GTK main thread (ignoring unrelated chat and empty `custom_goal` plans), handle preference questions off-thread, stream progress to the Breath working screen, and show the Ready screen ("Everything is ready. You wanna play now?").
3. **Wire all 16 catalog entries to real install targets:** Add `_CATALOG_INSTALL_SPECS`, expand `NATIVE_APPS` and curated `FLATPAK_APPS` allowlist in `src/sios/opener/catalog.py`, implement allowlist-only `_flatpak` installation in `src/sios/opener/resolve.py` and `system.py`, route Cyberpunk through `GoalEngine` (with Steam installed on demand only), give an honest manual-installer explanation for DaVinci Resolve, and surface real opener replies instead of generic errors.
4. **Separate prepare from open & report substitutes honestly:** Add `launch: bool = True` to `open_anything` / `Opener.open`. `execute_app_goal` passes `launch=False`, stores `open_target` and `substitute_name` (e.g. GIMP for Photoshop), and offers to open the actual prepared app. Already-installed apps offer to open directly (`action="app_goal_open"`).
5. **Scoped confirmations (fail-closed):** Add `make_scoped_confirm` in `pending_confirm.py` and remove every blanket `confirm=lambda ...: True` across `app_goal_concierge.py`, `continuity_engine.py`, `goals/system.py`, `ui/app.py`, and `helper/flow.py`. Downloaded executables, Windows programs, downloaded packages, and privileged system steps (drivers, repos, multiarch, kernel, reboot) require a UI/native-approval callback (`NativeConfirmBridge` -> `NativeApprovalVerifier`) and fail closed when no UI is available.
6. **Non-mutating resume:** Record friendly titles/kinds for notes and reminders; `execute_resume_item` shows saved notes/reminders read-only, refuses to replay mutating intents, and reports honestly when an item cannot be resumed.
7. **Fix Old-OS migration & verify offline catch-up confirmations:** Read `source_root` and `plans` in `_route_old_os_migration`, and wire `old_os_migration_execute` in `pending_confirm.py` to `plan_optional_import` + `execute_safe_import`.
8. **Live privacy & safety replies:** Build `privacy_receipt`, `weekly_privacy_receipt`, and `is my system safe` replies dynamically from live receipt checks, Ants state, guarantees, and `build_trust_proof`.

## Verification
- `tests/test_app_setup_u79.py` covering all 8 issues end to end through the real router and simulated installers.
- Real GTK4 Xvfb proof driving Cyberpunk request -> confirm -> progress screen -> Ready screen (`/workspace/sios-proof/goal_u79*.png`).
- Full `scripts/test.sh`, Go USB-maker tests, `tools/e2e/run.sh`, fresh Stage-5 ISO build, and QEMU live install proof.
