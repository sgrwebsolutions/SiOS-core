"""Encrypted P2P Ants Hive delta & offline catch-up sync over TCP (ADR 0078).

Provides:
- AuthenticatedPeerChannel: ephemeral X25519 key exchange mutually authenticated
  with each peer's sealed Ed25519 identity key (KeySealManager via ants.signing),
  HKDF-SHA256 directional session keys, ChaCha20-Poly1305 AEAD framing, and
  strict monotonic nonce counters with replay protection.
- SyncPeerReputation: per-peer valid/invalid block accounting with time-based
  decay and immediate poison-peer quarantine on tampered blocks or bad signatures.
- AntsSyncNode: real TCP loopback/LAN delta block sync with bounded chunks,
  full cryptographic block/Merkle/signature verification, atomic progress
  persistence (sios.core.atomic), and seamless mid-sync interruption resume.
- Strict SiOS mode / Ants opt-in gating (fail-closed in local mode or Ants off).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from sios.ants import settings as ants_settings
from sios.ants.blockchain import (
    block_header_bytes,
    compute_block_hash,
    make_genesis_block,
    merkle_root_hex,
    verify_block_structure,
)
from sios.ants.ledger import PrivacyLedger
from sios.ants.signing import Signer, load_or_create, verify_signature
from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.paths import sios_home

MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_CHUNK_SIZE = 32
DEFAULT_CHUNK_SIZE = 8
HANDSHAKE_VERSION = "sios-p2p-v1"
REPUTATION_DECAY_HALF_LIFE_S = 86400.0


class SyncPolicyError(PermissionError):
    """Raised when P2P sync is refused by SiOS mode or Ants opt-in policy."""


class ChannelSecurityError(ValueError):
    """Raised on handshake forgery, AEAD failure, or nonce replay."""


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("peer closed connection")
        buf.extend(chunk)
    return bytes(buf)


def _send_raw_frame(sock: socket.socket, payload: bytes) -> None:
    if len(payload) > MAX_FRAME_BYTES:
        raise ChannelSecurityError("outgoing frame exceeds MAX_FRAME_BYTES")
    sock.sendall(struct.pack("!I", len(payload)) + payload)


def _recv_raw_frame(sock: socket.socket) -> bytes:
    (length,) = struct.unpack("!I", _recv_exact(sock, 4))
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ChannelSecurityError(f"invalid frame length: {length}")
    return _recv_exact(sock, length)


def _derive_directional_keys(
    shared_secret: bytes,
    client_nonce: bytes,
    server_nonce: bytes,
    transcript_hash: bytes,
) -> tuple[bytes, bytes]:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=client_nonce + server_nonce,
        info=b"sios-ants-p2p-chacha20poly1305-v1|" + transcript_hash,
    )
    key_material = hkdf.derive(shared_secret)
    return key_material[:32], key_material[32:]


def _verify_peer_identity(node_id: str, pubkey: str) -> bool:
    if not node_id or not pubkey:
        return False
    expected = hashlib.sha256(pubkey.encode("utf-8")).hexdigest()[:16]
    return node_id == expected


class AuthenticatedPeerChannel:
    """Mutually authenticated X25519 + Ed25519 + HKDF-SHA256 + ChaCha20Poly1305 TCP channel."""

    def __init__(
        self,
        sock: socket.socket,
        tx_key: bytes,
        rx_key: bytes,
        role: str,
        local_node_id: str,
        peer_node_id: str,
        peer_pubkey: str,
    ) -> None:
        self.sock = sock
        self._tx_aead = ChaCha20Poly1305(tx_key)
        self._rx_aead = ChaCha20Poly1305(rx_key)
        self.role = role
        self.local_node_id = local_node_id
        self.peer_node_id = peer_node_id
        self.peer_pubkey = peer_pubkey
        self._tx_prefix = b"C2S!" if role == "client" else b"S2C!"
        self._rx_prefix = b"S2C!" if role == "client" else b"C2S!"
        self._tx_seq = 0
        self._rx_seq = 0

    @classmethod
    def handshake_client(cls, sock: socket.socket, signer: Signer) -> "AuthenticatedPeerChannel":
        eph_priv = X25519PrivateKey.generate()
        eph_pub = eph_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        c_nonce = os.urandom(16)
        c_sig_msg = (
            HANDSHAKE_VERSION.encode("ascii")
            + b"|client|"
            + eph_pub
            + c_nonce
            + signer.node_id.encode("ascii")
        )
        hello = {
            "v": HANDSHAKE_VERSION,
            "role": "client",
            "node_id": signer.node_id,
            "pubkey": signer.public,
            "alg": signer.alg,
            "eph_pub": eph_pub.hex(),
            "nonce": c_nonce.hex(),
            "sig": signer.sign(c_sig_msg),
        }
        _send_raw_frame(sock, json.dumps(hello, sort_keys=True, separators=(",", ":")).encode("utf-8"))

        raw_srv = _recv_raw_frame(sock)
        srv = json.loads(raw_srv.decode("utf-8"))
        if not isinstance(srv, dict) or srv.get("v") != HANDSHAKE_VERSION or srv.get("role") != "server":
            raise ChannelSecurityError("invalid server handshake frame")

        srv_id = str(srv.get("node_id") or "")
        srv_pub = str(srv.get("pubkey") or "")
        srv_alg = str(srv.get("alg") or "")
        if not _verify_peer_identity(srv_id, srv_pub):
            raise ChannelSecurityError("server node_id does not match public key")

        s_eph_pub = bytes.fromhex(str(srv.get("eph_pub") or ""))
        s_nonce = bytes.fromhex(str(srv.get("nonce") or ""))
        s_sig = str(srv.get("sig") or "")
        if len(s_eph_pub) != 32 or len(s_nonce) != 16:
            raise ChannelSecurityError("malformed server ephemeral key or nonce")

        s_sig_msg = (
            HANDSHAKE_VERSION.encode("ascii")
            + b"|server|"
            + s_eph_pub
            + s_nonce
            + c_nonce
            + eph_pub
            + srv_id.encode("ascii")
        )
        if not verify_signature(srv_pub, s_sig_msg, s_sig, srv_alg):
            raise ChannelSecurityError("server Ed25519 handshake signature invalid")

        shared = eph_priv.exchange(X25519PublicKey.from_public_bytes(s_eph_pub))
        transcript_hash = hashlib.sha256(eph_pub + s_eph_pub + c_nonce + s_nonce + signer.node_id.encode("ascii") + srv_id.encode("ascii")).digest()
        c2s_key, s2c_key = _derive_directional_keys(shared, c_nonce, s_nonce, transcript_hash)
        return cls(sock, c2s_key, s2c_key, "client", signer.node_id, srv_id, srv_pub)

    @classmethod
    def handshake_server(cls, sock: socket.socket, signer: Signer) -> "AuthenticatedPeerChannel":
        raw_cli = _recv_raw_frame(sock)
        cli = json.loads(raw_cli.decode("utf-8"))
        if not isinstance(cli, dict) or cli.get("v") != HANDSHAKE_VERSION or cli.get("role") != "client":
            raise ChannelSecurityError("invalid client handshake frame")

        cli_id = str(cli.get("node_id") or "")
        cli_pub = str(cli.get("pubkey") or "")
        cli_alg = str(cli.get("alg") or "")
        if not _verify_peer_identity(cli_id, cli_pub):
            raise ChannelSecurityError("client node_id does not match public key")

        c_eph_pub = bytes.fromhex(str(cli.get("eph_pub") or ""))
        c_nonce = bytes.fromhex(str(cli.get("nonce") or ""))
        c_sig = str(cli.get("sig") or "")
        if len(c_eph_pub) != 32 or len(c_nonce) != 16:
            raise ChannelSecurityError("malformed client ephemeral key or nonce")

        c_sig_msg = (
            HANDSHAKE_VERSION.encode("ascii")
            + b"|client|"
            + c_eph_pub
            + c_nonce
            + cli_id.encode("ascii")
        )
        if not verify_signature(cli_pub, c_sig_msg, c_sig, cli_alg):
            raise ChannelSecurityError("client Ed25519 handshake signature invalid")

        eph_priv = X25519PrivateKey.generate()
        s_eph_pub = eph_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        s_nonce = os.urandom(16)
        s_sig_msg = (
            HANDSHAKE_VERSION.encode("ascii")
            + b"|server|"
            + s_eph_pub
            + s_nonce
            + c_nonce
            + c_eph_pub
            + signer.node_id.encode("ascii")
        )
        reply = {
            "v": HANDSHAKE_VERSION,
            "role": "server",
            "node_id": signer.node_id,
            "pubkey": signer.public,
            "alg": signer.alg,
            "eph_pub": s_eph_pub.hex(),
            "nonce": s_nonce.hex(),
            "sig": signer.sign(s_sig_msg),
        }
        _send_raw_frame(sock, json.dumps(reply, sort_keys=True, separators=(",", ":")).encode("utf-8"))

        shared = eph_priv.exchange(X25519PublicKey.from_public_bytes(c_eph_pub))
        transcript_hash = hashlib.sha256(c_eph_pub + s_eph_pub + c_nonce + s_nonce + cli_id.encode("ascii") + signer.node_id.encode("ascii")).digest()
        c2s_key, s2c_key = _derive_directional_keys(shared, c_nonce, s_nonce, transcript_hash)
        return cls(sock, s2c_key, c2s_key, "server", signer.node_id, cli_id, cli_pub)

    def send_msg(self, obj: dict[str, Any]) -> int:
        seq = self._tx_seq
        self._tx_seq += 1
        nonce = self._tx_prefix + struct.pack("!Q", seq)
        aad = self._tx_prefix + struct.pack("!Q", seq)
        pt = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ct = self._tx_aead.encrypt(nonce, pt, aad)
        wire = struct.pack("!Q", seq) + ct
        _send_raw_frame(self.sock, wire)
        return len(wire)

    def recv_msg(self) -> dict[str, Any]:
        wire = _recv_raw_frame(self.sock)
        if len(wire) < 24:
            raise ChannelSecurityError("encrypted frame too short")
        (seq,) = struct.unpack("!Q", wire[:8])
        if seq != self._rx_seq:
            raise ChannelSecurityError(f"nonce replay or out-of-order frame: got {seq}, expected {self._rx_seq}")
        nonce = self._rx_prefix + struct.pack("!Q", seq)
        aad = self._rx_prefix + struct.pack("!Q", seq)
        try:
            pt = self._rx_aead.decrypt(nonce, wire[8:], aad)
        except InvalidTag as exc:
            raise ChannelSecurityError("ChaCha20-Poly1305 authentication failed") from exc
        self._rx_seq += 1
        data = json.loads(pt.decode("utf-8"))
        if not isinstance(data, dict):
            raise ChannelSecurityError("decrypted payload must be a JSON object")
        return data


@dataclass
class PeerReputationRecord:
    peer_id: str
    valid_blocks: int = 0
    invalid_blocks: int = 0
    score: float = 1.0
    quarantined: bool = False
    quarantine_reason: str = ""
    quarantined_at: float = 0.0
    last_updated: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PeerReputationRecord":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


class SyncPeerReputation:
    """Persistent per-peer reputation with time decay and immediate poison-peer quarantine."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, PeerReputationRecord] = {}
        self._load()

    def _load(self) -> None:
        raw, _ = read_json_with_recovery(self.path, default={})
        if isinstance(raw, dict):
            for pid, entry in raw.items():
                if isinstance(entry, dict):
                    self._records[str(pid)] = PeerReputationRecord.from_dict(entry)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {pid: rec.to_dict() for pid, rec in self._records.items()}
        write_atomic_json(self.path, payload)

    def _apply_decay(self, rec: PeerReputationRecord, now: float) -> None:
        if rec.quarantined or rec.last_updated <= 0.0:
            return
        elapsed = max(0.0, now - rec.last_updated)
        if elapsed <= 0.0:
            return
        factor = 0.5 ** (elapsed / REPUTATION_DECAY_HALF_LIFE_S)
        rec.score = round(1.0 + (rec.score - 1.0) * factor, 4)

    def get(self, peer_id: str, *, now: float | None = None) -> PeerReputationRecord:
        ts = time.time() if now is None else float(now)
        with self._lock:
            rec = self._records.get(peer_id)
            if rec is None:
                rec = PeerReputationRecord(peer_id=peer_id, last_updated=ts)
                self._records[peer_id] = rec
            else:
                self._apply_decay(rec, ts)
            return PeerReputationRecord(**rec.to_dict())

    def is_quarantined(self, peer_id: str) -> bool:
        with self._lock:
            rec = self._records.get(peer_id)
            return bool(rec and rec.quarantined)

    def record_valid(self, peer_id: str, count: int = 1, *, now: float | None = None) -> PeerReputationRecord:
        ts = time.time() if now is None else float(now)
        with self._lock:
            rec = self._records.get(peer_id) or PeerReputationRecord(peer_id=peer_id, last_updated=ts)
            self._apply_decay(rec, ts)
            rec.valid_blocks += max(1, int(count))
            rec.score = round(min(2.0, rec.score + 0.05 * max(1, int(count))), 4)
            rec.last_updated = ts
            self._records[peer_id] = rec
            self._save()
            return PeerReputationRecord(**rec.to_dict())

    def quarantine(self, peer_id: str, reason: str, *, now: float | None = None) -> PeerReputationRecord:
        ts = time.time() if now is None else float(now)
        with self._lock:
            rec = self._records.get(peer_id) or PeerReputationRecord(peer_id=peer_id, last_updated=ts)
            rec.invalid_blocks += 1
            rec.score = 0.0
            rec.quarantined = True
            rec.quarantine_reason = str(reason)
            rec.quarantined_at = ts
            rec.last_updated = ts
            self._records[peer_id] = rec
            self._save()
            return PeerReputationRecord(**rec.to_dict())

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {pid: rec.to_dict() for pid, rec in self._records.items()}


