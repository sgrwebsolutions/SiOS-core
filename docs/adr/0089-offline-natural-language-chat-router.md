# ADR 0089: Offline-Capable Natural-Language Chat Router for the Breath Evolved Glass Bar

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

The central Breath Evolved glass bar ("What do you want to do today?") sent every message to a small set of legacy keyword checks and then to the Agent. Without a local LLM running, everyday requests such as "check my system health", "show my privacy receipt" or "can I run Cyberpunk 2077" could not answer with live subsystem data, even though the Control Center tabs already expose that data through read-only APIs.

## Decision

1. **Modular router (`src/sios/core/chat_router.py`):**
   - `route_chat_message(text, base_dir=..., lang=..., lan_url=...)` returns a `ChatRouteResult(handled, reply, intent, suggested_tab, data)`.
   - Deterministic, offline intent matching for: system health / watchdog, privacy receipt + `/proc/net` kernel network monitor + sealed-key counts, games compatibility (local signed ProtonDB dataset with `online=False`, anti-cheat verdict, dry-run recipe plan, never installing stores), Smart Files FTS5 search, Rewind timeline and read-only restore preview, phone pairing (real ISO/IEC 18004 QR with short code and expiry), adaptive memory (remember, secret rejection, habits, search), Focus/Gaming/Normal workspace modes, Self-Improvement Lab status and Safe Signed Updates status.
   - Unmatched messages return `handled=False`.

2. **Preview-only handling of destructive requests:**
   - "clean up my downloads", "rewind my last change", "run a backup", "wipe my memory", "clear my clipboard", "rollback ...", "delete ... app" and "sync offline queue" only return a read-only preview or status, marked `read_only: true` and `mutated: false`, and state that the explicit two-step confirmation in the matching Control Center tab is required.
   - "remember that ..." stores through `AdaptiveMemoryStore.upsert_item`, whose secret scrubbing raises `SecretRejectedError` for passwords, API keys, SSH key paths, bearer tokens and seed phrases; rejected text is never stored.
   - No router path performs outbound network calls, so Local-mode hard blocks stay intact.

3. **Wiring (`src/sios/ui/web_shell.py`):**
   - `WebShellBridge.handle_chat` keeps the legacy Manual Mode and Back to Breath checks first, then calls the router. Handled intents return `reply`, `intent`, `suggested_tab` and `data`; game compatibility keeps the legacy `action: show_card, card: games` contract and self-improvement status keeps `card: self_improve`.
   - Unhandled messages continue through the existing keyword checks and Agent pipeline unchanged.
   - `BreathShellServer.start` records the bound LAN URL so chat-generated pairing QR codes point at the running shell.

## Verification

- `tests/test_chat_router.py`: unit tests for every intent category, secret rejection, preview-only destructive requests, unmatched fallthrough, live HTTP `POST /api/chat` checks (including legacy actions), and Headless Chrome typing "check my system health" and "can I run Cyberpunk 2077" into the glass bar at 1440x900, 1024x768 and 390x844.
