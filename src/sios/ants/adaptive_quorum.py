"""Adaptive Proof of Verification & Staged Rollout for Ants (ADR 0186).

Quorum scales automatically with the live network size (count of distinct,
reputation-aged bees seen recently):

  - bootstrap (< 20 active bees):
      Seal needs >= 2 independent bees on >= 2 distinct hardware tiers,
      0 harm reports, PLUS a trusted maintainer Ed25519 co-signature.
      Prevents one person spinning up 3 VMs from forging a seal.
  - growing (20..200 active bees):
      Seal needs all 3 tiers (weak/mid/strong), >= 2 independent bees per tier,
      from diverse network prefixes (coarse /16 buckets), 0 harm reports.
  - mature (> 200 active bees + sustained diversity):
      Percentage-based quorum + prefix diversity, 0 harm reports; no maintainer
      co-sign required for small non-core changes (lab/ and skills/ only).

Hysteresis prevents flapping near phase boundaries, and any network shrinkage
below the step-down floor or detected attack/split-view steps down immediately.

Per-tier applicability:
  A seal applies ONLY to the hardware tiers that verified it; unverified tiers
  wait for their own confirmation before applying.

Staged rollout & automatic rollback:
  After sealing, ~10% of matching bees apply first (deterministic cohort hash).
  Rollout widens (10% -> 50% -> 100%) only if post-apply metrics do not regress.
  Any local post-apply regression triggers an automatic rollback via the
  existing snapshot/journal system and halts further widening.

Protected Core invariant:
  Boot, chat, voice, UI, installer, and self_improve can NEVER be sealed or
  applied via Ants packets in any phase (including mature). Only lab/ and
  skills/ packets are eligible.
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios import journal
from sios.ants import TIERS
from sios.ants.packet import (
    HIVE_ALLOWED_PREFIXES,
    canonical,
    check_signature,
    packet_id,
)
from sios.ants.scrub import injection_findings, privacy_findings
from sios.ants.signing import Signer, verify_signature
from sios.ants.verifier import static_checks
from sios.improve import append_log, apply_files, rollback_to, snapshot_files

PHASE_BOOTSTRAP = "bootstrap"
PHASE_GROWING = "growing"
PHASE_MATURE = "mature"
PHASES = (PHASE_BOOTSTRAP, PHASE_GROWING, PHASE_MATURE)

# Strict allowlist for verification data shared between bees:
# only test scores, timing, hardware tier (packet header), and worked/didn't.
ALLOWED_VERIFICATION_BODY_KEYS = frozenset(
    {
        "target",
        "verdict",
        "worked",
        "score_before",
        "score_after",
        "score_delta",
        "elapsed_ms",
        "harm",
        "stage",
        "post_apply",
        "workload_before",
        "workload_after",
        "scoreboard_before",
        "scoreboard_after",
    }
)

SHARED_FIELDS_SUMMARY = (
    "test_scores",
    "timing_ms",
    "hardware_tier",
    "worked_verdict",
)


@dataclass
class AdaptiveQuorumPolicy:
    """Configurable thresholds with hysteresis for adaptive Ants quorum."""

    # Promotion thresholds
    growing_min_active_bees: int = 20
    growing_min_prefixes: int = 6
    mature_min_active_bees: int = 200
    mature_min_prefixes: int = 40
    mature_min_sustained_days: int = 14

    # Hysteretic step-down thresholds (strictly lower than promotion floors)
    stepdown_to_bootstrap_bees: int = 14
    stepdown_to_bootstrap_prefixes: int = 4
    stepdown_to_growing_bees: int = 150
    stepdown_to_growing_prefixes: int = 25

    # Bootstrap sealing rules
    bootstrap_min_bees: int = 2
    bootstrap_min_tiers: int = 2
    bootstrap_require_cosign: bool = True
    bootstrap_max_harm: int = 0

    # Growing sealing rules
    growing_min_tiers: int = 3
    growing_min_bees_per_tier: int = 2
    growing_min_distinct_prefixes: int = 3
    growing_max_per_prefix: int = 2
    growing_max_harm: int = 0

    # Mature sealing rules
    mature_quorum_pct: float = 0.05
    mature_min_bees: int = 12
    mature_min_tiers: int = 2
    mature_min_bees_per_tier: int = 2
    mature_min_distinct_prefixes: int = 6
    mature_max_per_prefix: int = 3
    mature_max_harm: int = 0
    mature_require_cosign: bool = False

    # Active-bee eligibility (reputation-aged, seen recently)
    min_bee_age_days: int = 7
    min_bee_reputation: int = 0
    recent_window_days: int = 14

    # Staged rollout waves (% of matching-tier bees)
    rollout_waves: tuple[int, ...] = (10, 50, 100)
    min_canary_reports: int = 1
    max_regression_delta: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["rollout_waves"] = list(self.rollout_waves)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AdaptiveQuorumPolicy":
        cleaned = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        if "rollout_waves" in cleaned:
            cleaned["rollout_waves"] = tuple(int(x) for x in cleaned["rollout_waves"])
        return cls(**cleaned)


@dataclass
class BeeRecord:
    """Observed peer metadata kept locally (never self-reported in packets)."""

    bee_id: str
    tier: str
    net_prefix: str = ""
    age_days: int = 0
    reputation: int = 0
    last_seen_days_ago: int = 0


@dataclass
class NetworkSnapshot:
    """Summary of live, reputation-aged Ants network health."""

    active_bees: int
    distinct_prefixes: int
    sustained_diverse_days: int = 0
    attack_or_split_view_detected: bool = False
    tiers_present: tuple[str, ...] = ()


@dataclass
class PhaseTransition:
    old_phase: str
    new_phase: str
    changed: bool
    reason: str
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def snapshot_from_bees(
    bees: list[BeeRecord],
    *,
    policy: AdaptiveQuorumPolicy | None = None,
    sustained_diverse_days: int = 0,
    attack_or_split_view_detected: bool = False,
) -> NetworkSnapshot:
    """Count distinct, reputation-aged bees seen within the recent window."""
    pol = policy or AdaptiveQuorumPolicy()
    eligible: dict[str, BeeRecord] = {}
    for bee in bees:
        if bee.tier not in TIERS:
            continue
        if bee.age_days < pol.min_bee_age_days:
            continue
        if bee.reputation < pol.min_bee_reputation:
            continue
        if bee.last_seen_days_ago > pol.recent_window_days:
            continue
        eligible[bee.bee_id] = bee

    prefixes = {b.net_prefix for b in eligible.values() if b.net_prefix}
    tiers = tuple(sorted({b.tier for b in eligible.values()}))
    return NetworkSnapshot(
        active_bees=len(eligible),
        distinct_prefixes=len(prefixes),
        sustained_diverse_days=max(0, int(sustained_diverse_days)),
        attack_or_split_view_detected=bool(attack_or_split_view_detected),
        tiers_present=tiers,
    )


class QuorumPhaseStateMachine:
    """Tracks BOOTSTRAP <-> GROWING <-> MATURE with hysteresis and fail-closed step-down."""

    def __init__(
        self,
        policy: AdaptiveQuorumPolicy | None = None,
        initial_phase: str = PHASE_BOOTSTRAP,
    ) -> None:
        if initial_phase not in PHASES:
            raise ValueError(f"unknown quorum phase {initial_phase!r}")
        self.policy = policy or AdaptiveQuorumPolicy()
        self.phase = initial_phase
        self.history: list[PhaseTransition] = []

    def evaluate(self, snapshot: NetworkSnapshot) -> PhaseTransition:
        old = self.phase
        p = self.policy

        # Immediate fail-closed step-down on split-view or attack.
        if snapshot.attack_or_split_view_detected:
            self.phase = PHASE_BOOTSTRAP
            reason = "attack or split-view detected; stepped down to bootstrap (maintainer co-sign required)"
            ev = PhaseTransition(old, self.phase, old != self.phase, reason)
            if ev.changed:
                self.history.append(ev)
            return ev

        if old == PHASE_BOOTSTRAP:
            if (
                snapshot.active_bees >= p.growing_min_active_bees
                and snapshot.distinct_prefixes >= p.growing_min_prefixes
            ):
                if (
                    snapshot.active_bees >= p.mature_min_active_bees
                    and snapshot.distinct_prefixes >= p.mature_min_prefixes
                    and snapshot.sustained_diverse_days >= p.mature_min_sustained_days
                ):
                    self.phase = PHASE_MATURE
                    reason = "network meets mature size and sustained diversity thresholds"
                else:
                    self.phase = PHASE_GROWING
                    reason = "network reached growing active-bee and prefix diversity thresholds"
                ev = PhaseTransition(old, self.phase, True, reason)
                self.history.append(ev)
                return ev

        elif old == PHASE_GROWING:
            if (
                snapshot.active_bees < p.stepdown_to_bootstrap_bees
                or snapshot.distinct_prefixes < p.stepdown_to_bootstrap_prefixes
            ):
                self.phase = PHASE_BOOTSTRAP
                reason = "network shrank below growing step-down floor"
                ev = PhaseTransition(old, self.phase, True, reason)
                self.history.append(ev)
                return ev
            if (
                snapshot.active_bees >= p.mature_min_active_bees
                and snapshot.distinct_prefixes >= p.mature_min_prefixes
                and snapshot.sustained_diverse_days >= p.mature_min_sustained_days
            ):
                self.phase = PHASE_MATURE
                reason = "network sustained mature size and prefix diversity"
                ev = PhaseTransition(old, self.phase, True, reason)
                self.history.append(ev)
                return ev

        elif old == PHASE_MATURE:
            if (
                snapshot.active_bees < p.stepdown_to_bootstrap_bees
                or snapshot.distinct_prefixes < p.stepdown_to_bootstrap_prefixes
            ):
                self.phase = PHASE_BOOTSTRAP
                reason = "network shrank sharply below bootstrap floor"
                ev = PhaseTransition(old, self.phase, True, reason)
                self.history.append(ev)
                return ev
            if (
                snapshot.active_bees < p.stepdown_to_growing_bees
                or snapshot.distinct_prefixes < p.stepdown_to_growing_prefixes
            ):
                self.phase = PHASE_GROWING
                reason = "network shrank below mature step-down floor"
                ev = PhaseTransition(old, self.phase, True, reason)
                self.history.append(ev)
                return ev

        return PhaseTransition(old, self.phase, False, "phase unchanged")


def sign_maintainer_cosign(
    maintainer: Signer,
    target_packet_id: str,
    *,
    day: str | None = None,
) -> dict[str, Any]:
    """Create a maintainer Ed25519 co-signature over a target improvement packet_id."""
    payload = {
        "v": 1,
        "type": "cosign",
        "target": str(target_packet_id),
        "maintainer": maintainer.public,
        "maintainer_id": maintainer.node_id,
        "alg": maintainer.alg,
        "time": day or date.today().isoformat(),
    }
    payload["sig"] = maintainer.sign(canonical(payload))
    return payload


def verify_maintainer_cosign(
    cosign: dict[str, Any] | None,
    target_packet_id: str,
    trusted_maintainers: set[str] | list[str] | tuple[str, ...],
) -> tuple[bool, str]:
    """Fail-closed verification of a maintainer co-signature."""
    trusted = {str(k) for k in (trusted_maintainers or ()) if k}
    if not trusted:
        return False, "no trusted maintainer keys configured"
    if not isinstance(cosign, dict):
        return False, "missing maintainer co-signature"
    if cosign.get("type") != "cosign":
        return False, "not a cosign object"
    if str(cosign.get("target", "")) != str(target_packet_id):
        return False, "co-signature target mismatch"
    pub = str(cosign.get("maintainer", ""))
    if pub not in trusted:
        return False, "co-signer is not a trusted maintainer"
    if hashlib.sha256(pub.encode("utf-8")).hexdigest()[:16] != str(cosign.get("maintainer_id", "")):
        return False, "maintainer_id does not match public key"
    unsigned = {k: v for k, v in cosign.items() if k != "sig"}
    if not verify_signature(pub, canonical(unsigned), str(cosign.get("sig", "")), str(cosign.get("alg", "ed25519"))):
        return False, "invalid maintainer co-signature"
    return True, "valid maintainer co-signature"


def sanitize_verification_metrics(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep strictly the privacy-safe verification fields (scores, timing, verdict)."""
    out: dict[str, Any] = {}
    if "target" in raw:
        out["target"] = str(raw["target"])
    verdict = str(raw.get("verdict", "")).strip().lower()
    if verdict in {"pass", "fail", "neutral"}:
        out["verdict"] = verdict
    if "worked" in raw:
        out["worked"] = bool(raw["worked"])
    elif verdict in {"pass", "fail"}:
        out["worked"] = verdict == "pass"
    for num_key in ("score_before", "score_after", "score_delta", "elapsed_ms"):
        if num_key in raw and isinstance(raw[num_key], (int, float)) and not isinstance(raw[num_key], bool):
            out[num_key] = round(float(raw[num_key]), 4)
    if "harm" in raw:
        out["harm"] = bool(raw["harm"])
    if "post_apply" in raw:
        out["post_apply"] = bool(raw["post_apply"])
    if "stage" in raw and str(raw["stage"]) in {"static", "sandbox", "post_apply"}:
        out["stage"] = str(raw["stage"])
    return out


