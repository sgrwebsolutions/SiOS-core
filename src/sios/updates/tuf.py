"""Stage A: TUF-style signed update metadata & offline root key tooling (ADR 0040).

Provides:
- Four TUF roles: root, targets, snapshot, timestamp (each versioned & expiring)
- k-of-n threshold Ed25519 maintainer signatures (reusing sios.ants.signing.Signer)
- Rollback protection (strict monotonic version numbers)
- Freeze protection (strict expiry enforcement against current UTC time)
- Atomic root key rotation (new root must satisfy BOTH old and new thresholds)
- Content-addressed UpdateUnit with hardware relevance filtering & delta_from
- Default release keys remain empty until the launch key ceremony.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sios.ants.packet import canonical, sha256_hex
from sios.ants.signing import Signer, verify_signature
from sios.protected import is_core_path

# Default release root keys stay intentionally empty until launch key ceremony.
DEFAULT_RELEASE_ROOT_KEYS: dict[str, str] = {}

VALID_UNIT_KINDS = ("recipe", "skill", "code_module", "model_manifest", "core")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


@dataclass
class UpdateUnit:
    """Content-addressed update unit (recipe, skill, code module, model manifest, or core)."""

    name: str
    kind: str
    version: str
    files: dict[str, str]
    hw_classes: list[str] = field(default_factory=lambda: ["any"])
    delta_from: str = ""
    summary: str = ""
    touches_core: bool = False
    unit_id: str = ""

    def __post_init__(self) -> None:
        if self.kind not in VALID_UNIT_KINDS:
            raise ValueError(f"invalid update unit kind: {self.kind}")
        if not self.touches_core:
            self.touches_core = (self.kind == "core") or any(is_core_path(p) for p in self.files)
        if not self.unit_id:
            self.unit_id = self.compute_id()

    def payload_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "version": self.version,
            "files": self.files,
            "hw_classes": self.hw_classes,
            "delta_from": self.delta_from,
            "summary": self.summary,
            "touches_core": self.touches_core,
        }

    def compute_id(self) -> str:
        return sha256_hex(canonical(self.payload_dict()))

    def verify_integrity(self) -> bool:
        return self.unit_id == self.compute_id()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UpdateUnit":
        return cls(**data)


def filter_units_for_node(
    units: list[UpdateUnit],
    *,
    hw_class: str = "mid",
    installed_ids: set[str] | None = None,
    pinned_names: set[str] | None = None,
    refused_ids: set[str] | None = None,
) -> list[UpdateUnit]:
    """Selective pull: pick only hardware-relevant, unrefused, unpinned, uninstalled units."""
    installed = installed_ids or set()
    pinned = pinned_names or set()
    refused = refused_ids or set()
    out: list[UpdateUnit] = []
    for u in units:
        if u.unit_id in installed or u.unit_id in refused or u.name in pinned:
            continue
        if "any" in u.hw_classes or hw_class in u.hw_classes:
            out.append(u)
    return out


# ---------------- Offline keygen / signing / rotation ----------------

def generate_maintainer_key(label: str = "maintainer") -> tuple[Signer, dict[str, str]]:
    """Generate an Ed25519 maintainer keypair (never commit private keys!)."""
    signer = Signer.generate()
    pub_entry = {"keyid": signer.node_id, "public": signer.public, "alg": signer.alg, "label": label}
    return signer, pub_entry


def save_keypair(signer: Signer, path: Path, *, label: str = "maintainer") -> None:
    """Save an offline keypair to a local file with 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "label": label,
        "keyid": signer.node_id,
        "alg": signer.alg,
        "public": signer.public,
        "secret_hex": signer.secret.hex(),
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_keypair(path: Path) -> Signer:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Signer(bytes.fromhex(data["secret_hex"]), alg=data.get("alg"))


def sign_metadata(signed_body: dict[str, Any], signers: list[Signer]) -> dict[str, Any]:
    """Sign a TUF metadata body with one or more maintainer Signers (k-of-n)."""
    raw = canonical(signed_body)
    sigs: list[dict[str, str]] = []
    seen: set[str] = set()
    for s in signers:
        if s.node_id in seen:
            continue
        seen.add(s.node_id)
        sigs.append({
            "keyid": s.node_id,
            "alg": s.alg,
            "sig": s.sign(raw),
        })
    return {"signed": signed_body, "signatures": sigs}


def verify_threshold(
    meta: dict[str, Any],
    *,
    authorized_keys: dict[str, dict[str, str]],
    threshold: int,
) -> tuple[bool, list[str], str]:
    """Verify k-of-n Ed25519 signatures over meta['signed']. Returns (ok, valid_keyids, reason)."""
    if not isinstance(meta, dict):
        return False, [], "malformed metadata envelope"
    signed_body = meta.get("signed")
    sigs = meta.get("signatures")
    if not isinstance(signed_body, dict) or not isinstance(sigs, list):
        return False, [], "malformed metadata envelope"
    if threshold < 1:
        return False, [], "invalid threshold"
    raw = canonical(signed_body)
    valid: list[str] = []
    seen: set[str] = set()
    for entry in sigs:
        kid = str(entry.get("keyid") or "")
        sig_hex = str(entry.get("sig") or "")
        alg = str(entry.get("alg") or "ed25519")
        if not kid or kid in seen or kid not in authorized_keys:
            continue
        pub = authorized_keys[kid]["public"]
        if verify_signature(pub, raw, sig_hex, alg):
            seen.add(kid)
            valid.append(kid)
    if len(valid) < threshold:
        return False, valid, f"below signature threshold ({len(valid)}/{threshold} valid)"
    return True, valid, "ok"


