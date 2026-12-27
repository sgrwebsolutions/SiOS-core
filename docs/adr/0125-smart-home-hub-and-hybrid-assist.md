# ADR 0125: Context-Aware "What Do You Want to Do Today?" Smart Home Hub & Hybrid Assist (Upgrade 51)

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
SiOS already provides 21 local capabilities spanning Session Continuity, Focus Shield, Quick Notes, App & Game Concierge, Battery/Thermal/Startup monitoring, Personal Habits, and Rewind Hub. Everyday users benefit from a single adaptive local starting point that synthesizes their current context into plain-English daily action cards, plus a preview-first Hybrid/Manual-mode helper that turns any struggle into SiOS's signature *"Is this what you wanted to do?"* confirmation card without ever mutating files or settings silently.

## Decision
1. **Adaptive Today Hub & Hybrid Assist Engine (`src/sios/core/smart_home_hub.py`):**
   - Stores user-pinned custom quick actions (max 20) and dismissed suggestion IDs (max 50) in `SIOS_HOME/smart_home_hub.json` using atomic `0o600` writes with secret-pattern scrubbing.
   - `build_today_hub(sios_home)` performs a fast, 100% local, zero-cloud, read-only synthesis of Session Continuity, Focus Shield, Quick Notes, pinned Apps, Personal Habits, and lightweight Battery/Thermal/Startup pulse to produce 3–6 prioritized plain-English action cards.
   - `suggest_hybrid_assist(context_hint, mode, sios_home)` maps everyday Manual/Hybrid-mode struggles (documents/PDFs, PDF merge/split, full disk/duplicates, slow PC/battery/thermals, Windows apps & PC games, undo/Rewind Hub, session continuity, archives, conversions/renames, Focus Shield, notes) to preview-first (`preview_only=True`, `mutating=False`) *"Is this what you wanted to do?"* confirmation cards, with a jargon-free fallback.
   - Adaptation controls: `add_quick_action`, `remove_quick_action`, `dismiss_card`, and `reset_dismissed_cards`.
2. **Authenticated API & Lazy Breath UI:**
   - Adds `GET /api/home/today`, `POST /api/home/assist`, `POST /api/home/quick-action`, and `POST /api/home/dismiss` behind loopback + `X-SiOS-Token` auth (`src/sios/ui/smart_home_api.py` + `web_shell.py`).
   - Adds a lazy, DOM-only `#cc-today-hub-card` inside the existing **Health & Activity** tab (12 top-level tabs unchanged, 0 eager `/api/home/*` fetches on initial load, 0 `innerHTML` with API data).
3. **Lazy CLI, Chat Router & 22nd Orchestrator Capability:**
   - Adds lazy `sios today [--json]` and `sios assist <hint> [--mode hybrid|manual|talk] [--json]` subcommands keeping CLI import latency well below 80 ms.
   - Wires read-only/preview routes in `chat_router.py` and registers `smart_home_hub` as the 22nd capability in `human_orchestrator.py`.

## Consequences
- Users get a calm, privacy-first local landing hub that adapts to their real current work context and offers safe, preview-first Hybrid Assist guidance.
- Zero cloud calls, zero telemetry, zero silent mutations, and zero regressions to the 12-tab Breath UI or CLI startup budget.
