"""Fair-share give-to-get credit ledger & peer reputation for Borrow Power.

No mining, no crypto tokens:
- Every SiOS machine gets a free baseline (100.0 credits) so weak PCs are NEVER
  excluded from borrowing power.
- Lending spare compute earns credits; borrowing spends credits.
- Peers that cheat (fail redundant execution or canary verification) are slashed
  and banned from future scheduling.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.power.config import power_root


FREE_BASELINE_CREDITS = 100.0
CHEAT_PENALTY = -45.0
HONEST_REWARD = 3.0
BAN_SCORE = -30.0


@dataclass
class PeerTrust:
    peer_id: str
    score: float = 0.0
    jobs_honest: int = 0
    jobs_cheated: int = 0
    jobs_dropped: int = 0
    banned: bool = False
    last_seen: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PeerTrust":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


class FairShareLedger:
    """Local fair-share credit & peer trust ledger ($SIOS_HOME/power/credits.json)."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.path = power_root(base_dir) / "credits.json"
        self._state = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {
            "balance": FREE_BASELINE_CREDITS,
            "earned_total": 0.0,
            "spent_total": 0.0,
            "free_baseline": FREE_BASELINE_CREDITS,
            "peers": {},
            "history": [],
        }

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    @property
    def balance(self) -> float:
        return round(float(self._state.get("balance", FREE_BASELINE_CREDITS)), 2)

    def can_borrow(self, cost: float) -> bool:
        return self.balance >= float(cost) or self.balance > 0.0

    def record_borrow(self, peer_id: str, job_kind: str, cost: float) -> float:
        c = max(0.1, float(cost))
        self._state["balance"] = max(0.0, round(self.balance - c, 2))
        self._state["spent_total"] = round(float(self._state.get("spent_total", 0.0)) + c, 2)
        self._state.setdefault("history", []).append({
            "ts": int(time.time()), "type": "borrow", "peer_id": peer_id, "job_kind": job_kind, "credits": -c
        })
        self._state["history"] = self._state["history"][-200:]
        self.save()
        return self.balance

    def record_lend(self, peer_id: str, job_kind: str, earned: float) -> float:
        e = max(0.1, float(earned))
        self._state["balance"] = round(self.balance + e, 2)
        self._state["earned_total"] = round(float(self._state.get("earned_total", 0.0)) + e, 2)
        self._state.setdefault("history", []).append({
            "ts": int(time.time()), "type": "lend", "peer_id": peer_id, "job_kind": job_kind, "credits": e
        })
        self._state["history"] = self._state["history"][-200:]
        self.save()
        return self.balance

    def get_peer(self, peer_id: str) -> PeerTrust:
        raw = (self._state.get("peers") or {}).get(peer_id)
        if isinstance(raw, dict):
            return PeerTrust.from_dict(raw)
        return PeerTrust(peer_id=peer_id)

    def _put_peer(self, pt: PeerTrust) -> None:
        self._state.setdefault("peers", {})[pt.peer_id] = pt.to_dict()
        self.save()

    def reward_peer(self, peer_id: str) -> PeerTrust:
        pt = self.get_peer(peer_id)
        pt.score = round(pt.score + HONEST_REWARD, 2)
        pt.jobs_honest += 1
        pt.last_seen = time.time()
        self._put_peer(pt)
        return pt

    def penalize_cheater(self, peer_id: str) -> PeerTrust:
        pt = self.get_peer(peer_id)
        pt.score = round(pt.score + CHEAT_PENALTY, 2)
        pt.jobs_cheated += 1
        pt.last_seen = time.time()
        if pt.score <= BAN_SCORE:
            pt.banned = True
        self._put_peer(pt)
        return pt

    def note_peer_drop(self, peer_id: str) -> PeerTrust:
        pt = self.get_peer(peer_id)
        pt.score = round(pt.score - 5.0, 2)
        pt.jobs_dropped += 1
        pt.last_seen = time.time()
        self._put_peer(pt)
        return pt

    def is_banned(self, peer_id: str) -> bool:
        return self.get_peer(peer_id).banned

    def summary(self) -> dict[str, Any]:
        peers = self._state.get("peers") or {}
        return {
            "balance": self.balance,
            "free_baseline": FREE_BASELINE_CREDITS,
            "earned_total": round(float(self._state.get("earned_total", 0.0)), 2),
            "spent_total": round(float(self._state.get("spent_total", 0.0)), 2),
            "known_peers": len(peers),
            "banned_peers": sum(1 for p in peers.values() if isinstance(p, dict) and p.get("banned")),
        }
