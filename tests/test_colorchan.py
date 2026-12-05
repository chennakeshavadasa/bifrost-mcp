"""The exact channel: checksum, packing, geometry, decode, and failure modes."""

from __future__ import annotations

import random
import subprocess

import pytest
from conftest import calibration_cells, frame_cells, render_cells, signal_image

from bifrost_mcp import colorchan as cc
from bifrost_mcp.errors import CalibrationInvalid, ChannelDecodeError

PALETTE = cc.DEFAULT_XTERM_PALETTE


# -- POSIX cksum ------------------------------------------------------------
@pytest.mark.parametrize(
    "data",
    [b"", b"a", b"hello world\n", bytes(range(256)), b"\x00" * 1000,
     b"I M1 pdk_lib/nmos_lvt w=1.2u l=150n nf=4\n" * 50],
)
def test_cksum_matches_coreutils(data: bytes) -> None:
    """Our cksum must equal the one the EDA box will compute."""
    want = int(subprocess.run(["cksum"], input=data, capture_output=True,
                              check=True).stdout.split()[0])
    assert cc.posix_cksum(data) == want


def test_cksum_random_corpus() -> None:
    rng = random.Random(1234)
    for _ in range(40):
        data = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 2000)))
        want = int(subprocess.run(["cksum"], input=data, capture_output=True,
                                  check=True).stdout.split()[0])
        assert cc.posix_cksum(data) == want


# -- symbol packing ---------------------------------------------------------
@pytest.mark.parametrize("bits", [1, 2, 4])
def test_symbol_roundtrip(bits: int) -> None:
    rng = random.Random(bits)
    for _ in range(50):
        data = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 300)))
        assert cc.symbols_to_bytes(cc.bytes_to_symbols(data, bits), bits) == data


def test_bits_that_do_not_divide_a_byte_are_refused() -> None:
    # 3 bits per cell would straddle byte boundaries and need a bit-level
    # packer in awk, which has no portable bit operators.
    with pytest.raises(ChannelDecodeError):
        cc.bytes_to_symbols(b"x", 3)
    with pytest.raises(ChannelDecodeError):
        cc.symbols_to_bytes([0], 5)


# -- frames -----------------------------------------------------------------
def test_frame_roundtrip_random() -> None:
    rng = random.Random(7)
    for _ in range(200):
        payload = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 400)))
        seq, index, total = rng.randrange(65536), rng.randrange(4), rng.randrange(1, 5)
        frame = cc.parse_frame_bytes(cc.build_frame_bytes(payload, seq, index, total))
        assert frame.payload == payload
        assert (frame.seq, frame.index, frame.total) == (seq, index, total)


def test_frame_detects_single_bit_corruption() -> None:
    raw = bytearray(cc.build_frame_bytes(b"w=1.2u l=150n nf=16", 0x1234))
    raw[12] ^= 0x01
    with pytest.raises(ChannelDecodeError, match="checksum"):
        cc.parse_frame_bytes(bytes(raw))


def test_frame_rejects_foreign_content() -> None:
    with pytest.raises(ChannelDecodeError, match="magic"):
        cc.parse_frame_bytes(b"\x00\x00\x00\x00" + b"not a frame at all")


def test_frame_rejects_truncation() -> None:
    with pytest.raises(ChannelDecodeError):
        cc.parse_frame_bytes(cc.build_frame_bytes(b"abc", 1)[:6])


def test_frame_rejects_a_future_version() -> None:
    raw = bytearray(cc.build_frame_bytes(b"abc", 1))
    raw[4 + 2] = 99
    with pytest.raises(ChannelDecodeError, match="version"):
        cc.parse_frame_bytes(bytes(raw))


# -- geometry and decoding from pixels --------------------------------------
def test_calibrate_recovers_geometry_and_palette() -> None:
    cells = calibration_cells(120, 30)
    image = render_cells(cells, PALETTE, cell_w=7, cell_h=13, origin=(4, 2))
    geom, palette = cc.calibrate(image)
    assert geom.cell_w == pytest.approx(7, abs=0.6)
    assert geom.cell_h == pytest.approx(13, abs=0.6)
    assert palette[:16] == [list(c) for c in PALETTE[:16]]


