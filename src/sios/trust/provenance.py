"""Sigstore-style SLSA v1.0 provenance attestations & reproducible-build checks (ADR 0053)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.ants.packet import canonical
from sios.ants.signing import Signer, verify_signature

SLSA_PREDICATE_TYPE = "https://slsa.dev/provenance/v1"
INTOTO_STATEMENT_TYPE = "https://in-toto.io/Statement/v1"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_provenance(
    artifact_path: Path,
    *,
    builder_id: str = "https://sios.invalid/builders/local-reproducible",
    source_uri: str = "git+https://github.com/sgrwebsolutions/SiOS-core",
    source_commit: str = "",
    build_command: list[str] | None = None,
) -> dict[str, Any]:
    """Create an in-toto / SLSA v1.0 provenance statement for an artifact."""
    digest = sha256_file(artifact_path)
    return {
        "_type": INTOTO_STATEMENT_TYPE,
        "subject": [{"name": artifact_path.name, "digest": {"sha256": digest}}],
        "predicateType": SLSA_PREDICATE_TYPE,
        "predicate": {
            "buildDefinition": {
                "buildType": "https://sios.invalid/build/v1",
                "externalParameters": {
                    "source": source_uri,
                    "commit": source_commit,
                    "command": build_command or [],
                },
            },
            "runDetails": {
                "builder": {"id": builder_id},
                "metadata": {"finishedOn": datetime.now(timezone.utc).isoformat()},
            },
        },
    }


def sign_provenance(statement: dict[str, Any], signer: Signer) -> dict[str, Any]:
    """Wrap a SLSA statement in an Ed25519-signed envelope."""
    payload = canonical(statement)
    return {
        "statement": statement,
        "signature": {
            "alg": "ed25519",
            "key_id": signer.node_id,
            "public_key_hex": signer.public,
            "sig_hex": signer.sign(payload),
        },
    }


def verify_provenance(
    envelope: dict[str, Any],
    *,
    artifact_path: Path | None = None,
    trusted_pubkeys_hex: set[str] | None = None,
) -> tuple[bool, str]:
    """Verify SLSA provenance signature, optional trusted key pinning, and artifact SHA-256."""
    stmt = envelope.get("statement")
    sig = envelope.get("signature") or {}
    if not isinstance(stmt, dict) or not isinstance(sig, dict):
        return False, "Malformed provenance envelope"
    pub = str(sig.get("public_key_hex") or "")
    sig_hex = str(sig.get("sig_hex") or "")
    if trusted_pubkeys_hex is not None and pub not in trusted_pubkeys_hex:
        return False, f"Provenance signer key {pub[:16]}... is NOT in the trusted keyring"
    if not verify_signature(pub, canonical(stmt), sig_hex, "ed25519"):
        return False, "Provenance Ed25519 signature is INVALID (attestation tampered)"
    subjects = stmt.get("subject") or []
    if artifact_path is not None:
        if not subjects:
            return False, "Provenance has no subjects"
        want = str((subjects[0].get("digest") or {}).get("sha256") or "")
        got = sha256_file(artifact_path)
        if got != want:
            return False, f"Artifact SHA-256 mismatch against provenance (got {got[:16]}..., want {want[:16]}...)"
    builder = ((stmt.get("predicate") or {}).get("runDetails") or {}).get("builder", {}).get("id", "unknown")
    return True, f"SLSA provenance verified (builder={builder}, key={pub[:12]}...)"


@dataclass
class ReproducibleCompareResult:
    reproducible: bool
    sha256_a: str
    sha256_b: str
    size_a: int
    size_b: int
    summary: str


def compare_reproducible_builds(path_a: Path, path_b: Path) -> ReproducibleCompareResult:
    """Compare two independent builds of the same target for bit-for-bit reproducibility."""
    sa = sha256_file(path_a)
    sb = sha256_file(path_b)
    sza = path_a.stat().st_size
    szb = path_b.stat().st_size
    same = (sa == sb and sza == szb)
    if same:
        msg = f"Bit-for-bit reproducible: both builds match SHA-256 {sa[:16]}... ({sza} bytes)."
    else:
        msg = f"NOT reproducible: build A ({sa[:16]}..., {sza} B) != build B ({sb[:16]}..., {szb} B)."
    return ReproducibleCompareResult(reproducible=same, sha256_a=sa, sha256_b=sb, size_a=sza, size_b=szb, summary=msg)
