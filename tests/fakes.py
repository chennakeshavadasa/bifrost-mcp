"""An in-memory stand-in for the remote shell and the VNC link.

This exists so the upload path -- chunking, checksum verification, rollback
and retry -- can be tested deterministically, including the failure it is
built for: keystrokes going missing in transit.

The fake shell understands exactly the command forms terminal.py emits and
records anything it does not recognise, so a change to those commands that is
not matched here shows up as a test failure rather than as silence.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import re
from dataclasses import dataclass, field

from conftest import signal_image
from PIL import Image

from bifrost_mcp import colorchan as cc

HEREDOC_OPEN = re.compile(r"^cat >> (?P<path>\S+) << '(?P<tag>\w+)'$")
TRUNCATE = re.compile(r"^: > (?P<path>\S+)$")
MKDIR = re.compile(r"^mkdir -p (?P<dir>\S+) 2>/dev/null; : > (?P<path>\S+)$")
ROLLBACK = re.compile(
    r"^head -c (?P<n>\d+) (?P<src>\S+) > (?P<tmp>\S+) && mv (?P<tmp2>\S+) (?P<dst>\S+)$"
)
DECODE = re.compile(
    r"^(?P<dec>base64 -d|openssl base64 -d -A) < (?P<src>\S+)"
    r"(?P<gz> \| gunzip)? > (?P<dst>\S+) && rm -f (?P<rm>\S+)$"
)
SIG_MD5 = re.compile(r"^agsig (?P<nonce>[0-9a-f]+)\$\(md5sum (?P<path>\S+) \| cut -c1-32\)$")
SIG_CKSUM = re.compile(
    r"^agsig (?P<nonce>[0-9a-f]+)\$\(cksum < (?P<path>\S+) \| awk '\{printf \"%08x\", \$1\}'\)$"
)
SIG_SIZE = re.compile(
    r"^agsig (?P<nonce>[0-9a-f]+)\$\(wc -c < (?P<path>\S+) \| awk '\{printf \"%08x\", \$1\}'\)$"
)
SIG_STTY = re.compile(r"^agsig (?P<nonce>[0-9a-f]+)\$\(stty size .*\)$")
SIG_EXISTS = re.compile(
    r"^if \[ -e (?P<path>\S+) \]; then agsig (?P<nonce>[0-9a-f]+)01; "
    r"else agsig (?P=nonce)00; fi$"
)
SIG_LITERAL = re.compile(r"^agsig (?P<value>[0-9a-f]+)$")
CAPABILITIES = re.compile(r"^v=0;.*agsig (?P<nonce>[0-9a-f]+)\$\(printf %03x \$v\)$")


@dataclass
class FakeShell:
    files: dict[str, bytes] = field(default_factory=dict)
    cols: int = 200
    rows: int = 52
    tools: set[str] = field(default_factory=lambda: {
        "base64", "gzip", "md5sum", "watch", "openssl", "xterm",
        "od", "awk", "cksum", "tput", "sha1sum",
    })
    last_signal: str | None = None
    unhandled: list[str] = field(default_factory=list)
    heredoc: tuple[str, str] | None = None
    history: list[str] = field(default_factory=list)
    wedged: bool = False

    def feed(self, line: str) -> None:
        self.history.append(line)
        if self.heredoc is not None:
            path, tag = self.heredoc
            if line == tag:
                self.heredoc = None
            else:
                self.files[path] = self.files.get(path, b"") + line.encode() + b"\n"
            return
        self._command(line)

    def interrupt(self) -> None:
        """What Ctrl-C does: abandon any heredoc in progress."""
        self.heredoc = None

    def _signal(self, nonce: str, payload: str) -> None:
        self.last_signal = nonce + payload

    def _digest(self, path: str, algo: str) -> str:
        data = self.files.get(path, b"")
        if algo == "md5":
            return hashlib.md5(data).hexdigest()
        return f"{cc.posix_cksum(data):08x}"

    def _command(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        if m := MKDIR.match(line):
            self.files[m.group("path")] = b""
            return
        if m := TRUNCATE.match(line):
            self.files[m.group("path")] = b""
            return
        if m := HEREDOC_OPEN.match(line):
            self.heredoc = (m.group("path"), m.group("tag"))
            self.files.setdefault(m.group("path"), b"")
            return
        if m := ROLLBACK.match(line):
            data = self.files.get(m.group("src"), b"")
            self.files[m.group("dst")] = data[: int(m.group("n"))]
            return
        if m := DECODE.match(line):
            raw = self.files.get(m.group("src"), b"")
            try:
                decoded = base64.b64decode(raw, validate=False)
                if m.group("gz"):
                    decoded = gzip.decompress(decoded)
            except Exception:
                decoded = b"<decode failed>"
            self.files[m.group("dst")] = decoded
            self.files.pop(m.group("rm"), None)
            return
        if m := SIG_MD5.match(line):
            self._signal(m.group("nonce"), self._digest(m.group("path"), "md5"))
            return
        if m := SIG_CKSUM.match(line):
            self._signal(m.group("nonce"), self._digest(m.group("path"), "cksum"))
            return
        if m := SIG_SIZE.match(line):
            self._signal(m.group("nonce"), f"{len(self.files.get(m.group('path'), b'')):08x}")
            return
        if m := SIG_STTY.match(line):
            self._signal(m.group("nonce"), f"{self.cols:04x}{self.rows:04x}")
            return
        if m := SIG_EXISTS.match(line):
            self._signal(m.group("nonce"), "01" if m.group("path") in self.files else "00")
            return
        if m := CAPABILITIES.match(line):
            from bifrost_mcp.remote import CAPABILITY_BITS

            value = sum(1 << i for i, t in enumerate(CAPABILITY_BITS) if t in self.tools)
            self._signal(m.group("nonce"), f"{value:03x}")
            return
        if m := SIG_LITERAL.match(line):
            self.last_signal = m.group("value")
            return
        if line.startswith(("bash ", "set +H", "unset PROMPT_COMMAND", "_agc()",
                            "agsig()", "xterm ", "( if command", "clear")):
            return
        self.unhandled.append(line)


class FakeLink:
    """A VncLink workalike that types into a FakeShell."""

    def __init__(self, shell: FakeShell, *, drop_every: int = 0) -> None:
        self.shell = shell
        self.drop_every = drop_every
        #: Simulates a link that loses keystrokes typed faster than this.
        self.min_safe_delay: float | None = None
        self.delays: list[float | None] = []
        self._typed = 0
        self.buffer = ""
        self.clicks: list[tuple[int, int]] = []
        self.keys: list[str] = []
        self.captures = 0

    # -- the bits terminal.py uses ---------------------------------------
    def type_text(self, text: str, *, vet: bool = True, focus_point=None,
                  key_delay_s=None) -> int:
        sent = 0
        self.delays.append(key_delay_s)
        too_fast = (self.min_safe_delay is not None and key_delay_s is not None
                    and key_delay_s < self.min_safe_delay)
        for ch in text:
            self._typed += 1
            if self.drop_every and self._typed % self.drop_every == 0:
                continue  # a keystroke that never arrived
            if too_fast and self._typed % 53 == 0:
                continue  # the link could not keep up
            sent += 1
            if ch == "\n":
                self.shell.feed(self.buffer)
                self.buffer = ""
            else:
                self.buffer += ch
        return sent

    def type_line(self, text: str, **kwargs) -> int:
        return self.type_text(text + "\n", **kwargs)

    def restore_focus(self) -> bool:
        return False

    def release_modifiers(self) -> None:
        pass

    def press(self, combo: str) -> None:
        self.keys.append(combo)
        if combo == "ctrl-c":
            self.buffer = ""
            self.shell.interrupt()

    def click(self, x: int, y: int, button: int = 1, double: bool = False) -> None:
        self.clicks.append((x, y))

    def capture(self, region=None, **kwargs) -> Image.Image:
        self.captures += 1
        if self.shell.last_signal:
            return signal_image(self.shell.last_signal)
        return Image.new("RGB", (600, 200), (0, 0, 0))

    def capture_stable(self, region=None, **kwargs) -> Image.Image:
        return self.capture(region)

    def screen_size(self):
        return (1920, 1080)
