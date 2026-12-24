"""'What I shared' privacy screen and independent privacy audit.

Users can see every packet this computer ever published in plain words (or raw
JSON), and run an independent audit that re-scans everything published for
personal data and verifies nothing left this machine without being logged.
"""

from __future__ import annotations

import json
from typing import Any

from sios.hive import settings
from sios.hive.log import HiveLog
from sios.hive.packet import packet_id
from sios.hive.scrub import injection_findings, privacy_findings


def _plain_summary(packet: dict[str, Any], pid: str) -> str:
    ptype = str(packet.get("type", "unknown"))
    day = str(packet.get("time", ""))
    body = packet.get("body") or {}
    if ptype == "improvement":
        files = ", ".join(sorted((body.get("files") or {}).keys()))
        return f"[{day}] Shared improvement '{body.get('title', '')}' (files: {files}) [{pid[:12]}]"
    if ptype == "recipe":
        return f"[{day}] Shared opener recipe for '{body.get('target', '')}' ({body.get('strategy', '')}) [{pid[:12]}]"
    if ptype == "verification":
        return f"[{day}] Verified packet {str(body.get('target', ''))[:12]} -> {body.get('verdict', '')} [{pid[:12]}]"
    if ptype == "applied":
        return f"[{day}] Anonymous 'applied' acknowledgement for {str(body.get('target', ''))[:12]} [{pid[:12]}]"
    if ptype == "bulletin":
        return f"[{day}] Bulletin {body.get('kind', '')}: '{body.get('topic', '')}' [{pid[:12]}]"
    if ptype == "delete":
        targets = body.get("targets") or []
        scope = f"{len(targets)} packet(s)" if targets else "all contributions"
        return f"[{day}] Requested deletion of {scope} [{pid[:12]}]"
    return f"[{day}] Packet ({ptype}) [{pid[:12]}]"


def my_published_packets(log: HiveLog | None = None) -> list[dict[str, Any]]:
    """Every packet this machine published, combining local sharing log and Hive log."""
    by_id: dict[str, dict[str, Any]] = {}
    logged_ids: set[str] = set()
    for entry in settings.read_sharing_log(limit=0):
        content = entry.get("content")
        pid = entry.get("packet_id")
        if isinstance(content, dict):
            pid = str(pid or packet_id(content))
            logged_ids.add(pid)
            by_id[pid] = {
                "packet_id": pid,
                "packet": content,
                "logged_locally": True,
                "in_hive_log": False,
                "summary": _plain_summary(content, pid),
            }
        elif pid and entry.get("event") in {"share", "verify", "post", "delete", "ack"}:
            logged_ids.add(str(pid))

    if log is not None and settings.has_identity():
        me = settings.identity().public
        for _, p in log.packets():
            if p.get("author") != me:
                continue
            pid = packet_id(p)
            if pid in by_id:
                by_id[pid]["in_hive_log"] = True
            else:
                by_id[pid] = {
                    "packet_id": pid,
                    "packet": p,
                    "logged_locally": pid in logged_ids,
                    "in_hive_log": True,
                    "summary": _plain_summary(p, pid),
                }
    return list(by_id.values())


def format_shared(log: HiveLog | None = None, *, raw: bool = False) -> str:
    items = my_published_packets(log)
    level = settings.get_level()
    if not items:
        return f"This computer has shared nothing with the Hive (current level: {level})."
    lines = [f"What this computer shared with the Hive ({len(items)} packet(s), level: {level}):"]
    for item in items:
        lines.append("  - " + item["summary"])
        if raw:
            lines.append(json.dumps(item["packet"], indent=4, sort_keys=True, ensure_ascii=False))
    lines.append("To ask the Hive to withdraw your contributions, run: sios hive delete")
    return "\n".join(lines)


def audit(log: HiveLog | None = None) -> dict[str, Any]:
    """Independent privacy check over everything this computer published.

    Checks:
      1. Every published packet is re-scanned for personal data and hidden instructions.
      2. Every packet authored by this machine's key in the Hive log is also in the
         local sharing log (nothing left quietly without being recorded).
    """
    from sios.hive.node import _file_privacy_findings

    items = my_published_packets(log)
    privacy_issues: list[dict[str, Any]] = []
    unlogged_ids: list[str] = []
    for item in items:
        pid = item["packet_id"]
        packet = item["packet"]
        body = packet.get("body") or {}
        if not item["logged_locally"]:
            unlogged_ids.append(pid)
        leaks: list[str] = []
        if packet.get("type") == "improvement" and isinstance(body.get("files"), dict):
            leaks.extend(_file_privacy_findings(body["files"]))
            meta = {k: v for k, v in body.items() if k != "files"}
            leaks.extend(privacy_findings(meta))
        else:
            leaks.extend(privacy_findings(body))
        inj = injection_findings(body)
        if leaks or inj:
            privacy_issues.append({"packet_id": pid, "privacy": sorted(set(leaks)), "injection": inj})

    ok = not privacy_issues and not unlogged_ids
    return {
        "ok": ok,
        "packets_checked": len(items),
        "privacy_issues": privacy_issues,
        "unlogged_packets": unlogged_ids,
        "level": settings.get_level(),
    }


def format_audit(report: dict[str, Any]) -> str:
    lines = [
        f"Hive privacy audit: {'PASS' if report['ok'] else 'ISSUES FOUND'}",
        f"  Packets checked: {report['packets_checked']} (level: {report['level']})",
    ]
    if report["privacy_issues"]:
        lines.append(f"  Personal data / injection findings: {len(report['privacy_issues'])}")
        for issue in report["privacy_issues"]:
            lines.append(f"    - {issue['packet_id'][:12]}: privacy={issue['privacy']} injection={issue['injection']}")
    else:
        lines.append("  Personal data scan: clean (0 leaks found)")
    if report["unlogged_packets"]:
        lines.append(f"  Unlogged packets found in Hive log: {', '.join(p[:12] for p in report['unlogged_packets'])}")
    else:
        lines.append("  Sharing log check: every published packet is accounted for")
    return "\n".join(lines)
