# ADR 0078: Encrypted P2P Ants Hive Delta Sync & Multi-Node Bubblewrap Borrow Power

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Following the three audit remediation passes (ADRs 0073–0075), the live self-healing watchdog (ADR 0076), and the Sandboxed Local App Forge (ADR 0077), two core distributed capabilities needed to move from local/single-process primitives to real, cryptographically authenticated multi-node execution:

1. **Ants Hive Offline Catch-Up Sync:** Nodes that stay offline for days or weeks need resumable, chunked delta block sync over real encrypted TCP with mutual cryptographic authentication, full block/Merkle/Ed25519 verification, atomic persistence, and immediate quarantine of poison peers.
2. **Multi-Node Sandboxed Borrow Power:** Compute jobs offloaded over TCP must use the same mutually authenticated encrypted channel, execute strictly inside fail-closed Bubblewrap (`bwrap --unshare-net`), return real SHA-256 weight/artifact attestation and Ed25519-signed receipts, verify outputs with deterministic spot-checks, credit honest workers, and quarantine cheaters.
3. **Honest Live Telemetry:** Breath Evolved and the CLI must expose live, unstubbed Ants sync and Borrow-Power state directly from persisted node/ledger state.

## Decision

### 1. Encrypted P2P Ants Hive Delta & Offline Catch-Up Sync (`src/sios/ants/sync.py`)
- Implemented `AuthenticatedPeerChannel` over length-prefixed TCP frames using:
  - Ephemeral X25519 key exchange (`cryptography`)
  - Mutual Ed25519 handshake authentication bound to both peers' ephemeral keys and nonces, backed by sealed keys via `sios.ants.signing.load_or_create` (`KeySealManager`, zero plaintext keys on disk)
  - HKDF-SHA256 directional key derivation (`C2S!` / `S2C!`)
  - ChaCha20-Poly1305 AEAD with strict monotonic sequence numbers and replay/out-of-order rejection
- Implemented `AntsSyncNode` with bounded chunked delta sync (`from_height`, `limit`), full verification via `verify_block_structure` (height, `prev_hash`, `tx_merkle_root`, `block_hash`, Ed25519 `proposer_sig`, transactions, and attestations), atomic persistence via `sios.core.atomic.write_atomic_json`, and seamless mid-sync interruption resume.
- Implemented `SyncPeerReputation` with time-based decay toward neutral for honest peers and immediate persistent quarantine for any peer serving a tampered block, bad signature, or invalid Merkle root.
- Enforced fail-closed mode/opt-in gating (`SyncPolicyError` when SiOS mode is `local` or Ants is disabled).

### 2. Multi-Node Sandboxed Borrow-Power Offloading (`src/sios/power/network_exec.py`)
- Implemented `NetworkPowerWorker` and `NetworkPowerClient` over `AuthenticatedPeerChannel`.
- Workers execute every job strictly inside fail-closed `bwrap --unshare-net` (reusing `sios.power.worker._run_ephemeral_compute`), compute real SHA-256 weight/artifact file digests and canonical job attestations, and sign receipts with their sealed Ed25519 key.
- Clients verify sandbox backend (`bwrap`), output SHA-256, weight SHA-256, attestation digest, Ed25519 signature, and optional deterministic spot-checks; honest workers are rewarded and credited in `FairShareLedger`, while cheating workers are immediately rejected, penalized, and quarantined/banned.
- Enforced fail-closed policy gating (`PowerPolicyError` when Borrow Power is disabled or in `local` mode without explicit local-LAN override).

### 3. Honest Live Telemetry & CLI
- Added read-only `GET /api/ants/live` and `GET /api/power/live` to `src/sios/ui/web_shell.py`.
- Added `sios ants sync-status [--json]` in `src/sios/ants/cli.py` and extended `sios power status` in `src/sios/power/cli.py` with live network execution telemetry.

## Verification

- Added `tests/test_ants_sync_and_power_network.py` verifying live 2-node TCP loopback delta sync with mid-sync interruption and atomic resume, poison-peer quarantine (bad signature & tampered Merkle root), local-mode/Ants-off fail-closed refusal, live 2-node TCP `bwrap --unshare-net` Borrow-Power execution with SHA-256 attestation & Ed25519 receipt verification, cheating-worker rejection & banning, live `/api/ants/live` and `/api/power/live` HTTP responses, and `0` plaintext keys in the Weekly Privacy Receipt.
