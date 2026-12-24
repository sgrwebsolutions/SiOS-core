# Safe Signed Updates & Ants Chain

SiOS updates are built in **two stages that transition automatically** — so updates are cryptographically safe on Day 1 from GitHub and become a decentralized, zero-mining peer blockchain once enough independent SiOS computers exist.

## How it works in plain language
1. **Today (`MOTHER_ONLY`):** Updates come from the SiOS mother repository, signed by a threshold of independent maintainer Ed25519 keys (TUF roles: `root`, `targets`, `snapshot`, `timestamp`), protected against rollback and freeze attacks, and recorded in an append-only Merkle transparency log so nobody can serve a secret "split-view" update to just one user.
2. **Growing network (`HYBRID`):** Once enough diverse SiOS computers are online across different subnets and ISPs, updates must carry **both** maintainer signatures **and** independent peer verification ("tested OK on this hardware class").
3. **Mature peer network (`ANTS_PRIMARY`):** Once the peer network sustains high diversity over time, SiOS announces in chat (*"SiOS now gets updates from other SiOS computers — here's the proof"*). Non-core updates (recipes, skills, manifests) are accepted via replicated peer-attested blocks — zero mining, zero energy waste. If the network shrinks or an attack/split-view is detected, SiOS automatically steps back to `HYBRID` or `MOTHER_ONLY`.
4. **Protected Core Rule:** Boot, chat, voice, UI, installer, and `self_improve` can **never** be changed by peer consensus alone; they always require maintainer threshold signatures plus staged A/B and boot watchdog rollback.
5. **Your control:** Local mode pulls nothing unless you ask. Connected mode lets you inspect (`sios updates prove <unit>`), pin (`sios updates pin <name>`), or refuse (`sios updates refuse <id>`) updates. Every applied update is sandboxed and guarded by automatic watchdog rollback.

## Launch Key Ceremony (Offline Root Keys)
Default release root keys (`DEFAULT_RELEASE_ROOT_KEYS`) and seed lists are intentionally **empty** in the repo until launch:
1. Each of `n` independent maintainers runs `sios release keygen --out ~/offline-maint.key.json --label <name>` on an air-gapped machine (never commit private keys!).
2. Public keys are combined into `root.json` (v1) with a `k`-of-`n` threshold (e.g. 2-of-3 or 3-of-5) and signed offline with `sios release sign`.
3. Future key rotation uses `sios release rotate --old-root root.v1.json --old-key ... --new-key ... --out root.v2.json`, requiring both old and new thresholds.