def test_calibrate_handles_a_retheme() -> None:
    """A user's custom terminal colours must be learned, not assumed."""
    custom = [(10, 10, 10), (180, 40, 40), (40, 170, 60), (190, 180, 50),
              (40, 60, 200), (170, 50, 170), (50, 180, 190), (210, 210, 210),
              (100, 100, 100), (255, 80, 80), (80, 255, 80), (255, 255, 90),
              (110, 110, 255), (255, 90, 255), (90, 255, 255), (250, 250, 250)]
    image = render_cells(calibration_cells(100, 28), custom, cell_w=6, cell_h=12)
    geom, palette = cc.calibrate(image)
    assert palette == [list(c) for c in custom]
    assert geom.cols >= 100


def test_calibrate_rejects_an_ambiguous_palette() -> None:
    nearly_identical = list(cc.DEFAULT_XTERM_PALETTE)
    nearly_identical[9] = (205, 0, 1)      # indistinguishable from index 1
    image = render_cells(calibration_cells(80, 26), nearly_identical)
    with pytest.raises(CalibrationInvalid, match="differ by only"):
        cc.calibrate(image)


def test_calibrate_rejects_a_blank_screen() -> None:
    image = render_cells([[0] * 40 for _ in range(26)], PALETTE)
    with pytest.raises(CalibrationInvalid, match="checkerboard"):
        cc.calibrate(image)


@pytest.mark.parametrize("bits", [1, 2, 4])
def test_decode_frame_from_pixels(bits: int) -> None:
    cols, rows = 120, 40
    capacity = ((cols - 1) * (rows - 1) * bits) // 8 - 13
    payload = ("I M%d pdk_lib/nmos w=1u l=150n nf=2 | D=o G=i S=t B=V\n" * 200)[:capacity]
    payload = payload.encode()
    cells = frame_cells(payload, 0xBEEF, 0, 1, cols, rows, bits)
    image = render_cells(cells, PALETTE, cell_w=5, cell_h=9, origin=(2, 2))
    geom = cc.Geometry(2, 2, 5, 9, cols, rows)
    frame = cc.decode_frame(image, geom, PALETTE, bits)
    assert frame.payload == payload
    assert frame.seq == 0xBEEF


def test_decode_survives_antialiasing_at_cell_edges() -> None:
    """Sampling the middle of a cell must ignore bleed from its neighbours."""
    cols, rows = 60, 20
    payload = b"w=12u l=180n nf=8 m=2"
    cells = frame_cells(payload, 1, 0, 1, cols, rows, 4)
    image = render_cells(cells, PALETTE, cell_w=8, cell_h=14, origin=(3, 3))
    pixels = image.load()
    for r in range(rows):           # smear every cell boundary
        for c in range(cols):
            x = 3 + c * 8
            for y in range(3 + r * 14, 3 + (r + 1) * 14):
                if 0 <= x < image.width:
                    pixels[x, y] = (128, 128, 128)
    geom = cc.Geometry(3, 3, 8, 14, cols, rows)
    assert cc.decode_frame(image, geom, PALETTE, 4).payload == payload


def test_decode_detects_a_shifted_window() -> None:
    """If the window moves, the sync row says so instead of returning garbage."""
    cols, rows = 60, 20
    cells = frame_cells(b"payload", 1, 0, 1, cols, rows, 4)
    image = render_cells(cells, PALETTE, cell_w=6, cell_h=12, origin=(2, 2))
    geom = cc.Geometry(2 + 3, 2, 6, 12, cols, rows)   # 3px off
    with pytest.raises(ChannelDecodeError):
        cc.decode_frame(image, geom, PALETTE, 4)


