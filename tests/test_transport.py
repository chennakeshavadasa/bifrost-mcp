"""Transports: same capabilities, same guarantees, different speed.

The VNC channel exists because some sites close everything else; it is not a
preference. A site that can open SSH should get that speed without a
different tool. What must not vary with the channel is everything that makes
a result checkable -- the PDK boundary, verified writes, and a result that
says which transport produced it.
"""

from __future__ import annotations

import pytest

from bifrost_mcp import clipboard as clip
from bifrost_mcp import sshlink
from bifrost_mcp.config import Config
from bifrost_mcp.errors import PdkBoundaryViolation, RateLimited, StoppedByUser
from bifrost_mcp.guard import Guard
from bifrost_mcp.transport import (
    EXEC,
    READ,
    WRITE,
    Probe,
    RemoteRead,
    Stack,
    TransportError,
)

VNC = Probe("vnc", True, frozenset({EXEC, READ, WRITE}), rank=90)
SSH = Probe("ssh", True, frozenset({EXEC, READ, WRITE}), rank=10)
CLIP = Probe("clipboard", True, frozenset({READ}), rank=30)
DEAD_SSH = Probe("ssh", False, frozenset(), rank=10, note="refused")


def stack(*probes) -> Stack:
    s = Stack()
    for p in probes:
        s.replace(p)
    return s


# ------------------------------------------------------------- selection
def test_the_fastest_working_transport_is_chosen() -> None:
    s = stack(VNC, SSH, CLIP)
    assert s.choose(EXEC).name == "ssh"
    assert s.choose(READ).name == "ssh"
    assert s.choose(WRITE).name == "ssh"


def test_a_read_only_transport_serves_only_reads() -> None:
    s = stack(VNC, CLIP)
    assert s.choose(READ).name == "clipboard"
    assert s.choose(EXEC).name == "vnc"
    assert s.choose(WRITE).name == "vnc"


def test_the_floor_is_always_there() -> None:
    """The whole premise: something works even when everything is closed."""
    s = stack(VNC, DEAD_SSH)
    for capability in (EXEC, READ, WRITE):
        assert s.choose(capability).name == "vnc"


def test_an_unavailable_transport_is_never_chosen() -> None:
    assert stack(VNC, DEAD_SSH).choose(EXEC).name == "vnc"


def test_a_transport_that_failed_is_not_retried_every_call() -> None:
    s = stack(VNC, SSH)
    s.bench("ssh", "connection reset")
    assert s.choose(EXEC).name == "vnc"
    s.unbench("ssh")
    assert s.choose(EXEC).name == "ssh"


def test_replacing_a_probe_does_not_duplicate_it() -> None:
    s = stack(SSH)
    s.replace(DEAD_SSH)
    assert len([p for p in s.probes if p.name == "ssh"]) == 1
    assert s.choose(EXEC) is None


def test_nothing_available_is_reported_rather_than_guessed() -> None:
    assert stack(DEAD_SSH).choose(READ) is None


# ------------------------------------------------------------------ pins
def test_a_pin_is_honoured() -> None:
    s = stack(VNC, SSH)
    s.pin(READ, "vnc")
    assert s.choose(READ).name == "vnc"
    assert s.choose(EXEC).name == "ssh"


def test_unpinning_restores_automatic_choice() -> None:
    s = stack(VNC, SSH)
    s.pin(READ, "vnc")
    s.pin(READ, None)
    assert s.choose(READ).name == "ssh"


def test_a_pin_that_cannot_be_honoured_raises_rather_than_downgrading() -> None:
    """Somebody chose this deliberately.

    A silent fallback would leave them believing a channel is in use when it
    is not, and every result after that is attributed to the wrong thing.
    """
    s = stack(VNC, SSH)
    s.pin(READ, "ssh")
    s.bench("ssh", "host went away")
    with pytest.raises(TransportError, match="failed earlier"):
        s.choose(READ)


def test_pinning_a_transport_that_does_not_exist_is_refused() -> None:
    with pytest.raises(TransportError, match="no transport named"):
        stack(VNC).pin(READ, "carrier pigeon")


def test_pinning_an_unknown_capability_is_refused() -> None:
    with pytest.raises(ValueError):
        stack(VNC).pin("teleport", "vnc")


