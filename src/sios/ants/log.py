"""Public append-only, hash-chained Merkle log of Hive packets.

Layout of a log directory (works as a plain folder or a git mirror)::

    <log>/entries/00000001-<entry hash>.json
    <log>/packets/<packet id>.json
    <log>/heads/<head hash>.json        # signed checkpoints from bees

Each entry stores its index, the hash of the previous entry, the packet id
and the packet. The entry hash covers all of that, so editing, removing or
reordering any entry breaks the chain. The Merkle root over all entry
hashes lets a mirror prove that an entry is included.

Limitation (v0): the chain detects tampering inside one copy, but a mirror
could show different bees different histories ("split view") or quietly drop
the tail. Signed heads let bees compare what they saw; gossip between
mirrors and witness cosigning are planned for Hive v1.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from sios.ants.packet import canonical, check_signature, packet_id, sha256_hex
from sios.ants.signing import Signer, verify_signature

GENESIS = "0" * 64


def merkle_root(leaves: list[str]) -> str:
    if not leaves:
        return GENESIS
    level = [bytes.fromhex(h) for h in leaves]
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [hashlib_pair(level[i], level[i + 1]) for i in range(0, len(level), 2)]
    return level[0].hex()


def hashlib_pair(a: bytes, b: bytes) -> bytes:
    import hashlib

    return hashlib.sha256(b"\x01" + a + b).digest()


def entry_hash(index: int, prev: str, pid: str, packet: dict[str, Any]) -> str:
    return sha256_hex(b"\x00" + canonical({"index": index, "prev": prev, "packet_id": pid, "packet": packet}))


class HiveLog:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.entries_dir = self.root / "entries"
        self.packets_dir = self.root / "packets"
        self.heads_dir = self.root / "heads"

    def ensure(self) -> None:
        for d in (self.entries_dir, self.packets_dir, self.heads_dir):
            d.mkdir(parents=True, exist_ok=True)

    def entries(self) -> list[dict[str, Any]]:
        if not self.entries_dir.is_dir():
            return []
        out = []
        for path in sorted(self.entries_dir.glob("*.json")):
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                out.append({"_corrupt": path.name})
        return out

    def head(self) -> tuple[int, str, str]:
        """Return (size, last entry hash, merkle root)."""
        entries = self.entries()
        hashes = [str(e.get("hash", "")) for e in entries]
        return len(entries), (hashes[-1] if hashes else GENESIS), merkle_root(hashes)

    def append(self, packet: dict[str, Any]) -> dict[str, Any]:
        ok, why = check_signature(packet)
        if not ok:
            raise ValueError(f"refusing to append: {why}")
        self.ensure()
        entries = self.entries()
        index = len(entries) + 1
        prev = entries[-1]["hash"] if entries else GENESIS
        pid = packet_id(packet)
        entry = {"index": index, "prev": prev, "packet_id": pid, "packet": packet}
        entry["hash"] = entry_hash(index, prev, pid, packet)
        self._write_new(self.packets_dir / f"{pid}.json", packet)
        self._write_new(self.entries_dir / f"{index:08d}-{entry['hash']}.json", entry)
        return entry

    @staticmethod
    def _write_new(path: Path, data: dict[str, Any]) -> None:
        if path.exists():
            return  # content-addressed: identical content already stored
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def verify(self) -> tuple[bool, str]:
        """Check the chain, every entry hash, every packet id and signature."""
        prev = GENESIS
        for position, entry in enumerate(self.entries(), start=1):
            if "_corrupt" in entry:
                return False, f"entry file {entry['_corrupt']} is unreadable"
            try:
                index, pid, packet = entry["index"], entry["packet_id"], entry["packet"]
            except (KeyError, TypeError):
                return False, f"entry {position} is malformed"
            if index != position:
                return False, f"entry {position} has index {index} (missing or reordered entry)"
            if entry.get("prev") != prev:
                return False, f"entry {position} does not link to the previous entry"
            if packet_id(packet) != pid:
                return False, f"entry {position}: packet content does not match its id"
            if entry_hash(index, prev, pid, packet) != entry.get("hash"):
                return False, f"entry {position} was changed"
            ok, why = check_signature(packet)
            if not ok:
                return False, f"entry {position}: {why}"
            stored = self.packets_dir / f"{pid}.json"
            if stored.is_file():
                try:
                    if packet_id(json.loads(stored.read_text(encoding="utf-8"))) != pid:
                        return False, f"stored packet {pid[:12]} was changed"
                except (OSError, json.JSONDecodeError):
                    return False, f"stored packet {pid[:12]} is unreadable"
            prev = entry["hash"]
        return True, ""

    def check_consistency(self, known_size: int, known_head: str) -> tuple[bool, str]:
        """Detect truncation or rewriting compared with a head this bee saw before."""
        entries = self.entries()
        if known_size == 0:
            return True, ""
        if len(entries) < known_size:
            return False, "the log got shorter than last time (history was removed)"
        if entries[known_size - 1].get("hash") != known_head:
            return False, "the log history differs from what this bee saw before (rewritten)"
        return True, ""

    def publish_head(self, signer: Signer) -> dict[str, Any]:
        size, last, root = self.head()
        head = {"size": size, "head": last, "merkle_root": root, "author": signer.public, "alg": signer.alg}
        head["sig"] = signer.sign(canonical(head))
        self.ensure()
        self._write_new(self.heads_dir / f"{sha256_hex(canonical(head))}.json", head)
        return head

    def signed_heads(self) -> list[dict[str, Any]]:
        out = []
        if not self.heads_dir.is_dir():
            return out
        for path in sorted(self.heads_dir.glob("*.json")):
            try:
                head = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            unsigned = {k: v for k, v in head.items() if k != "sig"}
            if verify_signature(str(head.get("author", "")), canonical(unsigned), str(head.get("sig", "")), str(head.get("alg", ""))):
                out.append(head)
        return out

    def packets(self, ptype: str | None = None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Return (entry, packet) pairs, optionally filtered by packet type."""
        pairs = [(e, e["packet"]) for e in self.entries() if isinstance(e.get("packet"), dict)]
        return [(e, p) for e, p in pairs if ptype is None or p.get("type") == ptype]


# Canonical Ants alias (HiveLog kept for backwards compatibility)
AntsLog = HiveLog
