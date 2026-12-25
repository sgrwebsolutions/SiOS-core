# Ants Hive Blockchain & Verifiable Privacy Proof

Ants is SiOS's built-in, **opt-in (off by default)** peer-to-peer collective learning network. It has **no central servers or data centers**: once computers form a Hive, they validate and record improvements on a lightweight, zero-PoW blockchain.

## How the Hive Blockchain works (`src/sios/ants/blockchain.py`)

1. **Serverless peer mesh:** Nodes discover peers directly and exchange signed transactions, block proposals, attestations, and chains over peer sockets.
2. **Sandbox validation:** Before any validator attests to a recipe improvement, it verifies the Ed25519 signature and rejects shell injection, credential exfiltration, PII leaks, or score regressions.
3. **Threshold quorum finality:** Blocks link via SHA-256 `prev_hash`, commit to a binary SHA-256 `tx_merkle_root`, and finalize once `>= k` distinct non-quarantined validators attach valid Ed25519 attestations.
4. **Fork healing with zero lost valid state:** Under a network split (e.g. 3 vs 2 nodes), canonical fork choice picks the heaviest valid chain on heal and automatically re-pools any valid orphaned transactions from the minority side.
5. **Sybil & poisoning quarantine:** Malicious nodes submitting poisoned recipes or tampered blocks are rejected, slashed in reputation, and quarantined.
6. **Proof-of-Useful-Improvement credits:** Credits reward verified recipes, benchmark attestations, validator attestations, and opt-in Borrow Power work — never wasteful PoW mining.

## How to independently verify your privacy (`src/sios/ants/verify_privacy.py`)

Generate a signed, self-contained Privacy Proof Bundle:

```bash
sios ants verify-privacy --out /tmp/ants_privacy_bundle.json
```

Or ask SiOS in chat (EN / FR / RU): `"prove my privacy on Ants"` / `"prouve ma vie privée sur Ants"` / `"докажи мою приватность в Ants"`.

Then verify the bundle **completely offline** with zero trust in SiOS runtime:

```bash
python3 -m sios.ants.verify_privacy /tmp/ants_privacy_bundle.json
```

The verifier checks the Ed25519 bundle signature, recomputes the Merkle root and every payload's Merkle inclusion proof, confirms hash-chain integrity, and independently scans all outbound metadata for personal paths, usernames, hostnames, emails, private IPs, private keys/tokens, and raw chat prompts.

## Live 5-node proof

```bash
PYTHONPATH=src python3 tools/ants_hive_blockchain_proof.py
```
