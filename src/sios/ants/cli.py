"""CLI subcommands for Ants: sios ants ... (legacy alias: sios hive)"""

from __future__ import annotations

import argparse
import json

from sios.ants import bulletin, consent, impact, node, privacy, settings, transport


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "ants",
        aliases=["hive"],
        help="Opt-in Ants network: share and verify improvements with other SiOS PCs (alias: hive)",
    )
    hs = p.add_subparsers(dest="hive_command")

    hs.add_parser("status", help="Show Ants level, signing method, mirrors, and log integrity")

    lv = hs.add_parser("level", help="Show or change Ants level: full, receive, or off")
    lv.add_argument("value", nargs="?", choices=["full", "receive", "off"], help="New Ants participation level")

    intro = hs.add_parser("intro", help="Show the Ants explanation and consent screen")
    intro.add_argument("--non-interactive", action="store_true", help="Print the screen without prompting")
    intro.add_argument("--json", action="store_true", help="Print the structured consent model as JSON")

    sh = hs.add_parser("shared", help="'What I shared': list every packet this computer published")
    sh.add_argument("--raw", action="store_true", help="Include the raw JSON of each published packet")

    au = hs.add_parser("audit", help="Re-scan everything this computer published for personal data and unlogged leaks")
    au.add_argument("--json", action="store_true")

    im = hs.add_parser("impact", help="Show your impact, honey points, rank, and Genesis Bee badge")
    im.add_argument("--json", action="store_true")

    # v0 compatibility aliases
    j = hs.add_parser("join", help="Join Ants as a Full ant (alias for: sios ants level full)")
    j.add_argument("--yes", action="store_true", help="Confirm opting in to the Hive")

    lv_old = hs.add_parser("leave", help="Turn off Ants (alias for: sios ants level off)")
    lv_old.add_argument("--delete-contributions", action="store_true", help="Also ask the Hive to delete your contributions")

    hs.add_parser("preview", help="Show the exact packet that would be shared")
    hs.add_parser("share", help="Share the last kept improvement with Ants")
    hs.add_parser("pull", help="Pull from mirrors, verify new packets (if full), and apply sealed improvements")

    v = hs.add_parser("verify", help="Re-test improvements from Ants locally")
    v.add_argument("packet", nargs="?", help="Optional packet id prefix")
    v.add_argument("--now", action="store_true", help="Run now, without waiting for a comfortable moment")
    v.add_argument("--force", action="store_true", help="Re-verify even if already verified (appeal)")

    lg = hs.add_parser("log", help="Show the shared log and this machine's sharing log")
    lg.add_argument("--limit", type=int, default=30)

    hs.add_parser("delete", help="Ask Ants to withdraw your contributions (GDPR)")

    hs.add_parser("board", help="Read the Ants bulletin board")
    post = hs.add_parser("post", help="Post a structured note on the bulletin board")
    post.add_argument("kind", choices=["question", "answer", "note"])
    post.add_argument("topic")
    post.add_argument("summary")
    post.add_argument("--packet", action="append", default=[], help="Referenced packet id")

    mr = hs.add_parser("mirrors", help="Manage and sync git/HTTPS Ants mirrors")
    mr.add_argument("action", nargs="?", choices=["list", "add", "remove", "sync"], default="list")
    mr.add_argument("url", nargs="?", help="Mirror URL or path (for add/remove)")

    rl = hs.add_parser("relay", help="Run the minimal stdlib HTTP Hive relay/mirror")
    rl.add_argument("--host", default="127.0.0.1")
    rl.add_argument("--port", type=int, default=8765)
    rl.add_argument("--log", dest="log_path", default="", help="Log directory to serve")

    sim = hs.add_parser("simulate", help="Run the local multi-mirror swarm simulation")
    sim.add_argument("--nodes", type=int, default=6)
    sim.add_argument("--keep", action="store_true", help="Keep the temporary simulation folder")

    led = hs.add_parser("ledger", help="'What left my PC': inspect & verify the hash-chained outgoing P2P ledger")
    led.add_argument("--raw", action="store_true", help="Include raw JSON wire payloads")
    led.add_argument("--verify", action="store_true", help="Verify hash chain, open schema, byte hashes, and zero PII")
    led.add_argument("--limit", type=int, default=30)

    hs.add_parser("proof", help="Show the verifiable Ants Privacy Proof (open schema, ledger, how to verify)")
    vp = hs.add_parser("verify-privacy", help="Build and verify a signed, self-contained Ants Privacy Proof Bundle")
    vp.add_argument("--out", default="", help="Optional path to write the signed bundle JSON")
    vp.add_argument("--json", action="store_true", help="Print full JSON bundle + verification report")
    vp.add_argument("--lang", default="en", help="Explanation language (en, fr, ru)")
    hs.add_parser("peers", help="List cached P2P peers and configured bootstrap seeds")

    sds = hs.add_parser("seeds", help="Manage community P2P bootstrap seed peers")
    sds.add_argument("action", nargs="?", choices=["list", "add"], default="list")
    sds.add_argument("target", nargs="?", help="Seed host:port (for add)")

    sd = hs.add_parser("seed", help="Run this machine as an opt-in volunteer Ants seed peer (and optional circuit relay)")
    sd.add_argument("--host", default="127.0.0.1", help="Bind IP (use 0.0.0.0 on a public server)")
    sd.add_argument("--port", type=int, default=47770, help="UDP port (default 47770)")
    sd.add_argument("--relay", action="store_true", help="Also volunteer as a zero-knowledge encrypted circuit relay for symmetric-NAT peers")
    sd.add_argument("--max-circuits", type=int, default=64, help="Maximum simultaneous relay circuits (when --relay is set)")
    sd.add_argument("--relay-rate-bps", type=float, default=65536.0, help="Per-peer relay bandwidth cap in bytes/sec")
    sd.add_argument("--label", default="volunteer-seed", help="Human-readable label for --print-entry")
    sd.add_argument("--print-entry", action="store_true", help="Print this node's seed JSON entry and DNS TXT record, then exit")
    sd.add_argument("--duration", type=float, default=0.0, help="Optional run duration in seconds (0 = until Ctrl-C)")

    ss = hs.add_parser("seed-sign", help="Sign or verify a k-of-n community seed list JSON file (maintainer ceremony)")
    ss.add_argument("file", help="Path to seed list JSON file")
    ss.add_argument("--key", default="", help="Path to maintainer Ed25519 key JSON (default: this machine's Ants identity)")
    ss.add_argument("--verify", action="store_true", help="Verify signatures instead of signing")
    ss.add_argument("--trusted", action="append", default=[], help="Trusted maintainer Ed25519 hex pubkey (repeatable, for --verify)")
    ss.add_argument("--threshold", type=int, default=1, help="Required k-of-n valid signatures (for --verify)")

    nt = hs.add_parser("net-test", help="Run a multi-node localhost UDP P2P proof (bootstrap, gossip, privacy ledger)")
    nt.add_argument("--nodes", type=int, default=6)

    sst = hs.add_parser("sync-status", help="Show encrypted P2P Ants Hive delta sync status, chain height & quarantined peers")
    sst.add_argument("--json", action="store_true", help="Output sync status as JSON")

    p.set_defaults(func=cmd_hive)


