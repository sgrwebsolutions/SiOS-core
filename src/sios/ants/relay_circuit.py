"""Opt-in zero-knowledge circuit relay for Ants peers behind symmetric/CGNAT.

Volunteer nodes (e.g. 'sios ants seed --relay' or AntsNode(enable_relay=True))
can opt in to forward opaque, end-to-end Noise_XX-encrypted frames between
two peers whose direct UDP hole-punch failed (symmetric NAT / carrier-grade NAT).

Security & privacy properties:
  - Opt-in only (disabled by default on regular user PCs).
  - Zero-knowledge: relay only forwards frames starting with ANT3 magic
    (Noise_XX handshake & ChaCha20-Poly1305 AEAD ciphertext). It cannot read
    or modify inner Ants messages or packets.
  - Per-peer token-bucket bandwidth rate limit + circuit count cap to prevent
    relay abuse or amplification.
  - Peer registrations and circuits expire automatically (TTL).
"""

from __future__ import annotations

import base64
import secrets
import time
from dataclasses import dataclass, field

from sios.ants.crypto import ANT3_MAGIC

DEFAULT_MAX_REGISTRATIONS = 256
DEFAULT_MAX_CIRCUITS = 64
DEFAULT_RELAY_RATE_BPS = 65_536.0
DEFAULT_RELAY_BURST_BYTES = 131_072.0
DEFAULT_REGISTRATION_TTL = 300.0
DEFAULT_CIRCUIT_TTL = 300.0
MAX_RELAY_FRAME_BYTES = 48_000


@dataclass
class RelayRegistration:
    node_id: str
    addr: tuple[str, int]
    expires_at: float


@dataclass
class RelayCircuit:
    circuit_id: str
    peer_a_id: str
    peer_a_addr: tuple[str, int]
    peer_b_id: str
    peer_b_addr: tuple[str, int]
    created_at: float = field(default_factory=time.monotonic)
    last_active: float = field(default_factory=time.monotonic)
    bytes_forwarded: int = 0
    frames_forwarded: int = 0

    def other_endpoint(self, sender_id: str) -> tuple[str, tuple[str, int]] | None:
        if sender_id == self.peer_a_id:
            return self.peer_b_id, self.peer_b_addr
        if sender_id == self.peer_b_id:
            return self.peer_a_id, self.peer_a_addr
        return None


class _ByteBucket:
    def __init__(self, rate_bps: float, burst_bytes: float) -> None:
        self.rate = rate_bps
        self.burst = burst_bytes
        self.tokens = burst_bytes
        self.last = time.monotonic()

    def allow(self, nbytes: int) -> bool:
        now = time.monotonic()
        elapsed = max(0.0, now - self.last)
        self.last = now
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        if self.tokens >= nbytes:
            self.tokens -= nbytes
            return True
        return False


