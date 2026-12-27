"""Breath Shell HTTP handlers for Fix-It Troubleshooter & Help Companion (ADR 0104).

All endpoints are served strictly on 127.0.0.1 behind X-SiOS-Token + Host/Origin
checks in web_shell.py. Mutating actions (/api/troubleshoot/apply and companion
accept) require a valid short-lived, single-use confirm_token bound to the action
and parameters.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.help_companion import (
    accept_offer,
    check_offer,
    clear_signals,
    dismiss_offer,
    record_signal,
    set_enabled,
)
from sios.core.troubleshooter import FixConfirmTokenStore, apply_fix, diagnose


def post_troubleshoot_diagnose_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    token_store: FixConfirmTokenStore,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/troubleshoot/diagnose -> read-only probes + confirm_token per fix."""
    query = str(payload.get("query") or "").strip()
    category = payload.get("category")
    clean_cat = str(category).strip().lower() if category else None
    result = diagnose(
        query,
        category=clean_cat,
        base_dir=base_dir,
        home_dir=home_dir,
        token_store=token_store,
    )
    return 200, result


def post_troubleshoot_apply_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    token_store: FixConfirmTokenStore,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/troubleshoot/apply -> execute allowlisted safe fix after confirm_token check."""
    action_id = str(payload.get("action_id") or "").strip()
    if not action_id:
        return 400, {"ok": False, "error": "Provide an action_id to apply."}
    confirm_token = str(payload.get("confirm_token") or "").strip()
    params = payload.get("params")
    if params is not None and not isinstance(params, dict):
        return 400, {"ok": False, "error": "params must be a JSON object."}

    result = apply_fix(
        action_id,
        confirm_token=confirm_token,
        params=params or {},
        base_dir=base_dir,
        home_dir=home_dir,
        token_store=token_store,
    )
    if result.get("blocked") or result.get("requires_confirmation"):
        return 403, result
    if not result.get("ok"):
        return 400, result
    return 200, result


def get_companion_status_api(
    base_dir: Path,
    *,
    token_store: FixConfirmTokenStore,
) -> tuple[int, dict[str, Any]]:
    """GET /api/companion/status -> enabled state + current gentle help offer."""
    return 200, check_offer(base_dir=base_dir, token_store=token_store)


def post_companion_signal_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    token_store: FixConfirmTokenStore,
) -> tuple[int, dict[str, Any]]:
    """POST /api/companion/signal -> record sanitized local friction signal."""
    event_type = str(payload.get("event_type") or "user_stuck").strip().lower()
    topic = str(payload.get("topic") or "").strip()
    result = record_signal(
        event_type,
        topic,
        base_dir=base_dir,
        token_store=token_store,
    )
    if not result.get("ok"):
        return 400, result
    return 200, result


def post_companion_respond_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    token_store: FixConfirmTokenStore,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/companion/respond -> dismiss, accept (with confirm_token), toggle, or clear."""
    action = str(payload.get("action") or "").strip().lower()
    if action == "dismiss":
        offer_id = str(payload.get("offer_id") or "").strip()
        res = dismiss_offer(offer_id, base_dir=base_dir)
        return (200 if res.get("ok") else 400), res
    if action == "accept":
        offer_id = str(payload.get("offer_id") or "").strip()
        token = str(payload.get("confirm_token") or "").strip()
        res = accept_offer(
            offer_id,
            confirm_token=token,
            base_dir=base_dir,
            home_dir=home_dir,
            token_store=token_store,
        )
        if res.get("requires_confirmation"):
            return 403, res
        return (200 if res.get("ok") else 400), res
    if action == "toggle":
        enabled = bool(payload.get("enabled", True))
        return 200, set_enabled(enabled, base_dir=base_dir)
    if action == "clear":
        return 200, clear_signals(base_dir=base_dir)
    return 400, {"ok": False, "error": "action must be one of: dismiss, accept, toggle, clear."}
