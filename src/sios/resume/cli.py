"""CLI for Pick Up Where I Left Off: Smart Workspaces (ADR 0106) & Session Recorder."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

_LEGACY_ACTIONS = frozenset({"list", "show", "restore", "forget", "pause", "snapshot", "status", "preview"})


def _wants_smart_workspace(args: argparse.Namespace) -> bool:
    if any(
        [
            bool(getattr(args, "save", None)),
            bool(getattr(args, "list_workspaces", False)),
            bool(getattr(args, "undo", False)),
            bool(getattr(args, "note", None)),
            bool(getattr(args, "folder", None)),
        ]
    ):
        return True
    if any(
        [
            getattr(args, "resume_dir", None),
            getattr(args, "query", None),
            getattr(args, "subset", None),
            getattr(args, "allow_heavy", False),
            getattr(args, "launch", False),
            getattr(args, "rewind_files", False),
        ]
    ):
        return False
    action = getattr(args, "resume_action", None)
    if action is None:
        return True
    return str(action) not in _LEGACY_ACTIONS


def _run_smart_workspace_cli(args: argparse.Namespace) -> int:
    from sios.core.smart_resume import (
        list_workspaces,
        resume_workspace,
        save_workspace,
        undo_workspace_switch,
    )

    as_json = bool(getattr(args, "json", False))
    save_name = getattr(args, "save", None)
    if save_name:
        res = save_workspace(
            str(save_name),
            note=str(getattr(args, "note", "") or ""),
            folder=getattr(args, "folder", None),
        )
        print(json.dumps(res, indent=2) if as_json else str(res.get("message") or res.get("error") or ""))
        return 0 if res.get("ok") else 1

    if getattr(args, "undo", False):
        res = undo_workspace_switch()
        print(json.dumps(res, indent=2) if as_json else str(res.get("message") or res.get("error") or ""))
        return 0 if res.get("ok") else 1

    if getattr(args, "list_workspaces", False):
        res = list_workspaces()
        if as_json:
            print(json.dumps(res, indent=2))
            return 0
        items = res.get("workspaces") or []
        if not items:
            print("No saved workspaces yet.")
            return 0
        for item in items:
            star = " *" if item.get("name") == res.get("last_active") else ""
            note = f" — {item['note']}" if item.get("note") else ""
            print(f"{item['name']}{star}: {item.get('highlights', '')}{note}")
        return 0

    target_name = getattr(args, "resume_action", None)
    res = resume_workspace(name=target_name)
    print(json.dumps(res, indent=2) if as_json else str(res.get("message") or res.get("error") or ""))
    return 0 if res.get("ok") else 1


def _wants_continuity_brief(args: argparse.Namespace) -> bool:
    if getattr(args, "resume_action", None) is not None:
        return False
    return not any(
        [
            bool(getattr(args, "save", None)),
            bool(getattr(args, "list_workspaces", False)),
            bool(getattr(args, "undo", False)),
            bool(getattr(args, "note", None)),
            bool(getattr(args, "folder", None)),
            bool(getattr(args, "resume_dir", None)),
            bool(getattr(args, "query", None)),
            bool(getattr(args, "subset", None)),
            bool(getattr(args, "allow_heavy", False)),
            bool(getattr(args, "launch", False)),
            bool(getattr(args, "rewind_files", False)),
        ]
    )


def cmd_resume(args: argparse.Namespace) -> int:
    raw_action = getattr(args, "resume_action", None)
    as_json = bool(getattr(args, "json", False))

    if raw_action == "status" and not getattr(args, "resume_dir", None):
        from sios.core.continuity_engine import get_resume_summary

        out = get_resume_summary(limit=5)
        if as_json:
            print(json.dumps(out, indent=2))
        else:
            print(out.get("plain_english", "Pick up where you left off."))
            ad = out.get("adaptation") or {}
            print(f"Rhythm: {ad.get('phase_label', 'Day 1')} (100% local, zero cloud telemetry)")
        return 0

    if raw_action == "preview" and not getattr(args, "resume_dir", None):
        from sios.core.continuity_engine import preview_resume_item

        out = preview_resume_item(str(getattr(args, "target", "") or ""))
        print(json.dumps(out, indent=2) if as_json else str(out.get("plain_english") or out.get("message") or ""))
        return 0 if out.get("ok") else 1

    if _wants_continuity_brief(args):
        from sios.core.continuity_engine import get_resume_summary
        from sios.core.session_continuity import get_resume_brief, preview_restore

        brief = get_resume_brief()
        preview = preview_restore() if brief.get("has_moment") else None
        continuity = get_resume_summary(limit=3)
        payload = {
            "ok": True,
            "brief": brief,
            "preview": preview,
            "plain_summary": brief.get("plain_summary", ""),
            "continuity": continuity,
            "items": continuity.get("items", []),
            "adaptation": continuity.get("adaptation", {}),
            "plain_english": continuity.get("plain_english", ""),
        }
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(payload["plain_summary"] or payload["plain_english"])
            if preview and preview.get("ok"):
                print(preview.get("plain_summary", ""))
            for it in continuity.get("items") or []:
                print(f"  - [{it['id']}] ({it['kind']}) {it['title']}")
        return 0

    if _wants_smart_workspace(args):
        return _run_smart_workspace_cli(args)

    from sios.resume.store import SessionStore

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
        clear_all = bool(getattr(args, "clear_all", False))
        as_trait = bool(getattr(args, "as_trait", False))
        if not getattr(args, "resume_dir", None) and (
            clear_all
            or as_trait
            or (isinstance(target, str) and (target.startswith("cnt-") or target.startswith("trait:")))
        ):
            from sios.core.continuity_engine import forget_item, forget_trait, reset_continuity

            if clear_all:
                out = reset_continuity(clear_adaptation=True)
            elif as_trait or (isinstance(target, str) and target.startswith("trait:")):
                tkey = target[6:] if isinstance(target, str) and target.startswith("trait:") else str(target or "")
                out = forget_trait(tkey)
            else:
                out = forget_item(str(target or ""))
            print(json.dumps(out, indent=2) if as_json else str(out.get("message") or ""))
            return 0 if out.get("ok") else 1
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
    p = sub.add_parser("resume", help="Pick up where you left off: Smart Workspaces or session recorder")
    p.add_argument("resume_action", nargs="?", default=None, help="Workspace name (e.g. Study, last) or session action (list/show/restore/forget/pause/snapshot)")
    p.add_argument("target", nargs="?", help="Session id, topic query, or on/off for pause")
    p.add_argument("--save", help="Save current live state as a named Smart Workspace")
    p.add_argument("--note", default="", help="Optional plain-English note for --save")
    p.add_argument("--folder", default=None, help="Optional safe user folder for --save")
    p.add_argument("--list", dest="list_workspaces", action="store_true", help="List saved Smart Workspaces")
    p.add_argument("--undo", action="store_true", help="Undo the last Smart Workspace switch")
    p.add_argument("--query", help="Filter sessions by day/time or topic")
    p.add_argument("--subset", help="Comma-separated subset: documents,tabs,terminals,windows,wine,goals")
    p.add_argument("--allow-heavy", action="store_true", help="Also reopen heavy apps (Wine/games/LibreOffice) on weak PCs")
    p.add_argument("--launch", action="store_true", help="Actually launch apps instead of dry-run summary")
    p.add_argument("--rewind-files", action="store_true", help="Also link Rewind to restore files to that session's time")
    p.add_argument("--all", dest="clear_all", action="store_true", help="Forget all local continuity items & 7-day adaptation")
    p.add_argument("--trait", dest="as_trait", action="store_true", help="Forget a learned 7-day rhythm trait key")
    p.add_argument("--resume-dir", help="Override resume state directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_resume)
