# ADR 0188: Adaptive verification on the live Ants update path (Upgrade 113)

## Status

Accepted.

## Context

Upgrade 110 (ADR 0186) added adaptive verification in `src/sios/ants/adaptive_quorum.py`: Bootstrap/Growing/Mature phases with hysteresis, maintainer co-signature in Bootstrap, per-tier seals, staged rollout (10% -> 50% -> 100%) and automatic rollback. It was a library only. The live Ants path (`sios ants pull`, `node.apply_sealed`, status, bulletin, impact, opener recipes, the simulation) still decided seals with the old `quorum.cell_status` rule (weak + mid + strong).

## Decision

1. New glue module `src/sios/ants/adaptive_live.py`:
   - `detect_phase` builds the network snapshot from distinct authors in the local shared log (packet day = first/last seen, coarse network prefixes observed locally from the P2P daemon and stored only on this computer) and keeps the previous phase in `adaptive_phase.json` for hysteresis.
   - `live_cell_status` evaluates every improvement and recipe with `evaluate_adaptive_seal`. Trusted maintainer keys come from `sios.updates.tuf.DEFAULT_RELEASE_ROOT_KEYS`.
   - Maintainer co-signatures travel as a new signed packet type `cosign` whose body holds the co-signature object; incoming verification requires the co-signature to be made by the packet author. It only counts if that author is a trusted maintainer key.
   - `rollout_manager` rebuilds staged rollout waves per (packet, tier) from signed post-apply verification reports (`post_apply: true`) in the log plus this computer's own local reports. Any regression report halts that tier.
   - `apply_live` applies only sealed improvements for this computer's tier, inside the current rollout cohort, after a local sandbox re-test, through `apply_packet_with_auto_rollback`. Post-apply results are kept locally and, for Full ants only, published as a privacy-allowlisted verification report.
2. `node.apply_sealed` (used by `sios ants pull`) now calls `apply_live`. The P2P daemon `AntsNode` gains `adaptive_status()` and `apply_adaptive(root, tier=...)`, which refuse when the node is off or in local mode; receive-only nodes apply but publish nothing.
3. Incoming verification (`verify_incoming.py`) enforces the adaptive privacy allowlist on verification packets and validates `cosign` packets.
4. Status: `sios ants status`, `sios ants log`, pull output, bulletin references, impact/honey, opener recipe lookup, the simulation, the Control Center Ants & Power tab (`/api/ants/live` field `adaptive_verification`) and the weekly privacy receipt all use the adaptive status.
5. The old quorum is called in production only by `adaptive_live._fallback_status`, used when the phase cannot be determined (for example a corrupt stored phase). The fallback never marks anything sealed.
6. Recipes are judged by the same adaptive rules (they carry no files, so they cannot touch the protected core; recipe content is still checked by the recipe verifier).

## No maintainer keys yet

`DEFAULT_RELEASE_ROOT_KEYS` is empty until the release key ceremony (deferred; no keys were created). In Bootstrap, which is where a small network stays, a seal requires a co-signature from a trusted maintainer. With no trusted keys, **no Ants improvement or recipe can be sealed or applied**. Status output says: "No maintainer keys are configured yet (release key ceremony pending), so Bootstrap cannot seal any Ants improvement: nothing from Ants is applied." This is intentional fail-closed behaviour.

## Consequences

- Protected core refusal remains in every phase; Ants remains opt-in and off by default.
- Existing tests that relied on old-quorum sealing now add a maintainer co-signature with a test-only trusted key and healthy post-apply reports; the simulation now expects the fail-closed Bootstrap result.
- Limits: bees count as reputation-aged only 7 days after their first packet, so a fresh network is Bootstrap. Sustained-diversity days for Mature are not tracked yet (kept at 0), so Mature is not reachable yet. Network prefixes are only known for authors whose packets arrived over the P2P daemon. Local post-apply measurement compares the lab workload score and sandbox tests before and after applying.
