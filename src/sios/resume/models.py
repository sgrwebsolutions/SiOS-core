"""Data models and privacy-first settings for SiOS Pick Up Where I Left Off (ADR 0049)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_EXCLUDED_APPS = [
    "keepassxc",
    "bitwarden",
    "1password",
    "gnome-keyring",
    "seahorse",
    "torbrowser",
]

PRIVATE_TITLE_MARKERS = (
    "private browsing",
    "incognito",
    "inprivate",
    "navigation privée",
    "приватный просмотр",
    "инкогнито",
)

HEAVY_APP_MARKERS = (
    "wine",
    "steam",
    "proton",
    "libreoffice",
    "soffice",
    "blender",
    "kdenlive",
    "gimp",
    "obs",
)


def resume_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        d = Path(base_dir)
    else:
        home = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".local" / "share" / "sios"))
        d = home / "resume"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class ResumeSettings:
    enabled: bool = True
    paused: bool = False
    auto_reopen_heavy: bool = False  # Never auto-reopen heavy apps on weak PCs without asking
    sync_via_ants: bool = False      # Opt-in encrypted metadata handoff to user's other SiOS PCs
    snapshot_interval_s: int = 60
    max_sessions: int = 50
    excluded_apps: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDED_APPS))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ResumeSettings":
        return cls(
            enabled=bool(d.get("enabled", True)),
            paused=bool(d.get("paused", False)),
            auto_reopen_heavy=bool(d.get("auto_reopen_heavy", False)),
            sync_via_ants=bool(d.get("sync_via_ants", False)),
            snapshot_interval_s=max(10, int(d.get("snapshot_interval_s", 60))),
            max_sessions=max(5, int(d.get("max_sessions", 50))),
            excluded_apps=list(d.get("excluded_apps", DEFAULT_EXCLUDED_APPS)),
        )


def is_private_or_excluded(title: str, app_id: str, excluded_apps: list[str] | None = None) -> bool:
    """Return True if a window/tab is private/incognito or belongs to an excluded app."""
    low_t = (title or "").lower()
    low_a = (app_id or "").lower()
    if any(m in low_t for m in PRIVATE_TITLE_MARKERS):
        return True
    excl = [e.lower() for e in (excluded_apps if excluded_apps is not None else DEFAULT_EXCLUDED_APPS)]
    return any(e and (e in low_a or e in low_t) for e in excl)


def is_heavy_app(app_id: str, title: str = "") -> bool:
    blob = f"{app_id} {title}".lower()
    return any(m in blob for m in HEAVY_APP_MARKERS)


@dataclass
class WindowEntry:
    app_id: str
    title: str
    wm_class: str = ""
    x: int = 0
    y: int = 0
    width: int = 800
    height: int = 600
    workspace: int = 0
    heavy: bool = False
    exec_cmd: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WindowEntry":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class DocumentEntry:
    path: str
    app: str = ""
    page: int | None = None
    scroll_pct: float | None = None
    unsaved_recovery_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "DocumentEntry":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class BrowserTab:
    url: str
    title: str
    browser: str = "firefox"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BrowserTab":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class TerminalEntry:
    cwd: str
    shell: str = "bash"
    title: str = "Terminal"
    pid: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TerminalEntry":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class WineSessionEntry:
    prefix: str
    exe: str
    title: str = ""
    game_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WineSessionEntry":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class GoalProgressEntry:
    goal_id: str
    prompt: str
    status: str = "in_progress"
    step_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GoalProgressEntry":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class SessionSnapshot:
    session_id: str
    timestamp: str  # ISO-8601 UTC
    topic: str = "Working session"
    summary_prompt: str = ""
    clean_shutdown: bool = False
    crash_recovery: bool = False
    rewind_snapshot_id: str = ""
    sios_screen: str = "home"
    windows: list[WindowEntry] = field(default_factory=list)
    documents: list[DocumentEntry] = field(default_factory=list)
    browser_tabs: list[BrowserTab] = field(default_factory=list)
    terminals: list[TerminalEntry] = field(default_factory=list)
    wine_sessions: list[WineSessionEntry] = field(default_factory=list)
    goals_in_progress: list[GoalProgressEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "timestamp": self.timestamp,
            "topic": self.topic,
            "summary_prompt": self.summary_prompt,
            "clean_shutdown": self.clean_shutdown,
            "crash_recovery": self.crash_recovery,
            "rewind_snapshot_id": self.rewind_snapshot_id,
            "sios_screen": self.sios_screen,
            "windows": [w.to_dict() for w in self.windows],
            "documents": [d.to_dict() for d in self.documents],
            "browser_tabs": [t.to_dict() for t in self.browser_tabs],
            "terminals": [t.to_dict() for t in self.terminals],
            "wine_sessions": [w.to_dict() for w in self.wine_sessions],
            "goals_in_progress": [g.to_dict() for g in self.goals_in_progress],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SessionSnapshot":
        return cls(
            session_id=str(d.get("session_id", "")),
            timestamp=str(d.get("timestamp", "")),
            topic=str(d.get("topic", "Working session")),
            summary_prompt=str(d.get("summary_prompt", "")),
            clean_shutdown=bool(d.get("clean_shutdown", False)),
            crash_recovery=bool(d.get("crash_recovery", False)),
            rewind_snapshot_id=str(d.get("rewind_snapshot_id", "")),
            sios_screen=str(d.get("sios_screen", "home")),
            windows=[WindowEntry.from_dict(x) for x in d.get("windows", [])],
            documents=[DocumentEntry.from_dict(x) for x in d.get("documents", [])],
            browser_tabs=[BrowserTab.from_dict(x) for x in d.get("browser_tabs", [])],
            terminals=[TerminalEntry.from_dict(x) for x in d.get("terminals", [])],
            wine_sessions=[WineSessionEntry.from_dict(x) for x in d.get("wine_sessions", [])],
            goals_in_progress=[GoalProgressEntry.from_dict(x) for x in d.get("goals_in_progress", [])],
        )


def load_resume_settings(base_dir: Path | None = None) -> ResumeSettings:
    p = resume_root(base_dir) / "settings.json"
    if not p.is_file():
        return ResumeSettings()
    try:
        return ResumeSettings.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return ResumeSettings()


def save_resume_settings(st: ResumeSettings, base_dir: Path | None = None) -> Path:
    p = resume_root(base_dir) / "settings.json"
    tmp = p.with_suffix(".tmp")
    data = json.dumps(st.to_dict(), indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    return p
