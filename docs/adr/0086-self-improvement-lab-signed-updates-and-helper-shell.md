# ADR 0086: Live Self-Improvement Lab, Safe Signed Updates & Manual-Mode Helper in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

SiOS already has working local subsystems for the Self-Improvement Loop (`src/sios/self_improve/`), Safe Signed Updates with Ed25519 TUF metadata (`src/sios/updates/`), and the Manual-Mode Struggle Helper (`src/sios/helper/`), but Breath Evolved lacked a live, fail-closed Control Center surface to inspect and operate them safely. In addition, the legacy `POST /api/self-improve/rollback` route in `src/sios/ui/web_shell.py` was not gated by `PermissionBroker` + `WebConfirmationStore`, and `build_parser()` in `src/sios/cli.py` exceeded the 250-line function modularity ceiling.

## Decision

1. **Modular API (`src/sios/ui/self_improve_api.py` + `src/sios/ui/web_shell.py`):**
   - `GET /api/self-improve/live`: surfaces real settings, `bwrap` sandbox availability, cooldown status, pain points, rollback readiness, and recent improvement ledger entries directly from `src/sios/self_improve/`.
   - `POST /api/self-improve/settings`: atomically updates `paused`, `approval_required`, and `share_via_ants`, rejecting safety-invariant bypass keys (HTTP 403) and hard-blocking `share_via_ants: true` in Local mode (HTTP 403).
   - `POST /api/self-improve/cycle` and `POST /api/self-improve/rollback`: strictly fail-closed gated by `PermissionBroker` + `WebConfirmationStore` single-use action+target-bound `approval_token`, rejecting blind `confirmed: true` requests with HTTP 403.
   - `GET /api/updates/status` and `POST /api/updates/verify`: live update readiness (version, privacy mode, anchored Ed25519 TUF root, staged bundles, Rewind + A/B rollback readiness) and read-only symlink-safe Ed25519 + SHA-256 verification that fails closed on unsigned, tampered, or missing-root bundles.
   - `GET /api/helper/status` and `POST /api/helper/toggle`: live opt-in toggle and privacy receipt summary for the Manual-Mode Struggle Helper (in-memory only, sensitive windows redacted, 0 cloud bytes).

2. **Breath Evolved `Self-Improve` Tab (`index.html`, `control_center.js`):**
   - Added on-demand inside the Control Center drawer (default canvas remains clean and drawer stays closed on load).
   - Zero `innerHTML` with API data (`createElement` / `textContent` / `replaceChildren` only) and zero external CDNs.
   - Sandboxed cycle and rollback buttons use the interactive two-step frosted-glass confirmation modal.

3. **CLI Hygiene (`src/sios/cli.py`):**
   - Split `build_parser()` into `_register_core_subparsers`, `_register_runtime_subparsers`, and `_register_module_subparsers` so every function in `src/sios/cli.py` is <= 250 lines with identical CLI behavior.

## Verification

- `tests/test_self_improve_updates_shell.py` validates live HTTP endpoints, Local-mode Ants hard-block, blind confirmation rejection (HTTP 403), two-step confirmed cycle & rollback, Ed25519 TUF valid/tampered/unsigned/symlink verification, Manual-Mode Helper toggle, AST function-length hygiene, and live Headless Chrome rendering across desktop (1440x900), tablet (1024x768), and mobile (390x844) viewports with 0 console/page errors and 0 horizontal overflow.
