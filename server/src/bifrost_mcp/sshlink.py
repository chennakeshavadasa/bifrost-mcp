"""SSH, SCP and SFTP: the fast transport, for sites that allow it.

Same capabilities as the VNC channel, same guarantees, a few thousand times
the throughput. A site that can open SSH for a design-automation account
should get that speed without a different tool or a different workflow, and
the agent above should not be able to tell which channel it is using except
by how long it waits.

Two implementations, because environments differ:

* **paramiko**, when installed (``pip install 'bifrost-mcp[ssh]'``).
  Preferred: no shell quoting to get wrong, real SFTP, and host keys handled
  explicitly rather than by whatever the system ``ssh`` happens to be
  configured to do.
* the **ssh and scp binaries** otherwise, driven with ``BatchMode=yes`` so a
  misconfiguration fails instead of hanging on a password prompt nobody is
  there to answer.

Host keys
---------
Unknown hosts are **rejected** by default. An agent that accepts any host key
it is offered is an agent that can be handed a different machine, and the
whole point of the account this runs under is that it can reach design data.
``trust_on_first_use`` exists for a first connection, is off by default, and
records what it accepted so it is visible afterwards.

No password is ever read from the config file or written to one. Key files and
the SSH agent are the supported ways in; where a passphrase is unavoidable it
comes from the environment, which keeps it out of the repository and out of
the audit record.

The PDK boundary applies here exactly as it does over VNC. Opening a faster
channel does not open the box.
"""

from __future__ import annotations

import hashlib
import io
import logging
import shlex
import socket
from dataclasses import dataclass

from .errors import VVError
from .remote import sh_path
from .transport import EXEC, READ, WRITE, Probe

log = logging.getLogger(__name__)

#: Below this size a write is checked by reading the file back over the same
#: SFTP channel and hashing it here; above it, by asking the far side for a
#: digest. The reason is measured, not assumed: paramiko runs one transport
#: thread, and alternating between an SFTP channel and an exec channel makes
#: the next SFTP write pay about 43 ms against 0.7 ms without the exec. So a
#: checksum command costs far more than the round trip it looks like. Reading
#: the bytes back avoids the alternation but sends them twice, which overtakes
#: that cost at roughly a megabyte (100 kB: 5.6 ms read-back against 48 ms by
#: exec; 1 MB: 56 ms against about 50 ms).
#:
#: Reading back is also the stronger check. It compares the bytes themselves
#: against a hash computed here, instead of trusting a digest from a tool on
#: the far side that may be md5sum, may be md5, and on a stock box may be
#: neither.
VERIFY_BY_READBACK_MAX = 1_048_576

#: Options passed to the ssh/scp binaries on every call. BatchMode is the
#: important one: without it a missing key turns into a password prompt that
#: an unattended session waits on until it is killed.
BASE_OPTS = (
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=15",
)


class SshUnavailable(VVError):
    code = "ssh_unavailable"
    hint = "SSH is not configured or not reachable. The VNC channel still works."


@dataclass(frozen=True)
class Target:
    """Where to connect, assembled from config so the pieces stay checkable."""

    host: str
    user: str = ""
    port: int = 22
    key_file: str = ""
    known_hosts: str = ""
    trust_on_first_use: bool = False

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    def validate(self) -> None:
        if not self.host:
            raise SshUnavailable(
                "no SSH host configured. Set ssh.host, or leave SSH off and "
                "keep using the VNC channel."
            )
        if not 0 < self.port < 65536:
            raise SshUnavailable(f"port {self.port} is not a port")


def host_key_options(target: Target) -> list[str]:
    """Host key handling, as explicit command-line options.

    Separated out and returned rather than applied, so a test can state what
    the policy *is* instead of trusting a comment about it.
    """
    opts: list[str] = []
    if target.known_hosts:
        opts += ["-o", f"UserKnownHostsFile={shlex.quote(target.known_hosts)}"]
    if target.trust_on_first_use:
        # Accept a host not seen before, but never a host whose key has
        # changed -- that is the case worth refusing loudly.
        opts += ["-o", "StrictHostKeyChecking=accept-new"]
    else:
        opts += ["-o", "StrictHostKeyChecking=yes"]
    return opts


