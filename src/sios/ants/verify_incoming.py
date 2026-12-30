"""Incoming Ants packet verification: signature, reputation, privacy, and local re-sandboxing.

NEVER trust a peer's word that a recipe or improvement is safe:
  1. Ed25519 signature & packet size check.
  2. Privacy & prompt-injection scan.
  3. Reputation-weighted trust check (banned / low-reputation peers refused).
  4. Type-specific local verification:
     - goal_recipe: Tier A static safety checker + Tier B OS sandbox re-run.
     - model_fit: strict numeric/schema validation.
     - improvement: static_checks (path allowlist + syntax + privacy + injection).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sios.ants.reputation import ReputationStore
from sios.brain.ants import check_model_fit_packet
from sios.goals.composer import import_ants_recipe
from sios.goals.schema import validate_goal_recipe
from sios.ants.packet import check_signature, packet_id
from sios.ants.scrub import injection_findings, privacy_findings
from sios.ants.verifier import static_checks


@dataclass
class VerificationResult:
    accepted: bool
    packet_id: str
    packet_type: str
    reason: str
    trust_weight: float = 0.0
    sandbox_checked: bool = False


def verify_incoming_packet(
    packet: dict[str, Any],
    *,
    peer_key: str,
    reputation: ReputationStore | None = None,
    author_honey: int = 0,
    run_goal_sandbox: bool = True,
) -> VerificationResult:
    """Verify an incoming Ants packet before storing or applying it locally."""
    if not isinstance(packet, dict):
        if reputation:
            reputation.penalize(peer_key, "schema_violation")
        return VerificationResult(False, "", "unknown", "packet is not a dict")

    ok_sig, why_sig = check_signature(packet)
    if not ok_sig:
        if reputation:
            reputation.penalize(peer_key, "bad_signature")
        return VerificationResult(False, "", str(packet.get("type", "unknown")), f"signature rejected: {why_sig}")

    pid = packet_id(packet)
    ptype = str(packet.get("type", "unknown"))
    body = packet.get("body") or {}

    if reputation is not None:
        weight = reputation.effective_weight(peer_key, author_honey=author_honey)
        if weight <= 0.0:
            return VerificationResult(False, pid, ptype, "peer reputation too low or banned", trust_weight=0.0)
    else:
        weight = 1.0

    leaks = privacy_findings(body)
    is_script_recipe = ptype == "goal_recipe" and body.get("action") == "script_recipe"
    inj = [] if is_script_recipe else injection_findings(body)
    if leaks or inj:
        if reputation:
            reputation.penalize(peer_key, "privacy_or_injection")
        return VerificationResult(
            False, pid, ptype, f"rejected for privacy/injection (privacy={leaks}, injection={inj})", trust_weight=weight
        )

    if ptype == "goal_recipe":
        if run_goal_sandbox:
            ok_r, _recipe, detail = import_ants_recipe(packet)
        else:
            ok_r, detail = validate_goal_recipe(body)
        if not ok_r:
            if reputation:
                reputation.penalize(peer_key, "malicious_recipe")
            return VerificationResult(
                False, pid, ptype, f"goal_recipe failed local sandbox/static check: {detail}", trust_weight=weight, sandbox_checked=run_goal_sandbox
            )
        if reputation:
            reputation.reward(peer_key, "sandbox_passed")
        return VerificationResult(True, pid, ptype, "verified + locally re-sandboxed", trust_weight=weight, sandbox_checked=run_goal_sandbox)

    if ptype == "model_fit":
        ok_m, why_m = check_model_fit_packet(packet)
        if not ok_m:
            if reputation:
                reputation.penalize(peer_key, "schema_violation")
            return VerificationResult(False, pid, ptype, f"model_fit rejected: {why_m}", trust_weight=weight)
        if reputation:
            reputation.reward(peer_key, "valid_packet")
        return VerificationResult(True, pid, ptype, "verified model_fit score", trust_weight=weight)

    if ptype == "improvement":
        ok_static, why_static = static_checks(packet)
        if not ok_static:
            if reputation:
                reputation.penalize(peer_key, "malicious_recipe")
            return VerificationResult(False, pid, ptype, f"improvement failed static checks: {why_static}", trust_weight=weight)
        if reputation:
            reputation.reward(peer_key, "valid_packet")
        return VerificationResult(True, pid, ptype, "passed static checks (ready for local sandbox_retest)", trust_weight=weight)

    if ptype == "verification":
        from sios.ants.adaptive_quorum import check_verification_privacy

        ok_v, issues = check_verification_privacy(body)
        if not ok_v:
            if reputation:
                reputation.penalize(peer_key, "privacy_or_injection")
            return VerificationResult(False, pid, ptype, f"verification rejected by adaptive privacy allowlist: {issues}", trust_weight=weight)
        if reputation:
            reputation.reward(peer_key, "valid_packet")
        return VerificationResult(True, pid, ptype, "verified privacy-safe verification report", trust_weight=weight)

    if ptype == "cosign":
        from sios.ants.adaptive_live import check_cosign_packet

        ok_c, why_c = check_cosign_packet(packet)
        if not ok_c:
            return VerificationResult(False, pid, ptype, f"cosign rejected: {why_c}", trust_weight=weight)
        return VerificationResult(True, pid, ptype, "verified maintainer co-signature packet", trust_weight=weight)

    # Other signed Hive packet types (recipe, applied, bulletin, delete)
    if reputation:
        reputation.reward(peer_key, "valid_packet")
    return VerificationResult(True, pid, ptype, f"verified signed {ptype} packet", trust_weight=weight)
