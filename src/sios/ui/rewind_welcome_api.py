"""Authenticated Local API helpers for Unified Rewind Hub & Guided Welcome (ADR 0110)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.guided_welcome import (
    apply_welcome_choices,
    get_welcome_status,
    skip_welcome,
)
from sios.core.rewind_hub import (
    apply_rewind_undo,
    apply_undo_last,
    list_rewind_timeline,
    preview_undo_last,
    request_rewind_undo,
)


def _status_for(res: dict[str, Any]) -> int:
    if res.get("ok"):
        return 200
    err = str(res.get("error") or "")
    if err in ("nothing_to_undo",):
        return 404
    if err in ("invalid_or_expired_token", "token_target_mismatch"):
        return 409
    return 400


def get_rewind_timeline_combined_api(
    base_dir: Path | str,
    *,
    limit: int = 25,
) -> tuple[int, dict[str, Any]]:
    """GET /api/rewind/timeline — combines existing snapshot checkpoints + unified Rewind Hub timeline."""
    from sios.ui.rewind_workspace_api import get_rewind_timeline

    base = Path(base_dir)
    snap_status, snap_payload = get_rewind_timeline(base)
    hub = list_rewind_timeline(limit=limit, base_dir=base)
    combined = dict(snap_payload)
    combined["entries"] = hub["entries"]
    combined["entry_count"] = len(hub["entries"])
    combined["total_entries"] = hub["total_count"]
    combined["reversible_count"] = hub["reversible_count"]
    combined["sources"] = hub["sources"]
    combined["hub_summary"] = hub["summary"]
    return snap_status, combined


def post_rewind_undo_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/rewind/undo — two-step single-use confirm_token undo across all subsystems."""
    data = body if isinstance(body, dict) else {}
    token = str(data.get("confirm_token") or "").strip()
    source = str(data.get("source") or "").strip() or None
    entry_id = str(data.get("entry_id") or "").strip() or None
    if not token:
        res = request_rewind_undo(source=source, entry_id=entry_id, base_dir=base_dir)
        return _status_for(res), res
    res = apply_rewind_undo(
        token,
        base_dir=base_dir,
        home_dir=home_dir,
        expected_source=source,
        expected_entry_id=entry_id,
    )
    return _status_for(res), res


def get_rewind_undo_last_api(
    base_dir: Path | str,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """GET /api/rewind/undo-last — read-only plain-English preview of the most recent reversible change."""
    res = preview_undo_last(base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def post_rewind_undo_last_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/rewind/undo-last — requires single-use confirm_token from preview to restore."""
    data = body if isinstance(body, dict) else {}
    token = str(data.get("confirm_token") or "").strip()
    if not token:
        return 400, {
            "ok": False,
            "error": "missing_confirm_token",
            "message": "Preview the last change first (GET /api/rewind/undo-last) and pass confirm_token.",
        }
    res = apply_undo_last(token, base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def get_welcome_status_api(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    """GET /api/welcome/status — read-only status for the 15-second Meet SiOS welcome."""
    res = get_welcome_status(base_dir=base_dir)
    return _status_for(res), res


def post_welcome_apply_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/welcome/apply — apply welcome choices or skip cleanly."""
    data = body if isinstance(body, dict) else {}
    if bool(data.get("skip")):
        res = skip_welcome(base_dir=base_dir)
        return _status_for(res), res
    mode = str(data.get("mode") or "")
    power_profile = str(data.get("power_profile") or data.get("power") or "")
    comfort = str(data.get("comfort") or "normal")
    local_only = bool(data.get("local_only", True))
    res = apply_welcome_choices(
        mode=mode,
        power_profile=power_profile,
        comfort=comfort,
        local_only=local_only,
        base_dir=base_dir,
    )
    return _status_for(res), res
