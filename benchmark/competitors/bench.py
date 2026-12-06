"""Bifrost against virtuoso-bridge-lite and skillbridge, over SSH.

Each tool is timed through its own published code, unmodified, on the same
SSH server, the same account and key, and the same CPU cores:

* **Bifrost**: ``SshLink`` (paramiko, and the ssh/scp binaries it falls back
  to) for commands and files, and its two relays:

  - the SKILL relay over SSH: ``Ciw.run`` with ``SkillRelay`` attached to an
    ``ag_relay.sh bridge`` on one SSH channel (``SshLink.open_stream``, over
    paramiko and over the ssh binary); ``ag_relay.sh serve`` runs under the
    stand-in Virtuoso, as ``ag_relayStart`` starts it. Nothing listens.
  - the TCP relay: the real ``ag_tcp.py`` started on the EDA host as the
    account, on 127.0.0.1; ``TcpRelayLink`` reads ``~/.bifrost/tcp.hello``
    (port, certificate fingerprint, token; read here over SSH, untimed) and
    carries commands, file reads and writes, and SKILL into the same pipes.

* **virtuoso-bridge-lite**: ``SSHRunner`` (OpenSSH with ControlMaster, its
  default, and its paramiko backend) for commands and files; its tunnel
  (``start_port_forward``), its daemon and ``VirtuosoClient`` for SKILL. For
  benchmark/tasks/race.py also ``VirtuosoClient`` straight to the daemon,
  without the tunnel, as a client reaches it over the network with SSH closed
  (``VB_DAEMON_LISTEN_ALL=1``).
* **skillbridge**: its server and ``Workspace`` for SKILL, through an
  ``ssh -N -L`` forward (skillbridge has no SSH code of its own, and no
  command or file transfer). Both of its socket modes: the Unix socket (its
  default on Linux; the forward joins a local socket to the remote one) and
  TCP.

There is no Virtuoso here. ``standin.py`` plays Virtuoso's side of each
tool's pipe and answers every SKILL request at once, so the SKILL rows time
each tool's path to Virtuoso and back, not Virtuoso's evaluation. For Bifrost
it also does agent.il's part of the protocol: the checksum check, the
108-column lines, the header and end marker.

Two network conditions: loopback, and a 20 ms round trip added by
``delay.py`` in front of the SSH server (every SSH tool's traffic, tunnels
included, rides that one connection) and, the same way, in front of the TCP
relay's port. Every result is checked: command output, SHA-256 of every file
moved, and the exact reply of every SKILL call. A wrong answer counts as an
error, and its time is still recorded. A Bifrost SKILL call that fell back to
typing would raise here (there is no screen to type into), so a relay row
with no errors went through the relay every time.

The SSH server (user, key, host keys) is set up beforehand; see
``benchmark/REPORT.md`` section 5 for the exact commands.

    taskset -c 0,1 python3 benchmark/competitors/bench.py \\
        --vbl <virtuoso-bridge-lite checkout> --skillbridge <skillbridge checkout>
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import random
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "server" / "src"))

VBL_PORT, SB_PORT = 52001, 52002          # the daemons, on the EDA host
VBL_LOCAL, SB_LOCAL = 53001, 53002        # their forwards, on the client
SB_ID, SB_LOCAL_ID = "bifrostbench", "bifrostbenchlocal"   # skillbridge's Unix sockets
PROXY_PORT = 2223
TCP_PROXY_PORT = 2224                     # the same delay, in front of the TCP relay
VBL_PROXY_PORT = 2225                     # and in front of virtuoso-bridge-lite's daemon
SIZES = {"skill_100kB": 100_000, "skill_1MB": 1_000_000}

OPS = {
    "connect_shell": "Connect and run a first command (cold)",
    "shell": "Run a short command (connected)",
    "download_1MB": "Download a 1 MB file",
    "upload_100kB": "Upload a 100 kB file",
    "connect_skill": "Open the SKILL path and make a first call (cold)",
    "skill_small": "A SKILL call with a short reply",
    "skill_100kB": "A SKILL call returning 100 kB",
    "skill_1MB": "A SKILL call returning 1 MB",
}

NOT_AVAILABLE = [
    {"tool": "skillbridge", "ops": ["connect_shell", "shell", "download_1MB", "upload_100kB"],
     "why": "skillbridge carries SKILL only: it has no SSH code, no remote "
            "command and no file transfer."},
]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_head(path: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def sshd_cores(port: int) -> str:
    """Which cores the running SSH server is actually allowed on.

    Read rather than assumed: bench.py starts the delay proxy but not sshd,
    so claiming the server's pinning from the argument we passed ourselves
    would describe the setup we asked for instead of the one that ran.
    """
    try:
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                if "sshd" not in (proc / "comm").read_text():
                    continue
                status = (proc / "status").read_text()
            except OSError:
                continue
            for line in status.splitlines():
                if line.startswith("Cpus_allowed_list:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "unknown"


#: What the run executes from this repository: the client, the scripts put on
#: the EDA host, and this harness. The report generator is not among them.
RUN_PATHS = ("server/src", "skill", "benchmark/competitors", "benchmark/tasks")


def git_dirty(path: Path) -> bool:
    """Whether the code that ran had changes not in its commit: then the
    commit alone does not say what ran."""
    try:
        return bool(subprocess.run(["git", "-C", str(path), "status", "--porcelain",
                                    "--untracked-files=no", "--", *RUN_PATHS],
                                   capture_output=True, text=True, check=True).stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        return True


def server_cores(requested: str) -> list[int]:
    """The cores to pin the SSH server and the delay proxy to, if we can.

    Keeping the server off the client's cores stops the two competing for
    CPU and widening every measurement. It needs a machine with cores to
    spare: on a two-core box there are none, and pinning to cores that do
    not exist makes taskset fail and the run die. So this asks for what was
    requested, falls back to sharing, and the caller records which happened
    rather than claiming the arrangement it wanted.
    """
    available = online_cpus()
    wanted = [int(c) for c in requested.split(",") if c.strip() != ""]
    return wanted if set(wanted) <= set(available) else []


def online_cpus() -> list[int]:
    """The machine's CPUs, not this process's: the client is usually pinned
    to cores 0 and 1 with taskset, and the server's cores are the others."""
    try:
        text = Path("/sys/devices/system/cpu/online").read_text().strip()
        cpus: list[int] = []
        for part in text.split(","):
            lo, _, hi = part.partition("-")
            cpus += list(range(int(lo), int(hi or lo) + 1))
        return cpus
    except (OSError, ValueError):
        return list(range(os.cpu_count() or 1))


