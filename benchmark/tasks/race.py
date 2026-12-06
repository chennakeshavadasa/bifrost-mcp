"""The task race, scripted mode: the SKILL calls an agent makes for a task,
replayed through Bifrost, virtuoso-bridge-lite and skillbridge.

ROADMAP.md, "The proof: a task race". In the scripted mode there is no
model: every tool gets the same fixed calls, so the race times the bridge
and nothing else. A task is a list of waves. The calls in a wave do not
depend on each other; each wave depends on the answers before it (an agent
reads the cell, then the devices it found there, and so on). Each tool runs
each task in every way it can:

* ``one``: one call at a time, as an agent calls a bridge, call by call;
* ``merged``: each wave merged by hand into one SKILL expression that
  returns a list of the answers. Any bridge can carry that: one request per
  wave, at the price of rewriting the calls into one;
* ``pipelined`` (Bifrost only): each wave's calls sent together over the
  relay (``SkillRelay.call_many``). Each call stays its own expression with
  its own token, checksum, status and journal record, vetted by the guard
  first, as ``Ciw.run`` does for one call.

Task 5 of the roadmap, the review with SSH closed (``review_no_ssh``), runs
through what each tool has left when SSH is closed and the network between
the two machines is open: Bifrost its TCP relay (TLS, its certificate
pinned), virtuoso-bridge-lite its daemon reached over the network
(``VB_DAEMON_LISTEN_ALL=1``, a connection per call). skillbridge cannot
connect: its server listens on localhost or a Unix socket only. Where nothing
but the VNC desktop reaches the server, Bifrost types each call into the CIW;
the rig has no CIW, so that case is not timed.

The answers come from the stand-in Virtuoso (``benchmark/competitors/standin.py``),
not a real one. A read of N bytes is ``benchBytes(N)``; a wave merged by hand
is ``benchMany(N M ...)``. The answer sizes are assumptions, listed with each
call in TASKS. A write is timed as a call with a one-character answer: the
stand-in changes nothing, so the race times a write's traffic, not its
effect. Every answer is checked byte for byte, outside the timed part; a
wrong answer or a failed call makes the run an error, and its time is still
recorded.

The rig is ``benchmark/competitors/bench.py``'s: the same SSH server,
account, key, cores, stand-ins and delay proxy (``benchmark/REPORT.md``,
section 5, has the commands that set up the SSH server):

    taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/race.py \\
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
from standin import payload  # noqa: E402

REVIEW = [
    [("the cell's instances with their parameters", 20_000),
     ("its nets with the terminals on each", 10_000)],
    [(f"device M{i}: its terminals and parameters", 400) for i in range(1, 7)],
    [("the bias cell that feeds the mirror", 20_000)],
]

#: Each task: what it is, and its waves of (call, answer size in bytes).
#: ``ssh``: False for a task run with SSH closed.
TASKS = {
    "review": {
        "what": "Review a cell for a mismatched pair and a badly built mirror",
        "waves": REVIEW,
    },
    "resize": {
        "what": "Resize a differential pair, both halves, and read the values back",
        "waves": [
            [("M1's parameters", 400), ("M2's parameters", 400)],
            [(f"set {p} on {m} (a write: answer t)", 1)
             for m in ("M1", "M2") for p in ("w", "nf")],
            [(f"read back {p} on {m}", 40) for m in ("M1", "M2") for p in ("w", "nf")],
        ],
    },
    "fifty": {
        "what": "Fifty independent short calls (ROADMAP.md: pipelining is done "
                "when they take under 60 ms over a 20 ms round trip)",
        "waves": [[(f"call {i + 1}", 1) for i in range(50)]],
    },
    "review_no_ssh": {
        "what": "The review with SSH closed (ROADMAP.md task 5) and the network between "
                "the two machines open: each tool through what it has left",
        "waves": REVIEW,
        "ssh": False,
    },
}

#: Why a tool has no row for a task run with SSH closed.
CANNOT = {"skillbridge": "its server listens on localhost or a Unix socket only "
                         "(python_server.py), so with SSH closed no client on another "
                         "machine reaches it"}

WAYS = {
    "one": "One call at a time",
    "merged": "Each wave merged by hand into one SKILL expression",
    "pipelined": "Each wave's calls sent together over the relay (Bifrost only)",
}


def requests(task: dict, way: str) -> int:
    """SKILL expressions the task sends Virtuoso, the given *way*."""
    return len(task["waves"]) if way == "merged" else sum(map(len, task["waves"]))


def waits(task: dict, way: str) -> int:
    """Times the client stops for an answer before it sends again: one per
    call one at a time, one per wave merged or pipelined."""
    return sum(map(len, task["waves"])) if way == "one" else len(task["waves"])


def one_expr(n: int) -> str:
    return f"benchBytes({n})"


def merged_expr(sizes: list[int]) -> str:
    return one_expr(sizes[0]) if len(sizes) == 1 else \
        "benchMany(" + " ".join(map(str, sizes)) + ")"


def expected(python: bool, sizes: list[int]) -> object:
    """The answer to *sizes* read in one expression: a string for one size, a
    list for several. In SKILL's printed form, or Python's for skillbridge."""
    items = [payload(n).decode() for n in sizes]
    if len(items) == 1:
        return items[0] if python else f'"{items[0]}"'
    return items if python else "(" + " ".join(f'"{t}"' for t in items) + ")"


# -- calling each tool -------------------------------------------------------

def bifrost_call(tool, expr: str) -> str:
    """One call through Ciw.run, as Bifrost's skill tool makes it; it must go
    over the relay (with no screen, typing it would raise)."""
    result = tool.ciw.run(expr)
    if result.status != "OK" or not result.source.startswith("relay("):
        raise RuntimeError(f"{result.status} via {result.source}: {result.text[:120]}")
    return "".join(result.lines)


def bifrost_wave(tool, exprs: list[str], timeout_s: float = 90.0) -> list[str]:
    """Several calls over SkillRelay.call_many. Each is vetted, checksummed and
    journalled the way Ciw.run does it for one call: the guard, the
    compatibility gate, its own token, the ag_rq line, the two journal records.
    (A Ciw.run_many would do the same; until it exists, the race does it.)"""
    ciw, relay = tool.ciw, tool.relay
    calls, tokens = [], set()
    for expr in exprs:
        ciw.guard.vet_text(expr)
        ciw._vet_compat(expr)
        token = ciw.token()
        while token in tokens:                 # tokens in one batch are distinct
            token = ciw.token()
        tokens.add(token)
        calls.append((ciw.build_call(expr, token), token))
    replies = relay.call_many(calls, timeout_s=timeout_s)
    source, out = f"relay({relay.how})", []
    for expr, (_, token), reply in zip(exprs, calls, replies):
        ciw.journal.record("skill", token=token, expr=expr, via="relay")
        ciw.journal.record("skill_result", token=token, status=reply.status,
                           source=source, lines=len(reply.lines))
        if reply.status != "OK":
            raise RuntimeError(f"{reply.status}: {''.join(reply.lines)[:120]}")
        out.append("".join(reply.lines))
    return out


def call(tool, expr: str) -> object:
    return bifrost_call(tool, expr) if isinstance(tool, bench.BifrostSkill) else tool.call(expr)


def run_task(tool, task: dict, way: str) -> list[tuple[list[int], object]]:
    """Send *task* through *tool* the given *way*; return each answer with the
    sizes it answers, for checking after the clock stops."""
    got = []
    for wave in task["waves"]:
        sizes = [n for _, n in wave]
        if way == "one":
            got += [([n], call(tool, one_expr(n))) for n in sizes]
        elif way == "merged":
            got.append((sizes, call(tool, merged_expr(sizes))))
        else:
            got += [([n], a) for n, a in
                    zip(sizes, bifrost_wave(tool, [one_expr(n) for n in sizes]))]
    return got


def right(tool, task: dict, way: str, got) -> bool:
    python = tool.tool == "skillbridge"
    return len(got) == requests(task, way) and all(
        answer == expected(python, sizes) for sizes, answer in got)


def race(setup, rtt: int, args, token: str, lanes: dict | None = None,
         tasks: dict | None = None) -> list[dict]:
    """Every task through every tool, *args.repeats* rounds. *lanes*: the
    tools for the tasks over SSH (True) and with SSH closed (False); by
    default each tool's default path, and with SSH closed what each has left.
    benchmark/experiments/race_python_helper.py passes its own."""
    tasks = TASKS if tasks is None else tasks
    if lanes is None:
        lanes = {True: [bench.BifrostSkill(setup, "paramiko"), bench.VblSkill(setup, token),
                        bench.SkillbridgeSkill(setup, False)],
                 False: [bench.BifrostSkill(setup, "tcp"),
                         bench.VblSkill(setup, token, direct=True)]}
    every = [tool for group in lanes.values() for tool in group]
    acc: dict = {}
    try:
        for tool in every:
            tool.open()
            call(tool, "plus(1 1)")          # warm: opening is bench.py's connect_skill
        # Rounds interleaved: each round runs every task, way and tool once,
        # so drift on the machine falls on all of them alike.
        for _ in range(args.repeats):
            for name, task in tasks.items():
                for way in WAYS:
                    for tool in lanes.get(task.get("ssh", True), []):
                        if way == "pipelined" and not isinstance(tool, bench.BifrostSkill):
                            continue
                        dt, got, exc = bench.timed(lambda: run_task(tool, task, way))
                        good = exc is None and right(tool, task, way, got)
                        if exc is not None:
                            print(f"    {tool.tool} {name} {way}: {exc}", flush=True)
                        times, errors, _ = acc.get((name, way, tool.tool), ([], 0, ""))
                        acc[(name, way, tool.tool)] = (times + [dt], errors + (not good),
                                                       tool.how)
    finally:
        for tool in every:
            tool.close()
    rows = []
    for (name, way, tool_name), (times, errors, how) in acc.items():
        ms = [round(t * 1000.0, 2) for t in times]
        rows.append({"rtt_ms": rtt, "task": name, "way": way, "tool": tool_name,
                     "how": how, "requests": requests(tasks[name], way),
                     "waits": waits(tasks[name], way), "n": len(ms),
                     "median_ms": round(statistics.median(ms), 2),
                     "min_ms": min(ms), "max_ms": max(ms), "errors": errors,
                     "samples_ms": ms})
        print(f"  {tool_name} {name} {way}: {rows[-1]['median_ms']} ms, "
              f"errors {errors}", flush=True)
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
    ap.add_argument("--out", type=Path, default=REPO / "benchmark" / "results" / "tasks.json")
    args = ap.parse_args()

    # Every tool's modules are imported before the clock starts.
    import bifrost_mcp.ciw  # noqa: F401
    import bifrost_mcp.relay  # noqa: F401
    import bifrost_mcp.sshlink  # noqa: F401
    import skillbridge  # noqa: F401
    import virtuoso_bridge.virtuoso.basic.bridge  # noqa: F401

    work = Path(tempfile.mkdtemp(prefix="bench_tasks_"))
    rows, conditions = [], []
    try:
        with bench.rig(args, work) as (setup, token, cores):
            for rtt in [int(x) for x in args.rtt.split(",") if x.strip()]:
                with bench.delayed(setup, args, cores, rtt) as condition:
                    conditions.append(condition)
                    rows += race(setup, rtt, args, token)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    out = {
        "what": "The task race, scripted mode: an agent's SKILL calls for a task, "
                "replayed through Bifrost, virtuoso-bridge-lite and skillbridge "
                "against the stand-in Virtuoso",
        "environment": bench.environment(args, cores),
        "tools": bench.tool_versions(args),
        "tasks": {name: {"what": t["what"], "ssh": t.get("ssh", True),
                         "waves": [[{"call": c, "answer_bytes": n} for c, n in wave]
                                   for wave in t["waves"]]}
                  for name, t in TASKS.items()},
        "ways": WAYS,
        "how": {"Bifrost": "Ciw.run over the SKILL relay over SSH (paramiko); with "
                           "SSH closed, over the TCP relay (TLS); pipelined: "
                           "SkillRelay.call_many, each call vetted, checksummed and "
                           "journalled as Ciw.run does",
                "virtuoso-bridge-lite": "VirtuosoClient.execute_skill through its "
                                        "tunnel and daemon; with SSH closed, straight "
                                        "to its daemon over the network "
                                        "(VB_DAEMON_LISTEN_ALL=1)",
                "skillbridge": "Workspace through ssh -N -L to its Unix socket "
                               "(its default)"},
        "cannot": {"review_no_ssh": CANNOT},
        "conditions": conditions,
        "repeats": args.repeats,
        "rows": rows,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
