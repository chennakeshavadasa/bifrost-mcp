#!/usr/bin/env python3
"""ag_tcp.py -- Bifrost's TCP relay: a fast channel where SSH is closed.

Started on the design server only when the designer asks for it
(tcp_relay("start", confirm=true)), through the VNC terminal. It listens on
one TCP port, so it is the one Bifrost channel that is a listening service,
and it is built to be a narrow one:

* TLS only. The certificate is made here at start (openssl), lives for a day,
  and Bifrost reads its SHA-256 fingerprint off the screen through the exact
  pixel channel and refuses any other: there is no certificate to trust, only
  this one to match.
* A token: 128 random bits made here at start. It and the fingerprint are
  written to ~/.bifrost/tcp.hello (mode 600), which Bifrost reads exactly
  through the pixel channel and this relay deletes as soon as Bifrost has
  connected. The token is never typed, never on a command line, never in a
  shell's history. A connection that does not present it within five seconds
  is closed, and three such connections end the relay.
* One client at a time, an idle timeout (10 minutes unless told otherwise), a
  lifetime limit (8 hours), and its key, certificate and token removed when it
  ends.
* No privilege: it runs as the designer, does what the designer's own shell
  could, and the guards (forbidden commands, the PDK boundary, the stop flag)
  are applied by Bifrost before a request is sent, as on every channel.

Requests and answers are frames: four bytes of length, then JSON. Ops: ping,
run, read, write (answered with the SHA-256 of what is on disk, so Bifrost
can verify it), skill_hello and skill (one ag_rq line to the SKILL relay's
pipes, as ag_relay.sh bridge does), skill_many (several, one after another,
in one exchange), and stop.

Python 3.6 or later, standard library only.
"""

import argparse
import base64
import errno
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import select
import signal
import socket
import ssl
import struct
import subprocess
import time

MAX_FRAME = 96 * 1024 * 1024
AUTH_SECONDS = 5.0


def frame_out(conn, obj):
    data = json.dumps(obj).encode("utf-8")
    conn.sendall(struct.pack(">I", len(data)) + data)


def recv_exact(conn, n):
    out = b""
    while len(out) < n:
        chunk = conn.recv(min(1 << 20, n - len(out)))
        if not chunk:
            raise EOFError("connection closed")
        out += chunk
    return out


def frame_in(conn):
    (size,) = struct.unpack(">I", recv_exact(conn, 4))
    if size > MAX_FRAME:
        raise ValueError("frame too large")
    return json.loads(recv_exact(conn, size).decode("utf-8"))