def test_the_report_says_what_serves_what() -> None:
    s = stack(VNC, SSH, CLIP)
    report = s.report()
    assert report["serving"] == {"exec": "ssh", "read": "ssh", "write": "ssh"}
    assert {t["transport"] for t in report["transports"]} == {"vnc", "ssh", "clipboard"}


# ------------------------------------------------------------ provenance
def test_a_read_says_which_transport_produced_it() -> None:
    read = RemoteRead(b"AGRES\nROW 1\n", "ssh", 0.02)
    assert read.as_dict()["transport"] == "ssh"
    assert read.text.startswith("AGRES")


# ------------------------------------------------------- ssh: host keys
def test_unknown_hosts_are_refused_by_default() -> None:
    """An agent that accepts any key it is offered can be handed a machine."""
    opts = sshlink.host_key_options(sshlink.Target(host="eda1"))
    assert "StrictHostKeyChecking=yes" in opts


def test_trust_on_first_use_still_refuses_a_changed_key() -> None:
    """accept-new, never "no". A new host is a choice; a changed key is not."""
    opts = sshlink.host_key_options(
        sshlink.Target(host="eda1", trust_on_first_use=True))
    assert "StrictHostKeyChecking=accept-new" in opts
    assert "StrictHostKeyChecking=no" not in opts


def test_a_known_hosts_file_is_passed_through_quoted() -> None:
    opts = sshlink.host_key_options(
        sshlink.Target(host="eda1", known_hosts="/home/a b/known"))
    assert any("UserKnownHostsFile=" in o for o in opts)
    assert any("'/home/a b/known'" in o for o in opts)


# ------------------------------------------------------------ ssh: argv
def test_the_command_is_one_argument_however_it_is_spelled() -> None:
    """A path with a space must not become three arguments on the far side."""
    argv = sshlink.ssh_argv(sshlink.Target(host="eda1", user="cad"),
                            "cat '/proj/my runs/sim.log'")
    assert argv[-1] == "cat '/proj/my runs/sim.log'"
    assert argv[-2] == "cad@eda1"


def test_batch_mode_is_always_on() -> None:
    """Without it a missing key becomes a prompt nobody is there to answer."""
    argv = sshlink.ssh_argv(sshlink.Target(host="eda1"), "true")
    assert "BatchMode=yes" in argv


def test_a_workdir_is_quoted_into_the_command() -> None:
    argv = sshlink.ssh_argv(sshlink.Target(host="eda1"), "ls",
                            workdir="/proj/a b")
    assert argv[-1] == "cd '/proj/a b' && ls"


def test_a_non_default_port_is_passed_and_scp_spells_it_differently() -> None:
    target = sshlink.Target(host="eda1", port=2222)
    assert "-p" in sshlink.ssh_argv(target, "true")
    assert "-P" in sshlink.scp_argv(target, "/tmp/x", "/remote/x")


def test_an_identity_file_disables_the_others() -> None:
    argv = sshlink.ssh_argv(sshlink.Target(host="eda1", key_file="/k/id"), "true")
    assert "IdentitiesOnly=yes" in argv


def test_scp_goes_both_ways() -> None:
    target = sshlink.Target(host="eda1", user="cad")
    up = sshlink.scp_argv(target, "/tmp/x", "/remote/x", upload=True)
    down = sshlink.scp_argv(target, "/tmp/x", "/remote/x", upload=False)
    assert up[-2:] == ["/tmp/x", "cad@eda1:/remote/x"]
    assert down[-2:] == ["cad@eda1:/remote/x", "/tmp/x"]


@pytest.mark.parametrize("target", [
    sshlink.Target(host=""),
    sshlink.Target(host="eda1", port=0),
    sshlink.Target(host="eda1", port=70000),
])
def test_a_target_that_cannot_work_is_refused_early(target) -> None:
    with pytest.raises(sshlink.SshUnavailable):
        sshlink.ssh_argv(target, "true")


def test_no_password_is_accepted_anywhere_in_the_target() -> None:
    """Keys and the agent only, so no secret reaches a config or an audit."""
    import dataclasses
    fields = {f.name for f in dataclasses.fields(sshlink.Target)}
    assert not any("pass" in f or "secret" in f or "token" in f for f in fields)


