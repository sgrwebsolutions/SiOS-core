# ADR 0050 — Weeks Offline, Then Catch Up (Field Engineer & Metered-Link Resilience)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Field engineers and remote workers spend 4–8 weeks offline or behind expensive, slow, data-capped satellite links (ship VSAT, remote Starlink, port Wi-Fi, phone tethering). Standard OS updaters either fail catastrophically after weeks offline (expired metadata, broken mirrors) or burn the user's entire satellite quota on non-essential downloads.

## Decision
Implement **Weeks Offline, Then Catch Up** (`src/sios/offline/`):

1. **Offline Readiness Planner:** Before departure (*"I'm going to sea for 6 weeks"*), `prepare_offline_plan()` estimates pending signed updates, local package caches (drivers, codecs, apps), local AI brain/templates, offline Kiwix ZIM docs for user topics, and optional maps — always asking before big downloads (`>= 100 MB`).
2. **Offline Goal Queue & Ship LAN Cache:** Core features keep working 100% offline. Internet-dependent goals are saved to an atomic queue (`OfflineGoalQueue`) with priority order (`security` > `user_goal` > `delta` > `optional`). Multiple SiOS PCs on the same ship discover each other over local LAN (`_sios-ants._tcp.local.`) and share content-addressed update/doc caches at zero satellite cost (`LanCachePeerServer`).
3. **Chunked Binary Deltas & Resumable Metered Transfers:** `compute_chunked_delta()` / `apply_chunked_delta()` build compressed content-addressed chunk diffs (typically >90% smaller than full images). `resumable_download()` supports exact `.part` byte-range resume after mid-transfer drops, kbps throttling (e.g. 256 kbit/s VSAT), and strict weekly data-budget enforcement.
4. **Safe Long-Absence TUF Recovery:** After 6+ weeks offline, local `timestamp`/`snapshot`/`targets` caches are expired. `verify_catchup_tuf()` recovers cleanly by verifying freshly fetched higher-version signed metadata against the still-valid `trusted_root` at current UTC time, while **strictly rejecting freeze attacks** (expired incoming timestamps) and **rollback attacks** (non-monotonic versions).

## Consequences
- SiOS remains genuinely useful for weeks at sea and catches up gently on metered satellite links without ever weakening TUF signed-update security.
