"""End-to-end encrypted framed channel for SiOS Borrow Power.

Uses the same modern primitives as `sios.ants.crypto` (X25519 ephemeral key
agreement + SHA-256 key derivation + ChaCha20-Poly1305 AEAD), with unambiguous
magic header `b"SPW1"` so plaintext downgrade or tampering is rejected immediately.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

WIRE_MAGIC = b"SPW1"
MAX_FRAME_BYTES = 16 * 1024 * 1024  # 16 MB safety cap


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Peer closed connection mid-frame")
        buf.extend(chunk)
    return bytes(buf)


def _derive_session_key(shared_secret: bytes, pub_a: bytes, pub_b: bytes) -> bytes:
    ordered = (pub_a + pub_b) if pub_a < pub_b else (pub_b + pub_a)
    return hashlib.sha256(b"sios-power-v1:" + shared_secret + ordered).digest()


class EncryptedPowerChannel:
    """Bidirectional X25519 + ChaCha20-Poly1305 encrypted JSON/bytes channel."""

    def __init__(self, sock: socket.socket, session_key: bytes, *, is_client: bool) -> None:
        self.sock = sock
        self._aead = ChaCha20Poly1305(session_key)
        self._send_seq = 0
        self._recv_seq = 0
        self._send_dir = b"C" if is_client else b"S"
        self._recv_dir = b"S" if is_client else b"C"
        self.bytes_sent = 0
        self.bytes_received = 0

    @classmethod
    def handshake_client(cls, sock: socket.socket) -> "EncryptedPowerChannel":
        priv = X25519PrivateKey.generate()
        pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        sock.sendall(WIRE_MAGIC + pub)
        hdr = _recv_exact(sock, 4 + 32)
        if hdr[:4] != WIRE_MAGIC:
            raise ValueError("Encryption downgrade or invalid magic from server")
        peer_pub_bytes = hdr[4:]
        shared = priv.exchange(X25519PublicKey.from_public_bytes(peer_pub_bytes))
        key = _derive_session_key(shared, pub, peer_pub_bytes)
        return cls(sock, key, is_client=True)

    @classmethod
    def handshake_server(cls, sock: socket.socket) -> "EncryptedPowerChannel":
        hdr = _recv_exact(sock, 4 + 32)
        if hdr[:4] != WIRE_MAGIC:
            raise ValueError("Encryption downgrade or invalid magic from client")
        peer_pub_bytes = hdr[4:]
        priv = X25519PrivateKey.generate()
        pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        sock.sendall(WIRE_MAGIC + pub)
        shared = priv.exchange(X25519PublicKey.from_public_bytes(peer_pub_bytes))
        key = _derive_session_key(shared, peer_pub_bytes, pub)
        return cls(sock, key, is_client=False)

    def _nonce(self, direction: bytes, seq: int) -> bytes:
        return b"SPW" + direction + struct.pack(">Q", seq)

    def send_msg(self, obj: dict[str, Any]) -> int:
        pt = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
        nonce = self._nonce(self._send_dir, self._send_seq)
        aad = WIRE_MAGIC + nonce
        ct = self._aead.encrypt(nonce, pt, aad)
        frame = WIRE_MAGIC + struct.pack(">I", len(ct)) + ct
        self.sock.sendall(frame)
        self._send_seq += 1
        self.bytes_sent += len(frame)
        return len(frame)

    def recv_msg(self) -> dict[str, Any]:
        hdr = _recv_exact(self.sock, 8)
        if hdr[:4] != WIRE_MAGIC:
            raise ValueError("Invalid encrypted frame magic")
        (length,) = struct.unpack(">I", hdr[4:8])
        if length <= 0 or length > MAX_FRAME_BYTES:
            raise ValueError(f"Frame length out of bounds: {length}")
        ct = _recv_exact(self.sock, length)
        nonce = self._nonce(self._recv_dir, self._recv_seq)
        aad = WIRE_MAGIC + nonce
        try:
            pt = self._aead.decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            raise ValueError("AEAD authentication failed (tampered ciphertext)") from exc
        self._recv_seq += 1
        self.bytes_received += 8 + length
        return json.loads(pt.decode("utf-8"))
