# ADR 0097: Performance Diet & Safe Recovery in Breath Evolved

## Status
Accepted

## Context
The Weak-PC Performance Diet and hardware tier scaling (`sios.perf.profile`, ADR 0055)
and the safe recovery path (`sios.core.recovery.recover`, `sios.improve.rollback_last`,
the protected core list in `sios.protected`) were only reachable from the command line.
The Breath Evolved Control Center had no place to see the active tier and its budgets,
to produce a shareable diagnostic report that is safe to hand to someone else, or to
check and recover the protected core.

## Decision

### Backend: `src/sios/ui/perf_recovery_api.py`
- Each call binds `SIOS_HOME` to the shell's `base_dir` under a process-wide re-entrant
  lock and restores the previous value afterwards.
- `GET /api/perf/live` is read-only. It reads RAM from `/proc/meminfo`, the CPU count,
  root-disk rotation from sysfs and DRM GPU presence, then calls `build_diet_plan`.
  It returns the public tier (`floor` for the diet's `weak`, `mid`, `strong`) and label
  (`Floor` / `Mid` / `Strong`), the `PerfBudgets`, diet settings (animations derived from
  the UI style, worker concurrency, idle RAM ceiling, model tier guidance, renderer,
  zram and background services), and the live process RSS, Python version and OS summary.
  No benchmark or subprocess is run.
- `POST /api/perf/diagnostics` returns a read-only bundle with `tier`, `budgets`, `diet`,
  `rss_mb`, `protected_core_ok`, `snapshots_count`, `watchdog_status` and
  `privacy_scrubbed: true`. Every string and key passes through `sios.ants.scrub` plus
  extra patterns for bearer/basic credentials, password/token/API-key assignments, JWTs,
  IPv6 addresses, home paths and long hex secrets. Host name and home directory are
  included only in scrubbed form. Request body fields are ignored.
- `GET /api/recovery/live` lists every `CORE_RELATIVE_PREFIXES` entry from
  `sios.protected` relative to the project root with a live status (`ok`, `missing`,
  `unreadable`), improvement checkpoints under `SIOS_HOME/snapshots`, the latest
  checkpoint, and recovery / chat-recovery / safe-mode readiness.
- `POST /api/recovery/verify` runs the same read-only path check plus the recovery
  entry points (`sios.core.recovery.recover`, `sios.improve.rollback_last`,
  `sios.improve.latest_snapshot_id`, `sios.protected.is_core_path`) and returns
  per-path status and overall `healthy`.
- `POST /api/recovery/rollback` is fail-closed behind a single-use
  `WebConfirmationStore` token bound to action `recovery.rollback` and target
  `last_change`. Without a token it returns HTTP 409 with the challenge. A bad, expired,
  reused or differently bound token returns HTTP 403. A valid token runs
  `sios.core.recovery.recover()`, reports "nothing to roll back" gracefully, turns an
  unexpected failure into a structured HTTP 500, and writes a `recovery_rollback`
  journal entry.

### Control Center
- Two cards are added to the existing Health & Activity tab: **Performance Diet &
  Diagnostics** (tier badge, diet pills, live RSS, Generate Scrubbed Diagnostics shown
  with `textContent`) and **Safe Recovery & Protected Core** (health badge, protected
  path and checkpoint pills, Verify Core Integrity, and Rollback Last Change through the
  frosted-glass two-step confirmation modal).
- Both load only when the Health tab loads while the drawer is open. No new top-level
  tab is added, no `innerHTML` is used with API data, and the initial page load makes no
  Control Center fetches.

### Offline chat
- Read-only intents `performance_diet_status` ("performance tier", "hardware diet",
  "weak pc diet", "diagnostic report", "system diagnostics") and
  `safe_recovery_status` ("recovery status", "safe mode", "protected files",
  "protected core", "can sios recover") return a short summary and the allowlisted
  `health` deep-link pill. "rollback" keeps its existing self-improvement preview and
  "I wanna use the pc manually" still switches to Manual Mode.

## Consequences
- Tier, diet and recovery state are visible without leaving the shell.
- Diagnostic reports can be shared without exposing tokens, home paths, user names or IPs.
- Rollback from the Health tab cannot happen without the two-step confirmation.
