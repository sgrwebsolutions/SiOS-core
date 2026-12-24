# ADR 0042: Automatic Governance Transition (MOTHER_ONLY → HYBRID → ANTS_PRIMARY)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
SiOS must start safely with mother-repo signed updates today and transition automatically to decentralized Ants blockchain consensus once the peer network is demonstrably healthy — and automatically step back if the network shrinks or comes under attack.

## Decision
1. **Signed Governance Policy (`src/sios/updates/governance.py`):**
   - Measurable health thresholds (healthy attesters, sustained days, distinct `/16` subnets, distinct ASNs) and hysteretic fallback floors are signed directly into TUF `root` metadata.
2. **State machine:**
   - `MOTHER_ONLY`: requires maintainer k-of-n TUF signatures.
   - `HYBRID`: requires BOTH maintainer TUF signatures AND diverse Ants peer attestations (both logged).
   - `ANTS_PRIMARY`: Ants peer consensus suffices for non-core units; mother keys become just another signer.
   - **Hysteretic fallback:** shrinking below fallback floors steps back cleanly (`ANTS_PRIMARY → HYBRID → MOTHER_ONLY`); any split-view, fork, or attack triggers immediate fallback to `MOTHER_ONLY`.
3. **Protected Core Invariant:**
   - Protected core paths (boot, chat, voice, UI, installer, `self_improve`) NEVER accept Ants consensus alone — even in `ANTS_PRIMARY`, they require maintainer threshold signatures plus staged A/B and boot watchdog.
4. **Never silent + user-verifiable proof:**
   - Every state transition emits plain-language EN/FR/RU chat explanations.
   - `sios updates prove <unit>` shows TUF signatures, transparency log inclusion, diverse Ants attesters, and local sandbox/watchdog results in plain words.
