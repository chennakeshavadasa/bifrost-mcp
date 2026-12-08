"""agent.il's change stamp rules, checked against random histories.

SKILL cannot run here, so this is a Python transcription of the rules in
agent.il (ag_viewStamp, ag_mirrorCheck, ag_markSaved), driven through
thousands of random histories of what can happen to one cellview: the
designer edits, saves or discards, another program writes the files, the
cellview is refreshed from disk, Bifrost saves, time passes in steps from a
tenth of a second to several seconds, and the mirror checks, sometimes asking
for a read. File times count whole seconds, as on disk.

The property: when the stamp answers "same" without reading the cell, a read
at that moment would have given exactly the copy the laptop holds. And each
rule is needed: drop any one and some history serves a stale copy.

One way the rules can fail is known and kept out of the main test: another
program, ignoring the edit lock Bifrost's save holds, writes the files in
the same second as that save and at the same size. File times count whole
seconds, so the stamp Bifrost noted at its save (ag_markSaved) cannot tell
the two writes apart. test_the_one_known_limit shows it is the only failure
the model finds. docs/mirror.md lists it with what else is outside the
model: a change the files of this view do not show (a master's CDF
defaults), a file server clock behind Virtuoso's, and files restored with
their old sizes and times.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import pytest
from fake_ciw import AGENT_IL

SETTLE = 5          # ag_stampSettle


@dataclass
class World:
    """One cellview, on disk and maybe open in Virtuoso, and the clock."""

    t: float = 1000.0
    disk: int = 0                 # which content is on disk
    mtime: int = 990              # its file's time, whole seconds
    open: bool = False
    memory: int = 0               # which content is open
    dirty: bool = False           # modifiedButNotSaved
    made: int = 0                 # contents made so far

    def new_content(self) -> int:
        self.made += 1
        return self.made

    def write(self, content: int) -> None:
        self.disk, self.mtime = content, int(self.t)

    def files(self) -> tuple[str, int]:
        # Two sizes only, so a change often keeps the size: the time must tell.
        size = 4096 + self.disk % 2
        return f"master.tag:10:900;sch.oa:{size}:{self.mtime};", max(900, self.mtime)

    def read(self) -> int:
        """What a read of the cell gives: what is open, else what is on disk."""
        if not self.open:
            self.open, self.memory, self.dirty = True, self.disk, False
        return self.memory


@dataclass
class Virtuoso:
    """agent.il's side: ag_mirror, ag_diskStamp and the rules, as transcribed."""

    world: World
    rules: str = "agent.il"
    mirror: dict = field(default_factory=dict)
    disk_stamp: str | None = None

    def view_stamp(self) -> str | None:                       # ag_viewStamp
        w = self.world
        if w.open and w.dirty and self.rules != "no_dirty_flag":
            return None
        stamp, newest = w.files()
        settle = 0 if self.rules == "no_settle" else SETTLE
        return stamp if newest <= int(w.t) - settle else None

    def mark_saved(self) -> None:                             # ag_markSaved
        self.disk_stamp = None if self.world.dirty else self.world.files()[0]

    def check(self, slot: str, ver: int, mode: str):          # ag_mirrorCheck
        held = self.mirror.get(slot)
        open0 = self.world.open
        s0 = self.view_stamp()
        on_disk = (not open0 or self.disk_stamp == s0 or self.rules == "no_disk_rule")
        if mode != "read" and held and held[0] == ver and s0 and held[2] == s0 and on_disk:
            return "same", ver, "stamp", None
        lines = self.world.read()
        s1 = self.view_stamp()
        known = bool(s1) and s1 == s0 and (not open0 or self.disk_stamp == s1
                                          or self.rules == "no_disk_rule")
        if known:
            self.disk_stamp = s1
        elif s1 and self.disk_stamp and self.disk_stamp != s1:
            self.disk_stamp = None
        stamp = s1 if known else None
        if held and held[0] == ver and held[1] == lines:
            self.mirror[slot] = (ver, held[1], stamp)
            return "same", ver, "read", None
        nv = held[0] + 1 if held else 1
        self.mirror[slot] = (nv, lines, stamp)
        return "changed", nv, "read", lines


