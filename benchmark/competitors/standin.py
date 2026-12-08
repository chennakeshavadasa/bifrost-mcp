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

For Bifrost only, more, for timing the schematic mirror
(benchmark/tasks/mirror.py), as agent.il 1.4.0 answers them:

* ``ag_getSch(lib cell view)`` -> the lines agent.il's ``ag_getSch`` prints for
  a made-up cell ``bench_N`` of N transistors (``bench_cell``), as many lines
  as agent.il would emit, not one wrapped value
* ``ag_getInst(lib cell inst view)`` -> the lines ``ag_getInst`` prints for one
  of its instances, with a made-up CDF of ``INST_PARAMS`` parameters
  (``bench_instance``)
* ``ag_schSync(key lib cell view ver [mode])`` and ``ag_instSync(key lib cell
  inst view ver mode)`` -> agent.il's checks (``ag_mirrorCheck``): ``MIRROR
  same VER stamp`` without reading the cell when the copy kept for that key
  is at that version and its change stamp is the cell's now, unless the mode
  is ``"read"``; otherwise the cell is read: ``MIRROR same VER read``, or
  ``MIRROR changed N read`` and every line, kept as version N. The stand-in's
  change stamp is the cell's edit count: it plays a cell that is never open
  with unsaved changes and whose files have settled by the next check, the
  case where agent.il's stamp can answer
* ``benchEdit(lib cell)`` -> the designer changes the cell and saves it (each
  edit widens M1 by a micron); the answer is how many edits the cell has had
* ``benchReads()`` -> how many times the stand-in has read a cell (as
  ``ag_schLines`` or ``ag_instLines`` would), for counting outside the timed
  part how many reads Virtuoso itself did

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
GETSCH = re.compile(rb'^ag_getSch\("([^"]*)" "([^"]*)"(?: "([^"]*)")?\)$')
GETINST = re.compile(rb'^ag_getInst\("([^"]*)" "([^"]*)" "([^"]*)"(?: "([^"]*)")?\)$')
SCHSYNC = re.compile(rb'^ag_schSync\("([^"]*)" "([^"]*)" "([^"]*)" "([^"]*)" (\d+)'
                     rb'(?: "(stamp|read)")?\)$')
INSTSYNC = re.compile(rb'^ag_instSync\("([^"]*)" "([^"]*)" "([^"]*)" "([^"]*)" "([^"]*)" '
                      rb'(\d+)(?: "(stamp|read)")?\)$')
EDIT = re.compile(rb'^benchEdit\("([^"]*)" "([^"]*)"\)$')
READS = re.compile(rb"^benchReads\(\)$")
BENCH_CELL = re.compile(rb"^bench_(\d+)$")
#: Parameters in the made-up CDF of a bench_N instance (bench_instance).
INST_PARAMS = 60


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


def bench_cell(lib: bytes, cell: bytes, view: bytes, edits: int) -> list[bytes] | None:
    """The lines agent.il's ag_schLines prints for the made-up cell ``bench_N``
    (N transistors in a chain, each on its own nets) after *edits* changes by
    the designer, each widening M1 by a micron; None for any other cell, as
    for a cell that cannot be opened. Same layout as agent.il: the SCH line,
    one ``I`` line per instance, PINS, NETS, COUNT."""
    found = BENCH_CELL.match(cell)
    if not found or lib != b"demo_lib" or view != b"schematic":
        return None
    n = int(found.group(1))
    lines = [b"SCH %s/%s/%s" % (lib, cell, view)]
    for i in range(1, n + 1):
        kind, rail = (b"nmos", b"VSS") if i % 2 else (b"pmos", b"VDD")
        width = 4 + edits if i == 1 else 4
        lines.append(b"I M%d pdk_lib/%s w=%du l=1u nf=2 m=1 | D=n%d G=n%d S=%s B=%s "
                     % (i, kind, width, i, i + 1, rail, rail))
    lines.append(b"PINS inp:input inn:input out:output vb:input "
                 b"VDD:inputOutput VSS:inputOutput ")
    lines.append(b"NETS %d %s" % (n + 3, b"".join(b"n%d " % i for i in range(1, n + 2))
                                  + b"VDD VSS "))
    lines.append(b"COUNT instances=%d skipped_basic=0" % n)
    return lines


