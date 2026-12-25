"""GF(256) Vandermonde Reed-Solomon erasure coding for Ants backup shards (ADR 0061).

Splits an encrypted blob into n shards such that ANY k shards reconstruct
the exact original ciphertext, while fewer than k shards reveal nothing
(especially since the input is already ChaCha20-Poly1305 ciphertext).

Zero external dependencies: uses AES polynomial x^8 + x^4 + x^3 + x + 1 (0x11D)
with precomputed log/exp tables.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

_EXP = [0] * 512
_LOG = [0] * 256


def _init_tables() -> None:
    x = 1
    for i in range(255):
        _EXP[i] = x
        _LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _EXP[i] = _EXP[i - 255]


_init_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _gf_div(a: int, b: int) -> int:
    if b == 0:
        raise ZeroDivisionError("GF(256) division by zero")
    if a == 0:
        return 0
    return _EXP[(_LOG[a] - _LOG[b]) % 255]


def _gf_pow(a: int, p: int) -> int:
    if p == 0:
        return 1
    if a == 0:
        return 0
    return _EXP[(_LOG[a] * p) % 255]


def _vandermonde_row(index: int, k: int) -> list[int]:
    x = index + 1
    return [_gf_pow(x, j) for j in range(k)]


def _invert_matrix(matrix: list[list[int]]) -> list[list[int]]:
    n = len(matrix)
    aug = [list(row) + [1 if i == j else 0 for j in range(n)] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = next((r for r in range(col, n) if aug[r][col] != 0), None)
        if pivot is None:
            raise ValueError("Singular matrix in GF(256)")
        if pivot != col:
            aug[col], aug[pivot] = aug[pivot], aug[col]
        inv_p = _gf_div(1, aug[col][col])
        aug[col] = [_gf_mul(v, inv_p) for v in aug[col]]
        for r in range(n):
            if r != col and aug[r][col] != 0:
                factor = aug[r][col]
                aug[r] = [aug[r][c] ^ _gf_mul(factor, aug[col][c]) for c in range(2 * n)]
    return [row[n:] for row in aug]


@dataclass(frozen=True)
class Shard:
    index: int
    k: int
    n: int
    original_len: int
    data: bytes
    sha256: str


def encode_shards(data: bytes, k: int = 3, n: int = 5) -> list[Shard]:
    if not (1 <= k <= n <= 254):
        raise ValueError("Require 1 <= k <= n <= 254")
    orig_len = len(data)
    shard_len = (orig_len + k - 1) // k if orig_len else 1
    padded = data + b"\x00" * (shard_len * k - orig_len)
    blocks = [padded[i * shard_len : (i + 1) * shard_len] for i in range(k)]

    shards: list[Shard] = []
    for idx in range(n):
        coeffs = _vandermonde_row(idx, k)
        out = bytearray(shard_len)
        for j, coeff in enumerate(coeffs):
            if coeff == 0:
                continue
            blk = blocks[j]
            if coeff == 1:
                for i in range(shard_len):
                    out[i] ^= blk[i]
            else:
                log_c = _LOG[coeff]
                for i in range(shard_len):
                    b = blk[i]
                    if b:
                        out[i] ^= _EXP[log_c + _LOG[b]]
        raw = bytes(out)
        shards.append(
            Shard(
                index=idx,
                k=k,
                n=n,
                original_len=orig_len,
                data=raw,
                sha256=hashlib.sha256(raw).hexdigest(),
            )
        )
    return shards


def decode_shards(shards: list[Shard], k: int | None = None, original_len: int | None = None) -> bytes:
    if not shards:
        raise ValueError("No shards supplied")
    k_val = k if k is not None else shards[0].k
    orig = original_len if original_len is not None else shards[0].original_len
    valid: dict[int, Shard] = {}
    for s in shards:
        if hashlib.sha256(s.data).hexdigest() != s.sha256:
            continue
        valid[s.index] = s
    if len(valid) < k_val:
        raise ValueError(f"Need at least {k_val} valid shards, only have {len(valid)}")
    chosen = list(valid.values())[:k_val]
    shard_len = len(chosen[0].data)
    matrix = [_vandermonde_row(s.index, k_val) for s in chosen]
    inv = _invert_matrix(matrix)

    reconstructed = bytearray()
    for row in range(k_val):
        block = bytearray(shard_len)
        for col in range(k_val):
            coeff = inv[row][col]
            if coeff == 0:
                continue
            src = chosen[col].data
            if coeff == 1:
                for i in range(shard_len):
                    block[i] ^= src[i]
            else:
                log_c = _LOG[coeff]
                for i in range(shard_len):
                    b = src[i]
                    if b:
                        block[i] ^= _EXP[log_c + _LOG[b]]
        reconstructed.extend(block)
    return bytes(reconstructed[:orig])
