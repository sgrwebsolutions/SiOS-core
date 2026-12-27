"""Plain-English Personal Habits (ADR 0108).

Lets everyday users automate helpful PC habits by speaking in plain English —
zero cron, zero systemd, zero shell scripts, zero sudo.

Every habit is strictly mapped to one of 6 allowlisted, safe, reversible or
read-only SiOS actions:
  1. apply_human_setting     (human_settings.py, reversible)
  2. resume_workspace        (smart_resume.py, reversible)
  3. set_power_profile       (hardware_tuner.py, reversible)
  4. preview_storage_cleanup (storage_cleaner.py, read-only preview)
  5. preview_folder_organize (folder_organizer.py, read-only preview)
  6. run_health_check        (live_explainer.py, read-only summary)

All state is persisted locally in SIOS_HOME/human_habits.json (0o600, atomic).
Deletion requires a two-step single-use confirm_token bound to habit_id.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.ui.home_scope import HOME_LOCK
from sios.paths import sios_home as sios_home_dir

HABITS_FILENAME = "human_habits.json"
MAX_HABITS = 50
MAX_PENDING_DELETES = 20
DELETE_TOKEN_TTL_SEC = 600.0
MAX_REQUEST_LEN = 240

ALLOWED_CADENCES: tuple[str, ...] = (
    "morning",
    "evening",
    "daily",
    "weekly",
    "on_demand",
)

CADENCE_LABELS: dict[str, str] = {
    "morning": "Every morning",
    "evening": "Every evening",
    "daily": "Every day",
    "weekly": "Every week",
    "on_demand": "On demand",
}

ALLOWED_HABIT_ACTIONS: tuple[str, ...] = (
    "apply_human_setting",
    "resume_workspace",
    "set_power_profile",
    "preview_storage_cleanup",
    "preview_folder_organize",
    "run_health_check",
)

ALLOWED_ORGANIZE_FOLDERS: tuple[str, ...] = (
    "Downloads",
    "Desktop",
    "Documents",
    "Pictures",
    "Music",
    "Videos",
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r|\x00)")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DANGEROUS_HABIT_RE = re.compile(
    r"(?:\brm\s+-|\bsudo\b|\bchmod\b|\bchown\b|\bmkfs\b|\bdd\s+if=|"
    r"\bcurl\b|\bwget\b|\bbash\b|\bsh\s+-c\b|\bpython\s+-c\b|"
    r"\beval\b|\bexec\b|\bshutdown\b|\breboot\b|\bkill\s+-9\b|"
    r"\bapt(?:-get)?\s+install\b|\bpip\s+install\b|\bnpm\s+install\b|"
    r"\bbrew\s+install\b|\bdelete\s+all\b|\bwipe\s+(?:disk|drive|system|all)\b|"
    r"\bformat\s+(?:disk|drive|partition)\b|/etc/|~/.ssh|\.ssh/)",
    re.I,
)
_SILENT_INSTALL_RE = re.compile(
    r"\b(?:install|uninstall|remove\s+package|download\s+and\s+run|run\s+script|execute\s+command|run\s+shell)\b",
    re.I,
)
_WORKSPACE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,58}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_root(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir) if base_dir is not None else sios_home_dir()


def _habits_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_root(base_dir) / HABITS_FILENAME


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".habits-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _default_store() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "habits": [],
        "pending_deletes": {},
    }


def _load_store(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _habits_path(base_dir)
    if not path.is_file():
        return _default_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_store()
        habits = raw.get("habits")
        pending = raw.get("pending_deletes")
        return {
            "schema_version": 1,
            "habits": habits if isinstance(habits, list) else [],
            "pending_deletes": pending if isinstance(pending, dict) else {},
        }
    except (OSError, ValueError):
        return _default_store()


def _prune_pending_deletes(pending: dict[str, Any], now: float) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for tok, meta in pending.items():
        if not isinstance(tok, str) or not isinstance(meta, dict):
            continue
        exp = float(meta.get("expires_at") or 0.0)
        if exp > now and meta.get("habit_id"):
            cleaned[tok] = meta
    if len(cleaned) > MAX_PENDING_DELETES:
        items = sorted(cleaned.items(), key=lambda kv: float(kv[1].get("expires_at") or 0.0))
        cleaned = dict(items[-MAX_PENDING_DELETES:])
    return cleaned


def _extract_cadence(low: str) -> tuple[str, str]:
    """Extract (cadence, remainder_phrase) from a lowercase habit request."""
    patterns: tuple[tuple[str, str], ...] = (
        ("morning", r"\b(?:every\s+morning|each\s+morning|in\s+the\s+morning|mornings)\b"),
        ("evening", r"\b(?:every\s+evening|each\s+evening|every\s+night|each\s+night|at\s+night|evenings)\b"),
        (
            "weekly",
            r"\b(?:every\s+week|each\s+week|weekly|every\s+(?:sunday|monday|tuesday|wednesday|thursday|friday|saturday))\b",
        ),
        ("daily", r"\b(?:every\s+day|each\s+day|daily)\b"),
    )
    cadence = "on_demand"
    remainder = low
    for name, pat in patterns:
        if re.search(pat, low):
            cadence = name
            remainder = re.sub(pat, " ", remainder).strip()
            break

    # Strip polite lead-in words
    remainder = re.sub(
        r"^(?:please\s+)?(?:create|add|save|set\s+up|make)\s+(?:a\s+)?(?:personal\s+)?(?:habit|routine)\s*(?:to|for|:)?\s*",
        "",
        remainder,
    ).strip()
    remainder = re.sub(r"^(?:to|please|automatically|auto)\s+", "", remainder).strip(" ,:-")
    remainder = re.sub(r"\s+", " ", remainder).strip()
    return cadence, remainder


def _extract_safe_folder(low: str) -> str | None:
    for folder in ALLOWED_ORGANIZE_FOLDERS:
        if re.search(rf"\b{folder.lower()}\b", low):
            return folder
    return None


def _match_allowlisted_action(
    raw_action: str,
    low_action: str,
) -> tuple[str, str, dict[str, Any], bool] | None:
    """Map a cleaned phrase strictly to one of the 6 allowlisted actions.

    Returns (action, action_label, params, reversible) or None.
    """
    # 1. preview_folder_organize (read-only preview)
    if re.search(r"\b(?:organize|tidy(?:\s+up)?|sort)\b", low_action):
        folder = _extract_safe_folder(low_action)
        if not folder:
            # Check if they tried an unsafe path
            if "/" in low_action or "\\" in low_action or ".." in low_action:
                return None
            folder = "Downloads"
        return (
            "preview_folder_organize",
            f"Preview organizing {folder}",
            {"folder": folder},
            True,
        )

    # 2. preview_storage_cleanup (read-only preview)
    if re.search(
        r"\b(?:cleanup|clean\s+up|storage\s+scan|scan\s+storage|free\s+space|disk\s+cleanup|storage\s+cleanup)\b",
        low_action,
    ):
        return (
            "preview_storage_cleanup",
            "Preview safe storage cleanup",
            {},
            True,
        )

    # 3. resume_workspace (reversible)
    m_ws = re.search(
        r"\b(?:switch\s+to|resume|open|load|activate)\s+(?:my\s+)?([A-Za-z0-9 _-]{1,50}?)\s+workspace\b",
        raw_action,
        re.I,
    ) or re.search(
        r"\bworkspace\s+([A-Za-z0-9 _-]{1,50})$",
        raw_action,
        re.I,
    )
    if m_ws:
        ws_name = re.sub(r"\s+", " ", m_ws.group(1)).strip(" \"'.,!?")
        if ws_name and _WORKSPACE_NAME_RE.match(ws_name):
            return (
                "resume_workspace",
                f"Switch to {ws_name} workspace",
                {"workspace": ws_name},
                True,
            )

    # 4. set_power_profile (reversible)
    m_pwr = re.search(
        r"\b(eco|balanced|full|battery\s+saver|power\s+saver|performance)\b",
        low_action,
    )
    if m_pwr and re.search(r"\b(?:mode|power|profile|battery|performance|switch|set|use)\b", low_action):
        tok = m_pwr.group(1)
        if tok in ("eco", "battery saver", "power saver"):
            profile = "eco"
        elif tok in ("full", "performance"):
            profile = "full"
        else:
            profile = "balanced"
        return (
            "set_power_profile",
            f"Switch power profile to {profile}",
            {"profile": profile},
            True,
        )

    # 5. run_health_check (read-only summary)
    if re.search(
        r"\b(?:health\s+check|system\s+health|check\s+(?:my\s+)?(?:pc|computer|system)|pc\s+health|pc\s+summary|what'?s\s+my\s+pc\s+doing)\b",
        low_action,
    ):
        return (
            "run_health_check",
            "Run a plain-English PC health check",
            {},
            True,
        )

    # 6. apply_human_setting (reversible, delegated to human_settings.parse_human_setting_request)
    from sios.core.human_settings import parse_human_setting_request

    parsed_setting = parse_human_setting_request(low_action)
    if parsed_setting and parsed_setting.get("action") == "apply":
        label = raw_action.strip().rstrip(".")
        if label:
            label = label[0].upper() + label[1:]
        else:
            label = f"Adjust {parsed_setting.get('key', 'setting')}"
        return (
            "apply_human_setting",
            label,
            {
                "request": low_action,
                "key": parsed_setting.get("key"),
                "value": parsed_setting.get("value"),
            },
            True,
        )

    return None


def parse_habit_request(text: str) -> dict[str, Any]:
    """Parse a plain-English habit request strictly against the 6 allowlisted actions."""
    raw = str(text or "").strip()
    if not raw:
        return {
            "ok": False,
            "blocked": False,
            "error": "empty_request",
            "message": (
                "Tell me what habit you'd like in plain English, for example: "
                "'every evening turn on warm screen' or 'every week run a health check'."
            ),
        }
    if len(raw) > MAX_REQUEST_LEN:
        return {
            "ok": False,
            "blocked": True,
            "error": "request_too_long",
            "message": "Please keep your habit request short and plain-English (under 240 characters).",
        }
    if _SHELL_META_RE.search(raw) or _DANGEROUS_HABIT_RE.search(raw) or _SILENT_INSTALL_RE.search(raw):
        return {
            "ok": False,
            "blocked": True,
            "error": "unsafe_habit_rejected",
            "message": (
                "For your safety, Personal Habits cannot run shell commands, delete files, "
                "or install software. Try a safe habit like 'every evening turn on warm screen', "
                "'every morning switch to Work workspace', or 'every week run a health check'."
            ),
        }

    clean = _CTRL_RE.sub(" ", raw)
    clean = re.sub(r"\s+", " ", clean).strip()
    low = clean.lower()

    cadence, remainder = _extract_cadence(low)
    if not remainder:
        return {
            "ok": False,
            "blocked": False,
            "error": "missing_action",
            "message": (
                "I heard the schedule, but not the action. Try something like "
                "'every evening turn on warm screen' or 'every Sunday preview Downloads cleanup'."
            ),
        }

    # Preserve casing for workspace names when extracting from original text
    raw_remainder = re.sub(
        r"\b(?:every\s+(?:morning|evening|night|day|week|sunday|monday|tuesday|wednesday|thursday|friday|saturday)|each\s+(?:morning|evening|night|day|week)|daily|weekly|in\s+the\s+morning|at\s+night|mornings|evenings)\b",
        " ",
        clean,
        flags=re.I,
    )
    raw_remainder = re.sub(
        r"^(?:please\s+)?(?:create|add|save|set\s+up|make)\s+(?:a\s+)?(?:personal\s+)?(?:habit|routine)\s*(?:to|for|:)?\s*",
        "",
        raw_remainder,
        flags=re.I,
    )
    raw_remainder = re.sub(r"^(?:to|please|automatically|auto)\s+", "", raw_remainder, flags=re.I)
    raw_remainder = re.sub(r"\s+", " ", raw_remainder).strip(" ,:-")

    matched = _match_allowlisted_action(raw_remainder, remainder)
    if matched is None:
        return {
            "ok": False,
            "blocked": False,
            "error": "unsupported_habit_action",
            "message": (
                "I can only save safe, reversible habits: comfort settings (like warm screen or quiet mode), "
                "switching a saved workspace, changing power profile (eco/balanced/full), "
                "previewing storage cleanup or folder tidy, or running a PC health check."
            ),
        }

    action, action_label, params, reversible = matched
    cadence_label = CADENCE_LABELS.get(cadence, "On demand")
    title = f"{cadence_label}: {action_label}"
    return {
        "ok": True,
        "cadence": cadence,
        "cadence_label": cadence_label,
        "action": action,
        "action_label": action_label,
        "title": title,
        "params": params,
        "reversible": reversible,
        "request_text": clean,
    }


def create_habit(
    request_text: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Parse and persist a new safe personal habit in SIOS_HOME/human_habits.json."""
    parsed = parse_habit_request(request_text)
    if not parsed.get("ok"):
        return parsed

    with HOME_LOCK:
        store = _load_store(base_dir)
        habits: list[dict[str, Any]] = list(store.get("habits") or [])
        if len(habits) >= MAX_HABITS:
            return {
                "ok": False,
                "blocked": False,
                "error": "habit_limit_reached",
                "message": f"You already have {MAX_HABITS} saved habits. Remove one before adding another.",
            }

        habit = {
            "id": f"hab-{secrets.token_hex(6)}",
            "title": parsed["title"],
            "request_text": parsed["request_text"],
            "cadence": parsed["cadence"],
            "cadence_label": parsed["cadence_label"],
            "action": parsed["action"],
            "action_label": parsed["action_label"],
            "params": parsed["params"],
            "enabled": True,
            "reversible": bool(parsed["reversible"]),
            "created_at": _now_iso(),
            "last_run_at": None,
            "last_result_summary": "",
            "run_count": 0,
        }
        habits.append(habit)
        store["habits"] = habits
        _write_private_json(_habits_path(base_dir), store)

    return {
        "ok": True,
        "habit": habit,
        "message": f"Saved habit: {habit['title']}. You can run it anytime or toggle it off.",
    }


