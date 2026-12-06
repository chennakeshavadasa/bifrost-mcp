"""The TCP relay: a fast channel for sites where SSH is closed.

Some sites close SSH but leave the network between the designer's machine and
the design server open. There the only channels are the VNC ones, the pixel
channel at tens of kilobytes a second. The TCP relay is a small server
(ag_tcp.py, Python 3, standard library only) typed onto the design server
through the VNC terminal and started there, which this module then connects
to directly.

It is the one channel that listens on a port, so it is off by default,
started only by tcp_relay("start", confirm=true), and narrow:

* TLS, with the certificate made on the server at start and its SHA-256
  fingerprint read back through the exact pixel channel: this module accepts
  that certificate and no other.
* A 128-bit token, written to the server (mode 600) before the relay starts,
  read and deleted by it at once; a connection without it is closed, and
  three such connections end the relay.
* One client, an idle timeout, a lifetime limit; tcp_relay("stop") ends it.

The capabilities and guards are the same as on every other channel: the PDK
boundary before every read and command, the forbidden-command list, the stop
flag, and every write verified (the server answers with the SHA-256 of what
is on disk). SKILL goes through the SKILL relay's pipes, as over SSH.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import ssl
import struct
import threading
import time
from collections import deque

from .errors import VVError
from .relay import NotSent, Stream
from .transport import EXEC, READ, WRITE, Probe

MAX_FRAME = 96 * 1024 * 1024


class TcpUnavailable(VVError):
    code = "tcp_relay"
    hint = ("tcp_relay('start', confirm=true) starts it; tcp_relay('status') says why it "
            "is not running. Every capability still works over the other channels.")

    def __init__(self, message: str, answer: dict | None = None) -> None:
        super().__init__(message)
        #: The relay's own answer, when it gave one.
        self.answer = answer or {}


class TcpRelayLink:
    """One authenticated TLS connection to ag_tcp.py on the design server."""

    def __init__(self, cfg, guard) -> None:
        self.cfg = cfg
        self.guard = guard
        self.sock: ssl.SSLSocket | None = None
        self.host = ""
        self.port = 0
        self.fingerprint = ""
        self.token = ""
        self.started = 0.0
        self.calls = 0
        self.lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self.sock is not None

    # -- the connection ----------------------------------------------------
    def connect(self, host: str, port: int, fingerprint: str, token: str, *,
                timeout_s: float = 10.0) -> None:
        """Connect, check the certificate is the one read off the screen, authenticate."""
        self.close()
        raw = socket.create_connection((host, int(port)), timeout=timeout_s)
        # Each frame is a whole request: sent at once, not held back by Nagle's
        # algorithm until the last one is acknowledged (ag_tcp.py does the same).
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        # No CA can vouch for a certificate made a minute ago on the server; the
        # fingerprint read off the screen is the check, done below, by hand.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            sock = context.wrap_socket(raw, server_hostname=host)
        except (ssl.SSLError, OSError) as exc:
            raw.close()
            raise TcpUnavailable(f"TLS with {host}:{port} failed: {exc}") from exc
        got = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
        if got != fingerprint.strip().lower():
            sock.close()
            raise TcpUnavailable(
                f"the certificate at {host}:{port} is not the one the relay made "
                f"({got[:16]}... against {fingerprint[:16]}...): refusing to talk to it")
        sock.settimeout(timeout_s)
        self._send(sock, {"op": "auth", "token": token})
        answer = self._recv(sock)
        if not answer.get("ok"):
            sock.close()
            raise TcpUnavailable("the relay refused the token")
        self.sock, self.host, self.port, self.fingerprint = sock, host, int(port), fingerprint
        # Kept in memory only, to reconnect to the same relay: the file it was
        # read from is gone from the server as soon as this login succeeded.
        self.token = token
        self.started = time.time()

    def reconnect(self) -> bool:
        """Connect again to the relay this session started, if it is still there."""
        if self.sock is not None:
            return True
        if not (self.host and self.port and self.fingerprint and self.token):
            return False
        try:
            self.connect(self.host, self.port, self.fingerprint, self.token, timeout_s=5.0)
        except (TcpUnavailable, OSError):
            return False
        return True

    @staticmethod
    def _send(sock, obj: dict) -> None:
        data = json.dumps(obj).encode("utf-8")
        sock.sendall(struct.pack(">I", len(data)) + data)

    @staticmethod
    def _recv_exact(sock, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = sock.recv(min(1 << 20, n - len(out)))
            if not chunk:
                raise EOFError("the relay closed the connection")
            out += chunk
        return bytes(out)

    def _recv(self, sock) -> dict:
        (size,) = struct.unpack(">I", self._recv_exact(sock, 4))
        if size > MAX_FRAME:
            raise TcpUnavailable("the relay sent an oversized frame")
        return json.loads(self._recv_exact(sock, size).decode("utf-8"))

    def call(self, request: dict, *, timeout_s: float = 120.0) -> dict:
        if self.sock is None:
            raise TcpUnavailable("the TCP relay is not running")
        with self.lock:
            try:
                self.sock.settimeout(timeout_s + 10.0)
                self._send(self.sock, request)
                answer = self._recv(self.sock)
            except (OSError, EOFError, ValueError) as exc:
                self.close()
                raise TcpUnavailable(f"the TCP relay connection failed: {exc}") from exc
        self.calls += 1
        if "error" in answer:
            raise TcpUnavailable(f"the relay could not do it: {answer['error']}", answer)
        return answer

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def stop(self) -> None:
        if self.sock is not None or self.reconnect():
            try:
                self.call({"op": "stop"}, timeout_s=5.0)
            except TcpUnavailable:
                pass
        self.close()
        self.host, self.port, self.fingerprint, self.token = "", 0, "", ""

    # -- the capabilities, with the same guards as every channel -----------
    def run(self, command: str, *, timeout_s: float = 120.0, workdir: str = "",
            max_bytes: int = 60_000):
        from .shell import ShellResult, vet
        self.guard.check_stop()
        vet(command)
        self.guard.vet_text(command)
        self.guard.pdk.vet_command(command, tool="tcp relay")
        started = time.monotonic()
        answer = self.call({"op": "run", "cmd": command, "timeout": timeout_s,
                            "cwd": workdir or "", "max": max_bytes}, timeout_s=timeout_s)
        text = base64.b64decode(answer["out"]).decode("utf-8", errors="replace")
        return ShellResult(command=command, exit_code=int(answer["exit"]), stdout=text,
                           bytes_read=int(answer.get("bytes", len(text))),
                           truncated=bool(answer.get("truncated")),
                           seconds=round(time.monotonic() - started, 3),
                           notes=["over the TCP relay (TLS)"])

    def read_file(self, path: str, *, max_bytes: int = 2_000_000) -> bytes:
        self.guard.check_stop()
        self.guard.pdk.vet_read(path, what="tcp read", tool="tcp relay")
        answer = self.call({"op": "read", "path": path, "max": max_bytes})
        return base64.b64decode(answer["data"])

    def put_file(self, data: bytes, remote_path: str) -> dict:
        self.guard.check_stop()
        self.guard.vet_text(remote_path)
        started = time.monotonic()
        answer = self.call({"op": "write", "path": remote_path,
                            "data": base64.b64encode(data).decode("ascii")})
        local = hashlib.sha256(data).hexdigest()
        if answer.get("sha256") != local:
            raise TcpUnavailable(
                f"{remote_path} arrived different from what was sent: the file on that "
                "machine is not what was written")
        return {"seconds": round(time.monotonic() - started, 4),
                "verified_by": "SHA-256 of the file on disk, from the far side",
                "remote_path": remote_path, "bytes": len(data), "verified": True,
                "transport": "tcp", "checksum_algo": "sha256", "checksum": local,
                "note": "verified: the bytes on that machine are the bytes sent"}

    def probe(self) -> Probe:
        if self.sock is None and not self.reconnect():
            return Probe("tcp", False, frozenset(), rank=20, note="not started")
        try:
            self.call({"op": "ping"}, timeout_s=5.0)
        except TcpUnavailable as exc:
            return Probe("tcp", False, frozenset(), rank=20, note=str(exc))
        return Probe("tcp", True, frozenset({EXEC, READ, WRITE}), rank=20,
                     note=f"TLS to {self.host}:{self.port}, certificate pinned",
                     throughput=5_000_000)

    def skill_stream(self) -> "FrameSkillStream":
        return FrameSkillStream(self)

    def status(self) -> dict:
        return {"running": self.running, "started": bool(self.token),
                "host": self.host or None,
                "port": self.port or None,
                "certificate_sha256": self.fingerprint or None,
                "connected_for_s": round(time.time() - self.started) if self.running else None,
                "calls": self.calls}


class FrameSkillStream(Stream):
    """The SKILL relay's line stream, carried as frames over the TCP relay.

    Lines sent are held until the next read, which makes the round trip with
    the caller's timeout: a long SKILL call gets the time it was given.
    Several lines (SkillRelay.call_many) go in one exchange, skill_many, where
    the helper says it takes them; to an older helper, one at a time.
    """

    def __init__(self, link: TcpRelayLink) -> None:
        self.link = link
        self.lines: deque[str] = deque()     # popped from the front: a deque, not a list
        self.pending: list[str] = []
        #: Why the last exchange stopped, raised once the answers before it are read.
        self.failure: Exception | None = None
        answer = link.call({"op": "skill_hello"}, timeout_s=10.0)
        self.lines.append(answer.get("line", "AGRELAY down"))
        self.pipelines = bool(answer.get("many"))

    def send(self, text: str) -> None:
        if not self.link.running:
            raise NotSent("the TCP relay connection is closed")
        self.pending += text.rstrip("\n").split("\n")

    def readline(self, timeout_s: float) -> str | None:
        if self.pending and self.failure is None:
            lines, self.pending = self.pending, []
            request = ({"op": "skill", "line": lines[0], "timeout": timeout_s}
                       if len(lines) == 1 else
                       {"op": "skill_many", "lines": lines, "timeout": timeout_s})
            try:
                answer = self.link.call(request, timeout_s=timeout_s * len(lines))
                texts = answer["texts"] if len(lines) > 1 else [answer.get("text", "")]
            except TcpUnavailable as exc:
                # The answers that came back first are good; then the failure.
                texts = exc.answer.get("texts") or []
                self.failure = (NotSent(str(exc)) if exc.answer.get("sent") is False
                                else TimeoutError(str(exc)))
            for text in texts:
                self.lines.extend(text.splitlines())
        if self.lines:
            return self.lines.popleft()
        if self.failure is not None:
            # Lines held after a failure never left; they did not run.
            failure, self.failure, self.pending = self.failure, None, []
            raise failure
        return None

    def close(self) -> None:
        self.lines, self.pending, self.failure = deque(), [], None
