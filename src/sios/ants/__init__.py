"""Ants — SiOS's serverless peer-to-peer collective learning network (v3).

Canonical package for all Ants P2P, Noise_XX encryption, circuit relays,
privacy ledger, consent, quorum, and mirror modules.
Legacy 'sios.hive.*' imports remain available as thin compatibility aliases.
All submodules are loaded lazily via PEP 562 __getattr__ so probing Ants
status on weak hardware does not eagerly import signing/quorum/relay stacks.
"""

from __future__ import annotations

import importlib
from typing import Any

TIERS = ("weak", "mid", "strong")
TIER_FOR_PROFILE = {"nano": "weak", "lite": "weak", "standard": "mid", "performance": "strong"}
ANTS_PROTOCOL_VERSION = 3

_LAZY_SUBMODULES = frozenset(
    {
        "adaptive_quorum",
        "blockchain",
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
        "verify_privacy",
    }
)


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        mod = importlib.import_module(f"sios.ants.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ANTS_PROTOCOL_VERSION",
    "TIERS",
    "TIER_FOR_PROFILE",
    "bulletin",
    "cli",
    "consent",
    "impact",
    "log",
    "node",
    "packet",
    "privacy",
    "quorum",
    "relay",
    "scrub",
    "settings",
    "signing",
    "simulate",
    "tierproof",
    "transport",
    "verifier",
]