def cmd_hive(args: argparse.Namespace) -> int:
    cmd = args.hive_command or "status"
    if cmd == "status":
        print(node.status_text())
        return 0
    if cmd == "sync-status":
        from sios.ants.sync import get_ants_live_status

        info = get_ants_live_status()
        if getattr(args, "json", False):
            print(json.dumps(info, indent=2, ensure_ascii=False))
        else:
            print(
                f"Ants Sync: {'ALLOWED' if info['sync_allowed'] else 'OFF/BLOCKED'} "
                f"(mode={info['mode']}, level={info['ants_level']})"
            )
            print(
                f"Chain: height={info['chain_height']}, blocks={info['block_count']}, "
                f"peers={info['known_peers_count']}, quarantined={info['quarantined_peers_count']}"
            )
            cur = info["sync_cursor"]
            print(f"Sync cursor: height={cur['height']}, total_synced={cur['total_blocks_synced']}")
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
        from sios.ants.relay import HiveRelay

        relay = HiveRelay(args.log_path or node.log_dir(), host=args.host, port=args.port)
        print(f"SiOS Ants relay listening on {relay.url} (Ctrl-C to stop)")
        try:
            relay.server.serve_forever()
        except KeyboardInterrupt:
            relay.server.shutdown()
        return 0
    if cmd == "simulate":
        from sios.ants.simulate import run_simulation

        return run_simulation(nodes=args.nodes, keep=args.keep)
    if cmd == "ledger":
        from sios.ants.ledger import PrivacyLedger

        led = PrivacyLedger()
        if getattr(args, "verify", False):
            rep = led.verify_chain()
            print(json.dumps(rep, indent=2, ensure_ascii=False))
            return 0 if rep["ok"] else 1
        print(led.format_human(limit=args.limit, raw=args.raw))
        return 0
    if cmd == "proof":
        from sios.ants.ledger import privacy_proof_report

        print(privacy_proof_report())
        return 0
    if cmd == "peers":
        from sios.ants.seeds import PeerCache, load_configured_seeds

        cached = PeerCache().load()
        seeds = load_configured_seeds()
        print(f"Cached Ants P2P peers ({len(cached)}):")
        for p in cached:
            print(f"  - {p.node_id[:16]}... @ {p.ip}:{p.port} (rtt={p.rtt_ms:.1f}ms)")
        print(f"Configured bootstrap seeds ({len(seeds)}):")
        for sp in seeds:
            print(f"  - {sp.host}:{sp.port} ({sp.label})")
        if not cached and not seeds:
            print("  (none yet — LAN multicast discovery or 'sios ants seeds add host:port' will populate peers)")
        return 0
    if cmd == "seeds":
        from sios.ants.seeds import add_configured_seed, load_configured_seeds

        if args.action == "add":
            if not args.target or ":" not in args.target:
                print("Usage: sios ants seeds add host:port")
                return 1
            h, ps = args.target.rsplit(":", 1)
            add_configured_seed(h.strip(), int(ps))
            print(f"Added Ants seed: {h.strip()}:{int(ps)}")
            return 0
        for sp in load_configured_seeds():
            print(f"  - {sp.host}:{sp.port} ({sp.label})")
        return 0
    if cmd == "seed":
        import asyncio
        from sios.ants.daemon import AntsNode
        from sios.ants.seeds import SeedPeer, format_dns_txt_seed

        signer = settings.identity()
        if getattr(args, "print_entry", False):
            from sios.ants.schema import derive_node_id

            nid = derive_node_id(signer.public)
            sp = SeedPeer(
                host=args.host,
                port=args.port,
                label=args.label,
                node_id=nid,
                relay=bool(args.relay),
            )
            entry = {
                "seed": sp.to_dict(),
                "pubkey": signer.public,
                "dns_txt": format_dns_txt_seed(sp),
            }
            print(json.dumps(entry, indent=2, sort_keys=True, ensure_ascii=False))
            return 0

        async def _run_seed() -> None:
            nd = AntsNode(
                signer=signer,
                host=args.host,
                port=args.port,
                level="full",
                enable_lan_multicast=True,
                enable_relay=bool(args.relay),
                max_relay_circuits=int(args.max_circuits),
                relay_rate_bytes_per_sec=float(args.relay_rate_bps),
            )
            await nd.start()
            role = "seed + zero-knowledge circuit relay" if args.relay else "seed peer"
            print(
                f"SiOS Ants volunteer {role} running on {nd.host}:{nd.port} "
                f"(node_id={nd.node_id[:16]}..., Noise_XX=mandatory, Ctrl-C to stop)"
            )
            try:
                if args.duration and args.duration > 0:
                    await asyncio.sleep(float(args.duration))
                else:
                    while True:
                        await asyncio.sleep(30)
            except asyncio.CancelledError:
                pass
            finally:
                await nd.stop()

        try:
            asyncio.run(_run_seed())
        except KeyboardInterrupt:
            pass
        return 0
    if cmd == "seed-sign":
        from pathlib import Path
        from sios.ants.seeds import sign_seed_list, verify_seed_list
        from sios.ants.signing import load_or_create

        fp = Path(args.file)
        if not fp.is_file():
            print(f"Seed list file not found: {fp}")
            return 1
        doc = json.loads(fp.read_text(encoding="utf-8"))
        if args.verify:
            ok, why = verify_seed_list(doc, list(args.trusted), threshold=int(args.threshold))
            if ok:
                print(f"PASS: seed list verified ({len(doc.get('seeds') or [])} seeds, threshold={args.threshold}).")
                return 0
            print(f"FAIL: {why}")
            return 1
        signer = load_or_create(Path(args.key)) if args.key else settings.identity()
        signed = sign_seed_list(doc, [signer])
        fp.write_text(json.dumps(signed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Signed {fp} with Ed25519 pubkey {signer.public[:16]}... (total signatures: {len(signed['signatures'])})")
        return 0
    if cmd == "net-test":
        import asyncio
        import tempfile
        from pathlib import Path
        from sios.ants.daemon import AntsNode
        from sios.ants.packet import make_packet

        async def _run_net_test() -> int:
            n_total = max(3, int(args.nodes))
            with tempfile.TemporaryDirectory(prefix="sios-ants-net-") as td:
                root = Path(td)
                nodes = [
                    AntsNode(port=0, level="full", data_dir=root / f"n{i}", run_goal_sandbox=False)
                    for i in range(n_total)
                ]
                for nd in nodes:
                    await nd.start()
                seed = nodes[0]
                for nd in nodes[1:]:
                    await nd.bootstrap(seeds=[seed.addr], use_cache=False)
                pkt = make_packet(
                    nodes[1].signer,
                    "model_fit",
                    "mid",
                    {
                        "model_id": "qwen2.5-7b-instruct",
                        "quant": "Q4_K_M",
                        "hw_bucket": "mid-8c-16g-cpu",
                        "hw_class": "mid",
                        "fits": True,
                        "tokens_per_sec": 21.0,
                        "eval_score": 86.0,
                    },
                )
                pub = await nodes[1].publish_packet(pkt)
                await seed.stop()
                for _ in range(2):
                    for nd in nodes[1:]:
                        await nd.sync_once(force=True)
                have_pkt = sum(1 for nd in nodes[1:] if pub["packet_id"] in nd.packets)
                ledger_ok = all(nd.verify_privacy_ledger()["ok"] for nd in nodes[1:])
                total_b = sum(nd.wire_bytes_sent for nd in nodes)
                for nd in nodes[1:]:
                    await nd.stop()
                print(
                    f"Ants P2P net-test ({n_total} nodes, seed stopped mid-run): "
                    f"propagated={have_pkt}/{n_total - 1}, privacy_ledger_exact={ledger_ok}, total_wire_bytes={total_b}"
                )
                return 0 if (have_pkt == n_total - 1 and ledger_ok) else 1

        return asyncio.run(_run_net_test())
    if cmd == "verify-privacy":
        from pathlib import Path
        from sios.ants.verify_privacy import build_privacy_proof_bundle, verify_privacy_proof_bundle

        bundle = build_privacy_proof_bundle(lang=getattr(args, "lang", "en"))
        ok, report = verify_privacy_proof_bundle(bundle)
        out_path = getattr(args, "out", "")
        if out_path:
            Path(out_path).write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        if getattr(args, "json", False):
            print(json.dumps({"bundle": bundle, "verification": report}, indent=2, ensure_ascii=False))
        else:
            print(bundle["payload"]["plain_english_explanation"])
            if out_path:
                print(f"Saved signed bundle: {out_path}")
            print(f"Independent offline verify: {bundle['payload']['offline_verify_command']}")
        return 0 if ok else 1
    print("Unknown ants command.")
    return 2
