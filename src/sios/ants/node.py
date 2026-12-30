"""A bee: one SiOS install taking part in the Hive (only if the user opted in).

Levels:
  - off (default): fully private and offline.
  - receive: pull sealed recipes and improvements only; share and publish
    nothing (not even verifications, heads, or acknowledgements).
  - full: receive, verify others' improvements, and share tested fixes.

Transport: pull-only from local folder, git, or HTTP(S) mirrors, with
multi-mirror split-view detection. Full bees submit signed packets to the
configured relay/git inbox or shared local log. No inbound connections.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from sios.ants import impact, quorum, settings, tierproof, transport
from sios.ants.log import HiveLog
from sios.ants.packet import make_packet, packet_id
from sios.ants.scrub import scrub_value
from sios.ants.signing import backend_name
from sios.ants.verifier import sandbox_retest, static_checks
from sios.paths import project_root, sios_home


def log_dir() -> Path:
    env = os.environ.get("SIOS_HIVE_LOG")
    if env:
        return Path(env).expanduser().resolve()
    return settings.hive_dir() / "log"


def open_log() -> HiveLog:
    log = HiveLog(log_dir())
    log.ensure()
    return log


def pull_gate() -> str | None:
    """Why this bee may not pull right now, or None if it may (receive or full)."""
    level = settings.get_level()
    if level == "off":
        return "Ants is off. Turn it on with: sios ants level receive (or full)"
    if settings.mode() == "local":
        return "Local mode is fully offline, so the Hive is paused. Switch to connected mode to use it."
    return None


def publish_gate() -> str | None:
    """Why this bee may not publish right now, or None if it may (full only)."""
    level = settings.get_level()
    if level == "off":
        return "Ants is off. Turn it on with: sios ants level full"
    if level == "receive":
        return "Ants level is 'receive' (pull-only): this computer shares and publishes nothing. Switch to 'full' to share or verify."
    if settings.mode() == "local":
        return "Local mode is fully offline, so the Hive is paused. Switch to connected mode to use it."
    return None


def gate() -> str | None:
    """Compatibility alias for publish_gate()."""
    return publish_gate()


def _tier_proof(tier: str) -> dict[str, Any]:
    simulated = bool(settings.load_settings().get("tier_override"))
    return tierproof.measure(tier, simulated=simulated)


def _publish_packet(log: HiveLog, packet: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
    """Append to local log and (if configured) submit to HTTP relay or git mirror."""
    sub = settings.submit_url()
    if sub:
        if transport.is_http_mirror(sub):
            ok, msg, entry = transport.submit_http(sub, packet)
            if not ok:
                return False, msg, None
            if not any(e.get("packet_id") == packet_id(packet) for e in log.entries()):
                log.append(packet)
            return True, msg, entry or {"packet_id": packet_id(packet)}
        if transport.is_git_mirror(sub):
            ok, msg, entry = transport.submit_git(sub, packet)
            if not ok:
                return False, msg, None
            if not any(e.get("packet_id") == packet_id(packet) for e in log.entries()):
                log.append(packet)
            return True, msg, entry or {"packet_id": packet_id(packet)}
    entry = log.append(packet)
    return True, "appended locally", entry


# ------------------------------------------------------------------ sharing


def _last_accepted_improvement() -> dict[str, Any] | None:
    from sios.improve import read_log

    for entry in reversed(read_log(limit=200)):
        if entry.get("event") == "apply" and entry.get("snapshot_id"):
            return entry
    return None


def _file_privacy_findings(files: dict[str, str]) -> list[str]:
    """Personal data inside shared source files (long quoted code strings are fine)."""
    import re

    from sios.ants import scrub

    found = set()
    ids = scrub._local_identifiers()
    for content in files.values():
        for kind, pattern in scrub._PATTERNS[:6]:
            if pattern.search(content):
                found.add(kind)
        if scrub._PATTERNS[6][1].search(content):
            found.add("path")
        for ident in ids:
            if re.search(r"(?<![\w])" + re.escape(ident) + r"(?![\w])", content, re.I):
                found.add("username or hostname")
    return sorted(found)


def build_share_packet(title: str | None = None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Build (but do not publish) the packet for the last improvement this bee kept."""
    entry = _last_accepted_improvement()
    if not entry:
        return None, {"error": "There is no kept improvement to share yet. Run 'sios improve' first."}
    snapshot_id = entry["snapshot_id"]
    manifest_path = sios_home() / "snapshots" / snapshot_id / "manifest.json"
    if not manifest_path.is_file():
        return None, {"error": "The snapshot of the last improvement is missing."}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = project_root()
    files: dict[str, str] = {}
    for relative in manifest.get("files") or []:
        path = root / relative
        if path.is_file():
            files[relative] = path.read_text(encoding="utf-8")
    details = entry.get("details") or {}
    before = details.get("scoreboard_before") or {}
    after = details.get("scoreboard_after") or {}
    raw_title = title or details.get("description") or entry.get("proposal_id", "improvement")
    body = {
        "kind": "lab" if all(f.startswith("src/sios/lab/") for f in files) else "skill",
        "title": raw_title,
        "files": files,
        "scores": {
            "workload_before": entry.get("baseline_score"),
            "workload_after": entry.get("candidate_score"),
            "scoreboard_before": before.get("score"),
            "scoreboard_after": after.get("score"),
        },
        "failures": [],
    }
    # Source files are checked, not rewritten: scrubbing code would break it.
    files = body.pop("files")
    scrubbed, removed = scrub_value(body)
    scrubbed["files"] = files
    leaks = _file_privacy_findings(files)
    if leaks:
        return None, {"error": "Not shared: the improvement's files contain personal data (" + ", ".join(leaks) + ")."}
    tier = settings.hardware_class()
    packet = make_packet(settings.identity(), "improvement", tier, scrubbed, tier_proof=_tier_proof(tier))
    return packet, {"scrubbed": removed}


