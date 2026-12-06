"""A stand-in for Virtuoso, for timing each tool's path to SKILL.

There is no Virtuoso on the benchmark machine. virtuoso-bridge-lite and
skillbridge both put a Python process between the client and Virtuoso:
Virtuoso starts it with ``ipcBeginProcess``, writes SKILL replies to its
stdin and reads requests from its stdout, and the process listens on a socket
for the client. Bifrost's SKILL relay is shaped the same way without the
socket: Virtuoso starts ``ag_relay.sh serve``, which passes each request from
a named pipe to Virtuoso and the answer back to another pipe. This script
plays Virtuoso's part of that exchange and nothing else: it starts the tool's
own, unmodified helper the way the tool's SKILL file does, and answers every
request at once with a fixed reply, so what is timed is the tool's own path
(client, SSH or TLS connection, helper, pipe) and not Virtuoso's evaluation.

Replies, the same for every tool:

* ``plus(1 1)``           -> ``2``
* ``benchBytes(N)``       -> a string of N printable characters (``payload``)
* ``benchMany(N M ...)``  -> a list of such strings, one per size: several reads
  merged into one SKILL expression by hand (benchmark/tasks)
* anything else           -> ``t`` (``True`` for skillbridge, whose SKILL
  side hands Python its values in Python's syntax)

For Bifrost, the stand-in also does what agent.il does around the value:
it evaluates only an ``ag_rq`` line, checks the expression's Adler-32
checksum first (``ag_rq``), wraps the printed value into lines 108 columns
wide (``ag_wrap`` at the default ``ag_pageCols``), and answers with a header,
every line and an end marker (``ag_relayReply``). Those are part of
Bifrost's protocol, so they are done here rather than left out.

    python3 standin.py vbl <resources dir> <port>
    python3 standin.py skillbridge <python_server.py> <port or id>
    python3 standin.py bifrost <ag_relay.sh> <relay dir>

skillbridge listens on a TCP port when given a number, else (its default on
Linux) on the Unix socket ``/tmp/skill-server-<id>.sock``. Bifrost listens on
nothing: ``ag_relay.sh serve`` makes two named pipes in the relay directory.
Prints ``ready <port, id or directory>`` once the helper can take a request,
then runs until its stdin closes or it is killed.
"""

from __future__ import annotations

import os
import re
import socket
import stat
import string
import subprocess
import sys
import time
import zlib

ALPHABET = (string.ascii_letters + string.digits).encode()
BYTES = re.compile(rb"benchBytes\(\s*(\d+)\s*\)")
MANY = re.compile(rb"benchMany\(\s*([\d\s]*?)\s*\)")
PLUS = re.compile(rb"plus\(\s*1\s+1\s*\)")


