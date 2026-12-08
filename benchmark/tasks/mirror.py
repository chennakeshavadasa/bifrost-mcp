"""The schematic mirror, timed: an agent reading one cell, and one instance,
again and again over a review, through Bifrost with and without the mirror,
virtuoso-bridge-lite and skillbridge.

ROADMAP.md, item 3 ("the mirror"); docs/mirror.md says how it works. The
scripted session: an agent reviews one cell over ``TURNS`` turns. Each turn
reads the cell ``READS`` times, ``READ_GAP_S`` apart: every Bifrost tool that
reasons about a circuit (``get_schematic``, ``analyse_circuit``,
``review_schematic``, ...) reads it whole. Turns are ``TURN_GAP_S`` apart,
longer than the mirror's trust window, so each turn's first read checks the
copy against Virtuoso. Before turn ``EDIT_BEFORE`` the designer changes the
cell in Virtuoso and saves it, not through Bifrost, so the mirror is not
told; the next read must show the change. The same review is run reading one
instance's parameters (``get_instance``) instead of the whole cell. The gaps
are assumptions. The mirror's clock is stepped by them (``Clock``), so the
run does not wait them out, and only the reads are timed.

Each tool, every read:

* Bifrost with the mirror: ``Mirror.read`` (server/src/bifrost_mcp/mirror.py),
  which every tool that reads a circuit calls, with the default trust window,
  over Bifrost's default path (the SKILL relay over SSH, paramiko), as on a
  release where skill_selftest's stamp check passed, so the change stamp may
  answer a check without reading the cell (``mirror.stamp_needs_selftest``
  off here, since the stand-in has no self-test record);
* the same with the stamp not confirmed (the default until the self-test has
  passed, and what agent.il 1.3.0 does): every check reads the cell;
* Bifrost with ``mirror.trust_s = 0``, with and without the stamp: every read
  checks the copy, as when no two of an agent's reads fall inside the trust
  window, the case where the mirror saves least;
* Bifrost without it (``mirror.enabled = false``): the same call, answered by
  ``ag_getSch`` with the whole cell every read, as before the mirror;
* virtuoso-bridge-lite and skillbridge: the whole cell every read, as
  ``benchBytes(N)`` with N the cell's size, the way the task race reads a cell
  (benchmark/tasks/race.py). Neither keeps what it read.
* For the instance: ``Mirror.read_instance`` with the mirror (stamp
  confirmed) and without it (``ag_getInst`` every read), and the other two
  tools reading the instance's size with ``benchBytes``.

The cell is the stand-in's made-up ``bench_280``: 280 transistors, about
20 kB as ``ag_getSch`` prints it, the size the task race assumes for a cell's
instances; the instance is its ``M1``, with a made-up CDF of 60 parameters.
The stand-in (benchmark/competitors/standin.py) answers at once, so
Virtuoso's own time to read the cell is not in the times. It counts instead
how many times it read the cell or instance (``benchReads``, outside the
timed part): a check answered by the stamp does not read it; any other check,
and every read without the mirror, does. The stand-in's stamp is the cell's
edit count: it plays a cell never open with unsaved changes, whose files have
settled by the next check, so it shows what the stamp can save, not how often
a real design session meets those conditions. Every answer is checked
outside the timed part: Bifrost's lines against the cell as the stand-in
holds it after the edits so far, how the mirror answered and how Virtuoso
checked against the script; the other tools' answers byte for byte. A wrong
answer or a failed read is an error, and its time is still recorded.

The rig is the task race's (benchmark/competitors/bench.py, ``rig`` and
``delayed``; benchmark/REPORT.md, section 5, has the commands that set up the
SSH server):

    taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/mirror.py \\
        --vbl <virtuoso-bridge-lite checkout> --skillbridge <skillbridge checkout>
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "server" / "src"))
sys.path.insert(0, str(REPO / "benchmark" / "competitors"))

import bench  # noqa: E402
from standin import INST_PARAMS, bench_cell, bench_instance, payload  # noqa: E402

LIB, CELL, VIEW, INST = "demo_lib", "bench_280", "schematic", "M1"
#: The review session (assumptions): turns, reads of the cell in each turn,
#: seconds between reads in a turn and between turns, and the turn before
#: which the designer changes the cell.
TURNS = 30
READS = 3
READ_GAP_S = 2.0
TURN_GAP_S = 30.0
EDIT_BEFORE = 16

#: Seconds a copy may be confirmed by the stamp alone (mirror.stamp_s, its default).
STAMP_S = 60.0
#: Each Bifrost lane: what it reads, its trust window (None: the mirror off)
#: and whether the change stamp may answer a check.
BIFROST = {
    "mirror": ("cell", 10.0, True),
    "mirror, stamp not confirmed": ("cell", 10.0, False),
    "mirror, every read checked": ("cell", 0.0, True),
    "mirror, every read checked, stamp not confirmed": ("cell", 0.0, False),
    "no mirror": ("cell", None, False),
    "instance, mirror": ("instance", 10.0, True),
    "instance, no mirror": ("instance", None, False),
}
#: The other tools' lanes and what each reads.
OTHERS = {"each read": "cell", "instance, each read": "instance"}
#: Each tool's way of reading, in the order the results list them.
LANES = (tuple(("Bifrost", way) for way, (what, *_) in BIFROST.items() if what == "cell")
         + (("virtuoso-bridge-lite", "each read"), ("skillbridge", "each read"))
         + tuple(("Bifrost", way) for way, (what, *_) in BIFROST.items() if what == "instance")
         + (("virtuoso-bridge-lite", "instance, each read"),
            ("skillbridge", "instance, each read")))
RELAY = "over the SKILL relay over SSH (paramiko)"
HOW = {("Bifrost", "mirror"): f"Mirror.read, the mirror on (trust window 10 s), the change "
                              f"stamp confirmed, {RELAY}",
       ("Bifrost", "mirror, stamp not confirmed"): f"Mirror.read, the mirror on (trust window "
                                                   f"10 s), every check reading the cell, {RELAY}",
       ("Bifrost", "mirror, every read checked"): f"Mirror.read with mirror.trust_s = 0, the "
                                                  f"change stamp confirmed, {RELAY}",
       ("Bifrost", "mirror, every read checked, stamp not confirmed"):
           f"Mirror.read with mirror.trust_s = 0, every check reading the cell, {RELAY}",
       ("Bifrost", "no mirror"): f"Mirror.read with mirror.enabled = false: ag_getSch every "
                                 f"read, {RELAY}",
       ("Bifrost", "instance, mirror"): f"Mirror.read_instance, the mirror on (trust window "
                                        f"10 s), the change stamp confirmed, {RELAY}",
       ("Bifrost", "instance, no mirror"): f"Mirror.read_instance with mirror.enabled = false: "
                                           f"ag_getInst every read, {RELAY}",
       ("virtuoso-bridge-lite", "each read"): "VirtuosoClient.execute_skill through "
                                              "its tunnel and daemon",
       ("skillbridge", "each read"): "Workspace through ssh -N -L to its Unix socket "
                                     "(its default)",
       ("virtuoso-bridge-lite", "instance, each read"): "VirtuosoClient.execute_skill "
                                                         "through its tunnel and daemon",
       ("skillbridge", "instance, each read"): "Workspace through ssh -N -L to its Unix "
                                               "socket (its default)"}


def cell_lines(edits: int) -> list[str]:
    """The cell as the stand-in prints it after *edits* changes."""
    return [x.decode() for x in bench_cell(LIB.encode(), CELL.encode(), VIEW.encode(), edits)]


def instance_lines(edits: int) -> list[str]:
    """The instance as the stand-in prints it after *edits* changes."""
    lines, _why = bench_instance(LIB.encode(), CELL.encode(), INST.encode(), VIEW.encode(),
                                 edits)
    return [x.decode() for x in lines]


CELL_BYTES = sum(len(line) + 1 for line in cell_lines(0))
INST_BYTES = sum(len(line) + 1 for line in instance_lines(0))


class Clock:
    """The mirror's clock, stepped by the script instead of waited out."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Counted:
    """The Ciw as the mirror sees it, keeping every answer that came back
    from Virtuoso; counted after the clock stops."""

    def __init__(self, ciw) -> None:
        self.ciw, self.answers = ciw, []

    def run(self, expr: str, **kwargs):
        result = self.ciw.run(expr, **kwargs)
        self.answers.append(result)
        return result

    def __getattr__(self, name: str):
        return getattr(self.ciw, name)


