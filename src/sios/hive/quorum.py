"""Proof of verification: reputation, honey weighting, rate limits, and quorum.

An improvement becomes a "sealed cell" only when independent bees on every
hardware class (weak, mid and strong) re-tested it and confirmed it improves
things on their own machine. Because the quorum needs distinct hardware
classes, a swarm of fake bees on one class (a Sybil attack) cannot seal.

In v1, one bad verifier can no longer permanently veto a good improvement:
each tier uses reputation-and-honey-weighted votes. A tier passes when
pass_weight >= 1 and either fail_weight == 0 or pass_weight >= 2 * fail_weight.
When pass_weight < 2 * fail_weight (e.g., 1 pass vs 1 fail), the packet is
rejected until additional independent verifiers re-verify and establish a
clear >= 2:1 weighted supermajority.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sios.hive import TIERS
from sios.hive.log import HiveLog
from sios.hive.packet import packet_id
from sios.hive.tierproof import check_plausible

MAX_IMPROVEMENTS_PER_AUTHOR_PER_DAY = 5
MAX_VERIFICATIONS_PER_AUTHOR_PER_DAY = 50
MAX_BULLETIN_PER_AUTHOR_PER_DAY = 10
MAX_APPLIED_PER_AUTHOR_PER_DAY = 50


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
        "applied": MAX_APPLIED_PER_AUTHOR_PER_DAY,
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
        if "tier_proof" in p and not check_plausible(str(p.get("tier", "")), p.get("tier_proof"))[0]:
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


def vote_weight(rep_score: int, honey: int = 0) -> int:
    """Reputation and honey strengthen a bee's vote (capped at 4; 0 if negative rep)."""
    if rep_score < 0:
        return 0
    bonus = min(3, max(0, rep_score) // 5 + max(0, honey) // 40)
    return 1 + bonus


def _votes(
    pid: str,
    author: str,
    verifs: list[dict[str, Any]],
    rep: dict[str, int] | None,
    honey_map: dict[str, int] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Collect latest verdict per distinct verifier (excluding author and negative rep)."""
    verdicts: dict[str, dict[str, Any]] = {}
    for v in verifs:
        verifier = v["author"]
        if verifier == author:
            continue
        if rep is not None and rep.get(verifier, 0) < 0:
            continue
        # Latest verdict from a verifier wins (allows re-verification / appeals).
        verdicts[verifier] = v

    passes: dict[str, set[str]] = {t: set() for t in TIERS}
    fails: dict[str, set[str]] = {t: set() for t in TIERS}
    pass_weights: dict[str, int] = {t: 0 for t in TIERS}
    fail_weights: dict[str, int] = {t: 0 for t in TIERS}

    for verifier, v in verdicts.items():
        tier = v["tier"]
        if tier not in TIERS:
            continue
        verdict = v["body"].get("verdict")
        w = vote_weight(rep.get(verifier, 0) if rep else 0, honey_map.get(verifier, 0) if honey_map else 0)
        if w <= 0:
            continue
        if verdict == "pass":
            passes[tier].add(verifier)
            pass_weights[tier] += w
        elif verdict == "fail":
            fails[tier].add(verifier)
            fail_weights[tier] += w

    return verdicts, {
        "passes": passes,
        "fails": fails,
        "pass_weights": pass_weights,
        "fail_weights": fail_weights,
    }


def tier_outcome(pass_weight: int, fail_weight: int) -> str:
    """Weighted decision for one hardware tier: 'pass', 'fail', or 'pending'."""
    if fail_weight > 0:
        if pass_weight >= 2 * fail_weight:
            return "pass"  # Clear weighted supermajority overrides a single bad veto.
        return "fail"
    if pass_weight >= 1:
        return "pass"
    return "pending"


def _status(
    pid: str,
    packet: dict[str, Any],
    verifs: list[dict[str, Any]],
    rep: dict[str, int] | None,
    honey_map: dict[str, int] | None = None,
) -> str:
    _, groups = _votes(pid, packet["author"], verifs, rep, honey_map)
    pw, fw = groups["pass_weights"], groups["fail_weights"]
    outcomes = {t: tier_outcome(pw[t], fw[t]) for t in TIERS}
    if any(outcomes[t] == "fail" for t in TIERS):
        return "rejected"
    if all(outcomes[t] == "pass" for t in TIERS):
        return "sealed"
    return "pending"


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


def _preliminary_honey(imps: dict[str, dict[str, Any]], verifs: dict[str, list[dict[str, Any]]], rep: dict[str, int]) -> dict[str, int]:
    honey: dict[str, int] = defaultdict(int)
    for pid, p in imps.items():
        status = _status(pid, p, verifs.get(pid, []), rep=rep)
        if status == "sealed":
            honey[p["author"]] += 10
        elif status == "rejected":
            honey[p["author"]] = max(0, honey[p["author"]] - 5)
        for v in verifs.get(pid, []):
            verdict = v["body"].get("verdict")
            if (status == "sealed" and verdict == "pass") or (status == "rejected" and verdict == "fail"):
                honey[v["author"]] += 2
            elif status == "rejected" and verdict == "pass":
                honey[v["author"]] = max(0, honey[v["author"]] - 3)
    return dict(honey)


def cell_status(log: HiveLog) -> dict[str, dict[str, Any]]:
    """Status of every improvement and recipe in the log: sealed, rejected or pending."""
    imps = improvements(log)
    verifs = collect_verifications(log)
    rep = reputation(log)
    honey_map = _preliminary_honey(imps, verifs, rep)
    out: dict[str, dict[str, Any]] = {}
    for pid, p in imps.items():
        verdicts, groups = _votes(pid, p["author"], verifs.get(pid, []), rep, honey_map)
        pw, fw = groups["pass_weights"], groups["fail_weights"]
        outcomes = {t: tier_outcome(pw[t], fw[t]) for t in TIERS}
        status = _status(pid, p, verifs.get(pid, []), rep, honey_map)
        reasons = []
        veto_overridden = [t for t in TIERS if fw[t] > 0 and outcomes[t] == "pass"]
        if status == "rejected":
            reasons = [f"bees on {t} hardware found it did not improve things" for t in TIERS if outcomes[t] == "fail"]
        elif status == "pending":
            missing = [t for t in TIERS if outcomes[t] != "pass"]
            reasons = ["waiting for confirmation from " + ", ".join(missing) + " hardware"]
        if veto_overridden and status == "sealed":
            reasons.append(f"isolated fail vote(s) on {', '.join(veto_overridden)} overridden by weighted majority")
        out[pid] = {
            "status": status,
            "title": p["body"].get("title", ""),
            "author_id": p["author_id"],
            "author_tier": p["tier"],
            "pass_tiers": sorted(t for t in TIERS if outcomes[t] == "pass"),
            "fail_tiers": sorted(t for t in TIERS if outcomes[t] == "fail"),
            "pass_weights": pw,
            "fail_weights": fw,
            "veto_overridden": veto_overridden,
            "verifications": len(verdicts),
            "reasons": reasons,
        }
    return out


def sealed_ids(log: HiveLog) -> list[str]:
    return [pid for pid, s in cell_status(log).items() if s["status"] == "sealed"]
