# ADR 0152: Native GTK4 Desktop Parity, Natural Confirmations & Single Old-OS Import Flow (Upgrade 76)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Base Commit:** `ed6e29c`

## Context & Native Desktop Audit

An end-to-end audit of the native GTK4 Breath desktop (`src/sios/ui/app.py`, launched via `scripts/sios-session`) revealed that it bypassed the shared chat/orchestration router used by the web shell:

1. **Wrong backend & history loss:** `_run_agent_prompt` instantiated a fresh `Agent()` on every turn and called `agent.handle(text)`, never invoking `sios.core.chat_router.route_chat_message`.
2. **Broken reply rendering:** `Agent.handle()` returns an `AgentTurn` dataclass, and `app.py` formatted it via `str(reply)`, displaying raw `AgentTurn(user=..., reply=..., ...)` text in the reply box and TTS.
3. **Blocking confirmation callback:** `Agent()` defaulted to `default_confirm` (`input()` on stdin), which fails closed on EOF in a GUI session.
4. **Raw exceptions:** Exceptions were shown as `f"I ran into a hiccup: {exc}"` instead of going through `sios.core.human_errors`.
5. **Feature gaps after the welcome screen:**
   - **Undo last change:** bypassed Rewind Hub / `chat_router`, hit legacy `sios.journal.undo_last()` with broken `AgentTurn` rendering.
   - **Resume where I left off:** not wired; also `_route_resume` previously shadowed `_route_continuity_engine` even when local continuity items existed.
   - **App/game requests & ready-to-open handoff:** partially intercepted by legacy `GoalEngine`, bypassing `app_goal_concierge` hardware honesty and `"Everything is ready — do you want to open <App> now?"`.
   - **Talk/Hybrid/Manual switching:** only 6 hardcoded manual-mode phrases without syncing `sios.core.mode_bridge.switch_mode`, and no `hybrid` / `talk` / `back to breath` routing.
   - **Friendly errors, Open Anything, Offline Catch-Up, Weekly Privacy Receipt, Optional Old-OS Import, and Automatic Continuity Recording:** all bypassed.
6. **Jargon confirmations & duplicate import cards:** Upgrade 75 required `confirm resume <id>` / `confirm install goal <id>`, and `index.html` displayed two competing Old-OS import cards (`#cc-import-card` and `#cc-old-os-migration-card`).

## Decision

1. **Shared Native Desktop Chat Backend (`src/sios/ui/native_chat.py` + `src/sios/ui/app.py`):**
   - Route native GTK4 prompts through `handle_native_chat`, which shares `sios.core.mode_bridge.switch_mode` and `sios.core.chat_router.route_chat_message(..., record_continuity=True)` with the web shell.
   - Keep a persistent `Agent(confirm=never_confirm)` fallback for general conversation, extracting `turn.reply` and translating any unexpected error via `sios.core.human_errors.record_friendly_error`.
   - Keep the Breath home screen uncluttered (glossy multi-lobed iridescent glass form, central `"What do you want to do today?"` glass bar, no mascots).
2. **Bounded Single-Use Natural Confirmations (`src/sios/core/pending_confirm.py` + `src/sios/core/chat_router.py`):**
   - Remember a single bounded pending proposal per `base_dir` (180 s TTL, single-use atomic consume, cleared on any unrelated request).
   - Accept natural replies (`"yes"`, `"yeah"`, `"go ahead"`, `"do it"`, `"sure"`, `"no"`, `"not now"`, `"cancel"`), ask again on ambiguous replies (`"maybe"`, `"hmm"`, `"not sure"`), and strip internal IDs from user-facing replies.
   - Enforce a strict low-risk allowlist (`continuity_resume`, `app_goal_install`, `app_goal_open`, `offline_catchup_execute`, `old_os_migration_execute`). High-risk and privileged actions remain gated by `NativeApprovalVerifier` / password-authenticated helper.
   - Retain legacy `confirm ... <id>` routes silently for backward test compatibility.
3. **Single User-Facing Old-OS Import Card (`src/sios/ui/web/index.html`):**
   - Present `#cc-old-os-migration-card` (`Optional Old-OS Import`) as the single visible user-facing card in Backup & Phone, hiding legacy `#cc-import-card` (`hidden aria-hidden="true" data-legacy-compat="true"`) so existing DOM compatibility tests pass without showing two competing cards.

## ISO Artifact & QEMU Disk-Only Proof

- **ISO Path (local proof store, never committed):** `/workspace/sios-proof/sios-0.2.0-stage5-amd64.iso`
- **Exact Size:** `1,170,776,064` bytes (`1,116 MiB`, < 2 GiB budget)
- **SHA-256:** `b37b274e96e98526102a7204e68079d17e16b2e44b9e8252eb7f46e9132bc66d`
- **Build Duration:** `100s` (`0` leftover `/tmp/sios-iso-work` mounts)
- **QEMU Proof Disk:** `/workspace/sios-proof/installed-u76.qcow2`
- **Welcome Screenshot:** `/workspace/sios-proof/installed_desktop_u76.png` (`116,812` bytes)
- **Post-Welcome Breath Home Screenshot:** `/workspace/sios-proof/installed_home_u76.png` (`152,849` bytes) — visually verified real Wayland Breath Home with centered clock, glossy multi-lobed iridescent glass form, and central `"What do you want to do today?"` glass bar with `Mic` pill.
- **Live VM Probes:** All existing Audit 4/5 and Upgrades 59–72 probes passed (`core_healthy: true`, `595` protected files, `0` mismatches, `28` Rewind sources), plus new U74/U76 probes: `sentinel_ok: true`, `native_chat_resume_ok: true`, `native_chat_app_goal_ok: true`, `native_chat_mode_ok: true`.
