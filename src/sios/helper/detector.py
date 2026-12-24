"""Local struggle detection with anti-annoyance rules (Stage 5).

Privacy invariant: all observation, detection, and logging happens 100% locally.
Nothing is ever transmitted over the network or shared with Ants.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.config import load_config, update_config
from sios.paths import ensure_home, sios_home

EVENT_KINDS = (
    "app_launch_failed",
    "error_dialog",
    "command_failed",
    "repeated_action",
    "settings_wandering",
)

ERROR_DIALOG_KEYWORDS = (
    "error",
    "failed",
    "cannot open",
    "missing dll",
    "not found",
    "crash",
    "unable to start",
    "permission denied",
)


@dataclass
class StruggleEvent:
    kind: str  # one of EVENT_KINDS
    target: str  # file path, app name, command, or settings page
    detail: str = ""
    exit_code: int | None = None
    timestamp: float = field(default_factory=time.time)

    def task_key(self) -> str:
        return f"{self.kind}:{self.target.strip().lower()}"


@dataclass
class SuppressionContext:
    fullscreen: bool = False
    game_running: bool = False
    call_active: bool = False

    def blocked_reason(self) -> str | None:
        if self.game_running:
            return "suppressed:game_running"
        if self.fullscreen:
            return "suppressed:fullscreen"
        if self.call_active:
            return "suppressed:call_active"
        return None


@dataclass
class HelperSettings:
    enabled: bool = True
    cooldown_s: float = 120.0
    backoff_base_s: float = 300.0  # 5 min -> 15 min -> 45 min after "No thanks"
    backoff_factor: float = 3.0
    max_backoff_s: float = 3600.0
    muted_tasks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "HelperSettings":
        if not isinstance(data, dict):
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        obj = cls(**known)
        obj.muted_tasks = list(dict.fromkeys(str(t) for t in obj.muted_tasks))
        return obj


@dataclass
class HelperOffer:
    offer_id: str
    reason: str
    task_key: str
    target: str
    event_kind: str
    detail: str
    pill_text: str = "Need a hand?"
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HelperDecision:
    should_offer: bool
    reason: str
    offer: HelperOffer | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_offer": self.should_offer,
            "reason": self.reason,
            "offer": self.offer.to_dict() if self.offer else None,
        }


def load_helper_settings() -> HelperSettings:
    cfg = load_config()
    return HelperSettings.from_dict(cfg.get("helper"))


def save_helper_settings(settings: HelperSettings) -> HelperSettings:
    update_config(helper=settings.to_dict())
    return settings


def helper_log_path() -> Path:
    ensure_home()
    return sios_home() / "helper_log.jsonl"


def append_helper_log(entry: dict[str, Any], path: Path | None = None) -> Path:
    p = path or helper_log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": round(time.time(), 3), **entry}
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return p


class StruggleDetector:
    """Pure-local detector that turns struggle signals into calm, non-modal offers."""

    def __init__(
        self,
        settings: HelperSettings | None = None,
        *,
        log_path: Path | None = None,
        repeat_threshold: int = 3,
        failed_cmd_threshold: int = 2,
        settings_wander_threshold: int = 4,
        window_s: float = 120.0,
    ) -> None:
        self.settings = settings or HelperSettings()
        self.log_path = log_path
        self.repeat_threshold = repeat_threshold
        self.failed_cmd_threshold = failed_cmd_threshold
        self.settings_wander_threshold = settings_wander_threshold
        self.window_s = window_s

        self._events: list[StruggleEvent] = []
        self._last_offer_at: float = -1e9
        self._dismiss_streak: int = 0
        self._backoff_until: float = -1e9
        self._counter: int = 0

    def _log(self, entry: dict[str, Any]) -> None:
        try:
            append_helper_log(entry, path=self.log_path)
        except OSError:
            pass

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        self._events = [e for e in self._events if e.timestamp >= cutoff]

    def _detect_trigger(self, event: StruggleEvent) -> tuple[bool, str]:
        if event.kind == "app_launch_failed":
            return True, "app_launch_failed"

        if event.kind == "error_dialog":
            blob = f"{event.target} {event.detail}".lower()
            if any(kw in blob for kw in ERROR_DIALOG_KEYWORDS):
                return True, "error_dialog"
            return False, "dialog_not_error"

        if event.kind == "command_failed":
            recent_failed = [
                e for e in self._events
                if e.kind == "command_failed" and (e.exit_code is None or e.exit_code != 0)
            ]
            if len(recent_failed) >= self.failed_cmd_threshold:
                return True, "repeated_failed_commands"
            return False, "single_failed_command"

        if event.kind == "repeated_action":
            same = [
                e for e in self._events
                if e.kind == "repeated_action" and e.target.strip().lower() == event.target.strip().lower()
            ]
            if len(same) >= self.repeat_threshold:
                return True, "repeated_action_3x"
            return False, "below_repeat_threshold"

        if event.kind == "settings_wandering":
            pages = [e.target.strip().lower() for e in self._events if e.kind == "settings_wandering"]
            if len(pages) >= self.settings_wander_threshold and len(set(pages)) >= 3:
                return True, "settings_wandering"
            return False, "normal_settings_browsing"

        return False, "unknown_event_kind"

    def observe(
        self,
        event: StruggleEvent,
        *,
        context: SuppressionContext | None = None,
    ) -> HelperDecision:
        now = event.timestamp
        self._prune(now)
        self._events.append(event)

        if not self.settings.enabled:
            dec = HelperDecision(False, "disabled_globally")
            self._log({"action": "observe", "event": asdict(event), **dec.to_dict()})
            return dec

        ctx = context or SuppressionContext()
        blocked = ctx.blocked_reason()
        if blocked:
            dec = HelperDecision(False, blocked)
            self._log({"action": "observe", "event": asdict(event), **dec.to_dict()})
            return dec

        tkey = event.task_key()
        if tkey in self.settings.muted_tasks:
            dec = HelperDecision(False, "muted_for_task")
            self._log({"action": "observe", "event": asdict(event), **dec.to_dict()})
            return dec

        triggered, trigger_reason = self._detect_trigger(event)
        if not triggered:
            return HelperDecision(False, trigger_reason)

        if now < self._backoff_until:
            dec = HelperDecision(False, "backoff_active")
            self._log({"action": "observe", "event": asdict(event), **dec.to_dict()})
            return dec

        if (now - self._last_offer_at) < self.settings.cooldown_s:
            dec = HelperDecision(False, "cooldown_active")
            self._log({"action": "observe", "event": asdict(event), **dec.to_dict()})
            return dec

        self._counter += 1
        self._last_offer_at = now
        offer = HelperOffer(
            offer_id=f"help-{self._counter}",
            reason=trigger_reason,
            task_key=tkey,
            target=event.target,
            event_kind=event.kind,
            detail=event.detail,
            created_at=now,
        )
        dec = HelperDecision(True, trigger_reason, offer=offer)
        self._log({"action": "offer", "event": asdict(event), **dec.to_dict()})
        return dec

    def record_no_thanks(self, offer: HelperOffer, *, now: float | None = None, mute_task: bool = False) -> float:
        """Apply exponential back-off after 'No thanks' and optionally mute this task."""
        ts = now if now is not None else time.time()
        self._dismiss_streak += 1
        wait = min(
            self.settings.max_backoff_s,
            self.settings.backoff_base_s * (self.settings.backoff_factor ** (self._dismiss_streak - 1)),
        )
        self._backoff_until = ts + wait
        if mute_task and offer.task_key not in self.settings.muted_tasks:
            self.settings.muted_tasks.append(offer.task_key)
        self._log({
            "action": "no_thanks",
            "offer_id": offer.offer_id,
            "task_key": offer.task_key,
            "mute_task": mute_task,
            "backoff_s": wait,
            "dismiss_streak": self._dismiss_streak,
        })
        return wait

    def record_yes(self, offer: HelperOffer) -> None:
        self._dismiss_streak = 0
        self._backoff_until = -1e9
        self._log({
            "action": "yes",
            "offer_id": offer.offer_id,
            "task_key": offer.task_key,
        })

    def mute_task(self, task_key: str) -> None:
        if task_key not in self.settings.muted_tasks:
            self.settings.muted_tasks.append(task_key)
        self._log({"action": "mute_task", "task_key": task_key})

    def set_enabled(self, enabled: bool) -> None:
        self.settings.enabled = bool(enabled)
        self._log({"action": "set_enabled", "enabled": self.settings.enabled})
