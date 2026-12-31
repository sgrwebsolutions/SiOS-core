# How SiOS Proves Your Privacy (Weekly Privacy Receipt)

## For Everyday Users (Plain English)
Every Sunday — or anytime you ask *"what did my PC share this week?"* — SiOS shows you a clean receipt:
- **What left your PC:** which feature sent it (updates, Borrow Power, app sharing, ship LAN cache), where it went, how many bytes, and whether it was encrypted.
- **What stayed 100% on your PC:** your local AI chats, personal files, Rewind snapshots, Resume session metadata, and voice recordings.
- **Independent watchguard:** a separate network observer compares what *actually* went out on the wire against the receipt. If a rogue app sneaks data out without logging it, SiOS flags it in red and can block it automatically.
- **One-tap controls:** turn off any sharing source, block an app, or flip the **Ants Kill Switch** right on the receipt.

## For Security & Crypto Users (Verifiable Proof)
1. **Hash-Chained Append-Only Ledger:** Every line in `$SIOS_HOME/privacy/egress_ledger.jsonl` includes `seq`, `prev_hash`, and `entry_hash = SHA256(canonical_json(entry_without_hash))` starting from `0 * 64`. Editing, deleting, or reordering a single byte breaks the chain.
2. **Merkle Root & Device Signature:** `latest_receipt.json` commits to all entries via a deterministic binary SHA-256 Merkle root (`merkle_root`) and signs the canonical payload with your device Ed25519 key (`$SIOS_HOME/privacy/device_key.json`).
3. **Optional Ants Root Anchor:** When enabled, ONLY the 32-byte `merkle_root` is published — zero personal data, zero IPs — proving your local log was not rewritten later.
4. **Reproduce the Proof Yourself:**
```bash
sios privacy receipt
sios privacy verify
sios privacy export --out ~/Desktop/privacy_receipt.html
sios privacy kill-switch on
```

## Contacts and sending files (Upgrade 121 / ADR 0194)

Contacts you add are stored only in `SIOS_HOME/contacts.json` (readable only by your user) and are never synced to a cloud. Files are sent only after you confirm a question that names the recipient, the file and the channel. Secret, hidden and symlinked files are refused. Each send, mail draft, share link, refusal and received file is logged privately in `SIOS_HOME/send_to_people_log.json`, and the weekly privacy receipt shows a `send_to_people` section from that log. One-time share links work once, expire after 30 minutes, and are served only on your local network. Receiving files from nearby SiOS devices is off until you turn it on.


## Encrypted nearby file transfer (Upgrade 122 / ADR 0195)

Per-device TLS keys (`SIOS_HOME/nearby_identity/`) and paired peer certificates (`SIOS_HOME/nearby_peers/`) are stored locally with mode `0600`. Nearby SiOS transfers use mutual TLS with pinned SHA-256 certificate fingerprints and fail closed on unpaired or mismatched keys. LAN discovery is off by default and never auto-pairs. The per-user `sios-nearby.service` keeps one-time share links (SHA-256 token hashes only, `0600`) alive across UI restarts and opens the TLS inbox only when receiving is enabled. One-time share links remain plain HTTP on the LAN because browsers reject self-signed HTTPS certs on raw LAN IPs; use paired nearby-device transfer for encrypted LAN delivery.