def scripted(trust_s: float | None, stamp: bool) -> list[tuple[str, str | None]]:
    """How the mirror should answer each read of the review, in order: the
    answer ("copy", "same", "read", or "plain" with the mirror off) and, for
    a check that found it unchanged, how Virtuoso decided it ("stamp" or
    "read"; a whole read always read it, and says nothing). The first read of
    the session, and the first after the edit, bring it whole; a read inside
    the trust window comes from the copy; any other checks. A check is
    answered by the stamp when the stamp may answer and the copy was last
    compared in full less than STAMP_S ago; otherwise Virtuoso reads it."""
    out, compared = [], None
    for turn in range(1, TURNS + 1):
        for k in range(READS):
            now = turn * TURN_GAP_S + k * READ_GAP_S
            if trust_s is None:
                out.append(("plain", None))
            elif (turn, k) in ((1, 0), (EDIT_BEFORE, 0)):
                out.append(("read", None))
                compared = now
            elif k and READ_GAP_S * k < trust_s:
                out.append(("copy", None))
            elif stamp and now - compared < STAMP_S:
                out.append(("same", "stamp"))
            else:
                out.append(("same", "read"))
                compared = now
    return out


def edit(tool, state: dict) -> None:
    """The designer changes the cell in Virtuoso. Sent over the relay for
    want of another way into the stand-in, outside the timed part, and not
    through the mirror, so the mirror is not told."""
    result = tool.ciw.run(f'benchEdit("{LIB}" "{CELL}")')
    if result.status != "OK":
        raise RuntimeError(f"benchEdit: {result.status} {result.text[:120]}")
    state["edits"] = int(result.lines[0])


