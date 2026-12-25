"""CLI for `sios perf status|bench|apply-plan` (ADR 0055)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.perf.harness import check_budgets, measure_perf_snapshot
from sios.perf.profile import build_diet_plan, generate_systemd_diet_configs


def _cmd_perf_status(args: argparse.Namespace) -> int:
    plan = build_diet_plan(ram_gb=args.ram_gb, cores=args.cores, is_hdd=args.hdd, has_gpu=args.gpu)
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2))
    else:
        print(f"SiOS Diet Tier: {plan.tier.upper()} ({plan.ram_gb} GB RAM, {plan.cores} cores, HDD={plan.is_hdd}, GPU={plan.has_gpu})")
        print(f"  Model tier:    {plan.model_tier} (borrow-power auto-offer={plan.auto_offer_borrow_power})")
        print(f"  GTK renderer:  {plan.gtk_renderer} / style={plan.ui_style}")
        print(f"  zram/swap/IO:  zram={plan.zram_percent}% swappiness={plan.swappiness} io={plan.io_scheduler} ra={plan.readahead_kb}KB")
        print(f"  Idle PSS cap:  <= {plan.budgets.max_idle_sios_pss_mb} MB")
    return 0


def _cmd_perf_bench(args: argparse.Namespace) -> int:
    plan = build_diet_plan(ram_gb=args.ram_gb, cores=args.cores, is_hdd=args.hdd, has_gpu=args.gpu)
    snap = measure_perf_snapshot(ram_gb=args.ram_gb, cores=args.cores)
    ok, fails = check_budgets(snap, plan)
    out = {"ok": ok, "tier": plan.tier, "snapshot": snap.to_dict(), "failures": fails}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Perf Bench ({plan.tier}): {'PASS' if ok else 'FAIL'}")
        print(f"  cli_import_ms={snap.cli_import_ms} first_reply_ms={snap.first_reply_ms} cli_pss_mb={snap.cli_pss_mb} idle_sios_pss_mb={snap.estimated_idle_sios_pss_mb}")
        for f in fails:
            print(f"  FAIL: {f}")
    return 0 if ok else 1


def _cmd_perf_apply(args: argparse.Namespace) -> int:
    plan = build_diet_plan(ram_gb=args.ram_gb, cores=args.cores, is_hdd=args.hdd, has_gpu=args.gpu)
    files = generate_systemd_diet_configs(plan, Path(args.out))
    print(f"Generated {len(files)} diet config files for tier={plan.tier} in {args.out}")
    return 0


def register_perf_cli(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("perf", help="Weak-PC performance diet & hardware scaling")
    psub = p.add_subparsers(dest="perf_cmd", required=True)
    for name, fn, help_txt in [
        ("status", _cmd_perf_status, "Show hardware diet plan for a target profile"),
        ("bench", _cmd_perf_bench, "Measure startup/PSS/first-reply and enforce CI budgets"),
        ("apply-plan", _cmd_perf_apply, "Write zram, sysctl, HDD udev, earlyoom, and socket-activated systemd units"),
    ]:
        sp = psub.add_parser(name, help=help_txt)
        sp.add_argument("--ram-gb", type=float, default=2.0)
        sp.add_argument("--cores", type=int, default=2)
        sp.add_argument("--hdd", action="store_true")
        sp.add_argument("--gpu", action="store_true")
        if name == "apply-plan":
            sp.add_argument("--out", required=True)
        else:
            sp.add_argument("--json", action="store_true")
        sp.set_defaults(func=fn)
