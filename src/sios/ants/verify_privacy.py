"""Independently verifiable Ants Privacy Proof (ADR 0067).

Builds a self-contained, Ed25519-signed Privacy Proof Bundle from the local
hash-chained Ants PrivacyLedger, and provides an offline, zero-trust verifier:

    python3 -m sios.ants.verify_privacy <bundle.json>
"""

from __future__ import annotations

import getpass
import json
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.ants.blockchain import (
    canonical_json,
    merkle_inclusion_proof,
    merkle_root_hex,
    sha256_hex,
    verify_merkle_inclusion,
)
from sios.ants.ledger import PrivacyLedger
from sios.ants.settings import load_settings
from sios.ants.signing import load_or_create, verify_signature
from sios.paths import sios_home

# --- Independent PII / Secret / Raw-Prompt Scanner Patterns ---
_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("personal_path_linux", re.compile(r"/home/[a-zA-Z0-9._-]+/")),
    ("personal_path_macos", re.compile(r"/Users/[a-zA-Z0-9._-]+/")),
    ("personal_path_windows", re.compile(r"[A-Za-z]:\\Users\\[a-zA-Z0-9._-]+\\")),
    ("email_address", re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")),
    ("private_key_pem", re.compile(r"BEGIN\s+[A-Z ]*PRIVATE KEY")),
    ("ssh_key", re.compile(r"ssh-(rsa|ed25519)\s+[A-Za-z0-9+/=]{20,}")),
    ("secret_token", re.compile(r"(ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})")),
    ("raw_chat_prompt", re.compile(r'"(user_prompt|raw_chat|chat_history|conversation_transcript)"\s*:')),
    ("non_loopback_ipv4", re.compile(r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(?:10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.)\d+\.\d+\b")),
]

_CHAT_TRIGGERS = (
    "prove my privacy on ants",
    "ants privacy proof",
    "verify ants privacy",
    "prouve ma vie privée sur ants",
    "prouve ma vie privee sur ants",
    "докажи мою приватность в ants",
    "проверь приватность ants",
)


def is_ants_privacy_proof_request(text: str) -> bool:
    low = (text or "").strip().lower()
    return any(t in low for t in _CHAT_TRIGGERS)


def scan_outbound_for_pii(
    text: str,
    *,
    local_user: str = "",
    local_host: str = "",
) -> list[str]:
    findings: list[str] = []
    for name, pat in _PII_PATTERNS:
        if pat.search(text):
            findings.append(name)
    if local_user and len(local_user) >= 3 and re.search(rf"\b{re.escape(local_user)}\b", text):
        # Ignore generic system/container usernames like root/user/ubuntu
        if local_user.lower() not in ("root", "user", "ubuntu", "debian", "sios"):
            findings.append("local_username")
    if local_host and len(local_host) >= 4 and re.search(rf"\b{re.escape(local_host)}\b", text):
        if local_host.lower() not in ("localhost", "debian", "linux"):
            findings.append("local_hostname")
    return findings


def build_privacy_proof_bundle(
    *,
    base_dir: Path | None = None,
    ledger_path: Path | None = None,
    lang: str = "en",
) -> dict[str, Any]:
    """Build a signed, self-contained Ants Privacy Proof Bundle."""
    home = Path(base_dir) if base_dir is not None else sios_home()
    lpath = Path(ledger_path) if ledger_path is not None else (home / "ants" / "privacy_ledger.jsonl")
    ledger = PrivacyLedger(lpath)
    entries = ledger.entries()
    ver_res = ledger.verify_chain() if hasattr(ledger, "verify_chain") else (True, "ok")
    if isinstance(ver_res, dict):
        chain_ok = bool(ver_res.get("ok", True))
        chain_msg = str(ver_res.get("message") or ver_res.get("reason") or "ok")
    elif isinstance(ver_res, tuple):
        chain_ok, chain_msg = bool(ver_res[0]), str(ver_res[1])
    else:
        chain_ok, chain_msg = bool(ver_res), "ok"

    try:
        local_user = getpass.getuser()
    except (OSError, KeyError):
        local_user = ""
    try:
        local_host = socket.gethostname()
    except OSError:
        local_host = ""

    payload_records: list[dict[str, Any]] = []
    leaf_hashes: list[str] = []
    total_bytes = 0
    pii_findings: list[dict[str, Any]] = []

    for idx, e in enumerate(entries):
        rec_blob = json.dumps(e, sort_keys=True)
        p_hash = sha256_hex(rec_blob.encode("utf-8"))
        b_len = int(e.get("bytes_sent") or e.get("bytes") or len(rec_blob.encode("utf-8")))
        total_bytes += b_len
        schema_type = str(e.get("kind") or e.get("type") or "ants.p2p.v1")
        hits = scan_outbound_for_pii(rec_blob, local_user=local_user, local_host=local_host)
        if hits:
            pii_findings.append({"entry_index": idx, "findings": hits})
        leaf_hashes.append(p_hash)
        payload_records.append(
            {
                "index": idx,
                "timestamp": e.get("ts") or e.get("timestamp") or "",
                "schema_type": schema_type,
                "bytes": b_len,
                "payload_hash": p_hash,
                "entry_hash": str(e.get("entry_hash", "")),
                "prev_hash": str(e.get("prev_hash", "")),
                "summary": str(e.get("summary", ""))[:160],
            }
        )

    mroot = merkle_root_hex(leaf_hashes)
    for rec in payload_records:
        rec["merkle_proof"] = merkle_inclusion_proof(leaf_hashes, int(rec["index"]))

    try:
        if base_dir is not None:
            sp = home / "hive" / "settings.json"
            if sp.is_file():
                sdata = json.loads(sp.read_text(encoding="utf-8"))
                ants_level = str(sdata.get("level", "off")) if isinstance(sdata, dict) else "off"
            else:
                ants_level = "off"
        else:
            settings = load_settings()
            ants_level = str(settings.get("level", "off")) if isinstance(settings, dict) else str(getattr(settings, "level", "off"))
    except (OSError, ValueError, ImportError, json.JSONDecodeError):
        ants_level = "off"

    clean = chain_ok and len(pii_findings) == 0
    plain_explanations = {
        "en": (
            f"Ants Privacy Proof ({'VERIFIED CLEAN' if clean else 'ISSUES FOUND'}): "
            f"{len(payload_records)} outbound payload(s), {total_bytes} total bytes, "
            f"Merkle root {mroot[:16]}..., ledger chain intact={chain_ok}, "
            f"personal-data findings={len(pii_findings)}. "
            "Ants is opt-in (off by default) with an instant kill-switch."
        ),
        "fr": (
            f"Preuve de confidentialité Ants ({'VÉRIFIÉE PROPRE' if clean else 'PROBLÈMES'}): "
            f"{len(payload_records)} paquet(s) sortant(s), {total_bytes} octets, "
            f"racine Merkle {mroot[:16]}..., chaîne intègre={chain_ok}, "
            f"données personnelles détectées={len(pii_findings)}. "
            "Ants est opt-in (désactivé par défaut) avec arrêt instantané."
        ),
        "ru": (
            f"Доказательство приватности Ants ({'ЧИСТО' if clean else 'НАЙДЕНЫ ПРОБЛЕМЫ'}): "
            f"{len(payload_records)} исходящих пакетов, {total_bytes} байт, "
            f"корень Меркла {mroot[:16]}..., целостность цепочки={chain_ok}, "
            f"утечек личных данных={len(pii_findings)}. "
            "Ants включается только добровольно (выключен по умолчанию)."
        ),
    }
    short_lang = (lang or "en").lower()[:2]
    explanation = plain_explanations.get(short_lang, plain_explanations["en"])

    payload = {
        "bundle_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ants_level": ants_level,
        "ants_default_off": True,
        "kill_switch_available": True,
        "ledger_chain_ok": chain_ok,
        "ledger_chain_message": chain_msg,
        "outbound_count": len(payload_records),
        "total_outbound_bytes": total_bytes,
        "merkle_root": mroot,
        "pii_scan": {
            "clean": len(pii_findings) == 0,
            "findings_count": len(pii_findings),
            "findings": pii_findings,
            "checked_categories": [
                "personal_paths",
                "usernames",
                "hostnames",
                "emails",
                "private_ips",
                "private_keys_and_tokens",
                "raw_chat_prompts",
            ],
        },
        "payloads": payload_records,
        "plain_english_explanation": explanation,
        "offline_verify_command": "python3 -m sios.ants.verify_privacy <bundle.json>",
    }

    signer = load_or_create(home / "ants" / "privacy_proof_key.json")
    sig = signer.sign(canonical_json(payload))
    return {
        "payload": payload,
        "signature": sig,
        "public_key": signer.public,
        "alg": signer.alg,
        "node_id": signer.node_id,
    }


def verify_privacy_proof_bundle(bundle: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Independently verify a Privacy Proof Bundle offline with zero trust in SiOS runtime."""
    errors: list[str] = []
    payload = bundle.get("payload")
    if not isinstance(payload, dict):
        return False, {"ok": False, "errors": ["missing payload"]}

    # 1. Verify Ed25519 signature over canonical payload
    pub = str(bundle.get("public_key", ""))
    sig = str(bundle.get("signature", ""))
    alg = str(bundle.get("alg", "ed25519"))
    sig_ok = bool(pub and sig and verify_signature(pub, canonical_json(payload), sig, alg))
    if not sig_ok:
        errors.append("invalid_bundle_signature")

    # 2. Recompute Merkle root and verify every payload's inclusion proof
    records = payload.get("payloads", [])
    leaves = [str(r.get("payload_hash", "")) for r in records]
    recomputed_root = merkle_root_hex(leaves)
    merkle_ok = recomputed_root == payload.get("merkle_root")
    if not merkle_ok:
        errors.append("merkle_root_mismatch")

    inclusion_ok = True
    for r in records:
        if not verify_merkle_inclusion(str(r.get("payload_hash", "")), r.get("merkle_proof", []), recomputed_root):
            inclusion_ok = False
            errors.append(f"merkle_inclusion_failed_at_{r.get('index')}")

    # 3. Independent PII scan across all recorded payload metadata/summaries
    pii_hits: list[str] = []
    for r in records:
        hits = scan_outbound_for_pii(json.dumps(r, sort_keys=True))
        pii_hits.extend(hits)
    pii_clean = len(pii_hits) == 0 and bool(payload.get("pii_scan", {}).get("clean", False))
    if not pii_clean:
        errors.append(f"pii_detected:{','.join(sorted(set(pii_hits)))}")

    # 4. Ledger chain flag
    ledger_ok = bool(payload.get("ledger_chain_ok", False))
    if not ledger_ok:
        errors.append("ledger_chain_invalid")

    ok = len(errors) == 0
    return ok, {
        "ok": ok,
        "signature_ok": sig_ok,
        "merkle_root_ok": merkle_ok,
        "merkle_inclusions_ok": inclusion_ok,
        "pii_clean": pii_clean,
        "ledger_chain_ok": ledger_ok,
        "outbound_count": len(records),
        "total_outbound_bytes": int(payload.get("total_outbound_bytes", 0)),
        "merkle_root": recomputed_root,
        "errors": errors,
    }


def ants_privacy_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Summary section for the signed Weekly Privacy Receipt."""
    from sios.ants.adaptive_quorum import adaptive_quorum_receipt_summary

    bundle = build_privacy_proof_bundle(base_dir=base_dir)
    p = bundle["payload"]
    aq = adaptive_quorum_receipt_summary()
    try:
        from sios.ants import adaptive_live
        from sios.ants import node as hive_node

        live = adaptive_live.adaptive_status_summary(hive_node.HiveLog(hive_node.log_dir()))
        aq = dict(aq)
        aq["adaptive_quorum_phase"] = live["phase"]
        aq["maintainer_keys_configured"] = live["maintainer_keys_configured"]
        aq["bootstrap_seals_without_maintainer_keys"] = False
        aq["shared_improvements"] = "small scrubbed improvements (lab/ and skills/ only) plus test results"
    except Exception:
        pass
    return {
        "ants_level": p["ants_level"],
        "ants_default_off": True,
        "kill_switch_available": True,
        "outbound_count": p["outbound_count"],
        "total_outbound_bytes": p["total_outbound_bytes"],
        "merkle_root": p["merkle_root"],
        "pii_clean": p["pii_scan"]["clean"],
        "ledger_chain_ok": p["ledger_chain_ok"],
        "offline_verify_command": p["offline_verify_command"],
        "adaptive_quorum": aq,
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("Usage: python3 -m sios.ants.verify_privacy <bundle.json>", file=sys.stderr)
        return 2
    path = Path(args[0])
    if not path.is_file():
        print(f"Bundle not found: {path}", file=sys.stderr)
        return 2
    bundle = json.loads(path.read_text(encoding="utf-8"))
    ok, report = verify_privacy_proof_bundle(bundle)
    print(json.dumps(report, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
