# ADR 0084: Encrypted Backups, ISO-18004 Phone Pairing QR & Offline Catch-Up Queue in Breath Evolved

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

SiOS already ships real client-side encrypted deduplicated backups (`src/sios/backup/engine.py`), genuine ISO/IEC 18004 QR pairing with X25519 + ChaCha20-Poly1305 E2EE (`src/sios/phone/pairing.py`, `src/sios/phone/qr.py`), and a prioritized offline catch-up queue (`src/sios/offline/`), all backed by `KeySealManager` so no plaintext private keys rest on disk.

These capabilities were not yet surfaced in the Breath Evolved Control Center, and mutating actions (running a backup, revoking a paired phone, draining the offline catch-up queue) must remain fail-closed against blind or injected calls while keeping Local mode strictly offline.

## Decision

1. **Modular API (`src/sios/ui/backup_phone_api.py` + route wiring in `src/sios/ui/web_shell.py`):**
   - `GET /api/backup/status`: returns honest repo state, sealed-key status, snapshot list, chunk count, and deduplicated bytes on disk.
   - `POST /api/backup/verify`: read-only cryptographic verification of manifest Ed25519/HMAC signatures, ChaCha20-Poly1305 AEAD decryption, content-addressed chunk IDs, and file SHA-256 digests.
   - `POST /api/backup/run`: fail-closed gated by `PermissionBroker` + two-step `WebConfirmationStore` (`action="backup_run"`), with symlink-safe path validation and default exclusion of secret folders (`.ssh`, `.gnupg`, `keys`, etc.).
   - `GET /api/phone/status`: live paired devices, E2EE cipher info, and sealed X25519 identity key status.
   - `POST /api/phone/pair-qr`: generates a fresh scannable ISO/IEC 18004 QR SVG encoded as base64 (`qr_svg_b64`) for safe `<img src="data:image/svg+xml;base64,...">` rendering, alongside the pairing URL, short code, and expiry.
   - `DELETE /api/phone/device/<device_id>`: fail-closed gated by `PermissionBroker` + `WebConfirmationStore` (`action="phone_revoke"`).
   - `GET /api/offline/queue`: real pending offline catch-up items, privacy mode (`local`/`connected`), remaining weekly budget, and computed sync lag.
   - `POST /api/offline/sync`: hard-blocked with HTTP 403 in `local` mode, and gated by `PermissionBroker` + `WebConfirmationStore` (`action="offline_sync"`) in `connected` mode.

2. **Breath Evolved `Backup & Phone` Tab (`index.html`, `control_center.js`, `control_center.css`):**
   - Added as an on-demand tab inside the Control Center drawer (default canvas remains uncluttered and drawer closed on load).
   - Zero `innerHTML` with API data (`createElement` / `textContent` / `replaceChildren`), QR rendered exclusively via `<img src="data:image/svg+xml;base64,...">`, zero external CDNs.
   - All three mutating actions trigger the existing frosted-glass two-step confirmation modal.

## Consequences

- Users can inspect backup health, verify integrity read-only, run encrypted snapshots, display a real scannable pairing QR, revoke phones, and manage offline catch-up directly from Breath Evolved.
- Security boundaries stay fail-closed: blind `confirmed: true` requests and Local-mode offline sync attempts always return HTTP 403, and all backup/phone private keys remain sealed via `KeySealManager`.
