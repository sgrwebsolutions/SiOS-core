"""CLI subcommands for Safe Signed Updates & Offline Release Key Tooling (ADR 0040-0042).

- sios release keygen --out <file> [--label <name>]
- sios release sign --meta <in.json> --key <key.json> [--key <key2.json> ...] --out <out.json>
- sios release rotate --old-root <root.json> --old-key <k> --new-key <k> --out <new_root.json>
- sios updates status
- sios updates prove <unit_id_or_name>
- sios updates mode <local|connected>
- sios updates pin <name>
- sios updates refuse <unit_id>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.paths import ensure_home
from sios.updates.engine import UpdateEngine
from sios.updates.tuf import (
    generate_maintainer_key,
    load_keypair,
    rotate_root_metadata,
    save_keypair,
    sign_metadata,
)


def _cmd_release(args: argparse.Namespace) -> int:
    sub = args.release_cmd
    if sub == "keygen":
        signer, pub = generate_maintainer_key(label=args.label)
        out = Path(args.out)
        save_keypair(signer, out, label=args.label)
        print(json.dumps({"saved": str(out), "public": pub}, indent=2))
        return 0

    if sub == "sign":
        body = json.loads(Path(args.meta).read_text(encoding="utf-8"))
        if "signed" in body and isinstance(body["signed"], dict):
            body = body["signed"]
        signers = [load_keypair(Path(k)) for k in args.key]
        signed = sign_metadata(body, signers)
        out = Path(args.out or args.meta)
        out.write_text(json.dumps(signed, indent=2) + "\n", encoding="utf-8")
        print(f"Signed {out} with {len(signed['signatures'])} key(s).")
        return 0

    if sub == "rotate":
        old_root = json.loads(Path(args.old_root).read_text(encoding="utf-8"))
        old_signed = old_root["signed"] if "signed" in old_root else old_root
        old_signers = [load_keypair(Path(k)) for k in args.old_key]
        new_signers = [load_keypair(Path(k)) for k in args.new_key]
        new_keys = {
            s.node_id: {"keyid": s.node_id, "public": s.public, "alg": s.alg, "label": "rotated"}
            for s in new_signers
        }
        k_thr = max(1, min(len(new_signers), int(args.threshold or 1)))
        new_roles = {
            role: {"keyids": list(new_keys.keys()), "threshold": k_thr}
            for role in ("root", "targets", "snapshot", "timestamp")
        }
        rotated = rotate_root_metadata(
            old_signed,
            new_keys=new_keys,
            new_roles=new_roles,
            old_signers=old_signers,
            new_signers=new_signers,
        )
        out = Path(args.out)
        out.write_text(json.dumps(rotated, indent=2) + "\n", encoding="utf-8")
        print(f"Rotated root to v{rotated['signed']['version']} -> {out}")
        return 0

    return 2


def _cmd_updates(args: argparse.Namespace) -> int:
    eng = UpdateEngine(apply_root=ensure_home() / "applied_updates")
    sub = args.updates_cmd
    if sub == "status":
        print(json.dumps({
            "mode": eng.prefs.mode,
            "governance_mode": eng.governance.mode,
            "ask_first": eng.prefs.ask_first,
            "contribute_opt_in": eng.prefs.contribute_opt_in,
            "pinned": eng.prefs.pinned_names,
            "refused": eng.prefs.refused_ids,
            "verified_proofs": len(eng.proofs),
        }, indent=2))
        return 0
    if sub == "prove":
        ok, text, _rec = eng.prove_unit(args.unit)
        print(text)
        return 0 if ok else 1
    if sub == "mode":
        eng.set_mode(args.value)
        print(f"Update mode set to {args.value}.")
        return 0
    if sub == "pin":
        eng.pin_name(args.name)
        print(f"Pinned update '{args.name}'.")
        return 0
    if sub == "refuse":
        eng.refuse_unit(args.unit_id)
        print(f"Refused update unit '{args.unit_id}'.")
        return 0
    return 2


def add_updates_parsers(subparsers: argparse._SubParsersAction) -> None:
    p_rel = subparsers.add_parser("release", help="Offline release root key tooling (keygen/sign/rotate)")
    rsub = p_rel.add_subparsers(dest="release_cmd", required=True)
    p_kg = rsub.add_parser("keygen", help="Generate an offline Ed25519 maintainer keypair")
    p_kg.add_argument("--out", required=True, help="Output key JSON path (never commit!)")
    p_kg.add_argument("--label", default="maintainer")
    p_cer = rsub.add_parser("ceremony", help="Rehearse the launch key ceremony (--dry-run)")
    p_cer.add_argument("--dry-run", action="store_true", help="Rehearse with ephemeral test keys")
    p_cer.add_argument("--out", default="", help="Output directory for rehearsal artifacts")
    p_cer.add_argument("--k", type=int, default=2, help="Threshold k")
    p_cer.add_argument("--n", type=int, default=3, help="Total root keys n")
    p_cer.add_argument("--json", action="store_true")
    from sios.trust.cli import _cmd_release_ceremony
    p_cer.set_defaults(func=_cmd_release_ceremony)
    p_sn = rsub.add_parser("sign", help="Sign TUF metadata with one or more maintainer keys")
    p_sn.add_argument("--meta", required=True)
    p_sn.add_argument("--key", action="append", required=True)
    p_sn.add_argument("--out")
    p_rt = rsub.add_parser("rotate", help="Rotate TUF root metadata with old + new keys")
    p_rt.add_argument("--old-root", required=True)
    p_rt.add_argument("--old-key", action="append", required=True)
    p_rt.add_argument("--new-key", action="append", required=True)
    p_rt.add_argument("--threshold", type=int, default=1)
    p_rt.add_argument("--out", required=True)
    p_rel.set_defaults(func=_cmd_release)

    p_upd = subparsers.add_parser("updates", help="Safe signed updates & Ants chain proofs")
    usub = p_upd.add_subparsers(dest="updates_cmd", required=True)
    usub.add_parser("status", help="Show update mode, governance stage, and proof count")
    p_pr = usub.add_parser("prove", help="Show cryptographic & sandbox proof for an update unit")
    p_pr.add_argument("unit", help="Unit ID (or prefix) or unit name")
    p_md = usub.add_parser("mode", help="Switch between local and connected update mode")
    p_md.add_argument("value", choices=("local", "connected"))
    p_pn = usub.add_parser("pin", help="Pin an update name so it is not replaced")
    p_pn.add_argument("name")
    p_rf = usub.add_parser("refuse", help="Refuse a specific update unit ID")
    p_rf.add_argument("unit_id")
    p_upd.set_defaults(func=_cmd_updates)
