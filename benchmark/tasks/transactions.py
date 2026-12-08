"""One-trip transactions, timed: an agent resizing devices in one cell through
Bifrost's transactions, the plan committed in one call and a change at a
time, and the same edits through virtuoso-bridge-lite and skillbridge.

ROADMAP.md, item 2 ("one-trip transactions"); docs/transactions.md says how
it works. Each run is one transaction of N changes on the stand-in's made-up
cell ``agent_scratch/bench_280`` (280 transistors, about 20 kB as
``ag_getSch`` prints it; ``agent_scratch`` is the library Bifrost may write
to by default). Change k sets ``w`` (4u to 4.8u) or ``nf`` (2 to 4), in turn,
on instance M(k // 2 + 1): N = 4 is the task race's resize (benchmark/tasks/
race.py: w and nf on both halves of a pair), N = 50 the ROADMAP's target,
N = 200 a plan long enough to go in parts.

Each tool, every run:

* Bifrost: ``DesignTransaction`` (server/src/bifrost_mcp/transaction.py) as
  the ``tx_*`` tools drive it, with the snapshot read through the schematic
  mirror, as the session wires it (``Mirror.read``, told of every call by
  ``Ciw.on_call``), the change stamp confirmed. First, not timed, the agent
  reads the cell (``Mirror.read``), as it would before deciding what to
  change. Then, each timed: ``tx_begin`` (the mirror's check against
  Virtuoso), N ``tx_stage``, ``tx_commit(confirm=true)``, and
  ``tx_revert(confirm=true)``, which puts the cell back for the next run.

  - ``one call`` (``transactions.one_trip``, the default): the plan goes as
    ``ag_txCommit``, after ``ag_txPlan`` for each earlier part of a plan over
    1,200 characters, all sent together over the relay (``Ciw.run_many``):
    one round trip. The revert goes the same way.
  - ``a change at a time`` (``transactions.one_trip = false``, and what
    every commit did before agent.il 1.5.0): ``ag_setParam``, which saves
    the cell, and a re-read of the instance (``ag_getInst``) per change, then
    ``ag_checkAndSave``. The revert: ``ag_setParam`` and a re-read per change.

* virtuoso-bridge-lite and skillbridge have no transactions. Two ways an
  agent can make the same edits through them, timed the way the task race
  times a write (the stand-in changes nothing for them, so a write is timed
  as its traffic, not its effect, and each request is a short ``benchBytes``
  call, not the SKILL an agent would send, while Bifrost's plan is sent in
  full):

  - ``each edit``: one call to write each value (answer ``t``, 1 byte), one
    to read it back (a value, ``READBACK_BYTES``, the task race's size), and
    one to save at the end; the revert likewise;
  - ``merged by hand``: one SKILL program, written by the agent, that sets
    every value, reads each back and saves, answering the values
    (``READBACK_BYTES`` each); the revert likewise. One round trip, like
    Bifrost's one call; what it does not do is up to the agent who wrote it:
    nothing in it refuses a value someone changed since the agent read it,
    puts values back when one does not take, or runs the CDF callbacks,
    unless the agent wrote that too.

The stand-in (benchmark/competitors/standin.py) answers at once and its
made-up CDF has no callbacks, so Virtuoso's own time to set, read back and
save is not in the times. It counts instead how many times it saved the cell
(``benchSaves``, outside the timed part): ``ag_setParam`` saves after every
change. Every run is checked outside the timed part: Bifrost's answers (the
transaction committed, by the path asked for, every change applied, then
reverted clean) and the cell as the stand-in holds it after the commit and
after the revert; the other tools' answers byte for byte. A wrong answer or
a failure is an error, and its time is still recorded.

virtuoso-bridge-lite's daemon keeps each request's nonce for 15 minutes and
refuses requests beyond 4,096 in that time (``RB_NONCE_CACHE_MAX``, its
default), so each plan size gets a fresh rig, and a size gets no more repeats
than that budget allows (``repeats`` per size in the results).

The rig is the task race's (benchmark/competitors/bench.py, ``rig`` and
``delayed``; benchmark/REPORT.md, section 5, has the commands that set up the
SSH server):

    taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/transactions.py \\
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

LIB, CELL, VIEW = "agent_scratch", "bench_280", "schematic"
#: Plan sizes: the task race's resize, the ROADMAP's target, a plan in parts.
SIZES = (4, 50, 200)
#: The changes, taken in turn: (parameter, value before, value after).
EDITS = (("w", "4u", "4.8u"), ("nf", "2", "4"))
#: Bytes a value read back answers through the other tools (the task race's).
READBACK_BYTES = 40
#: virtuoso-bridge-lite's daemon: requests it takes in 15 minutes
#: (RB_NONCE_CACHE_MAX, its default), and a margin for the warm-up calls.
VBL_NONCES, VBL_MARGIN = 4096, 16

#: Bifrost's two ways, and whether each commits in one call.
BIFROST = {"one call": True, "a change at a time": False}
#: The other tools' two ways.
OTHERS = ("each edit", "merged by hand")
LANES = (tuple(("Bifrost", way) for way in BIFROST)
         + tuple((tool, way) for tool in ("virtuoso-bridge-lite", "skillbridge")
                 for way in OTHERS))
RELAY = "over the SKILL relay over SSH (paramiko)"
HOW = {
    ("Bifrost", "one call"): "DesignTransaction with transactions.one_trip on: the plan "
                             f"as ag_txCommit (ag_txPlan before it for a plan in parts), "
                             f"sent together, {RELAY}",
    ("Bifrost", "a change at a time"): "DesignTransaction with transactions.one_trip off: "
                                       "ag_setParam and ag_getInst per change, then "
                                       f"ag_checkAndSave, {RELAY}",
    ("virtuoso-bridge-lite", "each edit"): "VirtuosoClient.execute_skill through its tunnel "
                                           "and daemon: a write and a read-back per change, "
                                           "then a save",
    ("virtuoso-bridge-lite", "merged by hand"): "VirtuosoClient.execute_skill through its "
                                                "tunnel and daemon: one call",
    ("skillbridge", "each edit"): "Workspace through ssh -N -L to its Unix socket (its "
                                  "default): a write and a read-back per change, then a save",
    ("skillbridge", "merged by hand"): "Workspace through ssh -N -L to its Unix socket (its "
                                       "default): one call",
}


def plan(n: int) -> list[tuple[str, str, str, str]]:
    """The N changes: (instance, parameter, value before, value after)."""
    return [(f"M{k // 2 + 1}", *EDITS[k % 2]) for k in range(n)]


def cell_lines(values: dict | None = None) -> list[str]:
    """The cell as the stand-in prints it, with *values* written."""
    return [x.decode() for x in bench_cell(LIB.encode(), CELL.encode(), VIEW.encode(), 0,
                                           values)]


def committed_lines(n: int) -> list[str]:
    """The cell once the N changes have landed."""
    return cell_lines({(inst.encode(), param.encode()): after.encode()
                       for inst, param, _, after in plan(n)})


def vbl_requests(n: int) -> int:
    """Requests one run sends virtuoso-bridge-lite: both of its ways, the
    commit and the revert."""
    return 2 * ((2 * n + 1) + 1)


def repeats_for(n: int, wanted: int) -> int:
    """At most *wanted*, and no more than virtuoso-bridge-lite's nonce cache
    takes for a rig."""
    return max(1, min(wanted, (VBL_NONCES - VBL_MARGIN) // vbl_requests(n)))


def answer_bytes(result) -> int:
    lines = getattr(result, "lines", None) or []
    return sum(len(line.encode()) + 1 for line in lines)


class Counted:
    """The Ciw as Bifrost's code sees it, counting what goes to Virtuoso:
    calls, round trips (a call, or calls sent together) and the bytes of
    each request and answer. Read after the clock stops."""

    def __init__(self, ciw) -> None:
        self.ciw = ciw
        self.calls = self.trips = self.sent = self.got = 0

    def run(self, expr: str, **kwargs):
        result = self.ciw.run(expr, **kwargs)
        self.calls, self.trips = self.calls + 1, self.trips + 1
        self.sent += len(expr.encode())
        self.got += answer_bytes(result)
        return result

    def run_many(self, exprs: list[str], **kwargs):
        results = self.ciw.run_many(exprs, **kwargs)
        self.calls, self.trips = self.calls + len(exprs), self.trips + 1
        self.sent += sum(len(e.encode()) for e in exprs)
        self.got += sum(answer_bytes(r) for r in results)
        return results

    def mark(self) -> tuple[int, int, int, int]:
        return self.calls, self.trips, self.sent, self.got

    def since(self, mark: tuple[int, int, int, int]) -> dict:
        now = self.mark()
        return dict(zip(("calls", "trips", "request_bytes", "answer_bytes"),
                        (b - a for a, b in zip(mark, now))))

    def __getattr__(self, name: str):
        return getattr(self.ciw, name)


def untimed(tool, expr: str):
    """A call outside the timed part, the mirror not told of it."""
    hook, tool.ciw.on_call = tool.ciw.on_call, None
    try:
        result = tool.ciw.run(expr)
    finally:
        tool.ciw.on_call = hook
    if result.status != "OK":
        raise RuntimeError(f"{expr}: {result.status} {result.text[:120]}")
    return result


def saves(tool) -> int:
    """How many times the stand-in has saved a cell (benchSaves)."""
    return int(untimed(tool, "benchSaves()").lines[0])


def held(tool) -> list[str]:
    """The cell as the stand-in holds it now."""
    return untimed(tool, f'ag_getSch("{LIB}" "{CELL}" "{VIEW}")').lines


def bifrost_run(tool, way: str, n: int) -> dict:
    """One transaction of N changes, and its revert, the *way* given."""
    from bifrost_mcp.ciw import SkillApi
    from bifrost_mcp.config import Config
    from bifrost_mcp.mirror import Mirror
    from bifrost_mcp.transaction import DesignTransaction

    cfg = Config()
    # A release whose self-test passed its stamp check (the stand-in has no
    # record): the check tx_begin makes may be answered by the stamp.
    cfg.mirror.stamp_needs_selftest = False
    counted = Counted(tool.ciw)
    api = SkillApi(counted, tool.ciw.guard)
    mirror = Mirror(api, cfg)
    tool.ciw.on_call = mirror.saw_call          # as the session wires it
    errors: list[str] = []
    out: dict = {}
    try:
        mirror.read(LIB, CELL, VIEW)            # the agent reads the cell first
        tx = DesignTransaction(api=api, guard=tool.ciw.guard, journal=tool.ciw.journal,
                               lib=LIB, cell=CELL, view=VIEW, read=mirror.read,
                               one_trip=BIFROST[way])
        steps = plan(n)
        saved = saves(tool)
        mark = counted.mark()
        out["begin_s"], begun, exc = bench.timed(tx.begin)
        out["begin"] = counted.since(mark)
        if exc is not None or begun.get("state") != "open":
            errors.append(f"begin: {exc!r}"[:200] if exc else f"begin: {begun}"[:200])
        out["stage_s"], _, exc = bench.timed(
            lambda: [tx.stage(inst, param, after) for inst, param, _, after in steps])
        if exc is not None:
            errors.append(f"stage: {exc!r}"[:200])
        mark = counted.mark()
        out["commit_s"], done, exc = bench.timed(lambda: tx.commit(confirm=True))
        out["commit"] = counted.since(mark)
        out["commit"]["saves"] = saves(tool) - saved
        how = "one_trip" if BIFROST[way] else "per_change"
        if exc is not None:
            errors.append(f"commit: {exc!r}"[:200])
        elif (done.get("state") != "committed" or done.get("how") != how
              or len(done.get("applied", [])) != n
              or any(c["status"] != "applied" for c in done["applied"])):
            errors.append(f"commit: {json.dumps(done)[:200]}")
        if held(tool) != committed_lines(n):
            errors.append("commit: the cell does not hold the values asked for")
        saved = saves(tool)
        mark = counted.mark()
        out["revert_s"], back, exc = bench.timed(lambda: tx.revert(confirm=True))
        out["revert"] = counted.since(mark)
        out["revert"]["saves"] = saves(tool) - saved
        if exc is not None:
            errors.append(f"revert: {exc!r}"[:200])
        elif back.get("state") != "reverted" or not back.get("clean"):
            errors.append(f"revert: {json.dumps(back)[:200]}")
        if held(tool) != cell_lines():
            errors.append("revert: the cell is not back as it began")
    finally:
        tool.ciw.on_call = None
    out["errors"] = errors
    return out


def other_run(tool, way: str, n: int) -> dict:
    """The same N changes, and their revert, through virtuoso-bridge-lite or
    skillbridge, the *way* given; every answer checked after the clock."""
    sizes = [1, READBACK_BYTES] * n + [1] if way == "each edit" else [READBACK_BYTES * n]

    def want(size: int) -> str:
        text = payload(size).decode()
        return text if tool.tool == "skillbridge" else f'"{text}"'

    out: dict = {}
    errors: list[str] = []
    for step in ("commit", "revert"):
        got: list[str] = []
        dt, _, exc = bench.timed(lambda: [got.append(tool.call(f"benchBytes({size})"))
                                          for size in sizes])
        out[f"{step}_s"] = dt
        out[step] = {"calls": len(sizes), "trips": len(sizes),
                     "request_bytes": sum(len(f"benchBytes({s})") for s in sizes),
                     "answer_bytes": sum(len(a.encode()) for a in got)}
        if exc is not None:
            errors.append(f"{step}: {exc!r}"[:200])
        elif got != [want(s) for s in sizes]:
            errors.append(f"{step}: an answer was not the one sent")
    out["begin_s"] = out["stage_s"] = 0.0
    out["errors"] = errors
    return out


def summary(rtt: int, n: int, lane: tuple[str, str], runs: list[dict]) -> dict:
    """One lane, one plan size, one round trip, over its runs."""
    def ms(key: str) -> dict:
        values = [r[key] * 1000.0 for r in runs]
        return {"median": round(statistics.median(values), 3),
                "min": round(min(values), 3), "max": round(max(values), 3)}

    totals = [(r["begin_s"] + r["stage_s"] + r["commit_s"]) * 1000.0 for r in runs]
    first = runs[0]
    errors = sum(bool(r["errors"]) for r in runs)
    shown = sorted({e for r in runs for e in r["errors"]})
    return {"rtt_ms": rtt, "changes": n, "tool": lane[0], "way": lane[1], "how": HOW[lane],
            "n": len(runs),
            # begin, stage and commit: what an agent waits for, from tx_begin
            # to tx_commit's answer.
            "median_ms": round(statistics.median(totals), 2),
            "min_ms": round(min(totals), 2), "max_ms": round(max(totals), 2),
            "begin_ms": ms("begin_s"), "stage_ms": ms("stage_s"),
            "commit_ms": ms("commit_s"), "revert_ms": ms("revert_s"),
            "begin": first.get("begin"), "commit": first["commit"],
            "revert": first["revert"],
            "errors": errors, "error_text": shown[:3],
            "samples_ms": [round(t, 2) for t in totals]}


def measure(setup, rtt: int, n: int, repeats: int, token: str) -> list[dict]:
    """Every lane's run of N changes, *repeats* rounds, interleaved."""
    bif = bench.BifrostSkill(setup, "paramiko")
    vbl = bench.VblSkill(setup, token)
    sb = bench.SkillbridgeSkill(setup, False)
    runs = {("Bifrost", way): (lambda way=way: bifrost_run(bif, way, n)) for way in BIFROST}
    for tool in (vbl, sb):
        for way in OTHERS:
            runs[(tool.tool, way)] = lambda tool=tool, way=way: other_run(tool, way, n)
    results: dict[tuple[str, str], list[dict]] = {lane: [] for lane in LANES}
    try:
        for tool in (bif, vbl, sb):
            tool.open()
            tool.call("plus(1 1)")           # warm: opening is bench.py's connect_skill
        # Each round runs every lane once, starting one lane later each time,
        # so drift on the machine falls on all of them alike.
        for k in range(repeats):
            for lane in LANES[k % len(LANES):] + LANES[:k % len(LANES)]:
                results[lane].append(runs[lane]())
    finally:
        for tool in (bif, vbl, sb):
            tool.close()
    rows = [summary(rtt, n, lane, results[lane]) for lane in LANES]
    for row in rows:
        print(f"  {n} changes, {row['tool']} ({row['way']}): commit "
              f"{row['commit_ms']['median']} ms in {row['commit']['trips']} round trips, "
              f"revert {row['revert_ms']['median']} ms, errors {row['errors']}", flush=True)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vbl", type=Path, required=True, help="virtuoso-bridge-lite checkout")
    ap.add_argument("--skillbridge", type=Path, required=True, help="skillbridge checkout")
    ap.add_argument("--user", default="eda")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--key", default=str(Path.home() / ".ssh" / "bench_key"))
    ap.add_argument("--rtt", default="0,20", help="round trips to add, ms (0 = loopback)")
    ap.add_argument("--sizes", default=",".join(map(str, SIZES)),
                    help="changes in each transaction")
    ap.add_argument("--server-cores", default="2,3",
                    help="cores for the SSH server and delay proxy; ignored, "
                         "with a note in the results, if the machine lacks them")
    ap.add_argument("--repeats", type=int, default=10,
                    help="runs of each lane per size, at most (see repeats_for)")
    ap.add_argument("--out", type=Path,
                    default=REPO / "benchmark" / "results" / "transactions.json")
    args = ap.parse_args()

    # Every tool's modules are imported before the clock starts.
    import bifrost_mcp.ciw  # noqa: F401
    import bifrost_mcp.mirror  # noqa: F401
    import bifrost_mcp.relay  # noqa: F401
    import bifrost_mcp.sshlink  # noqa: F401
    import bifrost_mcp.transaction  # noqa: F401
    import skillbridge  # noqa: F401
    import virtuoso_bridge.virtuoso.basic.bridge  # noqa: F401

    sizes = [int(x) for x in args.sizes.split(",") if x.strip()]
    work = Path(tempfile.mkdtemp(prefix="bench_tx_"))
    rows, conditions, repeats = [], [], {}
    try:
        for rtt in [int(x) for x in args.rtt.split(",") if x.strip()]:
            for n in sizes:
                # A fresh rig for each size: every tool's stand-in and helper
                # start afresh, so the cell starts as it began and
                # virtuoso-bridge-lite's nonce cache starts empty.
                repeats[n] = repeats_for(n, args.repeats)
                with bench.rig(args, work) as (setup, token, cores):
                    with bench.delayed(setup, args, cores, rtt) as condition:
                        conditions.append({**condition, "changes": n})
                        rows += measure(setup, rtt, n, repeats[n], token)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    out = {
        "what": "One-trip transactions, timed: an agent changing N parameters in one cell "
                "through Bifrost's transactions, committed in one call and a change at a "
                "time, and the same edits through virtuoso-bridge-lite and skillbridge, "
                "against the stand-in Virtuoso",
        "environment": bench.environment(args, cores),
        "tools": bench.tool_versions(args),
        "cell": {"name": f"{LIB}/{CELL}/{VIEW}", "lines": len(cell_lines()),
                 "bytes": sum(len(line) + 1 for line in cell_lines()),
                 "what": "the stand-in's made-up cell: 280 transistors, printed as "
                         "agent.il's ag_getSch prints a schematic"},
        "changes": {"sizes": sizes,
                    "what": "change k sets w (4u to 4.8u) or nf (2 to 4), in turn, on "
                            "instance M(k // 2 + 1); the revert puts them back"},
        "readback_bytes": READBACK_BYTES,
        "repeats": repeats,
        "how": {f"{tool} ({way})": text for (tool, way), text in HOW.items()},
        "conditions": conditions,
        "rigs": "a fresh rig (every tool's stand-in and helper started afresh) for each "
                "plan size and round trip: virtuoso-bridge-lite's daemon refuses requests "
                "beyond its nonce cache (RB_NONCE_CACHE_MAX, 4,096 kept 15 minutes, its "
                "default), and a size gets no more repeats than that allows",
        "rows": rows,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
