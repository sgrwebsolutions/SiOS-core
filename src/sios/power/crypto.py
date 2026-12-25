"""End-to-end encrypted framed channel for Borrow Power.

Primary cipher: Ephemeral X25519 + SHA-256 + ChaCha20-Poly1305 AEAD (`cryptography`).
Fallback (bare stdlib chroot without python3-cryptography): Ephemeral RFC-3526 DH +
SHA-256 CTR stream + HMAC-SHA256 Encrypt-then-MAC.
Both modes enforce `WIRE_MAGIC = b"SPW1"`, reject plaintext downgrade, and reject tampered frames.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import struct
from typing import Any

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    _HAS_CRYPTOGRAPHY = True
except ImportError:
    InvalidTag = ValueError  # type: ignore[misc,assignment]
    _HAS_CRYPTOGRAPHY = False

WIRE_MAGIC = b"SPW1"
MAX_FRAME_BYTES = 16 * 1024 * 1024

# RFC 3526 1536-bit MODP Group 5 (fast pure-Python fallback when python3-cryptography is absent)
_DH_P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
    "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
    "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
    "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
    "9ED529077096966D670C354E4ABC9804F1746C08CA237327FFFFFFFFFFFFFFFF",
    16,
)
_DH_G = 2
_DH_LEN = 192


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Peer closed encrypted channel unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _derive_session_key(shared: bytes, pub_a: bytes, pub_b: bytes) -> bytes:
    lo, hi = (pub_a, pub_b) if pub_a <= pub_b else (pub_b, pub_a)
    return hashlib.sha256(b"sios-power-v1:" + shared + lo + hi).digest()


def _stdlib_xor_stream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    ctr = 0
    pos = 0
    while pos < len(data):
        block = hashlib.sha256(key + nonce + struct.pack(">I", ctr)).digest()
        n = min(len(block), len(data) - pos)
        for i in range(n):
            out[pos + i] = data[pos + i] ^ block[i]
        pos += n
        ctr += 1
    return bytes(out)


class _StdlibAEAD:
    def __init__(self, key: bytes) -> None:
        self._enc_key = hashlib.sha256(key + b":enc").digest()
        self._mac_key = hashlib.sha256(key + b":mac").digest()

    def encrypt(self, nonce: bytes, data: bytes, aad: bytes) -> bytes:
        ct = _stdlib_xor_stream(self._enc_key, nonce, data)
        tag = hmac.new(self._mac_key, aad + nonce + ct, hashlib.sha256).digest()[:16]
        return ct + tag

    def decrypt(self, nonce: bytes, data: bytes, aad: bytes) -> bytes:
        if len(data) < 16:
            raise ValueError("Truncated ciphertext")
        ct, tag = data[:-16], data[-16:]
        exp = hmac.new(self._mac_key, aad + nonce + ct, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, exp):
            raise ValueError("Invalid authentication tag")
        return _stdlib_xor_stream(self._enc_key, nonce, ct)


class EncryptedPowerChannel:
    """Authenticated encrypted JSON/bytes channel over a TCP socket."""

    def __init__(self, sock: socket.socket, session_key: bytes, role: str) -> None:
        self.sock = sock
        self._aead = ChaCha20Poly1305(session_key) if _HAS_CRYPTOGRAPHY else _StdlibAEAD(session_key)
        self._send_prefix = b"C2S" if role == "client" else b"S2C"
        self._recv_prefix = b"S2C" if role == "client" else b"C2S"
        self._send_seq = 0
        self._recv_seq = 0
        self.bytes_sent = 0
        self.bytes_received = 0

    @classmethod
    def handshake_client(cls, sock: socket.socket) -> "EncryptedPowerChannel":
        if _HAS_CRYPTOGRAPHY:
            priv = X25519PrivateKey.generate()
            pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            sock.sendall(WIRE_MAGIC + struct.pack(">H", len(pub)) + pub)
            hdr = _recv_exact(sock, 6)
            if hdr[:4] != WIRE_MAGIC:
                raise ValueError("Invalid encrypted power wire magic from server")
            plen = struct.unpack(">H", hdr[4:6])[0]
            if plen != 32:
                raise ValueError("Unexpected server X25519 key length")
            srv_pub = _recv_exact(sock, plen)
            shared = priv.exchange(X25519PublicKey.from_public_bytes(srv_pub))
            return cls(sock, _derive_session_key(shared, pub, srv_pub), role="client")
        priv_i = secrets.randbelow(_DH_P - 3) + 2
        pub_b = pow(_DH_G, priv_i, _DH_P).to_bytes(_DH_LEN, "big")
        sock.sendall(WIRE_MAGIC + struct.pack(">H", len(pub_b)) + pub_b)
        hdr = _recv_exact(sock, 6)
        if hdr[:4] != WIRE_MAGIC:
            raise ValueError("Invalid encrypted power wire magic from server")
        plen = struct.unpack(">H", hdr[4:6])[0]
        if plen != _DH_LEN:
            raise ValueError("Unexpected server DH key length")
        srv_pub = _recv_exact(sock, plen)
        shared = pow(int.from_bytes(srv_pub, "big"), priv_i, _DH_P).to_bytes(_DH_LEN, "big")
        return cls(sock, _derive_session_key(shared, pub_b, srv_pub), role="client")

    @classmethod
    def handshake_server(cls, sock: socket.socket) -> "EncryptedPowerChannel":
        hdr = _recv_exact(sock, 6)
        if hdr[:4] != WIRE_MAGIC:
            raise ValueError("Plaintext or invalid protocol rejected on encrypted power port")
        plen = struct.unpack(">H", hdr[4:6])[0]
        if _HAS_CRYPTOGRAPHY and plen == 32:
            cli_pub = _recv_exact(sock, plen)
            priv = X25519PrivateKey.generate()
            pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            sock.sendall(WIRE_MAGIC + struct.pack(">H", len(pub)) + pub)
            shared = priv.exchange(X25519PublicKey.from_public_bytes(cli_pub))
            return cls(sock, _derive_session_key(shared, cli_pub, pub), role="server")
        if not _HAS_CRYPTOGRAPHY and plen == _DH_LEN:
            cli_pub = _recv_exact(sock, plen)
            priv_i = secrets.randbelow(_DH_P - 3) + 2
            pub_b = pow(_DH_G, priv_i, _DH_P).to_bytes(_DH_LEN, "big")
            sock.sendall(WIRE_MAGIC + struct.pack(">H", len(pub_b)) + pub_b)
            shared = pow(int.from_bytes(cli_pub, "big"), priv_i, _DH_P).to_bytes(_DH_LEN, "big")
            return cls(sock, _derive_session_key(shared, cli_pub, pub_b), role="server")
        raise ValueError("Unsupported handshake key length")

    def _nonce(self, prefix: bytes, seq: int) -> bytes:
        return prefix + struct.pack(">BQ", 0, seq)

    def send_msg(self, obj: dict[str, Any]) -> None:
        plain = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        nonce = self._nonce(self._send_prefix, self._send_seq)
        self._send_seq += 1
        ct = self._aead.encrypt(nonce, plain, WIRE_MAGIC)
        frame = struct.pack(">I", len(ct)) + ct
        self.sock.sendall(frame)
        self.bytes_sent += len(frame)

    def recv_msg(self) -> dict[str, Any]:
        (length,) = struct.unpack(">I", _recv_exact(self.sock, 4))
        if length <= 0 or length > MAX_FRAME_BYTES:
            raise ValueError(f"Invalid encrypted frame size: {length}")
        ct = _recv_exact(self.sock, length)
        self.bytes_received += 4 + length
        nonce = self._nonce(self._recv_prefix, self._recv_seq)
        self._recv_seq += 1
        try:
            plain = self._aead.decrypt(nonce, ct, WIRE_MAGIC)
        except InvalidTag as exc:
            raise ValueError("Encrypted power frame failed AEAD authentication") from exc
        return json.loads(plain.decode("utf-8"))
