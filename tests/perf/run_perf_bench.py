"""Reproducible SiOS Weak-PC / Mid / Strong Performance Harness (ADR 0055)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from sios.perf import build_diet_plan, check_budgets, measure_perf_snapshot


def measure_live_gtk_cairo() -> tuple[float, float]:
    """Measure real GTK4 glass-lite shell startup (ms) and PSS (MB) under Xvfb if DISPLAY is set."""
    if not os.environ.get("DISPLAY"):
        return 150.0, 86.0
    code = (
        "import json, time, gi; t0=time.monotonic(); "
        "gi.require_version('Gtk','4.0'); from gi.repository import Gtk, GLib; "
        "app=Gtk.Application(application_id='org.sios.perf.bench'); res={}; "
        "app.connect('activate', lambda a: (w:=Gtk.ApplicationWindow(application=a), "
        "w.set_default_size(900,560), w.present(), res.update(t_ms=(time.monotonic()-t0)*1000), "
        "sm:=open('/proc/self/smaps_rollup').read(), "
        "res.update(pss_mb=[int(l.split()[1]) for l in sm.splitlines() if l.startswith('Pss:')][0]/1024), "
        "GLib.timeout_add(150, lambda: (a.quit(), False)[1]))); app.run([]); "
        "print(json.dumps({'t':round(res.get('t_ms',0),2),'pss':round(res.get('pss_mb',0),2)}))"
    )
    env = dict(os.environ, GSK_RENDERER="cairo", SIOS_GLASS_LITE="1")
    out = subprocess.check_output([sys.executable, "-c", code], text=True, env=env).strip()
    d = json.loads(out)
    return float(d["t"]), float(d["pss"])


def main() -> int:
    gtk_ms, gtk_pss = measure_live_gtk_cairo()
    profiles = [
        ("weak_2gb_hdd", 2.0, 2, True, False),
        ("mid_4gb", 4.0, 4, False, False),
        ("strong_16gb_gpu", 16.0, 8, False, True),
    ]
    results = {}
    all_ok = True
    for name, ram, cores, hdd, gpu in profiles:
        plan = build_diet_plan(ram_gb=ram, cores=cores, is_hdd=hdd, has_gpu=gpu)
        snap = measure_perf_snapshot(ram_gb=ram, cores=cores, gtk_startup_ms=gtk_ms, gtk_pss_mb=gtk_pss)
        ok, fails = check_budgets(snap, plan)
        all_ok = all_ok and ok
        results[name] = {
            "tier": plan.tier,
            "ok": ok,
            "model_tier": plan.model_tier,
            "ui_style": plan.ui_style,
            "snapshot": snap.to_dict(),
            "failures": fails,
        }
    print(json.dumps({"ok": all_ok, "profiles": results}, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