def preview() -> dict[str, Any]:
    packet, info = build_share_packet()
    if packet is None:
        return info
    ok, why = static_checks(packet)
    return {"packet": packet, "packet_id": packet_id(packet), "shareable": ok, "problem": why, **info}


def share() -> tuple[bool, str]:
    blocked = publish_gate()
    if blocked:
        return False, blocked
    packet, info = build_share_packet()
    if packet is None:
        return False, info["error"]
    ok, why = static_checks(packet)
    if not ok:
        settings.sharing_log("share-refused", f"Not shared: {why}", packet_id=packet_id(packet))
        return False, f"Not shared: {why}."
    log = open_log()
    ok, why = log.verify()
    if not ok:
        return False, f"The shared log failed its integrity check ({why}). Nothing was shared."
    ok_pub, pub_msg, entry = _publish_packet(log, packet)
    if not ok_pub or entry is None:
        return False, f"Could not publish: {pub_msg}"
    pid = str(entry.get("packet_id") or packet_id(packet))
    settings.sharing_log("share", "Shared an improvement packet.", packet_id=pid, scrubbed=info.get("scrubbed", []), content=packet)
    return True, f"Shared improvement {pid[:12]}. Other ants will test it on their own computers."


# ------------------------------------------------------------------ pulling and verifying


def _check_log(log: HiveLog) -> str | None:
    ok, why = log.verify()
    if not ok:
        return f"The shared log failed its integrity check: {why}."
    s = settings.load_settings()
    ok, why = log.check_consistency(int(s.get("known_size") or 0), str(s.get("known_head") or ""))
    if not ok:
        return f"The shared log changed in a way it should not: {why}."
    return None


def _remember_head(log: HiveLog) -> None:
    size, head, _ = log.head()
    settings.update_settings(known_size=size, known_head=head)


