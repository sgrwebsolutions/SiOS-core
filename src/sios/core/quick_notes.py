"""Plain-English Everyday Notes & Reminders (ADR 0117).

100%-local offline notes and lightweight reminders stored under
SIOS_HOME/quick_notes.json with atomic 0o600 writes and a reversible
soft-delete buffer so nothing is ever lost accidentally.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ACTIVE_NOTES = 500
MAX_NOTE_CHARS = 4000
MAX_TAG_CHARS = 48
MAX_DUE_LABEL_CHARS = 64
MAX_DELETED_BUFFER = 50


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _notes_path(sios_home: Path | str | None = None) -> Path:
    return _resolve_sios_home(sios_home) / "quick_notes.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def _load_store(sios_home: Path | str | None = None) -> dict[str, Any]:
    path = _notes_path(sios_home)
    if not path.exists():
        return {"version": 1, "notes": [], "deleted": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "notes": [], "deleted": []}
    if not isinstance(data, dict):
        return {"version": 1, "notes": [], "deleted": []}
    notes = data.get("notes")
    deleted = data.get("deleted")
    return {
        "version": 1,
        "notes": notes if isinstance(notes, list) else [],
        "deleted": deleted if isinstance(deleted, list) else [],
    }


def _save_store(store: dict[str, Any], sios_home: Path | str | None = None) -> Path:
    path = _notes_path(sios_home)
    payload = {
        "version": 1,
        "updated_at": _utc_now(),
        "notes": list(store.get("notes") or []),
        "deleted": list(store.get("deleted") or [])[:MAX_DELETED_BUFFER],
    }
    _atomic_write_json(path, payload)
    return path


def _counts(store: dict[str, Any]) -> dict[str, int]:
    notes = [n for n in (store.get("notes") or []) if isinstance(n, dict)]
    deleted = [n for n in (store.get("deleted") or []) if isinstance(n, dict)]
    done_count = sum(1 for n in notes if bool(n.get("done")))
    open_count = len(notes) - done_count
    pinned_count = sum(1 for n in notes if bool(n.get("pinned")))
    return {
        "open_count": open_count,
        "done_count": done_count,
        "pinned_count": pinned_count,
        "deleted_count": len(deleted),
    }


def _sort_notes(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        notes,
        key=lambda n: (
            not bool(n.get("pinned")),
            -float(n.get("created_ts") or 0.0),
            str(n.get("id") or ""),
        ),
    )


def _clean_label(value: str | None, max_len: int) -> str:
    cleaned = " ".join(str(value or "").strip().split())
    return cleaned[:max_len]


def add_note(
    text: str,
    tag: str = "",
    due_label: str = "",
    pinned: bool = False,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Create a local note or reminder under SIOS_HOME/quick_notes.json."""
    clean_text = str(text or "").strip()
    if not clean_text:
        return {"ok": False, "error": "Note text cannot be empty."}
    if len(clean_text) > MAX_NOTE_CHARS:
        return {
            "ok": False,
            "error": f"Note text is too long (maximum {MAX_NOTE_CHARS} characters).",
        }

    store = _load_store(sios_home)
    active = [n for n in store["notes"] if isinstance(n, dict)]
    if len(active) >= MAX_ACTIVE_NOTES:
        return {
            "ok": False,
            "error": f"Note limit reached ({MAX_ACTIVE_NOTES} active notes). Delete or finish old notes first.",
        }

    now_iso = _utc_now()
    now_ts = time.time()
    clean_tag = _clean_label(tag, MAX_TAG_CHARS)
    clean_due = _clean_label(due_label, MAX_DUE_LABEL_CHARS)
    note: dict[str, Any] = {
        "id": f"note-{secrets.token_hex(6)}",
        "text": clean_text,
        "tag": clean_tag,
        "due_label": clean_due,
        "pinned": bool(pinned),
        "done": False,
        "created_at": now_iso,
        "updated_at": now_iso,
        "created_ts": now_ts,
    }
    active.insert(0, note)
    store["notes"] = active
    _save_store(store, sios_home)
    counts = _counts(store)
    extra = f" (due: {clean_due})" if clean_due else ""
    return {
        "ok": True,
        "note": note,
        **counts,
        "summary": f"Saved note locally{extra}. You have {counts['open_count']} open note(s).",
    }


