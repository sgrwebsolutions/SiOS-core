# ADR 0090: Chat Deep-Link Pills and Pick Up Where I Left Off Session Continuity in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

The offline chat router (ADR 0089) already returns a `suggested_tab` with each routed reply, but the Breath Evolved glass bar ignored it, so users had to find the matching Control Center tab by hand. "Pick Up Where I Left Off" (`src/sios/resume/`, ADR 0049) recorded and restored sessions through the CLI and GTK card, but had no live API or card in the Breath Evolved Control Center.

## Decision

1. **One-click chat deep-link pills (`src/sios/ui/web/index.html`):**
   - After `POST /api/chat`, a reply carrying a `suggested_tab` renders a subtle frosted-glass `Open <Tab Label>` pill under the reply text.
   - `suggested_tab` is validated against an explicit allowlist of real tab ids (`health`, `privacy`, `apps`, `ants`, `files`, `rewind`, `models`, `backup`, `memory`, `self-improve`, `games-devices`, plus the router alias `games` -> `games-devices`). Unknown values render no pill.
   - Clicking the pill calls `window.__siosControlCenter.openTab(tabId)`, which opens the drawer and switches to that tab so it lazy-loads its live data (ADR 0088).
   - All DOM is built with `createElement` / `textContent` / `replaceChildren`; no `innerHTML`, no external CDNs. The canvas stays clean and the drawer closed on load.

2. **Resume API (`src/sios/ui/resume_api.py`, wired in `src/sios/ui/web_shell.py`):**
   - `GET /api/resume/live` returns the real saved snapshots from the shared `<base_dir>/resume` `SessionStore` (newest first, zero fake entries), with linked workspace name/notes, active mode, recording state and the last resumed marker.
   - `POST /api/resume/capture` records the real current local session (X11 windows, terminal cwds, Wine sessions, LibreOffice documents) and returns an honest receipt; paused/disabled recording returns HTTP 409.
   - `POST /api/resume/restore` is fail-closed: a missing `approval_token` (including blind `confirmed: true`) is rejected with HTTP 403, `confirmed: true` is required, and the single-use token must be bound to action `resume_restore` and the exact `snapshot_id` in `WebConfirmationStore`. A scoped single-approval `PermissionBroker` then authorizes the action. The restore computes the session's item list and records it as the active resumed session (`resume/last_restored.json`). The HTTP server never launches desktop processes (`apps_launched: []`); launching stays with the desktop resume card / CLI `--launch`.
   - Secret-folder hard-deny: documents, terminal cwds, Wine prefixes and `file://` tab URLs inside secret locations (`.ssh`, `.gnupg`, `.aws`, `.kube`, key stores, credential files) and private/incognito windows are excluded from capture and from every response. When anything was excluded, the topic and summary are rebuilt from the filtered view so excluded names never leak.

3. **Chat router (`src/sios/core/chat_router.py`):**
   - "pick up where I left off", "what was I working on", "resume my last session" (and close variants) return a read-only summary of the latest saved session with `suggested_tab="rewind"`. Chat never restores a session.

4. **Control Center card (`src/sios/ui/web/control_center.js`):**
   - The `Rewind & Focus` tab gains a `Pick Up Where I Left Off` card listing saved sessions, with `Save current session` and a two-step confirmed `Resume session` button (frosted-glass confirmation modal, single-use action+target token).

## Verification

- `tests/test_resume_and_chat_deeplinks.py`: live HTTP checks for `/api/resume/live`, `/api/resume/capture`, secret/private exclusion, blind restore denial (HTTP 403), wrong-action token denial, two-step confirmed restore, single-use replay denial and unknown snapshot 404; chat router read-only resume phrases with `suggested_tab="rewind"` and no state mutation; Headless Chrome at 1440x900, 1024x768 and 390x844 typing "can I run Cyberpunk 2077", verifying the `Open Games & Devices` pill, clicking it and verifying the drawer opens on `Games & Devices` with live data, plus the resume card save/confirm flow and the resume chat pill, with 0 console errors, 0 page errors and 0 horizontal overflow.
