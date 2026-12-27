"""'Pick Up Where I Left Off' Smart Workspaces (ADR 0106).

Lets users save, switch, and resume named workspaces/moments in one plain-English
sentence (e.g., "Study", "Gaming", "Work", "Focus"):
- Snapshots real live state from workspace_mode.py (Talk/Hybrid/Manual),
  hardware_tuner.py (eco/balanced/full), and human_settings.py
  (text_size, high_contrast, warm_screen, quiet_mode, voice_muted, voice_speed).
- Optional working folder strictly validated against the Audit 4 allowlist
  (Documents, Downloads, Pictures, Music, Videos, Desktop), symlink-safe,
  rejecting hidden/secret paths.
- Atomic one-click Undo of the last workspace switch.
- Two-step single-use confirm_token bound to workspace name before deleting.
- 100% local persistence in SIOS_HOME/workspaces.json (0o600), zero sudo, zero cloud.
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

from sios.core.atomic import write_atomic_json
from sios.core.hardware_tuner import (
    VALID_TUNING_PROFILES,
    get_tuning_profile,
    normalize_tuning_profile,
    set_tuning_profile,
)
from sios.core.human_settings import (
    LOCAL_DEFAULTS as HUMAN_LOCAL_DEFAULTS,
    apply_human_setting,
    get_human_settings,
)
from sios.core.workspace_mode import (
    VALID_INTERFACE_MODES,
    get_interface_mode,
    normalize_interface_mode,
    set_interface_mode,
)
from sios.paths import sios_home
from sios.security.guard import (
    ALLOWED_USER_HOME_DIRS,
    check_user_file_access,
    has_hidden_component,
    is_secret_path,
)
from sios.ui.home_scope import HOME_LOCK

WORKSPACES_FILENAME = "workspaces.json"
MAX_WORKSPACES = 40
MAX_PENDING_DELETES = 20
DELETE_TOKEN_TTL_SEC = 600.0
MAX_NAME_LEN = 60
MAX_NOTE_LEN = 200

HUMAN_COMFORT_KEYS: tuple[str, ...] = (
    "text_size",
    "high_contrast",
    "warm_screen",
    "quiet_mode",
    "voice_muted",
    "voice_speed",
)

_SHELL_META_RE = re.compile(r"(?:[;|\x60]|&&|\|\||\$\(|\n|\r)")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resolve_root(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir).resolve() if base_dir is not None else sios_home()


def _workspaces_path(base_dir: Path | str | None = None) -> Path:
    return _resolve_root(base_dir) / WORKSPACES_FILENAME


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_json(path, payload)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _default_store() -> dict[str, Any]:
    return {
        "version": 1,
        "last_active": None,
        "workspaces": {},
        "undo_state": None,
        "pending_deletes": {},
    }


def _load_store(base_dir: Path | str | None = None) -> dict[str, Any]:
    path = _workspaces_path(base_dir)
    data = _default_store()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("workspaces"), dict):
                    data["workspaces"] = raw["workspaces"]
                if isinstance(raw.get("last_active"), str) or raw.get("last_active") is None:
                    data["last_active"] = raw.get("last_active")
                if isinstance(raw.get("undo_state"), dict):
                    data["undo_state"] = raw["undo_state"]
                if isinstance(raw.get("pending_deletes"), dict):
                    data["pending_deletes"] = raw["pending_deletes"]
        except (OSError, json.JSONDecodeError):
            pass
    return data


def _sanitize_name(name: str) -> tuple[bool, str, str]:
    clean = _CTRL_RE.sub(" ", str(name or "")).strip()
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        return False, "", "Please give your workspace a short name (for example, Study or Gaming)."
    if len(clean) > MAX_NAME_LEN:
        return False, "", f"Workspace name must be {MAX_NAME_LEN} characters or fewer."
    if _SHELL_META_RE.search(clean):
        return False, "", "Workspace name cannot contain shell operators or control characters."
    slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")
    if not slug:
        return False, "", "Workspace name must contain letters or numbers."
    return True, clean, slug


def _sanitize_note(note: str | None) -> str:
    clean = _CTRL_RE.sub(" ", str(note or "")).strip()
    clean = re.sub(r"\s+", " ", clean)
    return clean[:MAX_NOTE_LEN]


def _validate_workspace_folder(
    folder: Path | str | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[bool, str, str | None, str | None]:
    """Validate optional folder strictly against the Audit 4 allowlist (symlink-safe)."""
    if folder is None or not str(folder).strip():
        return True, "ok", None, None

    raw_str = str(folder).strip()
    if _SHELL_META_RE.search(raw_str):
        return False, "Refused: folder path cannot contain shell operators.", None, None

    home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    raw_expanded_str = raw_str
    if raw_str == "~" or raw_str.startswith("~/"):
        raw_expanded_str = str(home / raw_str[2:]) if raw_str.startswith("~/") else str(home)
    p_raw = Path(os.path.expanduser(raw_expanded_str))
    if not p_raw.is_absolute():
        p_raw = home / p_raw

    blocked, why = is_secret_path(p_raw)
    if blocked:
        return False, f"Refused: {why}.", None, None

    allowed, _req_confirm, access_why = check_user_file_access(
        p_raw,
        operation="read",
        confirmed=False,
        home_dir=home,
    )
    if not allowed:
        return False, f"Refused: {access_why}", None, None

    real = Path(os.path.realpath(str(p_raw)))
    blocked_real, why_real = is_secret_path(real)
    if blocked_real:
        return False, f"Refused: {why_real}.", None, None

    try:
        rel_real = real.relative_to(home)
    except ValueError:
        return (
            False,
            "Refused: folder must stay inside Documents, Downloads, Pictures, Music, Videos, or Desktop.",
            None,
            None,
        )

    if not rel_real.parts or rel_real.parts[0] not in ALLOWED_USER_HOME_DIRS:
        return (
            False,
            "Refused: folder must stay inside Documents, Downloads, Pictures, Music, Videos, or Desktop.",
            None,
            None,
        )

    if has_hidden_component(rel_real):
        return False, "Refused: hidden folders (starting with '.') are not allowed.", None, None

    try:
        rel_raw = p_raw.relative_to(home)
        if has_hidden_component(rel_raw):
            return False, "Refused: hidden folders (starting with '.') are not allowed.", None, None
    except ValueError:
        pass

    return True, "ok", str(real), rel_real.parts[0]


def _capture_live_state(base_dir: Path | str | None = None) -> dict[str, Any]:
    """Snapshot real live state from workspace_mode, hardware_tuner, and human_settings."""
    mode_info = get_interface_mode(base_dir=base_dir)
    power_info = get_tuning_profile(base_dir=base_dir)
    hs_info = get_human_settings(base_dir=base_dir)
    hs_settings = hs_info.get("settings") if isinstance(hs_info.get("settings"), dict) else {}

    comfort: dict[str, Any] = {}
    for key in HUMAN_COMFORT_KEYS:
        comfort[key] = hs_settings.get(key, HUMAN_LOCAL_DEFAULTS[key])

    return {
        "interface_mode": str(mode_info.get("mode") or "talk"),
        "power_profile": str(power_info.get("profile") or "balanced"),
        "human_settings": comfort,
    }


def _apply_live_state(
    state: dict[str, Any],
    *,
    base_dir: Path | str | None = None,
    source: str = "smart_resume",
) -> dict[str, Any]:
    """Atomically apply interface_mode, power_profile, and human_settings."""
    target_mode = normalize_interface_mode(str(state.get("interface_mode") or "talk"))
    if target_mode not in VALID_INTERFACE_MODES:
        target_mode = "talk"
    target_power = normalize_tuning_profile(str(state.get("power_profile") or "balanced"))
    if target_power not in VALID_TUNING_PROFILES:
        target_power = "balanced"

    set_interface_mode(target_mode, base_dir=base_dir, source=source)
    set_tuning_profile(target_power, base_dir=base_dir, source=source)

    current_hs = get_human_settings(base_dir=base_dir).get("settings") or {}
    target_hs = state.get("human_settings") if isinstance(state.get("human_settings"), dict) else {}
    for key in HUMAN_COMFORT_KEYS:
        desired = target_hs.get(key, HUMAN_LOCAL_DEFAULTS[key])
        if current_hs.get(key) != desired:
            apply_human_setting(key=key, value=desired, base_dir=base_dir, source=source)

    return _capture_live_state(base_dir=base_dir)


def _format_state_highlights(state: dict[str, Any]) -> str:
    mode_lbl = str(state.get("interface_mode") or "talk").capitalize()
    power_lbl = str(state.get("power_profile") or "balanced").capitalize()
    hs = state.get("human_settings") if isinstance(state.get("human_settings"), dict) else {}
    extras: list[str] = []
    if hs.get("text_size") and hs.get("text_size") != "normal":
        extras.append(f"{str(hs['text_size']).replace('_', ' ')} text")
    if hs.get("high_contrast"):
        extras.append("high contrast")
    if hs.get("warm_screen"):
        extras.append("warm screen")
    if hs.get("quiet_mode"):
        extras.append("quiet mode")
    if hs.get("voice_muted"):
        extras.append("voice muted")
    if hs.get("voice_speed") and hs.get("voice_speed") != "normal":
        extras.append(f"{hs['voice_speed']} voice")
    base = f"{mode_lbl} mode, {power_lbl} power"
    if extras:
        return f"{base} ({', '.join(extras)})"
    return base


def _prune_pending_deletes(pending: dict[str, Any], now_ts: float) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for tok, info in pending.items():
        if not isinstance(info, dict):
            continue
        if float(info.get("expires_at") or 0.0) > now_ts:
            cleaned[tok] = info
    if len(cleaned) > MAX_PENDING_DELETES:
        ordered = sorted(cleaned.items(), key=lambda kv: float(kv[1].get("expires_at") or 0.0))
        cleaned = dict(ordered[-MAX_PENDING_DELETES:])
    return cleaned


def _find_workspace_slug(workspaces: dict[str, Any], name: str) -> str | None:
    raw = str(name or "").strip().lower()
    if not raw:
        return None
    slug_guess = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if slug_guess in workspaces:
        return slug_guess
    for slug, entry in workspaces.items():
        if isinstance(entry, dict) and str(entry.get("name") or "").strip().lower() == raw:
            return slug
    return None


def save_workspace(
    name: str,
    note: str = "",
    folder: Path | str | None = None,
    *,
    base_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Snapshot real live state and save a named workspace."""
    ok_name, display_name, slug_or_err = _sanitize_name(name)
    if not ok_name:
        return {"ok": False, "error": "invalid_name", "message": slug_or_err}
    slug = slug_or_err

    ok_folder, folder_msg, resolved_folder, folder_label = _validate_workspace_folder(
        folder,
        home_dir=home_dir,
    )
    if not ok_folder:
        return {"ok": False, "error": "folder_refused", "message": folder_msg}

    clean_note = _sanitize_note(note)
    with HOME_LOCK:
        store = _load_store(base_dir)
        workspaces = store["workspaces"]
        if slug not in workspaces and len(workspaces) >= MAX_WORKSPACES:
            return {
                "ok": False,
                "error": "workspace_limit_reached",
                "message": f"You can save up to {MAX_WORKSPACES} workspaces. Delete an old one first.",
            }

        live_state = _capture_live_state(base_dir=base_dir)
        now_iso = _now_iso()
        existing = workspaces.get(slug) if isinstance(workspaces.get(slug), dict) else {}
        entry: dict[str, Any] = {
            "slug": slug,
            "name": display_name,
            "note": clean_note,
            "folder": resolved_folder,
            "folder_label": folder_label,
            "interface_mode": live_state["interface_mode"],
            "power_profile": live_state["power_profile"],
            "human_settings": dict(live_state["human_settings"]),
            "created_at": str(existing.get("created_at") or now_iso),
            "updated_at": now_iso,
            "last_resumed_at": existing.get("last_resumed_at"),
            "highlights": _format_state_highlights(live_state),
        }
        workspaces[slug] = entry
        store["last_active"] = display_name
        _write_private_json(_workspaces_path(base_dir), store)

    msg = f"Saved workspace '{display_name}' ({entry['highlights']})."
    if clean_note:
        msg += f" Note: {clean_note}."
    if folder_label:
        msg += f" Folder: {folder_label}."
    return {
        "ok": True,
        "workspace": entry,
        "last_active": display_name,
        "can_undo": bool(store.get("undo_state")),
        "message": msg,
    }


