"""Deprecated backwards-compatibility alias package for sios.ants (legacy name: Hive).

All new code should import from sios.ants directly. This thin shim remains
only so legacy callers and compatibility tests continue to resolve.
"""

from __future__ import annotations

from sios.ants import (
    TIERS,
    TIER_FOR_PROFILE,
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

DEPRECATED_SHIM = True

__all__ = [
    "DEPRECATED_SHIM",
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
