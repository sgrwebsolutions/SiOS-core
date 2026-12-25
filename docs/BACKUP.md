# SiOS Encrypted Backups

SiOS backs up your files automatically with client-side encryption, deduplication, and zero cloud lock-in.

## Engine Choice
SiOS uses a native Python Content-Defined Chunker (16–256 KB gear hash) + ChaCha20-Poly1305 AEAD + Ed25519 signed manifests (using the cryptography library already in SiOS) rather than bundling restic or borg. This avoids a ~30 MB external binary on offline images, respects weak-PC RAM/bandwidth tiers, and integrates directly with Rewind's EN/FR/RU timeline parser, Ants erasure-coded peer shards, and the Weekly Privacy Receipt.

## Targets
- **Chosen USB drive:** Register with `sios backup usb /media/you/DRIVE`. Plugging that drive in triggers an automatic backup; unchosen drives are ignored.
- **Another SiOS device:** Register a secondary SiOS device target.
- **Ants peers (off by default):** Explicit opt-in only. Splits encrypted chunks into 3-of-5 GF(256) Reed-Solomon shards. Peers only see opaque ciphertext and cannot read anything; any 3 of 5 shards reconstruct your data. Every shard transfer is logged in the Weekly Privacy Receipt.

## Chat & CLI
- `"back up my stuff"` / `"sauvegarde mes fichiers"` / `"сделай бэкап"`
- `"get back my thesis from last Tuesday"` / `"récupère mon mémoire de mardi dernier"` / `"верни диплом за вторник"`
- `"run a restore drill"` — restores your latest snapshot into an isolated temp directory and verifies every Ed25519 signature, ChaCha20-Poly1305 tag, and SHA-256.
- `"show my recovery phrase"` or `sios backup phrase` — prints your 33-word recovery card.

> **Warning:** SiOS never uploads your backup key. If you lose your recovery phrase and lose this PC, your backups cannot be recovered by anyone—not even SiOS.

## Speed

The content-defined chunker runs in C when the prebuilt x86-64 library loads, with the Python gear hash as fallback. On the strong tier, new chunks are compressed and encrypted by 4 workers. Weak PCs stay single-threaded and bandwidth-throttled.
