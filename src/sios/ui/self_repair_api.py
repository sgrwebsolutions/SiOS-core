"""Authenticated HTTP API helpers for Safe Local Self-Repair & Recovery Engine (ADR 0131)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_repair_diagnose_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.self_repair import diagnose_self_repair

    return 200, diagnose_self_repair(sios_home=base_dir)


def post_repair_preview_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.self_repair import preview_safe_repairs

    res = preview_safe_repairs(sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_repair_apply_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.self_repair import apply_safe_repairs

    token = data.get("confirm_token")
    res = apply_safe_repairs(
        confirm_token=str(token) if token is not None else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_repair_undo_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.self_repair import undo_safe_repairs

    undo_id = data.get("undo_id")
    res = undo_safe_repairs(
        undo_id=str(undo_id) if undo_id else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res
