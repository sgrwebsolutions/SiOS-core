"""Signed seed peer list and persistent peer cache for zero-server bootstrapping.

Bootstrapping design (BTC-inspired, no central server):
  1. Persistent peer cache (peers.json): returning nodes reconnect directly to
     last-known healthy peers without ever contacting a seed.
  2. LAN UDP multicast (239.255.77.77:47777): PCs on the same Wi-Fi/LAN find
     each other with zero internet and zero seeds.
  3. Hardcoded + multi-signed seed peer list: community-run volunteer nodes
     (anyone can run 'sios ants seed --port 47770'). Seed lists can be verified
     with k-of-n Ed25519 signatures so no single party can hijack bootstrap.
  4. Peer Exchange (PEX) + Kademlia iterative FIND_NODE: knowing even 1 peer
     is enough to discover the entire swarm and survive seed shutdown.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sios.ants.dht import PeerInfo
from sios.ants.schema import is_valid_hex, is_valid_ip, is_valid_port
from sios.hive import settings
from sios.hive.packet import canonical
from sios.hive.signing import Signer, verify_signature

DEFAULT_ANTS_PORT = 47770
DEFAULT_MCAST_GROUP = "239.255.77.77"
DEFAULT_MCAST_PORT = 47777


@dataclass(frozen=True)
class SeedPeer:
    host: str
    port: int
    label: str = "community-seed"
    node_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "label": self.label,
            "node_id": self.node_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SeedPeer":
        return cls(
            host=str(data["host"]),
            port=int(data["port"]),
            label=str(data.get("label", "community-seed")),
            node_id=str(data.get("node_id", "")),
        )


# Hardcoded default seed list schema (empty until public volunteer seeds are deployed;
# users can add seeds via 'sios ants seeds add host:port' or SIOS_ANTS_SEEDS).
DEFAULT_SEED_LIST: dict[str, Any] = {
    "v": 2,
    "network": "sios-ants-mainnet",
    "updated": "2026-12-24",
    "seeds": [],
    "signatures": [],
}


def sign_seed_list(seed_list: dict[str, Any], signers: list[Signer]) -> dict[str, Any]:
    """Attach one or more Ed25519 signatures to a seed list document."""
    unsigned = {k: v for k, v in seed_list.items() if k != "signatures"}
    payload = canonical(unsigned)
    sigs = list(seed_list.get("signatures") or [])
    for s in signers:
        sigs.append({"author": s.public, "alg": s.alg, "sig": s.sign(payload)})
    return {**unsigned, "signatures": sigs}


def verify_seed_list(
    seed_list: dict[str, Any],
    trusted_pubkeys: list[str],
    threshold: int = 1,
) -> tuple[bool, str]:
    """Verify k-of-n Ed25519 signatures over a seed peer list."""
    if not isinstance(seed_list, dict):
        return False, "seed list is not an object"
    if seed_list.get("v") != 2:
        return False, "unsupported seed list version"
    seeds = seed_list.get("seeds")
    if not isinstance(seeds, list):
        return False, "seeds must be a list"
    for item in seeds:
        if not isinstance(item, dict):
            return False, "seed entry must be an object"
        if not isinstance(item.get("host"), str) or not item["host"]:
            return False, "seed host missing"
        if not is_valid_port(item.get("port")):
            return False, "seed port invalid"
    if threshold <= 0 or not trusted_pubkeys:
        return False, "no trusted maintainer keys configured"
    unsigned = {k: v for k, v in seed_list.items() if k != "signatures"}
    payload = canonical(unsigned)
    valid_authors: set[str] = set()
    for sig in seed_list.get("signatures") or []:
        if not isinstance(sig, dict):
            continue
        pub = str(sig.get("author", ""))
        alg = str(sig.get("alg", "ed25519"))
        shex = str(sig.get("sig", ""))
        if pub in trusted_pubkeys and verify_signature(pub, payload, shex, alg):
            valid_authors.add(pub)
    if len(valid_authors) < threshold:
        return False, f"seed list has {len(valid_authors)} valid signature(s), requires {threshold}"
    return True, ""


def seeds_file_path() -> Path:
    return settings.hive_dir() / "seeds.json"


def load_configured_seeds(path: Path | None = None) -> list[SeedPeer]:
    """Load user-configured seeds from SIOS_ANTS_SEEDS env var and seeds.json."""
    out: list[SeedPeer] = []
    seen: set[tuple[str, int]] = set()
    env = os.environ.get("SIOS_ANTS_SEEDS", "").strip()
    if env:
        for item in env.split(","):
            item = item.strip()
            if ":" in item:
                h, p_s = item.rsplit(":", 1)
                try:
                    p = int(p_s)
                    if is_valid_port(p) and (h, p) not in seen:
                        seen.add((h, p))
                        out.append(SeedPeer(host=h, port=p, label="env-seed"))
                except ValueError:
                    continue
    fp = path or seeds_file_path()
    if fp.is_file():
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            for item in data.get("seeds") or []:
                sp = SeedPeer.from_dict(item)
                if (sp.host, sp.port) not in seen:
                    seen.add((sp.host, sp.port))
                    out.append(sp)
        except Exception:
            pass
    return out


def add_configured_seed(host: str, port: int, label: str = "user-seed", path: Path | None = None) -> list[SeedPeer]:
    if not is_valid_port(port):
        raise ValueError(f"invalid port: {port}")
    fp = path or seeds_file_path()
    fp.parent.mkdir(parents=True, exist_ok=True)
    current = load_configured_seeds(fp)
    if not any(s.host == host and s.port == port for s in current):
        current.append(SeedPeer(host=host, port=port, label=label))
    doc = {
        "v": 2,
        "network": "sios-ants-mainnet",
        "updated": time.strftime("%Y-%m-%d"),
        "seeds": [s.to_dict() for s in current],
        "signatures": [],
    }
    fp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return current


class PeerCache:
    """Persistent cache of known-good Ants peers (survives restarts without seeds)."""

    def __init__(self, path: Path | None = None, max_peers: int = 256) -> None:
        self.path = Path(path) if path is not None else (settings.hive_dir() / "peers.json")
        self.max_peers = max_peers

    def load(self) -> list[PeerInfo]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return []
        out: list[PeerInfo] = []
        for item in data.get("peers") or []:
            try:
                nid = str(item.get("node_id", ""))
                ip = str(item.get("ip", ""))
                port = int(item.get("port", 0))
                if is_valid_hex(nid, 40) and is_valid_ip(ip) and is_valid_port(port):
                    out.append(PeerInfo.from_dict(item))
            except Exception:
                continue
        out.sort(key=lambda p: p.last_seen, reverse=True)
        return out[: self.max_peers]

    def save(self, peers: list[PeerInfo]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        dedup: dict[str, PeerInfo] = {}
        for p in peers:
            if p.failures == 0:
                dedup[p.node_id] = p
        ordered = sorted(dedup.values(), key=lambda p: p.last_seen, reverse=True)[: self.max_peers]
        doc = {
            "v": 2,
            "saved_at": int(time.time()),
            "peers": [p.to_cache() for p in ordered],
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.path)
