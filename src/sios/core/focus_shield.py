"""Plain-English Focus & Distraction Shield (ADR 0115).

100%-local, reversible user-space focus session manager stored under SIOS_HOME.
Zero sudo, zero /etc/hosts edits, zero root modifications.

State files (both written atomically with 0o600 permissions):
- SIOS_HOME/focus_state.json
- SIOS_HOME/focus_history.json
"""

from __future__ import annotations

import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.core.human_settings import apply_human_setting, get_human_settings

MIN_FOCUS_MINUTES = 5
MAX_FOCUS_MINUTES = 240
MAX_HISTORY_ENTRIES = 100
RECENT_HISTORY_LIMIT = 10

FOCUS_PRESETS: dict[str, dict[str, Any]] = {
    "quiet": {
        "id": "quiet",
        "label": "Quiet Shield",
        "description": "Mutes notifications while keeping your current layout and power mode.",
        "settings": {
            "quiet_mode": True,
        },
    },
    "deep": {
        "id": "deep",
        "label": "Deep Focus",
        "description": "Mutes notifications, switches to calm Talk view, and sets Balanced power.",
        "settings": {
            "quiet_mode": True,
            "interface_mode": "talk",
            "power_profile": "balanced",
        },
    },
    "reading": {
        "id": "reading",
        "label": "Reading & Study",
        "description": "Mutes notifications, warms the screen for eye comfort, and uses quiet Eco power.",
        "settings": {
            "quiet_mode": True,
            "warm_screen": True,
            "power_profile": "eco",
        },
    },
}


