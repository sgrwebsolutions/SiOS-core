"""CLI for Weekly Privacy Receipt: `sios privacy receipt|verify|export|block|explain|kill-switch|timer`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.privacy.ledger import (
    load_privacy_policy,
    privacy_root,
    read_egress_entries,
    save_privacy_policy,
)
from sios.privacy.receipt import (
    build_weekly_receipt,
    explain_entry,
    export_receipt_html,
    install_weekly_timer,
    verify_receipt,
)


def cmd_privacy(args: argparse.Namespace) -> int:
    base = Path(args.privacy_dir) if getattr(args, "privacy_dir", None) else None
    action = getattr(args, "privacy_action", "receipt") or "receipt"
    as_json = bool(getattr(args, "json", False))

    if action == "receipt":
        rec = build_weekly_receipt(base)
        p = rec["payload"]
        if as_json:
            print(json.dumps(rec, indent=2))
        else:
            print(f"SiOS Weekly Privacy Receipt — Sent: {p['total_bytes_sent']} B ({p['encrypted_pct']}% encrypted) | Blocked: {p['blocked_count']} | Entries: {p['entry_count']}")
            print(f"Merkle root: {p['merkle_root']}")
            kn = p.get("kernel_network") or {}
            if kn.get("summary"):
                print(f"Kernel network: {kn['summary']}")
            for feat, info in sorted((p.get("by_feature") or {}).items()):
                print(f"  - {feat}: {info['events']} event(s), {info['bytes_sent']} B -> {', '.join(info['destinations'])}")
            if p.get("discrepancies"):
                for d in p["discrepancies"]:
                    print(f"  ! ALERT: {d['message']}")
        return 0

    if action == "verify":
        rp = privacy_root(base) / "latest_receipt.json"
        if not rp.is_file():
            build_weekly_receipt(base)
        rec = json.loads(rp.read_text(encoding="utf-8"))
        ok, notes = verify_receipt(rec, base)
        if as_json:
            print(json.dumps({"ok": ok, "notes": notes}, indent=2))
        else:
            for n in notes: print(n)
        return 0 if ok else 1

    if action == "export":
        rec = build_weekly_receipt(base)
        out = Path(getattr(args, "out", None) or (privacy_root(base) / "weekly_receipt.html"))
        if out.suffix.lower() == ".json":
            out.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
        else:
            out.write_text(export_receipt_html(rec), encoding="utf-8")
        msg = f"Exported Weekly Privacy Receipt to {out}"
        print(json.dumps({"path": str(out), "message": msg}) if as_json else msg)
        return 0

    if action == "block":
        pol = load_privacy_policy(base)
        target = getattr(args, "target", None) or ""
        if getattr(args, "source", False) and target:
            if target not in pol.disabled_sources: pol.disabled_sources.append(target)
        elif target:
            if target not in pol.blocked_apps: pol.blocked_apps.append(target)
        save_privacy_policy(pol, base)
        print(json.dumps(pol.to_dict(), indent=2) if as_json else f"Updated privacy block policy: {pol.to_dict()}")
        return 0

    if action == "kill-switch":
        pol = load_privacy_policy(base)
        val = (getattr(args, "target", None) or "on").lower()
        pol.ants_kill_switch = val in ("on", "true", "1", "yes")
        save_privacy_policy(pol, base)
        msg = f"Ants network kill switch is now {'ON (all Ants/P2P outbound blocked)' if pol.ants_kill_switch else 'OFF'}."
        print(json.dumps({"ants_kill_switch": pol.ants_kill_switch, "message": msg}) if as_json else msg)
        return 0

    if action == "explain":
        entries = read_egress_entries(base)
        idx = int(getattr(args, "target", None) or len(entries))
        if not entries or idx < 1 or idx > len(entries):
            print("No matching ledger entry.")
            return 1
        txt = explain_entry(entries[idx - 1])
        print(json.dumps({"seq": idx, "explanation": txt}) if as_json else txt)
        return 0

    if action == "timer":
        svc, tmr = install_weekly_timer()
        msg = f"Installed weekly privacy receipt systemd user timer: {svc}, {tmr}"
        print(json.dumps({"service": str(svc), "timer": str(tmr)}) if as_json else msg)
        return 0

    return 1


def register_privacy_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("privacy", help="Verifiable Weekly Privacy Receipt, egress verifier, and kill switch")
    p.add_argument("privacy_action", nargs="?", choices=["receipt", "verify", "export", "block", "explain", "kill-switch", "timer"], default="receipt")
    p.add_argument("target", nargs="?", help="App/source name, entry seq number, or on/off for kill-switch")
    p.add_argument("--source", action="store_true", help="Disable a sharing source (power, apps_share, resume_handoff, offline_lan, ants)")
    p.add_argument("--out", help="Export file path (.html or .json)")
    p.add_argument("--privacy-dir", help="Override privacy ledger directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_privacy)
