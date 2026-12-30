"""Impact, Honey Points, Ranks, and Genesis Bee badges.

Honey points are earned ONLY from verified useful work in the public log:
  - +10 honey when an improvement or recipe you authored is sealed
  - +2  honey for each verification you made that agreed with the final outcome
  - +1  honey for each independent bee that applied your sealed cell (max +20 per cell)
  - -5  honey if an authored packet is rejected as harmful
  - -3  honey if you vouched 'pass' for a packet that was rejected
  (Total honey is floored at 0.)

Honey points are non-transferable, have no token, no wallet and no monetary
value. Ranks: worker (0-19) -> guard (20-59) -> scout (60-149) -> queen's guard (150+).

Genesis Bee badge: permanently earned by any identity whose first verified
useful contribution (authored sealed packet, or correct verification of a
sealed/rejected packet) sits within the first GENESIS_ENTRY_LIMIT log entries
(or on/before SIOS_HIVE_GENESIS_CUTOFF if configured).
"""

from __future__ import annotations

import os
from collections import defaultdict
from typing import Any

from sios.ants import adaptive_live, quorum, settings
from sios.ants.log import HiveLog
from sios.ants.packet import packet_id

GENESIS_ENTRY_LIMIT = 100
MAX_APPLIED_HONEY_PER_CELL = 20

RANKS: list[tuple[int, str]] = [
    (150, "guardian"),
    (60, "soldier"),
    (20, "scout"),
    (0, "worker"),
]


def rank_for_honey(honey: int) -> str:
    for threshold, name in RANKS:
        if honey >= threshold:
            return name
    return "worker"


def collect_applied(log: HiveLog) -> dict[str, set[str]]:
    """Map target packet_id -> set of distinct author public keys that applied it."""
    gone = quorum.deleted_authors(log)
    out: dict[str, set[str]] = defaultdict(set)
    for _, p in log.packets("applied"):
        if p["author"] in gone:
            continue
        target = str(p["body"].get("target", ""))
        if target:
            out[target].add(p["author"])
    return dict(out)


def _genesis_cutoff_entries() -> int:
    try:
        return int(os.environ.get("SIOS_HIVE_GENESIS_ENTRIES", str(GENESIS_ENTRY_LIMIT)))
    except ValueError:
        return GENESIS_ENTRY_LIMIT


def _genesis_cutoff_day() -> str:
    return os.environ.get("SIOS_HIVE_GENESIS_CUTOFF", "").strip()


def genesis_bees(log: HiveLog, cells: dict[str, dict[str, Any]] | None = None) -> set[str]:
    """Identities whose first verified useful contribution sits in the Genesis window."""
    cells = cells if cells is not None else adaptive_live.live_cell_status(log)
    limit = _genesis_cutoff_entries()
    cutoff_day = _genesis_cutoff_day()
    gone = quorum.deleted_authors(log)
    winners: set[str] = set()

    for entry, p in log.packets():
        idx = int(entry.get("index", 0))
        day = str(p.get("time", ""))
        in_window = idx <= limit
        if cutoff_day:
            in_window = in_window or (day != "" and day <= cutoff_day)
        if not in_window:
            continue
        author = p["author"]
        if author in gone:
            continue
        ptype = p["type"]
        if ptype in {"improvement", "recipe"}:
            pid = packet_id(p)
            if cells.get(pid, {}).get("status") == "sealed":
                winners.add(author)
        elif ptype == "verification":
            target = str(p["body"].get("target", ""))
            verdict = p["body"].get("verdict")
            final = cells.get(target, {}).get("status")
            if (final == "sealed" and verdict == "pass") or (final == "rejected" and verdict == "fail"):
                winners.add(author)
    return winners


