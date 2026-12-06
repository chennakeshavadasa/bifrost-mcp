"""An exact, OCR-free data channel built out of coloured terminal cells.

Why this exists
---------------
The only way out of the target machine is pixels.  Reading them with OCR is
fine for a human-facing log and completely unacceptable for design data: a
tesseract run that turns ``l=150n`` into ``1=15Bn`` would have an agent writing
the wrong channel length into a transistor.

So the remote side paints the bytes instead of printing them.  Each terminal
character cell is filled with a background colour drawn from a small palette,
and a cell therefore carries ``bits`` bits.  vncdotool requests the RAW
encoding, so the framebuffer arrives byte-for-byte identical to what the X
server drew -- no JPEG, no subsampling.  Sampling the centre of each cell and
matching it against a palette learned from a calibration frame recovers the
original bytes exactly, and a POSIX ``cksum`` over the frame proves it.

Frame layout (produced by skill/ag_px.sh)
-----------------------------------------
Row 0 is a *sync ramp*: cell *j* takes symbol ``j % 2**bits``.  It re-proves the
palette and the horizontal pitch on every single frame, so a resized window or
a changed font is detected rather than silently mis-decoded.

Column 0 of every later row is a *clock track* alternating two symbols, which
does the same job for the vertical pitch.

The remaining cells carry, most-significant symbol first::

    cksum32 (4 bytes, big endian) || body
    body = magic(2) ver(1) seq(2) index(1) total(1) length(2) || payload

``cksum32`` is the POSIX ``cksum`` CRC of ``body``, which the remote side can
compute with a utility that exists on every Unix rather than with bit twiddling
in awk.
"""

from __future__ import annotations

import struct
from dataclasses import asdict, dataclass
from typing import Sequence

import numpy as np
from PIL import Image

from .errors import CalibrationInvalid, ChannelDecodeError

MAGIC = b"\xa6\x1c"
VERSION = 1
#: Frame version 2: the same layout, and the payloads together are a gzip stream.
VERSION_GZIP = 2
HEADER_LEN = 9  # magic(2) ver(1) seq(2) index(1) total(1) length(2)