def list_habits(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Return all saved personal habits with allowlisted action metadata."""
    with HOME_LOCK:
        store = _load_store(base_dir)
        habits = list(store.get("habits") or [])

    enabled_count = sum(1 for h in habits if isinstance(h, dict) and h.get("enabled", True))
    return {
        "ok": True,
        "count": len(habits),
        "enabled_count": enabled_count,
        "habits": habits,
        "allowed_actions": list(ALLOWED_HABIT_ACTIONS),
        "allowed_cadences": list(ALLOWED_CADENCES),
        "summary": (
            f"You have {len(habits)} saved habit(s) ({enabled_count} active)."
            if habits
            else "No personal habits saved yet. Try 'every evening turn on warm screen'."
        ),
    }


def toggle_habit(
    habit_id: str,
    enabled: bool,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Enable or pause an existing personal habit."""
    hid = str(habit_id or "").strip()
    if not hid:
        return {"ok": False, "error": "missing_habit_id", "message": "Specify which habit to toggle."}

    with HOME_LOCK:
        store = _load_store(base_dir)
        habits = list(store.get("habits") or [])
        target: dict[str, Any] | None = None
        for h in habits:
            if isinstance(h, dict) and str(h.get("id") or "") == hid:
                h["enabled"] = bool(enabled)
                target = h
                break
        if target is None:
            return {"ok": False, "error": "habit_not_found", "message": f"No habit found with id '{hid}'."}
        store["habits"] = habits
        _write_private_json(_habits_path(base_dir), store)

    state_word = "enabled" if target["enabled"] else "paused"
    return {
        "ok": True,
        "habit": target,
        "message": f"Habit '{target['title']}' is now {state_word}.",
    }


def _execute_allowlisted_action(
    action: str,
    params: dict[str, Any],
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Run one of the 6 strictly allowlisted actions and return (ok, summary, detail)."""
    if action not in ALLOWED_HABIT_ACTIONS:
        return False, "Action is not in the safe habit allowlist.", {"error": "disallowed_action"}

    if action == "apply_human_setting":
        from sios.core.human_settings import apply_human_setting

        req = str(params.get("request") or "").strip()
        key = params.get("key")
        val = params.get("value")
        if key:
            res = apply_human_setting(str(key), val, base_dir=base_dir, source="habit")
        else:
            res = apply_human_setting(request=req, base_dir=base_dir, source="habit")
        summary = str(res.get("summary") or res.get("message") or res.get("error") or "Updated comfort setting.")
        return bool(res.get("ok")), summary, res

    if action == "resume_workspace":
        from sios.core.smart_resume import resume_workspace

        ws_name = str(params.get("workspace") or "").strip()
        res = resume_workspace(ws_name, base_dir=base_dir)
        summary = str(res.get("summary") or res.get("message") or res.get("error") or f"Switched to {ws_name}.")
        return bool(res.get("ok")), summary, res

    if action == "set_power_profile":
        from sios.core.hardware_tuner import set_tuning_profile

        profile = str(params.get("profile") or "balanced").strip().lower()
        if profile not in ("eco", "balanced", "full"):
            profile = "balanced"
        res = set_tuning_profile(profile, base_dir=base_dir, source="habit")
        summary = f"Power profile set to {res.get('profile', profile)}."
        return True, summary, res

    if action == "preview_storage_cleanup":
        from sios.core.storage_cleaner import scan_storage

        res = scan_storage(base_dir=base_dir, home_dir=home_dir)
        candidates = res.get("candidates") or []
        summary = (
            f"Storage preview ready: found {len(candidates)} safe cleanup candidate(s) "
            f"(no files were deleted)."
        )
        return True, summary, res

    if action == "preview_folder_organize":
        from sios.core.folder_organizer import plan_organization

        folder = str(params.get("folder") or "Downloads").strip()
        res = plan_organization(folder, base_dir=base_dir, home_dir=home_dir)
        summary = str(res.get("summary") or res.get("message") or f"Previewed organizing {folder}.")
        return bool(res.get("ok")), summary, res

    # run_health_check
    from sios.core.live_explainer import explain_pc_now

    res = explain_pc_now(base_dir=base_dir, home_dir=home_dir)
    summary = str(res.get("summary") or "PC health check completed.")
    return True, summary, res


def run_habit_now(
    habit_id: str,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a saved allowlisted habit right now and record its result summary."""
    hid = str(habit_id or "").strip()
    if not hid:
        return {"ok": False, "error": "missing_habit_id", "message": "Specify which habit to run."}

    with HOME_LOCK:
        store = _load_store(base_dir)
        habits = list(store.get("habits") or [])
        target = next((h for h in habits if isinstance(h, dict) and str(h.get("id") or "") == hid), None)
        if target is None:
            return {"ok": False, "error": "habit_not_found", "message": f"No habit found with id '{hid}'."}
        action = str(target.get("action") or "")
        params = dict(target.get("params") or {})

    if action not in ALLOWED_HABIT_ACTIONS:
        return {
            "ok": False,
            "blocked": True,
            "error": "disallowed_action",
            "message": "This habit uses an action outside the safe allowlist and cannot run.",
        }

    ok, summary, detail = _execute_allowlisted_action(
        action,
        params,
        base_dir=base_dir,
        home_dir=home_dir,
    )

    now_iso = _now_iso()
    with HOME_LOCK:
        store = _load_store(base_dir)
        habits = list(store.get("habits") or [])
        updated: dict[str, Any] | None = None
        for h in habits:
            if isinstance(h, dict) and str(h.get("id") or "") == hid:
                h["last_run_at"] = now_iso
                h["last_result_summary"] = summary
                h["run_count"] = int(h.get("run_count") or 0) + 1
                updated = h
                break
        store["habits"] = habits
        _write_private_json(_habits_path(base_dir), store)

    return {
        "ok": ok,
        "habit": updated or target,
        "action": action,
        "summary": summary,
        "detail": detail,
        "message": summary,
    }


def request_delete_habit(
    habit_id: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Step 1 of two-step habit deletion: issue a single-use confirm_token bound to habit_id."""
    hid = str(habit_id or "").strip()
    if not hid:
        return {"ok": False, "error": "missing_habit_id", "message": "Specify which habit to delete."}

    with HOME_LOCK:
        store = _load_store(base_dir)
        habits = list(store.get("habits") or [])
        target = next((h for h in habits if isinstance(h, dict) and str(h.get("id") or "") == hid), None)
        if target is None:
            return {"ok": False, "error": "habit_not_found", "message": f"No habit found with id '{hid}'."}

        now = time.time()
        pending = _prune_pending_deletes(dict(store.get("pending_deletes") or {}), now)
        token = f"delhab-{secrets.token_urlsafe(18)}"
        pending[token] = {
            "habit_id": hid,
            "expires_at": now + DELETE_TOKEN_TTL_SEC,
        }
        store["pending_deletes"] = pending
        _write_private_json(_habits_path(base_dir), store)

    return {
        "ok": True,
        "needs_confirm": True,
        "confirm_token": token,
        "habit_id": hid,
        "title": target.get("title", hid),
        "message": f"Confirm deleting habit '{target.get('title', hid)}' using the provided confirmation token.",
    }


def delete_habit(
    habit_id: str,
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Step 2 of two-step habit deletion: consume single-use confirm_token bound to habit_id."""
    hid = str(habit_id or "").strip()
    tok = str(confirm_token or "").strip()
    if not hid:
        return {"ok": False, "error": "missing_habit_id", "message": "Specify which habit to delete."}
    if not tok:
        return {
            "ok": False,
            "blocked": True,
            "error": "missing_confirm_token",
            "message": "Deleting a habit requires a confirmation token.",
        }

    with HOME_LOCK:
        store = _load_store(base_dir)
        now = time.time()
        pending = _prune_pending_deletes(dict(store.get("pending_deletes") or {}), now)
        meta = pending.get(tok)
        if not isinstance(meta, dict) or str(meta.get("habit_id") or "") != hid:
            store["pending_deletes"] = pending
            _write_private_json(_habits_path(base_dir), store)
            return {
                "ok": False,
                "blocked": True,
                "error": "invalid_confirm_token",
                "message": "Confirmation token is invalid, expired, or bound to a different habit.",
            }

        # Consume token (single-use)
        pending.pop(tok, None)
        habits = list(store.get("habits") or [])
        kept: list[dict[str, Any]] = []
        removed: dict[str, Any] | None = None
        for h in habits:
            if isinstance(h, dict) and str(h.get("id") or "") == hid and removed is None:
                removed = h
            else:
                kept.append(h)

        store["habits"] = kept
        store["pending_deletes"] = pending
        _write_private_json(_habits_path(base_dir), store)

    if removed is None:
        return {"ok": False, "error": "habit_not_found", "message": f"Habit '{hid}' was already removed."}

    return {
        "ok": True,
        "deleted_habit_id": hid,
        "title": removed.get("title", hid),
        "message": f"Deleted habit '{removed.get('title', hid)}'.",
    }
