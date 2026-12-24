"""Ants — SiOS's serverless peer-to-peer collective learning network (v3).

Canonical package for all Ants P2P, Noise_XX encryption, circuit relays,
privacy ledger, consent, quorum, and mirror modules.
Legacy 'sios.hive.*' imports remain available as thin compatibility aliases.
"""

from __future__ import annotations

TIERS = ("weak", "mid", "strong")
TIER_FOR_PROFILE = {"nano": "weak", "lite": "weak", "standard": "mid", "performance": "strong"}
ANTS_PROTOCOL_VERSION = 3

from sios.ants import (  # noqa: E402
    bulletin,
    cli,
    comfort_gate,
    consent,
    crypto,
    daemon,
    dht,
    impact,
    ledger,
    log,
    node,
    packet,
    privacy,
    quorum,
    relay,
    relay_circuit,
    reputation,
    schema,
    scrub,
    seeds,
    settings,
    signing,
    simulate,
    tierproof,
    transport,
    verifier,
    verify_incoming,
)

__all__ = [
    "ANTS_PROTOCOL_VERSION",
    "TIERS",
    "TIER_FOR_PROFILE",
    "bulletin",
    "cli",
    "comfort_gate",
    "consent",
    "crypto",
    "daemon",
    "dht",
    "impact",
    "ledger",
    "log",
    "node",
    "packet",
    "privacy",
    "quorum",
    "relay",
    "relay_circuit",
    "reputation",
    "schema",
    "scrub",
    "seeds",
    "settings",
    "signing",
    "simulate",
    "tierproof",
    "transport",
    "verifier",
    "verify_incoming",
]
