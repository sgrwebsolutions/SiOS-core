"""Authenticated Local API helpers for Personal Habits & Offline Catch-Up (ADR 0108)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.human_habits import (
    create_habit,
    delete_habit,
    list_habits,
    request_delete_habit,
    run_habit_now,
    toggle_habit,
)
from sios.core.offline_catchup import (
    clear_completed_catchup,
    get_catchup_status,
    queue_catchup_item,
    run_catchup_briefing,
)


def _status_for(res: dict[str, Any]) -> int:
    if res.get("ok"):
        return 200
    if res.get("blocked"):
        return 403
    if res.get("error") == "habit_not_found":
        return 404
    return 400


def get_habits_api(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    res = list_habits(base_dir=base_dir)
    return _status_for(res), res


def post_habits_create_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    text = str(data.get("text") or data.get("request") or "").strip()
    res = create_habit(text, base_dir=base_dir)
    return _status_for(res), res


def post_habits_toggle_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    habit_id = str(data.get("habit_id") or data.get("id") or "").strip()
    enabled = bool(data.get("enabled", True))
    res = toggle_habit(habit_id, enabled, base_dir=base_dir)
    return _status_for(res), res


def post_habits_run_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    habit_id = str(data.get("habit_id") or data.get("id") or "").strip()
    res = run_habit_now(habit_id, base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def post_habits_delete_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    habit_id = str(data.get("habit_id") or data.get("id") or "").strip()
    token = str(data.get("confirm_token") or "").strip()
    if not token:
        res = request_delete_habit(habit_id, base_dir=base_dir)
        return _status_for(res), res
    res = delete_habit(habit_id, token, base_dir=base_dir)
    return _status_for(res), res


def get_catchup_api(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    res = get_catchup_status(base_dir=base_dir)
    return _status_for(res), res


def post_catchup_queue_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    data = body if isinstance(body, dict) else {}
    text = str(data.get("text") or "").strip()
    kind = data.get("kind")
    kind_str = str(kind).strip() if kind is not None and str(kind).strip() != "" else None
    res = queue_catchup_item(text, kind=kind_str, base_dir=base_dir)
    return _status_for(res), res


def post_catchup_run_api(
    base_dir: Path | str,
    *,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    res = run_catchup_briefing(base_dir=base_dir, home_dir=home_dir)
    return _status_for(res), res


def post_catchup_clear_api(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    res = clear_completed_catchup(base_dir=base_dir)
    return _status_for(res), res
