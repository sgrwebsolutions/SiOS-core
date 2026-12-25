"""CLI for Pick Up Where I Left Off: `sios resume list|show|restore|forget|pause|snapshot`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.resume.store import SessionStore


def cmd_resume(args: argparse.Namespace) -> int:
    base = Path(args.resume_dir) if getattr(args, "resume_dir", None) else None
    store = SessionStore(base)
    action = getattr(args, "resume_action", "list") or "list"
    as_json = bool(getattr(args, "json", False))

    if action == "list":
        q = getattr(args, "query", None) or ""
        items = store.find_sessions(q) if q else list(reversed(store.load_all()))
        if as_json:
            print(json.dumps({"unclean_shutdown": store.detect_unclean_shutdown(), "sessions": [s.to_dict() for s in items]}, indent=2))
        else:
            if not items:
                print("No saved sessions yet.")
            for s in items:
                tag = " [CRASH RECOVERY]" if s.crash_recovery else ""
                print(f"{s.session_id}  {s.timestamp}  {s.topic}{tag} — {s.summary_prompt}")
        return 0

    if action == "show":
        sid = getattr(args, "target", None)
        snap = store.get(sid) if sid else store.latest()
        if snap is None:
            print(json.dumps({"error": "No matching session"}) if as_json else "No matching session.")
            return 1
        print(json.dumps(snap.to_dict(), indent=2) if as_json else f"{snap.session_id} ({snap.topic}): {snap.summary_prompt}")
        return 0

    if action == "restore":
        target = getattr(args, "target", None)
        snap = None
        if target:
            snap = store.get(target) or (store.find_sessions(target)[0] if store.find_sessions(target) else None)
        else:
            snap = store.latest()
        if snap is None:
            print(json.dumps({"ok": False, "error": "No matching session"}) if as_json else "No matching session.")
            return 1
        subset = [x.strip() for x in args.subset.split(",") if x.strip()] if getattr(args, "subset", None) else None
        rep = store.restore_session(
            snap, subset=subset, confirm_heavy=bool(getattr(args, "allow_heavy", False)),
            dry_run=not bool(getattr(args, "launch", False)), rewind_files=bool(getattr(args, "rewind_files", False)),
        )
        print(json.dumps(rep.to_dict(), indent=2) if as_json else rep.message)
        return 0 if rep.ok else 1

    if action == "forget":
        target = getattr(args, "target", None)
        removed = store.forget(target)
        msg = f"Forgot {removed} session(s)."
        print(json.dumps({"removed": removed, "message": msg}) if as_json else msg)
        return 0

    if action == "pause":
        st = store.settings()
        val = (getattr(args, "target", None) or "on").lower()
        st.paused = val not in ("off", "resume", "false", "0")
        store.save_settings(st)
        msg = "Session recording is PAUSED." if st.paused else "Session recording is RESUMED."
        print(json.dumps({"paused": st.paused, "message": msg}) if as_json else msg)
        return 0

    if action == "snapshot":
        snap = store.record_snapshot(collect_live=True)
        if snap is None:
            print(json.dumps({"recorded": False, "reason": "paused_or_disabled"}) if as_json else "Session recording is paused or disabled.")
            return 0
        print(json.dumps(snap.to_dict(), indent=2) if as_json else f"Recorded {snap.session_id}: {snap.summary_prompt}")
        return 0

    return 1


def register_resume_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("resume", help="Pick up where you left off (privacy-first session recorder & restorer)")
    p.add_argument("resume_action", nargs="?", choices=["list", "show", "restore", "forget", "pause", "snapshot"], default="list")
    p.add_argument("target", nargs="?", help="Session id, topic query, or on/off for pause")
    p.add_argument("--query", help="Filter sessions by day/time or topic")
    p.add_argument("--subset", help="Comma-separated subset: documents,tabs,terminals,windows,wine,goals")
    p.add_argument("--allow-heavy", action="store_true", help="Also reopen heavy apps (Wine/games/LibreOffice) on weak PCs")
    p.add_argument("--launch", action="store_true", help="Actually launch apps instead of dry-run summary")
    p.add_argument("--rewind-files", action="store_true", help="Also link Rewind to restore files to that session's time")
    p.add_argument("--resume-dir", help="Override resume state directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_resume)
