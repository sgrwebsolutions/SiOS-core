"""Bitcoin-inspired persisted address book (addrman) with anti-eclipse bucketing & layered bootstrap (ADR 0054).

Layered discovery (no central servers):
  1. Persisted address book (survives total seed outage)
  2. mDNS / LAN multicast (zero-internet local discovery)
  3. Hardcoded seed placeholders + signed DNS TXT seeds
  4. Peer Exchange (PEX) + manual "add a friend's PC" short code / QR
Anti-eclipse:
  - Bucketed by IPv4 /16 or IPv6 /32 netgroup (ASN-ish diversity)
  - Caps entries per netgroup and caps outbound peers per netgroup
  - Prefers IPv6 when available
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.ants.signing import Signer, verify_signature

DEFAULT_MAX_PER_NETGROUP = 4
DEFAULT_MAX_TOTAL_PEERS = 256

# Placeholder seeds until the launch key ceremony; anyone can run `sios ants seed`.
HARDCODED_SEED_PLACEHOLDERS: list[tuple[str, int]] = [
    ("seed1.ants.sios.invalid", 47770),
    ("seed2.ants.sios.invalid", 47770),
]


def netgroup_of(host: str) -> str:
    """Return an ASN-ish netgroup key: IPv4 /16, IPv6 /32, or domain suffix."""
    try:
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv4Address):
            parts = str(ip).split(".")
            return f"v4:{parts[0]}.{parts[1]}"
        # IPv6 /32
        net = ipaddress.IPv6Network(f"{ip}/32", strict=False)
        return f"v6:{net.network_address}"
    except ValueError:
        parts = host.lower().strip(".").split(".")
        return "dns:" + ".".join(parts[-2:])


def is_ipv6_host(host: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address)
    except ValueError:
        return False


@dataclass
class AddrEntry:
    node_id: str
    host: str
    port: int
    source: str = "pex"
    netgroup: str = ""
    ipv6: bool = False
    successes: int = 0
    failures: int = 0
    last_seen: float = field(default_factory=time.time)
    last_try: float = 0.0
    is_relay: bool = False

    def score(self, now: float | None = None) -> float:
        t = now if now is not None else time.time()
        age_hours = max(0.0, (t - self.last_seen) / 3600.0)
        src_bonus = {"manual_friend": 3.0, "mdns": 2.0, "dns_seed": 1.5, "seed": 1.0, "pex": 0.5}.get(self.source, 0.0)
        v6_bonus = 0.75 if self.ipv6 else 0.0
        return (self.successes * 2.0) - (self.failures * 2.5) + src_bonus + v6_bonus - (age_hours * 0.05)


class AddrMan:
    """Persisted, anti-eclipse, netgroup-bucketed peer address manager."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_per_netgroup: int = DEFAULT_MAX_PER_NETGROUP,
        max_total: int = DEFAULT_MAX_TOTAL_PEERS,
    ) -> None:
        self.path = path
        self.max_per_netgroup = max_per_netgroup
        self.max_total = max_total
        self.entries: dict[str, AddrEntry] = {}
        if self.path and self.path.exists():
            self.load()

    def _key(self, host: str, port: int) -> str:
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"

    def add(
        self,
        *,
        node_id: str,
        host: str,
        port: int,
        source: str = "pex",
        is_relay: bool = False,
        now: float | None = None,
    ) -> bool:
        """Add or refresh a peer, enforcing per-netgroup anti-eclipse caps."""
        t = now if now is not None else time.time()
        k = self._key(host, port)
        ng = netgroup_of(host)
        if k in self.entries:
            e = self.entries[k]
            e.last_seen = max(e.last_seen, t)
            e.is_relay = e.is_relay or is_relay
            return True

        same_ng = [ek for ek, ev in self.entries.items() if ev.netgroup == ng]
        if len(same_ng) >= self.max_per_netgroup:
            # Anti-eclipse: never let one /16 flood out diverse netgroups; only replace a worse entry in SAME bucket
            worst_k = min(same_ng, key=lambda ek: self.entries[ek].score(t))
            cand = AddrEntry(node_id=node_id, host=host, port=port, source=source, netgroup=ng, ipv6=is_ipv6_host(host), last_seen=t, is_relay=is_relay)
            if cand.score(t) <= self.entries[worst_k].score(t):
                return False
            del self.entries[worst_k]

        if len(self.entries) >= self.max_total:
            worst_all = min(self.entries.keys(), key=lambda ek: self.entries[ek].score(t))
            del self.entries[worst_all]

        self.entries[k] = AddrEntry(
            node_id=node_id,
            host=host,
            port=port,
            source=source,
            netgroup=ng,
            ipv6=is_ipv6_host(host),
            last_seen=t,
            is_relay=is_relay,
        )
        return True

    def record_outcome(self, host: str, port: int, *, ok: bool, now: float | None = None) -> None:
        k = self._key(host, port)
        if k not in self.entries:
            return
        t = now if now is not None else time.time()
        e = self.entries[k]
        e.last_try = t
        if ok:
            e.successes += 1
            e.last_seen = t
        else:
            e.failures += 1
            if e.failures >= 5 and e.successes == 0:
                del self.entries[k]

    def select_outbound(self, count: int = 8, *, prefer_ipv6: bool = True, max_per_netgroup: int = 1) -> list[AddrEntry]:
        """Pick diverse outbound peers across distinct netgroups (IPv6 first when available)."""
        now = time.time()
        ranked = sorted(
            self.entries.values(),
            key=lambda e: (1 if (prefer_ipv6 and e.ipv6) else 0, e.score(now)),
            reverse=True,
        )
        chosen: list[AddrEntry] = []
        per_ng: dict[str, int] = {}
        for e in ranked:
            if per_ng.get(e.netgroup, 0) >= max_per_netgroup:
                continue
            chosen.append(e)
            per_ng[e.netgroup] = per_ng.get(e.netgroup, 0) + 1
            if len(chosen) >= count:
                break
        return chosen

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = {"version": 1, "entries": [asdict(e) for e in self.entries.values()]}
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.entries.clear()
        for row in raw.get("entries", []):
            e = AddrEntry(**row)
            self.entries[self._key(e.host, e.port)] = e


