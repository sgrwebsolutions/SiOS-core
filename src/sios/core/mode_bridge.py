"""Seamless Talk / Hybrid / Manual Mode Switcher & Calm Struggle-Assist Engine (ADR 0139).

Persists the user's mode state, dismissed assist hints, and bounded 20-entry undo
history in SIOS_HOME/mode_bridge.json (0o600 atomic writes, secret-scrubbed).

Modes:
- talk:   Central Breath bar comes first; desktop tucked away so you can talk
          to your PC like a human.
- hybrid: Normal desktop plus a calm Breath helper that notices friction and
          gently asks "Need a hand? Is this what you wanted to do?" with a
          preview-first plan.
- manual: Pure classic desktop; SiOS stays completely silent and out of the way
          until you call it.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MODE_BRIDGE_FILENAME = "mode_bridge.json"
VALID_MODES: tuple[str, ...] = ("talk", "hybrid", "manual")
DEFAULT_MODE = "hybrid"
MAX_MODE_HISTORY = 20
MAX_DISMISSED_CODES = 50

MODE_SPECS: dict[str, dict[str, str]] = {
    "talk": {
        "id": "talk",
        "label": "Talk",
        "description": (
            "Central Breath bar comes first with the desktop tucked away — "
            "just talk to your PC like a human."
        ),
    },
    "hybrid": {
        "id": "hybrid",
        "label": "Hybrid",
        "description": (
            "Normal desktop plus a calm Breath helper that gently offers a hand "
            "only when you hit friction."
        ),
    },
    "manual": {
        "id": "manual",
        "label": "Manual",
        "description": (
            "Pure classic desktop. SiOS stays completely silent and out of the way "
            "until you call it."
        ),
    },
}

_MODE_ALIASES: dict[str, str] = {
    "breath": "talk",
    "voice": "talk",
    "chat": "talk",
    "classic": "manual",
    "desktop": "manual",
    "quiet": "manual",
    "both": "hybrid",
    "assist": "hybrid",
}

_ASSIST_CATALOG: dict[str, dict[str, str]] = {
    "missing_app": {
        "code": "missing_app",
        "question": (
            "It looks like you're trying to open an app that isn't installed yet "
            "— is this what you wanted to do?"
        ),
        "suggested_prompt": "find and preview installing that app safely",
        "capability": "app_concierge",
    },
    "file_not_found": {
        "code": "file_not_found",
        "question": (
            "It looks like you're trying to find or recover a missing file "
            "— is this what you wanted to do?"
        ),
        "suggested_prompt": "help me find or recover my missing file",
        "capability": "file_recovery",
    },
    "exe_or_dmg_click": {
        "code": "exe_or_dmg_click",
        "question": (
            "It looks like you're trying to run a Windows or Mac installer file "
            "— is this what you wanted to do?"
        ),
        "suggested_prompt": "check how to run this installer file safely",
        "capability": "open_anything",
    },
    "slow_pc": {
        "code": "slow_pc",
        "question": (
            "It looks like your PC is feeling sluggish or running low on space "
            "— is this what you wanted to do?"
        ),
        "suggested_prompt": "why is my laptop so slow lately",
        "capability": "live_explainer",
    },
    "permission_blocked": {
        "code": "permission_blocked",
        "question": (
            "It looks like a folder or action blocked access "
            "— is this what you wanted to do?"
        ),
        "suggested_prompt": "run a quick self-check to see what blocked access",
        "capability": "self_repair",
    },
    "offline_error": {
        "code": "offline_error",
        "question": (
            "It looks like your internet connection dropped while trying to reach something "
            "— is this what you wanted to do?"
        ),
        "suggested_prompt": "check why my internet or wifi is offline",
        "capability": "os_checkup",
    },
}

_FRIENDLY_ERROR_SIGNAL_MAP: dict[str, str] = {
    "missing_binary": "missing_app",
    "file_not_found": "file_not_found",
    "permission_denied": "permission_blocked",
    "secret_file_blocked": "permission_blocked",
    "network_offline": "offline_error",
    "timeout": "offline_error",
    "disk_full": "slow_pc",
    "port_busy": "slow_pc",
    "out_of_memory": "slow_pc",
}

_CODE_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_home(
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> Path:
    chosen = sios_home if sios_home is not None else base_dir
    if chosen is not None:
        return Path(chosen).expanduser().resolve()
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    from sios.paths import sios_home as default_sios_home

    return default_sios_home().resolve()


def _store_path(base: Path) -> Path:
    return base / MODE_BRIDGE_FILENAME


def _scrub(text: str, *, max_len: int = 160) -> str:
    from sios.core.human_errors import scrub_error_text

    return scrub_error_text(str(text or ""), max_len=max_len)


def _clean_code(code: str) -> str:
    cleaned = _CODE_CLEAN_RE.sub("_", str(code or "").strip().lower()).strip("_")
    return cleaned[:64]


def normalize_mode(value: str | None) -> str:
    """Validate and normalize a mode name to talk, hybrid, or manual."""
    raw = str(value or "").strip().lower()
    resolved = _MODE_ALIASES.get(raw, raw)
    if resolved not in VALID_MODES:
        valid = ", ".join(VALID_MODES)
        raise ValueError(f"Unknown mode '{value}'. Choose one of: {valid}.")
    return resolved


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    import secrets

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _load_raw(base: Path) -> dict[str, Any]:
    path = _store_path(base)
    if not path.is_file():
        return {
            "schema_version": 1,
            "mode": DEFAULT_MODE,
            "dismissed_codes": [],
            "history": [],
            "last_changed": "",
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not dict")
    except Exception:
        return {
            "schema_version": 1,
            "mode": DEFAULT_MODE,
            "dismissed_codes": [],
            "history": [],
            "last_changed": "",
        }
    mode = str(data.get("mode") or DEFAULT_MODE).strip().lower()
    if mode not in VALID_MODES:
        mode = DEFAULT_MODE
    dismissed = [
        _clean_code(c)
        for c in (data.get("dismissed_codes") or [])
        if _clean_code(str(c))
    ]
    history = [h for h in (data.get("history") or []) if isinstance(h, dict)][-MAX_MODE_HISTORY:]
    return {
        "schema_version": 1,
        "mode": mode,
        "dismissed_codes": list(dict.fromkeys(dismissed))[:MAX_DISMISSED_CODES],
        "history": history,
        "last_changed": str(data.get("last_changed") or ""),
    }


def _format_state(raw: dict[str, Any]) -> dict[str, Any]:
    mode = raw["mode"]
    spec = MODE_SPECS[mode]
    history = raw["history"]
    return {
        "ok": True,
        "mode": mode,
        "label": spec["label"],
        "description": spec["description"],
        "assist_enabled": mode != "manual",
        "dismissed_codes": list(raw["dismissed_codes"]),
        "history_count": len(history),
        "last_changed": str(raw.get("last_changed") or ""),
        "available_modes": [dict(MODE_SPECS[m]) for m in VALID_MODES],
    }


def _sync_workspace_mode(target: str, base: Path, source: str) -> None:
    try:
        from sios.core.workspace_mode import set_interface_mode

        set_interface_mode(target, base, source=source)
    except Exception:
        pass


def get_mode_state(
    *,
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return the current Talk / Hybrid / Manual mode bridge state."""
    base = _resolve_home(sios_home, base_dir)
    return _format_state(_load_raw(base))


