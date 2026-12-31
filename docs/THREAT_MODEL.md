# SiOS Threat Model (STRIDE)

## 1. Protected Assets
1. **User files & personal model** (`$HOME`, `$SIOS_HOME/personal/`, Resume snapshots, Rewind CAS store).
2. **Cryptographic keys** (per-device MOK `sios-mok.key`, Ants node Ed25519 keys, TUF root/targets keys).
3. **Weekly Privacy Receipt & egress ledger** (`egress_ledger.jsonl`, Merkle hash chain).
4. **Boot & OS integrity** (UEFI Secure Boot + Debian signed shim + stock kernel + protected core paths).

## 2. Adversaries & Trust Boundaries
- **Malicious file / archive / Windows installer:** Untrusted downloads opened by `opener` / Wine -> boundary: `scan_file_safety`, archive traversal/bomb guards, `bwrap` + cgroup sandbox.
- **Malicious Ants peer:** Eclipse floods, malformed wire frames, plaintext relay probing -> boundary: netgroup-bucketed `AddrMan`, Ed25519 signatures, Noise_XX/ANT3 zero-knowledge relay, `PrivacyLedger` kill switch.
- **MITM / update attacker:** Rollback, freeze, forged TUF/DNS records -> boundary: TUF k-of-n signatures, monotonic versions, strict UTC expiry, USB Maker SHA-256 + Ed25519 verification.
- **Malicious App Maker shared app / Borrow Power job:** Sandbox escape, env-var secret exfiltration -> boundary: hardened `bwrap` (`--die-with-parent --new-session --unshare-pid --unshare-ipc --unshare-uts --cap-drop ALL --clearenv --unshare-net`).
- **Prompt injection via web pages / files / app output:** Untrusted content attempting destructive or outbound actions -> boundary: `src/sios/security/guard.py` (`enforce_untrusted_action_gate`, `validate_safe_url`, `detect_prompt_injection`).
- **Local unprivileged process:** Reading private keys on disk -> boundary: `0o600` key file permissions.

## 3. Backup & Phone Companion Attack Surface (ADR 0061 — STRIDE Review)
- **Spoofing / Pairing Brute-Force:** Attacker on LAN attempts to guess pairing code or replay a QR nonce -> **Mitigations:** 192-bit random single-use nonce with 5-minute TTL, X25519 ECDH + HKDF-SHA256 + HMAC proof of possession, strict per-IP rate limit (`429`) on `/api/pair/complete`, instant device revocation (`sios phone revoke`).
- **Tampering (Backup Repository & E2EE Envelopes):** Attacker modifies backup chunks, swaps manifests, or replays remote phone commands -> **Mitigations:** ChaCha20-Poly1305 AEAD per chunk (AAD = chunk_id), Ed25519-signed & AEAD-encrypted snapshot manifests, AES-256-GCM envelopes with AAD = `device_id:seq` and strictly monotonic sequence numbers (replay rejection), verified by `run_restore_drill()`.
- **Information Disclosure (Targets, Ants Peers, Relay):** Untrusted USB drive, Ants peer, or relay inspects stored chunks or in-flight traffic -> **Mitigations:** Blind chunk IDs via `HMAC-SHA256(index_key, plaintext)` (no plaintext hash leakage), client-side ChaCha20-Poly1305 before GF(256) 3-of-5 erasure sharding (off by default, opt-in logged in Weekly Privacy Receipt), zero-knowledge Ants relay that only accepts opaque ciphertext envelopes.
- **Cross-Site Request Forgery & Path Traversal (PWA):** Malicious webpage on phone tries to trigger chat/approvals or read arbitrary PC files -> **Mitigations:** All `/api/*` require paired Bearer token (`401`), all POSTs require `X-SiOS-CSRF` + same-origin `Origin` check (`403`), strict filename sanitization rejecting `..` and slashes (`400`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`.
- **Denial of Service:** Flood of pairing attempts, API calls, or oversized uploads -> **Mitigations:** Sliding-window rate limiters on pairing, API, and relay (`429`); 10 MB upload cap (`413`); perf-tier CPU/bandwidth caps on backups.
- **Key Loss / Local Key Theft:** Local unprivileged process reads vault or pairing keys -> **Mitigations:** `0o600` permissions on `vault.json`, `pc_x25519.json`, and `paired_devices.json`; offline 33-word recovery card with explicit plain-language warning that a lost phrase means unrecoverable backups.

## 4. Round 3 additions (voice, peripherals, backups, phone, family)
- **Relay attacker:** subscribe, poll, and respond require the PC relay token. Phone traffic remains E2EE.
- **Pairing race / QR burn:** invalid proofs do not consume the challenge. A viewer of the QR can still race a valid pairing.
- **PWA XSS:** approval titles are rendered as text.
- **Backup storage attacker:** restore refuses a missing latest snapshot, rejects traversal and symlink restore paths, and caps decompression.
- **Kid or guest UID:** homes are mode 0700, seat sockets 0600. Kid DNS redirect covers IPv4 and IPv6. Guest wipe also clears guest-owned files in `/tmp`, `/var/tmp`, and `/dev/shm`.
- **Audio prompt injection:** risky voice actions need a spoken confirmation that includes a one-time challenge word. Replaying the prompt does not confirm.
- **Malicious USB / MTP:** autorun files are not executed. MTP copy skips symlinks.

## 6. Nearby File Transfer & Share Links (Upgrade 122 / ADR 0195)
- **LAN eavesdropper / MITM on SiOS-to-SiOS transfers:** Mitigated by per-device ECDSA P-256 X.509 certs (`0600`), mutual TLSv1.2+/1.3, and pinned SHA-256 certificate fingerprints verified in constant time before sending or accepting file bytes. Plain HTTP and unpaired peers fail closed.
- **Unauthorized pairing / brute force:** Mitigated by single-use 6-digit pairing codes with 3-minute TTL, lockout after 3 failed attempts, and mutual confirmation on both PCs before pinning keys.
- **Silent LAN scanning / auto-pairing:** Discovery is opt-in (off by default), uses local-only `TTL=1` beacons or Avahi, and never auto-pairs.
- **One-time share links (residual risk):** Served over plain HTTP on the LAN because browsers distrust self-signed HTTPS certs on raw LAN IPs. Mitigated by 192-bit random single-use tokens (only SHA-256 stored, `0600`), 30-minute expiry, LAN-only reachability, and Safe Share re-checks on download.
