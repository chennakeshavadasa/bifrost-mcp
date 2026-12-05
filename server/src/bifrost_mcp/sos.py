"""SOS: check out, check in, and never guess what state something is in.

Cadence SOS (Design Sync) is where a lot of analog teams keep their
cellviews, and an agent that edits a design without touching version control
leaves the designer to reconcile it by hand afterwards. Wrapping it is
mostly about restraint.

Three rules, each from a way this goes wrong:

* **The exit code is not the state.** ``sos co`` can return zero having done
  nothing useful -- the object was already checked out by somebody else, the
  cache was stale, the link was there but the lock was not. So every mutation
  re-queries afterwards and reports what is actually true, not what the
  command claimed.
* **Check-in is never automatic.** Checking in is a statement that work is
  finished, which is the designer's to make and not an agent's. It requires
  explicit confirmation and a comment, and refuses a comment that says
  nothing.
* **Dry run first, and mean it.** ``-dryrun`` is passed through to SOS rather
  than simulated here, so what is reported is what SOS itself says it would
  do.

The command names differ between sites and versions. Everything is built
from a configurable base command, and nothing here assumes SOS is installed:
the probe reports plainly when it is not.

None of this has run against a real SOS installation. The parsers are built
from documented output shapes and tested against them; treat the first real
session as a debugging session, as with everything else here.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

#: How SOS spells the states we care about, lower-cased for matching.
#: Several spellings exist across versions; all map onto four meanings.
STATE_WORDS = {
    "checked out": "checked_out",
    "checkedout": "checked_out",
    "co": "checked_out",
    "up to date": "up_to_date",
    "uptodate": "up_to_date",
    "unmanaged": "unmanaged",
    "not managed": "unmanaged",
    "modified": "modified",
    "locally modified": "modified",
    "stale": "stale",
    "out of date": "stale",
    "conflict": "conflict",
    "merge": "conflict",
}

#: States from which a check-in makes sense. Anything else is a mistake
#: being made quickly.
CHECKINABLE = ("checked_out", "modified")


@dataclass
class ObjectState:
    """What SOS says about one object."""

    path: str
    state: str = "unknown"
    holder: str = ""
    raw: str = ""

    @property
    def checked_out(self) -> bool:
        return self.state == "checked_out"

    def as_dict(self) -> dict:
        d = {"path": self.path, "state": self.state}
        if self.holder:
            d["held_by"] = self.holder
        return d


def classify(line: str) -> str:
    """Map a status line onto one of the four meanings, or 'unknown'.

    Longest spelling first, so "locally modified" is not read as "modified"
    and "not managed" is not read as "managed".
    """
    low = line.lower()
    for words in sorted(STATE_WORDS, key=len, reverse=True):
        if words in low:
            return STATE_WORDS[words]
    return "unknown"


def holder_of(line: str) -> str:
    """Who holds the lock, when SOS names them.

    Reported because "already checked out" is not actionable and "checked out
    by priya since Tuesday" is.
    """
    m = re.search(r"\bby\s+([A-Za-z0-9._-]+)", line)
    if m:
        return m.group(1)
    m = re.search(r"\(([A-Za-z0-9._-]+)\)\s*$", line.strip())
    return m.group(1) if m else ""


def parse_status(text: str) -> list[ObjectState]:
    """Parse `sos status` output into states.

    Deliberately tolerant: SOS output differs between versions and sites, and
    a parser that only accepts one shape would report "unknown" for a whole
    site. A line is taken as an object when it holds something path-shaped
    and a recognisable state word.
    """
    out: list[ObjectState] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or set(stripped) <= set("-=_ "):
            continue
        if stripped.lower().startswith(("object", "status", "sos:", "total")):
            continue
        state = classify(stripped)
        if state == "unknown":
            continue
        fields = stripped.split()
        path = next((f for f in fields if "/" in f or "." in f), fields[0])
        out.append(ObjectState(path=path, state=state,
                               holder=holder_of(stripped), raw=stripped))
    return out


def status_command(base: str, path: str, recursive: bool = False) -> str:
    cmd = f"{base} status {'-rec ' if recursive else ''}{shlex.quote(path)}"
    return cmd


def checkout_command(base: str, path: str, *, dry_run: bool = True,
                     comment: str = "") -> str:
    bits = [base, "co"]
    if dry_run:
        bits.append("-dryrun")
    if comment:
        bits += ["-comment", shlex.quote(comment)]
    bits.append(shlex.quote(path))
    return " ".join(bits)


def checkin_command(base: str, path: str, comment: str, *,
                    dry_run: bool = True) -> str:
    bits = [base, "ci"]
    if dry_run:
        bits.append("-dryrun")
    bits += ["-comment", shlex.quote(comment), shlex.quote(path)]
    return " ".join(bits)


def vet_comment(comment: str) -> None:
    """A check-in comment has to say something.

    "." and "wip" are what gets typed when a tool demands a comment and the
    person has stopped reading. Six months later the history is the only
    record of why a device changed, and it says "wip".
    """
    text = (comment or "").strip()
    if len(text) < 8 or text.lower() in {"wip", "update", "updates", "fix",
                                         "fixes", "changes", "edit", "edits"}:
        raise ValueError(
            f"check-in comment {comment!r} says nothing. The history is the "
            "only record of why a device changed; write what changed and why."
        )


def confirm_transition(before: ObjectState | None, after: ObjectState | None,
                       wanted: str) -> tuple[bool, str]:
    """Did the operation actually do what it claimed?

    Called after every mutation, because SOS can return zero having done
    nothing -- already locked by somebody else, a stale cache, a link present
    without the lock behind it.
    """
    if after is None:
        return False, ("SOS reported success but the object's state cannot be "
                       "read back, so nothing is confirmed")
    if after.state == wanted:
        return True, f"confirmed: {after.path} is {wanted.replace('_', ' ')}"
    held = f", held by {after.holder}" if after.holder else ""
    was = before.state if before else "unknown"
    return False, (
        f"SOS returned success but {after.path} is "
        f"{after.state.replace('_', ' ')}{held}, not {wanted.replace('_', ' ')} "
        f"(it was {was.replace('_', ' ')} before). Nothing has been assumed."
    )