def verify(
    target: str | None = None,
    publish: bool = True,
    *,
    force: bool = False,
    respect_comfort: bool = True,
) -> list[dict[str, Any]]:
    """Re-test new (or one chosen) improvement packets locally and publish verdicts.

    Only Full bees publish verdicts. Respects the comfort budget between packets.
    """
    if publish and settings.get_level() != "full":
        return []
    log = open_log()
    me = settings.identity()
    tier = settings.hardware_class()
    imps = quorum.improvements(log)  # includes recipe packets
    verifs = quorum.collect_verifications(log)
    already = {
        str(v["body"].get("target"))
        for vs in verifs.values()
        for v in vs
        if v["author"] == me.public
    }
    results = []
    for pid, packet in imps.items():
        if target and not pid.startswith(target):
            continue
        if packet["author"] == me.public:
            continue
        if pid in already and not (target or force):
            continue
        if respect_comfort:
            try:
                from sios.comfort import jobs

                ok_c, why_c = jobs.comfortable_for_background()
                if not ok_c:
                    results.append({"packet_id": pid, "title": packet["body"].get("title", ""), "verdict": "deferred", "reason": why_c})
                    break
            except Exception:
                pass
        verdict = sandbox_retest(packet)
        record = {"packet_id": pid, "title": packet["body"].get("title", ""), **verdict}
        if publish:
            body = {
                "target": pid,
                "verdict": verdict["verdict"],
                "stage": verdict.get("stage"),
                "workload_before": verdict.get("workload_before"),
                "workload_after": verdict.get("workload_after"),
                "scoreboard_before": verdict.get("scoreboard_before"),
                "scoreboard_after": verdict.get("scoreboard_after"),
            }
            vpkt = make_packet(me, "verification", tier, body, tier_proof=_tier_proof(tier))
            ok_pub, _, entry = _publish_packet(log, vpkt)
            vpid = str((entry or {}).get("packet_id") or packet_id(vpkt))
            if ok_pub:
                settings.sharing_log(
                    "verify",
                    f"Tested {pid[:12]} locally: {verdict['verdict']} ({verdict['reason']})",
                    packet_id=vpid,
                    target=pid,
                    content=vpkt,
                )
        else:
            settings.sharing_log(
                "verify-local",
                f"Tested {pid[:12]} locally (not published): {verdict['verdict']} ({verdict['reason']})",
                packet_id=pid,
            )
        results.append(record)
    return results


def apply_sealed(log: HiveLog, *, acknowledge: bool = False) -> list[dict[str, Any]]:
    """Apply adaptively sealed improvements that beat this machine's current version.

    ADR 0188: sealing uses the adaptive quorum (phase detection, per-tier
    seals, staged 10% -> 50% -> 100% rollout, automatic rollback on
    regression). When acknowledge is True (Full bees only), publishes an
    optional anonymous 'applied' acknowledgement packet. Receive-only bees
    NEVER publish acknowledgements or post-apply reports.
    """
    from sios.ants import adaptive_live

    root = project_root()
    tier = settings.hardware_class()
    bee_id = settings.identity().node_id if settings.has_identity() else ""
    can_ack = acknowledge and settings.can_publish()

    def _report(pid: str, body: dict[str, Any]) -> None:
        if not can_ack:
            return
        vpkt = make_packet(settings.identity(), "verification", tier, body, tier_proof=_tier_proof(tier))
        ok_pub, _, entry = _publish_packet(log, vpkt)
        if ok_pub:
            vpid = str((entry or {}).get("packet_id") or packet_id(vpkt))
            settings.sharing_log("post-apply", f"Shared post-apply result for {pid[:12]}: {body.get('verdict')}", packet_id=vpid, target=pid, content=vpkt)

    results = adaptive_live.apply_live(log, root=root, bee_id=bee_id, tier=tier, publish_report=_report if can_ack else None)
    imps = quorum.improvements(log)
    out = []
    for res in results:
        pid = res["packet_id"]
        reason = str(res.get("reason", ""))
        if res.get("applied"):
            settings.sharing_log("apply", f"Used sealed improvement {pid[:12]}.", packet_id=pid, snapshot_id=res.get("snapshot_id"))
            packet = imps.get(pid) or {}
            if can_ack and packet.get("author") != settings.identity().public:
                ack = make_packet(settings.identity(), "applied", tier, {"target": pid}, tier_proof=_tier_proof(tier))
                ok_pub, _, entry = _publish_packet(log, ack)
                if ok_pub:
                    apid = str((entry or {}).get("packet_id") or packet_id(ack))
                    settings.sharing_log("ack", f"Acknowledged using sealed improvement {pid[:12]}.", packet_id=apid, target=pid, content=ack)
            out.append({"packet_id": pid, "applied": True, "snapshot_id": res.get("snapshot_id"), "reason": reason})
        elif res.get("rolled_back"):
            settings.sharing_log("auto-rollback", f"Rolled back {pid[:12]} after a regression: {reason}", packet_id=pid)
            out.append({"packet_id": pid, "applied": False, "rolled_back": True, "reason": reason})
        else:
            if not reason.startswith(("outside staged", "not sealed for tier")):
                settings.sharing_log("skip", f"Sealed {pid[:12]} not used here: {reason}", packet_id=pid)
            out.append({"packet_id": pid, "applied": False, "rolled_back": False, "reason": reason})
    return out


