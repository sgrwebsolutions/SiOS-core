"""Authenticated Local API helpers for Smart Folder Organizer & Ready-to-Run Check (ADR 0107)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.folder_organizer import (
    apply_organization,
    plan_organization,
    undo_organization,
)
from sios.core.ready_launcher import check_ready


def post_organize_preview_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    folder = str(data.get("folder") or "").strip()
    res = plan_organization(folder, base_dir=base_dir, home_dir=home_dir)
    if res.get("ok"):
        return 200, res
    if res.get("blocked"):
        return 403, res
    return 400, res


def post_organize_apply_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    token = str(data.get("confirm_token") or "").strip()
    res = apply_organization(token, base_dir=base_dir, home_dir=home_dir)
    if res.get("ok"):
        return 200, res
    if res.get("blocked"):
        return 403, res
    return 400, res


def post_organize_undo_api(
    base_dir: Path | str,
    body: dict[str, Any] | None = None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    batch_id = str(data.get("batch_id") or "").strip() or None
    res = undo_organization(batch_id=batch_id, base_dir=base_dir, home_dir=home_dir)
    if res.get("ok"):
        return 200, res
    if res.get("blocked"):
        return 403, res
    return 400, res


def post_ready_check_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    target = str(data.get("target") or "").strip()
    res = check_ready(target, base_dir=base_dir, home_dir=home_dir)
    if res.get("ok"):
        return 200, res
    if res.get("blocked"):
        return 403, res
    return 400, res
