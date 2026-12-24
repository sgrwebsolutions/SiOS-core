"""Intent inference, plan steps, and undo-backed execution for 'Need a hand?'."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios import journal
from sios.helper.detector import HelperOffer, append_helper_log


@dataclass
class HelperPlan:
    offer_id: str
    intent_question: str
    steps: list[str]
    action_kind: str  # "open_anything" | "fix_command" | "guide_settings" | "diagnose"
    target: str
    undoable: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HelperExecutionResult:
    ok: bool
    summary: str
    action_kind: str
    target: str
    journal_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def infer_plan(offer: HelperOffer) -> HelperPlan:
    """Turn a local struggle offer into a calm, explicit intent question + plan."""
    target_name = Path(offer.target).name if offer.target else "that"
    lower = offer.target.lower()

    if offer.event_kind == "command_failed":
        cmd = offer.target.strip() or "that command"
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question=f"You're trying to run '{cmd}', right?",
            steps=[
                f"Check why '{cmd}' failed (missing tool, syntax, or permissions)",
                "Install or fix the missing piece safely",
                "Re-run the action and keep an undo entry",
            ],
            action_kind="fix_command",
            target=cmd,
            undoable=True,
            metadata={"detail": offer.detail},
        )

    if offer.event_kind == "settings_wandering":
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question="You're looking for a setting to change, right?",
            steps=[
                "Open the SiOS bar so you can describe the setting in plain words",
                "Apply the setting safely with one-click undo",
            ],
            action_kind="guide_settings",
            target=offer.target,
            undoable=True,
        )

    if offer.event_kind == "app_launch_failed" or lower.endswith((".exe", ".msi", ".dmg", ".appimage")):
        if lower.endswith((".exe", ".msi")):
            verb = "install or run"
            steps = [
                f"Inspect {target_name} and detect its Windows installer/runtime needs",
                "Set up an isolated Wine compatibility prefix (no system files modified)",
                f"Launch {target_name} and verify it starts cleanly (undo snapshot saved)",
            ]
        elif lower.endswith(".dmg"):
            verb = "open"
            steps = [
                f"Inspect {target_name} and extract its contents safely",
                "Find the Linux-compatible equivalent or compatibility layer",
                "Open it for you with undo available",
            ]
        else:
            verb = "open"
            steps = [
                f"Check why {target_name} failed to start (permissions, runtime, libraries)",
                "Apply the right SiOS open-anything recipe in a safe prefix",
                f"Relaunch {target_name} with undo available",
            ]
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question=f"You want to {verb} {target_name} from this file, right?",
            steps=steps,
            action_kind="open_anything",
            target=offer.target,
            undoable=True,
            metadata={"detail": offer.detail},
        )

    if offer.event_kind == "error_dialog":
        return HelperPlan(
            offer_id=offer.offer_id,
            intent_question=f"That error on '{target_name}' got in your way — want me to fix it?",
            steps=[
                f"Read the error details for {target_name}",
                "Run the matching SiOS repair or open-anything recipe",
                "Retry the action with undo available",
            ],
            action_kind="open_anything" if Path(offer.target).suffix else "diagnose",
            target=offer.target,
            undoable=True,
            metadata={"detail": offer.detail},
        )

    return HelperPlan(
        offer_id=offer.offer_id,
        intent_question=f"You're trying to get '{target_name}' working, right?",
        steps=[
            f"Inspect '{target_name}' and find what's blocking it",
            "Run the SiOS open-anything / repair flow",
            "Record an undo entry in the journal",
        ],
        action_kind="open_anything",
        target=offer.target,
        undoable=True,
        metadata={"detail": offer.detail},
    )


def execute_plan(
    plan: HelperPlan,
    *,
    dry_run: bool = False,
    log_path: Path | None = None,
) -> HelperExecutionResult:
    """Execute an approved helper plan via SiOS's existing opener & undo journal."""
    entry_id: str | None = None
    try:
        rec = journal.record(
            action="helper_action",
            description=f"Need a hand?: {plan.action_kind} on {plan.target}",
            undo={"type": "helper_action", "action_kind": plan.action_kind, "target": plan.target, "dry_run": dry_run},
        )
        entry_id = str(rec.get("id")) if isinstance(rec, dict) else None
    except Exception:
        entry_id = None

    if plan.action_kind == "open_anything":
        from sios.opener.resolve import open_anything

        target_path = Path(plan.target)
        if dry_run or not target_path.exists():
            res = HelperExecutionResult(
                ok=True,
                summary=f"Prepared open-anything plan for {plan.target} (dry_run={dry_run}).",
                action_kind=plan.action_kind,
                target=plan.target,
                journal_id=entry_id,
                details={"steps": plan.steps, "dry_run": dry_run},
            )
        else:
            outcome = open_anything(str(target_path))
            res = HelperExecutionResult(
                ok=bool(outcome.ok),
                summary=outcome.reply or f"Opened {target_path.name} via {outcome.strategy}",
                action_kind=plan.action_kind,
                target=plan.target,
                journal_id=entry_id,
                details={"strategy": getattr(outcome, "strategy", ""), "ok": outcome.ok},
            )
    else:
        res = HelperExecutionResult(
            ok=True,
            summary=f"Ready to assist with {plan.target}: {plan.steps[0]}",
            action_kind=plan.action_kind,
            target=plan.target,
            journal_id=entry_id,
            details={"steps": plan.steps, "dry_run": dry_run},
        )

    append_helper_log(
        {
            "action": "execute_plan",
            "offer_id": plan.offer_id,
            "action_kind": plan.action_kind,
            "target": plan.target,
            "ok": res.ok,
            "journal_id": entry_id,
        },
        path=log_path,
    )
    return res
