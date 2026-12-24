# Running a Volunteer SiOS Ants Seed & Circuit Relay

Ants is a **serverless**, Bitcoin-inspired peer-to-peer network. No company or
central server owns it. New SiOS machines find the swarm through four layers:

1. **Persistent peer cache** (`peers.json`): returning PCs reconnect directly to
   healthy peers they already know.
2. **LAN UDP multicast** (`239.255.77.77:47777`): PCs on the same Wi-Fi/LAN
   discover each other with zero internet and zero seeds.
3. **Optional DNS TXT seeds** (`v=ants1;ip=...;port=...;id=...;relay=1`):
   lightweight DNS bootstrap records anyone can host on their own domain.
4. **Community signed seed list** (k-of-n Ed25519 signatures): volunteer nodes
   that help brand-new PCs join the Kademlia DHT and — if `--relay` is enabled —
   forward end-to-end encrypted frames for peers behind strict/carrier-grade NAT.

> **Rollout note:** `DEFAULT_SEED_LIST` and `DEFAULT_DNS_SEEDS` are shipped
> **empty** until community volunteers deploy public nodes and maintainers run
> the first k-of-n signing ceremony.

---

## 1. Quick Start: Run a Volunteer Seed (and Optional Circuit Relay)

Requirements: any Linux VPS or always-on home server with Python 3.11+,
`cryptography`, and one open UDP port (default `47770`).

```bash
# Seed only (Kademlia DHT + PEX bootstrap):
sios ants seed --host 0.0.0.0 --port 47770

# Seed + opt-in zero-knowledge circuit relay (helps peers behind CGNAT/symmetric NAT):
sios ants seed --host 0.0.0.0 --port 47770 --relay --max-circuits 64 --relay-rate-bps 65536
```

Print your node's seed entry & DNS TXT record so you can publish it or submit it
to a community seed list:

```bash
sios ants seed --host <YOUR_PUBLIC_IP> --port 47770 --relay --label "eu-volunteer-1" --print-entry
```

### Privacy & Liability Guarantees for Relay Operators

- **Zero-knowledge forwarding:** Relays ONLY forward frames prefixed with
  `ANT3` (Noise_XX handshakes and ChaCha20-Poly1305 AEAD ciphertext).
  Plaintext frames are rejected at both the schema layer and the relay manager.
  The relay operator **cannot read or modify** any traffic passing through.
- **Abuse & amplification protection:** Relays enforce per-peer token-bucket
  bandwidth limits (`--relay-rate-bps`), maximum concurrent circuits
  (`--max-circuits`), and automatic reputation banning for invalid/abusive peers.
- **Strict open schema & local ledger:** Even the seed/relay records every
  outgoing UDP byte in its own hash-chained `outgoing_ledger.jsonl`.

---

## 2. Firewall & systemd Unit Example

Open UDP port `47770`:

```bash
sudo ufw allow 47770/udp
```

Example `/etc/systemd/system/sios-ants-seed.service`:

```ini
[Unit]
Description=SiOS Ants Volunteer Seed & Zero-Knowledge Circuit Relay
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=sios-seed
ExecStart=/usr/bin/env sios ants seed --host 0.0.0.0 --port 47770 --relay --max-circuits 64
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

---

## 3. Optional DNS TXT Seed Record

Any community operator can publish a DNS TXT record on a subdomain (e.g.
`_ants.seeds.example.org`) using the output of `--print-entry`:

```text
v=ants1;ip=203.0.113.10;port=47770;id=<40-hex-node-id>;relay=1;label=eu-volunteer-1
```

Users can test or opt into a custom DNS seed domain via:

```bash
SIOS_ANTS_DNS_SEEDS="_ants.seeds.example.org" sios ants peers
```

---

## 4. Multi-Maintainer k-of-n Seed List Signing Ceremony

No single maintainer can unilaterally change the community seed list. We use a
**k-of-n Ed25519 signature threshold** (e.g. 2-of-3 or 3-of-5 independent keys):

1. **Draft the unsigned seed list** (`community-seeds.json`):
   ```json
   {
     "network": "sios-ants-mainnet",
     "seeds": [
       {
         "host": "203.0.113.10",
         "label": "eu-volunteer-1",
         "node_id": "<40-hex-node-id>",
         "port": 47770,
         "relay": true
       }
     ],
     "signatures": [],
     "updated": "2026-12-24",
     "v": 2
   }
   ```
2. **Each maintainer independently verifies** every volunteer seed is reachable,
   running Noise_XX, and matches its declared `node_id`, then signs offline:
   ```bash
   sios ants seed-sign community-seeds.json --key /path/to/maintainer1-ed25519.json
   sios ants seed-sign community-seeds.json --key /path/to/maintainer2-ed25519.json
   ```
3. **Anyone can verify the k-of-n quorum**:
   ```bash
   sios ants seed-sign community-seeds.json --verify \
     --threshold 2 \
     --trusted <maintainer1-pubkey-hex> \
     --trusted <maintainer2-pubkey-hex> \
     --trusted <maintainer3-pubkey-hex>
   ```
4. **Publish** `community-seeds.json` to GitHub releases / community mirrors.
   Even if every seed later goes offline, existing SiOS nodes keep running
   indefinitely via their local peer cache, LAN multicast, Kademlia DHT, and PEX.