def check_verification_privacy(body: dict[str, Any]) -> tuple[bool, list[str]]:
    """Fail-closed check: only allowlisted verification fields and zero PII/injections."""
    if not isinstance(body, dict):
        return False, ["body_not_dict"]
    issues: list[str] = []
    extra = sorted(set(body.keys()) - ALLOWED_VERIFICATION_BODY_KEYS)
    if extra:
        issues.append("disallowed_fields:" + ",".join(extra))
    leaks = privacy_findings(body)
    if leaks:
        issues.extend(f"pii:{item}" for item in leaks)
    injs = injection_findings(body)
    if injs:
        issues.extend(f"injection:{item}" for item in injs)
    return len(issues) == 0, issues


def _is_non_core_improvement(packet: dict[str, Any]) -> tuple[bool, str]:
    """Enforce Protected Core invariant: only lab/ and skills/ files may ever be sealed."""
    if packet.get("type") == "recipe":
        # Opener recipes carry no files, so they cannot touch the protected core.
        ok_r, why_r = static_checks(packet)
        return (True, "") if ok_r else (False, why_r)
    if packet.get("type") != "improvement":
        return False, "packet is not an improvement"
    files = (packet.get("body") or {}).get("files")
    if not isinstance(files, dict) or not files:
        return False, "improvement has no files"
    for rel in files:
        if not isinstance(rel, str) or not rel.startswith(HIVE_ALLOWED_PREFIXES):
            return False, f"protected_core_refused:{rel}"
    ok, why = static_checks(packet)
    if not ok:
        return False, why
    return True, ""


