"""Ants — SiOS's serverless peer-to-peer collective learning network (v2).

Canonical package name for the peer network (replaces the legacy internal name
'sios.hive' while keeping full backwards compatibility with 'sios.hive.*').
"""

from __future__ import annotations

from sios.hive import (
    TIERS,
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

ANTS_PROTOCOL_VERSION = 2

__all__ = [
    "ANTS_PROTOCOL_VERSION",
    "TIERS",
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
