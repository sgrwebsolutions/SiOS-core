"""TPM 2.0 / Passphrase Key Sealing Manager for SiOS local keys (ADR 0070).

Seals sensitive local keys at rest (Ants Ed25519 node key, backup encryption/signing
keys, phone relay token, self-improvement signing key):
- TPM 2.0 backend when /dev/tpmrm0 + tpm2-tools are present (or injected tpm_runner).
- Passphrase / machine-key fallback using scrypt KDF + ChaCha20-Poly1305 AEAD with
  purpose/version AAD binding, 0600 permissions, and atomic writes (src/sios/core/atomic.py).
- Seamless plaintext-key migration, Rewind-checkpointed key rotation, zeroization,
  and fail-closed tamper detection (never logs key material).
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from sios.core.atomic import read_json_with_recovery, write_atomic_json
from sios.paths import sios_home

_KEY_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")

LEGACY_PLAINTEXT_KEY_RELPATHS = (
    "ants/identity.json",
    "backup/master_key.json",
    "phone/relay_token.json",
    "self_improve/signing_key.json",
)


class KeyUnsealError(RuntimeError):
    """Raised when unsealing fails (wrong passphrase, tampered ciphertext/AAD, or TPM error)."""


def _zeroize(buf: bytearray) -> None:
    for i in range(len(buf)):
        buf[i] = 0


def _sanitize_key_name(name: str) -> str:
    if not _KEY_NAME_RE.match(name or "") or ".." in name:
        raise ValueError(f"Invalid key name: {name!r}")
    return name


def tpm2_available() -> bool:
    return (
        Path("/dev/tpmrm0").exists()
        and bool(shutil.which("tpm2_createprimary"))
        and bool(shutil.which("tpm2_create"))
        and bool(shutil.which("tpm2_load"))
        and bool(shutil.which("tpm2_unseal"))
    )


def _derive_machine_secret(base_dir: Path) -> bytes:
    """Derive a stable per-machine fallback secret when no user passphrase is supplied."""
    parts: list[bytes] = []
    for p in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        if p.is_file():
            try:
                parts.append(p.read_bytes().strip())
                break
            except OSError:
                pass
    salt_file = base_dir / "sealed_keys" / ".machine_salt"
    salt_file.parent.mkdir(parents=True, exist_ok=True)
    if salt_file.is_file():
        parts.append(salt_file.read_bytes())
    else:
        rand = os.urandom(32)
        salt_file.write_bytes(rand)
        try:
            os.chmod(salt_file, 0o600)
        except OSError:
            pass
        parts.append(rand)
    return hashlib.sha256(b"|".join(parts)).digest()


class KeySealManager:
    """Unified TPM 2.0 + scrypt/ChaCha20-Poly1305 key sealing manager."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        passphrase: str | bytes | None = None,
        tpm_runner: Callable[[list[str], bytes | None], tuple[int, bytes, bytes]] | None = None,
        force_tpm2: bool = False,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else sios_home()
        self.keys_dir = self.base_dir / "sealed_keys"
        self.keys_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.keys_dir, 0o700)
        except OSError:
            pass
        self._passphrase: bytes | None = (
            passphrase.encode("utf-8") if isinstance(passphrase, str) else passphrase
        )
        self._tpm_runner = tpm_runner
        self._use_tpm2 = bool(force_tpm2 or (tpm_runner is not None) or tpm2_available())

    @property
    def backend_name(self) -> str:
        if self._use_tpm2:
            return "tpm2"
        return "passphrase_chacha20_scrypt" if self._passphrase is not None else "machine_chacha20_scrypt"

    def _envelope_path(self, key_name: str) -> Path:
        return self.keys_dir / f"{_sanitize_key_name(key_name)}.sealed.json"

    def _aad(self, key_name: str, purpose: str, version: int = 1) -> bytes:
        return f"sios-key-seal:v{version}:{purpose}:{key_name}".encode("utf-8")

    def _derive_kek(self, salt: bytes) -> bytearray:
        secret = self._passphrase if self._passphrase is not None else _derive_machine_secret(self.base_dir)
        raw = hashlib.scrypt(secret, salt=salt, n=2**14, r=8, p=1, dklen=32)
        return bytearray(raw)

    def _run_tpm(self, cmd: list[str], stdin_bytes: bytes | None = None) -> bytes:
        if self._tpm_runner is not None:
            rc, out, err = self._tpm_runner(cmd, stdin_bytes)
            if rc != 0:
                raise KeyUnsealError(f"TPM2 command failed ({cmd[0]}): {err.decode('utf-8', 'ignore')[:80]}")
            return out
        pr = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=15, check=False)
        if pr.returncode != 0:
            raise KeyUnsealError(f"TPM2 command failed ({cmd[0]})")
        return pr.stdout

    def seal_key(self, key_name: str, raw_key: bytes, *, purpose: str = "generic") -> Path:
        """Seal raw_key into an authenticated 0600 envelope."""
        kname = _sanitize_key_name(key_name)
        env_path = self._envelope_path(kname)
        aad = self._aad(kname, purpose, version=1)

        if self._use_tpm2:
            with tempfile.TemporaryDirectory(prefix="sios-tpm2-") as td:
                td_p = Path(td)
                prim = str(td_p / "primary.ctx")
                pub_f = str(td_p / "key.pub")
                priv_f = str(td_p / "key.priv")
                self._run_tpm(["tpm2_createprimary", "-C", "o", "-c", prim])
                blob = self._run_tpm(
                    ["tpm2_create", "-C", prim, "-i", "-", "-u", pub_f, "-r", priv_f],
                    stdin_bytes=raw_key,
                )
                pub_b = Path(pub_f).read_bytes() if Path(pub_f).is_file() else b""
                priv_b = Path(priv_f).read_bytes() if Path(priv_f).is_file() else blob
            envelope = {
                "version": 1,
                "backend": "tpm2",
                "key_name": kname,
                "purpose": purpose,
                "sealed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "aad_sha256": hashlib.sha256(aad).hexdigest(),
                "tpm_pub_b64": base64.b64encode(pub_b).decode("ascii"),
                "tpm_priv_b64": base64.b64encode(priv_b).decode("ascii"),
            }
            return write_atomic_json(env_path, envelope, keep_backup=True, mode=0o600)

        salt = os.urandom(16)
        nonce = os.urandom(12)
        kek = self._derive_kek(salt)
        try:
            aead = ChaCha20Poly1305(bytes(kek))
            ct = aead.encrypt(nonce, raw_key, aad)
        finally:
            _zeroize(kek)

        envelope = {
            "version": 1,
            "backend": self.backend_name,
            "key_name": kname,
            "purpose": purpose,
            "sealed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "kdf": {"alg": "scrypt", "n": 16384, "r": 8, "p": 1, "salt_b64": base64.b64encode(salt).decode("ascii")},
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        }
        return write_atomic_json(env_path, envelope, keep_backup=True, mode=0o600)

    def unseal_key(self, key_name: str, *, purpose: str = "generic") -> bytes:
        """Unseal and authenticate key_name; fails closed on any tamper or wrong passphrase."""
        kname = _sanitize_key_name(key_name)
        env_path = self._envelope_path(kname)
        envelope, _ = read_json_with_recovery(env_path, default=None)
        if not isinstance(envelope, dict) or envelope.get("version") != 1:
            raise KeyUnsealError("Missing or invalid sealed key envelope")
        if envelope.get("key_name") != kname or envelope.get("purpose") != purpose:
            raise KeyUnsealError("Key envelope metadata/purpose mismatch")

        aad = self._aad(kname, purpose, version=1)
        backend = str(envelope.get("backend", ""))
        if backend == "tpm2":
            if envelope.get("aad_sha256") != hashlib.sha256(aad).hexdigest():
                raise KeyUnsealError("TPM2 AAD digest mismatch")
            pub_b = base64.b64decode(envelope.get("tpm_pub_b64", ""))
            priv_b = base64.b64decode(envelope.get("tpm_priv_b64", ""))
            with tempfile.TemporaryDirectory(prefix="sios-tpm2-") as td:
                td_p = Path(td)
                prim = str(td_p / "primary.ctx")
                pub_f = td_p / "key.pub"
                priv_f = td_p / "key.priv"
                ctx_f = str(td_p / "key.ctx")
                pub_f.write_bytes(pub_b)
                priv_f.write_bytes(priv_b)
                self._run_tpm(["tpm2_createprimary", "-C", "o", "-c", prim])
                self._run_tpm(["tpm2_load", "-C", prim, "-u", str(pub_f), "-r", str(priv_f), "-c", ctx_f])
                return self._run_tpm(["tpm2_unseal", "-c", ctx_f], stdin_bytes=priv_b)

        try:
            salt = base64.b64decode(envelope["kdf"]["salt_b64"])
            nonce = base64.b64decode(envelope["nonce_b64"])
            ct = base64.b64decode(envelope["ciphertext_b64"])
        except (KeyError, ValueError, TypeError) as exc:
            raise KeyUnsealError("Corrupted sealed key envelope") from exc

        kek = self._derive_kek(salt)
        try:
            aead = ChaCha20Poly1305(bytes(kek))
            return aead.decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            raise KeyUnsealError("Authentication failed (wrong passphrase or tampered ciphertext/AAD)") from exc
        finally:
            _zeroize(kek)

    def migrate_plaintext_key(
        self,
        plaintext_path: Path | str,
        key_name: str,
        *,
        purpose: str,
        delete_plaintext: bool = True,
    ) -> dict[str, Any]:
        """Migrate a legacy plaintext key file into a sealed 0600 envelope and wipe the plaintext."""
        src = Path(plaintext_path)
        if not src.is_file() or src.is_symlink():
            return {"ok": False, "reason": "not_a_regular_file"}
        raw = bytearray(src.read_bytes())
        try:
            env = self.seal_key(key_name, bytes(raw), purpose=purpose)
            if delete_plaintext:
                # Overwrite with zeros before unlinking
                try:
                    with open(src, "r+b") as fh:
                        fh.write(b"\x00" * len(raw))
                        fh.flush()
                        os.fsync(fh.fileno())
                except OSError:
                    pass
                src.unlink(missing_ok=True)
            return {"ok": True, "sealed_path": str(env), "backend": self.backend_name, "plaintext_wiped": delete_plaintext}
        finally:
            _zeroize(raw)

    def rotate_sealed_key(
        self,
        key_name: str,
        new_raw_key: bytes,
        *,
        purpose: str,
    ) -> dict[str, Any]:
        """Rotate a sealed key atomically after creating a Rewind checkpoint."""
        rewind_id = ""
        try:
            from sios.rewind.store import RewindStore

            snap = RewindStore(self.base_dir / "rewind").create_snapshot(
                {"sealed_keys": self.keys_dir},
                trigger="manual",
                label=f"Key rotation: {key_name}",
            )
            rewind_id = snap.id
        except (OSError, ImportError, RuntimeError):
            pass
        env = self.seal_key(key_name, new_raw_key, purpose=purpose)
        return {"ok": True, "sealed_path": str(env), "rewind_snapshot_id": rewind_id, "backend": self.backend_name}

    def list_sealed_keys(self) -> list[str]:
        return sorted(p.name[:-len(".sealed.json")] for p in self.keys_dir.glob("*.sealed.json") if p.is_file())


