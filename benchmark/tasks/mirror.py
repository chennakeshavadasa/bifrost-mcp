"""The schematic mirror, timed: an agent reading one cell again and again
over a review, through Bifrost with and without the mirror,
virtuoso-bridge-lite and skillbridge.

ROADMAP.md, item 3 ("the mirror"); docs/mirror.md says how it works. The
scripted session: an agent reviews one cell over ``TURNS`` turns. Each turn
reads the cell ``READS`` times, ``READ_GAP_S`` apart: every Bifrost tool that
reasons about a circuit (``get_schematic``, ``analyse_circuit``,
``review_schematic``, ...) reads it whole. Turns are ``TURN_GAP_S`` apart,
longer than the mirror's trust window, so each turn's first read checks the
copy against Virtuoso. Before turn ``EDIT_BEFORE`` the designer changes the
cell in Virtuoso, not through Bifrost, so the mirror is not told; the next
read must show the change. The gaps are assumptions. The mirror's clock is
stepped by them (``Clock``), so the run does not wait them out, and only the
reads are timed.

Each tool, every read:

* Bifrost with the mirror: ``Mirror.read`` (server/src/bifrost_mcp/mirror.py),
  which every tool that reads a circuit calls, with the default trust window,
  over Bifrost's default path (the SKILL relay over SSH, paramiko);
* Bifrost with the mirror and ``mirror.trust_s = 0``: every read checks the
  copy, as when no two of an agent's reads fall inside the trust window, the
  case where the mirror saves least;
* Bifrost without it (``mirror.enabled = false``): the same call, answered by
  ``ag_getSch`` with the whole cell every read, as before the mirror;
* virtuoso-bridge-lite and skillbridge: the whole cell every read, as
  ``benchBytes(N)`` with N the cell's size, the way the task race reads a cell
  (benchmark/tasks/race.py). Neither keeps what it read.

The cell is the stand-in's made-up ``bench_280``: 280 transistors, about
20 kB as ``ag_getSch`` prints it, the size the task race assumes for a cell's
instances. The stand-in (benchmark/competitors/standin.py) answers at once,
so Virtuoso's own time to read the cell is not in the numbers; a check reads
the cell in Virtuoso just as a read does, so that time would add to every
read but the ones answered from the copy. Every answer is checked outside the
timed part: Bifrost's lines against the cell as the stand-in holds it after
the edits so far, and how the mirror answered against the script; the other
tools' answers byte for byte. A wrong answer or a failed read is an error,
and its time is still recorded.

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
from standin import bench_cell, payload  # noqa: E402

LIB, CELL, VIEW = "demo_lib", "bench_280", "schematic"
#: The review session (assumptions): turns, reads of the cell in each turn,
#: seconds between reads in a turn and between turns, and the turn before
#: which the designer changes the cell.
TURNS = 30
READS = 3
READ_GAP_S = 2.0
TURN_GAP_S = 30.0
EDIT_BEFORE = 16

#: Each tool's way of reading, in the order the results list them.
LANES = (("Bifrost", "mirror"), ("Bifrost", "mirror, every read checked"),
         ("Bifrost", "no mirror"),
         ("virtuoso-bridge-lite", "each read"), ("skillbridge", "each read"))
#: The trust window of each Bifrost lane; None: the mirror off.
TRUST_S = {"mirror": 10.0, "mirror, every read checked": 0.0, "no mirror": None}
HOW = {("Bifrost", "mirror"): "Mirror.read, the mirror on (trust window 10 s), "
                              "over the SKILL relay over SSH (paramiko)",
       ("Bifrost", "mirror, every read checked"): "Mirror.read with mirror.trust_s = 0: "
                                                  "every read checks the copy, over the "
                                                  "SKILL relay over SSH (paramiko)",
       ("Bifrost", "no mirror"): "Mirror.read with mirror.enabled = false: ag_getSch "
                                 "every read, over the SKILL relay over SSH (paramiko)",
       ("virtuoso-bridge-lite", "each read"): "VirtuosoClient.execute_skill through "
                                              "its tunnel and daemon",
       ("skillbridge", "each read"): "Workspace through ssh -N -L to its Unix socket "
                                     "(its default)"}


def cell_lines(edits: int) -> list[str]:
    """The cell as the stand-in prints it after *edits* changes."""
    return [x.decode() for x in bench_cell(LIB.encode(), CELL.encode(), VIEW.encode(), edits)]


CELL_BYTES = sum(len(line) + 1 for line in cell_lines(0))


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


def scripted(turn: int, k: int, trust_s: float | None) -> str:
    """How the mirror should answer read *k* of *turn*: the first read of
    the session, and the first after the edit, bring the cell whole; any
    other read checks and finds it unchanged, unless it falls inside the
    trust window, as a turn's later reads do, and comes from the copy."""
    if trust_s is None:
        return "plain"
    if turn in (1, EDIT_BEFORE) and not k:
        return "read"
    return "copy" if k and READ_GAP_S * k < trust_s else "same"


def edit(tool, state: dict) -> None:
    """The designer changes the cell in Virtuoso. Sent over the relay for
    want of another way into the stand-in, outside the timed part, and not
    through the mirror, so the mirror is not told."""
    result = tool.ciw.run(f'benchEdit("{LIB}" "{CELL}")')
    if result.status != "OK":
        raise RuntimeError(f"benchEdit: {result.status} {result.text[:120]}")
    state["edits"] = int(result.lines[0])


