"""Authenticated Local API helpers for One-Ask App & Game Concierge (ADR 0122)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.app_concierge import (
    discover_installed_apps,
    list_pinned_apps,
    pin_app,
    plan_app_request,
    unpin_app,
)


def get_app_concierge_api(
    base_dir: Path | str,
    *,
    app_dirs: list[Path | str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """GET /api/apps/concierge — installed app count, runtimes, and pinned favorites."""
    disc = discover_installed_apps(app_dirs=app_dirs)
    pins = list_pinned_apps(sios_home=base_dir)
    return 200, {
        "ok": True,
        "app_count": disc["app_count"],
        "total_found": disc["total_found"],
        "apps": disc["apps"][:40],
        "runtimes": disc["runtimes"],
        "available_runtimes": disc["available_runtimes"],
        "pinned": pins["pinned"],
        "pinned_count": pins["count"],
        "summary": disc["summary"],
    }


def post_app_plan_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
    *,
    app_dirs: list[Path | str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/apps/plan — plan any natural-language app or game request."""
    data = body if isinstance(body, dict) else {}
    query = str(data.get("query") or "").strip()
    if not query:
        return 400, {
            "ok": False,
            "error": "empty_query",
            "message": "Provide a non-empty 'query' describing the app or game to plan.",
        }
    res = plan_app_request(query, app_dirs=app_dirs, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_app_pin_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/apps/pin — pin a favorite app or game locally."""
    data = body if isinstance(body, dict) else {}
    name = str(data.get("name") or "").strip()
    category = str(data.get("category") or "app").strip()
    res = pin_app(name, category=category, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_app_unpin_api(
    base_dir: Path | str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    """POST /api/apps/unpin — remove a pinned favorite app or game."""
    data = body if isinstance(body, dict) else {}
    name = str(data.get("name") or "").strip()
    res = unpin_app(name, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res
