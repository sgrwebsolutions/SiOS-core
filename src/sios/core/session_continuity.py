"""Unified 'Pick Up Where I Left Off' Session Continuity Engine (ADR 0124).

Captures privacy-safe local work moments (interaction mode, workspace, pinned apps,
Focus Shield status, pinned Quick Notes count & safe titles, and plain-English label/note)
and restores them with preview-first single-use confirmation tokens and full undo.

Security & privacy invariants:
- Persists only under SIOS_HOME/session_continuity.json with 0o600 atomic writes.
- Never captures raw clipboard contents, passwords, API keys, tokens, or sensitive paths.
- Scrubs common secret patterns before persisting any text field.
- Bounded store: max 30 saved moments, max 20 undo history entries, max 20 pending tokens.
- Two-step restore: preview_restore issues a single-use 15-minute confirm_token;
  apply_restore consumes it, snapshots pre-restore state, and records a reversible undo_id.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.atomic import write_atomic_bytes
from sios.paths import sios_home

CONTINUITY_FILENAME = "session_continuity.json"
MAX_MOMENTS = 30
MAX_UNDO_HISTORY = 20
MAX_PENDING_TOKENS = 20
CONFIRM_TOKEN_TTL_SECONDS = 900

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(
        r"(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token)"
        r"\s*[:=]\s*\S+"
    ),
    re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----"),
)
_SENSITIVE_PATH_PARTS = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".env",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "secrets",
        "keychain",
        "shadow",
        "passwd",
    }
)
_SENSITIVE_PREFIXES = ("/etc/", "/proc/", "/sys/", "/root/", "/var/run/", "/boot/")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_root(sios_home_dir: Path | str | None = None) -> Path:
    return Path(sios_home_dir).resolve() if sios_home_dir is not None else sios_home().resolve()


def _store_path(sios_home_dir: Path | str | None = None) -> Path:
    return _resolve_root(sios_home_dir) / CONTINUITY_FILENAME


def _default_store() -> dict[str, Any]:
    return {
        "version": 1,
        "active_moment_id": "",
        "moments": [],
        "undo_history": [],
        "pending_tokens": {},
    }


def _scrub_text(value: Any, max_len: int = 160) -> str:
    """Remove control chars, scrub common secret patterns, and clamp length."""
    text = _CTRL_RE.sub(" ", str(value or "")).strip()
    if not text:
        return ""
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    text = " ".join(text.split())
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _sanitize_workspace(
    workspace: Any,
    home_dir: Path | str | None = None,
) -> str:
    """Allow safe workspace labels or paths strictly inside user home, never sensitive paths."""
    raw = _scrub_text(workspace, max_len=160)
    if not raw:
        return ""
    low = raw.lower()
    if any(low.startswith(pref) for pref in _SENSITIVE_PREFIXES):
        return ""
    parts = {p.lower() for p in Path(raw).parts}
    if parts & _SENSITIVE_PATH_PARTS or ".env" in low:
        return ""
    if raw.startswith("/") or raw.startswith("~"):
        home = (Path(home_dir) if home_dir is not None else Path.home()).resolve()
        try:
            candidate = Path(raw).expanduser().resolve()
            candidate.relative_to(home)
            return str(candidate)
        except (OSError, ValueError):
            return ""
    return raw


def _sanitize_apps(apps: Any) -> list[str]:
    if not isinstance(apps, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in apps:
        name = _scrub_text(item, max_len=80)
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
        if len(out) >= 20:
            break
    return out


def _load_store(sios_home_dir: Path | str | None = None) -> dict[str, Any]:
    from sios.core.atomic import read_json_status

    path = _store_path(sios_home_dir)
    raw, status = read_json_status(path, default=None, auto_heal=True, quarantine_corrupt=True)
    if not isinstance(raw, dict):
        store = _default_store()
        if status == "corrupt":
            store["recovery_note"] = "Previous saved-session file was damaged and could not be restored."
        return store
    store = _default_store()
    store["active_moment_id"] = str(raw.get("active_moment_id") or "")
    if isinstance(raw.get("moments"), list):
        store["moments"] = [m for m in raw["moments"] if isinstance(m, dict)][:MAX_MOMENTS]
    if isinstance(raw.get("undo_history"), list):
        store["undo_history"] = [u for u in raw["undo_history"] if isinstance(u, dict)][
            :MAX_UNDO_HISTORY
        ]
    if isinstance(raw.get("pending_tokens"), dict):
        now = time.time()
        fresh: dict[str, dict[str, Any]] = {}
        for tok, meta in raw["pending_tokens"].items():
            if isinstance(meta, dict) and float(meta.get("expires_at") or 0) > now:
                fresh[str(tok)] = meta
        store["pending_tokens"] = fresh
    return store


def _save_store(store: dict[str, Any], sios_home_dir: Path | str | None = None) -> Path:
    path = _store_path(sios_home_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "active_moment_id": str(store.get("active_moment_id") or ""),
        "moments": list(store.get("moments") or [])[:MAX_MOMENTS],
        "undo_history": list(store.get("undo_history") or [])[:MAX_UNDO_HISTORY],
        "pending_tokens": dict(store.get("pending_tokens") or {}),
    }
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_atomic_bytes(path, raw, keep_backup=True, mode=0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _gather_live_state(
    root: Path,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read current local SiOS state without mutating anything or touching clipboard."""
    mode = "talk"
    try:
        from sios.core.workspace_mode import get_interface_mode

        mode_state = get_interface_mode(base_dir=root)
        mode = str(mode_state.get("mode") or "talk")
    except Exception:
        pass

    focus_active = False
    focus_profile = "off"
    try:
        from sios.core.focus_shield import get_focus_status

        fstate = get_focus_status(sios_home=root)
        focus_active = bool(fstate.get("active"))
        if focus_active:
            focus_profile = _scrub_text(
                fstate.get("preset") or fstate.get("label") or "deep",
                max_len=40,
            ) or "deep"
    except Exception:
        pass

    pinned_apps: list[str] = []
    try:
        from sios.core.app_concierge import list_pinned_apps

        pdata = list_pinned_apps(sios_home=root)
        for item in pdata.get("pinned") or []:
            if isinstance(item, dict) and item.get("name"):
                pinned_apps.append(str(item["name"]))
    except Exception:
        pass
    pinned_apps = _sanitize_apps(pinned_apps)

    pinned_note_count = 0
    pinned_note_titles: list[str] = []
    try:
        from sios.core.quick_notes import list_notes

        ndata = list_notes(sios_home=root)
        pinned_note_count = int(ndata.get("pinned_count") or 0)
        for note_item in ndata.get("notes") or []:
            if isinstance(note_item, dict) and note_item.get("pinned") and not note_item.get("done"):
                title = _scrub_text(note_item.get("text") or "", max_len=60)
                if title:
                    pinned_note_titles.append(title)
                if len(pinned_note_titles) >= 5:
                    break
    except Exception:
        pass

    workspace_name = ""
    try:
        from sios.core.smart_resume import list_workspaces

        wdata = list_workspaces(base_dir=root)
        workspace_name = _sanitize_workspace(wdata.get("last_active") or "", home_dir=home_dir)
    except Exception:
        pass

    return {
        "mode": mode,
        "focus_active": focus_active,
        "focus_profile": focus_profile,
        "apps": pinned_apps,
        "pinned_note_count": pinned_note_count,
        "pinned_note_titles": pinned_note_titles,
        "workspace": workspace_name,
    }


