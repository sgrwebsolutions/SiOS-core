"""Stage A: Append-only Transparency Log with Merkle inclusion/consistency proofs & split-view gossip (ADR 0040).

Every published update is appended to a hash-chained Merkle log (RFC 6962 domain separation:
0x00 for leaves, 0x01 for internal nodes). Nodes gossip Signed Tree Heads (STHs) over Ants
to detect split-view attacks immediately.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

from sios.ants.packet import canonical
from sios.ants.signing import Signer, verify_signature
from sios.updates.tuf import iso_utc, utc_now


def _leaf_hash(data: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + data).digest()


def _node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _largest_power_of_two_less_than(n: int) -> int:
    k = 1
    while (k << 1) < n:
        k <<= 1
    return k


def merkle_root(leaves: list[bytes]) -> bytes:
    """Compute RFC-6962-style Merkle tree root over leaf hashes."""
    n = len(leaves)
    if n == 0:
        return hashlib.sha256(b"").digest()
    if n == 1:
        return leaves[0]
    k = _largest_power_of_two_less_than(n)
    return _node_hash(merkle_root(leaves[:k]), merkle_root(leaves[k:]))


def _inclusion_path(index: int, leaves: list[bytes]) -> list[bytes]:
    n = len(leaves)
    if n <= 1:
        return []
    k = _largest_power_of_two_less_than(n)
    if index < k:
        return _inclusion_path(index, leaves[:k]) + [merkle_root(leaves[k:])]
    return _inclusion_path(index - k, leaves[k:]) + [merkle_root(leaves[:k])]


def verify_inclusion(
    entry_payload: dict[str, Any],
    *,
    index: int,
    tree_size: int,
    root_hash_hex: str,
    proof_hex: list[str],
) -> bool:
    """Verify a Merkle inclusion proof for entry_payload at index in a tree of tree_size."""
    if index < 0 or index >= tree_size or tree_size <= 0:
        return False
    h = _leaf_hash(canonical(entry_payload))
    fn = index
    sn = tree_size - 1
    for sibling_hex in proof_hex:
        try:
            sib = bytes.fromhex(sibling_hex)
        except ValueError:
            return False
        if sn == 0:
            return False
        if (fn & 1) == 1 or fn == sn:
            h = _node_hash(sib, h)
            while (fn & 1) == 0 and fn != 0:
                fn >>= 1
                sn >>= 1
        else:
            h = _node_hash(h, sib)
        fn >>= 1
        sn >>= 1
    return sn == 0 and h.hex() == root_hash_hex


def _subproof(m: int, leaves: list[bytes], complete: bool) -> list[bytes]:
    n = len(leaves)
    if m == n:
        return [] if complete else [merkle_root(leaves)]
    k = _largest_power_of_two_less_than(n)
    if m <= k:
        return _subproof(m, leaves[:k], complete) + [merkle_root(leaves[k:])]
    return _subproof(m - k, leaves[k:], False) + [merkle_root(leaves[:k])]


def verify_consistency(
    old_size: int,
    old_root_hex: str,
    new_size: int,
    new_root_hex: str,
    proof_hex: list[str],
) -> bool:
    """Verify RFC 6962 consistency proof that new tree strictly extends old tree."""
    if old_size < 0 or new_size < old_size:
        return False
    if old_size == 0:
        return True
    if old_size == new_size:
        return old_root_hex == new_root_hex and len(proof_hex) == 0
    if not proof_hex:
        return False
    try:
        proof = [bytes.fromhex(x) for x in proof_hex]
    except ValueError:
        return False

    fn = old_size - 1
    sn = new_size - 1
    while (fn & 1) == 1:
        fn >>= 1
        sn >>= 1

    # If old_size is a power of 2, prepend old_root as starting hash
    if old_size & (old_size - 1) == 0:
        fr = bytes.fromhex(old_root_hex)
        sr = bytes.fromhex(old_root_hex)
        idx = 0
    else:
        fr = proof[0]
        sr = proof[0]
        idx = 1

    for c in proof[idx:]:
        if sn == 0:
            return False
        if (fn & 1) == 1 or fn == sn:
            fr = _node_hash(c, fr)
            sr = _node_hash(c, sr)
            while (fn & 1) == 0 and fn != 0:
                fn >>= 1
                sn >>= 1
        else:
            sr = _node_hash(sr, c)
        fn >>= 1
        sn >>= 1

    return sn == 0 and fr.hex() == old_root_hex and sr.hex() == new_root_hex


@dataclass
class SignedTreeHead:
    tree_size: int
    root_hash: str
    timestamp: str
    signatures: list[dict[str, str]] = field(default_factory=list)

    def body(self) -> dict[str, Any]:
        return {
            "tree_size": self.tree_size,
            "root_hash": self.root_hash,
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TransparencyLog:
    """In-memory / serializable append-only transparency log with Merkle proofs."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self._leaf_hashes: list[bytes] = []
        self.prev_chain_hash: str = "0" * 64

    def append(self, unit_id: str, *, kind: str, version: str, source: str = "mother") -> tuple[int, dict[str, Any]]:
        index = len(self.entries)
        entry = {
            "index": index,
            "unit_id": unit_id,
            "kind": kind,
            "version": version,
            "source": source,
            "prev_hash": self.prev_chain_hash,
        }
        lh = _leaf_hash(canonical(entry))
        self.entries.append(entry)
        self._leaf_hashes.append(lh)
        self.prev_chain_hash = lh.hex()
        return index, entry

    @property
    def tree_size(self) -> int:
        return len(self.entries)

    @property
    def root_hash(self) -> str:
        return merkle_root(self._leaf_hashes).hex()

    def sign_head(self, signers: list[Signer]) -> SignedTreeHead:
        sth = SignedTreeHead(
            tree_size=self.tree_size,
            root_hash=self.root_hash,
            timestamp=iso_utc(utc_now()),
        )
        raw = canonical(sth.body())
        for s in signers:
            sth.signatures.append({"keyid": s.node_id, "alg": s.alg, "sig": s.sign(raw)})
        return sth

    def prove_inclusion(self, index: int) -> list[str]:
        return [h.hex() for h in _inclusion_path(index, self._leaf_hashes)]

    def prove_consistency(self, old_size: int, new_size: int | None = None) -> list[str]:
        target_size = self.tree_size if new_size is None else new_size
        if old_size <= 0 or old_size >= target_size:
            return []
        return [h.hex() for h in _subproof(old_size, self._leaf_hashes[:target_size], True)]


