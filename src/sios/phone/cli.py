"""CLI subcommands for SiOS Phone Companion: sios phone ..."""

from __future__ import annotations

import argparse
import json
import time

from sios.phone.pairing import ApprovalQueue, PhonePairingManager
from sios.phone.server import PhoneCompanionServer


def cmd_phone(args: argparse.Namespace) -> int:
    sub = args.phone_cmd
    mgr = PhonePairingManager()
    if sub == "devices":
        print(json.dumps(mgr.list_devices(), indent=2))
        return 0
    if sub == "revoke":
        ok = mgr.revoke_device(args.device_id)
        print("Revoked." if ok else "Device not found.")
        return 0 if ok else 1
    if sub == "pair":
        ch = mgr.create_pairing_challenge(args.url, relay_url=args.relay or "")
        print(json.dumps({"pair_url": ch["pair_url"], "nonce": ch["nonce"]}, indent=2))
        return 0
    if sub == "approvals":
        q = ApprovalQueue()
        print(json.dumps(q.list_items(), indent=2))
        return 0
    if sub == "serve":
        srv = PhoneCompanionServer(host=args.host, port=args.port)
        url = srv.start()
        if args.relay:
            srv.attach_relay(args.relay, __import__("os").environ.get("SIOS_RELAY_TOKEN", ""))
        ch = srv.pairing.create_pairing_challenge(url, relay_url=args.relay or "")
        print(json.dumps({"url": url, "pair_url": ch["pair_url"]}, indent=2), flush=True)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            srv.stop()
        return 0
    return 1


def register_phone_cli(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("phone", help="SiOS Phone Companion PWA (ADR 0061)")
    psub = p.add_subparsers(dest="phone_cmd", required=True)
    psub.add_parser("devices", help="List paired phones")
    rv = psub.add_parser("revoke", help="Revoke a paired phone")
    rv.add_argument("device_id")
    pr = psub.add_parser("pair", help="Generate a single-use QR pairing challenge")
    pr.add_argument("--url", default="http://127.0.0.1:8787")
    pr.add_argument("--relay", default="")
    psub.add_parser("approvals", help="List pending/decided phone approvals")
    sv = psub.add_parser("serve", help="Run the Phone Companion PWA server")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8787)
    sv.add_argument("--relay", default="")
    p.set_defaults(func=cmd_phone)
