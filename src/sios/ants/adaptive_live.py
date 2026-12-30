"""Live adaptive verification for the real Ants update path (ADR 0188).

Upgrade 110 built the adaptive quorum (phases, per-tier seals, staged rollout,
auto rollback) as a library. This module connects it to the production path:

  - phase detection from the local shared log (distinct authors, coarse
    network prefixes observed locally, persisted hysteresis state);
  - sealing through evaluate_adaptive_seal with trusted maintainer keys taken
    from the release root keys (empty until the key ceremony, so the
    Bootstrap phase seals nothing and says so);
  - per-tier applicability and staged rollout (10% -> 50% -> 100%) rebuilt
    from signed post-apply verification reports in the log plus this
    computer's own local reports;
  - local apply through apply_packet_with_auto_rollback.

The old weak+mid+strong quorum is used only by _fallback_status, and only
when the phase cannot be determined; that fallback never seals anything.
"""

from __future__ import annotations

import ipaddress
import json
from datetime import date
from pathlib import Path
from typing import Any

from sios import journal
from sios.ants import TIERS
from sios.ants.adaptive_quorum import (
    PHASE_BOOTSTRAP,
    PHASES,
    AdaptiveQuorumPolicy,
    BeeRecord,
    QuorumPhaseStateMachine,
    RolloutState,
    StagedRolloutManager,
    apply_packet_with_auto_rollback,
    evaluate_adaptive_seal,
    sanitize_verification_metrics,
    snapshot_from_bees,
)
from sios.ants.log import HiveLog
from sios.ants.packet import make_packet, packet_id

COSIGN_TYPE = "cosign"
FALLBACK_PHASE = "unknown"
NO_KEYS_NOTE = (
    "No maintainer keys are configured yet (release key ceremony pending), "
    "so Bootstrap cannot seal any Ants improvement: nothing from Ants is applied."
)


def trusted_maintainer_keys() -> set[str]:
    """Maintainer public keys allowed to co-sign in Bootstrap (release root keys)."""
    from sios.updates import tuf

    keys = getattr(tuf, "DEFAULT_RELEASE_ROOT_KEYS", {}) or {}
    values = keys.values() if isinstance(keys, dict) else keys
    return {str(k) for k in values if isinstance(k, str) and k}


def _state_dir(log: HiveLog) -> Path:
    return Path(log.root).parent


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def coarse_prefix(ip: str) -> str:
    """Coarse network bucket (/16 for IPv4, /32 for IPv6); loopback is one bucket."""
    try:
        addr = ipaddress.ip_address(str(ip))
    except ValueError:
        return ""
    if addr.is_loopback:
        return "loopback"
    bits = 16 if addr.version == 4 else 32
    return str(ipaddress.ip_network(f"{addr}/{bits}", strict=False))


def record_peer_observation(log_root: Path, author_id: str, ip: str) -> None:
    """Remember locally which coarse network prefix a packet author was seen from.

    Stored only on this computer; never shared.
    """
    prefix = coarse_prefix(ip)
    if not prefix or not author_id:
        return
    path = Path(log_root).parent / "adaptive_peers.json"
    data = _read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    if data.get(author_id) == prefix:
        return
    data[str(author_id)] = prefix
    _write_json(path, data)


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def network_bees(log: HiveLog, *, today: date | None = None) -> list[BeeRecord]:
    """Distinct packet authors in the log as locally observed bees."""
    now = today or date.today()
    prefixes = _read_json(_state_dir(log) / "adaptive_peers.json", {})
    if not isinstance(prefixes, dict):
        prefixes = {}
    first: dict[str, date] = {}
    last: dict[str, date] = {}
    tiers: dict[str, str] = {}
    ids: dict[str, str] = {}
    for _, p in log.packets():
        author = str(p.get("author", ""))
        day = _day(p.get("time"))
        if not author or day is None:
            continue
        first[author] = min(first.get(author, day), day)
        last[author] = max(last.get(author, day), day)
        tiers[author] = str(p.get("tier", ""))
        ids[author] = str(p.get("author_id", ""))
    bees = []
    for author, start in first.items():
        bees.append(
            BeeRecord(
                bee_id=author,
                tier=tiers.get(author, ""),
                net_prefix=str(prefixes.get(ids.get(author, ""), "")),
                age_days=max(0, (now - start).days),
                reputation=0,
                last_seen_days_ago=max(0, (now - last[author]).days),
            )
        )
    return bees


