# ADR 0102: Plain-English Personal Shortcuts & First-Week Adaptation Digest

## Status
Accepted (Upgrade 28)

## Context
SiOS aims to feel like a helpful companion that adapts naturally to each user within a week, while keeping technical complexity hidden. Users should be able to teach their PC recurring multi-step routines in plain English (*"whenever I say morning setup, switch to hybrid mode and check system health"*) and see a clear, 100%-local summary of how SiOS has adapted to their habits — without ever exposing raw shell scripting or cloud telemetry.

## Decision
1. **Allowlisted Personal Shortcuts (`src/sios/core/human_shortcuts.py`):**
   - Persist shortcuts atomically in `SIOS_HOME/human_shortcuts.json` via `write_atomic_json`.
   - Enforce a strict 5-action allowlist: `set_interface_mode` (`talk`|`hybrid`|`manual`), `set_tune_profile` (`eco`|`balanced`|`full`), `health_summary` (read-only), `compat_check` (read-only), and `plan_preview` (dry-run only; never silently mutates files).
   - Reject arbitrary shell commands, `sudo`, and secret or hidden paths (`~/.ssh/*`, `~/.config/*`, `.env`, etc.) with plain-English explanations.
2. **First-Week Adaptation Digest (`build_first_week_digest`):**
   - 100% local, zero telemetry. Summarizes current interface mode, PC power profile, saved/favorite shortcuts, and local task plan count in 3–4 plain-English sentences.
3. **Breath Shell API & Compact Lazy UI (`src/sios/ui/shortcuts_api.py`, `web_shell.py`, `index.html`, `control_center.js`):**
   - Expose `GET /api/shortcuts/list`, `POST /api/shortcuts/save`, `POST /api/shortcuts/run`, and `POST /api/shortcuts/delete` (requiring two-step `WebConfirmationStore` approval) behind `X-SiOS-Token`, Host/Origin, and `127.0.0.1`-only checks.
   - Render a lazy-loaded **My Shortcuts & Adaptation** card inside the existing `Rewind & Focus` tab using safe DOM APIs only (zero `innerHTML`, zero eager fetches on page load, zero new top-level tabs).
4. **CLI & Offline Chat Router:**
   - Add lazy `sios shortcut list|save|run|delete|digest [--json]` in `src/sios/cli.py`.
   - Add offline chat intents in `src/sios/core/chat_router.py` placed ahead of mode/tuner routers so shortcut-saving sentences are never misrouted.

## Consequences
- Users can teach and trigger personal multi-step routines in one sentence with zero shell risk.
- All Audit 1–4 security invariants (allowlists, secret-path blocking, two-step destructive confirmation, `X-SiOS-Token`, `127.0.0.1`-only binding, SHA-256 protected-core manifest) remain enforced.
