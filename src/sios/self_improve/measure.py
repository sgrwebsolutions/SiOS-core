"""Measure stage: repeated trials, baseline comparison, significance & regression guard."""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass
class TrialStats:
    values: list[float]
    mean: float
    median: float
    stddev: float
    min_val: float
    max_val: float

    @classmethod
    def from_values(cls, values: list[float]) -> "TrialStats":
        clean = [float(v) for v in values]
        if not clean:
            return cls([], 0.0, 0.0, 0.0, 0.0, 0.0)
        mean = statistics.fmean(clean)
        med = statistics.median(clean)
        std = statistics.stdev(clean) if len(clean) >= 2 else 0.0
        return cls(
            values=[round(v, 4) for v in clean],
            mean=round(mean, 4),
            median=round(med, 4),
            stddev=round(std, 4),
            min_val=round(min(clean), 4),
            max_val=round(max(clean), 4),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MeasureReport:
    metric_name: str
    higher_is_better: bool
    trials: int
    baseline: TrialStats
    candidate: TrialStats
    delta: float
    relative_change: float
    significant: bool
    regression_detected: bool
    passed: bool
    reason: str
    secondary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_trials(
    baseline_values: list[float],
    candidate_values: list[float],
    *,
    metric_name: str = "score",
    higher_is_better: bool = True,
    min_abs_delta: float = 0.05,
    min_rel_delta: float = 0.10,
    z_threshold: float = 1.96,
    secondary_baseline: list[float] | None = None,
    secondary_candidate: list[float] | None = None,
    secondary_higher_is_better: bool = True,
    secondary_max_regression_rel: float = 0.20,
) -> MeasureReport:
    """Compare repeated baseline vs candidate trials with significance & regression checks."""
    n = min(len(baseline_values), len(candidate_values))
    if n < 1:
        empty = TrialStats.from_values([])
        return MeasureReport(
            metric_name=metric_name,
            higher_is_better=higher_is_better,
            trials=0,
            baseline=empty,
            candidate=empty,
            delta=0.0,
            relative_change=0.0,
            significant=False,
            regression_detected=False,
            passed=False,
            reason="No measurement trials were recorded.",
        )

    b_stats = TrialStats.from_values(baseline_values[:n])
    c_stats = TrialStats.from_values(candidate_values[:n])

    # Positive improvement always means better, regardless of direction
    raw_delta = c_stats.median - b_stats.median
    improvement = raw_delta if higher_is_better else -raw_delta
    denom = abs(b_stats.median) if abs(b_stats.median) > 1e-9 else 1.0
    rel_improvement = improvement / denom

    if improvement < 0:
        return MeasureReport(
            metric_name=metric_name,
            higher_is_better=higher_is_better,
            trials=n,
            baseline=b_stats,
            candidate=c_stats,
            delta=round(raw_delta, 4),
            relative_change=round(rel_improvement, 4),
            significant=False,
            regression_detected=True,
            passed=False,
            reason=(
                f"Rejected regression on {metric_name}: "
                f"baseline {b_stats.median:.3f} -> candidate {c_stats.median:.3f}."
            ),
        )

    meets_abs = improvement >= min_abs_delta
    meets_rel = (abs(b_stats.median) > 1e-9) and (rel_improvement >= min_rel_delta)
    meets_threshold = meets_abs or meets_rel

    pooled_se = math.sqrt((b_stats.stddev ** 2 + c_stats.stddev ** 2) / max(1, n))
    if pooled_se < 1e-9:
        if higher_is_better:
            significant = all(v > b_stats.median for v in c_stats.values) and improvement > 0
        else:
            significant = all(v < b_stats.median for v in c_stats.values) and improvement > 0
    else:
        mean_imp = (c_stats.mean - b_stats.mean) if higher_is_better else (b_stats.mean - c_stats.mean)
        z_score = mean_imp / pooled_se
        significant = (z_score >= z_threshold) and (improvement > 0)

    secondary_info: dict[str, Any] = {}
    if secondary_baseline and secondary_candidate:
        sb = TrialStats.from_values(secondary_baseline)
        sc = TrialStats.from_values(secondary_candidate)
        s_raw = sc.median - sb.median
        s_imp = s_raw if secondary_higher_is_better else -s_raw
        s_denom = abs(sb.median) if abs(sb.median) > 1e-9 else 1.0
        s_rel = s_imp / s_denom
        secondary_info = {"baseline": sb.to_dict(), "candidate": sc.to_dict(), "rel_change": round(s_rel, 4)}
        if s_rel < -secondary_max_regression_rel:
            return MeasureReport(
                metric_name=metric_name,
                higher_is_better=higher_is_better,
                trials=n,
                baseline=b_stats,
                candidate=c_stats,
                delta=round(raw_delta, 4),
                relative_change=round(rel_improvement, 4),
                significant=significant,
                regression_detected=True,
                passed=False,
                reason=f"Rejected due to secondary metric regression ({s_rel * 100:.1f}%).",
                secondary=secondary_info,
            )

    if not meets_threshold:
        return MeasureReport(
            metric_name=metric_name,
            higher_is_better=higher_is_better,
            trials=n,
            baseline=b_stats,
            candidate=c_stats,
            delta=round(raw_delta, 4),
            relative_change=round(rel_improvement, 4),
            significant=significant,
            regression_detected=False,
            passed=False,
            reason=(
                f"Improvement too small on {metric_name}: "
                f"{b_stats.median:.3f} -> {c_stats.median:.3f} (below threshold)."
            ),
            secondary=secondary_info,
        )

    if not significant:
        return MeasureReport(
            metric_name=metric_name,
            higher_is_better=higher_is_better,
            trials=n,
            baseline=b_stats,
            candidate=c_stats,
            delta=round(raw_delta, 4),
            relative_change=round(rel_improvement, 4),
            significant=False,
            regression_detected=False,
            passed=False,
            reason=(
                f"Improvement on {metric_name} was not statistically consistent across {n} trials "
                f"(baseline {b_stats.mean:.3f}±{b_stats.stddev:.3f}, candidate {c_stats.mean:.3f}±{c_stats.stddev:.3f})."
            ),
            secondary=secondary_info,
        )

    return MeasureReport(
        metric_name=metric_name,
        higher_is_better=higher_is_better,
        trials=n,
        baseline=b_stats,
        candidate=c_stats,
        delta=round(raw_delta, 4),
        relative_change=round(rel_improvement, 4),
        significant=True,
        regression_detected=False,
        passed=True,
        reason=(
            f"Verified improvement on {metric_name} across {n} trials: "
            f"{b_stats.median:.3f} -> {c_stats.median:.3f}."
        ),
        secondary=secondary_info,
    )


def run_repeated_probe(
    probe: Callable[[Path], float],
    target_dir: Path,
    *,
    trials: int = 3,
) -> list[float]:
    n = max(1, int(trials))
    return [float(probe(target_dir)) for _ in range(n)]
