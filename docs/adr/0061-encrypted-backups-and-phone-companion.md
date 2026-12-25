# ADR 0061 — Encrypted Backups & Phone Companion PWA

- **Status:** Accepted
- **Date:** 2026-12-25
- **Reuses:** Rewind timeline parser (ADR 0037), Ants Ed25519 signing & zero-knowledge relay (ADR 0054), Weekly Privacy Receipt & egress ledger (ADR 0051), Perf tiers (ADR 0055).

## Context
SiOS users need backups that happen automatically without cloud lock-in, and a way to drop files, chat, approve risky actions, and check privacy/backup status from their phone without installing an app-store binary.

## Decision
### 1. Native CDC + ChaCha20-Poly1305 Backup Engine (src/sios/backup/)
- **Why native instead of restic/borg:** Neither restic nor borg is preinstalled on minimal Debian 13 SiOS images. Shipping a 30+ MB external Go/C binary adds offline image bloat, higher weak-PC RAM pressure, and cannot natively integrate with SiOS's erasure-coded Ants peer sharding, Rewind EN/FR/RU timeline parser, or PrivacyLedger. Our native engine uses cryptography (already in SiOS core):
  - **Content-Defined Chunking (CDC):** 16 KB–256 KB gear rolling hash (~64 KB avg) for sub-file deduplication across edited documents.
  - **Blind deduplication:** Chunk IDs are HMAC-SHA256(index_key, plaintext), so targets and Ants peers never learn plaintext hashes.
  - **AEAD + Ed25519 manifests:** Every chunk is zlib-compressed and encrypted with ChaCha20-Poly1305 (12B random nonce, AAD = chunk_id). Snapshot manifests are AEAD-encrypted and Ed25519-signed.
  - **Resumable checkpoints:** Atomic chunk writes + per-file in_progress.json checkpoint survive SIGKILL mid-backup and resume cleanly.
  - **Perf-tier budgets:** weak (zlib 1, 5 MB/s cap), balanced (zlib 3, 25 MB/s), strong (zlib 6, uncapped).
  - **Targets:** Chosen USB drive (auto-backup on plug-in; unchosen drives ignored), secondary SiOS device, and opt-in Ants peers (off by default, explicit confirm=True, GF(256) k-of-n Vandermonde Reed-Solomon erasure shards, logged in PrivacyLedger and Weekly Privacy Receipt).
  - **Recovery phrase:** 33-word offline printable recovery card (256-bit entropy + 8-bit SHA-256 checksum) with plain-language warning that a lost phrase means unrecoverable data.
  - **Restore by chat & restore drill:** Reuses Rewind's EN/FR/RU time parser ("get back my thesis from last Tuesday") and runs isolated restore drills verifying every signature, AEAD tag, and SHA-256.

### 2. Zero-App-Store Phone Companion PWA (src/sios/phone/)
- Self-contained PWA (HTML + manifest.webmanifest + sw.js) served by SiOS.
- **QR X25519 Pairing:** Single-use 5-minute pairing nonce, WebCrypto X25519 ECDH + HKDF-SHA256 + HMAC proof of possession, pinned phone public keys in 0o600 storage, instant device revocation.
- **Hardened surface:** Every /api/* endpoint returns 401 without pairing; state-changing POSTs require X-SiOS-CSRF + same-origin check (403); per-IP pairing rate limit and per-device API rate limit (429); strict filename sanitization against path traversal.
- **LAN + Outside-LAN Ants Relay:** Outside-LAN traffic flows through PhoneAntsRelay using AES-256-GCM E2EE envelopes with monotonic sequence numbers (replay protection). The relay only forwards opaque ciphertext and never sees plaintext.

## Consequences
- Full backup/restore, tamper rejection, SIGKILL resume, Ants 3-of-5 recovery, and headless Chrome PWA pairing over loopback and over Linux netns + kernel nftables NAT + Ants relay are proven for real on the box.

## Follow-up: LAN secure context, relay push, backup speed, real crypto in images

- **Real phones on LAN:** A phone opening `http://<lan-ip>` is not a secure context, so `crypto.subtle` and service workers are unavailable. Local HTTPS would show a certificate warning on first visit, and a relay-served HTTPS origin would require a public certificate and a server outside the Ants design. SiOS therefore vendors a small pure-JS implementation (`src/sios/phone/pure_crypto.js`) of X25519, HKDF-SHA256, HMAC-SHA256 and AES-256-GCM. It is used only when the page is not a secure context; loopback and HTTPS keep WebCrypto. The service worker is registered only in a secure context. No certificate warning, no extra server, no telemetry. The pure-JS path is checked against Python `cryptography` and driven by headless Chrome on `http://192.168.10.1` without `--unsafely-treat-insecure-origin-as-secure`.
- **Relay push:** The PC holds an SSE subscription (`/relay/subscribe/<pc>`) instead of polling every 50 ms. Polling remains a fallback.
- **Backup speed:** The gear-hash chunker was the bottleneck (~9 MB/s in Python). A C implementation (`src/sios/backup/_cdc.c`, prebuilt `_cdc_x86_64.so`) produces the same boundaries. New chunks are compressed and encrypted in parallel according to the perf tier (weak 1 worker, balanced 2, strong 4). Weak-tier bandwidth throttling is unchanged. zstd is not installed, so zlib stays.
- **Images:** `python3-cryptography` is added to `scripts/build_iso.sh` and the E2E chroot package list, and installed into the existing E2E base rootfs. The ISO was not rebuilt.
