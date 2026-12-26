"""Unified tamper-evident PrivacyLedger choke point and egress policy controls (ADR 0051)."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS_HASH = "0" * 64
_LEDGER_LOCK = threading.Lock()

LOCAL_ONLY_GUARANTEES = [
    "Local AI chats & reasoning (qwen2.5:3b)",
    "Personal files & documents (unless explicitly chosen for a job)",
    "Rewind system snapshots & file history",
    "Resume session metadata (no screenshots, no keystrokes, private windows ignored)",
    "Voice audio & local transcription",
    "Week-one personal model (local-only routines, shortcuts & preferences)",
]


def privacy_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        d = Path(base_dir)
    else:
        home = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".local" / "share" / "sios"))
        d = home / "privacy"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ledger_path(base_dir: Path | None = None) -> Path:
    return privacy_root(base_dir) / "egress_ledger.jsonl"


@dataclass
class PrivacyPolicy:
    ants_kill_switch: bool = False
    disabled_sources: list[str] = field(default_factory=list)
    blocked_apps: list[str] = field(default_factory=list)
    auto_block_unexplained: bool = False
    publish_root_to_ants: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PrivacyPolicy":
        return cls(
            ants_kill_switch=bool(d.get("ants_kill_switch", False)),
            disabled_sources=list(d.get("disabled_sources", [])),
            blocked_apps=list(d.get("blocked_apps", [])),
            auto_block_unexplained=bool(d.get("auto_block_unexplained", False)),
            publish_root_to_ants=bool(d.get("publish_root_to_ants", False)),
        )


def load_privacy_policy(base_dir: Path | None = None) -> PrivacyPolicy:
    p = privacy_root(base_dir) / "policy.json"
    if not p.is_file():
        return PrivacyPolicy()
    try:
        return PrivacyPolicy.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError):
        return PrivacyPolicy()


def save_privacy_policy(pol: PrivacyPolicy, base_dir: Path | None = None) -> Path:
    p = privacy_root(base_dir) / "policy.json"
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(pol.to_dict(), indent=2, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    return p


def _canonical(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_merkle_root(hashes: list[str]) -> str:
    """Deterministic SHA-256 Merkle root over ledger entry hashes."""
    if not hashes:
        return GENESIS_HASH
    level = list(hashes)
    while len(level) > 1:
        nxt: list[str] = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            nxt.append(hashlib.sha256((left + ":" + right).encode("ascii")).hexdigest())
        level = nxt
    return level[0]


ANTS_FEATURES = frozenset({"ants", "power", "apps_share", "resume_handoff", "offline_lan"})


def check_egress_allowed(
    feature: str,
    destination: str,
    *,
    process: str = "sios",
    base_dir: Path | None = None,
) -> tuple[bool, str]:
    """Check Ants kill switch, disabled sharing sources, and per-app network permissions."""
    pol = load_privacy_policy(base_dir)
    if pol.ants_kill_switch and feature in ANTS_FEATURES:
        record_egress(feature, destination, 0, reason="Blocked by Ants kill switch", process=process, blocked=True, base_dir=base_dir)
        return False, "Blocked by Ants network kill switch"
    if feature in pol.disabled_sources:
        record_egress(feature, destination, 0, reason=f"Blocked: {feature} sharing is turned off", process=process, blocked=True, base_dir=base_dir)
        return False, f"Sharing source '{feature}' is disabled"
    if process.lower() in [a.lower() for a in pol.blocked_apps]:
        record_egress(feature, destination, 0, reason=f"Blocked by per-app network rule ({process})", process=process, blocked=True, base_dir=base_dir)
        return False, f"App '{process}' is blocked from network access"
    return True, "allowed"


def record_egress(
    feature: str,
    destination: str,
    bytes_sent: int,
    *,
    bytes_received: int = 0,
    encrypted: bool = True,
    reason: str = "",
    process: str = "sios",
    blocked: bool = False,
    details: dict[str, Any] | None = None,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Append one hash-chained entry to the unified PrivacyLedger."""
    p = ledger_path(base_dir)
    with _LEDGER_LOCK:
        seq = 0
        prev = GENESIS_HASH
        if p.is_file():
            try:
                lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if lines:
                    last = json.loads(lines[-1])
                    seq = int(last.get("seq", len(lines)))
                    prev = str(last.get("entry_hash", GENESIS_HASH))
            except (OSError, ValueError, TypeError):
                pass
        body = {
            "seq": seq + 1,
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "feature": feature,
            "destination": destination,
            "bytes_sent": max(0, int(bytes_sent)),
            "bytes_received": max(0, int(bytes_received)),
            "encrypted": bool(encrypted),
            "reason": reason or f"{feature} outbound request",
            "process": process,
            "blocked": bool(blocked),
            "details": details or {},
            "prev_hash": prev,
        }
        entry_hash = hashlib.sha256(_canonical(body)).hexdigest()
        rec = dict(body)
        rec["entry_hash"] = entry_hash
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return rec


def read_egress_entries(base_dir: Path | None = None) -> list[dict[str, Any]]:
    p = ledger_path(base_dir)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            out.append(json.loads(ln))
    return out


def verify_ledger_chain(base_dir: Path | None = None) -> tuple[bool, str, str, int]:
    """Verify hash-chain continuity and return (ok, message, merkle_root, count)."""
    p = ledger_path(base_dir)
    if not p.is_file():
        return True, "Empty ledger (valid genesis)", GENESIS_HASH, 0
    prev = GENESIS_HASH
    hashes: list[str] = []
    expected_seq = 1
    try:
        lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        for idx, ln in enumerate(lines, start=1):
            rec = json.loads(ln)
            if int(rec.get("seq", -1)) != expected_seq:
                return False, f"Sequence gap/tampering at line {idx}", GENESIS_HASH, len(hashes)
            if rec.get("prev_hash") != prev:
                return False, f"Broken hash chain at line {idx}", GENESIS_HASH, len(hashes)
            given_hash = rec.get("entry_hash")
            body = {k: v for k, v in rec.items() if k != "entry_hash"}
            calc = hashlib.sha256(_canonical(body)).hexdigest()
            if calc != given_hash:
                return False, f"Tampered entry hash at line {idx}", GENESIS_HASH, len(hashes)
            prev = calc
            hashes.append(calc)
            expected_seq += 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return False, f"Corrupted ledger JSON: {exc}", GENESIS_HASH, len(hashes)
    return True, f"Verified {len(hashes)} hash-chained ledger entries", compute_merkle_root(hashes), len(hashes)
