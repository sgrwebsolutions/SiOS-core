"""Authenticated Local API helpers for Privacy Proof Receipt & Optional Old-OS Import (ADR 0109)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.old_os_import import (
    apply_old_os_import,
    preview_old_os_import,
    undo_old_os_import,
)
from sios.core.privacy_receipt import (
    export_privacy_receipt,
    generate_privacy_receipt,
    request_export_receipt,
)


def _status_for(res: dict[str, Any]) -> int:
    if res.get("ok"):
        return 200
    if res.get("blocked"):
        err = str(res.get("error") or "")
        if err in ("invalid_source_root",):
            return 400
        return 403
    if res.get("error") in ("batch_not_found",):
        return 404
    return 400


def get_privacy_receipt_api(
    base_dir: Path | str,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    res = generate_privacy_receipt(base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def post_privacy_receipt_export_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    token = str(data.get("confirm_token") or "").strip()
    if not token:
        res = request_export_receipt(base_dir=base_dir, home_dir=home_dir)
        return _status_for(res), res
    res = export_privacy_receipt(token, base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def post_import_preview_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/import/preview — handles ADR 0109 6-folder preview (and ADR 0093 bookmarks compat)."""
    data = body if isinstance(body, dict) else {}
    raw_cats = data.get("categories")
    if isinstance(raw_cats, list) and any(str(c).strip().lower() == "bookmarks" for c in raw_cats):
        from sios.ui.importer_comfort_api import preview_import

        return preview_import(Path(base_dir), data)

    source_root = str(data.get("source_root") or "").strip()
    cats = raw_cats if raw_cats is not None else None
    res = preview_old_os_import(source_root, categories=cats, base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def post_import_apply_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    token = str(data.get("confirm_token") or "").strip()
    res = apply_old_os_import(token, base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def post_import_undo_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    batch_id = str(data.get("batch_id") or "").strip() or None
    res = undo_old_os_import(batch_id, base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res
