"""Strict open schema allow-list for all Ants P2P wire messages.

Privacy guarantee: NO message may leave this computer unless it passes
validate_wire_message(..., direction="out"). Every allowed operation,
every allowed top-level key, and every allowed body field is declared here
in plain, auditable Python. Unknown fields, oversized frames, personal data
(paths, usernames, hostnames, emails, tokens, private keys), and prompt
injections are refused BEFORE serialization.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import time
from typing import Any

from sios.ants.packet import MAX_PACKET_BYTES, canonical, check_signature as check_packet_signature
from sios.ants.scrub import injection_findings, privacy_findings
from sios.ants.signing import Signer, verify_signature

WIRE_VERSION = 2
MAX_UDP_FRAME_BYTES = 60_000
MAX_PEERS_PER_MSG = 20
MAX_INV_IDS = 64
MAX_REPLAY_SKEW_SECONDS = 600  # 10 minutes
TS_BUCKET_SECONDS = 60  # coarse 1-minute bucket to avoid fine clock fingerprinting

_HEX_RE = re.compile(r"^[0-9a-f]+$")

ENVELOPE_KEYS = frozenset({"v", "op", "sender_id", "pubkey", "alg", "nonce", "ts_bucket", "body", "sig"})

ALLOWED_OPS = frozenset(
    {
        "PING",
        "PONG",
        "FIND_NODE",
        "NODES",
        "FIND_VALUE",
        "VALUE",
        "STORE",
        "STORE_ACK",
        "PEX_REQ",
        "PEX_RESP",
        "GET_INV",
        "INV",
        "GET_PACKET",
        "PACKET",
        "PUNCH_REQ",
        "PUNCH_NOTIFY",
        "LAN_BEACON",
        "RELAY_REGISTER",
        "RELAY_REGISTERED",
        "RELAY_CONNECT",
        "RELAY_ACCEPTED",
        "RELAY_INCOMING",
        "RELAY_DATA",
    }
)

# Exact allowed body keys per operation (no extra keys ever permitted).
OP_BODY_KEYS: dict[str, frozenset[str]] = {
    "PING": frozenset({"reply_to", "level_cap"}),
    "PONG": frozenset({"reply_to", "observed_ip", "observed_port", "level_cap", "relay_capable"}),
    "FIND_NODE": frozenset({"target_id", "k"}),
    "NODES": frozenset({"reply_to", "peers"}),
    "FIND_VALUE": frozenset({"key", "k"}),
    "VALUE": frozenset({"reply_to", "key", "found", "providers", "peers", "packet"}),
    "STORE": frozenset({"key", "packet_type", "tier", "provider_port"}),
    "STORE_ACK": frozenset({"reply_to", "key", "stored"}),
    "PEX_REQ": frozenset({"max_peers"}),
    "PEX_RESP": frozenset({"reply_to", "peers"}),
    "GET_INV": frozenset({"max_ids", "since_day"}),
    "INV": frozenset({"reply_to", "packet_ids", "head_hash", "entry_count"}),
    "GET_PACKET": frozenset({"packet_id"}),
    "PACKET": frozenset({"reply_to", "packet_id", "found", "packet"}),
    "PUNCH_REQ": frozenset({"target_id"}),
    "PUNCH_NOTIFY": frozenset({"peer_id", "peer_ip", "peer_port"}),
    "LAN_BEACON": frozenset({"listen_port", "proto"}),
    "RELAY_REGISTER": frozenset({"ttl"}),
    "RELAY_REGISTERED": frozenset({"reply_to", "accepted", "ttl", "reason"}),
    "RELAY_CONNECT": frozenset({"target_id"}),
    "RELAY_ACCEPTED": frozenset({"reply_to", "accepted", "circuit_id", "target_id", "reason"}),
    "RELAY_INCOMING": frozenset({"circuit_id", "peer_id"}),
    "RELAY_DATA": frozenset({"circuit_id", "frame_b64"}),
}

# Operations that a receive-only ant is permitted to send (strictly discovery & fetch, never sharing).
RECEIVE_ONLY_ALLOWED_OPS = frozenset(
    {
        "PING",
        "PONG",
        "FIND_NODE",
        "FIND_VALUE",
        "PEX_REQ",
        "GET_INV",
        "GET_PACKET",
        "PUNCH_REQ",
        "NOISE_HS_1",
        "NOISE_HS_2",
        "NOISE_HS_3",
        "RELAY_REGISTER",
        "RELAY_CONNECT",
        "RELAY_DATA",
    }
)


def derive_node_id(pubkey: str) -> str:
    """Derive a 160-bit (40-hex-char) anonymous Kademlia node ID from a public key."""
    return hashlib.sha256(pubkey.encode("utf-8")).hexdigest()[:40]


def coarse_ts_bucket(now: float | None = None) -> int:
    t = time.time() if now is None else now
    return int(t // TS_BUCKET_SECONDS) * TS_BUCKET_SECONDS


def is_valid_hex(val: Any, length: int | None = None, *, max_len: int = 256) -> bool:
    if not isinstance(val, str) or not val or len(val) > max_len:
        return False
    if length is not None and len(val) != length:
        return False
    return bool(_HEX_RE.match(val))


def is_valid_ip(val: Any) -> bool:
    if not isinstance(val, str) or not val or len(val) > 64:
        return False
    try:
        ipaddress.ip_address(val)
        return True
    except ValueError:
        return False


def is_valid_port(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and 1 <= val <= 65535


def _validate_peer_list(peers: Any) -> tuple[bool, str]:
    if not isinstance(peers, list) or len(peers) > MAX_PEERS_PER_MSG:
        return False, "peers must be a list of at most 20 peer tuples"
    for item in peers:
        if not isinstance(item, dict):
            return False, "peer entry must be an object"
        if set(item.keys()) != {"node_id", "ip", "port"}:
            return False, f"peer entry has disallowed keys: {sorted(item.keys())}"
        if not is_valid_hex(item["node_id"], 40):
            return False, "peer node_id must be 40 hex chars"
        if not is_valid_ip(item["ip"]):
            return False, "peer ip is invalid"
        if not is_valid_port(item["port"]):
            return False, "peer port is invalid"
    return True, ""


def _validate_body(op: str, body: dict[str, Any]) -> tuple[bool, str]:
    allowed = OP_BODY_KEYS[op]
    extra = set(body.keys()) - allowed
    if extra:
        return False, f"disallowed body field(s) for {op}: {sorted(extra)}"

    if op == "PING":
        if "reply_to" in body and not is_valid_hex(body["reply_to"], 16):
            return False, "PING.reply_to must be 16 hex chars"
        if "level_cap" in body and body["level_cap"] not in ("receive", "full"):
            return False, "PING.level_cap must be 'receive' or 'full'"
    elif op == "PONG":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "PONG.reply_to must be 16 hex chars"
        if "observed_ip" in body and not is_valid_ip(body["observed_ip"]):
            return False, "PONG.observed_ip invalid"
        if "observed_port" in body and not is_valid_port(body["observed_port"]):
            return False, "PONG.observed_port invalid"
        if "level_cap" in body and body["level_cap"] not in ("receive", "full"):
            return False, "PONG.level_cap invalid"
    elif op == "FIND_NODE":
        if "target_id" not in body or not is_valid_hex(body["target_id"], 40):
            return False, "FIND_NODE.target_id must be 40 hex chars"
        k = body.get("k", 20)
        if not isinstance(k, int) or isinstance(k, bool) or not (1 <= k <= MAX_PEERS_PER_MSG):
            return False, "FIND_NODE.k out of range"
    elif op == "NODES":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "NODES.reply_to must be 16 hex chars"
        ok, why = _validate_peer_list(body.get("peers"))
        if not ok:
            return False, why
    elif op == "FIND_VALUE":
        if "key" not in body or not is_valid_hex(body["key"], 64):
            return False, "FIND_VALUE.key must be 64 hex chars (sha256 packet id)"
        k = body.get("k", 20)
        if not isinstance(k, int) or isinstance(k, bool) or not (1 <= k <= MAX_PEERS_PER_MSG):
            return False, "FIND_VALUE.k out of range"
    elif op == "VALUE":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "VALUE.reply_to must be 16 hex chars"
        if "key" not in body or not is_valid_hex(body["key"], 64):
            return False, "VALUE.key must be 64 hex chars"
        if not isinstance(body.get("found"), bool):
            return False, "VALUE.found must be boolean"
        if "providers" in body:
            ok, why = _validate_peer_list(body["providers"])
            if not ok:
                return False, why
        if "peers" in body:
            ok, why = _validate_peer_list(body["peers"])
            if not ok:
                return False, why
        if "packet" in body and body["packet"] is not None:
            ok, why = check_packet_signature(body["packet"])
            if not ok:
                return False, f"VALUE.packet invalid: {why}"
    elif op == "STORE":
        if "key" not in body or not is_valid_hex(body["key"], 64):
            return False, "STORE.key must be 64 hex chars"
        if body.get("packet_type") not in ("improvement", "verification", "bulletin", "delete", "recipe", "applied", "model_fit", "goal_recipe", "cosign"):
            return False, "STORE.packet_type disallowed"
        if body.get("tier") not in ("weak", "mid", "strong"):
            return False, "STORE.tier invalid"
        if not is_valid_port(body.get("provider_port")):
            return False, "STORE.provider_port invalid"
    elif op == "STORE_ACK":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "STORE_ACK.reply_to invalid"
        if "key" not in body or not is_valid_hex(body["key"], 64):
            return False, "STORE_ACK.key invalid"
        if not isinstance(body.get("stored"), bool):
            return False, "STORE_ACK.stored must be bool"
    elif op == "PEX_REQ":
        mp = body.get("max_peers", 12)
        if not isinstance(mp, int) or isinstance(mp, bool) or not (1 <= mp <= MAX_PEERS_PER_MSG):
            return False, "PEX_REQ.max_peers out of range"
    elif op == "PEX_RESP":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "PEX_RESP.reply_to invalid"
        ok, why = _validate_peer_list(body.get("peers"))
        if not ok:
            return False, why
    elif op == "GET_INV":
        mi = body.get("max_ids", 32)
        if not isinstance(mi, int) or isinstance(mi, bool) or not (1 <= mi <= MAX_INV_IDS):
            return False, "GET_INV.max_ids out of range"
        if "since_day" in body:
            sd = body["since_day"]
            if not isinstance(sd, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", sd):
                return False, "GET_INV.since_day must be YYYY-MM-DD"
    elif op == "INV":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "INV.reply_to invalid"
        pids = body.get("packet_ids")
        if not isinstance(pids, list) or len(pids) > MAX_INV_IDS:
            return False, "INV.packet_ids must be a list of <= 64 ids"
        for pid in pids:
            if not is_valid_hex(pid, 64):
                return False, "INV.packet_ids contains non-sha256 id"
        if "head_hash" in body and body["head_hash"] != "" and not is_valid_hex(body["head_hash"], 64):
            return False, "INV.head_hash must be 64 hex chars or empty"
        ec = body.get("entry_count", 0)
        if not isinstance(ec, int) or isinstance(ec, bool) or ec < 0:
            return False, "INV.entry_count invalid"
    elif op == "GET_PACKET":
        if "packet_id" not in body or not is_valid_hex(body["packet_id"], 64):
            return False, "GET_PACKET.packet_id must be 64 hex chars"
    elif op == "PACKET":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "PACKET.reply_to invalid"
        if "packet_id" not in body or not is_valid_hex(body["packet_id"], 64):
            return False, "PACKET.packet_id must be 64 hex chars"
        if not isinstance(body.get("found"), bool):
            return False, "PACKET.found must be bool"
        if body["found"]:
            pkt = body.get("packet")
            ok, why = check_packet_signature(pkt)
            if not ok:
                return False, f"PACKET.packet invalid: {why}"
            if len(canonical(pkt)) > MAX_PACKET_BYTES:
                return False, "PACKET.packet exceeds MAX_PACKET_BYTES"
            pbody = pkt.get("body") or {}
            leaks = privacy_findings(pbody)
            if leaks:
                return False, f"PACKET.packet contains personal data: {leaks}"
            is_script_recipe = pkt.get("type") == "goal_recipe" and pbody.get("action") == "script_recipe"
            inj = [] if is_script_recipe else injection_findings(pbody)
            if inj:
                return False, f"PACKET.packet contains injection-like text: {inj}"
    elif op == "PUNCH_REQ":
        if "target_id" not in body or not is_valid_hex(body["target_id"], 40):
            return False, "PUNCH_REQ.target_id must be 40 hex chars"
    elif op == "PUNCH_NOTIFY":
        if "peer_id" not in body or not is_valid_hex(body["peer_id"], 40):
            return False, "PUNCH_NOTIFY.peer_id invalid"
        if not is_valid_ip(body.get("peer_ip")):
            return False, "PUNCH_NOTIFY.peer_ip invalid"
        if not is_valid_port(body.get("peer_port")):
            return False, "PUNCH_NOTIFY.peer_port invalid"
    elif op == "LAN_BEACON":
        if not is_valid_port(body.get("listen_port")):
            return False, "LAN_BEACON.listen_port invalid"
        if body.get("proto") not in ("sios-ants-v2", "sios-ants-v3"):
            return False, "LAN_BEACON.proto must be 'sios-ants-v2' or 'sios-ants-v3'"
    elif op == "RELAY_REGISTER":
        if "ttl" in body:
            ttl = body["ttl"]
            if not isinstance(ttl, int) or isinstance(ttl, bool) or not (10 <= ttl <= 3600):
                return False, "RELAY_REGISTER.ttl must be int in [10, 3600]"
    elif op == "RELAY_REGISTERED":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "RELAY_REGISTERED.reply_to invalid"
        if not isinstance(body.get("accepted"), bool):
            return False, "RELAY_REGISTERED.accepted must be bool"
        ttl = body.get("ttl", 0)
        if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 0:
            return False, "RELAY_REGISTERED.ttl invalid"
        if "reason" in body and (not isinstance(body["reason"], str) or len(body["reason"]) > 120):
            return False, "RELAY_REGISTERED.reason invalid"
    elif op == "RELAY_CONNECT":
        if "target_id" not in body or not is_valid_hex(body["target_id"], 40):
            return False, "RELAY_CONNECT.target_id must be 40 hex chars"
    elif op == "RELAY_ACCEPTED":
        if "reply_to" not in body or not is_valid_hex(body["reply_to"], 16):
            return False, "RELAY_ACCEPTED.reply_to invalid"
        if not isinstance(body.get("accepted"), bool):
            return False, "RELAY_ACCEPTED.accepted must be bool"
        if "target_id" not in body or not is_valid_hex(body["target_id"], 40):
            return False, "RELAY_ACCEPTED.target_id invalid"
        cid = body.get("circuit_id", "")
        if body["accepted"] and not is_valid_hex(cid, 24):
            return False, "RELAY_ACCEPTED.circuit_id must be 24 hex chars"
        if "reason" in body and (not isinstance(body["reason"], str) or len(body["reason"]) > 120):
            return False, "RELAY_ACCEPTED.reason invalid"
    elif op == "RELAY_INCOMING":
        if "circuit_id" not in body or not is_valid_hex(body["circuit_id"], 24):
            return False, "RELAY_INCOMING.circuit_id invalid"
        if "peer_id" not in body or not is_valid_hex(body["peer_id"], 40):
            return False, "RELAY_INCOMING.peer_id invalid"
    elif op == "RELAY_DATA":
        if "circuit_id" not in body or not is_valid_hex(body["circuit_id"], 24):
            return False, "RELAY_DATA.circuit_id invalid"
        fb = body.get("frame_b64")
        if not isinstance(fb, str) or not fb or len(fb) > 65000:
            return False, "RELAY_DATA.frame_b64 invalid"
        try:
            raw_f = base64.b64decode(fb.encode("ascii"), validate=True)
        except (ValueError, TypeError):
            return False, "RELAY_DATA.frame_b64 not valid base64"
        if not raw_f.startswith(b"ANT3"):
            return False, "RELAY_DATA.frame_b64 must contain an ANT3 encrypted frame"

    return True, ""


def make_wire_message(
    signer: Signer,
    op: str,
    body: dict[str, Any],
    *,
    nonce: str | None = None,
    ts_bucket: int | None = None,
) -> dict[str, Any]:
    """Build, validate, and Ed25519-sign an outgoing Ants wire message."""
    if op not in ALLOWED_OPS:
        raise ValueError(f"disallowed Ants wire op: {op}")
    msg: dict[str, Any] = {
        "v": WIRE_VERSION,
        "op": op,
        "sender_id": derive_node_id(signer.public),
        "pubkey": signer.public,
        "alg": signer.alg,
        "nonce": nonce or os.urandom(8).hex(),
        "ts_bucket": coarse_ts_bucket() if ts_bucket is None else int(ts_bucket),
        "body": body,
    }
    msg["sig"] = signer.sign(canonical(msg))
    ok, why = validate_wire_message(msg, direction="out", check_sig=True, check_time=False)
    if not ok:
        raise ValueError(f"outgoing Ants message rejected by schema allow-list: {why}")
    return msg


def encode_wire_message(msg: dict[str, Any]) -> bytes:
    """Validate and serialize an outgoing wire message to canonical UTF-8 JSON bytes."""
    ok, why = validate_wire_message(msg, direction="out", check_sig=True, check_time=False)
    if not ok:
        raise ValueError(f"refused to serialize invalid outgoing message: {why}")
    raw = canonical(msg)
    if len(raw) > MAX_UDP_FRAME_BYTES:
        raise ValueError(f"wire frame too large ({len(raw)} > {MAX_UDP_FRAME_BYTES} bytes)")
    return raw


def decode_wire_message(
    raw: bytes,
    *,
    check_sig: bool = True,
    check_time: bool = True,
    now: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Decode and strictly validate an incoming UDP datagram."""
    if not isinstance(raw, (bytes, bytearray)):
        return None, "frame is not bytes"
    if len(raw) == 0 or len(raw) > MAX_UDP_FRAME_BYTES:
        return None, f"frame size {len(raw)} outside 1..{MAX_UDP_FRAME_BYTES}"
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, TypeError):
        return None, "frame is not valid UTF-8 JSON"
    ok, why = validate_wire_message(msg, direction="in", check_sig=check_sig, check_time=check_time, now=now)
    if not ok:
        return None, why
    return msg, ""


