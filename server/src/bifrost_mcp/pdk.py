"""The PDK boundary: attach it by path, never open it.

A process design kit is the most closely held thing on an EDA machine, and the
restriction on it is exactly one thing:

    **the contents of a PDK file are never read.**

Everything else is open. A PDK path may be **attached** to any tool that needs
it -- a model file to a Spectre run, a rule deck to Calibre. The simulator
reads it, inside the simulator, where that belongs.

The PDK itself produces nothing. What produces results is the simulation:
Spectre computes, Maestro runs it and collects the outputs, and what comes
back is an ordinary result -- a gm/ID table, an operating point, a DRC report,
an AC measurement. Those are not classified, not restricted, and not tracked.
Use them however you like.

The one line that is never crossed is opening the box to look inside.

So this module is narrow on purpose. It is not a data-classification scheme
and should not grow into one: a result measured on a foundry's models is the
designer's result, and treating it as contaminated would cripple the sizing
and verification work that is the whole point of the tool.

Where it sits
-------------
There are three read primitives in this server -- the pixel channel's file
read, the SKILL ``cat``, and the remote shell -- and every one asks here
first. A channel added later (clipboard, socket, direct file read) inherits
the boundary by using those primitives, rather than by remembering to.

What this is, honestly
----------------------
This stops an **agent** from reading inside the PDK: by accident, through a
confused instruction, or because a plausible path appeared in a log. Every
refusal, and every PDK path handed to a tool without being opened, is
recorded, so a review can see exactly what was and was not read.

This is **not** a cryptographic boundary and must never be described as one.
Anyone with a shell on that machine can read what their account can read;
this module changes no file permissions and does not try to. In a commercial
deployment it sits alongside filesystem ACLs, not instead of them. Claiming
more than that to a foundry would be worse than having nothing.
"""

from __future__ import annotations

import posixpath
import re
import threading
from dataclasses import dataclass

from .config import Config
from .errors import PdkBoundaryViolation

#: Shell metacharacters we split on when looking for paths in a command.
_SHELL_SPLIT = re.compile(r"[\s;|&<>()\"'`$=]+")

#: Things that look like a path rather than a flag or a bare word.
_PATHLIKE = re.compile(r"[/~]")


def normalise(path: str) -> str:
    """Lexically normalise a *remote* path.

    Deliberately lexical. These paths live on the EDA machine, so resolving
    them against this filesystem would be meaningless at best and wrong at
    worst -- ``os.path.realpath`` would happily resolve ``/opt/pdk`` against
    whatever happens to exist locally. ``posixpath.normpath`` collapses ``..``
    and ``.`` segments and duplicate separators without touching any disk.

    Symlinks on the far side are therefore not followed, which is a real limit
    and is why the shell check below is deliberately blunt.
    """
    if not path:
        return ""
    text = str(path).strip()
    # Strip one layer of quoting, which is common in shell commands.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    text = text.replace("\\", "/")
    collapsed = posixpath.normpath(text)
    if collapsed in (".", ""):
        return text
    if len(collapsed) > 1:
        stripped = collapsed.rstrip("/")
        # POSIX normpath keeps exactly two leading slashes, so "//" survives
        # and strips to nothing. Collapsing that to "" would make declare()
        # skip it as empty -- leaving someone believing they had declared a
        # root when they had declared nothing. Keep it as the root it means.
        collapsed = stripped or "/"
    return collapsed


def _contains(root: str, candidate: str) -> bool:
    """Is *candidate* at or below *root*?

    ``/pdk`` contains ``/pdk/models.scs`` and ``/pdk`` itself, but not
    ``/pdk2/models.scs`` -- the separator check is the whole point.
    """
    if not root or not candidate:
        return False
    return candidate == root or candidate.startswith(root.rstrip("/") + "/")


@dataclass(frozen=True)
class Classification:
    """Whether a path is inside the box. There are only two answers."""

    kind: str           # "pdk_content" | "ordinary"
    path: str
    root: str | None = None
    why: str = ""

    @property
    def readable(self) -> bool:
        return self.kind != "pdk_content"

    def as_dict(self) -> dict:
        d = {"kind": self.kind, "path": self.path, "why": self.why}
        if self.root:
            d["root"] = self.root
        return d


@dataclass
class Reference:
    """A PDK path handed to a tool as an argument, and never opened here."""

    path: str
    why: str
    tool: str = ""

    def as_dict(self) -> dict:
        return {"path": self.path, "why": self.why, "tool": self.tool}


