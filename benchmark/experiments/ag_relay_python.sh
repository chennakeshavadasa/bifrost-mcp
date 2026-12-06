#!/bin/sh
# ag_relay.sh -- SKILL over SSH, with nothing listening on this machine.
#
#   sh ag_relay.sh serve    started by Virtuoso itself (ag_relayStart), never by hand
#   sh ag_relay.sh bridge   run over SSH by Bifrost: one request per line in, the answers out
#
# serve makes two named pipes in ~/.bifrost/relay (the directory 700, the pipes
# 600: only this account can open them). It passes each request from the req
# pipe to Virtuoso on its standard output; Virtuoso evaluates it, exactly as if
# it had been typed (an ag_rq call, checksum and all), and writes the answer to
# serve's standard input, which serve copies to the resp pipe. bridge writes
# each request to req and copies the answer from resp to its standard output.
#
# No port is opened and no socket listens: the only way in is the account's
# own SSH login, which can already change agent.il itself. When Virtuoso goes,
# serve goes too and removes the pipes.
#
# AN EXPERIMENT, NOT SHIPPED (2026-12-06): see benchmark/experiments/README.md.
# Where python3 is installed, serve and bridge are the Python below: the same
# pipes, the same lines and answers, but read in blocks rather than a byte per
# system call. Measured, it was no faster on a short call. Without python3 (or
# with AG_RELAY_SHELL=1) they are the shell functions further down.

set -u
DIR=${AG_RELAY_DIR:-$HOME/.bifrost/relay}

AG_RELAY_PY='
import sys
sys.path[:] = [p for p in sys.path if p]       # nothing from the current directory
import os, signal, stat, threading, time

DIR = os.environ.get("AG_RELAY_DIR") or os.path.join(os.path.expanduser("~"), ".bifrost", "relay")
REQ, RESP, PIDF = [os.path.join(DIR, n) for n in ("req", "resp", "serve.pid")]


def put(fd, data):
    """Write all of data; False when the reader has gone."""
    view = memoryview(data)
    try:
        while view:
            view = view[os.write(fd, view):]
    except OSError:
        return False
    return True


class Stream(object):
    """Bytes from a descriptor, kept from one answer to the next."""

    def __init__(self, fd):
        self.fd, self.buf = fd, b""

    def more(self):
        chunk = os.read(self.fd, 65536)
        self.buf += chunk
        return bool(chunk)


def answer(src, out):
    """Copy one answer from src to the descriptor out: the header, the lines
    it counts and the end marker, in as few writes as it arrived in. If out
    goes away the rest is still read, so the next answer starts in step.
    True when the answer ended, False when src ended first."""
    while b"\n" not in src.buf:
        if not src.more():
            return False
    end = src.buf.index(b"\n") + 1
    head = src.buf[:end - 1].split(b" ")
    if head[0].startswith(b"AGEND"):
        left = 0
    elif len(head) == 4 and head[0] == b"AGRS" and head[3].isdigit():
        left = int(head[3]) + 1                 # the lines, then the end marker
    else:
        left = -1                               # not counted: up to a line AGEND...
    while left:
        if left > 0:
            have = src.buf.count(b"\n", end)
            if have >= left:
                while left:
                    end = src.buf.index(b"\n", end) + 1
                    left -= 1
                break
            if have:
                end = src.buf.rindex(b"\n") + 1
                left -= have
        else:
            j = src.buf.find(b"\n", end)
            while j >= 0:
                last = src.buf.startswith(b"AGEND", end)
                end = j + 1
                if last:
                    left = 0
                    break
                j = src.buf.find(b"\n", end)
            if not left:
                break
        # Pass on the whole lines so far; keep a part line for the next read.
        if out is not None and end and not put(out, src.buf[:end]):
            out = None
        src.buf, end = src.buf[end:], 0
        if not src.more():
            if out is not None:
                put(out, src.buf)
            src.buf = b""
            return False
    if out is not None:
        put(out, src.buf[:end])
    src.buf = src.buf[end:]
    return True


def serve():
    os.umask(0o077)
    try:
        os.makedirs(DIR)
    except OSError:
        pass
    os.chmod(DIR, 0o700)
    for p in (REQ, RESP):
        try:
            os.unlink(p)
        except OSError:
            pass
    os.mkfifo(REQ, 0o600)
    os.mkfifo(RESP, 0o600)
    with open(PIDF, "w") as f:
        f.write("%d\n" % os.getpid())
    parent = os.getppid()

    def stop(*_):
        # Only while serve.pid names this process: a newer serve may have made
        # the pipes since, and they are its, not ours.
        try:
            with open(PIDF) as f:
                mine = f.read().split()[:1] == [str(os.getpid())]
        except OSError:
            mine = False
        if mine:
            for p in (REQ, RESP, PIDF):
                try:
                    os.unlink(p)
                except OSError:
                    pass
        os._exit(0)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, stop)

    def watch():
        # Watch the parent (Virtuoso): when it is gone, take the pipes away.
        while True:
            time.sleep(5)
            try:
                os.kill(parent, 0)
            except OSError:
                stop()

    t = threading.Thread(target=watch)
    t.daemon = True
    t.start()
    src = Stream(0)
    while True:
        fd = os.open(REQ, os.O_RDONLY)
        data = b""
        while True:
            chunk = os.read(fd, 65536)
            data += chunk
            if not chunk or data.endswith(b"\n"):
                break
        os.close(fd)
        for line in data.split(b"\n")[:-1]:
            if not put(1, line + b"\n"):
                stop()                          # Virtuoso has gone
            out = os.open(RESP, os.O_WRONLY)
            ended = answer(src, out)
            os.close(out)
            if not ended:
                stop()                          # no end marker: Virtuoso has gone