@dataclass
class SyncResult:
    ok: bool
    peer_id: str = ""
    blocks_synced: int = 0
    start_height: int = 0
    end_height: int = 0
    peer_tip_height: int = 0
    resumed: bool = False
    completed: bool = False
    quarantined_peer: str = ""
    reason: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def assert_sync_allowed(*, mode: str | None = None, ants_enabled: bool | None = None) -> None:
    """Fail-closed policy gate: refuse all P2P sync in local mode or when Ants is off."""
    effective_mode = (ants_settings.mode() if mode is None else str(mode)).strip().lower()
    effective_ants = ants_settings.is_joined() if ants_enabled is None else bool(ants_enabled)
    if effective_mode == "local":
        raise SyncPolicyError("Ants P2P sync refused: SiOS is in local mode")
    if not effective_ants:
        raise SyncPolicyError("Ants P2P sync refused: Ants is disabled (opt-in required)")


class AntsSyncNode:
    """Encrypted TCP Ants Hive node with resumable delta block sync & quarantine."""

    def __init__(
        self,
        data_dir: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        mode: str | None = None,
        ants_enabled: bool | None = None,
        signer: Signer | None = None,
        tamper_block_fn: Any = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.host = host
        self.port = int(port)
        self.mode = mode
        self.ants_enabled = ants_enabled
        self.signer = signer or load_or_create(self.data_dir / "sync_identity.json")
        self.node_id = self.signer.node_id
        self.reputation = SyncPeerReputation(self.data_dir / "sync_peers.json")
        self.ledger = PrivacyLedger(self.data_dir / "privacy_ledger.jsonl")
        self._tamper_block_fn = tamper_block_fn

        self._lock = threading.RLock()
        self._chain_path = self.data_dir / "chain.json"
        self._state_path = self.data_dir / "sync_state.json"
        self.chain: list[dict[str, Any]] = self._load_chain()
        self.sync_state: dict[str, Any] = self._load_sync_state()

        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _load_chain(self) -> list[dict[str, Any]]:
        raw, _ = read_json_with_recovery(self._chain_path, default=None)
        if isinstance(raw, list) and raw and isinstance(raw[0], dict) and raw[0].get("height") == 0:
            return raw
        genesis = [make_genesis_block()]
        write_atomic_json(self._chain_path, genesis)
        return genesis

    def _load_sync_state(self) -> dict[str, Any]:
        raw, _ = read_json_with_recovery(self._state_path, default=None)
        tip = self.chain[-1]
        base = {
            "node_id": self.node_id,
            "sync_cursor_height": int(tip["height"]),
            "sync_cursor_hash": str(tip["block_hash"]),
            "last_sync_ts": 0.0,
            "last_peer_id": "",
            "total_blocks_synced": 0,
            "quarantine_events": [],
        }
        if isinstance(raw, dict):
            base.update(raw)
        base["sync_cursor_height"] = int(tip["height"])
        base["sync_cursor_hash"] = str(tip["block_hash"])
        write_atomic_json(self._state_path, base)
        return base

    def _persist_chain_and_state(self) -> None:
        tip = self.chain[-1]
        self.sync_state["sync_cursor_height"] = int(tip["height"])
        self.sync_state["sync_cursor_hash"] = str(tip["block_hash"])
        write_atomic_json(self._chain_path, self.chain)
        write_atomic_json(self._state_path, self.sync_state)

    @property
    def tip_height(self) -> int:
        with self._lock:
            return len(self.chain) - 1

    def append_signed_block(self, txs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Create, sign with sealed Ed25519 key, verify, and atomically append a new block."""
        with self._lock:
            tx_list = list(txs or [])
            prev = self.chain[-1]
            height = int(prev["height"]) + 1
            tx_ids = [str(t.get("tx_id", "")) for t in tx_list]
            block: dict[str, Any] = {
                "height": height,
                "prev_hash": str(prev["block_hash"]),
                "timestamp": round(time.time(), 6),
                "proposer_id": self.node_id,
                "proposer_pubkey": self.signer.public,
                "alg": self.signer.alg,
                "txs": tx_list,
                "tx_merkle_root": merkle_root_hex(tx_ids),
                "attestations": [],
            }
            block["block_hash"] = compute_block_hash(block)
            block["proposer_sig"] = self.signer.sign(block_header_bytes(block))
            ok, reason, _ = verify_block_structure(block, str(prev["block_hash"]), height)
            if not ok:
                raise ValueError(f"failed to construct valid block: {reason}")
            self.chain.append(block)
            self._persist_chain_and_state()
            return block

    def start(self) -> tuple[str, int]:
        assert_sync_allowed(mode=self.mode, ants_enabled=self.ants_enabled)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(16)
        sock.settimeout(0.25)
        self._sock = sock
        self.host, self.port = sock.getsockname()
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _accept_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                conn, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(15.0)
        try:
            assert_sync_allowed(mode=self.mode, ants_enabled=self.ants_enabled)
            ch = AuthenticatedPeerChannel.handshake_server(conn, self.signer)
            if self.reputation.is_quarantined(ch.peer_node_id):
                ch.send_msg({"type": "error", "error": "peer_quarantined"})
                return
            while not self._stop.is_set():
                try:
                    req = ch.recv_msg()
                except EOFError:
                    break
                req_type = str(req.get("type") or "")
                if req_type == "tip":
                    with self._lock:
                        tip = self.chain[-1]
                        ch.send_msg({
                            "type": "tip_reply",
                            "node_id": self.node_id,
                            "height": int(tip["height"]),
                            "tip_hash": str(tip["block_hash"]),
                        })
                elif req_type == "get_blocks":
                    from_h = max(1, int(req.get("from_height", 1)))
                    limit = max(1, min(MAX_CHUNK_SIZE, int(req.get("limit", DEFAULT_CHUNK_SIZE))))
                    with self._lock:
                        tip_h = len(self.chain) - 1
                        chunk = [dict(b) for b in self.chain[from_h : from_h + limit]]
                        has_more = (from_h + len(chunk)) <= tip_h
                    if self._tamper_block_fn is not None:
                        chunk = [self._tamper_block_fn(b) for b in chunk]
                    ch.send_msg({
                        "type": "blocks",
                        "blocks": chunk,
                        "tip_height": tip_h,
                        "has_more": has_more,
                    })
                elif req_type == "bye":
                    ch.send_msg({"type": "bye_ok"})
                    break
                else:
                    ch.send_msg({"type": "error", "error": f"unknown_request:{req_type}"})
        except (OSError, EOFError, ValueError, KeyError, SyncPolicyError, ChannelSecurityError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def sync_from_peer(
        self,
        host: str,
        port: int,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_chunks: int | None = None,
        timeout: float = 10.0,
    ) -> SyncResult:
        """Connect over authenticated encrypted TCP and catch up missing blocks in resumable chunks."""
        assert_sync_allowed(mode=self.mode, ants_enabled=self.ants_enabled)
        bounded_chunk = max(1, min(MAX_CHUNK_SIZE, int(chunk_size)))
        start_height = self.tip_height
        resumed = start_height > 0

        sock = socket.create_connection((host, int(port)), timeout=timeout)
        sock.settimeout(timeout)
        try:
            ch = AuthenticatedPeerChannel.handshake_client(sock, self.signer)
            peer_id = ch.peer_node_id
            if self.reputation.is_quarantined(peer_id):
                return SyncResult(
                    ok=False,
                    peer_id=peer_id,
                    start_height=start_height,
                    end_height=self.tip_height,
                    resumed=resumed,
                    quarantined_peer=peer_id,
                    reason="peer_quarantined",
                )

            ch.send_msg({"type": "tip"})
            tip_reply = ch.recv_msg()
            if tip_reply.get("type") == "error":
                return SyncResult(
                    ok=False,
                    peer_id=peer_id,
                    start_height=start_height,
                    end_height=self.tip_height,
                    resumed=resumed,
                    reason=str(tip_reply.get("error") or "peer_error"),
                )
            peer_tip = int(tip_reply.get("height", 0))
            if peer_tip <= self.tip_height:
                self.sync_state["last_sync_ts"] = round(time.time(), 3)
                self.sync_state["last_peer_id"] = peer_id
                self._persist_chain_and_state()
                ch.send_msg({"type": "bye"})
                return SyncResult(
                    ok=True,
                    peer_id=peer_id,
                    blocks_synced=0,
                    start_height=start_height,
                    end_height=self.tip_height,
                    peer_tip_height=peer_tip,
                    resumed=resumed,
                    completed=True,
                    reason="already_up_to_date",
                )

            synced = 0
            chunks_done = 0
            while self.tip_height < peer_tip:
                if max_chunks is not None and chunks_done >= max_chunks:
                    return SyncResult(
                        ok=True,
                        peer_id=peer_id,
                        blocks_synced=synced,
                        start_height=start_height,
                        end_height=self.tip_height,
                        peer_tip_height=peer_tip,
                        resumed=resumed,
                        completed=False,
                        reason="interrupted_partial_sync",
                    )

                next_height = self.tip_height + 1
                ch.send_msg({"type": "get_blocks", "from_height": next_height, "limit": bounded_chunk})
                resp = ch.recv_msg()
                if resp.get("type") != "blocks":
                    return SyncResult(
                        ok=False,
                        peer_id=peer_id,
                        blocks_synced=synced,
                        start_height=start_height,
                        end_height=self.tip_height,
                        peer_tip_height=peer_tip,
                        resumed=resumed,
                        reason=str(resp.get("error") or "unexpected_response"),
                    )

                blocks = resp.get("blocks")
                if not isinstance(blocks, list) or not blocks:
                    break

                valid_batch: list[dict[str, Any]] = []
                with self._lock:
                    expected_prev = str(self.chain[-1]["block_hash"])
                    expected_h = len(self.chain)
                    for blk in blocks:
                        if not isinstance(blk, dict):
                            self._quarantine_peer(peer_id, "malformed_block_object")
                            return SyncResult(
                                ok=False,
                                peer_id=peer_id,
                                blocks_synced=synced,
                                start_height=start_height,
                                end_height=self.tip_height,
                                peer_tip_height=peer_tip,
                                resumed=resumed,
                                quarantined_peer=peer_id,
                                reason="malformed_block_object",
                            )
                        ok, reason, _mal = verify_block_structure(blk, expected_prev, expected_h)
                        if not ok:
                            self._quarantine_peer(peer_id, reason)
                            return SyncResult(
                                ok=False,
                                peer_id=peer_id,
                                blocks_synced=synced,
                                start_height=start_height,
                                end_height=self.tip_height,
                                peer_tip_height=peer_tip,
                                resumed=resumed,
                                quarantined_peer=peer_id,
                                reason=reason,
                            )
                        valid_batch.append(blk)
                        expected_prev = str(blk["block_hash"])
                        expected_h += 1

                    self.chain.extend(valid_batch)
                    synced += len(valid_batch)
                    self.sync_state["last_sync_ts"] = round(time.time(), 3)
                    self.sync_state["last_peer_id"] = peer_id
                    self.sync_state["total_blocks_synced"] = int(self.sync_state.get("total_blocks_synced", 0)) + len(valid_batch)
                    self._persist_chain_and_state()

                self.reputation.record_valid(peer_id, count=len(valid_batch))
                msg_meta = {"op": "ants_delta_sync", "from_height": next_height, "count": len(valid_batch)}
                wire_meta = json.dumps(msg_meta, sort_keys=True, separators=(",", ":")).encode("utf-8")
                self.ledger.record_outgoing(
                    msg_meta,
                    wire_meta,
                    peer_id,
                    encrypted=True,
                )
                chunks_done += 1

            try:
                ch.send_msg({"type": "bye"})
            except OSError:
                pass

            return SyncResult(
                ok=True,
                peer_id=peer_id,
                blocks_synced=synced,
                start_height=start_height,
                end_height=self.tip_height,
                peer_tip_height=peer_tip,
                resumed=resumed,
                completed=self.tip_height >= peer_tip,
                reason="ok",
            )
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _quarantine_peer(self, peer_id: str, reason: str) -> None:
        self.reputation.quarantine(peer_id, reason)
        events = list(self.sync_state.get("quarantine_events") or [])
        events.append({"ts": round(time.time(), 3), "peer_id": peer_id, "reason": reason})
        self.sync_state["quarantine_events"] = events[-50:]
        self._persist_chain_and_state()


def _ants_sync_dir(base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else sios_home()
    return root / "ants" / "sync"


def _adaptive_live_summary(base_dir: Path | None = None) -> dict[str, Any]:
    """Adaptive verification phase and seal counts for Control Center (read-only)."""
    try:
        from sios.ants import adaptive_live
        from sios.ants.log import HiveLog

        root = Path(base_dir) if base_dir is not None else sios_home()
        log_root = Path(os.environ["SIOS_HIVE_LOG"]).expanduser() if os.environ.get("SIOS_HIVE_LOG") else root / "hive" / "log"
        return adaptive_live.adaptive_status_summary(HiveLog(log_root))
    except Exception:
        return {"adaptive_verification": True, "phase": "unknown", "note": "Adaptive verification status unavailable; nothing is sealed."}


def get_ants_live_status(base_dir: Path | None = None) -> dict[str, Any]:
    """Read-only honest telemetry snapshot for /api/ants/live and CLI."""
    sync_dir = _ants_sync_dir(base_dir)
    chain_raw, _ = read_json_with_recovery(sync_dir / "chain.json", default=[])
    state_raw, _ = read_json_with_recovery(sync_dir / "sync_state.json", default={})
    peers_raw, _ = read_json_with_recovery(sync_dir / "sync_peers.json", default={})

    blocks = chain_raw if isinstance(chain_raw, list) else []
    block_count = len(blocks)
    chain_height = max(0, block_count - 1) if block_count > 0 else 0
    tip_hash = str(blocks[-1].get("block_hash", "")) if blocks and isinstance(blocks[-1], dict) else ""

    peers_map = peers_raw if isinstance(peers_raw, dict) else {}
    known_peers = sorted(peers_map.keys())
    quarantined_peers = sorted(
        pid for pid, rec in peers_map.items() if isinstance(rec, dict) and rec.get("quarantined")
    )

    state = state_raw if isinstance(state_raw, dict) else {}
    effective_mode = ants_settings.mode()
    ants_level = ants_settings.get_level()
    ants_enabled = ants_settings.is_joined() and effective_mode != "local"

    return {
        "ok": True,
        "mode": effective_mode,
        "ants_level": ants_level,
        "ants_enabled": ants_enabled,
        "sync_allowed": ants_enabled,
        "chain_height": chain_height,
        "block_count": block_count,
        "tip_hash": tip_hash,
        "sync_cursor": {
            "height": int(state.get("sync_cursor_height", chain_height)),
            "hash": str(state.get("sync_cursor_hash", tip_hash)),
            "last_sync_ts": float(state.get("last_sync_ts", 0.0)),
            "last_peer_id": str(state.get("last_peer_id", "")),
            "total_blocks_synced": int(state.get("total_blocks_synced", 0)),
        },
        "known_peers_count": len(known_peers),
        "known_peers": known_peers,
        "quarantined_peers_count": len(quarantined_peers),
        "quarantined_peers": quarantined_peers,
        "transport": "x25519+ed25519+hkdf-sha256+chacha20poly1305",
        "adaptive_verification": _adaptive_live_summary(base_dir),
    }