# -------------------------------------------------- ssh: verified writes
def test_a_matching_checksum_verifies_the_copy() -> None:
    data = b"netlist\n"
    ok, note = sshlink.verify_write(data, sshlink.digest(data) + "  /remote/x")
    assert ok and sshlink.digest(data) in note


def test_a_mismatched_checksum_fails_the_copy() -> None:
    """scp exiting zero means the bytes left, not that they arrived."""
    ok, note = sshlink.verify_write(b"netlist\n", "d41d8cd98f00b204e9800998ecf8427e")
    assert not ok and "not what was sent" in note


def test_a_copy_that_cannot_be_checked_is_a_failure_not_a_caveat() -> None:
    ok, note = sshlink.verify_write(b"netlist\n", "")
    assert not ok and "unverified" in note


# --------------------------------------------------------- the clipboard
def test_the_probe_passes_only_on_an_exact_round_trip() -> None:
    nonce = clip.make_nonce()
    assert clip.probe_result("xclip", nonce, nonce).can(READ)


@pytest.mark.parametrize("arrived,why", [
    (None, "sent no cut text"),
    ("something else", "did not match"),
    ("vvclip-trunc", "did not match"),
])
def test_anything_short_of_an_exact_round_trip_fails(arrived, why) -> None:
    """A read channel that is right most of the time is worse than none.

    Nobody re-checks a channel they were told works, so a clipboard that
    truncates would quietly corrupt results.
    """
    probe = clip.probe_result("xclip", arrived, "vvclip-abcdef")
    assert not probe.available and why in probe.note


def test_no_clipboard_tool_means_no_clipboard_transport() -> None:
    assert not clip.probe_result(None, None, "").available


def test_the_copy_command_quotes_the_path() -> None:
    assert "'/proj/my runs/out.txt'" in clip.copy_command(
        "xclip", "/proj/my runs/out.txt")


@pytest.mark.parametrize("tool", ["xclip", "xsel"])
def test_both_clipboard_tools_are_supported(tool: str) -> None:
    assert tool in clip.copy_command(tool, "/tmp/x")
    assert tool in clip.copy_text_command(tool, "nonce")


def test_an_unknown_clipboard_tool_is_refused() -> None:
    with pytest.raises(ValueError):
        clip.copy_command("pbcopy", "/tmp/x")


def test_nonces_do_not_repeat() -> None:
    assert len({clip.make_nonce() for _ in range(200)}) == 200


# ------------------------------------- the boundary holds on every channel
def test_the_pdk_boundary_applies_over_ssh_too() -> None:
    """Opening a faster channel does not open the box.

    This is the property that makes the whole transport layer safe to offer
    commercially: a site that gets SSH, or root, gets speed and nothing else.
    """
    cfg = Config()
    cfg.ssh.host = "eda1"
    guard = Guard(cfg)
    guard.pdk.declare("/opt/pdk/demo_pdk")
    link = sshlink.SshLink(cfg, guard)

    with pytest.raises(PdkBoundaryViolation):
        link.read_file("/opt/pdk/demo_pdk/models/demo.scs")
    with pytest.raises(PdkBoundaryViolation):
        link.run("cat /opt/pdk/demo_pdk/models/demo.scs")


def test_the_pdk_boundary_applies_over_the_clipboard_too() -> None:
    cfg = Config()
    guard = Guard(cfg)
    guard.pdk.declare("/opt/pdk/demo_pdk")
    channel = clip.ClipboardChannel(None, None, cfg, guard)
    with pytest.raises(PdkBoundaryViolation):
        channel.read_file("/opt/pdk/demo_pdk/models/demo.scs")


# ------------------------------------- the confirm rule holds on every channel
class _FakeSsh:
    """Accepts exactly what SshLink.run accepts, so a stray keyword fails here."""

    def __init__(self, fail: str = "") -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail

    def run(self, command, **kwargs):
        import inspect
        inspect.signature(sshlink.SshLink.run).bind(None, command, **kwargs)
        self.calls.append((command, kwargs))
        if self.fail:
            raise sshlink.SshUnavailable(self.fail)
        from bifrost_mcp.shell import ShellResult
        return ShellResult(command=command, exit_code=0, stdout="over ssh")


