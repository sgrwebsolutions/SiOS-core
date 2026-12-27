"""Authenticated HTTP API helpers for Personal OS Backup & Safe Restore (ADR 0130)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_backups_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_backup import list_backups

    return 200, list_backups(sios_home=base_dir)


def post_backups_create_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_backup import create_backup_bundle

    label = str(data.get("label") or "").strip()
    res = create_backup_bundle(label=label, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_backups_verify_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_backup import verify_backup_bundle

    bundle_id = str(data.get("bundle_id") or "").strip()
    res = verify_backup_bundle(bundle_id=bundle_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_backups_restore_preview_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_backup import preview_restore_backup

    bundle_id = str(data.get("bundle_id") or "").strip()
    res = preview_restore_backup(bundle_id=bundle_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_backups_restore_apply_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_backup import apply_restore_backup

    bundle_id = str(data.get("bundle_id") or "").strip()
    confirm_token = data.get("confirm_token")
    res = apply_restore_backup(
        bundle_id=bundle_id,
        confirm_token=str(confirm_token) if confirm_token is not None else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_backups_restore_undo_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.personal_backup import undo_restore_backup

    undo_id = data.get("undo_id")
    res = undo_restore_backup(
        undo_id=str(undo_id) if undo_id else None,
        sios_home=base_dir,
    )
    return (200 if res.get("ok") else 400), res
