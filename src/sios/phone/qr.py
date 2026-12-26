"""Pure-Python ISO/IEC 18004 QR Code generator (Byte mode, ECC Level L, Versions 1..10).

Implements genuine GF(256) (0x11D) Reed-Solomon error correction with block
interleaving, finder/separator/alignment/timing patterns, dark module, BCH(15,5)
format info (masked with 0x5412), and 8-mask penalty evaluation.
"""

from __future__ import annotations

# (version, total_codewords, data_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data, align_centers)
_VERSION_SPEC: dict[int, tuple[int, int, int, int, int, int, int, tuple[int, ...]]] = {
    1:  (26,  19,  7,  1, 19, 0, 0, ()),
    2:  (44,  34,  10, 1, 34, 0, 0, (6, 18)),
    3:  (70,  55,  15, 1, 55, 0, 0, (6, 22)),
    4:  (100, 80,  20, 1, 80, 0, 0, (6, 26)),
    5:  (134, 108, 26, 1, 108, 0, 0, (6, 30)),
    6:  (172, 136, 18, 2, 68, 0, 0, (6, 34)),
    7:  (196, 156, 20, 2, 78, 0, 0, (6, 22, 38)),
    8:  (242, 194, 24, 2, 97, 0, 0, (6, 24, 42)),
    9:  (292, 232, 30, 2, 116, 0, 0, (6, 26, 46)),
    10: (346, 274, 18, 2, 68, 2, 69, (6, 28, 50)),
    11: (404, 324, 20, 4, 81, 0, 0, (6, 30, 54)),
    12: (466, 370, 24, 2, 92, 2, 93, (6, 32, 58)),
    13: (532, 428, 26, 4, 107, 0, 0, (6, 34, 62)),
    14: (581, 461, 30, 3, 115, 1, 116, (6, 26, 46, 66)),
    15: (655, 523, 22, 5, 87, 1, 88, (6, 26, 48, 70)),
    16: (733, 589, 24, 5, 98, 1, 99, (6, 26, 50, 74)),
    17: (815, 647, 28, 1, 107, 5, 108, (6, 30, 54, 78)),
    18: (901, 721, 30, 5, 120, 1, 121, (6, 30, 56, 82)),
    19: (991, 795, 28, 3, 113, 4, 114, (6, 30, 58, 86)),
    20: (1085, 861, 28, 3, 107, 5, 108, (6, 34, 62, 90)),
}

# GF(256) log/exp tables with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        g = _GF_EXP[i]
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, g)
        poly = nxt
    return poly


def rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data) :]


def rs_verify(codewords: list[int], ec_len: int) -> bool:
    """Return True iff all ec_len Reed-Solomon syndromes are zero."""
    for i in range(ec_len):
        val = 0
        root = _GF_EXP[i]
        for c in codewords:
            val = _gf_mul(val, root) ^ c
        if val != 0:
            return False
    return True


def _choose_version(byte_len: int) -> int:
    for v in range(1, 21):
        data_cw = _VERSION_SPEC[v][1]
        count_bits = 8 if v <= 9 else 16
        # 4 mode bits + count_bits + 8 * byte_len <= data_cw * 8
        if 4 + count_bits + 8 * byte_len <= data_cw * 8:
            return v
    raise ValueError(f"QR payload too long ({byte_len} bytes; max 858 bytes for V1-20 ECC-L)")


def _encode_data_codewords(payload: bytes, version: int) -> list[int]:
    data_cw = _VERSION_SPEC[version][1]
    count_bits = 8 if version <= 9 else 16
    bits: list[int] = []

    def _push(val: int, width: int) -> None:
        for i in range(width - 1, -1, -1):
            bits.append((val >> i) & 1)

    _push(0b0100, 4)  # Byte mode indicator
    _push(len(payload), count_bits)
    for b in payload:
        _push(b, 8)
    # Terminator (up to 4 zero bits)
    cap = data_cw * 8
    for _ in range(min(4, cap - len(bits))):
        bits.append(0)
    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)
    out = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)]
    pad_bytes = (0xEC, 0x11)
    pi = 0
    while len(out) < data_cw:
        out.append(pad_bytes[pi % 2])
        pi += 1
    return out