class _FakeShell:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def run(self, command, **kwargs):
        from bifrost_mcp.shell import ShellResult, require_confirm
        require_confirm(command, kwargs.get("confirm", False))
        self.calls.append((command, kwargs))
        return ShellResult(command=command, exit_code=0, stdout="over vnc")


def _session(*probes, ssh_fail: str = ""):
    from bifrost_mcp.session import Session
    sess = Session.__new__(Session)        # no VNC connection needed
    sess.transports = stack(*probes)
    sess.ssh = _FakeSsh(ssh_fail)
    sess.shell = _FakeShell()
    from bifrost_mcp.tcprelay import TcpRelayLink
    sess.tcp = TcpRelayLink(None, None)    # not started, as in every session until asked
    return sess


def test_a_read_only_command_runs_over_ssh() -> None:
    sess = _session(VNC, SSH)
    out = sess.run_command("ls -l sim", timeout_s=5, workdir="~/proj")
    assert out.stdout == "over ssh"
    assert sess.ssh.calls == [("ls -l sim", {"timeout_s": 5, "workdir": "~/proj",
                                             "max_bytes": 60_000})]


def test_a_changing_command_over_ssh_still_needs_confirm() -> None:
    """SSH has no confirm of its own; the session must not let it skip one."""
    from bifrost_mcp.errors import PolicyViolation
    sess = _session(VNC, SSH)
    with pytest.raises(PolicyViolation, match="confirm=true"):
        sess.run_command("rm -f sim/old.log")
    assert sess.ssh.calls == [] and sess.shell.calls == []


def test_a_confirmed_command_runs_over_ssh_without_a_stray_keyword() -> None:
    """The bug this guards: confirm was forwarded to SshLink.run and failed."""
    sess = _session(VNC, SSH)
    out = sess.run_command("mkdir -p sim/run1", confirm=True)
    assert out.stdout == "over ssh"
    assert "confirm" not in sess.ssh.calls[0][1]


def test_the_vnc_fallback_keeps_the_confirm_and_says_it_fell_back() -> None:
    sess = _session(VNC, SSH, ssh_fail="connection reset")
    out = sess.run_command("mkdir -p sim/run1", confirm=True)
    assert out.stdout == "over vnc"
    assert sess.shell.calls[0][1]["confirm"] is True
    assert any("connection reset" in n for n in out.notes)
    assert sess.transports.choose(EXEC).name == "vnc"


def test_without_ssh_the_command_goes_over_vnc_unchanged() -> None:
    sess = _session(VNC)
    out = sess.run_command("cat sim/a.txt", workdir="/w")
    assert out.stdout == "over vnc" and sess.ssh.calls == []
    assert sess.shell.calls[0][1]["workdir"] == "/w"


# ------------------------------------------------ home-relative paths over ssh
def test_a_home_relative_path_keeps_its_tilde_on_the_far_side() -> None:
    """~/.bifrost is the default; quoting the tilde made every ssh read fail."""
    assert sshlink.far_path("~/.bifrost/sim/a.txt") == "~/.bifrost/sim/a.txt"
    assert sshlink.far_path("/tmp/with space") == "'/tmp/with space'"
    assert sshlink.remote_digest_command("~/.bifrost/a.ocn").startswith(
        "md5sum ~/.bifrost/a.ocn ")


def test_sftp_paths_start_at_home_without_a_tilde() -> None:
    assert sshlink.sftp_path("~/.bifrost/a.txt") == ".bifrost/a.txt"
    assert sshlink.sftp_path("~") == "."
    assert sshlink.sftp_path("/abs/a.txt") == "/abs/a.txt"


def test_an_ssh_read_of_a_home_path_asks_for_home(monkeypatch) -> None:
    """Test the wrapper: the command the binary is handed, not just the helper."""
    cfg = Config()
    cfg.ssh.host = "eda1"
    link = sshlink.SshLink(cfg, Guard(cfg))
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, b"AGRES v=1\n", b""

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    assert link.read_file("~/.bifrost/sim/t.txt") == b"AGRES v=1\n"
    assert seen["argv"][-1] == "cat ~/.bifrost/sim/t.txt"