def pinned(cores: list[int], argv: list[str]) -> list[str]:
    return (["taskset", "-c", ",".join(str(c) for c in cores)] + argv
            if cores else argv)


def listening(where: int | str) -> bool:
    """Whether a local TCP port or Unix socket is listening, read from the
    kernel's socket tables (Linux) rather than by connecting: a probe
    connection would be forwarded to the far end, and skillbridge's server
    takes one client at a time with no listen backlog, so a probe just before
    the real client gets the real client refused (Unix socket) or its TCP
    handshake dropped and retried a second later."""
    if isinstance(where, int):
        port = f":{where:04X}"
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(table) as handle:
                    next(handle)
                    for line in handle:
                        cols = line.split()
                        if cols[1].endswith(port) and cols[3] == "0A":   # LISTEN
                            return True
            except OSError:
                continue
        return False
    with open("/proc/net/unix") as handle:
        next(handle)
        for line in handle:
            cols = line.split()
            if len(cols) >= 8 and cols[7] == where and int(cols[3], 16) & 0x10000:
                return True                                        # accepting
    return False


def wait_port(where: int | str, timeout_s: float = 30.0, step_s: float = 0.005) -> None:
    """Until a local TCP port or Unix socket is listening."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if listening(where):
            return
        time.sleep(step_s)
    raise RuntimeError(f"{where} never listened")


class Setup:
    """The SSH target as each tool is told about it, and untimed helpers."""

    def __init__(self, args, work: Path) -> None:
        self.args = args
        self.work = work
        self.key = args.key
        self.known = work / "known_hosts"
        lines = []
        for pub in sorted(Path("/etc/ssh").glob("ssh_host_*_key.pub")):
            kind, blob = pub.read_text().split()[:2]
            for port in (args.port, PROXY_PORT):
                lines.append(f"[127.0.0.1]:{port} {kind} {blob}")
        self.known.write_text("\n".join(lines) + "\n")
        self.port = args.port
        self.config = work / "ssh_config"
        self.write_config(args.port)
        #: Bifrost's directory on the EDA host, and the TCP relay's hello:
        #: its port, certificate fingerprint and token (read once, untimed).
        self.bifrost = f"/home/{args.user}/.bifrost"
        self.tcp_hello: tuple[int, str, str] | None = None
        self.tcp_port = 0                  # where the client connects: relay or delay
        #: The relay helper in Python (benchmark/experiments), where a run asks
        #: for it: its script and relay directory on the EDA host.
        self.python_helper: tuple[str, str] | None = None
        #: Where a virtuoso-bridge-lite client without the tunnel reaches its
        #: daemon: the daemon itself, or the delay in front of it.
        self.vbl_port = VBL_PORT

    def write_config(self, port: int) -> None:
        self.port = port
        self.config.write_text(
            f"Host benchhost\n  HostName 127.0.0.1\n  Port {port}\n  User {self.args.user}\n"
            f"  IdentityFile {self.key}\n  IdentitiesOnly yes\n"
            f"  UserKnownHostsFile {self.known}\n"
            f"Host direct\n  HostName 127.0.0.1\n  Port {self.args.port}\n"
            f"  User {self.args.user}\n  IdentityFile {self.key}\n  IdentitiesOnly yes\n"
            f"  UserKnownHostsFile {self.known}\n")

    def ssh(self, command: str, **kw) -> subprocess.CompletedProcess:
        """An untimed command on the EDA host, straight to the server."""
        return subprocess.run(["ssh", "-F", str(self.config), "direct", command],
                              capture_output=True, check=True, **kw)

    def scp(self, local: str, remote: str) -> None:
        subprocess.run(["scp", "-q", "-r", "-F", str(self.config), local, f"direct:{remote}"],
                       check=True)

    def remote_sha(self, path: str) -> str:
        return self.ssh(f"sha256sum {path}").stdout.decode().split()[0]


# -- the tools, each through its own code -----------------------------------

class BifrostSsh:
    tool = "Bifrost"

    def __init__(self, setup: Setup, binary: bool) -> None:
        self.setup, self.binary = setup, binary
        self.how = "ssh binary" if binary else "paramiko"
        self.link = None

    def open(self) -> None:
        from bifrost_mcp.config import Config
        from bifrost_mcp.guard import Guard
        from bifrost_mcp.sshlink import SshLink, Target
        cfg = Config()
        target = Target(host="127.0.0.1", user=self.setup.args.user, port=self.setup.port,
                        key_file=str(self.setup.key), known_hosts=str(self.setup.known))
        self.link = SshLink(cfg, Guard(cfg), target)
        if self.binary:
            self.link._paramiko = lambda: None     # what a machine without paramiko does
        self.link.connect()

    def shell(self) -> bool:
        r = self.link.run("echo ok")
        return r.exit_code == 0 and r.stdout.strip() == "ok"

    def download(self, path: str) -> bytes:
        return self.link.read_file(path, max_bytes=2_000_000)

    #: Seconds the last upload spent proving the bytes arrived. Recorded
    #: because the other tools do not check at all, so comparing their
    #: upload against Bifrost's is not like for like without it.
    verify_s = 0.0

    def upload(self, data: bytes, local: Path, path: str) -> None:
        out = self.link.put_file(data, path)
        if not out.get("verified"):
            raise RuntimeError("not verified")
        self.verify_s = float(out.get("verify_seconds") or 0.0)

    def close(self) -> None:
        if self.link is not None:
            self.link.close()


class BifrostTcp:
    """Bifrost's TCP relay, for commands and files (TcpRelayLink)."""
    tool = "Bifrost"
    how = "TCP relay (TLS)"

    def __init__(self, setup: Setup) -> None:
        self.setup = setup
        self.link = None

    def open(self) -> None:
        from bifrost_mcp.config import Config
        from bifrost_mcp.guard import Guard
        from bifrost_mcp.tcprelay import TcpRelayLink
        cfg = Config()
        _port, fingerprint, token = self.setup.tcp_hello
        self.link = TcpRelayLink(cfg, Guard(cfg))
        self.link.connect("127.0.0.1", self.setup.tcp_port, fingerprint, token)

    def shell(self) -> bool:
        r = self.link.run("echo ok")
        return r.exit_code == 0 and r.stdout.strip() == "ok"

    def download(self, path: str) -> bytes:
        return self.link.read_file(path, max_bytes=2_000_000)

    #: The write is checked in the same reply: the relay sends back the
    #: SHA-256 of the file it wrote and Bifrost compares it with its own.
    #: There is no extra round trip to split out, so this records the
    #: client's half of that check (one SHA-256 of the data), timed apart.
    check_s = 0.0

    def upload(self, data: bytes, local: Path, path: str) -> None:
        if not self.link.put_file(data, path).get("verified"):
            raise RuntimeError("not verified")
        t0 = time.perf_counter()
        hashlib.sha256(data).hexdigest()
        self.check_s = time.perf_counter() - t0

    def close(self) -> None:
        if self.link is not None:
            self.link.close()