def sign_dns_seed_txt(host: str, port: int, signer: Signer) -> str:
    """Create a signed DNS TXT record for decentralized DNS seeding."""
    body = f"v1|{host}|{port}|{signer.public}"
    sig = signer.sign(body.encode("utf-8"))
    return f"sios-seed={body}|{sig}"


def parse_signed_dns_txt(records: list[str], trusted_pubkeys_hex: set[str]) -> list[tuple[str, int]]:
    """Verify and parse signed DNS TXT seed records; reject forged or untrusted records."""
    valid: list[tuple[str, int]] = []
    for rec in records:
        rec = rec.strip().strip('"')
        if not rec.startswith("sios-seed="):
            continue
        parts = rec[len("sios-seed="):].split("|")
        if len(parts) != 5 or parts[0] != "v1":
            continue
        _v, host, port_s, pub, sig = parts
        if pub not in trusted_pubkeys_hex:
            continue
        body = f"v1|{host}|{port_s}|{pub}".encode("utf-8")
        try:
            port_num = int(port_s)
        except ValueError:
            continue
        if not (1 <= port_num <= 65535):
            continue
        if verify_signature(pub, body, sig, "ed25519"):
            valid.append((host, port_num))
    return valid


def encode_friend_code(node_id: str, host: str, port: int, pub_hex: str = "") -> str:
    """Encode a human/QR-friendly manual peer invite code ("Add a friend's PC")."""
    payload = json.dumps({"n": node_id, "h": host, "p": port, "k": pub_hex}, separators=(",", ":")).encode("utf-8")
    b = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"SIOS-PEER-{b}"


def decode_friend_code(code: str) -> dict[str, Any]:
    s = code.strip()
    if not s.startswith("SIOS-PEER-"):
        raise ValueError("Invalid SiOS friend code")
    b = s[len("SIOS-PEER-"):]
    pad = "=" * ((4 - len(b) % 4) % 4)
    obj = json.loads(base64.urlsafe_b64decode(b + pad).decode("utf-8"))
    return {"node_id": obj["n"], "host": obj["h"], "port": int(obj["p"]), "pub_hex": obj.get("k", "")}
