# ADR 0144: Offline Catch-Up Queue & Verifiable Weekly Privacy Receipt (Upgrade 68)

- **Status:** Accepted
- **Date:** 2026-12-28

## Context
Users who work offline for days or weeks need a calm way to queue deferred requests (app installs, local AI model refreshes, safe update checks, optional Hive syncs, or custom notes) and review them in one preview-only Catch-Up Plan upon reconnecting—without SiOS ever silently downloading, installing, or indexing credential paths. At the same time, users deserve an honest, cryptographically verifiable Weekly Privacy Receipt built strictly from real local files rather than marketing claims or fabricated counters.

## Decision
1. **Core engine (`src/sios/core/offline_catchup_receipt.py`):**
   - Persist local-only offline catch-up state in `SIOS_HOME/offline_catchup.json` (`0o600` permissions, atomic tempfile + `os.replace`, bounded to max 30 queued items and max 20 undo records).
   - Enforce `sios.security.guard.is_secret_path()` and secret-token scrubbing before storing any queued item; refuse secret paths with `queued=False, reason="secret_path_blocked"`.
   - Provide `queue_offline_item`, `mark_offline_since`, `mark_online_now`, `get_catchup_plan` (strictly `preview_only=True`, grouped by priority with safe preview steps), `dismiss_catchup_item`, `clear_catchup_queue`, and `undo_offline_catchup_action`.
   - Provide `build_weekly_privacy_receipt(days=7)` collecting strictly real local facts (`ants_p2p`, `local_inventory`, `guard_checks`, `guarantees`), computing a deterministic SHA-256 digest over canonical JSON, and `verify_privacy_receipt(receipt_dict)` to detect any tampering.
2. **Integrations:**
   - Register `offline_catchup` as the 24th Rewind Hub subsystem (`src/sios/core/rewind_hub.py`).
   - Register `offline_catchup.json` as the 14th allowlisted Personal Backup store (`src/sios/core/personal_backup.py`).
   - Wire NLU (`offline_catchup` + `privacy_receipt` phrases), `chat_router`, Command Palette (`"Offline catch-up plan"`, `"Weekly privacy receipt"`), lazy CLI (`sios catchup`, `sios privacy-receipt --verify`), authenticated Web API (`/api/catchup/summary`, `/queue`, `/dismiss`, `/clear`, `/api/privacy/receipt`, `/api/privacy/receipt/verify`), and lazy pure-DOM Breath UI cards (0 eager fetches on initial load, 12 tabs unchanged).

## Consequences
- Zero cloud telemetry, zero fabricated receipt counters, and zero background network mutations.
- Full reversibility via Rewind Hub and portability via Personal Backup.
- Protected core manifest regenerated and verified healthy.
