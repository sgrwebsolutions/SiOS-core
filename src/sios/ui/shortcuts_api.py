"""Breath Shell HTTP handlers for personal shortcuts & First-Week Adaptation Digest (ADR 0102)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.human_shortcuts import (
    ShortcutValidationError,
    build_first_week_digest,
    delete_shortcut,
    list_shortcuts,
    run_shortcut,
    save_shortcut,
)


def get_shortcuts_list(base_dir: Path) -> tuple[int, dict[str, Any]]:
    shortcuts = list_shortcuts(base_dir)
    digest = build_first_week_digest(base_dir)
    return 200, {
        "ok": True,
        "shortcuts": shortcuts,
        "count": len(shortcuts),
        "digest": digest,
    }


def save_shortcut_api(base_dir: Path, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    sentence = str(payload.get("sentence") or "").strip() or None
    name = str(payload.get("name") or "").strip() or None
    trigger_phrase = str(payload.get("trigger_phrase") or "").strip() or None
    actions = payload.get("actions") if isinstance(payload.get("actions"), list) else None

    try:
        saved = save_shortcut(
            name=name,
            trigger_phrase=trigger_phrase,
            actions=actions,
            sentence=sentence,
            base_dir=base_dir,
        )
    except ShortcutValidationError as exc:
        status = 403 if exc.blocked else 400
        return status, {
            "ok": False,
            "blocked": exc.blocked,
            "error": str(exc),
        }

    return 200, {
        "ok": True,
        "shortcut": saved,
        "digest": build_first_week_digest(base_dir),
    }


def run_shortcut_api(base_dir: Path, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    target = str(payload.get("id") or payload.get("name") or payload.get("trigger_phrase") or "").strip()
    if not target:
        return 400, {"ok": False, "error": "Provide a shortcut id or name to run."}

    try:
        result = run_shortcut(target, base_dir=base_dir)
    except ShortcutValidationError as exc:
        return (403 if exc.blocked else 400), {"ok": False, "blocked": exc.blocked, "error": str(exc)}

    if not result.get("ok"):
        return 404, result

    result["digest"] = build_first_week_digest(base_dir)
    return 200, result


def delete_shortcut_api(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    confirm_store: Any | None = None,
) -> tuple[int, dict[str, Any]]:
    shortcut_id = str(payload.get("id") or payload.get("name") or "").strip()
    if not shortcut_id:
        return 400, {"ok": False, "error": "Provide a shortcut id to delete."}

    token = str(payload.get("confirm_token") or "").strip()
    if (
        confirm_store is None
        or not token
        or not confirm_store.consume_approval(token, "shortcut_delete", shortcut_id)
    ):
        return 403, {
            "ok": False,
            "requires_confirmation": True,
            "action": "shortcut_delete",
            "target": shortcut_id,
            "error": "Deleting a personal shortcut requires two-step confirmation.",
        }

    result = delete_shortcut(shortcut_id, base_dir=base_dir)
    if not result.get("ok"):
        return 404, result
    result["digest"] = build_first_week_digest(base_dir)
    return 200, result
