# ADR 0029: Real End-to-End Self-Improvement Loop

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0004 (Local vs Connected Modes), ADR 0005 (Sandbox, Measure, Rollback), ADR 0007 (Protected Core), ADR 0022 (Tier B Sandboxed Recipes), ADR 0028 (Ants v2 Privacy Ledger)

## Context

SiOS previously had a skeleton demo improvement cycle (`src/sios/improve.py`) that only patched a single demo workload on demand. To fulfill the core SiOS vision—an OS that safely adapts to its hardware and user without ever risking boot or conversation—we need the full loop running end-to-end:

`observe → propose → test in isolation → measure → apply or reject → watchdog → log`

Reliability, rollback, and user control must always come before autonomy.

## Decision

We implement the real self-improvement loop under `src/sios/self_improve/` while keeping `src/sios/improve.py` backward-compatible:

1. **Observe (`observe.py`):** Local private telemetry store (`$SIOS_HOME/telemetry/events.jsonl`) recording 9 operational signal types (`goal_failure`, `goal_retry`, `slow_step`, `user_cancel`, `user_undo`, `helper_event`, `app_crash`, `launch_time`, `comfort_breach`). Every string and metadata field is strictly redacted (home paths, usernames, emails, IPv4s, tokens, URL query strings, sensitive keys) and capped by a bounded ring buffer (default 1,000 events / 512 KB).
2. **Propose (`propose.py`):** Aggregates signals into ranked `PainPoint`s and generates typed `ImprovementCandidate`s using existing machinery: Tier A/B sandboxed script recipes, alternate install/opener paths (`$SIOS_HOME/recipes/learned/`), safe tuning tweaks (`$SIOS_HOME/tuning.json` allowlisted keys), lab/skill code patches, Brain Scout model switches, and (only in `connected` mode with Ants enabled) incoming verified Ants improvements. Background runs are rate-limited (`max_cycles_per_hour`, per-fingerprint cooldown) and idle-gated via `ComfortGate`.
3. **Test in Isolation & Protected-Core Guard (`guard.py`, `sandbox_test.py`):**
   - Hard static guard blocks all boot paths (`/boot`, `/efi`, `/etc/fstab`, GRUB, initramfs, systemd), chat/CLI (`agent.py`, `cli.py`), voice (`voice/`), UI (`ui/`), installer (`install/`), recovery (`core/`), rollback snapshots, and the improvement loop itself (`improve.py`, `self_improve/`).
   - Script recipes run through Tier A static safety checking + Tier B `bwrap` OS sandbox.
   - Code patches run in an isolated temporary worktree against invariant unit tests.
   - Incoming Ants fixes are re-verified via `verify_incoming_packet`.
4. **Measure (`measure.py`):** Repeated trials (default `N=3`) comparing baseline vs candidate with median/mean/stddev and pooled standard error significance checking, minimum effect-size thresholds, and strict primary + secondary regression rejection.
5. **Apply, Watchdog & Rollback (`apply.py`, `loop.py`):**
   - Respects `local` vs `connected` mode, user `paused` toggle, and `approval_required` pending queue.
   - Creates a byte-for-byte atomic snapshot (plus optional btrfs snapshot) before every apply, then writes via temp file + `os.replace`.
   - Runs a post-apply **Health Watchdog** (verifying core chat/CLI/voice/recovery imports + candidate probe). Any failure triggers an immediate **automatic rollback** and logs `auto_rolled_back`.
   - One-command rollback (`rollback_last_improvement`) is available via CLI (`sios improve --undo`), chat (EN/FR/RU), and Settings.
6. **Human-Readable Journal & Opt-In Ants Sharing (`journal.py`):**
   - Plain-language journal (`$SIOS_HOME/improve/journal.jsonl`) accessible via chat ("what did you improve?", "qu'as-tu amélioré ?", "что ты улучшил?", "undo last improvement" / FR / RU), CLI (`sios improve --journal`), and the Breath evolved Settings drawer.
   - Optional opt-in sharing (`share_via_ants=True` + Ants `full`) validates outbound packets through `sios.ants.schema` and logs exact wire bytes in `PrivacyLedger`.

## Consequences

- SiOS can observe real friction, propose fixes, prove them in isolation across repeated trials, and apply them safely with instant or automatic rollback.
- Boot, chat, voice, UI, and recovery can never be touched by self-modification.
- Users stay in full control (pause, ask-first approval, inspect journal, undo last improvement, local-only by default).
