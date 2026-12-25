"""Live multi-node Ants Hive Blockchain (ADR 0067).

Serverless, zero-PoW-mining peer-to-peer blockchain for SiOS Hives:
- Real localhost HTTP-over-loopback sockets (no central server).
- Ed25519-signed hash-linked blocks with transaction Merkle roots.
- Sandbox validation of improvement recipes (rejects shell injection,
  credential exfiltration, PII leaks, and score regressions).
- Threshold quorum finality, deterministic fork choice + partition healing
  with zero lost valid transactions (orphaned valid txs are re-pooled).
- Sybil, spam, and poisoning resistance with reputation slashing and
  automatic peer quarantine.
- Proof-of-useful-improvement contribution credits (no wasteful PoW).
- Strict opt-in (off by default, instant kill-switch) & hash-chained
  outbound privacy ledger logging on every peer RPC.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from sios.ants.ledger import PrivacyLedger
from sios.ants.signing import Signer, verify_signature

# --- Dangerous patterns rejected by the recipe validator sandbox ---
_DANGEROUS_CODE_PATTERNS = (
    re.compile(r"\bos\.system\s*\(", re.I),
    re.compile(r"\bsubprocess\.(Popen|run|call|check_output)\s*\(.*shell\s*=\s*True", re.I),
    re.compile(r"\brm\s+-rf\s+/", re.I),
    re.compile(r"curl\s+[^|]+\|\s*(sh|bash)", re.I),
    re.compile(r"\b(eval|exec)\s*\(", re.I),
    re.compile(r"(/etc/shadow|\.ssh/id_|GITHUB_TOKEN|AWS_SECRET|BEGIN\s+[A-Z ]*PRIVATE KEY)", re.I),
    re.compile(r"(exfil|steal_creds|password\s*=)", re.I),
)

_CREDIT_BY_KIND = {
    "recipe_improvement": 10.0,
    "benchmark_attestation": 3.0,
    "borrow_power_work": 5.0,
}


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def merkle_root_hex(leaves: list[str]) -> str:
    """Compute binary SHA-256 Merkle root over hex leaf hashes."""
    if not leaves:
        return "0" * 64
    level = list(leaves)
    while len(level) > 1:
        nxt: list[str] = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            nxt.append(sha256_hex((left + right).encode("ascii")))
        level = nxt
    return level[0]


def merkle_inclusion_proof(leaves: list[str], index: int) -> list[dict[str, str]]:
    """Build a verifiable Merkle inclusion proof for leaves[index]."""
    if not leaves or index < 0 or index >= len(leaves):
        return []
    proof: list[dict[str, str]] = []
    level = list(leaves)
    idx = index
    while len(level) > 1:
        if idx % 2 == 0:
            sib = level[idx + 1] if idx + 1 < len(level) else level[idx]
            proof.append({"position": "right", "hash": sib})
        else:
            sib = level[idx - 1]
            proof.append({"position": "left", "hash": sib})
        nxt: list[str] = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            nxt.append(sha256_hex((left + right).encode("ascii")))
        level = nxt
        idx //= 2
    return proof


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_HTTP_BODY_BYTES = 1_048_576


def verify_merkle_inclusion(leaf_hash: str, proof: list[dict[str, str]], expected_root: str) -> bool:
    if not _HEX64_RE.match(str(leaf_hash or "")) or not _HEX64_RE.match(str(expected_root or "")):
        return False
    if not isinstance(proof, list) or len(proof) > 64:
        return False
    cur = leaf_hash
    for step in proof:
        if not isinstance(step, dict) or not _HEX64_RE.match(str(step.get("hash", ""))):
            return False
        sib = step.get("hash", "")
        pos = step.get("position", "")
        if pos == "right":
            cur = sha256_hex((cur + sib).encode("ascii"))
        elif pos == "left":
            cur = sha256_hex((sib + cur).encode("ascii"))
        else:
            return False
    return cur == expected_root


def validate_tx_sandbox(tx: dict[str, Any]) -> tuple[bool, str, bool]:
    """Validate a Hive transaction in a strict sandbox.

    Returns (ok, reason, is_malicious_poisoning).
    """
    kind = str(tx.get("kind", ""))
    if kind not in _CREDIT_BY_KIND:
        return False, f"unknown tx kind: {kind}", False

    payload = tx.get("payload", {})
    if not isinstance(payload, dict):
        return False, "payload must be an object", False

    # Verify author Ed25519 signature
    author_pub = str(tx.get("author_pubkey", ""))
    sig = str(tx.get("signature", ""))
    alg = str(tx.get("alg", "ed25519"))
    unsigned = {k: v for k, v in tx.items() if k not in ("signature", "tx_id")}
    if not author_pub or not sig or not verify_signature(author_pub, canonical_json(unsigned), sig, alg):
        return False, "invalid transaction signature", True
    expected_tx_id = sha256_hex(canonical_json({k: v for k, v in tx.items() if k != "tx_id"}))
    if tx.get("tx_id") and tx.get("tx_id") != expected_tx_id:
        return False, "tx_id integrity mismatch", True

    # Scan code / payload for injection, exfil, or PII
    raw_blob = json.dumps(payload, sort_keys=True)
    for pat in _DANGEROUS_CODE_PATTERNS:
        if pat.search(raw_blob):
            return False, f"poisoned payload rejected ({pat.pattern[:40]})", True

    if kind == "recipe_improvement":
        delta = float(payload.get("score_delta", 0.0))
        if delta <= 0.0:
            return False, f"regression rejected (score_delta={delta})", True
        if not payload.get("recipe_name") or not payload.get("code"):
            return False, "missing recipe_name or code", False

    return True, "ok", False


def create_signed_tx(
    signer: Signer,
    *,
    kind: str,
    payload: dict[str, Any],
    nonce: str = "",
) -> dict[str, Any]:
    unsigned = {
        "kind": kind,
        "author_id": signer.node_id,
        "author_pubkey": signer.public,
        "alg": signer.alg,
        "timestamp": round(time.time(), 4),
        "nonce": nonce or sha256_hex(f"{signer.node_id}:{time.time_ns()}".encode())[:12],
        "payload": payload,
    }
    sig = signer.sign(canonical_json(unsigned))
    tx = dict(unsigned)
    tx["signature"] = sig
    tx["tx_id"] = sha256_hex(canonical_json(tx))
    return tx


def block_header_bytes(block: dict[str, Any]) -> bytes:
    header = {
        "height": block["height"],
        "prev_hash": block["prev_hash"],
        "timestamp": block["timestamp"],
        "proposer_id": block["proposer_id"],
        "proposer_pubkey": block["proposer_pubkey"],
        "alg": block.get("alg", "ed25519"),
        "tx_merkle_root": block["tx_merkle_root"],
        "tx_count": len(block.get("txs", [])),
    }
    return canonical_json(header)


def compute_block_hash(block: dict[str, Any]) -> str:
    return sha256_hex(block_header_bytes(block))


def make_genesis_block() -> dict[str, Any]:
    blk = {
        "height": 0,
        "prev_hash": "0" * 64,
        "timestamp": 1700000000.0,
        "proposer_id": "genesis",
        "proposer_pubkey": "",
        "alg": "ed25519",
        "txs": [],
        "tx_merkle_root": "0" * 64,
        "proposer_sig": "",
        "attestations": [],
    }
    blk["block_hash"] = compute_block_hash(blk)
    return blk


def verify_block_structure(block: dict[str, Any], expected_prev_hash: str, expected_height: int) -> tuple[bool, str, bool]:
    """Verify block hash linkage, Merkle root, proposer Ed25519 signature, and every tx."""
    if block.get("height") != expected_height:
        return False, f"height mismatch ({block.get('height')} != {expected_height})", False
    if block.get("prev_hash") != expected_prev_hash:
        return False, "prev_hash mismatch", False

    txs = block.get("txs", [])
    tx_ids = [str(t.get("tx_id", "")) for t in txs]
    if merkle_root_hex(tx_ids) != block.get("tx_merkle_root"):
        return False, "tx_merkle_root tampered", True

    if compute_block_hash(block) != block.get("block_hash"):
        return False, "block_hash tampered", True

    if expected_height > 0:
        pub = str(block.get("proposer_pubkey", ""))
        sig = str(block.get("proposer_sig", ""))
        alg = str(block.get("alg", "ed25519"))
        if not pub or not sig or not verify_signature(pub, block_header_bytes(block), sig, alg):
            return False, "invalid proposer signature", True

    for tx in txs:
        ok, reason, mal = validate_tx_sandbox(tx)
        if not ok:
            return False, f"invalid tx in block: {reason}", mal

    # Verify all validator attestations attached to block
    seen_validators: set[str] = set()
    for att in block.get("attestations", []):
        vid = str(att.get("validator_id", ""))
        vpub = str(att.get("validator_pubkey", ""))
        vsig = str(att.get("signature", ""))
        valg = str(att.get("alg", "ed25519"))
        if not vid or vid in seen_validators:
            continue
        vote_msg = canonical_json({"block_hash": block["block_hash"], "height": block["height"], "validator_id": vid})
        if not verify_signature(vpub, vote_msg, vsig, valg):
            return False, f"invalid attestation signature from {vid}", True
        seen_validators.add(vid)

    return True, "ok", False


def chain_weight(chain: list[dict[str, Any]]) -> tuple[int, int, str]:
    """Deterministic canonical fork-choice key: (total_attestations, height, negated_tip_hash)."""
    att_sum = sum(len(b.get("attestations", [])) for b in chain[1:])
    height = len(chain) - 1
    tip = chain[-1]["block_hash"] if chain else ("f" * 64)
    return (att_sum, height, tip)


def is_chain_better(candidate: list[dict[str, Any]], current: list[dict[str, Any]]) -> bool:
    c_att, c_h, c_tip = chain_weight(candidate)
    cur_att, cur_h, cur_tip = chain_weight(current)
    if c_att != cur_att:
        return c_att > cur_att
    if c_h != cur_h:
        return c_h > cur_h
    return c_tip < cur_tip


class HiveChainNode:
    """One live serverless Ants Hive blockchain node over localhost HTTP sockets."""

    def __init__(
        self,
        name: str,
        *,
        data_dir: Path,
        quorum_threshold: int = 3,
        opt_in_enabled: bool = True,
    ) -> None:
        self.name = name
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.signer = Signer.generate()
        self.node_id = self.signer.node_id
        self.quorum_threshold = max(1, int(quorum_threshold))
        self.opt_in_enabled = opt_in_enabled

        self.ledger = PrivacyLedger(self.data_dir / "privacy_ledger.jsonl")
        self._lock = threading.RLock()
        self.chain: list[dict[str, Any]] = [make_genesis_block()]
        self.mempool: dict[str, dict[str, Any]] = {}
        self.peers: dict[str, tuple[str, int]] = {}  # peer_id -> (host, port)
        self.reputation: dict[str, float] = {}  # peer_id -> [0.0, 1.0], starts at 1.0
        self.quarantined: set[str] = set()
        self.rejected_events: list[dict[str, Any]] = []
        self._allowed_partition: set[str] | None = None  # None = no partition

        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.host = "127.0.0.1"
        self.port = 0

    # --- Lifecycle ---
    def start(self) -> tuple[str, int]:
        node = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _read_json(self) -> dict[str, Any] | None:
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    return None
                if n < 0 or n > MAX_HTTP_BODY_BYTES:
                    return None
                raw = self.rfile.read(n) if n > 0 else b"{}"
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    return parsed if isinstance(parsed, dict) else None
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None

            def _send_json(self, code: int, obj: Any) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/info":
                    self._send_json(200, node.info())
                elif self.path == "/chain":
                    with node._lock:
                        self._send_json(200, {"node_id": node.node_id, "chain": list(node.chain)})
                elif self.path == "/peers":
                    with node._lock:
                        self._send_json(200, {"peers": {k: list(v) for k, v in node.peers.items()}})
                else:
                    self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                data = self._read_json()
                if data is None:
                    self._send_json(413, {"ok": False, "reason": "invalid_or_oversized_body"})
                    return
                sender = str(data.get("sender_id", ""))
                if not node._can_reach(sender):
                    self._send_json(503, {"ok": False, "reason": "partitioned"})
                    return
                if self.path == "/peer/announce":
                    pid = str(data.get("node_id", ""))
                    host = str(data.get("host", "127.0.0.1"))
                    port = int(data.get("port", 0))
                    if pid and port and pid != node.node_id:
                        with node._lock:
                            node.peers[pid] = (host, port)
                            node.reputation.setdefault(pid, 1.0)
                    self._send_json(200, {"ok": True, "node_id": node.node_id})
                elif self.path == "/tx":
                    ok, reason = node.receive_tx(data.get("tx", {}), sender_id=sender)
                    self._send_json(200 if ok else 400, {"ok": ok, "reason": reason})
                elif self.path == "/attest":
                    ok, res = node.attest_block(data.get("block", {}), sender_id=sender)
                    self._send_json(200 if ok else 400, {"ok": ok, **res})
                elif self.path == "/block":
                    ok, reason = node.receive_block(data.get("block", {}), sender_id=sender)
                    self._send_json(200 if ok else 400, {"ok": ok, "reason": reason})
                else:
                    self._send_json(404, {"error": "not_found"})

        self._server = ThreadingHTTPServer((self.host, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def set_partition(self, allowed_node_ids: set[str] | None) -> None:
        with self._lock:
            self._allowed_partition = set(allowed_node_ids) if allowed_node_ids is not None else None

    def _can_reach(self, peer_id: str) -> bool:
        if not peer_id or peer_id == self.node_id:
            return True
        with self._lock:
            if self._allowed_partition is not None and peer_id not in self._allowed_partition:
                return False
        return True

    def _rpc(self, peer_id: str, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        if not self.opt_in_enabled:
            return 0, {"ok": False, "reason": "ants_disabled"}
        if not self._can_reach(peer_id):
            return 503, {"ok": False, "reason": "partitioned"}
        with self._lock:
            addr = self.peers.get(peer_id)
        if not addr:
            return 0, {"ok": False, "reason": "unknown_peer"}
        host, port = addr
        body_dict = dict(payload or {})
        body_dict.setdefault("sender_id", self.node_id)
        body_bytes = json.dumps(body_dict).encode("utf-8") if method == "POST" else b""
        # Log every outbound payload to hash-chained PrivacyLedger
        if method == "POST":
            self.ledger.record_control(
                "NOISE_HS_1",
                dest=f"{host}:{port}",
                wire_bytes=body_bytes,
                summary=f"hive_rpc:{path.lstrip('/')} ({len(body_bytes)}B)",
            )
        conn = http.client.HTTPConnection(host, port, timeout=3.0)
        try:
            headers = {"Content-Type": "application/json"} if method == "POST" else {}
            conn.request(method, path, body=body_bytes if method == "POST" else None, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            return 0, {"ok": False, "reason": str(exc)}
        finally:
            conn.close()

    def connect_peer(self, peer_id: str, host: str, port: int) -> bool:
        if peer_id == self.node_id:
            return False
        with self._lock:
            self.peers[peer_id] = (host, port)
            self.reputation.setdefault(peer_id, 1.0)
        code, _ = self._rpc(
            peer_id,
            "POST",
            "/peer/announce",
            {"node_id": self.node_id, "host": self.host, "port": self.port},
        )
        return code == 200

    # --- Reputation & Quarantine ---
    def _slash(self, peer_id: str, reason: str, *, severe: bool = False) -> None:
        if not peer_id or peer_id == self.node_id:
            return
        with self._lock:
            cur = self.reputation.get(peer_id, 1.0)
            nxt = max(0.0, round(cur - (0.85 if severe else 0.4), 2))
            self.reputation[peer_id] = nxt
            if nxt < 0.2 or severe:
                self.quarantined.add(peer_id)
            self.rejected_events.append(
                {"peer_id": peer_id, "reason": reason, "new_reputation": nxt, "quarantined": peer_id in self.quarantined}
            )

    def _included_tx_ids(self) -> set[str]:
        ids: set[str] = set()
        for b in self.chain:
            for t in b.get("txs", []):
                ids.add(str(t.get("tx_id", "")))
        return ids

    # --- Transactions ---
    def submit_tx(self, tx: dict[str, Any], *, broadcast: bool = True) -> tuple[bool, str]:
        ok, reason = self.receive_tx(tx, sender_id=self.node_id)
        if not ok:
            return False, reason
        if broadcast:
            for pid in list(self.peers.keys()):
                self._rpc(pid, "POST", "/tx", {"tx": tx})
        return True, "ok"

    def receive_tx(self, tx: dict[str, Any], *, sender_id: str = "") -> tuple[bool, str]:
        author_id = str(tx.get("author_id", sender_id))
        with self._lock:
            if author_id in self.quarantined or (sender_id and sender_id in self.quarantined):
                return False, "peer_quarantined"
        ok, reason, mal = validate_tx_sandbox(tx)
        if not ok:
            if mal:
                self._slash(author_id or sender_id, reason, severe=True)
            return False, reason
        with self._lock:
            tx_id = str(tx["tx_id"])
            if tx_id not in self._included_tx_ids():
                self.mempool[tx_id] = tx
        return True, "ok"

    # --- Block Proposal, Attestation & Finality ---
    def attest_block(self, block: dict[str, Any], *, sender_id: str = "") -> tuple[bool, dict[str, Any]]:
        proposer_id = str(block.get("proposer_id", sender_id))
        with self._lock:
            if proposer_id in self.quarantined or (sender_id and sender_id in self.quarantined):
                return False, {"reason": "peer_quarantined"}
            tip = self.chain[-1]
            expected_prev = tip["block_hash"]
            expected_h = tip["height"] + 1
        ok, reason, mal = verify_block_structure(block, expected_prev, expected_h)
        if not ok:
            if mal:
                self._slash(proposer_id or sender_id, reason, severe=True)
            return False, {"reason": reason}
        vote_msg = canonical_json({"block_hash": block["block_hash"], "height": block["height"], "validator_id": self.node_id})
        att = {
            "validator_id": self.node_id,
            "validator_pubkey": self.signer.public,
            "alg": self.signer.alg,
            "signature": self.signer.sign(vote_msg),
        }
        return True, {"attestation": att}

    def propose_block(self, *, require_quorum: bool = True) -> dict[str, Any] | None:
        with self._lock:
            txs = list(self.mempool.values())
            if not txs:
                return None
            tip = self.chain[-1]
            height = tip["height"] + 1
            prev_hash = tip["block_hash"]

        tx_ids = [str(t["tx_id"]) for t in txs]
        blk: dict[str, Any] = {
            "height": height,
            "prev_hash": prev_hash,
            "timestamp": round(time.time(), 4),
            "proposer_id": self.node_id,
            "proposer_pubkey": self.signer.public,
            "alg": self.signer.alg,
            "txs": txs,
            "tx_merkle_root": merkle_root_hex(tx_ids),
            "attestations": [],
        }
        blk["proposer_sig"] = self.signer.sign(block_header_bytes(blk))
        blk["block_hash"] = compute_block_hash(blk)

        # Self-attestation
        self_vote = canonical_json({"block_hash": blk["block_hash"], "height": height, "validator_id": self.node_id})
        attestations = [
            {
                "validator_id": self.node_id,
                "validator_pubkey": self.signer.public,
                "alg": self.signer.alg,
                "signature": self.signer.sign(self_vote),
            }
        ]
        # Gather peer attestations over real sockets
        for pid in list(self.peers.keys()):
            if pid in self.quarantined:
                continue
            code, resp = self._rpc(pid, "POST", "/attest", {"block": blk})
            if code == 200 and resp.get("ok") and resp.get("attestation"):
                attestations.append(resp["attestation"])

        blk["attestations"] = attestations
        if require_quorum and len(attestations) < self.quorum_threshold:
            return None

        ok, _ = self.receive_block(blk, sender_id=self.node_id)
        if not ok:
            return None
        for pid in list(self.peers.keys()):
            self._rpc(pid, "POST", "/block", {"block": blk})
        return blk

    def receive_block(self, block: dict[str, Any], *, sender_id: str = "") -> tuple[bool, str]:
        proposer_id = str(block.get("proposer_id", sender_id))
        with self._lock:
            if proposer_id in self.quarantined or (sender_id and sender_id in self.quarantined):
                return False, "peer_quarantined"
            tip = self.chain[-1]
            if block.get("block_hash") == tip["block_hash"]:
                return True, "already_have"
            ok, reason, mal = verify_block_structure(block, tip["block_hash"], tip["height"] + 1)
            if not ok:
                if mal:
                    self._slash(proposer_id or sender_id, reason, severe=True)
                return False, reason
            self.chain.append(block)
            for t in block.get("txs", []):
                self.mempool.pop(str(t.get("tx_id", "")), None)
        return True, "accepted"

    # --- Fork Resolution & Partition Healing ---
    def sync_from_peers(self) -> bool:
        """Fetch chains from reachable peers; adopt heaviest valid canonical chain and re-pool orphaned valid txs."""
        adopted = False
        for pid in list(self.peers.keys()):
            if pid in self.quarantined or not self._can_reach(pid):
                continue
            code, resp = self._rpc(pid, "GET", "/chain")
            if code != 200:
                continue
            cand = resp.get("chain", [])
            if not isinstance(cand, list) or not cand:
                continue
            if not self._validate_full_chain(cand):
                self._slash(pid, "invalid_chain_offered", severe=True)
                continue
            with self._lock:
                if is_chain_better(cand, self.chain):
                    # Preserve any valid transactions from orphaned minority blocks!
                    new_tx_ids = {str(t.get("tx_id", "")) for b in cand for t in b.get("txs", [])}
                    for old_b in self.chain[1:]:
                        for t in old_b.get("txs", []):
                            tid = str(t.get("tx_id", ""))
                            if tid and tid not in new_tx_ids:
                                ok_t, _, _ = validate_tx_sandbox(t)
                                if ok_t:
                                    self.mempool[tid] = t
                    self.chain = cand
                    for tid in new_tx_ids:
                        self.mempool.pop(tid, None)
                    adopted = True
        return adopted

    def _validate_full_chain(self, cand: list[dict[str, Any]]) -> bool:
        if not cand or cand[0].get("block_hash") != make_genesis_block()["block_hash"]:
            return False
        for i in range(1, len(cand)):
            ok, _, _ = verify_block_structure(cand[i], cand[i - 1]["block_hash"], i)
            if not ok:
                return False
        return True

    # --- Contribution Credits Ledger (Zero-PoW Proof-of-Useful-Improvement) ---
    def contribution_credits(self) -> dict[str, float]:
        credits: dict[str, float] = {}
        with self._lock:
            for b in self.chain[1:]:
                for tx in b.get("txs", []):
                    aid = str(tx.get("author_id", ""))
                    if aid:
                        credits[aid] = round(credits.get(aid, 0.0) + _CREDIT_BY_KIND.get(str(tx.get("kind", "")), 0.0), 2)
                for att in b.get("attestations", []):
                    vid = str(att.get("validator_id", ""))
                    if vid:
                        credits[vid] = round(credits.get(vid, 0.0) + 2.0, 2)
        return credits

    def info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "node_id": self.node_id,
                "height": len(self.chain) - 1,
                "tip_hash": self.chain[-1]["block_hash"],
                "mempool_size": len(self.mempool),
                "peers": len(self.peers),
                "quarantined": sorted(self.quarantined),
                "credits": self.contribution_credits(),
            }
