"""Noise_XX_25519_ChaChaPoly_SHA256 transport encryption for SiOS Ants (v3).

Provides:
  - Mutual authentication & forward secrecy over UDP via Noise_XX.
  - Cryptographic Ed25519 -> X25519 identity binding inside the encrypted
    Noise handshake payload (peers prove they own both their Ants Ed25519
    identity and their Noise static X25519 key).
  - AEAD ChaCha20-Poly1305 per-datagram encryption with authenticated headers
    (session_id, rekey epoch, 64-bit packet counter).
  - 64-bit sliding-window replay protection suitable for reordered UDP.
  - Forward-secret session rekeying (Noise REKEY) triggered automatically by
    message count or elapsed time, with zero extra round trips over UDP.
  - Unambiguous wire magic (b"ANT3") so downgrade attacks to plaintext JSON
    are rejected immediately.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import struct
import time
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from sios.ants.schema import derive_node_id
from sios.ants.signing import Signer, verify_signature

NOISE_PROTOCOL_NAME = b"Noise_XX_25519_ChaChaPoly_SHA256"
NOISE_PROLOGUE = b"sios-ants-v3"
BIND_DOMAIN_SEP = b"sios-ants-noise-bind-v3:"

ANT3_MAGIC = b"ANT3"
FRAME_HS1 = 0x01
FRAME_HS2 = 0x02
FRAME_HS3 = 0x03
FRAME_DATA = 0x04

DEFAULT_REKEY_AFTER_MESSAGES = 1000
DEFAULT_REKEY_AFTER_SECONDS = 1800.0
MAX_EPOCH_JUMP = 4
PREV_KEY_GRACE_SECONDS = 5.0
MAX_NONCE = (1 << 64) - 1


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _hkdf2(chaining_key: bytes, input_key_material: bytes) -> tuple[bytes, bytes]:
    """Noise HKDF with 2 outputs (SHA-256)."""
    temp_key = _hmac_sha256(chaining_key, input_key_material)
    out1 = _hmac_sha256(temp_key, b"\x01")
    out2 = _hmac_sha256(temp_key, out1 + b"\x02")
    return out1, out2


def _noise_nonce(n: int) -> bytes:
    return b"\x00\x00\x00\x00" + struct.pack("<Q", n)


def noise_rekey(key: bytes) -> bytes:
    """Noise Protocol spec REKEY(k): ENCRYPT(k, 2^64-1, "", zeros(32))[:32]."""
    aead = ChaCha20Poly1305(key)
    ct = aead.encrypt(_noise_nonce(MAX_NONCE), b"\x00" * 32, b"")
    return ct[:32]


def x25519_pub_bytes(priv: X25519PrivateKey) -> bytes:
    return priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )


def make_identity_binding(signer: Signer, static_priv: X25519PrivateKey) -> dict[str, str]:
    """Bind an Ants Ed25519 node identity to a Noise static X25519 public key."""
    if signer.alg != "ed25519":
        raise ValueError("Noise transport identity binding requires an Ed25519 signer")
    x_pub = x25519_pub_bytes(static_priv)
    nid = derive_node_id(signer.public)
    msg = BIND_DOMAIN_SEP + x_pub + nid.encode("utf-8")
    sig = signer.sign(msg)
    return {
        "node_id": nid,
        "pubkey": signer.public,
        "alg": signer.alg,
        "x25519_pub": x_pub.hex(),
        "bind_sig": sig,
    }


def verify_identity_binding(
    payload: Any, expected_x25519_pub: bytes
) -> tuple[bool, str, str, str]:
    """Verify Ed25519 -> X25519 identity binding.

    Returns (ok, error_or_empty, node_id, ed25519_pubkey).
    """
    if not isinstance(payload, dict):
        return False, "binding payload must be a dict", "", ""
    required = {"node_id", "pubkey", "alg", "x25519_pub", "bind_sig"}
    if set(payload.keys()) != required:
        return False, "unexpected binding payload fields", "", ""
    alg = str(payload.get("alg", ""))
    if alg != "ed25519":
        return False, "binding requires ed25519", "", ""
    pubkey = str(payload.get("pubkey", ""))
    nid = str(payload.get("node_id", ""))
    x_hex = str(payload.get("x25519_pub", ""))
    bind_sig = str(payload.get("bind_sig", ""))
    if x_hex != expected_x25519_pub.hex():
        return False, "x25519 static key mismatch in identity binding", "", ""
    if derive_node_id(pubkey) != nid:
        return False, "node_id does not match Ed25519 pubkey", "", ""
    msg = BIND_DOMAIN_SEP + expected_x25519_pub + nid.encode("utf-8")
    if not verify_signature(pubkey, msg, bind_sig, "ed25519"):
        return False, "invalid Ed25519 identity binding signature", "", ""
    return True, "", nid, pubkey


class _CipherState:
    def __init__(self, key: bytes | None = None) -> None:
        self.k: bytes | None = key
        self.n: int = 0

    def has_key(self) -> bool:
        return self.k is not None

    def encrypt_with_ad(self, ad: bytes, plaintext: bytes) -> bytes:
        if self.k is None:
            return plaintext
        if self.n >= MAX_NONCE:
            raise OverflowError("Noise nonce exhausted")
        ct = ChaCha20Poly1305(self.k).encrypt(_noise_nonce(self.n), plaintext, ad)
        self.n += 1
        return ct

    def decrypt_with_ad(self, ad: bytes, ciphertext: bytes) -> bytes:
        if self.k is None:
            return ciphertext
        if self.n >= MAX_NONCE:
            raise OverflowError("Noise nonce exhausted")
        pt = ChaCha20Poly1305(self.k).decrypt(_noise_nonce(self.n), ciphertext, ad)
        self.n += 1
        return pt


class _SymmetricState:
    def __init__(self, protocol_name: bytes = NOISE_PROTOCOL_NAME) -> None:
        if len(protocol_name) <= 32:
            self.h = protocol_name + b"\x00" * (32 - len(protocol_name))
        else:
            self.h = _sha256(protocol_name)
        self.ck = self.h
        self.cs = _CipherState(None)

    def mix_key(self, ikm: bytes) -> None:
        self.ck, temp_k = _hkdf2(self.ck, ikm)
        self.cs = _CipherState(temp_k)

    def mix_hash(self, data: bytes) -> None:
        self.h = _sha256(self.h + data)

    def encrypt_and_hash(self, plaintext: bytes) -> bytes:
        ct = self.cs.encrypt_with_ad(self.h, plaintext)
        self.mix_hash(ct)
        return ct

    def decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        pt = self.cs.decrypt_with_ad(self.h, ciphertext)
        self.mix_hash(ciphertext)
        return pt

    def split(self) -> tuple[bytes, bytes]:
        k1, k2 = _hkdf2(self.ck, b"")
        return k1, k2


class ReplayWindow:
    """64-packet sliding window replay detector for out-of-order UDP datagrams."""

    def __init__(self, window_size: int = 64) -> None:
        self.window_size = window_size
        self.highest: int = -1
        self.bitmap: int = 0

    def check_and_mark(self, counter: int) -> bool:
        """Return True if counter is fresh (and record it); False if replayed/too old."""
        if counter < 0:
            return False
        if self.highest < 0:
            self.highest = counter
            self.bitmap = 1
            return True
        if counter > self.highest:
            shift = counter - self.highest
            if shift >= self.window_size:
                self.bitmap = 1
            else:
                self.bitmap = ((self.bitmap << shift) | 1) & ((1 << self.window_size) - 1)
            self.highest = counter
            return True
        diff = self.highest - counter
        if diff >= self.window_size:
            return False
        mask = 1 << diff
        if self.bitmap & mask:
            return False
        self.bitmap |= mask
        return True


class NoiseSession:
    """Established Noise_XX UDP transport session with forward-secret rekeying."""

    def __init__(
        self,
        *,
        session_id: bytes,
        peer_node_id: str,
        peer_pubkey: str,
        peer_x25519_pub: bytes,
        tx_key: bytes,
        rx_key: bytes,
        handshake_hash: bytes,
        rekey_after_messages: int = DEFAULT_REKEY_AFTER_MESSAGES,
        rekey_after_seconds: float = DEFAULT_REKEY_AFTER_SECONDS,
    ) -> None:
        self.session_id = session_id
        self.peer_node_id = peer_node_id
        self.peer_pubkey = peer_pubkey
        self.peer_x25519_pub = peer_x25519_pub
        self.handshake_hash = handshake_hash

        self._tx_key = tx_key
        self.tx_epoch: int = 0
        self.tx_counter: int = 0
        self.tx_rekeys: int = 0
        self._last_tx_rekey: float = time.monotonic()

        self._rx_key = rx_key
        self.rx_epoch: int = 0
        self.rx_rekeys: int = 0
        self._rx_window = ReplayWindow(64)

        # Brief grace window for in-flight UDP packets during an epoch rollover
        self._prev_rx_epoch: int | None = None
        self._prev_rx_key: bytes | None = None
        self._prev_rx_window: ReplayWindow | None = None
        self._prev_rx_expires: float = 0.0

        self.rekey_after_messages = max(1, int(rekey_after_messages))
        self.rekey_after_seconds = max(0.1, float(rekey_after_seconds))
        self.created_at = time.monotonic()
        self.last_used_at = self.created_at

    def _maybe_rekey_tx(self) -> None:
        now = time.monotonic()
        if (
            self.tx_counter >= self.rekey_after_messages
            or (now - self._last_tx_rekey) >= self.rekey_after_seconds
        ):
            self.force_rekey()

    def force_rekey(self) -> int:
        """Advance TX key via Noise REKEY (forward secrecy: old key is discarded)."""
        self._tx_key = noise_rekey(self._tx_key)
        self.tx_epoch = (self.tx_epoch + 1) & 0xFFFF
        self.tx_counter = 0
        self.tx_rekeys += 1
        self._last_tx_rekey = time.monotonic()
        return self.tx_epoch

    def encrypt_frame(self, plaintext: bytes) -> bytes:
        """Encrypt plaintext into an ANT3 FRAME_DATA UDP datagram."""
        self._maybe_rekey_tx()
        epoch = self.tx_epoch
        counter = self.tx_counter
        self.tx_counter += 1
        header = (
            ANT3_MAGIC
            + bytes([FRAME_DATA])
            + self.session_id
            + struct.pack("<HQ", epoch, counter)
        )
        ct = ChaCha20Poly1305(self._tx_key).encrypt(_noise_nonce(counter), plaintext, header)
        self.last_used_at = time.monotonic()
        return header + ct

    def _expire_prev_key(self) -> None:
        if self._prev_rx_key is not None and time.monotonic() > self._prev_rx_expires:
            self._prev_rx_key = None
            self._prev_rx_epoch = None
            self._prev_rx_window = None

    def decrypt_frame(self, frame: bytes) -> tuple[bytes | None, str]:
        """Decrypt and authenticate an ANT3 FRAME_DATA UDP datagram."""
        self._expire_prev_key()
        # Header: 4 (magic) + 1 (type) + 8 (session_id) + 2 (epoch) + 8 (counter) = 23 bytes
        if len(frame) < 23 + 16:
            return None, "truncated encrypted frame"
        if frame[:4] != ANT3_MAGIC or frame[4] != FRAME_DATA:
            return None, "invalid frame magic or type"
        sid = frame[5:13]
        if sid != self.session_id:
            return None, "session_id mismatch"
        header = frame[:23]
        epoch, counter = struct.unpack("<HQ", frame[13:23])
        ct = frame[23:]

        # Case 1: Current RX epoch
        if epoch == self.rx_epoch:
            try:
                pt = ChaCha20Poly1305(self._rx_key).decrypt(_noise_nonce(counter), ct, header)
            except InvalidTag:
                return None, "AEAD authentication failed"
            if not self._rx_window.check_and_mark(counter):
                return None, "replayed packet counter"
            self.last_used_at = time.monotonic()
            return pt, ""

        # Case 2: Previous RX epoch within brief grace period (in-flight UDP reordering)
        if (
            self._prev_rx_epoch is not None
            and self._prev_rx_key is not None
            and self._prev_rx_window is not None
            and epoch == self._prev_rx_epoch
        ):
            try:
                pt = ChaCha20Poly1305(self._prev_rx_key).decrypt(_noise_nonce(counter), ct, header)
            except InvalidTag:
                return None, "AEAD authentication failed"
            if not self._prev_rx_window.check_and_mark(counter):
                return None, "replayed packet counter"
            self.last_used_at = time.monotonic()
            return pt, ""

        # Case 3: Forward epoch jump (peer rekeyed). Derive candidate key, verify AEAD BEFORE committing!
        jump = (epoch - self.rx_epoch) & 0xFFFF
        if 1 <= jump <= MAX_EPOCH_JUMP:
            cand_key = self._rx_key
            for _ in range(jump):
                cand_key = noise_rekey(cand_key)
            try:
                pt = ChaCha20Poly1305(cand_key).decrypt(_noise_nonce(counter), ct, header)
            except InvalidTag:
                return None, "AEAD authentication failed on rekeyed epoch"
            # Authenticated! Commit new RX epoch and keep previous briefly for in-flight UDP.
            self._prev_rx_epoch = self.rx_epoch
            self._prev_rx_key = self._rx_key
            self._prev_rx_window = self._rx_window
            self._prev_rx_expires = time.monotonic() + PREV_KEY_GRACE_SECONDS

            self._rx_key = cand_key
            self.rx_epoch = epoch
            self.rx_rekeys += jump
            self._rx_window = ReplayWindow(64)
            self._rx_window.check_and_mark(counter)
            self.last_used_at = time.monotonic()
            return pt, ""

        return None, f"unexpected epoch {epoch} (current {self.rx_epoch})"


class NoiseXXHandshake:
    """Noise_XX_25519_ChaChaPoly_SHA256 handshake state machine with Ed25519 binding."""

    def __init__(
        self,
        *,
        initiator: bool,
        signer: Signer,
        static_priv: X25519PrivateKey,
        session_id: bytes | None = None,
        rekey_after_messages: int = DEFAULT_REKEY_AFTER_MESSAGES,
        rekey_after_seconds: float = DEFAULT_REKEY_AFTER_SECONDS,
    ) -> None:
        self.initiator = initiator
        self.signer = signer
        self.static_priv = static_priv
        self.session_id = session_id or os.urandom(8)
        self.rekey_after_messages = rekey_after_messages
        self.rekey_after_seconds = rekey_after_seconds

        self._ss = _SymmetricState(NOISE_PROTOCOL_NAME)
        self._ss.mix_hash(NOISE_PROLOGUE)
        self._e: X25519PrivateKey | None = None
        self._re: bytes | None = None
        self._rs: bytes | None = None
        self.peer_node_id: str = ""
        self.peer_pubkey: str = ""
        self.step: int = 0

    def _binding_bytes(self) -> bytes:
        return json.dumps(
            make_identity_binding(self.signer, self.static_priv),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    # ---- Initiator ----

    def write_msg1(self) -> bytes:
        """Initiator -> Responder: -> e"""
        if not self.initiator or self.step != 0:
            raise RuntimeError("write_msg1 called in invalid state")
        self._e = X25519PrivateKey.generate()
        e_pub = x25519_pub_bytes(self._e)
        self._ss.mix_hash(e_pub)
        payload_ct = self._ss.encrypt_and_hash(b"")
        self.step = 1
        return e_pub + payload_ct

    def read_msg2(self, msg2: bytes) -> tuple[bool, str]:
        """Initiator <- Responder: <- e, ee, s, es, encrypted(binding)"""
        if not self.initiator or self.step != 1 or self._e is None:
            return False, "read_msg2 called in invalid state"
        if len(msg2) < 32 + 48 + 16:
            return False, "truncated Noise msg2"
        re_bytes = msg2[:32]
        enc_s = msg2[32:80]
        enc_payload = msg2[80:]
        try:
            re_pub = X25519PublicKey.from_public_bytes(re_bytes)
            self._re = re_bytes
            self._ss.mix_hash(re_bytes)
            self._ss.mix_key(self._e.exchange(re_pub))

            rs_bytes = self._ss.decrypt_and_hash(enc_s)
            if len(rs_bytes) != 32:
                return False, "invalid responder static key length"
            rs_pub = X25519PublicKey.from_public_bytes(rs_bytes)
            self._rs = rs_bytes
            self._ss.mix_key(self._e.exchange(rs_pub))

            bind_raw = self._ss.decrypt_and_hash(enc_payload)
            bind_obj = json.loads(bind_raw.decode("utf-8"))
        except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
            return False, f"Noise msg2 decrypt/parse failed: {exc}"

        ok, err, nid, pubkey = verify_identity_binding(bind_obj, rs_bytes)
        if not ok:
            return False, err
        self.peer_node_id = nid
        self.peer_pubkey = pubkey
        self.step = 2
        return True, ""

    def write_msg3(self) -> tuple[bytes, NoiseSession]:
        """Initiator -> Responder: -> s, se, encrypted(binding) -> NoiseSession"""
        if not self.initiator or self.step != 2 or self._re is None or self._rs is None:
            raise RuntimeError("write_msg3 called in invalid state")
        s_pub = x25519_pub_bytes(self.static_priv)
        enc_s = self._ss.encrypt_and_hash(s_pub)
        re_pub = X25519PublicKey.from_public_bytes(self._re)
        self._ss.mix_key(self.static_priv.exchange(re_pub))
        enc_payload = self._ss.encrypt_and_hash(self._binding_bytes())
        k_init_to_resp, k_resp_to_init = self._ss.split()
        self.step = 3
        session = NoiseSession(
            session_id=self.session_id,
            peer_node_id=self.peer_node_id,
            peer_pubkey=self.peer_pubkey,
            peer_x25519_pub=self._rs,
            tx_key=k_init_to_resp,
            rx_key=k_resp_to_init,
            handshake_hash=self._ss.h,
            rekey_after_messages=self.rekey_after_messages,
            rekey_after_seconds=self.rekey_after_seconds,
        )
        return enc_s + enc_payload, session

    # ---- Responder ----

    def read_msg1(self, msg1: bytes) -> tuple[bool, str]:
        """Responder <- Initiator: -> e"""
        if self.initiator or self.step != 0:
            return False, "read_msg1 called in invalid state"
        if len(msg1) < 32:
            return False, "truncated Noise msg1"
        re_bytes = msg1[:32]
        rest = msg1[32:]
        try:
            X25519PublicKey.from_public_bytes(re_bytes)
            self._re = re_bytes
            self._ss.mix_hash(re_bytes)
            self._ss.decrypt_and_hash(rest)
        except (InvalidTag, ValueError) as exc:
            return False, f"Noise msg1 invalid: {exc}"
        self.step = 1
        return True, ""

    def write_msg2(self) -> bytes:
        """Responder -> Initiator: <- e, ee, s, es, encrypted(binding)"""
        if self.initiator or self.step != 1 or self._re is None:
            raise RuntimeError("write_msg2 called in invalid state")
        self._e = X25519PrivateKey.generate()
        e_pub = x25519_pub_bytes(self._e)
        re_pub = X25519PublicKey.from_public_bytes(self._re)

        self._ss.mix_hash(e_pub)
        self._ss.mix_key(self._e.exchange(re_pub))

        s_pub = x25519_pub_bytes(self.static_priv)
        enc_s = self._ss.encrypt_and_hash(s_pub)
        self._ss.mix_key(self.static_priv.exchange(re_pub))

        enc_payload = self._ss.encrypt_and_hash(self._binding_bytes())
        self.step = 2
        return e_pub + enc_s + enc_payload

    def read_msg3(self, msg3: bytes) -> tuple[NoiseSession | None, str]:
        """Responder <- Initiator: -> s, se, encrypted(binding) -> NoiseSession"""
        if self.initiator or self.step != 2 or self._e is None:
            return None, "read_msg3 called in invalid state"
        if len(msg3) < 48 + 16:
            return None, "truncated Noise msg3"
        enc_s = msg3[:48]
        enc_payload = msg3[48:]
        try:
            rs_bytes = self._ss.decrypt_and_hash(enc_s)
            if len(rs_bytes) != 32:
                return None, "invalid initiator static key length"
            rs_pub = X25519PublicKey.from_public_bytes(rs_bytes)
            self._rs = rs_bytes
            self._ss.mix_key(self._e.exchange(rs_pub))

            bind_raw = self._ss.decrypt_and_hash(enc_payload)
            bind_obj = json.loads(bind_raw.decode("utf-8"))
        except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
            return None, f"Noise msg3 decrypt/parse failed: {exc}"

        ok, err, nid, pubkey = verify_identity_binding(bind_obj, rs_bytes)
        if not ok:
            return None, err
        self.peer_node_id = nid
        self.peer_pubkey = pubkey
        k_init_to_resp, k_resp_to_init = self._ss.split()
        self.step = 3
        session = NoiseSession(
            session_id=self.session_id,
            peer_node_id=self.peer_node_id,
            peer_pubkey=self.peer_pubkey,
            peer_x25519_pub=rs_bytes,
            tx_key=k_resp_to_init,
            rx_key=k_init_to_resp,
            handshake_hash=self._ss.h,
            rekey_after_messages=self.rekey_after_messages,
            rekey_after_seconds=self.rekey_after_seconds,
        )
        return session, ""


# ---- Wire framing helpers ----

def is_encrypted_frame(data: bytes) -> bool:
    return len(data) >= 13 and data[:4] == ANT3_MAGIC


def pack_handshake_frame(frame_type: int, session_id: bytes, payload: bytes) -> bytes:
    if frame_type not in (FRAME_HS1, FRAME_HS2, FRAME_HS3):
        raise ValueError(f"invalid handshake frame type: {frame_type}")
    if len(session_id) != 8:
        raise ValueError("session_id must be 8 bytes")
    return ANT3_MAGIC + bytes([frame_type]) + session_id + payload


@dataclass
class ParsedFrame:
    frame_type: int
    session_id: bytes
    payload: bytes


def parse_encrypted_frame(data: bytes) -> tuple[ParsedFrame | None, str]:
    if not is_encrypted_frame(data):
        return None, "missing ANT3 magic"
    ftype = data[4]
    if ftype not in (FRAME_HS1, FRAME_HS2, FRAME_HS3, FRAME_DATA):
        return None, f"unknown ANT3 frame type {ftype:#x}"
    sid = data[5:13]
    return ParsedFrame(frame_type=ftype, session_id=sid, payload=data[13:]), ""
