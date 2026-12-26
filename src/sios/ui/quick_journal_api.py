"""Action Journal Undo & Quick Settings (Wi-Fi / Volume / Brightness / Manual Mode) API (ADR 0095).

Endpoints for Breath Evolved:
- GET  /api/journal/live          read-only recent action journal entries (most recent first)
- POST /api/journal/undo          two-step confirmed undo of one entry (entry_id) or "last"
- GET  /api/quick-settings/live   read-only quick settings state, nmcli availability, optional ?scan=1
- POST /api/quick-settings/update validate and persist exactly one quick setting (journaled, undoable)

Invariants:
- Journal and quick settings live under SIOS_HOME; base_dir is bound to SIOS_HOME
  under a process-wide lock for the duration of each call, then restored.
- Undo is fail-closed: confirmed=true plus a single-use WebConfirmationStore token
  bound to action "journal_undo" and the target entry id (or "last").
- Quick settings changes from the shell are persisted locally and journaled; they
  never run system commands (dry-run backend), so tests and previews stay safe.
- Python 3.10 AST compatible, every function <= 250 lines.
"""

from __future__ import annotations

import math
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

UNDO_ACTION = "journal_undo"
LAST_TARGET = "last"
JOURNAL_LIMIT = 25
KEYBOARD_LAYOUTS = ("us", "uk", "fr", "de", "es", "be", "ru", "ch", "ca", "jp")
BROWSERS = ("firefox", "chromium", "brave", "librewolf", "vivaldi", "edge", "chrome")
DISPLAY_SCALES = (0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5)
SETTING_KEYS = ("volume", "muted", "brightness", "wifi", "bluetooth", "display_scale", "keyboard_layout", "default_browser")
NO_WIFI_NOTE = "No Wi-Fi hardware / nmcli unavailable"
_ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
from sios.ui.home_scope import HOME_LOCK as _HOME_LOCK  # shared across UI modules


@contextmanager
def _scoped_sios_home(base_dir: Path | str) -> Iterator[Path]:
    """Bind SIOS_HOME to base_dir for isolated, lock-protected state access."""
    resolved = Path(base_dir).resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    with _HOME_LOCK:
        prev = os.environ.get("SIOS_HOME")
        os.environ["SIOS_HOME"] = str(resolved)
        try:
            yield resolved
        finally:
            if prev is None:
                os.environ.pop("SIOS_HOME", None)
            else:
                os.environ["SIOS_HOME"] = prev


# ------------------------------------------------------------------ action journal


def _entry_view(entry: dict[str, Any]) -> dict[str, Any]:
    undone = bool(entry.get("undone"))
    return {
        "id": str(entry.get("id") or ""),
        "at": str(entry.get("time") or ""),
        "action": str(entry.get("action") or ""),
        "description": str(entry.get("description") or ""),
        "undoable": bool(entry.get("undo")) and not undone,
        "undone": undone,
    }


def journal_snapshot(base_dir: Path | str, limit: int = JOURNAL_LIMIT) -> dict[str, Any]:
    from sios import journal

    with _scoped_sios_home(base_dir):
        everything = [e for e in journal.read_entries() if e.get("action") != "undo"]
        items = journal.recent(limit=limit)
    entries = [_entry_view(e) for e in reversed(items)]
    last_undoable = next((e["id"] for e in entries if e["undoable"]), "")
    return {
        "ok": True,
        "read_only": True,
        "entries": entries,
        "count": len(entries),
        "total": len(everything),
        "undoable_count": sum(1 for e in everything if e.get("undo") and not e.get("undone")),
        "last_undoable_id": last_undoable,
        "undo_confirm": {"action": UNDO_ACTION},
    }


