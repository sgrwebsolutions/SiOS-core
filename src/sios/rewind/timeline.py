"""Unified human timeline and EN/FR/RU natural-language time/scope parser.

Merges Rewind snapshots with `sios.journal` entries (agent actions, installs,
settings, quick settings, Wine prefixes, games, updates, self-improvement) into
one human-readable timeline.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sios import journal as sios_journal
from sios.rewind.store import RewindStore, SnapshotMeta


@dataclass
class TimelineEvent:
    id: str
    epoch: float
    time_local: str  # HH:MM or YYYY-MM-DD HH:MM
    iso_time: str
    kind: str  # "snapshot" | "journal"
    category: str  # "snapshot" | "install" | "settings" | "file" | "game" | "update" | "action" | "rewind"
    summary: str
    snapshot_id: str = ""
    journal_id: str = ""
    undoable: bool = False
    undone: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedRewindRequest:
    raw_text: str
    scope: str = "whole_system"  # whole_system, home, folder, file, settings, app, sios_actions
    scope_target: str = ""  # path or app name
    target_epoch: float | None = None
    event_query: str = ""  # e.g. "installed GIMP" for "before I installed GIMP"
    before_event: bool = False
    keep_newer_files: bool = True
    undo_rewind: bool = False
    lang: str = "en"
    human_when: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _classify_journal_action(action: str, desc: str) -> str:
    low = f"{action} {desc}".lower()
    if "rewind" in low:
        return "rewind"
    if any(k in low for k in ("apt", "install", "package", "flatpak", "steam", "wine", "proton")):
        return "install"
    if any(k in low for k in ("display", "scale", "quick_setting", "wifi", "bluetooth", "audio", "brightness", "keyboard", "browser", "setting", "config")):
        return "settings"
    if any(k in low for k in ("update", "tuf", "ants", "self_improve")):
        return "update"
    if any(k in low for k in ("game", "cyberpunk", "witcher", "stardew")):
        return "game"
    if any(k in low for k in ("file", "folder", "move", "delete", "trash", "rename", "copy")):
        return "file"
    return "action"


def _parse_iso_epoch(ts: str) -> float:
    if not ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _fmt_local_time(epoch: float, now: datetime | None = None) -> str:
    cur = now or datetime.now().astimezone()
    dt = datetime.fromtimestamp(epoch, tz=cur.tzinfo)
    if dt.date() == cur.date():
        return dt.strftime("%H:%M")
    if dt.date() == (cur - timedelta(days=1)).date():
        return f"yesterday {dt.strftime('%H:%M')}"
    return dt.strftime("%Y-%m-%d %H:%M")


def build_timeline(
    store: RewindStore,
    *,
    journal_entries: list[dict[str, Any]] | None = None,
    limit: int = 100,
    scope_filter: str | None = None,
    now: datetime | None = None,
) -> list[TimelineEvent]:
    """Merge snapshots and journal entries into one chronological human timeline (newest first)."""
    events: list[TimelineEvent] = []
    snaps = store.load_index()
    for s in snaps:
        events.append(
            TimelineEvent(
                id=f"snap:{s.id}",
                epoch=s.epoch,
                time_local=_fmt_local_time(s.epoch, now),
                iso_time=s.timestamp,
                kind="snapshot",
                category="snapshot",
                summary=s.label or f"{s.trigger} snapshot",
                snapshot_id=s.id,
                undoable=True,
                details={
                    "trigger": s.trigger,
                    "backend": s.backend,
                    "file_count": s.file_count,
                    "bytes_added": s.bytes_added,
                    "pinned": s.pinned,
                },
            )
        )

    j_list = journal_entries if journal_entries is not None else sios_journal.read_entries()
    for entry in j_list:
        ep = _parse_iso_epoch(str(entry.get("time") or ""))
        action = str(entry.get("action") or "action")
        desc = str(entry.get("description") or action)
        cat = _classify_journal_action(action, desc)
        events.append(
            TimelineEvent(
                id=f"journal:{entry.get('id', '')}",
                epoch=ep,
                time_local=_fmt_local_time(ep, now),
                iso_time=str(entry.get("time") or ""),
                kind="journal",
                category=cat,
                summary=desc,
                journal_id=str(entry.get("id") or ""),
                undoable=entry.get("undo") is not None and not bool(entry.get("undone")),
                undone=bool(entry.get("undone")),
                details={
                    "action": action,
                    "request": entry.get("request", ""),
                },
            )
        )

    if scope_filter and scope_filter not in ("all", "whole_system", "home"):
        cat_map = {
            "settings": {"settings", "snapshot"},
            "app": {"install", "game", "snapshot"},
            "apps": {"install", "game", "snapshot"},
            "file": {"file", "snapshot"},
            "files": {"file", "snapshot"},
            "sios_actions": {"action", "install", "settings", "update", "game", "file"},
        }
        allowed = cat_map.get(scope_filter, {scope_filter, "snapshot"})
        events = [e for e in events if e.category in allowed]

    events.sort(key=lambda e: e.epoch, reverse=True)
    return events[:limit] if limit > 0 else events


_WEEKDAYS: dict[str, int] = {
    # EN
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
    # FR
    "lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3, "vendredi": 4, "samedi": 5, "dimanche": 6,
    # RU
    "понедельник": 0, "вторник": 1, "среду": 2, "среда": 2, "четверг": 3, "пятницу": 4, "пятница": 4, "субботу": 5, "суббота": 5, "воскресенье": 6,
}


def _detect_lang(text: str) -> str:
    if re.search(r"[а-яА-ЯёЁ]", text):
        return "ru"
    low = text.lower()
    if any(w in low for w in ("hier", "aujourd", "matin", "remets", "annule", "paramètres", "dossier", "fichier", "semaine", "avant d'", "avant de", "il y a")):
        return "fr"
    return "en"


def _extract_clock_time(low: str) -> tuple[int, int] | None:
    # 3pm, 3:30pm, 11 am
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", low)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2) or 0)
        ap = m.group(3)
        if ap == "pm" and hh < 12:
            hh += 12
        elif ap == "am" and hh == 12:
            hh = 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    # French 15h / 15h30
    m = re.search(r"\b(\d{1,2})\s*h(?:(\d{2}))?\b", low)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2) or 0)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    # 24h HH:MM (EN/FR/RU)
    m = re.search(r"\b(\d{1,2}):(\d{2})\b", low)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    # Russian "в 3 часа" / "в 15 часов"
    m = re.search(r"\bв\s+(\d{1,2})\s*(?:час|часа|часов)\b", low)
    if m:
        hh = int(m.group(1))
        if 0 <= hh <= 23:
            return hh, 0
    return None


def parse_rewind_request(text: str, *, now: datetime | None = None) -> ParsedRewindRequest:
    """Parse natural-language EN/FR/RU rewind request into scope + target time/event."""
    cur = now or datetime.now().astimezone()
    raw = text.strip()
    low = raw.lower()
    lang = _detect_lang(raw)
    req = ParsedRewindRequest(raw_text=raw, lang=lang)

    # Check "undo the rewind" / "rewind the rewind"
    if any(p in low for p in (
        "undo the rewind", "undo that rewind", "undo last rewind", "rewind the rewind",
        "annule le retour", "annuler le retour", "annule ce rewind",
        "отмени откат", "отменить откат", "верни обратно после отката",
    )):
        req.undo_rewind = True
        req.human_when = "last rewind"
        return req

    # Discard newer files explicitly?
    if any(p in low for p in ("exact state", "discard newer", "delete newer", "wipe newer", "sans garder les nouveaux", "удалить новые")):
        req.keep_newer_files = False

    # Scope detection
    if any(p in low for p in (
        "everything sios did", "what sios did", "all sios actions",
        "tout ce que sios a fait", "ce que sios a fait",
        "всё что sios сделал", "все что sios сделал", "что сделал sios",
    )):
        req.scope = "sios_actions"
    elif any(p in low for p in (
        "just my settings", "only my settings", "rewind settings", "my settings",
        "mes paramètres", "seulement les paramètres", "juste mes paramètres",
        "только настройки", "мои настройки", "настройки назад",
    )):
        req.scope = "settings"
    elif any(p in low for p in ("just this folder", "only this folder", "this folder", "ce dossier", "эту папку", "папку ")) or re.search(r"\bfolder\s+([/~\w.\-]+)", raw, re.I):
        req.scope = "folder"
        m = re.search(r"""(?:folder|dossier|папку)\s+["']?([/~\w.\-]+)["']?""", raw, re.I)
        if m:
            req.scope_target = m.group(1)
    elif any(p in low for p in (
        "bring back the file", "restore the file", "deleted file", "single file", "file i deleted",
        "récupère le fichier", "restaure le fichier", "fichier supprimé", "fichier que j'ai supprimé",
        "верни файл", "восстанови файл", "удалённый файл", "удаленный файл", "файл который я удалил",
    )):
        req.scope = "file"
        m = re.search(r"""(?:file|fichier|файл)\s+["']?([/~\w.\-]+)["']?""", raw, re.I)
        if m and m.group(1).lower() not in ("i", "that", "que", "который", "the", "a", "my", "mon"):
            req.scope_target = m.group(1)
    elif any(p in low for p in (
        "just this app", "only this app", "rewind app", "just the app",
        "cette application", "juste l'application", "seulement l'app",
        "только приложение", "это приложение",
    )):
        req.scope = "app"
        m = re.search(r"""(?:app|application|приложение)\s+["']?([\w.\-]+)["']?""", raw, re.I)
        if m and m.group(1).lower() not in ("to", "back", "before"):
            req.scope_target = m.group(1)
    elif any(p in low for p in ("home folder", "my home", "dossier personnel", "домашнюю папку")):
        req.scope = "home"
    else:
        req.scope = "whole_system"

    # Event-anchored phrasing: "before I installed X", "avant d'installer X", "до установки X"
    m_ev = (
        re.search(r"\bbefore\s+(?:i\s+)?(.+?)(?:[.!?]|$)", low)
        or re.search(r"\bavant\s+(?:d'|de\s+|que\s+je\s+)?(.+?)(?:[.!?]|$)", low)
        or re.search(r"\bдо\s+(?:того\s+как\s+(?:я\s+)?)?(.+?)(?:[.!?]|$)", low)
    )
    if m_ev:
        q = m_ev.group(1).strip()
        # Strip trailing scope words if any
        if q and not re.match(r"^\d", q):
            req.before_event = True
            req.event_query = q
            req.human_when = f"before {q}"
            return req

    # Relative durations: "2 hours ago", "30 minutes ago", "il y a 2 heures", "2 часа назад"
    m_rel = (
        re.search(r"\b(\d+)\s*(minute|minutes|min|hour|hours|hr|hrs|day|days|week|weeks)\s+ago\b", low)
        or re.search(r"\bil\s+y\s+a\s+(\d+)\s*(minute|minutes|min|heure|heures|jour|jours|semaine|semaines)\b", low)
        or re.search(r"\b(\d+)\s*(минут|минуту|минуты|час|часа|часов|день|дня|дней|неделю|недели|недель)\s+назад\b", low)
    )
    if m_rel:
        n = min(int(m_rel.group(1)), 3650 * 24 * 60)
        unit = m_rel.group(2)
        if unit.startswith(("min", "мин")):
            dt = cur - timedelta(minutes=n)
        elif unit.startswith(("h", "ч")):
            dt = cur - timedelta(hours=min(n, 3650 * 24))
        elif unit.startswith(("d", "j", "д")):
            dt = cur - timedelta(days=min(n, 3650))
        else:
            dt = cur - timedelta(weeks=min(n, 520))
        req.target_epoch = dt.timestamp()
        req.human_when = f"{n} {unit} ago"
        return req

    clock = _extract_clock_time(low)

    # Yesterday / hier / вчера
    if any(w in low for w in ("yesterday", "hier", "вчера")):
        day = (cur - timedelta(days=1)).date()
        hh, mm = clock if clock else (12, 0)
        dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=cur.tzinfo)
        req.target_epoch = dt.timestamp()
        req.human_when = f"yesterday at {hh:02d}:{mm:02d}"
        return req

    # This morning / ce matin / утром / сегодня утром
    if any(w in low for w in ("this morning", "ce matin", "сегодня утром", "утром")):
        day = cur.date()
        hh, mm = clock if clock else (8, 0)
        dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=cur.tzinfo)
        req.target_epoch = dt.timestamp()
        req.human_when = f"this morning ({hh:02d}:{mm:02d})"
        return req

    # Last week / la semaine dernière / на прошлой неделе
    if any(w in low for w in ("last week", "semaine dernière", "semaine derniere", "прошлой неделе", "на прошлой неделе")):
        dt = cur - timedelta(days=7)
        if clock:
            dt = dt.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
        req.target_epoch = dt.timestamp()
        req.human_when = "last week"
        return req

    # Named weekday ("last Tuesday", "mardi dernier", "в прошлый вторник")
    for wname, widx in _WEEKDAYS.items():
        if re.search(rf"\b{re.escape(wname)}\b", low):
            days_back = (cur.weekday() - widx) % 7
            if days_back == 0:
                days_back = 7
            day = (cur - timedelta(days=days_back)).date()
            hh, mm = clock if clock else (12, 0)
            dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=cur.tzinfo)
            req.target_epoch = dt.timestamp()
            req.human_when = f"last {wname} at {hh:02d}:{mm:02d}"
            return req

    # Today / aujourd'hui / сегодня (or bare clock time)
    if any(w in low for w in ("today", "aujourd'hui", "aujourdhui", "сегодня")) or clock is not None:
        day = cur.date()
        hh, mm = clock if clock else (0, 0)
        dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=cur.tzinfo)
        req.target_epoch = dt.timestamp()
        req.human_when = f"today at {hh:02d}:{mm:02d}" if clock else "start of today"
        return req

    # ISO date YYYY-MM-DD
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}):(\d{2}))?\b", raw)
    if m_iso:
        y, mo, da = (int(x) for x in m_iso.group(1).split("-"))
        hh = int(m_iso.group(2) or 12)
        mm = int(m_iso.group(3) or 0)
        dt = datetime(y, mo, da, hh, mm, tzinfo=cur.tzinfo)
        req.target_epoch = dt.timestamp()
        req.human_when = m_iso.group(0)
        return req

    return req


