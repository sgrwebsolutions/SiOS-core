# Borrow Power from the Network

Borrow spare compute and larger AI models from nearby SiOS machines over Ants — no servers, no cloud accounts, no mining.

## How It Works
- **Opt-in both ways** (lending is OFF by default).
- **Clear consent:** *"Borrow power? Your request goes encrypted to a nearby SiOS; it can't see your files."*
- **End-to-end encrypted:** Ephemeral X25519 + ChaCha20-Poly1305 (`SPW1`). Plaintext and tampered frames are rejected.
- **Ephemeral sandbox:** Lender runs jobs inside `bwrap --unshare-net` with no access to your files or the lender's home directory, then wipes the temp dir immediately.
- **Verified results:** Deterministic jobs run redundantly on 2 peers (3rd tie-breaker on mismatch); cheaters are automatically banned. LLM offload verifies attested model hashes, streams tokens, and falls back to local on timeout.
- **Fair-share credits:** Every node starts with a **100-credit free baseline** so weak PCs are never excluded; lending earns credits for priority.
- **PrivacyLedger:** Every borrowed and lent job is logged.

## CLI
```bash
sios power status
sios power borrow on|off
sios power lend on|off --night --max-cpu 40 --max-gpu 50 --max-temp 75
sios power limits --hours 22-7 --max-bw 25
```

## Chat (EN / FR / RU) & UI
- Say *"borrow power"*, *"lend my GPU at night"*, *"emprunter de la puissance"*, *"prêter mon GPU la nuit"*, *"занять мощность"*, or *"одолжить мой GPU ночью"*.
- UI glass card: `sios ui --demo-screen power`.
- Brain router: `suggest_network_brain()` offers *"Use a smarter brain from the network for this?"* on tight hardware.