def detect_split_view(
    observed_sths: list[SignedTreeHead],
    *,
    consistency_provider: Any | None = None,
) -> tuple[bool, str]:
    """Detect split-view attacks when Ants peers gossip Signed Tree Heads.

    Returns (split_view_detected, plain_explanation).
    """
    by_size: dict[int, SignedTreeHead] = {}
    for sth in observed_sths:
        if sth.tree_size in by_size:
            if by_size[sth.tree_size].root_hash != sth.root_hash:
                return True, (
                    f"Split-view attack detected at tree_size={sth.tree_size}: "
                    f"peers saw conflicting roots {by_size[sth.tree_size].root_hash[:12]} vs {sth.root_hash[:12]}."
                )
        else:
            by_size[sth.tree_size] = sth

    if consistency_provider is not None and len(by_size) >= 2:
        sizes = sorted(by_size.keys())
        for i in range(len(sizes) - 1):
            s1, s2 = sizes[i], sizes[i + 1]
            h1, h2 = by_size[s1], by_size[s2]
            proof = consistency_provider(s1, s2)
            if not verify_consistency(s1, h1.root_hash, s2, h2.root_hash, proof):
                return True, (
                    f"Transparency log consistency failure between size {s1} and {s2}: "
                    "log history was rewritten or forked."
                )
    return False, "No split-view detected."
