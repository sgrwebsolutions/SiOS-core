"""CLI subcommands for 100% local File Intelligence & Everyday Organizer (ADR 0071)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def add_files_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser("files", help="100% local file search, cleanup, deduplication, rename & archive")
    sub = p.add_subparsers(dest="files_cmd")

    ix = sub.add_parser("index", help="Incrementally index a folder locally (SQLite FTS5)")
    ix.add_argument("folder", nargs="?", default=".")

    sr = sub.add_parser("search", help="Natural-language local file search (EN/FR/RU)")
    sr.add_argument("query", nargs="+")
    sr.add_argument("--limit", type=int, default=10)

    cl = sub.add_parser("clean", help="Smart folder cleanup (dry-run by default; --apply creates Rewind checkpoint)")
    cl.add_argument("folder")
    cl.add_argument("--apply", action="store_true")

    dd = sub.add_parser("dedup", help="Find duplicates (dry-run by default; --apply moves to Rewind-backed trash)")
    dd.add_argument("folder")
    dd.add_argument("--apply", action="store_true")

    rn = sub.add_parser("rename", help="Batch rename files by EXIF/mtime date")
    rn.add_argument("folder")
    rn.add_argument("--apply", action="store_true")

    cp = sub.add_parser("compress", help="Safely compress a folder to zip or tar.gz")
    cp.add_argument("folder")
    cp.add_argument("output")
    cp.add_argument("--format", dest="fmt", choices=["zip", "tar.gz"], default="zip")

    p.set_defaults(func=cmd_files)


def cmd_files(args: argparse.Namespace) -> int:
    from sios.files import (
        LocalFileIndex,
        apply_batch_rename_by_date,
        apply_folder_cleanup,
        compress_folder_safe,
        deduplicate_to_trash,
        find_duplicates,
        plan_batch_rename_by_date,
        plan_folder_cleanup,
    )

    cmd = getattr(args, "files_cmd", None)
    if cmd == "index":
        print(json.dumps(LocalFileIndex().index_directory(Path(args.folder)), indent=2))
        return 0
    if cmd == "search":
        q = " ".join(args.query)
        print(json.dumps(LocalFileIndex().search(q, limit=args.limit), indent=2))
        return 0
    if cmd == "clean":
        res = apply_folder_cleanup(args.folder) if args.apply else plan_folder_cleanup(args.folder)
        print(json.dumps(res, indent=2))
        return 0
    if cmd == "dedup":
        res = deduplicate_to_trash(args.folder, confirm=bool(args.apply))
        print(json.dumps(res, indent=2))
        return 0
    if cmd == "rename":
        res = apply_batch_rename_by_date(args.folder) if args.apply else {"dry_run": True, "plan": plan_batch_rename_by_date(args.folder)}
        print(json.dumps(res, indent=2))
        return 0
    if cmd == "compress":
        print(json.dumps(compress_folder_safe(args.folder, args.output, fmt=args.fmt), indent=2))
        return 0
    print("Usage: sios files {index|search|clean|dedup|rename|compress}")
    return 0
