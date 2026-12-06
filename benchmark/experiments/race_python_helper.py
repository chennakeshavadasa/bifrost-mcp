"""The task race with the relay helper in Python: an experiment, not shipped.

``benchmark/experiments/README.md``, "ag_relay_python.sh": one call at a
time, the relay helper in Python was no faster than the shell helper that
ships. This times it on whole tasks: the race's tasks over SSH
(``benchmark/tasks/race.py``), each through Bifrost with the shell helper,
Bifrost with the Python helper, and skillbridge, in the same interleaved
rounds on the same rig. The Python helper is both ends, ``serve`` under the
stand-in Virtuoso and ``bridge`` over SSH: ``~/.bifrost/py/ag_relay.sh`` on
the EDA host, with its own relay directory and stand-in.

    taskset -c 0,1 /opt/bench/venv/bin/python benchmark/experiments/race_python_helper.py \\
        --vbl <virtuoso-bridge-lite checkout> --skillbridge <skillbridge checkout>

Writes ``benchmark/experiments/race_python_helper.json`` and prints the
medians as the README's tables.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "server" / "src"))
sys.path.insert(0, str(REPO / "benchmark" / "competitors"))
sys.path.insert(0, str(REPO / "benchmark" / "tasks"))

import bench  # noqa: E402
import race  # noqa: E402

HELPER = HERE / "ag_relay_python.sh"
LABEL = "Bifrost, Python helper"
COLUMNS = (("Bifrost", "Shell helper (ships)"), (LABEL, "Python helper"),
           ("skillbridge", "skillbridge"))
WAY_NAMES = {"one": "one at a time", "merged": "merged by hand", "pipelined": "pipelined"}


def experiment_dirty() -> bool:
    """Whether the helper or this script ran with changes not in the commit
    (or not committed at all): then the commit alone does not say what ran."""
    try:
        return bool(subprocess.run(
            ["git", "-C", str(REPO), "status", "--porcelain", "--",
             str(HELPER.relative_to(REPO)), str(Path(__file__).resolve().relative_to(REPO))],
            capture_output=True, text=True, check=True).stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        return True


def tables(rows: list[dict], rtts: list[int]) -> str:
    """The medians in ms, a table per round trip: a row per task and way."""
    out = []
    for rtt in rtts:
        out += [f"Round trip +{rtt} ms (loopback)" if not rtt else f"Round trip +{rtt} ms",
                "", "| Task | Way | " + " | ".join(name for _, name in COLUMNS) + " |",
                "|---|---|" + "---|" * len(COLUMNS)]
        for task in dict.fromkeys(r["task"] for r in rows):
            for way in race.WAYS:
                cells = []
                for tool, _ in COLUMNS:
                    r = next((r for r in rows if (r["rtt_ms"], r["task"], r["way"], r["tool"])
                              == (rtt, task, way, tool)), None)
                    cells.append("-" if r is None else
                                 f"{r['median_ms']:g}" + (f" ({r['errors']} errors)"
                                                          if r["errors"] else ""))
                if any(c != "-" for c in cells):
                    out.append(f"| {task} | {WAY_NAMES[way]} | " + " | ".join(cells) + " |")
        out.append("")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vbl", type=Path, required=True, help="virtuoso-bridge-lite checkout")
    ap.add_argument("--skillbridge", type=Path, required=True, help="skillbridge checkout")
    ap.add_argument("--user", default="eda")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--key", default=str(Path.home() / ".ssh" / "bench_key"))
    ap.add_argument("--rtt", default="0,20", help="round trips to add, ms (0 = loopback)")
    ap.add_argument("--server-cores", default="2,3")
    ap.add_argument("--repeats", type=int, default=15)
    ap.add_argument("--out", type=Path, default=HERE / "race_python_helper.json")
    args = ap.parse_args()

    # Every tool's modules are imported before the clock starts.
    import bifrost_mcp.ciw  # noqa: F401
    import bifrost_mcp.relay  # noqa: F401
    import bifrost_mcp.sshlink  # noqa: F401
    import skillbridge  # noqa: F401

    tasks = {name: t for name, t in race.TASKS.items() if t.get("ssh", True)}
    rtts = [int(x) for x in args.rtt.split(",") if x.strip()]
    work = Path(tempfile.mkdtemp(prefix="bench_pyhelper_"))
    rows, conditions = [], []
    try:
        with bench.rig(args, work, python_helper=HELPER) as (setup, token, cores):
            for rtt in rtts:
                with bench.delayed(setup, args, cores, rtt) as condition:
                    conditions.append(condition)
                    lanes = {True: [bench.BifrostSkill(setup, "paramiko"),
                                    bench.BifrostSkill(setup, "paramiko",
                                                       helper=setup.python_helper, tool=LABEL),
                                    bench.SkillbridgeSkill(setup, False)]}
                    rows += race.race(setup, rtt, args, token, lanes=lanes, tasks=tasks)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    out = {
        "what": "The task race over SSH with the relay helper in Python (an experiment, "
                "not shipped) against the shell helper that ships, and skillbridge, against "
                "the stand-in Virtuoso",
        "environment": bench.environment(args, cores),
        "tools": bench.tool_versions(args),
        "helper": {"script": str(HELPER.relative_to(REPO)),
                   "sha256": hashlib.sha256(HELPER.read_bytes()).hexdigest(),
                   "uncommitted_changes": experiment_dirty()},
        "tasks": sorted(tasks),
        "ways": race.WAYS,
        "conditions": conditions,
        "repeats": args.repeats,
        "rows": rows,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {args.out}\n")
    print(tables(rows, rtts))


if __name__ == "__main__":
    main()
