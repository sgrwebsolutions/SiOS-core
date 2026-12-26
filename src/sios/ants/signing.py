"""Pluggable signing for Hive packets and log entries.

Preferred backend: Ed25519 from the ``cryptography`` package (asymmetric, so
anyone can verify a bee's signature with its public key and nobody can forge
it). If ``cryptography`` is missing, the stdlib HMAC-SHA256 fallback is used.
That fallback is symmetric: verification needs the secret, so it is only fit
for a single machine or tests, never for a real network. ``sios hive status``
reports which backend is active.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

try:  # optional dependency
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    HAVE_ED25519 = True
except ImportError:  # pragma: no cover - depends on the environment
    HAVE_ED25519 = False
    InvalidSignature = ValueError  # type: ignore[assignment,misc]


def backend_name() -> str:
    return "ed25519" if HAVE_ED25519 else "hmac-sha256 (fallback, single-machine only)"


class Signer:
    """A bee's identity: a key pair plus a short id derived from the public key."""

    def __init__(self, secret: bytes, alg: str | None = None) -> None:
        self.alg = alg or ("ed25519" if HAVE_ED25519 else "hmac-sha256")
        self.secret = secret
        if self.alg == "ed25519":
            if not HAVE_ED25519:
                raise RuntimeError("ed25519 keys need the 'cryptography' package")
            key = Ed25519PrivateKey.from_private_bytes(secret)
            self.public = key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            ).hex()
        else:
            self.public = "hmac:" + hashlib.sha256(b"sios-hive-pub:" + secret).hexdigest()

    @classmethod
    def generate(cls) -> "Signer":
        return cls(os.urandom(32))

    @property
    def node_id(self) -> str:
        return hashlib.sha256(self.public.encode()).hexdigest()[:16]

    def sign(self, data: bytes) -> str:
        if self.alg == "ed25519":
            return Ed25519PrivateKey.from_private_bytes(self.secret).sign(data).hex()
        return hmac.new(self.secret, data, hashlib.sha256).hexdigest()

    def to_dict(self) -> dict[str, str]:
        return {"alg": self.alg, "secret": self.secret.hex()}

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> "Signer":
        return cls(bytes.fromhex(data["secret"]), data.get("alg"))


def verify_signature(public: str, data: bytes, signature: str, alg: str) -> bool:
    try:
        if alg == "ed25519":
            if not HAVE_ED25519:
                return False
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(bytes.fromhex(signature), data)
            return True
    except (InvalidSignature, ValueError, TypeError):
        return False
    return False


def _seal_location(path: Path) -> tuple[str, Path]:
    """Return (sealed key name, KeySealManager base dir) for a key file path."""
    key_name = f"ants_{path.stem}"
    seal_base = path.parent.parent if path.parent.name in ("ants", "hive", "keys", "phone", "backup", "privacy") else path.parent
    return key_name, seal_base


def _wipe_plaintext(path: Path) -> None:
    """Zero-overwrite and unlink a legacy plaintext key file."""
    try:
        size = path.stat().st_size
        with open(path, "r+b") as fh:
            fh.write(b"\x00" * size)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def load_or_create(path: Path) -> Signer:
    """Load or generate an Ants Signer, sealing the private key at rest via KeySealManager.

    Legacy plaintext key files are migrated into the sealed store and wiped. A plaintext
    file is only written if sealing itself is unavailable, so the privacy receipt can
    report it honestly.
    """
    from sios.security.key_sealing import KeySealManager

    path = Path(path)
    key_name, seal_base = _seal_location(path)
    mgr = KeySealManager(base_dir=seal_base)
    try:
        raw = mgr.unseal_key(key_name, purpose="ants_node_key")
        signer = Signer.from_dict(json.loads(raw.decode("utf-8")))
        if path.is_file() and not path.is_symlink():
            _wipe_plaintext(path)
        return signer
    except (OSError, ValueError, KeyError, RuntimeError):
        pass
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        signer = Signer.from_dict(data)
        try:
            mgr.seal_key(key_name, json.dumps(signer.to_dict()).encode("utf-8"), purpose="ants_node_key")
            # Confirm the sealed copy round-trips before wiping the plaintext.
            if mgr.unseal_key(key_name, purpose="ants_node_key") == json.dumps(signer.to_dict()).encode("utf-8"):
                _wipe_plaintext(path)
        except (OSError, ValueError, KeyError, RuntimeError):
            pass
        return signer
    signer = Signer.generate()
    try:
        mgr.seal_key(key_name, json.dumps(signer.to_dict()).encode("utf-8"), purpose="ants_node_key")
    except (OSError, ValueError, RuntimeError):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(signer.to_dict(), indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return signer
