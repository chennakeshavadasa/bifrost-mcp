"""The clipboard as a read channel, where the site has left it on.

RFB carries a server-to-client cut-text message. Sites that lock a desktop
down very often disable *paste into* the session and leave copy *out* of it
alone, because copying out of a machine you are already looking at does not
feel like a hole to whoever wrote the policy. Where that is the case it is a
byte-exact text channel for free, hundreds of times faster than painting the
same bytes as coloured cells and reading them back out of the framebuffer.

It is read-only and text-only, which is exactly the shape of the problem it
solves: results come back far more often than files go out, and results are
text.

Nothing here assumes the channel works. It is measured, once, by copying a
nonce on the far side and seeing whether it arrives -- and measured again if
it ever stops, because a policy can change under a running session.

The far side needs one of xclip, xsel or xcopy to put text on the X
selection. A stock RHEL desktop usually has one; when it has none this
transport reports itself unavailable and the pixel channel carries on.
"""

from __future__ import annotations

import secrets
import shlex

from .transport import READ, Probe

#: Tools that can put text on the X clipboard, best first. xclip is the most
#: common; xsel is the usual alternative.
COPY_TOOLS = (
    ("xclip", "xclip -selection clipboard -i {path}"),
    ("xsel", "xsel --clipboard --input < {path}"),
)

#: A nonce long enough that a stale clipboard cannot be mistaken for a fresh
#: reply, and plain enough to survive any encoding on the way.
NONCE_BYTES = 12


def copy_command(tool: str, path: str) -> str:
    """The command that puts a file's contents on the far side's clipboard."""
    for name, template in COPY_TOOLS:
        if name == tool:
            return template.format(path=shlex.quote(path))
    raise ValueError(f"unknown clipboard tool {tool!r}")


def copy_text_command(tool: str, text: str) -> str:
    """Put a literal string on the clipboard, for probing."""
    quoted = shlex.quote(text)
    if tool == "xclip":
        return f"printf %s {quoted} | xclip -selection clipboard -i"
    if tool == "xsel":
        return f"printf %s {quoted} | xsel --clipboard --input"
    raise ValueError(f"unknown clipboard tool {tool!r}")


def make_nonce() -> str:
    return "vvclip-" + secrets.token_hex(NONCE_BYTES)


def probe_result(tool: str | None, arrived: str | None,
                 nonce: str) -> Probe:
    """Turn one probe attempt into a transport description.

    The nonce has to come back *exactly*. Anything else -- nothing, stale
    text, a truncated copy -- means this channel cannot be trusted to carry a
    result, and a read channel that is right most of the time is worse than
    one that is absent, because nobody checks it.
    """
    if tool is None:
        return Probe("clipboard", False, frozenset(), rank=30,
                     note="no xclip or xsel on the machine")
    if arrived is None:
        return Probe(
            "clipboard", False, frozenset(), rank=30,
            note=("the server sent no cut text, so clipboard forwarding is "
                  "off for this session. The pixel channel carries on."),
        )
    if arrived.strip() != nonce:
        return Probe(
            "clipboard", False, frozenset(), rank=30,
            note=("cut text arrived but did not match what was copied, so "
                  "this channel is not carrying data intact"),
        )
    return Probe(
        "clipboard", True, frozenset({READ}), rank=30,
        note=f"server cut text works, via {tool}",
        throughput=2_000_000,
    )


class ClipboardChannel:
    """Read text off the far side through the RFB clipboard."""

    def __init__(self, link, shell, cfg, guard) -> None:
        self.link = link
        self.shell = shell
        self.cfg = cfg
        self.guard = guard
        self.tool: str | None = None

    def find_tool(self) -> str | None:
        """Which clipboard utility the far side has, if any."""
        names = " ".join(name for name, _ in COPY_TOOLS)
        probe = self.shell.run(
            f"for t in {names}; do command -v $t >/dev/null 2>&1 && "
            f"{{ echo $t; break; }}; done", timeout_s=45.0)
        found = (probe.stdout or "").strip().split()
        self.tool = found[0] if found else None
        return self.tool

    def probe(self) -> Probe:
        if not self.cfg.clipboard.enabled:
            return Probe("clipboard", False, frozenset(), rank=30,
                         note="disabled in config")
        tool = self.find_tool()
        if tool is None:
            return probe_result(None, None, "")
        nonce = make_nonce()
        seq, _ = self.link.clipboard_state()
        self.shell.run(copy_text_command(tool, nonce), timeout_s=45.0)
        arrived = self.link.await_clipboard(
            seq, timeout_s=float(self.cfg.clipboard.timeout_s))
        return probe_result(tool, arrived, nonce)

    def read_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Read a file by copying it to the clipboard and catching it here.

        The PDK boundary is consulted first, as on every other transport.
        """
        self.guard.check_stop()
        self.guard.pdk.vet_read(path, what="clipboard read", tool="clipboard")
        if self.tool is None and self.find_tool() is None:
            raise RuntimeError("no clipboard tool on the far side")

        limit = max_bytes or int(self.cfg.clipboard.max_bytes)
        seq, _ = self.link.clipboard_state()
        self.shell.run(copy_command(self.tool, path), timeout_s=60.0)
        arrived = self.link.await_clipboard(
            seq, timeout_s=float(self.cfg.clipboard.timeout_s))
        if arrived is None:
            raise RuntimeError(
                "no cut text arrived; the clipboard channel is not working "
                "for this read"
            )
        return arrived.encode("utf-8", errors="replace")[:limit]
