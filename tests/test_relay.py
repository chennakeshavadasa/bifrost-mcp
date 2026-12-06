"""The SKILL relay: SKILL over SSH with nothing listening on the design server.

There is no Virtuoso here, so a stand-in plays its part: it starts the real
ag_relay.sh serve as its child (as ag_relayStart does with ipcBeginProcess),
reads requests from the child's output and answers on its input the way
agent.il's ag_relayReply does, evaluating each ag_rq line with the fake
Virtuoso the CIW tests use. The bridge is the real ag_relay.sh bridge,
started locally instead of over SSH. So the pipes, the framing, the timeouts
and the fallback to typing are all real; only Virtuoso is not.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fake_ciw import FakeVirtuoso
from test_ciw import build

from bifrost_mcp import relay as relay_mod
from bifrost_mcp.errors import SkillError

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "skill" / "ag_relay.sh"
AGENT_IL = (REPO / "skill" / "agent.il").read_text()


class StandIn:
    """Virtuoso's side: ag_relay.sh serve as a child, answered like ag_relayReply."""

    def __init__(self, relay_dir: Path, virtuoso: FakeVirtuoso) -> None:
        self.env = {**os.environ, "AG_RELAY_DIR": str(relay_dir)}
        self.dir = relay_dir
        self.virtuoso = virtuoso
        self.requests: list[str] = []
        self.silent = False             # Virtuoso busy: the line arrives, no answer
        self.child = subprocess.Popen(["sh", str(SCRIPT), "serve"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, env=self.env)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.serving():
                return
            time.sleep(0.05)
        raise AssertionError("ag_relay.sh serve did not make its pipes")

    def serving(self) -> bool:
        """Whether serve.pid names this child and its pipes are there (an older
        serve's, in the same directory, are not this one's)."""
        try:
            pid = (self.dir / "serve.pid").read_text().strip()
        except OSError:
            return False
        return pid == str(self.child.pid) and all(
            (self.dir / name).is_fifo() for name in ("req", "resp"))

    def _loop(self) -> None:
        for raw in self.child.stdout:
            line = raw.decode().rstrip("\n")
            self.requests.append(line)
            if self.silent:
                continue
            if line.startswith("ag_rq("):
                self.virtuoso.feed(line)
                lines, status = self.virtuoso.lines, self.virtuoso.status
            else:
                lines, status = ["relay: refused a line that is not an ag_rq call"], "ERR"
            tok = self.virtuoso.token
            reply = f"AGRS {tok} {status} {len(lines)}\n" + "".join(f"{x}\n" for x in lines)
            reply += f"AGEND {tok}\n"
            try:
                self.child.stdin.write(reply.encode())
                self.child.stdin.flush()
            except BrokenPipeError:
                return

    def bridge(self) -> relay_mod.ProcessStream:
        return relay_mod.ProcessStream(["sh", str(SCRIPT), "bridge"], env=self.env)

    def stop(self) -> None:
        self.child.kill()
        self.child.wait()


@pytest.fixture
def stand_in(tmp_path):
    s = StandIn(tmp_path / "relay", FakeVirtuoso())
    yield s
    s.stop()


def test_a_call_goes_through_the_pipes_and_comes_back_whole(stand_in) -> None:
    relay = relay_mod.SkillRelay()
    relay.attach(stand_in.bridge(), "test")
    from bifrost_mcp.ciw import Ciw
    line = Ciw.__new__(Ciw).build_call('ag_getSch("demo_lib" "ota")', "ab12")
    reply = relay.call(line, "ab12", timeout_s=10)
    assert reply.status == "OK" and reply.lines[0].startswith("SCH ")
    assert len(reply.lines) == len(stand_in.virtuoso.netlist())
    assert stand_in.requests == [line]                        # exactly the line, unchanged
    for _ in range(5):                                        # the channel stays open
        assert relay.call(Ciw.__new__(Ciw).build_call("ag_ping()", "cd34"), "cd34",
                          timeout_s=10).status == "OK"
    assert relay.calls == 6 and relay.failures == 0
    relay.close()


def test_the_ciw_uses_the_relay_and_types_nothing(stand_in, tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    stand_in.virtuoso = virtuoso
    typed: list[str] = []
    original = ciw.link.type_line
    ciw.link.type_line = lambda text, **kw: (typed.append(text), original(text, **kw))[1]
    ciw.relay = relay_mod.SkillRelay()
    ciw.relay.attach(stand_in.bridge(), "test")
    result = ciw.run("ag_ping()")
    assert result.source == "relay(test)" and result.ok and result.pages == 1
    assert typed == [] and virtuoso.calls == ["ag_ping()"]
    ciw.relay.close()


def test_a_corrupted_call_is_refused_through_the_relay_too(stand_in, tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    stand_in.virtuoso = virtuoso
    ciw.relay = relay_mod.SkillRelay()
    ciw.relay.attach(stand_in.bridge(), "test")
    real = ciw.build_call

    def corrupt(expr, token):                     # a wrong checksum: Virtuoso must refuse
        return re.sub(r'" \d+ ', '" 1 ', real(expr, token), count=1)
    ciw.build_call = corrupt
    with pytest.raises(SkillError, match="checksum"):
        ciw.run("ag_ping()")
    ciw.relay.close()


def test_when_the_helper_goes_calls_are_typed_again(stand_in, tmp_path) -> None:
    ciw, virtuoso, _, _ = build(tmp_path)
    stand_in.virtuoso = virtuoso
    ciw.relay = relay_mod.SkillRelay()
    ciw.relay.attach(stand_in.bridge(), "test")
    stand_in.stop()                                   # Virtuoso's helper is gone
    result = ciw.run("ag_ping()", timeout_s=2.0)
    assert result.source != "relay(test)" and result.ok   # typed, and still answered
    assert ciw.relay.ready is False and ciw.relay.failures == 1


def test_the_bridge_says_so_when_the_helper_is_not_running(tmp_path) -> None:
    env = {**os.environ, "AG_RELAY_DIR": str(tmp_path / "none")}
    relay = relay_mod.SkillRelay()
    with pytest.raises(relay_mod.RelayDown, match="not running"):
        relay.attach(relay_mod.ProcessStream(["sh", str(SCRIPT), "bridge"], env=env), "test")


def test_the_pipes_are_only_this_accounts(stand_in) -> None:
    assert oct(stand_in.dir.stat().st_mode & 0o777) == "0o700"
    for name in ("req", "resp"):
        st = (stand_in.dir / name).stat()
        assert oct(st.st_mode & 0o777) == "0o600"


def test_an_old_helper_stopping_leaves_a_newer_ones_pipes(tmp_path) -> None:
    # Two Virtuosos of one account: the second one's serve makes the pipes
    # anew. The first one's, stopped later (its trap, or its watcher once that
    # Virtuoso has gone), must not take them away from the second.
    old = StandIn(tmp_path / "relay", FakeVirtuoso())
    new = StandIn(tmp_path / "relay", FakeVirtuoso())
    try:
        old.child.terminate()
        old.child.wait(timeout=5)
        assert new.serving()
        relay = relay_mod.SkillRelay()
        relay.attach(new.bridge(), "test")
        from bifrost_mcp.ciw import Ciw
        line = Ciw.__new__(Ciw).build_call("ag_ping()", "ef56")
        assert relay.call(line, "ef56", timeout_s=10).status == "OK"
        assert new.requests == [line] and old.requests == []
        relay.close()
    finally:
        old.stop()
        new.stop()


def _children(pid: int) -> list[int]:
    """The processes whose parent is pid, from /proc."""
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            if int(stat.rsplit(")", 1)[1].split()[1]) == pid:
                found.append(int(entry.name))
    return found


def _running(pid: int) -> bool:
    """Whether pid is a process that has not ended (gone, or a zombie)."""
    try:
        return (Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z")
    except OSError:
        return False


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="reads the process table")
def test_the_watcher_ends_with_its_helper(stand_in) -> None:
    # serve watches Virtuoso from a subshell that looks every 5 s. Killed
    # outright (no trap runs), serve must not leave it behind to wait for
    # Virtuoso and then signal serve's number, which another process may
    # have taken by then. The watcher's sleeps are cut short, not waited for.
    deadline = time.monotonic() + 5
    while not (watchers := _children(stand_in.child.pid)) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(watchers) == 1
    stand_in.stop()
    deadline = time.monotonic() + 5
    while _running(watchers[0]) and time.monotonic() < deadline:
        for sleeper in _children(watchers[0]):
            try:
                if Path(f"/proc/{sleeper}/comm").read_text().strip() == "sleep":
                    os.kill(sleeper, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.05)
    assert not _running(watchers[0])


# ------------------------------------------------------------- agent.il's half
def test_agent_il_answers_in_the_format_the_client_reads() -> None:
    header = re.search(r'sprintf\(nil "(AGRS [^"]*)\\n"', AGENT_IL).group(1)
    end = re.search(r'sprintf\(nil "(AGEND [^"]*)\\n"', AGENT_IL).group(1)
    assert relay_mod.HEADER_RE.match(header.replace("%s", "ab12", 1).replace("%s", "OK", 1)
                                     .replace("%d", "3"))
    assert relay_mod.END_RE.match(end.replace("%s", "ab12"))


def test_agent_il_evaluates_only_ag_rq_lines_and_through_ag_rq() -> None:
    body = AGENT_IL[AGENT_IL.index("procedure( ag_relayServe("):]
    body = body[:body.index("\nprocedure(", 1)]
    assert 'substring(line 1 6) == "ag_rq("' in body and "evalstring(line)" in body
    assert "refused a line that is not an ag_rq call" in body
    emit = AGENT_IL[AGENT_IL.index("procedure( ag_emit("):]
    assert "ag_status = status" in emit[:emit.index("\nprocedure(", 1)]


def test_nothing_listens() -> None:
    text = SCRIPT.read_text() + AGENT_IL[AGENT_IL.index(";; ---------------------------------"
                                                       "--------------------------------- relay"):]
    # Code only: the comments say what is not there, and may name it.
    script = "\n".join(line for line in text.splitlines()
                       if not line.strip().startswith(("#", ";")))
    for word in ("socket", "listen", "nc ", "netcat", "socat", "ipcBeginProcess(cmd \"localhost"):
        assert word not in script
    assert "mkfifo -m 600" in script and "chmod 700" in script


def test_a_call_whose_answer_is_lost_is_not_typed_again(stand_in, tmp_path) -> None:
    """It reached Virtuoso and may have run: typing it again could repeat a change."""
    ciw, virtuoso, _, _ = build(tmp_path)
    stand_in.virtuoso = virtuoso
    typed: list[str] = []
    original = ciw.link.type_line
    ciw.link.type_line = lambda text, **kw: (typed.append(text), original(text, **kw))[1]
    ciw.relay = relay_mod.SkillRelay()
    ciw.relay.attach(stand_in.bridge(), "test")
    stand_in.silent = True
    with pytest.raises(relay_mod.RelayLost, match="may have run"):
        ciw.run("ag_ping()", timeout_s=1.5)
    assert typed == [] and len(stand_in.requests) == 1        # delivered once, typed never
    assert ciw.relay.ready is False
    ciw.relay.close()


class _ManyLines:
    """A Virtuoso whose answer to lines<N>() is N numbered lines of 106 characters."""

    def __init__(self) -> None:
        self.token, self.status, self.lines = "", "OK", []

    def feed(self, line: str) -> None:
        self.token = re.match(r'ag_rq\("([^"]*)"', line).group(1)
        n = int(re.search(r"lines(\d+)", line).group(1))
        self.lines = [f"{i:06d}" + "x" * 100 for i in range(n)]


def test_long_answers_come_back_whole_and_in_step(tmp_path) -> None:
    """Over 32 lines the helper copies with head, in blocks; under, with read.

    Either way every line arrives once, in order, and the next answer starts
    exactly where this one ended."""
    from bifrost_mcp.ciw import Ciw
    stand_in = StandIn(tmp_path / "relay", _ManyLines())
    try:
        relay = relay_mod.SkillRelay()
        relay.attach(stand_in.bridge(), "test")
        for n, tok in ((20_000, "ab12"), (3, "cd34"), (33, "ef56"), (32, "0a1b"),
                       (0, "9f9f"), (5_000, "1234"), (1, "5678")):
            line = Ciw.__new__(Ciw).build_call(f"lines{n}()", tok)
            reply = relay.call(line, tok, timeout_s=30)
            assert reply.status == "OK" and reply.token == tok
            assert reply.lines == [f"{i:06d}" + "x" * 100 for i in range(n)]
        assert relay.calls == 7 and relay.failures == 0
        relay.close()
    finally:
        stand_in.stop()


class _Uncounted(StandIn):
    """A Virtuoso whose answer header does not count its lines."""

    def _loop(self) -> None:
        for raw in self.child.stdout:
            tok = re.match(r'ag_rq\("([^"]*)"', raw.decode()).group(1)
            reply = (f"AGRS {tok} OK many\n" + "".join(f"{i:04d}\n" for i in range(100))
                     + f"AGEND {tok}\n")
            self.child.stdin.write(reply.encode())
            self.child.stdin.flush()


def test_an_answer_without_a_line_count_still_comes_back_whole(tmp_path) -> None:
    """Both ends gather a short answer and write it at once; one that does
    not count its lines is passed on as it comes, and stays in step."""
    from bifrost_mcp.ciw import Ciw
    stand_in = _Uncounted(tmp_path / "relay", None)
    try:
        stream = stand_in.bridge()
        assert stream.readline(10) == "AGRELAY up"
        for tok in ("ab12", "cd34"):
            stream.send(Ciw.__new__(Ciw).build_call("x()", tok) + "\n")
            got = [stream.readline(10) for _ in range(102)]
            assert got[0] == f"AGRS {tok} OK many" and got[-1] == f"AGEND {tok}"
            assert got[1:-1] == [f"{i:04d}" for i in range(100)]
        stream.close()
    finally:
        stand_in.stop()


# ------------------------------------------------------------ several at once
def _batch(n: int, code: str = "ag_ping()") -> tuple[list[tuple[str, str]], list[str]]:
    from bifrost_mcp.ciw import Ciw
    toks = [f"{i:04x}" for i in range(n)]
    return [(Ciw.__new__(Ciw).build_call(code, t), t) for t in toks], toks


def test_a_batch_goes_through_the_pipes_and_comes_back_in_order(stand_in) -> None:
    """Fifty calls written back to back: each reaches Virtuoso once, in order,
    and each answer carries its own call's token."""
    from bifrost_mcp.ciw import Ciw
    relay = relay_mod.SkillRelay()
    relay.attach(stand_in.bridge(), "test")
    calls, toks = _batch(50)
    replies = relay.call_many(calls, timeout_s=10)
    assert [r.token for r in replies] == toks and {r.status for r in replies} == {"OK"}
    assert stand_in.requests == [line for line, _ in calls]
    assert relay.calls == 50 and relay.failures == 0
    line = Ciw.__new__(Ciw).build_call("ag_ping()", "beef")     # the channel stays open
    assert relay.call(line, "beef", timeout_s=10).status == "OK"
    relay.close()


def test_a_batch_of_long_and_short_answers_stays_in_step(tmp_path) -> None:
    """Answers of 20,000 lines and of none, one after another in one batch:
    every line arrives once, in order, under its own call."""
    from bifrost_mcp.ciw import Ciw
    stand_in = StandIn(tmp_path / "relay", _ManyLines())
    try:
        relay = relay_mod.SkillRelay()
        relay.attach(stand_in.bridge(), "test")
        sizes = (20_000, 3, 33, 32, 0, 5_000, 1)
        toks = [f"b{i:03x}" for i in range(len(sizes))]
        calls = [(Ciw.__new__(Ciw).build_call(f"lines{n}()", tok), tok)
                 for n, tok in zip(sizes, toks)]
        replies = relay.call_many(calls, timeout_s=30)
        for n, tok, reply in zip(sizes, toks, replies):
            assert reply.token == tok and reply.status == "OK"
            assert reply.lines == [f"{i:06d}" + "x" * 100 for i in range(n)]
        relay.close()
    finally:
        stand_in.stop()


class _Script(relay_mod.Stream):
    """A bridge played from a script: what it prints for each line it is
    given, in order (None: nothing). Records each write and the most lines
    ever written and not yet answered."""

    pipelines = True

    def __init__(self, answers) -> None:
        self.answers, self.writes, self.out = list(answers), [], ["AGRELAY up"]
        self.fail_on_write: int | None = None
        self.written = self.answered = self.peak = 0

    def send(self, text: str) -> None:
        if self.fail_on_write == len(self.writes):
            raise relay_mod.NotSent("the SSH channel to the bridge is closed")
        self.writes.append(text)
        self.written += text.count("\n")
        self.peak = max(self.peak, self.written - self.answered)
        for _ in range(text.count("\n")):
            said = self.answers.pop(0) if self.answers else None
            self.out.extend(said or [])

    def readline(self, timeout_s: float) -> str | None:
        if not self.out:
            raise TimeoutError("no answer from the relay in time")
        line = self.out.pop(0)
        self.answered += line.startswith("AGEND")
        return line

    def close(self) -> None:
        pass


def _ok(tok: str) -> list[str]:
    return [f"AGRS {tok} OK 1", "t", f"AGEND {tok}"]


def _attached(stream: _Script) -> relay_mod.SkillRelay:
    relay = relay_mod.SkillRelay()
    relay.attach(stream, "test")
    return relay


def test_a_batch_writes_its_first_line_alone_then_the_rest_at_once() -> None:
    """The first line alone, so that a stream failing at once has sent no
    line whole; then everything that fits, before any answer is read."""
    calls, toks = _batch(20)
    stream = _Script([_ok(t) for t in toks])
    replies = _attached(stream).call_many(calls, timeout_s=1)
    assert [r.token for r in replies] == toks
    assert [w.count("\n") for w in stream.writes] == [1, 19]


def test_a_batch_keeps_no_more_than_the_window_on_the_wire(monkeypatch) -> None:
    """Writing must never wait on answers this side has not read yet."""
    calls, toks = _batch(40)
    monkeypatch.setattr(relay_mod, "MAX_IN_FLIGHT", 5 * min(len(c) + 1 for c, _ in calls))
    stream = _Script([_ok(t) for t in toks])
    replies = _attached(stream).call_many(calls, timeout_s=1)
    assert [r.token for r in replies] == toks
    assert stream.peak <= 5 and len(stream.writes) > 8


def test_a_batch_stops_where_the_bridge_found_the_helper_gone() -> None:
    """The bridge checks the helper before each line and stops there: the
    calls after the last answer did not run."""
    calls, toks = _batch(5)
    stream = _Script([_ok(toks[0]), _ok(toks[1]), ["AGRELAY down"]])
    relay = _attached(stream)
    with pytest.raises(relay_mod.RelayDown, match="did not run") as got:
        relay.call_many(calls, timeout_s=1)
    assert got.value.sent is False and [r.token for r in got.value.done] == toks[:2]
    assert relay.ready is False and relay.calls == 2 and relay.failures == 1


def test_a_batch_that_loses_an_answer_says_the_rest_may_have_run() -> None:
    calls, toks = _batch(5)
    stream = _Script([_ok(toks[0]), _ok(toks[1]), None])
    relay = _attached(stream)
    with pytest.raises(relay_mod.RelayDown, match="may have run") as got:
        relay.call_many(calls, timeout_s=1)
    assert got.value.sent is True and [r.token for r in got.value.done] == toks[:2]
    assert relay.ready is False


@pytest.mark.parametrize("write, sent", [(0, False), (1, True)])
def test_a_batch_whose_stream_fails_says_whether_anything_left(write, sent) -> None:
    """Failing on the first write, the first line on its own: nothing left
    whole. Failing on the second: the first line was on its way."""
    calls, toks = _batch(5)
    stream = _Script([_ok(t) for t in toks])
    stream.fail_on_write = write
    with pytest.raises(relay_mod.RelayDown) as got:
        _attached(stream).call_many(calls, timeout_s=1)
    assert got.value.sent is sent and list(got.value.done) == []


def test_an_answer_out_of_step_stops_a_batch() -> None:
    calls, toks = _batch(3)
    stream = _Script([_ok(toks[0]), _ok("ffff"), _ok(toks[2])])
    relay = _attached(stream)
    with pytest.raises(relay_mod.RelayDown, match="out of step") as got:
        relay.call_many(calls, timeout_s=1)
    assert got.value.sent is True and [r.token for r in got.value.done] == toks[:1]
    assert relay.ready is False


def test_a_stream_that_cannot_pipeline_gets_one_line_at_a_time() -> None:
    """The TCP relay makes one request of each line it is given: a batch over
    it waits for each answer before the next line."""
    calls, toks = _batch(6)
    stream = _Script([_ok(t) for t in toks])
    stream.pipelines = False
    replies = _attached(stream).call_many(calls, timeout_s=1)
    assert [r.token for r in replies] == toks
    assert [w.count("\n") for w in stream.writes] == [1] * 6 and stream.peak == 1


def test_the_byte_streams_pipeline_and_the_tcp_relay_only_when_its_helper_says_so() -> None:
    from bifrost_mcp.tcprelay import FrameSkillStream
    assert relay_mod.ChannelStream.pipelines and relay_mod.ProcessStream.pipelines
    assert not FrameSkillStream.pipelines and not relay_mod.Stream.pipelines


def test_the_channel_stream_turns_nagle_off() -> None:
    """Otherwise a batch's second write waits for the first to be acknowledged."""
    import socket

    class Sock:
        options: list = []

        def setsockopt(self, *option) -> None:
            self.options.append(option)

    class Transport:
        sock = Sock()

    class Channel:
        def get_transport(self):
            return Transport()

    relay_mod.ChannelStream(Channel())
    assert Sock.options == [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
    relay_mod.ChannelStream(object())         # no transport (a test double): no error
