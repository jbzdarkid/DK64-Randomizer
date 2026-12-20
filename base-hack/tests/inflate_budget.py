"""Offline check of DK64's inflate table budget for every gzip file in a ROM.

DK64's inflate (dk64_boot/inflate.c, gzip 1.2.4's) builds its Huffman tables in a caller-supplied
scratch buffer: huft_build() does `q = scratch + hufts; hufts += z + 1` without any bounds check,
and `hufts` is reset at the start of every deflate block. The end-of-frame file loader and the
sync loader pass a malloc(0x2400) scratch, i.e. room for 0x2400 / sizeof(struct huft) = 1152
entries. A block whose tables need more writes past that heap block.

This decodes every deflate block of every gzip file (pure Python, read-only) and replays
huft_build's table allocation arithmetic exactly, reporting the per-block peak.
"""

import argparse
import json
import sys
from pathlib import Path

POINTER_TABLES = 0x101C50
SCRATCH_BYTES = 0x2400
HUFT_BYTES = 8  # struct huft { u8 e; u8 b; union { u16 n; struct huft *t; } v; }
BUDGET = SCRATCH_BYTES // HUFT_BYTES
LBITS, DBITS = 9, 6  # read from RAM at 0x8000EED4 / 0x8000EED8
BMAX = 16
BORDER = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15]
LEN_BASE = [3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258]
LEN_EXTRA = [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0]
DIST_EXTRA = [0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13]


def huft_entries(lengths, m):
    """Entries huft_build(lengths, n, ..., &m) allocates from the scratch (a port of its loop)."""
    n = len(lengths)
    c = [0] * (BMAX + 1)
    for b in lengths:
        c[b] += 1
    if c[0] == n:
        return 0
    l = m
    j = next(j for j in range(1, BMAX + 1) if c[j])
    k = j
    l = max(l, j)
    i = next(i for i in range(BMAX, 0, -1) if c[i])
    g = i
    l = min(l, i)
    y = 1 << j
    while j < i:
        y -= c[j]
        j += 1
        y <<= 1
    y -= c[i]
    c[i] += y  # dummy codes fill out an incomplete set, as in the C code

    x = [0] * (BMAX + 1)
    code = 0
    h = -1
    w = -l
    total = 0
    for k in range(k, g + 1):
        a = c[k]
        while a:
            a -= 1
            while k > w + l:
                h += 1
                w += l
                z = min(g - w, l)
                j = k - w
                f = 1 << j
                if f > a + 1:
                    f -= a + 1
                    xp = k
                    j += 1
                    while j < z:
                        f <<= 1
                        xp += 1
                        if f <= c[xp]:
                            break
                        f -= c[xp]
                        j += 1
                total += (1 << j) + 1
                if h:
                    x[h] = code
            bit = 1 << (k - 1)
            while code & bit:
                code ^= bit
                bit >>= 1
            code ^= bit
            while (code & ((1 << w) - 1)) != x[h]:
                h -= 1
                w -= l
    return total


class Bits:
    """Deflate's LSB-first bit reader over a byte buffer."""

    def __init__(self, data, pos):
        """Start reading data at byte offset pos."""
        self.data, self.pos, self.bit = data, pos, 0

    def get(self, n):
        """Read an n-bit value LSB-first, raising EOFError past the end of data."""
        v = 0
        for i in range(n):
            if self.pos >= len(self.data):
                raise EOFError
            v |= ((self.data[self.pos] >> self.bit) & 1) << i
            self.bit += 1
            if self.bit == 8:
                self.bit = 0
                self.pos += 1
        return v


def build_decoder(lengths):
    """Canonical Huffman decoder: {(length, code): symbol}, read MSB-first bit by bit."""
    counts = [0] * 17
    for b in lengths:
        if b:
            counts[b] += 1
    code, next_code = 0, [0] * 17
    for b in range(1, 17):
        code = (code + counts[b - 1]) << 1
        next_code[b] = code
    table = {}
    for sym, b in enumerate(lengths):
        if b:
            table[(b, next_code[b])] = sym
            next_code[b] += 1
    return table


def decode(bits, table):
    """Read one Huffman-coded symbol from bits using a build_decoder table."""
    code = 0
    for length in range(1, 17):
        code = (code << 1) | bits.get(1)
        sym = table.get((length, code))
        if sym is not None:
            return sym
    raise ValueError("bad huffman code")


FIXED_LIT = [8] * 144 + [9] * 112 + [7] * 24 + [8] * 8
FIXED_DIST = [5] * 30


