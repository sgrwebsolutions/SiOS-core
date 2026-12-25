"""Unified plain-English artifact trust verifier (`sios trust verify`, ADR 0053)."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sios.ants.signing import verify_signature
from sios.trust.provenance import sha256_file, verify_provenance


@dataclass
class TrustReport:
    ok: bool
    target: str
    kind: str
    sha256: str
    checks: list[str] = field(default_factory=list)
    explanation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target": self.target,
            "kind": self.kind,
            "sha256": self.sha256,
            "checks": self.checks,
            "explanation": self.explanation,
        }


def verify_artifact(
    target_path: Path,
    *,
    sig_path: Path | None = None,
    pubkey_hex: str | None = None,
    ca_file: Path | None = None,
    minisign_pub: Path | None = None,
    provenance_path: Path | None = None,
) -> TrustReport:
    """Verify a file, bundle, image, Windows .exe, minisign archive, or provenance JSON."""
    p = target_path.resolve()
    if not p.exists():
        return TrustReport(False, str(p), "missing", "", [], f"File not found: {p}")

    digest = sha256_file(p)
    checks: list[str] = []

    if p.name.endswith(".provenance.json"):
        env = json.loads(p.read_text(encoding="utf-8"))
        trusted = {pubkey_hex} if pubkey_hex else None
        ok, msg = verify_provenance(env, trusted_pubkeys_hex=trusted)
        checks.append(msg)
        return TrustReport(ok, str(p), "provenance", digest, checks, ("Trusted: " if ok else "UNTRUSTED: ") + msg)

    if p.suffix.lower() == ".exe":
        ossl = shutil.which("osslsigncode")
        if not ossl:
            return TrustReport(False, str(p), "windows_pe", digest, ["osslsigncode missing"], "Cannot verify Windows signature: osslsigncode is not installed.")
        cmd = [ossl, "verify"]
        if ca_file:
            cmd += ["-CAfile", str(ca_file)]
        cmd += ["-in", str(p)]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ok = proc.returncode == 0
        msg = "Windows Authenticode signature is valid." if ok else f"Windows Authenticode signature FAILED ({(proc.stderr or proc.stdout).strip()[:160]})"
        checks.append(msg)
        return TrustReport(ok, str(p), "windows_pe", digest, checks, ("Trusted: " if ok else "UNTRUSTED: ") + msg)

    msig = Path(str(p) + ".minisig")
    if minisign_pub and msig.exists():
        ms = shutil.which("minisign")
        if not ms:
            return TrustReport(False, str(p), "minisign", digest, ["minisign missing"], "minisign is not installed.")
        proc = subprocess.run([ms, "-V", "-p", str(minisign_pub), "-m", str(p)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ok = proc.returncode == 0
        msg = "Minisign detached signature is valid." if ok else "Minisign detached signature FAILED (file may be tampered)."
        checks.append(msg)
        return TrustReport(ok, str(p), "minisign", digest, checks, ("Trusted: " if ok else "UNTRUSTED: ") + msg)

    prov_p = provenance_path or Path(str(p) + ".provenance.json")
    if prov_p.exists():
        env = json.loads(prov_p.read_text(encoding="utf-8"))
        trusted = {pubkey_hex} if pubkey_hex else None
        ok, msg = verify_provenance(env, artifact_path=p, trusted_pubkeys_hex=trusted)
        checks.append(msg)
        if not ok:
            return TrustReport(False, str(p), "artifact+provenance", digest, checks, "UNTRUSTED: " + msg)
        if not sig_path:
            return TrustReport(True, str(p), "artifact+provenance", digest, checks, "Trusted: " + msg)

    sp = sig_path or Path(str(p) + ".sig")
    if sp.exists() and pubkey_hex:
        sig_hex = sp.read_text(encoding="utf-8").strip()
        ok = verify_signature(pubkey_hex, digest.encode("utf-8"), sig_hex, "ed25519")
        if ok:
            msg = f"Ed25519 signature matches SHA-256 {digest[:16]}... (key {pubkey_hex[:12]}...)."
        else:
            msg = "Ed25519 signature MISMATCH - file was modified or signed by an untrusted key."
        checks.append(msg)
        return TrustReport(ok, str(p), "ed25519_detached", digest, checks, ("Trusted: " if ok else "UNTRUSTED: ") + msg)

    return TrustReport(
        False,
        str(p),
        "unsigned",
        digest,
        ["No signature or provenance sidecar found"],
        f"UNTRUSTED (unsigned): SHA-256 is {digest[:16]}..., but no signature or provenance file was provided.",
    )