# ---------------- the rate limit guards the desktop, not the fast channels
class _FakeParamiko:
    """Just enough of paramiko.SSHClient for SshLink.run."""

    def exec_command(self, command, timeout=None):
        class Stream:
            def __init__(self, text):
                self.text = text

                class Channel:
                    @staticmethod
                    def recv_exit_status():
                        return 0
                self.channel = Channel()

            def read(self):
                return self.text.encode()
        return None, Stream("ok\n"), Stream("")


def test_ssh_commands_are_not_charged_against_the_desktop_rate_limit() -> None:
    cfg = Config()
    cfg.ssh.host = "eda1"
    cfg.safety.actions_per_minute = 1
    guard = Guard(cfg)
    link = sshlink.SshLink(cfg, guard)
    link._client = _FakeParamiko()
    for _ in range(50):
        assert link.run("ls /proj/demo").exit_code == 0
    assert not guard._events
    guard.stop("operator pressed stop")          # the stop still holds over SSH
    with pytest.raises(StoppedByUser):
        link.run("ls /proj/demo")


def test_typing_on_the_desktop_is_still_charged() -> None:
    from bifrost_mcp.vnc import VncLink
    cfg = Config()
    cfg.safety.actions_per_minute = 2
    guard = Guard(cfg)
    link = VncLink(cfg, guard)

    def press() -> None:
        try:
            link.press("a")
        except RateLimited:
            raise
        except Exception:  # noqa: BLE001 - not connected; the charge comes first
            pass

    press()
    press()
    with pytest.raises(RateLimited, match="limit is 2"):
        press()


# ------------------------------------------- how an upload proves it arrived
class _FakeSftp:
    """Enough of paramiko's SFTPClient to exercise put_file and read_file."""

    def __init__(self, store: dict, corrupt: bytes | None = None):
        self.store = store
        self.corrupt = corrupt
        self.closed = False
        self.opens = 0
        self.calls: list[tuple] = []        # what each read asked the server

    def putfo(self, fl, path, file_size=0, confirm=True):
        self.store[path] = fl.read()

    def open(self, path, mode="rb"):
        self.opens += 1
        data = self.corrupt if self.corrupt is not None else self.store[path]
        calls = self.calls
        calls.append(("open", path))

        class Handle:
            @staticmethod
            def stat():
                calls.append(("stat",))
                return type("Attrs", (), {"st_size": len(data)})()

            @staticmethod
            def prefetch(file_size=None):
                calls.append(("prefetch", file_size))

            @staticmethod
            def read(n=None):
                calls.append(("read", n))
                return data if n is None else data[:n]

            @staticmethod
            def _close(async_=False):
                calls.append(("close", "not waited for" if async_ else "waited for"))
        return Handle()

    def close(self):
        self.closed = True


class _FakeClientWithSftp(_FakeParamiko):
    def __init__(self, store, corrupt=None):
        self.sftp = _FakeSftp(store, corrupt)
        self.sftp_opens = 0

    def open_sftp(self):
        self.sftp_opens += 1
        return self.sftp


def _link(client) -> "sshlink.SshLink":
    cfg = Config()
    cfg.ssh.host = "eda1"
    link = sshlink.SshLink(cfg, Guard(cfg))
    link._client = client
    return link


def test_a_small_upload_is_checked_by_reading_the_bytes_back() -> None:
    """Cheaper and stronger than asking the far side for a digest.

    Cheaper because paramiko runs one transport thread: alternating an exec
    channel with the SFTP channel made the next write pay about 43 ms
    against 0.7 ms without it, so a checksum command costs far more than the
    round trip it resembles. Stronger because it compares the bytes against
    a hash computed here, rather than trusting whichever of md5sum or md5
    the far side happens to have.
    """
    store: dict = {}
    link = _link(_FakeClientWithSftp(store))
    out = link.put_file(b"netlist\n" * 100, "/proj/demo/x.scs")
    assert out["verified"]
    assert out["verified_by"] == "read back over SFTP, hashed here"


