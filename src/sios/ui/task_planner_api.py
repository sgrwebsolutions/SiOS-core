"""Breath Evolved HTTP API helpers for Plain-English Task Planner & Undo (ADR 0100).

All routes are served exclusively under Breath Evolved's X-SiOS-Token +
Host/Origin + 127.0.0.1 protections. Mutating plans and undo actions enforce
single-use, action-bound WebConfirmationStore approval tokens.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sios.core.task_planner import (
    build_task_plan,
    execute_plan,
    get_plan,
    list_recent_plans,
    undo_plan,
)
from sios.security.web_confirm import WebConfirmationStore


def preview_task_plan(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    request_text = str(payload.get("request") or "").strip()
    if not request_text:
        return 400, {"ok": False, "error": "Please tell SiOS what you want to do."}
    plan = build_task_plan(request_text, base_dir=base_dir, home_dir=home_dir, persist=True)
    data = plan.to_dict()
    return 200, {
        "ok": True,
        "plan_id": plan.plan_id,
        "summary": plan.summary,
        "steps": data["steps"],
        "requires_confirmation": plan.requires_confirmation,
        "reversible": plan.reversible,
        "status": plan.status,
        "plan": data,
    }


def execute_task_plan(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    confirm_store: WebConfirmationStore | None = None,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    plan_id = str(payload.get("plan_id") or "").strip()
    if not plan_id:
        return 400, {"ok": False, "error": "plan_id is required."}

    plan = get_plan(plan_id, base_dir=base_dir)
    if plan is None:
        return 404, {"ok": False, "error": f"Plan '{plan_id}' was not found."}

    if plan.category == "blocked" or plan.status == "blocked":
        return 403, {
            "ok": False,
            "blocked": True,
            "plan_id": plan.plan_id,
            "error": plan.summary,
            "plan": plan.to_dict(),
        }

    if plan.requires_confirmation:
        token = str(payload.get("confirm_token") or "").strip()
        if confirm_store is None or not token or not confirm_store.consume_approval(token, "plan_execute", plan_id):
            return 403, {
                "ok": False,
                "requires_confirmation": True,
                "action": "plan_execute",
                "target": plan_id,
                "error": "This plan changes files or settings and requires two-step confirmation.",
            }

    done = execute_plan(
        plan,
        base_dir=base_dir,
        home_dir=home_dir,
        confirmed=plan.requires_confirmation,
    )
    data = done.to_dict()
    return 200, {
        "ok": True,
        "plan_id": done.plan_id,
        "status": done.status,
        "steps": data["steps"],
        "result_summary": done.result_summary,
        "undo_available": done.undo_available,
        "plan": data,
    }


def undo_task_plan(
    base_dir: Path,
    payload: dict[str, Any],
    *,
    confirm_store: WebConfirmationStore | None = None,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    raw_id = str(payload.get("plan_id") or "").strip()
    target_key = raw_id
    if not target_key:
        for item in list_recent_plans(limit=50, base_dir=base_dir):
            if item.get("undo_available"):
                target_key = str(item.get("plan_id") or "")
                break
    if not target_key:
        target_key = "latest"

    token = str(payload.get("confirm_token") or "").strip()
    if confirm_store is None or not token or not confirm_store.consume_approval(token, "plan_undo", target_key):
        return 403, {
            "ok": False,
            "requires_confirmation": True,
            "action": "plan_undo",
            "target": target_key,
            "error": "Undoing a plan requires two-step confirmation.",
        }

    result = undo_plan(raw_id or None, base_dir=base_dir, home_dir=home_dir)
    if not result.get("ok"):
        return 404, result
    return 200, result


def get_recent_task_plans(
    base_dir: Path,
    *,
    limit: int = 10,
) -> tuple[int, dict[str, Any]]:
    plans = list_recent_plans(limit=limit, base_dir=base_dir)
    return 200, {"ok": True, "plans": plans, "count": len(plans)}
