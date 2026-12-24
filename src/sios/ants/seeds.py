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
import shutil
import subprocess
import time
from typing import Callable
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
    relay: bool = False

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "label": self.label,
            "node_id": self.node_id,
        }
        if self.relay:
            d["relay"] = True
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SeedPeer":
        return cls(
            host=str(data["host"]),
            port=int(data["port"]),
            label=str(data.get("label", "community-seed")),
            node_id=str(data.get("node_id", "")),
            relay=bool(data.get("relay", False)),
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

# Optional DNS-seed domains (TXT records). Empty by default until public rollout;
# users/operators can pass domains via SIOS_ANTS_DNS_SEEDS or bootstrap(dns_seeds=...).
DEFAULT_DNS_SEEDS: list[str] = []


def parse_dns_txt_seed(record: str) -> SeedPeer | None:
    """Parse an Ants DNS TXT seed record.

    Format: v=ants1;ip=<ip>;port=<port>;id=<40-hex>[;relay=<0|1>][;label=<label>]
    Returns None if malformed or invalid.
    """
    if not isinstance(record, str):
        return None
    raw = record.strip().strip('"').strip()
    if not raw.startswith("v=ants1;"):
        return None
    fields: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            return None
        k, v = part.split("=", 1)
        fields[k.strip()] = v.strip()
    if fields.get("v") != "ants1":
        return None
    ip = fields.get("ip", "")
    port_s = fields.get("port", "")
    nid = fields.get("id", "")
    if not is_valid_ip(ip):
        return None
    try:
        port = int(port_s)
    except ValueError:
        return None
    if not is_valid_port(port):
        return None
    if nid and not is_valid_hex(nid, 40):
        return None
    relay = fields.get("relay", "0") in ("1", "true", "yes")
    label = fields.get("label", "dns-seed")[:64]
    return SeedPeer(host=ip, port=port, label=label, node_id=nid, relay=relay)


def format_dns_txt_seed(seed: SeedPeer) -> str:
    """Format a SeedPeer as a valid Ants DNS TXT record."""
    parts = [f"v=ants1", f"ip={seed.host}", f"port={seed.port}"]
    if seed.node_id:
        parts.append(f"id={seed.node_id}")
    if seed.relay:
        parts.append("relay=1")
    if seed.label and seed.label != "dns-seed":
        parts.append(f"label={seed.label[:32]}")
    return ";".join(parts)


def _system_txt_lookup(domain: str, timeout: float = 2.0) -> list[str]:
    """Query DNS TXT records using system dig/nslookup if available (no extra deps)."""
    if shutil.which("dig"):
        try:
            cp = subprocess.run(
                ["dig", "+short", "+time=2", "+tries=1", "TXT", domain],
                capture_output=True,
                text=True,
                timeout=timeout + 1.0,
                check=False,
            )
            if cp.returncode == 0:
                return [ln.strip().strip('"') for ln in cp.stdout.splitlines() if ln.strip()]
        except Exception:
            return []
    if shutil.which("nslookup"):
        try:
            cp = subprocess.run(
                ["nslookup", "-type=TXT", domain],
                capture_output=True,
                text=True,
                timeout=timeout + 1.0,
                check=False,
            )
            if cp.returncode == 0:
                out: list[str] = []
                for ln in cp.stdout.splitlines():
                    if "text =" in ln:
                        out.append(ln.split("text =", 1)[1].strip().strip('"'))
                return out
        except Exception:
            return []
    return []


def resolve_dns_seeds(
    domains: list[str] | None = None,
    *,
    resolver: Callable[[str], list[str]] | None = None,
    timeout: float = 2.0,
) -> list[SeedPeer]:
    """Resolve optional DNS TXT seed records into validated SeedPeer objects."""
    targets: list[str] = list(domains) if domains is not None else list(DEFAULT_DNS_SEEDS)
    env_doms = os.environ.get("SIOS_ANTS_DNS_SEEDS", "").strip()
    if env_doms and domains is None:
        for d in env_doms.split(","):
            d = d.strip()
            if d and d not in targets:
                targets.append(d)
    if not targets:
        return []
    lookup = resolver or (lambda dom: _system_txt_lookup(dom, timeout=timeout))
    out: list[SeedPeer] = []
    seen: set[tuple[str, int]] = set()
    for dom in targets:
        try:
            records = lookup(dom) or []
        except Exception:
            continue
        for rec in records:
            sp = parse_dns_txt_seed(rec)
            if sp is not None and (sp.host, sp.port) not in seen:
                seen.add((sp.host, sp.port))
                out.append(sp)
    return out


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
