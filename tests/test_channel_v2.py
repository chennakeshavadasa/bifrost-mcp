"""Channel v2: 8-bit cells, compression and streaming, without a live desktop.

The live rig (tests/integration) proves these against a real Xvnc and xterm.
Here the same code paths run against frames rendered exactly as ag_px.sh
paints them, so the decisions (prove 8-bit or refuse it, decompress or
refuse, stream or fall back) are tested in every CI job.
"""

from __future__ import annotations

import gzip
import random

import pytest
from conftest import frame_cells, render_cells

from bifrost_mcp import colorchan as cc
from bifrost_mcp.config import Config
from bifrost_mcp.errors import ChannelDecodeError
from bifrost_mcp.guard import Guard
from bifrost_mcp.journal import Journal
from bifrost_mcp.pixel import PixelChannel


def lattice() -> list[tuple[int, int, int]]:
    """The 256 colours ag_px.sh sets for 8-bit cells: 8 x 8 x 4."""
    return [(int((i // 32 % 8) * 255 / 7 + 0.5), int((i // 4 % 8) * 255 / 7 + 0.5),
             (i % 4) * 85) for i in range(256)]


def xterm_default_256() -> list[tuple[int, int, int]]:
    base = [(0, 0, 0), (205, 0, 0), (0, 205, 0), (205, 205, 0), (0, 0, 238), (205, 0, 205),
            (0, 205, 205), (229, 229, 229), (127, 127, 127), (255, 0, 0), (0, 255, 0),
            (255, 255, 0), (92, 92, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255)]
    levels = [0, 95, 135, 175, 215, 255]
    cube = [(levels[r], levels[g], levels[b]) for r in range(6) for g in range(6) for b in range(6)]
    grey = [(8 + 10 * k,) * 3 for k in range(24)]
    return base + cube + grey


def test_eight_bit_symbols_are_whole_bytes() -> None:
    data = bytes(range(256))
    assert cc.bytes_to_symbols(data, 8) == list(range(256))
    assert cc.symbols_to_bytes(list(range(256)), 8) == data


def test_an_eight_bit_frame_decodes_from_pixels() -> None:
    cols, rows = 60, 20
    capacity = cc.frame_capacity(cc.Geometry(0, 0, 1, 1, cols, rows), 8)
    assert capacity == (cols - 1) * (rows - 1) - 13       # twice the 4-bit payload
    payload = random.Random(8).randbytes(capacity)
    pal = lattice()
    image = render_cells(frame_cells(payload, 0x1234, 0, 1, cols, rows, 8), pal,
                         cell_w=5, cell_h=9, origin=(2, 2))
    frame = cc.decode_frame(image, cc.Geometry(2, 2, 5, 9, cols, rows), pal, 8)
    assert frame.payload == payload and frame.seq == 0x1234


def test_the_lattice_is_proven_and_xterms_defaults_are_refused() -> None:
    geom = cc.Geometry(1, 1, 5, 9, 32, 8)
    cells = [[r * 32 + c for c in range(32)] for r in range(8)]
    _, good = cc.palette8(render_cells(cells, lattice(), 5, 9), geom)
    assert good >= 1296 > cc.MIN_SEPARATION_8
    _, bad = cc.palette8(render_cells(cells, xterm_default_256(), 5, 9), geom)
    assert bad < cc.MIN_SEPARATION_8                 # 0 and 16 are both black


def test_a_version_two_frame_is_marked_compressed() -> None:
    raw = cc.build_frame_bytes(b"\x1f\x8b...", 7, version=cc.VERSION_GZIP)
    assert cc.parse_frame_bytes(raw).compressed is True
    assert cc.parse_frame_bytes(cc.build_frame_bytes(b"abc", 7)).compressed is False


# ------------------------------------------------- streaming, with a fake desktop
COLS, ROWS = 60, 20


class FakeDesktop:
    """ag_px.sh and the xterm as the channel sees them: commands in, frames out."""

    def __init__(self, files: dict[str, bytes], drop_first_n: bool = False):
        self.files, self.drop_first_n = files, drop_first_n
        self.commands: list[str] = []
        self.keys: list[str] = []
        self.frames: list[bytes] = []
        self.index = 0
        self.streaming = False
        self.palette = lattice()

    # -- what the channel's terminal and link call
    def send(self, command: str) -> None:
        self.commands.append(command)
        words = command.split()
        mode = words[2]
        path, seq = words[3], int(words[4])
        if mode == "stream":
            bits, z = int(words[7]), words[8]
            self.streaming, self.index = True, 0
        else:
            self.index = int(words[5])
            bits, z = int(words[8]), words[9]
        self.bits = bits
        self.frames = self._frames(self.files[path], seq, bits, z == "1")

    def _frames(self, data: bytes, seq: int, bits: int, z: bool) -> list[bytes]:
        version = cc.VERSION
        if z:
            packed = gzip.compress(data, mtime=0)
            if len(packed) < len(data):
                data, version = packed, cc.VERSION_GZIP
        cap = cc.frame_capacity(cc.Geometry(0, 0, 1, 1, COLS, ROWS), bits)
        chunks = [data[i:i + cap] for i in range(0, len(data), cap)] or [b""]
        return [cc.build_frame_bytes(c, seq, i, len(chunks), version)
                for i, c in enumerate(chunks)]

    def capture(self, region=None):
        frame = cc.parse_frame_bytes(self.frames[self.index])
        version = cc.VERSION_GZIP if frame.compressed else cc.VERSION
        cells = frame_cells(frame.payload, frame.seq, frame.index, frame.total,
                            COLS, ROWS, self.bits, version)
        pal = self.palette if self.bits == 8 else lattice()[:16]
        return render_cells(cells, pal, cell_w=5, cell_h=9, origin=(2, 2))

    def press(self, combo: str) -> None:
        self.keys.append(combo)
        if combo == "n" and self.streaming:
            if self.drop_first_n:
                self.drop_first_n = False
                return
            self.index = min(self.index + 1, len(self.frames) - 1)
        elif combo == "q":
            self.streaming = False

    def restore_focus(self) -> bool:
        return False


class FakeTerminal:
    region_name = "pixel"

    def __init__(self, desktop: FakeDesktop):
        self.desktop = desktop

    def send(self, command: str) -> None:
        self.desktop.send(command)


def channel(desktop: FakeDesktop, tmp_path, **px) -> PixelChannel:
    cfg = Config()
    cfg.path = tmp_path / "c.json"
    cfg.set_region("pixel", 0, 0, 2 + COLS * 5 + 3, 2 + ROWS * 9 + 3)
    p = cfg.pixel_channel
    p.cell_w, p.cell_h, p.origin_x, p.origin_y, p.cols, p.rows = 5, 9, 2, 2, COLS, ROWS
    p.palette = [list(c) for c in lattice()[:16]]
    p.palette8 = [list(c) for c in lattice()]
    p.bits, p.frame_timeout_s, p.retry_s = 8, 0.3, 0.0
    for key, value in px.items():
        setattr(p, key, value)
    ch = PixelChannel(desktop, cfg, Guard(cfg), Journal(tmp_path / "j.jsonl"))
    ch.terminal = FakeTerminal(desktop)
    ch.script = "/r/ag_px.sh"
    return ch


def test_a_streamed_read_types_one_command_and_a_key_per_frame(tmp_path) -> None:
    data = random.Random(1).randbytes(4000)   # incompressible
    desktop = FakeDesktop({"/r/f.dat": data})
    result = channel(desktop, tmp_path).read_file("/r/f.dat")
    assert result.data == data and result.compressed is False
    assert len(desktop.commands) == 1 and " stream " in desktop.commands[0]
    assert desktop.keys.count("n") == result.frames - 1
    assert desktop.keys[-2:] == ["q", "ctrl-u"]            # the stream always ends cleanly


def test_text_crosses_gzipped_and_comes_back_exact(tmp_path) -> None:
    text = "".join(f"I M{i} pdk_lib/nmos w=2u l=1u | D=d{i % 9} G=g S=s B=VSS\n"
                   for i in range(400)).encode()
    desktop = FakeDesktop({"/r/n.txt": text})
    result = channel(desktop, tmp_path).read_file("/r/n.txt")
    assert result.data == text and result.compressed is True
    assert result.wire_bytes < len(text) / 3


def test_a_lost_keystroke_falls_back_to_a_command_per_frame(tmp_path) -> None:
    data = random.Random(2).randbytes(4000)
    desktop = FakeDesktop({"/r/f.dat": data}, drop_first_n=True)
    result = channel(desktop, tmp_path).read_file("/r/f.dat")
    assert result.data == data
    assert len(desktop.commands) > 1 and " frame " in desktop.commands[1]
    assert "q" in desktop.keys


def test_compression_and_streaming_can_be_turned_off(tmp_path) -> None:
    text = b"same line\n" * 500
    desktop = FakeDesktop({"/r/t.txt": text})
    result = channel(desktop, tmp_path, stream=False, compress=False).read_file("/r/t.txt")
    assert result.data == text and result.compressed is False
    assert all(" frame " in c and c.endswith(" 0") for c in desktop.commands)
    assert desktop.keys == []


def test_frames_that_mix_gzipped_and_plain_are_refused(tmp_path) -> None:
    text = "".join(f"line {i} of a log\n" for i in range(600)).encode()
    desktop = FakeDesktop({"/r/log.txt": text})
    real = desktop._frames

    def mixed(data, seq, bits, z):
        # The gzipped frames, with every one after the first labelled plain.
        out = []
        for i, raw in enumerate(real(data, seq, bits, z)):
            f = cc.parse_frame_bytes(raw)
            out.append(raw if i == 0 else
                       cc.build_frame_bytes(f.payload, f.seq, f.index, f.total, cc.VERSION))
        return out
    desktop._frames = mixed
    ch = channel(desktop, tmp_path)
    cap = cc.frame_capacity(cc.Geometry(0, 0, 1, 1, COLS, ROWS), 8)
    assert len(gzip.compress(text, mtime=0)) > cap       # more than one frame, or no mix
    with pytest.raises(ChannelDecodeError, match="gzipped and some were not"):
        ch.read_file("/r/log.txt")


# ------------------------------------------------ the depth, chosen by measurement
def test_eight_bits_is_chosen_only_when_it_moves_data_clearly_faster() -> None:
    cap4, cap8 = 4960, 9937
    bits, why = cc.choose_bits(0.28, 0.40, cap4, cap8)       # 8 bits 1.4 times as fast
    assert bits == 8 and "so 8 bits" in why
    bits, why = cc.choose_bits(0.29, 0.52, cap4, cap8)       # about a tie: 4 bits
    assert bits == 4 and "so 4 bits" in why
    assert cc.choose_bits(None, 0.4, cap4, cap8)[0] == 4     # could not time: 4 bits
    assert cc.choose_bits(0.3, None, cap4, cap8)[0] == 4


def test_full_frames_are_timed_by_streaming_the_probe_file(tmp_path) -> None:
    data = random.Random(9).randbytes(60000)
    desktop = FakeDesktop({PixelChannel.PROBE_FILE: data})
    ch = channel(desktop, tmp_path)
    geom = ch._geometry()
    seconds = ch._frame_seconds(geom, 8)
    assert seconds is not None and seconds >= 0
    (command,) = desktop.commands
    assert f" stream {PixelChannel.PROBE_FILE} " in command and command.endswith(" 8 0")
    assert desktop.keys.count("n") == 3 and desktop.keys[-2:] == ["q", "ctrl-u"]


def test_a_probe_file_too_short_to_fill_two_frames_gives_no_time(tmp_path) -> None:
    desktop = FakeDesktop({PixelChannel.PROBE_FILE: b"#!/bin/sh\n"})
    ch = channel(desktop, tmp_path)
    assert ch._frame_seconds(ch._geometry(), 8) is None
    assert desktop.keys[-2:] == ["q", "ctrl-u"]


def test_the_measured_depth_is_kept_and_its_reason_recorded(tmp_path, monkeypatch) -> None:
    ch = channel(FakeDesktop({}), tmp_path, bits=4)
    times = {4: 0.28, 8: 0.40}
    monkeypatch.setattr(ch, "_frame_seconds", lambda geom, bits: times[bits])
    out = ch._choose_depth(ch._geometry())
    assert ch.cfg.pixel_channel.bits == 8 and out["frame_seconds"] == {"4": 0.28, "8": 0.4}
    times[8] = 0.55
    out = ch._choose_depth(ch._geometry())
    assert ch.cfg.pixel_channel.bits == 4 and "so 4 bits" in out["why"]


def test_the_render_alias_is_used_once_defined(tmp_path) -> None:
    # It never was: a stray line at the end of _define_alias set the spec back
    # to None, so every read typed the full command.
    ch = channel(FakeDesktop({}), tmp_path)
    sent: list[str] = []
    ch.terminal = type("Recorder", (), {"region_name": "pixel", "send": lambda self, c: sent.append(c)})()
    ch._define_alias(COLS, ROWS, 8)
    assert sent and sent[0].startswith("agpx() {")
    assert ch._alias_spec == (COLS, ROWS, 8, 1)
    geom = ch._geometry()
    assert ch._paint_cmd("/r/f.dat", 7, 0, geom, 8, None, 0.0, stream=True) == "agpxs /r/f.dat 7"
    assert ch._paint_cmd("/r/f.dat", 7, 2, geom, 8, None, 0.0) == "agpx /r/f.dat 7 2"
    # A read at another depth (the automatic fallback) types the full command.
    assert ch._paint_cmd("/r/f.dat", 7, 0, geom, 4, None, 0.0, stream=True).startswith("sh ")


# ------------------------------------------- ag_px.sh: the palette, once per read
def _run_paint(tmp_path, args: list[str], keys: bytes = b"") -> bytes:
    import subprocess
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / "skill" / "ag_px.sh"
    out = subprocess.run(["sh", str(script), *args], input=keys, capture_output=True,
                         timeout=60, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
                                          "TMPDIR": str(tmp_path)})
    return out.stdout


def test_an_eight_bit_read_sets_the_palette_once_and_leaves_it(tmp_path) -> None:
    f = tmp_path / "data.bin"
    f.write_bytes(random.Random(4).randbytes(25000))           # three frames at 8 bits
    out = _run_paint(tmp_path, ["stream", str(f), "77", "60", "40", "8", "0"], b"nnq")
    assert out.count(b"\x1b]4;") == 256                          # the lattice, once
    assert b"\x1b]104\x07" not in out                            # and left in place


def test_a_four_bit_read_puts_the_default_colours_back_first(tmp_path) -> None:
    f = tmp_path / "data.bin"
    f.write_bytes(b"x" * 3000)
    out = _run_paint(tmp_path, ["stream", str(f), "77", "60", "40", "4", "0"], b"q")
    assert out.startswith(b"\x1b]104\x07") and b"\x1b]4;" not in out
