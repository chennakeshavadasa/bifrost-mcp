"""Driving an xterm inside the VNC desktop, and getting files onto the box.

The upload is the part that has to be bullet-proof.  There is no file transfer
and no clipboard; a file arrives only by being *typed*, one base64 character at
a time, into a heredoc.  Over a VPN with a loaded X server, keystrokes do
occasionally go missing, so the design assumes they will:

* base64 is appended to a staging file in small chunks;
* after each chunk the remote checksum of the staging file is read back
  **exactly** through the colour channel and compared with the local checksum
  of what should be there;
* a mismatch truncates the staging file back to the last known-good length and
  retypes just that chunk;
* the decoded file is checksummed again at the end.

The failure mode that would otherwise be nasty -- a mangled ``AGEOF`` leaving
the shell stuck inside the heredoc, quietly swallowing every later command --
is detected (no signal bar arrives) and broken out of with Ctrl-C.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import logging
import secrets
import textwrap
import time
from dataclasses import dataclass, field
from typing import Callable

from PIL import Image

from . import colorchan as cc
from . import ocr as ocr_mod
from . import remote as R
from .config import Config, Region
from .errors import (
    CalibrationMissing,
    RemoteShellError,
    SkillTimeout,
    UploadFailed,
    VVError,
)
from .guard import Guard
from .journal import Journal
from .vnc import VncLink

log = logging.getLogger(__name__)

HEREDOC_TAG = "AGEOF"
NONCE_HEX = 4


@dataclass
class ShellState:
    prepared: bool = False
    capabilities: dict[str, bool] = field(default_factory=dict)
    checksum_algo: str = "cksum"
    note: str = ""


class Terminal:
    """A prepared shell inside one xterm on the remote desktop."""

    def __init__(
        self,
        link: VncLink,
        cfg: Config,
        guard: Guard,
        journal: Journal,
        *,
        point_name: str = "terminal",
        region_name: str = "terminal",
    ) -> None:
        self.link = link
        self.cfg = cfg
        self.guard = guard
        self.journal = journal
        self.point_name = point_name
        self.region_name = region_name
        self.state = ShellState()
        #: Uploads never go as fast as a speed that failed this session.
        self._delay_floor = 0.0

    # -- geometry ---------------------------------------------------------
    @property
    def click_point(self) -> tuple[int, int]:
        return self.cfg.point(self.point_name).as_tuple()

    def region(self) -> Region | None:
        """Where to look for signal bars.  None means "the whole screen"."""
        try:
            return self.cfg.region(self.region_name)
        except CalibrationMissing:
            return None

    def screenshot(self) -> Image.Image:
        region = self.region()
        return self.link.capture(region) if region else self.link.capture()

    def text(self) -> str:
        return ocr_mod.read(self.screenshot(), self.cfg.ocr).text

    # -- primitives -------------------------------------------------------
    def send(self, command: str, *, focus: bool = True) -> None:
        """Type one command line into the shell."""
        self.link.type_line(
            command, focus_point=self.click_point if focus else None
        )
        self.journal.record("shell", window=self.point_name, command=command)

    @staticmethod
    def nonce() -> str:
        return secrets.token_hex(NONCE_HEX // 2)

    def await_signal(
        self,
        nonce: str,
        n_hex: int,
        *,
        timeout_s: float = 25.0,
        poll_s: float = 0.4,
    ) -> str:
        """Poll the screen until the bar carrying *nonce* appears."""
        region = self.region()
        deadline = time.monotonic() + timeout_s
        last_error = "no bar seen"
        while time.monotonic() < deadline:
            self.guard.check_stop()
            try:
                image = self.link.capture(region)
            except VVError as exc:
                last_error = str(exc)
                time.sleep(poll_s)
                continue
            hit = cc.read_signal_hex(image, nonce, n_hex)
            if hit is not None:
                return hit
            time.sleep(poll_s)
        raise SkillTimeout(
            f"no signal bar with nonce {nonce} within {timeout_s:.0f}s ({last_error}). "
            "The shell may be wedged inside a heredoc, blocked on a prompt, or the "
            "terminal region may be calibrated on the wrong window."
        )

    def ask(self, make_cmd: Callable[[str], str], n_hex: int,
            *, timeout_s: float = 25.0) -> str:
        """Run a command that paints a nonce-tagged value and read it back."""
        nonce = self.nonce()
        self.send(make_cmd(nonce))
        return self.await_signal(nonce, n_hex, timeout_s=timeout_s)

    def break_out(self) -> None:
        """Escape a heredoc or a half-typed line, then resynchronise."""
        log.warning("breaking out of a wedged shell line")
        try:
            self.link.restore_focus()
            self.link.press("ctrl-c")
            time.sleep(0.2)
            self.link.press("ctrl-c")
            time.sleep(0.3)
        except VVError:
            pass
        self.link.release_modifiers()

    # -- setup ------------------------------------------------------------
    def prepare(self, *, force: bool = False, use_bash: bool = True) -> ShellState:
        """Put the shell into a known state and learn what the box has.

        Idempotent.  Safe to call again after a reconnect, and cheap enough
        that doing so is the right reflex when anything looks odd.
        """
        if self.state.prepared and not force:
            return self.state
        if force:
            # A reconnect can mean a different link: relearn the speed.
            self.cfg.upload.learned_key_delay_s = None
            self._delay_floor = 0.0

        if use_bash:
            # EDA accounts still default to tcsh surprisingly often; a nested
            # POSIX shell costs nothing and makes everything below well defined.
            self.send(R.SHELL_BOOTSTRAP)
            time.sleep(0.5)
        for line in R.SHELL_SETUP:
            self.send(line, focus=False)
            time.sleep(0.15)
        self.send(R.AGC_FN, focus=False)
        time.sleep(0.2)
        self.send(R.AGSIG_FN, focus=False)
        time.sleep(0.2)

        # Known-answer test: proves the shell parsed both functions and that we
        # can read colour cells off this window.
        nonce = self.nonce()
        self.send(f"agsig {nonce}{R.AGSIG_SELFTEST_HEX}", focus=False)
        try:
            got = self.await_signal(nonce, len(R.AGSIG_SELFTEST_HEX), timeout_s=20.0)
        except SkillTimeout as exc:
            self.break_out()
            raise RemoteShellError(
                "the signal-bar self-test produced nothing readable. Either the "
                "terminal point/region is calibrated on the wrong window, or the "
                "remote shell is not POSIX (csh/tcsh will reject the helper "
                f"definitions). Underlying problem: {exc}"
            ) from exc
        if got != R.AGSIG_SELFTEST_HEX:
            raise RemoteShellError(
                f"signal self-test read {got!r} but expected {R.AGSIG_SELFTEST_HEX!r}; "
                "the terminal font or colours may be unreadable - try a larger font "
                "or a plain black background"
            )

        caps_hex = self.ask(R.capabilities_cmd, 3, timeout_s=30.0)
        self.state.capabilities = R.decode_capabilities(caps_hex)
        self.state.checksum_algo = (
            "md5" if self.state.capabilities.get("md5sum") else "cksum"
        )
        missing = [t for t in ("od", "awk", "cksum") if not self.state.capabilities.get(t)]
        self.state.note = (
            f"missing utilities: {', '.join(missing)}" if missing else ""
        )
        self.state.prepared = True
        self.journal.record("shell_prepared", capabilities=self.state.capabilities)
        return self.state

    # -- queries ----------------------------------------------------------
    def checksum(self, path: str) -> str:
        algo = self.state.checksum_algo
        width = 32 if algo == "md5" else 8
        return self.ask(
            lambda n: f"agsig {n}$({self._checksum_expr(path)})",
            width,
            timeout_s=self.cfg.upload.verify_timeout_s,
        )

    def _checksum_expr(self, path: str) -> str:
        quoted = R.sh_path(path)
        if self.state.checksum_algo == "md5":
            return f"md5sum {quoted} | cut -c1-32"
        return f"cksum < {quoted} | awk '{{printf \"%08x\", $1}}'"

    def local_checksum(self, data: bytes) -> str:
        if self.state.checksum_algo == "md5":
            return hashlib.md5(data).hexdigest()
        return f"{cc.posix_cksum(data):08x}"

    def size(self, path: str) -> int:
        return int(self.ask(lambda n: f"agsig {n}" + _size_expr(path), 8), 16)

    def exists(self, path: str) -> bool:
        quoted = R.sh_path(path)
        return self.ask(
            lambda n: f"if [ -e {quoted} ]; then agsig {n}01; else agsig {n}00; fi", 2
        ) == "01"

    def has_copy(self, data: bytes, remote_path: str) -> bool:
        """Is exactly this content already at *remote_path*?

        Compared by size and checksum (md5 where the box has md5sum). A file
        from an earlier session that matches is not typed again.
        """
        self.prepare()
        if not self.exists(remote_path):
            return False
        if self.size(remote_path) != len(data):
            return False
        return self.checksum(remote_path) == self.local_checksum(data)

    def terminal_size(self) -> tuple[int, int]:
        """Return (cols, rows) as the remote tty reports them."""
        value = self.ask(lambda n: f"agsig {n}" + _probe_expr(), 8, timeout_s=25.0)
        return int(value[:4], 16), int(value[4:], 16)

    # -- upload -----------------------------------------------------------
    def upload(
        self,
        data: bytes,
        remote_path: str,
        *,
        compress: str = "auto",
        progress: Callable[[int, int], None] | None = None,
        skip_if_same: bool = False,
    ) -> dict:
        """Type *data* onto the box at *remote_path*, verifying as we go.

        With skip_if_same, a file already there with the same size and
        checksum is left as it is and nothing is typed.
        """
        self.prepare()
        if skip_if_same and self.has_copy(data, remote_path):
            result = {
                "remote_path": remote_path,
                "bytes": len(data),
                "skipped": True,
                "reason": "already on the box with the same size and checksum",
                "checksum_algo": self.state.checksum_algo,
                "checksum": self.local_checksum(data),
                "verified": True,
            }
            self.journal.record("upload", **result)
            return result
        caps = self.state.capabilities
        if not caps.get("base64") and not caps.get("openssl"):
            raise UploadFailed(
                "neither base64 nor openssl is available on the remote host, so "
                "there is no way to reconstruct binary content from typed text"
            )

        use_gzip = (
            caps.get("gzip", False)
            if compress == "auto"
            else compress in ("gzip", "yes", "true", True)
        )
        if use_gzip and not caps.get("gzip"):
            raise UploadFailed("gzip was requested but the remote host has no gzip")

        wire = gzip.compress(data, 9) if use_gzip else data
        encoded = base64.b64encode(wire).decode("ascii")
        lines = textwrap.wrap(encoded, self.cfg.upload.line_chars) or [""]

        target = R.sh_path(remote_path)
        staging = R.sh_path(remote_path + ".b64")
        directory = remote_path.rsplit("/", 1)[0] if "/" in remote_path else "."
        self.send(f"mkdir -p {R.sh_path(directory)} 2>/dev/null; : > {staging}")
        time.sleep(0.3)

        chunk_size = max(1, self.cfg.upload.chunk_lines)
        sent_lines = 0
        retries_used = 0
        started = time.monotonic()
        up = self.cfg.upload
        delay = self._start_delay()
        first_delay = delay

        for start in range(0, len(lines), chunk_size):
            chunk = lines[start:start + chunk_size]
            body = "".join(line + "\n" for line in chunk)
            for attempt in range(1, self.cfg.upload.chunk_retries + 1):
                self.guard.check_stop()
                try:
                    self._type_heredoc(staging, body, delay)
                    # What the staging file must now contain, byte for byte.
                    expected = self.local_checksum(
                        _prefix_bytes(lines, start + len(chunk))
                    )
                    actual = self.checksum(remote_path + ".b64")
                except (SkillTimeout, VVError) as exc:
                    log.warning("chunk %d attempt %d failed: %s", start // chunk_size, attempt, exc)
                    self.break_out()
                    actual, expected = "", "x"
                if actual == expected:
                    break
                retries_used += 1
                if up.adaptive:
                    # Too fast, or a glitch: either way, never this fast again
                    # in this session, and retype the chunk well below it.
                    self._delay_floor = max(self._delay_floor, delay * 1.25)
                    delay = min(up.max_key_delay_s,
                                max(delay * self.cfg.typing.retry_slowdown,
                                    self._delay_floor))
                if attempt == self.cfg.upload.chunk_retries:
                    raise UploadFailed(
                        f"chunk starting at line {start} still mismatched after "
                        f"{attempt} attempts (remote {actual or 'unreadable'}, "
                        f"expected {expected}). Lower upload.chunk_lines or raise "
                        "typing.key_delay_s."
                    )
                # Roll back to the last verified prefix and retype just this chunk.
                good = len(_prefix_bytes(lines, start))
                self.send(
                    f"head -c {good} {staging} > {staging}.t && mv {staging}.t {staging}"
                )
                time.sleep(0.3)
            sent_lines += len(chunk)
            if progress:
                progress(sent_lines, len(lines))
            if up.adaptive:
                up.learned_key_delay_s = delay
                if attempt == 1:
                    delay = max(up.min_key_delay_s, self._delay_floor,
                                delay * up.speedup_factor)

        decoder = "base64 -d" if caps.get("base64") else "openssl base64 -d -A"
        pipeline = f"{decoder} < {staging}"
        if use_gzip:
            pipeline += " | gunzip"
        self.send(f"{pipeline} > {target} && rm -f {staging}")
        time.sleep(0.5)

        remote_sum = self.checksum(remote_path)
        local_sum = self.local_checksum(data)
        if remote_sum != local_sum:
            raise UploadFailed(
                f"{remote_path} decoded to checksum {remote_sum} but should be "
                f"{local_sum}; the staging file transferred correctly, so suspect "
                f"the {'gunzip' if use_gzip else 'base64'} step or a full filesystem"
            )
        result = {
            "remote_path": remote_path,
            "bytes": len(data),
            "wire_bytes": len(wire),
            "compressed": use_gzip,
            "lines_typed": len(lines),
            "chunk_retries": retries_used,
            "checksum_algo": self.state.checksum_algo,
            "checksum": local_sum,
            "seconds": round(time.monotonic() - started, 1),
            "key_delay_ms": [round(first_delay * 1000, 1),
                             round((up.learned_key_delay_s or first_delay) * 1000, 1)],
            "verified": True,
        }
        self.journal.record("upload", **result)
        return result

    def _start_delay(self) -> float:
        """Where an upload starts: what last worked, else the configured delay."""
        up = self.cfg.upload
        base = self.cfg.typing.key_delay_s
        if not up.adaptive or up.learned_key_delay_s is None:
            return base
        learned = float(up.learned_key_delay_s)
        return min(up.max_key_delay_s,
                   max(up.min_key_delay_s, self._delay_floor, learned))

    def _type_heredoc(self, staging: str, body: str,
                      delay: float | None = None) -> None:
        self.link.restore_focus()
        self.link.type_line(f"cat >> {staging} << '{HEREDOC_TAG}'")
        time.sleep(0.2)
        # The body is typed as one run; base64 contains no character the shell
        # treats specially inside a quoted heredoc. Only the body is typed at
        # the learned speed: a dropped character there is caught by the
        # chunk's checksum, whereas the command lines around it stay at the
        # configured delay.
        self.link.type_text(body, vet=False, key_delay_s=delay)
        self.link.type_line(HEREDOC_TAG)
        time.sleep(0.25)


def _prefix_bytes(lines: list[str], count: int) -> bytes:
    return "".join(line + "\n" for line in lines[:count]).encode("ascii")


def _size_expr(path: str) -> str:
    return f"$(wc -c < {R.sh_path(path)} | awk '{{printf \"%08x\", $1}}')"


def _probe_expr() -> str:
    return "$(stty size 2>/dev/null | awk '{printf \"%04x%04x\", $2, $1}')"
