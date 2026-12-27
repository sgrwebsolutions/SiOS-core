"""Breath Shell HTTP handlers for Safe Storage Cleanup & Smart File Actions (ADR 0103).

All endpoints are served strictly under 127.0.0.1 with X-SiOS-Token + Host/Origin
validation in web_shell.py. Mutating endpoints (clean / undo) require a valid
two-step WebConfirmationStore approval token.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.drop_advisor import suggest_file_actions
from sios.core.storage_cleaner import clean_items, scan_storage, undo_cleanup


def get_storage_scan_api(
    base_dir: Path,
    *,
    home_dir: Path | None = None,
    large_threshold_bytes: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """GET /api/storage/scan -> disk usage + safe cleanup candidates + trash batches."""
    kwargs: dict[str, Any] = {"base_dir": base_dir, "home_dir": home_dir}
    if large_threshold_bytes is not None:
        kwargs["large_threshold_bytes"] = large_threshold_bytes
    data = scan_storage(**kwargs)
    return 200, data


def clean_storage_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    confirm_store: Any | None = None,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/storage/clean -> stage selected items into reversible trash (two-step confirmed)."""
    raw_ids = payload.get("item_ids")
    if not isinstance(raw_ids, list) or not [str(x).strip() for x in raw_ids if str(x).strip()]:
        return 400, {"ok": False, "error": "Provide a non-empty list of item_ids to clean."}

    item_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
    target = ",".join(sorted(item_ids))
    token = str(payload.get("confirm_token") or "").strip()

    if (
        confirm_store is None
        or not token
        or not confirm_store.consume_approval(token, "storage_clean", target)
    ):
        return 403, {
            "ok": False,
            "requires_confirmation": True,
            "action": "storage_clean",
            "target": target,
            "error": "Moving files to reversible trash requires two-step confirmation.",
        }

    result = clean_items(item_ids, base_dir=base_dir, home_dir=home_dir)
    if result.get("blocked"):
        return 403, result
    if not result.get("ok"):
        return 400, result
    return 200, result


def undo_storage_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    confirm_store: Any | None = None,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/storage/undo -> restore a reversible trash batch (two-step confirmed)."""
    batch_id = str(payload.get("batch_id") or "").strip()
    if not batch_id:
        return 400, {"ok": False, "error": "Provide a batch_id to restore."}

    token = str(payload.get("confirm_token") or "").strip()
    if (
        confirm_store is None
        or not token
        or not confirm_store.consume_approval(token, "storage_undo", batch_id)
    ):
        return 403, {
            "ok": False,
            "requires_confirmation": True,
            "action": "storage_undo",
            "target": batch_id,
            "error": "Restoring a cleanup batch requires two-step confirmation.",
        }

    result = undo_cleanup(batch_id, base_dir=base_dir, home_dir=home_dir)
    if not result.get("ok"):
        return 404, result
    return 200, result


def suggest_file_actions_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/files/suggest-actions -> plain-English dry-run action suggestions (403 on blocked paths)."""
    raw_path = str(payload.get("path") or "").strip()
    if not raw_path:
        return 400, {"ok": False, "error": "Provide a file path inside your standard user folders."}

    result = suggest_file_actions(raw_path, base_dir=base_dir, home_dir=home_dir)
    if result.get("blocked"):
        return 403, result
    if not result.get("ok"):
        return 400, result
    return 200, result
