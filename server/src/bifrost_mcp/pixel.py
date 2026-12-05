"""The exact read-back channel, driven end to end.

Setup learns the cell pitch and the real palette of the window that will carry
data.  Reading asks the remote side to paint a file as coloured cells, frame by
frame, and reassembles the bytes with a checksum on every frame.

The remote side does the waiting.  A command like "wait until this token shows
up in the file, then paint it" costs one round trip instead of a screenshot
every few hundred milliseconds, which matters a great deal when the round trip
crosses a corporate VPN.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass

from PIL import Image

from . import colorchan as cc
from . import remote as R
from .config import Config, Region
from .errors import (
    CalibrationInvalid,
    CalibrationMissing,
    ChannelDecodeError,
    SkillTimeout,
    VVError,
)
from .guard import Guard
from .journal import Journal
from .terminal import Terminal
from .vnc import VncLink

log = logging.getLogger(__name__)


@dataclass
class ReadResult:
    data: bytes
    frames: int
    bits: int
    retries: int
    seconds: float

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


class PixelChannel:
    """Byte-exact reads from a terminal window, via coloured cells."""

    def __init__(
        self,
        link: VncLink,
        cfg: Config,
        guard: Guard,
        journal: Journal,
        *,
        point_name: str = "pixel",
        region_name: str = "pixel",
    ) -> None:
        self.link = link
        self.cfg = cfg
        self.guard = guard
        self.journal = journal
        self.terminal = Terminal(
            link, cfg, guard, journal, point_name=point_name, region_name=region_name
        )
        self.script = f"{cfg.remote.home}/ag_px.sh"
        #: Set once calibration has fixed the grid, so a render command is
        #: "agpx FILE SEQ IDX" instead of sixty characters of paths and
        #: geometry. Typing is the slowest part of a read, so this matters
        #: more than it looks.
        self.alias_ready = False
        #: (cols, rows, bits) the alias was defined with. A read at a
        #: different symbol size -- the automatic fallback does exactly that
        #: -- must not use it, or the remote side paints one format while
        #: this side decodes another.
        self._alias_spec: tuple[int, int, int] | None = None

    # -- state ------------------------------------------------------------
    @property
    def ready(self) -> bool:
        px = self.cfg.pixel_channel
        return bool(
            px.enabled and px.palette and px.cell_w and px.cell_h
            and px.cols and px.rows
        )

    def _geometry(self) -> cc.Geometry:
        px = self.cfg.pixel_channel
        if not self.ready:
            raise CalibrationMissing(
                "the pixel channel is not calibrated; run calibrate_pixel_channel "
                "after the AGENT_PX window is open and fully visible"
            )
        return cc.Geometry(
            origin_x=float(px.origin_x or 0.0),
            origin_y=float(px.origin_y or 0.0),
            cell_w=float(px.cell_w or 1.0),
            cell_h=float(px.cell_h or 1.0),
            cols=int(px.cols or 1),
            rows=int(px.rows or 1),
        )

    def region(self) -> Region:
        return self.cfg.region(self.terminal.region_name)

    # -- calibration ------------------------------------------------------
    def calibrate(self, *, bits: int | None = None) -> dict:
        """Learn pitch, origin and palette from a calibration frame.

        The terminal's own ``stty size`` decides how many cells there are --
        never the size of the calibrated region, which may well include a
        window border.  The bottom line is reserved for the shell prompt, so
        one row fewer than the terminal reports is usable.
        """
        px = self.cfg.pixel_channel
        if bits is not None:
            px.bits = int(bits)
        cc._check_bits(px.bits)

        state = self.terminal.prepare()
        for tool in ("od", "awk", "cksum"):
            if not state.capabilities.get(tool, True):
                raise VVError(
                    f"the remote host has no {tool}; the pixel channel cannot be "
                    "used. Set pixel_channel.enabled=false and rely on OCR, "
                    "accepting that reads are no longer exact."
                )

        cols, rows = self.terminal.terminal_size()
        if cols < 40 or rows < 26:
            raise CalibrationInvalid(
                f"the pixel window reports {cols}x{rows} cells; at least 40x26 is "
                "needed (the calibration frame alone uses 24 rows). Make the "
                "window bigger or the font smaller."
            )
        data_rows = rows - 1  # bottom line belongs to the shell prompt

        self.terminal.send(f"sh {R.sh_path(self.script)} cal {cols} {data_rows}")
        time.sleep(1.0)
        image = self.link.capture_stable(self.region(), attempts=8, interval=0.3)
        geom, palette = cc.calibrate(image)
        geom.cols, geom.rows = cols, data_rows

        # The learned grid has to fit inside the region we will capture.
        need_w = geom.origin_x + geom.cols * geom.cell_w
        need_h = geom.origin_y + geom.rows * geom.cell_h
        region = self.region()
        if need_w > region.w + geom.cell_w or need_h > region.h + geom.cell_h:
            raise CalibrationInvalid(
                f"the {cols}x{data_rows} cell grid needs {need_w:.0f}x{need_h:.0f} "
                f"pixels but the calibrated region is only {region.w}x{region.h}. "
                "Re-run set_region over the whole pixel window."
            )

        px.cell_w, px.cell_h = geom.cell_w, geom.cell_h
        px.origin_x, px.origin_y = geom.origin_x, geom.origin_y
        px.cols, px.rows = geom.cols, geom.rows
        px.palette = [list(c) for c in palette]
        self.cfg.save()
        self._define_alias(geom.cols, geom.rows, px.bits)

        result = {
            "cols": cols,
            "rows_used": data_rows,
            "cell": [round(geom.cell_w, 2), round(geom.cell_h, 2)],
            "origin": [round(geom.origin_x, 1), round(geom.origin_y, 1)],
            "bits": px.bits,
            "bytes_per_frame": cc.frame_capacity(geom, px.bits),
            "palette_sample": px.palette[:4],
        }
        self.journal.record("pixel_calibrated", **result)
        return result

    def _define_alias(self, cols: int, rows: int, bits: int) -> None:
        """Bake the geometry into a one-word shell function.

        A render command is typed one character at a time, so its length is
        most of the cost of reading a frame. With the grid fixed at
        calibration there is no reason to retype it every time.
        """
        try:
            self.terminal.send(
                f"agpx() {{ sh {R.sh_path(self.script)} frame \"$1\" \"$2\" "
                f"\"$3\" {cols} {rows} {bits}; }}"
            )
            time.sleep(0.2)
            self.alias_ready = True
            self._alias_spec = (int(cols), int(rows), int(bits))
        except VVError:
            log.warning("could not define the render alias; using full commands")
            self.alias_ready = False
            self._alias_spec = None
        #: (cols, rows, bits) the alias was defined with. A read at a
        #: different symbol size -- the automatic fallback does exactly that
        #: -- must not use it, or the remote side paints one format while
        #: this side decodes another.
        self._alias_spec: tuple[int, int, int] | None = None

    # -- reading ----------------------------------------------------------
    def read_file(
        self,
        path: str,
        *,
        wait_for: str | None = None,
        wait_timeout_s: float = 120.0,
        max_frames: int = 64,
    ) -> ReadResult:
        """Read a remote file byte-exactly.

        ``wait_for`` makes the *remote* side block until that substring appears
        in the file before painting, which turns "poll the screen until the
        answer shows up" into a single round trip.
        """
        self.guard.pdk.vet_read(path, what="read_file", tool="pixel channel")
        geom = self._geometry()
        bits = int(self.cfg.pixel_channel.bits)
        started = time.monotonic()
        seq = secrets.randbelow(0xFFFF) or 1
        chunks: dict[int, bytes] = {}
        retries = 0
        index = 0
        total = 1

        while index < total and index < max_frames:
            self.guard.check_stop()
            attempt = 0
            while True:
                attempt += 1
                self.terminal.send(
                    self._paint_cmd(path, seq, index, geom, bits, wait_for, wait_timeout_s)
                )
                try:
                    frame = self._await_frame(
                        geom, bits, seq, index,
                        timeout_s=self.cfg.pixel_channel.frame_timeout_s
                        + (wait_timeout_s if wait_for else 0.0),
                    )
                    break
                except (ChannelDecodeError, SkillTimeout) as exc:
                    retries += 1
                    log.warning("frame %d attempt %d failed: %s", index, attempt, exc)
                    if attempt >= self.cfg.pixel_channel.read_retries:
                        lower = {4: 2, 2: 1}.get(bits)
                        if lower is None:
                            raise ChannelDecodeError(
                                f"frame {index} of {path} could not be decoded after "
                                f"{attempt} attempts at {bits} bits per cell: {exc}"
                            ) from exc
                        log.warning("dropping from %d to %d bits per cell", bits, lower)
                        bits = lower
                        attempt = 0
            chunks[index] = frame.payload
            total = max(1, frame.total)
            index += 1

        data = b"".join(chunks[i] for i in sorted(chunks))
        return ReadResult(
            data=data,
            frames=len(chunks),
            bits=bits,
            retries=retries,
            seconds=round(time.monotonic() - started, 1),
        )

    def _paint_cmd(
        self,
        path: str,
        seq: int,
        index: int,
        geom: cc.Geometry,
        bits: int,
        wait_for: str | None,
        wait_timeout_s: float,
    ) -> str:
        target = R.sh_path(path)
        if self.alias_ready and self._alias_spec == (geom.cols, geom.rows, bits):
            paint = f"agpx {target} {seq} {index}"
        else:
            paint = (f"sh {R.sh_path(self.script)} frame {target} {seq} "
                     f"{index} {geom.cols} {geom.rows} {bits}")
        if not wait_for:
            return paint
        # Bounded wait on the remote side.  If the token never arrives we still
        # paint, and the header's token tells the reader it is looking at a
        # stale answer rather than leaving it to guess from a blank screen.
        ticks = max(1, int(wait_timeout_s / 0.2))
        pattern = R.sh_quote(wait_for)
        return (
            f"i=0; while [ $i -lt {ticks} ]; do "
            f"grep -q {pattern} {target} 2>/dev/null && break; "
            f"sleep 0.2; i=$((i+1)); done; {paint}"
        )

    def _await_frame(
        self,
        geom: cc.Geometry,
        bits: int,
        seq: int,
        index: int,
        *,
        timeout_s: float,
    ) -> cc.Frame:
        region = self.region()
        palette = self.cfg.pixel_channel.palette
        deadline = time.monotonic() + timeout_s
        last: Exception | None = None
        while time.monotonic() < deadline:
            self.guard.check_stop()
            try:
                # One capture, then try to decode it. Waiting for two
                # identical frames was belt and braces on top of a CRC that
                # already proves the frame is whole: a torn capture simply
                # fails its checksum and the next attempt is 50 ms away, not
                # 450. This is most of the read time.
                image = self.link.capture(region)
                frame = cc.decode_frame(image, geom, palette, bits)
            except (ChannelDecodeError, CalibrationInvalid) as exc:
                last = exc
                time.sleep(self.cfg.pixel_channel.retry_s)
                continue
            if frame.seq != seq or frame.index != index:
                # A frame from an earlier call is still on screen.
                last = ChannelDecodeError(
                    f"saw frame seq={frame.seq:#x} idx={frame.index}, "
                    f"waiting for seq={seq:#x} idx={index}"
                )
                time.sleep(self.cfg.pixel_channel.retry_s)
                continue
            return frame
        raise SkillTimeout(
            f"no frame seq={seq:#x} idx={index} within {timeout_s:.0f}s"
            + (f" (last problem: {last})" if last else "")
        )

    def screenshot(self) -> Image.Image:
        return self.link.capture(self.region())
