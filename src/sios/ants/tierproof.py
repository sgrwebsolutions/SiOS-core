"""Cheap self-benchmark plausibility proof for hardware tier claims.

A bee attaches a small timing fingerprint (a fixed SHA-256 micro-benchmark
plus coarse core and RAM buckets) to its packets. Other bees check that the
claimed hardware class (weak / mid / strong) is plausible for those numbers.

Honest limit: this is a cheap plausibility signal, NOT cryptographic
hardware attestation (TPM/TEE). A determined attacker can still spoof JSON
fields; it raises the bar against lazy misconfiguration and casual Sybils.
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any

BENCH_ITERS = 30000


def _ram_gb() -> int:
    try:
        for line in open("/proc/meminfo", encoding="utf-8"):
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                return max(1, round(kb / (1024 * 1024)))
    except (OSError, ValueError):
        pass
    return 4


def _bucket_cores(cores: int) -> str:
    if cores <= 2:
        return "1-2"
    if cores <= 4:
        return "3-4"
    if cores <= 8:
        return "5-8"
    return "9+"


def _bucket_ram(ram_gb: int) -> str:
    if ram_gb <= 4:
        return "<=4G"
    if ram_gb <= 8:
        return "5-8G"
    if ram_gb <= 16:
        return "9-16G"
    return "17G+"


def measure(claimed_tier: str, *, simulated: bool = False) -> dict[str, Any]:
    """Produce a cheap self-benchmark proof for the claimed tier."""
    if simulated:
        # Used by local simulations where one machine plays weak/mid/strong bees.
        presets = {
            "weak": {"bench_ms": 95.0, "cores_bucket": "1-2", "ram_bucket": "<=4G"},
            "mid": {"bench_ms": 38.0, "cores_bucket": "5-8", "ram_bucket": "9-16G"},
            "strong": {"bench_ms": 14.0, "cores_bucket": "9+", "ram_bucket": "17G+"},
        }
        base = presets.get(claimed_tier, presets["mid"])
        return {"v": 1, "claimed_tier": claimed_tier, **base}

    t0 = time.perf_counter()
    h = b"sios-tier-proof"
    for _ in range(BENCH_ITERS):
        h = hashlib.sha256(h).digest()
    ms = round((time.perf_counter() - t0) * 1000.0, 2)
    cores = os.cpu_count() or 1
    ram = _ram_gb()
    return {
        "v": 1,
        "claimed_tier": claimed_tier,
        "bench_ms": ms,
        "cores_bucket": _bucket_cores(cores),
        "ram_bucket": _bucket_ram(ram),
    }


def check_plausible(tier: str, proof: Any) -> tuple[bool, str]:
    """Check whether a tier_proof is plausible for the claimed tier.

    Missing proof is tolerated for v0 backward compatibility; an attached
    proof that clearly contradicts the claimed tier is rejected.
    """
    if proof is None:
        return True, ""
    if not isinstance(proof, dict):
        return False, "tier_proof is not an object"
    claimed = str(proof.get("claimed_tier", tier))
    if claimed != tier:
        return False, f"tier_proof claims {claimed}, packet claims {tier}"
    try:
        ms = float(proof.get("bench_ms", -1))
    except (TypeError, ValueError):
        return False, "tier_proof bench_ms is invalid"
    if ms <= 0 or ms > 60000:
        return False, "tier_proof bench_ms is out of range"
    cores = str(proof.get("cores_bucket", ""))
    ram = str(proof.get("ram_bucket", ""))
    if tier == "strong":
        if cores == "1-2" or ram == "<=4G":
            return False, "strong tier proof has weak hardware buckets"
        if ms > 250.0:
            return False, "strong tier proof timing is too slow"
    elif tier == "mid":
        if ms > 600.0:
            return False, "mid tier proof timing is too slow"
    return True, ""
