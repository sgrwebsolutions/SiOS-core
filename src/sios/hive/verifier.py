"""Re-test a received improvement in a sandbox against the LOCAL scoreboard.

The received content is written only into a throwaway copy of the tree.
Before that it must pass: signature, Hive scope (lab/ and skills/ only),
privacy check and the untrusted-text scan. Then the existing improvement
loop runs on the copy: invariant tests, workload measurement and the
scoreboard gate. The packet passes only if the score strictly beats the
current version on this machine and the scoreboard does not go down.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from sios.hive.packet import check_improvement_body, check_signature
from sios.hive.scrub import injection_findings, privacy_findings
from sios.improve import Proposal, run_improvement_cycle
from sios.paths import project_root


def static_checks(packet: dict[str, Any]) -> tuple[bool, str]:
    """Checks that never execute anything from the packet."""
    ok, why = check_signature(packet)
    if not ok:
        return False, why
    if packet.get("type") == "recipe":
        from sios.opener.hiverecipes import check_recipe_packet

        return check_recipe_packet(packet)
    if packet.get("type") != "improvement":
        return False, "not an improvement packet"
    body = packet["body"]
    ok, why = check_improvement_body(body)
    if not ok:
        return False, why
    injections = injection_findings(body)
    if injections:
        return False, "looks like instructions hidden in data (untrusted text): " + "; ".join(injections)
    from sios.hive.node import _file_privacy_findings

    private = privacy_findings({"title": body.get("title", ""), "summary": body.get("summary", ""), "failures": body.get("failures", [])})
    private = sorted(set(private) | set(_file_privacy_findings(body.get("files") or {})))
    if private:
        return False, "contains personal data: " + ", ".join(private)
    return True, ""


def sandbox_retest(packet: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    """Return a verdict dict: verdict pass/fail plus local measurements."""
    root = (root or project_root()).resolve()
    ok, why = static_checks(packet)
    if not ok:
        return {"verdict": "fail", "reason": why, "stage": "static", "executed": False}

    body = packet["body"]
    if packet.get("type") == "recipe":
        from sios.opener.hiverecipes import verify_recipe

        return verify_recipe(packet)
    parent = Path(tempfile.mkdtemp(prefix="sios-hive-verify-"))
    copy = parent / "tree"
    try:
        shutil.copytree(
            root,
            copy,
            ignore=shutil.ignore_patterns(".git", ".sios", ".sios-demo", ".sios-state", "__pycache__", "*.pyc", ".venv", "*.egg-info"),
        )
        proposal = Proposal(
            id="hive-" + str(body.get("title", "improvement"))[:40].replace(" ", "-"),
            description=str(body.get("title", "")),
            files=dict(body["files"]),
            source="hive",
        )
        result = run_improvement_cycle(proposal, root=copy, use_scoreboard=True, require_improvement=True)
        before = result.details.get("scoreboard_before") or {}
        after = result.details.get("scoreboard_after") or {}
        regressed = bool(before) and bool(after) and after.get("score", 0) < before.get("score", 0) - 1e-9
        # pass: strictly better here. neutral: works but not better here (for
        # example this bee already has it), so it is not a vote against it.
        # fail: broken, rejected by the checks, or worse than the current version.
        if result.accepted:
            verdict = "pass"
        elif (
            result.tests_passed
            and not regressed
            and result.candidate_score >= result.baseline_score - 1e-9
        ):
            verdict = "neutral"
        else:
            verdict = "fail"
        return {
            "verdict": verdict,
            "reason": result.reason,
            "stage": "sandbox",
            "executed": True,
            "workload_before": round(result.baseline_score, 4),
            "workload_after": round(result.candidate_score, 4),
            "scoreboard_before": before.get("score"),
            "scoreboard_after": after.get("score"),
        }
    finally:
        shutil.rmtree(parent, ignore_errors=True)
