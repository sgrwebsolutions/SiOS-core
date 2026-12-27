"""Breath Shell HTTP handlers for Smart Workspaces & Everyday File Finder (ADR 0106).

All endpoints are served strictly on 127.0.0.1 behind X-SiOS-Token + Host/Origin
validation in web_shell.py. Zero sudo, zero arbitrary command execution.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.human_finder import find_human_files
from sios.core.smart_resume import (
    delete_workspace,
    list_workspaces,
    request_delete_workspace,
    resume_workspace,
    save_workspace,
    undo_workspace_switch,
)
from sios.ui.rewind_workspace_api import get_workspaces_state


def get_workspaces_combined_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/workspaces -> legacy Focus/Gaming state + Smart Resume Workspaces."""
    status, legacy = get_workspaces_state(base_dir)
    smart = list_workspaces(base_dir=base_dir)
    merged = dict(legacy)
    merged["smart_workspaces"] = smart.get("workspaces", [])
    merged["smart_count"] = int(smart.get("count", 0))
    merged["last_active"] = smart.get("last_active")
    merged["can_undo"] = bool(smart.get("can_undo", False))
    merged["undo_summary"] = str(smart.get("undo_summary") or "")
    return status, merged


def post_workspace_save_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/workspaces/save -> snapshot current state into a named workspace."""
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "Request body must be a JSON object."}
    name = str(payload.get("name") or "").strip()
    note = str(payload.get("note") or "")
    folder = payload.get("folder")
    if folder is not None and not isinstance(folder, str):
        return 400, {"ok": False, "error": "folder must be a string path."}
    res = save_workspace(name, note=note, folder=folder, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_workspace_resume_api(
    base_dir: Path,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """POST /api/workspaces/resume -> resume named or last active workspace."""
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "Request body must be a JSON object."}
    name = payload.get("name")
    if name is not None and not isinstance(name, str):
        return 400, {"ok": False, "error": "name must be a string."}
    res = resume_workspace(name=name, base_dir=base_dir)
    if res.get("ok"):
        return 200, res
    code = 404 if res.get("error") in ("workspace_not_found", "no_workspaces") else 400
    return code, res


def post_workspace_undo_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """POST /api/workspaces/undo -> atomically revert the last workspace switch."""
    res = undo_workspace_switch(base_dir=base_dir)
    return (200 if res.get("ok") else 409), res


def post_workspace_delete_api(
    base_dir: Path,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """POST /api/workspaces/delete -> two-step confirm_token deletion."""
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "Request body must be a JSON object."}
    name = str(payload.get("name") or "").strip()
    if not name:
        return 400, {"ok": False, "error": "missing_name", "message": "Provide a workspace name to delete."}

    confirm_token = payload.get("confirm_token")
    if not isinstance(confirm_token, str) or not confirm_token.strip():
        res = request_delete_workspace(name, base_dir=base_dir)
        if res.get("ok"):
            return 200, res
        return 404, res

    res = delete_workspace(name, confirm_token=confirm_token.strip(), base_dir=base_dir)
    if res.get("ok"):
        return 200, res
    err = res.get("error")
    if err == "workspace_not_found":
        return 404, res
    if err in ("invalid_confirm_token", "confirm_token_required"):
        return 403, res
    return 400, res


def post_files_find_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/files/find -> plain-English file finder inside safe user folders."""
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "Request body must be a JSON object."}
    query = str(payload.get("query") or "").strip()
    if not query:
        return 400, {"ok": False, "error": "empty_query", "message": "Provide a search query."}
    raw_limit = payload.get("limit", 10)
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "invalid_limit", "message": "limit must be an integer."}
    res = find_human_files(query, limit=limit, home_dir=home_dir, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res
