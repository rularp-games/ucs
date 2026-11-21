"""Локальный кодировщик QR-кода (ISO/IEC 18004) для коротких ссылок.

Байтовый режим, уровень коррекции M, версии 1–10 (до 213 байт). Внешних
библиотек и сетевых сервисов нет: матрица и SVG строятся здесь же."""

from __future__ import annotations

from functools import lru_cache

# Уровень M: версия -> (EC-байт на блок, ((блоков, байт данных в блоке), ...)).
_BLOCKS_M = {
    1: (10, ((1, 16),)),
    2: (16, ((1, 28),)),
    3: (26, ((1, 44),)),
    4: (18, ((2, 32),)),
    5: (24, ((2, 43),)),
    6: (16, ((4, 27),)),
    7: (18, ((4, 31),)),
    8: (22, ((2, 38), (2, 39))),
    9: (22, ((3, 36), (2, 37))),
    10: (26, ((4, 43), (1, 44))),
}
_ALIGNMENT = {
    1: (), 2: (6, 18), 3: (6, 22), 4: (6, 26), 5: (6, 30), 6: (6, 34),
    7: (6, 22, 38), 8: (6, 24, 42), 9: (6, 26, 46), 10: (6, 28, 50),
}
MAX_VERSION = max(_BLOCKS_M)
_ECL_M_BITS = 0b00
_FORMAT_MASK = 0x5412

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


class QRTooLong(ValueError):
    """Текст не помещается в QR-код версии 1–10 уровня M."""


def _gf_mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


@lru_cache(maxsize=None)
def _rs_generator(degree: int) -> tuple[int, ...]:
    gen = [1]
    for i in range(degree):
        nxt = [0] * (len(gen) + 1)
        for j, coef in enumerate(gen):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, _EXP[i])
        gen = nxt
    return tuple(gen)


