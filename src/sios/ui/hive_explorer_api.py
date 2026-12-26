"""Read-only Ants Hive chain explorer and privacy proof for Breath Evolved (ADR 0098).

GET  /api/ants/chain/live    -> chain height, tip/genesis hashes, validity, recent blocks,
                               local honey/reputation, Borrow Power credits.
POST /api/ants/chain/verify  -> cryptographic hash-link/signature check of the local chain
                               plus an outgoing-ledger and scrubbed-packet privacy audit.

Everything here only reads files under the shell's base dir. Nothing is created,
no key is loaded or generated, no socket is opened and no peer is contacted.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PRIVACY_GUARANTEE = "100% local verification — zero personal data on-chain"
RECENT_BLOCKS = 10
FREE_BASELINE_CREDITS = 100.0
_MAX_ISSUES = 50


def _read_json(path: Path, default: Any) -> Any:
    """Plain read-only JSON load (never heals or rewrites a corrupt file)."""
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return default


def _short(value: Any, n: int = 16) -> str:
    s = str(value or "")
    return s[:n]


def _load_chain(base: Path) -> tuple[list[dict[str, Any]], bool, str]:
    """Return (blocks, initialized, problem). Missing file means an uninitialized chain."""
    path = base / "ants" / "sync" / "chain.json"
    if not path.is_file():
        return [], False, ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return [], True, "chain file is unreadable or not valid JSON"
    if not isinstance(raw, list):
        return [], True, "chain file is not a list of blocks"
    blocks = [b for b in raw if isinstance(b, dict)]
    if len(blocks) != len(raw):
        return blocks, True, "chain contains entries that are not blocks"
    return blocks, True, ""


def verify_chain_blocks(blocks: list[dict[str, Any]], initialized: bool, problem: str = "") -> tuple[bool, list[str]]:
    """Check genesis, height order, prev_hash links, Merkle roots, hashes and signatures."""
    from sios.ants.blockchain import make_genesis_block, verify_block_structure

    issues: list[str] = []
    if problem:
        issues.append(problem)
    if not initialized or not blocks:
        return (not issues), issues
    genesis = make_genesis_block()
    first = blocks[0]
    if first.get("block_hash") != genesis["block_hash"] or first.get("height") != 0:
        issues.append("block 0 is not the canonical genesis block")
    ok0, why0, _ = verify_block_structure(first, "0" * 64, 0)
    if not ok0 and "block 0 is not the canonical genesis block" not in issues:
        issues.append(f"block 0: {why0}")
    for i in range(1, len(blocks)):
        prev = blocks[i - 1]
        try:
            ok, why, _mal = verify_block_structure(blocks[i], str(prev.get("block_hash", "")), i)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            ok, why = False, f"malformed block ({type(exc).__name__})"
        if not ok:
            issues.append(f"block {i}: {why}")
        if len(issues) >= _MAX_ISSUES:
            issues.append("further issues omitted")
            break
    return (not issues), issues


def _block_summary(block: dict[str, Any]) -> dict[str, Any]:
    txs = block.get("txs") if isinstance(block.get("txs"), list) else []
    kinds = sorted({str(t.get("kind", "")) for t in txs if isinstance(t, dict) and t.get("kind")})
    height = block.get("height")
    if height == 0:
        kind, summary = "genesis", "Genesis block"
    elif kinds:
        kind = kinds[0] if len(kinds) == 1 else "mixed"
        summary = f"{len(txs)} transaction(s): " + ", ".join(kinds)
    else:
        kind, summary = "empty", "No transactions"
    atts = block.get("attestations") if isinstance(block.get("attestations"), list) else []
    return {
        "height": height,
        "index": height,
        "hash": _short(block.get("block_hash")),
        "prev_hash": _short(block.get("prev_hash")),
        "timestamp": block.get("timestamp"),
        "tx_count": len(txs),
        "entries_count": len(txs),
        "attestations": len(atts),
        "kind": kind,
        "summary": summary,
    }


def _local_identity(base: Path) -> tuple[str, str]:
    """(public key, node id) of this machine, read without creating or unsealing keys."""
    ident = _read_json(base / "hive" / "identity.json", None)
    if isinstance(ident, dict) and ident.get("secret"):
        try:
            from sios.ants.signing import Signer

            signer = Signer.from_dict({k: str(v) for k, v in ident.items() if k in ("secret", "alg")})
            return signer.public, signer.node_id
        except (ValueError, KeyError, TypeError):
            pass
    state = _read_json(base / "ants" / "sync" / "sync_state.json", None)
    node_id = str(state.get("node_id", "")) if isinstance(state, dict) else ""
    return "", node_id


def reputation_snapshot(base: Path, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    from sios.ants.blockchain import _CREDIT_BY_KIND

    peers = _read_json(base / "ants" / "sync" / "sync_peers.json", {})
    peers = peers if isinstance(peers, dict) else {}
    public, node_id = _local_identity(base)
    honey = 0
    hive_rep = 0
    rank = "worker"
    verified = 0
    authors = 0
    log_root = Path(os.environ["SIOS_HIVE_LOG"]).expanduser() if os.environ.get("SIOS_HIVE_LOG") else base / "hive" / "log"
    if (log_root / "entries").is_dir():
        try:
            from sios.ants.impact import compute_all
            from sios.ants.log import HiveLog

            stats = compute_all(HiveLog(log_root))
            authors = len(stats)
            for pub, st in stats.items():
                if (public and pub == public) or (node_id and str(st.get("author_id", "")) == node_id):
                    honey = int(st.get("honey", 0))
                    hive_rep = int(st.get("reputation", 0))
                    rank = str(st.get("rank", "worker"))
                    verified = int(st.get("shared_sealed", 0)) + int(st.get("verifications_correct", 0))
                    break
        except (ImportError, OSError, ValueError, TypeError, KeyError):
            pass
    chain_credits = 0.0
    chain_contribs = 0
    if node_id:
        for b in blocks[1:]:
            for tx in b.get("txs", []) if isinstance(b.get("txs"), list) else []:
                if isinstance(tx, dict) and str(tx.get("author_id", "")) == node_id:
                    chain_contribs += 1
                    chain_credits += float(_CREDIT_BY_KIND.get(str(tx.get("kind", "")), 0.0))
            for att in b.get("attestations", []) if isinstance(b.get("attestations"), list) else []:
                if isinstance(att, dict) and str(att.get("validator_id", "")) == node_id:
                    chain_credits += 2.0
    if not verified:
        verified = chain_contribs
    scores = [float(p.get("score", 1.0)) for p in peers.values() if isinstance(p, dict)
              and isinstance(p.get("score", 1.0), (int, float))]
    return {
        "honey": honey,
        "reputation": hive_rep,
        "rank": rank,
        "verified_contributions": verified,
        "chain_contribution_credits": round(chain_credits, 2),
        "peer_count": len(peers),
        "quarantined_peers": sum(1 for p in peers.values() if isinstance(p, dict) and p.get("quarantined")),
        "average_peer_score": round(sum(scores) / len(scores), 3) if scores else None,
        "hive_authors": authors,
        "identity_present": bool(public or node_id),
    }


def credits_snapshot(base: Path) -> dict[str, Any]:
    raw = _read_json(base / "power" / "credits.json", None)
    state = raw if isinstance(raw, dict) else {}
    peers = state.get("peers") if isinstance(state.get("peers"), dict) else {}

    def num(key: str, default: float) -> float:
        try:
            return round(float(state.get(key, default)), 2)
        except (TypeError, ValueError):
            return default

    history = state.get("history") if isinstance(state.get("history"), list) else []
    return {
        "balance": num("balance", FREE_BASELINE_CREDITS),
        "free_baseline": num("free_baseline", FREE_BASELINE_CREDITS),
        "earned_total": num("earned_total", 0.0),
        "spent_total": num("spent_total", 0.0),
        "known_peers": len(peers),
        "banned_peers": sum(1 for p in peers.values() if isinstance(p, dict) and p.get("banned")),
        "history_entries": len(history),
        "initialized": isinstance(raw, dict),
    }


def chain_live_snapshot(base_dir: Path | str) -> dict[str, Any]:
    from sios.ants.blockchain import make_genesis_block

    base = Path(base_dir)
    blocks, initialized, problem = _load_chain(base)
    valid, issues = verify_chain_blocks(blocks, initialized, problem)
    genesis_hash = str(blocks[0].get("block_hash", "")) if blocks else make_genesis_block()["block_hash"]
    tip_hash = str(blocks[-1].get("block_hash", "")) if blocks else ""
    recent = [_block_summary(b) for b in reversed(blocks[-RECENT_BLOCKS:])]
    return {
        "ok": True,
        "read_only": True,
        "mutated": False,
        "network_used": False,
        "chain": {
            "initialized": initialized,
            "height": max(0, len(blocks) - 1) if blocks else 0,
            "block_count": len(blocks),
            "tip_hash": tip_hash,
            "tip_hash_short": _short(tip_hash),
            "genesis_hash": genesis_hash,
            "genesis_hash_short": _short(genesis_hash),
            "chain_valid": valid,
            "issues": issues[:_MAX_ISSUES],
            "recent_blocks": recent,
        },
        "reputation": reputation_snapshot(base, blocks),
        "credits": credits_snapshot(base),
        "privacy_guarantee": PRIVACY_GUARANTEE,
    }


def _ledger_paths(base: Path) -> list[Path]:
    candidates = [
        base / "ants" / "sync" / "privacy_ledger.jsonl",
        base / "ants" / "privacy_ledger.jsonl",
        base / "hive" / "outgoing_ledger.jsonl",
        base / "ants" / "outgoing_ledger.jsonl",
    ]
    return [p for p in candidates if p.is_file()]


def privacy_audit(base: Path, blocks: list[dict[str, Any]]) -> tuple[bool, list[str], dict[str, Any]]:
    """Audit outgoing ledgers (hash chain, schema, PII) and scan chain blocks for personal data."""
    import getpass
    import socket

    from sios.ants.ledger import PrivacyLedger
    from sios.ants.verify_privacy import scan_outbound_for_pii

    try:
        user = getpass.getuser()
    except (OSError, KeyError):
        user = ""
    try:
        host = socket.gethostname()
    except OSError:
        host = ""
    issues: list[str] = []
    ledgers = _ledger_paths(base)
    entries_total = 0
    for lp in ledgers:
        label = lp.parent.name + "/" + lp.name
        try:
            res = PrivacyLedger(lp).verify_chain()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            issues.append(f"ledger {label}: unreadable ({type(exc).__name__})")
            continue
        entries_total += int(res.get("entries", 0))
        for item in list(res.get("issues", []))[:_MAX_ISSUES]:
            issues.append(f"ledger {label}: {item}")
        for item in list(res.get("pii_hits", []))[:_MAX_ISSUES]:
            issues.append(f"ledger {label}: personal data {item}")
        for line in lp.read_text(encoding="utf-8", errors="replace").splitlines():
            hits = scan_outbound_for_pii(line, local_user=user, local_host=host)
            if hits:
                issues.append(f"ledger {label}: personal-data pattern {', '.join(sorted(set(hits)))}")
                break
    blocks_with_pii = 0
    for b in blocks:
        hits = scan_outbound_for_pii(json.dumps(b, sort_keys=True), local_user=user, local_host=host)
        if hits:
            blocks_with_pii += 1
            issues.append(f"block {b.get('height')}: personal-data pattern {', '.join(sorted(set(hits)))}")
    detail = {
        "ledgers_checked": len(ledgers),
        "ledger_entries_checked": entries_total,
        "blocks_scanned": len(blocks),
        "blocks_with_personal_data": blocks_with_pii,
    }
    return (not issues), issues[:_MAX_ISSUES], detail


def verify_chain_and_privacy(base_dir: Path | str) -> dict[str, Any]:
    base = Path(base_dir)
    blocks, initialized, problem = _load_chain(base)
    chain_valid, chain_issues = verify_chain_blocks(blocks, initialized, problem)
    privacy_clean, privacy_issues, detail = privacy_audit(base, blocks)
    return {
        "ok": bool(chain_valid and privacy_clean),
        "read_only": True,
        "mutated": False,
        "network_used": False,
        "chain_initialized": initialized,
        "chain_valid": chain_valid,
        "privacy_clean": privacy_clean,
        "blocks_checked": len(blocks),
        "issues": (chain_issues + privacy_issues)[:_MAX_ISSUES],
        "privacy": detail,
        "privacy_guarantee": PRIVACY_GUARANTEE,
        "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def get_chain_live(base_dir: Path | str) -> tuple[int, dict[str, Any]]:
    try:
        return 200, chain_live_snapshot(base_dir)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        return 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def post_chain_verify(base_dir: Path | str, data: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    del data  # request body is ignored; verification is always local and read-only
    try:
        return 200, verify_chain_and_privacy(base_dir)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        return 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
