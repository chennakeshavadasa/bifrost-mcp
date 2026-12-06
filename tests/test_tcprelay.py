"""The TCP relay: the real ag_tcp.py, started here, talked to by the real client.

Only the address differs from a design server: it listens on 127.0.0.1. The
certificate, the token, the frames, the limits and the SKILL pipes are all
real; Virtuoso is the stand-in the SKILL relay tests use.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fake_ciw import FakeVirtuoso
from test_relay import StandIn

from bifrost_mcp import relay as relay_mod
from bifrost_mcp.ciw import Ciw
from bifrost_mcp.config import Config
from bifrost_mcp.guard import Guard
from bifrost_mcp.tcprelay import TcpRelayLink, TcpUnavailable

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "skill" / "ag_tcp.py"


class Server:
    def __init__(self, home: Path, *, idle: float = 60.0) -> None:
        self.home = home
        self.proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--bind", "127.0.0.1", "--port", "0",
             "--dir", str(home), "--relay-dir", str(home / "relay"), "--idle", str(idle)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        hello = home / "tcp.hello"
        for _ in range(200):
            if hello.exists() and hello.stat().st_size:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"ag_tcp.py did not start: {self.proc.stdout.read()!r}")
        self.mode = hello.stat().st_mode & 0o777
        tag, port, self.fingerprint, self.token = hello.read_text().split()
        assert tag == "AGTCP"
        self.port = int(port)

    def link(self) -> TcpRelayLink:
        link = TcpRelayLink(Config(), Guard(Config()))
        link.connect("127.0.0.1", self.port, self.fingerprint, self.token)
        return link

    def ended(self, within: float = 10.0) -> bool:
        try:
            self.proc.wait(timeout=within)
        except subprocess.TimeoutExpired:
            return False
        return True

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path / "home")
    yield s
    s.stop()


def test_the_token_is_private_and_gone_once_bifrost_has_logged_in(server) -> None:
    assert oct(server.mode) == "0o600" and len(server.token) == 32     # 128 bits
    link = server.link()
    assert not (server.home / "tcp.hello").exists()
    assert oct((server.home / "tcp.key").stat().st_mode & 0o777) == "0o600"
    link.stop()
    assert server.ended()
    for name in ("tcp.key", "tcp.crt", "tcp.pid"):             # nothing left behind
        assert not (server.home / name).exists()


def test_commands_reads_and_verified_writes(server, tmp_path) -> None:
    link = server.link()
    out = link.run("echo hello; echo oops >&2; exit 3", timeout_s=10)
    assert out.exit_code == 3 and out.stdout == "hello\noops\n"
    data = os.urandom(300_000)
    target = str(tmp_path / "sub" / "blob.bin")
    put = link.put_file(data, target)
    assert put["verified"] and put["transport"] == "tcp" and put["bytes"] == len(data)
    assert Path(target).read_bytes() == data
    assert link.read_file(target) == data
    slow = link.run("sleep 5; echo never", timeout_s=1)              # killed, not waited for
    assert slow.exit_code == 124 and "[timed out]" in slow.stdout
    assert link.probe().available
    link.close()


def test_the_guards_apply_over_tcp_too(server) -> None:
    from bifrost_mcp.errors import PolicyViolation
    link = server.link()
    with pytest.raises(PolicyViolation):
        link.run("rm -rf /tmp/x")
    link.close()


def test_another_certificate_is_refused(server) -> None:
    link = TcpRelayLink(Config(), Guard(Config()))
    with pytest.raises(TcpUnavailable, match="not the one the relay made"):
        link.connect("127.0.0.1", server.port, "0" * 64, server.token)
    assert not link.running


def test_three_wrong_tokens_end_the_relay(server) -> None:
    for _ in range(3):
        link = TcpRelayLink(Config(), Guard(Config()))
        with pytest.raises((TcpUnavailable, OSError, EOFError)):
            link.connect("127.0.0.1", server.port, server.fingerprint, "f" * 32)
    assert server.ended()
    with pytest.raises(OSError):                                     # nothing listens now
        socket.create_connection(("127.0.0.1", server.port), timeout=2).close()


def test_plain_tcp_without_tls_is_dropped(server) -> None:
    raw = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    raw.sendall(b'\x00\x00\x00\x10{"op": "ping"}  ')
    raw.settimeout(8)
    try:
        answer = raw.recv(100)
    except ConnectionResetError:                                   # reset: refused too
        answer = b""
    assert answer == b""                                           # no answer, ever
    raw.close()


def test_an_idle_relay_ends_itself(tmp_path) -> None:
    s = Server(tmp_path / "home", idle=1.0)
    try:
        link = s.link()
        assert s.ended(within=10.0)
        assert link.probe().available is False
    finally:
        s.stop()


def test_skill_goes_through_the_same_pipes_as_over_ssh(server) -> None:
    stand_in = StandIn(server.home / "relay", FakeVirtuoso())
    try:
        link = server.link()
        relay = relay_mod.SkillRelay()
        relay.attach(link.skill_stream(), "tcp")
        line = Ciw.__new__(Ciw).build_call('ag_getSch("demo_lib" "ota")', "ab12")
        reply = relay.call(line, "ab12", timeout_s=10)
        assert reply.status == "OK" and len(reply.lines) == len(stand_in.virtuoso.netlist())
        assert stand_in.requests == [line]
        for tok in ("cd34", "ef56", "0a1b"):
            assert relay.call(Ciw.__new__(Ciw).build_call("ag_ping()", tok), tok,
                              timeout_s=10).status == "OK"
        stand_in.stop()                                          # Virtuoso's helper goes
        with pytest.raises(relay_mod.RelayDown) as down:
            relay.call(Ciw.__new__(Ciw).build_call("ag_ping()", "9999"), "9999",
                       timeout_s=5)
        assert down.value.sent is False                          # never reached it: typed
        link.close()
    finally:
        stand_in.stop()


def test_the_client_never_runs_with_tls_verification_from_a_ca() -> None:
    """The check is the pinned fingerprint, compared by hand after the handshake."""
    text = (REPO / "server" / "src" / "bifrost_mcp" / "tcprelay.py").read_text()
    assert "hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()" in text
    assert "if got != fingerprint.strip().lower():" in text


def test_the_packaged_copy_is_the_script() -> None:
    packaged = REPO / "server" / "src" / "bifrost_mcp" / "skill" / "ag_tcp.py"
    assert packaged.read_bytes() == SCRIPT.read_bytes()


def test_neither_end_holds_a_frame_back_for_an_acknowledgement(server) -> None:
    """Nagle's algorithm on: an answer of 20 to 70 kB went out as a first TLS
    record and a tail held until the first was acknowledged, which the client
    delays, so each such answer waited about 40 ms (benchmark/tasks)."""
    link = server.link()
    assert link.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
    assert "raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)" in SCRIPT.read_text()
    link.close()


def test_a_batch_over_tcp_goes_in_one_exchange(server) -> None:
    stand_in = StandIn(server.home / "relay", FakeVirtuoso())
    try:
        link = server.link()
        stream = link.skill_stream()
        assert stream.pipelines                       # this helper takes skill_many
        relay = relay_mod.SkillRelay()
        relay.attach(stream, "tcp")
        toks = [f"{i:04x}" for i in range(20)]
        calls = [(Ciw.__new__(Ciw).build_call("ag_ping()", t), t) for t in toks]
        before = link.calls
        replies = relay.call_many(calls, timeout_s=10)
        assert [r.token for r in replies] == toks and {r.status for r in replies} == {"OK"}
        assert link.calls - before == 1
        assert stand_in.requests == [line for line, _ in calls]
        assert relay.call(*calls[0], timeout_s=10).status == "OK"    # one call still works
        link.close()
    finally:
        stand_in.stop()


class _Link:
    """The TCP relay as the stream sees it: a hello, then scripted answers."""
    running = True

    def __init__(self, hello: dict, answers: list[dict]) -> None:
        self.hello, self.answers, self.requests = hello, list(answers), []

    def call(self, request: dict, *, timeout_s: float) -> dict:
        self.requests.append(request)
        if request["op"] == "skill_hello":
            return self.hello
        answer = self.answers.pop(0)
        if "error" in answer:
            raise TcpUnavailable(f"the relay could not do it: {answer['error']}", answer)
        return answer


def _answer(tok: str) -> str:
    return f"AGRS {tok} OK 1\nt\nAGEND {tok}\n"


def _calls(n: int) -> list[tuple[str, str]]:
    toks = [f"{i + 1:04x}" for i in range(n)]
    return [(Ciw.__new__(Ciw).build_call("ag_ping()", t), t) for t in toks]


def test_an_older_helper_gets_a_batch_one_line_at_a_time() -> None:
    from bifrost_mcp.tcprelay import FrameSkillStream
    calls = _calls(3)
    link = _Link({"line": "AGRELAY up"}, [{"text": _answer(t)} for _, t in calls])
    stream = FrameSkillStream(link)
    assert not stream.pipelines
    relay = relay_mod.SkillRelay()
    relay.attach(stream, "tcp")
    assert [r.token for r in relay.call_many(calls, timeout_s=1)] == [t for _, t in calls]
    assert [r["op"] for r in link.requests] == ["skill_hello", "skill", "skill", "skill"]


@pytest.mark.parametrize("sent, says", [(False, "did not run"), (True, "may have run")])
def test_a_batch_over_tcp_that_stops_part_way(sent, says) -> None:
    """The answers that came back are kept; the call that failed, and whether
    it may have run, are said as over SSH."""
    from bifrost_mcp.tcprelay import FrameSkillStream
    calls = _calls(4)
    stopped = {"error": "no answer from Virtuoso in time" if sent else
               "the SKILL relay helper is not running", "sent": sent,
               "texts": [_answer(calls[0][1]), _answer(calls[1][1])]}
    link = _Link({"line": "AGRELAY up", "many": True}, [stopped])
    relay = relay_mod.SkillRelay()
    relay.attach(FrameSkillStream(link), "tcp")
    with pytest.raises(relay_mod.RelayDown, match=says) as got:
        relay.call_many(calls, timeout_s=1)
    assert [r.token for r in got.value.done] == [calls[0][1], calls[1][1]]
    assert got.value.sent is sent
    assert [r["op"] for r in link.requests] == ["skill_hello", "skill_many"]