def _utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_sios_home(
    sios_home: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> Path:
    chosen = sios_home if sios_home is not None else base_dir
    if chosen is not None:
        return Path(chosen)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _state_path(root: Path) -> Path:
    return root / "focus_state.json"


def _history_path(root: Path) -> Path:
    return root / "focus_history.json"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _format_remaining(seconds: int) -> str:
    secs = max(0, int(seconds))
    mins, rem = divmod(secs, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m"
    if mins > 0:
        return f"{mins}m {rem:02d}s"
    return f"{rem}s"


def _normalize_preset(preset: str | None) -> str:
    clean = str(preset or "quiet").strip().lower()
    if clean not in FOCUS_PRESETS:
        valid = ", ".join(sorted(FOCUS_PRESETS))
        raise ValueError(f"Unknown focus preset '{preset}'. Choose one of: {valid}.")
    return clean


def _clamp_minutes(minutes: Any) -> tuple[int, bool]:
    try:
        val = int(round(float(minutes)))
    except (TypeError, ValueError):
        val = 25
    clamped = max(MIN_FOCUS_MINUTES, min(MAX_FOCUS_MINUTES, val))
    return clamped, (clamped != val)


def _restore_snapshot(root: Path, snapshot: dict[str, Any]) -> dict[str, Any]:
    restored: dict[str, Any] = {}
    if not isinstance(snapshot, dict):
        return restored
    for key, prev_val in snapshot.items():
        if key not in ("quiet_mode", "warm_screen", "interface_mode", "power_profile"):
            continue
        try:
            apply_human_setting(
                key=key,
                value=prev_val,
                base_dir=root,
                source="focus_shield_restore",
            )
            restored[key] = prev_val
        except Exception:
            continue
    return restored


def _append_history(root: Path, entry: dict[str, Any]) -> list[dict[str, Any]]:
    history = _load_json(_history_path(root), [])
    if not isinstance(history, list):
        history = []
    history.append(entry)
    trimmed = history[-MAX_HISTORY_ENTRIES:]
    _atomic_write_json(_history_path(root), trimmed)
    return trimmed


def _recent_history(root: Path) -> list[dict[str, Any]]:
    history = _load_json(_history_path(root), [])
    if not isinstance(history, list):
        return []
    return list(reversed(history[-RECENT_HISTORY_LIMIT:]))


def _list_presets() -> list[dict[str, Any]]:
    return [
        {
            "id": spec["id"],
            "label": spec["label"],
            "description": spec["description"],
            "settings": dict(spec["settings"]),
        }
        for spec in FOCUS_PRESETS.values()
    ]


def _finalize_session(
    root: Path,
    state: dict[str, Any],
    *,
    reason: str,
    now_ts: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    snapshot = state.get("previous_snapshot") if isinstance(state.get("previous_snapshot"), dict) else {}
    restored = _restore_snapshot(root, snapshot)
    started_epoch = float(state.get("started_at_epoch") or now_ts)
    elapsed_seconds = max(0, int(round(now_ts - started_epoch)))
    entry = {
        "session_id": str(state.get("session_id") or ""),
        "label": str(state.get("label") or "Deep Focus"),
        "preset": str(state.get("preset") or "quiet"),
        "planned_minutes": int(state.get("minutes") or 25),
        "elapsed_seconds": elapsed_seconds,
        "started_at": str(state.get("started_at") or _utc_iso(started_epoch)),
        "ended_at": _utc_iso(now_ts),
        "reason": str(reason or "user_ended"),
        "restored": restored,
    }
    _append_history(root, entry)
    _atomic_write_json(
        _state_path(root),
        {
            "active": False,
            "updated_at": _utc_iso(now_ts),
            "last_ended_reason": entry["reason"],
        },
    )
    return entry, restored


def get_focus_status(
    sios_home: Path | str | None = None,
    *,
    base_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Return current focus session status, auto-expiring finished timers cleanly."""
    root = _resolve_sios_home(sios_home, base_dir)
    now_ts = time.time() if now is None else float(now)
    state = _load_json(_state_path(root), {})
    auto_expired = False

    if isinstance(state, dict) and state.get("active"):
        ends_epoch = float(state.get("ends_at_epoch") or 0.0)
        if ends_epoch <= now_ts:
            _finalize_session(root, state, reason="timer_expired", now_ts=now_ts)
            auto_expired = True
            state = {}

    history = _recent_history(root)
    if isinstance(state, dict) and state.get("active"):
        ends_epoch = float(state.get("ends_at_epoch") or now_ts)
        remaining = max(0, int(round(ends_epoch - now_ts)))
        rem_human = _format_remaining(remaining)
        label = str(state.get("label") or "Deep Focus")
        preset = str(state.get("preset") or "quiet")
        quiet_mode = bool(state.get("quiet_mode", True))
        previous_snapshot = dict(state.get("previous_snapshot") or {})
        return {
            "ok": True,
            "active": True,
            "session": {
                "session_id": str(state.get("session_id") or ""),
                "label": label,
                "preset": preset,
                "minutes": int(state.get("minutes") or 25),
                "started_at": str(state.get("started_at") or ""),
                "ends_at": str(state.get("ends_at") or ""),
                "ends_at_epoch": ends_epoch,
            },
            "remaining_seconds": remaining,
            "remaining_human": rem_human,
            "label": label,
            "quiet_mode": quiet_mode,
            "preset": preset,
            "previous_snapshot": previous_snapshot,
            "auto_expired": False,
            "history": history,
            "presets": _list_presets(),
            "summary": f"Focus Shield is active ({label}, {preset} preset) with {rem_human} remaining.",
        }

    current_settings = get_human_settings(base_dir=root).get("settings", {})
    msg = (
        "Your previous focus session finished and your earlier settings were restored."
        if auto_expired
        else "Focus Shield is off. Start a focus session anytime to mute distractions."
    )
    return {
        "ok": True,
        "active": False,
        "session": None,
        "remaining_seconds": 0,
        "remaining_human": "0s",
        "label": "",
        "quiet_mode": bool(current_settings.get("quiet_mode", False)),
        "preset": "",
        "previous_snapshot": {},
        "auto_expired": auto_expired,
        "history": history,
        "presets": _list_presets(),
        "summary": msg,
    }


def start_focus_session(
    minutes: int = 25,
    label: str = "Deep Focus",
    preset: str = "quiet",
    sios_home: Path | str | None = None,
    *,
    base_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Start a local, reversible focus session and snapshot prior SiOS settings."""
    root = _resolve_sios_home(sios_home, base_dir)
    now_ts = time.time() if now is None else float(now)

    try:
        norm_preset = _normalize_preset(preset)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    clamped_mins, was_clamped = _clamp_minutes(minutes)
    clean_label = str(label or "Deep Focus").strip()[:80] or "Deep Focus"
    preset_spec = FOCUS_PRESETS[norm_preset]
    target_settings: dict[str, Any] = dict(preset_spec["settings"])

    # Preserve original pre-focus snapshot if extending/replacing an active session
    existing = _load_json(_state_path(root), {})
    current_all = get_human_settings(base_dir=root).get("settings", {})
    if isinstance(existing, dict) and existing.get("active") and isinstance(existing.get("previous_snapshot"), dict):
        previous_snapshot = dict(existing["previous_snapshot"])
    else:
        previous_snapshot = {}

    for key in target_settings:
        if key not in previous_snapshot and key in current_all:
            previous_snapshot[key] = current_all[key]

    applied: dict[str, Any] = {}
    for key, val in target_settings.items():
        apply_human_setting(
            key=key,
            value=val,
            base_dir=root,
            source="focus_shield",
        )
        applied[key] = val

    ends_epoch = now_ts + (clamped_mins * 60)
    session_id = f"focus_{secrets.token_hex(6)}"
    state_payload = {
        "active": True,
        "session_id": session_id,
        "label": clean_label,
        "preset": norm_preset,
        "minutes": clamped_mins,
        "quiet_mode": bool(applied.get("quiet_mode", True)),
        "applied_settings": applied,
        "previous_snapshot": previous_snapshot,
        "started_at": _utc_iso(now_ts),
        "started_at_epoch": now_ts,
        "ends_at": _utc_iso(ends_epoch),
        "ends_at_epoch": ends_epoch,
    }
    _atomic_write_json(_state_path(root), state_payload)

    clamp_note = f" (adjusted to safe {MIN_FOCUS_MINUTES}-{MAX_FOCUS_MINUTES} min range)" if was_clamped else ""
    rem_human = _format_remaining(clamped_mins * 60)
    return {
        "ok": True,
        "active": True,
        "session": {
            "session_id": session_id,
            "label": clean_label,
            "preset": norm_preset,
            "minutes": clamped_mins,
            "started_at": state_payload["started_at"],
            "ends_at": state_payload["ends_at"],
            "ends_at_epoch": ends_epoch,
        },
        "remaining_seconds": clamped_mins * 60,
        "remaining_human": rem_human,
        "label": clean_label,
        "preset": norm_preset,
        "quiet_mode": state_payload["quiet_mode"],
        "applied_settings": applied,
        "previous_snapshot": previous_snapshot,
        "clamped": was_clamped,
        "history": _recent_history(root),
        "presets": _list_presets(),
        "summary": (
            f"Focus Shield started: {clean_label} for {clamped_mins} minutes{clamp_note} "
            f"({preset_spec['label']}). Everything restores cleanly when you stop."
        ),
    }


def stop_focus_session(
    reason: str = "user_ended",
    sios_home: Path | str | None = None,
    *,
    base_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Stop the active focus session, restore snapshotted settings, and record history."""
    root = _resolve_sios_home(sios_home, base_dir)
    now_ts = time.time() if now is None else float(now)
    state = _load_json(_state_path(root), {})

    if not isinstance(state, dict) or not state.get("active"):
        return {
            "ok": True,
            "active": False,
            "stopped": False,
            "restored": {},
            "entry": None,
            "history": _recent_history(root),
            "summary": "No focus session is running right now.",
        }

    entry, restored = _finalize_session(root, state, reason=reason, now_ts=now_ts)
    return {
        "ok": True,
        "active": False,
        "stopped": True,
        "restored": restored,
        "entry": entry,
        "history": _recent_history(root),
        "summary": (
            f"Focus Shield stopped ({entry['label']}). "
            "Your previous comfort, layout, and power settings have been restored."
        ),
    }
