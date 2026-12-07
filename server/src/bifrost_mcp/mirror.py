"""The schematic mirror: each schematic Bifrost reads, kept on the laptop.

ROADMAP.md, layer 1 ("a design mirror"). A cell read whole (``get_schematic``,
``analyse_circuit``, ``review_schematic`` and every tool that reads a circuit)
is kept here with the version Virtuoso gave it, and Virtuoso keeps the same
lines for this session (agent.il, ``ag_schSync``). A read is answered from
the copy, with no call at all, while the copy is trusted: it was checked
against Virtuoso less than ``mirror.trust_s`` seconds ago and no tool that
could change a design has run since. Otherwise one call checks it: Virtuoso
reads the cell again and compares the text with the copy it kept. The answer
is one line when nothing changed and the whole cell when anything did.

What makes it safe to rely on:

* The text is compared, not a checksum of it, so a check cannot miss a
  change.
* Every tool that is not on the read-only list (``server.MIRROR_KEEPS``)
  ends the trust in every copy, before it runs and after: a write by
  Bifrost, a SKILL call of the agent's own, a shell command. The agent sees
  its own changes, and anything such a tool may have changed, at its next
  read.
* A check that failed drops the copy: the call may have run, and Virtuoso
  may have moved its own copy on. The next check asks for the whole cell.
* Only exact reads are kept (never OCR), and only cells that fit the pages
  ``read_all_pages`` reads.

What it cannot see: a change the designer makes in Virtuoso shows at the
next check, not at the moment it is made, so an answer from the copy can be
up to ``trust_s`` seconds behind. Every answer says how old its check is,
and ``fresh=True`` checks first.

An agent.il without ``ag_schSync`` (loaded before agent.il 1.3.0), a compatibility
record that refuses it, or a check that fails in SKILL turns the mirror off
for the session (until ``load_skill`` runs again): reads go to ``ag_getSch``
as before.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from .ciw import SkillApi, SkillResult, safe_name, skill_string
from .errors import VVError

log = logging.getLogger(__name__)

SAME = re.compile(r"^MIRROR same (\d+)$")
CHANGED = re.compile(r"^MIRROR changed (\d+)$")

#: The most pages of one answer that are read, as read_all_pages reads them.
#: A cell longer than that is answered as before, and not kept.
KEEP_PAGES = 20


@dataclass
class Copy:
    """One cell as Virtuoso last sent it, and when it was last checked."""

    version: int
    #: Every line ag_getSch prints for the cell, as one exact result.
    result: SkillResult
    #: Clock time of the last check against Virtuoso; -inf once distrusted.
    checked: float


class Mirror:
    """Copies of the schematics read in this session, checked against Virtuoso."""

    def __init__(self, api: SkillApi, cfg, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.api = api
        self.cfg = cfg
        self.clock = clock
        #: Names this session's copies inside Virtuoso (ag_mirror).
        self.key = secrets.token_hex(8)
        self.copies: dict[tuple[str, str, str], Copy] = {}
        #: Why the mirror is off for this session, or None.
        self.off_reason: str | None = None
        #: How reads were answered: from the copy with no call, checked and
        #: unchanged, read whole (first read or changed), or straight from
        #: ag_getSch (the mirror off).
        self.answers = {"copy": 0, "same": 0, "read": 0, "plain": 0}

    # -- trust ------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.mirror.enabled) and self.off_reason is None

    def distrust(self) -> None:
        """Make the next read of every copy check with Virtuoso first."""
        for copy in self.copies.values():
            copy.checked = float("-inf")

    def reset(self) -> None:
        """Forget every copy and try the mirror again (a fresh agent.il)."""
        self.copies.clear()
        self.off_reason = None

    def _turn_off(self, reason: str) -> None:
        log.warning("schematic mirror off for this session: %s", reason)
        self.off_reason = reason
        self.copies.clear()

    # -- reading ----------------------------------------------------------
    def read(self, lib: str, cell: str, view: str = "schematic", *,
             fresh: bool = False) -> SkillResult:
        """The whole cell, as ag_getSch prints it, from the copy when trusted."""
        for value, what in ((lib, "library"), (cell, "cell"), (view, "view")):
            safe_name(value, what)
        if not self.enabled:
            return self._plain(lib, cell, view)
        started = self.clock()
        key = (lib, cell, view)
        copy = self.copies.get(key)
        if copy is not None and not fresh and \
                started - copy.checked < float(self.cfg.mirror.trust_s):
            self.answers["copy"] += 1
            return self._from_copy(copy, "copy", started)

        expr = (f"ag_schSync({skill_string(self.key)} {skill_string(lib)} "
                f"{skill_string(cell)} {skill_string(view)} "
                f"{copy.version if copy is not None else 0})")
        try:
            first = self.api.ciw.run(expr, timeout_s=120.0)
            full = self.api.ciw.read_all_pages(first, limit=KEEP_PAGES)
        except VVError as exc:
            self.copies.pop(key, None)
            if exc.code == "skill_unsupported":
                self._turn_off(f"this Virtuoso's compatibility record refuses ag_schSync: {exc}")
                return self._plain(lib, cell, view)
            raise
        except BaseException:
            self.copies.pop(key, None)
            raise

        head = full.lines[0] if full.lines else ""
        same = SAME.match(head) if full.status == "OK" else None
        changed = CHANGED.match(head) if full.status == "OK" else None
        if same and copy is not None and int(same.group(1)) == copy.version:
            copy.checked = self.clock()
            self.answers["same"] += 1
            return self._from_copy(copy, "same", started, via=full.source)
        if changed:
            body = replace(full, lines=full.lines[1:])
            kept = full.exact and full.pages <= KEEP_PAGES
            if kept:
                self.copies[key] = Copy(int(changed.group(1)),
                                        replace(body, lines=list(body.lines)), self.clock())
            else:
                self.copies.pop(key, None)
            self.answers["read"] += 1
            body.mirror = {"answer": "read", "version": int(changed.group(1)),
                           "kept": kept}
            return body
        if full.status == "OK" or head.startswith("SKILL error"):
            # Not the mirror's answer: an agent.il without ag_schSync, or one
            # whose ag_schSync fails on this Virtuoso. Reads go back to ag_getSch.
            self.copies.pop(key, None)
            self._turn_off(f"ag_schSync answered {full.status}: {full.text[:300]}")
            return self._plain(lib, cell, view)
        # The cell cannot be read (no such cell, say): the answer ag_getSch gives.
        self.copies.pop(key, None)
        return full

    def _from_copy(self, copy: Copy, answer: str, started: float, *,
                   via: str | None = None) -> SkillResult:
        now = self.clock()
        result = replace(copy.result, lines=list(copy.result.lines), source="mirror",
                         seconds=round(max(0.0, now - started), 6))
        result.mirror = {"answer": answer, "version": copy.version,
                         "checked_s_ago": round(max(0.0, now - copy.checked), 2)}
        if via:
            result.mirror["checked_via"] = via
        return result

    def _plain(self, lib: str, cell: str, view: str) -> SkillResult:
        self.answers["plain"] += 1
        first = self.api.get_schematic(lib, cell, view)
        return self.api.ciw.read_all_pages(first, limit=KEEP_PAGES)

    # -- reporting --------------------------------------------------------
    def describe(self) -> dict:
        now = self.clock()
        return {
            "enabled": self.enabled,
            "off_reason": self.off_reason,
            "trust_s": self.cfg.mirror.trust_s,
            "copies": [
                {"cell": "/".join(key), "version": copy.version,
                 "lines": len(copy.result.lines),
                 "checked_s_ago": (round(now - copy.checked, 2)
                                   if copy.checked != float("-inf") else None)}
                for key, copy in sorted(self.copies.items())
            ],
            "answers": dict(self.answers),
        }