def switch_mode(
    target_mode: str,
    reason: str = "",
    *,
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    import secrets

    """Reversibly switch between Talk, Hybrid, and Manual modes."""
    target = normalize_mode(target_mode)
    base = _resolve_home(sios_home, base_dir)
    raw = _load_raw(base)
    previous = raw["mode"]
    now = _utc_now_iso()
    clean_reason = _scrub(reason, max_len=120) if reason else ""

    undo_id = ""
    changed = previous != target
    if changed:
        undo_id = f"mb-{secrets.token_hex(4)}"
        raw["history"].append(
            {
                "undo_id": undo_id,
                "timestamp": now,
                "from_mode": previous,
                "to_mode": target,
                "reason": clean_reason,
                "undone": False,
            }
        )
        raw["history"] = raw["history"][-MAX_MODE_HISTORY:]
        raw["mode"] = target
        raw["last_changed"] = now
    elif not _store_path(base).is_file():
        raw["mode"] = target
        raw["last_changed"] = now

    _atomic_write_json(_store_path(base), raw)
    _sync_workspace_mode(target, base, source="mode_bridge")

    state = _format_state(raw)
    state.update(
        {
            "changed": changed,
            "previous_mode": previous,
            "undo_id": undo_id,
            "summary": (
                f"Switched from {MODE_SPECS[previous]['label']} to {MODE_SPECS[target]['label']} mode."
                if changed
                else f"Already in {MODE_SPECS[target]['label']} mode."
            ),
        }
    )
    return state


def undo_last_mode_switch(
    undo_id: str | None = None,
    *,
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Undo a recent mode switch (latest or by undo_id) cleanly."""
    base = _resolve_home(sios_home, base_dir)
    raw = _load_raw(base)
    history = raw["history"]
    target_entry: dict[str, Any] | None = None
    for item in reversed(history):
        if item.get("undone"):
            continue
        if undo_id and str(item.get("undo_id") or "") != str(undo_id):
            continue
        target_entry = item
        break

    if target_entry is None:
        return {
            "ok": False,
            "error": "nothing_to_undo",
            "message": "There is no recent mode switch left to undo.",
            "mode": raw["mode"],
        }

    previous = raw["mode"]
    restore_to = normalize_mode(str(target_entry.get("from_mode") or DEFAULT_MODE))
    now = _utc_now_iso()
    target_entry["undone"] = True
    target_entry["undone_at"] = now
    raw["mode"] = restore_to
    raw["last_changed"] = now
    _atomic_write_json(_store_path(base), raw)
    _sync_workspace_mode(restore_to, base, source="mode_bridge_undo")

    state = _format_state(raw)
    state.update(
        {
            "restored_mode": restore_to,
            "previous_mode": previous,
            "undo_id": str(target_entry.get("undo_id") or ""),
            "summary": (
                f"Restored {MODE_SPECS[restore_to]['label']} mode "
                f"(undid switch to {MODE_SPECS[previous]['label']})."
            ),
        }
    )
    return state


def dismiss_assist_hint(
    code: str,
    *,
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Dismiss an assist hint code so SiOS never nags about it again."""
    cleaned = _clean_code(code)
    if not cleaned:
        raise ValueError("Please provide a valid assist hint code to dismiss.")
    base = _resolve_home(sios_home, base_dir)
    raw = _load_raw(base)
    dismissed = list(raw["dismissed_codes"])
    if cleaned not in dismissed:
        dismissed.append(cleaned)
    raw["dismissed_codes"] = dismissed[-MAX_DISMISSED_CODES:]
    _atomic_write_json(_store_path(base), raw)
    return {
        "ok": True,
        "code": cleaned,
        "dismissed_codes": list(raw["dismissed_codes"]),
        "summary": f"Got it — SiOS won't ask about '{cleaned}' again.",
    }


def reset_dismissed_hints(
    *,
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Clear all dismissed assist hint codes."""
    base = _resolve_home(sios_home, base_dir)
    raw = _load_raw(base)
    cleared = len(raw["dismissed_codes"])
    raw["dismissed_codes"] = []
    _atomic_write_json(_store_path(base), raw)
    return {
        "ok": True,
        "cleared_count": cleared,
        "dismissed_codes": [],
        "summary": "Cleared dismissed helper hints.",
    }


def _is_focus_shield_active(base: Path) -> bool:
    try:
        from sios.core.focus_shield import get_focus_status

        st = get_focus_status(sios_home=base)
        return bool(isinstance(st, dict) and st.get("active"))
    except Exception:
        return False


def _extract_candidates(
    signals: Any,
    base: Path,
) -> list[tuple[str, str]]:
    """Return ordered list of (canonical_signal_code, source_tag)."""
    out: list[tuple[str, str]] = []
    if signals is not None:
        items = [signals] if isinstance(signals, (str, dict)) else list(signals)
        for item in items:
            raw_code = item.get("code") if isinstance(item, dict) else item
            cleaned = _clean_code(str(raw_code or ""))
            mapped = _FRIENDLY_ERROR_SIGNAL_MAP.get(cleaned, cleaned)
            if mapped in _ASSIST_CATALOG:
                out.append((mapped, "explicit_signal"))

    try:
        from sios.core.human_errors import get_recent_friendly_errors

        recent = get_recent_friendly_errors(limit=5, sios_home=base)
        for entry in recent:
            err_code = _clean_code(str(entry.get("code") or ""))
            mapped = _FRIENDLY_ERROR_SIGNAL_MAP.get(err_code, err_code)
            if mapped in _ASSIST_CATALOG:
                out.append((mapped, "friendly_errors"))
    except Exception:
        pass
    return out


def evaluate_struggle_assist(
    signals: Any = None,
    *,
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """100% offline, zero-telemetry calm friction detector.

    Never auto-executes anything. Stays completely silent in Manual mode and
    while Focus Shield is active, and respects every dismissed hint code.
    """
    base = _resolve_home(sios_home, base_dir)
    raw = _load_raw(base)
    mode = raw["mode"]

    if mode == "manual":
        return {
            "ok": True,
            "should_offer": False,
            "reason": "manual_mode_quiet",
            "mode": mode,
        }

    if _is_focus_shield_active(base):
        return {
            "ok": True,
            "should_offer": False,
            "reason": "focus_shield_active",
            "mode": mode,
        }

    dismissed = set(raw["dismissed_codes"])
    candidates = _extract_candidates(signals, base)
    had_dismissed = False

    for code, source_tag in candidates:
        if code in dismissed:
            had_dismissed = True
            continue
        rule = _ASSIST_CATALOG[code]
        return {
            "ok": True,
            "should_offer": True,
            "mode": mode,
            "code": rule["code"],
            "headline": "Need a hand?",
            "question": rule["question"],
            "suggested_prompt": rule["suggested_prompt"],
            "capability": rule["capability"],
            "preview_only": True,
            "source": source_tag,
        }

    return {
        "ok": True,
        "should_offer": False,
        "reason": "all_dismissed" if had_dismissed else "no_friction_detected",
        "mode": mode,
    }
