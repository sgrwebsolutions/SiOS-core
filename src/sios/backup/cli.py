"""CLI subcommands for SiOS encrypted backups: sios backup ..."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.backup.engine import BackupEngine


def cmd_backup(args: argparse.Namespace) -> int:
    eng = BackupEngine(perf_tier=getattr(args, "tier", "balanced") or "balanced")
    sub = args.backup_cmd
    if sub == "init":
        km, phrase = eng.init_vault()
        print(eng.recovery_card())
        return 0
    if sub == "phrase":
        print(eng.recovery_card())
        return 0
    if sub == "run":
        srcs = [Path(p) for p in (args.sources or [str(Path.home() / "Documents")])]
        target = Path(args.target) if args.target else None
        rep = eng.backup(srcs, target_dir=target, label=args.label or "cli")
        print(json.dumps(rep.to_dict(), indent=2) if args.json else rep.message)
        return 0 if rep.ok else 1
    if sub == "restore":
        dest = Path(args.dest)
        target = Path(args.target) if args.target else None
        if args.query:
            rep = eng.restore_by_chat_query(args.query, dest, target_dir=target)
        else:
            rep = eng.restore(dest, snapshot_id=args.snapshot, target_dir=target, file_filter=args.file)
        print(json.dumps(rep.to_dict(), indent=2) if args.json else rep.message)
        return 0 if rep.ok else 1
    if sub == "drill":
        target = Path(args.target) if args.target else None
        rep = eng.run_restore_drill(snapshot_id=args.snapshot, target_dir=target)
        print(json.dumps(rep.to_dict(), indent=2) if args.json else rep.message)
        return 0 if rep.ok else 1
    if sub == "status":
        cfg = eng.load_config()
        snaps = eng.list_snapshots()
        out = {"config": cfg, "snapshots": snaps}
        print(json.dumps(out, indent=2))
        return 0
    if sub == "usb":
        info = eng.register_usb_target(Path(args.mountpoint), label=args.label or "SiOS-USB")
        print(json.dumps(info, indent=2))
        return 0
    return 1


def register_backup_cli(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("backup", help="Encrypted, deduplicated, resumable backups (ADR 0061)")
    p.add_argument("--tier", default="balanced", choices=["weak", "balanced", "strong"])
    p.add_argument("--json", action="store_true")
    bsub = p.add_subparsers(dest="backup_cmd", required=True)
    bsub.add_parser("init", help="Initialize backup vault and print recovery phrase card")
    bsub.add_parser("phrase", help="Print backup recovery phrase card")
    r = bsub.add_parser("run", help="Run an encrypted backup")
    r.add_argument("sources", nargs="*")
    r.add_argument("--target", default="")
    r.add_argument("--label", default="cli")
    rs = bsub.add_parser("restore", help="Restore files from a backup")
    rs.add_argument("--dest", required=True)
    rs.add_argument("--target", default="")
    rs.add_argument("--snapshot", default=None)
    rs.add_argument("--file", default=None)
    rs.add_argument("--query", default="")
    dr = bsub.add_parser("drill", help="Run a restore verification drill")
    dr.add_argument("--target", default="")
    dr.add_argument("--snapshot", default=None)
    bsub.add_parser("status", help="Show backup status and snapshots")
    u = bsub.add_parser("usb", help="Register a chosen USB drive for automatic backup")
    u.add_argument("mountpoint")
    u.add_argument("--label", default="SiOS-USB")
    p.set_defaults(func=cmd_backup)