def _valid_cosign_present(
    pid: str,
    cosigns: list[dict[str, Any]] | None,
    trusted_maintainers: set[str] | list[str] | tuple[str, ...] | None,
) -> tuple[bool, str]:
    if not cosigns:
        return False, "missing maintainer co-signature"
    last_why = "invalid maintainer co-signature"
    for cs in cosigns:
        ok, why = verify_maintainer_cosign(cs, pid, trusted_maintainers or ())
        if ok:
            return True, why
        last_why = why
    return False, last_why


def _apply_prefix_cap(
    verifiers: dict[str, dict[str, Any]],
    peer_prefixes: dict[str, str],
    max_per_prefix: int,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Keep at most max_per_prefix verifiers from any single network prefix."""
    prefix_counts: dict[str, int] = defaultdict(int)
    accepted: dict[str, dict[str, Any]] = {}
    distinct_prefixes: set[str] = set()
    for verifier, pkt in sorted(verifiers.items()):
        pfx = str(peer_prefixes.get(verifier, "")).strip()
        if not pfx:
            continue
        if prefix_counts[pfx] >= max_per_prefix:
            continue
        prefix_counts[pfx] += 1
        accepted[verifier] = pkt
        distinct_prefixes.add(pfx)
    return accepted, distinct_prefixes


def evaluate_adaptive_seal(
    packet: dict[str, Any],
    verifications: list[dict[str, Any]],
    *,
    phase: str,
    snapshot: NetworkSnapshot,
    policy: AdaptiveQuorumPolicy | None = None,
    cosigns: list[dict[str, Any]] | None = None,
    trusted_maintainers: set[str] | list[str] | tuple[str, ...] | None = None,
    peer_prefixes: dict[str, str] | None = None,
    reputation_map: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Evaluate whether an improvement packet is sealed under the current phase.

    Returns a dict with:
      status: "sealed" | "pending" | "rejected"
      phase: current quorum phase
      sealed_tiers: sorted list of hardware tiers the seal applies to
      waiting_tiers: sorted list of hardware tiers still waiting for confirmation
      harm_reports: count of fail/harm verdicts
      passing_bees: count of accepted passing verifiers
      distinct_prefixes: count of distinct network prefixes among accepted verifiers
      cosign_verified: bool
      reasons: list[str]
    """
    pol = policy or AdaptiveQuorumPolicy()
    pid = packet_id(packet)

    # Protected Core invariant applies in EVERY phase (including mature).
    ok_core, why_core = _is_non_core_improvement(packet)
    if not ok_core:
        return {
            "packet_id": pid,
            "status": "rejected",
            "phase": phase,
            "sealed_tiers": [],
            "waiting_tiers": list(TIERS),
            "harm_reports": 0,
            "passing_bees": 0,
            "distinct_prefixes": 0,
            "cosign_verified": False,
            "reasons": [why_core],
        }

    # Collect latest valid, privacy-clean verification per distinct non-author bee.
    latest_by_bee: dict[str, dict[str, Any]] = {}
    for vp in verifications:
        ok_sig, _ = check_signature(vp)
        if not ok_sig or vp.get("type") != "verification":
            continue
        body = vp.get("body") or {}
        if str(body.get("target", "")) != pid:
            continue
        verifier = str(vp.get("author", ""))
        if not verifier or verifier == packet.get("author"):
            continue
        if reputation_map is not None and reputation_map.get(verifier, 0) < pol.min_bee_reputation:
            continue
        ok_priv, _ = check_verification_privacy(body)
        if not ok_priv:
            continue
        latest_by_bee[verifier] = vp

    harm_bees: set[str] = set()
    pass_by_bee: dict[str, dict[str, Any]] = {}
    for verifier, vp in latest_by_bee.items():
        body = vp.get("body") or {}
        verdict = str(body.get("verdict", "")).lower()
        if verdict == "fail" or body.get("harm") is True or body.get("worked") is False:
            harm_bees.add(verifier)
        elif verdict == "pass":
            pass_by_bee[verifier] = vp

    if harm_bees:
        return {
            "packet_id": pid,
            "status": "rejected",
            "phase": phase,
            "sealed_tiers": [],
            "waiting_tiers": list(TIERS),
            "harm_reports": len(harm_bees),
            "passing_bees": len(pass_by_bee),
            "distinct_prefixes": 0,
            "cosign_verified": False,
            "reasons": [f"{len(harm_bees)} harm/fail report(s) block sealing"],
        }

    cosign_ok, cosign_why = _valid_cosign_present(pid, cosigns, trusted_maintainers)
    prefixes_map = peer_prefixes or {}

    if phase == PHASE_BOOTSTRAP:
        tier_passers: dict[str, set[str]] = {t: set() for t in TIERS}
        for verifier, vp in pass_by_bee.items():
            t = str(vp.get("tier", ""))
            if t in TIERS:
                tier_passers[t].add(verifier)
        verified_tiers = sorted(t for t in TIERS if len(tier_passers[t]) >= 1)
        reasons: list[str] = []
        if pol.bootstrap_require_cosign and not cosign_ok:
            reasons.append(f"bootstrap phase requires maintainer co-signature ({cosign_why})")
        if len(pass_by_bee) < pol.bootstrap_min_bees:
            reasons.append(f"needs >= {pol.bootstrap_min_bees} independent bees (has {len(pass_by_bee)})")
        if len(verified_tiers) < pol.bootstrap_min_tiers:
            reasons.append(f"needs >= {pol.bootstrap_min_tiers} distinct hardware tiers (has {len(verified_tiers)})")
        sealed = len(reasons) == 0
        sealed_tiers = verified_tiers if sealed else []
        waiting_tiers = sorted(t for t in TIERS if t not in sealed_tiers)
        return {
            "packet_id": pid,
            "status": "sealed" if sealed else "pending",
            "phase": phase,
            "sealed_tiers": sealed_tiers,
            "waiting_tiers": waiting_tiers,
            "harm_reports": 0,
            "passing_bees": len(pass_by_bee),
            "distinct_prefixes": len({prefixes_map.get(v, "") for v in pass_by_bee if prefixes_map.get(v)}),
            "cosign_verified": cosign_ok,
            "reasons": reasons,
        }

    if phase == PHASE_GROWING:
        accepted, distinct_pfx = _apply_prefix_cap(pass_by_bee, prefixes_map, pol.growing_max_per_prefix)
        tier_passers = {t: set() for t in TIERS}
        for verifier, vp in accepted.items():
            t = str(vp.get("tier", ""))
            if t in TIERS:
                tier_passers[t].add(verifier)
        confirmed_tiers = sorted(t for t in TIERS if len(tier_passers[t]) >= pol.growing_min_bees_per_tier)
        reasons = []
        if len(distinct_pfx) < pol.growing_min_distinct_prefixes:
            reasons.append(
                f"growing phase needs >= {pol.growing_min_distinct_prefixes} distinct network prefixes (has {len(distinct_pfx)})"
            )
        if len(confirmed_tiers) < pol.growing_min_tiers:
            missing = [t for t in TIERS if t not in confirmed_tiers]
            reasons.append(
                f"growing phase needs >= {pol.growing_min_bees_per_tier} bees per tier across all tiers (missing: {', '.join(missing)})"
            )
        sealed = len(reasons) == 0
        sealed_tiers = confirmed_tiers if sealed else []
        waiting_tiers = sorted(t for t in TIERS if t not in sealed_tiers)
        return {
            "packet_id": pid,
            "status": "sealed" if sealed else "pending",
            "phase": phase,
            "sealed_tiers": sealed_tiers,
            "waiting_tiers": waiting_tiers,
            "harm_reports": 0,
            "passing_bees": len(accepted),
            "distinct_prefixes": len(distinct_pfx),
            "cosign_verified": cosign_ok,
            "reasons": reasons,
        }

    # PHASE_MATURE: percentage-based quorum + prefix diversity, no co-sign required for lab/ and skills/.
    accepted, distinct_pfx = _apply_prefix_cap(pass_by_bee, prefixes_map, pol.mature_max_per_prefix)
    required_bees = max(pol.mature_min_bees, math.ceil(max(1, snapshot.active_bees) * pol.mature_quorum_pct))
    tier_passers = {t: set() for t in TIERS}
    for verifier, vp in accepted.items():
        t = str(vp.get("tier", ""))
        if t in TIERS:
            tier_passers[t].add(verifier)
    confirmed_tiers = sorted(t for t in TIERS if len(tier_passers[t]) >= pol.mature_min_bees_per_tier)
    reasons = []
    if pol.mature_require_cosign and not cosign_ok:
        reasons.append(f"maintainer co-signature required ({cosign_why})")
    if len(accepted) < required_bees:
        reasons.append(f"mature phase needs >= {required_bees} passing bees (has {len(accepted)})")
    if len(distinct_pfx) < pol.mature_min_distinct_prefixes:
        reasons.append(
            f"mature phase needs >= {pol.mature_min_distinct_prefixes} distinct network prefixes (has {len(distinct_pfx)})"
        )
    if len(confirmed_tiers) < pol.mature_min_tiers:
        reasons.append(f"mature phase needs >= {pol.mature_min_tiers} confirmed tiers (has {len(confirmed_tiers)})")
    sealed = len(reasons) == 0
    sealed_tiers = confirmed_tiers if sealed else []
    waiting_tiers = sorted(t for t in TIERS if t not in sealed_tiers)
    return {
        "packet_id": pid,
        "status": "sealed" if sealed else "pending",
        "phase": phase,
        "sealed_tiers": sealed_tiers,
        "waiting_tiers": waiting_tiers,
        "harm_reports": 0,
        "passing_bees": len(accepted),
        "distinct_prefixes": len(distinct_pfx),
        "cosign_verified": cosign_ok,
        "reasons": reasons,
    }


def applies_to_tier(seal_result: dict[str, Any], tier: str) -> bool:
    """Return True iff the packet is sealed AND verified for this hardware tier."""
    return seal_result.get("status") == "sealed" and tier in (seal_result.get("sealed_tiers") or [])


def rollout_bucket(bee_id: str, target_packet_id: str) -> int:
    """Deterministic [0..99] bucket for staged rollout cohort membership."""
    digest = hashlib.sha256(f"{bee_id}:{target_packet_id}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 100


def in_rollout_cohort(bee_id: str, target_packet_id: str, rollout_pct: int) -> bool:
    """True when this bee falls inside the active rollout percentage."""
    pct = max(0, min(100, int(rollout_pct)))
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    return rollout_bucket(bee_id, target_packet_id) < pct


@dataclass
class RolloutState:
    packet_id: str
    tier: str
    wave_index: int = 0
    rollout_pct: int = 10
    halted: bool = False
    halt_reason: str = ""
    healthy_bees: list[str] = field(default_factory=list)
    regressed_bees: list[str] = field(default_factory=list)


class StagedRolloutManager:
    """Manages staged rollout waves (~10% -> 50% -> 100%) per (packet_id, tier)."""

    def __init__(self, policy: AdaptiveQuorumPolicy | None = None) -> None:
        self.policy = policy or AdaptiveQuorumPolicy()
        self._states: dict[tuple[str, str], RolloutState] = {}

    def state(self, target_packet_id: str, tier: str) -> RolloutState:
        key = (target_packet_id, tier)
        st = self._states.get(key)
        if st is None:
            first_pct = self.policy.rollout_waves[0] if self.policy.rollout_waves else 10
            st = RolloutState(packet_id=target_packet_id, tier=tier, wave_index=0, rollout_pct=first_pct)
            self._states[key] = st
        return st

    def can_apply(
        self,
        target_packet_id: str,
        *,
        bee_id: str,
        tier: str,
        seal_result: dict[str, Any],
    ) -> tuple[bool, str]:
        if not applies_to_tier(seal_result, tier):
            return False, f"not sealed for tier {tier}"
        st = self.state(target_packet_id, tier)
        if st.halted:
            return False, f"rollout halted: {st.halt_reason}"
        if not in_rollout_cohort(bee_id, target_packet_id, st.rollout_pct):
            return False, f"outside staged rollout cohort ({st.rollout_pct}%)"
        return True, f"eligible in {st.rollout_pct}% rollout wave"

    def record_post_apply(
        self,
        target_packet_id: str,
        *,
        tier: str,
        bee_id: str,
        worked: bool,
        score_before: float,
        score_after: float,
        elapsed_ms: float = 0.0,
    ) -> dict[str, Any]:
        """Record post-apply metrics; widen wave if healthy, halt on regression."""
        st = self.state(target_packet_id, tier)
        delta = round(float(score_after) - float(score_before), 4)
        regressed = (not worked) or (delta < -self.policy.max_regression_delta)
        if regressed:
            st.halted = True
            st.halt_reason = f"post-apply regression on {tier} (worked={worked}, delta={delta})"
            if bee_id not in st.regressed_bees:
                st.regressed_bees.append(bee_id)
            return {
                "action": "rollback",
                "halted": True,
                "rollout_pct": st.rollout_pct,
                "delta": delta,
                "elapsed_ms": round(float(elapsed_ms), 2),
                "reason": st.halt_reason,
            }

        if bee_id not in st.healthy_bees:
            st.healthy_bees.append(bee_id)

        widened = False
        waves = self.policy.rollout_waves
        if not st.halted and st.wave_index + 1 < len(waves):
            needed = self.policy.min_canary_reports * (st.wave_index + 1)
            if len(st.healthy_bees) >= needed:
                st.wave_index += 1
                st.rollout_pct = waves[st.wave_index]
                widened = True

        return {
            "action": "widened" if widened else "hold",
            "halted": st.halted,
            "rollout_pct": st.rollout_pct,
            "delta": delta,
            "elapsed_ms": round(float(elapsed_ms), 2),
            "reason": f"rollout at {st.rollout_pct}%",
        }


def apply_packet_with_auto_rollback(
    packet: dict[str, Any],
    *,
    root: Path,
    bee_id: str,
    tier: str,
    seal_result: dict[str, Any],
    rollout: StagedRolloutManager,
    post_apply_measure: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    """Apply an adaptive-sealed packet if in rollout cohort; auto-rollback on regression."""
    pid = packet_id(packet)
    ok_core, why_core = _is_non_core_improvement(packet)
    if not ok_core:
        return {"packet_id": pid, "applied": False, "rolled_back": False, "reason": why_core}

    ok_apply, why_apply = rollout.can_apply(pid, bee_id=bee_id, tier=tier, seal_result=seal_result)
    if not ok_apply:
        return {"packet_id": pid, "applied": False, "rolled_back": False, "reason": why_apply}

    files = packet["body"]["files"]
    snapshot_id = f"ants-staged-{pid[:16]}"
    snapshot_files(root, list(files), snapshot_id)
    apply_files(root, files)
    journal.record(
        "ants_staged_apply",
        f"Applied staged Ants improvement {pid[:12]} ({packet['body'].get('title', '')})",
        {"type": "hive_snapshot", "snapshot_id": snapshot_id, "message": "Restored files before staged Ants apply."},
    )
    append_log({"event": "ants-staged-apply", "packet_id": pid, "snapshot_id": snapshot_id, "tier": tier})

    metrics = post_apply_measure(root)
    worked = bool(metrics.get("worked", False))
    score_before = float(metrics.get("score_before", 0.0))
    score_after = float(metrics.get("score_after", 0.0))
    elapsed_ms = float(metrics.get("elapsed_ms", 0.0))

    fb = rollout.record_post_apply(
        pid,
        tier=tier,
        bee_id=bee_id,
        worked=worked,
        score_before=score_before,
        score_after=score_after,
        elapsed_ms=elapsed_ms,
    )
    if fb["action"] == "rollback":
        restored = rollback_to(snapshot_id)
        journal.record(
            "ants_auto_rollback",
            f"Auto-rolled back regressed Ants improvement {pid[:12]} ({fb['reason']})",
            {"type": "note", "snapshot_id": snapshot_id, "restored": restored},
        )
        append_log({"event": "ants-auto-rollback", "packet_id": pid, "snapshot_id": snapshot_id, "restored": restored})
        return {
            "packet_id": pid,
            "applied": False,
            "rolled_back": bool(restored),
            "snapshot_id": snapshot_id,
            "rollout": fb,
            "reason": fb["reason"],
        }

    return {
        "packet_id": pid,
        "applied": True,
        "rolled_back": False,
        "snapshot_id": snapshot_id,
        "rollout": fb,
        "reason": fb["reason"],
    }


def adaptive_quorum_receipt_summary(phase: str = PHASE_BOOTSTRAP) -> dict[str, Any]:
    """Privacy receipt summary of what Ants adaptive verification shares."""
    return {
        "adaptive_quorum_phase": phase if phase in PHASES else PHASE_BOOTSTRAP,
        "shared_fields_allowlist": list(SHARED_FIELDS_SUMMARY),
        "personal_data_shared": False,
        "files_or_chats_shared": False,
        "opt_in_default_off": True,
        "protected_core_via_ants": False,
    }
