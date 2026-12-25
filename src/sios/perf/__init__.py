"""Weak-PC Performance Diet & Hardware Scaling (ADR 0055)."""

from sios.perf.harness import PerfSnapshot, check_budgets, measure_cli_and_first_reply, measure_perf_snapshot
from sios.perf.profile import HardwareDietPlan, PerfBudgets, build_diet_plan, generate_systemd_diet_configs

__all__ = [
    "HardwareDietPlan",
    "PerfBudgets",
    "PerfSnapshot",
    "build_diet_plan",
    "check_budgets",
    "generate_systemd_diet_configs",
    "measure_cli_and_first_reply",
    "measure_perf_snapshot",
]
