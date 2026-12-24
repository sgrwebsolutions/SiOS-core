"""Real asyncio UDP P2P daemon for SiOS Ants (v2).

Features:
  - Serverless Kademlia DHT over UDP (PING, FIND_NODE, FIND_VALUE, STORE, PEX)
  - Zero-config LAN UDP multicast discovery (anonymous signed beacons)
  - Signed seed list + persistent peer cache (survives seed shutdown & restarts)
  - Serverless NAT traversal: STUN-like observed-address reflection in PONG +
    UDP hole-punch coordination (PUNCH_REQ -> PUNCH_NOTIFY -> simultaneous PING)
  - Strict outgoing schema allow-list + hash-chained PrivacyLedger + exact
    socket byte-counter proof (ledger_bytes == socket_bytes_sent)
  - Per-peer reputation, rate limiting, and auto-banning of malicious peers
  - Local re-sandboxing of incoming recipes/improvements before acceptance
  - Comfort-budget & metered-connection backoff
"""

from __future__ import annotations

import asyncio
import socket
import struct
import time
from pathlib import Path
from typing import Any

from sios.ants.comfort_gate import ComfortGate
from sios.ants.dht import ALPHA, K_BUCKET_SIZE, KademliaTable, PeerInfo, ProviderStore
from sios.ants.ledger import PrivacyLedger
from sios.ants.reputation import ReputationStore
from sios.ants.schema import (
    MAX_UDP_FRAME_BYTES,
    RECEIVE_ONLY_ALLOWED_OPS,
    decode_wire_message,
    derive_node_id,
    encode_wire_message,
    make_wire_message,
)
from sios.ants.seeds import DEFAULT_MCAST_GROUP, DEFAULT_MCAST_PORT, PeerCache, SeedPeer
from sios.ants.verify_incoming import VerificationResult, verify_incoming_packet
from sios.hive.log import HiveLog
from sios.hive.packet import packet_id
from sios.hive.signing import Signer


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
    """One real SiOS Ants P2P node running over asyncio UDP."""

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

        # Exact wire counters for verifiable privacy ledger proof
        self.wire_bytes_sent: int = 0
        self.wire_packets_sent: int = 0
        self.wire_bytes_received: int = 0
        self.wire_packets_received: int = 0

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
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        if self._mcast_transport is not None:
            self._mcast_transport.close()
            self._mcast_transport = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._started = False

    # ------------------------------------------------------------ sending (single audited choke-point)

    def _send_wire(self, op: str, body: dict[str, Any], dest: tuple[str, int], *, is_multicast: bool = False) -> dict[str, Any] | None:
        """THE single choke-point for all outgoing bytes.

        Enforces: level gate -> bandwidth cap -> schema allow-list -> Ed25519 sign ->
        PrivacyLedger record -> socket send -> exact byte counter increment.
        """
        if not self._started or self._transport is None:
            return None
        if self.level == "off" or self.os_mode == "local":
            return None
        if self.level == "receive" and op not in RECEIVE_ONLY_ALLOWED_OPS:
            return None

        msg = make_wire_message(self.signer, op, body)
        raw = encode_wire_message(msg)

        if not self.comfort.consume_bandwidth(len(raw)):
            return None

        dest_label = f"multicast:{dest[0]}:{dest[1]}" if is_multicast else f"{dest[0]}:{dest[1]}"
        self.ledger.record_outgoing(msg, raw, dest_label)

        if is_multicast:
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.mcast_iface))
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
                tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                tx.sendto(raw, dest)
            finally:
                tx.close()
        else:
            self._transport.sendto(raw, dest)

        self.wire_bytes_sent += len(raw)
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
        """Send an RPC and await a matching reply (correlated by nonce -> reply_to)."""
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
        if sender_id == self.node_id:
            return
        if self.reputation.is_banned(sender_id):
            return

        # Learn/refresh sender in DHT table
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
            self._send_wire(
                "PONG",
                {
                    "reply_to": msg["nonce"],
                    "observed_ip": addr[0],
                    "observed_port": addr[1],
                    "level_cap": "full" if self.level == "full" else "receive",
                },
                addr,
            )
        elif op == "PONG":
            if "observed_ip" in body and "observed_port" in body:
                self.observed_addr = (str(body["observed_ip"]), int(body["observed_port"]))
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
            # Immediately send a UDP PING to punch through our NAT toward the peer
            self._send_wire("PING", {"level_cap": "full" if self.level == "full" else "receive"}, (peer_ip, peer_port))

    # ------------------------------------------------------------ high-level P2P operations

    def announce_lan(self) -> bool:
        """Broadcast an anonymous signed LAN discovery beacon via UDP multicast."""
        if not self._started or not self.enable_lan_multicast:
            return False
        if self.level != "full":
            return False
        msg = self._send_wire(
            "LAN_BEACON",
            {"listen_port": self.port, "proto": "sios-ants-v2"},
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
        use_cache: bool = True,
        timeout: float = 1.0,
    ) -> dict[str, Any]:
        """Multi-layer zero-server bootstrap: peer cache -> LAN multicast -> seeds -> Kademlia + PEX."""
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

        # 1. Query closest peers with FIND_VALUE
        candidates = self.table.closest(pid[:40], k=ALPHA)
        for peer in candidates:
            res = await self.send_rpc("FIND_VALUE", {"key": pid, "k": K_BUCKET_SIZE}, peer.addr, timeout=timeout)
            if res is None:
                self.table.mark_failed(peer.node_id)
                continue
            msg, _ = res
            body = msg["body"]
            if body.get("found") and body.get("packet"):
                return self._accept_incoming_packet(body["packet"], msg["sender_id"])
            if body.get("found") and body.get("providers"):
                for prov in body["providers"]:
                    pr = await self.send_rpc("GET_PACKET", {"packet_id": pid}, (prov["ip"], int(prov["port"])), timeout=timeout)
                    if pr is not None and pr[0]["body"].get("found"):
                        return self._accept_incoming_packet(pr[0]["body"]["packet"], pr[0]["sender_id"])
        return None

    def _accept_incoming_packet(self, packet: dict[str, Any], peer_key: str) -> VerificationResult:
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
                    vr = self._accept_incoming_packet(pkt_msg["body"]["packet"], pkt_msg["sender_id"])
                    if vr.accepted:
                        fetched += 1
                    else:
                        rejected += 1
        return {"synced": True, "reason": "ok", "fetched": fetched, "rejected": rejected}

    async def coordinate_hole_punch(self, relay_addr: tuple[str, int], target_node_id: str, target_addr: tuple[str, int]) -> bool:
        """Ask mutually known peer to notify target, then send simultaneous UDP PING."""
        if not self._started:
            return False
        self._send_wire("PUNCH_REQ", {"target_id": target_node_id}, relay_addr)
        await asyncio.sleep(0.03)
        peer = await self.ping(target_addr, timeout=1.0)
        return peer is not None

    def verify_privacy_ledger(self) -> dict[str, Any]:
        """Prove that every single byte sent on the UDP socket is in the outgoing ledger."""
        return self.ledger.verify_against_wire_counters(self.wire_bytes_sent, self.wire_packets_sent)