class RelayCircuitManager:
    """Manages opt-in circuit relay registrations, active circuits, and rate limits."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        max_registrations: int = DEFAULT_MAX_REGISTRATIONS,
        max_circuits: int = DEFAULT_MAX_CIRCUITS,
        rate_bps: float = DEFAULT_RELAY_RATE_BPS,
        burst_bytes: float = DEFAULT_RELAY_BURST_BYTES,
        registration_ttl: float = DEFAULT_REGISTRATION_TTL,
        circuit_ttl: float = DEFAULT_CIRCUIT_TTL,
    ) -> None:
        self.enabled = enabled
        self.max_registrations = max_registrations
        self.max_circuits = max_circuits
        self.rate_bps = rate_bps
        self.burst_bytes = burst_bytes
        self.registration_ttl = registration_ttl
        self.circuit_ttl = circuit_ttl

        self.registrations: dict[str, RelayRegistration] = {}
        self.circuits: dict[str, RelayCircuit] = {}
        self._buckets: dict[str, _ByteBucket] = {}

        # Audit / observability counters
        self.total_frames_forwarded: int = 0
        self.total_bytes_forwarded: int = 0
        self.rejected_plaintext_frames: int = 0
        self.rate_limited_frames: int = 0
        self.observed_frame_samples: list[bytes] = []

    def prune(self) -> None:
        now = time.monotonic()
        for nid in [k for k, v in self.registrations.items() if now > v.expires_at]:
            del self.registrations[nid]
        for cid in [k for k, v in self.circuits.items() if now - v.last_active > self.circuit_ttl]:
            del self.circuits[cid]

    def register(self, node_id: str, addr: tuple[str, int], ttl: float | None = None) -> tuple[bool, int, str]:
        if not self.enabled:
            return False, 0, "relay disabled on this node"
        self.prune()
        if node_id not in self.registrations and len(self.registrations) >= self.max_registrations:
            return False, 0, "relay registration capacity reached"
        eff_ttl = min(self.registration_ttl, float(ttl)) if ttl else self.registration_ttl
        self.registrations[node_id] = RelayRegistration(
            node_id=node_id,
            addr=addr,
            expires_at=time.monotonic() + eff_ttl,
        )
        return True, int(eff_ttl), "registered"

    def open_circuit(
        self,
        initiator_id: str,
        initiator_addr: tuple[str, int],
        target_id: str,
    ) -> tuple[RelayCircuit | None, str]:
        if not self.enabled:
            return None, "relay disabled on this node"
        self.prune()
        if initiator_id == target_id:
            return None, "cannot relay to self"
        reg = self.registrations.get(target_id)
        if reg is None:
            return None, "target peer is not registered with this relay"
        if len(self.circuits) >= self.max_circuits:
            return None, "relay circuit capacity reached"
        cid = secrets.token_hex(12)
        circ = RelayCircuit(
            circuit_id=cid,
            peer_a_id=initiator_id,
            peer_a_addr=initiator_addr,
            peer_b_id=target_id,
            peer_b_addr=reg.addr,
        )
        self.circuits[cid] = circ
        return circ, "ok"

    def validate_and_route_frame(
        self,
        circuit_id: str,
        sender_id: str,
        frame_b64: str,
    ) -> tuple[tuple[str, tuple[str, int]] | None, str]:
        """Validate encrypted frame & rate limit, and return (target_id, target_addr)."""
        if not self.enabled:
            return None, "relay disabled"
        self.prune()
        circ = self.circuits.get(circuit_id)
        if circ is None:
            return None, "unknown or expired circuit"
        dest = circ.other_endpoint(sender_id)
        if dest is None:
            return None, "sender not a member of circuit"
        try:
            raw = base64.b64decode(frame_b64.encode("ascii"), validate=True)
        except (ValueError, TypeError):
            return None, "invalid base64 frame"
        if len(raw) > MAX_RELAY_FRAME_BYTES:
            return None, "frame exceeds relay limit"
        if not raw.startswith(ANT3_MAGIC):
            self.rejected_plaintext_frames += 1
            return None, "plaintext frame rejected (relay only forwards ANT3 encrypted frames)"

        bucket = self._buckets.setdefault(sender_id, _ByteBucket(self.rate_bps, self.burst_bytes))
        if not bucket.allow(len(raw)):
            self.rate_limited_frames += 1
            return None, "relay rate limit exceeded"

        circ.last_active = time.monotonic()
        circ.bytes_forwarded += len(raw)
        circ.frames_forwarded += 1
        self.total_frames_forwarded += 1
        self.total_bytes_forwarded += len(raw)
        if len(self.observed_frame_samples) < 32:
            self.observed_frame_samples.append(raw)
        return dest, ""

    def stats(self) -> dict[str, int | bool]:
        self.prune()
        return {
            "enabled": self.enabled,
            "registrations": len(self.registrations),
            "active_circuits": len(self.circuits),
            "total_frames_forwarded": self.total_frames_forwarded,
            "total_bytes_forwarded": self.total_bytes_forwarded,
            "rejected_plaintext_frames": self.rejected_plaintext_frames,
            "rate_limited_frames": self.rate_limited_frames,
        }
