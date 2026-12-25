"""CLI for `sios trust verify` and `sios release ceremony --dry-run` (ADR 0053)."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from sios.trust.ceremony import run_key_ceremony_dry_run
from sios.trust.verify import verify_artifact


def _cmd_trust_verify(args: argparse.Namespace) -> int:
    rep = verify_artifact(
        Path(args.target),
        sig_path=Path(args.sig) if args.sig else None,
        pubkey_hex=args.pubkey or None,
        ca_file=Path(args.ca) if args.ca else None,
        minisign_pub=Path(args.minisign_pub) if args.minisign_pub else None,
        provenance_path=Path(args.provenance) if args.provenance else None,
    )
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
    else:
        print(rep.explanation)
        for c in rep.checks:
            print(f"  - {c}")
    return 0 if rep.ok else 1


def _cmd_release_ceremony(args: argparse.Namespace) -> int:
    if not args.dry_run:
        print("Production key ceremony requires offline air-gapped hardware per docs/KEY_CEREMONY.md. Pass --dry-run to rehearse with test keys.")
        return 2
    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="sios-ceremony-dryrun-"))
    rep = run_key_ceremony_dry_run(out, k=args.k, n=args.n)
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
    else:
        print(rep.summary)
        print(f"  Artifacts written to: {rep.out_dir}")
    return 0 if rep.ok else 1


def register_trust_cli(sub: argparse._SubParsersAction) -> None:
    p_trust = sub.add_parser("trust", help="Verify signatures & SLSA provenance in plain words")
    tsub = p_trust.add_subparsers(dest="trust_cmd", required=True)
    pv = tsub.add_parser("verify", help="Verify a file, bundle, image, .exe, or provenance attestation")
    pv.add_argument("target", help="Path to file, bundle, image, .exe, or .provenance.json")
    pv.add_argument("--sig", default="", help="Detached Ed25519 signature path")
    pv.add_argument("--pubkey", default="", help="Trusted Ed25519 public key (hex)")
    pv.add_argument("--ca", default="", help="CA cert PEM for Windows Authenticode verification")
    pv.add_argument("--minisign-pub", default="", help="Minisign public key path")
    pv.add_argument("--provenance", default="", help="SLSA provenance JSON path")
    pv.add_argument("--json", action="store_true")
    pv.set_defaults(func=_cmd_trust_verify)