def pull(*, acknowledge: bool = True, respect_comfort: bool = True) -> tuple[bool, str, dict[str, Any]]:
    blocked = pull_gate()
    if blocked:
        return False, blocked, {}
    log = open_log()
    mirrors = settings.configured_mirrors()
    mirror_note = ""
    if mirrors:
        s = settings.load_settings()
        ok_m, msg_m, _ = transport.sync_mirrors(
            log,
            mirrors,
            known_size=int(s.get("known_size") or 0),
            known_head=str(s.get("known_head") or ""),
        )
        if not ok_m:
            settings.sharing_log("pull-refused", msg_m)
            return False, msg_m, {}
        mirror_note = msg_m

    problem = _check_log(log)
    if problem:
        settings.sharing_log("pull-refused", problem)
        return False, problem, {}

    level = settings.get_level()
    verified: list[dict[str, Any]] = []
    if level == "full":
        verified = verify(publish=True, respect_comfort=respect_comfort)
        applied = apply_sealed(log, acknowledge=acknowledge)
        log.publish_head(settings.identity())
    else:
        # Receive-only bee: pull sealed fixes only; share/publish NOTHING.
        applied = apply_sealed(log, acknowledge=False)

    _remember_head(log)
    from sios.ants import adaptive_live

    status = adaptive_live.live_cell_status(log)
    lines = [f"Looked at the Hive log: {len(status)} improvement(s) (level: {level})."]
    if mirror_note:
        lines.append("  " + mirror_note)
    for r in verified:
        lines.append(f"  tested {r['packet_id'][:12]} ({r['title']}): {r['verdict']} - {r['reason']}")
    for pid, st in status.items():
        lines.append(f"  {pid[:12]} {st['title']}: {st['status']}" + (f" ({'; '.join(st['reasons'])})" if st["reasons"] else ""))
    for a in applied:
        if a["applied"]:
            lines.append(f"  used sealed improvement {a['packet_id'][:12]}. Say 'undo' or run 'sios rollback' to revert.")
        elif a.get("rolled_back"):
            lines.append(f"  {a['packet_id'][:12]} made things worse here and was automatically rolled back.")
        else:
            lines.append(f"  sealed {a['packet_id'][:12]} was not used here: {a.get('reason', '')}")
    lines.append("  " + adaptive_live.adaptive_status_text(log).replace(chr(10), chr(10) + "  "))
    return True, "\n".join(lines), {"verified": verified, "applied": applied, "cells": status}


def delete_contributions() -> tuple[bool, str]:
    """Publish a signed GDPR request to withdraw everything this bee shared."""
    blocked = publish_gate()
    if blocked:
        return False, blocked
    log = open_log()
    me = settings.identity()
    targets = [packet_id(p) for _, p in log.packets() if p["author"] == me.public and p["type"] != "delete"]
    pkt = make_packet(me, "delete", settings.hardware_class(), {"targets": targets})
    ok_pub, pub_msg, entry = _publish_packet(log, pkt)
    if not ok_pub:
        return False, f"Could not publish delete request: {pub_msg}"
    dpid = str((entry or {}).get("packet_id") or packet_id(pkt))
    settings.sharing_log("delete", f"Asked the Hive to delete {len(targets)} contribution(s).", packet_id=dpid, targets=targets, content=pkt)
    return True, (
        f"Asked the Hive to delete your {len(targets)} contribution(s). "
        "Bees honouring the request stop using them. Copies already downloaded by others "
        "cannot be erased remotely, but they are marked withdrawn."
    )