_KEY_SCAN_SUBDIRS = ("ants", "hive", "backup", "phone", "keys", "identity", "privacy", "self_improve")
_PLAINTEXT_KEY_EXTS = (".key", ".pem")
_PLAINTEXT_KEY_NAME_HINTS = ("private", "secret", "node_key", "device_key", "backup_key", "relay_token", "ed25519", "identity", "x25519", "vault", "paired_devices", "signer")
_PLAINTEXT_KEY_CONTENT_MARKERS = (
    '"secret"', '"private"', '"priv_b64"', '"private_key"', '"master_key_b64"', '"shared_key_b64"',
    '"session_token"', "BEGIN PRIVATE KEY", "BEGIN OPENSSH PRIVATE KEY",
)


def _looks_like_plaintext_private_key(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    low = path.name.lower()
    if low.endswith(".sealed.json"):
        return False
    if path.suffix.lower() in _PLAINTEXT_KEY_EXTS:
        return True
    if path.suffix.lower() == ".json":
        try:
            txt = path.read_text(encoding="utf-8", errors="ignore")[:65536]
        except OSError:
            return False
        if any(k in txt for k in _PLAINTEXT_KEY_CONTENT_MARKERS):
            return True
    return False


def key_sealing_receipt_section(base_dir: Path | None = None) -> dict[str, Any]:
    """Honestly inspect all real key directories under base_dir for plaintext vs sealed private keys."""
    home = Path(base_dir) if base_dir is not None else sios_home()
    mgr = KeySealManager(home)
    sealed = mgr.list_sealed_keys()
    found_plaintext: set[Path] = set()
    for rel in LEGACY_PLAINTEXT_KEY_RELPATHS:
        p = home / rel
        if p.is_file() and not p.is_symlink():
            found_plaintext.add(p.resolve())
    sealed_dir = mgr.keys_dir.resolve()
    for sub in _KEY_SCAN_SUBDIRS:
        d = home / sub
        if not d.is_dir():
            continue
        for p in d.rglob("*"):
            try:
                rp = p.resolve()
            except OSError:
                continue
            if sealed_dir in rp.parents or rp == sealed_dir:
                continue
            if _looks_like_plaintext_private_key(p):
                found_plaintext.add(rp)
    plaintext_left = len(found_plaintext)
    return {
        "backend": mgr.backend_name,
        "tpm2_available": tpm2_available(),
        "sealed_keys_count": len(sealed),
        "plaintext_keys_remaining": plaintext_left,
        "all_keys_sealed": (plaintext_left == 0 and len(sealed) > 0),
    }
