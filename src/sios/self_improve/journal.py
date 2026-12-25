"""Human-readable improvement journal, user controls, and EN/FR/RU chat intents."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.paths import ensure_home, sios_home


@dataclass
class ImproveSettings:
    paused: bool = False
    approval_required: bool = False
    share_via_ants: bool = False
    max_cycles_per_hour: int = 4
    cooldown_minutes: int = 30

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _improve_dir() -> Path:
    ensure_home()
    d = sios_home() / "improve"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_path() -> Path:
    return _improve_dir() / "settings.json"


def journal_path() -> Path:
    return _improve_dir() / "journal.jsonl"


def pending_path() -> Path:
    return _improve_dir() / "pending.json"


def load_improve_settings() -> ImproveSettings:
    p = settings_path()
    if not p.is_file():
        return ImproveSettings()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return ImproveSettings(
                paused=bool(raw.get("paused", False)),
                approval_required=bool(raw.get("approval_required", False)),
                share_via_ants=bool(raw.get("share_via_ants", False)),
                max_cycles_per_hour=max(1, int(raw.get("max_cycles_per_hour", 4))),
                cooldown_minutes=max(1, int(raw.get("cooldown_minutes", 30))),
            )
    except (OSError, ValueError, TypeError):
        pass
    return ImproveSettings()


def save_improve_settings(settings: ImproveSettings) -> ImproveSettings:
    p = settings_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(settings.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return settings


def update_improve_settings(**changes: Any) -> ImproveSettings:
    cur = load_improve_settings().to_dict()
    for k, v in changes.items():
        if k in cur:
            cur[k] = v
    return save_improve_settings(ImproveSettings(**cur))


@dataclass
class JournalEntry:
    id: str
    timestamp: str
    kind: str
    title: str
    why: str
    what_changed: str
    decision: str  # applied | rejected | pending_approval | auto_rolled_back | rolled_back | deferred
    reason: str
    metric_name: str = ""
    baseline_value: float | None = None
    candidate_value: float | None = None
    trials: int = 0
    snapshot_id: str | None = None
    shared_via_ants: bool = False
    source: str = "local"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def append_journal(entry: JournalEntry) -> Path:
    p = journal_path()
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry.to_dict(), sort_keys=True, ensure_ascii=False) + "\n")
    return p


def read_journal(limit: int = 20) -> list[JournalEntry]:
    p = journal_path()
    if not p.is_file():
        return []
    lines = p.read_text(encoding="utf-8").splitlines()
    out: list[JournalEntry] = []
    for ln in lines[-limit:]:
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
            out.append(JournalEntry(**{k: d[k] for k in JournalEntry.__dataclass_fields__ if k in d}))
        except (json.JSONDecodeError, TypeError, KeyError):
            continue
    return out


def save_pending(items: list[dict[str, Any]]) -> Path:
    p = pending_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def load_pending() -> list[dict[str, Any]]:
    p = pending_path()
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def format_improvement_journal(limit: int = 10, lang: str = "en") -> str:
    """Return a plain-language summary of what SiOS changed about itself and why."""
    entries = read_journal(limit=limit)
    pending = load_pending()
    if not entries and not pending:
        if lang == "fr":
            return "Je n'ai encore appliqué aucune amélioration sur moi-même."
        if lang == "ru":
            return "Я пока не вносил никаких самоулучшений."
        return "I haven't made any self-improvements yet."

    headers = {
        "en": "Here is what I improved about myself (most recent first):",
        "fr": "Voici ce que j'ai amélioré sur moi-même (du plus récent au plus ancien) :",
        "ru": "Вот что я улучшил в себе (сначала самые новые):",
    }
    labels = {
        "en": {
            "applied": "Applied",
            "rejected": "Rejected",
            "pending_approval": "Waiting for your OK",
            "auto_rolled_back": "Auto-rolled back (health check failed)",
            "rolled_back": "Undone",
            "deferred": "Deferred",
            "why": "Why",
            "change": "Change",
            "result": "Result",
        },
        "fr": {
            "applied": "Appliqué",
            "rejected": "Rejeté",
            "pending_approval": "En attente de votre accord",
            "auto_rolled_back": "Annulé automatiquement (contrôle santé échoué)",
            "rolled_back": "Annulé",
            "deferred": "Reporté",
            "why": "Pourquoi",
            "change": "Changement",
            "result": "Résultat",
        },
        "ru": {
            "applied": "Применено",
            "rejected": "Отклонено",
            "pending_approval": "Ждёт вашего подтверждения",
            "auto_rolled_back": "Авто-откат (проверка здоровья не прошла)",
            "rolled_back": "Отменено",
            "deferred": "Отложено",
            "why": "Почему",
            "change": "Изменение",
            "result": "Результат",
        },
    }
    L = labels.get(lang, labels["en"])
    lines = [headers.get(lang, headers["en"])]
    for e in reversed(entries):
        badge = L.get(e.decision, e.decision)
        metric = ""
        if e.baseline_value is not None and e.candidate_value is not None:
            metric = f" ({e.metric_name}: {e.baseline_value:.2f} -> {e.candidate_value:.2f}, {e.trials} trials)"
        ants_tag = " [shared via Ants]" if e.shared_via_ants else ""
        lines.append(f"- [{badge}] {e.title}{metric}{ants_tag}")
        if e.why:
            lines.append(f"  {L['why']}: {e.why}")
        if e.what_changed:
            lines.append(f"  {L['change']}: {e.what_changed}")
        if e.decision != "applied" and e.reason:
            lines.append(f"  {L['result']}: {e.reason}")
    if pending:
        lines.append(f"Pending your approval: {len(pending)} candidate(s).")
    return "\n".join(lines)


_RE_SHOW_EN = re.compile(
    r"(?i)^\s*(?:please\s+)?(?:what\s+did\s+you\s+improve|what\s+have\s+you\s+improved|"
    r"show\s+(?:me\s+)?(?:your\s+)?improvements?|improvement\s+(?:log|journal|history)|"
    r"what\s+did\s+sios\s+change(?:\s+about\s+itself)?)(?:\s+(?:this\s+week|today|recently|lately|last\s+week))?\s*[?!.]*\s*$"
)
_RE_SHOW_FR = re.compile(
    r"(?i)^\s*(?:qu['’]as[- ]tu\s+am[eé]lior[eé]|qu['’]est[- ]ce\s+que\s+tu\s+as\s+am[eé]lior[eé]|"
    r"montre(?:[- ]moi)?\s+(?:tes\s+|les\s+)?am[eé]liorations?|journal\s+des\s+am[eé]liorations?)(?:\s+(?:cette\s+semaine|aujourd['’]hui|r[eé]cemment))?\s*[?!.]*\s*$"
)
_RE_SHOW_RU = re.compile(
    r"(?i)^\s*(?:что\s+ты\s+улучшил|какие\s+улучшения|покажи\s+улучшения|журнал\s+улучшений)(?:\s+(?:на\s+этой\s+неделе|сегодня|недавно))?\s*[?!.]*\s*$"
)

_RE_UNDO_EN = re.compile(
    r"(?i)^\s*(?:please\s+)?(?:undo|revert|roll\s*back)\s+(?:the\s+)?last\s+(?:self[- ]?)?improvement\s*[?!.]*\s*$"
)
_RE_UNDO_FR = re.compile(
    r"(?i)^\s*(?:annule|annuler|reviens\s+sur)\s+(?:la\s+)?derni[eè]re\s+am[eé]lioration\s*[?!.]*\s*$"
)
_RE_UNDO_RU = re.compile(
    r"(?i)^\s*(?:отмени|откати)\s+последнее\s+(?:само)?улучшение\s*[?!.]*\s*$"
)

_RE_PAUSE = re.compile(
    r"(?i)^\s*(?:pause\s+(?:self[- ]?)?improvements?|mets\s+en\s+pause\s+les\s+am[eé]liorations|приостанови\s+улучшения)\s*[.!]*\s*$"
)
_RE_RESUME = re.compile(
    r"(?i)^\s*(?:resume\s+(?:self[- ]?)?improvements?|reprends\s+les\s+am[eé]liorations|возобнови\s+улучшения)\s*[.!]*\s*$"
)


def parse_improve_intent(text: str) -> tuple[str, str] | None:
    """Return (action, lang) for self-improvement chat commands, or None."""
    t = (text or "").strip()
    if not t:
        return None
    if _RE_SHOW_EN.match(t):
        return ("show_journal", "en")
    if _RE_SHOW_FR.match(t):
        return ("show_journal", "fr")
    if _RE_SHOW_RU.match(t):
        return ("show_journal", "ru")
    if _RE_UNDO_EN.match(t):
        return ("undo_last", "en")
    if _RE_UNDO_FR.match(t):
        return ("undo_last", "fr")
    if _RE_UNDO_RU.match(t):
        return ("undo_last", "ru")
    if _RE_PAUSE.match(t):
        lang = "fr" if "am" in t.lower() else ("ru" if any("а" <= c <= "я" for c in t.lower()) else "en")
        return ("pause", lang)
    if _RE_RESUME.match(t):
        lang = "fr" if "am" in t.lower() else ("ru" if any("а" <= c <= "я" for c in t.lower()) else "en")
        return ("resume", lang)
    return None


def self_improvement_privacy_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summary of self-improvement activity for the Weekly Privacy Receipt."""
    root = Path(base_dir) if base_dir is not None else sios_home()
    jpath = root / "improve" / "journal.jsonl"
    entries: list[dict[str, Any]] = []
    if jpath.is_file():
        for ln in jpath.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.strip():
                try:
                    entries.append(json.loads(ln))
                except json.JSONDecodeError:
                    continue
    counts = {"applied": 0, "rejected": 0, "auto_rolled_back": 0, "rolled_back": 0, "pending_approval": 0}
    shared = 0
    for e in entries:
        dec = str(e.get("decision") or "")
        if dec in counts:
            counts[dec] += 1
        if e.get("shared_via_ants"):
            shared += 1
    settings = load_improve_settings()
    return {
        "total_events": len(entries),
        "counts": counts,
        "shared_via_ants": shared,
        "share_opt_in_enabled": settings.share_via_ants,
        "telemetry_redacted_local_only": True,
    }
