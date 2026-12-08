"""A Python stand-in for agent.il's ag_rq, for testing the CIW protocol.

The output format is lifted out of agent.il at import time rather than copied,
so if the SKILL's fprintf ever changes and ciw.py's parser does not, these
tests fail instead of production.
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from bifrost_mcp.pixel import ReadResult

REPO = Path(__file__).resolve().parents[1]
AGENT_IL = (REPO / "skill" / "agent.il").read_text()

AG_RQ = re.compile(
    r'^ag_rq\("(?P<tok>[^"]*)" (?P<a>\d+) (?P<b>\d+) "(?P<expr>.*)"\)$'
)
AG_PAGE = re.compile(r"^ag_page\((?P<n>\d+)\)$")
AG_SETPARAM = re.compile(
    r'^ag_setParam\("(?P<lib>[^"]*)" "(?P<cell>[^"]*)" "(?P<inst>[^"]*)" '
    r'"(?P<param>[^"]*)" "(?P<value>[^"]*)" "(?P<view>[^"]*)"\)$'
)
AG_GETSCH = re.compile(
    r'^ag_getSch\("(?P<lib>[^"]*)" "(?P<cell>[^"]*)"(?: "(?P<view>[^"]*)")?\)$'
)
AG_SCHSYNC = re.compile(
    r'^ag_schSync\("(?P<key>[^"]*)" "(?P<lib>[^"]*)" "(?P<cell>[^"]*)" '
    r'"(?P<view>[^"]*)" (?P<ver>\d+)(?: "(?P<mode>[^"]*)")?\)$'
)
AG_INSTSYNC = re.compile(
    r'^ag_instSync\("(?P<key>[^"]*)" "(?P<lib>[^"]*)" "(?P<cell>[^"]*)" '
    r'"(?P<inst>[^"]*)" "(?P<view>[^"]*)" (?P<ver>\d+)(?: "(?P<mode>[^"]*)")?\)$'
)
AG_GETINST = re.compile(
    r'^ag_getInst\("(?P<lib>[^"]*)" "(?P<cell>[^"]*)" "(?P<inst>[^"]*)" '
    r'"(?P<view>[^"]*)"\)$'
)


def _format_from_skill(marker: str) -> str:
    """Pull one fprintf format string straight out of agent.il."""
    match = re.search(r'fprintf\(port "(' + re.escape(marker) + r'[^"]*)\\n"', AGENT_IL)
    if not match:
        raise AssertionError(f"agent.il no longer has an fprintf starting {marker!r}")
    return match.group(1)


HEADER_FMT = _format_from_skill("<<AG ")
FOOTER_FMT = _format_from_skill("<<END ")


def _sprintf_from_skill(marker: str) -> str:
    """Pull one sprintf format string straight out of agent.il."""
    match = re.search(r'sprintf\(nil "(' + re.escape(marker) + r'[^"]*)"', AGENT_IL)
    if not match:
        raise AssertionError(f"agent.il no longer has a sprintf starting {marker!r}")
    return match.group(1)


MIRROR_SAME_FMT = _sprintf_from_skill("MIRROR same ")
MIRROR_CHANGED_FMT = _sprintf_from_skill("MIRROR changed ")
#: agent.il 1.3.0 said only the version: no word on how it checked.
OLD_SAME_FMT = MIRROR_SAME_FMT.removesuffix(" %s")
OLD_CHANGED_FMT = MIRROR_CHANGED_FMT.removesuffix(" %s")


def unescape_skill_string(value: str) -> str:
    out, i = [], 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value):
            out.append(value[i + 1])
            i += 2
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def skill_adler(text: str) -> tuple[int, int]:
    value = zlib.adler32(text.encode("ascii"))
    return value & 0xFFFF, (value >> 16) & 0xFFFF


@dataclass
class FakeVirtuoso:
    """Implements just enough of agent.il to exercise the wire protocol."""

    version: str = "1.0.0"
    release: str = "sub-version IC-test.23.1"
    page_lines: int = 40
    lines: list[str] = field(default_factory=list)
    token: str = "load"
    status: str = "OK"
    out: str = ""
    calls: list[str] = field(default_factory=list)
    busy_calls: int = 0          # pretend Virtuoso is busy for N calls
    corrupt_next: bool = False
    #: Instance parameters the fake database holds, per instance.
    devices: dict = field(default_factory=lambda: {
        "M1": {"master": "pdk_lib/nmos_lvt", "w": "1.2u", "l": "120n",
               "nf": "4", "m": "1",
               "conns": "D=n1 G=inp S=tail B=VSS"},
        "M2": {"master": "pdk_lib/nmos_lvt", "w": "1.2u", "l": "120n",
               "nf": "4", "m": "1",
               "conns": "D=out G=inn S=tail B=VSS"},
        "M5": {"master": "pdk_lib/nmos", "w": "4u", "l": "500n",
               "nf": "4", "m": "1",
               "conns": "D=tail G=vb S=VSS B=VSS"},
    })
    #: Which instance ag_getInst/ag_setParam last touched.
    focus: str = "M1"
    #: Instances whose writes always fail, to exercise rollback.
    refuse: set = field(default_factory=set)
    #: Stand in for a CDF callback that overrides whatever it is given.
    clamp_to: str | None = None
    #: The schematic mirror's copies, as agent.il's ag_mirror keeps them:
    #: "key lib/cell/view" (or "key lib/cell/view inst") -> (version, lines,
    #: stamped), stamped when the change stamp may answer for the copy.
    mirror: dict = field(default_factory=dict)
    #: Answer as agent.il 1.3.0 did: ag_schSync takes no mode and does not
    #: say how it checked, and there is no ag_instSync.
    old_sync: bool = False
    #: Whether the change stamp answers checks it could (agent.il 1.4.0). The
    #: fake's stamp is always right: it answers only when the text is the same.
    stamp: bool = True
    #: How many mirror checks read the cell (the stamp answers without).
    cell_reads: int = 0
    #: Cells ("lib/cell") that cannot be opened.
    missing: set = field(default_factory=set)
    #: Procedures this agent.il does not have (an older one), by name.
    undefined: set = field(default_factory=set)

    def feed(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        if match := AG_PAGE.match(line):
            self._write_page(int(match.group("n")), self.status)
            return
        match = AG_RQ.match(line)
        if not match:
            return
        expr = unescape_skill_string(match.group("expr"))
        self.token = match.group("tok")
        self.calls.append(expr)
        a, b = skill_adler(expr)
        if (a, b) != (int(match.group("a")), int(match.group("b"))):
            # Exactly what agent.il does: refuse to evaluate.
            self._emit([
                f"checksum mismatch: computed {a} {b}, sender said "
                f"{match.group('a')} {match.group('b')}",
                "the expression was corrupted in transit; it was NOT evaluated",
                f"received {len(expr)} chars: {expr}",
            ], "ERRCK")
            return
        if self.busy_calls > 0:
            self.busy_calls -= 1          # no output at all: Virtuoso is busy
            return
        self._evaluate(expr)

    def _evaluate(self, expr: str) -> None:
        name = expr.split("(", 1)[0]
        if name in self.undefined:
            # What ag_rq answers when evaluating the call raises an error.
            self._emit(["SKILL error:", f"*Error* eval: undefined function - {name}"], "ERR")
            return
        if match := AG_PAGE.match(expr):
            # Mirrors agent.il: ag_page republishes an existing result and
            # counts as having emitted, so ag_rq must not overwrite it.
            self._write_page(int(match.group("n")), self.status)
        elif expr.startswith("ag_ping"):
            self._emit([f"pong version={self.version} out=/tmp/ag_out_test.txt",
                        'writeLibs=("agent_scratch") dryRun=nil'])
        elif expr.startswith("ag_version_info"):
            self._emit([f'VERSION "{self.release}"', f"AGENT {self.version}",
                        'USER "test"', 'CWD "/home/test"'])
        elif expr.startswith("ag_listLibs"):
            libs = [f"lib_{i:03d}" for i in range(95)]
            self._emit([f"LIBS {len(libs)}"] + libs)
        elif match := AG_SETPARAM.match(expr):
            inst, param = match.group("inst"), match.group("param")
            value = match.group("value")
            self.focus = inst
            device = self.devices.setdefault(inst, {})
            before = device.get(param, "")
            if inst in self.refuse:
                self._emit([f"SETPARAM {inst}.{param}", f"before {before}",
                            "callback ok", f"after {before}",
                            "schCheck (0 0)", "saved"])
                return
            stored = self.clamp_to if self.clamp_to is not None else value
            device[param] = stored
            self._emit([f"SETPARAM {match.group('lib')}/{match.group('cell')} "
                        f"{inst}.{param}",
                        f"before {before}", "callback ok", f"after {stored}",
                        "schCheck (0 0)", "saved"])
        elif match := AG_GETINST.match(expr):
            inst = match.group("inst")
            self.focus = inst
            self._emit(self.instance(inst))
        elif match := AG_GETSCH.match(expr):
            lib, cell = match.group("lib"), match.group("cell")
            view = match.group("view") or "schematic"
            if f"{lib}/{cell}" in self.missing:
                self._emit([f"cannot open {lib}/{cell}/{view} for reading"], "ERR")
                return
            self._emit(self.netlist(lib, cell, view))
        elif match := AG_SCHSYNC.match(expr):
            # agent.il's ag_schSync: compare the cell with the copy kept for
            # this session; one line if it is the same, else every line.
            lib, cell, view = match.group("lib"), match.group("cell"), match.group("view")
            if self.old_sync and match.group("mode") is not None:
                self._emit(["SKILL error:", "*Error* ag_schSync: too many arguments "
                                            "(at most 5 expected, 6 given)"], "ERR")
                return
            if f"{lib}/{cell}" in self.missing:
                self.cell_reads += 1
                self._emit([f"cannot open {lib}/{cell}/{view} for reading"], "ERR")
                return
            self._sync(f"{match.group('key')} {lib}/{cell}/{view}", int(match.group("ver")),
                       match.group("mode") or "stamp", lambda: self.netlist(lib, cell, view))
        elif match := AG_INSTSYNC.match(expr):
            if self.old_sync:
                self._emit(["SKILL error:", "*Error* eval: undefined function - ag_instSync"],
                           "ERR")
                return
            lib, cell, view = match.group("lib"), match.group("cell"), match.group("view")
            inst = match.group("inst")
            if f"{lib}/{cell}" in self.missing or inst not in self.devices:
                self.cell_reads += 1
                why = (f"cannot open {lib}/{cell}/{view}" if f"{lib}/{cell}" in self.missing
                       else f"no instance named {inst} in {lib}/{cell}")
                self._emit([why], "ERR")
                return
            self.focus = inst
            self._sync(f"{match.group('key')} {lib}/{cell}/{view} {inst}",
                       int(match.group("ver")), match.group("mode") or "stamp",
                       lambda: self.instance(inst))
        elif expr.startswith("ag_checkAndSave"):
            self._emit(["CHECKSAVE ok", "schCheck (0 0)", "saved"])
        elif "ag_refuse" in expr:
            self._emit(["refusing to write"], "ERRPOLICY")
        else:
            self._emit([f"value of {expr}"])

    def _sync(self, slot: str, ver: int, mode: str, read) -> None:
        """agent.il's ag_mirrorCheck, with a change stamp that is always right."""
        held = self.mirror.get(slot)
        if not self.old_sync and self.stamp and mode != "read" and held \
                and held[0] == ver and held[2] and held[1] == read():
            self._emit([MIRROR_SAME_FMT % (ver, "stamp")])
            return
        self.cell_reads += 1
        lines = read()
        if held and held[0] == ver and held[1] == lines:
            self.mirror[slot] = (ver, held[1], self.stamp)
            self._emit([OLD_SAME_FMT % ver if self.old_sync else MIRROR_SAME_FMT % (ver, "read")])
        else:
            version = held[0] + 1 if held else 1
            self.mirror[slot] = (version, lines, self.stamp)
            head = (OLD_CHANGED_FMT % version if self.old_sync
                    else MIRROR_CHANGED_FMT % (version, "read"))
            self._emit([head] + lines)

    def instance(self, inst: str) -> list[str]:
        """One instance the way ag_getInst prints it."""
        device = self.devices.get(inst, {})
        return ([f"INST {inst}", f"MASTER {device.get('master', 'pdk_lib/nmos_lvt')}"]
                + [f"P {k} = {v}" for k, v in device.items() if k not in ("master", "conns")]
                + [f"CONN {device.get('conns', '')}"])

    def netlist(self, lib: str = "scratch", cell: str = "ota",
                view: str = "schematic") -> list[str]:
        """Render the device store the way ag_getSch would."""
        lines = [f"SCH {lib}/{cell}/{view}",
                 f"COUNT instances={len(self.devices)} skipped_basic=11"]
        for name, device in self.devices.items():
            params = " ".join(
                f"{k}={v}" for k, v in device.items()
                if k not in ("master", "conns")
            )
            lines.append(
                f"I {name} {device.get('master', 'pdk_lib/nmos_lvt')} "
                f"{params} | {device.get('conns', '')}"
            )
        lines.append("PINS inp:input inn:input out:output vb:input "
                     "VDD:inputOutput VSS:inputOutput")
        lines.append("NETS 6 n1 out tail inp inn vb")
        return lines

    def _emit(self, lines: list[str], status: str = "OK") -> None:
        self.lines = lines
        self.status = status
        self._write_page(1, status)

    def _page_count(self) -> int:
        n = len(self.lines)
        return 1 if n < 1 else (n + self.page_lines - 1) // self.page_lines

    def _write_page(self, n: int, status: str) -> None:
        total = self._page_count()
        n = max(1, min(n, total))
        body = self.lines[(n - 1) * self.page_lines: n * self.page_lines]
        header = HEADER_FMT % (self.version, self.token, status, n, total,
                               len(body), len(self.lines))
        footer = FOOTER_FMT % (self.token, n, total)
        text = header + "\n" + "".join(line + "\n" for line in body) + footer + "\n"
        if self.corrupt_next:
            text = text.replace("<<END", "<<EN")      # half-written page
            self.corrupt_next = False
        self.out = text


class FakePixelChannel:
    """Returns whatever the fake Virtuoso last wrote, as an exact read."""

    def __init__(self, virtuoso: FakeVirtuoso) -> None:
        self.virtuoso = virtuoso
        self.ready = True
        self.reads = 0

    def read_file(self, path: str, *, wait_for: str | None = None,
                  wait_timeout_s: float = 60.0, max_frames: int = 64) -> ReadResult:
        self.reads += 1
        data = self.virtuoso.out.encode()
        return ReadResult(data=data, frames=1, bits=4, retries=0, seconds=0.1)