def resolve_target_snapshot(
    store: RewindStore,
    req: ParsedRewindRequest,
    *,
    journal_entries: list[dict[str, Any]] | None = None,
) -> tuple[SnapshotMeta | None, str]:
    """Find the best SnapshotMeta matching a parsed request. Returns (snapshot, explanation)."""
    snaps = sorted(store.load_index(), key=lambda s: s.epoch)
    if not snaps:
        return None, "No snapshots exist yet."

    # Direct snapshot ID match
    for s in snaps:
        if s.id == req.raw_text.strip():
            return s, f"Matched snapshot {s.id}."

    # Event-anchored lookup: "before I installed GIMP"
    if req.before_event and req.event_query:
        q_tokens = [t for t in re.findall(r"[a-zA-Z0-9а-яА-ЯёЁ]{3,}", req.event_query.lower()) if t not in (
            "installed", "install", "installer", "установил", "установки", "the", "my", "this", "that",
        )]
        j_list = journal_entries if journal_entries is not None else sios_journal.read_entries()
        # Find newest matching journal entry or snapshot label
        best_epoch: float | None = None
        matched_desc = ""
        for entry in reversed(j_list):
            hay = f"{entry.get('action', '')} {entry.get('description', '')} {entry.get('request', '')}".lower()
            if q_tokens and all(t in hay for t in q_tokens):
                best_epoch = _parse_iso_epoch(str(entry.get("time") or ""))
                matched_desc = str(entry.get("description") or "")
                break
        if best_epoch is None:
            for s in reversed(snaps):
                hay = f"{s.label} {s.trigger}".lower()
                if q_tokens and all(t in hay for t in q_tokens):
                    return s, f"Matched pre-event snapshot '{s.label}'."
        if best_epoch is not None:
            preceding = [s for s in snaps if s.epoch <= best_epoch]
            if preceding:
                return preceding[-1], f"Snapshot right before '{matched_desc}'."
            return snaps[0], f"Earliest snapshot (before '{matched_desc}')."

    # Timestamp-based lookup: closest snapshot at or before target_epoch
    if req.target_epoch is not None:
        preceding = [s for s in snaps if s.epoch <= req.target_epoch]
        if preceding:
            chosen = preceding[-1]
            return chosen, f"Closest snapshot at or before {req.human_when or 'requested time'}."
        # If target is older than oldest snapshot, pick oldest and note it honestly
        return snaps[0], f"Oldest available snapshot (no snapshot existed as far back as {req.human_when})."

    # Default: previous snapshot (or latest if only one)
    if len(snaps) >= 2:
        return snaps[-2], "Previous snapshot."
    return snaps[-1], "Latest available snapshot."