def list_workspaces(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Return saved smart workspaces, last_active, and Undo availability."""
    with HOME_LOCK:
        store = _load_store(base_dir)
        raw_ws = store.get("workspaces") or {}
        items = [dict(v) for v in raw_ws.values() if isinstance(v, dict)]
        items.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        undo_state = store.get("undo_state")
        can_undo = isinstance(undo_state, dict) and bool(undo_state.get("state"))
        undo_summary = ""
        if can_undo:
            target_nm = str(undo_state.get("switched_to") or "last switch")
            undo_summary = f"Revert switch to {target_nm}"
        return {
            "ok": True,
            "workspaces": items,
            "count": len(items),
            "last_active": store.get("last_active"),
            "can_undo": can_undo,
            "undo_summary": undo_summary,
        }


def resume_workspace(
    name: str | None = None,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Resume a named workspace (or the last active one), storing current state for Undo."""
    with HOME_LOCK:
        store = _load_store(base_dir)
        workspaces = store.get("workspaces") or {}
        if not workspaces:
            return {
                "ok": False,
                "error": "no_workspaces",
                "message": "No saved workspaces yet. Save one first (for example: 'save my workspace as Study').",
            }

        req = str(name or "").strip()
        target_slug: str | None = None
        if not req or req.lower() in ("last", "previous", "latest"):
            last_name = str(store.get("last_active") or "").strip()
            if last_name:
                target_slug = _find_workspace_slug(workspaces, last_name)
            if target_slug is None:
                ordered = sorted(
                    workspaces.items(),
                    key=lambda kv: str((kv[1] or {}).get("updated_at") or ""),
                    reverse=True,
                )
                target_slug = ordered[0][0]
        else:
            target_slug = _find_workspace_slug(workspaces, req)

        if target_slug is None or target_slug not in workspaces:
            return {
                "ok": False,
                "error": "workspace_not_found",
                "message": f"I could not find a saved workspace named '{req}'.",
            }

        entry = workspaces[target_slug]
        previous_state = _capture_live_state(base_dir=base_dir)
        store["undo_state"] = {
            "captured_at": _now_iso(),
            "previous_last_active": store.get("last_active"),
            "switched_to": entry.get("name"),
            "state": previous_state,
        }

        target_state = {
            "interface_mode": entry.get("interface_mode", "talk"),
            "power_profile": entry.get("power_profile", "balanced"),
            "human_settings": dict(entry.get("human_settings") or {}),
        }
        applied = _apply_live_state(target_state, base_dir=base_dir, source="smart_resume")
        entry["last_resumed_at"] = _now_iso()
        entry["highlights"] = _format_state_highlights(applied)
        store["last_active"] = entry["name"]
        _write_private_json(_workspaces_path(base_dir), store)

    parts = [f"Picked up where you left off in {entry['name']}: {entry['highlights']}."]
    if entry.get("folder"):
        parts.append(f"Folder ready: {entry.get('folder_label') or entry['folder']}.")
    if entry.get("note"):
        parts.append(f"Note: {entry['note']}.")
    parts.append("Say 'undo workspace switch' anytime to switch back.")
    return {
        "ok": True,
        "workspace": dict(entry),
        "applied_state": applied,
        "last_active": entry["name"],
        "can_undo": True,
        "message": " ".join(parts),
    }


def undo_workspace_switch(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Atomically revert to the state captured before the last resume_workspace call."""
    with HOME_LOCK:
        store = _load_store(base_dir)
        undo_state = store.get("undo_state")
        if not isinstance(undo_state, dict) or not isinstance(undo_state.get("state"), dict):
            return {
                "ok": False,
                "error": "nothing_to_undo",
                "message": "There is no recent workspace switch to undo.",
            }

        prev_state = undo_state["state"]
        switched_to = str(undo_state.get("switched_to") or "that workspace")
        restored = _apply_live_state(prev_state, base_dir=base_dir, source="smart_resume_undo")
        store["last_active"] = undo_state.get("previous_last_active")
        store["undo_state"] = None
        _write_private_json(_workspaces_path(base_dir), store)

    highlights = _format_state_highlights(restored)
    return {
        "ok": True,
        "undone": True,
        "restored_state": restored,
        "last_active": store.get("last_active"),
        "can_undo": False,
        "message": f"Switched back to how things were before {switched_to}: {highlights}.",
    }


def request_delete_workspace(
    name: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Step 1 of 2: issue a single-use confirm_token bound to a workspace name."""
    with HOME_LOCK:
        store = _load_store(base_dir)
        workspaces = store.get("workspaces") or {}
        slug = _find_workspace_slug(workspaces, name)
        if slug is None:
            return {
                "ok": False,
                "error": "workspace_not_found",
                "message": f"I could not find a saved workspace named '{name}'.",
            }
        entry = workspaces[slug]
        now_ts = time.time()
        pending = _prune_pending_deletes(store.get("pending_deletes") or {}, now_ts)
        token = secrets.token_urlsafe(24)
        pending[token] = {
            "slug": slug,
            "name": entry["name"],
            "expires_at": now_ts + DELETE_TOKEN_TTL_SEC,
        }
        store["pending_deletes"] = pending
        _write_private_json(_workspaces_path(base_dir), store)

    return {
        "ok": True,
        "needs_confirm": True,
        "confirm_token": token,
        "workspace": entry["name"],
        "message": f"Confirm deleting workspace '{entry['name']}' using this one-time confirmation token.",
    }


def delete_workspace(
    name: str,
    confirm_token: str | None = None,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Step 2 of 2: verify single-use confirm_token bound to workspace name and delete."""
    tok = str(confirm_token or "").strip()
    if not tok:
        return {
            "ok": False,
            "needs_confirm": True,
            "error": "confirm_token_required",
            "message": "Deleting a workspace requires a one-time confirmation token.",
        }

    with HOME_LOCK:
        store = _load_store(base_dir)
        workspaces = store.get("workspaces") or {}
        slug = _find_workspace_slug(workspaces, name)
        if slug is None:
            return {
                "ok": False,
                "error": "workspace_not_found",
                "message": f"I could not find a saved workspace named '{name}'.",
            }

        now_ts = time.time()
        pending = _prune_pending_deletes(store.get("pending_deletes") or {}, now_ts)
        token_info = pending.get(tok)
        if not isinstance(token_info, dict) or token_info.get("slug") != slug:
            store["pending_deletes"] = pending
            _write_private_json(_workspaces_path(base_dir), store)
            return {
                "ok": False,
                "error": "invalid_confirm_token",
                "message": "Confirmation token is invalid, expired, already used, or bound to a different workspace.",
            }

        # Consume single-use token
        pending.pop(tok, None)
        removed = workspaces.pop(slug)
        store["pending_deletes"] = pending
        if store.get("last_active") == removed.get("name"):
            if workspaces:
                ordered = sorted(
                    workspaces.items(),
                    key=lambda kv: str((kv[1] or {}).get("updated_at") or ""),
                    reverse=True,
                )
                store["last_active"] = ordered[0][1].get("name")
            else:
                store["last_active"] = None
        _write_private_json(_workspaces_path(base_dir), store)

    return {
        "ok": True,
        "deleted": removed["name"],
        "remaining": len(workspaces),
        "last_active": store.get("last_active"),
        "message": f"Deleted workspace '{removed['name']}'.",
    }
