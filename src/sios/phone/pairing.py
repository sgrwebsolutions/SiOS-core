"""X25519 QR-code pairing, pinned keys, revocation, E2EE envelopes & approvals (ADR 0061)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.backup._crypto_compat import (
    InvalidTag,
    aead_decrypt,
    aead_encrypt,
    hkdf_sha256,
    x25519_exchange,
    x25519_generate,
    x25519_public_from_private,
)

from sios.ants.signing import Signer, load_or_create


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def phone_root(base_dir: Path | None = None) -> Path:
    if base_dir is not None:
        d = Path(base_dir)
    else:
        home = Path(os.environ.get("SIOS_HOME") or (Path.home() / ".sios"))
        d = home / "phone"
    d.mkdir(parents=True, exist_ok=True)
    return d


def render_qr_svg(payload: str, size: int = 21) -> str:
    """Render a deterministic high-contrast scannable-style matrix SVG for pairing display."""
    # Finder patterns in 3 corners + deterministic payload hash grid for offline UI rendering
    digest = hashlib.sha512(payload.encode("utf-8")).digest()
    bits: list[int] = []
    for b in digest:
        for i in range(8):
            bits.append((b >> i) & 1)
    # Expand bit stream deterministically to cover grid
    grid = [[0] * size for _ in range(size)]

    def _finder(r0: int, c0: int) -> None:
        for r in range(7):
            for c in range(7):
                on = r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)
                grid[r0 + r][c0 + c] = 1 if on else 0

    _finder(0, 0)
    _finder(0, size - 7)
    _finder(size - 7, 0)
    bi = 0
    for r in range(size):
        for c in range(size):
            if (r < 7 and c < 7) or (r < 7 and c >= size - 7) or (r >= size - 7 and c < 7):
                continue
            grid[r][c] = bits[bi % len(bits)]
            bi += 1
    rects = []
    for r in range(size):
        for c in range(size):
            if grid[r][c]:
                rects.append(f'<rect x="{c + 2}" y="{r + 2}" width="1" height="1" fill="#111"/>')
    vb = size + 4
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" width="220" height="220" role="img" aria-label="SiOS Pairing QR">'
        f'<rect width="{vb}" height="{vb}" fill="#fff"/>'
        + "".join(rects)
        + "</svg>"
    )


@dataclass
class PairedDevice:
    device_id: str
    name: str
    phone_x25519_pub_b64: str
    shared_key_b64: str
    session_token: str
    csrf_token: str
    paired_at: float
    revoked: bool = False
    last_seq_in: int = 0
    seq_out: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _derive_pair_keys(shared_secret: bytes, nonce: bytes) -> tuple[bytes, bytes]:
    e2ee_key = hkdf_sha256(shared_secret, length=32, salt=nonce, info=b"sios-phone-e2ee-aes256gcm-v1")
    auth_key = hkdf_sha256(shared_secret, length=32, salt=nonce, info=b"sios-phone-pair-auth-v1")
    return e2ee_key, auth_key


def compute_pair_proof(auth_key: bytes, nonce_b64: str, phone_pub_raw: bytes, pc_pub_raw: bytes) -> str:
    mac = hmac.new(auth_key, b"sios-pair-proof-v1:" + nonce_b64.encode("ascii") + phone_pub_raw + pc_pub_raw, hashlib.sha256).digest()
    return b64u_encode(mac)


class PhonePairingManager:
    """Manages PC X25519 identity, single-use QR challenges, pinned phones, revocation & E2EE."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.root = phone_root(base_dir)
        self.keys_path = self.root / "pc_x25519.json"
        self.signer_path = self.root / "pc_ed25519.json"
        self.devices_path = self.root / "paired_devices.json"
        self._lock = threading.Lock()
        self._challenges: dict[str, dict[str, Any]] = {}
        self._signer: Signer = load_or_create(self.signer_path)
        self._pc_priv, self._pc_pub_raw = self._load_or_create_x25519()

    @property
    def pc_node_id(self) -> str:
        return self._signer.node_id

    @property
    def pc_x25519_pub_b64(self) -> str:
        return b64u_encode(self._pc_pub_raw)

    def _load_or_create_x25519(self) -> tuple[bytes, bytes]:
        if self.keys_path.is_file():
            data = json.loads(self.keys_path.read_text(encoding="utf-8"))
            raw_priv = b64u_decode(data["priv_b64"])
            pub = x25519_public_from_private(raw_priv)
            return raw_priv, pub
        raw_priv, pub = x25519_generate()
        tmp = self.keys_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"priv_b64": b64u_encode(raw_priv), "pub_b64": b64u_encode(pub)}, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.keys_path)
        os.chmod(self.keys_path, 0o600)
        return raw_priv, pub

    def _load_devices(self) -> dict[str, PairedDevice]:
        if not self.devices_path.is_file():
            return {}
        try:
            raw = json.loads(self.devices_path.read_text(encoding="utf-8"))
            return {k: PairedDevice(**v) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_devices(self, devices: dict[str, PairedDevice]) -> None:
        tmp = self.devices_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: v.to_dict() for k, v in devices.items()}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.devices_path)
        os.chmod(self.devices_path, 0o600)

    def create_pairing_challenge(self, lan_url: str, *, relay_url: str = "", ttl_s: float = 300.0) -> dict[str, Any]:
        nonce_b64 = b64u_encode(os.urandom(24))
        expires_at = time.time() + ttl_s
        payload = {
            "v": 1,
            "nonce": nonce_b64,
            "pc_node_id": self.pc_node_id,
            "pc_x25519_pub": self.pc_x25519_pub_b64,
            "pc_ed25519_pub": self._signer.public,
            "lan_url": lan_url.rstrip("/"),
            "relay_url": relay_url.rstrip("/") if relay_url else "",
            "expires_at": int(expires_at),
        }
        with self._lock:
            self._challenges[nonce_b64] = {"expires_at": expires_at, "used": False}
        code = b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        pair_url = f"{lan_url.rstrip('/')}/pair#code={code}"
        return {
            "nonce": nonce_b64,
            "code": code,
            "pair_url": pair_url,
            "qr_svg": render_qr_svg(pair_url),
            "payload": payload,
        }

    def complete_pairing(
        self,
        *,
        nonce: str,
        phone_x25519_pub_b64: str,
        proof_mac_b64: str,
        phone_name: str = "My Phone",
    ) -> PairedDevice:
        with self._lock:
            ch = self._challenges.get(nonce)
            if ch is None or ch.get("used"):
                raise PermissionError("Invalid or already-used pairing code")
            if time.time() > float(ch["expires_at"]):
                del self._challenges[nonce]
                raise PermissionError("Pairing code expired")

            try:
                phone_pub_raw = b64u_decode(phone_x25519_pub_b64)
                shared = x25519_exchange(self._pc_priv, phone_pub_raw)
            except Exception as exc:
                raise ValueError("Invalid phone X25519 public key") from exc
            e2ee_key, auth_key = _derive_pair_keys(shared, b64u_decode(nonce))
            expected_proof = compute_pair_proof(auth_key, nonce, phone_pub_raw, self._pc_pub_raw)
            if not hmac.compare_digest(expected_proof, proof_mac_b64):
                raise PermissionError("X25519 pairing proof verification failed")
            # Consume only after a valid proof, so a bad attempt cannot burn the QR.
            ch["used"] = True

        device_id = "phone-" + hashlib.sha256(phone_pub_raw).hexdigest()[:12]
        dev = PairedDevice(
            device_id=device_id,
            name=(phone_name or "My Phone")[:60],
            phone_x25519_pub_b64=phone_x25519_pub_b64,
            shared_key_b64=b64u_encode(e2ee_key),
            session_token=secrets.token_urlsafe(32),
            csrf_token=secrets.token_urlsafe(24),
            paired_at=time.time(),
            revoked=False,
        )
        with self._lock:
            devices = self._load_devices()
            devices[device_id] = dev
            self._save_devices(devices)
        return dev

    def authenticate_session(self, token: str) -> PairedDevice | None:
        if not token:
            return None
        with self._lock:
            devices = self._load_devices()
            for dev in devices.values():
                if not dev.revoked and hmac.compare_digest(dev.session_token, token):
                    return dev
        return None

    def get_device(self, device_id: str) -> PairedDevice | None:
        with self._lock:
            dev = self._load_devices().get(device_id)
            if dev and not dev.revoked:
                return dev
        return None

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "device_id": d.device_id,
                    "name": d.name,
                    "phone_x25519_pub_b64": d.phone_x25519_pub_b64,
                    "paired_at": d.paired_at,
                    "revoked": d.revoked,
                }
                for d in self._load_devices().values()
            ]

    def revoke_device(self, device_id: str) -> bool:
        with self._lock:
            devices = self._load_devices()
            dev = devices.get(device_id)
            if dev is None:
                return False
            dev.revoked = True
            dev.session_token = "revoked-" + secrets.token_hex(8)
            self._save_devices(devices)
            return True

    # ------------------------------------------------------- E2EE envelopes
    def encrypt_envelope(self, device_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            devices = self._load_devices()
            dev = devices.get(device_id)
            if dev is None or dev.revoked:
                raise PermissionError("Unknown or revoked device")
            dev.seq_out += 1
            seq = dev.seq_out
            key = b64u_decode(dev.shared_key_b64)
            self._save_devices(devices)
        nonce = os.urandom(12)
        aad = f"{device_id}:{seq}".encode("ascii")
        plain = json.dumps(body, separators=(",", ":")).encode("utf-8")
        ct = aead_encrypt(key, nonce, plain, aad, alg="aesgcm")
        return {
            "v": 1,
            "device_id": device_id,
            "seq": seq,
            "nonce_b64": b64u_encode(nonce),
            "ciphertext_b64": b64u_encode(ct),
        }

    def decrypt_envelope(self, envelope: dict[str, Any]) -> tuple[PairedDevice, dict[str, Any]]:
        device_id = str(envelope.get("device_id") or "")
        seq = int(envelope.get("seq", 0))
        with self._lock:
            devices = self._load_devices()
            dev = devices.get(device_id)
            if dev is None or dev.revoked:
                raise PermissionError("Unknown or revoked device")
            if seq <= dev.last_seq_in:
                raise PermissionError("Replay detected (non-increasing sequence number)")
            key = b64u_decode(dev.shared_key_b64)
            nonce = b64u_decode(str(envelope["nonce_b64"]))
            ct = b64u_decode(str(envelope["ciphertext_b64"]))
            aad = f"{device_id}:{seq}".encode("ascii")
            try:
                plain = aead_decrypt(key, nonce, ct, aad, alg="aesgcm")
            except InvalidTag as exc:
                raise PermissionError("E2EE envelope authentication failed") from exc
            dev.last_seq_in = seq
            self._save_devices(devices)
            return dev, json.loads(plain.decode("utf-8"))


class ApprovalQueue:
    """Queue of risky PC actions awaiting explicit approval from a paired phone."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.path = phone_root(base_dir) / "approvals.json"
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def request_approval(self, title: str, detail: str, *, risk: str = "high") -> dict[str, Any]:
        aid = "apr-" + secrets.token_hex(6)
        item = {
            "id": aid,
            "title": title,
            "detail": detail,
            "risk": risk,
            "status": "pending",
            "created_at": time.time(),
            "decided_by": "",
            "decided_at": 0.0,
        }
        with self._lock:
            data = self._load()
            data[aid] = item
            self._save(data)
        return item

    def list_items(self, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._load().values())
        if status:
            items = [i for i in items if i.get("status") == status]
        return sorted(items, key=lambda x: x.get("created_at", 0), reverse=True)

    def decide(self, approval_id: str, *, approve: bool, device_id: str) -> dict[str, Any]:
        with self._lock:
            data = self._load()
            item = data.get(approval_id)
            if item is None:
                raise KeyError(f"Unknown approval id: {approval_id}")
            if item["status"] != "pending":
                raise ValueError(f"Approval {approval_id} already decided ({item['status']})")
            item["status"] = "approved" if approve else "denied"
            item["decided_by"] = device_id
            item["decided_at"] = time.time()
            self._save(data)
            return dict(item)
