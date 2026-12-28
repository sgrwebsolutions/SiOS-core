"""Unified 'Ask Anything' Instant Command Palette (ADR 0126).

100% local, fast, zero-jargon fuzzy search & launcher across all of SiOS:
- All human_orchestrator capabilities with friendly plain-English synonyms
- Pinned & discovered desktop apps (app_concierge)
- Saved Session Continuity moments (session_continuity)
- Custom Today Hub quick actions (smart_home_hub)
- Pinned Quick Notes titles (quick_notes)
- Interaction modes (Talk, Hybrid, Manual) and the 12 Control Center tabs

Adapts over time by boosting recently and frequently picked items stored in
SIOS_HOME/command_palette.json (0o600, atomic writes, secret-scrubbed, max 20 recents).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

MAX_RECENTS = 20
_STORE_FILENAME = "command_palette.json"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"sk-[A-Za-z0-9]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)(?:bearer\s+)[A-Za-z0-9._\-]{12,}"),
    re.compile(r"(?i)(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+"),
)

# Plain-English synonyms, starter prompts, Control Center tabs, and base priority
# for each human_orchestrator capability.
_CAPABILITY_META: dict[str, dict[str, Any]] = {
    "voice_comfort": {
        "title": "Voice, Comfort & Accessibility Studio",
        "subtitle": "Read your calm Spoken Daily Brief or adjust voice speed, text size, reduced motion, and high contrast",
        "tab": "models",
        "keywords": (
            "voice comfort",
            "spoken brief",
            "daily brief",
            "accessibility",
            "reduced motion",
            "high contrast",
            "text size",
            "make text bigger",
            "low vision",
        ),
        "cli_hint": "sios comfort --brief",
    },
    "mode_bridge": {
        "title": "Switch Talk / Hybrid / Manual Mode & Calm Helper",
        "subtitle": "Reversibly switch between Talk, Hybrid, and Manual modes or check calm struggle assistance",
        "prompt": "switch to hybrid mode",
        "tab": "comfort",
        "priority": 22,
        "cli_hint": "sios mode status",
        "keywords": [
            "talk mode",
            "hybrid mode",
            "manual mode",
            "mode switcher",
            "calm helper",
            "need a hand",
            "leave me alone",
            "use pc manually",
        ],
    },
    "boot_safety_sentinel": {
        "title": "Check boot & voice safety",
        "subtitle": "Run the 5-pillar read-only sentinel to verify boot, protected core, and voice readiness",
        "prompt": "check boot safety",
        "tab": "privacy",
        "priority": 24,
        "cli_hint": "sios sentinel status",
        "keywords": [
            "check boot safety",
            "am i safe to reboot",
            "boot safety sentinel",
            "voice safety",
            "protected core",
        ],
    },
    "self_improvement_audit_log": {
        "title": "Self-improvement audit log",
        "subtitle": "Inspect and SHA-256 verify the 6-stage self-improvement ledger",
        "prompt": "show self-improvement audit log",
        "tab": "privacy",
        "priority": 23,
        "cli_hint": "sios sentinel ledger",
        "keywords": [
            "show self-improvement audit log",
            "self-improvement audit log",
            "verify improvement ledger",
            "audit ledger",
            "sha256 chain",
        ],
    },
    "old_os_migration": {
        "title": "Import files from my old OS (optional)",
        "subtitle": "Preview safe files from Windows, macOS, Linux, or an external drive — skip anytime, zero secrets copied",
        "prompt": "import files from my old os",
        "tab": "backup",
        "priority": 24,
        "cli_hint": "sios migrate status",
        "keywords": [
            "import files from my old os",
            "bring my windows files over",
            "skip old os import",
            "old os migration",
            "optional import",
            "migrate files",
        ],
    },
    "model_lifecycle_fit": {
        "title": "Best local AI for my PC",
        "subtitle": "See the optimal local AI model for your RAM, CPU, and GPU with guaranteed headroom",
        "prompt": "best local model for my pc",
        "tab": "models",
        "priority": 25,
        "cli_hint": "sios model-fit status",
        "keywords": [
            "best local ai for my pc",
            "best local model for my pc",
            "upgrade my local ai",
            "model fit",
            "ram headroom",
            "local model lifecycle",
        ],
    },
    "model_knowledge_transfer": {
        "title": "Transfer my AI knowledge",
        "subtitle": "Export a SHA-256 verified, secret-free local knowledge bundle before upgrading your AI model",
        "prompt": "transfer my ai knowledge",
        "tab": "models",
        "priority": 26,
        "cli_hint": "sios model-fit bundle",
        "keywords": [
            "transfer my ai knowledge",
            "knowledge bundle",
            "zero loss transfer",
            "verify knowledge bundle",
            "upgrade local model",
        ],
    },
    "app_goal_concierge": {
        "title": "Ask for an app or game",
        "subtitle": "Describe an app, game, or plain-English task for hardware-honest guidance and a calm ready-to-open handoff",
        "prompt": "I want to edit a video",
        "tab": "apps",
        "priority": 24,
        "cli_hint": "sios want edit a video",
        "keywords": [
            "ask for an app",
            "ask for a game",
            "app goal concierge",
            "i want to play",
            "edit a video",
            "edit photos",
            "make music",
            "hardware fit",
        ],
    },
    "offline_catchup_plan": {
        "title": "Offline catch-up plan",
        "subtitle": "Review queued requests from weeks offline in calm preview-only mode (nothing auto-runs)",
        "prompt": "offline catch up",
        "tab": "backup",
        "priority": 23,
        "cli_hint": "sios catchup status",
        "keywords": [
            "offline catch up",
            "offline catch-up plan",
            "what did i queue offline",
            "weeks offline",
            "catch-up queue",
            "deferred requests",
        ],
    },
    "weekly_privacy_receipt": {
        "title": "Weekly privacy receipt",
        "subtitle": "Generate and SHA-256 verify a local-only weekly privacy receipt from real on-disk facts",
        "prompt": "weekly privacy receipt",
        "tab": "privacy",
        "priority": 22,
        "cli_hint": "sios privacy-receipt --verify",
        "keywords": [
            "weekly privacy receipt",
            "prove my privacy",
            "verify privacy receipt",
            "sha256 privacy",
            "zero telemetry",
        ],
    },
    "continuity_resume": {
        "title": "Pick up where I left off",
        "subtitle": "Preview safe recent work items and inspect your transparent 7-day local rhythm (one-click forget/reset)",
        "prompt": "pick up where I left off",
        "tab": "memory",
        "priority": 24,
        "cli_hint": "sios resume",
        "keywords": [
            "pick up where i left off",
            "resume",
            "continuity",
            "what was i doing",
            "recent work",
            "7-day rhythm",
            "local adaptation",
            "what have you learned",
            "forget",
        ],
    },
    "open_anything": {
        "title": "Open any file (.exe, .dmg, .AppImage)",
        "subtitle": "Try native Linux first, plan Wine/Proton or safe extraction second, and always keep a manual option",
        "prompt": "open setup.exe",
        "tab": "apps",
        "priority": 23,
        "cli_hint": "sios open-any setup.exe",
        "keywords": [
            "open anything",
            "exe",
            "msi",
            "dmg",
            "pkg",
            "appimage",
            "deb",
            "wine",
            "proton",
            "installer",
            "windows app",
            "mac file",
        ],
    },
    "hardware_preflight": {
        "title": "Check laptop & dual-boot readiness",
        "subtitle": "Read-only, zero-sudo check of CPU, UEFI/Secure Boot, Windows/BitLocker, battery, disk space, and Wi-Fi/GPU/audio",
        "prompt": "check my hardware before installing",
        "tab": "health",
        "priority": 21,
        "cli_hint": "sios preflight",
        "keywords": [
            "preflight",
            "pre-flight",
            "hardware",
            "dual boot",
            "dual-boot",
            "windows",
            "bitlocker",
            "secure boot",
            "laptop",
            "will sios work",
            "ready for sios",
        ],
    },
    "self_repair": {
        "title": "Safe Local Self-Repair & Recovery Engine",
        "prompt": "run self repair",
        "tab": "health",
        "priority": 20,
        "keywords": [
            "self repair",
            "self-repair",
            "fix permissions",
            "recover settings",
            "diagnose my sios",
            "broken settings",
            "corrupt json",
        ],
    },
    "personal_backup": {
        "title": "Personal OS Backup & Safe Restore (Take My SiOS With Me)",
        "prompt": "list my backups",
        "tab": "rewind",
        "priority": 19,
        "keywords": [
            "backup",
            "take my sios with me",
            "restore backup",
            "personal backup",
            "verify backup",
            "save my sios",
            "export sios",
        ],
    },
    "local_ai_advisor": {
        "title": "Local AI Readiness, Hardware Fit & Knowledge Continuity",
        "prompt": "check ai readiness",
        "tab": "models",
        "priority": 18,
        "keywords": [
            "local ai",
            "model readiness",
            "ai profile",
            "knowledge continuity",
            "hardware fit",
            "which model fits",
            "ollama",
            "voice",
        ],
    },
    "trust_center": {
        "title": "Trust & Privacy Proof Center + Offline Lockdown",
        "prompt": "show trust proof",
        "tab": "privacy",
        "priority": 18,
        "keywords": [
            "trust",
            "trust proof",
            "privacy proof",
            "prove my privacy",
            "offline lockdown",
            "lockdown",
            "sha256",
            "permissions",
            "0o600",
            "secret hygiene",
            "core integrity",
        ],
    },
    "personal_recipes": {
        "title": "Personal Plain-English Recipes & Workflows",
        "prompt": "show personal recipes",
        "tab": "memory",
        "priority": 20,
        "keywords": ["recipe", "recipes", "workflow", "workflows", "routine", "morning brief", "deep work", "game readiness"],
    },
    "command_palette": {
        "title": "Ask Anything Command Palette",
        "prompt": "open command palette",
        "tab": "health",
        "priority": 14,
        "keywords": ["palette", "search", "find", "action", "command", "launcher", "ctrl+k", "ask"],
    },
    "smart_home_hub": {
        "title": "What Do You Want to Do Today?",
        "prompt": "what should I do today",
        "tab": "health",
        "priority": 22,
        "keywords": ["today", "home", "hub", "start", "suggest", "assist", "hybrid", "daily", "morning"],
    },
    "session_continuity": {
        "title": "Pick Up Where I Left Off",
        "prompt": "where did I leave off",
        "tab": "rewind",
        "priority": 21,
        "keywords": ["resume", "continuity", "moment", "session", "left off", "continue", "restore"],
    },
    "app_concierge": {
        "title": "Run Any App or Game (App Concierge)",
        "prompt": "what apps are ready",
        "tab": "apps",
        "priority": 20,
        "keywords": ["app", "game", "cyberpunk", "proton", "wine", "exe", "dmg", "windows", "play", "install", "run"],
    },
    "pdf_merge": {
        "title": "Merge or Split PDFs",
        "prompt": "merge my pdfs",
        "tab": "files",
        "priority": 18,
        "keywords": ["pdf", "merge", "split", "combine", "join", "document", "pages"],
    },
    "archive_extract": {
        "title": "Unzip or Compress Archives",
        "prompt": "extract archive.zip",
        "tab": "files",
        "priority": 16,
        "keywords": ["zip", "unzip", "tar", "archive", "extract", "compress", "unpack", "rar"],
    },
    "rewind_hub": {
        "title": "Undo / Rewind Hub",
        "prompt": "show my rewind timeline",
        "tab": "rewind",
        "priority": 19,
        "keywords": ["undo", "rewind", "rollback", "mistake", "restore", "history", "checkpoint", "time"],
    },
    "power_startup": {
        "title": "Battery, Thermals & Startup Speed",
        "prompt": "check battery and startup speed",
        "tab": "ants",
        "priority": 17,
        "keywords": ["slow", "battery", "thermal", "fan", "hot", "overheating", "startup", "boot", "power", "speed"],
    },
    "os_checkup": {
        "title": "PC Health & Safety Checkup",
        "prompt": "run pc health checkup",
        "tab": "health",
        "priority": 18,
        "keywords": ["health", "checkup", "diagnostic", "privacy", "security", "status", "ok", "disk"],
    },
    "focus_start": {
        "title": "Start Focus Shield (Mute Distractions)",
        "prompt": "start a 25 minute focus session",
        "tab": "rewind",
        "priority": 17,
        "keywords": ["focus", "pomodoro", "dnd", "mute", "distractions", "timer", "deep work", "concentrate"],
    },
    "focus_status": {
        "title": "Focus Shield Status",
        "prompt": "check focus status",
        "tab": "rewind",
        "priority": 12,
        "keywords": ["focus", "timer", "status", "quiet"],
    },
    "quick_notes": {
        "title": "Quick Notes & Reminders",
        "prompt": "show my notes",
        "tab": "memory",
        "priority": 16,
        "keywords": ["note", "notes", "reminder", "todo", "jot", "pin", "list"],
    },
    "duplicate_scan": {
        "title": "Find Duplicate Files",
        "prompt": "find duplicate files",
        "tab": "files",
        "priority": 15,
        "keywords": ["duplicate", "duplicates", "copies", "space", "storage", "disk", "free"],
    },
    "storage_cleanup": {
        "title": "Clean Up Storage & Downloads",
        "prompt": "clean up my downloads",
        "tab": "files",
        "priority": 15,
        "keywords": ["clean", "cleanup", "storage", "trash", "cache", "downloads", "space", "full"],
    },
    "batch_rename": {
        "title": "Batch Rename Files",
        "prompt": "batch rename my files",
        "tab": "files",
        "priority": 14,
        "keywords": ["rename", "filenames", "batch", "organize", "clean names"],
    },
    "image_tools": {
        "title": "Photo & Image Resize / Inspect",
        "prompt": "inspect my photos",
        "tab": "files",
        "priority": 14,
        "keywords": ["photo", "photos", "image", "picture", "resize", "crop", "png", "jpg", "webp"],
    },
    "file_convert": {
        "title": "Convert Files & Formats",
        "prompt": "convert file format",
        "tab": "files",
        "priority": 14,
        "keywords": ["convert", "format", "png", "jpg", "markdown", "csv", "json", "html", "pdf"],
    },
    "doc_reader": {
        "title": "Read Any Document (DOCX / PDF / MD)",
        "prompt": "read document",
        "tab": "files",
        "priority": 13,
        "keywords": ["doc", "docx", "document", "read", "open", "office", "word", "text"],
    },
    "clipboard_search": {
        "title": "Search Clipboard History",
        "prompt": "search my clipboard",
        "tab": "games-devices",
        "priority": 13,
        "keywords": ["clipboard", "copy", "paste", "copied", "history"],
    },
    "calculator": {
        "title": "Quick Calculator & Unit Converter",
        "prompt": "calculate 15% of 240",
        "tab": "health",
        "priority": 12,
        "keywords": ["calc", "calculator", "math", "unit", "convert", "percent", "km", "miles"],
    },
    "habits_summary": {
        "title": "Daily Habits & Routines",
        "prompt": "show my habits",
        "tab": "memory",
        "priority": 12,
        "keywords": ["habit", "habits", "routine", "memory", "adapt", "pet"],
    },
    "privacy_status": {
        "title": "Privacy & Local-Only Proof",
        "prompt": "prove my privacy on Ants",
        "tab": "privacy",
        "priority": 16,
        "keywords": ["privacy", "local", "ants", "telemetry", "offline", "proof", "kernel", "private"],
    },
    "backup_status": {
        "title": "Backup & Offline Queue Status",
        "prompt": "check my backup status",
        "tab": "backup",
        "priority": 13,
        "keywords": ["backup", "sync", "phone", "offline", "queue", "snapshot"],
    },
}

_INTERACTION_MODES: tuple[dict[str, Any], ...] = (
    {
        "id": "mode:talk",
        "kind": "mode",
        "mode": "talk",
        "title": "Talk Mode (Pure Natural Language)",
        "subtitle": "Just ask in plain English — SiOS handles the details",
        "prompt": "",
        "tab": "",
        "priority": 11,
        "keywords": ["talk", "mode", "voice", "chat", "natural", "simple", "beginner"],
    },
    {
        "id": "mode:hybrid",
        "kind": "mode",
        "mode": "hybrid",
        "title": "Hybrid Mode (Guided Co-Pilot)",
        "subtitle": "Do it yourself with 'Is this what you wanted to do?' help",
        "prompt": "",
        "tab": "",
        "priority": 11,
        "keywords": ["hybrid", "mode", "assist", "guided", "copilot", "helper"],
    },
    {
        "id": "mode:manual",
        "kind": "mode",
        "mode": "manual",
        "title": "Manual Mode (Classic Desktop Control)",
        "subtitle": "Full manual control with SiOS quietly standing by",
        "prompt": "",
        "tab": "",
        "priority": 10,
        "keywords": ["manual", "mode", "classic", "desktop", "power user", "hands-on"],
    },
)

_CONTROL_CENTER_TABS: tuple[dict[str, Any], ...] = (
    {"tab": "health", "title": "Health & Activity", "keywords": ["health", "activity", "watchdog", "today", "comfort"]},
    {"tab": "privacy", "title": "Privacy & Kernel", "keywords": ["privacy", "kernel", "manifest", "trust", "security"]},
    {"tab": "apps", "title": "Local Apps", "keywords": ["apps", "concierge", "forge", "software", "programs"]},
    {"tab": "ants", "title": "Ants & Power", "keywords": ["ants", "power", "battery", "thermal", "startup", "slow"]},
    {"tab": "files", "title": "Files", "keywords": ["files", "pdf", "zip", "duplicate", "rename", "photo", "convert"]},
    {"tab": "rewind", "title": "Rewind & Focus", "keywords": ["rewind", "undo", "focus", "continuity", "workspace", "resume"]},
    {"tab": "models", "title": "Models & Voice", "keywords": ["models", "brain", "llm", "voice", "hardware", "gpu"]},
    {"tab": "backup", "title": "Backup & Phone", "keywords": ["backup", "phone", "offline", "import", "sync"]},
    {"tab": "memory", "title": "Memory & Habits", "keywords": ["memory", "notes", "habits", "personal", "remember"]},
    {"tab": "self-improve", "title": "Self-Improve", "keywords": ["self-improve", "updates", "upgrade", "helper", "improve"]},
    {"tab": "games-devices", "title": "Games & Devices", "keywords": ["games", "proton", "cyberpunk", "devices", "clipboard", "usb"]},
    {"tab": "profiles", "title": "Profiles & Access", "keywords": ["profiles", "family", "access", "accessibility", "user"]},
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _resolve_root(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _store_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_root(sios_home) / _STORE_FILENAME


def _scrub_text(value: Any, max_len: int = 160) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    text = re.sub(r"\s+", " ", text)
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[redacted]", text)
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _default_store() -> dict[str, Any]:
    return {"version": 1, "recents": [], "updated_at": _now_iso()}


def _load_store(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _store_path(sios_home)
    if not path.is_file():
        return _default_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_store()
        recents = raw.get("recents")
        if not isinstance(recents, list):
            recents = []
        cleaned: list[dict[str, Any]] = []
        for entry in recents[:MAX_RECENTS]:
            if not isinstance(entry, dict):
                continue
            item_id = _scrub_text(entry.get("item_id"), max_len=96)
            if not item_id:
                continue
            cleaned.append(
                {
                    "item_id": item_id,
                    "title": _scrub_text(entry.get("title"), max_len=96),
                    "prompt": _scrub_text(entry.get("prompt"), max_len=160),
                    "count": max(1, int(entry.get("count") or 1)),
                    "last_used": str(entry.get("last_used") or _now_iso()),
                }
            )
        return {"version": 1, "recents": cleaned, "updated_at": str(raw.get("updated_at") or _now_iso())}
    except (OSError, ValueError, TypeError):
        return _default_store()


def _save_store(store: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    root = _resolve_root(sios_home)
    root.mkdir(parents=True, exist_ok=True)
    path = root / _STORE_FILENAME
    store["updated_at"] = _now_iso()
    payload = json.dumps(store, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".command_palette_", suffix=".tmp", dir=str(root))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(path))
        os.chmod(path, 0o600)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def record_palette_pick(
    item_id: str,
    title: str = "",
    prompt: str = "",
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Record a picked palette item so future searches adapt to the user's habits."""
    clean_id = _scrub_text(item_id, max_len=96)
    if not clean_id:
        return {"ok": False, "error": "empty_item_id"}
    clean_title = _scrub_text(title, max_len=96)
    clean_prompt = _scrub_text(prompt, max_len=160)

    store = _load_store(sios_home)
    recents: list[dict[str, Any]] = list(store.get("recents") or [])
    existing: dict[str, Any] | None = None
    remaining: list[dict[str, Any]] = []
    for entry in recents:
        if entry.get("item_id") == clean_id:
            existing = entry
        else:
            remaining.append(entry)

    now = _now_iso()
    if existing is not None:
        updated = {
            "item_id": clean_id,
            "title": clean_title or str(existing.get("title") or clean_id),
            "prompt": clean_prompt or str(existing.get("prompt") or ""),
            "count": int(existing.get("count") or 1) + 1,
            "last_used": now,
        }
    else:
        updated = {
            "item_id": clean_id,
            "title": clean_title or clean_id,
            "prompt": clean_prompt,
            "count": 1,
            "last_used": now,
        }

    store["recents"] = [updated, *remaining][:MAX_RECENTS]
    _save_store(store, sios_home)
    return {"ok": True, "item": updated, "recent_count": len(store["recents"])}


