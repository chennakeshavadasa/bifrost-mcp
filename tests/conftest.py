"""Shared fixtures, including a pure-Python renderer for the pixel channel.

Rendering frames here rather than on a real terminal means the decoder can be
exercised in CI with no X server at all, and it means a decoding bug can be
told apart from a rendering bug.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from PIL import Image

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "server" / "src"))

from bifrost_mcp import colorchan as cc  # noqa: E402


@pytest.fixture(scope="session")
def repo() -> Path:
    return REPO


@pytest.fixture(scope="session")
def agent_il(repo: Path) -> str:
    return (repo / "skill" / "agent.il").read_text()


@pytest.fixture(scope="session")
def ag_px_sh(repo: Path) -> str:
    return (repo / "skill" / "ag_px.sh").read_text()


def render_cells(
    cells: list[list[int]],
    palette: list[tuple[int, int, int]],
    cell_w: int = 6,
    cell_h: int = 12,
    origin: tuple[int, int] = (1, 1),
    pad: tuple[int, int] = (3, 3),
) -> Image.Image:
    """Paint a grid of palette indices, the way a terminal would."""
    rows, cols = len(cells), len(cells[0])
    width = origin[0] + cols * cell_w + pad[0]
    height = origin[1] + rows * cell_h + pad[1]
    image = Image.new("RGB", (width, height), palette[0])
    pixels = image.load()
    for r in range(rows):
        for c in range(cols):
            colour = palette[cells[r][c]]
            for y in range(origin[1] + r * cell_h, origin[1] + (r + 1) * cell_h):
                for x in range(origin[0] + c * cell_w, origin[0] + (c + 1) * cell_w):
                    if 0 <= x < width and 0 <= y < height:
                        pixels[x, y] = colour
    return image


def calibration_cells(cols: int, rows: int) -> list[list[int]]:
    """Exactly what ag_px.sh's 'cal' mode paints."""
    out = []
    for r in range(rows):
        row = []
        for c in range(cols):
            if r < 8:
                row.append(2 if (r + c) % 2 else 1)
            elif r < 24:
                row.append(r - 8)
            else:
                row.append(0)
        out.append(row)
    return out


def frame_cells(payload: bytes, seq: int, index: int, total: int,
                cols: int, rows: int, bits: int, version: int = cc.VERSION) -> list[list[int]]:
    """Exactly what ag_px.sh's 'frame' mode paints."""
    indices = cc.SYMBOL_INDICES[bits]
    n = len(indices)
    frame = cc.build_frame_bytes(payload, seq, index, total, version)
    symbols = cc.bytes_to_symbols(frame, bits)
    out, k = [], 0
    for r in range(rows):
        row = []
        for c in range(cols):
            if r == 0:
                sym = c % n
            elif c == 0:
                sym = r % 2
            else:
                sym = symbols[k] if k < len(symbols) else 0
                k += 1
            row.append(indices[sym])
        out.append(row)
    return out


def signal_image(hex_value: str, palette=None, cell_w: int = 9, cell_h: int = 18,
                 offset: tuple[int, int] = (17, 40), width: int = 900,
                 height: int = 160) -> Image.Image:
    """Paint a signal bar on an otherwise empty screen."""
    pal = list(palette or cc.DEFAULT_XTERM_PALETTE)
    values = [int(ch, 16) for ch in hex_value]
    cells = list(cc.SIGNAL_PREFIX) + values + [cc.signal_checksum(values)] \
        + list(cc.SIGNAL_SUFFIX)
    image = Image.new("RGB", (width, height), pal[0])
    pixels = image.load()
    for i, idx in enumerate(cells):
        colour = pal[idx]
        for y in range(offset[1], min(height, offset[1] + cell_h)):
            for x in range(offset[0] + i * cell_w,
                           min(width, offset[0] + (i + 1) * cell_w)):
                pixels[x, y] = colour
    return image


def have_rig() -> bool:
    return os.environ.get("BIFROST_RIG", "") == "1"


requires_rig = pytest.mark.skipif(
    not have_rig(), reason="set BIFROST_RIG=1 and start the Xvnc rig (see tests/integration)"
)
