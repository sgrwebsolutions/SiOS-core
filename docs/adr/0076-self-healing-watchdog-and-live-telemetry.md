# ADR 0076: Live Self-Healing OS Watchdog, Agent Preview-Before-Doing Wiring & Honest Live Shell Telemetry

- **Date:** 2026-12-26
- **Status:** Accepted

## Context

Following the completion of the three audit remediation passes (ADRs 0073–0075), SiOS had crash-safe atomic persistence (`atomic.py`), a read-only Preview-Before-Doing engine (`preview.py`), a kernel-level network privacy monitor (`kernel_monitor.py`), and a fail-closed `PermissionBroker`. However, three gaps remained for autonomous local operation on everyday hardware:

1. No live OS health supervisor to detect RAM/disk/CPU/thermal pressure or service crash loops and perform bounded, auditable recovery.
2. `preview.py` was exposed via `/api/preview` but not yet wired directly into live `Agent` destructive file actions or `self_improve` apply paths.
3. The Breath Evolved shell lacked real-time, read-only endpoints for live watchdog telemetry, kernel network privacy + key sealing status, and a unified activity feed.

## Decision

1. **Live Self-Healing OS Watchdog (`src/sios/core/watchdog.py` + `sios watchdog` CLI):**
   - Collects real Linux telemetry directly from `/proc/meminfo`, `os.statvfs`, `os.getloadavg()`, `os.cpu_count()`, and `/sys/class/thermal/thermal_zone*/temp`, plus a pluggable service probe registry (`ollama`, `web_shell`, `rewind`, `ants`, `voice`).
   - Executes strictly bounded, cooldown- and retry-limited healing actions:
     - Disk pressure: safely reclaims only `$SIOS_HOME/cache` and `$SIOS_HOME/tmp` (never follows symlinks, never touches user data or sealed keys) and reports exact bytes reclaimed.
     - RAM pressure: computes and persists a model-tier step-down recommendation (e.g., `3b -> 1.5b`) and pauses background indexing via `$SIOS_HOME/watchdog/runtime_hints.json`.
     - Crash loops: tracks component failures within a sliding window (`>= 3` failures) and triggers a bounded Rewind rollback to the last known-good snapshot via `RewindBootWatchdog`, respecting `PermissionBroker` when attached and never modifying boot/chat core.
   - Persists all state atomically via `sios.core.atomic` and records an append-only, fsynced event log at `$SIOS_HOME/watchdog/events.jsonl`.
   - Exposed via `sios watchdog status [--json]` and `sios watchdog check [--heal] [--json]`.

2. **Preview-Before-Doing Wiring (`src/sios/agent.py`, `src/sios/security/broker.py`, `src/sios/self_improve/apply.py`):**
   - Added `Agent.preview_planned_changes(...)` and `Agent.apply_planned_changes(...)` backed by `build_file_preview` and `apply_preview`.
   - `Agent._run_tool(...)` automatically builds a read-only diff and Rewind readiness summary for `write_file`, `delete_file`, and `move_file` before `PermissionBroker` approval.
   - `PermissionBroker.authorize(...)` records an append-only JSONL audit trail at `$SIOS_HOME/security/broker_decisions.jsonl`.
   - `apply_candidate_with_watchdog(...)` computes a `build_file_preview` unified diff before mutating disk and logs it to `$SIOS_HOME/improve/previews.jsonl`.

3. **Honest Live Telemetry Endpoints (`src/sios/ui/web_shell.py`):**
   - `GET /api/watchdog`: live RAM/disk/CPU/thermal/service snapshot and recent watchdog events.
   - `GET /api/privacy/live`: live kernel socket table from `collect_kernel_network_snapshot()`, current local/connected mode, and `KeySealManager` envelope/plaintext counts.
   - `GET /api/activity`: unified chronological feed merging real `PermissionBroker` decisions, Rewind checkpoints, watchdog events, and self-improvement journal entries.
   - All endpoints return HTTP 500 with honest error payloads on subsystem failure—zero stubbed metrics or fake success responses.

## Consequences

- Weak or aging PCs gain automatic, auditable protection against disk-full crashes, RAM exhaustion, and self-improvement crash loops.
- Users and the Breath Evolved shell can inspect real unified diffs before destructive edits and verify real-time OS health, kernel network state, and security decisions.