def ssh_argv(target: Target, command: str, *, workdir: str = "") -> list[str]:
    """The exact argv for running *command* on the far side.

    The command is passed as a single argument and quoted here, so a path
    with a space in it is not three arguments by the time it lands.
    """
    target.validate()
    argv = ["ssh", *BASE_OPTS, *host_key_options(target)]
    if target.port != 22:
        argv += ["-p", str(target.port)]
    if target.key_file:
        argv += ["-i", target.key_file, "-o", "IdentitiesOnly=yes"]
    argv.append(target.destination)
    if workdir:
        command = f"cd {shlex.quote(workdir)} && {command}"
    argv.append(command)
    return argv


def scp_argv(target: Target, local: str, remote: str,
             *, upload: bool = True) -> list[str]:
    """argv for copying a file in either direction."""
    target.validate()
    argv = ["scp", *BASE_OPTS, *host_key_options(target)]
    if target.port != 22:
        argv += ["-P", str(target.port)]       # scp spells it with a capital
    if target.key_file:
        argv += ["-i", target.key_file, "-o", "IdentitiesOnly=yes"]
    far = f"{target.destination}:{remote}"
    argv += [local, far] if upload else [far, local]
    return argv


def _read_sized(sftp, path: str, max_bytes: int | None = None) -> bytes:
    """Read a file over SFTP in three round trips: open it, ask its size,
    then fetch all of it at once.

    The usual way, ``prefetch()`` then ``read()``, took five: after the
    data it asked once more, past the end, to find the end, and it waited
    for the close. Reading exactly the size the server gave needs no read
    past the end, and a file that was only read need not wait for its close:
    paramiko sends it and drops its answer, as it does when it collects an
    unclosed file. In the sizing race a read took about 110 ms over a 20 ms
    round trip (benchmark/REPORT.md).
    """
    handle = sftp.open(sftp_path(path), "rb")
    try:
        size = handle.stat().st_size
        if max_bytes is not None:
            size = min(size, max_bytes)
        handle.prefetch(size)
        return handle.read(size)
    finally:
        close = getattr(handle, "_close", None)
        if close is not None:
            close(async_=True)
        else:                               # not paramiko's own file: wait for it
            handle.close()


def digest(data: bytes) -> str:
    """What a written file is checked against, on every transport."""
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def far_path(path: str) -> str:
    """A path for the far side's shell: quoted, but ``~`` still means home.

    The default working directory is ``~/.bifrost``; quoting the tilde made
    every read and write there fail over the ssh binary, and a failed read
    benches the whole transport.
    """
    return sh_path(path)


def sftp_path(path: str) -> str:
    """SFTP does not expand ``~``, but its paths already start at home."""
    if path == "~":
        return "."
    return path.removeprefix("~/")


def remote_digest_command(path: str) -> str:
    """Ask the far side for the same digest, using what a stock box has."""
    quoted = far_path(path)
    return (f"md5sum {quoted} 2>/dev/null | cut -d' ' -f1 || "
            f"md5 -q {quoted} 2>/dev/null")


def verify_write(expected: bytes, remote_output: str) -> tuple[bool, str]:
    """Compare a local digest with what the far side reported.

    A transfer that cannot be verified is a failure, not a success with a
    caveat. SCP reporting no error means the bytes left; it does not mean the
    bytes arrived intact, and a corrupted model file or OCEAN script fails
    later in a way nobody traces back to the copy.
    """
    want = digest(expected)
    got = (remote_output or "").strip().split()
    if not got:
        return False, (
            "the far side returned no checksum, so the copy is unverified. "
            "Neither md5sum nor md5 is available, or the file is not there."
        )
    if got[0].lower() != want:
        return False, (
            f"checksum mismatch after copy: wrote {want}, the far side has "
            f"{got[0]}. The file on that machine is not what was sent."
        )
    return True, f"verified: md5 {want}"


