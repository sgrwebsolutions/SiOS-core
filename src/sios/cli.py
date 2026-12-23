"""Command-line interface for SiOS."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from sios import __version__
from sios.agent import build_agent
from sios.config import load_config, run_first_boot
from sios.core.recovery import recover
from sios.demo import run_demo
from sios.hardware import adapt, detect_hardware, dump_profile, format_hardware_report
from sios.improve import read_log, rollback_last, run_improvement_cycle
from sios.installer import (
    CHOICE_DUAL,
    CHOICE_REPLACE,
    QUESTION,
    build_plan,
    execute_plan,
    format_plan,
)
from sios.modes import (
    contribute_improvements,
    mode_status,
    pull_improvements,
    set_contribute,
    set_mode,
    set_mother_remote,
)
from sios.paths import ensure_home


def _print(text: str = "") -> None:
    print(text)


def cmd_hardware(args: argparse.Namespace) -> int:
    profile = detect_hardware()
    adaptive = adapt(profile)
    if args.json:
        _print(dump_profile({"hardware": profile.to_dict(), "adaptive": adaptive.to_dict()}))
    else:
        _print(format_hardware_report(profile, adaptive))
    return 0


def cmd_first_boot(args: argparse.Namespace) -> int:
    cfg = run_first_boot(force=args.force)
    _print("SiOS is ready on this machine.")
    _print(f"Profile: {cfg['adaptive'].get('tier')}")
    _print("You can talk to me with: sios chat")
    return 0


def cmd_chat(args: argparse.Namespace) -> int:
    run_first_boot()
    agent = build_agent(mock=args.mock, auto_confirm=args.yes)
    if args.voice:
        _print("Voice is planned. Using chat for now.")
    messages = list(args.once or [])
    if messages:
        for message in messages:
            turn = agent.handle(message)
            _print(f"SiOS: {turn.reply}")
        return 0
    _print("SiOS is ready. Type a message, or 'quit' to leave.")
    while True:
        try:
            user = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            _print()
            break
        if not user:
            continue
        if user.lower() in {"quit", "exit", "bye"}:
            _print("SiOS: Goodbye.")
            break
        turn = agent.handle(user)
        _print(f"SiOS: {turn.reply}")
    return 0


def cmd_mode(args: argparse.Namespace) -> int:
    if args.value:
        _print(set_mode(args.value))
    else:
        _print(mode_status())
    return 0


def cmd_remote(args: argparse.Namespace) -> int:
    if args.url is None:
        cfg = load_config()
        _print(cfg.get("mother_remote") or "not set")
        return 0
    _print(set_mother_remote(args.url))
    return 0


def cmd_contribute(args: argparse.Namespace) -> int:
    if args.allow:
        _print(set_contribute(True))
    elif args.deny:
        _print(set_contribute(False))
    else:
        result = contribute_improvements()
        _print(result["message"])
    return 0


def cmd_update(_: argparse.Namespace) -> int:
    result = pull_improvements()
    _print(result["message"])
    return 0 if result.get("ok") or "Local mode" in result.get("message", "") else 1


def cmd_improve(args: argparse.Namespace) -> int:
    result = run_improvement_cycle(demo=True)
    _print(result.summary())
    return 0 if result.accepted or args.allow_reject else 1


def cmd_rollback(_: argparse.Namespace) -> int:
    if rollback_last():
        _print("Restored the previous version.")
        return 0
    _print("There is no earlier version to restore.")
    return 1


def cmd_recover(_: argparse.Namespace) -> int:
    _print(recover())
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    entries = read_log(limit=args.limit)
    if not entries:
        _print("No improvement history yet.")
        return 0
    for entry in entries:
        _print(json.dumps(entry, sort_keys=True))
    return 0


def cmd_installer(args: argparse.Namespace) -> int:
    if not args.choice:
        _print(QUESTION)
        _print("  1. Install SiOS alongside your current OS")
        _print("  2. Replace everything with SiOS only")
        _print("Re-run with --choice dual-boot or --choice replace.")
        return 0
    choice = CHOICE_DUAL if args.choice in {"dual-boot", "alongside", "1"} else None
    if args.choice in {"replace", "2"}:
        choice = CHOICE_REPLACE
    if choice is None:
        _print("Choice must be dual-boot or replace.")
        return 2
    plan = build_plan(choice, dry_run=not args.real)
    _print(execute_plan(plan, real=args.real, understand=args.understand))
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    cfg = run_first_boot()
    _print(f"SiOS {__version__}")
    _print(mode_status())
    _print(f"Profile: {(cfg.get('adaptive') or {}).get('tier', 'unknown')}")
    _print(f"LLM backend setting: {cfg.get('llm_backend')}")
    return 0


def cmd_demo(_: argparse.Namespace) -> int:
    return run_demo()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sios",
        description="SiOS — talk to your computer. Technical details stay out of the way.",
    )
    parser.add_argument("--version", action="version", version=f"SiOS {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_hw = sub.add_parser("hardware", help="Show hardware and the adaptive profile")
    p_hw.add_argument("--json", action="store_true")
    p_hw.set_defaults(func=cmd_hardware)

    p_fb = sub.add_parser("first-boot", help="Analyze hardware and write the adaptive config")
    p_fb.add_argument("--force", action="store_true")
    p_fb.set_defaults(func=cmd_first_boot)

    p_chat = sub.add_parser("chat", help="Talk to SiOS")
    p_chat.add_argument("--mock", action="store_true", help="Use the no-model fallback")
    p_chat.add_argument("--yes", action="store_true", help="Auto-confirm risky actions")
    p_chat.add_argument("--once", action="append", help="Send one message and exit (repeatable)")
    p_chat.add_argument("--voice", action="store_true", help="Voice is planned; chat is used")
    p_chat.set_defaults(func=cmd_chat)

    p_mode = sub.add_parser("mode", help="Show or switch local/connected mode")
    p_mode.add_argument("value", nargs="?", choices=["local", "connected"])
    p_mode.set_defaults(func=cmd_mode)

    p_remote = sub.add_parser("remote", help="Show or set the mother repository URL")
    p_remote.add_argument("url", nargs="?")
    p_remote.set_defaults(func=cmd_remote)

    p_contrib = sub.add_parser("contribute", help="Control contributing improvements back")
    p_contrib.add_argument("--allow", action="store_true")
    p_contrib.add_argument("--deny", action="store_true")
    p_contrib.set_defaults(func=cmd_contribute)

    p_up = sub.add_parser("update", help="Look for mother-repo improvements (connected mode)")
    p_up.set_defaults(func=cmd_update)

    p_imp = sub.add_parser("improve", help="Run one safe self-improvement cycle")
    p_imp.add_argument("--allow-reject", action="store_true")
    p_imp.set_defaults(func=cmd_improve)

    p_rb = sub.add_parser("rollback", help="Restore the last snapshot")
    p_rb.set_defaults(func=cmd_rollback)

    p_rec = sub.add_parser("recover", help="Minimal recovery: rollback and confirm chat still loads")
    p_rec.set_defaults(func=cmd_recover)

    p_log = sub.add_parser("log", help="Show the improvement log")
    p_log.add_argument("--limit", type=int, default=20)
    p_log.set_defaults(func=cmd_log)

    p_ins = sub.add_parser("installer", help="Plan a dual-boot or replace install (dry-run by default)")
    p_ins.add_argument("--choice", help="dual-boot or replace")
    p_ins.add_argument("--real", action="store_true", help="Request real mode (still refuses disk writes)")
    p_ins.add_argument(
        "--i-understand-this-will-modify-disks",
        dest="understand",
        action="store_true",
    )
    p_ins.set_defaults(func=cmd_installer)

    p_st = sub.add_parser("status", help="Show a short status summary")
    p_st.set_defaults(func=cmd_status)

    p_demo = sub.add_parser("demo", help="Run the end-to-end skeleton demo")
    p_demo.set_defaults(func=cmd_demo)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    ensure_home()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not getattr(args, "command", None):
        # Default: start chat in the simplest way.
        chat_args = argparse.Namespace(mock=False, yes=False, once=None, voice=False)
        return cmd_chat(chat_args)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