def skip_codes(bits, lit, dist):
    """Consume a block's literal/length and distance codes up to end-of-block."""
    while True:
        sym = decode(bits, lit)
        if sym < 256:
            continue
        if sym == 256:
            return
        bits.get(LEN_EXTRA[sym - 257])
        bits.get(DIST_EXTRA[decode(bits, dist)])


def stream_blocks(data):
    """Yield the scratch entries each deflate block of a gzip member needs."""
    flags = data[3]
    pos = 10
    if flags & 4:
        pos += 2 + data[pos] + (data[pos + 1] << 8)
    if flags & 8:
        pos = data.index(0, pos) + 1
    if flags & 16:
        pos = data.index(0, pos) + 1
    if flags & 2:
        pos += 2
    bits = Bits(data, pos)
    while True:
        final = bits.get(1)
        kind = bits.get(2)
        if kind == 0:
            if bits.bit:
                bits.bit, bits.pos = 0, bits.pos + 1
            size = data[bits.pos] | (data[bits.pos + 1] << 8)
            bits.pos += 4 + size
            yield 0
        elif kind == 1:
            yield huft_entries(FIXED_LIT, 7) + huft_entries(FIXED_DIST, 5)
            skip_codes(bits, build_decoder(FIXED_LIT), build_decoder(FIXED_DIST))
        elif kind == 2:
            nl, nd, nb = bits.get(5) + 257, bits.get(5) + 1, bits.get(4) + 4
            cl = [0] * 19
            for j in range(nb):
                cl[BORDER[j]] = bits.get(3)
            used = huft_entries(cl, 7)
            cl_dec = build_decoder(cl)
            lengths = []
            while len(lengths) < nl + nd:
                sym = decode(bits, cl_dec)
                if sym < 16:
                    lengths.append(sym)
                elif sym == 16:
                    lengths += [lengths[-1]] * (3 + bits.get(2))
                elif sym == 17:
                    lengths += [0] * (3 + bits.get(3))
                else:
                    lengths += [0] * (11 + bits.get(7))
            lit, dst = lengths[:nl], lengths[nl:]
            used += huft_entries(lit, LBITS) + huft_entries(dst, DBITS)
            yield used
            skip_codes(bits, build_decoder(lit), build_decoder(dst))
        else:
            raise ValueError("reserved block type")
        if final:
            return


def scan(rom_path, tables=None):
    """Return the peak scratch entries, or a decode error, for each gzip file in the ROM's pointer tables."""
    rom = Path(rom_path).read_bytes()
    be = lambda o: int.from_bytes(rom[o : o + 4], "big")
    results = []
    for table in tables if tables is not None else range(32):
        count = be(POINTER_TABLES + 0x80 + 4 * table)
        if count <= 0 or count > 0x10000:
            continue
        base = POINTER_TABLES + be(POINTER_TABLES + 4 * table)
        for i in range(count):
            st, fi = be(base + 4 * i), be(base + 4 * i + 4)
            if st & 0x80000000:
                continue
            a, b = POINTER_TABLES + (st & 0x7FFFFFFF), POINTER_TABLES + (fi & 0x7FFFFFFF)
            if b <= a or rom[a : a + 2] != b"\x1f\x8b":
                continue
            try:
                peak = max(stream_blocks(rom[a:b]))
            except (EOFError, ValueError, IndexError) as error:
                results.append({"table": table, "file": i, "error": str(error)})
                continue
            results.append({"table": table, "file": i, "peak": peak, "over": peak > BUDGET})
    return results


def main(argv=None):
    """Scan a ROM and report gzip files whose inflate tables exceed the scratch budget."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("rom", type=Path)
    parser.add_argument("--tables", type=int, nargs="*")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    results = scan(args.rom, args.tables)
    over = [r for r in results if r.get("over")]
    errors = [r for r in results if "error" in r]
    peaks = sorted((r["peak"] for r in results if "peak" in r), reverse=True)
    print(f"{args.rom.name}: {len(results)} gzip files, budget {BUDGET} entries, max peak {peaks[0] if peaks else 0}, {len(over)} over budget, {len(errors)} undecodable")
    for r in sorted(over, key=lambda r: -r["peak"])[:40]:
        print(f"   table {r['table']:2d} file {r['file']:#06x}: needs {r['peak']} entries ({r['peak'] * HUFT_BYTES:#x} bytes)")
    if args.json:
        args.json.write_text(json.dumps(results), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
