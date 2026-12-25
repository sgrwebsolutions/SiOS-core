# ADR 0054: Ants Real-Internet Bootstrapping & Decentralized NAT Traversal

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
Ants is SiOS's decentralized peer network (Bitcoin-inspired, zero central servers, verifiable privacy, instant kill switch). Prior tests proved loopback/LAN discovery, leaving real-internet bootstrapping, anti-eclipse defense, and home-router NAT traversal unproven.

## Decision
1. **Bitcoin-style `AddrMan` (`src/sios/ants/addrman.py`):** Persisted address book bucketed by IPv4 `/16` and IPv6 `/32` netgroups with strict anti-eclipse caps, IPv6-first outbound selection, signed DNS TXT seeds, and manual `SIOS-PEER-` friend codes.
2. **Decentralized NAT Traversal (`src/sios/ants/nat.py`):** Peer-to-peer `REFLECT` NAT classification (zero central STUN), opt-in UPnP-IGD probe, coordinated UDP hole punching, zero-knowledge `ANT3` circuit relay fallback (`RelayServer`) with DCUtR-like direct upgrade, and mandatory `PrivacyLedger` kill-switch/logging enforcement.
3. **Real Linux NetNS + Kernel `nftables` Proof (`tests/real/18_ants_nat_real.sh`):** Exercises real `unshare -Urn`, `veth`, kernel `nftables masquerade`, real `AF_INET6`, 4 NAT classes + IPv6-only home, seeds-dead cache recovery, eclipse attack resistance, zero-knowledge relay, kill switch, Privacy Receipt verification, and latency/loss shaping.

## Verification
- Unit tests: `tests/test_ants_bootstrap.py` (3/3)
- Real Linux NetNS + kernel `nftables` proof: `tests/real/18_ants_nat_real.sh`
- Clean-chroot E2E Scenario Z (`tools/e2e/harness.py`)
