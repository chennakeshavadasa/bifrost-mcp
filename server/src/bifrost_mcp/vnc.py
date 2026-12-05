"""RFB transport: the only channel in and out of the EDA box.

Design notes that matter for reliability
----------------------------------------

*Shared session.*  ``VNCDoToolFactory.shared`` is True, so attaching does not
kick the designer's own TigerVNC viewer off.  They watch everything live, which
is the single most useful safety feature in the whole system.

*No composited cursor.*  By requesting the Cursor pseudo-encoding (``nocursor``)
the server stops painting the mouse pointer into the framebuffer.  Without that,
a pointer resting over the output window silently corrupts the pixels
underneath it -- fatal for the exact pixel channel and merely annoying for OCR.

*Bounded refreshes.*  ``captureRegion`` in vncdotool still asks for a full
framebuffer update, which is megabytes per screenshot over a VPN.  The protocol
supports a rectangle in the update request, so :class:`RegionClient` adds a
refresh that transfers only the region we are about to read.

*Returning ``self``.*  ``ThreadedVNCClientProxy`` chains every call onto the
factory's connection Deferred and keeps the last result as the protocol object
for the next call.  Any protocol method we add therefore has to fire with the
client itself; data comes back by reading ``proxy.protocol`` attributes after a
synchronous refresh, which is safe because RFB only sends updates we asked for.
"""

from __future__ import annotations

import io
import logging
import threading
import time
from typing import Callable, Iterable, TypeVar

from PIL import Image
from twisted.internet.defer import Deferred

from vncdotool import api
from vncdotool.client import VNCDoToolClient, VNCDoToolFactory

from . import keymap
from .config import Config, Region, env_password
from .errors import CalibrationInvalid, ConnectionLost, NotConnected, VVError
from .guard import Guard

log = logging.getLogger(__name__)

T = TypeVar("T")


class RegionClient(VNCDoToolClient):
    """VNCDoToolClient with a rectangle-limited refresh, and cut-text capture.

    The RFB protocol carries a server-to-client clipboard message. Many sites
    disable *paste into* a locked desktop while leaving copy *out* of it
    alone, because copying out looks harmless to whoever wrote the policy.
    Where that is true it is a byte-exact text channel for nothing, so it is
    worth capturing rather than assuming it is off.

    vncdotool routes an incoming ServerCutText to copy_text, so that is the
    hook. Text is kept on the instance; whether anything arrives at all is
    what the clipboard probe measures.
    """

    #: Most recent server cut text, and a counter so a reader can tell a
    #: fresh message from the same text arriving twice.
    cut_text: str = ""
    cut_text_seq: int = 0

    def copy_text(self, text: str) -> None:
        self.cut_text = text
        self.cut_text_seq = getattr(self, "cut_text_seq", 0) + 1
        try:
            super().copy_text(text)
        except Exception:  # noqa: BLE001 -- capture must not break the client
            log.debug("copy_text passthrough failed", exc_info=True)

    def refreshRegion(
        self, x: int = 0, y: int = 0, width: int | None = None, height: int | None = None
    ) -> Deferred:
        d = self.deferred = Deferred()
        self.framebufferUpdateRequest(
            x=x, y=y, width=width, height=height, incremental=False
        )
        return d


class RegionFactory(VNCDoToolFactory):
    protocol = RegionClient
    #: Ask for the cursor as a pseudo-encoding so it is never drawn into the
    #: framebuffer we decode.
    nocursor = True
    shared = True