def test_an_upload_that_arrived_wrong_is_a_failure_not_a_warning() -> None:
    """scp exiting zero means the bytes left, not that they arrived.

    A corrupted netlist or OCEAN script fails much later, in a way nobody
    traces back to the copy.
    """
    link = _link(_FakeClientWithSftp({}, corrupt=b"not what was sent"))
    with pytest.raises(sshlink.SshUnavailable, match="differs from what was sent"):
        link.put_file(b"netlist\n" * 100, "/proj/demo/x.scs")


def test_a_large_upload_asks_the_far_side_instead_of_pulling_it_back() -> None:
    """Reading back sends the bytes twice, which overtakes the exec cost at
    about a megabyte. Above the threshold the digest command is cheaper."""
    big = b"x" * (sshlink.VERIFY_BY_READBACK_MAX + 1)
    client = _FakeClientWithSftp({})

    link = _link(client)
    link.run = lambda cmd, **kw: type(  # noqa: ARG005
        "R", (), {"stdout": sshlink.digest(big) + "  /proj/demo/big.bin"})()
    out = link.put_file(big, "/proj/demo/big.bin")
    assert out["verified"]
    assert out["verified_by"] == "digest from the far side"


def test_the_sftp_channel_is_reused_rather_than_reopened() -> None:
    """Opening one costs a round trip, and more when it alternates with an
    exec channel. A transfer should not be dominated by asking permission."""
    client = _FakeClientWithSftp({})
    link = _link(client)
    for i in range(5):
        link.put_file(b"data" * 100, f"/proj/demo/f{i}.bin")
    assert client.sftp_opens == 1


def test_a_stale_sftp_channel_is_reopened_once_and_the_write_still_lands() -> None:
    """A cached handle goes stale when the server restarts or the link drops.

    One retry on a fresh channel; a second failure is real and is raised.
    """
    store: dict = {}
    client = _FakeClientWithSftp(store)
    link = _link(client)
    link.put_file(b"first" * 50, "/proj/demo/a.bin")

    broken = client.sftp

    def fail(*a, **k):
        raise OSError("channel closed")
    broken.putfo = fail
    client.sftp = _FakeSftp(store)          # the next open_sftp hands back a live one

    out = link.put_file(b"second" * 50, "/proj/demo/b.bin")
    assert out["verified"]
    assert client.sftp_opens == 2
    assert broken.closed


def test_a_channel_that_will_not_work_raises_rather_than_looping() -> None:
    store: dict = {}
    client = _FakeClientWithSftp(store)

    def fail(*a, **k):
        raise OSError("channel closed")
    client.sftp.putfo = fail
    client.open_sftp = lambda: client.sftp
    with pytest.raises(OSError, match="channel closed"):
        _link(client).put_file(b"x" * 10, "/proj/demo/c.bin")


def test_a_read_asks_the_server_three_times_not_five() -> None:
    """Open, the size, then the whole file at once: three round trips. The
    usual prefetch-then-read asked once more past the end to find the end
    and waited for the close: five, about 110 ms a read over a 20 ms round
    trip in the sizing race. The read asks for exactly the size, so nothing
    reads past the end, and the close of a file only read is not waited for."""
    store = {"sim/r1.log": b"run 1\nAG_OCEAN_DONE\n"}
    client = _FakeClientWithSftp(store)
    link = _link(client)
    assert link.read_file("~/sim/r1.log") == store["sim/r1.log"]
    size = len(store["sim/r1.log"])
    assert client.sftp.calls == [("open", "sim/r1.log"), ("stat",), ("prefetch", size),
                                 ("read", size), ("close", "not waited for")]
    client.sftp.calls.clear()
    assert link.read_file("~/sim/r1.log", max_bytes=5) == b"run 1"
    assert ("read", 5) in client.sftp.calls


def test_the_ssh_link_turns_nagle_off() -> None:
    """Otherwise a request sent just after another (the next file's open,
    after a close not waited for) waits a round trip more for the first to
    be acknowledged: a read over a 20 ms round trip took 87 ms, not 65."""
    import socket

    class Sock:
        options: list = []

        def setsockopt(self, *option) -> None:
            self.options.append(option)

    class Client:
        def load_host_keys(self, path): ...

        def load_system_host_keys(self): ...

        def set_missing_host_key_policy(self, policy): ...

        def connect(self, **kw): ...

        def get_transport(self):
            return type("Transport", (), {"sock": Sock()})()

    fake = type("paramiko", (), {"SSHClient": Client, "AutoAddPolicy": object,
                                 "RejectPolicy": object})
    link = _link(None)
    link._paramiko = lambda: fake
    assert link.connect() == "paramiko"
    assert Sock.options == [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]


