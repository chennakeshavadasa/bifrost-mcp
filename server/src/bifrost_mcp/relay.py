"""SKILL over SSH, with nothing listening on the design server.

Where a site allows SSH, typing a SKILL call into the CIW and reading the
answer off the screen is the slow way. The fast way the other tools take is a
server inside Virtuoso that listens on a socket; Bifrost does not open one,
because a listening service on an EDA machine is what security scans find.

So the relay uses what is already there. ``ag_relayStart()`` (typed once)
starts ``ag_relay.sh serve`` as a child of Virtuoso itself; it makes two named
pipes in ``~/.bifrost/relay``, readable and writable by this account only.
Bifrost then keeps one SSH channel open running ``ag_relay.sh bridge``, which
writes each request to one pipe and copies the answer from the other. A
request is exactly the ``ag_rq`` line that would otherwise have been typed,
checksum included, and Virtuoso evaluates it the same way; every line of the
answer comes back at once, so there is no paging. A call is one round trip
over a connection that is already open.

If the relay fails, it is marked down until it is started again, and what
happens to the call depends on whether it reached Virtuoso. A call that
certainly did not (the helper gone before it was written, the bridge closed
before it was sent) is typed instead. A call that was delivered and whose
answer did not come back (Virtuoso busy past the timeout, the connection
dropped mid-answer) may have run, so it is not typed again: a second run
could repeat a change. That call ends in [relay_lost], saying so.

The same holds whichever connection carries the bridge's lines: an SSH
channel, or the TCP relay where SSH is closed (tcprelay.py).
"""

from __future__ import annotations

import os
import re
import select
import subprocess
import time
from collections import deque
from dataclasses import dataclass

from .errors import VVError

#: The answer's header and end, as agent.il's ag_relayReply writes them.
HEADER_RE = re.compile(r"^AGRS (?P<tok>\S+) (?P<st>\S+) (?P<n>\d+)$")
END_RE = re.compile(r"^AGEND (?P<tok>\S+)$")


class NotSent(TimeoutError):
    """A stream failed before the line could have reached Virtuoso."""


class RelayDown(VVError):
    code = "relay_down"
    #: Whether the call may have reached Virtuoso before the relay failed.
    sent = False
    hint = ("skill_relay('start', confirm=true) starts it again; until then calls are "
            "typed into the CIW as before.")


class RelayLost(VVError):
    code = "relay_lost"
    hint = ("The call may have run. Read the state back (the cell, the parameter, the "
            "file) before doing it again; calls are typed from now on, until "
            "skill_relay('start', confirm=true).")


