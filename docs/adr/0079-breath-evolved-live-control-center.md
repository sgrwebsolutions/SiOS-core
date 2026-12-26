# ADR 0079: Breath Evolved Live Control Center & App Forge UI Integration

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Upgrades 1–3 (ADRs 0076, 0077, 0078) added honest, live backend APIs to the Breath Evolved local shell (`src/sios/ui/web_shell.py`):

- `GET /api/watchdog` — real Linux `/proc/meminfo`, `statvfs`, `/proc/loadavg`, thermal sensor, and service probes
- `GET /api/activity` — chronological feed combining PermissionBroker decisions, Rewind checkpoints, watchdog events, and self-improvement journal entries
- `GET /api/privacy/live` — real `/proc/net/*` socket audit, current mode, and sealed vs plaintext key counts
- `GET /api/apps` and `POST /api/apps/create` — Sandboxed Local App Forge with fail-closed Bubblewrap verification and Ed25519 manifest signing
- `GET /api/ants/live` — encrypted P2P Ants Hive chain height, peers, sync cursor, and quarantine state
- `GET /api/power/live` — multi-node Borrow-Power job counts, verified credits, attestation, and worker quarantine state

We needed to surface all of these live feeds in the Breath Evolved web UI while preserving the serene, airy default landing canvas (iridescent glass orb + central glass bar) with zero clutter, zero external CDNs, and XSS-safe DOM rendering.

## Decision

1. **On-Demand Frosted-Glass Control Center Drawer (`src/sios/ui/web/control_center.css`, `src/sios/ui/web/control_center.js`):**
   - Added a single subtle `Control Center` glass pill button to the topbar and `Ctrl+K` / `Cmd+K` (toggle) + `Esc` (close) keyboard shortcuts.
   - The drawer is hidden by default (`hidden`, `aria-hidden="true"`, `display: none`) so the default landing view remains completely untouched.
   - Organized live telemetry into 4 focused tabs: **Health & Activity**, **Privacy & Kernel**, **Local Apps** (with inline "Ask for an app" form and one-click `/apps/<app_id>/` launch links), and **Ants & Power**.
   - Built all DOM updates exclusively with `document.createElement`, `textContent`, and `replaceChildren` (zero `innerHTML` / `document.write` / `eval` sinks) and validated `/apps/` URLs before setting `href`.
   - Wrapped every `fetch` call in graceful honest error handling so backend failures render inline status banners rather than fake numbers or uncaught errors.

2. **Safe Static Serving for `/web/*` (`src/sios/ui/web_shell.py`):**
   - Added `/web/<filename>` serving from `WEB_DIR` with symlink and path-traversal rejection and security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`).
   - `pyproject.toml` already packages `ui/web/*` under `[tool.setuptools.package-data]`.

3. **Headless Chrome Verification (`tests/test_breath_live_panels.py`):**
   - Verifies zero external CDN URLs, zero unsafe DOM sinks, and path-traversal rejection.
   - Drives real headless Chrome via CDP across desktop (1440×900), tablet (1024×768), and mobile (390×844) viewports, verifying zero console/page errors, clean default landing view with zero horizontal overflow, live data population across all 6 endpoints, tab navigation, and end-to-end inline App Forge creation.

## Consequences

- Users can inspect real OS health, kernel network privacy, forged local apps, Ants Hive sync, and Borrow Power live on demand without cluttering the Breath Evolved home canvas.
- Every metric is backed by live backend probes with honest empty/error states and strict XSS safety.