def history(seed: int, rules: str, steps: int = 80, *,
            same_second: bool = False) -> tuple[int, int, bool]:
    """Run one random history: (stamp answers, stale answers, and whether
    another program wrote in the same second as a Bifrost save). Such a
    write is skipped unless same_second."""
    rng = random.Random(seed)
    w = World()
    v = Virtuoso(w, rules)
    held: tuple[int, int] | None = None                       # the laptop: (version, lines)
    stamps = stale = 0
    saved_in: int | None = None                               # the second of Bifrost's save
    racing = False
    for _ in range(steps):
        event = rng.choices(
            ["edit", "save", "discard", "external", "refresh", "bifrost", "wait", "check"],
            weights=[3, 3, 1, 2, 1, 2, 6, 8])[0]
        if event == "edit":
            w.read()                                          # the designer opens it
            w.memory, w.dirty = w.new_content(), True
        elif event == "save" and w.open and w.dirty:
            w.write(w.memory)
            w.dirty = False
        elif event == "discard" and w.open and w.dirty:
            w.memory, w.dirty = w.disk, False
        elif event == "external":                             # another program writes
            if saved_in == int(w.t):
                if not same_second:
                    continue
                racing = True
            w.write(w.new_content())
        elif event == "refresh" and w.open and not w.dirty:
            w.memory = w.disk
        elif event == "bifrost" and not (w.open and w.dirty):
            w.read()                                          # ag_setParam: set, check, save
            w.memory = w.new_content()
            w.write(w.memory)
            v.mark_saved()
            saved_in = int(w.t)
        elif event == "wait":
            w.t += rng.choice([0.1, 0.3, 0.6, 1.0, 2.0, 4.0, 7.0])
        elif event == "check":
            mode = "read" if rng.random() < 0.15 else "stamp"
            answer, version, how, lines = v.check("k lib/cell/schematic",
                                                  held[0] if held else 0, mode)
            truth = w.memory if w.open else w.disk
            if answer == "same":
                assert held is not None and version == held[0]
                if how == "stamp":
                    stamps += 1
                    if held[1] != truth:
                        stale += 1
            else:
                held = (version, lines)
                assert lines == truth
        w.t += 0.05
    return stamps, stale, racing


def test_the_stamp_never_answers_for_a_cell_that_changed() -> None:
    stamps = stale = 0
    for seed in range(5000):
        s, bad, _ = history(seed, "agent.il")
        stamps, stale = stamps + s, stale + bad
    assert stale == 0
    assert stamps > 2500                     # the stamp did answer, often


@pytest.mark.parametrize("rules", ["no_dirty_flag", "no_settle", "no_disk_rule"])
def test_each_rule_is_needed(rules: str) -> None:
    """Without the unsaved-changes flag, the settle time or the rule that what
    is open must be known to match the disk, some history goes stale."""
    stale = sum(history(seed, rules)[1] for seed in range(3000))
    assert stale > 0, rules


def test_the_one_known_limit() -> None:
    """Let other programs write in the same second as Bifrost's save: some
    histories go stale, and every one of them had such a write."""
    runs = [history(seed, "agent.il", same_second=True) for seed in range(30000)]
    failed = [racing for _, stale, racing in runs if stale]
    assert failed and all(failed)


def test_the_transcription_follows_agent_il() -> None:
    """The lines of agent.il the model above copies, so a change there shows here."""
    for line in (
        "(null(open) list(nil))",
        "(t errset(open~>modifiedButNotSaved nil))",
        "cadr(files) <= now - ag_stampSettle",
        "if( and(mode != \"read\" held car(held) == ver s0 caddr(held) == s0\n"
        "            or(null(open) ag_diskStamp[cvName] == s0)) then",
        "s1 = ag_viewStamp(lib cell view ag_cvOpenNow(lib cell view))",
        "known = and(s1 s1 == s0 or(null(open) ag_diskStamp[cvName] == s1))",
        "(known ag_diskStamp[cvName] = s1)",
        "(and(s1 ag_diskStamp[cvName] ag_diskStamp[cvName] != s1)\n"
        "                   ag_diskStamp[cvName] = nil))",
        "stamp = and(known s1)",
        "files = and(mod null(car(mod)) ag_viewFiles(lib cell view))",
        "unless( boundp('ag_stampSettle) ag_stampSettle = 5)",
    ):
        assert line in AGENT_IL, line
