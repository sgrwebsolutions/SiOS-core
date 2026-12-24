"""SiOS real end-to-end self-improvement loop (ADR 0029)."""

from sios.self_improve.apply import (
    ApplyOutcome,
    apply_candidate_with_watchdog,
    rollback_last_improvement,
    watchdog_health_check,
)
from sios.self_improve.guard import (
    SAFE_TUNING_KEYS,
    check_all_targets,
    check_target_path,
    check_tuning_keys,
)
from sios.self_improve.journal import (
    ImproveSettings,
    JournalEntry,
    format_improvement_journal,
    load_improve_settings,
    load_pending,
    parse_improve_intent,
    read_journal,
    update_improve_settings,
)
from sios.self_improve.loop import LoopCycleResult, SelfImprovementLoop
from sios.self_improve.measure import MeasureReport, TrialStats, evaluate_trials
from sios.self_improve.observe import (
    SIGNAL_TYPES,
    PainPoint,
    TelemetryEvent,
    TelemetryStore,
    record_signal,
    redact_text,
)
from sios.self_improve.propose import (
    ImprovementCandidate,
    check_idle_gate,
    check_rate_limit,
    propose_from_pain_points,
)
from sios.self_improve.sandbox_test import IsolationResult, test_candidate_in_isolation

__all__ = [
    "ApplyOutcome",
    "ImproveSettings",
    "ImprovementCandidate",
    "IsolationResult",
    "JournalEntry",
    "LoopCycleResult",
    "MeasureReport",
    "PainPoint",
    "SAFE_TUNING_KEYS",
    "SIGNAL_TYPES",
    "SelfImprovementLoop",
    "TelemetryEvent",
    "TelemetryStore",
    "TrialStats",
    "apply_candidate_with_watchdog",
    "check_all_targets",
    "check_idle_gate",
    "check_rate_limit",
    "check_target_path",
    "check_tuning_keys",
    "evaluate_trials",
    "format_improvement_journal",
    "load_improve_settings",
    "load_pending",
    "parse_improve_intent",
    "propose_from_pain_points",
    "read_journal",
    "record_signal",
    "redact_text",
    "rollback_last_improvement",
    "test_candidate_in_isolation",
    "update_improve_settings",
    "watchdog_health_check",
]
