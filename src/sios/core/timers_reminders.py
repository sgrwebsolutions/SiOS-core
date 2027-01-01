"""Real persistent timers and reminders for SiOS (Upgrade 80, ADR 0156).

Replaces the old 5-minute-clamped Focus Shield timer hijack and passive note-only
reminders with real, persistent timers (seconds/minutes/hours) and timed reminders
(relative or clock time) stored atomically in SIOS_HOME/timers_reminders.json (0o600).

Native GTK4 Breath UI polls check_due_items() every second to fire visible alerts
(and voice announcements when voice is enabled), even across restarts.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_json
from sios.paths import sios_home
from sios.ui.home_scope import HOME_LOCK

STORE_FILENAME = "timers_reminders.json"
MIN_TIMER_SECONDS = 1
MAX_TIMER_SECONDS = 24 * 3600  # 24 hours
MAX_STORED_ITEMS = 120


def _resolve_root(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir).resolve() if base_dir is not None else sios_home()


def _store_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_root(base_dir) / STORE_FILENAME


def _load_items(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    path = _store_path(base_dir)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [it for it in raw if isinstance(it, dict)]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _save_items(items: list[dict[str, Any]], base_dir: Path | str | None = None) -> None:
    path = _store_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_json(path, items[-MAX_STORED_ITEMS:])
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def format_duration_human(seconds: int | float) -> str:
    """Format a duration in seconds into plain English (e.g. '2 minutes 30 seconds')."""
    total = max(0, int(round(float(seconds))))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} hour" + ("" if hours == 1 else "s"))
    if mins:
        parts.append(f"{mins} minute" + ("" if mins == 1 else "s"))
    if secs or not parts:
        parts.append(f"{secs} second" + ("" if secs == 1 else "s"))
    return " ".join(parts)


def format_clock_time(epoch_ts: float) -> str:
    """Format an epoch timestamp as a friendly local clock time (e.g. '3:30 PM')."""
    dt = datetime.fromtimestamp(float(epoch_ts))
    hour = dt.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{dt.strftime('%M %p')}"


def create_timer(
    duration_seconds: int,
    *,
    label: str = "Timer",
    base_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Create and persist a real countdown timer."""
    import uuid

    dur = int(duration_seconds)
    if dur < MIN_TIMER_SECONDS or dur > MAX_TIMER_SECONDS:
        return {
            "ok": False,
            "error": "invalid_duration",
            "message": "Timers can be set from 1 second up to 24 hours.",
        }
    ts = time.time() if now is None else float(now)
    clean_label = (label or "Timer").strip()[:80] or "Timer"
    item = {
        "id": f"tmr-{uuid.uuid4().hex[:8]}",
        "kind": "timer",
        "label": clean_label,
        "duration_seconds": dur,
        "created_at": ts,
        "fire_at": ts + dur,
        "status": "active",
        "fired_at": None,
    }
    with HOME_LOCK:
        items = _load_items(base_dir)
        items.append(item)
        _save_items(items, base_dir)
    dur_txt = format_duration_human(dur)
    label_part = f" for {clean_label}" if clean_label.lower() != "timer" else ""
    return {
        "ok": True,
        "item": item,
        "message": f"Timer set for {dur_txt}{label_part} (goes off at {format_clock_time(item['fire_at'])}).",
    }


