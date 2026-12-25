"""Stage B: Ants Chain — replicated peer-attested update blockchain (ADR 0041).

Zero-mining, zero-energy-waste consensus between SiOS peers:
- Blocks are hash-chained and list accepted UpdateUnit IDs plus peer attestations.
- Attestations are privacy-safe: only a coarse hardware class bucket ("weak"|"mid"|"strong"),
  sandbox pass boolean, and numeric score delta — scrubbed via sios.ants.scrub.
- Sybil resistance: Ed25519 signature + lightweight anti-spam PoW nonce + peer reputation
  + peer age + strict /16 subnet dominance cap + minimum distinct ASN diversity.
- BFT-ish finality & fork choice: each block needs >= k diverse valid attestations;
  between competing valid chains, nodes pick the highest cumulative valid attestation
  weight, breaking ties by longest chain, then lexicographically lowest tip hash.
- Every node still enforces the local Safety Gate & Protected-Core Guard regardless of consensus.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

from sios.ants import TIERS
from sios.ants.packet import canonical, sha256_hex
from sios.ants.scrub import privacy_findings
from sios.ants.signing import Signer, verify_signature
from sios.updates.tuf import iso_utc, utc_now


def compute_pow_nonce(attester_id: str, unit_id: str, difficulty_zeros: int = 2) -> str:
    """Find a lightweight anti-spam PoW nonce (millisecond cost, zero mining waste)."""
    prefix = "0" * max(0, difficulty_zeros)
    n = 0
    while True:
        nonce = str(n)
        digest = hashlib.sha256(f"{attester_id}:{unit_id}:{nonce}".encode("utf-8")).hexdigest()
        if digest.startswith(prefix):
            return nonce
        n += 1


def verify_pow_nonce(attester_id: str, unit_id: str, nonce: str, difficulty_zeros: int = 2) -> bool:
    if difficulty_zeros <= 0:
        return True
    digest = hashlib.sha256(f"{attester_id}:{unit_id}:{nonce}".encode("utf-8")).hexdigest()
    return digest.startswith("0" * difficulty_zeros)


@dataclass
class ConsensusConfig:
    """Configurable BFT-ish attestation threshold & Sybil-resistance parameters."""

    min_attestations: int = 5
    min_reputation: float = 0.5
    min_age_days: int = 7
    max_per_subnet16: int = 1  # No single /16 subnet may dominate!
    min_distinct_asns: int = 3
    pow_difficulty_zeros: int = 2


@dataclass
class Attestation:
    """Privacy-safe peer attestation: 'tested OK on hw class X'."""

    unit_id: str
    hw_class: str
    sandbox_ok: bool
    score_delta: float
    attester_id: str
    attester_pub: str
    alg: str
    ip_subnet_16: str  # coarse /16 bucket (e.g. "198.51"), never full IP!
    asn: int
    reputation: float
    age_days: int
    pow_nonce: str
    timestamp: str
    sig: str = ""

    def unsigned_body(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id,
            "hw_class": self.hw_class,
            "sandbox_ok": self.sandbox_ok,
            "score_delta": round(float(self.score_delta), 4),
            "attester_id": self.attester_id,
            "attester_pub": self.attester_pub,
            "alg": self.alg,
            "ip_subnet_16": self.ip_subnet_16,
            "asn": int(self.asn),
            "reputation": round(float(self.reputation), 3),
            "age_days": int(self.age_days),
            "pow_nonce": self.pow_nonce,
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def create(
        cls,
        signer: Signer,
        *,
        unit_id: str,
        hw_class: str,
        sandbox_ok: bool,
        score_delta: float,
        ip_subnet_16: str,
        asn: int,
        reputation: float = 0.8,
        age_days: int = 30,
        pow_difficulty: int = 2,
    ) -> "Attestation":
        if hw_class not in TIERS:
            raise ValueError(f"invalid hw_class {hw_class!r}")
        nonce = compute_pow_nonce(signer.node_id, unit_id, pow_difficulty)
        att = cls(
            unit_id=unit_id,
            hw_class=hw_class,
            sandbox_ok=sandbox_ok,
            score_delta=score_delta,
            attester_id=signer.node_id,
            attester_pub=signer.public,
            alg=signer.alg,
            ip_subnet_16=ip_subnet_16,
            asn=asn,
            reputation=reputation,
            age_days=age_days,
            pow_nonce=nonce,
            timestamp=iso_utc(utc_now()),
        )
        att.sig = signer.sign(canonical(att.unsigned_body()))
        return att


def verify_official_update_signature(
    unit_body: dict[str, Any],
    sig: str,
    alg: str,
    *,
    pinned_maintainer_pub: str,
) -> tuple[bool, str]:
    """Verify an official OS update against a pinned maintainer Ed25519 root key."""
    if not pinned_maintainer_pub or not sig:
        return False, "missing pinned maintainer key or signature"
    ok = verify_signature(pinned_maintainer_pub, canonical(unit_body), sig, alg)
    return (True, "verified by pinned maintainer root key") if ok else (False, "invalid maintainer root signature")


def validate_attestations(
    unit_id: str,
    attestations: list[Attestation],
    config: ConsensusConfig | None = None,
    *,
    trusted_peers: dict[str, dict[str, Any]] | None = None,
) -> tuple[bool, list[Attestation], str]:
    """Validate peer attestations using ONLY locally registered trusted_peers (never self-reported reputation/age/ASN)."""
    cfg = config or ConsensusConfig()
    if not trusted_peers:
        return False, [], "self-reported peer voting rejected (Sybil protection): registered trusted_peers registry required"
    accepted: list[Attestation] = []
    seen_peers: set[str] = set()
    subnet_counts: dict[str, int] = {}
    asns: set[int] = set()

    for att in attestations:
        if att.unit_id != unit_id:
            continue
        if not att.sandbox_ok:
            continue
        if att.hw_class not in TIERS:
            continue
        if att.attester_id in seen_peers:
            continue
        # Privacy check: never allow personal data in attestations
        if privacy_findings(att.unsigned_body()):
            continue
        # Signature check
        if not verify_signature(att.attester_pub, canonical(att.unsigned_body()), att.sig, att.alg):
            continue
        # PoW-light anti-spam check
        if not verify_pow_nonce(att.attester_id, unit_id, att.pow_nonce, cfg.pow_difficulty_zeros):
            continue
        # NEVER trust self-reported reputation, age_days, subnet, or ASN from the packet!
        reg = trusted_peers.get(att.attester_id)
        if not reg or reg.get("pub") != att.attester_pub:
            continue
        reg_rep = float(reg.get("reputation", 0.0))
        reg_age = int(reg.get("age_days", 0))
        reg_sub = str(reg.get("ip_subnet_16", ""))
        reg_asn = str(reg.get("asn", ""))
        if reg_rep < cfg.min_reputation or reg_age < cfg.min_age_days:
            continue
        if not reg_sub or not reg_asn:
            continue
        if subnet_counts.get(reg_sub, 0) >= cfg.max_per_subnet16:
            continue

        seen_peers.add(att.attester_id)
        subnet_counts[reg_sub] = subnet_counts.get(reg_sub, 0) + 1
        asns.add(reg_asn)
        accepted.append(att)

    if len(accepted) < cfg.min_attestations:
        return (
            False,
            accepted,
            f"insufficient diverse attestations ({len(accepted)}/{cfg.min_attestations} after Sybil/subnet filter)",
        )
    if len(asns) < min(cfg.min_distinct_asns, cfg.min_attestations):
        return (
            False,
            accepted,
            f"insufficient ASN diversity ({len(asns)}/{cfg.min_distinct_asns} distinct ASNs)",
        )
    return True, accepted, "consensus reached"


@dataclass
class UpdateBlock:
    height: int
    prev_hash: str
    timestamp: str
    unit_ids: list[str]
    attestations: list[dict[str, Any]]
    proposer_id: str
    block_hash: str = ""

    def header_body(self) -> dict[str, Any]:
        return {
            "height": self.height,
            "prev_hash": self.prev_hash,
            "timestamp": self.timestamp,
            "unit_ids": self.unit_ids,
            "attestations": self.attestations,
            "proposer_id": self.proposer_id,
        }

    def compute_hash(self) -> str:
        return sha256_hex(canonical(self.header_body()))

    def __post_init__(self) -> None:
        if not self.block_hash:
            self.block_hash = self.compute_hash()


class AntsChain:
    """Replicated append-only Ants Chain of attested update blocks."""

    GENESIS_HASH = "0" * 64

    def __init__(self, config: ConsensusConfig | None = None, *, trusted_peers: dict[str, dict[str, Any]] | None = None) -> None:
        self.config = config or ConsensusConfig()
        self.trusted_peers: dict[str, dict[str, Any]] = dict(trusted_peers or {})
        self.blocks: list[UpdateBlock] = []
        self.proposals: dict[str, dict[str, Any]] = {}  # opt-in peer proposals

    @property
    def tip_hash(self) -> str:
        return self.blocks[-1].block_hash if self.blocks else self.GENESIS_HASH

    @property
    def height(self) -> int:
        return len(self.blocks)

    def propose_unit(self, unit_id: str, *, proposer_id: str, opted_in: bool) -> tuple[bool, str]:
        """Peer-proposed improvement (strictly opt-in)."""
        if not opted_in:
            return False, "Contribution refused: peer has not opted in to sharing improvements."
        self.proposals[unit_id] = {"unit_id": unit_id, "proposer_id": proposer_id, "at": iso_utc(utc_now())}
        return True, f"Proposed {unit_id[:12]} to Ants peers for reproduction and attestation."

    def append_block(
        self,
        *,
        unit_ids: list[str],
        attestations: list[Attestation],
        proposer_id: str,
    ) -> tuple[bool, UpdateBlock | None, str]:
        """Finalize and append a new block if every unit meets diverse attestation consensus."""
        if not unit_ids:
            return False, None, "empty block"
        valid_atts: list[dict[str, Any]] = []
        for uid in unit_ids:
            ok, accepted, why = validate_attestations(uid, attestations, self.config, trusted_peers=self.trusted_peers)
            if not ok:
                return False, None, f"unit {uid[:12]} failed consensus: {why}"
            valid_atts.extend(a.to_dict() for a in accepted)

        block = UpdateBlock(
            height=self.height + 1,
            prev_hash=self.tip_hash,
            timestamp=iso_utc(utc_now()),
            unit_ids=list(unit_ids),
            attestations=valid_atts,
            proposer_id=proposer_id,
        )
        self.blocks.append(block)
        return True, block, "block finalized"

    def verify_chain(self) -> tuple[bool, int, str]:
        """Verify full hash-chain integrity and every block's consensus attestations.

        Returns (ok, total_valid_attestations, reason).
        """
        prev = self.GENESIS_HASH
        total_weight = 0
        for idx, blk in enumerate(self.blocks, start=1):
            if blk.height != idx:
                return False, 0, f"bad height at index {idx}"
            if blk.prev_hash != prev:
                return False, 0, f"broken prev_hash link at height {idx}"
            if blk.block_hash != blk.compute_hash():
                return False, 0, f"tampered block_hash at height {idx}"
            atts = [Attestation(**a) for a in blk.attestations]
            for uid in blk.unit_ids:
                ok, accepted, why = validate_attestations(uid, atts, self.config, trusted_peers=self.trusted_peers)
                if not ok:
                    return False, 0, f"block {idx} consensus invalid: {why}"
                total_weight += len(accepted)
            prev = blk.block_hash
        return True, total_weight, "valid"

    def find_unit_block(self, unit_id: str) -> UpdateBlock | None:
        for blk in self.blocks:
            if unit_id in blk.unit_ids:
                return blk
        return None


def select_canonical_chain(chains: list[AntsChain]) -> tuple[AntsChain | None, str]:
    """Fork choice rule: highest cumulative valid attestation weight -> longest chain -> lowest tip hash."""
    best: AntsChain | None = None
    best_key: tuple[int, int, str] | None = None
    for ch in chains:
        ok, weight, _ = ch.verify_chain()
        if not ok:
            continue
        # Compare: higher weight wins, then higher length, then lower tip hash (tie-breaker)
        key = (weight, ch.height, ch.tip_hash)
        if best is None or best_key is None:
            best, best_key = ch, key
        else:
            if (key[0], key[1]) > (best_key[0], best_key[1]) or (
                (key[0], key[1]) == (best_key[0], best_key[1]) and key[2] < best_key[2]
            ):
                best, best_key = ch, key
    if best is None:
        return None, "no valid chain found"
    return best, f"selected canonical chain height={best.height} weight={best_key[0]}"  # type: ignore[index]
