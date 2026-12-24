# ADR 0014: Ants v1 (formerly Hive v1) — integrated collective learning network

## Status

Accepted and implemented (milestone 5). See [docs/ANTS.md](../ANTS.md).

## Context

Hive v0 ([ADR 0012](0012-hive-proof-of-verification.md)) proved proof of
verification on a single machine using a shared local folder. To make the
network an integral, trustworthy part of SiOS — never sneaked in, easy to
turn off, verifiable by users themselves, and resistant to single-verifier
sabotage or lying mirrors — we needed real transport, honest consent UX,
verifiable privacy, and non-speculative contribution incentives.

We also renamed the user-facing network from "Hive" to **Ants** to avoid
confusion with the HIVE blockchain and the Hive ransomware group, and to
align with the ant colony optimization analogy (pheromone trails = recipes and
fixes reinforced by independent verification).

## Decision

1. **Three participation levels** replacing binary join/leave: `full`
   (receive, verify, share), `receive` (pull sealed fixes only; publish
   nothing — not even verifications or acknowledgements), and `off`
   (default; fully private and offline). v0 settings migrate cleanly. Local
   mode always forces offline.
2. **First-boot consent screen** (structured data model for CLI now and GUI
   later): equal-weight choices, nothing preselected, real scrubbed example
   packet on demand, GDPR consent record (timestamp, text version, hash),
   and "decide later" asking at most once more after 7 days then never again.
3. **Verifiable privacy:** `sios ants shared` ("What I shared") and
   `sios ants audit` (re-scans everything published for personal data and
   verifies every packet authored by this key in the log was recorded locally).
4. **Impact, Honey points, Ranks & Genesis Ant:** non-transferable honey
   points (honeypot ants) earned strictly from verified useful work (sealed
   contributions, correct verifications, anonymous `applied` acknowledgements
   from Full ants); ranks `worker -> scout -> soldier -> guardian`; permanent
   **Genesis Ant** badge for early verified contributors. No token or wallet
   (avoids EU MiCA overhead, scams, and speculation).
5. **Reputation & honey weighted quorum:** per-tier pass rule
   `pass_weight >= 1` and (`fail_weight == 0` or `pass_weight >= 2 * fail_weight`),
   so one malicious verifier can no longer permanently veto an honest
   majority; re-verification (`--force`) supports appeals.
6. **Real pull-only transport:** git mirrors and HTTP(S) mirrors plus a
   minimal stdlib reference relay (`POST /submit` with validation).
   Multi-mirror comparison detects split-view and truncation attacks and
   refuses to proceed on conflict.
7. **v0 limit mitigations:** cheap self-benchmark `tier_proof` (documented as
   a plausibility check, not cryptographic attestation), strengthened
   injection scan, and comfort-budget gating for background verification.
8. **User-facing rename to Ants now; internal code rename later:** CLI
   exposes `sios ants` (with `sios hive` as an alias); internal package
   remains `src/sios/hive/` for this milestone to avoid breaking existing
   imports and tests, with a clean internal rename planned later.
9. **Scaling & discovery path:** v1 free seed mirrors (GitHub/GitLab/Codeberg),
   v2 libp2p P2P (Kademlia DHT, NAT hole punching, opt-in volunteer relays,
   mDNS LAN, small TOC index + on-demand content-addressed recipes +
   multi-signed checkpoints), v3 sharded storage (~20 peers per item, light
   ants vs opt-in archive ants).

## Consequences

- Users have transparent, no-dark-pattern control and can independently audit
  everything their computer ever shared.
- Receive-only users get the benefit of sealed fixes while remaining 100%
  silent on the network.
- Multi-mirror split-view attacks and isolated malicious vetoes are caught
  and handled automatically.
- Internal module rename (`sios.hive` -> `sios.ants`) remains a small
  planned follow-up cleanup.
