# ADR 0186: Ants Adaptive Proof of Verification & Staged Rollout (Upgrade 110)

## Status

Accepted

## Context

In early beta testing with a small number of real users, requiring all 3 hardware tiers with multiple independent peers per tier prevents early testers from sealing legitimate improvements, while blindly lowering the quorum would let a single person with 3 VMs forge consensus. At the same time, a fix tested only on mid and strong PCs should not be pushed to weak PCs before a weak PC confirms it, and even sealed improvements should roll out gradually with automatic rollback on regression.

## Decision

1. **Adaptive Quorum State Machine (`src/sios/ants/adaptive_quorum.py`)**:
   - Counts distinct, reputation-aged bees seen within the recent window (`snapshot_from_bees`).
   - Three phases with configurable thresholds, hysteresis, and automatic fail-closed step-down:
     - **Bootstrap (< 20 active bees):** >= 2 independent bees on >= 2 distinct hardware tiers, 0 harm reports, **plus** a verified trusted maintainer Ed25519 co-signature over `packet_id`.
     - **Growing (20–200 active bees):** all 3 tiers (`weak`, `mid`, `strong`), >= 2 bees per tier, diverse network prefixes (coarse `/16` buckets with per-prefix cap), 0 harm reports.
     - **Mature (> 200 active bees with sustained diversity):** percentage-based quorum + prefix diversity, 0 harm reports, no maintainer co-sign required for small non-core changes.
   - Any detected attack or split-view immediately steps down to `bootstrap`.
2. **Per-Tier Applicability**:
   - `evaluate_adaptive_seal` outputs `sealed_tiers` and `waiting_tiers`.
   - `applies_to_tier(seal_result, tier)` ensures a bee only applies a sealed packet if its own hardware tier verified it.
3. **Staged Rollout + Automatic Rollback**:
   - `StagedRolloutManager` uses deterministic hashing (`rollout_bucket(bee_id, packet_id)`) to roll out in waves (`10% -> 50% -> 100%`) per `(packet_id, tier)`.
   - Widening requires healthy post-apply metrics; any regression halts the rollout and `apply_packet_with_auto_rollback` restores the local pre-apply snapshot via `sios.improve.rollback_to` and records the rollback in `sios.journal`.
4. **Strict Privacy Allowlist & Weekly Privacy Receipt**:
   - Verification reports are restricted to `ALLOWED_VERIFICATION_BODY_KEYS` (test scores, timing, hardware tier, worked/didn't) and scanned for PII/injections before acceptance.
   - `ants_privacy_receipt_section` includes `adaptive_quorum` summary fields in the signed Weekly Privacy Receipt. Ants remains opt-in and off by default.
5. **Protected Core Invariant Unchanged**:
   - Any packet touching paths outside `src/sios/lab/` and `src/sios/skills/` (boot, chat, voice, UI, installer, self_improve) is rejected in every phase including `mature`.
6. **P2P Incoming Improvement Bugfix**:
   - Fixed `src/sios/ants/verify_incoming.py` where `static_checks(packet)` returned `(True, "")` and was evaluated as truthy instead of unpacking `ok_static, why_static`.

## Consequences

- Early beta testers can safely verify and roll out non-core improvements without Sybil risk, and the verification bar tightens automatically as the network grows.
- Unverified hardware tiers never receive untested improvements.
- Post-apply regressions automatically roll back locally and stop wider propagation.
- Existing `sios.ants.quorum` APIs remain backwards-compatible.