def compute_all(log: HiveLog) -> dict[str, dict[str, Any]]:
    """Compute honey, rank, genesis badge and counts for every author in the log."""
    imps = quorum.improvements(log)
    verifs = quorum.collect_verifications(log)
    applied = collect_applied(log)
    cells = adaptive_live.live_cell_status(log)
    rep = quorum.reputation(log)
    genesis = genesis_bees(log, cells)

    stats: dict[str, dict[str, Any]] = {}

    def ensure(pub: str, author_id: str = "") -> dict[str, Any]:
        if pub not in stats:
            stats[pub] = {
                "author": pub,
                "author_id": author_id or pub[:16],
                "shared_total": 0,
                "shared_sealed": 0,
                "shared_rejected": 0,
                "verifications_total": 0,
                "verifications_correct": 0,
                "verifications_wrong": 0,
                "bees_used_mine": set(),
                "honey": 0,
                "reputation": rep.get(pub, 0),
                "genesis": pub in genesis,
            }
        return stats[pub]

    for pid, p in imps.items():
        st = ensure(p["author"], p["author_id"])
        st["shared_total"] += 1
        final = cells.get(pid, {}).get("status")
        if final == "sealed":
            st["shared_sealed"] += 1
            st["honey"] += 10
            users = set(applied.get(pid, set())) - {p["author"]}
            # Also count independent verifiers who passed it as bees that tested/used it.
            for v in verifs.get(pid, []):
                if v["author"] != p["author"] and v["body"].get("verdict") == "pass":
                    users.add(v["author"])
            st["bees_used_mine"].update(users)
            st["honey"] += min(MAX_APPLIED_HONEY_PER_CELL, len(applied.get(pid, set()) - {p["author"]}))
        elif final == "rejected":
            st["shared_rejected"] += 1
            st["honey"] -= 5

    for pid, vs in verifs.items():
        final = cells.get(pid, {}).get("status")
        for v in vs:
            st = ensure(v["author"], v["author_id"])
            st["verifications_total"] += 1
            verdict = v["body"].get("verdict")
            if (final == "sealed" and verdict == "pass") or (final == "rejected" and verdict == "fail"):
                st["verifications_correct"] += 1
                st["honey"] += 2
            elif final == "rejected" and verdict == "pass":
                st["verifications_wrong"] += 1
                st["honey"] -= 3

    for st in stats.values():
        st["honey"] = max(0, int(st["honey"]))
        st["rank"] = rank_for_honey(st["honey"])
        st["bees_helped"] = len(st["bees_used_mine"])
        del st["bees_used_mine"]
    return stats


def my_impact(log: HiveLog) -> dict[str, Any]:
    local_helped = sum(1 for e in settings.read_sharing_log(limit=0) if e.get("event") == "apply")
    level = settings.get_level()
    if not settings.has_identity():
        return {
            "level": level,
            "author_id": "",
            "shared_total": 0,
            "shared_sealed": 0,
            "verifications_total": 0,
            "verifications_correct": 0,
            "bees_helped": 0,
            "hive_helped_me": local_helped,
            "honey": 0,
            "rank": "worker",
            "genesis": False,
            "reputation": 0,
        }
    me = settings.identity()
    all_stats = compute_all(log)
    mine = all_stats.get(
        me.public,
        {
            "author_id": me.node_id,
            "shared_total": 0,
            "shared_sealed": 0,
            "verifications_total": 0,
            "verifications_correct": 0,
            "bees_helped": 0,
            "honey": 0,
            "rank": "worker",
            "genesis": False,
            "reputation": 0,
        },
    )
    return {**mine, "level": level, "hive_helped_me": local_helped}


def format_impact(info: dict[str, Any]) -> str:
    badge = " | Genesis Ant" if info.get("genesis") else ""
    lines = [
        f"Your Ants impact (level: {info.get('level', 'off')}):",
        f"  Rank:   {info.get('rank', 'worker')} ({info.get('honey', 0)} honey points, non-transferable{badge})",
        f"  Shared: {info.get('shared_total', 0)} improvement(s)/recipe(s) ({info.get('shared_sealed', 0)} sealed)",
        f"  Checked: {info.get('verifications_total', 0)} verification(s) ({info.get('verifications_correct', 0)} agreed with the colony)",
        f"  Other ants helped by your work: {info.get('bees_helped', 0)}",
        f"  Times the Ants network helped this computer: {info.get('hive_helped_me', 0)}",
    ]
    return "\n".join(lines)
