# ADR 0082: Two-Step Interactive Confirmation Modal & Action-Bound Single-Use Tokens

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Protected Breath Evolved shell endpoints (`POST /api/rewind/restore`, `POST /api/files/cleanup-apply`, `POST /api/files/cleanup-undo`, `DELETE /api/apps/<id>`, and `POST /api/automations/run`) are gated fail-closed by `PermissionBroker`. When running `BreathShellServer` with its default `PermissionBroker(confirm=None)`, legitimate human clicks in the browser were blocked because there was no interactive browser confirmation flow wired into the broker.

## Decision

1. **In-Memory Action-Bound Single-Use Store (`src/sios/security/web_confirm.py`):**
   - `WebConfirmationStore` keeps all challenges and approval tokens strictly in memory under a `threading.Lock` (zero secrets written to disk).
   - `issue_challenge(action, target, summary, ttl_seconds=60.0)` creates a 256-bit `challenge_id` bound to `(action, target)` and a monotonic expiry deadline.
   - `approve_challenge(challenge_id)` verifies an unexpired, unapproved challenge and returns a fresh 256-bit single-use `approval_token`.
   - `consume_approval(approval_token, action, target)` uses constant-time `hmac.compare_digest`, validates expiry and exact `(action, target)` binding, and atomically deletes the token on first use (preventing replay and cross-action/cross-target reuse).
   - `deny_challenge(challenge_id)` cancels and removes the pending challenge.
   - Every issued, approved, denied, consumed, and rejected event is logged (without secrets) into `PermissionBroker`'s audit log (`$SIOS_HOME/security/broker_decisions.jsonl`).

2. **Breath Evolved HTTP & Broker Wiring (`web_shell.py`, `files_api.py`, `rewind_workspace_api.py`):**
   - Added `POST /api/confirm/challenge`, `POST /api/confirm/approve` (requires `X-SiOS-Confirm: 1` + same-origin/loopback check), and `POST /api/confirm/deny`.
   - All five protected endpoints accept an optional `approval_token` (via `X-SiOS-Approval-Token` header or JSON body). When a valid single-use token is consumed for that exact `(action, target)`, a single-use approving callback is passed to `PermissionBroker` so the decision is still audited through the broker.
   - Blind `confirmed: true` requests without a valid token remain 100% fail-closed (HTTP 403) on the default server; invalid, expired, replayed, or mismatched tokens always fail closed with HTTP 403.

3. **Frosted-Glass Interactive Modal (`index.html`, `control_center.css`, `control_center.js`):**
   - Added an accessible frosted-glass confirmation dialog (`role="dialog"`, `aria-modal="true"`, `Esc` to cancel, zero `innerHTML` with API data, hidden on load).
   - Wired all five protected UI actions (Rewind Restore, Cleanup Apply, Cleanup Undo, Automation Run, and Local App Delete) through the two-step challenge/approve modal.

## Verification

- `tests/test_web_confirmation_flow.py`: unit tests for `WebConfirmationStore`, live HTTP fail-closed and two-step approval tests across all five endpoints on the default server, and 3-viewport Headless Chrome end-to-end tests (desktop 1440x900, tablet 1024x768, mobile 390x844) with 0 console and 0 page errors.