def detect_phase(log: HiveLog, *, attack: bool = False, persist: bool = True) -> dict[str, Any]:
    """Detect the adaptive phase with persisted hysteresis. Raises on bad state."""
    policy = AdaptiveQuorumPolicy()
    path = _state_dir(log) / "adaptive_phase.json"
    saved = _read_json(path, {})
    previous = saved.get("phase", PHASE_BOOTSTRAP) if isinstance(saved, dict) else PHASE_BOOTSTRAP
    if previous not in PHASES:
        raise ValueError(f"unknown stored phase {previous!r}")
    bees = network_bees(log)
    snapshot = snapshot_from_bees(bees, policy=policy, sustained_diverse_days=0, attack_or_split_view_detected=attack)
    machine = QuorumPhaseStateMachine(policy, initial_phase=previous)
    transition = machine.evaluate(snapshot)
    if persist and (transition.changed or not path.is_file()):
        _write_json(path, {"phase": machine.phase, "reason": transition.reason})
    prefixes = {b.bee_id: b.net_prefix for b in bees if b.net_prefix}
    eligible = snapshot.active_bees
    return {
        "phase": machine.phase,
        "reason": transition.reason,
        "snapshot": snapshot,
        "peer_prefixes": prefixes,
        "observed_bees": len(bees),
        "eligible_bees": eligible,
    }


def _fallback_status(log: HiveLog, why: str) -> dict[str, dict[str, Any]]:
    """Only production use of the old quorum: phase unknown, so never seal."""
    from sios.ants import quorum

    out: dict[str, dict[str, Any]] = {}
    for pid, st in quorum.cell_status(log).items():
        old = str(st.get("status", "pending"))
        out[pid] = {
            "status": "rejected" if old == "rejected" else "pending",
            "title": st.get("title", ""),
            "phase": FALLBACK_PHASE,
            "sealed_tiers": [],
            "waiting_tiers": list(TIERS),
            "reasons": [f"adaptive phase could not be determined ({why}); fail-closed fallback, nothing is sealed"],
            "fallback": True,
        }
    return out


def _collect(log: HiveLog) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    from sios.ants import quorum

    ignored = quorum.rate_limited(log)
    gone = quorum.deleted_authors(log)
    withdrawn = quorum.withdrawn_targets(log)
    targets: dict[str, dict[str, Any]] = {}
    for _, p in log.packets():
        if p.get("type") not in {"improvement", "recipe"}:
            continue
        pid = packet_id(p)
        if pid in ignored or p.get("author") in gone or pid in withdrawn:
            continue
        targets[pid] = p
    verifs: dict[str, list[dict[str, Any]]] = {}
    for _, p in log.packets("verification"):
        if packet_id(p) in ignored or p.get("author") in gone:
            continue
        verifs.setdefault(str(p["body"].get("target", "")), []).append(p)
    cosigns = [p for _, p in log.packets(COSIGN_TYPE) if p.get("author") not in gone]
    return targets, verifs, cosigns


def _cosigns_for(cosigns: list[dict[str, Any]], pid: str) -> list[dict[str, Any]]:
    out = []
    for p in cosigns:
        inner = (p.get("body") or {}).get("cosign")
        if isinstance(inner, dict) and str(inner.get("target", "")) == pid:
            out.append(inner)
    return out


def live_cell_status(log: HiveLog, *, attack: bool = False) -> dict[str, dict[str, Any]]:
    """Adaptive status of every improvement and recipe in the log."""
    try:
        det = detect_phase(log, attack=attack)
    except Exception as exc:  # any failure to detect the phase fails closed
        return _fallback_status(log, type(exc).__name__)
    phase = det["phase"]
    if phase not in PHASES:
        return _fallback_status(log, "invalid phase")
    trusted = trusted_maintainer_keys()
    targets, verifs, cosigns = _collect(log)
    out: dict[str, dict[str, Any]] = {}
    for pid, packet in targets.items():
        res = evaluate_adaptive_seal(
            packet,
            verifs.get(pid, []),
            phase=phase,
            snapshot=det["snapshot"],
            cosigns=_cosigns_for(cosigns, pid),
            trusted_maintainers=trusted,
            peer_prefixes=det["peer_prefixes"],
        )
        reasons = list(res.get("reasons") or [])
        if phase == PHASE_BOOTSTRAP and not trusted and res.get("status") != "rejected":
            reasons.append(NO_KEYS_NOTE)
        out[pid] = {
            "status": res["status"],
            "title": str(packet["body"].get("title", packet["body"].get("target", ""))),
            "type": packet.get("type"),
            "phase": phase,
            "sealed_tiers": list(res.get("sealed_tiers") or []),
            "waiting_tiers": list(res.get("waiting_tiers") or []),
            "cosign_verified": bool(res.get("cosign_verified")),
            "passing_bees": int(res.get("passing_bees", 0)),
            "harm_reports": int(res.get("harm_reports", 0)),
            "reasons": reasons,
            "fallback": False,
        }
    return out


