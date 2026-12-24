"""Proof of verification: reputation, rate limits and the sealing quorum.

An improvement becomes a "sealed cell" only when independent bees on every
hardware class (weak, mid and strong) re-tested it and confirmed it improves
things on their own machine. Because the quorum needs distinct hardware
classes, a swarm of fake bees on one class (a Sybil attack) cannot seal.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sios.hive import TIERS
from sios.hive.log import HiveLog
from sios.hive.packet import packet_id

MAX_IMPROVEMENTS_PER_AUTHOR_PER_DAY = 5
MAX_VERIFICATIONS_PER_AUTHOR_PER_DAY = 50
MAX_BULLETIN_PER_AUTHOR_PER_DAY = 10


def deleted_authors(log: HiveLog) -> set[str]:
    """Authors who asked for their contributions to be deleted (GDPR)."""
    return {p["author"] for _, p in log.packets("delete")}


def withdrawn_targets(log: HiveLog) -> set[str]:
    out: set[str] = set()
    for _, p in log.packets("delete"):
        out.update(str(t) for t in p["body"].get("targets") or [])
    return out


def rate_limited(log: HiveLog) -> set[str]:
    """Packet ids ignored because their author went over the daily limit."""
    limits = {
        "improvement": MAX_IMPROVEMENTS_PER_AUTHOR_PER_DAY,
        "verification": MAX_VERIFICATIONS_PER_AUTHOR_PER_DAY,
        "bulletin": MAX_BULLETIN_PER_AUTHOR_PER_DAY,
        "recipe": MAX_IMPROVEMENTS_PER_AUTHOR_PER_DAY,
    }
    counts: dict[tuple[str, str, str], int] = defaultdict(int)
    ignored: set[str] = set()
    for _, p in log.packets():
        limit = limits.get(p["type"])
        if limit is None:
            continue
        key = (p["author"], p["type"], str(p.get("time", "")))
        counts[key] += 1
        if counts[key] > limit:
            ignored.add(packet_id(p))
    return ignored


def collect_verifications(log: HiveLog) -> dict[str, list[dict[str, Any]]]:
    ignored = rate_limited(log)
    gone = deleted_authors(log)
    by_target: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for _, p in log.packets("verification"):
        if packet_id(p) in ignored or p["author"] in gone:
            continue
        by_target[str(p["body"].get("target", ""))].append(p)
    return by_target


def improvements(log: HiveLog) -> dict[str, dict[str, Any]]:
    ignored = rate_limited(log)
    gone = deleted_authors(log)
    withdrawn = withdrawn_targets(log)
    out = {}
    for _, p in log.packets():
        if p["type"] not in {"improvement", "recipe"}:
            continue
        pid = packet_id(p)
        if pid in ignored or p["author"] in gone or pid in withdrawn:
            continue
        out[pid] = p
    return out


def reputation(log: HiveLog) -> dict[str, int]:
    """Reputation earned from verified contributions, lost for rejected ones.

    +2 when an authored improvement is sealed; -2 when independent bees
    found it harmful; +1 per honest verification that agrees with the final
    outcome; -3 for a verification that claimed a harmful packet was good.
    """
    imps = improvements(log)
    verifs = collect_verifications(log)
    rep: dict[str, int] = defaultdict(int)
    outcomes: dict[str, str] = {}
    for pid, p in imps.items():
        status = _status(pid, p, verifs.get(pid, []), rep=None)
        outcomes[pid] = status
        if status == "sealed":
            rep[p["author"]] += 2
        elif status == "rejected":
            rep[p["author"]] -= 2
    for pid, vs in verifs.items():
        final = outcomes.get(pid)
        if final not in {"sealed", "rejected"}:
            continue
        for v in vs:
            verdict = v["body"].get("verdict")
            if (final == "sealed" and verdict == "pass") or (final == "rejected" and verdict == "fail"):
                rep[v["author"]] += 1
            elif final == "rejected" and verdict == "pass":
                rep[v["author"]] -= 3
    return dict(rep)


def _votes(pid: str, author: str, verifs: list[dict[str, Any]], rep: dict[str, int] | None) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Latest verdict per verifier, grouped by the verifier's hardware class."""
    latest: dict[str, dict[str, Any]] = {}
    for v in verifs:
        if v["author"] == author:
            continue  # the author cannot verify their own improvement
        latest[v["author"]] = v
    passes: dict[str, set[str]] = defaultdict(set)
    fails: dict[str, set[str]] = defaultdict(set)
    verdicts = {}
    for verifier, v in latest.items():
        if rep is not None and rep.get(verifier, 0) < 0:
            continue  # bees that vouched for harmful packets lose their vote
        verdict = str(v["body"].get("verdict"))
        verdicts[verifier] = verdict
        if verdict == "pass":
            passes[v["tier"]].add(verifier)
        elif verdict == "fail":
            fails[v["tier"]].add(verifier)
    return verdicts, {"passes": passes, "fails": fails}  # type: ignore[dict-item]


def _status(pid: str, packet: dict[str, Any], verifs: list[dict[str, Any]], rep: dict[str, int] | None) -> str:
    _, groups = _votes(pid, packet["author"], verifs, rep)
    passes, fails = groups["passes"], groups["fails"]
    if any(fails.get(t) for t in TIERS):
        return "rejected"
    if all(passes.get(t) for t in TIERS):
        return "sealed"
    return "pending"


def cell_status(log: HiveLog) -> dict[str, dict[str, Any]]:
    """Status of every improvement and recipe in the log: sealed, rejected or pending."""
    imps = improvements(log)
    verifs = collect_verifications(log)
    rep = reputation(log)
    out: dict[str, dict[str, Any]] = {}
    for pid, p in imps.items():
        verdicts, groups = _votes(pid, p["author"], verifs.get(pid, []), rep)
        passes, fails = groups["passes"], groups["fails"]
        status = _status(pid, p, verifs.get(pid, []), rep)
        reasons = []
        if status == "rejected":
            reasons = [f"bees on {t} hardware found it did not improve things" for t in TIERS if fails.get(t)]
        elif status == "pending":
            missing = [t for t in TIERS if not passes.get(t)]
            reasons = ["waiting for confirmation from " + ", ".join(missing) + " hardware"]
        out[pid] = {
            "status": status,
            "title": p["body"].get("title", ""),
            "author_id": p["author_id"],
            "author_tier": p["tier"],
            "pass_tiers": sorted(t for t in TIERS if passes.get(t)),
            "fail_tiers": sorted(t for t in TIERS if fails.get(t)),
            "verifications": len(verdicts),
            "reasons": reasons,
        }
    return out


def sealed_ids(log: HiveLog) -> list[str]:
    return [pid for pid, s in cell_status(log).items() if s["status"] == "sealed"]