def list_recent_picks(
    limit: int = 8,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return recently and frequently picked command palette items."""
    safe_limit = max(1, min(MAX_RECENTS, int(limit or 8)))
    store = _load_store(sios_home)
    recents = list(store.get("recents") or [])[:safe_limit]
    return {"ok": True, "count": len(recents), "recents": recents}


def _collect_capability_items() -> list[dict[str, Any]]:
    from sios.core.human_orchestrator import list_capabilities

    items: list[dict[str, Any]] = []
    caps_data = list_capabilities()
    for cap in caps_data.get("capabilities") or []:
        cap_id = str(cap.get("id") or "").strip()
        if not cap_id:
            continue
        meta = _CAPABILITY_META.get(cap_id, {})
        title = str(meta.get("title") or cap.get("label") or cap_id.replace("_", " ").title())
        subtitle = str(cap.get("summary") or cap.get("description") or "Built-in SiOS capability")
        prompt = str(meta.get("prompt") or cap.get("example") or title.lower())
        tab = str(meta.get("tab") or "health")
        keywords = list(meta.get("keywords") or []) + [cap_id, cap_id.replace("_", " ")]
        items.append(
            {
                "id": f"cap:{cap_id}",
                "kind": "capability",
                "title": title,
                "subtitle": subtitle,
                "prompt": prompt,
                "tab": tab,
                "priority": float(meta.get("priority", 12)),
                "keywords": keywords,
            }
        )
    return items


def _collect_app_items(sios_home: Path | str | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        from sios.core.app_concierge import list_pinned_apps

        pinned_res = list_pinned_apps(sios_home=sios_home)
        for app in (pinned_res.get("pinned") or [])[:12]:
            name = _scrub_text(app.get("name"), max_len=64)
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            cat = str(app.get("category") or "app")
            items.append(
                {
                    "id": f"app:pinned:{name.lower()}",
                    "kind": "app",
                    "title": f"Open {name}",
                    "subtitle": f"Pinned {cat} (App Concierge)",
                    "prompt": f"plan app {name}",
                    "tab": "apps",
                    "priority": 16.0,
                    "keywords": [name.lower(), "app", "pinned", cat.lower(), "open", "run"],
                }
            )
    except (ImportError, OSError, RuntimeError, ValueError):
        pass

    try:
        from sios.core.app_concierge import discover_installed_apps

        disc = discover_installed_apps()
        for app in (disc.get("apps") or [])[:20]:
            name = _scrub_text(app.get("name"), max_len=64)
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            cat = str(app.get("category") or "desktop app")
            items.append(
                {
                    "id": f"app:installed:{name.lower()}",
                    "kind": "app",
                    "title": name,
                    "subtitle": f"Installed {cat}",
                    "prompt": f"plan app {name}",
                    "tab": "apps",
                    "priority": 9.0,
                    "keywords": [name.lower(), "app", "installed", cat.lower(), "open", "run"],
                }
            )
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    return items


def _collect_moment_items(sios_home: Path | str | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        from sios.core.session_continuity import list_moments

        res = list_moments(limit=8, sios_home=sios_home)
        for m in (res.get("moments") or [])[:8]:
            mid = _scrub_text(m.get("id"), max_len=48)
            label = _scrub_text(m.get("label") or "Saved Moment", max_len=64)
            mode = str(m.get("mode") or "talk")
            ws = str(m.get("workspace") or "")
            subtitle = f"Saved work moment ({mode}" + (f" · {ws})" if ws else ")")
            if not mid:
                continue
            items.append(
                {
                    "id": f"moment:{mid}",
                    "kind": "moment",
                    "title": f"Resume: {label}",
                    "subtitle": subtitle,
                    "prompt": "where did I leave off",
                    "tab": "rewind",
                    "priority": 15.0,
                    "keywords": ["resume", "moment", "continuity", "session", label.lower(), ws.lower()],
                }
            )
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    return items


def _collect_quick_action_items(sios_home: Path | str | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    hub_path = _resolve_root(sios_home) / "smart_home_hub.json"
    if not hub_path.is_file():
        return items
    try:
        raw = json.loads(hub_path.read_text(encoding="utf-8"))
        actions = raw.get("quick_actions") if isinstance(raw, dict) else []
        if not isinstance(actions, list):
            return items
        for qa in actions[:10]:
            if not isinstance(qa, dict):
                continue
            qid = _scrub_text(qa.get("id"), max_len=48)
            title = _scrub_text(qa.get("title"), max_len=72)
            prompt = _scrub_text(qa.get("prompt"), max_len=140)
            if not qid or not title:
                continue
            items.append(
                {
                    "id": f"quick_action:{qid}",
                    "kind": "quick_action",
                    "title": title,
                    "subtitle": "Pinned Today Hub quick action",
                    "prompt": prompt or title,
                    "tab": "health",
                    "priority": 17.0,
                    "keywords": ["today", "quick action", "pinned", title.lower(), prompt.lower()],
                }
            )
    except (OSError, ValueError, TypeError):
        pass
    return items


def _collect_recipe_items(sios_home: Path | str | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        from sios.core.personal_recipes import list_recipes

        res = list_recipes(sios_home=sios_home)
        for rec in (res.get("recipes") or [])[:34]:
            rid = _scrub_text(rec.get("id"), max_len=48)
            name = _scrub_text(rec.get("name"), max_len=72)
            desc = _scrub_text(rec.get("description") or rec.get("prompt"), max_len=140)
            prompt = _scrub_text(rec.get("prompt"), max_len=160)
            if not rid or not name:
                continue
            is_builtin = bool(rec.get("builtin"))
            prefix = "Built-in recipe" if is_builtin else "Custom recipe"
            items.append(
                {
                    "id": f"recipe:{rid}",
                    "kind": "recipe",
                    "title": name,
                    "subtitle": f"{prefix}: {desc}" if desc else prefix,
                    "prompt": f"run recipe {name}",
                    "tab": "memory",
                    "priority": 19.0 if is_builtin else 18.0,
                    "keywords": ["recipe", "workflow", "routine", rid, name.lower(), prompt.lower()],
                }
            )
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    return items


def _collect_note_items(sios_home: Path | str | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        from sios.core.quick_notes import list_notes

        res = list_notes(sios_home=sios_home)
        for note in (res.get("notes") or []):
            if not note.get("pinned") or note.get("done"):
                continue
            nid = _scrub_text(note.get("id"), max_len=48)
            text = _scrub_text(note.get("text"), max_len=64)
            if not nid or not text:
                continue
            items.append(
                {
                    "id": f"note:{nid}",
                    "kind": "note",
                    "title": text,
                    "subtitle": "Pinned Quick Note",
                    "prompt": "show my notes",
                    "tab": "memory",
                    "priority": 14.0,
                    "keywords": ["note", "pinned", "reminder", text.lower()],
                }
            )
            if len(items) >= 8:
                break
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    return items


def _collect_static_items() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [dict(m) for m in _INTERACTION_MODES]
    for tab in _CONTROL_CENTER_TABS:
        items.append(
            {
                "id": f"tab:{tab['tab']}",
                "kind": "tab",
                "title": f"Tab: {tab['title']}",
                "subtitle": "Open Control Center tab",
                "prompt": "",
                "tab": tab["tab"],
                "priority": 8.0,
                "keywords": ["tab", "control center", tab["tab"], *tab["keywords"]],
            }
        )
    return items


def _build_recent_boost_map(recents: list[dict[str, Any]]) -> dict[str, float]:
    boosts: dict[str, float] = {}
    for idx, entry in enumerate(recents):
        item_id = str(entry.get("item_id") or "")
        if not item_id:
            continue
        count = max(1, int(entry.get("count") or 1))
        recency = max(2.0, 14.0 - idx * 1.2)
        boosts[item_id] = round(min(45.0, count * 6.0 + recency), 2)
    return boosts


def _score_item(item: dict[str, Any], query: str, recent_boost: float) -> float:
    q = query.strip().lower()
    if not q:
        return round(float(item.get("priority", 10.0)) + recent_boost * 2.5, 2)

    title = str(item.get("title") or "").lower()
    subtitle = str(item.get("subtitle") or "").lower()
    prompt = str(item.get("prompt") or "").lower()
    item_id = str(item.get("id") or "").lower()
    keywords = [str(k).lower() for k in (item.get("keywords") or [])]
    haystack = " ".join([title, subtitle, prompt, item_id, *keywords])

    score = 0.0
    if q == title or q == item_id or q in keywords:
        score += 120.0
    elif title.startswith(q):
        score += 92.0
    elif q in title:
        score += 68.0
    elif any(k.startswith(q) for k in keywords):
        score += 62.0
    elif any(q in k for k in keywords):
        score += 50.0
    elif q in haystack:
        score += 38.0

    tokens = [t for t in re.split(r"[^a-z0-9+]+", q) if t]
    if tokens:
        matched = sum(1 for t in tokens if t in haystack)
        if matched == len(tokens):
            score += 42.0
        elif matched > 0:
            score += 24.0 * (matched / len(tokens))

    if score == 0.0:
        best_ratio = max(
            SequenceMatcher(None, q, title).ratio(),
            max((SequenceMatcher(None, q, k).ratio() for k in keywords), default=0.0),
        )
        if best_ratio >= 0.52:
            score = round(best_ratio * 36.0, 2)

    if score <= 0.0:
        return 0.0
    return round(score + recent_boost + float(item.get("priority", 10.0)) * 0.2, 2)


def search_palette(
    query: str = "",
    limit: int = 12,
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Search across all SiOS capabilities, apps, moments, quick actions, notes, modes, and tabs."""
    safe_limit = max(1, min(30, int(limit or 12)))
    clean_query = _scrub_text(query, max_len=120)
    store = _load_store(sios_home)
    recents = list(store.get("recents") or [])
    boosts = _build_recent_boost_map(recents)

    top_priority_items: list[dict[str, Any]] = [
        {
            "id": "quick:undo_last_change",
            "kind": "action",
            "title": "Undo last change",
            "subtitle": "Preview and safely undo your most recent file or setting change",
            "prompt": "undo my last change",
            "tab": "rewind",
            "priority": 22.0,
            "keywords": [
                "undo",
                "undo last change",
                "undo last",
                "rewind",
                "restore",
                "get file back",
                "recover file",
                "accidentally deleted",
                "oops",
            ],
        },
    ]
    catalog: list[dict[str, Any]] = [
        *top_priority_items,
        *_collect_capability_items(),
        *_collect_app_items(sios_home),
        *_collect_moment_items(sios_home),
        *_collect_recipe_items(sios_home),
        *_collect_quick_action_items(sios_home),
        *_collect_note_items(sios_home),
        *_collect_static_items(),
    ]

    scored: list[dict[str, Any]] = []
    for item in catalog:
        rb = boosts.get(str(item["id"]), 0.0)
        sc = _score_item(item, clean_query, rb)
        if clean_query and sc <= 0.0:
            continue
        out: dict[str, Any] = {
            "id": str(item["id"]),
            "kind": str(item["kind"]),
            "title": str(item["title"]),
            "subtitle": str(item["subtitle"]),
            "prompt": str(item.get("prompt") or ""),
            "tab": str(item.get("tab") or ""),
            "score": sc,
            "recent_boost": rb,
        }
        if item.get("mode"):
            out["mode"] = str(item["mode"])
        scored.append(out)

    scored.sort(key=lambda r: (-float(r["score"]), -float(r["recent_boost"]), str(r["title"]).lower()))
    results = scored[:safe_limit]
    return {
        "ok": True,
        "query": clean_query,
        "total_indexed": len(catalog),
        "count": len(results),
        "recent_count": len(recents),
        "items": results,
    }
