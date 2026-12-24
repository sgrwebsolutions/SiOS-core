"""Share opener recipes through the Hive, and fetch sealed ones on demand.

A Hive recipe packet has type "recipe" and a declarative body (see
recipes.validate_recipe). It goes through the same scrubber, signatures,
log, verification packets and weak/mid/strong quorum as improvements.
Recipes are only looked up when the user asks to open something, and only
for that target."""

from __future__ import annotations

from typing import Any

from sios.ants import node, quorum, settings
from sios.ants.log import HiveLog
from sios.ants.packet import check_signature, make_packet, packet_id
from sios.ants.scrub import injection_findings, privacy_findings, scrub_value
from sios.opener import recipes


def check_recipe_packet(packet: dict[str, Any]) -> tuple[bool, str]:
    ok, why = check_signature(packet)
    if not ok:
        return False, why
    if packet.get("type") != "recipe":
        return False, "not a recipe packet"
    body = packet["body"]
    ok, why = recipes.validate_recipe(body)
    if not ok:
        return False, why
    if injection_findings(body):
        return False, "recipe contains instruction-like text"
    if privacy_findings(body):
        return False, "recipe contains personal data"
    return True, ""


def verify_recipe(packet: dict[str, Any]) -> dict[str, Any]:
    """A recipe passes locally if it is valid data and its strategy can work here."""
    ok, why = check_recipe_packet(packet)
    if not ok:
        return {"verdict": "fail", "reason": why, "stage": "static", "executed": False}
    from sios.opener.system import get_system

    body = packet["body"]
    system = get_system()
    strategy = body["strategy"]
    if strategy == "wine" and not (system.wine_available() or system.package_available("wine")):
        return {"verdict": "neutral", "reason": "Wine is not available on this machine, so it cannot check", "stage": "local"}
    pkg = body.get("package")
    if pkg and not system.package_available(pkg) and not system.package_installed(pkg):
        return {"verdict": "fail", "reason": f"{pkg} is not available here", "stage": "local"}
    return {"verdict": "pass", "reason": "valid recipe data, and the strategy is available here", "stage": "local"}


def share_recipe(key: str) -> tuple[bool, str]:
    blocked = node.gate()
    if blocked:
        return False, blocked
    local = recipes.load_recipes().get(key)
    if not local:
        return False, f"There is no saved recipe for {key}."
    body = {k: v for k, v in local.items() if k in recipes.RECIPE_FIELDS}
    body.setdefault("title", f"How to open {key}")
    body, _ = scrub_value(body)
    ok, why = recipes.validate_recipe(body)
    if not ok:
        return False, f"Not shared: {why}."
    packet = make_packet(settings.identity(), "recipe", settings.hardware_class(), body)
    entry = node.open_log().append(packet)
    settings.sharing_log("share", "Shared an opener recipe.", packet_id=entry["packet_id"], content=packet)
    return True, f"Shared recipe {entry['packet_id'][:12]} for {key}."


def recipe_cells(log: HiveLog) -> dict[str, dict[str, Any]]:
    """Recipe packets in the log with their quorum status (same rules as improvements)."""
    ignored = quorum.rate_limited(log)
    gone = quorum.deleted_authors(log)
    withdrawn = quorum.withdrawn_targets(log)
    verifs = quorum.collect_verifications(log)
    rep = quorum.reputation(log)
    out = {}
    for _, p in log.packets("recipe"):
        pid = packet_id(p)
        if pid in ignored or p["author"] in gone or pid in withdrawn:
            continue
        _, groups = quorum._votes(pid, p["author"], verifs.get(pid, []), rep)
        pw, fw = groups["pass_weights"], groups["fail_weights"]
        outcomes = {t: quorum.tier_outcome(pw[t], fw[t]) for t in quorum.TIERS}
        if any(outcomes[t] == "fail" for t in quorum.TIERS):
            status = "rejected"
        elif all(outcomes[t] == "pass" for t in quorum.TIERS):
            status = "sealed"
        else:
            status = "pending"
        out[pid] = {"status": status, "packet": p}
    return out


def find_sealed_recipe(key: str) -> dict[str, Any] | None:
    """Look for a sealed recipe for this target only, if the Hive is on."""
    if node.pull_gate() is not None:
        return None
    log = node.open_log()
    ok, _ = log.verify()
    if not ok:
        return None
    for pid, cell in recipe_cells(log).items():
        body = cell["packet"]["body"]
        if cell["status"] == "sealed" and body.get("target") == key:
            ok, _ = check_recipe_packet(cell["packet"])
            if ok:
                return {**body, "hive_packet": pid}
    return None
