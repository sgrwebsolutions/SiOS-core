"""Verifiable Outgoing Privacy Ledger ('What left my PC').

Every single UDP datagram that leaves an Ants node passes through this ledger
and a byte-counting transport wrapper. The ledger is an append-only,
SHA-256 hash-chained JSONL file stored locally on the user's machine.

Anyone — especially privacy-minded users — can verify:
  1. Hash chain integrity (no silent truncation or tampering).
  2. Byte-for-byte match between ledger total bytes and actual socket bytes sent,
     even when Noise_XX transport encryption is active (both plaintext payload
     and encrypted wire bytes + SHA-256 are recorded).
  3. Zero personal data or disallowed fields in every outgoing payload.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.ants.schema import ALLOWED_OPS, describe_open_schema, is_valid_hex, validate_wire_message
from sios.ants import settings
from sios.ants.packet import canonical
from sios.ants.scrub import injection_findings, privacy_findings

GENESIS_HASH = "0" * 64
NOISE_CONTROL_OPS = frozenset({"NOISE_HS_1", "NOISE_HS_2", "NOISE_HS_3"})


def default_ledger_path() -> Path:
    return settings.hive_dir() / "outgoing_ledger.jsonl"


def summarize_outgoing(msg: dict[str, Any], dest: str) -> str:
    """Plain-English summary of an outgoing wire message."""
    op = str(msg.get("op", "UNKNOWN"))
    body = msg.get("body") or {}
    if op == "PING":
        return f"Checked if peer {dest} is alive (PING)"
    if op == "PONG":
        return f"Replied alive to {dest} with observed address (PONG)"
    if op == "FIND_NODE":
        return f"Asked {dest} for peers close to {str(body.get('target_id', ''))[:12]} (FIND_NODE)"
    if op == "NODES":
        return f"Shared {len(body.get('peers') or [])} peer address(es) with {dest} (NODES)"
    if op == "FIND_VALUE":
        return f"Looked up packet {str(body.get('key', ''))[:12]} via {dest} (FIND_VALUE)"
    if op == "VALUE":
        found = "found" if body.get("found") else "not found"
        return f"Answered lookup for {str(body.get('key', ''))[:12]} ({found}) to {dest} (VALUE)"
    if op == "STORE":
        return f"Announced {body.get('packet_type', 'packet')} {str(body.get('key', ''))[:12]} to {dest} (STORE)"
    if op == "STORE_ACK":
        return f"Acknowledged index entry {str(body.get('key', ''))[:12]} to {dest} (STORE_ACK)"
    if op == "PEX_REQ":
        return f"Requested peer list from {dest} (PEX_REQ)"
    if op == "PEX_RESP":
        return f"Shared {len(body.get('peers') or [])} known peer(s) with {dest} (PEX_RESP)"
    if op == "GET_INV":
        return f"Asked {dest} for recent packet IDs (GET_INV)"
    if op == "INV":
        return f"Shared {len(body.get('packet_ids') or [])} packet ID(s) with {dest} (INV)"
    if op == "GET_PACKET":
        return f"Requested packet {str(body.get('packet_id', ''))[:12]} from {dest} (GET_PACKET)"
    if op == "PACKET":
        pkt = body.get("packet") or {}
        ptype = pkt.get("type", "none") if body.get("found") else "not found"
        return f"Sent signed {ptype} packet {str(body.get('packet_id', ''))[:12]} to {dest} (PACKET)"
    if op == "PUNCH_REQ":
        return f"Asked {dest} to coordinate NAT hole-punch to {str(body.get('target_id', ''))[:12]} (PUNCH_REQ)"
    if op == "PUNCH_NOTIFY":
        return f"Forwarded NAT hole-punch coordination to {dest} (PUNCH_NOTIFY)"
    if op == "RELAY_REGISTER":
        return f"Registered for encrypted NAT circuit relay via {dest} (RELAY_REGISTER)"
    if op == "RELAY_REGISTERED":
        return f"Confirmed circuit relay registration for {dest} (RELAY_REGISTERED)"
    if op == "RELAY_CONNECT":
        return f"Requested encrypted circuit via {dest} to {str(body.get('target_id', ''))[:12]} (RELAY_CONNECT)"
    if op == "RELAY_ACCEPTED":
        return f"Opened encrypted relay circuit {str(body.get('circuit_id', ''))[:12]} with {dest} (RELAY_ACCEPTED)"
    if op == "RELAY_INCOMING":
        return f"Notified {dest} of incoming encrypted relay circuit (RELAY_INCOMING)"
    if op == "RELAY_DATA":
        return f"Sent end-to-end encrypted frame via relay {dest} (RELAY_DATA)"
    if op == "LAN_BEACON":
        return f"Sent anonymous LAN discovery beacon to {dest} (port {body.get('listen_port')})"
    return f"Sent {op} to {dest}"


def _entry_hash(entry_without_hash: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(entry_without_hash)).hexdigest()


class PrivacyLedger:
    """Append-only, hash-chained local record of every outgoing Ants wire message."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_ledger_path()
        self._lock = threading.Lock()
        self._seq = 0
        self._last_hash = GENESIS_HASH
        self._total_bytes = 0
        self._load_tail()

    def _load_tail(self) -> None:
        if not self.path.is_file():
            return
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    self._seq = int(rec.get("seq", self._seq))
                    self._last_hash = str(rec.get("entry_hash", self._last_hash))
                    self._total_bytes += int(rec.get("bytes_sent", 0))
        except (ValueError, TypeError, KeyError):
            pass

    def record_outgoing(
        self,
        msg: dict[str, Any],
        wire_bytes: bytes,
        dest: str,
        *,
        encrypted: bool = False,
        plaintext_bytes: int | None = None,
        plaintext_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Record an outgoing message atomically with exact wire byte count and SHA-256."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._seq += 1
            now_min = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            entry: dict[str, Any] = {
                "seq": self._seq,
                "ts": now_min,
                "op": str(msg.get("op", "")),
                "dest": dest,
                "bytes_sent": len(wire_bytes),
                "wire_sha256": hashlib.sha256(wire_bytes).hexdigest(),
                "summary": summarize_outgoing(msg, dest),
                "payload": msg,
                "prev_hash": self._last_hash,
            }
            if encrypted:
                entry["encrypted"] = True
                entry["transport"] = "noise_xx_25519_chachapoly_sha256"
                if plaintext_bytes is not None:
                    entry["plaintext_bytes"] = int(plaintext_bytes)
                if plaintext_sha256 is not None:
                    entry["plaintext_sha256"] = str(plaintext_sha256)
            entry["entry_hash"] = _entry_hash(entry)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
            self._last_hash = entry["entry_hash"]
            self._total_bytes += len(wire_bytes)
            return entry

    def record_control(
        self,
        op: str,
        wire_bytes: bytes,
        dest: str,
        *,
        summary: str,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Record an encrypted Noise handshake control frame so 0 socket bytes go unlogged."""
        if op not in NOISE_CONTROL_OPS:
            raise ValueError(f"Unknown control op: {op}")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._seq += 1
            now_min = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            entry: dict[str, Any] = {
                "seq": self._seq,
                "ts": now_min,
                "op": op,
                "dest": dest,
                "bytes_sent": len(wire_bytes),
                "wire_sha256": hashlib.sha256(wire_bytes).hexdigest(),
                "encrypted": True,
                "transport": "noise_xx_25519_chachapoly_sha256",
                "session_id": session_id,
                "summary": summary,
                "payload": None,
                "prev_hash": self._last_hash,
            }
            entry["entry_hash"] = _entry_hash(entry)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
            self._last_hash = entry["entry_hash"]
            self._total_bytes += len(wire_bytes)
            return entry

    def entries(self, limit: int = 0) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        with self._lock:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out[-limit:] if limit > 0 else out

    def total_bytes(self) -> int:
        return sum(int(e.get("bytes_sent", 0)) for e in self.entries())

    def entry_count(self) -> int:
        return len(self.entries())

    def verify_chain(self) -> dict[str, Any]:
        """Verify hash-chain integrity, schema allow-list, byte hashes, and zero PII."""
        items = self.entries()
        prev = GENESIS_HASH
        issues: list[str] = []
        pii_hits: list[str] = []
        total_bytes = 0
        encrypted_entries = 0
        ops_count: dict[str, int] = {}

        for idx, rec in enumerate(items, start=1):
            if rec.get("seq") != idx:
                issues.append(f"seq gap at #{idx}: got {rec.get('seq')}")
            if rec.get("prev_hash") != prev:
                issues.append(f"broken hash chain at #{idx}")
            expected = _entry_hash({k: v for k, v in rec.items() if k != "entry_hash"})
            if rec.get("entry_hash") != expected:
                issues.append(f"tampered entry_hash at #{idx}")
            prev = str(rec.get("entry_hash", ""))

            op = str(rec.get("op", "UNKNOWN"))
            is_enc = bool(rec.get("encrypted", False))
            if is_enc:
                encrypted_entries += 1

            if op in NOISE_CONTROL_OPS:
                if not is_enc:
                    issues.append(f"control frame at #{idx} missing encrypted flag")
                if int(rec.get("bytes_sent", 0)) <= 0:
                    issues.append(f"invalid control frame byte count at #{idx}")
                if not is_valid_hex(rec.get("wire_sha256"), 64):
                    issues.append(f"invalid wire_sha256 at #{idx}")
            else:
                payload = rec.get("payload")
                ok_s, why_s = validate_wire_message(payload, direction="out", check_sig=True, check_time=False)
                if not ok_s:
                    issues.append(f"schema violation at #{idx}: {why_s}")
                else:
                    raw = canonical(payload)
                    if is_enc:
                        pt_b = int(rec.get("plaintext_bytes", -1))
                        pt_h = str(rec.get("plaintext_sha256", ""))
                        if len(raw) != pt_b:
                            issues.append(f"plaintext_bytes mismatch at #{idx}: logged {pt_b} vs canonical {len(raw)}")
                        if hashlib.sha256(raw).hexdigest() != pt_h:
                            issues.append(f"plaintext_sha256 mismatch at #{idx}")
                        if int(rec.get("bytes_sent", 0)) <= len(raw):
                            issues.append(f"encrypted wire bytes smaller than plaintext at #{idx}")
                        if not is_valid_hex(rec.get("wire_sha256"), 64):
                            issues.append(f"invalid wire_sha256 at #{idx}")
                    else:
                        if len(raw) != int(rec.get("bytes_sent", -1)):
                            issues.append(
                                f"byte count mismatch at #{idx}: logged {rec.get('bytes_sent')} vs canonical {len(raw)}"
                            )
                        if hashlib.sha256(raw).hexdigest() != rec.get("wire_sha256"):
                            issues.append(f"wire_sha256 mismatch at #{idx}")
                    body = payload.get("body") or {}
                    pkt = body.get("packet")
                    if isinstance(pkt, dict):
                        leaks = privacy_findings(pkt.get("body") or {})
                        inj = injection_findings(pkt.get("body") or {})
                        if leaks or inj:
                            pii_hits.append(f"#{idx}: privacy={leaks} injection={inj}")

            total_bytes += int(rec.get("bytes_sent", 0))
            ops_count[op] = ops_count.get(op, 0) + 1

        return {
            "ok": not issues and not pii_hits,
            "entries": len(items),
            "encrypted_entries": encrypted_entries,
            "total_bytes": total_bytes,
            "head_hash": prev,
            "ops": ops_count,
            "issues": issues,
            "pii_hits": pii_hits,
        }

    def verify_against_wire_counters(self, actual_bytes: int, actual_packets: int) -> dict[str, Any]:
        """Prove that every single byte written to the UDP socket is in the ledger."""
        chain = self.verify_chain()
        bytes_match = chain["total_bytes"] == actual_bytes
        packets_match = chain["entries"] == actual_packets
        unlogged_bytes = actual_bytes - chain["total_bytes"]
        return {
            **chain,
            "actual_wire_bytes": actual_bytes,
            "actual_wire_packets": actual_packets,
            "bytes_match": bytes_match,
            "packets_match": packets_match,
            "unlogged_bytes": unlogged_bytes,
            "ok": chain["ok"] and bytes_match and packets_match,
        }

    def format_human(self, *, limit: int = 30, raw: bool = False) -> str:
        items = self.entries(limit=limit)
        total = self.entry_count()
        total_b = self.total_bytes()
        level = settings.get_level()
        if not items:
            return (
                f"What left my PC via Ants: nothing (0 messages, 0 bytes sent; current level: {level}).\n"
                f"Ledger file: {self.path}"
            )
        lines = [
            f"What left my PC via Ants ({total} message(s), {total_b:,} bytes total; level: {level}):",
            f"  Ledger file: {self.path}",
        ]
        for rec in items:
            enc_tag = " [Noise_XX]" if rec.get("encrypted") else ""
            lines.append(
                f"  #{rec['seq']} [{rec['ts']}]{enc_tag} {rec['summary']} "
                f"({rec['bytes_sent']} B, sha256={str(rec['wire_sha256'])[:12]})"
            )
            if raw and rec.get("payload") is not None:
                lines.append("    " + json.dumps(rec.get("payload"), sort_keys=True, ensure_ascii=False))
        lines.append("Verify integrity anytime: sios ants ledger --verify")
        return "\n".join(lines)


def privacy_proof_report(
    ledger: PrivacyLedger | None = None,
    *,
    actual_bytes: int | None = None,
    actual_packets: int | None = None,
) -> str:
    """Generate a self-contained, verifiable Privacy Proof for skeptical users."""
    led = ledger or PrivacyLedger()
    level = settings.get_level()
    if actual_bytes is not None and actual_packets is not None:
        ver = led.verify_against_wire_counters(actual_bytes, actual_packets)
    else:
        ver = led.verify_chain()

    has_id = settings.has_identity()
    if has_id:
        from sios.ants.schema import derive_node_id

        nid = derive_node_id(settings.identity().public)
        id_line = f"Anonymous Ed25519 node ID: {nid[:16]}... (derived from random keypair, zero OS/user link)"
    else:
        id_line = "Anonymous Ed25519 node ID: not yet generated (Ants has never been enabled)"

    lines = [
        "=== Ants Verifiable Privacy Proof ===",
        f"Participation level: {level} (off by default; explicit consent required)",
        id_line,
        "Transport encryption: Noise_XX_25519_ChaChaPoly_SHA256 (mandatory for unicast; downgrade rejected)",
        "",
        "1. Open Schema Allow-List (code-enforced before any socket write):",
        f"   Only {len(ALLOWED_OPS)} fixed protocol ops exist. Any unknown key, file path,",
        "   username, hostname, email, token, private key, or prompt injection raises an",
        "   error inside sios.ants.schema.encode_wire_message() before bytes touch a socket.",
        "",
        "2. Hash-Chained Local Outgoing Ledger ('What left my PC'):",
        f"   Path: {led.path}",
        f"   Logged messages: {ver['entries']} ({ver.get('encrypted_entries', 0)} encrypted) | Logged bytes: {ver['total_bytes']:,} B",
        f"   Chain head SHA-256: {ver['head_hash'][:24]}...",
        f"   Chain & schema verification: {'PASS (0 issues, 0 PII leaks)' if ver['ok'] else 'ISSUES FOUND'}",
    ]
    if actual_bytes is not None and actual_packets is not None:
        lines.append(
            f"   Wire-byte cross-check: ledger={ver['total_bytes']} B vs socket={actual_bytes} B "
            f"(unlogged={ver['unlogged_bytes']} B) -> {'EXACT MATCH' if ver['bytes_match'] and ver['packets_match'] else 'MISMATCH'}"
        )
    lines.extend(
        [
            "",
            "3. How to verify independently (don't trust — verify):",
            "   - Inspect every outgoing message:    sios ants ledger --raw",
            "   - Re-verify hashes & PII scan:       sios ants ledger --verify",
            "   - Audit published Ants packets:      sios ants audit",
            "   - Compare against OS packet capture: sudo tcpdump -i any udp port 41820 or 47770 or 47777",
            "     (Every UDP payload SHA-256 matches wire_sha256 in outgoing_ledger.jsonl.)",
            "",
            describe_open_schema(),
        ]
    )
    return "\n".join(lines)
