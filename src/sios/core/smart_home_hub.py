"""Context-Aware 'What Do You Want to Do Today?' Smart Home Hub & Hybrid Assist (ADR 0125).

Synthesizes local work moments, Focus Shield status, pinned Quick Notes, pinned Apps,
personal habits, lightweight battery/thermal/startup pulse, and user-pinned custom quick
actions into adaptive plain-English daily action cards, plus Hybrid/Manual-mode
"Is this what you wanted to do?" preview-first guidance.

Design & Safety Invariants:
- 100% local, zero cloud, zero telemetry, zero sudo, zero shell=True, zero eval/exec.
- Privacy-first store at SIOS_HOME/smart_home_hub.json with atomic 0o600 writes.
- Secret-pattern scrubbing on custom quick action titles and prompts.
- Strictly preview-first: build_today_hub and suggest_hybrid_assist NEVER execute mutations.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_QUICK_ACTIONS = 20
MAX_DISMISSED_IDS = 50
MAX_CARDS = 6

_VALID_MODES = ("hybrid", "manual", "talk")

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{16,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{12,}", re.IGNORECASE),
    re.compile(r"(?:password|passwd|secret|api[_-]?key|token)\s*[=:]\s*\S+", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _resolve_root(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser()
    env_home = os.environ.get("SIOS_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".sios"


def _store_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_root(sios_home) / "smart_home_hub.json"


def _scrub_text(value: Any, max_len: int = 160) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text)
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[redacted]", text)
    return text[:max_len].strip()


def _default_store() -> dict[str, Any]:
    return {
        "version": 1,
        "quick_actions": [],
        "dismissed_ids": [],
    }


def _load_store(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _store_path(sios_home)
    if not path.is_file():
        return _default_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_store()
    except (OSError, ValueError):
        return _default_store()

    actions_raw = raw.get("quick_actions")
    actions: list[dict[str, str]] = []
    if isinstance(actions_raw, list):
        for item in actions_raw[:MAX_QUICK_ACTIONS]:
            if isinstance(item, dict) and item.get("id") and item.get("title") and item.get("prompt"):
                actions.append(
                    {
                        "id": str(item["id"])[:48],
                        "title": _scrub_text(item["title"], 80),
                        "prompt": _scrub_text(item["prompt"], 200),
                        "created_at": str(item.get("created_at") or ""),
                    }
                )

    dismissed_raw = raw.get("dismissed_ids")
    dismissed: list[str] = []
    if isinstance(dismissed_raw, list):
        seen: set[str] = set()
        for cid in dismissed_raw:
            clean = re.sub(r"[^a-zA-Z0-9_.:-]", "", str(cid or ""))[:64]
            if clean and clean not in seen:
                seen.add(clean)
                dismissed.append(clean)
            if len(dismissed) >= MAX_DISMISSED_IDS:
                break

    return {
        "version": 1,
        "quick_actions": actions,
        "dismissed_ids": dismissed,
    }


def _save_store(store: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    root = _resolve_root(sios_home)
    root.mkdir(parents=True, exist_ok=True)
    target = root / "smart_home_hub.json"
    payload = json.dumps(store, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".smart_home_hub_", suffix=".tmp", dir=str(root))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def add_quick_action(
    title: str,
    prompt: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Pin a custom plain-English quick action to the Today Hub (max 20, 0o600 atomic write)."""
    clean_title = _scrub_text(title, 80)
    clean_prompt = _scrub_text(prompt, 200)
    if not clean_title:
        return {"ok": False, "error": "invalid_title", "message": "Provide a short title for the quick action."}
    if not clean_prompt:
        return {"ok": False, "error": "invalid_prompt", "message": "Provide a plain-English prompt for the quick action."}

    store = _load_store(sios_home)
    actions: list[dict[str, str]] = list(store["quick_actions"])
    if len(actions) >= MAX_QUICK_ACTIONS:
        return {
            "ok": False,
            "error": "limit_reached",
            "message": f"You can pin up to {MAX_QUICK_ACTIONS} custom quick actions.",
        }

    action = {
        "id": f"qa_{uuid.uuid4().hex[:10]}",
        "title": clean_title,
        "prompt": clean_prompt,
        "created_at": _now_iso(),
    }
    actions.insert(0, action)
    store["quick_actions"] = actions[:MAX_QUICK_ACTIONS]
    _save_store(store, sios_home)
    return {
        "ok": True,
        "action": action,
        "count": len(store["quick_actions"]),
        "message": f"Pinned quick action '{clean_title}'.",
    }


