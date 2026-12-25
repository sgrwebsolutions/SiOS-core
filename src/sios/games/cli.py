"""CLI commands for SiOS Games End-to-End Flow (ADR 0043)."""

from __future__ import annotations

import argparse
import json

from sios.games.pipeline import GameManager


def _cmd_games(args: argparse.Namespace) -> int:
    mgr = GameManager(lang=getattr(args, "lang", "en"))
    sub = args.games_cmd
    if sub == "library":
        print(json.dumps([e.to_dict() for e in mgr.library.values()], indent=2))
        return 0
    if sub in ("prepare", "play"):
        res = mgr.prepare_game(" ".join(args.query))
        print(res.reply)
        return 0 if res.ok else 1
    if sub == "uninstall":
        ok, msg, _ = mgr.uninstall_game(" ".join(args.query))
        print(msg)
        return 0 if ok else 1
    return 2


def add_games_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser("games", help="Games end-to-end: prepare, play, library, uninstall")
    p.add_argument("--lang", default="en", choices=("en", "fr", "ru"))
    gsub = p.add_subparsers(dest="games_cmd", required=True)
    gsub.add_parser("library", help="List installed SiOS game library cards")
    p_pr = gsub.add_parser("prepare", help="Prepare & install a game end-to-end")
    p_pr.add_argument("query", nargs="+")
    p_pl = gsub.add_parser("play", help="Launch or prepare a game")
    p_pl.add_argument("query", nargs="+")
    p_un = gsub.add_parser("uninstall", help="Uninstall a game (and unused store client)")
    p_un.add_argument("query", nargs="+")
    p.set_defaults(func=_cmd_games)
