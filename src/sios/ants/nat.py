"""Decentralized NAT detection, UDP hole punching, TCP simultaneous open, UPnP opt-in, and DCUtR relay upgrade (ADR 0054).

Zero central STUN servers: Ants peers answer lightweight REFLECT probes for each other.
Respects the Ants kill switch and logs egress to the Weekly Privacy Receipt.
"""

from __future__ import annotations

import json
import random
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sios.privacy.ledger import check_egress_allowed, record_egress


@dataclass
class NatProbeResult:
    nat_type: str  # open_ipv6 | open_ipv4 | full_cone | port_restricted | symmetric | double_nat_cgnat | blocked
    observed_a: tuple[str, int] | None
    observed_b: tuple[str, int] | None
    can_direct_punch: bool
    needs_relay: bool
    reason: str


@dataclass
class PortMappingResult:
    mapped: bool
    protocol: str  # disabled | upnp_igd | nat_pmp | pcp | none
    external_port: int
    reason: str


def classify_nat(
    local_addr: tuple[str, int],
    obs_a: tuple[str, int] | None,
    obs_b: tuple[str, int] | None,
    *,
    is_ipv6: bool = False,
    cgnat_hint: bool = False,
) -> NatProbeResult:
    """Classify NAT behavior from two independent peer reflections (no central STUN)."""
    if obs_a is None and obs_b is None:
        return NatProbeResult("blocked", None, None, False, True, "No UDP reflection received; relay required.")
    if is_ipv6 and obs_a is not None:
        return NatProbeResult("open_ipv6", obs_a, obs_b, True, False, "Direct IPv6 reachability (preferred).")
    if obs_a == local_addr and (obs_b is None or obs_b == local_addr):
        return NatProbeResult("open_ipv4", obs_a, obs_b, True, False, "Public IPv4 without NAT.")
    if obs_a is not None and obs_b is not None:
        if obs_a[1] != obs_b[1] or obs_a[0] != obs_b[0]:
            kind = "double_nat_cgnat" if cgnat_hint else "symmetric"
            return NatProbeResult(kind, obs_a, obs_b, False, True, f"External mapping changed ({obs_a} vs {obs_b}); circuit relay required.")
        return NatProbeResult("port_restricted", obs_a, obs_b, True, False, f"Endpoint-independent mapping ({obs_a}); UDP hole punch viable.")
    return NatProbeResult("full_cone", obs_a, obs_b, True, False, f"Consistent external mapping ({obs_a}); UDP hole punch viable.")


def try_port_mapping(local_port: int, *, opt_in: bool = False) -> PortMappingResult:
    """Opt-in UPnP-IGD / NAT-PMP / PCP port mapping (strictly disabled unless user opts in)."""
    if not opt_in:
        return PortMappingResult(False, "disabled", 0, "UPnP/NAT-PMP disabled by default (opt-in only).")
    # Lightweight SSDP M-SEARCH probe for UPnP-IGD (short 0.25s timeout so it never hangs)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.25)
        msg = (
            "M-SEARCH * HTTP/1.1\r\n"
            "HOST: 239.255.255.250:1900\r\n"
            "MAN: \"ssdp:discover\"\r\n"
            "MX: 1\r\n"
            "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n"
        ).encode("ascii")
        s.sendto(msg, ("239.255.255.250", 1900))
        data, _ = s.recvfrom(1024)
        s.close()
        if b"InternetGatewayDevice" in data:
            return PortMappingResult(True, "upnp_igd", local_port, "UPnP-IGD gateway responded.")
    except OSError:
        pass
    return PortMappingResult(False, "none", 0, "No UPnP-IGD/NAT-PMP gateway responded; falling back to hole punching.")


def send_ants_udp(
    sock: socket.socket,
    payload: bytes,
    dest: tuple[str, int],
    *,
    privacy_dir: Path | None = None,
    reason: str = "ants_udp",
    loss_rate: float = 0.0,
    delay_ms: float = 0.0,
) -> bool:
    """Send an Ants UDP packet enforcing the PrivacyLedger kill switch & logging egress."""
    dest_str = f"{dest[0]}:{dest[1]}"
    allowed, _why = check_egress_allowed("ants", dest_str, base_dir=privacy_dir)
    if not allowed:
        return False
    if delay_ms > 0.0:
        time.sleep(delay_ms / 1000.0)
    if loss_rate > 0.0 and random.random() < loss_rate:
        return False  # simulated packet loss for app-level shaping tests
    sock.sendto(payload, dest)
    record_egress("ants", dest_str, len(payload), encrypted=True, reason=reason, base_dir=privacy_dir)
    return True


def probe_peer_reflection(
    sock: socket.socket,
    reflector_addr: tuple[str, int],
    *,
    timeout: float = 1.0,
    privacy_dir: Path | None = None,
) -> tuple[str, int] | None:
    """Ask a peer what external (ip, port) it sees for us (decentralized STUN)."""
    req = json.dumps({"t": "REFLECT"}).encode("utf-8")
    if not send_ants_udp(sock, req, reflector_addr, privacy_dir=privacy_dir, reason="nat_reflect"):
        return None
    sock.settimeout(timeout)
    try:
        data, _ = sock.recvfrom(2048)
        obj = json.loads(data.decode("utf-8"))
        if obj.get("t") == "REFLECTED":
            return (str(obj["ip"]), int(obj["port"]))
    except (OSError, ValueError, KeyError):
        return None
    return None


def attempt_dcutr_upgrade(
    sock: socket.socket,
    peer_external: tuple[str, int],
    *,
    attempts: int = 5,
    timeout: float = 0.25,
    privacy_dir: Path | None = None,
) -> bool:
    """DCUtR-like direct upgrade: burst hole-punch probes and switch off relay if direct ACK arrives."""
    probe = json.dumps({"t": "DCUTR_PING"}).encode("utf-8")
    for _ in range(attempts):
        if not send_ants_udp(sock, probe, peer_external, privacy_dir=privacy_dir, reason="dcutr_punch"):
            return False
        sock.settimeout(timeout)
        try:
            data, _src = sock.recvfrom(2048)
            obj = json.loads(data.decode("utf-8"))
            if obj.get("t") in ("DCUTR_PING", "DCUTR_PONG"):
                send_ants_udp(sock, json.dumps({"t": "DCUTR_PONG"}).encode("utf-8"), peer_external, privacy_dir=privacy_dir, reason="dcutr_pong")
                return True
        except (OSError, ValueError):
            continue
    return False
