"""'sios hive' command line."""

from __future__ import annotations

import argparse
import json

from sios.hive import bulletin, node, settings


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("hive", help="The Hive: opt-in sharing of tested improvements (off by default)")
    hs = p.add_subparsers(dest="hive_command")

    hs.add_parser("status", help="Show whether this SiOS is in the Hive")
    j = hs.add_parser("join", help="Join the Hive (needs --yes to confirm)")
    j.add_argument("--yes", action="store_true", help="Confirm joining the Hive")
    lv = hs.add_parser("leave", help="Leave the Hive (one switch)")
    lv.add_argument("--delete-contributions", action="store_true", help="Also ask the Hive to delete what you shared")
    hs.add_parser("preview", help="Show exactly what would be shared")
    hs.add_parser("share", help="Share the last kept improvement")
    hs.add_parser("pull", help="Read the Hive log, test new improvements, use sealed ones")
    v = hs.add_parser("verify", help="Re-test improvements from the Hive locally")
    v.add_argument("--now", action="store_true", help="Run now, without waiting for a comfortable moment")
    v.add_argument("packet", nargs="?", help="Packet id (prefix); default: all new ones")
    lg = hs.add_parser("log", help="Show the Hive log and what this computer shared")
    lg.add_argument("--limit", type=int, default=30)
    d = hs.add_parser("delete", help="Ask the Hive to delete your contributions (GDPR)")
    d.set_defaults()
    b = hs.add_parser("board", help="Show the bulletin board (structured small talk)")
    bp = hs.add_parser("post", help="Post a question or answer on the bulletin board")
    bp.add_argument("kind", choices=["question", "answer"])
    bp.add_argument("topic", choices=list(bulletin.TOPICS))
    bp.add_argument("summary")
    bp.add_argument("--packet", action="append", default=[], help="Packet id the post refers to")
    sim = hs.add_parser("simulate", help="Run a local swarm simulation (no network)")
    sim.add_argument("--nodes", type=int, default=7)
    sim.add_argument("--keep", action="store_true", help="Keep the temporary swarm folder")
    p.set_defaults(func=cmd_hive)


def cmd_hive(args: argparse.Namespace) -> int:
    cmd = getattr(args, "hive_command", None) or "status"
    if cmd == "status":
        print(node.status_text())
        return 0
    if cmd == "join":
        ok, message = settings.join(confirm=args.yes)
        print(message)
        return 0 if ok else 1
    if cmd == "leave":
        if args.delete_contributions:
            ok, message = node.delete_contributions()
            print(message)
        print(settings.leave())
        return 0
    if cmd == "delete":
        ok, message = node.delete_contributions()
        print(message)
        return 0 if ok else 1
    if cmd == "preview":
        info = node.preview()
        if "error" in info:
            print(info["error"])
            return 1
        print("This is exactly what would be shared:")
        print(json.dumps(info["packet"], indent=2, sort_keys=True, ensure_ascii=False))
        if info.get("scrubbed"):
            print("Removed before sharing: " + ", ".join(info["scrubbed"]))
        if not info["shareable"]:
            print("This packet would NOT be shared: " + info["problem"])
        return 0
    if cmd == "share":
        ok, message = node.share()
        print(message)
        return 0 if ok else 1
    if cmd == "pull":
        ok, message, _ = node.pull()
        print(message)
        return 0 if ok else 1
    if cmd == "verify":
        blocked = node.gate()
        if blocked:
            print(blocked)
            return 1
        problem = node._check_log(node.open_log())
        if problem:
            print(problem)
            return 1
        if not getattr(args, "now", False):
            from sios.cli import _background_gate, _renice_background

            if not _background_gate("the Hive verification"):
                return 0
            _renice_background()
        results = node.verify(args.packet)
        if not results:
            print("No new improvements to test.")
        for r in results:
            print(f"{r['packet_id'][:12]} ({r['title']}): {r['verdict']} - {r['reason']}")
        return 0
    if cmd == "log":
        print(node.log_text(args.limit))
        return 0
    if cmd == "board":
        posts = bulletin.board()
        if not posts:
            print("The bulletin board is empty.")
        for b in posts:
            refs = ", ".join(f"{r['packet_id'][:12]} ({r['status']})" for r in b["refs"])
            print(f"[{b['kind']}] {b['topic']} by {b['author_id']} ({b['tier']}): {b['summary']}" + (f" -> {refs}" if refs else ""))
        return 0
    if cmd == "post":
        ok, message = bulletin.post(args.kind, args.topic, args.summary, args.packet)
        print(message)
        return 0 if ok else 1
    if cmd == "simulate":
        from sios.hive.simulate import run_simulation

        return run_simulation(nodes=args.nodes, keep=args.keep)
    print("Unknown hive command.")
    return 2
