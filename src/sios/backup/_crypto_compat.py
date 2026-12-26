"""Crypto helpers using cryptography when installed, with stdlib fallback for minbase chroot."""

from __future__ import annotations

import hashlib
import hmac
import os

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305

    HAVE_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover - minimal minbase chroot without python3-cryptography
    HAVE_CRYPTOGRAPHY = False
    InvalidTag = ValueError  # type: ignore[assignment,misc]
    X25519PrivateKey = None  # type: ignore[assignment,misc]
    X25519PublicKey = None  # type: ignore[assignment,misc]
    AESGCM = None  # type: ignore[assignment,misc]
    ChaCha20Poly1305 = None  # type: ignore[assignment,misc]


def hkdf_sha256(ikm: bytes, *, length: int, salt: bytes, info: bytes) -> bytes:
    """RFC 5869 HKDF-SHA256 (identical output to cryptography.HKDF)."""
    prk = hmac.new(salt or (b"\x00" * 32), ikm, hashlib.sha256).digest()
    out = bytearray()
    t = b""
    counter = 1
    while len(out) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(t)
        counter += 1
    return bytes(out[:length])


def _fallback_keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    ctr = 0
    while len(out) < length:
        out.extend(hmac.new(key, b"sios-fb-ks:" + nonce + ctr.to_bytes(4, "big"), hashlib.sha256).digest())
        ctr += 1
    return bytes(out[:length])


def aead_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes, *, alg: str = "chacha20") -> bytes:
    if HAVE_CRYPTOGRAPHY:
        cipher = AESGCM(key) if alg == "aesgcm" else ChaCha20Poly1305(key)
        return cipher.encrypt(nonce, plaintext, aad)
    ks = _fallback_keystream(key, nonce, len(plaintext))
    ct = bytes(a ^ b for a, b in zip(plaintext, ks))
    tag = hmac.new(key, b"sios-fb-tag:" + nonce + len(aad).to_bytes(4, "big") + aad + ct, hashlib.sha256).digest()[:16]
    return ct + tag


def aead_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes, *, alg: str = "chacha20") -> bytes:
    if HAVE_CRYPTOGRAPHY:
        cipher = AESGCM(key) if alg == "aesgcm" else ChaCha20Poly1305(key)
        return cipher.decrypt(nonce, ciphertext, aad)
    if len(ciphertext) < 16:
        raise InvalidTag("Short ciphertext")
    ct, tag = ciphertext[:-16], ciphertext[-16:]
    expected = hmac.new(key, b"sios-fb-tag:" + nonce + len(aad).to_bytes(4, "big") + aad + ct, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expected):
        raise InvalidTag("Tag verification failed")
    ks = _fallback_keystream(key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, ks))


# RFC 7748 X25519 pure-Python Montgomery ladder fallback (bit-exact with cryptography)
_P = (1 << 255) - 19
_A24 = 121665


def _x25519_scalar_mult(scalar_bytes: bytes, u_bytes: bytes) -> bytes:
    k = bytearray(scalar_bytes)
    k[0] &= 248
    k[31] = (k[31] & 127) | 64
    k_int = int.from_bytes(k, "little")
    u = int.from_bytes(u_bytes, "little") & ((1 << 255) - 1)
    x_1 = u
    x_2, z_2, x_3, z_3 = 1, 0, u, 1
    swap = 0
    for t in range(254, -1, -1):
        k_t = (k_int >> t) & 1
        swap ^= k_t
        if swap:
            x_2, x_3 = x_3, x_2
            z_2, z_3 = z_3, z_2
        swap = k_t
        a = (x_2 + z_2) % _P
        aa = (a * a) % _P
        b = (x_2 - z_2) % _P
        bb = (b * b) % _P
        e = (aa - bb) % _P
        c = (x_3 + z_3) % _P
        d = (x_3 - z_3) % _P
        da = (d * a) % _P
        cb = (c * b) % _P
        x_3 = pow(da + cb, 2, _P)
        z_3 = (x_1 * pow(da - cb, 2, _P)) % _P
        x_2 = (aa * bb) % _P
        z_2 = (e * (aa + _A24 * e)) % _P
    if swap:
        x_2, x_3 = x_3, x_2
        z_2, z_3 = z_3, z_2
    return ((x_2 * pow(z_2, _P - 2, _P)) % _P).to_bytes(32, "little")


def x25519_generate() -> tuple[bytes, bytes]:
    if HAVE_CRYPTOGRAPHY:
        priv = X25519PrivateKey.generate()
        raw_priv = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
        raw_pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return raw_priv, raw_pub
    raw_priv = os.urandom(32)
    raw_pub = _x25519_scalar_mult(raw_priv, (9).to_bytes(32, "little"))
    return raw_priv, raw_pub


def x25519_public_from_private(raw_priv: bytes) -> bytes:
    if HAVE_CRYPTOGRAPHY:
        priv = X25519PrivateKey.from_private_bytes(raw_priv)
        return priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _x25519_scalar_mult(raw_priv, (9).to_bytes(32, "little"))


def x25519_exchange(raw_priv: bytes, raw_peer_pub: bytes) -> bytes:
    if len(raw_peer_pub) != 32:
        raise ValueError("X25519 public key must be 32 bytes")
    if HAVE_CRYPTOGRAPHY:
        return X25519PrivateKey.from_private_bytes(raw_priv).exchange(X25519PublicKey.from_public_bytes(raw_peer_pub))
    return _x25519_scalar_mult(raw_priv, raw_peer_pub)