def payload(n: int) -> bytes:
    """The N-byte reply body: printable, no quote or backslash to escape."""
    return (ALPHABET * (n // len(ALPHABET) + 1))[:n]


def value(code: bytes, true: bytes = b"t", python: bool = False) -> bytes:
    """What Virtuoso would print for *code*, in SKILL's ``%L`` form (Python's
    syntax for a list where *python*, as skillbridge's SKILL side writes it)."""
    many = MANY.search(code)
    if many:
        items = [b'"' + payload(int(n)) + b'"' for n in many.group(1).split()]
        return b"[" + b", ".join(items) + b"]" if python else b"(" + b" ".join(items) + b")"
    found = BYTES.search(code)
    if found:
        return b'"' + payload(int(found.group(1))) + b'"'
    if PLUS.search(code):
        return b"2"
    return true


def vbl_reply(line: bytes) -> bytes:
    """ramic_bridge.il's RBDispatchLine: STX, the echoed tag, %L result, RS."""
    tag = b""
    if len(line) > 23 and line.startswith(b"vbtag:"):
        tag, line = line[6:22], line[23:]
    return b"\x02" + tag + value(line) + b"\x1e"


def skillbridge_reply(line: bytes) -> bytes:
    """python_server.il: one line, ``success <value>``."""
    return b"success " + value(line, b"True", python=True) + b"\n"


#: agent.il's default ag_pageCols: ag_rq wraps a printed value into lines this wide.
PAGE_COLS = 108
#: ag_rq(tok ck1 ck2 expr), as Bifrost's Ciw.build_call writes it.
RQ = re.compile(rb'^ag_rq\("((?:[^"\\]|\\.)*)" (\d+) (\d+) "((?:[^"\\]|\\.)*)"\)$')


def unquote(text: bytes) -> bytes:
    """Undo the escapes of a SKILL string literal (backslash, double quote)."""
    return re.sub(rb"\\(.)", rb"\1", text)


def adler_pair(text: bytes) -> tuple[int, int]:
    """agent.il's ag_adler: the two halves of Adler-32."""
    value32 = zlib.adler32(text)
    return value32 & 0xFFFF, (value32 >> 16) & 0xFFFF


def wrap(text: bytes, width: int = PAGE_COLS) -> list[bytes]:
    """agent.il's ag_wrap: split at newlines, then cut into lines of *width*."""
    out = []
    for piece in text.split(b"\n"):
        # Sliced by offset: cutting the front off the rest each time copies
        # the rest, which made a megabyte cost the stand-in a tenth of a
        # second; the stand-in must answer at once for every tool.
        out += [piece[i:i + width] for i in range(0, len(piece), width)] or [b""]
    return out


def bifrost_replier():
    """agent.il's ag_relayServe, ag_rq and ag_relayReply, with the fixed values."""
    current = [b"load"]                         # ag_curTok: the last call's token

    def reply(line: bytes) -> bytes:
        found = RQ.match(line)
        if not found:
            status, lines = b"ERR", [b"relay: refused a line that is not an ag_rq call"]
        else:
            current[0] = unquote(found.group(1))
            expr = unquote(found.group(4))
            if adler_pair(expr) != (int(found.group(2)), int(found.group(3))):
                status, lines = b"ERRCK", [
                    b"checksum mismatch: the expression was corrupted in transit; "
                    b"it was NOT evaluated"]
            else:
                status, lines = b"OK", wrap(value(expr))
        tok = current[0]
        return (b"AGRS %s %s %d\n" % (tok, status, len(lines))
                + b"".join(x + b"\n" for x in lines) + b"AGEND %s\n" % tok)
    return reply


def wait_listening(where: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if where.startswith("/"):               # Bifrost: the pipes and the pid file
            try:
                if (stat.S_ISFIFO(os.stat(os.path.join(where, "req")).st_mode)
                        and os.path.exists(os.path.join(where, "serve.pid"))):
                    return
            except OSError:
                pass
            time.sleep(0.05)
            continue
        try:
            if where.isdigit():
                socket.create_connection(("127.0.0.1", int(where)), timeout=0.5).close()
            else:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(f"/tmp/skill-server-{where}.sock")
                sock.close()
            return
        except OSError:
            time.sleep(0.05)
    raise SystemExit(f"daemon never listened on {where}")


def boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def start(kind: str, path: str, where: str) -> subprocess.Popen:
    if kind == "vbl":
        # ramic_bridge.il's launch line: reply tags on, the owner's pid, boot
        # id and working directory, a line-buffered unbuffered python.
        env = dict(os.environ, RB_REPLY_TAGS="1", RB_VIRTUOSO_PID=str(os.getpid()),
                   RB_VIRTUOSO_BOOT_ID=boot_id(), RB_VIRTUOSO_WORK_DIR=os.getcwd())
        argv = ["stdbuf", "-oL", sys.executable, "-u",
                os.path.join(path, "ramic_bridge_daemon_3.py"), "127.0.0.1", where]
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                env=env, cwd=path, bufsize=0)
    if kind == "skillbridge":
        # python_server.il starts the server with an id and a log level; a
        # numeric id with --force-tcp is a TCP port, otherwise the id names a
        # Unix socket. An SSH forward can carry either.
        argv = [sys.executable, path, where, "WARNING"]
        if where.isdigit():
            argv.append("--force-tcp")
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                bufsize=0)
    if kind == "bifrost":
        # ag_relayStart: ipcBeginProcess("sh ag_relay.sh serve"); the relay
        # directory is the helper's default, ~/.bifrost/relay, unless told.
        env = dict(os.environ, AG_RELAY_DIR=where)
        return subprocess.Popen(["sh", path, "serve"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, env=env, bufsize=0)
    raise SystemExit(f"unknown kind {kind!r}")


def serve(kind: str, child: subprocess.Popen) -> None:
    reply = {"vbl": vbl_reply, "skillbridge": skillbridge_reply}.get(kind) or bifrost_replier()
    out, inp = child.stdout.fileno(), child.stdin
    buf = b""
    while True:
        chunk = os.read(out, 1 << 16)
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if line:
                inp.write(reply(line))
                inp.flush()


def main() -> None:
    kind, path, where = sys.argv[1], sys.argv[2], sys.argv[3]
    child = start(kind, path, where)
    try:
        wait_listening(where)
        print(f"ready {where}", flush=True)
        serve(kind, child)
    finally:
        child.kill()


if __name__ == "__main__":
    main()