def _interleave_blocks(data_cw: list[int], version: int) -> list[int]:
    _, _, ec_len, g1_n, g1_d, g2_n, g2_d, _ = _VERSION_SPEC[version]
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for _ in range(g1_n):
        blk = data_cw[pos : pos + g1_d]
        pos += g1_d
        data_blocks.append(blk)
        ec_blocks.append(rs_encode(blk, ec_len))
    for _ in range(g2_n):
        blk = data_cw[pos : pos + g2_d]
        pos += g2_d
        data_blocks.append(blk)
        ec_blocks.append(rs_encode(blk, ec_len))

    result: list[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                result.append(blk[i])
    for i in range(ec_len):
        for eblk in ec_blocks:
            result.append(eblk[i])
    return result


def _format_bits(ec_bits: int, mask_id: int) -> int:
    data = (ec_bits << 3) | mask_id
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version << 12
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= 0x1F25 << i
    return (version << 12) | rem


def _mask_fn(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0: return (r + c) % 2 == 0
    if mask_id == 1: return r % 2 == 0
    if mask_id == 2: return c % 3 == 0
    if mask_id == 3: return (r + c) % 3 == 0
    if mask_id == 4: return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5: return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _build_base_matrix(version: int) -> tuple[list[list[int]], list[list[bool]]]:
    n = 17 + 4 * version
    mat = [[0] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def _set(r: int, c: int, val: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            mat[r][c] = val
            func[r][c] = True

    def _finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < n and 0 <= c < n:
                    if 0 <= dr <= 6 and 0 <= dc <= 6:
                        on = dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                        _set(r, c, 1 if on else 0)
                    else:
                        _set(r, c, 0)

    _finder(0, 0)
    _finder(0, n - 7)
    _finder(n - 7, 0)

    # Alignment patterns
    centers = _VERSION_SPEC[version][7]
    for r0 in centers:
        for c0 in centers:
            if func[r0][c0]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    on = abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)
                    _set(r0 + dr, c0 + dc, 1 if on else 0)

    # Timing patterns
    for i in range(8, n - 8):
        if not func[6][i]:
            _set(6, i, 1 if i % 2 == 0 else 0)
        if not func[i][6]:
            _set(i, 6, 1 if i % 2 == 0 else 0)

    # Reserve format info areas & dark module
    for i in range(9):
        if i != 6:
            _set(8, i, 0)
            _set(i, 8, 0)
    for i in range(8):
        _set(8, n - 1 - i, 0)
        _set(n - 1 - i, 8, 0)
    _set(n - 8, 8, 1)  # Dark module

    # Version info for V >= 7
    if version >= 7:
        vb = _version_bits(version)
        for i in range(18):
            bit = (vb >> i) & 1
            r = i // 3
            c = n - 11 + (i % 3)
            _set(r, c, bit)
            _set(c, r, bit)

    return mat, func


def _apply_format(mat: list[list[int]], mask_id: int) -> None:
    n = len(mat)
    fmt = _format_bits(0b01, mask_id)  # ECC Level L = 01
    # Top-left around finder
    coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    coords2 = [(n - 1, 8), (n - 2, 8), (n - 3, 8), (n - 4, 8), (n - 5, 8), (n - 6, 8), (n - 7, 8), (8, n - 8), (8, n - 7), (8, n - 6), (8, n - 5), (8, n - 4), (8, n - 3), (8, n - 2), (8, n - 1)]
    for i in range(15):
        bit = (fmt >> (14 - i)) & 1
        r1, c1 = coords1[i]
        r2, c2 = coords2[i]
        mat[r1][c1] = bit
        mat[r2][c2] = bit


def _penalty(mat: list[list[int]]) -> int:
    n = len(mat)
    score = 0
    for r in range(n):
        run = 1
        for c in range(1, n):
            if mat[r][c] == mat[r][c - 1]:
                run += 1
            else:
                if run >= 5: score += run - 2
                run = 1
        if run >= 5: score += run - 2
    for c in range(n):
        run = 1
        for r in range(1, n):
            if mat[r][c] == mat[r - 1][c]:
                run += 1
            else:
                if run >= 5: score += run - 2
                run = 1
        if run >= 5: score += run - 2
    for r in range(n - 1):
        for c in range(n - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    dark = sum(sum(row) for row in mat)
    score += abs(dark * 20 - n * n * 10) // (n * n) * 10
    return score


def encode_qr_matrix(payload: str) -> list[list[int]]:
    """Encode payload string into a genuine ISO/IEC 18004 QR matrix (0=light, 1=dark)."""
    raw = payload.encode("utf-8")
    version = _choose_version(len(raw))
    data_cw = _encode_data_codewords(raw, version)
    all_cw = _interleave_blocks(data_cw, version)
    bits: list[int] = []
    for b in all_cw:
        for i in range(7, -1, -1):
            bits.append((b >> i) & 1)

    base, func = _build_base_matrix(version)
    n = len(base)
    # Place data bits in ISO-18004 upward/downward 2-column zigzag
    bi = 0
    upward = True
    c = n - 1
    while c > 0:
        if c == 6:
            c -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for r in rows:
            for dc in (0, -1):
                cc = c + dc
                if not func[r][cc]:
                    base[r][cc] = bits[bi] if bi < len(bits) else 0
                    bi += 1
        upward = not upward
        c -= 2

    best_mat: list[list[int]] | None = None
    best_pen = 10**9
    for mask_id in range(8):
        cand = [row[:] for row in base]
        for r in range(n):
            for col in range(n):
                if not func[r][col] and _mask_fn(mask_id, r, col):
                    cand[r][col] ^= 1
        _apply_format(cand, mask_id)
        pen = _penalty(cand)
        if pen < best_pen:
            best_pen = pen
            best_mat = cand
    assert best_mat is not None
    return best_mat


def render_qr_svg(payload: str, *, quiet: int = 4, px: int = 240) -> str:
    """Render a genuine scannable ISO/IEC 18004 QR code as an inline SVG."""
    mat = encode_qr_matrix(payload)
    n = len(mat)
    vb = n + 2 * quiet
    rects = [
        f'<rect x="{c + quiet}" y="{r + quiet}" width="1" height="1" fill="#111"/>'
        for r in range(n)
        for c in range(n)
        if mat[r][c]
    ]
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" width="{px}" height="{px}" role="img" aria-label="SiOS Pairing QR">'
        f'<rect width="{vb}" height="{vb}" fill="#fff"/>'
        + "".join(rects)
        + "</svg>"
    )
