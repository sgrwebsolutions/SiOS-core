"""End-to-end Self-Improvement Loop orchestrator.

Cycle: observe -> propose -> test in isolation -> measure -> apply or reject -> watchdog -> log.
Reliability, rollback, and user control always come before autonomy.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sios.ants.comfort_gate import ComfortGate
from sios.config import load_config
from sios.improve import measure_workload
from sios.paths import project_root, sios_home
from sios.self_improve.apply import (
    ApplyOutcome,
    apply_candidate_with_watchdog,
    rollback_last_improvement,
)
from sios.self_improve.journal import (
    JournalEntry,
    append_journal,
    load_improve_settings,
    load_pending,
    save_pending,
)
from sios.self_improve.measure import MeasureReport, evaluate_trials, run_repeated_probe
from sios.self_improve.observe import TelemetryStore
from sios.self_improve.propose import (
    ImprovementCandidate,
    check_idle_gate,
    check_rate_limit,
    propose_from_pain_points,
    record_cycle_timestamp,
    set_cooldown,
)
from sios.self_improve.sandbox_test import IsolationResult, _copy_project_tree, test_candidate_in_isolation


@dataclass
class LoopCycleResult:
    status: str  # applied | rejected | pending_approval | auto_rolled_back | deferred | no_candidates
    candidate_id: str | None = None
    title: str = ""
    reason: str = ""
    isolation: IsolationResult | None = None
    measurement: MeasureReport | None = None
    apply: ApplyOutcome | None = None
    journal_entry: JournalEntry | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SelfImprovementLoop:
    """Real end-to-end SiOS self-improvement loop."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        home: Path | None = None,
        telemetry: TelemetryStore | None = None,
        comfort_gate: ComfortGate | None = None,
        trials: int = 3,
    ) -> None:
        self.root = (root or project_root()).resolve()
        self.home = (home or sios_home()).resolve()
        self.telemetry = telemetry or TelemetryStore(self.home / "telemetry" / "events.jsonl")
        self.comfort_gate = comfort_gate or ComfortGate()
        self.trials = max(3, int(trials))

    def _measure_candidate(self, candidate: ImprovementCandidate) -> MeasureReport:
        # 1. Explicit probes provided on candidate
        if candidate.baseline_probe is not None and candidate.candidate_probe is not None:
            b_vals = run_repeated_probe(candidate.baseline_probe, self.root, trials=self.trials)
            c_vals = run_repeated_probe(candidate.candidate_probe, self.root, trials=self.trials)
            sb_vals = (
                run_repeated_probe(candidate.secondary_baseline_probe, self.root, trials=self.trials)
                if candidate.secondary_baseline_probe is not None
                else None
            )
            sc_vals = (
                run_repeated_probe(candidate.secondary_candidate_probe, self.root, trials=self.trials)
                if candidate.secondary_candidate_probe is not None
                else None
            )
            return evaluate_trials(
                b_vals,
                c_vals,
                metric_name=candidate.metric_name,
                higher_is_better=candidate.higher_is_better,
                min_abs_delta=candidate.min_abs_delta,
                min_rel_delta=candidate.min_rel_delta,
                secondary_baseline=sb_vals,
                secondary_candidate=sc_vals,
                secondary_higher_is_better=candidate.secondary_higher_is_better,
            )

        # 2. Lab/skill patch: measure workload in live tree vs isolated copy across repeated trials
        if candidate.kind in {"lab_patch", "skill_patch"} and candidate.files:
            tmp_dir = Path(tempfile.mkdtemp(prefix="sios-si-measure-"))
            try:
                sb_root = tmp_dir / "tree"
                _copy_project_tree(self.root, sb_root)
                for rel, content in candidate.files.items():
                    dest = (sb_root / rel).resolve()
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content, encoding="utf-8")
                b_vals = [measure_workload(self.root) for _ in range(self.trials)]
                c_vals = [measure_workload(sb_root) for _ in range(self.trials)]
                return evaluate_trials(
                    b_vals,
                    c_vals,
                    metric_name=candidate.metric_name or "workload_quality",
                    higher_is_better=candidate.higher_is_better,
                    min_abs_delta=candidate.min_abs_delta,
                    min_rel_delta=candidate.min_rel_delta,
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        # 3. Script recipe: measure baseline (0.0 from recurring failures) vs repeated bwrap runs
        if candidate.script_recipe is not None:
            from sios.goals.sandbox import run_script_in_sandbox

            script = str(candidate.script_recipe.get("script") or "")
            interp = str(candidate.script_recipe.get("interpreter") or "python3")
            lang = "python" if "python" in interp else "bash"
            allow_net = bool(candidate.script_recipe.get("allow_network", False))
            b_vals = [0.0 for _ in range(self.trials)]
            c_vals = [
                1.0 if run_script_in_sandbox(script, language=lang, allow_network=allow_net, timeout_s=20).ok else 0.0
                for _ in range(self.trials)
            ]
            return evaluate_trials(
                b_vals,
                c_vals,
                metric_name="success_rate",
                higher_is_better=True,
                min_abs_delta=candidate.min_abs_delta,
                min_rel_delta=candidate.min_rel_delta,
            )

        # 4. Model switch via Brain Scout
        if candidate.kind == "model_switch":
            try:
                from sios.brain.manager import scout_and_tryout

                res = scout_and_tryout()
                if res.get("recommend_switch"):
                    b_score = float(res.get("active_score", 0.0))
                    c_score = float(res.get("candidate_score", b_score))
                    return evaluate_trials(
                        [b_score] * self.trials,
                        [c_score] * self.trials,
                        metric_name="tryout_score",
                        higher_is_better=True,
                        min_abs_delta=candidate.min_abs_delta,
                    )
            except Exception:
                pass
            return evaluate_trials([0.0] * self.trials, [0.0] * self.trials, metric_name="tryout_score")

        # Default: no measurable gain without a probe
        return evaluate_trials(
            [0.0] * self.trials,
            [0.0] * self.trials,
            metric_name=candidate.metric_name,
            higher_is_better=candidate.higher_is_better,
        )

    def _record_ledger_safe(
        self,
        candidate: ImprovementCandidate,
        *,
        sandbox_result: str,
        measure: str,
        outcome: str,
        rollback_ref: str = "none",
    ) -> None:
        try:
            from sios.core.boot_safety_sentinel import record_improvement_cycle

            record_improvement_cycle(
                title=candidate.title or candidate.id,
                observe=candidate.why or "Observed telemetry pain point",
                propose=f"{candidate.kind}: {candidate.title}",
                sandbox_result=sandbox_result,
                measure=measure,
                outcome=outcome,
                rollback_ref=rollback_ref,
                sios_home=self.home,
            )
        except Exception:
            pass

    def _check_boot_safety_gate(
        self,
        candidate: ImprovementCandidate,
        iso: IsolationResult,
        meas: MeasureReport,
        ts: str,
    ) -> LoopCycleResult | None:
        try:
            from sios.core.boot_safety_sentinel import run_boot_safety_sentinel

            sentinel = run_boot_safety_sentinel(sios_home=self.home)
        except Exception:
            return None
        if sentinel.get("verdict") != "attention_needed" and bool(sentinel.get("can_talk_to_user", True)):
            return None
        gate_reason = (
            "Refused to apply self-improvement: Boot-Safety Sentinel reported "
            f"verdict={sentinel.get('verdict')} (can_talk_to_user={sentinel.get('can_talk_to_user')})."
        )
        entry = JournalEntry(
            id=candidate.id,
            timestamp=ts,
            kind=candidate.kind,
            title=candidate.title,
            why=candidate.why,
            what_changed="",
            decision="rejected",
            reason=gate_reason,
            metric_name=meas.metric_name,
            baseline_value=meas.baseline.median,
            candidate_value=meas.candidate.median,
            trials=meas.trials,
            source=candidate.source,
            details={"sentinel": sentinel, "isolation": iso.to_dict(), "measurement": meas.to_dict()},
        )
        append_journal(entry)
        self._record_ledger_safe(
            candidate,
            sandbox_result=f"passed ({iso.reason})",
            measure=f"{meas.metric_name}: {meas.baseline.median:.4f} -> {meas.candidate.median:.4f}",
            outcome="rejected",
            rollback_ref="sentinel_blocked",
        )
        return LoopCycleResult(
            status="rejected",
            candidate_id=candidate.id,
            title=candidate.title,
            reason=gate_reason,
            isolation=iso,
            measurement=meas,
            journal_entry=entry,
            details={"sentinel": sentinel},
        )

    def evaluate_and_apply(
        self,
        candidate: ImprovementCandidate,
        *,
        approved: bool = False,
        extra_health_check: Callable[[], tuple[bool, str]] | None = None,
        btrfs_top: Path | None = None,
        now: float | None = None,
    ) -> LoopCycleResult:
        """Run isolate -> measure -> apply/reject -> watchdog -> log for one candidate."""
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        settings = load_improve_settings()

        # Mode enforcement: local mode must never auto-apply remote/Ants candidates
        mode = str(load_config().get("mode", "local"))
        if mode == "local" and candidate.source == "ants" and not approved:
            entry = JournalEntry(
                id=candidate.id,
                timestamp=ts,
                kind=candidate.kind,
                title=candidate.title,
                why=candidate.why,
                what_changed="",
                decision="rejected",
                reason="Local mode does not apply remote/Ants improvements automatically.",
                source=candidate.source,
            )
            append_journal(entry)
            return LoopCycleResult("rejected", candidate.id, candidate.title, entry.reason, journal_entry=entry)

        # Stage 3: Test in isolation (includes hard protected-core guard)
        iso = test_candidate_in_isolation(candidate, root=self.root, home=self.home)
        if not iso.passed:
            set_cooldown(candidate.fingerprint, now=now)
            entry = JournalEntry(
                id=candidate.id,
                timestamp=ts,
                kind=candidate.kind,
                title=candidate.title,
                why=candidate.why,
                what_changed="",
                decision="rejected",
                reason=iso.reason,
                source=candidate.source,
                details={"isolation": iso.to_dict()},
            )
            append_journal(entry)
            self._record_ledger_safe(candidate, sandbox_result=f"failed ({iso.reason})", measure="skipped (sandbox failed)", outcome="rejected")
            return LoopCycleResult(
                status="rejected",
                candidate_id=candidate.id,
                title=candidate.title,
                reason=iso.reason,
                isolation=iso,
                journal_entry=entry,
            )

        # Stage 4: Measure across repeated trials
        meas = self._measure_candidate(candidate)
        if not meas.passed:
            set_cooldown(candidate.fingerprint, now=now)
            entry = JournalEntry(
                id=candidate.id,
                timestamp=ts,
                kind=candidate.kind,
                title=candidate.title,
                why=candidate.why,
                what_changed="",
                decision="rejected",
                reason=meas.reason,
                metric_name=meas.metric_name,
                baseline_value=meas.baseline.median,
                candidate_value=meas.candidate.median,
                trials=meas.trials,
                source=candidate.source,
                details={"isolation": iso.to_dict(), "measurement": meas.to_dict()},
            )
            append_journal(entry)
            self._record_ledger_safe(candidate, sandbox_result=f"passed ({iso.reason})", measure=f"rejected ({meas.reason})", outcome="rejected")
            return LoopCycleResult(
                status="rejected",
                candidate_id=candidate.id,
                title=candidate.title,
                reason=meas.reason,
                isolation=iso,
                measurement=meas,
                journal_entry=entry,
            )

        # Approval gate if user enabled approval_required
        if settings.approval_required and not approved:
            pending = load_pending()
            pending.append({
                "candidate": candidate.to_serializable(),
                "measurement": meas.to_dict(),
                "queued_at": ts,
            })
            save_pending(pending)
            entry = JournalEntry(
                id=candidate.id,
                timestamp=ts,
                kind=candidate.kind,
                title=candidate.title,
                why=candidate.why,
                what_changed="(waiting for approval)",
                decision="pending_approval",
                reason="Passed sandbox and measurement; waiting for your approval.",
                metric_name=meas.metric_name,
                baseline_value=meas.baseline.median,
                candidate_value=meas.candidate.median,
                trials=meas.trials,
                source=candidate.source,
            )
            append_journal(entry)
            return LoopCycleResult(
                status="pending_approval",
                candidate_id=candidate.id,
                title=candidate.title,
                reason=entry.reason,
                isolation=iso,
                measurement=meas,
                journal_entry=entry,
            )

        blocked = self._check_boot_safety_gate(candidate, iso, meas, ts)
        if blocked is not None:
            return blocked

        # Stage 5: Atomic apply + Watchdog health check + Auto-rollback on failure
        outcome = apply_candidate_with_watchdog(
            candidate,
            meas,
            root=self.root,
            home=self.home,
            extra_health_check=extra_health_check,
            btrfs_top=btrfs_top,
        )
        record_cycle_timestamp(now=now)
        set_cooldown(candidate.fingerprint, now=now)

        decision = "applied" if outcome.applied else ("auto_rolled_back" if outcome.auto_rolled_back else "rejected")
        entry = JournalEntry(
            id=candidate.id,
            timestamp=ts,
            kind=candidate.kind,
            title=candidate.title,
            why=candidate.why,
            what_changed=outcome.what_changed,
            decision=decision,
            reason=outcome.reason,
            metric_name=meas.metric_name,
            baseline_value=meas.baseline.median,
            candidate_value=meas.candidate.median,
            trials=meas.trials,
            snapshot_id=outcome.snapshot_id,
            shared_via_ants=outcome.shared_via_ants,
            source=candidate.source,
            details={"isolation": iso.to_dict(), "measurement": meas.to_dict(), "apply": outcome.to_dict()},
        )
        append_journal(entry)
        self._record_ledger_safe(
            candidate,
            sandbox_result=f"passed ({iso.reason})",
            measure=f"{meas.metric_name}: {meas.baseline.median:.4f} -> {meas.candidate.median:.4f} ({meas.reason})",
            outcome="applied" if outcome.applied else "rejected",
            rollback_ref=str(outcome.snapshot_id or "none"),
        )
        return LoopCycleResult(
            status=decision,
            candidate_id=candidate.id,
            title=candidate.title,
            reason=outcome.reason,
            isolation=iso,
            measurement=meas,
            apply=outcome,
            journal_entry=entry,
        )

    def run_once(
        self,
        *,
        candidates: list[ImprovementCandidate] | None = None,
        incoming_ants_packets: list[tuple[dict[str, Any], str]] | None = None,
        force: bool = False,
        approved: bool = False,
        extra_health_check: Callable[[], tuple[bool, str]] | None = None,
        now: float | None = None,
    ) -> LoopCycleResult:
        """Run one complete observe -> propose -> test -> measure -> apply/reject -> log cycle."""
        settings = load_improve_settings()
        if settings.paused and not force:
            return LoopCycleResult(
                status="deferred",
                reason="Self-improvement is paused by user.",
            )

        ok_idle, why_idle = check_idle_gate(self.comfort_gate, force=force)
        if not ok_idle:
            return LoopCycleResult(status="deferred", reason=why_idle)

        if not force:
            ok_rate, why_rate = check_rate_limit(now=now)
            if not ok_rate:
                return LoopCycleResult(status="deferred", reason=why_rate)

        if candidates is None:
            pain_points = self.telemetry.detect_pain_points()
            candidates = propose_from_pain_points(
                pain_points,
                incoming_ants_packets=incoming_ants_packets,
                now=now,
            )

        if not candidates:
            return LoopCycleResult(
                status="no_candidates",
                reason="No actionable pain points or candidates found.",
            )

        return self.evaluate_and_apply(
            candidates[0],
            approved=approved,
            extra_health_check=extra_health_check,
            now=now,
        )

    def approve_pending(
        self,
        candidate_id: str | None = None,
        *,
        extra_health_check: Callable[[], tuple[bool, str]] | None = None,
    ) -> LoopCycleResult:
        """Approve and apply a queued pending improvement."""
        pending = load_pending()
        if not pending:
            return LoopCycleResult("no_candidates", reason="No pending improvements to approve.")
        idx = 0
        if candidate_id:
            for i, item in enumerate(pending):
                if item.get("candidate", {}).get("id") == candidate_id:
                    idx = i
                    break
        item = pending.pop(idx)
        save_pending(pending)
        cdict = item["candidate"]
        cand = ImprovementCandidate(**cdict)
        # Re-use stored measurement report if no runtime probes were serialized
        mdict = item.get("measurement") or {}
        if mdict.get("passed"):
            from sios.self_improve.measure import TrialStats

            meas = MeasureReport(
                metric_name=str(mdict.get("metric_name", cand.metric_name)),
                higher_is_better=bool(mdict.get("higher_is_better", cand.higher_is_better)),
                trials=int(mdict.get("trials", self.trials)),
                baseline=TrialStats(**mdict["baseline"]),
                candidate=TrialStats(**mdict["candidate"]),
                delta=float(mdict.get("delta", 0.0)),
                relative_change=float(mdict.get("relative_change", 0.0)),
                significant=bool(mdict.get("significant", True)),
                regression_detected=bool(mdict.get("regression_detected", False)),
                passed=True,
                reason=str(mdict.get("reason", "Previously verified")),
            )
            outcome = apply_candidate_with_watchdog(
                cand,
                meas,
                root=self.root,
                home=self.home,
                extra_health_check=extra_health_check,
            )
            record_cycle_timestamp()
            decision = "applied" if outcome.applied else ("auto_rolled_back" if outcome.auto_rolled_back else "rejected")
            entry = JournalEntry(
                id=cand.id,
                timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                kind=cand.kind,
                title=cand.title,
                why=cand.why,
                what_changed=outcome.what_changed,
                decision=decision,
                reason=outcome.reason,
                metric_name=meas.metric_name,
                baseline_value=meas.baseline.median,
                candidate_value=meas.candidate.median,
                trials=meas.trials,
                snapshot_id=outcome.snapshot_id,
                shared_via_ants=outcome.shared_via_ants,
                source=cand.source,
            )
            append_journal(entry)
            return LoopCycleResult(decision, cand.id, cand.title, outcome.reason, measurement=meas, apply=outcome, journal_entry=entry)

        return self.evaluate_and_apply(cand, approved=True, extra_health_check=extra_health_check)


__all__ = ["LoopCycleResult", "SelfImprovementLoop", "rollback_last_improvement"]
