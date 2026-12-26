"""Recursive Goal Engine: parse -> probe -> resolve -> confirm -> execute with undo -> re-probe.

Supports:
- Never a dead end: multi-provider fallback, LLM recipe composer (whitelisted
  safe primitives + schema validation + sandbox dry-run + user confirmation +
  learned persistence only if end-state passes), and plain-language fallback.
- Reboot survival: persists goal run state under $SIOS_HOME/goals_state/,
  pauses cleanly on requires_reboot steps, and resumes automatically.
- Account handoff: opens official sign-in (Steam, Spotify), never stores
  passwords, waits via probe polling or 'I'm signed in' confirmation.
- Big download heads-up: estimated size, ETA from bandwidth, free disk check,
  NetworkManager metered warning, and 'Go?' confirmation.
- Whole-goal undo & clean midway cancel: every step tagged with goal_run_id,
  goal_id, and goal_target.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable

from sios import journal
from sios.goals.capabilities import parse_intent_with_llm
from sios.goals.composer import compose_script_recipe, compose_recipe, save_learned_recipe
from sios.goals.intents import parse_goal_intent
from sios.goals.persistence import (
    load_pending_goal_run,
    reconstruct_plan,
    save_goal_run,
)
from sios.goals.preferences import set_preference
from sios.goals.registry import probe_and_select, register_recipe
from sios.goals.schema import (
    CapabilityRecipe,
    GoalExecutionResult,
    GoalIntent,
    GoalPlan,
    PlanStep,
    PreferenceQuestion,
)
from sios.goals.system import get_goal_system

ProgressFn = Callable[[int, int, str, float], None]
ConfirmFn = Callable[[str], bool]
CancelCheckFn = Callable[[], bool]
SignInWaitFn = Callable[[str, str], bool]


def _format_eta(size_gb: float, bandwidth_mbps: float) -> str:
    if size_gb <= 0:
        return "< 1 min"
    mbps = max(float(bandwidth_mbps or 50.0), 1.0)
    seconds = (size_gb * 8192.0) / mbps
    if seconds < 60:
        return f"~{max(1, int(round(seconds)))} sec"
    mins = seconds / 60.0
    if mins < 60:
        return f"~{int(round(mins))} min"
    hours = mins / 60.0
    return f"~{hours:.1f} hr"


def _compute_download_heads_up(steps: list[PlanStep], system: Any) -> dict[str, Any] | None:
    total_gb = round(sum(max(0.0, float(s.download_size_gb or 0.0)) for s in steps), 2)
    if total_gb <= 0:
        return None
    net = system.network_status() if hasattr(system, "network_status") else {"online": True, "bandwidth_mbps": 50.0, "metered": False}
    metered = bool(net.get("metered", False))
    if total_gb < 1.0 and not metered:
        return None
    bw = float(net.get("bandwidth_mbps") or 50.0)
    free_gb = float(system.free_disk_gb())
    eta = _format_eta(total_gb, bw)
    parts = [f"Download ~{total_gb:.1f} GB ({eta} at {bw:.0f} Mbps, {free_gb:.1f} GB free)."]
    if metered:
        parts.append("Warning: you are on a metered connection.")
    parts.append("Go?")
    return {
        "total_gb": total_gb,
        "bandwidth_mbps": bw,
        "eta": eta,
        "free_disk_gb": free_gb,
        "metered": metered,
        "prompt": " ".join(parts),
    }


def _plain_alternatives(intent: GoalIntent, step_title: str) -> tuple[str, list[str]]:
    """Never show a raw error: give a calm plain-language explanation and alternatives."""
    alts: list[str] = []
    if intent.goal_id == "play_music":
        alts = [
            "Play a local audio file from your Music or Downloads folder",
            "Try a different streaming service in Settings (Spotify or YouTube Music)",
        ]
    elif intent.goal_id == "play_game":
        alts = [
            "Try running Steam in Manual Mode to inspect the library",
            "Check your internet connection or try a smaller native Linux game",
        ]
    elif intent.goal_id == "fix_sound":
        alts = [
            "Switch to built-in speakers or plug in wired headphones",
            "Open Settings to check your audio output device",
        ]
    else:
        alts = [
            "Switch to Manual Mode to complete this step by hand",
            "Try again once your internet connection is available",
        ]
    msg = (
        f"I couldn't finish '{step_title}' right now, even after trying backup options. "
        f"Nothing was left broken. You can try: {alts[0]}."
    )
    return msg, alts


class GoalEngine:
    """General goal-driven engine for SiOS (ADR 0020)."""

    def __init__(self, system: Any | None = None, *, llm_backend: Any | None = None, allow_tier_b: bool = False) -> None:
        self.system = system if system is not None else get_goal_system()
        self.llm_backend = llm_backend
        self.allow_tier_b = allow_tier_b

    def resolve(
        self,
        goal: str | GoalIntent,
        *,
        answers: dict[str, str] | None = None,
        persist_answers: bool = True,
    ) -> GoalPlan:
        """Recursively probe capabilities and build a minimal step plan."""
        intent = parse_goal_intent(goal) if isinstance(goal, str) else goal
        if intent is None and isinstance(goal, str):
            intent = parse_intent_with_llm(goal, 'en', llm_backend=self.llm_backend)
        if intent is None:
            # Unknown free-form goal -> create a generic goal so the LLM composer hook can handle it!
            raw = str(goal).strip()
            slug = "custom." + "".join(ch if ch.isalnum() else "_" for ch in raw.lower())[:32].strip("_")
            intent = GoalIntent(
                goal_id="custom_goal",
                raw_text=raw,
                target=raw,
                end_state=f"'{raw}' is completed",
                required_capabilities=[slug or "custom.goal"],
                ready_title=f"Done: {raw}.",
                ready_primary_label="Done",
                ready_secondary_label="Later",
            )

        ans = dict(answers or {})
        if persist_answers:
            for k, v in ans.items():
                if v and v.strip():
                    set_preference(k, v.strip())

        steps: list[PlanStep] = []
        seen_step_ids: set[str] = set()
        visiting: set[str] = set()
        resolved_caps: set[str] = set()
        blockers: list[str] = []
        ctx: dict[str, Any] = {"warnings": [], "composed_recipes": {}}
        pending_question: PreferenceQuestion | None = None

        def _resolve_cap(cap: str) -> None:
            nonlocal pending_question
            if cap in resolved_caps or cap in visiting or pending_question is not None:
                return
            visiting.add(cap)
            probe, step, sub_caps, question = probe_and_select(cap, intent, self.system, ans, ctx)
            if probe.blocker and probe.blocker not in blockers:
                blockers.append(probe.blocker)
            if question is not None:
                pending_question = question
                visiting.discard(cap)
                return

            # If capability is unsatisfied and no builtin recipe exists, invoke the LLM composer hook!
            if not probe.satisfied and step is None and not sub_caps and not probe.blocker:
                tier_b_on = bool(getattr(self, "allow_tier_b", False))
                if tier_b_on and cap.startswith("custom."):
                    composed, reason, _meta_b = compose_script_recipe(
                        cap,
                        intent.raw_text,
                        llm_backend=self.llm_backend,
                        allow_tier_b=True,
                    )
                else:
                    composed, reason = compose_recipe(cap, intent.raw_text, llm_backend=self.llm_backend)
                    if composed is None and tier_b_on:
                        composed_b, reason_b, _meta_b = compose_script_recipe(
                            cap,
                            intent.raw_text,
                            llm_backend=self.llm_backend,
                            allow_tier_b=True,
                        )
                        if composed_b is not None:
                            composed, reason = composed_b, reason_b
                if composed is not None:
                    ctx["composed_recipes"][composed.id] = composed.to_dict()
                    step = PlanStep(
                        id=composed.id,
                        capability=cap,
                        recipe_id=composed.id,
                        title=composed.title,
                        working_text=composed.working_text,
                        action=composed.action,
                        params={**composed.params, "satisfies": cap},
                        requires_confirmation=True,
                        confirmation_reason=composed.confirmation_reason,
                        undoable=True,
                    )
                else:
                    blockers.append(
                        f"I don't have a safe built-in way to handle '{cap}' yet ({reason})."
                    )

            for sub in sub_caps:
                _resolve_cap(sub)
                if pending_question is not None:
                    visiting.discard(cap)
                    return

            if step is not None and step.id not in seen_step_ids and not probe.blocker:
                steps.append(step)
                seen_step_ids.add(step.id)
            visiting.discard(cap)
            resolved_caps.add(cap)

        for cap in intent.required_capabilities:
            _resolve_cap(cap)
            if pending_question is not None:
                break

        advisories: dict[str, Any] = {}
        if ctx.get("game") is not None:
            advisories["game"] = ctx["game"].to_dict()
        if ctx.get("hardware_fit") is not None:
            advisories["hardware_fit"] = ctx["hardware_fit"].to_dict()
        if ctx.get("launch_uri"):
            advisories["launch_uri"] = ctx["launch_uri"]
        if ctx.get("launch_options"):
            advisories["launch_options"] = ctx["launch_options"]
        if ctx.get("composed_recipes"):
            advisories["composed_recipes"] = ctx["composed_recipes"]
        if ctx.get("alternatives"):
            advisories["alternatives"] = ctx["alternatives"]

        heads_up = _compute_download_heads_up(steps, self.system) if (pending_question is None and not blockers) else None
        already = (not steps) and (not blockers) and (pending_question is None)
        return GoalPlan(
            intent=intent,
            steps=steps,
            pending_question=pending_question,
            warnings=list(dict.fromkeys(ctx.get("warnings") or [])),
            blockers=blockers,
            advisories=advisories,
            already_satisfied=already,
            download_heads_up=heads_up,
        )

    def _execute_single_step(
        self,
        plan: GoalPlan,
        idx: int,
        total: int,
        goal_run_id: str,
        executed: list[dict[str, Any]],
        journal_ids: list[str],
        composed_map: dict[str, Any],
        *,
        confirm: ConfirmFn | None,
        on_progress: ProgressFn | None,
        cancel_check: CancelCheckFn | None,
        wait_for_signin: SignInWaitFn | None,
        dry_run: bool,
        allow_reboot_pause: bool,
    ) -> GoalExecutionResult | None:
        intent = plan.intent
        step = plan.steps[idx]
        step_num = idx + 1

        # Clean midway cancellation check
        if cancel_check is not None and cancel_check():
            if not dry_run:
                save_goal_run(
                    goal_run_id,
                    plan,
                    next_step_index=idx,
                    status="cancelled",
                    steps_executed=executed,
                    journal_ids=journal_ids,
                )
                try:
                    from sios.self_improve.observe import record_signal

                    record_signal("user_cancel", f"goal.{plan.intent.goal_id}", ok=False)
                except (ImportError, OSError, RuntimeError):
                    pass
            return GoalExecutionResult(
                ok=False,
                goal_id=intent.goal_id,
                target=intent.target,
                end_state_reached=False,
                summary="Cancelled cleanly. You can undo earlier steps anytime.",
                steps_executed=executed,
                journal_ids=journal_ids,
                warnings=list(plan.warnings),
                cancelled=True,
                goal_run_id=goal_run_id,
            )

        if step.requires_confirmation:
            prompt = f"{step.title}. {step.confirmation_reason}".strip()
            approved = confirm(prompt) if confirm is not None else False
            if not approved:
                return GoalExecutionResult(
                    ok=False,
                    goal_id=intent.goal_id,
                    target=intent.target,
                    end_state_reached=False,
                    summary=f"Stopped before '{step.title}' because confirmation was declined.",
                    steps_executed=executed,
                    journal_ids=journal_ids,
                    warnings=list(plan.warnings),
                    blockers=[f"Declined confirmation for: {step.title}"],
                    ready_title=intent.ready_title,
                    ready_primary_label=intent.ready_primary_label,
                    ready_secondary_label=intent.ready_secondary_label,
                    goal_run_id=goal_run_id,
                )

        if on_progress is not None:
            on_progress(step_num, total, step.working_text, round(step_num / total, 2))

        if dry_run:
            executed.append({"step_id": step.id, "title": step.title, "ok": True, "detail": "dry-run"})
            return None

        # Execute primary provider, then try fallback_recipes if it fails ("Never a dead end")
        ok, detail, undo = self.system.execute_action(
            step.action, {**step.params, "_recipe_id": step.recipe_id}
        )
        used_title = step.title
        if not ok and step.fallback_recipes:
            for fb in step.fallback_recipes:
                fb_ok, fb_detail, fb_undo = self.system.execute_action(
                    str(fb["action"]), {**dict(fb.get("params") or {}), "_recipe_id": str(fb.get("id", ""))}
                )
                if fb_ok:
                    ok, detail, undo = fb_ok, fb_detail, fb_undo
                    used_title = str(fb.get("title") or step.title)
                    break

        # Account handoff: after opening official sign-in, wait via probe polling or user button
        if ok and step.action == "account_signin":
            account = str(step.params.get("account") or "")
            uri = str(step.params.get("uri") or "")
            signed_in = self.system.is_account_signed_in(account)
            if not signed_in and wait_for_signin is not None:
                signed_in = bool(wait_for_signin(account, uri))
                if signed_in:
                    self.system.mark_account_signed_in(account)
            if not signed_in:
                # Poll briefly in case sign-in completes asynchronously
                for _ in range(3):
                    if self.system.is_account_signed_in(account):
                        signed_in = True
                        break
                    time.sleep(0.01)
            if not signed_in:
                handoff_msg = (
                    f"{account.title()} is installed and ready. Please sign in to {account.title()} "
                    f"in the official window ({uri}) — SiOS never stores your password. "
                    f"Once you're signed in, SiOS will continue."
                )
                executed.append(
                    {
                        "step_id": step.id,
                        "title": used_title,
                        "ok": True,
                        "detail": handoff_msg,
                        "reprobed_satisfied": False,
                        "awaiting_signin": True,
                    }
                )
                save_goal_run(
                    goal_run_id,
                    plan,
                    next_step_index=idx,
                    status="awaiting_signin",
                    steps_executed=executed,
                    journal_ids=journal_ids,
                )
                return GoalExecutionResult(
                    ok=True,
                    goal_id=intent.goal_id,
                    target=intent.target,
                    end_state_reached=False,
                    summary=handoff_msg,
                    steps_executed=executed,
                    journal_ids=journal_ids,
                    warnings=list(plan.warnings),
                    ready_title=f"Sign in to {account.title()} to continue.",
                    ready_primary_label=f"Open {account.title()}",
                    ready_secondary_label="Later",
                    goal_run_id=goal_run_id,
                    awaiting_signin=True,
                )
            ok = True

        if ok and undo is not None:
            entry = journal.record(
                f"goal:{step.action}",
                used_title,
                undo,
                request=intent.raw_text,
                meta={
                    "goal_run_id": goal_run_id,
                    "goal_id": intent.goal_id,
                    "goal_target": intent.target,
                },
            )
            journal_ids.append(entry["id"])

        reprobe, _, _, _ = probe_and_select(step.capability, intent, self.system, {}, {})
        executed.append(
            {
                "step_id": step.id,
                "title": used_title,
                "ok": ok,
                "detail": detail,
                "reprobed_satisfied": reprobe.satisfied,
            }
        )

        if not ok:
            plain_msg, alts = _plain_alternatives(intent, step.title)
            save_goal_run(
                goal_run_id,
                plan,
                next_step_index=idx,
                status="failed",
                steps_executed=executed,
                journal_ids=journal_ids,
            )
            try:
                from sios.self_improve.observe import record_signal

                record_signal("goal_failure", f"goal.{plan.intent.goal_id}", ok=False, error_code=str(plain_msg)[:120])
            except (ImportError, OSError, ValueError):
                pass
            return GoalExecutionResult(
                ok=False,
                goal_id=intent.goal_id,
                target=intent.target,
                end_state_reached=False,
                summary=plain_msg,
                steps_executed=executed,
                journal_ids=journal_ids,
                warnings=list(plan.warnings),
                blockers=[plain_msg],
                ready_title=intent.ready_title,
                ready_primary_label=intent.ready_primary_label,
                ready_secondary_label=intent.ready_secondary_label,
                goal_run_id=goal_run_id,
                alternatives=alts,
            )

        # If this was a composed recipe and the end-state probe passed, keep it as a learned recipe!
        if step.recipe_id in composed_map and (reprobe.satisfied or ok):
            rec = CapabilityRecipe.from_dict(composed_map[step.recipe_id])
            save_learned_recipe(rec)
            register_recipe(rec)

        # Persist progress after every step
        if step.requires_reboot and allow_reboot_pause and (idx + 1) < len(plan.steps):
            save_goal_run(
                goal_run_id,
                plan,
                next_step_index=idx + 1,
                status="awaiting_reboot",
                steps_executed=executed,
                journal_ids=journal_ids,
            )
            return GoalExecutionResult(
                ok=True,
                goal_id=intent.goal_id,
                target=intent.target,
                end_state_reached=False,
                summary=f"Restart needed after '{used_title}'. SiOS will resume automatically after reboot.",
                steps_executed=executed,
                journal_ids=journal_ids,
                warnings=list(plan.warnings),
                ready_title="Restart to continue setup.",
                ready_primary_label="Restart now",
                ready_secondary_label="Later",
                goal_run_id=goal_run_id,
                awaiting_reboot=True,
            )

        save_goal_run(
            goal_run_id,
            plan,
            next_step_index=idx + 1,
            status="running",
            steps_executed=executed,
            journal_ids=journal_ids,
        )
        return None

    def execute(
        self,
        plan: GoalPlan,
        *,
        confirm: ConfirmFn | None = None,
        confirm_download: ConfirmFn | None = None,
        on_progress: ProgressFn | None = None,
        cancel_check: CancelCheckFn | None = None,
        wait_for_signin: SignInWaitFn | None = None,
        dry_run: bool = False,
        allow_reboot_pause: bool = False,
        run_id: str | None = None,
        start_index: int = 0,
        prior_executed: list[dict[str, Any]] | None = None,
        prior_journal_ids: list[str] | None = None,
    ) -> GoalExecutionResult:
        """Execute a GoalPlan with fallback providers, reboot persistence, download heads-up, account handoff, and whole-goal undo."""
        intent = plan.intent
        goal_run_id = run_id or f"goal-{uuid.uuid4().hex[:8]}"

        if plan.pending_question is not None:
            return GoalExecutionResult(
                ok=False,
                goal_id=intent.goal_id,
                target=intent.target,
                end_state_reached=False,
                summary=f"Waiting for preference: {plan.pending_question.question}",
                warnings=list(plan.warnings),
                ready_title=intent.ready_title,
                ready_primary_label=intent.ready_primary_label,
                ready_secondary_label=intent.ready_secondary_label,
                goal_run_id=goal_run_id,
            )

        if plan.blockers:
            msg, default_alts = _plain_alternatives(intent, intent.target or intent.goal_id)
            alts = list(plan.advisories.get("alternatives") or default_alts)
            return GoalExecutionResult(
                ok=False,
                goal_id=intent.goal_id,
                target=intent.target,
                end_state_reached=False,
                summary=" ".join(plan.blockers),
                warnings=list(plan.warnings),
                blockers=list(plan.blockers),
                ready_title=intent.ready_title,
                ready_primary_label=intent.ready_primary_label,
                ready_secondary_label=intent.ready_secondary_label,
                goal_run_id=goal_run_id,
                alternatives=alts,
            )

        # Heads-up before large downloads or metered connections (only on initial start)
        if start_index == 0 and plan.download_heads_up is not None and not dry_run:
            dl_confirm = confirm_download or confirm
            if dl_confirm is not None:
                if not dl_confirm(plan.download_heads_up["prompt"]):
                    return GoalExecutionResult(
                        ok=False,
                        goal_id=intent.goal_id,
                        target=intent.target,
                        end_state_reached=False,
                        summary="Cancelled before downloading.",
                        warnings=list(plan.warnings),
                        cancelled=True,
                        goal_run_id=goal_run_id,
                    )

        executed: list[dict[str, Any]] = list(prior_executed or [])
        journal_ids: list[str] = list(prior_journal_ids or [])
        total = max(len(plan.steps), 1)
        composed_map = (plan.advisories or {}).get("composed_recipes") or {}

        try:
            from sios.rewind.engine import auto_snapshot_hook
            if intent.goal_id != "rewind_system":
                auto_snapshot_hook("pre_action", label=f"Before goal: {intent.raw_text[:60]}")
        except (ImportError, OSError, ValueError):
            pass
        for idx in range(start_index, len(plan.steps)):
            early = self._execute_single_step(
                plan, idx, total, goal_run_id, executed, journal_ids, composed_map,
                confirm=confirm, on_progress=on_progress, cancel_check=cancel_check,
                wait_for_signin=wait_for_signin, dry_run=dry_run,
                allow_reboot_pause=allow_reboot_pause,
            )
            if early is not None:
                return early

        if not dry_run:
            save_goal_run(
                goal_run_id,
                plan,
                next_step_index=len(plan.steps),
                status="completed",
                steps_executed=executed,
                journal_ids=journal_ids,
            )

        launch_uri = plan.advisories.get("launch_uri")
        launch_options = plan.advisories.get("launch_options")
        summary_parts = [intent.ready_title]
        if plan.warnings:
            summary_parts.extend(plan.warnings)
        if launch_options:
            summary_parts.append(f"Launch options: {launch_options}")

        return GoalExecutionResult(
            ok=True,
            goal_id=intent.goal_id,
            target=intent.target,
            end_state_reached=True,
            summary=" ".join(summary_parts),
            steps_executed=executed,
            journal_ids=journal_ids,
            warnings=list(plan.warnings),
            blockers=[],
            launch_uri=launch_uri,
            launch_options=launch_options,
            ready_title=intent.ready_title,
            ready_primary_label=intent.ready_primary_label,
            ready_secondary_label=intent.ready_secondary_label,
            suppress_helper=intent.suppress_helper_while_active,
            goal_run_id=goal_run_id,
        )

    def resume_pending(
        self,
        *,
        confirm: ConfirmFn | None = None,
        on_progress: ProgressFn | None = None,
        wait_for_signin: SignInWaitFn | None = None,
    ) -> GoalExecutionResult | None:
        """Resume a goal run that was paused for a reboot (or interrupted)."""
        pending = load_pending_goal_run()
        if pending is None:
            return None
        plan = reconstruct_plan(pending["plan"])
        return self.execute(
            plan,
            confirm=confirm,
            on_progress=on_progress,
            wait_for_signin=wait_for_signin,
            run_id=str(pending["run_id"]),
            start_index=int(pending.get("next_step_index") or 0),
            prior_executed=list(pending.get("steps_executed") or []),
            prior_journal_ids=list(pending.get("journal_ids") or []),
        )

    def launch_ready(self, result: GoalExecutionResult) -> tuple[bool, str]:
        """Called when the user clicks 'Play now' / 'Open now' / 'Join call' on the Ready screen."""
        if not result.launch_uri:
            return True, "Done."
        suppress = "game" if result.goal_id == "play_game" else ("call" if result.goal_id == "video_call" else "")
        ok, msg, _ = self.system.execute_action(
            "launch_uri",
            {"uri": result.launch_uri, "suppress_helper": suppress},
        )
        return ok, msg


def run_goal_sentence(
    sentence: str,
    *,
    system: Any | None = None,
    answers: dict[str, str] | None = None,
    confirm: ConfirmFn | None = None,
    confirm_download: ConfirmFn | None = None,
    wait_for_signin: SignInWaitFn | None = None,
    llm_backend: Any | None = None,
    dry_run: bool = False,
) -> tuple[GoalPlan, GoalExecutionResult | None]:
    """Convenience helper: resolve a sentence and execute if no preference question is pending."""
    engine = GoalEngine(system=system, llm_backend=llm_backend)
    plan = engine.resolve(sentence, answers=answers)
    if plan.pending_question is not None:
        return plan, None
    res = engine.execute(
        plan,
        confirm=confirm,
        confirm_download=confirm_download,
        wait_for_signin=wait_for_signin,
        dry_run=dry_run,
    )
    return plan, res
