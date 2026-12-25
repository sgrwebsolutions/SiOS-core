"""Launch Key Ceremony dry-run rehearsal (`sios release ceremony --dry-run`, ADR 0053)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sios.trust.provenance import build_provenance, sign_provenance, verify_provenance
from sios.updates.tuf import (
    TUFVerifier,
    generate_maintainer_key,
    make_root_metadata,
    rotate_root_metadata,
    sign_metadata,
)


@dataclass
class CeremonyDryRunReport:
    ok: bool
    k: int
    n: int
    root_v1_key_ids: list[str]
    root_v2_key_ids: list[str]
    rotation_verified: bool
    revocation_drill_blocked_revoked_key: bool
    provenance_verified: bool
    out_dir: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_key_ceremony_dry_run(out_dir: Path, *, k: int = 2, n: int = 3) -> CeremonyDryRunReport:
    """Rehearse offline k-of-n root ceremony, provenance signing, root rotation, and compromise/revocation drill."""
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)

    root_v1_pairs = [generate_maintainer_key(f"root-v1-{i+1}") for i in range(n)]
    root_v1_signers = [p[0] for p in root_v1_pairs]
    target_signer, target_meta = generate_maintainer_key("targets-1")

    keys_v1 = {s.node_id: m for s, m in root_v1_pairs}
    keys_v1[target_signer.node_id] = target_meta
    roles_v1 = {
        "root": {"keyids": [s.node_id for s in root_v1_signers], "threshold": k},
        "targets": {"keyids": [target_signer.node_id], "threshold": 1},
        "snapshot": {"keyids": [target_signer.node_id], "threshold": 1},
        "timestamp": {"keyids": [target_signer.node_id], "threshold": 1},
    }
    root_v1_body = make_root_metadata(version=1, keys=keys_v1, roles=roles_v1, now=now)
    root_v1 = sign_metadata(root_v1_body, root_v1_signers[:k])
    (out_dir / "root.v1.json").write_text(json.dumps(root_v1, indent=2) + "\n", encoding="utf-8")

    sample_art = out_dir / "sios-sample-bundle.tar.gz"
    sample_art.write_bytes(b"SiOS ceremony rehearsal artifact v1\n")
    stmt = build_provenance(sample_art, source_commit="ceremony-dry-run")
    env = sign_provenance(stmt, target_signer)
    (out_dir / "sios-sample-bundle.tar.gz.provenance.json").write_text(json.dumps(env, indent=2) + "\n", encoding="utf-8")
    prov_ok, _ = verify_provenance(env, artifact_path=sample_art, trusted_pubkeys_hex={target_signer.public})

    # Compromise & Rotation drill: revoke root #0, add replacement key, rotate v1 -> v2
    repl_signer, repl_meta = generate_maintainer_key("root-v2-replacement")
    root_v2_pairs = root_v1_pairs[1:] + [(repl_signer, repl_meta)]
    root_v2_signers = [p[0] for p in root_v2_pairs]
    keys_v2 = {s.node_id: m for s, m in root_v2_pairs}
    keys_v2[target_signer.node_id] = target_meta
    roles_v2 = {
        "root": {"keyids": [s.node_id for s in root_v2_signers], "threshold": k},
        "targets": {"keyids": [target_signer.node_id], "threshold": 1},
        "snapshot": {"keyids": [target_signer.node_id], "threshold": 1},
        "timestamp": {"keyids": [target_signer.node_id], "threshold": 1},
    }
    root_v2 = rotate_root_metadata(
        root_v1["signed"],
        new_keys=keys_v2,
        new_roles=roles_v2,
        old_signers=root_v1_signers[:k],
        new_signers=root_v2_signers[:k],
        now=now,
    )
    (out_dir / "root.v2.json").write_text(json.dumps(root_v2, indent=2) + "\n", encoding="utf-8")
    verifier = TUFVerifier(root_v1)
    rot_ok, rot_err = verifier.update_root(root_v2, now=now)

    revoked_key_id = root_v1_signers[0].node_id
    revoked_blocked = revoked_key_id not in (verifier.trusted_root["signed"]["roles"]["root"]["keyids"])
    ok = bool(prov_ok and rot_ok and revoked_blocked)
    if ok:
        summary = f"Ceremony dry-run OK ({k}-of-{n}): root v1->v2 rotation verified, revoked key {revoked_key_id[:10]}... excluded, SLSA provenance verified."
    else:
        summary = f"Ceremony dry-run FAILED: prov={prov_ok} rot={rot_ok} ({rot_err}) revoked_blocked={revoked_blocked}"
    return CeremonyDryRunReport(
        ok=ok,
        k=k,
        n=n,
        root_v1_key_ids=[s.node_id for s in root_v1_signers],
        root_v2_key_ids=[s.node_id for s in root_v2_signers],
        rotation_verified=rot_ok,
        revocation_drill_blocked_revoked_key=revoked_blocked,
        provenance_verified=prov_ok,
        out_dir=str(out_dir),
        summary=summary,
    )