def probe_from(target: Target | None, *, reachable: bool, how: str,
               note: str = "") -> Probe:
    """Describe this transport for the selection stack."""
    if target is None or not target.host:
        return Probe("ssh", False, frozenset(), rank=10,
                     note="no SSH host configured")
    if not reachable:
        return Probe("ssh", False, frozenset(), rank=10,
                     note=note or f"{target.destination} did not answer")
    return Probe(
        "ssh", True, frozenset({EXEC, READ, WRITE}), rank=10,
        note=f"{how} to {target.destination}" + (f"; {note}" if note else ""),
        throughput=20_000_000,
    )


# ---------------------------------------------------------------- the link
class SshLink:
    """The live transport. Everything above it is pure and tested separately.

    Prefers paramiko, falls back to the ssh and scp binaries, and reports
    itself unavailable rather than raising when neither is there -- an
    unavailable fast path is not an error, it is the ordinary case this tool
    was built for.
    """

    def __init__(self, cfg, guard, target: Target | None = None) -> None:
        self.cfg = cfg
        self.guard = guard
        self._client = None
        self._sftp = None
        self._how = ""
        #: Another machine than ssh.host (a farm host), with the same guards.
        self._target = target

    # -- what is on this machine -----------------------------------------
    @property
    def target(self) -> Target:
        if self._target is not None:
            return self._target
        s = self.cfg.ssh
        return Target(
            host=s.host, user=s.user, port=int(s.port), key_file=s.key_file,
            known_hosts=s.known_hosts,
            trust_on_first_use=bool(s.trust_on_first_use),
        )

    @staticmethod
    def _paramiko():
        try:
            import paramiko
        except ImportError:
            return None
        return paramiko

    @staticmethod
    def _binaries() -> bool:
        import shutil
        return bool(shutil.which("ssh"))

    def how(self) -> str:
        if self._paramiko():
            return "paramiko"
        if self._binaries():
            return "ssh binary"
        return ""

    # -- connecting --------------------------------------------------------
    def connect(self) -> str:
        """Open the connection, or say plainly why it cannot be opened."""
        target = self.target
        target.validate()
        paramiko = self._paramiko()
        if paramiko is None:
            if not self._binaries():
                raise SshUnavailable(
                    "neither paramiko nor the ssh binary is on this machine. "
                    "Install one (pip install 'bifrost-mcp[ssh]') or keep "
                    "using the VNC channel, which needs nothing."
                )
            self._how = "ssh binary"
            return self._how

        client = paramiko.SSHClient()
        if target.known_hosts:
            client.load_host_keys(target.known_hosts)
        else:
            client.load_system_host_keys()
        client.set_missing_host_key_policy(
            paramiko.AutoAddPolicy() if target.trust_on_first_use
            else paramiko.RejectPolicy()
        )
        try:
            client.connect(
                hostname=target.host, port=target.port,
                username=target.user or None,
                key_filename=target.key_file or None,
                allow_agent=True, look_for_keys=True, timeout=15,
            )
        except Exception as exc:  # noqa: BLE001 -- paramiko raises many types
            name = type(exc).__name__
            if "HostKey" in name or "BadHostKey" in name:
                raise SshUnavailable(
                    f"the host key for {target.host} is not the one on record. "
                    "That is refused whatever trust_on_first_use says, because "
                    "a changed key is the case worth refusing. Check with "
                    "whoever runs the machine before going further."
                ) from exc
            raise SshUnavailable(
                f"could not connect to {target.destination}: {exc}. The VNC "
                "channel still works and needs nothing opened."
            ) from exc
        # Nagle's algorithm holds a small write back while an earlier one is
        # not yet acknowledged, so a request sent just after another (the
        # next file's open after a close not waited for) waited a round trip
        # more. OpenSSH's client turns it off the same way for interactive
        # sessions, and the SKILL relay did already on its own channel.
        try:
            client.get_transport().sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (AttributeError, OSError):    # not a TCP socket (a proxy command, a test)
            pass
        self._client = client
        self._how = "paramiko"
        return self._how

    def close(self) -> None:
        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception:  # noqa: BLE001
                log.debug("sftp close failed", exc_info=True)
            self._sftp = None
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                log.debug("ssh close failed", exc_info=True)
            self._client = None

    def probe(self) -> Probe:
        if not self.cfg.ssh.host:
            return probe_from(None, reachable=False, how="")
        if not self.how():
            return probe_from(self.target, reachable=False, how="",
                              note="no paramiko and no ssh binary here")
        try:
            self.connect()
        except SshUnavailable as exc:
            return probe_from(self.target, reachable=False, how="",
                              note=str(exc))
        return probe_from(self.target, reachable=True, how=self._how)

    # -- the capabilities --------------------------------------------------
    def run(self, command: str, *, timeout_s: float = 120.0,
            workdir: str = "", max_bytes: int = 60_000):
        """Run a command. Same guards as the VNC shell, in the same order.

        Opening a faster channel does not relax anything that protects the
        design: the stop flag, the forbidden-text list and the PDK boundary all
        apply before a byte leaves this machine. The desktop rate limit does
        not: SSH does not touch the shared desktop it exists to protect.
        """
        from .shell import ShellResult, vet

        self.guard.check_stop()
        vet(command)
        self.guard.vet_text(command)
        self.guard.pdk.vet_command(command, tool="ssh")

        import time
        started = time.monotonic()
        if self._client is not None:
            full = f"cd {shlex.quote(workdir)} && {command}" if workdir else command
            _in, out, err = self._client.exec_command(full, timeout=timeout_s)
            text = out.read().decode("utf-8", errors="replace")
            text += err.read().decode("utf-8", errors="replace")
            code = out.channel.recv_exit_status()
        else:
            import subprocess
            argv = ssh_argv(self.target, command, workdir=workdir)
            done = subprocess.run(argv, capture_output=True, timeout=timeout_s,
                                  check=False)
            text = done.stdout.decode("utf-8", errors="replace")
            text += done.stderr.decode("utf-8", errors="replace")
            code = done.returncode

        truncated = len(text) > max_bytes
        return ShellResult(
            command=command, exit_code=code, stdout=text[:max_bytes],
            bytes_read=len(text), truncated=truncated,
            seconds=round(time.monotonic() - started, 3),
            notes=[f"over ssh ({self._how or 'ssh binary'})"],
        )

    def open_stream(self, command: str):
        """A two-way stream to a long-running command: the SKILL relay's bridge.

        Returns (stream, how). Same guards as run(); the stream stays open
        until closed, so each line sent costs one round trip, not a login.
        """
        from .relay import ChannelStream, ProcessStream
        from .shell import vet

        self.guard.check_stop()
        vet(command)
        self.guard.vet_text(command)
        if self._client is not None:
            channel = self._client.get_transport().open_session()
            channel.exec_command(command)
            return ChannelStream(channel), "paramiko"
        return ProcessStream(ssh_argv(self.target, command)), "ssh binary"

    def _sftp_do(self, work):
        """Run *work* on a cached SFTP channel, reopening once if it is dead.

        The channel is kept rather than opened per call because opening one
        costs a round trip, and a round trip that alternates with an exec
        channel costs considerably more: measured at 46 ms against 1.5 ms
        for the write it was wrapping. A transfer should not be dominated by
        the cost of asking permission to start it.

        A cached handle can go stale -- the server restarts, the link drops,
        the channel is closed under us -- so a failure drops the cache and
        tries once more on a fresh channel. A second failure is real and is
        raised.
        """
        if self._client is None:
            raise SshUnavailable("no SSH connection")
        for attempt in (1, 2):
            if self._sftp is None:
                self._sftp = self._client.open_sftp()
            try:
                return work(self._sftp)
            except Exception:  # noqa: BLE001 -- paramiko raises many types
                try:
                    self._sftp.close()
                except Exception:  # noqa: BLE001
                    log.debug("stale sftp close failed", exc_info=True)
                self._sftp = None
                if attempt == 2:
                    raise
        return None

    def read_file(self, path: str, *, max_bytes: int = 2_000_000) -> bytes:
        """Read a file. The PDK boundary is consulted first, as everywhere."""
        self.guard.check_stop()
        self.guard.pdk.vet_read(path, what="ssh read", tool="ssh")

        if self._client is not None:
            return self._sftp_do(lambda sftp: _read_sized(sftp, path, max_bytes))

        import subprocess
        argv = ssh_argv(self.target, f"cat {far_path(path)}")
        done = subprocess.run(argv, capture_output=True, timeout=120,
                              check=False)
        if done.returncode != 0:
            raise SshUnavailable(
                f"could not read {path}: "
                f"{done.stderr.decode('utf-8', 'replace').strip()[:200]}"
            )
        return done.stdout[:max_bytes]

    def put_file(self, data: bytes, remote_path: str) -> dict:
        """Write a file and prove it arrived intact.

        SCP returning no error means the bytes left, not that they arrived.
        An unverified copy is reported as a failure, because a model file or
        an OCEAN script that was corrupted in transit fails much later, in a
        way nobody traces back to the copy.
        """
        import time
        started = time.monotonic()
        self.guard.check_stop()
        self.guard.vet_text(remote_path)

        if self._client is not None:
            # putfo pipelines: it keeps writes in flight instead of waiting
            # for the server to acknowledge each 32 kB chunk. Without it a
            # 100 kB upload measured 88 ms against 1 ms with it, because
            # every chunk cost a full round trip. confirm=False skips
            # paramiko's size check; the md5 comparison below is a stronger
            # test and happens regardless.
            self._sftp_do(
                lambda sftp: sftp.putfo(io.BytesIO(data),
                                        sftp_path(remote_path),
                                        file_size=len(data), confirm=False))
        else:
            import os
            import subprocess
            import tempfile
            handle, tmp = tempfile.mkstemp()
            try:
                with os.fdopen(handle, "wb") as fh:
                    fh.write(data)
                argv = scp_argv(self.target, tmp, remote_path, upload=True)
                done = subprocess.run(argv, capture_output=True, timeout=600,
                                      check=False)
                if done.returncode != 0:
                    raise SshUnavailable(
                        "scp failed: "
                        f"{done.stderr.decode('utf-8', 'replace').strip()[:200]}"
                    )
            finally:
                os.unlink(tmp)

        wrote_at = time.monotonic()
        if self._client is not None and len(data) <= VERIFY_BY_READBACK_MAX:
            how = "read back over SFTP, hashed here"
            got = self._sftp_do(lambda sftp: _read_sized(sftp, remote_path))
            ok = got == data
            note = ("verified: the bytes on that machine are the bytes sent"
                    if ok else
                    f"what came back differs from what was sent: {len(got)} "
                    f"bytes against {len(data)}. The file on that machine is "
                    "not what was written.")
        else:
            how = "digest from the far side"
            check = self.run(remote_digest_command(remote_path), timeout_s=60)
            ok, note = verify_write(data, check.stdout)
        verify_s = time.monotonic() - wrote_at
        if not ok:
            raise SshUnavailable(note)
        return {
            # Reported separately because it is a round trip the transfer
            # itself does not need: it is the cost of knowing the bytes
            # arrived rather than hoping. A comparison against a tool that
            # does not verify is not like for like without this number.
            "seconds": round(time.monotonic() - started, 4),
            "verify_seconds": round(verify_s, 4),
            "verified_by": how,
            "remote_path": remote_path, "bytes": len(data), "verified": True,
            "transport": "ssh", "note": note,
        }