def make_cosign_packet(maintainer: Any, target_packet_id: str, tier: str = "mid") -> dict[str, Any]:
    """Wrap a maintainer co-signature in a shareable Ants packet."""
    from sios.ants.adaptive_quorum import sign_maintainer_cosign

    return make_packet(maintainer, COSIGN_TYPE, tier, {"cosign": sign_maintainer_cosign(maintainer, target_packet_id)})


def check_cosign_packet(packet: dict[str, Any]) -> tuple[bool, str]:
    """A cosign packet must carry a co-signature made by its own author."""
    inner = (packet.get("body") or {}).get("cosign")
    if not isinstance(inner, dict):
        return False, "cosign packet has no co-signature"
    if set((packet.get("body") or {}).keys()) != {"cosign"}:
        return False, "cosign packet has unexpected fields"
    if str(inner.get("maintainer", "")) != str(packet.get("author", "")):
        return False, "co-signature was not made by the packet author"
    target = str(inner.get("target", ""))
    if len(target) != 64:
        return False, "co-signature target is not a packet id"
    return True, ""


# ------------------------------------------------------------------ rollout


def _local_reports_path(log: HiveLog) -> Path:
    return _state_dir(log) / "adaptive_rollout_local.json"


def record_local_post_apply(log: HiveLog, pid: str, tier: str, bee_id: str, report: dict[str, Any]) -> None:
    """Keep this computer's own post-apply result locally (used even if not published)."""
    path = _local_reports_path(log)
    data = _read_json(path, [])
    if not isinstance(data, list):
        data = []
    data.append({"target": pid, "tier": tier, "bee": bee_id, **sanitize_verification_metrics(report)})
    _write_json(path, data[-500:])


def rollout_manager(log: HiveLog, policy: AdaptiveQuorumPolicy | None = None) -> StagedRolloutManager:
    """Rebuild staged rollout waves from post-apply reports (shared log + local)."""
    pol = policy or AdaptiveQuorumPolicy()
    mgr = StagedRolloutManager(pol)
    reports: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for _, p in log.packets("verification"):
        body = p.get("body") or {}
        if body.get("post_apply") is not True:
            continue
        key = (str(body.get("target", "")), str(p.get("tier", "")))
        reports.setdefault(key, {})[str(p.get("author", ""))] = dict(body)
    local = _read_json(_local_reports_path(log), [])
    for item in local if isinstance(local, list) else []:
        if isinstance(item, dict):
            key = (str(item.get("target", "")), str(item.get("tier", "")))
            reports.setdefault(key, {})["local:" + str(item.get("bee", ""))] = dict(item)
    waves = pol.rollout_waves or (10,)
    for (pid, tier), by_bee in reports.items():
        if tier not in TIERS:
            continue
        healthy: list[str] = []
        bad: list[str] = []
        for bee, body in sorted(by_bee.items()):
            verdict = str(body.get("verdict", "")).lower()
            before = body.get("score_before")
            after = body.get("score_after")
            dropped = isinstance(before, (int, float)) and isinstance(after, (int, float)) and float(after) < float(before)
            if verdict == "fail" or body.get("worked") is False or body.get("harm") is True or dropped:
                bad.append(bee)
            elif verdict == "pass" or body.get("worked") is True:
                healthy.append(bee)
        wave = 0
        while wave + 1 < len(waves) and len(healthy) >= pol.min_canary_reports * (wave + 1):
            wave += 1
        mgr._states[(pid, tier)] = RolloutState(
            packet_id=pid,
            tier=tier,
            wave_index=wave,
            rollout_pct=waves[wave],
            halted=bool(bad),
            halt_reason=f"post-apply regression reported on {tier}" if bad else "",
            healthy_bees=healthy,
            regressed_bees=bad,
        )
    return mgr


def _measure_after(root: Path, before_score: float, before_ok: bool) -> dict[str, Any]:
    from sios.improve import measure_workload, run_sandbox_tests

    ok, _ = run_sandbox_tests(root)
    score = measure_workload(root)
    return {
        "worked": bool(ok or not before_ok),
        "score_before": round(float(before_score), 4),
        "score_after": round(float(score), 4),
    }