class NoScreen:
    """The CIW's VNC link, for a run with no screen: typing is an error.

    A Bifrost SKILL call that the relay could not carry would be typed into
    the CIW; here that raises, so every call counted went through the relay.
    """

    def type_line(self, *args, **kwargs):
        raise RuntimeError("the relay did not carry the call: Bifrost tried to type it")


class BifrostSkill:
    """Bifrost's SKILL relay: Ciw.run, with SkillRelay attached to a bridge."""
    tool = "Bifrost"

    def __init__(self, setup: Setup, carrier: str, helper: tuple[str, str] | None = None,
                 tool: str | None = None) -> None:
        self.setup, self.carrier = setup, carrier
        self.how = {"paramiko": "SKILL relay over SSH (paramiko)",
                    "binary": "SKILL relay over SSH (ssh binary)",
                    "tcp": "SKILL relay over the TCP relay (TLS)"}[carrier]
        #: Another relay helper on the EDA host, for an experiment: its script
        #: and relay directory (Setup.python_helper). None: the one that ships.
        self.helper = helper
        if helper:
            self.how += ", with the relay helper in Python (an experiment, not shipped)"
        if tool:
            self.tool = tool
        self.link = self.relay = self.ciw = None
        self.check_s = 0.0

    def open(self) -> None:
        from bifrost_mcp.ciw import Ciw
        from bifrost_mcp.config import Config
        from bifrost_mcp.guard import Guard
        from bifrost_mcp.journal import Journal
        from bifrost_mcp.relay import SkillRelay
        cfg = Config()
        guard = Guard(cfg)
        if self.carrier == "tcp":
            from bifrost_mcp.tcprelay import TcpRelayLink
            _port, fingerprint, token = self.setup.tcp_hello
            self.link = TcpRelayLink(cfg, guard)
            self.link.connect("127.0.0.1", self.setup.tcp_port, fingerprint, token)
            stream, how = self.link.skill_stream(), "tcp relay, TLS"
        else:
            from bifrost_mcp.sshlink import SshLink, Target
            target = Target(host="127.0.0.1", user=self.setup.args.user,
                            port=self.setup.port, key_file=str(self.setup.key),
                            known_hosts=str(self.setup.known))
            self.link = SshLink(cfg, guard, target)
            if self.carrier == "binary":
                self.link._paramiko = lambda: None
            self.link.connect()
            # skill_relay("start") opens the bridge exactly this way.
            script, env = f"{self.setup.bifrost}/ag_relay.sh", ""
            if self.helper:
                script, env = self.helper[0], f"AG_RELAY_DIR={self.helper[1]} "
            stream, how = self.link.open_stream(f"{env}sh {script} bridge")
            how = f"ssh, {how}"
        self.relay = SkillRelay()
        self.relay.attach(stream, how)
        self.ciw = Ciw(NoScreen(), cfg, guard, Journal(self.setup.work / "journal.jsonl"))
        self.ciw.relay = self.relay

    def call(self, code: str) -> str:
        result = self.ciw.run(code)
        if result.status != "OK" or not result.source.startswith("relay("):
            raise RuntimeError(f"{result.status} via {result.source}: {result.text[:120]}")
        # The checksummed line, timed apart: Bifrost's check on every call.
        t0 = time.perf_counter()
        self.ciw.build_call(code, "ab12")
        self.check_s = time.perf_counter() - t0
        return "".join(result.lines)

    def close(self) -> None:
        if self.relay is not None:
            self.relay.close()
        if self.link is not None:
            self.link.close()


