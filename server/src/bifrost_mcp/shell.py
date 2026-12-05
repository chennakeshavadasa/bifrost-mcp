"""Running a command on the EDA box and getting its output back exactly.

This is the piece that makes the rest of the EDA flow reachable. A bridge
with SSH gets a shell for free; over VNC a shell looked like something you
could only squint at through OCR. It is not: redirect the command's output to
a file, have the remote side block until it finishes, and read the file back
through the colour channel. stdout, stderr and the exit status all come back
byte-exact.

With that in place, everything that is a command rather than a SKILL call --
SOS check-in and check-out, GDS streaming, log inspection, netlist diffs,
running somebody's existing scripts -- stops being a special case.

The power of it is the reason for the guard rails below. A command that only
reads is waved through; anything that can change the machine needs saying so
out loud; and a short list of ways to ruin someone's afternoon is refused
outright, confirmation or not.
"""

from __future__ import annotations

import re
import secrets
import shlex
import time
from dataclasses import dataclass, field

from . import remote as R
from .config import Config
from .errors import PolicyViolation, VVError
from .guard import Guard
from .journal import Journal
from .terminal import Terminal

#: Refused however the call is made. These are not "dangerous if misused";
#: they are things with no legitimate place in an agent session.
NEVER = (
    r"\brm\s+(-[a-zA-Z]*\s+)*/(\s|$)",      # rm on the root
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r",   # rm -rf
    r"\bmkfs\b", r"\bfdisk\b", r"\bdd\s+if=", r"\bshutdown\b", r"\breboot\b",
    r"\bhalt\b", r"\binit\s+0\b", r":\(\)\s*\{", r"\bchmod\s+-R\s+777\s+/",
    r">\s*/dev/sd", r"\buserdel\b", r"\bpasswd\b", r"\bkillall5\b",
    r"\bchown\s+-R\s+\S+\s+/(\s|$)",
)

#: Commands that only look. Anything whose first word is here runs without a
#: confirmation, because reading a log should not need ceremony.
READ_ONLY = frozenset({
    "ls", "cat", "head", "tail", "grep", "egrep", "fgrep", "find", "wc",
    "md5sum", "sha1sum", "cksum", "stat", "file", "du", "df", "ps", "which",
    "command", "type", "echo", "printf", "date", "env", "printenv", "uname",
    "hostname", "whoami", "id", "pwd", "readlink", "realpath", "dirname",
    "basename", "sort", "uniq", "cut", "awk", "sed", "diff", "cmp", "test",
    "true", "false", "sleep", "uptime", "free", "vmstat", "nproc", "tr",
    "od", "xxd", "strings", "zcat", "gunzip", "tar", "ldd", "nm",
    # X enquiry. These only ask the display server what windows exist, which
    # is how a blocked CIW is diagnosed without guessing from pixels.
    "xwininfo", "xdpyinfo", "xprop", "xlsclients",
    # Licence enquiry. lmstat and lmutil only read the server's
    # status; checking out and releasing are other binaries.
    "lmstat", "lmutil",
})

#: What a finished run leaves at the end of its output file.
RC_MARKER = "AGRC="


@dataclass
class ShellResult:
    command: str
    exit_code: int | None
    stdout: str
    bytes_read: int = 0
    truncated: bool = False
    seconds: float = 0.0
    frames: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def as_dict(self) -> dict:
        payload = {
            "command": self.command,
            "exit_code": self.exit_code,
            "ok": self.ok,
            "output": self.stdout,
            "bytes": self.bytes_read,
            "seconds": self.seconds,
            "exact": True,
        }
        if self.truncated:
            payload["truncated"] = True
        if self.frames:
            payload["frames"] = self.frames
        if self.notes:
            payload["notes"] = self.notes
        return payload


def first_word(command: str) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        return command.strip().split()[0] if command.strip() else ""
    for part in parts:
        if "=" in part and not part.startswith(("-", "/")):
            continue            # leading VAR=value assignments
        return part.split("/")[-1]
    return ""


#: Options that turn a reading command into a writing one. ``find`` is the
#: classic: its first word is harmless and ``-exec rm {} ;`` is not.
ESCAPE_HATCHES = ("-exec", "-execdir", "-delete", "-ok", "-okdir", "xargs")

#: Redirections that discard output rather than writing anything.
_HARMLESS_REDIRECTS = ("2>/dev/null", "2> /dev/null", ">/dev/null",
                       "> /dev/null", "2>&1")


def is_read_only(command: str) -> bool:
    """True when every part of the command plainly only looks at things.

    Checked segment by segment, because ``wc -l f; head -2 f`` is as
    harmless as either half, while ``cat f | sh`` is not. Command
    substitution is never considered read-only: it can hide anything.
    """
    if "`" in command or "$(" in command:
        return False
    lowered = command.lower()
    if any(hatch in lowered.split() for hatch in ESCAPE_HATCHES):
        return False
    stripped = command
    for redirect in _HARMLESS_REDIRECTS:
        stripped = stripped.replace(redirect, " ")
    if ">" in stripped or "<" in stripped:
        return False
    segments = [s for s in re.split(r"\|\||&&|;|\|", stripped) if s.strip()]
    if not segments:
        return False
    return all(first_word(segment) in READ_ONLY for segment in segments)