class PdkBoundary:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._refusals: list[dict] = []
        self._references: list[Reference] = []

    # -- what counts as PDK ----------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.pdk.enabled)

    @property
    def roots(self) -> tuple[str, ...]:
        return tuple(normalise(r) for r in self.cfg.pdk.roots if r)

    def declare(self, *roots: str, why: str = "") -> list[str]:
        """Declare one or more PDK roots. Idempotent, and never un-declares."""
        added = []
        with self._lock:
            current = list(self.cfg.pdk.roots)
            known = [normalise(c) for c in current]
            for raw in roots:
                norm = normalise(raw)
                if not norm:
                    continue
                # POSIX normpath keeps exactly two leading slashes, so "//"
                # survives normalisation and would then match every path on
                # the machine. Test anything that is only separators.
                if not norm.strip("/~") or norm in ("/", "~"):
                    raise PdkBoundaryViolation(
                        f"refusing to treat {norm!r} as a PDK root: that would "
                        "make every file on the machine unreadable. Name the "
                        "directory the PDK actually lives in."
                    )
                if norm not in known:
                    current.append(norm)
                    known.append(norm)
                    added.append(norm)
            self.cfg.pdk.roots = current
        return added

    # -- classification ---------------------------------------------------
    def classify(self, path: str) -> Classification:
        candidate = normalise(path)
        if not self.enabled:
            return Classification("ordinary", candidate, why="boundary disabled")
        for root in self.roots:
            if _contains(root, candidate):
                return Classification(
                    "pdk_content", candidate, root, "inside a declared PDK root",
                )
        return Classification("ordinary", candidate)

    # -- the three things callers do --------------------------------------
    def vet_read(self, path: str, *, what: str = "read", tool: str = "") -> None:
        """Refuse to return the contents of a PDK file. The whole rule."""
        verdict = self.classify(path)
        if verdict.kind != "pdk_content":
            return
        self._refuse(verdict.path, verdict.root, tool or what)
        raise PdkBoundaryViolation(
            f"{what} refused: {verdict.path} is inside the declared PDK root "
            f"{verdict.root}. The PDK is attached by path, not opened: give "
            "this path to the tool that needs it and use what that tool "
            "produces, but its contents are never read back here. If this "
            "path is not actually PDK, correct pdk.roots."
        )

    def vet_command(self, command: str, *, tool: str = "shell_run") -> None:
        """Refuse a shell command that names a PDK path.

        Blunt on purpose. A shell command cannot be parsed reliably -- a path
        can be built from variables, assembled by expansion, or reached
        through a symlink -- so this refuses anything that *mentions* a
        declared root and accepts that it will not catch a determined attempt.
        It is here to stop the ordinary mistake (``cat`` the models file to see
        what is in it), which is the realistic failure.

        Tools that legitimately hand a PDK path to a simulator do not come
        through here; they go through :meth:`reference`, which records it.
        """
        if not self.enabled or not self.roots:
            return
        text = str(command or "")
        for root in self.roots:
            if root in text:
                self._refuse(root, root, tool)
                raise PdkBoundaryViolation(
                    f"refusing to run a command that names the PDK root {root}. "
                    "Commands are not parsed, so any mention is refused rather "
                    "than guessed at. A tool that needs to pass a PDK path to a "
                    "simulator does so as a recorded reference, not through the "
                    "shell."
                )
        for token in _SHELL_SPLIT.split(text):
            if not token or not _PATHLIKE.search(token):
                continue
            verdict = self.classify(token)
            if verdict.kind == "pdk_content":
                self._refuse(verdict.path, verdict.root, tool)
                raise PdkBoundaryViolation(
                    f"refusing to run a command naming {verdict.path}, which is "
                    f"inside the PDK root {verdict.root}."
                )

    def reference(self, path: str, *, why: str, tool: str = "") -> str:
        """Hand a PDK path onward as an argument without opening it.

        This is the sanctioned way through, and it is not a grudging
        exception -- it is how the tool is meant to work.
        ``gmid_characterise`` attaches a model file to an OCEAN run; the
        simulator reads it and the run returns a table, and that table is an
        ordinary result to be used freely. The PDK yielded nothing; the
        simulation did. Returns the path unchanged and
        records that it crossed without being read.
        """
        candidate = normalise(path)
        self._note_reference(candidate, why, tool)
        return path

    # -- the record -------------------------------------------------------
    def _refuse(self, path: str, root: str | None, tool: str) -> None:
        with self._lock:
            self._refusals.append({"path": path, "root": root, "tool": tool})

    def _note_reference(self, path: str, why: str, tool: str) -> None:
        with self._lock:
            for existing in self._references:
                if existing.path == path and existing.why == why:
                    return
            self._references.append(Reference(path, why, tool))

    def report(self) -> dict:
        """What the boundary did, for the audit and for a review."""
        with self._lock:
            return {
                "enabled": self.enabled,
                "roots": list(self.roots),
                "referenced_not_read": [r.as_dict() for r in self._references],
                "refused": list(self._refusals),
                "rule": (
                    "PDK file contents are never read. Paths are attached to "
                    "the tools that need them -- the simulator reads the "
                    "models, Maestro collects the results -- and what those "
                    "tools produce is an ordinary result with no restriction."
                ),
            }
