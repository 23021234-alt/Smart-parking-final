"""Pure-Python ISO/IEC 18004 QR Code SVG generator (Byte mode, EC Level L)."""

from __future__ import annotations

from typing import Callable

# Version table for EC Level L (Versions 1..9; all use 8-bit Byte count indicator).
# (version, total_cw, ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw, align_centers, remainder_bits)
_VERSION_SPEC_L: tuple[tuple[int, int, int, int, int, int, int, tuple[int, ...], int], ...] = (
    (1, 26, 7, 1, 19, 0, 0, (), 0),
    (2, 44, 10, 1, 34, 0, 0, (6, 18), 7),
    (3, 70, 15, 1, 55, 0, 0, (6, 22), 7),
    (4, 100, 20, 1, 80, 0, 0, (6, 26), 7),
    (5, 134, 26, 1, 108, 0, 0, (6, 30), 7),
    (6, 172, 18, 2, 68, 0, 0, (6, 34), 7),
    (7, 196, 20, 2, 78, 0, 0, (6, 22, 38), 0),
    (8, 242, 24, 2, 97, 0, 0, (6, 24, 42), 0),
    (9, 292, 30, 2, 116, 0, 0, (6, 26, 46), 0),
)

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D).
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf_tables() -> None:
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_EXP[i + 255] = x
        _GF_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D


_init_gf_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_encode_block(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator_poly(ec_count)
    buf = data + [0] * ec_count
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return buf[len(data) :]


def _select_version_L(byte_len: int) -> tuple[int, int, int, int, int, int, int, tuple[int, ...], int]:
    for spec in _VERSION_SPEC_L:
        total_data_cw = spec[3] * spec[4] + spec[5] * spec[6]
        # 4-bit mode + 8-bit count + payload bytes <= total_data_cw * 8 bits
        if 12 + byte_len * 8 <= total_data_cw * 8:
            return spec
    max_cap = _VERSION_SPEC_L[-1][3] * _VERSION_SPEC_L[-1][4] - 2
    raise ValueError(f"Payload too long ({byte_len} bytes); max supported is {max_cap} bytes (Version 9-L).")


def _encode_data_codewords(payload: bytes, total_data_cw: int) -> list[int]:
    bits: list[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode = 0100, 8-bit character count indicator for Versions 1..9
    push_bits(0b0100, 4)
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)

    capacity_bits = total_data_cw * 8
    # Terminator (up to 4 zero bits)
    term_len = min(4, capacity_bits - len(bits))
    bits.extend([0] * term_len)

    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: list[int] = []
    for i in range(0, len(bits), 8):
        byte = 0
        for b in bits[i : i + 8]:
            byte = (byte << 1) | b
        codewords.append(byte)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_bytes[pad_idx])
        pad_idx ^= 1

    return codewords


def _build_interleaved_bits(
    data_codewords: list[int],
    ec_cw_per_block: int,
    g1_blocks: int,
    g1_data_cw: int,
    g2_blocks: int,
    g2_data_cw: int,
    remainder_bits: int,
) -> list[int]:
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0

    for _ in range(g1_blocks):
        blk = data_codewords[offset : offset + g1_data_cw]
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode_block(blk, ec_cw_per_block))
        offset += g1_data_cw

    for _ in range(g2_blocks):
        blk = data_codewords[offset : offset + g2_data_cw]
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode_block(blk, ec_cw_per_block))
        offset += g2_data_cw

    interleaved: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])

    for i in range(ec_cw_per_block):
        for ec in ec_blocks:
            interleaved.append(ec[i])

    bits: list[int] = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            bits.append((cw >> shift) & 1)
    bits.extend([0] * remainder_bits)
    return bits


def _bch_format_info(mask_id: int) -> int:
    # Error Correction Level L = 0b01
    fmt5 = (0b01 << 3) | (mask_id & 0b111)
    rem = fmt5 << 10
    gen = 0x537
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= gen << shift
    return ((fmt5 << 10) | rem) ^ 0x5412


def _bch_version_info(version: int) -> int:
    rem = version << 12
    gen = 0x1F25
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= gen << shift
    return (version << 12) | rem


