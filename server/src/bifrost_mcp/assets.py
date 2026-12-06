"""Locating the SKILL assets that get typed onto the EDA box."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from .errors import VVError

ASSETS = ("agent.il", "ag_px.sh", "ag_relay.sh", "ag_tcp.py")


@lru_cache(maxsize=None)
def skill_dir() -> Path:
    """Find skill/ whether we are installed as a wheel or run from a checkout.

    A source checkout wins over the packaged copy. An editable install
    (pip install -e) runs the build hook, which leaves a copy of skill/ inside
    the package directory; preferring that copy would make skill_bootstrap
    type a stale agent.il onto the EDA box after every edit to skill/.
    """
    here = Path(__file__).resolve()
    candidates = [
        here.parent / "skill",                 # packaged (wheel)
        here.parents[3] / "skill",             # server/src/pkg -> repo
        here.parents[4] / "skill",
        Path.cwd() / "skill",
    ]
    if (here.parents[2] / "pyproject.toml").is_file():
        candidates.insert(0, candidates.pop(1))    # running from a checkout
    for path in candidates:
        if all((path / name).is_file() for name in ASSETS):
            return path
    raise VVError(
        "cannot find the skill/ directory containing "
        + ", ".join(ASSETS)
        + ". Looked in: "
        + "; ".join(str(c) for c in candidates)
    )


def read_asset(name: str) -> str:
    if name not in ASSETS:
        raise VVError(f"unknown asset {name!r}")
    return (skill_dir() / name).read_text(encoding="ascii")


def strip_skill_comments(source: str) -> str:
    """Remove comments and blank lines from SKILL source.

    Typing happens one character at a time, so the 26 kB of commentary that
    makes agent.il readable is roughly a minute of someone's life per bootstrap.
    The commented original stays in the repository; only the machine needs the
    stripped one.  String literals are respected, so a ``;`` inside a shell
    command survives.
    """
    out: list[str] = []
    for line in source.splitlines():
        in_string = False
        escaped = False
        cut = None
        for i, ch in enumerate(line):
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == ";":
                cut = i
                break
        if cut is not None:
            line = line[:cut]
        line = line.rstrip()
        if line.strip():
            out.append(line)
    return "\n".join(out) + "\n"


def collapse_whitespace(source: str) -> str:
    """Join continuation-only indentation to shave a few more keystrokes."""
    return re.sub(r"\n[ \t]+", "\n ", source)
