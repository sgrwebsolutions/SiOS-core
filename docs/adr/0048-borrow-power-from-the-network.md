# ADR 0048 — Borrow Power from the Network (Encrypted P2P Compute & LLM Offload over Ants)

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Many SiOS users run on older or weak PCs (4 GB RAM, no dedicated GPU) while other SiOS peers sit idle overnight with strong CPUs/GPUs. Running larger local LLMs (7B/14B) or heavy jobs (video transcode, image upscaling, compiling, self-improvement sandbox tests) on weak hardware either fails or makes the PC unusable — yet sending jobs to centralized cloud servers breaks SiOS's privacy and zero-server philosophy.

## Decision
Implement **Borrow Power from the Network** (`src/sios/power/`) directly over Ants peer-to-peer links (no central servers or data centers):

1. **Strict Opt-In & Instant Owner Priority:** Both borrowing and lending are opt-in, with lending OFF by default. Lenders configure idle-only, plugged-in-only, max CPU/GPU %, max temperature (°C), allowed hours (supporting overnight windows like 22:00–07:00), and max bandwidth. `OwnerActivityMonitor` pauses lending immediately (`paused_owner_busy`) the moment the owner uses the PC.
2. **End-to-End Encryption & Ephemeral Sandboxing:** Every connection uses ephemeral X25519 key exchange + ChaCha20-Poly1305 AEAD framing (`WIRE_MAGIC = b"SPW1"`), rejecting plaintext downgrade and tampered frames. Lenders execute borrower tasks inside an ephemeral `bwrap` sandbox (`--unshare-net`, no user `$HOME`, working dir wiped in `finally`). Personal files are never sent unless explicitly selected; every job is logged to `PrivacyLedger`.
3. **Trust & Correctness without Mining:** Deterministic jobs use 2-peer redundant execution with SHA-256 consensus and a 3rd-peer tie-breaker; dishonest peers are penalized (`-45.0`) and banned (`<= -30.0`), tied to Sybil-resistant attested peer identities. LLM offload verifies attested model hashes and streams encrypted tokens with automatic local fallback on timeout or peer drop.
4. **Why a Local Fair-Share Credit Ledger (not a Blockchain/Token):** We deliberately avoid mining, proof-of-work, or tradable tokens. A lightweight signed fair-share ledger (`$SIOS_HOME/power/credits.json`, extendable to Ants signed receipts) gives every weak PC a **100-credit free baseline** so low-end machines are never excluded, while rewarding lenders give-to-get priority.

## Consequences
- Weak PCs can run larger models and heavy compute without cloud servers or accounts.
- Strong PCs stay quiet and responsive because owner activity preempts lending immediately.
- All transfers remain auditable in `PrivacyLedger`.
