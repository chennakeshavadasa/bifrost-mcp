"""Comparing a value we asked for against the value that came back.

A write that reports success is not the same as a write that happened. The
CDF callback may normalise what you gave it, clamp it to a legal step, or
quietly ignore it; over a link where keystrokes can go missing, "I sent
2.4u" and "the device is 2.4u wide" are genuinely different claims.

So every write is read back and compared here. The comparison has to be
tolerant of formatting -- a PDK that stores ``2.4u`` as ``2.4e-06`` has not
disobeyed -- without being so tolerant that it waves through a real
difference. When the two cannot be compared with confidence, that is reported
as *unverified* rather than as success.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: SPICE/Cadence engineering suffixes. Case matters where it can: lowercase
#: ``m`` is milli, and ``meg`` is mega. A bare uppercase ``M`` is ambiguous in
#: the wild -- Spectre reads it as milli, some CDF forms mean mega -- so it is
#: deliberately absent, and a value using it ends up "unverified" instead of
#: silently compared under a guess.
SUFFIXES: dict[str, float] = {
    "f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3,
    "k": 1e3, "K": 1e3, "meg": 1e6, "MEG": 1e6, "Meg": 1e6, "g": 1e9, "G": 1e9,
    "t": 1e12, "T": 1e12,
}

#: Trailing units that carry no scale. Ordered longest-first so "Ohm" is not
#: mistaken for "m".
UNITS = ("Ohm", "ohm", "Hz", "F", "H", "V", "A", "W", "s", "m")

_NUMBER = re.compile(
    r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-zµ]*)\s*$"
)


def parse_si(text: str) -> float | None:
    """Turn ``2.4u`` or ``2.4e-06`` into a float, or None if we cannot be sure."""
    if text is None:
        return None
    match = _NUMBER.match(str(text).strip().strip('"'))
    if not match:
        return None
    number, suffix = match.group(1), match.group(2)
    try:
        value = float(number)
    except ValueError:
        return None
    if not suffix:
        return value
    if suffix in SUFFIXES:
        return value * SUFFIXES[suffix]
    # A trailing unit carries no scale of its own: 5V, 100nF, 1.2um.
    for unit in UNITS:
        if not suffix.endswith(unit):
            continue
        head = suffix[: -len(unit)]
        if head == "":
            # A bare "m" is milli by SPICE convention, never metres, and that
            # reading was already taken above.
            if unit == "m":
                continue
            return value
        if head in SUFFIXES:
            return value * SUFFIXES[head]
    return None


@dataclass
class Verification:
    """The outcome of comparing a requested value with the one read back."""

    status: str                      # verified | normalised | MISMATCH | unverified
    requested: str = ""
    readback: str = ""
    source: str = ""                 # where the readback came from
    detail: str = ""
    checks: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in ("verified", "normalised")

    def as_dict(self) -> dict:
        payload = {
            "status": self.status,
            "requested": self.requested,
            "readback": self.readback,
            "source": self.source,
        }
        if self.detail:
            payload["detail"] = self.detail
        if self.checks:
            payload["checks"] = self.checks
        return payload


def compare(requested: str, readback: str | None, *, source: str = "") -> Verification:
    """Compare one requested value against what the database now holds."""
    want = "" if requested is None else str(requested).strip().strip('"')
    got = None if readback is None else str(readback).strip().strip('"')

    if got is None or got == "":
        return Verification(
            "unverified", want, got or "", source,
            "nothing was read back, so the write could not be confirmed",
        )
    if got == want:
        return Verification("verified", want, got, source)

    want_value, got_value = parse_si(want), parse_si(got)
    if want_value is None or got_value is None:
        return Verification(
            "unverified", want, got, source,
            "the two values differ as text and at least one could not be read "
            "as a number, so no numeric comparison was possible",
        )
    if want_value == 0 or got_value == 0:
        close = abs(want_value - got_value) < 1e-18
    else:
        close = abs(want_value - got_value) / abs(want_value) < 1e-6
    if close:
        return Verification(
            "normalised", want, got, source,
            f"written as {got}, which is the same value as {want}",
        )
    return Verification(
        "MISMATCH", want, got, source,
        f"the database holds {got}, not the {want} that was requested. "
        "The CDF callback may have clamped or overridden it, or the write did "
        "not take effect. Do not report this change as made.",
    )


PARAM_LINE = re.compile(r"^P\s+(?P<name>\S+)\s*=\s*(?P<value>.*)$")
AFTER_LINE = re.compile(r"^after\s+(?P<value>.*)$")
BEFORE_LINE = re.compile(r"^before\s+(?P<value>.*)$")


def value_from_setparam(lines: list[str]) -> str | None:
    """The 'after' value ag_setParam reports once the callback has run."""
    for line in lines:
        match = AFTER_LINE.match(line.strip())
        if match:
            return match.group("value").strip()
    return None


def value_from_getinst(lines: list[str], param: str) -> str | None:
    """Pull one parameter out of an ag_getInst dump."""
    for line in lines:
        match = PARAM_LINE.match(line.strip())
        if match and match.group("name") == param:
            return match.group("value").strip()
    return None