# ------------------------------------------------------------------ status and logs


def status_text() -> str:
    s = settings.load_settings()
    level = settings.get_level()
    level_label = {
        "off": "off (default)",
        "receive": "receive (pull tested fixes only; shares nothing)",
        "full": "full (receive, verify, and share)",
    }[level]
    lines = [
        f"Ants: {level_label}",
        f"Mode: {settings.mode()}" + (" (local mode keeps the Hive paused and offline)" if settings.mode() == "local" else ""),
        f"Signing: {backend_name()}",
    ]
    consent = s.get("consent") or {}
    if consent.get("at"):
        lines.append(f"Consent recorded: level={consent.get('level')} at {consent.get('at')} ({consent.get('version', 'v1')})")
    if level == "full":
        lines.append(f"Ant id: {settings.identity().node_id}")
        lines.append(f"Hardware class shared: {settings.hardware_class()}")
    mirrors = settings.configured_mirrors()
    if mirrors:
        lines.append(f"Mirrors: {', '.join(mirrors)}")
    from sios.ants import adaptive_live

    log = HiveLog(log_dir())
    size, _, root = log.head()
    ok, why = log.verify()
    lines.append(f"Shared log: {size} entries, integrity {'ok' if ok else 'FAILED: ' + why}, merkle root {root[:12]}")
    if size:
        cells = adaptive_live.live_cell_status(log)
        counts = {k: sum(1 for c in cells.values() if c["status"] == k) for k in ("sealed", "pending", "rejected")}
        lines.append(f"Improvements: {counts['sealed']} sealed, {counts['pending']} pending, {counts['rejected']} rejected")
    lines.append(adaptive_live.adaptive_status_text(log if size else None))
    if level == "full" and settings.has_identity():
        imp = impact.my_impact(log)
        badge = " | Genesis Ant" if imp["genesis"] else ""
        lines.append(f"Rank: {imp['rank']} ({imp['honey']} honey points{badge})")
    try:
        from sios.ants.ledger import PrivacyLedger
        from sios.ants.seeds import PeerCache

        led = PrivacyLedger()
        cached_n = len(PeerCache().load())
        lines.append(f"P2P network: {cached_n} cached peer(s) | outgoing ledger: {led.entry_count()} msg(s), {led.total_bytes():,} B sent")
    except Exception:
        pass
    return "\n".join(lines)


def log_text(limit: int = 30) -> str:
    from sios.ants import adaptive_live

    lines = ["Shared Hive log:"]
    log = HiveLog(log_dir())
    cells = adaptive_live.live_cell_status(log) if log.entries() else {}
    for e, p in log.packets()[-limit:]:
        pid = e["packet_id"]
        label = p["type"]
        extra = ""
        if p["type"] in {"improvement", "recipe"}:
            extra = f" '{p['body'].get('title', '')}' -> {cells.get(pid, {}).get('status', 'withdrawn')}"
        elif p["type"] == "verification":
            extra = f" of {str(p['body'].get('target', ''))[:12]}: {p['body'].get('verdict')}"
        elif p["type"] == "applied":
            extra = f" {str(p['body'].get('target', ''))[:12]}"
        elif p["type"] == "bulletin":
            extra = f" {p['body'].get('kind')}: {p['body'].get('topic')}"
        lines.append(f"  #{e['index']} {pid[:12]} {label} by {p['author_id']} ({p['tier']}){extra}")
    if len(lines) == 1:
        lines.append("  (empty)")
    lines.append("")
    lines.append("What this computer shared or did (local sharing log):")
    local = settings.read_sharing_log(limit)
    if not local:
        lines.append("  (nothing)")
    for entry in local:
        lines.append(f"  {entry['time']} {entry['event']}: {entry['message']}")
    return "\n".join(lines)
