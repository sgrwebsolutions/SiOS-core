# How SiOS Ants Finds Other PCs (Zero Servers, Works Behind Home Routers)

## For Everyday Users (Plain Language)
- **No central server or company cloud:** SiOS Ants works like Bitcoin—regular PCs find each other directly, and nobody owns a central switchboard.
- **How your PC finds its first neighbor:** On day 1 it checks your local Wi-Fi first, then asks volunteer community seed addresses, and remembers healthy neighbors locally so it keeps working even if every seed ever disappears. You can also add a friend's PC with a short code or QR.
- **Works behind home Wi-Fi routers:** Most home routers block random incoming traffic. SiOS peers politely tell each other what address the router assigned, open a direct encrypted tunnel when possible, and only borrow a volunteer relay peer (which cannot read a single byte of your encrypted traffic) when a strict mobile/CGNAT router refuses direct connections.
- **You are always in control:** Ants is opt-in, every byte appears in your Weekly Privacy Receipt, and one click on the **Ants Kill Switch** stops all Ants traffic immediately.

## Technical Architecture (For Crypto & Networking Engineers)
### 1. Layered Anti-Eclipse Bootstrap (`src/sios/ants/addrman.py`)
1. **Persisted `AddrMan` (`addrman.json`):** Survives 100% seed loss. Bucketed by IPv4 `/16` and IPv6 `/32` netgroups (`max_per_netgroup=4`, outbound diversity `max_per_netgroup=1`) so an attacker flooding addresses from one or a few ASNs/prefixes cannot eclipse outbound slots.
2. **IPv6-First Selection:** Outbound ranking prefers native IPv6 endpoints when available.
3. **Signed DNS TXT Seeds:** `sios-seed=v1|<host>|<port>|<ed25519_pub>|<sig>` verified against pinned maintainer keys so DNS poisoning cannot hijack bootstrap.
4. **LAN mDNS/Multicast + Manual Friend Code (`SIOS-PEER-...`) + PEX.**

### 2. Decentralized NAT Traversal (`src/sios/ants/nat.py`, `relay_circuit.py`)
- **Zero-STUN Reflection:** Peers answer `REFLECT` UDP probes with observed `(ip, port)`; comparing two independent peers classifies `open_ipv6`, `open_ipv4`, `full_cone`, `port_restricted`, `symmetric`, and `double_nat_cgnat`.
- **Opt-In Port Mapping:** UPnP-IGD/NAT-PMP is strictly disabled by default.
- **Coordinated UDP Hole Punching + DCUtR Direct Upgrade:** Punchable NATs establish direct UDP paths; symmetric/CGNAT peers fall back to bandwidth-capped, zero-knowledge `RelayServer` circuits (forwarding only `ANT3` Noise_XX/ChaCha20-Poly1305 frames and rejecting plaintext), then attempt DCUtR-style direct upgrade when feasible.
- **Privacy & Kill Switch:** `send_ants_udp()` checks `PrivacyLedger.check_egress_allowed("ants", ...)` before every send and logs every packet to the hash-chained Weekly Privacy Receipt.
