"""CLI for SiOS Rewind Anything: `sios rewind <subcommand>`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from sios.rewind.engine import RewindEngine
from sios.rewind.retention import compute_disk_budget, prune_snapshots
from sios.rewind.store import RewindStore, detect_filesystem
from sios.rewind.timeline import build_timeline


def _make_engine(args: argparse.Namespace) -> RewindEngine:
    store_dir = Path(args.store_dir) if getattr(args, "store_dir", None) else None
    store = RewindStore(store_dir)
    roots = None
    if getattr(args, "root", None):
        roots = {"home": Path(args.root)}
    return RewindEngine(store=store, roots=roots)


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024  # type: ignore[assignment]
    return f"{n} B"


def cmd_rewind(args: argparse.Namespace) -> int:
    eng = _make_engine(args)
    action = getattr(args, "rewind_action", "status") or "status"
    as_json = bool(getattr(args, "json", False))

    if action == "status":
        snaps = eng.store.load_index()
        sample = next(iter(eng.roots.values()), eng.store.root)
        budget, free, headroom = compute_disk_budget(eng.store.root, eng.policy)
        used = eng.store.store_bytes()
        data = {
            "backend": eng.store.choose_backend(sample),
            "filesystem": detect_filesystem(sample),
            "snapshots": len(snaps),
            "latest": snaps[-1].to_dict() if snaps else None,
            "store_bytes": used,
            "budget_bytes": budget,
            "free_bytes": free,
            "has_headroom": headroom,
            "roots": {k: str(v) for k, v in eng.roots.items()},
            "staged_boot": eng.watchdog.load().to_dict() if eng.watchdog.load() else None,
        }
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            print(f"Rewind backend: {data['backend']} (fs: {data['filesystem']})")
            print(f"Snapshots: {data['snapshots']}  |  Used: {_fmt_bytes(used)} / {_fmt_bytes(budget)} budget")
            if snaps:
                print(f"Latest: {snaps[-1].timestamp} ({snaps[-1].label})")
        return 0

    if action == "snapshot":
        label = " ".join(getattr(args, "when", []) or []).strip() or getattr(args, "label", "") or "Manual snapshot"
        trigger = getattr(args, "trigger", "manual") or "manual"
        meta = eng.snapshot(
            trigger=trigger,
            label=label,
            pinned=bool(getattr(args, "pin", False)),
            auto_prune=bool(getattr(args, "prune", False)),
        )
        if meta is None:
            print("Skipped snapshot: disk free space is below the safety floor.")
            return 1
        if as_json:
            print(json.dumps(meta.to_dict(), indent=2))
        else:
            print(f"Snapshot created: {meta.id} ({meta.file_count} files, {_fmt_bytes(meta.bytes_added)} new, {meta.duration_ms}ms)")
        return 0

    if action == "timeline":
        limit = int(getattr(args, "limit", 30) or 30)
        scope_f = getattr(args, "scope", None)
        events = build_timeline(eng.store, limit=limit, scope_filter=scope_f)
        if as_json:
            print(json.dumps([e.to_dict() for e in events], indent=2))
        else:
            if not events:
                print("Timeline is empty. Create a snapshot with 'sios rewind snapshot'.")
            for ev in events:
                tag = "[SNAP]" if ev.kind == "snapshot" else f"[{ev.category.upper()}]"
                print(f"  {ev.time_local:16s} {tag:10s} {ev.summary}")
        return 0

    if action == "preview":
        when = " ".join(getattr(args, "when", []) or []).strip() or "previous"
        keep_newer = not bool(getattr(args, "discard_newer", False))
        prev = eng.preview(
            when,
            scope=getattr(args, "scope", None),
            scope_target=getattr(args, "target", None),
            keep_newer_files=keep_newer,
        )
        if as_json:
            print(json.dumps(prev.to_dict(), indent=2))
        else:
            print(prev.summary)
            print(f"Target snapshot: {prev.target_snapshot_id} ({prev.target_timestamp}) — {prev.explanation}")
            if prev.files_to_restore:
                print(f"  Restore ({len(prev.files_to_restore)}): {', '.join(prev.files_to_restore[:8])}")
            if prev.files_kept_newer:
                print(f"  Keep newer ({len(prev.files_kept_newer)}): {', '.join(prev.files_kept_newer[:8])}")
            if prev.settings_changed:
                print(f"  Settings ({len(prev.settings_changed)}): {', '.join(prev.settings_changed[:8])}")
        return 0 if prev.target_snapshot_id else 1

    if action == "restore":
        when = " ".join(getattr(args, "when", []) or []).strip() or "previous"
        keep_newer = not bool(getattr(args, "discard_newer", False))
        prev = eng.preview(
            when,
            scope=getattr(args, "scope", None),
            scope_target=getattr(args, "target", None),
            keep_newer_files=keep_newer,
        )
        if not prev.target_snapshot_id:
            print(prev.summary)
            return 1
        yes = bool(getattr(args, "yes", False))

        def _confirm(p: Any) -> bool:
            if yes:
                return True
            print(p.summary)
            try:
                ans = input("Proceed with rewind? [y/N]: ").strip().lower()
            except EOFError:
                return False
            return ans in ("y", "yes", "oui", "да")

        res = eng.execute(prev, confirm=_confirm)
        if as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(res.message)
        return 0 if res.ok else 1

    if action == "undo":
        res = eng.undo_last_rewind()
        if as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(res.message)
        return 0 if res.ok else 1

    if action == "versions":
        fname = " ".join(getattr(args, "when", []) or []).strip()
        if not fname:
            print("Specify a file name or path: sios rewind versions <file>")
            return 1
        vers = eng.file_versions(fname)
        if as_json:
            print(json.dumps(vers, indent=2))
        else:
            if not vers:
                print(f"No historical versions found for '{fname}'.")
            for v in vers:
                print(f"  {v['timestamp']}  {v['snapshot_id']}  {v['rel']} ({_fmt_bytes(v['size'])})")
        return 0

    if action == "prune":
        rep = prune_snapshots(eng.store, policy=eng.policy)
        if as_json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            print(
                f"Pruned {len(rep.deleted_ids)} snapshot(s), freed {_fmt_bytes(rep.bytes_freed)} "
                f"({len(rep.kept_ids)} kept, {_fmt_bytes(rep.store_bytes_after)} used)."
            )
        return 0

    print(f"Unknown rewind action: {action}")
    return 1


def register_rewind_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("rewind", help="Whole-PC time machine: timeline, snapshots, preview, restore, undo")
    p.add_argument(
        "rewind_action",
        nargs="?",
        choices=["status", "snapshot", "timeline", "preview", "restore", "undo", "versions", "prune"],
        default="status",
    )
    p.add_argument("when", nargs="*", help="Natural-language time/event ('yesterday at 3pm', 'before I installed GIMP') or file path")
    p.add_argument("--scope", choices=["whole_system", "home", "folder", "file", "settings", "app", "sios_actions"])
    p.add_argument("--target", help="Folder path, file path, or app name for scoped rewind")
    p.add_argument("--label", help="Snapshot label")
    p.add_argument("--trigger", default="manual", help="Snapshot trigger tag")
    p.add_argument("--pin", action="store_true", help="Pin snapshot so retention does not prune it")
    p.add_argument("--prune", action="store_true", help="Run smart retention after creating snapshot")
    p.add_argument("--discard-newer", action="store_true", help="Do not keep newer personal files (exact restore)")
    p.add_argument("--yes", action="store_true", help="Confirm rewind without interactive prompt")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--store-dir", help="Override rewind store directory")
    p.add_argument("--root", help="Override tracked root directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_rewind)
