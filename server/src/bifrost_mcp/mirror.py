"""The schematic mirror: each schematic and instance Bifrost reads, kept on the laptop.

ROADMAP.md, layer 1 ("a design mirror"). A cell read whole (``get_schematic``,
``analyse_circuit``, ``review_schematic`` and every tool that reads a circuit)
and an instance read with ``get_instance`` are kept here with the version
Virtuoso gave them, and Virtuoso keeps the same lines for this session
(agent.il, ``ag_schSync`` and ``ag_instSync``). A read is answered from the
copy, with no call at all, while the copy is trusted: it was checked against
Virtuoso less than ``mirror.trust_s`` seconds ago and no tool that could
change a design has run since. Otherwise one call checks it. The answer is
one line when nothing changed and the whole cell or instance when anything
did.

How Virtuoso checks (agent.il 1.4.0 on): by the change stamp when it can,
else by reading the cell again and comparing the text with its copy. The
stamp is the sizes and times of the files in the view's directory; it
answers only when they are what they were when the copy was last compared,
the cellview has no unsaved changes, and what is open in Virtuoso is known
to be what is on disk (agent.il, ``ag_mirrorCheck``). A check the stamp
answered skips reading the cell in Virtuoso; it is still a round trip. A
copy is compared in full at least every ``mirror.stamp_s`` seconds, and on
``fresh=True``, so what the stamp cannot see (a change in a master's CDF
defaults, say; docs/mirror.md lists them) shows within that time.

What makes it safe to rely on:

* The text is compared, not a checksum of it, so a check that reads cannot
  miss a change.
* Every tool that is not on the read-only list (``server.MIRROR_KEEPS``)
  ends the trust in every copy, before it runs and after: a write by
  Bifrost, a SKILL call of the agent's own, a shell command. The agent sees
  its own changes, and anything such a tool may have changed, at its next
  read.
* A check that failed drops the copy: the call may have run, and Virtuoso
  may have moved its own copy on. The next check asks for the whole cell.
* Only exact reads are kept (never OCR), and only answers that fit the pages
  ``read_all_pages`` reads.

What it cannot see: a change the designer makes in Virtuoso shows at the
next check, not at the moment it is made, so an answer from the copy can be
up to ``trust_s`` seconds behind. Every answer says how old its check is,
and ``fresh=True`` checks first, reading the cell.

An agent.il without ``ag_schSync`` (loaded before agent.il 1.3.0), a compatibility
record that refuses it, or a check that fails in SKILL turns the mirror off
for the session (until ``load_skill`` runs again): reads go to ``ag_getSch``
as before. The same for ``ag_instSync`` (agent.il 1.4.0) turns off only the
mirroring of instances. An agent.il 1.3.0 checks every time by reading the
cell. The change stamp rests on SKILL not yet confirmed on every release
(the unsaved-changes flag, the clock), so by default every check reads the
cell until ``skill_selftest`` has passed its stamp check on this release
with the loaded agent.il (``mirror.stamp_needs_selftest``); a record whose
stamp check failed makes every check read the cell whatever that setting.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from . import selftest
from .ciw import SkillApi, SkillResult, safe_name, skill_string
from .errors import VVError

log = logging.getLogger(__name__)

#: Virtuoso's answers. agent.il 1.4.0 adds how it checked: "stamp" (the
#: change stamp, without reading the cell) or "read"; 1.3.0 adds nothing and
#: always reads.
SAME = re.compile(r"^MIRROR same (\d+)(?: (stamp|read))?$")
CHANGED = re.compile(r"^MIRROR changed (\d+)(?: (stamp|read))?$")

#: The most pages of one answer that are read, as read_all_pages reads them.
#: A cell longer than that is answered as before, and not kept.
KEEP_PAGES = 20


#: agent.il procedures that only read, and the plain SKILL functions
#: Bifrost's own reads call (skill_selftest's check of which functions exist).
#: A call made of these alone leaves the copies trusted. Any other call may
#: change a design, inside a tool as much as between tools, so every copy
#: checks with Virtuoso before it is used again (Mirror.saw_call).
READS = frozenset({
    "ag_ping", "ag_version_info", "ag_listLibs", "ag_listCells", "ag_listViews",
    "ag_getSch", "ag_getInst", "ag_schSync", "ag_instSync", "ag_page", "ag_cat",
    "ag_getHier", "ag_getLayout", "ag_getSymbol", "ag_getProps", "ag_stampInfo",
    "ag_sameValue", "ag_siNumber", "ag_txPlan",
    "list", "buildString", "mapcar", "isCallable", "parseString",
})


@dataclass
class Copy:
    """One cell as Virtuoso last sent it, and when it was last checked."""

    version: int
    #: Every line ag_getSch (or ag_getInst) prints, as one exact result.
    result: SkillResult
    #: Clock time of the last check against Virtuoso; -inf once distrusted.
    checked: float
    #: Clock time Virtuoso last read the cell for this copy and compared the
    #: text. The change stamp may answer a check only while this is under
    #: mirror.stamp_s seconds old.
    compared: float = float("-inf")


class Mirror:
    """Copies of the schematics and instances read in this session, checked
    against Virtuoso."""

    def __init__(self, api: SkillApi, cfg, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.api = api
        self.cfg = cfg
        self.clock = clock
        #: Names this session's copies inside Virtuoso (ag_mirror).
        self.key = secrets.token_hex(8)
        #: (lib, cell, view) for a whole cell; (lib, cell, view, inst) for
        #: one instance.
        self.copies: dict[tuple[str, ...], Copy] = {}
        #: Why the mirror is off for this session, or None.
        self.off_reason: str | None = None
        #: Why instances are not mirrored (no ag_instSync, say), or None.
        self.instance_off_reason: str | None = None
        #: How reads were answered: from the copy with no call, checked and
        #: unchanged, read whole (first read or changed), or straight from
        #: ag_getSch / ag_getInst (the mirror off).
        self.answers = {"copy": 0, "same": 0, "read": 0, "plain": 0}
        self.instance_answers = {"copy": 0, "same": 0, "read": 0, "plain": 0}
        #: How Virtuoso decided each check: by the change stamp, without
        #: reading the cell, or by reading it and comparing the text.
        self.checked_by = {"stamp": 0, "read": 0}
        #: Does the loaded agent.il say how it checked (1.4.0 on)? Only then
        #: may a schematic check ask it to read regardless of the stamp.
        self.modes = False

    # -- trust ------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.mirror.enabled) and self.off_reason is None

    @property
    def instances_enabled(self) -> bool:
        return self.enabled and self.instance_off_reason is None

    @property
    def stamp_off_reason(self) -> str | None:
        """Why no check may be answered by the change stamp, or None."""
        if float(self.cfg.mirror.stamp_s) <= 0:
            return "mirror.stamp_s is 0"
        gate = getattr(self.api.ciw, "gate", None)
        broken = getattr(gate, "broken", None) or {}
        if "ag_viewStamp" in broken:
            why = "; ".join(broken["ag_viewStamp"].get("why", [])) or "its check failed"
            return f"the compatibility record for this Virtuoso refuses the change stamp: {why}"
        if getattr(self.cfg.mirror, "stamp_needs_selftest", True) and \
                "ag_viewStamp" not in (getattr(gate, "works", None) or set()):
            return ("not yet confirmed on this Virtuoso: skill_selftest(behaviour=true, "
                    "confirm=true) has not passed its stamp check with this agent.il, so "
                    "every check reads the cell")
        return None

    def distrust(self) -> None:
        """Make the next read of every copy check with Virtuoso first."""
        for copy in self.copies.values():
            copy.checked = float("-inf")

    def saw_call(self, expr: str) -> None:
        """A SKILL call is about to go to Virtuoso (Ciw.on_call): unless it
        only reads (READS), the next read of every copy checks first. The
        tools end the trust too (server.guarded); this covers a write and a
        read inside one tool, as skill_selftest makes."""
        names = selftest.called_names(expr)
        if not names or not names <= READS:
            self.distrust()

    def reset(self) -> None:
        """Forget every copy and try the mirror again (a fresh agent.il)."""
        self.copies.clear()
        self.off_reason = None
        self.instance_off_reason = None
        self.modes = False

    def _turn_off(self, reason: str) -> None:
        log.warning("schematic mirror off for this session: %s", reason)
        self.off_reason = reason
        self.copies.clear()

    def _turn_off_instances(self, reason: str) -> None:
        log.warning("instances not mirrored for this session: %s", reason)
        self.instance_off_reason = reason
        for key in [k for k in self.copies if len(k) == 4]:
            del self.copies[key]

    # -- reading ----------------------------------------------------------
    def read(self, lib: str, cell: str, view: str = "schematic", *,
             fresh: bool = False) -> SkillResult:
        """The whole cell, as ag_getSch prints it, from the copy when trusted."""
        for value, what in ((lib, "library"), (cell, "cell"), (view, "view")):
            safe_name(value, what)
        if not self.enabled:
            return self._plain(lib, cell, view)
        return self._read((lib, cell, view), fresh)

    def read_instance(self, lib: str, cell: str, inst: str, view: str = "schematic", *,
                      fresh: bool = False) -> SkillResult:
        """One instance, as ag_getInst prints it, from the copy when trusted."""
        for value, what in ((lib, "library"), (cell, "cell"), (inst, "instance"),
                            (view, "view")):
            safe_name(value, what)
        if not self.instances_enabled:
            return self._plain_instance(lib, cell, inst, view)
        return self._read((lib, cell, view, inst), fresh)

    def _read(self, key: tuple[str, ...], fresh: bool) -> SkillResult:
        instance = len(key) == 4
        answers = self.instance_answers if instance else self.answers
        started = self.clock()
        copy = self.copies.get(key)
        if copy is not None and not fresh and \
                started - copy.checked < float(self.cfg.mirror.trust_s):
            answers["copy"] += 1
            return self._from_copy(copy, "copy", started)

        # Read the cell in Virtuoso, whatever the stamp says: when asked to,
        # when the stamp is not to be used, and when the last comparison in
        # full is mirror.stamp_s old.
        read = fresh or self.stamp_off_reason is not None or (
            copy is not None and started - copy.compared >= float(self.cfg.mirror.stamp_s))
        lib, cell, view = key[:3]
        version = copy.version if copy is not None else 0
        name = "ag_instSync" if instance else "ag_schSync"
        for attempt in (1, 2):
            if instance:
                expr = (f"ag_instSync({skill_string(self.key)} {skill_string(lib)} "
                        f"{skill_string(cell)} {skill_string(key[3])} {skill_string(view)} "
                        f"{version} {skill_string('read' if read else 'stamp')})")
            else:
                # agent.il 1.3.0 takes no mode, so it is sent only to one that
                # has said how it checks; 1.4.0 uses the stamp when none is sent.
                expr = (f"ag_schSync({skill_string(self.key)} {skill_string(lib)} "
                        f"{skill_string(cell)} {skill_string(view)} {version}"
                        + (f" {skill_string('read')}" if read and self.modes else "") + ")")
            try:
                first = self.api.ciw.run(expr, timeout_s=120.0)
                full = self.api.ciw.read_all_pages(first, limit=KEEP_PAGES)
            except VVError as exc:
                self.copies.pop(key, None)
                if exc.code == "skill_unsupported":
                    return self._off(key, f"this Virtuoso's compatibility record refuses "
                                          f"{name}: {exc}")
                raise
            except BaseException:
                self.copies.pop(key, None)
                raise

            head = full.lines[0] if full.lines else ""
            same = SAME.match(head) if full.status == "OK" else None
            changed = CHANGED.match(head) if full.status == "OK" else None
            how = (same or changed).group(2) if (same or changed) else None
            if how:
                self.modes = True
            if not (read and how == "stamp" and attempt == 1):
                break
            # A read was wanted but the mode could not be sent (an agent.il
            # 1.4.0 loaded since this session last heard from it), and the
            # stamp answered: ask again, now saying "read".
        if same and copy is not None and int(same.group(1)) == copy.version:
            now = self.clock()
            by = "stamp" if how == "stamp" else "read"
            copy.checked = now
            if by == "read":
                copy.compared = now
            self.checked_by[by] += 1
            answers["same"] += 1
            return self._from_copy(copy, "same", started, via=full.source, by=by)
        if changed:
            body = replace(full, lines=full.lines[1:])
            kept = full.exact and full.pages <= KEEP_PAGES
            if kept:
                now = self.clock()
                self.copies[key] = Copy(int(changed.group(1)),
                                        replace(body, lines=list(body.lines)), now, now)
            else:
                self.copies.pop(key, None)
            self.checked_by["read"] += 1
            answers["read"] += 1
            body.mirror = {"answer": "read", "version": int(changed.group(1)),
                           "kept": kept}
            return body
        if full.status == "OK" or head.startswith("SKILL error"):
            # Not the mirror's answer: an agent.il without this procedure, or
            # one whose check fails on this Virtuoso. Reads go back to
            # ag_getSch (or ag_getInst).
            self.copies.pop(key, None)
            return self._off(key, f"{name} answered {full.status}: {full.text[:300]}")
        # It cannot be read (no such cell or instance, say): the answer
        # ag_getSch or ag_getInst gives.
        self.copies.pop(key, None)
        return full

    def _off(self, key: tuple[str, ...], reason: str) -> SkillResult:
        if len(key) == 4:
            self._turn_off_instances(reason)
            return self._plain_instance(key[0], key[1], key[3], key[2])
        self._turn_off(reason)
        return self._plain(*key)

    def _from_copy(self, copy: Copy, answer: str, started: float, *,
                   via: str | None = None, by: str | None = None) -> SkillResult:
        now = self.clock()
        result = replace(copy.result, lines=list(copy.result.lines), source="mirror",
                         seconds=round(max(0.0, now - started), 6))
        result.mirror = {"answer": answer, "version": copy.version,
                         "checked_s_ago": round(max(0.0, now - copy.checked), 2)}
        if via:
            result.mirror["checked_via"] = via
        if by:
            result.mirror["checked_by"] = by
        return result

    def _plain(self, lib: str, cell: str, view: str) -> SkillResult:
        self.answers["plain"] += 1
        first = self.api.get_schematic(lib, cell, view)
        return self.api.ciw.read_all_pages(first, limit=KEEP_PAGES)

    def _plain_instance(self, lib: str, cell: str, inst: str, view: str) -> SkillResult:
        self.instance_answers["plain"] += 1
        first = self.api.get_instance(lib, cell, inst, view)
        return self.api.ciw.read_all_pages(first, limit=KEEP_PAGES)

    # -- reporting --------------------------------------------------------
    def describe(self) -> dict:
        now = self.clock()

        def ago(t: float) -> float | None:
            return round(now - t, 2) if t != float("-inf") else None

        return {
            "enabled": self.enabled,
            "off_reason": self.off_reason,
            "instances": self.instances_enabled,
            "instance_off_reason": self.instance_off_reason,
            "trust_s": self.cfg.mirror.trust_s,
            "stamp_s": self.cfg.mirror.stamp_s,
            "stamp_off_reason": self.stamp_off_reason,
            "copies": [
                {"cell": "/".join(key[:3]),
                 **({"instance": key[3]} if len(key) == 4 else {}),
                 "version": copy.version, "lines": len(copy.result.lines),
                 "checked_s_ago": ago(copy.checked), "compared_s_ago": ago(copy.compared)}
                for key, copy in sorted(self.copies.items())
            ],
            "answers": dict(self.answers),
            "instance_answers": dict(self.instance_answers),
            "checked_by": dict(self.checked_by),
        }
