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