def _relative_age(iso_ts: str) -> str:
    if not iso_ts:
        return "recently"
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except (ValueError, TypeError):
        return "recently"
    if delta < 60:
        return "just now"
    mins = int(delta // 60)
    if mins < 60:
        return f"{mins} minute{'s' if mins != 1 else ''} ago"
    hours = int(mins // 60)
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = int(hours // 24)
    return "yesterday" if days == 1 else f"{days} days ago"


def _format_moment_summary(moment: dict[str, Any], *, include_age: bool = False) -> str:
    label = str(moment.get("label") or "Work moment")
    mode_label = str(moment.get("mode") or "talk").capitalize()
    apps = moment.get("apps") or []
    app_n = len(apps)
    app_txt = f"{app_n} pinned app{'s' if app_n != 1 else ''}"
    if moment.get("focus_active"):
        prof = str(moment.get("focus_profile") or "deep")
        focus_txt = f"Focus Shield on ({prof})"
    else:
        focus_txt = "Focus Shield off"
    ws = str(moment.get("workspace") or "").strip()
    ws_txt = f" in workspace {ws}" if ws else ""
    notes_n = int(moment.get("pinned_note_count") or 0)
    notes_txt = f", {notes_n} pinned note{'s' if notes_n != 1 else ''}" if notes_n > 0 else ""
    prefix = f"Last saved {_relative_age(str(moment.get('created_at') or ''))}: " if include_age else ""
    return f"{prefix}{label}{ws_txt} in {mode_label} mode with {app_txt}{notes_txt} and {focus_txt}."


def capture_moment(
    label: str = "",
    note: str = "",
    mode: str | None = None,
    workspace: str | None = None,
    apps: list[str] | None = None,
    sios_home: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Capture a privacy-safe local work moment and persist it under SIOS_HOME."""
    root = _resolve_root(sios_home)
    live = _gather_live_state(root, home_dir=home_dir)

    resolved_mode = live["mode"]
    if mode is not None and str(mode).strip():
        try:
            from sios.core.workspace_mode import normalize_interface_mode

            resolved_mode = normalize_interface_mode(mode)
        except ValueError:
            resolved_mode = live["mode"]

    clean_workspace = (
        _sanitize_workspace(workspace, home_dir=home_dir)
        if workspace is not None
        else live["workspace"]
    )
    clean_apps = _sanitize_apps(apps) if apps is not None else live["apps"]
    clean_label = _scrub_text(label, max_len=80) or (
        f"Working in {clean_workspace}" if clean_workspace else "Work moment"
    )
    clean_note = _scrub_text(note, max_len=240)

    moment: dict[str, Any] = {
        "id": f"mom_{secrets.token_hex(6)}",
        "created_at": _now_iso(),
        "label": clean_label,
        "note": clean_note,
        "mode": resolved_mode,
        "workspace": clean_workspace,
        "apps": clean_apps,
        "focus_active": bool(live["focus_active"]),
        "focus_profile": str(live["focus_profile"]),
        "pinned_note_count": int(live["pinned_note_count"]),
        "pinned_note_titles": list(live["pinned_note_titles"]),
    }
    moment["summary"] = _format_moment_summary(moment, include_age=False)

    store = _load_store(root)
    moments = [moment] + list(store.get("moments") or [])
    store["moments"] = moments[:MAX_MOMENTS]
    store["active_moment_id"] = moment["id"]
    _save_store(store, root)

    plain = f"Saved moment '{clean_label}': {moment['summary']}"
    return {
        "ok": True,
        "moment": moment,
        "plain_summary": plain,
        "summary": plain,
        "total_moments": len(store["moments"]),
    }


def list_moments(
    limit: int = 10,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return the most recent saved work moments (read-only)."""
    root = _resolve_root(sios_home)
    cap = max(1, min(int(limit or 10), MAX_MOMENTS))
    store = _load_store(root)
    moments = list(store.get("moments") or [])
    undos = [u for u in store.get("undo_history") or [] if not u.get("undone")]
    return {
        "ok": True,
        "moments": moments[:cap],
        "total_count": len(moments),
        "active_moment_id": str(store.get("active_moment_id") or ""),
        "undo_count": len(undos),
    }


def get_resume_brief(sios_home: Path | str | None = None) -> dict[str, Any]:
    """Return a warm plain-English 'Where you left off' brief and recent moments."""
    root = _resolve_root(sios_home)
    store = _load_store(root)
    moments = list(store.get("moments") or [])
    undos = [u for u in store.get("undo_history") or [] if not u.get("undone")]
    if not moments:
        msg = (
            "No work moments saved yet. Say 'save my moment' or click Capture Moment "
            "in Rewind & Focus to remember where you left off."
        )
        return {
            "ok": True,
            "has_moment": False,
            "latest": None,
            "moments": [],
            "total_count": 0,
            "active_moment_id": "",
            "undo_count": len(undos),
            "plain_summary": msg,
            "summary": msg,
        }

    latest = moments[0]
    brief = _format_moment_summary(latest, include_age=True)
    if latest.get("note"):
        brief += f" Note: {latest['note']}"
    return {
        "ok": True,
        "has_moment": True,
        "latest": latest,
        "moments": moments[:10],
        "total_count": len(moments),
        "active_moment_id": str(store.get("active_moment_id") or ""),
        "undo_count": len(undos),
        "plain_summary": brief,
        "summary": brief,
    }


def preview_restore(
    moment_id: str | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Preview restoring a saved moment and issue a single-use 15-minute confirm_token."""
    root = _resolve_root(sios_home)
    store = _load_store(root)
    moments = list(store.get("moments") or [])
    if not moments:
        return {
            "ok": False,
            "error": "no_saved_moments",
            "message": "There are no saved work moments to restore yet.",
        }

    target: dict[str, Any] | None = None
    if moment_id:
        for item in moments:
            if str(item.get("id") or "") == str(moment_id).strip():
                target = item
                break
    else:
        target = moments[0]

    if target is None:
        return {
            "ok": False,
            "error": "moment_not_found",
            "message": f"No saved moment found with id '{moment_id}'.",
        }

    live = _gather_live_state(root)
    changes: list[str] = []
    if str(target.get("mode") or "talk") != live["mode"]:
        changes.append(
            f"Switch interaction mode from {live['mode'].capitalize()} to "
            f"{str(target.get('mode') or 'talk').capitalize()}."
        )
    target_focus = bool(target.get("focus_active"))
    if target_focus != bool(live["focus_active"]):
        if target_focus:
            changes.append(
                f"Turn Focus Shield on ({target.get('focus_profile') or 'deep'})."
            )
        else:
            changes.append("Turn Focus Shield off.")
    existing_lower = {a.lower() for a in live["apps"]}
    apps_to_pin = [a for a in (target.get("apps") or []) if a.lower() not in existing_lower]
    if apps_to_pin:
        changes.append(f"Pin app(s): {', '.join(apps_to_pin)}.")
    if not changes:
        changes.append("Update active moment pointer (your current mode, focus, and apps already match).")

    token = f"cont_{secrets.token_urlsafe(18)}"
    now = time.time()
    pending = dict(store.get("pending_tokens") or {})
    if len(pending) >= MAX_PENDING_TOKENS:
        oldest = sorted(pending.items(), key=lambda kv: float(kv[1].get("created_at") or 0))
        for old_tok, _ in oldest[: len(pending) - MAX_PENDING_TOKENS + 1]:
            pending.pop(old_tok, None)
    pending[token] = {
        "moment_id": target["id"],
        "label": target["label"],
        "created_at": now,
        "expires_at": now + CONFIRM_TOKEN_TTL_SECONDS,
    }
    store["pending_tokens"] = pending
    _save_store(store, root)

    plain = (
        f"Ready to restore '{target['label']}': {' '.join(changes)} "
        "Nothing has changed yet — confirm to apply."
    )
    return {
        "ok": True,
        "needs_confirm": True,
        "confirm_token": token,
        "expires_in_seconds": CONFIRM_TOKEN_TTL_SECONDS,
        "moment": target,
        "changes": changes,
        "plain_summary": plain,
        "summary": plain,
    }


def apply_restore(
    moment_id: str | None,
    confirm_token: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Validate single-use confirm_token, snapshot pre-restore state, and restore moment."""
    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "error": "confirm_token_required",
            "message": "A valid confirm_token from preview_restore is required.",
        }

    root = _resolve_root(sios_home)
    store = _load_store(root)
    pending = dict(store.get("pending_tokens") or {})
    meta = pending.pop(tok, None)
    if meta is None:
        return {
            "ok": False,
            "error": "invalid_or_expired_token",
            "message": "Confirmation token is invalid, expired, or already used. Preview again.",
        }

    expected_mid = str(meta.get("moment_id") or "")
    requested_mid = str(moment_id or "").strip() or expected_mid
    if requested_mid != expected_mid:
        store["pending_tokens"] = pending
        _save_store(store, root)
        return {
            "ok": False,
            "error": "token_moment_mismatch",
            "message": "Confirmation token does not match the requested moment.",
        }

    target = next(
        (m for m in (store.get("moments") or []) if str(m.get("id") or "") == requested_mid),
        None,
    )
    if target is None:
        store["pending_tokens"] = pending
        _save_store(store, root)
        return {
            "ok": False,
            "error": "moment_not_found",
            "message": f"Saved moment '{requested_mid}' no longer exists.",
        }

    live_before = _gather_live_state(root)
    previous_state = {
        "mode": live_before["mode"],
        "focus_active": bool(live_before["focus_active"]),
        "focus_profile": str(live_before["focus_profile"]),
        "apps": list(live_before["apps"]),
        "active_moment_id": str(store.get("active_moment_id") or ""),
    }

    applied_changes: list[str] = []
    target_mode = str(target.get("mode") or "talk")
    try:
        from sios.core.workspace_mode import set_interface_mode

        if target_mode != live_before["mode"]:
            set_interface_mode(target_mode, base_dir=root, source="session_continuity")
            applied_changes.append(f"mode -> {target_mode}")
    except Exception:
        pass

    target_focus = bool(target.get("focus_active"))
    try:
        from sios.core.focus_shield import FOCUS_PRESETS, start_focus_session, stop_focus_session

        if target_focus and not live_before["focus_active"]:
            preset = str(target.get("focus_profile") or "quiet")
            safe_preset = preset if preset in FOCUS_PRESETS else "quiet"
            start_focus_session(
                minutes=25,
                preset=safe_preset,
                label=str(target.get("label") or "Resumed session"),
                sios_home=root,
            )
            applied_changes.append(f"focus_shield -> on ({preset})")
        elif not target_focus and live_before["focus_active"]:
            stop_focus_session(reason="session_continuity_restore", sios_home=root)
            applied_changes.append("focus_shield -> off")
    except Exception:
        pass

    added_apps: list[str] = []
    existing_lower = {a.lower() for a in live_before["apps"]}
    try:
        from sios.core.app_concierge import pin_app

        for app_name in target.get("apps") or []:
            if app_name.lower() not in existing_lower:
                res = pin_app(app_name, sios_home=root)
                if res.get("ok"):
                    added_apps.append(app_name)
                    existing_lower.add(app_name.lower())
        if added_apps:
            applied_changes.append(f"pinned -> {', '.join(added_apps)}")
    except Exception:
        pass

    undo_id = f"cundo_{secrets.token_hex(6)}"
    undo_entry = {
        "undo_id": undo_id,
        "timestamp": _now_iso(),
        "moment_id": target["id"],
        "moment_label": target["label"],
        "previous_state": previous_state,
        "added_apps": added_apps,
        "applied_changes": applied_changes,
        "undone": False,
    }
    store["pending_tokens"] = pending
    store["active_moment_id"] = target["id"]
    store["undo_history"] = ([undo_entry] + list(store.get("undo_history") or []))[:MAX_UNDO_HISTORY]
    _save_store(store, root)

    plain = f"Restored '{target['label']}' ({', '.join(applied_changes) if applied_changes else 'state aligned'}). You can undo anytime."
    return {
        "ok": True,
        "undo_id": undo_id,
        "restored": target,
        "applied_changes": applied_changes,
        "plain_summary": plain,
        "summary": plain,
        "message": plain,
    }


def undo_restore(
    undo_id: str | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Revert the last (or named) session restore cleanly."""
    root = _resolve_root(sios_home)
    store = _load_store(root)
    history = list(store.get("undo_history") or [])

    target: dict[str, Any] | None = None
    for entry in history:
        if entry.get("undone"):
            continue
        if undo_id and str(entry.get("undo_id") or "") != str(undo_id).strip():
            continue
        target = entry
        break

    if target is None:
        return {
            "ok": False,
            "error": "nothing_to_undo",
            "message": "No session restore is available to undo.",
        }

    prev = dict(target.get("previous_state") or {})
    reverted_changes: list[str] = []

    try:
        from sios.core.workspace_mode import set_interface_mode

        prev_mode = str(prev.get("mode") or "talk")
        set_interface_mode(prev_mode, base_dir=root, source="session_continuity_undo")
        reverted_changes.append(f"mode -> {prev_mode}")
    except Exception:
        pass

    try:
        from sios.core.focus_shield import FOCUS_PRESETS, get_focus_status, start_focus_session, stop_focus_session

        cur_focus = bool(get_focus_status(sios_home=root).get("active"))
        prev_focus = bool(prev.get("focus_active"))
        if prev_focus and not cur_focus:
            preset = str(prev.get("focus_profile") or "quiet")
            safe_preset = preset if preset in FOCUS_PRESETS else "quiet"
            start_focus_session(
                minutes=25,
                preset=safe_preset,
                label="Restored focus state",
                sios_home=root,
            )
            reverted_changes.append(f"focus_shield -> on ({preset})")
        elif not prev_focus and cur_focus:
            stop_focus_session(reason="session_continuity_undo", sios_home=root)
            reverted_changes.append("focus_shield -> off")
    except Exception:
        pass

    try:
        from sios.core.app_concierge import unpin_app

        unpinned: list[str] = []
        for app_name in target.get("added_apps") or []:
            res = unpin_app(app_name, sios_home=root)
            if res.get("ok"):
                unpinned.append(app_name)
        if unpinned:
            reverted_changes.append(f"unpinned -> {', '.join(unpinned)}")
    except Exception:
        pass

    target["undone"] = True
    target["undone_at"] = _now_iso()
    store["active_moment_id"] = str(prev.get("active_moment_id") or "")
    store["undo_history"] = history[:MAX_UNDO_HISTORY]
    _save_store(store, root)

    plain = (
        f"Undid restore of '{target.get('moment_label') or 'moment'}' "
        f"({', '.join(reverted_changes) if reverted_changes else 'state reverted'})."
    )
    return {
        "ok": True,
        "undo_id": str(target["undo_id"]),
        "reverted": prev,
        "reverted_changes": reverted_changes,
        "plain_summary": plain,
        "summary": plain,
        "message": plain,
    }


def delete_moment(
    moment_id: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Delete one saved work moment by id."""
    mid = str(moment_id or "").strip()
    if not mid:
        return {"ok": False, "error": "moment_id_required", "message": "Provide a moment_id to delete."}
    root = _resolve_root(sios_home)
    store = _load_store(root)
    before = list(store.get("moments") or [])
    after = [m for m in before if str(m.get("id") or "") != mid]
    if len(after) == len(before):
        return {"ok": False, "error": "moment_not_found", "message": f"Moment '{mid}' not found."}
    store["moments"] = after
    if str(store.get("active_moment_id") or "") == mid:
        store["active_moment_id"] = str(after[0]["id"]) if after else ""
    _save_store(store, root)
    return {
        "ok": True,
        "deleted_id": mid,
        "remaining_count": len(after),
        "message": f"Deleted saved moment '{mid}'.",
    }
