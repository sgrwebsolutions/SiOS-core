"""Local struggle detection with anti-annoyance rules and per-user learning.

Privacy invariant: all observation, detection, learning, and logging happen
100% locally. Nothing is ever transmitted over the network or shared with Ants.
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
    "failed_click",
    "failed_search",
    "menu_hunting",
    "dialog_loop",
    "idle_stuck",
    "undo_loop",
    "help_query_in_search",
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
    "could not connect",
    "pairing failed",
)


@dataclass
class StruggleEvent:
    kind: str  # one of EVENT_KINDS
    target: str  # file path, app name, command, search query, dialog or settings page
    detail: str = ""
    exit_code: int | None = None
    timestamp: float = field(default_factory=time.time)
    idle_s: float = 0.0

    def task_key(self) -> str:
        return f"{self.kind}:{self.target.strip().lower()}"


@dataclass
class SuppressionContext:
    fullscreen: bool = False
    game_running: bool = False
    call_active: bool = False
    typing_active: bool = False
    dnd_enabled: bool = False
    quiet_hours: bool = False
    privacy_mode: bool = False
    family_private_boundary: bool = False

    def blocked_reason(self) -> str | None:
        if self.game_running:
            return "suppressed:game_running"
        if self.fullscreen:
            return "suppressed:fullscreen"
        if self.call_active:
            return "suppressed:call_active"
        if self.typing_active:
            return "suppressed:typing_active"
        if self.dnd_enabled:
            return "suppressed:dnd_enabled"
        if self.quiet_hours:
            return "suppressed:quiet_hours"
        if self.privacy_mode:
            return "suppressed:privacy_mode"
        if self.family_private_boundary:
            return "suppressed:family_private_boundary"
        return None


@dataclass
class HelperSettings:
    enabled: bool = True
    cooldown_s: float = 120.0
    backoff_base_s: float = 300.0  # 5 min -> 15 min -> 45 min after "No thanks"
    backoff_factor: float = 3.0
    max_backoff_s: float = 3600.0
    muted_tasks: list[str] = field(default_factory=list)
    # Tunable heuristic thresholds
    repeat_threshold: int = 3
    failed_cmd_threshold: int = 2
    settings_wander_threshold: int = 4
    failed_click_threshold: int = 3
    failed_search_threshold: int = 2
    menu_hunt_threshold: int = 4
    dialog_loop_threshold: int = 2
    undo_loop_threshold: int = 4
    idle_stuck_s: float = 45.0
    # Strictly opt-in OCR fallback (off by default)
    ocr_fallback_enabled: bool = False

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
class UserHelperProfile:
    """Local-only per-user learning profile for struggle detection thresholds."""

    accepted_by_kind: dict[str, int] = field(default_factory=dict)
    declined_by_kind: dict[str, int] = field(default_factory=dict)
    threshold_boost_by_kind: dict[str, int] = field(default_factory=dict)

    def record_accept(self, kind: str) -> None:
        self.accepted_by_kind[kind] = self.accepted_by_kind.get(kind, 0) + 1
        cur = self.threshold_boost_by_kind.get(kind, 0)
        if cur > 0:
            self.threshold_boost_by_kind[kind] = cur - 1

    def record_decline(self, kind: str) -> None:
        self.declined_by_kind[kind] = self.declined_by_kind.get(kind, 0) + 1
        cur = self.threshold_boost_by_kind.get(kind, 0)
        self.threshold_boost_by_kind[kind] = min(3, cur + 1)

    def effective_threshold(self, kind: str, base: int) -> int:
        return max(1, int(base) + int(self.threshold_boost_by_kind.get(kind, 0)))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "UserHelperProfile":
        if not isinstance(data, dict):
            return cls()
        return cls(
            accepted_by_kind=dict(data.get("accepted_by_kind", {})),
            declined_by_kind=dict(data.get("declined_by_kind", {})),
            threshold_boost_by_kind=dict(data.get("threshold_boost_by_kind", {})),
        )


def helper_profile_path() -> Path:
    ensure_home()
    return sios_home() / "helper_profile.json"


def load_helper_profile(path: Path | None = None) -> UserHelperProfile:
    p = path or helper_profile_path()
    if not p.is_file():
        return UserHelperProfile()
    try:
        return UserHelperProfile.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return UserHelperProfile()


def save_helper_profile(profile: UserHelperProfile, path: Path | None = None) -> Path:
    p = path or helper_profile_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(profile.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    return p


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
        profile: UserHelperProfile | None = None,
        profile_path: Path | None = None,
        repeat_threshold: int | None = None,
        failed_cmd_threshold: int | None = None,
        settings_wander_threshold: int | None = None,
        window_s: float = 120.0,
    ) -> None:
        self.settings = settings or HelperSettings()
        self.log_path = log_path
        self.profile = profile if profile is not None else UserHelperProfile()
        self.profile_path = profile_path
        self.repeat_threshold = repeat_threshold if repeat_threshold is not None else self.settings.repeat_threshold
        self.failed_cmd_threshold = failed_cmd_threshold if failed_cmd_threshold is not None else self.settings.failed_cmd_threshold
        self.settings_wander_threshold = (
            settings_wander_threshold if settings_wander_threshold is not None else self.settings.settings_wander_threshold
        )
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

    def _save_profile(self) -> None:
        if self.profile_path is not None:
            try:
                save_helper_profile(self.profile, path=self.profile_path)
            except OSError:
                pass

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        self._events = [e for e in self._events if e.timestamp >= cutoff]

    def recent_events(self) -> list[StruggleEvent]:
        return list(self._events)

    def _detect_trigger(self, event: StruggleEvent) -> tuple[bool, str]:
        if event.kind == "app_launch_failed":
            return True, "app_launch_failed"

        if event.kind == "help_query_in_search":
            return True, "help_query_in_search"

        if event.kind == "error_dialog":
            blob = f"{event.target} {event.detail}".lower()
            if any(kw in blob for kw in ERROR_DIALOG_KEYWORDS):
                return True, "error_dialog"
            return False, "dialog_not_error"

        if event.kind == "command_failed":
            thresh = self.profile.effective_threshold("command_failed", self.failed_cmd_threshold)
            recent_failed = [
                e for e in self._events
                if e.kind == "command_failed" and (e.exit_code is None or e.exit_code != 0)
            ]
            if len(recent_failed) >= thresh:
                return True, "repeated_failed_commands"
            return False, "single_failed_command"

        if event.kind == "repeated_action":
            thresh = self.profile.effective_threshold("repeated_action", self.repeat_threshold)
            same = [
                e for e in self._events
                if e.kind == "repeated_action" and e.target.strip().lower() == event.target.strip().lower()
            ]
            if len(same) >= thresh:
                return True, "repeated_action_3x"
            return False, "below_repeat_threshold"

        if event.kind == "failed_click":
            thresh = self.profile.effective_threshold("failed_click", self.settings.failed_click_threshold)
            same = [
                e for e in self._events
                if e.kind == "failed_click" and e.target.strip().lower() == event.target.strip().lower()
            ]
            if len(same) >= thresh:
                return True, "repeated_failed_click"
            return False, "below_failed_click_threshold"

        if event.kind == "failed_search":
            thresh = self.profile.effective_threshold("failed_search", self.settings.failed_search_threshold)
            searches = [e for e in self._events if e.kind == "failed_search"]
            if len(searches) >= thresh:
                return True, "repeated_failed_search"
            return False, "single_failed_search"

        if event.kind == "settings_wandering":
            thresh = self.profile.effective_threshold("settings_wandering", self.settings_wander_threshold)
            pages = [e.target.strip().lower() for e in self._events if e.kind == "settings_wandering"]
            if len(pages) >= thresh and len(set(pages)) >= 3:
                return True, "settings_wandering"
            return False, "normal_settings_browsing"

        if event.kind == "menu_hunting":
            thresh = self.profile.effective_threshold("menu_hunting", self.settings.menu_hunt_threshold)
            menus = [e.target.strip().lower() for e in self._events if e.kind == "menu_hunting"]
            if len(menus) >= thresh and len(set(menus)) >= 3:
                return True, "menu_hunting"
            return False, "normal_menu_browsing"

        if event.kind == "dialog_loop":
            thresh = self.profile.effective_threshold("dialog_loop", self.settings.dialog_loop_threshold)
            same = [
                e for e in self._events
                if e.kind == "dialog_loop" and e.target.strip().lower() == event.target.strip().lower()
            ]
            if len(same) >= thresh:
                return True, "dialog_open_close_loop"
            return False, "single_dialog_visit"

        if event.kind == "undo_loop":
            thresh = self.profile.effective_threshold("undo_loop", self.settings.undo_loop_threshold)
            cutoff = event.timestamp - 30.0
            undos = [e for e in self._events if e.kind == "undo_loop" and e.timestamp >= cutoff]
            if len(undos) >= thresh:
                return True, "undo_loop"
            return False, "normal_undo"

        if event.kind == "idle_stuck":
            boost_s = self.profile.threshold_boost_by_kind.get("idle_stuck", 0) * 20.0
            required_idle = self.settings.idle_stuck_s + boost_s
            # Only trigger idle_stuck if the user had a prior friction signal or dialog open
            t_low = event.target.strip().lower()
            prior_friction = any(
                (
                    e.kind in ("error_dialog", "app_launch_failed")
                    or (e.kind in ("failed_click", "dialog_loop") and e.target.strip().lower() == t_low)
                )
                for e in self._events[:-1]
            )
            if event.idle_s >= required_idle and (prior_friction or "dialog" in event.detail.lower() or "stuck" in event.detail.lower()):
                return True, "idle_stuck_on_dialog"
            return False, "normal_idle"

        return False, "unknown_event_kind"

    def observe(
        self,
        event: StruggleEvent,
        *,
        context: SuppressionContext | None = None,
    ) -> HelperDecision:
        from sios.security.guard import is_secret_path

        if event.target and is_secret_path(event.target)[0]:
            return HelperDecision(False, "suppressed:secret_path")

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
        """Apply exponential back-off + per-user learning after 'No thanks' and optionally mute this task."""
        ts = now if now is not None else time.time()
        self._dismiss_streak += 1
        self.profile.record_decline(offer.event_kind)
        self._save_profile()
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
        self.profile.record_accept(offer.event_kind)
        self._save_profile()
        self._log({
            "action": "yes",
            "offer_id": offer.offer_id,
            "task_key": offer.task_key,
        })

    def snooze(self, duration_s: float = 1800.0, *, now: float | None = None) -> float:
        """Pause helper offers for duration_s seconds without muting any specific task."""
        ts = now if now is not None else time.time()
        wait = max(60.0, min(float(duration_s), self.settings.max_backoff_s))
        self._backoff_until = max(self._backoff_until, ts + wait)
        self._log({"action": "snooze", "duration_s": wait})
        return wait

    def mute_task(self, task_key: str) -> None:
        if task_key not in self.settings.muted_tasks:
            self.settings.muted_tasks.append(task_key)

    def set_enabled(self, enabled: bool) -> None:
        self.settings.enabled = bool(enabled)
        self._log({"action": "set_enabled", "enabled": self.settings.enabled})
