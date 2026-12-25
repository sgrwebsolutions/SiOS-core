# SiOS Phone Companion (PWA)

Control SiOS from your phone with no app-store dependency.

## Pairing
1. Start the companion on your PC: `sios phone serve`.
2. Scan the QR code (or open the one-time pairing link) on your phone.
3. Your phone's browser runs a real WebCrypto X25519 handshake with your PC, derives a shared AES-256-GCM key, and pins both public keys.
4. Revoke any lost phone instantly: `sios phone revoke <device_id>`.

## Features
- **Drop files & photos** from phone to PC (`$SIOS_HOME/phone/inbox/`) and download shared PC files back to your phone.
- **Remote chat & voice** to SiOS.
- **Approve or deny risky actions** on your PC directly from your phone.
- **Backup & privacy status:** view latest snapshots, restore drill status, Ants peer shard opt-in, and Weekly Privacy Receipt health.

## LAN & Outside-LAN (Ants Relay)
- On your home Wi-Fi, the PWA talks directly to your PC.
- Outside your LAN, messages are wrapped in AES-256-GCM end-to-end encrypted envelopes with monotonic sequence numbers and forwarded through an Ants Relay. The relay cannot read chat, files, photos, or approvals.

## Security
- Nothing is reachable without pairing (all `/api/*` endpoints return `401`).
- All state-changing requests enforce `X-SiOS-CSRF` and same-origin checks (`403`).
- Pairing and API endpoints are rate-limited (`429`).
- File uploads and downloads are strictly sanitized against path traversal.
