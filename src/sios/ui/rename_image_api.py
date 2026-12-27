"""Authenticated Local API handlers for Safe Batch Renamer & Image Quick-Fixer (ADR 0119)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def post_rename_preview_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.batch_renamer import preview_batch_rename

    folder_path = str(data.get("folder_path") or data.get("path") or "").strip()
    rule = str(data.get("rule") or "clean_names").strip()
    res = preview_batch_rename(
        folder_path,
        rule,
        find=str(data.get("find") or ""),
        replace=str(data.get("replace") or ""),
        case_sensitive=bool(data.get("case_sensitive", False)),
        prefix=str(data.get("prefix") or ""),
        suffix=str(data.get("suffix") or ""),
        base=str(data.get("base") or ""),
        start=data.get("start", 1),
        pad=data.get("pad", 2),
        max_files=data.get("max_files", 200),
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_rename_run_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.batch_renamer import execute_batch_rename

    confirm_token = str(data.get("confirm_token") or "").strip()
    res = execute_batch_rename(confirm_token, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_rename_undo_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.batch_renamer import undo_batch_rename

    batch_id = str(data.get("batch_id") or "").strip() or None
    res = undo_batch_rename(batch_id=batch_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def get_rename_history_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.batch_renamer import get_rename_history

    res = get_rename_history(sios_home=base_dir)
    return 200, res


def post_image_inspect_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.image_helper import inspect_image

    image_path = str(data.get("image_path") or data.get("path") or "").strip()
    res = inspect_image(image_path, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_image_preview_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.image_helper import preview_image_fix

    image_path = str(data.get("image_path") or data.get("path") or "").strip()
    action = str(data.get("action") or "resize").strip()
    output_dir = str(data.get("output_dir") or "").strip() or None
    res = preview_image_fix(
        image_path,
        action,
        max_width=data.get("max_width"),
        max_height=data.get("max_height"),
        degrees=data.get("degrees", 90),
        quality=data.get("quality", 82),
        output_dir=output_dir,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_image_run_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.image_helper import execute_image_fix

    confirm_token = str(data.get("confirm_token") or "").strip()
    res = execute_image_fix(confirm_token, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_image_undo_api(base_dir: Path, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from sios.core.image_helper import undo_image_fix

    undo_id = str(data.get("undo_id") or "").strip() or None
    res = undo_image_fix(undo_id=undo_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res
