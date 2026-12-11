#!/usr/bin/env python3
"""webdoc_qr.py - minimal ISO/IEC 18004 QR Code encoder (Byte mode, ECC-L, V1-V10).

Pure Python standard library, zero external services or packages. Used to
render local TOTP enrollment QR codes (`otpauth://totp/...`) directly as SVG
rectangles so TOTP secrets never leave the server/browser.
"""

# GF(256) lookup tables with primitive polynomial 0x11d (x^8 + x^4 + x^3 + x^2 + 1).
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a, b):
    return 0 if (a == 0 or b == 0) else _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree):
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        factor = _EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, factor)
        poly = nxt
    return poly


def _rs_remainder(data, ec_len):
    gen = _rs_generator(ec_len)
    rem = [0] * ec_len
    for b in data:
        factor = b ^ rem.pop(0)
        rem.append(0)
        if factor:
            for i in range(ec_len):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


# Version specs for ECC Level L (versions 1..10):
# (total_data_cw, ec_cw_per_block, group1_blocks, group1_data_cw, group2_blocks, group2_data_cw, alignment_centers)
_VERSIONS_L = {
    1:  (19,  7,  1, 19, 0,  0, ()),
    2:  (34,  10, 1, 34, 0,  0, (6, 18)),
    3:  (55,  15, 1, 55, 0,  0, (6, 22)),
    4:  (80,  20, 1, 80, 0,  0, (6, 26)),
    5:  (108, 26, 1, 108, 0, 0, (6, 30)),
    6:  (136, 18, 2, 68, 0,  0, (6, 34)),
    7:  (156, 20, 2, 78, 0,  0, (6, 22, 38)),
    8:  (194, 24, 2, 97, 0,  0, (6, 24, 42)),
    9:  (232, 30, 2, 116, 0, 0, (6, 26, 46)),
    10: (274, 18, 2, 68, 2, 69, (6, 28, 50)),
}


def _select_version(byte_len):
    for ver in range(1, 11):
        data_cw = _VERSIONS_L[ver][0]
        count_bits = 8 if ver <= 9 else 16
        # 4 mode bits + count_bits + 8*byte_len <= data_cw * 8
        if 4 + count_bits + 8 * byte_len <= data_cw * 8:
            return ver
    raise ValueError("QR payload too long (max 271 bytes)")