def bench_instance(lib: bytes, cell: bytes, inst: bytes, view: bytes,
                   edits: int) -> tuple[list[bytes] | None, bytes]:
    """The lines agent.il's ag_instLines prints for instance *inst* of the
    made-up cell, after *edits* changes: INST, MASTER, one ``P name = value``
    line for each of ``INST_PARAMS`` made-up CDF parameters (w, l, nf and m
    first, as bench_cell has them), CONN. (None, why) when there is no such
    cell or instance."""
    lines = bench_cell(lib, cell, view, edits)
    if lines is None:
        return None, b"cannot open %s/%s/%s" % (lib, cell, view)
    found = re.match(rb"^M(\d+)$", inst)
    n = len(lines) - 4                       # SCH, the instances, PINS, NETS, COUNT
    if not found or not 1 <= int(found.group(1)) <= n:
        return None, b"no instance named %s in %s/%s" % (inst, lib, cell)
    i = int(found.group(1))
    kind, rail = (b"nmos", b"VSS") if i % 2 else (b"pmos", b"VDD")
    width = 4 + edits if i == 1 else 4
    params = [b"P w = %du" % width, b"P l = 1u", b"P nf = 2", b"P m = 1"]
    params += [b"P par%02d = %d" % (k, k * 7 % 100) for k in range(5, INST_PARAMS + 1)]
    return ([b"INST %s in %s/%s/%s" % (inst, lib, cell, view),
             b"MASTER pdk_lib/%s" % kind, *params,
             b"CONN D=n%d G=n%d S=%s B=%s " % (i, i + 1, rail, rail)], b"")


def bifrost_schematic(expr: bytes, state: dict) -> tuple[bytes, list[bytes]] | None:
    """agent.il's ag_getSch, ag_getInst, ag_schSync, ag_instSync and the
    designer's edit, on the made-up cells; None for any other expression.
    *state*: each cell's edit count (its change stamp here), the copies the
    checks keep per key (agent.il's ag_mirror), and how many times a cell
    was read."""
    edits = state.setdefault("edits", {})
    kept = state.setdefault("mirror", {})
    state.setdefault("reads", 0)
    sch, inst = GETSCH.match(expr), GETINST.match(expr)
    sync, isync = SCHSYNC.match(expr), INSTSYNC.match(expr)
    edit = EDIT.match(expr)
    if READS.match(expr):
        return b"OK", [b"%d" % state["reads"]]
    if edit:
        cell = edit.group(1) + b"/" + edit.group(2)
        edits[cell] = edits.get(cell, 0) + 1
        return b"OK", [b"%d" % edits[cell]]
    if sch:
        key, lib, cell, view, name = None, sch.group(1), sch.group(2), \
            sch.group(3) or b"schematic", None
    elif inst:
        key, lib, cell, name, view = None, inst.group(1), inst.group(2), inst.group(3), \
            inst.group(4) or b"schematic"
    elif sync:
        key, lib, cell, view, name = sync.group(1), sync.group(2), sync.group(3), \
            sync.group(4), None
        ver, mode = int(sync.group(5)), sync.group(6) or b"stamp"
    elif isync:
        key, lib, cell, name, view = (isync.group(1), isync.group(2), isync.group(3),
                                      isync.group(4), isync.group(5))
        ver, mode = int(isync.group(6)), isync.group(7) or b"stamp"
    else:
        return None
    stamp = edits.get(lib + b"/" + cell, 0)

    def read() -> tuple[list[bytes] | None, bytes]:
        state["reads"] += 1
        if name is None:
            got = bench_cell(lib, cell, view, stamp)
            return got, b"cannot open %s/%s/%s for reading" % (lib, cell, view)
        return bench_instance(lib, cell, name, view, stamp)

    if key is None:                                   # ag_getSch, ag_getInst
        lines, why = read()
        return (b"OK", lines) if lines is not None else (b"ERR", [why])
    slot = (key, lib, cell, view, name)
    held = kept.get(slot)
    if mode != b"read" and held and held[0] == ver and held[2] == stamp:
        return b"OK", [b"MIRROR same %d stamp" % ver]
    lines, why = read()
    if lines is None:
        return b"ERR", [why]
    if held and held[0] == ver and held[1] == lines:
        kept[slot] = (ver, lines, stamp)
        return b"OK", [b"MIRROR same %d read" % ver]
    version = held[0] + 1 if held else 1
    kept[slot] = (version, lines, stamp)
    return b"OK", [b"MIRROR changed %d read" % version] + lines


def bifrost_replier():
    """agent.il's ag_relayServe, ag_rq and ag_relayReply, with the fixed values."""
    current = [b"load"]                         # ag_curTok: the last call's token
    state: dict = {}                            # the made-up cells (bifrost_schematic)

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
                status, lines = bifrost_schematic(expr, state) or (b"OK", wrap(value(expr)))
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
