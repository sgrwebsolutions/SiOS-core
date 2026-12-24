"""Persist active goal runs across reboots under $SIOS_HOME/goals_state/."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.goals.schema import GoalIntent, GoalPlan, PlanStep
from sios.paths import ensure_home, sios_home


def goals_state_dir() -> Path:
    ensure_home()
    d = sios_home() / "goals_state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def active_goal_path() -> Path:
    return goals_state_dir() / "active.json"


def save_goal_run(
    run_id: str,
    plan: GoalPlan,
    *,
    next_step_index: int,
    status: str,  # "running" | "awaiting_reboot" | "completed" | "cancelled" | "failed"
    steps_executed: list[dict[str, Any]],
    journal_ids: list[str],
) -> Path:
    record = {
        "run_id": run_id,
        "status": status,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "next_step_index": next_step_index,
        "plan": plan.to_dict(),
        "steps_executed": steps_executed,
        "journal_ids": journal_ids,
    }
    path = goals_state_dir() / f"{run_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)

    act = active_goal_path()
    if status in ("running", "awaiting_reboot"):
        act.write_text(json.dumps({"run_id": run_id, "status": status}, indent=2) + "\n", encoding="utf-8")
    elif act.is_file():
        try:
            cur = json.loads(act.read_text(encoding="utf-8"))
            if cur.get("run_id") == run_id:
                act.unlink()
        except (OSError, json.JSONDecodeError):
            pass
    return path


def load_pending_goal_run() -> dict[str, Any] | None:
    """Return the saved goal run awaiting reboot/resume, or None."""
    act = active_goal_path()
    if not act.is_file():
        return None
    try:
        meta = json.loads(act.read_text(encoding="utf-8"))
        run_id = meta.get("run_id")
        if not run_id:
            return None
        path = goals_state_dir() / f"{run_id}.json"
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("status") in ("running", "awaiting_reboot"):
            return data
    except (OSError, json.JSONDecodeError):
        return None
    return None


def reconstruct_plan(plan_dict: dict[str, Any]) -> GoalPlan:
    intent_d = plan_dict.get("intent") or {}
    intent = GoalIntent(
        goal_id=str(intent_d.get("goal_id", "goal")),
        raw_text=str(intent_d.get("raw_text", "")),
        target=str(intent_d.get("target", "")),
        language=str(intent_d.get("language", "en")),
        params=dict(intent_d.get("params") or {}),
        end_state=str(intent_d.get("end_state", "")),
        required_capabilities=list(intent_d.get("required_capabilities") or []),
        ready_title=str(intent_d.get("ready_title", "Everything is ready.")),
        ready_primary_label=str(intent_d.get("ready_primary_label", "Open now")),
        ready_secondary_label=str(intent_d.get("ready_secondary_label", "Later")),
        suppress_helper_while_active=bool(intent_d.get("suppress_helper_while_active", False)),
    )
    steps = [
        PlanStep(
            id=str(s["id"]),
            capability=str(s["capability"]),
            recipe_id=str(s["recipe_id"]),
            title=str(s["title"]),
            working_text=str(s["working_text"]),
            action=str(s["action"]),
            params=dict(s.get("params") or {}),
            requires_confirmation=bool(s.get("requires_confirmation", False)),
            confirmation_reason=str(s.get("confirmation_reason") or ""),
            undoable=bool(s.get("undoable", True)),
            estimated_seconds=float(s.get("estimated_seconds") or 4.0),
            requires_reboot=bool(s.get("requires_reboot", False)),
            download_size_gb=float(s.get("download_size_gb") or 0.0),
            fallback_recipes=list(s.get("fallback_recipes") or []),
        )
        for s in (plan_dict.get("steps") or [])
    ]
    return GoalPlan(
        intent=intent,
        steps=steps,
        warnings=list(plan_dict.get("warnings") or []),
        blockers=list(plan_dict.get("blockers") or []),
        advisories=dict(plan_dict.get("advisories") or {}),
        already_satisfied=bool(plan_dict.get("already_satisfied", False)),
        download_heads_up=plan_dict.get("download_heads_up"),
    )
