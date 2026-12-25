# ADR 0067: Multi-Node Ants Hive Blockchain & Independently Verifiable Privacy Proof

- **Status:** Accepted
- **Date:** 2026-12-25
- **Extends:** ADR 0014, ADR 0028, ADR 0031, ADR 0041, ADR 0054

## Context

Ants is SiOS's built-in, strictly opt-in (off by default) serverless peer-to-peer collective learning network. Once computers form Hives, they need a Bitcoin-inspired, server-free blockchain with zero wasteful PoW mining, deterministic fork healing, Sybil/poisoning resistance, and an independently verifiable privacy proof so even skeptical or crypto-native users can verify offline that zero personal data ever left their PC.

## Decision

### 1. Live Multi-Node Hive Blockchain (`src/sios/ants/blockchain.py`)
- **Serverless P2P Nodes (`HiveChainNode`):** Each node runs its own loopback HTTP socket (`ThreadingHTTPServer`), Ed25519 identity (`sios.ants.signing.Signer`), chain store, mempool, reputation table, quarantine list, contribution credit ledger, and hash-chained `PrivacyLedger`.
- **Ed25519 Blocks & Merkle Roots:** Every block commits to `prev_hash`, `tx_merkle_root`, proposer Ed25519 signature, and distinct validator Ed25519 attestations reaching threshold quorum finality (e.g. `>= 3/5`).
- **Sandbox Transaction Validation (`validate_tx_sandbox`):** Rejects invalid signatures, shell injection (`os.system`, `subprocess(..., shell=True)`, `rm -rf`, `curl | sh`, `eval`/`exec`), credential exfiltration (`/etc/shadow`, `.ssh`, tokens, private keys), and score regressions (`score_delta <= 0`).
- **Fork Resolution & Partition Healing:** Canonical fork choice selects highest cumulative attestation weight -> height -> lowest tip hash. On partition heal (e.g. 3 vs 2), minority nodes adopt the canonical chain and re-pool valid orphaned transactions into their mempool so zero valid state is lost.
- **Sybil / Spam / Poisoning Resistance:** Poisoned recipes or tampered blocks are rejected by honest validators, slash the offender's reputation, and quarantine the peer without polluting the chain.
- **Proof-of-Useful-Improvement Credits (Zero PoW):** Tracks verifiable credits for sandbox-verified recipes (`+10`), validator attestations (`+2`), benchmark attestations (`+3`), and opt-in Borrow Power work (`+5`).

### 2. Independently Verifiable Privacy Proof (`src/sios/ants/verify_privacy.py`)
- **Signed Privacy Proof Bundle (`build_privacy_proof_bundle`):** Exports every outbound Ants payload hash, byte count, schema type, cryptographic Merkle inclusion proof tying each payload to the local hash-chained `PrivacyLedger`, an automated PII/secret/raw-prompt scanner report, and a plain-English (plus FR/RU) explanation, signed with the device's Ed25519 key.
- **Zero-Trust Offline Verifier:** `python3 -m sios.ants.verify_privacy <bundle.json>` independently verifies the Ed25519 signature, recomputes the Merkle root and every inclusion proof, checks ledger chain integrity, and re-runs the PII scanner with zero trust in the live SiOS runtime.
- **CLI, Chat & Weekly Privacy Receipt:** Available via `sios ants verify-privacy [--out <path>] [--json]`, chat (`"prove my privacy on Ants"` in EN/FR/RU), and the `ants_privacy_proof` section of the signed Weekly Privacy Receipt (`src/sios/privacy/receipt.py`). Ants remains strictly opt-in (off by default) with an instant kill-switch.

### 3. CLI Performance Budget
- Lazy-loaded `add_games_parser` and `run_demo` in `src/sios/cli.py`, restoring `tests.test_perf_diet.test_03_ci_perf_budgets_enforced` (`cli_import_ms` well below the `80ms` budget).

## Verification
- Live 5-node proof: `tools/ants_hive_blockchain_proof.py`
- Unit tests: `tests/test_ants_hive_blockchain.py`
- Chroot E2E: Scenario AJ (`scenario_aj_ants_hive_blockchain`) in `tools/e2e/harness.py`
