"""A bee: one SiOS install taking part in the Hive (only if the user opted in).

Transport in v0 is a shared local folder (which can be a git checkout used
as a mirror). The bee only reads that folder and appends signed packets to
it; it never accepts inbound connections. Network transports come in v1.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from sios import journal
from sios.hive import log as hlog
from sios.hive import quorum, settings
from sios.hive.log import HiveLog
from sios.hive.packet import check_signature, make_packet, packet_id
from sios.hive.scrub import injection_findings, privacy_findings, scrub_value
from sios.hive.signing import backend_name
from sios.hive.verifier import sandbox_retest, static_checks
from sios.improve import append_log, apply_files, snapshot_files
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


def gate() -> str | None:
    """Why this bee may not take part right now, or None if it may."""
    if not settings.is_joined():
        return "The Hive is off. Turn it on with: sios hive join --yes"
    if settings.mode() == "local":
        return "Local mode is fully offline, so the Hive is paused. Switch to connected mode to use it."
    return None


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

    from sios.hive import scrub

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
    packet = make_packet(settings.identity(), "improvement", settings.hardware_class(), scrubbed)
    return packet, {"scrubbed": removed}


def preview() -> dict[str, Any]:
    packet, info = build_share_packet()
    if packet is None:
        return info
    ok, why = static_checks(packet)
    return {"packet": packet, "packet_id": packet_id(packet), "shareable": ok, "problem": why, **info}


def share() -> tuple[bool, str]:
    blocked = gate()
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
    entry = log.append(packet)
    pid = entry["packet_id"]
    settings.sharing_log("share", "Shared an improvement packet.", packet_id=pid, scrubbed=info.get("scrubbed", []), content=packet)
    return True, f"Shared improvement {pid[:12]}. Other bees will test it on their own computers."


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


def verify(target: str | None = None, publish: bool = True) -> list[dict[str, Any]]:
    """Re-test new (or one chosen) improvement packets locally and publish verdicts."""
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
        if pid in already and not target:
            continue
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
            log.append(make_packet(me, "verification", tier, body))
        settings.sharing_log(
            "verify",
            f"Tested {pid[:12]} locally: {verdict['verdict']} ({verdict['reason']})",
            packet_id=pid,
        )
        results.append(record)
    return results


def apply_sealed(log: HiveLog) -> list[dict[str, Any]]:
    """Apply sealed improvements that beat this machine's current version."""
    root = project_root()
    applied_path = settings.hive_dir() / "applied.json"
    applied = json.loads(applied_path.read_text(encoding="utf-8")) if applied_path.is_file() else {}
    imps = quorum.improvements(log)
    out = []
    for pid in quorum.sealed_ids(log):
        if pid in applied:
            continue
        packet = imps[pid]
        if packet.get("type") == "recipe":
            continue  # recipes are fetched on demand, never applied
        files = packet["body"]["files"]
        if all((root / r).is_file() and (root / r).read_text(encoding="utf-8") == c for r, c in files.items()):
            applied[pid] = "already present"
            continue
        verdict = sandbox_retest(packet, root)  # always re-test locally, even when sealed
        if verdict["verdict"] != "pass":
            settings.sharing_log("skip", f"Sealed {pid[:12]} not used here: {verdict['reason']}", packet_id=pid)
            applied[pid] = "not better here"
            out.append({"packet_id": pid, "applied": False, "reason": verdict["reason"]})
            continue
        snapshot_id = f"hive-{pid[:16]}"
        snapshot_files(root, list(files), snapshot_id)
        apply_files(root, files)
        journal.record(
            "hive_apply",
            f"Used Hive improvement {pid[:12]} ({packet['body'].get('title', '')})",
            {"type": "hive_snapshot", "snapshot_id": snapshot_id, "message": "Restored the version before the Hive improvement."},
        )
        append_log({"event": "hive-apply", "packet_id": pid, "snapshot_id": snapshot_id})
        settings.sharing_log("apply", f"Used sealed improvement {pid[:12]}.", packet_id=pid, snapshot_id=snapshot_id)
        applied[pid] = snapshot_id
        out.append({"packet_id": pid, "applied": True, "snapshot_id": snapshot_id})
    applied_path.write_text(json.dumps(applied, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out


def pull() -> tuple[bool, str, dict[str, Any]]:
    blocked = gate()
    if blocked:
        return False, blocked, {}
    log = open_log()
    problem = _check_log(log)
    if problem:
        settings.sharing_log("pull-refused", problem)
        return False, problem, {}
    verified = verify()
    applied = apply_sealed(log)
    log.publish_head(settings.identity())
    _remember_head(log)
    status = quorum.cell_status(log)
    lines = [f"Looked at the Hive log: {len(status)} improvement(s)."]
    for r in verified:
        lines.append(f"  tested {r['packet_id'][:12]} ({r['title']}): {r['verdict']} - {r['reason']}")
    for pid, s in status.items():
        lines.append(f"  {pid[:12]} {s['title']}: {s['status']}" + (f" ({'; '.join(s['reasons'])})" if s["reasons"] else ""))
    for a in applied:
        if a["applied"]:
            lines.append(f"  used sealed improvement {a['packet_id'][:12]}. Say 'undo' or run 'sios rollback' to revert.")
        else:
            lines.append(f"  sealed {a['packet_id'][:12]} is not better on this computer, so it was not used.")
    return True, "\n".join(lines), {"verified": verified, "applied": applied, "cells": status}


def delete_contributions() -> tuple[bool, str]:
    """Publish a signed GDPR request to withdraw everything this bee shared."""
    blocked = gate()
    if blocked:
        return False, blocked
    log = open_log()
    me = settings.identity()
    targets = [packet_id(p) for _, p in log.packets() if p["author"] == me.public and p["type"] != "delete"]
    log.append(make_packet(me, "delete", settings.hardware_class(), {"targets": targets}))
    settings.sharing_log("delete", f"Asked the Hive to delete {len(targets)} contribution(s).", targets=targets)
    return True, (
        f"Asked the Hive to delete your {len(targets)} contribution(s). "
        "Bees honouring the request stop using them. Copies already downloaded by others "
        "cannot be erased remotely, but they are marked withdrawn."
    )


# ------------------------------------------------------------------ status and logs


def status_text() -> str:
    s = settings.load_settings()
    joined = bool(s.get("joined"))
    lines = [
        f"Hive: {'joined' if joined else 'off (default)'}",
        f"Mode: {settings.mode()}" + (" (local mode keeps the Hive paused and offline)" if settings.mode() == "local" else ""),
        f"Signing: {backend_name()}",
    ]
    if joined:
        lines.append(f"Bee id: {settings.identity().node_id}")
        lines.append(f"Hardware class shared: {settings.hardware_class()}")
    log = HiveLog(log_dir())
    size, _, root = log.head()
    ok, why = log.verify()
    lines.append(f"Shared log: {size} entries, integrity {'ok' if ok else 'FAILED: ' + why}, merkle root {root[:12]}")
    if size:
        cells = quorum.cell_status(log)
        counts = {k: sum(1 for c in cells.values() if c["status"] == k) for k in ("sealed", "pending", "rejected")}
        lines.append(f"Improvements: {counts['sealed']} sealed, {counts['pending']} pending, {counts['rejected']} rejected")
    return "\n".join(lines)


def log_text(limit: int = 30) -> str:
    lines = ["Shared Hive log:"]
    log = HiveLog(log_dir())
    cells = quorum.cell_status(log) if log.entries() else {}
    for e, p in log.packets()[-limit:]:
        pid = e["packet_id"]
        label = p["type"]
        extra = ""
        if p["type"] in {"improvement", "recipe"}:
            extra = f" '{p['body'].get('title', '')}' -> {cells.get(pid, {}).get('status', 'withdrawn')}"
        elif p["type"] == "verification":
            extra = f" of {str(p['body'].get('target', ''))[:12]}: {p['body'].get('verdict')}"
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
