"""Offline 'What Can I Ask?' Human Phrasebook (ADR 0112).

Gives every user — from first-time switchers to power users — an instant,
100%-offline way to discover everything SiOS can do in plain English across
7 everyday human categories, with mode-aware starter highlights and fast
deterministic fuzzy/token search (< 5 ms).
"""

from __future__ import annotations

from pathlib import Path
import re
import time
from typing import Any


_TOKEN_RE = re.compile(r"[a-z0-9]+")

CATEGORIES: tuple[dict[str, str], ...] = (
    {"id": "files_tidy", "label": "Files & Tidy"},
    {"id": "apps_games", "label": "Apps & Games"},
    {"id": "fix_speed", "label": "Fix & Speed"},
    {"id": "comfort_modes", "label": "Comfort & Modes"},
    {"id": "privacy_undo", "label": "Privacy & Undo"},
    {"id": "workspaces_habits", "label": "Workspaces & Habits"},
    {"id": "connected_devices", "label": "Connected Devices"},
)

_PHRASES: tuple[dict[str, Any], ...] = (
    # 1. Files & Tidy
    {
        "id": "find_files_recent",
        "category_id": "files_tidy",
        "phrase": "find my recent pdf files",
        "description": "Search safely inside your Everyday File Finder folders (Downloads, Desktop, Documents, Pictures, Music, Videos).",
        "keywords": ("find", "search", "files", "pdf", "documents", "recent", "locator"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "tidy_downloads",
        "category_id": "files_tidy",
        "phrase": "tidy my downloads folder",
        "description": "Preview a reversible Smart Folder Organizer plan for Downloads with one-click Undo.",
        "keywords": ("tidy", "organize", "downloads", "sort", "clean", "folder", "messy"),
        "modes": ("talk", "hybrid"),
        "starter": True,
    },
    {
        "id": "safe_storage_cleanup",
        "category_id": "files_tidy",
        "phrase": "free up disk space safely",
        "description": "Scan safe caches and temporary clutter with reversible trash cleanup.",
        "keywords": ("storage", "disk", "space", "cleanup", "clean", "cache", "trash", "full"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": False,
    },
    {
        "id": "download_guardian",
        "category_id": "files_tidy",
        "phrase": "is my download safe",
        "description": "Inspect a downloaded file for disguised extensions or zip-slip hazards with reversible quarantine.",
        "keywords": ("download", "safe", "scan", "virus", "spoof", "guardian", "quarantine", "zip"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": False,
    },
    {
        "id": "drop_file_advisor",
        "category_id": "files_tidy",
        "phrase": "what can I do with this file",
        "description": "Get plain-English next steps for any dropped file without touching system folders.",
        "keywords": ("drop", "advisor", "file", "open", "convert", "what to do"),
        "modes": ("talk", "hybrid"),
        "starter": False,
    },
    # 2. Apps & Games
    {
        "id": "compat_check_app",
        "category_id": "apps_games",
        "phrase": "can my pc run Blender",
        "description": "Check whether an app or Windows installer runs natively or via compatibility layers.",
        "keywords": ("run", "app", "game", "exe", "compat", "windows", "wine", "proton", "blender"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "preflight_ready_check",
        "category_id": "apps_games",
        "phrase": "is everything ready to open my game",
        "description": "Run a quick Pre-Flight Readiness Check on disk, memory, GPU, and power before launching.",
        "keywords": ("ready", "preflight", "launch", "game", "app", "check", "open"),
        "modes": ("hybrid", "manual"),
        "starter": False,
    },
    {
        "id": "mini_tool_pomodoro",
        "category_id": "apps_games",
        "phrase": "make me a pomodoro timer",
        "description": "Build a self-contained offline mini-app (timer, converter, expense splitter, checklist, or breathing timer).",
        "keywords": ("pomodoro", "timer", "mini-tool", "minitool", "converter", "checklist", "make", "offline", "app"),
        "modes": ("talk", "hybrid"),
        "starter": True,
    },
    # 3. Fix & Speed
    {
        "id": "fix_it_for_me",
        "category_id": "fix_speed",
        "phrase": "fix my wifi",
        "description": "Run the plain-English Fix-It-For-Me troubleshooter for Wi-Fi, sound, slow PC, low disk, or stubborn apps.",
        "keywords": ("fix", "wifi", "wi-fi", "sound", "audio", "slow", "troubleshoot", "broken", "help"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "live_pc_explainer",
        "category_id": "fix_speed",
        "phrase": "what is my pc doing right now",
        "description": "See a calm, jargon-free live explanation of CPU, memory, power, and active tasks.",
        "keywords": ("doing", "cpu", "ram", "memory", "slow", "explain", "live", "activity", "status"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "hardware_tuner",
        "category_id": "fix_speed",
        "phrase": "switch to eco power mode",
        "description": "Adjust Adaptive Hardware Tuner between Eco, Balanced, and Full Power.",
        "keywords": ("power", "eco", "balanced", "turbo", "full power", "battery", "fan", "quiet", "speed"),
        "modes": ("hybrid", "manual"),
        "starter": False,
    },
    # 4. Comfort & Modes
    {
        "id": "switch_mode_hybrid",
        "category_id": "comfort_modes",
        "phrase": "switch to hybrid mode",
        "description": "Move smoothly between Talk (conversational), Hybrid (both), and Manual (classic desktop) modes.",
        "keywords": ("mode", "talk", "hybrid", "manual", "switch", "desktop", "classic"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "human_settings_warm",
        "category_id": "comfort_modes",
        "phrase": "make my screen warmer for tonight",
        "description": "Change comfort settings (warm screen, text size, contrast, quiet mode) in plain English with Undo.",
        "keywords": ("warm", "night", "screen", "settings", "comfort", "eyes", "text", "bigger", "contrast"),
        "modes": ("talk", "hybrid"),
        "starter": False,
    },
    {
        "id": "meet_sios_welcome",
        "category_id": "comfort_modes",
        "phrase": "show the guided welcome",
        "description": "Open the 15-second plain-English Meet SiOS walkthrough to pick your mode and comfort defaults.",
        "keywords": ("welcome", "guide", "tour", "start", "beginner", "meet", "onboarding"),
        "modes": ("talk", "manual"),
        "starter": False,
    },
    # 5. Privacy & Undo
    {
        "id": "rewind_anything_hub",
        "category_id": "privacy_undo",
        "phrase": "undo my last change",
        "description": "Open the unified Rewind Anything timeline to reverse settings, workspaces, folder tidies, cleanups, or imports.",
        "keywords": ("undo", "rewind", "revert", "rollback", "mistake", "restore", "history"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "prove_my_privacy",
        "category_id": "privacy_undo",
        "phrase": "prove my privacy",
        "description": "Generate a verifiable local Privacy Receipt with real store counts, permissions, and SHA-256 fingerprint.",
        "keywords": ("privacy", "receipt", "prove", "audit", "local", "offline", "security", "sha256"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": False,
    },
    {
        "id": "old_os_importer",
        "category_id": "privacy_undo",
        "phrase": "import files from my old pc",
        "description": "Preview and copy files from a USB drive or old OS folder safely with one-click Undo.",
        "keywords": ("import", "old", "migrate", "copy", "windows", "mac", "usb", "transfer"),
        "modes": ("talk", "manual"),
        "starter": False,
    },
    # 6. Workspaces & Habits
    {
        "id": "save_workspace",
        "category_id": "workspaces_habits",
        "phrase": "save my workspace as ProjectAlpha",
        "description": "Save your current mode, power profile, comfort settings, and folder so you can pick up right where you left off.",
        "keywords": ("workspace", "save", "resume", "pick up", "session", "project"),
        "modes": ("hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "personal_habits",
        "category_id": "workspaces_habits",
        "phrase": "every evening turn on warm screen",
        "description": "Create safe, allowlisted everyday Personal Habits without writing scripts.",
        "keywords": ("habit", "routine", "schedule", "every", "evening", "morning", "automate"),
        "modes": ("talk", "hybrid"),
        "starter": False,
    },
    {
        "id": "offline_catchup",
        "category_id": "workspaces_habits",
        "phrase": "show my offline catch-up briefing",
        "description": "Review queued local updates and a welcome-back summary after days or weeks offline.",
        "keywords": ("offline", "catchup", "catch-up", "queue", "briefing", "sync", "welcome back"),
        "modes": ("hybrid", "manual"),
        "starter": False,
    },
    {
        "id": "personal_shortcuts",
        "category_id": "workspaces_habits",
        "phrase": "show my personal shortcuts",
        "description": "View or run your saved one-phrase Personal Shortcuts.",
        "keywords": ("shortcut", "shortcuts", "macro", "quick", "alias"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": False,
    },
    # 7. Connected Devices
    {
        "id": "whats_plugged_in",
        "category_id": "connected_devices",
        "phrase": "what's plugged into my pc",
        "description": "Get a plain-English summary of USB drives, monitors, cameras, Bluetooth, and audio devices.",
        "keywords": ("plugged", "connected", "devices", "hardware", "peripherals", "usb", "monitor", "webcam"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "show_usb_drives",
        "category_id": "connected_devices",
        "phrase": "show my usb drives",
        "description": "List removable USB drives with human-readable sizes, mount paths, and safe next steps.",
        "keywords": ("usb", "drive", "flash", "removable", "pendrive", "external", "disk"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": True,
    },
    {
        "id": "check_webcam",
        "category_id": "connected_devices",
        "phrase": "is my webcam detected",
        "description": "Check honestly whether a camera or webcam is currently attached.",
        "keywords": ("webcam", "camera", "video", "detected", "call"),
        "modes": ("talk", "hybrid", "manual"),
        "starter": False,
    },
    {
        "id": "check_monitors",
        "category_id": "connected_devices",
        "phrase": "check my monitors",
        "description": "See connected displays and resolutions in plain English.",
        "keywords": ("monitor", "monitors", "display", "screen", "hdmi", "resolution"),
        "modes": ("hybrid", "manual"),
        "starter": False,
    },
)

_CATEGORY_LABELS: dict[str, str] = {c["id"]: c["label"] for c in CATEGORIES}
_MODE_LABELS: dict[str, str] = {"talk": "Talk", "hybrid": "Hybrid", "manual": "Manual"}


def _resolve_mode(mode: str | None, base_dir: Path | str | None = None) -> str:
    if mode:
        low = mode.strip().lower()
        if low in _MODE_LABELS:
            return low
    try:
        from sios.core.workspace_mode import get_interface_mode

        state = get_interface_mode(base_dir=base_dir)
        active = str(state.get("mode") or "hybrid").strip().lower()
        if active in _MODE_LABELS:
            return active
    except Exception:
        pass
    return "hybrid"


def _public_entry(item: dict[str, Any], active_mode: str) -> dict[str, Any]:
    modes = tuple(item["modes"])
    return {
        "id": item["id"],
        "category_id": item["category_id"],
        "category": _CATEGORY_LABELS[item["category_id"]],
        "phrase": item["phrase"],
        "description": item["description"],
        "keywords": list(item["keywords"]),
        "recommended_for_mode": active_mode in modes,
        "starter": bool(item["starter"] and active_mode in modes),
    }


def get_phrasebook(
    mode: str | None = None,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return the complete 7-category offline Human Phrasebook with mode-aware highlights."""
    active_mode = _resolve_mode(mode, base_dir=base_dir)
    by_cat: dict[str, list[dict[str, Any]]] = {c["id"]: [] for c in CATEGORIES}
    starters: list[dict[str, Any]] = []

    for item in _PHRASES:
        entry = _public_entry(item, active_mode)
        by_cat[item["category_id"]].append(entry)
        if entry["starter"]:
            starters.append(entry)

    categories_out = [
        {
            "id": c["id"],
            "label": c["label"],
            "count": len(by_cat[c["id"]]),
            "phrases": by_cat[c["id"]],
        }
        for c in CATEGORIES
    ]

    mode_label = _MODE_LABELS[active_mode]
    return {
        "ok": True,
        "offline": True,
        "mode": active_mode,
        "mode_label": mode_label,
        "total_categories": len(categories_out),
        "total_phrases": len(_PHRASES),
        "starter_phrases": starters[:8],
        "categories": categories_out,
        "summary": (
            f"Offline Human Phrasebook ({len(_PHRASES)} plain-English phrases across "
            f"{len(categories_out)} everyday categories), tailored for {mode_label} mode."
        ),
    }


def _edit_distance_le1(a: str, b: str) -> bool:
    """Fast O(n) check whether Levenshtein edit distance(a, b) <= 1."""
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if a == b:
        return True
    if la == lb:
        diffs = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                diffs += 1
                if diffs > 1:
                    return False
        return True
    short, long_ = (a, b) if la < lb else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long_):
        if short[i] == long_[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def _score_phrase(item: dict[str, Any], q_low: str, q_tokens: list[str], active_mode: str) -> int:
    phrase_low = item["phrase"].lower()
    cat_low = _CATEGORY_LABELS[item["category_id"]].lower()
    desc_low = item["description"].lower()
    kw_list = [k.lower() for k in item["keywords"]]

    score = 0
    if q_low in phrase_low:
        score += 90
    if any(q_low == k for k in kw_list):
        score += 85
    elif any(q_low in k for k in kw_list):
        score += 60
    if q_low in cat_low:
        score += 45
    if q_low in desc_low:
        score += 35

    hay_tokens = (
        _TOKEN_RE.findall(phrase_low)
        + _TOKEN_RE.findall(cat_low)
        + _TOKEN_RE.findall(desc_low)
        + [t for k in kw_list for t in _TOKEN_RE.findall(k)]
    )
    hay_set = set(hay_tokens)

    matched_tokens = 0
    for tok in q_tokens:
        if tok in hay_set:
            score += 30
            matched_tokens += 1
        elif any(h.startswith(tok) for h in hay_set if len(tok) >= 2):
            score += 20
            matched_tokens += 1
        elif len(tok) >= 4 and any(_edit_distance_le1(tok, h) for h in hay_set if len(h) >= 4):
            score += 12
            matched_tokens += 1

    if score > 0:
        if q_tokens and matched_tokens == len(q_tokens):
            score += 15
        if active_mode in item["modes"]:
            score += 4
    return score


def search_phrases(
    query: str,
    *,
    limit: int = 12,
    mode: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Fast deterministic offline fuzzy/token search across all phrases (< 5 ms)."""
    t0 = time.perf_counter()
    active_mode = _resolve_mode(mode, base_dir=base_dir)
    clamped_limit = max(1, min(int(limit or 12), 50))
    raw_q = (query or "").strip()
    q_low = raw_q.lower()
    q_tokens = _TOKEN_RE.findall(q_low)

    if not q_low:
        pb = get_phrasebook(mode=active_mode, base_dir=base_dir)
        defaults = pb["starter_phrases"][:clamped_limit]
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "ok": True,
            "offline": True,
            "query": "",
            "mode": active_mode,
            "mode_label": _MODE_LABELS[active_mode],
            "total_matches": len(defaults),
            "matches": defaults,
            "elapsed_ms": elapsed_ms,
        }

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in enumerate(_PHRASES):
        sc = _score_phrase(item, q_low, q_tokens, active_mode)
        if sc > 0:
            entry = _public_entry(item, active_mode)
            entry["score"] = sc
            scored.append((sc, -idx, entry))

    scored.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
    matches = [entry for _sc, _neg, entry in scored[:clamped_limit]]
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "ok": True,
        "offline": True,
        "query": raw_q,
        "mode": active_mode,
        "mode_label": _MODE_LABELS[active_mode],
        "total_matches": len(scored),
        "matches": matches,
        "elapsed_ms": elapsed_ms,
    }
