"""Authenticated Local API helpers for Download Guardian & Mini-Tool Maker (ADR 0111)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.download_guardian import (
    inspect_download,
    quarantine_download,
    restore_quarantined,
)
from sios.core.mini_tool_forge import (
    create_mini_tool,
    delete_mini_tool,
    get_mini_tool_html,
    list_mini_tools,
    request_delete_mini_tool,
)


def post_guardian_check_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    raw_path = str(data.get("path") or "").strip()
    if not raw_path:
        return 400, {"ok": False, "refused": True, "error": "Provide a file path inside your allowed user folders."}
    res = inspect_download(raw_path, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_guardian_quarantine_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    token = str(data.get("confirm_token") or "").strip()
    res = quarantine_download(token, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def post_guardian_restore_api(
    base_dir: Path,
    data: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    batch_id = str(data.get("batch_id") or "").strip() or None
    res = restore_quarantined(batch_id, base_dir=base_dir, home_dir=home_dir)
    return (200 if res.get("ok") else 400), res


def get_minitools_api(
    base_dir: Path,
    query: dict[str, list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    q = query or {}
    wanted_id = (q.get("id") or [""])[0].strip()
    if wanted_id:
        res = get_mini_tool_html(wanted_id, base_dir=base_dir)
        return (200 if res.get("ok") else 404), res
    return 200, list_mini_tools(base_dir=base_dir)


def post_minitools_create_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    req = str(data.get("request") or "").strip()
    res = create_mini_tool(req, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res


def post_minitools_delete_api(
    base_dir: Path,
    data: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    tool_id = str(data.get("tool_id") or data.get("id") or "").strip()
    confirm_token = str(data.get("confirm_token") or "").strip()
    if not tool_id:
        return 400, {"ok": False, "error": "Provide tool_id to delete."}
    if not confirm_token:
        res = request_delete_mini_tool(tool_id, base_dir=base_dir)
        return (200 if res.get("ok") else 404), res
    res = delete_mini_tool(tool_id, confirm_token, base_dir=base_dir)
    return (200 if res.get("ok") else 400), res