#: xterm's stock 16-colour palette.  Only used until calibration learns the
#: real one, which it always should -- users retheme their terminals.
DEFAULT_XTERM_PALETTE: list[tuple[int, int, int]] = [
    (0, 0, 0), (205, 0, 0), (0, 205, 0), (205, 205, 0),
    (0, 0, 238), (205, 0, 205), (0, 205, 205), (229, 229, 229),
    (127, 127, 127), (255, 0, 0), (0, 255, 0), (255, 255, 0),
    (92, 92, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
]

#: Which palette indices carry data at each symbol size.  Fewer bits means
#: more separation between colours, which is the automatic fallback when a
#: desktop's palette turns out to be ambiguous.
#: Only sizes that divide 8 are allowed: a symbol that straddles a byte
#: boundary would need a bit-level packer in awk on the remote side, and awk
#: has no portable bit operators.  1, 2 and 4 bits cover the useful range
#: anyway -- 8 colours buys almost nothing over 4 or 16.
SYMBOL_INDICES: dict[int, list[int]] = {
    1: [0, 7],
    2: [0, 1, 2, 7],
    4: list(range(16)),
    8: list(range(256)),
}

#: Smallest squared RGB distance between two of the 256 colours for 8-bit
#: cells to be used: 10 levels on each channel. ag_px.sh sets the 256 to a
#: lattice at least 36 levels apart (1296); xterm's own defaults sit only 3
#: apart in places (27), so a terminal that ignored the palette is refused,
#: and so is a desktop whose colour depth merges colours.
MIN_SEPARATION_8 = 300

#: Prefix painted before a signal bar: red, green, blue, white.  Chosen because
#: they stay far apart in RGB even on a retheme, and because the sequence does
#: not occur by accident in ordinary terminal output.
SIGNAL_PREFIX = (1, 2, 4, 7)
#: Painted after the data cells so a pitch error cannot go unnoticed.
SIGNAL_SUFFIX = (5, 5)


# --------------------------------------------------------------------------
# POSIX cksum (CRC-32/CKSUM)
# --------------------------------------------------------------------------
def _cksum_table() -> list[int]:
    table = []
    for i in range(256):
        value = i << 24
        for _ in range(8):
            value = ((value << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if value & 0x80000000 \
                else (value << 1) & 0xFFFFFFFF
        table.append(value)
    return table


_CKSUM_TABLE = _cksum_table()


def posix_cksum(data: bytes) -> int:
    """The checksum printed by ``cksum(1)``.

    Implemented here so the laptop can verify a value the EDA box produced with
    a stock coreutils binary -- no extra tooling to install on a locked-down
    machine.
    """
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CKSUM_TABLE[((crc >> 24) ^ byte) & 0xFF]
    length = len(data)
    while length:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CKSUM_TABLE[((crc >> 24) ^ (length & 0xFF)) & 0xFF]
        length >>= 8
    return (~crc) & 0xFFFFFFFF


# --------------------------------------------------------------------------
# geometry
# --------------------------------------------------------------------------
@dataclass
class Geometry:
    origin_x: float
    origin_y: float
    cell_w: float
    cell_h: float
    cols: int
    rows: int

    def centre(self, col: int, row: int) -> tuple[int, int]:
        return (
            int(round(self.origin_x + (col + 0.5) * self.cell_w)),
            int(round(self.origin_y + (row + 0.5) * self.cell_h)),
        )

    def as_dict(self) -> dict:
        return asdict(self)


def _as_array(image: Image.Image) -> np.ndarray:
    if image.mode != "RGB":
        image = image.convert("RGB")
    return np.asarray(image, dtype=np.int16)


def _runs(values: Sequence[int], min_run: int = 2) -> list[tuple[int, int, int]]:
    """Run-length encode, dropping runs shorter than *min_run* (edge blends)."""
    out: list[tuple[int, int, int]] = []
    if not len(values):
        return out
    start = 0
    for i in range(1, len(values) + 1):
        if i == len(values) or values[i] != values[start]:
            if i - start >= min_run:
                out.append((int(values[start]), start, i - start))
            start = i
    return out


def nearest_indices(pixels: np.ndarray, palette: Sequence[Sequence[int]]) -> np.ndarray:
    """Map an (..., 3) array of RGB values to the closest palette index."""
    pal = np.asarray(palette, dtype=np.int32)
    flat = pixels.reshape(-1, 3).astype(np.int32)
    d = ((flat[:, None, :] - pal[None, :, :]) ** 2).sum(axis=2)
    return d.argmin(axis=1).reshape(pixels.shape[:-1])


def sample_cells(
    image: Image.Image,
    geom: Geometry,
    palette: Sequence[Sequence[int]],
    patch: int = 3,
) -> np.ndarray:
    """Return a (rows, cols) array of palette indices.

    Each cell is sampled as the median of a small patch at its centre, which
    shrugs off font antialiasing bleeding in from a neighbouring cell.
    """
    return nearest_indices(sample_colours(image, geom, patch), palette)


def sample_colours(image: Image.Image, geom: Geometry, patch: int = 3) -> np.ndarray:
    """Return a (rows, cols, 3) array: each cell's colour, the median of its centre patch."""
    arr = _as_array(image)
    h, w, _ = arr.shape
    half = max(0, min(patch // 2, int(geom.cell_w // 2) - 1, int(geom.cell_h // 2) - 1))
    # Every cell centre at once, rounded as Geometry.centre rounds (half to even).
    cx = np.rint(geom.origin_x + (np.arange(geom.cols) + 0.5) * geom.cell_w).astype(np.int64)
    cy = np.rint(geom.origin_y + (np.arange(geom.rows) + 0.5) * geom.cell_h).astype(np.int64)
    bad_x = np.flatnonzero((cx < 0) | (cx >= w))
    bad_y = np.flatnonzero((cy < 0) | (cy >= h))
    if bad_x.size or bad_y.size:
        col = int(bad_x[0]) if bad_x.size else 0
        row = int(bad_y[0]) if bad_y.size else 0
        raise CalibrationInvalid(
            f"cell ({col},{row}) centre ({int(cx[col])},{int(cy[row])}) falls outside the "
            f"{w}x{h} capture; the window moved or the region is stale"
        )
    # Each cell's patch, gathered in one indexing operation: (rows, cols, p, p, 3).
    # A patch that would cross the capture's edge repeats the edge pixel.
    offs = np.arange(-half, half + 1)
    ys = np.clip(cy[:, None] + offs[None, :], 0, h - 1)
    xs = np.clip(cx[:, None] + offs[None, :], 0, w - 1)
    patches = arr[ys[:, None, :, None], xs[None, :, None, :]]
    rows, cols = geom.rows, geom.cols
    return np.median(patches.reshape(rows, cols, -1, 3), axis=2).astype(np.int32)


def palette8(image: Image.Image, geom: Geometry) -> tuple[list[list[int]], int]:
    """The 256 colours of a cal8 frame, and the smallest squared distance between two.

    cal8 paints colour i in cell i, row-major from the top left. A separation
    below MIN_SEPARATION_8 means this desktop cannot tell some of them apart.
    """
    if geom.cols * geom.rows < 256:
        raise CalibrationInvalid("the grid has fewer than 256 cells; 8-bit cells need more")
    colours = sample_colours(image, geom).reshape(-1, 3)[:256]
    pal = colours.astype(np.int64)
    d = ((pal[:, None, :] - pal[None, :, :]) ** 2).sum(axis=2)
    np.fill_diagonal(d, np.iinfo(np.int64).max)
    return [list(map(int, c)) for c in colours], int(d.min())


def calibrate(image: Image.Image, expect_colours: int = 16) -> tuple[Geometry, list[list[int]]]:
    """Derive cell pitch, origin and the real palette from a calibration frame.

    The calibration frame is eight rows of a one-cell checkerboard followed by
    one solid row per palette entry.  Pitch comes from the checkerboard's
    transitions, so it works whatever font, border or window size is in play.
    """
    arr = _as_array(image)
    h, w, _ = arr.shape
    if h < 24 or w < 32:
        raise CalibrationInvalid(f"calibration capture is only {w}x{h}; region is wrong")

    # -- horizontal pitch from a scan line inside the checkerboard ---------
    best: list[tuple[int, int, int]] = []

    for y in range(2, min(h, 400)):
        quant = nearest_indices(arr[y], DEFAULT_XTERM_PALETTE)
        runs = [r for r in _runs(quant, min_run=2) if r[0] != 0]
        if len(runs) > len(best):
            best = runs
        if len(runs) > 40:
            break
    if len(best) < 6:
        raise CalibrationInvalid(
            "could not find the checkerboard; is the pixel-channel window "
            "visible, unobscured and showing the calibration frame?"
        )
    widths = np.array([r[2] for r in best[1:-1]] or [r[2] for r in best])
    cell_w = float(np.median(widths))
    origin_x = float(best[0][1])
    # Walk the origin back to the first whole cell on screen.
    while origin_x - cell_w >= 0:
        origin_x -= cell_w

    # -- vertical pitch from a column through the checkerboard -------------
    col_x = int(round(origin_x + cell_w * 0.5))
    col_x = max(0, min(w - 1, col_x))
    column = nearest_indices(arr[:, col_x], DEFAULT_XTERM_PALETTE)
    vruns = [r for r in _runs(column, min_run=2) if r[0] != 0]
    if len(vruns) < 4:
        raise CalibrationInvalid("could not find vertical cell boundaries")
    heights = np.array([r[2] for r in vruns[1:-1]] or [r[2] for r in vruns])
    cell_h = float(np.median(heights))
    origin_y = float(vruns[0][1])
    while origin_y - cell_h >= 0:
        origin_y -= cell_h

    cols = max(1, int((w - origin_x) // cell_w))
    rows = max(1, int((h - origin_y) // cell_h))
    geom = Geometry(origin_x, origin_y, cell_w, cell_h, cols, rows)

    # -- learn the palette from the solid rows -----------------------------
    palette: list[list[int]] = []
    for i in range(expect_colours):
        row = 8 + i
        if row >= rows:
            raise CalibrationInvalid(
                f"only {rows} cell rows fit in the region but the calibration "
                f"frame needs {8 + expect_colours}; make the window taller or "
                "the font smaller"
            )
        samples = []
        for col in range(2, min(cols, 18)):
            cx, cy = geom.centre(col, row)
            if 0 <= cx < w and 0 <= cy < h:
                samples.append(arr[cy, cx])
        if not samples:
            raise CalibrationInvalid("palette row sampling found no pixels")
        palette.append([int(v) for v in np.median(np.array(samples), axis=0)])

    # -- sanity: colours must be far enough apart to tell apart ------------
    pal = np.array(palette, dtype=np.int32)
    dist = ((pal[:, None, :] - pal[None, :, :]) ** 2).sum(axis=2) ** 0.5
    np.fill_diagonal(dist, 1e9)
    if dist.min() < 24:
        a, b = np.unravel_index(dist.argmin(), dist.shape)
        raise CalibrationInvalid(
            f"palette entries {a} and {b} differ by only {dist.min():.0f} in RGB; "
            "lower pixel_channel.bits to 3 or 2, or fix the terminal's colours"
        )
    return geom, palette


# --------------------------------------------------------------------------
# frame decoding
# --------------------------------------------------------------------------
@dataclass
class Frame:
    seq: int
    index: int
    total: int
    payload: bytes
    #: The payload is a slice of the file gzipped on the remote side; the
    #: frames together are one gzip stream (frame version 2).
    compressed: bool = False

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8", errors="replace")


def _check_bits(bits: int) -> int:
    if bits not in SYMBOL_INDICES:
        raise ChannelDecodeError(
            f"unsupported symbol size {bits}; pixel_channel.bits must be one of "
            f"{sorted(SYMBOL_INDICES)}"
        )
    return bits


def symbols_to_bytes(symbols: Sequence[int], bits: int) -> bytes:
    per_byte = 8 // _check_bits(bits)
    out = bytearray()
    for i in range(0, len(symbols) - len(symbols) % per_byte, per_byte):
        value = 0
        for j in range(per_byte):
            value = (value << bits) | int(symbols[i + j])
        out.append(value)
    return bytes(out)


def bytes_to_symbols(data: bytes, bits: int) -> list[int]:
    per_byte = 8 // _check_bits(bits)
    mask = (1 << bits) - 1
    out: list[int] = []
    for byte in data:
        for j in range(per_byte - 1, -1, -1):
            out.append((byte >> (j * bits)) & mask)
    return out


def build_frame_bytes(payload: bytes, seq: int, index: int = 0, total: int = 1,
                      version: int = VERSION) -> bytes:
    """Mirror of what ag_px.sh emits.  Used by the tests and by the encoder."""
    body = (
        MAGIC
        + bytes([version])
        + struct.pack(">H", seq & 0xFFFF)
        + bytes([index & 0xFF, total & 0xFF])
        + struct.pack(">H", len(payload))
        + payload
    )
    return struct.pack(">I", posix_cksum(body)) + body


def parse_frame_bytes(data: bytes) -> Frame:
    if len(data) < 4 + HEADER_LEN:
        raise ChannelDecodeError(f"frame is only {len(data)} bytes, too short to hold a header")
    want = struct.unpack(">I", data[:4])[0]
    body = data[4:]
    if body[:2] != MAGIC:
        raise ChannelDecodeError(
            f"bad magic {body[:2]!r}; the window probably shows something other than a frame"
        )
    version = body[2]
    if version not in (VERSION, VERSION_GZIP):
        raise ChannelDecodeError(f"frame version {version} but this reader speaks "
                                 f"{VERSION} and {VERSION_GZIP}")
    seq, index, total, length = (
        struct.unpack(">H", body[3:5])[0], body[5], body[6],
        struct.unpack(">H", body[7:9])[0],
    )
    if length > len(body) - HEADER_LEN:
        raise ChannelDecodeError(
            f"header claims {length} payload bytes but only {len(body) - HEADER_LEN} are present"
        )
    body = body[: HEADER_LEN + length]
    got = posix_cksum(body)
    if got != want:
        raise ChannelDecodeError(
            f"checksum mismatch (want {want}, got {got}); frame was torn or mis-sampled"
        )
    return Frame(seq=seq, index=index, total=total, payload=body[HEADER_LEN:],
                 compressed=version == VERSION_GZIP)


def decode_frame(
    image: Image.Image,
    geom: Geometry,
    palette: Sequence[Sequence[int]],
    bits: int,
    *,
    check_sync: bool = True,
) -> Frame:
    """Decode one painted frame out of a capture of the pixel-channel window."""
    indices = SYMBOL_INDICES[_check_bits(bits)]
    lookup = {idx: sym for sym, idx in enumerate(indices)}
    cells = sample_cells(image, geom, palette)

    if check_sync:
        ramp = cells[0]
        expected = [indices[j % len(indices)] for j in range(geom.cols)]
        bad = sum(1 for j in range(geom.cols) if int(ramp[j]) != expected[j])
        if bad > max(1, geom.cols // 20):
            raise ChannelDecodeError(
                f"sync row wrong in {bad}/{geom.cols} cells; the window moved, was "
                "resized, or something is drawn on top of it"
            )

    # Data cells, row-major, column 0 (the clock track) left out.
    data = cells[1:, 1:]
    table = np.full(max(len(palette), max(lookup) + 1), -1, dtype=np.int64)
    for idx, sym in lookup.items():
        table[idx] = sym
    syms = table[data]
    if (syms < 0).any():
        row, col = (int(v) for v in np.argwhere(syms < 0)[0])
        raise ChannelDecodeError(
            f"cell ({col + 1},{row + 1}) holds palette index {int(data[row, col])}, "
            f"which is not one of the {len(indices)} data colours"
        )
    return parse_frame_bytes(symbols_to_bytes(syms.ravel().tolist(), bits))


def frame_capacity(geom: Geometry, bits: int) -> int:
    """Payload bytes that fit in one frame of this geometry."""
    _check_bits(bits)
    cells = (geom.cols - 1) * (geom.rows - 1)
    return max(0, (cells * bits) // 8 - 4 - HEADER_LEN)


#: How much faster 8-bit cells must move data before they are used. An 8-bit
#: frame carries twice the bytes of a 4-bit one but takes longer to paint (its
#: colour codes are twice as long), and most reads are a single frame, which
#: 4 bits paints sooner. So 8 bits must clearly win, not just tie.
EIGHT_BIT_GAIN = 1.25


def choose_bits(seconds4: float | None, seconds8: float | None, cap4: int, cap8: int,
                gain: float = EIGHT_BIT_GAIN) -> tuple[int, str]:
    """4 or 8 bits per cell, from the measured seconds per full frame at each.

    Where the screen capture is cheap (a desktop on the same machine or a
    fast link) painting dominates and the two move data about equally fast,
    so 4 bits wins on the short reads that are most reads. Where every
    capture is slow, halving the frames is what counts, and 8 bits wins.
    """
    if not seconds4 or not seconds8:
        return 4, ("could not time a full frame at both depths, so 4 bits, which "
                   "paints a one-frame read soonest")
    r4, r8 = cap4 / seconds4, cap8 / seconds8
    if r8 >= gain * r4:
        return 8, (f"8 bits per cell moved {r8:,.0f} B/s against {r4:,.0f} at 4 bits "
                   f"(at least {gain:g} times as fast), so 8 bits")
    return 4, (f"8 bits per cell moved {r8:,.0f} B/s against {r4:,.0f} at 4 bits, not "
               f"{gain:g} times as fast, and a one-frame read paints sooner at 4 bits, "
               "so 4 bits")


# --------------------------------------------------------------------------
# signal bars: a self-locating channel that needs no calibration
# --------------------------------------------------------------------------
def find_signals(
    image: Image.Image,
    n_cells: int,
    palette: Sequence[Sequence[int]] | None = None,
    *,
    limit: int = 8,
) -> list[list[int]]:
    """Find every signal bar in *image*, topmost first.

    A bar is red/green/blue/white, then *n_cells* data cells, then two magenta
    cells.  The prefix gives both the origin and the cell pitch, so this works
    with no calibration at all -- which is the whole point: it is how the first
    checksum of the session gets read before anything has been uploaded.

    More than one bar can be on screen (the previous command left one), so
    every match is returned and the caller picks the one carrying its nonce.
    """
    pal = list(palette or DEFAULT_XTERM_PALETTE)
    arr = _as_array(image)
    h, w, _ = arr.shape
    found: list[list[int]] = []
    seen: set[tuple[int, ...]] = set()
    for y in range(1, h, 2):
        quant = nearest_indices(arr[y], pal)
        runs = _runs(quant, min_run=2)
        for i in range(len(runs) - 3):
            window = runs[i:i + 4]
            if tuple(r[0] for r in window) != SIGNAL_PREFIX:
                continue
            # The pitch is measured on the *middle* two prefix cells only.
            # The first can be fused with whatever was already on screen to
            # its left, and the last fuses with the first data cell whenever
            # that cell happens to be the same colour -- which, with sixteen
            # data colours, is one bar in sixteen.  Measuring green and blue,
            # whose neighbours are always a different colour, is immune to
            # both.
            green_w, blue_w = window[1][2], window[2][2]
            if abs(green_w - blue_w) > max(2, min(green_w, blue_w) // 2):
                continue
            cell_w = (green_w + blue_w) / 2.0
            # One cell past the end of the blue run is the start of the data,
            # derived rather than measured so a fused white cell cannot shift
            # the whole reading by one position.
            x0 = window[2][1] + window[2][2] + cell_w
            values: list[int] = []
            ok = True
            for k in range(n_cells + len(SIGNAL_SUFFIX)):
                cx = int(round(x0 + (k + 0.5) * cell_w))
                if cx >= w:
                    ok = False
                    break
                patch = arr[max(0, y - 1):y + 2, max(0, cx - 1):cx + 2].reshape(-1, 3)
                values.append(int(nearest_indices(np.median(patch, axis=0)[None, :], pal)[0]))
            if not ok or tuple(values[n_cells:]) != SIGNAL_SUFFIX:
                continue
            data = values[:n_cells]
            if any(v > 15 for v in data):
                continue
            key = tuple(data)
            if key in seen:
                continue
            seen.add(key)
            found.append(data)
            if len(found) >= limit:
                return found
    return found


def find_signal(
    image: Image.Image,
    n_cells: int,
    palette: Sequence[Sequence[int]] | None = None,
) -> list[int] | None:
    """The first signal bar in *image*, or None."""
    hits = find_signals(image, n_cells, palette, limit=1)
    return hits[0] if hits else None


def read_signal_hex(
    image: Image.Image,
    nonce: str,
    n_hex: int,
    palette: Sequence[Sequence[int]] | None = None,
) -> str | None:
    """Return the payload of the bar whose first cells carry *nonce*.

    The nonce is what makes a read unambiguous: a bar left over from the
    previous command is still on screen, and without a nonce the reader would
    cheerfully return a stale checksum.
    """
    want = [int(c, 16) for c in nonce]
    total = len(nonce) + n_hex
    for hit in find_signals(image, total + 1, palette):
        if hit[:len(want)] != want:
            continue
        body = hit[len(want):total]
        if signal_checksum(hit[:total]) != hit[total]:
            continue
        return "".join(f"{v:x}" for v in body)
    return None


def signal_checksum(nibbles: Sequence[int]) -> int:
    return sum(int(n) for n in nibbles) & 0x0F
