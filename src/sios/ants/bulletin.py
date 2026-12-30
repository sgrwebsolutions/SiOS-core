"""The Hive "small talk": a structured bulletin board, not live chat.

Bees post questions of fixed kinds and answers that point to tested
packets. There are no free-form commands: a post has a kind, a topic from a
fixed list, a short scrubbed summary and optional packet ids. Anything that
looks like an instruction is refused.
"""

from __future__ import annotations

import re
from typing import Any

from sios.ants import adaptive_live, node, quorum, settings
from sios.ants.packet import make_packet, packet_id
from sios.ants.scrub import injection_findings, privacy_findings, scrub_text

KINDS = ("question", "answer")
TOPICS = ("skills", "prompts", "recipes", "scoreboard", "speed", "hardware")
MAX_SUMMARY = 200
_ID = re.compile(r"^[0-9a-f]{64}$")


def check_post(body: dict[str, Any]) -> tuple[bool, str]:
    if body.get("kind") not in KINDS:
        return False, "bulletin posts are questions or answers only"
    if body.get("topic") not in TOPICS:
        return False, "unknown bulletin topic"
    summary = body.get("summary", "")
    if not isinstance(summary, str) or len(summary) > MAX_SUMMARY:
        return False, f"summary must be text of at most {MAX_SUMMARY} characters"
    refs = body.get("packets", [])
    if not isinstance(refs, list) or not all(isinstance(r, str) and _ID.match(r) for r in refs):
        return False, "packet references must be packet ids"
    if body.get("kind") == "answer" and not refs:
        return False, "an answer must point to a tested packet"
    if injection_findings(body):
        return False, "post looks like instructions; bulletin posts are data only"
    if privacy_findings(body):
        return False, "post contains personal data"
    extra = set(body) - {"kind", "topic", "summary", "packets"}
    if extra:
        return False, "unexpected fields: " + ", ".join(sorted(extra))
    return True, ""


def post(kind: str, topic: str, summary: str, packets: list[str] | None = None) -> tuple[bool, str]:
    blocked = node.gate()
    if blocked:
        return False, blocked
    clean, _ = scrub_text(summary)
    body = {"kind": kind, "topic": topic, "summary": clean, "packets": list(packets or [])}
    ok, why = check_post(body)
    if not ok:
        return False, f"Not posted: {why}."
    entry = node.open_log().append(make_packet(settings.identity(), "bulletin", settings.hardware_class(), body))
    settings.sharing_log("bulletin", f"Posted a {kind} on {topic}.", packet_id=entry["packet_id"], content=body)
    return True, f"Posted {kind} {entry['packet_id'][:12]}."


def board() -> list[dict[str, Any]]:
    log = node.open_log()
    ignored = quorum.rate_limited(log)
    gone = quorum.deleted_authors(log)
    cells = adaptive_live.live_cell_status(log)
    out = []
    for _, p in log.packets("bulletin"):
        pid = packet_id(p)
        if pid in ignored or p["author"] in gone:
            continue
        ok, _ = check_post(p["body"])
        if not ok:
            continue  # untrusted posts that break the format are not shown
        refs = [{"packet_id": r, "status": cells.get(r, {}).get("status", "unknown")} for r in p["body"].get("packets", [])]
        out.append({"id": pid, "author_id": p["author_id"], "tier": p["tier"], **p["body"], "refs": refs})
    return out