def vet(command: str) -> None:
    """Refuse the things that should never run, whatever the caller says."""
    if not command.strip():
        raise VVError("empty command")
    if "\n" in command or "\r" in command:
        raise VVError(
            "a shell command must be a single line; put a multi-line script in "
            "a file, upload it, and run that"
        )
    lowered = " " + command.strip() + " "
    for pattern in NEVER:
        if re.search(pattern, lowered, re.IGNORECASE):
            raise PolicyViolation(
                f"refusing to run this: it matches {pattern!r}, which is on the "
                "never-run list. That list is not about being careful, it is "
                "about commands with no legitimate place in an agent session."
            )


def require_confirm(command: str, confirm: bool) -> bool:
    """Refuse a command that may change something unless it was confirmed.

    The same rule on every channel: a faster transport is not a reason to
    ask fewer questions. Returns whether the command is read-only.
    """
    read_only = is_read_only(command)
    if not read_only and not confirm:
        raise PolicyViolation(
            f"{command!r} is not obviously a read-only command, so it needs "
            "confirm=true. Say what it will change before you set it. "
            f"(Commands treated as read-only start with one of: "
            f"{', '.join(sorted(list(READ_ONLY)[:12]))} ...)"
        )
    return read_only


class RemoteShell:
    """Exact command execution on the EDA box."""

    def __init__(
        self,
        terminal: Terminal,
        pixel,
        cfg: Config,
        guard: Guard,
        journal: Journal,
    ) -> None:
        self.terminal = terminal
        self.pixel = pixel
        self.cfg = cfg
        self.guard = guard
        self.journal = journal

    def run(
        self,
        command: str,
        *,
        confirm: bool = False,
        timeout_s: float = 120.0,
        max_bytes: int = 60_000,
        workdir: str | None = None,
    ) -> ShellResult:
        """Run *command*, returning its output and exit status exactly."""
        vet(command)
        self.guard.vet_text(command)
        self.guard.pdk.vet_command(command)
        read_only = require_confirm(command, confirm)
        self.terminal.prepare()

        token = secrets.token_hex(4)
        out = f"/tmp/ag_sh_{token}.out"
        quoted_out = R.sh_path(out)
        prefix = f"cd {R.sh_path(workdir)} && " if workdir else ""
        # The braces keep redirection applying to the whole command, and the
        # marker line is what the reader waits for: it only appears once the
        # command has actually finished.
        wrapped = (
            f"{{ {prefix}{command} ; }} > {quoted_out} 2>&1; "
            f"echo \"{RC_MARKER}$?\" >> {quoted_out}"
        )
        started = time.monotonic()
        self.terminal.send(wrapped)
        self.journal.record("shell_run", command=command, token=token,
                            read_only=read_only)

        notes: list[str] = []
        try:
            read = self.pixel.read_file(
                out, wait_for=RC_MARKER, wait_timeout_s=timeout_s
            )
            text = read.text
            frames = read.frames
        except VVError as exc:
            self.terminal.send(f"rm -f {quoted_out}")
            raise VVError(
                f"the command was sent but its output could not be read back: "
                f"{exc}\nIt may still be running. Check with: "
                f"shell_run('tail -5 {out}')"
            ) from exc

        exit_code, stdout = _split_marker(text)
        if exit_code is None:
            notes.append(
                f"no {RC_MARKER} marker found, so the command may not have "
                "finished before the output was read"
            )
        truncated = False
        if len(stdout) > max_bytes:
            stdout = stdout[:max_bytes]
            truncated = True
            notes.append(
                f"output truncated to {max_bytes} bytes; redirect to a file and "
                "read the part you need"
            )
        self.terminal.send(f"rm -f {quoted_out}")

        result = ShellResult(
            command=command, exit_code=exit_code, stdout=stdout,
            bytes_read=len(read.data), truncated=truncated,
            seconds=round(time.monotonic() - started, 1), frames=frames,
            notes=notes,
        )
        self.journal.record("shell_result", command=command,
                            exit_code=exit_code, bytes=result.bytes_read)
        return result

    def capture(
        self,
        command: str,
        remote_path: str,
        *,
        confirm: bool = False,
        timeout_s: float = 600.0,
    ) -> ShellResult:
        """Run a long command, leaving its output in a file to read later.

        For anything that produces more than a screenful or takes minutes --
        a stream-out, a regression run -- this is the right shape: start it,
        come back, read the file in pages.
        """
        vet(command)
        self.guard.vet_confirm(confirm, f"running {command!r} in the background")
        self.terminal.prepare()
        quoted = R.sh_path(remote_path)
        wrapped = (
            f"( {{ {command} ; }} > {quoted} 2>&1; "
            f"echo \"{RC_MARKER}$?\" >> {quoted} ) &"
        )
        self.terminal.send(wrapped)
        self.journal.record("shell_capture", command=command, path=remote_path)
        return ShellResult(
            command=command, exit_code=None, stdout="",
            notes=[f"started in the background, writing to {remote_path}. "
                   f"It is finished when the file ends with {RC_MARKER}. "
                   f"Read it with read_remote_file."],
        )


def _split_marker(text: str) -> tuple[int | None, str]:
    """Pull the trailing AGRC=<n> line off the captured output."""
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index].strip()
        if line.startswith(RC_MARKER):
            try:
                code = int(line[len(RC_MARKER):].strip())
            except ValueError:
                continue
            return code, "\n".join(lines[:index])
    return None, text
