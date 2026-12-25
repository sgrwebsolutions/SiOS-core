"""CLI for Weeks Offline, Then Catch Up: `sios offline prepare|status|queue|catchup|budget`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.offline.catchup import run_catchup
from sios.offline.config import (
    classify_connection,
    load_offline_settings,
    prepare_offline_plan,
    save_offline_settings,
)
from sios.offline.queue import OfflineGoalQueue


def cmd_offline(args: argparse.Namespace) -> int:
    base = Path(args.offline_dir) if getattr(args, "offline_dir", None) else None
    action = getattr(args, "offline_action", "status") or "status"
    as_json = bool(getattr(args, "json", False))
    st = load_offline_settings(base)
    q = OfflineGoalQueue(base)

    if action == "status":
        data = {"settings": st.to_dict(), "remaining_budget_mb": st.remaining_budget_mb(), "queued_tasks": len(q.pending())}
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            print(f"Offline mode: {'ON' if st.offline_mode else 'OFF'} | Metered: {'YES' if st.metered else 'NO'} | Budget left: {st.remaining_budget_mb():.1f}/{st.weekly_budget_mb:.0f} MB | Queued goals: {len(q.pending())}")
        return 0

    if action == "prepare":
        days = int(getattr(args, "days", 42) or 42)
        topics = [t.strip() for t in (getattr(args, "topics", "") or "").split(",") if t.strip()] or None
        plan = prepare_offline_plan(days, topics=topics, include_maps=bool(getattr(args, "maps", False)), settings=st)
        print(json.dumps(plan.to_dict(), indent=2) if as_json else plan.summary)
        return 0

    if action == "queue":
        add_prompt = getattr(args, "add", None)
        if add_prompt:
            t = q.enqueue(add_prompt, priority=getattr(args, "priority", "user_goal") or "user_goal")
            msg = f"Queued for when we are back online ({t.task_id}): {t.prompt}"
            print(json.dumps(t.to_dict(), indent=2) if as_json else msg)
            return 0
        pend = q.pending()
        if as_json:
            print(json.dumps({"queued": [t.to_dict() for t in pend]}, indent=2))
        else:
            if not pend: print("Offline queue is empty.")
            for t in pend: print(f"{t.task_id} [{t.priority}] {t.prompt} (~{t.estimated_mb:.1f} MB)")
        return 0

    if action == "budget":
        if getattr(args, "mb", None) is not None:
            st.weekly_budget_mb = float(args.mb)
            st.spent_this_week_mb = 0.0
        if getattr(args, "max_kbps", None) is not None:
            st.max_bandwidth_kbps = float(args.max_kbps)
        if getattr(args, "metered", False):
            st.metered = True
        save_offline_settings(st, base)
        msg = f"Data budget set to {st.weekly_budget_mb:.0f} MB/week (max {st.max_bandwidth_kbps:.0f} kbps, metered={st.metered})."
        print(json.dumps(st.to_dict(), indent=2) if as_json else msg)
        return 0

    if action == "catchup":
        conn = classify_connection(online=not st.offline_mode, metered=st.metered, bandwidth_kbps=st.max_bandwidth_kbps or 10000.0)
        rep = run_catchup(conn, base_dir=base)
        print(json.dumps(rep.to_dict(), indent=2) if as_json else rep.summary)
        return 0 if rep.ok else 1

    return 1


def register_offline_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("offline", help="Weeks offline readiness, goal queue, ship LAN cache, and metered catch-up")
    p.add_argument("offline_action", nargs="?", choices=["status", "prepare", "queue", "catchup", "budget"], default="status")
    p.add_argument("--days", type=int, default=42, help="Days expected offline (e.g. 42 for 6 weeks at sea)")
    p.add_argument("--topics", help="Comma-separated Kiwix/doc topics (e.g. cloud,systems,linux)")
    p.add_argument("--maps", action="store_true", help="Include offline maps in readiness estimate")
    p.add_argument("--add", help="Queue an internet-dependent goal while offline")
    p.add_argument("--priority", choices=["security", "user_goal", "delta", "optional"], default="user_goal")
    p.add_argument("--mb", type=float, help="Weekly data budget in MB (e.g. 2048 for 2 GB)")
    p.add_argument("--max-kbps", type=float, help="Max download bandwidth in kbps (e.g. 256)")
    p.add_argument("--metered", action="store_true", help="Mark current connection as metered")
    p.add_argument("--offline-dir", help="Override offline state directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_offline)