def list_notes(
    query: str = "",
    tag: str = "",
    include_done: bool = False,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return active notes (pinned first, newest first) and summary counts."""
    store = _load_store(sios_home)
    active = [n for n in store["notes"] if isinstance(n, dict)]
    counts = _counts(store)

    q_low = str(query or "").strip().lower()
    tag_low = str(tag or "").strip().lower()

    matched: list[dict[str, Any]] = []
    for note in active:
        if not include_done and bool(note.get("done")):
            continue
        if tag_low and str(note.get("tag") or "").strip().lower() != tag_low:
            continue
        if q_low:
            hay = " ".join(
                [
                    str(note.get("text") or ""),
                    str(note.get("tag") or ""),
                    str(note.get("due_label") or ""),
                ]
            ).lower()
            if q_low not in hay:
                continue
        matched.append(note)

    ordered = _sort_notes(matched)
    if q_low:
        summary = f"Found {len(ordered)} matching note(s) for '{query.strip()}'."
    elif not ordered:
        summary = (
            f"No open notes right now ({counts['done_count']} completed, {counts['deleted_count']} recoverable)."
        )
    else:
        summary = (
            f"Showing {len(ordered)} note(s) "
            f"({counts['open_count']} open, {counts['done_count']} done, {counts['pinned_count']} pinned)."
        )

    return {
        "ok": True,
        "notes": ordered,
        "total_matching": len(ordered),
        **counts,
        "summary": summary,
    }


def toggle_note_done(
    note_id: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Toggle a note's completed state."""
    nid = str(note_id or "").strip()
    if not nid:
        return {"ok": False, "error": "Note id is required."}
    store = _load_store(sios_home)
    for note in store["notes"]:
        if isinstance(note, dict) and str(note.get("id") or "") == nid:
            new_state = not bool(note.get("done"))
            note["done"] = new_state
            note["updated_at"] = _utc_now()
            _save_store(store, sios_home)
            counts = _counts(store)
            label = "done" if new_state else "open"
            return {
                "ok": True,
                "note": note,
                "done": new_state,
                **counts,
                "summary": f"Marked note {nid} as {label}.",
            }
    return {"ok": False, "error": f"Note '{nid}' not found."}


def toggle_note_pin(
    note_id: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Toggle a note's pinned state."""
    nid = str(note_id or "").strip()
    if not nid:
        return {"ok": False, "error": "Note id is required."}
    store = _load_store(sios_home)
    for note in store["notes"]:
        if isinstance(note, dict) and str(note.get("id") or "") == nid:
            new_state = not bool(note.get("pinned"))
            note["pinned"] = new_state
            note["updated_at"] = _utc_now()
            _save_store(store, sios_home)
            counts = _counts(store)
            label = "pinned" if new_state else "unpinned"
            return {
                "ok": True,
                "note": note,
                "pinned": new_state,
                **counts,
                "summary": f"Note {nid} is now {label}.",
            }
    return {"ok": False, "error": f"Note '{nid}' not found."}


def delete_note(
    note_id: str,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Soft-delete a note into the reversible deleted buffer (last 50 kept)."""
    nid = str(note_id or "").strip()
    if not nid:
        return {"ok": False, "error": "Note id is required."}
    store = _load_store(sios_home)
    notes = [n for n in store["notes"] if isinstance(n, dict)]
    deleted = [n for n in store["deleted"] if isinstance(n, dict)]

    idx = next((i for i, n in enumerate(notes) if str(n.get("id") or "") == nid), -1)
    if idx < 0:
        return {"ok": False, "error": f"Note '{nid}' not found."}

    removed = dict(notes.pop(idx))
    removed["deleted_at"] = _utc_now()
    removed["deleted_ts"] = time.time()
    deleted.insert(0, removed)
    store["notes"] = notes
    store["deleted"] = deleted[:MAX_DELETED_BUFFER]
    _save_store(store, sios_home)
    counts = _counts(store)
    return {
        "ok": True,
        "deleted_note": removed,
        **counts,
        "summary": f"Removed note {nid} (recoverable via Undo).",
    }


def undo_delete_note(
    note_id: str | None = None,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Restore a soft-deleted note (or the most recently deleted note when note_id is omitted)."""
    store = _load_store(sios_home)
    notes = [n for n in store["notes"] if isinstance(n, dict)]
    deleted = [n for n in store["deleted"] if isinstance(n, dict)]

    if not deleted:
        return {"ok": False, "error": "There are no deleted notes to restore."}
    if len(notes) >= MAX_ACTIVE_NOTES:
        return {
            "ok": False,
            "error": f"Cannot restore: active note limit ({MAX_ACTIVE_NOTES}) reached.",
        }

    nid = str(note_id or "").strip()
    if nid:
        idx = next((i for i, n in enumerate(deleted) if str(n.get("id") or "") == nid), -1)
        if idx < 0:
            return {"ok": False, "error": f"Deleted note '{nid}' not found in undo buffer."}
    else:
        idx = 0

    restored = dict(deleted.pop(idx))
    restored.pop("deleted_at", None)
    restored.pop("deleted_ts", None)
    restored["updated_at"] = _utc_now()
    notes.insert(0, restored)
    store["notes"] = notes
    store["deleted"] = deleted
    _save_store(store, sios_home)
    counts = _counts(store)
    return {
        "ok": True,
        "restored_note": restored,
        **counts,
        "summary": f"Restored note {restored.get('id', '')} back to your notes.",
    }