def _rs_ecc(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = list(data) + [0] * degree
    for i in range(len(data)):
        coef = rem[i]
        if coef:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _data_capacity(version: int) -> int:
    return sum(count * size for count, size in _BLOCKS_M[version][1])


def choose_version(payload: bytes) -> int:
    for version in _BLOCKS_M:
        count_bits = 8 if version < 10 else 16
        if 4 + count_bits + 8 * len(payload) <= 8 * _data_capacity(version):
            return version
    raise QRTooLong(f'{len(payload)} байт не помещаются в QR-код версии {MAX_VERSION}-M')


def _codewords(payload: bytes, version: int) -> list[int]:
    capacity = _data_capacity(version)
    bits: list[int] = []

    def put(value: int, length: int) -> None:
        bits.extend((value >> (length - 1 - i)) & 1 for i in range(length))

    put(0b0100, 4)
    put(len(payload), 8 if version < 10 else 16)
    for byte in payload:
        put(byte, 8)
    put(0, min(4, capacity * 8 - len(bits)))
    put(0, -len(bits) % 8)
    data = [int(''.join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    data += [pad[i % 2] for i in range(capacity - len(data))]

    ec_len, groups = _BLOCKS_M[version]
    blocks: list[list[int]] = []
    pos = 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(data[pos:pos + size])
            pos += size
    ecc = [_rs_ecc(block, ec_len) for block in blocks]
    result: list[int] = []
    for i in range(max(len(b) for b in blocks)):
        result += [b[i] for b in blocks if i < len(b)]
    for i in range(ec_len):
        result += [e[i] for e in ecc]
    return result


def _format_bits(mask: int) -> int:
    data = (_ECL_M_BITS << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | (rem & 0x3FF)) ^ _FORMAT_MASK


def _version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | (rem & 0xFFF)


_MASKS = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
)


class _Builder:
    def __init__(self, version: int):
        self.version = version
        self.size = n = 4 * version + 17
        self.dark = [[False] * n for _ in range(n)]
        self.func = [[False] * n for _ in range(n)]
        self._function_patterns()

    def _set(self, r: int, c: int, dark: bool) -> None:
        self.dark[r][c] = dark
        self.func[r][c] = True

    def _function_patterns(self) -> None:
        n = self.size
        for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
            for dr in range(-1, 8):
                for dc in range(-1, 8):
                    r, c = r0 + dr, c0 + dc
                    if 0 <= r < n and 0 <= c < n:
                        inside = 0 <= dr <= 6 and 0 <= dc <= 6
                        ring = dr in (0, 6) or dc in (0, 6)
                        core = 2 <= dr <= 4 and 2 <= dc <= 4
                        self._set(r, c, inside and (ring or core))
        for i in range(8, n - 8):
            self._set(6, i, i % 2 == 0)
            self._set(i, 6, i % 2 == 0)
        pos = _ALIGNMENT[self.version]
        last = len(pos) - 1
        for i, r in enumerate(pos):
            for j, c in enumerate(pos):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        self._set(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)
        self._draw_format(0)
        if self.version >= 7:
            bits = _version_bits(self.version)
            for i in range(18):
                bit = bool((bits >> i) & 1)
                a, b = n - 11 + i % 3, i // 3
                self._set(b, a, bit)
                self._set(a, b, bit)

    def _draw_format(self, mask: int) -> None:
        n = self.size
        bits = _format_bits(mask)
        bit = [bool((bits >> i) & 1) for i in range(15)]
        for i in range(6):
            self._set(i, 8, bit[i])
        self._set(7, 8, bit[6])
        self._set(8, 8, bit[7])
        self._set(8, 7, bit[8])
        for i in range(9, 15):
            self._set(8, 14 - i, bit[i])
        for i in range(8):
            self._set(8, n - 1 - i, bit[i])
        for i in range(8, 15):
            self._set(n - 15 + i, 8, bit[i])
        self._set(n - 8, 8, True)

    def place(self, codewords: list[int]) -> None:
        n = self.size
        total = len(codewords) * 8
        i = 0
        right = n - 1
        while right >= 1:
            if right == 6:
                right = 5
            upward = ((right + 1) & 2) == 0
            for vert in range(n):
                r = n - 1 - vert if upward else vert
                for j in range(2):
                    c = right - j
                    if self.func[r][c]:
                        continue
                    if i < total:
                        self.dark[r][c] = bool((codewords[i >> 3] >> (7 - (i & 7))) & 1)
                        i += 1
            right -= 2

    def masked(self, mask: int) -> list[list[bool]]:
        rule = _MASKS[mask]
        saved = [row[:] for row in self.dark]
        self._draw_format(mask)
        out = [
            [self.dark[r][c] ^ (not self.func[r][c] and rule(r, c)) for c in range(self.size)]
            for r in range(self.size)
        ]
        self.dark = saved
        return out


def _penalty(m: list[list[bool]]) -> int:
    n = len(m)
    score = 0
    lines = [row for row in m] + [[m[r][c] for r in range(n)] for c in range(n)]
    finder = ([True, False, True, True, True, False, True, False, False, False, False],
              [False, False, False, False, True, False, True, True, True, False, True])
    for line in lines:
        run = 1
        for i in range(1, n + 1):
            if i < n and line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        for i in range(n - 10):
            window = line[i:i + 11]
            if window == finder[0] or window == finder[1]:
                score += 40
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    dark = sum(map(sum, m))
    score += abs(dark * 100 // (n * n) - 50) // 5 * 10
    return score


def matrix(text: str, *, mask: int | None = None) -> list[list[bool]]:
    """Матрица QR-кода: True — тёмный модуль. Без «тихой зоны»."""
    payload = text.encode('utf-8')
    version = choose_version(payload)
    builder = _Builder(version)
    builder.place(_codewords(payload, version))
    if mask is not None:
        return builder.masked(mask)
    candidates = [builder.masked(m) for m in range(8)]
    return min(candidates, key=_penalty)


@lru_cache(maxsize=32)
def svg(text: str, *, border: int = 4) -> str:
    """SVG-разметка из одних чисел: текст в неё не попадает."""
    m = matrix(text)
    n = len(m)
    size = n + 2 * border
    parts = []
    for r, row in enumerate(m):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                parts.append(f'M{start + border} {r + border}h{c - start}v1h-{c - start}z')
            else:
                c += 1
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'class="entry-qr-code" role="img" aria-label="QR-код ссылки на страницу входа" '
        f'shape-rendering="crispEdges" style="display:block;width:100%;height:auto">'
        f'<rect width="{size}" height="{size}" fill="#fff"/>'
        f'<path fill="#000" d="{"".join(parts)}"/></svg>'
    )
