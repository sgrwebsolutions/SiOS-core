"""Authenticated local API handlers for Everyday Notes & Reminders and Smart Duplicate File Finder (ADR 0117)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from sios.core.duplicate_finder import (
    MAX_SCAN_FILES,
    execute_trash_duplicates,
    preview_trash_duplicates,
    scan_duplicates,
    undo_trash_duplicates,
)
from sios.core.quick_notes import (
    add_note,
    delete_note,
    list_notes,
    toggle_note_done,
    toggle_note_pin,
    undo_delete_note,
)
from sios.ui.home_scope import HOME_LOCK


def get_notes_api(base_dir: Path, query: str | dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    qs = parse_qs(query) if isinstance(query, str) else query
    q = str((qs.get("q") or [""])[0] or "").strip()
    tag = str((qs.get("tag") or [""])[0] or "").strip()
    inc_raw = str((qs.get("include_done") or [""])[0] or "").strip().lower()
    include_done = inc_raw in ("1", "true", "yes")
    with HOME_LOCK:
        res = list_notes(query=q, tag=tag, include_done=include_done, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_notes_add_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    text = str(data.get("text") or "")
    tag = str(data.get("tag") or "")
    due_label = str(data.get("due_label") or "")
    pinned = bool(data.get("pinned", False))
    with HOME_LOCK:
        res = add_note(text, tag=tag, due_label=due_label, pinned=pinned, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_notes_toggle_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    note_id = str(data.get("note_id") or data.get("id") or "").strip()
    mode = str(data.get("action") or data.get("field") or data.get("mode") or "done").strip().lower()
    with HOME_LOCK:
        if mode in ("pin", "pinned"):
            res = toggle_note_pin(note_id, sios_home=base_dir)
        else:
            res = toggle_note_done(note_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_notes_delete_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    note_id = str(data.get("note_id") or data.get("id") or "").strip()
    with HOME_LOCK:
        res = delete_note(note_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_notes_undo_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    note_id = str(data.get("note_id") or data.get("id") or "").strip() or None
    with HOME_LOCK:
        res = undo_delete_note(note_id=note_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_duplicates_scan_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    raw_folder = data.get("folder_path") if data.get("folder_path") is not None else data.get("path")
    folder = str(raw_folder).strip() if raw_folder is not None and str(raw_folder).strip() else None
    try:
        max_files = int(data.get("max_files") or MAX_SCAN_FILES)
    except (TypeError, ValueError):
        max_files = MAX_SCAN_FILES
    with HOME_LOCK:
        res = scan_duplicates(
            folder_path=folder,
            max_files=max_files,
            sios_home=base_dir,
            home_dir=home_dir,
        )
    return (200 if res.get("ok") else 400), res


def post_duplicates_preview_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    paths = data.get("paths")
    if not isinstance(paths, list):
        return 400, {"ok": False, "refused": True, "error": "paths must be a list of file paths."}
    with HOME_LOCK:
        res = preview_trash_duplicates(
            [str(p) for p in paths],
            sios_home=base_dir,
            home_dir=home_dir,
        )
    return (200 if res.get("ok") else 400), res


def post_duplicates_trash_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    token = str(data.get("confirm_token") or "").strip()
    if not token:
        return 400, {
            "ok": False,
            "refused": True,
            "error": "Preview the duplicate cleanup first to obtain a single-use confirm_token.",
        }
    with HOME_LOCK:
        res = execute_trash_duplicates(token, sios_home=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_duplicates_undo_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    batch_id = str(data.get("batch_id") or "").strip() or None
    with HOME_LOCK:
        res = undo_trash_duplicates(batch_id=batch_id, sios_home=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res
