"""Real asyncio UDP P2P daemon for SiOS Ants (v3).

Features:
  - Mandatory Noise_XX_25519_ChaChaPoly_SHA256 transport encryption over UDP
    with Ed25519 -> X25519 cryptographic identity binding, forward secrecy,
    automatic session rekeying, 64-bit sliding-window replay protection, and
    strict downgrade-attack rejection
  - Serverless Kademlia DHT over UDP (PING, FIND_NODE, FIND_VALUE, STORE, PEX)
  - Zero-config LAN UDP multicast discovery (anonymous signed beacons)
  - Signed seed list + DNS TXT bootstrap + persistent peer cache
  - Serverless NAT traversal: STUN-like observed-address reflection in PONG +
    UDP hole-punch coordination (PUNCH_REQ -> PUNCH_NOTIFY -> simultaneous PING)
  - Strict outgoing schema allow-list + hash-chained PrivacyLedger + exact
    socket byte-counter proof (ledger_bytes == socket_bytes_sent, even when
    encrypted)
  - Per-peer reputation, rate limiting, and auto-banning of malicious peers
  - Local re-sandboxing of incoming recipes/improvements before acceptance
  - Comfort-budget & metered-connection backoff
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import socket
import struct
import time
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from sios.ants.comfort_gate import ComfortGate
from sios.ants.crypto import (
    DEFAULT_REKEY_AFTER_MESSAGES,
    DEFAULT_REKEY_AFTER_SECONDS,
    FRAME_DATA,
    FRAME_HS1,
    FRAME_HS2,
    FRAME_HS3,
    NoiseSession,
    NoiseXXHandshake,
    is_encrypted_frame,
    pack_handshake_frame,
    parse_encrypted_frame,
)
from sios.ants.dht import ALPHA, K_BUCKET_SIZE, KademliaTable, PeerInfo, ProviderStore
from sios.ants.ledger import PrivacyLedger
from sios.ants.relay_circuit import DEFAULT_MAX_CIRCUITS, DEFAULT_RELAY_RATE_BPS, RelayCircuitManager
from sios.ants.reputation import ReputationStore
from sios.ants.schema import (
    MAX_UDP_FRAME_BYTES,
    RECEIVE_ONLY_ALLOWED_OPS,
    decode_wire_message,
    derive_node_id,
    encode_wire_message,
    make_wire_message,
)
from sios.ants.seeds import DEFAULT_MCAST_GROUP, DEFAULT_MCAST_PORT, PeerCache, SeedPeer, resolve_dns_seeds
from sios.ants.verify_incoming import VerificationResult, verify_incoming_packet
from sios.ants.log import HiveLog
from sios.ants.packet import make_packet, packet_id
from sios.ants.signing import Signer


class _UDPProtocol(asyncio.DatagramProtocol):
    def __init__(self, node: "AntsNode") -> None:
        self.node = node
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.node._on_datagram(data, addr)


class _MulticastProtocol(asyncio.DatagramProtocol):
    def __init__(self, node: "AntsNode") -> None:
        self.node = node

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.node._on_multicast_datagram(data, addr)


class AntsNode:
    """One real SiOS Ants P2P node running over asyncio UDP with Noise_XX encryption."""

    def __init__(
        self,
        *,
        signer: Signer | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        level: str = "full",
        os_mode: str = "connected",
        data_dir: Path | None = None,
        comfort_gate: ComfortGate | None = None,
        reputation: ReputationStore | None = None,
        enable_lan_multicast: bool = False,
        mcast_group: str = DEFAULT_MCAST_GROUP,
        mcast_port: int = DEFAULT_MCAST_PORT,
        mcast_iface: str = "127.0.0.1",
        run_goal_sandbox: bool = True,
        require_encryption: bool = True,
        rekey_after_messages: int = DEFAULT_REKEY_AFTER_MESSAGES,
        rekey_after_seconds: float = DEFAULT_REKEY_AFTER_SECONDS,
        enable_relay: bool = False,
        max_relay_circuits: int = DEFAULT_MAX_CIRCUITS,
        relay_rate_bytes_per_sec: float = DEFAULT_RELAY_RATE_BPS,
    ) -> None:
        self.signer = signer or Signer.generate()
        self.node_id = derive_node_id(self.signer.public)
        self.host = host
        self.requested_port = port
        self.port = port
        self.level = level  # "off" | "receive" | "full"
        self.os_mode = os_mode
        self.data_dir = Path(data_dir) if data_dir else Path.home() / ".local" / "share" / "sios" / "ants"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.ledger = PrivacyLedger(self.data_dir / "outgoing_ledger.jsonl")
        self.peer_cache = PeerCache(self.data_dir / "peers.json")
        self.log = HiveLog(self.data_dir / "log")
        self.log.ensure()

        self.table = KademliaTable(self.node_id, k=K_BUCKET_SIZE)
        self.providers = ProviderStore()
        self.reputation = reputation or ReputationStore()
        self.comfort = comfort_gate or ComfortGate(metered_fn=lambda: False)

        self.enable_lan_multicast = enable_lan_multicast
        self.mcast_group = mcast_group
        self.mcast_port = mcast_port
        self.mcast_iface = mcast_iface
        self.run_goal_sandbox = run_goal_sandbox

        # Noise_XX transport encryption state
        self.require_encryption = require_encryption
        self.rekey_after_messages = rekey_after_messages
        self.rekey_after_seconds = rekey_after_seconds
        self._static_x25519 = X25519PrivateKey.generate()
        self._sessions_by_id: dict[bytes, NoiseSession] = {}
        self._sessions_by_addr: dict[tuple[str, int], NoiseSession] = {}
        self._sessions_by_node: dict[str, NoiseSession] = {}
        self._resp_handshakes: dict[bytes, tuple[NoiseXXHandshake, tuple[str, int], float]] = {}
        self._init_hs2_waiters: dict[bytes, asyncio.Future[bytes]] = {}
        self._handshake_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self.downgrade_rejections: int = 0
        self.handshake_failures: int = 0
        self.aead_failures: int = 0

        # Exact wire counters for verifiable privacy ledger proof
        self.wire_bytes_sent: int = 0
        self.wire_packets_sent: int = 0
        self.wire_bytes_received: int = 0
        self.wire_packets_received: int = 0

        # Opt-in zero-knowledge circuit relay (disabled by default)
        self.enable_relay = enable_relay
        self.relay_manager = RelayCircuitManager(
            enabled=enable_relay,
            max_circuits=max_relay_circuits,
            rate_bps=relay_rate_bytes_per_sec,
        )
        # Client-side active relay circuits: circuit_id -> (relay_addr, remote_peer_id)
        self._relay_circuits: dict[str, tuple[tuple[str, int], str]] = {}
        # Known volunteer relays discovered via PONG(relay_capable=True): relay_node_id -> addr
        self.known_relays: dict[str, tuple[str, int]] = {}

        # NAT / observed address learned from peers' PONGs
        self.observed_addr: tuple[str, int] | None = None
        self.punch_events: list[tuple[str, str, int]] = []

        # Local content store (packet_id -> signed packet dict)
        self.packets: dict[str, dict[str, Any]] = {}
        self.rejected_packets: list[dict[str, Any]] = []
        self._load_existing_packets()

        # Runtime state
        self._protocol: _UDPProtocol | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._mcast_transport: asyncio.DatagramTransport | None = None
        self._pending: dict[str, asyncio.Future[tuple[dict[str, Any], tuple[str, int]]]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._started = False

    def _load_existing_packets(self) -> None:
        for _, pkt in self.log.packets():
            try:
                self.packets[packet_id(pkt)] = pkt
            except Exception:
                pass

    @property
    def addr(self) -> tuple[str, int]:
        return (self.host, self.port)

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def start(self) -> None:
        """Start UDP socket (and optional LAN multicast). Does NOTHING if level=='off'."""
        if self._started:
            return
        if self.level == "off" or self.os_mode == "local":
            # Strictly 0 sockets, 0 bytes when Ants is off or in local mode.
            return
        loop = asyncio.get_running_loop()
        transport, protocol = await loop.create_datagram_endpoint(
            lambda: _UDPProtocol(self),
            local_addr=(self.host, self.requested_port),
        )
        self._transport = transport
        self._protocol = protocol
        sock = transport.get_extra_info("socket")
        if sock is not None:
            self.port = int(sock.getsockname()[1])

        if self.enable_lan_multicast:
            await self._start_multicast(loop)

        self._started = True

    async def _start_multicast(self, loop: asyncio.AbstractEventLoop) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind(("", self.mcast_port))
        mreq = struct.pack("4s4s", socket.inet_aton(self.mcast_group), socket.inet_aton(self.mcast_iface))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        sock.setblocking(False)
        m_transport, _ = await loop.create_datagram_endpoint(
            lambda: _MulticastProtocol(self),
            sock=sock,
        )
        self._mcast_transport = m_transport

    async def stop(self) -> None:
        """Persist peer cache and close sockets cleanly."""
        if self.table.peer_count() > 0:
            self.peer_cache.save(self.table.all_peers())
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        for fut in list(self._init_hs2_waiters.values()):
            if not fut.done():
                fut.cancel()
        self._init_hs2_waiters.clear()
        self._resp_handshakes.clear()
        if self._mcast_transport is not None:
            self._mcast_transport.close()
            self._mcast_transport = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._started = False

    # ------------------------------------------------------------ Noise_XX session management

    def get_session(self, addr: tuple[str, int]) -> NoiseSession | None:
        return self._sessions_by_addr.get(addr)

    def _register_session(self, session: NoiseSession, addr: tuple[str, int]) -> None:
        self._sessions_by_id[session.session_id] = session
        self._sessions_by_addr[addr] = session
        self._sessions_by_node[session.peer_node_id] = session

    def _send_via_relay_circuit(self, virtual_dest: tuple[str, int], raw_ant3_frame: bytes) -> bool:
        cid = virtual_dest[0].split("relay:", 1)[1]
        entry = self._relay_circuits.get(cid)
        if entry is None:
            return False
        relay_addr, _remote_id = entry
        frame_b64 = base64.b64encode(raw_ant3_frame).decode("ascii")
        sent = self._send_wire("RELAY_DATA", {"circuit_id": cid, "frame_b64": frame_b64}, relay_addr)
        return sent is not None

    def _send_control_frame(
        self,
        op: str,
        frame_bytes: bytes,
        dest: tuple[str, int],
        *,
        summary: str,
        session_id: bytes,
    ) -> bool:
        """Send an encrypted Noise handshake control frame through the audited choke-point."""
        if not self._started or self._transport is None:
            return False
        if self.level == "off" or self.os_mode == "local":
            return False
        if dest[0].startswith("relay:"):
            return self._send_via_relay_circuit(dest, frame_bytes)
        if not self.comfort.consume_bandwidth(len(frame_bytes)):
            return False
        dest_label = f"{dest[0]}:{dest[1]}"
        self.ledger.record_control(op, frame_bytes, dest_label, summary=summary, session_id=session_id.hex())
        self._transport.sendto(frame_bytes, dest)
        self.wire_bytes_sent += len(frame_bytes)
        self.wire_packets_sent += 1
        return True

    async def ensure_session(self, dest: tuple[str, int], *, timeout: float = 1.5) -> NoiseSession | None:
        """Ensure an authenticated, forward-secret Noise_XX session exists with dest."""
        if not self._started or self._transport is None:
            return None
        existing = self._sessions_by_addr.get(dest)
        if existing is not None:
            return existing

        lock = self._handshake_locks.setdefault(dest, asyncio.Lock())
        async with lock:
            existing = self._sessions_by_addr.get(dest)
            if existing is not None:
                return existing

            hs = NoiseXXHandshake(
                initiator=True,
                signer=self.signer,
                static_priv=self._static_x25519,
                rekey_after_messages=self.rekey_after_messages,
                rekey_after_seconds=self.rekey_after_seconds,
            )
            msg1 = hs.write_msg1()
            frame1 = pack_handshake_frame(FRAME_HS1, hs.session_id, msg1)
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[bytes] = loop.create_future()
            self._init_hs2_waiters[hs.session_id] = fut
            try:
                sent = self._send_control_frame(
                    "NOISE_HS_1",
                    frame1,
                    dest,
                    summary=f"Initiated Noise_XX encrypted handshake with {dest[0]}:{dest[1]}",
                    session_id=hs.session_id,
                )
                if not sent:
                    return None
                msg2 = await asyncio.wait_for(fut, timeout=timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                return None
            finally:
                self._init_hs2_waiters.pop(hs.session_id, None)

            ok, err = hs.read_msg2(msg2)
            if not ok:
                self.handshake_failures += 1
                self.reputation.penalize(f"{dest[0]}:{dest[1]}", "bad_handshake")
                return None
            if hs.peer_node_id == self.node_id or self.reputation.is_banned(hs.peer_node_id):
                return None

            msg3, session = hs.write_msg3()
            frame3 = pack_handshake_frame(FRAME_HS3, hs.session_id, msg3)
            sent3 = self._send_control_frame(
                "NOISE_HS_3",
                frame3,
                dest,
                summary=f"Completed Noise_XX mutual authentication with {dest[0]}:{dest[1]}",
                session_id=hs.session_id,
            )
            if not sent3:
                return None
            self._register_session(session, dest)
            return session

    def _prune_stale_handshakes(self) -> None:
        now = time.monotonic()
        stale = [sid for sid, (_, _, ts) in self._resp_handshakes.items() if now - ts > 15.0]
        for sid in stale:
            self._resp_handshakes.pop(sid, None)

    # ------------------------------------------------------------ sending (single audited choke-point)

    def _send_wire(
        self,
        op: str,
        body: dict[str, Any],
        dest: tuple[str, int],
        *,
        is_multicast: bool = False,
    ) -> dict[str, Any] | None:
        """THE single choke-point for all outgoing application messages.

        Enforces: level gate -> schema allow-list -> Ed25519 sign ->
        Noise_XX encryption (mandatory for unicast) -> bandwidth cap ->
        PrivacyLedger record (plaintext + exact wire bytes) -> socket send ->
        exact byte counter increment.
        """
        if not self._started or self._transport is None:
            return None
        if self.level == "off" or self.os_mode == "local":
            return None
        if self.level == "receive" and op not in RECEIVE_ONLY_ALLOWED_OPS:
            return None

        msg = make_wire_message(self.signer, op, body)
        plain_raw = encode_wire_message(msg)

        if is_multicast:
            if not self.comfort.consume_bandwidth(len(plain_raw)):
                return None
            dest_label = f"multicast:{dest[0]}:{dest[1]}"
            self.ledger.record_outgoing(msg, plain_raw, dest_label, encrypted=False)
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.mcast_iface))
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                tx.sendto(plain_raw, dest)
            finally:
                tx.close()
            self.wire_bytes_sent += len(plain_raw)
            self.wire_packets_sent += 1
            return msg

        if self.require_encryption:
            session = self._sessions_by_addr.get(dest)
            if session is None:
                return None
            wire_raw = session.encrypt_frame(plain_raw)
            if dest[0].startswith("relay:"):
                return msg if self._send_via_relay_circuit(dest, wire_raw) else None
            if not self.comfort.consume_bandwidth(len(wire_raw)):
                return None
            dest_label = f"{dest[0]}:{dest[1]}"
            self.ledger.record_outgoing(
                msg,
                wire_raw,
                dest_label,
                encrypted=True,
                plaintext_bytes=len(plain_raw),
                plaintext_sha256=hashlib.sha256(plain_raw).hexdigest(),
            )
            self._transport.sendto(wire_raw, dest)
            self.wire_bytes_sent += len(wire_raw)
            self.wire_packets_sent += 1
            return msg

        # Legacy unencrypted mode (only when require_encryption=False explicitly)
        if not self.comfort.consume_bandwidth(len(plain_raw)):
            return None
        dest_label = f"{dest[0]}:{dest[1]}"
        self.ledger.record_outgoing(msg, plain_raw, dest_label, encrypted=False)
        self._transport.sendto(plain_raw, dest)
        self.wire_bytes_sent += len(plain_raw)
        self.wire_packets_sent += 1
        return msg

    async def send_rpc(
        self,
        op: str,
        body: dict[str, Any],
        dest: tuple[str, int],
        *,
        timeout: float = 1.5,
    ) -> tuple[dict[str, Any], tuple[str, int]] | None:
        """Establish Noise_XX session if needed, send RPC, and await correlated reply."""
        if self.require_encryption:
            sess = await self.ensure_session(dest, timeout=timeout)
            if sess is None:
                return None
        msg = self._send_wire(op, body, dest)
        if msg is None:
            return None
        nonce = msg["nonce"]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[dict[str, Any], tuple[str, int]]] = loop.create_future()
        self._pending[nonce] = fut
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return None
        finally:
            self._pending.pop(nonce, None)

    # ------------------------------------------------------------ receiving

    def _on_multicast_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self._started:
            return
        msg, err = decode_wire_message(data)
        if msg is None or msg.get("op") != "LAN_BEACON":
            return
        sender_id = msg["sender_id"]
        if sender_id == self.node_id:
            return
        listen_port = int(msg["body"]["listen_port"])
        peer = PeerInfo(node_id=sender_id, ip=addr[0], port=listen_port)
        self.table.update(peer)

    def _on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        self.wire_bytes_received += len(data)
        self.wire_packets_received += 1
        ip_key = f"{addr[0]}:{addr[1]}"

        if self.reputation.is_banned(ip_key):
            return
        if not self.reputation.allow_rate(ip_key):
            return
        if len(data) > MAX_UDP_FRAME_BYTES:
            self.reputation.penalize(ip_key, "oversized_frame")
            return

        if is_encrypted_frame(data):
            self._handle_encrypted_datagram(data, addr, ip_key)
            return

        if self.require_encryption:
            # Strict downgrade-attack rejection: plaintext unicast is forbidden.
            self.downgrade_rejections += 1
            self.reputation.penalize(ip_key, "encryption_downgrade")
            return

        self._handle_plaintext_message(data, addr, ip_key, bound_node_id=None)

    def _handle_encrypted_datagram(self, data: bytes, addr: tuple[str, int], ip_key: str) -> None:
        parsed, perr = parse_encrypted_frame(data)
        if parsed is None:
            self.handshake_failures += 1
            self.reputation.penalize(ip_key, "bad_handshake")
            return

        if parsed.frame_type == FRAME_HS1:
            self._prune_stale_handshakes()
            hs = NoiseXXHandshake(
                initiator=False,
                signer=self.signer,
                static_priv=self._static_x25519,
                session_id=parsed.session_id,
                rekey_after_messages=self.rekey_after_messages,
                rekey_after_seconds=self.rekey_after_seconds,
            )
            ok, _ = hs.read_msg1(parsed.payload)
            if not ok:
                self.handshake_failures += 1
                self.reputation.penalize(ip_key, "bad_handshake")
                return
            msg2 = hs.write_msg2()
            frame2 = pack_handshake_frame(FRAME_HS2, parsed.session_id, msg2)
            self._resp_handshakes[parsed.session_id] = (hs, addr, time.monotonic())
            self._send_control_frame(
                "NOISE_HS_2",
                frame2,
                addr,
                summary=f"Responded to Noise_XX handshake from {addr[0]}:{addr[1]}",
                session_id=parsed.session_id,
            )
            return

        if parsed.frame_type == FRAME_HS2:
            fut = self._init_hs2_waiters.get(parsed.session_id)
            if fut is not None and not fut.done():
                fut.set_result(parsed.payload)
            return

        if parsed.frame_type == FRAME_HS3:
            entry = self._resp_handshakes.pop(parsed.session_id, None)
            if entry is None:
                self.handshake_failures += 1
                self.reputation.penalize(ip_key, "bad_handshake")
                return
            hs, _orig_addr, _ts = entry
            session, serr = hs.read_msg3(parsed.payload)
            if session is None:
                self.handshake_failures += 1
                self.reputation.penalize(ip_key, "bad_handshake")
                return
            if session.peer_node_id == self.node_id or self.reputation.is_banned(session.peer_node_id):
                return
            self._register_session(session, addr)
            return

        if parsed.frame_type == FRAME_DATA:
            session = self._sessions_by_id.get(parsed.session_id)
            if session is None:
                self.aead_failures += 1
                self.reputation.penalize(ip_key, "bad_aead")
                return
            pt, derr = session.decrypt_frame(data)
            if pt is None:
                self.aead_failures += 1
                if "replayed" in derr:
                    self.reputation.penalize(ip_key, "replay_frame")
                else:
                    self.reputation.penalize(ip_key, "bad_aead")
                return
            # Update session address mapping on authenticated traffic (handles NAT rebind)
            self._sessions_by_addr[addr] = session
            self._handle_plaintext_message(pt, addr, ip_key, bound_node_id=session.peer_node_id)

    def _handle_plaintext_message(
        self,
        data: bytes,
        addr: tuple[str, int],
        ip_key: str,
        *,
        bound_node_id: str | None,
    ) -> None:
        msg, err = decode_wire_message(data)
        if msg is None:
            if "signature" in err:
                self.reputation.penalize(ip_key, "bad_signature")
            elif "sender_id" in err:
                self.reputation.penalize(ip_key, "node_id_mismatch")
            elif "UTF-8 JSON" in err:
                self.reputation.penalize(ip_key, "malformed_json")
            elif "replay" in err:
                self.reputation.penalize(ip_key, "replay_or_stale")
            else:
                self.reputation.penalize(ip_key, "schema_violation")
            return

        sender_id = msg["sender_id"]
        if bound_node_id is not None and sender_id != bound_node_id:
            # Prevent cross-session identity spoofing
            self.reputation.penalize(ip_key, "node_id_mismatch")
            return
        if sender_id == self.node_id:
            return
        if self.reputation.is_banned(sender_id):
            return

        # Learn/refresh sender in DHT table (only real IP:port, not virtual relay circuits)
        is_relayed = addr[0].startswith("relay:")
        if not is_relayed:
            self.table.update(PeerInfo(node_id=sender_id, ip=addr[0], port=addr[1]))
        self.reputation.reward(sender_id, "valid_message")

        body = msg["body"]
        reply_to = body.get("reply_to")
        if isinstance(reply_to, str) and reply_to in self._pending:
            fut = self._pending[reply_to]
            if not fut.done():
                fut.set_result((msg, addr))

        op = msg["op"]
        if op == "PING":
            pong_body: dict[str, Any] = {
                "reply_to": msg["nonce"],
                "level_cap": "full" if self.level == "full" else "receive",
                "relay_capable": bool(self.enable_relay),
            }
            if not is_relayed:
                pong_body["observed_ip"] = addr[0]
                pong_body["observed_port"] = addr[1]
            self._send_wire("PONG", pong_body, addr)
        elif op == "PONG":
            if "observed_ip" in body and "observed_port" in body:
                self.observed_addr = (str(body["observed_ip"]), int(body["observed_port"]))
            if body.get("relay_capable") and not is_relayed:
                self.known_relays[sender_id] = addr
            self.reputation.reward(sender_id, "valid_pong")
        elif op == "FIND_NODE":
            if self.level == "full":
                k = int(body.get("k", K_BUCKET_SIZE))
                peers = self.table.closest(body["target_id"], k=k, exclude={sender_id})
                self._send_wire("NODES", {"reply_to": msg["nonce"], "peers": [p.to_wire() for p in peers]}, addr)
        elif op == "FIND_VALUE":
            if self.level == "full":
                key = body["key"]
                k = int(body.get("k", K_BUCKET_SIZE))
                if key in self.packets:
                    pkt = self.packets[key]
                    self._send_wire(
                        "VALUE",
                        {"reply_to": msg["nonce"], "key": key, "found": True, "packet": pkt},
                        addr,
                    )
                else:
                    provs = self.providers.get(key)
                    if provs:
                        self._send_wire(
                            "VALUE",
                            {
                                "reply_to": msg["nonce"],
                                "key": key,
                                "found": True,
                                "providers": [p.to_wire() for p in provs[:k]],
                            },
                            addr,
                        )
                    else:
                        peers = self.table.closest(key[:40], k=k, exclude={sender_id})
                        self._send_wire(
                            "VALUE",
                            {"reply_to": msg["nonce"], "key": key, "found": False, "peers": [p.to_wire() for p in peers]},
                            addr,
                        )
        elif op == "STORE":
            if self.level == "full":
                prov_peer = PeerInfo(node_id=sender_id, ip=addr[0], port=int(body["provider_port"]))
                self.providers.put(body["key"], body["packet_type"], body["tier"], prov_peer)
                self._send_wire("STORE_ACK", {"reply_to": msg["nonce"], "key": body["key"], "stored": True}, addr)
        elif op == "PEX_REQ":
            if self.level == "full":
                mp = int(body.get("max_peers", 12))
                peers = self.table.sample_peers(mp, exclude={sender_id})
                self._send_wire("PEX_RESP", {"reply_to": msg["nonce"], "peers": [p.to_wire() for p in peers]}, addr)
        elif op == "GET_INV":
            if self.level == "full":
                mi = int(body.get("max_ids", 32))
                pids = list(self.packets.keys())[-mi:]
                entries = self.log.entries()
                head = str(entries[-1].get("entry_hash", "")) if entries else ""
                self._send_wire(
                    "INV",
                    {"reply_to": msg["nonce"], "packet_ids": pids, "head_hash": head, "entry_count": len(entries)},
                    addr,
                )
        elif op == "GET_PACKET":
            if self.level == "full":
                pid = body["packet_id"]
                pkt = self.packets.get(pid)
                if pkt is not None:
                    self._send_wire("PACKET", {"reply_to": msg["nonce"], "packet_id": pid, "found": True, "packet": pkt}, addr)
                else:
                    self._send_wire("PACKET", {"reply_to": msg["nonce"], "packet_id": pid, "found": False}, addr)
        elif op == "PUNCH_REQ":
            if self.level == "full":
                target = self.table.get(body["target_id"])
                if target is not None:
                    self._send_wire(
                        "PUNCH_NOTIFY",
                        {"peer_id": sender_id, "peer_ip": addr[0], "peer_port": addr[1]},
                        target.addr,
                    )
        elif op == "PUNCH_NOTIFY":
            peer_id = body["peer_id"]
            peer_ip = body["peer_ip"]
            peer_port = int(body["peer_port"])
            self.punch_events.append((peer_id, peer_ip, peer_port))
            # Immediately initiate an encrypted UDP PING to punch through our NAT
            self._spawn_bg(self.ping((peer_ip, peer_port), timeout=1.0))
        elif op == "RELAY_REGISTER":
            ttl_req = body.get("ttl")
            accepted, ttl, reason = self.relay_manager.register(sender_id, addr, ttl=ttl_req)
            self._send_wire(
                "RELAY_REGISTERED",
                {"reply_to": msg["nonce"], "accepted": accepted, "ttl": ttl, "reason": reason},
                addr,
            )
        elif op == "RELAY_CONNECT":
            target_id = body["target_id"]
            circ, reason = self.relay_manager.open_circuit(sender_id, addr, target_id)
            if circ is None:
                self._send_wire(
                    "RELAY_ACCEPTED",
                    {
                        "reply_to": msg["nonce"],
                        "accepted": False,
                        "circuit_id": "",
                        "target_id": target_id,
                        "reason": reason,
                    },
                    addr,
                )
            else:
                self._send_wire(
                    "RELAY_INCOMING",
                    {"circuit_id": circ.circuit_id, "peer_id": sender_id},
                    circ.peer_b_addr,
                )
                self._send_wire(
                    "RELAY_ACCEPTED",
                    {
                        "reply_to": msg["nonce"],
                        "accepted": True,
                        "circuit_id": circ.circuit_id,
                        "target_id": target_id,
                        "reason": "ok",
                    },
                    addr,
                )
        elif op == "RELAY_INCOMING":
            cid = body["circuit_id"]
            peer_id = body["peer_id"]
            self._relay_circuits[cid] = (addr, peer_id)
        elif op == "RELAY_DATA":
            cid = body["circuit_id"]
            frame_b64 = body["frame_b64"]
            if cid in self._relay_circuits:
                # We are one endpoint of this circuit: unwrap E2E Noise_XX frame!
                try:
                    inner = base64.b64decode(frame_b64.encode("ascii"), validate=True)
                except Exception:
                    return
                vaddr = (f"relay:{cid}", 0)
                self._handle_encrypted_datagram(inner, vaddr, f"relay:{cid}")
            elif self.enable_relay:
                # We are the opt-in volunteer relay: validate & forward opaque ANT3 ciphertext
                dest_ep, rerr = self.relay_manager.validate_and_route_frame(cid, sender_id, frame_b64)
                if dest_ep is None:
                    if "plaintext" in rerr or "rate limit" in rerr:
                        self.reputation.penalize(sender_id, "relay_abuse")
                    return
                _target_id, target_addr = dest_ep
                self._send_wire("RELAY_DATA", {"circuit_id": cid, "frame_b64": frame_b64}, target_addr)

    # ------------------------------------------------------------ high-level P2P operations

    def announce_lan(self) -> bool:
        """Broadcast an anonymous signed LAN discovery beacon via UDP multicast."""
        if not self._started or not self.enable_lan_multicast:
            return False
        if self.level != "full":
            return False
        msg = self._send_wire(
            "LAN_BEACON",
            {"listen_port": self.port, "proto": "sios-ants-v3"},
            (self.mcast_group, self.mcast_port),
            is_multicast=True,
        )
        return msg is not None

    async def ping(self, addr: tuple[str, int], *, timeout: float = 1.0) -> PeerInfo | None:
        t0 = time.monotonic()
        res = await self.send_rpc(
            "PING",
            {"level_cap": "full" if self.level == "full" else "receive"},
            addr,
            timeout=timeout,
        )
        if res is None:
            return None
        msg, raddr = res
        rtt_ms = (time.monotonic() - t0) * 1000.0
        peer = PeerInfo(node_id=msg["sender_id"], ip=raddr[0], port=raddr[1], rtt_ms=rtt_ms)
        self.table.update(peer)
        return peer

    async def iterative_find_node(self, target_id: str, *, rounds: int = 3, timeout: float = 1.0) -> list[PeerInfo]:
        """Kademlia iterative FIND_NODE lookup."""
        queried: set[str] = set()
        for _ in range(rounds):
            candidates = [p for p in self.table.closest(target_id, k=K_BUCKET_SIZE) if p.node_id not in queried][:ALPHA]
            if not candidates:
                break
            tasks = [
                self.send_rpc("FIND_NODE", {"target_id": target_id, "k": K_BUCKET_SIZE}, p.addr, timeout=timeout)
                for p in candidates
            ]
            for p in candidates:
                queried.add(p.node_id)
            results = await asyncio.gather(*tasks)
            discovered = 0
            for p, res in zip(candidates, results):
                if res is None:
                    self.table.mark_failed(p.node_id)
                    continue
                msg, _ = res
                for pd in msg["body"].get("peers") or []:
                    if pd["node_id"] != self.node_id:
                        if self.table.get(pd["node_id"]) is None:
                            discovered += 1
                        self.table.update(PeerInfo.from_dict(pd))
            if discovered == 0 and len(queried) >= K_BUCKET_SIZE:
                break
        return self.table.closest(target_id, k=K_BUCKET_SIZE)

    async def peer_exchange(self, *, max_peers: int = 12, timeout: float = 1.0) -> int:
        """Ask a sample of known peers for their peers (PEX)."""
        targets = self.table.sample_peers(ALPHA)
        if not targets:
            return 0
        tasks = [self.send_rpc("PEX_REQ", {"max_peers": max_peers}, p.addr, timeout=timeout) for p in targets]
        results = await asyncio.gather(*tasks)
        added = 0
        for p, res in zip(targets, results):
            if res is None:
                self.table.mark_failed(p.node_id)
                continue
            msg, _ = res
            for pd in msg["body"].get("peers") or []:
                if pd["node_id"] != self.node_id and self.table.get(pd["node_id"]) is None:
                    self.table.update(PeerInfo.from_dict(pd))
                    added += 1
        return added

    async def bootstrap(
        self,
        *,
        seeds: list[SeedPeer] | list[tuple[str, int]] | None = None,
        dns_seeds: list[str] | None = None,
        dns_resolver: Any = None,
        use_cache: bool = True,
        timeout: float = 1.0,
    ) -> dict[str, Any]:
        """Multi-layer zero-server bootstrap: peer cache -> LAN multicast -> DNS TXT -> signed seeds -> Kademlia + PEX."""
        if not self._started:
            return {"bootstrapped": False, "peers": 0, "reason": "node not started (level off or local mode)"}

        cached_hits = 0
        if use_cache:
            for cp in self.peer_cache.load():
                if cp.node_id != self.node_id:
                    p = await self.ping(cp.addr, timeout=timeout)
                    if p is not None:
                        cached_hits += 1

        if self.enable_lan_multicast and self.level == "full":
            self.announce_lan()
            await asyncio.sleep(0.05)

        dns_hits = 0
        if dns_seeds and self.os_mode != "local":
            for ds in resolve_dns_seeds(dns_seeds, resolver=dns_resolver, timeout=timeout):
                addr = (ds.host, ds.port)
                if addr == self.addr:
                    continue
                p = await self.ping(addr, timeout=timeout)
                if p is not None:
                    dns_hits += 1

        seed_hits = 0
        if seeds:
            for s in seeds:
                addr = (s.host, s.port) if isinstance(s, SeedPeer) else (str(s[0]), int(s[1]))
                if addr == self.addr:
                    continue
                p = await self.ping(addr, timeout=timeout)
                if p is not None:
                    seed_hits += 1

        if self.table.peer_count() > 0:
            await self.iterative_find_node(self.node_id, rounds=3, timeout=timeout)
            await self.peer_exchange(timeout=timeout)
            self.peer_cache.save(self.table.all_peers())

        return {
            "bootstrapped": self.table.peer_count() > 0,
            "peers": self.table.peer_count(),
            "cached_hits": cached_hits,
            "dns_hits": dns_hits,
            "seed_hits": seed_hits,
            "observed_addr": self.observed_addr,
        }

    async def publish_packet(self, packet: dict[str, Any], *, timeout: float = 1.0) -> dict[str, Any]:
        """Publish a signed Ants packet to local store and announce it to closest DHT peers."""
        if self.level != "full":
            return {"published": False, "reason": f"level is {self.level} (full required)"}
        pid = packet_id(packet)
        res = verify_incoming_packet(
            packet,
            peer_key=self.node_id,
            reputation=None,
            run_goal_sandbox=self.run_goal_sandbox,
        )
        if not res.accepted:
            return {"published": False, "reason": res.reason}
        if pid not in self.packets:
            self.packets[pid] = packet
            self.log.append(packet)

        closest = self.table.closest(pid[:40], k=min(8, K_BUCKET_SIZE))
        acked = 0
        for peer in closest:
            r = await self.send_rpc(
                "STORE",
                {
                    "key": pid,
                    "packet_type": str(packet["type"]),
                    "tier": str(packet["tier"]),
                    "provider_port": self.port,
                },
                peer.addr,
                timeout=timeout,
            )
            if r is not None and r[0]["body"].get("stored"):
                acked += 1
        return {"published": True, "packet_id": pid, "dht_acks": acked}

    async def fetch_packet(self, pid: str, *, timeout: float = 1.0) -> VerificationResult | None:
        """Look up a packet by content-addressed SHA-256 ID via DHT and verify locally."""
        if pid in self.packets:
            return VerificationResult(True, pid, str(self.packets[pid].get("type", "")), "already stored locally")

        candidates = self.table.closest(pid[:40], k=ALPHA)
        for peer in candidates:
            res = await self.send_rpc("FIND_VALUE", {"key": pid, "k": K_BUCKET_SIZE}, peer.addr, timeout=timeout)
            if res is None:
                self.table.mark_failed(peer.node_id)
                continue
            msg, _ = res
            body = msg["body"]
            if body.get("found") and body.get("packet"):
                return self._accept_incoming_packet(body["packet"], msg["sender_id"], peer_ip=peer.addr[0])
            if body.get("found") and body.get("providers"):
                for prov in body["providers"]:
                    pr = await self.send_rpc("GET_PACKET", {"packet_id": pid}, (prov["ip"], int(prov["port"])), timeout=timeout)
                    if pr is not None and pr[0]["body"].get("found"):
                        return self._accept_incoming_packet(pr[0]["body"]["packet"], pr[0]["sender_id"], peer_ip=prov["ip"])
        return None

    def _accept_incoming_packet(self, packet: dict[str, Any], peer_key: str, *, peer_ip: str = "") -> VerificationResult:
        vr = verify_incoming_packet(
            packet,
            peer_key=peer_key,
            reputation=self.reputation,
            run_goal_sandbox=self.run_goal_sandbox,
        )
        if vr.accepted:
            if vr.packet_id not in self.packets:
                self.packets[vr.packet_id] = packet
                self.log.append(packet)
            if peer_ip:
                from sios.ants.adaptive_live import record_peer_observation

                record_peer_observation(self.log.root, str(packet.get("author_id", "")), peer_ip)
        else:
            self.rejected_packets.append({"peer": peer_key, "packet_id": vr.packet_id, "reason": vr.reason})
        return vr

    async def sync_once(self, *, force: bool = False, timeout: float = 1.0) -> dict[str, Any]:
        """Run one comfort-gated gossip inventory sync round with peers."""
        if not self._started:
            return {"synced": False, "reason": "node not started", "fetched": 0, "rejected": 0}
        if not force:
            ok, why = self.comfort.allow_background_sync(level=self.level, os_mode=self.os_mode)
            if not ok:
                return {"synced": False, "reason": why, "fetched": 0, "rejected": 0}

        peers = self.table.sample_peers(max(ALPHA, 4))
        fetched = 0
        rejected = 0
        for peer in peers:
            inv_res = await self.send_rpc("GET_INV", {"max_ids": 32}, peer.addr, timeout=timeout)
            if inv_res is None:
                self.table.mark_failed(peer.node_id)
                continue
            inv_msg, _ = inv_res
            for pid in inv_msg["body"].get("packet_ids") or []:
                if pid in self.packets:
                    continue
                pkt_res = await self.send_rpc("GET_PACKET", {"packet_id": pid}, peer.addr, timeout=timeout)
                if pkt_res is None:
                    continue
                pkt_msg, _ = pkt_res
                if pkt_msg["body"].get("found") and pkt_msg["body"].get("packet"):
                    vr = self._accept_incoming_packet(pkt_msg["body"]["packet"], pkt_msg["sender_id"], peer_ip=peer.addr[0])
                    if vr.accepted:
                        fetched += 1
                    else:
                        rejected += 1
        return {"synced": True, "reason": "ok", "fetched": fetched, "rejected": rejected}

    async def coordinate_hole_punch(self, relay_addr: tuple[str, int], target_node_id: str, target_addr: tuple[str, int]) -> bool:
        """Ask mutually known peer to notify target, then send simultaneous encrypted UDP PING."""
        if not self._started:
            return False
        if self.require_encryption:
            if await self.ensure_session(relay_addr, timeout=1.0) is None:
                return False
        self._send_wire("PUNCH_REQ", {"target_id": target_node_id}, relay_addr)
        await asyncio.sleep(0.03)
        peer = await self.ping(target_addr, timeout=1.0)
        return peer is not None

    async def register_with_relay(
        self,
        relay_addr: tuple[str, int],
        *,
        ttl: int = 300,
        timeout: float = 1.5,
    ) -> bool:
        """Register this node with an opt-in volunteer circuit relay."""
        if not self._started:
            return False
        res = await self.send_rpc("RELAY_REGISTER", {"ttl": ttl}, relay_addr, timeout=timeout)
        if res is None:
            return False
        msg, _ = res
        if bool(msg["body"].get("accepted")):
            self.known_relays[msg["sender_id"]] = relay_addr
            self.reputation.reward(msg["sender_id"], "relay_success")
            return True
        return False

    async def connect_via_relay(
        self,
        relay_addr: tuple[str, int],
        target_node_id: str,
        *,
        timeout: float = 2.0,
    ) -> tuple[str, tuple[str, int]] | None:
        """Open an end-to-end Noise_XX encrypted circuit to target_node_id via relay_addr."""
        if not self._started:
            return None
        res = await self.send_rpc("RELAY_CONNECT", {"target_id": target_node_id}, relay_addr, timeout=timeout)
        if res is None:
            return None
        msg, _ = res
        relay_id = msg["sender_id"]
        body = msg["body"]
        if not body.get("accepted"):
            return None
        cid = str(body["circuit_id"])
        vaddr = (f"relay:{cid}", 0)
        self._relay_circuits[cid] = (relay_addr, target_node_id)
        # Perform full end-to-end Noise_XX handshake with target peer through the relay!
        sess = await self.ensure_session(vaddr, timeout=timeout)
        if sess is None or sess.peer_node_id != target_node_id:
            self._relay_circuits.pop(cid, None)
            self.reputation.penalize(relay_id, "relay_drop")
            return None
        self.reputation.reward(relay_id, "relay_success")
        return cid, vaddr

    def _ordered_relays(self, preferred: tuple[str, int] | None = None) -> list[tuple[str | None, tuple[str, int]]]:
        out: list[tuple[str | None, tuple[str, int]]] = []
        seen: set[tuple[str, int]] = set()
        if preferred is not None:
            out.append((None, preferred))
            seen.add(preferred)
        ranked = sorted(
            self.known_relays.items(),
            key=lambda kv: self.reputation.score(kv[0]),
            reverse=True,
        )
        for rid, raddr in ranked:
            if raddr not in seen and not self.reputation.is_banned(rid):
                out.append((rid, raddr))
                seen.add(raddr)
        return out

    async def connect_or_relay(
        self,
        target_node_id: str,
        target_addr: tuple[str, int],
        *,
        relay_addr: tuple[str, int] | None = None,
        timeout: float = 0.8,
    ) -> dict[str, Any]:
        """Connect to a peer: direct UDP -> UDP hole-punch -> automatic E2E encrypted circuit relay."""
        # 1. Direct UDP
        peer = await self.ping(target_addr, timeout=timeout)
        if peer is not None and peer.node_id == target_node_id:
            return {"connected": True, "mode": "direct", "addr": target_addr, "circuit_id": None}

        # 2. UDP hole-punch via known/provided relay
        candidates = self._ordered_relays(relay_addr)
        for _rid, raddr in candidates:
            punched = await self.coordinate_hole_punch(raddr, target_node_id, target_addr)
            if punched:
                return {"connected": True, "mode": "hole_punch", "addr": target_addr, "circuit_id": None}

        # 3. Automatic fallback to zero-knowledge E2E encrypted circuit relay
        for rid, raddr in candidates:
            circ = await self.connect_via_relay(raddr, target_node_id, timeout=max(timeout * 2, 1.5))
            if circ is not None:
                cid, vaddr = circ
                return {"connected": True, "mode": "relay", "addr": vaddr, "circuit_id": cid, "relay_addr": raddr}
            if rid is not None:
                self.reputation.penalize(rid, "relay_drop")

        return {"connected": False, "mode": "failed", "addr": None, "circuit_id": None}

    def adaptive_status(self) -> dict[str, Any]:
        """Adaptive verification status of this node's stored Ants log (production path)."""
        from sios.ants import adaptive_live

        summary = adaptive_live.adaptive_status_summary(self.log)
        summary["cells"] = adaptive_live.live_cell_status(self.log) if self.log.entries() else {}
        summary["level"] = self.level
        return summary

    def apply_adaptive(self, root: Path, *, tier: str) -> list[dict[str, Any]]:
        """Apply adaptively sealed improvements from this node's log (production path).

        Off nodes and local (offline) mode never apply anything. Receive-only
        nodes apply but publish no post-apply report.
        """
        from sios.ants import adaptive_live

        if self.level == "off" or self.os_mode == "local":
            return []

        def _report(pid: str, body: dict[str, Any]) -> None:
            if self.level != "full":
                return
            vpkt = make_packet(self.signer, "verification", tier, body)
            if packet_id(vpkt) not in self.packets:
                self.packets[packet_id(vpkt)] = vpkt
                self.log.append(vpkt)

        return adaptive_live.apply_live(
            self.log,
            root=Path(root),
            bee_id=self.node_id,
            tier=tier,
            publish_report=_report if self.level == "full" else None,
        )

    def verify_privacy_ledger(self) -> dict[str, Any]:
        """Prove that every single byte sent on the UDP socket is in the outgoing ledger."""
        return self.ledger.verify_against_wire_counters(self.wire_bytes_sent, self.wire_packets_sent)