def virtuoso_reads(tool) -> int:
    """How many times the stand-in has read a cell or instance (benchReads)."""
    result = tool.ciw.run("benchReads()")
    if result.status != "OK":
        raise RuntimeError(f"benchReads: {result.status} {result.text[:120]}")
    return int(result.lines[0])


def bifrost_session(tool, way: str, state: dict) -> tuple[list[dict], int]:
    """One review through ``Mirror.read`` (or ``read_instance``) in the lane
    *way*: each read's time, how it was answered, its calls to Virtuoso and
    answer bytes, and whether it was right; and how many times Virtuoso read
    the cell or instance in the session."""
    from bifrost_mcp.ciw import SkillApi
    from bifrost_mcp.config import Config
    from bifrost_mcp.mirror import Mirror

    what, trust_s, stamp = BIFROST[way]
    cfg = Config()
    cfg.mirror.enabled = trust_s is not None
    cfg.mirror.trust_s = trust_s or 0.0
    cfg.mirror.stamp_s = STAMP_S
    # The stamp lanes play a release whose self-test passed its stamp check
    # (the stand-in has no record); the others keep the default, which waits
    # for that check, so every check reads the cell.
    cfg.mirror.stamp_needs_selftest = not stamp
    clock = Clock()
    counted = Counted(tool.ciw)
    mirror = Mirror(SkillApi(counted, tool.ciw.guard), cfg, clock=clock)
    if what == "cell":
        def read():
            return mirror.read(LIB, CELL, VIEW)
        want = cell_lines
    else:
        def read():
            return mirror.read_instance(LIB, CELL, INST, VIEW)
        want = instance_lines
    script = iter(scripted(trust_s, stamp))
    reads = []
    start_reads = virtuoso_reads(tool)
    for turn in range(1, TURNS + 1):
        if turn == EDIT_BEFORE:
            edit(tool, state)
        for k in range(READS):
            clock.now = turn * TURN_GAP_S + k * READ_GAP_S
            before = len(counted.answers)
            dt, result, exc = bench.timed(read)
            answers = counted.answers[before:]
            mirrored = (result.mirror or {}) if result else {}
            answer = mirrored.get("answer", "plain") if result else "failed"
            by = mirrored.get("checked_by")
            right = (exc is None and result.status == "OK" and bool(result.exact)
                     and result.lines == want(state["edits"])
                     and (answer, by) == next(script)
                     and mirror.off_reason is None and mirror.instance_off_reason is None)
            reads.append({"s": dt, "answer": answer, "by": by, "calls": len(answers),
                          "bytes": sum(len(line.encode()) + 1
                                       for a in answers for line in a.lines),
                          "right": right, "error": None if exc is None else repr(exc)[:200]})
    return reads, virtuoso_reads(tool) - start_reads


