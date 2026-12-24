# ADR 0031: Ants v3 — Noise_XX Transport Encryption, Zero-Knowledge Circuit Relays, Volunteer Seeds & Internal Rename

- **Status:** Accepted
- **Date:** 2026-12-24
- **Extends:** ADR 0028 (Ants v2 Serverless P2P & Verifiable Privacy Ledger)

## Context

Ants v2 proved serverless UDP Kademlia DHT, LAN multicast, peer cache, signed
seed lists, UDP hole-punching, and an exact hash-chained Privacy Ledger. Three
hardening gaps remained before real-world deployment:
1. Unicast UDP frames were Ed25519-signed but sent in plaintext JSON.
2. Peers behind strict RFC 4787 Symmetric NAT or mobile carrier-grade NAT
   (CGNAT) cannot complete direct UDP hole-punching.
3. Operators needed volunteer seed/relay CLI tooling, DNS TXT bootstrap, and
   k-of-n signing ceremony docs, and the internal `src/sios/hive/` package
   still carried the legacy v0 name.

## Decision

1. **Mandatory `Noise_XX_25519_ChaChaPoly_SHA256` (`src/sios/ants/crypto.py`):**
   - All unicast Ants UDP traffic uses Noise_XX with ephemeral X25519 forward
     secrecy and an Ed25519 -> X25519 identity binding certificate verified
     inside the encrypted handshake payload.
   - Transport frames carry authenticated headers (`ANT3`, type, 8-byte
     `session_id`, 16-bit rekey `epoch`, 64-bit `counter`) with a 64-packet
     sliding-window replay detector and automatic forward-secret Noise `REKEY`.
   - Plaintext unicast frames are rejected immediately as downgrade attacks and
     penalized/auto-banned in `ReputationStore`.
   - `PrivacyLedger` logs BOTH validated plaintext payloads (for human & PII
     auditing) AND exact encrypted wire bytes + SHA-256 (plus Noise handshake
     control frames), preserving `unlogged_bytes == 0`.
2. **Opt-in zero-knowledge circuit relays (`src/sios/ants/relay_circuit.py`):**
   - Disabled by default (`enable_relay=False`); enabled on volunteer nodes via
     `sios ants seed --relay`.
   - Relays ONLY forward `ANT3`-prefixed Noise_XX ciphertext frames, enforce
     per-peer token-bucket rate limits and circuit caps, and cannot read or
     alter inner messages.
   - `AntsNode.connect_or_relay` tries direct UDP -> UDP hole-punch -> automatic
     E2E encrypted circuit relay, tracking relay reputation and failing over to
     healthy relays automatically.
3. **Volunteer seed readiness & DNS TXT bootstrap (`src/sios/ants/seeds.py`):**
   - Added `v=ants1;ip=...;port=...;id=...;relay=1` DNS TXT record parsing &
     optional bootstrap layer, `sios ants seed --relay --print-entry`,
     `sios ants seed-sign`, and `docs/ANTS_SEED_OPERATOR.md`.
   - `DEFAULT_SEED_LIST` and `DEFAULT_DNS_SEEDS` remain empty until public
     community deployment.
4. **Canonical `src/sios/ants/` package:**
   - Moved all 17 legacy `src/sios/hive/` modules into `src/sios/ants/` while
     keeping thin `sys.modules` compatibility shims at `src/sios/hive/` and
     the `sios hive` CLI alias.
   - `sios.ants.__init__` lazy-loads P2P/crypto submodules via `__getattr__` so
     minimal environments without `python3-cryptography` can still run core SiOS
     without import errors.

## Consequences

- Every unicast byte is encrypted with forward secrecy, yet every user can still
  independently audit 100% of outgoing content and prove `ledger_bytes == socket_bytes`.
- Peers behind carrier-grade / symmetric NAT can still participate seamlessly
  via zero-knowledge volunteer relays.
- Existing `sios.hive.*` imports and `sios hive` commands stay 100% compatible.