def _encode_data(payload, ver):
    data_cw, ec_cw, g1_b, g1_d, g2_b, g2_d, _ = _VERSIONS_L[ver]
    count_bits = 8 if ver <= 9 else 16
    bits = []

    def push(val, width):
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload), count_bits)
    for b in payload:
        push(b, 8)
    cap_bits = data_cw * 8
    push(0, min(4, cap_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        v = 0
        for j in range(8):
            v = (v << 1) | bits[i + j]
        codewords.append(v)
    pad = (0xEC, 0x11)
    p = 0
    while len(codewords) < data_cw:
        codewords.append(pad[p])
        p ^= 1

    # Split into blocks and compute Reed-Solomon EC codewords.
    blocks = []
    pos = 0
    for _ in range(g1_b):
        blk = codewords[pos:pos + g1_d]
        pos += g1_d
        blocks.append((blk, _rs_remainder(blk, ec_cw)))
    for _ in range(g2_b):
        blk = codewords[pos:pos + g2_d]
        pos += g2_d
        blocks.append((blk, _rs_remainder(blk, ec_cw)))

    # Interleave data then EC codewords.
    out = []
    max_d = max(len(b[0]) for b in blocks)
    for i in range(max_d):
        for d, _ in blocks:
            if i < len(d):
                out.append(d[i])
    for i in range(ec_cw):
        for _, e in blocks:
            out.append(e[i])
    return out


def _format_bits(mask):
    # ECC Level L = 01
    data = (0b01 << 3) | mask
    rem = data << 10
    for shift in range(14, 9, -1):
        if rem & (1 << shift):
            rem ^= 0x537 << (shift - 10)
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(ver):
    rem = ver << 12
    for shift in range(17, 11, -1):
        if rem & (1 << shift):
            rem ^= 0x1F25 << (shift - 12)
    return (ver << 12) | rem


def _build_matrix(ver, stream):
    size = ver * 4 + 17
    grid = [[None] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def put(r, c, val, func=True):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = bool(val)
            if func:
                is_func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    dark = (0 <= dr <= 6 and 0 <= dc <= 6) and (
                        dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    put(r, c, dark)

    # Alignment patterns (must be placed BEFORE timing patterns so centers on
    # row 6 / col 6 in Version 7+ are not skipped due to timing is_func marks;
    # only the three finder-pattern corners are already marked in is_func).
    centers = _VERSIONS_L[ver][6]
    for ar in centers:
        for ac in centers:
            if is_func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    put(ar + dr, ac + dc, max(abs(dr), abs(dc)) != 1)

    # Timing patterns
    for i in range(8, size - 8):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)

    # Reserve format info areas & dark module
    for i in range(9):
        if i != 6:
            put(8, i, False)
            put(i, 8, False)
    for i in range(8):
        put(8, size - 1 - i, False)
        put(size - 1 - i, 8, False)
    put(size - 8, 8, True)  # dark module

    # Version info for ver >= 7
    if ver >= 7:
        vbits = _version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r = i // 3
            c = size - 11 + (i % 3)
            put(r, c, bit)
            put(c, r, bit)

    # Place data bits in upward/downward 2-column zigzag
    bit_stream = []
    for b in stream:
        for shift in range(7, -1, -1):
            bit_stream.append(bool((b >> shift) & 1))
    bi = 0
    upward = True
    c = size - 1
    while c > 0:
        if c == 6:
            c -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                cc = c + dc
                if not is_func[r][cc]:
                    grid[r][cc] = bit_stream[bi] if bi < len(bit_stream) else False
                    bi += 1
        c -= 2
        upward = not upward
    return size, grid, is_func


def _apply_format(size, mat, mask):
    fbits = _format_bits(mask)
    # Copy 1 (top-left)
    coords1 = (
        [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8)] +
        [(7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    )
    # Copy 2 (bottom-left + top-right)
    coords2 = (
        [(size - 1 - i, 8) for i in range(7)] +
        [(8, size - 8 + i) for i in range(8)]
    )
    for i in range(15):
        bit = bool((fbits >> (14 - i)) & 1)
        r1, c1 = coords1[i]
        r2, c2 = coords2[i]
        mat[r1][c1] = bit
        mat[r2][c2] = bit


def _mask_cond(mask, r, c):
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty(size, mat):
    score = 0
    # Rule 1: runs of 5+ same color in rows and columns
    for r in range(size):
        run = 1
        for c in range(1, size):
            if mat[r][c] == mat[r][c - 1]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for c in range(size):
        run = 1
        for r in range(1, size):
            if mat[r][c] == mat[r - 1][c]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    # Rule 2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    # Rule 4: dark/light balance
    dark = sum(1 for r in range(size) for c in range(size) if mat[r][c])
    pct = abs(dark * 100 // (size * size) - 50) // 5
    score += pct * 10
    return score


def encode_qr(text):
    """Encode UTF-8 text into a QR matrix.

    Returns {"version": v, "size": N, "quiet": 4, "dark": [[x, y], ...]}.
    """
    payload = str(text or "").encode("utf-8")
    ver = _select_version(len(payload))
    stream = _encode_data(payload, ver)
    size, base, is_func = _build_matrix(ver, stream)
    best_mat = None
    best_score = None
    for mask in range(8):
        cand = [
            [
                (not base[r][c]) if (not is_func[r][c] and _mask_cond(mask, r, c)) else base[r][c]
                for c in range(size)
            ]
            for r in range(size)
        ]
        _apply_format(size, cand, mask)
        sc = _penalty(size, cand)
        if best_score is None or sc < best_score:
            best_score = sc
            best_mat = cand
    dark = [[c, r] for r in range(size) for c in range(size) if best_mat[r][c]]
    return {"version": ver, "size": size, "quiet": 4, "dark": dark}