class VncLink:
    """Thread-safe, self-healing handle on one VNC session."""

    def __init__(self, cfg: Config, guard: Guard) -> None:
        self.cfg = cfg
        self.guard = guard
        self._lock = threading.RLock()
        self._client = None  # type: ignore[var-annotated]
        self._connected_at: float | None = None
        self._size: tuple[int, int] | None = None
        self._last_error: str = ""
        #: Where we last clicked.  On focus-follows-mouse desktops (mwm, CDE
        #: and most stock EDA setups) this doubles as the only safe place to
        #: leave the pointer: it is inside the window we type into, and that
        #: window is never the window we read pixels from.
        self._last_focus: tuple[int, int] | None = None
        #: Where the pointer actually is, which diverges from _last_focus
        #: whenever a capture parks it out of the way.
        self._pointer: tuple[int, int] | None = None

    # -- lifecycle --------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._client is not None

    def describe(self) -> dict:
        return {
            "connected": self.connected,
            "server": f"{self.cfg.connection.host}::{self.cfg.connection.port}",
            "screen": list(self._size) if self._size else None,
            "connected_for_s": (
                round(time.monotonic() - self._connected_at, 1) if self._connected_at else None
            ),
            "last_error": self._last_error or None,
        }

    def connect(self, host: str | None = None, port: int | None = None,
                password: str | None = None) -> dict:
        with self._lock:
            self.close(quiet=True)
            conn = self.cfg.connection
            if host:
                conn.host = host
            if port:
                conn.port = int(port)
            secret = password or env_password()
            server = f"{conn.host}::{conn.port}"
            log.info("connecting to %s", server)
            try:
                client = api.connect(
                    server,
                    password=secret,
                    factory_class=RegionFactory,
                    timeout=conn.timeout_s,
                )
                client.timeout = conn.timeout_s
                # One full refresh so protocol.screen exists and we learn the size.
                client.refreshScreen()
            except Exception as exc:  # noqa: BLE001 - surfaced verbatim to the agent
                self._last_error = f"{type(exc).__name__}: {exc}"
                raise ConnectionLost(
                    f"could not connect to {server}: {self._last_error}"
                ) from exc
            self._client = client
            self._connected_at = time.monotonic()
            screen = getattr(client.protocol, "screen", None)
            self._size = screen.size if screen is not None else None
            self._last_error = ""
            self.park()
            return self.describe()

    def reconnect(self) -> dict:
        conn = self.cfg.connection
        delay = conn.backoff_s
        last: Exception | None = None
        for attempt in range(1, conn.retries + 1):
            try:
                return self.connect()
            except Exception as exc:  # noqa: BLE001
                last = exc
                log.warning("reconnect attempt %d/%d failed: %s", attempt, conn.retries, exc)
                if attempt < conn.retries:
                    time.sleep(delay)
                    delay = min(delay * 2, conn.backoff_max_s)
        raise ConnectionLost(
            f"reconnect gave up after {conn.retries} attempts: {last}"
        ) from last

    def close(self, quiet: bool = False) -> None:
        with self._lock:
            client, self._client = self._client, None
            self._connected_at = None
            if client is None:
                return
            try:
                client.disconnect()
            except Exception:  # noqa: BLE001
                if not quiet:
                    log.warning("error while disconnecting", exc_info=True)

    def shutdown(self) -> None:
        self.close(quiet=True)
        try:
            api.shutdown()
        except Exception:  # noqa: BLE001
            pass

    # -- clipboard --------------------------------------------------------
    def clipboard_state(self) -> tuple[int, str]:
        """The sequence number and text of the last server cut text.

        The sequence number is what makes this usable: the same text copied
        twice is two messages, and without a counter the second is
        indistinguishable from nothing having arrived.
        """
        client = self._client
        if client is None:
            return 0, ""
        return getattr(client, "cut_text_seq", 0), getattr(client, "cut_text", "")

    def await_clipboard(self, since: int, timeout_s: float = 6.0) -> str | None:
        """Wait for cut text newer than *since*, or give up and say so.

        Returns None rather than raising: a server with cut text disabled is
        the ordinary case, not an error, and the caller falls back.
        """
        deadline = time.monotonic() + max(0.1, timeout_s)
        while time.monotonic() < deadline:
            seq, text = self.clipboard_state()
            if seq > since:
                return text
            time.sleep(0.05)
        return None

    # -- plumbing ---------------------------------------------------------
    def _require(self):
        if self._client is None:
            raise NotConnected("no VNC session; call vnc_connect first")
        return self._client

    def _call(self, fn: Callable[[], T], *, retry: bool = True) -> T:
        """Run *fn* against the live client, reconnecting once on a transport error."""
        with self._lock:
            self._require()
            try:
                return fn()
            except VVError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{type(exc).__name__}: {exc}"
                log.warning("VNC call failed (%s)%s", self._last_error,
                            "; reconnecting" if retry else "")
                if not retry:
                    raise ConnectionLost(self._last_error) from exc
                self.reconnect()
                return fn()

    # -- pointer ----------------------------------------------------------
    def park(self, avoid: Region | None = None) -> None:
        """Move the pointer somewhere it cannot corrupt a read.

        Two hazards pull in opposite directions:

        * a pointer composited into the framebuffer sits on top of the text we
          are trying to read, and
        * on a focus-follows-mouse desktop -- mwm, CDE, and most stock EDA
          window managers -- moving the pointer off the input window silently
          redirects every subsequent keystroke to the root window.

        The resolution is to park on the last point we clicked.  That is inside
        the window we type into, which is by construction not the window we read
        from.  Only if that point falls inside the region being captured (or we
        have never clicked) do we fall back to the configured park spot.
        """
        try:
            with self._lock:
                client = self._client
                if client is None:
                    return
                target = self._last_focus
                if target is not None and avoid is not None and avoid.contains(*target):
                    target = None
                if target is None:
                    spot = self.cfg.connection.park
                    if spot is not None:
                        target = spot.as_tuple()
                    else:
                        w, h = self.screen_size() or (1024, 768)
                        target = (w - 1, h - 1)
                client.mouseMove(int(target[0]), int(target[1]))
                self._pointer = (int(target[0]), int(target[1]))
        except Exception:  # noqa: BLE001
            log.debug("could not park the pointer", exc_info=True)

    def screen_size(self) -> tuple[int, int] | None:
        client = self._client
        if client is None:
            return self._size
        screen = getattr(client.protocol, "screen", None)
        if screen is not None:
            self._size = screen.size
        return self._size

    # -- capture ----------------------------------------------------------
    def capture(
        self,
        region: Region | None = None,
        *,
        park: bool = True,
        allow_clip: bool = False,
    ) -> Image.Image:
        """Return a fresh copy of the framebuffer (or a region of it)."""
        if park:
            self.park(avoid=region)

        def go() -> Image.Image:
            client = self._require()
            if region is not None:
                client.refreshRegion(region.x, region.y, region.w, region.h)
            else:
                client.refreshScreen()
            screen = getattr(client.protocol, "screen", None)
            if screen is None:
                raise ConnectionLost("framebuffer is empty after a refresh")
            if region is None:
                return screen.copy()
            box = region.as_box()
            sw, sh = screen.size
            if not allow_clip and (box[0] < 0 or box[1] < 0 or box[2] > sw or box[3] > sh):
                # Silently clipping here is how you get an unexplained timeout
                # half an hour later: a window that hangs off the bottom of the
                # screen keeps printing, but every new line lands outside the
                # framebuffer and simply cannot be read.  Say so instead.
                raise CalibrationInvalid(
                    f"region x={region.x} y={region.y} w={region.w} h={region.h} "
                    f"extends past the {sw}x{sh} screen. Anything drawn in the "
                    "off-screen part is unreadable, and a terminal always prints "
                    "at its bottom line once the window fills up. Move or shrink "
                    "the window, then re-run set_region."
                )
            box = (
                max(0, min(box[0], sw)), max(0, min(box[1], sh)),
                max(0, min(box[2], sw)), max(0, min(box[3], sh)),
            )
            if box[2] <= box[0] or box[3] <= box[1]:
                raise VVError(f"region {region} lies outside the {sw}x{sh} screen")
            return screen.crop(box).copy()

        return self._call(go)

    def capture_stable(
        self,
        region: Region | None = None,
        *,
        attempts: int = 6,
        interval: float = 0.25,
        allow_clip: bool = False,
    ) -> Image.Image:
        """Capture repeatedly until two consecutive frames are identical.

        A terminal mid-repaint produces a torn frame.  Decoding one is harmless
        (the CRC catches it) but waiting for stability avoids the retry.
        """
        previous: Image.Image | None = None
        previous_bytes: bytes | None = None
        for _ in range(max(1, attempts)):
            self.guard.check_stop()
            current = self.capture(region, allow_clip=allow_clip)
            current_bytes = current.tobytes()
            if previous_bytes is not None and current_bytes == previous_bytes:
                return current
            previous, previous_bytes = current, current_bytes
            time.sleep(interval)
        assert previous is not None
        return previous

    @staticmethod
    def png_bytes(image: Image.Image, max_width: int | None = None) -> bytes:
        img = image
        if max_width and img.width > max_width:
            ratio = max_width / img.width
            img = img.resize(
                (max_width, max(1, int(img.height * ratio))), Image.LANCZOS
            )
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    # -- input ------------------------------------------------------------
    def release_modifiers(self) -> None:
        """Force every modifier up.

        If a typing run is interrupted between keyDown and keyUp the remote X
        server keeps the modifier latched, and every later keystroke arrives
        shifted or control-ed.  This is the panic button for that state.
        """
        client = self._client
        if client is None:
            return
        for mod in keymap.MODIFIERS:
            try:
                client.keyUp(mod)
            except Exception:  # noqa: BLE001
                log.debug("could not release %s", mod, exc_info=True)

    def click(self, x: int, y: int, button: int = 1, double: bool = False) -> None:
        self.guard.charge()

        def go() -> None:
            client = self._require()
            client.mouseMove(int(x), int(y))
            time.sleep(0.03)
            client.mousePress(int(button))
            if double:
                time.sleep(0.08)
                client.mousePress(int(button))

        self._call(go)
        self._last_focus = self._pointer = (int(x), int(y))

    def move(self, x: int, y: int) -> None:
        self._call(lambda: self._require().mouseMove(int(x), int(y)))
        self._last_focus = self._pointer = (int(x), int(y))

    def press(self, combo: str) -> None:
        combo = keymap.normalise_chord(combo)
        self.guard.charge()
        self._call(lambda: self._require().keyPress(combo))

    def restore_focus(self) -> bool:
        """Put the pointer back where it was before the last park.

        Captures move the pointer off the window being read.  On a
        focus-follows-mouse desktop that silently redirects every later
        keystroke to the root window -- the failure looks exactly like "the
        remote app ignored me", which is the worst kind of bug to chase.  So
        before any typing we quietly put the pointer back.
        """
        if not self.cfg.connection.restore_focus_before_typing:
            return False
        target = self._last_focus
        if target is None or self._pointer == target:
            return False
        try:
            with self._lock:
                client = self._client
                if client is None:
                    return False
                client.mouseMove(*target)
                self._pointer = target
            time.sleep(self.cfg.typing.focus_settle_s)
            return True
        except Exception:  # noqa: BLE001
            log.debug("could not restore pointer focus", exc_info=True)
            return False

    def type_text(
        self,
        text: str,
        *,
        key_delay_s: float | None = None,
        focus_point: tuple[int, int] | None = None,
        vet: bool = True,
    ) -> int:
        """Type *text* one character at a time.  Returns characters sent.

        Typing is deliberately dumb and slow: there is no paste channel (the
        clipboard is disabled by policy on the target), so every character is an
        individual RFB key event.  The stop flag is checked between chunks so a
        runaway can actually be interrupted.
        """
        keymap.check_text(text)
        if vet:
            self.guard.vet_text(text)
        cfg = self.cfg.typing
        delay = cfg.key_delay_s if key_delay_s is None else key_delay_s
        self.guard.charge(cost=max(1, len(text) // 200))

        if focus_point is not None and cfg.click_before_type:
            self.click(int(focus_point[0]), int(focus_point[1]))
            time.sleep(cfg.focus_settle_s)
        else:
            self.restore_focus()
            # Deliberately no park() here.  See park() for why moving the
            # pointer now would send every keystroke to the root window.

        sent = 0
        since_pause = 0

        def go() -> None:
            nonlocal sent, since_pause
            client = self._require()
            for ch in text:
                self.guard.check_stop()
                client.keyPress(keymap.NAMED.get(ch, ch))
                sent += 1
                since_pause += 1
                if ch in ("\n", "\r"):
                    time.sleep(cfg.newline_delay_s)
                elif delay:
                    time.sleep(delay)
                if since_pause >= cfg.chunk_chars:
                    since_pause = 0
                    time.sleep(cfg.chunk_pause_s)

        try:
            self._call(go, retry=False)
        except Exception:
            self.release_modifiers()
            raise
        return sent

    def type_line(self, text: str, **kwargs) -> int:
        """Type *text* followed by Return."""
        return self.type_text(text + "\n", **kwargs)


def each_chunk(seq: Iterable[str], size: int) -> Iterable[list[str]]:
    batch: list[str] = []
    for item in seq:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch
