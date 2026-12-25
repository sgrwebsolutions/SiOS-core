"""Independent network egress observer that cross-checks actual traffic against PrivacyLedger."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sios.privacy.ledger import load_privacy_policy, read_egress_entries, record_egress, save_privacy_policy


@dataclass
class ObservedEgress:
    process: str
    destination: str
    bytes_sent: int
    source: str = "proc_net"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EgressDiscrepancy:
    process: str
    destination: str
    observed_bytes: int
    logged_bytes: int
    unexplained_bytes: int
    auto_blocked: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_proc_net_dev_tx_bytes(proc_net_dev: Path = Path("/proc/net/dev")) -> int:
    """Read total non-loopback transmitted bytes from /proc/net/dev (independent kernel counter)."""
    if not proc_net_dev.is_file():
        return 0
    total = 0
    for line in proc_net_dev.read_text(encoding="utf-8", errors="ignore").splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        cols = rest.split()
        if len(cols) >= 9 and cols[8].isdigit():
            total += int(cols[8])
    return total


def cross_check_egress(
    observed: list[ObservedEgress],
    *,
    base_dir: Path | None = None,
    tolerance_pct: float = 15.0,
    min_slack_bytes: int = 2048,
) -> list[EgressDiscrepancy]:
    """Cross-check independently observed outbound traffic against UnifiedPrivacyLedger.

    Flags any process/destination whose observed outbound bytes exceed logged bytes beyond tolerance,
    and auto-blocks the offending process when policy.auto_block_unexplained is enabled.
    """
    entries = read_egress_entries(base_dir)
    logged_by_key: dict[tuple[str, str], int] = {}
    for e in entries:
        if e.get("blocked"):
            continue
        key = (str(e.get("process", "sios")).lower(), str(e.get("destination", "")).lower())
        logged_by_key[key] = logged_by_key.get(key, 0) + int(e.get("bytes_sent", 0))

    obs_by_key: dict[tuple[str, str], int] = {}
    for o in observed:
        key = (o.process.lower(), o.destination.lower())
        obs_by_key[key] = obs_by_key.get(key, 0) + max(0, int(o.bytes_sent))

    pol = load_privacy_policy(base_dir)
    pol_changed = False
    discrepancies: list[EgressDiscrepancy] = []

    for (proc, dest), obs_b in obs_by_key.items():
        log_b = logged_by_key.get((proc, dest), 0)
        allowed = log_b + max(min_slack_bytes, int(log_b * (tolerance_pct / 100.0)))
        if obs_b > allowed:
            unexplained = obs_b - log_b
            auto_blk = False
            if pol.auto_block_unexplained and proc not in [a.lower() for a in pol.blocked_apps]:
                pol.blocked_apps.append(proc)
                pol_changed = True
                auto_blk = True
            human_sz = f"{unexplained / (1024*1024):.2f} MB" if unexplained >= 1024 * 1024 else f"{unexplained / 1024:.1f} KB"
            msg = f"UNEXPLAINED {human_sz} to {dest} by process {proc} (observed {obs_b} B vs logged {log_b} B)"
            discrepancies.append(EgressDiscrepancy(
                process=proc, destination=dest, observed_bytes=obs_b,
                logged_bytes=log_b, unexplained_bytes=unexplained,
                auto_blocked=auto_blk, message=msg,
            ))
            record_egress(
                "observer_alert", dest, unexplained, encrypted=False,
                reason=msg, process=proc, blocked=auto_blk, base_dir=base_dir,
            )
    if pol_changed:
        save_privacy_policy(pol, base_dir)
    return discrepancies