def bifrost_session(tool, trust_s: float | None, state: dict) -> list[dict]:
    """One review through ``Mirror.read`` with the trust window *trust_s*
    (None: the mirror off); each read's time, how it was answered, its calls
    to Virtuoso and answer bytes, and whether it was right."""
    from bifrost_mcp.ciw import SkillApi
    from bifrost_mcp.config import Config
    from bifrost_mcp.mirror import Mirror

    cfg = Config()
    cfg.mirror.enabled = trust_s is not None
    cfg.mirror.trust_s = trust_s or 0.0
    clock = Clock()
    counted = Counted(tool.ciw)
    mirror = Mirror(SkillApi(counted, tool.ciw.guard), cfg, clock=clock)
    reads = []
    for turn in range(1, TURNS + 1):
        if turn == EDIT_BEFORE:
            edit(tool, state)
        for k in range(READS):
            clock.now = turn * TURN_GAP_S + k * READ_GAP_S
            before = len(counted.answers)
            dt, result, exc = bench.timed(lambda: mirror.read(LIB, CELL, VIEW))
            answers = counted.answers[before:]
            answer = (result.mirror or {}).get("answer", "plain") if result else "failed"
            right = (exc is None and result.status == "OK" and bool(result.exact)
                     and result.lines == cell_lines(state["edits"])
                     and answer == scripted(turn, k, trust_s)
                     and mirror.off_reason is None)
            reads.append({"s": dt, "answer": answer, "calls": len(answers),
                          "bytes": sum(len(line.encode()) + 1
                                       for a in answers for line in a.lines),
                          "right": right, "error": None if exc is None else repr(exc)[:200]})
    return reads


def other_session(tool) -> list[dict]:
    """One review through virtuoso-bridge-lite or skillbridge: the whole cell
    every read, as the task race reads it."""
    text = payload(CELL_BYTES).decode()
    want = text if tool.tool == "skillbridge" else f'"{text}"'
    reads = []
    for _turn in range(1, TURNS + 1):
        for _k in range(READS):
            dt, got, exc = bench.timed(lambda: tool.call(f"benchBytes({CELL_BYTES})"))
            reads.append({"s": dt, "answer": "plain", "calls": 1,
                          "bytes": len(got.encode()) if isinstance(got, str) else 0,
                          "right": exc is None and got == want,
                          "error": None if exc is None else repr(exc)[:200]})
    return reads


def summary(rtt: int, lane: tuple[str, str], sessions: list[list[dict]]) -> dict:
    """One lane at one round trip: the session's time over the repeats, and
    each kind of answer's time per read over every read of every repeat."""
    totals = [round(sum(r["s"] for r in reads) * 1000.0, 2) for reads in sessions]
    kinds: dict[str, list[float]] = {}
    for reads in sessions:
        for r in reads:
            kinds.setdefault(r["answer"], []).append(r["s"] * 1000.0)
    first = sessions[0]
    counts: dict[str, int] = {}
    for r in first:
        counts[r["answer"]] = counts.get(r["answer"], 0) + 1
    errors = sum(not r["right"] for reads in sessions for r in reads)
    shown = sorted({r["error"] for reads in sessions for r in reads if r["error"]})
    return {"rtt_ms": rtt, "tool": lane[0], "way": lane[1], "how": HOW[lane],
            "n": len(totals), "reads": len(first),
            "median_ms": round(statistics.median(totals), 2),
            "min_ms": min(totals), "max_ms": max(totals),
            "answers": counts,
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
    runs = {("Bifrost", way): (lambda trust=trust: bifrost_session(bif, trust, state))
            for way, trust in TRUST_S.items()}
    runs |= {("virtuoso-bridge-lite", "each read"): lambda: other_session(vbl),
            ("skillbridge", "each read"): lambda: other_session(sb)}
    sessions: dict[tuple[str, str], list[list[dict]]] = {lane: [] for lane in LANES}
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
              f"{row['calls']} calls, {row['answer_bytes']} bytes, errors {row['errors']}",
              flush=True)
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
        with bench.rig(args, work) as (setup, token, cores):
            for rtt in [int(x) for x in args.rtt.split(",") if x.strip()]:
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
                    "trust_s": {way: trust for way, trust in TRUST_S.items()},
                    "what": f"{TURNS} turns of {READS} reads of one cell, {READ_GAP_S:g} s "
                            f"apart in a turn, turns {TURN_GAP_S:g} s apart; the designer "
                            f"changes the cell in Virtuoso before turn {EDIT_BEFORE}. "
                            "Assumed; the mirror's clock is stepped, not waited out"},
        "cell": {"name": f"{LIB}/{CELL}/{VIEW}", "lines": len(cell_lines(0)),
                 "bytes": CELL_BYTES,
                 "what": "the stand-in's made-up cell: 280 transistors, printed as "
                         "agent.il's ag_getSch prints a schematic"},
        "how": {f"{tool} ({way})": text for (tool, way), text in HOW.items()},
        "conditions": conditions,
        "repeats": args.repeats,
        "edits_at_end": state["edits"],
        "rows": rows,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