def create_reminder(
    text: str,
    fire_at: float,
    *,
    base_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Create and persist a timed reminder."""
    import uuid

    clean_text = (text or "").strip().strip("'\"")[:160]
    if not clean_text:
        return {"ok": False, "error": "empty_reminder", "message": "Tell me what you'd like to be reminded about."}
    ts = time.time() if now is None else float(now)
    target_ts = float(fire_at)
    if target_ts <= ts:
        target_ts = ts + 1.0
    item = {
        "id": f"rem-{uuid.uuid4().hex[:8]}",
        "kind": "reminder",
        "label": clean_text,
        "duration_seconds": max(1, int(round(target_ts - ts))),
        "created_at": ts,
        "fire_at": target_ts,
        "status": "active",
        "fired_at": None,
    }
    with HOME_LOCK:
        items = _load_items(base_dir)
        items.append(item)
        _save_items(items, base_dir)
    return {
        "ok": True,
        "item": item,
        "message": f'Reminder set for {format_clock_time(target_ts)}: "{clean_text}".',
    }


def list_timers_and_reminders(
    *,
    kind: str | None = None,
    include_fired: bool = False,
    base_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """List active (and optionally fired) timers and reminders with remaining time."""
    ts = time.time() if now is None else float(now)
    with HOME_LOCK:
        items = _load_items(base_dir)
    out: list[dict[str, Any]] = []
    for it in items:
        st = str(it.get("status") or "active")
        if st == "cancelled":
            continue
        if st == "fired" and not include_fired:
            continue
        if kind and it.get("kind") != kind:
            continue
        rem_s = max(0, int(round(float(it.get("fire_at", ts)) - ts)))
        entry = dict(it)
        entry["remaining_seconds"] = rem_s
        entry["remaining_human"] = format_duration_human(rem_s)
        entry["fire_time_human"] = format_clock_time(float(it.get("fire_at", ts)))
        out.append(entry)
    out.sort(key=lambda x: float(x.get("fire_at", 0.0)))
    return {"ok": True, "items": out, "count": len(out)}


def cancel_timer_or_reminder(
    *,
    query: str = "",
    item_id: str = "",
    kind: str = "",
    cancel_all: bool = False,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Cancel one or more active timers/reminders by id, label match, kind, or most recent."""
    q = (query or "").strip().lower()
    target_id = (item_id or "").strip()
    target_kind = (kind or "").strip().lower()
    cancelled: list[dict[str, Any]] = []

    with HOME_LOCK:
        items = _load_items(base_dir)
        active = [it for it in items if it.get("status") == "active" and (not target_kind or it.get("kind") == target_kind)]
        if not active:
            noun = f"{target_kind}s" if target_kind else "timers or reminders"
            return {"ok": False, "cancelled": [], "message": f"You don't have any active {noun} right now."}

        if cancel_all:
            for it in active:
                it["status"] = "cancelled"
                cancelled.append(dict(it))
        elif target_id:
            for it in active:
                if str(it.get("id")) == target_id:
                    it["status"] = "cancelled"
                    cancelled.append(dict(it))
                    break
        elif q:
            for it in active:
                if q in str(it.get("label") or "").lower():
                    it["status"] = "cancelled"
                    cancelled.append(dict(it))
                    break
            if not cancelled:
                noun = target_kind or "timer or reminder"
                return {"ok": False, "cancelled": [], "message": f"I couldn't find an active {noun} matching '{query}'."}
        else:
            # Cancel the next one due (or most recently created if single)
            chosen = active[-1]
            chosen["status"] = "cancelled"
            cancelled.append(dict(chosen))

        if cancelled:
            _save_items(items, base_dir)

    if len(cancelled) == 1:
        it = cancelled[0]
        kind_lbl = "Timer" if it.get("kind") == "timer" else "Reminder"
        lbl = str(it.get("label") or kind_lbl)
        if it.get("kind") == "timer" and lbl.lower() == "timer":
            msg = f"Cancelled your {format_duration_human(int(it.get('duration_seconds', 0)))} timer."
        else:
            msg = f'Cancelled {kind_lbl.lower()}: "{lbl}".'
    else:
        noun = f"{target_kind}s" if target_kind else "timers and reminders"
        msg = f"Cancelled {len(cancelled)} active {noun}."
    return {"ok": True, "cancelled": cancelled, "count": len(cancelled), "message": msg}


def check_due_items(
    *,
    base_dir: Path | str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Atomically transition due active timers/reminders to 'fired' and return them."""
    ts = time.time() if now is None else float(now)
    due: list[dict[str, Any]] = []
    with HOME_LOCK:
        items = _load_items(base_dir)
        changed = False
        for it in items:
            if it.get("status") == "active" and float(it.get("fire_at", ts + 1.0)) <= ts:
                it["status"] = "fired"
                it["fired_at"] = ts
                due.append(dict(it))
                changed = True
        if changed:
            _save_items(items, base_dir)
    return due


_DURATION_TOKEN_RE = re.compile(
    r"(\d{1,4})\s*(hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)\b",
    re.IGNORECASE,
)


def _parse_duration_seconds(fragment: str) -> int | None:
    total = 0
    matched = False
    for m in _DURATION_TOKEN_RE.finditer(fragment or ""):
        val = int(m.group(1))
        unit = m.group(2).lower()
        matched = True
        if unit.startswith("h"):
            total += val * 3600
        elif unit.startswith("m"):
            total += val * 60
        else:
            total += val
    return total if matched else None


def _parse_clock_time_epoch(fragment: str, *, now: float | None = None) -> float | None:
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", fragment or "", re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or "0")
    ampm = (m.group(3) or "").lower()
    if minute > 59:
        return None
    if ampm:
        if hour < 1 or hour > 12:
            return None
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
    else:
        if hour > 23:
            return None
        if m.group(2) is None and hour <= 12:
            # Bare "at 5" without minutes/am/pm -> pick next matching occurrence
            pass

    ref = datetime.fromtimestamp(time.time() if now is None else float(now))
    candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= ref:
        candidate = candidate + timedelta(days=1)
    return candidate.timestamp()


def parse_timer_or_reminder_request(
    text: str,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Deterministically parse timer and reminder chat requests without hijacking unrelated chat."""
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"\s+", " ", raw.lower()).strip()

    # Never hijack memory/continuity questions like "remind me what I was doing"
    if re.search(
        r"^remind\s+me\s+(?:what|where|how|why|who|when|which|about\s+what)\b",
        low,
    ):
        return None

    # Cancel timer / reminder
    m_cancel = re.match(
        r"^(?:please\s+)?(?:cancel|stop|delete|clear|remove)\s+(?:(all)\s+)?(?:my\s+|the\s+)?(?:(.+?)\s+)?(timers?|reminders?)(?:\s+(?:for|called|named)\s+(.+))?[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_cancel:
        cancel_all = bool(m_cancel.group(1)) or m_cancel.group(3).lower().endswith("s") and not m_cancel.group(2) and not m_cancel.group(4)
        kind = "timer" if m_cancel.group(3).lower().startswith("timer") else "reminder"
        query = (m_cancel.group(4) or m_cancel.group(2) or "").strip()
        if query.lower() in {"active", "current", "running", "my", "the", "a", "last"}:
            query = ""
        return {"action": "cancel", "kind": kind, "query": query, "cancel_all": cancel_all}

    # List timers / reminders
    if re.search(
        r"^(?:please\s+)?(?:show|list|check|what(?:\s+are|'s))\s+(?:my\s+|the\s+|active\s+|running\s+)?timers?(?:\s+are\s+running)?\??$"
        r"|^what\s+timers?\s+(?:do\s+i\s+have|are\s+running)\??$"
        r"|^(?:my\s+)?active\s+timers?\??$",
        low,
    ):
        return {"action": "list", "kind": "timer"}

    if re.search(
        r"^(?:please\s+)?(?:show|list|check|what(?:\s+are|'s))\s+(?:my\s+|the\s+|active\s+|upcoming\s+)?reminders?\??$"
        r"|^what\s+reminders?\s+do\s+i\s+have\??$",
        low,
    ):
        return {"action": "list", "kind": "reminder"}

    # Start / set a timer
    # Patterns: "set a timer for 30 seconds", "set a 2 minute timer for pasta", "timer 5m", "start a timer for 1 hour 30 minutes"
    m_tmr1 = re.match(
        r"^(?:please\s+)?(?:(?:set|start|create|add)\s+(?:a\s+)?timer(?:\s+for)?|timer(?:\s+for)?)\s+(.+?)[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_tmr1:
        rest = m_tmr1.group(1).strip()
        dur = _parse_duration_seconds(rest)
        if dur is not None:
            # Extract optional label after "for <label>" or remaining words after stripping duration tokens
            cleaned_label = _DURATION_TOKEN_RE.sub("", rest)
            cleaned_label = re.sub(r"\b(?:and|for|called|named|to)\b", " ", cleaned_label, flags=re.IGNORECASE)
            cleaned_label = re.sub(r"\s+", " ", cleaned_label).strip(" ,.-:")
            return {"action": "timer_create", "duration_seconds": dur, "label": cleaned_label or "Timer"}

    m_tmr2 = re.match(
        r"^(?:please\s+)?(?:(?:set|start|create)\s+)?(?:a\s+)?(\d{1,4}\s*(?:hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?:\s+(?:and\s+)?\d{1,4}\s*(?:minutes?|mins?|min|m|seconds?|secs?|sec|s))?)\s+timer(?:\s+(?:for|called|named)\s+(.+?))?[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_tmr2:
        dur = _parse_duration_seconds(m_tmr2.group(1))
        if dur is not None:
            lbl = (m_tmr2.group(2) or "").strip() or "Timer"
            return {"action": "timer_create", "duration_seconds": dur, "label": lbl}

    # Reminders
    # 1. "remind me in <duration> to <task>"
    m_rem_in_first = re.match(
        r"^(?:please\s+)?(?:remind\s+me|set\s+a\s+reminder)\s+in\s+(.+?)\s+to\s+(.+?)[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_rem_in_first:
        dur = _parse_duration_seconds(m_rem_in_first.group(1))
        task = m_rem_in_first.group(2).strip()
        if dur is not None and task:
            ts = time.time() if now is None else float(now)
            return {"action": "reminder_create", "text": task, "fire_at": ts + dur}

    # 2. "remind me at <time> to <task>"
    m_rem_at_first = re.match(
        r"^(?:please\s+)?(?:remind\s+me|set\s+a\s+reminder)\s+at\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s+to\s+(.+?)[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_rem_at_first:
        fire_at = _parse_clock_time_epoch(m_rem_at_first.group(1), now=now)
        task = m_rem_at_first.group(2).strip()
        if fire_at is not None and task:
            return {"action": "reminder_create", "text": task, "fire_at": fire_at}

    # 3. "remind me to <task> in <duration>"
    m_rem_in_last = re.match(
        r"^(?:please\s+)?(?:remind\s+me\s+to|set\s+a\s+reminder\s+to|add\s+a\s+reminder\s+to)\s+(.+?)\s+in\s+(\d{1,4}\s*(?:hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?:\s+(?:and\s+)?\d{1,4}\s*(?:minutes?|mins?|min|m|seconds?|secs?|sec|s))?)[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_rem_in_last:
        task = m_rem_in_last.group(1).strip()
        dur = _parse_duration_seconds(m_rem_in_last.group(2))
        if dur is not None and task:
            ts = time.time() if now is None else float(now)
            return {"action": "reminder_create", "text": task, "fire_at": ts + dur}

    # 4. "remind me to <task> at <time>"
    m_rem_at_last = re.match(
        r"^(?:please\s+)?(?:remind\s+me\s+to|set\s+a\s+reminder\s+to|add\s+a\s+reminder\s+to)\s+(.+?)\s+at\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_rem_at_last:
        task = m_rem_at_last.group(1).strip()
        fire_at = _parse_clock_time_epoch(m_rem_at_last.group(2), now=now)
        if fire_at is not None and task:
            return {"action": "reminder_create", "text": task, "fire_at": fire_at}

    # 5. Untimed reminder: "remind me to <task>"
    m_rem_untimed = re.match(
        r"^(?:please\s+)?(?:remind\s+me\s+to|set\s+a\s+reminder\s+to|add\s+a\s+reminder\s+to)\s+(.+?)[.!?]*$",
        raw,
        re.IGNORECASE,
    )
    if m_rem_untimed:
        task = m_rem_untimed.group(1).strip().strip("'\"")
        if task:
            return {"action": "reminder_untimed", "text": task}

    return None