# ---------------- TUF Metadata Builders ----------------

def make_root_metadata(
    *,
    version: int,
    keys: dict[str, dict[str, str]],
    roles: dict[str, dict[str, Any]],
    expires_days: int = 365,
    governance_policy: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    t0 = now or utc_now()
    body: dict[str, Any] = {
        "role": "root",
        "version": version,
        "expires": iso_utc(t0 + timedelta(days=expires_days)),
        "keys": keys,
        "roles": roles,
    }
    if governance_policy is not None:
        body["governance_policy"] = governance_policy
    return body


def make_targets_metadata(
    *,
    version: int,
    units: list[UpdateUnit],
    expires_days: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    t0 = now or utc_now()
    return {
        "role": "targets",
        "version": version,
        "expires": iso_utc(t0 + timedelta(days=expires_days)),
        "targets": {
            u.unit_id: {
                "name": u.name,
                "kind": u.kind,
                "version": u.version,
                "hw_classes": u.hw_classes,
                "delta_from": u.delta_from,
                "touches_core": u.touches_core,
                "sha256": u.unit_id,
            }
            for u in units
        },
    }


def make_snapshot_metadata(
    *,
    version: int,
    targets_meta: dict[str, Any],
    expires_days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    t0 = now or utc_now()
    t_signed = targets_meta["signed"]
    return {
        "role": "snapshot",
        "version": version,
        "expires": iso_utc(t0 + timedelta(days=expires_days)),
        "meta": {
            "targets.json": {
                "version": t_signed["version"],
                "sha256": sha256_hex(canonical(targets_meta)),
            }
        },
    }


def make_timestamp_metadata(
    *,
    version: int,
    snapshot_meta: dict[str, Any],
    expires_hours: int = 24,
    now: datetime | None = None,
) -> dict[str, Any]:
    t0 = now or utc_now()
    s_signed = snapshot_meta["signed"]
    return {
        "role": "timestamp",
        "version": version,
        "expires": iso_utc(t0 + timedelta(hours=expires_hours)),
        "meta": {
            "snapshot.json": {
                "version": s_signed["version"],
                "sha256": sha256_hex(canonical(snapshot_meta)),
            }
        },
    }


def rotate_root_metadata(
    old_root_signed: dict[str, Any],
    *,
    new_keys: dict[str, dict[str, str]],
    new_roles: dict[str, dict[str, Any]],
    old_signers: list[Signer],
    new_signers: list[Signer],
    expires_days: int = 365,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create a rotated root(v+1) signed by BOTH old and new root signers."""
    body = make_root_metadata(
        version=int(old_root_signed["version"]) + 1,
        keys=new_keys,
        roles=new_roles,
        expires_days=expires_days,
        governance_policy=old_root_signed.get("governance_policy"),
        now=now,
    )
    return sign_metadata(body, list(old_signers) + list(new_signers))


# ---------------- TUF Client Verifier (Rollback + Freeze + Rotation) ----------------

class TUFVerifier:
    """Stateful TUF client verifier enforcing threshold signatures, expiry, rollback & rotation."""

    def __init__(self, trusted_root: dict[str, Any]) -> None:
        self.trusted_root = trusted_root
        self.versions: dict[str, int] = {
            "root": int(trusted_root["signed"]["version"]),
            "timestamp": 0,
            "snapshot": 0,
            "targets": 0,
        }

    def _role_keys_and_threshold(self, root_signed: dict[str, Any], role: str) -> tuple[dict[str, dict[str, str]], int]:
        role_def = root_signed["roles"][role]
        all_keys = root_signed["keys"]
        auth = {kid: all_keys[kid] for kid in role_def["keyids"] if kid in all_keys}
        return auth, int(role_def["threshold"])

    def _check_expiry_and_rollback(self, role: str, signed_body: dict[str, Any], now: datetime) -> tuple[bool, str]:
        if signed_body.get("role") != role:
            return False, f"role mismatch: expected {role}, got {signed_body.get('role')}"
        ver = int(signed_body.get("version", 0))
        if ver < self.versions.get(role, 0):
            return False, f"rollback attack detected on {role} (version {ver} < trusted {self.versions[role]})"
        expires = parse_iso_utc(str(signed_body["expires"]))
        if expires < now:
            return False, f"freeze/expiry attack detected on {role} (expired at {signed_body['expires']})"
        return True, "ok"

    def update_root(self, new_root: dict[str, Any], *, now: datetime | None = None) -> tuple[bool, str]:
        """Verify and apply a rotated root metadata file."""
        t_now = now or utc_now()
        old_signed = self.trusted_root["signed"]
        new_signed = new_root.get("signed", {})
        if int(new_signed.get("version", 0)) != int(old_signed["version"]) + 1:
            return False, f"root version must increment by 1 (got {new_signed.get('version')}, expected {int(old_signed['version']) + 1})"
        ok_exp, why_exp = self._check_expiry_and_rollback("root", new_signed, t_now)
        if not ok_exp:
            return False, why_exp

        # Must satisfy OLD root threshold
        old_keys, old_k = self._role_keys_and_threshold(old_signed, "root")
        ok_old, _, why_old = verify_threshold(new_root, authorized_keys=old_keys, threshold=old_k)
        if not ok_old:
            return False, f"new root failed old root threshold: {why_old}"

        # Must satisfy NEW root threshold
        new_keys, new_k = self._role_keys_and_threshold(new_signed, "root")
        ok_new, _, why_new = verify_threshold(new_root, authorized_keys=new_keys, threshold=new_k)
        if not ok_new:
            return False, f"new root failed new root threshold: {why_new}"

        self.trusted_root = new_root
        self.versions["root"] = int(new_signed["version"])
        return True, f"rotated root to v{self.versions['root']}"

    def verify_bundle(
        self,
        *,
        timestamp_meta: dict[str, Any],
        snapshot_meta: dict[str, Any],
        targets_meta: dict[str, Any],
        unit: UpdateUnit,
        now: datetime | None = None,
    ) -> tuple[bool, dict[str, Any], str]:
        """Verify full TUF chain (timestamp -> snapshot -> targets -> unit hash)."""
        t_now = now or utc_now()
        root_signed = self.trusted_root["signed"]

        # Check root itself is not expired
        if parse_iso_utc(str(root_signed["expires"])) < t_now:
            return False, {}, "trusted root metadata is expired"

        # 1. Timestamp
        ts_keys, ts_k = self._role_keys_and_threshold(root_signed, "timestamp")
        ok, ts_signers, why = verify_threshold(timestamp_meta, authorized_keys=ts_keys, threshold=ts_k)
        if not ok:
            return False, {}, f"timestamp signature failed: {why}"
        ok, why = self._check_expiry_and_rollback("timestamp", timestamp_meta["signed"], t_now)
        if not ok:
            return False, {}, why

        # 2. Snapshot (hash & version must match timestamp!)
        snap_ref = timestamp_meta["signed"]["meta"]["snapshot.json"]
        if sha256_hex(canonical(snapshot_meta)) != snap_ref["sha256"]:
            return False, {}, "snapshot hash mismatch against timestamp"
        sn_keys, sn_k = self._role_keys_and_threshold(root_signed, "snapshot")
        ok, sn_signers, why = verify_threshold(snapshot_meta, authorized_keys=sn_keys, threshold=sn_k)
        if not ok:
            return False, {}, f"snapshot signature failed: {why}"
        ok, why = self._check_expiry_and_rollback("snapshot", snapshot_meta["signed"], t_now)
        if not ok:
            return False, {}, why
        if int(snapshot_meta["signed"]["version"]) != int(snap_ref["version"]):
            return False, {}, "snapshot version mismatch against timestamp"

        # 3. Targets (hash & version must match snapshot!)
        targ_ref = snapshot_meta["signed"]["meta"]["targets.json"]
        if sha256_hex(canonical(targets_meta)) != targ_ref["sha256"]:
            return False, {}, "targets hash mismatch against snapshot"
        tg_keys, tg_k = self._role_keys_and_threshold(root_signed, "targets")
        ok, tg_signers, why = verify_threshold(targets_meta, authorized_keys=tg_keys, threshold=tg_k)
        if not ok:
            return False, {}, f"targets signature failed: {why}"
        ok, why = self._check_expiry_and_rollback("targets", targets_meta["signed"], t_now)
        if not ok:
            return False, {}, why

        # 4. Unit content-address & presence in targets
        if not unit.verify_integrity():
            return False, {}, f"tampered update unit '{unit.name}': content hash mismatch"
        if unit.unit_id not in targets_meta["signed"]["targets"]:
            return False, {}, f"update unit '{unit.unit_id[:12]}' not listed in signed targets metadata"

        # Commit monotonic versions on success
        self.versions["timestamp"] = max(self.versions["timestamp"], int(timestamp_meta["signed"]["version"]))
        self.versions["snapshot"] = max(self.versions["snapshot"], int(snapshot_meta["signed"]["version"]))
        self.versions["targets"] = max(self.versions["targets"], int(targets_meta["signed"]["version"]))

        proof = {
            "root_version": self.versions["root"],
            "targets_version": int(targets_meta["signed"]["version"]),
            "targets_signers": tg_signers,
            "snapshot_signers": sn_signers,
            "timestamp_signers": ts_signers,
            "unit_id": unit.unit_id,
        }
        return True, proof, "verified"
