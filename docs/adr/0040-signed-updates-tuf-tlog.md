# ADR 0040: Stage A — Mother-Repo Signed Updates (TUF + Transparency Log)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Before enough independent SiOS computers form a resilient peer-to-peer Ants network, SiOS must deliver updates safely from the mother GitHub repository without trusting any single maintainer key, CDN, or mirror.

## Decision
1. **TUF-style metadata (`src/sios/updates/tuf.py`):**
   - Four roles: `root`, `targets`, `snapshot`, `timestamp`, each with monotonic version numbers (rollback protection) and UTC expiry timestamps (freeze protection).
   - **k-of-n Ed25519 threshold signatures** reusing `sios.ants.signing.Signer` / `verify_signature`.
   - **Root key rotation:** `root(v+1)` must satisfy BOTH the old root threshold and the new root threshold.
   - **Offline root key tooling:** `sios release keygen|sign|rotate`. Real release keys and default seed lists remain empty (`DEFAULT_RELEASE_ROOT_KEYS = {}`) until the launch key ceremony; private keys are never committed.
2. **Content-addressed selective units:** `UpdateUnit` hashes its canonical payload (`unit_id = sha256`), supports `hw_classes` filtering and `delta_from` references, and auto-detects `touches_core` via `sios.protected.is_core_path`.
3. **Append-only Transparency Log (`src/sios/updates/tlog.py`):**
   - RFC-6962-style Merkle tree (`0x00` leaf / `0x01` internal domain separation) with inclusion proofs, consistency proofs, and Signed Tree Heads (STHs).
   - Ants peers gossip STHs via `detect_split_view()` to catch split-view attacks and rewritten log history immediately.
4. **Apply path & user control (`src/sios/updates/engine.py`):**
   - Verify signatures + log inclusion → local safety gate + sandbox + measure → pre-apply snapshot + atomic apply → post-apply watchdog rollback + quarantine on failure.
   - Local mode never pulls unless explicitly requested; Connected mode supports see, refuse, pin, ask-first, and opt-in contribution.
