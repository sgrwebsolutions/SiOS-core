# ADR 0041: Stage B — Ants Chain (Peer-Attested Update Blockchain)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Once many independent SiOS computers run in the wild, updates should not depend on a central repository or single organization — without introducing energy-wasting proof-of-work mining or compromising privacy or safety.

## Decision
1. **Zero-mining replicated ledger (`src/sios/updates/chain.py`):**
   - Hash-chained `UpdateBlock`s record accepted content-addressed `unit_ids` plus signed peer `Attestation`s ("tested OK on hw class X").
2. **Sybil-resistant diverse attestations:**
   - Every attestation requires a valid Ed25519 signature, lightweight anti-spam PoW nonce, minimum peer reputation and age, a strict `/16` subnet dominance cap (`max_per_subnet16`), and minimum distinct ASN diversity (`min_distinct_asns`).
   - Privacy: attestations contain only coarse hardware class (`weak`|`mid`|`strong`), coarse `/16` bucket, and numeric score delta, scrubbed via `sios.ants.scrub.privacy_findings`.
3. **BFT-ish finality & fork choice:**
   - Each block requires ≥ `k` diverse valid attestations.
   - Fork choice selects the valid chain with the highest cumulative valid attestation weight, breaking ties by longest valid chain, then lowest tip hash.
   - *Honest limits:* This is asynchronous BFT-ish finality assuming an honest diverse majority of attested peers; under a severe partition or >1/3 diverse-ASN collusion, nodes detect forks/anomalies and fall back via ADR 0042.
4. **Opt-in peer proposals & Universal Safety Gate:**
   - Nodes may propose locally learned recipes/skills only if explicitly opted in.
   - Every node still runs its own local Safety Gate & sandbox regardless of consensus — malicious units are always rejected.