def other_session(tool, what: str) -> tuple[list[dict], int]:
    """One review through virtuoso-bridge-lite or skillbridge: the whole cell
    (or instance) every read, as the task race reads it. Each read runs the
    SKILL that reads it, so Virtuoso reads it every time: counted so, since
    the stand-in answers benchBytes without a cell."""
    size = CELL_BYTES if what == "cell" else INST_BYTES
    text = payload(size).decode()
    want = text if tool.tool == "skillbridge" else f'"{text}"'
    reads = []
    for _turn in range(1, TURNS + 1):
        for _k in range(READS):
            dt, got, exc = bench.timed(lambda: tool.call(f"benchBytes({size})"))
            reads.append({"s": dt, "answer": "plain", "by": None, "calls": 1,
                          "bytes": len(got.encode()) if isinstance(got, str) else 0,
                          "right": exc is None and got == want,
                          "error": None if exc is None else repr(exc)[:200]})
    return reads, len(reads)


def summary(rtt: int, lane: tuple[str, str],
            runs: list[tuple[list[dict], int]]) -> dict:
    """One lane at one round trip: the session's time over the repeats, and
    each kind of answer's time per read over every read of every repeat."""
    sessions = [reads for reads, _ in runs]
    in_virtuoso = sorted({n for _, n in runs})
    totals = [round(sum(r["s"] for r in reads) * 1000.0, 2) for reads in sessions]
    kinds: dict[str, list[float]] = {}
    for reads in sessions:
        for r in reads:
            kinds.setdefault(r["answer"], []).append(r["s"] * 1000.0)
    first = sessions[0]
    counts: dict[str, int] = {}
    checked_by: dict[str, int] = {}
    for r in first:
        counts[r["answer"]] = counts.get(r["answer"], 0) + 1
        if r["by"]:
            checked_by[r["by"]] = checked_by.get(r["by"], 0) + 1
    errors = sum(not r["right"] for reads in sessions for r in reads)
    shown = sorted({r["error"] for reads in sessions for r in reads if r["error"]})
    return {"rtt_ms": rtt, "tool": lane[0], "way": lane[1], "how": HOW[lane],
            "n": len(totals), "reads": len(first),
            "median_ms": round(statistics.median(totals), 2),
            "min_ms": min(totals), "max_ms": max(totals),
            "answers": counts, "checked_by": checked_by,
            "what": "instance" if "instance" in lane[1] else "cell",
            # How many times Virtuoso read the cell or instance in a session;
            # a list when the repeats differed.
            "virtuoso_reads": in_virtuoso[0] if len(in_virtuoso) == 1 else in_virtuoso,
            "per_read_ms": {kind: {"n": len(ms), "median": round(statistics.median(ms), 3),
                                   "min": round(min(ms), 3), "max": round(max(ms), 3)}
                            for kind, ms in sorted(kinds.items())},
            "calls": sum(r["calls"] for r in first),
            "answer_bytes": sum(r["bytes"] for r in first),
            "errors": errors, "error_text": shown[:3], "samples_ms": totals}


