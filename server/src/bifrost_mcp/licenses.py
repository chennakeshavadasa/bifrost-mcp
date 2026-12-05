"""Licences: how many there are, who has them, and whether you are queued.

In a commercial shop simulator licences are shared, finite and expensive, and
an agent is very good at launching work that takes all of them. Twenty-seven
corner runs started without looking is a team's afternoon.

Two separate problems, and the second is the one that bites hardest:

1. **Before starting**, know whether the tokens exist. ``lmstat`` says how
   many of each feature are issued and how many are in use. A run that cannot
   get a licence is better not started than started and queued.

2. **While waiting**, know that waiting is what is happening. A simulator
   queued for a licence produces no output and no error -- it sits there. That
   is indistinguishable from a hung run, from a slow machine, and from a
   network stall, and the wrong diagnosis leads to killing a job that was
   about to start or retrying one that is already queued, taking a second
   token in the queue behind the first.

Nothing here checks out or releases a licence. It reads status and reads logs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Users of Spectre:  (Total of 4 licenses issued;  Total of 4 licenses in use)
_FEATURE = re.compile(
    r"^Users of (?P<name>[^:]+):\s*\(Total of (?P<issued>\d+) licen[cs]es? "
    r"issued;\s*Total of (?P<used>\d+) licen[cs]es? in use\)",
    re.IGNORECASE | re.MULTILINE,
)

# Users of Foo:  (Error: 1 licenses, unsupported by licensed server)
_FEATURE_ERROR = re.compile(
    r"^Users of (?P<name>[^:]+):\s*\((?P<why>[^)]*(?:error|unsupported|"
    r"cannot|not available)[^)]*)\)",
    re.IGNORECASE | re.MULTILINE,
)

#: A user line, indented under its feature. The trailing ", N licenses" is
#: how FlexLM reports one user holding several tokens -- missing it
#: undercounts a heavy user badly.
_USER = re.compile(
    r"^\s{2,}(?P<user>\S+)\s+(?P<host>\S+)\s+.*?"
    r"start\s+(?P<start>.+?)"
    r"(?:,\s*(?P<count>\d+)\s+licen[cs]es?)?\s*$",
    re.IGNORECASE,
)

_QUEUED_LINE = re.compile(r"queued|on queue", re.IGNORECASE)

#: What a simulator says while it waits for a token. Deliberately narrow:
#: a false positive here tells someone their run is queued when it is hung,
#: which is worse than saying nothing.
WAITING = (
    r"waiting for (?:a |the )?licen[cs]e",
    r"licen[cs]e (?:is )?queued",
    r"queued for (?:a )?licen[cs]e",
    r"waiting for .{0,40}? to become available",
    r"retrying licen[cs]e checkout",
    r"licen[cs]e retry",
    r"blocked waiting for licen[cs]e",
)
_WAITING = re.compile("|".join(WAITING), re.IGNORECASE)

#: And what it says when it has given up rather than queued.
DENIED = (
    r"licen[cs]e.{0,30}(denied|unavailable|checkout failed|not available)",
    r"cannot check ?out .{0,40}licen[cs]e",
    r"no such feature exists",
    r"all licen[cs]es? (?:are )?in use",
)
_DENIED = re.compile("|".join(DENIED), re.IGNORECASE)


@dataclass
class Feature:
    """One licensed feature, as the licence server reports it."""

    name: str
    issued: int = 0
    in_use: int = 0
    users: list[str] = field(default_factory=list)
    queued: int = 0
    error: str = ""

    @property
    def free(self) -> int:
        return max(0, self.issued - self.in_use)

    @property
    def exhausted(self) -> bool:
        return self.issued > 0 and self.free == 0

    def can_start(self, count: int = 1) -> bool:
        return self.free >= max(1, count)

    def as_dict(self) -> dict:
        d = {
            "feature": self.name, "issued": self.issued, "in_use": self.in_use,
            "free": self.free,
        }
        if self.queued:
            d["queued"] = self.queued
        if self.users:
            d["held_by"] = self.users
        if self.error:
            d["error"] = self.error
        return d


def parse_lmstat(text: str) -> list[Feature]:
    """Parse ``lmstat -a`` or ``lmstat -f <feature>``.

    Only the ``Users of X:`` headers are trusted for counts. The per-user
    lines are collected for the "who has them" question, which is what turns
    "no licences" into something a person can act on -- usually a message to
    whoever left twelve checked out.
    """
    features: list[Feature] = []
    if not text:
        return features

    marks = [(m.start(), m) for m in _FEATURE.finditer(text)]
    errors = {m.group("name").strip(): m.group("why").strip()
              for m in _FEATURE_ERROR.finditer(text)}

    for index, (start, m) in enumerate(marks):
        end = marks[index + 1][0] if index + 1 < len(marks) else len(text)
        block = text[start:end]
        feature = Feature(
            name=m.group("name").strip(),
            issued=int(m.group("issued")),
            in_use=int(m.group("used")),
        )
        for line in block.splitlines()[1:]:
            if not line.strip() or line.lstrip().startswith('"'):
                continue
            u = _USER.match(line)
            if not u:
                continue
            held = int(u.group("count") or 1)
            entry = f"{u.group('user')}@{u.group('host')}"
            if held > 1:
                entry += f" ({held} tokens)"
            if _QUEUED_LINE.search(line):
                feature.queued += held
                entry += " [queued]"
            feature.users.append(entry)
        features.append(feature)

    for name, why in errors.items():
        if not any(f.name == name for f in features):
            features.append(Feature(name=name, error=why))
    return features


def find(features: list[Feature], wanted: str) -> Feature | None:
    """Find a feature by name, case-insensitively and by substring.

    Cadence feature names are long and version-suffixed, and nobody types
    them exactly. "spectre" should find "Spectre_MMSIM_Base".
    """
    low = (wanted or "").strip().lower()
    if not low:
        return None
    for f in features:
        if f.name.lower() == low:
            return f
    matches = [f for f in features if low in f.name.lower()]
    return matches[0] if len(matches) == 1 else (matches[0] if matches else None)


def waiting_for_licence(log: str) -> bool:
    """Is this log waiting for a token rather than stuck?

    Checked before the denial patterns by callers, because a log can contain
    both: a retry that waited and then failed.
    """
    return bool(_WAITING.search(log or ""))


def denied_a_licence(log: str) -> bool:
    return bool(_DENIED.search(log or ""))


def advise(features: list[Feature], wanted: str, runs: int = 1) -> dict:
    """Can *runs* simultaneous runs of *wanted* start right now?"""
    feature = find(features, wanted)
    if feature is None:
        return {
            "known": False,
            "feature": wanted,
            "advice": (
                f"the licence server did not report a feature matching "
                f"{wanted!r}. Check the name with the CAD team rather than "
                "assuming there are none."
            ),
        }
    if feature.error:
        return {"known": False, "feature": feature.name, "advice": feature.error}

    ok = feature.can_start(runs)
    advice = (
        f"{feature.free} of {feature.issued} free; {runs} run(s) can start"
        if ok else
        f"{feature.free} of {feature.issued} free, so {runs} run(s) would "
        "queue rather than start. A queued simulator produces no output and "
        "looks exactly like a hung one"
    )
    if not ok and feature.users:
        advice += f". Currently held by: {', '.join(feature.users[:6])}"
    return {
        "known": True, "feature": feature.name, "free": feature.free,
        "issued": feature.issued, "requested": runs, "can_start": ok,
        "advice": advice,
    }


def summarise(features: list[Feature]) -> str:
    if not features:
        return "the licence server reported no features"
    tight = [f for f in features if f.exhausted]
    if not tight:
        return f"{len(features)} features reported, none exhausted"
    names = ", ".join(f"{f.name} (0 of {f.issued} free)" for f in tight[:4])
    tail = f" and {len(tight) - 4} more" if len(tight) > 4 else ""
    return f"{len(tight)} of {len(features)} features are fully checked out: {names}{tail}"
