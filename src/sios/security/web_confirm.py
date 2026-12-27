"""Single-use, action-bound confirmation store for Breath Evolved web shell (ADR 0082).

Invariants:
- Strictly in-memory (zero secrets or tokens written to disk).
- Thread-safe via threading.Lock.
- Challenges and approval tokens use 256-bit secrets.token_urlsafe(32).
- Approval consumption uses constant-time hmac.compare_digest, enforces exact
  (action, target) binding and expiry, and atomically deletes tokens on first use.
- Every issued/approved/denied/consumed/rejected event is appended to
  PermissionBroker's JSONL audit log without logging any token or challenge secret.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.security.broker import PermissionBroker, broker_decisions_path

DEFAULT_TTL_SECONDS = 60.0
MAX_TTL_SECONDS = 300.0
MAX_PENDING_ENTRIES = 256


@dataclass(frozen=True)
class ConfirmationChallenge:
    challenge_id: str
    action: str
    target: str
    summary: str
    expires_at: float
    ttl_seconds: float
    created_at: str

    def to_public_dict(self, now: float | None = None) -> dict[str, Any]:
        cur = time.monotonic() if now is None else now
        remaining = max(0.0, self.expires_at - cur)
        return {
            "challenge_id": self.challenge_id,
            "action": self.action,
            "target": self.target,
            "summary": self.summary,
            "expires_in": round(remaining, 2),
        }


@dataclass
class _ChallengeRecord:
    challenge: ConfirmationChallenge
    approved: bool = False


@dataclass(frozen=True)
class _ApprovalRecord:
    token: str
    action: str
    target: str
    summary: str
    expires_at: float


class WebConfirmationStore:
    """In-memory, thread-safe single-use action-bound confirmation store."""

    def __init__(self, *, base_dir: Path | None = None) -> None:
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self._lock = threading.Lock()
        self._challenges: dict[str, _ChallengeRecord] = {}
        self._approvals: dict[str, _ApprovalRecord] = {}

    def _audit(
        self,
        event: str,
        *,
        action: str,
        target: str,
        allowed: bool,
        reason: str,
        summary: str = "",
    ) -> None:
        """Append a non-secret audit record to PermissionBroker's decisions log."""
        try:
            log_path = broker_decisions_path(self._base_dir)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            desc = f"{event}: {action} target={target}"
            if summary:
                desc = f"{desc} ({summary})"
            rec = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "tool": f"web_confirm:{action}",
                "risk": "confirm",
                "allowed": bool(allowed),
                "requires_confirm": True,
                "reason": reason,
                "description": desc[:200],
                "tainted": False,
            }
            line = (json.dumps(rec, sort_keys=True) + "\n").encode("utf-8")
            fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        except OSError:
            pass

    def _prune_locked(self, now: float) -> None:
        expired_c = [k for k, rec in self._challenges.items() if rec.challenge.expires_at <= now]
        for k in expired_c:
            del self._challenges[k]
        expired_a = [k for k, rec in self._approvals.items() if rec.expires_at <= now]
        for k in expired_a:
            del self._approvals[k]

    def _find_challenge_key_locked(self, challenge_id: str) -> str | None:
        if not challenge_id:
            return None
        matched: str | None = None
        for key in self._challenges:
            if hmac.compare_digest(key, challenge_id):
                matched = key
        return matched

    def _find_approval_key_locked(self, approval_token: str) -> str | None:
        if not approval_token:
            return None
        matched: str | None = None
        for key in self._approvals:
            if hmac.compare_digest(key, approval_token):
                matched = key
        return matched

    def issue_challenge(
        self,
        action: str,
        target: str,
        summary: str,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> ConfirmationChallenge:
        clean_action = (action or "").strip()
        clean_target = (target or "").strip()
        clean_summary = (summary or "").strip()[:300]
        if not clean_action:
            raise ValueError("action is required")
        if not clean_target:
            raise ValueError("target is required")
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("ttl_seconds must be a positive number") from exc
        if ttl <= 0.0 or ttl > MAX_TTL_SECONDS:
            raise ValueError(f"ttl_seconds must be between 0 and {int(MAX_TTL_SECONDS)}")

        now = time.monotonic()
        cid = secrets.token_urlsafe(32)
        challenge = ConfirmationChallenge(
            challenge_id=cid,
            action=clean_action,
            target=clean_target,
            summary=clean_summary or f"Confirm {clean_action} on {clean_target}",
            expires_at=now + ttl,
            ttl_seconds=ttl,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        with self._lock:
            self._prune_locked(now)
            if len(self._challenges) >= MAX_PENDING_ENTRIES:
                oldest = min(self._challenges, key=lambda k: self._challenges[k].challenge.expires_at)
                del self._challenges[oldest]
            self._challenges[cid] = _ChallengeRecord(challenge=challenge, approved=False)

        self._audit(
            "challenge_issued",
            action=clean_action,
            target=clean_target,
            allowed=False,
            reason="challenge_issued",
            summary=challenge.summary,
        )
        return challenge

    def get_challenge(self, challenge_id: str) -> ConfirmationChallenge | None:
        """Read-only lookup of a pending, non-expired challenge without approving or consuming it."""
        cid = (challenge_id or "").strip()
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            key = self._find_challenge_key_locked(cid)
            if key is None:
                return None
            rec = self._challenges[key]
            if rec.approved or rec.challenge.expires_at <= now:
                return None
            return rec.challenge

    def approve_challenge_details(self, challenge_id: str) -> dict[str, Any]:
        """Approve a pending challenge and return token plus bound action/target metadata."""
        cid = (challenge_id or "").strip()
        now = time.monotonic()
        with self._lock:
            key = self._find_challenge_key_locked(cid)
            if key is None:
                self._prune_locked(now)
                self._audit(
                    "challenge_approve_rejected",
                    action="unknown",
                    target="",
                    allowed=False,
                    reason="unknown_challenge",
                )
                raise ValueError("Confirmation challenge not found or already consumed.")
            rec = self._challenges[key]
            ch = rec.challenge
            if ch.expires_at <= now:
                del self._challenges[key]
                self._prune_locked(now)
                self._audit(
                    "challenge_approve_rejected",
                    action=ch.action,
                    target=ch.target,
                    allowed=False,
                    reason="challenge_expired",
                )
                raise ValueError("Confirmation challenge has expired.")
            if rec.approved:
                del self._challenges[key]
                self._audit(
                    "challenge_approve_rejected",
                    action=ch.action,
                    target=ch.target,
                    allowed=False,
                    reason="challenge_already_approved",
                )
                raise ValueError("Confirmation challenge was already approved.")

            rec.approved = True
            del self._challenges[key]
            self._prune_locked(now)

            token = secrets.token_urlsafe(32)
            remaining = max(0.01, ch.expires_at - now)
            if len(self._approvals) >= MAX_PENDING_ENTRIES:
                oldest = min(self._approvals, key=lambda k: self._approvals[k].expires_at)
                del self._approvals[oldest]
            self._approvals[token] = _ApprovalRecord(
                token=token,
                action=ch.action,
                target=ch.target,
                summary=ch.summary,
                expires_at=now + remaining,
            )

        self._audit(
            "challenge_approved",
            action=ch.action,
            target=ch.target,
            allowed=True,
            reason="user_approved_challenge",
            summary=ch.summary,
        )
        return {
            "approval_token": token,
            "action": ch.action,
            "target": ch.target,
            "expires_in": round(remaining, 2),
        }

    def approve_challenge(self, challenge_id: str) -> str:
        """Verify an unexpired, unapproved challenge and return a single-use approval_token."""
        details = self.approve_challenge_details(challenge_id)
        return str(details["approval_token"])

    def consume_approval(self, approval_token: str, action: str, target: str) -> bool:
        """Atomically verify and consume a single-use approval token bound to (action, target)."""
        tok = (approval_token or "").strip()
        clean_action = (action or "").strip()
        clean_target = (target or "").strip()
        now = time.monotonic()

        with self._lock:
            key = self._find_approval_key_locked(tok)
            if key is None:
                self._prune_locked(now)
                self._audit(
                    "approval_rejected",
                    action=clean_action or "unknown",
                    target=clean_target,
                    allowed=False,
                    reason="unknown_or_replayed_token",
                )
                return False

            rec = self._approvals[key]
            if rec.expires_at <= now:
                del self._approvals[key]
                self._prune_locked(now)
                self._audit(
                    "approval_rejected",
                    action=clean_action or rec.action,
                    target=clean_target or rec.target,
                    allowed=False,
                    reason="approval_token_expired",
                )
                return False

            action_ok = hmac.compare_digest(rec.action, clean_action)
            target_ok = hmac.compare_digest(rec.target, clean_target)
            if not (action_ok and target_ok):
                self._audit(
                    "approval_rejected",
                    action=clean_action or "unknown",
                    target=clean_target,
                    allowed=False,
                    reason="approval_scope_mismatch",
                )
                return False

            # Atomically delete on first valid consumption (anti-replay)
            del self._approvals[key]
            self._prune_locked(now)

        self._audit(
            "approval_consumed",
            action=clean_action,
            target=clean_target,
            allowed=True,
            reason="single_use_token_consumed",
            summary=rec.summary,
        )
        return True

    def deny_challenge(self, challenge_id: str) -> None:
        """Cancel and delete a pending challenge."""
        cid = (challenge_id or "").strip()
        now = time.monotonic()
        action = "unknown"
        target = ""
        found = False
        with self._lock:
            key = self._find_challenge_key_locked(cid)
            if key is not None:
                ch = self._challenges[key].challenge
                action = ch.action
                target = ch.target
                del self._challenges[key]
                found = True
            self._prune_locked(now)

        self._audit(
            "challenge_denied",
            action=action,
            target=target,
            allowed=False,
            reason="user_denied_challenge" if found else "deny_unknown_challenge",
        )


def make_scoped_approval_broker(
    base_dir: Path | None = None,
    *,
    base_broker: PermissionBroker | None = None,
) -> PermissionBroker:
    """Create a PermissionBroker with a strictly single-use approving callback."""
    consumed = False
    lock = threading.Lock()

    def _approve_once(_prompt: str) -> bool:
        nonlocal consumed
        with lock:
            if consumed:
                return False
            consumed = True
            return True

    broker = PermissionBroker(confirm=_approve_once, base_dir=base_dir)
    if base_broker is not None:
        broker.untrusted_seen = bool(getattr(base_broker, "untrusted_seen", False))
        broker.injection_detected = bool(getattr(base_broker, "injection_detected", False))
    return broker
