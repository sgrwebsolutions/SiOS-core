"""Authenticated local API handlers for Privacy-First Clipboard Helper and Offline Document Reader (ADR 0116)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from sios.core.clipboard_vault import (
    add_clipboard_item,
    delete_clipboard_item,
    execute_clear_clipboard,
    list_clipboard_items,
    preview_clear_clipboard,
    set_clipboard_paused,
    toggle_pin_item,
)
from sios.core.doc_reader import (
    execute_export_text,
    inspect_document,
    preview_export_text,
)
from sios.ui.home_scope import HOME_LOCK


def get_clipboard_api(base_dir: Path, query: str | dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    qs = parse_qs(query) if isinstance(query, str) else query
    q = str((qs.get("q") or [""])[0] or "").strip()
    pinned_raw = str((qs.get("pinned") or [""])[0] or "").strip().lower()
    pinned_only = pinned_raw in ("1", "true", "yes")
    with HOME_LOCK:
        res = list_clipboard_items(query=q, pinned_only=pinned_only, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_clipboard_add_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    text = str(data.get("text") or "")
    clean = bool(data.get("clean", False))
    source = str(data.get("source") or "ui")
    with HOME_LOCK:
        res = add_clipboard_item(text, clean=clean, source=source, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_clipboard_pin_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    item_id = str(data.get("item_id") or data.get("id") or "").strip()
    with HOME_LOCK:
        res = toggle_pin_item(item_id, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_clipboard_delete_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    item_id = str(data.get("item_id") or data.get("id") or "").strip()
    with HOME_LOCK:
        res = delete_clipboard_item(item_id, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_clipboard_pause_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    paused = bool(data.get("paused", False))
    with HOME_LOCK:
        res = set_clipboard_paused(paused, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_clipboard_clear_preview_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    include_pinned = bool(data.get("include_pinned", False))
    with HOME_LOCK:
        res = preview_clear_clipboard(include_pinned=include_pinned, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_clipboard_clear_run_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    token = str(data.get("confirm_token") or "").strip()
    if not token:
        return 400, {
            "ok": False,
            "refused": True,
            "error": "Preview the clipboard clear first to obtain a single-use confirm_token.",
        }
    with HOME_LOCK:
        res = execute_clear_clipboard(token, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_doc_inspect_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    path = str(data.get("path") or "").strip()
    max_preview = int(data.get("max_preview_chars", 1200) or 1200)
    max_text = int(data.get("max_text_chars", 50000) or 50000)
    with HOME_LOCK:
        res = inspect_document(
            path,
            max_preview_chars=max_preview,
            max_text_chars=max_text,
            base_dir=base_dir,
            home_dir=home_dir,
        )
    return (200 if res.get("ok") else 400), res


def post_doc_export_preview_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    source_path = str(data.get("source_path") or data.get("path") or "").strip()
    output_dir = data.get("output_dir")
    out_dir_str = str(output_dir).strip() if output_dir is not None and str(output_dir).strip() else None
    with HOME_LOCK:
        res = preview_export_text(
            source_path,
            output_dir=out_dir_str,
            base_dir=base_dir,
            home_dir=home_dir,
        )
    return (200 if res.get("ok") else 400), res


def post_doc_export_run_api(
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
            "error": "Preview the text export first to obtain a single-use confirm_token.",
        }
    with HOME_LOCK:
        res = execute_export_text(token, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res
