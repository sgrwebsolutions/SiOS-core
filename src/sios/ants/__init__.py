"""Ants — SiOS's serverless peer-to-peer collective learning network (v3).

Canonical package for all Ants P2P, Noise_XX encryption, circuit relays,
privacy ledger, consent, quorum, and mirror modules.
Legacy 'sios.hive.*' imports remain available as thin compatibility aliases.
"""

from __future__ import annotations

import importlib
from typing import Any

TIERS = ("weak", "mid", "strong")
TIER_FOR_PROFILE = {"nano": "weak", "lite": "weak", "standard": "mid", "performance": "strong"}
ANTS_PROTOCOL_VERSION = 3

from sios.ants import (  # noqa: E402
    bulletin,
    cli,
    consent,
    impact,
    log,
    node,
    packet,
    privacy,
    quorum,
    relay,
    scrub,
    settings,
    signing,
    simulate,
    tierproof,
    transport,
    verifier,
)

_LAZY_SUBMODULES = frozenset(
    {
        "blockchain",
        "comfort_gate",
        "crypto",
        "daemon",
        "dht",
        "ledger",
        "relay_circuit",
        "reputation",
        "schema",
        "seeds",
        "verify_incoming",
        "verify_privacy",
    }
)


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"sios.ants.{name}")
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