class VblSsh:
    tool = "virtuoso-bridge-lite"

    def __init__(self, setup: Setup, backend: str) -> None:
        self.setup, self.backend = setup, backend
        self.how = "OpenSSH, ControlMaster" if backend == "openssh" else "paramiko"
        self.runner = None

    def make(self):
        from virtuoso_bridge.transport.ssh import SSHRunner
        return SSHRunner(host="benchhost", user=self.setup.args.user,
                         ssh_key_path=Path(self.setup.key),
                         ssh_config_path=self.setup.config, backend=self.backend)

    def open(self) -> None:
        self.runner = self.make()

    def shell(self) -> bool:
        r = self.runner.run_command("echo ok")
        return r.returncode == 0 and r.stdout.strip() == "ok"

    def download(self, path: str) -> bytes:
        local = self.setup.work / "vbl_download.bin"
        r = self.runner.download(path, local)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[:200])
        return local.read_bytes()

    def upload(self, data: bytes, local: Path, path: str) -> None:
        r = self.runner.upload(local, path)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[:200])

    def close(self) -> None:
        if self.runner is not None:
            self.runner.close()
            self.exit_master()

    def exit_master(self) -> None:
        if self.backend == "openssh":
            path = self.make()._control_path
            subprocess.run(["ssh", "-F", str(self.setup.config), "-o", f"ControlPath={path}",
                            "-O", "exit", "benchhost"], capture_output=True, check=False)


class VblSkill:
    tool = "virtuoso-bridge-lite"

    def __init__(self, setup: Setup, token: str, direct: bool = False) -> None:
        self.setup, self.token, self.direct = setup, token, direct
        # direct: no tunnel, the daemon reached over the network, as with SSH
        # closed and VB_DAEMON_LISTEN_ALL=1. Here the daemon is on 127.0.0.1
        # either way, and delay.py stands in for the network (--handshake: the
        # client opens a connection per call).
        self.how = ("its daemon over the network, without SSH (VB_DAEMON_LISTEN_ALL=1)"
                    if direct else "its tunnel and daemon")
        self.runner = self.client = None

    def open(self) -> None:
        from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient
        if self.direct:
            self.client = VirtuosoClient(host="127.0.0.1", port=self.setup.vbl_port,
                                         timeout=120, daemon_token=self.token)
            return
        from virtuoso_bridge.transport.ssh import SSHRunner
        self.runner = SSHRunner(host="benchhost", user=self.setup.args.user,
                                ssh_key_path=Path(self.setup.key),
                                ssh_config_path=self.setup.config)
        self.runner.start_port_forward(VBL_LOCAL, remote_port=VBL_PORT)
        self.client = VirtuosoClient(host="127.0.0.1", port=VBL_LOCAL, timeout=120,
                                     daemon_token=self.token)

    def call(self, code: str) -> str:
        r = self.client.execute_skill(code)
        if not r.ok:
            raise RuntimeError("; ".join(r.errors)[:200])
        return r.output

    def close(self) -> None:
        if self.runner is not None:
            self.runner.stop_port_forward()
            self.runner.close()