def remove_quick_action(
    action_id: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Remove a user-pinned quick action by id."""
    clean_id = str(action_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "invalid_id", "message": "Provide a quick action id to remove."}

    store = _load_store(sios_home)
    before = list(store["quick_actions"])
    after = [a for a in before if a.get("id") != clean_id]
    if len(after) == len(before):
        return {"ok": False, "error": "not_found", "message": f"Quick action '{clean_id}' not found."}

    store["quick_actions"] = after
    _save_store(store, sios_home)
    return {
        "ok": True,
        "removed_id": clean_id,
        "count": len(after),
        "message": "Removed quick action.",
    }


def dismiss_card(
    card_id: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Dismiss a Today Hub suggestion card locally (max 50 tracked)."""
    clean_id = re.sub(r"[^a-zA-Z0-9_.:-]", "", str(card_id or ""))[:64]
    if not clean_id:
        return {"ok": False, "error": "invalid_card_id", "message": "Provide a valid card id to dismiss."}

    store = _load_store(sios_home)
    dismissed: list[str] = list(store["dismissed_ids"])
    if clean_id not in dismissed:
        dismissed.insert(0, clean_id)
    store["dismissed_ids"] = dismissed[:MAX_DISMISSED_IDS]
    _save_store(store, sios_home)
    return {
        "ok": True,
        "dismissed_id": clean_id,
        "dismissed_count": len(store["dismissed_ids"]),
        "message": f"Dismissed suggestion '{clean_id}'. You can reset dismissed suggestions anytime.",
    }


def reset_dismissed_cards(sios_home: Path | str | None = None) -> dict[str, Any]:
    """Restore all dismissed Today Hub suggestion cards."""
    store = _load_store(sios_home)
    prev = len(store["dismissed_ids"])
    store["dismissed_ids"] = []
    _save_store(store, sios_home)
    return {
        "ok": True,
        "cleared_count": prev,
        "message": "Restored all dismissed Today Hub suggestions.",
    }


def _collect_local_signals(
    root: Path,
    *,
    home_dir: Path | str | None = None,
    sys_root: Path | str | None = None,
    proc_root: Path | str | None = None,
) -> dict[str, Any]:
    signals: dict[str, Any] = {
        "has_moment": False,
        "latest_moment_label": "",
        "latest_moment_workspace": "",
        "focus_active": False,
        "focus_label": "",
        "focus_remaining": "",
        "notes_open": 0,
        "notes_pinned": 0,
        "pinned_apps_count": 0,
        "pinned_apps": [],
        "habits_count": 0,
        "habits_enabled": 0,
        "power_headline": "",
        "battery_verdict": "Unknown",
        "thermal_verdict": "Unknown",
        "startup_count": 0,
    }

    try:
        from sios.core.session_continuity import get_resume_brief

        brief = get_resume_brief(sios_home=root)
        if brief.get("has_moment") and isinstance(brief.get("latest"), dict):
            latest = brief["latest"]
            signals["has_moment"] = True
            signals["latest_moment_label"] = str(latest.get("label") or "Last work moment")
            signals["latest_moment_workspace"] = str(latest.get("workspace") or "")
    except Exception:
        pass

    try:
        from sios.core.focus_shield import get_focus_status

        focus = get_focus_status(sios_home=root)
        if focus.get("active"):
            signals["focus_active"] = True
            signals["focus_label"] = str(focus.get("label") or "Deep Focus")
            signals["focus_remaining"] = str(focus.get("remaining_human") or "")
    except Exception:
        pass

    try:
        from sios.core.quick_notes import list_notes

        notes = list_notes(sios_home=root)
        signals["notes_open"] = int(notes.get("open_count") or 0)
        signals["notes_pinned"] = int(notes.get("pinned_count") or 0)
    except Exception:
        pass

    try:
        from sios.core.app_concierge import list_pinned_apps

        apps = list_pinned_apps(sios_home=root)
        pinned = list(apps.get("pinned") or [])
        signals["pinned_apps_count"] = len(pinned)
        signals["pinned_apps"] = [
            str(a.get("name") or "") for a in pinned[:5] if isinstance(a, dict) and a.get("name")
        ]
    except Exception:
        pass

    try:
        from sios.core.human_habits import list_habits

        habits = list_habits(base_dir=root)
        signals["habits_count"] = int(habits.get("count") or 0)
        signals["habits_enabled"] = int(habits.get("enabled_count") or 0)
    except Exception:
        pass

    try:
        from sios.core.power_startup import get_power_startup_report

        power = get_power_startup_report(
            sys_root=sys_root,
            home_dir=home_dir,
            proc_root=proc_root,
        )
        signals["power_headline"] = str(power.get("headline") or "")
        signals["battery_verdict"] = str((power.get("battery") or {}).get("verdict") or "Unknown")
        signals["thermal_verdict"] = str((power.get("thermals") or {}).get("verdict") or "Unknown")
        signals["startup_count"] = int((power.get("startup") or {}).get("autostart_enabled_count") or 0)
    except Exception:
        pass

    return signals


def _build_candidate_cards(
    signals: dict[str, Any],
    quick_actions: list[dict[str, str]],
) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []

    for qa in quick_actions:
        cards.append(
            {
                "id": qa["id"],
                "title": qa["title"],
                "subtitle": f"Pinned shortcut: {qa['prompt']}",
                "suggested_prompt": qa["prompt"],
                "capability": "human_orchestrator",
                "mutating": False,
                "source": "custom",
            }
        )

    if signals["has_moment"]:
        ws = signals["latest_moment_workspace"]
        sub = f"Resume '{signals['latest_moment_label']}'" + (f" ({ws})" if ws else "")
        cards.append(
            {
                "id": "resume_moment",
                "title": "Pick up where you left off",
                "subtitle": sub,
                "suggested_prompt": "where did I leave off",
                "capability": "session_continuity",
                "mutating": False,
                "source": "continuity",
            }
        )

    power_urgent = (
        signals["thermal_verdict"] == "Hot"
        or signals["battery_verdict"] == "Aging"
        or signals["startup_count"] > 5
    )
    if power_urgent and signals["power_headline"]:
        cards.append(
            {
                "id": "power_health",
                "title": "Check PC power & thermals",
                "subtitle": signals["power_headline"],
                "suggested_prompt": "check my battery and startup speed",
                "capability": "power_startup",
                "mutating": False,
                "source": "power",
            }
        )

    if signals["focus_active"]:
        rem = f" ({signals['focus_remaining']} left)" if signals["focus_remaining"] else ""
        cards.append(
            {
                "id": "focus_active",
                "title": f"Focus Shield active: {signals['focus_label']}",
                "subtitle": f"Distractions muted{rem}. Check status or wrap up anytime.",
                "suggested_prompt": "focus status",
                "capability": "focus_status",
                "mutating": False,
                "source": "focus",
            }
        )

    if signals["notes_pinned"] > 0 or signals["notes_open"] > 0:
        cards.append(
            {
                "id": "pinned_notes",
                "title": "Review your notes & reminders",
                "subtitle": f"{signals['notes_pinned']} pinned, {signals['notes_open']} open locally.",
                "suggested_prompt": "show my notes",
                "capability": "quick_notes",
                "mutating": False,
                "source": "notes",
            }
        )

    if signals["pinned_apps_count"] > 0:
        top_names = ", ".join(signals["pinned_apps"][:3])
        cards.append(
            {
                "id": "pinned_apps",
                "title": "Open your pinned apps",
                "subtitle": f"Ready favorites: {top_names}",
                "suggested_prompt": "what apps are ready",
                "capability": "app_concierge",
                "mutating": False,
                "source": "apps",
            }
        )

    if signals["habits_enabled"] > 0:
        cards.append(
            {
                "id": "daily_habits",
                "title": "Check your personal habits",
                "subtitle": f"{signals['habits_enabled']} active local habit(s) configured.",
                "suggested_prompt": "show my habits",
                "capability": "human_habits",
                "mutating": False,
                "source": "habits",
            }
        )

    if not power_urgent:
        cards.append(
            {
                "id": "power_health",
                "title": "Quick PC health & power pulse",
                "subtitle": signals["power_headline"] or "Check PC health, battery, and startup speed.",
                "suggested_prompt": "check my pc health and battery",
                "capability": "power_startup",
                "mutating": False,
                "source": "power",
            }
        )

    if not signals["focus_active"]:
        cards.append(
            {
                "id": "start_focus",
                "title": "Start a Focus Shield session",
                "subtitle": "Mute distractions for 25 minutes with automatic settings restore.",
                "suggested_prompt": "start focus for 25 minutes",
                "capability": "focus_status",
                "mutating": False,
                "source": "focus",
            }
        )

    fallbacks = [
        {
            "id": "rewind_hub",
            "title": "Undo or get a file back",
            "subtitle": "Preview your last change or recover an overwritten, moved, or deleted file safely.",
            "suggested_prompt": "undo my last change",
            "capability": "rewind_hub",
            "mutating": False,
            "source": "rewind",
        },
        {
            "id": "os_checkup",
            "title": "Why is my PC slow?",
            "subtitle": "Check what is slowing down your computer, storage, battery, and comfort in plain English.",
            "suggested_prompt": "why is my laptop so slow lately",
            "capability": "os_checkup",
            "mutating": False,
            "source": "health",
        },
        {
            "id": "app_concierge",
            "title": "Open an app or game",
            "subtitle": "Check what is installed or build a safe local launch plan for any app or game.",
            "suggested_prompt": "what apps are ready",
            "capability": "app_concierge",
            "mutating": False,
            "source": "apps",
        },
        {
            "id": "privacy_receipt",
            "title": "Verify local privacy proof",
            "subtitle": "Inspect your zero-telemetry posture and core integrity manifest.",
            "suggested_prompt": "check my privacy receipt",
            "capability": "privacy_receipt",
            "mutating": False,
            "source": "privacy",
        },
    ]
    existing_ids = {c["id"] for c in cards}
    for fb in fallbacks:
        if fb["id"] not in existing_ids:
            cards.append(fb)
            existing_ids.add(fb["id"])

    return cards


def _format_plain_brief(signals: dict[str, Any]) -> str:
    parts: list[str] = []
    if signals["has_moment"]:
        parts.append(f"You can pick up '{signals['latest_moment_label']}' right where you left off.")
    if signals["focus_active"]:
        rem = f" ({signals['focus_remaining']} left)" if signals["focus_remaining"] else ""
        parts.append(f"Focus Shield is active{rem}.")
    highlights: list[str] = []
    if signals["notes_pinned"] > 0:
        highlights.append(f"{signals['notes_pinned']} pinned note(s)")
    elif signals["notes_open"] > 0:
        highlights.append(f"{signals['notes_open']} open note(s)")
    if signals["pinned_apps_count"] > 0:
        highlights.append(f"{signals['pinned_apps_count']} pinned app(s)")
    if signals["habits_enabled"] > 0:
        highlights.append(f"{signals['habits_enabled']} active habit(s)")
    if highlights:
        parts.append("Local context ready: " + ", ".join(highlights) + ".")
    if not parts:
        return (
            "Everything is running quietly and locally. Pick a quick card below or tell SiOS "
            "what you want to do in plain English."
        )
    return " ".join(parts[:2])


def build_today_hub(
    sios_home: Path | str | None = None,
    *,
    home_dir: Path | str | None = None,
    sys_root: Path | str | None = None,
    proc_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build the read-only, 100% local 'What Do You Want to Do Today?' adaptive hub."""
    root = _resolve_root(sios_home)
    store = _load_store(root)
    signals = _collect_local_signals(
        root,
        home_dir=home_dir,
        sys_root=sys_root,
        proc_root=proc_root,
    )
    dismissed_set = set(store["dismissed_ids"])
    candidates = _build_candidate_cards(signals, store["quick_actions"])
    cards = [c for c in candidates if c["id"] not in dismissed_set][:MAX_CARDS]

    return {
        "ok": True,
        "greeting": "What do you want to do today?",
        "plain_brief": _format_plain_brief(signals),
        "cards": cards,
        "quick_actions": list(store["quick_actions"]),
        "dismissed_ids": list(store["dismissed_ids"]),
        "signals": signals,
    }


_ASSIST_RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "pdf_toolkit",
        "pattern": re.compile(
            r"\b(?:merge|combine|join|split|rotate|extract\s+pages|compress)\b.*\bpdfs?\b"
            r"|\bpdfs?\b.*\b(?:merge|combine|join|split|rotate|compress)\b",
            re.IGNORECASE,
        ),
        "guess": "Merge or split your PDF files offline",
        "capability": "pdf_merge",
        "suggested_prompt": "merge my PDFs",
        "steps": [
            "Preview the selected PDF files and page counts locally.",
            "Confirm the output filename before writing a new PDF (originals stay untouched).",
        ],
    },
    {
        "id": "doc_reader",
        "pattern": re.compile(
            r"\b(?:open|read|view|summarize|inspect|can'?t\s+open)\b.*\b(?:pdf|doc|docx|odt|spreadsheet|xlsx|csv|ebook|epub|document|file)\b"
            r"|\b(?:pdf|docx|odt|spreadsheet|document)\b",
            re.IGNORECASE,
        ),
        "guess": "Open and read your document in plain English",
        "capability": "doc_reader",
        "suggested_prompt": "open my document",
        "steps": [
            "Inspect the document locally with zero cloud upload.",
            "Show a clean plain-English preview or launch the best local viewer.",
        ],
    },
    {
        "id": "storage_cleanup",
        "pattern": re.compile(
            r"\b(?:disk\s+(?:is\s+)?full|out\s+of\s+(?:disk\s+)?space|free\s+(?:up\s+)?(?:disk\s+)?space|"
            r"storage\s+full|duplicate\s+files?|dupes|large\s+files?|clean\s+up\s+(?:my\s+)?(?:disk|storage|downloads))\b",
            re.IGNORECASE,
        ),
        "guess": "Find duplicate or large files to free disk space safely",
        "capability": "duplicate_scan",
        "suggested_prompt": "scan for duplicate files",
        "steps": [
            "Run a read-only scan for duplicate or oversized files.",
            "Review every item before moving anything to Trash (1-click Rewind undo).",
        ],
    },
    {
        "id": "power_startup",
        "pattern": re.compile(
            r"\b(?:slow\s+(?:pc|laptop|computer|boot|startup)|pc\s+is\s+slow|laptop\s+is\s+slow|"
            r"fan\s+(?:is\s+)?loud|overheating|running\s+hot|battery\s+(?:draining|dying|health|low)|"
            r"startup\s+apps?|thermal|temperature)\b",
            re.IGNORECASE,
        ),
        "guess": "Check your battery health, temperatures, and startup speed",
        "capability": "power_startup",
        "suggested_prompt": "check my battery and startup speed",
        "steps": [
            "Read local battery health, thermal sensors, and autostart entries.",
            "Review plain-English recommendations before changing any startup app.",
        ],
    },
    {
        "id": "app_concierge",
        "pattern": re.compile(
            r"\b(?:windows\s+app|run\s+.*\.exe|\.exe\b|\.msi\b|\.dmg\b|\.appimage\b|"
            r"pc\s+game|play\s+(?:a\s+)?game|steam\s+game|wine|proton|install\s+(?:an?\s+)?app|"
            r"can\s+i\s+(?:run|play))\b",
            re.IGNORECASE,
        ),
        "guess": "Build a safe local plan to run that app or PC game",
        "capability": "app_concierge",
        "suggested_prompt": "what apps are ready",
        "steps": [
            "Check installed native apps, Flatpaks, Steam/Proton, and hardware readiness.",
            "Show a step-by-step preview plan before installing or launching anything.",
        ],
    },
    {
        "id": "rewind_hub",
        "pattern": re.compile(
            r"\b(?:undo|revert|rollback|roll\s+back|made\s+a\s+mistake|deleted\s+(?:my\s+)?file|"
            r"get\s+(?:my\s+)?file\s+back|rewind|restore\s+previous)\b",
            re.IGNORECASE,
        ),
        "guess": "Open Rewind Hub to safely undo a recent action",
        "capability": "rewind_hub",
        "suggested_prompt": "show my rewind history",
        "steps": [
            "List your recent reversible actions across all 15 local subsystems.",
            "Pick the exact item you want to restore with one click.",
        ],
    },
    {
        "id": "session_continuity",
        "pattern": re.compile(
            r"\b(?:where\s+(?:did\s+)?i\s+le(?:ft|ave)\s+off|pick\s+up\s+where|resume\s+(?:my\s+)?(?:work|session)|"
            r"last\s+(?:work\s+)?moment|restore\s+(?:my\s+)?workspace)\b",
            re.IGNORECASE,
        ),
        "guess": "Pick up right where you left off from your last saved moment",
        "capability": "session_continuity",
        "suggested_prompt": "where did I leave off",
        "steps": [
            "Show your last privacy-safe work moment (mode, workspace, apps, and notes).",
            "Preview the restore plan before applying any change.",
        ],
    },
    {
        "id": "archive_extract",
        "pattern": re.compile(
            r"\b(?:extract|unzip|untar|unpack|zip\s+file|\.zip\b|\.tar\.gz\b|\.7z\b|\.rar\b|archive)\b",
            re.IGNORECASE,
        ),
        "guess": "Preview and safely extract your archive into a clean folder",
        "capability": "archive_extract",
        "suggested_prompt": "extract my archive",
        "steps": [
            "Inspect the archive contents and check for unsafe paths.",
            "Confirm the destination folder before extracting.",
        ],
    },
    {
        "id": "file_convert_rename",
        "pattern": re.compile(
            r"\b(?:convert|rename|batch\s+rename|resize\s+(?:an?\s+)?(?:image|photo|picture)|"
            r"png\s+to\s+jpg|jpg\s+to\s+png|webp|csv\s+to\s+json)\b",
            re.IGNORECASE,
        ),
        "guess": "Preview a safe file conversion, resize, or batch rename",
        "capability": "file_convert",
        "suggested_prompt": "convert or rename my files",
        "steps": [
            "Generate a dry-run preview showing every output filename.",
            "Apply only after you confirm, with full Rewind undo.",
        ],
    },
    {
        "id": "focus_shield",
        "pattern": re.compile(
            r"\b(?:focus|mute\s+notifications?|do\s+not\s+disturb|dnd|distract(?:ed|ions?)|deep\s+work|pomodoro)\b",
            re.IGNORECASE,
        ),
        "guess": "Start Focus Shield to mute distractions with automatic restore",
        "capability": "focus_status",
        "suggested_prompt": "start focus for 25 minutes",
        "steps": [
            "Choose a duration and quiet preset.",
            "SiOS snapshots your current settings and restores them automatically when done.",
        ],
    },
    {
        "id": "quick_notes",
        "pattern": re.compile(
            r"\b(?:note|notes|reminder|reminders|todo|to-do|remember\s+to)\b",
            re.IGNORECASE,
        ),
        "guess": "Check or add a local note or reminder",
        "capability": "quick_notes",
        "suggested_prompt": "show my notes",
        "steps": [
            "Show your pinned and open local notes.",
            "Add, pin, or complete notes anytime offline.",
        ],
    },
)


def suggest_hybrid_assist(
    context_hint: str,
    mode: str = "hybrid",
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Turn a Manual/Hybrid-mode struggle or hint into a preview-first confirmation card."""
    _ = _resolve_root(sios_home)
    clean_mode = str(mode or "hybrid").strip().lower()
    if clean_mode not in _VALID_MODES:
        clean_mode = "hybrid"
    clean_hint = _scrub_text(context_hint, 200)

    for rule in _ASSIST_RULES:
        if clean_hint and rule["pattern"].search(clean_hint):
            guess = str(rule["guess"])
            return {
                "ok": True,
                "matched": True,
                "intent_id": str(rule["id"]),
                "mode": clean_mode,
                "hint": clean_hint,
                "question": f"{guess} — is this what you wanted to do?",
                "capability": str(rule["capability"]),
                "suggested_prompt": str(rule["suggested_prompt"]),
                "preview_only": True,
                "mutating": False,
                "steps": list(rule["steps"]),
            }

    fallback_prompt = clean_hint if clean_hint else "check my pc health"
    return {
        "ok": True,
        "matched": False,
        "intent_id": "general_assist",
        "mode": clean_mode,
        "hint": clean_hint,
        "question": "Ask SiOS in plain English or open the guided helper — is this what you wanted to do?",
        "capability": "human_orchestrator",
        "suggested_prompt": fallback_prompt,
        "preview_only": True,
        "mutating": False,
        "steps": [
            "Describe your goal in plain English in Talk or Hybrid mode.",
            "SiOS will show a safe preview first and never change files or settings without your confirmation.",
        ],
    }
