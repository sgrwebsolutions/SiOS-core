"""CLI subcommands for sios workspace / sios clipboard / sios auto (ADR 0072)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from sios.paths import sios_home
from sios.workspace.automations import AutomationEngine
from sios.workspace.clipboard import ClipboardStore
from sios.workspace.modes import ModeController, WorkspaceStore


def workspace_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summarize 100% local clipboard, workspace, and automation privacy posture."""
    home = Path(base_dir) if base_dir is not None else sios_home()
    cb_stats = ClipboardStore(base_dir=home).stats()
    active_auto = AutomationEngine(base_dir=home).active_count()
    return {
        "clipboard_local_only": True,
        "secrets_skipped_count": int(cb_stats.get("secrets_skipped_count", 0)),
        "active_automations": int(active_auto),
        "cloud_egress_bytes": 0,
    }


def _cmd_clipboard(args: argparse.Namespace) -> int:
    store = ClipboardStore()
    if args.cb_cmd == "add":
        res = store.record(args.text, source_app=args.source or "")
    elif args.cb_cmd == "search":
        res = {"ok": True, "hits": store.search(args.query, limit=args.limit)}
    elif args.cb_cmd == "pin":
        res = store.pin_last()
    elif args.cb_cmd == "clear":
        res = store.clear(include_pinned=args.all)
    else:
        res = {"ok": True, "items": store.list_items(limit=20), "stats": store.stats()}
    print(json.dumps(res, indent=2))
    return 0


def _cmd_workspace(args: argparse.Namespace) -> int:
    ws = WorkspaceStore()
    mc = ModeController()
    if args.ws_cmd == "save":
        res = ws.save_workspace(args.name, apps=args.apps or [], active_folder=args.folder or "")
    elif args.ws_cmd == "switch":
        res = ws.restore_workspace(args.name)
    elif args.ws_cmd == "list":
        res = {"ok": True, "workspaces": ws.list_workspaces()}
    elif args.ws_cmd == "focus":
        res = mc.activate_mode("focus", duration_minutes=args.minutes)
    elif args.ws_cmd == "gaming":
        res = mc.activate_mode("gaming", duration_minutes=args.minutes)
    elif args.ws_cmd == "exit-mode":
        res = mc.deactivate_mode()
    else:
        res = {"ok": True, "mode": mc.current_state(), "workspaces": ws.list_workspaces()}
    print(json.dumps(res, indent=2))
    return 0


def _cmd_auto(args: argparse.Namespace) -> int:
    eng = AutomationEngine(user_root=Path(args.root).resolve() if getattr(args, "root", None) else None)
    if args.auto_cmd == "add":
        res = eng.add_rule_from_text(args.rule)
    elif args.auto_cmd == "list":
        res = {"ok": True, "rules": eng.list_rules()}
    elif args.auto_cmd == "pause":
        res = eng.set_enabled(args.target, False)
    elif args.auto_cmd == "resume":
        res = eng.set_enabled(args.target, True)
    elif args.auto_cmd == "delete":
        res = eng.delete_rule(args.target)
    elif args.auto_cmd == "run":
        res = eng.run_rule(args.rule_id, dry_run=args.dry_run)
    else:
        res = {"ok": True, "rules": eng.list_rules()}
    print(json.dumps(res, indent=2))
    return 0


def add_workspace_parsers(subparsers: Any) -> None:
    # sios clipboard
    pc = subparsers.add_parser("clipboard", help="Secret-safe 100% local clipboard history")
    sc = pc.add_subparsers(dest="cb_cmd")
    c_add = sc.add_parser("add", help="Record an entry (auto-skips secrets)")
    c_add.add_argument("text")
    c_add.add_argument("--source", default="")
    c_s = sc.add_parser("search", help="Search local clipboard history (EN/FR/RU)")
    c_s.add_argument("query")
    c_s.add_argument("--limit", type=int, default=10)
    sc.add_parser("pin", help="Pin the last clipboard entry")
    c_cl = sc.add_parser("clear", help="Clear clipboard history")
    c_cl.add_argument("--all", action="store_true")
    sc.add_parser("list", help="List recent clipboard entries")
    pc.set_defaults(func=_cmd_clipboard)

    # sios workspace
    pw = subparsers.add_parser("workspace", help="Named workspaces and Focus/Gaming modes")
    sw = pw.add_subparsers(dest="ws_cmd")
    w_sv = sw.add_parser("save", help="Save a named workspace")
    w_sv.add_argument("name")
    w_sv.add_argument("--apps", nargs="*", default=[])
    w_sv.add_argument("--folder", default="")
    w_sw = sw.add_parser("switch", help="Restore a named workspace")
    w_sw.add_argument("name")
    sw.add_parser("list", help="List saved workspaces")
    w_f = sw.add_parser("focus", help="Enable Focus mode (DND + pause background jobs)")
    w_f.add_argument("--minutes", type=int, default=45)
    w_g = sw.add_parser("gaming", help="Enable Gaming mode")
    w_g.add_argument("--minutes", type=int, default=None)
    sw.add_parser("exit-mode", help="Exit Focus/Gaming mode and restore previous state")
    sw.add_parser("status", help="Show active mode and saved workspaces")
    pw.set_defaults(func=_cmd_workspace)

    # sios auto
    pa = subparsers.add_parser("auto", help="Plain-language safe local automations (EN/FR/RU)")
    pa.add_argument("--root", default=None, help="User root directory for folder rules")
    sa = pa.add_subparsers(dest="auto_cmd")
    a_add = sa.add_parser("add", help="Compile & add a plain-language automation")
    a_add.add_argument("rule")
    sa.add_parser("list", help="List local automations")
    a_p = sa.add_parser("pause", help="Pause an automation by ID or name")
    a_p.add_argument("target")
    a_r = sa.add_parser("resume", help="Resume an automation by ID or name")
    a_r.add_argument("target")
    a_d = sa.add_parser("delete", help="Delete an automation by ID or name")
    a_d.add_argument("target")
    a_run = sa.add_parser("run", help="Run an automation (Rewind-backed)")
    a_run.add_argument("rule_id")
    a_run.add_argument("--dry-run", action="store_true")
    pa.set_defaults(func=_cmd_auto)
