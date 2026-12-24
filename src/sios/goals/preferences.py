"""Persistent user preferences and deferred ('Later') goals."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.memory import load_memory, save_memory
from sios.paths import ensure_home, sios_home

PREF_PREFIX = "goal_pref:"


def get_preference(key: str) -> str | None:
    data = load_memory()
    val = (data.get("preferences") or {}).get(PREF_PREFIX + key.strip().lower())
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def set_preference(key: str, value: str) -> str:
    data = load_memory()
    prefs = data.setdefault("preferences", {})
    prefs[PREF_PREFIX + key.strip().lower()] = value.strip()
    save_memory(data)
    return value.strip()


def all_preferences() -> dict[str, str]:
    data = load_memory()
    out: dict[str, str] = {}
    for k, v in (data.get("preferences") or {}).items():
        if k.startswith(PREF_PREFIX) and isinstance(v, str):
            out[k[len(PREF_PREFIX):]] = v
    return out


def deferred_goals_path() -> Path:
    ensure_home()
    return sios_home() / "deferred_goals.json"


def load_deferred_goals() -> list[dict[str, Any]]:
    path = deferred_goals_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def remember_deferred_goal(
    goal_id: str,
    target: str,
    launch_uri: str | None = None,
    ready_title: str = "",
) -> dict[str, Any]:
    """Remember a goal when the user clicks 'Later' on the Ready screen."""
    items = load_deferred_goals()
    entry = {
        "goal_id": goal_id,
        "target": target,
        "launch_uri": launch_uri,
        "ready_title": ready_title,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
    }
    # Replace existing entry for the same goal_id + target
    items = [
        i for i in items
        if not (i.get("goal_id") == goal_id and str(i.get("target", "")).lower() == target.lower())
    ]
    items.append(entry)
    path = deferred_goals_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items[-50:], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return entry


PREFERENCE_OPTIONS: dict[str, list[str]] = {
    "browser": ["Firefox", "Chrome", "Brave", "Chromium"],
    "music_service": ["YouTube Music", "Spotify"],
    "video_call_app": ["Google Meet", "Jitsi Meet", "Zoom"],
}


def clear_preference(key: str) -> None:
    data = load_memory()
    prefs = data.get("preferences") or {}
    prefs.pop(PREF_PREFIX + key.strip().lower(), None)
    save_memory(data)


def match_preference_option(spoken: str, options: list[str]) -> str | None:
    """Fuzzy-match a voice/STT transcript against preference options."""
    import difflib
    import re

    raw = (spoken or "").strip().lower()
    if not raw or not options:
        return None
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    compact = cleaned.replace(" ", "")

    # Ordinals ("first", "second", "option 2")
    ordinals = {"first": 0, "1": 0, "one": 0, "second": 1, "2": 1, "two": 1, "third": 2, "3": 2, "three": 2, "fourth": 3, "4": 3, "four": 3}
    for tok in cleaned.split():
        if tok in ordinals and ordinals[tok] < len(options):
            return options[ordinals[tok]]

    # Exact or substring / space-insensitive match (e.g. "fire fox" -> "Firefox", "you tube" -> "YouTube Music")
    for opt in options:
        ol = opt.lower()
        oc = ol.replace(" ", "")
        if ol == cleaned or oc == compact or ol in cleaned or (len(compact) >= 4 and (compact in oc or oc in compact)):
            return opt

    # Fuzzy match on full string and individual tokens
    norm_map = {opt.lower().replace(" ", ""): opt for opt in options}
    hits = difflib.get_close_matches(compact, list(norm_map.keys()), n=1, cutoff=0.55)
    if hits:
        return norm_map[hits[0]]
    for tok in cleaned.split():
        if len(tok) >= 3:
            hits = difflib.get_close_matches(tok, list(norm_map.keys()), n=1, cutoff=0.6)
            if hits:
                return norm_map[hits[0]]
    return None