def _init_function_matrix(
    version: int, align_centers: tuple[int, ...]
) -> tuple[list[list[int]], list[list[bool]]]:
    dim = 17 + 4 * version
    grid = [[0] * dim for _ in range(dim)]
    is_func = [[False] * dim for _ in range(dim)]

    def set_func(r: int, c: int, val: int) -> None:
        grid[r][c] = val
        is_func[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            r = top + dr
            if not (0 <= r < dim):
                continue
            for dc in range(-1, 8):
                c = left + dc
                if not (0 <= c < dim):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_func(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    set_func(r, c, 1)
                else:
                    set_func(r, c, 0)

    place_finder(0, 0)
    place_finder(0, dim - 7)
    place_finder(dim - 7, 0)

    # Alignment patterns (Version >= 2)
    for cr in align_centers:
        for cc in align_centers:
            if is_func[cr][cc]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_func(cr + dr, cc + dc, val)

    # Timing patterns
    for i in range(8, dim - 8):
        bit = 1 if i % 2 == 0 else 0
        set_func(6, i, bit)
        set_func(i, 6, bit)

    # Dark module
    set_func(4 * version + 9, 8, 1)

    # Reserve format information cells
    for i in range(9):
        if i != 6:
            is_func[8][i] = True
            is_func[i][8] = True
    for i in range(dim - 8, dim):
        is_func[8][i] = True
    for i in range(dim - 7, dim):
        is_func[i][8] = True

    # Version information (Version >= 7)
    if version >= 7:
        vinfo = _bch_version_info(version)
        for i in range(18):
            bit = (vinfo >> i) & 1
            a = dim - 11 + (i % 3)
            b = i // 3
            set_func(a, b, bit)
            set_func(b, a, bit)

    return grid, is_func


def _place_data_bits(grid: list[list[int]], is_func: list[list[bool]], bits: list[int]) -> None:
    dim = len(grid)
    bit_idx = 0
    total_bits = len(bits)
    col = dim - 1
    upward = True

    while col > 0:
        if col == 6:
            col -= 1
        rows = range(dim - 1, -1, -1) if upward else range(dim)
        for r in rows:
            for c in (col, col - 1):
                if not is_func[r][c]:
                    grid[r][c] = bits[bit_idx] if bit_idx < total_bits else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    if bit_idx != total_bits:
        raise RuntimeError(f"Bit placement mismatch: placed {bit_idx}, expected {total_bits}")


def _write_format_info(grid: list[list[int]], mask_id: int) -> None:
    dim = len(grid)
    fmt = _bch_format_info(mask_id)

    # Top-left copy (MSB bit 14 at (8, 0) down to LSB bit 0 at (0, 8))
    tl_coords = (
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    )
    for idx, (r, c) in enumerate(tl_coords):
        grid[r][c] = (fmt >> (14 - idx)) & 1

    # Bottom-left + top-right copy
    for i in range(7):
        grid[dim - 1 - i][8] = (fmt >> (14 - i)) & 1
    for i in range(8):
        grid[8][dim - 8 + i] = (fmt >> (7 - i)) & 1


_MASK_FUNCS: tuple[Callable[[int, int], bool], ...] = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
    lambda r, c: ((r * c) % 2) + ((r * c) % 3) == 0,
    lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
    lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
)


def _penalty_score(grid: list[list[int]]) -> int:
    dim = len(grid)
    penalty = 0

    # N1: 5+ consecutive same-color modules in rows and columns
    def line_n1(seq: list[int]) -> int:
        score = 0
        run = 1
        for i in range(1, dim):
            if seq[i] == seq[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
        return score

    for r in range(dim):
        penalty += line_n1(grid[r])
    for c in range(dim):
        penalty += line_n1([grid[r][c] for r in range(dim)])

    # N2: 2x2 same-color blocks
    for r in range(dim - 1):
        row0 = grid[r]
        row1 = grid[r + 1]
        for c in range(dim - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                penalty += 3

    # N3: finder-like 1:1:3:1:1 patterns with 4-module light margin
    pat1 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    pat2 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    for r in range(dim):
        row = tuple(grid[r])
        for c in range(dim - 10):
            seg = row[c : c + 11]
            if seg == pat1 or seg == pat2:
                penalty += 40
    for c in range(dim):
        col = tuple(grid[r][c] for r in range(dim))
        for r in range(dim - 10):
            seg = col[r : r + 11]
            if seg == pat1 or seg == pat2:
                penalty += 40

    # N4: proportion of dark modules relative to 50%
    dark = sum(sum(row) for row in grid)
    total = dim * dim
    pct = (dark * 100.0) / total
    penalty += int(abs(pct - 50.0) // 5) * 10
    return penalty


def encode_qr_matrix(data: str) -> list[list[int]]:
    """Encode a UTF-8 string into an ISO/IEC 18004 QR matrix (0=light, 1=dark)."""
    payload = data.encode("utf-8")
    version, _, ec_per_blk, g1_blk, g1_data, g2_blk, g2_data, align, rem_bits = _select_version_L(len(payload))
    total_data_cw = g1_blk * g1_data + g2_blk * g2_data

    data_cw = _encode_data_codewords(payload, total_data_cw)
    bits = _build_interleaved_bits(data_cw, ec_per_blk, g1_blk, g1_data, g2_blk, g2_data, rem_bits)

    base_grid, is_func = _init_function_matrix(version, align)
    _place_data_bits(base_grid, is_func, bits)

    dim = len(base_grid)
    best_grid: list[list[int]] | None = None
    best_score = 10**9

    for mask_id, mask_fn in enumerate(_MASK_FUNCS):
        cand = [row[:] for row in base_grid]
        for r in range(dim):
            for c in range(dim):
                if not is_func[r][c] and mask_fn(r, c):
                    cand[r][c] ^= 1
        _write_format_info(cand, mask_id)
        score = _penalty_score(cand)
        if score < best_score:
            best_score = score
            best_grid = cand

    assert best_grid is not None
    return best_grid


def render_qr_svg(data: str, size: int = 200) -> str:
    """Render a scannable ISO/IEC 18004 QR code SVG string for `data`."""
    if size <= 0:
        raise ValueError("size must be a positive integer")

    matrix = encode_qr_matrix(data)
    dim = len(matrix)
    quiet = 4
    total = dim + quiet * 2

    path_cmds: list[str] = []
    for r, row in enumerate(matrix):
        y = r + quiet
        c = 0
        while c < dim:
            if row[c]:
                start = c
                while c < dim and row[c]:
                    c += 1
                width = c - start
                path_cmds.append(f"M{start + quiet},{y}h{width}v1h-{width}z")
            else:
                c += 1

    path_d = "".join(path_cmds)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{size}" height="{size}" shape-rendering="crispEdges" '
        f'role="img" aria-label="QR Code">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#0b1220"/>'
        f"</svg>"
    )