def test_an_upload_reports_what_the_verification_cost() -> None:
    """A comparison against a tool that does not verify is not like for like
    without this number."""
    link = _link(_FakeClientWithSftp({}))
    out = link.put_file(b"netlist\n" * 100, "/proj/demo/x.scs")
    assert out["verify_seconds"] <= out["seconds"]


def test_result_tools_read_over_ssh_when_it_is_up(monkeypatch) -> None:
    """A simulation's log and table are read over the fastest channel that can
    serve them, never typed through the pixel channel while SSH is up. Before
    2026-12-09, bo_step, check_sim_log and the other result tools always read
    over the pixel channel, whatever else the session had."""
    import json

    from bifrost_mcp import server as srv
    from bifrost_mcp import transport as transport_mod

    stack = transport_mod.Stack()
    stack.replace(transport_mod.Probe("vnc", True, frozenset(transport_mod.CAPABILITIES),
                                      rank=90))
    stack.replace(transport_mod.Probe("ssh", True, frozenset(transport_mod.CAPABILITIES),
                                      rank=10))
    monkeypatch.setattr(srv.SESSION, "transports", stack)
    files = {"/home/eda/.bifrost/sim/x.log": b"ocean ran\nAG_OCEAN_DONE\n",
             "/home/eda/.bifrost/sim/x.txt": (
                 b"AGRES v=1 bench=agent_scratch/x_tb tags=w\n"
                 b"ROW run=a w=1e-06 status=ok dc_gain_db=41.5\nAGEND rows=1\n")}
    read = []

    def ssh_read(path, *, max_bytes=2_000_000):
        read.append(path)
        return files[path][:max_bytes]

    def pixels(path, **_):
        raise AssertionError(f"{path} was read over the pixel channel with SSH up")

    monkeypatch.setattr(srv.SESSION.ssh, "read_file", ssh_read)
    monkeypatch.setattr(srv.SESSION.pixel, "read_file", pixels)
    log = json.loads(srv.check_sim_log("/home/eda/.bifrost/sim/x.log"))
    assert log["finished"] is True
    table = json.loads(srv.read_sim_table("/home/eda/.bifrost/sim/x.txt"))
    assert table["rows"][0]["metrics"]["dc_gain_db"] == 41.5
    assert read == list(files)


def test_scripts_go_up_over_ssh_when_it_is_up(monkeypatch) -> None:
    """Every script a tool writes (bo_start and bo_step's rounds, benches,
    corner and Monte Carlo scripts, DRC and LVS runs) goes over the fastest
    channel that can write it. Before 2026-12-09 they were all typed into the
    terminal over VNC, whatever else the session had."""
    import json

    from bifrost_mcp import server as srv
    from bifrost_mcp import transport as transport_mod

    stack = transport_mod.Stack()
    stack.replace(transport_mod.Probe("vnc", True, frozenset(transport_mod.CAPABILITIES),
                                      rank=90))
    stack.replace(transport_mod.Probe("ssh", True, frozenset(transport_mod.CAPABILITIES),
                                      rank=10))
    monkeypatch.setattr(srv.SESSION, "transports", stack)
    sent = {}

    def ssh_put(data, path):
        sent[path] = data
        return {"verified": True, "transport": "ssh"}

    def typed(*_, **__):
        raise AssertionError("typed into the terminal with SSH up")

    monkeypatch.setattr(srv.SESSION.ssh, "put_file", ssh_put)
    monkeypatch.setattr(srv.SESSION.terminal, "upload", typed)
    out = json.loads(srv._put_script("; ocean\n", "/home/eda/.bifrost/sim/r.ocn",
                                     "/home/eda/.bifrost/sim/r.txt", []))
    assert out["upload_verified"] is True
    assert sent == {"/home/eda/.bifrost/sim/r.ocn": b"; ocean\n"}