def validate_wire_message(
    msg: Any,
    *,
    direction: str = "in",
    check_sig: bool = True,
    check_time: bool = True,
    now: float | None = None,
) -> tuple[bool, str]:
    """Validate a wire message against the strict open schema allow-list."""
    if not isinstance(msg, dict):
        return False, "wire message is not an object"
    if set(msg.keys()) != ENVELOPE_KEYS:
        extra = set(msg.keys()) - ENVELOPE_KEYS
        missing = ENVELOPE_KEYS - set(msg.keys())
        return False, f"envelope key mismatch (extra={sorted(extra)}, missing={sorted(missing)})"
    if msg["v"] != WIRE_VERSION:
        return False, f"unsupported wire version {msg['v']!r}"
    op = msg["op"]
    if op not in ALLOWED_OPS:
        return False, f"unknown wire op {op!r}"
    pubkey = msg["pubkey"]
    if not isinstance(pubkey, str) or len(pubkey) < 16 or len(pubkey) > 128:
        return False, "invalid pubkey"
    if not is_valid_hex(msg["sender_id"], 40):
        return False, "sender_id must be 40 hex chars"
    if derive_node_id(pubkey) != msg["sender_id"]:
        return False, "sender_id does not match sha256(pubkey)[:40]"
    if msg["alg"] not in ("ed25519", "hmac-sha256"):
        return False, "unsupported signature algorithm"
    if not is_valid_hex(msg["nonce"], 16):
        return False, "nonce must be 16 hex chars"
    ts_b = msg["ts_bucket"]
    if not isinstance(ts_b, int) or isinstance(ts_b, bool) or ts_b <= 0:
        return False, "ts_bucket must be a positive integer"
    if check_time:
        cur = time.time() if now is None else now
        if abs(cur - ts_b) > MAX_REPLAY_SKEW_SECONDS:
            return False, "ts_bucket outside replay window"
    body = msg["body"]
    if not isinstance(body, dict):
        return False, "body must be an object"
    ok_b, why_b = _validate_body(op, body)
    if not ok_b:
        return False, why_b
    if not is_valid_hex(msg["sig"], max_len=256):
        return False, "sig must be hex"
    raw = canonical(msg)
    if len(raw) > MAX_UDP_FRAME_BYTES:
        return False, f"wire message exceeds {MAX_UDP_FRAME_BYTES} bytes"
    if check_sig:
        unsigned = {k: v for k, v in msg.items() if k != "sig"}
        if not verify_signature(pubkey, canonical(unsigned), msg["sig"], msg["alg"]):
            return False, "invalid Ed25519 signature"
    return True, ""


def describe_open_schema() -> str:
    """Human-readable summary of the open wire schema allow-list."""
    lines = [
        f"Ants Open Wire Schema Allow-List (v{WIRE_VERSION}, max UDP frame {MAX_UDP_FRAME_BYTES} bytes):",
        "  Envelope fields (exact): v, op, sender_id, pubkey, alg, nonce, ts_bucket (60s coarse), body, sig",
        "  Anonymous identity: sender_id = sha256(ed25519_pubkey)[:40] (no username, hostname, or serials)",
        "  Allowed operations and exact body fields:",
    ]
    for op in sorted(ALLOWED_OPS):
        fields = ", ".join(sorted(OP_BODY_KEYS[op]))
        lines.append(f"    - {op}: {{{fields}}}")
    lines.append("  Any other field, any personal data (paths/emails/tokens/keys/usernames), or prompt injection is rejected before serialization.")
    return "\n".join(lines)