def apply_live(
    log: HiveLog,
    *,
    root: Path,
    bee_id: str,
    tier: str,
    publish_report: Any = None,
) -> list[dict[str, Any]]:
    """Apply adaptively sealed improvements eligible for this computer.

    publish_report(pid, body) is called for Full bees so the post-apply result
    can widen or halt the rollout for everyone else.
    """
    from sios.ants.verifier import sandbox_retest
    from sios.improve import measure_workload, run_sandbox_tests

    applied_path = _state_dir(log) / "adaptive_applied.json"
    done = _read_json(applied_path, {})
    if not isinstance(done, dict):
        done = {}
    status = live_cell_status(log)
    targets, _, _ = _collect(log)
    mgr = rollout_manager(log)
    out: list[dict[str, Any]] = []
    for pid, st in status.items():
        if pid in done or st.get("status") != "sealed":
            continue
        packet = targets.get(pid)
        if packet is None or packet.get("type") != "improvement":
            continue
        if tier not in (st.get("sealed_tiers") or []):
            out.append({"packet_id": pid, "applied": False, "rolled_back": False, "reason": f"not sealed for tier {tier}"})
            continue
        files = packet["body"]["files"]
        if all((root / r).is_file() and (root / r).read_text(encoding="utf-8") == c for r, c in files.items()):
            done[pid] = "already present"
            continue
        verdict = sandbox_retest(packet, root)  # always re-test locally, even when sealed
        if verdict["verdict"] != "pass":
            done[pid] = "not better here"
            out.append({"packet_id": pid, "applied": False, "rolled_back": False, "reason": verdict["reason"]})
            continue
        before_score = measure_workload(root)
        before_ok, _ = run_sandbox_tests(root)
        res = apply_packet_with_auto_rollback(
            packet,
            root=root,
            bee_id=bee_id,
            tier=tier,
            seal_result=st,
            rollout=mgr,
            post_apply_measure=lambda r, b=before_score, k=before_ok: _measure_after(r, b, k),
        )
        if res.get("applied") or res.get("rolled_back") or res.get("snapshot_id"):
            done[pid] = res.get("snapshot_id") or "rolled back"
            report = {
                "target": pid,
                "verdict": "pass" if res.get("applied") else "fail",
                "worked": bool(res.get("applied")),
                "post_apply": True,
                "stage": "post_apply",
            }
            rollout = res.get("rollout") or {}
            if "delta" in rollout:
                report["score_delta"] = rollout["delta"]
            record_local_post_apply(log, pid, tier, bee_id, report)
            if publish_report is not None:
                publish_report(pid, sanitize_verification_metrics(report))
            journal.record(
                "ants_adaptive_decision",
                f"Adaptive Ants rollout for {pid[:12]} on {tier}: {res.get('reason', '')}",
                None,
            )
        out.append(res)
    _write_json(applied_path, done)
    return out


def adaptive_status_summary(log: HiveLog | None = None) -> dict[str, Any]:
    """Plain status for CLI, Control Center and the privacy receipt."""
    trusted = trusted_maintainer_keys()
    info: dict[str, Any] = {
        "adaptive_verification": True,
        "maintainer_keys_configured": bool(trusted),
        "ants_default_off": True,
    }
    if log is None:
        info.update({"phase": PHASE_BOOTSTRAP, "counts": {"sealed": 0, "pending": 0, "rejected": 0}})
    else:
        try:
            det = detect_phase(log, persist=False)
            info["phase"] = det["phase"]
            info["phase_reason"] = det["reason"]
            info["observed_bees"] = det["observed_bees"]
            info["eligible_bees"] = det["eligible_bees"]
        except Exception:
            info["phase"] = FALLBACK_PHASE
        cells = live_cell_status(log) if log.entries() else {}
        info["counts"] = {k: sum(1 for c in cells.values() if c["status"] == k) for k in ("sealed", "pending", "rejected")}
        info["fallback_used"] = any(c.get("fallback") for c in cells.values())
    if info["phase"] == PHASE_BOOTSTRAP and not trusted:
        info["note"] = NO_KEYS_NOTE
    elif info["phase"] == FALLBACK_PHASE:
        info["note"] = "The verification phase could not be determined, so nothing from Ants is sealed or applied."
    else:
        info["note"] = f"Adaptive verification phase: {info['phase']}."
    return info


def adaptive_status_text(log: HiveLog | None = None) -> str:
    s = adaptive_status_summary(log)
    c = s["counts"]
    return (
        f"Adaptive verification: phase {s['phase']} | "
        f"{c['sealed']} sealed, {c['pending']} pending, {c['rejected']} rejected\n"
        f"  {s['note']}"
    )