def get_journal_live(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    return 200, journal_snapshot(base_dir)


def _require_undo_confirmation(
    base_dir: Path | str,
    data: dict[str, Any],
    target: str,
    approval_token: str | None,
    confirmation_store: Any,
    permission_broker: Any,
) -> tuple[int, dict[str, Any]] | None:
    from sios.security.web_confirm import make_scoped_approval_broker

    tok = (approval_token or "").strip()
    if not tok:
        return 403, {
            "ok": False,
            "error": "approval_token_required",
            "reason": "Blind undo calls are rejected. Complete the two-step confirmation for journal_undo.",
            "requires_confirm": True,
        }
    if data.get("confirmed") is not True:
        return 403, {
            "ok": False,
            "error": "permission_denied",
            "reason": "Explicit confirmation (confirmed=true) is required to undo an action.",
            "requires_confirm": True,
        }
    if confirmation_store is None or not confirmation_store.consume_approval(tok, UNDO_ACTION, target):
        return 403, {
            "ok": False,
            "error": "invalid_approval_token",
            "reason": "Approval token is invalid, expired, already used, or bound to a different action or entry.",
            "requires_confirm": True,
        }
    broker = make_scoped_approval_broker(Path(base_dir), base_broker=permission_broker)
    decision = broker.authorize(UNDO_ACTION, "confirm", {"target": target}, "undo a journaled action")
    if not decision.allowed:
        return 403, {"ok": False, "error": "permission_denied", "reason": decision.reason, "requires_confirm": True}
    return None


def undo_journal_entry(
    base_dir: Path | str,
    data: dict[str, Any],
    *,
    approval_token: str | None = None,
    confirmation_store: Any = None,
    permission_broker: Any = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/journal/undo — two-step confirmed undo of entry_id or the last undoable action."""
    from sios import journal

    raw_target = data.get("entry_id", LAST_TARGET)
    if raw_target is None or raw_target == "":
        raw_target = LAST_TARGET
    if not isinstance(raw_target, str) or not _ENTRY_ID_RE.match(raw_target.strip()):
        return 400, {"ok": False, "error": "invalid_entry_id", "reason": "entry_id must be a journal entry id or 'last'."}
    target = raw_target.strip()
    denied = _require_undo_confirmation(base_dir, data, target, approval_token, confirmation_store, permission_broker)
    if denied is not None:
        return denied

    with _scoped_sios_home(base_dir):
        if target == LAST_TARGET:
            before = {str(e.get("id")) for e in journal.read_entries() if e.get("undone")}
            message = journal.undo_last()
            after = {str(e.get("id")) for e in journal.read_entries() if e.get("undone")}
            undone = bool(after - before)
        else:
            undone, message = journal.undo_entry(target)
            if undone:
                journal.record("undo", f"Undid entry {target}", None)
    snap = journal_snapshot(base_dir)
    snap["read_only"] = False
    snap["target"] = target
    snap["undone"] = bool(undone)
    snap["message"] = str(message)
    return 200, snap


# ------------------------------------------------------------------ quick settings


def _quick_backend() -> Any:
    from sios.ui.manual import QuickSettingsBackend

    return QuickSettingsBackend(dry_run=True)


def quick_settings_snapshot(base_dir: Path | str, *, scan: bool = False) -> dict[str, Any]:
    from sios.wifi import nmcli_available, scan_wifi

    with _scoped_sios_home(base_dir):
        state = _quick_backend().state.to_dict()
    has_nmcli = bool(nmcli_available())
    networks: list[dict[str, Any]] = []
    note = ""
    if scan:
        if not has_nmcli:
            note = NO_WIFI_NOTE
        else:
            try:
                networks = [n.to_dict() for n in scan_wifi()]
            except (OSError, ValueError, RuntimeError):
                networks = []
            if not networks:
                note = "No Wi-Fi networks found (no Wi-Fi radio present or none in range)."
            else:
                note = f"{len(networks)} Wi-Fi network(s) found."
    elif not has_nmcli:
        note = NO_WIFI_NOTE
    else:
        note = "Press Scan Wi-Fi to look for nearby networks."
    return {
        "ok": True,
        "read_only": True,
        "settings": state,
        "nmcli_available": has_nmcli,
        "scanned": bool(scan),
        "networks": networks,
        "wifi_scan_note": note,
        "options": {
            "keyboard_layouts": list(KEYBOARD_LAYOUTS),
            "default_browsers": list(BROWSERS),
            "display_scales": list(DISPLAY_SCALES),
        },
        "manual_mode": "Manual Mode lets you use the PC directly: quick settings, files, apps and windows.",
    }


def get_quick_settings_live(base_dir: Path | str, *, scan: bool = False) -> tuple[int, dict[str, Any]]:
    return 200, quick_settings_snapshot(base_dir, scan=scan)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _bad(reason: str) -> tuple[int, dict[str, Any]]:
    return 400, {"ok": False, "error": "invalid_setting", "reason": reason}


def _validate_setting(key: str, value: Any) -> tuple[Any, str]:
    """Return (normalized_value, error_reason)."""
    if key in ("volume", "brightness"):
        num = _as_int(value)
        if num is None or not 0 <= num <= 100:
            return None, f"{key} must be a whole number from 0 to 100."
        return num, ""
    if key in ("muted", "wifi", "bluetooth"):
        if not isinstance(value, bool):
            return None, f"{key} must be true or false."
        return value, ""
    if key == "display_scale":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return None, "display_scale must be a number from 0.75 to 2.5."
        scale = round(float(value), 2)
        if not 0.75 <= scale <= 2.5:
            return None, "display_scale must be a number from 0.75 to 2.5."
        return scale, ""
    if key == "keyboard_layout":
        code = value.strip().lower() if isinstance(value, str) else ""
        if code not in KEYBOARD_LAYOUTS:
            return None, "keyboard_layout must be one of: " + ", ".join(KEYBOARD_LAYOUTS) + "."
        return code, ""
    if key == "default_browser":
        name = value.strip().lower() if isinstance(value, str) else ""
        if name not in BROWSERS:
            return None, "default_browser must be one of: " + ", ".join(BROWSERS) + "."
        return name, ""
    return None, "Unknown quick setting."


def _apply_setting(backend: Any, key: str, value: Any) -> dict[str, Any]:
    if key == "volume":
        return backend.set_volume(value)
    if key == "muted":
        return backend.set_volume(backend.state.volume_pct, muted=value)
    if key == "brightness":
        prev = backend.state.brightness_pct
        backend.state.brightness_pct = int(value)
        jid = backend._persist(
            "quick_setting_brightness",
            f"Brightness {int(value)}%",
            {"type": "quick_setting", "key": "brightness_pct", "previous": prev},
        )
        return {"ok": True, "brightness_pct": int(value), "journal_id": jid}
    if key == "wifi":
        return backend.set_wifi(value)
    if key == "bluetooth":
        return backend.set_bluetooth(value)
    if key == "display_scale":
        prev = backend.state.display_scale
        backend.state.display_scale = float(value)
        jid = backend._persist(
            "quick_setting_display_scale",
            f"Display scale {int(round(float(value) * 100))}%",
            {"type": "quick_setting", "key": "display_scale", "previous": prev},
        )
        return {"ok": True, "display_scale": float(value), "journal_id": jid}
    if key == "keyboard_layout":
        prev = backend.state.keyboard_layout
        backend.state.keyboard_layout = str(value)
        jid = backend._persist(
            "quick_setting_keyboard",
            f"Keyboard layout {str(value).upper()}",
            {"type": "quick_setting", "key": "keyboard_layout", "previous": prev},
        )
        return {"ok": True, "keyboard_layout": str(value), "journal_id": jid}
    return backend.set_default_browser(str(value))


def update_quick_setting(base_dir: Path | str, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST /api/quick-settings/update — validate and persist exactly one quick setting."""
    if not isinstance(data, dict):
        return _bad("Send a JSON object with one setting.")
    present = [k for k in SETTING_KEYS if k in data]
    if "key" in data:
        key = data.get("key")
        if not isinstance(key, str) or key not in SETTING_KEYS:
            return _bad("Unknown quick setting. Use one of: " + ", ".join(SETTING_KEYS) + ".")
        if present:
            return _bad("Send either {key, value} or exactly one setting field.")
        if "value" not in data:
            return _bad("Missing value.")
        value = data.get("value")
    else:
        if len(present) != 1:
            return _bad("Update exactly one setting at a time: " + ", ".join(SETTING_KEYS) + ".")
        key = present[0]
        value = data.get(key)
    normalized, reason = _validate_setting(key, value)
    if reason:
        return _bad(reason)
    with _scoped_sios_home(base_dir):
        backend = _quick_backend()
        result = _apply_setting(backend, key, normalized)
    snap = quick_settings_snapshot(base_dir)
    snap["read_only"] = False
    snap["updated"] = key
    snap["journal_id"] = result.get("journal_id")
    snap["message"] = f"Saved {key.replace('_', ' ')}. This change is recorded in the Action Journal and can be undone."
    return 200, snap
