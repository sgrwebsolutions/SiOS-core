"""Offline readiness planner, connection cost/quality profile, and data budget (ADR 0050)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def offline_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        d = Path(base_dir)
    else:
        home = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".local" / "share" / "sios"))
        d = home / "offline"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class OfflineSettings:
    offline_mode: bool = False
    metered: bool = False
    pause_on_metered: bool = False
    weekly_budget_mb: float = 2048.0  # e.g. "I have 2 GB this week"
    spent_this_week_mb: float = 0.0
    max_bandwidth_kbps: float = 0.0   # 0 = unlimited; e.g. 256 for ship VSAT
    allowed_start_hour: int = 0
    allowed_end_hour: int = 24
    lan_cache_sharing: bool = True    # Share update/doc caches with other SiOS PCs on ship LAN
    big_download_ask_mb: float = 100.0

    def remaining_budget_mb(self) -> float:
        return max(0.0, round(self.weekly_budget_mb - self.spent_this_week_mb, 3))

    def within_window(self, hour: int | None = None) -> bool:
        if self.allowed_start_hour == 0 and self.allowed_end_hour == 24:
            return True
        from datetime import datetime
        h = datetime.now().hour if hour is None else int(hour)
        if self.allowed_start_hour < self.allowed_end_hour:
            return self.allowed_start_hour <= h < self.allowed_end_hour
        return h >= self.allowed_start_hour or h < self.allowed_end_hour

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "OfflineSettings":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class ConnectionProfile:
    kind: str = "unmetered"  # offline | metered_slow | metered_fast | unmetered
    metered: bool = False
    bandwidth_kbps: float = 50000.0
    source: str = "probe"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReadinessItem:
    category: str  # updates | packages | models | docs_zim | maps
    label: str
    estimated_mb: float
    required: bool = True
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OfflineReadinessPlan:
    days_offline: int
    topics: list[str]
    items: list[ReadinessItem]
    total_estimated_mb: float
    needs_confirmation: bool
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "days_offline": self.days_offline,
            "topics": self.topics,
            "items": [i.to_dict() for i in self.items],
            "total_estimated_mb": self.total_estimated_mb,
            "needs_confirmation": self.needs_confirmation,
            "summary": self.summary,
        }


def load_offline_settings(base_dir: Path | None = None) -> OfflineSettings:
    p = offline_root(base_dir) / "settings.json"
    if not p.is_file():
        return OfflineSettings()
    try:
        return OfflineSettings.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return OfflineSettings()


def save_offline_settings(st: OfflineSettings, base_dir: Path | None = None) -> Path:
    p = offline_root(base_dir) / "settings.json"
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(st.to_dict(), indent=2, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    return p


def classify_connection(*, online: bool, metered: bool, bandwidth_kbps: float) -> ConnectionProfile:
    if not online or bandwidth_kbps <= 0:
        return ConnectionProfile(kind="offline", metered=metered, bandwidth_kbps=0.0)
    if metered and bandwidth_kbps <= 1024.0:
        return ConnectionProfile(kind="metered_slow", metered=True, bandwidth_kbps=bandwidth_kbps)
    if metered:
        return ConnectionProfile(kind="metered_fast", metered=True, bandwidth_kbps=bandwidth_kbps)
    return ConnectionProfile(kind="unmetered", metered=False, bandwidth_kbps=bandwidth_kbps)


def prepare_offline_plan(
    days_offline: int = 42,
    *,
    topics: list[str] | None = None,
    include_maps: bool = False,
    settings: OfflineSettings | None = None,
) -> OfflineReadinessPlan:
    """Build a prepare-for-offline checklist with size estimates, asking before big downloads."""
    st = settings or OfflineSettings()
    topic_list = topics or ["general", "linux-docs"]
    items = [
        ReadinessItem("updates", "Pending signed security & system updates", 42.0, required=True),
        ReadinessItem("packages", "Local package cache (drivers, media codecs, common apps)", 115.0, required=True),
        ReadinessItem("models", "Verify local AI brain (qwen2.5:3b) & offline templates cached", 18.0, required=True, cached=True),
        ReadinessItem("docs_zim", f"Offline Kiwix ZIM docs/wiki pack ({", ".join(topic_list)})", 95.0, required=False),
    ]
    if include_maps:
        items.append(ReadinessItem("maps", "Offline regional systems/road maps", 180.0, required=False))
    to_download = sum(i.estimated_mb for i in items if not i.cached)
    needs_confirm = to_download >= st.big_download_ask_mb
    summary = (
        f"Offline readiness plan for {days_offline} days: {len(items)} checks, "
        f"~{to_download:.0f} MB to download before departure"
        + (" (will ask before downloading)." if needs_confirm else ".")
    )
    return OfflineReadinessPlan(
        days_offline=days_offline, topics=topic_list, items=items,
        total_estimated_mb=round(to_download, 1), needs_confirmation=needs_confirm, summary=summary,
    )
