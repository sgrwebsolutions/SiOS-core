"""Authenticated HTTP API helpers for Session Continuity ('Pick Up Where I Left Off', ADR 0124)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_continuity_api(base_dir: Path | str | None) -> tuple[int, dict[str, Any]]:
    from sios.core.session_continuity import get_resume_brief

    return 200, get_resume_brief(sios_home=base_dir)


def post_continuity_capture_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    from sios.core.session_continuity import capture_moment

    label = str(body.get("label") or "")
    note = str(body.get("note") or "")
    mode = body.get("mode")
    workspace = body.get("workspace")
    apps = body.get("apps") if isinstance(body.get("apps"), list) else None
    res = capture_moment(
        label=label,
        note=note,
        mode=str(mode) if mode else None,
        workspace=str(workspace) if workspace else None,
        apps=apps,
        sios_home=base_dir,
        home_dir=home_dir,
    )
    return (200 if res.get("ok") else 400), res


def post_continuity_preview_restore_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.session_continuity import preview_restore

    moment_id = str(body.get("moment_id") or "").strip() or None
    res = preview_restore(moment_id=moment_id, sios_home=base_dir)
    return (200 if res.get("ok") else 404), res


def post_continuity_apply_restore_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.session_continuity import apply_restore

    moment_id = str(body.get("moment_id") or "").strip() or None
    confirm_token = str(body.get("confirm_token") or "").strip()
    res = apply_restore(moment_id=moment_id, confirm_token=confirm_token, sios_home=base_dir)
    if res.get("ok"):
        return 200, res
    code = 400 if res.get("error") in ("confirm_token_required", "invalid_or_expired_token", "token_moment_mismatch") else 404
    return code, res


def post_continuity_undo_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.session_continuity import undo_restore

    undo_id = str(body.get("undo_id") or "").strip() or None
    res = undo_restore(undo_id=undo_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res
