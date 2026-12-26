"""Reproducible Weak-PC Performance Harness & CI Budget Enforcer (ADR 0055)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any

from sios.perf.profile import HardwareDietPlan, build_diet_plan


@dataclass
class PerfSnapshot:
    cli_import_ms: float
    cli_pss_mb: float
    first_reply_ms: float
    gtk_startup_ms: float | None
    gtk_pss_mb: float | None
    estimated_idle_sios_pss_mb: float | None
    ui_style: str
    desktop_measurement_status: str = "not_measured"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def measure_cli_and_first_reply() -> tuple[float, float, float]:
    """Spawn a clean Python process to measure cold sios.cli import time, PSS, and template-brain first reply."""
    code = (
        "import json, time; "
        "t0=time.monotonic(); import sios.cli; t_imp=(time.monotonic()-t0)*1000; "
        "from sios.goals.intents import parse_goal_intent; "
        "t1=time.monotonic(); g=parse_goal_intent('what is my disk space'); t_rep=(time.monotonic()-t1)*1000; "
        "sm=open('/proc/self/smaps_rollup').read(); "
        "pss=[int(l.split()[1]) for l in sm.splitlines() if l.startswith('Pss:')][0]/1024; "
        "print(json.dumps({'imp':round(t_imp,2),'pss':round(pss,2),'rep':round(t_rep,2)}))"
    )
    env = dict(os.environ)
    out = subprocess.check_output([sys.executable, "-c", code], text=True, env=env).strip()
    d = json.loads(out)
    return float(d["imp"]), float(d["pss"]), float(d["rep"])


def measure_perf_snapshot(
    *,
    ram_gb: float = 2.0,
    cores: int = 2,
    gtk_startup_ms: float | None = None,
    gtk_pss_mb: float | None = None,
) -> PerfSnapshot:
    """Measure real CLI import, PSS, and first-reply latency.

    Desktop GTK startup/PSS metrics are NEVER invented with hardcoded passing
    constants: unless real measurements are supplied by a live desktop probe,
    they are explicitly reported as None with desktop_measurement_status='not_measured'.
    """
    plan = build_diet_plan(ram_gb=ram_gb, cores=cores, is_hdd=(ram_gb <= 2.5), has_gpu=(ram_gb >= 8.0))
    imp_ms, cli_pss_mb, rep_ms = measure_cli_and_first_reply()
    if gtk_pss_mb is not None:
        active_bg = sum(1 for k, v in plan.background_services.items() if v and k != "helper_socket_activated")
        bg_overhead_mb = active_bg * 12.0
        idle_total: float | None = round(float(gtk_pss_mb) + bg_overhead_mb, 2)
    else:
        idle_total = None
    measured_desktop = gtk_startup_ms is not None and gtk_pss_mb is not None
    return PerfSnapshot(
        cli_import_ms=imp_ms,
        cli_pss_mb=cli_pss_mb,
        first_reply_ms=rep_ms,
        gtk_startup_ms=round(float(gtk_startup_ms), 2) if gtk_startup_ms is not None else None,
        gtk_pss_mb=round(float(gtk_pss_mb), 2) if gtk_pss_mb is not None else None,
        estimated_idle_sios_pss_mb=idle_total,
        ui_style=plan.ui_style,
        desktop_measurement_status="measured" if measured_desktop else "not_measured",
    )


def check_budgets(snap: PerfSnapshot, plan: HardwareDietPlan) -> tuple[bool, list[str]]:
    """Fail CI if any measured metric exceeds the hardware tier budget."""
    b = plan.budgets
    fails: list[str] = []
    if snap.cli_import_ms > b.max_cli_import_ms:
        fails.append(f"cli_import_ms {snap.cli_import_ms} > budget {b.max_cli_import_ms}")
    if snap.first_reply_ms > b.max_first_reply_ms:
        fails.append(f"first_reply_ms {snap.first_reply_ms} > budget {b.max_first_reply_ms}")
    if snap.gtk_startup_ms is not None and snap.gtk_startup_ms > b.max_gtk_startup_ms:
        fails.append(f"gtk_startup_ms {snap.gtk_startup_ms} > budget {b.max_gtk_startup_ms}")
    if snap.gtk_pss_mb is not None and snap.gtk_pss_mb > b.max_gtk_pss_mb:
        fails.append(f"gtk_pss_mb {snap.gtk_pss_mb} > budget {b.max_gtk_pss_mb}")
    if snap.estimated_idle_sios_pss_mb is not None and snap.estimated_idle_sios_pss_mb > b.max_idle_sios_pss_mb:
        fails.append(f"idle_sios_pss_mb {snap.estimated_idle_sios_pss_mb} > budget {b.max_idle_sios_pss_mb}")
    return (len(fails) == 0), fails