def bridge():
    try:
        with open(PIDF) as f:
            pid = int(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        pid = 0

    def up():
        # Checked before each line, so a line is never written to a pipe
        # nobody will read: "down" means this call did not reach Virtuoso.
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return stat.S_ISFIFO(os.stat(REQ).st_mode)
        except OSError:
            return False

    if not up():
        put(1, b"AGRELAY down\n")
        sys.exit(1)
    put(1, b"AGRELAY up\n")
    buf = b""
    while True:
        while b"\n" not in buf:
            chunk = os.read(0, 65536)
            if not chunk:
                return
            buf += chunk
        line, buf = buf.split(b"\n", 1)
        if not up():
            put(1, b"AGRELAY down\n")
            sys.exit(1)
        try:
            fd = os.open(REQ, os.O_WRONLY)
        except OSError:                         # gone since the check: not sent
            put(1, b"AGRELAY down\n")
            sys.exit(1)
        put(fd, line + b"\n")
        os.close(fd)
        # Every serve, old or new, closes the pipe after each answer.
        fd = os.open(RESP, os.O_RDONLY)
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            if not put(1, chunk):
                sys.exit(0)
        os.close(fd)


# sys.argv[2] is the path of this script, there only so the command line names it.
if sys.argv[1:2] == ["serve"]:
    serve()
elif sys.argv[1:2] == ["bridge"]:
    bridge()
'

# answer: copy one answer from standard input to standard output, the header,
# the lines it counts and the end marker; serve copies Virtuoso's answer to the
# resp pipe with it, bridge copies it from the pipe to SSH. got is 1 when the
# end marker came, 0 when the input ended first, 3 when head copied a long one.
#
# No process is started for a short answer: starting one (a cat for every
# call, as bridge did) cost a millisecond, more than the rest of the call. The
# shell's read takes one byte per system call (it must not read past its line),
# which is cheap for a few lines but made a megabyte take a third of a second,
# so an answer over 32 lines goes through head, which copies in blocks: the
# header says how many lines follow; head copies them and the end marker, and
# stops. Nothing follows an answer until the next request, so its blocks hold
# nothing of another answer. A short answer goes out in one write, not one per
# line, so it crosses SSH in one packet.
answer() {
    got=0
    IFS= read -r r || return 0
    n=${r##* }
    case "$r" in
        "AGRS "*" "*)
            case "$n" in
                ''|*[!0-9]*) ;;
                *) if [ "$n" -gt 32 ]; then
                       printf '%s\n' "$r"
                       head -n "$((n + 1))"
                       got=3
                       return 0
                   fi ;;
            esac ;;
    esac
    out=$r
    k=1
    while :; do
        case "$r" in AGEND*) got=1; break ;; esac
        IFS= read -r r || break
        if [ "$k" -lt 40 ]; then
            out="$out
$r"
            k=$((k + 1))
        else
            # Not a header that counts its lines: pass them on as they come.
            printf '%s\n' "$out"
            out=$r
        fi
    done
    printf '%s\n' "$out"
}

serve() {
    umask 077
    mkdir -p "$DIR" && chmod 700 "$DIR" || exit 1
    rm -f "$DIR/req" "$DIR/resp"
    mkfifo -m 600 "$DIR/req" "$DIR/resp" || exit 1
    echo $$ > "$DIR/serve.pid"
    me=$$
    parent=$PPID
    # Only while serve.pid names this serve: a newer one may own the pipes.
    cleanup() {
        [ "$(cat "$DIR/serve.pid" 2>/dev/null)" = "$me" ] &&
            rm -f "$DIR/req" "$DIR/resp" "$DIR/serve.pid"
    }
    trap 'cleanup; exit 0' TERM INT HUP
    # Watch the parent (Virtuoso): when it is gone, take the pipes away.
    ( while kill -0 "$parent" 2>/dev/null; do sleep 5; done
      cleanup; kill "$me" 2>/dev/null ) &
    while :; do
        IFS= read -r line < "$DIR/req" || continue
        printf '%s\n' "$line"
        answer > "$DIR/resp"
        # head stopped short only if Virtuoso has gone.
        if [ "$got" = 3 ]; then
            if kill -0 "$parent" 2>/dev/null; then got=1; else got=2; fi
        fi
        # No AGEND: standard input closed, so Virtuoso has gone.
        [ "$got" = 1 ] || { cleanup; exit 0; }
    done
}

bridge() {
    pid=$(cat "$DIR/serve.pid" 2>/dev/null)
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null || [ ! -p "$DIR/req" ]; then
        echo "AGRELAY down"
        exit 1
    fi
    echo "AGRELAY up"
    while IFS= read -r line; do
        # Checked before each line, so a line is never written to a pipe
        # nobody will read: "down" means this call did not reach Virtuoso.
        if ! kill -0 "$pid" 2>/dev/null || [ ! -p "$DIR/req" ]; then
            echo "AGRELAY down"
            exit 1
        fi
        printf '%s\n' "$line" > "$DIR/req"
        answer < "$DIR/resp"
    done
}

case "${1:-}" in
    serve|bridge)
        if [ -z "${AG_RELAY_SHELL:-}" ] && command -v python3 >/dev/null 2>&1; then
            # "$0" too, so the process's command line still names this script
            # and anything that stops the helper by name finds it.
            exec python3 -E -S -c "$AG_RELAY_PY" "$1" "$0"
        fi ;;
esac
case "${1:-}" in
    serve) serve ;;
    bridge) bridge ;;
    *) echo "usage: sh ag_relay.sh serve|bridge" >&2; exit 2 ;;
esac