def test_decode_reports_a_cell_outside_the_capture() -> None:
    cells = frame_cells(b"x", 1, 0, 1, 30, 10, 4)
    image = render_cells(cells, PALETTE, cell_w=6, cell_h=12)
    geom = cc.Geometry(1, 1, 6, 12, 300, 10)      # claims far more columns
    with pytest.raises(CalibrationInvalid, match="outside"):
        cc.decode_frame(image, geom, PALETTE, 4)


def test_frame_capacity_is_honest() -> None:
    geom = cc.Geometry(0, 0, 6, 12, 200, 51)
    capacity = cc.frame_capacity(geom, 4)
    payload = b"x" * capacity
    cells = frame_cells(payload, 1, 0, 1, 200, 51, 4)
    image = render_cells(cells, PALETTE, cell_w=6, cell_h=12, origin=(0, 0))
    assert cc.decode_frame(image, geom, PALETTE, 4).payload == payload


# -- signal bars ------------------------------------------------------------
def test_signal_bar_is_found_anywhere() -> None:
    for offset in [(0, 0), (17, 40), (400, 120)]:
        image = signal_image("deadbeef", offset=offset, width=900, height=200)
        assert cc.read_signal_hex(image, "", 8) == "deadbeef"


def test_signal_bar_nonce_selects_the_right_one() -> None:
    """A stale bar from the previous command must not be mistaken for the answer."""
    from PIL import Image as PILImage

    stale = signal_image("aaaa11111111", offset=(20, 20), width=900, height=300)
    fresh = signal_image("bbbb22222222", offset=(20, 150), width=900, height=300)
    combined = PILImage.new("RGB", (900, 300), cc.DEFAULT_XTERM_PALETTE[0])
    combined.paste(stale.crop((0, 0, 900, 120)), (0, 0))
    combined.paste(fresh.crop((0, 120, 900, 300)), (0, 120))
    assert cc.read_signal_hex(combined, "bbbb", 8) == "22222222"
    assert cc.read_signal_hex(combined, "cccc", 8) is None


def test_signal_bar_checksum_rejects_a_misread() -> None:
    image = signal_image("12345678")
    pixels = image.load()
    for y in range(40, 58):                      # corrupt the third data cell
        for x in range(17 + 6 * 9, 17 + 7 * 9):
            pixels[x, y] = cc.DEFAULT_XTERM_PALETTE[11]
    assert cc.read_signal_hex(image, "", 8) is None


def test_no_signal_in_an_empty_image() -> None:
    from PIL import Image as PILImage

    assert cc.find_signal(PILImage.new("RGB", (400, 200), (0, 0, 0)), 9) is None


# -- regression: cell fusion at the ends of a signal bar ---------------------
@pytest.mark.parametrize("first_nibble", list(range(16)))
def test_signal_bar_survives_a_data_cell_fusing_with_the_prefix(first_nibble: int) -> None:
    """The first data cell may be the same colour as the last prefix cell.

    When it is, the two paint as one run and a naive pitch measurement shifts
    the whole reading by a cell.  With sixteen data colours this happens to
    one bar in sixteen, which is exactly often enough to look like a flaky
    link rather than a bug.
    """
    value = f"{first_nibble:x}" + "3c5a9e1"
    image = signal_image(value)
    assert cc.read_signal_hex(image, "", 8) == value


def test_signal_bar_survives_a_coloured_background_to_its_left() -> None:
    """The first prefix cell may fuse with whatever is already on screen."""
    image = signal_image("1234abcd", offset=(60, 40))
    pixels = image.load()
    for y in range(40, 58):                       # paint red right up to the bar
        for x in range(0, 60):
            pixels[x, y] = cc.DEFAULT_XTERM_PALETTE[1]
    assert cc.read_signal_hex(image, "", 8) == "1234abcd"


def test_signal_bar_with_every_nonce_value() -> None:
    """Nonces are random, so none of the 65536 may be able to break a read."""
    import random

    rng = random.Random(99)
    for _ in range(120):
        nonce = f"{rng.randrange(0x10000):04x}"
        payload = f"{rng.randrange(0x100000000):08x}"
        image = signal_image(nonce + payload)
        assert cc.read_signal_hex(image, nonce, 8) == payload, nonce