def measure(setup, rtt: int, args, token: str, state: dict) -> list[dict]:
    """Every lane's review session, *args.repeats* rounds, interleaved."""
    bif = bench.BifrostSkill(setup, "paramiko")
    vbl = bench.VblSkill(setup, token)
    sb = bench.SkillbridgeSkill(setup, False)
    runs = {("Bifrost", way): (lambda way=way: bifrost_session(bif, way, state))
            for way in BIFROST}
    for tool in (vbl, sb):
        for way, what in OTHERS.items():
            runs[(tool.tool, way)] = lambda tool=tool, what=what: other_session(tool, what)
    sessions: dict[tuple[str, str], list[tuple[list[dict], int]]] = {lane: [] for lane in LANES}
    try:
        for tool in (bif, vbl, sb):
            tool.open()
            tool.call("plus(1 1)")           # warm: opening is bench.py's connect_skill
        # Each round runs every lane once, starting one lane later each time,
        # so drift on the machine falls on all of them alike.
        for n in range(args.repeats):
            for lane in LANES[n % len(LANES):] + LANES[:n % len(LANES)]:
                sessions[lane].append(runs[lane]())
    finally:
        for tool in (bif, vbl, sb):
            tool.close()
    rows = [summary(rtt, lane, sessions[lane]) for lane in LANES]
    for row in rows:
        print(f"  {row['tool']} ({row['way']}): {row['median_ms']} ms a session, "
              f"{row['calls']} calls, {row['answer_bytes']} bytes, "
              f"{row['virtuoso_reads']} reads in Virtuoso, errors {row['errors']}", flush=True)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vbl", type=Path, required=True, help="virtuoso-bridge-lite checkout")
    ap.add_argument("--skillbridge", type=Path, required=True, help="skillbridge checkout")
    ap.add_argument("--user", default="eda")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--key", default=str(Path.home() / ".ssh" / "bench_key"))
    ap.add_argument("--rtt", default="0,20", help="round trips to add, ms (0 = loopback)")
    ap.add_argument("--server-cores", default="2,3",
                    help="cores for the SSH server and delay proxy; ignored, "
                         "with a note in the results, if the machine lacks them")
    ap.add_argument("--repeats", type=int, default=15)
    ap.add_argument("--out", type=Path, default=REPO / "benchmark" / "results" / "mirror.json")
    args = ap.parse_args()

    # Every tool's modules are imported before the clock starts.
    import bifrost_mcp.ciw  # noqa: F401
    import bifrost_mcp.mirror  # noqa: F401
    import bifrost_mcp.relay  # noqa: F401
    import bifrost_mcp.sshlink  # noqa: F401
    import skillbridge  # noqa: F401
    import virtuoso_bridge.virtuoso.basic.bridge  # noqa: F401

    work = Path(tempfile.mkdtemp(prefix="bench_mirror_"))
    rows, conditions = [], []
    state = {"edits": 0}          # the stand-in's cell starts unedited
    try:
        for rtt in [int(x) for x in args.rtt.split(",") if x.strip()]:
            # A fresh rig for each round trip. virtuoso-bridge-lite's daemon
            # keeps each request's nonce for at least 15 minutes and refuses
            # requests beyond RB_NONCE_CACHE_MAX (4,096, its default) in that
            # time; one round of this compressed review sends it about 2,700,
            # two rounds more than its limit. A real review sends 90 over
            # about 15 minutes. Each rig starts the stand-ins afresh, so the
            # stand-in's cell starts unedited again.
            with bench.rig(args, work) as (setup, token, cores):
                state["edits"] = 0
                with bench.delayed(setup, args, cores, rtt) as condition:
                    conditions.append(condition)
                    rows += measure(setup, rtt, args, token, state)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    out = {
        "what": "The schematic mirror, timed: an agent reading one cell again and again "
                "over a review, through Bifrost with and without the mirror, "
                "virtuoso-bridge-lite and skillbridge, against the stand-in Virtuoso",
        "environment": bench.environment(args, cores),
        "tools": bench.tool_versions(args),
        "session": {"turns": TURNS, "reads_per_turn": READS, "read_gap_s": READ_GAP_S,
                    "turn_gap_s": TURN_GAP_S, "edit_before_turn": EDIT_BEFORE,
                    "trust_s": {way: trust for way, (_, trust, _) in BIFROST.items()},
                    "stamp": {way: stamp for way, (*_, stamp) in BIFROST.items()},
                    "stamp_s": STAMP_S,
                    "what": f"{TURNS} turns of {READS} reads of one cell, {READ_GAP_S:g} s "
                            f"apart in a turn, turns {TURN_GAP_S:g} s apart; the designer "
                            f"changes the cell in Virtuoso and saves it before turn "
                            f"{EDIT_BEFORE}. Assumed; the mirror's clock is stepped, not "
                            "waited out"},
        "cell": {"name": f"{LIB}/{CELL}/{VIEW}", "lines": len(cell_lines(0)),
                 "bytes": CELL_BYTES,
                 "what": "the stand-in's made-up cell: 280 transistors, printed as "
                         "agent.il's ag_getSch prints a schematic"},
        "instance": {"name": f"{LIB}/{CELL}/{VIEW} {INST}", "lines": len(instance_lines(0)),
                     "bytes": INST_BYTES, "parameters": INST_PARAMS,
                     "what": f"one instance of that cell with a made-up CDF of {INST_PARAMS} "
                             "parameters, printed as agent.il's ag_getInst prints one"},
        "stamp": "the stand-in's change stamp is the cell's edit count: a cell never open "
                 "with unsaved changes, whose files have settled by the next check",
        "how": {f"{tool} ({way})": text for (tool, way), text in HOW.items()},
        "conditions": conditions,
        "repeats": args.repeats,
        "edits_at_end": state["edits"],
        "rigs": "a fresh rig (every tool's stand-in and helper started afresh) for each "
                "round trip: virtuoso-bridge-lite's daemon refuses requests beyond its "
                "nonce cache (RB_NONCE_CACHE_MAX, 4,096 kept 15 minutes, its default), "
                "which two rounds of this compressed review would exceed",
        "rows": rows,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