class SkillbridgeSkill:
    tool = "skillbridge"

    def __init__(self, setup: Setup, tcp: bool) -> None:
        self.setup, self.tcp = setup, tcp
        self.how = ("TCP, through ssh -N -L" if tcp
                    else "Unix socket (its default), through ssh -N -L")
        self.tunnel = self.ws = None

    def open(self) -> None:
        from skillbridge import Workspace
        local = f"/tmp/skill-server-{SB_LOCAL_ID}.sock"
        forward = (f"{SB_LOCAL}:127.0.0.1:{SB_PORT}" if self.tcp
                   else f"{local}:/tmp/skill-server-{SB_ID}.sock")
        self.tunnel = subprocess.Popen(
            ["ssh", "-F", str(self.setup.config), "-o", "ExitOnForwardFailure=yes",
             "-o", "StreamLocalBindUnlink=yes", "-N", "-L", forward, "benchhost"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_port(SB_LOCAL if self.tcp else local)
        self.ws = (Workspace.open(str(SB_LOCAL), force_tcp=True) if self.tcp
                   else Workspace.open(SB_LOCAL_ID))

    def call(self, code: str) -> str:
        name, arg = code.split("(", 1)
        args = [int(a) for a in arg.rstrip(")").split()]
        return self.ws[name](*args)

    def close(self) -> None:
        if self.ws is not None:
            self.ws.close()
        if self.tunnel is not None:
            self.tunnel.terminate()
            self.tunnel.wait()


# -- measuring ---------------------------------------------------------------

def expected_reply(tool: str, n: int | None) -> object:
    from standin import payload
    if n is None:
        return 2 if tool == "skillbridge" else "2"
    text = payload(n).decode()
    return text if tool == "skillbridge" else f'"{text}"'


def row(cond: int, op: str, tool, times: list[float], errors: int, parts=None) -> dict:
    ms = [round(t * 1000.0, 2) for t in times]
    out = {"rtt_ms": cond, "op": op, "tool": tool.tool, "how": tool.how, "n": len(ms),
           "median_ms": round(statistics.median(ms), 2) if ms else None,
           "min_ms": min(ms) if ms else None, "max_ms": max(ms) if ms else None,
           "errors": errors, "samples_ms": ms}
    if parts:
        out["parts"] = parts
    return out


def timed(fn):
    t0 = time.perf_counter()
    try:
        value = fn()
        return time.perf_counter() - t0, value, None
    except Exception as exc:   # noqa: BLE001 -- a failure is a result here
        return time.perf_counter() - t0, None, exc


def measure_ssh(setup: Setup, cond: int, args, blob_sha: str, up: bytes) -> list[dict]:
    rows = []
    makers = [lambda: BifrostSsh(setup, False), lambda: BifrostSsh(setup, True),
              lambda: BifrostTcp(setup),
              lambda: VblSsh(setup, "openssh"), lambda: VblSsh(setup, "paramiko")]

    # Cold: a fresh object, connect, first command; nothing left from before.
    for make in makers:
        tool, times, errors = make(), [], 0
        if isinstance(tool, VblSsh):
            tool.exit_master()
        for _ in range(args.cold):
            tool = make()
            dt, ok, exc = timed(lambda: (tool.open(), tool.shell())[1])
            times.append(dt)
            errors += 0 if (exc is None and ok) else 1
            tool.close()
        rows.append(row(cond, "connect_shell", tool, times, errors))
        print(f"  {rows[-1]['tool']} ({rows[-1]['how']}) connect_shell "
              f"{rows[-1]['median_ms']} ms, errors {errors}", flush=True)

    # Connected: one object per configuration, rounds interleaved.
    tools = [make() for make in makers]
    try:
        rows += warm_ssh(setup, cond, args, blob_sha, up, tools)
    finally:
        for tool in tools:
            tool.close()
    return rows


def warm_ssh(setup: Setup, cond: int, args, blob_sha: str, up: bytes, tools) -> list[dict]:
    rows = []
    for tool in tools:
        tool.open()
        tool.shell()                       # warm: the first command is the cold row
    local = setup.work / "upload_100kB.bin"
    local.write_bytes(up)
    blob = f"/home/{args.user}/bench/data/blob_1MB.bin"
    plan = [("shell", args.repeats), ("download_1MB", args.repeats_big),
            ("upload_100kB", args.repeats_big)]
    for op, n in plan:
        acc = {id(t): ([], 0) for t in tools}
        verify: dict = {}
        checks: dict = {}
        for i in range(n):
            for tool in tools:
                times, errors = acc[id(tool)]
                if op == "shell":
                    dt, ok, exc = timed(tool.shell)
                    good = exc is None and ok
                elif op == "download_1MB":
                    dt, data, exc = timed(lambda: tool.download(blob))
                    good = exc is None and sha(data) == blob_sha
                else:
                    target = f"/home/{args.user}/bench/up/{tool.tool[:3]}_{tool.how[:3]}_{i}.bin"
                    dt, _, exc = timed(lambda: tool.upload(up, local, target))
                    good = exc is None and setup.remote_sha(target) == sha(up)
                    if exc is None and getattr(tool, "verify_s", 0.0):
                        verify.setdefault(id(tool), []).append(
                            tool.verify_s * 1000.0)
                    if exc is None and getattr(tool, "check_s", 0.0):
                        checks.setdefault(id(tool), []).append(tool.check_s * 1000.0)
                if exc is not None:
                    print(f"    {tool.tool} ({tool.how}) {op}: {exc}", flush=True)
                times.append(dt)
                acc[id(tool)] = (times, errors + (0 if good else 1))
        for tool in tools:
            times, errors = acc[id(tool)]
            got = verify.get(id(tool))
            parts = None
            if got:
                # Split out so the table can show both the whole operation
                # and the part the other tools simply do not perform.
                parts = {"verify_ms": round(statistics.median(got), 2),
                         "transfer_ms": round(
                             statistics.median([t * 1000 for t in times])
                             - statistics.median(got), 2)}
            if checks.get(id(tool)):
                # Checked inside the one reply: no round trip of its own.
                parts = {"check_in_reply": True,
                         "client_sha256_ms": round(statistics.median(checks[id(tool)]), 3)}
            rows.append(row(cond, op, tool, times, errors, parts))
            print(f"  {tool.tool} ({tool.how}) {op} {rows[-1]['median_ms']} ms, "
                  f"errors {errors}", flush=True)
    return rows


def measure_skill(setup: Setup, cond: int, args, token: str) -> list[dict]:
    rows = []
    makers = [lambda: BifrostSkill(setup, "paramiko"), lambda: BifrostSkill(setup, "binary"),
              lambda: BifrostSkill(setup, "tcp"),
              lambda: VblSkill(setup, token), lambda: SkillbridgeSkill(setup, False),
              lambda: SkillbridgeSkill(setup, True)]
    for make in makers:
        times, errors, opens = [], 0, []
        tool = make()
        for _ in range(args.cold):
            tool = make()
            t0 = time.perf_counter()
            try:
                tool.open()
                opened = time.perf_counter()
                good = tool.call("plus(1 1)") == expected_reply(tool.tool, None)
            except Exception as exc:   # noqa: BLE001
                print(f"    {tool.tool} connect_skill: {exc}", flush=True)
                opened, good = time.perf_counter(), False
            times.append(time.perf_counter() - t0)
            opens.append(round((opened - t0) * 1000.0, 2))
            errors += 0 if good else 1
            try:
                tool.close()
            except Exception as exc:   # noqa: BLE001
                print(f"    {tool.tool} close: {exc}", flush=True)
        rows.append(row(cond, "connect_skill", tool, times, errors,
                        parts={"open_ms": opens}))
        print(f"  {tool.tool} ({tool.how}) connect_skill {rows[-1]['median_ms']} ms "
              f"(open {statistics.median(opens)} ms), errors {errors}", flush=True)

    tools = [make() for make in makers]
    try:
        rows += warm_skill(cond, args, tools)
    finally:
        for tool in tools:
            tool.close()
    return rows


def warm_skill(cond: int, args, tools) -> list[dict]:
    rows = []
    for tool in tools:
        tool.open()
        tool.call("plus(1 1)")
    plan = [("skill_small", None, args.repeats), ("skill_100kB", 100_000, args.repeats_big),
            ("skill_1MB", 1_000_000, args.repeats_big)]
    for op, size, n in plan:
        code = "plus(1 1)" if size is None else f"benchBytes({size})"
        acc = {id(t): ([], 0) for t in tools}
        checks: dict = {}
        for _ in range(n):
            for tool in tools:
                times, errors = acc[id(tool)]
                dt, got, exc = timed(lambda: tool.call(code))
                good = exc is None and got == expected_reply(tool.tool, size)
                if exc is not None:
                    print(f"    {tool.tool} ({tool.how}) {op}: {exc}", flush=True)
                elif getattr(tool, "check_s", 0.0):
                    checks.setdefault(id(tool), []).append(tool.check_s * 1000.0)
                times.append(dt)
                acc[id(tool)] = (times, errors + (0 if good else 1))
        for tool in tools:
            times, errors = acc[id(tool)]
            parts = None
            if checks.get(id(tool)):
                # Building the checksummed ag_rq line, timed apart; the far
                # side's check is the stand-in's (agent.il's ag_adler on a
                # real Virtuoso, not timed here).
                parts = {"checksum_ms": round(statistics.median(checks[id(tool)]), 4)}
            rows.append(row(cond, op, tool, times, errors, parts))
            print(f"  {tool.tool} ({tool.how}) {op} {rows[-1]['median_ms']} ms, "
                  f"errors {errors}", flush=True)
    return rows


def start_standin(setup: Setup, kind: str, path: str, port: int | str) -> subprocess.Popen:
    proc = subprocess.Popen(
        ["ssh", "-F", str(setup.config), "direct",
         f"cd ~/bench && exec python3 standin.py {kind} {path} {port}"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    line = proc.stdout.readline().strip()
    if line != f"ready {port}":
        proc.kill()
        raise RuntimeError(f"{kind} stand-in did not start: {line!r}")
    return proc


@contextlib.contextmanager
def rig(args, work: Path, blob: bytes | None = None, python_helper: Path | None = None):
    """The EDA host as a run needs it, and cleared after: each tool's helper
    and its stand-in started, Bifrost's two scripts in ~/.bifrost, the TCP
    relay up. Untimed. Yields the Setup, virtuoso-bridge-lite's daemon token
    and the cores kept for the server side (none where the machine lacks
    them). benchmark/tasks/race.py runs on the same rig. *python_helper*: also
    the relay helper in Python (benchmark/experiments), as ~/.bifrost/py/ag_relay.sh
    with its own relay directory and stand-in, for an experiment."""
    if not listening(args.port):
        # A container that clears its processes takes the SSH server with it.
        raise SystemExit(f"nothing listens on port {args.port}: start the benchmark's SSH "
                         "server first (benchmark/REPORT.md, section 5, has the commands)")
    setup = Setup(args, work)
    # Bifrost's two scripts go where Bifrost puts them, ~/.bifrost.
    setup.ssh("rm -rf ~/bench ~/.virtuoso-bridge ~/.bifrost && "
              "mkdir -p ~/bench/data ~/bench/up ~/bench/sb ~/.bifrost && chmod 700 ~/.bifrost")
    setup.scp(str(args.vbl / "src/virtuoso_bridge/virtuoso/basic/resources"), "bench/vbl")
    setup.scp(str(args.skillbridge / "skillbridge/server/python_server.py"), "bench/sb/")
    setup.scp(str(HERE / "standin.py"), "bench/")
    if blob is not None:
        (work / "blob_1MB.bin").write_bytes(blob)
        setup.scp(str(work / "blob_1MB.bin"), "bench/data/")
    setup.scp(str(REPO / "skill" / "ag_relay.sh"), ".bifrost/")
    setup.scp(str(REPO / "skill" / "ag_tcp.py"), ".bifrost/")
    procs = []
    try:
        procs.append(start_standin(setup, "vbl", "~/bench/vbl", VBL_PORT))
        procs.append(start_standin(setup, "skillbridge", "~/bench/sb/python_server.py", SB_PORT))
        procs.append(start_standin(setup, "skillbridge", "~/bench/sb/python_server.py", SB_ID))
        procs.append(start_standin(setup, "bifrost", f"{setup.bifrost}/ag_relay.sh",
                                   f"{setup.bifrost}/relay"))
        if python_helper is not None:
            # Named ag_relay.sh too, so the teardown below stops it by name.
            setup.ssh("mkdir -p ~/.bifrost/py")
            setup.scp(str(python_helper), ".bifrost/py/ag_relay.sh")
            setup.python_helper = (f"{setup.bifrost}/py/ag_relay.sh", f"{setup.bifrost}/relay_py")
            procs.append(start_standin(setup, "bifrost", *setup.python_helper))
        token = setup.ssh("cat ~/.virtuoso-bridge/bridge_token").stdout.decode().strip()
        # The TCP relay, started as tcp_relay("start") starts it (nohup, detached),
        # on 127.0.0.1, with an idle limit longer than the run. Its hello is read
        # here over SSH; Bifrost reads it through the pixel channel.
        setup.ssh("cd ~/.bifrost; nohup python3 ag_tcp.py --bind 127.0.0.1 --port 0 "
                  "--idle 7200 > tcp.log 2>&1 < /dev/null &")
        for _ in range(200):
            hello = setup.ssh("cat ~/.bifrost/tcp.hello 2>/dev/null; true").stdout.decode().split()
            if len(hello) == 4 and hello[0] == "AGTCP":
                setup.tcp_hello = (int(hello[1]), hello[2], hello[3])
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("ag_tcp.py did not write its hello")
        cores = server_cores(args.server_cores)
        if not cores:
            print(f"note: cores {args.server_cores} are not available here, so the\n"
                  f"      server and client share "
                  f"{sorted(os.sched_getaffinity(0))}. Recorded in the results.",
                  flush=True)
        yield setup, token, cores
    finally:
        for proc in procs:
            proc.kill()
        setup.write_config(args.port)
        setup.ssh("pkill -u $(id -u) -f '[s]tandin.py'; pkill -u $(id -u) -f '[r]amic_bridge_daemon'; "
                  "pkill -u $(id -u) -f '[p]ython_server.py'; pkill -u $(id -u) -f '[a]g_tcp.py'; "
                  "pkill -u $(id -u) -f '[a]g_relay.sh'; rm -rf ~/.bifrost; true")


@contextlib.contextmanager
def delayed(setup: Setup, args, cores: list[int], rtt: int):
    """*rtt* ms of round trip in front of the SSH server, the TCP relay and
    virtuoso-bridge-lite's daemon (none for 0), the same delay.py in front of
    each; in front of the daemon it also charges each new connection its TCP
    handshake (``--handshake``), as that client connects once per call. Yields
    the condition as the results record it."""
    proxies = []
    try:
        if rtt:
            for listen, target, extra in ((PROXY_PORT, args.port, []),
                                          (TCP_PROXY_PORT, setup.tcp_hello[0], []),
                                          (VBL_PROXY_PORT, VBL_PORT, ["--handshake"])):
                proxy = subprocess.Popen(
                    pinned(cores, [sys.executable, str(HERE / "delay.py"),
                                   str(listen), str(target), str(rtt / 2)] + extra),
                    stdout=subprocess.PIPE, text=True)
                proxies.append(proxy)
                if proxy.stdout.readline().strip() != f"ready {listen}":
                    raise RuntimeError("delay proxy did not start")
            setup.write_config(PROXY_PORT)
            setup.tcp_port, setup.vbl_port = TCP_PROXY_PORT, VBL_PROXY_PORT
        else:
            setup.write_config(args.port)
            setup.tcp_port, setup.vbl_port = setup.tcp_hello[0], VBL_PORT
        print(f"round trip +{rtt} ms", flush=True)
        yield {"rtt_ms": rtt, "how": "loopback" if not rtt else
               f"delay.py in front of the SSH server and each port reached without it, "
               f"{rtt / 2:g} ms each way"}
    finally:
        VblSsh(setup, "openssh").exit_master()
        for proxy in proxies:
            proxy.terminate()
            proxy.wait()


def environment(args, cores: list[int]) -> dict:
    """Where a run ran, as its results record it (bench.py and tasks/race.py)."""
    import paramiko  # noqa: F401
    sshd = subprocess.run(["ssh", "-V"], capture_output=True, text=True).stderr.strip()
    return {
        "date": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "machine": f"{platform.machine()}, {os.cpu_count()} cores; client on "
                   f"cores {sorted(os.sched_getaffinity(0))}; "
                   + f"SSH server on cores {sshd_cores(args.port)}; "
                   + (f"delay proxy pinned to cores {cores}" if cores else
                      "delay proxy unpinned, because the cores asked for "
                      f"({args.server_cores}) do not exist here. Client "
                      "and server therefore share cores, so each "
                      "measurement carries scheduling noise and absolute "
                      "times run higher than on a machine with cores to "
                      "spare. Comparisons between tools remain like for "
                      "like: every tool ran under the same arrangement"),
        "python": platform.python_version(), "paramiko": paramiko.__version__,
        "openssh": sshd,
        "ssh_server": f"OpenSSH sshd on 127.0.0.1:{args.port}, one account, "
                      "an ed25519 key, the stock host keys",
        "stand_in": "standin.py answers each SKILL request at once (no Virtuoso); "
                    "for Bifrost it also checks each call's checksum and wraps the "
                    "answer into 108-column lines, as agent.il does",
        "tcp_relay": "ag_tcp.py on 127.0.0.1, TLS 1.2+ with its own certificate "
                     "(pinned by fingerprint) and token; the same delay.py in front "
                     "of it in the 20 ms condition",
    }


def tool_versions(args) -> dict:
    """Each tool's version or commit; Bifrost's says whether what ran had
    changes not yet committed."""
    import bifrost_mcp  # noqa: F401
    return {
        "Bifrost": {"version": bifrost_mcp.__version__, "commit": git_head(REPO),
                    "uncommitted_changes": git_dirty(REPO)},
        "virtuoso-bridge-lite": {"source": "github.com/Arcadia-1/virtuoso-bridge-lite",
                                 "commit": git_head(args.vbl)},
        "skillbridge": {"source": "github.com/unihd-cag/skillbridge",
                        "commit": git_head(args.skillbridge)},
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vbl", type=Path, required=True, help="virtuoso-bridge-lite checkout")
    ap.add_argument("--skillbridge", type=Path, required=True, help="skillbridge checkout")
    ap.add_argument("--user", default="eda")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--key", default=str(Path.home() / ".ssh" / "bench_key"))
    ap.add_argument("--rtt", default="0,20", help="round trips to add, ms (0 = loopback)")
    ap.add_argument("--server-cores", default="2,3",
                    help="cores for the SSH server and delay proxy; ignored, "
                         "with a note in the results, if the machine lacks them")
    ap.add_argument("--cold", type=int, default=10)
    ap.add_argument("--repeats", type=int, default=30)
    ap.add_argument("--repeats-big", type=int, default=10)
    ap.add_argument("--out", type=Path, default=REPO / "benchmark" / "results" / "competitors.json")
    args = ap.parse_args()

    sys.path.insert(0, str(HERE))
    # Every tool's modules are imported before the clock starts, so no cold
    # row pays for an import.
    import paramiko  # noqa: F401
    import bifrost_mcp  # noqa: F401
    import bifrost_mcp.ciw  # noqa: F401
    import bifrost_mcp.journal  # noqa: F401
    import bifrost_mcp.relay  # noqa: F401
    import bifrost_mcp.sshlink  # noqa: F401
    import bifrost_mcp.tcprelay  # noqa: F401
    import skillbridge  # noqa: F401
    import virtuoso_bridge.transport.ssh  # noqa: F401
    import virtuoso_bridge.virtuoso.basic.bridge  # noqa: F401

    work = Path(tempfile.mkdtemp(prefix="bench_competitors_"))
    rng = random.Random(2026)
    blob, up = rng.randbytes(1_000_000), rng.randbytes(100_000)
    rows, conditions = [], []
    try:
        with rig(args, work, blob) as (setup, token, cores):
            for rtt in [int(x) for x in args.rtt.split(",") if x.strip()]:
                with delayed(setup, args, cores, rtt) as condition:
                    conditions.append(condition)
                    rows += measure_ssh(setup, rtt, args, sha(blob), up)
                    rows += measure_skill(setup, rtt, args, token)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    out = {
        "what": "Bifrost, virtuoso-bridge-lite and skillbridge over SSH: commands, "
                "files and SKILL calls, each through its own code",
        "environment": environment(args, cores),
        "tools": tool_versions(args),
        "ops": OPS,
        "conditions": conditions,
        "repeats": {"cold": args.cold, "small": args.repeats, "big": args.repeats_big},
        "rows": rows,
        "not_available": NOT_AVAILABLE,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