class Relay(object):
    def __init__(self, args):
        self.dir = os.path.expanduser(args.dir)
        # The SKILL relay's pipes, where ag_relay.sh serve makes them.
        self.relay_dir = os.path.expanduser(args.relay_dir)
        self.idle = args.idle
        self.life = args.life
        self.started = time.time()
        self.last = time.time()
        self.failures = 0
        self.stopping = False
        self.hello = os.path.join(self.dir, "tcp.hello")

    def expired(self):
        now = time.time()
        return now - self.last > self.idle or now - self.started > self.life

    # -- what a request may ask for --------------------------------------
    def op_ping(self, req):
        return {"ok": True, "pid": os.getpid(), "version": 1}

    def op_run(self, req):
        cwd = os.path.expanduser(req.get("cwd") or "~")
        limit = int(req.get("max", 60000))
        proc = subprocess.Popen(["/bin/sh", "-c", req["cmd"]], cwd=cwd,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=float(req.get("timeout", 120)))
            code = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # the command and all it started
            except OSError:
                pass
            try:
                out, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out = b""
            out, code = (out or b"") + b"\n[timed out]", 124
        return {"exit": code, "bytes": len(out), "truncated": len(out) > limit,
                "out": base64.b64encode(out[:limit]).decode("ascii")}

    def op_read(self, req):
        path = os.path.expanduser(req["path"])
        limit = int(req.get("max", 2000000))
        with open(path, "rb") as fh:
            data = fh.read(limit)
        return {"data": base64.b64encode(data).decode("ascii")}

    def op_write(self, req):
        path = os.path.expanduser(req["path"])
        data = base64.b64decode(req["data"])
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".bf-tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        with open(path, "rb") as fh:          # what is on disk, not what was sent
            digest = hashlib.sha256(fh.read()).hexdigest()
        return {"sha256": digest, "bytes": len(data)}

    def _helper_up(self):
        try:
            with open(os.path.join(self.relay_dir, "serve.pid")) as fh:
                pid = int(fh.read().strip())
            os.kill(pid, 0)
        except (OSError, ValueError):
            return False
        return os.path.exists(os.path.join(self.relay_dir, "req"))

    def op_skill_hello(self, req):
        # "many": this helper takes skill_many, so Bifrost may send a batch.
        return {"line": "AGRELAY up" if self._helper_up() else "AGRELAY down",
                "many": True}

    def op_skill_many(self, req):
        """Several ag_rq lines in one exchange, one after another, each as
        op_skill sends it (the helper checked before each); the answers in
        order. It stops at the first line that fails: its answer says why,
        whether that line may have reached Virtuoso ("sent"), and carries the
        answers before it ("texts"). The lines after it were not sent."""
        texts = []
        for line in req.get("lines") or []:
            answer = self.op_skill({"line": line, "timeout": req.get("timeout", 90)})
            if "text" not in answer:
                answer["texts"] = texts
                return answer
            texts.append(answer["text"])
        return {"texts": texts}

    def op_skill(self, req):
        """One ag_rq line through the SKILL relay's pipes, as ag_relay.sh bridge does."""
        timeout = float(req.get("timeout", 90))
        deadline = time.time() + timeout
        req_path = os.path.join(self.relay_dir, "req")
        resp_path = os.path.join(self.relay_dir, "resp")
        if not self._helper_up():
            return {"error": "the SKILL relay helper is not running", "sent": False}
        # The answer pipe is opened first, without waiting: the helper's write
        # end then opens at once, and nothing is left blocked if no answer comes.
        resp = os.open(resp_path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            # The helper opens req afresh for each line; wait for it to be there.
            wait_until = time.time() + min(timeout, 10.0)
            while True:
                try:
                    fd = os.open(req_path, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError as exc:
                    if exc.errno != errno.ENXIO or time.time() > wait_until:
                        return {"error": "the SKILL relay helper is not reading",
                                "sent": False}
                    time.sleep(0.005)
            try:
                flags = fcntl.fcntl(fd, fcntl.F_GETFL)
                fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
                data = (req["line"] + "\n").encode("utf-8")
                while data:
                    data = data[os.write(fd, data):]
            finally:
                os.close(fd)
            out = b""
            while True:
                left = deadline - time.time()
                if left <= 0:
                    return {"error": "no answer from Virtuoso in time", "sent": True}
                ready, _, _ = select.select([resp], [], [], left)
                if not ready:
                    continue
                try:
                    chunk = os.read(resp, 1 << 16)
                except BlockingIOError:
                    continue
                if not chunk:                   # the helper closed it: the whole answer
                    break
                out += chunk
        finally:
            os.close(resp)
        return {"text": out.decode("utf-8", "replace")}

    def op_stop(self, req):
        self.stopping = True
        return {"ok": True}

    # -- one connection ----------------------------------------------------
    def serve(self, conn, token):
        conn.settimeout(AUTH_SECONDS)
        try:
            first = frame_in(conn)
        except Exception:                       # noqa: BLE001
            return False
        if first.get("op") != "auth" or not hmac.compare_digest(
                str(first.get("token", "")).encode(), token.encode()):
            return False
        frame_out(conn, {"ok": True})
        try:
            os.remove(self.hello)               # Bifrost has it; nobody else needs it
        except OSError:
            pass
        self.last = time.time()
        conn.settimeout(60.0)                   # a frame that stops arriving ends the connection
        while not self.stopping:
            ready, _, _ = select.select([conn], [], [], 1.0)
            if not ready and not conn.pending():
                if self.expired():
                    return True
                continue
            try:
                req = frame_in(conn)
            except (EOFError, OSError, ValueError):
                return True
            self.last = time.time()
            op = getattr(self, "op_" + str(req.get("op")), None)
            try:
                answer = op(req) if op else {"error": "unknown op"}
            except Exception as exc:            # noqa: BLE001
                answer = {"error": "%s: %s" % (type(exc).__name__, exc)}
            try:
                frame_out(conn, answer)
            except OSError:
                return True
            if self.expired():
                return True
        return True


def make_certificate(directory):
    key, crt = os.path.join(directory, "tcp.key"), os.path.join(directory, "tcp.crt")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=bifrost-relay", "-keyout", key, "-out", crt],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    with open(crt) as fh:
        der = ssl.PEM_cert_to_DER_cert(fh.read())
    return key, crt, hashlib.sha256(der).hexdigest()


def main():
    ap = argparse.ArgumentParser(description="Bifrost's TCP relay (see the docstring)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--dir", default="~/.bifrost")
    ap.add_argument("--relay-dir",
                    default=os.environ.get("AG_RELAY_DIR", "~/.bifrost/relay"))
    ap.add_argument("--idle", type=float, default=600.0)
    ap.add_argument("--life", type=float, default=8 * 3600.0)
    args = ap.parse_args()
    os.umask(0o077)
    relay = Relay(args)
    os.makedirs(relay.dir, exist_ok=True)
    token = secrets.token_hex(16)               # 128 bits, made here, never typed
    key, crt, fingerprint = make_certificate(relay.dir)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    context.load_cert_chain(crt, key)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((args.bind, args.port))
    sock.listen(1)
    sock.settimeout(1.0)
    port = sock.getsockname()[1]
    with open(os.path.join(relay.dir, "tcp.pid"), "w") as fh:
        fh.write("%d\n" % os.getpid())
    fd = os.open(relay.hello, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("AGTCP %d %s %s\n" % (port, fingerprint, token))
    signal.signal(signal.SIGTERM, lambda *_: setattr(relay, "stopping", True))
    try:
        while not relay.stopping and not relay.expired():
            try:
                raw, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError as exc:              # interrupted by the stop signal
                if exc.errno == errno.EINTR:
                    continue
                raise
            try:
                # Nagle's algorithm held the tail of an answer (a TLS record
                # after the first) until the client acknowledged the first,
                # and the client delays that: answers of 20 to 70 kB waited
                # about 40 ms each. Every frame is a whole request or answer.
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                raw.settimeout(AUTH_SECONDS)
                conn = context.wrap_socket(raw, server_side=True)
            except (ssl.SSLError, OSError):
                raw.close()
                relay.failures += 1
                if relay.failures >= 3:
                    break
                continue
            ok = relay.serve(conn, token)
            try:
                conn.close()
            except OSError:
                pass
            if not ok:
                relay.failures += 1
                if relay.failures >= 3:
                    break
    finally:
        sock.close()
        for name in ("tcp.key", "tcp.crt", "tcp.hello", "tcp.pid"):
            try:
                os.remove(os.path.join(relay.dir, name))
            except OSError:
                pass


if __name__ == "__main__":
    main()
