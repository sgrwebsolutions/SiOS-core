# ADR 0028: Ants v2 — Real Serverless P2P Network & Verifiable Privacy Ledger

- **Status:** Accepted
- **Date:** 2026-12-24
- **Supersedes / extends:** ADR 0012 (Proof of Verification), ADR 0014 (Ants v1)

## Context

Ants v1 proved signed content-addressed packets, weighted multi-tier quorum,
local scrubbing, and pull-only git/HTTP mirrors, but real SiOS PCs still
needed a BTC-like serverless peer-to-peer layer so machines can discover each
other and share fixes, goal recipes, and model-fit scores with **no central
servers or data centres**, while giving privacy-minded users a **verifiable
proof** of every single byte that leaves their computer.

## Decision

We implement **Ants v2** under the canonical package `src/sios/ants/` (keeping
`src/sios/hive/` as a full compatibility alias so zero existing imports or
tests break):

### 1. Multi-layer zero-server bootstrapping (`dht.py`, `seeds.py`, `daemon.py`)
A SiOS PC finds peers without any central server through four layered mechanisms:
1. **Persistent Peer Cache (`peers.json`):** returning nodes reconnect
   directly to last-known healthy peers without contacting any seed.
2. **LAN UDP Multicast Discovery (`239.255.77.77:47777`):** anonymous signed
   `LAN_BEACON` frames let SiOS PCs on the same Wi-Fi/LAN discover each other
   with zero internet and zero seeds.
3. **Hardcoded + k-of-n Multi-Signed Seed Peer List (`seeds.py`):** any user
   can run a volunteer community seed (`sios ants seed --port 47770`), and
   official seed lists require k-of-n Ed25519 maintainer signatures.
4. **Kademlia DHT + Peer Exchange (PEX):** 160-bit XOR-distance routing table
   (`K=20`, `ALPHA=3`) over asyncio UDP (`PING/PONG`, `FIND_NODE/NODES`,
   `FIND_VALUE/VALUE`, `STORE/STORE_ACK`, `PEX_REQ/PEX_RESP`, `GET_INV/INV`,
   `GET_PACKET/PACKET`). Knowing even one peer is enough to discover the swarm
   and continue operating after seeds shut down.
5. **Serverless NAT Traversal:** every `PONG` reflects the sender's observed
   `(ip, port)` (STUN-like without STUN servers), and any mutually reachable
   peer can coordinate UDP hole-punching (`PUNCH_REQ` -> `PUNCH_NOTIFY` ->
   simultaneous `PING`).

### 2. Verifiable Privacy Proof (`schema.py`, `ledger.py`)
- **Off by default, zero sockets when off or in local mode:** when Ants is
  `off` or SiOS is in `local` mode, no UDP socket is opened and 0 bytes are
  sent. `receive`-only nodes are code-restricted to `RECEIVE_ONLY_ALLOWED_OPS`
  and never publish or serve packets.
- **Anonymous cryptographic identity:** `sender_id = sha256(ed25519_pubkey)[:40]`.
  Every wire frame is Ed25519-signed and checked for `sender_id` binding;
  timestamps are rounded to coarse 60-second buckets to avoid fine clock
  fingerprinting.
- **Open Schema Allow-List (`sios.ants.schema`):** every outgoing datagram
  must pass `validate_wire_message(..., direction="out")` before serialization.
  Only 17 fixed ops and exact declared body keys are permitted; unknown keys,
  oversized frames (>60 KB), personal data (paths, usernames, hostnames,
  emails, tokens, private keys), and prompt injections raise an error before
  any byte touches a socket.
- **Hash-Chained Outgoing Privacy Ledger (`outgoing_ledger.jsonl`):** the
  single `_send_wire()` choke-point records every outgoing message with its
  exact byte count, SHA-256 of the exact wire bytes, plain-English summary,
  full allowed payload, and SHA-256 hash chain (`prev_hash` -> `entry_hash`).
  `verify_privacy_ledger()` proves `ledger_bytes == socket_bytes_sent` and
  `0` unlogged bytes. Users can inspect and independently cross-check with
  `sios ants ledger [--raw] [--verify]`, `sios ants proof`, or OS packet
  capture (`tcpdump`).

### 3. Incoming Security & Comfort Budget (`reputation.py`, `verify_incoming.py`, `comfort_gate.py`)
- Every incoming frame is size-checked, token-bucket rate-limited, Ed25519
  signature-verified, and schema-checked. Malicious peers (bad signatures,
  spoofed node IDs, oversized/malformed frames, disallowed fields, malicious
  recipes, or floods) lose reputation and are automatically banned.
- Incoming `goal_recipe` packets are NEVER trusted at face value: they MUST
  re-pass the local Tier A static safety checker and Tier B OS sandbox
  (`import_ants_recipe`) before acceptance. `model_fit` and `improvement`
  packets pass their strict local validators.
- `ComfortGate` enforces per-mode bandwidth caps (16/64/256 KB/s) and pauses
  background sync when the PC is busy, hot, memory-tight, or on a metered
  connection.

## Honest Caveats

- **Real-internet NAT traversal:** STUN-like observed-address reflection and
  UDP hole-punching are proven on localhost in software; symmetric carrier-grade
  NATs (CGNAT) in the wild can still defeat direct UDP hole-punching and will
  eventually benefit from opt-in circuit-relay peers.
- **No public volunteer seeds live yet:** `DEFAULT_SEED_LIST` is intentionally
  empty until SiOS ships on real hardware; local/community seeds work today via
  `sios ants seed` and `sios ants seeds add host:port`.
- **UDP without TLS/Noise encryption:** wire messages are Ed25519-signed and
  contain only public non-personal protocol data (fixes, recipes, anonymous
  scores), so confidentiality of user data is guaranteed by never sending user
  data, though transport-layer Noise encryption is a future hardening step.
