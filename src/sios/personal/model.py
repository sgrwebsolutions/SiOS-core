"""Local-only personal adaptation model for Week-One Learning ("Like a Pet", ADR 0052)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DESTRUCTIVE_KEYWORDS = (
    "delete", "remove", "erase", "format", "wipe", "rm ", "uninstall",
    "pay", "purchase", "buy", "transfer", "send email", "publish", "post",
)


def personal_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        d = Path(base_dir)
    else:
        home = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".local" / "share" / "sios"))
        d = home / "personal"
    d.mkdir(parents=True, exist_ok=True)
    return d


def time_bucket(hour: int) -> str:
    h = int(hour) % 24
    if 5 <= h < 12:
        return "morning"
    if 12 <= h < 17:
        return "afternoon"
    if 17 <= h < 22:
        return "evening"
    return "night"


def is_destructive_text(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in DESTRUCTIVE_KEYWORDS)


@dataclass
class PersonalSettings:
    enabled: bool = True
    paused: bool = False
    do_not_learn_keys: list[str] = field(default_factory=list)
    autopilot_approved: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PersonalSettings":
        return cls(
            enabled=bool(d.get("enabled", True)),
            paused=bool(d.get("paused", False)),
            do_not_learn_keys=list(d.get("do_not_learn_keys", [])),
            autopilot_approved=list(d.get("autopilot_approved", [])),
        )


@dataclass
class RoutinePattern:
    key: str
    label: str
    time_bucket: str
    apps: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    goal_prompts: list[str] = field(default_factory=list)
    count: int = 0
    confidence: float = 0.0
    last_seen_day: int = 1
    accepted: int = 0
    refused: int = 0
    heavy: bool = False
    shortcut_word: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RoutinePattern":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class PersonalProfile:
    first_seen_day: int = 1
    preferred_style: str = "concise"  # concise | detailed | gentle
    language_counts: dict[str, int] = field(default_factory=dict)
    defaults: dict[str, str] = field(default_factory=dict)
    shortcuts: dict[str, dict[str, Any]] = field(default_factory=dict)
    routines: dict[str, RoutinePattern] = field(default_factory=dict)
    repetitive_manual_tasks: dict[str, int] = field(default_factory=dict)
    refused_keys: dict[str, int] = field(default_factory=dict)
    journal: list[dict[str, Any]] = field(default_factory=list)

    def preferred_language(self) -> str:
        if not self.language_counts:
            return "en"
        return max(self.language_counts.items(), key=lambda kv: kv[1])[0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_seen_day": self.first_seen_day,
            "preferred_style": self.preferred_style,
            "language_counts": dict(self.language_counts),
            "defaults": dict(self.defaults),
            "shortcuts": dict(self.shortcuts),
            "routines": {k: v.to_dict() for k, v in self.routines.items()},
            "repetitive_manual_tasks": dict(self.repetitive_manual_tasks),
            "refused_keys": dict(self.refused_keys),
            "journal": list(self.journal[-100:]),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PersonalProfile":
        return cls(
            first_seen_day=int(d.get("first_seen_day", 1)),
            preferred_style=str(d.get("preferred_style", "concise")),
            language_counts=dict(d.get("language_counts", {})),
            defaults=dict(d.get("defaults", {})),
            shortcuts=dict(d.get("shortcuts", {})),
            routines={k: RoutinePattern.from_dict(v) for k, v in (d.get("routines") or {}).items()},
            repetitive_manual_tasks=dict(d.get("repetitive_manual_tasks", {})),
            refused_keys=dict(d.get("refused_keys", {})),
            journal=list(d.get("journal", [])),
        )


def _atomic_write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_personal_settings(base_dir: Path | None = None) -> PersonalSettings:
    p = personal_root(base_dir) / "settings.json"
    if not p.is_file():
        return PersonalSettings()
    try:
        return PersonalSettings.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return PersonalSettings()


def save_personal_settings(st: PersonalSettings, base_dir: Path | None = None) -> Path:
    p = personal_root(base_dir) / "settings.json"
    _atomic_write(p, st.to_dict())
    return p


def load_personal_profile(base_dir: Path | None = None) -> PersonalProfile:
    p = personal_root(base_dir) / "profile.json"
    if not p.is_file():
        return PersonalProfile()
    try:
        return PersonalProfile.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return PersonalProfile()


def save_personal_profile(prof: PersonalProfile, base_dir: Path | None = None) -> Path:
    p = personal_root(base_dir) / "profile.json"
    _atomic_write(p, prof.to_dict())
    return p
