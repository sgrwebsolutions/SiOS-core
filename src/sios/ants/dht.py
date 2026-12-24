"""Kademlia-style DHT routing table and content-addressed provider store."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Any

K_BUCKET_SIZE = 20
ALPHA = 3
ID_BITS = 160
PROVIDER_TTL_SECONDS = 3600.0


def xor_distance(id_a: str, id_b: str) -> int:
    return int(id_a, 16) ^ int(id_b, 16)


def bucket_index(self_id: str, peer_id: str) -> int:
    dist = xor_distance(self_id, peer_id)
    if dist == 0:
        return 0
    return dist.bit_length() - 1


@dataclass
class PeerInfo:
    node_id: str
    ip: str
    port: int
    last_seen: float = field(default_factory=time.time)
    rtt_ms: float = 0.0
    failures: int = 0

    @property
    def addr(self) -> tuple[str, int]:
        return (self.ip, self.port)

    def to_wire(self) -> dict[str, Any]:
        return {"node_id": self.node_id, "ip": self.ip, "port": self.port}

    def to_cache(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "ip": self.ip,
            "port": self.port,
            "last_seen": round(self.last_seen, 1),
            "rtt_ms": round(self.rtt_ms, 1),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PeerInfo":
        return cls(
            node_id=str(data["node_id"]),
            ip=str(data["ip"]),
            port=int(data["port"]),
            last_seen=float(data.get("last_seen", time.time())),
            rtt_ms=float(data.get("rtt_ms", 0.0)),
        )


class KademliaTable:
    """160-bucket Kademlia routing table with XOR distance and LRU eviction."""

    def __init__(self, self_id: str, k: int = K_BUCKET_SIZE) -> None:
        self.self_id = self_id
        self.k = k
        self.buckets: list[list[PeerInfo]] = [[] for _ in range(ID_BITS)]

    def update(self, peer: PeerInfo) -> PeerInfo | None:
        """Insert or refresh peer. Returns evicted peer if bucket was full and stale."""
        if peer.node_id == self.self_id:
            return None
        idx = bucket_index(self.self_id, peer.node_id)
        bucket = self.buckets[idx]
        for i, existing in enumerate(bucket):
            if existing.node_id == peer.node_id:
                existing.ip = peer.ip
                existing.port = peer.port
                existing.last_seen = time.time()
                existing.failures = 0
                if peer.rtt_ms > 0:
                    existing.rtt_ms = peer.rtt_ms
                # Move to tail (most recently seen)
                bucket.append(bucket.pop(i))
                return None
        if len(bucket) < self.k:
            peer.last_seen = time.time()
            peer.failures = 0
            bucket.append(peer)
            return None
        # Bucket full: evict oldest peer with failures, otherwise keep existing
        for i, existing in enumerate(bucket):
            if existing.failures > 0:
                evicted = bucket.pop(i)
                peer.last_seen = time.time()
                bucket.append(peer)
                return evicted
        return None

    def mark_failed(self, node_id: str, *, max_failures: int = 2) -> bool:
        """Increment failure count; remove peer if dead. Returns True if removed."""
        if node_id == self.self_id:
            return False
        idx = bucket_index(self.self_id, node_id)
        bucket = self.buckets[idx]
        for i, existing in enumerate(bucket):
            if existing.node_id == node_id:
                existing.failures += 1
                if existing.failures >= max_failures:
                    bucket.pop(i)
                    return True
                return False
        return False

    def remove(self, node_id: str) -> bool:
        if node_id == self.self_id:
            return False
        idx = bucket_index(self.self_id, node_id)
        bucket = self.buckets[idx]
        for i, existing in enumerate(bucket):
            if existing.node_id == node_id:
                bucket.pop(i)
                return True
        return False

    def get(self, node_id: str) -> PeerInfo | None:
        if node_id == self.self_id:
            return None
        idx = bucket_index(self.self_id, node_id)
        for existing in self.buckets[idx]:
            if existing.node_id == node_id:
                return existing
        return None

    def all_peers(self) -> list[PeerInfo]:
        out: list[PeerInfo] = []
        for bucket in self.buckets:
            out.extend(bucket)
        return out

    def peer_count(self) -> int:
        return sum(len(b) for b in self.buckets)

    def closest(self, target_id: str, k: int | None = None, *, exclude: set[str] | None = None) -> list[PeerInfo]:
        limit = k or self.k
        excl = exclude or set()
        peers = [p for p in self.all_peers() if p.node_id not in excl]
        peers.sort(key=lambda p: xor_distance(p.node_id, target_id))
        return peers[:limit]

    def sample_peers(self, n: int = 8, *, exclude: set[str] | None = None) -> list[PeerInfo]:
        excl = exclude or set()
        peers = [p for p in self.all_peers() if p.node_id not in excl]
        if len(peers) <= n:
            return peers
        return random.sample(peers, n)


@dataclass
class ProviderRecord:
    key: str
    packet_type: str
    tier: str
    peer: PeerInfo
    stored_at: float = field(default_factory=time.time)


class ProviderStore:
    """In-memory DHT index mapping content-addressed packet_id -> provider peers."""

    def __init__(self, ttl: float = PROVIDER_TTL_SECONDS, max_keys: int = 4096) -> None:
        self.ttl = ttl
        self.max_keys = max_keys
        self._records: dict[str, dict[str, ProviderRecord]] = {}

    def put(self, key: str, packet_type: str, tier: str, peer: PeerInfo) -> None:
        self.prune()
        if key not in self._records and len(self._records) >= self.max_keys:
            oldest_key = next(iter(self._records))
            del self._records[oldest_key]
        bucket = self._records.setdefault(key, {})
        bucket[peer.node_id] = ProviderRecord(
            key=key, packet_type=packet_type, tier=tier, peer=peer, stored_at=time.time()
        )

    def get(self, key: str) -> list[PeerInfo]:
        self.prune()
        bucket = self._records.get(key)
        if not bucket:
            return []
        return [rec.peer for rec in bucket.values()]

    def prune(self) -> None:
        now = time.time()
        dead_keys: list[str] = []
        for k, bucket in self._records.items():
            dead_peers = [pid for pid, rec in bucket.items() if now - rec.stored_at > self.ttl]
            for pid in dead_peers:
                del bucket[pid]
            if not bucket:
                dead_keys.append(k)
        for k in dead_keys:
            del self._records[k]

    def key_count(self) -> int:
        self.prune()
        return len(self._records)
