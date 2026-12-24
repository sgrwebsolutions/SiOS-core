"""CLI subcommands for the Hive: sios hive ..."""

from __future__ import annotations

import argparse
import json

from sios.hive import bulletin, consent, impact, node, privacy, settings, transport


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "ants",
        aliases=["hive"],
        help="Opt-in Ants network: share and verify improvements with other SiOS PCs (alias: hive)",
    )
    hs = p.add_subparsers(dest="hive_command")

    hs.add_parser("status", help="Show Hive level, signing method, mirrors, and log integrity")

    lv = hs.add_parser("level", help="Show or change Hive level: full, receive, or off")
    lv.add_argument("value", nargs="?", choices=["full", "receive", "off"], help="New Hive participation level")

    intro = hs.add_parser("intro", help="Show the Hive explanation and consent screen")
    intro.add_argument("--non-interactive", action="store_true", help="Print the screen without prompting")
    intro.add_argument("--json", action="store_true", help="Print the structured consent model as JSON")

    sh = hs.add_parser("shared", help="'What I shared': list every packet this computer published")
    sh.add_argument("--raw", action="store_true", help="Include the raw JSON of each published packet")

    au = hs.add_parser("audit", help="Re-scan everything this computer published for personal data and unlogged leaks")
    au.add_argument("--json", action="store_true")

    im = hs.add_parser("impact", help="Show your impact, honey points, rank, and Genesis Bee badge")
    im.add_argument("--json", action="store_true")

    # v0 compatibility aliases
    j = hs.add_parser("join", help="Join the Hive as a Full bee (alias for: sios hive level full)")
    j.add_argument("--yes", action="store_true", help="Confirm opting in to the Hive")

    lv_old = hs.add_parser("leave", help="Turn off the Hive (alias for: sios hive level off)")
    lv_old.add_argument("--delete-contributions", action="store_true", help="Also ask the Hive to delete your contributions")

    hs.add_parser("preview", help="Show the exact packet that would be shared")
    hs.add_parser("share", help="Share the last kept improvement with the Hive")
    hs.add_parser("pull", help="Pull from mirrors, verify new packets (if full), and apply sealed improvements")

    v = hs.add_parser("verify", help="Re-test improvements from the Hive locally")
    v.add_argument("packet", nargs="?", help="Optional packet id prefix")
    v.add_argument("--now", action="store_true", help="Run now, without waiting for a comfortable moment")
    v.add_argument("--force", action="store_true", help="Re-verify even if already verified (appeal)")

    lg = hs.add_parser("log", help="Show the shared log and this machine's sharing log")
    lg.add_argument("--limit", type=int, default=30)

    hs.add_parser("delete", help="Ask the Hive to withdraw your contributions (GDPR)")

    hs.add_parser("board", help="Read the Hive bulletin board")
    post = hs.add_parser("post", help="Post a structured note on the bulletin board")
    post.add_argument("kind", choices=["question", "answer", "note"])
    post.add_argument("topic")
    post.add_argument("summary")
    post.add_argument("--packet", action="append", default=[], help="Referenced packet id")

    mr = hs.add_parser("mirrors", help="Manage and sync git/HTTPS Hive mirrors")
    mr.add_argument("action", nargs="?", choices=["list", "add", "remove", "sync"], default="list")
    mr.add_argument("url", nargs="?", help="Mirror URL or path (for add/remove)")

    rl = hs.add_parser("relay", help="Run the minimal stdlib HTTP Hive relay/mirror")
    rl.add_argument("--host", default="127.0.0.1")
    rl.add_argument("--port", type=int, default=8765)
    rl.add_argument("--log", dest="log_path", default="", help="Log directory to serve")

    sim = hs.add_parser("simulate", help="Run the local multi-mirror swarm simulation")
    sim.add_argument("--nodes", type=int, default=6)
    sim.add_argument("--keep", action="store_true", help="Keep the temporary simulation folder")

    p.set_defaults(func=cmd_hive)


def cmd_hive(args: argparse.Namespace) -> int:
    cmd = args.hive_command or "status"
    if cmd == "status":
        print(node.status_text())
        return 0
    if cmd == "level":
        if not args.value:
            print(f"Ants level: {settings.get_level()} (choices: full, receive, off)")
            return 0
        ok, msg = settings.set_level(args.value, confirm=True)
        print(msg)
        return 0 if ok else 1
    if cmd == "intro":
        if args.json:
            print(json.dumps(consent.build_screen().to_dict(), indent=2, ensure_ascii=False))
            return 0
        if args.non_interactive:
            print(consent.render_screen())
            return 0
        consent.run_interactive()
        return 0
    if cmd == "shared":
        print(privacy.format_shared(node.HiveLog(node.log_dir()), raw=args.raw))
        return 0
    if cmd == "audit":
        rep = privacy.audit(node.HiveLog(node.log_dir()))
        if args.json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print(privacy.format_audit(rep))
        return 0 if rep["ok"] else 1
    if cmd == "impact":
        info = impact.my_impact(node.HiveLog(node.log_dir()))
        if args.json:
            print(json.dumps(info, indent=2, ensure_ascii=False))
        else:
            print(impact.format_impact(info))
        return 0
    if cmd == "join":
        ok, message = settings.join(confirm=args.yes)
        print(message)
        return 0 if ok else 1
    if cmd == "leave":
        if args.delete_contributions and settings.can_publish():
            _, message = node.delete_contributions()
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
        print("This is exactly what would be shared (nothing has been sent):")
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
        blocked = node.publish_gate()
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
        results = node.verify(args.packet, force=getattr(args, "force", False), respect_comfort=not getattr(args, "now", False))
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
    if cmd == "mirrors":
        action = args.action or "list"
        mirrors = list(settings.load_settings().get("mirrors") or [])
        if action == "list":
            if not mirrors:
                print("No mirrors configured.")
            else:
                for m in mirrors:
                    print("  " + m)
            return 0
        if action == "add":
            if not args.url:
                print("Provide a mirror URL or path.")
                return 1
            if args.url not in mirrors:
                mirrors.append(args.url)
                settings.update_settings(mirrors=mirrors)
            print(f"Added mirror: {args.url}")
            return 0
        if action == "remove":
            if not args.url:
                print("Provide a mirror URL or path.")
                return 1
            mirrors = [m for m in mirrors if m != args.url]
            settings.update_settings(mirrors=mirrors)
            print(f"Removed mirror: {args.url}")
            return 0
        if action == "sync":
            blocked = node.pull_gate()
            if blocked:
                print(blocked)
                return 1
            s = settings.load_settings()
            ok, msg, _ = transport.sync_mirrors(
                node.open_log(),
                settings.configured_mirrors(),
                known_size=int(s.get("known_size") or 0),
                known_head=str(s.get("known_head") or ""),
            )
            print(msg)
            return 0 if ok else 1
    if cmd == "relay":
        from sios.hive.relay import HiveRelay

        relay = HiveRelay(args.log_path or node.log_dir(), host=args.host, port=args.port)
        print(f"SiOS Ants relay listening on {relay.url} (Ctrl-C to stop)")
        try:
            relay.server.serve_forever()
        except KeyboardInterrupt:
            relay.server.shutdown()
        return 0
    if cmd == "simulate":
        from sios.hive.simulate import run_simulation

        return run_simulation(nodes=args.nodes, keep=args.keep)
    print("Unknown hive command.")
    return 2
