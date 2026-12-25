"""CLI for Week-One Learning: `sios me show|forget|reset|pause|suggest`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.personal.engine import PersonalLearningEngine


def cmd_me(args: argparse.Namespace) -> int:
    base = Path(args.personal_dir) if getattr(args, "personal_dir", None) else None
    eng = PersonalLearningEngine(base)
    action = getattr(args, "me_action", "show") or "show"
    as_json = bool(getattr(args, "json", False))

    if action == "show":
        info = eng.what_do_you_know()
        if as_json:
            print(json.dumps(info, indent=2, ensure_ascii=False))
        else:
            print(f"What SiOS knows about you (100% local-only, paused={info['paused']}):")
            print(f"  Language: {info['preferred_language']}  |  Style: {info['preferred_style']}  |  Defaults: {info['defaults']}")
            print(f"  Routines ({len(info['routines'])}):")
            for r in info["routines"]:
                print(f"    - {r['label']} ({r['time_bucket']}, conf={r['confidence']}, seen={r['count']}x)")
        return 0

    if action == "suggest":
        day = int(getattr(args, "day", 7) or 7)
        hour = int(getattr(args, "hour", 9) or 9)
        sugs = eng.get_suggestions(current_day=day, hour=hour)
        if as_json:
            print(json.dumps({"suggestions": [s.to_dict() for s in sugs]}, indent=2))
        else:
            for s in sugs: print(f"- {s.title}  ({s.why})")
        return 0

    if action == "forget":
        key = getattr(args, "target", None) or ""
        if not key:
            print("Provide a routine key or shortcut to forget.")
            return 1
        if getattr(args, "never", False):
            eng.dont_learn(key)
            msg = f"Forgot '{key}' and added to do-not-learn list."
        else:
            eng.forget(key)
            msg = f"Forgot '{key}'."
        print(json.dumps({"key": key, "message": msg}) if as_json else msg)
        return 0

    if action == "reset":
        eng.reset()
        msg = "Reset your local personal model completely."
        print(json.dumps({"reset": True, "message": msg}) if as_json else msg)
        return 0

    if action == "pause":
        st = eng.settings()
        val = (getattr(args, "target", None) or "on").lower()
        st.paused = val not in ("off", "resume", "false", "0")
        eng.save_settings(st)
        msg = "Personal learning is PAUSED." if st.paused else "Personal learning is RESUMED."
        print(json.dumps({"paused": st.paused, "message": msg}) if as_json else msg)
        return 0

    return 1


def register_me_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("me", help="Week-one personal learning: inspect, forget, pause, or reset what SiOS learned")
    p.add_argument("me_action", nargs="?", choices=["show", "suggest", "forget", "reset", "pause"], default="show")
    p.add_argument("target", nargs="?", help="Routine key to forget, or on/off for pause")
    p.add_argument("--never", action="store_true", help="Also add to do-not-learn list")
    p.add_argument("--day", type=int, default=7)
    p.add_argument("--hour", type=int, default=9)
    p.add_argument("--personal-dir", help="Override personal model directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_me)
