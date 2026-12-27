"""Authenticated Local API handlers for Safe Archive Helper & Everyday Calculator (ADR 0118)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def post_archive_inspect_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.archive_helper import inspect_archive

    archive_path = str(data.get("archive_path") or data.get("path") or "").strip()
    res = inspect_archive(archive_path, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_archive_extract_preview_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.archive_helper import preview_extract_archive

    archive_path = str(data.get("archive_path") or data.get("path") or "").strip()
    output_dir = str(data.get("output_dir") or "").strip() or None
    res = preview_extract_archive(archive_path, output_dir=output_dir, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_archive_extract_run_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.archive_helper import execute_extract_archive

    confirm_token = str(data.get("confirm_token") or "").strip()
    res = execute_extract_archive(confirm_token, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_archive_zip_preview_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.archive_helper import preview_create_zip

    raw_paths = data.get("source_paths") or data.get("paths") or []
    if isinstance(raw_paths, str):
        source_paths = [p.strip() for p in raw_paths.split(",") if p.strip()]
    elif isinstance(raw_paths, list):
        source_paths = [str(p).strip() for p in raw_paths if str(p).strip()]
    else:
        source_paths = []
    zip_name = str(data.get("zip_name") or "").strip() or None
    output_dir = str(data.get("output_dir") or "").strip() or None
    res = preview_create_zip(
        source_paths,
        zip_name=zip_name,
        output_dir=output_dir,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_archive_zip_run_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.archive_helper import execute_create_zip

    confirm_token = str(data.get("confirm_token") or "").strip()
    res = execute_create_zip(confirm_token, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_archive_undo_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.archive_helper import undo_archive_action

    undo_id = str(data.get("undo_id") or "").strip() or None
    res = undo_archive_action(undo_id=undo_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_calc_eval_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.everyday_calc import evaluate_query

    query = str(data.get("query") or data.get("expr") or "").strip()
    save_history = bool(data.get("save_history", True))
    res = evaluate_query(query, save_history=save_history, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def get_calc_history_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.everyday_calc import get_calc_history

    res = get_calc_history(sios_home=base_dir)
    return 200, res
