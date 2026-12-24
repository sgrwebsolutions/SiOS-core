"""Automatic Update Governance State Machine (ADR 0042).

Manages the transition from Mother-Repo Signed Updates to Ants Blockchain Consensus:
  MOTHER_ONLY -> HYBRID -> ANTS_PRIMARY

Key invariants:
1. Thresholds are measurable network health metrics signed into TUF root metadata.
2. Hysteretic: automatically falls back to HYBRID or MOTHER_ONLY if the network shrinks,
   loses subnet/ASN diversity, or detects a split-view / fork / Sybil attack.
3. Never silent: every transition emits a plain-language user message in EN, FR, and RU.
4. Protected Core Invariant: boot, chat, voice, UI, installer, and self_improve NEVER
   accept Ants consensus alone — even in ANTS_PRIMARY they require full maintainer
   threshold signatures (+ staged A/B and boot watchdog).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

MOTHER_ONLY = "MOTHER_ONLY"
HYBRID = "HYBRID"
ANTS_PRIMARY = "ANTS_PRIMARY"


@dataclass
class GovernancePolicy:
    """Measurable health thresholds (signed inside TUF root metadata)."""

    # Promote MOTHER_ONLY -> HYBRID
    hybrid_min_attesters: int = 10
    hybrid_min_days: int = 7
    hybrid_min_subnets16: int = 6
    hybrid_min_asns: int = 4

    # Promote HYBRID -> ANTS_PRIMARY
    primary_min_attesters: int = 25
    primary_min_days: int = 30
    primary_min_subnets16: int = 15
    primary_min_asns: int = 8

    # Hysteretic fallback thresholds (lower than promote to prevent flapping)
    fallback_to_hybrid_attesters: int = 18
    fallback_to_hybrid_subnets16: int = 10
    fallback_to_mother_attesters: int = 6
    fallback_to_mother_subnets16: int = 3

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GovernancePolicy":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class NetworkHealth:
    healthy_attesters: int
    sustained_days: int
    distinct_subnets16: int
    distinct_asns: int
    split_view_detected: bool = False
    fork_or_attack_detected: bool = False


@dataclass
class TransitionEvent:
    old_mode: str
    new_mode: str
    changed: bool
    reason: str
    messages: dict[str, str]  # {"en": ..., "fr": ..., "ru": ...}


def _explain_transition(old_mode: str, new_mode: str, health: NetworkHealth, reason: str) -> dict[str, str]:
    proof_note = (
        f"({health.healthy_attesters} peers across {health.distinct_subnets16} subnets and "
        f"{health.distinct_asns} networks over {health.sustained_days} days)"
    )
    if new_mode == ANTS_PRIMARY:
        return {
            "en": f"SiOS now gets updates from other SiOS computers — here's the proof {proof_note}. Protected core updates still require maintainer signatures.",
            "fr": f"SiOS reçoit désormais les mises à jour d'autres ordinateurs SiOS — voici la preuve {proof_note}. Le cœur protégé exige toujours les signatures des mainteneurs.",
            "ru": f"SiOS теперь получает обновления от других компьютеров SiOS — вот доказательство {proof_note}. Защищённое ядро по-прежнему требует подписи мейнтейнеров.",
        }
    if new_mode == HYBRID and old_mode == MOTHER_ONLY:
        return {
            "en": f"SiOS entered Hybrid update mode {proof_note}: updates now require BOTH official signatures and peer verification.",
            "fr": f"SiOS est passé en mode Hybride {proof_note} : les mises à jour exigent désormais les signatures officielles ET la vérification par les pairs.",
            "ru": f"SiOS перешёл в гибридный режим обновлений {proof_note}: теперь требуются И официальные подписи, И подтверждение пиров.",
        }
    return {
        "en": f"SiOS stepped update trust back from {old_mode} to {new_mode} for safety ({reason}).",
        "fr": f"SiOS a ramené le mode de mise à jour de {old_mode} à {new_mode} par sécurité ({reason}).",
        "ru": f"SiOS вернул режим обновлений с {old_mode} на {new_mode} ради безопасности ({reason}).",
    }


class GovernanceStateMachine:
    """Tracks and updates MOTHER_ONLY <-> HYBRID <-> ANTS_PRIMARY with hysteresis."""

    def __init__(self, policy: GovernancePolicy | None = None, initial_mode: str = MOTHER_ONLY) -> None:
        self.policy = policy or GovernancePolicy()
        self.mode = initial_mode
        self.history: list[TransitionEvent] = []

    def evaluate(self, health: NetworkHealth) -> TransitionEvent:
        old = self.mode
        p = self.policy

        # Immediate safety fallback on split-view, fork, or Sybil attack!
        if health.split_view_detected or health.fork_or_attack_detected:
            reason = "split-view or network attack detected"
            self.mode = MOTHER_ONLY
            ev = TransitionEvent(old, self.mode, old != self.mode, reason, _explain_transition(old, self.mode, health, reason))
            if ev.changed:
                self.history.append(ev)
            return ev

        if old == MOTHER_ONLY:
            if (
                health.healthy_attesters >= p.hybrid_min_attesters
                and health.sustained_days >= p.hybrid_min_days
                and health.distinct_subnets16 >= p.hybrid_min_subnets16
                and health.distinct_asns >= p.hybrid_min_asns
            ):
                self.mode = HYBRID
                reason = "Ants network reached hybrid health thresholds"
                ev = TransitionEvent(old, self.mode, True, reason, _explain_transition(old, self.mode, health, reason))
                self.history.append(ev)
                return ev

        elif old == HYBRID:
            if (
                health.healthy_attesters < p.fallback_to_mother_attesters
                or health.distinct_subnets16 < p.fallback_to_mother_subnets16
            ):
                self.mode = MOTHER_ONLY
                reason = "Ants network shrank below safe hybrid floor"
                ev = TransitionEvent(old, self.mode, True, reason, _explain_transition(old, self.mode, health, reason))
                self.history.append(ev)
                return ev
            if (
                health.healthy_attesters >= p.primary_min_attesters
                and health.sustained_days >= p.primary_min_days
                and health.distinct_subnets16 >= p.primary_min_subnets16
                and health.distinct_asns >= p.primary_min_asns
            ):
                self.mode = ANTS_PRIMARY
                reason = "Ants network sustained primary decentralization thresholds"
                ev = TransitionEvent(old, self.mode, True, reason, _explain_transition(old, self.mode, health, reason))
                self.history.append(ev)
                return ev

        elif old == ANTS_PRIMARY:
            if (
                health.healthy_attesters < p.fallback_to_mother_attesters
                or health.distinct_subnets16 < p.fallback_to_mother_subnets16
            ):
                self.mode = MOTHER_ONLY
                reason = "Ants network shrank sharply below safe floor"
                ev = TransitionEvent(old, self.mode, True, reason, _explain_transition(old, self.mode, health, reason))
                self.history.append(ev)
                return ev
            if (
                health.healthy_attesters < p.fallback_to_hybrid_attesters
                or health.distinct_subnets16 < p.fallback_to_hybrid_subnets16
            ):
                self.mode = HYBRID
                reason = "Ants network shrank below primary hysteresis threshold"
                ev = TransitionEvent(old, self.mode, True, reason, _explain_transition(old, self.mode, health, reason))
                self.history.append(ev)
                return ev

        return TransitionEvent(old, self.mode, False, "unchanged", {"en": "", "fr": "", "ru": ""})

    def requirements_for(self, *, touches_core: bool) -> tuple[bool, bool, str]:
        """Return (require_mother_tuf, require_ants_chain, rule_description)."""
        if touches_core:
            # Protected Core Invariant: NEVER Ants-only!
            return (
                True,
                self.mode in (HYBRID, ANTS_PRIMARY),
                "Protected core always requires maintainer threshold signatures + staged A/B & boot watchdog (never Ants-only).",
            )
        if self.mode == MOTHER_ONLY:
            return True, False, "MOTHER_ONLY: maintainer threshold TUF signatures required."
        if self.mode == HYBRID:
            return True, True, "HYBRID: BOTH maintainer TUF signatures AND Ants peer attestations required."
        return False, True, "ANTS_PRIMARY: Ants peer consensus suffices for non-core units."
