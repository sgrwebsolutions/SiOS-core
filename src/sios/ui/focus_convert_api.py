"""Authenticated local API handlers for Focus & Distraction Shield and Everyday File Converter (ADR 0115)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.file_converter import (
    execute_conversion,
    list_supported_conversions,
    preview_conversion,
    undo_conversion,
)
from sios.core.focus_shield import (
    get_focus_status,
    start_focus_session,
    stop_focus_session,
)
from sios.ui.home_scope import HOME_LOCK


def get_focus_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    with HOME_LOCK:
        res = get_focus_status(base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_focus_start_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    minutes = data.get("minutes", 25)
    label = str(data.get("label") or "Deep Focus")
    preset = str(data.get("preset") or "quiet")
    with HOME_LOCK:
        res = start_focus_session(
            minutes=minutes,
            label=label,
            preset=preset,
            base_dir=base_dir,
        )
    return (200 if res.get("ok") else 400), res


def post_focus_stop_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reason = str(data.get("reason") or "user_ended")
    with HOME_LOCK:
        res = stop_focus_session(reason=reason, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def get_convert_formats_api() -> tuple[int, dict[str, Any]]:
    res = list_supported_conversions()
    return (200 if res.get("ok") else 400), res


def post_convert_preview_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    source_path = str(data.get("source_path") or "").strip()
    target_format = str(data.get("target_format") or "").strip()
    output_dir = data.get("output_dir")
    out_dir_str = str(output_dir).strip() if output_dir is not None and str(output_dir).strip() else None
    with HOME_LOCK:
        res = preview_conversion(
            source_path,
            target_format,
            output_dir=out_dir_str,
            base_dir=base_dir,
            home_dir=home_dir,
        )
    return (200 if res.get("ok") else 400), res


def post_convert_run_api(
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
            "error": "Preview the conversion first to obtain a single-use confirm_token.",
        }
    with HOME_LOCK:
        res = execute_conversion(token, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_convert_undo_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    undo_id = str(data.get("undo_id") or "").strip()
    if not undo_id:
        return 400, {"ok": False, "error": "Missing undo_id."}
    with HOME_LOCK:
        res = undo_conversion(undo_id, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res
