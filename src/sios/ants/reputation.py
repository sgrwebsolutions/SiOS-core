"""Peer reputation, rate limiting, and anti-abuse enforcement for Ants P2P."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


PENALTIES: dict[str, float] = {
    "bad_signature": -25.0,
    "node_id_mismatch": -40.0,
    "oversized_frame": -20.0,
    "malformed_json": -15.0,
    "schema_violation": -25.0,
    "privacy_or_injection": -40.0,
    "malicious_recipe": -50.0,
    "rate_limit": -10.0,
    "replay_or_stale": -10.0,
    "encryption_downgrade": -45.0,
    "bad_handshake": -30.0,
    "bad_aead": -25.0,
    "replay_frame": -20.0,
    "relay_drop": -15.0,
    "relay_abuse": -40.0,
}

REWARDS: dict[str, float] = {
    "valid_pong": 0.5,
    "valid_message": 0.25,
    "valid_packet": 2.0,
    "sandbox_passed": 5.0,
    "relay_success": 0.5,
}

BAN_THRESHOLD = -30.0
BASE_BAN_SECONDS = 300.0


@dataclass
class PeerStats:
    peer_key: str
    score: float = 0.0
    valid_msgs: int = 0
    invalid_msgs: int = 0
    banned_until: float = 0.0
    reasons: list[str] = field(default_factory=list)
    tokens: float = 40.0
    last_refill: float = field(default_factory=time.monotonic)


class ReputationStore:
    """Tracks peer behavior, rate limits floods, and bans malicious peers."""

    def __init__(
        self,
        *,
        rate_per_sec: float = 25.0,
        burst: float = 50.0,
        ban_threshold: float = BAN_THRESHOLD,
        ban_seconds: float = BASE_BAN_SECONDS,
    ) -> None:
        self.rate_per_sec = rate_per_sec
        self.burst = burst
        self.ban_threshold = ban_threshold
        self.ban_seconds = ban_seconds
        self._peers: dict[str, PeerStats] = {}

    def _get(self, peer_key: str) -> PeerStats:
        st = self._peers.get(peer_key)
        if st is None:
            st = PeerStats(peer_key=peer_key, tokens=self.burst)
            self._peers[peer_key] = st
        return st

    def is_banned(self, peer_key: str, now: float | None = None) -> bool:
        st = self._peers.get(peer_key)
        if st is None:
            return False
        t = time.monotonic() if now is None else now
        return st.banned_until > t

    def allow_rate(self, peer_key: str, now: float | None = None) -> bool:
        """Token-bucket rate limit per peer IP/ID."""
        st = self._get(peer_key)
        t = time.monotonic() if now is None else now
        elapsed = max(0.0, t - st.last_refill)
        st.tokens = min(self.burst, st.tokens + elapsed * self.rate_per_sec)
        st.last_refill = t
        if st.tokens >= 1.0:
            st.tokens -= 1.0
            return True
        self.penalize(peer_key, "rate_limit", now=t)
        return False

    def penalize(self, peer_key: str, reason: str, now: float | None = None) -> PeerStats:
        st = self._get(peer_key)
        delta = PENALTIES.get(reason, -15.0)
        st.score = max(-100.0, st.score + delta)
        st.invalid_msgs += 1
        st.reasons.append(reason)
        if len(st.reasons) > 20:
            st.reasons = st.reasons[-20:]
        if st.score <= self.ban_threshold:
            t = time.monotonic() if now is None else now
            mult = 1.0 + max(0.0, (self.ban_threshold - st.score) / 25.0)
            st.banned_until = max(st.banned_until, t + self.ban_seconds * mult)
        return st

    def reward(self, peer_key: str, reason: str) -> PeerStats:
        st = self._get(peer_key)
        delta = REWARDS.get(reason, 0.25)
        st.score = min(100.0, st.score + delta)
        st.valid_msgs += 1
        return st

    def score(self, peer_key: str) -> float:
        st = self._peers.get(peer_key)
        return st.score if st is not None else 0.0

    def effective_weight(self, peer_key: str, author_honey: int = 0) -> float:
        """Combine peer transport reputation and Ants honey into a [0.0, 4.0] trust weight."""
        if self.is_banned(peer_key):
            return 0.0
        sc = self.score(peer_key)
        if sc < -10.0:
            return 0.0
        base = 1.0 + max(0.0, min(1.0, sc / 50.0))
        honey_bonus = min(2.0, max(0, author_honey) / 50.0)
        return round(min(4.0, base + honey_bonus), 2)

    def snapshot(self) -> dict[str, dict[str, object]]:
        now = time.monotonic()
        return {
            k: {
                "score": round(v.score, 2),
                "valid_msgs": v.valid_msgs,
                "invalid_msgs": v.invalid_msgs,
                "banned": v.banned_until > now,
                "recent_reasons": list(v.reasons[-5:]),
            }
            for k, v in self._peers.items()
        }