class Stream:
    """A line-oriented, two-way byte stream to `ag_relay.sh bridge`."""

    def send(self, text: str) -> None:
        raise NotImplementedError

    def readline(self, timeout_s: float) -> str | None:
        """One line without its newline, or None at end of stream."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class _Lines:
    """Bytes in, whole lines out, in time linear in the bytes.

    A long answer is thousands of lines in a few large reads; taking each line
    off the front of one buffer copied the rest of the buffer every time."""

    def __init__(self) -> None:
        self.partial = b""                   # the start of a line not yet complete
        self.done: deque[bytes] = deque()    # complete lines not yet read

    def feed(self, chunk: bytes) -> None:
        *whole, self.partial = (self.partial + chunk).split(b"\n")
        self.done.extend(whole)

    def pop(self) -> str:
        return self.done.popleft().decode("utf-8", errors="replace")


class ChannelStream(Stream):
    """A paramiko channel running the bridge."""

    def __init__(self, channel) -> None:
        self.channel = channel
        self.lines = _Lines()

    def send(self, text: str) -> None:
        try:
            self.channel.sendall(text.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 -- a closed channel: the line never left
            raise NotSent(f"the SSH channel to the bridge is closed ({exc})") from exc

    def readline(self, timeout_s: float) -> str | None:
        deadline = time.monotonic() + timeout_s
        while not self.lines.done:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no answer from the relay in time")
            self.channel.settimeout(left)
            try:
                chunk = self.channel.recv(65536)
            except Exception as exc:  # noqa: BLE001 -- socket.timeout and friends
                raise TimeoutError(f"no answer from the relay in time ({exc})") from exc
            if not chunk:
                return None
            self.lines.feed(chunk)
        return self.lines.pop()

    def close(self) -> None:
        try:
            self.channel.close()
        except Exception:  # noqa: BLE001
            pass


class ProcessStream(Stream):
    """A local process running the bridge: `ssh host sh ag_relay.sh bridge`, or,
    in tests, the bridge itself."""

    def __init__(self, argv: list[str], env: dict | None = None) -> None:
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env)
        self.lines = _Lines()

    def send(self, text: str) -> None:
        try:
            self.proc.stdin.write(text.encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            raise NotSent(f"the relay bridge has gone ({exc})") from exc

    def readline(self, timeout_s: float) -> str | None:
        deadline = time.monotonic() + timeout_s
        fd = self.proc.stdout.fileno()
        while not self.lines.done:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no answer from the relay in time")
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                return None
            self.lines.feed(chunk)
        return self.lines.pop()

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            self.proc.kill()


@dataclass
class Reply:
    token: str
    status: str
    lines: list[str]
    seconds: float


class SkillRelay:
    """One open bridge, carrying one ag_rq call at a time."""

    def __init__(self) -> None:
        self.stream: Stream | None = None
        self.ready = False
        self.calls = 0
        self.failures = 0
        self.how = ""
        self.last_error = ""

    def attach(self, stream: Stream, how: str, *, timeout_s: float = 20.0) -> str:
        """Take a freshly started bridge; it says at once whether the helper is up."""
        self.close()
        first = stream.readline(timeout_s)
        if first != "AGRELAY up":
            stream.close()
            raise RelayDown("the relay helper is not running in Virtuoso "
                            f"(the bridge said {first!r}); start it with ag_relayStart()")
        self.stream, self.ready, self.how = stream, True, how
        return first

    def call(self, line: str, token: str, *, timeout_s: float) -> Reply:
        """Send one ag_rq line; return the answer Virtuoso wrote back.

        Raises RelayDown with ``sent`` False when the line certainly did not
        reach Virtuoso, and with ``sent`` True when it may have.
        """
        if not self.ready or self.stream is None:
            raise RelayDown("the relay is not running")
        started = time.monotonic()
        try:
            self.stream.send(line + "\n")
            head = self.stream.readline(timeout_s)
            if head == "AGRELAY down":
                # The bridge checks the helper before writing each line.
                raise NotSent("the relay helper in Virtuoso has gone")
            if head is None:
                raise TimeoutError("the relay bridge closed")
            m = HEADER_RE.match(head)
            if not m:
                raise TimeoutError(f"the relay answered {head[:80]!r}, not a header")
            lines = []
            for _ in range(int(m.group("n"))):
                got = self.stream.readline(timeout_s)
                if got is None:
                    raise TimeoutError("the relay bridge closed mid-answer")
                lines.append(got)
            end = self.stream.readline(timeout_s)
            if end is None or not END_RE.match(end):
                raise TimeoutError("the answer did not end where its header said")
        except TimeoutError as exc:
            self.failures += 1
            self.last_error = str(exc)
            self.close()
            if isinstance(exc, NotSent):
                down = RelayDown(f"the relay failed before the call reached Virtuoso "
                                 f"({exc}); it is typed instead")
            else:
                down = RelayDown(f"the relay delivered the call but lost its answer ({exc})")
                down.sent = True
            raise down from exc
        if m.group("tok") != token:
            self.failures += 1
            self.close()
            down = RelayDown(f"the relay answered token {m.group('tok')}, not {token}: an "
                             "answer out of step")
            down.sent = True
            raise down
        self.calls += 1
        return Reply(token, m.group("st"), lines, round(time.monotonic() - started, 3))

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()
        self.stream, self.ready = None, False

    def status(self) -> dict:
        return {"running": self.ready, "how": self.how or None, "calls": self.calls,
                "failures": self.failures, "last_error": self.last_error or None}
