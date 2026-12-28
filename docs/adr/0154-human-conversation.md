# ADR 0154: Upgrade 78 — Calm Human Conversation & End-to-End Everyday Routing

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
Probing `route_chat_message` and the native GTK4 Breath chat surface after Upgrade 77 exposed ten conversational friction points:
1. Heavy-app confirmation missed `hardware_fit == "heavy_for_this_pc"`, causing a second warning after saying yes.
2. Game action requests like `"I wanna run Cyberpunk"` dead-ended in a dry-run jargon dump instead of offering a confirmed Goal-to-Ready flow.
3. App install/open requests (`"install VLC"`, `"install steam"`, `"open the browser"`, `"play music"`) dead-ended or falsely matched installer launchers (`"Install Steam"`).
4. Goal-to-Ready replies repeated stilted internal handoff phrasing.
5. Catch-up status questions (`"what did I miss while offline"`) queued themselves as new reminders.
6. Continuity recording logged every read-only status query and displayed raw `/tmp/...` paths.
7. Core status replies leaked internal jargon (`SHA-256 verified=True`, `127.0.0.1`, `item(s)`, `sios_home:`, `Services not responding: ollama`).
8. Native desktop replies told users to open Control Center tabs or run CLI commands while `app.py` ignored `suggested_tab`.
9. Everyday phrasings (notes, reminders, timers, disk space, dark mode, system safety, AI model info/update, Ants/Borrow Power, local mode, help) were unmatched or misrouted.
10. Router-handled turns never reached `Agent.history`, and `_get_native_agent` stayed stuck on `MockLLM` if Ollama started later.

## Decision
Connect and refine the existing routing, concierge, continuity, agent, and native GTK4 UI modules without adding standalone utilities or weakening any Audit 1–5 protection:
- Fix `heavy_for_this_pc` detection, present the heavy warning and lightweight alternative up front, and pass `acknowledge_heavy=True` on confirmation.
- Route game/app action requests into the confirmed Goal-to-Ready flow while preserving anti-cheat blocks and on-demand-only game stores; keep compatibility checks plain-English and actionable.
- Skip installer/setup launchers in `app_concierge._match_installed_app`.
- Guard offline catch-up queueing against status questions and route `"what did I miss while offline"` / `"catch up"` to the catch-up plan.
- Separate 7-day adaptation tracking from resumable items (`resumable: bool = True`) in `continuity_engine`, and format file titles as basenames.
- Rewrite high-frequency replies in calm, plain English while keeping full technical payloads in structured `data`.
- Render a single subtle `open_tab_btn` pill in `app.py` when `suggested_tab` is present and no yes/no confirmation is active.
- Wire everyday phrasings to existing local capabilities (direct low-risk notes, reminders, timers, dark mode, local mode; read-only status; explicit-approval-only for Ants and Borrow Power).
- Record bounded router summaries in `Agent.history` via `Agent.record_router_turn` while preserving broker taint tracking, and rate-limit cheap backend upgrades in `_get_native_agent` (respecting `SIOS_LLM=mock`).

## Consequences
- Everyday prompts sound calm and lead to real actions or clear next steps.
- All Audit 1–5 invariants, fail-closed approvals, and zero-auto-enable rules for Ants and Borrow Power remain unchanged.
- `src/sios/core/protected_manifest.json` is regenerated and verified healthy.
