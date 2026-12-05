"""A stand-in for Virtuoso, for timing the two daemon-based bridges.

There is no Virtuoso on the benchmark machine. virtuoso-bridge-lite and
skillbridge both put a Python process between the client and Virtuoso:
Virtuoso starts it with ``ipcBeginProcess``, writes SKILL replies to its
stdin and reads requests from its stdout, and the process listens on a socket
for the client. This script plays Virtuoso's part of that exchange and nothing
else: it starts the tool's own, unmodified daemon the way the tool's SKILL
file does, and answers every request at once with a fixed reply, so what is
timed is the tool's own path (client, SSH forward, daemon, pipe) and not
Virtuoso's evaluation.

Replies, the same for both tools:

* ``plus(1 1)``           -> ``2``
* ``benchBytes(N)``       -> a string of N printable characters (``payload``)
* anything else           -> ``t`` (``True`` for skillbridge, whose SKILL
  side hands Python its values in Python's syntax)

    python3 standin.py vbl <resources dir> <port>
    python3 standin.py skillbridge <python_server.py> <port or id>

skillbridge listens on a TCP port when given a number, else (its default on
Linux) on the Unix socket ``/tmp/skill-server-<id>.sock``. Prints
``ready <port or id>`` once the daemon accepts connections, then runs until
its stdin closes or it is killed.
"""

from __future__ import annotations

import os
import re
import socket
import string
import subprocess
import sys
import time

ALPHABET = (string.ascii_letters + string.digits).encode()
BYTES = re.compile(rb"benchBytes\(\s*(\d+)\s*\)")
PLUS = re.compile(rb"plus\(\s*1\s+1\s*\)")


def payload(n: int) -> bytes:
    """The N-byte reply body: printable, no quote or backslash to escape."""
    return (ALPHABET * (n // len(ALPHABET) + 1))[:n]


def value(code: bytes, true: bytes = b"t") -> bytes:
    """What Virtuoso would print for *code*, in SKILL's ``%L`` form."""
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
    return b"success " + value(line, b"True") + b"\n"


def wait_listening(where: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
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
    raise SystemExit(f"unknown kind {kind!r}")


def serve(kind: str, child: subprocess.Popen) -> None:
    reply = vbl_reply if kind == "vbl" else skillbridge_reply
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
