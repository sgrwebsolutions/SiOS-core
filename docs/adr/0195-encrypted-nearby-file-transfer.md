# ADR 0195: Encrypted, easy nearby file transfer

## Status

Accepted (Upgrade 122).

## Context

Upgrade 121 (ADR 0194) added real file sending to people across three channels (nearby SiOS device, desktop mail app, one-time share link), but left four practical and security gaps on the nearby-device and share-link paths:

1. Nearby-device delivery used plain HTTP on the LAN with no encryption or peer authentication.
2. Pairing a nearby SiOS device required typing an IP address manually.
3. There was no opt-in way to discover nearby SiOS PCs on the LAN.
4. Both the nearby inbox and the one-time share-link server lived inside the SiOS UI process and vanished when the UI restarted.

## Decision

1. **Mutual TLS with pinned certificate fingerprints (fail-closed).**
   - Each SiOS PC generates a private per-device ECDSA P-256 self-signed X.509 identity under `SIOS_HOME/nearby_identity/` (mode `0600`) using `cryptography` (already in the ISO) and Python's standard `ssl` module (TLSv1.2+, TLSv1.3 negotiated by default). No custom crypto primitives and no new dependencies.
   - Nearby-device transfers (`src/sios/core/nearby_transfer.py`) require a pinned 64-hex SHA-256 peer certificate fingerprint in `SIOS_HOME/contacts.json` (`0600`). Both sides authenticate via mutual TLS and verify the peer's DER certificate SHA-256 with constant-time comparison before any file bytes move.
   - The plain-HTTP device sender and plain-HTTP inbox handler are removed. Unpaired peers, missing fingerprints, mismatched fingerprints, and plain HTTP connections fail closed.
2. **Short-code + QR mutual pairing.**
   - Users pair two PCs without typing IPs by starting pairing ("show my pairing code" or Control Center "Show Pairing Code"), which creates a single-use 6-digit code (3-minute TTL, max 3 bad attempts before lockout) and a private QR SVG (`0600`).
   - Both PCs confirm the same short code before either side pins the peer's certificate fingerprint in `contacts.json` (`0600`) and `nearby_peers/` (`0600`).
3. **Opt-in LAN discovery (off by default, never auto-pairs).**
   - Controlled by `discovery_enabled` in `SIOS_HOME/send_inbox.json` (`0600`), default `false`.
   - When enabled, uses Avahi (`_sios-nearby._tcp`) if available, plus a bounded local UDP beacon (`TTL=1`, max 32 peers, 60 s expiry). Discovery is strictly read-only and never adds contacts or pairs devices automatically.
4. **Persistent per-user service.**
   - `python3 -m sios.core.nearby_service` runs as a hardened `systemd --user` unit (`/usr/lib/systemd/user/sios-nearby.service`, `NoNewPrivileges=yes`, `PrivateTmp=yes`) installed in the ISO.
   - It survives SiOS UI restarts, keeps one-time share links working from `SIOS_HOME/share_links.json` (SHA-256 token hashes only, `0600`) until use or expiry, and starts the TLS inbox **only** if the user enabled receiving (or has an active pairing session).
5. **One-time share links stay HTTP on the LAN (honest trade-off).**
   - Share links are opened by ordinary phones and browsers on the LAN. Self-signed HTTPS certificates on raw LAN IPs trigger blocking browser trust warnings without a public CA/DNS name. Share links therefore remain `http://` on the LAN, relying on 192-bit random single-use tokens (only SHA-256 stored, `0600`), 30-minute expiry, and Safe Share re-validation on download. For encrypted LAN transfer between SiOS PCs, users use paired nearby-device transfer.

## Consequences

- Nearby SiOS-to-SiOS file transfers are encrypted and mutually authenticated end to end with pinned keys; plain HTTP is gone.
- Pairing uses a short single-use code + QR confirmed on both PCs, and discovery is opt-in and safe.
- Share links and an enabled inbox survive SiOS UI restarts via `sios-nearby.service`.
