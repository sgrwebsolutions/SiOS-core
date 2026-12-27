"""Breath Shell HTTP handlers for Human Settings & Live Explainer (ADR 0105).

All endpoints are served strictly on 127.0.0.1 behind X-SiOS-Token + Host/Origin
validation in web_shell.py. Zero sudo, zero arbitrary command execution.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.human_settings import (
    apply_human_setting,
    get_human_settings,
    reset_display_defaults,
    undo_last_setting,
)
from sios.core.live_explainer import explain_pc_now


def get_human_settings_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """GET /api/settings/human -> current human settings + undo availability."""
    return 200, get_human_settings(base_dir=base_dir)


def post_human_settings_apply_api(
    base_dir: Path,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """POST /api/settings/human/apply -> apply structured {key, value} or plain-English {request}."""
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "Request body must be a JSON object."}

    if payload.get("action") == "reset_display":
        return 200, reset_display_defaults(base_dir=base_dir, source="ui")

    req_text = payload.get("request")
    key = payload.get("key")
    has_key = isinstance(key, str) and bool(key.strip())
    has_req = isinstance(req_text, str) and bool(req_text.strip())

    if not has_key and not has_req:
        return 400, {"ok": False, "error": "Provide either {key, value} or {request}."}

    try:
        if has_key:
            if "value" not in payload:
                return 400, {"ok": False, "error": "Provide a 'value' alongside 'key'."}
            res = apply_human_setting(key=key.strip(), value=payload.get("value"), base_dir=base_dir, source="ui")
        else:
            res = apply_human_setting(request=str(req_text), base_dir=base_dir, source="ui")
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}

    if not res.get("ok"):
        return 400, res
    return 200, res


def post_human_settings_undo_api(base_dir: Path) -> tuple[int, dict[str, Any]]:
    """POST /api/settings/human/undo -> revert the last human setting change."""
    res = undo_last_setting(base_dir=base_dir)
    if not res.get("ok"):
        return 409, res
    return 200, res


def get_explain_now_api(
    base_dir: Path,
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """GET /api/explain/now -> plain-English live PC snapshot."""
    return 200, explain_pc_now(base_dir=base_dir, home_dir=home_dir)
