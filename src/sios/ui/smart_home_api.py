"""Authenticated HTTP API helpers for Smart Home Today Hub & Hybrid Assist (ADR 0125)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def get_home_today_api(
    base_dir: Path | str | None,
    home_dir: Path | str | None = None,
) -> tuple[int, dict[str, Any]]:
    from sios.core.smart_home_hub import build_today_hub

    return 200, build_today_hub(sios_home=base_dir, home_dir=home_dir)


def post_home_assist_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.smart_home_hub import suggest_hybrid_assist

    hint = str(body.get("hint") or body.get("context_hint") or "")
    mode = str(body.get("mode") or "hybrid")
    res = suggest_hybrid_assist(context_hint=hint, mode=mode, sios_home=base_dir)
    return 200, res


def post_home_quick_action_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.smart_home_hub import add_quick_action, remove_quick_action

    action = str(body.get("action") or "add").strip().lower()
    if action == "remove":
        action_id = str(body.get("id") or body.get("action_id") or "")
        res = remove_quick_action(action_id=action_id, sios_home=base_dir)
        return (200 if res.get("ok") else 404), res

    title = str(body.get("title") or "")
    prompt = str(body.get("prompt") or "")
    res = add_quick_action(title=title, prompt=prompt, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res


def post_home_dismiss_api(
    base_dir: Path | str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from sios.core.smart_home_hub import dismiss_card, reset_dismissed_cards

    action = str(body.get("action") or "dismiss").strip().lower()
    if action == "reset":
        return 200, reset_dismissed_cards(sios_home=base_dir)

    card_id = str(body.get("card_id") or body.get("id") or "")
    res = dismiss_card(card_id=card_id, sios_home=base_dir)
    return (200 if res.get("ok") else 400), res
